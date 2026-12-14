#!/usr/bin/env bash
# Hosted SpecPulse offline backup and restore drill (phase 2.5). Driven by the `sp-*` just recipes. The host runs only
# this script, docker and git: every tool runs in the pinned tooling image, in one of three roles.
#   keygen     network-disabled; prints the public key to stderr and the private identity to stdout ONLY
#   decryptor  network-disabled; no kubeconfig, no checkout; key from the clipboard via stdin; plaintext to stdout
#   tooling    kubectl, age (public key only), python; the kubeconfig read-only
# Every container that sees plaintext or the key gets: no log driver, memory-backed scratch, no core dumps.
# plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md
set -euo pipefail
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${SP_BACKUP_IMAGE:-sp-backup-tools:local}"
# Sets live OUTSIDE any worktree, owner-only. Never inside the repository.
STATE="${SP_BACKUP_STATE:-$HOME/.sp-backup}"
NET="sp-backup-net"
SUBNET="10.251.77.0/24"
KUBECONFIG_HOST="${SP_KUBECONFIG:-$HOME/.kube/config}"
SOPS_IMAGE="ghcr.io/getsops/sops@sha256:c004663671f8443f08bcff4ee2f292468c7ce0faff3098aa3955028cc0d66672"

# The shared hygiene flags: one set, used by every role.
# shellcheck disable=SC2054  # the commas are tmpfs mount options, not array separators
HYGIENE=(--rm --log-driver=none --ulimit core=0 --read-only --cap-drop ALL --security-opt no-new-privileges
         --tmpfs /tmp:rw,noexec,nosuid,size=64m --tmpfs /home/sp:rw,noexec,nosuid,size=64m --user 10001:10001)

ensure_net() {
  docker network inspect "$NET" >/dev/null 2>&1 || docker network create --subnet "$SUBNET" "$NET" >/dev/null
}

run_keygen() {
  docker run -i "${HYGIENE[@]}" --network none "$IMAGE" python -I -m specpulse_backup.keygen
}

run_decryptor() {  # $1 = ciphertext file on the host, read-only; the key arrives on stdin
  local f="$1"
  docker run -i "${HYGIENE[@]}" --network none --tmpfs /key:rw,noexec,nosuid,size=1m \
    -v "$f:/in/artifact.age:ro" "$IMAGE" sh -c 'umask 077; cat > /key/id; exec age -d -i /key/id /in/artifact.age'
}

run_tooling() {  # kubeconfig read-only; the state directory holds the sets
  ensure_net
  docker run -i "${HYGIENE[@]}" --network "$NET" -v "$KUBECONFIG_HOST:/kube/config:ro" -e KUBECONFIG=/kube/config \
    -v "$STATE:/state" "$IMAGE" python -I -m specpulse_backup.cli "$@"
}

clipboard_guard() {
  # The private key crosses the clipboard exactly once per transfer. History and cloud sync must be off.
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*)
      powershell.exe -NoProfile -Command '
        $k = "HKCU:\Software\Microsoft\Clipboard"
        $h = (Get-ItemProperty $k -ErrorAction SilentlyContinue).EnableClipboardHistory
        $c = (Get-ItemProperty $k -ErrorAction SilentlyContinue).EnableCloudClipboard
        if ($h -eq 1 -or $c -eq 1) { exit 1 }' || { echo "REFUSED: clipboard history or cloud clipboard is on" >&2; return 1; } ;;
    *) [ "${SP_CLIPBOARD_OK:-}" = 1 ] || { echo "REFUSED: set SP_CLIPBOARD_OK=1 after disabling clipboard history" >&2; return 1; } ;;
  esac
}
clip_get() { case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) powershell.exe -NoProfile -Command 'Get-Clipboard -Raw';; Darwin) pbpaste;; *) xclip -o -selection clipboard;; esac; }
clip_set() { case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) clip.exe;; Darwin) pbcopy;; *) xclip -selection clipboard;; esac; }
clip_clear() { printf '' | clip_set || true; }

usage() { echo "usage: $0 build|keygen|baseline|stopped BASE_SHA|check [--start-clock]|backup RECIPIENT|upload STAMP|readback STAMP MANIFEST_SHA256|drill STAMP MANIFEST_SHA256|drill-down" >&2; exit 2; }

REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
LAYERS="kubernetes/apps/specpulse-hosted"
RECIPIENTS="$REPO/$LAYERS/backup/recipients.txt"
DC="sp-dataclient"

RCLONE_IMAGE="rclone/rclone:1.76.1"
run_rclone() {  # ciphertext only: the hygiene flags apply all the same; credentials arrive on stdin or a read-only file
  ensure_net
  docker run -i "${HYGIENE[@]}" --network "$NET" --entrypoint sh "$@"
}

# The data client: a drill-scoped credential only (Role: get/list pods, create pods/exec, in the drill namespace). Its
# kubeconfig lives in tmpfs and is piped in from the admin container; it never sees the admin kubeconfig.
start_dataclient() {
  ensure_net
  docker rm -f "$DC" >/dev/null 2>&1 || true
  docker run -d --name "$DC" "${HYGIENE[@]}" --network "$NET" --tmpfs /kube:rw,noexec,nosuid,size=1m \
    -e KUBECONFIG=/kube/config "$IMAGE" sleep 7200 >/dev/null
  run_tooling drill-token | docker exec -i "$DC" sh -c 'umask 077; cat > /kube/config'
}
stop_dataclient() { docker rm -f "$DC" >/dev/null 2>&1 || true; }
dc() { docker exec -i "$DC" python -I -m specpulse_backup.cli "$@"; }

valid_stamp() { case "$1" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) echo "FAIL bad-stamp" >&2; exit 1;; esac; }

[ $# -ge 1 ] || usage
cmd="$1"; shift
case "$cmd" in
  build)    docker build -q -t "$IMAGE" "$HERE/specpulse_backup" ;;
  keygen)   clipboard_guard; trap clip_clear EXIT
            run_keygen | clip_set
            echo "The private identity is on the clipboard. Paste it into the password manager entry, then press Enter." >&2
            read -r _ ; clip_clear; trap - EXIT
            echo "Commit the public recipient to $LAYERS/backup/recipients.txt and have the owner confirm it out of band." >&2 ;;
  baseline) # BEFORE the first stop commit: resolve the installer Job from the APPLIED install revision
            sha="$(run_tooling revisions | awk '$1=="specpulse-hosted-install"{print $2}' | sed 's/.*sha1://')"
            git -C "$REPO" show "$sha:$LAYERS/install/job.yaml" | run_tooling baseline ;;
  stopped)  # after BOTH stop commits: only replica counts may differ between the baseline and now
            base="$1"; now="$(git -C "$REPO" rev-parse origin/main)"
            revs="$(run_tooling revisions | awk '{print $1"="$2}')"
            git -C "$REPO" diff "$base" "$now" -- "$LAYERS" | run_tooling stopped $revs ;;
  check)    run_tooling check "$@" ;;
  backup)   [ -f "$RECIPIENTS" ] || { echo "FAIL no-recipients-file (the owner has not generated the key yet)" >&2; exit 1; }
            confirm="$1"; shift
            stamp="$(date -u +%Y%m%dT%H%M%SZ)"
            mkdir -p "$STATE/sets"; chmod 700 "$STATE" 2>/dev/null || true
            rev() { git -C "$REPO" log -1 --format=%H -- "$LAYERS/$1"; }
            run_tooling backup "$stamp" --confirm-recipient "$confirm" \
              --sops-rev "keys=$(rev install/specpulse-hosted-keys.sops.yaml)" \
              --sops-rev "install=$(rev identity/specpulse-hosted-install.sops.yaml)" \
              --sops-rev "google=$(rev app/specpulse-hosted-google.sops.yaml)" < "$RECIPIENTS" ;;
  upload)   # Ciphertext to the dedicated bucket with a bucket-scoped uploader key. The clipboard holds two lines: access
            # key id, secret. Copies in two passes (data files, then COMPLETE last); a generation is never overwritten.
            stamp="$1"; valid_stamp "$stamp"; clipboard_guard; trap clip_clear EXIT
            [ -f "$STATE/sets/$stamp/COMPLETE" ] || { echo "FAIL set-not-complete" >&2; exit 1; }
            clip_get | run_rclone -v "$STATE/sets/$stamp:/in:ro" "$RCLONE_IMAGE" -c '
              set -eu; read -r ak; read -r sk
              export RCLONE_CONFIG_SPUP_TYPE=s3 RCLONE_CONFIG_SPUP_PROVIDER=Other RCLONE_CONFIG_SPUP_REGION=us-east-1 \
                RCLONE_CONFIG_SPUP_FORCE_PATH_STYLE=true RCLONE_CONFIG_SPUP_ENDPOINT=https://192.168.1.225:7070 \
                RCLONE_CONFIG_SPUP_ACCESS_KEY_ID="$ak" RCLONE_CONFIG_SPUP_SECRET_ACCESS_KEY="$sk" \
                RCLONE_NO_CHECK_CERTIFICATE=true RCLONE_CONFIG=/dev/null
              dst="spup:specpulse-backups/'"$stamp"'"
              rclone copy /in "$dst" --immutable --exclude COMPLETE
              rclone check /in "$dst" --one-way --size-only --exclude COMPLETE
              rclone copy /in "$dst" --immutable --include COMPLETE
              echo "PASS uploaded"'
            clip_clear; trap - EXIT
            echo "Now start the leg: kubectl --context admin@ai -n backup-offsite create job rclone-specpulse-$stamp --from=cronjob/rclone-specpulse" ;;
  readback) # A FRESH download from Drive into an empty directory with an independently recoverable rclone config
            # (SP_RCLONE_CONF: Drive authorization and the crypt password/salt, ADR 0010), then the owner's digest.
            stamp="$1"; want="$2"; valid_stamp "$stamp"; dest="$STATE/readback/$stamp"
            [ ! -e "$dest" ] || { echo "FAIL readback-dir-exists" >&2; exit 1; }
            mkdir -p "$dest"
            run_rclone -v "${SP_RCLONE_CONF:?}:/c/rclone.conf:ro" -v "$dest:/out" "$RCLONE_IMAGE" -c \
              "cp /c/rclone.conf /tmp/rc.conf && RCLONE_CONFIG=/tmp/rc.conf rclone copy gdrive-crypt:specpulse-backups/$stamp /out --immutable"
            [ -f "$dest/COMPLETE" ] || { echo "FAIL readback-no-marker" >&2; exit 1; }
            got="$(sha256sum "$dest/manifest.age" | cut -d' ' -f1)"
            [ "$got" = "$want" ] || { echo "FAIL readback-manifest-digest" >&2; exit 1; }
            for f in pg control customers; do [ -s "$dest/$f.age" ] || { echo "FAIL readback-missing-$f" >&2; exit 1; }; done
            echo "PASS readback (compare each object's size and sha256 with the decrypted manifest in the drill)" ;;
  drill)    stamp="$1"; want="$2"; valid_stamp "$stamp"
            clipboard_guard; trap 'clip_clear; stop_dataclient' EXIT
            set -o pipefail
            got="$(sha256sum "$STATE/sets/$stamp/manifest.age" | cut -d' ' -f1)"
            [ "$got" = "$want" ] || { echo "FAIL manifest-digest-mismatch" >&2; exit 1; }
            clip_get | run_decryptor "$STATE/sets/$stamp/manifest.age" | run_tooling drill-up "$stamp"
            start_dataclient
            clip_get | run_decryptor "$STATE/sets/$stamp/manifest.age" | dc drill-manifest "$stamp"
            # Secrets: the three recorded SOPS Secrets are recovered from Git at their recorded revisions and DECRYPTED
            # with the estate identity (never printed), then streamed to the drill pod's memory-backed /run/secrets.
            for name in policy clients root; do
              sopsfile="$LAYERS/install/specpulse-hosted-keys.sops.yaml"
              git -C "$REPO" show "$(git -C "$REPO" log -1 --format=%H -- "$sopsfile"):$sopsfile" |
                docker run -i "${HYGIENE[@]}" --network none -v "${SP_SOPS_AGE_KEY:?}:/k/key:ro" \
                  -e SOPS_AGE_KEY_FILE=/k/key --entrypoint sops "$SOPS_IMAGE" decrypt --extract "[\"stringData\"][\"$name\"]" --input-type yaml --output-type binary /dev/stdin |
                dc drill-secret "$name"
            done
            # Pass 1 authenticates and hashes each ciphertext completely; pass 2 feeds the restore. Gated in order.
            for art in pg control customers; do
              clip_get | run_decryptor "$STATE/sets/$stamp/$art.age" | dc drill-hash "$art"
              clip_get | run_decryptor "$STATE/sets/$stamp/$art.age" | dc drill-feed "$art"
            done
            dc drill-verify ;;
  drill-down) stop_dataclient; run_tooling drill-down "$@" ;;
  *) usage ;;
esac
