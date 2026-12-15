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
# never inside the state directory (compared by filesystem identity)
sp_outside_state "$dir" "${SP_BACKUP_STATE:-$HOME/.sp-backup}" || exit 1
conf="$dir/rclone.conf"
pending="$dir/rclone.conf.unverified"

docker build -q -t "$IMAGE" "$(sp_hostpath "$HERE/specpulse-readback-auth")" >/dev/null
# The network holds only this run's containers, and only the run that made it removes it (its labels name the run). A
# leftover is removed only if nothing is attached AND the run that made it is gone (a run between its containers has none
# attached); anything else refuses.
host="$(hostname 2>/dev/null || echo unknown)"
made_net=0
trap 'docker rm -f "$AUTH" >/dev/null 2>&1 || true; [ "$made_net" != 1 ] || docker network rm "$NET" >/dev/null 2>&1 || true' EXIT
trap 'exit 130' INT TERM HUP
if docker network inspect "$NET" >/dev/null 2>&1; then
  read -r n by_host by_pid _ < <(docker network inspect \
    -f '{{len .Containers}} {{or (index .Labels "sp.run-host") "-"}} {{or (index .Labels "sp.run-pid") "-"}}' "$NET") || true
  gone=0
  if [ "${by_pid:--}" = - ]; then gone=1
  elif [ "$by_host" = "$host" ] && [[ "$by_pid" =~ ^[0-9]+$ ]] && ! kill -0 "$by_pid" 2>/dev/null; then gone=1; fi
  [ "${n:-}" = 0 ] && [ "$gone" = 1 ] && docker network rm "$NET" >/dev/null ||
    { echo "FAIL network-in-use ($NET belongs to a run that is still active, or has containers attached)" >&2; exit 1; }
fi
docker network create --subnet "$SUBNET" --label "sp.run-host=$host" --label "sp.run-pid=$$" "$NET" >/dev/null
made_net=1

# 0 = verified, 3 = Google reports another grant (another scope or client), anything else = not verified; never published
# unless 0, and never deleted here (a misread answer must not cost the owner a second sign-in)
verify_file() {
  docker run "${HYG[@]}" --network "$NET" -v "$(sp_hostpath "$1"):/c/rclone.conf:ro" --entrypoint python3 "$IMAGE" \
    -I /opt/sp/verify_conf.py
}
wrong_grant() {
  echo "FAIL Google reports a grant other than drive.readonly for rclone's own client (what it reported is printed above)." \
       "$1 is kept and is never used. If that grant really is wider or another client's: delete $1, remove rclone's" \
       "access at https://myaccount.google.com/permissions, and authorize again. If what it reported IS drive.readonly for" \
       "client 202264815644.apps.googleusercontent.com, the check misread Google's answer: report it; do not authorize again." >&2
}
# verifies the pending file and only then publishes it under its final name
settle() {
  local rc=0
  verify_file "$pending" || rc=$?
  case "$rc" in
    0) mv -n "$pending" "$conf" && [ ! -e "$pending" ] || { echo "FAIL readback-conf-not-published" >&2; exit 1; }
       echo "Done. Attach $conf to the password manager entry. Read-back:" \
            "SP_RCLONE_CONF=$conf just sp-backup-readback <stamp> <manifest-sha256>" >&2 ;;
    3) wrong_grant "$pending"; exit 1 ;;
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
  [ "$rc" != 3 ] || wrong_grant "$conf"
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
# auth: authorize.py forwards the published port (53683) to rclone's loopback listener and runs `rclone authorize`: of
# rclone's logs only the sign-in link reaches the terminal (stderr), and a fixed code if it fails; its stdout, the paste
# block that holds the token, goes ONLY to the build container's stdin. (The blob is the requested scope, not a secret.)
docker run --name "$AUTH" "${HYG[@]}" --network "$NET" -p "127.0.0.1:${PORT}:53683" --entrypoint python3 "$IMAGE" \
    -I /opt/sp/authorize.py "$blob" |
  docker run -i "${HYG[@]}" --network none -v "$(sp_hostpath "$escrow"):/escrow:ro" \
    -v "$(sp_hostpath "$dir"):/out" --entrypoint python3 "$IMAGE" -I /opt/sp/build_conf.py ||
  { echo "FAIL authorization-not-completed (no config was written unless a PASS line says so)" >&2; exit 1; }
settle
