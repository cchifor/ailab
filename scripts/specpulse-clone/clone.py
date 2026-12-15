"""Clone the standalone specpulse.chifor.me database into the hosted kartra.com workspace
(plans/2026-12-14-specpulse-standalone-clone-plan.md; record docs/runbooks/specpulse-standalone-clone-20261214.md).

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
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import zlib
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
# Tables an untouched hosted workspace may hold rows in. Anything else means it is in use: refuse.
TARGET_ALLOWED = {"scheduler_state", "schema_migrations", "secret_generation", "unclear_restoration", "users"}
# Files a workspace directory may hold (no api-key: the clone must not inherit or find a seat credential).
WS_FILES = {"app.db", "app.db-wal", "app.db-shm", "seats.toml"}
# The only tables whose row counts the transformation may change.
CLEARED = {"users", "secrets", "seat_parks", "run_lease", "scheduler_state"}
SETTINGS_CLASSES = {"judgement", "operational", "retrieval", "scoring", "sources"}
REQUEST_TABLES = ("run_requests", "validation_requests", "insight_requests", "test_review_requests")
TERMINAL_JOBS = ("done", "failed", "superseded")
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


def quiet(c, *, integrity):
    """Inside ONE read transaction: nothing running, leased, pending, started, in flight or unsettled. Returns problems."""
    c.execute("begin")
    try:
        p = []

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
        k = n("select count(*) from jobs where state not in (?, ?, ?)", *TERMINAL_JOBS)
        k and p.append(f"non-terminal jobs {k}")
        k = n("select count(*) from validation_calls where settled = 0")
        k and p.append(f"unsettled validation calls {k}")
        k = n("select count(*) from agent_calls where state in ('prepared', 'sent')")
        k and p.append(f"agent calls in flight {k}")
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
    print(f"GATE {mode} QUIET (historical lost agent calls: {lost})")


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


def cmd_snapshot(src, dst, deadline_s="900"):
    """VACUUM INTO from a mode=ro connection, watched: free space, WAL growth and time are bounded; a stopped copy is
    removed. mode=ro may create the source's -shm/-wal if absent (the running app has them open already)."""
    SNAP_RE.fullmatch(dst) or refuse("snapshot path")
    os.path.lexists(dst) and refuse("snapshot exists")
    size = db_bytes(src)
    free_bytes(DATA) >= size + (1 << 30) or refuse("free space before snapshot")
    wal = Path(src + "-wal")
    w0 = wal.stat().st_size if wal.exists() else 0
    c = ro(src)
    why, done = [], threading.Event()

    def watch():
        t0 = time.monotonic()
        while not done.wait(2):
            w = wal.stat().st_size if wal.exists() else 0
            reason = ("free space below 1 GiB" if free_bytes(DATA) < (1 << 30) else
                      "source WAL above 2 GiB" if w > (2 << 30) else
                      "deadline" if time.monotonic() - t0 > float(deadline_s) else None)
            if reason:
                why.append(reason)
                c.interrupt()
                return
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    t0 = time.monotonic()
    kept = False
    try:  # any failure (watchdog, disk full, ...) removes the partial copy: the live app shares this volume
        try:
            c.execute("VACUUM INTO ?", (dst,))
        except sqlite3.OperationalError:
            if not why:
                raise
        finally:
            done.set()
            t.join()
            c.close()
        why and refuse("snapshot stopped: " + why[0] + "; partial copy removed")
        os.chmod(dst, 0o600)
        real_file(dst)
        kept = True
    finally:
        if not kept:
            for s in ("",) + SIDECARS:
                Path(dst + s).unlink(missing_ok=True)
    w1 = wal.stat().st_size if wal.exists() else 0
    print(f"snapshot {Path(dst).stat().st_size} B in {time.monotonic() - t0:.1f} s | source wal {w0 >> 20} -> {w1 >> 20} MiB")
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


def logical_hits(c, needles):
    """Values (any table, any column) containing a needle, as stored or after zlib inflation (in full), the
    application's only compression. Covers values split across overflow pages, which a byte scan can miss."""
    hits = 0
    over = max(len(x) for x in needles) - 1
    for t in tables(c):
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


def cmd_scan(snapshot):
    """Source pod only: are the source's own credentials in plain text anywhere in the snapshot? The same values the
    standalone app protects: its stored secrets, the key files, the Fernet key, the session secret and its hex."""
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
    for v in SecretStore.from_env(ro(snapshot, immutable=True)).values():
        add("db-secret", v)
    for d in KEY_DIRS:
        for f in sorted(d.glob("*")) if d.is_dir() else []:
            if f.is_file() and f.suffix != ".toml":  # seats.toml is configuration (paths, names), not a credential
                add_file(f.read_text(errors="replace"))
    if (DATA / "api-key").is_file():
        add_file((DATA / "api-key").read_text(errors="replace"))
    short and refuse(f"{short} credential value(s) shorter than {MIN_SECRET}: not scanned, decide first")
    # the source keeps its GitHub token in the database and its router key in a file: a scan without both is no scan
    (labels.get("db-secret", 0) >= 1 and labels.get("key-file", 0) >= 1) or refuse(f"expected credentials not found: {labels}")
    t0 = time.monotonic()
    physical = present(snapshot, values)
    logical = logical_hits(ro(snapshot, immutable=True), values)
    print("scan values", labels, "| physical match", physical, "| values containing one", logical,
          f"| {time.monotonic() - t0:.0f} s")
    (physical or logical) and sys.exit(4)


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


def target_state(ready, founder, live=False):
    """The workspace: only its hosted users, every one a ready member, the founder an admin; the expected files.
    Offline (checkpointed) by default; live=True is precheck's online read beside the running app.
    Returns users columns, rows, their digest, secret_generation, page size, schema."""
    st = os.lstat(WS)
    (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()) or refuse("workspace directory: not a plain directory of the app user")
    extra = sorted(set(os.listdir(WS)) - WS_FILES)
    extra and refuse(f"workspace directory holds {len(extra)} unexpected entr(y/ies)")
    real_file(WS / "app.db")
    # offline and just checkpointed: immutable, as a plain mode=ro open would recreate -wal/-shm.
    # live: a normal read-only reader beside the app, which holds the sidecars open already.
    t = ro(WS / "app.db", immutable=not live)
    c = counts(t)
    data = sorted(k for k, n in c.items() if n and k not in TARGET_ALLOWED)
    data and refuse(f"workspace holds data in {data}")
    migrations(t) == image_migrations() or refuse("workspace migration set")
    cols = [r[1] for r in t.execute("pragma table_info(users)")]
    rows = t.execute(f"select {','.join(qi(x) for x in cols)} from users order by id").fetchall()
    for u in (dict(zip(cols, r)) for r in rows):
        (u["password_hash"] == b"" and u["username"] in ready) or refuse("a workspace user is not a ready hosted member")
    [dict(zip(cols, r))["role"] for r in rows if dict(zip(cols, r))["username"] == founder] == ["admin"] or refuse("founder row / role")
    g = t.execute("select n from secret_generation where id = 1").fetchone()
    out = cols, rows, hashlib.sha256(repr(rows).encode()).hexdigest(), (g[0] if g else 0), \
        t.execute("pragma page_size").fetchone()[0], schema(t)
    t.close()
    return out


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
    _c, rows, _d, _g, page, target_schema = target_state(ready, founder, live=True)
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
    from specpulse import config
    settings = config.load_settings(c)
    errors = config.validate_settings(settings) + config.validate_sources(settings)
    errors and refuse(f"settings validation: {len(errors)} error(s)")
    c.close()
    print(f"PRECHECK OK | workspace users {len(rows)} | schema objects {len(target_schema)} equal | page {page} | "
          f"settings valid | foreign keys ok")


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
    ucols, urows, users_digest, target_gen, page, target_schema = target_state(ready, founder)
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
    c.close()

    S = sqlite3.connect(work, isolation_level=None)
    S.execute("pragma secure_delete = on")
    S.execute("pragma secure_delete").fetchone()[0] == 1 or refuse("secure_delete")
    gone = [r[0] for r in S.execute("select password_hash from users where length(password_hash) > 0")]
    gone += [r[0] for r in S.execute("select ciphertext from secrets")]
    gone = [bytes(g) if isinstance(g, (bytes, memoryview)) else str(g).encode() for g in gone]
    before = counts(S)
    S.execute("begin immediate")
    try:
        S.execute("delete from users")
        S.executemany(f"insert into users({','.join(qi(x) for x in ucols)}) values({','.join('?' * len(ucols))})", urows)
        for t in ("secrets", "seat_parks", "run_lease", "scheduler_state"):
            S.execute(f"delete from {t}")
        ops = S.execute("select json from settings where class = 'operational'").fetchall()
        len(ops) == 1 or refuse(f"operational settings rows {len(ops)}")
        op = json.loads(ops[0][0])
        op["schedule_cron"] = ""
        op["contributors_visibility"] = "admins"
        S.execute("update settings set json = ? where class = 'operational'", (json.dumps(op),)).rowcount == 1 or refuse("op update")
        g = S.execute("select n from secret_generation where id = 1").fetchone()
        g or refuse("secret_generation row")
        S.execute("update secret_generation set n = ? where id = 1", (max(g[0], target_gen) + 1,))
        S.execute("commit")
    except BaseException:
        S.execute("rollback")
        raise
    after = counts(S)
    changed = sorted(t for t in after if before.get(t) != after[t])
    bad = [t for t in changed if t not in CLEARED]
    bad and refuse(f"unexpected count changes {bad}")
    S.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("integrity after transform")
    S.execute("pragma foreign_key_check").fetchall() and refuse("foreign keys")
    S.execute("insert into chunk_fts(chunk_fts) values('integrity-check')")
    from specpulse import config
    settings = config.load_settings(S)
    o = settings.operational
    (o.schedule_cron == "" and o.contributors_visibility == "admins") or refuse("effective settings")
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
        "target_digest": target_digest, "founder_sha": hashlib.sha256(founder.encode()).hexdigest()}))
    fsync_path(sanitized)
    print(f"changed {changed} | users {len(urows)} | deleted values checked {len(gone)}: absent")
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
    ro(sanitized, immutable=True).execute("VACUUM INTO ?", (str(copy),))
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
        if p in SMOKE_EXPECT:
            ok = s == SMOKE_EXPECT[p]
        elif p in SMOKE_REQUIRED:
            ok = s == 200 and body_ok(body, ctype)
        else:
            ok = isinstance(s, int) and s < 500
        print(f"  {p} {s} {ctype or '-'} {'ok' if ok else 'FAIL'}")
        ok or problems.append(p)

    class NoRun:
        def __getattr__(self, name):
            raise RuntimeError("the scheduler tried to run something")
    tick = Scheduler(copy, NoRun()).tick()
    st = ro(copy).execute("select cron from scheduler_state where id = 1").fetchone()
    (tick.action == "off" and st is not None and st[0] == "") or problems.append(f"scheduler tick {tick.action}")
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
    (c["secrets"], c["seat_parks"], c["run_lease"], c["scheduler_state"]) == (0, 0, 0, 0) or refuse("cleared tables")
    v.execute("select count(*) from users where length(password_hash) > 0").fetchone()[0] == 0 or refuse("password hashes")
    op = json.loads(v.execute("select json from settings where class = 'operational'").fetchone()[0])
    (op.get("schedule_cron") == "" and op.get("contributors_visibility") == "admins") or refuse("operational settings")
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
    print("phase", s["phase"], "| workspace db:", which, "| sidecars", side)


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
    (got["secrets"], got["run_lease"], got["seat_parks"]) == (0, 0, 0) or refuse("secrets/lease/parks")
    ready, founder = registry_members()
    r = c.execute("select role from users where username = ?", (founder,)).fetchone()
    (r is not None and r[0] == "admin") or refuse("founder row")
    st = c.execute("select cron, since from scheduler_state where id = 1").fetchone()
    (st is not None and st[0] == "") or refuse("scheduler has not ticked with the schedule off")
    datetime.fromisoformat(st[1]) >= datetime.fromisoformat(started.replace("Z", "+00:00")) or refuse("scheduler state older than this pod")
    c.execute("pragma integrity_check").fetchone()[0] == "ok" or refuse("integrity")
    c.execute("commit")
    print(f"runs {got['runs']} | requirements {got['requirements']} | users {got['users']} | scheduler ticked since start, schedule off")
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
    for name in ("staged.db", "work.db"):
        for s in ("",) + SIDECARS:
            (stage / (name + s)).unlink(missing_ok=True)
    if os.path.lexists(stage / "smoke"):
        shutil.rmtree(stage / "smoke")
    left = sorted(set(os.listdir(stage)) - {"before", "manifest.json", "state.json", "smoke-ok"})
    left and refuse(f"left in the stage: {left}")
    print("CLEANUP OK: kept before/, manifest.json, state.json")


COMMANDS = {"gate": cmd_gate, "migcheck": cmd_migcheck, "snapshot": cmd_snapshot, "digest": cmd_digest, "free": cmd_free,
            "size": cmd_size, "scan": cmd_scan, "pending": cmd_pending, "precheck": cmd_precheck,
            "sanitize": cmd_sanitize, "smoke": cmd_smoke, "install": cmd_install, "rollback": cmd_rollback,
            "status": cmd_status, "postcheck": cmd_postcheck, "rm": cmd_rm, "cleanup": cmd_cleanup}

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
