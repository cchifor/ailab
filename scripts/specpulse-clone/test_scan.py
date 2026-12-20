"""clone.py's scan (cmd_scan) on synthetic databases, with a stub SecretStore; ailab#2547 review.
Run in a python:3.12 container: python -I test_scan.py <dir of clone.py>. Proves: every stored secret becomes a needle,
counted per database; a prior backup must hold a model-account key the snapshot no longer holds (by secret name); that
old key is then searched for in the snapshot. No real credential is involved."""
import contextlib
import importlib.util
import io
import os
import sqlite3
import sys
import tempfile
import types

ROOT = tempfile.mkdtemp()
os.environ["CLONE_ROOT"] = ROOT
os.environ["SPECPULSE_SECRET_KEY"] = "stub-fernet-key-" + "k" * 30
os.environ["SPECPULSE_SESSION_SECRET"] = "stub-session-" + "s" * 30


def enc(v):
    return bytes(b ^ 0x5A for b in v.encode()).hex()


class SecretStore:
    """The stub decrypts what enc() wrote, so no plaintext is stored in the synthetic files."""
    def __init__(self, conn):
        self.conn = conn

    @classmethod
    def from_env(cls, conn):
        return cls(conn)

    def get(self, name):
        row = self.conn.execute("select ciphertext from secrets where name = ?", (name,)).fetchone()
        return None if row is None else bytes(b ^ 0x5A for b in bytes.fromhex(row[0])).decode()

    def values(self):
        return [self.get(n) for (n,) in self.conn.execute("select name from secrets order by name")]


pkg = types.ModuleType("specpulse")
mod = types.ModuleType("specpulse.secrets")
mod.SecretStore = SecretStore
pkg.secrets = mod
sys.modules["specpulse"], sys.modules["specpulse.secrets"] = pkg, mod

spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)

keys = os.path.join(ROOT, "run/specpulse/keys")
os.makedirs(keys)
with open(os.path.join(keys, "router-key"), "w") as f:
    f.write("lrk_stub_router_key_" + "r" * 20)
os.makedirs(os.path.join(ROOT, "data/backups"))

GH, OLD, NEW = "ghp_stub_github_" + "g" * 20, "sk-stub-old-account-" + "o" * 20, "sk-stub-new-account-" + "n" * 20
n = 0


def db(name, secrets, accounts=("account_6ac8",), text="ordinary history", where="data/backups"):
    global n
    n += 1
    p = os.path.join(ROOT, where, f"{name}-{n}.db")
    c = sqlite3.connect(p)
    c.execute("create table secrets (name text primary key, ciphertext text)")
    c.executemany("insert into secrets values (?, ?)", [(k, enc(v)) for k, v in secrets.items()])
    c.execute("create table model_accounts (id integer primary key, secret_name text)")
    c.executemany("insert into model_accounts (secret_name) values (?)", [(a,) for a in accounts])
    c.execute("create table agent_calls (id integer primary key, body text)")
    c.execute("insert into agent_calls (body) values (?)", (text,))
    c.commit()
    c.close()
    return p


def scan(snap, *prior):
    """'ok', 'hit' (exit 4) or 'refuse: <why>'; the printed lines in out."""
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            clone.cmd_scan(snap, *prior)
        return "ok", out.getvalue()
    except clone.Refuse as e:
        return f"refuse: {e}", out.getvalue()
    except SystemExit as e:
        return ("hit" if e.code == 4 else f"exit {e.code}"), out.getvalue()


fails = 0


def expect(name, got, want):
    global fails
    ok = got[0] == want if not want.endswith("*") else got[0].startswith(want[:-1])
    fails += not ok
    print("PASS" if ok else "FAIL", name, "->", got[0], "|", got[1].strip().replace("\n", " / ")[:160])


cur = {"github_token": GH, "account_6ac8": NEW}
snap = db("snap", cur, where="data")
expect("snapshot alone, no prior", scan(snap), "ok")
expect("prior with the replaced account key", scan(snap, db("pre", {"github_token": GH, "account_6ac8": OLD})), "ok")
expect("prior identical to the snapshot", scan(snap, db("same", cur)), "refuse: prior*")
expect("prior differing only in another secret (codex r2)",
       scan(snap, db("gh", {"github_token": GH[:-1] + "X", "account_6ac8": NEW})), "refuse: prior*")
expect("prior whose account was removed since", scan(db("snap", {"github_token": GH}, accounts=(), where="data"),
                                                      db("pre", {"github_token": GH, "account_6ac8": OLD})), "ok")
leaky = db("snap", cur, text=f"curl -H 'x-api-key: {OLD}' failed", where="data")
expect("old key in the snapshot's history, no prior: not found", scan(leaky), "ok")
expect("old key in the snapshot's history, with the prior: found", scan(leaky, db("pre", {"github_token": GH, "account_6ac8": OLD})), "hit")
expect("short stored secret in the snapshot", scan(db("snap", {"github_token": GH, "account_6ac8": "short"}, where="data")), "refuse: db-secret*")
expect("short stored secret in the prior", scan(snap, db("pre", {"github_token": "tiny", "account_6ac8": OLD})), "refuse: prior-db-secret*")
expect("prior outside /data/backups", scan(snap, db("pre", {"github_token": GH, "account_6ac8": OLD}, where="data")), "refuse: prior: not a source backup path")
print()
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(fails)
