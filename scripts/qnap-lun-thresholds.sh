#!/usr/bin/env bash
# Hold the QNAP's per-LUN capacity-alert thresholds at the list below, and check the alarm buzzer keys (runbook
# qnap-storage-setup.md §15). A DRY RUN unless --apply:
#   bash scripts/qnap-lun-thresholds.sh            # read every zvol, print current vs desired, write nothing
#   bash scripts/qnap-lun-thresholds.sh --apply    # change only the listed LUNs that differ, then read them back
#
# WHAT A LUN THRESHOLD IS ON THIS NAS (QuTS hero 5.2.9 build 20260514, read from its own code on 2026-12-28):
# - The live value is the zvol's ZFS property `qthresh` (0 = no threshold). zfs.ko (QNAP's qnap/zfs_qthresh.c)
#   compares the zvol's allocation with it. On a crossing it sends hal_daemon the netlink event
#   HIT_iSCSI_LUN_THRESHOLD, which logs "LUN has reached the threshold" and sounds the buzzer, and it tells the iSCSI
#   target through the in-kernel call zvol_scst_set_qthreshold_or_not.
# - QNAP's own setter, Zfs_Set_Threshold in libuLinux_Storage.so, makes exactly two writes: `/sbin/zfs set
#   'qthresh=N' <zvol>`, and `threshold = N` in /etc/config/qzfs.conf [ZFS_<id>] under the ini write lock. It calls
#   nothing in the iSCSI stack and restarts nothing.
# - This script makes the same two writes and nothing else: `zfs set` (a ZFS property sync task), and `setcfg`
#   (Conf_Set_Field, which takes that same ini write lock). It never calls scst_util, iscsitrgt.sh, qcli or any
#   service. It never writes /etc/config/hero_zfs_lun.json or the creation-time user property qnap:zfs_threshold;
#   QNAP's setter leaves both too. It touches no pool threshold, only the zvols named in LUNS below.
#
# GUARD. The Talos control-plane disks are on this NAS (ADR 0043), so an iSCSI target restart would stall all three
# etcd members at once. Before it writes, the script records the target's canary: the PIDs of /sbin/iscsi-scstd and of
# the [scst*] and [iscsi*] kernel threads, which a restart recreates. It compares them after every LUN it changes, and
# again at exit after SETTLE seconds, and exits 3 on any change: check etcd at once. This is evidence after the fact,
# not prevention. The code path above is what makes the change safe.
#
# Exit codes (the remote half's, which scripts/qnap-ssh.py returns as its own): 0 ok, including a dry run that found
# differences; 2 bad input; 3 the iSCSI canary changed (check etcd now; wins over every other code); 4 a listed LUN is
# missing, ambiguous or inconsistent with qzfs.conf (nothing written); 5 no iSCSI canary, so --apply refused (nothing
# written); 6 the buzzer keys drifted (reported only; this script never changes them); 9 a read or a write failed, or
# a write did not read back. Any other code is the SSH hop's own failure.
#
# scripts/tests/test_qnap_lun_thresholds.py runs this script through the real qnap-ssh.py against a fake NAS.
# Prereqs: .env filled (QNAP_SSH_USER / QNAP_ADMIN_PASSWORD), as for scripts/qnap-setup.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

# The desired list, one LUN per line: <LUN name as QNAP shows it (Trident: trident-pvc-<PV uid>)> <threshold %, 0-99,
# 0 = no threshold alert>. Comments and blank lines are ignored.
LUNS='
# databases/infra-pg-6 (owner, 2026-12-28): 90% sounded the buzzer most nights. Its thin zvol holds about 54 G of
# never-trimmed blocks for about 11 GiB of data (runbook §6), so any value under 100 fires again. Fullness stays
# covered by CNPGVolumeNearlyFull (over 85% used, critical), KubePersistentVolumeFillingUp, and the pool threshold.
trident-pvc-ac7d1aba-2345-44e4-83a2-cf9646bf5b7b 0
'

usage() { echo "usage: $0 [--apply]   (no flag: dry run, nothing is written)" >&2; exit 2; }
APPLY=0
[ $# -le 1 ] || usage
case "${1:-}" in
  '') ;;
  --apply) APPLY=1 ;;
  *) usage ;;
esac
SETTLE="${SETTLE:-30}"   # seconds to keep watching the iSCSI canary after the last write
NEAR="${NEAR:-10}"       # a zvol within this many points of its threshold is listed as "near"
[[ "$SETTLE" =~ ^[0-9]{1,4}$ ]] || { echo "SETTLE must be a non-negative integer (seconds)" >&2; exit 2; }
[[ "$NEAR" =~ ^[0-9]{1,2}$ ]] || { echo "NEAR must be an integer from 0 to 99" >&2; exit 2; }

list='' seen=' '
while read -r name want extra; do
  [ -n "${name:-}" ] || continue
  case "$name" in \#*) continue ;; esac
  [ -z "${extra:-}" ] || { echo "LUNS: more than two fields for '$name'" >&2; exit 2; }
  [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] || { echo "LUNS: refusing LUN name '$name'" >&2; exit 2; }
  [[ "${want:-}" =~ ^(0|[1-9][0-9]?)$ ]] || { echo "LUNS: threshold for '$name' must be 0-99, not '${want:-}'" >&2; exit 2; }
  case "$seen" in *" $name "*) echo "LUNS: '$name' is listed twice" >&2; exit 2 ;; esac
  seen="$seen$name " list="$list$name $want"$'\n'
done <<<"$LUNS"
[ -n "$list" ] || { echo "LUNS: the list is empty" >&2; exit 2; }

# The remote script is literal (single-quoted heredoc). Only @APPLY@, @SETTLE@, @NEAR@ and @LIST@ are substituted, all
# validated above. It runs as root through `qnap-ssh.py --sudo`. It is written for POSIX sh, with `set -u` and without
# -e, so every command whose failure matters checks its own status.
remote=$(cat <<'EOF'
set -u
QZFS=/etc/config/qzfs.conf
QZPOOL=/etc/config/qzpool.conf
ULX=/etc/config/uLinux.conf
APPLY=@APPLY@
rc=0
up() { printf '%s' "$1" | tr 'a-z' 'A-Z'; }
if [ "$APPLY" = 1 ]; then echo "mode: APPLY"; else echo "mode: DRY RUN (nothing is written; --apply changes the LUNs that differ)"; fi

# 1. The buzzer keys: checked, never changed. "System events (errors and warnings)" must stay on, so errors keep
#    sounding; "System operations" (startup, shutdown, firmware) is left as it is today.
bw=$(getcfg Misc "Buzzer Warning Enable" -f "$ULX" -d MISSING)
bq=$(getcfg Misc "Buzzer Quiet Enable" -f "$ULX" -d MISSING)
echo "buzzer: Buzzer Warning Enable=$bw (want TRUE), Buzzer Quiet Enable=$bq (want FALSE)"
if [ "$(up "$bw")" = TRUE ] && [ "$(up "$bq")" = FALSE ]; then
  echo "buzzer: ok"
else
  echo "buzzer: DRIFT (reported only; this script never changes the buzzer)"
  rc=6
fi

# 2. Every zvol: allocation against its live threshold. Read-only, so it also says where the next beeps will come from.
inv=$(zfs list -H -p -t volume -o name,used,volsize,qthresh,qnap:zfs_volume_name 2>&1) || {
  echo "FAIL: zfs list: $(printf '%s\n' "$inv" | head -3)"; exit 9; }
[ -n "$inv" ] || { echo "FAIL: zfs list returned no zvol"; exit 9; }
echo "zvols at or within @NEAR@ points of their threshold (allocation is what the NAS compares, not the filesystem):"
printf '%s\n' "$inv" | awk -F'\t' -v near=@NEAR@ '
  { t = $4; sub(/%$/, "", t); if ($3 + 0 <= 0 || t + 0 <= 0) next
    pct = 100 * $2 / $3
    if (pct >= t) tag = "OVER"; else if (pct >= t - near) tag = "near"; else next
    printf "%08.3f\t  %-4s %-50s %-24s alloc %5.1f%%  threshold %s%%\n", t - pct + 100, tag, $5, $1, pct, t }' \
  | sort -n | cut -f2-
printf '%s\n' "$inv" | awk -F'\t' -v near=@NEAR@ '
  { t = $4; sub(/%$/, "", t); n++; if (t + 0 == 0) { off++; next }; if ($3 + 0 <= 0) next
    pct = 100 * $2 / $3; if (pct >= t) over++; else if (pct >= t - near) nearc++ }
  END { printf "zvols: %d read; %d with no threshold; %d over their threshold; %d within %d points\n", n, off, over, nearc, near }'
awk '/^\[/ { s = $0 } /^threshold[ \t]*=/ && s ~ /^\[POOL_[0-9]+\]$/ { v = $0; sub(/^[^=]*=[ \t]*/, "", v); print "pool " s ": threshold " v "% (qzpool.conf; never touched by this script)" }' "$QZPOOL" 2>/dev/null

# 3. The listed LUNs: resolve each to exactly one zvol and its qzfs.conf section, or stop before any write.
plan='' fail=0 ndiff=0
while read -r name want; do
  [ -n "$name" ] || continue
  m=$(printf '%s\n' "$inv" | awk -F'\t' -v n="$name" '$5 == n { print $1 }')
  c=$(printf '%s\n' "$m" | grep -c .)
  if [ "$c" -ne 1 ]; then echo "FAIL: LUN $name: $c zvols carry that name"; fail=1; continue; fi
  ds=$m id=${m##*/zfs}
  case "$ds" in zpool[0-9]*/zfs[0-9]*) ;; *) echo "FAIL: LUN $name is $ds, not a zpoolN/zfsN zvol"; fail=1; continue ;; esac
  case "$id" in ''|*[!0-9]*) echo "FAIL: LUN $name: no ZFS id in $ds"; fail=1; continue ;; esac
  sec="ZFS_$id"
  cn=$(getcfg "$sec" zfsName -f "$QZFS" -d MISSING)
  cv=$(getcfg "$sec" "qnap:zfs_volume_name" -f "$QZFS" -d MISSING)
  if [ "$cn" != "zfs$id" ] || [ "$cv" != "$name" ]; then
    echo "FAIL: LUN $name: qzfs.conf [$sec] says zfsName=$cn, volume=$cv"; fail=1; continue
  fi
  row=$(printf '%s\n' "$inv" | awk -F'\t' -v d="$ds" '$1 == d { t = $4; sub(/%$/, "", t); printf "%s %.1f", t, 100 * $2 / $3 }')
  cq=${row% *} alloc=${row#* }
  cc=$(getcfg "$sec" threshold -f "$QZFS" -d MISSING)
  if [ "$cq" = "$want" ] && [ "$cc" = "$want" ]; then st="in sync"; else st="DIFFERS"; ndiff=$((ndiff + 1)); fi
  echo "LUN $name ($ds, [$sec]): alloc $alloc%, qthresh $cq%, qzfs.conf threshold $cc, desired $want: $st"
  plan="$plan$name $ds $sec $want $cq $cc
"
done <<LIST
@LIST@
LIST
[ "$fail" = 0 ] || { echo "nothing written"; exit 4; }

if [ "$APPLY" != 1 ]; then
  if [ "$ndiff" -gt 0 ]; then echo "DRY RUN: $ndiff LUN(s) would change; run again with --apply"; else echo "DRY RUN: every listed LUN is in sync"; fi
  exit $rc
fi
[ "$ndiff" -gt 0 ] || { echo "every listed LUN is in sync: nothing to write"; exit $rc; }

# 4. Apply, under the iSCSI canary.
canary() { ps 2>/dev/null | awk '$5 == "/sbin/iscsi-scstd" || (NF == 4 && $4 ~ /^\[(scst|iscsi)[a-z_]*[0-9]*\]$/) { print $1 }' | sort -n | tr '\n' ' '; }
conns() { netstat -tn 2>/dev/null | awk '$4 ~ /:3260$/ && $6 == "ESTABLISHED"' | wc -l | tr -d ' '; }
daemon=$(ps 2>/dev/null | awk '$5 == "/sbin/iscsi-scstd" { print $1 }')
before=$(canary)
[ -n "$daemon" ] && [ -n "$before" ] || { echo "FAIL: no iSCSI target canary (ps shows no /sbin/iscsi-scstd), so the guard would be blind: nothing written"; exit 5; }
cbefore=$(conns)
echo "iSCSI canary: iscsi-scstd PID $daemon, $(echo $before | wc -w) target PIDs, $cbefore established :3260 connections"
attempted=0 changed=0
compare() {
  now=$(canary)
  if [ "$before" = "$now" ]; then same=yes; else same=NO; changed=1; fi
  echo "iSCSI canary ($1): identical: $same; established :3260 connections $cbefore before, $(conns) now"
}
guard() {
  r=$?
  trap - EXIT
  if [ "$attempted" = 1 ]; then
    if [ @SETTLE@ -gt 0 ]; then echo "watching the iSCSI canary for @SETTLE@ s"; sleep @SETTLE@; fi
    compare "at exit"
  fi
  if [ "$changed" = 1 ]; then echo "WARNING: the iSCSI target canary changed (target restarted?): check etcd now"; exit 3; fi
  exit $r
}
trap guard EXIT
while read -r name ds sec want cq cc; do
  [ -n "$name" ] || continue
  [ "$cq" = "$want" ] && [ "$cc" = "$want" ] && continue
  attempted=1
  if [ "$cq" != "$want" ]; then
    echo "zfs set qthresh=$want $ds"
    zfs set "qthresh=$want" "$ds" || { echo "FAIL: zfs set qthresh=$want $ds"; exit 9; }
  fi
  if [ "$cc" != "$want" ]; then
    echo "setcfg $sec threshold $want -f $QZFS"
    setcfg "$sec" threshold "$want" -f "$QZFS" || { echo "FAIL: setcfg $sec threshold $want"; exit 9; }
  fi
  compare "after $name"
  q2=$(zfs get -H -p -o value qthresh "$ds" 2>/dev/null)
  q2=${q2%\%}
  c2=$(getcfg "$sec" threshold -f "$QZFS" -d MISSING)
  o2=$(zfs get -H -o value overqthresh "$ds" 2>/dev/null)
  echo "read back $name: qthresh $q2%, qzfs.conf threshold $c2, overqthresh $o2"
  [ "$q2" = "$want" ] && [ "$c2" = "$want" ] || { echo "FAIL: $name did not read back as $want"; exit 9; }
done <<PLAN
$plan
PLAN
echo "applied: every listed LUN reads back as desired"
exit $rc
EOF
)
remote=${remote//@APPLY@/$APPLY}; remote=${remote//@SETTLE@/$SETTLE}; remote=${remote//@NEAR@/$NEAR}
remote=${remote//@LIST@/${list%$'\n'}}
printf '%s\n' "$remote" | python scripts/qnap-ssh.py --sudo
