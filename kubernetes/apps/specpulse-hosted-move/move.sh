#!/bin/bash
# The move of a SpecPulse database from its SQLite file to PostgreSQL (application issue #168), run by reviewed Jobs and by
# nobody's hand: of specpulse.chifor.me by those of apps/specpulse-move, of one hosted workspace by those of
# apps/specpulse-hosted-move. docs/runbooks/specpulse-postgresql-cutover.md and specpulse-hosted-postgresql-cutover.md say
# which Job runs when, what each last line means and what to merge after a failure.
#
#   move.sh preflight   reads the target and the image; no write. Beside the running site, days earlier. With MOVE_FILE
#                       also the file and the room on its volume, which is mounted read-only
#   move.sh source      reads the file's side, beside the running site and with its volume mounted read-only: the time
#                       is clear of the cluster's weekly backup, the file is of the image's schema and has an
#                       administrator, the volume has room, nothing runs, waits or holds the lease, and the site's own
#                       backup has a fresh copy, whose name and digest it prints. No write, no lock, nothing stopped.
#                       Once days earlier, and again in the window, after the backup off the volume and before the move
#   move.sh move        the whole move, with the site at 0 replicas. Goes on after the last finished step. At its end the
#                       old file leaves its place, and the application may read the new database and not write it
#   move.sh compare     after the switch: waits until the site's server has signed in, then the pages' data again,
#                       against the digests that the move noted. Reads only
#   move.sh resume      the pages once more, then writes are let in and work goes on. THE POINT OF NO RETURN. One that
#                       was ended between those two has let the writes in: the next one finds that and only lets work
#                       go on
#   move.sh back        with the site at 0 replicas: the old file goes back to its place, and work goes on there. Says how
#                       much was written to PostgreSQL, and refuses if that is not what the pull request accepted. Where
#                       the database may have been opened and the count cannot be had, that is `unknown`, never 0
#   move.sh tidy        days later: the digests of the old file and of its copy once more. Changes nothing
#
# What it prints: step names, seconds, digests, counts, and the product's own lines, which hold no value of a row. The
# output of the commands that print data is only ever hashed. No password or key is in an argument: the commands get the
# PATH of a mounted file, and the one that takes the site's key from its environment gets it there alone.
#
# The last line, also the pod's termination message, is <MODE>_OK .. or <MODE>_FAILED step=<name> exit=<n>.
set -euo pipefail
umask 077

MODE="${1:-}"
LIB="${MOVE_LIB:-/opt/specpulse-move}"
DATA="${MOVE_DATA:-/data}"
RUN="${MOVE_RUN:-/run/specpulse-move}" # the mounted Secrets
TERMINATION="${MOVE_TERMINATION:-/dev/termination-log}"
LEASE_WAIT="${MOVE_LEASE_WAIT:-130}" # a lease is stale after 120 s without a heartbeat

PG_HOST="${PG_HOST:-}" PG_PORT="${PG_PORT:-5432}" PG_DATABASE="${PG_DATABASE:-}"
OWNER_ROLE="${OWNER_ROLE:-}" APPLICATION_ROLE="${APPLICATION_ROLE:-}"
OTHER_ROLES="${OTHER_ROLES:-}" # "role=kind ..": the server's own roles, which `migrate` must be told of
MOVE_ID="${MOVE_ID:-}" RESET="${RESET:-}"
# What a pull request accepts, in the figure that the refusal before it told: transactions that wrote to PostgreSQL.
ACCEPT_LOSS="${ACCEPT_LOSS:-}"       # `back` leaves them behind
ACCEPT_WRITTEN="${ACCEPT_WRITTEN:-}" # `resume` goes on over them
REHEARSAL="${REHEARSAL:-}"           # `tidy`: the record of the restore rehearsal
# Set for a hosted workspace only; without them nothing below differs.
MOVE_FILE="${MOVE_FILE:-}"       # the file's name in $DATA
WINDOW_START="${WINDOW_START:-}" # `move`: as 20260101T200000Z; none begins later than the window's three hours after it
TENANT="${TENANT:-}"             # <realm>:<generation>, as which the database is marked. Never printed
SPARE_COPY="${SPARE_COPY:-}"     # the copy that was made for the backup off the volume; `move` removes it for the room
# `source` alone.
# Velero's weekly backup of the cluster reads the site's volume. It refuses from WEEKLY_BEFORE minutes ahead of that
# schedule's time until WEEKLY_AFTER minutes past it. The site's own weekly analysis (Sundays 04:00 UTC) begins inside
# that time; one that still runs after it is refused as work that runs.
WEEKLY_SCHEDULE="${WEEKLY_SCHEDULE:-0 3 * * 0}"         # as kubernetes/apps/backup/velero/helmrelease.yaml has it, UTC
WEEKLY_BEFORE="${WEEKLY_BEFORE:-60}"
WEEKLY_AFTER="${WEEKLY_AFTER:-180}"
RESTORE_POINT_MAX_AGE="${RESTORE_POINT_MAX_AGE:-93600}" # seconds: the nightly backup's copy, and two hours
HOOK_WAIT="${HOOK_WAIT:-0}"                             # seconds to wait for the copy of a backup's hook; 0: none is awaited
SITE_WAIT="${SITE_WAIT:-300}"                           # `compare`: seconds to wait for the site's server to sign in
STOP_REASON="move to PostgreSQL"                        # what the move's stop of the work says; the rows carry it over
ENDS_AFTER="${MOVE_ENDS_AFTER:-}"                       # seconds after its start at which the script ends itself; none: never
export PYTHONUNBUFFERED=1 PG_HOST PG_PORT PG_DATABASE OWNER_ROLE APPLICATION_ROLE OTHER_ROLES TENANT

LIVE="$DATA/${MOVE_FILE:-specpulse.db}"
KEPT="$DATA/before-postgresql"
D="$KEPT/$MOVE_ID"
COPY="$D/specpulse.db"
OLD="$D/specpulse-live.db" # where the old file is from the end of the move on; `back` alone takes it back
OWNER_PASSWORD="$RUN/owner/password"
APPLICATION_PASSWORD="$RUN/application/password"
SECRET_KEY="$RUN/key/secret-key"
export OWNER_PASSWORD APPLICATION_PASSWORD
T="postgresql://$PG_HOST:$PG_PORT/$PG_DATABASE?user=$OWNER_ROLE"
A="postgresql://$PG_HOST:$PG_PORT/$PG_DATABASE?user=$APPLICATION_ROLE"
UNMARKED=(--db-password-file "$OWNER_PASSWORD")
OWNER=("${UNMARKED[@]}" --tenant "$TENANT") # refused by a database that is another workspace's, or nobody's
APPLICATION=(--db-password-file "$APPLICATION_PASSWORD")

STEP=start

say() { printf '%s\n' "$*"; }

end() { # end <exit code> <last line>
  trap - TERM INT EXIT USR1
  if [ -n "${WATCH:-}" ]; then kill "$WATCH" 2> /dev/null || true; fi
  say "$2"
  printf '%s\n' "$2" > "$TERMINATION" 2> /dev/null || true
  exit "$1"
}

name() { printf '%s' "${MODE:-none}" | tr '[:lower:]' '[:upper:]'; }

fail() { # fail <exit code of what failed> [why]
  if [ -n "${2:-}" ]; then say "error: $2"; fi
  end 1 "$(name)_FAILED step=$STEP exit=$1"
}

stopped_from_outside() { # the Job's deadline, or a deletion
  trap '' TERM INT
  kill -TERM 0 2> /dev/null || true
  wait || true
  if [ "$MODE" = resume ] && [ "$STEP" = resume ]; then
    say "note: the application can perhaps write already, and work is still stopped. The database counts as written to"
    say "note: from here on. A new number of this Job finds that and lets work go on; the way back counts the loss"
  fi
  fail 143 "the pod was told to stop"
}
trap stopped_from_outside TERM INT
trap 'fail "$?" "an unexpected end of the script"' EXIT

# The deadline of a Job deletes its pod, and the pod's log and last line go with it. So the Job tells the script a time
# below its deadline (MOVE_ENDS_AFTER, counted from the script's start), and the script ends itself then, as it would
# on the signal: the pod stays, as Failed, with the step in its last line. A pod that started later than the difference
# after its Job was made meets the Job's deadline first: then there is no pod to read, and no line.
ended_by_itself() {
  say "note: this run ended itself $ENDS_AFTER s after its start, before the deadline of its Job: the pod and this log stay"
  stopped_from_outside
}
if [ -n "$ENDS_AFTER" ]; then
  if [[ ! "$ENDS_AFTER" =~ ^[1-9][0-9]*$ ]]; then fail 2 "MOVE_ENDS_AFTER must be a whole number of seconds"; fi
  trap ended_by_itself USR1
  (
    sleep "$ENDS_AFTER" &
    napping=$!
    trap 'kill "$napping" 2> /dev/null; exit 0' TERM
    wait "$napping" && kill -USR1 "$$"
  ) > /dev/null 2>&1 &
  WATCH=$!
fi

# The product's lines hold no value of a row. The traceback of an error that it did not expect could, in the words of the
# database for example: of that only the kinds of the errors are shown.
shown() {
  local line hidden=no
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in "Traceback (most recent call last):"*) hidden=yes; say "a traceback, not shown" ;; esac
    if [ "$hidden" = no ]; then
      say "$line"
    elif [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Refused|Interrupt))(:|$) ]]; then
      say "its error: ${BASH_REMATCH[1]}"
    fi
  done
}

# Every command runs in the background and is waited for: a shell that waits in the foreground would see the Job's
# deadline only when the command has ended. The exit code of the command is the function's.
run() {
  local code=0
  { "$@" < /dev/null 2>&1 | shown; } &
  wait "$!" || code=$?
  return "$code"
}

must() { # the command, or the end of the Job
  local code=0
  run "$@" || code=$?
  if [ "$code" -ne 0 ]; then fail "$code"; fi
}

checks() { python3 "$LIB/checks.py" "$@"; }

# ---- the marks -------------------------------------------------------------------------------------------------------

marked() { [ -e "$D/$1.done" ]; }

mark() {
  date -u +%Y-%m-%dT%H:%M:%SZ > "$D/.$1.new"
  mv -f -- "$D/.$1.new" "$D/$1.done"
  sync "$D/$1.done" "$D"
}

step() { # step <name>: runs do_<name> unless its mark is there
  STEP="$1"
  if marked "$1"; then
    say "step $1: done before, at $(cat "$D/$1.done")"
    return
  fi
  local began=$SECONDS
  say "step $1: begins $(date -u +%H:%M:%SZ)"
  "do_$1"
  mark "$1"
  say "step $1: done seconds=$((SECONDS - began))"
}

# ---- files and their digests -----------------------------------------------------------------------------------------

sha() { sha256sum < "$1" | cut -d ' ' -f 1; }

# The old file has two places: its own, and $OLD. Its parts are renamed one by one on the same volume, the main file last
# on the way out and first on the way back. So a kill in between never leaves the main file in $OLD while a part of it is
# still in its own place, and each part is looked for in both.
place() { # place <suffix>: where this part of the old file is now
  if [ -e "$OLD$1" ]; then printf '%s' "$OLD$1"; else printf '%s' "$LIVE$1"; fi
}

live_sums() { # the old file as `sha256sum -c` finds it in $D at the end; an empty -wal counts as none
  local main log
  main="$(place "")" log="$(place -wal)"
  printf '%s  specpulse-live.db\n' "$(sha "$main")"
  if [ -s "$log" ]; then printf '%s  specpulse-live.db-wal\n' "$(sha "$log")"; fi
}

one_place() { # beside the set-aside file nothing may stand in the old place
  local suffix
  if [ ! -e "$OLD" ]; then return; fi
  for suffix in "" -wal -shm -journal; do
    if [ -e "$LIVE$suffix" ]; then fail 1 "the old file is set aside, and something made $LIVE$suffix anew"; fi
  done
}

noted_live() { grep -E '  specpulse-live\.db(-wal)?$' "$D/SHA256SUMS"; }
noted_copy() { sed -n 's/  specpulse\.db$//p' "$D/SHA256SUMS"; }

settle_copy() { # reading the copy leaves an empty -wal and a -shm, beside which `db export` refuses it
  if [ -s "$COPY-wal" ] || [ -e "$COPY-journal" ]; then fail 1 "something wrote to the copy"; fi
  rm -f -- "$COPY-wal" "$COPY-shm"
  if [ "$(sha "$COPY")" != "$(noted_copy)" ]; then fail 1 "the copy is not what SHA256SUMS says"; fi
}

lock() { # two Jobs of this script never work at once: a replaced one can still be ending
  mkdir -p "$KEPT"
  exec 9>> "$KEPT/.lock"
  if ! flock -w 120 9; then fail 1 "another Job of the move is at work"; fi
}

stray_copies() { # `backup` writes to .specpulse.db.<8 characters>.tmp; a kill leaves it, as large as the whole copy
  local one
  for one in "$D"/.specpulse.db.????????.tmp "$D"/.specpulse.db.????????.tmp-{wal,shm,journal}; do
    if [ -f "$one" ]; then
      say "removed $one, of a copy that was killed"
      rm -f -- "$one"
    fi
  done
}

spare_parts() { # the whole names; no other file is ever meant
  if [ -n "$SPARE_COPY" ]; then printf '%s\n' "$KEPT/$SPARE_COPY"{,-wal,-shm,-journal}; fi
}

remove_spare() { # it is in the store off the volume, and the move makes its own copy of the stopped file
  local one
  for one in $(spare_parts); do
    if [ -f "$one" ]; then
      say "removed $one, which was made for the backup off the volume"
      rm -f -- "$one"
    fi
  done
}

in_window() { # what was checked for the window (the offline set, the copy off the volume) is too old after it
  if [ -z "$WINDOW_START" ] || marked copy || [ -e "$OLD" ]; then return; fi
  if [[ ! "$WINDOW_START" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then fail 2 "WINDOW_START must be a time as 20260101T200000Z"; fi
  local w="$WINDOW_START" start
  start="$(date -u -d "${w:0:4}-${w:4:2}-${w:6:2}T${w:9:2}:${w:11:2}:${w:13:2}Z" +%s)" || fail 2 "WINDOW_START is no time"
  if [ "$(date -u +%s)" -gt $((start + 3 * 3600)) ]; then
    fail 1 "the window of $WINDOW_START is over. Nothing was changed. A new WINDOW_START, here and in its gate"
  fi
}

identifier() { # identifier <value> <name>
  case "$1" in '' | *[!a-z0-9-]*) fail 2 "$2 must be lower-case letters, digits and hyphens" ;; esac
}

# ---- what is checked before anything is changed ----------------------------------------------------------------------

access() { # the roles, as `migrate --for-import` takes them; the site's own `migrate` names the same ones
  ACCESS=(--app-role "$APPLICATION_ROLE")
  local pair
  for pair in $OTHER_ROLES; do
    # `server` gives nothing, `connect` the right to connect to the database and nothing else. Any other kind gives
    # rights that naming the role again does not take back. The superuser is never named.
    case "$pair" in
      postgres=*) fail 2 "OTHER_ROLES must not name postgres" ;;
      ?*=server | ?*=connect) ACCESS+=(--access "$pair") ;;
      *) fail 2 "OTHER_ROLES may hold only <role>=server and <role>=connect" ;;
    esac
  done
}

state_of_target() { # empty, foreign, waiting, loaded, verified or open
  local code=0
  STATE="$(checks state)" || code=$?
  if [ "$code" -ne 0 ]; then fail "$code" "the state of the target could not be read"; fi
}

target_checks() {
  access
  must checks image
  must checks target "$1"
  state_of_target
  say "target: $STATE"
  if [ "$STATE" = empty ]; then
    # The product's own judgement of the server, the database and the roles. It changes nothing.
    must specpulse migrate --db "$T" --plan --timeout 60 "${ACCESS[@]}" "${UNMARKED[@]}"
  fi
}

file_checks() {
  one_place
  local now log
  now="$(place "")" log="$(place -wal)"
  if [ ! -f "$now" ]; then fail 1 "$LIVE is missing"; fi
  must checks file "$now"
  if [ -e "$LIVE.release.json" ]; then
    say "note: the release poll's file exists; on PostgreSQL that poll turns itself off without a message"
  fi
  local size free need one
  size="$(stat -c %s "$now")"
  if [ -e "$log" ]; then size=$((size + $(stat -c %s "$log"))); fi
  free="$(df -PB1 "$DATA" | awk 'NR==2{print $4}')"
  for one in $(spare_parts); do # `move` has removed it by now, and the preflight says what it will find
    if [ -e "$one" ]; then free=$((free + $(stat -c %s "$one"))); fi
  done
  need=$((2 * size))
  if marked copy || [ -e "$OLD" ]; then need=$((size / 4)); fi # what is left to do writes no second copy
  say "volume: $free bytes free, $need needed, the file has $size"
  if [ "$free" -lt "$need" ]; then fail 1 "not enough free space on the volume"; fi
}

owned_target() { # whose rows are in the target
  if [ "$STATE" = foreign ]; then fail 1 "the target holds something that is not this product's"; fi
  if [ -n "$RESET" ]; then
    # Only a target that is not verified yet is given up. After that the way on is a new, empty database.
    local one
    for one in verify open; do
      if [ -e "$KEPT/$RESET/$one.done" ]; then fail 2 "RESET is refused: $RESET has the mark of $one"; fi
    done
    case "$STATE" in verified | open) fail 2 "RESET is refused: the target is $STATE" ;; esac
    if [ "$STATE" != empty ] && [ ! -e "$KEPT/$RESET/target.begun" ]; then
      fail 1 "RESET names $RESET, and nothing says that it began to fill the target"
    fi
  elif [ "$STATE" != empty ] && [ ! -e "$D/target.begun" ]; then
    fail 1 "the target is not empty, and this move ($MOVE_ID) did not fill it"
  elif [ "$STATE" = empty ] && marked schema; then
    fail 1 "the target is empty, and this move had made its schema: another server, or a reset by another move"
  fi
}

copy_is_current() { # a copy of an earlier try counts only while the live file is what it was then
  if ! marked copy && [ ! -e "$OLD" ]; then return; fi # the file is set aside only after its copy, so there is one
  if [ "$(live_sums)" != "$(noted_live)" ]; then
    fail 1 "the live file has changed since its copy: the site worked on it. A new MOVE_ID, and a new database or RESET=$MOVE_ID"
  fi
  settle_copy
  say "copy: made before, and the live file is still what it was then"
}

# ---- the steps of the move -------------------------------------------------------------------------------------------

do_stop() {
  if [ -e "$OLD" ]; then say "the old file is set aside: its work was stopped before that"; return; fi
  must specpulse work stop --db "$LIVE" --reason "$STOP_REASON"
  local code=0
  run specpulse work drain --db "$LIVE" --timeout 60 || code=$?
  if [ "$code" -eq 1 ]; then
    # An analysis that the site's own stop cut off leaves a lease that no waiting ends. No process can be alive that
    # writes this file: the site has 0 replicas, and this Job cannot be scheduled beside its pod.
    say "not drained: waiting $LEASE_WAIT s for the lease to be stale"
    run sleep "$LEASE_WAIT"
    must specpulse work interrupt --processes-stopped --db "$LIVE"
    must specpulse work drain --db "$LIVE" --timeout 60
  elif [ "$code" -ne 0 ]; then
    fail "$code"
  fi
}

do_copy() {
  if [ -e "$OLD" ]; then say "the old file is set aside: its copy was made before that"; return; fi
  rm -f -- "$COPY-wal" "$COPY-shm" # of an unfinished try: `backup` refuses a target that has them
  must specpulse backup --db "$LIVE" --to "$COPY" --replace
  { printf '%s  specpulse.db\n' "$(sha "$COPY")" && live_sums; } > "$D/.sums.new"
  mv -f -- "$D/.sums.new" "$D/SHA256SUMS"
  sync "$COPY" "$D/SHA256SUMS" "$D"
  sed 's/^/sha256 /' "$D/SHA256SUMS"
}

reset() { # only by RESET=<the MOVE_ID whose rows are given up>; between the copy and the schema
  STEP=reset
  if [ -z "$RESET" ]; then return; fi
  # A reset is once for each Job: a later try of the same move has no RESET and goes on from the marks.
  say "step reset: gives up the rows of $RESET"
  if [ "$STATE" != empty ]; then must checks drop; fi # it looks again, in its transaction, that nothing is verified
  local one
  for one in schema tenant load post index verify open figures pages proof aside; do rm -f -- "$D/$one.done"; done
  if [ "$RESET" != "$MOVE_ID" ] && [ -e "$KEPT/$RESET/target.begun" ]; then
    mv -f -- "$KEPT/$RESET/target.begun" "$KEPT/$RESET/target.given-up-to-$MOVE_ID"
  fi
  sync "$D"
  STATE=empty
  say "step reset: done"
}

do_schema() {
  date -u +%Y-%m-%dT%H:%M:%SZ > "$D/target.begun"
  sync "$D/target.begun" "$D"
  case "$STATE" in
    loaded | verified | open) # the mark was lost after a load; `db export` compares whose rows they are
      say "the target holds rows already: its schema is not made again"
      return
      ;;
  esac
  local whose=("${UNMARKED[@]}")
  if marked tenant; then whose=("${OWNER[@]}"); fi # only the mark of this step was lost
  must specpulse migrate --db "$T" --for-import "${ACCESS[@]}" "${whose[@]}"
}

# Whose database it is, written by its owner once it has a schema and before a row is in it. It comes after `migrate`, which
# gives the roles their right to connect, and gives none in a marked database. The site opens no database without it.
do_tenant() { must checks mark; }

# Whether the target is past the steps before `verify`, though the mark of one of them was lost. None of them may run
# then: the first ones are refused, and a rebuilt index makes a verified target worthless and an opened one written.
past_verify() {
  state_of_target
  case "$STATE" in verified | open) say "the target is $STATE already: this step is not run again" ;; *) return 1 ;; esac
}

do_load() {
  if past_verify; then return; fi
  must specpulse db export --db "$COPY" --to "$T" --standbys 0 --others-removed "${OWNER[@]}"
}

do_post() {
  if past_verify; then return; fi
  must specpulse db post-load --to "$T" "${OWNER[@]}"
}

do_index() {
  if past_verify; then return; fi
  if marked verify || marked open; then fail 2 "the index is never rebuilt after \`verify\`, and its mark is there"; fi
  must specpulse db rebuild-fulltext --db "$T" "${OWNER[@]}"
}

do_verify() {
  state_of_target
  if [ "$STATE" = open ]; then
    say "the database is open already, which it can only be once verified"
    return
  fi
  must specpulse db verify --db "$COPY" --to "$T" "${OWNER[@]}"
}

do_open() {
  date -u +%Y-%m-%dT%H:%M:%SZ > "$D/open.begun" # from here on `back` asks the target what was written
  sync "$D/open.begun" "$D"
  # Before the application is admitted: its role may read this database and not write it, until `resume`. The work switch
  # does not stop a person's save, an agent's request or the copy of the release policy; this stops them all.
  must checks writes refuse
  state_of_target
  if [ "$STATE" = open ]; then
    say "the database is open already"
    return
  fi
  # The product makes the directory by which the web knows a moved workspace, beside the old file and before it
  # admits anybody; with a workspace's mark it opens no loaded database without being told the file.
  must specpulse db open --to "$T" --standbys 0 --others-removed "${OWNER[@]}" --moved-from "$LIVE"
}

# The digest of what a command prints, and never the output: it holds the site's data. What it says on stderr could too,
# so of that only the kind of the last error is told.
hashed() { # hashed <command..>: sets FOUND to "<sha256> bytes=<n> lines=<n>"
  local code=0 errors="${TMPDIR:-/tmp}/errors.$$" out="${TMPDIR:-/tmp}/digest.$$"
  { "$@" < /dev/null 2> "$errors" | checks digest > "$out"; } &
  wait "$!" || code=$?
  FOUND="$(cat "$out")"
  if [ "$code" -ne 0 ]; then
    say "stderr: $(wc -l < "$errors") lines, not shown; the last begins with $(tail -n 1 "$errors" \
      | grep -oE '^[A-Za-z_.]+' || echo nothing)"
  fi
  rm -f -- "$errors" "$out"
  if [ "$code" -ne 0 ]; then fail "$code"; fi
}

with_key() { SPECPULSE_SECRET_KEY="$(cat "$SECRET_KEY")" "$@"; } # called in a child only, so nothing else gets the key

same() { # same <what> <of the copy> <of the target>
  if [ "$2" != "$3" ]; then
    say "FIGURES $1 sha256 $2 | $3 DIFFERENT"
    fail 1 "the copy and the target do not give the same $1"
  fi
  say "FIGURES $1 sha256 $2 same"
}

do_figures() {
  local of_copy
  hashed specpulse report --preset all --db "$COPY"
  of_copy="$FOUND"
  hashed specpulse report --preset all --db "$A" "${APPLICATION[@]}"
  same report "$of_copy" "$FOUND"
  hashed with_key specpulse runs --last 1000 --json --db "$COPY"
  of_copy="$FOUND"
  hashed with_key specpulse runs --last 1000 --json --db "$A" "${APPLICATION[@]}"
  same runs "$of_copy" "$FOUND"
  settle_copy
}

# The data of the pages Dashboard, Runs, Validation and Quality, as the site's own code gives it to its interface for
# the first administrator: a line for each page with its status, digest and size. `now` is the same moment each time.
pages_of() { # pages_of <file> <now> <checks.py's arguments..>
  local file="$1" now="$2" code=0
  shift 2
  with_key python3 "$LIB/checks.py" pages --now "$now" "$@" > "$file" < /dev/null &
  wait "$!" || code=$?
  if [ "$code" -ne 0 ]; then fail "$code"; fi
}

do_pages() {
  local now
  now="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"
  pages_of "$D/.pages.copy" "$now" --db "$COPY"
  pages_of "$D/.pages.target" "$now" --db "$A" --password-file "$APPLICATION_PASSWORD"
  settle_copy
  sed 's/^/PAGES copy   /' "$D/.pages.copy"
  sed 's/^/PAGES target /' "$D/.pages.target"
  if ! cmp -s "$D/.pages.copy" "$D/.pages.target"; then fail 1 "the pages do not have the same data"; fi
  printf '%s\n' "$now" > "$D/pages.now"
  mv -f -- "$D/.pages.copy" "$D/pages.sha256"
  rm -f -- "$D/.pages.target"
}

do_proof() { must specpulse db verify --unwritten --to "$T" "${OWNER[@]}"; }

# The old file leaves its place, so that no container and no command opens it by accident. It stays what it was.
do_aside() {
  local suffix
  if [ "$(live_sums)" != "$(noted_live)" ]; then fail 1 "the old file is not what it was at its copy"; fi
  for suffix in -wal -shm ""; do
    if [ -e "$LIVE$suffix" ]; then mv -n -- "$LIVE$suffix" "$OLD$suffix"; fi
  done
  sync "$D" "$DATA"
  one_place
  if [ ! -f "$OLD" ]; then fail 1 "the old file is not in $D"; fi
  say "the old file is set aside: $OLD"
}

# ---- the modes -------------------------------------------------------------------------------------------------------

whole() { # whole <value> <name>: a count of seconds or minutes
  case "$1" in '' | *[!0-9]*) fail 2 "$2 must be a whole number" ;; esac
}

at_rest() { # the product's own word on the work in the file. It ends with 1 while work goes on; the answer is its JSON
  local code=0 seen="${TMPDIR:-/tmp}/status.$$" errors="${TMPDIR:-/tmp}/errors.$$"
  { specpulse work status --json --db "$LIVE" < /dev/null > "$seen" 2> "$errors"; } &
  wait "$!" || code=$?
  if [ "$code" -gt 1 ] && [ ! -s "$LIVE-wal" ]; then
    # While no connection of the site is open, the file has no journal beside it, and on a volume that is mounted
    # read-only none can be made: the command cannot open the file. All of its data is in the main file then.
    rm -f -- "$seen" "$errors"
    say "no connection of the site holds the file's journal, which is empty or gone: the file is read as it stands"
    must checks idle --as-it-stands "$LIVE"
    return
  fi
  shown < "$errors"
  rm -f -- "$errors"
  if [ "$code" -gt 1 ]; then
    rm -f -- "$seen"
    fail "$code" "the work in the file could not be read"
  fi
  code=0
  run checks idle "$seen" || code=$?
  rm -f -- "$seen"
  if [ "$code" -ne 0 ]; then fail "$code"; fi
}

newest_copy() { # sets POINT to "restore_point=<name> sha256=<digest> bytes=<n>", of the site's own backup
  local code=0 out="${TMPDIR:-/tmp}/point.$$" now=()
  if [ -n "${MOVE_NOW:-}" ]; then now=(--now "$MOVE_NOW"); fi
  { checks restore-point "$DATA/backups" --max-age "$RESTORE_POINT_MAX_AGE" --hook-wait "$HOOK_WAIT" "${now[@]}" \
    < /dev/null 2>&1 | tee "$out" | shown; } &
  wait "$!" || code=$?
  POINT="$(sed -n 's/^RESTORE_POINT //p' "$out")"
  rm -f -- "$out"
  if [ "$code" -ne 0 ]; then fail "$code"; fi
  if [[ ! "$POINT" =~ ^restore_point=[A-Za-z0-9.-]+\ sha256=[0-9a-f]{64}\ bytes=[0-9]+$ ]]; then
    fail 1 "the restore point was not told"
  fi
}

mode_source() { # /data is mounted read-only, beside the site's pod, which runs
  local now=()
  if [ -n "${MOVE_NOW:-}" ]; then now=(--now "$MOVE_NOW"); fi
  STEP=window
  whole "$WEEKLY_BEFORE" WEEKLY_BEFORE
  whole "$WEEKLY_AFTER" WEEKLY_AFTER
  whole "$RESTORE_POINT_MAX_AGE" RESTORE_POINT_MAX_AGE
  whole "$HOOK_WAIT" HOOK_WAIT
  must checks weekly --schedule "$WEEKLY_SCHEDULE" --before "$WEEKLY_BEFORE" --after "$WEEKLY_AFTER" "${now[@]}"
  STEP=file
  file_checks
  must checks administrator "$LIVE"
  STEP=idle
  at_rest
  STEP=restore-point
  newest_copy
  end 0 "SOURCE_OK $POINT"
}

mode_preflight() {
  STEP=target
  target_checks beside-the-site
  if [ "$STATE" != empty ]; then fail 1 "the target is not empty"; fi
  if [ -n "$MOVE_FILE" ]; then
    STEP=file
    file_checks
    must checks administrator "$LIVE"
  fi
  end 0 "PREFLIGHT_OK"
}

mode_move() {
  STEP=preflight
  identifier "$MOVE_ID" MOVE_ID
  if [ -n "$RESET" ]; then identifier "$RESET" RESET; fi
  lock
  if [ -e "$D/move.ok" ]; then fail 2 "the move $MOVE_ID has ended already with: $(cat "$D/move.ok"). Nothing was changed"; fi
  in_window
  target_checks alone
  stray_copies # before the look at the free space
  remove_spare
  file_checks
  owned_target
  mkdir -p "$D"
  copy_is_current
  say "step preflight: done"
  # Not by its own mark alone: until the copy is made, the site may have run again, with its work going on.
  if ! marked copy; then rm -f -- "$D/stop.done"; fi # (a file that is set aside is not stopped again)
  step stop
  step copy
  reset
  local one
  for one in schema tenant load post index verify open figures pages proof aside; do step "$one"; done
  STEP=end
  local line
  line="MOVE_OK id=$MOVE_ID sha256=$(noted_copy)"
  printf '%s\n' "$line" > "$D/.move.new"
  mv -f -- "$D/.move.new" "$D/move.ok"
  sync "$D/move.ok" "$D"
  end 0 "$line"
}

pages_are_the_same() { # /data is mounted read-only, beside the site's pod
  STEP=pages
  identifier "$MOVE_ID" MOVE_ID
  if [ ! -e "$D/move.ok" ]; then fail 1 "the move $MOVE_ID has not ended with MOVE_OK"; fi
  if [ ! -e "$OLD" ]; then fail 1 "the old file is not set aside: the way back was taken after this move"; fi
  local file="${TMPDIR:-/tmp}/pages"
  pages_of "$file" "$(cat "$D/pages.now")" --db "$A" --password-file "$APPLICATION_PASSWORD"
  sed 's/^/PAGES before /' "$D/pages.sha256"
  sed 's/^/PAGES now    /' "$file"
  if ! cmp -s "$D/pages.sha256" "$file"; then fail 1 "the pages do not have the data they had before the move"; fi
}

others_rights() { # that the server's own roles have what their kind says after the site's `migrate`, and no more
  STEP=roles
  must checks roles
}

mode_compare() {
  # No wait for a session of the site's server here, as the private site's script has it: the hosted service opens a
  # session for each look of its poll and closes it, and the workspace's own pool is made at its first request, so there
  # is none to see. Flux makes this Job only when the site's layer is Ready, which is after the pod's `migrate`.
  STEP=writes
  must checks writes refused
  others_rights
  pages_are_the_same
  end 0 "COMPARE_OK id=$MOVE_ID"
}

written() { # sets WRITTEN to the number of transactions that wrote since the database was opened, or to `unknown`
  local code=0
  WRITTEN="$(checks written)" || code=$?
  case "$code:$WRITTEN" in 0:*[!0-9]* | 0: | [!0]*) WRITTEN=unknown ;; esac
}

work_is_stopped() { # work_is_stopped <options of the database..>: sets STOPPED to yes or no
  local code=0 errors="${TMPDIR:-/tmp}/status.$$"
  STOPPED="$(specpulse work status --json "$@" < /dev/null 2> "$errors" | checks stopped)" || code=$?
  shown < "$errors"
  rm -f -- "$errors"
  # `work status` ends with 1 when work goes on; the answer is in its JSON.
  case "$STOPPED" in yes | no) ;; *) fail "$code" "the work switch could not be read" ;; esac
}

mode_resume() {
  STEP=status
  # A database that was never opened has a work switch too, and it says that work goes on.
  state_of_target
  if [ "$STATE" != open ]; then fail 1 "the target is $STATE, not open: there is nothing to resume"; fi
  work_is_stopped --db "$A" "${APPLICATION[@]}"
  # Only this script's resume sets the role's default to `off`, so that is how an earlier resume is known.
  local let_in=""
  let_in="$(checks let-in)" || fail 1 "whether an earlier resume let the application in could not be read"
  if [ "$STOPPED" = no ]; then
    # Work that goes on is the state after a resume, and only that: this Job run again finds it and changes nothing,
    # not a right and not a session. Without a resume's mark it is no state of this move: the stop was not carried
    # over, or a hand lifted it, or somebody took the right to write away since, for a repair. None of that is this
    # Job's to pass over with RESUME_OK, and none of it is its to change.
    if [ "$let_in" != yes ]; then
      fail 1 "work is not stopped, and no resume of this move let the application in. Nothing was changed"
    fi
    say "work goes on already: a resume has ended here before. Nothing was changed"
    end 0 "RESUME_OK"
  fi
  # A resume that was ended between its two changes, by a kill, the deadline or a failure after them: the application
  # may write and work is stopped. From that change on the database counts as written to: neither the pages nor
  # "nobody wrote yet" can be asked again, and nothing is taken back. This one only lets work go on.
  if [ "$let_in" = yes ]; then
    # Only the stop that the move made is lifted. After a resume that ended well the default is `off` as well: work
    # that somebody stopped since then, for a release or a repair, is theirs to resume, and a Job that Flux runs again
    # must not do it for them.
    local by_the_move=""
    by_the_move="$(specpulse work status --json --db "$A" "${APPLICATION[@]}" < /dev/null 2> /dev/null \
      | checks stopped --by "$STOP_REASON")" || true
    if [ "$by_the_move" != yes ]; then
      fail 1 "work was stopped by somebody after a resume, not by the move. Nothing was changed: it is theirs to resume"
    fi
    STEP=resume
    written
    say "an earlier resume let the application write, and did not end. This one goes on from there"
    say "WRITTEN $WRITTEN transactions since the database was opened. They are kept"
    # Once more, and it changes nothing that is done: the earlier resume may have been ended after the role's default
    # was set and before the site's older sessions were ended, and those would refuse every save for up to 30 minutes.
    must checks writes allow
    must specpulse work resume --db "$A" "${APPLICATION[@]}"
    work_is_stopped --db "$A" "${APPLICATION[@]}"
    if [ "$STOPPED" != no ]; then fail 1 "work is still stopped"; fi
    end 0 "RESUME_OK"
  fi
  others_rights
  pages_are_the_same # not left to the reader of the other Job: work stays stopped if they differ or cannot be read
  STEP=unwritten
  local code=0
  run specpulse db verify --unwritten --to "$T" "${OWNER[@]}" || code=$?
  if [ "$code" -eq 4 ]; then
    written
    say "WRITTEN $WRITTEN transactions since the database was opened, before this resume. Going on keeps them"
    if [ "$WRITTEN" = unknown ] || [ "$ACCEPT_WRITTEN" != "$WRITTEN" ]; then
      fail 4 "find out what wrote; to go on over it, a new number of this Job with ACCEPT_WRITTEN \"$WRITTEN\""
    fi
  elif [ "$code" -ne 0 ]; then
    fail "$code"
  fi
  STEP=resume
  code=0
  # The site's open sessions are ended too, so RESUME_OK means that the running site writes: no restart is needed.
  run checks writes allow || code=$?
  if [ "$code" -eq 0 ]; then run specpulse work resume --db "$A" "${APPLICATION[@]}" || code=$?; fi
  if [ "$code" -ne 0 ]; then
    run checks writes refuse || say "note: the application can write, and work is perhaps still stopped"
    fail "$code"
  fi
  work_is_stopped --db "$A" "${APPLICATION[@]}"
  if [ "$STOPPED" != no ]; then
    fail 1 "work is still stopped, and the application may write: a new number of this Job lets work go on"
  fi
  end 0 "RESUME_OK"
}

mode_back() { # with the site at 0 replicas: its pod may start on the file only once that is in its place again
  STEP=loss
  identifier "$MOVE_ID" MOVE_ID
  lock
  # Whether the database was ever opened for the application. The move's mark of it is written before the opening. It
  # is not the only witness: a mark of a later step, the file that is set aside and the server itself say it too. Where
  # one of them does, the count is asked, and a count that cannot be had is `unknown`, never 0.
  local opened=no one answer=""
  for one in "$KEPT"/*/specpulse-live.db; do
    if [ -e "$one" ] && [ "$one" != "$OLD" ]; then
      fail 2 "the old file is set aside in ${one%/*}, by another move than $MOVE_ID. Nothing was changed"
    fi
  done
  if [ -e "$D/open.begun" ]; then
    opened=yes
  else
    for one in open figures pages proof aside; do
      if marked "$one"; then opened=yes; fi
    done
    if [ -e "$OLD" ] || [ -e "$D/move.ok" ]; then opened=yes; fi
    if [ "$opened" = yes ]; then
      say "note: the mark of the opening is missing, and a later mark or the file that is set aside shows the opening"
    else
      answer="$(checks state)" || answer="no answer"
      if [ "$answer" = open ]; then
        opened=yes
        say "note: no mark of this move shows an opening, and the server says that the database is open"
      elif [ "$answer" = "no answer" ] && [ ! -e "$LIVE" ]; then
        # Only the end of a move takes the file from its place, and that is after the opening.
        opened=yes
        say "note: no mark of this move is here, the server does not answer, and the file is not in its place"
      fi
    fi
  fi
  if [ "$opened" = yes ]; then
    written
    say "LOSS $WRITTEN transactions that wrote to PostgreSQL since it was opened. The old file does not have them"
    if [ "$WRITTEN" != 0 ] && [ "$ACCEPT_LOSS" != "$WRITTEN" ]; then
      fail 3 "nothing was changed. To go back all the same: a new number of this Job with ACCEPT_LOSS \"$WRITTEN\""
    fi
  else
    say "LOSS 0: the application was never admitted to PostgreSQL (no mark of an opening; the server: $answer)"
  fi
  STEP=file
  local suffix stamp
  if [ -e "$OLD" ]; then # what stands in its place meanwhile was made by a command that missed it: kept, out of the way
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    for suffix in "" -wal -shm -journal; do
      if [ -e "$LIVE$suffix" ]; then
        say "note: $LIVE$suffix was made anew meanwhile; kept as made-anew-$stamp.db$suffix"
        mv -n -- "$LIVE$suffix" "$D/made-anew-$stamp.db$suffix"
      fi
    done
  fi
  if [ -e "$OLD" ] || [ -e "$OLD-wal" ] || [ -e "$OLD-shm" ]; then
    if [ "$(live_sums)" != "$(noted_live)" ]; then fail 1 "the old file is not what it was at the move"; fi
    # Nothing of another database may lie beside the file's place: SQLite would play a journal that it finds there into
    # the file. What was there has been moved away above; this is asked once more, before the file comes.
    for suffix in -journal -wal -shm; do
      if [ -e "$LIVE$suffix" ] && [ ! -e "$LIVE" ]; then fail 1 "$LIVE$suffix lies at the file's place, without the file"; fi
    done
    for suffix in "" -wal -shm; do
      if [ -e "$OLD$suffix" ]; then mv -n -- "$OLD$suffix" "$LIVE$suffix"; fi
    done
    rm -f -- "$D/aside.done"
    sync "$DATA" "$D"
    say "the old file is in its place again: $LIVE"
  fi
  if [ ! -f "$LIVE" ]; then fail 1 "$LIVE is missing"; fi
  STEP=status
  work_is_stopped --db "$LIVE"
  if [ "$STOPPED" = yes ]; then
    # Only the stop that the move made is lifted. This Job run again, after the site worked on its file, may find work
    # that somebody stopped since, for a release or a repair: that is theirs to resume.
    local by_the_move=""
    by_the_move="$(specpulse work status --json --db "$LIVE" < /dev/null 2> /dev/null | checks stopped --by "$STOP_REASON")" || true
    if [ "$by_the_move" != yes ]; then
      say "note: work is stopped in the file, and not by the move: it is left stopped, and is theirs to resume"
      end 0 "BACK_OK"
    fi
    STEP=resume
    must specpulse work resume --db "$LIVE"
    work_is_stopped --db "$LIVE"
    if [ "$STOPPED" != no ]; then fail 1 "work is still stopped"; fi
  else
    say "work goes on already"
  fi
  end 0 "BACK_OK"
}

mode_tidy() { # /data is mounted read-only
  STEP=tidy
  identifier "$MOVE_ID" MOVE_ID
  if [ ! -e "$D/move.ok" ]; then fail 1 "the move $MOVE_ID has not ended with MOVE_OK"; fi
  if [[ ! "$REHEARSAL" =~ ^dump=[0-9]{8}T[0-9]{6}Z\ tables=[1-9][0-9]*\ rows=[1-9][0-9]*\ result=fits\ record=[0-9]+$ ]]; then
    fail 2 "REHEARSAL does not hold the record of a restore rehearsal"
  fi
  say "rehearsal: $REHEARSAL"
  one_place
  if [ ! -f "$OLD" ]; then fail 1 "the old file is not in $D"; fi
  must sh -c 'cd "$1" && sha256sum -c SHA256SUMS' sh "$D"
  sed 's/^/sha256 /' "$D/SHA256SUMS"
  end 0 "TIDY_OK id=$MOVE_ID"
}

say "move.sh $MODE $(date -u +%Y-%m-%dT%H:%M:%SZ) script=$(sha "$LIB/move.sh" | cut -c 1-12) id=${MOVE_ID:-none} reset=${RESET:-none}"
case "$MODE" in
  preflight | move | compare | resume)
    # Not quoted: a wrong value would be the Secret's.
    if [[ ! "$TENANT" =~ ^sp-[0-9a-f]{32}:[1-9][0-9]{0,8}$ ]]; then fail 2 "TENANT is not <realm>:<generation>"; fi
    ;;
esac
case "$MODE" in
  source | preflight | move | compare | resume | back | tidy) "mode_$MODE" ;;
  *) fail 2 "no such mode" ;;
esac
