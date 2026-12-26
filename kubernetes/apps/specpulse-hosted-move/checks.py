"""What move.sh asks and the product has no command for (application issue #168). Run with the image's own Python.

    checks.py image                    the image's SQLite is one that may make the full-text index
    checks.py target beside-the-site|alone
                                       the PostgreSQL server, both logins and the roles; `alone`: no session of the site
    checks.py roles                    the server's own roles may do in the database what their kind says, and no more
    checks.py state                    one word: empty, foreign, waiting, loaded, verified or open
    checks.py writes refuse|allow      the application may only read the database, or write too; every session of its role
                                       that began before the change is ended, and a new one is asked
    checks.py writes refused|allowed   it is so for a new session; changes nothing
    checks.py let-in                   yes or no: a resume of this script gave the application the right to write
    checks.py site --wait SECONDS      the site's server has signed in to the database, so its `migrate` has ended
    checks.py written                  how many transactions wrote since the database was opened; fails where the
                                       database has no record of an opening to count from
    checks.py mark                     the owner marks the database as TENANT's, `<realm>:<generation>`; one that has that mark
                                       already is left as it is, and one that has another is refused
    checks.py drop                     everything the owner has in the database, in one transaction (move.sh's `reset`)
    checks.py file PATH                the SQLite file is of the image's schema; opened so that nothing about it changes
    checks.py administrator PATH       the SQLite file has an administrator, as whom `pages` reads; opened in the same way
    checks.py digest                   stdin -> its SHA-256, bytes and lines
    checks.py stopped [--by REASON]    stdin, the JSON of `work status` -> yes or no; with --by: stopped for that reason
    checks.py idle FILE                the JSON of `work status` in FILE: nothing runs, waits or holds the lease, and no
                                       backfill is unfinished
    checks.py idle --as-it-stands DB   the same of the SQLite file DB, read with the product's own code and so that
                                       nothing about it changes: for a file whose journal no connection holds
    checks.py weekly --schedule CRON --before MINUTES --after MINUTES
                                       the time is clear of the weekly backup of the cluster
    checks.py restore-point DIR --max-age SECONDS [--hook-wait SECONDS]
                                       the newest copy that the site's own backup made in DIR: its name, digest and age
    checks.py pages --db DB [--password-file FILE] --now TIME
                                       a line for each page: status, digest and size of the data the site would show

Every session but those of `drop`, `mark` and `writes` is read-only by the server's setting. Nothing here prints a password,
a key or a value of a row: names of roles and settings, counts, digests. Passwords come from the files that OWNER_PASSWORD and
APPLICATION_PASSWORD name, the rest from PG_* and libpq's own PGSSLMODE and PGSSLROOTCERT."""

import argparse
import hashlib
import json
import os
import sys
import time

MAJOR = 17
SSLMODE = "verify-full"
NOT_OURS = r"^(pg_catalog|information_schema|public|pg_toast|pg_temp_[0-9]+|pg_toast_temp_[0-9]+)$"
# The pages of the site's menu, as the owner reads them: each by the name of its line and its address under
# /api/v1/pages/, in the default view. Iterations twice: the latest set, which is its default, and all of them.
PAGES = (("dashboard", "dashboard"), ("changes", "changes"), ("iterations", "iterations"),
         ("iterations-all", "iterations?show=all"), ("validation", "validation"), ("quality", "quality"),
         ("contributors", "contributors"), ("runs", "runs"))  # fmt: skip
MUST_SHOW = ("dashboard", "runs")  # the others can be switched off in the site's settings, and are 404 then
# Made anew for each answer from the clock of the process, whatever the database: a signed place in a list, and a time.
MADE_ANEW = ("next", "servedAt")
COPY = r"specpulse-([0-9]{8}T[0-9]{6}Z)\.db"  # as the site's backup.sh names its copies, by their time
HOOK_PART = ".specpulse-new."  # how its unfinished copy begins, which it renames once that is checked
SERVER_ROLES = ("postgres",)  # the superuser that initdb made (oid 10): `migrate` leaves it out by itself


class Failed(Exception):
    """A check that did not pass; the text is safe to print."""


def say(line):
    print(line, flush=True)


def environment(name):
    value = os.environ.get(name, "")
    if not value:
        raise Failed(f"{name} is not set")
    return value


def password(variable):
    path = environment(variable)
    try:
        with open(path, encoding="utf-8") as file:
            value = file.read().rstrip("\r\n")
    except OSError as error:
        raise Failed(f"the password file of {variable} cannot be read ({type(error).__name__})") from None
    if not value:
        raise Failed(f"the password file of {variable} is empty")
    return value


def session(role, secret, *, writes=False, own=False):
    """A psycopg connection. A failure says what the server said, and never the password. `own`: with what the server
    has as the default of this role in this database, as the application itself is."""
    import psycopg

    word = password(secret)
    try:
        return psycopg.connect(
            host=environment("PG_HOST"), port=environment("PG_PORT"), dbname=environment("PG_DATABASE"), user=role,
            password=word, connect_timeout=15, autocommit=True, application_name="specpulse-move",
            options=("" if own else f"-c default_transaction_read_only={'off' if writes else 'on'} ")
            + "-c statement_timeout=300000",
        )
    except psycopg.Error as error:
        text = (str(error).splitlines() or [""])[0].replace(word, "***")
        raise Failed(f"no session as {role}: {type(error).__name__}: {text}") from None


def one(conn, statement, *values):
    return conn.execute(statement, values or None).fetchone()


# ---- the target ------------------------------------------------------------------------------------------------------


def roles_wanted():
    """The names that may exist, as `migrate` is told: the two of the application, and OTHER_ROLES (`role=kind ..`)."""
    return {environment("OWNER_ROLE"), environment("APPLICATION_ROLE"), *(role for role, _ in pairs())}


def pairs():
    found = [tuple(pair.rpartition("=")[::2]) for pair in os.environ.get("OTHER_ROLES", "").split()]
    if any(not role or not kind for role, kind in found):
        raise Failed("OTHER_ROLES holds an entry that is not role=kind")
    return found


def right(kind, connects, enters):
    """Whether a role of this kind has its rights: `connect` to connect and nothing else, `server` nothing at all.
    The metrics exporter skips in silence a database that it may not connect to."""
    return not enters and connects == {"connect": True, "server": False}.get(kind)


def roles():
    failed = 0
    with session(environment("APPLICATION_ROLE"), "APPLICATION_PASSWORD") as conn:
        for role, kind in pairs():
            connects, enters = one(conn, """
                SELECT has_database_privilege(%s::name, current_database(), 'CONNECT'),
                       has_schema_privilege(%s::name, 'sp', 'USAGE') OR has_schema_privilege(%s::name, 'main', 'USAGE')
                """, role, role, role)
            passed = right(kind, connects, enters)
            failed += not passed
            say(f"check role {role} ({kind}): {'ok' if passed else 'FAILED'} ("
                f"{'may' if connects else 'may not'} connect, {'MAY' if enters else 'may not'} enter the schemas)")
    if failed:
        raise Failed(f"{failed} roles of the server do not have the rights of their kind")


def judged(facts, wanted, *, alone):
    """The checks of what the server said, each as (name, passed, what to print). No connection, so it can be tested."""
    strangers = sorted(set(facts["roles"]) - wanted - set(SERVER_ROLES))
    missing = sorted(wanted - set(facts["roles"]))
    return [
        ("version", facts["version"] // 10000 == MAJOR, f"PostgreSQL {facts['version_text']}, wanted {MAJOR}"),
        ("tls", facts["tls"] is not None and facts["sslmode"] == SSLMODE,
         f"{facts['tls'] or 'none'}, sslmode {facts['sslmode']}, wanted {SSLMODE}"),
        ("primary", not facts["standby"], "takes writes" if not facts["standby"] else "a standby"),
        ("text", (facts["encoding"], facts["collate"], facts["ctype"]) == ("UTF8", "C", "C"),
         f"{facts['encoding']}, collation {facts['collate']}, character type {facts['ctype']}"),
        ("owner", facts["owner"] == facts["user"], f"the database belongs to {facts['owner']}"),
        ("standbys", facts["slots"] == facts["receivers"] == 0,
         f"{facts['slots']} physical slots, {facts['receivers']} receivers"),
        ("roles", not strangers and not missing,
         f"{len(facts['roles'])} roles"
         + (f"; unknown: {', '.join(strangers)}" if strangers else "")
         + (f"; missing: {', '.join(missing)}" if missing else "")),
        ("sessions", not (alone and facts["sessions"]),
         f"{facts['sessions']} of the application"),
    ]  # fmt: skip


def authority():
    """The mounted directory of the CA holds its certificate and nothing else, above all not its private key."""
    path = os.environ.get("PGSSLROOTCERT", "")
    if not path:
        return ("ca", False, "PGSSLROOTCERT is not set")
    found = sorted(name for name in os.listdir(os.path.dirname(path)) if not name.startswith(".."))
    if found != [os.path.basename(path)]:
        return ("ca", False, f"{len(found)} files beside the certificate's place, wanted the certificate alone")
    from cryptography import x509

    with open(path, "rb") as file:
        ends = min(cert.not_valid_after_utc for cert in x509.load_pem_x509_certificates(file.read()))
    return ("ca", True, f"the certificate alone, valid to {ends:%Y-%m-%d}")


# OpenSSL's codes of a refused certificate, in the words of what to look for.
CAUSES = {
    9: "it is not valid yet (or the clock is wrong)",
    10: "it has EXPIRED",
    18: "it is signed by itself, not by the mounted CA",
    19: "it is signed by ANOTHER CA than the mounted one",
    20: "it is signed by ANOTHER CA than the mounted one",
    21: "it is signed by ANOTHER CA than the mounted one",
    62: "it is for ANOTHER HOST NAME",
}


def tls(host, port, authorities):
    """Whether a verified TLS session can be had, and if not, why: the product says only that it has no connection."""
    import socket
    import ssl

    def asked(context):
        sock = socket.create_connection((host, port), timeout=15)
        try:
            sock.sendall((8).to_bytes(4, "big") + (80877103).to_bytes(4, "big"))  # PostgreSQL's SSLRequest
            if sock.recv(1) != b"S":
                return None
            return context.wrap_socket(sock, server_hostname=host)
        finally:
            sock.close()  # without effect once it is wrapped

    context = ssl.create_default_context(cafile=authorities)
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT  # as libpq, which does not ask for it
    try:
        with asked(context) or open(os.devnull) as session:
            if not hasattr(session, "getpeercert"):
                return ("tls session", False, "the server offers NO TLS")
            names = [name for kind, name in session.getpeercert().get("subjectAltName", ()) if kind == "DNS"]
            return ("tls session", True, f"{session.version()}, the certificate names {len(names)} hosts and this one, "
                    f"valid to {session.getpeercert()['notAfter']}")  # fmt: skip
    except ssl.SSLCertVerificationError as error:
        cause = CAUSES.get(error.verify_code, error.verify_message)
        return ("tls session", False, f"the server's certificate is refused: {cause}; {offered(asked, ssl)}")
    except ssl.SSLError as error:
        return ("tls session", False, f"no TLS session: {error.reason}")
    except OSError as error:
        return ("tls session", False, f"no connection to port {port} ({type(error).__name__}): the server or a network rule")


def offered(asked, ssl):
    """What the refused certificate says about itself. Nothing is sent over this session."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    try:
        from cryptography import x509

        with asked(context) as session:
            cert = x509.load_der_x509_certificate(session.getpeercert(True))
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        return f"it names {', '.join(names) or 'no host'}, by {cert.issuer.rfc4514_string()}, to {cert.not_valid_after_utc:%F}"
    except Exception as error:  # noqa: BLE001 - only a help for the reader
        return f"more could not be read ({type(error).__name__})"


def target(alone):
    import socket

    failed = 0

    def told(name, passed, text):
        nonlocal failed
        failed += not passed
        say(f"check {name}: {'ok' if passed else 'FAILED'} ({text})")

    host, port = environment("PG_HOST"), environment("PG_PORT")
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)}
    except OSError as error:
        raise Failed(f"check dns: {host} has no address ({type(error).__name__})") from None
    told("dns", True, f"{host}, {len(found)} address{'' if len(found) == 1 else 'es'}")
    told(*authority())
    told(*tls(host, int(port), environment("PGSSLROOTCERT")))
    if failed:
        raise Failed("no password is sent before the server is known")
    with session(environment("OWNER_ROLE"), "OWNER_PASSWORD") as conn:
        told("login", True, f"{environment('OWNER_ROLE')}, read-only session")
        facts = facts_of(conn)
        for check in judged(facts, roles_wanted(), alone=alone):
            told(*check)
        say(f"note: database {facts['size']} bytes, max_wal_size {facts['wal']}, max_connections {facts['connections']};"
            " the free space of the server's volume cannot be asked from here")  # fmt: skip
    with session(environment("APPLICATION_ROLE"), "APPLICATION_PASSWORD") as conn:
        told("login", one(conn, "SELECT current_user::text")[0] == environment("APPLICATION_ROLE"),
             environment("APPLICATION_ROLE"))  # fmt: skip
    if failed:
        raise Failed(f"{failed} of the target's checks did not pass")


def facts_of(conn):
    row = one(conn, """
        SELECT current_setting('server_version_num')::int, current_setting('server_version'), current_user::text,
               pg_encoding_to_char(d.encoding), d.datcollate::text, d.datctype::text, pg_get_userbyid(d.datdba)::text,
               pg_is_in_recovery(), pg_database_size(d.oid), current_setting('max_wal_size'),
               current_setting('max_connections'),
               (SELECT version FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl),
               (SELECT count(*) FROM pg_replication_slots WHERE slot_type = 'physical' AND NOT temporary),
               (SELECT count(*) FROM pg_stat_replication),
               (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename::text = %s)
          FROM pg_database d WHERE d.datname = current_database()""", environment("APPLICATION_ROLE"))
    names = ("version", "version_text", "user", "encoding", "collate", "ctype", "owner", "standby", "size", "wal",
             "connections", "tls", "slots", "receivers", "sessions")  # fmt: skip
    roles = [name for (name,) in conn.execute("SELECT rolname::text FROM pg_roles WHERE rolname !~ '^pg_' ORDER BY 1")]
    return {**dict(zip(names, row, strict=True)), "roles": roles, "sslmode": os.environ.get("PGSSLMODE", "unset")}


def word_of(contents, has_state, imported, opened):
    """The state of the target as one word, from what its catalogue and its own two rows say."""
    if opened:
        return "open"
    if has_state:
        return {"empty": "waiting", "loaded": "loaded", "verified": "verified"}.get(imported, "foreign")
    return "foreign" if contents else "empty"


def read_state(conn):
    contents = one(conn, f"""
        SELECT (SELECT count(*) FROM pg_namespace WHERE nspname !~ '{NOT_OURS}')
             + (SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace)
             + (SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
             + (SELECT count(*) FROM pg_type WHERE typnamespace = 'public'::regnamespace)
             + (SELECT count(*) FROM pg_largeobject_metadata)""")[0]
    there = one(conn, "SELECT to_regclass('sp.state') IS NOT NULL AND to_regclass('sp.import') IS NOT NULL")[0]
    imported, opened = None, False
    if there:
        opened = one(conn, "SELECT coalesce(bool_or(was_open), false) FROM sp.state")[0]
        row = one(conn, "SELECT state::text FROM sp.import")
        imported = row[0] if row else None
        if not opened and row is None:
            # `migrate --for-import` broke off between the schema and the emptying. It goes on there by itself.
            imported = "empty"
    return word_of(contents, there, imported, opened)


def state():
    with session(environment("OWNER_ROLE"), "OWNER_PASSWORD") as conn:
        say(read_state(conn))


def tenant():
    realm, _, generation = environment("TENANT").rpartition(":")
    return realm, int(generation)


def mark():
    """The product compares the marker and never writes it. `sp.set_tenant` alone would take another generation for the
    same realm, so the marker is read first, under the gate that the function takes."""
    wanted = tenant()
    with session(environment("OWNER_ROLE"), "OWNER_PASSWORD", writes=True) as conn, conn.transaction():
        conn.execute("SELECT sp.write_gate(5000)")
        found = one(conn, "SELECT customer, generation FROM sp.tenant")
        if found is None:
            conn.execute("SELECT sp.set_tenant(%s::text, %s::bigint)", wanted)
        elif tuple(found) != wanted:
            raise Failed("the database is marked already: for another workspace, or with another generation")
    say(f"the database is marked for the workspace, generation {wanted[1]}{'' if found is None else ', and was before'}")


def drop():
    """Whatever the owner has in this one database. The database, both roles and their passwords stay."""
    owner = environment("OWNER_ROLE")
    with session(owner, "OWNER_PASSWORD", writes=True) as conn, conn.transaction():
        facts = facts_of(conn)
        if facts["owner"] != owner or facts["user"] != owner:
            raise Failed("the database is not the owner's")
        if facts["sessions"]:
            raise Failed(f"{facts['sessions']} sessions of the application are in the database")
        before = read_state(conn)
        if before not in ("waiting", "loaded"):
            raise Failed(f"the database is {before}: only one that is not verified yet is emptied")
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute("DROP OWNED BY CURRENT_USER CASCADE")
        found = read_state(conn)
        if found != "empty":
            raise Failed(f"the database is {found} after the drop, so nothing was dropped")
    say("everything that the owner had in the database is dropped; the database and the roles stay")


def end_older(conn):
    """A session keeps the setting it began with, and the site keeps its sessions in a pool for up to 30 minutes. So
    those that began before now are ended; the pool opens new ones. A role may end the sessions of its own role: this
    needs no other right, and reaches nobody else's. One that is still signing in shows its role a moment later, so
    two looks in a row have to find none."""
    [since] = one(conn, "SELECT clock_timestamp()")
    ended, clear = set(), 0
    for _ in range(30):
        found = conn.execute(
            "SELECT pid, pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() "
            "AND usename = current_user AND pid <> pg_backend_pid() AND backend_start <= %s", (since,)).fetchall()  # fmt: skip
        ended |= {pid for pid, _ in found}
        clear = 0 if found else clear + 1
        if clear == 2:
            say(f"sessions of the application ended: {len(ended)}")
            return
        time.sleep(1)
    raise Failed("a session of the application that began before the change does not end")


def default_of_the_role(conn):
    """What the server holds as this role's own default in this database: `on`, `off`, or None where it holds none.
    Only this script sets it: `on` before the database is opened, `off` at the resume. So `off` says that a resume let
    the application in, and no entry that the move never came to the opening, or that somebody took the entry away."""
    found = one(conn, """
        SELECT s.setconfig FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase
        JOIN pg_roles r ON r.oid = s.setrole WHERE d.datname = current_database() AND r.rolname = current_user""")
    for entry in (found[0] if found and found[0] else []):
        name, _, value = entry.partition("=")
        if name == "default_transaction_read_only":
            return value
    return None


def writes(how):
    """Every session of the application begins with this setting of the server, and the application as it is released
    never asks for another: its writing transaction is `BEGIN ISOLATION LEVEL READ COMMITTED`, and it sets the default
    only ever to `on`. So each of its writes is refused. It is a default and no privilege: a session of this role that
    asks for READ WRITE, and the owner's role, are not held by it. What writes all the same is counted (`written`).
    The role sets it for itself."""
    from psycopg import sql

    role = environment("APPLICATION_ROLE")
    if how in ("refuse", "allow"):
        change = "SET default_transaction_read_only = " + ("on" if how == "refuse" else "off")
        with session(role, "APPLICATION_PASSWORD", writes=True) as conn:
            conn.execute(sql.SQL("ALTER ROLE CURRENT_USER IN DATABASE {} " + change).format(
                sql.Identifier(environment("PG_DATABASE"))))  # fmt: skip
            end_older(conn)
    with session(role, "APPLICATION_PASSWORD", own=True) as conn:
        refused = one(conn, "SHOW transaction_read_only")[0] == "on"
        held = default_of_the_role(conn)
    # Refused means both: a new session is read-only, and it is so by the entry that the move made.
    passed = (refused and held == "on") if how.startswith("refuse") else not refused
    say(f"check writes: {'ok' if passed else 'FAILED'} (the application {'may not' if refused else 'MAY'} write, "
        f"the role's default in the database is {held or 'not set'})")  # fmt: skip
    if not passed:
        raise Failed("the application's right to write is not what it has to be here")


def let_in():
    """One word. `yes`: the role's default is `off`, which only a resume of this script sets."""
    with session(environment("APPLICATION_ROLE"), "APPLICATION_PASSWORD", own=True) as conn:
        say("yes" if default_of_the_role(conn) == "off" else "no")


def site(wait):
    """The site's server holds a session on the database. Its pod runs `migrate` and the other init containers before
    the server starts, so they have ended. A Job that only has to be on the pod's node starts as soon as the pod is
    scheduled, while they may still run. This Job's own sessions have another application name; the session must be
    ten seconds old, so that it is the server's and not that of an init container, which ends at once."""
    with session(environment("APPLICATION_ROLE"), "APPLICATION_PASSWORD", own=True) as conn:
        began = time.monotonic()
        while True:
            [count] = one(conn, """
                SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename = current_user
                AND pid <> pg_backend_pid() AND application_name = 'specpulse'
                AND backend_start <= clock_timestamp() - interval '10 seconds'""")
            waited = int(time.monotonic() - began)
            if count:
                say(f"check site: ok (its server holds {count} sessions, seen after {waited} s)")
                return
            if waited >= wait:
                break
            time.sleep(5)
    say(f"check site: FAILED (no session of the site's server in {wait} s)")
    raise Failed("the site's server has not signed in to the database: its pod is not up, or not on PostgreSQL")


def written():
    """The generation moves once in each transaction that writes. Counted from the record of the opening."""
    with session(environment("OWNER_ROLE"), "OWNER_PASSWORD") as conn:
        if not one(conn, "SELECT to_regclass('sp.state') IS NOT NULL")[0]:
            # Asked only where the database may have been opened. Without the product's record nothing can be counted:
            # this is another database, or one that was emptied or replaced. Never 0.
            raise Failed("the database has no record of the product: what was written is not known")
        opened, count = one(conn, """
            SELECT s.was_open, s.generation - (SELECT o.generation FROM sp.opening o) FROM sp.state s""")
    if opened and count is None:
        raise Failed("the record of the opening is gone: the count is not known")
    say(count if opened else 0)


# ---- the file, the image, two filters --------------------------------------------------------------------------------


def image():
    from specpulse import __version__
    from specpulse.store import fts_versions

    version, _ = fts_versions.running()
    listed = fts_versions.entry() is not None
    say(f"check image: {'ok' if listed else 'FAILED'} (specpulse {__version__}, SQLite {version}, "
        f"{'listed' if listed else 'not listed'} for the full-text index)")  # fmt: skip
    if not listed:
        raise Failed("full-text search on PostgreSQL would be refused with this SQLite")


def untouched(path):
    """`immutable`: no lock, and no -wal or -shm is made. What a -wal holds is not seen; `db export` reads the copy's all."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    return closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True))


def administrator(path):
    with untouched(path) as conn:
        [found] = conn.execute("SELECT count(*) FROM users WHERE role = 'admin'").fetchone()
    say(f"check administrator: {'ok' if found else 'FAILED'} ({found} in the file)")
    if not found:
        raise Failed("the pages would be read as an administrator, and the file has none")


def file(path):
    from specpulse.store.move import manifest

    with untouched(path) as conn:
        names = [name for (name,) in conn.execute("SELECT name FROM schema_migrations ORDER BY name")]
    named = manifest.fitting(names)
    say(f"check file: {'FAILED' if named is None else 'ok'} (newest migration {names[-1] if names else 'none'}, "
        f"{'not the' if named is None else 'the'} image's)")  # fmt: skip
    if named is None:
        raise Failed("the file's migrations are not those of this image")


def digest():
    found, size, lines = hashlib.sha256(), 0, 0
    while block := sys.stdin.buffer.read(1 << 20):
        found.update(block)
        size += len(block)
        lines += block.count(b"\n")
    say(f"{found.hexdigest()} bytes={size} lines={lines}")


def stopped(by=None):
    """`by`: stopped, and with this reason, which is how the stop that the move made is told from a later one."""
    seen = json.load(sys.stdin)
    said = seen["stopped"]
    if type(said) is not bool:
        raise Failed("the status has no answer")
    say("yes" if said and (by is None or seen.get("reason") == by) else "no")


# ---- the file's side, before anything is stopped ---------------------------------------------------------------------


def not_idle(seen):
    """What the product's `work status` shows that a move would cut off, or that would end it: kinds and counts, and no
    value. Empty for a file at rest. A quality job is no part of it, as it is none of the product's own `drained`."""
    found = []
    held = seen["lease"]
    if held is not None:
        found.append("the lease is held" + (", though stale" if held.get("stale") else ""))
    if seen["running_runs"]:
        found.append(f"running analyses: {len(seen['running_runs'])}")
    for name, what in (("run_requests", "analysis requests"), ("schedule_fires", "occurrences of the schedule"),
                       ("validation_requests", "validation requests")):  # fmt: skip
        if seen[name]:
            found.append(f"{what} that wait or have begun: {len(seen[name])}")
    for kind in sorted({blocker["kind"] for blocker in seen["blockers"]}):
        found.append({"triggers": "the triggers of the work switch are not intact",
                      "running": "a backfill is still running",
                      "stranded": "a backfill is marked running and no live lease names it",
                      "failed": "a backfill did not succeed and refuses every later run"}.get(kind, "a blocker of an unknown kind"))  # fmt: skip
    if not seen["triggers_intact"] and "triggers" not in {blocker["kind"] for blocker in seen["blockers"]}:
        found.append("the triggers of the work switch are not intact")
    return found


def as_it_stands(path):
    """What `specpulse work status` reads, by the same function, of a file that the command cannot open: beside a site
    whose connections are all closed the journal's files are gone, and a read-only mount can make none. All of the data
    is in the main file then. `immutable`: no lock, and no file is made."""
    from contextlib import closing

    from specpulse import work
    from specpulse.store import sqlite

    with closing(sqlite.connect_read_only(str(path), immutable=True)) as conn:
        return work.read_status(conn)


def idle(path, stands):
    if stands:
        seen = as_it_stands(path)
    else:
        with open(path, encoding="utf-8") as file:
            seen = json.load(file)
    if type(seen.get("stopped")) is not bool:
        raise Failed("the status has no answer")
    found = not_idle(seen)
    waiting = sum(seen["quality_jobs"].values())
    say(f"check idle: {'FAILED' if found else 'ok'} (work {'is stopped' if seen['stopped'] else 'goes on'}, "
        f"quality jobs that wait: {waiting}{''.join(f'; {one}' for one in found)})")  # fmt: skip
    if found:
        raise Failed("the file is not at rest: a move now would cut that off, or be refused by it")


def moment(text):
    from datetime import UTC, datetime

    return datetime.fromisoformat(text).astimezone(UTC) if text else datetime.now(UTC)


def occurrences(schedule, now):
    """The last time of `schedule` that is not after `now`, and the next one. Of cron's forms only the one of a weekly
    or a daily schedule is read: a minute, an hour, `* *`, and a day of the week or `*`. UTC, as Velero reads its own."""
    import re
    from datetime import timedelta

    found = re.fullmatch(r"([0-9]{1,2}) ([0-9]{1,2}) \* \* ([0-7]|\*)", schedule.strip())
    if not found or int(found[1]) > 59 or int(found[2]) > 23:
        raise Failed("the schedule is not of the form 'minute hour * * day-of-week'")
    last = now.replace(hour=int(found[2]), minute=int(found[1]), second=0, microsecond=0)
    if found[3] != "*":  # cron: 0 and 7 are Sunday; date.weekday: Monday is 0
        last -= timedelta(days=(now.weekday() - (int(found[3]) - 1) % 7) % 7)
    every = timedelta(days=1 if found[3] == "*" else 7)
    if last > now:
        last -= every
    return last, last + every


def weekly(schedule, before, after, now):
    """Refuses from `before` minutes ahead of a time of the schedule until `after` minutes past it. No Job of this set
    can ask Velero: whether that backup has completed is a gate line of the move's pull request, read by a person."""
    from datetime import timedelta

    now = moment(now)
    last, coming = occurrences(schedule, now)
    since, until = int((now - last).total_seconds() // 60), int((coming - now).total_seconds() // 60)
    passed = now >= last + timedelta(minutes=after) and now < coming - timedelta(minutes=before)
    say(f"check weekly: {'ok' if passed else 'FAILED'} (schedule '{schedule.strip()}' UTC: the last was {since} minutes ago, "
        f"at least {after} are asked; the next is in {until}, more than {before} are asked)")  # fmt: skip
    if not passed:
        raise Failed("too near the weekly backup of the cluster, which reads the site's volume")


def copies(directory):
    """The copies in `directory`, oldest first, each with the time in its name. Nothing else there is one."""
    import re
    from datetime import UTC, datetime
    from pathlib import Path

    found = []
    for path in Path(directory).iterdir():
        named = re.fullmatch(COPY, path.name)
        if named and path.is_file() and not path.is_symlink():
            found.append((datetime.strptime(named[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC), path))
    return sorted(found)


def hook_at_work(directory):
    from pathlib import Path

    return any(path.name.startswith(HOOK_PART) for path in Path(directory).iterdir())


def await_hook(directory, began, wait, *, clock=time.monotonic, sleep=time.sleep):
    """In the window this runs while Velero's hook writes its copy, in the site's pod. The hook is seen by its
    unfinished file, and has ended when that is gone: it was renamed, or it was the same as the newest copy and none was
    kept. A hook that was never seen counts only if a copy is newer than this run. Nothing is locked: this only looks."""
    until, seen = clock() + wait, False
    while True:
        working = hook_at_work(directory)
        if seen and not working:
            say("the backup that was at work has ended")
            return
        if working and not seen:
            seen = True
            say("a backup is at work in the site's pod: waiting for its copy")
        found = copies(directory)
        if not working and found and found[-1][0] >= began:
            return
        if clock() >= until:
            raise Failed(f"no backup was {'seen to end' if seen else 'seen at work'} in {wait} s, and no copy is newer "
                         "than this run")
        sleep(2)


def restore_point(directory, max_age, hook_wait, now):
    from pathlib import Path

    began = moment(now)
    if not Path(directory).is_dir():
        raise Failed("the directory of the site's own copies is not there")
    if hook_wait:
        await_hook(directory, began.replace(microsecond=0), hook_wait)
    found = copies(directory)
    if not found:
        raise Failed("the site's own backup has no copy: there is no restore point on the volume")
    made, newest = found[-1]
    age = max(0, int((moment(now) - made).total_seconds()))
    if age > max_age:
        say(f"check restore-point: FAILED ({newest.name} is {age} s old, and at most {max_age} are asked)")
        raise Failed("the newest copy of the site's own backup is too old")
    digest, size = hashlib.sha256(), 0
    with newest.open("rb") as file:
        while block := file.read(1 << 20):
            digest.update(block)
            size += len(block)
    if copies(directory)[-1:] != [(made, newest)]:
        raise Failed("a newer copy was made while this one was read: a new number of this Job reads that one")
    say(f"check restore-point: ok (the newest of {len(found)} copies, {age} s old)")
    say(f"RESTORE_POINT restore_point={newest.name} sha256={digest.hexdigest()} bytes={size}")


# ---- the pages -------------------------------------------------------------------------------------------------------


def settled(value):
    """The page's data without what every answer makes anew."""
    if isinstance(value, dict):
        return {key: "made anew" if key in MADE_ANEW and item is not None else settled(item) for key, item in value.items()}
    return [settled(item) for item in value] if isinstance(value, list) else value


def page_line(name, status, body):
    """The line of one page. The order of a list counts: the owner would see it."""
    if status == 200:
        body = json.dumps(settled(json.loads(body)), sort_keys=True, ensure_ascii=True).encode()
    return f"{name} {status} {hashlib.sha256(body).hexdigest()} bytes={len(body)}"


def pages(database, password_file, now):
    """Ask the site's own application, in this process and without a network, for the data of each page.

    First the page for signing in, which is an error with another key than the one that the stored secrets were made with.

    The session is that of the first administrator, signed with a secret that this process makes and forgets. The clock
    stands at `now`, so that "3 hours ago" is the same on both sides. Only GET is sent."""
    import asyncio
    import base64
    import secrets
    from contextlib import closing
    from datetime import datetime
    from pathlib import Path

    import httpx
    import itsdangerous

    os.environ["SPECPULSE_UI"] = "all"  # as the site's Deployment has it
    from specpulse import store
    from specpulse.secrets import SecretStore, secret_values
    from specpulse.web.app import create_app

    where = store.target(database, Path(password_file).absolute() if password_file else None,
                         tenant() if password_file else None)  # as the site names it: refused if the marker is another
    key, secret, moment = environment("SPECPULSE_SECRET_KEY"), secrets.token_bytes(32), datetime.fromisoformat(now)

    def opened(conn):
        return SecretStore.from_key_text(conn, key)

    with closing(store.connect_read_only(where)) as conn:
        user = conn.execute(
            "SELECT id, session_epoch FROM users WHERE id = (SELECT min(id) FROM users WHERE role = 'admin')"
        ).fetchone()
        if user is None:
            raise Failed("the database has no administrator, as whom the pages would be read")
        incarnation = store.login_incarnation(conn)
    # The same on both sides, whatever the backend: it goes into no page but by way of the session.
    held = {"user_id": user[0], "epoch": user[1], "incarnation": incarnation, "csrf": "0" * 32}
    cookie = itsdangerous.TimestampSigner(secret.hex()).sign(base64.b64encode(json.dumps(held).encode())).decode()
    known = secret_values(where, opened)
    app = create_app(where, opened, secret, protected_values=lambda: [*known(), key, secret.hex()], clock=lambda: moment)

    async def ask():
        async with app.router.lifespan_context(app):
            way = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=way, base_url="https://site.invalid", timeout=None) as client:
                login = (await client.get("/login")).status_code
                if login != 200:
                    raise Failed(f"the page for signing in answers {login}: is the key the site's own?")
                headers = {"cookie": f"specpulse_session={cookie}"}
                return [(name, await client.get(f"/api/v1/pages/{address}", headers=headers)) for name, address in PAGES]

    if hasattr(known, "prime"):
        known.prime()
    try:
        answers = asyncio.run(ask())
    finally:
        known.close()
    for name, answer in answers:
        say(page_line(name, answer.status_code, answer.content))
    wrong = [name for name, answer in answers
             if answer.status_code != 200 and (name in MUST_SHOW or answer.status_code != 404)]  # fmt: skip
    if wrong:
        raise Failed(f"no data of the pages {', '.join(wrong)}")


def main(argv):
    parser = argparse.ArgumentParser(prog="checks.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("image", "roles", "state", "written", "mark", "drop", "digest", "let-in"):
        sub.add_parser(name)
    sub.add_parser("stopped").add_argument("--by")
    sub.add_parser("site").add_argument("--wait", type=int, required=True)
    sub.add_parser("target").add_argument("who", choices=("beside-the-site", "alone"))
    sub.add_parser("writes").add_argument("how", choices=("refuse", "allow", "refused", "allowed"))
    sub.add_parser("file").add_argument("path")
    sub.add_parser("administrator").add_argument("path")
    asked = sub.add_parser("idle")
    asked.add_argument("path")
    asked.add_argument("--as-it-stands", action="store_true")
    asked = sub.add_parser("weekly")
    asked.add_argument("--schedule", required=True)
    asked.add_argument("--before", type=int, required=True)
    asked.add_argument("--after", type=int, required=True)
    asked.add_argument("--now")
    asked = sub.add_parser("restore-point")
    asked.add_argument("directory")
    asked.add_argument("--max-age", type=int, required=True)
    asked.add_argument("--hook-wait", type=int, default=0)
    asked.add_argument("--now")
    asked = sub.add_parser("pages")
    asked.add_argument("--db", required=True)
    asked.add_argument("--password-file")
    asked.add_argument("--now", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "target":
            target(args.who == "alone")
        elif args.command == "writes":
            writes(args.how)
        elif args.command == "site":
            site(args.wait)
        elif args.command == "stopped":
            stopped(args.by)
        elif args.command == "file":
            file(args.path)
        elif args.command == "administrator":
            administrator(args.path)
        elif args.command == "idle":
            idle(args.path, args.as_it_stands)
        elif args.command == "weekly":
            weekly(args.schedule, args.before, args.after, args.now)
        elif args.command == "restore-point":
            restore_point(args.directory, args.max_age, args.hook_wait, args.now)
        elif args.command == "pages":
            pages(args.db, args.password_file, args.now)
        else:
            {"image": image, "roles": roles, "state": state, "written": written, "mark": mark, "drop": drop,
             "digest": digest, "let-in": let_in}[args.command]()  # fmt: skip
    except Failed as error:
        print(f"error: {error}", file=sys.stderr, flush=True)
        return 1
    except Exception as error:  # noqa: BLE001 - a traceback or a database's words could hold a value of a row
        state_code = getattr(error, "sqlstate", None)
        print(f"error: {args.command}: {type(error).__name__}{f' {state_code}' if state_code else ''}", file=sys.stderr,
              flush=True)  # fmt: skip
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
