"""clone.py's gate (quiet) on synthetic databases: the queued jobs pinned in QUEUED_OK (2026-12-20 20:12Z, "Copy run 32
as it is") pass, and nothing else open does. Run in a python:3.12 container: python -I test_quiet.py <dir of clone.py>."""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import types

ROOT = tempfile.mkdtemp()
os.environ["CLONE_ROOT"] = ROOT
sys.modules["specpulse"] = types.ModuleType("specpulse")
spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)
MIGS = ["0001_init", "0030_repository_quality"]
clone.image_migrations = lambda: MIGS
PIN = clone.QUEUED_OK
assert PIN == {31: 1237, 32: 112}, PIN
n = 0


def db(jobs, quality=(), extra=None):
    """jobs: (state, created_run, dispatched_run, attempts, reservation_tokens, reserved_usd) rows."""
    global n
    n += 1
    p = os.path.join(ROOT, f"q{n}.db")
    c = sqlite3.connect(p)
    c.executescript("""
        create table runs (id integer primary key, status text);
        create table run_lease (id integer);
        create table run_requests (state text); create table validation_requests (state text);
        create table insight_requests (state text); create table test_review_requests (state text);
        create table schedule_fires (state text);
        create table jobs (id integer primary key, state text, created_run integer, dispatched_run integer,
                           attempts integer, reservation_tokens integer, reserved_usd real);
        create table validation_calls (settled integer);
        create table agent_calls (state text);
        create table token_spend (state text);
        create table quality_jobs (state text, attempts integer);
        create table schema_migrations (name text);
    """)
    c.executemany("insert into schema_migrations values (?)", [(m,) for m in MIGS])
    c.executemany("insert into runs (status) values (?)", [("succeeded",)] * 32)
    c.executemany("insert into jobs (state, created_run, dispatched_run, attempts, reservation_tokens, reserved_usd)"
                  " values (?, ?, ?, ?, ?, ?)", jobs)
    c.executemany("insert into quality_jobs values (?, ?)", quality)
    extra and c.executescript(extra)
    c.commit()
    c.close()
    return clone.ro(p)


def pinned():
    return [("queued", r, None, 0, None, None) for r, k in PIN.items() for _ in range(k)]


done = [("done", 29, 29, 1, None, None)] * 50 + [("failed", 31, 31, 1, None, None)] * 10
cases = [
    ("the pinned queued jobs, with terminal history", pinned() + done, True),
    ("no open job at all", done, True),
    ("one queued job too many (run 32)", pinned() + [("queued", 32, None, 0, None, None)], False),
    ("one queued job too few (run 31)", pinned()[1:], False),
    ("a queued job of another run (33)", pinned() + [("queued", 33, None, 0, None, None)], False),
    ("only run 31's share", [j for j in pinned() if j[1] == 31], False),
    ("one pinned job dispatched", [("queued", 31, 31, 0, None, None)] + pinned()[1:], False),
    ("one pinned job attempted", [("queued", 31, None, 1, None, None)] + pinned()[1:], False),
    ("one pinned job reserved (tokens)", [("queued", 31, None, 0, 100, None)] + pinned()[1:], False),
    ("one pinned job reserved (usd)", [("queued", 31, None, 0, None, 0.5)] + pinned()[1:], False),
    ("the pinned set plus one reserved", pinned() + [("reserved", 32, 32, 1, 100, 0.5)], False),
    ("the pinned set plus one deferred", pinned() + [("deferred", 32, 32, 1, None, None)], False),
    ("the pinned set plus one received", pinned() + [("received", 32, 32, 1, None, None)], False),
    ("a pinned job without a run", [("queued", None, None, 0, None, None)] + pinned()[1:], False),
]
fails = 0
for name, jobs, ok in cases:
    p = clone.quiet(db(jobs), integrity=True)
    good = (not p) == ok
    fails += not good
    print("PASS" if good else "FAIL", name, "|", p or "quiet")
# the other open states still refuse beside the pinned set
for name, extra in (("a running run", "update runs set status = 'running' where id = 32;"),
                    ("a lease row", "insert into run_lease values (1);"),
                    ("an agent call in flight", "insert into agent_calls values ('sent');"),
                    ("a held token reservation", "insert into token_spend values ('held');")):
    p = clone.quiet(db(pinned(), extra=extra), integrity=False)
    fails += not p
    print("PASS" if p else "FAIL", name, "beside the pinned set |", p)
p = clone.quiet(db(pinned(), quality=[("queued", 0)]), integrity=False)
fails += not p
print("PASS" if p else "FAIL", "an unfinished Quality job beside the pinned set |", p)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
