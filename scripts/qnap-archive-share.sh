#!/usr/bin/env bash
# Create the ailab archive share on the QNAP: a thin, compressed shared folder on zpool1 for evidence archives and
# other write-once copies (runbook qnap-storage-setup.md § "Archive share"). Idempotent.
#
# It changes NO network setting, NO NFS or SMB export and NO existing share. pve-nfs holds the control-plane disks
# (ADR 0043), so an NFS server restart would stall all three etcd members at once: the script records the nfsd
# threads before and after and exits 3 if they changed, so the operator checks etcd at once.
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
case "$SHARE" in pve-nfs|Public|Container|homes|"") echo "refusing share name '$SHARE'" >&2; exit 2;; esac
case "$SHARE$POOLID$SIZE" in *[!A-Za-z0-9-]*) echo "unsafe characters in SHARE/POOLID/SIZE" >&2; exit 2;; esac

# The remote script is literal (single-quoted heredoc); only @SHARE@, @POOLID@ and @SIZE@ are substituted, and
# {{QNAP_USER}}/{{QNAP_PW}} are filled in by qnap-ssh.py from .env (never on this machine's command line).
remote=$(cat <<'EOF'
set -e
nfsd() { ps 2>/dev/null | awk '$NF=="[nfsd]"{print $1}' | sort -n | tr '\n' ' '; }
before=$(nfsd)
qcli -l user={{QNAP_USER}} pw={{QNAP_PW}} saveauthsid=yes >/dev/null 2>&1
if [ -e /share/@SHARE@ ]; then
  echo "share @SHARE@ already exists"
else
  echo "== creating shared folder @SHARE@ (pool @POOLID@, thin, compress, no dedup, quota @SIZE@ bytes) =="
  qcli_sharedfolder -s sharename=@SHARE@ poolID=@POOLID@ comment=ailab-archive guest=deny compress=1 dedup=0 type=1 size=@SIZE@ 2>&1 | head -2
  i=0; while [ ! -e /share/@SHARE@ ] && [ $i -lt 20 ]; do sleep 3; i=$((i+1)); done
fi
after=$(nfsd)
echo "nfsd threads before=[$before] after=[$after]"
[ -n "$before" ] || echo "note: ps showed no [nfsd] threads, so the restart guard is blind on this run"
[ -e /share/@SHARE@ ] || { echo "FAIL: /share/@SHARE@ did not appear"; exit 4; }
real=$(readlink -f /share/@SHARE@)
ls -ld "$real"
zfs list -H -o name,used,avail,quota,compression "$(df -P "$real" | awk 'NR==2{print $1}')"
probe="$real/.write-probe.$$"; : > "$probe" && rm -f "$probe" && echo "write probe as $(id -un): OK"
[ "$before" = "$after" ] || { echo "WARNING: nfsd threads changed (NFS restarted): check etcd now"; exit 3; }
EOF
)
remote=${remote//@SHARE@/$SHARE}; remote=${remote//@POOLID@/$POOLID}; remote=${remote//@SIZE@/$SIZE}
printf '%s\n' "$remote" | python scripts/qnap-ssh.py
