"""scripts/reviewer-list-complete.py: the owner's act that completes the review bots' list, and its way back.

The tool runs as the operator runs it, with the real gitea-owner-op.sh and the real relay_agent_final_cut.py, on two real git
repositories: a small cchifor/ailab with a reviewed list, and chifor/reviewer-coord as reviewer-policy-edit.py leaves it.
Stand-ins are `kubectl` and `curl` on PATH (those of test_reviewer_policy_edit.py, with the calls of this tool) and the opener
through which the comparison reads the forge. Nothing here can reach the real forge.
"""
import contextlib
import hashlib
import importlib.util
import io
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
from unittest import mock

import yaml

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS))
sys.path.insert(0, TESTS)
import test_reviewer_policy_edit as first  # noqa: E402
import test_relay_agent_merge_rule as rule  # noqa: E402

TOKEN = "CANARYforgeTOKEN0123456789abcdef0123456789"
RECORD = "relay-agent-final-cut.json"
COORD = "/repos/chifor/reviewer-coord"
# The rule of main as the owner decided it, with the one check that the stand-in's list of checks names.
RULE = {**rule.RULE, "status_check_contexts": ["one check"]}
# The first part, which reviewer-policy-edit.py wrote on 2026-12-28 and that tool has moved on from: the seven owner paths it
# gave cchifor/ailab, and the policy.json it left, from which this act starts (reviewer-list-complete.py, FIRST_PART).
SEVEN = ["kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
         "kubernetes/apps/clusters/ai/tofu-controller.yaml", "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
         "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py", "ansible/roles/pr_reviewer/"]
FIRST = first.policy(owner_approval_paths_by_repo={"cchifor/ailab": [".gitea/workflows/", *SEVEN], "cchifor/other": ["mise.toml"]})
# Five that the role's list gets with #2755, and policy.json with this act.
FIVE = ["kubernetes/apps/apps/gitea/gitea.yaml", "kubernetes/apps/apps/gitea/merge-key/", "kubernetes/apps/clusters/ai/gitea-merge-key.yaml",
        "scripts/owner-ops/ailab-merge-styles.json", "scripts/owner-ops/ailab-merge-styles.ops"]
# What the calls of this tool do to the repository. `mode` is "WHAT KIND", KIND one of branch, pull, merge.
CALLS = r'''    if path.startswith("/repos/chifor/reviewer-coord/") and opt["-X"] == "POST":
        with open(opt["--data-binary"][1:]) as f:
            body = json.load(f)
        with open(at("bodies"), "a") as f:
            f.write(json.dumps(body) + "\n")
        what = path[len("/repos/chifor/reviewer-coord/"):]
        kind = {"contents": "branch", "pulls": "pull"}.get(what, "merge")
        hold(kind)
        ref = lambda name: git("rev-parse", name).decode().strip()
        rows = lambda name: {r.split("\t")[1]: r.split("\t")[0] for r in git("ls-tree", name).decode().splitlines()}
        def made(tree, *parents):
            data = "".join(f"{meta}\t{name}\n" for name, meta in tree.items()).encode()
            return git("commit-tree", git("mktree", data=data).decode().strip(), *(x for p in parents for x in ("-p", p)), "-m", "x").decode().strip()
        if mode == f"lost before {kind}":
            lost()
        if kind == "branch":
            assert set(body) == {"branch", "new_branch", "message", "files"} and body["branch"] == "main", body
            if git("for-each-ref", "refs/heads/" + body["new_branch"]):
                answer(409, "branch already exists")
            tree = rows("refs/heads/main")
            for f in body["files"]:
                live = tree.pop(f["path"], "- - none").split()[2]
                if live != f.get("sha", "none"):
                    answer(422, "sha does not match")
                if f["operation"] != "delete":
                    blob = git("hash-object", "-w", "--no-filters", "--stdin", data=base64.b64decode(f["content"], validate=True)).decode().strip()
                    tree[f["path"]] = f"100644 blob {blob}"
            git("update-ref", "refs/heads/" + body["new_branch"], made(tree, ref("refs/heads/main")))
        elif kind == "pull":
            assert set(body) == {"base", "head", "title", "body"} and body["base"] == "main", body
            number = 1 + len(git("for-each-ref", "refs/pull").splitlines())
            git("update-ref", f"refs/pull/{number}/head", ref("refs/heads/" + body["head"]))
            put(f"pull-{number}", json.dumps({"state": "open", "merged": False, "base": {"ref": body["base"]}, "head": {"ref": body["head"]}}))
        else:
            head = f"refs/pull/{int(what.split('/')[1])}/head"
            assert what.split("/")[0::2] == ["pulls", "merge"], what
            if mode == "head moves":
                git("update-ref", head, made(rows(head), ref("refs/heads/main")))
            if mode == "main moves":
                commit(b"x", "somebody else", "other.txt")
            if body["head_commit_id"] != ref(head):
                answer(409, "head out of date")
            base, mine, tree = rows(head + "~1"), rows(head), rows("refs/heads/main")
            for name in base.keys() | mine.keys():
                if base.get(name) != mine.get(name):
                    tree.pop(name, None)
                    tree.update({name: mine[name]} if name in mine else {})
            if mode == "a third file":  # the parents are the right ones, and only the tree tells
                tree["third.txt"] = tree["README.md"]
            if mode == "another record":
                tree["relay-agent-final-cut.json"] = tree["README.md"]
            into, pull = "release" if mode == "the merge goes elsewhere" else "main", f"pull-{what.split('/')[1]}"
            git("update-ref", f"refs/heads/{into}", made(tree, ref("refs/heads/main"), *([] if mode == "squash" else [ref(head)])))
            put(pull, json.dumps({**json.loads(read(pull)), "state": "closed", "merged": True, "base": {"ref": into}}))
        lost() if mode == f"lost after {kind}" else answer(200 if kind == "merge" else 201, "{}")
'''
HOOK = '    if path.endswith("/collaborators/dsh"):\n'
# The second look at the tree of the reviewed commit is the last one before the merge. After it somebody changes the target.
GIT = '        sys.stdout.buffer.write(git(*args[i + 3:]))\n'
TARGET = r'''        if mode == "the target changes" and "ls-tree" in args and args[-1] == git("rev-parse", "refs/pull/1/head").decode().strip():
            put("looks", read("looks") + "x")
            if read("looks") == "xx":
                put("pull-1", json.dumps({**json.loads(read("pull-1")), "base": {"ref": "release"}}))
'''
# In mode `hold between` the first look after the first call takes a second.
BETWEEN = '        if "/contents" in read("calls"):\n            hold("between")\n'
FAKE = first.FAKE.replace(HOOK, CALLS + HOOK).replace(GIT, BETWEEN + GIT + TARGET).replace('"PUT" in read("calls")', '"/merge" in read("calls")')
assert CALLS in FAKE and BETWEEN in FAKE and TARGET in FAKE and '"/merge" in read("calls")' in FAKE

# Runs one of the programs of ROOT with the stand-in for the forge's API, which answers from the two repositories.
DRIVER = r'''import contextlib, importlib.util, io, json, os, subprocess, sys
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
root, fake, program, *args = sys.argv[1:]
sys.path.insert(0, os.path.join(root, "scripts"))
spec = importlib.util.spec_from_file_location("program", os.path.join(root, "scripts", program))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def read(name):
    with open(os.path.join(fake, name)) as f:
        return f.read()
def opener(request, timeout):
    assert (request.get_method(), request.get_header("Authorization")) == ("GET", "token CANARYforgeTOKEN0123456789abcdef0123456789")
    url = urlsplit(request.full_url)
    assert url.netloc == "git.chifor.me" and "CANARY" not in request.full_url
    owner, name, rest = url.path.split("/repos/", 1)[1].split("/", 2)
    query = {key: value[0] for key, value in parse_qs(url.query).items()}
    page = int(query.get("page", 1))
    def git(*a):
        return subprocess.run(["git", "-C", {"ailab": root, "reviewer-coord": os.path.join(fake, "policy.git")}[name], *a],
                              stdout=subprocess.PIPE, check=True).stdout
    def main_moves(when):
        if read("mode") == f"main moves {when}":
            subprocess.run(["git", "-C", os.path.join(fake, "policy.git"), "update-ref", "refs/heads/main", read("next")], check=True)
    if name == "reviewer-coord" and read("mode") == "a token for ailab only":
        raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO())
    if rest == "pulls":
        answer = b"[]"
    elif rest.startswith("pulls/"):
        if read("afterwards") and "POST" in read("calls"):
            if read("afterwards") == "a list":
                return contextlib.closing(io.BytesIO(b"[]"))
            raise {"no answer": URLError("timed out"), "half an answer": IncompleteRead(b"{")}[read("afterwards")]
        main_moves("while the pull request is read")
        pull = json.loads(read("pull-" + rest[6:]))
        pull["head"]["sha"] = git("rev-parse", f"refs/{rest.replace('pulls', 'pull')}/head").decode().strip()
        answer = json.dumps(pull).encode()
    elif rest == "branch_protections/main":
        answer = read("rule").encode()
    elif rest == "raw/kubernetes/apps/apps/dsh/k8s-admin.yaml":
        answer = b"kind: ServiceAccount\n"
    elif rest.startswith("raw/"):
        answer = git("cat-file", "blob", f"refs/heads/{query['ref']}:{rest[4:]}" if query["ref"] == "main" else f"{query['ref']}:{rest[4:]}")
    elif rest.endswith("/statuses"):
        main_moves("during the comparison")
        answer = json.dumps([{"context": "script-tests / x (push)", "status": read("tests")}]).encode()
    elif rest == "commits":
        ref = "refs/heads/main" if query["sha"] == "main" else query["sha"]
        rows = [row.split("|") for row in git("log", "--date-order", "--format=%H|%P|%cI", ref).decode().splitlines()]
        answer = json.dumps([{"sha": sha, "parents": [{"sha": p} for p in parents.split()], "commit": {"committer": {"date": date}}}
                             for sha, parents, date in rows[(page - 1) * 50:page * 50]]).encode()
    else:
        assert rest.startswith("git/trees/"), rest
        rows = [row.split("\t") for row in git("ls-tree", "-r", rest[len("git/trees/"):]).decode().splitlines()]
        answer = json.dumps({"tree": [dict(zip(("mode", "type", "sha"), meta.split()), path=path) for meta, path in rows], "truncated": False}).encode()
    return contextlib.closing(io.BytesIO(answer))
sys.exit(module.main(args, opener=opener))
'''


@unittest.skipUnless(os.name == "posix", "the stand-ins are POSIX programs")
class ReviewerListCompleteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake, self.bin, self.tmpdir, self.root = (os.path.join(self.tmp, n) for n in ("fake", "bin", "tmpdir", "ailab"))
        for d in (self.fake, self.bin, self.tmpdir, self.root):
            os.mkdir(d)
        for name in ("kubectl", "curl"):
            self.write(self.bin, name, FAKE)
            os.chmod(os.path.join(self.bin, name), 0o755)
        self.env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE": self.fake,
                    "TMPDIR": self.tmpdir, "KUBECONFIG": os.path.join(self.tmp, "none"), "HTTPS_PROXY": "http://127.0.0.1:9",
                    "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                    **{f"GIT_{who}_{what}": "test" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        for name in ("token", "dsh", "mode", "calls", "sql", "bodies", "afterwards", "held", "slow"):
            self.write(self.fake, name, "")
        self.write(self.fake, "rule", json.dumps(RULE))
        self.write(self.fake, "tests", "success")
        self.write(self.tmp, "driver.py", DRIVER)
        # chifor/reviewer-coord: a start, and then what the first part wrote (FIRST_PART names that commit)
        self.coord = os.path.join(self.fake, "policy.git")
        subprocess.run(["git", "init", "-q", "--bare", self.coord], check=True, env=self.env)
        self.commit(b"the reviewers' notes\n", "README.md")
        before = first.compact(first.policy())
        edit = first.tool_for(before, self.commit(before))
        self.write(self.root, "scripts/reviewer-policy-edit.py", edit)
        self.old = (json.dumps(FIRST, indent=2) + "\n").encode()
        self.start = self.commit(self.old)
        # cchifor/ailab: the list that is live, then five more paths on main, and the reviewed list with its files by a merge
        for name in ("gitea-owner-op.sh", "reviewer-list-complete.py", "relay_agent_final_cut.py", "relay_agent_merge_rule.py",
                     *(f"owner-ops/reviewer-list-{kind}.ops" for kind in ("branch", "pull", "merge"))):
            with open(os.path.join(REPO, "scripts", name), encoding="utf-8") as f:
                code = f.read()
            if name == "reviewer-list-complete.py":
                code, n = re.subn(r'^FIRST_PART = "[0-9a-f]{40}"$', f'FIRST_PART = "{self.start}"', code, flags=re.M)
                self.assertEqual(n, 1, "FIRST_PART")
            self.write(self.root, f"scripts/{name}", code)
        self.write(self.root, "scripts/owner-ops/required-contexts-ailab.txt", "one check\n")
        self.list([".gitea/workflows/", *SEVEN])
        self.ailab("init", "-q", "-b", "main")
        self.before = self.save()
        self.listed = [".gitea/workflows/", *FIVE, *SEVEN]
        self.list(self.listed)
        self.five = [path + "key.yaml" if path.endswith("/") else path for path in FIVE]
        for path in self.five:
            self.write(self.root, path, "5")
        self.save()
        self.ailab("checkout", "-q", "-b", "work")
        self.list([*self.listed, "one.py"])
        self.write(self.root, "one.py", "2")
        self.save()
        self.list([*self.listed, "one.py", "new/"])
        self.write(self.root, "new/a/b.yaml", "1")
        self.save()
        self.ailab("checkout", "-q", "main")
        self.ailab("merge", "-q", "--no-ff", "-m", "the reviewed cut", "work")
        self.cut = self.ailab("rev-parse", "HEAD").decode().strip()

    # -- the two repositories --------------------------------------------------------------------------------
    @staticmethod
    def write(directory, name, text):
        path = os.path.join(directory, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def list(self, paths):
        self.write(self.root, "ansible/roles/pr_reviewer/defaults/main.yml", "pr_reviewer_owner_approval_paths_by_repo:\n"
                   "  cchifor/ailab:\n" + "".join(f"    - {path}\n" for path in paths))

    def ailab(self, *args):
        return subprocess.run(["git", "-C", self.root, *args], stdout=subprocess.PIPE, check=True, env=self.env).stdout

    def save(self):
        self.ailab("add", "--all")
        self.ailab("commit", "-qm", "x")
        return self.ailab("rev-parse", "HEAD").decode().strip()

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", self.coord, *args], input=data, stdout=subprocess.PIPE, check=True, env=self.env).stdout

    def rows(self, commit):
        return {row.split("\t")[1]: row.split("\t")[0] for row in self.git("ls-tree", commit).decode().splitlines()}

    def made(self, files, onto, *more):
        """A commit on the commits ONTO and MORE: the tree of ONTO with FILES {name: bytes or None}. No reference to it."""
        tree = self.rows(onto) if onto else {}
        for name, raw in files.items():
            tree.pop(name, None)
            if raw is not None:
                tree[name] = "100644 blob " + self.git("hash-object", "-w", "--no-filters", "--stdin", data=raw).decode().strip()
        tree = self.git("mktree", data="".join(f"{meta}\t{name}\n" for name, meta in tree.items()).encode()).decode().strip()
        return self.git("commit-tree", tree, *(x for p in (onto, *more) if p for x in ("-p", p)), "-m", "x").decode().strip()

    def commit(self, raw, name="policy.json"):
        """One more commit on main of chifor/reviewer-coord."""
        commit = self.made({name: raw}, self.main() if self.git("for-each-ref", "refs/heads/main") else None)
        self.git("update-ref", "refs/heads/main", commit)
        return commit

    def main(self):
        return self.git("rev-parse", "refs/heads/main").decode().strip()

    def blob(self, commit, name="policy.json"):
        return self.git("rev-parse", f"{commit}:{name}").decode().strip()

    def file(self, name, commit="refs/heads/main"):
        return self.git("cat-file", "blob", f"{commit}:{name}")

    def references(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)").decode().split("\n")[:-1]

    # -- the tool --------------------------------------------------------------------------------------------
    def set(self, name, text):
        self.write(self.fake, name, text)

    def read(self, name):
        with open(os.path.join(self.fake, name), encoding="utf-8") as f:
            return f.read()

    def posts(self):
        return [call for call in self.read("calls").splitlines() if call.startswith("POST")]

    def run_program(self, program, *args, code=0, token=TOKEN):
        for name in ("kubectl", "curl"):  # never the real ones, whatever PATH says
            self.assertEqual(shutil.which(name, path=self.env["PATH"]), os.path.join(self.bin, name))
        for name in ("calls", "bodies", "looks"):
            self.set(name, "")
        r = subprocess.run([sys.executable, os.path.join(self.tmp, "driver.py"), self.root, self.fake, program, *args],
                           capture_output=True, text=True, env=self.env, input=token + "\n", timeout=120)
        said = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, said)
        self.assertEqual(os.listdir(self.tmpdir), [], "the private request is gone")
        self.assertNotIn(TOKEN, said)
        first.assert_no_minted(self, r.stdout, r.stderr)
        return said

    def ids(self, **other):
        ids = {"main": self.start, "policy": self.blob(self.start), "cut": self.cut, **other}
        return [f"--{name}={value}" for name, value in ids.items() if value]

    def tool(self, command, *more, code=0, token=TOKEN, **ids):
        return self.run_program("reviewer-list-complete.py", command, *self.ids(**ids), *more, code=code, token=token)

    @staticmethod
    def ready(out):
        return re.search(r"(?m)^[0-9a-f]{40}$", out)[0]

    def open(self, **ids):
        return self.ready(self.tool("open", "--execute", **ids))

    def branch(self, commit):
        """The name of the branch that `open` made for COMMIT: main and the record are in it."""
        return f"refs/heads/list-complete-{self.git('rev-parse', commit + '^').decode()[:12]}-{self.blob(commit, RECORD)[:12]}"

    def pull(self, number, **changes):
        self.set(f"pull-{number}", json.dumps({**json.loads(self.read(f"pull-{number}")), **changes}))

    def undo(self, command, *more, main, code=0, head=None, token=TOKEN):
        return self.tool(command, *more, code=code, token=token, main=main, policy=self.blob(main), cut=None, head=head)

    def nothing_happened(self, references):
        self.assertEqual((self.read("calls"), self.references()), ("", references), "no call, and no owner token either")

    # -- the way there and back ------------------------------------------------------------------------------
    WANTED = [".gitea/workflows/", *SEVEN, *FIVE[:3], "new/", "one.py", *FIVE[3:]]

    def test_a_dry_run_shows_the_difference_and_every_call_and_sends_nothing(self):
        there = self.references()
        out = self.tool("open", token=TOKEN)
        self.assertEqual([line for line in out.splitlines() if re.match(r"[-+] owner|[-+] [a-z_]+:", line)],
                         [f'+ owner_approval_paths_by_repo > cchifor/ailab: "{path}"' for path in self.WANTED[8:]])
        self.assertIn("the new list and the reviewed one: the same, 15 reviewed paths", out)
        self.assertRegex(out, rf"\+ {RECORD}: \d+ bytes, sha256 [0-9a-f]{{64}}, blob [0-9a-f]{{40}}, 7 files\n")
        self.assertIn(f"below the 7 paths that the list begins to protect: {', '.join(self.WANTED[8:])}\n", out)
        self.assertIn(f"1. POST {COORD}/contents ", out)
        self.assertIn(f"1. POST {COORD}/pulls ", out)
        self.assertIn("Nothing was sent", out)
        self.nothing_happened(there)
        head = self.open()
        there = self.references()
        out = self.tool("merge", head=head)
        self.assertIn(f"1. POST {COORD}/pulls/1/merge ", out)
        self.assertIn(f'"head_commit_id": "{head}"', out)
        self.nothing_happened(there)

    def test_the_whole_way_there_and_back(self):
        out = self.tool("open", "--execute")
        head = self.ready(out)
        self.assertEqual(self.posts(), [f"POST {COORD}/contents", f"POST {COORD}/pulls"])
        self.assertIn(f"{self.branch(head)} {head}", self.references())
        self.assertEqual(self.main(), self.start, "main waits for the merge")
        self.assertIn(f"refs/pull/1/head {head}", self.references())
        self.assertIn("READY: pull request 1", self.tool("open", "--execute"))
        self.assertEqual(self.posts(), [], "a second time opens nothing")

        out = self.tool("merge", "--execute", head=head)
        done = self.main()
        self.assertEqual(json.loads(self.read("bodies")), {"Do": "merge", "head_commit_id": head, "delete_branch_after_merge": False})
        self.assertEqual(self.git("rev-parse", f"{done}^@").decode().split(), [self.start, head], "a merge commit")
        self.assertIn(f"main is now commit {done}", out)
        policy = json.loads(self.file("policy.json"))
        self.assertEqual(policy, {**FIRST, "owner_approval_paths_by_repo": {
            "cchifor/ailab": self.WANTED, "cchifor/other": ["mise.toml"]}})
        self.assertEqual(list(policy), list(FIRST), "the order of the keys stays")
        old, new = self.rows(self.start), self.rows(done)
        self.assertEqual({name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}, {"policy.json", RECORD})
        by_hand = subprocess.run([sys.executable, os.path.join(self.root, "scripts/relay_agent_final_cut.py"), "make", self.cut, self.before],
                                 capture_output=True, check=True, env=self.env).stdout
        self.assertEqual(self.file(RECORD), by_hand, "`make` with a commit whose list is the live one")
        record = json.loads(self.file(RECORD))
        live = json.loads(self.old)["owner_approval_paths_by_repo"]["cchifor/ailab"]
        self.assertEqual(record["entries"], sorted(set(self.WANTED) - set(live)), "every path that the list begins to protect")
        self.assertEqual(sorted(record["files"]), sorted([*self.five, "new/a/b.yaml", "one.py"]))
        jq = subprocess.run(["jq", "-cS", "."], input=self.file("policy.json"), capture_output=True, check=True).stdout
        self.assertIn(hashlib.sha256(jq).hexdigest(), out)
        # What the bootstrap asks before the first token: the act has a date, and nothing stands against it.
        self.assertIn("the owner's act of ", self.run_program("relay_agent_final_cut.py", "compare"))
        self.assertIn("nothing to do", self.tool("merge", "--execute", head=head))
        self.assertEqual((self.posts(), self.main()), ([], done))

        self.undo("undo-open", main=done)
        self.assertEqual((self.posts(), self.main()), ([], done))
        self.assertIn("held no forge token", self.undo("undo-open", "--execute", main=done, code=2, token=""))
        self.assertEqual(self.posts(), [])
        head = self.ready(self.undo("undo-open", "--execute", main=done))
        self.pull(2, state="closed")
        self.assertIn("no open pull request", self.undo("undo-merge", "--execute", main=done, head=head, code=2))
        self.assertEqual((self.posts(), self.main()), ([], done))
        self.assertIn("READY: pull request 3", self.undo("undo-open", "--execute", main=done))
        self.undo("undo-merge", "--execute", main=done, head=head)
        back = self.main()
        self.assertEqual(self.git("rev-parse", f"{back}^@").decode().split(), [done, head], "a merge commit: nothing is pushed over")
        self.assertEqual((self.rows(back), self.file("policy.json")), (self.rows(self.start), self.old), "the exact bytes from before")
        self.assertIn("nothing to do", self.undo("undo-merge", "--execute", main=done, head=head))
        self.assertEqual((self.posts(), self.main()), ([], back))
        self.run_program("relay_agent_final_cut.py", "compare", code=2)
        # And there again, from where main is now.
        head = self.open(main=back)
        self.tool("merge", "--execute", main=back, head=head)
        self.assertIn("the owner's act of ", self.run_program("relay_agent_final_cut.py", "compare"))

    # -- what it refuses -------------------------------------------------------------------------------------
    def test_every_id_is_required_and_is_what_it_is_given_as(self):
        there, blob = self.references(), self.blob(self.start)
        older = self.git("rev-parse", f"{self.start}^").decode().strip()
        for ids, why in (({"main": None}, "--main"), ({"policy": None}, "--policy"), ({"cut": None}, "--cut"), ({"list-before": self.before}, "--list-before"),
                         ({"main": self.start[:12]}, "full 40"), ({"policy": blob[:12]}, "full 40"), ({"main": "main"}, "full 40"),
                         ({"policy": self.start}, "is not the blob"),   # a commit id as the blob
                         ({"main": blob}, "kubectl exec failed"),       # a blob id as the commit
                         ({"policy": self.blob(older)}, "is not the blob"), ({"main": older}, "is not the blob"),
                         ({"main": older, "policy": self.blob(older)}, "is not the one that reviewer-policy-edit.py wrote")):
            with self.subTest(ids):
                self.assertIn(why, self.tool("open", "--execute", code=2, **ids))
                self.nothing_happened(there)
        head = self.open()
        there = self.references()
        for ids, why in (({}, "--head"), ({"head": head[:12]}, "full 40"), ({"head": self.start}, "its head moved")):
            with self.subTest(ids):
                self.assertIn(why, self.tool("merge", "--execute", code=2, **ids))
                self.nothing_happened(there)

    def test_main_that_has_moved_is_refused(self):
        head = self.open()
        self.commit(b"x", "other.txt")
        there = self.references()
        for command, ids in (("open", {}), ("merge", {"head": head})):
            self.assertIn("no longer", self.tool(command, "--execute", code=2, **ids))
            self.nothing_happened(there)
        # The same policy in a newer commit is another start too.
        self.assertIn("does not stand on", self.tool("merge", "--execute", code=2, main=self.main(), head=self.rename(head)))
        self.assertEqual(self.posts(), [])

    def rename(self, head):
        """HEAD gets the branch name that belongs to the main of now."""
        self.git("update-ref", self.branch(head).replace(self.start[:12], self.main()[:12]), head)
        return head

    def test_main_that_moves_during_the_comparison_is_refused(self):
        self.set("next", self.made({"other.txt": b"x"}, self.start))
        self.set("mode", "main moves during the comparison")
        for command, ids in (("open", {}), ("merge", {"head": None})):
            if command == "merge":
                self.git("update-ref", "refs/heads/main", self.start)
                self.set("mode", "")
                ids = {"head": self.open()}
                self.set("mode", "main moves during the comparison")
            self.assertIn("no longer", self.tool(command, "--execute", code=2, **ids))
            self.assertEqual((self.posts(), self.main()), ([], self.read("next")))
        self.git("update-ref", "refs/heads/main", self.start)
        self.set("mode", "main moves while the pull request is read")
        self.assertIn("no longer", self.tool("merge", "--execute", code=2, **ids))
        self.assertEqual((self.posts(), self.main()), ([], self.read("next")))

    def test_a_target_that_changes_right_before_the_merge_is_seen(self):
        head = self.open()
        self.set("mode", "the target changes")
        self.assertIn("no open pull request", self.tool("merge", "--execute", code=2, head=head))
        self.assertEqual((self.posts(), self.main(), self.read("looks")), ([], self.start, "xx"))

    def test_a_merge_that_went_elsewhere_names_the_branch(self):
        head = self.open()
        self.set("mode", "the merge goes elsewhere")
        out = self.tool("merge", "--execute", code=4, head=head)
        self.assertIn("NOT MERGED: main is as it was", out)
        self.assertIn("pull request 1 is merged, and its target is the branch release. Look at that branch first.", out)
        self.assertEqual(self.main(), self.start)

    def test_no_answer_about_the_pull_request_after_a_call(self):
        for how in ("half an answer", "a list"):
            with self.subTest("open", how=how):
                self.begin_again()
                self.set("afterwards", how)
                out = self.tool("open", "--execute", code=4)
                self.assertIn("NOT KNOWN what is there now", out)
                self.assertNotIn("Traceback", out)
        self.set("afterwards", "")
        head = self.open()
        self.assertEqual(self.posts(), [], "both calls were done")
        self.set("mode", "lost before merge")
        for how in ("no answer", "half an answer", "a list"):
            with self.subTest(how):
                self.set("afterwards", how)
                out = self.tool("merge", "--execute", code=4, head=head)
                self.assertIn("NOT MERGED: main is as it was", out)
                self.assertIn("pull request 1 could not be read", out)
                self.assertNotRegex(out, "NOT KNOWN|Traceback")

    def test_a_pull_request_that_is_closed_or_goes_elsewhere_does_not_count(self):
        head = self.open()
        for number, change in ((1, {"state": "closed"}), (2, {"base": {"ref": "release"}}), (3, {"head": {"ref": "another"}})):
            with self.subTest(change):
                self.pull(number, **change)
                there = self.references()
                self.assertIn("no open pull request", self.tool("merge", "--execute", code=2, head=head))
                self.assertEqual((self.posts(), self.references()), ([], there))
                self.assertIn(f"READY: pull request {number + 1}", self.tool("open", "--execute"))
                self.assertEqual(self.posts(), [f"POST {COORD}/pulls"], "only the pull request is new")
        # A newer one that goes elsewhere does not stand in for the right one.
        self.git("update-ref", "refs/pull/5/head", head)
        self.set("pull-5", json.dumps({**json.loads(self.read("pull-4")), "base": {"ref": "release"}}))
        self.tool("merge", "--execute", head=head)
        self.assertEqual(self.posts(), [f"POST {COORD}/pulls/4/merge"])

    def test_another_cut_has_a_pull_request_of_its_own(self):
        first_head = self.open()
        self.write(self.root, "one.py", "changed, and reviewed again")
        self.save()
        self.ailab("reset", "-q", "--hard", self.made_merge())
        self.assertIn("changed: one.py", self.tool("merge", "--execute", code=2, head=first_head))
        cut = self.ailab("rev-parse", "HEAD").decode().strip()
        out = self.tool("open", "--execute", cut=cut)
        self.assertIn("READY: pull request 2", out)
        head = self.ready(out)
        self.assertNotEqual(self.branch(head), self.branch(first_head))
        self.assertLessEqual({f"{self.branch(first_head)} {first_head}", f"{self.branch(head)} {head}"}, set(self.references()))
        self.assertIn("its head moved", self.tool("merge", "--execute", code=2, cut=cut, head=first_head))
        self.tool("merge", "--execute", cut=cut, head=head)
        self.assertEqual(self.posts(), [f"POST {COORD}/pulls/2/merge"])
        self.assertEqual(json.loads(self.file(RECORD))["commit"], cut)

    def test_a_token_that_does_not_read_the_pull_requests_is_refused_before_the_first_call(self):
        self.set("mode", "a token for ailab only")
        there = self.references()
        self.assertIn("404", self.tool("open", "--execute", code=2))
        self.assertEqual((self.posts(), self.references()), ([], there))

    def test_another_list_than_the_one_of_the_first_part_is_refused(self):
        for raw in (self.old + b" ", first.compact({**FIRST, "epoch": "another"})):
            main = self.commit(raw)
            there = self.references()
            self.assertIn("is not the one that reviewer-policy-edit.py wrote",
                          self.tool("open", "--execute", code=2, main=main, policy=self.blob(main)))
            self.nothing_happened(there)

    def test_another_head_and_a_third_file_are_refused(self):
        head = self.open()
        branch = self.branch(head)
        files = {name: self.file(name, head) for name in ("policy.json", RECORD)}
        for title, files, why in (("a third file", {**files, "third.txt": b"x"}, "third.txt"),
                                  ("another record", {**files, RECORD: b"{}"}, RECORD),
                                  ("one file only", {"policy.json": files["policy.json"]}, RECORD),
                                  ("another list", {**files, "policy.json": files["policy.json"] + b"\n"}, "policy.json")):
            with self.subTest(title):
                moved = self.made(files, self.start)
                for name in (branch, "refs/pull/1/head"):
                    self.git("update-ref", name, moved)
                there = self.references()
                self.assertIn("its head moved", self.tool("merge", "--execute", code=2, head=head))
                self.assertIn(f"is not the reviewed change: {why}", self.tool("merge", "--execute", code=2, head=moved))
                self.assertIn(f"is not the reviewed change: {why}", self.tool("open", "--execute", code=2))
                self.nothing_happened(there)

    def test_nothing_is_sent_while_the_comparison_names_anything(self):
        head = self.open()
        self.git("update-ref", "-d", "refs/pull/1/head")
        self.git("update-ref", "refs/pull/2/head", head)
        self.set("pull-2", self.read("pull-1"))
        there, branch = self.references(), self.branch(head)

        def both(why, token=TOKEN):
            for command, ids in (("open", {}), ("merge", {"head": head})):
                if command == "open":
                    self.git("update-ref", "-d", branch)
                self.assertIn(why, self.tool(command, "--execute", code=2, token=token, **ids))
                self.assertEqual(self.posts(), [])
                self.git("update-ref", branch, head)
            self.assertEqual(self.references(), there)
        both("held no forge token", token="")
        self.set("rule", json.dumps({**RULE, "enable_merge_whitelist": False}))
        both("no merge whitelist")
        self.set("rule", json.dumps(RULE))
        self.set("tests", "pending")
        both("are not green")
        self.set("tests", "success")
        self.write(self.root, "one.py", "changed since")
        self.save()
        both("changed: one.py")

    def test_a_cut_that_is_not_on_the_line_of_main_is_refused(self):
        # The comparison looks for the commit of --cut on main's own line on the forge. The tip of the merged branch has the same list
        # and the same files as main, but main was never at it. The other one was never merged.
        self.ailab("checkout", "-q", "-b", "not-merged")
        self.list([*self.listed, "one.py", "new/", "newer.py"])
        self.write(self.root, "newer.py", "3")
        cuts = {"on a branch that was merged": self.ailab("rev-parse", "work").decode().strip(), "never merged": self.save()}
        self.ailab("checkout", "-q", "main")
        self.assertEqual(self.ailab("diff", "--name-only", "work", "main"), b"")

        def refused(command, there, **ids):
            out = self.tool(command, "--execute", code=2, **ids)
            self.assertRegex(out, r"refused, nothing was sent: Problem: the commit that is looked for is not on main of cchifor/ailab\b")
            self.nothing_happened(there)
        there = self.references()
        for title, cut in cuts.items():
            with self.subTest(title, command="open"):
                refused("open", there, cut=cut)
        # `merge` with the cut that `open` had, when main of the forge does not have it on its line any more.
        head = self.open()
        there = self.references()
        for title, commit in (("on a branch that was merged", self.merged_into_another_line()), ("never merged", self.before)):
            with self.subTest(title, command="merge"):
                self.ailab("update-ref", "refs/heads/main", commit)
                refused("merge", there, head=head)

    def merged_into_another_line(self):
        """A merge commit with the tree of the cut. The cut is its second parent, and so not on main's own line."""
        return self.ailab("commit-tree", f"{self.cut}^{{tree}}", "-p", self.before, "-p", self.cut, "-m", "x").decode().strip()

    def test_a_path_that_only_the_live_list_has_is_named_and_stays(self):
        self.list([path for path in self.listed if path != ".gitea/workflows/"] + ["one.py", "new/"])
        self.save()
        self.ailab("update-ref", "refs/heads/main", self.made_merge())
        out = self.tool("open", cut=self.ailab("rev-parse", "HEAD").decode().strip())
        self.assertIn("NOT THE SAME, only the live list has ['.gitea/workflows/'], and they stay", out)
        self.assertNotRegex(out, r"(?m)^- owner")

    def made_merge(self):
        """The newest state of cchifor/ailab, with green tests, as a merge commit."""
        return self.ailab("commit-tree", "HEAD^{tree}", "-p", self.cut, "-p", "HEAD", "-m", "x").decode().strip()

    def test_a_list_of_this_checkout_that_is_longer_than_the_reviewed_one_is_refused(self):
        self.list([*self.listed, "one.py", "new/", "newer.py"])
        self.assertIn("newer.py", self.tool("open", "--execute", code=2))
        self.assertEqual(self.posts(), [])

    def module(self):
        spec = importlib.util.spec_from_file_location("reviewer_list_complete", os.path.join(REPO, "scripts", "reviewer-list-complete.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_only_the_list_of_one_repository_may_differ(self):
        tool = self.module()
        good = json.loads(tool.completed(self.old, ["new/"]))
        tool.only_the_list(self.old, json.dumps(good))
        for change, why in (({"epoch": "another"}, "epoch"), ({"v": 3}, "v"), ({"unattended_authors": ["x"]}, "unattended_authors"), ({"surplus": 1}, "surplus"),
                            ({"owner_approval_paths_by_repo": {**good["owner_approval_paths_by_repo"], "cchifor/other": []}}, "cchifor/other")):
            with self.subTest(change), self.assertRaisesRegex(tool.edit.Refused, why):
                tool.only_the_list(self.old, json.dumps({**good, **change}))
        with self.assertRaisesRegex(tool.edit.Refused, "nothing"):
            tool.only_the_list(self.old, self.old)

    def test_the_undo_takes_back_this_act_and_no_other_commit(self):
        head = self.open()
        self.tool("merge", "--execute", head=head)
        done = self.main()
        files = {name: self.file(name) for name in ("policy.json", RECORD)}
        other = json.dumps({**json.loads(files["policy.json"]), "epoch": "another"}).encode()
        for title, commit, why in (
                ("no merge", self.start, "is no merge commit"),
                ("a third file", self.made({**files, "third.txt": b"x"}, self.start, head), "third.txt"),
                ("another epoch", self.made({**files, "policy.json": other}, self.start, head), "epoch"),
                ("after another list", self.made(files, self.made({"policy.json": self.old + b" "}, self.start), head), "is not the one")):
            with self.subTest(title):
                self.git("update-ref", "refs/heads/main", commit)
                there = self.references()
                self.assertIn(why, self.undo("undo-open", "--execute", main=commit, code=2))
                self.nothing_happened(there)
        self.git("update-ref", "refs/heads/main", done)
        self.commit(b"x", "other.txt")
        self.assertIn("no longer", self.undo("undo-open", "--execute", main=done, code=2))
        self.assertEqual(self.posts(), [])

    # -- what goes wrong on the way --------------------------------------------------------------------------
    def test_a_lost_answer_is_settled_by_the_same_command(self):
        head = None
        for kind in ("branch", "pull", "merge"):
            for when in ("before", "after"):
                with self.subTest(f"{when} {kind}"):
                    args = ("merge", "--execute") if kind == "merge" else ("open", "--execute")
                    ids = {"head": head} if kind == "merge" else {}
                    self.set("mode", f"lost {when} {kind}")
                    self.tool(*args, code=4 if when == "before" else 0, **ids)
                    self.set("mode", "")
                    self.tool(*args, **ids)
                    self.assertEqual([call.split("/")[4] for call in self.posts()], {  # only what is not there yet
                        "before branch": ["contents", "pulls"], "before pull": ["pulls"], "before merge": ["pulls"]}.get(f"{when} {kind}", []))
                    self.assertEqual(len([name for name in self.references() if name.startswith("refs/pull/")]), 1)
                    head = self.git("rev-parse", "refs/pull/1/head").decode().strip()
                    if kind == "merge":
                        self.assertEqual(self.git("rev-parse", "refs/heads/main^@").decode().split(), [self.start, head])
                    if kind != "merge" and (when, kind) != ("after", "pull"):  # from the beginning
                        self.git("update-ref", "-d", "refs/pull/1/head")
                        self.git("update-ref", "-d", self.branch(head))
                    if when == "before" and kind == "merge":
                        self.git("update-ref", "refs/heads/main", self.start)
                        self.pull(1, state="open", merged=False)

    def test_a_head_that_moves_during_the_merge_is_not_merged(self):
        head = self.open()
        self.set("mode", "head moves")
        out = self.tool("merge", "--execute", code=4, head=head)
        self.assertIn("head out of date", out)
        self.assertIn("NOT MERGED", out)
        self.assertIn("pull request 1 is open, and its target is the branch main.\n", out)
        self.assertEqual(self.main(), self.start)

    def test_a_merge_that_is_not_the_reviewed_one_is_no_success(self):
        head = self.open()
        for mode in ("main moves", "squash", "a third file", "another record"):
            with self.subTest(mode):
                self.set("mode", mode)
                self.assertIn("MAIN IS NOT AS REVIEWED", self.tool("merge", "--execute", code=4, head=head))
                self.git("update-ref", "refs/heads/main", self.start)
                self.pull(1, state="open", merged=False)

    def test_no_read_back_is_no_success(self):
        head = self.open()
        self.set("mode", "no read-back")
        out = self.tool("merge", "--execute", code=4, head=head)
        self.assertIn("NOT KNOWN", out)
        self.assertNotIn("nothing was sent", out)
        self.set("mode", "")
        self.assertIn("nothing to do", self.tool("merge", "--execute", head=head))

    def test_an_owner_token_that_may_be_alive_is_never_a_success(self):
        self.set("mode", "token stays")
        self.set("sql", "'owner-op-x'")
        self.assertIn("REVOCATION NOT CONFIRMED", self.tool("open", "--execute", code=5))
        self.assertEqual(self.posts(), [f"POST {COORD}/contents"], "no second token after it")
        self.set("mode", "")
        head = self.open()
        self.set("mode", "token stays")
        self.tool("merge", "--execute", code=5, head=head)
        self.assertNotEqual(self.main(), self.start)

    # -- a stop: Ctrl-C in a terminal goes to the whole group, `docker stop` and Ctrl-C at `docker run` only to the tool ----
    WAYS = (([signal.SIGINT], os.killpg), ([signal.SIGTERM], os.kill)) if os.name == "posix" else ()

    def stop_at(self, place, way, command="open", code=4, **ids):
        """Run the tool with --execute, and stop it while PLACE is under way. The output of the whole run."""
        signals, send = way
        for name in ("calls", "bodies", "looks", "held"):
            self.set(name, "")
        self.set("mode", f"hold {place}")
        p = subprocess.Popen([sys.executable, os.path.join(self.tmp, "driver.py"), self.root, self.fake, "reviewer-list-complete.py",
                              command, *self.ids(**ids), "--execute"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, env=self.env, start_new_session=True)
        p.stdin.write(TOKEN + "\n")
        p.stdin.flush()
        for _ in range(600):
            if self.read("held"):
                break
            time.sleep(0.05)
        for s in signals:
            send(p.pid, s)
            time.sleep(0.05)
        out, _ = p.communicate(timeout=60)
        self.set("mode", "")
        self.assertEqual(p.returncode, code, out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn(TOKEN, out)
        self.assertEqual((self.read("token"), os.listdir(self.tmpdir)), ("", []), "no owner token and no file is left")
        return out

    def begin_again(self):
        """Neither a pull request nor its branch, and main where it was."""
        self.git("update-ref", "refs/heads/main", self.start)
        for row in self.references():
            if not row.startswith("refs/heads/main "):
                self.git("update-ref", "-d", row.split()[0])

    def test_a_stop_before_the_first_call_sends_nothing(self):
        # Process 1 of a container is not stopped by a signal that it has no handler for: so each of the three has one.
        head = self.open()
        there = self.references()
        for command, ids in (("open", {}), ("merge", {"head": head})):
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with self.subTest(command, signal=s.name):
                    out = self.stop_at("first read", ([s], os.kill), command, 2, **ids)
                    self.assertEqual(out, f"stopped ({s.name}), nothing was sent\n")
                    self.nothing_happened(there)

    def test_a_stop_in_the_first_call_or_after_it_sends_no_second_one(self):
        impatient = ([signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGINT], os.killpg)
        for place in ("mint", "branch", "between"):
            for way in (*self.WAYS, impatient):
                with self.subTest(place, signals=way[0], send=way[1].__name__):
                    self.begin_again()
                    out, name = self.stop_at(place, way), way[0][0].name
                    made = [row.split()[0].removeprefix("refs/heads/") for row in self.references() if not row.startswith("refs/heads/main ")]
                    self.assertEqual((self.posts(), len(made)), ([], 0) if place == "mint" else ([f"POST {COORD}/contents"], 1))
                    if place == "between":
                        self.assertIn(f"NOT KNOWN what is there now: {name}\n", out)
                    else:
                        self.assertIn(f"{name}: the run is stopping", out)
                        self.assertIn(f"STOPPED ({name}). {'The branch ' if made else 'NO BRANCH. '}", out)
                    if made:  # by name, with the way on and the way back
                        self.assertRegex(out, f"The branch {made[0]} of chifor/reviewer-coord (is|may be) there.*the same command again.*delete it")
                    self.tool("open", "--execute")
                    self.assertEqual(self.posts(), [f"POST {COORD}/{what}" for what in (["pulls"] if made else ["contents", "pulls"])])

    def test_a_stop_during_the_last_call_says_what_is_there(self):
        for way in self.WAYS:
            with self.subTest(way[1].__name__):
                self.begin_again()
                late = f"{way[0][0].name} came too late: the call had begun."
                out = self.stop_at("pull", way, code=0)
                self.assertIn(late, out)
                out = self.stop_at("merge", way, "merge", 0, head=self.ready(out))
                self.assertIn("MERGED.", out)
                self.assertIn(late, out)

    def test_a_script_that_does_not_end_after_a_stop_may_leave_the_owner_token(self):
        with open(os.path.join(self.root, "scripts/reviewer-policy-edit.py"), encoding="utf-8") as f:
            code, bounds = re.subn(r"(?m)^STOP_BOUND = \d+ ", "STOP_BOUND = 1 ", f.read())
        self.assertEqual(bounds, 1)
        self.write(self.root, "scripts/reviewer-policy-edit.py", code)
        self.write(self.root, "scripts/gitea-owner-op.sh", "trap '' TERM\necho '[1Z] owner token owner-op-x-1 minted (scopes y)'\n"
                   'echo x >"$FAKE/held"\nfor i in 1 2 3 4 5 6; do sleep 1; done\n')
        out = self.stop_at("nothing", self.WAYS[1], code=5)
        self.assertIn("NOT KNOWN what is there now: gitea-owner-op.sh has not ended 1 seconds after SIGTERM", out)
        self.assertIn("The owner token may still exist: its name is owner-op-x-1. Delete it", out)

    def test_a_stop_during_the_last_words_never_says_that_nothing_was_sent(self):
        # In this process, with a real signal: at the first word of the report of an error, or when the work has ended well.
        class Report(io.StringIO):
            stops = 0

            def write(self, text):
                if self.stops:  # before the text is kept: a stop that is not ignored here loses it
                    self.stops -= 1
                    os.kill(os.getpid(), signal.SIGTERM)
                return super().write(text)

        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, s, signal.getsignal(s))
        why = "the read after the call failed, and the token owner-op-x may still exist"
        for place in ("report", "end"):
            for code, wanted in ((0, 4), (5, 5)):
                with self.subTest(place, code=code):
                    tool, report = self.module(), Report()
                    work = tool.work

                    def open_it(git, act, send, allowed, read):
                        send.runs.append(tool.edit.Run())
                        send.runs[-1].began, send.runs[-1].code = True, code
                        tool.edit.need(place == "end", why)
                        return send.code

                    def work_and_a_signal(*args):
                        done = work(*args)
                        os.kill(os.getpid(), signal.SIGTERM)
                        return done

                    tool.open_it, tool.the_act, tool.edit.forge_git = open_it, lambda git, args: mock.Mock(branch="b"), lambda: None
                    if place == "end":
                        tool.work = work_and_a_signal
                    else:
                        report.stops = 1
                    with contextlib.redirect_stderr(report):
                        ended = tool.main(["open", *self.ids(), "--execute"], io.StringIO(TOKEN + "\n"))
                    self.assertEqual(ended, wanted, report.getvalue())
                    self.assertNotIn("nothing was sent", report.getvalue())
                    said = f"{why}\nRun the same command again: it reads first.\nThe branch b " if place == "report" else "SIGTERM\nRun the same"
                    self.assertIn(f"NOT KNOWN what is there now: {said}", report.getvalue(), "whole, whatever comes meanwhile")

    # -- the files -------------------------------------------------------------------------------------------
    def test_the_operations_say_whose_yes_they_need_and_hold_no_request(self):
        for kind in ("branch", "pull", "merge"):
            with open(os.path.join(REPO, "scripts", "owner-ops", f"reviewer-list-{kind}.ops"), encoding="utf-8") as f:
                text = f.read()
            self.assertIn("# NOT BEFORE THE OWNER'S YES.\n", text)
            self.assertEqual(len([line for line in text.splitlines() if not line.startswith("#")]), 1, "one call")
            self.assertFalse(os.path.exists(os.path.join(REPO, "scripts", "owner-ops", f"reviewer-list-{kind}.json")))
        self.assertIn("NOT BEFORE THE OWNER'S YES", self.module().__doc__)


class TheMintedTokenCheckTest(unittest.TestCase):
    """first.assert_no_minted, the check of run_program here and of run_tool there: no run prints the owner token the fake
    mints. A run's output also holds the ids of the fixture's commits and blobs, which change with every run, because the
    commits carry the time of the run. CI run 223369 went red on one while the tool printed no token: the check was a bare
    substring, and the blob id held c0ffee."""

    BLOB = "df6f7aa6e57c0ffee26a7943088ccdbfa8ffc170"  # relay-agent-final-cut.json in CI run 223369, job 1170616

    def test_the_fakes_mint_this_token(self):
        """FAKE here is first.FAKE with lines added (the module's FAKE = first.FAKE.replace(...)), so it mints the same
        MINTED: no copy of the token to keep in step."""
        self.assertTrue(FAKE.startswith(first.FAKE[:first.FAKE.index("MINTED = ")]), "derived from first.FAKE")
        for fake in (first.FAKE, FAKE):
            self.assertEqual(fake.count("MINTED = "), 1)
            self.assertIn(f"MINTED = {first.MINTED!r}  #", fake)
        self.assertRegex(first.MINTED, r"^c0ffee0{34}$")

    def test_an_id_that_holds_c0ffee_is_not_the_token(self):
        for said in (f"{RECORD} is blob {self.BLOB}\n", f"main {'1' * 20}c0ffee{'2' * 14}, policy 0c0ffee{'3' * 33}",
                     f"head c0ffee1{'4' * 33}", f"head c0ffeea{'5' * 33}"):
            with self.subTest(said=said):
                self.assertIn("c0ffee", said, "the old check, a bare substring, is red on this output")
                first.assert_no_minted(self, said)
                first.assert_no_minted(self, "", said)

    def test_the_token_or_its_start_is_found_wherever_it_stands(self):
        for said in (first.MINTED, f"{first.MINTED}\n", f"token {first.MINTED}", f"Authorization: token {first.MINTED[:12]}",
                     f'{{"sha1": "{first.MINTED}"}}', f"={first.MINTED[:6]}", f"minted {first.MINTED[:6]}...",
                     f"minted {first.MINTED[:7]}"):
            with self.subTest(said=said), self.assertRaises(AssertionError):
                first.assert_no_minted(self, "ok\n", said)

    def test_a_token_at_the_start_of_stderr_is_found_after_any_stdout(self):
        stdout, stderr = "the last id is 0123abcd", f"{first.MINTED} minted\n"  # stdout ends in hex, with no newline
        self.assertIsNone(first.MINTED_LEAK.search(stdout + stderr), "joined, the end of stdout hides it")
        with self.assertRaises(AssertionError):
            first.assert_no_minted(self, stdout, stderr)


class TheReviewedListTest(unittest.TestCase):
    """The list of this repository, which the tool copies."""

    @staticmethod
    def document(path):
        with open(os.path.join(REPO, path), encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_the_tool_and_every_file_that_builds_the_forges_settings_are_on_it(self):
        # From gitea.yaml up to the folder where Flux begins: each kustomization names the step below it.
        top = self.document("kubernetes/apps/clusters/ai/apps.yaml")["spec"]["path"].removeprefix("./")
        folder, below, builds = "kubernetes/apps/apps/gitea", "gitea.yaml", []
        while True:
            builds.append(f"{folder}/kustomization.yaml")
            self.assertIn(below, self.document(builds[-1])["resources"], builds[-1])
            if folder == top:
                break
            folder, below = os.path.split(folder)
        self.assertEqual(builds, ["kubernetes/apps/apps/gitea/kustomization.yaml", "kubernetes/apps/apps/kustomization.yaml"])
        read = "gitea-admin.sops.yaml"  # beside gitea.yaml, which reads it
        self.assertIn(read, self.document(builds[0])["resources"])
        listed = self.document(rule.gate.OWNER_ONLY)["pr_reviewer_owner_approval_paths_by_repo"][rule.gate.REPOSITORY]
        wanted = ["scripts/reviewer-list-complete.py", "scripts/tests/test_reviewer_list_complete.py", *builds,
                  f"{os.path.dirname(builds[0])}/{read}"]
        self.assertEqual([path for path in wanted if listed.count(path) != 1], [], "each is there, and once")


if __name__ == "__main__":
    unittest.main()
