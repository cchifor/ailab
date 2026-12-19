#!/bin/sh
# Upload already-encrypted escrow files (and the public README) to the PLAIN Drive remote of the off-site rclone config,
# then read each one back by sha256. Runs in the compose service escrow-k. Never handles a plaintext secret.
#   usage: sh /tools/upload.sh gdrive:ailab-escrow FILE...      (FILE = names under /out)
#   move:  sh /tools/upload.sh --supersede gdrive:ailab-escrow SUBDIR FILE...   (server-side move into SUBDIR, nothing deleted)
# Why the plain remote: the crypt remote's key is itself in SOPS, so a crypt copy would need the age key to open the
# thing that holds the age key. The files are age-encrypted already.
set -eu
K="kubectl --context admin@ai -n backup-offsite"
MODE=upload
[ "${1-}" = --supersede ] && { MODE=supersede; shift; }
DST=$1; shift
SUB=
[ "$MODE" = supersede ] && { SUB=$1; shift; }
case "$DST" in gdrive:*) ;; *) echo "only gdrive: destinations"; exit 2 ;; esac

$K delete pod escrow-upload --ignore-not-found --wait=true >/dev/null
$K apply -f /tools/upload-pod.yaml >/dev/null
trap '$K delete pod escrow-upload --ignore-not-found --wait=true >/dev/null' EXIT
$K wait --for=condition=Ready pod/escrow-upload --timeout=180s >/dev/null
X() { $K exec -i escrow-upload -c rclone -- sh -c "cp /config/rclone.conf /tmp/rclone.conf; export RCLONE_CONFIG=/tmp/rclone.conf; $1"; }
X 'rclone listremotes --long' | grep -q '^gdrive: *drive *$' || { echo "gdrive is not a plain drive remote"; exit 4; }

RC=0
for f in "$@"; do
  if [ "$MODE" = supersede ]; then
    want=$(X "rclone cat $DST/$f | sha256sum" | cut -d' ' -f1)
    X "rclone moveto $DST/$f $DST/$SUB/$f"
    got=$(X "rclone cat $DST/$SUB/$f | sha256sum" | cut -d' ' -f1)
    if [ "$got" = "$want" ]; then echo "MOVED $f -> $SUB/ $got"; else echo "BAD   $f want=$want got=$got"; RC=1; fi
  else
    want=$(sha256sum "/out/$f" | cut -d' ' -f1)
    X "rclone rcat --retries 3 $DST/$f" < "/out/$f"
    got=$(X "rclone cat $DST/$f | sha256sum" | cut -d' ' -f1)
    if [ "$got" = "$want" ]; then echo "OK    $f $want"; else echo "BAD   $f want=$want got=$got"; RC=1; fi
  fi
done
X "rclone lsl $DST"
exit $RC
