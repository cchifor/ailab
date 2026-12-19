"""Offline self-test of every escrow tool with DUMMY data and a DUMMY passphrase (no owner secret, no network).
mk-escrow, try-pass and verify-bundle run against a temporary ESCROW_OUT. mk-bundle runs against a dummy source tree with
a kubectl stub. upload.sh runs against kubectl and rclone stubs that map Drive onto a local directory (test/).
Covers the refusals and the tamper, partial-read and interrupted-move cases. Prints PASS/FAIL per case; exit 0 only if
all pass."""
import hashlib, io, json, os, re, shutil, stat, subprocess, sys, tarfile, tempfile

sys.path.insert(0, "/tools")
import pyrage  # noqa: E402
from pyrage import x25519  # noqa: E402
from escrow_common import REQUIRED, SECRETS  # noqa: E402

GOOD = "Dummy-Selftest-Passphrase-42!"
BAD = 0
ENV = {}


def run(argv, stdin="", **extra):
    r = subprocess.run(argv, input=stdin.encode(), env={**os.environ, **ENV, **extra}, capture_output=True)
    return r.returncode, (r.stdout + r.stderr).decode()


def py(tool, stdin="", *args, **extra):
    return run([sys.executable, "-I", f"/tools/{tool}", *args], stdin, **extra)


def up(*args, **extra):
    return run(["sh", "/tools/upload.sh", *args], **extra)


def case(name, ok, detail=""):
    global BAD
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f"\n     {detail.strip()[-300:]}"))
    BAD += not ok


def wrapper(path, target):
    with open(path, "w") as f:
        f.write(f'#!/bin/sh\nexec {sys.executable} -I {target} "$@"\n')
    os.chmod(path, stat.S_IRWXU)


def snapshot(sums_ok=True, members=("meta.json", "state.bin", "SHA256SUMS", "SHA256SUMS.sealed")):
    files = {"meta.json": b'{"index":1}', "state.bin": os.urandom(256), "SHA256SUMS.sealed": b"sealed"}
    sums = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in ("meta.json", "state.bin"))
    files["SHA256SUMS"] = sums.encode() if sums_ok else b""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n in members:
            ti = tarfile.TarInfo(n)
            ti.size = len(files[n])
            t.addfile(ti, io.BytesIO(files[n]))
    return buf.getvalue()


def synth_bundle(out, recip, name, drop=None, snap=None, tamper=None):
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
    with open(f"{out}/{name[:-len('.tar.age')]}.names.txt", "w") as f:
        for n, meta in manifest.items():
            f.write(f"{meta['size']:>9}  {n}\n")


with tempfile.TemporaryDirectory() as tmp:
    out = f"{tmp}/out"
    os.makedirs(out)
    ENV["ESCROW_OUT"] = out

    # --- mk-escrow / try-pass
    rc, _ = py("mk-escrow.py", "short1A!\n", "create")
    case("create refuses a short passphrase", rc != 0 and not os.path.exists(f"{out}/escrow-identity.age"))
    rc, _ = py("mk-escrow.py", "Dummy-Selftest-Pässphrase-42!\n", "create")
    case("create refuses a non-ASCII passphrase", rc != 0)
    rc, _ = py("mk-escrow.py", " " + GOOD + "\n", "create")
    case("create refuses leading whitespace", rc != 0)
    rc, o = py("mk-escrow.py", GOOD + "\n", "create")
    case("create OK", rc == 0 and "create: OK" in o, o)
    case("create output does not echo the passphrase", GOOD not in o and "length" not in o.lower())
    rc, _ = py("mk-escrow.py", GOOD + "\n", "create")
    case("create refuses to overwrite", rc != 0)
    rc, _ = py("mk-escrow.py", GOOD + "\n", "verify")
    case("verify OK with the right passphrase", rc == 0)
    rc, _ = py("mk-escrow.py", GOOD + "x\n", "verify")
    case("verify FAILS with a wrong passphrase", rc != 0)
    ident = open(f"{out}/escrow-identity.age", "rb").read()
    rec = f"{tmp}/identity.sha256"
    open(rec, "w").write(hashlib.sha256(ident).hexdigest() + "  escrow-identity.age\n")
    ENV["ESCROW_REPO_IDENTITY_SHA256"] = rec
    rc, o = py("try-pass.py", GOOD + "\n")
    case("try-pass MATCH", rc == 0 and o.startswith("MATCH"), o)
    rc, o = py("try-pass.py", "nope\n")
    case("try-pass NO MATCH (digest confirmed)", rc == 1 and o.strip() == "NO MATCH", o)
    rc, o = py("try-pass.py", "nope\n", ESCROW_REPO_IDENTITY_SHA256="")
    case("try-pass NO MATCH is UNCONFIRMED without a recorded digest", rc == 1 and "UNCONFIRMED" in o, o)
    rc, o = py("try-pass.py", "nope\n", ESCROW_REPO_IDENTITY_SHA256=f"{tmp}/missing.sha256")
    case("try-pass FAILS when the recorded digest cannot be read", rc != 0 and "FAILED" in o, o)
    rc, o = py("try-pass.py", GOOD + " \n")
    case("try-pass refuses what verify would refuse (trailing space)", rc != 0 and "REFUSED" in o)

    def damaged(name, data, pw, **extra):
        d = f"{tmp}/{name}"
        os.makedirs(d)
        open(f"{d}/escrow-identity.age", "wb").write(data)
        return py("try-pass.py", pw + "\n", ESCROW_OUT=d, **extra)

    rc, o = damaged("dmg-head", ident[30:], GOOD)
    case("try-pass: an identity cut at the START is FAILED", rc != 0 and "FAILED" in o and "NO MATCH" not in o, o)
    rc, o = damaged("dmg-end", ident[:-5], GOOD)
    case("try-pass: an identity cut at the END is FAILED, not NO MATCH", rc != 0 and "FAILED" in o and "NO MATCH" not in o, o)
    rc, o = damaged("dmg-end-nodigest", ident[:-5], GOOD, ESCROW_REPO_IDENTITY_SHA256="")
    case("try-pass: end cut, right passphrase, no digest: still FAILED (payload error)", rc != 0 and "FAILED" in o, o)
    flip = bytearray(ident)
    at = ident.index(b"\n", ident.index(b"-> scrypt ")) + 3  # a middle character of the wrapped file key's base64 line
    flip[at] = ord("B") if flip[at] == ord("A") else ord("A")  # still valid base64, so only the key unwrap can fail
    rc, o = damaged("dmg-keyline", bytes(flip), GOOD)
    case("try-pass: a damaged key line is caught by the digest (FAILED)", rc != 0 and "FAILED" in o and "NO MATCH" not in o, o)
    rc, o = damaged("dmg-keyline-nodigest", bytes(flip), GOOD, ESCROW_REPO_IDENTITY_SHA256="")
    case("try-pass: a damaged key line without a digest says UNCONFIRMED, never a plain NO MATCH", rc == 1 and "UNCONFIRMED" in o, o)
    del ENV["ESCROW_REPO_IDENTITY_SHA256"]
    recip = open(f"{out}/escrow-recipient.txt").read().strip()

    # --- verify-bundle on synthetic bundles
    synth_bundle(out, recip, "good.tar.age")
    rc, o = py("verify-bundle.py", GOOD + "\n", "good.tar.age")
    case("verify-bundle OK on a complete bundle", rc == 0 and "verify-bundle: OK" in o, o)
    rc, _ = py("verify-bundle.py", GOOD + "x\n", "good.tar.age")
    case("verify-bundle FAILS with a wrong passphrase", rc != 0)
    synth_bundle(out, recip, "missing.tar.age", drop="files/kubernetes/infra/_out/age.agekey")
    rc, o = py("verify-bundle.py", GOOD + "\n", "missing.tar.age")
    case("verify-bundle FAILS when a required member is missing", rc != 0 and "age.agekey" in o, o)
    synth_bundle(out, recip, "tampered.tar.age", tamper="files/tofu/terraform.tfstate")
    rc, _ = py("verify-bundle.py", GOOD + "\n", "tampered.tar.age")
    case("verify-bundle FAILS when a member differs from the manifest", rc != 0)
    synth_bundle(out, recip, "emptysums.tar.age", snap=snapshot(sums_ok=False))
    rc, _ = py("verify-bundle.py", GOOD + "\n", "emptysums.tar.age")
    case("verify-bundle FAILS on a snapshot with an empty SHA256SUMS", rc != 0)
    synth_bundle(out, recip, "thinsnap.tar.age", snap=snapshot(members=("SHA256SUMS",)))
    rc, _ = py("verify-bundle.py", GOOD + "\n", "thinsnap.tar.age")
    case("verify-bundle FAILS on a snapshot missing members", rc != 0)
    synth_bundle(out, recip, "trunc.tar.age", snap=snapshot()[:-8])
    rc, _ = py("verify-bundle.py", GOOD + "\n", "trunc.tar.age")
    case("verify-bundle FAILS on a snapshot without its gzip footer", rc != 0)
    os.remove(f"{out}/good.names.txt")
    rc, _ = py("verify-bundle.py", GOOD + "\n", "good.tar.age")
    case("verify-bundle FAILS without the names file", rc != 0)
    synth_bundle(out, recip, "badsize.tar.age")
    nf = f"{out}/badsize.names.txt"
    lines = open(nf).read().splitlines()
    lines[0] = re.sub(r"^\s*\d+", "        1", lines[0])
    open(nf, "w").write("\n".join(lines) + "\n")
    rc, _ = py("verify-bundle.py", GOOD + "\n", "badsize.tar.age")
    case("verify-bundle FAILS when the names file has a wrong size", rc != 0)

    # --- mk-bundle against a dummy tree and the kubectl stub
    src, ssh, fbin = f"{tmp}/src", f"{tmp}/ssh", f"{tmp}/bin"
    for d in (src, ssh, fbin):
        os.makedirs(d)
    for n in REQUIRED:
        if n.startswith("files/"):
            p = f"{ssh}/{n[len('files/ssh/'):]}" if n.startswith("files/ssh/") else f"{src}/{n[len('files/'):]}"
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(os.urandom(48))
    open(f"{src}/kubernetes/infra/_out/kubeconfig", "wb").write(os.urandom(48))  # must never be bundled
    wrapper(f"{fbin}/kubectl", "/tools/test/fake-kubectl.py")
    wrapper(f"{fbin}/rclone", "/tools/test/fake-rclone.py")
    ENV.update(ESCROW_SRC=src, ESCROW_SSH=ssh, ESCROW_KUBECTL=f"{fbin}/kubectl", KUBECONFIG="/dev/null",
               FAKE_BIN=fbin, FAKE_DRIVE=f"{tmp}/drive", FAKE_RCLONE_CONF=f"{tmp}/rclone.conf")
    open(f"{tmp}/rclone.conf", "w").write("[gdrive]\ntype = drive\n")

    def bundles():
        return sorted(n for n in os.listdir(out) if n.startswith("tier0-") and n.endswith(".tar.age"))

    rc, o = py("mk-bundle.py")
    case("mk-bundle FAILS when ESCROW_DIR's recipient differs from recipient.txt (no ESCROW_REKEY)",
         rc != 0 and "recipient.txt" in o and not bundles(), o)
    ENV["ESCROW_REKEY"] = "1"  # the selftest identity is not the reviewed one
    held = f"{src}/tofu/terraform.tfvars"
    os.rename(held, held + ".away")
    rc, o = py("mk-bundle.py")
    case("mk-bundle FAILS when a required file is missing, and writes nothing", rc != 0 and not bundles(), o)
    os.rename(held + ".away", held)
    rc, o = py("mk-bundle.py", FAKE_SNAP="emptysums")
    case("mk-bundle FAILS on a snapshot with an empty SHA256SUMS", rc != 0 and not bundles(), o)
    rc, o = py("mk-bundle.py", FAKE_SNAP="truncated")
    case("mk-bundle FAILS on a truncated snapshot", rc != 0 and not bundles(), o)
    rc, o = py("mk-bundle.py")
    case("mk-bundle OK on a complete tree", rc == 0 and len(bundles()) == 1, o)
    if bundles():
        rc, o = py("verify-bundle.py", GOOD + "\n", bundles()[0])
        case("verify-bundle OK on mk-bundle's output", rc == 0 and "verify-bundle: OK" in o, o)
        names = open(f"{out}/{bundles()[0][:-len('.tar.age')]}.names.txt").read()
        case("mk-bundle leaves the admin kubeconfig out (ADR 0021 s5)", "_out/kubeconfig" not in names)
        case("mk-bundle includes the live talos-backup key", "_out/talos-backup-age.key" in names)

    # --- upload.sh against the kubectl + rclone stubs
    for n in ("a.age", "b.age", "c.age"):
        open(f"{out}/{n}", "wb").write(os.urandom(64))
    rc, o = up("put", "gdrive:ailab-escrow", "a.age", "b.age")
    case("upload put OK, read back by sha256", rc == 0 and o.count("OK    ") == 2, o)
    rc, o = up("sums", "gdrive:ailab-escrow", "a.age", "b.age")
    case("upload sums OK", rc == 0 and len(o.strip().splitlines()) == 2, o)
    open(f"{out}/move.sha256", "w").write(o)
    rc, o = up("move", "gdrive:ailab-escrow", "gdrive:ailab-escrow/old", "move.sha256", FAKE_FAIL_MOVE="b.age")
    drive = f"{tmp}/drive/ailab-escrow"
    case("upload move stops on an interrupted move",
         rc != 0 and os.path.isfile(f"{drive}/old/a.age") and os.path.isfile(f"{drive}/b.age"), o)
    rc, o = up("move", "gdrive:ailab-escrow", "gdrive:ailab-escrow/old", "move.sha256", FAKE_FAIL_MOVE="b.age")
    case("upload move resumes: the moved file counts as DONE, the rest moves",
         rc == 0 and "DONE  a.age" in o and os.path.isfile(f"{drive}/old/b.age") and not os.path.exists(f"{drive}/b.age"), o)
    up("put", "gdrive:ailab-escrow", "c.age")
    up("put", "gdrive:ailab-escrow/old", "c.age")
    rc, o = up("sums", "gdrive:ailab-escrow", "c.age")
    open(f"{out}/c.sha256", "w").write(o)
    rc, o = up("move", "gdrive:ailab-escrow", "gdrive:ailab-escrow/old", "c.sha256")
    case("upload move refuses a file present at both ends", rc != 0 and os.path.isfile(f"{drive}/c.age"), o)
    open(f"{out}/wrong.sha256", "w").write("0" * 64 + "  c.age\n")
    rc, o = up("move", "gdrive:ailab-escrow", "gdrive:ailab-escrow/new", "wrong.sha256")
    case("upload move refuses a digest mismatch", rc != 0 and os.path.isfile(f"{drive}/c.age"), o)
    rc, o = up("sums", "gdrive:ailab-escrow", "nope.age")
    case("upload sums FAILS on a missing file", rc != 0 and "FAILED" in o, o)
    rc, o = up("sums", "gdrive:ailab-escrow", "c.age", "nope.age")
    case("upload sums is all-or-nothing (no digest printed when a later read fails)",
         rc != 0 and not re.search(r"^[0-9a-f]{64}  ", o, re.M), o)
    rc, local = up("localsums", "c.age")
    rc2, remote = up("sums", "gdrive:ailab-escrow", "c.age")
    case("upload localsums equals the Drive digest", rc == 0 and rc2 == 0 and local.strip() == remote.strip(), local + remote)
    rc, o = up("put", "gdrive:ailab-escrow", "c.age")
    case("upload put of identical content counts as DONE", rc == 0 and "DONE  gdrive:ailab-escrow/c.age" in o, o)
    open(f"{out}/c.age", "wb").write(os.urandom(64))
    rc, o = up("put", "gdrive:ailab-escrow", "c.age")
    case("upload put refuses to overwrite different content", rc != 0 and "refusing to overwrite" in o, o)
    rc, o = up("put", "gdrive:elsewhere", "a.age")
    case("upload refuses a location outside gdrive:ailab-escrow", rc != 0, o)

print("selftest: " + ("OK" if BAD == 0 else f"{BAD} FAILED"))
sys.exit(1 if BAD else 0)
