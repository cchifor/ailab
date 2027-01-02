#!/usr/bin/env python3
"""reviewer-policy-edit.py write|undo [--execute] | verify - one decided change of the review bots' policy.json.

The policy is private (`main` of chifor/reviewer-coord). This file holds only the change:
  - NEW_PATHS join the paths of cchifor/ailab that need the owner's approval, as the last entries (the role's
    pr_reviewer_owner_approval_paths_by_repo names them too); a file that has one already, in this or another spelling, is refused.
The change before it is live and part of `before`: .gitea/workflows/s2s-phase4.yaml, .gitea/workflows/edge-runtime.yaml and
.gitea/workflows/workbricks-c1-provision.yaml are three of those paths. A reviewed pull request gives this file each new start
and change.
It knows two files: `before`, the one the operator read (BEFORE_BLOB), and `after`, the same with the change. It gets the
first from the forge's git repository, which keeps it, and makes the second itself. While any other policy.json is live, it
refuses to do anything.
  write    before -> after, in one commit; it starts only while main is still BEFORE_COMMIT
  undo     after -> before, byte for byte
  verify   say which of the two is live
`write` and `undo` print every line they add (+) or remove (-). They are a DRY RUN without --execute.
It reads with git in the forge's pod (kubectl, no token). It writes with gitea-owner-op.sh and
owner-ops/reviewer-policy-put.ops: one owner token for the one run, and a PUT that names the blob it replaces, so the
forge refuses it when policy.json has changed since. After it, the live file is read again, whatever the answer was, and that
file decides. After a lost answer or an interrupted run, run the same command again.
To stop it: one Ctrl-C, SIGTERM or SIGHUP. The call that is under way ends first, then the owner token is deleted, and the last
lines say what is live. A closed window may stop nothing, and a hard kill leaves the token.
Other files of main do not hold up `undo` and `verify`, nor does a commit of one between the read and the PUT stop a `write`:
those that differ from BEFORE_COMMIT are named in a note, and nothing here touches them.
Exit: 0 done, or nothing to do (`verify`: `after` is live); 2 refused or stopped, nothing sent; 3 (`verify`) `before` is live;
4 sent or stopped, and the wanted file is not live or could not be read; 5 the owner token may still exist: do what
gitea-owner-op.sh printed.
"""
import argparse
import base64
import copy
import hashlib
import itertools
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
# `before`, as the operator read it: `git rev-parse main`, then `git rev-parse main:policy.json`. The first is the id of the
# COMMIT, the second that of the FILE. They look the same, and neither is accepted in the other's place.
# Read 2027-01-01 after 19:14Z: the file after the change before this one (the three workflows), live since that minute.
BEFORE_COMMIT = "074dbd58037a3805182c36f3446e58e429bb9c69"
BEFORE_BLOB = "81f642756f4580b5b716187647fd694521e2d2fc"
BEFORE_SHA256 = "3b484a79c049c7d87c512c127e31c3a85d53c728131cfe5a61533d8bd8a15715"
# The paths that join, in the order of the role's list, which names them too. One with a / at its end is a whole directory.
LISTS, PATHS_OF = "owner_approval_paths_by_repo", "cchifor/ailab"
NEW_PATHS = [
    "kubernetes/components/relay-vm-sites/",
    "kubernetes/components/relay-fleet-policy/",
    "kubernetes/apps/relay-agent-runtime/",
    "scripts/relay-image-sign-driver.py",
    "kubernetes/apps/infrastructure/monitoring/relay-agent-policy-signer-rules.yaml",
    ".gitea/workflows/relay-agent-relay-release.yaml",
    "scripts/relay-agent-chart-contract.json",
    "scripts/relay_agent_chart_contract.py",
    "scripts/relay_agent_fleet_policy.py",
    "scripts/relay_agent_policy_request.py",
    "scripts/relay_agent_policy_signer.py",
    "scripts/relay_agent_relay_release.py",
    "scripts/relay_agent_runtime.py",
    "scripts/relay_trial_bot.sh",
    "scripts/tests/fixtures/relay-vm-probe-request.json",
    "scripts/tests/test-relay-vm-sites-render.sh",
    "scripts/tests/test_relay_agent_chart_contract.py",
    "scripts/tests/test_relay_agent_fleet_policy.py",
    "scripts/tests/test_relay_agent_iac_way_back.py",
    "scripts/tests/test_relay_agent_recovery.py",
    "scripts/tests/test_relay_agent_policy_request.py",
    "scripts/tests/test_relay_agent_policy_signer.py",
    "scripts/tests/test_relay_agent_relay_release.py",
    "scripts/tests/test_relay_agent_runtime.py",
]
MESSAGE = f"{len(NEW_PATHS)} more paths join the owner's paths of {PATHS_OF}"
REPOSITORY = "/data/git/gitea-repositories/chifor/reviewer-coord.git"  # in the forge's pod
STOPS = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
STOP_BOUND = 400  # seconds: the longest call and the deletion, with every call at the time limit it has in gitea-owner-op.sh


class Refused(Exception):
    pass


def need(ok, why):
    if not ok:
        raise Refused(why)


# -- the change ----------------------------------------------------------------------------------------------
def plain(path):
    """One spelling for all of a path: lower case, no white space or / at its ends, no ./ and no doubled / in it."""
    return posixpath.normpath(path.strip()).strip("/").lower()


def paths_join(policy):
    lists = policy[LISTS]
    need(isinstance(lists, dict) and lists, f"{LISTS} does not name repositories")
    paths = lists[PATHS_OF]
    need(isinstance(paths, list) and all(isinstance(p, str) for p in paths), f"the entry of {PATHS_OF} is not a list of paths")
    # Only an exact entry counts as there. Another spelling is refused, neither taken as done nor added beside: such a file is
    # not the one this change was decided on, and a person looks at it.
    variants = [p for p in paths if p not in NEW_PATHS and plain(p) in {plain(new) for new in NEW_PATHS}]
    need(not variants, f"the list of {PATHS_OF} holds {json.dumps(variants)}, another spelling: decide that file by hand")
    there = [new for new in NEW_PATHS if new in paths]
    need(there != NEW_PATHS, f"all {len(NEW_PATHS)} paths are in the list of {PATHS_OF} already: there is nothing to change")
    need(not there, f"the list of {PATHS_OF} has {', '.join(there)} already, and not the rest: decide that file by hand")
    paths.extend(NEW_PATHS)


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
        paths_join(new)
    except KeyError as e:
        raise Refused(f"the file has no {e}") from e
    # `epoch` above all: another value stops both reviewers until each is restarted. `v` and the rest stay as well.
    allowed = {LISTS}
    other = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)} - allowed
    need(not other, f"the change would also touch {', '.join(sorted(other))}")
    # The one key that may change holds the lists of all repositories: one of them gets the new entries, at its end.
    need(isinstance(new.get(LISTS), dict) and new[LISTS], f"{LISTS} would not name repositories any more")
    was, now = dict(old[LISTS]), dict(new[LISTS])
    wanted, got = [*was.pop(PATHS_OF), *NEW_PATHS], now.pop(PATHS_OF, None)
    need(now == was, "the change would also touch the list of another repository")
    need(got == wanted, f"the list of {PATHS_OF} would not be the former one with the {len(NEW_PATHS)} new paths at its end")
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


def forge_git():
    """git in the forge's own copy of the repository: a function that takes its arguments and returns its output."""
    pods = kubectl("get", "pod", "-l", "app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea",
                   "--field-selector=status.phase=Running", "-o", "name").decode().split()
    need(pods, "no running pod of the forge")

    return lambda *args: kubectl("exec", pods[0].split("/")[-1], "-c", "gitea", "--", "git", "-C", REPOSITORY, *args)


def commit_of(git, name):
    return git("rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()


def entries(git, commit):
    """{path: mode, type and id} of every file of the commit, those in directories too."""
    rows = [row.split("\t", 1) for row in git("ls-tree", "-r", "-z", commit).decode().split("\0") if row]
    return {name: meta for meta, name in rows}


def known_files(git, live=b""):
    """The two files this tool knows: {"before": ..., "after": ...}."""
    try:
        before = git("cat-file", "blob", BEFORE_BLOB)
    except Refused as e:
        raise Refused(f"the forge gives no file with the blob id {BEFORE_BLOB}: {e}. Live: {identity(live)}") from e
    need(hashlib.sha256(before).hexdigest() == BEFORE_SHA256, f"{BEFORE_BLOB} is another file: {identity(before)}")
    return {"before": before, "after": changed(before)}


def read_forge():
    """(the commit main is at, the live file, the two files this tool knows, a note on the other files of main)"""
    git = forge_git()
    main = commit_of(git, "refs/heads/main")
    live = git("cat-file", "blob", f"{main}:policy.json")
    files = known_files(git, live)
    then, now = entries(git, commit_of(git, BEFORE_COMMIT)), entries(git, main)
    need(then.get("policy.json") == f"100644 blob {BEFORE_BLOB}", f"{BEFORE_COMMIT} does not hold {BEFORE_BLOB}")
    other = sorted(name for name in then.keys() | now.keys() if then.get(name) != now.get(name) and name != "policy.json")
    note = f"\nnote: other files of main differ from {BEFORE_COMMIT}, and stay as they are: {', '.join(other)}" if other else ""
    return main, live, files, note


def name_of(live, files):
    for name, raw in files.items():
        if raw == live:
            return name
    raise Refused(f"another policy.json is live, neither the one before nor the one after this change: {identity(live)}")


class Run:
    """One run of gitea-owner-op.sh: whether it was started to send something, what it printed, its exit code, and the signal
    that stopped it."""
    began, printed, code, stopped = False, "", None, None

    def why_not(self):
        """Why the wanted file is not live. The STOP line names the call whose answer was not the expected one."""
        call = re.search(r"STOP: \d+/\d+ (\S+) (\S+) -> HTTP (\d+)", self.printed)
        if call and call[1] == "GET":
            return (f"No PUT was sent, because a proof did not answer 404: GET {call[2]} answered {call[3]}. 204 means that dsh is "
                    "still a collaborator there: run owner-ops/dsh-collaborator-remove.ops, then this command again.")
        if call and call[3].startswith("4"):
            return f"The forge refused the PUT (HTTP {call[3]}). The STOP line above has its reason."
        # The script prints a line after each call that was answered as expected, and the PUT comes after the last proof.
        proofs = re.findall(r"^\[\S+\] (\d+)/(\d+) GET \S+ -> HTTP \d+", self.printed, re.M)
        if not any(int(done) + 1 == int(calls) for done, calls in proofs):
            return "No PUT was sent: " + (f"{self.stopped} stopped the run before it." if self.stopped else
                                          "gitea-owner-op.sh stopped before it. The lines above say why.")
        return ("The answer to the PUT was lost or the run was cut off, and the forge may still be at work: run `verify` in a "
                "minute, then this command again.")


def operate(name, body, execute, *variables, run=None):
    """Run the reviewed operation owner-ops/NAME.ops with BODY as its request NAME.json, in a private directory; return the
    exit code of gitea-owner-op.sh. Its lines go on to our output as they come, and RUN keeps them."""
    run = run or Run()
    # `temp` is the script's own TMPDIR: a signal that comes before its traps would leave the directory it has made. After
    # too_long() it may still be at work there, so what cannot be removed is no error. In `out` it is one.
    with tempfile.TemporaryDirectory(prefix="reviewer-policy-") as out, \
            tempfile.TemporaryDirectory(prefix="reviewer-policy-script-", ignore_cleanup_errors=True) as temp:
        ops = shutil.copy(os.path.join(HERE, "owner-ops", f"{name}.ops"), out)
        with open(os.path.join(out, f"{name}.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(body, f)
        script, waiting, turn = None, [], itertools.count()

        def pass_on():
            if script and waiting and os.name == "posix":  # elsewhere a console gives Ctrl-C to the script itself
                signal.alarm(STOP_BOUND)
                waiting.clear()
                script.send_signal(signal.SIGTERM)  # for SIGINT too, which bash can drop: it expects that its child ends of it

        def stop(number, _):
            if next(turn) == 0:
                run.stopped = signal.Signals(number).name
                waiting.append(number)
                pass_on()
            warn(f"{signal.Signals(number).name}: the run is stopping. The call that is under way ends first, then the owner token "
                 "is deleted.")

        def too_long(*_):
            token = re.search(r"owner token (\S+) minted", run.printed)
            run.code = 5
            raise Refused(f"gitea-owner-op.sh has not ended {STOP_BOUND} seconds after {run.stopped}. The owner token may still "
                          f"exist: its name is {token[1] if token else f'owner-op-{name}-...'}. Delete it (owner-credentials.md).")

        # A signal is for this process alone: the script runs in a session of its own and gets one SIGTERM from here for the
        # first, and nothing for another, which could cut the deletion of its token short. Its children get none: a mint that is
        # cut off may still make its token in the pod. Handlers, never SIG_IGN: the script would inherit that and could not catch it.
        # A dry run has no token, and just ends.
        former = {s: signal.signal(s, stop) for s in (STOPS if execute else [])}
        if former and os.name == "posix":
            former[signal.SIGALRM] = signal.signal(signal.SIGALRM, too_long)
        try:
            script = subprocess.Popen([program("bash"), os.path.join(HERE, "gitea-owner-op.sh").replace("\\", "/"),
                                       ops.replace("\\", "/"), *(f"--var={v}" for v in variables),
                                       *(["--execute"] if execute else [])],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      start_new_session=True, env={**os.environ, "TMPDIR": temp.replace("\\", "/")})
            run.began = execute
            pass_on()  # a signal that came before the script was there
            for line in script.stdout:
                run.printed += line.decode(errors="replace")
                try:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                except OSError:  # nobody reads our output any more: the script must still delete its token, so go on
                    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            run.code = script.wait()
        finally:
            if os.name == "posix":
                signal.alarm(0)
            for s, handler in former.items():
                signal.signal(s, handler)
        return run.code


def say(text):
    print(text, flush=True)  # flush: gitea-owner-op.sh writes to the same output


def warn(text):
    """For a signal handler: past Python's buffers, which the signal may have caught at work."""
    try:
        os.write(2, f"{text}\n".encode())
    except OSError:
        pass


def interrupt(number, _):
    for s in STOPS:  # one is enough, and another would cut the last words short
        signal.signal(s, lambda *_: None)
    raise KeyboardInterrupt(signal.Signals(number).name)


def verify():
    main, live, files, note = read_forge()
    name = name_of(live, files)
    say(f"`{name}` is live, main is commit {main}: {identity(live)}\nBoth reviewers must report the digest {reader_digest(live)}{note}")
    return 0 if name == "after" else 3


def change(wanted, execute, run):
    main, live, files, note = read_forge()
    if name_of(live, files) == wanted:
        say(f"`{wanted}` is live already, nothing to do: main is commit {main}, {identity(live)}{note}")
        return 0
    # A second write after an undo is a new decision, with a new start in this file.
    need(wanted == "before" or main == BEFORE_COMMIT, f"main is commit {main}, and no longer {BEFORE_COMMIT}{note}")
    say(f"live: main is commit {main}, {identity(live)}\nnew:  {identity(files[wanted])}\n"
        + "\n".join(difference(live, files[wanted])) + note)
    message = f"policy: {MESSAGE}" if wanted == "after" else f"policy: undo ({MESSAGE})"
    code = operate("reviewer-policy-put", {"branch": "main", "sha": blob_id(live), "message": message,
                                           "content": base64.b64encode(files[wanted]).decode()}, execute, run=run)
    if not execute:
        need(code == 0, "gitea-owner-op.sh does not take the operation")
        say("Nothing was sent. Again with --execute to do it.")
        return 0
    main, live, _, note = read_forge()
    if live != files[wanted]:
        there = "the former file is still there" if live in files.values() else (
            f"another policy.json is live, neither the one before nor the one after this change: {identity(live)}")
        say(f"NOT LIVE: {there}. {run.why_not()}{note}")
        return 5 if code == 5 else 4
    late = f"\n{run.stopped} came too late: the PUT had begun." if run.stopped else ""
    say(f"LIVE: `{wanted}`. Both reviewers must report the digest {reader_digest(files[wanted])}\n"
        f"main is now commit {main}, and policy.json there is blob {blob_id(live)}{note}{late}")
    return 5 if code == 5 else 0


def main():
    run = Run()
    try:
        for s in STOPS:  # before anything else: process 1 of a container is not stopped by a signal without a handler
            signal.signal(s, interrupt)
        ap = argparse.ArgumentParser(description="One decided change of the review bots' policy.json.")
        sub = ap.add_subparsers(dest="command", required=True)
        for name in ("write", "undo"):
            sub.add_parser(name).add_argument("--execute", action="store_true")
        sub.add_parser("verify")
        args = ap.parse_args()
        if args.command == "verify":
            return verify()
        return change({"write": "after", "undo": "before"}[args.command], args.execute, run)
    except (Exception, KeyboardInterrupt) as e:
        if run.began:  # from here on, "nothing was sent" would be wrong, whatever went wrong
            print(f"NOT KNOWN whether the new file is live: {str(e) or type(e).__name__}\nRun `verify` before anything else.",
                  file=sys.stderr)
            return 5 if run.code == 5 else 4
        if isinstance(e, KeyboardInterrupt):
            print(f"stopped ({e}), nothing was sent", file=sys.stderr)
            return 2
        if not isinstance(e, (Refused, OSError, ValueError)):
            raise
        print(f"refused, nothing was sent: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
