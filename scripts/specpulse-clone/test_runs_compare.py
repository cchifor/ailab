"""runs-compare.py on synthetic runs-collect.py files (standalone, snapshot, hosted).

Covered:
- On the hosted side, relations through clone.py's CLEARED tables have their per-run counts not compared:
  - through a table sanitize empties (SOURCE_ONLY but not CARRIED), the hosted total must be 0;
  - through a CARRIED table, the relation is listed only.
  The 2026-12-21 case passes: the source's run-31 seat park, dropped from the clone by design. A hosted park or lease
  fails.
- A relation missing on any side fails, cleared or not.
- The standalone's relations are all compared, cleared or not, and every other hosted difference fails: at either
  level, on either side of ">", and for tables whose names only look like cleared ones.
- The sets are read from the clone.py beside runs-compare.py:
  - stubs with other sets change what is skipped;
  - a missing clone.py, or an empty CLEARED, stops with a message;
  - no bytecode is left beside it.
- The run-id checks: a gap, and a LAST below 35 (2026-12-23; 32 before) or above the run count, fail.

usage: python3 -I test_runs_compare.py <dir holding runs-compare.py and clone.py>
"""
import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
DIR = os.path.abspath(sys.argv[1])
TMP = tempfile.mkdtemp()
fails = 0
n = 0


def check(good, name, detail):
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", detail)


# 0. the real clone.py's sets, which the cases below rely on: a change there names itself here
os.environ.pop("CLONE_ROOT", None)
_spec = importlib.util.spec_from_file_location("clone", os.path.join(DIR, "clone.py"))
clone = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(clone)
emptied = set(clone.SOURCE_ONLY) - set(clone.CARRIED)
check({"seat_parks", "run_lease"} <= emptied and "secrets" in clone.CLEARED and "secrets" not in emptied
      and "users" in clone.CARRIED and not {"requirements", "jobs", "agent_call_members"} & clone.CLEARED,
      "clone.py: seat_parks and run_lease emptied; secrets and users carried; the run tables not cleared",
      f"emptied {sorted(emptied)}")


def side(park=1, last=35):
    runs = {str(i): [i, "manual", "succeeded", f"2026-12-{10 + i % 9}T08:00:00Z", f"2026-12-{10 + i % 9}T09:00:00Z"]
            for i in range(1, last + 1)}
    return {"cols": ["id", "trigger", "status", "started_at", "finished_at"], "count": last, "runs": runs,
            "composite_fks_skipped": [],
            "children": {
                "requirements.run_id": {str(i): 1349 for i in range(1, last + 1)},
                "jobs.created_run": {"31": 1237, "32": 112},
                "seat_parks.run_id": {"31": park} if park else {},          # emptied (SOURCE_ONLY)
                "run_lease.run_id": {},                                     # emptied (SOURCE_ONLY)
                "park_notes.park_id>seat_parks.run_id": {"31": 3 * park} if park else {},  # emptied, right of ">"
                "users.run_id": {"30": 2},                                  # carried
                "secrets.job_id>jobs.created_run": {"31": 2},               # carried, left of ">"
                "agent_call_members.job_id>jobs.created_run": {"31": 10},
                "seat_parks_history.run_id": {"31": 1},                     # a lookalike name: compared
                "my_secrets.run_id": {"31": 1},                             # a lookalike name: compared
            }}


def hosted(**changes):
    """The clone as designed (no seat park), with the given relations replaced (None: removed)."""
    d = side(park=0)
    for k, v in changes.items():
        k = k.replace("__", ".").replace("_GT_", ">")
        if v is None:
            d["children"].pop(k)
        else:
            d["children"][k] = v
    return d


def run(name, live=None, snap=None, host=None, last="35", ok=True, has=(), lacks=(), where=DIR):
    global n
    n += 1
    paths = []
    for tag, d, default in (("live", live, side), ("snap", snap, side), ("host", host, hosted)):
        p = os.path.join(TMP, f"{n}-{tag}.json")
        with open(p, "w") as f:
            json.dump(d if d is not None else default(), f)
        paths.append(p)
    r = subprocess.run([sys.executable, "-I", os.path.join(where, "runs-compare.py"), *paths, last],
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    good = (r.returncode == 0) == ok and all(h in out for h in has) and not any(x in out for x in lacks)
    lines = out.splitlines()
    verdict = [line for line in lines if line.startswith("RUNS CHECK")] + [line for line in lines if line.startswith(
        "   ") and ("!=" in line or "missing" in line or "sanitize empties" in line or "unexpected" in line)]
    verdict = verdict or lines[-1:]
    check(good, name, f"exit {r.returncode} | " + " / ".join(v.strip() for v in verdict[:3]))
    return out


# 1. the clone as designed, and the 2026-12-21 case: no seat park on the hosted side, the snapshot's run-31 park
run("the clone without the snapshot's run-31 seat park", has=(
    "RUNS CHECK OK", "seat_parks.run_id: hosted 0 row(s), snapshot 1 row(s); must be 0 (emptied)",
    "park_notes.park_id>seat_parks.run_id: hosted 0 row(s), snapshot 3 row(s); must be 0 (emptied)"))
# 2. an emptied table holding rows on the hosted side fails, at either level
run("a hosted seat park", host=hosted(seat_parks__run_id={"31": 1}), ok=False,
    has=("hosted seat_parks.run_id: 1 row(s), through ['seat_parks'], which sanitize empties",))
run("a hosted run lease", host=hosted(run_lease__run_id={"32": 1}), ok=False,
    has=("hosted run_lease.run_id: 1 row(s), through ['run_lease']",))
run("a hosted second-level row through a park (right of '>')", host=hosted(park_notes__park_id_GT_seat_parks__run_id={
    "31": 2}), ok=False, has=("hosted park_notes.park_id>seat_parks.run_id: 2 row(s)",))
# 3. carried tables: listed, whatever the counts
run("a carried table's counts differ (users)", host=hosted(users__run_id={"30": 5, "31": 1}),
    has=("RUNS CHECK OK", "users.run_id: hosted 6 row(s), snapshot 2 row(s); listed (carried)"))
run("a carried table left of '>' differs (secrets)", host=hosted(secrets__job_id_GT_jobs__created_run={}),
    has=("RUNS CHECK OK", "secrets.job_id>jobs.created_run: hosted 0 row(s), snapshot 2 row(s); listed (carried)"))
# 4. the standalone is compared on cleared tables too
run("standalone without the seat park", live=side(park=0), ok=False,
    has=("live seat_parks.run_id run 31: 0 != snapshot 1",))
# 5. other hosted differences fail
run("hosted requirements of run 32 differ", host=hosted(requirements__run_id={
    **{str(i): 1349 for i in range(1, 36)}, "32": 1348}), ok=False, has=("hosted requirements.run_id run 32: 1348",))
run("hosted second-level relation outside the cleared tables differs",
    host=hosted(agent_call_members__job_id_GT_jobs__created_run={"31": 9}), ok=False,
    has=("hosted agent_call_members.job_id>jobs.created_run run 31: 9 != snapshot 10",))
run("a lookalike name, seat_parks_history, is compared", host=hosted(seat_parks_history__run_id={}), ok=False,
    has=("hosted seat_parks_history.run_id run 31: 0 != snapshot 1",), lacks=("seat_parks_history.run_id: hosted",))
run("a lookalike name, my_secrets, is compared", host=hosted(my_secrets__run_id={}), ok=False,
    has=("hosted my_secrets.run_id run 31: 0 != snapshot 1",))
# 6. a relation missing on one side fails, cleared or not
run("hosted lacks an emptied relation", host=hosted(run_lease__run_id=None), ok=False,
    has=("hosted child run_lease.run_id missing on one side",))
run("hosted lacks a carried relation", host=hosted(users__run_id=None), ok=False,
    has=("hosted child users.run_id missing on one side",))
run("hosted lacks a compared relation", host=hosted(jobs__created_run=None), ok=False,
    has=("hosted child jobs.created_run missing on one side",))
snap_short = side()
snap_short["children"].pop("seat_parks.run_id")
run("the snapshot lacks a relation the others have", snap=snap_short, ok=False,
    has=("live child seat_parks.run_id missing on one side", "hosted child seat_parks.run_id missing on one side"))


# 7. the sets come from the clone.py beside runs-compare.py
def tool_dir(name, clone_src):
    d = os.path.join(TMP, name)
    os.makedirs(d)
    shutil.copy(os.path.join(DIR, "runs-compare.py"), d)
    if clone_src is not None:
        with open(os.path.join(d, "clone.py"), "w") as f:
            f.write(clone_src)
    return d


stub = tool_dir("stub", 'SOURCE_ONLY = ("requirements",)\nCARRIED = ()\nCLEARED = set(SOURCE_ONLY) | set(CARRIED)\n')
with_park = side()  # under the stub, seat_parks is an ordinary table: the hosted side keeps the snapshot's park
with_park["children"]["requirements.run_id"] = {}
run("a stub clone.py: requirements emptied, hosted 0 passes", where=stub, host=with_park,
    has=("RUNS CHECK OK", "requirements.run_id: hosted 0 row(s)"))
run("a stub clone.py: the seat park is compared", where=stub, ok=False,
    has=("hosted seat_parks.run_id run 31: 0 != snapshot 1",))
carried = tool_dir("carried", 'SOURCE_ONLY = ()\nCARRIED = ("seat_parks",)\nCLEARED = set(SOURCE_ONLY) | set(CARRIED)\n')
run("a stub clone.py carrying seat_parks: a hosted park is listed", where=carried, host=hosted(seat_parks__run_id={
    "31": 4}), has=("RUNS CHECK OK", "seat_parks.run_id: hosted 4 row(s), snapshot 1 row(s); listed (carried)"))
empty = tool_dir("empty", "SOURCE_ONLY = ()\nCARRIED = ()\nCLEARED = set()\n")
run("an empty CLEARED stops", where=empty, ok=False, has=("CLEARED is not a non-empty set",), lacks=("RUNS CHECK",))
bare = tool_dir("bare", None)
run("no clone.py beside it", where=bare, ok=False, has=("clone.py not found",), lacks=("RUNS CHECK", "Traceback"))
left = [d for d in (stub, carried) if os.path.exists(os.path.join(d, "__pycache__"))]  # fresh dirs: only runs-compare ran
check(not left, "no __pycache__ left beside runs-compare.py", left or "none")
# 8. the run-id checks, unchanged
gap = hosted()
gap["runs"].pop("35")
gap["runs"]["36"] = [36, "manual", "succeeded", "x", "y"]
run("a gap on the hosted side (1-34 and 36)", host=gap, ok=False, has=("hosted run ids: missing ['35'], unexpected ['36']",))
run("LAST below 35", last="34", ok=False, has=("LAST 34 is below 35",))
run("LAST above the run count", last="36", ok=False, has=("run ids: missing ['36']",))
# 9. a hosted run row that differs still fails
host = hosted()
host["runs"]["31"] = copy.deepcopy(host["runs"]["31"])
host["runs"]["31"][2] = "partial"
run("a hosted run row differs", host=host, ok=False, has=("hosted run 31:",))

shutil.rmtree(TMP)
print("ALL PASS" if not fails else f"{fails} FAILED", f"({n} cases, {n + 2} checks)")
sys.exit(1 if fails else 0)
