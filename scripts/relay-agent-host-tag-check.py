#!/usr/bin/env python3
"""relay-agent-host-tag-check.py: may a release tag of the host tier name this commit?

    python scripts/relay-agent-host-tag-check.py <full commit id>

Run right before the owner's operation scripts/owner-ops/relay-agent-host-tag.ops, on the same line with `&&`, by whoever
runs that one. Exit 0: the tag may be made. Exit 2: it may not, and why. docs/runbooks/relay-agent-automation.md, act 14.

WHY BEFORE THE TAG. The signer in the cluster signs every release tag on main (scripts/relay_agent_host_signer.py). It has no
login at the forge, so it cannot see a test: its signature says "a release tag on main", and not "tested". The release
workflow looks for itself whether the tests of the push passed, and publishes nothing when they did not, but the signer does
not wait for it. The owner alone can create the tag, so this is the place.

WHAT IT ASKS, for exactly that commit:
  1. it is on the forge's main now (fetched into a temporary directory: never a ref of this checkout, and nothing changes in it);
  2. each workflow of WORKFLOWS ran for the push of that commit on main, and its newest run is done and passed. It reads the
     runs, which are the forge's own record, and not the commit's statuses, which are texts about it. A run of a pull
     request does not count: it did not test the merge commit.

It changes nothing at the forge, and reads it with the class of scripts/relay-image-sign.py.
"""
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("relay_image_sign", ROOT / "scripts/relay-image-sign.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)
Refused, require = gate.Refused, gate.require

REPOSITORY = "cchifor/ailab"
MAIN = "refs/heads/main"
# What the release workflow asks for too (.gitea/workflows/relay-agent-host-release.yaml; a test compares the two).
WORKFLOWS = ("script-tests.yaml", "relay-agent-guest-units.yaml")
PAGES = 20
# The variables that name a repository, or a part of one. --git-dir answers the first alone: each of the others counts beside it, for
# its part. No other variable of git is taken away: a login can hang on GIT_ASKPASS, GIT_SSH_COMMAND, GIT_CONFIG_GLOBAL and more.
ELSEWHERE = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REFERENCE_BACKEND",
             "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE")


def on_main(commit, url=f"{gate.FORGE}/{REPOSITORY}.git"):
    """Refuses a commit that is not on main as the forge has it now. In a bare repository of its own, commits alone, as the signer
    does: a fetch into the checkout would move the FETCH_HEAD of whoever works there, and theirs would move this one."""
    environment = {name: value for name, value in os.environ.items() if name not in ELSEWHERE}
    with tempfile.TemporaryDirectory(prefix="relay-agent-host-tag-") as directory:
        def git(*args):
            try:
                return subprocess.run(["git", f"--git-dir={directory}", *args], capture_output=True, text=True, timeout=300,
                                      check=False, env=environment).returncode
            except (OSError, subprocess.TimeoutExpired):
                raise Refused(f"git {args[0]} did not finish") from None

        require(git("init", "--quiet", "--bare") == 0, "no repository to compare in could be made")
        require(git("fetch", "--quiet", "--no-tags", "--filter=tree:0", url, f"+{MAIN}:{MAIN}") == 0,
                "main of the forge could not be fetched")
        require(git("merge-base", "--is-ancestor", commit, MAIN) == 0, f"{commit} is not on main")


def runs_of(forge, commit):
    """Every run that a push started for this commit."""
    rows = []
    for page in range(1, PAGES + 1):
        answer = forge.api(f"/repos/{REPOSITORY}/actions/runs?event=push&head_sha={commit}&limit=50&page={page}")
        batch = answer.get("workflow_runs") if isinstance(answer, dict) else None
        require(isinstance(batch, list) and all(isinstance(row, dict) for row in batch), "the forge's answer is no list of runs")
        if not batch:
            return rows
        rows += batch
    raise Refused(f"more than {PAGES} pages of runs: this does not decide on a part of them")


def problems(rows, commit):
    """What is missing, one line for each workflow. Nothing at all about a workflow is a refusal too."""
    out = []
    for workflow in WORKFLOWS:
        mine = [row for row in rows if (row.get("event"), row.get("head_branch"), row.get("head_sha"), row.get("path"))
                == ("push", "main", commit, f"{workflow}@{MAIN}")]
        newest = max(mine, key=lambda row: row["id"], default=None)
        if newest is None:
            out.append(f"{workflow} has no run for the push of this commit on main: tag a merge commit itself, and a recent "
                       "one, because the forge does not keep old runs")
        elif newest.get("status") != "completed":
            out.append(f"{workflow} is not done (run {newest['id']}, {newest.get('status')}): wait for its end")
        elif newest.get("conclusion") != "success":
            why = "A cancelled one shows no result. " if newest.get("conclusion") == "cancelled" else ""
            out.append(f"{workflow} ended as {newest.get('conclusion')} (run {newest['id']}). {why}Run it again, or tag a newer merge")
    return out


def check(commit, forge=None, url=None):
    require(gate.SHA_RE.fullmatch(commit) is not None, "give the full id of the commit, never a branch or a short id")
    on_main(commit, *([url] if url else []))
    found = problems(runs_of(forge or gate.Forge.from_git_credentials(), commit), commit)
    require(not found, "; ".join(found))


def main(argv=None, forge=None, url=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: relay-agent-host-tag-check.py <full commit id>", file=sys.stderr)
        return 2
    try:
        check(argv[0], forge, url)
    except Refused as error:
        print(f"REFUSED, make no tag: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - never print what an unexpected error holds
        print(f"REFUSED, make no tag: unexpected {type(error).__name__}", file=sys.stderr)
        return 2
    print(f"{argv[0]} is on main, and {' and '.join(re.sub('[.]yaml$', '', name) for name in WORKFLOWS)} passed for it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
