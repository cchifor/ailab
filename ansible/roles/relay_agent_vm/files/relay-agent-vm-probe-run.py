#!/usr/bin/python3
"""Run the release's parity probe in a Relay agent VM, when asked. Installed as /usr/local/sbin/relay-agent-vm-probe-run.

  relay-agent-vm-probe-run take   --dir DIR --group GROUP --program FILE [--settle-seconds N]     (root)
  relay-agent-vm-probe-run probe  --dir DIR --node NODE       (the agent user)
  relay-agent-vm-probe-run record --dir DIR                   (root)

The three steps of relay-agent-vm-probe.service, which relay-agent-vm-probe.path starts when
DIR/request/request.json appears. The other side is the probe Job of the cluster
(kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, `run_probe`): it writes the request through the guest agent's file write and
reads the verdict back through its file read. Nothing here listens, connects or reads a credential.

THE PROBE IS NOT DELIVERED. It is a file of the relay release the image is built from (FILE), and nothing in the guest
starts it by itself. The Job names the sha256 its repository pins, and a file with another one is not run.

What the Job writes into DIR/request (root only), in this order:

  config.json              the probe's own configuration
  request.json             {"version": 2, "run_id", "mode", "only", "probe_sha256", "config_sha256"},
                           written LAST: it is the file the path unit watches

What this writes into DIR/result (root only, mode 0600; the guest agent reads as root):

  <run_id>.json            {"version": 2, "run_id", "state": "done", "exit_code", "report"}
                           or {"version": 2, "run_id", "state": "failed", "reason"} when the probe did not run
  <run_id>.exit-<word>/    an empty directory, made after it: <word> is the exit code, or `failed`. For a Job that may
                           write a file here and read none: a write into a directory that is there is taken.

`report` is the object the probe prints with --json, or null when it printed none. `exit_code` is the probe's
own (0 passed, 1 a row failed, 2 a row could not run, 3 wrong usage; from 10 on an answer about the disk). The Job
takes exit code 0 as a pass, so a
0 WITHOUT a readable report is recorded as `failed` (`report_missing`): no verdict without its evidence. A run
id is recorded once: a request for a run that already has a result starts nothing and changes nothing, but makes the
result's directory when that one is missing.

Every byte read here is data from somebody else, the request too: names and words are matched whole, sizes and
nesting are bounded, links are refused, and nothing read becomes an argument that was not checked.

  take    reads request.json (it may still be arriving: the path unit fires when the file is created), removes
          it, checks every field and both hashes, and stages what it hashed of the probe, its configuration
          and the run's words in DIR/work, readable by GROUP and writable by root only. Then it empties
          DIR/request. A request it refuses is recorded as `failed` when its run id is usable, and the step
          ends with status 1, so the probe is not started.
  probe   runs NODE DIR/work/probe.mjs --mode M --config DIR/work/config.json --json [--only a,b] as the
          user the unit names, keeps at most 1 MiB of what it prints in DIR/out/report.json and writes the
          exit status to DIR/out/outcome.json. What the probe writes to standard error goes to the journal.
  record  reads DIR/out (written by the agent user: taken as data, never followed as a link), writes the
          result, and empties DIR/work and DIR/out. With nothing staged it does nothing.

Every step prints one line of its own words to standard error and never a file's content.
Exit status: 0 the step is done (also when there was nothing to do); 1 refused or failed; 2 wrong usage.
Python 3 standard library only.
"""
import argparse
import grp
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

VERSION = 2
# The Job's own pattern for a run id (kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, RUN_ID). It becomes a file name here.
RUN_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
ROW_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
REASON = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
REQUEST_KEYS = {"version", "run_id", "mode", "only", "probe_sha256", "config_sha256"}
# `disk` is the disk step of the R1 gate (relay's operator CLI, `gate disk`): the probe writes one file on the workspace's
# disk, or compares it. Its answer is the exit code alone, from 10 on.
MODES = ("baseline", "agent", "disk")
# The guest agent's file write carries at most 46080 bytes (61440 characters of base64).
MAX_CONFIG_BYTES = 46080
MAX_PROBE_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 16384
MAX_ONLY = 64
MAX_REPORT_BYTES = 1024 * 1024
# A result repeats the report in json's own spelling, which is longer: six characters for a letter of two bytes, for one.
MAX_RESULT_BYTES = 8 * MAX_REPORT_BYTES
MAX_OUTCOME_BYTES = 256
# Deeper than any report of the probe. Without a bound a text of brackets ends json's own recursion here or in
# the Job, and the run would end with no verdict at all.
MAX_DEPTH = 32
# How long `take` waits for a request.json that exists but is not whole yet.
SETTLE_SECONDS = 30.0
SETTLE_POLL_SECONDS = 0.2
# The service manager's word for how the unit ended ($SERVICE_RESULT), as a reason of ours.
UNIT_ENDED = {"timeout": "probe_timeout", "oom-kill": "probe_out_of_memory"}


class Refused(Exception):
    """A request, or a file of it, that is not what the contract says. The reason is one word."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def say(step, word, run_id=None):
    print("relay-agent-vm-probe-run: %s: %s%s" % (step, word, " (run %s)" % run_id if run_id else ""),
          file=sys.stderr, flush=True)


def read_file(path, limit, reason):
    """The bytes of a regular file of at most `limit` bytes. A link, a directory or a longer file is refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise Refused(reason) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(reason)
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > limit:
            raise Refused(reason + "_too_large")
        return b"".join(chunks)
    finally:
        os.close(fd)


def json_object(data):
    """The JSON object in `data`, or None: not UTF-8, not JSON, not an object, or nested deeper than MAX_DEPTH."""
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    level = [value]
    for _ in range(MAX_DEPTH):
        level = [inner for item in level if isinstance(item, (dict, list))
                 for inner in (item.values() if isinstance(item, dict) else item)]
        if not level:
            return value
    return None


def write_new(path, data, mode, gid=None):
    """A new file, never through a link, with its mode (and group) set before its content is there."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if gid is not None and os.geteuid() == 0:
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def empty(directory):
    """Removes what is in a directory and keeps the directory. A link is removed, never followed."""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        path = os.path.join(directory, name)
        try:
            if stat.S_ISDIR(os.lstat(path).st_mode):
                shutil.rmtree(path)
            else:
                os.unlink(path)
        except (OSError, RecursionError):
            pass


def own_directory(path):
    """True when `path` is a directory of the user this step runs as that nobody else may write to."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022


def write_result(result_dir, document):
    """Whole or not at all: the Job polls this path, so the file appears by a rename."""
    name = document["run_id"] + ".json"
    final, partial = os.path.join(result_dir, name), os.path.join(result_dir, "." + name + ".partial")
    try:
        os.unlink(partial)
    except OSError:
        pass
    write_new(partial, (json.dumps(document, sort_keys=True) + "\n").encode("utf-8"), 0o600)
    os.rename(partial, final)
    mark(result_dir, document["run_id"], document)


def mark(result_dir, run_id, document):
    """The empty directory that says how the run ended to a Job that may read no file."""
    try:
        os.mkdir(os.path.join(result_dir, "%s.exit-%s" % (run_id, document.get("exit_code", "failed"))), 0o700)
    except FileExistsError:
        pass


def recorded(result_dir, run_id):
    """Whether the run has its result. A step that ended between the result and its directory left the run without the
    second, which is all that the gate can see: it is made now, from the result."""
    final = os.path.join(result_dir, run_id + ".json")
    if not os.path.lexists(final):
        return False
    try:
        mark(result_dir, run_id, json.loads(read_file(final, MAX_RESULT_BYTES, "result")))
    except (Refused, ValueError):
        pass  # not what write_result makes: nothing is concluded from it
    return True


def failed(result_dir, run_id, reason):
    write_result(result_dir, {"version": VERSION, "run_id": run_id, "state": "failed", "reason": reason})


def settled_request(path, seconds):
    """request.json as an object. The path unit fires when the file is created, which is before the guest
    agent has written into it, so a text that does not parse yet is read again for a while."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            value = json_object(read_file(path, MAX_REQUEST_BYTES, "request"))
            if value is not None:
                return value
        except Refused as error:
            if error.reason == "request_too_large":
                raise
        if time.monotonic() >= deadline:
            raise Refused("request_unreadable")
        time.sleep(SETTLE_POLL_SECONDS)


def checked_request(request):
    """The request's fields, each checked. Raises Refused; the run id is checked by the caller first."""
    if set(request) != REQUEST_KEYS:
        raise Refused("request_keys")
    if request["version"] != VERSION or isinstance(request["version"], bool):
        raise Refused("request_version")
    if request["mode"] not in MODES:
        raise Refused("request_mode")
    only = request["only"]
    if not isinstance(only, list) or len(only) > MAX_ONLY:
        raise Refused("request_only")
    if any(not isinstance(row, str) or not ROW_ID.fullmatch(row) for row in only):
        raise Refused("request_only")
    for key in ("probe_sha256", "config_sha256"):
        if not isinstance(request[key], str) or not SHA256.fullmatch(request[key]):
            raise Refused("request_" + key)
    return request


def take(args):
    request_dir, result_dir = os.path.join(args.dir, "request"), os.path.join(args.dir, "result")
    work, out = os.path.join(args.dir, "work"), os.path.join(args.dir, "out")
    for directory in (request_dir, result_dir):
        if not own_directory(directory):
            say("take", "directory_not_private")
            return 1
    try:
        gid = grp.getgrnam(args.group).gr_gid
    except KeyError:
        empty(request_dir)  # while request.json exists the path unit starts this service again
        say("take", "group_unknown")
        return 1
    empty(work)
    empty(out)
    request_file = os.path.join(request_dir, "request.json")
    run_id = None
    try:
        try:
            request = settled_request(request_file, args.settle_seconds)
        finally:
            # Whatever it held: while the file exists the path unit starts this service again.
            try:
                os.unlink(request_file)
            except OSError:
                pass
        if not isinstance(request.get("run_id"), str) or not RUN_ID.fullmatch(request["run_id"]):
            raise Refused("request_run_id")
        run_id = request["run_id"]
        if recorded(result_dir, run_id):
            say("take", "already_recorded", run_id)
            return 0
        checked_request(request)
        probe = read_file(args.program, MAX_PROBE_BYTES, "probe")
        if hashlib.sha256(probe).hexdigest() != request["probe_sha256"]:
            raise Refused("probe_sha256_mismatch")
        config = read_file(os.path.join(request_dir, "config.json"), MAX_CONFIG_BYTES, "config")
        if hashlib.sha256(config).hexdigest() != request["config_sha256"]:
            raise Refused("config_sha256_mismatch")
        if json_object(config) is None:
            raise Refused("config_not_an_object")
        staged = {"version": VERSION, "run_id": run_id, "mode": request["mode"], "only": request["only"]}
        write_new(os.path.join(work, "probe.mjs"), probe, 0o640, gid)
        write_new(os.path.join(work, "config.json"), config, 0o640, gid)
        # Last: `probe` and `record` act only when this file is there.
        write_new(os.path.join(work, "run.json"), (json.dumps(staged, sort_keys=True) + "\n").encode("utf-8"), 0o640, gid)
    except Refused as error:
        empty(work)
        if run_id is not None:
            failed(result_dir, run_id, error.reason)
        say("take", error.reason, run_id)
        return 1
    finally:
        empty(request_dir)
    say("take", "staged", run_id)
    return 0


def staged_run(work):
    """What `take` staged, or None. Root wrote it; the agent user cannot change it."""
    try:
        run = json_object(read_file(os.path.join(work, "run.json"), MAX_REQUEST_BYTES, "run"))
    except Refused:
        return None
    if run is None or not isinstance(run.get("run_id"), str) or not RUN_ID.fullmatch(run["run_id"]):
        return None
    return run


def probe(args):
    work, out = os.path.join(args.dir, "work"), os.path.join(args.dir, "out")
    run = staged_run(work)
    if run is None:
        say("probe", "nothing_staged")
        return 0
    argv = [args.node, os.path.join(work, "probe.mjs"), "--mode", run["mode"],
            "--config", os.path.join(work, "config.json"), "--json"]
    if run["only"]:
        argv += ["--only", ",".join(run["only"])]
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    except OSError:
        write_new(os.path.join(out, "outcome.json"), b'{"reason": "probe_not_started"}\n', 0o600)
        say("probe", "probe_not_started", run["run_id"])
        return 1
    # At most one byte more than the bound is kept: DIR is in memory.
    report = child.stdout.read(MAX_REPORT_BYTES + 1)
    if len(report) > MAX_REPORT_BYTES:
        child.kill()
        child.wait()
        write_new(os.path.join(out, "outcome.json"), b'{"reason": "report_too_large"}\n', 0o600)
        say("probe", "report_too_large", run["run_id"])
        return 1
    child.stdout.close()
    code = child.wait()
    write_new(os.path.join(out, "report.json"), report, 0o600)
    write_new(os.path.join(out, "outcome.json"), (json.dumps({"exit_code": code}) + "\n").encode("ascii"), 0o600)
    say("probe", "ran", run["run_id"])
    return 0


def record(args):
    result_dir = os.path.join(args.dir, "result")
    work, out = os.path.join(args.dir, "work"), os.path.join(args.dir, "out")
    run = staged_run(work)
    if run is None:
        return 0
    run_id = run["run_id"]
    try:
        if recorded(result_dir, run_id):
            say("record", "already_recorded", run_id)
            return 0
        try:
            outcome = json_object(read_file(os.path.join(out, "outcome.json"), MAX_OUTCOME_BYTES, "outcome")) or {}
        except Refused:
            outcome = {}
        code, report, reason = outcome.get("exit_code"), None, None
        if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 255:
            reason = outcome.get("reason")
            if not isinstance(reason, str) or not REASON.fullmatch(reason):
                reason = UNIT_ENDED.get(os.environ.get("SERVICE_RESULT"), "probe_did_not_finish")
        else:
            try:
                report = json_object(read_file(os.path.join(out, "report.json"), MAX_REPORT_BYTES, "report"))
            except Refused:
                pass
            if code == 0 and report is None:
                reason = "report_missing"
        if reason is not None:
            failed(result_dir, run_id, reason)
            say("record", reason, run_id)
            return 0
        write_result(result_dir, {"version": VERSION, "run_id": run_id, "state": "done", "exit_code": code,
                                  "report": report})
        say("record", "recorded", run_id)
        return 0
    finally:
        empty(work)
        empty(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run the release's parity probe in a Relay agent VM.")
    ap.add_argument("step", choices=("take", "probe", "record"))
    ap.add_argument("--dir", required=True, help="the probe directory (request, result, work and out below it)")
    ap.add_argument("--group", help="take: the group that may read what is staged")
    ap.add_argument("--program", help="take: the probe, a file of the relay release")
    ap.add_argument("--node", help="probe: the node binary")
    ap.add_argument("--settle-seconds", type=float, default=SETTLE_SECONDS,
                    help="take: how long to wait for a request.json that is not whole yet (default %(default)s)")
    a = ap.parse_args(argv)
    if (a.step == "take" and not (a.group and a.program)) or (a.step == "probe" and not a.node):
        ap.error("take needs --group and --program, and probe needs --node")
    return {"take": take, "probe": probe, "record": record}[a.step](a)


if __name__ == "__main__":
    sys.exit(main())
