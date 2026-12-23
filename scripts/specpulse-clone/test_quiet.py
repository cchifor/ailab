"""clone.py's gate (quiet, cmd_gate) and cmd_expect on synthetic databases: the queued jobs pinned in QUEUED_OK
(2026-12-20 20:12Z, "Copy run 32 as it is") pass, and nothing else open does; expect requires runs 1 to RUN_LAST and the
whole pinned queue. 2026-12-23: the production pins are empty (no open job) and run 35; they are checked first and
at the end, and the mechanism runs on the 12-20 pins, set here. Run in a python:3.12 container:
python -I test_quiet.py <dir of clone.py>."""
import contextlib
import importlib.util
import inspect
import io
import json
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
PROD = (clone.QUEUED_OK, clone.RUN_LAST)
assert PROD == ({}, 35), PROD  # 2026-12-23: no open job is copied; runs 1 to 35
clone.QUEUED_OK, clone.RUN_LAST = {31: 1237, 32: 112}, 32  # the 12-20 pins: the mechanism below
PIN = clone.QUEUED_OK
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
# the other open states still refuse beside the pinned set: exactly one problem, the expected one, the set accepted
for name, extra, quality, word in (
        ("a running run", "update runs set status = 'running' where id = 32;", (), "running runs"),
        ("a lease row", "insert into run_lease values (1);", (), "lease rows"),
        ("a pending run request", "insert into run_requests values ('pending');", (), "run_requests"),
        ("a started schedule fire", "insert into schedule_fires values ('started');", (), "schedule_fires"),
        ("an unsettled validation call", "insert into validation_calls values (0);", (), "unsettled validation calls"),
        ("an agent call in flight", "insert into agent_calls values ('sent', null);", (), "agent calls in flight"),
        ("a held token reservation", "insert into token_spend values ('held');", (), "token reservations"),
        ("an unfinished Quality job", None, [("queued", 0)], "unfinished quality jobs")):
    p = clone.quiet(clone.ro(db(pinned(), quality=quality, extra=extra)), integrity=False)
    check(len(p) == 1 and p[0].startswith(word) and p.kept == KEPT, name + " beside the pinned set",
          f"{list(p)} kept {p.kept}")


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
                       ("runs 1-32, one job short", db(pinned()[1:]), False),
                       ("runs 1-32, the queue plus an attempted queued job",
                        db(pinned() + [("queued", 32, None, 1, None, None)]), False),
                       ("runs 1-32, the queue plus a reserved job", db(pinned() + [("reserved", 32, 32, 1, 1, 0.1)]), False),
                       ("runs 1-32, the queue plus a NULL-state job", db(pinned() + [(None, 32, None, 0, None, None)]),
                        False)):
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
# the refusal names the counts and the runs (a run on the site reads differently from a wrong copy)
code, out = run(clone.cmd_expect, db(pinned()[1:]), "live")
check(code == 2 and "[(31, 1236), (32, 112)]" in out and "open 1348" in out and "runs 32" in out,
      "expect: the refusal gives the counts", out)

# require_queue, as postcheck runs it inside its own read transaction
for name, jobs, runs, ok in (("the pinned queue", pinned() + done, 32, True),
                             ("one job short", pinned()[1:], 32, False),
                             ("an extra open job", pinned() + [("deferred", 32, 32, 1, None, None)], 32, False),
                             ("a run started on the site and took one", pinned()[1:] + [("sent", 31, 33, 1, 1, 0.1)], 33,
                              False)):
    c = clone.ro(db(jobs, runs=runs))
    c.execute("begin")
    code, out = run(clone.require_queue, c)
    c.execute("commit")
    check((code == 0) == ok, "require_queue: " + name, out or "ok")

# require_paused: only the exact empty cron passes
for cron, ok in (("", True), ("0 4 * * 0", False), (None, False), (" ", False)):
    code, out = run(clone.require_paused, cron)
    check((code == 0) == ok, f"require_paused({cron!r})", out or "ok")

# target_state on a minimal offline workspace: a paused schedule passes, the weekly one refuses
WSD = os.path.join(ROOT, "data", "workspaces", clone.REALM)


def workspace(cron):
    os.makedirs(WSD, exist_ok=True)
    p = os.path.join(WSD, "app.db")
    os.path.exists(p) and os.remove(p)
    c = sqlite3.connect(p)
    c.executescript("""
        create table schema_migrations (name text);
        create table workspace_setup (id integer); create table workspace_connections (id integer);
        create table model_accounts (id integer); create table pending_route_removals (id integer);
        create table api_budget (limit_cents integer); create table token_budget (ceiling integer);
        create table users (id integer primary key, username text, password_hash blob, role text);
        create table secret_generation (id integer primary key, n integer);
        create table secrets (name text primary key); create table model_plugins (name text primary key);
        create table page_access (page text primary key, level text);
        create table settings (class text primary key, json text, updated_at text);
        create table mcp_config (id integer primary key, enabled integer);
        create table mcp_keys (selector text primary key); create table mcp_step_up (attempt text primary key);
        create table mcp_audit (operation text primary key); create table metric_publications (id integer primary key);
    """)
    c.executemany("insert into schema_migrations values (?)", [(m,) for m in MIGS])
    c.execute("insert into users (username, password_hash, role) values ('oidc-founder', x'', 'admin')")
    c.execute("insert into secret_generation values (1, 3)")
    c.execute("insert into mcp_config values (1, 0)")
    c.execute("insert into settings values ('judgement', '{}', 'now')")
    c.execute("insert into settings values ('operational', ?, 'now')",
              (json.dumps({"schedule_cron": cron, "contributors_visibility": "all"}),))
    c.commit()
    c.close()


for cron, ok in (("", True), ("0 4 * * 0", False)):
    workspace(cron)
    code, out = run(clone.target_state, {"oidc-founder"}, "oidc-founder")
    check((code == 0) == ok and (ok or "not paused" in out), f"target_state with cron {cron!r}", out or "ok")

# 2026-12-23: target_state refuses a workspace with Metrics MCP rows of its own in a table the refresh clears
for t, row in (("mcp_keys", "('k1')"), ("mcp_audit", "('op1')"), ("mcp_step_up", "('a1')"), ("metric_publications", "(1)")):
    workspace("")
    c = sqlite3.connect(os.path.join(WSD, "app.db"))
    c.execute(f"insert into {t} values {row}")
    c.commit()
    c.close()
    code, out = run(clone.target_state, {"oidc-founder"}, "oidc-founder")
    check(code == 2 and t in out, f"target_state refuses a workspace {t} row", out)
workspace("")
cols_rows = None
code, out = run(lambda: globals().__setitem__("cols_rows", clone.target_state({"oidc-founder"}, "oidc-founder")[-1]))
check(code == 0 and cols_rows["mcp_config"] == (["id", "enabled"], [(1, 0)]), "target_state carries the workspace's mcp_config",
      out or repr(cols_rows and cols_rows.get("mcp_config")))

# 2026-12-23 (review): the carried Metrics MCP policy must be one disabled row
for name, sql in (("enabled", "update mcp_config set enabled = 1"), ("a second row", "insert into mcp_config values (2, 0)"),
                  ("no row", "delete from mcp_config")):
    workspace("")
    c = sqlite3.connect(os.path.join(WSD, "app.db"))
    c.execute(sql)
    c.commit()
    c.close()
    code, out = run(clone.target_state, {"oidc-founder"}, "oidc-founder")
    check(code == 2 and "Metrics MCP policy" in out, f"target_state refuses a workspace mcp_config: {name}", out)
# the production class literals (both reviewers, #2639): what the refresh clears, carries and expects, as merged
check(clone.NEW_SINCE_BASE == {"quality_receipts", "quality_poll", "quality_defaults", "mcp_config", "mcp_keys",
                               "mcp_step_up", "mcp_audit", "metric_publications"}, "pin: NEW_SINCE_BASE", "literal")
check(clone.SOURCE_ONLY == ("secrets", "seat_parks", "run_lease", "scheduler_state", "workspace_connections",
                            "connection_audit", "model_accounts", "pending_route_removals", "mcp_keys", "mcp_step_up",
                            "mcp_audit", "metric_publications"), "pin: SOURCE_ONLY (mcp_keys before mcp_audit)", "literal")
check(clone.CARRIED == ("users", "secrets", "model_plugins", "page_access", "mcp_config"), "pin: CARRIED", "literal")
check(set(clone.TARGET_EMPTY) == {"workspace_setup", "workspace_connections", "model_accounts", "pending_route_removals",
                                  "mcp_keys", "mcp_step_up", "mcp_audit", "metric_publications"}, "pin: TARGET_EMPTY", "literal")
check("mcp_config" in clone.HOSTED_OWNED_OK and not {"mcp_keys", "mcp_audit", "mcp_step_up", "metric_publications"}
      & clone.HOSTED_OWNED_OK, "pin: HOSTED_OWNED_OK owns mcp_config only", "literal")
src_clone = open(clone.__file__, encoding="utf-8").read()
check('".pre-roll-20261223-80bb608e"' in src_clone and
      '"948b7053248fde44a74b1451d4f089b02bcc825b0653c2ab717911c2c4804bfd"' in src_clone, "pin: BASE and BASE_SHA256", "literal")

# the wiring: precheck, sanitize and install reach require_paused through target_state; postcheck calls both checks
src = {f: inspect.getsource(getattr(clone, f)) for f in ("target_state", "cmd_postcheck", "cmd_expect")}
for f, calls in (("target_state", ("require_paused(",)), ("cmd_postcheck", ("require_queue(c)", "require_paused(cron)")),
                 ("cmd_expect", ("require_queue(c)",))):
    check(all(x in src[f] for x in calls), f"{f} calls {', '.join(calls)}", "source")
# 2026-12-23, the production pins: no open job passes, any open job refuses; expect needs runs 1 to 35 and no open job
clone.QUEUED_OK, clone.RUN_LAST = PROD
q35 = [("queued", 35, None, 0, None, None)]
for name, jobs, ok in (("no open job", done, True), ("one queued job of run 35", done + q35, False),
                       ("the 12-20 queue", pinned({31: 1237, 32: 112}), False),
                       ("one sent job", done + [("sent", 35, 35, 1, None, None)], False)):
    p = clone.quiet(clone.ro(db(jobs, runs=35)), integrity=True)
    check((not p) == ok and p.kept == 0, "production pin, quiet: " + name, f"{list(p) or 'quiet'} kept {p.kept}")
for name, path, ok in (("runs 1-35, no open job", db(done, runs=35), True), ("runs 1-34", db(done, runs=34), False),
                       ("runs 1-36", db(done, runs=36), False),
                       ("runs 1-35, one queued job", db(done + q35, runs=35), False)):
    code, out = run(clone.cmd_expect, path, "live")
    check((code == 0) == ok, "production pin, expect: " + name, out)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
