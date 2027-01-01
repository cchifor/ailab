#!/usr/bin/env bash
# Hold the capacity-alert thresholds of the QNAP LUNs behind the claims listed below, and check the alarm buzzer keys
# (runbook qnap-storage-setup.md §15). A DRY RUN unless --apply:
#   bash scripts/qnap-lun-thresholds.sh            # read every zvol, print current vs desired, write nothing
#   bash scripts/qnap-lun-thresholds.sh --apply    # change only the LUNs that differ, then read them back
#
# CLAIMS, NOT LUN NAMES. Each entry names a namespace and a PVC or a label selector. At run time, read-only, the
# script follows each claim to its CURRENT PV (kubectl --context admin@ai) and that PV's Trident LUN (the PV's
# csi.volumeAttributes.internalName). So a LUN that replaces another, after a CNPG re-clone or a PVC re-creation, is
# covered without an edit here. An entry that resolves to no LUN is reported by name, the others are still handled,
# and the run exits 4. Every PVC and PV name kubectl returns must be a DNS-1123 name, or the run stops (exit 2).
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
#   QNAP's setter leaves both too. It touches no pool threshold, only the zvols the claims resolve to.
#
# HOW --apply WRITES. It runs in two SSH sessions. The first only reads. Then, before any write:
# - it writes every LUN's old qthresh and old qzfs.conf threshold to a local record file and prints its path. The file
#   is RECORD_FILE, default ./qnap-lun-thresholds-<UTC time>.record in the directory the script is run from, never on
#   the NAS, and it never overwrites a file;
# - it resolves the claims again, and the second session reads every zvol, its qzfs.conf section and both values
#   again. If anything changed since the first read, it writes nothing (exit 8).
# For each LUN it then writes, and decides by reading both stores back, never by a command's exit code. Unless both
# hold the desired value, it restores both to the recorded old values, reads them back again, and stops with
# "rolled back" or "INCONSISTENT" (exit 9). A run killed between two writes restores nothing: rerun it, since --apply
# writes only the store that differs, or restore from the record file, which holds the old values.
#
# GUARD. The Talos control-plane disks are on this NAS (ADR 0043), so an iSCSI target restart would stall all three
# etcd members at once. Before it writes, the script records the target's canary: the PIDs of /sbin/iscsi-scstd and of
# the [scst*] and [iscsi*] kernel threads, which a restart recreates. It compares them after every LUN it changes,
# stopping at the first change, and again at exit after SETTLE seconds, and exits 3 on any change: check etcd at
# once. This is evidence after the fact, not prevention. The code path above is what makes the change safe.
#
# Exit codes: 0 ok, including a dry run that found differences; 2 bad input, or a bad name from kubectl; 3 the iSCSI
# canary changed (check etcd now; wins over every other code); 4 a CLAIMS entry resolved to no LUN (named on stderr;
# the others were handled), or a resolved LUN is missing, ambiguous or inconsistent with qzfs.conf on the NAS (then
# nothing is written); 5 no iSCSI canary, so --apply refused (nothing written); 6 the buzzer keys drifted (reported
# only; this script never changes them); 7 kubectl failed (nothing done, the NAS not contacted); 8 a mapping or a value
# changed between the read and the writes (nothing written; rerun); 9 a read or a write failed or did not read back
# (see the "rolled back" or "INCONSISTENT" line, and the record file; rerun). Any other code is the SSH hop's own.
#
# scripts/tests/test_qnap_lun_thresholds.py runs this script through the real qnap-ssh.py against a fake NAS and a
# fake kubectl. Prereqs: .env filled (QNAP_SSH_USER / QNAP_ADMIN_PASSWORD), as for scripts/qnap-setup.sh, and kubectl
# with the admin@ai context.
set -euo pipefail
start_dir=$PWD
cd "$(dirname "$0")/.."

# The desired list, one entry per line: <namespace> <PVC name, or a label selector (it holds "=")> <threshold %, 0-99,
# 0 = no threshold alert>. Comments and blank lines are ignored.
CLAIMS='
# The infra-pg cluster (owner, 2026-12-28). The 90% warning of the infra-pg-6 LUN is logged most nights, and its
# handler sounds the buzzer (runbook §15). Its thin zvol holds about 54 G of never-trimmed blocks for about 11 GiB of
# data (runbook §6), so any value under 100 fires again, and every instance of the cluster is the same kind of LUN. The selector also matches the PVC CNPG creates when it
# re-clones an instance under a new serial (infra-pg-7, ...). Fullness stays covered by CNPGVolumeNearlyFull (over 85%
# used, critical), by KubePersistentVolumeFillingUp, and by the pool threshold for the pool as a whole.
databases cnpg.io/cluster=infra-pg 0
'
KUBE_CONTEXT="${KUBE_CONTEXT:-admin@ai}"   # the ailab cluster; kubectl's default context is a different cluster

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
[[ "$KUBE_CONTEXT" =~ ^[A-Za-z0-9@._:/-]{1,100}$ ]] || { echo "refusing KUBE_CONTEXT '$KUBE_CONTEXT'" >&2; exit 2; }
record="${RECORD_FILE:-qnap-lun-thresholds-$(date -u +%Y%m%dT%H%M%SZ).record}"
case "$record" in /*|[A-Za-z]:[/\\]*) ;; *) record="$start_dir/$record" ;; esac

NS_RE='[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?'                        # DNS-1123 label (a namespace)
DNS_RE='[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*'   # DNS-1123 subdomain (a PVC or a PV)
LUN_RE='[A-Za-z0-9][A-Za-z0-9._-]{0,99}'
dns_ok() { [ "${#1}" -le 253 ] && [[ "$1" =~ ^$DNS_RE$ ]]; }

entries='' seen=' '
while read -r ns claim want extra; do
  [ -n "${ns:-}" ] || continue
  case "$ns" in \#*) continue ;; esac
  [ -z "${extra:-}" ] || { echo "CLAIMS: more than three fields in '$ns ${claim:-}'" >&2; exit 2; }
  [[ "$ns" =~ ^$NS_RE$ ]] || { echo "CLAIMS: refusing namespace '$ns'" >&2; exit 2; }
  dns_ok "${claim:-}" || [[ "${claim:-}" =~ ^[A-Za-z0-9./_-]+=[A-Za-z0-9._-]+(,[A-Za-z0-9./_-]+=[A-Za-z0-9._-]+)*$ ]] ||
    { echo "CLAIMS: refusing PVC name or selector '${claim:-}'" >&2; exit 2; }
  [[ "${want:-}" =~ ^(0|[1-9][0-9]?)$ ]] || { echo "CLAIMS: threshold for '$ns $claim' must be 0-99, not '${want:-}'" >&2; exit 2; }
  case "$seen" in *" $ns/$claim "*) echo "CLAIMS: '$ns $claim' is listed twice" >&2; exit 2 ;; esac
  seen="$seen$ns/$claim " entries="$entries$ns $claim $want"$'\n'
done <<<"$CLAIMS"
[ -n "$entries" ] || { echo "CLAIMS: the list is empty" >&2; exit 2; }

# Resolve the claims, read-only: one line per LUN, "<LUN> <threshold> <namespace>/<PVC> <PV>". An entry that resolves
# to nothing is named on stderr (exit 4); a name that is not DNS-1123 stops the run (2); so does a kubectl failure (7).
RESOLVER=$(cat <<'PY'
import json, os, re, subprocess, sys

ctx = sys.argv[1]
DRIVER = 'csi.trident.qnap.io'
DNS = re.compile(r'^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$')
LUN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')


def kubectl(*args):
    cmd = ['kubectl', '--context', ctx] + list(args) + ['-o', 'json']
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        sys.stderr.write('FAIL: kubectl: %s; nothing done\n' % e)
        sys.exit(7)
    if p.returncode != 0:
        err = p.stderr.decode('utf-8', 'replace').strip().splitlines()
        sys.stderr.write('FAIL: kubectl %s: %s; nothing done\n' % (' '.join(args), err[-1] if err else 'exit %d' % p.returncode))
        sys.exit(7)
    return json.loads(p.stdout.decode('utf-8')).get('items') or []


def dns(kind, name):
    if not isinstance(name, str) or len(name) > 253 or not DNS.match(name):
        sys.stderr.write('FAIL: kubectl returned a %s name that is not DNS-1123: %r; nothing done\n' % (kind, name))
        sys.exit(2)
    return name


def unresolved(what, why):
    sys.stderr.write('UNRESOLVED: %s: %s\n' % (what, why))
    return 1


pvs = {dns('PV', pv['metadata']['name']): pv for pv in kubectl('get', 'pv')}
out, missing, luns = [], 0, {}
for line in os.environ['CLAIMS_ENTRIES'].splitlines():
    if not line.strip():
        continue
    ns, claim, want = line.split()
    if '=' in claim:
        pvcs = kubectl('-n', ns, 'get', 'pvc', '-l', claim)
        if not pvcs:
            missing += unresolved('%s %s' % (ns, claim), 'no PVC in %s matches the selector; update CLAIMS' % ns)
    else:
        pvcs = [c for c in kubectl('-n', ns, 'get', 'pvc') if c['metadata']['name'] == claim]
        if not pvcs:
            missing += unresolved('%s/%s' % (ns, claim), 'no such PVC (replaced or renamed?); update CLAIMS')
    for c in sorted(pvcs, key=lambda c: str(c['metadata']['name'])):
        name = '%s/%s' % (ns, dns('PVC', c['metadata']['name']))
        pvname = (c.get('spec') or {}).get('volumeName') or ''
        if pvname:
            dns('PV', pvname)
        phase = (c.get('status') or {}).get('phase')
        spec = (pvs.get(pvname) or {}).get('spec') or {}
        csi, ref = spec.get('csi') or {}, spec.get('claimRef') or {}
        lun = (csi.get('volumeAttributes') or {}).get('internalName') or ''
        if phase != 'Bound' or not spec:
            missing += unresolved(name, 'not bound to a PV (phase %s)' % phase)
        elif (ref.get('namespace'), ref.get('name')) != (ns, c['metadata']['name']):
            missing += unresolved(name, 'PV %s is claimed by %s/%s' % (pvname, ref.get('namespace'), ref.get('name')))
        elif csi.get('driver') != DRIVER:
            missing += unresolved(name, 'PV %s is not a QNAP Trident volume (driver %s)' % (pvname, csi.get('driver')))
        elif not isinstance(lun, str) or not LUN.match(lun):
            missing += unresolved(name, 'PV %s has no usable Trident internalName' % pvname)
        elif luns.get(lun, want) != want:
            sys.stderr.write('CLAIMS: %s is listed with %s and with %s\n' % (name, luns[lun], want))
            sys.exit(2)
        elif lun not in luns:
            luns[lun] = want
            out.append('%s %s %s %s\n' % (lun, want, name, pvname))
sys.stdout.buffer.write(''.join(out).encode('ascii'))
sys.exit(4 if missing else 0)
PY
)
resolve() {
  local out rc=0
  out=$(CLAIMS_ENTRIES="$entries" python - "$KUBE_CONTEXT" <<<"$RESOLVER") || rc=$?
  out=${out//$'\r'/}
  case "$rc" in 0|4) ;; *) return "$rc" ;; esac
  # Each name goes into a remote heredoc, so check it here too, whatever the resolver let through.
  while read -r lun want claim pv extra; do
    [ -n "${lun:-}" ] || continue
    [[ "$lun" =~ ^$LUN_RE$ && "${want:-}" =~ ^(0|[1-9][0-9]?)$ && "${claim:-}" =~ ^$NS_RE/ ]] && dns_ok "${claim#*/}" &&
      dns_ok "${pv:-}" && [ -z "${extra:-}" ] || { echo "FAIL: refusing resolved line '$lun ${want:-} ${claim:-} ${pv:-}'" >&2; return 2; }
  done <<<"$out"
  printf '%s' "$out"
  return "$rc"
}
rrc=0
list=$(resolve) || rrc=$?
case "$rrc" in 0|4) ;; *) exit "$rrc" ;; esac

# The remote scripts are literal (single-quoted heredocs). Only @NAMES@ are substituted, every one validated above.
# They run as root through `qnap-ssh.py --sudo`, written for POSIX sh, with `set -u` and without -e, so every command
# whose failure matters checks its own status.
common=$(cat <<'EOF'
set -u
QZFS=/etc/config/qzfs.conf
QZPOOL=/etc/config/qzpool.conf
ULX=/etc/config/uLinux.conf
up() { printf '%s' "$1" | tr 'a-z' 'A-Z'; }
qget() { q=$(zfs get -H -p -o value qthresh "$1" 2>/dev/null); printf '%s' "${q%\%}"; }
cget() { getcfg "$1" threshold -f "$QZFS" -d MISSING; }
inventory() { zfs list -H -p -t volume -o name,used,volsize,qthresh,qnap:zfs_volume_name 2>&1; }
# locate <LUN name>: print the one zvol carrying it and its qzfs.conf section, or a reason on stderr and fail.
locate() {
  m=$(printf '%s\n' "$inv" | awk -F'\t' -v n="$1" '$5 == n { print $1 }')
  c=$(printf '%s\n' "$m" | grep -c .)
  [ "$c" -eq 1 ] || { echo "$c zvols carry that name" >&2; return 1; }
  case "$m" in zpool[0-9]*/zfs[0-9]*) ;; *) echo "it is $m, not a zpoolN/zfsN zvol" >&2; return 1 ;; esac
  id=${m##*/zfs}
  case "$id" in ''|*[!0-9]*) echo "no ZFS id in $m" >&2; return 1 ;; esac
  cn=$(getcfg "ZFS_$id" zfsName -f "$QZFS" -d MISSING)
  cv=$(getcfg "ZFS_$id" "qnap:zfs_volume_name" -f "$QZFS" -d MISSING)
  [ "$cn" = "zfs$id" ] && [ "$cv" = "$1" ] || { echo "qzfs.conf [ZFS_$id] says zfsName=$cn, volume=$cv" >&2; return 1; }
  printf '%s ZFS_%s' "$m" "$id"
}
EOF
)

# Session 1: read only. Prints the report, and one "PLAN" line per resolved LUN for the local half.
read_session=$(cat <<'EOF'
rc=0
if [ @APPLY@ = 1 ]; then echo "mode: APPLY (session 1 of 2 only reads)"; else echo "mode: DRY RUN (nothing is written; --apply changes the LUNs that differ)"; fi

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
inv=$(inventory) || { echo "FAIL: zfs list: $(printf '%s\n' "$inv" | head -3)"; exit 9; }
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

# 3. The resolved LUNs: each to exactly one zvol and its qzfs.conf section, or stop.
fail=0
while read -r name want claim pv; do
  [ -n "$name" ] || continue
  loc=$(locate "$name" 2>&1) || { echo "FAIL: LUN $name ($claim): $loc"; fail=1; continue; }
  ds=${loc% *} sec=${loc#* }
  alloc=$(printf '%s\n' "$inv" | awk -F'\t' -v d="$ds" '$1 == d { printf "%.1f", 100 * $2 / $3 }')
  cq=$(qget "$ds") cc=$(cget "$sec")
  case "$cq" in ''|*[!0-9]*) echo "FAIL: LUN $name: qthresh of $ds reads '$cq'"; fail=1; continue ;; esac
  case "$cc" in ''|*[!0-9]*) echo "FAIL: LUN $name: qzfs.conf [$sec] threshold reads '$cc'"; fail=1; continue ;; esac
  if [ "$cq" = "$want" ] && [ "$cc" = "$want" ]; then st=same; else st=differs; fi
  echo "LUN $name ($claim, $ds, [$sec]): alloc $alloc%, qthresh $cq%, qzfs.conf threshold $cc, desired $want: $(if [ $st = same ]; then echo in sync; else echo DIFFERS; fi)"
  printf 'PLAN\t%s %s %s %s %s %s %s %s\n' "$name" "$ds" "$sec" "$want" "$cq" "$cc" "$claim" "$st"
done <<LIST
@LIST@
LIST
[ "$fail" = 0 ] || { echo "nothing written"; exit 4; }
exit $rc
EOF
)

# Session 2: re-check, then write under the canary, deciding by read-back.
apply_session=$(cat <<'EOF'
inv=$(inventory) || { echo "FAIL: zfs list: $(printf '%s\n' "$inv" | head -3); nothing written"; exit 9; }
stale=0
while read -r name ds sec want cq cc claim; do
  [ -n "$name" ] || continue
  loc=$(locate "$name" 2>&1) || { echo "STALE: LUN $name ($claim): $loc"; stale=1; continue; }
  [ "$loc" = "$ds $sec" ] || { echo "STALE: LUN $name ($claim) is now $loc, not $ds $sec"; stale=1; continue; }
  q=$(qget "$ds") c=$(cget "$sec")
  [ "$q" = "$cq" ] && [ "$c" = "$cc" ] ||
    { echo "STALE: LUN $name now reads qthresh $q%, qzfs.conf threshold $c (the read said $cq, $cc)"; stale=1; }
done <<PLAN
@PLAN@
PLAN
[ "$stale" = 0 ] || { echo "nothing written: the NAS changed since the read; rerun"; exit 8; }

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
# restore <name> <zvol> <section> <old qthresh> <old threshold>: put back each store that does not read as before,
# then read both again.
restore() {
  if [ "$(qget "$2")" != "$4" ]; then
    echo "restoring: zfs set qthresh=$4 $2"
    zfs set "qthresh=$4" "$2" || echo "  (zfs set returned non-zero)"
  fi
  if [ "$(cget "$3")" != "$5" ]; then
    echo "restoring: setcfg $3 threshold $5 -f $QZFS"
    setcfg "$3" threshold "$5" -f "$QZFS" || echo "  (setcfg returned non-zero)"
  fi
  q=$(qget "$2") c=$(cget "$3")
  if [ "$q" = "$4" ] && [ "$c" = "$5" ]; then
    echo "rolled back: $1 reads qthresh $4%, qzfs.conf threshold $5, as before; rerun --apply"
  else
    echo "INCONSISTENT: $1 reads qthresh $q%, qzfs.conf threshold $c; its old values were $4 and $5 (see the record file); rerun --apply"
  fi
}
trap guard EXIT
while read -r name ds sec want cq cc claim; do
  [ -n "$name" ] || continue
  attempted=1 err=''
  if [ "$cq" != "$want" ]; then
    echo "zfs set qthresh=$want $ds"
    zfs set "qthresh=$want" "$ds" || err="zfs set returned non-zero"
  fi
  if [ -z "$err" ] && [ "$cc" != "$want" ]; then
    echo "setcfg $sec threshold $want -f $QZFS"
    setcfg "$sec" threshold "$want" -f "$QZFS" || err="setcfg returned non-zero"
  fi
  q2=$(qget "$ds") c2=$(cget "$sec")
  o2=$(zfs get -H -o value overqthresh "$ds" 2>/dev/null)
  echo "read back $name: qthresh $q2%, qzfs.conf threshold $c2, overqthresh $o2"
  if [ "$q2" = "$want" ] && [ "$c2" = "$want" ]; then
    [ -z "$err" ] || echo "NOTE: $err, but both stores read back as $want"
  else
    echo "FAIL: $name does not read back as $want${err:+ ($err)}"
    restore "$name" "$ds" "$sec" "$cq" "$cc"
    exit 9
  fi
  compare "after $name"
  [ "$changed" = 0 ] || exit 3
done <<PLAN
@PLAN@
PLAN
echo "applied: every listed LUN reads back as desired"
exit 0
EOF
)

ssh_nas() { python scripts/qnap-ssh.py --sudo; }
finish() {
  if [ "$rrc" = 4 ] && { [ "$1" = 0 ] || [ "$1" = 6 ]; }; then
    echo "UNRESOLVED: a CLAIMS entry above resolved to no LUN; every other entry was handled. Update CLAIMS (exit 4)." >&2
    exit 4
  fi
  exit "$1"
}

script=${read_session//@APPLY@/$APPLY}; script=${script//@NEAR@/$NEAR}; script=${script//@LIST@/${list%$'\n'}}
r1=0
out=$(printf '%s\n%s\n' "$common" "$script" | ssh_nas) || r1=$?
out=${out//$'\r'/}
printf '%s\n' "$out" | grep -v $'^PLAN\t' || true
case "$r1" in 0|6) ;; *) finish "$r1" ;; esac
[ -n "$list" ] || { echo "no LUN to compare: no CLAIMS entry resolved"; finish "$r1"; }

plan='' ndiff=0
while IFS=$'\t' read -r tag rest; do
  [ "$tag" = PLAN ] || continue
  read -r name ds sec want cq cc claim st extra <<<"$rest"
  [[ "$name" =~ ^$LUN_RE$ && "$ds" =~ ^zpool[0-9]+/zfs[0-9]+$ && "$sec" = "ZFS_${ds##*/zfs}" && "$want" =~ ^[0-9]{1,2}$ &&
     "$cq" =~ ^[0-9]{1,3}$ && "$cc" =~ ^[0-9]{1,3}$ && "$claim" =~ ^$NS_RE/ && "$st" =~ ^(same|differs)$ && -z "$extra" ]] &&
    dns_ok "${claim#*/}" || { echo "FAIL: refusing plan line from the NAS: '$rest'; nothing written" >&2; exit 9; }
  [ "$st" = differs ] || continue
  ndiff=$((ndiff + 1))
  plan="$plan$name $ds $sec $want $cq $cc $claim"$'\n'
done <<<"$out"

if [ "$APPLY" != 1 ]; then
  if [ "$ndiff" -gt 0 ]; then echo "DRY RUN: $ndiff LUN(s) would change; run again with --apply"; else echo "DRY RUN: every listed LUN is in sync"; fi
  finish "$r1"
fi
[ "$ndiff" -gt 0 ] || { echo "every listed LUN is in sync: nothing to write"; finish "$r1"; }

# The record of the old values, on this machine, before any write. Never overwritten.
if ! ( set -o noclobber
       { echo "# qnap-lun-thresholds.sh --apply, $(date -u +%Y-%m-%dT%H:%M:%SZ): the values before its writes."
         echo "# <LUN> <claim> <zvol> <qzfs.conf section> old_qthresh=<n> old_threshold=<n> desired=<n>"
         echo "# To put one back by hand on the NAS (as root): zfs set qthresh=<old_qthresh> <zvol>; setcfg <section> threshold <old_threshold> -f /etc/config/qzfs.conf"
         while read -r name ds sec want cq cc claim; do
           if [ -n "$name" ]; then echo "$name $claim $ds $sec old_qthresh=$cq old_threshold=$cc desired=$want"; fi
         done <<<"$plan"
       } > "$record" ) 2>/dev/null; then
  echo "FAIL: cannot create the record file $record (it must not exist yet); nothing written" >&2
  exit 9
fi
sync 2>/dev/null || true
echo "record of the old values (keep it until the apply is checked): $record"

# The mapping again, right before the writes: the claims locally, then the zvols and values in session 2.
rrc2=0
list2=$(resolve) || rrc2=$?
case "$rrc2" in 0|4) ;; *) echo "FAIL: resolving the claims again failed (exit $rrc2); nothing written" >&2; exit "$rrc2" ;; esac
if [ "$rrc2" != "$rrc" ] || [ "$list2" != "$list" ]; then
  echo "STALE: the claims resolve differently than at the read; nothing written; rerun" >&2
  finish 8
fi
script=${apply_session//@SETTLE@/$SETTLE}; script=${script//@PLAN@/${plan%$'\n'}}
r2=0
printf '%s\n%s\n' "$common" "$script" | ssh_nas || r2=$?
[ "$r2" = 0 ] || echo "record of the old values: $record" >&2
if [ "$r2" = 0 ]; then finish "$r1"; else finish "$r2"; fi
