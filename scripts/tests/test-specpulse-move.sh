#!/bin/bash
# kubernetes/apps/specpulse-move/move.sh, the script of the Jobs that move specpulse.chifor.me to PostgreSQL, against a
# stub `specpulse` that keeps the state of a file and of a target and records every argument it gets. No cluster, no
# database, no docker. It proves:
#   1. the order of the commands and their arguments, and MOVE_OK; a second run after it changes nothing;
#   2. every command failing once: MOVE_FAILED with that step, no later command, and a second run that goes on there and
#      ends with MOVE_OK without repeating a finished step; the same when only the mark of a finished step was lost;
#   3. RESET: from a target without rows and a loaded one, for the same move and for a new one; refused once the target
#      is verified or open, and for one that no move began. The index is never rebuilt after `verify`, whatever is lost;
#   4. an earlier copy counts only while the live file is what it was; a target of somebody else is refused;
#   5. an analysis cut off by the stop; the Job's deadline; two Jobs at once; a full volume;
#   6. a SIGTERM and a SIGKILL in every step, and a kill between a rename of the old file and its mark: after each both ways
#      on, a second try to MOVE_OK and the way back to BACK_OK with the old file in its place as it was;
#   7. preflight, compare, resume, back and tidy, each with its refusals and its repeat; after the move nothing is at the
#      old file's place; one write between the switch and the resume, and what each way on then asks;
#   8. no password, no key and nothing of the site's data in an argument, a log or a termination message, and the site's
#      key in the environment of the commands that need it only.
#   9. what a hosted workspace has and the private site has not (MOVE_FILE): the look at the file, the room and the
#      administrator before the window, the spare copy that is taken away for its room, the window that is over; and the
#      mark that names the database's workspace (TENANT), without which the stub refuses every command, as the site would.
#  10. `source`, the look at the file's side beside the running site, where the script has that mode: it writes nothing,
#      and each thing it refuses: the weekly backup's time, a missing or foreign file, no administrator, no room, work that
#      runs, waits or holds the lease, an unfinished backfill, no copy of the site's own backup, one that is too old, and
#      in the window a backup's hook that is not seen or does not end. Its last line names the newest copy and its digest.
#  11. the one way back before the switch: after each command of the move that fails, after a comparison that differs,
#      and after the deadline or a kill in each step, `back` ends with BACK_OK, the old file is as it was, work goes on,
#      and the target is as the move left it: nothing empties it.
#  12. what the reviews of the pull requests asked for: a resume that is ended by SIGTERM or SIGKILL right after it let
#      the writes in, or between the role's default and the end of the site's older sessions, and the next one, which
#      finds that, ends those sessions, asks for no count and lets work go on; work that goes on without a resume of
#      this move, which no resume passes over; a second run that gives no right back and resumes nobody's stop; the
#      script that ends itself below its Job's deadline; a second run of every
#      Job after its good end, which changes nothing, also after the site has written; the way back where the mark of
#      the opening is lost, where the whole directory of the move is lost, where the Job names another move, and where
#      the count cannot be had: never `LOSS 0`; a journal at the file's place; the comparison that waits for the site.
# `test-specpulse-move.sh app.db [directory]` runs all of it with the parameters of a hosted workspace, on the script in
# that directory; without an argument it is the private site and its script, with none of them.
# The PostgreSQL side of checks.py is not run here: it needs a server.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SOURCE="$REPO_ROOT/${2:-kubernetes/apps/specpulse-move}"
WORK="$(mktemp -d)"
trap 'chmod -R u+w "$WORK"; rm -rf "$WORK"' EXIT
FILE="${1:-specpulse.db}"
HOSTED=() # the environment that the Jobs of apps/specpulse-hosted-move add
export REALM=""
if [ $# -gt 0 ]; then
  REALM="sp-$(printf '%032d' 7)"
  HOSTED=(MOVE_FILE="$FILE" SPARE_COPY=off-the-volume.db WINDOW_START="$(date -u +%Y%m%dT%H%M%SZ)" TENANT="$REALM:1")
fi
export REAL_CHECKS="$SOURCE/checks.py" ST="" PYTHONDONTWRITEBYTECODE=1
OWNER_WORD=owner-word-4d1f APPLICATION_WORD=application-word-77a0 KEY_WORD=site-key-9c3e
export CANARY=a-value-of-a-row-51b2

mkdir -p "$WORK/bin" "$WORK/lib"
cp "$SOURCE/move.sh" "$WORK/lib/move.sh"

cat > "$WORK/bin/specpulse" <<'STUB'
#!/bin/bash
set -u
printf '%s\n' "$*" >> "$ST/argv"
case "$1" in work | db) key="$1 $2" ;; *) key="$1" ;; esac
case "$*" in *--plan*) key="migrate plan" ;; *--unwritten*) key="db unwritten" ;; esac
case "$*" in *user=specpulse_app*) key="$key app" ;; esac
printf '%s\n' "$key" >> "$ST/keys"
if [ -n "${SPECPULSE_SECRET_KEY:-}" ]; then printf '%s\n' "$key" >> "$ST/with-key"; fi
if [ -e "$ST/hang" ] && [ "$(cat "$ST/hang")" = "$key" ]; then touch "$ST/hanging"; exec sleep 60; fi
if [ -e "$ST/fail" ] && [ "$(sed -n 1p "$ST/fail")" = "$key" ]; then
  code="$(sed -n 2p "$ST/fail")"; rm "$ST/fail"; echo "error: injected"
  printf 'Traceback (most recent call last):\n  File "x", line 1\npkg.SomeError: %s\n%s\n%s: x\n' "$CANARY" "$CANARY" "$CANARY" >&2; exit "$code"
fi
option() { local want="$1"; shift; while [ $# -gt 0 ]; do if [ "$1" = "$want" ]; then echo "$2"; return; fi; shift; done; }
db="$(option --db "$@")" to="$(option --to "$@")"
target="$(cat "$ST/target")"
refuse() { echo "error: refused by the stub ($key, target $target)"; exit 2; }
case "$db" in *@*) refuse ;; esac
# Whose database it is: the owner's commands compare it with what they are told, and a hosted one is never nobody's.
if [ "$target" = empty ]; then rm -f "$ST/tenant"; fi # everything of the owner's is gone
given="$(option --tenant "$@")" marker="$(cat "$ST/tenant" 2> /dev/null || true)"
case "$key" in
  migrate | "db "*) [ "$given" = "$marker" ] || refuse; if [ "$key" != migrate ] && [ -n "$REALM" ]; then [ -n "$marker" ] || refuse; fi ;;
  *) [ -z "$given" ] || refuse ;;
esac
case "$key" in *app | *plan | *unwritten | "db "*) ;; *) case "$db" in /*) [ -e "$db" ] || refuse ;; esac ;; esac
case "$db$to" in
  *postgresql:*) [ -s "$(option --db-password-file "$@")" ] || refuse ;;
esac
reading() { case "$db" in *before-postgresql*) : > "$db-wal"; : > "$db-shm" ;; esac; }
data() { case "$db" in /*) which=copy ;; *) which=target; [ "$target" = open ] || refuse ;; esac
  echo "{\"value\": \"$CANARY\"}"; if [ "$which" = target ] && [ -e "$ST/differ" ] && [ "$(cat "$ST/differ")" = "$key" ]; then echo other; fi; }
case "$key" in
  "work stop") touch "$ST/stopped"; echo "work is stopped" ;;
  "work drain") [ -e "$ST/stopped" ] || refuse; if [ -e "$ST/lease" ]; then echo "not drained"; exit 1; fi; echo drained ;;
  "work interrupt") rm -f "$ST/lease" ;;
  "work resume") rm "$ST/stopped"; echo resumed; echo worked >> "$db" ;;
  "work status") [ ! -e "$ST/unreadable" ] || { echo "error: the database cannot be used (OperationalError)" >&2; exit 2; }
    rest="$(cat "$ST/work" 2> /dev/null || echo '"lease": null, "running_runs": [], "run_requests": [], "schedule_fires": [], "validation_requests": [], "quality_jobs": {"queued": 0, "running": 0}, "blockers": [], "triggers_intact": true')"
    if [ -e "$ST/stopped" ]; then
      echo "{\"stopped\": true, \"reason\": \"$(cat "$ST/file-reason" 2> /dev/null || echo "move to PostgreSQL")\", $rest}"
    else echo "{\"stopped\": false, $rest}"; exit 1; fi ;;
  "work status app") [ "$target" != empty ] || refuse
    if [ "$target" != open ]; then echo '{"stopped": false}'; exit 1; fi # as the application does before the load
    if [ -e "$ST/resumed" ]; then echo '{"stopped": false}'; exit 1; fi
    echo "{\"stopped\": true, \"reason\": \"$(cat "$ST/reason" 2> /dev/null || echo "move to PostgreSQL")\"}" ;;
  "work resume app") [ "$target" = open ] && [ "$(cat "$ST/writes")" = allow ] || refuse; touch "$ST/resumed"
    echo $(($(cat "$ST/generation") + 1)) > "$ST/generation" ;;
  backup) [ -e "$ST/stopped" ] || refuse; [ ! -e "$to-wal" ] || refuse; cp "$db" "$to"; echo "backed up" ;;
  "migrate plan") [ "$target" = empty ] || refuse; echo planned ;;
  migrate) case "$target" in empty | waiting) echo waiting > "$ST/target" ;; *) refuse ;; esac ;;
  "db export") [ ! -e "$db-wal" ] || refuse
    case "$target" in waiting) sha256sum < "$db" > "$ST/rows"; echo loaded > "$ST/target" ;;
      loaded) [ "$(sha256sum < "$db")" = "$(cat "$ST/rows")" ] || refuse; echo "nothing is loaded" ;; *) refuse ;; esac ;;
  "db post-load") [ "$target" = loaded ] || refuse ;;
  "db rebuild-fulltext") case "$target" in loaded) ;; *) echo "THE INDEX OF A $target TARGET IS REBUILT" >> "$ST/ruined"; refuse ;; esac ;;
  "db verify") case "$target" in loaded | verified) echo verified > "$ST/target" ;; *) refuse ;; esac ;;
  "db open") [ "$(cat "$ST/writes")" = refuse ] || refuse; case "$target" in verified | open) echo open > "$ST/target" ;; *) refuse ;; esac ;;
  "db unwritten") if [ "$(cat "$ST/generation")" != 0 ]; then echo "error: written"; exit 4; fi ;;
  report | "report app") reading; data ;;
  runs | "runs app") [ -n "${SPECPULSE_SECRET_KEY:-}" ] || refuse; reading; data ;;
  *) refuse ;;
esac
STUB

cat > "$WORK/lib/checks.py" <<'STUB'
"""The filters and the last word are the real ones; what asks a server or the application is answered from $ST."""
import importlib.util, os, pathlib, sys, time
spec = importlib.util.spec_from_file_location("checks", os.environ["REAL_CHECKS"])
real = importlib.util.module_from_spec(spec)
spec.loader.exec_module(real)
st, argv = pathlib.Path(os.environ["ST"]), sys.argv[1:]
with (st / "argv").open("a") as file:
    print("checks", *argv, file=file)
if argv[0] in ("digest", "stopped", "weekly", "restore-point") or (argv[0] == "idle" and "--as-it-stands" not in argv):
    sys.exit(real.main(argv))  # they ask no server and no application: a file, the clock, a directory
hang = st / "hang"
if hang.exists() and hang.read_text().strip() == f"checks {argv[0]}":
    (st / "hanging").touch()
    time.sleep(60)
fail = st / "fail"
if fail.exists() and fail.read_text().splitlines()[0] == f"checks {argv[0]}":
    code = int(fail.read_text().splitlines()[1])
    fail.unlink()
    sys.exit(code)
if argv[0] == "roles" and (st / "target").read_text().strip() != "open":
    sys.exit(1)
if argv[0] == "state":
    print((st / "target").read_text().strip())
elif argv[0] == "written":
    print((st / "generation").read_text().strip())
elif argv[0] == "writes" and argv[1] in ("refused", "allowed"):  # `unset`: the role has no default of its own
    sys.exit({"refuse": "refused", "allow": "allowed", "unset": "allowed"}[(st / "writes").read_text().strip()] != argv[1])
elif argv[0] == "let-in":  # only a resume leaves `allow`
    print("yes" if (st / "writes").read_text().strip() == "allow" else "no")
elif argv[0] == "site":
    print("check site: ok")
elif argv[0] == "writes":  # as the real one: the role's default first, then the end of the site's older sessions
    (st / "writes").write_text(argv[1] + "\n")
    if hang.exists() and hang.read_text().strip() == "the end of the older sessions":
        (st / "hanging").touch()
        time.sleep(60)
    (st / "old-sessions").unlink(missing_ok=True)
elif argv[0] == "mark":
    marker, wanted = st / "tenant", os.environ["TENANT"]
    if (st / "target").read_text().strip() == "empty" or marker.exists() and marker.read_text().strip() != wanted:
        sys.exit(1)
    marker.write_text(wanted + "\n")
elif argv[0] == "drop":
    (st / "tenant").unlink(missing_ok=True)
    (st / "target").write_text("empty\n")
elif argv[0] == "pages":
    with (st / "with-key").open("a") as file:
        print("pages" if os.environ.get("SPECPULSE_SECRET_KEY") else "pages without a key", file=file)
    db = argv[argv.index("--db") + 1]
    if os.environ["REALM"] and not db.startswith("/") and (st / "tenant").read_text().strip() != os.environ["TENANT"]:
        sys.exit(1)
    if db.startswith("/"):
        pathlib.Path(db + "-wal").touch()
    other = (st / "differ").exists() and (st / "differ").read_text().strip() == "pages" and not db.startswith("/")
    print("dashboard 200", "0" * 64 if other else "1" * 64, "bytes=10")
STUB

# The real `mv`, and a kill of the whole Job directly after the n-th rename of a part of the old file.
cat > "$WORK/bin/mv" <<STUB
#!/bin/bash
$(command -v mv) "\$@" || exit
case "\$*" in *specpulse-live.db*) ;; *) exit 0 ;; esac
[ -e "\$ST/kill-at" ] || exit 0
left=\$((\$(cat "\$ST/kill-at") - 1)); echo "\$left" > "\$ST/kill-at"
if [ "\$left" -eq 0 ]; then rm "\$ST/kill-at"; kill -KILL 0; fi
STUB
chmod +x "$WORK/bin/specpulse" "$WORK/bin/mv"
export PATH="$WORK/bin:$PATH"

CASE=""
no() { echo "FAILED [$CASE]: $*" >&2; echo "--- the last log:" >&2; tail -n 40 "$ST/log" >&2 || true; exit 1; }
COUNT=0
ok() { COUNT=$((COUNT + 1)); }

world() { # a new site with its file, and an empty target
  CASE="$1"
  ST="$(mktemp -d "$WORK/world.XXXXXX")"
  export ST
  mkdir -p "$ST/data" "$ST/run/owner" "$ST/run/application" "$ST/run/key" "$ST/tmp"
  echo "the site's rows $CANARY" > "$ST/data/$FILE"
  echo "$OWNER_WORD" > "$ST/run/owner/password"
  echo "$APPLICATION_WORD" > "$ST/run/application/password"
  echo "$KEY_WORD" > "$ST/run/key/secret-key"
  echo empty > "$ST/target"; echo unset > "$ST/writes"; echo 0 > "$ST/generation"
  : > "$ST/argv"; : > "$ST/keys"; : > "$ST/with-key"; : > "$ST/all-logs"
  mkdir -p "$ST/data/.pre-roll-1" && echo untouched > "$ST/data/.pre-roll-1/file"
}

start() { # start <mode> [NAME=value..]: a session of its own, since the script signals its process group
  local mode="$1"; shift
  : > "$ST/keys"
  env MOVE_LIB="$WORK/lib" MOVE_DATA="$ST/data" MOVE_RUN="$ST/run" MOVE_TERMINATION="$ST/term" MOVE_LEASE_WAIT=0 \
    TMPDIR="$ST/tmp" PG_HOST=db.invalid PG_PORT=5432 PG_DATABASE=specpulse OWNER_ROLE=specpulse_owner \
    APPLICATION_ROLE=specpulse_app OTHER_ROLES="streaming_replica=server cnpg_metrics_exporter=connect" MOVE_ID=m1 "${HOSTED[@]}" "$@" \
    setsid -w bash "$WORK/lib/move.sh" "$mode" > "$ST/log" 2>&1
}

killed() { # a Job that ends by SIGKILL; the shell's own word about that is not wanted in the output
  local code=0
  { start "$@"; } 2> /dev/null || code=$?
  [ "$code" -eq 137 ] || no "it was not killed: exit $code"
}

# there <file>: true as soon as the file is there, false after two minutes. The file says that something in the
# background has come to a point. On a busy runner a move needs many seconds for what takes one on an idle machine, and
# a wait of five seconds called it lost. Nothing waits longer than the move takes: only a move that never comes meets
# the bound.
there() {
  for _ in $(seq 2400); do if [ -e "$1" ]; then return 0; fi; sleep 0.05; done
  return 1
}

job() { # job <expected exit code> <expected last line, a pattern> <mode> [NAME=value..]
  local want_code="$1" want="$2" code=0 last; shift 2
  start "$@" || code=$?
  cat "$ST/log" >> "$ST/all-logs"
  last="$(tail -n 1 "$ST/log")"
  # shellcheck disable=SC2053 # a pattern
  [[ "$last" == $want ]] || no "last line '$last', wanted '$want'"
  [ "$code" -eq "$want_code" ] || no "exit $code, wanted $want_code"
  [ "$last" = "$(cat "$ST/term")" ] || no "the termination message is not the last line"
  [ ! -e "$ST/ruined" ] || no "$(cat "$ST/ruined")"
  clean
  ok
}

clean() { # nothing secret and nothing of the site's data where it can be read
  local word
  for word in "$OWNER_WORD" "$APPLICATION_WORD" "$KEY_WORD" "$CANARY"; do
    if grep -qF -- "$word" "$ST/argv" "$ST/log" "$ST/term"; then no "'$word' is in an argument or a log"; fi
  done
  if [ -n "$REALM" ] && grep -qF -- "$REALM" "$ST/log" "$ST/term"; then no "the workspace's id is in a log"; fi
  if grep -vE '^(runs|runs app|pages)$' "$ST/with-key"; then no "a command got the site's key without need"; fi
  if [ -n "$(ls -A "$ST/tmp")" ] && grep -rqF -- "$CANARY" "$ST/tmp"; then no "data was left in the temporary directory"; fi
  [ "$(cat "$ST/data/.pre-roll-1/file")" = untouched ] || no "an older directory was touched"
}

all() { # all <the marks of the private site>: a hosted workspace has the one of its database too, from the schema on
  if [ -z "$REALM" ]; then echo "$1"; else echo "${1/schema stop/schema stop tenant}"; fi
}
marks() { (cd "$ST/data/before-postgresql/m1" 2> /dev/null && ls ./*.done 2> /dev/null | sed 's|^./||; s|\.done$||' | sort | xargs) || true; }
aside() { # the old file is in the move's directory, and nothing is in its old place
  [ -s "$(D)/specpulse-live.db" ] || no "the old file is not set aside"
  if ls "$ST/data/$FILE"* > /dev/null 2>&1; then no "something is at the old file's place"; fi
}
D() { echo "$ST/data/before-postgresql/m1"; }

# ---- 1. the whole move ----------------------------------------------------------------------------------------------

world "the whole move"
job 0 "MOVE_OK id=m1 sha256=$(sha256sum < "$ST/data/$FILE" | cut -d ' ' -f 1)" move
cat > "$WORK/wanted" <<WANTED
checks image
checks target alone
checks state
migrate --db postgresql://db.invalid:5432/specpulse?user=specpulse_owner --plan --timeout 60 --app-role specpulse_app --access streaming_replica=server --access cnpg_metrics_exporter=connect --db-password-file RUN/owner/password
checks file DATA/specpulse.db
work stop --db DATA/specpulse.db --reason move to PostgreSQL
work drain --db DATA/specpulse.db --timeout 60
backup --db DATA/specpulse.db --to COPY --replace
migrate --db postgresql://db.invalid:5432/specpulse?user=specpulse_owner --for-import --app-role specpulse_app --access streaming_replica=server --access cnpg_metrics_exporter=connect --db-password-file RUN/owner/password
checks state
db export --db COPY --to postgresql://db.invalid:5432/specpulse?user=specpulse_owner --standbys 0 --others-removed --db-password-file RUN/owner/password
checks state
db post-load --to postgresql://db.invalid:5432/specpulse?user=specpulse_owner --db-password-file RUN/owner/password
checks state
db rebuild-fulltext --db postgresql://db.invalid:5432/specpulse?user=specpulse_owner --db-password-file RUN/owner/password
checks state
db verify --db COPY --to postgresql://db.invalid:5432/specpulse?user=specpulse_owner --db-password-file RUN/owner/password
checks writes refuse
checks state
db open --to postgresql://db.invalid:5432/specpulse?user=specpulse_owner --standbys 0 --others-removed --db-password-file RUN/owner/password
report --preset all --db COPY
report --preset all --db postgresql://db.invalid:5432/specpulse?user=specpulse_app --db-password-file RUN/application/password
runs --last 1000 --json --db COPY
runs --last 1000 --json --db postgresql://db.invalid:5432/specpulse?user=specpulse_app --db-password-file RUN/application/password
checks pages --now NOW --db COPY
checks pages --now NOW --db postgresql://db.invalid:5432/specpulse?user=specpulse_app --password-file RUN/application/password
db verify --unwritten --to postgresql://db.invalid:5432/specpulse?user=specpulse_owner --db-password-file RUN/owner/password
WANTED
if [ -n "$REALM" ]; then
  sed -i "/--for-import/a checks mark
    /^db /s/\$/ --tenant $REALM:1/
    /^db open /s/\$/ --moved-from DATA\/specpulse.db/" "$WORK/wanted"
fi
grep -v '^checks digest$' "$ST/argv" | sed "s|$(D)/specpulse.db|COPY|; s|$ST/data/$FILE|DATA/specpulse.db|; s|$ST/data|DATA|; s|$ST/run|RUN|; s|--now [^ ]*|--now NOW|" > "$ST/found"
diff "$WORK/wanted" "$ST/found" || no "the commands or their order are others"
[ "$(marks)" = "$(all "aside copy figures index load open pages post proof schema stop verify")" ] || no "marks: $(marks)"
aside
(cd "$(D)" && sha256sum --quiet -c SHA256SUMS) || no "the old file or the copy is not what was noted"
for kept in specpulse.db specpulse-live.db SHA256SUMS target.begun open.begun pages.now pages.sha256 move.ok; do [ -s "$(D)/$kept" ] || no "$kept is missing"; done
if [ -e "$(D)/specpulse.db-wal" ] || [ -e "$(D)/specpulse.db-shm" ]; then no "a -wal was left beside the copy"; fi
[ "$(grep -c '^FIGURES .* same$' "$ST/log")" -eq 2 ] || no "the figures are not told"
ok

CASE="a second run after MOVE_OK"
job 1 "MOVE_FAILED step=preflight exit=2" move
job 1 "MOVE_FAILED step=preflight exit=2" move RESET=m1
[ ! -s "$ST/keys" ] || no "it ran something"

# ---- 2. every command fails once -------------------------------------------------------------------------------------

try() { # try <the stub's name of the command> <its exit code> <the step> <the steps that ended before>
  local key="$1" code="$2" at="$3" before="$4"
  if [ "$at" != tenant ]; then before="$(all "$before")"; fi
  world "'$key' fails with $code"
  printf '%s\n%s\n' "$key" "$code" > "$ST/fail"
  job 1 "MOVE_FAILED step=$at exit=$code" move
  [ ! -e "$ST/fail" ] || no "the command was never run"
  [ "$(marks)" = "$before" ] || no "marks '$(marks)', wanted '$before'"
  job 0 "MOVE_OK id=m1 sha256=*" move
  # What had ended is not done again.
  case " $before " in *" copy "*) if grep -qE '^(work stop|backup)$' "$ST/keys"; then no "the copy was made again"; fi ;; esac
  case " $before " in *" load "*) if grep -qxF "db export" "$ST/keys"; then no "the load was run again"; fi ;; esac
  case " $before " in *" open "*) if grep -qxF "db open" "$ST/keys"; then no "it was opened again"; fi ;; esac
}
try "checks image" 1 preflight ""
try "checks target" 1 preflight ""
try "checks state" 1 preflight ""
try "migrate plan" 2 preflight ""
try "checks file" 1 preflight ""
try "work stop" 2 stop ""
try "work drain" 2 stop ""
try backup 2 copy "stop"
try migrate 2 schema "copy stop"
if [ -n "$REALM" ]; then try "checks mark" 1 tenant "copy schema stop"; fi
try "db export" 1 load "copy schema stop"
try "db post-load" 1 post "copy load schema stop"
try "db rebuild-fulltext" 1 index "copy load post schema stop"
try "db verify" 1 verify "copy index load post schema stop"
try "checks writes" 1 open "copy index load post schema stop verify"
try "db open" 1 open "copy index load post schema stop verify"
try report 2 figures "copy index load open post schema stop verify"
try "report app" 2 figures "copy index load open post schema stop verify"
try runs 2 figures "copy index load open post schema stop verify"
try "runs app" 2 figures "copy index load open post schema stop verify"
try "checks pages" 1 pages "copy figures index load open post schema stop verify"
try "db unwritten" 1 proof "copy figures index load open pages post schema stop verify"

# The command ended and its mark was not written: a kill between the two. The next one never began.
lost() { # lost <the step whose mark is lost> <the stub's name of the next command>
  world "the mark of $1 is lost"
  printf '%s\n1\n' "$2" > "$ST/fail"
  job 1 "MOVE_FAILED step=* exit=1" move
  rm "$(D)/$1.done"
  job 0 "MOVE_OK id=m1 sha256=*" move
}
lost stop backup
lost copy migrate
lost schema "db export"
lost schema "db post-load"
if [ -n "$REALM" ]; then
  lost schema "checks mark"
  lost tenant "db export"
  lost tenant "db open"
fi
lost load "db post-load"
lost post "db rebuild-fulltext"
lost index "db verify"
lost verify "db open"
lost open report
lost figures "checks pages"
lost pages "db unwritten"

for gone in copy "stop copy" proof; do # the old file is set aside already, and marks of the steps before are lost
  world "set aside, and the marks of $gone are lost"
  echo 1 > "$ST/kill-at"
  killed move
  [ -e "$(D)/specpulse-live.db" ] && [ ! -e "$(D)/aside.done" ] || no "the case is not the one meant"
  for one in $gone; do rm "$(D)/$one.done"; done
  job 0 "MOVE_OK id=m1 sha256=*" move
  if grep -qE '^(work stop|backup)$' "$ST/keys"; then no "the copy was made again"; fi
  aside
done

for state in verified open; do # every mark of a step before `verify` is lost, and even that of the index alone
  for gone in "schema load post index" index verify "verify open"; do
    world "a $state target, and the marks of $gone are lost"
    case "$state" in verified) next="db open" ;; *) next=report ;; esac
    printf '%s\n1\n' "$next" > "$ST/fail"
    job 1 "MOVE_FAILED step=* exit=1" move
    [ "$(cat "$ST/target")" = "$state" ] || no "the target is $(cat "$ST/target")"
    for one in $gone; do rm -f "$(D)/$one.done"; done
    job 0 "MOVE_OK id=m1 sha256=*" move
  done
done

world "the mark of verify, and a target that is only loaded"
printf 'db rebuild-fulltext\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=index exit=1" move
touch "$(D)/verify.done"
job 1 "MOVE_FAILED step=index exit=2" move

for what in "report app" "runs app" pages; do
  world "$what differs"
  echo "$what" > "$ST/differ"
  case "$what" in pages) at=pages ;; *) at=figures ;; esac
  job 1 "MOVE_FAILED step=$at exit=1" move
  grep -qE "DIFFERENT|PAGES target" "$ST/log" || no "the difference is not told"
  [ "$(cat "$ST/target")" = open ] || no "the case is not the one meant"
done

# ---- 3. reset --------------------------------------------------------------------------------------------------------

reset_from() { # reset_from <the command that fails> <the target's state then>
  world "RESET of a target that is $2"
  printf '%s\n1\n' "$1" > "$ST/fail"
  job 1 "MOVE_FAILED step=* exit=1" move
  [ "$(cat "$ST/target")" = "$2" ] || no "the target is $(cat "$ST/target")"
  job 0 "MOVE_OK id=m1 sha256=*" move RESET=m1
  [ "$(grep -cxF "checks drop" "$ST/argv")" -eq 1 ] || no "nothing was dropped"
  grep -qxF "db export" "$ST/keys" || no "nothing was loaded again"
  if grep -qxF backup "$ST/keys"; then no "the copy was made again"; fi
}
reset_from "db export" waiting
reset_from "db post-load" loaded

no_reset() { # no_reset <the command that fails> <the target's state then>
  world "RESET of a target that is $2"
  printf '%s\n1\n' "$1" > "$ST/fail"
  job 1 "MOVE_FAILED step=* exit=1" move
  [ "$(cat "$ST/target")" = "$2" ] || no "the target is $(cat "$ST/target")"
  for id in m1 m2; do
    job 1 "MOVE_FAILED step=preflight exit=2" move RESET=m1 MOVE_ID="$id"
    rm -f "$(D)/verify.done" "$(D)/open.done" # the marks are lost, and the target itself still says it
  done
  if grep -qF "checks drop" "$ST/argv"; then no "it was emptied"; fi
}
for one in verify open; do # the mark alone refuses, whatever the target says
  world "RESET, and only the mark of $one is there"
  printf 'db post-load\n1\n' > "$ST/fail"
  job 1 "MOVE_FAILED step=post exit=1" move
  touch "$(D)/$one.done"
  job 1 "MOVE_FAILED step=preflight exit=2" move RESET=m1
  if grep -qF "checks drop" "$ST/argv"; then no "it was emptied"; fi
done
no_reset "db open" verified
no_reset "checks pages" open

world "RESET breaks off after the drop"
printf 'db post-load\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=post exit=1" move
echo empty > "$ST/target" # dropped, and the marks are still there
job 1 "MOVE_FAILED step=preflight exit=1" move
job 0 "MOVE_OK id=m1 sha256=*" move RESET=m1

world "RESET of a target that no move began"
echo loaded > "$ST/target"
job 1 "MOVE_FAILED step=preflight exit=1" move RESET=m1
job 1 "MOVE_FAILED step=preflight exit=1" move
echo foreign > "$ST/target"
job 1 "MOVE_FAILED step=preflight exit=1" move RESET=m1
if grep -qF "checks drop" "$ST/argv"; then no "it was emptied"; fi
[ ! -e "$ST/stopped" ] || no "work was stopped before the refusal"

# ---- 4. the way back, and a new window -------------------------------------------------------------------------------

world "a new window after the way back"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 "COMPARE_OK id=m1" compare
aside
job 0 BACK_OK back
job 0 BACK_OK back
[ -e "$ST/data/$FILE" ] || no "the old file is not in its place"
if ls "$(D)"/specpulse-live.db* > /dev/null 2>&1; then no "a part of the old file stayed behind"; fi
job 1 "COMPARE_FAILED step=pages exit=1" compare # the switch must not follow a move whose way back was taken
job 1 "RESUME_FAILED step=pages exit=1" resume
[ ! -e "$ST/resumed" ] || no "work was resumed on PostgreSQL after the way back"
[ "$(grep -c '^work resume' "$ST/argv")" -eq 1 ] || no "work was resumed twice"
job 1 "MOVE_FAILED step=preflight exit=1" move MOVE_ID=m2
job 1 "MOVE_FAILED step=preflight exit=2" move MOVE_ID=m2 RESET=m1
echo empty > "$ST/target" # a new database, made by its own reviewed change
job 0 "MOVE_OK id=m2 sha256=$(sha256sum < "$ST/data/$FILE" | cut -d ' ' -f 1)" move MOVE_ID=m2
[ -s "$(D)/specpulse.db" ] || no "the earlier copy is gone"

world "a new window, and the earlier one ended before its rows were verified"
printf 'db post-load\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=post exit=1" move
job 0 BACK_OK back
job 1 "MOVE_FAILED step=preflight exit=1" move RESET=m1
job 1 "MOVE_FAILED step=preflight exit=1" move MOVE_ID=m2
job 0 "MOVE_OK id=m2 sha256=*" move MOVE_ID=m2 RESET=m1
[ -e "$(D)/target.given-up-to-m2" ] || no "the earlier move still counts as the target's"

world "the live file changed since the copy"
printf 'db export\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=load exit=1" move
: > "$ST/data/$FILE-wal" # an empty one is what reading leaves
printf 'db export\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=load exit=1" move
echo more > "$ST/data/$FILE-wal"
job 1 "MOVE_FAILED step=preflight exit=1" move
grep -qF "RESET=m1" "$ST/log" || no "the way on is not told"

world "the copy changed"
printf 'db export\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=load exit=1" move
echo more >> "$(D)/specpulse.db"
job 1 "MOVE_FAILED step=preflight exit=1" move

world "something wrote to the copy"
printf 'db export\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=load exit=1" move
echo more > "$(D)/specpulse.db-wal"
job 1 "MOVE_FAILED step=preflight exit=1" move
grep -qF "something wrote to the copy" "$ST/log" || no "the reason"

world "the site ran again between a stop and its copy"
printf 'backup\n2\n' > "$ST/fail"
job 1 "MOVE_FAILED step=copy exit=2" move
rm "$ST/stopped"
job 0 "MOVE_OK id=m1 sha256=*" move

world "a copy that was killed leaves its temporary file"
mkdir -p "$(D)" "$ST/bin"
echo half > "$(D)/.specpulse.db.ab_3defg.tmp"; echo half > "$(D)/.specpulse.db.ab_3defg.tmp-journal"
echo mine > "$(D)/.specpulse.db.notes.tmp"
# shellcheck disable=SC2016 # the stub expands it
printf '#!/bin/bash\nif [ -e "$ST/data/before-postgresql/m1/.specpulse.db.ab_3defg.tmp" ]; then free=5; else free=99999999; fi\necho; echo "x 9 9 $free 9 /data"\n' > "$ST/bin/df"
chmod +x "$ST/bin/df"
job 0 "MOVE_OK id=m1 sha256=*" move PATH="$ST/bin:$PATH"
if ls "$(D)"/.specpulse.db.ab_* > /dev/null 2>&1; then no "it is still there"; fi
[ -e "$(D)/.specpulse.db.notes.tmp" ] || no "another file went with it"

# ---- 5. a lease, the deadline, two at once, no room, bad names ---------------------------------------------------------

world "an analysis cut off by the stop"
touch "$ST/lease"
job 0 "MOVE_OK id=m1 sha256=*" move
[ "$(sed -n '/work drain/,/backup/p' "$ST/keys" | xargs)" = "work drain work interrupt work drain backup" ] || no "$(xargs < "$ST/keys")"

world "the deadline during the load"
echo "db export" > "$ST/hang"
{ start move; } & running=$!
there "$ST/hanging" || no "it never came to the load"
pkill -TERM -f "bash $WORK/lib/move.sh move" || no "nothing to stop"
if wait "$running"; then no "it ended well"; fi
[ "$(tail -n 1 "$ST/log")" = "MOVE_FAILED step=load exit=143" ] || no "the last line"
[ "$(cat "$ST/term")" = "MOVE_FAILED step=load exit=143" ] || no "the termination message"
rm "$ST/hang"
job 0 "MOVE_OK id=m1 sha256=*" move

cut_off() { # cut_off <TERM or KILL> <the stub's name of a command>: a move that is ended while this command works
  echo "$2" > "$ST/hang"
  { start move; } 2> /dev/null & local running=$! code=0
  there "$ST/hanging" || no "it never came to $2"
  if [ "$1" = TERM ]; then pkill -TERM -f "bash $WORK/lib/move.sh move"; else
    kill -KILL -- "-$(pgrep -o -f "bash $WORK/lib/move.sh move")"; fi
  wait "$running" 2> /dev/null || code=$?
  [ "$code" -ne 0 ] || no "it ended well"
  if [ "$1" = TERM ]; then [[ "$(tail -n 1 "$ST/log")" == "MOVE_FAILED step=$3 exit=143" ]] || no "$(tail -n 1 "$ST/log")"; fi
  rm -f "$ST/hang" "$ST/hanging"
}

original() { sha256sum < "$ST/data/$FILE"; }

while IFS=: read -r at key; do # in each step, both signals, and both ways on; the way back after the deadline too
  for pair in "TERM move" "KILL back" "TERM back"; do
    signal="${pair% *}" way="${pair#* }"
    world "SIG$signal in $key, then $way"
    before="$(original)"
    cut_off "$signal" "$key" "$at"
    echo "after SIG$signal in $at: marks '$(marks)', target $(cat "$ST/target"), work $([ -e "$ST/stopped" ] && echo stopped || echo "goes on")" >> "$WORK/table"
    if [ "$way" = move ]; then
      job 0 "MOVE_OK id=m1 sha256=*" move
      aside
    else
      job 0 BACK_OK back
      [ ! -e "$ST/stopped" ] || no "work is still stopped"
      [ "$(sed '/^worked$/d' "$ST/data/$FILE" | sha256sum)" = "$before" ] || no "the old file is another one"
    fi
  done
done <<'STEPS'
preflight:checks file
stop:work stop
copy:backup
schema:migrate
load:db export
post:db post-load
index:db rebuild-fulltext
verify:db verify
open:checks writes
open:db open
figures:report app
pages:checks pages
proof:db unwritten
STEPS

for way in move back; do # a kill directly after each rename of a part, and before the mark
  for part in 1 2 3; do
    world "a kill after rename $part of the old file, then $way"
    echo "rows in the log" > "$ST/data/$FILE-wal"; : > "$ST/data/$FILE-shm"
    before="$(cat "$ST/data/$FILE" "$ST/data/$FILE-wal" | sha256sum)"
    echo "$part" > "$ST/kill-at"
    killed move
    [ ! -e "$(D)/aside.done" ] || no "the mark is there"
    # Whatever the moment: the main file is never beside a log that is not its own, and never alone in its old place
    # without a part of it in the directory, by which the site's own init container refuses to start.
    ls "$(D)"/specpulse-live.db* > /dev/null || no "nothing in the directory tells it"
    if [ "$way" = move ]; then job 0 "MOVE_OK id=m1 sha256=*" move; aside; continue; fi
    printf 'work status\n2\n' > "$ST/fail" # it is in its place again, and work is still stopped
    job 1 "BACK_FAILED step=status exit=*" back
    [ "$(cat "$ST/data/$FILE" "$ST/data/$FILE-wal" | sha256sum)" = "$before" ] || no "the old file is another one"
    [ -e "$ST/data/$FILE-shm" ] || no "a part is missing"
    job 0 BACK_OK back
  done
done

world "a kill in the way back, after each rename"
echo "rows in the log" > "$ST/data/$FILE-wal"
before="$(cat "$ST/data/$FILE" "$ST/data/$FILE-wal" | sha256sum)"
job 0 "MOVE_OK id=m1 sha256=*" move
for part in 1 1; do
  echo "$part" > "$ST/kill-at"
  killed back
done
[ "$(cat "$ST/data/$FILE" "$ST/data/$FILE-wal" | sha256sum)" = "$before" ] || no "the old file is another one"
job 0 BACK_OK back

world "a second Job while the first works"
sed 's/flock -w 120 9/flock -n 9/' "$SOURCE/move.sh" > "$WORK/lib/move.sh"
if cmp -s "$SOURCE/move.sh" "$WORK/lib/move.sh"; then no "the wait for the lock is written in another way"; fi
mkdir -p "$ST/data/before-postgresql"
# The holder keeps the lock until it is killed below: both Jobs have to find it taken, however slowly they start. It
# holds no output of this test, so that a failure in between ends the test at once.
( exec 9>> "$ST/data/before-postgresql/.lock"; flock 9; touch "$ST/held"; exec sleep 600 ) > /dev/null 2>&1 &
holder=$!
there "$ST/held" || no "the lock was never taken"
job 1 "MOVE_FAILED step=preflight exit=1" move
job 1 "BACK_FAILED step=loss exit=1" back
kill "$holder"; wait "$holder" 2> /dev/null || true
cp "$SOURCE/move.sh" "$WORK/lib/move.sh"
job 0 "MOVE_OK id=m1 sha256=*" move

world "a volume without room"
mkdir "$ST/bin"
printf '#!/bin/bash\necho "Filesystem 1-blocks Used Available Capacity Mounted"; echo "x 9 9 5 9 /data"\n' > "$ST/bin/df"
chmod +x "$ST/bin/df"
job 1 "MOVE_FAILED step=preflight exit=1" move PATH="$ST/bin:$PATH"
grep -qF "not enough free space" "$ST/log" || no "the reason"
[ ! -e "$ST/stopped" ] || no "work was stopped before the refusal"

world "names that are no names"
job 1 "MOVE_FAILED step=preflight exit=2" move MOVE_ID=
job 1 "MOVE_FAILED step=preflight exit=2" move MOVE_ID=../x
job 1 "MOVE_FAILED step=preflight exit=2" move RESET=a/b
job 1 "MOVE_FAILED step=preflight exit=2" move OTHER_ROLES=cnpg_metrics_exporter=monitor
job 1 "MOVE_FAILED step=preflight exit=2" move OTHER_ROLES=postgres=server
[ ! -s "$ST/keys" ] || no "it ran something"
job 1 "ELSE_FAILED step=start exit=2" else

# ---- 6. the other modes ----------------------------------------------------------------------------------------------

world preflight
if [ ${#HOSTED[@]} -eq 0 ]; then
  job 0 PREFLIGHT_OK preflight MOVE_ID= MOVE_DATA="$ST/no-volume"
  if grep -qF "$ST/no-volume" "$ST/argv" "$ST/log"; then no "it asks for the volume"; fi
else
  job 0 PREFLIGHT_OK preflight MOVE_ID=
fi
[ "$(xargs < "$ST/keys")" = "migrate plan" ] || no "it ran $(xargs < "$ST/keys")"
echo waiting > "$ST/target"
job 1 "PREFLIGHT_FAILED step=target exit=1" preflight

world resume
for state in empty waiting loaded verified; do # nothing is open yet
  echo "$state" > "$ST/target"
  job 1 "RESUME_FAILED step=status exit=1" resume
done
echo empty > "$ST/target"
if [ -z "$REALM" ]; then # the hosted workspace's copy has no such wait: its service holds no session between its looks
  printf 'checks site\n1\n' > "$ST/fail" # the site's server never signs in: nothing else is asked
  job 1 "COMPARE_FAILED step=site exit=1" compare
  [ "$(tail -n 1 "$ST/argv")" = "checks site --wait 300" ] || no "it asked on: $(tail -n 1 "$ST/argv")"
  job 1 "COMPARE_FAILED step=site exit=2" compare SITE_WAIT=soon
fi
job 1 "COMPARE_FAILED step=writes exit=1" compare
echo refuse > "$ST/writes"
job 1 "COMPARE_FAILED step=roles exit=1" compare
echo open > "$ST/target"
job 1 "COMPARE_FAILED step=pages exit=1" compare
echo empty > "$ST/target"
job 0 "MOVE_OK id=m1 sha256=*" move
for what in pages; do # a page differs, or cannot be read: work stays stopped
  echo "$what" > "$ST/differ"
  job 1 "RESUME_FAILED step=pages exit=1" resume
  rm "$ST/differ"
  printf 'checks pages\n1\n' > "$ST/fail"
  job 1 "RESUME_FAILED step=pages exit=1" resume
  [ ! -e "$ST/resumed" ] || no "work was resumed"
done
printf 'checks roles\n1\n' > "$ST/fail"
job 1 "RESUME_FAILED step=roles exit=1" resume
printf 'work resume app\n1\n' > "$ST/fail"
job 1 "RESUME_FAILED step=resume exit=1" resume
[ "$(cat "$ST/writes")" = refuse ] || no "the application was left with the right to write"
printf 'checks writes\n1\n' > "$ST/fail" # a session of the site does not end, or a new one may not write
job 1 "RESUME_FAILED step=resume exit=1" resume
[ ! -e "$ST/resumed" ] || no "work was resumed, and the site cannot write"
[ "$(cat "$ST/writes")" = refuse ] || no "the application was left with the right to write"
printf 'db unwritten\n4\n' > "$ST/fail"
job 1 "RESUME_FAILED step=unwritten exit=4" resume
[ ! -e "$ST/resumed" ] || no "work was resumed"
job 0 RESUME_OK resume
job 0 RESUME_OK resume
[ "$(xargs < "$ST/keys")" = "work status app" ] || no "the repeat did more than look"
[ "$(cat "$ST/writes")" = allow ] || no "the application may not write"
[ "$(tail -n 1 "$ST/argv")" = "checks let-in" ] || no "the repeat ended the sessions of a site that works"

world "one write between the switch and the resume"
job 0 "MOVE_OK id=m1 sha256=*" move
aside
[ "$(cat "$ST/writes")" = refuse ] || no "the application may write after the move"
job 0 "COMPARE_OK id=m1" compare
echo allow > "$ST/writes" # what may never be: somebody gave the right back
job 1 "COMPARE_FAILED step=writes exit=1" compare
echo refuse > "$ST/writes"; echo 1 > "$ST/generation" # one save, or one agent's request
job 1 "RESUME_FAILED step=unwritten exit=4" resume
job 1 "RESUME_FAILED step=unwritten exit=4" resume # and again: no repeat helps
grep -qF "WRITTEN 1 transactions" "$ST/log" || no "the count is not told"
job 1 "RESUME_FAILED step=unwritten exit=4" resume ACCEPT_WRITTEN=2
[ ! -e "$ST/resumed" ] && [ "$(cat "$ST/writes")" = refuse ] || no "it went on"
job 1 "BACK_FAILED step=loss exit=3" back
grep -qF "LOSS 1 transactions" "$ST/log" || no "the count is not told"
job 1 "BACK_FAILED step=loss exit=3" back ACCEPT_LOSS=0
job 1 "BACK_FAILED step=loss exit=3" back ACCEPT_LOSS=2
aside
job 0 RESUME_OK resume ACCEPT_WRITTEN=1

world "the way back after the resume, and a server that does not answer"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 RESUME_OK resume
echo 41 > "$ST/generation"
job 1 "BACK_FAILED step=loss exit=3" back
[ -e "$ST/stopped" ] || no "work goes on in the old file"
printf 'checks written\n1\n' > "$ST/fail"
job 1 "BACK_FAILED step=loss exit=3" back ACCEPT_LOSS=41
grep -qF 'ACCEPT_LOSS "unknown"' "$ST/log" || no "the value is not told"
aside
echo "an empty database of a command that missed the file" > "$ST/data/$FILE"
job 0 BACK_OK back ACCEPT_LOSS=41
[ "$(cat "$(D)"/made-anew-*.db)" = "an empty database of a command that missed the file" ] || no "the file made anew is gone"
grep -qF "$CANARY" "$ST/data/$FILE" || no "the old file is not in its place"

world "the way back with ACCEPT_LOSS unknown: only for a count that cannot be had"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 RESUME_OK resume
echo 41 > "$ST/generation"
job 1 "BACK_FAILED step=loss exit=3" back ACCEPT_LOSS=unknown # the server counts: the word stands for no number
grep -qF "LOSS 41 transactions" "$ST/log" || no "the count is not told"
[ -e "$ST/stopped" ] || no "work goes on in the old file"
aside
printf 'checks written\n1\n' > "$ST/fail" # the server does not answer, and that is accepted
job 0 BACK_OK back ACCEPT_LOSS=unknown
grep -qF "LOSS unknown transactions" "$ST/log" || no "a count that cannot be had is not unknown"
grep -qF "$CANARY" "$ST/data/$FILE" || no "the old file is not in its place"
[ ! -e "$ST/stopped" ] || no "work is still stopped in the old file"

world "the way back with ACCEPT_LOSS unknown, and the server is back and counts nothing"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 BACK_OK back ACCEPT_LOSS=unknown # nothing is lost, so nothing has to be accepted: the value is not looked at
grep -qF "LOSS 0 transactions" "$ST/log" || no "the count was not asked, or is not told"
grep -qF "$CANARY" "$ST/data/$FILE" || no "the old file is not in its place"

world "compare finds a difference"
job 0 "MOVE_OK id=m1 sha256=*" move
chmod -R a-w "$ST/data"
job 0 "COMPARE_OK id=m1" compare
echo pages > "$ST/differ"
job 1 "COMPARE_FAILED step=pages exit=1" compare
chmod -R u+w "$ST/data"

REHEARSED="dump=20260101T230000Z tables=3 rows=9 result=fits record=12"
world tidy
job 1 "TIDY_FAILED step=tidy exit=1" tidy REHEARSAL="$REHEARSED"
echo "rows in the log" > "$ST/data/$FILE-wal"; : > "$ST/data/$FILE-shm"
before="$(sha256sum "$ST/data/$FILE" "$ST/data/$FILE-wal" | cut -d ' ' -f 1)"
job 0 "MOVE_OK id=m1 sha256=*" move
aside
for record in "" REHEARSAL_PLACEHOLDER "$REHEARSED and more" "${REHEARSED/result=fits/result=no}"; do
  job 1 "TIDY_FAILED step=tidy exit=2" tidy REHEARSAL="$record"
done
echo anew > "$ST/data/$FILE"
job 1 "TIDY_FAILED step=tidy exit=1" tidy REHEARSAL="$REHEARSED"
job 1 "MOVE_FAILED step=preflight exit=2" move
rm "$ST/data/$FILE"
cp "$(D)/specpulse-live.db" "$ST/keep"
echo changed >> "$(D)/specpulse-live.db"
job 1 "TIDY_FAILED step=tidy exit=1" tidy REHEARSAL="$REHEARSED"
cp "$ST/keep" "$(D)/specpulse-live.db"
chmod -R a-w "$ST/data" # it changes nothing
job 0 "TIDY_OK id=m1" tidy REHEARSAL="$REHEARSED"
job 0 "TIDY_OK id=m1" tidy REHEARSAL="$REHEARSED"
chmod -R u+w "$ST/data"
[ "$(cd "$(D)" && sha256sum specpulse-live.db specpulse-live.db-wal | cut -d ' ' -f 1)" = "$before" ] || no "the old file"

world "both places, before the mark"
echo 1 > "$ST/kill-at"
killed move
echo anew > "$ST/data/$FILE"
job 1 "MOVE_FAILED step=preflight exit=1" move
grep -qF "made $ST/data/$FILE anew" "$ST/log" || no "the reason"

# ---- 6a. what the reviews asked for -----------------------------------------------------------------------------------

ended() { # ended <TERM or KILL>: a resume that is ended while it lets work go on, right after it let the writes in
  echo "work resume app" > "$ST/hang"
  { start resume; } 2> /dev/null & local running=$! code=0
  there "$ST/hanging" || no "it never came to let work go on"
  [ "$(cat "$ST/writes")" = allow ] || no "the writes were not let in before work goes on"
  if [ "$1" = TERM ]; then pkill -TERM -f "bash $WORK/lib/move.sh resume"; else
    kill -KILL -- "-$(pgrep -o -f "bash $WORK/lib/move.sh resume")"; fi
  wait "$running" 2> /dev/null || code=$?
  [ "$code" -ne 0 ] || no "it ended well"
  rm -f "$ST/hang" "$ST/hanging"
  if [ "$1" = TERM ]; then
    [ "$(tail -n 1 "$ST/log")" = "RESUME_FAILED step=resume exit=143" ] || no "the last line: $(tail -n 1 "$ST/log")"
    [ "$(cat "$ST/term")" = "RESUME_FAILED step=resume exit=143" ] || no "the termination message"
    grep -qF "note: the application can perhaps write already" "$ST/log" || no "it does not say that the site can write"
  fi
  [ ! -e "$ST/resumed" ] || no "work goes on"
  [ "$(cat "$ST/writes")" = allow ] || no "the right to write was taken back: nothing takes it back after a kill"
  ok
}
for signal in TERM KILL; do
  world "a resume ended by SIG$signal right after it let the writes in"
  job 0 "MOVE_OK id=m1 sha256=*" move
  job 0 "COMPARE_OK id=m1" compare
  ended "$signal"
  echo 3 > "$ST/generation" # three saves on the site, which can write and whose work is stopped
  job 1 "COMPARE_FAILED step=writes exit=1" compare # the comparison says what is: the application may write
  job 1 "BACK_FAILED step=loss exit=3" back # and the way back counts them
  grep -qF "LOSS 3 transactions" "$ST/log" || no "the way back does not count what was written"
  aside
  : > "$ST/argv"
  job 0 RESUME_OK resume # the next number: no count is asked for, and none is accepted in its pull request
  grep -qF "an earlier resume let the application write" "$ST/log" || no "it does not say what it found"
  grep -qF "WRITTEN 3 transactions" "$ST/log" || no "it does not tell the count"
  [ "$(xargs < "$ST/keys")" = "work status app work status app work resume app work status app" ] || no "it ran $(xargs < "$ST/keys")"
  [ "$(grep '^checks' "$ST/argv" | xargs)" = "checks state checks stopped checks let-in checks stopped --by move to PostgreSQL checks written checks writes allow checks stopped" ] \
    || no "it asked $(grep '^checks' "$ST/argv" | xargs)"
  [ -e "$ST/resumed" ] && [ "$(cat "$ST/writes")" = allow ] || no "work does not go on"
  job 0 RESUME_OK resume
  [ "$(xargs < "$ST/keys")" = "work status app" ] || no "the repeat did more than look"
  # Later somebody stops work, for a release. A Job that Flux runs again does not resume it for them.
  rm "$ST/resumed"; echo "a release with a migration" > "$ST/reason"
  job 1 "RESUME_FAILED step=status exit=1" resume
  grep -qF "work was stopped by somebody after a resume, not by the move" "$ST/log" || no "the reason"
  [ ! -e "$ST/resumed" ] || no "it resumed work that somebody had stopped"
  [ "$(xargs < "$ST/keys")" = "work status app work status app" ] || no "it ran $(xargs < "$ST/keys")"
done

world "a resume ended after the role's default was set and before the site's older sessions were ended"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 "COMPARE_OK id=m1" compare
touch "$ST/old-sessions" # the site's pool: sessions from before, which keep the setting they began with
echo "the end of the older sessions" > "$ST/hang"
{ start resume; } 2> /dev/null & running=$!
there "$ST/hanging" || no "it never came to the end of the older sessions"
[ "$(cat "$ST/writes")" = allow ] && [ -e "$ST/old-sessions" ] || no "the world is not the one of this case"
kill -KILL -- "-$(pgrep -o -f "bash $WORK/lib/move.sh resume")"
if wait "$running" 2> /dev/null; then no "it ended well"; fi
rm -f "$ST/hang" "$ST/hanging"
[ ! -e "$ST/resumed" ] || no "work goes on"
job 0 RESUME_OK resume # the next number ends them, before it lets work go on
[ ! -e "$ST/old-sessions" ] || no "the site's older sessions are left: they refuse every save for up to 30 minutes"
[ "$(sed -n '/^checks writes allow$/,$p' "$ST/argv" | grep -c .)" -ge 1 ] && [ -e "$ST/resumed" ] || no "work does not go on"
[ "$(xargs < "$ST/keys")" = "work status app work status app work resume app work status app" ] || no "it ran $(xargs < "$ST/keys")"

world "work that goes on on PostgreSQL, and no resume of this move let the application in"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 "COMPARE_OK id=m1" compare
touch "$ST/resumed" # the stop was not carried over, or a hand lifted it
: > "$ST/argv"
job 1 "RESUME_FAILED step=status exit=1" resume
grep -qF "work is not stopped, and no resume of this move let the application in. Nothing was changed" "$ST/log" || no "the reason"
[ "$(cat "$ST/writes")" = refuse ] || no "it let the application write, without the pages and the count"
[ "$(grep '^checks' "$ST/argv" | xargs)" = "checks state checks stopped checks let-in" ] || no "it asked $(grep '^checks' "$ST/argv" | xargs)"

world "a resume Job that runs again after somebody took the right to write away"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 "COMPARE_OK id=m1" compare
job 0 RESUME_OK resume
echo refuse > "$ST/writes" # for a repair, with work going on
job 1 "RESUME_FAILED step=status exit=1" resume
[ "$(cat "$ST/writes")" = refuse ] && [ -e "$ST/resumed" ] || no "the second run gave the right to write back"
[ "$(xargs < "$ST/keys")" = "work status app" ] || no "it ran $(xargs < "$ST/keys")"

world "the script ends itself before the deadline of its Job"
echo "db export" > "$ST/hang"
job 1 "MOVE_FAILED step=* exit=143" move MOVE_ENDS_AFTER=2 # no signal from outside. The step: where 2 s end, the load at most
grep -qF "note: this run ended itself 2 s after its start, before the deadline of its Job" "$ST/log" || no "it does not say why it ended"
rm -f "$ST/hang" "$ST/hanging"
job 1 "MOVE_FAILED step=start exit=2" move MOVE_ENDS_AFTER=soon
job 0 "MOVE_OK id=m1 sha256=*" move MOVE_ENDS_AFTER=4321
for _ in $(seq 40); do pgrep -f "sleep 4321" > /dev/null || break; sleep 0.05; done
if pgrep -f "sleep 4321" > /dev/null; then no "the timer outlives a run that ended well"; fi

world "a resume that cannot read whether an earlier one let the writes in"
job 0 "MOVE_OK id=m1 sha256=*" move
printf 'checks let-in\n1\n' > "$ST/fail"
job 1 "RESUME_FAILED step=status exit=1" resume
[ ! -e "$ST/resumed" ] && [ "$(cat "$ST/writes")" = refuse ] || no "it went on"

world "a second run of every Job after its good end, and after the site wrote"
job 0 "MOVE_OK id=m1 sha256=*" move
job 1 "MOVE_FAILED step=preflight exit=2" move # a changed image or script makes Flux run a Job again
[ -z "$(xargs < "$ST/keys")" ] || no "the second move ran $(xargs < "$ST/keys")"
job 0 "COMPARE_OK id=m1" compare
job 0 RESUME_OK resume
echo 41 > "$ST/generation" # the site works and writes
: > "$ST/argv"
job 1 "MOVE_FAILED step=preflight exit=2" move
[ -z "$(xargs < "$ST/keys")" ] && ! grep -q '^checks' "$ST/argv" || no "the second move asked or ran something"
job 0 RESUME_OK resume
[ "$(xargs < "$ST/keys")" = "work status app" ] || no "the second resume ran $(xargs < "$ST/keys")"
[ "$(grep '^checks' "$ST/argv" | xargs)" = "checks state checks stopped checks let-in" ] \
  || no "the second resume asked $(grep '^checks' "$ST/argv" | xargs)"
job 1 "COMPARE_FAILED step=writes exit=1" compare # it only reads, and says that the application may write
aside
[ "$(cat "$ST/generation")" = 41 ] && [ "$(cat "$ST/writes")" = allow ] && [ -e "$ST/resumed" ] || no "a second run changed something"
job 1 "BACK_FAILED step=loss exit=3" back # a way back that was not accepted changes nothing, however often
job 1 "BACK_FAILED step=loss exit=3" back
aside
job 0 BACK_OK back ACCEPT_LOSS=41
after="$(sha256sum < "$ST/data/$FILE")"
job 0 BACK_OK back ACCEPT_LOSS=41 # and its own second run
[ "$(xargs < "$ST/keys")" = "work status" ] || no "the second way back ran $(xargs < "$ST/keys")"
[ "$(sha256sum < "$ST/data/$FILE")" = "$after" ] || no "the second way back changed the file"
touch "$ST/stopped"; echo "a release with a migration" > "$ST/file-reason" # later somebody stops work on the file
job 0 BACK_OK back ACCEPT_LOSS=41 # the next pin rolls the site, the volume is free, and Flux runs the Job again
[ -e "$ST/stopped" ] || no "a second way back resumed work that somebody had stopped"
grep -qF "note: work is stopped in the file, and not by the move" "$ST/log" || no "it does not say that it left the stop"
[ "$(xargs < "$ST/keys")" = "work status work status" ] || no "it ran $(xargs < "$ST/keys")"
[ "$(sha256sum < "$ST/data/$FILE")" = "$after" ] || no "it changed the file"

world "the way back, and the mark of the opening is lost"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 RESUME_OK resume
echo 41 > "$ST/generation"
rm "$(D)/open.begun"
job 1 "BACK_FAILED step=loss exit=3" back
grep -qF "LOSS 41 transactions" "$ST/log" || no "it does not count without the mark"
grep -qF "the mark of the opening is missing" "$ST/log" || no "it does not say what it found"
printf 'checks written\n1\n' > "$ST/fail" # .. and the server has no count: never 0
job 1 "BACK_FAILED step=loss exit=3" back
grep -qF "LOSS unknown transactions" "$ST/log" || no "a count that cannot be had is not unknown"
job 1 "BACK_FAILED step=loss exit=3" back ACCEPT_LOSS=0
aside
rm "$(D)"/*.done "$(D)/move.ok" # every mark is gone, and the file that is set aside still says it
job 1 "BACK_FAILED step=loss exit=3" back
grep -qF "LOSS 41 transactions" "$ST/log" || no "it does not count by the file that is set aside"
aside

world "the way back, and the Job names another move"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 RESUME_OK resume
echo 41 > "$ST/generation"
job 1 "BACK_FAILED step=loss exit=2" back MOVE_ID=m2
grep -qF "by another move than m2" "$ST/log" || no "the reason"
if grep -qF "LOSS" "$ST/log"; then no "it speaks of a loss that it cannot know"; fi
aside
[ -e "$ST/stopped" ] || no "work goes on in the old file"

world "the way back, and the directory of the move is lost"
job 0 "MOVE_OK id=m1 sha256=*" move
job 0 RESUME_OK resume
echo 41 > "$ST/generation"
mv "$(D)" "$ST/lost"
job 1 "BACK_FAILED step=loss exit=3" back # nothing here says that it was opened: the server does
grep -qF "the server says that the database is open" "$ST/log" || no "the server was not asked"
grep -qF "LOSS 41 transactions" "$ST/log" || no "it does not count"
printf 'checks state\n1\n' > "$ST/fail" # the server does not answer either: the file is not in its place, so never 0
job 1 "BACK_FAILED step=loss exit=3" back
grep -qF "the server does not answer, and the file is not in its place" "$ST/log" || no "it does not say what it found"
if grep -qF "LOSS 0" "$ST/log"; then no "it says that nothing is lost"; fi
[ -e "$ST/stopped" ] && [ ! -e "$ST/data/$FILE" ] || no "it changed something"

world "the way back before any mark, and a server that does not answer"
before="$(original)"
printf 'checks target\n1\n' > "$ST/fail"
job 1 "MOVE_FAILED step=preflight exit=1" move
printf 'checks state\n1\n' > "$ST/fail"
job 0 BACK_OK back # the file never left its place, and the site never ran on PostgreSQL
grep -qF "LOSS 0: the application was never admitted to PostgreSQL (no mark of an opening; the server: no answer)" "$ST/log" || no "the line"
[ "$(original)" = "$before" ] || no "the old file is another one"

world "the way back, and a journal at the file's place"
job 0 "MOVE_OK id=m1 sha256=*" move
echo "an empty database of a command that missed the file" > "$ST/data/$FILE"
echo "its journal" > "$ST/data/$FILE-journal"
job 0 BACK_OK back
[ "$(cat "$(D)"/made-anew-*.db-journal)" = "its journal" ] || no "the journal was not kept out of the way"
[ ! -e "$ST/data/$FILE-journal" ] || no "a journal of another database lies beside the old file"
grep -qF "$CANARY" "$ST/data/$FILE" || no "the old file is not in its place"

# ---- 7. a hosted workspace alone -------------------------------------------------------------------------------------

room() { # room <free bytes>: what `df` says
  mkdir -p "$ST/bin"
  printf '#!/bin/bash\necho "Filesystem 1-blocks Used Available Capacity Mounted"; echo "x 9 9 %s 9 /data"\n' "$1" > "$ST/bin/df"
  chmod +x "$ST/bin/df"
}

if [ ${#HOSTED[@]} -gt 0 ]; then
  world "a database that is marked for another workspace, or with another generation"
  for other in "sp-$(printf '%032d' 8):1" "$REALM:2"; do
    printf 'checks mark\n1\n' > "$ST/fail"
    job 1 "MOVE_FAILED step=* exit=1" move
    rm -f "$ST/fail"
    echo "$other" > "$ST/tenant"
    job 1 "MOVE_FAILED step=tenant exit=1" move
    [ "$(cat "$ST/tenant")" = "$other" ] || no "the mark was changed"
    rm "$ST/tenant"
  done
  job 0 "MOVE_OK id=m1 sha256=*" move
  rm "$ST/tenant" # and a mark that is gone is seen before the owner's word, and by the resume itself
  job 1 "COMPARE_FAILED step=pages exit=1" compare
  job 1 "RESUME_FAILED step=pages exit=1" resume
  [ ! -e "$ST/resumed" ] || no "work was resumed on a database that is nobody's"

  world "a workspace's name that is none"
  for bad in "" "$REALM" "$REALM:" "$REALM:0" "$REALM:x" "x$REALM:1" "$REALM
:1"; do
    for mode in preflight move compare resume; do job 1 "*_FAILED step=start exit=2" "$mode" TENANT="$bad"; done
  done
  [ ! -s "$ST/argv" ] || no "it ran something"

  world "the look at the file before the window"
  chmod -R a-w "$ST/data" # it writes nothing
  job 0 PREFLIGHT_OK preflight MOVE_ID=
  chmod -R u+w "$ST/data"
  for what in file administrator; do
    printf 'checks %s\n1\n' "$what" > "$ST/fail"
    job 1 "PREFLIGHT_FAILED step=file exit=1" preflight MOVE_ID=
  done
  mv "$ST/data/$FILE" "$ST/keep"
  job 1 "PREFLIGHT_FAILED step=file exit=1" preflight MOVE_ID= # the wrong workspace, for example
  mv "$ST/keep" "$ST/data/$FILE"

  world "the room, with the spare copy and without it"
  size="$(stat -c %s "$ST/data/$FILE")"
  mkdir "$ST/data/before-postgresql"
  room $((2 * size - 1))
  job 1 "PREFLIGHT_FAILED step=file exit=1" preflight MOVE_ID= PATH="$ST/bin:$PATH"
  grep -qF "$((2 * size)) needed" "$ST/log" || no "the figure is not told"
  job 1 "MOVE_FAILED step=preflight exit=1" move PATH="$ST/bin:$PATH"
  [ ! -e "$ST/stopped" ] || no "work was stopped before the refusal"
  cp "$ST/data/$FILE" "$ST/data/before-postgresql/off-the-volume.db"
  : > "$ST/data/before-postgresql/off-the-volume.db-shm"
  echo mine > "$ST/data/before-postgresql/off-the-volume.db.keep" # another name is another file
  job 0 PREFLIGHT_OK preflight MOVE_ID= PATH="$ST/bin:$PATH" # `move` will take it away
  [ -s "$ST/data/before-postgresql/off-the-volume.db" ] || no "the preflight took the copy away"
  room $((2 * size))
  job 0 "MOVE_OK id=m1 sha256=*" move PATH="$ST/bin:$PATH"
  if ls "$ST"/data/before-postgresql/off-the-volume.db{,-shm} 2> /dev/null; then no "the spare copy is still there"; fi
  [ -s "$ST/data/before-postgresql/off-the-volume.db.keep" ] || no "another file was removed"
  aside

  world "the window"
  at() { date -u -d "$1" +%Y%m%dT%H%M%SZ; }
  job 1 "MOVE_FAILED step=preflight exit=1" move WINDOW_START="$(at "181 minutes ago")"
  grep -qF "is over" "$ST/log" || no "the reason"
  for time in WINDOW_START_PLACEHOLDER 20260101T2000Z 20261399T200000Z; do
    job 1 "MOVE_FAILED step=preflight exit=2" move WINDOW_START="$time"
  done
  [ ! -s "$ST/keys" ] || no "it ran something"
  printf 'db export\n1\n' > "$ST/fail"
  job 1 "MOVE_FAILED step=load exit=1" move WINDOW_START="$(at "175 minutes ago")"
  job 0 "MOVE_OK id=m1 sha256=*" move WINDOW_START="$(at "190 minutes ago")" # a second try goes on from its own copy
fi

# ---- 8. the one way back before the switch, from every failure of the move ---------------------------------------------

undone() { # the way back after a move that did not end well
  local target
  target="$(cat "$ST/target")"
  job 0 BACK_OK back
  [ ! -e "$ST/stopped" ] || no "work is still stopped"
  [ "$(sed '/^worked$/d' "$ST/data/$FILE" | sha256sum)" = "$before" ] || no "the old file is another one"
  [ "$(cat "$ST/target")" = "$target" ] || no "the way back changed the target to $(cat "$ST/target")"
  if grep -q '^checks drop' "$ST/argv"; then no "the target was emptied"; fi
}
while IFS=: read -r key code; do
  world "'$key' fails, then the way back"
  before="$(original)"
  printf '%s\n%s\n' "$key" "$code" > "$ST/fail"
  job 1 "MOVE_FAILED step=* exit=$code" move
  [ ! -e "$ST/fail" ] || no "the command was never run"
  undone
done <<'FAILS'
checks image:1
checks target:1
checks state:1
migrate plan:2
checks file:1
work stop:2
work drain:2
backup:2
migrate:2
db export:1
db post-load:1
db rebuild-fulltext:1
db verify:1
db open:1
report:1
FAILS
for what in "report app" "runs app" pages; do
  world "$what differs, then the way back"
  before="$(original)"
  echo "$what" > "$ST/differ"
  job 1 "MOVE_FAILED step=* exit=1" move
  grep -qE "DIFFERENT|PAGES target" "$ST/log" || no "the difference is not told"
  undone
done

# ---- 9. the look at the file's side, beside the running site ---------------------------------------------------------

if grep -q '^mode_source() {' "$SOURCE/move.sh"; then
  REST='"lease": null, "running_runs": [], "run_requests": [], "schedule_fires": [], "validation_requests": [], "quality_jobs": {"queued": 0, "running": 0}, "blockers": [], "triggers_intact": true'
  WEDNESDAY=2026-12-23T12:00:00+00:00
  copy_of() { # copy_of <time, as in a copy's name>: a copy of the site's own backup, and what it holds
    mkdir -p "$ST/data/backups"
    echo "a copy $1 $CANARY" > "$ST/data/backups/specpulse-$1.db"
  }
  source_world() {
    world "$1"
    copy_of 20261222T020003Z
    copy_of 20261223T020001Z
    echo "by hand $CANARY" > "$ST/data/backups/by-hand.db"
    : > "$ST/data/backups/.lock"
  }
  look() { # look <expected exit code> <expected last line> [NAME=value..]: the Job as it is, with the tests' clock
    local code="$1" last="$2"; shift 2
    job "$code" "$last" source MOVE_ID= MOVE_NOW="$WEDNESDAY" "$@"
  }
  newest="restore_point=specpulse-20261223T020001Z.db sha256=$(echo "a copy 20261223T020001Z $CANARY" | sha256sum | cut -d ' ' -f 1) bytes=*"

  source_world "the look at the file"
  volume() { (cd "$ST/data" && { find . | sort; find . -type f | sort | xargs sha256sum; } | sha256sum); }
  before="$(volume)"
  chmod -R a-w "$ST/data" # the volume is mounted read-only: it writes nothing, and makes no file
  look 0 "SOURCE_OK $newest"
  [ "$(xargs < "$ST/keys")" = "work status" ] || no "the commands: $(xargs < "$ST/keys")"
  grep -qF "work status --json --db $ST/data/$FILE" "$ST/argv" || no "the product was not asked of the file"
  for word in "check weekly: ok" "volume: " "check idle: ok" "check restore-point: ok (the newest of 2 copies"; do
    grep -qF "$word" "$ST/log" || no "the log has no '$word'"
  done
  touch "$ST/stopped" # work that somebody stopped is at rest too
  look 0 "SOURCE_OK $newest"
  chmod -R u+w "$ST/data"
  rm "$ST/stopped"
  [ "$(volume)" = "$before" ] || no "the volume was changed"
  [ ! -e "$ST/data/before-postgresql" ] || no "it made the move's directory"

  source_world "the weekly backup of the cluster"
  for at in 2026-12-27T02:00:00 2026-12-27T03:00:00 2026-12-27T05:59:59; do # Sunday, from an hour before 03:00 UTC
    look 1 "SOURCE_FAILED step=window exit=1" MOVE_NOW="$at+00:00"
    [ ! -s "$ST/keys" ] || no "it asked the product before the refusal"
  done
  look 0 "SOURCE_OK *" MOVE_NOW=2026-12-27T06:00:00+00:00 RESTORE_POINT_MAX_AGE=999999
  look 0 "SOURCE_OK *" MOVE_NOW=2026-12-27T01:59:59+00:00 RESTORE_POINT_MAX_AGE=999999
  look 1 "SOURCE_FAILED step=window exit=1" MOVE_NOW=2026-12-27T06:00:00+00:00 WEEKLY_AFTER=181
  look 1 "SOURCE_FAILED step=window exit=1" MOVE_NOW=2026-12-27T01:59:59+00:00 WEEKLY_BEFORE=61
  look 1 "SOURCE_FAILED step=window exit=1" WEEKLY_SCHEDULE="0 12 * * 3" # the tests' Wednesday noon
  look 1 "SOURCE_FAILED step=window exit=1" WEEKLY_SCHEDULE="@weekly"
  for value in x 1.5 -1; do
    for name in WEEKLY_BEFORE WEEKLY_AFTER RESTORE_POINT_MAX_AGE HOOK_WAIT; do look 1 "SOURCE_FAILED step=window exit=2" "$name=$value"; done
  done

  source_world "a file that is missing, foreign or without an administrator"
  for what in file administrator; do
    printf 'checks %s\n1\n' "$what" > "$ST/fail"
    look 1 "SOURCE_FAILED step=file exit=1"
  done
  mv "$ST/data/$FILE" "$ST/keep"
  look 1 "SOURCE_FAILED step=file exit=1"
  mv "$ST/keep" "$ST/data/$FILE"

  source_world "no room for the move"
  size="$(stat -c %s "$ST/data/$FILE")"
  room $((2 * size - 1))
  look 1 "SOURCE_FAILED step=file exit=1" PATH="$ST/bin:$PATH"
  grep -qF "$((2 * size)) needed" "$ST/log" || no "the figure is not told"
  room $((2 * size))
  look 0 "SOURCE_OK *" PATH="$ST/bin:$PATH"

  source_world "work that runs, waits or holds the lease, and an unfinished backfill"
  while IFS='|' read -r what changed word; do
    CASE="not at rest: $what"
    printf '%s\n' "${REST/$what/$changed}" > "$ST/work"
    look 1 "SOURCE_FAILED step=idle exit=1"
    grep -qF "$word" "$ST/log" || no "the log has no '$word'"
    if grep -qE 'host-9:1|a-reason|run 41' "$ST/log"; then no "a value of the status is in the log"; fi
  done <<'KINDS'
"lease": null|"lease": {"owner": "host-9:1", "run_id": 41, "age_s": 3, "stale": false}|the lease is held
"lease": null|"lease": {"owner": "host-9:1", "run_id": null, "age_s": 900, "stale": true}|the lease is held, though stale
"running_runs": []|"running_runs": [{"id": 41, "trigger": "schedule", "started_at": "x"}]|running analyses: 1
"run_requests": []|"run_requests": [{"id": 5, "state": "pending", "run_id": null}]|analysis requests that wait or have begun: 1
"schedule_fires": []|"schedule_fires": [{"fire_at": "x", "state": "started", "run_id": 41}]|occurrences of the schedule that wait or have begun: 1
"validation_requests": []|"validation_requests": [{"id": 5, "state": "pending", "run_id": null}]|validation requests that wait or have begun: 1
"blockers": []|"blockers": [{"kind": "running", "run": 41, "waits": true, "message": "backfill run 41 a-reason"}]|a backfill is still running
"blockers": []|"blockers": [{"kind": "stranded", "run": 41, "waits": false, "message": "backfill run 41 a-reason"}]|no live lease names it
"blockers": []|"blockers": [{"kind": "failed", "run": 41, "waits": false, "message": "backfill run 41 a-reason"}]|a backfill did not succeed
"triggers_intact": true|"triggers_intact": false|the triggers of the work switch are not intact
KINDS
  CASE="a file that the product cannot open"
  printf '%s\n' "$REST" > "$ST/work"
  look 0 "SOURCE_OK *"
  echo '"lease": null' > "$ST/work" # an answer of another form
  look 1 "SOURCE_FAILED step=idle exit=1"
  rm "$ST/work"
  touch "$ST/unreadable" # the product cannot open the file ..
  echo "a page that is not yet in the main file" > "$ST/data/$FILE-wal"
  : > "$ST/argv"
  look 1 "SOURCE_FAILED step=idle exit=2" # .. and its journal holds data: nothing else may read it
  if grep -qF "checks idle" "$ST/argv"; then no "it judged a file that it could not read"; fi
  : > "$ST/data/$FILE-wal"
  look 0 "SOURCE_OK *" # .. and no connection holds its journal: read as it stands, by the product's own function
  grep -qF "checks idle --as-it-stands $ST/data/$FILE" "$ST/argv" || no "the file was not read as it stands"
  rm "$ST/data/$FILE-wal"
  printf 'checks idle\n1\n' > "$ST/fail"
  look 1 "SOURCE_FAILED step=idle exit=1"
  rm "$ST/unreadable"

  source_world "the copy of the site's own backup"
  look 1 "SOURCE_FAILED step=restore-point exit=1" MOVE_NOW=2026-12-24T04:00:02+00:00 # 26 hours and a second
  grep -qF "is 93601 s old" "$ST/log" || no "the age is not told"
  look 0 "SOURCE_OK $newest" MOVE_NOW=2026-12-24T04:00:01+00:00
  look 1 "SOURCE_FAILED step=restore-point exit=1" RESTORE_POINT_MAX_AGE=35998
  rm "$ST"/data/backups/specpulse-*.db
  look 1 "SOURCE_FAILED step=restore-point exit=1"
  rm -r "$ST/data/backups"
  look 1 "SOURCE_FAILED step=restore-point exit=1"

  source_world "in the window: the copy that the backup's hook writes"
  look 1 "SOURCE_FAILED step=restore-point exit=1" HOOK_WAIT=3 # no backup comes
  grep -qF "no backup was seen at work in 3 s" "$ST/log" || no "the reason"
  ( sleep 1; echo half > "$ST/data/backups/.specpulse-new.Ab12Cd34"; sleep 4
    echo "a copy 20261223T120300Z $CANARY" > "$ST/data/backups/.specpulse-new.Ab12Cd34"
    mv "$ST/data/backups/.specpulse-new.Ab12Cd34" "$ST/data/backups/specpulse-20261223T120300Z.db" ) &
  look 0 "SOURCE_OK restore_point=specpulse-20261223T120300Z.db sha256=$(echo "a copy 20261223T120300Z $CANARY" | sha256sum | cut -d ' ' -f 1) bytes=*" HOOK_WAIT=60
  wait
  grep -qF "a backup is at work in the site's pod" "$ST/log" || no "the hook was not seen"
  ( sleep 1; echo half > "$ST/data/backups/.specpulse-new.Ef56Gh78"; sleep 4; rm "$ST/data/backups/.specpulse-new.Ef56Gh78" ) &
  look 0 "SOURCE_OK restore_point=specpulse-20261223T120300Z.db *" HOOK_WAIT=60 # nothing had changed: the newest stays
  wait
  echo half > "$ST/data/backups/.specpulse-new.Ij90Kl12" # one that does not end
  look 1 "SOURCE_FAILED step=restore-point exit=1" HOOK_WAIT=3
  grep -qF "no backup was seen to end in 3 s" "$ST/log" || no "the reason"
  rm "$ST/data/backups/.specpulse-new.Ij90Kl12"

  world "the deadline of the look, while it waits for the hook"
  copy_of 20261223T020001Z
  { start source MOVE_ID= MOVE_NOW="$WEDNESDAY" HOOK_WAIT=600; } & running=$!
  for _ in $(seq 2400); do if grep -qF "volume: " "$ST/log" 2> /dev/null && grep -qF "check idle: ok" "$ST/log"; then break; fi; sleep 0.05; done
  sleep 1
  pkill -TERM -f "bash $WORK/lib/move.sh source" || no "nothing to stop"
  if wait "$running"; then no "it ended well"; fi
  [ "$(tail -n 1 "$ST/log")" = "SOURCE_FAILED step=restore-point exit=143" ] || no "the last line: $(tail -n 1 "$ST/log")"
  [ "$(cat "$ST/term")" = "SOURCE_FAILED step=restore-point exit=143" ] || no "the termination message"
  ok
fi

if [ -n "${MOVE_TABLE:-}" ]; then sort -u "$WORK/table"; fi
echo "move.sh: OK ($COUNT checks, $FILE, ${SOURCE#"$REPO_ROOT"/})"
