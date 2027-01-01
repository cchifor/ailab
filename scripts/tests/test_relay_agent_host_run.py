"""scripts/relay_agent_host_run.py: the bootstrap script of a reviewed commit on one Proxmox host, over ssh, and nothing else.
And the containers that it runs in, with the program that gets its token, scripts/relay-agent-host-run/.

Offline: no host of the estate, no cluster, no forge. The archive is made of a scratch repository. The last class logs in to a REAL
sshd on 127.0.0.1, with keys made for the test; what it runs there is a stand-in of the bootstrap script, from the archive. It writes in
root's home, in /etc and in /var/log, and takes that away again, so it is for a container that is thrown away, and for nothing else:

    docker compose -f scripts/tests/relay-agent-host-run/compose.yaml run --rm --build test

It runs only where RELAY_AGENT_HOST_RUN_REQUIRE_SSHD=1 asks for it (that file sets it), whoever starts it and whatever is installed.
There it is a failure when it cannot run, and when one of its places is taken.
"""
import ast
import base64
import contextlib
import copy
import hashlib
import http.server
import importlib.util
import io
import ipaddress
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import relay_agent_host_run as tool  # noqa: E402
import cluster_token  # noqa: E402  (the program above has put its directory on the path)
places = tool.places

DIR = REPO / "scripts/relay-agent-host-run"
ACCOUNT = "relay-agent-release-key-read"
HELD_TO, LOOK_UP, FORGE_TOKEN_APPROVED = tool.held_to, places.look_up, tool.forge_token_approved  # most tests put a stand-in in their place
UNKNOWN, FORGE_S = tool.unknown, tool.FORGE_S
SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
ASKED = "RELAY_AGENT_HOST_RUN_REQUIRE_SSHD"
# Linux always has it, so CI and the container skip none of these.
TAKES_THE_LOCK = unittest.skipUnless(importlib.util.find_spec("fcntl"), "a run takes a lock with fcntl, which this system does not have")


def why_not(environment, root, sshd):
    """Why the half with a real sshd does not run here, or None. Being root beside an sshd is no reason to run it: so is a server, and
    a Proxmox host, whose /etc/pve is the configuration of the whole cluster."""
    if environment.get(ASKED) != "1":
        return f"{ASKED} is not 1: this half is for the container of scripts/tests/relay-agent-host-run/compose.yaml"
    return None if root and sshd else "no sshd here, or not root"


BOOTSTRAP = r"""#!/usr/bin/env bash
# Stands for the bootstrap script: says what it was given, and never what a token was.
echo "ran: $* in $(pwd)"
echo "on stderr" >&2
trap 'echo "cleaned up"; exit "$(cat "$HOME/code" 2>/dev/null || echo 143)"' TERM HUP
if [ -e "$HOME/late" ]; then trap : TERM; for i in $(seq 50); do sleep 0.1; done; echo "shown at the end"; exit 0; fi  # its work is done
if [ -e "$HOME/step" ]; then bash -c 'trap "echo the step was cut off; exit 1" TERM; for i in $(seq 50); do sleep 0.1; done; echo the step ended by itself'; fi
while [ -e "$HOME/hold" ]; do sleep 0.1; echo "waiting"; done
IFS= read -rs one || true
IFS= read -rs two || true
printf '%s\n%s\n' "$one" "$two" >"$HOME/tokens"
printf '%s ' $(ps -eo args) >"$HOME/argv"
env >"$HOME/env"
ls -ld . >"$HOME/mode"
cat text.txt >"$HOME/text"
cat >"$HOME/rest"
[ ! -e "$HOME/code" ] || exit "$(cat "$HOME/code")"
"""


def git(repo, *args, **env):
    keep = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env={
        **keep, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@invalid", **env}).stdout.strip()


def make_repository(where):
    where = pathlib.Path(where)
    (where / "scripts/relay-agent-host-run").mkdir(parents=True)
    (where / "scripts/relay-agent-owner-bootstrap.sh").write_bytes(BOOTSTRAP.encode())
    (where / "text.txt").write_bytes(b"one\ntwo\n")
    (where / "plain.dat").write_bytes(b"three\nfour\n")  # no attribute says what it is
    for name in tool.OWN:
        (where / "scripts" / name).write_bytes((REPO / "scripts" / name).read_bytes().replace(b"\r\n", b"\n"))
    (where / ".gitattributes").write_bytes(b"*.txt text\n*.sh text eol=lf\n")
    git(where, "init", "-q", "-b", "main")
    git(where, "add", "-A")
    git(where, "commit", "-q", "-m", "one", GIT_AUTHOR_DATE="2026-12-26T00:00:00Z", GIT_COMMITTER_DATE="2026-12-26T00:00:00Z")
    return where, git(where, "rev-parse", "HEAD")


def program_in(where):
    """The files of the program below WHERE, as they are here, and nothing beside them: who runs the tests leaves a `__pycache__` there."""
    (where / "relay-agent-host-run").mkdir(parents=True)
    for name in tool.OWN:
        (where / name).write_bytes((REPO / "scripts" / name).read_bytes())
    return where


def another(repo, where):
    """A second repository with main of REPO, as `git init` and a fetch make it: `git clone` writes settings that the program refuses."""
    git(where.parent, "init", "-q", "-b", "main", str(where))
    git(where, "pull", "-q", str(repo), "main")
    return where


def call(*argv):
    def unknown(error):  # a test that fails inside of the program is no error of the program
        if isinstance(error, AssertionError):
            raise error
        return UNKNOWN(error)

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(tool, "unknown", unknown):
        code = tool.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def looked_up(name, _port):
    """The addresses of the tests: nothing is asked for one."""
    return name if re.fullmatch(r"[\d.]+", name) else "192.0.2.1"


def record(text):
    """The connections that TEXT has -> (step, name, address:port and what follows) of each. Its time is only checked."""
    return re.findall(r"(?m)^connection \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ([\w ]+): (\S+) (.+)$", text)


def token_of(account=ACCOUNT, seconds=600, **other):
    """A token with the claims that one of the cluster has. CANARY is in the part that everybody would see."""
    now = int(time.time())
    claims = {"sub": f"system:serviceaccount:relay-agent-bootstrap:{account}", "aud": ["relay-agent-bootstrap"], "iat": now,
              "exp": now + seconds, **other}
    head, body = (base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=") for part in ({"alg": "RS256"}, claims))
    return f"{head}.{body}." + "CANARYsignature" * 5


API = places.CLUSTER[0]  # test_the_four_are_what_the_repository_says holds it against the cluster's own files
CLUSTER = {"server": f"https://{API}:6443", "certificate-authority-data": "DATA+OMITTED"}
USER = {"client-certificate-data": "DATA+OMITTED", "client-key-data": "DATA+OMITTED"}


def token_service(where, *words, token=None, cluster=CLUSTER, user=USER, kubectl_ends=0):
    """cluster_token.py in a process of its own, with its directories below WHERE and a stand-in for kubectl. That one gives the two
    answers, and writes down what it was asked and what is in its environment. While WHERE has a file `hold`, it gives no token."""
    for name in ("ask", f"login/{ACCOUNT}"):
        (where / name).mkdir(parents=True, exist_ok=True)
    answers = {"view": {"clusters": [{"name": "ai", "cluster": cluster}], "users": [{"name": "admin@ai", "user": user}]},
               "create": {"status": {"expirationTimestamp": "2026-12-28T09:00:00Z", "token": token or token_of()}}}
    for name, answer in answers.items():
        (where / f"{name}.json").write_text(json.dumps(answer), encoding="utf-8")
    kubectl = where / "kubectl"
    there = shlex.quote(str(where))
    kubectl.write_text(f'#!/bin/sh\necho "$*" >>{there}/asked\nenv >>{there}/env\n[ {kubectl_ends} = 0 ] || {{ echo "it says why" >&2; '
                       f'exit {kubectl_ends}; }}\ncase " $* " in\n*" config view "*) exec cat {there}/view.json ;;\n'
                       f'*" create token "*) while [ -e {there}/hold ]; do sleep 0.1; done; exec cat {there}/create.json ;;\nesac\nexit 9\n',
                       encoding="utf-8")
    kubectl.chmod(0o755)
    code = ("import pathlib, sys; sys.path.insert(0, sys.argv[1]); import cluster_token as t; t.KUBECTL = sys.argv[2] + '/kubectl'; "
            "t.ASK, t.ANSWER = (pathlib.Path(sys.argv[2], name) for name in ('ask', 'login/' + sys.argv[3])); "
            "t.WAIT_S, t.TAKE_S = 20, 20; sys.exit(t.main(sys.argv[4:]))")
    proxies = {spelled: "http://192.0.2.66:1" for name in ("https_proxy", "http_proxy", "all_proxy", "no_proxy") for spelled in (name, name.upper())}
    return subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(DIR), str(where), ACCOUNT, *words], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env={**os.environ, **proxies, "KUBECONFIG": "/nowhere", "KUBECTL_EXTERNAL_DIFF": "false"})


def asked_of(where):
    """What the stand-in for kubectl was asked, without the words that every call has."""
    asked = where / "asked"
    every = f"--kubeconfig={cluster_token.KUBECONFIG} --context=admin@ai "
    lines = asked.read_text(encoding="utf-8").splitlines() if asked.exists() else []
    return [line.removeprefix(every).removesuffix(" --output=json") for line in lines]


def names_in(place):
    return sorted(path.name for path in place.iterdir())


class Base(unittest.TestCase):
    def until(self, true):
        for _ in range(200):
            if true():
                return
            time.sleep(0.1)
        self.fail("it did not come within 20 s")

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-host-run-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.repo, self.commit = make_repository(self.dir / "repo")
        self.program = program_in(self.dir / "program")
        for where, name, value in ((tool, "REPO", self.repo), (tool, "MAIN", str(self.repo)), (tool, "held_to", lambda address: []),
                                   (places, "look_up", looked_up), (tool, "HERE", self.program)):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def server(self, answer):
        """A server on 127.0.0.1 -> its port, and what it was asked."""
        asked = []

        class Answer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.requestline)
                answer(self)

            do_CONNECT = do_GET

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        for end in (server.server_close, thread.join, server.shutdown):  # the last one first
            self.addCleanup(end)
        return server.server_address[1], asked


class Archive(Base):
    def test_the_same_bytes_under_every_setting_for_line_ends(self):
        """Twice, on two machines whose git is set as differently as it can be: one of them turns every line end on checkout."""
        code, line, err = call("archive", "--commit", self.commit)
        self.assertEqual(0, code, err)
        other = another(self.repo, self.dir / "other")
        settings = {"core.autocrlf": "true", "core.eol": "crlf", "tar.umask": "0", "core.fileMode": "false"}
        for name, value in settings.items():
            git(other, "config", name, value)
        everybody = self.dir / "gitconfig"
        everybody.write_text("[core]\n\tautocrlf = true\n\teol = crlf\n[tar]\n\tumask = 077\n", encoding="utf-8")
        (other / "text.txt").write_bytes(b"changed and not committed\r\n")
        # The settings are not idle: git alone makes other bytes there.
        plain = subprocess.run(["git", "-C", str(other), "archive", "--format=tar", self.commit], capture_output=True, check=True).stdout
        with mock.patch.object(tool, "REPO", other), mock.patch.dict(os.environ, {
                "GIT_CONFIG_GLOBAL": str(everybody), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.eol", "GIT_CONFIG_VALUE_0": "crlf",
                "TZ": "Asia/Tokyo"}):
            self.assertEqual((0, line), call("archive", "--commit", self.commit)[:2])
            data, digest = tool.build(self.commit)
        self.assertNotEqual(hashlib.sha256(plain).hexdigest(), digest, "the test's settings change nothing, so it shows nothing")
        self.assertEqual(f"relay-agent-host-run commit {self.commit} archive-sha256 {digest}\n", line)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(b"one\ntwo\n", tar.extractfile("text.txt").read())
            self.assertEqual({0o644, 0o755}, {member.mode for member in tar.getmembers()} | {0o755})

    def test_the_archive_of_this_repository_too(self):
        """Its own files and attributes, in two repositories that share its objects and are set differently."""
        done = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD", "--git-path", "objects"], capture_output=True, text=True)
        if done.returncode:
            self.skipTest("git cannot read this checkout: " + done.stderr.strip())
        head, objects = done.stdout.split("\n")[:2]
        digests = set()
        for name, settings in (("linux", {}), ("windows", {"core.autocrlf": "true", "core.eol": "crlf", "tar.umask": "0"})):
            git(self.dir, "init", "-q", name)
            (self.dir / name / ".git/objects/info").mkdir(exist_ok=True)
            (self.dir / name / ".git/objects/info/alternates").write_text(f"{(REPO / objects).resolve().as_posix()}\n", encoding="utf-8")
            for key, value in settings.items():
                git(self.dir / name, "config", key, value)
            digests.add(tool.build(head, self.dir / name)[1])
        self.assertEqual(1, len(digests))

    def commit_beside_main(self, change):
        """A commit on a branch that is not main -> its id. The checkout stays as it was."""
        git(self.repo, "checkout", "-q", "-b", "beside")
        change()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        commit = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        return commit

    def refused(self, commit, needle):
        code, out, err = call("archive", "--commit", commit)
        self.assertEqual((2, ""), (code, out))
        self.assertIn(needle, err)
        line = tool.LINE.format(commit=commit, digest=tool.build(commit)[1])  # as if somebody had written it by hand
        with mock.patch.object(tool, "send", side_effect=AssertionError("connected")):
            code, _, err = call("run", "--host", "192.168.0.4", "--approved", line, "--dry-run", "host")
        self.assertEqual(2, code)
        self.assertIn(needle, err)

    def test_a_commit_that_is_not_in_main_is_refused(self):
        commit = self.commit_beside_main(lambda: (self.repo / "text.txt").write_bytes(b"not reviewed\n"))
        self.refused(commit, "was never the state of main")
        # A branch of this checkout that is called main says nothing: the mirror is asked, each time.
        elsewhere = another(self.repo, self.dir / "elsewhere")
        git(elsewhere, "fetch", "-q", str(self.repo), "beside")
        git(elsewhere, "reset", "-q", "--hard", commit)
        with mock.patch.object(tool, "REPO", elsewhere):
            self.refused(commit, "was never the state of main")
            git(self.repo, "merge", "-q", "--ff-only", "beside")
            self.assertEqual(0, call("archive", "--commit", commit)[0])
            self.assertEqual(0, call("archive", "--commit", self.commit)[0], "an earlier commit of main is one of main")
        with mock.patch.object(tool, "MAIN", str(self.dir / "nowhere")):
            self.refused(self.commit, "git fetch")

    def test_a_commit_in_the_middle_of_a_merged_branch_is_refused(self):
        """A pull request lands as a merge with two parents. What its branch was on the way was never the state of main."""
        middle = self.commit_beside_main(lambda: (self.repo / "text.txt").write_bytes(b"broken\n"))
        git(self.repo, "checkout", "-q", "beside")
        (self.repo / "text.txt").write_bytes(b"repaired\n")
        git(self.repo, "commit", "-q", "-a", "-m", "three")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "beside")
        git(self.repo, "merge-base", "--is-ancestor", middle, "main")
        for commit in (middle, git(self.repo, "rev-parse", "beside")):
            self.refused(commit, "was never the state of main")
        for commit in (git(self.repo, "rev-parse", "main"), self.commit):
            self.assertEqual(0, call("archive", "--commit", commit)[0], "the merge, and main before it")

    def test_a_program_that_is_not_the_commits_own_is_refused(self):
        beside = {path.relative_to(REPO / "scripts").as_posix() for path in DIR.iterdir() if path.name != "__pycache__"}
        self.assertEqual({"relay_agent_host_run.py", "relay_agent_host_run.known_hosts", *beside}, set(tool.OWN))
        for name in tool.OWN:
            with self.subTest(name):
                def change():
                    with open(self.repo / "scripts" / name, "ab") as file:
                        file.write(b"# another\n")
                commit = self.commit_beside_main(change)
                git(self.repo, "merge", "-q", "--ff-only", "beside")
                git(self.repo, "branch", "-q", "-d", "beside")
                self.refused(commit, f"scripts/{name} here is not that of {commit}")
                git(self.repo, "reset", "-q", "--hard", self.commit)

    def test_a_file_beside_the_program_is_refused(self):
        """`archive`, a dry run and a run compare the files that the program has. What it does not have is named, with what to do."""
        beside = self.program / "relay-agent-host-run"
        for name in ("datetime.py", "places.pyc", ".x", "__pycache__"):
            with self.subTest(name):
                (beside / name).mkdir() if name == "__pycache__" else (beside / name).touch()
                self.refused(self.commit, f"scripts/relay-agent-host-run/{name} does not belong to this program: delete it, or use a new checkout "
                                          f"of {self.commit}")
                (beside / name).rmdir() if name == "__pycache__" else (beside / name).unlink()
        self.assertEqual(0, call("archive", "--commit", self.commit)[0])

    def test_no_file_beside_the_programs_stands_for_a_module_of_python(self):
        """The containers of the tokens start before `run` has compared a file. So here is one for every module that Python brings, and each
        of the three programs comes to its own first refusal all the same, which is behind its imports."""
        for name in sys.stdlib_module_names:
            (self.program / f"relay-agent-host-run/{name}.py").write_text("raise SystemExit(f'{__name__} is not that of Python')\n", encoding="utf-8")
        for words, code, said in ((["-I", "-B", "relay-agent-host-run/cluster_token.py", "x"], 2, "compose.yaml names the one account"),
                                  (["-I", "-B", "relay-agent-host-run/cluster_token.py", "look"], 2, "NO: "),
                                  (["-I", "-B", "relay-agent-host-run/forge_token.py", "x"], 2, "this program takes no word but `sweep`"),
                                  (["-B", "relay_agent_host_run.py", "run", "--host", "x", "--approved", "x", "host"], 2, "--approved is the one line")):
            if words[2].endswith("forge_token.py") and not importlib.util.find_spec("fcntl"):
                continue  # it is for Linux
            with self.subTest(words):
                done = subprocess.run([sys.executable, *words], cwd=self.program, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, timeout=60)
                self.assertEqual(code, done.returncode, done.stdout)
                self.assertIn(said, done.stdout)

    def test_python_brings_nothing_under_the_names_of_the_program(self):
        """Its directory is the last one that Python looks into, so such a module would be taken in the place of its own."""
        names = sorted(pathlib.PurePath(name).stem for name in tool.OWN if name.endswith(".py"))
        self.assertEqual(["cluster_token", "forge_token", "places", "relay_agent_host_run"], names)
        self.assertEqual([], [name for name in names if name in sys.stdlib_module_names])
        code = "import importlib.util, sys; print([name for name in sys.argv[1:] if importlib.util.find_spec(name)])"
        self.assertEqual("[]\n", subprocess.run([sys.executable, "-I", "-c", code, *names], capture_output=True, text=True, check=True).stdout)

    def test_main_is_the_mirror_that_flux_and_the_hosts_read(self):
        identity = yaml.safe_load((REPO / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        self.assertIn(f'MAIN = "{identity["host_pull"]["mirror_url"]}"', (REPO / "scripts/relay_agent_host_run.py").read_text(encoding="utf-8"))

    def test_what_is_no_commit_is_refused(self):
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        for commit in ("main", "HEAD", self.commit[:12], "0" * 40, tree, "--output=/tmp/x", ""):
            with self.subTest(commit):
                code, out, err = call("archive", f"--commit={commit}")
                self.assertEqual((2, ""), (code, out))
                self.assertIn("REFUSED", err)

    def test_it_starts_from_an_empty_repository(self):
        """As in its container, which has nothing of main before the program fetches it."""
        beside = self.commit_beside_main(lambda: (self.repo / "text.txt").write_bytes(b"not merged\n"))
        for number, call_it in enumerate((lambda commit: call("archive", "--commit", commit), lambda commit: call(
                "run", "--host", "192.168.0.4", "--dry-run", "host", "--approved", tool.LINE.format(commit=commit, digest=tool.build(commit, self.repo)[1])))):
            for commit, code in ((self.commit, 0), (beside, 2)):
                empty = self.dir / f"empty-{number}-{code}"
                git(self.dir, "init", "-q", str(empty))
                with self.subTest(empty.name), mock.patch.object(tool, "REPO", empty), mock.patch.object(tool, "send", return_value=0), \
                        mock.patch.object(tool, "key", return_value="x"):
                    got, _, err = call_it(commit)
                    self.assertEqual(code, got, err)
                    if code:  # it is not there at all, and git alone would say so in words of its own
                        self.assertIn(f"{commit} is no commit of main, as {self.repo} has it now", err)

    def test_attributes_beside_the_commit_are_refused(self):
        info = self.repo / ".git/info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("*.sh export-ignore\n", encoding="utf-8")
        code, _, err = call("archive", "--commit", self.commit)
        self.assertEqual(2, code)
        self.assertIn("info/attributes changes what an archive holds", err.replace("\\", "/"))


class BeforeItConnects(Base):
    """Every refusal comes before ssh and before a token is asked for."""

    def setUp(self):
        super().setUp()
        self.line = call("archive", "--commit", self.commit)[1].strip()
        self.key, self.ask = self.dir / "key", self.dir / "ask"
        self.key.write_text("a key", encoding="utf-8")
        self.ask.mkdir()
        for name, value in (("KEY", self.key), ("ASK", self.ask), ("cluster_token", mock.Mock(side_effect=AssertionError("asked for a token")))):
            patch = mock.patch.object(tool, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def told(self):
        """What cluster_token.py was told by this run: `done` alone, so it waits no longer and makes no token. The other file is the lock."""
        self.assertEqual(["at-work", "done"], names_in(self.ask))
        (self.ask / "done").unlink()

    def refused(self, needle, *argv):
        real = tool.subprocess.Popen

        def no_ssh(command, *args, **kwargs):
            if command[0] == "ssh":
                raise AssertionError("ssh was started")
            return real(command, *args, **kwargs)

        with mock.patch.object(tool.subprocess, "Popen", no_ssh):
            code, out, err = call("run", *argv)
        self.assertEqual((2, ""), (code, out), err)
        self.assertIn(needle, err)
        self.assertIn("Nothing was sent to a host", err)
        self.assertNotIn("log in to the host", err)
        self.told()

    @TAKES_THE_LOCK
    def test_refusals(self):
        ok = ["--host", "192.168.0.4", "--approved", self.line]
        wrong = self.line[:-1] + ("0" if self.line[-1] != "0" else "1")
        self.refused("has SHA-256", "--host", "192.168.0.4", "--approved", wrong, "host")
        self.refused("the one line that `archive` printed", "--host", "192.168.0.4", "--approved", self.commit, "host")
        self.refused("the one line that `archive` printed", "--host", "192.168.0.4", "--approved", self.line + " and more", "host")
        for host in ("192.168.0.5", "ai-node3", "root@192.168.0.4", "-oProxyCommand=true", "192.168.0.4 "):
            self.refused("has no pinned key", f"--host={host}", "--approved", self.line, "host")
        self.refused("--host-only goes with teardown", *ok, "--host-only", "host")
        self.refused("no container beside this one can make the forge token", *ok, "identity")
        beside = self.program / "relay-agent-host-run/another.py"
        beside.touch()
        self.refused("scripts/relay-agent-host-run/another.py does not belong to this program", *ok, "host")
        beside.unlink()
        self.key.unlink()
        self.refused("there is no other way to connect", *ok, "--dry-run", "host")
        self.refused("there is no other way to connect", *ok, "host")

    @TAKES_THE_LOCK
    def test_a_run_without_a_token_says_so_before_it_connects(self):
        """A dry run and a teardown need none: the other container ends then, and does not wait as long as the run takes."""
        for words in (["--dry-run", "host"], ["--dry-run", "identity"], ["teardown"], ["teardown", "--host-only"]):
            with self.subTest(words), mock.patch.object(tool, "send", side_effect=lambda *_: self.told() or 0):
                self.assertEqual(0, call("run", "--host", "192.168.0.4", "--approved", self.line, *words)[0])
                (self.ask / "done").unlink()

    @TAKES_THE_LOCK
    def test_it_knows_no_command_but_the_bootstrap(self):
        ok = ["run", "--host", "192.168.0.4", "--approved", self.line]
        for extra in (["uname -a"], ["verify"], ["rotate", "relay-iac-vm"], ["host", "; id"], ["host", "--replace-key"], ["host", "--user", "x"],
                      ["host", "--port", "2222"], ["host", "--known-hosts", "x"], ["host", "--through-ai-node1"], []):
            with self.subTest(extra), self.assertRaises(SystemExit) as end, contextlib.redirect_stderr(io.StringIO()):
                tool.main([*ok, *extra])
            self.assertEqual(2, end.exception.code)
            self.told()

    @TAKES_THE_LOCK
    def test_an_error_that_nobody_thought_of_has_a_code_of_its_own_and_no_value(self):
        """Python would end with 1, which is a difference, and print the words of the error. One comes before the login, one after it."""
        ok = ["run", "--host", "192.168.0.4", "--approved", self.line, "--dry-run", "host"]
        for error in (ValueError("CANARY"), KeyError("CANARY"), MemoryError(), RecursionError("CANARY")):
            for name, logged_in in (("fetch_main", False), ("send", True)):
                with self.subTest(error=error, name=name), mock.patch.object(tool, name, side_effect=error):
                    code, out, err = call(*ok)
                    self.assertEqual((6, ""), (code, out), err)
                    self.assertRegex(err, rf"(?m)^AN ERROR THAT THIS PROGRAM DOES NOT KNOW: {type(error).__name__} at relay_agent_host_run\.py:\d+, ")
                    self.assertNotRegex(err, "CANARY|Traceback|REFUSED")
                    self.assertEqual(logged_in, "log in to the host" in [step for step, _, _ in record(err)])
                    self.told()
        with mock.patch.object(tool, "fetch_main", side_effect=ValueError("CANARY")):
            self.assertEqual((6, ""), call("archive", "--commit", self.commit)[:2])
        for path in (REPO / "scripts/relay_agent_host_run.py", REPO / "docs/runbooks/relay-agent-bootstrap.md"):
            self.assertRegex(" ".join(path.read_text(encoding="utf-8").split()), r"\b6 when an error came that (this|the) program does not know\b", path.name)

    def test_the_command_line_of_ssh(self):
        command = tool.ssh_command("192.168.0.4", "x")
        options = dict(command[i + 1].split("=", 1) for i, part in enumerate(command) if part == "-o")
        for name, value in {"BatchMode": "yes", "IdentitiesOnly": "yes", "PasswordAuthentication": "no", "KbdInteractiveAuthentication": "no",
                            "StrictHostKeyChecking": "yes", "HostKeyAlgorithms": "ssh-ed25519", "ForwardAgent": "no",
                            "ClearAllForwardings": "yes", "ControlPath": "none", "HostName": "192.168.0.4", "ProxyJump": "none",
                            "ProxyCommand": "none", "CanonicalizeHostname": "no", "UserKnownHostsFile": f'"{tool.KNOWN_HOSTS.as_posix()}"',
                            "GlobalKnownHostsFile": f'"{tool.KNOWN_HOSTS.as_posix()}"'}.items():
            self.assertEqual(value, options[name], name)
        self.assertEqual(["ssh", "-F", "none", "-T"], command[:4])
        self.assertEqual(["192.168.0.4", "x"], command[-2:])
        self.assertEqual("22", command[command.index("-p") + 1])
        self.assertNotIn("password", (REPO / "scripts/relay_agent_host_run.py").read_text(encoding="utf-8").lower()
                         .replace("passwordauthentication", "").replace("no password", ""), "there is no path for one")
        self.assertLess(tool.REMOTE_S + tool.GRACE_S, tool.LOCAL_S, "the host ends the run before this side gives up")

    def test_the_command_for_the_host_is_plain_words(self):
        """The person at it may sit at Windows, where a quote or a line end in an argument is another one when it arrives."""
        self.assertEqual(f"timeout --foreground -k 120 1700 bash -s -- 512 {'a' * 64} --dry-run host", tool.remote_command(512, "a" * 64, ["--dry-run", "host"]))
        for word in ("a b", "$(id)", "", "x;y", "'x'", "a\nb"):
            with self.assertRaises(tool.Refused):
                tool.remote_command(512, "a" * 64, [word])
        self.assertTrue(tool.REMOTE.endswith('\n}\nmain "$@"\n'), "the archive begins right behind the last line")
        self.assertNotIn("\r", tool.REMOTE)

    def test_what_the_script_shows_at_its_end_fits_into_the_time_of_the_run(self):
        """It asks the edge only in the first EDGE_BEFORE_S of a run. What it is given for that, and what the quorum gets, is over in time."""
        script = (REPO / "scripts/relay-agent-owner-bootstrap.sh").read_text(encoding="utf-8")
        before, = re.findall(r"(?m)^EDGE_BEFORE_S=(\d+)$", script)
        quorum, edge = (sum(map(int, re.search(rf"\$\(timeout -k (\d+) (\d+) {what}", script).groups())) for what in ("pvecm status", 'sh -c "\\$checks"'))
        self.assertEqual((25, 65), (quorum, edge))
        self.assertLessEqual(int(before) + quorum + edge, tool.REMOTE_S)

    def test_the_pinned_keys_are_those_of_the_three_hosts(self):
        inventory = yaml.safe_load((REPO / "inventory/hosts.yml").read_text(encoding="utf-8"))
        found = []

        def walk(node):
            for name, value in (node or {}).items():
                if name == "hosts":
                    found.extend(v["ansible_host"] for k, v in value.items() if k.startswith("ai-node") and (v or {}).get("ansible_host"))
                elif isinstance(value, dict):
                    walk(value)

        walk(inventory)
        rows = [line.split() for line in tool.KNOWN_HOSTS.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        # A host moves with its last number and its key from one of the two networks to the other (docs/network-plan.md). Each is there
        # with both addresses, whichever the inventory has.
        numbers = {host.rpartition(".")[2] for host in found}
        self.assertEqual(sorted(f"{network}.{number}" for network in ("192.168.0", "192.168.2") for number in numbers), sorted(row[0] for row in rows))
        self.assertEqual((3, 3), (len(numbers), len({row[2] for row in rows})))
        self.assertEqual(3, len({(row[0].rpartition(".")[2], row[2]) for row in rows}), "one key for one host, at both addresses")
        for host in found:
            tool.pinned(host)


class FourPlaces(Base):
    """Where the three programs connect: github.com, port 22 of the one host, the API of the cluster, the forge. And nowhere else."""

    ALL = (places.GITHUB, ("192.168.0.4", 22), places.CLUSTER, places.FORGE)

    def test_the_four_are_what_the_repository_says(self):
        mirror = urllib.parse.urlsplit(yaml.safe_load((REPO / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
                                       ["host_pull"]["mirror_url"])
        self.assertEqual(("https", None, "", (mirror.hostname, 443)), (mirror.scheme, mirror.port, mirror.query, places.GITHUB))
        vip = re.search(r'variable "cluster_vip" \{.*?default\s+= "([\d.]+)"', (REPO / "kubernetes/infra/variables.tf").read_text(encoding="utf-8"), re.S)
        self.assertEqual((vip[1], 6443), places.CLUSTER, "`cluster_vip` and the one address that the program asks change together: "
                         "CLUSTER in places.py, the head of compose.yaml beside it, and the table in docs/runbooks/relay-agent-bootstrap.md")
        self.assertIn(f"The API of the cluster, `{API}`, port 6443", (REPO / "docs/runbooks/relay-agent-bootstrap.md").read_text(encoding="utf-8"))
        self.assertEqual(22, places.SSH)
        self.assertEqual(("git.chifor.me", 443), places.FORGE)

    def test_each_of_the_four_and_a_fifth_that_is_refused(self):
        entries = []
        known = places.Places(self.ALL, entries.append)
        for name, port in self.ALL:
            with self.subTest(name):
                address = known.connection("a step", name, port)
                self.assertEqual(looked_up(name, port), address)
                self.assertEqual([("a step", name, f"{address}:{port}")], record(places.line(entries[-1])))
        with mock.patch.object(places, "look_up", side_effect=AssertionError("looked up")):
            for name, port in (("example.org", 443), ("github.com", 80), ("github.com.evil.invalid", 443), ("192.168.0.4", 2222),
                               ("192.168.0.3", 22), ("192.168.0.36", 443), (API, 22), ("127.0.0.1", 443)):
                with self.subTest(name, port=port), self.assertRaisesRegex(places.Refused, "is not connected to: it is none of github.com:443, "):
                    known.connection("a step", name, port)
                (step, said, rest), = record(places.line(entries[-1]))
                self.assertEqual(("a step", name), (step, said))
                self.assertRegex(rest, rf"^-:{port} REFUSED: it is none of ")
        self.assertEqual(12, len(entries), "one entry for each, a refused one too")

    def test_a_name_without_an_address_is_refused_and_written_down(self):
        entries = []
        with mock.patch.object(places, "look_up", side_effect=OSError("no such name")), self.assertRaises(places.Refused):
            places.Places(self.ALL, entries.append).connection("read main", *places.GITHUB)
        self.assertIn("REFUSED: the name has no address: no such name", places.line(entries[0]))
        self.assertEqual(API, LOOK_UP(*places.CLUSTER), "an address is its own, and nobody is asked")

    def test_each_command_knows_only_its_own_places(self):
        made = []
        real = places.Places
        with mock.patch.object(places, "Places", lambda known, say: made.append(tuple(known)) or real(known, say)), \
                mock.patch.object(tool, "key", return_value="x"), mock.patch.object(tool, "send", return_value=0):
            code, line, err = call("archive", "--commit", self.commit)
            self.assertEqual((0, [("read main", "github.com", "192.0.2.1:443")]), (code, record(err)))
            code, _, err = call("run", "--host", "192.168.0.4", "--approved", line.strip(), "--dry-run", "host")
            self.assertEqual((0, [("read main", "github.com", "192.0.2.1:443"), ("log in to the host", "192.168.0.4", "192.168.0.4:22")]),
                             (code, record(err)))
        self.assertEqual([(places.GITHUB,), (places.GITHUB, ("192.168.0.4", 22))], made)

    def test_nothing_else_in_the_programs_can_connect(self):
        """Every import and every start of a program is here, so that a new way out is seen."""
        starts = {}
        for path in (REPO / "scripts/relay_agent_host_run.py", *DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {part.name for node in ast.walk(tree) if isinstance(node, ast.Import) for part in node.names}
            names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            more = {"places.py": {"socket"}, "forge_token.py": {"socket", "ssl", "http.client", "secrets", "signal", "cluster_token"}}
            self.assertLessEqual(names, {"argparse", "base64", "contextlib", "datetime", "fcntl", "hashlib", "io", "json", "os", "pathlib", "re",
                                         "subprocess", "sys", "tarfile", "time", "places", *more.get(path.name, ())}, path.name)
            starts[path.name] = [function.name for function in ast.walk(tree) if isinstance(function, ast.FunctionDef) for node in ast.walk(function)
                                 if isinstance(node, ast.Attribute) and node.attr in ("run", "Popen", "system", "popen", "execv")]
        self.assertEqual({"relay_agent_host_run.py": ["git", "send"], "cluster_token.py": ["kubectl"], "forge_token.py": [], "places.py": []}, starts)
        text = (DIR / "forge_token.py").read_text(encoding="utf-8")
        self.assertEqual(1, text.count("create_connection("), "to the forge, at the address that it was given")
        self.assertIn("def connect(self):\n        self.sock = self._context.wrap_socket(socket.create_connection((self.address, self.port), ", text)

    def test_settings_of_the_repository_that_could_send_git_elsewhere_are_refused(self):
        for name in ("url.http://192.0.2.66/.insteadOf", "http.proxy", "http.https://github.com/.proxy", "remote.x.url", "include.path",
                     "core.sshCommand", "core.gitProxy", "core.hooksPath", "protocol.allow"):
            with self.subTest(name):
                git(self.repo, "config", name, "x")
                code, out, err = call("archive", "--commit", self.commit)
                self.assertEqual((2, "", []), (code, out, record(err)), err)
                self.assertIn(f"has settings that it does not know: {name.lower()}", err.lower())
                git(self.repo, "config", "--unset", name)
        self.assertEqual(0, call("archive", "--commit", self.commit)[0])

    def test_git_goes_to_the_one_address_and_neither_to_a_proxy_nor_behind_a_redirect(self):
        """With real connections of git on loopback. The name of the mirror has no address here, so git has it from the program."""
        def nothing(handler):
            handler.send_error(404)

        elsewhere, asked_elsewhere = self.server(nothing)
        proxy, asked_proxy = self.server(nothing)

        def redirect(handler):
            handler.send_response(302)
            handler.send_header("Location", f"http://127.0.0.1:{elsewhere}{handler.path}")
            handler.end_headers()

        mirror, asked_mirror = self.server(redirect)
        variables = {name: f"http://127.0.0.1:{proxy}" for name in ("http_proxy", "https_proxy", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")}
        variables |= {"NO_PROXY": "", "no_proxy": ""}  # the machine of the test may have its own

        def held(address):  # without a certificate, so with http in the place of https, and nothing else changed
            return [word.replace("protocol.https.", "protocol.http.") for word in HELD_TO(address)]

        with mock.patch.dict(os.environ, variables), mock.patch.multiple(places, GITHUB=("github.com", mirror), look_up=lambda *_: "127.0.0.1"), \
                mock.patch.multiple(tool, MAIN=f"http://github.com:{mirror}/x.git", held_to=held):
            code, _, err = call("archive", "--commit", self.commit)
            self.assertEqual((2, [("read main", "github.com", f"127.0.0.1:{mirror}")]), (code, record(err)))
            self.assertIn("git fetch", err)
            self.assertEqual((True, [], []), (len(asked_mirror) > 0, asked_elsewhere, asked_proxy))
            # The test sees it when one of the two is missing.
            with mock.patch.object(tool, "held_to", lambda address: [word.replace("followRedirects=false", "followRedirects=true") for word in held(address)]):
                call("archive", "--commit", self.commit)
            self.assertEqual((True, []), (len(asked_elsewhere) > 0, asked_proxy))
            around = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
            with mock.patch.multiple(tool, held_to=lambda address: [], alone=lambda **more: {**around, **more}):
                said = call("archive", "--commit", self.commit)
            self.assertTrue(asked_proxy, said)
            for other in ("git://github.com/x.git", "ssh://github.com/x.git", str(self.repo)):
                with self.subTest(other), mock.patch.object(tool, "MAIN", other):
                    self.assertRegex(call("archive", "--commit", self.commit)[2], "transport '(git|ssh|file)' not allowed")


@unittest.skipUnless(sys.platform == "linux", "the program is for a Linux container")
class TokenService(Base):
    """cluster_token.py in a process of its own, and the other side in this one. kubectl is a stand-in."""

    def setUp(self):
        super().setUp()
        self.beside = self.dir / "beside"
        for name, value in (("ASK", self.beside / "ask"), ("LOGIN", self.beside / "login"), ("ANSWER_S", 20)):
            patch = mock.patch.object(tool, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def both(self, *words, **answers):
        """-> what the other side got or why not, what it said, and how the service ended."""
        child = token_service(self.beside, *(words or (ACCOUNT,)), **answers)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            try:
                got = tool.cluster_token(ACCOUNT)
            except places.Refused as error:
                got = error
        out = child.communicate(timeout=60)[0]
        self.assertNotIn("CANARY", out + said.getvalue())
        self.assertEqual([], list((self.beside / "login" / ACCOUNT).iterdir()), "nothing of the answer is left")
        return got, said.getvalue(), child.returncode, out

    def again(self):
        shutil.rmtree(self.beside)

    CREATE = f"create token {ACCOUNT} --namespace=relay-agent-bootstrap --audience=relay-agent-bootstrap --duration=10m"

    def test_it_runs_one_fixed_command_and_hands_the_token_over(self):
        token = token_of()
        got, said, code, out = self.both(token=token)
        self.assertEqual((token, 0), (got, code), out)
        self.assertEqual(["config view --minify", self.CREATE], asked_of(self.beside))
        self.assertEqual([("ask the cluster for a token", API, f"{API}:6443")], record(said))
        self.assertEqual(record(said), record(out))
        self.assertRegex(said, rf"(?m)^token of {ACCOUNT} for relay-agent-bootstrap, good for 600 s, until \d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_kubectl_gets_nothing_of_the_environment(self):
        """The service has proxy variables and a KUBECONFIG here, as Docker's own settings could give it."""
        self.both()
        names = {line.partition("=")[0] for line in (self.beside / "env").read_text(encoding="utf-8").splitlines()}
        self.assertLessEqual({"PATH", "HOME"}, names)
        self.assertLessEqual(names, {"PATH", "HOME", "PWD", "OLDPWD", "SHLVL", "_"}, "the last four are the shell's of the stand-in")

    def test_any_other_word_is_refused_and_nothing_is_started(self):
        """The words behind the name of a service in `docker compose run` come behind those of its entrypoint."""
        for words in ((), (ACCOUNT, ACCOUNT), (ACCOUNT, "--server=https://192.0.2.66"), (ACCOUNT, "sh"), ("dsh",), ("--help",), ("",)):
            with self.subTest(words), mock.patch.object(cluster_token, "waited", side_effect=AssertionError("it went on")), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(2, cluster_token.main(list(words)))
            self.assertIn("this program takes nothing else", said.getvalue())
        self.assertEqual((ACCOUNT, "relay-agent-iac-bootstrap"), cluster_token.ACCOUNTS)

    def test_a_kubeconfig_that_leads_elsewhere_is_refused_before_it_connects(self):
        for change, needle in (({"server": "https://192.0.2.66:6443"}, "192.0.2.66:6443 is not connected to"),
                               ({"server": f"https://{API}"}, "is not connected to"),
                               ({"server": f"http://{API}:6443"}, "is not connected to"),
                               ({"proxy-url": "http://192.0.2.66:1"}, "says more than this program knows: proxy-url"),
                               ({"tls-server-name": "x"}, "says more than this program knows: tls-server-name"),
                               ({"insecure-skip-tls-verify": True}, "says more than this program knows: insecure-skip-tls-verify")):
            with self.subTest(change):
                got, said, code, out = self.both(cluster={**CLUSTER, **change})
                self.assertEqual((2, ["config view --minify"]), (code, asked_of(self.beside)), out)
                self.assertRegex(str(got), f"^no token of {ACCOUNT}: .*{re.escape(needle)}")
                self.assertEqual(["server" in change], [bool(re.search(r"(?m)^connection .* REFUSED: ", said))], "a refused one is written down")
                self.again()
        for user in ({"exec": {"command": "x"}}, {"token": "x"}, {"auth-provider": {}}):
            with self.subTest(user):
                got, _, code, _ = self.both(user={**USER, **user})
                self.assertEqual((2, ["config view --minify"]), (code, asked_of(self.beside)))
                self.assertIn(f"says more than this program knows: {next(iter(user))}", str(got))
                self.again()
        for change, missing in (({"cluster": {"server": CLUSTER["server"]}}, "certificate-authority-data"),
                                ({"user": {}}, "client-certificate-data, client-key-data")):
            with self.subTest(missing):
                got, _, code, _ = self.both(**change)
                self.assertEqual((2, ["config view --minify"]), (code, asked_of(self.beside)))
                self.assertIn(f"does not say: {missing}", str(got))
                self.again()

    def test_a_kubectl_that_fails_is_told_in_its_own_words(self):
        got, said, code, _ = self.both(kubectl_ends=1)
        self.assertEqual((2, []), (code, record(said)))
        self.assertIn("kubectl config: it says why", str(got))

    def test_a_token_that_is_not_the_one_is_not_used(self):
        for token in (token_of("relay-agent-iac-bootstrap"), token_of(aud=["relay-agent-bootstrap", "https://kubernetes.default.svc"]),
                      token_of(aud="relay-agent-bootstrap"), token_of(seconds=601), token_of(seconds=0), token_of(sub=None)):
            with self.subTest(token):
                got, _, _, _ = self.both(token=token)
                self.assertIn("the token that came is not one of", str(got))
                self.again()
        for token in ("nothing", "eyJhbGciOiJSUzI1NiJ9.CANARYnotjson.CANARYsignature", token_of(exp="soon")):
            with self.subTest(token):
                got, _, _, _ = self.both(token=token)
                self.assertIn("is no token of the cluster", str(got))
                self.again()

    def test_nobody_who_asks_means_no_token(self):
        child = token_service(self.beside, ACCOUNT)
        tool.nobody_asks()
        self.assertEqual(("nobody asked for a token, and none was made\n", 0), (child.communicate(timeout=60)[0], child.returncode))
        self.assertEqual([], asked_of(self.beside))

    def first_run_with(self, second, last="host"):
        """A whole run whose fetch of main takes so long that SECOND is started meanwhile, once -> how the run ended, the tokens that it sent,
        what it said, and how the service ended."""
        line, real, sent, started = call("archive", "--commit", self.commit)[1].strip(), tool.fetch_main, [], []
        service = token_service(self.beside, ACCOUNT)

        def fetch_main(known):
            if not started:
                started.append(True)
                second(["run", "--host", "192.168.0.4", "--approved", line])
            real(known)

        with mock.patch.object(tool, "fetch_main", fetch_main), mock.patch.object(tool, "key", return_value="x"), \
                mock.patch.object(tool, "send", side_effect=lambda command, data, tokens: sent.append(tokens) or 0):
            code, _, err = call("run", "--host", "192.168.0.4", "--approved", line, last)
        return code, sent, err, service.communicate(timeout=60)[0]

    def test_a_second_run_at_the_same_time_is_refused_and_ends_nothing(self):
        """The first one is still at its checks: it has asked for nothing, and nothing but the lock says that it is there."""
        def second(ok):
            for words in ([*ok, "host"], [*ok, "teardown"], [*ok[:-1], "a wrong line", "host"], [*ok, "no such word"], ["run"]):
                with self.subTest(words):
                    code, out, err = call(*words)
                    self.assertEqual((2, "", []), (code, out, record(err)), err)
                    self.assertIn("REFUSED: another run is at work on this computer", err)
                    self.assertEqual(["at-work"], names_in(self.beside / "ask"), "it has told the service nothing")

        code, sent, err, out = self.first_run_with(second)
        self.assertEqual((0, 1), (code, len(sent)), err + out)
        self.assertRegex(sent[0][0], r"\AeyJ")
        self.assertIn("a token for 10m", out)

    def test_a_run_that_was_cut_off_leaves_no_lock(self):
        (self.beside / "ask").mkdir(parents=True)
        code = ("import pathlib, sys, time; sys.path.insert(0, sys.argv[1]); import relay_agent_host_run as t; t.ASK = pathlib.Path(sys.argv[2])\n"
                "with t.only_run(): print('has it', flush=True); time.sleep(120)")
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(REPO / "scripts"), str(self.beside / "ask")], stdout=subprocess.PIPE, text=True) as run:
            self.assertEqual("has it\n", run.stdout.readline())
            with self.assertRaisesRegex(places.Refused, "another run is at work"), tool.only_run():
                self.fail("it went on")
            run.kill()
        self.assertEqual(["at-work"], names_in(self.beside / "ask"))
        with tool.only_run():
            pass
        self.assertEqual(["at-work", "done"], names_in(self.beside / "ask"))

    def test_what_an_earlier_run_said_is_not_taken_for_this_ones(self):
        """The volume is empty again only when the last container that uses it has ended."""
        ask = self.beside / "ask"
        ask.mkdir(parents=True)
        (self.beside / "login" / ACCOUNT).mkdir(parents=True)
        for left in ("ready", "done"):
            with self.subTest(left):
                (ask / left).touch()
                with self.assertRaisesRegex(places.Refused, "what an earlier run told .* is still there: try again in two minutes"):
                    tool.cluster_token(ACCOUNT)
                self.assertEqual([left], names_in(ask))
                (ask / left).unlink()

    def test_no_answer_ends_it_and_is_told_to_the_other_side(self):
        for account, service in ((ACCOUNT, "token"), ("relay-agent-iac-bootstrap", "token-identity")):
            with self.subTest(account):
                with self.assertRaisesRegex(places.Refused, "use the line of compose.yaml"):
                    tool.cluster_token(account)
                (self.beside / "ask").mkdir(parents=True)
                (self.beside / "login" / account).mkdir(parents=True)
                where = re.escape(f"docker compose -f scripts/relay-agent-host-run/compose.yaml logs {service}")
                with mock.patch.object(tool, "ANSWER_S", 0), \
                        self.assertRaisesRegex(places.Refused, rf"came within 0 s\. The same line typed again works: .*: {where}$"):
                    tool.cluster_token(account)
                self.assertTrue((self.beside / "ask/done").exists())
                self.again()

    def test_the_connection_is_in_its_log_before_it_is_made(self):
        """So it is there too when the service is gone before the cluster has answered."""
        service = token_service(self.beside, ACCOUNT)
        (self.beside / "hold").touch()
        self.addCleanup((self.beside / "hold").unlink)
        (self.beside / "ask/ready").touch()
        self.until(lambda: self.CREATE in asked_of(self.beside))
        service.kill()
        self.assertEqual([("ask the cluster for a token", API, f"{API}:6443")], record(service.communicate(timeout=60)[0]))

    def look(self, *more, **answers):
        """-> how `look` ended, and what it said. It waits for nobody, and asks kubectl one question, for which that connects to nothing."""
        child = token_service(self.beside, "look", *more, **answers)
        out = child.communicate(timeout=60)[0]
        self.assertLessEqual(set(asked_of(self.beside)), {"config view --minify"})
        self.assertEqual([[], []], [names_in(self.beside / name) for name in ("ask", f"login/{ACCOUNT}")])
        self.assertNotIn("canary", out)
        self.again()
        return child.returncode, out

    def test_look_says_yes_or_which_word_is_wrong_and_never_a_value(self):
        self.assertEqual((0, f"yes: the kubeconfig has the context admin@ai, the server https://{API}:6443, and no word that this program "
                             "does not know\n"), self.look())
        for changed, said in (({"cluster": {**CLUSTER, "server": "https://canary.invalid:6443"}}, f"its server is not https://{API}:6443"),
                              ({"cluster": {**CLUSTER, "server": f"https://{API}"}}, f"its server is not https://{API}:6443"),
                              ({"cluster": {**CLUSTER, "proxy-url": "http://canary.invalid"}}, "the kubeconfig says more than this program knows: proxy-url"),
                              ({"user": {**USER, "token": "canary"}}, "the kubeconfig says more than this program knows: token"),
                              ({"cluster": {"server": CLUSTER["server"]}}, "the kubeconfig does not say: certificate-authority-data"),
                              ({"kubectl_ends": 1}, "kubectl cannot read it, or it has no context admin@ai")):
            with self.subTest(said):
                self.assertEqual((2, f"NO: {said}\n"), self.look(**changed))
        code, out = self.look("sh")
        self.assertEqual(2, code)
        self.assertIn("this program takes nothing else", out)


# forge_token.py with its directories below argv[2], switched on or off, and a forge on loopback without a certificate.
FORGE_SERVICE = """import http.client, pathlib, sys
sys.path.insert(0, sys.argv[1])
import forge_token as f
here = pathlib.Path(sys.argv[2])
f.cluster.KUBECTL, f.cluster.ASK, f.cluster.ANSWER, f.cluster.WAIT_S = str(here / "kubectl"), here / "ask-forge", here / "login/forge", 20
f.places.FORGE, f.HOLD_S, f.APPROVED = ("127.0.0.1", int(sys.argv[3])), float(sys.argv[4]), sys.argv[5] == "True"
f.Forge = lambda address, name, port: http.client.HTTPConnection(address, port, timeout=30)
f.ENDED_S, run = (0.1, 0.1), f.cluster.subprocess.run
if (here / "late").exists():  # the kubectl that makes the token is cut off, long before its 60 s
    f.ENDED_S = 3, 0.1
    f.cluster.subprocess.run = lambda words, **how: run(words, **{**how, "timeout": 3 if "generate-access-token" in words else how["timeout"]})
sys.exit(f.main(sys.argv[6:]))
"""

# Stands for kubectl, for the forge's pod and for its database, whose rows are the names in one file. With `late` the row of a new token comes
# only so many seconds after the question, whatever becomes of who asked. With `later` it comes right after the next deletion.
FORGE_KUBECTL = """#!%s -I
import json, pathlib, re, sys, time
here = pathlib.Path(%r)
words = sys.argv[3:]
said, rows = " ".join(words), json.loads((here / "rows").read_text())
with open(here / "asked", "a") as file:
    file.write(said + "\\n")
if (here / "comes").exists() and time.time() >= (comes := json.loads((here / "comes").read_text()))["at"]:
    rows.append(comes["name"])
    (here / "comes").unlink()
while (here / "hold").exists() and "generate-access-token" in words:
    time.sleep(0.1)
if words[0] == "config":
    print((here / "view").read_text())
elif words[0] == "get":
    print("" if (here / "no-primary").exists() and "infra-pg" in said else "pod/one")
elif "generate-access-token" in words and (here / "late").exists():
    comes = {"name": words[words.index("--token-name") + 1], "at": time.time() + float((here / "late").read_text())}
    (here / "comes").write_text(json.dumps(comes))
    time.sleep(120)
elif "generate-access-token" in words:
    rows.append(words[words.index("--token-name") + 1])
    print((here / "made").read_text())
elif "psql" in words:
    text = sys.stdin.read()
    if text.count("access_token") != text.count("from access_token where uid=(select id from \\"user\\" where name='chifor') and name"):
        sys.exit("it asks for more than the names of one account: " + text)
    if old := re.search(r"delete .* name like '([\\w-]+)%%' and name < '([\\w-]+)'", text):
        gone = [row for row in rows if row.startswith(old[1]) and row < old[2] and not (here / "keeps").exists()]
        print(len(gone))
        if every := re.search(r"\\nselect .* name like '([\\w-]+)%%';", text):
            print(len([row for row in rows if row.startswith(every[1]) and row not in gone]))
    else:
        name, = set(re.findall(r" name='(relay-agent-host-run-\\d{14}-[0-9a-f]{8})';", text))
        gone = [] if (here / "keeps").exists() or (here / "keeps-once").exists() else [name]
        (here / "keeps-once").unlink(missing_ok=True)
        print(rows.count(name) if not gone else 0)
    rows = [row for row in rows if row not in gone]
    if (here / "later").exists() and gone:
        (here / "later").unlink()
        rows += gone
else:
    sys.exit("it does not know: " + said)
(here / "rows").write_text(json.dumps(rows))
"""


@unittest.skipUnless(sys.platform == "linux", "the program is for a Linux container")
class ForgeToken(Base):
    """forge_token.py in a process of its own, and the whole run of `identity` in this one. Whether it is approved is said here, for both, and
    not by the line in the program: test_the_line_in_the_program_allows_it alone reads that one."""

    TOKEN = "0123456789abcdef" * 2 + "01234567"

    def setUp(self):
        super().setUp()
        self.line = call("archive", "--commit", self.commit)[1].strip()
        self.beside, key = self.dir / "beside", self.dir / "key"
        self.beside.mkdir()
        key.write_text("a key", encoding="utf-8")
        (self.beside / "kubectl").write_text(FORGE_KUBECTL % (sys.executable, str(self.beside)), encoding="utf-8")
        (self.beside / "kubectl").chmod(0o755)
        self.has(view={"clusters": [{"cluster": CLUSTER}], "users": [{"user": USER}]}, rows=[])
        (self.beside / "made").write_text(self.TOKEN, encoding="utf-8")
        self.answers = lambda handler: handler.send_error(401)
        self.port, self.asked_forge = self.server(lambda handler: self.answers(handler))
        self.sent, self.end, self.meanwhile = [], 0, lambda: None

        def send(command, data, tokens):
            self.sent.append(tokens)
            self.assertEqual(1, len(self.rows()), "the token is there while the run goes on")
            self.meanwhile()
            if isinstance(self.end, BaseException):
                raise self.end
            return self.end

        for name, value in (("KEY", key), ("ASK_FORGE", self.beside / "ask-forge"), ("LOGIN", self.beside / "login"), ("FORGE_S", 30),
                            ("cluster_token", lambda account: f"the cluster's for {account}"), ("send", send),
                            ("forge_token_approved", lambda: True)):
            patch = mock.patch.object(tool, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def has(self, **files):
        for name, value in files.items():
            (self.beside / name).write_text(json.dumps(value), encoding="utf-8")

    def rows(self):
        return json.loads((self.beside / "rows").read_text(encoding="utf-8"))

    def service(self, *words, approved=True, hold=60, again=False):
        """It starts with empty directories, as Docker makes them. AGAIN: with what is in them, as long as a run is still there that uses them."""
        for name in ("ask-forge", "login"):
            again or shutil.rmtree(self.beside / name, ignore_errors=True)
        for name in ("ask-forge", "login/forge"):
            (self.beside / name).mkdir(parents=True, exist_ok=again)
        self.child = subprocess.Popen([sys.executable, "-I", "-B", "-c", FORGE_SERVICE, str(DIR), str(self.beside), str(self.port), str(hold),
                                       str(approved), *words], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return self.child

    def identity(self, **how):
        """-> how the run ended and what it said. How the service ended is in `code`, and what it said in `out`."""
        service = self.service(**how)
        try:
            code, out, err = call("run", "--host", "192.168.0.4", "--approved", self.line, "identity")
        finally:
            self.out, self.code = service.communicate(timeout=60)[0], service.returncode
        self.assertNotIn(self.TOKEN, out + err + self.out)
        self.assertEqual(["gone"], [path.name for path in (self.beside / "login/forge").iterdir()], "the token itself is not left there")
        return code, err

    def run_alone(self):
        """The same run, with nobody in the container beside it but what the test has put there."""
        code, _, err = call("run", "--host", "192.168.0.4", "--approved", self.line, "identity")
        self.assertEqual([], self.sent)
        return code, err

    def test_the_line_in_the_program_allows_it(self):
        self.assertRegex((DIR / "forge_token.py").read_text(encoding="utf-8"), r"(?m)^APPROVED = True  # only a reviewed change of this line ",
                         "that line is changed by a pull request of its own, which the owner approves")
        self.assertTrue(FORGE_TOKEN_APPROVED(), "the run reads the same line")

    def test_without_that_approval_it_makes_none_and_connects_to_nothing(self):
        code, err = self.identity(approved=False)
        self.assertEqual((2, 2, []), (code, self.code, self.sent), err)
        self.assertIn("REFUSED: no forge token: that a forge token is made for `identity` is not approved yet", err)
        self.assertIn("\nno forge token was made\n", err)
        self.assertEqual([("read main", "github.com", "192.0.2.1:443")], record(err), "and it connected to nothing")
        self.assertFalse((self.beside / "asked").exists())

    def test_a_run_without_that_approval_asks_nobody_and_knows_that_there_is_no_token(self):
        for said, approved in (("APPROVED = False  # x", False), ("APPROVED = True  # x", True), ("# APPROVED = True", False),
                               ("APPROVED = Truely", False)):
            (self.dir / "forge_token.py").write_text(f'"""x"""\n{said}\n', encoding="utf-8")
            with self.subTest(said), mock.patch.object(places, "__file__", str(self.dir / "places.py")):
                self.assertEqual(approved, FORGE_TOKEN_APPROVED())
        service = self.service()
        with mock.patch.object(tool, "forge_token_approved", lambda: False):
            code, err = self.run_alone()
        self.assertEqual((2, "nobody asked for a forge token, and none was made\n"), (code, service.communicate(timeout=60)[0]), err)
        self.assertIn("REFUSED: no forge token was made: that one is made for `identity` is not approved yet", err)
        self.assertNotIn("NOT PROVEN GONE", err)

    def beside_it(self, **gone):
        """What the container beside it left: nothing, or its last word."""
        shutil.rmtree(self.beside / "ask-forge", ignore_errors=True)
        shutil.rmtree(self.beside / "login", ignore_errors=True)
        (self.beside / "ask-forge").mkdir()
        (self.beside / "login/forge").mkdir(parents=True)
        if gone:
            (self.beside / "login/forge/gone").write_text(json.dumps({"connections": [], **gone}), encoding="utf-8")

    def test_when_nobody_knows_whether_there_is_one_no_name_is_made_up(self):
        for gone in ({}, {"name": None, "problem": "x"}):
            with self.subTest(gone), mock.patch.object(tool, "FORGE_S", 60 if gone else 0):
                self.beside_it(**gone)
                started = time.monotonic()
                code, err = self.run_alone()
                self.assertEqual(5, code, err)
                self.assertIn(f"\nit is not known whether a forge token was made. Its name, if there is one, is in {tool.LOGS} forge-token\n", err)
                self.assertNotRegex(err, "relay-agent-host-run-|delete from|no forge token was made")
                self.assertLess(time.monotonic() - started, 60, "it does not wait for more when the last word is there")

    def test_without_an_answer_the_name_comes_with_the_last_word(self):
        """Somebody stopped the container while it made the token: the answer was there for a moment, and this side did not see it."""
        name = "relay-agent-host-run-20261228090000-0123abcd"
        for gone, code, said in (({"name": name, "problem": "the database still lists it"}, 5,
                                  rf"the forge token {name} IS NOT PROVEN GONE: .* and name='{name}';"),
                                 ({"name": name, "problem": ""}, 2, rf"(?m)^forge token {name} deleted, and refused at its next use$"),
                                 ({"name": "", "problem": ""}, 2, r"(?m)^no forge token was made$")):
            with self.subTest(gone):
                self.beside_it(**gone)
                got, err = self.run_alone()
                self.assertEqual(code, got, err)
                self.assertRegex(err, said)
                self.assertRegex(err, rf"REFUSED: the container that makes the forge token gave no answer\. The same line typed again works: "
                                      rf".*{re.escape(tool.LOGS)} forge-token\. Nothing was sent to a host")
                self.assertEqual(code == 5, "delete from" in err)

    def test_it_is_made_for_one_run_and_gone_after_it(self):
        def meanwhile():
            answer = self.beside / "login/forge/answer"
            end = time.monotonic() + 20
            while answer.exists() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertFalse(answer.exists(), "it is there until it was read, and not as long as the run takes")

        clients = []
        self.answers = lambda handler: (clients.append(handler.headers["User-Agent"]), handler.send_error(401))
        self.meanwhile = meanwhile
        code, err = self.identity()
        self.assertEqual(["relay-agent-forge-token/1"], clients, "it names itself: else the forge's public address may answer, and not the forge")
        self.assertEqual((0, 0, []), (code, self.code, self.rows()), err + self.out)
        self.assertEqual([[self.TOKEN, "the cluster's for relay-agent-iac-bootstrap"]], self.sent, "in the order in which the script reads them")
        asked = (self.beside / "asked").read_text(encoding="utf-8").splitlines()
        made, = [line for line in asked if "generate-access-token" in line]
        self.assertRegex(made, r"^exec pod/one --namespace=gitea --container=gitea -- timeout -k 5 30 gitea admin user generate-access-token --username chifor "
                               r"--token-name relay-agent-host-run-\d{14}-[0-9a-f]{8} --scopes read:repository --raw$")
        self.assertRegex(err, r"(?m)^forge token (\S+) made for this run$(.|\n)*^the run itself ended with 0$(.|\n)*"
                              r"^forge token \1 deleted, and refused at its next use$")
        cluster = API, f"{API}:6443"
        self.assertEqual(["GET /api/v1/repos/cchifor/ailab/branch_protections/main HTTP/1.1"], self.asked_forge)
        self.assertEqual([("read main", "github.com", "192.0.2.1:443"), ("look for the forge", *cluster),
                          *[("delete the forge tokens of earlier runs", *cluster)] * 2, ("make the forge token", *cluster),
                          ("log in to the host", "192.168.0.4", "192.168.0.4:22"), *[("delete the forge token", *cluster)] * 2,
                          ("prove that the forge token is gone", "127.0.0.1", f"127.0.0.1:{self.port}")], record(err))
        self.assertEqual(record(self.out), [entry for entry in record(err) if entry[0] not in ("read main", "log in to the host")])

    def test_it_is_gone_however_the_run_ends(self):
        for end, code in ((3, 3), (124, 124), (255, 255), (tool.Refused("x"), 2), (OSError(), 2), (ValueError(self.TOKEN), 6)):
            with self.subTest(end):
                self.end = end
                got, err = self.identity()
                self.assertEqual((code, 0, []), (got, self.code, self.rows()), self.out)
                self.assertEqual(isinstance(end, int), f"\nthe run itself ended with {end}\n" in err)
                self.assertNotIn("on the host ended with", err, "255 is the word of ssh, and a 124 may be this side's own")
        for end in (KeyboardInterrupt(), SystemExit(143)):
            with self.subTest(end), self.assertRaises(type(end)):
                self.end = end
                self.identity()
            self.assertEqual((0, []), (self.code, self.rows()), self.out)

    def test_a_run_that_is_killed_leaves_none(self):
        """Nothing of it can say so: the lock on its file is gone with it."""
        code = ("import pathlib, sys, time; sys.path.insert(0, sys.argv[1]); import relay_agent_host_run as t; here = pathlib.Path(sys.argv[2]); "
                "t.ASK_FORGE, t.LOGIN, t.forge_token_approved = here / 'ask-forge', here / 'login', lambda: True\n"
                "with t.forge_token(): print('has it', flush=True); time.sleep(120)")
        service = self.service()
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(REPO / "scripts"), str(self.beside)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as run:
            self.assertEqual("has it\n", run.stdout.readline())
            self.assertEqual((1, None), (len(self.rows()), service.poll()))
            run.kill()
        out = service.communicate(timeout=60)[0]
        self.assertEqual((0, []), (service.returncode, self.rows()), out)
        self.assertFalse((self.beside / "ask-forge/done").exists())

    def test_whoever_stops_it_waits_until_the_token_is_gone(self):
        def answers(handler):  # the second signal comes while the program waits for this answer, so in the middle of what it does at its end
            self.child.send_signal(signal.SIGTERM)
            time.sleep(0.1)
            handler.send_error(401)

        self.meanwhile, self.answers = lambda: self.child.send_signal(signal.SIGTERM), answers
        code, err = self.identity()
        self.assertEqual((0, 143, []), (code, self.code, self.rows()), self.out)
        self.assertIn("deleted, and refused at its next use", err)

    def test_a_run_without_an_end_does_not_keep_it(self):
        self.meanwhile = lambda: self.child.wait(60)
        code, err = self.identity(hold=0.5)
        self.assertEqual((0, 0, []), (code, self.code, self.rows()))
        self.assertIn("the run was not over after 0.5 s", self.out)

    def test_a_token_that_is_not_proven_gone_is_said_and_is_a_failure(self):
        elsewhere, asked_elsewhere = self.server(lambda handler: handler.send_error(401))

        def redirect(handler):  # behind it another service may answer 401 to anybody, and it would have the token
            handler.send_response(302)
            handler.send_header("Location", f"http://127.0.0.1:{elsewhere}/login")
            handler.end_headers()

        for answers, needle in ((lambda handler: handler.send_error(200), "answered with 200"), (redirect, "answered with 302"),
                                (lambda handler: handler.send_error(403), "answered with 403"),
                                (lambda handler: handler.wfile.write(b"garbage\r\n"), "answered with None"),
                                (lambda handler: None, "answered with None")):
            with self.subTest(needle):
                self.answers = answers
                code, err = self.identity()
                self.assertEqual((5, 5, []), (code, self.code, asked_elsewhere), self.out)
                self.assertRegex(err, rf"the run itself ended with 0(.|\n)*IS NOT PROVEN GONE:.*{needle}.*Delete it now .* delete from access_token where ")
        for self.end, said in ((ValueError(self.TOKEN), "THAT THIS PROGRAM DOES NOT KNOW: ValueError at "), (OSError(self.TOKEN), "REFUSED: OSError. ")):
            code, err = self.identity()  # both are said, and the token counts more
            self.assertEqual((5, 5), (code, self.code), err)
            self.assertRegex(err, rf"{re.escape(said)}(.|\n)*IS NOT PROVEN GONE")
        self.end = 0
        (self.beside / "keeps").touch()
        self.has(rows=[])
        code, err = self.identity()
        self.assertEqual((5, 5, 1), (code, self.code, len(self.rows())))
        name, = self.rows()
        self.assertRegex(err, rf"IS NOT PROVEN GONE: the database still lists it.* and name='{name}';")

    def test_an_answer_that_is_no_token_sends_nothing_and_is_deleted_by_name(self):
        for made in ("", "Error: no such user", self.TOKEN + "0"):
            with self.subTest(made):
                (self.beside / "made").write_text(made, encoding="utf-8")
                code, err = self.identity()
                self.assertEqual((5, 5, [], []), (code, self.code, self.rows(), self.sent), err)
                self.assertIn("REFUSED: no forge token: the forge made no token. Nothing was sent to a host", err)
                self.assertRegex(err, "IS NOT PROVEN GONE: it is not known whether the forge made it after all. It was deleted by its name twice, ")

    def deletions(self):
        return len(re.findall(r"(?m)^connection \S+ delete the forge token: ", self.out)) / 2  # each looks for the primary first

    def test_a_token_that_the_forge_makes_after_its_kubectl_was_cut_off_does_not_stay(self):
        """The program in the pod goes on without that kubectl. A signal while this one waits for its end changes nothing."""
        def stop():
            self.until((self.beside / "comes").exists)
            time.sleep(4)  # 3 s are the time of that kubectl, and then it waits for 3 s
            self.child.send_signal(signal.SIGTERM)

        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                self.has(late=4.5, rows=[])
                (self.beside / "comes").unlink(missing_ok=True)
                beside = threading.Thread(target=stop if stopped else lambda: None)
                beside.start()
                code, err = self.identity()
                beside.join(60)
                self.assertFalse((self.beside / "comes").exists(), "the row came while this program was still there")
                self.assertEqual((5, 5, [], [], 2), (code, self.code, self.rows(), self.sent, self.deletions()), err + self.out)
                self.assertIn("deleted by its name twice, the first time 3 s after that kubectl had ended, and the database does not list it", err)

    def test_a_row_that_comes_after_the_first_deletion_is_deleted_too(self):
        """The database had been told to write it before the program in the pod was ended."""
        (self.beside / "made").write_text("", encoding="utf-8")
        (self.beside / "later").touch()
        code, err = self.identity()
        self.assertEqual((5, 5, [], 2), (code, self.code, self.rows(), self.deletions()), err + self.out)
        self.assertFalse((self.beside / "later").exists())

    def test_of_the_two_deletions_the_last_one_counts(self):
        (self.beside / "made").write_text("", encoding="utf-8")
        for keeps, left, said in (("keeps-once", 0, "It was deleted by its name once, and before that in vain, and the database does not list it"),
                                  ("keeps", 1, "IS NOT PROVEN GONE: the database still lists it. Delete it now")):
            with self.subTest(keeps):
                self.has(rows=[])
                (self.beside / keeps).touch()
                code, err = self.identity()
                self.assertEqual((5, 5, left, 2), (code, self.code, len(self.rows()), self.deletions()), err + self.out)
                self.assertIn(said, err)
                self.assertNotIn("deleted by its name twice", err)

    def test_the_two_limits_are_longer_than_the_longest_way(self):
        """How long a run waits for the container beside it, and how long Docker waits for the end of that one."""
        import forge_token  # not on Windows
        kubectl_s, = re.findall(r"capture_output=True, timeout=(\d+)\)", (DIR / "cluster_token.py").read_text(encoding="utf-8"))
        forge_s, = re.findall(r"super\(\).__init__\(name, port, timeout=(\d+),", (DIR / "forge_token.py").read_text(encoding="utf-8"))
        self.assertGreaterEqual(forge_token.ENDED_S[0], forge_token.POD_S + forge_token.KILL_S + 5)
        ways = {}
        for made in (self.TOKEN, ""):
            (self.beside / "made").write_text(made, encoding="utf-8")
            (self.beside / "asked").unlink(missing_ok=True)
            self.identity()
            asked = (self.beside / "asked").read_text(encoding="utf-8").splitlines()
            before = 1 + max(number for number, line in enumerate(asked) if "generate-access-token" in line)
            ways[made] = int(kubectl_s) * before, int(kubectl_s) * (len(asked) - before) + (3 * int(forge_s) if made else sum(forge_token.ENDED_S))
        self.assertEqual({self.TOKEN: (300, 210), "": (300, 285)}, ways, "the numbers in forge_token.py")
        self.assertGreater(FORGE_S, max(max(way) for way in ways.values()))
        grace = yaml.safe_load((DIR / "compose.yaml").read_text(encoding="utf-8"))["services"]["forge-token"]["stop_grace_period"]
        self.assertGreater(60 * int(grace.removesuffix("m")), max(map(sum, ways.values())))

    def test_who_cannot_delete_a_token_makes_none(self):
        (self.beside / "no-primary").touch()
        code, err = self.identity()
        self.assertEqual((2, 2, [], []), (code, self.code, self.rows(), self.sent), err)
        self.assertIn("found no running pod cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary in databases", err)
        self.assertNotIn("generate-access-token", (self.beside / "asked").read_text(encoding="utf-8"))
        self.assertIn("\nno forge token was made\n", err)

    def names_from(self, *ago):
        now = time.time()
        return [f"relay-agent-host-run-{time.strftime('%Y%m%d%H%M%S', time.gmtime(now - seconds))}-0123abcd" for seconds in ago]

    def test_the_word_sweep_takes_away_what_a_run_left_and_makes_nothing(self):
        """The operator's line for a token that is there after the last run. It counts for it neither whether a token is approved, nor what a
        run and the container beside it have said to each other, and it does not touch that."""
        (old, older, young), foreign = self.names_from(3700, 90000, 60), ["another", "relay-agent-host", "relay-agent-host-ran-20200101000000-0123abcd"]
        cluster, gone = API, "forge token(s) of earlier runs deleted,"
        for has, stays, code, said in (([old, *foreign, older], foreign, 0, f"2 {gone} and the database has none of this program any more\n"),
                                       (foreign, foreign, 0, f"0 {gone} and the database has none of this program any more\n"),
                                       ([old, young, *foreign], [young, *foreign], 5, f"1 {gone} 1 STILL THERE. One of less than an hour ago stays")):
            for approved in (False, True):
                with self.subTest(has, approved=approved):
                    self.has(rows=has)
                    (self.beside / "asked").unlink(missing_ok=True)
                    self.beside_it(name=young, problem="")
                    for word in ("held", "ready", "taken"):
                        (self.beside / "ask-forge" / word).touch()
                    before = (self.beside / "login/forge/gone").read_bytes()
                    out = self.service("sweep", approved=approved, again=True).communicate(timeout=60)[0]
                    self.assertEqual((code, stays), (self.child.returncode, self.rows()), out)
                    self.assertIn(said, out)
                    self.assertEqual([("delete the forge tokens of earlier runs", cluster, f"{cluster}:6443")] * 2, record(out))
                    self.assertNotIn("generate-access-token", (self.beside / "asked").read_text(encoding="utf-8"))
                    self.assertEqual((["gone"], before), (names_in(self.beside / "login/forge"), (self.beside / "login/forge/gone").read_bytes()))
        self.assertEqual([], self.asked_forge, "it has no token that it could show the forge")

    def test_a_sweep_that_has_not_seen_that_none_is_left_says_so(self):
        old, = self.names_from(4000)
        self.has(rows=[old])
        elsewhere = {"clusters": [{"cluster": {**CLUSTER, "server": "https://192.0.2.66:6443"}}], "users": [{"user": USER}]}
        for prepare, said in ((lambda: (self.beside / "keeps").touch(), "0 forge token(s) of earlier runs deleted, 1 STILL THERE"),
                              (lambda: (self.beside / "no-primary").touch(), "WHETHER A FORGE TOKEN IS LEFT: found no running pod cnpg.io/cluster=infra-pg"),
                              (lambda: self.has(view=elsewhere), "WHETHER A FORGE TOKEN IS LEFT: 192.0.2.66:6443 is not connected to"),
                              (lambda: self.has(view=[]), "WHETHER A FORGE TOKEN IS LEFT: AttributeError")):
            with self.subTest(said):
                prepare()
                out = self.service("sweep").communicate(timeout=60)[0]
                self.assertEqual((5, [old]), (self.child.returncode, self.rows()), out)
                self.assertIn(said, out)
                self.assertLessEqual({step for step, *_ in record(out)}, {"delete the forge tokens of earlier runs"}, "and it names no step of a run")

    def test_what_an_earlier_run_left_goes_first_and_nothing_else(self):
        left, young = self.names_from(4000, 60)
        self.has(rows=[left, young, "another", "relay-agent-host"])
        self.meanwhile = lambda: self.assertNotIn(left, self.rows())
        with mock.patch.object(self, "rows", lambda real=self.rows: [row for row in real() if row not in (young, "another", "relay-agent-host")]):
            code, err = self.identity()
        self.assertEqual((0, [young, "another", "relay-agent-host"]), (code, self.rows()), err)
        self.assertIn("1 forge token(s) of earlier runs deleted", err)

    def test_a_kubeconfig_that_leads_elsewhere_is_refused(self):
        """Also one that leads to the forge, which this program may connect to, but not with a login to the cluster."""
        for server in ("https://192.0.2.66:6443", f"https://127.0.0.1:{self.port}"):
            with self.subTest(server):
                self.has(view={"clusters": [{"cluster": {**CLUSTER, "server": server}}], "users": [{"user": USER}]})
                code, err = self.identity()
                self.assertEqual((2, 2, [], []), (code, self.code, self.sent, self.asked_forge), err)
                self.assertRegex(err, rf"(?m)^connection \S+ look for the forge: \S+ -:\d+ REFUSED: it is none of {re.escape(API)}:6443$")

    def test_it_takes_no_word_and_ends_when_nobody_asks(self):
        for words in (("sh",), ("sweep", "all"), ("", "sweep"), ("--sweep",)):
            self.assertIn("this program takes no word but `sweep`", self.service(*words).communicate(timeout=60)[0])
            self.assertEqual((2, False), (self.child.returncode, (self.beside / "asked").exists()))
        service = self.service()
        tool.nobody_asks()
        self.assertEqual(("nobody asked for a forge token, and none was made\n", 0), (service.communicate(timeout=60)[0], service.returncode))
        self.assertFalse((self.beside / "asked").exists())
        # A run that asks only now, because its time was up while main was fetched: it waits for nobody, and no token is made up.
        (self.beside / "ask-forge/done").unlink()
        started = time.monotonic()
        code, err = self.run_alone()
        self.assertEqual(2, code, err)
        self.assertIn("\nno forge token was made\n", err)
        self.assertLess(time.monotonic() - started, tool.FORGE_S)

    def test_the_word_that_nobody_asked_is_no_answer_for_who_asks_later(self):
        """A run is held before its question, the container beside it ends by its time, and the line is typed once more. Then that container
        starts again, and what it has said before is still there."""
        self.beside_it(name="", problem="")
        service = self.service(again=True)
        self.until(lambda: not (self.beside / "login/forge/gone").exists())
        code, _, err = call("run", "--host", "192.168.0.4", "--approved", self.line, "identity")
        self.assertEqual((0, 0, 1, []), (code, service.wait(60), len(self.sent), self.rows()), err + service.communicate()[0])
        self.assertRegex(err, r"(?m)^forge token (\S+) made for this run$(.|\n)*^forge token \1 deleted, and refused at its next use$")

    def test_a_run_gets_no_second_token(self):
        """Docker Compose has put this container in the place of another one, while a run was at work with the token from that one. The run
        reads at its end what became of its own token, so that word stays as it is."""
        name = "relay-agent-host-run-20261228090000-0123abcd"
        for gone, said in (({"name": name, "problem": "the database still lists it"}, ("held", "ready", "taken")),
                           ({"name": name, "problem": ""}, ("held", "ready")), ({}, ("held", "ready", "taken")),
                           ({"name": name, "problem": ""}, ("held", "ready", "taken", "done"))):
            with self.subTest(gone, said=said):
                self.beside_it(**gone)
                for word in said:
                    (self.beside / "ask-forge" / word).touch()
                word = self.beside / "login/forge/gone"
                before = word.read_bytes() if gone else None
                service = self.service(again=True)
                self.assertRegex(service.communicate(timeout=60)[0], r"\AREFUSED: a run had its forge token already\b.*\n\Z")
                self.assertEqual((2, before), (service.returncode, word.read_bytes() if word.exists() else None))
                self.assertEqual((False, []), ((self.beside / "asked").exists(), self.rows()), "it asked nobody and made none")

    def killed_before_it_hands_it_over(self):
        """-> the name of the token. A run has asked, and this program is killed when the forge has made the token and nobody has it yet."""
        (self.beside / "asked").unlink(missing_ok=True)  # of a run before this one
        service = self.service()
        (self.beside / "hold").touch()
        for name in ("held", "ready"):
            (self.beside / "ask-forge" / name).touch()
        self.until(lambda: (self.beside / "asked").exists() and "generate-access-token" in (self.beside / "asked").read_text(encoding="utf-8"))
        service.kill()
        service.communicate(timeout=60)
        name = re.search(r"--token-name (\S+)", (self.beside / "asked").read_text(encoding="utf-8"))[1]
        (self.beside / "hold").unlink()
        self.until(lambda: name in (self.beside / "rows").read_text(encoding="utf-8"))  # what kubectl had begun goes on without it
        self.assertEqual(([name], ["tried"]), (self.rows(), names_in(self.beside / "login/forge")))
        (self.beside / "asked").unlink()
        return name

    def test_a_token_that_was_made_and_not_handed_over_is_named_and_no_second_one_is_made(self):
        """The line is typed again while the first run still waits for its answer, and Docker Compose starts this container once more beside it. The
        first one can also have been killed while it wrote its last word: then a half of that is there."""
        for half in (False, True):
            with self.subTest(half=half):
                self.has(rows=[])
                name = self.killed_before_it_hands_it_over()
                if half:
                    (self.beside / "login/forge/.gone").write_text('{"na', encoding="utf-8")
                out = self.service(again=True).communicate(timeout=60)[0]
                self.assertRegex(out, rf"\AREFUSED: a container before this one began to make the forge token {name}, and ended before .*\n\Z")
                self.assertEqual((5, [name], ["gone", "tried"]), (self.child.returncode, self.rows(), names_in(self.beside / "login/forge")))
                self.assertEqual(name, json.loads((self.beside / "login/forge/gone").read_text(encoding="utf-8"))["name"])
                self.assertFalse((self.beside / "asked").exists(), "it asked nobody")

    def test_the_run_beside_it_ends_at_once_and_says_the_name(self):
        """The same with a whole run, which waits for its answer when the first container is killed and the second one starts."""
        def second():
            self.until(lambda: (self.beside / "asked").exists() and "generate-access-token" in (self.beside / "asked").read_text(encoding="utf-8"))
            first.kill()
            first.communicate(timeout=60)
            (self.beside / "hold").unlink()
            self.until(lambda: "relay-agent-host-run-" in (self.beside / "rows").read_text(encoding="utf-8"))
            self.service(again=True)
            self.killed = time.monotonic()

        first, self.killed = self.service(), None
        (self.beside / "hold").touch()
        beside = threading.Thread(target=second)
        beside.start()
        with mock.patch.object(tool, "FORGE_S", 60):
            code, err = self.run_alone()
        beside.join(60)
        self.assertLess(time.monotonic() - self.killed, 40, "it did not wait until its time was up")
        out = self.child.communicate(timeout=60)[0]
        name, = self.rows()
        self.assertEqual((5, 5), (code, self.child.returncode), err + out)
        self.assertRegex(err, rf"(?m)^the forge token {name} IS NOT PROVEN GONE: the container that began to make it ended before it said what became "
                              rf"of it\. Delete it now .* and name='{name}';$")
        self.assertIn("Nothing was sent to a host", err)

    def test_a_word_that_cannot_be_read_makes_no_token_and_is_no_traceback(self):
        """What the run beside it reads then has no name (test_when_nobody_knows_whether_there_is_one_no_name_is_made_up)."""
        for place, text in (("gone", ""), ("gone", "[]"), ("gone", '{"problem": ""}'), ("tried", '{"na'), ("tried", "[]")):
            for taken in (False, True):
                with self.subTest(place, text=text, taken=taken):
                    self.beside_it()
                    for word in ("held", "ready", *["taken"] * taken):
                        (self.beside / "ask-forge" / word).touch()
                    (self.beside / "login/forge" / place).write_text(text, encoding="utf-8")
                    out = self.service(again=True).communicate(timeout=60)[0]
                    self.assertRegex(out, r"\AREFUSED: a run had its forge token already.*\n\Z" if taken else
                                     r"\AREFUSED: a container before this one left a word that cannot be read\. .*\n\Z")
                    self.assertEqual((2 if taken else 5, False, []), (self.child.returncode, (self.beside / "asked").exists(), self.rows()))
                    if taken:  # that run has the name, and says it at its end
                        self.assertEqual(text, (self.beside / "login/forge" / place).read_text(encoding="utf-8"))
                    else:
                        told = json.loads((self.beside / "login/forge/gone").read_text(encoding="utf-8"))
                        self.assertEqual((None, []), (told["name"], told["connections"]))
                        self.assertEqual(2, self.service(again=True).wait(60), "and one more makes none either")
                        self.child.communicate()

    def test_the_next_run_starts_after_a_good_end_and_after_a_crash(self):
        """Then no container uses the two directories any more, and Docker has emptied them (service)."""
        for before in (self.identity, self.killed_before_it_hands_it_over):
            with self.subTest(before.__name__):
                self.has(rows=[])
                before()
                left, self.sent = self.rows(), []
                self.has(rows=[])  # send() counts the token of its own run alone
                code, err = self.identity()
                self.assertEqual((0, 0, 1, []), (code, self.code, len(self.sent), self.rows()), err + self.out)
                self.assertEqual(before == self.killed_before_it_hands_it_over, bool(left))

    def test_a_run_that_has_asked_before_this_program_looks_gets_its_token(self):
        import fcntl  # not on Windows
        self.beside_it()
        with open(self.beside / "ask-forge/held", "w", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            (self.beside / "ask-forge/ready").touch()
            service = self.service(again=True)
            self.until(lambda: (self.beside / "login/forge/answer").exists())
            self.assertEqual(self.TOKEN, json.loads((self.beside / "login/forge/answer").read_text(encoding="utf-8"))["token"])
            for name in ("taken", "done"):
                (self.beside / "ask-forge" / name).touch()
            out = service.communicate(timeout=60)[0]
        self.assertEqual((0, [], ["gone"]), (service.returncode, self.rows(), names_in(self.beside / "login/forge")), out)

    def test_the_look_after_the_last_run_asks_for_the_same_names_as_sweep(self):
        """The runbook's statement stands in double quotes of the shell, so its own have a backslash."""
        page = (REPO / "docs/runbooks/relay-agent-bootstrap.md").read_text(encoding="utf-8")
        found, = re.findall(r'(?m)^  ("select name from access_token where .*")$', page)
        program = (DIR / "forge_token.py").read_text(encoding="utf-8")
        owner, prefix = re.search(r'(?m)^OWNER, SCOPE, PREFIX = "(\w+)", "[\w:]+", "([\w-]+)"$', program).groups()
        said = subprocess.run(["bash", "-c", f"printf %s {found}"], capture_output=True, text=True, timeout=60, check=True).stdout
        self.assertEqual(f"select name from access_token where uid=(select id from \"user\" where name='{owner}') and name like '{prefix}%' order by name", said)
        self.assertIn("MINE = f\"(select id from \\\"user\\\" where name='{OWNER}')\"\n", program)

    def test_what_an_earlier_run_said_is_not_taken_for_this_ones(self):
        self.service().kill()
        self.child.communicate(timeout=60)
        for left in ("held", "done"):
            with self.subTest(left):
                (self.beside / "ask-forge" / left).touch()
                with self.assertRaisesRegex(places.Refused, "is still there: try again in two minutes"), tool.forge_token():
                    self.fail("it went on")
                self.assertEqual([left], names_in(self.beside / "ask-forge"))
                (self.beside / "ask-forge" / left).unlink()

    def test_a_connection_is_in_its_log_before_it_is_made(self):
        service = self.service()
        (self.beside / "hold").touch()
        self.addCleanup((self.beside / "hold").unlink)
        for name in ("held", "ready"):
            (self.beside / "ask-forge" / name).touch()
        self.until(lambda: (self.beside / "asked").exists() and "generate-access-token" in (self.beside / "asked").read_text(encoding="utf-8"))
        service.kill()
        out = service.communicate(timeout=60)[0]
        self.assertEqual(["look for the forge", "delete the forge tokens of earlier runs", "delete the forge tokens of earlier runs",
                          "make the forge token"], [step for step, *_ in record(out)])
        name = re.search(r"--token-name (\S+)", (self.beside / "asked").read_text(encoding="utf-8"))[1]
        self.assertIn(f"\nnow it makes the forge token {name}\n", out, "the run sends people to this log for the name")

    def test_the_forge_has_to_show_the_certificate_of_its_name(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import forge_token as f; c = f.Forge('127.0.0.1', 'git.chifor.me', 443); "
                "print(c.address, c.host, c._context.check_hostname, c._context.verify_mode.name)")
        done = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(DIR)], capture_output=True, text=True, timeout=60)
        self.assertEqual("127.0.0.1 git.chifor.me True CERT_REQUIRED\n", done.stdout, done.stderr)


@unittest.skipUnless(sys.platform == "linux", "the remote part is for a Linux host")
class RemotePart(Base):
    """What the host runs, in a bash of this machine with a home of its own. It needs no sshd and no root."""

    def setUp(self):
        super().setUp()
        self.home = self.dir / "home"
        self.home.mkdir()
        self.data, self.digest = tool.build(self.commit)

    def start(self, log, around=(), **env):
        child = subprocess.Popen([*around, "bash", "-s", "--", str(len(self.data)), self.digest, "host"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env={**os.environ, "HOME": str(self.home), "RELAY_AGENT_BOOTSTRAP_LOG": str(log), **env})
        self.addCleanup(child.wait, 60)
        for step in (lambda: child.stdin.write(tool.REMOTE.encode() + self.data), child.stdin.close):
            with contextlib.suppress(BrokenPipeError):  # a refusal does not read to the end
                step()
        return child

    def ended(self, child):
        with child.stdout, child.stderr:
            return child.stdout.read().decode(), child.stderr.read().decode(), child.wait(60)

    def start_with_a_full_log(self):
        """What the host runs locks its log, and /dev/full is one file for the whole machine: two copies of these tests at the same time
        would refuse each other. So `flock` is a stand-in here, and it leaves a mark (`the_stand_in_was_asked`)."""
        (self.dir / "bin").mkdir(exist_ok=True)
        (self.dir / "bin/flock").write_text(f"#!/bin/sh\n: >{shlex.quote(str(self.dir / 'asked'))}\n")
        (self.dir / "bin/flock").chmod(0o755)
        (self.dir / "asked").unlink(missing_ok=True)
        return self.start("/dev/full", PATH=f"{self.dir}/bin:{os.environ['PATH']}")

    def the_stand_in_was_asked(self):
        self.assertTrue((self.dir / "asked").exists(), "another `flock` than the stand-in took a lock on the machine's /dev/full")

    def test_a_log_that_takes_nothing_is_said_and_changes_no_exit_code(self):
        """As when the packages filled the disk that the log is on."""
        for code in (0, 3):
            with self.subTest(code):
                (self.home / "code").write_text(str(code))
                out, err, got = self.ended(self.start_with_a_full_log())
                self.assertEqual(code, got, err)
                self.assertIn("ran: host in ", out)
                self.assertIn("the log /dev/full is not complete", err)
                self.assertEqual([], list(self.home.glob("relay-agent-bootstrap.*")))
                self.the_stand_in_was_asked()

    def test_a_log_with_a_hole_says_so_in_its_last_line(self):
        """The disk was full in between, and has room again at the end."""
        (self.dir / "bin").mkdir()
        (self.dir / "bin/tee").write_text("#!/bin/sh\ncat\nexit 1\n")
        (self.dir / "bin/tee").chmod(0o755)
        log = self.dir / "log"
        out, err, code = self.ended(self.start(log, PATH=f"{self.dir}/bin:{os.environ['PATH']}"))
        self.assertEqual(0, code, err)
        self.assertRegex(log.read_text(), r"Z exit 0 \(this log is not complete\)\n$")

    def test_when_the_time_is_up_after_the_work_the_log_says_that_it_was_done(self):
        """`timeout` ends with 124 then, whatever the script ends with."""
        (self.home / "late").touch()
        log = self.dir / "log"
        out, err, code = self.ended(self.start(log, around=("timeout", "--foreground", "-k", "20", "3")))
        self.assertEqual(124, code, err)
        self.assertIn("shown at the end", out)
        self.assertRegex(log.read_text(), r"Z exit 0\n$")

    def test_the_end_of_the_script_is_the_end_when_a_signal_comes_right_before_it(self):
        """The signal interrupts the waiting, and the script is gone before anybody looks again. `kill` takes its time here, so that it is."""
        (self.home / "hold").touch()
        slow = '() { builtin kill "$@"; local code=$?; if [ "$1" = -TERM ]; then sleep 2; fi; return "$code"; }'
        for code in (4, 0):
            with self.subTest(code):
                (self.home / "code").write_text(str(code))
                log = self.dir / f"log-{code}"
                child = self.start(log, **{"BASH_FUNC_kill%%": slow})
                while child.stdout.readline() not in (b"waiting\n", b""):  # its trap is there by then
                    pass
                child.send_signal(signal.SIGTERM)
                out, err, got = self.ended(child)
                self.assertIn("cleaned up", out)
                self.assertEqual(code, got, err)
                self.assertRegex(log.read_text(), rf"Z exit {code}\n$")

    def test_a_124_of_the_host_says_where_the_end_of_the_script_is(self):
        """One that comes before the time is up is the script's own, and needs no word."""
        for code, limit, said in ((124, 0, True), (0, 0, False), (124, tool.REMOTE_S, False)):
            with self.subTest(code, limit=limit), mock.patch.object(tool, "REMOTE_S", limit), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(code, tool.send(["sh", "-c", f"cat >/dev/null; exit {code}"], b"", []))
            self.assertEqual(said, "the last line `exit` of /var/log/relay-agent-bootstrap.log there: with `exit 0` the work was done" in err.getvalue())

    def test_a_host_that_has_no_room_refuses_and_nothing_runs(self):
        """As on the second try, after the packages filled the disk. 1 is the script's word for a difference that it found."""
        def fails(name, code):
            stand_in = self.dir / f"no-{name}"
            stand_in.mkdir()
            (stand_in / name).write_text(f"#!/bin/sh\necho 'stand-in: no space left on device' >&2\nexit {code}\n")
            (stand_in / name).chmod(0o755)
            return {"PATH": f"{stand_in}:{os.environ['PATH']}"}

        for what, log, env in (("log", self.dir / "nowhere/log", {}), ("mktemp", self.dir / "log", fails("mktemp", 1)),
                               ("head", self.dir / "log", fails("head", 1)), ("tar", self.dir / "log", fails("tar", 1))):
            with self.subTest(what):
                out, err, code = self.ended(self.start(log, **env))
                self.assertEqual((2, ""), (code, out), err)
                self.assertRegex(err, r"(?m)^REFUSED: .*Nothing was run, nothing was changed$")
                self.assertEqual([], list(self.home.iterdir()))

    def test_a_lost_connection_makes_no_hole_in_the_log(self):
        (self.home / "hold").touch()
        log = self.dir / "log"
        child = self.start(log)
        self.assertIn(b"ran: host", child.stdout.readline())
        child.stdout.close()
        child.stderr.close()
        time.sleep(0.5)
        before = log.read_text().count("waiting")
        time.sleep(0.5)
        (self.home / "hold").unlink()
        self.assertEqual(0, child.wait(60))
        self.assertGreater(log.read_text().count("waiting"), before, "what the script says still arrives")
        self.assertRegex(log.read_text(), r"Z exit 0\n$")

    def test_a_full_log_and_a_lost_connection_together_do_not_end_the_script(self):
        (self.home / "hold").touch()
        child = self.start_with_a_full_log()
        self.assertIn(b"ran: host", child.stdout.readline())
        child.stdout.close()
        child.stderr.close()
        time.sleep(1)  # some lines that nobody takes any more
        (self.home / "hold").unlink()
        child.wait(60)
        self.assertTrue((self.home / "rest").exists(), "it went on to its end")
        self.the_stand_in_was_asked()


HOSTS_KEY, CLUSTERS_LOGIN = "the key that logs in to a host", "a login to the cluster"


class Container(unittest.TestCase):
    """What the programs run in: scripts/relay-agent-host-run. The files are read here, and what enter.sh does is run."""

    RUN = "docker compose -f scripts/relay-agent-host-run/compose.yaml run"
    KUBECONFIG = "${AILAB_MAIN:-../..}/kubernetes/infra/_out/kubeconfig"
    # Everything that a service may be lent, and what it could do with it. A source that is not here fails the tests: say it here first.
    GIVES = {"..": None, ".": None, "./passwd": None, "~/.ssh/id_ed25519": HOSTS_KEY, KUBECONFIG: CLUSTERS_LOGIN,
             # Each `token` holds one token of ten minutes for one login in OpenBao, and no way to make another; `token-forge` one forge token
             # with one scope to read, for one run. Each `ask` holds the words of who asks.
             "token": None, "ask": None, "token-identity": None, "ask-identity": None, "token-forge": None, "ask-forge": None}
    # Every word that a service may have. One that is not here could give it something too: env_file, secrets, configs, volumes_from, extends.
    WORDS = {"image", "entrypoint", "volumes", "depends_on", "environment", "networks", "network_mode", "init", "user", "read_only", "cap_drop",
             "security_opt", "ulimits", "tmpfs", "cpus", "mem_limit", "memswap_limit", "pids_limit", "stop_grace_period"}
    VARIABLES = {"HOME", "PYTHONDONTWRITEBYTECODE"}

    @classmethod
    def setUpClass(cls):
        cls.text = (DIR / "compose.yaml").read_text(encoding="utf-8")
        cls.compose = yaml.safe_load(cls.text)

    def enter_below(self, tmp):
        """enter.sh with the directories of the container below TMP, whatever name that has."""
        text, there = (DIR / "enter.sh").read_text(encoding="utf-8"), shlex.quote(str(tmp))
        self.assertEqual((3, 2), (text.count(" /checkout/"), text.count(" /login/")))
        (tmp / "enter.sh").write_text(text.replace(" /checkout/", f" {there}/checkout/").replace(" /login/", f" {there}/login/"))

    def against_the_rule(self, compose):
        """THE RULE: no service has the key to the hosts together with a login to the cluster, or with a way to get one. -> what breaks it.
        It is asked of every service that the file has, so also of one that comes later, and what it does not know breaks it."""
        found = []
        for name, service in compose["services"].items():
            found += [f"{name}: the word {word} is not known" for word in sorted(set(service) - self.WORDS)]
            found += [f"{name}: the variable {word} is not known" for word in sorted(set(service.get("environment") or ()) - self.VARIABLES)]
            sources = [mount.get("source") if isinstance(mount, dict) else mount for mount in service.get("volumes") or ()]
            found += [f"{name}: what {source} gives is not known" for source in sources if source not in self.GIVES]
            if (network := service.get("network_mode", "none")) != "none":
                found.append(f"{name}: what the network of {network} gives is not known")
            if {HOSTS_KEY, CLUSTERS_LOGIN} <= {self.GIVES.get(source) for source in sources}:
                found.append(f"{name}: both")
        return found

    def test_no_service_has_the_key_to_the_hosts_and_a_login_to_the_cluster(self):
        self.assertEqual([], self.against_the_rule(self.compose))
        gives = {name: {self.GIVES[mount["source"]] for mount in service["volumes"]} - {None} for name, service in self.compose["services"].items()}
        self.assertEqual({"archive": set(), "dry-run": {HOSTS_KEY}, "run": {HOSTS_KEY}, "run-identity": {HOSTS_KEY}, "look": {CLUSTERS_LOGIN},
                          "token": {CLUSTERS_LOGIN}, "token-identity": {CLUSTERS_LOGIN}, "forge-token": {CLUSTERS_LOGIN}}, gives)

    def test_the_rule_sees_every_way_around_it(self):
        def lent(source):
            return {"type": "bind", "source": source, "target": "/x", "read_only": True}

        services = self.compose["services"]
        for title, name, change, needle in (
                ("run gets the kubeconfig", "run", {"volumes": [*services["run"]["volumes"], lent(self.KUBECONFIG)]}, "run: both"),
                ("token gets the key", "token", {"volumes": [*services["token"]["volumes"], lent("~/.ssh/id_ed25519")]}, "token: both"),
                ("a later service has both", "later", {"volumes": [lent("~/.ssh/id_ed25519"), lent(self.KUBECONFIG)]}, "later: both"),
                ("the kubeconfig of the user", "run", {"volumes": [lent("~/.kube/config")]}, "run: what ~/.kube/config gives"),
                ("the whole checkout, with what is not in git", "run", {"volumes": [lent("../..")]}, "run: what ../.. gives"),
                ("the home directory, in short form", "later", {"volumes": ["~:/x:ro"]}, "later: what ~:/x:ro gives"),
                ("Docker itself", "run", {"volumes": [lent("/var/run/docker.sock")]}, "run: what /var/run/docker.sock gives"),
                ("a secret", "run", {"secrets": ["kubeconfig"]}, "run: the word secrets"),
                ("the mounts of another one", "run", {"volumes_from": ["token"]}, "run: the word volumes_from"),
                ("the network of the workstation", "look", {"network_mode": "host"}, "look: what the network of host gives"),
                ("the network of another one", "run", {"network_mode": "service:token"}, "run: what the network of service:token gives"),
                ("variables from a file", "run", {"env_file": ["x"]}, "run: the word env_file"),
                ("a variable", "run", {"environment": {"KUBECONFIG": "/x"}}, "run: the variable KUBECONFIG")):
            with self.subTest(title):
                compose = copy.deepcopy(self.compose)
                compose["services"][name] = {**compose["services"].get(name, {}), **change}
                self.assertRegex("\n".join(self.against_the_rule(compose)), re.escape(needle))

    SAFE = {"init": True, "user": "1000:1000", "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
            "ulimits": {"core": 0}}

    def bind(self, source, target):
        return {"type": "bind", "source": source, "target": target, "read_only": True, "bind": {"create_host_path": False}}

    def test_no_service_has_a_right_that_it_does_not_need(self):
        """The whole of each service stands here, so whatever is added to one is seen."""
        services = copy.deepcopy(self.compose["services"])
        images = {name: service.pop("image") for name, service in services.items()}
        common = [self.bind("..", "/checkout/scripts"), self.bind("./passwd", "/etc/passwd")]
        key = self.bind("~/.ssh/id_ed25519", "/login/id_ed25519")

        def takes(account, end=""):
            return {"depends_on": {f"token{end}": {"condition": "service_started"}}, "volumes": [
                *common, key, {"type": "volume", "source": f"token{end}", "target": f"/login/{account}", "read_only": True},
                {"type": "volume", "source": f"ask{end}", "target": "/ask"}]}

        identity = takes("relay-agent-iac-bootstrap", "-identity")
        identity["depends_on"]["forge-token"] = {"condition": "service_started"}
        identity["volumes"] += [{"type": "volume", "source": "token-forge", "target": "/login/forge", "read_only": True},
                                {"type": "volume", "source": "ask-forge", "target": "/ask-forge"}]
        for name, starts, more in (
                ("archive", ["archive"], {"volumes": common}),
                ("dry-run", ["run", "--dry-run"], {"volumes": [*common, key]}),
                ("run", ["run"], takes(ACCOUNT)),
                ("run-identity", ["run"], identity)):
            self.assertEqual({
                **self.SAFE, "entrypoint": ["sh", "/checkout/scripts/relay-agent-host-run/enter.sh", *starts],
                "tmpfs": ["/home/hostrun:mode=0700,uid=1000,gid=1000,size=512m,noexec,nosuid,nodev"],
                "environment": {"HOME": "/home/hostrun", "PYTHONDONTWRITEBYTECODE": "1"}, "cpus": 2, "mem_limit": "1g", "memswap_limit": "1g",
                "pids_limit": 256, "networks": ["out"], **more}, services.pop(name), name)
        # These have no variable at all, no proxy and no KUBECONFIG: their one login is the file, and their one command is the entrypoint.
        own, forges = cluster_token.ACCOUNTS

        def meets(end):
            return {"networks": ["api"]}, [{"type": "volume", "source": f"token{end}", "target": "/answer"},
                                           {"type": "volume", "source": f"ask{end}", "target": "/ask", "read_only": True}]

        for name, program, (more, volumes) in (
                ("look", ["cluster_token.py", "look"], ({"network_mode": "none"}, [])), ("token", ["cluster_token.py", own], meets("")),
                ("token-identity", ["cluster_token.py", forges], meets("-identity")), ("forge-token", ["forge_token.py"], meets("-forge"))):
            self.assertEqual({
                **self.SAFE, "entrypoint": ["/usr/bin/python3", "-I", "-B", f"/program/{program[0]}", *program[1:]], "cpus": 1,
                "mem_limit": "256m", "memswap_limit": "256m", "pids_limit": 64, "volumes": [
                    self.bind(".", "/program"), self.bind(self.KUBECONFIG, cluster_token.KUBECONFIG), *volumes],
                **({"stop_grace_period": "10m"} if name == "forge-token" else {}), **more}, services.pop(name), name)
        self.assertEqual({}, services)
        self.assertEqual({"name", "services", "volumes", "networks", "x-safe", "x-base", "x-kubectl", "x-asks", "x-lent", "x-memory"}, set(self.compose))
        image = r"docker\.io/[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}"
        for name, found in images.items():
            self.assertRegex(found, rf"\A{image}\Z", name)
        self.assertEqual(2, len(set(images.values())))
        for word in ("privileged", "docker.sock", "cap_add", "ports:", "devices", "build:", "pull_policy", "secrets:"):
            self.assertNotIn(word, self.text)
        self.assertEqual([], sorted(path.name for path in DIR.glob("*ocker*")), "nothing is built")

    def test_the_program_names_the_container_whose_log_it_sends_people_to(self):
        self.assertEqual(self.RUN.removesuffix("run") + "logs", tool.LOGS)
        self.assertEqual(set(cluster_token.ACCOUNTS), set(tool.SERVICE))
        for account, service in tool.SERVICE.items():
            self.assertEqual(["/program/cluster_token.py", account], self.compose["services"][service]["entrypoint"][-2:])
        self.assertIn("forge-token", self.compose["services"])

    def test_what_the_two_share_is_in_memory_and_belongs_to_them_alone(self):
        memory = {"driver": "local", "driver_opts": {"type": "tmpfs", "device": "tmpfs",
                                                     "o": "size=64k,mode=0700,uid=1000,gid=1000,noexec,nosuid,nodev,noswap"}}
        pairs = {"": ("run", "token"), "-identity": ("run-identity", "token-identity"), "-forge": ("run-identity", "forge-token")}
        self.assertEqual({f"{word}{end}": memory for end in pairs for word in ("token", "ask")}, self.compose["volumes"])
        users = {}
        for name, service in self.compose["services"].items():
            for mount in service["volumes"]:
                if mount["type"] == "volume":
                    users.setdefault(mount["source"], []).append((name, mount.get("read_only", False)))
        self.assertEqual({f"token{end}": [(asks, True), (gives, False)] for end, (asks, gives) in pairs.items()}
                         | {f"ask{end}": [(asks, False), (gives, True)] for end, (asks, gives) in pairs.items()}, users,
                         "one writes, one reads, and nobody else")

    def test_the_networks_are_its_own_and_not_the_one_of_the_hosts(self):
        inventory, subnets = (REPO / "inventory/hosts.yml").read_text(encoding="utf-8"), []
        self.assertEqual({"out", "api"}, set(self.compose["networks"]))
        for network in self.compose["networks"].values():
            self.assertEqual(["ipam"], list(network), "a network of this file, and not one that is there already")
            subnet = ipaddress.ip_network(network["ipam"]["config"][0]["subnet"])
            self.assertFalse(any(subnet.overlaps(other) for other in (*subnets, ipaddress.ip_network("192.168.0.0/16"))))
            self.assertNotRegex(inventory, rf"\b{re.escape(str(subnet.network_address).rpartition('.')[0])}\.")
            subnets.append(subnet)

    def test_the_file_says_where_they_connect_and_what_does_not_hold_them(self):
        said = " ".join(line.lstrip("# ") for line in self.text.split("\nname:")[0].splitlines())
        for name, port in (places.GITHUB, places.CLUSTER, places.FORGE):
            self.assertIn(f"{name}, port {port}", said)
        self.assertRegex(said, rf"192\.168\.2\.2, \.3 or \.4 +dry-run, run and run-identity, port {places.SSH}: the one host of --host")
        self.assertRegex(said, r"nowhere +look: it has no network")
        for limit in ("NO CONTAINER HAS THE KEY THAT LOGS IN TO A HOST AND A LOGIN TO THE CLUSTER TOGETHER",
                      "THE NETWORKS BELOW. Docker Compose cannot limit a container by destination",
                      "a git, an ssh or a kubectl that does not do what its arguments say",
                      "`--entrypoint`, `-e` and `-v` of `docker compose run` start something else",
                      "every container runs as the user 1000.", "`noswap`, which keeps the tokens out of the swap, is there from Linux 6.4 on",
                      "Docker Desktop makes an empty directory in the place of a file that is missing"):
            self.assertIn(limit, said)
        self.assertEqual("1000:1000", self.SAFE["user"])
        with_memory = {name for name, service in self.compose["services"].items() if any(mount["type"] == "volume" for mount in service["volumes"])}
        self.assertEqual({"look", "archive", "dry-run"}, set(self.compose["services"]) - with_memory, "the head says that these start without it")

    def test_the_name_that_ssh_needs(self):
        name, _, uid, gid, _, home, shell = (DIR / "passwd").read_text(encoding="utf-8").rstrip("\n").split(":")
        self.assertEqual(("hostrun", f"{uid}:{gid}", "/usr/sbin/nologin"), (name, self.SAFE["user"], shell))
        self.assertEqual(self.compose["services"]["run"]["environment"]["HOME"], home)

    def test_every_page_names_this_way_and_no_other(self):
        """`--rm` is a word of the command and not of the file, so it is looked for where the command stands. So is `--no-deps`: with it no
        container is there that gives a token, which is right for `teardown` and for nothing else. An address after `--host` is one that the
        inventory has for a host. What else a page says about addresses is not looked at here."""
        nodes = yaml.safe_load((REPO / "inventory/hosts.yml").read_text(encoding="utf-8"))["all"]["children"]["pve_nodes"]["hosts"].values()
        found, teardown, typed = 0, [], set()
        for path in (*(REPO / "docs/runbooks").glob("relay-agent-*.md"), DIR / "compose.yaml", REPO / "scripts/relay_agent_host_run.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"python3? scripts/relay_agent_host_run\.py", path.name)
            self.assertNotRegex(text, r"through-ai-node1|MAKE_FORGE_TOKEN", path.name)
            typed |= set(re.findall(r"--host ([0-9][0-9.]*[0-9])", text))  # without the full stop of a sentence that ends there
            for rest in text.split(self.RUN)[1:]:
                found += 1
                self.assertRegex(rest, r"\A --rm (look\b|forge-token sweep\n|archive --|dry-run --|run --host [^\n|`]* host\n|run-identity --host [^\n|`]* identity\n"
                                       r"|--no-deps run --host [^\n|`]* teardown( --host-only)?\n)", path.name)
                teardown += [path.name] * rest.startswith(" --rm --no-deps ")
        self.assertGreater(found, 5)
        self.assertTrue(typed)
        self.assertLessEqual(typed, {node["ansible_host"] for node in nodes})
        self.assertEqual({"relay-agent-bootstrap.md", "compose.yaml"}, set(teardown))

    @unittest.skipUnless(sys.platform == "linux", "enter.sh is for the container")
    def test_it_starts_with_a_repository_of_its_own_and_a_key_that_ssh_accepts(self):
        """With the directories of the container below a scratch one, and a stand-in for python3."""
        for name in ("archive", "run"):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp = pathlib.Path(tmp)
                (tmp / "home").mkdir()
                (tmp / "checkout").symlink_to(REPO)
                (tmp / "login").mkdir()
                if name == "run":
                    (tmp / "login/id_ed25519").write_text("CANARY of a key\n")
                    (tmp / "login/id_ed25519").chmod(0o777)
                (tmp / "bin").mkdir()
                (tmp / "bin/python3").write_text('#!/bin/sh\nprintf "%s\\n" "$@" >"$HOME/argv"\nenv >"$HOME/env"\nexit 7\n')
                (tmp / "bin/python3").chmod(0o755)
                self.enter_below(tmp)
                done = subprocess.run(["sh", str(tmp / "enter.sh"), name, "--approved", "a line of words", "host"], capture_output=True, text=True,
                                      env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "HOME": str(tmp / "home")}, timeout=60)
                self.assertEqual((7, "", ""), (done.returncode, done.stdout, done.stderr), "the program's end is the end")
                own = tmp / "home/ailab"
                self.assertEqual([str(own / "scripts/relay_agent_host_run.py"), name, "--approved", "a line of words", "host"],
                                 (tmp / "home/argv").read_text().splitlines())
                for file in tool.OWN:
                    self.assertEqual((REPO / "scripts" / file).read_bytes(), (own / "scripts" / file).read_bytes(), file)
                self.assertEqual(("", "0 objects, 0 kilobytes"), (git(own, "for-each-ref"), git(own, "count-objects")), "empty, until main is fetched")
                self.assertLessEqual(set(git(own, "config", "--local", "--list", "--name-only").split()), tool.SETTINGS, "the program accepts it")
                key = tmp / "home/.ssh/id_ed25519"
                self.assertEqual(name == "run", key.exists())
                if name == "run":
                    self.assertEqual((0o600, 0o700), (key.stat().st_mode & 0o777, key.parent.stat().st_mode & 0o777))
                    self.assertEqual("CANARY of a key\n", key.read_text())
                    self.assertNotIn("CANARY", (tmp / "home/argv").read_text() + (tmp / "home/env").read_text())

    @unittest.skipUnless(sys.platform == "linux", "enter.sh is for the container")
    def test_what_fails_before_the_program_starts_is_a_refusal(self):
        """Python starts nothing then. The last one is a key that is not there: Docker Desktop makes an empty directory in its place."""
        for name in ("git", "mkdir", "cp", "install", "a key that is a directory"):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp = pathlib.Path(tmp)
                for made in ("home", "login", "bin"):
                    (tmp / made).mkdir()
                (tmp / "checkout").symlink_to(REPO)
                (tmp / "login/id_ed25519").touch() if " " not in name else (tmp / "login/id_ed25519").mkdir()
                for program, end in (("python3", 'touch "$HOME/started"'), *([(name, "echo stand-in: no space left on device >&2; exit 1")] * (" " not in name))):
                    (tmp / "bin" / program).write_text(f"#!/bin/sh\n{end}\n")
                    (tmp / "bin" / program).chmod(0o755)
                self.enter_below(tmp)
                done = subprocess.run(["sh", str(tmp / "enter.sh"), "run", "host"], capture_output=True, text=True, timeout=60,
                                      env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "HOME": str(tmp / "home")})
                self.assertEqual((2, ""), (done.returncode, done.stdout), done.stderr)
                self.assertRegex(done.stderr, r"\A.+\nREFUSED: the container could not be made ready, for the reason above\. Nothing was sent to a host\n\Z")
                self.assertFalse((tmp / "home/started").exists())

    def test_a_program_without_its_places_is_a_refusal(self):
        """Python's own end for it is 1, and that is the bootstrap script's word for a difference."""
        for title, text in (("not there", None), ("empty", ""), ("cut off", "def look_up("), ("fails", "raise RuntimeError('CANARY')"),
                            ("ends by itself", "raise SystemExit(1)")):
            with self.subTest(title), tempfile.TemporaryDirectory() as tmp:
                program = program_in(pathlib.Path(tmp) / "program")
                (program / "relay-agent-host-run/places.py").unlink()
                if text is not None:
                    (program / "relay-agent-host-run/places.py").write_text(text, encoding="utf-8")
                done = subprocess.run([sys.executable, "-B", str(program / "relay_agent_host_run.py"), "archive", "--commit", "0" * 40],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual((2, ""), (done.returncode, done.stdout), done.stderr)
                self.assertRegex(done.stderr, r"\AREFUSED: places\.py beside this program cannot be used: \w+\. Nothing was sent to a host\n\Z")

    @unittest.skipUnless(sys.platform == "linux", "enter.sh is for the container")
    def test_one_run_after_the_other_starts_with_python_itself(self):
        """What the file has for `archive` and for `dry-run`, the entry and the variables, twice and from one checkout, each time in a new
        container. Only what the network gives is not real: main is in a directory, no name is looked up, and a stand-in is there for ssh."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp, lines = pathlib.Path(tmp), set()
            repo, _ = make_repository(tmp / "checkout")
            for name, was, now in (("relay_agent_host_run.py", f'MAIN = "{tool.MAIN}"', f"MAIN = {str(repo)!r}"),
                                   ("relay_agent_host_run.py", '"protocol.https.allow=always"', '"protocol.file.allow=always"'),
                                   ("relay-agent-host-run/places.py", "return socket.getaddrinfo(name, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]",
                                    'return "192.0.2.1"')):
                text = (repo / "scripts" / name).read_text(encoding="utf-8")
                self.assertEqual(1, text.count(was), was)
                (repo / "scripts" / name).write_text(text.replace(was, now), encoding="utf-8")
            git(repo, "commit", "-q", "-a", "-m", "two")
            commit = git(repo, "rev-parse", "HEAD")
            (tmp / "login").mkdir()
            (tmp / "login/id_ed25519").write_text("CANARY of a key\n")
            (tmp / "bin").mkdir()
            (tmp / "bin/ssh").write_text(f'#!/bin/sh\ncat >/dev/null\necho "$*" >>{shlex.quote(str(tmp / "ssh"))}\n')
            (tmp / "bin/ssh").chmod(0o755)
            self.enter_below(tmp)
            for turn in (1, 2):
                for name in ("archive", "dry-run"):
                    with self.subTest(turn=turn, name=name):
                        service, home = self.compose["services"][name], tmp / f"home-{turn}-{name}"
                        home.mkdir()
                        self.assertEqual(["sh", "/checkout/scripts/relay-agent-host-run/enter.sh"], service["entrypoint"][:2])
                        words = ["--commit", commit] if name == "archive" else ["--host", "192.168.0.4", "--approved", min(lines, default=""), "host"]
                        done = subprocess.run(["sh", str(tmp / "enter.sh"), *service["entrypoint"][2:], *words], capture_output=True, text=True, timeout=120,
                                              env={**service["environment"], "PATH": f"{tmp}/bin:{os.environ['PATH']}", "HOME": str(home)})
                        self.assertEqual(0, done.returncode, done.stderr)
                        self.assertRegex(done.stderr, r"(?m)^connection \S+ read main: github\.com 192\.0\.2\.1:443$")
                        if name == "archive":
                            lines.add(done.stdout.strip())
                        self.assertNotIn("CANARY", done.stdout + done.stderr)
            self.assertEqual(1, len(lines), "the same commit is the same archive")
            self.assertRegex(min(lines), tool.LINE_RE)
            self.assertEqual(2, len((tmp / "ssh").read_text().splitlines()), "one connection for each dry run")
            self.assertEqual("", git(repo, "status", "--porcelain", "--ignored"), "nothing was written to the checkout, which is lent read-only")


class WhereTheRealSshdRuns(unittest.TestCase):
    """The class below deletes in root's home and in /etc. It has to be asked for, and to find its places free."""

    def test_root_beside_an_sshd_is_no_reason_to_run_it(self):
        for environment in ({}, {ASKED: ""}, {ASKED: "0"}, {"CI": "true"}):
            for root in (True, False):
                for sshd in ("/usr/sbin/sshd", None):
                    with self.subTest(environment=environment, root=root, sshd=sshd):
                        self.assertIn(f"{ASKED} is not 1", why_not(environment, root, sshd))
        self.assertIsNone(why_not({ASKED: "1"}, True, "/usr/sbin/sshd"))
        for root, sshd in ((True, None), (False, "/usr/sbin/sshd")):
            self.assertEqual("no sshd here, or not root", why_not({ASKED: "1"}, root, sshd))

    def run_the_class(self, environment, sshd="/usr/sbin/sshd", **names):
        """All of its tests, as unittest runs them, as root in a place where nothing may be started or written."""
        result = unittest.TestResult()
        with mock.patch.dict(os.environ, environment), mock.patch.multiple(sys.modules[__name__], ROOT=True, SSHD=sshd), \
                mock.patch.multiple(RealSshd, setUp=mock.Mock(side_effect=AssertionError("it started")), **names):
            if not environment:
                os.environ.pop(ASKED, None)
            unittest.defaultTestLoader.loadTestsFromTestCase(RealSshd).run(result)
        return result

    def test_without_the_variable_every_test_of_it_is_skipped(self):
        result = self.run_the_class({})
        self.assertEqual((0, [], []), (result.testsRun, result.errors, result.failures))
        self.assertIn(f"{ASKED} is not 1", result.skipped[0][1])

    def test_where_it_is_asked_for_a_skip_is_a_failure(self):
        result = self.run_the_class({ASKED: "1"}, sshd=None)
        self.assertEqual((0, 1, []), (result.testsRun, len(result.errors), result.skipped))
        self.assertIn("no sshd here, or not root", result.errors[0][1])

    def test_a_place_that_is_taken_ends_it_before_it_writes_anything(self):
        self.assertLessEqual({pathlib.Path(os.path.expanduser("~root")) / ".ssh", pathlib.Path("/etc/pve")}, set(RealSshd.places))
        with tempfile.TemporaryDirectory() as tmp:
            places = [pathlib.Path(tmp, name) for name in (".ssh", "pve", "bootstrap.log")]
            for place in places:
                with self.subTest(place.name):
                    place.mkdir()
                    (place / "file").write_text("somebody's own", encoding="utf-8")
                    result = self.run_the_class({ASKED: "1"}, places=places)
                    self.assertEqual((0, 1, []), (result.testsRun, len(result.errors), result.skipped))
                    self.assertIn(f"{place} is there already. Nothing was written", result.errors[0][1])
                    self.assertEqual([place, place / "file"], sorted(pathlib.Path(tmp).rglob("*")))
                    shutil.rmtree(place)


class RealSshd(Base):
    """A login on 127.0.0.1 of this container. The user's and the machine's own ssh settings are there, and are wrong."""

    home, log = pathlib.Path(os.path.expanduser("~root")), pathlib.Path("/var/log/relay-agent-bootstrap.log")
    files = [log, *map(home.joinpath, ("hold", "step", "code", "tokens", "argv", "env", "text", "rest", "mode"))]
    places = [home / ".ssh", pathlib.Path("/etc/pve"), *files]  # what it writes and takes away

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if why := why_not(os.environ, ROOT, SSHD):
            raise AssertionError(why) if os.environ.get(ASKED) == "1" else unittest.SkipTest(why)
        if taken := [str(place) for place in cls.places if os.path.lexists(place)]:
            raise AssertionError(f"this is no container of the test: {', '.join(taken)} is there already. Nothing was written")

    def setUp(self):
        super().setUp()
        for file in self.files:
            self.addCleanup(file.unlink, missing_ok=True)
        for name in ("host", "other-host", "me", "somebody", "rsa"):
            kind = ["-t", "rsa", "-b", "2048"] if name == "rsa" else ["-t", "ed25519"]
            subprocess.run(["ssh-keygen", "-q", *kind, "-N", "", "-C", "", "-f", str(self.dir / name)], check=True)
        pathlib.Path("/run/sshd").mkdir(exist_ok=True)
        self.port = 2222
        self.start_sshd("sshd", f"127.0.0.1:{self.port}", ("host", "rsa"), "me")
        self.known = self.dir / "known hosts"  # with a space, as a path on a workstation may have
        self.pin("host.pub")
        for patch in (mock.patch.object(tool, "KNOWN_HOSTS", self.known), mock.patch.object(tool, "KEY", self.dir / "me"),
                      mock.patch.object(places, "SSH", self.port)):
            patch.start()
            self.addCleanup(patch.stop)
        self.token, self.runs = token_of(), 0
        self.line = call("archive", "--commit", self.commit)[1].strip()

    def start_sshd(self, name, at, keys, accepts):
        """An sshd with the host keys KEYS, that lets in who has ACCEPTS. It writes to <name>.log."""
        address, port = at.split(":")
        config, log = self.dir / f"{name}.conf", self.dir / f"{name}.log"
        config.write_text(f"ListenAddress {address}\nPort {port}\n" + "".join(f"HostKey {self.dir}/{key}\n" for key in keys)
                          + f"AuthorizedKeysFile {self.dir}/{accepts}.pub\nPermitRootLogin yes\nStrictModes no\nUsePAM no\n"
                          f"PasswordAuthentication yes\nPidFile none\nLogLevel VERBOSE\n")
        with open(log, "wb") as file:
            sshd = subprocess.Popen([SSHD, "-D", "-e", "-f", str(config)], stderr=file)
        self.addCleanup(sshd.wait, 20)
        self.addCleanup(sshd.terminate)
        for _ in range(100):
            if "listening on" in log.read_text(errors="replace"):
                return
            time.sleep(0.1)
        self.fail(log.read_text(errors="replace"))

    def pin(self, public):
        kind, key = (self.dir / public).read_text().split()[:2]
        self.known.write_text(f"[127.0.0.1]:{self.port} {kind} {key}\n127.0.0.1 {kind} {key}\n")

    def run_it(self, *extra):
        """In a process of its own: what ssh writes to the terminal is part of what is looked at. cluster_token.py is in another one
        beside it, as in the containers, with a place of its own for each run."""
        self.runs += 1
        self.beside = self.dir / f"beside-{self.runs}"
        service = token_service(self.beside, ACCOUNT, token=self.token)
        self.addCleanup(service.stdout.close)
        self.addCleanup(service.wait, 60)
        code = ("import pathlib, sys; sys.path.insert(0, sys.argv[1]); import relay_agent_host_run as t; "
                "t.REPO, t.HERE, t.KNOWN_HOSTS, t.KEY, t.ASK, t.LOGIN = map(pathlib.Path, sys.argv[2:8]); t.places.SSH = int(sys.argv[8]); "
                # The mirror is a directory here, so its address is never used: 192.0.2.1 stands for it in the record.
                "t.MAIN, t.held_to = sys.argv[2], lambda address: []; "
                "t.places.look_up = lambda name, port: '192.0.2.1' if name == 'github.com' else name; "
                "t.LOCAL_S, t.REMOTE_S, t.GRACE_S = map(int, sys.argv[9].split(',')); sys.exit(t.main(sys.argv[10:]))")
        return subprocess.Popen(
            [sys.executable, "-c", code, str(REPO / "scripts"), str(self.repo), str(self.program), str(self.known), str(tool.KEY),
             str(self.beside / "ask"), str(self.beside / "login"), str(self.port), ",".join(map(str, self.limits)), "run", "--host", "127.0.0.1",
             "--approved", self.line, *extra],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)

    limits = (60, 50, 120)  # this side, the host, and what the step at work gets when that is up

    def done(self, *extra):
        child = self.run_it(*extra)
        out, err = child.communicate(timeout=90)
        return child.returncode, out, err

    def left_nothing(self):
        for _ in range(100):
            if not list(self.home.glob("relay-agent-bootstrap.*")):
                return
            time.sleep(0.1)
        self.fail(f"left on the host: {list(self.home.glob('relay-agent-bootstrap.*'))}")

    def settings_of_the_user(self, text):
        ssh = self.home / ".ssh"
        ssh.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, ssh, ignore_errors=True)
        (ssh / "config").write_text(text)
        (ssh / "config").chmod(0o600)
        return ssh

    def test_no_setting_and_no_variable_leads_elsewhere(self):
        """The record has the three connections of a run, and the login is on the host that was named."""
        self.settings_of_the_user("Host *\n  HostName 192.0.2.66\n  ProxyJump 192.0.2.66\n  Port 2\n  User nobody\n")
        self.assertIn("\nhostname 192.0.2.66\n", subprocess.run(["ssh", "-G", "127.0.0.1"], capture_output=True, text=True, check=True).stdout,
                      "another ssh would go there")
        elsewhere = {name: "http://192.0.2.66:1" for name in ("http_proxy", "https_proxy", "HTTPS_PROXY", "ALL_PROXY")}
        with mock.patch.dict(os.environ, {**elsewhere, "GIT_SSH_COMMAND": "false", "GIT_PROXY_COMMAND": "false"}):
            code, _, err = self.done("host")
        self.assertEqual(0, code, err)
        self.assertEqual([("read main", "github.com", "192.0.2.1:443"), ("ask the cluster for a token", API, f"{API}:6443"),
                          ("log in to the host", "127.0.0.1", f"127.0.0.1:{self.port}")], record(err))
        self.assertEqual(1, (self.dir / "sshd.log").read_text(errors="replace").count("Accepted publickey for root"))

    def test_the_script_gets_the_token_on_standard_input_and_nowhere_else(self):
        code, out, err = self.done("host")
        self.assertEqual(0, code, err)
        self.assertRegex(out, r"(?m)^ran: host in /root/relay-agent-bootstrap\.\w{6}/ailab$")
        self.assertIn("on stderr", out)
        self.assertEqual(f"{self.token}\n\n", (self.home / "tokens").read_text())
        self.assertEqual(b"", (self.home / "rest").read_bytes(), "standard input ends after the token")
        self.assertEqual("one\ntwo\n", (self.home / "text").read_text())
        self.assertTrue((self.home / "mode").read_text().startswith("drwxr-xr-x") or (self.home / "mode").read_text().startswith("drwx------"))
        for place in (out, err, (self.home / "argv").read_text(), (self.home / "env").read_text(), self.log.read_text(),
                      (self.dir / "sshd.log").read_text(errors="replace")):
            self.assertNotIn("CANARY", place)
        self.assertRegex((self.home / "argv").read_text(), r"timeout --foreground -k 120 50 bash -s -- \d+ [0-9a-f]{64} host ")
        self.assertNotIn("SSH_AUTH_SOCK", (self.home / "env").read_text())
        self.assertNotIn("SSH_TTY", (self.home / "env").read_text())
        self.assertRegex(self.log.read_text(), r"(?s)archive [0-9a-f]{64}: relay-agent-owner-bootstrap\.sh host\n.*ran: host.*exit 0\n$")
        self.assertEqual(0o600, self.log.stat().st_mode & 0o777)
        self.left_nothing()

    def test_the_other_ways_to_call_it(self):
        for extra, ran, tokens, asked in (
                (["host"], "host", f"{self.token}\n\n", ["config view --minify", TokenService.CREATE]),
                (["--dry-run", "host"], "--dry-run host", "\n\n", []),
                (["--dry-run", "identity"], "--dry-run identity", "\n\n", []),
                (["teardown"], "teardown", "\n\n", []),
                (["--host-only", "teardown"], "teardown --host-only", "\n\n", [])):
            with self.subTest(ran):
                code, out, err = self.done(*extra)
                self.assertEqual(0, code, err)
                self.assertIn(f"ran: {ran} in ", out)
                self.assertEqual(tokens, (self.home / "tokens").read_text())
                self.assertEqual(asked, asked_of(self.beside))
        for code in (1, 2, 3, 4, 124, 137):
            (self.home / "code").write_text(str(code))
            got, _, err = self.done("--dry-run", "host")
            self.assertEqual(code, got, "the script's own end is the end")
            self.assertNotIn("TIME WAS UP", err)
        self.left_nothing()

    def no_login(self, needle):
        code, out, err = self.done("host")
        self.assertEqual((255, ""), (code, out), err)
        self.assertIn(needle, err)
        self.assertFalse((self.home / "tokens").exists())
        self.assertFalse(self.log.exists(), "nothing ran")

    def test_another_host_key_ends_it_and_no_login_is_tried(self):
        self.pin("other-host.pub")
        self.no_login("Host key verification failed")
        self.assertNotIn("Accepted", (self.dir / "sshd.log").read_text(errors="replace"))
        self.assertNotIn("Failed", (self.dir / "sshd.log").read_text(errors="replace"))
        # The user's own file knows the right key, the user's settings accept every key, and neither is looked at.
        ssh = self.settings_of_the_user(f"Host *\n  StrictHostKeyChecking no\n  UserKnownHostsFile {self.home}/.ssh/known_hosts\n")
        kind, key = (self.dir / "host.pub").read_text().split()[:2]
        (ssh / "known_hosts").write_text(f"[127.0.0.1]:{self.port} {kind} {key}\n")
        before = (ssh / "known_hosts").read_text()
        self.no_login("Host key verification failed")
        self.assertEqual(before, (ssh / "known_hosts").read_text())

    def test_a_pinned_key_of_another_kind_is_refused_on_this_side(self):
        """The host has that key as well, so nothing but the form of the file stops it."""
        self.pin("rsa.pub")
        code, _, err = self.done("host")
        self.assertEqual(2, code, err)
        self.assertIn("is not `<address> ssh-ed25519 <key>`", err)

    def test_a_host_that_has_only_a_key_of_another_kind_ends_it(self):
        """The pin is right, and the host offers no key of its kind."""
        self.port += 1
        self.start_sshd("sshd3", f"127.0.0.1:{self.port}", ("rsa",), "me")
        self.pin("host.pub")
        self.no_login("no matching host key type")
        self.assertNotIn("Accepted", (self.dir / "sshd3.log").read_text(errors="replace"))

    def test_a_refused_key_ends_it_and_there_is_no_second_way(self):
        # A good key is in the agent and in the usual place; the one that is named is not known to the host.
        ssh = self.home / ".ssh"
        ssh.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, ssh, ignore_errors=True)
        shutil.copy(self.dir / "me", ssh / "id_ed25519")
        (ssh / "id_ed25519").chmod(0o600)
        agent = subprocess.run(["ssh-agent", "-a", str(self.dir / "agent")], capture_output=True, text=True, check=True).stdout
        self.addCleanup(os.kill, int(agent.split("SSH_AGENT_PID=")[1].split(";")[0]), signal.SIGTERM)
        with mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": str(self.dir / "agent")}):
            subprocess.run(["ssh-add", "-q", str(self.dir / "me")], check=True)
            with mock.patch.object(tool, "KEY", self.dir / "somebody"):
                self.no_login("Permission denied")
        log = (self.dir / "sshd.log").read_text(errors="replace")
        self.assertNotIn("password", log.lower())
        self.assertNotIn("Accepted", log)

    def test_an_archive_that_changes_on_the_way_is_neither_unpacked_nor_run(self):
        """This side is honest about the hash and sends other bytes: the host is who compares."""
        data, digest = tool.build(self.commit)
        for sent, size in ((data[:-1] + b"x", len(data)), (data[: len(data) // 2], len(data)), (b"", len(data)), (data, len(data) - 512)):
            command = tool.ssh_command("127.0.0.1", tool.remote_command(size, digest, ["host"]))
            done = subprocess.run(command, input=tool.REMOTE.encode() + sent, capture_output=True, timeout=60)
            self.assertEqual((2, b""), (done.returncode, done.stdout), done.stderr)
            self.assertIn(b"Nothing was unpacked, nothing was run", done.stderr)
            self.assertFalse((self.home / "tokens").exists())
            self.left_nothing()

    def wait_for(self, text):
        for _ in range(300):
            if self.log.exists() and text in self.log.read_text():
                return
            time.sleep(0.1)
        self.fail(f"the host never said {text!r}")

    def test_a_lost_connection_lets_the_run_end_and_a_second_run_waits_for_it(self):
        (self.home / "hold").touch()
        child = self.run_it("host")
        self.wait_for("ran: host")
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(20)
        child.stdout.close()
        child.stderr.close()
        code, _, err = self.done("--dry-run", "host")
        self.assertEqual(2, code)
        self.assertIn("another run of the bootstrap is on this host", err)
        self.assertNotIn("exit", self.log.read_text(), "the first one goes on")
        (self.home / "hold").unlink()
        self.wait_for("exit 0")
        self.assertEqual(f"{self.token}\n\n", (self.home / "tokens").read_text())
        self.left_nothing()

    def test_the_host_ends_a_run_that_takes_too_long(self):
        (self.home / "hold").touch()
        self.limits = (40, 3, 120)
        code, out, err = self.done("host")
        self.assertEqual(124, code, err)
        self.assertIn("THE TIME WAS UP on the host. What the script itself ended with is the last line `exit` of", err)
        self.assertIn("cleaned up", self.log.read_text(), "the script gets the time to clean up")
        self.left_nothing()

    def test_the_step_that_runs_when_the_time_is_up_ends_by_itself(self):
        """A packet installation that is cut off leaves the host's package system broken: only the script is told, after the step."""
        (self.home / "step").touch()
        self.limits = (40, 2, 120)
        code, out, err = self.done("host")
        self.assertEqual(124, code, err)
        self.assertRegex(self.log.read_text(), r"(?s)the step ended by itself\n.*cleaned up\n.*exit 143\n$")
        self.assertNotIn("the step was cut off", self.log.read_text())
        self.assertFalse((self.home / "tokens").exists(), "nothing after that step ran")
        self.left_nothing()

    def test_a_step_that_takes_longer_than_the_time_to_clean_up_is_explained(self):
        """The outer shell on the host is killed then, and cannot say anything. The script does what it does otherwise."""
        (self.home / "step").touch()
        self.limits = (40, 2, 1)
        code, out, err = self.done("host")
        left = list(self.home.glob("relay-agent-bootstrap.*"))
        for tree in left:
            self.addCleanup(shutil.rmtree, tree)
        self.assertEqual((137, 1), (code, len(left)), err)
        self.assertRegex(err, r"THE TIME WAS UP on the host, and the step at work took longer than the 1 s .*relay-agent-bootstrap\.log")
        self.assertRegex(self.log.read_text(), r"(?s)the step ended by itself\n.*cleaned up\n$", "and it has no last line of ours")
        (self.home / "step").unlink()
        code, _, err = self.done("--dry-run", "host")
        self.assertEqual(0, code, f"a second run is possible afterwards: {err}")

    def test_this_side_gives_up_after_its_own_time(self):
        (self.home / "hold").touch()
        self.limits = (4, 30, 120)
        code, out, err = self.done("host")
        self.assertEqual(124, code, err)
        self.assertIn("TIME IS UP", err)
        self.assertNotIn("THE TIME WAS UP on the host", err, "nobody knows that on this side")
        (self.home / "hold").unlink()
        self.wait_for("exit 0")
        self.left_nothing()


if __name__ == "__main__":
    unittest.main()
