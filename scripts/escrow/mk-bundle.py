"""Build the TIER-0 escrow bundle, age-encrypted to the escrow recipient; never writes plaintext to disk.

STDIN line 1 = the owner passphrase (only to unlock the escrow identity for the in-run verification; never printed).
Mounts (ro): /src/ailab = main checkout, /src/ssh = the workstation's SSH key pair, /kube/config, /out/escrow-identity.age
+ /out/escrow-recipient.txt. Writes /out/tier0-<ts>.tar.age and /out/tier0-<ts>.names.txt (member names + sizes only).
Prints only names, sizes, counts and the bundle's sha256.
"""
import hashlib, io, json, os, re, subprocess, sys, tarfile, time, base64
import pyrage
from pyrage import passphrase as pp, x25519

TS = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
R = "/src/ailab"
OUT = "/out"
recip = open(f"{OUT}/escrow-recipient.txt").read().strip()
pw = sys.stdin.buffer.read().decode("utf-8").rstrip("\r\n")

members = {}  # name -> bytes

# --- A. files from the workstation checkout
EXCL = re.compile(r"\.(exe|tfplan|snap|dump|log|csv)$|\.plan\.txt$|\.apply\.txt$|^qnap-|protection-|^kubelet-patch|"
                  r"^bringup-runner|^env-pool-retired|\.tfstate\.")
outd = f"{R}/kubernetes/infra/_out"
for n in sorted(os.listdir(outd)):
    p = f"{outd}/{n}"
    if os.path.isfile(p) and not EXCL.search(n) and os.path.getsize(p) < 1_000_000:
        members[f"files/kubernetes/infra/_out/{n}"] = open(p, "rb").read()
for base in (f"{R}/kubernetes/infra", f"{R}/tofu"):
    for d, dirs, files in os.walk(base):
        dirs[:] = [x for x in dirs if x not in (".terraform", "_out")]
        for n in files:
            if n == "terraform.tfstate" or n.endswith(".tfvars") and not n.endswith(".example"):
                p = os.path.join(d, n)
                members["files/" + os.path.relpath(p, R)] = open(p, "rb").read()
if os.path.isfile(f"{R}/.env"):
    members["files/.env"] = open(f"{R}/.env", "rb").read()
for n in sorted(os.listdir("/src/ssh")):
    if n.startswith("id_") or n == "known_hosts":
        members[f"files/ssh/{n}"] = open(f"/src/ssh/{n}", "rb").read()

# --- B. cluster Secrets (kubectl stdout only, memory only)
K = ["kubectl", "--kubeconfig", "/kube/config", "--context", "admin@ai"]
def secret(ns, name):
    j = json.loads(subprocess.run(K + ["-n", ns, "get", "secret", name, "-o", "json"], check=True,
                                  capture_output=True).stdout)
    return {k: base64.b64decode(v).decode("utf-8", "replace") for k, v in (j.get("data") or {}).items()}
sec = {f"{ns}/{n}": secret(ns, n) for ns, n in (("openbao", "openbao-keys"), ("openbao", "openbao-breakglass-token"),
                                               ("velero", "velero-repo-credentials"))}
members["cluster/secrets.json"] = json.dumps(sec, indent=1, sort_keys=True).encode()

# --- C. a fresh OpenBao raft snapshot (root token on stdin to the pod; never argv)
tok = sec["openbao/openbao-breakglass-token"]["root_token"].strip()
script = ('IFS= read -r BAO_TOKEN; export BAO_TOKEN; '
          'export BAO_ADDR=https://openbao-0.openbao-internal.openbao.svc.cluster.local:8200; '
          'f=$(mktemp -p /tmp snap.XXXXXX) && bao operator raft snapshot save "$f" >&2 && cat "$f"; rc=$?; rm -f "$f"; exit $rc')
r = subprocess.run(K + ["-n", "openbao", "exec", "-i", "openbao-0", "-c", "openbao", "--", "sh", "-c", script],
                   input=(tok + "\n").encode(), capture_output=True)
if r.returncode != 0:
    sys.exit(f"snapshot failed rc={r.returncode} stderr={r.stderr.decode()[-300:]}")
snap = r.stdout
with tarfile.open(fileobj=io.BytesIO(snap), mode="r:gz") as t:
    names = t.getnames()
    sums = {l.split()[1]: l.split()[0] for l in t.extractfile("SHA256SUMS").read().decode().splitlines() if l.strip()}
    for n, h in sums.items():
        assert hashlib.sha256(t.extractfile(n).read()).hexdigest() == h, f"snapshot member {n} hash mismatch"
print(f"raft snapshot: {len(snap)} bytes, members {names}, internal SHA256SUMS verified ({len(sums)})")
members[f"cluster/openbao-raft-{TS}.snap"] = snap
del tok

# --- manifest + tar (in memory)
manifest = {n: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in members.items()}
members["MANIFEST.json"] = json.dumps({"created": TS, "recipient": recip, "members": manifest}, indent=1).encode()
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as t:
    for n, b in members.items():
        ti = tarfile.TarInfo(n); ti.size = len(b); ti.mtime = int(time.time()); ti.mode = 0o600
        t.addfile(ti, io.BytesIO(b))
plain = buf.getvalue()
enc = pyrage.encrypt(plain, [x25519.Recipient.from_str(recip)])

# --- verify: unlock the identity, decrypt, compare every member with the manifest AND a second read of each file
ident = x25519.Identity.from_str(pp.decrypt(open(f"{OUT}/escrow-identity.age", "rb").read(), pw).decode())
assert str(ident.to_public()) == recip
dec = pyrage.decrypt(enc, [ident])
with tarfile.open(fileobj=io.BytesIO(dec), mode="r:gz") as t:
    got = {m.name: t.extractfile(m).read() for m in t.getmembers()}
for n, meta in manifest.items():
    assert hashlib.sha256(got[n]).hexdigest() == meta["sha256"], f"member {n} differs after decrypt"
    if n.startswith("files/"):
        src = f"/src/ssh/{n[len('files/ssh/'):]}" if n.startswith("files/ssh/") else f"{R}/{n[len('files/'):]}"
        assert hashlib.sha256(open(src, "rb").read()).hexdigest() == meta["sha256"], f"source {n} re-read differs"
del ident, dec, got, plain, pw

with open(f"{OUT}/tier0-{TS}.tar.age", "xb") as f:
    f.write(enc)
assert hashlib.sha256(open(f"{OUT}/tier0-{TS}.tar.age", "rb").read()).hexdigest() == hashlib.sha256(enc).hexdigest()
with open(f"{OUT}/tier0-{TS}.names.txt", "x") as f:
    for n, meta in manifest.items():
        f.write(f"{meta['size']:>9}  {n}\n")
print(f"members: {len(manifest)} (files {sum(n.startswith('files/') for n in manifest)}, cluster {sum(n.startswith('cluster/') for n in manifest)})")
print(f"bundle: /out/tier0-{TS}.tar.age {len(enc)} bytes sha256={hashlib.sha256(enc).hexdigest()}")
print("verify: decrypted with the passphrase-unlocked escrow identity; every member matches its manifest hash and a second read of its source")
