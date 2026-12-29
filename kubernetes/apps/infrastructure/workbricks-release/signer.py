#!/usr/bin/env python3
"""The Workbricks image signer (ADR 0051): signs the cell's images for reviewed main merges only.

It runs as the Job of CronJob workbricks-image-signer (signer-cronjob.yaml), as ServiceAccount
workbricks-image-signer, and never builds or runs Workbricks code beyond the pinned signing command. Each run:

  1. reads the forge as the reader (C6), over TLS verified against the ailab CA only (FORGE_URL, FORGE_CACERT),
     refuses unless that credential can read cchifor/workbricks but neither push to it nor administer it, and refuses
     unless main's protection is no weaker than PROTECTION;
  2. lists the newest LOOKBACK push runs of Workbricks' release.yml on main whose job `build` succeeded, and takes
     their IMAGE/MANIFEST lines (exactly one pair per unit, in UNITS order). Every listing is read to its end (listing):
     a page shorter than asked for is not the end;
  3. skips a run whose every digest already carries a signature for that commit and an attestation of that run's
     build manifest, both verifying under a pinned key (keys/, the keys admission pins);
  4. checks the oldest unsigned run as Relay's plan does (docs/runbooks/relay-image-signing.md): its SHA is on main's
     first-parent chain; it is the merge of a PR whose head is its second parent, merged by a review bot or the owner,
     whose head both review bots approved, by account id; each manifest's build_revision is the SHA; the registry
     serves each digest at its unit's repository. A refused run is reported and the next one is checked;
  5. fetches publish_image.py and every module it loads at PIN's commit, refuses unless each file's sha256 is PIN's,
     and refuses unless the fetched publish_image.py loads (LAUNCH);
  6. logs in to OpenBao with the pod's projected token (role workbricks-c1-image-signer), refuses unless the token's
     use cap covers the run and the vault's public keys are the pinned ones, then runs
     `publish_image.py sign <repo>@<digest> <manifest file> <SHA> run=<id> ref=refs/heads/main` per unsigned unit;
  7. revokes its token, whatever happened.

At most one run is signed per invocation, so one token's use cap covers it (uses_needed), and a token that allows more
uses than one run of every unit needs is refused too (the role is wider than measured). A run whose checks fail, for
any reason, is reported and the next one is checked; after a signing attempt, or when the time budget runs short
(BUDGET_SECONDS), no further run is taken. The JSON report is always printed. Exit 0 when nothing needed signing or
the run was signed; 1 when a step failed or a run was refused that no newer run supersedes (the Job fails, so it is
seen). A refused run is superseded once a newer run is signed or found signed: it stays in the report, with
"supersededBy", but no longer fails the Job, so a run that is refused for good fails the Job only until the next
release is signed, not on every schedule while it stays among the LOOKBACK newest (failed).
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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WORKBRICKS = "cchifor/workbricks"
WORKFLOW_PATH = "release.yml@refs/heads/main"
BUILD_JOB = "build"
REGISTRY = "registry.chifor.me"
# The registry directory the units live in: publish_image.py's `sign` reads it as PUBLISH_REGISTRY (required since P1's
# review) and refuses a repository that is not directly under it.
PUBLISH_REGISTRY = f"{REGISTRY}/workbricks"
UNITS = ("sandbox", "sandbox-router")
REPOSITORIES = tuple(f"{PUBLISH_REGISTRY}/{unit}" for unit in UNITS)
# Review bots by ACCOUNT ID (a re-created account with the same name is not the reviewer), as Relay's signer.
BOTS = {47: "reviewer-claude", 48: "reviewer-codex"}
MERGERS = {**BOTS, 3: "chifor"}
# main's protection as read 2026-12-25 through GET /repos/cchifor/workbricks/branches/main (the reader cannot read
# the detailed branch_protections API, which needs repo admin). Weaker is refused; stronger passes.
PROTECTION = {"required_approvals": 2, "status_check_contexts": ("CI / verify (pull_request)",)}
LOOKBACK = 20          # release.yml push runs considered per invocation, newest first
FIRST_PARENT_HOPS = 100  # how far down main's first-parent chain a candidate may sit
COMMIT_PAGES = 30       # commits-listing pages read to walk that chain
# Items asked for per page of a forge listing. The forge serves at most its MAX_RESPONSE_ITEMS per page whatever the
# limit (50 on this forge, read 2026-12-25 through GET /settings/api), and fewer when that is set lower, so a page
# shorter than this is not a listing's end (listing).
PAGE_LIMIT = 50
JOB_PAGES = 5           # pages of a run's jobs read at most: a longer listing is refused, never read in part
REVIEW_PAGES = 10       # pages of a PR's reviews read at most: likewise
RUN_PAGES = 10          # pages of main's push runs read at most: the window LOOKBACK's runs are taken from
# Time (seconds). The Job's activeDeadlineSeconds (540, signer-cronjob.yaml) kills the pod without running any
# `finally`, so this script keeps its own budget well inside it: pod start-up, the revoke and the report fit in the
# rest. Every network call and subprocess gets min(its cap, what is left of the budget less REVOKE_RESERVE); a run is
# signed only when LOAD_TIMEOUT + SIGN_TIMEOUT per unit + REVOKE_RESERVE is left, otherwise nothing more is taken.
BUDGET_SECONDS = 420
HTTP_TIMEOUT = 20       # one forge, registry or vault request
VERIFY_TIMEOUT = 45     # one cosign verify or verify-attestation
LOAD_TIMEOUT = 30       # the pinned code's load check
SIGN_TIMEOUT = 120      # one unit's `publish_image.py sign` (cosign sign and attest through the vault, then verify)
REVOKE_TIMEOUT = 10
REVOKE_RESERVE = 30     # kept back for the revoke and the report
TRANSIT_KEY = "workbricks-c1-image"
KEY_FILES = {"workbricks-c1-image": "workbricks-c1-image.pub",
             "workbricks-c1-image-standby": "workbricks-c1-image-standby.pub"}
VAULT_ROLE = "workbricks-c1-image-signer"
# The vault requests one run makes, measured with cosign 3.1.3 and PIN's publish_image.py against OpenBao 2.6.6 (a
# token's num_uses read before and after each `sign`; scripts/tests/test-workbricks-signer-offline.sh does it on every
# run and fails when the count is not USES_PER_UNIT): 5 per unit (cosign sign: key read + sign; cosign attest: key
# read + sign; publish_image's verify: key read), plus this script's two key reads and its revoke-self. Two units: 13,
# the role's token_num_uses (security/openbao/workbricks-c1-provision-job.yaml). Re-measure when PIN moves.
USES_PER_UNIT = 5
USES_FIXED = 3
# The Workbricks code that signs: fetched at this commit and run only when each file's sha256 matches. A change is a
# reviewed ailab change (and a re-measure of USES_PER_UNIT). The commit is the merge of P1 (Workbricks #754, the
# publish_image.py build-push/sign split) on main's first-parent chain, 2026-12-26. No later main commit changes the
# file, up to #763 (211c9d51), which put release.yml's unsigned build on main: the build that release.yml runs and the
# `sign` pinned here are the same publish_image.py (`git log --first-parent origin/main -- scripts/publish_image.py`).
# The files are every module publish_image.py loads on the `sign` path at that commit (measured with `python3 -I -X
# importtime` and LAUNCH in the signer's image): the standard library alone. Review moved the vulnerability gate's
# import (guards/check_vulnerabilities.py and the four modules it loads) to where a Dockerfile is read, which `sign`
# never does, so `sign` loads publish_image.py alone. The load check (LAUNCH) refuses a tree that misses a module.
PIN = {
    "commit": "1a04de244ff8bc606a3b29d1420090188b7d5c59",
    "files": {
        "scripts/publish_image.py": "a3d25e2028aad077e47af85edd3837ef9f4e1c169d3e9f94137c44508aac0d05",
    },
}
# How the fetched publish_image.py runs: as `python3 <script>` would, with its own directory first on sys.path, but
# isolated (-I: no working directory on sys.path, no PYTHON* variables, no user site directory).
LAUNCH = ("import runpy, sys; sys.argv = sys.argv[1:]; sys.path.insert(0, sys.argv[0].rpartition('/')[0]); "
          "runpy.run_path(sys.argv[0], run_name='__main__')")
PREDICATE_TYPE = "urn:workbricks:build-manifest:v1"
# Registry manifest types asked for: an image manifest, or an index or list (a multi-arch or provenance build).
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
                  "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"
LEGACY_SIGNATURE_TYPE = "cosign container image signature"
# cosign never goes past the registry and the vault (signer-network-policy.yaml): every call is offline by its flags
# (verify: --key, --insecure-ignore-tlog; publish_image.py's sign and attest: --tlog-upload=false,
# --use-signing-config=false, --new-bundle-format=false), and its TUF_ROOT is this empty directory under HOME, so no
# cached root is read. cosign 3.1.3 has no --offline flag, and --insecure-ignore-sct concerns a certificate, which a
# key's signature lacks. Measured under an egress block, cosign then sends no DNS query and no packet past the registry
# and the vault; without --insecure-ignore-tlog its verify waits on the TUF repository until killed
# (scripts/tests/test-workbricks-signer-offline.sh, an unsuspend check).
TUF_DIR = "tuf-empty"

SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
MERGE_RE = re.compile(r"Merge pull request '.*' \(#(\d+)\) from (\S+) into main")
TIMESTAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT[0-9:.]+Z ")


class Refused(Exception):
    """A check failed: nothing is signed for that run."""


class OutOfTime(Refused):
    """The time budget is too short for the next step: nothing more is taken in this invocation."""


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise Refused(msg)


class Budget:
    """This invocation's time: BUDGET_SECONDS from its start (main resets it)."""

    def __init__(self, seconds: float, now=time.monotonic):
        self._now, self._end = now, now() + seconds

    def left(self) -> float:
        return self._end - self._now()

    def timeout(self, cap: float) -> float:
        """A step's timeout: its cap, or what is left less REVOKE_RESERVE; OutOfTime when nothing is left."""
        t = min(cap, self.left() - REVOKE_RESERVE)
        if t <= 0:
            raise OutOfTime(f"out of time: {max(0, int(self.left()))} s of the budget left, {REVOKE_RESERVE} s kept "
                            "for the revoke and the report")
        return t


BUDGET = Budget(BUDGET_SECONDS)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect would replay the token elsewhere: never follow one
        return None


# ---- forge -----------------------------------------------------------------------------------------------------------

class Forge:
    """Read-only Gitea access as the reader C6 (workbricks-release-reader, a token of scope read:repository only).
    The token never leaves this object."""

    def __init__(self, base: str, token: str, opener=None, cafile=None):
        self._api = base.rstrip("/") + "/api/v1"
        self._token = token
        # TLS verified against `cafile` (the ailab CA, which signed the forge's in-cluster listener), the system CAs
        # when None; an http base is for the tests' local servers only (main refuses one).
        self._ctx = ssl.create_default_context(cafile=cafile)
        self._open = (opener or urllib.request.build_opener(_NoRedirect,
                                                            urllib.request.HTTPSHandler(context=self._ctx))).open
        # The repository answer carries the caller's own permissions on it (read:repository suffices; GET /user would
        # need read:user). A site admin reads admin: true on every repository, a writer push: true; both are refused.
        repo = self.api(f"/repos/{WORKBRICKS}")
        perms = repo.get("permissions") if isinstance(repo, dict) else None
        require(isinstance(perms, dict) and perms.get("pull") is True and perms.get("push") is False
                and perms.get("admin") is False,
                f"the forge credential is not a read-only reader of {WORKBRICKS} (its permissions: {perms})")

    def fetch(self, path: str) -> tuple:
        """GET `path`: its body and its response headers."""
        req = urllib.request.Request(self._api + path, headers={"Authorization": "token " + self._token,
                                                                "User-Agent": "workbricks-image-signer/1.0"})
        try:
            with self._open(req, timeout=BUDGET.timeout(HTTP_TIMEOUT)) as r:
                require(r.status == 200, f"GET {path.split('?')[0]} answered {r.status}")
                return r.read(), r.headers
        except urllib.error.HTTPError as e:
            raise Refused(f"GET {path.split('?')[0]} answered {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise Refused(f"GET {path.split('?')[0]} failed: {getattr(e, 'reason', e)}") from None

    def get(self, path: str) -> bytes:
        return self.fetch(path)[0]

    def api(self, path: str):
        return _json(path, self.get(path))

    def page(self, path: str) -> tuple:
        """One page of a listing: its JSON and the X-Total-Count the forge sent with it (None when it sent none)."""
        body, headers = self.fetch(path)
        raw = headers.get("X-Total-Count")
        require(raw is None or re.fullmatch(r"[0-9]{1,9}", raw.strip()) is not None,
                f"GET {path.split('?')[0]} answered the X-Total-Count {raw!r}")
        return _json(path, body), (None if raw is None else int(raw))


def _json(path: str, body: bytes):
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:   # UnicodeDecodeError too
        raise Refused(f"GET {path.split('?')[0]} answered no JSON") from None


def listing(forge: Forge, path: str, owner: str, noun: str, max_pages: int, key: str = "", enough=None) -> list:
    """Every item of the forge's listing `path` (JSON objects with an integer id; under `key` when a page is an
    object), read PAGE_LIMIT at a time. A page shorter than that is not the end: the forge serves fewer per page when its
    MAX_RESPONSE_ITEMS is lower. The listing ends at an empty page, or once the items read reach its total: the
    X-Total-Count header (Gitea sends it with each listing read here), else the page's total_count. Refused when it runs
    past max_pages pages, repeats an id, ends short of its total, or its two totals disagree.
    With `enough`, the listing is a window (main's runs): it ends once enough(items) holds, or at max_pages with what was
    read, and a repeated id (a new run shifted the pages) is dropped; reading part of it leaves a run out, never in."""
    items, ids, total = [], set(), None
    for page in range(1, max_pages + 2):
        if page > max_pages:
            require(enough is not None, f"{owner} lists more than {max_pages} pages of {noun}")
            return items
        value, header = forge.page(f"{path}{'&' if '?' in path else '?'}limit={PAGE_LIMIT}&page={page}")
        batch = (value.get(key) if isinstance(value, dict) else None) if key else value
        batch = [] if batch is None else batch   # Gitea answers "jobs": null for none
        require(isinstance(batch, list) and all(isinstance(i, dict) and type(i.get("id")) is int for i in batch),
                f"{owner}'s {noun} listing is malformed")
        body = value.get("total_count") if key and isinstance(value, dict) else None
        body = body if type(body) is int else None
        require(header is None or body is None or header == body,
                f"{owner}'s {noun} listing gives two totals, {header} and {body}")
        total = header if header is not None else body if body is not None else total
        if not batch:
            break
        for item in batch:
            if item["id"] in ids:
                require(enough is not None, f"{owner}'s {noun} listing repeats id {item['id']}")
                continue
            ids.add(item["id"])
            items.append(item)
        if enough is not None and enough(items):
            return items
        if total is not None and len(items) >= total:
            break
    require(total is None or len(items) == total, f"{owner} listed {len(items)} of its {total} {noun}")
    return items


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
    """The newest LOOKBACK push runs of release.yml on main, newest first, from the newest RUN_PAGES pages of main's
    push runs (a window: an older run is no candidate)."""
    def ours(items: list) -> list:
        return [r for r in items if r.get("path") == WORKFLOW_PATH and r.get("event") == "push"]
    runs = listing(forge, f"/repos/{WORKBRICKS}/actions/runs?event=push&branch=main", "main", "runs", RUN_PAGES,
                   key="workflow_runs", enough=lambda items: len(ours(items)) >= LOOKBACK)
    return ours(runs)[:LOOKBACK]


def build_job(forge: Forge, run: dict):
    """The run's single job `build` once it succeeded; None while it has not (the run is left out, not refused).
    Every job of the run is read (listing, at most JOB_PAGES pages): Refused when two jobs are named `build`."""
    run_id = int(run["id"])
    jobs = listing(forge, f"/repos/{WORKBRICKS}/actions/runs/{run_id}/jobs", f"run {run_id}", "jobs", JOB_PAGES, key="jobs")
    builds = [j for j in jobs if j.get("name") == BUILD_JOB]
    require(len(builds) <= 1, f"run {run_id} has {len(builds)} jobs named {BUILD_JOB}")
    if builds and builds[0].get("status") == "completed" and builds[0].get("conclusion") == "success":
        return builds[0]
    return None


def first_parents(forge: Forge, head: str) -> dict:
    """{sha: commit} for main's first-parent chain from `head`, at most FIRST_PARENT_HOPS deep, from the commits
    listing at `head` (each entry carries its parents), read only as far as the walk needs: a short page is not the end
    (listing), an empty one is. A chain cut short, by an empty page or COMMIT_PAGES, refuses every run below the cut."""
    known, chain, page, sha = {}, {}, 1, head
    while sha and len(chain) < FIRST_PARENT_HOPS:
        while sha not in known:
            if page > COMMIT_PAGES:
                return chain
            batch = forge.api(f"/repos/{WORKBRICKS}/commits?sha={head}&limit={PAGE_LIMIT}&page={page}"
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
    reviews = listing(forge, f"/repos/{WORKBRICKS}/pulls/{number}/reviews", f"PR #{number}", "reviews", REVIEW_PAGES)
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
    req = urllib.request.Request(f"https://{host}/v2/{path}/manifests/{digest}", method="HEAD",
                                 headers={"Accept": ", ".join(MANIFEST_TYPES), "User-Agent": "workbricks-image-signer/1.0"})
    try:
        with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=BUDGET.timeout(HTTP_TIMEOUT)) as r:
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


def attested(stdout: bytes, digest: str, manifest: bytes) -> bool:
    """Whether one of the verified DSSE envelopes cosign verify-attestation printed (one per line) is an in-toto
    statement of PREDICATE_TYPE about `digest` alone whose predicate is `manifest` (so names its build_revision). An
    attestation of another build of the same digest, e.g. one left from another commit, does not count."""
    want = json.loads(manifest)
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            statement = json.loads(base64.b64decode(json.loads(line)["payload"]))
            subjects = {"sha256:" + s["digest"]["sha256"] for s in statement["subject"]}
            kind, predicate = statement["predicateType"], statement["predicate"]
        except (ValueError, KeyError, TypeError):   # binascii.Error is a ValueError
            continue
        if (kind == PREDICATE_TYPE and subjects == {digest} and isinstance(predicate, dict)
                and predicate.get("build_revision") == want.get("build_revision") and predicate == want):
            return True
    return False


def cosign_env() -> dict:
    """A verify's whole environment: PATH, HOME and the empty TUF_ROOT (TUF_DIR). Nothing is inherited, so no
    SIGSTORE_* or TUF_* override reaches cosign."""
    home = os.environ.get("HOME", "/work")
    return {"PATH": "/usr/bin:/bin", "HOME": home, "TUF_ROOT": f"{home}/{TUF_DIR}"}


def signed(cosign, reference: str, sha: str, manifest: bytes, key_paths: list, run=subprocess.run) -> bool:
    """Whether `reference` carries a legacy signature for commit `sha` and an attestation of `manifest` (the build
    manifest of `sha`, checked by check_run) that verify under one of the pinned keys (anonymous reads; no vault). A
    `.sig` that does not verify is not a signature: the release CI's registry user can push one (ADR 0051, R6). When
    signing was cut off after the signature, the digest has no matching attestation and is signed and attested again."""
    digest = reference.partition("@")[2]
    for key in key_paths:
        common = ["--key", str(key), "--insecure-ignore-tlog"]
        p = run([cosign, "verify", *common, "--output", "json", reference], env=cosign_env(), capture_output=True,
                timeout=BUDGET.timeout(VERIFY_TIMEOUT))
        try:
            entries = json.loads(p.stdout.decode("utf-8") or "[]") if p.returncode == 0 else []
        except ValueError:
            entries = []
        ok = any(isinstance(e, dict) and (e.get("critical") or {}).get("type") == LEGACY_SIGNATURE_TYPE
                 and ((e.get("critical") or {}).get("image") or {}).get("docker-manifest-digest") == digest
                 and (e.get("optional") or {}).get("commit") == sha for e in entries)
        if not ok:
            continue
        a = run([cosign, "verify-attestation", *common, "--type", PREDICATE_TYPE, reference], env=cosign_env(),
                capture_output=True, timeout=BUDGET.timeout(VERIFY_TIMEOUT))
        if a.returncode == 0 and attested(a.stdout, digest, manifest):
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


def pinned_argv(publish_image: Path, *args: str) -> list:
    """The command line that runs the fetched publish_image.py with `args` (LAUNCH)."""
    return [sys.executable, "-I", "-c", LAUNCH, str(publish_image), *args]


def check_loads(publish_image: Path, env: dict, run=subprocess.run) -> None:
    """Refused unless the fetched publish_image.py loads: run without arguments, it imports every module it needs and
    prints its usage (exit 2). Checked before the vault login, so a tree that misses a module costs no token use."""
    p = run(pinned_argv(publish_image), env=env, capture_output=True, timeout=BUDGET.timeout(LOAD_TIMEOUT))
    err = p.stderr.decode("utf-8", "replace")
    require(p.returncode == 2 and err.startswith("usage: "),
            f"the pinned publish_image.py does not load (exit {p.returncode}): {(err.strip().splitlines() or [''])[-1]}")


class Vault:
    """OpenBao over TLS with the namespace's CA. The token never leaves this object and the signing subprocess."""

    def __init__(self, addr: str, cafile: str):
        self.addr, self.token = addr.rstrip("/"), ""
        self._ctx = ssl.create_default_context(cafile=cafile)
        # As the forge's and the registry's: a redirect (a standby's 307) would replay X-Vault-Token elsewhere.
        self._open = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=self._ctx)).open

    def call(self, method: str, path: str, body=None, timeout=None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", **({"X-Vault-Token": self.token} if self.token else {})}
        req = urllib.request.Request(f"{self.addr}/v1/{path}", data=data, method=method, headers=headers)
        try:
            with self._open(req, timeout=timeout or BUDGET.timeout(HTTP_TIMEOUT)) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            e.close()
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
        """Revoke the token (out of the budget's reserve, REVOKE_RESERVE). A failure is logged and never replaces the
        run's outcome: the token's TTL (600 s) and use cap still bound it."""
        if self.token:
            try:
                self.call("POST", "auth/token/revoke-self", {}, timeout=REVOKE_TIMEOUT)
            except Exception as err:   # noqa: BLE001: whatever it is, the run's own result stands
                sys.stderr.write(f"workbricks-image-signer: revoking the vault token failed: {type(err).__name__}: {err}\n")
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
        uses = int(auth.get("num_uses") or 0)   # 0 is no cap at all: refused as short
        require(uses >= uses_needed(len(unsigned)),
                f"the vault token allows {auth.get('num_uses')} uses; this run needs {uses_needed(len(unsigned))}")
        require(uses <= uses_needed(len(UNITS)),
                f"the vault token allows {uses} uses, more than one run of every unit needs "
                f"({uses_needed(len(UNITS))}): the role is wider than measured")
        for key, der in pinned.items():
            require(vault.latest_public_key(key) == der, f"the vault's {key} is not the key admission pins")
        with tempfile.TemporaryDirectory(dir=env["HOME"]) as tmp:
            for repo, digest, manifest in unsigned:
                path = Path(tmp) / "manifest.json"
                path.write_bytes(manifest)
                reference = f"{repo}@{digest}"
                p = run(pinned_argv(publish_image, "sign", reference, str(path), plan["commit"], f"run={plan['run']}",
                                    "ref=refs/heads/main"),
                        env={**env, "VAULT_TOKEN": vault.token, "PUBLISH_TRANSIT_KEY": TRANSIT_KEY,
                             "PUBLISH_REGISTRY": PUBLISH_REGISTRY},
                        capture_output=True, timeout=BUDGET.timeout(SIGN_TIMEOUT))
                sys.stderr.write(p.stderr.decode("utf-8", "replace"))
                require(p.returncode == 0 and p.stdout.decode("utf-8", "replace").strip() == reference,
                        f"publish_image.py sign {reference} exited {p.returncode}")
                out.append(reference)
    finally:
        vault.revoke_self()
    return out


# ---- main -------------------------------------------------------------------------------------------------------------

def why(err: BaseException) -> str:
    return str(err) if isinstance(err, Refused) else f"{type(err).__name__}: {err}"


def failed(report: dict) -> bool:
    """Whether the Job fails: a refusal that no newer signed run supersedes (sign_backlog marks the superseded ones)."""
    return any("supersededBy" not in r for r in report["refused"])


def sign_backlog(forge: Forge, report: dict, cosign: str, key_paths: list, sign_run, registry_check=manifest_digest,
                 is_signed=signed) -> None:
    """Steps 1 to 4 and the choice of the run to sign, into `report`; `sign_run(plan, unsigned)` (steps 5 to 7)
    signs the chosen run and returns its references. A run whose checks fail, with any error, is reported and the next
    one is checked; after a signing attempt, or OutOfTime, nothing more is taken. Once a run is signed, or found signed,
    the refusals of the older runs before it get "supersededBy": that run (failed)."""
    branch = forge.api(f"/repos/{WORKBRICKS}/branches/main")
    check_protection(branch)
    head = (branch.get("commit") or {}).get("id") or ""
    require(SHA_RE.fullmatch(head) is not None, "main's head is not a 40-hex SHA")
    chain = first_parents(forge, head)
    older = []   # this invocation's refusals of runs older than the one at hand

    def supersede(newer: int) -> None:
        for refusal in older:
            refusal["supersededBy"] = newer
        older.clear()
    for run in reversed(release_runs(forge)):   # oldest first, so a backlog drains in order
        attempted = False
        try:
            job = build_job(forge, run)
            if job is None:
                continue
            plan = check_run(forge, run, job, chain, registry_check)
            unsigned = [i for i in plan["images"] if not is_signed(cosign, f"{i[0]}@{i[1]}", plan["commit"], i[2], key_paths)]
            if not unsigned:
                report["skipped"].append(plan["run"])
                supersede(plan["run"])
                continue
            need = LOAD_TIMEOUT + SIGN_TIMEOUT * len(unsigned) + REVOKE_RESERVE
            if BUDGET.left() < need:
                raise OutOfTime(f"{int(BUDGET.left())} s of the budget left, signing needs {need} s: the next "
                                "scheduled run signs it")
            attempted = True
            refs = sign_run(plan, unsigned)
            report["signed"].append({"run": plan["run"], "commit": plan["commit"], "pr": plan["pr"],
                                     "mergedBy": plan["mergedBy"], "approvals": plan["approvals"], "images": refs})
            supersede(plan["run"])
            return   # one run per invocation: one token's use cap covers it
        except Exception as err:   # noqa: BLE001: one bad candidate is reported, not a traceback that hides the rest
            refusal = {"run": run.get("id") if isinstance(run, dict) else None, "why": why(err)}
            report["refused"].append(refusal)
            if attempted or isinstance(err, OutOfTime):
                return
            older.append(refusal)


def main() -> int:
    global BUDGET
    BUDGET = Budget(BUDGET_SECONDS)
    report = {"signed": [], "refused": [], "skipped": []}
    try:
        e = os.environ
        home = Path(e["HOME"])
        cosign = e.get("COSIGN", "/tools/cosign")
        keys_dir = Path(e.get("SIGNER_KEYS", "/signer/keys"))
        key_paths = [keys_dir / f for f in KEY_FILES.values()]
        pinned = {k: pem_der((keys_dir / f).read_text(encoding="utf-8")) for k, f in KEY_FILES.items()}
        # The reader's token travels in every request, and what the forge answers decides what is signed: never over a
        # channel the LAN could read or rewrite (ADR 0051, R7; docs/runbooks/workbricks-cell.md, condition 8).
        require(e["FORGE_URL"].startswith("https://"), f"FORGE_URL {e['FORGE_URL']!r} is not https: the forge is read "
                "over TLS only")
        forge = Forge(e["FORGE_URL"], Path(e["FORGE_TOKEN_FILE"]).read_text(encoding="utf-8").strip(),
                      cafile=e["FORGE_CACERT"])

        def sign_run(plan: dict, unsigned: list) -> list:
            publish_image = fetch_pinned(forge, home / "workbricks")
            password = Path(e["REGISTRY_PASSWORD_FILE"]).read_text(encoding="utf-8").strip()
            env = {"PATH": f"{Path(cosign).parent}:/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home),
                   "TUF_ROOT": str(home / TUF_DIR),
                   "VAULT_ADDR": e["VAULT_ADDR"], "VAULT_CACERT": e["VAULT_CACERT"],
                   "SSL_CERT_FILE": str(ca_bundle(home / "ca-bundle.pem", Path(e.get("SYSTEM_CA_FILE", SYSTEM_CA)),
                                                  Path(e["VAULT_CACERT"]))),
                   "DOCKER_CONFIG": str(docker_config(home / "docker", password)), "PYTHONDONTWRITEBYTECODE": "1"}
            check_loads(publish_image, env)
            jwt = Path(e["VAULT_JWT_FILE"]).read_text(encoding="utf-8").strip()
            return sign_plan(plan, unsigned, Vault(e["VAULT_ADDR"], e["VAULT_CACERT"]), jwt, pinned, publish_image, env)

        sign_backlog(forge, report, cosign, key_paths, sign_run)
    except Exception as err:   # noqa: BLE001: the report is printed whatever happened
        report["refused"].append({"run": None, "why": why(err)})
    print(json.dumps(report, sort_keys=True))
    return 1 if failed(report) else 0


if __name__ == "__main__":
    sys.exit(main())
