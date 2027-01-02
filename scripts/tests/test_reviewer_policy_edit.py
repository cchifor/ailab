"""scripts/reviewer-policy-edit.py: the decided change of the review bots' policy.json, its proof and its way back.

The tool runs as the operator runs it, with the real gitea-owner-op.sh, against a fake forge: `kubectl` and `curl` on PATH
are stand-ins, and policy.json lives in a real git repository that the fake PUT commits to. The real policy is private, so
the tests bring a file of their own and run a copy of the tool that starts from it (its three ids are the only difference).
Nothing here can reach the real forge: every run first proves that both names resolve to the stand-ins.
"""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOL = os.path.join(REPO, "scripts", "reviewer-policy-edit.py")
ROLE = os.path.join(REPO, "ansible", "roles", "pr_reviewer", "defaults", "main.yml")
FIVE = ["ailab", "llm-router", "dsh-team-conductor", "cloudlab", "platform"]
NEW = [  # the first is a directory, the last a file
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
LINES = [f'owner_approval_paths_by_repo > cchifor/ailab: "{path}"' for path in NEW]  # as the tool prints them, after its + or -
# The owner token that FAKE mints (FAKE takes it from here), and the check that no run's output holds it or its start. The
# output also holds commit and blob ids, random hex that may hold "c0ffee" anywhere inside (CI run 223369: blob
# df6f7aa6e57c0ffee26a7943088ccdbfa8ffc170). So the check looks for c0ffee where a run of hex begins, and not followed by
# a hex digit the token does not have next: it is c0ffee and zeros. An id that begins with c0ffee0, about one in 268
# million, is red. Each stream is searched on its own: joined, the end of stdout would stand before the start of stderr.
MINTED = "c0ffee".ljust(40, "0")
MINTED_LEAK = re.compile(r"(?<![0-9a-f])c0ffee(?![1-9a-f])")


def assert_no_minted(test, *streams):
    """The check of run_tool here and of run_program in test_reviewer_list_complete: no stream holds the token or its start."""
    for stream in streams:
        test.assertIsNone(MINTED_LEAK.search(stream), "the owner token, or its start")


# The stand-in for both programs. State is files in FAKE: policy.git, token (the live owner token), dsh (the repositories
# that still have dsh), mode (what goes wrong), calls (one line per call that matters), slow (seconds that a delete takes).
FAKE = r'''#!/usr/bin/env python3
import base64, json, os, re, signal, subprocess, sys, time
D, args, me = os.environ["FAKE"], sys.argv[1:], os.path.basename(sys.argv[0])
MINTED = "@MINTED@"  # the owner token this stand-in mints: MINTED of the test module
at = lambda name: os.path.join(D, name)
def read(name):
    with open(at(name)) as f:
        return f.read()
def put(name, text):
    with open(at(name), "w") as f:
        f.write(text)
def note(line):
    with open(at("calls"), "a") as f:
        f.write(line + "\n")
def hold(place):  # in mode `hold PLACE` that call takes a second, in which a test sends its signals: `held` says that it began
    if mode == f"hold {place}" and not read("held"):
        put("held", place)
        time.sleep(1)
def git(*a, data=None):
    return subprocess.run(["git", "-C", at("policy.git"), *a], input=data, stdout=subprocess.PIPE, check=True).stdout
def commit(raw, message, name="policy.json"):
    blob = git("hash-object", "-w", "--no-filters", "--stdin", data=raw).decode().strip()
    rows = [r for r in git("ls-tree", "refs/heads/main").decode().splitlines() if not r.endswith(f"\t{name}")]
    tree = git("mktree", data="\n".join([*rows, f"100644 blob {blob}\t{name}\n"]).encode()).decode().strip()
    git("update-ref", "refs/heads/main", git("commit-tree", tree, "-p", "refs/heads/main", "-m", message).decode().strip())
mode = read("mode")
if me == "kubectl":
    assert args[:2] == ["--context", "admin@ai"], args
    line = " ".join(args)
    if " get pod " in line:
        hold("primary" if "infra-pg" in line else "first read")
        print("pod/infra-pg-1" if "infra-pg" in line else "pod/gitea-1")
    elif " git -C " in line:
        i = args.index("git")
        assert args[2:i] == ["-n", "gitea", "exec", "gitea-1", "-c", "gitea", "--"], args
        assert args[i + 2] == "/data/git/gitea-repositories/chifor/reviewer-coord.git", args
        if mode == "no read-back" and "PUT" in read("calls"):
            sys.exit("error: the pod does not answer")
        if mode == "ctrl-c at the read-back" and "PUT" in read("calls"):
            os.kill(os.getppid(), signal.SIGINT)
            time.sleep(20)
        sys.stdout.buffer.write(git(*args[i + 3:]))
    elif "generate-access-token" in line:
        note("MINT")
        if mode == "no mint":
            sys.exit("error: the pod does not answer")
        if mode == "hold mint":  # the pod makes the token also when kubectl has been stopped by then
            put("held", "mint")
            subprocess.Popen(["sh", "-c", f"sleep 1; printf %s {MINTED} >{at('token')}"], start_new_session=True,
                             stdout=subprocess.DEVNULL)
            time.sleep(1.5)
        else:
            put("token", MINTED)
        print(read("token"))
    elif "psql" in line:
        sql = sys.stdin.read()
        if sql.startswith("delete") and mode != "token stays":
            time.sleep(float(read("slow") or 0))
            put("token", "")
        elif sql.startswith("select") and read("token"):
            print(re.search(r"'(owner-op-[^']+)'", read("sql")).group(1))
        if sql.startswith("delete"):
            put("sql", sql)
    else:
        sys.exit(f"unexpected: {line}")
else:
    opt = {k: args[args.index(k) + 1] for k in ("-X", "-o", "--data-binary") if k in args}
    path = args[-1].split("/api/v1", 1)[1]
    def answer(code, body=""):
        with open(opt["-o"], "w") as f:
            f.write(body)
        print(code, end="")
        sys.exit(0)
    def lost():
        print("000", end="")
        sys.exit(28)
    if not read("token") or read("token") not in sys.stdin.read():
        answer(401)
    note(f"{opt['-X']} {path}")
    if path.endswith("/collaborators/dsh"):
        if "dsh-team-conductor" in path:
            hold("proof")
        answer(204 if path.split("/")[3] in read("dsh").split() else 404)
    assert (opt["-X"], path) == ("PUT", "/repos/chifor/reviewer-coord/contents/policy.json"), args
    body = json.load(open(opt["--data-binary"][1:]))
    assert set(body) == {"branch", "sha", "content", "message"} and body["branch"] == "main", body
    hold("put")
    hold("lost put")
    if mode in ("lost before", "hold lost put"):
        lost()
    if mode == "changed in between":
        commit(b"{}\n", "somebody else")
    if mode == "another file in between":
        commit(b"x", "somebody else", "other.txt")
    if mode == "another file, then lost":
        commit(b"x", "somebody else", "other.txt")
        lost()
    live = git("rev-parse", "refs/heads/main:policy.json").decode().strip()
    if live != body["sha"]:
        answer(422, json.dumps({"message": f"sha does not match [given: {body['sha']}, expected: {live}]"}))
    commit(base64.b64decode(body["content"], validate=True), body["message"])
    lost() if mode == "lost after" else answer(200, "{}")
'''.replace('"@MINTED@"', repr(MINTED), 1)
assert f"MINTED = {MINTED!r}  #" in FAKE and "@MINTED@" not in FAKE, "the stand-in mints MINTED"


def policy(**changes):
    p = {"v": 2, "epoch": "00000000-0000-4000-8000-000000000000", "automerge": True, "merge_method": "merge",
         "merge_personas": ["claude", "codex"], "multipart_strict_repos": ["cchifor/forge"],
         "merge_authors": ["chifor", "renovate-bot", "dev-worker-1-bot"], "merge_authors_by_repo": {},
         "owner_approval_paths_by_repo": {"cchifor/ailab": [".gitea/workflows/"], "cchifor/other": ["mise.toml"]},
         "unattended_authors": [], "guarded_paths": [".gitea/workflows/"], "pin_authors": []}
    p.update(changes)
    return p


def compact(value):
    return json.dumps(value).encode()  # on purpose not the layout the tool writes


def tool_for(raw, commit, blob=None):
    """The source of the tool that ships, with RAW, which COMMIT holds, as the file before the change."""
    with open(TOOL, encoding="utf-8") as f:
        code = f.read()
    blob = blob or hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
    for name, value in (("BEFORE_COMMIT", commit), ("BEFORE_BLOB", blob), ("BEFORE_SHA256", hashlib.sha256(raw).hexdigest())):
        code, n = re.subn(rf'^{name} = "[0-9a-f]+"$', f'{name} = "{value}"', code, flags=re.M)
        assert n == 1, name
    return code


def paths(ailab):
    """The policy of these tests with AILAB as the list of cchifor/ailab."""
    return policy(owner_approval_paths_by_repo={"cchifor/ailab": ailab, "cchifor/other": ["mise.toml"]})


AFTER = paths([".gitea/workflows/", *NEW])


@unittest.skipUnless(os.name == "posix", "the stand-ins are POSIX programs")
class ReviewerPolicyEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake, self.bin, self.tmpdir = (os.path.join(self.tmp, n) for n in ("fake", "bin", "tmpdir"))
        for d in (self.fake, self.bin, self.tmpdir):
            os.mkdir(d)
        for name in ("kubectl", "curl"):
            with open(os.path.join(self.bin, name), "w", encoding="utf-8") as f:
                f.write(FAKE)
            os.chmod(f.name, 0o755)
        self.env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE": self.fake,
                    "TMPDIR": self.tmpdir, "KUBECONFIG": os.path.join(self.tmp, "none"), "HTTPS_PROXY": "http://127.0.0.1:9",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                    **{f"GIT_{who}_{what}": "test" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        self.repo = os.path.join(self.fake, "policy.git")
        subprocess.run(["git", "init", "-q", "--bare", self.repo], check=True, env=self.env)
        self.first = compact(policy(automerge=False))
        self.before = compact(policy())
        self.start_from(self.before)

    # -- the forge and the tool ------------------------------------------------------------------------------
    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", self.repo, *args], input=data, stdout=subprocess.PIPE, check=True, env=self.env).stdout

    def commit(self, raw, name="policy.json"):
        """One more commit on `main`: the file NAME, at the top or in a new directory, is RAW."""
        blob = self.git("hash-object", "-w", "--no-filters", "--stdin", data=raw).decode().strip()
        top, _, inner = name.partition("/")
        new = f"100644 blob {blob}\t{inner or top}\n"
        if inner:
            new = f"040000 tree {self.git('mktree', data=new.encode()).decode().strip()}\t{top}\n"
        parent, rows = [], []
        if self.git("for-each-ref", "refs/heads/main"):
            parent = ["-p", "refs/heads/main"]
            rows = [r for r in self.git("ls-tree", "refs/heads/main").decode().splitlines() if not r.endswith(f"\t{top}")]
        tree = self.git("mktree", data="\n".join([*rows, new]).encode()).decode().strip()
        self.git("update-ref", "refs/heads/main", self.git("commit-tree", tree, *parent, "-m", "x").decode().strip())

    def start_from(self, raw):
        """A forge whose live file is RAW, after an older one, and a tool that starts from RAW."""
        for name in ("token", "dsh", "mode", "calls", "sql", "held", "slow"):
            self.set(name, "")
        if self.git("for-each-ref"):
            self.git("update-ref", "-d", "refs/heads/main")
        self.commit(b"the reviewers' notes\n", "README.md")
        self.commit(self.first)
        self.commit(raw)
        self.start, self.count = self.main(), self.commits()
        root = os.path.join(self.tmp, "repo", "scripts")
        os.makedirs(os.path.join(root, "owner-ops"), exist_ok=True)
        for name in ("gitea-owner-op.sh", os.path.join("owner-ops", "reviewer-policy-put.ops")):
            shutil.copyfile(os.path.join(REPO, "scripts", name), os.path.join(root, name))
        self.tool = os.path.join(root, "reviewer-policy-edit.py")
        self.write_tool(tool_for(raw, self.start))

    def write_tool(self, code):
        with open(self.tool, "w", encoding="utf-8") as f:
            f.write(code)

    def set(self, name, text):
        with open(os.path.join(self.fake, name), "w", encoding="utf-8") as f:
            f.write(text)

    def get(self, name):
        with open(os.path.join(self.fake, name), encoding="utf-8") as f:
            return f.read()

    def calls(self):
        return self.get("calls").split("\n")[:-1]

    def live(self):
        return self.git("cat-file", "blob", "refs/heads/main:policy.json")

    def main(self):
        return self.git("rev-parse", "refs/heads/main").decode().strip()

    def commits(self):
        return int(self.git("rev-list", "--count", "refs/heads/main"))

    def run_tool(self, *args, code=0, tool=None):
        for name in ("kubectl", "curl"):  # never the real ones, whatever PATH says
            self.assertEqual(shutil.which(name, path=self.env["PATH"]), os.path.join(self.bin, name))
        self.set("calls", "")
        r = subprocess.run([sys.executable, tool or self.tool, *args], capture_output=True, text=True, env=self.env,
                           stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.tmpdir), [], "the private request is gone")
        assert_no_minted(self, r.stdout, r.stderr)
        return r.stdout + r.stderr

    def assert_sent(self, puts):
        self.assertEqual([c for c in self.calls() if c.startswith("PUT")],
                         ["PUT /repos/chifor/reviewer-coord/contents/policy.json"] * puts)

    # -- write -----------------------------------------------------------------------------------------------
    def test_a_dry_run_shows_exactly_the_change_and_sends_nothing(self):
        out = self.run_tool("write")
        self.assertEqual([l for l in out.splitlines() if re.match(r"[-+] ", l)], [f"+ {line}" for line in LINES])
        self.assertNotIn("mise.toml", out, "nothing else of the private policy is printed")
        self.assertIn("DRY RUN", out)
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_write_from_the_right_start(self):
        out = self.run_tool("write", "--execute")
        self.assertEqual(json.loads(self.live()), AFTER)
        self.assertEqual(list(json.loads(self.live())), list(policy()), "the order of the keys stays")
        self.assertEqual(self.commits(), self.count + 1, "one commit")
        self.assertIn("README.md", self.git("ls-tree", "--name-only", "refs/heads/main").decode(), "the other files stay")
        self.assertIn(f"main is now commit {self.main()}", out)
        self.assertEqual(self.calls(), ["MINT", *(f"GET /repos/cchifor/{r}/collaborators/dsh" for r in FIVE),
                                        "PUT /repos/chifor/reviewer-coord/contents/policy.json"])
        self.assertIn(self.git("rev-parse", "refs/heads/main:policy.json").decode().strip(), out)
        # What both reviewers must report, by the runbook's own command.
        jq = subprocess.run(["jq", "-cS", "."], input=self.live(), capture_output=True, check=True).stdout
        self.assertIn(hashlib.sha256(jq).hexdigest(), out)
        self.assertIn(hashlib.sha256(jq).hexdigest(), self.run_tool("verify"))

    def test_write_again_changes_nothing(self):
        self.run_tool("write", "--execute")
        for args in (["write"], ["write", "--execute"]):
            self.assertIn("nothing to do", self.run_tool(*args))
            self.assertEqual((self.calls(), self.commits()), ([], self.count + 1))

    def test_a_write_starts_from_the_commit_that_was_read_and_from_no_other(self):
        self.commit(b"x", "other.txt")
        for args, code, why in ((["write", "--execute"], 2, "no longer"), (["undo", "--execute"], 0, "nothing to do"),
                                (["verify"], 3, "`before` is live")):
            out = self.run_tool(*args, code=code)
            self.assertIn(why, out)
            self.assertIn("other.txt", out)
            self.assertEqual((self.calls(), self.live()), ([], self.before))
        # The same files in a newer commit: main has moved on, so it is not what the operator read.
        self.start_from(self.before)
        self.commit(self.before + b" ")
        self.commit(self.before)
        self.assertIn("no longer", self.run_tool("write", "--execute", code=2))
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_a_commit_of_another_file_during_the_write_is_named_and_the_new_policy_is_live(self):
        self.set("mode", "another file in between")  # the forge asks only whether policy.json is the same
        out = self.run_tool("write", "--execute")
        self.assertIn("LIVE: `after`", out)
        self.assertIn("other.txt", out)
        self.assertEqual((json.loads(self.live()), self.git("cat-file", "blob", "refs/heads/main:other.txt")), (AFTER, b"x"))
        self.assertEqual(self.commits(), self.count + 2, "that one and ours")

    def test_a_lost_write_names_the_file_that_was_committed_meanwhile(self):
        self.set("mode", "another file, then lost")
        out = self.run_tool("write", "--execute", code=4)
        self.assertIn("other.txt", out.split("NOT LIVE")[1], "the next `write` will be refused because of it")
        self.assertEqual((self.live(), self.commits()), (self.before, self.count + 1))
        self.set("mode", "")
        out = self.run_tool("write", "--execute", code=2)
        self.assertIn("no longer", out)
        self.assertIn("other.txt", out)

    def test_a_file_in_a_directory_is_named_with_its_path(self):
        self.commit(b"x", "docs/notes.md")
        self.assertRegex(self.run_tool("verify", code=3), r"note: other files of main .*: docs/notes\.md\n")

    def test_another_file_is_refused_by_every_command(self):
        self.commit(self.before + b" ")
        for args in (["write", "--execute"], ["undo", "--execute"], ["verify"]):
            out = self.run_tool(*args, code=2)
            self.assertIn("another policy.json is live", out)
            self.assertIn(hashlib.sha256(self.before + b" ").hexdigest(), out, "it names the file, and does not print it")
            self.assertNotIn("epoch", out)
            self.assertEqual((self.calls(), self.commits()), ([], self.count + 1))
        # Somebody changes the file after the write: the undo must not take that change away.
        self.start_from(self.before)
        self.run_tool("write", "--execute")
        self.commit(compact({**AFTER, "merge_authors": ["chifor"]}))
        self.assertIn("another policy.json is live", self.run_tool("undo", "--execute", code=2))
        self.assertEqual(self.calls(), [])

    def test_the_tool_that_ships_refuses_the_file_of_these_tests(self):
        out = self.run_tool("write", "--execute", code=2, tool=TOOL)
        self.assertIn(f"no file with the blob id {self.module().BEFORE_BLOB}", out)
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_only_the_blob_id_of_the_file_before_is_accepted(self):
        # The id of the commit that holds the file looks the same and was once noted as its blob id.
        commit = self.git("rev-parse", "refs/heads/main").decode().strip()
        older = self.git("rev-parse", "refs/heads/main~1:policy.json").decode().strip()
        for blob, why in ((commit, "no file with the blob id"), (older, "is another file")):
            with self.subTest(why):
                self.write_tool(tool_for(self.before, commit, blob))
                self.assertIn(why, self.run_tool("write", "--execute", code=2))
                self.assertEqual((self.calls(), self.live()), ([], self.before))
        # A commit that holds another file, and the other way round: a file's id is no commit.
        self.write_tool(tool_for(self.before, self.git("rev-parse", "refs/heads/main~1").decode().strip()))
        self.assertIn("does not hold", self.run_tool("write", "--execute", code=2))
        self.write_tool(tool_for(self.before, self.git("rev-parse", "refs/heads/main:policy.json").decode().strip()))
        self.run_tool("write", "--execute", code=2)
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_a_lost_answer_is_settled_by_reading_the_file(self):
        self.set("mode", "lost after")
        self.assertIn("LIVE", self.run_tool("write", "--execute"))
        self.assertEqual((json.loads(self.live()), self.commits()), (AFTER, self.count + 1))
        self.assertIn("nothing to do", self.run_tool("write", "--execute"))
        self.assertEqual((self.calls(), self.commits()), ([], self.count + 1))
        self.start_from(self.before)
        self.set("mode", "lost before")
        self.assert_not_live(self.run_tool("write", "--execute", code=4), "the former file", "was lost", "`verify`")
        self.assertEqual(self.live(), self.before)
        self.set("mode", "")
        self.run_tool("write", "--execute")
        self.assertEqual(json.loads(self.live()), AFTER)

    def test_no_read_back_is_no_success(self):
        self.set("mode", "no read-back")
        self.assertIn("verify", self.run_tool("write", "--execute", code=4))
        self.set("mode", "")
        self.assertIn("nothing to do", self.run_tool("write", "--execute"))

    def test_a_file_changed_between_the_read_and_the_write_stays(self):
        self.set("mode", "changed in between")
        out = self.run_tool("write", "--execute", code=4)
        self.assertIn("sha does not match", out)
        # It was read back, so nothing is "not known".
        self.assert_not_live(out, "another policy.json is live", hashlib.sha256(b"{}\n").hexdigest(), "refused the PUT (HTTP 422)")
        self.assertNotIn("NOT KNOWN", out)
        self.assertEqual(self.live(), b"{}\n")
        self.assert_sent(1)

    def assert_not_live(self, out, *parts):
        """The last words are NOT LIVE with PARTS, and none of the words for the other cases."""
        last = out.split("NOT LIVE: ")[1]
        for part in parts:
            self.assertIn(part, last)
        for words in ("dsh-collaborator-remove.ops", "refused the PUT", "gitea-owner-op.sh stopped", "stopped the run", "was lost"):
            self.assertEqual(words in last, any(words in part for part in parts), f"{words}: {last}")

    def test_nothing_is_written_while_dsh_is_a_collaborator(self):
        for repo in FIVE:
            with self.subTest(repo):
                self.set("dsh", repo)
                self.assert_not_live(self.run_tool("write", "--execute", code=4), "the former file", "No PUT was sent",
                                     f"GET /repos/cchifor/{repo}/collaborators/dsh answered 204", "dsh-collaborator-remove.ops")
                self.assert_sent(0)
                self.assertEqual(self.live(), self.before)

    def test_a_run_that_stops_before_its_first_call_says_so(self):
        self.set("mode", "no mint")
        out = self.run_tool("write", "--execute", code=4)
        self.assert_not_live(out, "the former file", "No PUT was sent", "gitea-owner-op.sh stopped before it")
        self.assertEqual((self.calls(), self.live()), (["MINT"], self.before))

    # -- from the start of gitea-owner-op.sh on, no error may end in "nothing was sent" ------------------------
    def test_an_error_after_the_script_has_run_is_not_known(self):
        driver = os.path.join(self.tmp, "driver.py")
        with open(driver, "w", encoding="utf-8") as f:
            f.write("import runpy, sys, tempfile\n"
                    "clean = tempfile.TemporaryDirectory.cleanup\n"
                    "def cleanup(self):\n"
                    "    clean(self)\n"
                    "    raise OSError('the directory is busy')\n"
                    "tempfile.TemporaryDirectory.cleanup = cleanup\n"
                    "sys.argv = sys.argv[1:]\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        self.assertIn("nothing was sent", self.run_tool(self.tool, "write", tool=driver, code=2), "true for a dry run")
        out = self.run_tool(self.tool, "write", "--execute", tool=driver, code=4)
        self.assertIn("NOT KNOWN whether the new file is live: the directory is busy", out)
        self.assertIn("`verify`", out)
        self.assertNotIn("nothing was sent", out)
        self.assertEqual(json.loads(self.live()), AFTER)
        self.assert_sent(1)
        # A token that may still be alive goes before everything else.
        self.start_from(self.before)
        self.set("mode", "token stays")
        self.set("sql", "'owner-op-x'")
        self.assertIn("NOT KNOWN", self.run_tool(self.tool, "write", "--execute", tool=driver, code=5))

    def test_ctrl_c_during_the_read_back_is_not_known(self):
        self.set("mode", "ctrl-c at the read-back")
        out = self.run_tool("write", "--execute", code=4)
        self.assertIn("NOT KNOWN whether the new file is live: SIGINT", out)
        self.assertIn("`verify`", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(json.loads(self.live()), AFTER)
        self.set("mode", "")
        self.assertIn("nothing to do", self.run_tool("write", "--execute"))

    def test_the_owner_token_goes_also_when_nobody_reads_the_output_any_more(self):
        p = subprocess.Popen([sys.executable, self.tool, "write", "--execute"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.addCleanup(p.stderr.close)
        while "EXECUTE: " not in p.stdout.readline():
            self.assertIsNone(p.poll())
        p.stdout.close()
        self.assertEqual((p.stderr.read(), p.wait(timeout=60)), ("", 0))
        self.assertEqual(self.get("token"), "", "no owner token is left")
        self.assertEqual((json.loads(self.live()), os.listdir(self.tmpdir)), (AFTER, []))

    def test_an_owner_token_that_may_be_alive_is_never_a_success(self):
        self.set("mode", "token stays")
        self.set("sql", "'owner-op-x'")
        out = self.run_tool("write", "--execute", code=5)
        self.assertIn("REVOCATION NOT CONFIRMED", out)
        self.assertEqual(json.loads(self.live()), AFTER)

    # -- a stop: Ctrl-C in a terminal goes to the whole group, `docker stop` and Ctrl-C at `docker run` only to the tool ----
    IN_A_TERMINAL, DOCKER_STOP = ([signal.SIGINT], os.killpg), ([signal.SIGTERM], os.kill)

    def stop_at(self, place, way, code=4, args=("write", "--execute"), token=False, **more):
        """Run the tool, and stop it while the call at PLACE is under way. The output of the whole run."""
        signals, send = way
        self.set("mode", f"hold {place}")
        p = subprocess.Popen([sys.executable, self.tool, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=self.env, stdin=subprocess.DEVNULL, start_new_session=True, **more)
        self.addCleanup(p.stdout.close)
        for _ in range(600):
            if self.get("held"):
                break
            time.sleep(0.05)
        for s in signals:
            send(p.pid, s)
            time.sleep(0.05)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, code, out)
        self.assertNotIn("Traceback", out)
        self.assertEqual((bool(self.get("token")), os.listdir(self.tmpdir)), (token, []), "no owner token and no file is left")
        return out

    def test_a_stop_before_the_put_sends_none_and_deletes_the_owner_token(self):
        proofs = [f"GET /repos/cchifor/{repo}/collaborators/dsh" for repo in FIVE]
        two = [self.IN_A_TERMINAL, self.DOCKER_STOP]
        impatient = [signal.SIGHUP, signal.SIGINT, signal.SIGINT, signal.SIGTERM]
        for place, calls, ways in (("primary", [], two), ("mint", ["MINT"], two),
                                   ("proof", ["MINT", *proofs[:3]], [*two, ([signal.SIGINT], os.kill), (impatient, os.killpg)])):
            for way in ways:
                with self.subTest(place=place, signals=way[0], send=way[1].__name__):
                    self.start_from(self.before)
                    out = self.stop_at(place, way)
                    self.assertIn(f"{way[0][0].name}: the run is stopping", out)
                    self.assert_not_live(out, "the former file", "No PUT was sent", f"{way[0][0].name} stopped the run before it")
                    self.assertEqual((self.calls(), self.live()), (calls, self.before))
                    if calls:  # the mint has ended, so the token is known, and its next use is refused
                        self.assertIn("deleted: next use -> HTTP 401", out)

    def test_a_stop_during_the_put_says_what_is_live(self):
        for way in (self.IN_A_TERMINAL, self.DOCKER_STOP):
            with self.subTest(way[1].__name__):
                self.start_from(self.before)
                out = self.stop_at("put", way, code=0)
                self.assertIn("LIVE: `after`", out)
                self.assertIn(f"{way[0][0].name} came too late: the PUT had begun", out)
                self.assertEqual(json.loads(self.live()), AFTER)
                self.assert_sent(1)
        self.start_from(self.before)
        self.assert_not_live(self.stop_at("lost put", self.DOCKER_STOP), "the former file", "was lost or the run was cut off", "`verify`")
        self.assert_sent(1)

    def test_a_stop_before_the_script_starts_sends_nothing(self):
        # Process 1 of a container is not stopped by a signal that it has no handler for: so each of the three has one.
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for args in (["write", "--execute"], ["verify"]):
                with self.subTest(s.name, args=args):
                    self.start_from(self.before)
                    self.assertEqual(self.stop_at("first read", ([s], os.kill), 2, args), f"stopped ({s.name}), nothing was sent\n")
                    self.assertEqual((self.calls(), self.live()), ([], self.before))

        def twice(pid, s):  # both are there before the tool can act on the first
            os.kill(pid, s)
            os.kill(pid, signal.SIGTERM)
        self.start_from(self.before)
        self.assertEqual(self.stop_at("first read", ([signal.SIGINT], twice), 2), "stopped (SIGINT), nothing was sent\n")

    def test_a_stop_while_the_tool_reads_its_arguments(self):
        driver = os.path.join(self.tmp, "driver.py")
        with open(driver, "w", encoding="utf-8") as f:
            f.write("import argparse, os, runpy, signal, sys\n"
                    "class Parser(argparse.ArgumentParser):\n"
                    "    def __init__(self, *args, **more):\n"
                    "        os.kill(os.getpid(), signal.SIGHUP)\n"
                    "        super().__init__(*args, **more)\n"
                    "argparse.ArgumentParser = Parser\n"
                    "sys.argv = sys.argv[1:]\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        out = self.run_tool(self.tool, "write", "--execute", tool=driver, code=2)
        self.assertEqual(out, "stopped (SIGHUP), nothing was sent\n")

    def test_a_stop_while_the_script_starts_sends_nothing(self):
        # Until the script has its traps, bash drops a SIGINT that reaches it alone while it waits for a program.
        python = os.path.join(self.bin, "python3")
        with open(python, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\n'
                    'if [ "$1" = -c ] && [ "$(cat "$FAKE/mode")" = "hold script start" ] && [ ! -s "$FAKE/held" ]; then\n'
                    '  echo x >"$FAKE/held"\n  sleep 1\nfi\n'
                    f'exec {sys.executable} "$@"\n')
        os.chmod(python, 0o755)
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for send in (os.kill, os.killpg):
                with self.subTest(s.name, send=send.__name__):
                    self.start_from(self.before)
                    out = self.stop_at("script start", ([s], send))
                    self.assert_not_live(out, "the former file", "No PUT was sent", f"{s.name} stopped the run before it")
                    self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_a_stop_before_the_script_has_its_traps_leaves_no_directory(self):
        # The script makes its directory first, and its traps, which remove it, a moment later.
        mktemp = os.path.join(self.bin, "mktemp")
        with open(mktemp, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\n{shutil.which("mktemp")} "$@"\necho x >"$FAKE/held"\nsleep 1\n')
        os.chmod(mktemp, 0o755)
        out = self.stop_at("nothing", self.DOCKER_STOP)
        self.assert_not_live(out, "the former file", "No PUT was sent", "SIGTERM stopped the run before it")
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_a_signal_just_before_the_script_is_there_reaches_it(self):
        driver = os.path.join(self.tmp, "driver.py")
        with open(driver, "w", encoding="utf-8") as f:
            f.write("import os, runpy, signal, subprocess, sys\n"
                    "class Popen(subprocess.Popen):\n"
                    "    def __init__(self, args, **more):\n"
                    "        if args[0].endswith('/bash'):\n"
                    "            os.kill(os.getpid(), signal.SIGTERM)\n"
                    "        super().__init__(args, **more)\n"
                    "subprocess.Popen = Popen\n"
                    "sys.argv = sys.argv[1:]\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        out = self.run_tool(self.tool, "write", "--execute", tool=driver, code=4)
        self.assert_not_live(out, "the former file", "No PUT was sent", "SIGTERM stopped the run before it")
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_a_stop_of_a_dry_run_ends_it(self):
        self.script('echo x >"$FAKE/held"\nsleep 1\n')
        for s in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(s.name):
                self.set("held", "")
                out = self.stop_at("nothing", ([s], os.kill), 2, ["write"])
                self.assertEqual(out.splitlines()[-1], f"stopped ({s.name}), nothing was sent")
                self.assertNotIn("the run is stopping", out)

    def script(self, text):
        """TEXT in place of gitea-owner-op.sh, beside the tool."""
        with open(os.path.join(os.path.dirname(self.tool), "gitea-owner-op.sh"), "w", encoding="utf-8") as f:
            f.write(text)

    def test_the_script_gets_one_sigterm_whatever_comes_and_how_often(self):
        # A signal that is ignored when bash starts cannot be caught in it, so the tool has to start it with none ignored.
        self.script("for s in INT TERM HUP; do trap \"echo got $s\" $s; done\n"
                    'echo x >"$FAKE/held"\nfor i in 1 2 3 4 5 6 7 8 9 10; do sleep 0.1; done\n')
        def ignore():
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(s, signal.SIG_IGN)

        for start in ({}, {"preexec_fn": ignore}):
            for send in (os.killpg, os.kill):
                with self.subTest(send.__name__, ignored=bool(start)):
                    self.set("held", "")
                    out = self.stop_at("nothing", ([signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGINT], send), **start)
                    self.assertEqual(re.findall("got .*", out), ["got TERM"])

    def test_the_wait_for_the_script_has_an_end(self):
        with open(self.tool, encoding="utf-8") as f:
            code = f.read()
        self.assertRegex(code, r"(?m)^STOP_BOUND = \d+ ")
        self.write_tool(re.sub(r"(?m)^STOP_BOUND = \d+ ", "STOP_BOUND = 1 ", code))
        for minted, token in (("", "owner-op-reviewer-policy-put-..."), ("[1Z] owner token owner-op-x-1 minted (scopes y)", "owner-op-x-1")):
            with self.subTest(token):
                self.set("held", "")
                self.script(f"trap '' TERM\necho '{minted}'\necho x >\"$FAKE/held\"\nfor i in 1 2 3 4 5 6; do sleep 1; done\n")
                out = self.stop_at("nothing", self.DOCKER_STOP, code=5)
                self.assertIn("NOT KNOWN whether the new file is live: gitea-owner-op.sh has not ended 1 seconds after SIGTERM", out)
                self.assertIn(f"its name is {token}. Delete it", out)

    def test_after_the_wait_the_script_still_deletes_its_token(self):
        # Outside a container. The tool has gone by then, and the script's directory with it, and it must not have said "deleted".
        # In a container the script ends together with the tool, and the token stays: the runbook says so.
        with open(self.tool, encoding="utf-8") as f:
            self.write_tool(re.sub(r"(?m)^STOP_BOUND = \d+ ", "STOP_BOUND = 1 ", f.read()))
        self.set("slow", "3")
        out = self.stop_at("proof", self.DOCKER_STOP, code=5, token=True)
        self.assertRegex(out, r"The owner token may still exist: its name is owner-op-reviewer-policy-put-\d{14}-[0-9a-f]{8}\. Delete it")
        self.assertNotIn("deleted:", out)
        for _ in range(200):
            if not self.get("token"):
                break
            time.sleep(0.05)
        self.assertEqual((self.get("token"), self.live()), ("", self.before))

    # -- undo and verify -------------------------------------------------------------------------------------
    def test_undo_restores_the_exact_bytes_and_a_second_one_changes_nothing(self):
        self.assertIn("nothing to do", self.run_tool("undo", "--execute"))
        self.run_tool("write", "--execute")
        out = self.run_tool("undo")
        self.assertEqual([l for l in out.splitlines() if re.match(r"[-+] ", l)], [f"- {line}" for line in LINES])
        self.assertEqual((self.calls(), json.loads(self.live())), ([], AFTER))
        self.run_tool("undo", "--execute")
        self.assert_sent(1)
        self.assertEqual((self.live(), self.commits()), (self.before, self.count + 2))
        self.assertIn("nothing to do", self.run_tool("undo", "--execute"))
        self.assertEqual((self.calls(), self.commits()), ([], self.count + 2))
        # main is not the commit of the decision any more: the change goes in again only with a new start in the tool.
        self.assertIn("no longer", self.run_tool("write", "--execute", code=2))
        self.assertEqual((self.calls(), self.live()), ([], self.before))

    def test_another_file_of_main_does_not_hold_up_the_way_back(self):
        self.run_tool("write", "--execute")
        self.assertNotIn("note:", self.run_tool("verify"))
        self.commit(b"x", "other.txt")
        self.commit(b"new notes\n", "README.md")
        for args, why in ((["verify"], "`after` is live"), (["write", "--execute"], "nothing to do"), (["undo"], "DRY RUN")):
            out = self.run_tool(*args)
            self.assertIn(why, out)
            self.assertIn("README.md, other.txt", out)
            self.assertEqual((self.calls(), json.loads(self.live())), ([], AFTER))
        out = self.run_tool("undo", "--execute")
        self.assertIn("LIVE: `before`", out)
        self.assertIn("README.md, other.txt", out.split("LIVE:")[1])
        self.assertEqual((self.live(), self.commits()), (self.before, self.count + 4))
        for name, raw in (("other.txt", b"x"), ("README.md", b"new notes\n")):
            self.assertEqual(self.git("cat-file", "blob", f"refs/heads/main:{name}"), raw, "the undo touches policy.json alone")

    def test_an_undo_with_a_lost_answer(self):
        self.run_tool("write", "--execute")
        self.set("mode", "lost after")
        self.assertIn("LIVE", self.run_tool("undo", "--execute"))
        self.assertEqual(self.live(), self.before)

    def test_verify_tells_the_two_files_apart(self):
        self.assertIn("before", self.run_tool("verify", code=3))
        self.run_tool("write", "--execute")
        self.assertIn("after", self.run_tool("verify"))
        self.assertEqual(self.calls(), [])
        # The digest is jq's for a file that is not plain ASCII, too.
        self.start_from(compact(policy(epoch="caf\u00e9-\U0001f511")))
        jq = subprocess.run(["jq", "-cS", "."], input=self.live(), capture_output=True, check=True).stdout
        self.assertIn(hashlib.sha256(jq).hexdigest(), self.run_tool("verify", code=3))

    # -- the change itself -----------------------------------------------------------------------------------
    def module(self):
        spec = importlib.util.spec_from_file_location("reviewer_policy_edit", TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_paths_that_are_there_stay_where_they_are(self):
        # Their neighbours are other paths, not other spellings: a file below a new directory, a longer name, the same with - for _,
        # the directory above.
        there = [f"{NEW[0]}kustomization.yaml", "z/", f"{NEW[-1]}.md", NEW[-1].replace("_", "-"), "scripts/tests/", ".gitea/workflows/"]
        self.start_from(compact(paths(there)))
        out = self.run_tool("write", "--execute")
        self.assertEqual(json.loads(self.live()), paths([*there, *NEW]))
        self.assertEqual(re.findall(r"^[-+] .*", out, re.M), [f"+ {line}" for line in LINES], out)

    def test_it_refuses_a_file_in_which_the_change_is_not_the_one_that_was_decided(self):
        # A file with a part of the change is not the one of the decision either. And another spelling is neither taken as there nor
        # added beside: a person decides that file.
        partly = [(f"has {path} already, and not the rest", compact(paths([path, "z/"]))) for path in NEW]
        spellings = {path: [other for other in (
            path.replace("relay", "Relay", 1), path.upper(), f"/{path}", f"./{path}", f"{path}/", f" {path}", path.rstrip("/"),
            path.replace("/", "//", 1), path.replace("/", "/./", 1)) if other != path] for path in NEW}
        spelled = {path: [(f"holds {json.dumps([other])}, another spelling", compact(paths([".gitea/workflows/", other]))) for other in others]
                   for path, others in spellings.items()}
        # Every path through the function alone. Further down, a directory and a file go through the whole tool.
        tool = self.module()
        for why, raw in [*partly, *(case for cases in spelled.values() for case in cases)]:
            with self.subTest(raw), self.assertRaisesRegex(tool.Refused, re.escape(why)):
                tool.changed(raw)
        for why, raw in (
                ("already: there is nothing to change", compact(paths([".gitea/workflows/", *NEW]))),
                partly[0], partly[-1], *spelled[NEW[0]], *spelled[NEW[-1]],
                (f"has {', '.join(NEW[1:])} already, and not the rest", compact(paths(NEW[1:]))),
                ("another spelling", compact(paths([*NEW, spellings[NEW[0]][0]]))),
                ("the entry of cchifor/ailab is not a list of paths", compact(paths(NEW[0]))),
                ("the entry of cchifor/ailab is not a list of paths", compact(paths([".gitea/workflows/", 7]))),
                ("does not name repositories", compact(policy(owner_approval_paths_by_repo=["cchifor/ailab"]))),
                ("does not name repositories", compact(policy(owner_approval_paths_by_repo={}))),
                ("the file has no 'cchifor/ailab'", compact(policy(owner_approval_paths_by_repo={"cchifor/other": ["mise.toml"]}))),
                ("the file has no 'cchifor/ailab'", compact(policy(owner_approval_paths_by_repo={"cchifor/Ailab": []}))),
                ("the file has no 'owner_approval_paths_by_repo'",
                 compact({k: v for k, v in policy().items() if k != "owner_approval_paths_by_repo"})),
                ("twice", compact(policy())[:-1] + b', "epoch": "another"}')):
            with self.subTest(raw):
                self.start_from(raw)
                self.assertIn(why, self.run_tool("write", "--execute", code=2))
                self.assertEqual((self.calls(), self.live()), ([], raw))

    def test_it_refuses_a_change_of_anything_else(self):
        tool = self.module()
        decided = tool.paths_join
        for key, value in (("epoch", "another"), ("v", 3), ("automerge", False), ("merge_authors", ["chifor"]), ("surplus", [])):
            with self.subTest(key):
                tool.paths_join = lambda p, k=key, v=value: (decided(p), p.update({k: v}))
                with self.assertRaisesRegex(tool.Refused, key):
                    tool.changed(self.before)

    def test_it_refuses_any_other_change_of_the_lists(self):
        # They are all under the one key that may change.
        tool = self.module()
        decided = tool.paths_join
        elsewhere = "also touch the list of another repository"
        here = f"not be the former one with the {len(NEW)} new paths at its end"
        for what, why, more in (
                ("an entry more in another list", elsewhere, lambda lists: lists["cchifor/other"].append("x")),
                ("another list more", elsewhere, lambda lists: lists.update({"cchifor/new": None})),
                ("another list less", elsewhere, lambda lists: lists.pop("cchifor/other")),
                ("an entry less", here, lambda lists: lists["cchifor/ailab"].remove(".gitea/workflows/")),
                ("one entry too many", here, lambda lists: lists["cchifor/ailab"].append("x")),
                ("one of the new entries not", here, lambda lists: lists["cchifor/ailab"].remove(NEW[1])),
                ("none of the new entries", here, lambda lists: lists.update({"cchifor/ailab": [".gitea/workflows/"]})),
                ("another order", here, lambda lists: lists["cchifor/ailab"].reverse()),
                ("the list is gone", here, lambda lists: lists.pop("cchifor/ailab"))):
            with self.subTest(what):
                tool.paths_join = lambda p, more=more: (decided(p), more(p["owner_approval_paths_by_repo"]))
                with self.assertRaisesRegex(tool.Refused, why):
                    tool.changed(self.before)
        # No lists any more, or something else in their place: a refusal like the others, and no error of the program.
        for value in ("gone", None, [], {}, 7):
            with self.subTest(value=value):
                tool.paths_join = lambda p, value=value: (decided(p), p.pop("owner_approval_paths_by_repo"), value == "gone" or p.update(
                    owner_approval_paths_by_repo=value))
                with self.assertRaisesRegex(tool.Refused, "owner_approval_paths_by_repo would not name repositories any more"):
                    tool.changed(self.before)
        tool.paths_join = decided
        self.assertEqual(json.loads(tool.changed(self.before)), AFTER)

    def test_the_paths_are_entries_of_the_roles_list(self):
        # The role's list is the reviewed one: the entries stand there in the same spelling, wherever in the list they are. And each
        # is a file of this checkout, or a directory when it ends in /, so this test is red too when one goes or gets another name.
        with open(ROLE, encoding="utf-8") as f:
            role = yaml.safe_load(f)["pr_reviewer_owner_approval_paths_by_repo"]
        tool = self.module()
        self.assertEqual((tool.PATHS_OF, tool.NEW_PATHS), ("cchifor/ailab", NEW))
        self.assertEqual([path for path in NEW if path not in role["cchifor/ailab"]], [], "not in the role's list")
        self.assertEqual([path for path in NEW if not (os.path.isdir if path.endswith("/") else os.path.isfile)(os.path.join(REPO, path))],
                         [], "not in this checkout")

    def test_the_difference_shows_nested_values_removals_and_empty_containers(self):
        # The printer as a change needs it that removes, empties or nests (the dsh change did all three).
        tool = self.module()
        old = compact({"by_repo": {"o/a": ["x"], "o/b": ["y"]}, "list": ["z"], "flat": ["k"]})
        new = compact({"by_repo": {"o/b": ["y"]}, "list": [], "flat": ["k", "n"]})
        self.assertEqual(sorted(tool.difference(old, new)), sorted(['- by_repo > o/a: "x"', '- list: "z"', "+ list: []",
                                                                    '+ flat: "n"']))
        self.assertEqual(tool.difference(compact({"m": {"r": ["x"]}}), compact({"m": {}})), ['- m > r: "x"', "+ m: {}"])

    def test_the_request_is_not_in_the_repository(self):
        self.assertFalse(os.path.exists(os.path.join(REPO, "scripts", "owner-ops", "reviewer-policy-put.json")))


if __name__ == "__main__":
    unittest.main()
