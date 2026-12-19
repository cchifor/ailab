#!/bin/sh
# Owner escrow <-> Google Drive, through a throwaway rclone pod that mounts the off-site rclone config.
# Runs in the compose service escrow-up. Handles only already-encrypted files and the public README.
#   localsums FILE...          print "<sha256>  FILE" for ESCROW_DIR/FILE (no pod). Use it for files you verified locally.
#   sums DEST FILE...          print "<sha256>  FILE" for DEST/FILE (read-only). All or nothing: prints only if every
#                              read succeeded, so a redirect never leaves a partial but well-formed sums file.
#   put  DEST FILE...          upload ESCROW_DIR/FILE to DEST/FILE, then read each back by sha256. Never overwrites: a
#                              file already at DEST with the same digest counts as done; a different one is refused.
#   move FROM TO SUMSFILE      server-side move of every file in ESCROW_DIR/SUMSFILE ("<sha256>  FILE" lines), FROM -> TO.
#                              Resumable: a file already at TO with the expected digest counts as moved. Refuses a file
#                              present at both ends, a digest mismatch, or a file at neither end, before moving anything.
# Nothing is ever deleted. Locations are gdrive:ailab-escrow[/subdir]. The plain `gdrive` remote is used on purpose: the
# crypt remote's key is in SOPS, so a crypt copy would need the age key to open the thing that holds the age key.
set -eu
umask 077
K="${ESCROW_KUBECTL:-kubectl} --context admin@ai -n backup-offsite"
OUT=${ESCROW_OUT:-/out}
TOOLS=${ESCROW_TOOLS:-/tools}
EMPTY=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
die() { echo "FAILED: $*" >&2; exit 1; }
loc() { printf '%s' "$1" | grep -Eq '^gdrive:ailab-escrow(/[A-Za-z0-9._-]+)?$' || die "bad location $1 (want gdrive:ailab-escrow[/subdir])"; }
fname() { printf '%s' "$1" | grep -Eq '^[A-Za-z0-9._-]+$' || die "bad file name $1"; }
lsum() { s=$(sha256sum "$OUT/$1") || return 1; printf '%s\n' "${s%% *}"; }
cmd=${1:-}; [ $# -gt 0 ] && shift
case "$cmd" in
  localsums) [ $# -ge 1 ] || die "usage: upload.sh localsums FILE..." ;;
  put|sums) [ $# -ge 2 ] || die "usage: upload.sh $cmd DEST FILE..."; loc "$1" ;;
  move) [ $# -eq 3 ] || die "usage: upload.sh move FROM TO SUMSFILE"; loc "$1"; loc "$2"; fname "$3"
        [ "$1" != "$2" ] || die "FROM and TO are the same" ;;
  *) die "usage: upload.sh localsums|sums|put|move ..." ;;
esac
case "$cmd" in
  localsums) for f in "$@"; do fname "$f"; done ;;
  put|sums) first=1; for f in "$@"; do [ $first = 1 ] && { first=0; continue; }; fname "$f"; done ;;
esac

if [ "$cmd" = localsums ]; then
  buf=
  for f in "$@"; do
    [ -s "$OUT/$f" ] || die "$f missing or empty in ESCROW_DIR"
    s=$(lsum "$f") || die "cannot hash $f"
    buf="$buf$s  $f
"
  done
  printf '%s' "$buf"
  exit 0
fi

POD=escrow-upload-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
cleanup() { $K delete pod "$POD" --ignore-not-found --wait=true >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'exit 130' INT TERM
sed "s/POD_NAME/$POD/" "$TOOLS/upload-pod.yaml" | $K apply -f - >/dev/null || die "cannot create pod $POD"
$K wait --for=condition=Ready "pod/$POD" --timeout=180s >/dev/null || die "pod $POD not Ready"
# Every remote command runs with pipefail, from a config copy in the pod's RAM-backed /tmp.
# kubectl exec -i forwards stdin, so every call that does not upload gets </dev/null.
X() { $K exec -i "$POD" -c rclone -- sh -c "set -eu -o pipefail; cp /config/rclone.conf /tmp/rclone.conf; export RCLONE_CONFIG=/tmp/rclone.conf; $1"; }
remotes=$(X 'rclone listremotes --long' </dev/null) || die "cannot list remotes"
printf '%s\n' "$remotes" | grep -q '^gdrive: *drive *$' || die "gdrive is not a plain drive remote"
rsum() {  # sha256 of a remote file, or fail: never the empty-input digest of a failed read
  s=$(X "rclone cat '$1' | sha256sum" </dev/null) || return 1
  s=${s%% *}
  printf '%s' "$s" | grep -Eq '^[0-9a-f]{64}$' && [ "$s" != "$EMPTY" ] || return 1
  printf '%s\n' "$s"
}
lsdir() {  # file names directly in a remote dir; empty for a dir that does not exist (rclone exit 3); fail otherwise
  if out=$(X "rclone lsf --files-only '$1'" </dev/null); then printf '%s\n' "$out"
  else rc=$?; [ "$rc" -eq 3 ] || return 1; fi
}
has() { printf '%s\n' "$1" | grep -Fxq "$2"; }

case "$cmd" in
put)
  DST=$1; shift
  for f in "$@"; do [ -s "$OUT/$f" ] || die "$OUT/$f missing or empty"; done
  there=$(lsdir "$DST") || die "cannot list $DST"
  for f in "$@"; do  # preflight: refuse before uploading anything if any name is taken by different content
    if has "$there" "$f"; then
      want=$(lsum "$f") || die "cannot hash $f"
      got=$(rsum "$DST/$f") || die "cannot read $DST/$f"
      [ "$got" = "$want" ] || die "$DST/$f already exists with different content; refusing to overwrite (move it aside first)"
    fi
  done
  for f in "$@"; do
    want=$(lsum "$f") || die "cannot hash $f"
    if has "$there" "$f"; then echo "DONE  $DST/$f (already there, same digest)"; continue; fi
    X "rclone rcat --retries 3 '$DST/$f'" < "$OUT/$f" || die "upload of $f failed"
    got=$(rsum "$DST/$f") || die "read-back of $DST/$f failed"
    [ "$got" = "$want" ] || die "$DST/$f read back as $got, want $want"
    echo "OK    $DST/$f $got"
  done
  X "rclone lsl '$DST'" </dev/null || die "cannot list $DST" ;;
sums)
  DST=$1; shift
  buf=
  for f in "$@"; do
    s=$(rsum "$DST/$f") || die "cannot read $DST/$f; no sums printed"
    buf="$buf$s  $f
"
  done
  printf '%s' "$buf" ;;
move)
  FROM=$1 TO=$2 SUMS=$OUT/$3
  [ -s "$SUMS" ] || die "$3 missing or empty"
  src=$(lsdir "$FROM") || die "cannot list $FROM"
  dst=$(lsdir "$TO") || die "cannot list $TO"
  todo=
  while IFS= read -r line <&3 || [ -n "$line" ]; do  # preflight (fd 3: kubectl exec -i must not eat the list)
    line=$(printf '%s' "$line" | tr -d '\r'); [ -n "$line" ] || continue
    want=${line%% *}; f=${line##* }
    printf '%s' "$want" | grep -Eq '^[0-9a-f]{64}$' || die "malformed line in $3"
    fname "$f"
    if has "$src" "$f" && has "$dst" "$f"; then die "$f is at both $FROM and $TO; resolve by hand"
    elif has "$src" "$f"; then
      got=$(rsum "$FROM/$f") || die "cannot read $FROM/$f"
      [ "$got" = "$want" ] || die "$FROM/$f is $got, the sums file says $want"
      todo="$todo $want:$f"
    elif has "$dst" "$f"; then
      got=$(rsum "$TO/$f") || die "cannot read $TO/$f"
      [ "$got" = "$want" ] || die "$TO/$f is $got, the sums file says $want"
      echo "DONE  $f (already at $TO)"
    else die "$f is at neither $FROM nor $TO"
    fi
  done 3< "$SUMS"
  for e in $todo; do
    want=${e%%:*} f=${e#*:}
    X "rclone moveto '$FROM/$f' '$TO/$f'" </dev/null || die "move of $f failed; re-run the same command to resume"
    got=$(rsum "$TO/$f") || die "cannot read $TO/$f after the move"
    [ "$got" = "$want" ] || die "$TO/$f is $got after the move, want $want"
    echo "MOVED $FROM/$f -> $TO/$f $got"
  done
  X "rclone lsl gdrive:ailab-escrow" </dev/null || die "cannot list gdrive:ailab-escrow" ;;
esac
