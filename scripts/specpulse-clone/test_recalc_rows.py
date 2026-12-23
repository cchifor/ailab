"""clone.py's hosted_writes on three synthetic databases (H the workspace, S the source copy, B the base): the workspace's
own Quality recalculation of run 32, pinned for the 2026-12-23 snapshot by the owner's decision (about 19:16Z), passes
only as exactly quality collection 41, run 32's quality job and collection 41's 35 results, and only for that snapshot.
Any other hosted write or deletion in those tables still refuses. Run in a python:3.12 container:
python -I -B test_recalc_rows.py <dir of clone.py>."""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import types

ROOT = tempfile.mkdtemp()
os.environ["CLONE_ROOT"] = ROOT
os.environ.pop("CLONE_FIRST_COUNTS", None)
sys.modules["specpulse"] = types.ModuleType("specpulse")
spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)
# the approved snapshot, written out here independently of clone.py
PIN = "6288fea4fc3014c13f4fa112a007db49239d4014c5948d9897ec1f3f2e822531"
OTHER = "0" * 64
OLD, NEW = "2026-12-10T08:00:00Z", "2026-12-23T19:06:20Z"
QT = ("quality_collections", "quality_jobs", "quality_results")
fails, n = 0, 0


def check(good, name, detail):
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", detail)


def make(colls, jobs, results):
    global n
    n += 1
    c = sqlite3.connect(os.path.join(ROOT, f"q{n}.db"))
    c.executescript("""
        create table runs (id integer primary key, status text, started_at text);
        create table quality_collections (id integer primary key, run_id integer, fingerprint text, calculated_at text);
        create table quality_jobs (run_id integer primary key, state text, attempts integer);
        create table quality_results (collection_id integer not null, feature_key text not null, summary text,
                                      primary key (collection_id, feature_key));
    """)
    c.executemany("insert into runs values (?, 'succeeded', ?)", [(i, OLD) for i in range(1, 36)])
    c.executemany("insert into quality_collections values (?, ?, ?, ?)", [(k,) + v for k, v in sorted(colls.items())])
    c.executemany("insert into quality_jobs values (?, ?, ?)", [(k,) + v for k, v in sorted(jobs.items())])
    c.executemany("insert into quality_results values (?, ?, ?)", [k + (v,) for k, v in sorted(results.items())])
    c.commit()
    return c


B_COLLS = {i: (i, f"fp{i}", OLD) for i in range(1, 41)}
B_JOBS = {i: ("done", 1) for i in range(1, 32)} | {32: ("queued", 0)}
B_RES = {(c, f"f{j}"): "b" for c in range(1, 41) for j in range(3)}
S_COLLS = B_COLLS | {i: (i - 9, f"src{i}", NEW) for i in range(41, 45)}  # the source's own collections 41-44
S_JOBS = {i: ("done", 1) for i in range(1, 36)}
S_RES = B_RES | {(c, f"f{j}"): "s" for c in range(41, 45) for j in range(40)}
H_COLLS = B_COLLS | {41: (32, "hosted", NEW)}  # the workspace's recalculation of run 32
H_JOBS = B_JOBS | {32: ("done", 2)}
H_RES = B_RES | {(41, f"f{j}"): "h" for j in range(35)}


def run(name, *, h_colls=None, h_jobs=None, h_res=None, snapshot=PIN, ok, has=()):
    S = make(S_COLLS, S_JOBS, S_RES)
    H = make(H_COLLS if h_colls is None else h_colls, H_JOBS if h_jobs is None else h_jobs, H_RES if h_res is None else h_res)
    B = make(B_COLLS, B_JOBS, B_RES)
    report, bad = clone.hosted_writes(H, S, B, snapshot)
    good = (not bad) if ok else (bool(bad) and all(any(x in b for b in bad) for x in has))
    check(good, name, f"bad {bad} | {[dict(report[t]) for t in QT]}")
    return report


check(clone.RECALC_SNAPSHOT == PIN, "the pin is the 2026-12-23 snapshot", clone.RECALC_SNAPSHOT[:12])
r = run("the recalculation exactly, for that snapshot: passes", ok=True)
check([r[t].get(clone.RECALC_LABEL, 0) for t in QT] == [1, 1, 35] and all(r[t]["hosted write"] == 0 for t in QT),
      "counted as pinned, not as hosted writes", [dict(r[t]) for t in QT])
run("another snapshot: refuses all three", snapshot=OTHER, ok=False,
    has=("quality_collections: 1", "quality_jobs: 1", "quality_results: 35"))
run("a 36th result in collection 41: refuses", h_res=H_RES | {(41, "f35"): "h"}, ok=False, has=("quality_results",))
run("34 in collection 41 and one hosted result in 40: refuses",
    h_res={k: v for k, v in H_RES.items() if k != (41, "f34")} | {(40, "f0"): "h"}, ok=False, has=("quality_results",))
run("another hosted collection (42): refuses", h_colls=H_COLLS | {42: (33, "hosted", NEW)}, ok=False,
    has=("quality_collections",))
run("run 31's job written instead of 32's: refuses", h_jobs=B_JOBS | {31: ("done", 5)}, ok=False, has=("quality_jobs",))
run("a hosted deletion in a pinned table: refuses",
    h_res={k: v for k, v in H_RES.items() if k != (5, "f0")}, ok=False, has=("quality_results",))
run("no recalculation at all: refuses (the exact set only, as for LATE_KEYS)", h_colls=B_COLLS, h_jobs=B_JOBS,
    h_res=B_RES, ok=False, has=("quality_collections", "quality_jobs", "quality_results"))
print()
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
