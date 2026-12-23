"""clone.py's sanitize transaction (transform) on the REAL schema and triggers of the image it runs in. 2026-12-23,
#2639 review: 0033 and 0034 add triggers on users, settings, mcp_config and mcp_keys, which the synthetic suites lack.
Run in the image the refresh uses, with no network (no build, no secret; only made-up rows):
  docker run --rm --network none -v <this dir>:/w:ro --entrypoint python <image> -I -B /w/test_mcp_transform.py /w
It builds a workspace and a source with the image's own migrate and connections.initialize. The source gets Metrics
MCP state: an enabled policy that lets viewers in, a viewer's personal key, an admin's service key, a step-up attempt,
an audit row and a publication. Then target_state reads the workspace (under CLONE_ROOT), and transform runs on a copy
of the source.
Checks:
- on a second copy, deleting the source's users fires 0034's triggers (the personal key revoked, an audit row added);
- after transform, the four cleared MCP tables are empty, mcp_config is the workspace's row in every column, the users
  are the workspace's, and no count moved outside CLEARED;
- after VACUUM INTO, the source's verifiers and instance id are absent from the bytes (present in the source's, as a
  control);
- a mutant SOURCE_ONLY without mcp_audit leaves the trigger's row, so the emptiness check is live."""
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = tempfile.mkdtemp()
os.environ["CLONE_ROOT"] = ROOT
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)
from specpulse import connections  # noqa: E402
from specpulse.db import connect, migrate  # noqa: E402

fails = 0
MCP_CLEARED = ("mcp_keys", "mcp_step_up", "mcp_audit", "metric_publications")


def check(ok, name, detail=""):
    global fails
    fails += not ok
    print("PASS" if ok else "FAIL", name, "|", str(detail)[:200])


def fresh(path):
    """A database at this image's schema, as the app makes one: migrate, then the hosted's post-migration initialize."""
    db = connect(path)
    migrate(db)
    connections.initialize(db)
    db.commit()
    db.execute("pragma wal_checkpoint(TRUNCATE)")
    db.execute("pragma journal_mode = delete")
    db.close()
    for s in clone.SIDECARS:
        os.path.exists(path + s) and os.remove(path + s)


NOW = 1767000000
USERS = "insert into users(username, password_hash, role, created_at) values (?, ?, ?, '2026-12-01T00:00:00')"

# the workspace: two ready hosted members, the paused schedule, its own (disabled) Metrics MCP policy
WSD = os.path.join(ROOT, "data", "workspaces", clone.REALM)
os.makedirs(WSD, mode=0o700)
W = os.path.join(WSD, "app.db")
fresh(W)
w = sqlite3.connect(W)
w.executemany(USERS, [("oidc-founder", b"", "admin"), ("oidc-member", b"", "viewer")])
w.execute("delete from workspace_setup")  # a new database's guided setup row; the real workspace has none (TARGET_EMPTY)
op = json.loads(w.execute("select json from settings where class = 'operational'").fetchone()[0])
op["schedule_cron"] = ""
w.execute("update settings set json = ? where class = 'operational'", (json.dumps(op),))
w.commit()
w.execute("pragma journal_mode = delete")
w.close()
ucols, urows, users_digest, target_gen, _page, _schema, carry = clone.target_state({"oidc-founder", "oidc-member"},
                                                                                     "oidc-founder")
check(dict(zip(*[carry["mcp_config"][0], carry["mcp_config"][1][0]]))["enabled"] == 0, "the workspace's policy is disabled")

# the source: an enabled policy open to viewers, a service key, a viewer's personal key, an attempt, audit, publication
SRC = os.path.join(ROOT, "source.db")
fresh(SRC)
s = sqlite3.connect(SRC)
s.executemany(USERS, [("src-admin", b"$argon2id$stub-admin", "admin"), ("src-viewer", b"$argon2id$stub-viewer", "viewer")])
admin, viewer = [r[0] for r in s.execute("select id from users where username like 'src-%' order by username")]
s.execute("update mcp_config set enabled = 1, viewers = 1")
KEY = ("insert into mcp_keys(selector, fingerprint, kid, verifier, epoch, label, grants, generation, creator, issued, "
       "expires, viewer_epoch) values (?, ?, 'k1', ?, 'e1', ?, 'runs', 0, ?, ?, ?, ?)")
s.execute(KEY, ("a" * 32, "f" * 16, os.urandom(32), "service", admin, NOW, NOW + 86400, None))
s.execute(KEY, ("b" * 32, "e" * 16, os.urandom(32), "personal", viewer, NOW, NOW + 86400, 0))
s.execute("insert into mcp_step_up values ('attempt-1', ?, ?)", (admin, NOW))
s.execute("insert into mcp_audit(operation, actor, at, action, subject, policy) values ('op-1', ?, ?, 'key-issued', ?, '')",
          (admin, NOW, "a" * 32))
s.execute("insert into metric_publications(family, generation, observed, expires, version, binding, measures) "
          "values ('delivery', 0, ?, ?, 1, 'binding-digest', '{}')", (NOW, NOW + 86400))
s.commit()
instance = s.execute("select instance from mcp_config").fetchone()[0]
s.close()

# the triggers are real: deleting the source's users revokes the personal key and writes an audit row
probe = os.path.join(ROOT, "probe.db")
shutil.copyfile(SRC, probe)
p = sqlite3.connect(probe, isolation_level=None)
a0 = p.execute("select count(*) from mcp_audit").fetchone()[0]
p.execute("delete from users")
a1 = p.execute("select count(*) from mcp_audit").fetchone()[0]
rv = p.execute("select count(*) from mcp_keys where revoked is not null").fetchone()[0]
check(a1 == a0 + 1 and rv == 1, "0034's triggers fire when the source's users are deleted", f"audit {a0} -> {a1}, revoked {rv}")
p.close()


def run_transform(path):
    S = sqlite3.connect(path, isolation_level=None)
    S.execute("pragma secure_delete = on")
    gone = [g if isinstance(g, bytes) else str(g).encode() for g in clone.mcp_values(S)]
    before = clone.counts(S)
    clone.transform(S, ucols, urows, carry, target_gen)
    return S, gone, before, clone.counts(S)


work = os.path.join(ROOT, "work.db")
shutil.copyfile(SRC, work)
S, gone, before, after = run_transform(work)
check(len(gone) == 3, "mcp_values: the two verifiers and the instance id", len(gone))
changed = sorted(t for t in after if before.get(t) != after[t])
check(set(changed) <= clone.CLEARED, "no count moved outside CLEARED", changed)
for t in MCP_CLEARED:
    check(after[t] == 0, f"{t} is empty after transform", f"{before[t]} -> {after[t]}")
got = clone.table_rows(S, "mcp_config")
check(got == carry["mcp_config"], "mcp_config is the workspace's row, every column", got[1])
check(dict(zip(got[0], got[1][0]))["instance"] != instance, "the source's instance id is not in mcp_config")
users = S.execute(f"select {','.join(clone.qi(x) for x in ucols)} from users order by id").fetchall()
check(hashlib.sha256(repr(users).encode()).hexdigest() == users_digest, "the users are the workspace's", len(users))
check(S.execute("pragma integrity_check").fetchone()[0] == "ok" and not S.execute("pragma foreign_key_check").fetchall(),
      "integrity and foreign keys after transform")
out = os.path.join(ROOT, "sanitized.db")
S.execute("VACUUM INTO ?", (out,))
S.close()
check(all(clone.present(SRC, [g]) for g in gone), "control: each needle is in the source's bytes", len(gone))
check(not clone.present(out, gone), "the source's verifiers and instance id are absent from the sanitized bytes")

# mutant: SOURCE_ONLY without mcp_audit keeps the source's audit and the trigger's row
mut = os.path.join(ROOT, "mutant.db")
shutil.copyfile(SRC, mut)
saved = clone.SOURCE_ONLY
clone.SOURCE_ONLY = tuple(t for t in saved if t != "mcp_audit")
M, _g, _b, mafter = run_transform(mut)
clone.SOURCE_ONLY = saved
M.close()
check(mafter["mcp_audit"] == 2, "mutant without mcp_audit: the source's row and the trigger's stay (the check is live)",
      mafter["mcp_audit"])
print()
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(fails)
