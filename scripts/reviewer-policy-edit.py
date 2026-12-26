#!/usr/bin/env python3
"""reviewer-policy-edit.py FILE OUT EDIT... [--after EDIT...] - build a decided change of the review bots' policy.json.

It sends nothing and needs no network. FILE is the operator's copy of policy.json from `main` of the private
chifor/reviewer-coord (START). OUT is a new directory outside this repository, because the policy is private. It gets:
  policy.json               the new file; it replaces the copy in the escrow once it is live
  reviewer-policy-put.json  the request: the new file, and the blob id of the file it replaces
  reviewer-policy-put.ops   scripts/owner-ops/reviewer-policy-put.ops as it is; gitea-owner-op.sh wants both side by side
  undo/                     the same two for the way back: the former file, in place of the new one
The edits:
  dsh          dsh leaves the merge authors (two repositories) and the unattended authors
  owner-paths  the six paths of ADR 0052, condition 6, and the role that installs the review bots need the owner's
               approval in cchifor/ailab; a path that has it already stays as it is
Both in one request:         reviewer-policy-edit.py FILE OUT dsh owner-paths
One now, the other later:    reviewer-policy-edit.py FILE OUT dsh
                             reviewer-policy-edit.py FILE OUT2 owner-paths --after dsh
FILE is the same copy each time. --after says what is live already, and the forge refuses the request when it is not.
Exit: 0 written, 2 refused and nothing written.
"""
import argparse
import base64
import copy
import difflib
import hashlib
import json
import os
import shutil
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The file the operator read on 2026-12-26 at 13:33Z: its bytes, and the first 16 digits of its sha256.
START = (1863, "6e3fbb61cec95f2d")
OWNER_PATHS = [
    "kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
    "kubernetes/apps/clusters/ai/tofu-controller.yaml", "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
    "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py",
    "ansible/roles/pr_reviewer/",
]


class Refused(Exception):
    pass


def need(ok, why):
    if not ok:
        raise Refused(why)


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
    missing = [path for path in OWNER_PATHS if path not in paths]
    need(missing, "the owner's paths are all there already")
    paths.extend(missing)


# name: (the edit, the only keys it may change, its part of the commit message)
EDITS = {
    "dsh": (dsh_leaves, {"merge_authors_by_repo", "unattended_authors"}, "dsh leaves"),
    "owner-paths": (owner_paths, {"owner_approval_paths_by_repo"}, "owner approval for the applier's paths and the reviewers' role"),
}


def parse(raw):
    def once(pairs):
        need(len(dict(pairs)) == len(pairs), "FILE has a key twice")
        return dict(pairs)
    return json.loads(raw, object_pairs_hook=once)


def apply(policy, names):
    new = copy.deepcopy(policy)
    for name in names:
        EDITS[name][0](new)
    # `epoch` above all: another value stops both reviewers until each is restarted. `v` and the rest stay as well.
    allowed = set().union(*(EDITS[name][1] for name in names))
    other = {key for key in policy.keys() | new.keys() if policy.get(key) != new.get(key)} - allowed
    need(not other, f"the edit would also change {', '.join(sorted(other))}")
    return new


def render(policy):
    return (json.dumps(policy, indent=2) + "\n").encode()  # the layout the reviewer's own command writes


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def blob_id(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def reader_digest(policy):
    """What `reviewer policy gitea ... | jq -cS . | sha256sum` prints on a reviewer host."""
    return sha256(json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")


def write_request(out, old, new, message):
    os.mkdir(out, 0o700)
    body = {"branch": "main", "sha": blob_id(old), "content": base64.b64encode(new).decode(), "message": message}
    with open(os.path.join(out, "reviewer-policy-put.json"), "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(body, indent=2) + "\n")
    shutil.copyfile(os.path.join(REPO, "scripts", "owner-ops", "reviewer-policy-put.ops"),
                    os.path.join(out, "reviewer-policy-put.ops"))


def build(args):
    names = args.edit + args.after
    need(len(set(names)) == len(names), "an edit is named twice")
    out = os.path.realpath(args.out)
    need(os.path.commonpath([out, os.path.realpath(REPO)]) != os.path.realpath(REPO), "OUT must be outside this repository")
    need(not os.path.exists(out), "OUT exists already")
    with open(args.file, "rb") as f:
        raw = f.read()
    need((len(raw), sha256(raw)[:16]) == START, "FILE is not the file the operator read (START): read it again and "
         "have this tool changed by review")
    policy = parse(raw)
    if args.after:
        policy = apply(policy, args.after)
        raw = render(policy)
    new_policy = apply(policy, args.edit)
    new = render(new_policy)
    message = "; ".join(EDITS[name][2] for name in args.edit)

    write_request(out, raw, new, f"policy: {message}")
    write_request(os.path.join(out, "undo"), new, raw, f"policy: undo ({message})")
    with open(os.path.join(out, "policy.json"), "wb") as f:
        f.write(new)

    before = render(policy)
    print("".join(difflib.unified_diff(before.decode().splitlines(True), new.decode().splitlines(True),
                                       "policy.json, live", "policy.json, new")), end="")
    if raw != before:
        print("(The live file has another layout. The new one has the reviewer's own: spaces and line breaks change too.)")
    for label, content, parsed in (("live", raw, policy), ("new ", new, new_policy)):
        print(f"\n{label} {len(content)} bytes, sha256 {sha256(content)}\n     blob id {blob_id(content)}"
              f"\n     digest that both reviewers report {reader_digest(parsed)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build a decided change of the review bots' policy.json; send nothing.")
    ap.add_argument("file", metavar="FILE")
    ap.add_argument("out", metavar="OUT")
    ap.add_argument("edit", metavar="EDIT", nargs="+", choices=sorted(EDITS))
    ap.add_argument("--after", metavar="EDIT", nargs="+", choices=sorted(EDITS), default=[])
    try:
        build(ap.parse_args(argv))
    except (Refused, OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except KeyError as e:
        print(f"refused: FILE has no {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
