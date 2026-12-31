#!/usr/bin/env python3
"""Runs the owner bootstrap of the Relay agent VM automation on ONE Proxmox host, from a commit of main, and nothing else.

    relay_agent_host_run.py archive --commit <40 hex>
    relay_agent_host_run.py run --host 192.168.2.4 --approved "<the line>" [--dry-run] host|identity|teardown [--host-only]

IT RUNS IN A CONTAINER and not on the workstation itself: scripts/relay-agent-host-run/compose.yaml has the commands as they are typed,
what the container is lent of the workstation, and what holds it to its places and what does not.

Relay VM-per-agent provider, relay issue 1051. Runbook: docs/runbooks/relay-agent-bootstrap.md, "From another machine".

ONLY A COMMIT OF MAIN. Both commands fetch main from the public mirror that Flux and the hosts read (MAIN), and refuse a commit that
main itself was never at: also one from the middle of a branch that was merged. They refuse as well when this program, its host
keys or its containers are not those of that commit (OWN), and when anything else lies beside them in relay-agent-host-run/.

`archive` builds the tree of the commit as one tar archive and prints ONE LINE that names the commit and the archive's SHA-256.
The archive is the same bytes on every machine, whatever its git is set to. Whoever approves the run puts that line into their
comment. `run` takes the line from the comment, builds the archive again, and refuses when it is another one. The host gets
the archive on standard input, behind the few lines that receive it (REMOTE), compares the SHA-256 itself, and unpacks and runs
nothing of it before that.

WHAT IT CAN RUN is scripts/relay-agent-owner-bootstrap.sh of that commit, with the arguments above. No option takes a command.

WHERE IT CONNECTS: to github.com, port 443, and to port 22 of the host that --host names. Every address comes from
scripts/relay-agent-host-run/places.py, which refuses any other place and writes each connection down, a refused one too. git and ssh
get that one address, no proxy, no redirect, no settings of anybody else, and nothing of the environment but PATH.

HOW IT CONNECTS TO THE HOST: OpenSSH, as root, with one ed25519 key. The host keys are those of
scripts/relay_agent_host_run.known_hosts and no others: no other file, no settings of the user or of the machine, no first use.
There is no password, no agent, no forwarding, no connection that is already open and no other machine on the way. When a key is
refused, on either side, it ends: there is no second way.

THE TOKEN: the script on the host needs a ten-minute token of the ServiceAccount that goes with the subcommand (`host`:
relay-agent-release-key-read; `identity`: relay-agent-iac-bootstrap). THIS PROGRAM HAS NO LOGIN TO THE CLUSTER AND CANNOT MAKE ONE. It
asks cluster_token.py in the container beside it, which has that login and not the key to the hosts, and only when everything is
checked. It says whose token came and until when, never the token, and hands it to the host on standard input: in no argument, no
variable that is exported, and no file.
    `identity` also needs a forge token that reads the merge rule of main. forge_token.py makes one in a third container, for the length of
the run, and deletes it when the run is over, also when this program was cut off. With APPROVED at False there, `identity` is refused, and
only its --dry-run works, which needs no token.
    ONE RUN AT A TIME has the containers beside it. A second one on this computer is refused at once and tells them nothing (only_run).
All runs of a day are started from one checkout, with the same AILAB_MAIN: from another one Docker Compose replaces the containers
beside the first run, and that is before this program can refuse anything. The forge token of the first run is deleted then, and no second
one is made.

THE ORDER IS NOT CHECKED HERE. `host` goes to ai-node3 first, and to ai-node1 and then ai-node2 only while etcd has all three
members healthy and the cluster is quorate (the runbook, step 3). `host` ends with the output of `pvecm status`, its dry run too, and
with what the edge answers that host. That is for the person who runs this: they read the quorum, and etcd, before each of the two, and
put both into the comment of the approval. Neither this program nor the script decides anything by them, and the exit is the same when
they cannot be read.

THE END. After 1700 seconds the host tells the script to stop. The step it is at ends by itself, then the script cleans up; it has
two minutes for that. When the step needs longer, only the shell around the script is gone after them: the script goes on in the same
way, and the exit is 137. This program gives up after 1900 seconds. A connection that breaks does not stop the run on the host: it
goes on to its end, and writes what it says to /var/log/relay-agent-bootstrap.log as well. A second run is refused while one is there.
The unpacked tree is removed at the end. Only a run that did not end within the two minutes leaves it; it holds no secret.

Exit: that of the bootstrap script (0 done, 1 a difference, 2 refused and nothing changed, 3 failed part-way, 4 teardown left something
behind on purpose); 2 also for every refusal here; 5 when the forge token of `identity` is not proven gone, or nobody knows whether there
was one, and when a run was sent to the host and came to its end, a line of the output says what it ended with; 6 when an error came that
this program does not know: the output names its kind and where it was, and when a line `log in to the host` stands above, the run may be
at work there; 124 when the time was up, also when the script was only showing the quorum and the edge by then: the last line `exit` of the
log on the host says whether the work was done, but the log is that of all runs, so look at the time of that line: one from before this run
belongs to an earlier run, and then this run is typed again; 137 when the time was up and the step at work took longer than the two
minutes; 255 when ssh did not connect, or lost the connection. What fails in the container before this program starts ends with 2 as well
(enter.sh). When Docker itself cannot start a container, `docker compose run` ends with 1, and says why in words of its own.
"""
import argparse
import base64
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.append(str(HERE / "relay-agent-host-run"))  # behind Python's own library: no file there stands for a module of that
try:
    import places
    from places import Refused
except (Exception, SystemExit) as unread:  # an end of 1, Python's or the file's own, would be the bootstrap script's word for a difference
    print(f"REFUSED: places.py beside this program cannot be used: {type(unread).__name__}. Nothing was sent to a host", file=sys.stderr)
    raise SystemExit(2) from None

REPO = pathlib.Path(__file__).resolve().parents[1]
KNOWN_HOSTS = pathlib.Path(__file__).resolve().with_name("relay_agent_host_run.known_hosts")
# This program, whom it trusts, and the containers of the run: below scripts/.
OWN = ("relay_agent_host_run.py", "relay_agent_host_run.known_hosts", "relay-agent-host-run/cluster_token.py",
       "relay-agent-host-run/compose.yaml", "relay-agent-host-run/enter.sh", "relay-agent-host-run/forge_token.py",
       "relay-agent-host-run/passwd", "relay-agent-host-run/places.py")
FETCHED = "refs/relay-agent-host-run/main"
KEY, USER = pathlib.Path("~/.ssh/id_ed25519"), "root"
REMOTE_S, GRACE_S, LOCAL_S = 1700, 120, 1900
# Shared with cluster_token.py and with forge_token.py: their docstrings say who writes what.
ASK, ASK_FORGE, LOGIN = pathlib.Path("/ask"), pathlib.Path("/ask-forge"), pathlib.Path("/login")
AT_WORK = "another run is at work on this computer: wait for its end"
LEFT = "what an earlier run told the containers beside this one is still there: try again in two minutes"
AGAIN = "The same line typed again works: the container beside it starts anew"  # one that a killed run left waits only what is left of its time
LOGS = "docker compose -f scripts/relay-agent-host-run/compose.yaml logs"  # what a container beside this one said, also after its end
ANSWER_S, TOKEN_S = 90, 600  # how long it waits for a token, and how long one may be good for
FORGE_S = 330  # how long it waits for the forge's token, and again for the word that it is gone: 300 s and 285 s at the longest (forge_token.py)
MAIN = "https://github.com/cchifor/ailab.git"  # `host_pull.mirror_url` of identity.yaml: what Flux applies comes from there
LINE = "relay-agent-host-run commit {commit} archive-sha256 {digest}"
LINE_RE = re.compile(r"relay-agent-host-run commit ([0-9a-f]{40}) archive-sha256 ([0-9a-f]{64})")
ACCOUNT = {"host": "relay-agent-release-key-read", "identity": "relay-agent-iac-bootstrap", "teardown": None}
SERVICE = {"relay-agent-release-key-read": "token", "relay-agent-iac-bootstrap": "token-identity"}  # of compose.yaml, for each account
LOGINS = "relay-agent-bootstrap"  # the namespace of the two accounts, and the audience that a token of theirs is for
CLUSTER_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.([A-Za-z0-9_-]{10,})\.[A-Za-z0-9_-]{10,}")
# What `git init` writes into a new repository, and three that change bytes, which `git` below overrules.
SETTINGS = {"core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates", "core.autocrlf", "core.eol", "tar.umask"}

# What the host runs: `bash -s` reads it from standard input, and not a byte further than the command it is at. So `main` finds the
# archive there, and the bootstrap script the tokens. $1 the archive's size, $2 its SHA-256, then the script's arguments.
REMOTE = r"""main() {
set -euo pipefail
umask 077
size=$1 want=$2
shift 2
log=${RELAY_AGENT_BOOTSTRAP_LOG:-/var/log/relay-agent-bootstrap.log}
# Whatever fails before the script starts is a refusal: 1 would be the script's word for a difference.
refuse() { echo "REFUSED: $*. Nothing was run, nothing was changed" >&2; exit 2; }
exec 9>>"$log" || refuse "the log $log cannot be opened"
if ! flock -n 9; then echo "REFUSED: another run of the bootstrap is on this host. Nothing was changed" >&2; exit 2; fi
dir=$(mktemp -d "$HOME/relay-agent-bootstrap.XXXXXX") || refuse "there is no place for the archive in $HOME"
trap 'rm -rf -- "$dir"' EXIT
script=""
# Only the script is told: the step it is at ends by itself, and then its own cleaning up runs.
stop() { if [ -n "$script" ]; then kill -TERM "$script" 2>/dev/null || :; else exit 143; fi; }
trap stop INT TERM HUP
# A log that cannot be written is said and changes nothing else: the end of the run is that of the script.
note() { echo "== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >>"$log" || echo "the log $log is not complete" >&2; }
head -c "$size" >"$dir/archive.tar" || refuse "the archive could not be written in $HOME"
have=$(sha256sum <"$dir/archive.tar")
have=${have%% *}
if [ "$have" != "$want" ]; then echo "REFUSED: the archive that arrived has SHA-256 $have, not $want. Nothing was unpacked, nothing was run" >&2; exit 2; fi
mkdir "$dir/ailab" && tar -xf "$dir/archive.tar" -C "$dir/ailab" --no-same-owner || refuse "the archive could not be unpacked in $HOME"
rm "$dir/archive.tar"
cd "$dir/ailab"
note "archive $want: relay-agent-owner-bootstrap.sh $*"
# tee outlives the connection and the signals, and cat is there when it has nothing left to write to: the script never writes into
# nothing.
exec 8> >(trap '' INT TERM HUP PIPE; tee -p -a "$log" || { cat >/dev/null; exit 1; })
tee=$!
# In the background, so that a signal is answered at once and not after the script. Its standard input is what is left of this one.
bash scripts/relay-agent-owner-bootstrap.sh "$@" <&0 >&8 2>&1 8>&- &
script=$!
exec 8>&-
# A signal ends a `wait` too, and that one says nothing of the script. So it is asked once more when the script is gone.
while kill -0 "$script" 2>/dev/null; do wait "$script" || :; done
code=0
wait "$script" || code=$?
hole=""
wait "$tee" || hole=" (this log is not complete)"
note "exit $code$hole"
exit "$code"
}
main "$@"
"""


class StillThere(Exception):
    """A forge token that was made for this run, or may have been, and is not proven gone."""


def say(entry):
    """Every connection is a line of the output, so it is in the record of the run."""
    print(places.line(entry), file=sys.stderr, flush=True)


def alone(**more):
    """The environment of git and of ssh: no proxy variable, no agent and no settings of anybody come in through it."""
    return {"PATH": os.environ["PATH"], "HOME": "/nonexistent", **more}


def git(repo, command, *args, options=()):
    """git with no setting of the user or of the machine, and with those of the repository that change bytes overruled."""
    env = alone(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    done = subprocess.run(["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "tar.umask=0022",
                           "-c", "core.attributesFile=", "-c", "credential.helper=", *options, command, *args],
                          capture_output=True, env=env, timeout=300)
    if done.returncode:
        raise Refused(f"git {command}: " + done.stderr.decode(errors="replace").strip())
    return done.stdout


def build(commit, repo=None):
    """The archive of the commit's tree: the same bytes for the same commit, on every machine."""
    repo = repo or REPO
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise Refused("--commit is the full name of a commit: 40 hexadecimal characters")
    try:
        known = git(repo, "rev-parse", "--verify", commit + "^{commit}").decode().strip() == commit
    except Refused:  # the container has nothing but main, as it was fetched just now
        known = False
    if not known:
        raise Refused(f"{commit} is no commit of main, as {MAIN} has it now. One that was merged a moment ago may not be there yet")
    # The one place outside the commit that git still reads for the attributes of a file.
    extra = pathlib.Path(repo, git(repo, "rev-parse", "--git-path", "info/attributes").decode().strip())
    if extra.is_file() and extra.read_text(encoding="utf-8", errors="replace").strip():
        raise Refused(f"{extra} changes what an archive holds: empty it first")
    data = git(repo, "archive", "--format=tar", commit)
    return data, hashlib.sha256(data).hexdigest()


def held_to(address):
    """Options with which git connects to ADDRESS for the name of the mirror, and to nothing else."""
    name, port = places.GITHUB
    return ["-c", "http.proxy=", "-c", "http.followRedirects=false", "-c", f"http.curloptResolve={name}:{port}:{address}",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]


def fetch_main(known):
    """main, as the mirror has it now. It comes first: the repository of the container is empty before."""
    # Some settings of a repository send git elsewhere, whatever the options say: url.*.insteadOf, a remote, a program for the connection.
    names = git(REPO, "config", "--list", "--name-only", "-z").decode(errors="replace").split("\0")
    overruled = {"core.attributesfile", "credential.helper"}  # `git` above sets them, so they are always in this list
    if strange := sorted(set(names) - SETTINGS - overruled - {""}):
        raise Refused(f"the repository of this program has settings that it does not know: {', '.join(strange)}")
    options = held_to(known.connection("read main", *places.GITHUB))
    git(REPO, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", MAIN, f"+refs/heads/main:{FETCHED}",
        options=options)


def of_main(commit, data):
    """The commit is one that main itself was at, and this program is the one of that commit, with what starts it and nothing beside it."""
    if commit not in git(REPO, "rev-list", "--first-parent", FETCHED).decode().split():
        raise Refused(f"{commit} was never the state of main, as {MAIN} has it")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for own in OWN:
            name, here = f"scripts/{own}", HERE / own
            if name not in tar.getnames() or not here.is_file() or tar.extractfile(name).read() != here.read_bytes().replace(b"\r\n", b"\n"):
                raise Refused(f"{name} here is not that of {commit}: run it from a checkout of that commit")
    beside = {f"relay-agent-host-run/{path.name}" for path in (HERE / "relay-agent-host-run").iterdir()}
    if more := sorted(beside - set(OWN)):
        raise Refused(f"{', '.join(f'scripts/{name}' for name in more)} does not belong to this program: delete it, or use a new checkout of {commit}. "
                      "`__pycache__` is what Python leaves there when somebody runs the tests")


def pinned(host):
    """The host has one pinned ed25519 key; a host without one is not connected to."""
    rows = [line.split() for line in KNOWN_HOSTS.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    if any(len(row) != 3 or row[1] != "ssh-ed25519" for row in rows):
        raise Refused(f"{KNOWN_HOSTS.name}: a line is not `<address> ssh-ed25519 <key>`")
    if [row[0] for row in rows].count(host) != 1:
        raise Refused(f"{host} has no pinned key. {KNOWN_HOSTS.name} knows {', '.join(row[0] for row in rows)}")


def key():
    if not KEY.expanduser().is_file():
        raise Refused(f"there is no key {KEY.expanduser()}, and there is no other way to connect")
    return KEY.expanduser().as_posix()


def ssh_command(address, remote):
    """One ssh with every option said here: `-F none` leaves nothing for a settings file to add, no other name and no way around."""
    hosts = f'"{KNOWN_HOSTS.as_posix()}"'
    options = {
        "HostName": address, "AddressFamily": "inet", "CanonicalizeHostname": "no", "ProxyCommand": "none", "ProxyJump": "none",
        "BatchMode": "yes", "IdentitiesOnly": "yes", "IdentityAgent": "none", "PreferredAuthentications": "publickey",
        "PasswordAuthentication": "no", "KbdInteractiveAuthentication": "no", "GSSAPIAuthentication": "no",
        "HostbasedAuthentication": "no", "StrictHostKeyChecking": "yes", "HostKeyAlgorithms": "ssh-ed25519",
        # Both name the one file, so that neither falls back to a file of the user or of the machine.
        "UserKnownHostsFile": hosts, "GlobalKnownHostsFile": hosts, "UpdateHostKeys": "no", "VerifyHostKeyDNS": "no",
        "ForwardAgent": "no", "ForwardX11": "no", "ClearAllForwardings": "yes", "ControlMaster": "no", "ControlPath": "none",
        "PermitLocalCommand": "no", "ConnectTimeout": "15", "ConnectionAttempts": "1",
        "ServerAliveInterval": "15", "ServerAliveCountMax": "8",
    }
    return (["ssh", "-F", "none", "-T", "-i", key(), "-p", str(places.SSH), "-l", USER]
            + [part for name, value in options.items() for part in ("-o", f"{name}={value}")] + [address, remote])


def plain(words):
    """Words that no shell and no system's way to hand on a command line reads as anything else."""
    if not all(re.fullmatch(r"[A-Za-z0-9/@._=-]+", word) for word in words):
        raise Refused("an argument is not a plain word")
    return " ".join(words)


def remote_command(size, digest, arguments):
    return plain(["timeout", "--foreground", "-k", str(GRACE_S), str(REMOTE_S), "bash", "-s", "--", str(size), digest, *arguments])


def written(place, seconds, last=None):
    """-> what a container beside this one wrote there, or None when it did not come in time. LAST is the last thing that it writes: when
    that is there, nothing else comes."""
    end = time.monotonic() + seconds
    while not place.exists():
        if time.monotonic() >= end or last and last.exists():
            return None
        time.sleep(0.2)
    return json.loads(place.read_text(encoding="utf-8"))


def answer_for(account):
    """What cluster_token.py answers, once. It is told in every case when it may delete it."""
    place = LOGIN / account
    if not ASK.is_dir() or not place.is_dir():
        raise Refused(f"no container beside this one can ask the cluster for a token of {account}: use the line of compose.yaml")
    if (ASK / "ready").exists() or (ASK / "done").exists():
        raise Refused(LEFT)
    (ASK / "ready").touch()
    try:
        if (told := written(place / "answer", ANSWER_S)) is None:
            raise Refused(f"no token of {account} came within {ANSWER_S} s. {AGAIN}. Whether the cluster was asked for one: {LOGS} {SERVICE[account]}")
        return told
    finally:
        (ASK / "done").touch()


def nobody_asks():
    """This run asks for no token (any more), so the containers beside this one need not wait. When somebody has asked, who asked says when
    that is over."""
    for ask in (ASK, ASK_FORGE):
        if ask.is_dir() and not (ask / "ready").exists():
            (ask / "done").touch()


@contextlib.contextmanager
def only_run():
    """ONE RUN AT A TIME has the containers beside it, from its first step to its end: whoever comes meanwhile is refused at once, and tells
    them nothing, because they would take it for the word of the first one. What says it is a lock on a file, and that is gone with the
    program, however it ends. `archive` and `dry-run` have no container beside them, and need no lock."""
    with open(ASK / "at-work", "w", encoding="utf-8") if ASK.is_dir() else contextlib.nullcontext() as file:
        if file:
            import fcntl  # not on Windows, where some of the tests run too
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(AT_WORK) from None
        try:
            yield
        finally:
            nobody_asks()


def forge_token_approved():
    """forge_token.py asks itself the same before it makes one. A run asks here first, so without that approval it waits for nobody, and what
    it says is sure: no token was made. The file is the one of the approved commit (of_main)."""
    text = pathlib.Path(places.__file__).with_name("forge_token.py").read_text(encoding="utf-8")
    return re.search(r"(?m)^APPROVED = True\b", text) is not None


@contextlib.contextmanager
def forge_token():
    """The forge token of this run, from forge_token.py in a container beside this one. That one deletes it when it is told that the run is
    over, or when this program is gone: then nobody holds the lock. A token that is not proven gone is said, with what deletes it."""
    place = LOGIN / "forge"
    if not ASK_FORGE.is_dir() or not place.is_dir():
        raise Refused("no container beside this one can make the forge token that `identity` needs: use the line of compose.yaml for it")
    if not forge_token_approved():
        raise Refused("no forge token was made: that one is made for `identity` is not approved yet (APPROVED of forge_token.py)")
    if (ASK_FORGE / "held").exists() or (ASK_FORGE / "done").exists():
        raise Refused(LEFT)
    import fcntl  # not on Windows, where some of the tests run too
    with open(ASK_FORGE / "held", "x", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        (ASK_FORGE / "ready").touch()
        name = None  # until that container has said it: "" when it tried to make none
        try:
            if (told := written(place / "answer", FORGE_S, last=place / "gone")) is None:
                raise Refused(f"the container that makes the forge token gave no answer. {AGAIN}. What it said: {LOGS} forge-token")
            (ASK_FORGE / "taken").touch()
            name = told["name"]
            for entry in told["connections"]:
                say(entry)
            if told["swept"]:
                print(f"{told['swept']} forge token(s) of earlier runs deleted", file=sys.stderr, flush=True)
            if told["refused"] or not re.fullmatch(r"[0-9a-f]{40}", told["token"]):
                raise Refused(f"no forge token: {told['refused'] or 'what came is none'}")
            print(f"forge token {name} made for this run", file=sys.stderr, flush=True)
            yield told["token"]
        finally:
            (ASK_FORGE / "done").touch()
            gone = written(place / "gone", FORGE_S) or {
                "name": name, "connections": [], "problem": f"the container that made it said nothing within {FORGE_S} s. What it did: {LOGS} forge-token"}
            for entry in gone["connections"]:
                say(entry)
            if (name := gone["name"]) is None:
                raise StillThere(f"it is not known whether a forge token was made. Its name, if there is one, is in {LOGS} forge-token")
            if not name:
                print("no forge token was made", file=sys.stderr, flush=True)
            elif gone["problem"]:
                raise StillThere(f"the forge token {name} IS NOT PROVEN GONE: {gone['problem']}. Delete it now on the primary of the forge's "
                                 f"database: delete from access_token where uid=(select id from \"user\" where name='chifor') and name='{name}';")
            else:
                print(f"forge token {name} deleted, and refused at its next use", file=sys.stderr, flush=True)


def cluster_token(account):
    """A token for the login in OpenBao and nothing else (kubernetes/apps/relay-agent-guards). What it is good for is read in it."""
    told = answer_for(account)
    for entry in told["connections"]:
        say(entry)
    if told["refused"]:
        raise Refused(f"no token of {account}: {told['refused']}")
    if [(entry["name"], entry["port"], entry["refused"]) for entry in told["connections"]] != [(*places.CLUSTER, "")]:
        raise Refused(f"the token of {account} does not come from {places.CLUSTER[0]}:{places.CLUSTER[1]} alone")
    try:
        body = CLUSTER_TOKEN_RE.fullmatch(told["token"])[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        whose, seconds = (claims["sub"], claims["aud"]), claims["exp"] - claims["iat"]
        until = f"{datetime.datetime.fromtimestamp(claims['exp'], datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        raise Refused(f"what came for {account} is no token of the cluster") from None
    if whose != (f"system:serviceaccount:{LOGINS}:{account}", [LOGINS]) or not 0 < seconds <= TOKEN_S:
        raise Refused(f"the token that came is not one of {account} for {LOGINS} and {TOKEN_S} s at most")
    print(f"token of {account} for {LOGINS}, good for {seconds} s, until {until}", file=sys.stderr, flush=True)
    return told["token"]


def run(args):
    match = LINE_RE.fullmatch(args.approved.strip())
    if not match:
        raise Refused("--approved is the one line that `archive` printed, as the approval has it")
    commit, approved = match.groups()
    pinned(args.host)
    known = places.Places((places.GITHUB, (args.host, places.SSH)), say)
    fetch_main(known)
    data, digest = build(commit)
    if digest != approved:
        raise Refused(f"the archive of {commit} has SHA-256 {digest} here, and {approved} was approved")
    of_main(commit, data)
    arguments = (["--dry-run"] if args.dry_run else []) + [args.subcommand] + (["--host-only"] if args.host_only else [])
    remote = remote_command(len(data), digest, arguments)
    key()  # the last thing that can be missing. From here on somebody else is asked for something
    account = None if args.dry_run else ACCOUNT[args.subcommand]
    # The forge token first: the ten minutes of the other one begin when it is made.
    with forge_token() if account and args.subcommand == "identity" else contextlib.nullcontext() as forge:
        tokens = [*([forge] if forge else []), *([cluster_token(account)] if account else [])]
        nobody_asks()
        print(f"{args.host}: {' '.join(arguments)}, commit {commit}, {len(data)} bytes, SHA-256 {digest}", file=sys.stderr, flush=True)
        code = send(ssh_command(known.connection("log in to the host", args.host, places.SSH), remote), data, tokens)
        if forge:
            print(f"the run itself ended with {code}", file=sys.stderr, flush=True)
        return code


def send(command, data, tokens):
    started = time.monotonic()
    with subprocess.Popen(command, stdin=subprocess.PIPE, env=alone()) as child:
        try:
            child.communicate(REMOTE.encode() + data + "".join(token + "\n" for token in tokens).encode(), timeout=LOCAL_S)
        except subprocess.TimeoutExpired:
            child.kill()
            print(f"TIME IS UP after {LOCAL_S} s. The host ends the run by itself; what it said is in its "
                  "/var/log/relay-agent-bootstrap.log", file=sys.stderr)
            return 124
        except BaseException:
            child.kill()
            raise
    if child.returncode == 255:
        print("ssh ended with 255: it did not connect, or it lost the connection. In the second case the run goes on to its end on "
              "the host, and a new one is refused until then", file=sys.stderr)
    # The script itself may end with one of these two as well, when something in it did. That comes earlier, or its log has a last line.
    if child.returncode == 124 and time.monotonic() - started >= REMOTE_S:
        print("THE TIME WAS UP on the host. What the script itself ended with is the last line `exit` of "
              "/var/log/relay-agent-bootstrap.log there: with `exit 0` the work was done, and only what is shown at the end came too late. With "
              "another one a new run is needed, and it goes on where this one stopped. Look at the time of that line: one from before this "
              "run belongs to an earlier run, and then this run is typed again", file=sys.stderr)
    if child.returncode == 137 and time.monotonic() - started >= REMOTE_S + GRACE_S:
        print(f"THE TIME WAS UP on the host, and the step at work took longer than the {GRACE_S} s that it has to end. It was not cut off: "
              "it ended by itself, and the script cleaned up after it. The unpacked tree is still in root's home there "
              "(relay-agent-bootstrap.*; it holds no secret). What the script said is in /var/log/relay-agent-bootstrap.log, "
              "without a last line `exit`. A new run is possible", file=sys.stderr)
    return child.returncode


KNOWN = (Refused, OSError, subprocess.TimeoutExpired)


def refused(error):
    print(f"REFUSED: {error if isinstance(error, Refused) else type(error).__name__}. Nothing was sent to a host", file=sys.stderr)
    return 2


def unknown(error):
    """An error that nobody thought of. Its kind is said and where it was, and not its words: those may have a value in them. -> 6, because
    Python's own 1 would be the script's word for a difference."""
    where, step = [], error.__traceback__
    while step:
        where.append(f"{pathlib.Path(step.tb_frame.f_code.co_filename).name}:{step.tb_lineno}")
        step = step.tb_next
    print(f"AN ERROR THAT THIS PROGRAM DOES NOT KNOW: {type(error).__name__} at {', '.join(where)}. When a line `log in to the host` stands above, "
          "the run may be at work there: look at /var/log/relay-agent-bootstrap.log on the host. Without one, nothing was sent to a host",
          file=sys.stderr, flush=True)
    return 6


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("archive", help="build the archive of a commit and print the line for the approval")
    one.add_argument("--commit", required=True)
    two = commands.add_parser("run", help="run the bootstrap script of the approved archive on one host")
    two.add_argument("--host", required=True, help="an address of relay_agent_host_run.known_hosts")
    two.add_argument("--approved", required=True, metavar="LINE", help="the line that `archive` printed, from the approval")
    two.add_argument("--dry-run", action="store_true", help="the script says what it would do, and changes nothing")
    two.add_argument("--host-only", action="store_true", help="with teardown: what is on this host alone")
    two.add_argument("subcommand", choices=sorted(ACCOUNT))
    try:
        with only_run():
            args = parser.parse_args(argv)
            if args.command == "archive":
                fetch_main(places.Places((places.GITHUB,), say))
                data, digest = build(args.commit)
                of_main(args.commit, data)
                print(LINE.format(commit=args.commit, digest=digest))
                print(f"{len(data)} bytes", file=sys.stderr)
                return 0
            if args.host_only and args.subcommand != "teardown":
                raise Refused("--host-only goes with teardown")
            return run(args)
    except KNOWN as error:
        return refused(error)
    except StillThere as error:
        if isinstance(error.__context__, KNOWN):
            refused(error.__context__)
        elif isinstance(error.__context__, Exception):
            unknown(error.__context__)
        print(error, file=sys.stderr)
        return 5
    except Exception as error:
        return unknown(error)


if __name__ == "__main__":
    raise SystemExit(main())
