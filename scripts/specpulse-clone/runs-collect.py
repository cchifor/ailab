# Read-only, inside a SpecPulse container: per-run facts as JSON on stdout. Names, ids, states, times and counts only.
# usage: python - live|immutable PATH [queue] < runs-collect.py   (run.sh collect runs it through BOOT)
# stdout: the JSON; stderr: one line, sha256 of the stdout bytes
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

(len(sys.argv) == 3 or len(sys.argv) == 4 and sys.argv[3] == "queue") or sys.exit("REFUSE usage: live|immutable PATH [queue]")
mode, path = sys.argv[1], sys.argv[2]
if mode == "live":
    from specpulse.db import connect_read_only
    db = connect_read_only(Path(path))
elif mode == "immutable":  # a file nothing writes (staged.db)
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
else:  # 2026-12-23: a changed mode must not fall back to immutable, which ignores a running database's WAL
    sys.exit(f"REFUSE mode {mode!r}: live or immutable")
db.execute("begin")
q = lambda s, *a: db.execute(s, a).fetchall()
cols = [r[1] for r in q("pragma table_info(runs)")]
want = [c for c in ("id", "trigger", "status", "started_at", "finished_at") if c in cols]
runs = {str(r[0]): list(r) for r in q(f"select {','.join(want)} from runs order by id")}
tables = [r[0] for r in q("select name from sqlite_master where type = 'table' and name not like 'sqlite_%' order by 1")]


def pk(t):
    p = [r[1] for r in q(f'pragma table_info("{t}")') if r[5]]
    return p[0] if len(p) == 1 else None


fks, composite = {}, []
for t in tables:
    by_id = {}
    for r in q(f'pragma foreign_key_list("{t}")'):
        by_id.setdefault(r[0], []).append((r[2], r[3], r[4]))
    for parts in by_id.values():
        if len(parts) > 1:
            composite.append(f"{t}->{parts[0][0]}")
            continue
        ref, frm, to = parts[0]
        fks.setdefault(t, []).append((ref, frm, to or pk(ref)))
direct = sorted({(t, frm) for t, lst in fks.items() for ref, frm, _ in lst if ref == "runs" and t != "runs"})
covered = {t for t, _ in direct}
# a run_id-like column without a declared foreign key still makes a child
for t in tables:
    if t == "runs" or t in covered:
        continue
    for r in q(f'pragma table_info("{t}")'):
        if r[1] == "run_id" or r[1].endswith("_run_id"):
            direct.append((t, r[1]))
children = {}
for t, c in direct:
    children[f"{t}.{c}"] = {str(k): n for k, n in q(f'select "{c}", count(*) from "{t}" where "{c}" is not null group by 1')}
for t, c in direct:
    for g, lst in fks.items():
        for ref, gfrm, to in lst:
            if ref == t and g != t and to:
                children[f"{g}.{gfrm}>{t}.{c}"] = {str(k): n for k, n in q(
                    f'select p."{c}", count(*) from "{g}" g join "{t}" p on g."{gfrm}" = p."{to}" '
                    f'where p."{c}" is not null group by 1')}
out = {"cols": want, "count": q("select count(*) from runs")[0][0], "runs": runs, "children": children,
       "composite_fks_skipped": composite}
if len(sys.argv) > 3 and sys.argv[3] == "queue":
    n = lambda s, *a: q(s, *a)[0][0]
    terminal = ("done", "failed", "superseded", "cancelled", "lost")
    st = q("select cron, since from scheduler_state where id = 1")
    op = json.loads(q("select json from settings where class = 'operational'")[0][0])
    fires = q("select max(rowid), count(*) from schedule_fires")[0]
    last = q("select * from schedule_fires order by rowid desc limit 1")
    fcols = [r[1] for r in q("pragma table_info(schedule_fires)")]
    out["schedule_fires_cols"] = fcols
    out["queue"] = {
        "schedule_cron": op.get("schedule_cron"), "scheduler_state": list(st[0]) if st else None,
        "schedule_fires": list(fires),
        "last_fire": {k: (v if isinstance(v, (int, float)) or v is None else str(v)[:40]) for k, v in zip(fcols, last[0])} if last else None,
        "running_runs": n("select count(*) from runs where status = 'running'"),
        "lease": n("select count(*) from run_lease"),
        "requests_open": {t: n(f"select count(*) from {t} where state in ('pending', 'started')")
                          for t in ("run_requests", "validation_requests", "insight_requests", "test_review_requests")},
        "jobs_open": n(f"select count(*) from jobs where state not in ({','.join('?' * len(terminal))})", *terminal),
        "agent_calls_in_flight": n("select count(*) from agent_calls where state in ('prepared', 'sent')"),
        "token_held": n("select count(*) from token_spend where state = 'held'"),
        "page_access": [list(r) for r in q("select page, mode from page_access order by page")],
    }
db.execute("commit")
text = json.dumps(out) + "\n"
sys.stdout.write(text)
# 2026-12-23: the sha256 of exactly these bytes, computed where they were collected (run.sh collect records it)
sys.stderr.write("sha256 " + hashlib.sha256(text.encode()).hexdigest() + "\n")
