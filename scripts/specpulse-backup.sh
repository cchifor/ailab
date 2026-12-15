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
ACCEPTED_FILE="$REPO/$LAYERS/backup/accepted-source-cluster-ids"
NET="sp-backup-net"
SUBNET="10.251.77.0/24"
KUBECONFIG_HOST="${SP_KUBECONFIG:-$HOME/.kube/config}"
SOPS_IMAGE="ghcr.io/getsops/sops@sha256:c004663671f8443f08bcff4ee2f292468c7ce0faff3098aa3955028cc0d66672"
RCLONE_IMAGE="rclone/rclone:1.76.1"
RUN_ID="$(date -u +%Y%m%dT%H%M%S)-$$-${RANDOM}${RANDOM}"
# Paths a trap may delete start EMPTY here, whatever the environment held: an exported STAGING is never honored. STAGING_MADE is
# set only by the invocation that created that directory exclusively (mkdir without -p fails on an existing one).
STAGING=""; STAGING_MADE=""
DC="sp-dc-$RUN_ID"          # unique per run: a second run can never reuse or remove this run's containers
DEC="sp-dec-$RUN_ID"
TOOL="sp-tool-$RUN_ID"       # the admin tooling container (the capture runs in it): named, so a recovery can find and prove it gone
# The containers run as the INVOKING user (the state and kubeconfig are 0700/owner-only on the host); root falls back to 10001.
RUN_USER="${SP_RUN_USER:-$(id -u):$(id -g)}"
case "$RUN_USER" in 0:*|:*|"") RUN_USER="10001:10001" ;; esac
[[ "$RUN_USER" =~ ^[0-9]+:[0-9]+$ ]] || { echo "FAIL bad-run-user" >&2; return 1 2>/dev/null || exit 1; }

# The shared hygiene flags: one set, used by every role.
# shellcheck disable=SC2054  # the commas are tmpfs mount options, not array separators
hygiene() {  # TMP_MIB sizes the /tmp tmpfs (the data client holds the whole inventory manifest there)
  HYGIENE=(--rm --log-driver=none --ulimit core=0 --read-only --cap-drop ALL --security-opt no-new-privileges
           --tmpfs "/tmp:rw,noexec,nosuid,size=${TMP_MIB:-64}m" --tmpfs /home/sp:rw,noexec,nosuid,size=64m --user "$RUN_USER")
}
hygiene

# One exclusive run lock (atomic mkdir). It records its OWNER (PID plus the process start identity, which defeats PID reuse)
# and this run's container names. A lock is released only by the invocation that took it; a second run is refused; a live
# owner is never torn down; the lock of a DEAD owner is recovered explicitly by `drill-down`.
LOCK_HELD=""
sp_proc_start() {  # start identity of a process: field 22 of /proc/PID/stat, else ps; empty when unknowable
  local out
  if [ -r "/proc/$1/stat" ]; then
    out="$(sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null | awk '{print $20}')" && [ -n "$out" ] && { printf '%s' "$out"; return 0; }
  fi
  ps -o lstart= -p "$1" 2>/dev/null | sed 's/^ *//' | tr -s ' ' || true
}
lock_owner_alive() {  # $1 lock dir -> 0 alive, 1 dead (PID gone or reused), 2 unknown (no readable owner)
  local pid start now
  [ -r "$1/owner" ] || return 2
  read -r pid start < "$1/owner" || true
  [[ "$pid" =~ ^[0-9]+$ ]] || return 2
  kill -0 "$pid" 2>/dev/null || return 1
  now="$(sp_proc_start "$pid")"
  [ -z "$start" ] || [ -z "$now" ] || [ "$start" = "$now" ] || return 1   # same PID, another process
  return 0
}
# A short GUARD serialises every acquire, release and stale recovery of the run lock (it is held for milliseconds only). It
# is an atomic mkdir with its own owner record, so a guard left by a crash inside that window is itself recognised as stale.
guard_take() {
  local pid start
  for _ in $(seq 1 100); do
    if mkdir -m 700 "$STATE/run.guard" 2>/dev/null; then
      printf '%s %s\n' "$$" "$(sp_proc_start "$$")" > "$STATE/run.guard/owner"
      return 0
    fi
    if [ -r "$STATE/run.guard/owner" ]; then
      read -r pid start < "$STATE/run.guard/owner" || true
      if [[ "$pid" =~ ^[0-9]+$ ]] && { ! kill -0 "$pid" 2>/dev/null || { [ -n "$start" ] && [ "$start" != "$(sp_proc_start "$pid")" ]; }; }; then
        mv "$STATE/run.guard" "$STATE/run.guard.dead-$$" 2>/dev/null && rm -rf "$STATE/run.guard.dead-$$"
      fi
    fi
    sleep 0.1
  done
  echo "FAIL run-guard-busy" >&2
  return 1
}
guard_drop() { rm -rf "${STATE:?}/run.guard" 2>/dev/null || true; }
acquire_unlocked() {  # the caller holds the guard
  mkdir -m 700 "$STATE/run.lock" 2>/dev/null || { echo "FAIL run-in-progress-or-stale-lock (see $STATE/run.lock; drill-down recovers a dead run's lock)" >&2; return 1; }
  LOCK_HELD=1
  printf '%s %s\n' "$$" "$(sp_proc_start "$$")" > "$STATE/run.lock/owner"
  printf '%s\n%s\n%s\n' "$DEC" "$DC" "$TOOL" > "$STATE/run.lock/containers"
}
acquire_run_lock() {
  local rc=0
  guard_take || return 1
  acquire_unlocked || rc=$?
  guard_drop
  return "$rc"
}
# Remove a recorded container and PROVE it is gone, fail-closed: only docker's own "No such object/container" answer or an
# exited (created, dead) state is proof. Running, or any daemon/permission error, is not. Used by stale-lock recovery AND by
# every ordinary exit, so a capture that outlives its client (a dropped daemon connection, a killed `docker run`) keeps its lock.
container_gone() {
  local c="$1" st out lc
  docker rm -f "$c" >/dev/null 2>&1 || true
  if out="$(docker inspect -f '{{.State.Status}}' "$c" 2>&1)"; then st="$out"
  else
    # the wording varies by docker version ("Error: No such object: x", "error: no such object: x" since docker 29): compare lower-case
    lc="$(printf '%s' "$out" | tr '[:upper:]' '[:lower:]')"
    case "$lc" in
      *"no such object"*|*"no such container"*) st="" ;;
      *) echo "FAIL recorded-container-state-unknown:$c" >&2; return 2 ;;
    esac
  fi
  case "$st" in ""|exited|created|dead) return 0 ;; esac
  echo "FAIL recorded-container-still-running:$c" >&2
  return 1
}
release_run_lock() {
  [ "$LOCK_HELD" = 1 ] || return 0
  local c
  for c in "$TOOL" "$DEC" "$DC"; do
    container_gone "$c" || {
      echo "FAIL recorded-container-state-unknown: the run lock and its container record are KEPT ($STATE/run.lock); once $c is" \
           "proven stopped, recover with: just sp-restore-drill-down (or just sp-backup-recover-capture after a capture)" >&2
      return 0
    }
  done
  guard_take || return 0
  rm -rf "${STATE:?}/run.lock" 2>/dev/null || true
  LOCK_HELD=""
  guard_drop
}
# Stale-lock recovery, entirely under the guard: liveness, the owner record, the move-aside and the fresh acquire are one step
# no other acquire, release or recovery can interleave with. Returns 0 when this run now holds a fresh lock.
recover_and_acquire() {
  local rc=0 seen stale c
  guard_take || return 1
  if [ -d "$STATE/run.lock" ]; then
    lock_owner_alive "$STATE/run.lock" && rc=0 || rc=$?
    case "$rc" in
      0) echo "FAIL run-in-progress (owner $(cut -d' ' -f1 "$STATE/run.lock/owner") is alive)" >&2; guard_drop; return 1 ;;
      2) echo "FAIL lock-owner-unknown (inspect $STATE/run.lock, remove it by hand only once no run is active)" >&2; guard_drop; return 1 ;;
    esac
    seen="$(cat "$STATE/run.lock/owner")"
    # BEFORE any state mutation: every container the dead run recorded must be provably gone (absent or exited). A capture can
    # outlive its killed wrapper, and clearing its records under it would corrupt the set it is still writing.
    while read -r c; do
      case "$c" in sp-dec-*|sp-dc-*|sp-tool-*) ;; *) continue ;; esac
      container_gone "$c" || { guard_drop; return 1; }
    done < "$STATE/run.lock/containers"
    stale="$STATE/run.lock.stale-$RUN_ID"
    mv "$STATE/run.lock" "$stale" 2>/dev/null || { echo "FAIL lock-recovery-raced" >&2; guard_drop; return 1; }
    rm -rf "$stale"
    echo "recovered the stale lock of dead owner $seen" >&2
  fi
  rc=0
  acquire_unlocked || rc=$?
  guard_drop
  return "$rc"
}
cleanup_run() { stop_decryptor; stop_dataclient; remove_staging; release_run_lock; }
remove_staging() {  # only a directory THIS invocation made, and only under the state's readback staging prefix
  [ -n "$STAGING_MADE" ] && [ "$STAGING_MADE" = "$STAGING" ] || return 0
  case "$STAGING" in "${STATE:-/nonexistent}"/readback/.staging-*) rm -rf "$STAGING" ;; esac
}
# Every cycle-state mutation (baseline, clock-start, stopped, finalize) and every capture takes the SAME exclusive lock, so no
# two of them interleave and none runs while a capture or a drill owns it.
cycle_lock() { acquire_run_lock || exit 1; trap cleanup_run EXIT; trap 'exit 130' INT TERM HUP; }
cred_trap() {  # installed BEFORE any credential-bearing step: the clipboard is cleared and every container removed on any exit
  trap 'clip_clear; cleanup_run' EXIT
  trap 'exit 130' INT TERM HUP
}

# Before any outage-clock step: the unprivileged container user can read the kubeconfig and write the state directories.
preflight_access() {
  docker run "${HYGIENE[@]}" --network none \
    -v "$(sp_hostpath "$KUBECONFIG_HOST"):/kube/config:ro" -v "$STATE_MOUNT:/state" "$IMAGE" python -I -c '
import os, sys
bad = [n for n, ok in (("kubeconfig-unreadable", os.access("/kube/config", os.R_OK)),
                       ("state-sets-unwritable", os.access("/state/sets", os.W_OK | os.X_OK)),
                       ("state-run-unwritable", os.access("/state/run", os.W_OK | os.X_OK)),
                       ("state-readback-unwritable", os.access("/state/readback", os.W_OK | os.X_OK))) if not ok]
print("\n".join("FAIL " + n for n in bad) if bad else "PASS access")
sys.exit(1 if bad else 0)'
}

usage() { echo "usage: $0 build|keygen|baseline|clock-start|stopped BASE FIRST SECOND|check|backup RECIPIENT|upload STAMP|readback STAMP MANIFEST_SHA256|drill STAMP MANIFEST_SHA256|drill-down|finalize|recover-capture|keycheck" >&2; exit 2; }

ensure_net() {
  docker network inspect "$NET" >/dev/null 2>&1 || docker network create --subnet "$SUBNET" "$NET" >/dev/null
}

run_keygen() {
  # no stdin: the container reads none, and a forwarded stdin would swallow the keypress `keygen` waits for afterwards
  docker run "${HYGIENE[@]}" --network none "$IMAGE" python -I -m specpulse_backup.keygen </dev/null
}

# Admin tooling: the kubeconfig read-only, the state directory, and the committed cluster identity the context must match.
run_tooling() {
  ensure_net
  [ -s "$CLUSTER_ID_FILE" ] || { echo "FAIL no-committed-cluster-id" >&2; return 1; }
  local accepted="" ceiling=()
  # the drill memory ceiling must REACH the tooling container (docker does not inherit the host environment): validated first
  if [ -n "${SP_DRILL_MEM_CEILING_MIB+x}" ]; then
    [[ "$SP_DRILL_MEM_CEILING_MIB" =~ ^[1-9][0-9]{0,8}$ ]] || { echo "FAIL drill-mem-ceiling-invalid (SP_DRILL_MEM_CEILING_MIB must be a positive integer, in MiB)" >&2; return 1; }
    ceiling=(-e "SP_DRILL_MEM_CEILING_MIB=$SP_DRILL_MEM_CEILING_MIB")
  fi
  # committed next to cluster-id.txt by an OWNER commit: UIDs of earlier clusters whose sets may still be drilled (after a rebuild)
  if [ -f "$ACCEPTED_FILE" ]; then
    accepted="$(sed 's/#.*//' "$ACCEPTED_FILE" | tr -s ' \t\r\n' ',' | sed 's/^,//; s/,$//')"
    [[ -z "$accepted" || "$accepted" =~ ^[A-Za-z0-9,-]+$ ]] || { echo "FAIL accepted-source-clusters-malformed" >&2; return 1; }
  fi
  docker run -i --name "$TOOL" "${HYGIENE[@]}" --network "$NET" -v "$(sp_hostpath "$KUBECONFIG_HOST"):/kube/config:ro" -e KUBECONFIG=/kube/config \
    -e "SP_EXPECTED_CLUSTER=$(tr -d '[:space:]' < "$CLUSTER_ID_FILE")" -e SP_STATE=/state \
    -e "SP_ACCEPTED_SOURCE_CLUSTERS=$accepted" ${ceiling[@]+"${ceiling[@]}"} -v "$STATE_MOUNT:/state" "$IMAGE" python -I -m specpulse_backup.cli "$@"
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
# Empty is proven only by a SUCCESSFUL read of nothing; an unreadable clipboard is a failure, never "empty".
clip_is_empty() { local v; v="$(clip_get)" || return 2; [ -z "$(printf '%s' "$v" | tr -d '[:space:]')" ]; }
# Take the clipboard into a variable named by $1 and clear it at once; fails if it cannot be read or cleared.
clip_take() {
  local __v
  __v="$(clip_get)" || { echo "FAIL clipboard-unreadable" >&2; return 1; }
  clip_clear
  clip_is_empty || { echo "FAIL clipboard-not-cleared" >&2; return 1; }
  __v="${__v//$'\r'/}"
  [ -n "$(printf '%s' "$__v" | tr -d '[:space:]')" ] || { echo "FAIL clipboard-empty" >&2; return 1; }
  printf -v "$1" '%s' "$__v"
}

# The decryptor holds the key for the drill: ingested ONCE from the clipboard into its tmpfs, then the clipboard is cleared
# and verified empty. Later decryptions are `docker exec` into this container; it has no network, kubeconfig or checkout.
start_decryptor() {
  clipboard_guard
  local key
  docker run -d --name "$DEC" "${HYGIENE[@]}" --network none --tmpfs /key:rw,noexec,nosuid,size=1m \
    --tmpfs "/spool:rw,noexec,nosuid,size=${SP_SPOOL_MIB:-1024}m" "$IMAGE" sleep 7200 >/dev/null
  clip_take key || return 1
  printf '%s\n' "$key" | docker exec -i "$DEC" sh -c 'umask 077; cat > /key/id'
  unset key
  docker exec "$DEC" age-keygen -y /key/id >/dev/null || { echo "FAIL key-unreadable" >&2; return 1; }
}
# The decryptor's spool must hold the LARGEST artifact (plus the manifest): sized from the read-back directory's ciphertext sizes,
# which the ingestion then proves equal to the manifest's `bytes`. SP_SPOOL_MIB overrides it (documented in the runbook).
spool_mib_for() {  # $1 read-back directory -> MiB
  local f n max=0
  for f in "$1"/*.age; do
    [ -f "$f" ] || continue
    n="$(wc -c < "$f" | tr -d ' ')"
    [ "$n" -le "$max" ] || max="$n"
  done
  echo $(( max / 1048576 + 64 > 256 ? max / 1048576 + 64 : 256 ))
}
# Ingest ONE file into the decryptor's tmpfs (read once from the host path, so nothing can change under a later check), then
# compare its size and digest INSIDE the container with what is expected. Every later read comes from this copy.
spool_ingest() {  # $1 host file, $2 name in /spool, $3 expected sha256, $4 expected bytes (optional)
  local size
  size="$(wc -c < "$1" | tr -d ' ')"
  [ $((size / 1048576)) -lt "${SP_SPOOL_MIB:-1024}" ] || { echo "FAIL artifact-larger-than-spool" >&2; return 1; }
  docker exec -i "$DEC" sh -c "umask 077; cat > /spool/$2" < "$1" || { echo "FAIL spool-ingest" >&2; return 1; }
  [ "$(docker exec "$DEC" sha256sum "/spool/$2" | cut -d' ' -f1)" = "$3" ] || { echo "FAIL ciphertext-differs-from-expected:$2" >&2; return 1; }
  [ -z "${4:-}" ] || [ "$(docker exec "$DEC" wc -c "/spool/$2" | cut -d' ' -f1)" = "$4" ] || { echo "FAIL ciphertext-size-differs:$2" >&2; return 1; }
}
decrypt_spool() { docker exec "$DEC" age -d -i /key/id "/spool/$1"; }  # plaintext of the ingested copy on stdout
stop_decryptor() { docker rm -f "$DEC" >/dev/null 2>&1 || true; }
decrypt() { docker exec -i "$DEC" age -d -i /key/id; }  # ciphertext on stdin, plaintext on stdout

# The data client: a drill-scoped credential only. Its kubeconfig lives in tmpfs and is piped in from the admin container,
# which means the data client never sees the admin kubeconfig. The token is short-lived, so it is renewed before each stage.
start_dataclient() {
  ensure_net
  local pod_uid
  pod_uid="$(run_tooling drill-uid </dev/null)" || return 1   # from the ADMIN side: the data client sends plaintext to this pod only
  # the data client's /tmp holds the per-file inventory manifest.json: sized from the (ingested) manifest ciphertext, x8 plaintext
  TMP_MIB="$(( $(docker exec "$DEC" wc -c /spool/manifest.age | cut -d' ' -f1) * 8 / 1048576 + 64 ))"; hygiene
  docker run -d --name "$DC" "${HYGIENE[@]}" --network "$NET" --tmpfs /kube:rw,noexec,nosuid,size=1m \
    -e KUBECONFIG=/kube/config -e KUBECACHEDIR=/tmp -e "SP_DRILL_POD_UID=$pod_uid" "$IMAGE" sleep 7200 >/dev/null
  TMP_MIB=64; hygiene
  renew_token
}
renew_token() { local t; t="$(run_tooling drill-token </dev/null)" && printf '%s\n' "$t" | docker exec -i "$DC" sh -c 'umask 077; cat > /kube/config'; }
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
  keygen)   cred_trap; clipboard_guard
            run_keygen | clip_set
            echo "The private identity is on the clipboard. Paste it into the password manager entry, then press Enter." >&2
            read -r _ ; clip_clear; clip_is_empty || { echo "FAIL clipboard-not-cleared" >&2; exit 1; }
            echo "Commit the public recipient to $LAYERS/backup/recipients.txt and have the owner confirm it out of band." >&2 ;;
  keycheck) # Proves the identity in the password manager decrypts what the recipients file encrypts, BEFORE the outage:
            # a random fixture is encrypted to the committed recipients, then decrypted with the identity from the clipboard.
            [ -f "$RECIPIENTS" ] || { echo "FAIL no-recipients-file" >&2; exit 1; }
            acquire_run_lock || exit 1
            cred_trap
            tok="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
            enc="$(printf '%s' "$tok" | docker run -i "${HYGIENE[@]}" --network none --entrypoint age -v "$(sp_hostpath "$RECIPIENTS"):/r/recipients.txt:ro" \
                   "$IMAGE" -a -R /r/recipients.txt)" || { echo "FAIL keycheck-encrypt" >&2; exit 1; }
            start_decryptor
            printf '%s\n' "$enc" | docker exec -i "$DEC" sh -c 'umask 077; cat > /spool/keycheck.age'
            [ "$(docker exec "$DEC" age -d -i /key/id /spool/keycheck.age)" = "$tok" ] || { echo "FAIL keycheck-identity-does-not-decrypt" >&2; exit 1; }
            echo "PASS keycheck" ;;
  baseline) # BEFORE the first stop commit: resolve the installer Job from the APPLIED install revision
            cycle_lock
            preflight_access
            sha="$(run_tooling revisions | awk '$1=="specpulse-hosted-install"{print $2}' | sed 's/.*sha1://')"
            sp_valid_commit "$sha"
            git -C "$REPO" show "$sha:$LAYERS/install/job.yaml" | run_tooling baseline "$@" ;;
  clock-start) cycle_lock; run_tooling clock-start ;;
  recover-capture) # clears the records of a HARD-KILLED capture (sets/.lock, run/copy.json) once its old run lock is recovered
            # and its copy pod and deny policy are PROVEN gone; refuses records that do not belong to one capture
            recover_and_acquire || exit 1
            trap cleanup_run EXIT; trap 'exit 130' INT TERM HUP
            run_tooling recover-capture ;;
  finalize) # ends the cycle so the next baseline can start; refuses while a capture or a drill is active
            cycle_lock; run_tooling finalize ;;
  stopped)  # after BOTH stop commits: the WHOLE-tree raw diff and patch of each stop go to the library, which requires exactly
            # one modified file at unchanged mode, no binary change and only the replica line. The revisions are DERIVED.
            [ $# -eq 3 ] || usage
            cycle_lock
            base="$1"; first="$2"; second="$3"
            sp_valid_commit "$base"; sp_valid_commit "$first"; sp_valid_commit "$second"
            git -C "$REPO" merge-base --is-ancestor "$base" "$first" && git -C "$REPO" merge-base --is-ancestor "$first" "$second" ||
              { echo "FAIL commits-not-in-order" >&2; exit 1; }
            d1="$(git -C "$REPO" diff --raw --no-abbrev --no-renames "$base" "$first")" && p1="$(git -C "$REPO" diff --no-renames --binary "$base" "$first")" &&
            d2="$(git -C "$REPO" diff --raw --no-abbrev --no-renames "$first" "$second")" && p2="$(git -C "$REPO" diff --no-renames --binary "$first" "$second")" ||
              { echo "FAIL diff-failed" >&2; exit 1; }
            printf '%s\n--PATCH--\n%s\n=====\n%s\n--PATCH--\n%s\n' "$d1" "$p1" "$d2" "$p2" | run_tooling stopped "$base" "$first" "$second" ;;
  check)    [ $# -eq 0 ] || usage
            run_tooling check ;;
  backup)   [ $# -eq 1 ] || usage
            confirm="$1"; sp_valid_recipient "$confirm"
            [ -f "$RECIPIENTS" ] || { echo "FAIL no-recipients-file (the owner has not generated the key yet)" >&2; exit 1; }
            acquire_run_lock || exit 1; trap cleanup_run EXIT; trap 'exit 130' INT TERM HUP
            preflight_access
            stamp="$(date -u +%Y%m%dT%H%M%SZ)"
            revs="$(run_tooling revisions)"
            recs="$(printf '%s\n' "$revs" | sp_sops_records "$REPO")" || { echo "FAIL sops-records" >&2; exit 1; }
            [ "$(printf '%s\n' "$recs" | grep -c .)" = 3 ] || { echo "FAIL sops-records-not-exactly-three" >&2; exit 1; }
            sops_args=()
            while read -r name commit blob; do sops_args+=(--sops-rev "$name=$commit:$blob"); done <<< "$recs"
            [ "${#sops_args[@]}" = 6 ] || { echo "FAIL sops-records-not-exactly-three" >&2; exit 1; }
            run_tooling backup "$stamp" --confirm-recipient "$confirm" "${sops_args[@]}" < "$RECIPIENTS" ;;
  upload)   # Ciphertext to the dedicated bucket with a bucket-scoped uploader key; TLS verified against the versitygw CA. The
            # clipboard holds two lines (access key id, secret): the trap is armed FIRST, the clipboard is taken into a variable
            # and cleared at once, and the credentials reach rclone through a stdin pipe into a tmpfs config, never argv or env.
            [ $# -eq 1 ] || usage
            acquire_run_lock || exit 1
            cred_trap
            stamp="$1"; sp_valid_stamp "$stamp"; clipboard_guard
            ca="${SP_VERSITYGW_CA:?set SP_VERSITYGW_CA to the versitygw CA certificate (PEM)}"
            endpoint="${SP_VERSITYGW_ENDPOINT:-https://192.168.1.225:7070}"
            case "$endpoint" in https://*) ;; *) echo "FAIL endpoint-not-https" >&2; exit 1 ;; esac
            [ -f "$STATE/sets/$stamp/COMPLETE" ] || { echo "FAIL set-not-complete" >&2; exit 1; }
            creds=""; clip_take creds || exit 1
            ak="$(printf '%s\n' "$creds" | sed -n 1p | tr -d '[:space:]')"; sk="$(printf '%s\n' "$creds" | sed -n 2p | tr -d '[:space:]')"
            [ "$(printf '%s\n' "$creds" | grep -c .)" = 2 ] && [ -n "$ak" ] && [ -n "$sk" ] || { echo "FAIL credentials-not-two-fields" >&2; exit 1; }
            unset creds
            printf '%s\n%s\n' "$ak" "$sk" | run_rclone -e "SP_ENDPOINT=$endpoint" -v "$STATE_MOUNT/sets/$stamp:/in:ro" -v "$(sp_hostpath "$ca"):/ca/ca.pem:ro" "$RCLONE_IMAGE" -c '
              set -eu; read -r ak; read -r sk
              umask 077
              printf "[spup]\ntype = s3\nprovider = Other\nregion = us-east-1\nforce_path_style = true\nendpoint = %s\naccess_key_id = %s\nsecret_access_key = %s\n" \
                "$SP_ENDPOINT" "$ak" "$sk" > /tmp/rclone.conf
              unset ak sk
              export RCLONE_CONFIG=/tmp/rclone.conf RCLONE_CA_CERT=/ca/ca.pem
              dst="spup:specpulse-backups/'"$stamp"'"
              rclone copy /in "$dst" --immutable --exclude COMPLETE
              rclone check /in "$dst" --download --exclude COMPLETE
              rclone copy /in "$dst" --immutable --include COMPLETE
              echo "PASS uploaded"'
            unset ak sk
            clip_is_empty || { echo "FAIL clipboard-not-cleared" >&2; exit 1; }
            # the off-site leg: created in the identity-checked context, lowercase name, bounded wait for its verdict
            run_tooling offsite-job "$stamp" ;;
  readback) # A FRESH download from Drive into a STAGING directory with an independently recoverable rclone config
            # (SP_RCLONE_CONF: Drive authorization and the crypt password/salt, ADR 0010), validated, then published by rename.
            [ $# -eq 2 ] || usage
            stamp="$1"; want="$2"; sp_valid_stamp "$stamp"; sp_valid_sha256 "$want"
            # the config file itself: in a directory proved owner-only (not created or repaired here), outside the state
            conf="$(sp_readback_conf "${SP_RCLONE_CONF:?set SP_RCLONE_CONF to the read-back config (just sp-readback-auth)}" "$STATE")" ||
              exit 1
            acquire_run_lock || exit 1
            STAGING="$STATE/readback/.staging-$stamp-$RUN_ID"
            trap cleanup_run EXIT; trap 'exit 130' INT TERM HUP
            dest="$STATE/readback/$stamp"
            [ ! -e "$dest" ] || { echo "FAIL readback-dir-exists" >&2; exit 1; }
            mkdir -m 700 "$STAGING" || { echo "FAIL readback-staging-exists" >&2; STAGING=""; exit 1; }
            STAGING_MADE="$STAGING"
            # The config is verified in the SAME container that downloads (`verify_conf.py copy`, scripts/specpulse-readback-auth:
            # on its tmpfs copy, the shape scripts/specpulse-readback-auth.sh writes, a forced refresh, exactly drive.readonly
            # under rclone's client), and the download uses that copy: whatever SP_RCLONE_CONF names, the cluster's config
            # included, nothing is downloaded with a token that was not just checked. Only fixed codes are printed.
            docker build -q -t "$SP_READBACK_IMAGE" "$(sp_hostpath "$HERE/specpulse-readback-auth")" >/dev/null ||
              { echo "FAIL readback-verifier-image" >&2; exit 1; }
            ensure_net
            docker run "${HYGIENE[@]}" --network "$NET" -v "$(sp_hostpath "$conf"):/c/rclone.conf:ro" \
              -v "$STATE_MOUNT/readback/.staging-$stamp-$RUN_ID:/out" --entrypoint python3 "$SP_READBACK_IMAGE" \
              -I /opt/sp/verify_conf.py copy "$stamp" ||
              { echo "FAIL readback-not-verified-or-not-downloaded (a FAIL line above says which)" >&2; exit 1; }
            got="$(ls -A "$STAGING" | LC_ALL=C sort | tr '\n' ' ')"
            [ "$got" = "COMPLETE control.age customers.age manifest.age pg.age " ] || { echo "FAIL readback-not-one-complete-generation" >&2; exit 1; }
            [ "$(sha256sum "$STAGING/manifest.age" | cut -d' ' -f1)" = "$want" ] || { echo "FAIL readback-manifest-digest" >&2; exit 1; }
            mv "$STAGING" "$dest"; STAGING=""; STAGING_MADE=""
            echo "PASS readback (every object is checked against the decrypted manifest by the drill)" ;;
  drill)    [ $# -eq 2 ] || usage
            stamp="$1"; want="$2"; sp_valid_stamp "$stamp"; sp_valid_sha256 "$want"
            acquire_run_lock || exit 1
            cred_trap
            src="$STATE/readback/$stamp"      # the ONLY source: the fresh Drive read-back
            [ -f "$src/COMPLETE" ] || { echo "FAIL no-fresh-readback (run sp-backup-readback first)" >&2; exit 1; }
            preflight_access
            SP_SPOOL_MIB="${SP_SPOOL_MIB:-$(spool_mib_for "$src")}"
            start_decryptor
            # The manifest is ingested ONCE into the decryptor's tmpfs and its digest is checked THERE: every later decryption
            # (drill-up, the data client) reads that copy, so nothing can change between the check and the use.
            spool_ingest "$src/manifest.age" manifest.age "$want" || exit 1
            decrypt_spool manifest.age | run_tooling drill-up "$stamp"
            # From the actual gated pod, before any secret or archive reaches it: denial must be PROVEN.
            run_tooling drill-probe </dev/null
            start_dataclient
            renew_token; dc drill-access </dev/null
            decrypt_spool manifest.age | dc drill-manifest "$stamp"
            # The SOPS records come from the manifest (applied commits and blobs): EXACTLY three, recovered from Git exactly and
            # decrypted with the estate identity; only the three runtime secrets are streamed in, the others must decrypt.
            sopskey="${SP_SOPS_AGE_KEY:?}"
            recs="$(dc drill-sops </dev/null)" || { echo "FAIL sops-records" >&2; exit 1; }
            [ "$(printf '%s\n' "$recs" | grep -c .)" = 3 ] || { echo "FAIL sops-records-not-exactly-three" >&2; exit 1; }
            while read -r name commit blob; do
              case "$name" in
                keys)    file="$LAYERS/install/specpulse-hosted-keys.sops.yaml"; fields="policy clients root provision" ;;
                install) file="$LAYERS/identity/specpulse-hosted-install.sops.yaml"; fields="install" ;;
                google)  file="$LAYERS/app/specpulse-hosted-google.sops.yaml"; fields="google_id google_secret" ;;
                *) echo "FAIL unknown-sops-record" >&2; exit 1 ;;
              esac
              for field in $fields; do
                renew_token; dc drill-access </dev/null
                sp_sops_blob "$REPO" "$commit" "$blob" "$file" |
                  docker run -i "${HYGIENE[@]}" --network none -v "$(sp_hostpath "$sopskey"):/k/key:ro" -e SOPS_AGE_KEY_FILE=/k/key \
                    --entrypoint sops "$SOPS_IMAGE" decrypt --extract "[\"stringData\"][\"$field\"]" --input-type yaml --output-type binary /dev/stdin |
                  case "$field" in
                    policy|clients|root) dc drill-secret "$field" ;;
                    *) dc drill-nonempty "$field" ;;
                  esac
              done
            done <<< "$recs"
            # Each artifact is ingested ONCE into the decryptor's tmpfs and compared there with the manifest (size and digest).
            # Pass 1 authenticates and hashes ALL the plaintext; pass 2 decrypts the SAME ingested copy into the restore, and
            # the restore side checks the same digest again. The consumer never receives bytes from a file that could change.
            for art in pg control customers; do
              renew_token; dc drill-access </dev/null
              expect="$(dc drill-expect "$art" </dev/null)" || { echo "FAIL manifest-expectation:$art" >&2; exit 1; }
              read -r esha ebytes <<< "$expect"
              spool_ingest "$src/$art.age" "$art.age" "$esha" "$ebytes" || exit 1
              decrypt_spool "$art.age" | dc drill-hash "$art"
              renew_token; dc drill-access </dev/null
              decrypt_spool "$art.age" | dc drill-feed "$art"
              docker exec "$DEC" rm -f "/spool/$art.age"
            done
            # One stage per invocation, the credential renewed and re-proven before each: a failed stage stops the script.
            for stage in inventory sqlite pg keycloak keycloak-ready app; do
              renew_token; dc drill-access </dev/null
              dc drill-verify "$stage" </dev/null
            done ;;
  drill-down) # Tears down a drill. It REFUSES while the lock's owner is alive (a live drill or capture is never killed). The
            # lock of a DEAD owner is recovered here under the guard: moved aside, its recorded containers (and only those)
            # removed, and this run takes a fresh lock for the teardown.
            recover_and_acquire || exit 1
            trap cleanup_run EXIT; trap 'exit 130' INT TERM HUP
            run_tooling drill-down ;;
  *) usage ;;
esac
