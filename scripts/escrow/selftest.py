"""Offline self-test of the escrow tools with DUMMY data and a DUMMY passphrase (no owner secret, no network).
Runs mk-escrow.py, verify-bundle.py and try-pass.py as subprocesses against a temporary ESCROW_OUT, including the
refusals and the tamper cases a real run must catch. Prints PASS/FAIL per case; exit 0 only if all pass."""
import hashlib, io, json, os, subprocess, sys, tarfile, tempfile, time

sys.path.insert(0, "/tools")
import pyrage  # noqa: E402
from pyrage import x25519  # noqa: E402
from escrow_common import REQUIRED, SECRETS  # noqa: E402

GOOD = "Dummy-Selftest-Passphrase-42!"
BAD = 0


def run(tool, stdin, out, *args):
    env = {**os.environ, "ESCROW_OUT": out}
    r = subprocess.run([sys.executable, "-I", f"/tools/{tool}", *args], input=stdin.encode(), env=env,
                       capture_output=True)
    return r.returncode, (r.stdout + r.stderr).decode()


def case(name, ok):
    global BAD
    print(("PASS " if ok else "FAIL ") + name)
    BAD += not ok


def snapshot(sums_ok=True, members=("meta.json", "state.bin", "SHA256SUMS", "SHA256SUMS.sealed")):
    files = {"meta.json": b'{"index":1}', "state.bin": os.urandom(256)}
    sums = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in ("meta.json", "state.bin"))
    files["SHA256SUMS"] = sums.encode() if sums_ok else b""
    files["SHA256SUMS.sealed"] = b"sealed"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n in members:
            ti = tarfile.TarInfo(n)
            ti.size = len(files[n])
            t.addfile(ti, io.BytesIO(files[n]))
    return buf.getvalue()


def bundle(out, recip, name, drop=None, snap=None, tamper=None):
    m = {n: os.urandom(32) for n in REQUIRED}
    m["cluster/secrets.json"] = json.dumps({ref: {k: "x" for k in keys} for ref, keys in SECRETS.items()}).encode()
    m["cluster/openbao-raft-20990101T000000Z.snap"] = snap if snap is not None else snapshot()
    manifest = {n: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in m.items()}
    if drop:
        del m[drop], manifest[drop]
    if tamper:
        m[tamper] = b"tampered"
    mb = json.dumps({"created": "selftest", "recipient": recip, "members": manifest}).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, b in [*m.items(), ("MANIFEST.json", mb)]:
            ti = tarfile.TarInfo(n)
            ti.size = len(b)
            t.addfile(ti, io.BytesIO(b))
    with open(f"{out}/{name}", "wb") as f:
        f.write(pyrage.encrypt(buf.getvalue(), [x25519.Recipient.from_str(recip)]))


with tempfile.TemporaryDirectory() as out:
    rc, _ = run("mk-escrow.py", "short1A!\n", out, "create")
    case("create refuses a short passphrase", rc != 0 and not os.path.exists(f"{out}/escrow-identity.age"))
    rc, _ = run("mk-escrow.py", "Dummy-Selftest-Pässphrase-42!\n", out, "create")
    case("create refuses a non-ASCII passphrase", rc != 0)
    rc, _ = run("mk-escrow.py", " " + GOOD + "\n", out, "create")
    case("create refuses leading whitespace", rc != 0)
    rc, o = run("mk-escrow.py", GOOD + "\n", out, "create")
    case("create OK", rc == 0 and "create: OK" in o)
    case("create output does not echo the passphrase", GOOD not in o and "length" not in o.lower())
    rc, _ = run("mk-escrow.py", GOOD + "\n", out, "create")
    case("create refuses to overwrite", rc != 0)
    rc, _ = run("mk-escrow.py", GOOD + "\n", out, "verify")
    case("verify OK with the right passphrase", rc == 0)
    rc, _ = run("mk-escrow.py", GOOD + "x\n", out, "verify")
    case("verify FAILS with a wrong passphrase", rc != 0)
    rc, o = run("try-pass.py", GOOD + "\n", out)
    case("try-pass MATCH", rc == 0 and "MATCH" in o)
    rc, _ = run("try-pass.py", "nope\n", out)
    case("try-pass NO MATCH", rc == 1)

    recip = open(f"{out}/escrow-recipient.txt").read().strip()
    bundle(out, recip, "good.tar.age")
    rc, o = run("verify-bundle.py", GOOD + "\n", out, "good.tar.age")
    case("verify-bundle OK on a complete bundle", rc == 0 and "verify-bundle: OK" in o)
    rc, _ = run("verify-bundle.py", GOOD + "x\n", out, "good.tar.age")
    case("verify-bundle FAILS with a wrong passphrase", rc != 0)
    bundle(out, recip, "missing.tar.age", drop="files/kubernetes/infra/_out/age.agekey")
    rc, o = run("verify-bundle.py", GOOD + "\n", out, "missing.tar.age")
    case("verify-bundle FAILS when a required member is missing", rc != 0 and "age.agekey" in o)
    bundle(out, recip, "tampered.tar.age", tamper="files/tofu/terraform.tfstate")
    rc, _ = run("verify-bundle.py", GOOD + "\n", out, "tampered.tar.age")
    case("verify-bundle FAILS when a member differs from the manifest", rc != 0)
    bundle(out, recip, "emptysums.tar.age", snap=snapshot(sums_ok=False))
    rc, _ = run("verify-bundle.py", GOOD + "\n", out, "emptysums.tar.age")
    case("verify-bundle FAILS on a snapshot with an empty SHA256SUMS", rc != 0)
    bundle(out, recip, "thinsnap.tar.age", snap=snapshot(members=("SHA256SUMS",)))
    rc, _ = run("verify-bundle.py", GOOD + "\n", out, "thinsnap.tar.age")
    case("verify-bundle FAILS on a snapshot missing members", rc != 0)

print("selftest: " + ("OK" if BAD == 0 else f"{BAD} FAILED"))
sys.exit(1 if BAD else 0)
