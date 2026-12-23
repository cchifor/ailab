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

# 2026-12-23: the production window, checked here; the mechanism below runs on the 12-20 window, set here (its
# timestamps are written against it).
check_window = (clone.WINDOW_FROM, clone.BASE_TAKEN) == ("2026-12-20T22:36:00", "2026-12-23T15:58:33")
clone.WINDOW_FROM, clone.BASE_TAKEN = "2026-12-18T15:20:00", "2026-12-18T18:59:27"
# The approved values, written out here independently of clone.py: a substitution there fails the first checks.
PIN = "aded7da712aaf6872359a4274be19e9e8b1d7480143696a504669c55014bffd3"
OTHER = "0" * 64
REPO = "kartrainc/kartra-ai"
FIVE = sorted((REPO, i) for i in (50308544414, 50309536025, 50314726940, 50318847779, 50318849038))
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


# 0. clone.py pins exactly the approved table, digest and keys
check(check_window, "clone.py's window is the 12-23 one (12-20 snapshot to the 12-23 base)", "literal")
check(clone.LATE_SNAPSHOT == PIN and clone.LATE_TABLE == "ci_runs" and clone.LATE_KEYS == frozenset(FIVE),
      "clone.py pins the approved table, digest and five keys", f"{clone.LATE_TABLE} {clone.LATE_SNAPSHOT[:12]}")
# 1. the exact five, for the pinned snapshot: pass, and counted under their own name
report, _ = run("the exact five, pinned snapshot", ok=True)
check(report["ci_runs"]["old source row missing, pinned (collected later)"] == 5
      and report["ci_runs"]["old source row missing"] == 0, "the five are reported as pinned", dict(report["ci_runs"]))
# 2. a sixth old key, a substituted key, a missing approved key, none of them: refuse
sixth = {(REPO, 50310000001): ("completed", LATE_C, LATE_U)}
run("a sixth old key beside the five", s_runs=BASE_RUNS | LATE | sixth | LATER, ok=False,
    has=("not exactly the 5 pinned for this snapshot (5 pinned, 1 other)", "ci_runs: 6"))
subst = {k: v for k, v in LATE.items() if k != FIVE[0]} | sixth
run("one of the five substituted", s_runs=BASE_RUNS | subst | LATER, ok=False,
    has=("(4 pinned, 1 other)", "ci_runs: 5"))
four = {k: v for k, v in LATE.items() if k != FIVE[-1]}
run("one of the five missing (four)", s_runs=BASE_RUNS | four | LATER, ok=False, has=("(4 pinned, 0 other)", "ci_runs: 4"))
run("none of the five, pinned snapshot", s_runs=BASE_RUNS | LATER, ok=False, has=("(0 pinned, 0 other)",))
wrong_repo = {("cchifor/other", k[1]): v for k, v in LATE.items()}
run("the five ids under another repository", s_runs=BASE_RUNS | wrong_repo | LATER, ok=False,
    has=("(0 pinned, 5 other)", "ci_runs: 5"))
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


# 7. FIRST_COUNTS and FIRST_CI_RUN_IDS: B must hold the first clone's number of ci_runs AND exactly its ids. The real ids
# are in the 12-18 record, not here, so the mechanism runs on synthetic ids with the fingerprint pointed at them; the
# production values are checked against literals first.
def counts_db(ids):
    global n
    n += 1
    c = sqlite3.connect(os.path.join(ROOT, f"f{n}.db"))
    for t, k in (("runs", 29), ("requirements", 18198), ("ci_cases", 806797)):
        c.execute(f"create table {t} (id integer primary key)")
        c.execute(f"with recursive s(i) as (select 1 union all select i + 1 from s where i < {k}) "
                  f"insert into {t} select i from s")
    c.execute("create table ci_runs (repository text, ci_run_id integer, primary key (repository, ci_run_id))")
    c.executemany("insert into ci_runs values (?, ?)", [(REPO, i) for i in ids])
    c.commit()
    return c


# 2026-12-23: the production values (the 12-20 install), then the mechanism on the 12-20 run's values, set here
check(clone.FIRST_COUNTS == {"runs": 32, "requirements": 22245, "ci_cases": 1190207, "ci_runs": 1538},
      "FIRST_COUNTS pins the 12-20 install (ci_runs 1538)", clone.FIRST_COUNTS)
check(clone.FIRST_CI_RUN_IDS == "dad1885f9747600ea5b2250876ecf7abd6b02ff65952b115a9999f23ce5d09b2",
      "FIRST_CI_RUN_IDS is the 12-20 snapshot's fingerprint", clone.FIRST_CI_RUN_IDS[:12])
clone.FIRST_COUNTS = {"runs": 29, "requirements": 18198, "ci_cases": 806797, "ci_runs": 1311}
first = list(range(50000000000, 50000000000 + 1311))
synthetic = clone.ci_run_ids_digest(counts_db(first))
check(synthetic == clone.hashlib.sha256("\n".join(map(str, sorted(first))).encode()).hexdigest(),
      "the fingerprint is sha256 of the sorted decimal ids, one per line", synthetic[:12])
clone.FIRST_CI_RUN_IDS = synthetic
swapped = first[:-1] + [50400000000]  # one id deleted and another inserted: the same count
for name, ids, ok in (("the first clone's ids", first, True), ("one short", first[:-1], False),
                      ("one over", first + [50400000001], False), ("one id swapped, same count", swapped, False)):
    try:
        clone.first_counts(counts_db(ids))
        got = "passes"
    except clone.Refuse as e:
        got = f"refuses: {e}"
    check(got.startswith("passes") == ok, f"first_counts with ci_runs {name}", got[:90])


# the fingerprint's order is numeric (shuffled, mixed-width ids), and a non-integer id refuses
def ids_db(ids):
    c = sqlite3.connect(":memory:")
    c.execute("create table ci_runs (repository text, ci_run_id integer, primary key (repository, ci_run_id))")
    c.executemany("insert into ci_runs values (?, ?)", [(REPO, i) for i in ids])
    return c


mixed = [50000000000, 9, 100, 2, 10]
numeric = clone.hashlib.sha256(b"2\n9\n10\n100\n50000000000").hexdigest()
lexical = clone.hashlib.sha256(b"10\n100\n2\n50000000000\n9").hexdigest()
got = clone.ci_run_ids_digest(ids_db(mixed))
check(got == numeric != lexical, "the fingerprint sorts shuffled, mixed-width ids numerically", got[:12])
for bad_id in ("x1", None, 1.5):  # integer affinity keeps these as text, NULL and real
    try:
        clone.ci_run_ids_digest(ids_db([1, bad_id]))
        got = "passes"
    except clone.Refuse as e:
        got = f"refuses: {e}"
    except Exception as e:  # noqa: BLE001
        got = f"error {type(e).__name__}"
    check(got.startswith("refuses"), f"a ci_run_id of {bad_id!r} refuses", got)

# sanitize's open_base runs first_counts on precheck's base.db too: a base without the first clone's ids refuses there
for name, ids, ok in (("the first clone's ids", first, True), ("one id swapped", swapped, False)):
    st = os.path.join(ROOT, "data", f".clone-20261220T00000{int(ok)}Z")
    os.makedirs(st, mode=0o700)
    os.chmod(st, 0o700)
    counts_db(ids).close()
    os.rename(os.path.join(ROOT, f"f{n}.db"), os.path.join(st, "base.db"))
    with open(os.path.join(st, "base.sha256"), "w") as f:
        f.write(clone.sha256(os.path.join(st, "base.db")))
    try:
        clone.open_base(clone.Path(st)).close()
        got = "passes"
    except clone.Refuse as e:
        got = f"refuses: {e}"
    check(got.startswith("passes") == ok, f"open_base with {name}", got[:90])

# 8. the digest that reaches check_writes is verified first: precheck and sanitize refuse a staged copy whose bytes are
# not `want`, before anything else runs (check_writes is never reached); with the right digest they pass that check and
# go on (stopped at their next step, registry_members). Then the wiring: both hand that same `want` to check_writes.
class Reached(Exception):
    pass


calls = []
check_writes_src = inspect.getsource(clone.check_writes)
clone.check_writes = lambda *a: calls.append(a)


def next_step():
    raise Reached


clone.registry_members = next_step
stage = os.path.join(ROOT, "data", ".clone-20261220T223600Z")
os.makedirs(stage, mode=0o700)
os.chmod(stage, 0o700)
staged = os.path.join(stage, "staged.db")
with open(staged, "wb") as f:
    f.write(b"synthetic staged bytes")
right = clone.sha256(staged)
for f, args in (("cmd_precheck", (stage,)),
                ("cmd_sanitize", (staged, os.path.join(stage, "sanitized.db"), os.path.join(stage, "manifest.json")))):
    for want, expect in ((PIN, "refuse"), (right, "reached")):
        try:
            getattr(clone, f)(*args, want)
            got = "returned"
        except clone.Refuse as e:
            got = "refuse" if "digest is not the snapshot's" in str(e) else f"refuse: {e}"
        except Reached:
            got = "reached"
        check(got == expect and not calls, f"{f} with {'a wrong' if expect == 'refuse' else 'the right'} digest",
              f"{got}; check_writes calls {len(calls)}")
for f in ("cmd_precheck", "cmd_sanitize"):
    check("check_writes(t, c, b, want)" in inspect.getsource(getattr(clone, f)), f"{f} passes want", "source")
check("hosted_writes(H, S, B, snapshot)" in check_writes_src, "check_writes passes snapshot", "source")
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
