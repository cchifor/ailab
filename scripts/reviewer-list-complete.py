#!/usr/bin/env python3
"""reviewer-list-complete.py open|merge|undo-open|undo-merge --main COMMIT --policy BLOB ... [--execute]

NOT BEFORE THE OWNER'S YES. One act in the private chifor/reviewer-coord: the review bots' list for cchifor/ailab becomes the
reviewed one (ansible/roles/pr_reviewer/defaults/main.yml), and beside it comes the record of the files below its new entries
(as relay_agent_final_cut.py make writes it). Its entries are all paths that the list begins to protect with this act: those of
the reviewed list that policy.json at --main has not. It is a pull request with these two files, and the forge merges it with a
merge commit, because the date of that commit is the date of the act.

  open        --main C --policy B --cut C            the branch and its pull request
  merge       --main C --policy B --cut C --head C   merge exactly that commit
  undo-open   --main C --policy B                    a pull request that takes the act back
  undo-merge  --main C --policy B --head C           merge exactly that commit

  --main    the commit that main of chifor/reviewer-coord is at: for open and merge one whose policy.json is the one that
            `reviewer-policy-edit.py write` left on 2026-12-28 (FIRST_PART), for the undo the merge commit of the act
  --policy  the blob id of policy.json in that commit
  --cut     the commit of cchifor/ailab with the reviewed list and files. Another one gives another branch and another pull
            request; the earlier pull request stays open and is not to be merged
  --head    the commit of the pull request that was reviewed; `open` prints it
Every id has its full 40 characters, and none has a default. All four take a forge token on standard input, the same as
`relay_agent_final_cut.py compare`; it has to read both repositories. `open` and `merge` refuse while that comparison names
anything: the merge rule of main too.

WITHOUT --execute IT IS A DRY RUN: it checks everything, prints the difference key by key and every call, and sends nothing.
It reads with git in the forge's pod, and writes with gitea-owner-op.sh and owner-ops/reviewer-list-*.ops, with one owner
token for each call. After each call it reads again, whatever the answer was: main has to be the merge of --head into --main,
and its tree has to hold the two new files and be the old one in everything else. After a lost answer or an interrupted run,
run the same command again. Nothing here pushes, and nothing is forced.
To stop it: one Ctrl-C, SIGTERM or SIGHUP. The call that is under way ends first, then its owner token is deleted, no further
call is sent, and the last lines say what is there. A hard kill leaves the token.
One limit: the merge call names the commit of --head, but has no condition on the commit of main or on the target branch. The tool
reads both right before the call; until it has ended, nobody else may merge there or change the pull request.
Exit: 0 done, or nothing to do; 2 refused or stopped, nothing sent; 4 sent or stopped, and it is not as wanted or could not be read;
5 the owner token may still exist: do what gitea-owner-op.sh printed.
"""
import argparse
import base64
import copy
import hashlib
import importlib.util
import json
import re
import signal
import subprocess
import sys
from http.client import HTTPException  # an answer that breaks off: neither an OSError nor a ValueError
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import relay_agent_final_cut as cut  # noqa: E402
import relay_agent_merge_rule as gate  # noqa: E402

_spec = importlib.util.spec_from_file_location("reviewer_policy_edit", HERE / "reviewer-policy-edit.py")
edit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(edit)
need, say = edit.need, edit.say

POLICY, RECORD, LIST = "policy.json", cut.FILE, "owner_approval_paths_by_repo"
MAIN = "refs/heads/main"
# The commit that `reviewer-policy-edit.py write` left on 2026-12-28 (dsh leaves, seven owner paths). The act starts from its
# policy.json, and the undo puts that file back. Pinned here, because reviewer-policy-edit.py has moved on to its next change.
FIRST_PART = "d20966384a79749345092b3b123adcac3291521a"


def first_part(git):
    """The bytes of policy.json that the first part wrote."""
    return git("cat-file", "blob", f"{FIRST_PART}:{POLICY}")


# -- what the act changes ----------------------------------------------------------------------------------------
class Act:
    """The files that change, {name: (bytes before, bytes after)} with None for a file that is not there; the tree that main has
    to have after it; the branch and the texts of the pull request."""

    def __init__(self, git, main, files, branch, title, text):
        self.main, self.files, self.title, self.text = main, files, title, text
        old, new = files[RECORD]
        # Another commit of main or another record, another name: a second round never meets the first.
        self.branch = f"{branch}-{main[:12]}-{edit.blob_id(new or old)[:12]}"
        self.tree = edit.entries(git, main)
        for name, (_, new) in files.items():
            self.tree.pop(name, None)
            if new is not None:
                self.tree[name] = f"100644 blob {edit.blob_id(new)}"

    def request(self):
        """One commit on a new branch. Each file that is replaced or deleted is named with its blob id, so the forge refuses the
        request when it is another one."""
        rows = []
        for name, (old, new) in self.files.items():
            row = {"path": name, "operation": "create" if old is None else "delete" if new is None else "update"}
            if old is not None:
                row["sha"] = edit.blob_id(old)
            if new is not None:
                row["content"] = base64.b64encode(new).decode()
            rows.append(row)
        return {"branch": "main", "new_branch": self.branch, "message": self.title, "files": rows}


def completed(raw, paths):
    """policy.json with every one of PATHS in the list of cchifor/ailab. Those that are there stay where they are."""
    policy = copy.deepcopy(edit.parse(raw))
    held = policy[LIST][gate.REPOSITORY]
    held.extend(path for path in paths if path not in held)
    return (json.dumps(policy, indent=2) + "\n").encode()


def only_the_list(old, new):
    old, new = edit.parse(old), edit.parse(new)
    need(old.get("epoch") == new.get("epoch"), "`epoch` differs: both reviewers would stop until each is restarted")
    keys = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    need(keys == {LIST}, f"not only {LIST} differs, but: {', '.join(sorted(keys)) or 'nothing'}")
    repositories = {name for name in old[LIST].keys() | new[LIST].keys() if old[LIST].get(name) != new[LIST].get(name)}
    need(repositories == {gate.REPOSITORY}, f"the list of another repository differs: {', '.join(sorted(repositories))}")


def parents(git, commit):
    return git("rev-parse", f"{commit}^@").decode().split()


def start(git, args):
    """The bytes of policy.json at --main. Both ids have to be what they are given as."""
    need(edit.commit_of(git, args.main) == args.main, f"{args.main} is no commit")
    found = edit.entries(git, args.main).get(POLICY)
    need(found == f"100644 blob {args.policy}", f"{POLICY} at {args.main} is not the blob {args.policy}, but: {found}")
    return git("cat-file", "blob", args.policy)


def the_act(git, args):
    old = start(git, args)
    need(old == first_part(git), f"the list at {args.main} is not the one that reviewer-policy-edit.py wrote")
    need(RECORD not in edit.entries(git, args.main), f"{RECORD} is there already")
    reviewed = cut.listed_at(args.cut)
    new = completed(old, sorted(reviewed))
    only_the_list(old, new)
    more = sorted(set(edit.parse(new)[LIST][gate.REPOSITORY]) - reviewed)
    say(f"the new list and the reviewed one: {f'NOT THE SAME, only the live list has {more}, and they stay' if more else 'the same'}, "
        f"{len(reviewed)} reviewed paths")
    open_paths = gate.uncovered(edit.parse(new), gate.our_paths())
    need(not open_paths, f"the list of this checkout has paths that the one at {args.cut} has not: {', '.join(open_paths)}")
    record = cut.make(args.cut, edit.parse(old)[LIST][gate.REPOSITORY])
    record = (json.dumps(record, indent=1, sort_keys=True) + "\n").encode()  # as `make` prints it
    text = (f"Start: main {args.main}, policy.json {args.policy}.\nReviewed list and files: cchifor/ailab {args.cut}. The record "
            f"covers every path that the list begins to protect.\nSHA-256 of policy.json: {hashlib.sha256(new).hexdigest()}\n"
            f"SHA-256 of {RECORD}: {hashlib.sha256(record).hexdigest()}\n")
    return Act(git, args.main, {POLICY: (old, new), RECORD: (None, record)}, "list-complete",
               "policy: the reviewed list for cchifor/ailab, and the record of its files", text)


def the_undo(git, args):
    old = start(git, args)
    merged = parents(git, args.main)
    need(len(merged) == 2, f"{args.main} is no merge commit")
    then, now = edit.entries(git, merged[0]), edit.entries(git, args.main)
    changed = {name for name in then.keys() | now.keys() if then.get(name) != now.get(name)}
    need(changed == {POLICY, RECORD} and RECORD not in then, f"{args.main} is not the act: it changed {', '.join(sorted(changed))}")
    new = git("cat-file", "blob", f"{merged[0]}:{POLICY}")
    need(new == first_part(git), f"the list before {args.main} is not the one that reviewer-policy-edit.py wrote")
    only_the_list(old, new)
    record = git("cat-file", "blob", f"{args.main}:{RECORD}")
    return Act(git, args.main, {POLICY: (old, new), RECORD: (record, None)}, "list-undo", f"policy: undo {args.main[:12]}",
               f"Puts back the two files as they were at {merged[0]}, byte for byte.\n")


# -- the forge ---------------------------------------------------------------------------------------------------
class Sender:
    """The calls of this run. Each is one run of gitea-owner-op.sh, and the last one says how it went."""

    def __init__(self):
        self.execute, self.runs = False, [edit.Run()]

    sent = property(lambda self: any(run.began for run in self.runs))  # from then on, "nothing was sent" would be wrong
    code = property(lambda self: self.runs[-1].code)
    stopped = property(lambda self: self.runs[-1].stopped)

    def late(self):
        if self.stopped:
            say(f"{self.stopped} came too late: the call had begun.")

    def __call__(self, name, body, *variables):
        shown = {**body, **({"files": [{**row, **({"content": "..."} if "content" in row else {})} for row in body["files"]]}
                            if "files" in body else {})}
        say(f"call {name}: {json.dumps(shown)}")
        self.runs.append(edit.Run())
        edit.operate(name, body, self.execute, *variables, run=self.runs[-1])
        need(self.execute or self.code == 0, "gitea-owner-op.sh does not take the operation")


def references(git):
    rows = git("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/pull").decode().splitlines()
    return {name: commit for commit, name in (row.split(" ", 1) for row in rows)}


def pull_of(found, act, commit, read):
    """The number of the newest open pull request that brings COMMIT from the act's branch into main, or None. A reference says
    neither that its pull request is open nor where it goes, so READ asks the forge for each."""
    numbers = [int(name.split("/")[2]) for name, at in found.items() if at == commit and re.fullmatch(r"refs/pull/[0-9]+/head", name)]
    for number in sorted(numbers, reverse=True):
        pull = read(f"pulls/{number}")
        if (pull["state"], pull["merged"], pull["base"]["ref"], pull["head"]["ref"], pull["head"]["sha"]) == (
                "open", False, "main", act.branch, commit):
            return number
    return None


def unmoved(git, act):
    now = edit.commit_of(git, MAIN)
    need(now == act.main, f"main is commit {now}, and no longer {act.main}")


def as_wanted(git, act, commit):
    """COMMIT stands on --main and has the wanted tree: the two files, and nothing else is another one."""
    need(parents(git, commit) == [act.main], f"{commit} does not stand on {act.main} alone")
    found = edit.entries(git, commit)
    other = sorted(name for name in found.keys() | act.tree.keys() if found.get(name) != act.tree.get(name))
    need(not other, f"{commit} is not the reviewed change: {', '.join(other)}")


def show(act):
    old, new = act.files[POLICY]
    say("\n".join([f"main:   {act.main}", f"before: {edit.identity(old)}", f"after:  {edit.identity(new)}", *edit.difference(old, new)]))
    old, new = act.files[RECORD]
    record = json.loads(new or old)
    say(f"{'+' if new else '-'} {RECORD}: {edit.identity(new or old)}, {len(record['files'])} files\n  below the "
        f"{len(record['entries'])} paths that the list {'begins' if new else 'ceases'} to protect: {', '.join(record['entries'])}")


def left(act, is_there="is there"):
    return (f"The branch {act.branch} of chifor/reviewer-coord {is_there}. It does nothing by itself: the same command again goes on "
            "from it, or delete it on the forge.")


def open_it(git, act, send, allowed, read):
    unmoved(git, act)
    show(act)
    allowed()
    unmoved(git, act)  # once more: the comparison takes a while
    branch, found = f"refs/heads/{act.branch}", references(git)
    if branch not in found:
        send("reviewer-list-branch", act.request())
        found = references(git)
        if send.execute and (send.stopped or send.code == 5 or branch not in found):
            say(f"STOPPED{f' ({send.stopped})' if send.stopped else ''}. " + (
                left(act) if branch in found else "NO BRANCH. After a lost answer wait a minute, then the same command again."))
            return 5 if send.code == 5 else 4
    head = found.get(branch)
    if head:
        as_wanted(git, act, head)
    if not head or not pull_of(found, act, head, read):
        send("reviewer-list-pull", {"base": "main", "head": act.branch, "title": act.title, "body": act.text})
        if not send.execute:
            say("Nothing was sent. Again with --execute to do it.")
            return 0
        found = references(git)
    number = pull_of(found, act, head, read)
    if not number or found.get(branch) != head:
        say("NO PULL REQUEST with this commit. After a lost answer wait a minute, then the same command again."
            + (f" {left(act)}" if branch in found else ""))
        return 5 if send.code == 5 else 4
    say(f"READY: pull request {number} of chifor/reviewer-coord has the commit\n{head}\nAfter the review: --head {head}")
    send.late()
    return 5 if send.code == 5 else 0


def landed(git, act, head):
    """main is the merge of HEAD into --main, with the wanted tree."""
    now = edit.commit_of(git, MAIN)
    return now if parents(git, now) == [act.main, head] and edit.entries(git, now) == act.tree else None


def done(act, now):
    new = act.files[POLICY][1]
    say(f"main is now commit {now}, and {POLICY} there is blob {edit.blob_id(new)}\n"
        f"Both reviewers must report the digest {edit.reader_digest(new)}")


def as_reviewed(git, act, head):
    """The branch and its commit are the reviewed ones, and main is where it was."""
    need(references(git).get(f"refs/heads/{act.branch}") == head,
         f"the branch {act.branch} is not at {head}: its head moved, or this is not the commit that `open` made")
    as_wanted(git, act, head)
    unmoved(git, act)


def merge_it(git, act, head, send, allowed, read):
    now = landed(git, act, head)
    if now:
        say("MERGED already, nothing to do.")
        done(act, now)
        return 0
    as_reviewed(git, act, head)
    show(act)
    allowed()
    as_reviewed(git, act, head)  # once more: the comparison takes a while
    number = pull_of(references(git), act, head, read)
    need(number, f"no open pull request brings {head} from {act.branch} into main: it is closed, or goes elsewhere. The open command "
         "makes a new one")
    unmoved(git, act)  # last: the forge's merge has no condition on main
    send("reviewer-list-merge", {"Do": "merge", "head_commit_id": head, "delete_branch_after_merge": False}, f"INDEX={number}")
    if not send.execute:
        say("Nothing was sent. Again with --execute to do it.")
        return 0
    now = landed(git, act, head)
    if not now:
        now = edit.commit_of(git, MAIN)
        say("NOT MERGED: main is as it was. After a lost answer wait a minute, then the same command again." if now == act.main else
            f"MAIN IS NOT AS REVIEWED: it is commit {now}, and not the merge of {head} into {act.main} with that tree. Look at it first.")
        try:
            pull = read(f"pulls/{number}")
            target = pull["base"]["ref"]
            say(f"The forge says: pull request {number} is {'merged' if pull['merged'] else pull['state']}, and its target is the branch "
                f"{target}.{'' if target == 'main' else ' Look at that branch first.'}")
        except (gate.Problem, HTTPException) as problem:
            say(f"And pull request {number} could not be read ({type(problem).__name__}: {problem}). Look on the forge whether it is "
                "merged, and into which branch.")
        return 5 if send.code == 5 else 4
    say("MERGED.")
    done(act, now)
    send.late()
    return 5 if send.code == 5 else 0


def full_id(text):
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError("the full 40 characters of the id")
    return text


def main(argv=None, stdin=None, opener=None):
    send = Sender()
    try:
        for s in edit.STOPS:  # before anything else: process 1 of a container is not stopped by a signal without a handler
            signal.signal(s, edit.interrupt)
        return work(argv, stdin, opener, send)
    except KeyboardInterrupt as stop:
        if send.sent:  # `work` had done its part, or was about to say what went wrong
            print(f"NOT KNOWN what is there now: {stop}\nRun the same command again: it reads first.", file=sys.stderr)
            return 5 if send.code == 5 else 4
        print(f"stopped ({stop}), nothing was sent", file=sys.stderr)
        return 2


def work(argv, stdin, opener, send):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, names in (("open", "main policy cut"), ("merge", "main policy cut head"),
                           ("undo-open", "main policy"), ("undo-merge", "main policy head")):
        sub = commands.add_parser(command, allow_abbrev=False)
        for name in names.split():
            sub.add_argument(f"--{name}", type=full_id, required=True)
        sub.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    send.execute = args.execute
    stdin = sys.stdin if stdin is None else stdin
    try:
        need(not stdin.isatty(), "give the forge token on standard input")
        token = stdin.readline().strip()
        git = edit.forge_git()
        undo = args.command.startswith("undo")
        act = (the_undo if undo else the_act)(git, args)

        def read(path, shape=dict):
            return gate.read_forge(f"{cut.API}{cut.COORDINATION}/{path}", token, opener, shape)

        def allowed():
            read("pulls?state=open&limit=1", list)  # a token that may not read them is refused here, and not after the first call
            against = [] if undo else cut.compare(token, act.files[RECORD][1].decode(), opener, say)
            need(not against, "the comparison names:\n" + "\n".join(against))
        if args.command.endswith("open"):
            return open_it(git, act, send, allowed, read)
        return merge_it(git, act, args.head, send, allowed, read)
    except (edit.Refused, gate.Problem, HTTPException, KeyError, OSError, ValueError, subprocess.SubprocessError,
            KeyboardInterrupt) as problem:
        for s in edit.STOPS:  # the run is over, and a stop would only cut its last words short
            signal.signal(s, lambda *_: None)
        if send.sent:
            print(f"NOT KNOWN what is there now: {problem}\nRun the same command again: it reads first."
                  + (f"\n{left(act, 'may be there')}" if args.command.endswith("open") else ""), file=sys.stderr)
            return 5 if send.code == 5 else 4
        if isinstance(problem, KeyboardInterrupt):
            raise
        print(f"refused, nothing was sent: {type(problem).__name__}: {problem}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
