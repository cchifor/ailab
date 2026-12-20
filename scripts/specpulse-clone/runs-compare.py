# k container: compare the per-run facts of the standalone (live), the snapshot (staged.db) and the installed hosted
# workspace. The owner's check (2026-12-18 ~15:53Z): the new runs present with the same trigger, status, started_at and
# finished_at, the run count, and every run's dependent row counts equal to the standalone's at the snapshot.
# usage: python3 -I runs-compare.py live.json staged.json hosted.json LAST [FIRST_NEW]
#   LAST: the snapshot's last run id; every side must hold exactly runs 1..LAST. FIRST_NEW (default 30, the first run
#   after the 2026-12-18 refresh): the runs printed in detail are FIRST_NEW..LAST. 2026-12-18 ran it with 29 and 24.
import json
import sys

live, snap, host = (json.load(open(p)) for p in sys.argv[1:4])
LAST = int(sys.argv[4])
FIRST_NEW = int(sys.argv[5]) if len(sys.argv) > 5 else 30
1 <= FIRST_NEW <= LAST or sys.exit("FIRST_NEW must be within 1..LAST")
# 2026-12-20: the standalone held 32 runs before the copy, so a smaller LAST is a typo, not a run (codex r1)
MIN_LAST = 32
LAST >= MIN_LAST or sys.exit(f"LAST {LAST} is below {MIN_LAST}, the standalone's run count before this refresh")
bad = []
RUNS = [str(i) for i in range(FIRST_NEW, LAST + 1)]
WANT = {str(i) for i in range(1, LAST + 1)}
for name, d in (("standalone", live), ("snapshot", snap), ("hosted", host)):
    ids = set(d["runs"])
    if ids != WANT:
        bad.append(f"{name} run ids: missing {sorted(WANT - ids, key=int)}, unexpected {sorted(ids - WANT, key=int)}")
if host["count"] != LAST:
    bad.append(f"hosted run count {host['count']}")
if snap["count"] != LAST or live["count"] != LAST:
    bad.append(f"standalone/snapshot run count {live['count']}/{snap['count']}")
for name, d in (("live", live), ("hosted", host)):
    if d["cols"] != snap["cols"]:
        bad.append(f"{name} runs columns {d['cols']} != snapshot {snap['cols']}")
    for rid in sorted(set(snap["runs"]) | set(d["runs"]), key=int):
        if d["runs"].get(rid) != snap["runs"].get(rid):
            bad.append(f"{name} run {rid}: {d['runs'].get(rid)} != snapshot {snap['runs'].get(rid)}")
keys = sorted(set(snap["children"]) | set(host["children"]) | set(live["children"]))
for name, d in (("live", live), ("hosted", host)):
    for k in keys:
        a, b = d["children"].get(k), snap["children"].get(k)
        if a is None or b is None:
            bad.append(f"{name} child {k} missing on one side")
            continue
        for rid in sorted(set(a) | set(b), key=lambda x: (len(x), x)):
            if a.get(rid, 0) != b.get(rid, 0):
                bad.append(f"{name} {k} run {rid}: {a.get(rid, 0)} != snapshot {b.get(rid, 0)}")
print(f"child relations compared: {len(keys)}; composite FKs skipped: {snap['composite_fks_skipped']}")
print("cols:", " | ".join(snap["cols"]))
for rid in RUNS:
    r = host["runs"].get(rid)
    nonzero = {k: host["children"][k].get(rid, 0) for k in keys if host["children"].get(k, {}).get(rid, 0)}
    print("run", " | ".join(str(x) for x in (r or ["MISSING"])))
    print("   ", ", ".join(f"{k}={v}" for k, v in nonzero.items()))
if "queue" in host:
    print("hosted queue/schedule:", json.dumps(host["queue"]))
print("RUNS CHECK", f"OK: runs 1-{LAST} identical (rows and every child count) on standalone, snapshot and hosted" if not bad
      else f"FAILED ({len(bad)})")
for b in bad[:40]:
    print("  ", b)
sys.exit(1 if bad else 0)
