"""clone.py's hosted_writes and first_counts on three synthetic databases (H the workspace, S the source copy, B the base),
with ci_runs' composite key and non-zero data. Covered: the five ci_runs rows pinned in LATE_KEYS for the 2026-12-20
snapshot pass only as exactly those five and only for that snapshot, and every other hosted write, deletion, window
write or ambiguous old row still refuses; FIRST_COUNTS pins the first clone's ci_runs. Run in a python:3.12 container:
python -I test_late_rows.py <dir of clone.py>."""
import importlib.util
import inspect
import os
import sqlite3
import sys
import tempfile
import types

ROOT = tempfile.mkdtemp()
os.environ["CLONE_ROOT"] = ROOT
os.environ.pop("CLONE_FIRST_COUNTS", None)  # the pinned FIRST_COUNTS, not the rehearsal's
sys.modules["specpulse"] = types.ModuleType("specpulse")
spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)

PIN = clone.LATE_SNAPSHOT
OTHER = "0" * 64
REPO = "kartrainc/kartra-ai"
FIVE = sorted(clone.LATE_KEYS)
OLD = "2026-12-10T08:00:00Z"        # before WINDOW_FROM: an "old" row
LATE_C, LATE_U = "2026-12-18T14:00:00Z", "2026-12-18T15:10:00Z"  # created and finished before 12-18 15:20Z
IN_WINDOW = "2026-12-18T16:30:00Z"  # WINDOW_FROM..BASE_TAKEN: a hosted window write
NEW = "2026-12-19T09:00:00Z"        # after BASE_TAKEN: the source's own later rows
n = 0
fails = 0


def check(good, name, detail):
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", detail)


def make(ci_runs, ci_cases):
    """ci_runs: {(repository, ci_run_id): (status, created_at, updated_at)}; ci_cases: {id: (name, created_at)}."""
    global n
    n += 1
    c = sqlite3.connect(os.path.join(ROOT, f"d{n}.db"))
    c.executescript("""
        create table runs (id integer primary key, status text, started_at text);
        create table ci_runs (repository text not null, ci_run_id integer not null, status text, created_at text,
                              updated_at text, primary key (repository, ci_run_id));
        create table ci_cases (id integer primary key, name text, created_at text);
    """)
    c.executemany("insert into runs values (?, 'succeeded', ?)", [(i, OLD) for i in (1, 2, 3)])
    c.executemany("insert into ci_runs values (?, ?, ?, ?, ?)", [k + v for k, v in sorted(ci_runs.items())])
    c.executemany("insert into ci_cases values (?, ?, ?)", [(k,) + v for k, v in sorted(ci_cases.items())])
    c.commit()
    return c


# the shared history: 40 old ci_runs and 30 old ci_cases in all three
BASE_RUNS = {(REPO, 50200000000 + i): ("completed", OLD, OLD) for i in range(40)}
BASE_CASES = {i: (f"case {i}", OLD) for i in range(1, 31)}
LATE = {k: ("completed", LATE_C, LATE_U) for k in FIVE}
LATER = {(REPO, 50400000000 + i): ("completed", NEW, NEW) for i in range(7)}  # new, not "old": never ambiguous


def run(name, *, s_runs=None, h_runs=None, b_runs=None, s_cases=None, snapshot=PIN, ok, has=None):
    """Builds H, S and B, runs hosted_writes, and checks that it passes (no refusal) or refuses naming `has`."""
    S = make(BASE_RUNS | LATE | LATER if s_runs is None else s_runs, BASE_CASES if s_cases is None else s_cases)
    H = make(BASE_RUNS if h_runs is None else h_runs, BASE_CASES)
    B = make(BASE_RUNS if b_runs is None else b_runs, BASE_CASES)
    report, bad = clone.hosted_writes(H, S, B, snapshot)
    good = (not bad) if ok else (bool(bad) and all(any(x in b for b in bad) for x in (has or ())))
    check(good, name, f"bad {bad} | ci_runs {dict(report['ci_runs'])}")
    return report, bad


# 1. the exact five, for the pinned snapshot: pass, and counted under their own name
report, _ = run("the exact five, pinned snapshot", ok=True)
check(report["ci_runs"]["old source row missing, pinned (collected later)"] == 5
      and report["ci_runs"]["old source row missing"] == 0, "the five are reported as pinned", dict(report["ci_runs"]))
# 2. a sixth old key, a substituted key, a missing approved key, none of them: refuse
sixth = {(REPO, 50310000001): ("completed", LATE_C, LATE_U)}
run("a sixth old key beside the five", s_runs=BASE_RUNS | LATE | sixth | LATER, ok=False, has=("ci_runs",))
subst = {k: v for k, v in LATE.items() if k != FIVE[0]} | sixth
run("one of the five substituted", s_runs=BASE_RUNS | subst | LATER, ok=False, has=("ci_runs",))
four = {k: v for k, v in LATE.items() if k != FIVE[-1]}
run("one of the five missing (four)", s_runs=BASE_RUNS | four | LATER, ok=False, has=("ci_runs",))
run("none of the five, pinned snapshot", s_runs=BASE_RUNS | LATER, ok=False, has=("not exactly",))
wrong_repo = {("cchifor/other", k[1]): v for k, v in LATE.items()}
run("the five ids under another repository", s_runs=BASE_RUNS | wrong_repo | LATER, ok=False, has=("ci_runs",))
# 3. another snapshot digest: the pin does not apply
run("the exact five, another snapshot", snapshot=OTHER, ok=False, has=("ci_runs: 5",))
run("the exact five, no snapshot", snapshot=None, ok=False, has=("ci_runs: 5",))
# 4. hosted deletion, hosted edit and hosted window write in ci_runs still refuse beside the five
gone = dict(BASE_RUNS)
del gone[(REPO, 50200000003)]
run("a hosted deletion beside the five", h_runs=gone, ok=False, has=("ci_runs: 1",))
edited = dict(BASE_RUNS)
edited[(REPO, 50200000004)] = ("failed", OLD, OLD)
run("a hosted edit beside the five", h_runs=edited, ok=False, has=("ci_runs: 1",))
k5 = (REPO, 50200000005)
win = dict(BASE_RUNS)
win[k5] = ("completed", OLD, IN_WINDOW)                     # the workspace wrote it in the window, B holds it
moved = BASE_RUNS | LATE | LATER
moved[k5] = ("completed", OLD, NEW)                         # and the source moved on
run("a hosted window write beside the five", s_runs=moved, h_runs=win, b_runs=win, ok=False, has=("ci_runs: 1",))
# 5. an ambiguous old source row in another protected table still refuses, with the five passing
run("an old source row missing in ci_cases", s_cases=BASE_CASES | {99: ("case 99", OLD)}, ok=False,
    has=("ci_cases: 1",))
# 6. the source's own later rows and moved rows stay as before
moved_only = BASE_RUNS | LATE | LATER
moved_only[(REPO, 50200000006)] = ("completed", OLD, NEW)
run("a source-moved row beside the five", s_runs=moved_only, ok=True)


# 7. FIRST_COUNTS: the first clone's ci_runs, pinned; B one short (or one over) refuses
def counts_db(ci_runs):
    global n
    n += 1
    c = sqlite3.connect(os.path.join(ROOT, f"f{n}.db"))
    for t, k in (("runs", 29), ("requirements", 18198), ("ci_cases", 806797), ("ci_runs", ci_runs)):
        c.execute(f"create table {t} (id integer primary key)")
        c.execute(f"with recursive s(i) as (select 1 union all select i + 1 from s where i < {k}) "
                  f"insert into {t} select i from s")
    c.commit()
    return c


check(clone.FIRST_COUNTS == {"runs": 29, "requirements": 18198, "ci_cases": 806797, "ci_runs": 1311},
      "FIRST_COUNTS pins ci_runs 1311", clone.FIRST_COUNTS)
for k, ok in ((1311, True), (1310, False), (1312, False)):
    try:
        clone.first_counts(counts_db(k))
        got = True
    except clone.Refuse:
        got = False
    check(got == ok, f"first_counts with ci_runs {k}", "passes" if got else "refuses")

# 8. the wiring: precheck and sanitize pass the verified snapshot digest
for f in ("cmd_precheck", "cmd_sanitize"):
    check("check_writes(t, c, b, want)" in inspect.getsource(getattr(clone, f)), f"{f} passes want", "source")
check("hosted_writes(H, S, B, snapshot)" in inspect.getsource(clone.check_writes), "check_writes passes snapshot",
      "source")
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
