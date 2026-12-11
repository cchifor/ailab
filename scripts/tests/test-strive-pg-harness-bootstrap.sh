#!/bin/bash
# Integration test of the strive-pg-harness bootstrap script
# (kubernetes/apps/infrastructure/strive-pg-harness/bootstrap.py) under the Job's OWN image, against a
# throwaway Postgres started inside the container. It proves:
#   1. no Secret yet (HARNESS_PASSWORD unset): exit 0 and NOTHING created.
#   2. a too-short password: exit 1 and nothing created.
#   3. first run: role `harness` LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION,
#      database `harness` OWNED by it; the role logs in with the password and can create a table in
#      the database's public schema (what the chart's migration init container does).
#   4. second run: a no-op -- "password kept", the stored verifier is byte-identical.
#   5. drift: SUPERUSER/BYPASSRLS/CREATEDB granted by hand, a membership in `app`, the database
#      handed to `app` -- all repaired by the next run.
#   6. rotation: a new HARNESS_PASSWORD is applied; the old one no longer logs in.
#   7. a database that already exists (owned by someone else) before the role does: adopted.
#   7b. a CREATE ROLE ... PASSWORD that FAILS does not log its statement (and verifier) either.
#   3b. VALID UNTIL: every run sets the role's expiry to now + HARNESS_VALID_DAYS (default 14 days),
#       which the program-cutover D4 login deadline requires; an expired role is renewed BEFORE the
#       login probe, so its password is kept, not rewritten.
#   8. no password ever appears in the script's output or in the server log, although the server
#      logs EVERY statement (log_statement = all): the session silences logging, and the server only
#      ever receives a SCRAM verifier.
# The platform's service roles (program-cutover D4 decisions A and B), managed by the SAME script:
#   9. their databases not created yet (a fresh cluster: this Job before the platform's init Job):
#      the group roles the migrations expect (airlock_admin, workflow_admin, workflow_app) and the
#      four login roles are created, with exactly their attributes and memberships; the database
#      grants are deferred, not failed.
#  10. the databases exist: each role holds exactly CONNECT on its own database and nothing on any
#      other; the owners hold USAGE, CREATE on their database's public schema and workflow_admin
#      holds it in `workflow`; each role logs in to its own database; workflow_owner can hand a
#      function to workflow_admin (migration 0036) and SET ROLE to it. With PUBLIC CONNECT revoked
#      everywhere, each role still reaches its own database and no other.
#  11. a re-run is a no-op (verifiers unchanged, "password kept").
#  12. drift (attributes, VALID UNTIL, memberships of and in the roles, a membership granted by
#      another grantor, database privileges, the schema grants) is repaired by the next run.
#  13. rotation of one role's password leaves the others untouched.
#  14. an absent Secret skips exactly that role (its drift stays), and the others are still
#      reconciled; a short password refuses the whole run before anything changes.
#  15. an unexpected grant whose ADMIN or GRANT option was already used to delegate onward
#      (memberships of and in the roles, workflow_owner's own group, database privileges) is revoked
#      with what it delegated (CASCADE); the own-database CONNECT keeps no grant option.
#  16. one role's failure does not stop the others: they are reconciled, and the run exits non-zero
#      naming the failed role.
# Decision B's transition (OWNERSHIP_PHASE=transition): keycloak and hatchet take over their databases
# from `app` while the running pods still log in as `app`:
#  17. live-shaped databases (owned by app, every object app's, btree_gist created by app): app becomes a
#      member of keycloak and hatchet (INHERIT TRUE, SET TRUE) BEFORE anything moves; each database and
#      every non-extension object in it moves to its role, one object at a time under lock_timeout; a
#      table held by another session is left with app and retried on the next run; extension members
#      and the extension stay; grants survive; app keeps reading, writing and altering through the
#      membership; airlock's objects stay app's. `ALTER ROLE app IN DATABASE <db> SET role` is set only
#      once nothing in that database is still app's.
#  18. a re-run moves nothing and grants nothing.
#  19. objects app creates during the transition: a new app session starts as the role, so its tables
#      and partitions are born owned by it; one made by a session that dropped the role (a pooled
#      connection from before) is moved by the next run.
#  20. drift of the transition state (the membership's options, an extra member, the database handed
#      back to app as the old init Job did, the per-database setting) is repaired by the next run.
#  21. OWNERSHIP_PHASE unset or unknown refuses the run before anything changes.
#  22. a per-database setting that is there while app still owns something (drifted to another role,
#      or the role's own) is RESET, never set: a session started as the role could not read app's
#      objects. It is SET again only once nothing there is app's.
#  23. an unexpected error on one object (not a lock or a vanished object) is logged with the role,
#      the object and the SQLSTATE and message, never the statement; that object stays app's for the
#      next run, the other objects still move, the roles after it are still reconciled, and the run
#      exits non-zero naming the role.
# The end of the transition (OWNERSHIP_PHASE=final), once keycloak and hatchet log in as themselves:
#  24. the gate: a database where app still owns something (a busy leftover) or still has a session
#      keeps the transition state (the membership and PUBLIC CONNECT; the setting by 22's rule) and
#      the run says why; harness's database, which has no gate, loses PUBLIC CONNECT at once.
#  25. the gate open: app's setting is reset and its membership revoked; PUBLIC CONNECT is revoked on
#      harness, keycloak and hatchet, each owner and pg_monitor (the CNPG metrics exporter and the dw
#      read-only roles inherit it) keep CONNECT; nobody else gets in, app included, and keycloak,
#      hatchet and harness reach only their own database. Fresh connections are what is tested.
#  26. a re-run changes nothing; an object handed back to app is moved without re-granting anything.
#  27. harness's login probe runs in its own database: it keeps working with PUBLIC CONNECT revoked on
#      `postgres` too, and harness gets no CONNECT there.
#  28. the rollback is OWNERSHIP_PHASE=transition: it restores the membership, the setting and
#      PUBLIC CONNECT (explicit compensating grants, not a code revert); final then ends it again.
# Requires docker (the manifests CI job has it). Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DIR="$REPO_ROOT/kubernetes/apps/infrastructure/strive-pg-harness"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

IMAGE="$(sed -n 's/^ *image: *\(ghcr.io\/cloudnative-pg\/postgresql:[^ ]*\).*/\1/p' "$DIR/bootstrap-job.yaml" | head -1)"
[ -n "$IMAGE" ] || { echo "cannot find the Job image in $DIR/bootstrap-job.yaml" >&2; exit 1; }
cp "$DIR/bootstrap.py" "$WORK/bootstrap.py"

cat > "$WORK/driver.sh" <<'DRIVER'
set -euo pipefail
BIN=/usr/lib/postgresql/16/bin
export PGDATA=/tmp/pgdata
fail() { echo "FAIL: $*" >&2; exit 1; }
echo "su-pw-for-test" > /tmp/pw
"$BIN/initdb" -U postgres --auth-local=trust --auth-host=scram-sha-256 --pwfile=/tmp/pw >/tmp/initdb.log 2>&1
cat >> "$PGDATA/postgresql.conf" <<CONF
listen_addresses = '127.0.0.1'
unix_socket_directories = '/tmp'
password_encryption = scram-sha-256
log_statement = 'all'
logging_collector = off
CONF
"$BIN/pg_ctl" -w -o "-p 5432" -l /tmp/pg.log start >/dev/null
PSQL="$BIN/psql -h /tmp -U postgres -v ON_ERROR_STOP=1 -qtA"
$PSQL -d postgres -c "CREATE ROLE app LOGIN PASSWORD 'app-pw' CREATEROLE"

PW1="harness-first-0123456789abcdef"
PW2="harness-second-fedcba9876543210"
export PGHOST=127.0.0.1 PGPORT=5432 PGUSER=postgres PGPASSWORD=su-pw-for-test PGDATABASE=postgres PGSSLMODE=disable
export OWNERSHIP_PHASE=transition # decision B's transition (the Job's value); 19 refuses others
N=0
run() { # run <password-or-empty> ; output in /tmp/run.$N
  N=$((N + 1))
  if [ -n "$1" ]; then HARNESS_PASSWORD="$1" python3 -u /w/bootstrap.py >/tmp/run.$N 2>&1; else
    env -u HARNESS_PASSWORD python3 -u /w/bootstrap.py >/tmp/run.$N 2>&1; fi
}
expect() { grep -q "$2" /tmp/run.$1 || { cat /tmp/run.$1 >&2; fail "run $1: expected '$2'"; }; }
q() { $PSQL -d postgres -c "$1"; }
attrs() { q "SELECT rolcanlogin::text||rolsuper::text||rolbypassrls::text||rolcreatedb::text||rolcreaterole::text||rolreplication::text FROM pg_roles WHERE rolname='harness'"; }
owner() { q "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='harness'"; }
login() { PGPASSWORD="$1" "$BIN/psql" -h 127.0.0.1 -U harness -d harness -qtAc "SELECT current_user" 2>/dev/null; }
verifier() { q "SELECT rolpassword FROM pg_authid WHERE rolname='harness'"; }
# Days from now until the role expires, to one decimal; empty when no VALID UNTIL is set.
valid_days() { q "SELECT round((extract(epoch FROM rolvaliduntil - now()) / 86400)::numeric, 1) FROM pg_roles WHERE rolname='harness'"; }
near() { awk -v v="$1" -v want="$2" 'BEGIN { exit !(v != "" && v >= want - 0.2 && v <= want + 0.2) }'; }

# 1. no Secret yet
run "" || fail "a missing Secret must exit 0"
expect $N "not rendered yet"
[ -z "$(q "SELECT 1 FROM pg_roles WHERE rolname='harness'")" ] || fail "role created without a password"
[ -z "$(owner)" ] || fail "database created without a password"
echo "1: no Secret -> nothing done, exit 0"

# 2. too short
if run "short"; then fail "a short password must fail"; fi
expect $N "shorter than"
[ -z "$(q "SELECT 1 FROM pg_roles WHERE rolname='harness'")" ] || fail "role created from a short password"
echo "2: short password -> refused"

# 3. first run
run "$PW1" || { cat /tmp/run.$N >&2; fail "first run"; }
expect $N "role harness created"
expect $N "database harness created, owner harness"
[ "$(attrs)" = "truefalsefalsefalsefalsefalse" ] || fail "attributes after create: $(attrs)"
[ "$(owner)" = harness ] || fail "owner after create: $(owner)"
[ "$(login "$PW1")" = harness ] || fail "harness cannot log in with the Secret's password"
PGPASSWORD="$PW1" "$BIN/psql" -h 127.0.0.1 -U harness -d harness -v ON_ERROR_STOP=1 -qtAc "CREATE TABLE migrations_probe (id int)" \
  || fail "harness cannot create a table in its own database"
case "$(verifier)" in SCRAM-SHA-256\$*) ;; *) fail "stored password is not a SCRAM verifier" ;; esac
# The session silences statement logging: even the VERIFIER (an offline-crackable hash) must not
# reach the statement log the platform's pods/log readers can see.
grep -q -F -- "$(verifier)" /tmp/pg.log && fail "the SCRAM verifier reached the statement log"
echo "3: first run -> role + database, login works, migrations can create tables"

# 3b. VALID UNTIL: set on create, renewed every run, an expired role renewed before the login probe
near "$(valid_days)" 14 || fail "VALID UNTIL after create: '$(valid_days)' days, expected about 14"
V0="$(verifier)"
q "ALTER ROLE harness VALID UNTIL '2000-01-01 00:00:00+00'"
[ -z "$(login "$PW1")" ] || fail "test setup: an expired role still logs in"
run "$PW1" || fail "expired-role run"
expect $N "password kept"
near "$(valid_days)" 14 || fail "VALID UNTIL after renewal: '$(valid_days)' days, expected about 14"
[ "$(verifier)" = "$V0" ] || fail "renewing an expired role rewrote its password verifier"
[ "$(login "$PW1")" = harness ] || fail "a renewed role cannot log in"
HARNESS_VALID_DAYS=3 HARNESS_PASSWORD="$PW1" python3 -u /w/bootstrap.py >/tmp/run.days 2>&1 || { cat /tmp/run.days >&2; fail "HARNESS_VALID_DAYS run"; }
near "$(valid_days)" 3 || fail "HARNESS_VALID_DAYS=3 gave '$(valid_days)' days"
if HARNESS_VALID_DAYS=0 HARNESS_PASSWORD="$PW1" python3 -u /w/bootstrap.py >/tmp/run.zero 2>&1; then fail "HARNESS_VALID_DAYS=0 must be refused"; fi
grep -q "HARNESS_VALID_DAYS" /tmp/run.zero || { cat /tmp/run.zero >&2; fail "the refusal must name HARNESS_VALID_DAYS"; }
run "$PW1" || fail "back to the default"
near "$(valid_days)" 14 || fail "the default did not come back: '$(valid_days)'"
echo "3b: VALID UNTIL -> now + 14 d on every run; an expired role renewed with its password kept; HARNESS_VALID_DAYS honoured, 0 refused"

# 4. second run is a no-op
V1="$(verifier)"
run "$PW1" || fail "second run"
expect $N "password kept"
expect $N "database harness present, owner harness"
[ "$(verifier)" = "$V1" ] || fail "a no-op run rewrote the password verifier"
echo "4: re-run -> no-op, verifier unchanged"

# 5. drift is repaired
q "ALTER ROLE harness SUPERUSER BYPASSRLS CREATEDB CREATEROLE REPLICATION"
q "GRANT app TO harness"
q "ALTER DATABASE harness OWNER TO app"
run "$PW1" || fail "drift run"
expect $N "revoked unexpected membership app"
expect $N "owner repaired: app -> harness"
[ "$(attrs)" = "truefalsefalsefalsefalsefalse" ] || fail "attributes after repair: $(attrs)"
[ "$(owner)" = harness ] || fail "owner after repair: $(owner)"
[ -z "$(q "SELECT 1 FROM pg_auth_members WHERE member='harness'::regrole")" ] || fail "membership survived"
echo "5: drift (attributes, membership, owner) -> repaired"

# 5b. NOLOGIN by hand: LOGIN comes back and the password still works
q "ALTER ROLE harness NOLOGIN"
run "$PW1" || fail "nologin run"
[ "$(login "$PW1")" = harness ] || fail "LOGIN not restored"
echo "5b: NOLOGIN -> LOGIN restored"

# 6. rotation
run "$PW2" || fail "rotation run"
expect $N "password set from the Secret"
[ "$(login "$PW2")" = harness ] || fail "new password does not log in"
[ -z "$(login "$PW1")" ] || fail "old password still logs in"
echo "6: rotation -> new password in, old out"

# 7. a pre-existing database owned by someone else, before the role exists
q "DROP DATABASE harness"; q "DROP ROLE harness"
q "CREATE DATABASE harness OWNER app"
run "$PW1" || fail "adopt run"
expect $N "role harness created"
expect $N "owner repaired: app -> harness"
[ "$(owner)" = harness ] || fail "pre-existing database not adopted"
echo "7: pre-existing database -> adopted"

# 7b. a password statement that FAILS must not log its text either (log_min_error_statement): a
# reserved role name makes CREATE ROLE ... PASSWORD error out after the verifier was bound.
if HARNESS_ROLE=pg_harness_reserved HARNESS_DATABASE=harness_reserved HARNESS_PASSWORD="$PW1" python3 -u /w/bootstrap.py >/tmp/run.err 2>&1; then
  fail "CREATE ROLE with a reserved name must fail"
fi
grep -q 'is reserved' /tmp/pg.log || fail "test setup: the server did not log the reserved-name error"
grep -q 'SCRAM-SHA-256' /tmp/pg.log && fail "a failed password statement wrote its verifier to the server log"
echo "7b: failed password statement -> nothing of it in the server log"

# ---- the platform's service roles ------------------------------------------------------------
KC1="keycloak-first-0123456789abcdef"; KC2="keycloak-second-fedcba9876543210"
HT1="hatchet-first-0123456789abcdef"
AO1="airlock-owner-first-0123456789ab"
WO1="workflow-owner-first-0123456789a"
SERVICE_ROLES="keycloak hatchet airlock_owner workflow_owner"
srun() { # srun [VAR=value ...] ; the four service passwords plus the harness's, overridable per call
  N=$((N + 1))
  env HARNESS_PASSWORD="$PW1" KEYCLOAK_PASSWORD="$KC1" HATCHET_PASSWORD="$HT1" \
    AIRLOCK_OWNER_PASSWORD="$AO1" WORKFLOW_OWNER_PASSWORD="$WO1" "$@" python3 -u /w/bootstrap.py >/tmp/run.$N 2>&1
}
# login, superuser, bypassrls, createdb, createrole, replication, inherit, VALID UNTIL
rattrs() { q "SELECT concat_ws(',', rolcanlogin::text, rolsuper::text, rolbypassrls::text, rolcreatedb::text, rolcreaterole::text, rolreplication::text, rolinherit::text, coalesce(rolvaliduntil::text, 'null')) FROM pg_roles WHERE rolname='$1'"; }
# memberships OF the role: group:admin:inherit:set
member_of() { q "SELECT string_agg(r.rolname||':'||m.admin_option||':'||m.inherit_option||':'||m.set_option, ' ' ORDER BY r.rolname) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid WHERE m.member='$1'::regrole"; }
# members IN the role
members_in() { q "SELECT count(*) FROM pg_auth_members WHERE roleid='$1'::regrole"; }
# explicit database privileges of the role, everywhere: datname:privilege
# ...with `*` after a privilege held WITH GRANT OPTION
dbacl() { q "SELECT coalesce(string_agg(d.datname||':'||a.privilege_type||CASE WHEN a.is_grantable THEN '*' ELSE '' END, ' ' ORDER BY d.datname, a.privilege_type), '') FROM pg_database d, aclexplode(d.datacl) a WHERE a.grantee='$1'::regrole"; }
# explicit schema privileges on public in <db> for <role>
schacl() { $PSQL -d "$1" -c "SELECT coalesce(string_agg(a.privilege_type, ',' ORDER BY a.privilege_type), '') FROM pg_namespace n, aclexplode(n.nspacl) a WHERE n.nspname='public' AND a.grantee='$2'::regrole"; }
slogin() { PGPASSWORD="$2" "$BIN/psql" -h 127.0.0.1 -U "$1" -d "$3" -qtAc "SELECT current_user" 2>/dev/null; }
sverifier() { q "SELECT rolpassword FROM pg_authid WHERE rolname='$1'"; }
# members IN the role: member:admin:inherit:set
members_of_role() { q "SELECT coalesce(string_agg(m.rolname||':'||a.admin_option||':'||a.inherit_option||':'||a.set_option, ' ' ORDER BY m.rolname), '') FROM pg_auth_members a JOIN pg_roles m ON m.oid=a.member WHERE a.roleid='$1'::regrole"; }
dbowner() { q "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='$1'"; }
# t when PUBLIC holds CONNECT on <db> (a NULL ACL is the default, which grants it)
public_connect() { q "SELECT coalesce(bool_or(a.grantee = 0 AND a.privilege_type = 'CONNECT'), false) FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a WHERE d.datname='$1'"; }
# explicit CONNECT grantees of <db>, sorted
connect_acl() { q "SELECT coalesce(string_agg(g, ' ' ORDER BY g), '') FROM (SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS g FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a WHERE d.datname='$1' AND a.privilege_type='CONNECT') x"; }
# app's per-database settings in <db> (decision B's transition: role=<db's role>)
app_setting() { q "SELECT coalesce(array_to_string(setconfig, ','), '') FROM pg_db_role_setting WHERE setrole='app'::regrole AND setdatabase=(SELECT oid FROM pg_database WHERE datname='$1')"; }
kq() { $PSQL -d "$1" -c "$2"; }
app_q() { PGPASSWORD=app-pw "$BIN/psql" -h 127.0.0.1 -U app -d "$1" -v ON_ERROR_STOP=1 -qtA -c "$2"; }
relowner() { kq "$1" "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='$2'::regclass"; }
# Everything <role> owns in <db> that is not an extension or one of its members (temp schemas aside).
owned_by() { kq "$1" "SELECT count(*) FROM (
  SELECT 'pg_class'::regclass c, oid FROM pg_class WHERE relowner='$2'::regrole AND relnamespace::regnamespace::text !~ '^(pg_temp_|pg_toast_temp_|pg_catalog\$|information_schema\$)'
  UNION ALL SELECT 'pg_proc'::regclass, oid FROM pg_proc WHERE proowner='$2'::regrole AND pronamespace::regnamespace::text !~ '^(pg_catalog|information_schema)\$'
  UNION ALL SELECT 'pg_type'::regclass, oid FROM pg_type WHERE typowner='$2'::regrole AND typnamespace::regnamespace::text !~ '^(pg_temp_|pg_toast_temp_|pg_catalog\$|information_schema\$)'
  UNION ALL SELECT 'pg_namespace'::regclass, oid FROM pg_namespace WHERE nspowner='$2'::regrole AND nspname !~ '^pg_'
  ) o WHERE NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid=o.c AND d.objid=o.oid AND d.deptype='e')"; }
LOGIN_NOBYPASS="true,false,false,false,false,false,true,infinity"
LOGIN_BYPASS="true,false,true,false,false,false,true,infinity"

# 9. a fresh cluster: this Job runs before the platform's init Job has created the databases
q "DROP DATABASE IF EXISTS harness_reserved"
srun || { cat /tmp/run.$N >&2; fail "service roles: first run"; }
for r in $SERVICE_ROLES; do expect $N "role $r created"; done
for g in airlock_admin workflow_admin workflow_app; do expect $N "group role $g created"; done
expect $N "database workflow absent"
[ "$(rattrs keycloak)" = "$LOGIN_NOBYPASS" ] || fail "keycloak attributes: $(rattrs keycloak)"
[ "$(rattrs hatchet)" = "$LOGIN_NOBYPASS" ] || fail "hatchet attributes: $(rattrs hatchet)"
[ "$(rattrs airlock_owner)" = "$LOGIN_BYPASS" ] || fail "airlock_owner attributes: $(rattrs airlock_owner)"
[ "$(rattrs workflow_owner)" = "$LOGIN_BYPASS" ] || fail "workflow_owner attributes: $(rattrs workflow_owner)"
# The groups exactly as migrations 0001 (workflow) and 0002 (airlock) create them.
[ "$(rattrs airlock_admin)" = "false,false,true,false,false,false,true,null" ] || fail "airlock_admin attributes: $(rattrs airlock_admin)"
[ "$(rattrs workflow_admin)" = "false,false,true,false,false,false,true,null" ] || fail "workflow_admin attributes: $(rattrs workflow_admin)"
[ "$(rattrs workflow_app)" = "false,false,false,false,false,false,true,null" ] || fail "workflow_app attributes: $(rattrs workflow_app)"
for r in keycloak hatchet airlock_owner; do [ -z "$(member_of $r)" ] || fail "$r holds memberships: $(member_of $r)"; done
[ "$(member_of workflow_owner)" = "workflow_admin:false:true:true" ] || fail "workflow_owner memberships: $(member_of workflow_owner)"
for r in $SERVICE_ROLES; do
  [ -z "$(dbacl $r)" ] || fail "$r holds database privileges before its database exists: $(dbacl $r)"
  case "$(sverifier $r)" in SCRAM-SHA-256\$*) ;; *) fail "$r's stored password is not a SCRAM verifier" ;; esac
  grep -q -F -- "$(sverifier $r)" /tmp/pg.log && fail "$r's SCRAM verifier reached the statement log"
done
echo "9: fresh cluster -> groups and the four roles created exactly; database grants deferred"

# 10. the platform's init Job has created the databases (OWNER app)
for d in keycloak hatchet airlock workflow; do q "CREATE DATABASE $d OWNER app"; done
srun || { cat /tmp/run.$N >&2; fail "service roles: run with the databases present"; }
# keycloak and hatchet own their databases (the transition), so they hold the owner's privileges there.
[ "$(dbacl keycloak)" = "keycloak:CONNECT keycloak:CREATE keycloak:TEMPORARY" ] || fail "keycloak database privileges: $(dbacl keycloak)"
[ "$(dbacl hatchet)" = "hatchet:CONNECT hatchet:CREATE hatchet:TEMPORARY" ] || fail "hatchet database privileges: $(dbacl hatchet)"
[ "$(dbacl airlock_owner)" = "airlock:CONNECT" ] || fail "airlock_owner database privileges: $(dbacl airlock_owner)"
[ "$(dbacl workflow_owner)" = "workflow:CONNECT" ] || fail "workflow_owner database privileges: $(dbacl workflow_owner)"
[ "$(schacl airlock airlock_owner)" = "CREATE,USAGE" ] || fail "airlock_owner on airlock.public: $(schacl airlock airlock_owner)"
[ "$(schacl workflow workflow_owner)" = "CREATE,USAGE" ] || fail "workflow_owner on workflow.public: $(schacl workflow workflow_owner)"
[ "$(schacl workflow workflow_admin)" = "CREATE,USAGE" ] || fail "workflow_admin on workflow.public: $(schacl workflow workflow_admin)"
[ -z "$(schacl airlock airlock_admin)" ] || fail "airlock_admin needs no schema grant: $(schacl airlock airlock_admin)"
[ "$(slogin keycloak "$KC1" keycloak)" = keycloak ] || fail "keycloak cannot log in to its database"
[ "$(slogin hatchet "$HT1" hatchet)" = hatchet ] || fail "hatchet cannot log in to its database"
[ "$(slogin airlock_owner "$AO1" airlock)" = airlock_owner ] || fail "airlock_owner cannot log in to its database"
[ "$(slogin workflow_owner "$WO1" workflow)" = workflow_owner ] || fail "workflow_owner cannot log in to its database"
PGPASSWORD="$AO1" "$BIN/psql" -h 127.0.0.1 -U airlock_owner -d airlock -v ON_ERROR_STOP=1 -qtAc "CREATE TABLE owner_probe (id int); DROP TABLE owner_probe" \
  || fail "airlock_owner cannot create a table in airlock.public"
# Migration 0036's shape, as the owner and NOT a superuser: a function handed to workflow_admin needs
# the owner's SET on workflow_admin and workflow_admin's CREATE on the schema. Then SET ROLE works.
PGPASSWORD="$WO1" "$BIN/psql" -h 127.0.0.1 -U workflow_owner -d workflow -v ON_ERROR_STOP=1 -qtA >/dev/null <<'SQL' || fail "workflow_owner cannot hand a function to workflow_admin"
CREATE FUNCTION owner_probe() RETURNS int LANGUAGE sql AS 'SELECT 1';
ALTER FUNCTION owner_probe() OWNER TO workflow_admin;
CREATE OR REPLACE FUNCTION owner_probe() RETURNS int LANGUAGE sql AS 'SELECT 2';
SET ROLE workflow_admin;
RESET ROLE;
DROP FUNCTION owner_probe();
SQL
# Decision B's "connects only to its own database": with PUBLIC CONNECT revoked everywhere (what a
# later change does), each role still reaches its own database and no other.
for d in postgres harness keycloak hatchet airlock workflow; do q "REVOKE CONNECT ON DATABASE $d FROM PUBLIC" 2>/dev/null || true; done
srun HARNESS_PASSWORD= || { cat /tmp/run.$N >&2; fail "service roles: run with PUBLIC CONNECT revoked"; }
expect $N "password kept"
# The transition keeps PUBLIC CONNECT on keycloak's and hatchet's databases (the end of it revokes
# it, scenario 21): the run restores it, so only the other four are graded here.
for d in keycloak hatchet; do [ "$(public_connect $d)" = t ] || fail "the transition did not restore PUBLIC CONNECT on $d"; done
for pair in keycloak:$KC1:keycloak hatchet:$HT1:hatchet airlock_owner:$AO1:airlock workflow_owner:$WO1:workflow; do
  r="${pair%%:*}"; rest="${pair#*:}"; pw="${rest%%:*}"; own="${rest#*:}"
  [ "$(slogin "$r" "$pw" "$own")" = "$r" ] || fail "$r cannot reach its own database $own without PUBLIC CONNECT"
  for d in postgres harness airlock workflow; do
    [ "$d" = "$own" ] && continue
    [ -z "$(slogin "$r" "$pw" "$d")" ] || fail "$r reaches database $d"
  done
done
for d in postgres harness keycloak hatchet airlock workflow; do q "GRANT CONNECT ON DATABASE $d TO PUBLIC"; done
for d in keycloak hatchet; do
  [ "$(dbowner $d)" = "$d" ] || fail "database $d owner: $(dbowner $d), expected $d (the transition)"
  [ "$(members_of_role $d)" = "app:false:true:true" ] || fail "$d members: $(members_of_role $d)"
  [ "$(app_setting $d)" = "role=$d" ] || fail "app's setting in $d: '$(app_setting $d)'"
  [ "$(schacl $d $d)" = "CREATE,USAGE" ] || fail "$d on $d.public: $(schacl $d $d)"
done
echo "10: databases present -> CONNECT on its own database only, schema grants, logins; 0036's hand-off works as the owner; keycloak and hatchet own theirs"

# 11. re-run is a no-op
for r in $SERVICE_ROLES; do eval "V_$r=\"\$(sverifier $r)\""; done
srun || { cat /tmp/run.$N >&2; fail "service roles: re-run"; }
for r in $SERVICE_ROLES; do
  expect $N "role $r present; attributes re-asserted, password kept"
  [ "$(sverifier $r)" = "$(eval echo "\$V_$r")" ] || fail "a no-op run rewrote $r's verifier"
done
expect $N "group role workflow_admin present"
echo "11: re-run -> no-op for every service role"

# 12. drift is repaired
q "ALTER ROLE keycloak SUPERUSER BYPASSRLS CREATEDB CREATEROLE REPLICATION NOINHERIT NOLOGIN VALID UNTIL '2000-01-01 00:00:00+00'"
q "ALTER ROLE airlock_owner NOBYPASSRLS CREATEDB"
q "ALTER ROLE workflow_owner NOBYPASSRLS"
# (not app: app is a member of hatchet during the transition, and PG refuses a circular grant)
q "GRANT workflow_app TO hatchet"
q "GRANT workflow_admin TO airlock_owner"
q "REVOKE workflow_admin FROM workflow_owner"
q "GRANT workflow_admin TO workflow_owner WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
q "GRANT airlock_owner TO app"
# A membership granted by ANOTHER grantor: a plain superuser REVOKE does not remove it in PG16.
q "CREATE ROLE drift_grantor NOLOGIN"; q "GRANT pg_read_all_data TO drift_grantor WITH ADMIN TRUE"
q "SET ROLE drift_grantor; GRANT pg_read_all_data TO keycloak GRANTED BY drift_grantor"
q "GRANT CONNECT ON DATABASE workflow TO keycloak"
q "GRANT CREATE, TEMPORARY ON DATABASE keycloak TO keycloak"
q "GRANT CONNECT ON DATABASE airlock TO hatchet"
# ...and a database privilege granted by a NON-owner (a grant-option holder): a superuser's plain
# REVOKE acts as the owner and would leave it in place.
q "GRANT CONNECT ON DATABASE workflow TO drift_grantor WITH GRANT OPTION"
q "SET ROLE drift_grantor; GRANT CONNECT ON DATABASE workflow TO hatchet"
q "REVOKE CONNECT ON DATABASE hatchet FROM hatchet"
$PSQL -d workflow -c "REVOKE USAGE, CREATE ON SCHEMA public FROM workflow_admin"
$PSQL -d airlock -c "REVOKE CREATE ON SCHEMA public FROM airlock_owner"
srun || { cat /tmp/run.$N >&2; fail "service roles: drift run"; }
expect $N "revoked unexpected membership workflow_app from hatchet"
expect $N "revoked unexpected membership pg_read_all_data from keycloak"
expect $N "revoked unexpected member app of airlock_owner"
[ "$(rattrs keycloak)" = "$LOGIN_NOBYPASS" ] || fail "keycloak attributes after repair: $(rattrs keycloak)"
[ "$(rattrs airlock_owner)" = "$LOGIN_BYPASS" ] || fail "airlock_owner attributes after repair: $(rattrs airlock_owner)"
[ "$(rattrs workflow_owner)" = "$LOGIN_BYPASS" ] || fail "workflow_owner attributes after repair: $(rattrs workflow_owner)"
for r in keycloak hatchet airlock_owner; do [ -z "$(member_of $r)" ] || fail "$r memberships after repair: $(member_of $r)"; done
[ "$(member_of workflow_owner)" = "workflow_admin:false:true:true" ] || fail "workflow_owner memberships after repair: $(member_of workflow_owner)"
for r in airlock_owner workflow_owner; do [ "$(members_in $r)" = 0 ] || fail "$r still has members"; done
# The transition's one exception: app is a member of keycloak and hatchet, and nobody else.
for r in keycloak hatchet; do [ "$(members_of_role $r)" = "app:false:true:true" ] || fail "$r members after repair: $(members_of_role $r)"; done
[ "$(dbacl keycloak)" = "keycloak:CONNECT keycloak:CREATE keycloak:TEMPORARY" ] || fail "keycloak database privileges after repair: $(dbacl keycloak)"
[ "$(dbacl hatchet)" = "hatchet:CONNECT hatchet:CREATE hatchet:TEMPORARY" ] || fail "hatchet database privileges after repair: $(dbacl hatchet)"
[ "$(schacl workflow workflow_admin)" = "CREATE,USAGE" ] || fail "workflow_admin schema grant not repaired: $(schacl workflow workflow_admin)"
[ "$(schacl airlock airlock_owner)" = "CREATE,USAGE" ] || fail "airlock_owner schema grant not repaired: $(schacl airlock airlock_owner)"
[ "$(slogin keycloak "$KC1" keycloak)" = keycloak ] || fail "keycloak cannot log in after the repair (expired or NOLOGIN)"
[ "$(sverifier keycloak)" = "$V_keycloak" ] || fail "repairing keycloak's attributes rewrote its password"
q "REVOKE pg_read_all_data FROM drift_grantor"; q "REVOKE CONNECT ON DATABASE workflow FROM drift_grantor"; q "DROP ROLE drift_grantor"
echo "12: drift (attributes, expiry, memberships, other grantor, database and schema privileges) -> repaired"

# 13. rotation of one role
srun KEYCLOAK_PASSWORD="$KC2" || { cat /tmp/run.$N >&2; fail "service roles: rotation run"; }
expect $N "role keycloak present; attributes re-asserted, password set from the Secret"
expect $N "role hatchet present; attributes re-asserted, password kept"
[ "$(slogin keycloak "$KC2" keycloak)" = keycloak ] || fail "keycloak's new password does not log in"
[ -z "$(slogin keycloak "$KC1" keycloak)" ] || fail "keycloak's old password still logs in"
[ "$(sverifier hatchet)" = "$V_hatchet" ] || fail "rotating keycloak touched hatchet"
echo "13: rotation of one role -> applied to it alone"

# 14. an absent Secret skips exactly that role; a short one refuses the whole run
q "ALTER ROLE hatchet CREATEDB"
q "ALTER ROLE workflow_owner CREATEDB"
srun KEYCLOAK_PASSWORD="$KC2" HATCHET_PASSWORD= || { cat /tmp/run.$N >&2; fail "service roles: run without hatchet's Secret"; }
expect $N "Secret strive-pg-hatchet is not rendered yet"
grep -qE "role hatchet (created|present)" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "a role without its Secret was touched"; }
[ "$(rattrs hatchet)" = "true,false,false,true,false,false,true,infinity" ] || fail "hatchet changed without its Secret: $(rattrs hatchet)"
[ "$(rattrs workflow_owner)" = "$LOGIN_BYPASS" ] || fail "workflow_owner not reconciled while hatchet was skipped"
# hatchet owns its database now: hand it back before dropping the role.
$PSQL -d hatchet -c "REASSIGN OWNED BY hatchet TO app" -c "DROP OWNED BY hatchet"; q "DROP OWNED BY hatchet"; q "DROP ROLE hatchet"
srun KEYCLOAK_PASSWORD="$KC2" HATCHET_PASSWORD= || fail "service roles: run without hatchet's Secret, role absent"
[ -z "$(q "SELECT 1 FROM pg_roles WHERE rolname='hatchet'")" ] || fail "hatchet created without its Secret"
q "ALTER ROLE workflow_owner CREATEDB"
if srun KEYCLOAK_PASSWORD="$KC2" AIRLOCK_OWNER_PASSWORD=short; then fail "a short service password must refuse the run"; fi
expect $N "strive-pg-airlock-owner is shorter than"
[ -z "$(q "SELECT 1 FROM pg_roles WHERE rolname='hatchet'")" ] || fail "a refused run created hatchet"
[ "$(rattrs workflow_owner)" = "true,false,true,true,false,false,true,infinity" ] || fail "a refused run changed workflow_owner"
srun KEYCLOAK_PASSWORD="$KC2" || { cat /tmp/run.$N >&2; fail "service roles: final run"; }
expect $N "role hatchet created"
[ "$(slogin hatchet "$HT1" hatchet)" = hatchet ] || fail "hatchet does not log in after re-creation"
echo "14: an absent Secret skips only its role; a short one refuses the run untouched"

# 15. grants whose ADMIN / GRANT option was already used to delegate onward
q "CREATE ROLE delegate_target NOLOGIN"
q "GRANT pg_read_all_data TO hatchet WITH ADMIN TRUE"
q "SET ROLE hatchet; GRANT pg_read_all_data TO delegate_target"
q "GRANT airlock_owner TO app WITH ADMIN TRUE"
q "SET ROLE app; GRANT airlock_owner TO delegate_target"
q "REVOKE workflow_admin FROM workflow_owner"
q "GRANT workflow_admin TO workflow_owner WITH ADMIN TRUE, INHERIT TRUE, SET TRUE"
q "SET ROLE workflow_owner; GRANT workflow_admin TO delegate_target"
q "GRANT CONNECT ON DATABASE workflow TO keycloak WITH GRANT OPTION"
q "SET ROLE keycloak; GRANT CONNECT ON DATABASE workflow TO delegate_target"
# (on airlock_owner: keycloak and hatchet own their databases during the transition, and an owner's
# grant options are implicit)
q "GRANT CONNECT ON DATABASE airlock TO airlock_owner WITH GRANT OPTION"
q "SET ROLE airlock_owner; GRANT CONNECT ON DATABASE airlock TO delegate_target"
[ "$(dbacl airlock_owner)" = "airlock:CONNECT*" ] || fail "test setup: airlock_owner's own CONNECT is not grantable: $(dbacl airlock_owner)"
srun KEYCLOAK_PASSWORD="$KC2" || { cat /tmp/run.$N >&2; fail "delegated-grant drift run"; }
expect $N "revoked unexpected membership pg_read_all_data from hatchet"
expect $N "revoked unexpected member app of airlock_owner"
for r in hatchet airlock_owner keycloak; do [ -z "$(member_of $r)" ] || fail "$r memberships after repair: $(member_of $r)"; done
[ "$(member_of workflow_owner)" = "workflow_admin:false:true:true" ] || fail "workflow_owner memberships after repair: $(member_of workflow_owner)"
for r in airlock_owner workflow_owner; do [ "$(members_in $r)" = 0 ] || fail "$r still has members"; done
for r in keycloak hatchet; do [ "$(members_of_role $r)" = "app:false:true:true" ] || fail "$r members after repair: $(members_of_role $r)"; done
[ "$(dbacl keycloak)" = "keycloak:CONNECT keycloak:CREATE keycloak:TEMPORARY" ] || fail "keycloak database privileges after repair: $(dbacl keycloak)"
[ "$(dbacl hatchet)" = "hatchet:CONNECT hatchet:CREATE hatchet:TEMPORARY" ] || fail "hatchet database privileges after repair: $(dbacl hatchet)"
[ "$(dbacl airlock_owner)" = "airlock:CONNECT" ] || fail "airlock_owner's own CONNECT kept its grant option: $(dbacl airlock_owner)"
# What the unexpected options delegated went with them.
[ -z "$(member_of delegate_target)" ] || fail "delegated memberships survived: $(member_of delegate_target)"
[ -z "$(dbacl delegate_target)" ] || fail "delegated database privileges survived: $(dbacl delegate_target)"
[ "$(slogin hatchet "$HT1" hatchet)" = hatchet ] || fail "hatchet cannot log in after the repair"
[ "$(slogin airlock_owner "$AO1" airlock)" = airlock_owner ] || fail "airlock_owner cannot log in after the repair"
q "DROP ROLE delegate_target"
echo "15: grants used to delegate onward -> revoked with what they delegated; own CONNECT without grant option"

# 16. one role's failure does not stop the others
q "ALTER ROLE keycloak CREATEDB"
q "ALTER ROLE workflow_owner CREATEDB"
q "ALTER DATABASE airlock ALLOW_CONNECTIONS false"
if srun KEYCLOAK_PASSWORD="$KC2"; then fail "a run with a failing role must exit non-zero"; fi
expect $N "role airlock_owner: reconciliation failed"
expect $N "done with 1 failure: airlock_owner"
[ "$(rattrs keycloak)" = "$LOGIN_NOBYPASS" ] || fail "keycloak (before the failing role) not reconciled: $(rattrs keycloak)"
[ "$(rattrs workflow_owner)" = "$LOGIN_BYPASS" ] || fail "workflow_owner (after the failing role) not reconciled: $(rattrs workflow_owner)"
q "ALTER DATABASE airlock ALLOW_CONNECTIONS true"
srun KEYCLOAK_PASSWORD="$KC2" || { cat /tmp/run.$N >&2; fail "the run after the failure cleared"; }
grep -q "failure" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "a clean run reported a failure"; }
echo "16: one role's failure -> the others reconciled, exit non-zero naming it"

# ---- decision B's transition (OWNERSHIP_PHASE=transition) ------------------------------------
# 17. the live shape: both databases and everything in them owned by app, the pods logged in as app.
# (ailab PR 7's state: the roles exist, app is not a member of either)
q "CREATE ROLE reader NOLOGIN"
for d in keycloak hatchet; do q "DROP DATABASE $d"; q "CREATE DATABASE $d OWNER app"; q "REVOKE $d FROM app"; done
app_q keycloak "CREATE TABLE realm (id text PRIMARY KEY, name text);
  CREATE TABLE client (id serial PRIMARY KEY, realm_id text REFERENCES realm (id), secret text);
  CREATE TABLE kc_busy (id int);
  CREATE VIEW realm_names AS SELECT name FROM realm;
  CREATE STATISTICS realm_stats ON id, name FROM realm;
  GRANT SELECT ON realm TO reader;
  INSERT INTO realm VALUES ('r1', 'one');"
app_q hatchet "CREATE EXTENSION btree_gist;
  CREATE TYPE v1_status AS ENUM ('QUEUED', 'RUNNING');
  CREATE TYPE uuidrange AS RANGE (subtype = uuid);
  CREATE SEQUENCE standalone_seq;
  CREATE TABLE v1_task (id bigserial, inserted_at timestamptz NOT NULL, status v1_status,
    PRIMARY KEY (id, inserted_at)) PARTITION BY RANGE (inserted_at);
  CREATE TABLE v1_task_20261210 PARTITION OF v1_task FOR VALUES FROM ('2026-12-10') TO ('2026-12-11');
  CREATE TABLE v1_task_20261211 PARTITION OF v1_task FOR VALUES FROM ('2026-12-11') TO ('2026-12-12');
  CREATE INDEX ON v1_task (status);
  CREATE TABLE worker (id uuid PRIMARY KEY, slots int, EXCLUDE USING gist (slots WITH =));
  CREATE FUNCTION create_partition(d date) RETURNS void LANGUAGE plpgsql AS \$f\$ BEGIN
    EXECUTE format('CREATE TABLE IF NOT EXISTS %I PARTITION OF v1_task FOR VALUES FROM (%L) TO (%L)',
      'v1_task_' || to_char(d, 'YYYYMMDD'), d, d + 1); END \$f\$;
  CREATE MATERIALIZED VIEW task_counts AS SELECT status, count(*) FROM v1_task GROUP BY status;
  GRANT SELECT ON v1_task TO reader;
  INSERT INTO v1_task (inserted_at, status) VALUES ('2026-12-10 10:00+00', 'QUEUED');"
app_q airlock "CREATE TABLE app_keeps (id int)"
[ "$(owned_by hatchet app)" -gt 20 ] || fail "test setup: hatchet's fixture is not app's ($(owned_by hatchet app))"
[ "$(kq hatchet "SELECT pg_get_userbyid(extowner) FROM pg_extension WHERE extname='btree_gist'")" = app ] || fail "test setup: btree_gist not created by app"
EXT_MEMBERS_NOT_SU="SELECT count(*) FROM pg_depend d JOIN pg_proc p ON d.classid='pg_proc'::regclass AND p.oid=d.objid WHERE d.deptype='e' AND p.proowner<>'postgres'::regrole"
# A session holding kc_busy (an open transaction) while the run tries to move it.
PGPASSWORD=app-pw "$BIN/psql" -h 127.0.0.1 -U app -d keycloak -qtAc "BEGIN; LOCK TABLE kc_busy IN ACCESS SHARE MODE; SELECT pg_sleep(60); COMMIT;" >/dev/null 2>&1 &
LOCKER=$!
kc_locks() { kq keycloak "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid=l.relation WHERE c.relname='kc_busy'"; }
for _ in $(seq 1 150); do [ "$(kc_locks)" -ge 1 ] && break; sleep 0.2; done
[ "$(kc_locks)" -ge 1 ] || fail "test setup: the locking session never took kc_busy"
srun || { cat /tmp/run.$N >&2; fail "transition: first run"; }
expect $N "transitional member app of keycloak granted (INHERIT TRUE, SET TRUE)"
expect $N "transitional member app of hatchet granted (INHERIT TRUE, SET TRUE)"
expect $N "database keycloak owner moved: app -> keycloak"
expect $N "database hatchet owner moved: app -> hatchet"
expect $N "keycloak: kc_busy busy (lock_timeout); left with app for the next run"
expect $N "keycloak: .* objects moved from app to keycloak, 1 busy"
expect $N "hatchet: .* objects moved from app to hatchet, 0 busy"
expect $N "keycloak: app's sessions keep their own role while 3 objects are still owned by app"
expect $N "hatchet: app's new sessions in hatchet start as role hatchet"
expect $N "hatchet: extension btree_gist stays owned by app"
# The membership came first: no ALTER ... OWNER ran before it.
first_grant=$(grep -n "transitional member app of hatchet granted" /tmp/run.$N | head -1 | cut -d: -f1)
first_move=$(grep -n "database hatchet owner moved" /tmp/run.$N | head -1 | cut -d: -f1)
[ "$first_grant" -lt "$first_move" ] || fail "hatchet's objects moved before app's membership was granted"
[ "$(dbowner keycloak)" = keycloak ] && [ "$(dbowner hatchet)" = hatchet ] || fail "database owners: $(dbowner keycloak) $(dbowner hatchet)"
[ "$(owned_by hatchet app)" = 0 ] || fail "hatchet: $(owned_by hatchet app) objects still app's"
for rel in v1_task v1_task_20261210 v1_task_20261211 worker task_counts standalone_seq v1_task_id_seq v1_task_status_idx; do
  [ "$(relowner hatchet $rel)" = hatchet ] || fail "hatchet.$rel owner: $(relowner hatchet $rel)"
done
[ "$(kq hatchet "SELECT pg_get_userbyid(typowner) FROM pg_type WHERE typname IN ('v1_status', 'uuidrange', 'uuidmultirange') GROUP BY 1")" = hatchet ] || fail "hatchet's types are not all hatchet's"
[ "$(kq hatchet "SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE proname='create_partition'")" = hatchet ] || fail "create_partition not moved"
[ "$(kq hatchet "SELECT pg_get_userbyid(extowner) FROM pg_extension WHERE extname='btree_gist'")" = app ] || fail "the extension moved"
[ "$(kq hatchet "$EXT_MEMBERS_NOT_SU")" = 0 ] || fail "an extension member changed owner"
[ "$(relowner keycloak kc_busy)" = app ] || fail "the busy table moved: $(relowner keycloak kc_busy)"
[ "$(relowner keycloak realm)" = keycloak ] && [ "$(relowner keycloak client)" = keycloak ] && [ "$(relowner keycloak realm_names)" = keycloak ] \
  || fail "keycloak's free objects did not move"
[ "$(kq keycloak "SELECT pg_get_userbyid(stxowner) FROM pg_statistic_ext WHERE stxname='realm_stats'")" = keycloak ] || fail "keycloak's extended statistics did not move"
[ "$(app_setting hatchet)" = "role=hatchet" ] || fail "app's setting in hatchet: '$(app_setting hatchet)'"
[ -z "$(app_setting keycloak)" ] || fail "app's setting in keycloak set while kc_busy is still app's: '$(app_setting keycloak)'"
[ "$(kq hatchet "SELECT has_table_privilege('reader', 'v1_task', 'SELECT')")" = t ] || fail "reader lost SELECT on v1_task"
[ "$(kq keycloak "SELECT has_table_privilege('reader', 'realm', 'SELECT')")" = t ] || fail "reader lost SELECT on realm"
[ "$(relowner airlock app_keeps)" = app ] || fail "airlock's objects moved"
[ "$(schacl keycloak keycloak)" = "CREATE,USAGE" ] || fail "keycloak on keycloak.public: $(schacl keycloak keycloak)"
# app keeps working through the membership: a new session in hatchet runs as hatchet, one in keycloak as app.
[ "$(app_q hatchet "SELECT current_user")" = hatchet ] || fail "a new app session in hatchet is not hatchet"
[ "$(app_q keycloak "SELECT current_user")" = app ] || fail "a new app session in keycloak is not app"
app_q hatchet "INSERT INTO v1_task (inserted_at, status) VALUES ('2026-12-11 10:00+00', 'RUNNING'); UPDATE v1_task SET status='RUNNING'; DELETE FROM v1_task WHERE inserted_at > '2026-12-11'; REFRESH MATERIALIZED VIEW task_counts; SELECT nextval('standalone_seq')" >/dev/null \
  || fail "app cannot use hatchet's tables"
app_q keycloak "INSERT INTO realm VALUES ('r2', 'two'); INSERT INTO client (realm_id) VALUES ('r2'); UPDATE realm SET name='zwei' WHERE id='r2'; ALTER TABLE client ADD COLUMN note text" \
  || fail "app cannot use or alter keycloak's tables through the membership"
kill "$LOCKER" 2>/dev/null || true
kq keycloak "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename='app' AND query LIKE '%pg_sleep%'" >/dev/null
wait "$LOCKER" 2>/dev/null || true
for _ in $(seq 1 150); do [ "$(kc_locks)" = 0 ] && break; sleep 0.2; done
[ "$(kc_locks)" = 0 ] || fail "test setup: kc_busy is still locked"
srun || { cat /tmp/run.$N >&2; fail "transition: run after the lock is gone"; }
expect $N "keycloak: 1 objects moved from app to keycloak, 0 busy"
expect $N "keycloak: app's new sessions in keycloak start as role keycloak"
[ "$(relowner keycloak kc_busy)" = keycloak ] || fail "kc_busy not moved on the retry"
[ "$(owned_by keycloak app)" = 0 ] || fail "keycloak: $(owned_by keycloak app) objects still app's"
[ "$(app_setting keycloak)" = "role=keycloak" ] || fail "app's setting in keycloak: '$(app_setting keycloak)'"
[ "$(app_q keycloak "SELECT current_user")" = keycloak ] || fail "a new app session in keycloak is not keycloak"
echo "17: transition -> membership first, databases and every non-extension object moved per object, a busy one retried, grants kept, app working throughout, SET role only once nothing is app's"

# 18. a re-run moves nothing and grants nothing
srun || { cat /tmp/run.$N >&2; fail "transition: re-run"; }
expect $N "keycloak: 0 objects moved from app to keycloak, 0 busy"
expect $N "hatchet: 0 objects moved from app to hatchet, 0 busy"
grep -qE "transitional member .* granted|owner moved|start as role" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "a re-run changed the transition state"; }
echo "18: re-run -> nothing moved or granted"

# 19. objects app creates during the transition
app_q hatchet "CREATE TABLE born_owned (id int); SELECT create_partition('2026-12-12')" >/dev/null || fail "app cannot create in hatchet"
[ "$(relowner hatchet born_owned)" = hatchet ] || fail "a table app created is not born hatchet's: $(relowner hatchet born_owned)"
[ "$(relowner hatchet v1_task_20261212)" = hatchet ] || fail "a partition app created is not born hatchet's"
# A pooled session from before the setting (it runs as app itself) adds a partition and alters the parent.
app_q hatchet "SET ROLE NONE; CREATE TABLE v1_task_20261213 PARTITION OF v1_task FOR VALUES FROM ('2026-12-13') TO ('2026-12-14'); ALTER TABLE v1_task ADD COLUMN note text; INSERT INTO v1_task (inserted_at, status, note) VALUES ('2026-12-13 01:00+00', 'QUEUED', 'x')" \
  || fail "a session running as app cannot extend hatchet's tables"
[ "$(relowner hatchet v1_task_20261213)" = app ] || fail "test setup: the old-style session did not create an app-owned partition"
srun || { cat /tmp/run.$N >&2; fail "transition: run after app created a partition"; }
expect $N "hatchet: 1 objects moved from app to hatchet, 0 busy"
[ "$(relowner hatchet v1_task_20261213)" = hatchet ] || fail "the app-made partition was not moved"
[ "$(owned_by hatchet app)" = 0 ] || fail "hatchet: $(owned_by hatchet app) objects still app's"
echo "19: during the transition -> new objects born the role's; an app-made one moved by the next run"

# 20. drift of the transition state
q "REVOKE keycloak FROM app"; q "GRANT keycloak TO app WITH INHERIT FALSE, SET FALSE"
q "GRANT hatchet TO airlock_owner"
q "ALTER DATABASE hatchet OWNER TO app"
q "ALTER ROLE app IN DATABASE keycloak RESET role"
srun || { cat /tmp/run.$N >&2; fail "transition: drift run"; }
expect $N "revoked unexpected member airlock_owner of hatchet"
expect $N "database hatchet owner moved: app -> hatchet"
for d in keycloak hatchet; do
  [ "$(members_of_role $d)" = "app:false:true:true" ] || fail "$d members after repair: $(members_of_role $d)"
  [ "$(dbowner $d)" = "$d" ] || fail "database $d owner after repair: $(dbowner $d)"
  [ "$(app_setting $d)" = "role=$d" ] || fail "app's setting in $d after repair: '$(app_setting $d)'"
done
echo "20: transition drift (membership options, extra member, database owner, setting) -> repaired"

# 21. OWNERSHIP_PHASE unset or unknown refuses the run before anything changes
q "ALTER ROLE hatchet CREATEDB"
for bad in "" later; do
  if srun OWNERSHIP_PHASE="$bad"; then fail "OWNERSHIP_PHASE='$bad' must refuse the run"; fi
  expect $N "OWNERSHIP_PHASE must be"
done
[ "$(rattrs hatchet)" = "true,false,false,true,false,false,true,infinity" ] || fail "a refused run changed hatchet: $(rattrs hatchet)"
srun || fail "transition: run after the refusals"
[ "$(rattrs hatchet)" = "$LOGIN_NOBYPASS" ] || fail "hatchet not repaired after the refusals"
echo "21: OWNERSHIP_PHASE unset or unknown -> refused, nothing changed"

# 22. a setting while app still owns something is RESET, never set to the role
kq keycloak "CREATE TABLE drift_left (id int); ALTER TABLE drift_left OWNER TO app"
q "ALTER ROLE app IN DATABASE keycloak SET role = 'hatchet'"
"$BIN/psql" -h /tmp -U postgres -d keycloak -qtAc "BEGIN; LOCK TABLE drift_left IN ACCESS SHARE MODE; SELECT pg_sleep(60); COMMIT;" >/dev/null 2>&1 &
HOLD=$!
drift_locks() { kq keycloak "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid=l.relation WHERE c.relname='drift_left'"; }
for _ in $(seq 1 150); do [ "$(drift_locks)" -ge 1 ] && break; sleep 0.2; done
[ "$(drift_locks)" -ge 1 ] || fail "test setup: the holder never took drift_left"
srun || { cat /tmp/run.$N >&2; fail "setting drift with a leftover: run"; }
expect $N "keycloak: drift_left busy"
expect $N "keycloak: app's setting in keycloak reset (it was role=hatchet) while 3 objects are still owned by app"
[ -z "$(app_setting keycloak)" ] || fail "a drifted setting survived, or was repaired to the role, while app still owns objects: '$(app_setting keycloak)'"
q "ALTER ROLE app IN DATABASE keycloak SET role = 'keycloak'"
srun || { cat /tmp/run.$N >&2; fail "the role's own setting with a leftover: run"; }
expect $N "keycloak: app's setting in keycloak reset (it was role=keycloak) while 3 objects are still owned by app"
[ -z "$(app_setting keycloak)" ] || fail "the role's setting was kept while app still owns objects: '$(app_setting keycloak)'"
kill "$HOLD" 2>/dev/null || true
q "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query LIKE '%pg_sleep(60)%' AND pid <> pg_backend_pid()" >/dev/null
wait "$HOLD" 2>/dev/null || true
for _ in $(seq 1 150); do [ "$(drift_locks)" = 0 ] && break; sleep 0.2; done
srun || { cat /tmp/run.$N >&2; fail "setting drift: run after the leftover is free"; }
[ "$(relowner keycloak drift_left)" = keycloak ] || fail "drift_left not moved"
[ "$(app_setting keycloak)" = "role=keycloak" ] || fail "the setting did not come back once nothing is app's: '$(app_setting keycloak)'"
echo "22: a setting while app still owns something -> RESET (drifted or the role's own); SET again once nothing is app's"

# 23. an unexpected error on one object: logged and left, the rest moves, later roles reconciled, exit non-zero
kq keycloak "CREATE TABLE poison (id int); ALTER TABLE poison OWNER TO app; CREATE TABLE fine_left (id int); ALTER TABLE fine_left OWNER TO app"
kq keycloak "CREATE FUNCTION poison_guard() RETURNS event_trigger LANGUAGE plpgsql AS \$f\$ DECLARE r record; BEGIN
  FOR r IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
    IF r.object_identity = 'public.poison' THEN RAISE EXCEPTION 'poisoned for the test'; END IF;
  END LOOP; END \$f\$; CREATE EVENT TRIGGER poison_guard ON ddl_command_end EXECUTE FUNCTION poison_guard()"
q "ALTER ROLE hatchet CREATEDB"
if srun; then fail "a run with an object it could not move must exit non-zero"; fi
expect $N "keycloak: TABLE poison could not be moved (SQLSTATE P0001: poisoned for the test); left with app for the next run"
expect $N "role keycloak: reconciliation failed (1 object in keycloak could not be moved: TABLE poison)"
expect $N "done with 1 failure: keycloak"
grep "could not be moved" /tmp/run.$N | grep -qiE "ALTER|OWNER TO" && { cat /tmp/run.$N >&2; fail "a failure line quotes the statement"; }
[ "$(relowner keycloak poison)" = app ] || fail "the poisoned table moved"
[ "$(relowner keycloak fine_left)" = keycloak ] || fail "the other objects did not move past the failing one"
[ -z "$(app_setting keycloak)" ] || fail "app's setting in keycloak with an object left: '$(app_setting keycloak)'"
[ "$(rattrs hatchet)" = "$LOGIN_NOBYPASS" ] || fail "hatchet (after the failing role) not reconciled: $(rattrs hatchet)"
kq keycloak "DROP EVENT TRIGGER poison_guard; DROP FUNCTION poison_guard()"
srun || { cat /tmp/run.$N >&2; fail "the run after the poison is gone"; }
[ "$(relowner keycloak poison)" = keycloak ] || fail "the poisoned table was not moved by the next run"
[ "$(app_setting keycloak)" = "role=keycloak" ] || fail "the setting did not come back after the failure cleared"
grep -q "failure" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "a clean run reported a failure"; }
echo "23: an unexpected per-object error -> logged without the statement, left for the next run, the rest moved, later roles reconciled, exit non-zero naming the role"

# ---- the end of the transition (OWNERSHIP_PHASE=final) --------------------------------------------
# Stand-ins for the CNPG metrics exporter and a dw read-only login: both reach databases through
# pg_monitor, as live (census: cnpg_metrics_exporter and dwN_platform_ro are members WITH INHERIT).
q "CREATE ROLE cnpg_metrics_exporter LOGIN PASSWORD 'exporter-pw'"; q "GRANT pg_monitor TO cnpg_metrics_exporter"
q "CREATE ROLE dw9_platform_ro LOGIN PASSWORD 'dw-pw'"; q "GRANT pg_monitor TO dw9_platform_ro"
plogin() { PGPASSWORD="$2" "$BIN/psql" -h 127.0.0.1 -U "$1" -d "$3" -qtAc "SELECT current_user" 2>/dev/null; }
app_login() { PGPASSWORD=app-pw "$BIN/psql" -h 127.0.0.1 -U app -d "$1" -qtAc "SELECT session_user" 2>/dev/null; }
fsrun() { srun OWNERSHIP_PHASE=final "$@"; }

# 24. the gate holds: a busy leftover in keycloak (held by a NON-app session) and a live app session in hatchet
app_q keycloak "SET ROLE NONE; CREATE TABLE late_app (id int)"
[ "$(relowner keycloak late_app)" = app ] || fail "test setup: late_app is not app's"
"$BIN/psql" -h /tmp -U postgres -d keycloak -qtAc "BEGIN; LOCK TABLE late_app IN ACCESS SHARE MODE; SELECT pg_sleep(60); COMMIT;" >/dev/null 2>&1 &
HOLDER=$!
PGPASSWORD=app-pw "$BIN/psql" -h 127.0.0.1 -U app -d hatchet -qtAc "SELECT pg_sleep(60)" >/dev/null 2>&1 &
APPSESS=$!
late_locks() { kq keycloak "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid=l.relation WHERE c.relname='late_app'"; }
app_in_hatchet() { q "SELECT count(*) FROM pg_stat_activity WHERE usename='app' AND datname='hatchet'"; }
for _ in $(seq 1 150); do [ "$(late_locks)" -ge 1 ] && [ "$(app_in_hatchet)" -ge 1 ] && break; sleep 0.2; done
[ "$(late_locks)" -ge 1 ] && [ "$(app_in_hatchet)" -ge 1 ] || fail "test setup: the holder or the app session did not start"
fsrun || { cat /tmp/run.$N >&2; fail "final: gated run"; }
expect $N "OWNERSHIP_PHASE=final"
expect $N "keycloak: the transition does not end yet (3 objects still owned by app, 0 app sessions connected)"
expect $N "hatchet: the transition does not end yet (0 objects still owned by app, 1 app sessions connected)"
expect $N "database harness: PUBLIC CONNECT revoked; CONNECT for harness and pg_monitor"
for d in keycloak hatchet; do
  [ "$(members_of_role $d)" = "app:false:true:true" ] || fail "$d lost app's membership while the gate is closed: $(members_of_role $d)"
  [ "$(public_connect $d)" = t ] || fail "PUBLIC CONNECT on $d revoked while the gate is closed"
done
# The setting keeps the transition's rule: none while app still owns something there (keycloak's
# leftover), the role's otherwise (hatchet, held open only by app's session).
expect $N "keycloak: app's setting in keycloak reset (it was role=keycloak) while 3 objects are still owned by app"
[ -z "$(app_setting keycloak)" ] || fail "app's setting in keycloak kept while app still owns something: '$(app_setting keycloak)'"
[ "$(app_setting hatchet)" = "role=hatchet" ] || fail "app's setting in hatchet changed while the gate is closed: '$(app_setting hatchet)'"
[ "$(public_connect harness)" = f ] || fail "PUBLIC still holds CONNECT on harness"
[ "$(plogin harness "$PW1" harness)" = harness ] || fail "harness cannot reach its database"
[ "$(plogin cnpg_metrics_exporter exporter-pw harness)" = cnpg_metrics_exporter ] || fail "the metrics exporter cannot reach harness"
[ -z "$(app_login harness)" ] || fail "app reaches harness without PUBLIC CONNECT"
[ "$(app_q hatchet "SELECT current_user")" = hatchet ] || fail "a new app session in hatchet broke while the gate is closed"
echo "24: final, gate closed (a leftover, a live app session) -> the transition state kept, the reason logged; harness restricted at once"

# 25. the gate opens
kill "$HOLDER" "$APPSESS" 2>/dev/null || true
q "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query LIKE '%pg_sleep(60)%' AND pid <> pg_backend_pid()" >/dev/null
wait "$HOLDER" "$APPSESS" 2>/dev/null || true
for _ in $(seq 1 150); do [ "$(late_locks)" = 0 ] && [ "$(app_in_hatchet)" = 0 ] && break; sleep 0.2; done
fsrun || { cat /tmp/run.$N >&2; fail "final: open run"; }
expect $N "keycloak: 1 objects moved from app to keycloak, 0 busy"
for d in keycloak hatchet; do
  expect $N "$d: the transition ended: app's setting reset, its membership revoked"
  expect $N "database $d: PUBLIC CONNECT revoked; CONNECT for $d and pg_monitor"
  [ -z "$(members_of_role $d)" ] || fail "$d still has members: $(members_of_role $d)"
  [ -z "$(app_setting $d)" ] || fail "app's setting in $d survived: '$(app_setting $d)'"
  [ "$(owned_by $d app)" = 0 ] || fail "$d: $(owned_by $d app) objects still app's"
  [ "$(dbowner $d)" = "$d" ] || fail "database $d owner: $(dbowner $d)"
done
for d in harness keycloak hatchet; do
  [ "$(public_connect $d)" = f ] || fail "PUBLIC still holds CONNECT on $d"
  [ "$(connect_acl $d)" = "$d pg_monitor" ] || fail "CONNECT on $d is held by '$(connect_acl $d)', expected '$d pg_monitor'"
  [ "$(plogin cnpg_metrics_exporter exporter-pw $d)" = cnpg_metrics_exporter ] || fail "the metrics exporter cannot reach $d"
  [ "$(plogin dw9_platform_ro dw-pw $d)" = dw9_platform_ro ] || fail "a dw read-only login cannot reach $d"
  [ -z "$(app_login $d)" ] || fail "app reaches $d"
done
# Each service role reaches its own database and none of the other two (fresh connections).
for pair in keycloak:$KC1:keycloak hatchet:$HT1:hatchet harness:$PW1:harness; do
  r="${pair%%:*}"; rest="${pair#*:}"; pw="${rest%%:*}"; own="${rest#*:}"
  [ "$(plogin "$r" "$pw" "$own")" = "$r" ] || fail "$r cannot reach its own database after the transition"
  for d in harness keycloak hatchet; do
    [ "$d" = "$own" ] && continue
    [ -z "$(plogin "$r" "$pw" "$d")" ] || fail "$r reaches database $d"
  done
done
# keycloak's and hatchet's own work goes on as themselves.
PGPASSWORD="$HT1" "$BIN/psql" -h 127.0.0.1 -U hatchet -d hatchet -v ON_ERROR_STOP=1 -qtAc "INSERT INTO v1_task (inserted_at, status) VALUES ('2026-12-12 01:00+00', 'QUEUED'); SELECT create_partition('2026-12-14')" >/dev/null \
  || fail "hatchet cannot work in its database after the transition"
echo "25: final, gate open -> setting reset, membership revoked, PUBLIC CONNECT revoked on harness/keycloak/hatchet with the owner and pg_monitor granted; isolation holds"

# 26. a re-run changes nothing; an object handed back to app is moved without re-granting anything
fsrun || { cat /tmp/run.$N >&2; fail "final: re-run"; }
grep -qE "granted|revoked|restored|ended|owner moved|start as role" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "a final re-run changed something"; }
kq keycloak "ALTER TABLE realm OWNER TO app"
fsrun || { cat /tmp/run.$N >&2; fail "final: run after an object went back to app"; }
expect $N "keycloak: 1 objects moved from app to keycloak, 0 busy"
grep -qE "transitional member .* granted|restored" /tmp/run.$N && { cat /tmp/run.$N >&2; fail "moving a leftover re-opened the transition"; }
[ "$(relowner keycloak realm)" = keycloak ] && [ -z "$(members_of_role keycloak)" ] && [ "$(public_connect keycloak)" = f ] \
  || fail "the leftover was not moved cleanly"
echo "26: final re-run -> no change; a leftover moved without re-opening the transition"

# 27. harness's login probe runs in its own database
q "REVOKE CONNECT ON DATABASE postgres FROM PUBLIC"
fsrun || { cat /tmp/run.$N >&2; fail "final: run with PUBLIC CONNECT revoked on postgres"; }
expect $N "role harness present; attributes re-asserted, password kept"
[ "$(q "SELECT has_database_privilege('harness', 'postgres', 'CONNECT')")" = f ] || fail "harness got CONNECT on postgres"
fsrun HARNESS_PASSWORD="$PW2" || { cat /tmp/run.$N >&2; fail "final: harness rotation with PUBLIC CONNECT revoked on postgres"; }
expect $N "role harness present; attributes re-asserted, password set from the Secret"
[ "$(plogin harness "$PW2" harness)" = harness ] || fail "the rotated harness password does not log in"
fsrun || fail "final: harness back to its first password"
q "GRANT CONNECT ON DATABASE postgres TO PUBLIC"
echo "27: harness's probe -> its own database; no CONNECT on postgres needed"

# 28. the rollback: back to the transition, then final again
srun || { cat /tmp/run.$N >&2; fail "rollback: transition after final"; }
for d in keycloak hatchet; do
  expect $N "transitional member app of $d granted (INHERIT TRUE, SET TRUE)"
  expect $N "database $d: PUBLIC CONNECT restored (phase transition)"
  [ "$(members_of_role $d)" = "app:false:true:true" ] || fail "rollback: $d members: $(members_of_role $d)"
  [ "$(app_setting $d)" = "role=$d" ] || fail "rollback: app's setting in $d: '$(app_setting $d)'"
done
expect $N "database harness: PUBLIC CONNECT restored (phase transition)"
for d in harness keycloak hatchet; do [ "$(public_connect $d)" = t ] || fail "rollback: PUBLIC CONNECT on $d not restored"; done
[ "$(app_q keycloak "SELECT current_user")" = keycloak ] || fail "rollback: app cannot work in keycloak again"
fsrun || { cat /tmp/run.$N >&2; fail "final again after the rollback"; }
for d in keycloak hatchet; do expect $N "$d: the transition ended"; [ -z "$(members_of_role $d)" ] || fail "final again: $d members"; done
for d in harness keycloak hatchet; do [ "$(public_connect $d)" = f ] || fail "final again: PUBLIC CONNECT on $d"; done
echo "28: rollback -> OWNERSHIP_PHASE=transition restores membership, setting and PUBLIC CONNECT; final ends it again"

# 8. no password anywhere it can be read
for pw in "$PW1" "$PW2" "$KC1" "$KC2" "$HT1" "$AO1" "$WO1"; do
  if grep -l -F -- "$pw" /tmp/run.* /tmp/pg.log >/dev/null 2>&1; then
    fail "a password appeared in: $(grep -l -F -- "$pw" /tmp/run.* /tmp/pg.log | tr '\n' ' ')"
  fi
done
# Statically too: the only values bound to a PASSWORD clause are client-computed verifiers. A
# cleartext bind would be invisible above (the server hashes it, and the session log is off), but it
# would sit in pg_stat_activity for every pg_monitor member to read.
[ "$(grep -c 'PASSWORD %s' /w/bootstrap.py)" = 2 ] || fail "expected exactly two PASSWORD binds in bootstrap.py"
[ "$(grep -c 'PASSWORD %s").format(role), (verifier,))' /w/bootstrap.py)" = 2 ] || fail "a PASSWORD bind is not the SCRAM verifier"
grep -q "CREATE ROLE app" /tmp/pg.log || fail "the server log is not recording statements; check 8 proves nothing"
echo "8: no password in any script output or the statement log"

"$BIN/pg_ctl" -w stop >/dev/null 2>&1 || true
echo "driver: all scenarios passed"
DRIVER

HOSTWORK="$WORK"
if command -v cygpath >/dev/null 2>&1; then HOSTWORK="$(cygpath -m "$WORK")"; export MSYS_NO_PATHCONV=1; fi
chmod 755 "$WORK"; chmod 644 "$WORK/bootstrap.py" "$WORK/driver.sh"

# The image's own user (uid 26, postgres): initdb refuses root. /w is read-only.
docker run --rm -u 26:999 -v "$HOSTWORK:/w:ro" --entrypoint bash "$IMAGE" /w/driver.sh
echo "test-strive-pg-harness-bootstrap: OK (absent/short Secret, create, VALID UNTIL renewal, no-op re-run, drift repair, rotation, adopt, no password in logs; service roles: groups first, own-database CONNECT only, schema grants, drift, delegated grants, rotation, per-role skip, per-role failure; keycloak/hatchet transition: membership first, per-object move with retry, SET role gated, drift, phase refused, setting RESET while app owns something, per-object failure isolated; final: gated on leftovers and app sessions, membership and setting removed, PUBLIC CONNECT revoked with owner and pg_monitor grants, harness probe on its own database, rollback)"
