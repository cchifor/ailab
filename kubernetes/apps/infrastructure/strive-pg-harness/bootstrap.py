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

DECISION B'S TRANSITION (OWNERSHIP_PHASE=transition; the Job sets it, and any other value refuses the
run before anything changes). keycloak and hatchet take their databases over from `app` while their
pods still log in as `app` (they switch to their own roles in a later platform change):

  * `app` becomes a member of keycloak and of hatchet WITH ADMIN FALSE, INHERIT TRUE, SET TRUE, and is
    their only member. This is granted BEFORE anything moves, so `app` keeps every privilege of the new
    owner: its sessions go on reading, writing, altering and creating partitions throughout;
  * the database moves to the role (ALTER DATABASE ... OWNER; the platform's init Job no longer resets
    it), and so does every object in it that `app` owns, except the extensions and their members:
    catalog-driven, one ALTER ... OWNER per object in its own transaction under lock_timeout, within a
    time budget, never REASSIGN OWNED (that would also move every other database `app` owns). What
    follows another object is skipped and follows it (indexes, serial and identity sequences, row and
    array types, TOAST); partitions and a range's multirange move one by one. An object another
    session holds is counted busy, left with `app` and moved by the next run; so is one `app` creates
    meanwhile. An object that fails for any other reason is logged (role, object, SQLSTATE and message,
    never the statement) and left for the next run too; the other objects still move, the other roles
    are still reconciled, and the run exits non-zero naming the role;
  * once nothing in the database is `app`'s any more, ALTER ROLE app IN DATABASE <db> SET role = <role>:
    a new `app` session there then starts as the role, so what it creates is born the role's (the
    platform-side switch's race). Never while something there is still `app`'s: a session started as
    the role could not read it, so any setting found then (drifted, or the role's own) is RESET, and
    set again by the first run that finds nothing left. Existing sessions keep their role; what they
    create is moved by the next run;
  * the role holds USAGE, CREATE on its database's public schema explicitly, and the owner's privileges
    (CONNECT, CREATE, TEMPORARY) on its own database, so neither depends on who owns the database;
  * PUBLIC keeps CONNECT on the harness, keycloak and hatchet databases, and gets it back if it lacks
    it: setting OWNERSHIP_PHASE back to `transition` is the rollback of `final` below (an explicit
    compensating grant, not a code revert).

THE END OF THE TRANSITION (OWNERSHIP_PHASE=final), once keycloak's and hatchet's pods log in as
themselves. Decision B: each connects only to its own database. Per database, GATED: only when
nothing in it is `app`'s any more (leftovers are moved first, as above, with the membership granted
first while `app` has a session there) AND `app` has no session in it; otherwise the run logs why,
changes nothing else and waits for a later run:

  * `ALTER ROLE app IN DATABASE <db> RESET role`, then `app`'s membership in the role is revoked
    (every grantor's), so nobody is a member of any service role again;
  * PUBLIC CONNECT is revoked on the database (every grantor's), after explicit replacement grants:
    CONNECT for the owner and for pg_monitor. The CNPG metrics exporter (cnpg_metrics_exporter) and the
    dw read-only logins are pg_monitor members WITH INHERIT; a grant to the group survives pg-sync's
    DROP OWNED BY of a dw login, a grant to the login would not. Revoking does not end an existing
    session: what this protects is every NEW connection;
  * the harness database has no gate (nothing in it was ever `app`'s): PUBLIC CONNECT is revoked there
    the same way, with CONNECT for harness and pg_monitor;
  * a leftover that reappears later (an object handed back to `app`) is moved without granting
    anything: `app` has no session there to protect.
The harness's login probe runs in its own database in both phases (it never needs CONNECT on
`postgres`, whose PUBLIC CONNECT is a platform-side change).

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
import time
from datetime import datetime, timedelta, timezone

import psycopg2
import psycopg2.errors
from psycopg2 import sql
from psycopg2.extensions import encrypt_password

ROLE = os.environ.get("HARNESS_ROLE", "harness")
DATABASE = os.environ.get("HARNESS_DATABASE", "harness")
MIN_PASSWORD_LENGTH = 16
#: How long each run extends the role's validity (program-cutover D4: `harness` needs a VALID UNTIL).
VALID_DAYS_ENV = "HARNESS_VALID_DAYS"
ATTRIBUTES = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT"

#: Decision B's phase (the Job sets it; anything else refuses the run before anything changes).
PHASE_ENV = "OWNERSHIP_PHASE"
PHASES = ("transition", "final")
#: Who keeps CONNECT on harness's, keycloak's and hatchet's databases once PUBLIC's is revoked, besides
#: the owner: the CNPG metrics exporter and the dw read-only logins, through their INHERIT membership.
CONNECT_GROUPS = ("pg_monitor",)
#: The login keycloak's and hatchet's pods use until the platform switches them to their own roles.
TRANSITION_MEMBER = "app"
#: Per object, per database: a busy object waits at most LOCK_TIMEOUT, and a database's transfer stops
#: after TRANSFER_BUDGET_SECONDS; what is left is moved by the next run.
LOCK_TIMEOUT = "2s"
TRANSFER_BUDGET_SECONDS = 120

#: The NOLOGIN groups the airlock and workflow migrations create, with the attributes they give them.
GROUP_ROLES = {
    "airlock_admin": "NOLOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
    "workflow_app": "NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
    "workflow_admin": "NOLOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT",
}

_SERVICE = "LOGIN NOSUPERUSER {} NOCREATEDB NOCREATEROLE NOREPLICATION INHERIT VALID UNTIL 'infinity'"
#: The platform's service login roles (program-cutover D4 decisions A and B). `memberships` maps a
#: group to its (INHERIT, SET) options, never ADMIN; `schema_grantees` get USAGE, CREATE on the
#: database's public schema; `groups` are created first, when absent; `takes_over` roles own their
#: database and everything in it, moved from TRANSITION_MEMBER (decision B's transition).
SERVICE_ROLES = (
    {"name": "keycloak", "env": "KEYCLOAK_PASSWORD", "secret": "strive-pg-keycloak",
     "database": "keycloak", "attributes": _SERVICE.format("NOBYPASSRLS"),
     "groups": (), "memberships": {}, "schema_grantees": ("keycloak",), "takes_over": True},
    {"name": "hatchet", "env": "HATCHET_PASSWORD", "secret": "strive-pg-hatchet",
     "database": "hatchet", "attributes": _SERVICE.format("NOBYPASSRLS"),
     "groups": (), "memberships": {}, "schema_grantees": ("hatchet",), "takes_over": True},
    {"name": "airlock_owner", "env": "AIRLOCK_OWNER_PASSWORD", "secret": "strive-pg-airlock-owner",
     "database": "airlock", "attributes": _SERVICE.format("BYPASSRLS"),
     "groups": ("airlock_admin",), "memberships": {}, "schema_grantees": ("airlock_owner",),
     "takes_over": False},
    {"name": "workflow_owner", "env": "WORKFLOW_OWNER_PASSWORD", "secret": "strive-pg-workflow-owner",
     "database": "workflow", "attributes": _SERVICE.format("BYPASSRLS"),
     "groups": ("workflow_app", "workflow_admin"), "memberships": {"workflow_admin": (True, True)},
     "schema_grantees": ("workflow_owner", "workflow_admin"), "takes_over": False},
)

#: What a database transfer moves: every object FROM_ROLE owns in a user schema (and the schema), except
#: extension members and what follows another object (indexes, serial and identity sequences, row and
#: array types, TOAST). Each row is (kind for ALTER, the catalog's own quoted name). A multirange is
#: listed on its own: on PostgreSQL 16, ALTER TYPE <range> OWNER leaves its multirange behind (hatchet's
#: uuidrange / uuidmultirange).
TRANSFERABLE = r"""
WITH me AS (SELECT oid FROM pg_roles WHERE rolname = %(role)s),
     ns AS (SELECT oid FROM pg_namespace WHERE nspname NOT LIKE 'pg\_%%' AND nspname <> 'information_schema')
SELECT 'SCHEMA', quote_ident(n.nspname) FROM pg_namespace n
 WHERE n.oid IN (SELECT oid FROM ns) AND n.nspowner = (SELECT oid FROM me)
   AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_namespace'::regclass AND d.objid = n.oid
                                              AND d.deptype = 'e')
UNION ALL
SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                      WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END, c.oid::regclass::text
  FROM pg_class c
 WHERE c.relnamespace IN (SELECT oid FROM ns) AND c.relowner = (SELECT oid FROM me)
   AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
   AND NOT EXISTS (SELECT FROM pg_depend d
                    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                      AND (d.deptype = 'e'
                           OR (c.relkind = 'S' AND d.deptype IN ('a', 'i')
                               AND d.refclassid = 'pg_class'::regclass AND d.refobjsubid <> 0)))
UNION ALL
SELECT 'ROUTINE', p.oid::regprocedure::text FROM pg_proc p
 WHERE p.pronamespace IN (SELECT oid FROM ns) AND p.proowner = (SELECT oid FROM me)
   AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                                              AND d.deptype = 'e')
UNION ALL
SELECT CASE t.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END, t.oid::regtype::text FROM pg_type t
 WHERE t.typnamespace IN (SELECT oid FROM ns) AND t.typowner = (SELECT oid FROM me)
   AND (t.typrelid = 0 OR EXISTS (SELECT FROM pg_class r WHERE r.oid = t.typrelid AND r.relkind = 'c'))
   AND NOT EXISTS (SELECT FROM pg_type e WHERE e.typarray = t.oid)
   AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid
                                              AND d.deptype = 'e')
UNION ALL
SELECT 'STATISTICS', format('%%I.%%I', (SELECT nspname FROM pg_namespace WHERE oid = s.stxnamespace), s.stxname)
  FROM pg_statistic_ext s
 WHERE s.stxnamespace IN (SELECT oid FROM ns) AND s.stxowner = (SELECT oid FROM me)
   AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_statistic_ext'::regclass
                                              AND d.objid = s.oid AND d.deptype = 'e')
"""

#: Everything FROM_ROLE still owns in the database, followers included, of every kind that has an
#: owner, except extensions and their members and other sessions' temporary objects. Zero is the
#: condition for the per-database SET role (and, later, for ending the transition).
STILL_OWNED = r"""
WITH me AS (SELECT oid FROM pg_roles WHERE rolname = %(role)s),
     sys AS (SELECT oid FROM pg_namespace
              WHERE nspname IN ('pg_catalog', 'information_schema') OR nspname LIKE 'pg\_temp\_%%'
                 OR nspname LIKE 'pg\_toast\_temp\_%%')
SELECT count(*) FROM (
  SELECT 'pg_class'::regclass AS cls, oid FROM pg_class
   WHERE relowner = (SELECT oid FROM me) AND relnamespace NOT IN (SELECT oid FROM sys)
  UNION ALL SELECT 'pg_proc'::regclass, oid FROM pg_proc
   WHERE proowner = (SELECT oid FROM me) AND pronamespace NOT IN (SELECT oid FROM sys)
  UNION ALL SELECT 'pg_type'::regclass, oid FROM pg_type
   WHERE typowner = (SELECT oid FROM me) AND typnamespace NOT IN (SELECT oid FROM sys)
  UNION ALL SELECT 'pg_namespace'::regclass, oid FROM pg_namespace
   WHERE nspowner = (SELECT oid FROM me) AND oid NOT IN (SELECT oid FROM sys)
  UNION ALL SELECT 'pg_operator'::regclass, oid FROM pg_operator WHERE oprowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_opclass'::regclass, oid FROM pg_opclass WHERE opcowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_opfamily'::regclass, oid FROM pg_opfamily WHERE opfowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_collation'::regclass, oid FROM pg_collation WHERE collowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_conversion'::regclass, oid FROM pg_conversion WHERE conowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_ts_config'::regclass, oid FROM pg_ts_config WHERE cfgowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_ts_dict'::regclass, oid FROM pg_ts_dict WHERE dictowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_statistic_ext'::regclass, oid FROM pg_statistic_ext WHERE stxowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_event_trigger'::regclass, oid FROM pg_event_trigger WHERE evtowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_publication'::regclass, oid FROM pg_publication WHERE pubowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_largeobject_metadata'::regclass, oid FROM pg_largeobject_metadata
   WHERE lomowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_foreign_data_wrapper'::regclass, oid FROM pg_foreign_data_wrapper
   WHERE fdwowner = (SELECT oid FROM me)
  UNION ALL SELECT 'pg_foreign_server'::regclass, oid FROM pg_foreign_server WHERE srvowner = (SELECT oid FROM me)
) o
WHERE NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = o.cls AND d.objid = o.oid AND d.deptype = 'e')
"""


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


def repair_members(cur, name, transitional=False):
    """Nobody is a member of a service role (membership in an owner role carries its ownership), except,
    during decision B's transition, TRANSITION_MEMBER in a `takes_over` role: exactly one grant WITH ADMIN
    FALSE, INHERIT TRUE, SET TRUE. Every other grant is revoked by its own grantor, with CASCADE (as in
    repair_memberships). All of it in ONE transaction, so a running session never sees the membership
    missing between a revoke and a grant."""
    cur.execute(
        "SELECT r.rolname, m.admin_option, m.inherit_option, m.set_option, g.rolname "
        "FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member JOIN pg_roles g ON g.oid = m.grantor "
        "WHERE m.roleid = (SELECT oid FROM pg_roles WHERE rolname = %s) ORDER BY 1, 5",
        (name,),
    )
    good, bad = False, []
    for member, admin, inherit, set_, grantor in cur.fetchall():
        if transitional and not good and member == TRANSITION_MEMBER and (admin, inherit, set_) == (False, True, True):
            good = True
        else:
            bad.append((member, grantor))
    missing = transitional and not good
    if not bad and not missing:
        return
    cur.execute("BEGIN")
    try:
        for member, grantor in bad:
            cur.execute(sql.SQL("REVOKE {} FROM {} GRANTED BY {} CASCADE").format(
                sql.Identifier(name), sql.Identifier(member), sql.Identifier(grantor)))
        if missing:
            cur.execute(sql.SQL("GRANT {} TO {} WITH ADMIN FALSE, INHERIT TRUE, SET TRUE").format(
                sql.Identifier(name), sql.Identifier(TRANSITION_MEMBER)))
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    for member, grantor in bad:
        if transitional and member == TRANSITION_MEMBER:
            log("transitional member %s of %s: a grant with other options (by %s) revoked" % (member, name, grantor))
        else:
            log("revoked unexpected member %s of %s" % (member, name))
    if missing:
        log("transitional member %s of %s granted (INHERIT TRUE, SET TRUE)" % (TRANSITION_MEMBER, name))


def database_exists(cur, database):
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,))
    return cur.fetchone() is not None


def owns_database(cur, name, database):
    cur.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (database,))
    row = cur.fetchone()
    return row is not None and row[0] == name


def repair_database_privileges(cur, name, database):
    """Exactly CONNECT on its own database, without grant option (the owner's CONNECT, CREATE,
    TEMPORARY once it owns it, as keycloak and hatchet do from decision B's transition on), and no
    explicit privilege on any other (PUBLIC's is a separate change). Each entry is revoked AS its own
    grantor: an object privilege's REVOKE ... GRANTED BY may only name the current user, and a
    superuser's plain REVOKE acts as the database owner, which leaves a grant by anyone else in place.
    CASCADE: a grant option may already have been used to pass the privilege on. An own-database
    CONNECT held with grant option loses only the option, so the role never lacks CONNECT in between."""
    owner = owns_database(cur, name, database)
    own = ("CONNECT", "CREATE", "TEMPORARY") if owner else ("CONNECT",)
    cur.execute(
        "SELECT d.datname, a.privilege_type, a.is_grantable, pg_get_userbyid(a.grantor) "
        "FROM pg_database d, aclexplode(d.datacl) a "
        "WHERE a.grantee = (SELECT oid FROM pg_roles WHERE rolname = %s) ORDER BY 1, 2",
        (name,),
    )
    for datname, privilege, grantable, grantor in cur.fetchall():
        own_priv = datname == database and privilege in own
        # An owner's grant options are implicit (an explicit bit adds nothing); a non-owner keeps its
        # own CONNECT without grant option, losing only the option.
        if own_priv and (owner or not grantable):
            continue
        own_connect = own_priv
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
        cur.execute(sql.SQL("GRANT {} ON DATABASE {} TO {}").format(
            sql.SQL(", ".join(own)), sql.Identifier(database), sql.Identifier(name)))
        log("role %s: %s on database %s" % (name, ", ".join(own), database))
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


class ObjectsLeft(Exception):
    """Objects a transfer could not move for an unexpected reason; each was logged when it failed. Raised
    after everything else for the role is done, so the run exits non-zero naming the role."""

    def __init__(self, database, names):
        Exception.__init__(self, "%d object%s in %s could not be moved: %s" % (
            len(names), "" if len(names) == 1 else "s", database, ", ".join(names)))


def transfer_objects(database, from_role, to_role):
    """Move every TRANSFERABLE object from `from_role` to `to_role` in `database`, one ALTER ... OWNER per
    object in its own transaction (autocommit) under lock_timeout, within TRANSFER_BUDGET_SECONDS. A busy
    object stays and is moved by the next run; so does one that fails for any other reason, logged
    without the statement. Returns how many objects of any kind `from_role` still owns there
    (STILL_OWNED), and the failed objects ("KIND name")."""
    db = psycopg2.connect(dbname=database)
    try:
        db.autocommit = True
        with db.cursor() as cur:
            cur.execute("SET lock_timeout = %s", (LOCK_TIMEOUT,))
            cur.execute(TRANSFERABLE, {"role": from_role})
            items = cur.fetchall()
            deadline = time.monotonic() + TRANSFER_BUDGET_SECONDS
            moved = busy = gone = 0
            failed = []
            for kind, name in items:
                if time.monotonic() > deadline:
                    busy += 1
                    continue
                try:
                    cur.execute(sql.SQL("ALTER {} {} OWNER TO {}").format(
                        sql.SQL(kind), sql.SQL(name), sql.Identifier(to_role)))
                    moved += 1
                except (psycopg2.errors.LockNotAvailable, psycopg2.errors.DeadlockDetected):
                    busy += 1
                    log("%s: %s busy (lock_timeout); left with %s for the next run" % (database, name, from_role))
                except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedFunction,
                        psycopg2.errors.UndefinedObject, psycopg2.errors.InvalidSchemaName):
                    gone += 1
                except psycopg2.Error as exc:
                    if db.closed:  # the connection itself is gone: the role fails as a whole
                        raise
                    failed.append("%s %s" % (kind, name))
                    log("%s: %s %s could not be moved (%s); left with %s for the next run"
                        % (database, kind, name, failure_text(exc), from_role))
            cur.execute(STILL_OWNED, {"role": from_role})
            still = cur.fetchone()[0]
            log("%s: %d objects moved from %s to %s, %d busy (retried on the next run), %d failed, %d gone; "
                "%d still owned by %s" % (database, moved, from_role, to_role, busy, len(failed), gone, still,
                                          from_role))
            cur.execute(TRANSFERABLE, {"role": from_role})
            if still and not cur.fetchall():
                log("WARNING %s: %d objects of kinds this Job does not move (operator, collation, text search, "
                    "publication, large object ...) are still owned by %s; move them by a reviewed change"
                    % (database, still, from_role))
            cur.execute("SELECT extname FROM pg_extension WHERE extowner = (SELECT oid FROM pg_roles WHERE rolname = %s) "
                        "ORDER BY 1", (from_role,))
            for (extname,) in cur.fetchall():
                log("%s: extension %s stays owned by %s (an extension's owner moves only with REASSIGN OWNED, which "
                    "would move every database %s owns)" % (database, extname, from_role, from_role))
            return still, failed
    finally:
        db.close()


def app_setting(cur, database):
    """TRANSITION_MEMBER's per-database `role` setting in `database`, or None."""
    cur.execute(
        "SELECT setconfig FROM pg_db_role_setting WHERE setrole = (SELECT oid FROM pg_roles WHERE rolname = %s) "
        "AND setdatabase = (SELECT oid FROM pg_database WHERE datname = %s)",
        (TRANSITION_MEMBER, database),
    )
    row = cur.fetchone()
    for item in (row[0] if row and row[0] else []):
        if item.startswith("role="):
            return item[len("role="):]
    return None


def take_over(cur, spec, phase):
    """Decision B for a `takes_over` role. `transition`: TRANSITION_MEMBER's membership first, then its
    database and everything in it move from TRANSITION_MEMBER, whose new sessions there start as the role
    once nothing is left; PUBLIC keeps CONNECT. `final`: the same while the gate is closed; once nothing
    is TRANSITION_MEMBER's and it has no session there, end_transition()."""
    name, database = spec["name"], spec["database"]
    if not database_exists(cur, database):
        log("database %s absent; %s takes it over on a later run" % (database, name))
        # `final` on a fresh cluster: the pods are the roles already, nobody needs the membership.
        repair_members(cur, name, transitional=(phase == "transition"))
        return
    sessions = app_sessions(cur, database)
    if phase == "transition" or sessions:
        # The membership BEFORE anything moves: a session running as app keeps every privilege.
        repair_members(cur, name, transitional=True)
    cur.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (database,))
    current = cur.fetchone()[0]
    if current != name:
        cur.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(database), sql.Identifier(name)))
        log("database %s owner moved: %s -> %s" % (database, current, name))
    still, failed = transfer_objects(database, TRANSITION_MEMBER, name)
    if phase == "final":
        sessions = app_sessions(cur, database)
        if not still and not sessions:
            end_transition(cur, spec)
        else:
            # Nothing is re-opened: app keeps its membership if it has one (any other member is still
            # revoked) and PUBLIC CONNECT is not touched; the setting follows settle_setting's rule.
            log("%s: the transition does not end yet (%d objects still owned by %s, %d %s sessions connected); "
                "the membership and PUBLIC CONNECT stay as they are until a later run" % (
                    database, still, TRANSITION_MEMBER, sessions, TRANSITION_MEMBER))
            cur.execute(
                "SELECT 1 FROM pg_auth_members WHERE roleid = (SELECT oid FROM pg_roles WHERE rolname = %s) "
                "AND member = (SELECT oid FROM pg_roles WHERE rolname = %s)", (name, TRANSITION_MEMBER))
            repair_members(cur, name, transitional=cur.fetchone() is not None)
            settle_setting(cur, database, name, still)
    else:
        ensure_public_connect(cur, database)
        settle_setting(cur, database, name, still)
    if failed:
        raise ObjectsLeft(database, failed)


def settle_setting(cur, database, name, still):
    """TRANSITION_MEMBER's `role` setting in `database`: the role once nothing there is TRANSITION_MEMBER's
    (`still` == 0), and NONE while anything is (a session started as the role could not read it), whatever
    value it has, the role's own included."""
    setting = app_setting(cur, database)
    if still:
        if setting is None:
            log("%s: %s's sessions keep their own role while %d objects are still owned by %s"
                % (database, TRANSITION_MEMBER, still, TRANSITION_MEMBER))
            return
        cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} RESET role").format(
            sql.Identifier(TRANSITION_MEMBER), sql.Identifier(database)))
        log("%s: %s's setting in %s reset (it was role=%s) while %d objects are still owned by %s; it is set "
            "again once none is" % (database, TRANSITION_MEMBER, database, setting, still, TRANSITION_MEMBER))
        return
    if setting == name:
        return
    cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET role = {}").format(
        sql.Identifier(TRANSITION_MEMBER), sql.Identifier(database), sql.Literal(name)))
    log("%s: %s's new sessions in %s start as role %s (ALTER ROLE %s IN DATABASE %s SET role)"
        % (database, TRANSITION_MEMBER, database, name, TRANSITION_MEMBER, database))


def public_connect_grantors(cur, database):
    """The grantors of PUBLIC's CONNECT on `database` (a NULL ACL is the default, which grants it)."""
    cur.execute(
        "SELECT pg_get_userbyid(a.grantor) FROM pg_database d, "
        "aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a "
        "WHERE d.datname = %s AND a.grantee = 0 AND a.privilege_type = 'CONNECT' ORDER BY 1",
        (database,),
    )
    return [row[0] for row in cur.fetchall()]


def ensure_public_connect(cur, database):
    """The transition (and the rollback of `final`): PUBLIC holds CONNECT on `database`."""
    if not database_exists(cur, database) or public_connect_grantors(cur, database):
        return
    cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO PUBLIC").format(sql.Identifier(database)))
    log("database %s: PUBLIC CONNECT restored (phase transition)" % database)


def restrict_connect(cur, database, owner):
    """`final`: CONNECT for the owner and CONNECT_GROUPS first, then PUBLIC's CONNECT revoked, each grant
    as its own grantor (a superuser's plain REVOKE acts as the owner only)."""
    if not database_exists(cur, database):
        return
    cur.execute(
        "SELECT a.grantee FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a "
        "WHERE d.datname = %s AND a.privilege_type = 'CONNECT' AND a.grantee <> 0",
        (database,),
    )
    holders = {row[0] for row in cur.fetchall()}
    for grantee in (owner,) + CONNECT_GROUPS:
        cur.execute("SELECT oid FROM pg_roles WHERE rolname = %s", (grantee,))
        if cur.fetchone()[0] not in holders:
            cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(database), sql.Identifier(grantee)))
    grantors = public_connect_grantors(cur, database)
    if not grantors:
        return
    for grantor in grantors:
        cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(grantor)))
        try:
            cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database)))
        finally:
            cur.execute("RESET ROLE")
    log("database %s: PUBLIC CONNECT revoked; CONNECT for %s and %s" % (database, owner, " and ".join(CONNECT_GROUPS)))


def app_sessions(cur, database):
    cur.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s AND backend_type = 'client backend'",
        (database, TRANSITION_MEMBER),
    )
    return cur.fetchone()[0]


def end_transition(cur, spec):
    """`final`, gate open: app's per-database setting reset, then its membership revoked, then PUBLIC
    CONNECT restricted. Idempotent: a finished database logs nothing."""
    name, database = spec["name"], spec["database"]
    changed = False
    if app_setting(cur, database) is not None:
        cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} RESET role").format(
            sql.Identifier(TRANSITION_MEMBER), sql.Identifier(database)))
        changed = True
    cur.execute(
        "SELECT pg_get_userbyid(grantor) FROM pg_auth_members WHERE roleid = (SELECT oid FROM pg_roles WHERE "
        "rolname = %s) AND member = (SELECT oid FROM pg_roles WHERE rolname = %s) ORDER BY 1",
        (name, TRANSITION_MEMBER),
    )
    for (grantor,) in cur.fetchall():
        cur.execute(sql.SQL("REVOKE {} FROM {} GRANTED BY {} CASCADE").format(
            sql.Identifier(name), sql.Identifier(TRANSITION_MEMBER), sql.Identifier(grantor)))
        changed = True
    if changed:
        log("%s: the transition ended: %s's setting reset, its membership revoked" % (database, TRANSITION_MEMBER))
    repair_members(cur, name)
    restrict_connect(cur, database, name)


def ensure_group(cur, name):
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
    if cur.fetchone() is None:
        cur.execute(sql.SQL("CREATE ROLE {} WITH " + GROUP_ROLES[name]).format(sql.Identifier(name)))
        log("group role %s created (%s)" % (name, GROUP_ROLES[name]))
    else:
        log("group role %s present (its attributes belong to its migration)" % name)


def reconcile_harness(conn, cur, password, valid_days, phase):
    valid_until = (datetime.now(timezone.utc) + timedelta(days=valid_days)).isoformat()
    role = sql.Identifier(ROLE)

    def before_probe():
        # Before the login probe: an expired role must log in again with its own password, and the
        # probe logs in to the harness database (never `postgres`), so it must exist and be harness's.
        cur.execute(sql.SQL("ALTER ROLE {} VALID UNTIL %s").format(role), (valid_until,))
        log("role %s valid until %s (%d days)" % (ROLE, valid_until, valid_days))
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

    ensure_login_role(conn, cur, ROLE, ATTRIBUTES, password, lambda: DATABASE, before_probe)
    repair_memberships(cur, ROLE, {})
    if phase == "final":
        restrict_connect(cur, DATABASE, ROLE)
    else:
        ensure_public_connect(cur, DATABASE)


def reconcile_service(conn, cur, spec, password, phase):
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
    if not spec["takes_over"]:
        repair_members(cur, name)
    if spec["schema_grantees"] and database_exists(cur, database):
        grant_schema(database, spec["schema_grantees"])
    if spec["takes_over"]:
        # Decision B: the membership (take_over grants it BEFORE anything moves), the move, the gate.
        take_over(cur, spec, phase)


def failure_text(exc):
    """A failure, named without the statement: a server error's primary message and SQLSTATE only
    (psycopg2's full text can quote the failing statement, a PASSWORD clause included)."""
    code = getattr(exc, "pgcode", None)
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if code:
        return "SQLSTATE %s: %s" % (code, primary or type(exc).__name__)
    if isinstance(exc, ObjectsLeft):  # catalog names only, each object's own failure already logged
        return str(exc)
    if isinstance(exc, psycopg2.OperationalError):  # a connection refused before any statement
        lines = str(exc).strip().splitlines()
        return lines[0] if lines else type(exc).__name__
    return type(exc).__name__


def main():
    phase = os.environ.get(PHASE_ENV, "")
    if phase not in PHASES:
        log("%s must be one of %s (got %r); refusing before anything changes" % (PHASE_ENV, ", ".join(PHASES), phase))
        return 1
    log("%s=%s" % (PHASE_ENV, phase))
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
        work.append((ROLE, lambda: reconcile_harness(conn, cur, harness_password, valid_days, phase)))
    for spec in SERVICE_ROLES:
        if passwords[spec["name"]]:
            work.append((spec["name"],
                         lambda spec=spec: reconcile_service(conn, cur, spec, passwords[spec["name"]], phase)))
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
