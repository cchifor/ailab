#!/usr/bin/env python3
"""reviewer-policy-edit.py write|undo [--execute] | verify - one decided change of the review bots' policy.json.

The policy is private (`main` of chifor/reviewer-coord). This file holds only the change:
  - dsh leaves the merge authors (two repositories) and the unattended authors;
  - the paths in OWNER_PATHS need the owner's approval in cchifor/ailab; one that has it already stays as it is.
It knows two files: `before`, the one the operator read (BEFORE_BLOB), and `after`, the same with the change. It gets the
first from the forge's git repository, which keeps it, and makes the second itself. While any other file is live it refuses
to do anything.
  write    before -> after, in one commit
  undo     after -> before, byte for byte
  verify   say which of the two is live
`write` and `undo` print every line they add (+) or remove (-). They are a DRY RUN without --execute.
It reads with git in the forge's pod (kubectl, no token). It writes with gitea-owner-op.sh and
owner-ops/reviewer-policy-put.ops: one owner token for the one run, and a PUT that names the blob it replaces, so the
forge refuses it when the file has changed since. After it, the live file is read again, whatever the answer was. After a
lost answer or an interrupted run, run the same command again.
Exit: 0 done, or nothing to do (`verify`: `after` is live); 2 refused, nothing sent; 3 (`verify`) `before` is live;
4 sent or stopped, and the wanted file is not live or could not be read; 5 the owner token may still exist: do what
gitea-owner-op.sh printed.
"""
import argparse
import base64
import copy
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
# `before`, as the operator read it on 2026-12-26. The first is what `git rev-parse main:policy.json` prints: the id of the
# FILE. The id of the commit that wrote it looks the same, and is not accepted.
BEFORE_BLOB = "398c8563b98b218106c7a106939363bf763e08de"
BEFORE_SHA256 = "6e3fbb61cec95f2d54fce8b476ec5e856e5ac97a4830d658f1a6678d0c1ec4d6"
OWNER_PATHS = [  # the six of ADR 0052, condition 6, and the role that installs the review bots
    "kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
    "kubernetes/apps/clusters/ai/tofu-controller.yaml", "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
    "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py",
    "ansible/roles/pr_reviewer/",
]
MESSAGE = "dsh leaves; the applier's paths and the reviewers' role need the owner in cchifor/ailab"
REPOSITORY = "/data/git/gitea-repositories/chifor/reviewer-coord.git"  # in the forge's pod


class Refused(Exception):
    pass


def need(ok, why):
    if not ok:
        raise Refused(why)


# -- the change ----------------------------------------------------------------------------------------------
def dsh_leaves(policy):
    grants = policy["merge_authors_by_repo"]
    for repo in ("cchifor/ailab", "cchifor/dsh-team-conductor"):
        need(grants.get(repo) == ["dsh"], f"merge_authors_by_repo[{repo}] is not exactly [dsh]")
        del grants[repo]  # the global merge_authors apply there, as everywhere
    need(policy["unattended_authors"] == ["dsh"], "unattended_authors is not exactly [dsh]")
    policy["unattended_authors"] = []  # the reader takes an empty list, as it does for pin_authors
    left = [key for key, value in policy.items() if '"dsh"' in json.dumps(value).lower()]
    need(not left, f"dsh would still be named in {', '.join(left)}")


def owner_paths(policy):
    paths = policy["owner_approval_paths_by_repo"].setdefault("cchifor/ailab", [])
    paths.extend([path for path in OWNER_PATHS if path not in paths])


def parse(raw):
    def once(pairs):
        need(len(dict(pairs)) == len(pairs), "the file has a key twice")
        return dict(pairs)
    return json.loads(raw, object_pairs_hook=once)


def changed(raw):
    """The bytes of `after`, made from the bytes of `before`."""
    old = parse(raw)
    new = copy.deepcopy(old)
    try:
        dsh_leaves(new)
        owner_paths(new)
    except KeyError as e:
        raise Refused(f"the file has no {e}") from e
    # `epoch` above all: another value stops both reviewers until each is restarted. `v` and the rest stay as well.
    allowed = {"merge_authors_by_repo", "unattended_authors", "owner_approval_paths_by_repo"}
    other = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)} - allowed
    need(not other, f"the change would also touch {', '.join(sorted(other))}")
    return (json.dumps(new, indent=2) + "\n").encode()  # the layout the reviewer's own command writes


# -- what the operator sees ------------------------------------------------------------------------------------
def lines(value, at=()):
    """One line for each single value, with the keys that lead to it."""
    if isinstance(value, dict) and value:
        return [line for key, v in value.items() for line in lines(v, (*at, key))]
    if isinstance(value, list) and value:
        return [line for v in value for line in lines(v, at)]
    return [f"{' > '.join(at)}: {json.dumps(value, ensure_ascii=False)}"]


def difference(old, new):
    old, new = Counter(lines(parse(old))), Counter(lines(parse(new)))
    return [f"- {line}" for line in (old - new).elements()] + [f"+ {line}" for line in (new - old).elements()]


def blob_id(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def identity(raw):
    return f"{len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()}, blob {blob_id(raw)}"


def reader_digest(raw):
    """What `reviewer policy gitea ... | jq -cS . | sha256sum` prints on a reviewer host."""
    return hashlib.sha256(json.dumps(parse(raw), sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode() + b"\n").hexdigest()


# -- the forge ---------------------------------------------------------------------------------------------------
def program(name):
    found = shutil.which(name)
    need(found, f"no {name} on PATH")
    return found


def kubectl(*args):
    try:
        r = subprocess.run([program("kubectl"), "--context", "admin@ai", "-n", "gitea", *args],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as e:
        raise Refused("kubectl did not answer within 60 seconds") from e
    need(r.returncode == 0, f"kubectl {args[0]} failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout


def read_forge():
    """The live file, and the two files this tool knows: (live, {"before": ..., "after": ...})."""
    pods = kubectl("get", "pod", "-l", "app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea",
                   "--field-selector=status.phase=Running", "-o", "name").decode().split()
    need(pods, "no running pod of the forge")

    def git(*args):
        return kubectl("exec", pods[0].split("/")[-1], "-c", "gitea", "--", "git", "-C", REPOSITORY, *args)
    live = git("cat-file", "blob", "refs/heads/main:policy.json")
    try:
        before = git("cat-file", "blob", BEFORE_BLOB)
    except Refused as e:
        raise Refused(f"the forge gives no file with the blob id {BEFORE_BLOB}: {e}. Live: {identity(live)}") from e
    need(hashlib.sha256(before).hexdigest() == BEFORE_SHA256, f"{BEFORE_BLOB} is another file: {identity(before)}")
    return live, {"before": before, "after": changed(before)}


def name_of(live, files):
    for name, raw in files.items():
        if raw == live:
            return name
    raise Refused(f"another policy.json is live, neither the one before nor the one after this change: {identity(live)}")


def put(old, new, message, execute):
    """Run the reviewed operation with a request in a private directory; return its exit code."""
    body = {"branch": "main", "sha": blob_id(old), "content": base64.b64encode(new).decode(), "message": message}
    with tempfile.TemporaryDirectory(prefix="reviewer-policy-") as out:
        ops = shutil.copy(os.path.join(HERE, "owner-ops", "reviewer-policy-put.ops"), out)
        with open(os.path.join(out, "reviewer-policy-put.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(body, f)
        # An interrupt goes to gitea-owner-op.sh, which then deletes its token. This process must wait for that: Python
        # would kill the script. A handler, not SIG_IGN: the script would inherit that and could not catch the signal.
        stops = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]
        former = [signal.signal(s, lambda *_: None) for s in stops]
        try:
            return subprocess.run([program("bash"), os.path.join(HERE, "gitea-owner-op.sh").replace("\\", "/"),
                                   ops.replace("\\", "/"), *(["--execute"] if execute else [])],
                                  stdin=subprocess.DEVNULL).returncode
        finally:
            for s, handler in zip(stops, former):
                signal.signal(s, handler)


def say(text):
    print(text, flush=True)  # flush: gitea-owner-op.sh writes to the same output


def verify():
    live, files = read_forge()
    name = name_of(live, files)
    say(f"`{name}` is live: {identity(live)}\nBoth reviewers must report the digest {reader_digest(live)}")
    return 0 if name == "after" else 3


def change(wanted, execute):
    live, files = read_forge()
    if name_of(live, files) == wanted:
        say(f"`{wanted}` is live already, nothing to do: {identity(live)}")
        return 0
    say(f"live: {identity(live)}\nnew:  {identity(files[wanted])}\n" + "\n".join(difference(live, files[wanted])))
    code = put(live, files[wanted], f"policy: {MESSAGE}" if wanted == "after" else f"policy: undo ({MESSAGE})", execute)
    if not execute:
        need(code == 0, "gitea-owner-op.sh does not take the operation")
        say("Nothing was sent. Again with --execute to do it.")
        return 0
    try:
        name = name_of(read_forge()[0], files)
    except (Refused, OSError, ValueError) as e:  # from here on, "nothing was sent" would be wrong
        say(f"NOT KNOWN whether the new file is live: {e}\nRun `verify` before anything else.")
        return 5 if code == 5 else 4
    if name != wanted:
        say("NOT LIVE: the former file is still there. After a lost answer the forge may still be at work: run `verify` in a "
            "minute, then this command again.")
        return 5 if code == 5 else 4
    say(f"LIVE: `{wanted}`. Both reviewers must report the digest {reader_digest(files[wanted])}")
    return 5 if code == 5 else 0


def main():
    ap = argparse.ArgumentParser(description="One decided change of the review bots' policy.json.")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("write", "undo"):
        sub.add_parser(name).add_argument("--execute", action="store_true")
    sub.add_parser("verify")
    args = ap.parse_args()
    try:
        return verify() if args.command == "verify" else change({"write": "after", "undo": "before"}[args.command], args.execute)
    except (Refused, OSError, ValueError) as e:
        print(f"refused, nothing was sent: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
