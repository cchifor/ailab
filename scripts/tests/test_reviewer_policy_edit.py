"""scripts/reviewer-policy-edit.py: what it changes in the review bots' policy.json, and what it refuses.

The real file is private, so these tests bring a file of their own and tell the tool to start from that one. Only the
START that ships is tested against a wrong file.
"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOL = os.path.join(REPO, "scripts", "reviewer-policy-edit.py")
PUT_OPS = os.path.join(REPO, "scripts", "owner-ops", "reviewer-policy-put.ops")
ADR = os.path.join(REPO, "docs", "decisions", "0052-in-cluster-pull-applier.md")

SIX = ["kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
       "kubernetes/apps/clusters/ai/tofu-controller.yaml", "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
       "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py"]
SEVEN = [*SIX, "ansible/roles/pr_reviewer/"]


def policy(**changes):
    p = {"v": 2, "epoch": "00000000-0000-4000-8000-000000000000", "automerge": True, "merge_method": "merge",
         "merge_personas": ["claude", "codex"], "multipart_default": True, "multipart_strict_repos": ["cchifor/forge"],
         "merge_authors": ["chifor", "renovate-bot"],
         "merge_authors_by_repo": {"cchifor/dsh-team-conductor": ["dsh"], "cchifor/ailab": ["dsh"]},
         "owner_approval_paths_by_repo": {"cchifor/ailab": [".gitea/workflows/"], "cchifor/other": ["mise.toml"]},
         "unattended_authors": ["dsh"], "guarded_paths": [".gitea/workflows/"], "pin_authors": []}
    p.update(changes)
    return p


class ReviewerPolicyEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        spec = importlib.util.spec_from_file_location("reviewer_policy_edit", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def live(self, content=None):
        """Write the live file (compact on purpose: not the layout the tool writes) and start from it."""
        raw = content if isinstance(content, bytes) else json.dumps(content or policy()).encode()
        path = os.path.join(self.tmp, "live.json")
        with open(path, "wb") as f:
            f.write(raw)
        self.tool.START = (len(raw), hashlib.sha256(raw).hexdigest()[:16])
        return path

    def run_tool(self, path, out, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = self.tool.main([path, os.path.join(self.tmp, out), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def read(self, *parts):
        with open(os.path.join(self.tmp, *parts), "rb") as f:
            return f.read()

    def build(self, path, out, *args):
        code, stdout, stderr = self.run_tool(path, out, *args)
        self.assertEqual(code, 0, stderr)
        return self.read(out, "policy.json"), json.loads(self.read(out, "reviewer-policy-put.json")), stdout

    def assert_refused(self, why, path, *args):
        code, stdout, stderr = self.run_tool(path, "refused", *args)
        self.assertEqual((code, stdout), (2, ""), stderr)
        self.assertIn(why, stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "refused")), "nothing is written")

    def blob(self, raw):
        return subprocess.run(["git", "hash-object", "--no-filters", "--stdin"], input=raw, capture_output=True,
                              check=True, cwd=self.tmp).stdout.decode().strip()

    def test_both_edits_change_the_four_places_and_nothing_else(self):
        path = self.live()
        new, body, stdout = self.build(path, "both", "dsh", "owner-paths")
        self.assertEqual(json.loads(new), policy(
            merge_authors_by_repo={}, unattended_authors=[],
            owner_approval_paths_by_repo={"cchifor/ailab": [".gitea/workflows/", *SEVEN], "cchifor/other": ["mise.toml"]}))
        self.assertEqual(list(json.loads(new)), list(policy()), "the order of the keys stays")
        # The request: the old blob id is what makes the forge refuse any other live file. No new branch, no force.
        self.assertEqual(set(body), {"branch", "sha", "content", "message"})
        self.assertEqual((body["branch"], body["sha"]), ("main", self.blob(self.read("live.json"))))
        self.assertEqual(base64.b64decode(body["content"], validate=True), new)
        with open(PUT_OPS, "rb") as f:
            self.assertEqual(self.read("both", "reviewer-policy-put.ops"), f.read())
        # The reader sees both ids of the new file, and the change itself without the noise of another layout.
        self.assertIn(self.blob(new), stdout)
        self.assertIn(hashlib.sha256(new).hexdigest(), stdout)
        changed = [l for l in stdout.splitlines() if re.match(r"[-+] ", l)]
        self.assertEqual(len([l for l in changed if '"dsh"' in l]), 3, stdout)
        self.assertEqual(len([l for l in changed if "tofu" in l]), 6, stdout)
        self.assertEqual(len([l for l in changed if "pr_reviewer/" in l]), 1, stdout)
        self.assertNotIn("epoch", "".join(changed))

    def test_dsh_first_and_the_paths_later_end_in_the_same_file(self):
        path = self.live()
        both, _, _ = self.build(path, "both", "dsh", "owner-paths")
        self.assertEqual(self.build(path, "turned", "owner-paths", "dsh")[0], both)
        first, _, _ = self.build(path, "first", "dsh")
        self.assertEqual(json.loads(first), policy(merge_authors_by_repo={}, unattended_authors=[]))
        # The second one starts from the same copy, but the forge takes it only when the first one is live.
        second, body, _ = self.build(path, "second", "owner-paths", "--after", "dsh")
        self.assertEqual(second, both)
        self.assertEqual(body["sha"], self.blob(first))

    def test_a_path_that_is_there_already_stays_where_it_is_and_the_others_join(self):
        there = [SEVEN[-1], SEVEN[1], ".gitea/workflows/"]
        path = self.live(policy(owner_approval_paths_by_repo={"cchifor/ailab": there}))
        new, _, stdout = self.build(path, "out", "owner-paths")
        self.assertEqual(json.loads(new)["owner_approval_paths_by_repo"], {"cchifor/ailab": [
            *there, *(p for p in SEVEN if p not in there)]})
        added = [l for l in stdout.splitlines() if re.match(r"\+ ", l) and l.strip("+ ,\"") in SEVEN]
        self.assertEqual(len(added), 5, stdout)

    def test_the_way_back_is_ready_before_the_change_is_sent(self):
        path = self.live()
        new, body, _ = self.build(path, "out", "dsh")
        undo = json.loads(self.read("out", "undo", "reviewer-policy-put.json"))
        self.assertEqual((undo["branch"], undo["sha"]), ("main", self.blob(new)))
        self.assertEqual(base64.b64decode(undo["content"], validate=True), self.read("live.json"), "the former bytes")
        self.assertNotEqual(undo["message"], body["message"])
        self.assertEqual(self.read("out", "undo", "reviewer-policy-put.ops"), self.read("out", "reviewer-policy-put.ops"))

    def test_it_prints_the_digest_that_the_readers_report(self):
        self.assertIsNotNone(shutil.which("jq"), "this test needs jq")
        path = self.live(policy(epoch="caf\u00e9-\U0001f511"))
        new, _, stdout = self.build(path, "out", "dsh")
        for raw in (self.read("live.json"), new):
            jq = subprocess.run(["jq", "-cS", "."], input=raw, capture_output=True, check=True).stdout
            self.assertIn(hashlib.sha256(jq).hexdigest(), stdout)

    def test_it_refuses_every_other_file(self):
        path = self.live()
        with open(path, "ab") as f:
            f.write(b" ")
        self.assert_refused("is not the file", path, "dsh")
        # With the START that ships, from the command line.
        r = subprocess.run([sys.executable, TOOL, path, os.path.join(self.tmp, "cli"), "dsh"], capture_output=True,
                           text=True)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("is not the file", r.stderr)

    def test_it_refuses_a_file_in_which_the_edit_is_not_the_one_that_was_decided(self):
        ailab, own = {"cchifor/ailab": ["dsh"]}, {"cchifor/dsh-team-conductor": ["dsh"]}
        for why, name, changes in (
                ("merge_authors_by_repo", "dsh", {"merge_authors_by_repo": ailab}),
                ("merge_authors_by_repo", "dsh", {"merge_authors_by_repo": {**own, "cchifor/ailab": ["dsh", "chifor"]}}),
                ("unattended_authors", "dsh", {"unattended_authors": ["dsh", "renovate-bot"]}),
                ("merge_authors", "dsh", {"merge_authors": ["chifor", "DSH"]}),
                ("merge_authors_by_repo", "dsh", {"merge_authors_by_repo": {**own, **ailab, "cchifor/other": ["dsh"]}}),
                ("there already", "owner-paths", {"owner_approval_paths_by_repo": {"cchifor/ailab": SEVEN}})):
            with self.subTest(changes):
                self.assert_refused(why, self.live(policy(**changes)), name)
        missing = policy()
        del missing["unattended_authors"]
        self.assert_refused("unattended_authors", self.live(missing), "dsh")
        twice = json.dumps(policy())[:-1].encode() + b', "epoch": "another"}'
        self.assert_refused("twice", self.live(twice), "dsh")

    def test_it_refuses_an_edit_that_touches_anything_else(self):
        edit, keys, text = self.tool.EDITS["dsh"]
        for key, value in (("epoch", "another"), ("v", 3), ("automerge", False), ("surplus", [])):
            with self.subTest(key):
                self.tool.EDITS["dsh"] = (lambda p, k=key, v=value: (edit(p), p.update({k: v})), keys, text)
                self.assert_refused(key, self.live(), "dsh")

    def test_it_refuses_a_wrong_command(self):
        path = self.live()
        self.assert_refused("twice", path, "dsh", "dsh")
        self.assert_refused("twice", path, "dsh", "--after", "dsh")
        os.mkdir(os.path.join(self.tmp, "there"))
        self.assertEqual(self.run_tool(path, "there", "dsh")[0], 2)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "there")), [])
        # The policy is private: never into the working tree.
        inside = os.path.join(REPO, "scripts", "owner-ops", "out")
        code, _, stderr = self.run_tool(path, inside, "dsh")
        self.assertEqual(code, 2)
        self.assertIn("outside", stderr)
        self.assertFalse(os.path.exists(inside))

    def test_the_paths_are_the_ones_of_the_decision(self):
        with open(ADR, encoding="utf-8") as f:
            block = re.search(r"```json\n(\s+\"kubernetes/apps/tofu-controller/\".*?)```", f.read(), re.S).group(1)
        self.assertEqual(json.loads(f"[{block}]"), SIX)
        self.assertEqual(self.tool.OWNER_PATHS, SEVEN)


if __name__ == "__main__":
    unittest.main()
