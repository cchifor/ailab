#!/usr/bin/env python3
"""relay-image-sign.py: sign one Relay release's images. docs/runbooks/relay-image-signing.md.

  python scripts/relay-image-sign.py plan v0.18.0               every check; prints the frozen plan; no secret touched
  python scripts/relay-image-sign.py sign v0.18.0               the same, then says what --execute would do
  python scripts/relay-image-sign.py sign v0.18.0 --execute     mint a token, sign, verify, print the receipt

Which images a release signs is decided per release LINE (v<major>.<minor>), in SIGNED_REPOS_BY_LINE: v0.17 signs three,
v0.18 adds relay/worker-runtime-pi as the fourth and last, v0.19 through v0.29 sign the same four, v0.30 adds
relay/vm-guest as the fifth and last, and v0.31 signs seven: the four, then relay/vm-agent, relay/vm-agent-install and
relay/vm-guest. A line that is not listed is refused before any network call.

Design v2 (owner-approved 2026-12-01; cross-reviewed by codex and Fable). A signature means: the reviewed release's
tag-push CI run produced this digest. So the plan FREEZES each input exactly once, and signing uses only the frozen
values:
  1. the tag: annotated; resolved once to its tag object and commit SHA;
  2. the release PR: that commit is the merge of a PR into release/v<major>.<minor>, a PROTECTED branch, merged by a
     review bot or the owner (a key-list change can only be owner-merged), whose head (the commit's second parent)
     both bots approved, by account id, at that exact head;
  3. the asset: exactly one deployment-images-<run>.json on the release, downloaded once by its attachment uuid and
     hashed; version == tag, sourceCommit == SHA, runId == <run>; its `signedImages` lists exactly the release line's
     repositories in order, each {repo, digest sha256:<64>, image == registry.chifor.me/<repo>@<digest>} (from v0.17.0;
     earlier releases have no signedImages and no line entry, and are refused);
  4. provenance: run <run> is a successful tag-PUSH run of release.yaml at that SHA, and its job logs carry exactly one
     `IMAGE <repo> <digest>` line per signed image and no other IMAGE line;
  5. the key list: connector/src/cluster/keys.rs at the SHA has a PRODUCTION_KEYS array of exactly the two Transit keys
     (active, then standby) whose SPKI DER equals the two public keys ailab pins in docs/keys/;
  6. the registry: each repo@digest exists (anonymous manifest read).
With --execute: a sign-only OpenBao token (token role relay-image-signer, 15 min) is minted with the breakglass token
and checked; the vault's two public keys must equal ailab's pins; the relay-signer registry password is read from
SOPS; both go to the signer container on STDIN (never argv, environment or disk; core dumps off). The container
(cosign pinned by digest) verifies first, signs what is not yet signed, and verifies anonymously. The token is
revoked when the run ends, whatever happened.

Forge reads use the workstation's non-admin identity (workstation-bot), as scripts/gitea-api.sh does: the token comes
from `git credential fill` and stays in this process.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RELAY = "cchifor/relay"
FORGE = "https://git.chifor.me"
API = FORGE + "/api/v1"
EXPECTED_FORGE_USER = "workstation-bot"
REGISTRY = "registry.chifor.me"
# The images each release LINE signs, in the order of the release asset's `signedImages` (bus 2614/2619/2629). v0.18.0
# adds the Pi worker runtime, LAST. A line with no entry is REFUSED, never inherited: each new minor line is a reviewed
# change here AND in the driver's copy (REPOS_BY_LINE; test_driver_and_signer_agree_on_the_repositories), and in the
# relay-signer registry scope (ansible/roles/registry_zot/defaults/main.yml) when it adds a repository.
_LINE_V017 = ("relay/worker-runtime", "relay/infrastructure-agent", "relay/egress-proxy")
SIGNED_REPOS_BY_LINE = {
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
    # The VM-per-agent provider (relay#1051): v0.18's four, then the guest artifact an agent VM image is built from (no
    # image, but one OCI manifest like the others). The release's own fixed list must hold the same five in this order
    # (relay deploy/ci/publish-relay.py, SIGNED_REPOS), because `plan` refuses another set.
    (0, 30): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-guest"),
    # v0.31 (relay#1051): the agent of a VM site and its installer come BEFORE the guest artifact, which stays last. The
    # release's own fixed list for this line must hold the same seven in this order.
    (0, 31): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-agent", "relay/vm-agent-install", "relay/vm-guest"),
    # v0.31's seven, same order (operator, owner's delegation, 2027-01-02).
    (0, 32): _LINE_V017 + ("relay/worker-runtime-pi", "relay/vm-agent", "relay/vm-agent-install", "relay/vm-guest"),
}
# Review bots by ACCOUNT ID (a re-created account with the same name is not the reviewer): GET /users/<login>.
BOTS = {47: "reviewer-claude", 48: "reviewer-codex"}
# Who may MERGE the release PR: a review bot, or the owner (chifor, id 3). The `release/*` rule makes keys.rs and
# cosign.rs protected files, so a release PR that changes the key list can only be merged by the owner; both bots
# must still approve its final head either way (bot_approved_head). The plan records who merged.
MERGERS = {**BOTS, 3: "chifor"}
WORKFLOW = "release.yaml"
KEYS_PATH = "connector/src/cluster/keys.rs"
PINNED_KEYS = {
    "active": REPO_ROOT / "docs" / "keys" / "relay-image-signing.pub",
    "standby": REPO_ROOT / "docs" / "keys" / "relay-image-signing-standby.pub",
}
TRANSIT_KEYS = {"active": "relay-image-signing", "standby": "relay-image-signing-standby"}
# The LAN NodePort (openbao-lan.yaml). Its name is NOT in the LAN DNS: dev-workers pin it in /etc/hosts to the
# control-plane IPs (ansible/roles/dev_worker/defaults/main.yml), and this script does the same in-process: it connects
# to a pinned IP and verifies TLS for the name (the SAN on openbao-tls). The container gets --add-host.
OPENBAO_NAME = "openbao.lan.chifor.me"
OPENBAO_PORT = 30820
# One address per control plane, in the order every copy holds (scripts/tests/test_openbao_rows_agree.py).
OPENBAO_IPS = ("192.168.2.42", "192.168.2.43", "192.168.2.41")
OPENBAO = f"https://{OPENBAO_NAME}:{OPENBAO_PORT}"
OPENBAO_CA = REPO_ROOT / "ansible" / "roles" / "openbao_agent" / "files" / "ailab-root-ca.crt"
TOKEN_ROLE = "relay-image-signer"
TOKEN_TTL = "15m"
KUBE_CONTEXT = "admin@ai"
SOPS_FILE = "ansible/secrets/registry.sops.yaml"
SOPS_PATH = '["registry_scoped_push_passwords"]["relay-signer"]'
# Pinned to the version Relay's verifier was tested against (bus 2619): cosign v2.6.5, built 2026-08-05.
COSIGN_IMAGE = "ghcr.io/sigstore/cosign/cosign:v2.6.5@sha256:ad281047f85c5e1fc6ffbc30c2b55be3b07b4032bef715a12122ce5829619aca"
BASE_IMAGE = "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
SIGNER_IMAGE = "relay-image-signer:cosign-v2.6.5"
DRIVER = REPO_ROOT / "scripts" / "relay-image-sign-driver.py"

# No leading zeros: v0.017.0 is not a v0.17 tag (the driver's TAG_RE is the same).
TAG_RE = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
ASSET_RE = re.compile(r"deployment-images-(\d+)\.json")
MERGE_RE = re.compile(r"Merge pull request '.*' \(#(\d+)\) from (\S+) into (release/v\d+\.\d+)")
# A job-log line: Gitea prefixes each line with an RFC 3339 timestamp and a space.
IMAGE_LINE_RE = re.compile(r"^(?:\S+Z )?IMAGE (\S+) (sha256:[0-9a-f]{64})\s*$")


class Refused(Exception):
    """A check failed: nothing is signed."""


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise Refused(msg)


# ---- forge -----------------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect would replay the token elsewhere: never follow one
        return None


class Forge:
    """Read-only Gitea access as workstation-bot. The token never leaves this object."""

    def __init__(self, token: str, opener=None):
        self._token = token
        self._open = (opener or urllib.request.build_opener(_NoRedirect)).open
        me = self.api("/user")
        require(me.get("login") == EXPECTED_FORGE_USER and me.get("is_admin") is False,
                f"the forge credential is not the non-admin {EXPECTED_FORGE_USER}")

    @classmethod
    def from_git_credentials(cls) -> "Forge":
        p = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=git.chifor.me\n\n",
                           capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                                                                 "GCM_INTERACTIVE": "never"}, timeout=60)
        token = next((l[len("password="):] for l in p.stdout.splitlines() if l.startswith("password=")), "")
        require(p.returncode == 0 and bool(token), "no credential for git.chifor.me in the git credential helper")
        return cls(token)

    def get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"Authorization": "token " + self._token,
                                                   "User-Agent": "git/2.45 relay-image-sign"})
        try:
            with self._open(req, timeout=120) as r:
                require(r.status == 200, f"GET {url.split('?')[0]} answered {r.status}")
                return r.read()
        except urllib.error.HTTPError as e:
            raise Refused(f"GET {url.split('?')[0]} answered {e.code}") from None

    def api(self, path: str):
        return json.loads(self.get(API + path).decode("utf-8"))

    def attachment(self, uuid: str) -> bytes:
        require(re.fullmatch(r"[0-9a-f-]{36}", uuid or "") is not None, "malformed attachment uuid")
        return self.get(f"{FORGE}/attachments/{uuid}")


def q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


# ---- formats agreed with the console owner (bus 2614, 2619, 2629) -----------------------------------------------------

def signed_repos(tag: str) -> tuple:
    """The repositories `tag`'s release line signs, in order (SIGNED_REPOS_BY_LINE). Refuses a malformed tag and a line
    with no entry. Pure: no network, so main() calls it before any credential is fetched."""
    m = TAG_RE.fullmatch(tag)
    require(m is not None, f"{tag!r} is not a release tag vMAJOR.MINOR.PATCH")
    line = (int(m.group(1)), int(m.group(2)))
    known = ", ".join(f"v{a}.{b}" for a, b in sorted(SIGNED_REPOS_BY_LINE))
    require(line in SIGNED_REPOS_BY_LINE,
            f"release line v{line[0]}.{line[1]} has no signed image set (known: {known}); a new line needs an entry in "
            "SIGNED_REPOS_BY_LINE and in the driver's REPOS_BY_LINE")
    return SIGNED_REPOS_BY_LINE[line]


def extract_images(doc: dict, repos: tuple) -> dict:
    """{repo: digest} from the asset's `signedImages`: exactly `repos` (the release line's set), in that order, each
    {repo, digest, image} with image == "registry.chifor.me/" + repo + "@" + digest. The top-level image/tag belong to
    the control-plane image, which is not signed. Releases before v0.17.0 have no signedImages and are refused."""
    entries = doc.get("signedImages")
    require(isinstance(entries, list), "the asset has no signedImages list (a release before v0.17.0?)")
    require([e.get("repo") if isinstance(e, dict) else None for e in entries] == list(repos),
            f"signedImages does not list exactly {list(repos)} in that order")
    out = {}
    for e in entries:
        require(set(e) == {"repo", "digest", "image"}, f"signedImages entry {e.get('repo')} is not {{repo, digest, image}}")
        require(isinstance(e["digest"], str) and DIGEST_RE.fullmatch(e["digest"]) is not None,
                f"{e['repo']}'s digest is not sha256:<64 hex>")
        require(e["image"] == f"{REGISTRY}/{e['repo']}@{e['digest']}", f"{e['repo']}'s image is not {REGISTRY}/<repo>@<digest>")
        out[e["repo"]] = e["digest"]
    return out


PINNED_KEY_RE = re.compile(
    r'PinnedKey\s*\{\s*name:\s*"([^"]+)"\s*,\s*role:\s*KeyRole::(\w+)\s*,\s*spki:\s*"([A-Za-z0-9+/=]+)"\s*,?\s*\}')
KEY_SLOTS = {("relay-image-signing", "Active"): "active", ("relay-image-signing-standby", "Standby"): "standby"}


def parse_keys(text: str) -> dict:
    """{slot: SPKI DER} from keys.rs: the PRODUCTION_KEYS array only (TEST_KEY is compiled for tests and is ignored),
    which must hold exactly two PinnedKey entries, the active then the standby Transit key, each `spki` one base64 line."""
    m = re.search(r"pub const PRODUCTION_KEYS\s*:\s*&\[PinnedKey\]\s*=\s*&\[(.*?)\n\];", text, re.S)
    require(m is not None, "keys.rs has no PRODUCTION_KEYS array")
    body = m.group(1)
    entries = PINNED_KEY_RE.findall(body)
    require(len(entries) == 2 and body.count("PinnedKey") == 2, "PRODUCTION_KEYS does not hold exactly two PinnedKey entries")
    require([(n, r) for n, r, _ in entries] == list(KEY_SLOTS),
            "PRODUCTION_KEYS is not [relay-image-signing Active, relay-image-signing-standby Standby]")
    try:
        return {KEY_SLOTS[(n, r)]: base64.b64decode(spki, validate=True) for n, r, spki in entries}
    except ValueError:
        raise Refused("a PRODUCTION_KEYS spki is not base64") from None


def pem_der(pem: str) -> bytes:
    return base64.b64decode("".join(normalise_pem(pem).splitlines()[1:-1]), validate=True)


def normalise_pem(pem: str) -> str:
    lines = [l.strip() for l in pem.strip().splitlines() if l.strip()]
    require(lines[:1] == ["-----BEGIN PUBLIC KEY-----"] and lines[-1:] == ["-----END PUBLIC KEY-----"], "not a PEM public key")
    return "\n".join(lines) + "\n"


def pem_fingerprint(pem: str) -> str:
    body = "".join(normalise_pem(pem).splitlines()[1:-1])
    return "sha256:" + hashlib.sha256(base64.b64decode(body)).hexdigest()


def load_pinned_keys() -> dict:
    out = {}
    for slot, path in PINNED_KEYS.items():
        require(path.is_file(), f"ailab pins no {slot} key ({path.relative_to(REPO_ROOT)})")
        out[slot] = normalise_pem(path.read_text(encoding="utf-8"))
    return out


# ---- the plan --------------------------------------------------------------------------------------------------------

def bot_approved_head(reviews: list, head: str) -> dict:
    """For each bot: its LAST verdict (APPROVED or REQUEST_CHANGES), not dismissed and not stale, must approve head."""
    out = {}
    for bot_id, login in BOTS.items():
        verdicts = [r for r in reviews
                    if (r.get("user") or {}).get("id") == bot_id and r.get("state") in ("APPROVED", "REQUEST_CHANGES")]
        require(bool(verdicts), f"{login} (id {bot_id}) never gave a verdict on the release PR")
        last = max(verdicts, key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0))
        require(last.get("state") == "APPROVED", f"{login}'s last verdict is {last.get('state')}")
        require(last.get("commit_id") == head, f"{login} approved {str(last.get('commit_id'))[:12]}, not the head {head[:12]}")
        require(not last.get("dismissed") and not last.get("stale"), f"{login}'s approval is dismissed or stale")
        out[login] = last.get("id")
    return out


def image_lines(log_text: str) -> list:
    """Every `(repo, digest)` from an `IMAGE <repo> <digest>` line of a job log, in order, repeats kept."""
    out = []
    for line in log_text.splitlines():
        m = IMAGE_LINE_RE.match(line.strip())
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def manifest_digest(repo: str, digest: str, opener=None) -> str:
    """Anonymous manifest read; returns the registry's Docker-Content-Digest."""
    accept = ", ".join([
        "application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json"])
    req = urllib.request.Request(f"https://{REGISTRY}/v2/{repo}/manifests/{digest}", method="HEAD",
                                 headers={"Accept": accept, "User-Agent": "relay-image-sign"})
    try:
        with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=60) as r:
            require(r.status == 200, f"{repo}@{digest} answered {r.status}")
            return r.headers.get("Docker-Content-Digest", "")
    except urllib.error.HTTPError as e:
        raise Refused(f"{repo}@{digest} is not in the registry ({e.code})") from None


def build_plan(forge: Forge, tag: str, pinned: dict, registry_check=manifest_digest) -> dict:
    repos = signed_repos(tag)   # refuses a malformed tag or an unlisted line before any forge call
    m = TAG_RE.fullmatch(tag)
    branch = f"release/v{m.group(1)}.{m.group(2)}"

    # 1. the tag, frozen to its tag object and commit
    refs = forge.api(f"/repos/{RELAY}/git/refs/tags/{q(tag)}")
    refs = refs if isinstance(refs, list) else [refs]
    ref = [r for r in refs if r.get("ref") == f"refs/tags/{tag}"]
    require(len(ref) == 1, f"no single ref refs/tags/{tag}")
    obj = ref[0]["object"]
    require(obj.get("type") == "tag", f"{tag} is a lightweight tag; a release tag must be annotated")
    tag_object = obj["sha"]
    t = forge.api(f"/repos/{RELAY}/git/tags/{tag_object}")
    require(t.get("tag") == tag and (t.get("object") or {}).get("type") == "commit", f"{tag}'s tag object does not name a commit")
    sha = t["object"]["sha"]
    require(SHA_RE.fullmatch(sha or "") is not None, "the tagged commit is not a 40-hex SHA")

    # 2. the release PR, merged into a protected release branch, both bots on its final head
    c = forge.api(f"/repos/{RELAY}/git/commits/{sha}?stat=false&verification=false&files=false")
    parents = [p["sha"] for p in c.get("parents", [])]
    require(len(parents) == 2, f"{sha[:12]} is not a merge commit")
    mm = MERGE_RE.fullmatch(c["commit"]["message"].splitlines()[0].strip())
    require(mm is not None and mm.group(3) == branch, f"{sha[:12]} is not a PR merge into {branch}")
    pr_number = int(mm.group(1))
    pr = forge.api(f"/repos/{RELAY}/pulls/{pr_number}")
    require(pr.get("merged") is True and pr.get("merge_commit_sha") == sha, f"PR #{pr_number} did not merge as {sha[:12]}")
    require((pr.get("base") or {}).get("ref") == branch, f"PR #{pr_number} does not target {branch}")
    head = (pr.get("head") or {}).get("sha")
    require(head == parents[1], f"PR #{pr_number}'s head is not the merge commit's second parent")
    merged_by = (pr.get("merged_by") or {}).get("id")
    require(merged_by in MERGERS, f"PR #{pr_number} was not merged by a review bot or the owner")
    b = forge.api(f"/repos/{RELAY}/branches/{q(branch)}")
    require(b.get("protected") is True, f"{branch} is not a protected branch")
    reviews = []
    page = 1
    while True:
        batch = forge.api(f"/repos/{RELAY}/pulls/{pr_number}/reviews?limit=50&page={page}")
        reviews += batch
        if len(batch) < 50:
            break
        page += 1
    approvals = bot_approved_head(reviews, head)

    # 3. the asset, downloaded once and hashed
    rel = forge.api(f"/repos/{RELAY}/releases/tags/{q(tag)}")
    require(rel.get("tag_name") == tag and rel.get("draft") is False, f"{tag} has no published release")
    assets = [a for a in rel.get("assets", []) if ASSET_RE.fullmatch(a.get("name", ""))]
    require(len(assets) == 1, f"{tag}'s release carries {len(assets)} deployment-images assets, not exactly one")
    asset = assets[0]
    run_id = ASSET_RE.fullmatch(asset["name"]).group(1)
    data = forge.attachment(asset.get("uuid", ""))
    require(len(data) == asset.get("size"), "the downloaded asset's size differs from the release's record")
    asset_sha256 = hashlib.sha256(data).hexdigest()
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("the asset is not a UTF-8 JSON document") from None
    require(isinstance(doc, dict), "the asset is not a JSON object")
    require(doc.get("version") == tag, "the asset's version is not the tag")
    require(doc.get("sourceCommit") == sha, "the asset's sourceCommit is not the tagged commit")
    require(str(doc.get("runId")) == run_id, "the asset's runId is not its file name's")
    images = extract_images(doc, repos)

    # 4. provenance: the reviewed workflow's tag-push run at that commit logged each digest
    run = forge.api(f"/repos/{RELAY}/actions/runs/{run_id}")
    require(run.get("event") == "push", f"run {run_id} was not triggered by a push")
    require(run.get("status") == "completed" and run.get("conclusion") == "success", f"run {run_id} did not succeed")
    require(run.get("head_sha") == sha, f"run {run_id} did not run at {sha[:12]}")
    require(run.get("path") == f"{WORKFLOW}@refs/tags/{tag}", f"run {run_id} is not {WORKFLOW} on the tag push")
    jobs = forge.api(f"/repos/{RELAY}/actions/runs/{run_id}/jobs").get("jobs", [])
    require(bool(jobs), f"run {run_id} has no jobs")
    # From v0.17.0 the run prints exactly one IMAGE line per signed image and none for anything else (bus 2629).
    logged = []
    for job in jobs:
        require(job.get("conclusion") == "success", f"job {job.get('name')} of run {run_id} did not succeed")
        text = forge.get(f"{API}/repos/{RELAY}/actions/jobs/{int(job['id'])}/logs").decode("utf-8", "replace")
        logged += image_lines(text)
    require(sorted(logged) == sorted(images.items()),
            f"run {run_id}'s IMAGE lines {sorted(logged)} are not exactly one per signed image: {sorted(images.items())}")

    # 5. the key list at the tagged commit
    keys_rs = forge.get(f"{API}/repos/{RELAY}/raw/{KEYS_PATH}?ref={sha}").decode("utf-8")
    at_tag = parse_keys(keys_rs)
    require(at_tag == {slot: pem_der(pem) for slot, pem in pinned.items()},
            f"{KEYS_PATH} at {sha[:12]} does not pin exactly ailab's two keys (compared as DER)")

    # 6. the registry holds each digest
    for repo, digest in images.items():
        got = registry_check(repo, digest)
        require(got == digest, f"{repo}@{digest}: the registry answered digest {got!r}")

    return {
        "tag": tag, "tagObject": tag_object, "commit": sha, "branch": branch,
        "releasePr": pr_number, "releasePrHead": head, "approvals": approvals, "mergedBy": MERGERS[merged_by],
        "asset": {"name": asset["name"], "uuid": asset["uuid"], "sha256": asset_sha256},
        "run": int(run_id),
        "images": [{"repo": r, "digest": images[r]} for r in repos],
        "keys": {slot: pem_fingerprint(pem) for slot, pem in pinned.items()},
    }


# ---- execution (secrets in memory only) --------------------------------------------------------------------------------

class _PinnedHTTPS(http.client.HTTPSConnection):
    """An HTTPS connection to one pinned IP that verifies the certificate for OPENBAO_NAME."""

    def __init__(self, ip: str, ctx: ssl.SSLContext):
        super().__init__(OPENBAO_NAME, OPENBAO_PORT, context=ctx, timeout=30)
        self._ip = ip

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self._ip, OPENBAO_PORT), 10),
                                              server_hostname=OPENBAO_NAME)


def openbao_ip() -> str:
    """The first control-plane IP whose NodePort completes a verified TLS handshake."""
    ctx = ssl.create_default_context(cafile=str(OPENBAO_CA))
    for ip in OPENBAO_IPS:
        try:
            c = _PinnedHTTPS(ip, ctx)
            c.connect()
            c.close()
            return ip
        except OSError:
            continue
    raise Refused("no control-plane IP answers OpenBao's LAN NodePort")


def openbao_call(method: str, path: str, token: str, body=None, ip: str = "") -> dict:
    ctx = ssl.create_default_context(cafile=str(OPENBAO_CA))
    data = json.dumps(body).encode() if body is not None else None
    c = _PinnedHTTPS(ip or openbao_ip(), ctx)
    try:
        c.request(method, "/v1/" + path, body=data, headers={"X-Vault-Token": token, "Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
    except OSError as e:
        raise Refused(f"OpenBao {method} {path} failed: {type(e).__name__}") from None
    finally:
        c.close()
    require(200 <= r.status < 300, f"OpenBao {method} {path} answered {r.status}")
    return json.loads(raw) if raw else {}


def breakglass_token() -> str:
    p = subprocess.run(["kubectl", "--context", KUBE_CONTEXT, "-n", "openbao", "get", "secret",
                        "openbao-breakglass-token", "-o", "jsonpath={.data.root_token}"],
                       capture_output=True, text=True, timeout=60)
    require(p.returncode == 0 and p.stdout.strip() != "", "cannot read the breakglass token Secret")
    return base64.b64decode(p.stdout.strip()).decode().strip()


def mint_signing_token(ip: str) -> tuple:
    """Mint and CHECK the per-run token. Once a token exists, any failure before it is handed back (a lookup error, a
    token that is not the expected orphan, non-renewable, signer-only, <=15 min token) revokes it by accessor with the
    admin token before the refusal propagates, so no run leaves a live token behind."""
    admin = breakglass_token()
    accessor = ""
    try:
        auth = openbao_call("POST", f"auth/token/create/{TOKEN_ROLE}", admin, {"ttl": TOKEN_TTL}, ip=ip)["auth"]
        token, accessor = auth["client_token"], auth["accessor"]
        info = openbao_call("POST", "auth/token/lookup-accessor", admin, {"accessor": accessor}, ip=ip)["data"]
        require(info.get("policies") == [TOKEN_ROLE] and info.get("orphan") is True and info.get("renewable") is False,
                "the minted token is not an orphan, non-renewable relay-image-signer token")
        require(0 < int(info.get("ttl", 0)) <= 900, "the minted token lives longer than 15 minutes")
        return token, accessor
    except BaseException:
        if accessor:
            try:
                openbao_call("POST", "auth/token/revoke-accessor", admin, {"accessor": accessor}, ip=ip)
            except Refused as e:
                print(f"WARNING: could not revoke the rejected token ({e}); revoke accessor {accessor} with the admin "
                      "token", file=sys.stderr)
        raise
    finally:
        del admin


def vault_public_keys(token: str, ip: str) -> dict:
    out = {}
    for slot, name in TRANSIT_KEYS.items():
        d = openbao_call("GET", f"transit/keys/{name}", token, ip=ip)["data"]
        require(d.get("type") == "ecdsa-p256" and d.get("exportable") is False, f"transit key {name} has the wrong settings")
        latest = str(d.get("latest_version"))
        out[slot] = normalise_pem(d["keys"][latest]["public_key"])
    return out


def registry_password() -> str:
    main = Path(subprocess.run(["git", "rev-parse", "--git-common-dir"], capture_output=True, text=True,
                               cwd=REPO_ROOT, check=True).stdout.strip())
    main = (REPO_ROOT / main).resolve().parent if not main.is_absolute() else main.parent
    env = {**os.environ, "SOPS_AGE_KEY_FILE": str(main / "kubernetes" / "infra" / "_out" / "age.agekey")}
    p = subprocess.run(["sops", "-d", "--extract", SOPS_PATH, str(REPO_ROOT / SOPS_FILE)],
                       capture_output=True, text=True, env=env, timeout=60)
    require(p.returncode == 0 and p.stdout.strip() != "", "cannot decrypt the relay-signer registry password")
    return p.stdout.strip()


def ensure_signer_image() -> None:
    dockerfile = (f"FROM {COSIGN_IMAGE} AS cosign\n"
                  f"FROM {BASE_IMAGE}\n"
                  "COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign\n")
    p = subprocess.run(["docker", "build", "-q", "-t", SIGNER_IMAGE, "-"], input=dockerfile,
                       capture_output=True, text=True, timeout=900)
    require(p.returncode == 0, "the signer image did not build: " + p.stderr[-500:])


def run_signer(request: dict, ip: str) -> dict:
    args = ["docker", "run", "-i", "--rm", "--read-only", "--user", "65532:65532", "--add-host", f"{OPENBAO_NAME}:{ip}",
            "--tmpfs", "/run/signer:rw,nosuid,nodev,noexec,size=16m,mode=1777",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--ulimit", "core=0",
            "--mount", f"type=bind,source={DRIVER},target=/signer/driver.py,readonly",
            "--mount", f"type=bind,source={OPENBAO_CA},target=/signer/ca.crt,readonly",
            "-e", f"VAULT_ADDR={OPENBAO}", "-e", "VAULT_CACERT=/signer/ca.crt", "-e", "TRANSIT_SECRET_ENGINE_PATH=transit",
            SIGNER_IMAGE, "python3", "-I", "/signer/driver.py"]
    p = subprocess.run(args, input=json.dumps(request), capture_output=True, text=True, timeout=1800)
    lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
    require(bool(lines), f"the signer container printed no result (exit {p.returncode}): {p.stderr[-500:]}")
    return json.loads(lines[-1])


def execute(plan: dict, pinned: dict) -> dict:
    ensure_signer_image()
    ip = openbao_ip()
    token, accessor = mint_signing_token(ip)
    try:
        vault_keys = vault_public_keys(token, ip)
        require({k: pem_der(v) for k, v in vault_keys.items()} == {k: pem_der(v) for k, v in pinned.items()},
                "OpenBao's public keys differ from ailab's pins (docs/keys/)")
        request = {"vaultToken": token, "registry": REGISTRY, "registryUser": "relay-signer",
                   "registryPassword": registry_password(), "version": plan["tag"], "commit": plan["commit"],
                   "images": plan["images"], "keys": pinned, "insecureRegistry": False}
        result = run_signer(request, ip)
        del request
    finally:
        try:
            openbao_call("POST", "auth/token/revoke-self", token, ip=ip)
        except Refused as e:
            print(f"WARNING: revoke-self failed ({e}); revoke accessor {accessor} with the admin token", file=sys.stderr)
        del token
    return {"plan": plan, "tokenAccessor": accessor, "result": result,
            "signer": {"cosignImage": COSIGN_IMAGE, "baseImage": BASE_IMAGE,
                       "ailabCommit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                                                     text=True).stdout.strip()}}


def main(argv: list) -> int:
    if len(argv) < 2 or argv[0] not in ("plan", "sign") or not TAG_RE.fullmatch(argv[1]):
        print(__doc__, file=sys.stderr)
        return 2
    mode, tag, do_it = argv[0], argv[1], "--execute" in argv[2:]
    try:
        signed_repos(tag)   # an unlisted release line is refused before any credential or network call
        pinned = load_pinned_keys()
        plan = build_plan(Forge.from_git_credentials(), tag, pinned)
        print(json.dumps({"plan": plan}, indent=1))
        if mode == "plan" or not do_it:
            if mode == "sign":
                print("DRY RUN: every check passed; --execute mints a 15-minute sign-only token and signs the images above")
            return 0
        receipt = execute(plan, pinned)
        print(json.dumps({"receipt": receipt}, indent=1))
        return 0 if receipt["result"].get("ok") else 1
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
