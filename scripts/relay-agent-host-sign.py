#!/usr/bin/env python3
"""relay-agent-host-sign.py: the forge's side of a host-tier release signature: check, never sign.

Run by .gitea/workflows/relay-agent-host-release.yaml on a release tag the owner created.
docs/runbooks/relay-agent-automation.md, "The release signature". The signature itself is made in the cluster
(scripts/relay_agent_host_signer.py): NOTHING HERE, AND NO WORKFLOW, HOLDS A CREDENTIAL THAT SIGNS.

  status-check --api URL --repo OWNER/NAME --sha SHA --context-prefix P     stdin: the job's forge token
        every commit status of SHA whose context starts with P and ends in `(push)` must be `success`, and one must
        exist. The run of a pull request tested another commit than the merge. This is the second look. The first is
        before the tag exists, and reads the forge's own runs: scripts/relay-agent-host-tag-check.py
  verify --manifest F --message F --public-key PEM                          no credential, no network
        the check a host makes: the message's manifest is F and its signature verifies under the key

The manifest and the signature tag's message are those of scripts/relay_agent_host_release.py, which the hosts
load too: this file adds only the checks around it. The forge token is one line on stdin: never an argument,
never written, never printed.

The signature is checked with the `openssl` program, the same check a host makes. No openssl, no release.
"""
import argparse
import http.client
import json
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay_agent_bootstrap_lib as lib  # noqa: E402
import relay_agent_host_release as release  # noqa: E402

Refused = lib.Refused
require = lib.require

SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_STATUS_PAGES = 20
USER_AGENT = "relay-agent-host-sign/1"  # the forge's public address refuses Python's default client name


# ---- the manifest and the signature ----------------------------------------------------------------------------------

def load_manifest(raw):
    """The bytes to sign -> the manifest object. Refuses bytes that are not the canonical form of what they say:
    the host rebuilds the manifest itself, so anything else could never verify there."""
    try:
        document = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("the manifest is not ASCII JSON") from None
    require(isinstance(document, dict) and set(document) == release.MANIFEST_KEYS,
            f"the manifest must hold exactly {sorted(release.MANIFEST_KEYS)}")
    try:
        checked = release.manifest(document["tag"], document["commit"], document["tree"], document["sequence"])
    except release.ReleaseError as err:
        raise Refused(f"the manifest is not valid: {err}") from None
    require(document["version"] == release.VERSION and release.canonical(checked) == raw,
            "the manifest is not in canonical form (build it with scripts/relay_agent_host_release.py)")
    return checked


def openssl_verify(public_key_pem, message, signature_der, openssl=None):
    """True when `signature_der` is an ECDSA signature of SHA-256(message) under the key. Refuses when the
    check cannot be made at all, so that "could not check" is never read as "checked"."""
    lib.public_key_der(public_key_pem)  # one P-256 key, nothing else in the file
    openssl = openssl or shutil.which("openssl")
    require(bool(openssl), "no openssl program: the signature cannot be checked, so nothing is released")
    with tempfile.TemporaryDirectory(prefix="relay-agent-host-sign.") as tmp:
        key, msg, sig = (Path(tmp) / n for n in ("key.pem", "manifest", "signature.der"))
        key.write_text(public_key_pem, encoding="ascii")
        msg.write_bytes(message)
        sig.write_bytes(signature_der)
        try:
            done = subprocess.run([openssl, "dgst", "-sha256", "-verify", str(key), "-signature", str(sig), str(msg)],
                                  capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise Refused(f"openssl could not be run: {type(err).__name__}") from None
    if done.returncode == 0 and done.stdout.strip() == "Verified OK":
        return True
    require("Verification failure" in (done.stdout + done.stderr) or done.returncode == 1,
            f"openssl could not check the signature (exit {done.returncode})")
    return False


def verify_message(manifest_bytes, message_text, public_key_pem, openssl=None):
    """What a host checks: the message names this manifest, and its signature verifies under the key."""
    document = load_manifest(manifest_bytes)
    try:
        claimed, signature = release.decode_signature_message(message_text)
    except release.ReleaseError as err:
        raise Refused(f"not a signature tag message: {err}") from None
    require(claimed == document, "the signature tag's message names another manifest than this release's")
    require(openssl_verify(public_key_pem, manifest_bytes, signature, openssl),
            "the signature does NOT verify under the committed public key")
    return document


# ---- the forge: did the tests pass for this commit -------------------------------------------------------------------

def latest_by_context(statuses):
    """Commit statuses, newest first as the forge lists them -> {context: state}, the newest of each."""
    out = {}
    for row in statuses:
        require(isinstance(row, dict), "the forge's commit status list has a row that is not an object")
        context = row.get("context")
        state = row.get("status", row.get("state"))
        require(isinstance(context, str) and isinstance(state, str), "a commit status has no context or state")
        out.setdefault(context, state)
    return out


def status_problem(statuses, prefix):
    """None when the push of this commit passed, else why not. No matching status at all is a refusal: a run that
    never started must not read as a pass."""
    require(bool(prefix), "the status context prefix is empty")
    mine = {c: s for c, s in latest_by_context(statuses).items() if c.startswith(prefix) and c.endswith("(push)")}
    if not mine:
        return f"no commit status starts with {prefix!r} and ends in '(push)': the tests have not run for this commit"
    bad = {c: s for c, s in mine.items() if s != "success"}
    if bad:
        return "not passed: " + ", ".join(f"{c} is {s}" for c, s in sorted(bad.items()))
    return None


def of_the_address(error):
    """What to say of a 403 that comes from the forge's public address, or "". Its whole answer is the documented
    `error code: 1010`. Every other answer, also one with another code, is not taken for it, and nothing of that is repeated.
    This function stands in three programs on purpose, because each of them runs alone."""
    try:
        said = re.fullmatch(rb"error code: 1010\r?\n?", error.read(64)) if error.code == 403 else None
    except (OSError, http.client.HTTPException):
        said = None
    return ": error code: 1010, from the forge's public address and not from the forge" if said else ""


def fetch_statuses(api, repo, sha, token, opener=None):
    parts = urllib.parse.urlsplit(api)
    require(parts.scheme == "https" and bool(parts.hostname) and not parts.query, "the forge API URL must be https://")
    require(REPO_RE.fullmatch(repo) is not None, "the repository is not OWNER/NAME")
    require(SHA_RE.fullmatch(sha) is not None, "the commit is not a full SHA")
    lib.remember_secret(token)
    require(bool(token) and re.fullmatch(r"[\x21-\x7e]+", token) is not None, "no forge token on stdin")
    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()), lib._NoRedirect)
    rows = []
    for page in range(1, MAX_STATUS_PAGES + 1):
        request = urllib.request.Request(f"{api.rstrip('/')}/repos/{repo}/commits/{sha}/statuses?limit=50&page={page}")
        request.add_header("Authorization", f"token {token}")
        request.add_header("User-Agent", USER_AGENT)
        try:
            with opener.open(request, timeout=30) as response:
                batch = json.loads(response.read())
        except urllib.error.HTTPError as err:
            raise Refused(f"the forge answered HTTP {err.code} for the commit statuses{of_the_address(err)}") from None
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise Refused(lib.scrub(f"the forge's commit statuses could not be read: {type(err).__name__}")) from None
        require(isinstance(batch, list), "the forge's commit statuses are not a list")
        if not batch:  # a page with fewer rows than asked for is not the last one: the forge has a limit of its own
            return rows
        rows.extend(batch)
    raise Refused(f"more than {MAX_STATUS_PAGES} pages of commit statuses: refusing to decide on a part of them")


# ---- command line ----------------------------------------------------------------------------------------------------

def _read_key(path):
    require(Path(path).is_file(), f"the committed public key {path} does not exist: merge the pull request "
                                  "that adds it (.gitea/workflows/relay-agent-plan-review.yaml opens it)")
    pem = Path(path).read_text(encoding="ascii")
    lib.public_key_der(pem)
    return pem


def main(argv=None, stdin=None, opener=None):
    stdin = stdin or sys.stdin
    parser = argparse.ArgumentParser(prog="relay-agent-host-sign.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status-check")
    for arg in ("--api", "--repo", "--sha", "--context-prefix"):
        p.add_argument(arg, required=True)
    p = sub.add_parser("verify")
    for arg in ("--manifest", "--message", "--public-key"):
        p.add_argument(arg, required=True)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "status-check":
            rows = fetch_statuses(args.api, args.repo, args.sha, stdin.readline().rstrip("\r\n"), opener=opener)
            problem = status_problem(rows, args.context_prefix)
            require(problem is None, f"commit {args.sha}: {problem}")
            print(f"commit {args.sha}: every status of its push that starts with {args.context_prefix!r} is success")
        elif args.cmd == "verify":
            pem = _read_key(args.public_key)
            document = verify_message(Path(args.manifest).read_bytes(),
                                      Path(args.message).read_text(encoding="ascii"), pem)
            print(f"verified {document['tag']} (sequence {document['sequence']}, commit {document['commit']}) under "
                  f"sha256:{lib.fingerprint(pem)}")
    except Refused as err:
        print(lib.scrub(f"REFUSED: {err}"), file=sys.stderr)
        return 2
    except Exception as err:  # noqa: BLE001 - never print what an unexpected error holds
        print(f"REFUSED: unexpected {type(err).__name__} (details withheld)", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
