"""Restore verifier for the hosted SpecPulse SQLite volumes. Run with `python -I` as uid 10001, umask 077, BEFORE any app.

Two roles. `describe_db(path)` runs at BACKUP time on a DISPOSABLE COPY (never on the source) and returns the baseline
facts. `verify(roots, baseline)` runs in the drill on the restored volumes. Output is a list of (check name, passed): no
row, path or database error text ever leaves this module. stdlib only.
"""
import hashlib
import os
import pathlib
import re
import sqlite3
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import inventory  # noqa: E402

FOUNDER_SQL = ("SELECT 1 FROM customers c LEFT JOIN members m ON m.customer=c.id "
               "GROUP BY c.id HAVING coalesce(sum(m.founder),0)<>1")
PROVISIONED_SQL = ("SELECT DISTINCT c.id FROM customers c JOIN members m ON m.customer=c.id "
                   "WHERE m.stage='ready' ORDER BY c.id")
WORKSPACE_RE = re.compile(r"^sp-[0-9a-f]{32}$")
IDENTITY = "control/identity.db"


def _open(path):
    return sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=rw", uri=True)


def describe_db(path):
    """Baseline facts of one database: migrations, schema hash, per-table counts. Opens `path` read-write (WAL recovery),
    so it is only ever called on a disposable copy that carries its journals."""
    conn = _open(path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        sql = [r[0] or "" for r in conn.execute("SELECT sql FROM sqlite_master ORDER BY type, name")]
        counts = {t: conn.execute('SELECT count(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0] for t in tables}
        migrations = None
        if "schema_migrations" in tables:
            migrations = sorted(r[0] for r in conn.execute("SELECT name FROM schema_migrations"))
        return {"migrations": migrations, "schema": hashlib.sha256("\n".join(sql).encode()).hexdigest(),
                "counts": counts}
    finally:
        conn.close()


def provisioned(conn):
    """Customers whose workspace must exist: a member at stage `ready` (workspace creation precedes it). A reserved-only customer legitimately has none, and the
    empty deployment has no customers at all."""
    return [r[0] for r in conn.execute(PROVISIONED_SQL)]


def _label(dbs, key):
    """Workspace ids are customer identifiers: a check name carries an ordinal, never the id."""
    if key == IDENTITY:
        return "identity"
    return "workspace#%d" % sorted(k for k in dbs if k != IDENTITY).index(key)


def _db_path(roots, key):
    volume, _, rel = key.partition("/")
    return os.path.join(roots[volume], rel)


def verify(roots, baseline):
    """roots: {"control": dir, "customers": dir}; baseline["dbs"]: {key: describe_db() facts} (the registry enumerates
    the expected databases, so a missing workspace cannot drop out of the loop)."""
    results = []

    def check(name, ok):
        results.append((name, bool(ok)))

    dbs = baseline["dbs"]
    expected = ["customers/workspaces/%s/app.db" % c for c in baseline.get("expected_workspaces", [])]
    check("expected-registry", IDENTITY in dbs and "expected_workspaces" in baseline)
    check("expected-workspaces-in-baseline", all(k in dbs for k in expected))
    # Present workspace databases the baseline did not know are a failure too.
    present = set()
    ws_root = os.path.join(roots["customers"], "workspaces")
    if os.path.isdir(ws_root) and not os.path.islink(ws_root):
        for d in os.listdir(ws_root):
            if os.path.exists(os.path.join(ws_root, d, "app.db")) or os.path.islink(os.path.join(ws_root, d, "app.db")):
                present.add("customers/workspaces/%s/app.db" % d)
    check("no-unexpected-workspace", present <= set(dbs))

    alias_ok = True
    for volume in roots:
        keys = [k for k in dbs if k.startswith(volume + "/")]
        rel = [k.split("/", 1)[1] for k in keys]
        if inventory.alias_violations(roots[volume], rel):
            alias_ok = False
    check("expected-workspaces-present",
          all(os.path.lexists(_db_path(roots, k)) for k in expected))
    check("db-and-sidecars-regular-unaliased", alias_ok)
    sizes_ok = alias_ok and all(os.path.getsize(_db_path(roots, k)) > 0 for k in dbs)
    check("databases-non-empty", sizes_ok)
    if not (alias_ok and sizes_ok):
        return results  # nothing is opened when a precondition failed

    opened = {}
    for key in sorted(dbs):
        path = _db_path(roots, key)
        try:
            conn = _open(path)
            ok = conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            fk = conn.execute("PRAGMA foreign_key_check").fetchall() == []
            conn.close()
            check("integrity:" + _label(dbs, key), ok)
            check("foreign-keys:" + _label(dbs, key), fk)
            now = describe_db(path)
            check("schema-and-contents:" + _label(dbs, key), now == dbs[key])
            opened[key] = now
        except Exception:  # noqa: BLE001 - the text of a database error never leaves
            check("open:" + _label(dbs, key), False)
    if IDENTITY not in opened:
        return results

    path = _db_path(roots, IDENTITY)
    try:
        conn = _open(path)
        customers = {r[0] for r in conn.execute("SELECT id FROM customers")}
        check("one-founder-per-customer", conn.execute(FOUNDER_SQL).fetchall() == [])
        now_expected = ["customers/workspaces/%s/app.db" % c for c in provisioned(conn)]
        check("registry-matches-baseline", now_expected == expected)
        check("provisioned-workspaces-present", all(k in present for k in now_expected))
        check("workspaces-match-customers",
              all(WORKSPACE_RE.match(k.split("/")[2]) and k.split("/")[2] in customers
                  for k in present))
        before = {t: n for t, n in opened[IDENTITY]["counts"].items() if t != "tickets"}
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM tickets")
        conn.execute("COMMIT")
        conn.close()
        conn = _open(path)
        left = conn.execute("SELECT count(*) FROM tickets").fetchone()[0]
        after = {t: conn.execute('SELECT count(*) FROM "%s"' % t).fetchone()[0] for t in before}
        conn.close()
        check("tickets-invalidated", left == 0)
        check("unrelated-rows-kept", after == before)
    except Exception:  # noqa: BLE001
        check("identity-checks", False)
    return results


def main(argv):
    import json
    roots = {"control": argv[1], "customers": argv[2]}
    baseline = json.load(sys.stdin)
    results = verify(roots, baseline)
    for name, ok in results:
        print("%s %s" % ("PASS" if ok else "FAIL", name))
    return 0 if results and all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
