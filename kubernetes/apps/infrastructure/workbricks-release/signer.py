#!/usr/bin/env python3
"""The Workbricks image signer (ADR 0051): signs the cell's images for reviewed main merges only.

It runs as the Job of CronJob workbricks-image-signer (signer-cronjob.yaml), as ServiceAccount
workbricks-image-signer, and never builds or runs Workbricks code beyond the pinned signing command. Each run:

  1. reads the forge as the read-only reader (C6) and refuses unless main's protection is no weaker than PROTECTION;
  2. lists the newest LOOKBACK push runs of Workbricks' release.yml on main whose job `build` succeeded, and takes
     their IMAGE/MANIFEST lines (exactly one pair per unit, in UNITS order);
  3. skips a run whose every digest already carries a signature and an attestation that verify under a pinned key
     (keys/, the keys admission pins) for that commit;
  4. checks the oldest unsigned run as Relay's plan does (docs/runbooks/relay-image-signing.md): its SHA is on main's
     first-parent chain; it is the merge of a PR whose head is its second parent, merged by a review bot or the owner,
     whose head both review bots approved, by account id; each manifest's build_revision is the SHA; the registry
     serves each digest at its unit's repository. A refused run is reported and the next one is checked;
  5. fetches publish_image.py (and the one module it imports) at PIN's commit and refuses unless each file's sha256
     is PIN's;
  6. logs in to OpenBao with the pod's projected token (role workbricks-c1-image-signer), refuses unless the token's
     use cap covers the run and the vault's public keys are the pinned ones, then runs
     `publish_image.py sign <repo>@<digest> <manifest file> <SHA> run=<id> ref=refs/heads/main` per unsigned unit;
  7. revokes its token, whatever happened.

At most one run is signed per invocation, so one token's use cap covers it (uses_needed). Exit 0 when nothing needed
signing or the run was signed; 1 when a run was refused or a step failed (the Job fails, so it is seen).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WORKBRICKS = "cchifor/workbricks"
EXPECTED_FORGE_USER = "workbricks-release-reader"
WORKFLOW_PATH = "release.yml@refs/heads/main"
BUILD_JOB = "build"
REGISTRY = "registry.chifor.me"
UNITS = ("sandbox", "sandbox-router")
REPOSITORIES = tuple(f"{REGISTRY}/workbricks/{unit}" for unit in UNITS)
# Review bots by ACCOUNT ID (a re-created account with the same name is not the reviewer), as Relay's signer.
BOTS = {47: "reviewer-claude", 48: "reviewer-codex"}
MERGERS = {**BOTS, 3: "chifor"}
# main's protection as read 2026-12-25 through GET /repos/cchifor/workbricks/branches/main (the reader cannot read
# the detailed branch_protections API, which needs repo admin). Weaker is refused; stronger passes.
PROTECTION = {"required_approvals": 2, "status_check_contexts": ("CI / verify (pull_request)",)}
LOOKBACK = 20          # release.yml push runs considered per invocation, newest first
FIRST_PARENT_HOPS = 100  # how far down main's first-parent chain a candidate may sit
COMMIT_PAGES = 30       # commits-listing pages read to walk that chain
TRANSIT_KEY = "workbricks-c1-image"
KEY_FILES = {"workbricks-c1-image": "workbricks-c1-image.pub",
             "workbricks-c1-image-standby": "workbricks-c1-image-standby.pub"}
VAULT_ROLE = "workbricks-c1-image-signer"
# The vault requests one run makes, measured with cosign 3.1.3 and PIN's publish_image.py against OpenBao 2.6 (a
# token's num_uses read before and after each `sign`): 5 per unit (cosign sign: key read + sign; cosign attest: key
# read + sign; publish_image's verify: key read), plus this script's two key reads and its revoke-self. Two units: 13,
# the role's token_num_uses (security/openbao/workbricks-c1-provision-job.yaml). Re-measure when PIN moves.
USES_PER_UNIT = 5
USES_FIXED = 3
# The Workbricks code that signs: fetched at this commit and run only when each file's sha256 matches. A change is a
# reviewed ailab change (and a re-measure of USES_PER_UNIT). The commit is P1's head (workbricks
# feat/publish-image-build-push-sign); the unsuspend sets it to P1's merge commit on main (signer-cronjob.yaml).
PIN = {
    "commit": "56be2cb19e6680e1b84596305ae83ee26c1d2e54",
    "files": {
        "scripts/publish_image.py": "9f6744619b3dfbf18fbb0f19370baa13821ee50d3299773f30eda637e72ee6b9",
        "scripts/guards/check_vulnerabilities.py": "4b3e317b479d0f79148a2498d6ae16c8c065e48eb7d832b608a66bb76b788a0d",
    },
}
PREDICATE_TYPE = "urn:workbricks:build-manifest:v1"
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"
LEGACY_SIGNATURE_TYPE = "cosign container image signature"

SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
MERGE_RE = re.compile(r"Merge pull request '.*' \(#(\d+)\) from (\S+) into main")
TIMESTAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT[0-9:.]+Z ")


class Refused(Exception):
    """A check failed: nothing is signed for that run."""


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise Refused(msg)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect would replay the token elsewhere: never follow one
        return None


# ---- forge -----------------------------------------------------------------------------------------------------------

class Forge:
    """Read-only Gitea access as EXPECTED_FORGE_USER. The token never leaves this object."""

    def __init__(self, base: str, token: str, opener=None):
        self._api = base.rstrip("/") + "/api/v1"
        self._token = token
        self._open = (opener or urllib.request.build_opener(_NoRedirect)).open
        me = self.api("/user")
        require(me.get("login") == EXPECTED_FORGE_USER and me.get("is_admin") is False,
                f"the forge credential is not the non-admin {EXPECTED_FORGE_USER}")

    def get(self, path: str) -> bytes:
        req = urllib.request.Request(self._api + path, headers={"Authorization": "token " + self._token,
                                                                "User-Agent": "workbricks-image-signer/1.0"})
        try:
            with self._open(req, timeout=60) as r:
                require(r.status == 200, f"GET {path.split('?')[0]} answered {r.status}")
                return r.read()
        except urllib.error.HTTPError as e:
            raise Refused(f"GET {path.split('?')[0]} answered {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise Refused(f"GET {path.split('?')[0]} failed: {getattr(e, 'reason', e)}") from None

    def api(self, path: str):
        return json.loads(self.get(path).decode("utf-8"))


def check_protection(branch: dict) -> None:
    require(branch.get("protected") is True, "main is not a protected branch")
    require(isinstance(branch.get("required_approvals"), int)
            and branch["required_approvals"] >= PROTECTION["required_approvals"],
            f"main requires {branch.get('required_approvals')} approvals, fewer than {PROTECTION['required_approvals']}")
    require(branch.get("enable_status_check") is True, "main's status check is off")
    missing = set(PROTECTION["status_check_contexts"]) - set(branch.get("status_check_contexts") or [])
    require(not missing, f"main no longer requires the status checks {sorted(missing)}")


# ---- the build job's lines (L10o's signer interface) ------------------------------------------------------------------

def release_lines(log_text: str) -> list:
    """[(repository, digest, manifest bytes)] in UNITS order, from the IMAGE and MANIFEST lines of the job `build`'s
    log: exactly `IMAGE <repo> <digest>`, `MANIFEST <repo> <manifest>` per unit, in that order, and no other such
    line. Gitea prefixes each log line with a timestamp, which is dropped."""
    seen = []
    for raw in log_text.splitlines():
        line = raw.rstrip("\r")
        if TIMESTAMP_RE.match(line):
            line = line.split(" ", 1)[1]
        if line.startswith(("IMAGE ", "MANIFEST ")):
            parts = line.split(" ", 2)
            require(len(parts) == 3, f"a malformed {parts[0]} line")
            seen.append(tuple(parts))
    want = [(kind, repo) for repo in REPOSITORIES for kind in ("IMAGE", "MANIFEST")]
    require([(k, r) for k, r, _ in seen] == want,
            f"the job's IMAGE/MANIFEST lines are {[(k, r) for k, r, _ in seen]}, not one pair per unit {want}")
    out = []
    for (_, repo, digest), (_, _, manifest) in zip(seen[0::2], seen[1::2]):
        require(DIGEST_RE.fullmatch(digest) is not None, f"{repo}'s digest is not sha256:<64 hex>")
        out.append((repo, digest, manifest.encode("utf-8")))
    return out


def check_manifest(manifest: bytes, sha: str, repo: str) -> None:
    try:
        value = json.loads(manifest)
    except ValueError:
        raise Refused(f"{repo}'s manifest is not JSON") from None
    require(isinstance(value, dict), f"{repo}'s manifest is not a JSON object")
    require(value.get("build_revision") == sha, f"{repo}'s manifest names revision {value.get('build_revision')!r}, not {sha}")


# ---- candidates and the plan ------------------------------------------------------------------------------------------

def release_runs(forge: Forge) -> list:
    """The newest LOOKBACK push runs of release.yml on main, newest first, each with its single job `build` if that
    job succeeded; a run without one is left out."""
    runs, page = [], 1
    while len(runs) < LOOKBACK and page <= 10:
        batch = forge.api(f"/repos/{WORKBRICKS}/actions/runs?event=push&branch=main&limit=50&page={page}")
        items = batch.get("workflow_runs") or []
        runs += [r for r in items if r.get("path") == WORKFLOW_PATH and r.get("event") == "push"]
        if len(items) < 50:
            break
        page += 1
    out = []
    for run in runs[:LOOKBACK]:
        jobs = forge.api(f"/repos/{WORKBRICKS}/actions/runs/{int(run['id'])}/jobs").get("jobs") or []
        builds = [j for j in jobs if j.get("name") == BUILD_JOB]
        if len(builds) == 1 and builds[0].get("status") == "completed" and builds[0].get("conclusion") == "success":
            out.append((run, builds[0]))
    return out


def first_parents(forge: Forge, head: str) -> dict:
    """{sha: commit} for main's first-parent chain from `head`, at most FIRST_PARENT_HOPS deep, from the commits
    listing (each entry carries its parents)."""
    known, chain, page, sha = {}, {}, 1, head
    while sha and len(chain) < FIRST_PARENT_HOPS:
        while sha not in known:
            if page > COMMIT_PAGES:
                return chain
            batch = forge.api(f"/repos/{WORKBRICKS}/commits?sha={head}&limit=50&page={page}"
                              "&stat=false&verification=false&files=false")
            if not batch:
                return chain
            known.update({c["sha"]: c for c in batch})
            page += 1
        chain[sha] = known[sha]
        parents = known[sha].get("parents") or []
        sha = parents[0]["sha"] if parents else ""
    return chain


def bot_approved_head(reviews: list, head: str) -> dict:
    """For each bot: its LAST verdict (APPROVED or REQUEST_CHANGES), not dismissed and not stale, must approve head."""
    out = {}
    for bot_id, login in BOTS.items():
        verdicts = [r for r in reviews
                    if (r.get("user") or {}).get("id") == bot_id and r.get("state") in ("APPROVED", "REQUEST_CHANGES")]
        require(bool(verdicts), f"{login} (id {bot_id}) never gave a verdict on the PR")
        last = max(verdicts, key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0))
        require(last.get("state") == "APPROVED", f"{login}'s last verdict is {last.get('state')}")
        require(last.get("commit_id") == head, f"{login} approved {str(last.get('commit_id'))[:12]}, not the head {head[:12]}")
        require(not last.get("dismissed") and not last.get("stale"), f"{login}'s approval is dismissed or stale")
        out[login] = last.get("id")
    return out


def check_run(forge: Forge, run: dict, job: dict, chain: dict, registry_check) -> dict:
    """Every check of the module docstring's step 4 for one run; its plan, or Refused."""
    sha = run.get("head_sha") or ""
    require(SHA_RE.fullmatch(sha) is not None, f"run {run.get('id')}'s head_sha is not a 40-hex SHA")
    require(run.get("event") == "push" and run.get("path") == WORKFLOW_PATH and run.get("head_branch") == "main",
            f"run {run.get('id')} is not a push run of {WORKFLOW_PATH}")
    require(job.get("head_sha") == sha, f"run {run['id']}'s job {BUILD_JOB} ran at another commit")
    require(sha in chain, f"{sha[:12]} is not on main's first-parent chain (within {FIRST_PARENT_HOPS} commits)")
    commit = chain[sha]
    parents = [p["sha"] for p in commit.get("parents") or []]
    require(len(parents) == 2, f"{sha[:12]} is not a merge commit")
    message = (commit.get("commit") or {}).get("message") or ""
    m = MERGE_RE.fullmatch(message.splitlines()[0].strip() if message.strip() else "")
    require(m is not None, f"{sha[:12]} is not a PR merge into main")
    number = int(m.group(1))
    pr = forge.api(f"/repos/{WORKBRICKS}/pulls/{number}")
    require(pr.get("merged") is True and pr.get("merge_commit_sha") == sha, f"PR #{number} did not merge as {sha[:12]}")
    require((pr.get("base") or {}).get("ref") == "main", f"PR #{number} does not target main")
    head = (pr.get("head") or {}).get("sha")
    require(head == parents[1], f"PR #{number}'s head is not the merge commit's second parent")
    merged_by = (pr.get("merged_by") or {}).get("id")
    require(merged_by in MERGERS, f"PR #{number} was not merged by a review bot or the owner")
    reviews, page = [], 1
    while True:
        batch = forge.api(f"/repos/{WORKBRICKS}/pulls/{number}/reviews?limit=50&page={page}")
        reviews += batch
        if len(batch) < 50:
            break
        page += 1
    approvals = bot_approved_head(reviews, head)
    log = forge.get(f"/repos/{WORKBRICKS}/actions/jobs/{int(job['id'])}/logs").decode("utf-8", "replace")
    images = release_lines(log)
    for repo, digest, manifest in images:
        check_manifest(manifest, sha, repo)
        got = registry_check(repo, digest)
        require(got == digest, f"{repo}@{digest}: the registry answered digest {got!r}")
    return {"run": int(run["id"]), "commit": sha, "pr": number, "prHead": head, "mergedBy": MERGERS[merged_by],
            "approvals": approvals, "images": images}


def manifest_digest(repo: str, digest: str, opener=None) -> str:
    """Anonymous manifest read at the registry; returns its Docker-Content-Digest."""
    host, _, path = repo.partition("/")
    accept = "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
    req = urllib.request.Request(f"https://{host}/v2/{path}/manifests/{digest}", method="HEAD",
                                 headers={"Accept": accept, "User-Agent": "workbricks-image-signer/1.0"})
    try:
        with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=60) as r:
            require(r.status == 200, f"{repo}@{digest} answered {r.status}")
            return r.headers.get("Docker-Content-Digest", "")
    except urllib.error.HTTPError as e:
        raise Refused(f"{repo}@{digest} is not in the registry ({e.code})") from None
    except (urllib.error.URLError, OSError) as e:
        raise Refused(f"{repo}@{digest}: the registry cannot be read ({getattr(e, 'reason', e)})") from None


# ---- signatures, keys and the pinned code -----------------------------------------------------------------------------

def pem_der(pem: str) -> bytes:
    lines = [l.strip() for l in pem.strip().splitlines() if l.strip()]
    require(lines[:1] == ["-----BEGIN PUBLIC KEY-----"] and lines[-1:] == ["-----END PUBLIC KEY-----"], "not a PEM public key")
    return base64.b64decode("".join(lines[1:-1]), validate=True)


def signed(cosign, reference: str, sha: str, key_paths: list, run=subprocess.run) -> bool:
    """Whether `reference` carries a legacy signature for commit `sha` and an attestation of its build manifest that
    verify under one of the pinned keys (anonymous reads; no vault). A `.sig` that does not verify is not a signature:
    the release CI's registry user can push one (ADR 0051, R6)."""
    digest = reference.partition("@")[2]
    for key in key_paths:
        common = ["--key", str(key), "--insecure-ignore-tlog"]
        p = run([cosign, "verify", *common, "--output", "json", reference], capture_output=True, timeout=120)
        try:
            entries = json.loads(p.stdout.decode("utf-8") or "[]") if p.returncode == 0 else []
        except ValueError:
            entries = []
        ok = any(isinstance(e, dict) and (e.get("critical") or {}).get("type") == LEGACY_SIGNATURE_TYPE
                 and ((e.get("critical") or {}).get("image") or {}).get("docker-manifest-digest") == digest
                 and (e.get("optional") or {}).get("commit") == sha for e in entries)
        if ok and run([cosign, "verify-attestation", *common, "--type", PREDICATE_TYPE, reference],
                      capture_output=True, timeout=120).returncode == 0:
            return True
    return False


def uses_needed(units: int) -> int:
    return USES_FIXED + USES_PER_UNIT * units


def fetch_pinned(forge: Forge, dest: Path) -> Path:
    """PIN's files under dest/ at their repository paths; Refused unless each one's sha256 is PIN's."""
    for rel, want in PIN["files"].items():
        data = forge.get(f"/repos/{WORKBRICKS}/raw/{urllib.parse.quote(rel)}?ref={PIN['commit']}")
        got = hashlib.sha256(data).hexdigest()
        require(got == want, f"{rel} at {PIN['commit'][:12]} has sha256 {got}, not the pinned {want}")
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(data)
    return dest / "scripts" / "publish_image.py"


class Vault:
    """OpenBao over TLS with the namespace's CA. The token never leaves this object and the signing subprocess."""

    def __init__(self, addr: str, cafile: str):
        self.addr, self.token = addr.rstrip("/"), ""
        self._ctx = ssl.create_default_context(cafile=cafile)

    def call(self, method: str, path: str, body=None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", **({"X-Vault-Token": self.token} if self.token else {})}
        req = urllib.request.Request(f"{self.addr}/v1/{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30, context=self._ctx) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise Refused(f"vault {method} {path} answered {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise Refused(f"vault {method} {path} failed: {getattr(e, 'reason', e)}") from None

    def login(self, jwt: str) -> dict:
        auth = self.call("POST", "auth/kubernetes/login", {"role": VAULT_ROLE, "jwt": jwt}).get("auth") or {}
        require(bool(auth.get("client_token")), "the vault login returned no token")
        self.token = auth["client_token"]
        return auth

    def latest_public_key(self, key: str) -> bytes:
        data = self.call("GET", f"transit/keys/{key}").get("data") or {}
        keys = data.get("keys") or {}
        require(bool(keys), f"transit key {key} has no versions")
        return pem_der(keys[str(max(int(v) for v in keys))]["public_key"])

    def revoke_self(self) -> None:
        if self.token:
            try:
                self.call("POST", "auth/token/revoke-self", {})
            finally:
                self.token = ""


def ca_bundle(dest: Path, system: Path, extra: Path) -> Path:
    """The system CAs plus OpenBao's (the namespace's ailab CA), for the signing subprocess: Python's default context
    and cosign both read SSL_CERT_FILE, and the registry's certificate is a public one."""
    dest.write_bytes(system.read_bytes().rstrip(b"\n") + b"\n" + extra.read_bytes())
    return dest


def docker_config(dest: Path, password: str) -> Path:
    """A DOCKER_CONFIG for the release CI's registry user (workbricks-ci, C5), mode 0600, in the memory-backed work dir."""
    dest.mkdir(mode=0o700, exist_ok=True)
    auth = base64.b64encode(f"workbricks-ci:{password}".encode()).decode()
    path = dest / "config.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"auths": {REGISTRY: {"auth": auth}}}, f)
    return dest


def sign_plan(plan: dict, unsigned: list, vault: Vault, jwt: str, pinned: dict, publish_image: Path,
              env: dict, run=subprocess.run) -> list:
    """Log in, check the token and the vault's keys, and sign each (repo, digest, manifest) of `unsigned` with PIN's
    publish_image.py. The token is revoked whatever happens."""
    out = []
    try:
        auth = vault.login(jwt)
        require(int(auth.get("num_uses") or 0) >= uses_needed(len(unsigned)),
                f"the vault token allows {auth.get('num_uses')} uses; this run needs {uses_needed(len(unsigned))}")
        for key, der in pinned.items():
            require(vault.latest_public_key(key) == der, f"the vault's {key} is not the key admission pins")
        with tempfile.TemporaryDirectory(dir=env["HOME"]) as tmp:
            for repo, digest, manifest in unsigned:
                path = Path(tmp) / "manifest.json"
                path.write_bytes(manifest)
                reference = f"{repo}@{digest}"
                p = run([sys.executable, "-I", str(publish_image), "sign", reference, str(path), plan["commit"],
                         f"run={plan['run']}", "ref=refs/heads/main"],
                        env={**env, "VAULT_TOKEN": vault.token, "PUBLISH_TRANSIT_KEY": TRANSIT_KEY},
                        capture_output=True, timeout=300)
                sys.stderr.write(p.stderr.decode("utf-8", "replace"))
                require(p.returncode == 0 and p.stdout.decode().strip() == reference,
                        f"publish_image.py sign {reference} exited {p.returncode}")
                out.append(reference)
    finally:
        vault.revoke_self()
    return out


# ---- main -------------------------------------------------------------------------------------------------------------

def main() -> int:
    e = os.environ
    home = Path(e["HOME"])
    cosign = e.get("COSIGN", "/tools/cosign")
    keys_dir = Path(e.get("SIGNER_KEYS", "/signer/keys"))
    key_paths = [keys_dir / f for f in KEY_FILES.values()]
    pinned = {k: pem_der((keys_dir / f).read_text(encoding="utf-8")) for k, f in KEY_FILES.items()}
    report = {"signed": [], "refused": [], "skipped": []}
    try:
        forge = Forge(e["FORGE_URL"], Path(e["FORGE_TOKEN_FILE"]).read_text(encoding="utf-8").strip())
        branch = forge.api(f"/repos/{WORKBRICKS}/branches/main")
        check_protection(branch)
        head = (branch.get("commit") or {}).get("id") or ""
        require(SHA_RE.fullmatch(head) is not None, "main's head is not a 40-hex SHA")
        chain = first_parents(forge, head)
        for run, job in reversed(release_runs(forge)):   # oldest first, so a backlog drains in order
            try:
                plan = check_run(forge, run, job, chain, manifest_digest)
            except Refused as err:
                report["refused"].append({"run": run.get("id"), "why": str(err)})
                continue
            unsigned = [i for i in plan["images"] if not signed(cosign, f"{i[0]}@{i[1]}", plan["commit"], key_paths)]
            if not unsigned:
                report["skipped"].append(plan["run"])
                continue
            publish_image = fetch_pinned(forge, home / "workbricks")
            password = Path(e["REGISTRY_PASSWORD_FILE"]).read_text(encoding="utf-8").strip()
            env = {"PATH": f"{Path(cosign).parent}:/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home),
                   "VAULT_ADDR": e["VAULT_ADDR"], "VAULT_CACERT": e["VAULT_CACERT"],
                   "SSL_CERT_FILE": str(ca_bundle(home / "ca-bundle.pem", Path(e.get("SYSTEM_CA_FILE", SYSTEM_CA)),
                                                  Path(e["VAULT_CACERT"]))),
                   "DOCKER_CONFIG": str(docker_config(home / "docker", password)), "PYTHONDONTWRITEBYTECODE": "1"}
            jwt = Path(e["VAULT_JWT_FILE"]).read_text(encoding="utf-8").strip()
            vault = Vault(e["VAULT_ADDR"], e["VAULT_CACERT"])
            refs = sign_plan(plan, unsigned, vault, jwt, pinned, publish_image, env)
            report["signed"].append({"run": plan["run"], "commit": plan["commit"], "pr": plan["pr"],
                                     "mergedBy": plan["mergedBy"], "approvals": plan["approvals"], "images": refs})
            break   # one run per invocation: one token's use cap covers it
    except Refused as err:
        report["refused"].append({"run": None, "why": str(err)})
    print(json.dumps(report, sort_keys=True))
    return 1 if report["refused"] else 0


if __name__ == "__main__":
    sys.exit(main())
