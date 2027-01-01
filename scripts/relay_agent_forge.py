#!/usr/bin/env python3
"""relay_agent_forge.py: one automation branch, one open pull request, with the job's own token.

VM-per-agent provider (relay issue 1051). Used by .gitea/workflows/relay-agent-site-render.yaml and, through
scripts/relay_agent_plan_review.py, by .gitea/workflows/relay-agent-plan-review.yaml.

    printf '%s\\n' "$FORGE_TOKEN" | python scripts/relay_agent_forge.py propose --api URL --repo OWNER/NAME \\
        --branch relay-agent/NAME --title TEXT --body-file FILE [--label NAME] PATH...
    printf '%s\\n' "$FORGE_TOKEN" | python scripts/relay_agent_forge.py withdraw --api ... --branch relay-agent/NAME \\
        --reason TEXT

`propose` commits the named paths of the working tree on top of the checked-out commit of main, pushes them to
the branch, and opens the pull request, or brings the open one up to date. `withdraw` closes the pull request and
deletes the branch.

THE HEAD STAYS WHILE THE PROPOSAL DOES, also when main moves: a check and a review belong to one commit, the checks of a
pull request take half an hour, and main moves more often than that. Nothing is pushed when the branch holds one commit on
an earlier commit of main that makes exactly this change, blob by blob, of the same title and the same ABOUT
(`still_stands`). Then main did not touch the files of the proposal, so the merge cannot conflict and gives these files as
proposed. Anything else is a new commit, which has no check and no review yet.

IT NEVER MERGES: no request in this file does, and merging is a person's act. What keeps others from merging what it
proposes is not this file and not proven by it: only the accounts of the merge whitelist of main merge, and the review bots
among them do not approve a path of their owner-only list. Whether the whitelist is on and the list has the paths of this
work is read before the first Proxmox token exists (scripts/relay_agent_merge_rule.py). A branch outside
`relay-agent/` is refused, so it cannot overwrite somebody's work; within it the push is a force push, because
the branch is this tool's own.

THE FORGE STARTS NO WORKFLOW FOR A PUSH OR A PULL REQUEST OF THE JOB TOKEN (Gitea ignores every event whose doer
is the Actions user: services/actions/notifier_helper.go). So the caller runs the checks on the tree BEFORE it
proposes it, and `propose` records that as a commit status of the new commit, by the name in CHECK_CONTEXT. That is NOT
one of the checks main requires, and this file never writes one of their names: anybody who may write code can post any
name, so a green one from here would prove nothing. The required checks start when an account that is not the job's closes
and reopens the pull request; scripts/gitea-owner-merge.sh does that before it waits for them.

The token is one line on stdin: never an argument, never written, never printed. The API must be https.
"""
import argparse
import hashlib
import http.client
import json
import pathlib
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
BRANCH = re.compile(r"relay-agent/[a-z0-9][a-z0-9-]{0,60}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
CHECK_CONTEXT = "relay-agent-automation / checks run before this commit was proposed"
AUTHOR = ("relay-agent-automation", "relay-agent-automation@noreply.invalid")
MAX_BODY = 240 * 1024
PAGE = 50  # rows of a list in one answer; the forge gives no more than 50 either (`max_response_items` of its /settings/api)
USER_AGENT = "relay-agent-forge/1"  # the forge's public address refuses Python's default client name


class Problem(Exception):
    """The forge or Git did not do what was asked."""


class NotMarked(Problem):
    """The pull request is up to date; the forge did not take the status of its commit."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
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


class Forge:
    def __init__(self, api, repo, token, opener=None):
        parts = urllib.parse.urlsplit(api)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.username:
            raise Problem("the forge API must be a plain https URL")
        if not REPO.fullmatch(repo):
            raise Problem("the repository is not OWNER/NAME")
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            raise Problem("no forge token on stdin")
        self.base, self.token = f"{api.rstrip('/')}/repos/{repo}", token
        self.opener = opener or urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()), _NoRedirect)

    def send(self, method, path, body=None):
        """-> (status, bytes). An answer that is an error is one too."""
        request = urllib.request.Request(self.base + path, method=method,
                                         data=None if body is None else json.dumps(body).encode("utf-8"))
        request.add_header("Authorization", f"token {self.token}")
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            if said := of_the_address(error):
                raise Problem(f"the forge answered HTTP {error.code} for {method} {path.split('?')[0]}{said}") from None
            return error.code, b""
        except (OSError, http.client.HTTPException) as error:  # the last is an answer that breaks off
            raise Problem(f"the forge could not be reached: {type(error).__name__}") from None

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        status, raw = self.send(method, path, body)
        if status not in ok:
            raise Problem(f"the forge answered HTTP {status} for {method} {path.split('?')[0]}")
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            raise Problem("the forge's answer is not JSON") from None

    def signing_key(self):
        """The public half of the key the forge signs its merges with, as it serves it, or None while it signs nothing."""
        status, raw = self.send("GET", "/signing-key.gpg")
        if status == 404:
            return None
        if status != 200:
            raise Problem(f"the forge answered HTTP {status} for its signing key")
        return raw.decode("ascii", "replace")

    def pages(self, path, what):
        """Every page of the list at PATH, which ends in `?` or `&`. Only an empty page is the end: the forge has a limit of
        its own, and may serve fewer rows than it is asked for."""
        found = []
        for page in range(1, 41):
            rows = self.call("GET", f"{path}limit={PAGE}&page={page}")
            if not isinstance(rows, list):
                raise Problem(f"the forge's {what} are not a list")
            if not rows:
                return found
            found.append(rows)
        raise Problem(f"more {what} than this tool reads")

    def rows(self, path, what):
        return [row for page in self.pages(path, what) for row in page]

    def all_open(self):
        """The rows of every open pull request. The forge counts a page by position: when one of a page that was read closes, the
        first of the next page moves up and is on neither. So a list of more than one page, or of one full page, is read until
        two readings in a row name the same ones, three times at most."""
        before = None
        for _ in range(3):
            pages = self.pages("/pulls?state=open&", "open pull requests")
            rows = [row for page in pages for row in page]
            now = {row.get("number") for row in rows}
            if now == before or (len(pages) < 2 and len(rows) < PAGE):
                return rows
            before = now
        raise Problem("the list of open pull requests changed at each of three readings")

    def open_pulls(self):
        """{branch: pull request} of the open pull requests from a branch of THIS repository's automation into main. The branches
        `relay-agent/` are the automation's own, so whoever opened the pull request, it is brought up to date; one into another
        branch is somebody else's and stays as it is."""
        found = {}
        for row in self.all_open():
            head, base = row.get("head") or {}, row.get("base") or {}
            if head.get("repo_id") == base.get("repo_id") and base.get("ref") == "main" and BRANCH.fullmatch(head.get("ref") or ""):
                found[head["ref"]] = row
        return found

    def says_checked(self, commit):
        """Whether COMMIT carries the status that `propose` posts."""
        return any(row.get("context") == CHECK_CONTEXT for row in self.rows(f"/commits/{commit}/statuses?", "commit statuses"))

    def label_ids(self, names):
        """The ids of the repository's labels NAMES, made if they are not there: a repository built from nothing has
        none, and a pull request that must be held may not wait for somebody to add one."""
        found = {row.get("name"): row.get("id") for row in self.rows("/labels?", "labels")}
        for name in names:
            if not isinstance(found.get(name), int):
                made = self.call("POST", "/labels", {"name": name, "color": "#b60205",
                                                     "description": "No automation merges this pull request"})
                if not isinstance(made, dict) or not isinstance(made.get("id"), int):
                    raise Problem(f"the forge made no label {name}")
                found[name] = made["id"]
        return [found[name] for name in names]


def has_labels(pull, labels):
    """Whether the forge's answer PULL carries every one of LABELS."""
    held = {row.get("name") for row in (pull or {}).get("labels") or [] if isinstance(row, dict)}
    return set(labels) <= held


def git(root, *args, ok=(0,)):
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=300,
                              encoding="utf-8", errors="replace", check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Problem(f"git {args[0]} did not run: {type(error).__name__}") from None
    if done.returncode not in ok:
        raise Problem(f"git {args[0]} failed with exit {done.returncode}")
    return done.stdout.strip()


def check_branch(branch):
    if not BRANCH.fullmatch(branch):
        raise Problem(f"{branch!r} is not a branch of this automation (relay-agent/<name>)")


def still_stands(root, proposed, tree, main, message):
    """Is PROPOSED, the head of the branch, still the proposal of TREE on MAIN with this commit MESSAGE? The rule is above."""
    parents = git(root, "log", "-1", "--format=%P", proposed).split()
    if len(parents) != 1 or git(root, "log", "-1", "--format=%B", proposed) != message:
        return False
    if git(root, "merge-base", parents[0], main, ok=(0, 1)) != parents[0]:
        return False
    # Modes, blobs before and after, and paths: an equal blob before says that main did not touch the file.
    before, now = (git(root, "diff-tree", "-r", "--no-renames", "--full-index", *pair)
                   for pair in ((parents[0], proposed), (main, tree)))
    return before == now


def propose(forge, root, branch, title, body, paths, push=None, labels=(), about=""):
    """-> 'opened', 'updated' or 'unchanged'. The working tree holds the change; HEAD is a commit of main. LABELS are
    on the pull request from its first moment: a label that says "no automatic merge" may not arrive after one. ABOUT is
    what the reader decides on and the diff does not show (the text of a plan): with another one it is another proposal."""
    check_branch(branch)
    # Asked for before anything is pushed, and only when they are needed: a fault there says nothing about a pull request that
    # is open with its labels.
    label_ids = [] if has_labels(forge.open_pulls().get(branch) if labels else None, labels) else forge.label_ids(labels)
    if len(body.encode("utf-8")) > MAX_BODY:
        raise Problem("the pull request's text is too long to be read in one piece: not proposed")
    git(root, "add", "--", *paths)
    tree, parent = git(root, "write-tree"), git(root, "rev-parse", "HEAD")
    if tree == git(root, "rev-parse", "HEAD^{tree}"):
        raise Problem("nothing to propose: the named paths equal main")
    message = title.strip() + (f"\n\nAbout: sha256 {hashlib.sha256(about.encode('utf-8')).hexdigest()}" if about else "")
    remote = git(root, "ls-remote", "origin", f"refs/heads/{branch}").split()
    same = False
    if remote:
        git(root, "fetch", "--quiet", "--no-tags", "origin", remote[0])
        same = still_stands(root, remote[0], tree, parent, message)
    head = remote[0] if same else None
    if not same:
        head = git(root, "-c", f"user.name={AUTHOR[0]}", "-c", f"user.email={AUTHOR[1]}", "commit-tree", tree, "-p",
                   parent, "-m", message)
        lease = f"--force-with-lease=refs/heads/{branch}:{remote[0] if remote else ''}"
        (push or git)(root, "push", "--quiet", lease, "origin", f"{head}:refs/heads/{branch}")
    pull = forge.open_pulls().get(branch)
    if not label_ids and not has_labels(pull, labels):
        label_ids = forge.label_ids(labels)  # it was open with them at the first look
    if pull is None:
        opened = {"base": "main", "head": branch, "title": title, "body": body}
        if label_ids:
            opened["labels"] = label_ids
        pull = forge.call("POST", "/pulls", opened)
        done = "opened"
        if not has_labels(pull, labels):
            # The forge took the pull request and not the label: it must not stand like that.
            withdraw(forge, root, branch, "Closed by the automation: the forge did not set its labels.", push)
            raise Problem(f"the forge opened the pull request of {branch} without {', '.join(labels)}: closed again")
    elif not has_labels(pull, labels):
        # The forge answers with all the labels that the pull request has then.
        if not has_labels({"labels": forge.call("POST", f"/issues/{int(pull['number'])}/labels", {"labels": label_ids})}, labels):
            withdraw(forge, root, branch, "Closed by the automation: the forge did not set its labels.", push)
            raise Problem(f"the forge left the pull request of {branch} without {', '.join(labels)}: closed")
        forge.call("PATCH", f"/pulls/{int(pull['number'])}", {"title": title, "body": body})
        done = "updated"
    elif same and pull.get("title") == title and (pull.get("body") or "") == body:
        done = "unchanged"  # and so is its status, unless that was lost when it was opened
    else:
        forge.call("PATCH", f"/pulls/{int(pull['number'])}", {"title": title, "body": body})
        done = "updated"
    try:
        if done == "unchanged" and forge.says_checked(head):
            return done
        forge.call("POST", f"/statuses/{head}", {"state": "success", "context": CHECK_CONTEXT,
                                                 "description": "see the workflow run that opened this pull request"})
    except Problem as error:
        raise NotMarked(f"{done}, and its commit has no status: {error}") from None
    return done


def withdraw(forge, root, branch, reason, push=None):
    """Close the pull request of BRANCH, saying why, and delete the branch. True when there was one. Each step is tried whatever
    the forge answers to the one before, and the first refusal is raised at the end: closed without a word is better than open,
    and one that stays open, or that the forge does not name, has no branch left to merge. The branch goes only while its head is
    the one that was there before anything was closed."""
    check_branch(branch)
    refused, remote, pull = None, [], None
    try:
        remote = git(root, "ls-remote", "origin", f"refs/heads/{branch}").split()
    except Problem as error:  # what was there is not known, so the branch stays
        refused = error
    try:
        pull = forge.open_pulls().get(branch)
    except Problem as error:  # whether there is one is not known: its branch goes all the same
        refused = refused or error
    if pull is not None:
        number = int(pull["number"])
        for call in (("PATCH", f"/pulls/{number}", {"state": "closed"}),
                     ("POST", f"/issues/{number}/comments", {"body": reason})):
            try:
                forge.call(*call)
            except Problem as error:
                refused = refused or error
    if remote:
        (push or git)(root, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{remote[0]}", "origin",
                      f":refs/heads/{branch}")
    if refused is not None:
        raise refused
    return pull is not None


def main(argv=None, stdin=None, opener=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("propose", "withdraw"):
        one = sub.add_parser(verb)
        for name in ("--api", "--repo", "--branch"):
            one.add_argument(name, required=True)
        if verb == "propose":
            one.add_argument("--title", required=True)
            one.add_argument("--body-file", required=True)
            one.add_argument("--label", action="append", default=[], help="is on the pull request while that is open")
            one.add_argument("paths", nargs="+")
        else:
            one.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        forge = Forge(args.api, args.repo, (stdin or sys.stdin).readline().rstrip("\r\n"), opener)
        if args.command == "propose":
            body = pathlib.Path(args.body_file).read_text(encoding="utf-8")
            try:
                done = propose(forge, root, args.branch, args.title, body, args.paths, labels=args.label)
            except Problem as error:
                if not args.label or isinstance(error, NotMarked):
                    raise
                # What could not be brought up to date is closed: `carry_out` of relay_agent_plan_review.py does so, too.
                # Only a status that was not written leaves it open.
                print(f"relay_agent_forge: {args.branch}: not brought up to date: {error}", file=sys.stderr)
                closed = withdraw(forge, root, args.branch, "Closed by the automation: it could not be brought up to date with its label. "
                                                            "It opens again when that works.")
                print(f"relay_agent_forge: {args.branch}: {'closed' if closed else 'no open pull request'}", file=sys.stderr)
                return 1
            print(f"relay_agent_forge: {args.branch}: {done}")
        else:
            print(f"relay_agent_forge: {args.branch}: "
                  + ("closed" if withdraw(forge, root, args.branch, args.reason) else "no open pull request"))
    except (Problem, OSError) as error:
        print(f"relay_agent_forge: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
