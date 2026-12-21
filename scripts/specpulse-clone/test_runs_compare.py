"""runs-compare.py on synthetic runs-collect.py files (standalone, snapshot, hosted).

Covered:
- The hosted side's relations through clone.py's CLEARED tables are listed, not compared. The 2026-12-21 case: the
  source's run-31 seat park, dropped from the clone by design, passes.
- The standalone's relations are all compared, cleared or not.
- Every other hosted difference still fails, including a relation that is missing on one side.
- The set is read from the clone.py beside runs-compare.py: a stub with another CLEARED changes what is skipped, and a
  missing clone.py fails.
- The run-id checks are unchanged: a gap, and a LAST below 32 or above the run count, fail.

usage: python3 -I test_runs_compare.py <dir holding runs-compare.py and clone.py>
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile

DIR = os.path.abspath(sys.argv[1])
TMP = tempfile.mkdtemp()
fails = 0
n = 0


def check(good, name, detail):
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", detail)


def side(last=32):
    runs = {str(i): [i, "manual", "succeeded", f"2026-12-{10 + i % 9}T08:00:00Z", f"2026-12-{10 + i % 9}T09:00:00Z"]
            for i in range(1, last + 1)}
    return {"cols": ["id", "trigger", "status", "started_at", "finished_at"], "count": last, "runs": runs,
            "composite_fks_skipped": [],
            "children": {
                "requirements.run_id": {str(i): 1349 for i in range(1, last + 1)},
                "jobs.created_run": {"31": 1237, "32": 112},
                "seat_parks.run_id": {"31": 1},                        # cleared (SOURCE_ONLY)
                "run_lease.run_id": {},                                # cleared (SOURCE_ONLY)
                "agent_call_members.job_id>jobs.created_run": {"31": 10},
                "secrets.job_id>jobs.created_run": {"31": 2},          # second level, through a cleared table
            }}


def run(name, live=None, snap=None, host=None, last="32", ok=True, has=(), lacks=(), where=DIR):
    global n
    n += 1
    paths = []
    for tag, d in (("live", live), ("snap", snap), ("host", host)):
        p = os.path.join(TMP, f"{n}-{tag}.json")
        with open(p, "w") as f:
            json.dump(d if d is not None else side(), f)
        paths.append(p)
    r = subprocess.run([sys.executable, "-I", os.path.join(where, "runs-compare.py"), *paths, last],
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    good = (r.returncode == 0) == ok and all(h in out for h in has) and not any(x in out for x in lacks)
    verdict = [line for line in out.splitlines() if "RUNS CHECK" in line or line.startswith("   ") or "Error" in line]
    check(good, name, f"exit {r.returncode} | " + " / ".join(v.strip() for v in verdict[:4]))
    return out


def with_children(**changes):
    d = side()
    for k, v in changes.items():
        k = k.replace("__", ".").replace("_GT_", ">")
        if v is None:
            d["children"].pop(k)
        else:
            d["children"][k] = v
    return d


# 1. equal everywhere, the park included
run("all three equal", has=("RUNS CHECK OK", "seat_parks.run_id: hosted 1 row(s), snapshot 1"))
# 2. the 2026-12-21 case: the clone has no seat park, the snapshot has run 31's
run("hosted without the run-31 seat park (cleared)", host=with_children(seat_parks__run_id={}),
    has=("RUNS CHECK OK", "seat_parks.run_id: hosted 0 row(s), snapshot 1"))
# 3. the standalone is still compared on cleared tables
run("standalone without the seat park", live=with_children(seat_parks__run_id={}), ok=False,
    has=("live seat_parks.run_id run 31: 0 != snapshot 1",))
# 4. any other hosted difference still fails
run("hosted requirements of run 32 differ", host=with_children(requirements__run_id={
    **{str(i): 1349 for i in range(1, 32)}, "32": 1348}), ok=False, has=("hosted requirements.run_id run 32: 1348",))
# 5. second level: through a cleared table is listed; otherwise compared
run("hosted second-level relation through a cleared table differs",
    host=with_children(secrets__job_id_GT_jobs__created_run={}),
    has=("RUNS CHECK OK", "secrets.job_id>jobs.created_run: hosted 0 row(s), snapshot 2"))
run("hosted second-level relation outside the cleared tables differs",
    host=with_children(agent_call_members__job_id_GT_jobs__created_run={"31": 9}), ok=False,
    has=("hosted agent_call_members.job_id>jobs.created_run run 31: 9 != snapshot 10",))
# 6. a relation missing on the hosted side: listed when cleared, a failure otherwise
run("hosted lacks a cleared relation", host=with_children(run_lease__run_id=None),
    has=("RUNS CHECK OK", "run_lease.run_id: hosted absent, snapshot 0 row(s)"))
run("hosted lacks a compared relation", host=with_children(jobs__created_run=None), ok=False,
    has=("hosted child jobs.created_run missing on one side",))
# 7. the set comes from the clone.py beside runs-compare.py
stub = os.path.join(TMP, "stub")
os.makedirs(stub)
shutil.copy(os.path.join(DIR, "runs-compare.py"), stub)
with open(os.path.join(stub, "clone.py"), "w") as f:
    f.write('CLEARED = {"requirements"}\n')
run("a stub clone.py's CLEARED: requirements skipped", where=stub, host=with_children(requirements__run_id={}),
    has=("RUNS CHECK OK", "requirements.run_id: hosted 0 row(s)"))
run("a stub clone.py's CLEARED: the seat park compared", where=stub, host=with_children(seat_parks__run_id={}),
    ok=False, has=("hosted seat_parks.run_id run 31: 0 != snapshot 1",))
bare = os.path.join(TMP, "bare")
os.makedirs(bare)
shutil.copy(os.path.join(DIR, "runs-compare.py"), bare)
run("no clone.py beside it", where=bare, ok=False, has=("FileNotFoundError",), lacks=("RUNS CHECK OK",))
# 8. the run-id checks, unchanged
gap = side()
for d in (gap,):
    d["runs"].pop("32")
    d["runs"]["33"] = [33, "manual", "succeeded", "x", "y"]
run("a gap on the hosted side (1-31 and 33)", host=gap, ok=False, has=("hosted run ids: missing ['32'], unexpected ['33']",))
run("LAST below 32", last="31", ok=False, has=("LAST 31 is below 32",))
run("LAST above the run count", last="33", ok=False, has=("run ids: missing ['33']",))
# 9. a hosted run row that differs still fails
host = side()
host["runs"]["31"] = copy.deepcopy(host["runs"]["31"])
host["runs"]["31"][2] = "partial"
run("a hosted run row differs", host=host, ok=False, has=("hosted run 31:",))

shutil.rmtree(TMP)
print("ALL PASS" if not fails else f"{fails} FAILED", f"({n} cases)")
sys.exit(1 if fails else 0)
