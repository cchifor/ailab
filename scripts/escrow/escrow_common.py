"""Shared definitions for the owner-escrow tools (docs/runbooks/owner-escrow.md). No secrets here."""
import gzip, hashlib, io, json, sys, tarfile, zlib

# Members every tier-0 bundle MUST hold: the live tofu modules' state and tfvars, the keys, and the cluster Secrets.
# The admin@ai kubeconfig is deliberately NOT a member (ADR 0021 s5: reproducible with `talosctl kubeconfig` from the
# escrowed talosconfig, so a standing copy adds no recoverability). mk-bundle.py skips it; see EXCLUDE.
# A missing or empty one fails both the build and the verification. kubernetes/infra/reviewers is not listed: the
# reviewer VMs are out of band (CLAUDE.md inventory) and that module has no live state in the main checkout.
_MODULES = ("kubernetes/infra", "kubernetes/infra/agent-nodes", "kubernetes/infra/cloudflare",
            "kubernetes/infra/dev-workers", "kubernetes/infra/registry-lxc", "kubernetes/infra/runners", "tofu")
REQUIRED = [
    "files/kubernetes/infra/_out/age.agekey",
    "files/kubernetes/infra/_out/talosconfig",
    "files/kubernetes/infra/_out/talos-backup-age.key",  # tier C: decrypts the etcd snapshots (ADR 0021 s5)
    *(f"files/{m}/terraform.tfstate" for m in _MODULES),
    *(f"files/{m}/terraform.tfvars" for m in _MODULES),
    "files/kubernetes/infra/agent-nodes/relay-workers.auto.tfvars",
    "files/ssh/id_ed25519",
    "files/ssh/id_ed25519.pub",
    "cluster/secrets.json",
]
# Cluster Secrets copied into cluster/secrets.json, with the keys that must be present and non-empty.
SECRETS = {
    "openbao/openbao-keys": ("unseal_key",),
    "openbao/openbao-breakglass-token": ("root_token",),
    "velero/velero-repo-credentials": ("repository-password",),
}
# _out files never bundled, by exact name.
EXCLUDE = {"kubeconfig"}
SNAP_MEMBERS = {"meta.json", "state.bin", "SHA256SUMS", "SHA256SUMS.sealed"}
SNAP_SUMMED = {"meta.json", "state.bin"}


def fail(msg):
    sys.exit(f"FAILED: {msg}")


def refuse(msg):
    sys.exit(f"REFUSED: {msg}")


def read_passphrase():
    """The passphrase from STDIN: one line of printable ASCII without surrounding whitespace, or a refusal.
    Every tool that takes the passphrase uses this, so they all accept exactly the same bytes. Prints nothing."""
    raw = sys.stdin.buffer.read()
    try:
        pw = raw.decode("ascii")
    except UnicodeDecodeError:
        refuse("the passphrase must be printable ASCII only")
    pw = pw.rstrip("\r\n")
    if not pw or "\n" in pw or "\r" in pw:
        refuse("stdin must hold exactly one non-empty line")
    if not all(32 <= ord(c) < 127 for c in pw):
        refuse("the passphrase must be printable ASCII only")
    if pw != pw.strip():
        refuse("the passphrase starts or ends with whitespace (a copy/paste artefact?); remove it and retry")
    return pw


def read_identity_blob(path):
    """escrow-identity.age, refused unless it looks like an age passphrase (scrypt) file. A damaged or wrong file is
    reported as FAILED, never as a passphrase mismatch, so nobody re-keys because of a broken local copy."""
    try:
        blob = open(path, "rb").read()
    except OSError:
        fail(f"cannot read {path}")
    if not blob.startswith(b"age-encryption.org/v1\n-> scrypt ") or b"\n--- " not in blob[:400]:
        fail("escrow-identity.age is not an age passphrase file (damaged, truncated or the wrong file)")
    return blob


def check_secrets_json(b):
    """cluster/secrets.json must name every Secret with every required key non-empty. Prints nothing from it."""
    try:
        d = json.loads(b)
    except ValueError:
        fail("cluster/secrets.json is not JSON")
    for ref, keys in SECRETS.items():
        for k in keys:
            v = d.get(ref, {}).get(k)
            if not isinstance(v, str) or not v.strip():
                fail(f"cluster/secrets.json lacks a non-empty {ref} {k}")


def check_snapshot(snap):
    """An OpenBao raft snapshot: a complete gzip stream (CRC and footer), exactly the four members, each a non-empty
    regular file, SHA256SUMS covering exactly meta.json and state.bin, and the hashes equal."""
    try:
        gzip.decompress(snap)
    except (OSError, EOFError, zlib.error):
        fail("the raft snapshot is not a complete gzip stream")
    with tarfile.open(fileobj=io.BytesIO(snap), mode="r:gz") as t:
        mems = t.getmembers()
        names = [m.name for m in mems]
        if len(names) != len(set(names)) or set(names) != SNAP_MEMBERS:
            fail(f"raft snapshot members {sorted(names)}, want {sorted(SNAP_MEMBERS)}")
        for m in mems:
            if not m.isfile() or m.size == 0:
                fail(f"raft snapshot member {m.name} is not a non-empty regular file")
        sums = {}
        for line in t.extractfile("SHA256SUMS").read().decode("ascii", "replace").splitlines():
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) != 2 or len(parts[0]) != 64:
                fail("raft snapshot SHA256SUMS has a malformed line")
            h, n = parts
            if n in sums:
                fail(f"raft snapshot SHA256SUMS lists {n} twice")
            sums[n] = h
        if set(sums) != SNAP_SUMMED:
            fail(f"raft snapshot SHA256SUMS covers {sorted(sums)}, want {sorted(SNAP_SUMMED)}")
        for n, h in sums.items():
            if hashlib.sha256(t.extractfile(n).read()).hexdigest() != h:
                fail(f"raft snapshot member {n} does not match its SHA256SUMS line")
    return sorted(names)
