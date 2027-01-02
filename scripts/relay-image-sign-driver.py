#!/usr/bin/env python3
"""relay-image-sign-driver.py: the cosign half of Relay release image signing. Runs INSIDE the signer container.

docs/runbooks/relay-image-signing.md. scripts/relay-image-sign.py does every check on the workstation, builds the
container (cosign pinned by digest, copied onto a digest-pinned python base) and starts it with this file mounted
read-only, a tmpfs at /run/signer and no secret in its environment or argv. Everything secret arrives as ONE JSON
document on stdin:

  {"vaultToken": "...",                  the per-run Transit token (policy relay-image-signer)
   "registry": "registry.chifor.me",
   "registryUser": "relay-signer", "registryPassword": "...",
   "version": "v0.18.0", "commit": "<40 hex>",
   "images": [{"repo": "relay/worker-runtime", "digest": "sha256:..."}, ...],   exactly the version's line set, in order
   "keys": {"active": "<SPKI PEM>", "standby": "<SPKI PEM>"},
   "insecureRegistry": false}            true ONLY in the end-to-end test (a plain-HTTP throwaway registry)

For each image: verify FIRST, anonymously, with the active key and the three annotations; an image that already
carries a valid signature is not signed again (a retry is safe). Otherwise `cosign sign` through OpenBao Transit
(`hashivault://relay-image-signing`; the private key never leaves the vault), legacy `sha256-<digest>.sig` tag
format, no transparency log, pushed as relay-signer; then verify again, anonymously. Standby verification is
reported, not required (it holds only after a dual-sign). Prints ONE JSON line and exits 0 only when every image
verifies with the active key. The token reaches cosign through the child process environment only; credentials
live on the tmpfs and die with the container.
"""
import base64
import json
import os
import re
import subprocess
import sys

COSIGN = "/usr/local/bin/cosign"
WORK = "/run/signer"
ACTIVE_KMS = "hashivault://relay-image-signing"
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
TAG_RE = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")   # no leading zeros, as the planner
# The images each release LINE signs, in order: a copy of scripts/relay-image-sign.py's SIGNED_REPOS_BY_LINE (this file
# runs alone inside the signer container; test_driver_and_signer_agree_on_the_repositories keeps the two equal). A line
# with no entry is refused.
_LINE_V017 = ("relay/worker-runtime", "relay/infrastructure-agent", "relay/egress-proxy")
REPOS_BY_LINE = {
    (0, 17): _LINE_V017,
    (0, 18): _LINE_V017 + ("relay/worker-runtime-pi",),
    (0, 19): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (owner, 2026-12-09)
    (0, 20): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (owner, 2026-12-10)
    (0, 21): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-11)
    (0, 22): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-13)
    (0, 23): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-14)
    (0, 24): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-15)
    (0, 25): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-15)
    (0, 26): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-20)
    (0, 27): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-22)
    (0, 28): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-23)
    (0, 29): _LINE_V017 + ("relay/worker-runtime-pi",),   # v0.18's four, same order (operator, owner's delegation, 2026-12-23)
    # The VM-per-agent provider (relay#1051): v0.18's four, then the guest artifact an agent VM image is built from.
    (0, 30): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-guest"),
    # v0.31 (relay#1051): the agent of a VM site and its installer come BEFORE the guest artifact, which stays last.
    (0, 31): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-agent", "relay/vm-agent-install", "relay/vm-guest"),
    # v0.31's seven, same order (operator, owner's delegation, 2027-01-02).
    (0, 32): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-agent", "relay/vm-agent-install", "relay/vm-guest"),
}
# The format Relay's verifier reads (bus 2614/2619): cosign v2 defaults, spelled out so a default change cannot move it.
FORMAT_FLAGS = ["--new-bundle-format=false", "--use-signing-config=false", "--tlog-upload=false"]
TIMEOUT = 300


def fail(msg: str) -> None:
    print(json.dumps({"ok": False, "error": msg}), flush=True)
    sys.exit(1)


def load_request(raw: str) -> dict:
    try:
        req = json.loads(raw)
    except ValueError:
        fail("stdin is not one JSON document")
    if not isinstance(req, dict):
        fail("stdin is not a JSON object")
    for key in ("vaultToken", "registry", "registryUser", "registryPassword", "version", "commit"):
        if not isinstance(req.get(key), str) or not req[key]:
            fail(f"missing {key}")
    if not TAG_RE.fullmatch(req["version"]) or not SHA_RE.fullmatch(req["commit"]):
        fail("version or commit malformed")
    m = TAG_RE.fullmatch(req["version"])
    repos = REPOS_BY_LINE.get((int(m.group(1)), int(m.group(2))))
    if repos is None:
        fail(f"release line of {req['version']} has no signed image set")
    images = req.get("images")
    if (not isinstance(images, list) or not all(isinstance(i, dict) for i in images)
            or [i.get("repo") for i in images] != list(repos)):
        fail(f"images must name exactly the signed repositories of {req['version']}'s line, in order")
    for i in images:
        if not isinstance(i.get("digest"), str) or not DIGEST_RE.fullmatch(i["digest"]):
            fail(f"bad digest for {i.get('repo')}")
    keys = req.get("keys")
    if not isinstance(keys, dict) or set(keys) != {"active", "standby"}:
        fail("keys must be exactly active and standby")
    for name, pem in keys.items():
        if not isinstance(pem, str) or "-----BEGIN PUBLIC KEY-----" not in pem:
            fail(f"key {name} is not a PEM public key")
    return req


def write_private(path: str, data: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)


def setup(req: dict) -> dict:
    """Two docker configs (one authenticated for the push, one EMPTY so every verify is anonymous, as Relay's is),
    and the two public keys, all on the tmpfs."""
    paths = {}
    for name in ("push", "anon", "keys"):
        d = os.path.join(WORK, name)
        os.makedirs(d, mode=0o700, exist_ok=False)
        paths[name] = d
    auth = base64.b64encode(f"{req['registryUser']}:{req['registryPassword']}".encode()).decode()
    write_private(os.path.join(paths["push"], "config.json"), json.dumps({"auths": {req["registry"]: {"auth": auth}}}))
    write_private(os.path.join(paths["anon"], "config.json"), "{}")
    for name, pem in req["keys"].items():
        write_private(os.path.join(paths["keys"], f"{name}.pem"), pem)
    return paths


def base_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VAULT_TOKEN", "BAO_TOKEN"))}
    env["HOME"] = WORK
    return env


def run_cosign(args: list, docker_config: str, token: str = "") -> subprocess.CompletedProcess:
    env = base_env()
    env["DOCKER_CONFIG"] = docker_config
    if token:
        env["VAULT_TOKEN"] = token
    return subprocess.run([COSIGN, *args], env=env, capture_output=True, text=True, timeout=TIMEOUT)


def registry_flags(req: dict) -> list:
    return ["--allow-insecure-registry=true", "--allow-http-registry=true"] if req.get("insecureRegistry") else []


def annotation_flags(ann: dict) -> list:
    out = []
    for k in ("repo", "version", "commit"):
        out += ["-a", f"{k}={ann[k]}"]
    return out


def verified(req: dict, paths: dict, ref: str, digest: str, key: str, ann: dict) -> bool:
    """Anonymous verify with one key: cosign checks the signature, the claims (the signed digest) and the
    annotations; the payload's docker-manifest-digest is checked here once more."""
    args = ["verify", "--key", os.path.join(paths["keys"], f"{key}.pem"), "--insecure-ignore-tlog=true",
            "--offline=true", "--check-claims=true", "-o", "json", *annotation_flags(ann), *registry_flags(req), ref]
    p = run_cosign(args, paths["anon"])
    if p.returncode != 0:
        return False
    try:
        sigs = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False
    return any(
        s.get("critical", {}).get("image", {}).get("docker-manifest-digest") == digest
        and all(s.get("optional", {}).get(k) == v for k, v in ann.items())
        for s in sigs if isinstance(s, dict)
    )


def tail(text: str, n: int = 1500) -> str:
    return text[-n:] if text else ""


def main() -> None:
    req = load_request(sys.stdin.read())
    paths = setup(req)
    token = req.pop("vaultToken")
    results = []
    ok = True
    for image in req["images"]:   # load_request: exactly the line's repositories, in the line's order
        repo, digest = image["repo"], image["digest"]
        ref = f"{req['registry']}/{repo}@{digest}"
        ann = {"repo": repo, "version": req["version"], "commit": req["commit"]}
        entry = {"repo": repo, "digest": digest}
        if verified(req, paths, ref, digest, "active", ann):
            entry["action"] = "already-signed"
        else:
            args = ["sign", "--key", ACTIVE_KMS, "--yes", *FORMAT_FLAGS, *annotation_flags(ann), *registry_flags(req), ref]
            p = run_cosign(args, paths["push"], token)
            entry["action"] = "signed" if p.returncode == 0 else "sign-failed"
            if p.returncode != 0:
                entry["stderr"] = tail(p.stderr)
        entry["activeVerifies"] = verified(req, paths, ref, digest, "active", ann)
        entry["standbyVerifies"] = verified(req, paths, ref, digest, "standby", ann)
        ok = ok and entry["activeVerifies"]
        results.append(entry)
    print(json.dumps({"ok": ok, "images": results}), flush=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
