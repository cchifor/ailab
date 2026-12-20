#!/usr/bin/env bash
# Create the ailab archive share on the QNAP: a thin, compressed shared folder on zpool1 for evidence archives and
# other write-once copies (runbook qnap-storage-setup.md § "Archive share"). Idempotent: a rerun verifies the
# existing share instead of creating it.
#
# It changes NO network setting, NO NFS export and NO existing share. pve-nfs holds the control-plane disks
# (ADR 0043), so an NFS server restart would stall all three etcd members at once: the script requires a non-empty
# baseline of [nfsd] kernel threads, compares it again after creation and after a settling interval, and on ANY
# exit path reports a change with exit 3, so the operator checks etcd at once.
#
# Writes to the share go over SSH as the ordinary QNAP_SSH_USER (a member of `administrators`, so the share's
# default 0777 root is writable); nothing mounts it.
#
# Prereqs: .env filled (QNAP_SSH_USER / QNAP_ADMIN_PASSWORD), as for scripts/qnap-setup.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

SHARE="${SHARE:-ailab-archive}"
POOLID="${POOLID:-1}"
SIZE="${SIZE:-536870912000}"   # 500 GiB thin quota
SETTLE="${SETTLE:-30}"         # seconds to keep watching nfsd after creation
# Only ailab-* names: the script can never be pointed at pve-nfs, Public, Container, homes or any other share.
[[ "$SHARE" =~ ^ailab-[a-z0-9-]{1,40}$ ]] || { echo "refusing share name '$SHARE' (must match ^ailab-[a-z0-9-]+\$)" >&2; exit 2; }
[[ "$POOLID" =~ ^[1-9][0-9]*$ ]] || { echo "POOLID must be a positive integer" >&2; exit 2; }
[[ "$SIZE" =~ ^[1-9][0-9]*$ ]] || { echo "SIZE must be a positive integer (bytes)" >&2; exit 2; }
[[ "$SETTLE" =~ ^[0-9]+$ ]] || { echo "SETTLE must be a non-negative integer" >&2; exit 2; }

# The remote script is literal (single-quoted heredoc); only @SHARE@, @POOLID@, @SIZE@ and @SETTLE@ are substituted
# (all validated above), and {{QNAP_USER}}/{{QNAP_PW}} are filled in, shell-quoted, by qnap-ssh.py from .env.
remote=$(cat <<'EOF'
set -u
nfsd() { ps 2>/dev/null | awk '$NF=="[nfsd]"{print $1}' | sort -n | tr '\n' ' '; }
before=$(nfsd)
[ -n "$before" ] || { echo "FAIL: no [nfsd] threads visible to ps, so the restart guard would be blind; nothing done"; exit 5; }
guard() {  # every exit path: an nfsd change wins over any other status
  rc=$?; after=$(nfsd)
  echo "nfsd threads: $(echo $before | wc -w) before, $(echo $after | wc -w) after; identical: $([ "$before" = "$after" ] && echo yes || echo NO)"
  if [ "$before" != "$after" ]; then echo "WARNING: nfsd threads changed (NFS restarted?): check etcd now"; exit 3; fi
  exit $rc
}
trap guard EXIT
if [ -e /share/@SHARE@ ]; then
  echo "share @SHARE@ exists: verifying, not creating"
else
  qcli -l user={{QNAP_USER}} pw={{QNAP_PW}} saveauthsid=yes >/dev/null 2>&1 || { echo "FAIL: qcli login"; exit 6; }
  echo "== creating shared folder @SHARE@ (pool @POOLID@, thin, compress, no dedup, quota @SIZE@ bytes) =="
  out=$(qcli_sharedfolder -s sharename=@SHARE@ poolID=@POOLID@ comment=ailab-archive guest=deny compress=1 dedup=0 type=1 size=@SIZE@ 2>&1) || true
  echo "$out" | head -3
  echo "$out" | grep -qi ' ok' || { echo "FAIL: qcli did not report success"; exit 7; }
  i=0; while [ ! -e /share/@SHARE@ ] && [ $i -lt 20 ]; do sleep 3; i=$((i+1)); done
  [ "@SETTLE@" -gt 0 ] && { echo "watching nfsd for @SETTLE@ s"; sleep @SETTLE@; }
fi
[ -L /share/@SHARE@ ] || { echo "FAIL: /share/@SHARE@ is not the QNAP share symlink"; exit 4; }
real=$(readlink -f /share/@SHARE@)
case "$real" in /share/ZFS*_DATA/@SHARE@) ;; *) echo "FAIL: /share/@SHARE@ resolves to $real, not a ZFS share folder"; exit 4;; esac
ds=$(df -P "$real" | awk 'NR==2{print $1}')
case "$ds" in zpool1/zfs*) ;; *) echo "FAIL: $real is on $ds, not a zpool1 dataset"; exit 4;; esac
ls -ld "$real"
zfs list -H -o name,used,avail,refquota,compression "$ds"
probe=$(mktemp "$real/.write-probe.XXXXXX") && rm -f -- "$probe" && echo "write probe as $(id -un): OK" || { echo "FAIL: write probe"; exit 8; }
EOF
)
remote=${remote//@SHARE@/$SHARE}; remote=${remote//@POOLID@/$POOLID}; remote=${remote//@SIZE@/$SIZE}; remote=${remote//@SETTLE@/$SETTLE}
printf '%s\n' "$remote" | python scripts/qnap-ssh.py
