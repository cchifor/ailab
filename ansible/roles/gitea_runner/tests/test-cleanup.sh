#!/usr/bin/env bash
# Self-contained behavioural test for gitea-runner-cleanup.sh (no bats/molecule dependency — plain bash).
# Runs the real script with mocked docker/df/systemctl/pgrep on PATH and asserts WHICH prune commands it
# issues under each (busy, disk%) combination. Pins the fix for the ENOSPC starvation death spiral:
# under disk pressure the window-safe reclaim MUST run even when a co-located runner is busy.
#
# Usage: bash ansible/roles/gitea_runner/tests/test-cleanup.sh   (exit 0 = pass)
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../files/gitea-runner-cleanup.sh"
[ -r "$SCRIPT" ] || { echo "FATAL: cannot read $SCRIPT"; exit 2; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
BIN="$WORK/bin"; mkdir -p "$BIN"
CALLS="$WORK/calls.log"

# ---- mock binaries -------------------------------------------------------------------------------
# docker: log every invocation; special-case the read subcommands the script parses.
cat >"$BIN/docker" <<EOF
#!/usr/bin/env bash
echo "docker \$*" >> "$CALLS"
case "\$1 \$2" in
  "image prune")
    : > "$WORK/phase.image"
    if [ "\$*" = "image prune -af --filter until=7200s" ]; then
      : > "$WORK/phase.idle"
      [ "\${MOCK_IDLE_PRUNE_FAIL:-0}" = 1 ] && exit 1
    fi
    # MOCK_HANG_HEAL holds the heal's UNWINDOWED image prune long enough for the test to SIGTERM the
    # script mid-heal (case N10).
    if [ "\${MOCK_HANG_HEAL:-0}" = 1 ] && ! printf '%s' "\$*" | grep -q -- '--filter'; then
      : > "$WORK/phase.hang"; sleep 3
    fi
    exit 0 ;;
  "builder prune")
    # the UNWINDOWED cap prune (-af) is the phase the per-builder re-check must follow
    printf '%s' "\$*" | grep -q -- '-af' && : > "$WORK/phase.afprune"
    # MOCK_DU_CLEARS: the full prune removes the dangling record from BuildKit's record list, as the
    # real one does once dockerd has restarted (section 0 heal).
    if [ "\${MOCK_DU_CLEARS:-0}" = 1 ] && printf '%s' "\$*" | grep -q -- '-af' && [ -n "\${MOCK_DU:-}" ]; then
      : > "\$MOCK_DU"
    fi
    exit 0 ;;
  "builder du")
    # BuildKit's record list (section 0's confirmation): the contents of MOCK_DU; MOCK_DU_FAIL = unreadable.
    [ "\${MOCK_DU_FAIL:-0}" = 1 ] && exit 1
    [ -n "\${MOCK_DU:-}" ] && cat "\$MOCK_DU" 2>/dev/null
    exit 0 ;;
  "container prune") : > "$WORK/phase.container"; exit 0 ;;
  "network prune") exit 0 ;;
  "buildx prune") exit 0 ;;
  "buildx ls")
    # honour --format '{{.Name}}' (buildx >=0.13): one builder name per line.
    if printf '%s' "\$*" | grep -q -- '--format'; then
      printf '%s\n' default builder-leaked
    else
      printf '%s\n' "NAME/NODE DRIVER/ENDPOINT STATUS BUILDKIT PLATFORMS" \
                    "default* docker" "builder-leaked docker-container running v0.12 linux/amd64"
    fi ;;
  "system df")
    # MOCK_CACHE / MOCK_IMAGES = size in GB for that row; 0 (default) prints nothing for it, which is
    # also the "docker wedged / unparseable" case each cap must fail CLOSED on.
    # MOCK_CACHE_AFTER: the size once a full (-af) builder prune has run — unset = the prune freed nothing
    # (records pinned "in use"), 0 = the size is unreadable afterwards (section [S]).
    if [ -n "\${MOCK_CACHE_AFTER:-}" ] && [ -f "$WORK/phase.afprune" ]; then
      [ "\$MOCK_CACHE_AFTER" != 0 ] && printf 'Build Cache|%sGB\n' "\$MOCK_CACHE_AFTER"
    elif [ "\${MOCK_CACHE:-0}" != 0 ]; then printf 'Build Cache|%sGB\n' "\$MOCK_CACHE"; fi
    if [ "\${MOCK_IMAGES:-0}" != 0 ]; then printf 'Images|%sGB\n' "\$MOCK_IMAGES"; fi ;;
  "ps") : ;;          # 'docker ps -q' -> no containers
  # buildx builders, for the read-only leak metric (case [V]), from the fixture tree MOCK_BX:
  #   containers/<cid>  the line the script's inspect format renders (name|volumes)
  #   volumes/<name>    the volume's mountpoint;  refs/<name>  present = some container uses it
  # The name-filtered listings IGNORE the filter, as a careless daemon would: the script's own name checks
  # must hold. dangling=true is honoured. MOCK_BX_PSFAIL=1: the container listing fails.
  # (No backticks in this heredoc: it is unquoted.)
  "ps -aq")
    [ "\${MOCK_BX_PSFAIL:-0}" = 1 ] && exit 1
    [ -n "\${MOCK_BX:-}" ] && ls "\$MOCK_BX/containers" 2>/dev/null
    exit 0 ;;
  "inspect -f")
    if [ -n "\${MOCK_BX:-}" ] && [ -f "\$MOCK_BX/containers/\$4" ]; then cat "\$MOCK_BX/containers/\$4"; exit 0; fi
    exit 1 ;;
  "volume ls")
    if [ -n "\${MOCK_BX:-}" ]; then
      for f in "\$MOCK_BX"/volumes/*; do [ -f "\$f" ] || continue; v="\${f##*/}"; [ -e "\$MOCK_BX/refs/\$v" ] || echo "\$v"; done
    fi
    exit 0 ;;
  "volume inspect")
    v="\${!#}"; [ -n "\${MOCK_BX:-}" ] && [ -f "\$MOCK_BX/volumes/\$v" ] && { cat "\$MOCK_BX/volumes/\$v"; exit 0; }
    exit 1 ;;
  *) : ;;
esac
exit 0
EOF

# df --output=pcent -> controlled MOCK_PCT.
# MOCK_PCT_AFTER makes the disk CHANGE mid-run: reads after the first one return it instead. The script
# re-reads the disk after waiting up to IDLE_WAIT_SEC for a job gap, and in 600s the reclaim timer or a
# finishing job really can free space — so "pressure cleared while we waited" is a reachable state that
# a single fixed value cannot express at all. Case P5 depends on this.
cat >"$BIN/df" <<EOF
#!/usr/bin/env bash
echo "Use%"
n=0; [ -f "$WORK/df.count" ] && n="\$(cat "$WORK/df.count" 2>/dev/null)"
case "\$n" in '' | *[!0-9]*) n=0 ;; esac
n=\$(( n + 1 )); echo "\$n" > "$WORK/df.count"
# [X] measures the idle prune separately from the ordinary one.
if [ -n "\${MOCK_PCT_AFTER_IDLE:-}" ] && [ -f "$WORK/phase.idle" ]; then echo " \$MOCK_PCT_AFTER_IDLE%"; exit 0; fi
# Sections [L] and [X] change the disk after the ordinary image prune, before the idle sweep.
if [ -n "\${MOCK_PCT_AFTER_IMAGE:-}" ] && [ -f "$WORK/phase.image" ]; then echo " \$MOCK_PCT_AFTER_IMAGE%"; exit 0; fi
if [ -n "\${MOCK_PCT_AFTER:-}" ] && [ "\$n" -gt 1 ]; then echo " \${MOCK_PCT_AFTER}%"; else echo " \${MOCK_PCT:-0}%"; fi
EOF

# systemctl mock.
#   show -p MainPID  -> a live pid, unless MOCK_SYSTEMCTL_FAIL=1 (then rc!=0, an unreadable signal)
#   is-active <svc>  -> MOCK_PEER_STATE (default "active"); "unreadable" makes it exit nonzero,
#                       which is what a systemctl/DBus failure looks like to the script. Our own
#                       runner unit answers from a STATE FILE ($WORK/runner.state, seeded from
#                       MOCK_RUNNER_STATE by run_case) that stop/start really change, so the heal's
#                       "seen stopped" / "seen active" reads are exercised, not just the commands.
#   stop/start/restart -> logged to the call log (the section 0 heal). `stop` of the runner leaves it
#                       active when MOCK_STOP_FAIL=1; `start` leaves it failed when MOCK_START_FAIL=1;
#                       `restart docker.service` exits MOCK_DOCKER_RESTART_RC.
cat >"$BIN/systemctl" <<EOF
#!/usr/bin/env bash
case "\$*" in
  *is-active*gitea-act-runner*)
    st="\$(cat "$WORK/runner.state" 2>/dev/null)"; st="\${st:-active}"
    [ "\$st" = unreadable ] && exit 3
    # MOCK_DEACT_READS=<n>: a draining unit finishes its stop after n reads (the drain settle wait, [W]).
    if [ "\$st" = deactivating ] && [ -n "\${MOCK_DEACT_READS:-}" ]; then
      n=0; [ -f "$WORK/deact.count" ] && n="\$(cat "$WORK/deact.count")"
      n=\$((n+1)); echo "\$n" > "$WORK/deact.count"
      [ "\$n" -ge "\$MOCK_DEACT_READS" ] && { echo inactive > "$WORK/runner.state"; st=inactive; }
    fi
    echo "runner is-active \$st" >> "$CALLS"
    echo "\$st"; [ "\$st" = active ] && exit 0 || exit 3 ;;
  *is-active*)
    st="\${MOCK_PEER_STATE:-active}"
    [ "\$st" = unreadable ] && exit 3
    echo "\$st"; [ "\$st" = active ] && exit 0 || exit 3 ;;
  *MainPID*)
    [ "\${MOCK_SYSTEMCTL_FAIL:-0}" = 1 ] && exit 1
    # A stopped unit has MainPID 0, as the real one does — the heal re-reads idle with it stopped.
    st="\$(cat "$WORK/runner.state" 2>/dev/null)"; st="\${st:-active}"
    # A DEACTIVATING unit still has its MainPID: act_runner is draining its job ([W]).
    case "\$st" in active | deactivating) echo "\${MOCK_MAINPID:-4242}" ;; *) echo 0 ;; esac ;;
  *"restart docker.service"*)
    echo "systemctl \$*" >> "$CALLS"; : > "$WORK/phase.dockerrestart"; exit "\${MOCK_DOCKER_RESTART_RC:-0}" ;;
  *"stop --no-block"*gitea-act-runner*)
    # The drain request ([W]): queued, not waited for. MOCK_STOP_DRAINS=1 = a job is running, so the unit
    # stays deactivating while act_runner drains it; otherwise it stops at once.
    echo "systemctl \$*" >> "$CALLS"
    [ "\${MOCK_STOP_FAIL:-0}" = 1 ] && exit 1
    if [ "\${MOCK_STOP_DRAINS:-0}" = 1 ]; then echo deactivating > "$WORK/runner.state"; else echo inactive > "$WORK/runner.state"; fi ;;
  *stop*gitea-act-runner*)
    echo "systemctl \$*" >> "$CALLS"; : > "$WORK/phase.runnerstop"
    # Snapshot the persisted hold and cooldown at the instant of the blocking stop.
    grep -E '^(runner_held|idle_sweep_last)=' "\$GITEA_CLEANUP_HEAL_STATE" > "$WORK/phase.atstop" 2>/dev/null
    # MOCK_STOP_LEAVES=<state>: the blocking stop returns (its client timed out) with the unit in that state.
    [ -n "\${MOCK_STOP_LEAVES:-}" ] && { echo "\$MOCK_STOP_LEAVES" > "$WORK/runner.state"; exit 0; }
    [ "\${MOCK_STOP_FAIL:-0}" = 1 ] && exit 1
    echo inactive > "$WORK/runner.state" ;;
  *start*gitea-act-runner*)
    echo "systemctl \$*" >> "$CALLS"
    if [ "\${MOCK_START_FAIL:-0}" = 1 ]; then echo failed > "$WORK/runner.state"; exit 1; fi
    echo active > "$WORK/runner.state" ;;
  *stop* | *start*) echo "systemctl \$*" >> "$CALLS" ;;
  *) : ;;
esac
EOF

# journalctl -u docker.service -> the contents of MOCK_JOURNAL (default: an empty journal);
# MOCK_JOURNAL_FAIL=1 = the read fails.
cat >"$BIN/journalctl" <<EOF
#!/usr/bin/env bash
[ "\${MOCK_JOURNAL_FAIL:-0}" = 1 ] && exit 1
[ -n "\${MOCK_JOURNAL:-}" ] && cat "\$MOCK_JOURNAL" 2>/dev/null
exit 0
EOF

# pgrep. Two DISTINCT uses in the script, and the mock must honour both, including exit codes —
# real pgrep exits 1 when nothing matches, and the peer branch tests the EXIT STATUS rather than
# the output. An earlier version of this mock always exited 0, which made every peer probe read
# "busy" and silently broke five cases.
#   pgrep -P <pid>  -> OUR act_runner's job children. Honours MOCK_BUSY / _DROP_AFTER / _FROM / _UNTIL.
#   pgrep -f <re>   -> the PEER GitHub agent's per-job worker (Runner.Worker). Honours MOCK_PEER_JOB
#                      only: its supervisor always has a helper child, so "has children" is NOT a
#                      valid busy signal for it and the script must not use one.
cat >"$BIN/pgrep" <<EOF
#!/usr/bin/env bash
case "\$*" in
  *-f*)
    # rc 2 models a pgrep ERROR (bad regex, /proc failure) — distinct from rc 1 "no match".
    [ "\${MOCK_PEER_PROBE_RC:-}" = 2 ] && exit 2
    [ "\${MOCK_PEER_JOB:-0}" = 1 ] && { echo 5150; exit 0; }
    # MOCK_PEER_BUSY_FROM=<phase>: the peer starts a job once the script reaches that phase.
    [ -n "\${MOCK_PEER_BUSY_FROM:-}" ] && [ -f "$WORK/phase.\$MOCK_PEER_BUSY_FROM" ] && { echo 5150; exit 0; }
    exit 1 ;;
  # Like the real one, pgrep -P 0 matches init and kthreadd: a script that probed a stopped unit's
  # MainPID 0 would read it as busy forever. (No backticks in this heredoc: it is unquoted.)
  "-P 0") echo 1; exit 0 ;;
esac
if [ -n "\${MOCK_BUSY_FROM:-}" ]; then
  [ -f "$WORK/phase.\$MOCK_BUSY_FROM" ] && { echo 4243; exit 0; }
  exit 1
fi
if [ -n "\${MOCK_BUSY_UNTIL:-}" ]; then
  [ -f "$WORK/phase.\$MOCK_BUSY_UNTIL" ] && exit 1
  echo 4243; exit 0
fi
[ "\${MOCK_BUSY:-0}" = 1 ] || exit 1
if [ -n "\${MOCK_BUSY_DROP_AFTER:-}" ]; then
  n=0; [ -f "$WORK/pgrep.count" ] && n="\$(cat "$WORK/pgrep.count")"
  n=\$((n+1)); echo "\$n" > "$WORK/pgrep.count"
  [ "\$n" -gt "\$MOCK_BUSY_DROP_AFTER" ] && exit 1
fi
echo 4243
exit 0
EOF

# mv: the real one, except that MOCK_MV_FAIL=1 makes the rename of the heal STATE file fail — the
# last step of state_set, after its temp file was fully written (case N19).
REAL_MV="$(command -v mv)"
cat >"$BIN/mv" <<EOF
#!/usr/bin/env bash
if [ "\${MOCK_MV_FAIL:-0}" = 1 ]; then case "\$*" in *heal.state*) exit 1 ;; esac; fi
# [X] Fail individual state_set renames only AFTER the hold was successfully persisted.
if [ "\$3" = "\$GITEA_CLEANUP_HEAL_STATE" ] && grep -qx runner_held=1 "\$3" 2>/dev/null; then
  if [ "\${MOCK_IDLE_STAMP_FAIL:-0}" = 1 ] && grep -q '^idle_sweep_last=' "\$2" && ! grep -q '^idle_sweep_last=' "\$3"; then
    echo "failed idle_sweep_last write" >> "$CALLS"; exit 1
  fi
  if [ "\${MOCK_HOLD_CLEAR_FAIL:-0}" = 1 ] && grep -qx runner_held=0 "\$2"; then
    echo "failed runner_held clear" >> "$CALLS"; exit 1
  fi
fi
exec "$REAL_MV" "\$@"
EOF

# sort: the real one, except that MOCK_SORT_FAIL=1 makes it fail with no output (a temp-file I/O
# error, say) — the journal parse in section 0 must read that as unknown, not "none" (case N21).
REAL_SORT="$(command -v sort)"
cat >"$BIN/sort" <<EOF
#!/usr/bin/env bash
[ "\${MOCK_SORT_FAIL:-0}" = 1 ] && { cat > /dev/null; exit 2; }
exec "$REAL_SORT" "\$@"
EOF

# du: the real one, logged to the call log, so a case can tell a volume that was walked from one whose size
# came from the cache ([V]).
REAL_DU="$(command -v du)"
cat >"$BIN/du" <<EOF
#!/usr/bin/env bash
echo "du \$*" >> "$CALLS"
exec "$REAL_DU" "\$@"
EOF

# findmnt -no OPTIONS --target <root>: the mount options section 6 checks for atime. MOCK_MNT_OPTS
# (default rw,relatime); MOCK_MNT_FAIL=1 = the read fails with no output.
cat >"$BIN/findmnt" <<EOF
#!/usr/bin/env bash
[ "\${MOCK_MNT_FAIL:-0}" = 1 ] && exit 1
echo "\${MOCK_MNT_OPTS:-rw,relatime}"
EOF

# logger: keep the script's log lines (the last argument) in $WORK/logger.log, so a case can assert WHICH
# record a heal acted on, not only that one ran.
# Shared-cache purge applier: records "cacheverify <args>" into the same call log.
cat >"$BIN/cacheverify" <<EOF
#!/usr/bin/env bash
echo "cacheverify \$*" >> "$CALLS"
EOF
chmod +x "$BIN/cacheverify"

cat >"$BIN/logger" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do last="\$a"; done
printf '%s\n' "\${last:-}" >> "$WORK/logger.log"
exit 0
EOF
chmod +x "$BIN"/*

run_case() { # <busy> <pct>  (optional globals: WSP, WSAGE, MOCK_CACHE, MOCK_BUSY_DROP_AFTER, CACHECAP)
  # CACHECAP unset passes an EMPTY value, which the script reads as unset: the cases then run against the
  # script's own default, which [M] pins to the role default that ships (40 GB, so a cache "over the cap"
  # below is MOCK_CACHE=46).
  # IDLE_WAIT_SEC is forced tiny here: the real default is 600s, because under pressure the busy gate
  # WAITS for the between-jobs gap instead of pruning through a live job. Left at its default, every
  # busy+pressure case below would stall this suite for 10 minutes.
  : > "$CALLS"; : > "$WORK/logger.log"; rm -f "$WORK/pgrep.count" "$WORK/df.count" "$WORK/deact.count" "$WORK"/phase.*
  # KEEP_RUNNER_STATE=1 carries the runner's state over from the previous run (multi-tick cases).
  [ "${KEEP_RUNNER_STATE:-0}" = 1 ] || echo "${MOCK_RUNNER_STATE:-active}" > "$WORK/runner.state"
  MOCK_BUSY="$1" MOCK_PCT="$2" MOCK_PCT_AFTER="${MOCK_PCT_AFTER:-}" PATH="$BIN:$PATH" \
    MOCK_CACHE="${MOCK_CACHE:-0}" MOCK_IMAGES="${MOCK_IMAGES:-0}" MOCK_BUSY_DROP_AFTER="${MOCK_BUSY_DROP_AFTER:-}" \
    MOCK_BUSY_FROM="${MOCK_BUSY_FROM:-}" MOCK_BUSY_UNTIL="${MOCK_BUSY_UNTIL:-}" \
    MOCK_PEER_JOB="${MOCK_PEER_JOB:-0}" MOCK_PEER_STATE="${MOCK_PEER_STATE:-active}" \
    MOCK_PEER_PROBE_RC="${MOCK_PEER_PROBE_RC:-}" MOCK_SYSTEMCTL_FAIL="${MOCK_SYSTEMCTL_FAIL:-0}" \
    MOCK_MAINPID="${MOCK_MAINPID:-4242}" \
    GITEA_CLEANUP_ENV_FILE=/nonexistent \
    GITEA_CLEANUP_PEER_SERVICES="${PEER_SERVICES_OVERRIDE-actions.runner.cchifor-platform.service}" \
    GITEA_CACHE_PURGE_QUEUE="${QUEUEFILE:-/nonexistent/queue}" GITEA_CLEANUP_CACHE_PURGE_STAMP="$WORK/purge.stamp" \
    GITEA_RUNNER_WORKDIR_PARENT="${WSP:-/nonexistent/work}" \
    GITEA_CLEANUP_WS_PRUNE_AGE_H="${WSAGE:-48}" \
    GITEA_CLEANUP_IDLE_WAIT_SEC="${IDLEWAIT:-2}" GITEA_CLEANUP_IDLE_POLL_SEC=1 \
    GITEA_CLEANUP_CACHE_MAX_BYTES="${CACHECAP:-}" \
    MOCK_BX="${MOCK_BX:-}" MOCK_BX_PSFAIL="${MOCK_BX_PSFAIL:-0}" \
    GITEA_CLEANUP_CRITICAL_UNTIL="${CRITUNTIL:-5h}" \
    GITEA_CLEANUP_MIN_UNTIL_SEC="${MINUNTIL-18000}" \
    GITEA_CLEANUP_BEACON="${BEACON:-0}" GITEA_CLEANUP_TEXTFILE_DIR="${TEXTDIR:-/nonexistent}" \
    GITEA_CLEANUP_HEAL_DANGLING="${HEALON:-1}" GITEA_CLEANUP_HEAL_STATE="${HEALSTATE:-$WORK/heal.state}" \
    MOCK_JOURNAL="${MOCK_JOURNAL:-}" MOCK_JOURNAL_FAIL="${MOCK_JOURNAL_FAIL:-0}" \
    MOCK_DU="${MOCK_DU:-}" MOCK_DU_CLEARS="${MOCK_DU_CLEARS:-0}" MOCK_DU_FAIL="${MOCK_DU_FAIL:-0}" \
    MOCK_STOP_FAIL="${MOCK_STOP_FAIL:-0}" MOCK_START_FAIL="${MOCK_START_FAIL:-0}" \
    MOCK_DOCKER_RESTART_RC="${MOCK_DOCKER_RESTART_RC:-0}" MOCK_HANG_HEAL="${MOCK_HANG_HEAL:-0}" \
    MOCK_PEER_BUSY_FROM="${MOCK_PEER_BUSY_FROM:-}" MOCK_MV_FAIL="${MOCK_MV_FAIL:-0}" \
    MOCK_SORT_FAIL="${MOCK_SORT_FAIL:-0}" MOCK_CACHE_AFTER="${MOCK_CACHE_AFTER:-}" \
    GITEA_CLEANUP_HEAL_STUCK_TICKS="${STUCKTICKS:-3}" \
    GITEA_CLEANUP_HOLD_PCT="${HOLDPCT:-0}" GITEA_CLEANUP_HOLD_COOLDOWN_SEC="${HOLDCOOL:-3600}" \
    GITEA_CLEANUP_DRAIN_SETTLE_SEC="${DRAINSETTLE:-1}" MOCK_STOP_DRAINS="${MOCK_STOP_DRAINS:-0}" \
    MOCK_DEACT_READS="${MOCK_DEACT_READS:-}" MOCK_STOP_LEAVES="${MOCK_STOP_LEAVES:-}" \
    GITEA_CLEANUP_DRAIN_START_WAIT_SEC="${DRAINSTARTWAIT:-2}" \
    GITEA_CLEANUP_TARGET_ROOTS="${TROOTS-/nonexistent/targets}" GITEA_CLEANUP_TARGET_MAXDEPTH="${TDEPTH:-4}" \
    GITEA_CLEANUP_TARGET_KEEP_H="${TKEEP:-72}" GITEA_CLEANUP_TARGET_KEEP_CRITICAL_H="${TKEEPCRIT:-24}" \
    GITEA_CLEANUP_TARGET_MIN_FREE_MB="${TMINFREE:-1024}" GITEA_CLEANUP_BUILDKIT_DB="${BKDB:-/nonexistent/cache.db}" \
    GITEA_CLEANUP_TARGET_AGE_SWEEP="${TAGE:-0}" GITEA_CLEANUP_TARGET_AGE_MIN_FREE_MB="${TAGEMINFREE:-1024}" \
    GITEA_CLEANUP_TARGET_AGE_EVERY_H="${TAGEEVERY:-6}" GITEA_CLEANUP_TARGET_AGE_STAMP="${TAGESTAMP-$WORK/age.stamp}" \
    MOCK_MNT_OPTS="${MOCK_MNT_OPTS:-rw,relatime}" MOCK_MNT_FAIL="${MOCK_MNT_FAIL:-0}" \
    bash "$SCRIPT" ${SCRIPT_ARGS:-} >/dev/null 2>&1 &
  local pid=$! i=0
  # TERM_AT_HANG: SIGTERM the script once the mock reports it is inside the heal (case N10) — what
  # systemd does to this unit at TimeoutStartSec.
  if [ "${TERM_AT_HANG:-0}" = 1 ]; then
    while [ ! -f "$WORK/phase.hang" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
    kill -TERM "$pid" 2>/dev/null
  fi
  wait "$pid" 2>/dev/null || true
}
calls_has() { grep -qF "$1" "$CALLS"; }

fails=0
ok()   { echo "  PASS: $1"; }
bad()  { echo "  FAIL: $1"; fails=$((fails+1)); echo "    --- calls ---"; sed 's/^/    /' "$CALLS"; }
assert_has()  { if calls_has "$1"; then ok "$2"; else bad "$2 (expected call: $1)"; fi; }
assert_none() { if [ -s "$CALLS" ] && grep -q 'prune' "$CALLS"; then bad "$1 (unexpected prune ran)"; else ok "$1"; fi; }

echo "[A] idle + low disk (50%) -> routine window prune (24h -> 86400s) runs"
# 24h, not 48h: run_case sources no env file, so the SCRIPT defaults are what this suite exercises —
# and those had drifted from the role defaults that actually ship (48h/80 vs the deployed 24h/75), so
# the deployed values were tested by nothing. Section [M] below now pins them together.
run_case 0 50
assert_has "image prune -af --filter until=86400s" "A: routine image prune @24h (emitted in seconds)"

# 2026-08-08: this case USED to assert the opposite — that the pressure reclaim runs THROUGH a live
# job. That behaviour was the mid-job containerd-GC race (it reaps in-flight `docker pull` leases and
# reded ~10 CI jobs/day), so the script now waits for the between-jobs gap instead and simply defers
# when none appears. See the busy gate in gitea-runner-cleanup.sh.
echo "[B] BUSY + PRESSURE (85%), job never ends -> DEFERS, prunes nothing"
run_case 1 85
assert_none "B: no prune while busy at pressure (waits for the gap, then defers)"

echo "[B2] BUSY + PRESSURE (85%), job ends during the wait -> sweeps race-free"
MOCK_BUSY_DROP_AFTER=1 run_case 1 85
assert_has "image prune -af --filter until=21600s" "B2: pressure sweep runs once the gap appears"
unset MOCK_BUSY_DROP_AFTER

echo "[C] BUSY + CRITICAL (95%) -> critical window reclaim runs, never below the job-timeout floor"
run_case 1 95
assert_has "image prune -af --filter until=18000s" "C: critical window at the 5h job-timeout floor (4h30m job timeout)"

echo "[D] non-default buildx builders are pruned too (docker buildx prune --builder)"
run_case 0 85
assert_has "buildx prune -f --filter until=21600s --builder builder-leaked" "D: per-builder buildx prune"

echo "[E] BUSY + low disk (50%) -> routine sweep SKIPPED (busy optimization preserved)"
run_case 1 50
assert_none "E: no prune while busy + below pressure"

echo "[H] build-cache SIZE cap"
# The `until=` windows cannot bound a continuously-REUSED cache (measured: until=1h reclaimed 1.7GB of
# 26GB), so an over-cap idle sweep escalates to a full `builder prune -af`. It must NEVER do that while
# a job runs, and must fail CLOSED when the size is unreadable.
MOCK_CACHE=46 run_case 0 85
assert_has "builder prune -af" "H1: over-cap + idle + pressure -> full prune"

MOCK_CACHE=12 run_case 0 85
if grep -q 'builder prune -af' "$CALLS"; then bad "H2: under-cap must NOT full-prune"; else ok "H2: under-cap leaves warm cache alone"; fi

MOCK_CACHE=46 run_case 0 50
if grep -q 'builder prune -af' "$CALLS"; then bad "H3: healthy disk must NOT full-prune"; else ok "H3: over-cap but disk healthy -> no full prune"; fi

MOCK_CACHE=46 run_case 1 95
if grep -q 'builder prune -af' "$CALLS"; then bad "H4: full prune must never run on the mid-job path"; else ok "H4: busy+critical (mid-job path) never full-prunes"; fi

MOCK_CACHE=0 run_case 0 85
if grep -q 'builder prune -af' "$CALLS"; then bad "H5: unreadable cache size must fail closed"; else ok "H5: unparseable size -> no full prune (fails closed)"; fi

CACHECAP=0 MOCK_CACHE=46 run_case 0 85
if grep -q 'builder prune -af' "$CALLS"; then bad "H6: cap=0 must disable the size cap"; else ok "H6: cap=0 disables the size cap"; fi
unset MOCK_CACHE CACHECAP

echo "[H7/H8] the size cap's busy RE-CHECKS (mutation-proven, not merely present)"
# The #253 review mutation-tested the first re-check and found the suite stayed green without it —
# H4 short-circuits on midjob=1 long before the re-check runs, so nothing covered it. Both cases here
# start IDLE (the busy gate lets the sweep proceed) and a job appears at a named phase afterwards.
MOCK_CACHE=46 MOCK_BUSY_FROM=container run_case 0 85
if grep -q 'builder prune -af' "$CALLS"; then bad "H7: a job arriving before the cap must abort the full prune"; else ok "H7: job arriving mid-sweep aborts the full prune"; fi

MOCK_CACHE=46 MOCK_BUSY_FROM=afprune run_case 0 85
if ! grep -q 'builder prune -af' "$CALLS"; then bad "H8: the default-builder prune should still have run"
elif grep -q 'buildx prune -af' "$CALLS"; then bad "H8: a job arriving after the default prune must abort the per-builder prunes"
else ok "H8: job arriving after the default prune aborts the per-builder prunes"; fi
unset MOCK_BUSY_FROM MOCK_CACHE

echo "[H9] the midjob GATE itself (not the re-check that shadows it)"
# The #254 review mutation-tested the `[ "$midjob" -eq 0 ]` gate and the suite stayed ALL PASS: H4
# names the mid-job path but its mock is busy for the WHOLE sweep, so the busy re-check satisfies the
# assertion and the gate could be deleted unnoticed. The gate is load-bearing precisely where the
# re-check is weakest — the file documents that pgrep reads false between a job's steps, which is
# exactly a job that looks idle at cap time while a critical mid-job sweep is in flight.
# Busy at the gate (-> wait -> still busy -> critical -> midjob=1), then idle from the image prune on,
# so the re-check would say "go". Only the midjob gate stops the unwindowed prune here.
MOCK_CACHE=46 MOCK_BUSY_UNTIL=container run_case 1 95
if grep -q 'builder prune -af' "$CALLS"; then bad "H9: the midjob gate must block the full prune even when the re-check reads idle"; else ok "H9: midjob gate blocks the full prune when the re-check reads idle"; fi
unset MOCK_BUSY_UNTIL MOCK_CACHE

echo "[I] the PEER runner's busy signal is its per-job worker, not its supervisor's child"
# The co-located GitHub agent runs a supervisor (run.sh) that ALWAYS has a run-helper.sh child. Using
# "MainPID has children" for it made the peer read BUSY permanently, so no idle window ever existed
# and this timer starved while disks climbed to 93% (measured 2026-08-08, zero gap-catches fleet-wide).
# The mock reflects that shape: pgrep -f matches ONLY when a peer job is actually running.
MOCK_PEER_JOB=0 run_case 0 50
assert_has "image prune -af --filter until=86400s" "I1: peer idle (supervisor child only) -> sweep runs"

MOCK_PEER_JOB=1 run_case 0 50
assert_none "I2: peer running a real job -> sweep skipped (shared daemon)"
# The production default is now `none` (the GitHub agent was retired 2026-10-12); the cases above
# name a peer explicitly (run_case) because the mechanism stays for a re-enable. With `none`, a
# matching process on the host must not block the sweep.
MOCK_PEER_JOB=1 PEER_SERVICES_OVERRIDE=none run_case 0 50
assert_has "image prune -af --filter until=86400s" "I3: no peer configured (default 'none') -> a stray peer process does not block the sweep"
unset MOCK_PEER_JOB

echo "[J] every UNCERTAIN busy signal must read BUSY, never idle"
# Codex review of the peer-signal change: the comment promised "fail toward busy" while three
# branches failed toward IDLE. A signal we cannot read, misread as idle, is exactly how a prune
# reaches a live job — the failure this whole gate exists to prevent. Cost is asymmetric: a false
# BUSY delays reclamation one tick; a false IDLE can red a running job.
MOCK_PEER_STATE=failed MOCK_PEER_JOB=1 run_case 0 50
assert_none "J1: peer unit 'failed' with a live worker -> BUSY, no prune"

MOCK_PEER_STATE=activating MOCK_PEER_JOB=1 run_case 0 50
assert_none "J2: peer unit 'activating' with a live worker -> BUSY, no prune"

MOCK_PEER_STATE=unreadable MOCK_PEER_JOB=1 run_case 0 50
assert_none "J3: peer state unreadable (systemctl/DBus failure) -> BUSY, no prune"

MOCK_PEER_PROBE_RC=2 run_case 0 50
assert_none "J4: peer probe ERROR (pgrep rc=2, not 'no match') -> BUSY, no prune"

MOCK_SYSTEMCTL_FAIL=1 run_case 0 50
assert_none "J5: our own MainPID unreadable -> BUSY, no prune"

# MOCK_PEER_JOB=1 is what makes this bite: with no peer job the probe returns "no match" and the sweep
# would run whether or not the `inactive` branch fires, so the case passed vacuously and a deleted
# `continue` went unnoticed. With a worker present, ONLY the inactive skip can let the sweep proceed.
MOCK_PEER_STATE=inactive MOCK_PEER_JOB=1 run_case 0 50
assert_has "image prune -af --filter until=86400s" "J6: peer CONFIRMED inactive -> idle even with a stray worker match"

# The own-arm has TWO fail-safe modes and J5 only covers one: a read that FAILS. A read that succeeds
# but returns junk is caught further on by is_num, and nothing exercised it.
MOCK_MAINPID=notanumber run_case 0 50
assert_none "J8: non-numeric MainPID -> BUSY, no prune"
unset MOCK_MAINPID
unset MOCK_PEER_STATE MOCK_PEER_JOB MOCK_PEER_PROBE_RC MOCK_SYSTEMCTL_FAIL

echo "[K] full image prune — gated on DISK%, not on a byte cap"
# Images became the dominant consumer (2026-08-09, ci-runner-4: 35 GB images vs 28.6 GB cache) and the
# `until=` windows cannot retire them: most images are younger than the pressure window because CI
# pulls and builds faster than any age rule. So an idle sweep escalates to `image prune -af`, under the
# same guards as 3b: never mid-job, and the busy signal re-read immediately before.
#
# The TRIGGER changed from `images > IMAGE_MAX_BYTES` to `disk% >= FULL_PRUNE_PCT`. An absolute byte
# cap and the filesystem are independent quantities, so "every cap satisfied" and "disk at 88%" were
# simultaneously true and the sweep had NO lever between PRESSURE_PCT and CRITICAL_PCT. Measured on
# ci-runner-4 2026-08-11: the cap fired correctly at 04:22 (disk 75% -> 63%), then by 10:26 images were
# back under cap and the sweep logged `done: disk 88% -> 88%` with nothing left to pull. K1/K2 below
# encode exactly that: the byte size no longer decides, the disk does.
# NOTE these assert on `image prune -af` with NO `--filter`, which is what distinguishes this from the
# routine windowed prune that every sweep already runs.
capfired() { grep -qE 'docker image prune -af *$' "$CALLS"; }

MOCK_IMAGES=26 run_case 0 90
if capfired; then ok "K1: disk >= FULL_PRUNE_PCT + idle -> full image prune"; else bad "K1: disk >= FULL_PRUNE_PCT + idle -> full image prune"; fi

# The case the byte cap could not express: images comfortably UNDER any cap while the disk is full.
# This is the exact steady state the runners were stuck in, and it must now prune.
MOCK_IMAGES=12 run_case 0 90
if capfired; then ok "K2: disk full but images under the old cap -> STILL prunes (the byte cap could not)"; else bad "K2: disk full but images under the old cap -> STILL prunes (the byte cap could not)"; fi

MOCK_IMAGES=26 run_case 0 85
if capfired; then bad "K3: below FULL_PRUNE_PCT must NOT full-prune images"; else ok "K3: pressure but below FULL_PRUNE_PCT -> no full image prune"; fi

# K4 as first written was VACUOUS — mutation proved it: dropping the midjob gate left the suite green,
# because with the runner busy for the whole sweep the BUSY RE-CHECK answers first and the gate it
# names is never reached. Same shadowing that made H4/J6 decorative. MOCK_BUSY_UNTIL makes the runner
# busy at the gate (so the sweep takes the critical path with midjob=1) and IDLE by the time the cap
# is reached, so the re-check would say "go" and only the midjob gate can stop the prune.
MOCK_IMAGES=26 MOCK_BUSY_UNTIL=container run_case 1 95
if capfired; then bad "K4: the midjob gate must block the full image prune even when the re-check reads idle"; else ok "K4: midjob gate blocks the full image prune when the re-check reads idle"; fi
unset MOCK_BUSY_UNTIL

# K5 INVERTED DELIBERATELY. It used to assert that an unreadable size fails CLOSED (no prune). That
# was correct when the size WAS the trigger, but it is exactly how the lever went silent for weeks:
# `docker system df` on the containerd snapshotter walks the whole snapshot tree, is slow enough to hit
# its own timeout, and an empty read then skipped the prune with no log and no metric — indistinguish-
# able from "nothing to do". The size is now used for the LOG LINE only, so an unreadable one must NOT
# be able to suppress reclamation on a disk that df(1) says is full.
MOCK_IMAGES=0 run_case 0 90
if capfired; then ok "K5: unreadable image size still prunes (df decides, not docker system df)"; else bad "K5: unreadable image size still prunes (df decides, not docker system df)"; fi

MOCK_IMAGES=26 MOCK_BUSY_FROM=container run_case 0 90
if capfired; then bad "K6: a job arriving mid-sweep must abort the full image prune"; else ok "K6: job arriving mid-sweep aborts the full image prune"; fi
unset MOCK_IMAGES

echo "[F] stale-workspace prune: no-activity dirs removed, fresh + partially-fresh kept"
# act_runner never deletes work/<repo-hash>; agentforge's ephemeral per-repo CI grew it to ~350-400
# dirs/VM, which is what made the reclaim script's per-workspace /proc scan blow its start-pre budget
# (2026-07-28 fleet outage — see test-reclaim.sh). The cleanup timer prunes any workspace whose ENTIRE
# tree is older than the age gate (48h >> the 4h30m job timeout, so a live/recent job always trips it).
WSP="$WORK/wsroot/work"
mkdir -p "$WSP/oldrepo/hostexecutor/sub" "$WSP/freshrepo/hostexecutor" "$WSP/agedrepo/hostexecutor"
echo x > "$WSP/oldrepo/hostexecutor/sub/f"; echo x > "$WSP/freshrepo/hostexecutor/f"
echo x > "$WSP/agedrepo/hostexecutor/stale"; find "$WSP/oldrepo" "$WSP/agedrepo" -exec touch -d '4 days ago' {} +
echo x > "$WSP/agedrepo/hostexecutor/one-fresh-file" # one recent write anywhere must protect the tree
# The shared tool cache (RUNNER_TOOL_CACHE) is read-only after extraction, so it always LOOKS stale; a job
# that put Node 22 from it on PATH lost it mid-job on 2026-11-23 (ci-runner-3). It must never be pruned.
mkdir -p "$WSP/tool_cache/node/22.23.2/x64/bin"; echo x > "$WSP/tool_cache/node/22.23.2/x64/bin/node"
: > "$WSP/tool_cache/node/22.23.2/x64.complete"; find "$WSP/tool_cache" -exec touch -d '30 days ago' {} +
run_case 0 50
[ ! -e "$WSP/oldrepo" ]   && ok "F: fully-stale workspace pruned"        || bad "F: fully-stale workspace pruned"
[ -e "$WSP/freshrepo" ]   && ok "F: fresh workspace kept"                || bad "F: fresh workspace kept"
[ -e "$WSP/agedrepo" ]    && ok "F: workspace with one fresh file kept"  || bad "F: workspace with one fresh file kept"
[ -e "$WSP/tool_cache/node/22.23.2/x64/bin/node" ] && ok "F: stale-looking tool_cache kept" || bad "F: stale-looking tool_cache kept"
# Not vacuous: the same log must hold the prune line of oldrepo, so a missing or renamed log fails here.
if grep -q "prune stale workspace .*/oldrepo " "$WORK/logger.log" 2>/dev/null \
   && ! grep -q "prune stale workspace .*tool_cache" "$WORK/logger.log"; then
  ok "F: tool_cache never logged as a pruned workspace (the log holds oldrepo's prune)"
else
  bad "F: tool_cache never logged as a pruned workspace (the log holds oldrepo's prune)"
fi

echo "[F2] a job picked up during the sweep stops the workspace prune; the mid-job critical path does not"
# 2026-11-23: the gap was confirmed at 00:52:57, a job had been picked up at 00:52:56, and the prune ran
# at 00:53:04. Here the runner turns busy once the sweep has started (after `container prune`).
mkdir -p "$WSP/oldrepo3/hostexecutor"; echo x > "$WSP/oldrepo3/hostexecutor/f"
find "$WSP/oldrepo3" -exec touch -d '4 days ago' {} +
MOCK_BUSY_FROM=container run_case 0 50
[ -e "$WSP/oldrepo3" ] && ok "F2: stale workspace kept once a job started mid-sweep" \
  || bad "F2: stale workspace kept once a job started mid-sweep"
grep -q "stop workspace prune: a job started during the sweep" "$WORK/logger.log" \
  && ok "F2: ...and the sweep says so" || bad "F2: ...and the sweep says so"
# Busy for the whole gap wait at CRITICAL disk: the mid-job path still prunes by age alone.
MOCK_BUSY=1 run_case 1 95
[ ! -e "$WSP/oldrepo3" ] && ok "F2: critical mid-job path still prunes the stale workspace" \
  || bad "F2: critical mid-job path still prunes the stale workspace"

echo "[G] prune age 0 disables the stale-workspace prune"
mkdir -p "$WSP/oldrepo2/hostexecutor"; echo x > "$WSP/oldrepo2/hostexecutor/f"
find "$WSP/oldrepo2" -exec touch -d '4 days ago' {} +
WSAGE=0 run_case 0 50
[ -e "$WSP/oldrepo2" ] && ok "G: prune disabled at age 0" || bad "G: prune disabled at age 0"
unset WSP

echo "[L] windows respect the job-timeout floor unless the runner is confirmed stopped"
# Under the containerd image store `until=` compares the LOCAL record time (when THIS host pulled or
# tagged the image), and a host-mode job holds no container, so filterImagesUsedByContainers() protects
# nothing. With a 4h30m job timeout, ANY window under 4h30m can delete an image out from under a running job.
# CRITICAL_UNTIL shipped at 1h and section 4 applies it on the MID-JOB path, so this was the single
# most dangerous window in the script. The clamp is what makes the old comment's promise ("still
# protects a running build") actually true. L1 is the mutation guard: remove clamp_win from the
# critical call site and this goes red, because the raw 5m would reach docker.
CRITUNTIL=5m run_case 1 95
assert_has "image prune -af --filter until=18000s" "L1: a dangerously short critical override is clamped UP to the floor"
if grep -q 'until=5m' "$CALLS"; then bad "L2: the raw sub-timeout window must never reach docker"; else ok "L2: raw sub-timeout window never reaches docker"; fi
unset CRITUNTIL

# An unparseable window must not silently pass through as-is either: it becomes the floor.
CRITUNTIL=garbage run_case 1 95
assert_has "image prune -af --filter until=18000s" "L3: an unparseable window falls back to the floor, not to no filter"
unset CRITUNTIL

# L4/L5 (codex cross-review): the FLOOR is an override too, so it must be validated before being used
# as one. NOTE an EMPTY override is NOT the reachable case — `${GITEA_CLEANUP_MIN_UNTIL_SEC:-18000}`
# already substitutes on empty, so it never reaches clamp_win. Asserting on empty passed with the
# guard deliberately removed, i.e. it was a vacuous test. The two reachable shapes are non-empty:
#   abc -> `--filter until=abcs`, which docker rejects; every prune call site swallows its own errors
#          with `|| true`, so one typo would silently disable ALL window prunes while the sweep still
#          logged success — the same silent-no-op class this whole PR exists to remove.
#   0   -> `--filter until=0s` (delete EVERYTHING) AND it disables the clamp itself, so a 1h critical
#          window passes through untouched onto the MID-JOB path. That is the dangerous one.
MINUNTIL=abc CRITUNTIL=garbage run_case 1 95
assert_has "image prune -af --filter until=18000s" "L4: a non-numeric MIN_UNTIL_SEC falls back to the built-in floor"
if grep -qE 'until=abcs' "$CALLS"; then bad "L4b: a malformed floor must never reach docker"; else ok "L4b: malformed floor never reaches docker"; fi
unset MINUNTIL CRITUNTIL

MINUNTIL=0 CRITUNTIL=1h run_case 1 95
assert_has "image prune -af --filter until=18000s" "L5: a zero floor cannot disable the clamp (1h must still be raised)"
if grep -qE 'until=(0s|3600s)' "$CALLS"; then bad "L5b: a zero floor must not let a sub-timeout window through mid-job"; else ok "L5b: zero floor cannot leak a sub-timeout window"; fi
unset MINUNTIL CRITUNTIL

# Count all short windows, even on other Docker commands. A stop request alone proves nothing.
short_windows_safe() { # <expected count>, zero on every mid-job path
  awk -v expected="$1" -v floor="${MINUNTIL:-18000}" '
    /^systemctl (stop|start|restart) / { stopped=0 }
    /^runner is-active / { stopped=($3=="inactive" || $3=="failed") }
    /^docker .*until=/ {
      split($0, parts, "until=")
      if (parts[2] !~ /^[0-9]+s( |$)/) exit 1
      if (parts[2]+0 < floor) {
        if (!stopped || $2!="image") exit 1
        short++
      }
    }
    END { if (short+0 != expected) exit 1 }
  ' "$CALLS"
}
PEER_SERVICES_OVERRIDE=none HEALSTATE="$WORK/l6.state" GITEA_CLEANUP_IDLE_UNTIL_SEC=3600 run_case 0 81
if short_windows_safe 1 && calls_has "image prune -af --filter until=3600s"; then
  ok "L6: only the confirmed-stopped unit admits a shorter image window"
else bad "L6: expected one shorter window after confirmed stop"; fi
# The critical path becomes idle AND drops into the idle sweep's disk band. Only midjob blocks it.
PEER_SERVICES_OVERRIDE=none HEALSTATE="$WORK/l7.state" IDLEWAIT=0 MOCK_BUSY_UNTIL=image MOCK_PCT_AFTER_IMAGE=81 run_case 1 95
if grep -q 'pruning THROUGH' "$WORK/logger.log" && calls_has 'until=21600s' && short_windows_safe 0 && ! calls_has 'systemctl stop'; then
  ok "L7: no short window mid-job even after the job signal disappears at 81%"
else bad "L7: the mid-job path must keep the floor"; fi

echo "[P] the beacon must distinguish the STARVATION exit from the HEALTHY one"
# CIRunnerCleanupStarved alerts on gitea_runner_cleanup_pressure_defer == 1. That metric exists because
# busy_skip cannot carry the meaning: it is 1 on BOTH early exits, and 88% of its writes are the
# healthy one (952 of 1087 over 7d/5 runners), so a rule on it paged four healthy runners. Two attempts
# to recover the distinction in PromQL from a disk THRESHOLD both failed — instantaneous could not
# sustain `for: 3h` against 23-point hourly swings, and a 3h average lagged 5.5-6h. The script knows
# which branch it took, so it records it, and these cases are what make that trustworthy.
# Nothing else in this suite runs with the beacon enabled, so without them the field could be dropped,
# inverted, or written on the wrong branch and every other check would stay green.
BEACONDIR="$WORK/textfile"; mkdir -p "$BEACONDIR"
beacon_field() { # <field> -> value written by the last run, or the empty string
  sed -n "s/^gitea_runner_cleanup_$1 \(.*\)$/\1/p" "$BEACONDIR/gitea_runner_cleanup.prom" 2>/dev/null
}
run_beacon() { rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; BEACON=1 TEXTDIR="$BEACONDIR" run_case "$@"; }

# P1: busy + BELOW pressure -> the healthy skip. busy_skip 1 (it did nothing) but NOT a starvation.
run_beacon 1 50
[ "$(beacon_field busy_skip)" = 1 ] && ok "P1: healthy skip still sets busy_skip=1" || bad "P1: healthy skip sets busy_skip=1 (got '$(beacon_field busy_skip)')"
[ "$(beacon_field pressure_defer)" = 0 ] && ok "P1: healthy skip sets pressure_defer=0 (must NOT alert)" || bad "P1: healthy skip must set pressure_defer=0 (got '$(beacon_field pressure_defer)')"

# P2: busy + AT pressure + no gap ever appears -> the deferral branch. This is the one worth paging on.
IDLEWAIT=2 run_beacon 1 85
[ "$(beacon_field pressure_defer)" = 1 ] && ok "P2: pressure deferral sets pressure_defer=1" || bad "P2: pressure deferral must set pressure_defer=1 (got '$(beacon_field pressure_defer)')"

# P3: a sweep that actually RAN is not starved, however it got there.
run_beacon 0 50
[ "$(beacon_field pressure_defer)" = 0 ] && ok "P3: a completed sweep sets pressure_defer=0" || bad "P3: completed sweep must set pressure_defer=0 (got '$(beacon_field pressure_defer)')"

# P4: the mid-job critical path SWEPT — riskily, but it swept. midjob_prune records that separately;
# starved must mean "could not sweep", never "swept in a way we would rather it had not".
run_beacon 1 95
[ "$(beacon_field pressure_defer)" = 0 ] && ok "P4: the mid-job critical sweep is not 'starved'" || bad "P4: mid-job sweep must set pressure_defer=0 (got '$(beacon_field pressure_defer)')"
[ "$(beacon_field midjob_prune)" = 1 ] && ok "P4: ...and is still recorded as midjob_prune=1" || bad "P4: mid-job sweep must set midjob_prune=1 (got '$(beacon_field midjob_prune)')"

# P5 (codex review of #324): PRESSURE CLEARED DURING THE WAIT. The gate is entered on `before` >=
# PRESSURE_PCT, but the deferral branch acts on a disk re-read up to IDLE_WAIT_SEC (600s) later, and
# the reclaim timer and finishing jobs both free space in that window. The first version of this fix
# wrote pressure_defer=1 for ANY non-critical value, so every "the disk recovered while we waited"
# exit would have paged — reintroducing the false positive the whole metric exists to remove, on a
# path no fixed-disk test case can reach.
MOCK_PCT_AFTER=60 IDLEWAIT=2 run_beacon 1 85
[ "$(beacon_field pressure_defer)" = 0 ] && ok "P5: pressure cleared during the wait -> NOT starved" || bad "P5: pressure cleared during the wait must set pressure_defer=0 (got '$(beacon_field pressure_defer)')"
[ "$(beacon_field busy_skip)" = 1 ] && ok "P5: ...but it is still a busy skip" || bad "P5: pressure-cleared exit must still set busy_skip=1 (got '$(beacon_field busy_skip)')"
unset MOCK_PCT_AFTER IDLEWAIT

echo "[N] dangling BuildKit record heal (section 0)"
# 2026-10-07, ci-runner-1: a build lost its client mid-commit and left an immutable cache record Y
# whose mutable ref X has no snapshot. Every later build reusing Y failed at finalize, whatever the PR,
# until a heal by hand (image prune -af, restart dockerd, builder prune -af). Section 0 runs that heal
# itself, but only when the journal names the pair AND BuildKit still lists Y, only in a confirmed job
# gap, only with the attempt persisted and the runner seen stopped, and it gets the runner back on
# every path. Every NEGATIVE case below also asserts positive evidence that the run reached its branch
# (the sweep ran, or the heal beacon was written), so a script that crashed early cannot pass it.
JRNL="$WORK/docker.journal"; DU="$WORK/builder-du.txt"
X=96jcs8mnru1kpem80tk95udfv; Y=5n25clekmoo4u81kp8c9cu4a8
# Verbatim from ci-runner-1's journal (-o cat), 2026-10-07 21:30:17.
FINALIZE_LINE="time=\"2026-10-07T21:30:17.525922783+03:00\" level=error msg=/moby.buildkit.v1.Control/Solve error=\"rpc error: code = Unknown desc = failed to commit $X to $Y during finalize: failed to stat active key during commit: snapshot $X does not exist: not found\" spanID=cafbe78542e860d0"
heal_field() { sed -n "s/^gitea_runner_buildkit_$1 \(.*\)$/\1/p" "$BEACONDIR/gitea_runner_buildkit_heal.prom" 2>/dev/null; }
state_val() { sed -n "s/^$1=\(.*\)$/\1/p" "$WORK/heal.state" 2>/dev/null | tail -1; }
heal_ran() { calls_has "systemctl restart docker.service"; }
swept() { calls_has "image prune -af --filter until="; }
du_lists() { # <record id>... : a `docker builder du --verbose` listing of those records
  local id
  for id in "$@"; do printf 'ID:           %s\nMutable:      false\nDescription:  [builder 17/20] COPY src/ src/\n\n' "$id"; done > "$DU"
}
dangle() { # the journal names (X, Y) twice, BuildKit lists Y, no earlier heal
  printf '%s\n%s\n' "$FINALIZE_LINE" "$FINALIZE_LINE" > "$JRNL"
  du_lists oldrecord111 "$Y"
  rm -f "$WORK/heal.state" "$BEACONDIR/gitea_runner_buildkit_heal.prom"
}
in_order() { # <label> <call>... : every call present, each strictly after the one before
  local label="$1" prev=0 n c; shift
  for c in "$@"; do
    n="$(grep -nF -- "$c" "$CALLS" | head -1 | cut -d: -f1)"
    if [ -z "$n" ] || [ "$n" -le "$prev" ]; then bad "$label (missing or out of order: $c)"; return; fi
    prev="$n"
  done
  ok "$label"
}
check() { if eval "$2"; then ok "$1"; else bad "$1"; fi; }
is_num_t() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }
MOCK_JOURNAL="$JRNL"; MOCK_DU="$DU"

dangle; MOCK_DU_CLEARS=1 run_beacon 0 50
in_order "N1: heal order: stop runner, image prune, restart docker, builder prune, start runner" \
  "systemctl stop gitea-act-runner.service" "docker image prune -af" "systemctl restart docker.service" \
  "docker builder prune -af" "systemctl start --no-block gitea-act-runner.service"
check "N1: the sweep is skipped after a heal" '! swept'
check "N1: the GitHub agent's unit is left alone" '! grep -q actions.runner "$CALLS"'
check "N1: the runner is running again" '[ "$(cat "$WORK/runner.state")" = active ]'
check "N1: beacon dangling_record=0, runner_held=0, heals_total=1" \
  '[ "$(heal_field dangling_record)" = 0 ] && [ "$(heal_field runner_held)" = 0 ] && [ "$(heal_field heals_total)" = 1 ]'
check "N1: the state file records the attempt and the released runner" \
  '[ "$(state_val heals_total)" = 1 ] && [ "$(state_val runner_held)" = 0 ] && [ -n "$(state_val last_heal)" ]'
check "N1: the cleanup beacon is still written (healthy field set)" \
  '[ "$(beacon_field busy_skip)" = 0 ] && [ "$(beacon_field pressure_defer)" = 0 ]'

# The confirm step is what keeps a journal line about an ALREADY-healed pair from re-healing the runner
# every tick for the whole lookback.
dangle; du_lists oldrecord111; run_beacon 0 50
check "N2: a pair whose Y BuildKit no longer lists is not healed" '! heal_ran'
check "N2: ...the routine sweep runs as usual" swept
check "N2: ...and the beacon says clean" '[ "$(heal_field dangling_record)" = 0 ]'

dangle; IDLEWAIT=2 run_beacon 1 50
check "N3: no heal and no runner stop while a job runs" '! heal_ran && ! calls_has "systemctl stop"'
check "N3: beacon dangling_record=1 while the heal waits for a gap" '[ "$(heal_field dangling_record)" = 1 ]'
check "N3: ...and the busy gate still ran (busy_skip=1)" '[ "$(beacon_field busy_skip)" = 1 ]'
check "N3: no attempt is recorded" '[ -z "$(state_val heals_total)" ]'

dangle; MOCK_BUSY_DROP_AFTER=1 IDLEWAIT=8 MOCK_DU_CLEARS=1 run_beacon 1 50
check "N3b: a job gap during the wait -> heal runs" heal_ran
unset MOCK_BUSY_DROP_AFTER

dangle; printf 'last_heal=%s\nheals_total=1\n' "$(( $(date +%s) - 60 ))" > "$WORK/heal.state"; run_beacon 0 50
check "N4: cooldown: no second heal within the window" '! heal_ran'
check "N4: ...the record is reported (dangling_record=1) and heals_total carries over" \
  '[ "$(heal_field dangling_record)" = 1 ] && [ "$(heal_field heals_total)" = 1 ]'
check "N4: ...and the sweep runs" swept

dangle; printf 'last_heal=%s\nheals_total=1\n' "$(( $(date +%s) - 21601 ))" > "$WORK/heal.state"; MOCK_DU_CLEARS=1 run_beacon 0 50
check "N5: once the cooldown has passed, a heal runs again" heal_ran
check "N5: heals_total=2" '[ "$(heal_field heals_total)" = 2 ]'

# A record that is still listed after a FULL heal is not retried: the same steps would fail the same
# way, and each attempt costs the runner its warm images and cache.
dangle; printf 'last_heal=%s\nheals_total=1\nfailed_record=%s\n' "$(( $(date +%s) - 99999 ))" "$Y" > "$WORK/heal.state"; run_beacon 0 50
check "N5b: a record an earlier heal left in place is not healed again, cooldown or not" '! heal_ran'
check "N5b: ...it stays on the alert (dangling_record=1) and the sweep runs" '[ "$(heal_field dangling_record)" = 1 ] && swept'

# Read failures are UNKNOWN: no heal, and the beacon keeps its last value instead of reading "clean".
dangle; printf 'dangling=1\n' > "$WORK/heal.state"; MOCK_DU_FAIL=1 run_beacon 0 50
check "N6: BuildKit's record list unreadable -> no heal" '! heal_ran'
check "N6: ...the last known dangling_record=1 is kept, not cleared" '[ "$(heal_field dangling_record)" = 1 ]'
check "N6: ...and the sweep runs" swept

dangle; printf 'dangling=1\n' > "$WORK/heal.state"; MOCK_JOURNAL_FAIL=1 run_beacon 0 50
check "N6b: docker journal unreadable -> no heal, last dangling_record=1 kept, sweep runs" \
  '! heal_ran && [ "$(heal_field dangling_record)" = 1 ] && swept'

# Disabling must also retract an earlier positive beacon, or node_exporter keeps serving the stale 1.
dangle; printf 'gitea_runner_buildkit_dangling_record 1\n' > "$BEACONDIR/gitea_runner_buildkit_heal.prom"; HEALON=0 run_beacon 0 50
check "N7: HEAL_DANGLING=0 -> no heal" '! heal_ran'
check "N7: ...an existing heal beacon is removed" '[ ! -e "$BEACONDIR/gitea_runner_buildkit_heal.prom" ]'
check "N7: ...and the sweep runs" swept

dangle; MOCK_DOCKER_RESTART_RC=1 run_beacon 0 50
check "N8: a failed docker restart still gets the runner running again" \
  'calls_has "systemctl start --no-block gitea-act-runner.service" && [ "$(cat "$WORK/runner.state")" = active ]'
# The step believed to release the record never happened, so this is NOT a record that survived a
# heal: no builder prune, no failed mark, and the cooldown (not a permanent block) governs the retry.
check "N8: ...no builder prune and NOT marked failed (retried after the cooldown)" \
  '! grep -qE "docker builder prune -af *$" "$CALLS" && [ -z "$(state_val "failed_$Y")" ]'
check "N8: the record stays reported and the attempt counts" \
  '[ "$(heal_field dangling_record)" = 1 ] && [ "$(heal_field heals_total)" = 1 ] && [ -n "$(state_val last_heal)" ]'
check "N8: runner_held is released once the runner is seen active" '[ "$(heal_field runner_held)" = 0 ]'

# A FULL heal (restart succeeded) that leaves the record listed is the case the failed mark is for.
dangle; run_beacon 0 50
check "N8b: a record still listed after the full heal is marked failed (never retried)" \
  'heal_ran && grep -qE "docker builder prune -af *$" "$CALLS" && [ "$(state_val "failed_$Y")" = 1 ] && [ "$(heal_field dangling_record)" = 1 ]'

# A runner someone else stopped stays stopped: the heal only restarts what it stopped itself.
dangle; MOCK_RUNNER_STATE=inactive MOCK_DU_CLEARS=1 run_beacon 0 50
check "N9: the heal still runs with the runner already stopped" heal_ran
check "N9: ...and an already-stopped runner is neither stopped nor started" \
  '! calls_has "systemctl start" && ! calls_has "systemctl stop gitea" && [ "$(cat "$WORK/runner.state")" = inactive ]'

# A runner in transition gives no admission guarantee either way: wait for the next tick.
dangle; MOCK_RUNNER_STATE=activating run_beacon 0 50
check "N9b: runner 'activating' -> no stop, no heal" '! heal_ran && ! calls_has "systemctl stop"'
check "N9b: ...no attempt recorded, record reported, sweep runs" \
  '[ -z "$(state_val heals_total)" ] && [ "$(heal_field dangling_record)" = 1 ] && swept'

# SIGTERM at TimeoutStartSec: the trap queues the start; the persisted marker covers the rest.
dangle; MOCK_HANG_HEAL=1 TERM_AT_HANG=1 run_beacon 0 50
check "N10: SIGTERM mid-heal still queues the runner's start (trap)" 'calls_has "systemctl start --no-block gitea-act-runner.service"'
check "N10: ...the heal stops there" '! heal_ran'
check "N10: ...and the attempt was already persisted (cooldown holds), runner still marked held" \
  '[ "$(state_val heals_total)" = 1 ] && [ "$(state_val runner_held)" = 1 ]'
KEEP_RUNNER_STATE=1 run_beacon 0 50
check "N10: the next tick releases runner_held and does not heal again (cooldown)" \
  '[ "$(state_val runner_held)" = 0 ] && ! heal_ran'

# The stop is the admission barrier. Not seen stopped = nothing destructive runs.
dangle; MOCK_STOP_FAIL=1 run_beacon 0 50
check "N11: runner still active after the stop -> no image prune, no docker restart" \
  '! heal_ran && ! grep -qE "docker image prune -af *$" "$CALLS"'
check "N11: ...the record stays reported" '[ "$(heal_field dangling_record)" = 1 ]'
check "N11: ...the cooldown is kept (an unstoppable runner is not drained every tick) and runner_held released" \
  '[ -n "$(state_val last_heal)" ] && [ "$(state_val runner_held)" = 0 ]'

# SIGKILL skips every trap: a later invocation must start the runner from the persisted marker alone.
# --recover-runner is what the unit's ExecStopPost runs; it must touch nothing else.
rm -f "$WORK/heal.state" "$JRNL"; printf 'runner_held=1\n' > "$WORK/heal.state"
MOCK_RUNNER_STATE=inactive SCRIPT_ARGS=--recover-runner run_case 0 50
check "N12: --recover-runner starts a runner a killed heal left stopped" 'calls_has "systemctl start --no-block gitea-act-runner.service"'
check "N12: ...and does nothing else (no prune, no sweep)" '! grep -q prune "$CALLS"'
KEEP_RUNNER_STATE=1 run_beacon 0 50
check "N12: the next tick sees the runner active and releases runner_held" \
  '[ "$(state_val runner_held)" = 0 ] && [ "$(heal_field runner_held)" = 0 ] && swept'

# No persisted attempt = no cooldown and no recovery marker, so the heal must not start at all.
dangle; : > "$WORK/notadir"; HEALSTATE="$WORK/notadir/heal.state" run_beacon 0 50
check "N13: state file unwritable -> no runner stop, no heal" '! heal_ran && ! calls_has "systemctl stop"'
check "N13: ...and the sweep runs" swept

# Neighbouring failures that are NOT this one. The pull-lease flake and a plain cancelled finalize both
# name ids, and so does a finalize whose missing snapshot is not the ref being committed; BuildKit lists
# every Y involved, so only the parser can keep them out.
dangle
{
  echo 'level=error msg="failed to commit snapshot extract-844538062-ocr8 sha256:aa: NotFound: lease does not exist: not found"'
  echo 'level=error msg=/moby.buildkit.v1.Control/Solve error="rpc error: code = Canceled desc = failed to commit lxnm33ay9barlzva4hvu72s2b to 92epe5m9nwvsasko5mz3tn8yy during finalize: context canceled"'
  echo "level=error msg=/moby.buildkit.v1.Control/Solve error=\"failed to commit aaaa1111 to $Y during finalize: failed to stat active key during commit: snapshot bbbb2222 does not exist: not found\""
} > "$JRNL"
du_lists 92epe5m9nwvsasko5mz3tn8yy "$Y"
run_beacon 0 50
check "N14: other 'not found' / finalize errors do not match the signature" '! heal_ran'
check "N14: ...the beacon says clean and the sweep runs" '[ "$(heal_field dangling_record)" = 0 ] && swept'

# A production-size listing with Y FIRST (ci-runner-9 lists 865 records). `printf | grep -q` under
# pipefail could SIGPIPE the writer here and read a listed record as absent (codex round 2).
dangle
{ printf 'ID:           %s\nMutable:      false\n\n' "$Y"; for i in $(seq 1 4000); do printf 'ID:           filler%06d\nMutable:      false\nDescription:  [builder 1/9] RUN true\n\n' "$i"; done; } > "$DU"
MOCK_DU_CLEARS=1 run_beacon 0 50
check "N15: Y at the top of a large record listing is still found -> heal runs" heal_ran

# An earlier heal's recovery still pending: a new heal would read the stopped runner as an operator's
# and overwrite the marker that keeps it being restarted.
dangle; printf 'last_heal=%s\nheals_total=1\nrunner_held=1\n' "$(( $(date +%s) - 99999 ))" > "$WORK/heal.state"
MOCK_RUNNER_STATE=failed MOCK_START_FAIL=1 run_beacon 0 50
check "N16: a pending runner recovery blocks a new heal, cooldown expired or not" '! heal_ran'
check "N16: ...the start is retried and the marker survives (runner_held=1 -> alert)" \
  'calls_has "systemctl start --no-block gitea-act-runner.service" && [ "$(state_val runner_held)" = 1 ] && [ "$(heal_field runner_held)" = 1 ]'

# The peer is re-read before each destructive step: the gap was confirmed before a stop that can drain
# for 10 minutes.
dangle; MOCK_PEER_BUSY_FROM=runnerstop run_beacon 0 50
check "N17: a peer job starting during the stop -> no image prune, no docker restart" \
  '! heal_ran && ! grep -qE "docker image prune -af *$" "$CALLS"'
check "N17: ...and the runner is started again" '[ "$(cat "$WORK/runner.state")" = active ]'
check "N17: ...nothing destructive ran, so the cooldown is given back and runner_held released" \
  '[ "$(state_val last_heal)" = 0 ] && [ "$(state_val heals_total)" = 0 ] && [ "$(state_val runner_held)" = 0 ]'

dangle; MOCK_PEER_BUSY_FROM=image run_beacon 0 50
check "N18: a peer job starting during the image prune -> no docker restart" '! heal_ran && grep -qE "docker image prune -af *$" "$CALLS"'
check "N18: ...and the runner is started again" '[ "$(cat "$WORK/runner.state")" = active ]'
check "N18: ...the image prune ran, so the cooldown is kept; runner_held released" \
  '[ -n "$(state_val last_heal)" ] && [ "$(state_val runner_held)" = 0 ]'

# state_set must not report success when the final rename fails (its temp file was complete).
dangle; MOCK_MV_FAIL=1 run_beacon 0 50
check "N19: the state file cannot be replaced -> no runner stop, no heal" '! heal_ran && ! calls_has "systemctl stop"'
check "N19: ...and the sweep runs" swept

dangle; MOCK_PEER_BUSY_FROM=dockerrestart run_beacon 0 50
check "N20: a peer job starting during the docker restart -> no builder prune" \
  'heal_ran && ! grep -qE "docker builder prune -af *$" "$CALLS"'
check "N20: ...and the runner is started again" '[ "$(cat "$WORK/runner.state")" = active ]'

dangle; printf 'dangling=1\n' > "$WORK/heal.state"; MOCK_SORT_FAIL=1 run_beacon 0 50
check "N21: a failed journal parse is unknown: no heal, last dangling_record=1 kept, sweep runs" \
  '! heal_ran && [ "$(heal_field dangling_record)" = 1 ] && swept'

# A failed record must not shadow a second live record behind it (reviewer-claude on #1142). The pairs
# sort by Y, so the failed Y below comes FIRST; only skipping it reaches the healable Y2.
X2=xx9missingsnapshot000000; Y2=zz9healablerecord0000000
two_dangle() { # the journal names (X, Y) and (X2, Y2); BuildKit lists both
  dangle
  printf '%s\n' "$FINALIZE_LINE" "level=error msg=/moby.buildkit.v1.Control/Solve error=\"failed to commit $X2 to $Y2 during finalize: failed to stat active key during commit: snapshot $X2 does not exist: not found\"" > "$JRNL"
  du_lists "$Y" "$Y2"
}
two_dangle; printf 'last_heal=%s\nheals_total=1\nfailed_%s=1\n' "$(( $(date +%s) - 99999 ))" "$Y" > "$WORK/heal.state"
MOCK_DU_CLEARS=1 run_beacon 0 50
healed_record() { grep -q "heal: dangling BuildKit record $1 (snapshot" "$WORK/logger.log"; }
check "N22: a failed record listed first does not stop the heal of another live record" \
  'heal_ran && healed_record "$Y2" && ! healed_record "$Y"'
check "N22: ...the failed record keeps the alert up for this tick and stays marked" \
  '[ "$(heal_field dangling_record)" = 1 ] && [ "$(state_val "failed_$Y")" = 1 ] && [ "$(heal_field heals_total)" = 2 ]'

# The first release kept ONE failed record under the key failed_record; it is still honoured.
two_dangle; printf 'last_heal=%s\nheals_total=1\nfailed_record=%s\n' "$(( $(date +%s) - 99999 ))" "$Y" > "$WORK/heal.state"
MOCK_DU_CLEARS=1 run_beacon 0 50
check "N22b: a legacy failed_record is still skipped, and the other record is healed" \
  'healed_record "$Y2" && ! healed_record "$Y"'

# Failed marks are a SET: a second record whose heal fails must not un-fail the first. With one slot
# the two would take turns being retried, every cooldown, forever.
two_dangle; printf 'last_heal=%s\nheals_total=2\nfailed_%s=1\nfailed_%s=1\n' "$(( $(date +%s) - 99999 ))" "$Y" "$Y2" > "$WORK/heal.state"
run_beacon 0 50
check "N22c: every record a full heal left in place is skipped -> no heal, alert up, sweep runs" \
  '! heal_ran && [ "$(heal_field dangling_record)" = 1 ] && swept'
two_dangle; printf 'last_heal=%s\nheals_total=1\nfailed_%s=1\n' "$(( $(date +%s) - 99999 ))" "$Y" > "$WORK/heal.state"
run_beacon 0 50
check "N22d: a second record whose full heal fails is marked too, and the first stays marked" \
  'heal_ran && [ "$(state_val "failed_$Y")" = 1 ] && [ "$(state_val "failed_$Y2")" = 1 ]'
unset MOCK_JOURNAL MOCK_DU

echo "[Q] the gap wait is ONE wall-clock budget per run"
# The busy-gate loop counted IDLE_CONFIRM_POLLS-1 confirm sleeps on every BUSY iteration, although a
# busy read returns at once and sleeps nothing, so the 600s budget expired after ~200s of real waiting
# (codex, reviewing #1142). Both waits now go through wait_for_gap, whose deadline is set once per run:
# the busy gate gets its full budget, and a run whose heal already spent it does not wait a second time
# (the unit's TimeoutStartSec is sized for one wait). Timing bounds are generous on purpose.
t0=$(date +%s); IDLEWAIT=6 run_beacon 1 85; el=$(( $(date +%s) - t0 ))
check "Q1: busy at pressure -> the busy gate waits its whole budget on the wall clock (${el}s for 6s)" '[ "$el" -ge 5 ]'
check "Q1: ...then defers as before (pressure_defer=1)" '[ "$(beacon_field pressure_defer)" = 1 ]'

dangle; t0=$(date +%s); MOCK_JOURNAL="$JRNL" MOCK_DU="$DU" IDLEWAIT=5 run_beacon 1 85; el=$(( $(date +%s) - t0 ))
check "Q2: heal and busy gate share ONE budget: a busy run waits once, not twice (${el}s for 5s)" '[ "$el" -ge 4 ] && [ "$el" -lt 9 ]'
check "Q2: ...the record stays reported and the busy gate still defers" \
  '[ "$(heal_field dangling_record)" = 1 ] && [ "$(beacon_field pressure_defer)" = 1 ]'

# No read may START after the budget is spent (codex on #1151): a confirm read run after the deadline
# would sleep its confirm polls and could report a gap past the budget. IDLE_WAIT_SEC=0 is the sharpest
# form: the busy gate's budget is spent before it begins, so it must read nothing and defer — what the
# old loop did, since it never iterated at 0. Busy at the gate, idle on every later read: one read
# would find the gap and sweep, so only the deadline-first check keeps this a deferral.
MOCK_BUSY_DROP_AFTER=1 IDLEWAIT=0 run_beacon 1 85
check "Q3: budget spent (IDLE_WAIT_SEC=0) -> no read after the deadline, the busy gate defers" \
  '! swept && [ "$(beacon_field pressure_defer)" = 1 ]'
unset MOCK_BUSY_DROP_AFTER

echo "[S] pinned build cache: cap prunes that free nothing count up, and HEAL_STUCK_TICKS of them heal"
# 2026-10-26: ci-runner-3/-4/-10 held 63.6/46/29 GB of build cache with EVERY record "in use" (0 B
# reclaimable), so the 3b cap prune ran 436 times in 7 days on ci-runner-3 and freed nothing, and with no
# journal signature the section 0 heal never fired. The hand repair (image prune -af, restart dockerd,
# builder prune -af) cleared it. Here MOCK_CACHE stays the size after the prune unless MOCK_CACHE_AFTER
# says otherwise, which is exactly the pinned case.
pinned() { rm -f "$WORK/heal.state" "$BEACONDIR/gitea_runner_buildkit_heal.prom"; }
pinned; MOCK_CACHE=46 run_beacon 0 85
check "S1: a cap prune that leaves the cache over cap counts one (cap_stuck=1)" \
  'calls_has "docker builder prune -af" && [ "$(state_val cap_stuck)" = 1 ]'
check "S1: ...and does not heal yet" '! heal_ran'
MOCK_CACHE=46 KEEP_RUNNER_STATE=1 run_beacon 0 85; MOCK_CACHE=46 KEEP_RUNNER_STATE=1 run_beacon 0 85
check "S2: three pinned cap prunes in a row -> cap_stuck=3, still no heal" '[ "$(state_val cap_stuck)" = 3 ] && ! heal_ran'
MOCK_CACHE=46 MOCK_CACHE_AFTER=1 KEEP_RUNNER_STATE=1 run_beacon 0 85
in_order "S3: the next tick heals in the record heal's order" \
  "systemctl stop gitea-act-runner.service" "docker image prune -af" "systemctl restart docker.service" \
  "docker builder prune -af" "systemctl start --no-block gitea-act-runner.service"
check "S3: ...counts from zero again, records the attempt, releases the runner" \
  '[ "$(state_val cap_stuck)" = 0 ] && [ "$(state_val heals_total)" = 1 ] && [ "$(state_val runner_held)" = 0 ]'
check "S3: ...the sweep waits for the next tick and the runner runs again" \
  '! swept && [ "$(cat "$WORK/runner.state")" = active ]'
check "S3: ...and no record was marked failed (a pinned-cache heal has no record)" '! grep -q "^failed_" "$WORK/heal.state"'
check "S3: ...a heal that got the cache under the cap is not a failed one (beacon pinned_cache_failed=0)" \
  '[ "$(state_val stuck_failed)" = 0 ] && [ "$(heal_field pinned_cache_failed)" = 0 ]'

pinned; printf 'cap_stuck=2\n' > "$WORK/heal.state"; MOCK_CACHE=46 MOCK_CACHE_AFTER=5 run_beacon 0 85
check "S4: a cap prune that gets the cache under cap resets the count (the after-prune path)" \
  'calls_has "docker builder prune -af" && [ "$(state_val cap_stuck)" = 0 ] && ! heal_ran'
pinned; printf 'cap_stuck=2\n' > "$WORK/heal.state"; MOCK_CACHE=12 run_beacon 0 85
check "S5: a cache already under cap resets the count, with no prune" \
  '[ "$(state_val cap_stuck)" = 0 ] && ! calls_has "docker builder prune -af"'
pinned; printf 'cap_stuck=2\n' > "$WORK/heal.state"; MOCK_CACHE=46 MOCK_CACHE_AFTER=0 run_beacon 0 85
check "S6: a size unreadable after the prune counts nothing either way" '[ "$(state_val cap_stuck)" = 2 ]'

pinned; printf 'cap_stuck=3\nlast_heal=%s\nheals_total=1\n' "$(( $(date +%s) - 60 ))" > "$WORK/heal.state"; MOCK_CACHE=46 run_beacon 0 85
check "S7: the heal cooldown holds for the pinned cache too -> no heal, the sweep runs" '! heal_ran && swept'
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; IDLEWAIT=2 MOCK_CACHE=46 run_beacon 1 85
check "S8: no job gap -> no heal and no runner stop" '! heal_ran && ! calls_has "systemctl stop"'
pinned; printf 'cap_stuck=9\n' > "$WORK/heal.state"; STUCKTICKS=0 MOCK_CACHE=46 run_beacon 0 85
check "S9: HEAL_STUCK_TICKS=0 disables it" '! heal_ran && swept'
pinned; printf 'cap_stuck=9\n' > "$WORK/heal.state"; HEALON=0 MOCK_CACHE=46 run_beacon 0 85
check "S10: HEAL_DANGLING=0 disables it too (it is the same heal)" '! heal_ran && swept'
# A count at the threshold is HISTORY: the heal re-reads disk and cache first (review of #1426), since
# the count's resets only run behind 3b's pressure gate.
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; MOCK_CACHE=12 run_beacon 0 85
check "S11: count at threshold but the cache is under the cap now -> no heal, count reset" \
  '! heal_ran && [ "$(state_val cap_stuck)" = 0 ] && swept'
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; MOCK_CACHE=46 run_beacon 0 50
check "S12: count at threshold but the disk is below pressure -> no heal, count kept" \
  '! heal_ran && [ "$(state_val cap_stuck)" = 3 ] && swept'
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; CACHECAP=0 MOCK_CACHE=46 run_beacon 0 85
check "S13: count at threshold but the cap is disabled -> no heal" '! heal_ran && swept'
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; MOCK_CACHE=0 run_beacon 0 85
check "S14: count at threshold but the size is unreadable -> no heal, count kept" \
  '! heal_ran && [ "$(state_val cap_stuck)" = 3 ] && swept'
# A heal that leaves the cache over the cap is TERMINAL, as failed_<Y> is for a record (review of
# #1426, round 2): otherwise 3b counts back up and dockerd restarts every cooldown, forever.
pinned; printf 'cap_stuck=3\n' > "$WORK/heal.state"; MOCK_CACHE=46 run_beacon 0 85
check "S15: a full heal that leaves the cache over the cap marks stuck_failed=1 (beacon pinned_cache_failed=1)" \
  'heal_ran && [ "$(state_val stuck_failed)" = 1 ] && [ "$(state_val cap_stuck)" = 0 ] && [ "$(heal_field pinned_cache_failed)" = 1 ]'
printf 'cap_stuck=3\nstuck_failed=1\nlast_heal=%s\nheals_total=1\n' "$(( $(date +%s) - 99999 ))" > "$WORK/heal.state"
MOCK_CACHE=46 run_beacon 0 85
check "S15b: ...and is not healed again after the cooldown, while it stays on the beacon; the sweep runs" \
  '! heal_ran && [ "$(heal_field pinned_cache_failed)" = 1 ] && swept'
pinned; printf 'cap_stuck=2\nstuck_failed=1\n' > "$WORK/heal.state"; MOCK_CACHE=12 run_beacon 0 85
check "S16: a cache seen under the cap clears stuck_failed (and the count)" \
  '[ "$(state_val stuck_failed)" = 0 ] && [ "$(state_val cap_stuck)" = 0 ]'
# ...also BELOW pressure (round 3): a hand repair empties the cache and drops the disk, and neither 3b
# nor the threshold path runs then.
pinned; printf 'stuck_failed=1\n' > "$WORK/heal.state"; MOCK_CACHE=12 run_beacon 0 50
check "S17: below pressure, a cache under the cap still clears stuck_failed, on the same tick's beacon" \
  '[ "$(state_val stuck_failed)" = 0 ] && [ "$(heal_field pinned_cache_failed)" = 0 ] && ! heal_ran'
pinned; printf 'stuck_failed=1\n' > "$WORK/heal.state"; MOCK_CACHE=46 run_beacon 0 50
check "S17b: below pressure, a cache still over the cap keeps it" \
  '[ "$(state_val stuck_failed)" = 1 ] && [ "$(heal_field pinned_cache_failed)" = 1 ] && ! heal_ran'
pinned

echo "[M] the script's built-in defaults must equal the role defaults that actually ship"
# Every case above runs with GITEA_CLEANUP_ENV_FILE=/nonexistent, so the ${VAR:-default} fallbacks in
# the script ARE the values this suite exercises. In production the env file always exists, rendered
# from defaults/main.yml. When the two disagree the suite is green about values no runner uses and the
# deployed ones are covered by nothing — which is exactly what had happened: the script said 48h/80
# while every runner ran 24h/75, so [A]/[I1]/[J6] asserted a retention window that has never shipped.
#
# The knob -> var mapping is DERIVED FROM THE TEMPLATE rather than restated here, so a knob added later
# is checked automatically instead of needing a hand-kept list updated — a hand-kept list is precisely
# how the drift got in.
#
# NOTHING IS SKIPPED. The first draft skipped any template line carrying a Jinja filter, which quietly
# excluded BEACON (`| bool | ternary('1','0')`) from the only section that exists to catch drift — a
# false PASS in the guard against false PASSes (codex cross-review of #320). A filter this section
# cannot evaluate is now a FAILURE telling you to teach it that filter, not a silent pass.
# The env file's own path is checked separately after the loop: it is the one knob that cannot appear
# inside the file it names, so no template-derived mapping can ever see it.
DEFAULTS_YML="$HERE/../defaults/main.yml"
ENV_TMPL="$HERE/../templates/gitea-runner-cleanup.env.j2"

# Value of an ansible var from the flat defaults file. The parser understands bare scalars (with an
# optional trailing ` # comment`), single-quoted and double-quoted scalars. Only bare and double-quoted
# occur among the mapped vars today — the single-quote branch is there so adding one is not a trap, not
# because one exists. Double-quoted YAML turns `\\` into one literal backslash, which is why
# peer_job_process_re is written "Runner\\.Worker" and must compare as Runner\.Worker.
# A shape the parser does NOT model (a `|`/`>` block scalar, say) yields a value that cannot match the
# script fallback, so it surfaces as a loud mismatch rather than a false pass.
role_def_count() { grep -c -E "^$1:[[:space:]]" "$DEFAULTS_YML"; }
role_default() {
  local line v
  line="$(grep -m1 -E "^$1:[[:space:]]" "$DEFAULTS_YML")" || return 1
  v="${line#*:}"; v="${v#"${v%%[![:space:]]*}"}"
  case "$v" in
    '"'*) v="${v#\"}"; v="${v%%\"*}"; printf '%s' "$v" | sed 's/\\\\/\\/g' ;;
    "'"*) v="${v#\'}"; v="${v%%\'*}"; printf '%s' "$v" ;;
    *)    v="${v%%[[:space:]]#*}"; v="${v%"${v##*[![:space:]]}"}"; printf '%s' "$v" ;;
  esac
}
# The `${NAME:-default}` fallback the script uses for that env knob.
script_default() { sed -n "s/.*\${$1:-\([^}]*\)}.*/\1/p" "$SCRIPT" | head -1; }

# THE PARSER REFUSES TO GUESS. Every template shape below is either one [M] fully models, or a
# FAILURE naming what to teach it. That is not pedantry: the first two drafts each shipped a false
# PASS (a filtered line skipped outright; then a regex loose enough to accept `{{ a }}-{{ b }}` and
# silently compare against `b`). In a section whose entire job is catching drift, "parsed something
# plausible" is the dangerous outcome — a loud "I cannot evaluate this" costs one edit, a false PASS
# costs the next drift going unnoticed for as long as the last one did.
checked=0
while IFS= read -r ln; do
  ln="${ln#"${ln%%[![:space:]]*}"}" # leading whitespace is legal in a sourced env file; strip it so
  #                                   an indented knob cannot slip past BOTH the loop and tmpl_knobs
  case "$ln" in \#* | '') continue ;; esac
  env_name="$(printf '%s' "$ln" | sed -n 's/^\([A-Z][A-Z0-9_]*\)=.*/\1/p')"
  [ -n "$env_name" ] || continue
  checked=$((checked + 1))

  # The value must be EXACTLY one `{{ ... }}`, optionally wrapped in double quotes. Concatenation
  # (`{{ a }}-{{ b }}`), two expressions, or a literal are all rejected rather than approximated.
  raw="${ln#*=}"
  val="$raw"
  case "$val" in '"'*'"') val="${val#\"}"; val="${val%\"}" ;; esac
  inner=""
  case "$val" in
    '{{'*'}}') inner="${val#\{\{}"; inner="${inner%\}\}}" ;;
  esac
  case "$inner" in *'{{'* | *'}}'* | '') inner="" ;; esac
  if [ -z "$inner" ]; then
    bad "M: $env_name renders '$raw', which [M] does not model — it expects exactly one {{ ... }}"
    continue
  fi
  expr_norm="$(printf '%s' "$inner" | tr -s '[:space:]' ' ')"
  expr_norm="${expr_norm# }"; expr_norm="${expr_norm% }"

  # A knob the template sets but the script never reads is silently inert — worth catching on its own.
  if ! grep -qF "\${$env_name:-" "$SCRIPT"; then
    bad "M: $env_name is rendered into the env file but the script never reads it"
    continue
  fi

  # Split into the variable and, if present, the filter chain — which must be the ONE chain [M] can
  # evaluate, spelled out in full. Matching a bare `ternary(...)` anywhere in the line (the previous
  # attempt) would have accepted `foo | upper | ternary('1','0')` and evaluated it as if the filters
  # before the ternary did not exist.
  tern=""
  case "$expr_norm" in
    *'|'*)
      var_name="${expr_norm%% *}"
      tern="$(printf '%s' "$expr_norm" | sed -n "s/^[a-z0-9_]* | bool | ternary('\([^']*\)', *'\([^']*\)')$/\1 \2/p")"
      if [ -z "$tern" ]; then
        bad "M: $env_name goes through a filter chain [M] cannot evaluate ({{ $expr_norm }}) — teach it that chain rather than leaving the knob unchecked"
        continue
      fi ;;
    *) var_name="$expr_norm" ;;
  esac
  case "$var_name" in '' | *[!a-z0-9_]*) bad "M: $env_name -> '$var_name' is not a plain variable name"; continue ;; esac

  n="$(role_def_count "$var_name")"
  if [ "$n" -ne 1 ]; then
    # 0 = the template references a var with no default; >1 = a duplicate key, where YAML's last-wins
    # and this parser's first-wins disagree and the comparison would be against a value that never ships.
    bad "M: $env_name -> $var_name is defined $n times in defaults/main.yml (want exactly 1)"
    continue
  fi
  rv="$(role_default "$var_name")"

  if [ -n "$tern" ]; then
    # Ansible's `bool` filter accepts more spellings than the obvious two, and case-insensitively, so
    # compare lowercased. A value that is not clearly boolean is a FAILURE, not a silent fall to the
    # false branch — guessing here would invert the expected value and report a PASS for the wrong arm.
    case "$(printf '%s' "$rv" | tr 'A-Z' 'a-z')" in
      true | yes | 'on' | y | 1) rv="${tern%% *}" ;;
      false | no | 'off' | n | 0) rv="${tern##* }" ;;
      *) bad "M: $env_name -> $var_name is '$rv', which ansible's bool filter does not clearly resolve — [M] will not guess which ternary arm ships"; continue ;;
    esac
  fi

  sv="$(script_default "$env_name")"
  if [ "$rv" = "$sv" ]; then
    ok "M: $env_name default agrees with $var_name ($sv)"
  else
    bad "M: $env_name DRIFT — script default '$sv' but the role ships '$rv' (from $var_name)"
  fi
done < "$ENV_TMPL"

# The loop cannot catch a missing env line.
if grep -qxF 'GITEA_CLEANUP_IDLE_UNTIL_SEC={{ gitea_runner_cleanup_idle_until_sec }}' "$ENV_TMPL" \
   && [ "$(role_default gitea_runner_cleanup_idle_until_sec)" = 7200 ] && [ "$(script_default GITEA_CLEANUP_IDLE_UNTIL_SEC)" = 7200 ]; then
  ok "M: the idle image window ships as 7200 seconds through the env template"
else bad "M: missing or incorrect 7200-second idle image window mapping"; fi

# Two independent floors, because "how many were checked" is the number this section can be silently
# wrong about. The equality catches a knob being SKIPPED (what the Jinja-filter `continue` used to do
# to BEACON); the >=15 catches the mapping matching nothing at all after a template reformat, which the
# equality alone would call a pass with both sides at zero — the same silent-all-clear shape as the
# byte caps #314 removed. Both tolerate leading whitespace, exactly as the loop above does, so the two
# counts cannot disagree about what a knob line is.
tmpl_knobs="$(grep -c -E '^[[:space:]]*[A-Z][A-Z0-9_]*=' "$ENV_TMPL")"
if [ "$checked" -eq "$tmpl_knobs" ] && [ "$checked" -ge 15 ]; then
  ok "M: every one of the $checked knobs the template renders was checked (none skipped)"
else
  bad "M: checked $checked of $tmpl_knobs knob(s) in $ENV_TMPL — one was skipped, or the mapping stopped matching"
fi

# The env file's own PATH is the one knob that cannot possibly appear in the env file, so the loop
# above is structurally blind to it — and it is the most consequential drift of all: point the role at
# a new path without updating the script's fallback and the script reads a file ansible no longer
# writes, silently reverting EVERY knob to its built-in default while every other check here still
# passes. Checked explicitly for that reason.
role_envfile="$(role_default gitea_runner_cleanup_env)"
script_envfile="$(script_default GITEA_CLEANUP_ENV_FILE)"
if [ -n "$role_envfile" ] && [ "$role_envfile" = "$script_envfile" ]; then
  ok "M: the env file's own path agrees ($script_envfile)"
else
  bad "M: env-file path DRIFT — the script reads '$script_envfile' but the role writes '$role_envfile'; every knob would silently fall back to its built-in default"
fi

echo "[R] a non-empty purge queue makes the cleanup RESTART act_runner in a confirmed idle gap (never purge itself)"
QUEUEFILE="$WORK/purge.queue"
echo "uv AAAAAAAAAAAAAAAAAAAA" > "$QUEUEFILE"
rm -f "$WORK/purge.stamp"; QUEUEFILE="$QUEUEFILE" run_case 0 50
assert_has "systemctl restart --no-block gitea-act-runner.service" "R1: idle + queue -> act_runner restart queued (its ExecStartPre purges)"
if grep -q 'cacheverify' "$CALLS"; then bad "R1: the cleanup must never run the applier itself"; else ok "R1: the cleanup never purges itself"; fi
QUEUEFILE="$QUEUEFILE" run_case 0 50
if grep -q 'restart --no-block gitea-act-runner' "$CALLS"; then bad "R2: a second restart within 6h"; else ok "R2: restart rate-limited to one per 6h"; fi
rm -f "$WORK/purge.stamp"; QUEUEFILE="$QUEUEFILE" run_case 1 50
if grep -q 'restart --no-block gitea-act-runner' "$CALLS"; then bad "R3: busy must not restart"; else ok "R3: busy -> deferred, no restart"; fi
: > "$QUEUEFILE"; rm -f "$WORK/purge.stamp"; QUEUEFILE="$QUEUEFILE" run_case 0 50
if grep -q 'restart --no-block gitea-act-runner' "$CALLS"; then bad "R4: an empty queue must not restart"; else ok "R4: empty queue -> nothing"; fi
# A queue the applier would refuse (here a symlink; in life a root-owned file) must not restart act_runner
# every 6h for nothing.
echo "uv AAAAAAAAAAAAAAAAAAAA" > "$WORK/real.queue"; rm -f "$QUEUEFILE"; ln -s "$WORK/real.queue" "$QUEUEFILE"
rm -f "$WORK/purge.stamp"; QUEUEFILE="$QUEUEFILE" run_case 0 50
if grep -q 'restart --no-block gitea-act-runner' "$CALLS"; then bad "R5: a refused (symlinked) queue must not restart"; else ok "R5: a queue the applier would refuse -> no restart"; fi
rm -f "$QUEUEFILE" "$WORK/real.queue"
echo "uv AAAAAAAAAAAAAAAAAAAA" > "$QUEUEFILE"; rm -f "$WORK/purge.stamp"
MOCK_RUNNER_STATE=inactive QUEUEFILE="$QUEUEFILE" run_case 0 50
if grep -q 'restart --no-block gitea-act-runner' "$CALLS"; then bad "R6: a STOPPED runner must not be started for a purge"; else ok "R6: a stopped (quarantined) runner is never started for a purge"; fi
rm -f "$QUEUEFILE"
unset QUEUEFILE

echo "[T] Cargo target sweep (section 6): stale files in Cargo target dirs only, under pressure, runner held"
# A job that keeps CARGO_TARGET_DIR in the runner's home (workbricks, 61-84 GB per runner on 2026-11-08) is
# never pruned by anything docker-side. Section 6 deletes files no build has READ for the keep window, only
# in dirs with a .rustc_info.json at the root (Cargo writes one into every target dir it uses; CACHEDIR.TAG
# is not required), only on an atime-keeping mount, and only with the runner stopped.
TR="$WORK/troot"
mb() { mkdir -p "$(dirname "$1")"; head -c $(( ${2:-2} * 1048576 )) /dev/zero > "$1"; }
age() { touch -a -d "$2" "$1"; } # atime only: what the sweep reads
mk_targets() {
  rm -rf "$TR"; rm -f "$WORK/age.stamp"
  local t="$TR/repo-ci/pull_request/target"
  mb "$t/CACHEDIR.TAG" 0; echo '{}' > "$t/.rustc_info.json"; age "$t/CACHEDIR.TAG" '30 days ago'
  mb "$t/debug/deps/libold-1.rlib"; age "$t/debug/deps/libold-1.rlib" '5 days ago'
  ln "$t/debug/deps/libold-1.rlib" "$t/debug/libold.rlib" # Cargo's uplifted copy: one inode, two names
  # a target dir a job made with `mkdir -p` before cargo ran: no CACHEDIR.TAG, still a Cargo target dir
  local v="$TR/repo-ci/pull_request/target-verify"
  mkdir -p "$v"; echo '{}' > "$v/.rustc_info.json"; age "$v/.rustc_info.json" '30 days ago'
  mb "$v/debug/deps/libv-9.rlib"; age "$v/debug/deps/libv-9.rlib" '5 days ago'
  mb "$t/debug/deps/libfresh-2.rlib"
  mb "$t/debug/deps/libday-3.rlib"; age "$t/debug/deps/libday-3.rlib" '30 hours ago'
  mb "$t/debug/deps/libhalf-4.rlib"; age "$t/debug/deps/libhalf-4.rlib" '10 hours ago'
  mkdir -p "$t/debug/emptyold" "$t/debug/emptynew"; touch -d '5 days ago' "$t/debug/emptyold"
  # uv writes a CACHEDIR.TAG too: no .rustc_info.json, so never a target dir
  mb "$TR/uv/CACHEDIR.TAG" 0; mb "$TR/uv/archive-v0/old.whl"; age "$TR/uv/archive-v0/old.whl" '9 days ago'
  # a toolchain tree with no tag at all
  mb "$TR/repo-ci/pull_request/rustup/toolchains/x/lib/old.so"; age "$TR/repo-ci/pull_request/rustup/toolchains/x/lib/old.so" '9 days ago'
  # a target dir deeper than TARGET_MAXDEPTH (4 below the root)
  local deep="$TR/a/b/c/d/target"
  mb "$deep/CACHEDIR.TAG" 0; echo '{}' > "$deep/.rustc_info.json"; mb "$deep/debug/old.rlib"; age "$deep/debug/old.rlib" '9 days ago'
}
T="$TR/repo-ci/pull_request/target"
gone() { [ ! -e "$1" ] && ok "$2" || bad "$2"; }
kept() { [ -e "$1" ] && ok "$2" || bad "$2"; }

# T1: idle + pressure: the stale files go, everything else stays, and the runner is stopped and started.
mk_targets; TROOTS="$TR" TMINFREE=1 run_case 0 85
gone "$T/debug/deps/libold-1.rlib" "T1: a file unread for 5 days is deleted"
kept "$T/debug/deps/libfresh-2.rlib" "T1: a fresh file is kept"
kept "$T/debug/deps/libday-3.rlib" "T1: a file unread for 30h is kept at pressure (72h window)"
kept "$T/CACHEDIR.TAG" "T1: CACHEDIR.TAG is kept although its atime is 30 days old"
gone "$T/debug/libold.rlib" "T1: ...and its hard-linked uplifted copy with it"
gone "$TR/repo-ci/pull_request/target-verify/debug/deps/libv-9.rlib" "T1: a target dir with no CACHEDIR.TAG (made by mkdir -p) is swept"
kept "$TR/repo-ci/pull_request/target-verify/.rustc_info.json" "T1: .rustc_info.json is kept although its atime is 30 days old"
kept "$TR/uv/archive-v0/old.whl" "T1: a CACHEDIR.TAG dir without .rustc_info.json (uv) is untouched"
kept "$TR/repo-ci/pull_request/rustup/toolchains/x/lib/old.so" "T1: a toolchain tree is untouched"
kept "$TR/a/b/c/d/target/debug/old.rlib" "T1: a target dir deeper than TARGET_MAXDEPTH is untouched"
gone "$T/debug/emptyold" "T1: an empty dir older than the window is removed"
kept "$T/debug/emptynew" "T1: a fresh empty dir is kept"
assert_has "systemctl stop gitea-act-runner" "T1: the runner is stopped before anything is deleted"
assert_has "systemctl start" "T1: ...and started again"
[ "$(cat "$WORK/runner.state")" = active ] && ok "T1: the runner ends active" || bad "T1: the runner ends active (got $(cat "$WORK/runner.state"))"
[ "$(sed -n 's/^runner_held=//p' "$WORK/heal.state" | tail -1)" = 0 ] && ok "T1: runner_held is released" || bad "T1: runner_held is released"

# T2: below pressure: nothing is read for deletion, the runner is not touched.
mk_targets; TROOTS="$TR" TMINFREE=1 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T2: below pressure nothing is deleted"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T2: below pressure the runner must not be stopped"; else ok "T2: below pressure the runner is not stopped"; fi

# T3: critical + idle: the window narrows to 24h, so the 30h file goes too; the 10h one stays.
mk_targets; TROOTS="$TR" TMINFREE=1 run_case 0 95
gone "$T/debug/deps/libday-3.rlib" "T3: at critical a file unread for 30h is deleted (24h window)"
kept "$T/debug/deps/libhalf-4.rlib" "T3: at critical a file unread for 10h is kept"

# T4: the mid-job critical path (busy, no gap) never runs the sweep.
mk_targets; TROOTS="$TR" TMINFREE=1 run_case 1 95
kept "$T/debug/deps/libold-1.rlib" "T4: the mid-job path never deletes Cargo targets"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T4: the mid-job path must not stop the runner"; else ok "T4: the mid-job path does not stop the runner"; fi

# T5: less to gain than TARGET_MIN_FREE_MB: the runner is not held for it.
mk_targets; TROOTS="$TR" TMINFREE=1024 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T5: under TARGET_MIN_FREE_MB nothing is deleted"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T5: under TARGET_MIN_FREE_MB the runner must not be stopped"; else ok "T5: under TARGET_MIN_FREE_MB the runner is not stopped"; fi

# T6: the stop does not take: nothing is deleted.
mk_targets; MOCK_STOP_FAIL=1 TROOTS="$TR" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T6: a runner that did not stop -> nothing deleted"

# T7: a runner an operator stopped is swept and left stopped.
mk_targets; MOCK_RUNNER_STATE=inactive TROOTS="$TR" TMINFREE=1 run_case 0 85
gone "$T/debug/deps/libold-1.rlib" "T7: an operator-stopped runner is swept"
if grep -q "start gitea-act-runner" "$CALLS"; then bad "T7: an operator-stopped runner must not be started"; else ok "T7: an operator-stopped runner is left stopped"; fi

# T8: an earlier recovery still pending (runner_held=1): not this tick.
mk_targets; echo "runner_held=1" > "$WORK/heal.state"; MOCK_RUNNER_STATE=activating TROOTS="$TR" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T8: a pending runner recovery -> nothing deleted"
rm -f "$WORK/heal.state"

# T9: a keep window below the 24h atime granularity is clamped up to 24h.
mk_targets; TKEEP=6 TROOTS="$TR" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libhalf-4.rlib" "T9: TARGET_KEEP_H=6 is clamped to 24h (a 10h file stays)"
gone "$T/debug/deps/libday-3.rlib" "T9: ...and the 30h file goes"

# T10: TARGET_KEEP_H=0 disables the sweep; a bad root is refused.
mk_targets; TKEEP=0 TROOTS="$TR" TMINFREE=1 run_case 0 95
kept "$T/debug/deps/libold-1.rlib" "T10: TARGET_KEEP_H=0 disables the sweep"
mk_targets; TROOTS="/" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T10: a root of '/' is refused"

# T11: the beacon publishes what was freed and BuildKit's metadata size.
mk_targets; BKF="$WORK/cache.db"; head -c 12345 /dev/zero > "$BKF"
rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; BKDB="$BKF" BEACON=1 TEXTDIR="$BEACONDIR" TROOTS="$TR" TMINFREE=1 run_case 0 85
[ "$(beacon_field buildkit_db_bytes)" = 12345 ] && ok "T11: buildkit_db_bytes is the file's size" || bad "T11: buildkit_db_bytes (got '$(beacon_field buildkit_db_bytes)')"
n="$(grep -c '^gitea_runner_cleanup_buildkit_db_bytes ' "$BEACONDIR/gitea_runner_cleanup.prom")"
[ "$n" = 1 ] && ok "T11: buildkit_db_bytes is written once (a duplicate breaks the file's parse)" || bad "T11: buildkit_db_bytes written $n times"
[ "$(beacon_field target_dirs)" = 2 ] && ok "T11: target_dirs counts the two Cargo target dirs in reach" || bad "T11: target_dirs (got '$(beacon_field target_dirs)')"
# 2 MiB in target (one inode under two names) + 2 MiB in target-verify: 4 MiB, plus at most a few dir
# blocks. Summing file sizes would say 6 MiB.
fb="$(beacon_field target_freed_bytes)"
if [ "${fb:-0}" -ge 4194304 ] 2>/dev/null && [ "${fb:-0}" -lt 6291456 ]; then ok "T11: target_freed_bytes counts a hard-linked file once (${fb}B)"; else bad "T11: target_freed_bytes (got '${fb}', want 4-6 MiB)"; fi
rm -rf "$TR" "$BKF"

# T12: a stale total past 2^31 bytes still counts (codex, #1669): an older mawk prints such a sum as %.6g,
# which is_num rejects. A sparse 3 GiB file is the only stale file, and the gate is 1 GB.
mkdir -p "$TR/big/target/debug/deps"; echo '{}' > "$TR/big/target/.rustc_info.json"
truncate -s 3G "$TR/big/target/debug/deps/libhuge-1.rlib"; age "$TR/big/target/debug/deps/libhuge-1.rlib" '5 days ago'
TROOTS="$TR" TMINFREE=1024 run_case 0 85
gone "$TR/big/target/debug/deps/libhuge-1.rlib" "T12: a 3 GiB stale total passes the 1 GB gate and is swept"
rm -rf "$TR"

# T13: a noatime mount, or mount options that cannot be read: atime says nothing about use, so nothing goes.
mk_targets; MOCK_MNT_OPTS="rw,noatime,errors=remount-ro" TROOTS="$TR" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T13: a noatime root is skipped"
mk_targets; MOCK_MNT_FAIL=1 TROOTS="$TR" TMINFREE=1 run_case 0 85
kept "$T/debug/deps/libold-1.rlib" "T13: a root whose mount options cannot be read is skipped"
mk_targets; MOCK_MNT_OPTS="rw,strictatime" TROOTS="$TR" TMINFREE=1 run_case 0 85
gone "$T/debug/deps/libold-1.rlib" "T13: a strictatime root is swept"

# T14: target_dirs is published below pressure too, so a new persistent cache shows before it fills a disk.
mk_targets; rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; BEACON=1 TEXTDIR="$BEACONDIR" TROOTS="$TR" TMINFREE=1 run_case 0 50
[ "$(beacon_field target_dirs)" = 2 ] && ok "T14: target_dirs is 2 at 50% disk" || bad "T14: target_dirs below pressure (got '$(beacon_field target_dirs)')"
kept "$T/debug/deps/libold-1.rlib" "T14: ...and nothing is deleted below pressure"

# T15: a target dir whose path holds glob characters keeps its markers (-name, not a -path pattern).
rm -rf "$TR"; G="$TR/br[a]ck*?/target"
mkdir -p "$G/debug"; echo '{}' > "$G/.rustc_info.json"; mb "$G/CACHEDIR.TAG" 0
age "$G/CACHEDIR.TAG" '30 days ago'; age "$G/.rustc_info.json" '30 days ago'
mb "$G/debug/old.rlib"; age "$G/debug/old.rlib" '5 days ago'
TROOTS="$TR" TMINFREE=1 run_case 0 85
gone "$G/debug/old.rlib" "T15: a stale file under a path with [ * ? is swept"
kept "$G/CACHEDIR.TAG" "T15: ...and its CACHEDIR.TAG is kept"
kept "$G/.rustc_info.json" "T15: ...and its .rustc_info.json is kept"
rm -rf "$TR"

# T16: nothing under a build/ or incremental/ dir is touched, however old (a build script's OUT_DIR file
# alone missing poisons the crate that include!s it: workbricks #199). The rest of the target is swept.
rm -rf "$TR"; K="$TR/repo-ci/push/target"
mkdir -p "$K"; echo '{}' > "$K/.rustc_info.json"
mb "$K/debug/build/g-1/out/gen.rs"; mb "$K/debug/build/g-1/output" 0; mb "$K/debug/build/g-2/build-script-build"
mkdir -p "$K/debug/build/g-3/out"; touch -d '5 days ago' "$K/debug/build/g-3/out" # an empty OUT_DIR
mb "$K/debug/incremental/h-1/s-old/dep-graph.bin"
mb "$K/x86_64-unknown-linux-gnu/debug/build/k-1/out/k.rs" # a target-triple profile dir
mb "$K/debug/deps/libold-1.rlib"
find "$K" -type f -exec touch -a -d '9 days ago' {} +
TROOTS="$TR" TMINFREE=1 run_case 0 95
gone "$K/debug/deps/libold-1.rlib" "T16: the rest of the target is swept (deps)"
kept "$K/debug/build/g-1/out/gen.rs" "T16: an OUT_DIR file is never deleted"
kept "$K/debug/build/g-1/output" "T16: a build-script run's output is never deleted"
kept "$K/debug/build/g-2/build-script-build" "T16: a build-script binary is never deleted"
kept "$K/debug/build/g-3/out" "T16: an empty OUT_DIR is never removed"
kept "$K/debug/incremental/h-1/s-old/dep-graph.bin" "T16: incremental state is never deleted"
kept "$K/x86_64-unknown-linux-gnu/debug/build/k-1/out/k.rs" "T16: ...under a target-triple profile too"
rm -rf "$TR"

# T17: the exclusions see only the target's own path. A target under an ancestor named build or incremental
# is still swept; empty build/ and incremental/ dirs themselves are kept by the empty-dir pass.
for anc in build incremental; do
  rm -rf "$TR"; K="$TR/$anc/repo-ci/target"
  mkdir -p "$K/debug/deps" "$K/release/build" "$K/release/incremental"; echo '{}' > "$K/.rustc_info.json"
  mb "$K/debug/deps/libold-1.rlib"; age "$K/debug/deps/libold-1.rlib" '9 days ago'
  touch -d '9 days ago' "$K/release/build" "$K/release/incremental"
  TROOTS="$TR" TMINFREE=1 run_case 0 85
  gone "$K/debug/deps/libold-1.rlib" "T17: a target under an ancestor named $anc is swept"
  kept "$K/release/build" "T17: an empty build/ dir is kept ($anc ancestor)"
  kept "$K/release/incremental" "T17: an empty incremental/ dir is kept ($anc ancestor)"
done
rm -rf "$TR"

# T18: buildkit_db_bytes is in EVERY beacon write, the busy early exits included: the series must not vanish
# on those ticks, or CIRunnerBuildkitDbLarge's `for: 6h` resets on any busy runner and never fires.
BKF="$WORK/cache.db"; head -c 4321 /dev/zero > "$BKF"
rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; BKDB="$BKF" BEACON=1 TEXTDIR="$BEACONDIR" run_case 1 50
[ "$(beacon_field busy_skip)" = 1 ] && [ "$(beacon_field buildkit_db_bytes)" = 4321 ] \
  && ok "T18: the healthy busy skip carries buildkit_db_bytes" || bad "T18: busy skip (busy_skip '$(beacon_field busy_skip)', buildkit_db_bytes '$(beacon_field buildkit_db_bytes)')"
rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; IDLEWAIT=2 BKDB="$BKF" BEACON=1 TEXTDIR="$BEACONDIR" run_case 1 85
[ "$(beacon_field pressure_defer)" = 1 ] && [ "$(beacon_field buildkit_db_bytes)" = 4321 ] \
  && ok "T18: the pressure deferral carries buildkit_db_bytes" || bad "T18: deferral (pressure_defer '$(beacon_field pressure_defer)', buildkit_db_bytes '$(beacon_field buildkit_db_bytes)')"
rm -f "$BEACONDIR/gitea_runner_cleanup.prom"; BEACON=1 TEXTDIR="$BEACONDIR" run_case 1 50
[ "$(beacon_field buildkit_db_bytes)" = 0 ] && ok "T18: no cache.db -> 0, not a missing line" || bad "T18: no cache.db (got '$(beacon_field buildkit_db_bytes)')"
rm -f "$BKF"

# T19: TARGET_AGE_SWEEP=1 sweeps BELOW pressure by age alone, with the same guards (2026-11-18: the 250 GB
# root disks never reached 75%, so the targets piled up unswept).
mk_targets; TAGE=1 TROOTS="$TR" TAGEMINFREE=1 run_case 0 50
gone "$T/debug/deps/libold-1.rlib" "T19: age sweep at 50% deletes a file unread for 5 days"
kept "$T/debug/deps/libday-3.rlib" "T19: ...keeps one unread for 30h (the 72h window, not the critical 24h)"
kept "$T/CACHEDIR.TAG" "T19: ...keeps the markers"
assert_has "systemctl stop gitea-act-runner" "T19: the runner is held for an age sweep too"
assert_has "systemctl start" "T19: ...and started again"
grep -q "target sweep: disk 50%, .* -> deleting (age sweep)" "$WORK/logger.log" \
  && ok "T19: the log keeps the 'target sweep: disk N%,' prefix and names the age sweep" || bad "T19: the age-sweep log line"
[ -f "$WORK/age.stamp" ] && ok "T19: a completed age sweep writes the cadence stamp" || bad "T19: a completed age sweep writes the cadence stamp"
# The age path has its OWN floor; the pressure path keeps TARGET_MIN_FREE_MB (reviewer-claude, #1857).
mk_targets; TAGE=1 TROOTS="$TR" TMINFREE=1 TAGEMINFREE=1024 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T19: below pressure the AGE floor (1024 MB) gates, not TARGET_MIN_FREE_MB (1)"
mk_targets; TAGE=1 TROOTS="$TR" TMINFREE=1 TAGEMINFREE=1024 run_case 0 85
gone "$T/debug/deps/libold-1.rlib" "T19: at pressure TARGET_MIN_FREE_MB (1) gates, not the age floor"
# Cadence: a walk that found too little stamps; the next age tick inside TARGET_AGE_EVERY_H does not walk.
mk_targets; TAGE=1 TROOTS="$TR" TAGEMINFREE=1024 run_case 0 50
[ -f "$WORK/age.stamp" ] && ok "T19: a walk below the age floor writes the cadence stamp" || bad "T19: a walk below the age floor writes the cadence stamp"
TAGE=1 TROOTS="$TR" TAGEMINFREE=1 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T19: inside TARGET_AGE_EVERY_H the age path does not sweep"
grep -q "age sweep looked less than 6h ago -> not this tick" "$WORK/logger.log" && ok "T19: ...and says so" || bad "T19: ...and says so"
TAGE=1 TAGEEVERY=0 TROOTS="$TR" TAGEMINFREE=1 run_case 0 50
gone "$T/debug/deps/libold-1.rlib" "T19: TARGET_AGE_EVERY_H=0 lifts the cadence limit"
# The PRODUCTION stamp path (env empty -> the script's default beside HEAL_STATE), with that dir not yet
# created on a fresh host: the dir is made and the stamp lands there (reviewer-claude, #1857 round 2).
mk_targets; rm -rf "$WORK/fresh"; TAGESTAMP="" HEALSTATE="$WORK/fresh/heal.state" TAGE=1 TROOTS="$TR" TAGEMINFREE=1024 run_case 0 50
[ -f "$WORK/fresh/target-age-sweep.stamp" ] && ok "T19: with the stamp env unset it lands beside HEAL_STATE, its dir created" \
  || bad "T19: default stamp path (want $WORK/fresh/target-age-sweep.stamp)"
rm -rf "$WORK/fresh"
# The stamp never limits the pressure path.
mk_targets; touch "$WORK/age.stamp"; TAGE=1 TROOTS="$TR" TMINFREE=1 run_case 0 85
gone "$T/debug/deps/libold-1.rlib" "T19: a fresh age stamp does not stop the pressure sweep"
# The busy early exit below pressure still wins: a job is running, so nothing is read for deletion.
mk_targets; TAGE=1 TROOTS="$TR" TMINFREE=1 run_case 1 50
kept "$T/debug/deps/libold-1.rlib" "T19: busy below pressure -> no age sweep"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T19: busy -> the runner must not be stopped"; else ok "T19: busy -> the runner is not stopped"; fi
# The age floor decides whether the runner is held below pressure.
mk_targets; TAGE=1 TROOTS="$TR" TAGEMINFREE=1024 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T19: under TARGET_AGE_MIN_FREE_MB the age sweep deletes nothing"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T19: under TARGET_AGE_MIN_FREE_MB the runner must not be stopped"; else ok "T19: under TARGET_AGE_MIN_FREE_MB the runner is not stopped"; fi
# A value other than 1 is not "on" (the template only ever renders 1 or 0).
mk_targets; TAGE=true TROOTS="$TR" TMINFREE=1 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T19: TARGET_AGE_SWEEP=true (not 1) does not enable it"
# The mid-job critical path (busy, no gap) still never sweeps, age sweep or not (codex impl review).
mk_targets; TAGE=1 TROOTS="$TR" TMINFREE=1 run_case 1 95
kept "$T/debug/deps/libold-1.rlib" "T19: the mid-job path never deletes Cargo targets with the age sweep on"
if grep -q "stop gitea-act-runner" "$CALLS"; then bad "T19: the mid-job path must not stop the runner"; else ok "T19: the mid-job path does not stop the runner"; fi
# A runner that did not stop: nothing is deleted below pressure either.
mk_targets; MOCK_STOP_FAIL=1 TAGE=1 TROOTS="$TR" TAGEMINFREE=1 run_case 0 50
kept "$T/debug/deps/libold-1.rlib" "T19: an age sweep whose runner did not stop deletes nothing"

echo "[V] leaked buildx builders are MEASURED (read-only metric), never removed"
# 2026-11-17: builders that cancelled jobs left behind held 20.1 GB on ci-runner-9 and 20.5 GB on
# ci-runner-10. The cleanup cannot remove one safely (a build can attach between any check and the
# removal), so it publishes gitea_runner_buildx_leaked_bytes/_builders for CIRunnerLeakedBuildxBuilders,
# and an operator reaps by hand in an idle window. Leaked = a buildx_buildkit_*_state volume no container
# uses, or a builder container whose own state volume BuildKit has not written for 12h: by INACTIVITY, not
# by the container's age, because a builder later jobs reuse by name can be old and busy. A read that fails
# writes nothing (the last value stays). The listings ignore the name filter: the script's checks must hold.
BX="$WORK/bx"; MOCK_BX="$BX"; LEAKF="$BEACONDIR/gitea_runner_buildx_leak.prom"; SIZEC="$WORK/buildx-size.cache"
bx_reset() { rm -rf "$BX" "$LEAKF" "$SIZEC"; mkdir -p "$BX/containers" "$BX/volumes" "$BX/refs" "$BX/data"; }
walked() { grep -q "^du -sxB1 $BX/data/$1\$" "$CALLS"; } # the metric walked this volume this tick
bx_at() { printf '@%s' "$(( $(date +%s) - $1 ))"; } # <s> ago, for touch -d
bx_volume() { # <name> <MiB> <seconds since BuildKit last wrote it> [used]: a state dir like buildkitd's
  local d="$BX/data/$1"
  mkdir -p "$d/runc-overlayfs"; head -c $(( $2 * 1048576 )) /dev/zero > "$d/blob"
  : > "$d/cache.db"; : > "$d/runc-overlayfs/metadata_v2.db"
  touch -d "$(bx_at "$3")" "$d/cache.db" "$d/runc-overlayfs/metadata_v2.db" "$d/runc-overlayfs" "$d"
  printf '%s\n' "$d" > "$BX/volumes/$1"
  [ -z "${4:-}" ] || : > "$BX/refs/$1"
}
bx_container() { printf '%s|%s\n' "$2" "${3:+$3 }" > "$BX/containers/$1"; } # <cid> </name> [<volume>]
bx_du() { du -sxB1 "$BX/data/$1" | cut -f1; }
leak() { sed -n "s/^gitea_runner_buildx_leaked_$1 \(.*\)$/\1/p" "$LEAKF" 2>/dev/null; }
D2=$(( 2 * 86400 ))
bx_fixture() {
  bx_reset
  # Idle: nothing written for 2 days -> leaked.
  bx_volume buildx_buildkit_builder-bbbb0_state 3 "$D2" used; bx_container cidle /buildx_buildkit_builder-bbbb0 buildx_buildkit_builder-bbbb0_state
  # Active: written 1h ago -> not leaked, however old the container is.
  bx_volume buildx_buildkit_builder-aaaa0_state 2 3600 used; bx_container cactive /buildx_buildkit_builder-aaaa0 buildx_buildkit_builder-aaaa0_state
  # Reused by name (rmv-builder on ci-runner-9): cache.db untouched for 9 days, but a build wrote the
  # snapshot metadata (two levels down) 30 min ago -> not leaked.
  bx_volume buildx_buildkit_rmv-builder0_state 1 777600 used; bx_container creused /buildx_buildkit_rmv-builder0 buildx_buildkit_rmv-builder0_state
  touch -d "$(bx_at 1800)" "$BX/data/buildx_buildkit_rmv-builder0_state/runc-overlayfs/metadata_v2.db"
  # No database at all, in a dir untouched for 2 days: activity UNKNOWN -> not counted (a dir's mtime says
  # nothing about writes to the files in it).
  mkdir -p "$BX/data/buildx_buildkit_builder-dddd0_state"; head -c 1048576 /dev/zero > "$BX/data/buildx_buildkit_builder-dddd0_state/blob"
  touch -d "$(bx_at "$D2")" "$BX/data/buildx_buildkit_builder-dddd0_state/blob" "$BX/data/buildx_buildkit_builder-dddd0_state"
  printf '%s\n' "$BX/data/buildx_buildkit_builder-dddd0_state" > "$BX/volumes/buildx_buildkit_builder-dddd0_state"
  : > "$BX/refs/buildx_buildkit_builder-dddd0_state"; bx_container cnodb /buildx_buildkit_builder-dddd0 buildx_buildkit_builder-dddd0_state
  # An unsupported layout: its databases sit four levels down, past the bounded search -> unknown, not counted.
  mkdir -p "$BX/data/buildx_buildkit_builder-eeee0_state/a/b/c"; head -c 1048576 /dev/zero > "$BX/data/buildx_buildkit_builder-eeee0_state/blob"
  : > "$BX/data/buildx_buildkit_builder-eeee0_state/a/b/c/cache.db"
  touch -d "$(bx_at "$D2")" "$BX/data/buildx_buildkit_builder-eeee0_state/a/b/c/cache.db" "$BX/data/buildx_buildkit_builder-eeee0_state"
  printf '%s\n' "$BX/data/buildx_buildkit_builder-eeee0_state" > "$BX/volumes/buildx_buildkit_builder-eeee0_state"
  : > "$BX/refs/buildx_buildkit_builder-eeee0_state"; bx_container cdeep /buildx_buildkit_builder-eeee0 buildx_buildkit_builder-eeee0_state
  bx_container cnovol /buildx_buildkit_builder-nnnn0                  # no state volume: not counted
  bx_volume buildx_buildkit_builder-cccc0_state 4 3600               # unattached: leaked, even if recent
  bx_volume pin_data 1 "$D2" used; bx_container cdsh /dsh-conductor-image-pin pin_data
  bx_volume platform_pgdata 5 "$D2"                                  # a job's dangling volume: not a builder's
  bx_volume buildx_buildkit__state 1 "$D2"                           # an empty builder name: not the shape
}

bx_fixture; run_beacon 0 50
want=$(( $(bx_du buildx_buildkit_builder-bbbb0_state) + $(bx_du buildx_buildkit_builder-cccc0_state) ))
check "V1: leaked_bytes = the idle builder + the unattached volume (${want}B)" '[ "$(leak bytes)" = "$want" ]'
check "V1: leaked_builders = 2: old-but-active, reused by name, no database, and an unsupported layout are not counted" \
  '[ "$(leak builders)" = 2 ]'
check "V1: an unknown-activity builder is not even sized" '! walked buildx_buildkit_builder-dddd0_state && ! walked buildx_buildkit_builder-eeee0_state'
check "V1: the metric file is world-readable (node_exporter is not root)" '[ "$(stat -c %a "$LEAKF")" = 644 ]'
check "V1: nothing is removed, and the runner is neither stopped nor started" \
  '! grep -qE "^docker (rm|volume rm|stop|kill) " "$CALLS" && ! calls_has "systemctl stop" && ! calls_has "systemctl start"'

bx_reset; bx_volume buildx_buildkit_builder-aaaa0_state 2 3600 used; bx_container cactive /buildx_buildkit_builder-aaaa0 buildx_buildkit_builder-aaaa0_state
run_beacon 0 50
check "V1b: an old-but-active builder alone -> 0 leaked" '[ "$(leak builders)" = 0 ] && [ "$(leak bytes)" = 0 ]'
bx_reset; bx_volume buildx_buildkit_builder-bbbb0_state 3 "$D2" used; bx_container cidle /buildx_buildkit_builder-bbbb0 buildx_buildkit_builder-bbbb0_state
run_beacon 0 50
check "V1b: an old-and-idle builder alone -> leaked" '[ "$(leak builders)" = 1 ] && [ "$(leak bytes)" = "$(bx_du buildx_buildkit_builder-bbbb0_state)" ]'
bx_reset; bx_volume buildx_buildkit_builder-cccc0_state 4 60
run_beacon 0 50
check "V1b: an unattached state volume alone -> leaked, however recent" '[ "$(leak builders)" = 1 ]'

bx_fixture; run_beacon 1 50
check "V2: written on a busy tick too (the healthy busy skip exits before the sweep)" \
  '[ "$(leak builders)" = 2 ] && [ "$(beacon_field busy_skip)" = 1 ]'

# A read that fails writes nothing: the last value stays.
stale() { printf 'gitea_runner_buildx_leaked_bytes 111\ngitea_runner_buildx_leaked_builders 1\n' > "$LEAKF"; }
bx_fixture; stale; MOCK_BX_PSFAIL=1 run_beacon 0 50
check "V3: the container listing failing -> the last value stays" '[ "$(leak bytes)" = 111 ] && [ "$(leak builders)" = 1 ]'
bx_fixture; printf '%s\n' "$BX/data/gone" > "$BX/volumes/buildx_buildkit_builder-cccc0_state"; stale; run_beacon 0 50
check "V3: an unattached volume that cannot be found -> the last value stays" '[ "$(leak bytes)" = 111 ]'
bx_fixture; printf '%s\n' "$BX/data/gone" > "$BX/volumes/buildx_buildkit_builder-aaaa0_state"; stale; run_beacon 0 50
check "V3: a builder's volume whose directory is gone (activity unreadable) -> the last value stays" '[ "$(leak bytes)" = 111 ]'
bx_fixture; rm -f "$BX/volumes/buildx_buildkit_builder-bbbb0_state"; stale; run_beacon 0 50
check "V3: a builder's volume docker cannot inspect -> the last value stays" '[ "$(leak bytes)" = 111 ]'

bx_reset; bx_volume buildx_buildkit_builder-aaaa0_state 2 3600 used; bx_container cactive /buildx_buildkit_builder-aaaa0 buildx_buildkit_builder-aaaa0_state
stale; run_beacon 0 50
check "V4: nothing leaked -> 0 bytes, 0 builders (a real zero replaces the last value)" '[ "$(leak bytes)" = 0 ] && [ "$(leak builders)" = 0 ]'

bx_fixture; BEACON=0 TEXTDIR="$BEACONDIR" run_case 0 50
check "V5: BEACON=0 -> no metric file" '[ ! -e "$LEAKF" ]'
bx_fixture; GITEA_CLEANUP_BUILDX_LEAK_IDLE_SEC=junk run_beacon 0 50
check "V6: a non-numeric idle window falls back to 12h (a builder written 1h ago is not leaked)" '[ "$(leak builders)" = 2 ]'
bx_fixture; GITEA_CLEANUP_BUILDX_LEAK_IDLE_SEC=600 run_beacon 0 50
check "V6: the window is honoured (10 min: the 30-min reuse and the 1h builder count too)" '[ "$(leak builders)" = 4 ]'

# V7: SIZES ARE CACHED. du walks the whole volume, so a leaked volume is sized at most once per hour, and
# again sooner only when its activity changes. Proof: the next tick walks nothing, and bytes added to a
# volume behind the cache's back do not show until the entry is stale.
IDLEV=buildx_buildkit_builder-bbbb0_state; ORPHV=buildx_buildkit_builder-cccc0_state
bx_fixture; run_beacon 0 50; first="$(leak bytes)"
check "V7: the first tick walks both leaked volumes and records them" \
  'walked "$IDLEV" && walked "$ORPHV" && [ "$(grep -c . "$SIZEC")" = 2 ]'
head -c 1048576 /dev/zero >> "$BX/data/$ORPHV/blob" # grows, its databases untouched
run_beacon 0 50
check "V7: the next tick walks nothing and reports the cached sizes" \
  '! grep -q "^du -sxB1 " "$CALLS" && [ "$(leak bytes)" = "$first" ] && [ "$(leak builders)" = 2 ]'
touch -d "$(bx_at 129600)" "$BX/data/$IDLEV/cache.db" # BuildKit wrote it (36h ago: still idle)
run_beacon 0 50
check "V7: a changed activity re-walks that volume only" 'walked "$IDLEV" && ! walked "$ORPHV"'
sed -i "s/^\($ORPHV [^ ]*\) [0-9]* /\1 $(( $(date +%s) - 7200 )) /" "$SIZEC" # sized 2h ago: past the 1h TTL
run_beacon 0 50
want=$(( $(bx_du "$IDLEV") + $(bx_du "$ORPHV") ))
check "V7: an entry past the TTL is re-walked, and the grown volume shows (${want}B)" \
  'walked "$ORPHV" && ! walked "$IDLEV" && [ "$(leak bytes)" = "$want" ]'
printf 'garbage line\n%s none notanumber 5\n' "$ORPHV" > "$SIZEC"
run_beacon 0 50
check "V7: a corrupt cache is ignored and rebuilt" \
  'walked "$IDLEV" && walked "$ORPHV" && [ "$(leak bytes)" = "$want" ] && [ "$(grep -c . "$SIZEC")" = 2 ]'
# Digit-only but not a canonical bounded decimal, in an entry whose volume and activity both match: bash
# arithmetic reads 08 as a bad octal number (and aborts), and 2^63 wraps negative. Each must be a miss.
for bad in 08 9223372036854775808; do
  bx_reset; bx_volume "$ORPHV" 4 3600; run_beacon 0 50
  sed -i "s/^\($ORPHV [^ ]* [0-9]*\) [0-9]*\$/\1 $bad/" "$SIZEC"
  planted="$(grep -c "^$ORPHV [^ ]* [0-9]* $bad\$" "$SIZEC")"
  run_beacon 0 50
  check "V7: a cached size of $bad with matching volume and activity is a miss: re-walked, counted right" \
    '[ "$planted" = 1 ] && walked "$ORPHV" && [ "$(leak bytes)" = "$(bx_du "$ORPHV")" ] && [ "$(leak builders)" = 1 ]'
done
bx_reset; bx_volume "$ORPHV" 4 3600; run_beacon 0 50
rm -rf "$BX/volumes/$ORPHV" "$BX/data/$ORPHV"; run_beacon 0 50
check "V7: a volume gone since the last tick drops out of the cache" '[ ! -s "$SIZEC" ] && [ "$(leak builders)" = 0 ]'
unset MOCK_BX

echo "[W] drain under pressure: a saturated queue never leaves a gap, so the runner is DRAINED, swept held, released"
# 2026-12-21, ci-runner-3/6/9: with capacity 1, act_runner 0.6.1 fetches the next task the moment its slot
# frees (fetch_interval only spaces EMPTY fetches), so the 3-read gap never confirmed: pressure_defer for
# ~2.2h of 6h on .16, mid-job prunes on .16/.19, and "gap" sweeps that freed 0 points because 3b/3c then
# read busy. The drain asks act_runner to stop taking jobs (stop --no-block; KillMode=mixed + a
# shutdown_timeout above the job timeout let the running job FINISH), and the next tick sweeps the
# stopped runner with both unwindowed prunes, then starts it.
WSTATE="$WORK/drain.state"
wkey() { sed -n "s/^$1=\([a-z0-9]*\)$/\1/p" "$WSTATE" 2>/dev/null | tail -1; }
calls_line() { grep -qxF "$1" "$CALLS"; }
wrun() { HEALSTATE="$WSTATE" HOLDPCT="${HOLDPCT-85}" run_beacon "$@"; }
wfresh() { rm -f "$WSTATE"; }

wfresh; MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W1: busy at 86% with no gap -> drain requested without blocking" 'calls_line "systemctl stop --no-block gitea-act-runner.service"'
check "W1: ...and no docker prune runs through the job" '! grep -q prune "$CALLS"'
check "W1: drain_pending persisted, with its start time" '[ "$(wkey drain_pending)" = 1 ] && is_num_t "$(wkey drain_since)"'
check "W1: beacon drain_pending=1" '[ "$(beacon_field drain_pending)" = 1 ]'
check "W1: the runner is draining, not killed" '[ "$(cat "$WORK/runner.state")" = deactivating ]'

KEEP_RUNNER_STATE=1 MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W2: still draining -> no prune, no start, no second stop" \
  '! grep -q prune "$CALLS" && ! grep -q "start" "$CALLS" && ! grep -q "stop" "$CALLS"'
check "W2: drain stays pending, beacon carries its start time" \
  '[ "$(wkey drain_pending)" = 1 ] && [ "$(beacon_field drain_since_seconds)" = "$(wkey drain_since)" ]'
check "W2: a deferral while the drain is pending is not starvation (pressure_defer=0)" '[ "$(beacon_field pressure_defer)" = 0 ]'

echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 MOCK_PCT_AFTER=60 wrun 0 86
check "W3: stopped -> unwindowed builder prune although the cache is under its cap" 'calls_line "docker builder prune -af"'
check "W3: ...and the full image prune although 86% < FULL_PRUNE_PCT" 'calls_line "docker image prune -af"'
check "W3: the runner is started again" 'calls_line "systemctl start --no-block gitea-act-runner.service"'
check "W3: drain released, counted, freed points recorded" \
  '[ "$(wkey drain_pending)" = 0 ] && [ "$(beacon_field held_sweeps_total)" = 1 ] && [ "$(beacon_field held_sweep_freed_percent)" = 26 ] && [ "$(beacon_field drain_pending)" = 0 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 wrun 0 95
check "W4: still at/over CRITICAL after the held sweep -> stays held (no start), drain kept" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ "$(beacon_field drain_pending)" = 1 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"
MOCK_RUNNER_STATE=active wrun 0 50
check "W5: someone started the runner during a drain -> the drain is dropped, nothing stopped" \
  '[ "$(wkey drain_pending)" = 0 ] && ! grep -q stop "$CALLS"'
check "W5: ...and the cooldown is armed, so a runner someone keeps starting is not stopped every tick" 'is_num_t "$(wkey drain_last)"'

wfresh; MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 84
check "W6: below HOLD_PCT -> defers exactly as before, no drain" '! grep -q stop "$CALLS" && [ "$(beacon_field pressure_defer)" = 1 ]'

wfresh; printf 'drain_last=%s\n' "$(( $(date +%s) - 100 ))" > "$WSTATE"
MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W7: within the cooldown of the last drain -> no new drain" '! grep -q stop "$CALLS"'

wfresh; HOLDPCT=0 MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W8: HOLD_PCT=0 disables the drain" '! grep -q stop "$CALLS"'

# A heal held the runner and it is still stopped: recover_runner starts it at the top of this tick, but
# runner_held stays 1 until a later read sees it active. A drain now would be undone at the next tick
# (recover_runner starts any held runner it finds stopped), so none is requested until that clears.
wfresh; printf 'runner_held=1\n' > "$WSTATE"
MOCK_RUNNER_STATE=inactive MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W9: a heal's runner recovery pending -> restarted, and no drain on top of it" \
  'calls_line "systemctl start --no-block gitea-act-runner.service" && ! calls_line "systemctl stop --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" != 1 ]'

: > "$WORK/afile"; MOCK_STOP_DRAINS=1 IDLEWAIT=2 HOLDPCT=85 HEALSTATE="$WORK/afile/drain.state" run_beacon 1 86
check "W10: drain state not persistable -> the runner is not stopped" '! grep -q stop "$CALLS"'

wfresh; MOCK_STOP_FAIL=1 MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 86
check "W11: the stop could not be queued -> drain_pending cleared again" '[ "$(wkey drain_pending)" = 0 ]'

wfresh; MOCK_CACHE=46 MOCK_BUSY_FROM=container MOCK_STOP_DRAINS=1 wrun 0 88
check "W12: a gap sweep that skipped 3b/3c as busy and ends at/over HOLD_PCT -> drain requested" \
  'calls_line "systemctl stop --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ "$(beacon_field destructive_skipped_busy)" = 1 ]'

wfresh; MOCK_CACHE=46 MOCK_STOP_DRAINS=1 wrun 0 88
check "W12b: the same sweep, not interrupted -> no drain, destructive_skipped_busy=0" \
  '! grep -q "stop --no-block" "$CALLS" && [ "$(beacon_field destructive_skipped_busy)" = 0 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"
HEALSTATE="$WSTATE" SCRIPT_ARGS=--drain-done run_case 0 50
check "W13: --drain-done with a drain pending queues the cleanup at once" 'calls_line "systemctl start --no-block gitea-runner-cleanup.service"'
wfresh; HEALSTATE="$WSTATE" SCRIPT_ARGS=--drain-done run_case 0 50
check "W13: --drain-done with no drain pending does nothing" '[ ! -s "$CALLS" ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"
MOCK_RUNNER_STATE=inactive HEALSTATE="$WSTATE" SCRIPT_ARGS=--recover-runner run_case 0 50
check "W14: --recover-runner leaves a drained runner stopped" '! grep -q start "$CALLS"'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo deactivating > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_DEACT_READS=2 DRAINSETTLE=5 MOCK_CACHE=10 MOCK_PCT_AFTER=60 wrun 0 86
check "W15: a stop that completes within the settle wait is swept held in the same tick" \
  'calls_line "docker image prune -af" && calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 0 ]'

# Review of ailab#2601, round 1.
wfresh; MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 95
check "W16: busy at 95% with no gap -> the drain is requested and NOTHING is pruned beside the job" \
  'calls_line "systemctl stop --no-block gitea-act-runner.service" && ! grep -q prune "$CALLS" && [ "$(beacon_field midjob_prune)" = 0 ]'
KEEP_RUNNER_STATE=1 MOCK_STOP_DRAINS=1 IDLEWAIT=2 wrun 1 95
check "W17: still draining at 95% -> no mid-job prune while the drain is pending" '! grep -q prune "$CALLS"'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 MOCK_PCT_AFTER=x wrun 0 86
check "W18: the disk cannot be read after the held sweep -> runner stays stopped, drain kept" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_START_FAIL=1 MOCK_CACHE=10 MOCK_PCT_AFTER=60 wrun 0 86
check "W19: the start after the held sweep fails -> the drain is not cleared" '[ "$(wkey drain_pending)" = 1 ] && [ "$(wkey drain_restart)" = 1 ]'
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 wrun 0 60
check "W19: the next tick starts it again, clears the drain, and does not sweep held a second time" \
  'calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 0 ] && ! calls_line "docker image prune -af" && [ "$(wkey held_sweeps_total)" = 1 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 wrun 0 70
check "W20: below HOLD_PCT by the time the runner stopped -> released without wiping images or cache" \
  '! calls_line "docker image prune -af" && ! calls_line "docker builder prune -af" && calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 0 ]'
check "W20: ...not counted as a held sweep, but the cooldown is armed" '[ -z "$(wkey held_sweeps_total)" ] && is_num_t "$(wkey drain_last)"'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=46 MOCK_PEER_BUSY_FROM=container wrun 0 86
check "W21: the held prunes were skipped (the peer started a job) -> not released, not counted; the next tick retries" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ -z "$(wkey held_sweeps_total)" ]'

# The heal's blocking stop now drains a job for up to the job timeout; its client gives up at 700s with the
# unit still deactivating, and the heal must then touch nothing in docker.
dangle; MOCK_JOURNAL="$JRNL" MOCK_DU="$DU" MOCK_STOP_LEAVES=deactivating run_beacon 0 50
check "W22: a heal whose stop leaves the runner draining restarts no dockerd and prunes nothing" \
  'calls_line "systemctl stop gitea-act-runner.service" && ! heal_ran && ! calls_line "docker image prune -af"'

# Review of ailab#2601, round 2.
wfresh; printf 'drain_pending=1\ndrain_since=%s\ndrain_restart=1\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 wrun 0 95
check "W23: a start retry finds the disk refilled to 95% -> not started, swept held again" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && calls_line "docker image prune -af" && [ "$(wkey drain_pending)" = 1 ]'
wfresh; printf 'drain_pending=1\ndrain_since=%s\ndrain_restart=1\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 wrun 0 x
check "W23: a start retry cannot read the disk -> not started, drain kept" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo deactivating > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 DRAINSETTLE=1 MOCK_CACHE=46 wrun 0 90
check "W24: still deactivating after the settle wait, the detector reads idle -> nothing pruned, deferred" \
  '! grep -q prune "$CALLS" && [ "$(beacon_field busy_skip)" = 1 ] && [ "$(beacon_field pressure_defer)" = 0 ] && [ "$(wkey drain_pending)" = 1 ]'

wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 MOCK_PCT_AFTER=82 wrun 0 x
check "W25: the disk cannot be read at the held sweep's start -> not released unswept, not counted" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ -z "$(wkey held_sweeps_total)" ] && [ -z "$(wkey drain_last)" ]'
wfresh; printf 'drain_pending=1\ndrain_since=%s\n' "$(date +%s)" > "$WSTATE"; echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_CACHE=10 MOCK_PCT_AFTER=88 wrun 0 70
check "W26: under HOLD_PCT at the start but at 88% after (the peer wrote) -> not released without the full prunes" \
  '! calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ -z "$(wkey drain_last)" ]'

# A heal whose stop catches a job hands the wait to the drain: no runner_held for a runner that is only
# finishing a job (its alert pages at 30 min), no queued start, and the drain sweeps it when the job ends.
dangle; MOCK_JOURNAL="$JRNL" MOCK_DU="$DU" MOCK_STOP_LEAVES=deactivating HOLDPCT=85 run_beacon 0 50
check "W27: a heal's stop catches a job -> handed to the drain: runner_held=0, drain_pending=1, no start queued" \
  '[ "$(state_val runner_held)" = 0 ] && [ "$(state_val drain_pending)" = 1 ] && is_num_t "$(state_val drain_since)" && ! calls_line "systemctl start --no-block gitea-act-runner.service" && ! heal_ran'
KEEP_RUNNER_STATE=1 MOCK_JOURNAL="$JRNL" MOCK_DU="$DU" DRAINSETTLE=1 HOLDPCT=85 run_beacon 0 50
check "W27: ...the next tick, still deactivating -> nothing pruned, no heal" '! grep -q prune "$CALLS" && ! heal_ran'
echo inactive > "$WORK/runner.state"
KEEP_RUNNER_STATE=1 MOCK_JOURNAL="$JRNL" MOCK_DU="$DU" MOCK_CACHE=10 HOLDPCT=85 run_beacon 0 50
check "W27: ...the job ended -> released and started" \
  'calls_line "systemctl start --no-block gitea-act-runner.service" && [ "$(state_val drain_pending)" = 0 ]'
unset WSTATE

echo "[X] idle image sweep below the full prune threshold (ci-runner-9, 2026-12-21)"
# Reuse [W]'s state helpers, with a separate file. The default here is a peerless runner under its cap.
WSTATE="$WORK/idle-heal.state" # the failing-rename mock matches heal.state
xrun() {
  HEALSTATE="$WSTATE" HOLDPCT=80 MOCK_CACHE=32.4 PEER_SERVICES_OVERRIDE="${PEER_SERVICES_OVERRIDE-none}" \
    IDLEWAIT=0 run_case "$@"
}
idle_pruned() { calls_line "docker image prune -af --filter until=7200s"; }
no_idle_sweep() { ! calls_has "systemctl stop" && ! idle_pruned && short_windows_safe 0; }
# shellcheck disable=SC2329 # Invoked by check via eval.
idle_log_once() {
  [ "$(grep -c '^idle sweep:' "$WORK/logger.log")" = 1 ] && grep -qE "^idle sweep: .*$1" "$WORK/logger.log"
}
age_idle_sweep() { sed -i "s/^idle_sweep_last=.*/idle_sweep_last=$(( $(date +%s) - $1 ))/" "$WSTATE"; }

# check evaluates its second argument after the run, as in [W].
# shellcheck disable=SC2016
{
  # With the beacon off, even the independent read-only buildx leak metric makes no volume call.
  wfresh; xrun 0 81
  in_order "X1: ordinary sweep, blocking stop, confirmed inactive, idle prune, start" \
    "docker image prune -af --filter until=21600s" "systemctl stop gitea-act-runner.service" \
    "runner is-active inactive" "docker image prune -af --filter until=7200s" "systemctl start --no-block gitea-act-runner.service"
  check "X1: hold and cooldown persisted before the stop" \
    '[ -f "$WORK/phase.atstop" ] && grep -qx runner_held=1 "$WORK/phase.atstop" && grep -qE "^idle_sweep_last=[1-9][0-9]+$" "$WORK/phase.atstop"'
  check "X1: runner active again and hold cleared" '[ "$(cat "$WORK/runner.state")" = active ] && [ "$(wkey runner_held)" = 0 ]'
  check "X1: no full builder prune, unfiltered image prune or volume command" \
    '! calls_has "builder prune -af" && ! capfired && ! calls_has "docker volume"'
  check "X1: logs disk before and after the idle prune" 'grep -qE "idle sweep.*81%.*81%" "$WORK/logger.log"'

  xrun 0 81
  check "X2: a second tick inside cooldown does not stop or prune again" 'swept && no_idle_sweep && [ "$(wkey idle_sweeps_total)" = 1 ]'
  check "X2: no progress recorded" '[ "$(wkey idle_sweep_freed)" = 0 ]'
  age_idle_sweep 3600
  xrun 0 81
  check "X2: one hour after zero progress, log the back-off once and leave the runner alone" \
    'swept && no_idle_sweep && idle_log_once "backing off after zero progress" && [ "$(wkey idle_sweeps_total)" = 1 ]'
  age_idle_sweep 14340
  xrun 0 81
  check "X2: still backing off just under four hours" 'swept && no_idle_sweep && idle_log_once "backing off after zero progress"'
  age_idle_sweep 14400
  xrun 0 81
  check "X2: after four hours the sweep runs again" 'idle_pruned && [ "$(wkey idle_sweeps_total)" = 2 ]'

  wfresh; xrun 0 74
  if swept && no_idle_sweep; then ok "X3: 74% stays on the routine window"
  else bad "X3: 74% should stay on the routine window"; fi
  for pct in 75 87; do
    wfresh; xrun 0 "$pct"
    check "X3: ${pct}% runs the idle sweep" 'idle_pruned && ! capfired'
  done
  wfresh; xrun 0 88
  check "X3: 88% belongs to section 3c" 'capfired && no_idle_sweep'
  wfresh; MOCK_PCT_AFTER_IMAGE=74 xrun 0 81
  check "X3: pressure cleared during the ordinary sweep" 'swept && no_idle_sweep'
  wfresh; MOCK_PCT_AFTER_IMAGE=x xrun 0 81
  check "X3: unreadable fresh disk value skips the idle sweep" 'swept && no_idle_sweep'

  recent="$(date +%s)"
  printf 'drain_last=%s\nheld_sweeps_total=4\nheld_sweep_freed=7\nidle_sweeps_total=2\n' "$recent" > "$WSTATE"
  BEACON=1 TEXTDIR="$BEACONDIR" xrun 0 81
  check "X4: a recent drain permits an idle sweep, counted in state and beacon" \
    'idle_pruned && [ "$(wkey idle_sweeps_total)" = 3 ] && [ "$(beacon_field idle_sweeps_total)" = 3 ]'
  check "X4: the drain stamp and held sweep accounting stay intact" \
    '[ "$(wkey drain_last)" = "$recent" ] && [ -z "$(wkey drain_pending)" ] && [ "$(beacon_field held_sweeps_total)" = 4 ] && [ "$(beacon_field held_sweep_freed_percent)" = 7 ]'
  printf 'idle_sweep_last=%s\nidle_sweeps_total=3\nidle_sweep_freed=2\n' "$recent" > "$WSTATE"
  MOCK_STOP_DRAINS=1 BEACON=1 TEXTDIR="$BEACONDIR" xrun 1 81
  check "X4: a recent idle sweep permits a busy drain, and early exits retain the counter" \
    'calls_line "systemctl stop --no-block gitea-act-runner.service" && [ "$(wkey drain_pending)" = 1 ] && [ "$(beacon_field idle_sweeps_total)" = 3 ]'

  check "X4: busy early exit retains the last idle progress" '[ "$(beacon_field idle_sweep_freed_percent)" = 2 ]'

  for key in runner_held drain_pending; do
    printf '%s=1\n' "$key" > "$WSTATE"
    xrun 0 81
    check "X5: $key at tick entry precludes an idle hold even if recovery clears it" 'no_idle_sweep && [ -z "$(wkey idle_sweep_last)" ]'
  done
  printf 'drain_pending=1\n' > "$WSTATE"
  MOCK_RUNNER_STATE=inactive xrun 0 81
  check "X5: a held sweep does not also run an idle sweep" 'capfired && no_idle_sweep && [ -z "$(wkey idle_sweeps_total)" ]'
  check "X5: the held sweep gate takes precedence over recovery" 'idle_log_once "held-sweep tick"'
  wfresh; MOCK_BUSY_FROM=image xrun 0 81
  check "X6: a job arrives at the idle re-read" 'swept && no_idle_sweep && [ -z "$(wkey idle_sweep_last)" ]'

  check "X6: the idle re-read logs why it skipped" 'idle_log_once "not idle"'

  printf 'held_sweeps_total=4\n' > "$WSTATE"
  MOCK_STOP_LEAVES=deactivating xrun 0 81
  check "X7: still deactivating after stop, handed to the drain without a start or short prune" \
    'calls_line "systemctl stop gitea-act-runner.service" && ! calls_has "systemctl start" && short_windows_safe 0 && [ "$(wkey drain_pending)" = 1 ] && [ "$(wkey runner_held)" = 0 ]'
  check "X7: the attempted stop consumes cooldown but does not count a sweep" \
    'is_num_t "$(wkey idle_sweep_last)" && [ -z "$(wkey idle_sweeps_total)" ]'
  KEEP_RUNNER_STATE=1 MOCK_DEACT_READS=1 xrun 0 81
  check "X7a: job finished at 81%, drain forces both unwindowed prunes and counts one held sweep" \
    'calls_line "docker builder prune -af" && calls_line "docker image prune -af" && [ "$(wkey held_sweeps_total)" = 5 ]'
  check "X7a: released after drain without a second hold or idle prune" \
    'no_idle_sweep && calls_has "systemctl start" && [ "$(wkey drain_pending)" = 0 ] && [ -z "$(wkey idle_sweeps_total)" ]'

  printf 'held_sweeps_total=4\n' > "$WSTATE"
  MOCK_STOP_LEAVES=deactivating xrun 0 81
  KEEP_RUNNER_STATE=1 MOCK_DEACT_READS=1 xrun 0 77
  check "X7b: job finished at 77%, only the windowed builder and image prunes run" \
    'calls_line "docker builder prune -f --filter until=21600s" && calls_line "docker image prune -af --filter until=21600s" &&
     ! calls_line "docker builder prune -af" && ! capfired && no_idle_sweep'
  check "X7b: release below HOLD_PCT leaves both counts unchanged" \
    'calls_has "systemctl start" && [ "$(wkey drain_pending)" = 0 ] && [ "$(wkey held_sweeps_total)" = 4 ] && [ -z "$(wkey idle_sweeps_total)" ]'

  wfresh; MOCK_STOP_FAIL=1 xrun 0 81
  check "X7: still active after stop, no short prune" 'calls_has "systemctl stop" && short_windows_safe 0 && [ "$(wkey runner_held)" = 0 ]'
  for st in inactive failed; do
    wfresh; MOCK_RUNNER_STATE="$st" PEER_SERVICES_OVERRIDE="" xrun 0 81
    check "X8: $st on entry, sweep and leave it stopped" \
      'idle_pruned && short_windows_safe 1 && ! calls_has "systemctl stop" && ! calls_has "systemctl start" && [ "$(cat "$WORK/runner.state")" = "$st" ]'
  done
  wfresh; MOCK_RUNNER_STATE=activating xrun 0 81
  check "X8: a transitioning unit is left alone" 'swept && no_idle_sweep'
  wfresh; PEER_SERVICES_OVERRIDE=peer.service MOCK_PEER_STATE=inactive xrun 0 81
  check "X9: even a stopped peer could take a job during the hold" 'swept && no_idle_sweep'
  check "X9: the peer gate logs once" 'idle_log_once "peer services configured"'
  wfresh; PEER_SERVICES_OVERRIDE=peer.service MOCK_PEER_STATE=inactive xrun 0 74
  check "X9: below pressure the peer gate is silent" 'swept && no_idle_sweep && ! grep -q "idle sweep:" "$WORK/logger.log"'
  for value in 0 ''; do
    wfresh; GITEA_CLEANUP_IDLE_UNTIL_SEC="$value" xrun 0 81
    check "X10: idle window '$value' quietly disables the sweep" \
      'swept && no_idle_sweep && ! capfired && ! grep -Eq "idle sweep:|IDLE_UNTIL_SEC" "$WORK/logger.log"'
  done
  wfresh; GITEA_CLEANUP_IDLE_UNTIL_SEC=abc xrun 0 81
  check "X10: malformed idle window warns once in band and cannot unfilter the prune" \
    'swept && no_idle_sweep && ! capfired && idle_log_once "IDLE_UNTIL_SEC=.*abc"'
  for pct in 74 88; do
    wfresh; GITEA_CLEANUP_IDLE_UNTIL_SEC=abc xrun 0 "$pct"
    check "X10: malformed idle window is silent at ${pct}%" \
      'swept && no_idle_sweep && ! grep -Eq "idle sweep:|IDLE_UNTIL_SEC" "$WORK/logger.log"'
  done
  wfresh; MOCK_MV_FAIL=1 xrun 0 81
  check "X11: cannot persist the hold, no stop or idle sweep" 'swept && no_idle_sweep'
  wfresh; MOCK_IDLE_PRUNE_FAIL=1 xrun 0 81
  check "X12: a failed prune still releases the runner" 'idle_pruned && calls_has "systemctl start" && [ "$(wkey runner_held)" = 0 ]'
  xrun 0 81
  check "X12: a failed prune still consumes the cooldown" 'swept && no_idle_sweep && is_num_t "$(wkey idle_sweep_last)"'

  wfresh; MOCK_IDLE_STAMP_FAIL=1 xrun 0 81
  check "X13: only the cooldown write fails after the hold, no stop or short prune" \
    'calls_line "failed idle_sweep_last write" && swept && no_idle_sweep && ! calls_has "systemctl start" && [ -z "$(wkey idle_sweep_last)" ]'
  check "X13: release sees the still-active runner and clears the hold" \
    '[ "$(cat "$WORK/runner.state")" = active ] && [ "$(wkey runner_held)" = 0 ]'

  wfresh; MOCK_IDLE_STAMP_FAIL=1 MOCK_HOLD_CLEAR_FAIL=1 xrun 0 81
  check "X13b: cooldown and hold clear both fail, runner still active with a persisted hold" \
    'calls_line "failed idle_sweep_last write" && calls_line "failed runner_held clear" && no_idle_sweep &&
     [ "$(cat "$WORK/runner.state")" = active ] && [ "$(wkey runner_held)" = 1 ] && [ -z "$(wkey idle_sweep_last)" ]'
  KEEP_RUNNER_STATE=1 xrun 0 81
  check "X13b: recovery clears the hold and skips an otherwise eligible sweep" \
    'swept && no_idle_sweep && [ "$(wkey runner_held)" = 0 ] && [ -z "$(wkey idle_sweep_last)" ]'
  check "X13b: recovery gate logs once" 'idle_log_once "recovery pending"'

  wfresh; MOCK_START_FAIL=1 MOCK_PCT_AFTER_IDLE=80 xrun 0 81
  check "X14: failed restart after the idle prune keeps the hold" \
    'idle_pruned && calls_has "systemctl start" && [ "$(cat "$WORK/runner.state")" = failed ] && [ "$(wkey runner_held)" = 1 ]'
  # shellcheck disable=SC2034 # Read by check via eval after recovery.
  stamp="$(wkey idle_sweep_last)"
  KEEP_RUNNER_STATE=1 xrun 0 81
  in_order "X14: recovery restarts the failed runner before the ordinary sweep" \
    "runner is-active failed" "systemctl start --no-block gitea-act-runner.service" "docker image prune -af --filter until=21600s"
  check "X14: recovery starts the unit without a second idle sweep" \
    '[ "$(cat "$WORK/runner.state")" = active ] && no_idle_sweep && [ "$(wkey idle_sweeps_total)" = 1 ]'
  check "X14: recovery takes precedence over cooldown" 'idle_log_once "recovery pending"'
  # The queued start is confirmed on the following tick. Only then can cooldown be the sole gate.
  KEEP_RUNNER_STATE=1 xrun 0 81
  check "X14: active confirmation clears the marker without another hold" 'no_idle_sweep && [ "$(wkey runner_held)" = 0 ]'
  KEEP_RUNNER_STATE=1 xrun 0 81
  check "X14: original cooldown still applies after recovery" \
    'is_num_t "$stamp" && [ "$(wkey idle_sweep_last)" = "$stamp" ] && no_idle_sweep && [ "$(wkey idle_sweeps_total)" = 1 ]'

  wfresh; BEACON=1 TEXTDIR="$BEACONDIR" MOCK_PCT_AFTER_IMAGE=81 MOCK_PCT_AFTER_IDLE=78 xrun 0 85
  check "X15: only the idle prune delta reaches state and beacon" \
    'idle_pruned && [ "$(wkey idle_sweep_freed)" = 3 ] && [ "$(beacon_field idle_sweep_freed_percent)" = 3 ] && [ "$(beacon_field idle_sweeps_total)" = 1 ]'
  xrun 0 81
  check "X15: ordinary cooldown logs seconds left once" 'swept && no_idle_sweep && idle_log_once "cooling down.*[1-9][0-9]*s left"'
  age_idle_sweep 3600
  BEACON=1 TEXTDIR="$BEACONDIR" MOCK_PCT_AFTER_IDLE=82 xrun 0 81
  check "X15: a productive sweep permits another at one hour" 'idle_pruned && [ "$(wkey idle_sweeps_total)" = 2 ]'
  check "X15: a disk increase replaces prior progress with zero in state and beacon" \
    '[ "$(wkey idle_sweep_freed)" = 0 ] && [ "$(beacon_field idle_sweep_freed_percent)" = 0 ]'
  age_idle_sweep 7200
  HOLDCOOL=1800 MOCK_PCT_AFTER_IDLE=80 xrun 0 81
  check "X15: back-off scales with the configured interval and a one-point gain ends it" \
    'idle_pruned && [ "$(wkey idle_sweep_freed)" = 1 ]'
  age_idle_sweep 1800
  HOLDCOOL=1800 MOCK_PCT_AFTER_IDLE=x xrun 0 81
  check "X15: one interval after a gain, unreadable post-prune disk claims no progress" \
    'idle_pruned && [ "$(wkey idle_sweep_freed)" = 0 ]'

  # As in L7, the critical path enters the band after the ordinary prune and the job signal disappears.
  wfresh; HEALSTATE="$WSTATE" HOLDPCT=0 PEER_SERVICES_OVERRIDE=none IDLEWAIT=0 MOCK_BUSY_UNTIL=image MOCK_PCT_AFTER_IMAGE=81 run_case 1 95
  check "X16: mid-job gate logs once when pressure drops into the band" 'swept && no_idle_sweep && idle_log_once "mid-job"'
}
unset WSTATE

echo
if [ "$fails" -eq 0 ]; then echo "ALL PASS"; exit 0; else echo "$fails CHECK(S) FAILED"; exit 1; fi
