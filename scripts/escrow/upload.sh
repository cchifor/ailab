#!/bin/sh
# Owner escrow <-> Google Drive, through a throwaway rclone pod that mounts the off-site rclone config.
# Runs in the compose service escrow-up. Handles only already-encrypted files and the public README.
#   put  DEST FILE...            upload /out/FILE to DEST/FILE, read each back by sha256
#   move FROM TO FILE...         server-side move FROM/FILE -> TO/FILE, sha256 checked before and after; nothing deleted
#   sums DEST FILE...            print the sha256 of DEST/FILE (read-only)
# DEST/FROM/TO are gdrive:ailab-escrow[/subdir]. The plain `gdrive` remote is used on purpose: the crypt remote's key is in
# SOPS, so a crypt copy would need the age key to open the thing that holds the age key.
set -eu
umask 077
K="kubectl --context admin@ai -n backup-offsite"
EMPTY=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
die() { echo "FAILED: $*" >&2; exit 1; }
cmd=${1:-}; shift || true
case "$cmd" in put|move|sums) ;; *) die "usage: upload.sh put|move|sums ..." ;; esac
case "${1-}" in gdrive:ailab-escrow|gdrive:ailab-escrow/*) ;; *) die "the first location must be gdrive:ailab-escrow[/subdir]" ;; esac
[ "$cmd" != move ] || case "${2-}" in gdrive:ailab-escrow|gdrive:ailab-escrow/*) ;; *) die "move target must be gdrive:ailab-escrow[/subdir]" ;; esac

POD=escrow-upload-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
cleanup() { $K delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
sed "s/POD_NAME/$POD/" /tools/upload-pod.yaml | $K apply -f - >/dev/null || die "cannot create pod $POD"
$K wait --for=condition=Ready "pod/$POD" --timeout=180s >/dev/null || die "pod $POD not Ready"
# Every remote command runs with pipefail, from a config copy in the pod's RAM-backed /tmp.
X() { $K exec -i "$POD" -c rclone -- sh -c "set -eu -o pipefail; cp /config/rclone.conf /tmp/rclone.conf; export RCLONE_CONFIG=/tmp/rclone.conf; $1"; }
remotes=$(X 'rclone listremotes --long') || die "cannot list remotes"
printf '%s\n' "$remotes" | grep -q '^gdrive: *drive *$' || die "gdrive is not a plain drive remote"
rsum() {  # sha256 of a remote file, or fail: never the empty-input digest of a failed read
  s=$(X "rclone cat '$1' | sha256sum") || return 1
  s=${s%% *}
  printf '%s' "$s" | grep -Eq '^[0-9a-f]{64}$' && [ "$s" != "$EMPTY" ] || return 1
  printf '%s\n' "$s"
}
case "$cmd" in
put)
  DST=$1; shift
  for f in "$@"; do [ -s "/out/$f" ] || die "/out/$f missing or empty"; done
  for f in "$@"; do
    want=$(sha256sum "/out/$f") || die "cannot hash /out/$f"; want=${want%% *}
    $K exec -i "$POD" -c rclone -- sh -c "set -eu; cp /config/rclone.conf /tmp/rclone.conf; export RCLONE_CONFIG=/tmp/rclone.conf; rclone rcat --retries 3 '$DST/$f'" < "/out/$f" || die "upload of $f failed"
    got=$(rsum "$DST/$f") || die "read-back of $DST/$f failed"
    [ "$got" = "$want" ] || die "$DST/$f read back as $got, want $want"
    echo "OK    $DST/$f $got"
  done ;;
move)
  FROM=$1 TO=$2; shift 2
  for f in "$@"; do  # check every source before moving anything
    rsum "$FROM/$f" >/dev/null || die "cannot read $FROM/$f; nothing moved"
  done
  for f in "$@"; do
    want=$(rsum "$FROM/$f") || die "cannot read $FROM/$f"
    X "rclone moveto '$FROM/$f' '$TO/$f'" || die "move of $f failed"
    got=$(rsum "$TO/$f") || die "cannot read $TO/$f after the move"
    [ "$got" = "$want" ] || die "$TO/$f is $got after the move, want $want"
    echo "MOVED $FROM/$f -> $TO/$f $got"
  done ;;
sums)
  DST=$1; shift
  for f in "$@"; do s=$(rsum "$DST/$f") || die "cannot read $DST/$f"; echo "$s  $DST/$f"; done ;;
esac
X "rclone lsl gdrive:ailab-escrow" || die "cannot list gdrive:ailab-escrow"
