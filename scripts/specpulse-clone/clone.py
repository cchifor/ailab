"""Clone the standalone specpulse.chifor.me database into the hosted kartra.com workspace
(plans/2026-12-14-specpulse-standalone-clone-plan.md; record docs/runbooks/specpulse-standalone-clone-20261214.md).

2026-12-18, the REFRESH (plans/2026-12-18-specpulse-kartra-refresh-plan.md): the workspace already holds the first
clone and its own hosted state. The clone replaces the data again; the hosted state is checked (hosted_writes, a
three-way comparison with BASE) and carried: the users, the stored secrets, the plugin and page settings, the judgement
settings row, and the operational schedule and contributor visibility. The first run's executed copy is commit 476d64a1.

2026-12-20, the second refresh (plans/2026-12-20-specpulse-kartra-refresh-delta.md): the base is the 12-18 refresh's
result, as the workspace's restore point from 2026-12-18 18:59Z keeps it. That file is never opened in place (it has
an empty -wal and a -shm beside it): it is pinned by digest and byte-copied into the stage, and only the copy is opened.
At 20:12Z the owner chose to copy run 32 as it is: its queued assessment jobs are copied queued (QUEUED_OK).

2026-12-23, the third refresh (plans/2026-12-23-specpulse-kartra-refresh-runs-35.md), with the release to 80bb608e
(migrations 0031 to 0035: Quality receipts and defaults, Metrics MCP): the base is the workspace's restore point from
2026-12-23 15:58Z, taken before that release. The source's Metrics MCP state (service and personal keys, step-up
attempts, audit, publications) is never copied; the workspace's own mcp_config row is carried. The source has no open
job, so nothing is copied queued (QUEUED_OK is empty).

One file, fed on stdin:  kubectl exec -i <pod> -- python - <command> [args...] < clone.py
Every command fails closed (nonzero exit) and prints only counts, digests, booleans, table and route names, and exception
TYPES. Never row contents, repository names, settings values or secret values.

Stage directory /data/.clone-<STAMP> (0700, owned by the app user) holds, over its life:
  staged.db      the transferred snapshot, never modified (digest = d0)
  work.db        a byte copy of staged.db, transformed in place, deleted after sanitize
  sanitized.db   VACUUM INTO of work.db: the clone; replaced into the workspace by install
  manifest.json  sanitize's record: clone digest, counts, workspace baseline digest, user rows digest
  smoke-ok       the clone digest that smoke rendered successfully
  before/app.db  install's copy of the workspace's original database (digest in before/digest)
  state.json     install/rollback phase
"""
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
import zlib
from collections import Counter
from pathlib import Path

os.umask(0o077)
REALM = "sp-1c3d4381c297bf3674e8a2b798ff3e5c"
DOMAIN = "kartra.com"
# CLONE_ROOT exists for the synthetic rehearsal only; production runs with the default "/".
ROOT = Path(os.environ.get("CLONE_ROOT", "/"))
DATA = ROOT / "data"
WS = DATA / "workspaces" / REALM
REGISTRY = ROOT / "control" / "identity.db"
KEY_DIRS = (ROOT / "run/specpulse/keys", ROOT / "mnt/github-token")
STAMP = r"20\d{6}T\d{6}Z"
SNAP_RE = re.compile(re.escape(str(DATA)) + rf"/\.clone-{STAMP}\.db")
STAGE_RE = re.compile(re.escape(str(DATA)) + rf"/\.clone-{STAMP}")
# The refresh's three-way base. 2026-12-23: the workspace's restore point from before its 80bb608e roll (taken
# 15:53:57Z to 15:58:33Z, schema 0030; ailab #2636; sha256 948b7053...). The 12-20 refresh's clone came up at 12-21
# 01:00Z, so B holds the hosted's writes since then: a row there that carries a timestamp after that refresh's
# snapshot (STAMP 20261220T223600Z) is counted as the hosted's (WINDOW_FROM..BASE_TAKEN). Read-only at 16:0xZ, B was
# compared table by table (row count and an order-independent digest of every row) with that refresh's own snapshot
# (/data/.clone-20261220T223600Z/staged.db, digest aded7da7..., the recorded one): 95 tables identical; the 11 that
# differ are the ones that refresh cleared or carried, or the workspace owns (connection_audit, model_accounts,
# model_plugins, page_access, scheduler_state, seat_parks, secret_generation, secrets, settings, users,
# workspace_connections). The file has an empty -wal and a -shm beside it (the restore point's own integrity check
# opened it), so it is never opened here: BASE_SHA256 pins its bytes, and make_base byte-copies it into the stage
# (stage/base.db) and migrates the COPY to this image's schema, so all three compare over the same columns.
# (2026-12-20: .pre-roll-20261218-ca70b60e, e0f7e739..., window 2026-12-18T15:20:00..2026-12-18T18:59:27.
#  2026-12-18: .pre-roll-20261215-8f9983e2, window 2026-12-14T21:51:30..2026-12-15T07:29:00.)
BASE = DATA / ".pre-roll-20261223-80bb608e" / f"{REALM}.db"
BASE_SHA256 = os.environ.get("CLONE_BASE_SHA256") if os.environ.get("CLONE_ROOT") else \
    "948b7053248fde44a74b1451d4f089b02bcc825b0653c2ab717911c2c4804bfd"
WINDOW_FROM = "2026-12-20T22:36:00"
BASE_TAKEN = "2026-12-23T15:58:33"
# The previous refresh as installed: BASE must still hold these counts, so nothing was added to or removed from them in
# the window. CLONE_FIRST_COUNTS is for the rehearsal only.
# 2026-12-23: the 12-20 refresh as installed (record docs/runbooks/specpulse-kartra-refresh-20261220.md: sanitize and
# postcheck, 32 runs, 22,245 requirements, 1,190,207 CI cases). ci_runs: 1,538, and FIRST_CI_RUN_IDS their fingerprint,
# both read from that refresh's snapshot (staged.db, digest aded7da7..., verified before the read). sanitize changes no
# row count outside CLEARED, and ci_runs is not in it, so the installed clone held exactly the snapshot's ci_runs. They
# are never taken from B (B gave the same 1,538 ids on 12-23, as a cross-check only).
# The 2026-12-20 values, kept for the record: runs 29, requirements 18198, ci_cases 806797, ci_runs 1311, ids 9516a097....
# ci_runs (added 2026-12-20, with LATE_KEYS below): 1,311 rows, from the 12-18 refresh's runs check of the installed
# workspace (runs-collect.py at 16:22:39Z; the record's "runs check 16:22:40Z OK"). Before it, postcheck had matched
# the workspace's counts to sanitize's manifest, for every table except users and scheduler_state. The count is never
# taken from B. A count shows cardinality only, not membership. FIRST_CI_RUN_IDS shows membership.
FIRST_COUNTS = json.loads(os.environ["CLONE_FIRST_COUNTS"]) if os.environ.get("CLONE_ROOT") and os.environ.get(
    "CLONE_FIRST_COUNTS") else {"runs": 32, "requirements": 22245, "ci_cases": 1190207, "ci_runs": 1538}
# 2026-12-20, the refresh that copies run 32 as it is. precheck refused at 22:58:03Z on "ci_runs: old source row missing
# 5". The five are kartrainc/kartra-ai CI runs that GitHub created on 12-18 from 13:48Z to 14:46Z, and they finished
# before the 12-18 snapshot (15:20Z). The standalone collected them only in runs 30 to 32: in this snapshot their
# rowids are 1508 to 1530, after the base's 1 to 1311. The one bad reading is a deletion by the workspace between the
# 12-18 install (16:16Z) and B (18:59Z). The 12-18 runs check's record excludes it:
# - it lists the installed workspace's 1,311 ci_runs ids (the largest 50308137963), and none of the five is among them;
# - first_counts requires B to hold exactly those ids (FIRST_CI_RUN_IDS, their fingerprint) and that number.
# The operator's decision, about 23:05Z, after Codex and Fable reviewed the refusal independently: exempt exactly these
# five keys, for this snapshot only. A sixth key, a substitute, one fewer, or another snapshot refuses. A row id cannot
# prove the order instead: ci_runs' rowid is implicit, and VACUUM INTO can renumber it.
# The fingerprint of those 1,311 ids: sha256 of the ids as decimal strings, sorted numerically, joined by "\n". It was
# computed from the record (the runs check's hosted.json, 16:22:39Z; its snapshot and live outputs give the same),
# never from B.
# 2026-12-23: the fingerprint of the 12-20 snapshot's 1,538 ci_runs ids (the rule below, unchanged).
FIRST_CI_RUN_IDS = "dad1885f9747600ea5b2250876ecf7abd6b02ff65952b115a9999f23ce5d09b2"
# 2026-12-23: LATE_KEYS apply only to snapshot LATE_SNAPSHOT (the 12-20 one), so they never match another refresh's
# snapshot. The five rows are in the 12-20 install, so they are in B and in FIRST_CI_RUN_IDS now.
LATE_SNAPSHOT = "aded7da712aaf6872359a4274be19e9e8b1d7480143696a504669c55014bffd3"
LATE_TABLE = "ci_runs"
LATE_KEYS = frozenset({("kartrainc/kartra-ai", 50308544414), ("kartrainc/kartra-ai", 50309536025),
                       ("kartrainc/kartra-ai", 50314726940), ("kartrainc/kartra-ai", 50318847779),
                       ("kartrainc/kartra-ai", 50318849038)})
# Tables this image's migrations add to BASE's schema. The workspace never had them before its roll to this image, so it
# cannot have deleted a source row there: "old source row missing" does not count in them. make_base refuses unless
# migrating the base copy adds exactly these tables. 2026-12-23 (0030 to 0035): 0031 quality_receipts and quality_poll,
# 0032 quality_defaults, 0033 the Metrics MCP tables. 0034 adds columns and triggers only; 0035 an index.
# (2026-12-20, 0028 to 0030: the eight Quality tables.)
NEW_SINCE_BASE = {"quality_receipts", "quality_poll", "quality_defaults", "mcp_config", "mcp_keys", "mcp_step_up",
                  "mcp_audit", "metric_publications"}
# Files a workspace directory may hold. seats.toml and router-key are the hosted analyses' seat (runbook "The kartra.com
# workspace: analyses with the standalone's keys"); the refresh replaces app.db only. No api-key.
WS_FILES = {"app.db", "app.db-wal", "app.db-shm", "seats.toml", "router-key"}
# Tables in which the hosted's own writes are expected, and what the refresh does with them: users, secrets,
# secret_generation, model_plugins, page_access and settings (the judgement row, two operational fields) are carried;
# scheduler_state is rebuilt by the scheduler; schema_migrations differ only in applied_at; the two budget rows are
# derived by migrations 0027/0028 and the source's are kept. The spend ledgers are NOT here: a ledger row the workspace
# inserted, edited or deleted since B stops the refresh (row for row, three-way). A row the workspace never touched
# follows the source, which may have moved it: the source's ledgers are kept (spend_writes adds the call coverage).
# A hosted write in any OTHER table stops the refresh: dropping it is an owner decision.
# 2026-12-23, the owner's decision at about 19:16Z (direct): precheck found the workspace's own Quality recalculation of
# run 32, made at 19:06:20Z (quality collection 41 with its 35 results, and run 32's quality job). It is dropped: the
# source's Quality data replaces it. For tonight's snapshot only, exactly these hosted writes are not refused; any other
# set in these three tables (the empty set included, as for LATE_KEYS) refuses, and is counted as usual.
RECALC_SNAPSHOT = "6288fea4fc3014c13f4fa112a007db49239d4014c5948d9897ec1f3f2e822531"
RECALC_PINNED = {"quality_collections": (1, lambda k: k == (41,)), "quality_jobs": (1, lambda k: k == (32,)),
                 "quality_results": (35, lambda k: k[0] == 41)}
RECALC_LABEL = "hosted write, pinned (the workspace's Quality recalculation of run 32, 2026-12-23; owner decision)"
# 2026-12-23: mcp_config, the workspace's Metrics MCP policy row. Migration 0033 creates it with a random instance id in
# each database, so the workspace's row never equals the source's or B's migrated copy's: it is carried (CARRIED).
HOSTED_OWNED_OK = {"users", "secrets", "secret_generation", "scheduler_state", "settings", "schema_migrations",
                   "model_plugins", "page_access", "api_budget", "token_budget", "mcp_config"}  # not the spend ledgers (codex r2)
# The source's own bindings (its credentials, seats, runs in flight, guided connections and accounts): never copied.
# 2026-12-23: the source's Metrics MCP state too: its service and personal keys (verifiers bound to the source's keyring
# and instance), step-up attempts, audit trail and metric publications (bound to the source's instance generation).
# Cleared AFTER the users are replaced, so whatever 0034's user triggers write into mcp_keys and mcp_audit is cleared too.
SOURCE_ONLY = ("secrets", "seat_parks", "run_lease", "scheduler_state", "workspace_connections", "connection_audit",
               "model_accounts", "pending_route_removals", "mcp_keys", "mcp_step_up", "mcp_audit", "metric_publications")
# Carried whole from the workspace into the clone. 2026-12-23: mcp_config, the workspace's one Metrics MCP policy row
# (its instance id, enabled flag, grants and epochs), in place of the source's.
CARRIED = ("users", "secrets", "model_plugins", "page_access", "mcp_config")
OPERATIONAL_CARRY = ("schedule_cron", "contributors_visibility")
# Tables without a run column whose rows a run records: (the recording table, the key columns it shares). A source row
# missing from the workspace and B counts as the hosted's deletion only if one of the first clone's runs used it.
USED_BY_RUN = {"requirement_versions": ("run_requirement_status", ("req_key", "version_hash"))}
# Must be empty in the workspace: a guided setup, connection or account would change its seat path (legacy seats file).
# 2026-12-23: and no Metrics MCP key, step-up attempt, audit row or publication of its own, because the refresh clears
# those tables (SOURCE_ONLY): a workspace that has any stops here, before anything of its own could be dropped.
TARGET_EMPTY = ("workspace_setup", "workspace_connections", "model_accounts", "pending_route_removals", "mcp_keys",
                "mcp_step_up", "mcp_audit", "metric_publications")
# The only tables whose row counts the transformation may change.
CLEARED = set(SOURCE_ONLY) | set(CARRIED)
# sanitize replaces the users first, then clears SOURCE_ONLY, then refills these from the workspace (secrets included)
CARRIED_TABLES = tuple(n for n in CARRIED if n != "users")
SETTINGS_CLASSES = {"judgement", "operational", "retrieval", "scoring", "sources"}
REQUEST_TABLES = ("run_requests", "validation_requests", "insight_requests", "test_review_requests")
# Terminal job states: everything outside the app's own open set (migration 0004's jobs_active index: queued, deferred,
# reserved, sent, received). 2026-12-18: the source has 2 'cancelled' jobs (a requirement no longer queued).
TERMINAL_JOBS = ("done", "failed", "superseded", "cancelled", "lost")
# 2026-12-20 20:12Z, the owner: "Copy run 32 as it is". Runs 31 and 32 left their assessment jobs queued (run 31's seat
# was parked; run 32 had no agents stage), and the copy keeps them queued. A queued job is not in flight: only a run's
# agents stage takes one (agent/runner.py). quiet() accepts exactly these: state 'queued', never dispatched, no attempt,
# no reservation, counted by the run that created them. Any other count, run or open state still refuses.
# 2026-12-23: the source has no open job (runs 33 to 35 finished, and run 31's and 32's queue was settled there), so the
# pin is empty: any open job anywhere refuses. (2026-12-20: {31: 1237, 32: 112}.)
QUEUED_OK = {}
# The copy is run 35's state: `expect` requires runs 1 to RUN_LAST exactly and the whole pinned queue (now: no open job),
# on the live source (check) and on the snapshot (snapshot), and postcheck requires it in the installed workspace.
# quiet() alone would also pass a later run (codex 2026-12-20 20:26Z). The workspace's schedule must stay paused (empty
# cron), as the owner set it on 12-18. (2026-12-20: 32.)
RUN_LAST = 35
QUEUED_SQL = ("select created_run, count(*) from jobs where state = 'queued' and dispatched_run is null and attempts = 0"
              " and reservation_tokens is null and reserved_usd is null group by created_run")
OPEN_JOBS_SQL = f"select count(*) from jobs where state is null or state not in ({','.join(repr(s) for s in TERMINAL_JOBS)})"
SIDECARS = ("-wal", "-shm", "-journal")
MIN_SECRET = 12
# smoke: every parameterless GET route must answer 200, except these (the inner app has no /login in hosted mode)
SMOKE_EXPECT = {"/login": 404}
SMOKE_REQUIRED = ("/", "/runs", "/validation", "/settings", "/api/v1/bootstrap")


class Refuse(Exception):
    pass


def refuse(why):
    raise Refuse(why)


def qi(name):
    return '"' + name.replace('"', '""') + '"'


def ro(path, immutable=False):
    """Read-only. immutable=1 only for a finished standalone file nobody else has open (no locks, no sidecars)."""
    if immutable:
        no_sidecars(path)
    q = "mode=ro&immutable=1" if immutable else "mode=ro"
    return sqlite3.connect(f"file:{path}?{q}", uri=True, isolation_level=None)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def is_hex64(v):
    return isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) is not None


def real_dir(p, mode=0o700):
    """Permission bits only: kubelet's fsGroup handling sets setgid on the volume, and new directories inherit it."""
    st = os.lstat(p)
    (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) & 0o777 == mode) or refuse(f"{Path(p).name}: not a private directory")


def real_file(p):
    st = os.lstat(p)
    (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1) or refuse(f"{Path(p).name}: not a plain file")


def no_sidecars(p):
    for s in SIDECARS:
        os.path.lexists(str(p) + s) and refuse(f"{Path(p).name}{s} present")


def fsync_path(p):
    fd = os.open(p, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_durable(p, text):
    tmp = str(p) + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    fsync_path(Path(p).parent)


def check_stage(stage):
    STAGE_RE.fullmatch(str(stage)) or refuse("stage path")
    real_dir(stage)
    return Path(stage)


def image_migrations():
    import specpulse
    d = Path(specpulse.__file__).parent / "migrations"
    return [p.stem for p in sorted(d.glob("*.sql"))]


def migrations(c):
    return [r[0] for r in c.execute("select name from schema_migrations order by name")]


def schema(c):
    return sorted(c.execute("select type, name, tbl_name, sql from sqlite_master where name not like 'sqlite\\_%' escape '\\'"))


def tables(c):
    """Ordinary tables; the one FTS5 table (chunk_fts) and its shadow tables are excluded by name."""
    return [r[0] for r in c.execute("select name from sqlite_master where type = 'table' order by name")
            if not r[0].startswith("sqlite_") and r[0] != "chunk_fts" and not r[0].startswith("chunk_fts_")]


def counts(c):
    return {t: c.execute(f"select count(*) from {qi(t)}").fetchone()[0] for t in tables(c)}


class Problems(list):
    """quiet()'s problems. `kept`: the queued jobs it accepted as pinned (QUEUED_OK), read in the same transaction."""
    kept = 0


def quiet(c, *, integrity):
    """Inside ONE read transaction: nothing running, leased, pending, started, in flight or unsettled, except the pinned
    queued jobs (QUEUED_OK, all or none). Returns the problems (a Problems list)."""
    c.execute("begin")
    try:
        p = Problems()

        def n(sql, *args):
            return c.execute(sql, args).fetchone()[0]
        k = n("select count(*) from runs where status = 'running'")
        k and p.append(f"running runs {k}")
        k = n("select count(*) from run_lease")
        k and p.append(f"lease rows {k}")
        for t in REQUEST_TABLES:
            k = n(f"select count(*) from {t} where state in ('pending', 'started')")
            k and p.append(f"{t} pending/started {k}")
        k = n("select count(*) from schedule_fires where state = 'started'")
        k and p.append(f"schedule_fires started {k}")
        k = n(OPEN_JOBS_SQL)  # a NULL state counts as open (codex 20:26Z)
        queued = dict(c.execute(QUEUED_SQL).fetchall())
        if queued == QUEUED_OK:  # all of them or none: a partial match accepts nothing
            p.kept = sum(QUEUED_OK.values())
            k -= p.kept
        k and p.append(f"non-terminal jobs {k} (queued as pinned, by run: {queued == QUEUED_OK})")
        k = n("select count(*) from validation_calls where settled = 0")
        k and p.append(f"unsettled validation calls {k}")
        k = n("select count(*) from agent_calls where state in ('prepared', 'sent')")
        k and p.append(f"agent calls in flight {k}")
        k = n("select count(*) from token_spend where state = 'held'")  # 0028: a dispatched call's reservation
        k and p.append(f"token reservations held {k}")
        # 0029: the Quality worker's own queue. Its claim (quality/jobs.py PENDING at d779d66b) takes running, queued,
        # and failed with fewer than 3 attempts, so only those are unfinished (codex 12-20 r1).
        if c.execute("select 1 from sqlite_master where type = 'table' and name = 'quality_jobs'").fetchone():
            k = n("select count(*) from quality_jobs where state in ('queued', 'running') "
                  "or (state = 'failed' and attempts < 3)")
            k and p.append(f"unfinished quality jobs {k}")
        if migrations(c) != image_migrations():
            p.append("migration set differs from this image's")
        if integrity:
            c.execute("pragma integrity_check").fetchone()[0] == "ok" or p.append("integrity not ok")
        return p
    finally:
        c.execute("commit")


def cmd_gate(db, mode):
    """mode live: the source in place (normal read-only). mode file: a finished copy (immutable, plus integrity)."""
    c = ro(db, immutable=(mode == "file"))
    p = quiet(c, integrity=(mode == "file"))
    lost = c.execute("select count(*) from agent_calls where state = 'failed' and error_class = 'lost'").fetchone()[0]
    if p:
        print("BUSY:", "; ".join(p))
        sys.exit(3)
    print(f"GATE {mode} QUIET (historical lost agent calls: {lost}; queued jobs kept as pinned: {p.kept})")


def require_queue(c):
    """In the caller's read transaction: the open jobs are exactly the pinned queue (QUEUED_OK), no more, no fewer.
    The refusal gives the counts and the runs, so "a run started" reads differently from "the copy differs"."""
    got = dict(c.execute(QUEUED_SQL).fetchall())
    open_jobs = c.execute(OPEN_JOBS_SQL).fetchone()[0]
    if got != QUEUED_OK or open_jobs != sum(QUEUED_OK.values()):
        runs, last = c.execute("select count(*), max(id) from runs").fetchone()
        refuse(f"the open jobs are not exactly the pinned queue: eligible queued by run "
               f"{sorted(got.items(), key=str)}, open {open_jobs}, runs {runs} (the last {last})")


def require_paused(cron):
    """The carried schedule must be paused: exactly the empty cron, as the owner's 12-18 pause saved it."""
    cron == "" or refuse("the workspace's schedule is not paused (empty cron): the owner's pause must carry")


def cmd_expect(db, mode):
    """The snapshot's state: runs 1 to RUN_LAST exactly, and the open jobs exactly QUEUED_OK (2026-12-23: none). mode
    live: the source in place; mode file: a finished copy (immutable). One read transaction."""
    c = ro(db, immutable=(mode == "file"))
    c.execute("begin")
    try:
        ids = [r[0] for r in c.execute("select id from runs order by id")]
        ids == list(range(1, RUN_LAST + 1)) or refuse(f"runs are not exactly 1 to {RUN_LAST}: {len(ids)}, the last "
                                                      f"{ids[-1] if ids else None}")
        require_queue(c)
    finally:
        c.execute("commit")
    print(f"EXPECT {mode} OK: runs 1 to {RUN_LAST}, the pinned queue ({sum(QUEUED_OK.values())} jobs), no other open job")


def cmd_migcheck(db):
    c = ro(db)
    ok = migrations(c) == image_migrations()
    print("migrations", len(migrations(c)), "exact match with image:", ok)
    ok or sys.exit(1)


def free_bytes(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def cmd_free(path, need):
    free = free_bytes(path)
    print(f"free {free >> 20} MiB, need {int(need) >> 20} MiB")
    free >= int(need) or sys.exit(1)


def db_bytes(path):
    return sum(Path(p).stat().st_size for p in (path, path + "-wal") if Path(p).exists())


def cmd_size(path):
    print(db_bytes(path))


SNAP_STEP_PAGES = 131072  # 512 MiB at 4 KiB pages: the source read lock is held for one step at a time
SNAP_RESTARTS = 5


def cmd_snapshot(src, dst, deadline_s="900"):
    """SQLite's online backup API from a mode=ro connection: the method of the app's own `specpulse backup`. (2026-12-18:
    VACUUM INTO from a read-only connection fails on migration 0028's token_spend with SQLite 3.40.1, "table
    vacuum_db.token_spend has 14 columns but 15 values were supplied"; from a read-write connection it works, and
    sanitize's VACUUM INTO runs on its own read-write work copy.) The copy is consistent: a write by the app between two
    steps restarts it from the first page. Bounded between steps: free space, the source WAL, time, restarts; a stopped
    copy is removed. mode=ro may create the source's -shm/-wal if absent (the running app has them open already)."""
    SNAP_RE.fullmatch(dst) or refuse("snapshot path")
    os.path.lexists(dst) and refuse("snapshot exists")
    size = db_bytes(src)
    free_bytes(DATA) >= size + (1 << 30) or refuse("free space before snapshot")
    wal = Path(src + "-wal")
    w0 = wal.stat().st_size if wal.exists() else 0
    c = ro(src)
    t0 = time.monotonic()
    seen = {"left": None, "restarts": 0, "steps": 0}

    class Stop(Exception):
        pass

    def progress(status, remaining, _total):
        seen["steps"] += 1
        if status in (0, 101):  # SQLITE_OK / SQLITE_DONE: a step that copied (BUSY/LOCKED retries are not counted)
            # a step that did not lower `remaining` started again from the first page
            if seen["left"] is not None and remaining >= seen["left"] and remaining > 0:
                seen["restarts"] += 1
            seen["left"] = remaining
        w = wal.stat().st_size if wal.exists() else 0
        reason = ("free space below 1 GiB" if free_bytes(DATA) < (1 << 30) else
                  "source WAL above 2 GiB" if w > (2 << 30) else
                  "deadline" if time.monotonic() - t0 > float(deadline_s) else
                  "the app kept writing (restarts)" if seen["restarts"] > SNAP_RESTARTS else None)
        if reason:
            raise Stop(reason)
    kept = created = False
    try:  # any failure (a bound, disk full, ...) removes the partial copy: the live app shares this volume
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created = True  # only a file this call created is ever removed (O_EXCL lost to another invocation: not ours)
        os.close(fd)
        d = sqlite3.connect(dst, isolation_level=None)
        try:
            c.backup(d, pages=SNAP_STEP_PAGES, progress=progress)
        except Stop as e:
            refuse(f"snapshot stopped: {e}; partial copy removed")
        finally:
            d.close()
            c.close()
        os.chmod(dst, 0o600)
        real_file(dst)
        no_sidecars(dst)
        kept = True
    finally:
        if created and not kept:
            for s in ("",) + SIDECARS:
                Path(dst + s).unlink(missing_ok=True)
    w1 = wal.stat().st_size if wal.exists() else 0
    print(f"snapshot {Path(dst).stat().st_size} B in {time.monotonic() - t0:.1f} s ({seen['steps']} steps, "
          f"{seen['restarts']} restarts) | source wal {w0 >> 20} -> {w1 >> 20} MiB")
    print("digest", sha256(dst))


def cmd_digest(path):
    real_file(path)
    print(sha256(path))


def present(path, needles):
    """Whether any needle (bytes) occurs in the file. Each buffer carries the previous buffer's last (longest-1) bytes, so
    every occurrence lies wholly inside some buffer. Never prints a needle."""
    needles = [x for x in needles if x]
    if not needles:
        return False
    over = max(len(x) for x in needles) - 1
    tail = b""
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 << 20), b""):
            buf = tail + block
            if any(x in buf for x in needles):
                return True
            tail = buf[-over:] if over else b""
    return False


def inflated_has(v, needles, over):
    """True if the zlib inflation of v contains a needle. Inflates in full, 8 MiB at a time, each buffer overlapping
    the previous one by the longest needle less one byte. Not zlib (or corrupt past some output): only the output
    read so far counts. Until 2026-12-15 this stopped at 64 MiB; see the record, "The scan's 64 MiB cap"."""
    d, data, tail = zlib.decompressobj(), v, b""
    try:
        while True:
            out = d.decompress(data, 8 << 20)
            data = d.unconsumed_tail
            if not data:
                out += d.flush()
            buf = tail + out
            if any(x in buf for x in needles):
                return True
            if not data:
                return False
            tail = buf[-over:] if over else b""
    except zlib.error:
        return False


def logical_hits(c, needles, skip=()):
    """Values (any table, any column) containing a needle, as stored or after zlib inflation (in full), the
    application's only compression. Covers values split across overflow pages, which a byte scan can miss."""
    hits = 0
    over = max(len(x) for x in needles) - 1
    for t in (x for x in tables(c) if x not in skip):
        cols = [r[1] for r in c.execute(f"pragma table_info({qi(t)})")]
        for row in c.execute(f"select {','.join(qi(x) for x in cols)} from {qi(t)}"):
            for v in row:
                b = v.encode("utf-8", "surrogatepass") if isinstance(v, str) else v if isinstance(v, bytes) else None
                if b is None:
                    continue
                if any(x in b for x in needles):
                    hits += 1
                    continue
                if isinstance(v, bytes) and len(v) > 2 and inflated_has(v, needles, over):
                    hits += 1
    return hits


BACKUP_RE = re.compile(re.escape(str(DATA)) + r"/backups/[A-Za-z0-9._-]+\.db")
# 2026-12-23 (review): a whole Metrics MCP bearer credential, as specpulse 682200b2 metrics_mcp/keys.py issue() writes
# it and resolve() accepts it. The app stores only verifiers; a token in the history would be a leak.
MCP_TOKEN = re.compile(rb"spmcp1_[A-Za-z0-9_-]{1,32}\.[0-9a-f]{32}\.[A-Za-z0-9_=-]{43,512}")
MCP_TOKEN_MAX = 7 + 32 + 1 + 32 + 1 + 512
# The source's keyring (kustomization: SPECPULSE_MCP_KEYS_FILE, mounted in the web container only).
MCP_KEYRING = ROOT / "run/metrics-mcp/keyring.json"


def token_present(path):
    """Whether a whole MCP token occurs in the file's bytes; buffers overlap by the longest token. Never prints one."""
    tail = b""
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 << 20), b""):
            buf = tail + block
            if MCP_TOKEN.search(buf):
                return True
            tail = buf[-MCP_TOKEN_MAX:]
    return False


def token_hits(c):
    """Values (any table, any column) holding a whole MCP token, as stored or after zlib inflation (in full)."""
    hits = 0
    for t in tables(c):
        cols = [r[1] for r in c.execute(f"pragma table_info({qi(t)})")]
        for row in c.execute(f"select {','.join(qi(x) for x in cols)} from {qi(t)}"):
            for v in row:
                b = v.encode("utf-8", "surrogatepass") if isinstance(v, str) else v if isinstance(v, bytes) else None
                if b is None:
                    continue
                if MCP_TOKEN.search(b) or (isinstance(v, bytes) and len(v) > 2 and inflated_match(v, MCP_TOKEN.search, MCP_TOKEN_MAX)):
                    hits += 1
    return hits


def inflated_match(v, hit, over):
    """inflated_has with a predicate: True if hit(buffer) holds for some buffer of v's zlib inflation (in full, 8 MiB at
    a time, each buffer overlapping the previous by `over` bytes). Not zlib: only the output read so far counts."""
    d, data, tail = zlib.decompressobj(), v, b""
    try:
        while True:
            out = d.decompress(data, 8 << 20)
            data = d.unconsumed_tail
            if not data:
                out += d.flush()
            buf = tail + out
            if hit(buf):
                return True
            if not data:
                return False
            tail = buf[-over:] if over else b""
    except zlib.error:
        return False


def cmd_scan(snapshot, *prior):
    """Source pod only: are the source's own credentials in plain text anywhere in the snapshot? The same values the
    standalone app protects: its stored secrets, the key files, the Fernet key, the session secret and its hex.
    2026-12-20 (codex r1): `prior` are the source's own earlier backups (/data/backups/*.db, finished files). Their stored
    secrets are needles too, so a credential replaced before the snapshot (the re-keyed model account) is still searched
    for in the history the clone keeps."""
    from specpulse.secrets import SecretStore
    real_file(snapshot)
    values, labels, short = [], {}, 0

    def add(label, v, strict=True):
        nonlocal short
        v = (v or "").strip()
        if not v:
            return
        if len(v) < MIN_SECRET:
            short += strict
            return
        values.append(v.encode())
        labels[label] = labels.get(label, 0) + 1

    def add_file(text):
        """The whole file, and each line of a multi-line one on its own (a key copied without the rest of its file).
        PEM armour and comment lines are not credentials; a short line is skipped, not refused."""
        add("key-file", text)
        body = [x.strip() for x in text.splitlines() if x.strip()]
        for x in body if len(body) > 1 else []:
            x.startswith(("-----", "#")) or add("key-file-line", x, strict=False)

    key = os.environ.get("SPECPULSE_SECRET_KEY")
    session = os.environ.get("SPECPULSE_SESSION_SECRET")
    (key and session) or refuse("source key or session secret not in this environment")
    add("secret-key-env", key)
    add("session-secret", session)
    add("session-secret-hex", session.encode().hex())
    def stored_secrets(path, label):
        """Every stored secret of one database becomes a needle, else refuse: (connection, {name: value}). add() keeps
        every accepted value (no de-duplication) and counts it under its label; a short or empty one is not counted."""
        db = ro(path, immutable=True)
        store = SecretStore.from_env(db)
        vals = {n: store.get(n) for (n,) in db.execute("select name from secrets order by name")}
        before = labels.get(label, 0)
        for v in vals.values():
            add(label, v)
        labels.get(label, 0) - before == len(vals) or \
            refuse(f"{label}: {len(vals)} stored secret(s), {labels.get(label, 0) - before} needle(s)")
        return db, vals

    _, current = stored_secrets(snapshot, "db-secret")
    for p in prior:
        BACKUP_RE.fullmatch(p) or refuse("prior: not a source backup path")
        real_file(p)
        db, old = stored_secrets(p, "prior-db-secret")
        # the backup is named for a model account's key that the snapshot no longer holds (the re-key replaced it, or
        # the account was removed). By the account's secret name, never by value; only counts are printed.
        names = [n for (n,) in db.execute("select secret_name from model_accounts") if n in old]
        replaced = [n for n in names if current.get(n) != old[n]]
        print(f"prior {os.path.basename(p)}: model-account secrets {len(names)}, replaced since {len(replaced)}")
        replaced or refuse(f"prior {os.path.basename(p)} holds no model-account key the snapshot lacks")
    for d in KEY_DIRS:
        for f in sorted(d.glob("*")) if d.is_dir() else []:
            if f.is_file() and f.suffix != ".toml":  # seats.toml is configuration (paths, names), not a credential
                add_file(f.read_text(errors="replace"))
    if (DATA / "api-key").is_file():
        add_file((DATA / "api-key").read_text(errors="replace"))
    # 2026-12-23 (review): the Metrics MCP keyring's root keys, as written (base64url) and decoded (raw bytes and hex).
    # The environment names the file; when it does, the file must parse and give at least one root.
    if os.environ.get("SPECPULSE_MCP_KEYS_FILE"):
        Path(os.environ["SPECPULSE_MCP_KEYS_FILE"]) == Path("/") / MCP_KEYRING.relative_to(ROOT) or refuse("keyring path")
        try:
            roots = json.loads(MCP_KEYRING.read_bytes())["keys"]
            # re-padded first: secrets.token_urlsafe writes none (round 12)
            raw = {k: base64.b64decode(v + "=" * (-len(v) % 4), altchars=b"-_", validate=True) for k, v in roots.items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            refuse("the Metrics MCP keyring does not parse")
        raw or refuse("the Metrics MCP keyring has no root")
        # keys.py installation() accepts only 32-byte roots: anything else is not this keyring
        all(len(x) == 32 for x in raw.values()) or refuse("the Metrics MCP keyring has a root that is not 32 bytes")
        for k, v in roots.items():
            # both canonical base64 spellings (transport.py redacts both), padded and not, then raw bytes and hex
            url = base64.urlsafe_b64encode(raw[k]).decode()
            std = base64.b64encode(raw[k]).decode()
            for form in dict.fromkeys((v, url, url.rstrip("="), std, std.rstrip("="))):
                add("mcp-root", form)
            values.append(raw[k])
            labels["mcp-root-raw"] = labels.get("mcp-root-raw", 0) + 1
            add("mcp-root-hex", raw[k].hex())
    short and refuse(f"{short} credential value(s) shorter than {MIN_SECRET}: not scanned, decide first")
    # the source keeps its GitHub token in the database and its router key in a file: a scan without both is no scan
    (labels.get("db-secret", 0) >= 1 and labels.get("key-file", 0) >= 1) or refuse(f"expected credentials not found: {labels}")
    t0 = time.monotonic()
    physical = present(snapshot, values)
    logical = logical_hits(ro(snapshot, immutable=True), values)
    tokens = token_present(snapshot), token_hits(ro(snapshot, immutable=True))
    print("scan values", labels, "| physical match", physical, "| values containing one", logical,
          "| MCP tokens: physical", tokens[0], "values", tokens[1], f"| {time.monotonic() - t0:.0f} s")
    (physical or logical or any(tokens)) and sys.exit(4)


def registry_members():
    r = ro(REGISTRY)
    cust = r.execute("select id, domain from customers where id = ?", (REALM,)).fetchone()
    (cust and cust[1] == DOMAIN) or refuse("customer row / domain")
    rows = r.execute("select realm_sub, stage, founder from members where customer = ?", (REALM,)).fetchall()
    founders = [m for m in rows if m[2] == 1]
    (len(founders) == 1 and founders[0][1] == "ready" and founders[0][0]) or refuse("one ready founder")
    ready = {"oidc-" + hashlib.sha256(m[0].encode()).hexdigest() for m in rows if m[1] == "ready" and m[0]}
    founder = "oidc-" + hashlib.sha256(founders[0][0].encode()).hexdigest()
    return ready, founder


def base_source():
    """BASE, never opened by SQLite (2026-12-20: its -wal and -shm exist, so an immutable open would refuse and a normal
    one could write the -shm): a plain file of the app user, no rollback journal, its -wal absent or an empty plain file
    (so the main file alone is the whole database), and its bytes the pinned ones. Returns (size, mtime_ns).
    An empty WAL holds no committed frame and the -shm holds no database page, so the main file is the database. This
    assumes no writer: nothing opens a restore point; the sidecars are checked before and after hashing, which narrows
    (does not close) the window for one."""
    def sidecars():
        real_file(BASE)
        os.path.lexists(str(BASE) + "-journal") and refuse("base has a rollback journal")
        wal = str(BASE) + "-wal"
        if os.path.lexists(wal):
            st = os.lstat(wal)
            (stat.S_ISREG(st.st_mode) and st.st_size == 0) or refuse("base -wal is not an empty plain file")
    is_hex64(BASE_SHA256) or refuse("base digest pin")
    sidecars()
    st = os.stat(BASE)
    sha256(BASE) == BASE_SHA256 or refuse("base bytes are not the pinned ones")
    sidecars()
    (os.stat(BASE).st_size, os.stat(BASE).st_mtime_ns) == (st.st_size, st.st_mtime_ns) or refuse("base changed while hashed")
    return st.st_size, st.st_mtime_ns


def cmd_base():
    """Target, read-only: the three-way base is the pinned file, and its main file is the whole database. Its contents
    (integrity, the founder row, the previous refresh's counts) are checked on precheck's copy (make_base)."""
    size, _ = base_source()
    print("base ok |", size >> 20, "MiB | bytes as pinned", BASE_SHA256[:12], "| no journal, -wal absent or empty")


def cmd_pending():
    """The runbook's scale-down precondition: nothing mid-provisioning, in ANY customer."""
    k = ro(REGISTRY).execute("select count(*) from members where stage in ('reserved', 'linked')").fetchone()[0]
    print("members mid-provisioning:", k)
    k and sys.exit(1)


def checkpoint_workspace():
    """Offline only: fold the WAL into app.db and close, so app.db alone is the whole database (no sidecars)."""
    real_file(WS / "app.db")
    T = sqlite3.connect(f"file:{WS / 'app.db'}?mode=rw", uri=True, isolation_level=None)  # never creates a file
    try:
        busy, _log, _done = T.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        T.close()
    busy == 0 or refuse("workspace checkpoint busy")
    no_sidecars(WS / "app.db")


def table_rows(c, t):
    """Columns and every row of t, in key order (the carried tables are small)."""
    cols = [r[1] for r in c.execute(f"pragma table_info({qi(t)})")]
    return cols, c.execute(f"select {','.join(qi(x) for x in cols)} from {qi(t)} order by 1").fetchall()


def target_state(ready, founder, live=False):
    """The workspace: only its hosted users, every one a ready member, the founder an admin; the expected files; no
    guided setup, connection or account; no spending limit of its own. Offline (checkpointed) by default; live=True is
    precheck's online read beside the running app. Returns users columns, rows, their digest, secret_generation, page
    size, schema, and the carried state: {table: (cols, rows)} for CARRIED but users, the judgement settings row and the
    operational fields."""
    st = os.lstat(WS)
    (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()) or refuse("workspace directory: not a plain directory of the app user")
    extra = sorted(set(os.listdir(WS)) - WS_FILES)
    extra and refuse(f"workspace directory holds {len(extra)} unexpected entr(y/ies)")
    real_file(WS / "app.db")
    # offline and just checkpointed: immutable, as a plain mode=ro open would recreate -wal/-shm.
    # live: a normal read-only reader beside the app, which holds the sidecars open already.
    t = ro(WS / "app.db", immutable=not live)
    t.execute("begin")
    migrations(t) == image_migrations() or refuse("workspace migration set")
    for name in TARGET_EMPTY:
        t.execute(f"select count(*) from {qi(name)}").fetchone()[0] == 0 or refuse(f"the workspace has {name} rows")
    t.execute("select count(*) from api_budget where limit_cents is not null").fetchone()[0] == 0 or refuse("the workspace has a monthly API limit")
    t.execute("select count(*) from token_budget where ceiling is not null").fetchone()[0] == 0 or refuse("the workspace has a token ceiling")
    cols = [r[1] for r in t.execute("pragma table_info(users)")]
    rows = t.execute(f"select {','.join(qi(x) for x in cols)} from users order by id").fetchall()
    for u in (dict(zip(cols, r)) for r in rows):
        (u["password_hash"] == b"" and u["username"] in ready) or refuse("a workspace user is not a ready hosted member")
    [dict(zip(cols, r))["role"] for r in rows if dict(zip(cols, r))["username"] == founder] == ["admin"] or refuse("founder row / role")
    g = t.execute("select n from secret_generation where id = 1").fetchone()
    carry = {name: table_rows(t, name) for name in CARRIED if name != "users"}
    # 2026-12-23 (review): the carried Metrics MCP policy must be the workspace's disabled one. The hosted app mounts no
    # keyring either; turning MCP on is a separate decision, never a side effect of a refresh.
    mcols, mrows = carry["mcp_config"]
    (len(mrows) == 1 and dict(zip(mcols, mrows[0]))["enabled"] == 0) or refuse("the workspace's Metrics MCP policy is not one disabled row")
    scols = [r[1] for r in t.execute("pragma table_info(settings)")]
    jrow = t.execute(f"select {','.join(qi(x) for x in scols)} from settings where class = 'judgement'").fetchall()
    len(jrow) == 1 or refuse("workspace judgement settings row")
    carry["judgement"] = (scols, jrow)
    op = t.execute("select json from settings where class = 'operational'").fetchall()
    len(op) == 1 or refuse("workspace operational settings row")
    op = json.loads(op[0][0])
    all(f in op for f in OPERATIONAL_CARRY) or refuse("workspace operational fields")
    carry["operational"] = {f: op[f] for f in OPERATIONAL_CARRY}
    # 2026-12-20: the copied queue (QUEUED_OK) waits for a run someone starts, so the carried schedule must be paused
    require_paused(op["schedule_cron"])
    out = cols, rows, hashlib.sha256(repr(rows).encode()).hexdigest(), (g[0] if g else 0), \
        t.execute("pragma page_size").fetchone()[0], schema(t), carry
    t.execute("commit")
    t.close()
    return out


def carry_digest(carry):
    return hashlib.sha256(repr(sorted((k, repr(v)) for k, v in carry.items())).encode()).hexdigest()


def _ts(v):
    """'YYYY-MM-DDTHH:MM:SS' of an ISO-looking string, else None."""
    if isinstance(v, str) and re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", v):
        return v[:10] + "T" + v[11:19]
    return None


def _window(values):
    return any(WINDOW_FROM < s <= BASE_TAKEN for s in (_ts(v) for v in values) if s)


def _old(values):
    """Every timestamp of the row is from before the first clone's snapshot (and it has one): it existed then."""
    ts = [s for s in (_ts(v) for v in values) if s]
    return bool(ts) and max(ts) <= WINDOW_FROM


def _digest(values):
    return hashlib.sha256(repr(tuple(values)).encode()).digest()[:16]


def hosted_writes(H, S, B, snapshot):
    """Read-only three-way check over ONE schema: the workspace now (H), the source copy (S), the workspace before its own
    writes (B, migrated to this schema). A keyed row of H is unchanged by the refresh if it equals the source's; the
    source's to replace if it equals B's (the hosted has not written it since B); otherwise the hosted's own write. A row
    equal to B's but carrying a timestamp in the window before B (WINDOW_FROM..BASE_TAKEN) may be the hosted's too. Keys
    of B that the workspace no longer has while the source does are hosted deletions. Tables without a primary key
    (whose rowids VACUUM may renumber) are compared as multisets of rows: per distinct row, the workspace's multiplicity
    against the source's and B's. Returns ({table: Counter}, [refusals]): a hosted write or deletion outside
    HOSTED_OWNED_OK is a refusal."""
    report, bad = {}, []
    # the first clone's last run: a row that references a later run cannot have been in it, whatever its timestamps
    # (commit times are timestamps too)
    run_max = B.execute("select coalesce(max(id), 0) from runs").fetchone()[0]
    for t in tables(H):
        info = H.execute(f"pragma table_info({qi(t)})").fetchall()
        cols = [r[1] for r in info]
        pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5] > 0]
        cnt, n = Counter(), len(pk)
        sel = ",".join(qi(x) for x in pk + cols)
        run_cols = [cols.index(r[3]) for r in H.execute(f"pragma foreign_key_list({qi(t)})") if r[2] == "runs"]

        def is_old(row):
            return _old(row) and not any(isinstance(row[i], int) and row[i] > run_max for i in run_cols)
        if n:
            def keyed(c, old=None):
                out = {}
                for r in c.execute(f"select {sel} from {qi(t)}"):
                    out[r[:n]] = _digest(r[n:])
                    if old is not None and is_old(r[n:]):
                        old.add(r[:n])
                return out
            s_old = set()
            sk, bk = keyed(S, s_old), keyed(B)
            seen, hw = set(), set()
            for r in H.execute(f"select {sel} from {qi(t)}"):
                k, row = r[:n], r[n:]
                seen.add(k)
                d = _digest(row)
                if sk.get(k) == d:
                    cnt["same"] += 1
                elif bk.get(k) == d and not _window(row):
                    cnt["source moved" if k in sk else "dropped by the source"] += 1
                elif bk.get(k) == d:
                    cnt["hosted window write"] += 1
                else:
                    cnt["hosted write"] += 1
                    hw.add(k)
            cnt["hosted deletion"] += sum(1 for k in bk if k not in seen and k in sk)
            if snapshot == RECALC_SNAPSHOT and t in RECALC_PINNED:  # the owner's decision of 2026-12-23 (above)
                want, ok = RECALC_PINNED[t]
                if len(hw) == want and all(ok(k) for k in hw) and not cnt["hosted window write"] \
                        and not cnt["hosted deletion"]:
                    cnt["hosted write"] -= want
                    cnt[RECALC_LABEL] += want
                else:
                    bad.append(f"{t}: the hosted writes are not exactly the {want} pinned for this snapshot "
                               f"({len(hw)} found)")
            # a source row that neither the workspace nor B has, though all its timestamps predate the first clone's
            # snapshot: it was in the first clone unless the source wrote it later with old timestamps. Ambiguous.
            # a table new since BASE's schema: the workspace never had it, so it cannot have deleted a source row there
            missing = [] if t in NEW_SINCE_BASE else [k for k in s_old if k not in seen and k not in bk]
            if missing and t in USED_BY_RUN:  # no run column: in the first clone only if one of its runs used the row
                ref, kc = USED_BY_RUN[t]
                # the filter matches primary-key tuples against kc tuples: any other key shape would empty it silently
                tuple(pk) == kc or refuse(f"{t}: primary key {pk} is not {list(kc)}; USED_BY_RUN cannot filter it")
                used = set(S.execute(f"select distinct {','.join(qi(x) for x in kc)} from {qi(ref)} where run_id <= ?",
                                     (run_max,)))
                missing = [k for k in missing if k in used]
            # LATE_KEYS: for its snapshot (the source copy's digest), exactly the pinned keys of LATE_TABLE are not
            # counted. Any other set in that table, for that snapshot, refuses, and is also counted as usual. That
            # includes the empty set on purpose. Only precheck and sanitize call this, and once install has placed the
            # clone, both refuse first, because the stage then holds state.json and before/.
            late = t == LATE_TABLE and snapshot == LATE_SNAPSHOT
            keys = {tuple(k) for k in missing}
            if late and len(missing) == len(LATE_KEYS) and keys == LATE_KEYS:
                cnt["old source row missing, pinned (collected later)"] += len(missing)
                missing = []
            elif late:
                bad.append(f"{t}: the old source rows missing are not exactly the {len(LATE_KEYS)} pinned for this "
                           f"snapshot ({len(LATE_KEYS & keys)} pinned, {len(keys - LATE_KEYS)} other)")
            cnt["old source row missing"] += len(missing)
        else:
            def multi(c, win=None, old=None):
                m = Counter()
                for r in c.execute(f"select {sel} from {qi(t)}"):
                    d = _digest(r)
                    m[d] += 1
                    if win is not None and _window(r):
                        win.add(d)
                    if old is not None and is_old(r):
                        old.add(d)
                return m
            win, s_old = set(), set()
            hm, sm, bm = multi(H, win), multi(S, old=s_old), multi(B)
            if t not in NEW_SINCE_BASE:  # as in the keyed branch
                cnt["old source row missing"] += sum(sm[d] for d in s_old if d not in hm and d not in bm)
            for d in set(hm) | set(bm):
                h, s, b = hm[d], sm[d], bm[d]
                if h == s:
                    cnt["same"] += h
                elif h == b and d not in win:
                    cnt["source moved"] += h
                elif h == b:
                    cnt["hosted window write"] += h
                else:
                    cnt["hosted write" if h > b else "hosted deletion"] += abs(h - b)
        cnt = Counter({k: v for k, v in cnt.items() if v})
        report[t] = cnt
        if t not in HOSTED_OWNED_OK:
            own = cnt["hosted write"] + cnt["hosted window write"] + cnt["hosted deletion"]
            if t not in SOURCE_ONLY:  # the clone does not keep the source's rows there: nothing comes back
                own += cnt["old source row missing"]
            own and bad.append(f"{t}: {own}")
    return report, bad


def settings_writes(H, S, B):
    """HOSTED_OWNED_OK covers the settings ROWS; their fields are checked here, on the effective settings (missing
    fields filled with the defaults, as the app reads them). Every judgement field is carried (the row is). Of the
    other classes only OPERATIONAL_CARRY is carried: a field the workspace changed since B, to a value that is not the
    source's, would be lost. If B's row of a class was itself saved in the window (a timestamp after the first clone's
    snapshot), B's own values may be the hosted's too: then any non-carried field that differs from the source's is
    refused. Returns the refusals (class.field names)."""
    import dataclasses
    from specpulse import config
    eff = [config.load_settings(c) for c in (H, S, B)]
    cols = [r[1] for r in B.execute("pragma table_info(settings)")]
    b_window = {r[cols.index("class")] for r in B.execute(f"select {','.join(qi(x) for x in cols)} from settings")
                if _window(r)}
    # 2026-12-20: the owner's schedule pause saved all five rows inside the window, so every class is expected here
    print("settings: base classes saved in the window (any differing non-carried field refuses):", sorted(b_window))
    bad = []
    for cls in sorted(SETTINGS_CLASSES - {"judgement"}):
        h, s, b = (dataclasses.asdict(getattr(e, cls)) for e in eff)
        for f in sorted(h):
            if cls == "operational" and f in OPERATIONAL_CARRY or h[f] == s.get(f):
                continue
            if h[f] != b.get(f) or cls in b_window:
                bad.append(f"{cls}.{f}")
    return bad


def spend_writes(H, S):
    """The source's ledgers replace the workspace's: every workspace spend row must belong to a call the source has."""
    bad = []
    for t in ("api_spend", "token_spend"):
        hs = {r[0] for r in H.execute(f"select call_id from {qi(t)} where call_id is not null")}
        ss = {r[0] for r in S.execute(f"select call_id from {qi(t)} where call_id is not null")}
        hn = H.execute(f"select count(*) from {qi(t)} where call_id is null").fetchone()[0]
        sn = S.execute(f"select count(*) from {qi(t)} where call_id is null").fetchone()[0]
        (hs <= ss and hn <= sn) or bad.append(f"{t}: {len(hs - ss)} call(s) and {hn} unlinked row(s) not in the source's")
    return bad


def first_counts(b):
    """BASE still holds the previous refresh's counts as installed, and exactly its ci_runs ids (FIRST_CI_RUN_IDS)."""
    got = {t: b.execute(f"select count(*) from {qi(t)}").fetchone()[0] for t in FIRST_COUNTS}
    got == FIRST_COUNTS or refuse(f"BASE counts {got} are not the first clone's {FIRST_COUNTS}")
    # membership: B's ci_runs ids are exactly the first clone's (the rehearsal's CLONE_FIRST_COUNTS has no ci_runs)
    "ci_runs" not in FIRST_COUNTS or ci_run_ids_digest(b) == FIRST_CI_RUN_IDS or refuse(
        "BASE's ci_runs ids are not the first clone's (FIRST_CI_RUN_IDS)")
    return got


def ci_run_ids_digest(c):
    """FIRST_CI_RUN_IDS' fingerprint of a database's ci_runs ids: sorted numerically, decimal, one per line."""
    ids = [r[0] for r in c.execute("select ci_run_id from ci_runs")]
    all(type(i) is int for i in ids) or refuse("ci_runs has an id that is not an integer")
    return hashlib.sha256("\n".join(str(i) for i in sorted(ids)).encode()).hexdigest()


def make_base(stage):
    """Target, read-only on BASE (never opened): a byte copy in the stage, checked against the pinned digest, then
    opened (the copy has no sidecars) for integrity, the founder row and the previous refresh's counts, and migrated to
    this image's schema with the app's own migrate (and the hosted's post-migration initialize, as the runtime does).
    The migration must add exactly NEW_SINCE_BASE. Its digest goes to stage/base.sha256 for sanitize."""
    out = stage / "base.db"
    for s in ("",) + SIDECARS:
        Path(str(out) + s).unlink(missing_ok=True)
    (stage / "base.sha256").unlink(missing_ok=True)
    free_bytes(DATA) >= 2 * Path(BASE).stat().st_size + (1 << 30) or refuse("free space for the base copy")
    src = base_source()
    shutil.copyfile(BASE, out)
    os.chmod(out, 0o600)
    base_source() == src or refuse("base changed during the copy")
    sha256(out) == BASE_SHA256 or refuse("base copy differs from the pinned bytes")
    b = ro(out, immutable=True)
    b.execute("pragma quick_check").fetchone()[0] == "ok" or refuse("base quick_check")
    _ready, founder = registry_members()
    b.execute("select count(*) from users where username = ?", (founder,)).fetchone()[0] == 1 or refuse("base has no founder row")
    first_counts(b)
    old_tables = set(tables(b))
    old_settings = table_rows(b, "settings")
    b.close()
    from specpulse import connections
    from specpulse.db import connect, migrate
    db = connect(out)
    migrate(db)
    connections.initialize(db)
    db.execute("pragma wal_checkpoint(TRUNCATE)")
    db.execute("pragma journal_mode = delete")
    db.close()
    no_sidecars(out)
    b = ro(out, immutable=True)
    added = set(tables(b)) - old_tables
    same_settings = table_rows(b, "settings") == old_settings
    b.close()
    added == NEW_SINCE_BASE or refuse(f"migrating the base added {sorted(added)}, not NEW_SINCE_BASE")
    # settings_writes reads the window from B's settings timestamps: the migration must leave those rows as they were
    same_settings or refuse("migrating the base changed its settings rows")
    write_durable(stage / "base.sha256", sha256(out))
    return out


def open_base(stage):
    """sanitize: precheck's migrated base copy, unchanged since (digest), still holding the first clone's counts and
    ci_runs ids (first_counts, as precheck's make_base checked before migrating it and precheck again after)."""
    out = stage / "base.db"
    real_file(out)
    no_sidecars(out)
    sha256(out) == (stage / "base.sha256").read_text().strip() or refuse("base.db is not precheck's")
    b = ro(out, immutable=True)
    first_counts(b)
    return b


def print_writes(report):
    for t, cnt in sorted(report.items()):
        if cnt and (set(cnt) - {"same", "source moved", "dropped by the source"} or t in HOSTED_OWNED_OK and set(cnt) != {"same"}):
            print(f"  {t}: " + ", ".join(f"{k} {v}" for k, v in sorted(cnt.items())))
    moved = sum(c["source moved"] for c in report.values())
    dropped = sum(c["dropped by the source"] for c in report.values())
    print(f"  elsewhere: rows the source changed since {moved}, dropped by the source {dropped}")


def check_writes(H, S, B, snapshot):
    """hosted_writes, settings_writes and spend_writes against the migrated base B; refuses on any hosted write the
    refresh would drop. `snapshot`: the source copy's verified digest (LATE_KEYS). Returns the report."""
    schema(B) == schema(H) or refuse("the migrated base's schema is not the workspace's")
    report, bad = hosted_writes(H, S, B, snapshot)
    print_writes(report)
    bad += [f"settings field {f}" for f in settings_writes(H, S, B)]
    bad += spend_writes(H, S)
    bad and refuse("the workspace has hosted writes that the refresh would drop: " + "; ".join(bad))
    return report


def cmd_precheck(stage, want):
    """Target web container, app UP, read-only: what sanitize checks before its first write, run before the window so
    a failure costs no downtime. The stage directory, staged.db's digest, the workspace's files, users, schema and
    page size, and the snapshot's quiet state, settings (all classes, validators clean) and foreign keys."""
    stage = check_stage(stage)
    for p in ("work.db", "sanitized.db", "manifest.json", "smoke-ok", "state.json", "before"):
        os.path.lexists(stage / p) and refuse(f"{p} exists: prepare a new stage")
    is_hex64(want) or refuse("expected digest")
    staged = stage / "staged.db"
    real_file(staged)
    no_sidecars(staged)
    sha256(staged) == want or refuse("staged copy digest is not the snapshot's")
    ready, founder = registry_members()
    _c, rows, _d, _g, page, target_schema, carry = target_state(ready, founder, live=True)
    c = ro(staged, immutable=True)
    p = quiet(c, integrity=False)  # the snapshot's integrity was checked in the source pod (gate file)
    p and refuse("staged copy not quiet: " + "; ".join(p))
    if schema(c) != target_schema:
        a, b = {r[1]: r for r in schema(c)}, {r[1]: r for r in target_schema}
        refuse(f"schema differs from the workspace's: {sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))}")
    c.execute("pragma page_size").fetchone()[0] == page or refuse("page sizes differ")
    {r[0] for r in c.execute("select class from settings")} == SETTINGS_CLASSES or refuse("settings classes")
    c.execute("select count(*) from settings where class = 'operational'").fetchone()[0] == 1 or refuse("operational row")
    c.execute("select count(*) from secret_generation where id = 1").fetchone()[0] == 1 or refuse("secret_generation row")
    c.execute("pragma foreign_key_check").fetchall() and refuse("foreign keys in the snapshot")
    source_bindings(c)
    from specpulse import config
    settings = config.load_settings(c)
    errors = config.validate_settings(settings) + config.validate_sources(settings)
    errors and refuse(f"settings validation: {len(errors)} error(s)")
    settings_report(c, carry)
    t0 = time.monotonic()
    bindings, names = source_names(c)
    needles = bindings + names + source_values(c)
    hits = logical_hits(c, needles, skip=tuple(CLEARED)) if needles else 0  # 2026-12-23: the carried mcp_config too
    hits and refuse(f"a source binding, account name, password hash or ciphertext is in {hits} value(s) the clone keeps")
    print(f"source bindings, account names, password hashes and ciphertexts outside the cleared tables: 0 hits for "
          f"{len(needles)} needles, stored or inflated ({time.monotonic() - t0:.0f} s)")
    b = ro(make_base(stage), immutable=True)
    print("base migrated:", migrations(b)[-1], "| first-clone counts", first_counts(b))
    t = ro(WS / "app.db")
    t.execute("begin")
    try:
        print("hosted writes (three-way, against the migrated BASE):")
        check_writes(t, c, b, want)
    finally:
        t.execute("commit")
        t.close()
    b.close()
    c.close()
    print(f"PRECHECK OK | workspace users {len(rows)} | carried secrets {len(carry['secrets'][1])} | schema objects "
          f"{len(target_schema)} equal | page {page} | settings valid | foreign keys ok")


def source_bindings(c):
    """The source's account references that the refresh does not carry must be unused by the data that it does; no
    guided setup and no spending limit of its own (they would arrive in the workspace as they are)."""
    # 2026-12-20: settled token_spend rows bound to the source's account are allowed. The standalone dispatches through its
    # guided account (seat router-api) since 12-18, and those rows are its spend history, kept like the rest of the
    # ledger. `account` holds the account's label (generated, e.g. "LLM Router") and `account_id` its id, which specpulse
    # never reads back (agent/tokens.py groups by label; web/model_accounts.py only avoids reusing a label). The clone
    # has no model_accounts row (SOURCE_ONLY), so the id refers to nothing. Any other state is refused (quiet() already
    # refuses a held reservation). A label the clone keeps also makes a later account in the workspace take the next
    # free label ("LLM Router 2"); the workspace's own ledger rows are the source's subset (spend_writes), so no hosted
    # label is lost.
    for sql, why in (("select count(*) from run_requests where model_account is not null or account_actor is not null",
                      "run requests bound to a model account"),
                     ("select count(*) from token_spend where account_id is not null and state is not 'settled'",
                      "unsettled token spend bound to an account"),
                     ("select count(*) from workspace_setup", "a guided setup row"),
                     ("select count(*) from api_budget where limit_cents is not null", "a monthly API limit"),
                     ("select count(*) from token_budget where ceiling is not null", "a token ceiling")):
        c.execute(sql).fetchone()[0] == 0 or refuse(f"the source has {why}")
    bound = c.execute("select count(*), count(distinct account) from token_spend "
                      "where account_id is not null and state = 'settled'").fetchone()
    print(f"source token spend bound to an account: {bound[0]} settled row(s), {bound[1]} label(s), kept as history")


def source_names(c):
    """The source's guided connection bindings and its account secret names (not secrets, but the source's own), as
    needles: (bindings, secret names). Short ones are not usable needles and are left to the table clearing."""
    def usable(sql):
        return [x.encode() for (x,) in c.execute(sql) if isinstance(x, str) and len(x) >= MIN_SECRET]
    return usable("select binding from workspace_connections"), usable("select secret_name from model_accounts")


def source_values(c):
    """The source's password hashes, stored ciphertexts, Metrics MCP key verifiers and MCP instance id, as needles (the
    plaintexts are scan's)."""
    v = [r[0] for r in c.execute("select password_hash from users where length(password_hash) > 0")]
    v += [r[0] for r in c.execute("select ciphertext from secrets")]
    v += mcp_values(c)
    v = [bytes(x) if isinstance(x, (bytes, memoryview)) else str(x).encode() for x in v]
    return [x for x in v if len(x) >= MIN_SECRET]


def mcp_values(c):
    """The source's Metrics MCP key verifiers (32 bytes each) and its instance id: what binds a key to the source."""
    v = [r[0] for r in c.execute("select verifier from mcp_keys")]
    v += [r[0] for r in c.execute("select instance from mcp_config")]
    return v


def settings_report(c, carry):
    """Field NAMES only: which source settings fields the carried hosted values replace."""
    sj = json.loads(c.execute("select json from settings where class = 'judgement'").fetchone()[0])
    cols, rows = carry["judgement"]
    hj = json.loads(dict(zip(cols, rows[0]))["json"])
    so = json.loads(c.execute("select json from settings where class = 'operational'").fetchone()[0])
    print("settings: judgement row carried from the workspace; source fields it differs in:",
          sorted(k for k in set(sj) | set(hj) if sj.get(k) != hj.get(k)))
    print("settings: operational from the source, but", list(OPERATIONAL_CARRY), "carried; the carried ones differ:",
          sorted(k for k in OPERATIONAL_CARRY if so.get(k) != carry["operational"][k]))


def transform(S, ucols, urows, carry, target_gen):
    """sanitize's one transaction on work.db, unchanged in substance since 12-18; a function since 2026-12-23 so
    test_mcp_transform.py runs these exact statements on the image's real schema and triggers. The workspace's users
    replace the source's FIRST, then SOURCE_ONLY is cleared: 0034's triggers on users write mcp_keys and mcp_audit
    while the source's users are deleted, and those rows go with the clearing. Then the CARRIED tables are refilled
    from the workspace (delete and insert: no UPDATE trigger fires on mcp_config), the judgement row and the
    operational fields are carried, and secret_generation moves past both sides'."""
    S.execute("begin immediate")
    try:
        S.execute("delete from users")
        S.executemany(f"insert into users({','.join(qi(x) for x in ucols)}) values({','.join('?' * len(ucols))})", urows)
        for name in SOURCE_ONLY:
            S.execute(f"delete from {qi(name)}")
        for name in CARRIED_TABLES:
            cols, rows = carry[name]
            S.execute(f"delete from {qi(name)}")
            S.executemany(f"insert into {qi(name)}({','.join(qi(x) for x in cols)}) values({','.join('?' * len(cols))})", rows)
        cols, rows = carry["judgement"]
        S.execute("delete from settings where class = 'judgement'").rowcount == 1 or refuse("judgement row")
        S.executemany(f"insert into settings({','.join(qi(x) for x in cols)}) values({','.join('?' * len(cols))})", rows)
        ops = S.execute("select json from settings where class = 'operational'").fetchall()
        len(ops) == 1 or refuse(f"operational settings rows {len(ops)}")
        op = json.loads(ops[0][0])
        op.update(carry["operational"])
        S.execute("update settings set json = ? where class = 'operational'", (json.dumps(op),)).rowcount == 1 or refuse("op update")
        g = S.execute("select n from secret_generation where id = 1").fetchone()
        g or refuse("secret_generation row")
        S.execute("update secret_generation set n = ? where id = 1", (max(g[0], target_gen) + 1,))
        S.execute("commit")
    except BaseException:
        S.execute("rollback")
        raise


def cmd_sanitize(staged, sanitized, manifest, want):
    """Helper pod, app at 0 replicas. staged.db (untouched; digest must be `want`) -> work.db (byte copy, transformed)
    -> sanitized.db (fresh VACUUM INTO) + manifest.json. Re-runnable after a failure."""
    stage = check_stage(Path(staged).parent)
    (staged == str(stage / "staged.db") and sanitized == str(stage / "sanitized.db")
     and manifest == str(stage / "manifest.json")) or refuse("paths")
    for p in (sanitized, manifest, stage / "smoke-ok", stage / "state.json", stage / "before"):
        os.path.lexists(p) and refuse(f"{Path(p).name} exists: prepare a new stage")
    is_hex64(want) or refuse("expected digest")
    real_file(staged)
    no_sidecars(staged)
    sha256(staged) == want or refuse("staged copy digest is not the snapshot's")
    ready, founder = registry_members()
    checkpoint_workspace()
    ucols, urows, users_digest, target_gen, page, target_schema, carry = target_state(ready, founder)
    target_digest = sha256(WS / "app.db")

    work = str(stage / "work.db")
    for s in ("",) + SIDECARS:
        Path(work + s).unlink(missing_ok=True)
    shutil.copyfile(staged, work)
    os.chmod(work, 0o600)
    c = ro(work, immutable=True)
    p = quiet(c, integrity=True)
    p and refuse("staged copy not quiet: " + "; ".join(p))
    if schema(c) != target_schema:
        a, b = {r[1]: r for r in schema(c)}, {r[1]: r for r in target_schema}
        refuse(f"schema differs from the workspace's: {sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))}")
    c.execute("pragma page_size").fetchone()[0] == page or refuse("page sizes differ")
    {r[0] for r in c.execute("select class from settings")} == SETTINGS_CLASSES or refuse("settings classes")
    source_bindings(c)
    # offline, on the checkpointed workspace: no hosted write may have appeared outside HOSTED_OWNED_OK since precheck
    print("hosted writes (three-way, against the migrated BASE), offline:")
    t, b = ro(WS / "app.db", immutable=True), open_base(stage)
    check_writes(t, c, b, want)
    t.close()
    b.close()
    c.close()

    S = sqlite3.connect(work, isolation_level=None)
    S.execute("pragma secure_delete = on")
    S.execute("pragma secure_delete").fetchone()[0] == 1 or refuse("secure_delete")
    gone = [r[0] for r in S.execute("select password_hash from users where length(password_hash) > 0")]
    gone += [r[0] for r in S.execute("select ciphertext from secrets")]
    gone += mcp_values(S)  # 2026-12-23
    gone = [bytes(g) if isinstance(g, (bytes, memoryview)) else str(g).encode() for g in gone]
    carried_names = {r[0] for r in carry["secrets"][1]}
    # the source's guided connection binding and account secret names (precheck scanned them logically on the staged
    # copy outside the cleared tables); a name the workspace carries itself is not the source's
    bindings, names = source_names(S)
    gone += bindings + [x for x in names if x.decode() not in carried_names]
    before = counts(S)
    transform(S, ucols, urows, carry, target_gen)
    after = counts(S)
    changed = sorted(t for t in after if before.get(t) != after[t])
    bad = [t for t in changed if t not in CLEARED]
    bad and refuse(f"unexpected count changes {bad}")
    S.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("integrity after transform")
    S.execute("pragma foreign_key_check").fetchall() and refuse("foreign keys")
    S.execute("insert into chunk_fts(chunk_fts) values('integrity-check')")
    for name in CARRIED_TABLES:
        table_rows(S, name) == carry[name] or refuse(f"{name} not as carried")
    jcols = carry["judgement"][0]
    S.execute(f"select {','.join(qi(x) for x in jcols)} from settings where class = 'judgement'").fetchall() == carry["judgement"][1] or refuse("judgement not as carried")
    from specpulse import config
    settings = config.load_settings(S)
    o = settings.operational
    all(getattr(o, f) == v for f, v in carry["operational"].items()) or refuse("effective operational settings")
    errors = config.validate_settings(settings) + config.validate_sources(settings)
    errors and refuse(f"settings validation: {len(errors)} error(s)")
    t0 = time.monotonic()
    S.execute("VACUUM INTO ?", (sanitized,))
    S.close()
    os.chmod(sanitized, 0o600)
    W = sqlite3.connect(sanitized, isolation_level=None)
    W.execute("pragma journal_mode = wal").fetchone()[0] == "wal" or refuse("journal mode")
    W.close()
    no_sidecars(sanitized)
    v = ro(sanitized, immutable=True)
    counts(v) == after or refuse("sanitized counts")
    v.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("sanitized integrity")
    hashlib.sha256(repr(v.execute(f"select {','.join(qi(x) for x in ucols)} from users order by id").fetchall()).encode()).hexdigest() == users_digest or refuse("sanitized users")
    v.close()
    present(sanitized, gone) and refuse("deleted secret bytes still present in the sanitized file")
    for s in ("",) + SIDECARS:
        Path(work + s).unlink(missing_ok=True)
    digest = sha256(sanitized)
    write_durable(manifest, json.dumps({
        "stamp_digest": want, "digest": digest, "counts": after, "users": len(urows), "users_digest": users_digest,
        "target_digest": target_digest, "founder_sha": hashlib.sha256(founder.encode()).hexdigest(),
        "secrets": sorted(carried_names), "operational": carry["operational"], "carry_digest": carry_digest(carry)}))
    fsync_path(sanitized)
    print(f"changed {changed} | users {len(urows)} | carried secrets {sorted(carried_names)} | "
          f"deleted values checked {len(gone)}: absent")
    print(f"runs {after['runs']} | requirements {after['requirements']} | ci_cases {after['ci_cases']} | "
          f"vacuum {time.monotonic() - t0:.1f} s | size {Path(sanitized).stat().st_size} B")
    print("SANITIZE OK", digest)


def cmd_smoke(stage):
    """Helper pod: on a throwaway copy, build the workspace app through the hosted runtime's own path
    (Workspaces.acquire, workspace_credentials, SPECPULSE_UI=all) and GET every parameterless route as the founder;
    then one real scheduler tick with a runner that refuses to run. Records the clone digest in smoke-ok."""
    os.environ["SPECPULSE_UI"] = "all"
    import asyncio
    import logging
    logging.disable(logging.CRITICAL)  # as production does: library log lines could carry values
    from specpulse.agent.credentials import workspace_credentials
    from specpulse.hosted.runtime import Workspaces
    from specpulse.scheduler import Scheduler
    stage = check_stage(stage)
    m = json.loads((stage / "manifest.json").read_text())
    sanitized = stage / "sanitized.db"
    sha256(sanitized) == m["digest"] or refuse("sanitized digest changed")
    root = stage / "smoke"
    if os.path.lexists(root):
        shutil.rmtree(root)
    (root / REALM).mkdir(mode=0o700, parents=True)
    copy = root / REALM / "app.db"
    no_sidecars(sanitized)
    shutil.copyfile(sanitized, copy)  # a byte copy: VACUUM INTO from a read-only connection fails on 0028 (cmd_snapshot)
    os.chmod(copy, 0o600)
    # The carried secrets are encrypted under the gateway's workspace key, which this helper does not hold (smoke uses
    # a random root). Rendering decrypts every stored secret (render.protected), so remove them from THIS throwaway copy;
    # the real key is checked after the window (run.sh postcheck: secret-check).
    X = sqlite3.connect(copy, isolation_level=None)
    X.execute("delete from secrets")
    X.close()
    # A page the workspace set to 'off' answers 404 to everyone, admins included (specpulse web/page_access.py). A
    # required page set exactly 'off' must answer 404; any other mode keeps the strict 200. 2026-12-18: the owner turned
    # Validation off on specpulse.ai before the window and kept it ("Keep it off, continue").
    off = {"/" + page for page, mode in ro(copy).execute("select page, mode from page_access") if mode == "off"}
    ready, founder = registry_members()
    hashlib.sha256(founder.encode()).hexdigest() == m["founder_sha"] or refuse("founder changed")
    u = ro(copy).execute("select id, session_epoch from users where username = ?", (founder,)).fetchone()
    u or refuse("founder row in copy")
    spaces = Workspaces(root, os.urandom(32), scheduled=False)
    app = spaces.acquire(REALM)
    session = {}
    def walk(routes, prefix=""):  # FastAPI keeps included routers as _IncludedRouter entries without a path
        for r in routes:
            if type(r).__name__ == "_IncludedRouter":
                yield from walk(r.original_router.routes, prefix + (getattr(r.include_context, "prefix", "") or ""))
            elif "GET" in (getattr(r, "methods", None) or ()):
                yield prefix + r.path
    paths = sorted({p for p in walk(app.routes) if "{" not in p and not p.startswith("/static")})

    async def get(path):
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "https",
                 "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": [(b"host", b"specpulse.ai"), (b"accept", b"text/html,application/json")],
                 "client": ("127.0.0.1", 1), "server": ("specpulse.ai", 443),
                 # the gateway's session middleware provides scope["session"]; it sets these three on request.state
                 "session": session,
                 "state": {"identity": {"id": u[0], "epoch": u[1], "role": "admin", "email": ""},
                           "workspace": "smoke", "revoke": lambda *a, **k: None}}
        out = {"status": None, "body": b"", "type": ""}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                out["type"] = dict(msg.get("headers", [])).get(b"content-type", b"").decode().split(";")[0].strip()
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")
        try:
            with workspace_credentials(app.state.credentials):
                await asyncio.wait_for(app(scope, receive, send), 60)
        except Exception as exc:  # noqa: BLE001 - the type only
            return type(exc).__name__, b"", ""
        return out["status"], out["body"], out["type"]

    async def main():
        return {p: await get(p) for p in paths}
    try:
        res = asyncio.run(main())
    finally:
        spaces.release(REALM)
    problems = [p for p in SMOKE_REQUIRED if p not in res]
    def body_ok(body, ctype):
        if ctype == "text/html":
            return b"</html>" in body
        if ctype == "application/json":
            try:
                json.loads(body)
                return True
            except ValueError:
                return False
        return ctype == "text/css" and len(body) > 0

    # strict for the pages that matter (200 and the body its type promises) and /login (404); every other route only
    # has to answer without an exception and below 500 (a guard's 404 or a redirect is data-dependent, not a fault)
    for p, (s, body, ctype) in sorted(res.items()):
        note = ""
        if p in SMOKE_EXPECT:
            ok = s == SMOKE_EXPECT[p]
        elif p in SMOKE_REQUIRED and p in off:
            ok, note = s == 404, " (page_access off: 404 expected)"
        elif p in SMOKE_REQUIRED:
            ok = s == 200 and body_ok(body, ctype)
        else:
            ok = isinstance(s, int) and s < 500
        print(f"  {p} {s} {ctype or '-'} {'ok' if ok else 'FAIL'}{note}")
        ok or problems.append(p)

    class NoRun:
        def __getattr__(self, name):
            raise RuntimeError("the scheduler tried to run something")
    tick = Scheduler(copy, NoRun()).tick()
    st = ro(copy).execute("select cron from scheduler_state where id = 1").fetchone()
    cron = m["operational"]["schedule_cron"]
    # the first tick after the scheduler state was cleared records the carried schedule and fires nothing
    (tick.action == ("idle" if cron else "off") and st is not None and st[0] == cron) or problems.append(f"scheduler tick {tick.action}")
    print("scheduler tick:", tick.action)
    spaces.close()
    shutil.rmtree(root)
    if problems:
        print("SMOKE FAIL", problems)
        sys.exit(1)
    write_durable(stage / "smoke-ok", m["digest"])
    print("SMOKE OK", len(res), "routes")


def invariants(path, m):
    v = ro(path, immutable=True)
    c = counts(v)
    c == m["counts"] or refuse("counts differ from the manifest")
    all(c[t] == 0 for t in SOURCE_ONLY if t != "secrets") or refuse("cleared tables")
    sorted(r[0] for r in v.execute("select name from secrets")) == m["secrets"] or refuse("secrets are not the carried ones")
    v.execute("select count(*) from users where length(password_hash) > 0").fetchone()[0] == 0 or refuse("password hashes")
    op = json.loads(v.execute("select json from settings where class = 'operational'").fetchone()[0])
    all(op.get(f) == x for f, x in m["operational"].items()) or refuse("operational settings")
    v.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("integrity")
    v.close()


def cmd_install(stage):
    """Helper pod, app at 0 replicas. The workspace path never lacks a complete database: the original is COPIED to
    before/ (durably), then the verified clone replaces it in one os.replace()."""
    stage = check_stage(stage)
    sanitized, before = stage / "sanitized.db", stage / "before"
    os.path.lexists(stage / "state.json") and refuse("this stage already ran install: use status / rollback")
    m = json.loads((stage / "manifest.json").read_text())
    is_hex64(m["digest"]) or refuse("manifest digest")
    (stage / "smoke-ok").read_text().strip() == m["digest"] or refuse("no successful smoke for this clone")
    real_file(sanitized)
    sha256(sanitized) == m["digest"] or refuse("sanitized digest changed")
    invariants(sanitized, m)
    ready, founder = registry_members()
    hashlib.sha256(founder.encode()).hexdigest() == m["founder_sha"] or refuse("founder changed")
    checkpoint_workspace()
    _c, _r, users_digest, *_ = target_state(ready, founder)
    users_digest == m["users_digest"] or refuse("workspace users changed since sanitize")
    sha256(WS / "app.db") == m["target_digest"] or refuse("workspace changed since sanitize")
    os.path.lexists(before) and refuse("before/ exists")
    before.mkdir(mode=0o700)
    shutil.copyfile(WS / "app.db", before / "app.db")
    os.chmod(before / "app.db", 0o600)
    fsync_path(before / "app.db")
    sha256(before / "app.db") == m["target_digest"] or refuse("copy of the original differs")
    write_durable(before / "digest", m["target_digest"])
    fsync_path(stage)
    write_durable(stage / "state.json", json.dumps({"phase": "publishing", "clone": m["digest"], "original": m["target_digest"]}))
    no_sidecars(WS / "app.db")
    os.replace(sanitized, WS / "app.db")
    fsync_path(WS)
    fsync_path(stage)
    got = sha256(WS / "app.db")
    got == m["digest"] or refuse("installed digest differs (run status)")
    write_durable(stage / "state.json", json.dumps({"phase": "published", "clone": m["digest"], "original": m["target_digest"]}))
    print("INSTALL OK", m["digest"], "| original kept in before/")


def cmd_rollback(stage):
    """Helper pod, app at 0 replicas, ONLY while the workspace is still exactly the installed clone (no use since)."""
    stage = check_stage(stage)
    s = json.loads((stage / "state.json").read_text())
    s["phase"] in ("publishing", "published") or refuse(f"phase {s['phase']}")
    before = stage / "before"
    real_dir(before)
    want = (before / "digest").read_text().strip()
    (is_hex64(want) and want == s["original"]) or refuse("before/digest")
    sha256(before / "app.db") == want or refuse("before/app.db digest")
    no_sidecars(WS / "app.db")
    cur = sha256(WS / "app.db")
    if cur == want:
        print("the original is already in place")
    else:
        cur == s["clone"] or refuse("the workspace is neither the clone nor the original: it changed after install; "
                                    "restoring would discard that, an owner decision")
        tmp = WS / ".app.db.rollback"
        os.path.lexists(tmp) and refuse("rollback temp exists")
        shutil.copyfile(before / "app.db", tmp)
        os.chmod(tmp, 0o600)
        fsync_path(tmp)
        sha256(tmp) == want or refuse("rollback copy digest")
        os.replace(tmp, WS / "app.db")
        fsync_path(WS)
    sha256(WS / "app.db") == want or refuse("restored digest")
    write_durable(stage / "state.json", json.dumps({**s, "phase": "rolled-back"}))
    print("ROLLBACK OK", want, "| a retry needs a new stage (new STAMP)")


def cmd_status(stage):
    """Which database is in the workspace path now, for recovery after an interruption."""
    stage = check_stage(stage)
    s = json.loads((stage / "state.json").read_text()) if (stage / "state.json").exists() else {"phase": "none"}
    m = json.loads((stage / "manifest.json").read_text()) if (stage / "manifest.json").exists() else {}
    cur = sha256(WS / "app.db") if (WS / "app.db").exists() else None
    which = ("missing" if cur is None else "clone" if cur == m.get("digest") else
             "original" if cur == m.get("target_digest") else "neither (changed or migrated)")
    side = [x for x in SIDECARS if os.path.lexists(str(WS / "app.db") + x)]
    # 2026-12-23: the two states an interrupted install or rollback can leave, which phase alone does not show
    yes = lambda p: "yes" if os.path.lexists(p) else "no"
    print("phase", s["phase"], "| workspace db:", which, "| sidecars", side, "| before/", yes(stage / "before"),
          "| rollback temp", yes(WS / ".app.db.rollback"))


def cmd_postcheck(stage, started):
    """Web container, app running again: the installed clone, opened, scheduler ticked after this pod started."""
    from datetime import datetime
    stage = Path(stage)
    STAGE_RE.fullmatch(str(stage)) or refuse("stage path")
    m = json.loads((stage / "manifest.json").read_text())
    json.loads((stage / "state.json").read_text())["phase"] == "published" or refuse("not published")
    c = ro(WS / "app.db")
    c.execute("begin")
    got = counts(c)
    migrations(c) == image_migrations() or refuse("migrations")
    diff = sorted(t for t in got if got[t] != m["counts"].get(t) and t not in ("users", "scheduler_state"))
    diff and refuse(f"counts differ {diff}")
    got["users"] >= m["users"] or refuse("users lost")
    (got["run_lease"], got["seat_parks"]) == (0, 0) or refuse("lease/parks")
    # 2026-12-20: the copied queue arrived as pinned, nothing has taken it, and no other job is open (this transaction)
    require_queue(c)
    sorted(r[0] for r in c.execute("select name from secrets")) == m["secrets"] or refuse("secrets are not the carried ones")
    ready, founder = registry_members()
    r = c.execute("select role from users where username = ?", (founder,)).fetchone()
    (r is not None and r[0] == "admin") or refuse("founder row")
    cron = m["operational"]["schedule_cron"]
    require_paused(cron)
    st = c.execute("select cron, since from scheduler_state where id = 1").fetchone()
    (st is not None and st[0] == cron) or refuse("scheduler has not recorded the carried schedule")
    datetime.fromisoformat(st[1]) >= datetime.fromisoformat(started.replace("Z", "+00:00")) or refuse("scheduler state older than this pod")
    c.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("integrity")
    c.execute("commit")
    print(f"runs {got['runs']} | requirements {got['requirements']} | users {got['users']} | secrets {m['secrets']} | "
          f"scheduler ticked since start, schedule {cron!r} recorded")
    print("POSTCHECK OK")


def cmd_rm(path):
    """Remove one of this procedure's own temp files: the source snapshot, or staged.db."""
    p = Path(path)
    (SNAP_RE.fullmatch(path) or (STAGE_RE.fullmatch(str(p.parent)) and p.name == "staged.db")) or refuse("not a clone temp path")
    if os.path.lexists(p):
        real_file(p)
        p.unlink()
    for s in SIDECARS:
        Path(path + s).unlink(missing_ok=True)
    os.path.lexists(p) and refuse("still present")
    print("removed", p.name)


def cmd_cleanup(stage):
    """After postcheck: staged.db, work.db and the smoke tree. before/, manifest.json and state.json stay."""
    stage = check_stage(stage)
    for name in ("staged.db", "work.db", "base.db"):
        for s in ("",) + SIDECARS:
            (stage / (name + s)).unlink(missing_ok=True)
    (stage / "base.sha256").unlink(missing_ok=True)
    if os.path.lexists(stage / "smoke"):
        shutil.rmtree(stage / "smoke")
    left = sorted(set(os.listdir(stage)) - {"before", "manifest.json", "state.json", "smoke-ok"})
    left and refuse(f"left in the stage: {left}")
    print("CLEANUP OK: kept before/, manifest.json, state.json")


def cmd_mkstage(stage):
    """2026-12-23: the transfer's stage, new and private. clone.py makes it, so this code too is checked in the pod (it
    was an inline command from the run host: plan 2026-12-23, "The workstation's RAM defect")."""
    STAGE_RE.fullmatch(str(stage)) or refuse("stage path")
    os.path.lexists(stage) and refuse("stage exists")
    os.mkdir(stage, 0o700)
    real_dir(stage)
    print("stage made", Path(stage).name)


def cmd_empty(stage):
    """2026-12-23, after a failed transfer's staged.db is removed: nothing of this stage is left, in it or beside it. A
    changed redirection in the receiver's command (shell text from the run host) could have written the copy under
    another name there: 'ctaged.db' in the stage, or '.clone-<STAMP>?staged.db' beside it."""
    stage = check_stage(stage)
    inside = sorted(os.listdir(stage))
    beside = sorted(n for n in os.listdir(stage.parent) if n.startswith(stage.name) and n != stage.name)
    (inside or beside) and refuse(f"left: in the stage {inside}, beside it {beside}")
    print("stage empty", stage.name)


def fd_links(pid):
    out = []
    for f in os.listdir(f"/proc/{pid}/fd"):
        try:
            out.append(os.readlink(f"/proc/{pid}/fd/{f}"))
        except (FileNotFoundError, ProcessLookupError):
            pass  # closed meanwhile
    return out


def cmd_busy():
    """2026-12-23, read-only (crash recovery): may a step of this procedure still be running in this container? Any
    other process that runs under run.sh's bootstrap, names a stage path (the transfer's receiver) or holds a file under
    one open. A process whose details cannot be read counts as running. A zombie whose stat shows one thread has ended:
    it runs nothing and holds no file, and its fd directory cannot be read, so it is skipped. Containers whose pid 1 is
    not an init (dsh's is node; the app's is Python) keep orphans as zombies for good. A zombie leader whose other
    threads still run counts as running: its own fd directory and cmdline say nothing about theirs."""
    me, mark = os.getpid(), str(DATA) + "/.clone-"
    found = []
    for p in sorted((x for x in os.listdir("/proc") if x.isdigit()), key=int):
        if int(p) == me:
            continue
        try:
            st = Path(f"/proc/{p}/stat").read_bytes().rsplit(b")", 1)[-1].split()
            if st[:1] == [b"Z"]:  # st[17] is stat field 20, num_threads, from the same read
                if st[17:18] != [b"1"]:
                    found.append(f"{p} (a zombie leader with live threads)")
                continue
            argv = Path(f"/proc/{p}/cmdline").read_bytes().split(b"\0")
            fds = fd_links(p)
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended meanwhile
        except PermissionError:
            found.append(f"{p} (unreadable)")
            continue
        boot = len(argv) > 2 and argv[2].startswith(b"def _boot():")
        if boot or any(mark.encode() in a for a in argv) or any(f.startswith(mark) for f in fds):
            what = argv[4] if boot and len(argv) > 4 else argv[0]
            found.append(f"{p} {what.decode(errors='replace')}")
    for f in found:
        print("busy pid", f)
    found and refuse(f"{len(found)} process(es) of this procedure may still be running")
    print("idle")


COMMANDS = {"gate": cmd_gate, "expect": cmd_expect, "migcheck": cmd_migcheck, "snapshot": cmd_snapshot, "digest": cmd_digest, "free": cmd_free,
            "size": cmd_size, "scan": cmd_scan, "pending": cmd_pending, "base": cmd_base, "precheck": cmd_precheck,
            "sanitize": cmd_sanitize, "smoke": cmd_smoke, "install": cmd_install, "rollback": cmd_rollback,
            "status": cmd_status, "postcheck": cmd_postcheck, "rm": cmd_rm, "cleanup": cmd_cleanup,
            "mkstage": cmd_mkstage, "empty": cmd_empty, "busy": cmd_busy}

if __name__ == "__main__":
    try:
        COMMANDS[sys.argv[1]](*sys.argv[2:])
    except Refuse as exc:
        print("REFUSE:", exc)
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001 - the type and this script's line only; messages can carry values
        import traceback
        lines = [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename in ("<stdin>", __file__)]
        print("ERROR:", type(exc).__name__, "at clone.py line", lines[-1] if lines else "?")
        sys.exit(1)
