"""clone.py's gate (quiet, cmd_gate) and cmd_expect on synthetic databases: the queued jobs pinned in QUEUED_OK
(2026-12-20 20:12Z, "Copy run 32 as it is") pass, and nothing else open does; expect requires runs 1 to RUN_LAST and the
whole pinned queue. Run in a python:3.12 container: python -I test_quiet.py <dir of clone.py>."""
import contextlib
import importlib.util
import io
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
assert PIN == {31: 1237, 32: 112} and clone.RUN_LAST == 32, (PIN, clone.RUN_LAST)
KEPT = sum(PIN.values())
n = 0


def db(jobs, quality=(), extra=None, runs=32):
    """jobs: (state, created_run, dispatched_run, attempts, reservation_tokens, reserved_usd) rows. Returns the path."""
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
        create table agent_calls (state text, error_class text);
        create table token_spend (state text);
        create table quality_jobs (state text, attempts integer);
        create table schema_migrations (name text);
    """)
    c.executemany("insert into schema_migrations values (?)", [(m,) for m in MIGS])
    c.executemany("insert into runs (id, status) values (?, ?)", [(i, "succeeded") for i in range(1, runs + 1)])
    c.executemany("insert into jobs (state, created_run, dispatched_run, attempts, reservation_tokens, reserved_usd)"
                  " values (?, ?, ?, ?, ?, ?)", jobs)
    c.executemany("insert into quality_jobs values (?, ?)", quality)
    extra and c.executescript(extra)
    c.commit()
    c.close()
    return p


def pinned(split=PIN):
    return [("queued", r, None, 0, None, None) for r, k in split.items() for _ in range(k)]


fails = 0


def check(good, name, detail):
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", detail)


done = [("done", 29, 29, 1, None, None)] * 50 + [("failed", 31, 31, 1, None, None)] * 10
cases = [  # (name, jobs, passes, kept)
    ("the pinned queued jobs, with terminal history", pinned() + done, True, KEPT),
    ("no open job at all", done, True, 0),
    ("one queued job too many (run 32)", pinned() + [("queued", 32, None, 0, None, None)], False, 0),
    ("one queued job too few (run 31)", pinned()[1:], False, 0),
    ("the same total, split 1238/111", pinned({31: 1238, 32: 111}), False, 0),
    ("a queued job of another run (33)", pinned() + [("queued", 33, None, 0, None, None)], False, 0),
    ("only run 31's share", [j for j in pinned() if j[1] == 31], False, 0),
    ("one pinned job dispatched", [("queued", 31, 31, 0, None, None)] + pinned()[1:], False, 0),
    ("one pinned job attempted", [("queued", 31, None, 1, None, None)] + pinned()[1:], False, 0),
    ("one pinned job reserved (tokens)", [("queued", 31, None, 0, 100, None)] + pinned()[1:], False, 0),
    ("one pinned job reserved (usd)", [("queued", 31, None, 0, None, 0.5)] + pinned()[1:], False, 0),
    ("a pinned job without a run", [("queued", None, None, 0, None, None)] + pinned()[1:], False, 0),
    ("the pinned set plus one attempted queued job", pinned() + [("queued", 32, None, 1, None, None)], False, KEPT),
    ("the pinned set plus one reserved", pinned() + [("reserved", 32, 32, 1, 100, 0.5)], False, KEPT),
    ("the pinned set plus one sent", pinned() + [("sent", 32, 32, 1, None, None)], False, KEPT),
    ("the pinned set plus one deferred", pinned() + [("deferred", 32, 32, 1, None, None)], False, KEPT),
    ("the pinned set plus one received", pinned() + [("received", 32, 32, 1, None, None)], False, KEPT),
    ("the pinned set plus one NULL state", pinned() + [(None, 32, None, 0, None, None)], False, KEPT),
]
for name, jobs, ok, kept in cases:
    p = clone.quiet(clone.ro(db(jobs)), integrity=True)
    check((not p) == ok and p.kept == kept, name, f"{list(p) or 'quiet'} kept {p.kept}")
# the other open states still refuse beside the pinned set
for name, extra in (("a running run", "update runs set status = 'running' where id = 32;"),
                    ("a lease row", "insert into run_lease values (1);"),
                    ("a pending run request", "insert into run_requests values ('pending');"),
                    ("a started schedule fire", "insert into schedule_fires values ('started');"),
                    ("an unsettled validation call", "insert into validation_calls values (0);"),
                    ("an agent call in flight", "insert into agent_calls values ('sent', null);"),
                    ("a held token reservation", "insert into token_spend values ('held');")):
    p = clone.quiet(clone.ro(db(pinned(), extra=extra)), integrity=False)
    check(bool(p), name + " beside the pinned set", list(p))
p = clone.quiet(clone.ro(db(pinned(), quality=[("queued", 0)])), integrity=False)
check(bool(p), "an unfinished Quality job beside the pinned set", list(p))


def run(fn, *args):
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            fn(*args)
        except SystemExit as e:
            code = e.code
        except clone.Refuse as e:
            print("REFUSE:", e)
            code = 2
    return code, out.getvalue().strip()


# cmd_gate prints the count quiet() accepted, not the pin
for name, jobs, want in (("pinned", pinned() + done, f"queued jobs kept as pinned: {KEPT})"),
                         ("empty", done, "queued jobs kept as pinned: 0)")):
    code, out = run(clone.cmd_gate, db(jobs), "live")
    check(code == 0 and out.endswith(want), f"gate message, {name} queue", out)
code, out = run(clone.cmd_gate, db(pinned()[1:]), "live")
check(code == 3 and out.startswith("BUSY:"), "gate refuses a partial queue", out)
# cmd_expect: run 32's state only
for name, path, ok in (("runs 1-32 and the pinned queue", db(pinned() + done), True),
                       ("runs 1-32 and the pinned queue (file)", db(pinned() + done), True),
                       ("runs 1-33, queue intact", db(pinned(), runs=33), False),
                       ("runs 1-31", db(pinned(), runs=31), False),
                       ("runs 1-32, the queue drained", db(done), False),
                       ("runs 1-32, one job short", db(pinned()[1:]), False)):
    mode = "file" if "(file)" in name else "live"
    code, out = run(clone.cmd_expect, path, mode)
    check((code == 0) == ok, "expect: " + name, out)
c = sqlite3.connect(db(pinned()))
c.execute("delete from runs where id = 7")
c.execute("insert into runs (id, status) values (33, 'succeeded')")
c.commit()
c.close()
code, out = run(clone.cmd_expect, os.path.join(ROOT, f"q{n}.db"), "live")
check(code == 2, "expect: 32 runs with a gap (7 missing, 33 present)", out)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
