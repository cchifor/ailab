"""The forge's side of the host-tier release signature (relay VM-per-agent provider, relay issue 1051).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_host_sign.py" -v

Checks scripts/relay-agent-host-sign.py with a THROWAWAY key made here by openssl. No network, no OpenBao, no
credential. Also reads the release workflow and the protected-tag owner operation as text.

The signature itself is the in-cluster signer's: scripts/tests/test_relay_agent_host_signer.py, which also holds the
round trip from a tag to a message a host accepts.
"""
import base64
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_host_release as release  # noqa: E402



def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


signer, tag_check = load("relay-agent-host-sign"), load("relay-agent-host-tag-check")

WORKFLOWS = ROOT / ".gitea/workflows"
WORKFLOW = WORKFLOWS / "relay-agent-host-release.yaml"
OPS = ROOT / "scripts/owner-ops/relay-agent-host-tag-protection.ops"
OPS_BODY = ROOT / "scripts/owner-ops/relay-agent-host-tag-protection.json"
TAG_OPS = [ROOT / "scripts/owner-ops" / n for n in (
    "relay-agent-host-tag.ops", "relay-agent-host-tag.json", "relay-agent-host-tag-protection-rollback.ops")]
OPENSSL = shutil.which("openssl")
FORGE_TOKEN = "CANARYforgeJOBtoken0123456789"      # a made-up canary
COMMIT, TREE = "1" * 40, "2" * 40


def openssl(*args):
    done = subprocess.run([OPENSSL, *args], capture_output=True, timeout=60, check=False)
    if done.returncode != 0:
        raise AssertionError(f"openssl {' '.join(args)}: {done.stderr.decode(errors='replace')}")
    return done.stdout


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def run_main(argv, stdin_text="", opener=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = signer.main(argv, stdin=io.StringIO(stdin_text), opener=opener)
    return code, out.getvalue(), err.getvalue()


class VerifyTest(unittest.TestCase):
    """A throwaway key pair. No openssl is a FAILURE here, not a skip: without it no signature is checked."""

    def setUp(self):
        if OPENSSL is None:
            raise AssertionError("no openssl program: a signature cannot be checked, so this cannot be tested")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        for name in ("key", "other"):
            openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(self.dir / f"{name}.pem"))
            openssl("pkey", "-in", str(self.dir / f"{name}.pem"), "-pubout", "-out", str(self.dir / f"{name}.pub"))
        (self.dir / "manifest").write_bytes(release.canonical_manifest("sample-host-v7", COMMIT, TREE, 7))
        (self.dir / "manifest8").write_bytes(release.canonical_manifest("sample-host-v8", COMMIT, TREE, 8))

    def message(self, claims="manifest", signed="manifest", key="key"):
        der = openssl("dgst", "-sha256", "-sign", str(self.dir / f"{key}.pem"), str(self.dir / signed))
        path = self.dir / "message"
        path.write_text(release.encode_signature_message(json.loads((self.dir / claims).read_bytes()),
                                                         base64.b64encode(der).decode()), encoding="ascii")
        return path

    def verify(self, message, manifest="manifest", key="key"):
        return run_main(["verify", "--manifest", str(self.dir / manifest), "--message", str(message),
                         "--public-key", str(self.dir / f"{key}.pub")])

    def test_a_signature_of_the_manifest_under_the_key_verifies(self):
        code, out, err = self.verify(self.message())
        self.assertEqual((code, err), (0, ""))
        self.assertIn("verified sample-host-v7 (sequence 7", out)

    def test_another_manifest_another_key_or_another_signature_does_not(self):
        for signed, manifest, key, needle in (({}, "manifest8", "key", "names another manifest"),
                                              ({}, "manifest", "other", "does NOT verify"),
                                              ({"signed": "manifest8"}, "manifest", "key", "does NOT verify"),
                                              ({"key": "other"}, "manifest", "key", "does NOT verify")):
            code, _, err = self.verify(self.message(**signed), manifest, key)
            self.assertEqual(code, 2)
            self.assertIn(needle, err)

    def test_a_manifest_that_is_not_canonical_and_a_missing_key_are_refused(self):
        message = self.message()
        (self.dir / "loose").write_text(json.dumps(json.loads((self.dir / "manifest").read_bytes()), indent=1), encoding="ascii")
        self.assertIn("canonical form", self.verify(message, "loose")[2])
        self.assertIn("does not exist", self.verify(message, key="absent")[2])

    def test_the_tool_holds_no_command_that_signs(self):
        text = (ROOT / "scripts/relay-agent-host-sign.py").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'add_parser\("([a-z-]+)"\)', text)), {"status-check", "verify"})
        for word in ("transit_sign", "read_bao_token", "lib.Bao", "-----BEGIN"):
            self.assertNotIn(word, text)


class StatusTest(unittest.TestCase):
    PREFIX = "script-tests / "

    @staticmethod
    def row(context, state, key="status"):
        return {"context": context, key: state}

    def test_every_matching_context_must_have_passed_and_one_must_exist(self):
        ok = [self.row("script-tests / script unit tests (push)", "success"), self.row("manifests / lint (push)", "failure")]
        self.assertIsNone(signer.status_problem(ok, self.PREFIX))
        self.assertIn("have not run", signer.status_problem([self.row("manifests / lint (push)", "success")], self.PREFIX))
        self.assertIn("have not run", signer.status_problem([], self.PREFIX))
        for state in ("pending", "failure", "error", "warning", ""):
            self.assertIn("not passed", signer.status_problem([self.row("script-tests / x (push)", state)], self.PREFIX))

    def test_only_the_run_of_the_push_counts(self):
        """A commit that became an ancestor of main as the head of a branch has the statuses of its pull request too."""
        other = [self.row("script-tests / script unit tests (pull_request)", "success"), self.row("script-tests / x", "success")]
        self.assertIn("have not run", signer.status_problem(other, self.PREFIX))
        other[0]["status"] = "failure"
        self.assertIsNone(signer.status_problem([*other, self.row("script-tests / x (push)", "success")], self.PREFIX))

    def test_the_newest_status_of_a_context_decides(self):
        rerun_passed = [self.row("script-tests / x (push)", "success"), self.row("script-tests / x (push)", "failure")]
        self.assertIsNone(signer.status_problem(rerun_passed, self.PREFIX))
        rerun_failed = list(reversed(rerun_passed))
        self.assertIn("not passed", signer.status_problem(rerun_failed, self.PREFIX))

    def test_both_spellings_of_the_state_field(self):
        self.assertIsNone(signer.status_problem([self.row("script-tests / x (push)", "success", key="state")], self.PREFIX))

    def test_the_statuses_are_read_page_by_page_with_the_token_in_the_header(self):
        """The forge may serve fewer rows than it is asked for, so only an empty page is the end."""
        pages = {1: [self.row("script-tests / x (push)", "success"), *(self.row(f"other / {i}", "success") for i in range(29))],
                 2: [self.row("script-tests / y (push)", "success")]}
        seen = []

        class Forge:
            def open(self, request, timeout=None):
                seen.append((request.full_url, request.get_header("Authorization")))
                page = int(re.search(r"page=(\d+)", request.full_url).group(1))
                return FakeResponse(200, pages.get(page, []))

        def check():
            return run_main(["status-check", "--api", "https://forge.example/api/v1", "--repo", "owner/name",
                             "--sha", COMMIT, "--context-prefix", self.PREFIX], FORGE_TOKEN + "\n", Forge())

        code, out, err = check()
        self.assertEqual(code, 0, err)
        self.assertEqual([url for url, _ in seen],
                         [f"https://forge.example/api/v1/repos/owner/name/commits/{COMMIT}/statuses?limit=50&page={n}" for n in (1, 2, 3)])
        self.assertTrue(all(auth == f"token {FORGE_TOKEN}" for _, auth in seen))
        self.assertNotIn(FORGE_TOKEN, out + err)
        pages[2][0]["status"] = "failure"
        code, _, err = check()
        self.assertEqual(code, 2)
        self.assertIn("script-tests / y (push) is failure", err)

    def test_it_names_itself_and_says_when_the_public_address_refuses_it(self):
        """The forge's public address refuses Python's default client name: HTTP 403, and this one line is the whole answer. A 403 of the
        forge itself has another one, and nothing of that is repeated."""
        names = []

        class Forge:
            def open(self, request, timeout=None):
                names.append(request.get_header("User-agent"))
                raise urllib.error.HTTPError(request.full_url, 403, "no", {}, io.BytesIO(answer))

        for answer, said in ((b"error code: 1010", True), (b"error code: 1010\n", True), (b"error code: 1010 and more", False),
                             (b"error code: 1020\n", False), (b'{"message": "error code: 1010"}', False), (b"", False)):
            with self.subTest(answer):
                code, _, err = run_main(["status-check", "--api", "https://forge.example/api/v1", "--repo", "owner/name",
                                         "--sha", COMMIT, "--context-prefix", self.PREFIX], FORGE_TOKEN + "\n", Forge())
                self.assertEqual((code, "the forge answered HTTP 403 for the commit statuses" in err), (2, True), err)
                self.assertEqual(": error code: 1010, from the forge's public address and not from the forge\n" in err, said, err)
                self.assertEqual(("1010" in err, "1020" in err), (said, False), err)
        self.assertEqual(set(names), {"relay-agent-host-sign/1"})

    def test_a_commit_without_a_passed_run_is_refused(self):
        class Forge:
            def open(self, request, timeout=None):
                return FakeResponse(200, [])

        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = signer.main(["status-check", "--api", "https://forge.example/api/v1", "--repo", "owner/name",
                                "--sha", COMMIT, "--context-prefix", self.PREFIX],
                               stdin=io.StringIO(FORGE_TOKEN + "\n"), opener=Forge())
        self.assertEqual(code, 2)
        self.assertIn("have not run", err.getvalue())

    def test_bad_inputs_are_refused(self):
        for argv in (["--api", "http://forge.example/api/v1", "--repo", "owner/name", "--sha", COMMIT],
                     ["--api", "https://forge.example/api/v1", "--repo", "owner", "--sha", COMMIT],
                     ["--api", "https://forge.example/api/v1", "--repo", "owner/name", "--sha", "main"]):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = signer.main(["status-check", *argv, "--context-prefix", self.PREFIX],
                                   stdin=io.StringIO(FORGE_TOKEN + "\n"), opener=object())
            self.assertEqual(code, 2)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TagCheckTest(unittest.TestCase):
    """What is asked before a release tag exists, because the signer signs every one on main: the real program on a repository
    made here, with an object that stands for the forge's list of runs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = pathlib.Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")  # as the forge does
        self.git("commit", "-q", "--allow-empty", "-m", "merged")
        self.commit = self.git("rev-parse", "HEAD")
        self.pages = [[self.run_of("script-tests.yaml", 2)], [self.run_of("relay-agent-guest-units.yaml", 1)]]

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def run_of(self, workflow, number, **over):
        return {"id": number, "event": "push", "head_branch": "main", "head_sha": self.commit, "status": "completed",
                "conclusion": "success", "path": f"{workflow}@refs/heads/main", **over}

    def check(self, commit=None):
        asked, pages = [], self.pages

        class Forge:
            def api(self, path):
                asked.append(path)
                page = int(re.search(r"page=(\d+)$", path).group(1))
                return {"workflow_runs": pages[page - 1] if page <= len(pages) else [], "total_count": 2}

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = tag_check.main([self.commit if commit is None else commit], Forge(), self.repo.as_uri())
        return code, out.getvalue() + err.getvalue(), asked

    def test_a_commit_on_main_whose_own_runs_passed_may_be_tagged(self):
        code, said, asked = self.check()
        self.assertEqual(code, 0, said)
        self.assertEqual(asked, [f"/repos/cchifor/ailab/actions/runs?event=push&head_sha={self.commit}&limit=50&page={n}"
                                 for n in (1, 2, 3)])

    def test_a_commit_whose_tests_did_not_pass_is_refused(self):
        guest = self.pages[1]
        for what, runs, needle in (
                ("no run at all", [], "has no run"),
                ("only the run of a pull request", [{"event": "pull_request", "path": "script-tests.yaml@refs/pull/7/head",
                                                     "head_branch": "side"}], "has no run"),
                ("a pull request from main", [{"event": "pull_request"}], "has no run"),
                ("a push to a branch", [{"head_branch": "side", "path": "script-tests.yaml@refs/heads/side"}], "has no run"),
                ("a row that names another branch", [{"head_branch": "side"}], "has no run"),
                ("a push of a tag with the name main", [{"path": "script-tests.yaml@refs/tags/main"}], "has no run"),
                ("another commit", [{"head_sha": "3" * 40}], "has no run"),
                ("another workflow", [{"path": "manifests.yaml@refs/heads/main"}], "has no run"),
                ("waiting", [{"status": "queued", "conclusion": None}], "is not done"),
                ("running", [{"status": "in_progress", "conclusion": None}], "is not done"),
                ("red", [{"conclusion": "failure"}], "ended as failure"),
                ("cancelled by a newer merge", [{"conclusion": "cancelled"}], "ended as cancelled"),
                ("red again after a green one", [{"id": 8}, {"id": 9, "conclusion": "failure"}], "ended as failure")):
            self.pages = [[self.run_of("script-tests.yaml", 2, **over) for over in runs] + [self.run_of("x.yaml", 3)], guest]
            code, said, _ = self.check()
            self.assertEqual(code, 2, what)
            self.assertIn("script-tests.yaml " + needle, said, what)
            self.assertEqual("A cancelled one shows no result" in said, needle == "ended as cancelled", said)
            self.assertEqual("Run it again, or tag a newer merge" in said, needle.startswith("ended"), said)
        self.pages = [[self.run_of("script-tests.yaml", 2)]]
        self.assertIn("relay-agent-guest-units.yaml has no run", self.check()[1], "each of the two is asked for")

    def test_a_commit_that_is_not_on_main_and_a_name_are_refused(self):
        self.git("checkout", "-q", "-b", "side")
        self.git("commit", "-q", "--allow-empty", "-m", "side")
        side = self.git("rev-parse", "HEAD")
        for page in self.pages:
            page[0]["head_sha"] = side
        self.assertEqual(self.check(side)[0], 2)
        self.assertIn("not on main", self.check(side)[1])
        self.assertIn("not on main", self.check("4" * 40)[1], "nobody knows it")
        (self.repo / "grafts").write_text(f"{self.commit} {side}\n", encoding="ascii")
        with mock.patch.dict(os.environ, {"GIT_GRAFT_FILE": str(self.repo / "grafts")}):
            self.assertIn("not on main", self.check(side)[1], "the parents of a commit are the forge's")
        for name in ("main", self.commit[:12], "", self.commit + "0"):
            code, said, asked = self.check(name)
            self.assertEqual((code, asked), (2, []), name)
            self.assertIn("full id", said)

    def test_it_works_in_a_repository_of_its_own_and_not_in_the_checkout(self):
        """A fetch moves FETCH_HEAD and brings objects. This test would leave a commit of its own there."""
        with mock.patch.object(tag_check.subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(self.check()[0], 0)
        self.assertTrue(run.call_args_list)
        for call in run.call_args_list:
            program, option, place = (call.args[0][0], *call.args[0][1].partition("=")[::2])
            self.assertEqual((program, option), ("git", "--git-dir"))
            self.assertFalse(pathlib.Path(place).resolve().is_relative_to(ROOT), call.args[0])
            self.assertFalse(pathlib.Path(place).exists(), "it goes with the run")

    def elsewhere(self, other):
        """Every variable that names a repository or a part of one, set to `other`, as a hook or a person sets it."""
        parts = {"GIT_OBJECT_DIRECTORY": "objects", "GIT_ALTERNATE_OBJECT_DIRECTORIES": "objects", "GIT_INDEX_FILE": "index",
                 "GIT_SHALLOW_FILE": "shallow", "GIT_GRAFT_FILE": "info/grafts"}
        return {"GIT_DIR": str(other), "GIT_COMMON_DIR": str(other), "GIT_WORK_TREE": str(other), "GIT_REPLACE_REF_BASE": "refs/heads",
                "GIT_REFERENCE_BACKEND": f"files://{other}", **{name: str(other / part) for name, part in parts.items()}}

    def test_a_repository_that_the_environment_names_keeps_its_main(self):
        """A hook has GIT_DIR in its environment, and `git -C` works there all the same: the fetch would move main of that one. The
        others go before --git-dir for the part they name: main, the objects of the fetch or its config would land there."""
        def files(place):
            return {str(path.relative_to(place)): path.read_bytes() for path in place.rglob("*") if path.is_file()}
        with tempfile.TemporaryDirectory() as tmp:
            other = pathlib.Path(tmp)
            self.git("clone", "-q", "--bare", ".", tmp)
            self.git("commit", "-q", "--allow-empty", "-m", "newer")
            named = self.elsewhere(other)
            self.assertEqual(set(named), set(tag_check.ELSEWHERE))
            for name, value in named.items():
                before = files(other)
                with self.subTest(name), mock.patch.dict(os.environ, {name: value}):
                    code, said, _ = self.check()
                    after = files(other)
                    self.assertEqual((code, sorted(set(before) ^ set(after)), before.get("config") == after.get("config"), before == after),
                                     (0, [], True, True), said)

    def test_only_the_variables_of_a_repository_are_kept_from_git(self):
        """A login can hang on any of the others."""
        login = {"GIT_ASKPASS": "ask", "SSH_ASKPASS": "ask", "GIT_SSH_COMMAND": "ssh -i key", "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "helper",
                 "GIT_CONFIG_PARAMETERS": "'credential.username'='name'", "GIT_TERMINAL_PROMPT": "0"}
        with mock.patch.dict(os.environ, {**login, **self.elsewhere(self.repo / "nowhere")}), \
                mock.patch.object(tag_check.subprocess, "run", wraps=subprocess.run) as run:
            code, said, _ = self.check()
            self.assertEqual((code, len(run.call_args_list)), (0, 3), said)
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["env"], {name: value for name, value in os.environ.items() if name not in tag_check.ELSEWHERE})
                self.assertEqual(login, {name: call.kwargs["env"].get(name) for name in login})

    def test_an_answer_that_is_no_list_is_refused(self):
        for answer in (None, {}, {"message": "no"}, [1]):
            self.pages = [answer]
            self.assertEqual(self.check()[0], 2, answer)

    def test_it_asks_for_what_the_release_workflow_asks_for(self):
        prefixes = re.search(r"for PREFIX in (.*); do", WORKFLOW.read_text(encoding="utf-8")).group(1)
        names = [yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["name"] for name in tag_check.WORKFLOWS]
        self.assertEqual([f"{name} / " for name in names], re.findall(r'"([^"]+)"', prefixes))

    def test_the_owners_operation_is_never_named_without_it(self):
        """The operation's own calls cannot ask: it compares HTTP codes and nothing else. So the two stand on one line, here
        and on the page of the acts (test_relay_agent_automation_index.py)."""
        op = "scripts/gitea-owner-op.sh scripts/owner-ops/relay-agent-host-tag.ops"
        found = [line for line in TAG_OPS[0].read_text(encoding="utf-8").splitlines() if op in line]
        self.assertEqual(len(found), 2, "the dry run and the real one")
        for line in found:
            self.assertRegex(line, r"scripts/relay-agent-host-tag-check\.py <\S+> && " + re.escape(op))
        text = " ".join(line.lstrip("# ") for line in TAG_OPS[0].read_text(encoding="utf-8").splitlines())
        self.assertIn("a signature says that the tag is a release tag on main, and not that its tests passed", text)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        (self.job,) = self.doc["jobs"].values()

    def test_it_parses_and_runs_on_a_pushed_tag_only(self):
        triggers = self.doc.get("on", self.doc.get(True))   # PyYAML reads the key `on` as a boolean
        self.assertEqual(set(triggers), {"push"})
        # Its own tags and no other: a run for each tag of this repository would take a runner and end red.
        tags = triggers["push"]["tags"]
        self.assertEqual((set(triggers["push"]), tags[1:]), ({"tags"}, ["!**.sig"]))
        identity = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        pattern = identity["host_pull"]["tag_pattern"]
        self.assertRegex(tags[0], r"^[a-z-]+-\*$")
        if pattern is not None:
            self.assertEqual(tags[0], pattern[1:].partition("(")[0] + "*")

    def test_no_relay_agent_workflow_of_the_forge_holds_a_secret(self):
        """Any branch can read a repository secret, so nothing that signs, applies or logs in may be one."""
        found = sorted(WORKFLOWS.glob("relay-agent-*.yaml"))
        self.assertIn(WORKFLOW, found)
        for path in found:
            code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                             if not line.lstrip().startswith("#"))
            # Not the name of a file, as in `external-secrets.yaml`: a context begins a word of its own.
            self.assertNotRegex(code, r"(?<![\w-])secrets\s*[.\[)]", path.name)
        self.assertFalse((WORKFLOWS / "relay-agent-host-sign-token.yaml").exists())
        self.assertEqual(set(re.findall(r"vars\.([A-Za-z0-9_]+)", self.code)), {"RUNNER_LABEL"})

    def test_the_page_of_the_hosts_says_who_signs(self):
        page = (ROOT / "docs/runbooks/relay-agent-host-pull.md").read_text(encoding="utf-8")
        said = " ".join(page.partition("## What a release is")[2].partition("\n## ")[0].split())
        self.assertRegex(said, r"The signer in the cluster [^.]*\(`scripts/relay_agent_host_signer\.py`")
        self.assertIn("The release workflow signs nothing", said)

    def test_it_holds_no_proxmox_credential_and_applies_nothing(self):
        for word in ("pveum", "pvesh", "pvesm", "tofu ", "terraform", "ansible-playbook", "kubectl", "PVE_", "PROXMOX",
                     "ssh ", "scp ", "curl", "transit", "BAO"):
            self.assertNotIn(word, self.code, word)

    def test_it_fails_closed(self):
        self.assertIsInstance(self.job["timeout-minutes"], int)
        self.assertNotIn("needs", self.job)
        for word in ("continue-on-error", "|| true", "set -x", "--force"):
            self.assertNotIn(word, self.code)
        for step in self.job["steps"]:
            self.assertNotIn("if", step)
            self.assertNotIn("${{", step.get("run", ""), "event data never reaches a script by interpolation")
            if "run" in step:
                self.assertTrue(step["run"].startswith("set -euo pipefail\n"), step.get("name"))

    def test_the_clone_has_every_tag(self):
        """Whether an earlier release had an image is read from the tags of this clone (`images_before` of
        relay_agent_guest_units.py). A shallow clone has only the one tag of the run."""
        found = [step.get("with") for step in self.job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(found, [{"fetch-depth": 0}])

    def test_every_check_comes_before_the_push_of_the_signature(self):
        push = self.code.index('git push origin "refs/tags/${SIG_TAG}"')
        order = [self.code.index("relay_agent_host_release.py manifest"), self.code.index("merge-base --is-ancestor"),
                 self.code.index("relay_agent_guest_units.py named"),
                 self.code.index("THE PROTECTED-TAG RULE IS NOT IN FORCE"),
                 self.code.index("relay-agent-host-sign.py status-check"),
                 self.code.index("relay_agent_report.py signature"),
                 self.code.rindex("relay-agent-host-sign.py verify"), push]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("exit 0", self.code[self.code.rindex("relay-agent-host-sign.py verify"):push])

    def test_the_trusted_key_is_mains_and_the_one_the_bootstrap_pins_by_default(self):
        self.assertEqual(self.job["env"]["PUBLIC_KEY"], "docs/keys/relay-agent-host-release.pub")
        self.assertIn('git show "refs/remotes/origin/main:${PUBLIC_KEY}" >"${RUNNER_TEMP}/release/key.pub"', self.code)
        self.assertEqual(self.code.count("--public-key"), self.code.count('--public-key "${WORK}/key.pub"'))
        bootstrap = (ROOT / "scripts/relay-agent-owner-bootstrap.sh").read_text(encoding="utf-8")
        self.assertIn('RELEASE_KEY="$REPO/docs/keys/relay-agent-host-release.pub"', bootstrap)

    def test_the_canary_is_covered_by_the_rule_and_is_a_release_for_nobody(self):
        step = next(s["run"] for s in self.job["steps"] if "CANARY" in s.get("run", ""))
        sequence = re.search(r"\[1-9\]\[0-9\]\*\$/(\d+)/", step).group(1)
        self.assertGreater(int(sequence), release.MAX_SEQUENCE)
        self.assertIsNone(release.sequence_of(f"sample-host-v{sequence}", r"^sample-host-v([1-9][0-9]*)$"))
        self.assertIsNotNone(re.search(r"^sample-host-v[1-9][0-9]*$", f"sample-host-v{sequence}"))

    @unittest.skipUnless(shutil.which("git") and shutil.which("bash") and shutil.which("python3"), "git, bash or python3 is not installed")
    def test_a_release_that_names_no_relay_release_is_published_only_when_it_shows_that_no_vm_can_start(self):
        """The step itself, for two commits of a repository made here: the inputs before relay_artifact, in a commit that says
        nothing about its VMs, and with it. What such a commit has to say: ReleaseWithoutAnImage in
        test_relay_agent_guest_units."""
        step = next(s["run"] for s in self.job["steps"] if "guest_units.py named" in s.get("run", ""))
        inputs = "ansible/relay-agent-vm-image-inputs.yml"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            for rel in ("scripts/relay_agent_guest_units.py", inputs):
                (tmp / "work" / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / rel, tmp / "work" / rel)
            (tmp / "temp/release").mkdir(parents=True)
            text = re.sub(r"(?m)^  relay_artifact: .*$", "  relay_artifact: null", (ROOT / inputs).read_text(encoding="utf-8"))
            commits = []
            for number, body in enumerate((text, text.replace("  relay_artifact: null", "  relay_artifact: sha256:" + "c" * 64)), 1):
                (tmp / "work" / inputs).write_text(body, encoding="utf-8")
                for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "x"), ("tag", f"relay-agent-host-{number}"),
                             ("rev-parse", "HEAD")):
                    done = subprocess.run(["git", "-C", str(tmp / "work"), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                commits.append(done.stdout.strip())
            for number, commit, code, needle in ((1, commits[0], 1, "site.yaml cannot be read at commit"),
                                                 (2, commits[1], 0, "names the guest artifact sha256:ccc")):
                (tmp / "temp/release/commit").write_text(commit + "\n", encoding="ascii")
                done = subprocess.run(["bash", "-c", step], cwd=tmp / "work", capture_output=True, text=True, timeout=60,
                                      env={"PATH": __import__("os").environ["PATH"], "HOME": str(tmp), "RUNNER_TEMP": str(tmp / "temp"),
                                           "TAG": f"relay-agent-host-{number}"})
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                self.assertIn(needle, done.stdout + done.stderr)

    @unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "git or bash is not installed")
    def test_the_canary_step_passes_only_when_the_forge_names_the_rule(self):
        """The step itself, against a repository made here whose hook stands for the forge's rule."""
        step = next(s["run"] for s in self.job["steps"] if "CANARY" in s.get("run", ""))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)

            def git(*args, at="work"):
                done = subprocess.run(["git", "-C", str(tmp / at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                return done.stdout.strip()

            (tmp / "work").mkdir()
            (tmp / "forge").mkdir()
            git("init", "-q", "--bare", at="forge")
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "x")
            git("remote", "add", "origin", str(tmp / "forge"))
            (tmp / "temp/release").mkdir(parents=True)
            (tmp / "temp/release/commit").write_text(git("rev-parse", "HEAD") + "\n", encoding="ascii")
            hook = tmp / "forge/hooks/pre-receive"
            for answer, code, needle in ((None, 1, "NOT IN FORCE"), ("disk full", 1, "not proved"),
                                         ("Tag sample-host-v9999999999 is protected", 0, "is protected")):
                if answer:
                    hook.write_text(f"#!/bin/sh\necho '{answer}' >&2\nexit 1\n", encoding="ascii")
                    hook.chmod(0o755)
                done = subprocess.run(["bash", "-c", step], cwd=tmp / "work", capture_output=True, text=True, timeout=60,
                                      env={"PATH": __import__("os").environ["PATH"], "HOME": str(tmp), "TAG": "sample-host-v7",
                                           "RUNNER_TEMP": str(tmp / "temp")})
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                self.assertIn(needle, done.stdout)
                self.assertEqual(git("tag", at="forge"), "", "the canary is never left behind")

    @unittest.skipUnless(shutil.which("git") and shutil.which("bash") and shutil.which("python3"), "git, bash or python3 is not installed")
    def test_a_signature_tag_that_is_there_is_taken_only_when_it_is_annotated_and_on_the_releases_commit(self):
        """The step itself, against a repository made here. The good message can be read from three of the four tags, so
        `verify` alone would take them: one is a commit's message, which a host refuses."""
        step = next(s["run"] for s in self.job["steps"] if "SIG_TAG" in s.get("run", ""))
        tag, name = "sample-host-v7", release.signature_tag("sample-host-v7")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)

            def git(*args, at="work"):
                done = subprocess.run(["git", "-C", str(tmp / at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                return done.stdout.strip()

            for place in ("work", "forge", "temp/release"):
                (tmp / place).mkdir(parents=True)
            (tmp / "work/scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            git("init", "-q", "--bare", at="forge")
            git("init", "-q", "-b", "main")
            git("remote", "add", "origin", str(tmp / "forge"))
            git("commit", "-q", "--allow-empty", "-m", "the release")
            commit, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
            work, key, message = tmp / "temp/release", tmp / "key.pem", tmp / "message"
            (work / "commit").write_text(commit + "\n", encoding="ascii")
            (work / "manifest.json").write_bytes(release.canonical_manifest(tag, commit, tree, 7))
            openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key))
            openssl("pkey", "-in", str(key), "-pubout", "-out", str(work / "key.pub"))
            der = openssl("dgst", "-sha256", "-sign", str(key), str(work / "manifest.json"))
            message.write_text(release.encode_signature_message(release.manifest(tag, commit, tree, 7), base64.b64encode(der).decode()),
                               encoding="ascii")
            git("commit", "-q", "--allow-empty", "--cleanup=verbatim", "-F", str(message))
            crafted = git("rev-parse", "HEAD")
            annotated = ("-a", "--cleanup=verbatim", "-F", str(message))
            for what, args, good in (("not annotated, on a commit whose message is the good one", (name, crafted), False),
                                     ("not annotated, on the release's commit", (name, commit), False),
                                     ("annotated, on another commit", (*annotated, name, crafted), False),
                                     ("annotated, on the release's commit", (*annotated, name, commit), True)):
                with self.subTest(what):
                    git("tag", *args)
                    git("push", "-q", "origin", f"refs/tags/{name}")
                    git("tag", "-d", name)
                    before = git("for-each-ref", at="forge")
                    done = subprocess.run(["bash", "-c", step], cwd=tmp / "work", capture_output=True, text=True, timeout=60,
                                          env={"PATH": os.environ["PATH"], "HOME": str(tmp), "TAG": tag, "RUNNER_TEMP": str(tmp / "temp")})
                    said = done.stdout + done.stderr
                    # Never replaced, and gone again before the next case, whatever this one says.
                    after, way = git("for-each-ref", at="forge"), f"git push origin :refs/tags/{name}"
                    git(*way.split()[1:])
                    git("tag", "-d", name)
                    self.assertEqual((git("for-each-ref", at="forge"), after), ("", before))
                    self.assertEqual(done.returncode, 0 if good else 1, said)
                    self.assertEqual((f"{name} exists and verifies: nothing to publish" in said, way in said), (good, not good), said)
                    if not good:
                        self.assertIn(f"{name} (object {before.split()[0]}) is there and is not an annotated tag on commit {commit}", said)
        page = (ROOT / "docs/runbooks/relay-agent-automation.md").read_text(encoding="utf-8")
        acts = re.findall(r"docs/runbooks/relay-agent-automation\.md, act (\d+)\.", step)
        self.assertEqual([len(re.findall(rf"(?m)^\| {act} \| Delete a signature tag ", page)) for act in acts], [1], acts)


class TagProtectionTest(unittest.TestCase):
    """The protected-tag rule: only the owner creates a release tag. A signature tag stays unprotected, so the
    release workflow can push it; a forged one does not verify on a host."""

    def setUp(self):
        self.lines = [line for line in OPS.read_text(encoding="utf-8").splitlines()]
        self.body_text = OPS_BODY.read_text(encoding="utf-8")

    def test_the_ops_file_is_one_post_with_the_smallest_scope(self):
        ops = [line for line in self.lines if line and not line.startswith("#")]
        self.assertEqual(ops, ["POST /repos/cchifor/ailab/tag_protections relay-agent-host-tag-protection.json 201"])
        self.assertIn("# scopes: write:repository", self.lines)
        for path in (OPS, OPS_BODY):
            self.assertNotIn(b"\r", path.read_bytes())

    def test_the_rule_names_the_owner_and_its_pattern_is_generated(self):
        """That the pattern covers exactly what a host accepts: scripts/tests/test_relay_agent_site.py."""
        body = json.loads(self.body_text)
        self.assertEqual((body["whitelist_usernames"], body["whitelist_teams"]), (["chifor"], []))
        identity = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        pattern = identity["host_pull"]["tag_pattern"]
        prefix = "${RELEASE_TAG_PREFIX}" if pattern is None else pattern[1:].partition("(")[0]
        self.assertEqual(body["name_pattern"], f"/^{prefix}[1-9][0-9]*$/")

    def test_the_operation_that_creates_a_tag_uses_the_same_prefix_and_no_other_name(self):
        prefix = json.loads(self.body_text)["name_pattern"][2:].partition("[")[0]
        self.assertEqual(json.loads(TAG_OPS[1].read_text(encoding="utf-8")),
                         {"tag_name": prefix + "${N}", "target": "${COMMIT}"})
        calls = [l for l in TAG_OPS[0].read_text(encoding="utf-8").splitlines() if l and not l.startswith("#")]
        self.assertEqual(calls, [f"GET /repos/cchifor/ailab/tags/{prefix}${{N}} - 404",
                                 "POST /repos/cchifor/ailab/tags relay-agent-host-tag.json 201",
                                 f"GET /repos/cchifor/ailab/tags/{prefix}${{N}} - 200"])

    def test_the_rule_goes_only_after_a_stop_that_stops_the_signer(self):
        """To suspend a unit of Flux stops only Flux: the CronJob goes on every five minutes."""
        text = " ".join(line.lstrip("# ") for line in TAG_OPS[2].read_text(encoding="utf-8").splitlines())
        for words in ("CronJob relay-agent-host-signer", "`suspend: true`", "a commit that Flux has applied", "no Job of it is active",
                      "To suspend the unit relay-agent-release is no stop"):
            self.assertIn(words, text)
        self.assertNotRegex(text, r"or the signer's unit \S+ is suspended")

    def test_what_acts_on_the_release_tags_is_on_the_owner_only_list(self):
        """A bot that could merge a change to these files could change what the owner says yes to."""
        listed = (ROOT / "ansible/roles/pr_reviewer/defaults/main.yml").read_text(encoding="utf-8")
        for path in (OPS, OPS_BODY, *TAG_OPS):
            with self.subTest(path.name):
                self.assertNotIn(b"\r", path.read_bytes())
        for path in ("scripts/owner-ops/", "scripts/relay-agent-host-tag-check.py", "scripts/relay-agent-host-sign.py"):
            self.assertIn(f"\n    - {path}\n", listed)

    def test_a_signature_tag_is_not_covered(self):
        rule = re.compile(json.loads(self.body_text)["name_pattern"].strip("/").replace("${RELEASE_TAG_PREFIX}", "sample-v"))
        for tag in ("relay-agent-host-1", "sample-v1"):
            self.assertIsNone(rule.search(release.signature_tag(tag)))


if __name__ == "__main__":
    unittest.main()
