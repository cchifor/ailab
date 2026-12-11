#!/usr/bin/env python3
"""Ensure the harness service's login role and database, and the platform's service login roles, exist
on the platform's strive-pg cluster.

Owner runbook step 12 (cchifor/platform plans/2026-10-05-platform-modularization-owner-runbook.md):
role `harness` LOGIN NOSUPERUSER NOBYPASSRLS, database `harness` OWNED by it. The chart's own
migration init container then applies services/harness/migrations as `harness`.

Program-cutover D4 decisions A and B (platform #3563, spec row `w8-d4-live-blockers`) add four login
roles, created and kept in shape by this SAME Job (a new Job would be a seventh object to suspend in
the cutover window):

  * `keycloak`, `hatchet`: LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE, no memberships,
    CONNECT on their own database only. They own nothing yet; moving their databases to them is a
    later change.
  * `airlock_owner`, `workflow_owner`: the same but BYPASSRLS. Each will own every non-extension
    object of its database (the platform's strive-pg-init-databases Job moves them from `postgres`);
    the databases stay owned by `app`. CONNECT on their own database only, plus USAGE, CREATE on its
    `public` schema (migrations create tables). `workflow_owner` is a member of `workflow_admin` WITH
    INHERIT TRUE, SET TRUE: workflow migration 0036 hands a function to that group and 0045 replaces
    it. In `workflow`, `workflow_admin` holds USAGE, CREATE on `public` too: 0036's ALTER FUNCTION ...
    OWNER TO workflow_admin needs it, and 0001's own GRANT is a no-op when a non-owner runs it.
  * Before either owner exists, the NOLOGIN groups the migrations expect are created with the
    attributes the migrations give them (airlock 0002: airlock_admin NOLOGIN BYPASSRLS; workflow 0001:
    workflow_app NOLOGIN NOBYPASSRLS, workflow_admin NOLOGIN BYPASSRLS): only a superuser can create
    a BYPASSRLS role, so on a fresh cluster an owner could not migrate from base otherwise. An existing
    group is left alone; its attributes belong to its migration and to the init Job's checks.
    Airlock 0002 and workflow 0001 tolerate these pre-created groups with pg_roles IF NOT EXISTS
    guards; both chains were run from base as their owner against roles this bootstrap created.
    Migrations must keep group creation guarded and avoid ALTER ROLE when the attributes match.

Runs in the CNPG operand image (python 3.9 + psycopg2 2.9) as the CNPG superuser, against the
PRIMARY (it refuses a replica). Every step is idempotent, so a re-run is a no-op and the
reap-and-re-apply loop in bootstrap-job.yaml is safe:

  * a role is created if absent and its attributes are re-asserted every run; any role membership it
    holds beyond its allowed ones is revoked, whoever granted it (a membership in `app` or
    pg_write_all_data would widen it while every attribute still looked right);
  * the password is set only when the one in the ESO-rendered Secret does NOT already log in, and
    then as a client-computed SCRAM verifier (libpq's PQencryptPasswordConn), never cleartext:
    every dev-worker's platform login holds pg_monitor, which shows other sessions' query text in
    pg_stat_activity. Statement logging is also off for the session, including the statement text
    a FAILED statement would log (log_min_error_statement);
  * the harness role's VALID UNTIL is set to now + HARNESS_VALID_DAYS (default 14 days) on EVERY run,
    right after the attributes and BEFORE the login probe: the program-cutover D4 login deadline
    requires an explicit expiry on `harness`, and renewing it first means an expired role logs in again
    with its password kept. While the cutover suspends this Job, the last expiry set must outlast the
    window and its rollback margin; days, not hours, are the unit for that reason. The service roles
    get VALID UNTIL 'infinity' (no expiry, as the init Job gives `app`), so a hand-set expiry cannot
    lock a service out;
  * the harness database is created OWNER harness if absent, and its owner is repaired if it is not;
  * a service role's explicit database privileges are exactly CONNECT on its own database, set BEFORE
    its login probe (which logs in to that database), and nobody is a member of a service role;
  * nothing is ever dropped;
  * each role is reconciled on its own: a failure is logged with the role's name and SQLSTATE (never
    the statement), the other roles are still reconciled, and the run then exits non-zero naming
    every failed role.

THE SECRETS MAY NOT EXIST YET. Each password comes from its own Secret through an `optional: true`
secretKeyRef (strive-pg-harness, strive-pg-keycloak, strive-pg-hatchet, strive-pg-airlock-owner,
strive-pg-workflow-owner; OpenBao af/strive/pg-*, seeded by
security/openbao/strive-pg-harness-provision-job.yaml). Until External Secrets has rendered one, its
variable is unset and that role is skipped (nothing about it changes); the others are reconciled. The
Job is re-applied after its TTL and converges once the Secrets exist. A Secret that IS present but
short is a misconfiguration and refuses the whole run before anything changes. A service role's
database that does not exist yet (the platform's init Job creates it) defers that role's database
grants to a later run.

NEVER PRINTS A PASSWORD. Role, database and step names only.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import encrypt_password

ROLE = os.environ.get("HARNESS_ROLE", "harness")
DATABASE = os.environ.get("HARNESS_DATABASE", "harness")
MIN_PASSWORD_LENGTH = 16
#: How long each run extends the role's validity (program-cutover D4: `harness` needs a VALID UNTIL).
VALID_DAYS_ENV = "HARNESS_VALID_DAYS"
ATTRIBUTES = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT"

#: The NOLOGIN groups the airlock and workflow migrations create, with the attributes they give them.
GROUP_ROLES = {
    "airlock_admin": "NOLOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
    "workflow_app": "NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
    "workflow_admin": "NOLOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
}

_SERVICE = "LOGIN NOSUPERUSER {} NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT VALID UNTIL 'infinity'"
#: The platform's service login roles (program-cutover D4 decisions A and B). `memberships` maps a
#: group to its (INHERIT, SET) options, never ADMIN; `schema_grantees` get USAGE, CREATE on the
#: database's public schema; `groups` are created first, when absent.
SERVICE_ROLES = (
    {"name": "keycloak", "env": "KEYCLOAK_PASSWORD", "secret": "strive-pg-keycloak",
     "database": "keycloak", "attributes": _SERVICE.format("NOBYPASSRLS"),
     "groups": (), "memberships": {}, "schema_grantees": ()},
    {"name": "hatchet", "env": "HATCHET_PASSWORD", "secret": "strive-pg-hatchet",
     "database": "hatchet", "attributes": _SERVICE.format("NOBYPASSRLS"),
     "groups": (), "memberships": {}, "schema_grantees": ()},
    {"name": "airlock_owner", "env": "AIRLOCK_OWNER_PASSWORD", "secret": "strive-pg-airlock-owner",
     "database": "airlock", "attributes": _SERVICE.format("BYPASSRLS"),
     "groups": ("airlock_admin",), "memberships": {}, "schema_grantees": ("airlock_owner",)},
    {"name": "workflow_owner", "env": "WORKFLOW_OWNER_PASSWORD", "secret": "strive-pg-workflow-owner",
     "database": "workflow", "attributes": _SERVICE.format("BYPASSRLS"),
     "groups": ("workflow_app", "workflow_admin"), "memberships": {"workflow_admin": (True, True)},
     "schema_grantees": ("workflow_owner", "workflow_admin")},
)


def log(msg):
    print("[strive-pg-harness] " + msg, flush=True)


def password_logs_in(name, password, dbname):
    """True when `password` already authenticates as role `name`. Only an authentication refusal
    (SQLSTATE class 28) counts as "no": any other failure is re-raised, so a transport or capacity
    error cannot turn into a password write."""
    try:
        probe = psycopg2.connect(dbname=dbname, user=name, password=password, connect_timeout=10)
    except psycopg2.OperationalError as exc:
        code = getattr(exc, "pgcode", None) or ""
        text = str(exc)
        if code.startswith("28") or "password authentication failed" in text or "is not permitted to log in" in text:
            return False
        raise
    probe.close()
    return True


def ensure_login_role(conn, cur, name, attributes, password, probe_db, before_probe):
    """Create the role, or re-assert its attributes; then `before_probe()`; then set the password only
    when the Secret's no longer logs in. The server only ever receives a SCRAM verifier."""
    role = sql.Identifier(name)
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
    if cur.fetchone() is None:
        verifier = encrypt_password(password, name, conn, "scram-sha-256")
        cur.execute(sql.SQL("CREATE ROLE {} WITH " + attributes + " PASSWORD %s").format(role), (verifier,))
        log("role %s created" % name)
        before_probe()
        return
    cur.execute(sql.SQL("ALTER ROLE {} WITH " + attributes).format(role))
    before_probe()
    if password_logs_in(name, password, probe_db()):
        log("role %s present; attributes re-asserted, password kept" % name)
    else:
        verifier = encrypt_password(password, name, conn, "scram-sha-256")
        cur.execute(sql.SQL("ALTER ROLE {} WITH PASSWORD %s").format(role), (verifier,))
        log("role %s present; attributes re-asserted, password set from the Secret" % name)


def repair_memberships(cur, name, allowed):
    """Keep exactly the memberships in `allowed` ({group: (inherit, set)}, never ADMIN). Any other
    grant is revoked by its own grantor (PG16 records a grant per grantor; a plain superuser REVOKE
    removes only the bootstrap superuser's), with CASCADE: an unexpected ADMIN option may already have
    been used to pass the membership on, and those dependent grants go with it."""
    cur.execute(
        "SELECT r.rolname, m.admin_option, m.inherit_option, m.set_option, g.rolname "
        "FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles g ON g.oid = m.grantor "
        "WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = %s) ORDER BY 1, 5",
        (name,),
    )
    good = set()
    for granted, admin, inherit, set_, grantor in cur.fetchall():
        want = allowed.get(granted)
        if want is not None and (admin, inherit, set_) == (False,) + tuple(want):
            good.add(granted)
            continue
        cur.execute(sql.SQL("REVOKE {} FROM {} GRANTED BY {} CASCADE").format(
            sql.Identifier(granted), sql.Identifier(name), sql.Identifier(grantor)))
        log("revoked unexpected membership %s from %s" % (granted, name))
    for granted, (inherit, set_) in sorted(allowed.items()):
        if granted in good:
            continue
        cur.execute(sql.SQL("GRANT {} TO {} WITH ADMIN FALSE, INHERIT {}, SET {}").format(
            sql.Identifier(granted), sql.Identifier(name),
            sql.SQL("TRUE" if inherit else "FALSE"), sql.SQL("TRUE" if set_ else "FALSE")))
        log("granted %s to %s (INHERIT %s, SET %s)" % (granted, name, inherit, set_))


def repair_members(cur, name):
    """Nobody is a member of a service role: membership in an owner role carries its ownership.
    CASCADE, for the same reason as in repair_memberships."""
    cur.execute(
        "SELECT r.rolname, g.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "JOIN pg_roles g ON g.oid = m.grantor WHERE m.roleid = (SELECT oid FROM pg_roles WHERE rolname = %s) "
        "ORDER BY 1, 2",
        (name,),
    )
    for member, grantor in cur.fetchall():
        cur.execute(sql.SQL("REVOKE {} FROM {} GRANTED BY {} CASCADE").format(
            sql.Identifier(name), sql.Identifier(member), sql.Identifier(grantor)))
        log("revoked unexpected member %s of %s" % (member, name))


def database_exists(cur, database):
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,))
    return cur.fetchone() is not None


def repair_database_privileges(cur, name, database):
    """Exactly CONNECT on its own database, without grant option, and no explicit privilege on any
    other (PUBLIC's is a separate, platform-side change). Each entry is revoked AS its own grantor: an
    object privilege's REVOKE ... GRANTED BY may only name the current user, and a superuser's plain
    REVOKE acts as the database owner, which leaves a grant by anyone else in place. CASCADE: a grant
    option may already have been used to pass the privilege on. An own-database CONNECT held with
    grant option loses only the option, so the role never lacks CONNECT in between."""
    cur.execute(
        "SELECT d.datname, a.privilege_type, a.is_grantable, pg_get_userbyid(a.grantor) "
        "FROM pg_database d, aclexplode(d.datacl) a "
        "WHERE a.grantee = (SELECT oid FROM pg_roles WHERE rolname = %s) ORDER BY 1, 2",
        (name,),
    )
    for datname, privilege, grantable, grantor in cur.fetchall():
        own_connect = datname == database and privilege == "CONNECT"
        if own_connect and not grantable:
            continue
        cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(grantor)))
        try:
            cur.execute(sql.SQL("REVOKE {}{} ON DATABASE {} FROM {} CASCADE").format(
                sql.SQL("GRANT OPTION FOR " if own_connect else ""), sql.SQL(privilege),
                sql.Identifier(datname), sql.Identifier(name)))
        finally:
            cur.execute("RESET ROLE")
        if own_connect:
            log("revoked the grant option on CONNECT on database %s from %s" % (datname, name))
        else:
            log("revoked unexpected %s on database %s from %s" % (privilege, datname, name))
    if database_exists(cur, database):
        cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(database), sql.Identifier(name)))
        log("role %s: CONNECT on database %s" % (name, database))
    else:
        log("database %s absent (the platform's strive-pg-init-databases Job creates it); grants for %s "
            "deferred to a later run" % (database, name))


def grant_schema(database, grantees):
    """USAGE, CREATE on the database's public schema, in that database."""
    db = psycopg2.connect(dbname=database)
    try:
        db.autocommit = True
        with db.cursor() as cur:
            for grantee in grantees:
                cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(grantee)))
                log("%s: USAGE, CREATE on schema public to %s" % (database, grantee))
    finally:
        db.close()


def ensure_group(cur, name):
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
    if cur.fetchone() is None:
        cur.execute(sql.SQL("CREATE ROLE {} WITH " + GROUP_ROLES[name]).format(sql.Identifier(name)))
        log("group role %s created (%s)" % (name, GROUP_ROLES[name]))
    else:
        log("group role %s present (its attributes belong to its migration)" % name)


def reconcile_harness(conn, cur, password, valid_days):
    valid_until = (datetime.now(timezone.utc) + timedelta(days=valid_days)).isoformat()
    role = sql.Identifier(ROLE)

    def renew():
        # Before the login probe: an expired role must log in again with its own password.
        cur.execute(sql.SQL("ALTER ROLE {} VALID UNTIL %s").format(role), (valid_until,))
        log("role %s valid until %s (%d days)" % (ROLE, valid_until, valid_days))

    ensure_login_role(conn, cur, ROLE, ATTRIBUTES, password, lambda: "postgres", renew)
    repair_memberships(cur, ROLE, {})

    cur.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (DATABASE,))
    row = cur.fetchone()
    if row is None:
        cur.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DATABASE), role))
        log("database %s created, owner %s" % (DATABASE, ROLE))
    elif row[0] != ROLE:
        cur.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(DATABASE), role))
        log("database %s owner repaired: %s -> %s" % (DATABASE, row[0], ROLE))
    else:
        log("database %s present, owner %s" % (DATABASE, ROLE))


def reconcile_service(conn, cur, spec, password):
    name, database = spec["name"], spec["database"]
    # The groups first: an owner may migrate from base the moment it exists.
    for group in spec["groups"]:
        ensure_group(cur, group)
    ensure_login_role(
        conn, cur, name, spec["attributes"], password,
        # Its own database once it exists: the role holds CONNECT there whether or not PUBLIC does.
        lambda: database if database_exists(cur, database) else "postgres",
        lambda: repair_database_privileges(cur, name, database),
    )
    repair_memberships(cur, name, spec["memberships"])
    repair_members(cur, name)
    if spec["schema_grantees"] and database_exists(cur, database):
        grant_schema(database, spec["schema_grantees"])


def failure_text(exc):
    """A failure, named without the statement: a server error's primary message and SQLSTATE only
    (psycopg2's full text can quote the failing statement, a PASSWORD clause included)."""
    code = getattr(exc, "pgcode", None)
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if code:
        return "SQLSTATE %s: %s" % (code, primary or type(exc).__name__)
    if isinstance(exc, psycopg2.OperationalError):  # a connection refused before any statement
        lines = str(exc).strip().splitlines()
        return lines[0] if lines else type(exc).__name__
    return type(exc).__name__


def main():
    passwords = {}
    for spec in ({"name": ROLE, "env": "HARNESS_PASSWORD", "secret": "strive-pg-harness"},) + SERVICE_ROLES:
        value = os.environ.get(spec["env"], "")
        if value and len(value) < MIN_PASSWORD_LENGTH:
            log("the password in Secret %s is shorter than %d characters; refusing"
                % (spec["secret"], MIN_PASSWORD_LENGTH))
            return 1
        passwords[spec["name"]] = value
    harness_password = passwords[ROLE]
    valid_days = None
    if harness_password:
        raw_days = os.environ.get(VALID_DAYS_ENV, "14")
        try:
            valid_days = int(raw_days)
        except ValueError:
            valid_days = 0
        if valid_days < 1:
            log("%s must be a whole number of days, at least 1 (got %r); refusing" % (VALID_DAYS_ENV, raw_days))
            return 1
    else:
        log("Secret strive-pg-harness is not rendered yet (OpenBao af/strive/pg-harness absent, or ESO "
            "has not synced); the harness role is left as it is. The Job is re-applied after its TTL.")
    for spec in SERVICE_ROLES:
        if not passwords[spec["name"]]:
            log("Secret %s is not rendered yet (OpenBao af/strive/pg-%s absent, or ESO has not synced); "
                "%s skipped this run" % (spec["secret"], spec["secret"][len("strive-pg-"):], spec["name"]))
    if not any(passwords.values()):
        log("no Secret rendered yet; nothing changed")
        return 0

    conn = psycopg2.connect("")  # PG* environment: the CNPG superuser on the -rw Service
    conn.autocommit = True  # CREATE DATABASE cannot run inside a transaction block
    cur = conn.cursor()
    cur.execute("SELECT pg_is_in_recovery()")
    if cur.fetchone()[0]:
        log("connected to a replica; refusing (PGHOST must be the -rw Service)")
        return 1
    cur.execute("SET log_statement = 'none'")
    cur.execute("SET log_min_duration_statement = -1")
    # A FAILING statement is logged with its text at log_min_error_statement (default ERROR): a
    # CREATE/ALTER ROLE that errors would put the verifier in the server log. Only PANIC is above it.
    cur.execute("SET log_min_error_statement = 'panic'")

    # Each role on its own: one role's failure is logged and named, and the others are still
    # reconciled. The session is autocommit, so a failed statement leaves no transaction behind.
    failures = []
    work = []
    if harness_password:
        work.append((ROLE, lambda: reconcile_harness(conn, cur, harness_password, valid_days)))
    for spec in SERVICE_ROLES:
        if passwords[spec["name"]]:
            work.append((spec["name"],
                         lambda spec=spec: reconcile_service(conn, cur, spec, passwords[spec["name"]])))
    for name, reconcile in work:
        try:
            reconcile()
        except Exception as exc:  # noqa: BLE001 -- named below, the run exits non-zero
            failures.append(name)
            log("role %s: reconciliation failed (%s); the other roles are still reconciled"
                % (name, failure_text(exc)))
            try:
                cur.execute("RESET ROLE")
            except psycopg2.Error:
                pass

    cur.close()
    conn.close()
    if failures:
        log("done with %d failure%s: %s" % (len(failures), "" if len(failures) == 1 else "s",
                                            ", ".join(failures)))
        return 1
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
