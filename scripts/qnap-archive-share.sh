#!/usr/bin/env bash
# Create the ailab archive share on the QNAP: a thin, compressed shared folder on zpool1 for evidence archives and
# other write-once copies (runbook qnap-storage-setup.md § "Archive share"). Idempotent: a rerun verifies the
# existing share instead of creating it.
#
# It changes NO network setting, NO NFS export, NO global SMB setting and NO existing share. Creating a shared folder
# does publish it over SMB (QNAP does that by itself; see the runbook's "Exposure"). pve-nfs holds the control-plane
# disks (ADR 0043), so an NFS server restart would stall all three etcd members at once: the script requires a
# non-empty baseline of [nfsd] kernel threads, compares it right after the creation attempt and again at exit after a
# settling interval (on EVERY exit path once creation was attempted), and exits 3 if either comparison saw a change,
# so the operator checks etcd at once.
#
# Both paths (created now, or already there) end in the same verification: the share symlink, the ZFS dataset on
# zpool1, its quotas, compression and dedup read back with `zfs get` and compared with the request, the share's SMB
# section refusing guests, and a write probe. A /share/<name> entry of any kind, a dangling symlink included, means
# "already there": the script never provisions over it.
#
# Exit codes (the remote script's, which scripts/qnap-ssh.py returns as its own): 0 ok; 2 bad input; 3 nfsd threads
# changed (check etcd now; wins over every other code); 4 wrong location; 5 no nfsd baseline (nothing done); 6 qcli
# login failed; 7 creation failed or the share never appeared; 8 write probe failed; 9 a property or the guest policy
# differs from the request, or could not be read. Any other code is the SSH hop's own failure.
#
# Writes to the share go over SSH as the ordinary QNAP_SSH_USER (a member of `administrators`, so the share's
# default 0777 root is writable); nothing mounts it. scripts/tests/test_qnap_archive_share.py runs this script through
# the real qnap-ssh.py against a fake NAS.
#
# Prereqs: .env filled (QNAP_SSH_USER / QNAP_ADMIN_PASSWORD), as for scripts/qnap-setup.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

SHARE="${SHARE:-ailab-archive}"
SIZE="${SIZE:-536870912000}"   # 500 GiB thin quota
SETTLE="${SETTLE:-30}"         # seconds to keep watching nfsd after a creation attempt
WAIT="${WAIT:-60}"             # seconds to wait for /share/<name> to appear after a successful creation
# Pool 1 (zpool1) only, not an override: the verification below checks for a zpool1 dataset, and the poolID-to-zpool
# naming of other pools has never been checked on this NAS.
[ "${POOLID:-1}" = 1 ] || { echo "POOLID is fixed at 1 (zpool1); there is no override" >&2; exit 2; }
POOLID=1
# Only ailab-* names: the script can never be pointed at pve-nfs, Public, Container, homes or any other share.
[[ "$SHARE" =~ ^ailab-[a-z0-9-]{1,40}$ ]] || { echo "refusing share name '$SHARE' (must match ^ailab-[a-z0-9-]{1,40}\$)" >&2; exit 2; }
[[ "$SIZE" =~ ^[1-9][0-9]{0,17}$ ]] || { echo "SIZE must be a positive integer (bytes)" >&2; exit 2; }
[[ "$SETTLE" =~ ^[0-9]{1,4}$ ]] || { echo "SETTLE must be a non-negative integer (seconds)" >&2; exit 2; }
[[ "$WAIT" =~ ^[0-9]{1,4}$ ]] || { echo "WAIT must be a non-negative integer (seconds)" >&2; exit 2; }

# The remote script is literal (single-quoted heredoc); only @SHARE@, @POOLID@, @SIZE@, @SETTLE@ and @WAIT@ are
# substituted (all validated above), and {{QNAP_USER}}/{{QNAP_PW}} are filled in, shell-quoted, by qnap-ssh.py from
# .env. POSIX sh only: `set -u` without -e, so every command whose failure matters checks its own status.
remote=$(cat <<'EOF'
set -u
nfsd() { ps 2>/dev/null | awk '$NF=="[nfsd]"{print $1}' | sort -n | tr '\n' ' '; }
before=$(nfsd)
[ -n "$before" ] || { echo "FAIL: no [nfsd] threads visible to ps, so the restart guard would be blind; nothing done"; exit 5; }
attempted=0
changed=0
compare() {  # compare LABEL: record a change of the nfsd threads since the baseline (a recorded change is never cleared)
  now=$(nfsd)
  if [ "$before" = "$now" ]; then same=yes; else same=NO; changed=1; fi
  echo "nfsd threads ($1): $(echo $before | wc -w) before, $(echo $now | wc -w) now; identical: $same"
}
guard() {  # every exit path. Once creation was attempted, the settled comparison runs here whatever failed.
  rc=$?
  trap - EXIT
  if [ "$attempted" = 1 ] && [ "@SETTLE@" -gt 0 ]; then echo "watching nfsd for @SETTLE@ s"; sleep @SETTLE@; fi
  compare "at exit"
  if [ "$changed" = 1 ]; then echo "WARNING: nfsd threads changed (NFS restarted?): check etcd now"; exit 3; fi
  exit $rc
}
trap guard EXIT
if [ -e /share/@SHARE@ ] || [ -L /share/@SHARE@ ]; then
  echo "share @SHARE@ exists: verifying, not creating"
else
  qcli -l user={{QNAP_USER}} pw={{QNAP_PW}} saveauthsid=yes >/dev/null 2>&1 || { echo "FAIL: qcli login"; exit 6; }
  echo "== creating shared folder @SHARE@ (pool @POOLID@, thin, compress, no dedup, quota @SIZE@ bytes) =="
  attempted=1
  out=$(qcli_sharedfolder -s sharename=@SHARE@ poolID=@POOLID@ comment=@SHARE@ guest=deny compress=1 dedup=0 type=1 size=@SIZE@ 2>&1)
  qrc=$?
  compare "right after qcli_sharedfolder"
  printf '%s\n' "$out" | head -5
  [ "$qrc" -eq 0 ] || { echo "FAIL: qcli_sharedfolder exited $qrc"; exit 7; }
  # Success needs the word `ok` and no failure word anywhere in the output (`not ok` and `okay` do not count).
  printf '%s\n' "$out" | grep -qiw ok || { echo "FAIL: qcli_sharedfolder exited 0 but did not report ok"; exit 7; }
  if printf '%s\n' "$out" | grep -qiE 'not ok|fail|error'; then echo "FAIL: qcli_sharedfolder output reports a failure"; exit 7; fi
  i=0; while [ ! -e /share/@SHARE@ ] && [ $i -lt @WAIT@ ]; do sleep 1; i=$((i+1)); done
  [ -e /share/@SHARE@ ] || { echo "FAIL: qcli_sharedfolder reported ok, but /share/@SHARE@ did not appear within @WAIT@ s"; exit 7; }
fi
[ -L /share/@SHARE@ ] || { echo "FAIL: /share/@SHARE@ is not the QNAP share symlink"; exit 4; }
[ -e /share/@SHARE@ ] || { echo "FAIL: /share/@SHARE@ is a dangling symlink (dataset unavailable?)"; exit 4; }
real=$(readlink -f /share/@SHARE@) || { echo "FAIL: cannot resolve /share/@SHARE@"; exit 4; }
case "$real" in /share/ZFS*_DATA/@SHARE@) ;; *) echo "FAIL: /share/@SHARE@ resolves to $real, not a ZFS share folder"; exit 4;; esac
ds=$(df -P "$real" | awk 'NR==2{print $1}')
case "$ds" in zpool@POOLID@/zfs*) ;; *) echo "FAIL: $real is on '$ds', not a zpool@POOLID@ dataset"; exit 4;; esac
ls -ld "$real"
# Read back what the dataset really has (exact bytes with -p) and compare it with the request.
props=$(zfs get -H -p -o property,value refquota,quota,compression,dedup "$ds" 2>&1) || { echo "FAIL: zfs get on $ds: $props"; exit 9; }
prop() { printf '%s\n' "$props" | awk -v k="$1" '$1==k{print $2}'; }
refquota=$(prop refquota); quota=$(prop quota); compression=$(prop compression); dedup=$(prop dedup)
echo "$ds: refquota=$refquota quota=$quota compression=$compression dedup=$dedup"
[ -n "$refquota" ] && [ -n "$quota" ] && [ -n "$compression" ] && [ -n "$dedup" ] || { echo "FAIL: zfs get did not return all four properties"; exit 9; }
# Quotas: one of the two must be exactly SIZE, and the other either unlimited (0, none or -) or no smaller than SIZE,
# so no second quota caps the share below what was asked for.
matched=0
for q in "$refquota" "$quota"; do
  case "$q" in
    0|none|-) ;;
    *[!0-9]*) echo "FAIL: unreadable quota value '$q'"; exit 9;;
    *) [ "$q" -ge "@SIZE@" ] || { echo "FAIL: a quota of $q bytes caps the share below @SIZE@"; exit 9; }
       [ "$q" -eq "@SIZE@" ] && matched=1;;
  esac
done
[ "$matched" = 1 ] || { echo "FAIL: neither refquota nor quota is @SIZE@ bytes"; exit 9; }
[ "$compression" != off ] || { echo "FAIL: compression is off"; exit 9; }
[ "$dedup" = off ] || { echo "FAIL: dedup is $dedup, not off"; exit 9; }
# Guest policy, from QNAP's Samba config: the share's own section must exist, and the EFFECTIVE values count, i.e.
# the share's setting, or the [global] one it inherits when the share sets neither the key nor its synonym. The
# share passes if its effective `invalid users` lists guest as a whole entry (how QNAP writes guest=deny), or if
# neither `guest ok`/`public` nor `guest only`/`only guest` is effectively true. Anything else fails closed.
# Section names compare case-insensitively, as Samba does ([Global] is [global]).
section_of() { awk -v s="[$1]" '{l=$0; sub(/^[ \t]+/,"",l); sub(/[ \t\r]+$/,"",l)} index(l,"[")==1{on=(tolower(l)==tolower(s)); next} on' /etc/config/smb.conf 2>/dev/null; }
# key=value per line, lower case, comments (# or ;) and the blanks around `=` and at the ends removed.
norm() { printf '%s\n' "$1" | tr 'A-Z' 'a-z' | sed -e 's/[#;].*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/[[:space:]]*=[[:space:]]*/=/'; }
section=$(section_of "@SHARE@")
[ -n "$section" ] || { echo "FAIL: no readable [@SHARE@] section in /etc/config/smb.conf, so the guest policy is unknown"; exit 9; }
kv=$(norm "$section"); gkv=$(norm "$(section_of global)")
# eff KEY [SYNONYM]: one ordered scan per section, so the LAST assignment of the key or its synonym wins, as in
# Samba; the share's section first, then [global]. Prints the value and where it came from, e.g. `yes (share public)`.
eff() {
  for src in share global; do
    if [ $src = share ]; then t=$kv; else t=$gkv; fi
    r=$(printf '%s\n' "$t" | awk -F= -v a="$1" -v b="${2:-$1}" -v src=$src '$1==a||$1==b{v=$2; key=$1; s=1} END{if(s) print v" ("src" "key")"}')
    [ -z "$r" ] || { echo "$r"; return; }
  done
}
truthy() { case "${1%% *}" in yes|true|on|1) return 0;; *) return 1;; esac; }
invalid=$(eff "invalid users"); gok=$(eff "guest ok" public); gonly=$(eff "guest only" "only guest")
denied=$(printf '%s\n' "${invalid% (*}" | awk '{n=split($0,t,/[ ,]+/); for(i=1;i<=n;i++){gsub(/"/,"",t[i]); if(t[i]=="guest") print "yes"}}')
if [ -n "$denied" ]; then
  echo "guest: denied: invalid users = $invalid"
elif truthy "$gok" || truthy "$gonly"; then
  echo "FAIL: guests get in: guest ok=${gok:-unset}, guest only=${gonly:-unset}"; exit 9
else
  echo "guest: no effective grant (guest ok=${gok:-unset}, guest only=${gonly:-unset})"
fi
probe=$(mktemp "$real/.write-probe.XXXXXX") && rm -f -- "$probe" && echo "write probe as $(id -un): OK" || { echo "FAIL: write probe"; exit 8; }
EOF
)
remote=${remote//@SHARE@/$SHARE}; remote=${remote//@POOLID@/$POOLID}; remote=${remote//@SIZE@/$SIZE}
remote=${remote//@SETTLE@/$SETTLE}; remote=${remote//@WAIT@/$WAIT}
printf '%s\n' "$remote" | python scripts/qnap-ssh.py
