#!/usr/bin/env python3
"""The gate before the first Proxmox token: what the merge rule of main has to be (scripts/relay_agent_merge_rule.py).

Offline: the forge is a stand-in. That the bootstrap asks this before it creates a token is held by
scripts/tests/test-relay-agent-owner-bootstrap.sh, section 4b."""
import contextlib
import http.client
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_final_cut as final_cut  # noqa: E402
import relay_agent_merge_rule as gate  # noqa: E402

READ_CONTEXTS = gate.required_contexts
TOKEN = "CANARYforgeTOKEN0123456789abcdef0123456789"
RULE = {"required_approvals": 1, "enable_merge_whitelist": True, "merge_whitelist_teams": [],
        "merge_whitelist_usernames": ["reviewer-claude", "reviewer-codex", "chifor"], "enable_approvals_whitelist": True,
        "approvals_whitelist_teams": [], "approvals_whitelist_username": ["reviewer-codex", "chifor", "reviewer-claude"], "enable_status_check": True,
        "status_check_contexts": ["one check", "* (pull_request)"], "enable_push": False, "enable_force_push": False,
        "enable_bypass_allowlist": False, "protected_file_patterns": ""}
GONE = object()  # a field that is not in the answer
ACCOUNT = """# dsh has no rights in the cluster.
apiVersion: v1
kind: ServiceAccount
metadata:
  name: dsh-k8s-admin
  namespace: dsh
"""
BOUND = ACCOUNT + """---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: dsh-k8s-admin
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  # a comment
  name: view
subjects:
  - kind: ServiceAccount
    name: dsh-k8s-admin
    namespace: dsh
"""
LIST = (ROOT / gate.OWNER_ONLY).read_text(encoding="utf-8")
POLICY = {"epoch": 1, "owner_approval_paths_by_repo": {"cchifor/ailab": gate.our_paths()}}


class Forge:
    def __init__(self, answer=RULE, status=200, policy=POLICY, policy_status=200, dsh=ACCOUNT, dsh_status=200, seen=LIST, seen_status=200):
        self.answers = {gate.RULE_URL: (answer, status), gate.POLICY_URL: (policy, policy_status), gate.DSH_URL: (dsh, dsh_status),
                        gate.SEEN_URL: (seen, seen_status)}
        self.answer, self.requests = answer, []

    def __call__(self, request, timeout):
        self.requests.append((request.get_method(), request.full_url, dict(request.headers)))
        answer, status = self.answers[request.full_url]
        body = io.BytesIO((answer if isinstance(answer, str) else json.dumps(answer)).encode())
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "no", {}, body)
        return contextlib.closing(body)


class Wire(io.BytesIO):
    """What a connection brings; `taken` is how far it was read when it was closed."""
    taken = None

    def close(self):
        if not self.closed:
            self.taken = self.tell()
        super().close()


class MergeRule(unittest.TestCase):
    contexts = ["* (pull_request)", "one check"]

    def setUp(self):
        patched = mock.patch.object(gate, "required_contexts", lambda: self.contexts)
        patched.start()
        self.addCleanup(patched.stop)

    def ask(self, verb, forge=None, token=TOKEN):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gate.main([verb], io.StringIO(token + "\n"), forge)
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_the_owners_rule_is_enough_and_nothing_is_written(self):
        """The decision of 2026-12-26: only the owner and the two review bots merge, and only with green tests. And only the
        approvals of these three count."""
        forge = Forge()
        code, out, err = self.ask("read", forge)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("main: enable_status_check = true\n", out)
        self.assertIn("main: approvals_whitelist_teams = []\n", out)
        self.assertEqual([request[:2] for request in forge.requests],
                         [("GET", gate.RULE_URL), ("GET", gate.POLICY_URL), ("GET", gate.DSH_URL)])
        self.assertEqual({headers["Authorization"] for _, _, headers in forge.requests}, {"token " + TOKEN})
        for more in ({"enable_push": True, "enable_push_whitelist": True, "push_whitelist_usernames": ["chifor"],
                      "push_whitelist_teams": None, "push_whitelist_deploy_keys": False},
                     {"approvals_whitelist_username": ["chifor", "reviewer-codex", "reviewer-claude"], "approvals_whitelist_teams": None}):
            self.assertEqual(self.ask("read", Forge({**RULE, **more}))[0], 0, more)

    def test_every_rule_that_lets_somebody_else_or_a_red_test_in_is_a_no(self):
        owner_pushes = {"enable_push": True, "enable_push_whitelist": True, "push_whitelist_usernames": ["chifor"],
                        "push_whitelist_teams": [], "push_whitelist_deploy_keys": False}
        for change, said in (
                ({"enable_merge_whitelist": False}, "no merge whitelist"),
                ({"merge_whitelist_usernames": RULE["merge_whitelist_usernames"] + ["workstation-bot"]}, "'workstation-bot'], and has to be exactly"),
                ({"merge_whitelist_usernames": ["chifor"]}, "is ['chifor'], and has to be exactly"),
                ({"merge_whitelist_usernames": None}, "is [], and has to be exactly"),
                ({"merge_whitelist_teams": ["Owners"]}, "team Owners"),
                ({"enable_approvals_whitelist": False}, "no approvals whitelist: the approval of every account that may write counts\n"),
                ({"enable_approvals_whitelist": None}, "no approvals whitelist"),
                ({"approvals_whitelist_username": ["reviewer-codex", "reviewer-claude"]}, "the approvals whitelist is ['reviewer-claude', "
                 "'reviewer-codex'], and has to be exactly ['chifor', 'reviewer-claude', 'reviewer-codex'] and no team\n"),
                ({"approvals_whitelist_username": RULE["approvals_whitelist_username"] + ["workstation-bot"]},
                 "the approvals whitelist is ['chifor', 'reviewer-claude', 'reviewer-codex', 'workstation-bot'], and has to be exactly"),
                ({"approvals_whitelist_username": None}, "the approvals whitelist is [], and has to be exactly"),
                ({"approvals_whitelist_teams": ["Owners"]},
                 "the approvals whitelist is ['chifor', 'reviewer-claude', 'reviewer-codex', 'team Owners'], and has to be exactly"),
                ({"enable_status_check": False}, "no status check is required"),
                ({"status_check_contexts": []}, "missing ['* (pull_request)', 'one check'], not in the file []"),
                ({"status_check_contexts": None}, "are not those of"),
                ({"status_check_contexts": ["one check", "other"]}, "missing ['* (pull_request)'], not in the file ['other']"),
                ({"enable_push": True, "enable_push_whitelist": False}, "may push to main"),
                ({"enable_push": None}, "may push to main"),
                ({**owner_pushes, "push_whitelist_usernames": ["chifor", "gitea_admin"]},
                 "besides chifor these may push to main without a pull request: gitea_admin\n"),
                ({**owner_pushes, "push_whitelist_teams": ["Owners"]}, "pull request: team Owners\n"),
                ({**owner_pushes, "push_whitelist_deploy_keys": True}, "every deploy key"),
                ({**owner_pushes, "enable_force_push": True}, "main may be pushed by force\n  the owner's act that closes it: in the rule of "
                 "main, enable_force_push = false, by the owner\n"),
                ({**owner_pushes, "enable_force_push": GONE}, "pushed by force"), ({"enable_force_push": True}, "pushed by force"),
                ({"enable_bypass_allowlist": True}, "may bypass"), ({"enable_bypass_allowlist": GONE}, "may bypass")):
            with self.subTest(change):
                code, _, err = self.ask("read", Forge({name: value for name, value in {**RULE, **change}.items() if value is not GONE}))
                self.assertEqual((code, err.count("NOT ENOUGH: ")), (1, 1), err)
                self.assertIn(said, err)
                self.assertEqual(err.count("the owner's act that closes it: "), 1, err)

    def test_the_number_of_approvals_is_the_one_of_the_runbook(self):
        """Without a required approval the list of who may approve proves nothing."""
        runbook = (ROOT / "docs/runbooks/relay-agent-bootstrap.md").read_text(encoding="utf-8")
        self.assertIn(f"At least {gate.APPROVALS} approval is required.", runbook)
        for number, code in ((0, 1), (None, 1), ("1", 1), (gate.APPROVALS, 0), (gate.APPROVALS + 1, 0)):
            with self.subTest(number):
                got, _, err = self.ask("read", Forge({**RULE, "required_approvals": number}))
                self.assertEqual((got, err.count("NOT ENOUGH: ")), (code, code), err)
                if code:
                    self.assertIn(f"requires {number or 0} approvals, and has to require at least 1\n", err)
                    self.assertIn("the owner's act that closes it: in the rule of main, required_approvals = 1\n", err)

    def test_the_refusal_of_a_list_says_what_the_owners_act_does_not_change(self):
        """The act sends no teams, and the forge drops an account without read access: to run it again would not help."""
        for kind, users in (("merge", "merge_whitelist_usernames"), ("approvals", "approvals_whitelist_username")):
            for change in ({f"{kind}_whitelist_teams": ["Owners"]}, {users: ["chifor", "reviewer-claude"]}):
                _, _, err = self.ask("read", Forge({**RULE, **change}))
                self.assertIn(f"It leaves a team where it is: {kind}_whitelist_teams = [] in the rule of main takes it out.", err)
                self.assertIn("an account that cannot read the repository", err)

    def test_what_cannot_be_read_is_a_no(self):
        for forge, token in ((Forge(status=403), TOKEN), (Forge(status=404), TOKEN), (Forge([]), TOKEN),
                             (Forge(policy_status=404), TOKEN), (Forge(policy=[]), TOKEN), (Forge(dsh_status=403), TOKEN), (Forge(dsh_status=500), TOKEN),
                             (Forge(), ""), (Forge(), "two words")):
            with self.subTest(forge.answers, token=token):
                self.assertEqual(self.ask("read", forge, token)[0], 2)
        self.assertEqual(self.ask("read", Forge({}))[0], 1, "a rule without its fields is an open one")

    def test_it_names_itself_and_says_when_the_public_address_refuses_it(self):
        """The forge's public address refuses Python's default client name: HTTP 403, and this one line is the whole answer. A 403 of the
        forge itself has another one, and nothing of that is repeated."""
        forge = Forge(dsh_status=404)
        self.assertEqual(self.ask("read", forge)[0], 0)
        self.assertEqual([headers["User-agent"] for _, _, headers in forge.requests], ["relay-agent-merge-rule/1"] * 4)
        for answer, said in (("error code: 1010", True), ("error code: 1010\n", True), ("error code: 1010 and more", False),
                             ("error code: 1020\n", False), ({"message": "error code: 1010"}, False), ("", False)):
            with self.subTest(answer):
                code, _, err = self.ask("read", Forge(answer, 403))
                self.assertEqual((code, f"the forge answered 403 for {gate.RULE_URL}" in err), (2, True), err)
                self.assertEqual(": error code: 1010, from the forge's public address and not from the forge\n" in err, said, err)
                self.assertEqual(("1010" in err, "1020" in err), (said, False), err)

    @staticmethod
    def sent(forge, url, form="length", part=None):
        """FORGE, each answer as http.client's own. The one for URL says its end by its `length`, in `chunks` or, with `neither`, not at
        all, and the connection ends after PART bytes of its body, None all of them. `taken` counts what was read of it."""
        def opener(request, timeout):
            with forge(request, timeout) as body:
                whole = body.read()
            how, came = (form, whole[:part]) if request.full_url == url else ("length", whole)
            head = {"length": b"Content-Length: %d\r\n" % len(whole), "chunks": b"Transfer-Encoding: chunked\r\n", "neither": b""}[how]
            if how == "chunks":  # each with its length before it, and one of length 0 at the end of a whole body
                size = max(len(ACCOUNT), len(whole) // 8)
                ends = [(at, min(at + size, len(whole))) for at in range(0, len(came), size)]
                came = (b"".join(b"%x\r\n" % (end - at) + came[at:end] + b"\r\n" * (len(came) >= end) for at, end in ends)
                        + b"0\r\n\r\n" * (len(came) == len(whole)))
            wire = Wire(b"HTTP/1.1 200 OK\r\n" + head + b"\r\n" + came)
            if request.full_url == url:
                opener.wire = wire
            response = http.client.HTTPResponse(mock.Mock(**{"makefile.return_value": wire}))
            response.begin()
            return response
        return opener

    def test_an_answer_that_breaks_off_is_a_no_and_not_a_trace(self):
        """Cut before its binding, or before its first byte, the file of dsh's rights reads like one without a right."""
        for form in ("length", "chunks"):
            for text, code in ((ACCOUNT, 0), ("", 0), (BOUND, 1)):
                self.assertEqual(self.ask("read", self.sent(Forge(dsh=text), gate.DSH_URL, form))[0], code, (form, text))
        for form, parts in (("length", (0, 10, len(ACCOUNT))), ("chunks", (0, 10, len(ACCOUNT))), ("neither", (0, 10, len(ACCOUNT), None))):
            for part in parts:
                self.assertEqual(gate.dsh_rights(BOUND[:part]) == [], part is not None)
                for url in (gate.DSH_URL, gate.RULE_URL, gate.POLICY_URL):
                    with self.subTest(url, form=form, part=part):
                        code, _, err = self.ask("read", self.sent(Forge(dsh=BOUND), url, form, part))
                        self.assertEqual((code, f"{url} could not be read: IncompleteRead" in err), (2, True), err)

    def test_an_answer_that_is_too_long_is_refused_and_not_cut(self):
        most = 4 * 1024 * 1024
        filled = ACCOUNT + "#" * (most - len(ACCOUNT))
        for form in ("length", "chunks"):
            with self.subTest(form):
                self.assertEqual(self.ask("read", self.sent(Forge(dsh=filled), gate.DSH_URL, form))[0], 0)
                for text in (filled + BOUND.removeprefix(ACCOUNT), filled + "#", filled * 3):
                    opener = self.sent(Forge(dsh=text), gate.DSH_URL, form)
                    code, _, err = self.ask("read", opener)
                    self.assertEqual((code, f"{gate.DSH_URL} is longer than {most} bytes" in err), (2, True), err)
                    self.assertLess(opener.wire.taken, most + 1024, "the rest stays where it is")

    def test_no_token_while_dsh_has_rights_in_the_cluster(self):
        """dsh loses its rights before the first token exists, all of them (the owner's decision of 2026-12-26)."""
        for role in ("cluster-admin", "admin", "edit", "view", '"cluster-admin"'):
            code, out, err = self.ask("read", Forge(dsh=BOUND.replace("name: view", f"name: {role}")))
            self.assertEqual((code, err.count("NOT ENOUGH: ")), (1, 1), err)
            for said in (gate.DSH, f"name: {role}", "the owner's act that closes it: ", "fix/dsh-no-cluster-rights", gate.LIVE):
                self.assertIn(said, err)
        code, out, err = self.ask("read", Forge())
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"NOT READ HERE: who administers the cluster NOW. From a machine that may list role bindings, and it only reads: {gate.LIVE}", out)

    def test_what_is_not_plainly_an_account_alone_is_a_right(self):
        flow = '{"kind": "ClusterRoleBinding", "roleRef": {"name": "edit"}}'
        for text, number in ((ACCOUNT, 0), ("", 0), ("---\n" + ACCOUNT + "--- # the end\n", 0), (ACCOUNT.replace("\n", "\r\n"), 0),
                             (ACCOUNT + "automountServiceAccountToken: false\n", 0),
                             (BOUND, 1), (BOUND.replace("\n", "\r\n"), 1), (BOUND.replace("ClusterRoleBinding", "RoleBinding"), 1),
                             (BOUND + BOUND.removeprefix(ACCOUNT), 2), (BOUND.replace("ClusterRoleBinding", "List"), 1),
                             (ACCOUNT + "---\nkind: ClusterRole\nrules: []\n", 1), (flow, 1), (ACCOUNT + "--- " + flow + "\n", 1),
                             (ACCOUNT + "...\n" + flow + "\n", 1), (ACCOUNT + "roleRef:\n  name: edit\n", 1)):
            with self.subTest(text[-200:]):
                self.assertEqual(len(gate.dsh_rights(text)), number, gate.dsh_rights(text))

    def test_a_file_that_is_gone_is_enough_only_when_the_same_token_reads_another_file_of_main(self):
        """When dsh is retired its file goes, and the forge answers 404: as it does for a right that is missing."""
        forge = Forge(dsh_status=404)
        code, out, err = self.ask("read", forge)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"main: {gate.DSH} is gone, and the same token reads {gate.OWNER_ONLY}", out)
        self.assertEqual([url for _, url, _ in forge.requests][-2:], [gate.DSH_URL, gate.SEEN_URL])
        self.assertEqual({headers["Authorization"] for _, _, headers in forge.requests}, {"token " + TOKEN})
        self.assertEqual(gate.DSH_URL.replace(gate.DSH, gate.OWNER_ONLY), gate.SEEN_URL, "one repository, one branch, one way to ask")
        for other in ({"seen_status": 404}, {"seen_status": 403}, {"seen": ""}, {"seen": "<html>sign in</html>"}):
            code, out, err = self.ask("read", Forge(dsh_status=404, **other))
            self.assertEqual((code, "is gone" in out), (2, False), (other, err))
        self.assertEqual(self.ask("read", Forge(policy_status=404))[0], 2, "no other file may be gone")

    def test_it_finds_in_the_committed_file_what_a_yaml_reader_finds(self):
        path = ROOT / gate.DSH
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        self.assertEqual(len(gate.dsh_rights(text)), len([doc for doc in yaml.safe_load_all(text) if doc and doc["kind"] != "ServiceAccount"]))

    def test_the_reviewers_live_list_has_to_hold_every_path_of_ours(self):
        paths = POLICY["owner_approval_paths_by_repo"]["cchifor/ailab"]
        for policy in ({}, {"owner_approval_paths_by_repo": {}}, {"owner_approval_paths_by_repo": {"cchifor/relay": paths}},
                       {"owner_approval_paths_by_repo": {"cchifor/ailab": paths[1:]}}):
            with self.subTest(str(policy)[:80]):
                code, _, err = self.ask("read", Forge(policy=policy))
                self.assertEqual(code, 1)
                self.assertIn(paths[0], err)
        self.assertEqual(gate.uncovered({"owner_approval_paths_by_repo": {"cchifor/ailab": ["scripts/", "a/b"]}},
                                        ["scripts/x.py", "a/b", "a/b/c", "scripts2/x"]), ["a/b/c", "scripts2/x"])

    def test_the_checks_are_those_of_the_reviewed_list_and_an_empty_list_is_a_no(self):
        self.contexts = []
        code, _, err = self.ask("read", Forge({**RULE, "status_check_contexts": []}))
        self.assertEqual(code, 1)
        self.assertIn("names no check", err)
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root, gate.CONTEXTS)
            path.parent.mkdir(parents=True)
            path.write_text("# a comment\none check\n\n* (pull_request)\n", encoding="utf-8")
            self.assertEqual(READ_CONTEXTS(root), ["* (pull_request)", "one check"])
        self.assertTrue((ROOT / gate.CONTEXTS).is_file())

    def test_the_paths_are_those_of_the_owner_only_list(self):
        paths = gate.our_paths()
        listed = yaml.safe_load((ROOT / gate.OWNER_ONLY).read_text(encoding="utf-8"))
        self.assertEqual(paths, sorted(set(listed["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"])))
        self.assertGreater(len(paths), 100)
        for path in ("scripts/relay_agent_merge_rule.py", "scripts/relay_agent_network_rows.py", "kubernetes/apps/relay-agent-iac/"):
            self.assertIn(path, paths)
        for path in paths:
            self.assertRegex(path, r"\A[A-Za-z0-9._/-]+\Z")
            # A workflow's pull request adds that key, and pull requests of their own the alerts of the source, of the stopped
            # controller and of a host's pull, and the files of NAMED_BEFORE; the entries of other work are theirs to check.
            if re.search("relay[-_]agent", path) and path not in (
                    "docs/keys/relay-agent-host-release.pub", "kubernetes/apps/infrastructure/monitoring/relay-agent-source-rules.yaml",
                    "kubernetes/apps/infrastructure/monitoring/relay-agent-controller-rules.yaml",
                    "kubernetes/apps/infrastructure/monitoring/relay-agent-host-pull-rules.yaml", *final_cut.NAMED_BEFORE):
                self.assertTrue((ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path)

    def test_no_file_says_that_the_forge_alone_keeps_the_job_token_from_merging(self):
        """A work account may merge with one approval; nobody has read that a rule of the forge refuses this one."""
        for rel in ("scripts/relay_agent_forge.py", ".gitea/workflows/relay-agent-plan-review.yaml",
                    ".gitea/workflows/relay-agent-pairing-review.yaml"):
            text = re.sub(r"\s*\n#? *", " ", (ROOT / rel).read_text(encoding="utf-8"))
            with self.subTest(rel):
                self.assertNotRegex(text, r"cannot(?: merge one)?: main is protected")
                self.assertIn("merge whitelist", text)


if __name__ == "__main__":
    unittest.main()
