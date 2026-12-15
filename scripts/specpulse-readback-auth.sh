#!/usr/bin/env bash
# One-off, with the owner present: a READ-ONLY Google Drive authorization for `just sp-backup-readback` (SP_RCLONE_CONF,
# docs/runbooks/specpulse-hosted.md "Offline backup and restore drill"). It is independent of the cluster: its own token
# (scope drive.readonly) under rclone's built-in OAuth client, never the client or the token in rclone-offsite-config. The crypt
# password and salt come from the offline escrow file (ADR 0010).
#
#   SP_CRYPT_ESCROW=<escrow file> scripts/specpulse-readback-auth.sh     (just sp-readback-auth)         authorize, build, verify
#   scripts/specpulse-readback-auth.sh verify                           (just sp-readback-auth-verify)  verify again
#
# The owner's only step: open the printed http://127.0.0.1:53682/auth?state=... link in a browser ON THIS MACHINE, sign in with
# the Google account that holds `ailab-backups`, and allow rclone to "See and download all your Google Drive files".
#
# Output: <dir>/rclone.conf, where <dir> is SP_READBACK_DIR (default ~/.sp-readback), proved owner-only the same way as the
# state directory and never inside it (the tooling containers mount the state directory). The new config is written as
# rclone.conf.unverified and renamed to rclone.conf only once verified. Attach rclone.conf to the password manager entry; pass
# its path to the read-back as SP_RCLONE_CONF.
#
# Containers, on a network of this run's own, removed at exit: auth (rclone's callback published on 127.0.0.1 only; no escrow,
# no output directory); build (no network: the authorize output on stdin, the escrow read-only, writes the unverified file
# exclusively, keeps the refresh token only, prints only lengths); verify (verify_conf.py on a tmpfs copy: the read-back
# shape, the refresh token must work, the DECRYPTED backups must list, and Google must report exactly drive.readonly for
# rclone's client). The read-back runs the same verify before every download.
set -euo pipefail
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/specpulse-backup-lib.sh
. "$HERE/specpulse-backup-lib.sh"
IMAGE="$SP_READBACK_IMAGE"
RUN="$(date -u +%Y%m%dT%H%M%S)-$$"
NET="sp-readback-auth-net"
SUBNET="10.251.75.0/24"
PORT=53682 # rclone's fixed OAuth redirect is http://127.0.0.1:53682/; rclone listens on the container's loopback only
RUN_USER="$(id -u):$(id -g)"
AUTH="sp-auth-$RUN"
HYG=(--rm --log-driver=none --ulimit core=0 --read-only --cap-drop ALL --security-opt no-new-privileges
     --tmpfs /tmp:rw,noexec,nosuid,size=16m -e HOME=/tmp -e RCLONE_CONFIG=/tmp/none.conf --user "$RUN_USER")

mode="${1:-authorize}"
case "$mode" in authorize|verify) ;; *) echo "usage: $0 [verify]" >&2; exit 2 ;; esac
dir="$(sp_owner_only_dir "${SP_READBACK_DIR:-$HOME/.sp-readback}")" || exit 1
# never inside the state directory: compared by filesystem identity (-ef), so a differently cased path cannot slip past
state="${SP_BACKUP_STATE:-$HOME/.sp-backup}"
if [ -d "$state" ]; then
  a="$dir"
  while [ -n "$a" ] && [ "$a" != / ]; do
    if [ "$a" -ef "$state" ]; then echo "FAIL readback-dir-inside-the-state-directory" >&2; exit 1; fi
    a="${a%/*}"
  done
fi
conf="$dir/rclone.conf"
pending="$dir/rclone.conf.unverified"

docker build -q -t "$IMAGE" "$(sp_hostpath "$HERE/specpulse-readback-auth")" >/dev/null
# the network holds only this run's containers: a leftover with nothing attached is replaced, one in use refuses
if docker network inspect "$NET" >/dev/null 2>&1; then
  [ "$(docker network inspect -f '{{len .Containers}}' "$NET")" = 0 ] && docker network rm "$NET" >/dev/null ||
    { echo "FAIL network-in-use ($NET has containers attached; is another run active?)" >&2; exit 1; }
fi
trap 'docker rm -f "$AUTH" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true' EXIT
trap 'exit 130' INT TERM HUP
docker network create --subnet "$SUBNET" "$NET" >/dev/null

# 0 = verified, 3 = the grant itself is wrong (another scope or client), anything else = not verified (kept for a retry)
verify_file() {
  docker run "${HYG[@]}" --network "$NET" -v "$(sp_hostpath "$1"):/c/rclone.conf:ro" --entrypoint python3 "$IMAGE" \
    -I /opt/sp/verify_conf.py
}
# verifies the pending file and only then publishes it under its final name; a wrong grant is deleted
settle() {
  local rc=0
  verify_file "$pending" || rc=$?
  case "$rc" in
    0) mv -n "$pending" "$conf" && [ ! -e "$pending" ] || { echo "FAIL readback-conf-not-published" >&2; exit 1; }
       echo "Done. Attach $conf to the password manager entry. Read-back:" \
            "SP_RCLONE_CONF=$conf just sp-backup-readback <stamp> <manifest-sha256>" >&2 ;;
    3) rm -f "$pending"
       echo "FAIL the grant is not the read-only one this needs, so the config was deleted. Remove rclone's access at" \
            "https://myaccount.google.com/permissions, then authorize again." >&2
       exit 1 ;;
    *) echo "FAIL $pending is NOT verified and is not used. Retry with '$0 verify'; if it keeps failing, delete it and" \
            "authorize again." >&2
       exit 1 ;;
  esac
}

if [ "$mode" = verify ]; then
  if [ -f "$pending" ]; then settle; exit; fi
  [ -f "$conf" ] || { echo "FAIL no-readback-conf ($conf)" >&2; exit 1; }
  rc=0; verify_file "$conf" || rc=$?
  [ "$rc" = 0 ] && exit 0
  [ "$rc" = 3 ] && echo "FAIL the grant is not the read-only one: delete $conf and remove rclone's access at https://myaccount.google.com/permissions" >&2
  exit 1
fi

escrow="${SP_CRYPT_ESCROW:?set SP_CRYPT_ESCROW to the offline rclone crypt escrow file (crypt_password, crypt_salt)}"
[ -f "$escrow" ] && [ -r "$escrow" ] || { echo "FAIL escrow-unreadable" >&2; exit 1; }
# absolute before the sign-in: docker would take a bare relative name for a named volume
escrow="$(cd "$(dirname "$escrow")" && pwd -P)/$(basename "$escrow")"
[ -f "$escrow" ] || { echo "FAIL escrow-unreadable" >&2; exit 1; }
for f in "$conf" "$pending"; do
  [ ! -e "$f" ] || { echo "FAIL readback-conf-exists ($f): already authorized; '$0 verify' checks it" >&2; exit 1; }
done

# rclone's own client and the read-only scope, as the config blob `rclone authorize` takes (base64 JSON without padding)
blob="$(printf '%s' '{"scope":"drive.readonly"}' | base64 | tr -d '=\n')"
echo "Open the http://127.0.0.1:${PORT}/auth?state=... link printed below in a browser on THIS machine, sign in with the" \
     "Google account that holds ailab-backups, and allow read-only access. Waiting up to 15 minutes." >&2
# auth: socat forwards the published port to rclone's loopback listener. rclone logs (the link, progress) go to stderr, the
# terminal; its stdout, the paste block that holds the token, goes ONLY to the build container's stdin.
docker run --name "$AUTH" "${HYG[@]}" --network "$NET" -p "127.0.0.1:${PORT}:53683" -e "BLOB=$blob" --entrypoint sh "$IMAGE" -c '
    socat TCP-LISTEN:53683,fork,reuseaddr TCP:127.0.0.1:53682 &
    timeout 900 rclone authorize drive "$BLOB" --auth-no-open-browser' |
  docker run -i "${HYG[@]}" --network none -v "$(sp_hostpath "$escrow"):/escrow:ro" \
    -v "$(sp_hostpath "$dir"):/out" --entrypoint python3 "$IMAGE" -I /opt/sp/build_conf.py ||
  { echo "FAIL authorization-not-completed (no config was written unless a PASS line says so)" >&2; exit 1; }
settle
