#!/bin/bash
# The recovery point of specpulse-pg around the move to PostgreSQL (docs/runbooks/specpulse-postgresql-cutover.md, "The
# restore rehearsal" and "The first recovery point"). The server has no WAL archive: its recovery point is the nightly
# dump. This runs that dump once, now, and with `rehearse` loads it into a scratch database and compares.
#
#   pg-recovery.sh dump       the nightly dump, once: a complete dump in /dumps as every night, and its name and digest
#   pg-recovery.sh rehearse   the same, then: the dump of $FROM is restored into the EMPTY database $SCRATCH on the same
#                             server, and every table of $FROM is compared with its restored copy, by its number of rows
#                             and by a sum over the text of every row; the sequences by their last value
#
# The last line is `<MODE>_OK ..` or `<MODE>_FAILED exit=<n>`, with `exit=143` when the run was ended: by itself,
# RECOVERY_ENDS_AFTER seconds after its start, which the Job sets below its deadline so that the pod and its log stay,
# or by a deletion. The log holds names of tables, counts and digests, and no value of a row.
#
# NOTHING HERE REMOVES A DATABASE, and nothing writes to $FROM: every session is read-only by its own setting, but the
# ones that fill $SCRATCH. $SCRATCH has a name of the rehearsal's own form, specpulse_rehearsal_r<n>: `specpulse`, a
# database of a move, or any other name is refused before anything is asked of the server. The scratch database is made,
# and taken away again, by the server's operator from an object in Git, in reviewed pull requests of their own.
#
# WHAT IT PROVES: that this night's kind of dump can be read back, whole, by this server's own tools. The restore is on
# the SAME server: it does not prove the case that the whole server is lost.
#
# The part between the two marks is the script of pg-dump-cronjob.yaml, word for word: a test keeps the two equal.
MODE="${1:-}"
FROM="${FROM:-specpulse}" # the database that the site uses
SCRATCH="${SCRATCH:-}"    # `rehearse` alone
told() { printf '%s\n' "$1" > "${RECOVERY_TERMINATION:-/dev/termination-log}" 2> /dev/null || true; }
case "$MODE" in
  dump) NAME=DUMP_ONCE ;;
  rehearse) NAME=REHEARSAL ;;
  *) echo "FATAL: the mode is dump or rehearse"; exit 2 ;;
esac
if [ -z "${RECOVERY_INNER:-}" ]; then # the last line, whatever ends the run
  code=0
  # The Job's deadline, or a deletion. This shell is the pod's first process, which gets no signal that it does not
  # catch: without this the run would go on to the kill, with no last line. The run and its dump or restore are ended,
  # and what the run cleans up at its end is cleaned up.
  stopped_from_outside() {
    trap '' TERM INT
    kill -TERM 0 2> /dev/null || true
    wait || true
    echo "${NAME}_FAILED exit=143"; told "${NAME}_FAILED exit=143"
    exit 143
  }
  trap stopped_from_outside TERM INT
  # The deadline of a Job deletes its pod, and the log goes with it. So the Job tells a time below its deadline
  # (RECOVERY_ENDS_AFTER, seconds from this start), and the run ends itself then, as on the signal: the pod stays, as
  # Failed, with its last line.
  WATCH=""
  if [[ "${RECOVERY_ENDS_AFTER:-}" =~ ^[1-9][0-9]*$ ]]; then
    ended_by_itself() {
      echo "note: this run ended itself $RECOVERY_ENDS_AFTER s after its start, before the deadline of its Job: the pod and this log stay"
      stopped_from_outside
    }
    trap ended_by_itself USR1
    (
      sleep "$RECOVERY_ENDS_AFTER" &
      napping=$!
      trap 'kill "$napping" 2> /dev/null; exit 0' TERM
      wait "$napping" && kill -USR1 "$$"
    ) > /dev/null 2>&1 &
    WATCH=$!
  elif [ -n "${RECOVERY_ENDS_AFTER:-}" ]; then
    echo "FATAL: RECOVERY_ENDS_AFTER must be a whole number of seconds"; echo "${NAME}_FAILED exit=2"; told "${NAME}_FAILED exit=2"
    exit 2
  fi
  RECOVERY_INNER=1 bash "$0" "$@" &
  wait "$!" || code=$?
  trap - TERM INT USR1
  if [ -n "$WATCH" ]; then kill "$WATCH" 2> /dev/null || true; fi
  if [ "$code" -ne 0 ]; then echo "${NAME}_FAILED exit=$code"; told "${NAME}_FAILED exit=$code"; fi
  exit "$code"
fi
if [[ ! "$FROM" =~ ^[a-z][a-z0-9_]*$ ]] || [[ "$FROM" =~ ^specpulse_rehearsal ]]; then
  echo "FATAL: FROM does not name a database of the site"; exit 2
fi
if [ "$MODE" = rehearse ] && [[ ! "$SCRATCH" =~ ^specpulse_rehearsal_r[0-9]+$ ]]; then
  echo "FATAL: SCRATCH must be specpulse_rehearsal_r<n>: never the site's database, and never one that a move filled"
  exit 2
fi
if [ "$MODE" = dump ] && [ -n "$SCRATCH" ]; then echo "FATAL: SCRATCH is for rehearse alone"; exit 2; fi

# ---- the nightly dump, word for word: begin --------------------------------------------------------------------------
# Any failure ends the run before the rename and the prune, so a broken run never replaces or
# deletes a good dump. Every pipe counts (pipefail).
set -euo pipefail
umask 077
KEEP=7
SEEN=/dumps/.application-data
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
STAGE="/dumps/.staging-${STAMP}"
FINAL="/dumps/${STAMP}"
trap '[ -z "$STAGE" ] || rm -rf "$STAGE"' EXIT
trap 'exit 1' INT TERM
echo "=== specpulse-pg dump ${STAMP} ==="

complete() { # the complete dumps, oldest first
  for d in /dumps/[0-9]*; do
    if [ -f "$d/COMPLETE" ]; then printf '%s\n' "$d"; fi
  done | sort
}
free_mb() { df -Pm /dumps | awk 'NR==2{print $4}'; }
sql() { psql -XAtq -v ON_ERROR_STOP=1 "$@" < /dev/null; }

# Every database that this role owns, asked from the server: a restore makes one with a new name, and
# it must be in the next dump without an edit here.
NAMES="$(sql -c "select datname from pg_database
  where datallowconn and not datistemplate and pg_get_userbyid(datdba) = current_user
  order by 1")"
if [ -z "$NAMES" ]; then echo "FATAL: no database to dump"; exit 1; fi

# A server that replaced a lost one has an EMPTY database. Dumped every night, it would push out every
# dump that holds data, each time as a success. So once a dump held the application's data, a run that
# finds none stops here, before anything is removed or published.
# The sign is sp.state.was_open: the application sets it when a database is opened for its writes, it
# stays for the life of the data, and a restored dump brings it along. That sp.state exists is not
# enough: the application's `migrate` makes it, with its row, in an empty database too.
WITH_DATA=""
while IFS= read -r db; do
  case "$db" in *[!A-Za-z0-9_-]*) echo "FATAL: unsafe database name"; exit 1 ;; esac
  # An assignment, not a test: a query that fails must end the run.
  is="$(sql -d "$db" -c "select to_regclass('sp.state') is not null")"
  if [ "$is" = t ]; then
    is="$(sql -d "$db" -c "select exists (select from sp.state where was_open)")"
  fi
  if [ "$is" = t ]; then WITH_DATA="$db"; fi
done <<< "$NAMES"
if [ -e "$SEEN" ] && [ -z "$WITH_DATA" ]; then
  echo "FATAL: no database here holds the application's data, and earlier dumps do: nothing published, nothing removed"
  exit 1
fi

# Before the space check: what a killed run left could fail that check for ever.
find /dumps -maxdepth 1 -name '.staging-*' -type d -mmin +480 -exec rm -rf {} +
AVAIL_MB="$(free_mb)"
echo "    free: ${AVAIL_MB} MiB"
# The prune below runs only after a dump was published, so without this a full volume would stop every
# later dump. The oldest go first, and never below TWO: this run may still fail, and then one dump
# would be all there is. If that one is damaged, or already has the fault to go back from, nothing is
# left. The rename makes the sweep above finish a removal that was killed.
while [ "$AVAIL_MB" -lt 4096 ]; do
  if [ "$(complete | wc -l)" -le 2 ]; then
    echo "FATAL: under 4 GiB free with two or fewer complete dumps, nothing started"; exit 1
  fi
  old="$(complete | sed -n 1p)"
  echo "    low on space, removing $old"
  mv -T "$old" "/dumps/.staging-old-${old##*/}"
  rm -rf "/dumps/.staging-old-${old##*/}"
  AVAIL_MB="$(free_mb)"
  echo "    free: ${AVAIL_MB} MiB"
done
mkdir "$STAGE"

# Roles and their settings. No password is in it, which also is why no superuser is needed.
pg_dumpall --globals-only --no-role-passwords > "$STAGE/globals.sql"

while IFS= read -r db; do
  pg_dump -Fc -d "$db" -f "$STAGE/$db.dump" < /dev/null
  # Reads the table of contents only. The proof of a dump is a restore (the runbook).
  pg_restore --list "$STAGE/$db.dump" > "$STAGE/$db.toc"
  echo "    $db: $(stat -c %s "$STAGE/$db.dump") bytes, $(wc -l < "$STAGE/$db.toc") entries"
done <<< "$NAMES"

# Publish: checksums, the marker, then one rename.
( cd "$STAGE" && sha256sum ./*.dump ./globals.sql > SHA256SUMS )
date -u +%Y-%m-%dT%H:%M:%SZ > "$STAGE/COMPLETE"
sync
mv -T "$STAGE" "$FINAL"
STAGE=""
# Before the prune. The runbook says when this file may go.
if [ -n "$WITH_DATA" ] && [ ! -e "$SEEN" ]; then echo "$FINAL $WITH_DATA" > "$SEEN"; fi
sync

# Only now, and only complete dumps count and go.
complete | head -n -"$KEEP" | while IFS= read -r old; do
  echo "    removing $old"; rm -rf "$old"
done
echo "    free after: $(free_mb) MiB"
echo "DUMP_OK ${FINAL}"
# ---- the nightly dump, word for word: end ----------------------------------------------------------------------------

# The dump of $FROM that was published just now, by name and digest. SHA256SUMS must vouch for it, with its whole line.
DUMPED="$FINAL/$FROM.dump"
[ -f "$DUMPED" ] || { echo "FATAL: this dump has no file $FROM.dump"; exit 1; }
( cd "$FINAL" && sha256sum -c SHA256SUMS > /dev/null ) || { echo "FATAL: the dump does not fit its SHA256SUMS"; exit 1; }
LINE="$(cd "$FINAL" && sha256sum "./$FROM.dump")"
grep -qxF -- "$LINE" "$FINAL/SHA256SUMS" || { echo "FATAL: SHA256SUMS does not vouch for $FROM.dump"; exit 1; }
SUM="${LINE%% *}"
POINT="dump=${FINAL##*/} sha256=$SUM bytes=$(stat -c %s "$DUMPED")"
echo "RECOVERY_POINT $POINT"
if [ "$MODE" = dump ]; then
  echo "DUMP_ONCE_OK $POINT"; told "DUMP_ONCE_OK $POINT"
  exit 0
fi

# ---- rehearse: the restore into the scratch database -----------------------------------------------------------------

# The sessions that fill the scratch database, and no other, may write.
writing() { PGOPTIONS="-c default_transaction_read_only=off" "$@"; }

# The operator makes the database from its object, at about the same time as this Job starts.
tries=0
until sql -d "$SCRATCH" -c "select 1" > /dev/null 2>&1; do
  tries=$((tries + 1))
  if [ "$tries" -ge 30 ]; then echo "FATAL: no database $SCRATCH after 5 minutes"; exit 1; fi
  sleep 10
done
# It is this role's own, and EMPTY: a rehearsal never loads into a database that holds anything. A second one gets a new
# number, and so a new database.
OWN="$(sql -d "$SCRATCH" -c "select pg_get_userbyid(datdba) = current_user from pg_database
  where datname = current_database()")"
[ "$OWN" = t ] || { echo "FATAL: $SCRATCH is not this role's own"; exit 1; }
HELD="$(sql -d "$SCRATCH" -c "select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace
  where n.nspname !~ '^pg_' and n.nspname <> 'information_schema'")"
[ "$HELD" = 0 ] || { echo "FATAL: $SCRATCH is not empty ($HELD relations): a rehearsal gets a new number"; exit 1; }
SIZE="$(sql -d "$FROM" -c "select pg_database_size(current_database())")"
echo "    $FROM has $SIZE bytes on the server, and $SCRATCH will take about as much"
# Nobody but its owner connects to it: it holds a copy of the site's data. (The name has passed the pattern above.)
writing psql -XAtq -v ON_ERROR_STOP=1 -d "$SCRATCH" -c "REVOKE ALL ON DATABASE \"$SCRATCH\" FROM PUBLIC" < /dev/null

# One transaction and no --clean: an error anywhere loads nothing. PostgreSQL's messages can quote a row, and this log
# is collected: none of their lines is shown, only how many hold each of four phrases.
began=$SECONDS
if ! ERRORS="$(writing pg_restore --no-owner --no-privileges --single-transaction --exit-on-error \
  -d "$SCRATCH" "$DUMPED" 2>&1 < /dev/null)"; then
  for kind in 'already exists$' 'does not exist$' 'permission denied' 'must be owner'; do
    n="$(printf '%s\n' "$ERRORS" | grep -cE -- "$kind" || true)"
    [ "$n" = 0 ] || echo "pg_restore: ${n} line(s) with \"${kind%\$}\""
  done
  echo "FATAL: the restore failed, nothing was loaded"
  exit 1
fi
echo "    restored in $((SECONDS - began)) s"

# ---- rehearse: the comparison ----------------------------------------------------------------------------------------

# A line for each table: its name, its rows, and the sum of a hash over the text of every row, which does not depend on
# their order. Then a line for each sequence with its last value. Names, counts and sums: no value of a row.
figures() { # figures <database>
  local db="$1" table row
  sql -d "$db" -c "select format('%I.%I', n.nspname, c.relname)
    from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where c.relkind = 'r' and c.relpersistence = 'p' and n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
    order by 1" > "$WORK/tables"
  while IFS= read -r table; do
    row="$(sql -d "$db" -c "select count(*) || ' ' || coalesce(sum(hashtextextended(x::text, 0)::numeric), 0)
      from $table x")"
    printf '%s %s\n' "$table" "$row"
  done < "$WORK/tables"
  sql -d "$db" -c "select 'sequence ' || format('%I.%I', schemaname, sequencename) || ' '
      || coalesce(last_value::text, 'unset')
    from pg_sequences where schemaname !~ '^pg_' order by 1"
}
WORK="$(mktemp -d)"
began=$SECONDS
figures "$FROM" > "$WORK/source"
figures "$SCRATCH" > "$WORK/scratch"
TABLES="$(grep -cv '^sequence ' "$WORK/source" || true)"
ROWS="$(awk '$1 != "sequence" { n += $(NF - 1) } END { printf "%d", n }' "$WORK/source")"
SEQUENCES="$(grep -c '^sequence ' "$WORK/source" || true)"
echo "    compared in $((SECONDS - began)) s: $TABLES tables, $ROWS rows, $SEQUENCES sequences"
if ! cmp -s "$WORK/source" "$WORK/scratch"; then
  echo "FATAL: the restored database is not its source. Something wrote to $FROM after the dump, or the dump does not"
  echo "       hold it all. The names that differ:"
  { diff "$WORK/source" "$WORK/scratch" || true; } \
    | sed -n 's/^[<>] \(sequence [^ ]*\|[^ ]*\) .*/       \1/p' | sort -u
  exit 1
fi
if [ "$TABLES" -lt 1 ] || [ "$ROWS" -lt 1 ]; then echo "FATAL: $FROM holds no row: this would prove nothing"; exit 1; fi
RESULT="$POINT tables=$TABLES rows=$ROWS figures=$(sha256sum < "$WORK/source" | cut -d ' ' -f 1) scratch=$SCRATCH"
echo "REHEARSAL_OK $RESULT"; told "REHEARSAL_OK $RESULT"
