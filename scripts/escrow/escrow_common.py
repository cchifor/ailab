"""Shared definitions for the owner-escrow tools (docs/runbooks/owner-escrow.md). No secrets here."""
import hashlib, io, json, sys, tarfile

# Members every tier-0 bundle MUST hold. A missing or empty one fails both the build and the verification.
REQUIRED = [
    "files/kubernetes/infra/_out/age.agekey",
    "files/kubernetes/infra/_out/kubeconfig",
    "files/kubernetes/infra/_out/talosconfig",
    "files/kubernetes/infra/terraform.tfstate",
    "files/tofu/terraform.tfstate",
    *(f"files/kubernetes/infra/{m}/terraform.tfstate"
      for m in ("agent-nodes", "cloudflare", "dev-workers", "registry-lxc", "runners")),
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
SNAP_MEMBERS = {"meta.json", "state.bin", "SHA256SUMS", "SHA256SUMS.sealed"}
SNAP_SUMMED = {"meta.json", "state.bin"}


def fail(msg):
    sys.exit(f"FAILED: {msg}")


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
    """An OpenBao raft snapshot: exactly the four members, SHA256SUMS covering meta.json and state.bin, hashes equal."""
    try:
        t = tarfile.open(fileobj=io.BytesIO(snap), mode="r:gz")
    except tarfile.TarError:
        fail("the raft snapshot is not a gzip tar")
    with t:
        names = t.getnames()
        if len(names) != len(set(names)) or set(names) != SNAP_MEMBERS:
            fail(f"raft snapshot members {sorted(names)}, want {sorted(SNAP_MEMBERS)}")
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
