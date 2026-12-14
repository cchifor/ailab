#!/usr/bin/env bash
# Hosted SpecPulse offline backup and restore drill (phase 2.5). Driven by the `sp-*` just recipes. The host runs only
# this script, docker and git: every tool runs in the pinned tooling image, in one of these roles.
#   keygen     network-disabled; prints the public key to stderr and the private identity to stdout ONLY
#   decryptor  network-disabled; no kubeconfig, no checkout; the key is ingested ONCE into its tmpfs, then the clipboard is cleared
#   tooling    kubectl, age (public key only), python; the kubeconfig read-only; the cluster identity is checked first
# Every container that sees plaintext or the key gets: no log driver, memory-backed scratch, no core dumps.
# plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md
set -euo pipefail
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/specpulse-backup-lib.sh
. "$HERE/specpulse-backup-lib.sh"
IMAGE="${SP_BACKUP_IMAGE:-sp-backup-tools:local}"
REPO="${SP_REPO:-$(git -C "$HERE" rev-parse --show-toplevel)}"
LAYERS="kubernetes/apps/specpulse-hosted"
RECIPIENTS="$REPO/$LAYERS/backup/recipients.txt"
CLUSTER_ID_FILE="$REPO/$LAYERS/backup/cluster-id.txt"
NET="sp-backup-net"
SUBNET="10.251.77.0/24"
KUBECONFIG_HOST="${SP_KUBECONFIG:-$HOME/.kube/config}"
SOPS_IMAGE="ghcr.io/getsops/sops@sha256:c004663671f8443f08bcff4ee2f292468c7ce0faff3098aa3955028cc0d66672"
RCLONE_IMAGE="rclone/rclone:1.76.1"
DC="sp-dataclient"
DEC="sp-decryptor"

# The shared hygiene flags: one set, used by every role.
# shellcheck disable=SC2054  # the commas are tmpfs mount options, not array separators
HYGIENE=(--rm --log-driver=none --ulimit core=0 --read-only --cap-drop ALL --security-opt no-new-privileges
         --tmpfs /tmp:rw,noexec,nosuid,size=64m --tmpfs /home/sp:rw,noexec,nosuid,size=64m --user 10001:10001)

usage() { echo "usage: $0 build|keygen|baseline|clock-start|stopped BASE FIRST SECOND|check|backup RECIPIENT|upload STAMP|readback STAMP MANIFEST_SHA256|drill STAMP MANIFEST_SHA256|drill-down" >&2; exit 2; }

ensure_net() {
  docker network inspect "$NET" >/dev/null 2>&1 || docker network create --subnet "$SUBNET" "$NET" >/dev/null
}

run_keygen() {
  docker run -i "${HYGIENE[@]}" --network none "$IMAGE" python -I -m specpulse_backup.keygen
}

# Admin tooling: the kubeconfig read-only, the state directory, and the committed cluster identity the context must match.
run_tooling() {
  ensure_net
  [ -s "$CLUSTER_ID_FILE" ] || { echo "FAIL no-committed-cluster-id" >&2; return 1; }
  docker run -i "${HYGIENE[@]}" --network "$NET" -v "$(sp_hostpath "$KUBECONFIG_HOST"):/kube/config:ro" -e KUBECONFIG=/kube/config \
    -e "SP_EXPECTED_CLUSTER=$(tr -d '[:space:]' < "$CLUSTER_ID_FILE")" -e SP_STATE=/state \
    -v "$STATE_MOUNT:/state" "$IMAGE" python -I -m specpulse_backup.cli "$@"
}

clipboard_guard() {
  # The private key crosses the clipboard once. History and cloud sync must be off.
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
clip_is_empty() { [ -z "$(clip_get | tr -d '[:space:]')" ]; }

# The decryptor holds the key for the drill: ingested ONCE from the clipboard into its tmpfs, then the clipboard is cleared
# and verified empty. Later decryptions are `docker exec` into this container; it has no network, kubeconfig or checkout.
start_decryptor() {
  clipboard_guard
  docker rm -f "$DEC" >/dev/null 2>&1 || true
  docker run -d --name "$DEC" "${HYGIENE[@]}" --network none --tmpfs /key:rw,noexec,nosuid,size=1m "$IMAGE" sleep 7200 >/dev/null
  clip_get | docker exec -i "$DEC" sh -c 'umask 077; cat > /key/id'
  clip_clear
  clip_is_empty || { echo "FAIL clipboard-not-cleared" >&2; return 1; }
  docker exec "$DEC" age-keygen -y /key/id >/dev/null || { echo "FAIL key-unreadable" >&2; return 1; }
}
stop_decryptor() { docker rm -f "$DEC" >/dev/null 2>&1 || true; }
decrypt() { docker exec -i "$DEC" age -d -i /key/id; }  # ciphertext on stdin, plaintext on stdout

# The data client: a drill-scoped credential only. Its kubeconfig lives in tmpfs and is piped in from the admin container,
# which means the data client never sees the admin kubeconfig. The token is short-lived, so it is renewed before each stage.
start_dataclient() {
  ensure_net
  docker rm -f "$DC" >/dev/null 2>&1 || true
  docker run -d --name "$DC" "${HYGIENE[@]}" --network "$NET" --tmpfs /kube:rw,noexec,nosuid,size=1m \
    -e KUBECONFIG=/kube/config -e KUBECACHEDIR=/tmp "$IMAGE" sleep 7200 >/dev/null
  renew_token
}
renew_token() { run_tooling drill-token | docker exec -i "$DC" sh -c 'umask 077; cat > /kube/config'; }
stop_dataclient() { docker rm -f "$DC" >/dev/null 2>&1 || true; }
dc() { docker exec -i "$DC" python -I -m specpulse_backup.cli "$@"; }

run_rclone() {  # ciphertext only; the hygiene flags apply all the same; credentials arrive on stdin or a read-only file
  ensure_net
  docker run -i "${HYGIENE[@]}" --network "$NET" --entrypoint sh "$@"
}

# Sourced by the rehearsal to exercise the production roles (functions only).
[ "${SP_BACKUP_SOURCE_ONLY:-}" != 1 ] || return 0 2>/dev/null || exit 0

[ $# -ge 1 ] || usage
cmd="$1"; shift

# The state directory is provisioned and verified (owner-only, outside any repository) before any command touches it.
if [ "$cmd" != build ] && [ "$cmd" != keygen ]; then
  STATE="$(sp_provision_state "${SP_BACKUP_STATE:-$HOME/.sp-backup}")" || exit 1
  STATE_MOUNT="$(sp_hostpath "$STATE")"
fi

case "$cmd" in
  build)    docker build -q -t "$IMAGE" "$HERE/specpulse_backup" ;;
  keygen)   clipboard_guard; trap clip_clear EXIT
            run_keygen | clip_set
            echo "The private identity is on the clipboard. Paste it into the password manager entry, then press Enter." >&2
            read -r _ ; clip_clear; trap - EXIT
            echo "Commit the public recipient to $LAYERS/backup/recipients.txt and have the owner confirm it out of band." >&2 ;;
  baseline) # BEFORE the first stop commit: resolve the installer Job from the APPLIED install revision
            sha="$(run_tooling revisions | awk '$1=="specpulse-hosted-install"{print $2}' | sed 's/.*sha1://')"
            sp_valid_commit "$sha"
            git -C "$REPO" show "$sha:$LAYERS/install/job.yaml" | run_tooling baseline ;;
  clock-start) run_tooling clock-start ;;
  stopped)  # after BOTH stop commits: only the two replica counts may differ, in order. The expected revisions are DERIVED.
            [ $# -eq 3 ] || usage
            base="$1"; first="$2"; second="$3"
            sp_valid_commit "$base"; sp_valid_commit "$first"; sp_valid_commit "$second"
            git -C "$REPO" merge-base --is-ancestor "$base" "$first" && git -C "$REPO" merge-base --is-ancestor "$first" "$second" ||
              { echo "FAIL commits-not-in-order" >&2; exit 1; }
            { git -C "$REPO" diff "$base" "$first" -- "$LAYERS"; printf '\n=====\n'; git -C "$REPO" diff "$first" "$second" -- "$LAYERS"; } |
              run_tooling stopped "$base" "$first" "$second" ;;
  check)    [ $# -eq 0 ] || usage
            run_tooling check ;;
  backup)   [ $# -eq 1 ] || usage
            confirm="$1"; sp_valid_recipient "$confirm"
            [ -f "$RECIPIENTS" ] || { echo "FAIL no-recipients-file (the owner has not generated the key yet)" >&2; exit 1; }
            stamp="$(date -u +%Y%m%dT%H%M%SZ)"
            revs="$(run_tooling revisions)"
            sops_args=()
            while read -r name commit blob; do sops_args+=(--sops-rev "$name=$commit:$blob"); done < <(printf '%s\n' "$revs" | sp_sops_records "$REPO")
            run_tooling backup "$stamp" --confirm-recipient "$confirm" "${sops_args[@]}" < "$RECIPIENTS" ;;
  upload)   # Ciphertext to the dedicated bucket with a bucket-scoped uploader key; TLS verified against the versitygw CA. The
            # clipboard holds two lines (access key id, secret) and is cleared at once. Data files first, COMPLETE last.
            [ $# -eq 1 ] || usage
            stamp="$1"; sp_valid_stamp "$stamp"; clipboard_guard
            ca="${SP_VERSITYGW_CA:?set SP_VERSITYGW_CA to the versitygw CA certificate (PEM)}"
            [ -f "$STATE/sets/$stamp/COMPLETE" ] || { echo "FAIL set-not-complete" >&2; exit 1; }
            clip_get | run_rclone -e "SP_ENDPOINT=${SP_VERSITYGW_ENDPOINT:-https://192.168.1.225:7070}" -v "$STATE_MOUNT/sets/$stamp:/in:ro" -v "$(sp_hostpath "$ca"):/ca/ca.pem:ro" "$RCLONE_IMAGE" -c '
              set -eu; read -r ak; read -r sk
              export RCLONE_CONFIG_SPUP_TYPE=s3 RCLONE_CONFIG_SPUP_PROVIDER=Other RCLONE_CONFIG_SPUP_REGION=us-east-1 \
                RCLONE_CONFIG_SPUP_FORCE_PATH_STYLE=true RCLONE_CONFIG_SPUP_ENDPOINT="$SP_ENDPOINT" \
                RCLONE_CONFIG_SPUP_ACCESS_KEY_ID="$ak" RCLONE_CONFIG_SPUP_SECRET_ACCESS_KEY="$sk" \
                RCLONE_CA_CERT=/ca/ca.pem RCLONE_CONFIG=/dev/null
              dst="spup:specpulse-backups/'"$stamp"'"
              rclone copy /in "$dst" --immutable --exclude COMPLETE
              rclone check /in "$dst" --one-way --size-only --exclude COMPLETE
              rclone copy /in "$dst" --immutable --include COMPLETE
              echo "PASS uploaded"'
            clip_clear; clip_is_empty || { echo "FAIL clipboard-not-cleared" >&2; exit 1; }
            # the off-site leg: created in the identity-checked context, lowercase name, bounded wait for its verdict
            run_tooling offsite-job "$stamp" ;;
  readback) # A FRESH download from Drive into an empty directory with an independently recoverable rclone config
            # (SP_RCLONE_CONF: Drive authorization and the crypt password/salt, ADR 0010), then the owner's digest.
            [ $# -eq 2 ] || usage
            stamp="$1"; want="$2"; sp_valid_stamp "$stamp"; sp_valid_sha256 "$want"
            dest="$STATE/readback/$stamp"
            [ ! -e "$dest" ] || { echo "FAIL readback-dir-exists" >&2; exit 1; }
            mkdir -m 700 "$dest"
            # the config is copied to the container's tmpfs (Drive's token refresh writes it) and never to the node
            run_rclone -v "$(sp_hostpath "${SP_RCLONE_CONF:?}"):/c/rclone.conf:ro" -v "$STATE_MOUNT/readback/$stamp:/out" "$RCLONE_IMAGE" -c \
              "cp /c/rclone.conf /tmp/rc.conf && RCLONE_CONFIG=/tmp/rc.conf rclone copy gdrive-crypt:specpulse-backups/$stamp /out --immutable"
            got="$(ls -A "$dest" | LC_ALL=C sort | tr '\n' ' ')"
            [ "$got" = "COMPLETE control.age customers.age manifest.age pg.age " ] || { echo "FAIL readback-not-one-complete-generation" >&2; exit 1; }
            [ "$(sha256sum "$dest/manifest.age" | cut -d' ' -f1)" = "$want" ] || { echo "FAIL readback-manifest-digest" >&2; exit 1; }
            echo "PASS readback (every object is checked against the decrypted manifest by the drill)" ;;
  drill)    [ $# -eq 2 ] || usage
            stamp="$1"; want="$2"; sp_valid_stamp "$stamp"; sp_valid_sha256 "$want"
            src="$STATE/readback/$stamp"      # the ONLY source: the fresh Drive read-back
            [ -f "$src/COMPLETE" ] || { echo "FAIL no-fresh-readback (run sp-backup-readback first)" >&2; exit 1; }
            [ "$(sha256sum "$src/manifest.age" | cut -d' ' -f1)" = "$want" ] || { echo "FAIL manifest-digest-mismatch" >&2; exit 1; }
            trap 'stop_decryptor; stop_dataclient; clip_clear' EXIT
            start_decryptor
            decrypt < "$src/manifest.age" | run_tooling drill-up "$stamp"
            # From the actual gated pod, before any secret or archive reaches it: denial must be PROVEN.
            run_tooling drill-probe
            start_dataclient
            dc drill-access
            decrypt < "$src/manifest.age" | dc drill-manifest "$stamp"
            # The SOPS records come from the manifest (the applied commits and blobs), are recovered from Git exactly and
            # decrypted with the estate identity; only the three runtime secrets are streamed in, the others must decrypt.
            sopskey="${SP_SOPS_AGE_KEY:?}"
            while read -r name commit blob; do
              case "$name" in
                keys)    file="$LAYERS/install/specpulse-hosted-keys.sops.yaml"; fields="policy clients root provision" ;;
                install) file="$LAYERS/identity/specpulse-hosted-install.sops.yaml"; fields="install" ;;
                google)  file="$LAYERS/app/specpulse-hosted-google.sops.yaml"; fields="google_id google_secret" ;;
                *) echo "FAIL unknown-sops-record" >&2; exit 1 ;;
              esac
              for field in $fields; do
                sp_sops_blob "$REPO" "$commit" "$blob" "$file" |
                  docker run -i "${HYGIENE[@]}" --network none -v "$(sp_hostpath "$sopskey"):/k/key:ro" -e SOPS_AGE_KEY_FILE=/k/key \
                    --entrypoint sops "$SOPS_IMAGE" decrypt --extract "[\"stringData\"][\"$field\"]" --input-type yaml --output-type binary /dev/stdin |
                  case "$field" in
                    policy|clients|root) dc drill-secret "$field" ;;
                    *) dc drill-nonempty "$field" ;;
                  esac
              done
            done < <(dc drill-sops)
            # Each artifact: the ciphertext digest is compared with the manifest, pass 1 authenticates and hashes ALL the
            # plaintext, pass 2 feeds the restore and is bound to the same digest. A failure stops the script (set -e).
            for art in pg control customers; do
              renew_token
              read -r esha ebytes < <(dc drill-expect "$art")
              [ "$(sha256sum "$src/$art.age" | cut -d' ' -f1)" = "$esha" ] && [ "$(wc -c < "$src/$art.age" | tr -d ' ')" = "$ebytes" ] ||
                { echo "FAIL ciphertext-differs-from-manifest:$art" >&2; exit 1; }
              decrypt < "$src/$art.age" | dc drill-hash "$art"
              decrypt < "$src/$art.age" | dc drill-feed "$art"
            done
            renew_token
            dc drill-verify ;;
  drill-down) stop_decryptor; stop_dataclient; run_tooling drill-down ;;
  *) usage ;;
esac
