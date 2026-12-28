"""The driver of scripts/tests/test-specpulse-registry-copy.sh, run by the copy Job's own image in a container without a
network. Everything here is synthetic. It plays the site (a writer on the registry through /site, which is the same
directory that the copy program sees read-only as /control), a kube-apiserver that reviews tokens, and the owner (an age
identity made here). OpenBao is a real `bao server -dev`, prepared by the real provision script; sops is the real one."""
import base64
import contextlib
import hashlib
import http.server
import json
import os
import re
import resource
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

SITE, CONTROL, COPIES, WORK = "/site/identity.db", "/control/identity.db", "/copies", "/work"
BAO, SOPS, PROGRAM = "/tools/bao", "/tools/sops", "/opt/registry-copy/copy.py"
ADDR = "http://127.0.0.1:8200"
KEY = f"{ADDR}/v1/transit/keys/sp-identity-dump"
ADMIN = {**os.environ, "BAO_ADDR": ADDR, "BAO_TOKEN": "root", "PATH": "/tools:" + os.environ["PATH"]}
MARKS = ("synthetic.invalid", "Synthetic Customer", "subject-synthetic", "ticket-synthetic")  # what must stay inside
# A table whose name has the form of an identifier, put together here so that no such name stands in this file.
ODD_TABLE = "sp-" + "0123456789abcdef" * 2
PASSED = []


def check(condition, what):
    if not condition:
        print(f"FAIL: {what}", flush=True)
        sys.exit(1)


def passed(what):
    PASSED.append(what)
    print(f"{len(PASSED)}: {what}", flush=True)


# --- the owner's key: an age identity, by RFC 7748 and BIP 173 (the image has no age) ---------------------------------
def x25519(scalar, point):
    prime, a24 = 2**255 - 19, 121665
    k = bytearray(scalar)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    k, x1 = int.from_bytes(k, "little"), int.from_bytes(point, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for bit in reversed(range(255)):
        now = (k >> bit) & 1
        if swap ^ now:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = now
        a, b = (x2 + z2) % prime, (x2 - z2) % prime
        aa, bb = a * a % prime, b * b % prime
        e, c, d = (aa - bb) % prime, (x3 + z3) % prime, (x3 - z3) % prime
        da, cb = d * a % prime, c * b % prime
        x3, z3 = (da + cb) ** 2 % prime, x1 * (da - cb) ** 2 % prime
        x2, z2 = aa * bb % prime, e * (aa + a24 * e) % prime
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, prime - 2, prime) % prime).to_bytes(32, "little")


def bech32(prefix, data):
    letters = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

    def polymod(values):
        chk = 1
        for value in values:
            top = chk >> 25
            chk = (chk & 0x1FFFFFF) << 5 ^ value
            for i, gen in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
                chk ^= gen if (top >> i) & 1 else 0
        return chk

    acc = bits = 0
    five = []
    for byte in data:
        acc, bits = (acc << 8) | byte, bits + 8
        while bits >= 5:
            bits -= 5
            five.append((acc >> bits) & 31)
    if bits:
        five.append((acc << (5 - bits)) & 31)
    spread = [ord(c) >> 5 for c in prefix] + [0] + [ord(c) & 31 for c in prefix]
    mod = polymod(spread + five + [0] * 6) ^ 1
    return prefix + "1" + "".join(letters[v] for v in five + [(mod >> 5 * (5 - i)) & 31 for i in range(6)])


IDENTITY = secrets.token_bytes(32)
ESCROW = bech32("age", x25519(IDENTITY, (9).to_bytes(32, "little")))
ESCROW_IDENTITY = bech32("age-secret-key-", IDENTITY).upper()
OTHER = bech32("age", x25519(secrets.token_bytes(32), (9).to_bytes(32, "little")))  # nobody has its identity


# --- the kube-apiserver's TokenReview: it vouches for the token's own subject and checks nothing, on purpose -----------
class Review(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        spec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["spec"]
        part = spec["token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        user = {"username": claims["sub"], "uid": claims["kubernetes.io"]["serviceaccount"]["uid"],
                "groups": ["system:serviceaccounts"]}
        body = json.dumps({"kind": "TokenReview", "apiVersion": "authentication.k8s.io/v1", "status": {
            "authenticated": True, "user": user, "audiences": spec.get("audiences") or []}}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def jwt(account):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    now = int(time.time())
    return ".".join((part({"alg": "RS256", "kid": "test"}), part({
        "aud": ["https://kubernetes.default.svc.cluster.local"], "exp": now + 600, "iat": now, "nbf": now,
        "iss": "https://kubernetes.default.svc.cluster.local", "sub": f"system:serviceaccount:specpulse-hosted:{account}",
        "kubernetes.io": {"namespace": "specpulse-hosted", "serviceaccount": {"name": account, "uid": f"uid-{account}"}},
    }), part("no signature")))


def bao(*args, env=ADMIN, check_=True):
    run = subprocess.run([BAO, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check_:
        check(run.returncode == 0, f"bao {args[0]} {args[1] if len(args) > 1 else ''}: {run.stderr.strip()}")
    return run


def openbao():
    server = subprocess.Popen([BAO, "server", "-dev", "-dev-root-token-id=root", "-dev-listen-address=127.0.0.1:8200"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "HOME": "/tmp"})
    for _ in range(100):
        if bao("status", check_=False).returncode == 0:
            break
        time.sleep(0.2)
    else:
        check(False, "the dev server did not start")
    bao("secrets", "enable", "transit")
    bao("auth", "enable", "kubernetes")
    bao("write", "auth/kubernetes/config", "kubernetes_host=http://127.0.0.1:8443", "kubernetes_ca_cert=@/w/ca.crt",
        "disable_local_ca_jwt=true")
    made = subprocess.run(["sh", "/w/provision.sh"], env=ADMIN, capture_output=True, text=True)
    check(made.returncode == 0, f"the provision script failed: {made.stdout}{made.stderr}")
    return server


def token_of(account, role):
    with open("/tmp/jwt", "w", encoding="utf-8") as file:
        file.write(jwt(account))
    return bao("write", "-field=token", "auth/kubernetes/login", f"role={role}", "jwt=@/tmp/jwt").stdout.strip()


# --- the site ------------------------------------------------------------------------------------------------------
def new_registry(customers=3, mode="WAL"):
    for name in os.listdir("/site"):
        os.unlink(os.path.join("/site", name))
    with contextlib.closing(sqlite3.connect(SITE)) as db:
        db.execute(f"PRAGMA journal_mode={mode}")
        db.execute("CREATE TABLE schema_migrations(name TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE customers(id TEXT PRIMARY KEY, domain TEXT, label TEXT)")
        db.execute("CREATE TABLE members(subject TEXT PRIMARY KEY, customer TEXT REFERENCES customers(id), n INTEGER)")
        db.execute("CREATE TABLE tickets(id TEXT PRIMARY KEY, n INTEGER)")
        db.execute(f'CREATE TABLE "{ODD_TABLE}"(x)')  # a name that the manifest must not show
        db.execute("INSERT INTO schema_migrations VALUES ('0001_synthetic')")
        for i in range(customers):
            db.execute("INSERT INTO customers VALUES (?, ?, ?)", (f"c{i}", f"c{i}.{MARKS[0]}", f"{MARKS[1]} {i}"))
        db.execute(f'INSERT INTO "{ODD_TABLE}" VALUES (1)')
        db.commit()


def pair(db, n):
    """What the site does: one transaction that touches two tables. A copy must hold both rows of a pair, or neither."""
    db.execute("BEGIN IMMEDIATE")
    db.execute("INSERT INTO members VALUES (?, 'c0', ?)", (f"{MARKS[2]}-{n}", n))
    db.execute("INSERT INTO tickets VALUES (?, ?)", (f"{MARKS[3]}-{n}", n))
    db.execute("COMMIT")


class Writer(threading.Thread):
    """The site at work: a connection that stays open and commits without a pause. It never waits for a lock
    (timeout 0), so any lock of the copy's that a writer would wait for shows as an error here."""

    def __init__(self, start=0):
        super().__init__(daemon=True)
        self.stop, self.errors, self.done, self.first = threading.Event(), [], 0, start

    def run(self):
        with contextlib.closing(sqlite3.connect(SITE, timeout=0, isolation_level=None)) as db:
            n = self.first
            while not self.stop.is_set():
                try:
                    pair(db, n)
                    n, self.done = n + 1, self.done + 1
                except sqlite3.Error as error:
                    self.errors.append(repr(error))
                    with contextlib.suppress(sqlite3.Error):
                        db.execute("ROLLBACK")


def listing(root):
    """Every entry of a directory with its size, time and bytes."""
    out = {}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        st = os.stat(path)
        out[name] = (st.st_size, st.st_mtime_ns, hashlib.sha256(open(path, "rb").read()).hexdigest())
    return out


# --- the program, as the Job runs it ---------------------------------------------------------------------------------
def copy(escrow=ESCROW, **more):
    env = {"PATH": os.environ["PATH"], "HOME": WORK, "TRANSIT_KEY": KEY, "ESCROW": escrow, "BAO_ADDR": ADDR,
           "LOGIN_TOKEN": "/tmp/jwt", **more}
    with open("/tmp/jwt", "w", encoding="utf-8") as file:
        file.write(jwt("sp-identity-pg-dump"))
    run = subprocess.run([sys.executable, "-I", "-B", PROGRAM], env=env, capture_output=True, text=True,
                         stdin=subprocess.DEVNULL)
    out = run.stdout + run.stderr
    check(os.listdir(WORK) == [], f"the run left {os.listdir(WORK)} in the memory volume")
    for mark in MARKS + (ESCROW_IDENTITY, ODD_TABLE):
        check(mark not in out, f"the log shows {mark!r}")
    check(not re.search(r"\b[bs]\.[A-Za-z0-9_-]{20,}", out), "the log shows a token of OpenBao's")
    return run.returncode, out


def copies():
    return sorted(n for n in os.listdir(COPIES) if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", n))


def newest():
    return os.path.join(COPIES, copies()[-1])


def restore(directory, env):
    """The runbook's restore, up to the file: the checksums, the decryption, the plaintext's checksum, SQLite's check."""
    sums = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=directory, capture_output=True, text=True)
    check(sums.returncode == 0, f"sha256sum -c: {sums.stdout}{sums.stderr}")
    manifest = json.load(open(os.path.join(directory, "MANIFEST.json"), encoding="utf-8"))
    sealed = os.path.join(directory, manifest["ciphertext"]["file"])
    raw = open(sealed, "rb").read()
    check(b"SQLite format 3" not in raw and all(mark.encode() not in raw for mark in MARKS), "plaintext on the volume")
    check((len(raw), hashlib.sha256(raw).hexdigest()) == (manifest["ciphertext"]["bytes"], manifest["ciphertext"]["sha256"]),
          "the manifest does not describe the ciphertext")
    opened = subprocess.run([SOPS, "decrypt", "--input-type", "json", "--output-type", "binary", sealed],
                            env={"PATH": os.environ["PATH"], "HOME": "/tmp", **env}, capture_output=True, cwd="/")
    if opened.returncode:
        return None, manifest
    check((len(opened.stdout), hashlib.sha256(opened.stdout).hexdigest())
          == (manifest["plaintext"]["bytes"], manifest["plaintext"]["sha256"]), "the manifest does not describe the plaintext")
    target = "/tmp/restored.db"
    for name in (target, target + "-wal", target + "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    with open(target, "wb") as file:
        file.write(opened.stdout)
    return target, manifest


def rows(path, query="mode=ro&immutable=1"):
    with contextlib.closing(sqlite3.connect(f"file:{path}?{query}", uri=True)) as db:
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"{path} fails the integrity check")
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
        return {name: db.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall() for name in names}


def main():
    threading.Thread(target=http.server.HTTPServer(("127.0.0.1", 8443), Review).serve_forever, daemon=True).start()
    server = openbao()
    owner = {"SOPS_AGE_KEY": ESCROW_IDENTITY}

    # 1. Nobody has the registry open: the file at rest.
    new_registry()
    with contextlib.closing(sqlite3.connect(SITE, isolation_level=None)) as db:
        for n in range(50):
            pair(db, n)
    check(os.listdir("/site") == ["identity.db"], "the registry was not closed cleanly")
    before = listing("/site")
    code, out = copy()
    check(code == 0 and out.rstrip().endswith(f"COPY_OK {newest()}"), f"the copy failed: {out}")
    check("read as a file at rest" in out, f"not read at rest: {out}")
    check(listing("/site") == before, "the source directory changed")
    restored, manifest = restore(newest(), owner)
    check(restored is not None, "the owner's key does not open the copy")
    check(rows(restored) == rows(SITE), "the restored registry is not the source")
    check(manifest["tables"] == {"(other)": 1, "customers": 3, "members": 50, "schema_migrations": 1, "tickets": 50},
          f"the manifest counts {manifest['tables']}")
    check(sorted(manifest) == ["ciphertext", "format", "plaintext", "read", "tables", "taken"], "the manifest's fields")
    text = open(os.path.join(newest(), "MANIFEST.json"), encoding="utf-8").read()
    check(not any(mark in text for mark in MARKS) and "0123456789abcdef" not in text, "the manifest names a customer")
    check(sorted(os.listdir(newest())) == ["COMPLETE", "MANIFEST.json", "SHA256SUMS", "identity.db.sops"], "the files")
    passed("at rest: copied without a write to the source, and the owner's key restores the same registry")

    # 2. The two keys, and what each role may do.
    sealed = os.path.join(newest(), "identity.db.sops")
    meta = json.load(open(sealed, encoding="utf-8"))["sops"]
    check([k["key_name"] for k in meta["hc_vault"]] == ["sp-identity-dump"] and [a["recipient"] for a in meta["age"]]
          == [ESCROW], "the copy is not wrapped for exactly OpenBao's key and the owner's")
    encrypt = token_of("sp-identity-pg-dump", "sp-identity-dump-encrypt")
    decrypt = token_of("sp-identity-pg-open", "sp-identity-dump-decrypt")
    check(restore(newest(), {"VAULT_TOKEN": encrypt})[0] is None, "the Job's own role can open what it wrote")
    opened, _ = restore(newest(), {"VAULT_TOKEN": decrypt})
    check(opened is not None and rows(opened) == rows(SITE), "OpenBao's key does not open the copy")
    wrong = bao("write", "auth/kubernetes/login", "role=sp-identity-dump-encrypt", f"jwt={jwt('sp-registry-copy')}",
                check_=False)
    check(wrong.returncode != 0, "another ServiceAccount of the namespace can log in with the role")
    passed("the role encrypts and cannot decrypt; the decrypt role and the owner's key each open the copy")

    # 3. The site at work: a connection that is open and commits all the time.
    time.sleep(1.1)  # a copy's name is its second
    writer = Writer(start=50)
    writer.start()
    while writer.done < 20:
        time.sleep(0.01)
    code, out = copy()
    done_during = writer.done
    time.sleep(0.3)
    writer.stop.set()
    writer.join()
    check(code == 0 and "read through a read-only connection" in out, f"the copy beside a writer failed: {out}")
    check(writer.errors == [], f"the writer was held up {len(writer.errors)} times: {writer.errors[:2]}")
    check(writer.done > done_during > 20, "the writer did not work during the copy")
    restored, manifest = restore(newest(), owner)
    got = rows(restored)
    check(sorted(r[2] for r in got["members"]) == sorted(r[1] for r in got["tickets"]) and len(got["members"]) >= 70,
          "the copy holds half a transaction")
    check(len(got["members"]) == manifest["tables"]["members"] <= 50 + writer.done, "the manifest's count")
    check(sorted(os.listdir("/control")) == sorted(os.listdir("/site")), "the two views of the directory differ")
    passed(f"beside a writer ({writer.done} commits, none held up): a consistent snapshot of {len(got['members'])} pairs")

    # 4. A log that nobody holds (the site was killed): still a read-only connection, and the log's rows are in the copy.
    time.sleep(1.1)
    leave = ("import sqlite3, os, sys; db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
             "db.execute(\"INSERT INTO members VALUES ('left', 'c0', -1)\"); "
             "db.execute(\"INSERT INTO tickets VALUES ('left', -1)\"); os._exit(0)")
    subprocess.run([sys.executable, "-I", "-c", leave, SITE], check=True)
    check("identity.db-wal" in os.listdir("/site"), "no log was left")
    before = listing("/site")
    code, out = copy()
    check(code == 0 and "read through a read-only connection" in out, f"the copy of a left log failed: {out}")
    check(listing("/site") == before, "the source directory changed")
    got = rows(restore(newest(), owner)[0])
    check(("left", "c0", -1) in got["members"], "the rows of the log are not in the copy")
    passed("a log that the site left behind: its rows are in the copy, and nothing was written beside it")

    # 5. A registry in rollback mode, should the application ever change its mode.
    time.sleep(1.1)
    new_registry(mode="DELETE")
    code, out = copy()
    check(code == 0 and "read through a read-only connection" in out, f"the copy in rollback mode failed: {out}")
    check(rows(restore(newest(), owner)[0]) == rows(SITE), "the restored registry is not the source")
    passed("rollback mode: copied through a read-only connection")

    # 6. Retention: the newest 7 complete ones stay; an incomplete one and a stranger's file are left alone.
    time.sleep(1.1)
    for name in copies():
        shutil.rmtree(os.path.join(COPIES, name))
    for day in range(1, 9):
        old = os.path.join(COPIES, f"2020010{day}T000000Z")
        os.mkdir(old)
        open(os.path.join(old, "COMPLETE"), "w").close()
    os.mkdir(os.path.join(COPIES, "20200109T000000Z"))  # no marker: not a copy
    os.mkdir(os.path.join(COPIES, ".staging-20200101T000000Z-killed"))
    os.utime(os.path.join(COPIES, ".staging-20200101T000000Z-killed"), (0, 0))
    open(os.path.join(COPIES, "note"), "w").close()
    code, out = copy()
    check(code == 0, f"the copy failed: {out}")
    left = sorted(os.listdir(COPIES))
    check(left[0] == ".registry-data" and left[-1] == "note", f"left: {left}")
    check([n for n in left if n.startswith("2020")] == [f"2020010{d}T000000Z" for d in range(3, 10)], f"left: {left}")
    check(len(copies()) == 8 and not [n for n in left if n.startswith(".staging")], f"left: {left}")
    check(out.count("    removing ") == 2, f"removed: {out}")
    passed("retention: seven complete copies stay, what a killed run left is swept")

    # 7. An empty registry after copies with customers: refused, nothing published or removed.
    time.sleep(1.1)
    new_registry(customers=0)
    before = listing_names()
    code, out = copy()
    check(code != 0 and "FATAL: this registry holds no customer, and earlier copies do: nothing published" in out, out)
    check(listing_names() == before, "the volume changed")
    passed("an empty registry does not push out the copies that hold customers")

    # 8. A damaged registry: refused.
    new_registry()
    with contextlib.closing(sqlite3.connect(SITE, isolation_level=None)) as db:
        for n in range(2000):
            pair(db, n)
    with open(SITE, "r+b") as file:  # the headers of four pages: what SQLite's check can see (not a changed value)
        for page in (3, 5, 7, 9):
            file.seek(4096 * page)
            file.write(b"\xff" * 16)
    code, out = copy()
    check(code != 0 and out.rstrip().splitlines()[-1].startswith("FATAL: ") and listing_names() == before, out)
    passed("a damaged registry is not published: " + out.rstrip().splitlines()[-1][:80])

    # 9. sops for another owner, a refused login, OpenBao gone, no registry: each ends the run, nothing published.
    new_registry()
    for what, change, want in (
            ("another recipient in what sops wrote", {"TOOLS": "/w/other", "OTHER_OWNER": OTHER},
             "is not a sops file for OpenBao and the owner"),
            ("a role that does not admit the Job", {"LOGIN_TOKEN": "/tmp/other"}, "OpenBao gave no token"),
            ("no registry", {"REGISTRY": "/control/absent.db"}, "the registry cannot be read")):
        with open("/tmp/other", "w", encoding="utf-8") as file:
            file.write(jwt("sp-registry-copy"))
        code, out = copy(**change)
        check(code != 0 and want in out and "nothing published, nothing removed" in out, f"{what}: {out}")
        check(listing_names() == before, f"{what}: the volume changed")
    server.terminate()
    server.wait()
    code, out = copy()
    check(code != 0 and "OpenBao gave no token" in out and listing_names() == before, out)
    passed("a wrong wrapping, a refused login, a lost OpenBao and a missing registry each fail, and publish nothing")

    # 10. A registry of nearly the limit, inside the pod's memory (the container's limit is the Job's).
    server = openbao()
    new_registry()
    with contextlib.closing(sqlite3.connect(SITE, isolation_level=None)) as db:
        db.execute("CREATE TABLE filler(x)")
        db.execute("BEGIN")
        for _ in range(int(os.environ["FILL_MIB"])):
            db.execute("INSERT INTO filler VALUES (?)", (secrets.token_bytes(1 << 20),))
        db.execute("COMMIT")
    size = os.path.getsize(SITE)
    for name in copies():
        shutil.rmtree(os.path.join(COPIES, name))
    os.unlink(os.path.join(COPIES, ".registry-data"))
    code, out = copy()
    check(code == 0, f"the large copy failed: {out}")
    restored, manifest = restore(newest(), owner)
    check(manifest["plaintext"]["bytes"] == size and restored is not None, "the large copy does not restore")
    passed(f"a registry of {size >> 20} MiB: copied inside the Job's memory limit, and restored")
    # For whoever changes the limits: the largest program of the run (sops, at the large registry) and the container.
    with contextlib.suppress(OSError), open("/sys/fs/cgroup/memory.peak", encoding="ascii") as file:
        print(f"    peak MiB: largest process {resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss >> 10}, "
              f"the test's container {int(file.read()) >> 20}", flush=True)
    with open(SITE, "ab") as file:
        file.truncate(int(os.environ["LIMIT"]) + 4096)
    code, out = copy()
    check(code != 0 and "more than the" in out and len(copies()) == 1, out)
    passed("a registry beyond the limit ends the run before anything is read")
    server.terminate()
    print(f"PASS: {len(PASSED)} cases", flush=True)


def listing_names():
    return sorted(os.listdir(COPIES))


if __name__ == "__main__":
    main()
