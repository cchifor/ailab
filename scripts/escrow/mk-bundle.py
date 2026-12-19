"""Build the TIER-0 escrow bundle, age-encrypted to the escrow RECIPIENT (public). Needs no passphrase, writes no plaintext.

Mounts: /src/ailab = main checkout (ro), /src/ssh = the workstation's SSH directory (ro), /kube/config (ro),
/out = ESCROW_DIR holding escrow-recipient.txt.
Writes /out/tier0-<ts>.tar.age and /out/tier0-<ts>.names.txt (member names and sizes only).
Prints only names, sizes, counts and sha256s. Any failure exits non-zero with a message that carries no secret.
Then verify the bundle OFFLINE with verify-bundle.py (that step needs the owner's passphrase).
"""
import hashlib, io, json, os, subprocess, sys, tarfile, time

sys.path.insert(0, "/tools")
import pyrage  # noqa: E402
from pyrage import x25519  # noqa: E402
from escrow_common import EXCLUDE, REQUIRED, SECRETS, check_snapshot, check_secrets_json, fail  # noqa: E402

os.umask(0o077)
TS = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
R, OUT = os.environ.get("ESCROW_SRC", "/src/ailab"), os.environ.get("ESCROW_OUT", "/out")
SSH = os.environ.get("ESCROW_SSH", "/src/ssh")


def walk_error(e):
    fail(f"cannot read {getattr(e, 'filename', '?')}")


recip = open(f"{OUT}/escrow-recipient.txt").read().strip()
if not (recip.startswith("age1") and len(recip) == 62):
    fail("escrow-recipient.txt does not hold one age recipient")
# The reviewed public key in the repo is the reference. A stale or swapped ESCROW_DIR file would encrypt every tier-0
# secret to the wrong key; only a re-key (before its PR updates recipient.txt) may differ, and must say so.
repo_recip = open(os.environ.get("ESCROW_REPO_RECIPIENT", "/tools/recipient.txt")).read().strip()
if recip != repo_recip:
    if os.environ.get("ESCROW_REKEY") != "1":
        fail("ESCROW_DIR/escrow-recipient.txt differs from scripts/escrow/recipient.txt (set ESCROW_REKEY=1 only during a re-key)")
    print("NOTE: re-key: encrypting to ESCROW_DIR's new recipient, not scripts/escrow/recipient.txt")
rcpt = x25519.Recipient.from_str(recip)

members, sources = {}, {}  # name -> bytes, name -> source path (for the second read)


def add(name, path):
    members[name], sources[name] = open(path, "rb").read(), path


# --- A. files from the main checkout and the SSH directory
outd = f"{R}/kubernetes/infra/_out"
SKIP = (".exe", ".tfplan", ".snap", ".dump", ".log", ".csv", ".plan.txt", ".apply.txt")
SKIP_PREFIX = ("qnap-", "protection-", "platform-main-protection-", "kubelet-patch", "bringup-runner", "env-pool-retired")
for n in sorted(os.listdir(outd)):
    p = f"{outd}/{n}"
    if (os.path.isfile(p) and n not in EXCLUDE and not n.endswith(SKIP) and not n.startswith(SKIP_PREFIX) and ".tfstate." not in n
            and os.path.getsize(p) < 1_000_000):
        add(f"files/kubernetes/infra/_out/{n}", p)
for base in (f"{R}/kubernetes/infra", f"{R}/tofu"):
    for d, dirs, files in os.walk(base, onerror=walk_error):
        dirs[:] = [x for x in dirs if x not in (".terraform", "_out")]
        for n in files:
            if n == "terraform.tfstate" or (n.endswith(".tfvars") and not n.endswith(".example")):
                p = os.path.join(d, n)
                add("files/" + os.path.relpath(p, R), p)
if os.path.isfile(f"{R}/.env"):
    add("files/.env", f"{R}/.env")
for n in sorted(os.listdir(SSH)):
    if n.startswith("id_") or n == "known_hosts":
        add(f"files/ssh/{n}", f"{SSH}/{n}")

# --- B. cluster Secrets (kubectl stdout only, memory only; exact UTF-8 or fail, never a lossy decode)
K = [os.environ.get("ESCROW_KUBECTL", "kubectl"), "--kubeconfig", os.environ.get("KUBECONFIG", "/kube/config"),
     "--context", "admin@ai"]


def read_secrets():
    import base64
    out = {}
    for ref in SECRETS:
        ns, name = ref.split("/")
        r = subprocess.run(K + ["-n", ns, "get", "secret", name, "-o", "json"], capture_output=True)
        if r.returncode != 0:
            fail(f"cannot read Secret {ref} (kubectl rc={r.returncode})")
        vals = {}
        for k, v in (json.loads(r.stdout).get("data") or {}).items():
            try:
                vals[k] = base64.b64decode(v, validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                fail(f"Secret {ref} key {k} is not exact UTF-8 text")
        out[ref] = vals
    return json.dumps(out, indent=1, sort_keys=True).encode()


members["cluster/secrets.json"] = read_secrets()
check_secrets_json(members["cluster/secrets.json"])

# --- C. a fresh OpenBao raft snapshot. The root token goes to the pod on stdin, never in argv. The pod-side copy sits
# in RAM (/dev/shm; the run fails if it is not writable) and is removed on any exit. Errors report only the exit code.
tok = json.loads(members["cluster/secrets.json"])["openbao/openbao-breakglass-token"]["root_token"].strip()
script = ('IFS= read -r BAO_TOKEN; export BAO_TOKEN; '
          'export BAO_ADDR=https://openbao-0.openbao-internal.openbao.svc.cluster.local:8200; '
          '[ -d /dev/shm ] && [ -w /dev/shm ] || exit 2; f=$(mktemp -p /dev/shm snap.XXXXXX) || exit 2; '
          'trap \'rm -f "$f"\' EXIT INT TERM; '
          'bao operator raft snapshot save "$f" >/dev/null 2>&1 || exit 3; cat "$f"')
r = subprocess.run(K + ["-n", "openbao", "exec", "-i", "openbao-0", "-c", "openbao", "--", "sh", "-c", script],
                   input=(tok + "\n").encode(), capture_output=True)
del tok
if r.returncode != 0:
    fail(f"raft snapshot failed (rc={r.returncode}; 2 = no writable /dev/shm in the pod); check `bao operator raft` on openbao-0")
snap_names = check_snapshot(r.stdout)
members[f"cluster/openbao-raft-{TS}.snap"] = r.stdout
print(f"raft snapshot: {len(r.stdout)} bytes, members {snap_names}, SHA256SUMS verified")

for n in REQUIRED:
    if not members.get(n):
        fail(f"required member {n} is missing or empty")

# --- second read: every source file and the cluster Secrets must be unchanged since the first read
for n, p in sources.items():
    if open(p, "rb").read() != members[n]:
        fail(f"source of {n} changed during the run; run again")
if read_secrets() != members["cluster/secrets.json"]:
    fail("cluster Secrets changed during the run; run again")

# --- manifest + tar + encrypt, in memory
manifest = {n: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in members.items()}
mbytes = json.dumps({"created": TS, "recipient": recip, "members": manifest}, indent=1, sort_keys=True).encode()
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as t:
    for n, b in [*members.items(), ("MANIFEST.json", mbytes)]:
        ti = tarfile.TarInfo(n)
        ti.size, ti.mtime, ti.mode = len(b), int(time.time()), 0o600
        t.addfile(ti, io.BytesIO(b))
enc = pyrage.encrypt(buf.getvalue(), [rcpt])
del buf, members

bundle = f"tier0-{TS}.tar.age"
with open(f"{OUT}/{bundle}", "xb") as f:
    f.write(enc)
if open(f"{OUT}/{bundle}", "rb").read() != enc:
    fail("the written bundle differs from memory")
with open(f"{OUT}/tier0-{TS}.names.txt", "x") as f:
    for n, meta in manifest.items():
        f.write(f"{meta['size']:>9}  {n}\n")
print(f"members: {len(manifest)} (files {sum(n.startswith('files/') for n in manifest)}, "
      f"cluster {sum(n.startswith('cluster/') for n in manifest)}) + MANIFEST.json")
print(f"bundle: {bundle} {len(enc)} bytes sha256={hashlib.sha256(enc).hexdigest()}")
print(f"NEXT: verify it offline with the passphrase: verify-bundle.py {bundle}")
