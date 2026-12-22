#!/usr/bin/env bash
# MANAGED BY ANSIBLE (role: gitea_runner). Timer-driven docker + storage reclamation for the CI runner
# VMs. COMPLEMENTS gitea-runner-reclaim.sh (which reclaims artifact SUBdirs in the reused workspace);
# THIS reclaims the heavy disk accumulators a full CI run leaves on the SHARED Docker daemon — build
# cache (unbounded, 10-33 GB/runner observed), stale image layers, stopped containers, orphaned compose
# networks, and (only under real pressure) the actions cache. A full root disk breaks CI (image pulls +
# artifact writes fail — one runner hit 100%). Disk-pressure escalation keeps it bounded.
#
# SAFETY MODEL (hardened after an adversarial review) -----------------------------------------------
# The Docker daemon is SHARED by the Gitea act_runner AND the co-located GitHub runner, and act_runner's
# "daemon has child processes" idle signal is UNRELIABLE (it reads false between a live job's steps, and
# detached compose stacks / docker-executor jobs have no host child at all). So we do NOT trust idle to
# decide destructive actions. Instead every operation is SAFE-BY-CONSTRUCTION — it can never remove a
# resource a live job (Gitea OR GitHub) is using OR recently created:
#   * containers: only `container prune` (stopped) + reap RUNNING ones OLDER than a job's max wall-clock
#     (REAP_AGE, default 5h > the 4h30m job timeout), EXCLUDING the persistent buildx/buildkit builder. A
#     live job's containers are younger than its timeout, so they are never touched.
#   * images / build-cache / networks: ordinary retention windows (`--filter until=`) keep at least 5h.
#     At 75% to below 88%, section 7 can shorten the image window to 2h since local pull or tag.
#     It requires a confirmed stop and no configured peers, so no job can start during the shorter prune.
#     NB the window bounds WHAT IS DELETED — it does NOT make a prune safe to run alongside a job.
#     The prune's containerd GC pass can reap an in-flight pull's lease regardless of the filter, so
#     concurrency is governed by the busy gate below, never by the window. (2026-08-08 RCA.)
#   * NO `docker volume prune` (a job's data volumes are irreplaceable — reclaimed only via image/cache).
#     This script still never removes a volume. The job-boundary reaper (gitea-runner-reap.py, run by the
#     reclaim tick) removes compose-labelled and anonymous volumes of EARLIER jobs, but only in
#     gitea_runner_reap_mode=enforce, and only volumes no container references (see the role defaults).
#     The one exception it makes in `log` mode is a k3d cluster or registry an earlier job left (ailab#2301),
#     removed with its anonymous volumes (gitea_runner_reap_k3d_orphans).
# THREE OPERATIONS ARE DELIBERATELY NOT SAFE-BY-CONSTRUCTION, and nothing about the window argument
# above covers any of them:
#   * the build-cache SIZE cap in section 3b runs `builder prune -af`, which has NO retention window and
#     removes every unused cache record;
#   * the disk-gated full image prune in section 3c runs `image prune -af`, likewise unwindowed;
#   * the dangling-record heal in section 0 runs both AND restarts dockerd.
# 3b and 3c rest on (a) never running from the mid-job critical path, (b) a fresh busy re-read
# immediately before each destructive call, and (c) a disk gate — a narrower guarantee than the rest of
# this script, spelled out at section 3b. Section 0 takes a confirmed job gap, then STOPS the runner and
# checks it is stopped before it touches anything, so no job of ours can start during it; see the notes
# there.
# The idle check below is therefore only a cheap "skip the work while obviously busy" optimization, not
# the safety mechanism. Best-effort; ALWAYS exits 0.
set -uo pipefail

ENV_FILE="${GITEA_CLEANUP_ENV_FILE:-/etc/gitea-runner-cleanup.env}"
# shellcheck disable=SC1090
[ -r "$ENV_FILE" ] && . "$ENV_FILE"

SERVICE="${GITEA_RUNNER_SERVICE:-gitea-act-runner.service}"
# Co-located runner services to ALSO treat as "busy" (shared Docker daemon). Space-separated.
# The literal `none` means NO peers, which is the default since the GitHub agent was retired
# (2026-10-12). An EMPTY value cannot mean "none", because `${VAR:-default}` reads empty as unset; so
# to re-add a peer, name its unit.
PEER_SERVICES="${GITEA_CLEANUP_PEER_SERVICES:-none}"
[ "$PEER_SERVICES" = "none" ] && PEER_SERVICES=""
DISK_PATH="${GITEA_CLEANUP_DISK_PATH:-/}"
# EVERY default below must equal the role default that renders the env file (defaults/main.yml ->
# templates/gitea-runner-cleanup.env.j2). They are not decoration: the test suite runs this script with
# GITEA_CLEANUP_ENV_FILE=/nonexistent, so these ARE the values under test, and where they disagreed
# with the role the deployed values were exercised by nothing at all. ROUTINE_UNTIL (48h vs the shipped
# 24h) and PRESSURE_PCT (80 vs the shipped 75) had both drifted that way. Section [M] of the test suite
# now derives the mapping from the env template and fails on any future divergence.
ROUTINE_UNTIL="${GITEA_CLEANUP_ROUTINE_UNTIL:-24h}"     # steady state: keep images/cache used within 24h
PRESSURE_PCT="${GITEA_CLEANUP_PRESSURE_PCT:-75}"        # disk% >= this -> tighten the window
PRESSURE_UNTIL="${GITEA_CLEANUP_PRESSURE_UNTIL:-6h}"
CRITICAL_PCT="${GITEA_CLEANUP_CRITICAL_PCT:-92}"        # disk% >= this -> hard window + actcache trim
CRITICAL_UNTIL="${GITEA_CLEANUP_CRITICAL_UNTIL:-5h}"    # clamped up to MIN_UNTIL_SEC — see clamp_win()
REAP_AGE_SEC="${GITEA_CLEANUP_REAP_AGE_SEC:-18000}"     # remove RUNNING containers older than this (5h)
# HARD FLOOR for every window that can overlap a job, in seconds. Under the containerd image store `until`
# compares c8dimages.Image.CreatedAt — the LOCAL record time, i.e. when THIS host pulled or tagged the
# image, NOT the image's build date. And in HOST mode an act_runner job creates no container, so
# filterImagesUsedByContainers() protects nothing: the window is the ONLY thing standing between a live
# job and an image it pulled at minute 0 to run at minute 50. Any window shorter than the job timeout
# (gitea_runner_job_timeout, 4h30m) can therefore delete an image out from under a running job.
# CRITICAL_UNTIL was 1h — below the job timeout — and section 4 applies it on the mid-job path, so the
# old comment there ("still protects a <1h running build") asserted a guarantee the code did not have.
# This is the same invariant REAP_AGE_SEC already documents for containers ("MUST exceed the job
# timeout"); the prune windows simply never had it applied.
MIN_UNTIL_SEC="${GITEA_CLEANUP_MIN_UNTIL_SEC:-18000}"   # 5h > 4h30m job timeout (4h > 3h until ailab#2301)
# Section 7 only, with the runner confirmed stopped. An absent setting gets 2h, an explicit empty
# value disables the sweep just like 0. Preserve that distinction across the default expansion.
IDLE_UNTIL_SEC="${GITEA_CLEANUP_IDLE_UNTIL_SEC:-7200}"
[[ -v GITEA_CLEANUP_IDLE_UNTIL_SEC && -z "$GITEA_CLEANUP_IDLE_UNTIL_SEC" ]] && IDLE_UNTIL_SEC=""
INFRA_EXCLUDE_RE="${GITEA_CLEANUP_INFRA_EXCLUDE_RE:-buildkit|buildx}" # never reap the persistent builder
ACTCACHE_DIR="${GITEA_CLEANUP_ACTCACHE_DIR:-/home/runner/act-runner/.cache/actcache}"
ACTCACHE_MAX_MB="${GITEA_CLEANUP_ACTCACHE_MAX_MB:-1536}"
WORKDIR_PARENT="${GITEA_RUNNER_WORKDIR_PARENT:-/home/runner/act-runner/work}"
WS_PRUNE_AGE_H="${GITEA_CLEANUP_WS_PRUNE_AGE_H:-48}" # 0 disables the stale-workspace prune
# How long a run may wait (wall clock) for the between-jobs gap before giving up — ONE budget per run,
# shared by the dangling-record heal and the busy gate (wait_for_gap). MUST stay below the unit's
# TimeoutStartSec minus the worst-case prune time.
IDLE_WAIT_SEC="${GITEA_CLEANUP_IDLE_WAIT_SEC:-600}"
# 1s, not 10s. Measured 2026-08-08 over 6h of real CI: ~96% of the gaps between consecutive
# jobs on a runner are <=10s (ci-runner-4: 272 of 283), so a 10s poll missed almost every one
# and every pressure sweep deferred forever while the disk climbed. The reclaim timer in this
# same role learned this already (30s -> 5s, for the same reason).
IDLE_POLL_SEC="${GITEA_CLEANUP_IDLE_POLL_SEC:-1}"
# ...but polling fast alone would make the OTHER failure worse: the busy signal reads false
# BETWEEN a live job's steps, and a 1s poll samples those sub-second blips constantly. So idle
# must be CONFIRMED across this many consecutive reads (~IDLE_CONFIRM_POLLS seconds of
# continuous quiet). An inter-step blip is far shorter than an inter-job gap; requiring
# persistence separates them without needing a signal act_runner does not offer.
IDLE_CONFIRM_POLLS="${GITEA_CLEANUP_IDLE_CONFIRM_POLLS:-3}"
# Hard SIZE cap for the docker build cache (bytes; 0 disables). Enforced with a full `builder prune -af`
# on the idle path only, re-checking the busy signal first and only once disk is at/over PRESSURE_PCT —
# see section 3b for why nothing cheaper bounds a continuously-reused cache, and for the residual race.
CACHE_MAX_BYTES="${GITEA_CLEANUP_CACHE_MAX_BYTES:-40000000000}"
# Disk% at which the full (unwindowed) image prune becomes available, on the idle path only. This
# REPLACES the old IMAGE_MAX_BYTES cap, which could not bound the disk: an absolute byte cap and the
# filesystem are independent quantities, so "images under cap" and "disk at 88%" were simultaneously
# true and the sweep had no lever at all between PRESSURE_PCT and CRITICAL_PCT (see section 3c).
# Sits between the two so the cheap windowed prunes always get first refusal.
# The `--filter until=` windows cannot retire images on their own — the measured age histogram was
# 35 images at 2h, 21 at 7h, 8 at 1h, i.e. almost everything younger than the pressure window, because
# CI pulls and builds faster than any age rule. So an unwindowed prune has to exist somewhere; keeping
# it idle-only and above this threshold is what makes it affordable.
FULL_PRUNE_PCT="${GITEA_CLEANUP_FULL_PRUNE_PCT:-88}"
# DRAIN UNDER PRESSURE (2026-12-21; the role default gitea_runner_cleanup_hold_pct explains the value).
# At/over HOLD_PCT with no job gap, act_runner is asked to stop taking jobs; its running job finishes,
# and the stopped runner is swept with both unwindowed prunes, then started. 0 disables the drain.
HOLD_PCT="${GITEA_CLEANUP_HOLD_PCT:-80}"
HOLD_COOLDOWN_SEC="${GITEA_CLEANUP_HOLD_COOLDOWN_SEC:-3600}" # at most one drain per this many seconds
DRAIN_SETTLE_SEC="${GITEA_CLEANUP_DRAIN_SETTLE_SEC:-30}"     # a stop seen finishing is waited for this long
DRAIN_START_WAIT_SEC="${GITEA_CLEANUP_DRAIN_START_WAIT_SEC:-60}" # a released runner is watched this long for active
CLEANUP_UNIT="${GITEA_CLEANUP_UNIT:-gitea-runner-cleanup.service}" # this script's unit (--drain-done)
# Dangling BuildKit record heal (section 0). 1 enables it.
HEAL_DANGLING="${GITEA_CLEANUP_HEAL_DANGLING:-1}"
# How far back the docker journal is searched for the failure signature. A record stays dangling until
# healed, but it is only FOUND through its errors: one whose last failed build is older than this (or
# rotated out of the journal) stays latent until a build fails on it again. ci-runner-9's record from
# 2026-10-04 was still live on 10-08 with no error since 10-05.
HEAL_LOOKBACK_SEC="${GITEA_CLEANUP_HEAL_LOOKBACK_SEC:-604800}"
# At most one heal attempt per window, whatever the record. A record that is still listed after a full
# heal is not retried at all: it stays on the alert for a human.
HEAL_COOLDOWN_SEC="${GITEA_CLEANUP_HEAL_COOLDOWN_SEC:-21600}"
# Pinned-cache heal (section 0, "no progress"): after this many CONSECUTIVE cap prunes (section 3b) that
# left the build cache still over CACHE_MAX_BYTES, the same heal runs without a journal signature. 0
# disables it. Shares HEAL_COOLDOWN_SEC and the heal's every safety step with the dangling-record heal.
HEAL_STUCK_TICKS="${GITEA_CLEANUP_HEAL_STUCK_TICKS:-3}"
HEAL_STATE="${GITEA_CLEANUP_HEAL_STATE:-/var/lib/gitea-runner-cleanup/buildkit-heal.state}"
# Shared-cache purge queue written by gitea-runner-cache-verify.py (nightly, as runner).
CACHE_PURGE_QUEUE="${GITEA_CACHE_PURGE_QUEUE:-/var/lib/gitea-runner-cache/purge.queue}"
CACHE_PURGE_STAMP="${GITEA_CLEANUP_CACHE_PURGE_STAMP:-$(dirname "$HEAL_STATE")/cache-purge-restart.stamp}"
CACHE_PURGE_RESTART_MIN_SEC="${GITEA_CLEANUP_CACHE_PURGE_RESTART_MIN_SEC:-21600}"
BEACON="${GITEA_CLEANUP_BEACON:-1}"
TEXTFILE_DIR="${GITEA_CLEANUP_TEXTFILE_DIR:-/var/lib/prometheus/node-exporter}"
# Cargo target sweep (section 6). Roots searched for Cargo target directories, space-separated; each must be
# an absolute path of at least two components. TARGET_KEEP_H=0 disables the sweep.
TARGET_ROOTS="${GITEA_CLEANUP_TARGET_ROOTS:-/home/runner/.cache}"
TARGET_MAXDEPTH="${GITEA_CLEANUP_TARGET_MAXDEPTH:-4}"          # how deep under a root a target dir may sit
TARGET_KEEP_H="${GITEA_CLEANUP_TARGET_KEEP_H:-72}"             # files unread this long go (at/over PRESSURE_PCT, or the age sweep)
TARGET_KEEP_CRITICAL_H="${GITEA_CLEANUP_TARGET_KEEP_CRITICAL_H:-24}" # at/over CRITICAL_PCT
TARGET_MIN_FREE_MB="${GITEA_CLEANUP_TARGET_MIN_FREE_MB:-1024}" # below this much to gain, the runner is not held
# 1 = also sweep BELOW pressure: age alone (TARGET_KEEP_H) decides, on every idle tick, with the same guards
# (confirmed gap, runner held and drained, TARGET_MIN_FREE_MB). 0 = only at/over PRESSURE_PCT (the original
# behaviour). Why it exists: the root disks were grown 120 -> 200 -> 250 GB, so PRESSURE_PCT (75%) now sits
# ~188 GB up and was never reached; the targets piled up unswept (41 GB on ci-runner-1, 2026-11-18) on a
# QLC drive whose fill and wear etcd pays for. The docker levers stay disk-gated on purpose: an age sweep
# rebuilds only what a later build needs, a forced docker prune re-pulls everything (variables.tf).
TARGET_AGE_SWEEP="${GITEA_CLEANUP_TARGET_AGE_SWEEP:-0}"
# The age path's own floor: below pressure the runner is held only when at least this much would go. The
# pressure and critical paths keep TARGET_MIN_FREE_MB, where a small gain is exactly what is wanted.
TARGET_AGE_MIN_FREE_MB="${GITEA_CLEANUP_TARGET_AGE_MIN_FREE_MB:-1024}"
# The age path walks the target dirs at most once per this many hours (0 = every idle tick). The stamp is
# written when a walk finds less than the floor, or after a sweep; a busy or held tick retries next tick.
TARGET_AGE_EVERY_H="${GITEA_CLEANUP_TARGET_AGE_EVERY_H:-6}"
TARGET_AGE_STAMP="${GITEA_CLEANUP_TARGET_AGE_STAMP:-$(dirname "$HEAL_STATE")/target-age-sweep.stamp}"
BUILDKIT_DB="${GITEA_CLEANUP_BUILDKIT_DB:-/var/lib/docker/buildkit/cache.db}" # its size goes in the beacon
# Leaked buildx builders (a read-only metric, see write_buildx_leak_metric): a builder container counts as
# leaked once BuildKit has written nothing to its state volume for this long (12h, against a 4h30m job timeout).
BUILDX_LEAK_IDLE_SEC="${GITEA_CLEANUP_BUILDX_LEAK_IDLE_SEC:-43200}"
# Sizing a leaked volume walks it (du), so each size is cached this long per volume, and recomputed sooner
# when the volume's activity changes.
BUILDX_SIZE_TTL_SEC="${GITEA_CLEANUP_BUILDX_SIZE_TTL_SEC:-3600}"
BUILDX_SIZE_CACHE="${GITEA_CLEANUP_BUILDX_SIZE_CACHE:-$(dirname "$HEAL_STATE")/buildx-size.cache}"

# (No docker CLI -> exit 0 happens at the start of section 0, AFTER the runner recovery, which needs
# only systemctl: a heal that left the runner stopped must still be recovered without docker.)
log() { logger -t gitea-runner-cleanup -- "$*" 2>/dev/null || true; }
disk_pct() { df --output=pcent "$DISK_PATH" 2>/dev/null | tail -1 | tr -dc '0-9'; }
# Build-cache size in bytes (docker's HumanSize is base-1000, hence --from=si); empty when unreadable.
build_cache_bytes() {
  timeout 60 docker system df --format '{{.Type}}|{{.Size}}' 2>/dev/null \
    | awk -F'|' '$1=="Build Cache"{sub(/B$/,"",$2);print $2}' | numfmt --from=si 2>/dev/null
}
is_num() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }

# Clamp a `--filter until=` window UP to MIN_UNTIL_SEC and emit it in seconds (docker accepts a bare
# duration like `18000s`). Fails SAFE in both directions: anything unparseable becomes the floor rather
# than being passed through, so a typo'd override can never widen the deletion set.
clamp_win() {
  local w="${1:-}" n u s floor
  # The FLOOR itself must be validated before it is used as one. An empty or non-numeric override
  # otherwise propagates straight into the filter: `MIN_UNTIL_SEC='' clamp_win garbage` emitted the
  # bare string `s`, docker rejected `--filter until=s`, and every prune call site swallows its own
  # errors (`|| true`) — so a single typo'd override would have silently disabled ALL window prunes
  # while the sweep still reported success. Fall back to the built-in 5h rather than trusting it (it must
  # exceed the job timeout too, so it moves with MIN_UNTIL_SEC's default).
  floor="$MIN_UNTIL_SEC"
  if ! is_num "$floor" || [ "$floor" -le 0 ]; then
    log "MIN_UNTIL_SEC='${MIN_UNTIL_SEC}' is not a positive integer -> using the built-in 18000s floor"
    floor=18000
  fi
  n="${w%[smhd]}"; u="${w#"$n"}"
  if ! is_num "$n"; then printf '%ss' "$floor"; return 0; fi
  case "$u" in
    s) s=$(( n )) ;; m) s=$(( n * 60 )) ;; h) s=$(( n * 3600 )) ;; d) s=$(( n * 86400 )) ;;
    *) printf '%ss' "$floor"; return 0 ;;
  esac
  if [ "$s" -lt "$floor" ]; then
    log "window ${w} is below the ${floor}s job-timeout floor -> clamped"
    s="$floor"
  fi
  printf '%ss' "$s"
}

# Every write also carries buildkit_db_bytes, the size of BuildKit's bbolt metadata file, which never shrinks
# (24.6 GB on ci-runner-2 on 2026-11-08 against 0.2-2.5 GB on the rest; `docker system df` does not count
# it). In EVERY write, not just a completed sweep's: the busy early exits rewrite this file too, and a
# series that vanishes on those ticks would reset CIRunnerBuildkitDbLarge's `for` on any busy runner.
# A stat; callers must not pass the field themselves (a duplicate line breaks the whole file's parse).
write_beacon() {
  [ "$BEACON" = 1 ] && [ -d "$TEXTFILE_DIR" ] || return 0
  local f="$TEXTFILE_DIR/gitea_runner_cleanup.prom" tmp bk
  tmp="$(mktemp "$f.XXXX" 2>/dev/null)" || return 0
  bk="$(stat -c %s "$BUILDKIT_DB" 2>/dev/null)"; is_num "$bk" || bk=0
  # Include drain and idle image sweep metrics on EVERY write, even busy exits.
  # drain_since is a TIMESTAMP, so the rule computes the age with time(): a beacon that stops being written
  # mid-drain then still ages, where an age computed here would freeze.
  local dp ds hs hf idle_total idle_freed
  dp="$(state_get drain_pending)"; is_num "$dp" || dp=0
  ds="$(state_get drain_since)"; is_num "$ds" || ds=0
  [ "$dp" = 1 ] || ds=0
  hs="$(state_get held_sweeps_total)"; is_num "$hs" || hs=0
  hf="$(state_get held_sweep_freed)"; is_num "$hf" || hf=0
  idle_total="$(state_get idle_sweeps_total)"; is_num "$idle_total" || idle_total=0
  idle_freed="$(state_get idle_sweep_freed)"; is_num "$idle_freed" || idle_freed=0
  { for kv in "$@"; do printf 'gitea_runner_cleanup_%s %s\n' "${kv%% *}" "${kv#* }"; done
    printf 'gitea_runner_cleanup_buildkit_db_bytes %s\n' "$bk"
    printf 'gitea_runner_cleanup_%s %s\n' drain_pending "$dp" drain_since_seconds "$ds" held_sweeps_total "$hs" \
      held_sweep_freed_percent "$hf" idle_sweeps_total "$idle_total" idle_sweep_freed_percent "$idle_freed" \
      destructive_skipped_busy "${destructive_skipped_busy:-0}"; } > "$tmp"
  chmod 0644 "$tmp" 2>/dev/null || true # mktemp is 0600; node_exporter (non-root) must be able to read it
  mv -f "$tmp" "$f" 2>/dev/null || rm -f "$tmp"
}

# Busy check across the co-located runners sharing this Docker daemon. The two runners need DIFFERENT
# signals, and using one for both is what starved this timer:
#
#   * act_runner (ours) spawns the job's step processes directly under its MainPID, so "MainPID has
#     children" really does mean "a job is running". (It reads false briefly BETWEEN steps — hence
#     idle_confirmed() below, which requires the quiet to persist.)
#   * The GitHub agent does NOT work that way. Its unit runs a supervisor, `run.sh`, which ALWAYS has
#     a `run-helper.sh` child whether or not a job is running. Applying the children test to it made
#     the peer read BUSY permanently, so the sweep could never see an idle window: measured
#     2026-08-08 on ci-runner-2/4/5 — gitea children 0 (idle), peer children 1 (its helper), and
#     ZERO gap-catches fleet-wide in 90 minutes while disks climbed to 93%. The agent's real per-job
#     process is Runner.Worker, which exists only while a job runs, so match that instead.
#
# This is deliberately narrow: a wrong answer here either starves reclamation (what happened) or
# prunes through a live job (the containerd-GC race). Every uncertain read below therefore returns
# BUSY — see the per-branch notes in any_job_running(), which implement that rather than assert it.
#
# Containers are NOT part of this signal, so a container a cancelled job left running (the k3d registry
# of ailab#2301) cannot make the host read busy: what such a leftover costs is its disk and the images it
# pins from `image prune -af`. The reaper removes k3d leftovers on the reclaim tick (gitea-runner-reap.py).
# What does starve it is a queue whose gaps between jobs are all shorter than the idle confirmation
# (IDLE_CONFIRM_POLLS reads, IDLE_POLL_SEC apart), leftover or not.
PEER_JOB_PROCESS_RE="${GITEA_CLEANUP_PEER_JOB_PROCESS_RE:-Runner\.Worker}"

# EVERY uncertain answer below returns BUSY. That is not decoration: an unreadable signal misread as
# idle is how a prune reaches a live job, which is the failure this entire gate exists to prevent.
# Costs of the two directions are asymmetric — a false BUSY delays reclamation by one tick (~15min),
# a false IDLE can red a running job and, at worst, corrupt an in-flight pull.
any_job_running() {
  local svc mp state rc
  # OURS: children of MainPID. `systemctl show` failing, or returning something non-numeric, means we
  # do not know what the daemon is doing — so assume it is working.
  if ! mp="$(systemctl show -p MainPID --value "$SERVICE" 2>/dev/null)"; then
    log "cannot read $SERVICE MainPID -> assuming BUSY"; return 0
  fi
  if ! is_num "$mp"; then
    log "unreadable $SERVICE MainPID '$mp' -> assuming BUSY"; return 0
  fi
  # MainPID 0 is a definite answer: the daemon is not running, so it has no job.
  if [ "$mp" -gt 0 ] && [ -n "$(pgrep -P "$mp" 2>/dev/null || true)" ]; then return 0; fi

  for svc in $PEER_SERVICES; do
    # Only a CONFIRMED `inactive` proves the peer has no job. active/activating/deactivating/failed
    # can all coexist with a live worker, and a systemctl/DBus failure tells us nothing at all — so
    # everything except `inactive` falls through to the worker probe rather than being skipped.
    # NB `systemctl is-active` PRINTS the state and EXITS NONZERO for anything but active — 3 for
    # `inactive`. A `cmd || fallback` assignment therefore clobbers the very value we want, making the
    # `inactive` test below unreachable and turning this into a host-global probe on every tick.
    # Capture first, and only fall back when nothing was printed at all (systemctl/DBus truly failed).
    state="$(systemctl is-active "$svc" 2>/dev/null)"; [ -n "$state" ] || state="unreadable"
    [ "$state" = "inactive" ] && continue
    # pgrep: 0 = matched (busy), 1 = definitively no match (idle). ANY other rc is an error — a bad
    # regex override, a /proc read failure — and must NOT be read as "no job", because idle_confirmed()
    # calls this repeatedly and a persistent error would otherwise look like stable quiet.
    pgrep -f "$PEER_JOB_PROCESS_RE" >/dev/null 2>&1; rc=$?
    case "$rc" in
      0) return 0 ;;
      1) : ;;
      *) log "peer job probe failed for $svc (pgrep rc=$rc) -> assuming BUSY"; return 0 ;;
    esac
  done
  return 1
}

# Idle CONFIRMED: not merely "one read said no children", but quiet across IDLE_CONFIRM_POLLS
# consecutive reads. Returns 0 (idle) only if every read is idle. Used for the wait loop's exit and
# for the re-check before the destructive cap prune, so both reject the between-steps false idle.
idle_confirmed() {
  local i=0
  while [ "$i" -lt "$IDLE_CONFIRM_POLLS" ]; do
    any_job_running && return 1
    i=$(( i + 1 ))
    [ "$i" -lt "$IDLE_CONFIRM_POLLS" ] && sleep "$IDLE_POLL_SEC"
  done
  return 0
}

# Prune the build cache of every NON-default buildx builder. `docker builder prune` only reaches the
# default builder; CI's setup-buildx-action creates docker-container-driver builders (buildx_buildkit_*)
# whose cache it never sees and which are EXCLUDED from container reaping (INFRA_EXCLUDE_RE) — so without
# this their cache grows unbounded (the ~41 GB of build cache seen on the wedged ci-runner-2). Window-safe
# (same `--filter until=` retention as the default-builder prune), so it can run under the pressure gate.
# NB measured 2026-11-17: this runs as root, and root's `docker buildx ls` lists only root's builders, while
# the jobs' builders are registered under /home/runner/.docker/buildx. So on the runners this reaches only
# `default` (skipped). What those builders leak is measured by write_buildx_leak_metric, not removed.
prune_extra_builders() {
  local win="$1" b
  docker buildx ls --format '{{.Name}}' 2>/dev/null | grep -vE '^$|^default$' | sort -u | while read -r b; do
    timeout 300 docker buildx prune -f --filter "until=$win" --builder "$b" >/dev/null 2>&1 || true
  done
}

# ---- 0. dangling BuildKit record heal --------------------------------------------------------------
# The failure: a build that loses its client while BuildKit commits a layer (a cancelled run, or a
# client session whose healthcheck dies — ci-runner-1, 2026-10-07 21:29:55) leaves an immutable cache
# record Y whose content lives only in a mutable ref X, and X's snapshot is gone. Every later build
# that reuses Y tries to finalize it and fails, whatever the PR:
#   failed to commit <X> to <Y> during finalize: failed to stat active key during commit:
#   snapshot <X> does not exist: not found
# It does not clear on its own. Seen on ci-runner-3 (09-28), ci-runner-9 (10-04: 33 failed builds in
# 14h, then latent once the failing key stopped being reused; on 10-08 Y was still listed, `COPY src/
# src/`, usage count 34) and ci-runner-1 (10-07).
#
# The sweep below does not remove it, and on ci-runner-1 `builder prune -af` alone reclaimed 0 B. The
# working explanation, not proven, is that the image store pins the record and dockerd's BuildKit keeps
# it active until dockerd restarts. What IS established is the repair that worked by hand on
# ci-runner-3 and ci-runner-1: image prune -af, restart dockerd, builder prune -af. It costs the runner
# its warm images and cache, and the next jobs re-pull from the registry mirror.
#
# DETECTION takes two independent reads. The docker journal names (X, Y) pairs; BuildKit itself, via
# `docker builder du --verbose`, must still list Y as a live record. That answer comes from the active
# store's own index, so a pair that was already healed is ignored however long its lines stay in the
# journal, and neither freed database pages nor a previous snapshotter's files can count as evidence.
# Every read that FAILS is unknown, never "clean": no heal, and the beacon keeps its last known value.
#
# SAFETY, in order: no earlier heal's recovery pending; a confirmed job gap; the attempt and the
# "runner held" marker persisted (else no heal); the runner stopped AND seen stopped (else nothing
# destructive runs); the co-located peer re-read idle before each destructive step. The runner
# is started again from an EXIT/TERM trap, and because SIGKILL skips every trap, the persisted marker
# makes every later invocation (each tick, and this unit's ExecStopPost via --recover-runner) start it
# until it is seen active.

HEAL_BEACON_FILE="$TEXTFILE_DIR/gitea_runner_buildkit_heal.prom"

# State: key=value lines, values [a-z0-9]. Parsed, never sourced: this root script both writes and reads it.
state_get() { sed -n "s/^$1=\([a-z0-9]*\)$/\1/p" "$HEAL_STATE" 2>/dev/null | tail -1; }
# state_set <key> <value> [<key> <value>...]: one atomic rewrite that keeps every other key. Returns
# non-zero when it could not persist; the heal treats that as "do not proceed".
state_set() {
  local tmp re="" n rc
  mkdir -p "$(dirname "$HEAL_STATE")" 2>/dev/null || return 1
  # An existing file we cannot read would be rewritten without its other keys (runner_held among them).
  if [ -e "$HEAL_STATE" ] && [ ! -r "$HEAL_STATE" ]; then return 1; fi
  tmp="$(mktemp "$HEAL_STATE.XXXX" 2>/dev/null)" || return 1
  for (( n = 1; n < $#; n += 2 )); do re="$re|${!n}"; done
  # Every write is checked: the file is only renamed into place once it was built completely.
  if [ -e "$HEAL_STATE" ]; then
    grep -vE "^(${re#|})=" "$HEAL_STATE" > "$tmp"; rc=$?
    [ "$rc" -le 1 ] || { rm -f "$tmp"; return 1; } # 1 = no other keys, which is fine; 2 = an error
  fi
  while [ $# -ge 2 ]; do
    printf '%s=%s\n' "$1" "$2" >> "$tmp" || { rm -f "$tmp"; return 1; }
    shift 2
  done
  mv -f "$tmp" "$HEAL_STATE" || { rm -f "$tmp"; return 1; }
}

# Its own file, so the cleanup beacon's field set (which CIRunnerCleanupBeaconFieldMissing checks) is
# unchanged. runner_held 1 = a heal stopped the runner and has not seen it active since.
write_heal_beacon() { # <dangling_record 0|1>
  [ "$BEACON" = 1 ] && [ -d "$TEXTFILE_DIR" ] || return 0
  local tmp held lh ht pf
  held="$(state_get runner_held)"; is_num "$held" || held=0
  lh="$(state_get last_heal)"; is_num "$lh" || lh=0
  ht="$(state_get heals_total)"; is_num "$ht" || ht=0
  # 1 = a full pinned-cache heal left the build cache over its cap; not retried until seen under it.
  pf="$(state_get stuck_failed)"; is_num "$pf" || pf=0
  tmp="$(mktemp "$HEAL_BEACON_FILE.XXXX" 2>/dev/null)" || return 0
  printf 'gitea_runner_buildkit_%s %s\n' dangling_record "$1" runner_held "$held" \
    heal_last_seconds "$lh" heals_total "$ht" pinned_cache_failed "$pf" > "$tmp"
  chmod 0644 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$HEAL_BEACON_FILE" 2>/dev/null || rm -f "$tmp"
}

# ---- leaked buildx builders: MEASURED, never removed here (2026-11-17) -------------------------------
# docker/setup-buildx-action (and `docker buildx create`) start a docker-container builder per job: a
# container buildx_buildkit_<name> (buildkitd) and a volume buildx_buildkit_<name>_state that holds its
# whole build cache. The action removes both in its post step, so a cancelled or killed job leaves them
# behind, and nothing reclaims them (section 2 excludes builders; the per-builder prunes cannot see them).
# 2026-11-17: 20.1 GB on ci-runner-9, 20.5 GB on ci-runner-10, two builders running 14h on ci-runner-5.
# Removing one safely needs a job-admission guarantee this script does not have (a build can attach
# between any check and the removal), so the cleanup only MEASURES them, and CIRunnerLeakedBuildxBuilders
# sends an operator to the idle-only manual reap in docs/runbooks/ci-runners.md.
# Leaked = EITHER a buildx_buildkit_*_state volume no container uses, OR a buildx_buildkit_* container
# whose own state volume shows no BuildKit write for BUILDX_LEAK_IDLE_SEC. Not the container's age: a
# builder that later jobs reuse by name (rmv-builder on ci-runner-9) can be weeks old and in use, and a
# build writes BuildKit's bbolt databases (cache.db, history.db, runc-overlayfs/metadata_v2.db, ...), so
# their newest mtime is the builder's last activity. A builder whose databases cannot be found (none yet,
# or a layout this does not know) is UNKNOWN and not counted: a directory's own mtime says nothing about
# writes to the files in it. A container with no state volume is not counted either.
# Written to its own file every tick; a read that fails or times out writes NOTHING, so the last value
# stays, as the heal beacon does. Sizes come from a per-volume cache (BUILDX_SIZE_CACHE, see
# buildx_volume_bytes), so a leaked volume is walked at most once per BUILDX_SIZE_TTL_SEC.
BUILDX_LEAK_FILE="$TEXTFILE_DIR/gitea_runner_buildx_leak.prom"
# The mountpoint of volume <v>; non-zero when unreadable.
buildx_volume_dir() {
  local mp
  mp="$(timeout 30 docker volume inspect -f '{{.Mountpoint}}' "$1" 2>/dev/null)" && [ -n "$mp" ] && [ -d "$mp" ] || return 1
  printf '%s' "$mp"
}
# Epoch seconds of BuildKit's last write in the state dir <dir>: the newest mtime among the *.db files in
# its first three levels. Bounded and cheap: no walk of the snapshots. 0 = found; 1 = the read failed;
# 2 = no database there, so the activity is UNKNOWN.
buildx_last_write() {
  local dbs newest
  dbs="$(timeout 30 find "$1" -maxdepth 3 -type f -name '*.db' -printf '%T@\n' 2>/dev/null)" || return 1
  [ -n "$dbs" ] || return 2
  newest="$(printf '%s\n' "$dbs" | sed 's/\..*$//' | sort -n | tail -n 1)"
  is_num "$newest" || return 1
  printf '%s' "$newest"
}
# Bytes volume <v> (mounted at <dir>, activity <act>) holds on disk. From BUILDX_SIZE_CACHE when its entry
# has the same activity and is younger than BUILDX_SIZE_TTL_SEC; else a bounded du, which refreshes the
# entry. Every entry used is queued in bx_size_cache_next, which replaces the cache at the end of a pass.
# The cache is "<volume> <activity> <sized at> <bytes>" lines, parsed and validated, never sourced.
# The size is left in bx_bytes (not printed: a $(...) subshell would lose the queued entry). Non-zero when
# the volume cannot be sized.
bx_size_cache_next=""; bx_bytes=0
# A canonical, bounded decimal: what a number must be before $(( )) sees it. is_num is not enough here:
# bash arithmetic reads 08 as a bad octal number (and aborts), and 2^63 wraps negative. 15 digits is
# 999 TB, far past any disk.
is_canon_num() { [[ "${1:-}" =~ ^(0|[1-9][0-9]{0,14})$ ]]; }
buildx_volume_bytes() {
  local v="$1" d="$2" act="$3" now ttl line cv ca cat cb b
  now="$(date +%s)"; ttl="$BUILDX_SIZE_TTL_SEC"; is_num "$ttl" || ttl=3600
  line="$(awk -v v="$v" '$1 == v { print; exit }' "$BUILDX_SIZE_CACHE" 2>/dev/null)"
  read -r cv ca cat cb <<< "$line"
  # Anything in the cache that is not a canonical bounded decimal is a miss, not a number.
  if [ "${cv:-}" = "$v" ] && [ "${ca:-}" = "$act" ] && is_canon_num "${cat:-}" && is_canon_num "${cb:-}" \
     && [ "$cat" -le "$now" ] && [ $(( now - cat )) -lt "$ttl" ]; then
    b="$cb"
  else
    b="$(timeout 120 du -sxB1 "$d" 2>/dev/null | cut -f1)" && is_canon_num "$b" || return 1
    cat="$now"
  fi
  bx_size_cache_next="${bx_size_cache_next}${v} ${act} ${cat} ${b}
"
  bx_bytes="$b"
}
write_buildx_leak_metric() {
  [ "$BEACON" = 1 ] && [ -d "$TEXTFILE_DIR" ] || return 0
  local idle_max ids cid meta name mounts v mp t rc b bytes=0 count=0 tmp vols
  idle_max="$BUILDX_LEAK_IDLE_SEC"; is_num "$idle_max" && [ "$idle_max" -gt 0 ] || idle_max=43200
  bx_size_cache_next=""
  ids="$(timeout 30 docker ps -aq --filter name=buildx_buildkit_ 2>/dev/null)" \
    || { log "buildx leak metric: cannot list containers -> not updated"; return 0; }
  for cid in $ids; do
    meta="$(timeout 30 docker inspect -f '{{.Name}}|{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}' "$cid" 2>/dev/null)" \
      || { log "buildx leak metric: cannot inspect $cid -> not updated"; return 0; }
    IFS='|' read -r name mounts <<< "$meta"
    # The name filter is a substring match; this is the exact shape.
    grep -qE '^/buildx_buildkit_[A-Za-z0-9][A-Za-z0-9_.-]*$' <<< "$name" || continue
    for v in $mounts; do
      [ "$v" = "buildx_buildkit_${name#/buildx_buildkit_}_state" ] || continue
      mp="$(buildx_volume_dir "$v")" || { log "buildx leak metric: cannot find $v -> not updated"; return 0; }
      rc=0; t="$(buildx_last_write "$mp")" || rc=$?
      case "$rc" in
        0) : ;;
        2) log "buildx leak metric: no BuildKit database in $v -> activity unknown, not counted"; continue ;;
        *) log "buildx leak metric: cannot read $v's activity -> not updated"; return 0 ;;
      esac
      [ $(( $(date +%s) - t )) -ge "$idle_max" ] || continue
      buildx_volume_bytes "$v" "$mp" "$t" || { log "buildx leak metric: cannot size $v -> not updated"; return 0; }
      count=$(( count + 1 )); bytes=$(( bytes + bx_bytes ))
    done
  done
  vols="$(timeout 30 docker volume ls -q --filter dangling=true --filter name=buildx_buildkit_ 2>/dev/null)" \
    || { log "buildx leak metric: cannot list volumes -> not updated"; return 0; }
  for v in $vols; do
    grep -qE '^buildx_buildkit_[A-Za-z0-9][A-Za-z0-9_.-]*_state$' <<< "$v" || continue
    mp="$(buildx_volume_dir "$v")" || { log "buildx leak metric: cannot find $v -> not updated"; return 0; }
    # Unattached counts whatever its activity; the activity only keys its cached size ("none" = no database).
    rc=0; t="$(buildx_last_write "$mp")" || rc=$?
    case "$rc" in
      0) : ;;
      2) t=none ;;
      *) log "buildx leak metric: cannot read $v's activity -> not updated"; return 0 ;;
    esac
    buildx_volume_bytes "$v" "$mp" "$t" || { log "buildx leak metric: cannot size $v -> not updated"; return 0; }
    count=$(( count + 1 )); bytes=$(( bytes + bx_bytes ))
  done
  tmp="$(mktemp "$BUILDX_LEAK_FILE.XXXX" 2>/dev/null)" || return 0
  printf 'gitea_runner_buildx_leaked_bytes %s\ngitea_runner_buildx_leaked_builders %s\n' "$bytes" "$count" > "$tmp" \
    || { rm -f "$tmp"; return 0; }
  chmod 0644 "$tmp" 2>/dev/null || true # mktemp is 0600; node_exporter (non-root) must be able to read it
  mv -f "$tmp" "$BUILDX_LEAK_FILE" 2>/dev/null || rm -f "$tmp"
  # The size cache keeps only the volumes sized this pass. An optimisation: failing to write it is harmless.
  mkdir -p "$(dirname "$BUILDX_SIZE_CACHE")" 2>/dev/null || true
  tmp="$(mktemp "$BUILDX_SIZE_CACHE.XXXX" 2>/dev/null)" || return 0
  if ! { printf '%s' "$bx_size_cache_next" > "$tmp" && mv -f "$tmp" "$BUILDX_SIZE_CACHE" 2>/dev/null; }; then
    rm -f "$tmp"
  fi
}

# A heal stopped the runner and has not seen it active since -> start it. Idempotent; runs at the top
# of every invocation and as this unit's ExecStopPost (--recover-runner), so even a heal killed outright
# gets the runner back within a tick.
recover_runner() {
  [ "$(state_get runner_held)" = 1 ] || return 0
  local st
  st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
  case "$st" in
    active) state_set runner_held 0 || log "heal: $SERVICE is back but $HEAL_STATE could not be updated" ;;
    activating | reloading) : ;; # a start is already in flight
    *)
      log "heal: $SERVICE is '${st:-unreadable}' after a heal stopped it -> starting it again"
      systemctl start --no-block "$SERVICE" >/dev/null 2>&1 || log "heal: FAILED to queue a start of $SERVICE"
      ;;
  esac
}

# BuildKit's live record list, printed; non-zero when it cannot be read.
buildkit_records() { timeout -k 10 120 docker builder du --verbose 2>/dev/null; }

# Is Y (arg 1) a record in the listing (arg 2)? 0 = listed, 1 = not listed, 2 = matcher error.
record_in() {
  local rc
  # A here-string, not `printf | grep -q`: under pipefail an early-exiting grep -q can SIGPIPE the
  # writer on a large listing, and that 141 would read as "not listed".
  grep -qE "^ID:[[:space:]]+$1[[:space:]]*$" <<< "$2"; rc=$?
  case "$rc" in 0 | 1) return "$rc" ;; *) return 2 ;; esac
}

# Print "Y X" for EVERY journal pair whose Y BuildKit still lists. 0 = at least one, 1 = none, 2 = a
# read failed. Every pair in the window is checked against ONE listing, so healed pairs cannot crowd
# out a live one and a long journal does not mean a long run. All live pairs are returned, not the
# first: the caller must be able to skip a failed record and still heal another record behind it.
find_dangling() {
  local since journal pairs live y x rc any=1
  since=$(( $(date +%s) - HEAL_LOOKBACK_SEC ))
  journal="$(timeout -k 10 60 journalctl -u docker.service --since "@$since" --no-pager -o cat 2>/dev/null)" || return 2
  # \1: the snapshot reported missing must be the X being committed — anything else is another failure.
  pairs="$(printf '%s\n' "$journal" \
    | sed -n 's/.*failed to commit \([a-z0-9][a-z0-9]*\) to \([a-z0-9][a-z0-9]*\) during finalize: .*snapshot \1 does not exist: not found.*/\2 \1/p' \
    | sort -u)" || return 2 # a failed parse is unknown, not "none" (pipefail carries the status)
  [ -n "$pairs" ] || return 1
  live="$(buildkit_records)" || return 2
  while read -r y x; do
    record_in "$y" "$live"; rc=$?
    case "$rc" in
      0) printf '%s %s\n' "$y" "$x"; any=0 ;;
      1) : ;;
      *) return 2 ;;
    esac
  done <<< "$pairs"
  return "$any"
}

# Wait for a CONFIRMED job gap, within ONE wall-clock budget of IDLE_WAIT_SEC per run. The deadline is
# set by the first call and shared by every later one (the heal in section 0, then the busy gate), so
# a tick that already spent the budget waiting for a gap that never came does not wait a second time:
# the unit's TimeoutStartSec is sized for one IDLE_WAIT_SEC, not two. The deadline is checked BEFORE
# each read, so no read starts after it; a read already under way can still run past it by its own
# confirm polls ((IDLE_CONFIRM_POLLS-1) x IDLE_POLL_SEC). A call with the budget spent — or with
# IDLE_WAIT_SEC=0 — reads nothing and returns "no gap".
gap_deadline=""
wait_for_gap() {
  [ -n "$gap_deadline" ] || gap_deadline=$(( $(date +%s) + IDLE_WAIT_SEC ))
  while [ "$(date +%s)" -lt "$gap_deadline" ]; do
    idle_confirmed && return 0
    sleep "$IDLE_POLL_SEC"
  done
  return 1
}

# Trap-safe: queue the start and return; the marker covers a start that never completes.
heal_owned=0
heal_start_runner() {
  [ "$heal_owned" -eq 1 ] || return 0
  heal_owned=0
  systemctl start --no-block "$SERVICE" >/dev/null 2>&1 || log "heal: FAILED to queue a start of $SERVICE (runner_held stays set; the next tick retries)"
}

# A heal's or sweep's stop that returns with the unit still deactivating caught a job that slipped
# in after the idle read, and act_runner now drains it for up to the job timeout. That wait IS a drain, so
# it is handed to the drain: no runner_held (whose alert pages at 30 min) for a runner that is only
# finishing a job, no start queued behind the stop, and the held sweep and release follow the job's end
# (CIRunnerDrainStuck if it never ends). Not while the drain is disabled (HOLD_PCT=0): the old release.
hand_stop_to_drain() { # <who>
  is_num "$HOLD_PCT" && [ "$HOLD_PCT" -gt 0 ] || return 1
  state_set drain_pending 1 drain_since "$(date +%s)" drain_restart 0 runner_held 0 || return 1
  heal_owned=0; trap - EXIT TERM INT
  log "$1: $SERVICE is still finishing a job after the stop -> handed to the drain (swept and started when it ends)"
}

# Every non-trap exit of a heal: queue the start, give it a bounded chance to be seen, and release
# runner_held as soon as it is (recover_runner). Whatever is still pending, the next tick covers.
heal_release_runner() {
  local i=0
  heal_start_runner
  trap - EXIT TERM INT
  [ "$(state_get runner_held)" = 1 ] || return 0
  while [ "$i" -lt 120 ]; do
    case "$(systemctl is-active "$SERVICE" 2>/dev/null)" in active | failed) break ;; esac
    sleep 1; i=$(( i + 1 ))
  done
  recover_runner
}

# heal_dangling_record <Y> <X>, after wait_for_gap. 0 = Y is gone afterwards; 1 = Y is still listed
# after the full heal, or the heal stopped part-way; 2 = could not finish or verify (the docker restart
# failed, or the listing is unreadable) — retried after the cooldown; 3 = did not start (an earlier
# recovery pending, runner in transition, the attempt not persistable), or stopped before anything
# destructive with the cooldown given back.
# An EMPTY Y is the pinned-cache heal (no journal signature, see HEAL_STUCK_TICKS): the same steps in the
# same order, and 0 means only that the heal ran to its end; the caller judges it by the cache size.
heal_dangling_record() {
  local y="$1" x="$2" st live prev_last prev_total
  # An earlier heal's recovery is still pending (recover_runner ran at the top of this tick and has not
  # seen the runner active). This heal would see that runner stopped, take it for an operator's, and
  # overwrite the marker that keeps it being restarted. The marker wins; the alert covers the wait.
  if [ "$(state_get runner_held)" = 1 ]; then
    log "heal: an earlier heal's runner recovery is still pending -> not healing this tick"
    return 3
  fi
  st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
  case "$st" in
    active) heal_owned=1 ;;
    inactive | failed) heal_owned=0 ;; # stopped by someone else: heal, and leave it stopped
    *) log "heal: $SERVICE is '${st:-unreadable}' -> not healing this tick"; return 3 ;;
  esac
  # Persist the attempt BEFORE anything changes: the cooldown has to hold on exactly the paths where
  # this run never reaches its end (SIGTERM at TimeoutStartSec, SIGKILL), and runner_held is what lets
  # a later invocation recover a runner this one stopped.
  prev_last="$last_heal"; prev_total="$heals_total"
  if ! state_set last_heal "$(date +%s)" heals_total "$(( heals_total + 1 ))" runner_held "$heal_owned"; then
    heal_owned=0
    log "heal: cannot persist the attempt to $HEAL_STATE -> not healing (no cooldown and no runner recovery without it)"
    return 3
  fi
  heals_total=$(( heals_total + 1 ))
  trap heal_start_runner EXIT
  trap 'exit 143' TERM INT
  if [ "$heal_owned" -eq 1 ]; then
    # Stop OUR runner so it takes no job while dockerd restarts. KillMode=mixed + shutdown_timeout make
    # the stop drain: a job that slipped in after the idle read finishes before act_runner exits. Since
    # 2026-12-21 that drain is the whole job timeout (shutdown_timeout 275 min), so 700s no longer covers a
    # long one: the client gives up, the unit reads `deactivating`, nothing touches docker, and the start
    # queued below runs once the job has finished (runner_held covers the wait).
    # The co-located GitHub agent is NOT stopped: it is dormant, and stopping and re-starting its
    # registration wrapper would change a unit this script does not own. It is re-checked right before
    # each destructive step below instead; a peer job that starts INSIDE a step is the residual risk,
    # the same class as 3b's.
    timeout -k 10 700 systemctl stop "$SERVICE" >/dev/null 2>&1
    st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
    case "$st" in
      inactive | failed) : ;;
      *)
        # The cooldown is KEPT here: a runner that does not stop would otherwise be drained (taken out
        # of the pool for up to the job timeout) on every tick.
        log "heal: $SERVICE is '${st:-unreadable}' after the stop -> NOT touching docker"
        if [ "$st" = deactivating ] && hand_stop_to_drain heal; then return 1; fi
        heal_release_runner
        return 1 ;;
    esac
  fi
  # The gap was confirmed before a stop that can drain for up to the job timeout, so it is re-read before each
  # destructive step. Our runner is stopped by now (its MainPID reads 0, which any_job_running takes as
  # "no job of ours"), so these reads see the co-located peer only.
  if ! idle_confirmed; then
    # Nothing destructive has run, so the cooldown is given back: the next gap retries.
    log "heal: the co-located runner started a job during the stop -> NOT touching docker"
    state_set last_heal "$prev_last" heals_total "$prev_total" || true
    heals_total="$prev_total"
    heal_release_runner
    return 3
  fi
  # The order is the one that worked by hand: image prune, then the restart, then the builder prune.
  if [ -n "$y" ]; then
    log "heal: dangling BuildKit record $y (snapshot $x missing): image prune -af, restart docker, builder prune -af"
  else
    log "heal: build cache pinned over cap (${HEAL_STUCK_TICKS} cap prunes freed too little): image prune -af, restart docker, builder prune -af"
  fi
  timeout -k 30 600 docker image prune -af >/dev/null 2>&1 || log "heal: image prune did not finish cleanly"
  if ! idle_confirmed; then
    log "heal: the co-located runner started a job during the image prune -> NOT restarting docker"
    heal_release_runner
    return 1
  fi
  # A failed restart means the step believed to release the record never happened: no builder prune,
  # and NOT marked failed (that is for a record that survives the whole heal) — the cooldown retries it.
  if ! timeout -k 30 300 systemctl restart docker.service >/dev/null 2>&1; then
    log "heal: restarting docker.service FAILED -> skipping the builder prune; retried after the cooldown"
    heal_release_runner
    return 2
  fi
  if ! idle_confirmed; then
    log "heal: the co-located runner started a job during the docker restart -> NOT running the builder prune"
    heal_release_runner
    return 1
  fi
  timeout -k 30 600 docker builder prune -af >/dev/null 2>&1 || log "heal: builder prune did not finish cleanly"
  heal_release_runner
  [ -n "$y" ] || return 0
  live="$(buildkit_records)" || { log "heal: cannot list BuildKit records to verify the heal"; return 2; }
  record_in "$y" "$live"
  case $? in
    1) return 0 ;;
    0)
      state_set "failed_$y" 1 || true # one key per record: a second failure must not un-fail the first
      log "heal: record $y is STILL listed after the heal -> it will not be retried automatically"
      return 1 ;;
    *) log "heal: cannot match BuildKit records to verify the heal"; return 2 ;;
  esac
}

# ---- drain under pressure (2026-12-21) ---------------------------------------------------------------
# The busy gate below waits for a gap between jobs, and with capacity 1 on a saturated queue that gap does
# not exist: act_runner 0.6.1 fetches the next task the moment its slot frees (fetch_interval spaces only
# EMPTY fetches). Measured 2026-12-21 over 6h: pressure_defer up for ~2.2h on ci-runner-3 and ~2.4h on
# ci-runner-9, mid-job prunes on ci-runner-3/6, and "gap" sweeps on ci-runner-3 that freed 0 points each
# because 3b/3c then read a new job and skipped. So the gap is MADE instead of waited for:
#   1. request_drain: at/over HOLD_PCT with no gap, persist drain_pending, then `systemctl stop --no-block`.
#      act_runner stops fetching at once and, under KillMode=mixed with shutdown_timeout above the job
#      timeout (role defaults), lets its running job FINISH. Nothing is killed and nothing is pruned now.
#   2. The next tick finds the unit stopped and runs a HELD sweep: 3b and 3c unconditionally (the windowed
#      prunes free next to nothing on a saturated runner), then release_drain starts the runner — unless
#      the disk is still at/over CRITICAL_PCT, where a job would only hit ENOSPC: it stays stopped and the
#      next tick sweeps again (CIRunnerDrainStuck pages on drain_age_seconds).
# Its own state key, NOT runner_held: recover_runner starts any held runner it finds stopped, and the
# heal's 30-minute alert is about something else. The heal and the target sweep see a drained runner as
# "stopped by someone else" and leave it stopped. The runner unit's ExecStopPost (--drain-done) queues
# this unit as the last job ends. Ticks keep running while a runner drains (this unit is deliberately NOT
# ordered After= the runner: systemd would hold every tick behind a stop of up to the job timeout), and
# while a drain is pending nothing is pruned beside the draining job, not even at CRITICAL_PCT: the held
# sweep follows that job, and a prune's containerd GC could kill it. The release is persisted
# (drain_restart) until the runner is seen active, so a start that fails is retried by the next tick.
destructive_skipped_busy=0
request_drain() { # <disk%> <why>
  local last
  is_num "$HOLD_PCT" && [ "$HOLD_PCT" -gt 0 ] || return 0
  is_num "$1" && [ "$1" -ge "$HOLD_PCT" ] || return 0
  [ "$(state_get drain_pending)" = 1 ] && return 0
  if [ "$(state_get runner_held)" = 1 ]; then
    log "drain: an earlier heal's runner recovery is still pending -> not draining this tick"; return 0
  fi
  is_num "$HOLD_COOLDOWN_SEC" || HOLD_COOLDOWN_SEC=3600
  last="$(state_get drain_last)"; is_num "$last" || last=0
  if [ $(( $(date +%s) - last )) -lt "$HOLD_COOLDOWN_SEC" ]; then
    log "drain: disk ${1}% but the last drain ended under ${HOLD_COOLDOWN_SEC}s ago -> not this tick"; return 0
  fi
  if [ "$(systemctl is-active "$SERVICE" 2>/dev/null)" != active ]; then
    log "drain: $SERVICE is not active -> nothing to drain"; return 0
  fi
  # Persisted BEFORE the stop: a runner this script stopped is always one it will sweep and start again.
  if ! state_set drain_pending 1 drain_since "$(date +%s)"; then
    log "drain: cannot persist drain_pending to $HEAL_STATE -> not stopping $SERVICE"; return 0
  fi
  if systemctl stop --no-block "$SERVICE" >/dev/null 2>&1; then
    log "drain: disk ${1}% >= ${HOLD_PCT}% (${2}) -> $SERVICE takes no new job; its running job finishes, then it is swept held"
  else
    log "drain: FAILED to queue a stop of $SERVICE -> drain dropped"
    state_set drain_pending 0 || true
  fi
}
# Queue the start of a released runner and watch it for DRAIN_START_WAIT_SEC. The drain is cleared only once
# the unit is seen active; otherwise drain_restart stays set and the next tick starts it again.
drain_start_runner() {
  local i=0 st=""
  is_num "$DRAIN_START_WAIT_SEC" || DRAIN_START_WAIT_SEC=60
  systemctl start --no-block "$SERVICE" >/dev/null 2>&1 || log "drain: FAILED to queue a start of $SERVICE (the next tick retries)"
  while [ "$i" -lt "$DRAIN_START_WAIT_SEC" ]; do
    st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
    case "$st" in active | failed) break ;; esac
    sleep 1; i=$(( i + 1 ))
  done
  if [ "$st" = active ]; then
    state_set drain_pending 0 drain_restart 0 || log "drain: $SERVICE is back but $HEAL_STATE could not be updated"
  else
    log "drain: $SERVICE is '${st:-unreadable}' after its start -> the drain stays recorded and the next tick starts it again"
  fi
}
release_drain() { # <disk% after the held sweep> <points freed> <held prunes ran: 0|1>
  local hs; hs="$(state_get held_sweeps_total)"; is_num "$hs" || hs=0
  if [ "$1" -ge "$CRITICAL_PCT" ]; then
    log "drain: the held sweep left disk at ${1}% >= ${CRITICAL_PCT}% -> $SERVICE STAYS STOPPED (a job would hit ENOSPC); the next tick sweeps again"
    [ "$3" = 1 ] && { state_set held_sweeps_total "$(( hs + 1 ))" held_sweep_freed "$2" || true; }
    return 0
  fi
  # A disk already under HOLD_PCT when the runner stopped got no unwindowed prune ($3 = 0): released, not
  # counted as a held sweep, but the cooldown still applies (the runner was out of the pool). Only if it
  # is still under HOLD_PCT now: the peer may have written meanwhile, and the next tick then forces them.
  if [ "$3" != 1 ] && is_num "$HOLD_PCT" && [ "$1" -ge "$HOLD_PCT" ]; then
    log "drain: disk ${1}% >= ${HOLD_PCT}% but the held prunes did not run -> $SERVICE stays stopped; the next tick sweeps it held"
    return 0
  fi
  if [ "$3" = 1 ]; then
    state_set drain_restart 1 drain_last "$(date +%s)" held_sweeps_total "$(( hs + 1 ))" held_sweep_freed "$2" \
      || log "drain: cannot persist the release to $HEAL_STATE"
    log "drain: held sweep freed ${2} point(s), disk now ${1}% -> starting $SERVICE"
  else
    state_set drain_restart 1 drain_last "$(date +%s)" || log "drain: cannot persist the release to $HEAL_STATE"
    log "drain: disk ${1}% < ${HOLD_PCT}% once $SERVICE stopped -> no unwindowed prune; starting it"
  fi
  drain_start_runner
}

if [ "${1:-}" = --drain-done ]; then
  # The runner unit's ExecStopPost: sweep a drained runner as soon as its last job ends. A no-op unless
  # this script drained it.
  if [ "$(state_get drain_pending)" = 1 ]; then
    systemctl start --no-block "$CLEANUP_UNIT" >/dev/null 2>&1 || log "drain: FAILED to queue $CLEANUP_UNIT after $SERVICE stopped"
  fi
  exit 0
fi
if [ "${1:-}" = --recover-runner ]; then
  recover_runner
  exit 0
fi

# Recovery may clear either marker on this tick. Section 7 must leave a just-released runner alone.
runner_hold_pending() { [ "$(state_get runner_held)" = 1 ] || [ "$(state_get drain_pending)" = 1 ]; }
recovering=0
runner_hold_pending && recovering=1
recover_runner
command -v docker >/dev/null 2>&1 || exit 0
# Read-only, and before every early exit below, so the series is fresh on busy ticks too.
write_buildx_leak_metric
if [ "$HEAL_DANGLING" != 1 ]; then
  # A disabled heal must not leave its last value on node_exporter (a stale 1 would keep alerting).
  rm -f "$HEAL_BEACON_FILE" 2>/dev/null || true
else
  heals_total="$(state_get heals_total)"; is_num "$heals_total" || heals_total=0
  last_heal="$(state_get last_heal)"; is_num "$last_heal" || last_heal=0
  healed=0
  found="$(find_dangling)"
  case $? in
    1) dflag=0 ;;
    0)
      dflag=1
      # A record an earlier heal left in place is never retried, but it must not shadow another live
      # record behind it (pairs sort by id, not recency): pick the first live one that is not it.
      # failed_<Y>=1 marks one record; failed_record=<Y> is the single-slot key of the first release.
      legacy_failed="$(state_get failed_record)"; failed_live=0; y=""; x=""
      while read -r cy cx; do
        if [ "$(state_get "failed_$cy")" = 1 ] || [ "$cy" = "$legacy_failed" ]; then failed_live=1; continue; fi
        [ -n "$y" ] || { y="$cy"; x="$cx"; }
      done <<< "$found"
      if [ -z "$y" ]; then
        log "dangling BuildKit record(s) that an earlier heal left in place are still listed -> alerting, not retrying"
      elif [ $(( $(date +%s) - last_heal )) -lt "$HEAL_COOLDOWN_SEC" ]; then
        log "dangling BuildKit record $y (snapshot $x): heal cooldown since @${last_heal} -> not healing again yet"
      elif ! wait_for_gap; then
        log "dangling BuildKit record $y (snapshot $x): no job gap in ${IDLE_WAIT_SEC}s -> next tick retries"
      else
        pct_h="$(disk_pct)"
        heal_dangling_record "$y" "$x"
        case $? in
          # The failed record, if it was live, keeps the alert up; the next tick re-reads it.
          0) dflag="$failed_live"; healed=1; log "heal: record $y gone, disk ${pct_h}% -> $(disk_pct)%" ;;
          1 | 2) healed=1 ;;
          *) : ;; # did not start; the sweep below runs as usual
        esac
      fi ;;
    *)
      dflag="$(state_get dangling)"; is_num "$dflag" || dflag=0
      log "heal: the docker journal or BuildKit's record list could not be read -> state unknown, keeping dangling_record=${dflag}" ;;
  esac
  # PINNED-CACHE HEAL ("no progress"). 2026-10-26: ci-runner-3/-4/-10 sat over PRESSURE_PCT for days
  # with every BuildKit record reading "in use" (ci-runner-3: 1336 of 1336, 63.6 GB against the 20 GB
  # cap), so every cap prune in 3b freed 0 B, and none had the journal signature above: the heal that
  # repairs exactly this never ran. The hand repair cleared it the same way (image prune -af, restart
  # dockerd, builder prune -af). Section 3b counts the cap prunes that left the cache over the cap
  # (cap_stuck); HEAL_STUCK_TICKS in a row run the heal here, under the same cooldown, confirmed gap and
  # runner-stop sequence as a dangling record. A record heal this tick comes first.
  # stuck_failed tracks the CURRENT cache, not history (review of #1426, round 3): the other clears run
  # only under pressure or at the threshold, so a hand repair that empties the cache and drops the disk
  # below PRESSURE_PCT would leave the mark (and the beacon) up and decline the heal for a brand-new
  # pinning later. Read only in that state: one `docker system df` per tick while a heal has failed.
  if [ "$(state_get stuck_failed)" = 1 ]; then
    bc_c="$(build_cache_bytes)"
    if is_num "$bc_c" && is_num "${CACHE_MAX_BYTES:-0}" && [ "$bc_c" -le "${CACHE_MAX_BYTES:-0}" ]; then
      state_set cap_stuck 0 stuck_failed 0 || true
      log "build cache ${bc_c}B is under the cap -> the failed pinned-cache heal mark is cleared"
    fi
  fi
  if [ "$healed" -eq 0 ] && is_num "$HEAL_STUCK_TICKS" && [ "$HEAL_STUCK_TICKS" -gt 0 ]; then
    stuck="$(state_get cap_stuck)"; is_num "$stuck" || stuck=0
    if [ "$stuck" -ge "$HEAL_STUCK_TICKS" ]; then
      # RE-VALIDATED NOW, not taken from the count alone (review of #1426): the count is history, and
      # its resets live behind 3b's pressure gate, so pressure cleared by other means (a hand repair,
      # image rotation) or a cap raised or disabled since would otherwise still buy a docker restart.
      # Heal only while the disk is at/over PRESSURE_PCT AND the cache is over an enabled cap right
      # now. An unreadable size heals nothing and keeps the count; a cache now under the cap resets it.
      pct_s="$(disk_pct)"; is_num "$pct_s" || pct_s=0
      bc_s=""
      if ! is_num "${CACHE_MAX_BYTES:-0}" || [ "${CACHE_MAX_BYTES:-0}" -le 0 ]; then
        log "build cache pinned count ${stuck}, but the cache cap is disabled -> no pinned-cache heal"
      elif [ "$pct_s" -lt "$PRESSURE_PCT" ]; then
        log "build cache pinned count ${stuck}, but disk ${pct_s}% < ${PRESSURE_PCT}% -> no pinned-cache heal"
      elif bc_s="$(build_cache_bytes)"; ! is_num "$bc_s"; then
        log "build cache pinned count ${stuck}, but its size is unreadable -> not healing this tick"
      elif [ "$bc_s" -le "$CACHE_MAX_BYTES" ]; then
        state_set cap_stuck 0 stuck_failed 0 || true
        log "build cache ${bc_s}B is under the cap now -> pinned count reset, no heal"
      elif [ "$(state_get stuck_failed)" = 1 ]; then
        # The terminal state, as failed_<Y> is for a record: a full heal already left the cache over the
        # cap, and the same steps would fail the same way at the cost of a docker restart every cooldown.
        # It stays on the beacon (pinned_cache_failed) and the disk alert until the cache is seen under
        # the cap, which clears it.
        log "build cache ${bc_s}B pinned over cap, but a full heal already left it there -> alerting, not retrying until it is seen under the cap"
      elif [ $(( $(date +%s) - last_heal )) -lt "$HEAL_COOLDOWN_SEC" ]; then
        log "build cache pinned over cap (${stuck} cap prunes): heal cooldown since @${last_heal} -> not healing again yet"
      elif ! wait_for_gap; then
        log "build cache pinned over cap (${stuck} cap prunes): no job gap in ${IDLE_WAIT_SEC}s -> next tick retries"
      else
        pct_h="$(disk_pct)"
        heal_dangling_record "" ""
        case $? in
          # Judged by the cache size, the way a record heal is judged by the record: still over the cap
          # after the full heal -> the terminal stuck_failed state (no retry until it is seen under the
          # cap). Under the cap, or unreadable, -> counted from zero again.
          0)
            healed=1; bc_h="$(build_cache_bytes)"
            if is_num "$bc_h" && [ "$bc_h" -gt "$CACHE_MAX_BYTES" ]; then
              state_set cap_stuck 0 stuck_failed 1 || true
              log "heal: build cache STILL ${bc_h}B after a full pinned-cache heal (disk ${pct_h}% -> $(disk_pct)%) -> it will not be retried until the cache is seen under the cap"
            else
              state_set cap_stuck 0 stuck_failed 0 || true
              log "heal: pinned-cache heal done, build cache ${bc_h:-unreadable}B, disk ${pct_h}% -> $(disk_pct)%"
            fi ;;
          1 | 2) healed=1 ;;
          *) : ;; # did not start; the sweep below runs as usual
        esac
      fi
    fi
  fi
  state_set dangling "$dflag" || true
  write_heal_beacon "$dflag"
  if [ "$healed" -eq 1 ]; then
    # The heal ran both unwindowed prunes (or stopped half-way); the rest of the sweep waits for the
    # next tick. Same field set as the busy gate's early exits.
    write_beacon "busy_skip 0" "pressure_defer 0" "midjob_prune 0" "last_run_seconds $(date +%s)" \
      "disk_used_percent $(disk_pct)"
    exit 0
  fi
fi

# ---- shared-cache purge queue ------------------------------------------------------------------
# Corrupt npm/uv cache entries are purged only inside act_runner's start: the reclaim applies the queue
# only as the unit's ExecStartPre, and systemd starts the daemon only after it exits. An idle check is
# not a barrier - a job can start between the check and a purge, and a uv install hardlinks from the
# archive being removed - so this never purges itself. In a CONFIRMED idle gap it queues a restart of
# act_runner instead (--no-block), whose ExecStartPre purges. If a job slips in first, the stop drains it
# (shutdown_timeout) before the purge runs. At most one such restart per CACHE_PURGE_RESTART_MIN_SEC
# (6h), so a purge that keeps failing cannot restart the runner every 15 minutes; until it succeeds,
# gitea_runner_cache_corrupt_pending stays up and alerts.
# Only a queue the applier will accept: a regular file owned like its (runner-owned) state dir. A
# root-owned one, say from a manual `sudo ... verify`, is refused at every restart, so restarting for
# it would loop silently every 6h.
if [ -s "$CACHE_PURGE_QUEUE" ] && { [ -L "$CACHE_PURGE_QUEUE" ] || [ ! -f "$CACHE_PURGE_QUEUE" ] \
     || [ "$(stat -c %u "$CACHE_PURGE_QUEUE" 2>/dev/null)" != "$(stat -c %u "$(dirname "$CACHE_PURGE_QUEUE")" 2>/dev/null)" ]; }; then
  log "cache purge queue $CACHE_PURGE_QUEUE is not a regular file owned by its state dir's owner: ignored (fix its owner)"
elif [ -s "$CACHE_PURGE_QUEUE" ]; then
  last="$(stat -c %Y "$CACHE_PURGE_STAMP" 2>/dev/null || echo 0)"
  if is_num "$last" && [ $(( $(date +%s) - last )) -lt "$CACHE_PURGE_RESTART_MIN_SEC" ]; then
    log "cache purge pending: a restart for it was queued $(( ($(date +%s) - last) / 60 ))m ago; not again yet"
  elif runner_state="$(systemctl is-active "$SERVICE" 2>/dev/null)"; [ "$runner_state" != active ]; then
    # A stopped runner reads as idle (MainPID 0), and `restart` STARTS a stopped unit: an operator's stop
    # (a quarantined runner, cloud-ci-7 2026-10-12) must never be undone for a purge. The queue waits for
    # whoever starts it.
    # inactive = stopped (an operator?); failed = crashed. Either way not started here; the state is logged
    # so a crashed runner silently holding a purge queue is told apart from a deliberate stop.
    log "cache purge pending: $SERVICE is ${runner_state:-unknown}, not active; not starting it for a purge (the queue is kept)"
  elif idle_confirmed; then
    mkdir -p "$(dirname "$CACHE_PURGE_STAMP")" 2>/dev/null; touch "$CACHE_PURGE_STAMP" 2>/dev/null || true
    log "cache purge: queueing a restart of $SERVICE in an idle gap; its ExecStartPre applies the queue with the daemon down"
    systemctl restart --no-block "$SERVICE" >/dev/null 2>&1 || log "cache purge: FAILED to queue a restart of $SERVICE"
  else
    log "cache purge deferred: a job is running (the queue is kept)"
  fi
fi

held_sweep=0
if [ "$(state_get drain_pending)" = 1 ]; then
  drain_st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
  if [ "$drain_st" = deactivating ]; then
    is_num "$DRAIN_SETTLE_SEC" || DRAIN_SETTLE_SEC=30
    drain_end=$(( $(date +%s) + DRAIN_SETTLE_SEC ))
    while [ "$drain_st" = deactivating ] && [ "$(date +%s)" -lt "$drain_end" ]; do
      sleep 1; drain_st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
    done
  fi
  if [ "$(state_get drain_restart)" = 1 ]; then
    # Swept and released already: only the start is outstanding.
    case "$drain_st" in
      active) state_set drain_pending 0 drain_restart 0 || true ;;
      inactive | failed)
        # The disk may have refilled since the sweep (the co-located runner): read it before every retry.
        pct_r="$(disk_pct)"
        if is_num "$pct_r" && [ "$pct_r" -lt "$CRITICAL_PCT" ]; then
          log "drain: $SERVICE is $drain_st after its release, disk ${pct_r}% -> starting it again"; drain_start_runner
        else
          log "drain: $SERVICE is $drain_st after its release, disk '${pct_r}' -> not started; swept held again"
          state_set drain_restart 0 || true; held_sweep=1
        fi ;;
      *) : ;;
    esac
  else
    case "$drain_st" in
      inactive | failed) held_sweep=1; log "drain: $SERVICE is $drain_st -> held sweep, then release" ;;
      active | activating | reloading)
        # Started by someone else (an operator, a converge). The cooldown applies, or a runner something
        # keeps starting would be stopped again on every busy tick.
        log "drain: $SERVICE is $drain_st again (started by someone else) -> drain dropped"
        state_set drain_pending 0 drain_last "$(date +%s)" || true ;;
      *)
        # Only a confirmed stop allows a prune during a drain: a false idle read, or a gap seen while the
        # unit still drains its job, must not prune beside that job.
        log "drain: $SERVICE is '${drain_st:-unreadable}' -> still draining its job; nothing is pruned beside it"
        write_beacon "busy_skip 1" "pressure_defer 0" "midjob_prune 0" "last_run_seconds $(date +%s)" \
          "disk_used_percent $(disk_pct)"
        exit 0 ;;
    esac
  fi
fi

before="$(disk_pct)"; before_ok=1; is_num "$before" || { before=0; before_ok=0; }
busy=0; any_job_running && busy=1 || true # `|| true`: keep the compound exit 0 (robust if `set -e` is ever added)

# ---- busy gate: two failure modes to avoid AT ONCE --------------------------------------------
# (a) ENOSPC starvation. A runner kept busy by back-to-back jobs never gets swept and climbs to 100%,
#     after which EVERY job dies at actions/checkout (ci-runner-2; the platform ENOSPC incident). That
#     is why the original unconditional busy-exit was replaced by an override that pruned anyway once
#     disk >= PRESSURE_PCT.
# (b) Mid-job prune damage — what that override then caused. ANY docker prune triggers a containerd
#     content-store GC pass, and that pass reaps the leases protecting an IN-FLIGHT `docker pull`. The
#     job dies with `lease does not exist: not found`, a manifest 404, or a daemon API timeout,
#     depending on where it was when the GC landed (which is why the symptom appeared to move between
#     subsystems). Crucially this happens even when the prune frees NOTHING, so the `--filter until=`
#     retention window does NOT prevent it: the window governs what is SELECTED for deletion, not the
#     GC pass itself. Measured 2026-08-08: 472 mid-job prunes in 7d across the fleet, and a job with a
#     prune inside its window failed ~3x more often than one without (5-15min jobs: 52.6% vs 19.0%) —
#     roughly 10 avoidable red CI jobs a day.
# Resolution: disk pressure no longer buys the right to prune THROUGH a job. It buys the right to WAIT
# for the gap between jobs (capacity=1, so gaps are frequent — ~74 idle sweeps/day observed per runner)
# and sweep there, race-free. Only a genuinely CRITICAL disk with no gap available still prunes through
# a live job: one red job beats ENOSPC reding every job. The disk should rarely get there at all now
# that the build cache is capped at the daemon (builder.gc maxUsedSpace, github_runner/daemon.json.j2)
# instead of being chased by this timer.
if [ "$busy" -eq 1 ] && [ "$before" -lt "$PRESSURE_PCT" ]; then
  log "skip routine sweep: co-located runner busy and disk ${before}% < ${PRESSURE_PCT}% pressure"
  # pressure_defer 0: this is the HEALTHY early exit — busy, but the disk does not need the space.
  # busy_skip alone cannot distinguish it from the starvation exit below, and 88% of busy_skip writes
  # are THIS one (952 of 1087 over 7d/5 runners), which is why alerting on busy_skip paged four
  # healthy runners. See the pressure_defer note at the deferral branch.
  write_beacon "busy_skip 1" "pressure_defer 0" "midjob_prune 0" "last_run_seconds $(date +%s)" \
    "disk_used_percent ${before}"
  exit 0
fi

midjob=0
if [ "$busy" -eq 1 ]; then
  # Under pressure AND busy: wait for the between-jobs gap instead of racing the daemon. The unit's
  # TimeoutStartSec must exceed IDLE_WAIT_SEC + the prune itself; the timer is OnUnitInactiveSec (from
  # FINISH), so waiting here just spaces the next tick — it can never overlap this run.
  # wait_for_gap holds the per-run budget on the wall clock. The loop it replaced counted
  # IDLE_CONFIRM_POLLS-1 confirm sleeps on EVERY busy iteration, although a busy read returns at once
  # and sleeps nothing, so the default 600s budget ran out after about 200s of real waiting (codex,
  # reviewing #1142). This wait is now the full 600s it was sized as — unless the heal in section 0
  # already spent the budget this run, in which case it reads nothing and defers (or, at critical,
  # prunes through), exactly as a busy gate with no gap in its budget always has.
  gap_t0=$(date +%s)
  if wait_for_gap; then busy=0; fi
  waited=$(( $(date +%s) - gap_t0 ))

  if [ "$busy" -eq 0 ]; then
    log "pressure sweep waited ${waited}s for the job gap -> sweeping race-free (disk ${before}%)"
  else
    pct_now="$(disk_pct)"; is_num "$pct_now" || pct_now="$before"
    request_drain "$pct_now" "no job gap in ${waited}s"
    if [ "$(state_get drain_pending)" = 1 ]; then
      # The drain is the remedy: its held sweep follows this job. Nothing is pruned beside the job, not even at
      # CRITICAL_PCT (a prune's containerd GC could kill it). Not starvation either: the reclaim is scheduled,
      # and CIRunnerDrainStuck covers a drain that never completes.
      log "defer: disk ${pct_now}% and a drain is pending -> no prune beside the draining job"
      write_beacon "busy_skip 1" "pressure_defer 0" "midjob_prune 0" "last_run_seconds $(date +%s)" \
        "disk_used_percent ${pct_now}"
      exit 0
    fi
    if [ "$pct_now" -ge "$CRITICAL_PCT" ]; then
      midjob=1
      log "CRITICAL disk ${pct_now}% and no job gap in ${waited}s -> pruning THROUGH a live job (ENOSPC would red every job)"
    else
      # THIS `exit 0` SKIPS THE WHOLE SWEEP, including the docker-free stale-workspace prune (section
      # 5) and the age-gated container reap (section 2), both of which are safe under load. That is a
      # deliberate keep, not an oversight — a codex cross-review raised it, and it was measured before
      # being closed (7d journal + `du`, all five runners, 2026-08-12):
      #   * this branch fires ~19x/day fleet-wide (42/15/16/51/11 over 7d on ci-runner-1..5), so it is
      #     real, not theoretical;
      #   * but STALE WORKSPACES ARE ZERO on every runner (work/ 2.6-4.0 GB across 27-33 dirs, none
      #     untouched for 48h) and `reaped` has been 0 on every sweep, so the reclaim this branch
      #     withholds would free exactly 0 bytes. The ~74 idle sweeps/day already keep both current —
      #     the workspace count is stable at ~30/VM, down from the 350-400 that caused the 2026-07-28
      #     fleet outage.
      # Everything else it withholds is a docker prune, which is precisely what must not run here: any
      # prune triggers the containerd GC pass that reaps an in-flight pull's lease (52.6% vs 19.0% job
      # failure, measured above). So widening this path buys nothing measurable and spends it in the
      # one place where a wrong answer reds live CI jobs. Revisit only if stale workspaces reappear.
      # pressure_defer: THE starvation signal, and the only beacon field that means it. It exists
      # because the alert cannot be reconstructed from the other fields after the fact: busy_skip is 1
      # on the healthy exit too, and inferring the difference from a disk THRESHOLD in PromQL failed
      # twice. Instantaneously, the `for` clock reset on every dip (these disks swing up to 23 points
      # an hour once the caches fire), so the rule could not sustain. Averaged over 3h, a trailing mean
      # under `for: 3h` stacks two windows and lags 5.5-6h behind a real jump, and never fires at all
      # for a slow climb. Both are statistics standing in for a branch the script already knows it
      # took — so it records the branch instead, and the rule needs no threshold at all.
      # NB the alert on this metric is silent until this script is DEPLOYED (the series does not exist
      # before then); CIRunnerCleanupBeaconFieldMissing covers a runner still writing the OLD field set.
      #
      # PRESSURE IS RE-TESTED HERE, not assumed from the gate. `before` was at/over PRESSURE_PCT to
      # reach this block, but `pct_now` is read up to IDLE_WAIT_SEC (600s) later and the reclaim timer
      # and finishing jobs both free space in that window — on these disks a few points in ten minutes
      # is ordinary. Without this test every "pressure cleared while we waited" exit would be recorded
      # as starvation and page. (The old single log line asserted "disk X% >= PRESSURE_PCT%" on this
      # path unconditionally, which was simply false whenever the pressure had cleared.)
      if [ "$pct_now" -ge "$PRESSURE_PCT" ]; then
        log "defer: disk ${pct_now}% >= ${PRESSURE_PCT}% but < ${CRITICAL_PCT}% and busy for the whole ${waited}s gap wait -> skip; next tick retries"
        write_beacon "busy_skip 1" "pressure_defer 1" "midjob_prune 0" "last_run_seconds $(date +%s)" \
          "disk_used_percent ${pct_now}"
      else
        log "defer: pressure cleared while waiting (disk ${before}% -> ${pct_now}% < ${PRESSURE_PCT}%) and still busy -> skip; NOT starved"
        write_beacon "busy_skip 1" "pressure_defer 0" "midjob_prune 0" "last_run_seconds $(date +%s)" \
          "disk_used_percent ${pct_now}"
      fi
      exit 0
    fi
  fi
fi

# A held sweep forces the unwindowed prunes only while the disk still needs them: the drain was asked for
# at/over HOLD_PCT, possibly hours ago, and the finished job or the windowed prunes may have freed enough.
held_force=0
if [ "$held_sweep" -eq 1 ] && is_num "$HOLD_PCT" && [ "$before" -ge "$HOLD_PCT" ]; then held_force=1; fi

# 1. stopped containers — always safe (never touches running).
timeout 120 docker container prune -f >/dev/null 2>&1 || true

# 2. reap LEAKED running containers: older than REAP_AGE (a live job's are younger than its timeout) AND
#    not the persistent buildx/buildkit builder. This is the ONLY op that removes a running container,
#    and by the age gate it can never hit a live Gitea/GitHub job or the shared build infra.
now="$(date +%s)"; reaped=0
for cid in $(docker ps -q 2>/dev/null || true); do
  meta="$(docker inspect -f '{{.Config.Image}} {{.Name}}' "$cid" 2>/dev/null || true)"
  [ -z "$meta" ] && continue
  printf '%s' "$meta" | grep -qiE "$INFRA_EXCLUDE_RE" && continue
  started="$(docker inspect -f '{{.State.StartedAt}}' "$cid" 2>/dev/null || true)"
  st="$(date -d "$started" +%s 2>/dev/null || true)"
  is_num "$st" || continue
  if [ $(( now - st )) -gt "$REAP_AGE_SEC" ]; then
    log "reap stale running container $cid ($meta), age $(( (now-st)/3600 ))h"
    docker rm -f "$cid" >/dev/null 2>&1 && reaped=$(( reaped + 1 ))
  fi
done
timeout 120 docker container prune -f >/dev/null 2>&1 || true

# ORDER NOTE: the two SIZE caps below run BEFORE section 3's window prunes, and that ordering is
# load-bearing rather than cosmetic. They are the only steps that can reclaim a continuously-churned
# cache or image store, they are the only ones gated on a CONFIRMED idle window, and they were
# previously last — so on a busy runner the window prunes burned the idle window first and both caps
# then logged "over cap but a job is running" every single sweep. Measured 2026-08-09 on
# ci-runner-2: cache 28 GB and images 36.6 GB, both over cap, both skipped, disk parked at 88-92%.
# Running them first spends the freshly-confirmed idle window on the work that actually reclaims.
# 3b. SIZE cap for the build cache — the only thing that actually bounds it. The `until=` windows above
#     cannot: the cache is actively REUSED, so its last-used stamps keep refreshing. Measured 2026-08-08
#     on ci-runner-3 with a 26 GB cache: `builder prune --filter until=1h` reclaimed 1.7 GB, and the CLI
#     size-target flags (`--reserved-space` / `--max-used-space`) reclaimed 0 B. Bounding it at the daemon
#     does not work either on Docker 29.x (builder.gc top-level knobs are silently inert; a multi-value
#     policy filter kills dockerd at startup — see github_runner/defaults/main.yml).
#     So: an ALL-unused prune, which is the lever that does move it (same host, same day: 18.12 GB
#     reclaimed, disk 74% -> 62%, cache -> 0 B). It is destructive to warm cache — the next build has
#     nothing to reuse — so it is deliberately rare: only when the cache is over CACHE_MAX_BYTES, and
#     never from the mid-job critical path (a full prune through a live job is the GC race we removed).
#     CONCURRENCY, stated honestly: `midjob` records the DECISION taken at the busy gate, not the
#     daemon's state right now — the window prunes above can take minutes, and a job may well have
#     started meanwhile. So the busy signal is RE-READ immediately before the destructive prune. That
#     narrows the exposure to the moments between that read and exec; it does NOT close it, because
#     act_runner offers no admission lock and the pgrep signal reads false between a job's steps.
#     Closing it properly needs a lock held for a whole job's lifetime by BOTH co-located runners
#     (gitea + the GitHub agent share this daemon) — deliberately not attempted here.
#     Gating on disk too means that residual risk is only taken when the disk actually needs the
#     space, rather than on every cache overshoot on a healthy runner.
pct_cap="$(disk_pct)"; is_num "$pct_cap" || pct_cap=0
# A HELD sweep (the drain above) runs it whatever the cap and the disk say: the runner is stopped, so
# this is the race-free moment the cap exists for, and on a saturated runner it is the lever that frees.
if [ "$midjob" -eq 0 ] && { [ "$held_force" -eq 1 ] || { [ "${CACHE_MAX_BYTES:-0}" -gt 0 ] && [ "$pct_cap" -ge "$PRESSURE_PCT" ]; }; }; then
  bc_now="$(timeout 60 docker system df --format '{{.Type}}|{{.Size}}' 2>/dev/null \
    | awk -F'|' '$1=="Build Cache"{sub(/B$/,"",$2);print $2}' | numfmt --from=si 2>/dev/null)"
  if is_num "$bc_now" && [ "$bc_now" -le "$CACHE_MAX_BYTES" ]; then
    # Under the cap: whatever pinned it before is gone, so a later overshoot counts from zero, and a
    # failed pinned-cache heal (stuck_failed) is cleared.
    if [ "$(state_get cap_stuck)" != 0 ] || [ "$(state_get stuck_failed)" = 1 ]; then
      state_set cap_stuck 0 stuck_failed 0 || true
    fi
  fi
  if [ "$held_force" -eq 1 ] || { is_num "$bc_now" && [ "$bc_now" -gt "$CACHE_MAX_BYTES" ]; }; then
    if ! idle_confirmed; then
      destructive_skipped_busy=1
      if [ "$held_force" -eq 1 ]; then
        log "held sweep: a job is running on the co-located runner -> skipping the full builder prune"
      else
        log "build cache ${bc_now}B over cap but a job is running -> skipping full prune"
      fi
    else
      if [ "$held_force" -eq 1 ]; then
        log "held sweep: build cache ${bc_now:-unreadable}B at disk ${pct_cap}%, runner stopped -> full builder prune"
      else
        log "build cache ${bc_now}B > cap ${CACHE_MAX_BYTES}B at disk ${pct_cap}%, idle -> full builder prune"
      fi
      timeout 900 docker builder prune -af >/dev/null 2>&1 || true
      # NO PROGRESS = records pinned "in use" (2026-10-26: 1336 of 1336 on ci-runner-3, 63.6 GB, and
      # 436 cap prunes in 7 days that freed 0 B). Count the prunes that leave the cache over the cap;
      # section 0 heals after HEAL_STUCK_TICKS of them in a row. An unreadable size counts nothing.
      bc_after="$(build_cache_bytes)"
      if [ "${CACHE_MAX_BYTES:-0}" -gt 0 ] && is_num "$bc_after" && [ "$bc_after" -gt "$CACHE_MAX_BYTES" ]; then
        stuck="$(state_get cap_stuck)"; is_num "$stuck" || stuck=0
        state_set cap_stuck "$(( stuck + 1 ))" || true
        if [ "$HEAL_DANGLING" = 1 ] && is_num "$HEAL_STUCK_TICKS" && [ "$HEAL_STUCK_TICKS" -gt 0 ]; then
          log "build cache still ${bc_after}B after the full prune (over cap $(( stuck + 1 )) prune(s) in a row) -> pinned records; section 0 heals at ${HEAL_STUCK_TICKS}"
        else
          log "build cache still ${bc_after}B after the full prune (over cap $(( stuck + 1 )) prune(s) in a row) -> pinned records; the pinned-cache heal is DISABLED (HEAL_DANGLING=${HEAL_DANGLING}, HEAL_STUCK_TICKS=${HEAL_STUCK_TICKS})"
        fi
      elif is_num "$bc_after"; then
        state_set cap_stuck 0 stuck_failed 0 || true
      fi
      # Collect first, then iterate: a `grep` matching nothing exits 1, which would poison a piped
      # `while` if this script ever gained `set -e`. (`set -o pipefail` is already on at the top and
      # is inert here without `set -e` — the hazard is future-proofing, not current behaviour.)
      # `|| true` keeps a missing or hung buildx from failing the sweep.
      extra_builders="$(timeout 30 docker buildx ls --format '{{.Name}}' 2>/dev/null \
        | grep -vE '^$|^default$' | sort -u || true)"
      # The default-builder prune above can take MINUTES, so the read that authorised it is stale by
      # now. Re-read before the per-builder prunes rather than letting one check cover N+1 destructive
      # calls. (These hit each builder's own buildkitd rather than the host containerd store, so the
      # blast radius differs — but it is the same class of race, and a second read costs nothing.)
      if [ -n "$extra_builders" ] && ! idle_confirmed; then
        log "job arrived during the default-builder prune -> skipping the per-builder prunes"
      else
        for xb in $extra_builders; do
          timeout 300 docker buildx prune -af --builder "$xb" >/dev/null 2>&1 || true
        done
      fi
    fi
  fi
fi

# 3c. DISK-GATED full image prune — the last-resort lever for the accumulator that overtook the cache
#     (2026-08-09, ci-runner-4: 35 GB images vs 28.6 GB cache). The retention window cannot retire
#     images: most are younger than the pressure window because CI pulls and builds faster than any age
#     rule. Same safety shape as 3b, deliberately: idle path only, NEVER from the mid-job critical path,
#     and the busy signal re-read immediately before the destructive call.
#     `image prune -af` removes every image no container is using, so the next job re-pulls — which is
#     why it fires only above FULL_PRUNE_PCT rather than routinely. Note that under HOST mode no job
#     ever holds a container, so "no container is using it" is true of EVERY image here; the idle gate,
#     not a container reference, is what keeps this from landing on a live job.
#
#     GATED ON THE FILESYSTEM, NOT ON A BYTE CAP. An absolute cap does not compose with the disk: with
#     cache and image caps both at 20 GB, "every cap satisfied" and "disk at 88%" are simultaneously
#     true, and then this sweep completes having done nothing while the disk stays full. Measured on
#     ci-runner-4 2026-08-11 — 04:22 the cap fired correctly (images 30.6 GB > 20 GB) and took the disk
#     75% -> 63%; by 10:26 images were back under the cap, so the sweep logged `done: disk 88% -> 88%`
#     with no lever left to pull. Between "caps satisfied" and CRITICAL_PCT the script had nothing at
#     all, which is precisely the band the disks then oscillated in for weeks.
#     disk_pct() is a df(1) read and cannot fail the way `docker system df` can (slow metadata walk of
#     the whole snapshot tree on the containerd store, and an unreadable result fails CLOSED with no
#     log — indistinguishable from "nothing to do"). The size read is kept for the LOG LINE only, so a
#     failure to read it can no longer suppress the prune.
if [ "$midjob" -eq 0 ] && { [ "$held_force" -eq 1 ] || [ "$pct_cap" -ge "$FULL_PRUNE_PCT" ]; }; then
  if [ "$held_force" -eq 1 ]; then fp_why="held sweep, runner stopped"; else fp_why=">= ${FULL_PRUNE_PCT}%"; fi
  img_now="$(timeout 60 docker system df --format '{{.Type}}|{{.Size}}' 2>/dev/null | awk -F'|' '$1=="Images"{sub(/B$/,"",$2);print $2}' | numfmt --from=si 2>/dev/null)"
  if is_num "$img_now"; then img_desc="images ${img_now}B"; else
    img_desc="images unreadable"
    log "docker system df unreadable -> pruning on disk% anyway (it no longer gates this)"
  fi
  if ! idle_confirmed; then
    destructive_skipped_busy=1
    log "disk ${pct_cap}% (${fp_why}, ${img_desc}) but a job is running -> skipping the full image prune"
  else
    log "disk ${pct_cap}% (${fp_why}, ${img_desc}), idle -> full image prune"
    timeout 900 docker image prune -af >/dev/null 2>&1 || true
    after_fp="$(disk_pct)"; is_num "$after_fp" || after_fp="$pct_cap"
    log "full image prune done: disk ${pct_cap}% -> ${after_fp}%"
    if [ $(( pct_cap - after_fp )) -lt 2 ]; then
      log "WARNING: full image prune freed <2% — the bytes are outside the image store: BuildKit's cache.db (bbolt never shrinks; beacon buildkit_db_bytes), containerd state docker cannot reach (moby_history leases, orphaned snapshots), or caches in the runner's home (section 6)"
    fi
  fi
fi

# 3. window-safe prunes: images / build cache / orphaned networks OLDER than the retention window. Never
#    removes anything in use or recently used, so it is safe regardless of the idle read. Tighten under
#    disk pressure. (Build cache is the big one — 10-33 GB/runner.)
pct="$(disk_pct)"; is_num "$pct" || pct=0
win="$(clamp_win "$ROUTINE_UNTIL")"
[ "$pct" -ge "$PRESSURE_PCT" ] && win="$(clamp_win "$PRESSURE_UNTIL")"
# `timeout` on each: a wedged daemon otherwise blocks the unit to TimeoutStartSec (the sweep would
# hang here rather than at the size cap, which is where the timeouts used to start).
timeout 120 docker network prune -f --filter "until=$win" >/dev/null 2>&1 || true
timeout 600 docker builder prune -f --filter "until=$win" >/dev/null 2>&1 || true
prune_extra_builders "$win"
timeout 600 docker image prune -af --filter "until=$win" >/dev/null 2>&1 || true

# 4. critical: still very high -> tightest ALLOWED window + trim the actions cache (act_runner re-fills
#    it). Path-guarded so we can never rm the wrong tree. The window is clamped to MIN_UNTIL_SEC like
#    the ordinary ones: this block runs on the MID-JOB path too, so it is the single most dangerous place
#    to go below the job timeout, not a place to make an exception.
pct="$(disk_pct)"; is_num "$pct" || pct=0
if [ "$pct" -ge "$CRITICAL_PCT" ]; then
  cwin="$(clamp_win "$CRITICAL_UNTIL")"
  log "critical disk ${pct}% -> ${cwin} window + actcache trim"
  timeout 600 docker builder prune -f --filter "until=$cwin" >/dev/null 2>&1 || true
  prune_extra_builders "$cwin"
  timeout 600 docker image prune -af --filter "until=$cwin" >/dev/null 2>&1 || true
  case "$ACTCACHE_DIR" in
    /*/*) # require an absolute path with >=2 components so we can never rm '/' or a top-level dir
      if [ -d "$ACTCACHE_DIR" ]; then
        sz="$(du -sm "$ACTCACHE_DIR" 2>/dev/null | cut -f1)"
        if is_num "$sz" && [ "$sz" -gt "$ACTCACHE_MAX_MB" ]; then
          log "actcache ${sz}MB > ${ACTCACHE_MAX_MB}MB -> clearing"
          find "$ACTCACHE_DIR" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
        fi
      fi ;;
    *) log "abort actcache trim: implausible ACTCACHE_DIR='$ACTCACHE_DIR'" ;;
  esac
fi

# 5. stale act_runner workspaces. act_runner keys work/<repo-hash>/ by REPO and never deletes it;
#    agentforge's ephemeral per-repo CI mints a fresh repo (=> a fresh workspace dir) continuously, so
#    the parent grew to ~350-400 dirs/VM by 2026-07-28 — which is exactly what made the reclaim
#    script's per-workspace /proc scan blow the daemon's start-pre budget and take the whole fleet
#    offline (see gitea-runner-reclaim.sh + tests/test-reclaim.sh). Prune any workspace whose ENTIRE
#    tree is older than the age gate. SAFE-BY-CONSTRUCTION like every op above: the gate (48h default)
#    >> the 4h30m job timeout and a job freshens its checkout at start, so a live/recent workspace always
#    trips the -newermt probe (which short-circuits on the first fresh entry). Path-guarded like the
#    actcache trim. Reached only from an idle sweep, or from the critical last-resort path above.
#    work/tool_cache is NOT a workspace: it is the runner's RUNNER_TOOL_CACHE, which setup-node,
#    setup-python, ... extract a version into once and every later job only READS. No job freshens it, so
#    the age probe always calls it stale, and the "a live job trips -newermt" argument above does not hold
#    for it. 2026-11-23 00:53Z, ci-runner-3: an idle-decided pressure sweep began 1 s after a job was picked
#    up and pruned tool_cache 2 s after that job's setup-node had put Node 22 from it on PATH; the job's
#    next `node` resolved to the host's /usr/bin/node v20 and the step failed (relay run 146057). It is
#    never pruned here: setup-* re-download a version they miss, and the cache holds a few versions.
#    Its size is then unbounded (each new Node/Python/Go version adds an entry; ~2026-11: one Node, a few
#    hundred MB). If it ever matters, trim version dirs only on a verified-idle runner, never here.
ws_pruned=0; ws_count=0
if is_num "$WS_PRUNE_AGE_H" && [ "$WS_PRUNE_AGE_H" -gt 0 ] && [ -d "$WORKDIR_PARENT" ]; then
  case "$WORKDIR_PARENT" in
    /*/*)
      cutoff=$(( $(date +%s) - WS_PRUNE_AGE_H * 3600 ))
      for ws in "$WORKDIR_PARENT"/*/; do
        ws="${ws%/}"
        [ -d "$ws" ] || continue
        [ "${ws##*/}" = tool_cache ] && continue   # the shared tool cache, not a workspace (see above)
        ws_count=$(( ws_count + 1 ))
        if [ -z "$(find "$ws" -newermt "@$cutoff" -print -quit 2>/dev/null)" ]; then
          # The gap was confirmed BEFORE the sweep; a job picked up since then can be about to reuse this
          # stale-looking workspace (it freshens it only once its checkout writes). On the gap-confirmed
          # path re-read the busy signal right before each removal and stop pruning workspaces this tick
          # if a job runs. The mid-job CRITICAL path (midjob=1) is busy by design and keeps the age gate.
          if [ "${midjob:-0}" -eq 0 ] && any_job_running; then
            log "stop workspace prune: a job started during the sweep -> keeping $ws and the rest this tick"
            break
          fi
          log "prune stale workspace $ws (no activity in ${WS_PRUNE_AGE_H}h)"
          rm -rf -- "$ws" 2>/dev/null && { ws_pruned=$(( ws_pruned + 1 )); ws_count=$(( ws_count - 1 )); }
        fi
      done ;;
    *) log "abort workspace prune: implausible WORKDIR_PARENT='$WORKDIR_PARENT'" ;;
  esac
fi

# Sections 6 and 7 take the same hold after idle_confirmed. On success the caller must release it
# with heal_release_runner. An operator's stop is never ours to undo.
hold_runner_for_sweep() { # <label> [cooldown state key]
  local who="$1" st
  st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
  case "$st" in
    active) heal_owned=1 ;;
    inactive | failed) heal_owned=0 ;;
    *) log "$who: $SERVICE is '${st:-unreadable}' -> not this tick"; return 1 ;;
  esac
  if ! state_set runner_held "$heal_owned"; then
    log "$who: cannot persist runner_held to $HEAL_STATE -> not holding the runner"
    heal_owned=0
    return 1
  fi
  trap heal_start_runner EXIT
  trap 'exit 143' TERM INT
  # Charge the attempt before stopping, even if the stop times out or the prune fails.
  if [ -n "${2:-}" ] && ! state_set "$2" "$(date +%s)"; then
    log "$who: cannot persist $2 to $HEAL_STATE -> skipping"
    heal_owned=0
    heal_release_runner
    return 1
  fi
  if [ "$heal_owned" -eq 1 ]; then
    # A job that slipped in after the idle read must finish first.
    timeout -k 10 700 systemctl stop "$SERVICE" >/dev/null 2>&1
    st="$(systemctl is-active "$SERVICE" 2>/dev/null)"
    case "$st" in
      inactive | failed) : ;;
      *)
        log "$who: $SERVICE is '${st:-unreadable}' after the stop -> nothing deleted"
        [ "$st" = deactivating ] && hand_stop_to_drain "$who" || true
        heal_release_runner
        return 1 ;;
    esac
  fi
  return 0
}

# 6. Cargo target directories that CI jobs keep in the runner's home (2026-11-08). A job that persists
#    CARGO_TARGET_DIR between runs (workbricks: ~/.cache/workbricks-ci/<event>/target and target-verify)
#    and never prunes it grows without bound: every lockfile change and feature lane adds artifact
#    variants. By 2026-11-08 that was 61-84 GB on every runner, over half of it unread for 3 days. The repo
#    should bound its own cache; this is the backstop that keeps a runner alive when one does not.
#    * ONLY Cargo target dirs: a dir with a .rustc_info.json at its root, which Cargo writes into every
#      target dir it uses and nothing else writes. Not CACHEDIR.TAG: uv and others write one too, and Cargo
#      writes it only into a dir it CREATED, so a target dir a job made with `mkdir -p` first has none
#      (workbricks' target-verify). Never a toolchain, CARGO_HOME, or a module or package cache: deleting
#      part of one of those trees corrupts it, and nothing would notice until a build failed.
#    * Cargo rebuilds a unit whose files are missing (an rlib or rmeta, a test binary, a fingerprint, or
#      every file at once: verified on 1.86), so a file no build has READ for the keep window costs at most
#      a rebuild if it is needed again. EXCEPT a build script's OUT_DIR: Cargo reads it only when the unit
#      compiles, and a missing file there does not make the build-script run stale, so the crate that
#      include!s it fails at every build until the target is cleaned (found by workbricks #199, reproduced
#      2026-11-08). An atime sweep of the whole tree also takes the build-script binary, which is never
#      more recently read than its outputs, and Cargo then reruns the script; but that ordering is all that
#      would stand between a sweep and a poisoned target. So nothing under a `build/` dir is ever touched,
#      nor under `incremental/` (rustc's own state, per session). They are a few percent of a target:
#      0.6-0.8 GB of 20 GB on ci-runner-6.
#      atime on the relatime root fs lags a read by up to 24h, so a file
#      read within the last (keep window - 24h) is never removed: 48h at the default. The window is
#      clamped to at least 24h.
#    * .rustc_info.json and CACHEDIR.TAG are always kept. The tag is written once and never read again, so
#      its atime is always old, and deleting the marker would stop the next sweep recognising the dir.
#    * Cargo hard-links artifacts (deps/libx-<hash>.rlib and the uplifted debug/libx.rlib are one inode),
#      so the estimate counts each inode once and the freed space is read from du, before and after.
#    * Disk-gated (TARGET_KEEP_H at PRESSURE_PCT, TARGET_KEEP_CRITICAL_H at CRITICAL_PCT) or, with
#      TARGET_AGE_SWEEP=1, age-gated below pressure (TARGET_KEEP_H, its own TARGET_AGE_MIN_FREE_MB floor, at
#      most once per TARGET_AGE_EVERY_H); the critical window still needs the physical CRITICAL_PCT. NEVER on
#      the mid-job path. Race-free by construction, like the heal in section 0: in a confirmed gap the runner is
#      HELD (runner_held is persisted first, so a killed run is recovered by the next tick or ExecStopPost),
#      stopped with its drain, the files deleted, and the runner started again. It is held only when at
#      least TARGET_MIN_FREE_MB would go, so a runner full of something else is not taken out of the pool
#      every tick for nothing.
# Write the age-sweep cadence stamp. Its dir may not exist yet on a fresh host (it sits beside HEAL_STATE,
# which is only created when the heal first persists state), and a silently failed touch would quietly
# turn the cadence limit off, so create the dir and say so if the write still fails.
stamp_age() {
  mkdir -p "$(dirname "$TARGET_AGE_STAMP")" 2>/dev/null
  touch "$TARGET_AGE_STAMP" 2>/dev/null || log "target sweep: cannot write the age stamp $TARGET_AGE_STAMP -> the cadence limit is off"
}
# Cargo target dirs under TARGET_ROOTS, NUL-separated: each dir holding a .rustc_info.json.
cargo_target_dirs() {
  local root info d opts
  for root in $TARGET_ROOTS; do
    case "$root" in /*/*) ;; *) log "target sweep: implausible root '$root' -> skipped"; continue ;; esac
    [ -d "$root" ] && [ ! -L "$root" ] || continue
    # "Unread for N hours" means something only where atime is kept (relatime or strictatime). Under
    # noatime every file older than the window looks unread, however often builds read it. An unreadable
    # answer is treated as noatime.
    opts="$(findmnt -no OPTIONS --target "$root" 2>/dev/null)"
    case ",$opts," in
      ,,) log "target sweep: cannot read the mount options of '$root' -> skipped"; continue ;;
      *,noatime,*) log "target sweep: '$root' is mounted noatime, so atime says nothing about use -> skipped"; continue ;;
    esac
    while IFS= read -r -d '' info; do
      d="${info%/.rustc_info.json}"
      [ -d "$d" ] && [ ! -L "$d" ] && printf '%s\0' "$d"
    done < <(find "$root" -xdev -maxdepth "$TARGET_MAXDEPTH" -type f -name .rustc_info.json -print0 2>/dev/null)
  done
}
# The files in <dir> that no build has read for <minutes>: never its two markers, and nothing under a build/
# or incremental/ dir (see above).
# -name and constant -path patterns only: a pattern built from $d breaks on a [, * or ? in the path. Run
# from INSIDE the target (paths as ./debug/...), so the patterns see only the target's own components: an
# ancestor of the target named build or incremental must not exempt the whole target. And NOT -prune:
# -delete implies -depth, under which find ignores -prune, so a pruned tree would be deleted anyway.
# '*/build/*' matches a whole path component, never "rebuild/". Sparing every marker by name also keeps
# those of nested target dirs, which is right.
# CONTRACT: paths it prints are relative to <dir> (./debug/...), so a caller may only pass actions that use
# no path afterwards. Today: -printf '%i %s' (the estimate) and -delete (the sweep). A caller that needs the
# paths must prefix <dir> itself.
target_stale_find() { # <dir> <minutes> <find action...>
  local d="$1" m="$2"; shift 2
  (cd "$d" 2>/dev/null && find . -xdev -type f -amin +"$m" ! -name CACHEDIR.TAG ! -name .rustc_info.json \
    ! -path '*/build/*' ! -path '*/incremental/*' "$@" 2>/dev/null)
}
# Bytes they hold, each inode once (read-only). printf %.0f, not print: an older mawk (1.3.3) prints a sum
# past 2^31 as %.6g (2.86331e+10), which is_num rejects, and the biggest dirs would then count for nothing.
target_stale_bytes() { target_stale_find "$1" "$2" -printf '%i %s\n' | sort -u | awk '{s+=$2} END{printf "%.0f\n", s}'; }
# Delete them, then the empty dirs older than the window; print the bytes freed (du before and after).
target_sweep_dir() {
  local b0 b1
  b0="$(du -sx --block-size=1 "$1" 2>/dev/null | cut -f1)"
  target_stale_find "$1" "$2" -delete
  # An empty OUT_DIR is a build script's output too: the same exclusions, from inside the target as well.
  (cd "$1" 2>/dev/null && find . -xdev -mindepth 1 -type d -empty -mmin +"$2" ! -name build ! -name incremental \
    ! -path '*/build/*' ! -path '*/incremental/*' -delete 2>/dev/null) || true
  b1="$(du -sx --block-size=1 "$1" 2>/dev/null | cut -f1)"
  if is_num "$b0" && is_num "$b1" && [ "$b0" -ge "$b1" ]; then printf '%s' $(( b0 - b1 )); else printf 0; fi
}
tg_dirs=0; tg_freed=0; tdirs=()
# Enumerated on every tick, under pressure or not, so target_dirs shows a new persistent cache before it
# fills a disk. Cheap: a find of TARGET_MAXDEPTH levels per root.
if is_num "$TARGET_MAXDEPTH" && [ -n "$TARGET_ROOTS" ]; then
  while IFS= read -r -d '' d; do tdirs+=("$d"); done < <(cargo_target_dirs)
  tg_dirs=${#tdirs[@]}
elif [ -n "$TARGET_ROOTS" ]; then
  log "target sweep: TARGET_MAXDEPTH='$TARGET_MAXDEPTH' is not a number -> no sweep"
fi
if [ "$midjob" -eq 0 ] && is_num "$TARGET_KEEP_H" && [ "$TARGET_KEEP_H" -gt 0 ] && [ "$tg_dirs" -gt 0 ]; then
  pct_tg="$(disk_pct)"; is_num "$pct_tg" || pct_tg=0
  # tg_age=1: below pressure, so only the age sweep may run (its own floor and cadence; the log suffix says so).
  tg_age=0; tg_tag=""; tg_floor="$TARGET_MIN_FREE_MB"; tg_go=1
  if [ "$pct_tg" -lt "$PRESSURE_PCT" ]; then
    tg_age=1; tg_tag=" (age sweep)"; tg_floor="$TARGET_AGE_MIN_FREE_MB"
    if [ "$TARGET_AGE_SWEEP" != 1 ]; then
      tg_go=0
    elif is_num "$TARGET_AGE_EVERY_H" && [ "$TARGET_AGE_EVERY_H" -gt 0 ] && [ -f "$TARGET_AGE_STAMP" ]; then
      st_m="$(stat -c %Y "$TARGET_AGE_STAMP" 2>/dev/null)"; is_num "$st_m" || st_m=0
      if [ $(( $(date +%s) - st_m )) -lt $(( TARGET_AGE_EVERY_H * 3600 )) ]; then
        log "target sweep: age sweep looked less than ${TARGET_AGE_EVERY_H}h ago -> not this tick"; tg_go=0
      fi
    fi
  fi
  if [ "$tg_go" -eq 1 ]; then
    if ! is_num "$tg_floor"; then
      log "target sweep: min-free floor '$tg_floor' is not a number -> skipped${tg_tag}"
    else
      keep_h="$TARGET_KEEP_H"
      if [ "$pct_tg" -ge "$CRITICAL_PCT" ] && is_num "$TARGET_KEEP_CRITICAL_H" && [ "$TARGET_KEEP_CRITICAL_H" -lt "$keep_h" ]; then
        keep_h="$TARGET_KEEP_CRITICAL_H"
      fi
      if [ "$keep_h" -lt 24 ]; then
        log "target sweep: keep window ${keep_h}h is below the 24h atime granularity -> 24h"; keep_h=24
      fi
      tg_min=$(( keep_h * 60 ))
      stale=0
      for d in "${tdirs[@]}"; do b="$(target_stale_bytes "$d" "$tg_min")"; is_num "$b" && stale=$(( stale + b )); done
      if [ "$stale" -lt $(( tg_floor * 1048576 )) ]; then
        log "target sweep: ${tg_dirs} Cargo target dir(s), ${stale}B unread for ${keep_h}h < ${tg_floor}MB -> runner not held${tg_tag}"
        [ "$tg_age" -eq 1 ] && stamp_age
      elif [ "$(state_get runner_held)" = 1 ]; then
        log "target sweep: an earlier runner recovery is still pending -> not this tick"
      elif ! idle_confirmed; then
        log "target sweep: ${stale}B to free but a job is running -> next tick"
      elif hold_runner_for_sweep "target sweep"; then
        log "target sweep: disk ${pct_tg}%, ${stale}B in ${tg_dirs} Cargo target dir(s) unread for ${keep_h}h, runner held -> deleting${tg_tag}"
        for d in "${tdirs[@]}"; do
          b="$(target_sweep_dir "$d" "$tg_min")"; is_num "$b" || b=0
          tg_freed=$(( tg_freed + b ))
          log "target sweep: $d freed ${b}B"
        done
        [ "$tg_age" -eq 1 ] && stamp_age
        heal_release_runner
      fi
    fi
  fi
fi

# 7. A busy host can pull its whole working set within the 6h pressure window. Once the ordinary
# sweep finishes, try a shorter image window in the gap below 3c. A peer could start another job
# while our runner is stopped, so even an idle peer rules this out.
# If a job slips in and the stop returns deactivating, the busy drain takes over (#2601).
# When the job ends, disk use at or above HOLD_PCT forces both unwindowed prunes (held_force)
# and increments held_sweeps_total. Below HOLD_PCT the windowed sweep leaves that count unchanged.
idle_image_sweep() {
  local pct_before pct_after last cooldown="$HOLD_COOLDOWN_SEC" left reason="cooling down" total idle_freed=0 rc=0
  pct_before="$(disk_pct)"
  is_canon_num "$pct_before" && [ "$pct_before" -ge "$PRESSURE_PCT" ] && [ "$pct_before" -lt "$FULL_PRUNE_PCT" ] || return 0
  case "$IDLE_UNTIL_SEC" in '' | 0) return 0 ;; esac
  if ! is_num "$IDLE_UNTIL_SEC" || ! [ "$IDLE_UNTIL_SEC" -gt 0 ]; then
    log "idle sweep: IDLE_UNTIL_SEC='${IDLE_UNTIL_SEC}' is not a positive integer -> skipped"
    return 0
  fi
  if [ -n "$PEER_SERVICES" ]; then log "idle sweep: peer services configured -> skipped"; return 0; fi
  if [ "$midjob" -eq 1 ]; then log "idle sweep: mid-job -> skipped"; return 0; fi
  # A held sweep also entered the tick with drain_pending. Report the more specific reason first.
  if [ "$held_sweep" -eq 1 ]; then log "idle sweep: held-sweep tick -> skipped"; return 0; fi
  if [ "$recovering" -eq 1 ] || runner_hold_pending; then log "idle sweep: recovery pending -> skipped"; return 0; fi

  last="$(state_get idle_sweep_last)"
  if is_canon_num "$last"; then
    is_canon_num "$cooldown" || cooldown=3600
    # Only an explicit zero extends the wait. Older state files have no progress measurement.
    if [ "$(state_get idle_sweep_freed)" = 0 ]; then
      cooldown=$(( 4 * cooldown ))
      reason="backing off after zero progress"
    fi
    left=$(( last + cooldown - $(date +%s) ))
    if [ "$left" -gt 0 ]; then
      log "idle sweep: $reason (${left}s left) -> skipped"
      return 0
    fi
  fi
  if ! idle_confirmed; then log "idle sweep: not idle -> skipped"; return 0; fi
  hold_runner_for_sweep "idle sweep" idle_sweep_last || return 0

  timeout 600 docker image prune -af --filter "until=${IDLE_UNTIL_SEC}s" >/dev/null 2>&1 || rc=$?
  pct_after="$(disk_pct)"
  log "idle sweep: image prune until=${IDLE_UNTIL_SEC}s (rc=$rc), disk ${pct_before}% -> ${pct_after:-unreadable}%"
  # Count only a measured drop during this prune. If df fails, record zero and back off.
  if is_canon_num "$pct_after" && [ "$pct_after" -lt "$pct_before" ]; then
    idle_freed=$(( pct_before - pct_after ))
  fi
  total="$(state_get idle_sweeps_total)"; is_canon_num "$total" || total=0
  state_set idle_sweeps_total "$(( total + 1 ))" idle_sweep_freed "$idle_freed" \
    || log "idle sweep: cannot persist idle_sweeps_total and idle_sweep_freed to $HEAL_STATE"
  heal_release_runner
}
idle_image_sweep

after="$(disk_pct)"; after_ok=1; is_num "$after" || { after=0; after_ok=0; }
freed=$(( before - after )); [ "$freed" -lt 0 ] && freed=0
if [ "$held_sweep" -eq 1 ]; then
  if [ "$after_ok" -eq 0 ] || [ "$before_ok" -eq 0 ]; then
    # Unreadable before the sweep, held_force could not be decided (it read 0): never released unswept.
    log "drain: the disk could not be read around the held sweep -> $SERVICE stays stopped; the next tick reads it again"
  elif [ "$held_force" -eq 1 ] && [ "$destructive_skipped_busy" -eq 1 ]; then
    log "drain: the held sweep's unwindowed prunes were skipped (the co-located runner is busy) -> $SERVICE stays stopped; the next tick retries"
  else
    release_drain "$after" "$freed" "$held_force"
  fi
elif [ "$destructive_skipped_busy" -eq 1 ]; then
  # The gap closed before the unwindowed prunes ran (a new job), and the disk is still high: the windowed
  # prunes alone will not bring it down on a saturated runner, so make the gap.
  request_drain "$after" "a gap sweep skipped its unwindowed prunes as busy"
fi
# Post-cleanup docker resource sizes for the beacon (build cache is the dominant accumulator). Docker's
# HumanSize is base-1000, so numfmt --from=si. Best-effort; fallback 0 so a parse failure never fabricates.
dfsize() { docker system df --format '{{.Type}}|{{.Size}}' 2>/dev/null | awk -F'|' -v t="$1" '$1==t{sub(/B$/,"",$2);print $2}' | numfmt --from=si 2>/dev/null; }
bc_bytes="$(dfsize 'Build Cache')"; is_num "$bc_bytes" || bc_bytes=0
img_bytes="$(dfsize 'Images')"; is_num "$img_bytes" || img_bytes=0
log "done: disk ${before}% -> ${after}%, reaped ${reaped} stale container(s), pruned ${ws_pruned} workspace(s) (${ws_count} left), build-cache ${bc_bytes}B, cargo targets freed ${tg_freed}B"
# pressure_defer 0: reaching here means the sweep RAN. That includes the mid-job critical path, which
# is recorded separately by midjob_prune — starved means "could not sweep", not "swept riskily".
write_beacon "busy_skip 0" "pressure_defer 0" "midjob_prune ${midjob}" "last_run_seconds $(date +%s)" "disk_used_percent ${after}" \
  "disk_freed_percent ${freed}" "reaped_containers ${reaped}" \
  "workspaces ${ws_count}" "workspaces_pruned ${ws_pruned}" \
  "build_cache_bytes ${bc_bytes}" "images_bytes ${img_bytes}" \
  "target_dirs ${tg_dirs}" "target_freed_bytes ${tg_freed}" # buildkit_db_bytes: added by write_beacon
exit 0
