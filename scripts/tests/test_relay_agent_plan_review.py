"""A waiting plan becomes a pull request (relay issue 1051): the pull request helper and the plan review.

    python3 -m unittest scripts.tests.test_relay_agent_plan_review -v

Offline. scripts/relay_agent_forge.py and scripts/relay_agent_plan_review.py work on a clone made here, push to a
bare repository made here, and talk to an object that stands for the forge's API. The report is a value, not a
server (scripts/tests/test_relay_agent_host_signer.py holds the server and its client). Held:
  * an approval is proposed only for the plan that waits, of the committed spec, at the committed pin, with its
    whole text, and for a network change only after the notice, with every host ready;
  * the pull request changes the two approval lines and nothing else, and shows the plan;
  * what no longer waits is closed, and every approval is closed when the report cannot be read;
  * the release key and the hosts' facts are proposed whether or not there is an approval report;
  * an approval pull request is born with the label the review bots never merge, or it is closed again;
  * the hosts' public facts become a pull request that holds them and the files generated from them, nothing else;
  * the VM image that the cluster built becomes one with the whole Relay release it was built from, and waits for the hub;
  * nothing merges, nothing outside relay-agent/ is pushed, and the token is printed nowhere.
"""
import base64
import copy
import datetime
import hashlib
import http.client
import importlib.util
import io
import itertools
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
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(pathlib.Path(__file__).parent), str(ROOT)]
import relay_agent_approval as approval  # noqa: E402
import relay_agent_forge as forge_api  # noqa: E402
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_plan_review as review  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_site as site  # noqa: E402
import relay_agent_forge_key as sample  # noqa: E402
import relay_agent_source as source  # noqa: E402
import relay_agent_unset as unset  # noqa: E402
from scripts.tests import relay_guest_release as made  # noqa: E402

GIT = shutil.which("git")
TOKEN = "CANARYforgeJOBtoken0123456789"  # made up
NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
PIN = "c" * 40
KEY = "-----BEGIN PUBLIC KEY-----\nQUJD\n-----END PUBLIC KEY-----\n"
POOL, TEMPLATE, SDN = "relay-agent-pool", "relay-agent-template", "relay-agent-sdn"
CA = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
FACTS = {"captured_at": "2026-01-02T11:00:00Z", "proxmox_ca_certificate": CA,
         "corosync_link_networks": ["192.0.2.0/25"], "migration_networks": ["192.0.2.0/25"]}
IMAGE = {"template_name": "relay-agent-vm-0123456789ab", "image_digest": "c" * 64, "relay_commit": "e" * 40}
HOST_RELEASE = "relay-agent-host-9"  # what IMAGE was built from
HUB_CA = yaml.safe_load((ROOT / site.INPUTS).read_text(encoding="utf-8"))["hub"]["ca_file"]


class FakeForge:
    """The calls of the forge's API the helpers make. `signs_with`: the public key it serves, None as while it signs nothing.
    `deaf`: it takes a pull request and drops its labels. `down`: calls that it answers with 502, each once. It serves fewer
    rows on a page than it is asked for, as a forge with a lower limit does. `refuse(method, path, body)`: whether it answers HTTP 500."""

    def __init__(self):
        self.pulls, self.statuses, self.comments, self.calls, self.clients = {}, [], [], [], set()
        self.labels, self.deaf, self.signs_with = [{"id": 3, "name": "other"}], False, None
        self.down, self.page_size, self.after = [], 30, lambda method, path: None
        self.refuse = lambda method, path, body: False

    def named(self, ids):
        return [row for row in self.labels if row["id"] in ids and not self.deaf]

    def open(self, request, timeout=None):
        method, path = request.get_method(), request.full_url.split("/repos/owner/name", 1)[1]
        body = json.loads(request.data) if request.data else None
        self.calls.append((method, path))
        self.clients.add(request.get_header("User-agent"))
        if request.get_header("Authorization") != f"token {TOKEN}":
            raise urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b"{}"))
        for start in self.down:
            if f"{method} {path}".startswith(start):
                self.down.remove(start)
                raise urllib.error.HTTPError(request.full_url, 502, "no", {}, io.BytesIO(b"{}"))

        def page(rows):
            number = int(path.rpartition("page=")[2])
            return rows[(number - 1) * self.page_size:number * self.page_size]

        if self.refuse(method, path, body):
            raise urllib.error.HTTPError(request.full_url, 500, "no", {}, io.BytesIO(b"{}"))
        answer, status = {}, 200
        if method == "GET" and path == "/signing-key.gpg" and self.signs_with is not None:
            answer = self.signs_with.encode()
        elif method == "GET" and path.startswith("/pulls?state=closed"):
            answer = [p for p in self.pulls.values() if p["state"] == "closed"]
        elif method == "GET" and path.startswith("/pulls?"):
            answer = page([p for p in self.pulls.values() if p["state"] == "open"])
        elif method == "GET" and path.startswith("/commits/"):
            answer = page([{**body, "status": body["state"]} for commit, body in self.statuses if commit == path.split("/")[2]])
        elif method == "POST" and path == "/pulls":
            number = len(self.pulls) + 1
            self.pulls[number] = {"number": number, "state": "open", "title": body["title"], "body": body["body"],
                                  "labels": self.named(body.get("labels") or []),
                                  "head": {"ref": body["head"], "repo_id": 1}, "base": {"ref": body["base"], "repo_id": 1}}
            answer, status = self.pulls[number], 201
        elif method == "GET" and path.startswith("/labels?"):
            answer = page(self.labels)
        elif method == "POST" and path == "/labels":
            answer, status = {"id": len(self.labels) + 3, "name": body["name"]}, 201
            self.labels.append(answer)
        elif method == "POST" and path.endswith("/labels"):
            pull = self.pulls[int(path.split("/")[2])]
            pull["labels"] = pull["labels"] + self.named(body["labels"])
            answer = pull["labels"]
        elif method == "PATCH" and path.startswith("/pulls/"):
            self.pulls[int(path.rsplit("/", 1)[1])].update(body)
        elif method == "POST" and path.startswith("/statuses/"):
            self.statuses.append((path.rsplit("/", 1)[1], body))
            status = 201
        elif method == "POST" and path.endswith("/comments"):
            self.comments.append(body["body"])
            status = 201
        else:
            raise urllib.error.HTTPError(request.full_url, 404, "no", {}, io.BytesIO(b"{}"))
        self.after(method, path)
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.read.return_value = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return response

    def open_branches(self):
        return sorted(p["head"]["ref"] for p in self.pulls.values() if p["state"] == "open")


#: What the forge does when it is asked to set a label on an open pull request, what the run says then, and how the stand-in does it.
NOT_LABELLED = (("refused", "not brought up to date: the forge answered HTTP 500 for POST /issues/1/labels",
                 {"refuse": lambda method, path, body: method == "POST" and path.endswith("/labels")}),
                ("yes, and not set", "without no-automerge: closed", {"deaf": True}))


class Pinned:
    """A Git that knows the made-up pin and one release."""

    def require_history(self):
        pass

    def pin(self, paths, committed):
        return PIN

    def ever(self, rel, line):
        return []  # the made-up history never closed the passphrase generation (test_relay_agent_site holds that rule)

    def tag_commit(self, tag):
        return "d" * 40


@unittest.skipUnless(GIT, "git is not installed")
class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.root, self.origin = self.dir / "clone", self.dir / "origin"
        self.forge = FakeForge()
        # The same start for every test, made once.
        if not Case.made:
            made = tempfile.TemporaryDirectory()
            unittest.addModuleCleanup(made.cleanup)
            unittest.addModuleCleanup(setattr, Case, "made", None)  # the tests of a second module begin anew
            self.begin()
            for part in ("clone", "origin"):
                shutil.copytree(self.dir / part, pathlib.Path(made.name) / part, symlinks=True)
            Case.made = made.name
            return
        for part in ("clone", "origin"):
            shutil.copytree(pathlib.Path(Case.made) / part, self.dir / part, symlinks=True)
        self.git("remote", "set-url", "origin", str(self.origin))

    made = None

    def begin(self):
        self.origin.mkdir()
        self.git("init", "-q", "--bare", "-b", "main", at=self.origin)
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", str(self.origin))
        shutil.copytree(ROOT / review.IAC, self.root / review.IAC)
        for rel in dict.fromkeys((*site.FLUX_UNITS, *site.SOURCES, *site.GENERATED, *runtime.SOURCES, *runtime.RENDERED, runtime.UNIT,
                                  runtime.APPLIER_UNIT, runtime.pairing.SWITCH, HUB_CA, review.guest_units.INPUTS)):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((ROOT / rel).read_bytes().replace(b"\r\n", b"\n"))
        unset.applier(self.root)
        unset.vm_site(self.root)
        self.reporters("false")
        self.set_facts(captured_at="", proxmox_ca_certificate="", corosync_link_networks=[], migration_networks=[],
                       image_release_tag="")
        self.may_generate("false")  # the owner's word that the state passphrases are recoverable
        values = self.root / site.SITE_VALUES
        text = values.read_text(encoding="utf-8")
        values.write_bytes(re.sub(r'(?m)^  plan_commit: ".*"$', f'  plan_commit: "{PIN}"', text).encode())
        site.render(self.root, Pinned())
        runtime.render(self.root)
        self.commit()

    def reporters(self, suspended, *units):
        """The units that make the approval report are switched on, or off."""
        for rel in units or review.REPORTERS:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            text, count = re.subn(r"(?m)^  suspend: (true|false)$", f"  suspend: {suspended}", (ROOT / rel).read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            (self.root / rel).write_bytes(text.encode())

    def may_generate(self, word):
        path = self.root / site.INPUTS
        text, count = re.subn(r"(?m)^  may_generate: (true|false)$", f"  may_generate: {word}", path.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        path.write_bytes(text.encode())

    def protection_on(self):
        """The template's protection, whatever this repository has now: the teardown takes it off for good."""
        path = self.root / site.INPUTS
        text, count = review.PROTECTION.subn(r"\1true", path.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        path.write_bytes(text.encode())

    def set_facts(self, **over):
        facts = {**host_facts.committed(ROOT), **over}
        (self.root / host_facts.FILE).write_bytes(host_facts.text(facts).encode())

    def git(self, *args, at=None):
        done = subprocess.run([GIT, "-C", str(at or self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "main")
        self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/main")

    def state(self, name, teardown=False):
        return approval.state(self.root / review.IAC, teardown)[name]

    def row(self, name, **over):
        state = self.state(name)
        return {"namespace": "ns", "name": name, "plan": state["plan_id"], "spec_sha256": state["sha256"], "current": True,
                "network_change": name == SDN, "text": "OpenTofu will perform:\n  + one thing", "text_missing": None,
                "earliest_apply": "2026-01-02T11:50:00Z" if name == SDN else None,
                "guard_ready_hosts": "3 of 3" if name == SDN else None, "refusal": None, **over}

    def report(self, *rows, clear=(), **over):
        return {"version": 1, "updated_at": "2026-01-02T11:58:00Z", "plans": list(rows), "guard_refusal": None,
                "approvals_to_clear": list(clear),
                "image": {"state": "none", "release": None, "applied_sequence": None}, **over}

    def run_main(self, report, key=None, facts=None, signatures=None):
        def fetch_json(path, where=None):
            if path != "/v1/approvals.json":
                answer = {"/v1/host-facts.json": facts, "/v1/signatures.json": signatures}[path]
                if answer is None:
                    raise review.report_api.Problem("not written yet")
                return copy.deepcopy(answer)
            if isinstance(report, Exception):
                raise report
            return copy.deepcopy(report)

        def fetch(path, where=None):
            if key is None:
                raise review.report_api.Problem("not written yet")
            return key.encode()

        out = io.StringIO()
        with mock.patch.object(review.report_api, "fetch_json", fetch_json), \
                mock.patch.object(review.report_api, "fetch", fetch), redirect_stdout(out), redirect_stderr(out):
            code = review.main(["--api", "https://forge.example/api/v1", "--repo", "owner/name"], io.StringIO(TOKEN + "\n"),
                               self.forge, self.root, NOW)
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertEqual(self.git("status", "--porcelain"), "", "the checkout is left as it was")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        return code, out.getvalue()


class PlanReview(Case):
    def test_a_waiting_plan_becomes_a_pull_request_that_shows_it_and_changes_three_lines(self):
        text = "a plan with ``` and ```` in it,\n\tand what a plan really holds: \u2500 \u2502 \u00e4 \u00a0 ~ \U0001f512"
        code, out = self.run_main(self.report(self.row(POOL, text=text)))
        self.assertEqual((code, self.forge.open_branches()), (0, ["relay-agent/approve-relay-agent-pool"]), out)
        (pull,) = self.forge.pulls.values()
        state = self.state(POOL)
        self.assertIn(f"`{state['plan_id']}`", pull["body"])
        self.assertIn(state["sha256"], pull["body"])
        self.assertIn("\n`````text\n" + text + "\n`````\n", pull["body"], "nothing in the text ends the block")
        head = self.git("rev-parse", "refs/heads/relay-agent/approve-relay-agent-pool", at=self.origin)
        self.assertEqual(self.git("diff", "--numstat", "main", head), f"3\t3\t{review.IAC}/vm/terraform-pool.yaml")
        self.assertEqual([row["name"] for row in pull["labels"]], [review.HOLD], "held from the first moment")
        self.assertEqual(self.git("log", "-1", "--format=%P", head), self.git("rev-parse", "main"))
        tree = self.dir / "approved"
        self.git("worktree", "add", "-q", "--detach", str(tree), head)
        self.assertEqual(approval.problems(tree / review.IAC), [])
        self.assertEqual(approval.state(tree / review.IAC)[POOL]["approve"], state["plan_id"])
        self.git("worktree", "remove", "--force", str(tree))
        self.assertEqual([(sha, row["state"], row["context"]) for sha, row in self.forge.statuses],
                         [(head, "success", forge_api.CHECK_CONTEXT)])
        # The same plan a quarter of an hour later: nothing is pushed and nobody is notified again.
        self.forge.calls.clear()
        self.run_main(self.report(self.row(POOL, text=text)))
        self.assertEqual({method for method, _ in self.forge.calls}, {"GET"})
        self.assertEqual(self.git("rev-parse", "refs/heads/relay-agent/approve-relay-agent-pool", at=self.origin), head)

    def test_nothing_is_proposed_for_a_plan_that_is_not_exactly_the_committed_one(self):
        for over, needle in (({"current": False}, "a new plan is on its way"), ({"plan": "plan-main-" + "a" * 10}, "committed pin"),
                             ({"spec_sha256": "0" * 64}, "another spec"), ({"spec_sha256": ""}, "another spec"),
                             ({"text": None, "text_missing": "readable_plan_too_long"}, "readable_plan_too_long"),
                             ({"text": "  "}, "cannot be shown"),
                             # With each of these a line can read differently from what the plan says.
                             ({"text": "one\n  - destroy\r  + create"}, "cannot be shown: control characters (U+000D in line 2)"),
                             ({"text": "- destroy\x1b[1A"}, "control characters (U+001B in line 1)"),
                             ({"text": "a\n\nb \u202e c"}, "control characters (U+202E in line 3)"),
                             ({"text": "a\u2066b"}, "U+2066"), ({"text": "de\u200bstroy"}, "U+200B"), ({"text": "a\u2028b"}, "U+2028"),
                             ({"text": "a\u2029b"}, "U+2029"), ({"text": "a\x85b"}, "U+0085"), ({"text": "a\ud800b"}, "U+D800")):
            with self.subTest(over=over):
                self.run_main(self.report(self.row(POOL)))
                self.assertEqual(len(self.forge.open_branches()), 1)
                code, out = self.run_main(self.report(self.row(POOL, **over)))
                self.assertEqual((code, self.forge.open_branches()), (0, []), "what is open is closed")
                self.assertIn(needle, out)
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/relay-agent/*"), "", "and its branch deleted")

    def test_no_plan_is_offered_while_a_state_passphrase_may_still_be_generated(self):
        self.may_generate("true")
        site.render(self.root, Pinned())
        self.commit()
        code, out = self.run_main(self.report(self.row(POOL)))
        self.assertEqual((code, self.forge.open_branches()), (0, []))
        self.assertIn("state_encryption.may_generate of site.yaml", out)

    def test_a_network_change_waits_for_its_notice_and_for_every_host(self):
        for over, whole in (({"earliest_apply": None}, {}), ({"earliest_apply": "2026-01-02T12:00:01Z"}, {}),
                            ({"refusal": "guard_not_ready"}, {}), ({}, {"guard_refusal": "guard_hosts_not_reporting"}),
                            ({"earliest_apply": None, "network_change": False}, {})):
            with self.subTest(over=over, whole=whole):
                self.assertEqual(self.run_main(self.report(self.row(SDN, **over), **whole))[0], 0)
                self.assertEqual(self.forge.open_branches(), [])
        self.run_main(self.report(self.row(SDN)))
        self.assertEqual(self.forge.open_branches(), ["relay-agent/approve-relay-agent-sdn"])
        self.assertIn("3 of 3", self.forge.pulls[1]["body"])

    def test_a_report_that_is_old_or_missing_closes_every_open_approval_and_fails(self):
        good = self.report(self.row(POOL))
        for bad in (review.report_api.Problem("down"), {**good, "updated_at": "2026-01-02T11:00:00Z"}, {}, {**good, "version": 2},
                    {**good, "updated_at": "2027-01-02T11:00:00Z"}, self.report({**self.row(POOL), "name": "stranger"})):
            self.run_main(good)
            self.assertEqual(len(self.forge.open_branches()), 1)
            code, _ = self.run_main(bad)
            self.assertEqual((code, self.forge.open_branches()), (1, []))

    def test_no_report_is_no_fault_while_a_unit_that_makes_it_is_suspended(self):
        """The runs before the cluster can report would all be red, and nobody would look at the one that counts."""
        gone, old = review.report_api.Problem("down"), self.report(updated_at="2026-01-02T11:00:00Z")
        for off in (*((unit,) for unit in review.REPORTERS), review.REPORTERS):
            for report in (gone, old, {}):
                with self.subTest(off=off, report=report):
                    self.reporters("false")
                    self.commit_if_changed()
                    self.run_main(self.report(self.row(POOL)))
                    self.reporters("true", *off)
                    self.commit_if_changed()
                    code, out = self.run_main(report, key=KEY)
                    self.assertEqual((code, self.forge.open_branches()), (0, [review.KEY_BRANCH]), out)
                    self.assertIn(f"while {' and '.join(off)} is suspended", out)
        # What is wrong for another reason stays red, whatever is suspended.
        self.assertEqual(self.run_main(self.report({**self.row(POOL), "name": "stranger"}))[0], 1)
        self.assertEqual(self.run_main(gone, key="no key")[0], 1)
        # And while an approval stands: only a report says that its plan was applied, and then its clearing is offered.
        self.approved(POOL)
        self.commit()
        for off in (*((unit,) for unit in review.REPORTERS), review.REPORTERS):
            for report in (gone, old, {}):
                with self.subTest(approved=POOL, off=off, report=report):
                    self.reporters("false")
                    self.reporters("true", *off)
                    self.commit_if_changed()
                    code, out = self.run_main(report)
                    self.assertEqual(code, 1, out)
                    self.assertNotIn("no plan can wait", out)
        # Also while a clearing of the same workspace is on offer, when that is for its other approval, the one of a destroy.
        self.approved(POOL, teardown=True)
        approval._rewrite_overlay(self.root / review.IAC, POOL, self.state(POOL)["plan_id"], "0" * 64)
        self.commit()
        code, out = self.run_main(gone)
        self.assertEqual(code, 1, out)
        self.assertNotIn("no plan can wait", out)
        self.assertIn(f"relay-agent/clear-{POOL}", self.forge.open_branches())
        self.merge(f"relay-agent/clear-{POOL}")
        self.assertEqual([bool(self.state(POOL, teardown)["approve"]) for teardown in (False, True)], [True, False])

    def commit_if_changed(self):
        if self.git("status", "--porcelain"):
            self.commit()

    def test_a_report_of_another_form_closes_every_open_approval_and_fails(self):
        """What is not understood is not known, and an approval of it may not stay mergeable."""
        good = self.report(self.row(POOL))
        for bad in ({key: value for key, value in good.items() if key != "guard_refusal"}, {**good, "plans": None},
                    {**good, "approvals_to_clear": 7}, {**good, "image": {"state": "none", "applied_sequence": []}}):
            with self.subTest(bad={key: value for key, value in bad.items() if value != good.get(key)}):
                self.run_main(good)
                self.assertEqual(len(self.forge.open_branches()), 1)
                code, out = self.run_main(bad)
                self.assertEqual((code, self.forge.open_branches()), (1, []), out)

    def moved_main(self, path, text):
        (self.root / path).write_bytes(text.encode())
        self.commit()

    def head_of(self, branch):
        return self.git("rev-parse", f"refs/heads/{branch}", at=self.origin)

    def test_an_approval_keeps_its_head_when_only_main_moved_and_loses_it_with_the_plan(self):
        """A check and a review belong to one commit, and main moves more often than the checks take."""
        branch = f"relay-agent/approve-{POOL}"
        self.run_main(self.report(self.row(POOL)))
        first = self.head_of(branch)
        self.moved_main("elsewhere", "another change")
        self.forge.calls.clear()
        self.run_main(self.report(self.row(POOL)))
        self.assertEqual(self.head_of(branch), first)
        self.assertEqual({method for method, _ in self.forge.calls}, {"GET"})
        self.git("merge", "-q", "--no-ff", "-m", "merge", first)  # what the kept head gives on the main of today
        self.assertEqual(approval.problems(self.root / review.IAC), [])
        self.assertEqual(self.state(POOL)["approve"], self.state(POOL)["plan_id"])
        self.git("reset", "-q", "--hard", "HEAD^1")
        # The same id, the same two lines, another text: what was read is not what would be applied.
        self.run_main(self.report(self.row(POOL, text="OpenTofu will perform:\n  - another thing")))
        second = self.head_of(branch)
        self.assertNotEqual(second, first)
        self.assertEqual(self.git("diff", "--name-only", "main", second), f"{review.IAC}/vm/terraform-pool.yaml")
        self.assertIn("another thing", self.forge.pulls[1]["body"])
        self.assertEqual(self.forge.open_branches(), [branch])

    def test_the_key_and_the_facts_are_proposed_without_an_approval_report(self):
        """The bootstrap of the hosts needs the key on main, and there is no plan, so no report, before the bootstrap."""
        missing = review.report_api.Problem("/v1/approvals.json could not be read from any node (HTTP 404)")
        for bad in (missing, {}, self.report(updated_at="2026-01-01T00:00:00Z")):
            with self.subTest(report=bad):
                self.forge = FakeForge()
                code, out = self.run_main(bad, key=KEY, facts=FACTS)
                self.assertEqual(self.forge.open_branches(), [review.FACTS_BRANCH, review.KEY_BRANCH], out)
                self.assertEqual([[row["name"] for row in pull["labels"]] for pull in self.forge.pulls.values()], [[review.HOLD]] * 2,
                                 "later steps trust both, so a person merges them")
                self.assertEqual(code, 1, "what waits for approval is still not known, and the run says so")
        # Both stay open and unchanged, and one that main has is closed, also while the report is missing.
        path = self.root / review.KEY_FILE
        path.parent.mkdir(parents=True)
        path.write_bytes(KEY.encode())
        self.commit()
        self.run_main(missing, key=KEY, facts=FACTS)
        self.assertEqual(self.forge.open_branches(), [review.FACTS_BRANCH])
        # A report server that is down says nothing, so nothing is closed either.
        self.run_main(missing)
        self.assertEqual(self.forge.open_branches(), [review.FACTS_BRANCH])

    def test_a_missing_report_closes_approvals_and_leaves_a_clearing_open(self):
        approval.set_approval(TEMPLATE, True, self.root / review.IAC)
        self.commit()
        self.run_main(self.report(self.row(POOL), clear=["relay-agent-vm/relay-agent-template"]))
        self.assertEqual(self.forge.open_branches(), [f"relay-agent/approve-{POOL}", f"relay-agent/clear-{TEMPLATE}"])
        self.run_main(review.report_api.Problem("down"), key=KEY)
        self.assertEqual(self.forge.open_branches(), [f"relay-agent/clear-{TEMPLATE}", review.KEY_BRANCH])

    def test_an_applied_approval_is_cleared_by_the_next_pull_request(self):
        approval.set_approval(POOL, True, self.root / review.IAC)
        self.commit()
        self.run_main(self.report())
        self.assertEqual(self.forge.open_branches(), [], "it is still being applied, or was never planned")
        code, _ = self.run_main(self.report(clear=["relay-agent-vm/relay-agent-pool"]))
        self.assertEqual((code, self.forge.open_branches()), (0, ["relay-agent/clear-relay-agent-pool"]))
        self.git("fetch", "-q", "origin")
        self.git("merge", "-q", "--ff-only", "origin/relay-agent/clear-relay-agent-pool")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual((self.state(POOL)["approve"], approval.problems(self.root / review.IAC)), ("", []))
        self.run_main(self.report(clear=["relay-agent-vm/relay-agent-pool"]))
        self.assertEqual(self.forge.open_branches(), [], "the cluster is a reconcile behind: nothing to clear in Git")

    def approved(self, *names, teardown=False):
        for name in names:
            approval.set_approval(name, True, self.root / review.IAC, teardown)

    def pin_moves(self, letter="e"):
        """The merge that moves plan_commit, as the render job proposes it."""
        path = self.root / site.SITE_VALUES
        text, count = re.subn(r'(?m)^  plan_commit: ".*"$', f'  plan_commit: "{letter * 40}"', path.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        path.write_bytes(text.encode())
        site.render(self.root, site.Behind(Pinned()))

    def a_site_value_of_the_pool_changes(self):
        path = self.root / site.INPUTS
        text, count = re.subn(r"(?m)^(test_vm:\n(?:(?:  .*)?\n)*?  enabled: )(true|false)$",
                              lambda m: m[1] + ("false" if m[2] == "true" else "true"), path.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        path.write_bytes(text.encode())
        site.render(self.root, Pinned())

    def merge(self, branch):
        self.git("fetch", "-q", "origin")
        self.git("merge", "-q", "--no-ff", "-m", "merge", f"origin/{branch}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")

    def passes_the_checks(self, branch):
        """What the test of the committed tree says of the pull request, which main requires (test_relay_agent_iac_manifests)."""
        self.git("fetch", "-q", "origin")
        with tempfile.TemporaryDirectory() as tmp:
            tree = pathlib.Path(tmp) / "tree"
            self.git("worktree", "add", "-q", "--detach", str(tree), f"origin/{branch}")
            found = approval.problems(tree / review.IAC)
            self.git("worktree", "remove", "--force", str(tree))
        return found

    def test_approvals_under_a_pin_that_moved_are_cleared_in_every_order(self):
        """The pin moved in a pull request that was merged after the approvals. Each of them is wrong now, and each keeps main,
        and with it every pull request, from passing. The live objects still carry the approvals."""
        start = self.git("rev-parse", "HEAD")
        for names in ((POOL,), (SDN, POOL), (SDN, TEMPLATE, POOL)):
            for order in itertools.permutations(names):
                for again in (True, False)[:1 + (order == names)]:  # whether the automation runs between two merges
                    with self.subTest(order=order, again=again):
                        self.git("reset", "-q", "--hard", start)
                        self.forge = FakeForge()
                        self.approved(*names)
                        self.pin_moves()
                        self.commit()
                        found = "\n".join(approval.problems(self.root / review.IAC))
                        self.assertEqual({name for name in approval.WORKSPACES if f"units: {name}: " in found}, set(names))
                        report = self.report(clear=[f"ns/{name}" for name in names])
                        code, out = self.run_main(report)
                        offered = [f"relay-agent/clear-{name}" for name in sorted(names)]
                        self.assertEqual((code, self.forge.open_branches()), (0, offered), out)
                        for branch in offered:
                            self.assertEqual(self.passes_the_checks(branch), [], branch)
                        for name in order:
                            branch = f"relay-agent/clear-{name}"
                            if again and branch not in self.forge.open_branches():
                                continue
                            self.merge(branch)
                            self.assertEqual(self.state(name)["approve"], "")
                            self.assertEqual(self.run_main(report)[0] if again else 0, 0)
                        self.assertEqual(approval.problems(self.root / review.IAC), [])
                        self.run_main(report)
                        self.assertEqual(self.forge.open_branches(), [], "the cluster is a reconcile behind")
                        # The plans of the new pin are offered as before the approvals, each with a number that is higher.
                        self.run_main(self.report(self.row(names[0])))
                        self.assertEqual(self.forge.open_branches(), [f"relay-agent/approve-{names[0]}"])
                        self.assertEqual(self.state(names[0])["serial"], "2")

    def test_an_approval_of_a_plan_that_was_made_again_under_the_same_id_is_cleared_while_it_waits(self):
        """A site value changed just before the approval was merged. The API server refuses the object, so it has no approval and its
        plan waits: the report has nothing to clear, and the plan that waits can still be the older one."""
        older = self.row(POOL)
        self.approved(POOL)
        self.a_site_value_of_the_pool_changes()
        self.commit()
        state = self.state(POOL)
        self.assertNotEqual(state["annotation"], state["sha256"])
        self.assertEqual((state["approve"], state["annotation"]), (older["plan"], older["spec_sha256"]), "it equals what waits")
        self.assertEqual(state["approve"], state["plan_id"])
        clear = f"relay-agent/clear-{POOL}"
        for rows in ([older], [self.row(POOL)], []):
            code, out = self.run_main(self.report(*rows))
            self.assertEqual((code, self.forge.open_branches()), (0, [clear]), out)
        (pull,) = self.forge.pulls.values()
        self.assertIn("changed under a standing approval", pull["body"])
        self.assertNotIn("the approved one was applied", pull["body"])
        self.assertEqual(self.passes_the_checks(clear), [])
        # A plan of another workspace is not offered beside it, and the run says so instead of failing.
        code, out = self.run_main(self.report(self.row(TEMPLATE)))
        self.assertEqual((code, self.forge.open_branches()), (0, [clear]), out)
        self.assertIn(f"{TEMPLATE}: a plan waits and is not proposed: main holds an approval that is not for what it has now", out)
        # Cleared, the plan that was made again is offered under the id it had, with its own hash and a higher number.
        self.merge(clear)
        self.assertEqual((self.state(POOL)["approve"], self.state(POOL)["serial"]), ("", "2"))
        self.run_main(self.report(older))
        self.assertEqual(self.forge.open_branches(), [], "not the older one")
        self.run_main(self.report(self.row(POOL)))
        self.assertEqual(self.forge.open_branches(), [f"relay-agent/approve-{POOL}"])
        self.merge(f"relay-agent/approve-{POOL}")
        state = self.state(POOL)
        self.assertEqual((state["approve"], state["annotation"], state["serial"]), (older["plan"], state["sha256"], "3"))
        self.assertNotEqual(state["annotation"], older["spec_sha256"])
        self.run_main(self.report(self.row(POOL)))
        self.assertEqual(self.forge.open_branches(), [], "it stands, and is for what main has: it is being applied")

    def test_a_clearing_says_of_an_approval_only_what_is_so(self):
        """An approval that fits, while the passphrases may be generated again: the cluster takes it, and no plan is offered after
        the clearing either."""
        self.approved(POOL)
        self.may_generate("true")
        site.render(self.root, Pinned())
        self.commit()
        clear = f"relay-agent/clear-{POOL}"
        code, out = self.run_main(self.report())
        self.assertEqual((code, self.forge.open_branches()), (0, [clear]), out)
        body = self.forge.pulls[1]["body"]
        self.assertIn("may still be generated", body)
        self.assertIn("as soon as nothing else holds it back", body)
        for text in ("is not for what main has now", "is offered for approval afterwards", "so Flux applies nothing"):
            self.assertNotIn(text, body)
        self.merge(clear)
        code, out = self.run_main(self.report(self.row(POOL)))
        self.assertEqual((code, self.forge.open_branches()), (0, []), out)
        self.assertIn("may still be generated", out)

    def test_a_clearing_is_offered_without_a_report_too(self):
        self.approved(SDN)
        self.pin_moves()
        self.commit()
        for report in (review.report_api.Problem("down"), {}, self.report(updated_at="2026-01-02T11:00:00Z")):
            self.assertEqual((self.run_main(report)[0], self.forge.open_branches()), (1, [f"relay-agent/clear-{SDN}"]))
        self.reporters("true")
        self.commit()
        self.assertEqual((self.run_main(report)[0], self.forge.open_branches()), (0, [f"relay-agent/clear-{SDN}"]))
        # A tree that cannot be read is no matter of the missing report, whatever is suspended.
        (self.root / review.IAC / "vm/kustomization.yaml").write_bytes(b"kind: Kustomization\nimages: []\n")
        self.commit()
        code, out = self.run_main(report)
        self.assertEqual(code, 1, out)
        self.assertIn("this tool does not render ['images']", out)

    def test_an_approval_that_flux_does_not_apply_is_cleared_too_when_it_no_longer_fits(self):
        """The pool's approval of its last apply stands in the unit, and one of its destroy in the overlay. Both hold the pin."""
        for unit in ("", "teardown/"):
            with self.subTest(live=unit or "unit"):
                self.git("reset", "-q", "--hard", self.git("rev-list", "--max-parents=0", "HEAD"))
                flux = self.root / review.FLUX["vm"]
                flux.write_bytes(flux.read_bytes().replace(f"path: ./{review.IAC}/vm\n".encode(), f"path: ./{review.IAC}/{unit}vm\n".encode()))
                self.approved(POOL)
                self.approved(POOL, teardown=True)
                self.pin_moves()
                self.commit()
                self.assertEqual(len(approval.problems(self.root / review.IAC)), 4, "the id and the spec, in both places")
                clear = f"relay-agent/clear-{POOL}"
                code, out = self.run_main(self.report())
                self.assertEqual((code, self.forge.open_branches()), (0, [clear]), out)
                self.merge(clear)
                self.assertEqual(approval.problems(self.root / review.IAC), [])
                self.assertEqual([self.state(POOL, teardown)["approve"] for teardown in (False, True)], ["", ""])
                self.run_main(self.report())

    def test_a_clearing_changes_the_lines_of_the_approvals_and_an_approval_needs_a_tree_without_a_problem(self):
        self.approved(SDN, POOL)
        self.pin_moves()
        self.commit()
        self.run_main(self.report())
        self.git("fetch", "-q", "origin")
        self.assertEqual(self.git("diff", "--numstat", "main", f"origin/relay-agent/clear-{SDN}").splitlines(),
                         [f"3\t3\t{review.IAC}/sdn/terraform-sdn.yaml", f"3\t3\t{review.IAC}/vm/terraform-pool.yaml"])
        action = {"verb": "approve", "name": TEMPLATE, "teardown": False}
        with self.assertRaisesRegex(review.Problem, "main itself breaks the approval rules"):
            review.edit(self.root, action)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_finished_approval_and_one_that_no_longer_fits_are_cleared_each_in_its_own_way(self):
        """The SDN's plan was applied, and its approval is for what main has. The pool's is not, and keeps every pull request from
        passing: so the SDN's clearing takes it along, and its own leaves the SDN's alone."""
        self.approved(SDN, POOL)
        self.a_site_value_of_the_pool_changes()
        self.commit()
        sdn, pool = f"relay-agent/clear-{SDN}", f"relay-agent/clear-{POOL}"
        report = self.report(clear=[f"ns/{SDN}"])
        code, out = self.run_main(report)
        self.assertEqual((code, self.forge.open_branches()), (0, [pool, sdn]), out)
        said = {pull["head"]["ref"]: pull["body"] for pull in self.forge.pulls.values()}
        for text in ("the approved one was applied", "changed under a standing approval", f"these approvals together: `{SDN}`, `{POOL}`"):
            self.assertIn(text, said[sdn])
        self.assertIn("This empties the approval and", said[pool])
        self.assertNotIn(SDN, said[pool])
        self.assertNotIn("was applied", said[pool])
        self.assertEqual([self.passes_the_checks(branch) for branch in (sdn, pool)], [[], []])
        self.merge(pool)
        self.assertEqual((self.state(SDN)["approve"], self.state(POOL)["approve"]), (self.state(SDN)["plan_id"], ""))
        self.run_main(report)
        self.assertEqual(self.forge.open_branches(), [sdn])
        self.git("fetch", "-q", "origin")
        self.assertEqual(self.git("diff", "--numstat", "main", f"origin/{sdn}"), f"3\t3\t{review.IAC}/sdn/terraform-sdn.yaml")

    def test_an_approval_of_which_one_line_is_missing_is_cleared_too(self):
        """A merge that no rule stopped, or a line that was typed: the other one of the two is all that has to go."""
        path, (start, plan, spec) = self.root / review.IAC / "vm/terraform-pool.yaml", (
            self.git("rev-parse", "HEAD"), self.state(POOL)["plan_id"], self.state(POOL)["sha256"])
        for line, value in ((approval.APPROVE_LINE, plan), (approval.ANNOTATION_LINE, spec)):
            with self.subTest(value=value):
                self.git("reset", "-q", "--hard", start)
                self.forge = FakeForge()
                approval._rewrite(path, line, value, "line")
                self.commit()
                clear = f"relay-agent/clear-{POOL}"
                code, out = self.run_main(self.report(self.row(POOL)))
                self.assertEqual((code, self.forge.open_branches()), (0, [clear]), out)
                self.git("fetch", "-q", "origin")
                self.assertEqual(self.git("diff", "--numstat", "main", f"origin/{clear}"), f"2\t2\t{review.IAC}/vm/terraform-pool.yaml")
                self.merge(clear)
                self.assertEqual(approval.problems(self.root / review.IAC), [])

    def test_a_destroy_plan_is_approved_in_the_overlay_and_says_so(self):
        flux = self.root / review.FLUX["vm"]
        before = flux.read_text(encoding="utf-8")
        flux.write_bytes(before.replace(f"path: ./{review.IAC}/vm\n", f"path: ./{review.IAC}/teardown/vm\n").encode())
        self.assertNotEqual(before, flux.read_text(encoding="utf-8"))
        self.commit()
        state = self.state(POOL, teardown=True)
        self.assertNotEqual(state["sha256"], self.state(POOL)["sha256"])
        self.run_main(self.report(self.row(POOL)))
        self.assertEqual(self.forge.open_branches(), [], "a plan of the base approves no destroy")
        self.run_main(self.report(self.row(POOL, spec_sha256=state["sha256"])))
        self.assertIn("DESTROY", self.forge.pulls[1]["body"])
        self.assertEqual(self.git("diff", "--numstat", "main", "origin/relay-agent/approve-relay-agent-pool").splitlines(),
                         [f"2\t2\t{review.IAC}/teardown/vm/kustomization.yaml", f"1\t1\t{review.IAC}/vm/terraform-pool.yaml"],
                         "the approval in the overlay, its number in the workspace's own file")

    def test_a_workspace_whose_destroy_stage_is_not_written_yet_is_approved_in_its_own_file(self):
        """The teardown takes the template's protection off while the unit's overlay is live already, for the pool."""
        flux = self.root / review.FLUX["vm"]
        flux.write_bytes(flux.read_bytes().replace(f"path: ./{review.IAC}/vm\n".encode(),
                                                   f"path: ./{review.IAC}/teardown/vm\n".encode()))
        self.commit()
        self.run_main(self.report(self.row(TEMPLATE)))
        self.assertEqual(self.forge.open_branches(), ["relay-agent/approve-relay-agent-template"])
        self.assertNotIn("DESTROY", self.forge.pulls[1]["body"])
        self.git("merge", "-q", "--ff-only", "origin/relay-agent/approve-relay-agent-template")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual([self.state(TEMPLATE, teardown)["approve"] for teardown in (False, True)],
                         [self.state(TEMPLATE)["plan_id"]] * 2)
        self.run_main(self.report(clear=[f"ns/{TEMPLATE}"]))
        self.assertEqual(self.forge.open_branches(), ["relay-agent/clear-relay-agent-template"])

    def test_a_plan_is_not_offered_while_an_earlier_workspace_has_one(self):
        """The Flux unit of the VMs waits for the SDN's Ready, but not in the minutes after the pin moved: the VM plan of the
        new pin can come first (clusters/ai/relay-agent-iac-sdn.yaml). Then this alone holds it back."""
        code, out = self.run_main(self.report(self.row(SDN, earliest_apply=None), self.row(TEMPLATE), self.row(POOL)))
        self.assertEqual((code, self.forge.open_branches()), (0, []), "the SDN plan waits for its notice, the others for it")
        self.assertIn(f"a plan of {SDN} waits, which comes first", out)
        self.run_main(self.report(self.row(TEMPLATE), self.row(POOL)))
        self.assertEqual(self.forge.open_branches(), [f"relay-agent/approve-{TEMPLATE}"])
        self.run_main(self.report(self.row(SDN), self.row(TEMPLATE)))
        self.assertEqual(self.forge.open_branches(), [f"relay-agent/approve-{SDN}"], "what was offered is closed again")

    def test_an_approval_without_its_hold_does_not_stand(self):
        self.forge.deaf = True
        code, out = self.run_main(self.report(self.row(POOL)))
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("without no-automerge", out)
        self.forge.deaf = False
        self.assertEqual(self.run_main(self.report(self.row(POOL)))[0], 0)
        self.forge.pulls[2]["labels"] = []  # somebody took it off
        self.run_main(self.report(self.row(POOL)))
        self.assertEqual([row["name"] for row in self.forge.pulls[2]["labels"]], [review.HOLD])
        self.assertEqual(len([row for row in self.forge.labels if row["name"] == review.HOLD]), 1)
        # It is taken off again, and the forge refuses to set it, or says yes and does not.
        for title, said, change in NOT_LABELLED:
            with self.subTest(title):
                self.forge = FakeForge()
                self.assertEqual(self.run_main(self.report(self.row(POOL)))[0], 0)
                self.forge.pulls[1]["labels"] = []
                vars(self.forge).update(change)
                code, out = self.run_main(self.report(self.row(POOL)))
                self.assertEqual((code, self.forge.open_branches(), self.on_the_forge(f"relay-agent/approve-{POOL}")), (1, [], False), out)
                self.assertIn(said, out)

    def on_the_forge(self, branch):
        return self.git("ls-remote", "origin", f"refs/heads/{branch}") != ""

    def test_a_proposal_that_cannot_be_brought_up_to_date_is_closed_and_holds_up_no_other(self):
        """It shows text 1, and its merge would approve the plan with text 2. The names are in the order of the work: the approval
        fails first, and the clearing, the facts and the key come after it."""
        self.approved(POOL)
        self.commit()
        approve, clear = f"relay-agent/approve-{TEMPLATE}", f"relay-agent/clear-{POOL}"
        text = "OpenTofu will perform:\n  - another thing"
        others = [clear, review.FACTS_BRANCH, review.KEY_BRANCH]
        # What the forge refuses -> whether it says that the approval is closed. Without that, its branch is gone all the same.
        for title, refuse, closed in (
                ("the new text", lambda method, path, body: method == "PATCH" and "body" in body, True),
                ("the word at the closing too", lambda method, path, body: (method == "PATCH" and "body" in body)
                 or path.endswith("/comments"), True),
                ("the closing too", lambda method, path, body: method == "PATCH", False)):
            with self.subTest(refused=title):
                self.forge = FakeForge()
                self.assertEqual(self.run_main(self.report(self.row(TEMPLATE)))[0], 0)
                self.assertEqual(self.forge.open_branches(), [approve])
                self.forge.refuse = refuse
                second = self.report(self.row(TEMPLATE, text=text), clear=[f"ns/{POOL}"])
                code, out = self.run_main(second, key=KEY, facts=FACTS)
                self.assertEqual(code, 1, out)
                self.assertIn(f"{approve}: not brought up to date: the forge answered HTTP 500", out)
                self.assertEqual(approve in self.forge.open_branches(), not closed, out)
                self.assertFalse(self.on_the_forge(approve), "nothing is left to merge")
                self.assertEqual(sorted({*self.forge.open_branches()} - {approve}), others, out)
                # As soon as the forge answers, it is there again and shows what waits.
                self.forge.refuse = lambda method, path, body: False
                self.assertEqual(self.run_main(second, key=KEY, facts=FACTS)[0], 0)
                self.assertEqual(self.forge.open_branches(), sorted([approve, *others]))
                (pull,) = [p for p in self.forge.pulls.values() if p["state"] == "open" and p["head"]["ref"] == approve]
                self.assertIn(text, pull["body"])
                for branch in [approve, *others]:
                    self.git("push", "-q", "origin", f":refs/heads/{branch}")

    def refuse_lists(self, *numbers):
        """The forge does not answer these of the next readings of the open pull requests, counted from 1."""
        read = itertools.count(1)
        self.forge.refuse = lambda method, path, body: (method == "GET" and path.startswith("/pulls?") and path.endswith("page=1")
                                                        and next(read) in numbers)

    def test_what_is_withdrawn_loses_its_branch_also_when_the_open_ones_cannot_be_listed(self):
        """The run reads the list once to see what is open, and once more for each that it withdraws."""
        self.approved(SDN)
        self.commit()
        cleared = self.report(clear=[f"ns/{SDN}"])
        for branch, before, after in ((f"relay-agent/approve-{POOL}", self.report(self.row(POOL)), self.report(self.row(POOL, current=False))),
                                      (f"relay-agent/clear-{SDN}", cleared, self.report())):
            with self.subTest(branch):
                self.forge = FakeForge()
                self.assertEqual((self.run_main(before)[0], self.forge.open_branches()), (0, [branch]))
                self.refuse_lists(2)
                code, out = self.run_main(after)
                self.assertEqual(code, 1, out)
                self.assertIn(f"{branch}: NOT closed: the forge answered HTTP 500", out)
                self.assertFalse(self.on_the_forge(branch), "nothing is left to merge")
                self.assertEqual((self.run_main(after)[0], self.forge.open_branches()), (0, []), "the next run closes it")
        # An approval with another text. The list cannot be read before its new head is pushed, or right after; nor when it is withdrawn.
        approve, clear = f"relay-agent/approve-{TEMPLATE}", f"relay-agent/clear-{SDN}"
        for numbers in ((2, 3), (3, 4)):
            with self.subTest(refused=numbers):
                self.forge = FakeForge()
                self.assertEqual((self.run_main(self.report(self.row(TEMPLATE)))[0], self.forge.open_branches()), (0, [approve]))
                self.refuse_lists(*numbers)
                code, out = self.run_main(self.report(self.row(TEMPLATE, text="OpenTofu will perform:\n  - another thing"), clear=[f"ns/{SDN}"]))
                self.assertEqual(code, 1, out)
                self.assertIn(f"{approve}: not brought up to date: the forge answered HTTP 500", out)
                self.assertIn(f"{approve}: NOT closed: the forge answered HTTP 500", out)
                self.assertEqual((self.on_the_forge(approve), self.on_the_forge(clear)), (False, True))
                self.assertIn(clear, self.forge.open_branches(), "it holds up no other")
                self.git("push", "-q", "origin", f":refs/heads/{clear}")

    def test_a_proposal_is_closed_too_when_git_does_not_reach_the_forge(self):
        """The API answers and the repository does not: the old text goes, and what is left of the branch is used again."""
        self.run_main(self.report(self.row(POOL)))
        self.git("remote", "set-url", "origin", str(self.dir / "gone"))
        changed = self.report(self.row(POOL, text="OpenTofu will perform:\n  - another thing"))
        code, out = self.run_main(changed)
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("git ls-remote failed", out)
        self.git("remote", "set-url", "origin", str(self.origin))
        self.assertEqual((self.run_main(changed)[0], self.forge.open_branches()), (0, [f"relay-agent/approve-{POOL}"]))
        self.assertIn("another thing", self.forge.pulls[2]["body"])

    def test_a_proposal_that_is_up_to_date_is_not_closed_for_a_status_that_the_forge_does_not_take(self):
        """Otherwise a forge that takes none would have each run open the approval and close it again."""
        self.forge.refuse = lambda method, path, body: path.startswith("/statuses/")
        code, out = self.run_main(self.report(self.row(POOL)), key=KEY)
        self.assertEqual((code, self.forge.open_branches()), (1, [f"relay-agent/approve-{POOL}", review.KEY_BRANCH]), out)
        self.assertIn("opened, and its commit has no status: the forge answered HTTP 500", out)
        self.forge.refuse = lambda method, path, body: False
        code, out = self.run_main(self.report(self.row(POOL)), key=KEY)
        self.assertEqual((code, len(self.forge.pulls)), (0, 2), "the next run opens nothing again\n" + out)
        # Nor for one that it cannot be asked for: the same would come of it.
        self.forge.refuse = lambda method, path, body: path.startswith("/commits/")
        for _ in range(2):
            code, out = self.run_main(self.report(self.row(POOL)), key=KEY)
            self.assertEqual((code, len(self.forge.pulls), len(self.forge.open_branches())), (1, 2, 2), out)

    def test_a_clearing_that_cannot_be_brought_up_to_date_stays_open(self):
        """It takes an approval away, which is right whatever its text says."""
        self.approved(POOL)
        self.commit()
        clear = f"relay-agent/clear-{POOL}"
        self.run_main(self.report(clear=[f"ns/{POOL}"]))
        self.forge.pulls[1]["body"] = "somebody's words"
        self.forge.refuse = lambda method, path, body: method == "PATCH"
        code, out = self.run_main(self.report(clear=[f"ns/{POOL}"]), key=KEY)
        self.assertEqual((code, self.forge.open_branches()), (1, [clear, review.KEY_BRANCH]), out)
        self.assertTrue(self.on_the_forge(clear))
        self.assertEqual(self.forge.comments, [])

    def test_one_that_cannot_be_closed_holds_up_no_other(self):
        self.run_main(self.report(self.row(TEMPLATE)), key=KEY)
        path = self.root / review.KEY_FILE
        path.parent.mkdir(parents=True)
        path.write_bytes(KEY.encode())
        self.commit()
        self.forge.refuse = lambda method, path, body: (method, path) == ("PATCH", "/pulls/1")
        code, out = self.run_main(self.report(), key=KEY)
        self.assertEqual((code, self.forge.open_branches()), (1, [f"relay-agent/approve-{TEMPLATE}"]), out)
        self.assertIn("NOT closed: the forge answered HTTP 500", out)
        self.assertFalse(self.on_the_forge(f"relay-agent/approve-{TEMPLATE}"))

    def test_the_host_facts_become_one_pull_request_with_what_is_generated_from_them(self):
        code, out = self.run_main(self.report(), facts=FACTS)
        self.assertEqual((code, self.forge.open_branches()), (0, [review.FACTS_BRANCH]), out)
        (pull,) = self.forge.pulls.values()
        self.assertIn(hashlib.sha256(base64.b64decode("QUJD")).hexdigest(), pull["body"])
        self.assertIn("192.0.2.0/25", pull["body"])
        self.assertNotIn("REPLACES", pull["body"])
        changed = set(self.git("diff", "--name-only", "main", f"origin/{review.FACTS_BRANCH}").splitlines())
        self.assertIn(host_facts.FILE, changed)
        self.assertIn(site.SITE_VALUES, changed)
        self.assertIn(runtime.GENERATED, changed, "the VM site's input holds the CA of the API too")
        self.assertEqual(changed - {host_facts.FILE, *site.GENERATED, *runtime.RENDERED}, set())
        self.git("merge", "-q", "--ff-only", f"origin/{review.FACTS_BRANCH}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual({key: host_facts.committed(self.root)[key] for key in FACTS}, FACTS)
        self.assertEqual(yaml.safe_load((self.root / site.SITE_VALUES).read_text(encoding="utf-8"))["data"]["pve_ca_certificate"], CA)
        self.assertEqual(site.stale(self.root, Pinned())[1], [])
        self.assertEqual(site.stale(self.root, Pinned())[0], [], "the pull request leaves nothing to render")
        self.assertEqual(runtime.render(self.root), [])
        self.assertEqual(self.run_main(self.report(), facts={**FACTS, "captured_at": "2026-02-02T11:00:00Z"})[0], 0)
        self.assertEqual(self.forge.open_branches(), [], "a second reading of the same facts is no change")
        self.run_main(self.report(), facts={**FACTS, "proxmox_ca_certificate": CA.replace("QUJD", "REVG")})
        self.assertIn("REPLACES", self.forge.pulls[2]["body"], "another certificate is said to be one")

    def pin_release(self, version="v0.29.0", agent="sha256:" + "a" * 64):
        """main pins a Relay release, as .gitea/workflows/relay-agent-guest-units.yaml writes it."""
        path, artifact = self.root / runtime.guest_units.INPUTS, "sha256:" + "d" * 64
        text = path.read_text(encoding="utf-8")
        for name, value in (("relay_artifact", artifact), ("version", version), ("commit", IMAGE["relay_commit"]), ("artifact", artifact)):
            text, count = re.subn(rf"(?m)^  {name}: \S+$", f"  {name}: {value}", text)
            self.assertEqual(count, 1)
        path.write_bytes(text.encode())
        image = agent and runtime.guest_units.reference("relay/vm-agent", agent)
        (self.root / runtime.GUEST_RELEASE).write_bytes(runtime.pretty({
            "artifact": artifact, "turnDriver": "f" * 64, "relay/vm-agent": agent,
            "relay/vm-agent-install": agent and "sha256:" + "b" * 64,
            "part": image and made.part(version, IMAGE["relay_commit"], image, "f" * 64)}).encode())
        self.protection_on()  # with it off, the protection is proposed beside the image
        self.set_facts(**FACTS, image_release_tag=HOST_RELEASE)
        runtime.render(self.root)
        self.commit()
        self.git("tag", "-f", HOST_RELEASE)  # the host release that has this pin, which the image is built from
        site.render(self.root, site.Behind(site.Git(self.root)))
        runtime.render(self.root)
        if self.git("status", "--porcelain"):
            self.commit()

    def built(self, *rows, image=IMAGE, state="template", release=HOST_RELEASE, **days):
        """The report of a cluster whose image build finished, with the days of what main asks for unless DAYS says another."""
        return self.report(*rows, built_image=image, image={"state": state, "release": release, "applied_sequence": 1,
                                                            **review.days_wanted(self.root), **days})

    def test_the_built_vm_image_becomes_one_pull_request_with_its_whole_release(self):
        self.pin_release()
        code, out = self.run_main(self.built())
        self.assertEqual((code, self.forge.open_branches()), (0, [review.RUNS_BRANCH]), out)
        (pull,) = self.forge.pulls.values()
        self.assertEqual([row["name"] for row in pull["labels"]], [review.HOLD])
        for word in (IMAGE["template_name"], IMAGE["image_digest"], "vm-agent@sha256:" + "a" * 64, "vm-agent-install@sha256:" + "b" * 64):
            self.assertIn(word, pull["body"])
        changed = set(self.git("diff", "--name-only", "main", f"origin/{review.RUNS_BRANCH}").splitlines())
        self.assertLessEqual({runtime.RELEASE, runtime.RELEASE_PART}, changed)
        self.assertEqual(changed - {runtime.RELEASE, runtime.RELEASE_PART, *runtime.RENDERED},
                         {review.site.guards.GUARDS, review.site.guards.AGENT_GUARDS}, "and the guards admit it")
        self.git("merge", "-q", "--ff-only", f"origin/{review.RUNS_BRANCH}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual(runtime.check(self.root)[0], [], "the pull request leaves nothing to render")
        self.assertEqual(runtime.release_of(self.root)["guest_image.name"], IMAGE["template_name"])
        code, out = self.run_main(self.built())
        self.assertEqual((code, self.forge.open_branches()), (0, []), "main has it")

    def test_an_image_is_proposed_only_while_its_template_stands_and_main_asks_for_it(self):
        """The record of the last template stays while the next one is built, and after a build that failed. After a merge that has the same
        host release built from a newer Ubuntu image or with newer packages, the last report is of the template that is gone, and only its days
        say so."""
        self.pin_release()
        asks = review.days_wanted(self.root)
        self.assertEqual(list(asks), ["ubuntu", "packages"])
        self.assertRegex(asks["ubuntu"], r"^20\d\d-\d\d-\d\d$")
        self.assertRegex(asks["packages"], r"^(20\d\d-\d\d-\d\d|none)$")
        another = "the last report is of a template with the day"
        for over, why in (({"state": "building"}, "the image's state is building"), ({"state": "failed"}, "the image's state is failed"),
                          ({"release": "relay-agent-host-8"}, "it is of host release relay-agent-host-8, and main records " + HOST_RELEASE),
                          ({"release": None}, "it is of host release None"),
                          *(({key: "2026-01-02"}, f"{another} 2026-01-02 ({key}), and main asks for {day}") for key, day in asks.items()),
                          *(({key: None}, f"{another} not said ({key}), and main asks for {day}") for key, day in asks.items())):
            with self.subTest(over=over):
                self.run_main(self.built())
                self.assertIn(review.RUNS_BRANCH, self.forge.open_branches())
                self.run_main(self.built(state=None))
                self.assertIn(review.RUNS_BRANCH, self.forge.open_branches(), "what cannot be read closes nothing")
                code, out = self.run_main(self.built(**over))
                self.assertEqual((code, review.RUNS_BRANCH in self.forge.open_branches()), (0, False), out)
                self.assertIn(f"the VM image {IMAGE['template_name']} is not proposed: {why}", out)
        # Another guest artifact of the same Relay commit is another image.
        path = self.root / runtime.guest_units.INPUTS
        path.write_bytes(path.read_bytes().replace(b"sha256:" + b"d" * 64, b"sha256:" + b"9" * 64))
        guest = self.root / runtime.GUEST_RELEASE
        guest.write_bytes(guest.read_bytes().replace(b"sha256:" + b"d" * 64, b"sha256:" + b"9" * 64))
        self.commit()
        self.assertIn(f"{HOST_RELEASE} has another Relay release than main pins", self.run_main(self.built())[1])
        self.assertNotIn(review.RUNS_BRANCH, self.forge.open_branches())
        self.git("reset", "-q", "--hard", "HEAD~1")
        with mock.patch.object(review, "teardown_live", return_value={"sdn": False, "vm": True}):
            self.assertIn("the VMs are being torn down", review.runs_wanted(self.root, self.built())[1][0])

    def test_a_request_that_is_closed_names_what_the_image_waits_for_and_why_it_is_not_proposed(self):
        self.pin_release()
        self.run_main(self.built())
        self.assertEqual(self.forge.open_branches(), [review.RUNS_BRANCH])
        code, out = self.run_main(self.built(state="building"))
        self.assertEqual((code, self.forge.open_branches()), (0, []), out)
        for reason in ("image: a build runs", f"the VM image {IMAGE['template_name']} is not proposed: the image's state is building"):
            with self.subTest(reason=reason):
                self.assertIn(reason, self.forge.comments[-1])
                self.assertEqual(out.count(f"relay_agent_plan_review: {reason}\n"), 1)

    def test_an_image_for_an_approved_site_is_another_pairing_and_the_pull_request_says_so(self):
        """The hub keeps the image that a site was approved with (scripts/relay_agent_runtime.py, `pair_anew`)."""
        self.pin_release()
        entry = {"name": "ailab-vm-1", "publicKey": "k" * 43, "clusterUid": "0f0e0d0c-0b0a-4908-8706-050403020100", "substrate": "proxmox",
                 "slots": 1, "sizeProfile": "default", "approvedBy": "https://id.example.invalid|x"}
        (self.root / runtime.pairing.APPROVALS).write_bytes(runtime.pretty({"version": 1, "approvals": [entry]}).encode())
        kept = {"publicKey": entry["publicKey"], "attempt": 1, "values": {"guestImage": {"ref": "older", "digest": "0" * 64}},
                "pod": runtime.agent_pod()}
        (self.root / runtime.APPROVED).write_bytes(runtime.pretty({entry["name"]: kept}).encode())
        self.commit()
        with mock.patch.object(runtime, "documents", self.whole), mock.patch.object(runtime, "check", return_value=([], "")):
            code, out = self.run_main(self.built())
        self.assertEqual((code, self.forge.open_branches()), (0, [review.RUNS_BRANCH]), out)
        (pull,) = self.forge.pulls.values()
        self.assertIn("It pairs `ailab-vm-1` anew", pull["body"])
        self.assertIn("BEFORE MERGING remove the agent", pull["body"])
        changed = self.git("diff", "--name-only", "main", f"origin/{review.RUNS_BRANCH}").splitlines()
        self.assertIn(site.INPUTS, changed)
        self.assertNotIn(runtime.APPROVED, changed, "what was approved stays on record until the next approval")
        self.assertIn("+  attempt: 2", self.git("diff", "main", f"origin/{review.RUNS_BRANCH}", "--", site.INPUTS))

    @staticmethod
    def whole(root, real=runtime.documents):
        """The input as it is with every value set, which the values of this clone are not."""
        rows, *_ = real(root)
        whole = runtime.example(root)
        return rows, whole["site"], whole

    def test_an_image_that_does_not_fit_main_is_not_proposed_and_says_why(self):
        self.assertEqual(self.run_main(self.report())[0], 0, "a report without an image, as before")
        self.pin_release()
        self.run_main(self.built())
        self.assertEqual(self.forge.open_branches(), [review.RUNS_BRANCH])
        code, out = self.run_main(self.built(image={**IMAGE, "relay_commit": "1" * 40}))
        self.assertEqual((code, self.forge.open_branches()), (0, []))
        self.assertIn("another Relay release than the pinned one", out)
        self.pin_release(agent=None)
        self.assertIn("has no VM agent", self.run_main(self.built())[1])

    def test_a_record_of_the_image_that_cannot_be_read_closes_nothing_and_holds_no_plan_back(self):
        """Nothing was decided about the open request, so it stays as it is. The run is red, with its reason."""
        self.pin_release()
        self.run_main(self.built())
        plan = "relay-agent/approve-relay-agent-pool"
        head = self.git("ls-remote", "origin", f"refs/heads/{review.RUNS_BRANCH}")

        def stays(said, report):
            code, out = self.run_main(report)
            self.assertEqual((code, sorted(self.forge.open_branches())), (1, sorted([plan, review.RUNS_BRANCH])), out)
            self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{review.RUNS_BRANCH}"), head)
            self.assertIn(said, out)
            self.assertNotIn("main holds it", out + " ".join(self.forge.comments))
        for bad in ({**IMAGE, "x": "y"}, {**IMAGE, "image_digest": None}, "relay-agent-vm", {**IMAGE, "template_name": "a\nb"}):
            with self.subTest(bad=bad):
                stays("Problem: ", self.built(self.row(POOL), image=bad))
        for error, said in ((runtime.Problem("a source"), "Problem: a source"), (KeyError("x"), "KeyError: 'x'"),
                            (RecursionError("deep"), "Problem: the VM image: RecursionError: deep")):  # one that nobody named
            with self.subTest(error=error), mock.patch.object(review, "runs_wanted", side_effect=error):
                stays(said, self.built(self.row(POOL)))

    def test_what_the_change_notice_reports_of_a_record_that_it_cannot_read_closes_nothing(self):
        """The report that the notice itself writes then, and not one that was typed here. Its own run is red."""
        from scripts.tests import test_relay_agent_vm_job as producer
        job = producer.job
        self.pin_release()
        self.run_main(self.built())
        head = self.git("ls-remote", "origin", f"refs/heads/{review.RUNS_BRANCH}")
        notice = producer.Notice()
        notice.setUp()
        self.addCleanup(notice.doCleanups)
        notice.terraform, days = {}, review.days_wanted(self.root)  # no plan waits
        labels = {job.IMAGE_RELEASE: HOST_RELEASE, job.IMAGE_UBUNTU: days["ubuntu"], job.IMAGE_PACKAGES: days["packages"]}
        stands = {**labels, job.IMAGE_STATE: "template"}
        self.assertEqual(set(review.IMAGE_STATES), {"none", *job.IMAGE_STATES})
        for record, notice.image, code in (
                (dict(IMAGE), stands, None), ({**IMAGE, "image_digest": "sha256:" + IMAGE["image_digest"]}, stands, "image_record_invalid"),
                ({"template_name": IMAGE["template_name"]}, stands, "image_record_invalid"), ({}, stands, "image_record_invalid"),
                (None, stands, "configmap_read_failed"),
                ({**IMAGE, "relay_commit": IMAGE["relay_commit"] + "\n"}, stands, "image_record_invalid"),
                (dict(IMAGE), labels, "image_record_invalid"), (dict(IMAGE), {**labels, job.IMAGE_STATE: "bogus"}, "image_record_invalid")):
            notice.published, notice.reported, said = record, None, None
            try:
                job.notice(notice.config)
            except job.Failure as failure:
                said = failure.code
            with self.subTest(record=record, labels=notice.image):
                self.assertEqual(said, code)
                self.assertIsNotNone(notice.reported, "a report of this round")
                ended, out = self.run_main({**notice.reported, "updated_at": self.report()["updated_at"]})
                self.assertEqual((ended, self.forge.open_branches()), (0, [review.RUNS_BRANCH]), out)
                self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{review.RUNS_BRANCH}"), head)
                self.assertNotIn("a template stands, and the report does not name it", out)
        # The older notice wrote a null beside the state of a record that it could not read. Without the member, or without a template,
        # the cluster has none.
        before = self.built()
        del before["built_image"]
        for report, left, said in ((self.built(image=None), [review.RUNS_BRANCH], True), (before, [], False),
                                   (self.built(), [review.RUNS_BRANCH], False), (self.built(image=None, state="none"), [], False)):
            with self.subTest(report=report):
                code, out = self.run_main(report)
                self.assertEqual((code, self.forge.open_branches(), "a template stands, and the report does not name it" in out),
                                 (0, left, said))

    def test_an_image_of_a_release_that_the_hub_does_not_run_is_held_back_and_a_plan_is_not(self):
        self.pin_release()
        self.run_main(self.built())
        self.assertEqual(self.forge.open_branches(), [review.RUNS_BRANCH])
        with mock.patch.object(runtime, "check", lambda tree: (["the hub goes first, and back last"], "")):
            code, out = self.run_main(self.built(self.row(POOL)))
        self.assertEqual((code, self.forge.open_branches()), (0, ["relay-agent/approve-relay-agent-pool"]), out)
        self.assertIn(f"{review.RUNS_BRANCH}: held back: the hub goes first", out)
        self.assertIn("held back: the hub goes first", self.forge.comments[-1])

    def test_facts_that_are_not_of_their_form_are_not_proposed(self):
        for over in ({"proxmox_ca_certificate": "trust me"}, {"corosync_link_networks": ["192.0.2.1/25"]},
                     {"migration_networks": []}, {"password": "x"}, {"captured_at": "now"}):
            code, _ = self.run_main(self.report(), facts={**FACTS, **over})
            self.assertEqual((code, self.forge.open_branches()), (1, []), over)

    def test_the_key_pull_request_shows_the_fingerprint_the_owner_bootstrap_computes(self):
        import relay_agent_bootstrap_lib as bootstrap
        key = (review.ROOT / "docs/keys/relay-image-signing.pub").read_text(encoding="ascii")  # any P-256 public key
        wanted = review.records(self.root, key=key)
        self.assertIn(f"`{bootstrap.fingerprint(key)}`", wanted[review.KEY_BRANCH]["body"])

    def test_the_public_key_is_proposed_once_and_never_replaced(self):
        self.run_main(self.report(), key=KEY)
        self.assertEqual(self.forge.open_branches(), [review.KEY_BRANCH])
        self.assertEqual(self.git("show", f"origin/{review.KEY_BRANCH}:{review.KEY_FILE}") + "\n", KEY)
        path = self.root / review.KEY_FILE
        path.parent.mkdir(parents=True)
        path.write_bytes(KEY.encode())
        self.commit()
        self.run_main(self.report(), key=KEY)
        self.assertEqual(self.forge.open_branches(), [])
        code, out = self.run_main(self.report(self.row(POOL)), key=KEY.replace("QUJD", "REVG"))
        self.assertEqual((code, self.forge.open_branches()), (1, []))
        self.assertIn("another key", out)


    def test_the_forges_key_becomes_a_pull_request_that_pins_it_in_both_places(self):
        self.assertEqual(self.run_main(self.report())[0], 0)
        self.assertEqual(self.forge.open_branches(), [], "the forge signs nothing yet")
        self.forge.signs_with = sample.KEY
        # It is needed before any unit of this work runs, so before there is a report. That run is red all the same.
        self.assertEqual(self.run_main(review.report_api.Problem("nothing is installed yet"))[0], 1)
        self.assertEqual(self.forge.open_branches(), [review.FORGE_KEY_BRANCH])
        self.assertEqual(self.run_main(self.report())[0], 0)
        self.assertEqual(self.forge.open_branches(), [review.FORGE_KEY_BRANCH])
        (pull,) = self.forge.pulls.values()
        self.assertIn(f"`{sample.FINGERPRINT}`", pull["body"])
        self.assertNotIn("REPLACES", pull["body"])
        self.assertEqual([row["name"] for row in pull["labels"]], [review.HOLD])
        self.assertEqual(set(self.git("diff", "--name-only", "main", f"origin/{review.FORGE_KEY_BRANCH}").splitlines()),
                         {source.KEY, review.guards.GUARDS})
        self.git("merge", "-q", "--ff-only", f"origin/{review.FORGE_KEY_BRANCH}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertEqual((self.root / source.KEY).read_text(encoding="utf-8"), sample.KEY)
        literal = "".join(re.findall(r"(?m)^        '([A-Za-z0-9+/=]+)'(?: \+)?$", (self.root / review.guards.GUARDS).read_text(encoding="utf-8")))
        self.assertEqual(base64.b64decode(literal).decode(), sample.KEY, "the guard compares with the same key")
        self.assertEqual(site.stale(self.root, Pinned()), ([], []))
        self.run_main(self.report())
        self.assertEqual(self.forge.open_branches(), [], "main has it")
        self.forge.signs_with = None
        self.assertEqual(self.run_main(self.report())[0], 0)
        self.assertEqual(self.forge.open_branches(), [], "a forge that stopped to sign takes no key away")

    def test_another_key_of_the_forge_is_said_to_be_one(self):
        other = self.other_key()
        self.write(source.KEY, other)
        site.render(self.root, Pinned())
        self.commit()
        self.forge.signs_with = sample.KEY
        self.run_main(self.report())
        (pull,) = self.forge.pulls.values()
        self.assertIn(f"**It REPLACES `{source.fingerprint(other)}`.**", pull["body"])

    def test_what_is_no_key_is_not_proposed_and_holds_back_no_plan(self):
        for text in ("<html>login</html>", sample.KEY.replace("PUBLIC", "PRIVATE"), sample.KEY + sample.KEY):
            self.forge.signs_with = text
            code, out = self.run_main(self.report(self.row(POOL)))
            self.assertEqual((code, self.forge.open_branches()), (1, [f"relay-agent/approve-{POOL}"]), out)

    def write(self, rel, text):
        (self.root / rel).write_bytes(text.encode())

    @staticmethod
    def other_key():
        """The sample with another date in it, which makes it another key. Nothing here checks its signature."""
        body = sample.KEY.split("\n")
        data = bytearray(base64.b64decode("".join(body[2:-3])))
        data[3] ^= 1
        text = base64.b64encode(data).decode()
        return "\n".join([body[0], "", *(text[i:i + 64] for i in range(0, len(text), 64)), body[-2], ""])


class Image(Case):
    """Which host release the VM image is built from, and the template's protection: a build is repeated by merges alone."""
    INPUTS = review.guest_units.INPUTS

    def setUp(self):
        super().setUp()
        self.signed = {}
        self.pin("a")
        # Whatever this repository has now: the protection is on, because the teardown takes it off for good, and no state of Ubuntu's
        # archives is asked for, because one that is not later than the Ubuntu image that a test names is refused.
        inputs = self.root / site.INPUTS
        text = inputs.read_text(encoding="utf-8")
        for place, now in ((review.PROTECTION, r"\1true"), (re.compile(r"(?m)^(  apt_snapshot: ).*$"), r"\g<1>none")):
            text, count = place.subn(now, text)
            self.assertEqual(count, 1)
        inputs.write_bytes(text.encode())
        self.set_facts(**FACTS, image_release_tag="")
        self.pull("main holds the facts")

    def pin(self, letter):
        """main pins the relay release whose digest is that letter, 64 times."""
        text = (ROOT / self.INPUTS).read_text(encoding="utf-8")
        artifact = f"sha256:{letter * 64}" if letter else None
        text, count = re.subn(r"(?m)^  (relay_artifact|artifact): .*$", rf"  \1: {artifact or 'null'}", text)
        self.assertEqual(count, 2, "the pin, and what CI writes for it")
        text, count = re.subn(r"(?m)^  version: \S+$", "  version: v0.29.0", text)  # a release line without a VM agent, so CI has no value of it
        self.assertEqual(count, 1)
        (self.root / self.INPUTS).write_bytes(text.encode())
        released = self.root / runtime.GUEST_RELEASE  # CI writes this one too
        released.write_bytes(runtime.pretty({**json.loads(released.read_bytes()), "artifact": artifact}).encode())

    def pull(self, _title):
        self.git("add", "-A")
        if self.git("status", "--porcelain"):
            self.git("commit", "-q", "-m", _title)
        self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/main")
        site.render(self.root, site.Behind(site.Git(self.root)))
        runtime.render(self.root)
        if self.git("status", "--porcelain"):
            self.git("commit", "-q", "-a", "-m", "rendered")
            self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/main")

    def host_release(self, sequence):
        """The owner's tag on main, and the cluster's signature."""
        tag = f"relay-agent-host-{sequence}"
        self.git("tag", tag)
        commit, tree = self.git("rev-parse", tag), self.git("rev-parse", tag + "^{tree}")
        document = review.release.manifest(tag, commit, tree, sequence)
        self.signed[tag] = review.release.encode_signature_message(document, "vault:v1:" + base64.b64encode(b"0" * 9).decode())
        return tag

    def run_with(self, state=None, about=None, applied=None, *rows, days=None, **over):
        """DAYS: that of the Ubuntu image in the template and that of its packages, as the report says them. A template that is reported
        without DAYS has those that main asks for, as a run writes them: a missing day alone offers nothing, so where nothing is offered
        it would hide what the test is about."""
        days = days or (self.days() if state == "template" else (None, None))
        image = {"state": state, "release": about, "ubuntu": days[0], "packages": days[1], "applied_sequence": applied}
        code, out = self.run_main(self.report(*rows, image=image, **over), facts=FACTS, signatures=self.signed)
        self.assertEqual(code, 0, out)
        return self.forge.open_branches(), out

    def merge(self, branch):
        self.git("fetch", "-q", "origin")
        changed = set(self.git("diff", "--name-only", "main", f"origin/{branch}").split())
        self.git("merge", "-q", "--ff-only", f"origin/{branch}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        return changed

    def recorded(self):
        return host_facts.committed(self.root)["image_release_tag"], \
            yaml.safe_load((self.root / site.INPUTS).read_text(encoding="utf-8"))["template"]["protection"]

    def days(self):
        """The two days of the image that main asks for, as the record of an image built from these lines says them."""
        image = yaml.safe_load((self.root / site.INPUTS).read_text(encoding="utf-8"))["image"]
        said = site.job.image_days({"image_url": image["url"], "apt_snapshot": image["apt_snapshot"]})
        return said[site.job.IMAGE_UBUNTU], said[site.job.IMAGE_PACKAGES]

    def built_from(self, sequence):
        """main as it is once a first image was built from that release."""
        self.set_facts(**FACTS, image_release_tag=self.host_release(sequence))
        self.pull("the image's release")

    def test_the_first_release_is_the_one_the_host_with_the_seed_has_applied(self):
        tag = self.host_release(1)
        branches, out = self.run_with("none")
        self.assertEqual(branches, [], "signed, but the host has not taken it: its seed is not there")
        self.assertIn("the host has applied no release", out)
        self.assertEqual(self.run_with(None, None, 1)[0], [review.FACTS_BRANCH], "no image can be there yet")
        changed = self.merge(review.FACTS_BRANCH)
        self.assertEqual(changed - {host_facts.FILE, *site.GENERATED}, set())
        self.assertEqual(self.recorded(), (tag, True))
        values = yaml.safe_load((self.root / site.SITE_VALUES).read_text(encoding="utf-8"))["data"]
        self.assertEqual((values["seed_version"], values["source_commit"]), (tag, self.git("rev-parse", tag)))
        # From then on a later release of the hosts is no news for the image.
        self.host_release(2)
        for state in ("none", "building"):
            self.assertEqual(self.run_with(state, tag if state == "building" else None, 2)[0], [], state)

    def test_a_release_without_the_pinned_relay_release_is_not_proposed(self):
        self.pin(None)
        self.pull("nothing is pinned")
        self.host_release(1)
        self.assertEqual(self.run_with("none", None, 1)[0], [])
        self.pin("a")
        self.pull("a relay release")
        branches, out = self.run_with("none", None, 1)
        self.assertEqual(branches, [], "the tag is older than the pin: it can never build")
        self.assertIn("a new host release is needed", out)
        self.host_release(2)
        self.assertEqual(self.run_with("none", None, 2)[0], [review.FACTS_BRANCH])

    def test_a_failed_build_is_replaced_by_merges_alone(self):
        self.built_from(1)
        old, failed = "relay-agent-host-1", ("failed", "relay-agent-host-1")
        # 1. the protection goes, by a pull request that no bot merges
        self.assertEqual(self.run_with(*failed, 1)[0], [review.PROTECTION_BRANCH])
        (pull,) = self.forge.pulls.values()
        self.assertEqual([label["name"] for label in pull["labels"]], [review.HOLD])
        self.assertEqual(self.merge(review.PROTECTION_BRANCH) - {site.INPUTS, *site.GENERATED}, set())
        self.assertEqual(self.recorded(), (old, False))
        # 2. its plan is approved and cleared before anything else is proposed
        self.host_release(2)
        approve = f"relay-agent/approve-{TEMPLATE}"
        self.assertEqual(self.run_with(*failed, 2, self.row(TEMPLATE))[0], [approve])
        self.merge(approve)
        self.assertEqual(self.run_with(*failed, 2)[0], [], "applied, or being applied")
        clear = f"relay-agent/clear-{TEMPLATE}"
        self.assertEqual(self.run_with(*failed, 2, clear=[f"relay-agent-vm/{TEMPLATE}"])[0], [clear])
        self.merge(clear)
        # 3. the newest release that the host has applied, and only a newer one
        branches, out = self.run_with(*failed, 1)
        self.assertEqual(branches, [])
        self.assertIn("a new host release is needed", out)
        self.assertEqual(self.run_with(*failed, 2)[0], [review.FACTS_BRANCH])
        self.assertIn("replaces the VM", list(self.forge.pulls.values())[-1]["body"])
        self.merge(review.FACTS_BRANCH)
        self.assertEqual(self.recorded(), ("relay-agent-host-2", False))
        # 4. nothing while the new VM is awaited and built; then the protection comes back
        self.assertEqual(self.run_with(*failed, 2)[0], [], "that is still said of the old VM")
        self.assertEqual(self.run_with("building", "relay-agent-host-2", 2)[0], [])
        self.assertEqual(self.run_with("template", "relay-agent-host-2", 2, days=self.days())[0], [review.PROTECTION_BRANCH])
        self.merge(review.PROTECTION_BRANCH)
        self.assertEqual(self.recorded(), ("relay-agent-host-2", True))
        self.assertEqual(self.run_with("template", "relay-agent-host-2", 2)[0], [])

    def test_a_template_stays_until_main_pins_another_relay_release(self):
        self.built_from(1)
        there = ("template", "relay-agent-host-1")
        self.host_release(2)
        self.assertEqual(self.run_with(*there, 2)[0], [], "a later host release alone rebuilds nothing")
        self.pin("b")
        self.pull("another relay release")
        branches, out = self.run_with(*there, 2)
        self.assertEqual(branches, [], "no host release has it yet, and the protection stays until one can be built")
        self.assertIn("no new image can be built yet", out)
        self.host_release(3)
        self.assertEqual(self.run_with(*there, 3)[0], [review.PROTECTION_BRANCH])
        self.merge(review.PROTECTION_BRANCH)
        self.assertEqual(self.run_with(*there, 3)[0], [review.FACTS_BRANCH])
        self.merge(review.FACTS_BRANCH)
        self.assertEqual(self.recorded(), ("relay-agent-host-3", False))

    def test_a_newer_cloud_image_builds_the_same_relay_release_again_by_requests_of_a_person(self):
        """docs/runbooks/relay-agent-vm-image.md, "A new image of the same relay release". The automation proposes none for an
        image that is only old. Nothing but `image` and the protection is typed, when the release that the image is built from has the
        image role of main; when it has another one, the request is refused until it names a release that has it
        (test_relay_agent_site.py)."""
        approve, clear = f"relay-agent/approve-{TEMPLATE}", f"relay-agent/clear-{TEMPLATE}"

        def planned():
            """A plan of the template waits, is approved, applied and cleared. The protection waits for all of that, and nothing is red."""
            branches, out = self.run_with(*there, 1, self.row(TEMPLATE), days=built)
            self.assertEqual(branches, [approve])
            self.assertIn("the template's protection comes back when no plan of it waits and no approval stands", out)
            self.merge(approve)
            self.assertEqual(self.run_with(*there, 1, days=built)[0], [], "approved, and being applied")
            self.assertEqual(self.run_with(*there, 1, days=built, clear=[f"relay-agent-vm/{TEMPLATE}"])[0], [clear])
            self.merge(clear)

        def sources(change):
            path = self.root / site.INPUTS
            text, count = change(path.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            path.write_bytes(text.encode())

        def rendered():
            return yaml.safe_load((self.root / site.SITE_VALUES).read_text(encoding="utf-8"))["data"]

        self.built_from(1)
        there, built = ("template", "relay-agent-host-1"), self.days()
        # 1. the protection goes. The automation offers it back once that plan is cleared: this request waits for the new template
        before = rendered()
        sources(lambda text: review.PROTECTION.subn(r"\1false", text))
        self.pull("a person takes the protection off")
        self.assertEqual({key for key, value in rendered().items() if value != before[key]}, {"protection"})
        planned()
        self.assertEqual(self.run_with(*there, 1, days=(None, None))[0], [], "a report that says no day yet")
        self.assertEqual(self.run_with(*there, 1, days=built)[0], [review.PROTECTION_BRANCH])
        # 2. the three lines of the Ubuntu image: an input of the build VM changes, and its release does not
        before = rendered()
        newer = {"url": "https://cloud-images.ubuntu.com/releases/noble/release-20270131/ubuntu-24.04-server-cloudimg-amd64.img",
                 "sha256": "c" * 64, "file_name": "ubuntu-24.04-server-cloudimg-amd64-20270131.qcow2"}
        for key, value in newer.items():
            sources(lambda text: re.subn(rf"(?m)^(image:\n(?:(?:  .*)?\n)*?  {key}: ).*$", rf"\g<1>{value}", text))
        self.pull("a person names a newer Ubuntu image")
        self.assertEqual({key: value for key, value in rendered().items() if value != before[key]},
                         {f"image_{key}": value for key, value in newer.items()})
        self.assertEqual(site.stale(self.root, site.Behind(site.Git(self.root)))[1], [])
        # The request that is open closes by itself, because its merge would change what the plan is approved for, and says why.
        planned()
        self.assertTrue([text for text in self.forge.comments
                         if "or something else goes before it." in text and "protection comes back when no plan of it waits" in text])
        # 3. nothing while it is built, also before a run has seen the new VM: the report still says `template`, with the old day
        branches, out = self.run_with(*there, 1, days=built)
        self.assertEqual(branches, [])
        self.assertIn("image: main names the Ubuntu image of 2027-01-31, the last report is of a template with others", out)
        self.assertEqual(self.run_with("building", "relay-agent-host-1", 1, days=built)[0], [])
        # Then the protection comes back by the automation's request.
        self.assertEqual(self.days(), ("2027-01-31", built[1]))
        self.assertEqual(self.run_with(*there, 1, days=self.days())[0], [review.PROTECTION_BRANCH])
        self.merge(review.PROTECTION_BRANCH)
        self.assertEqual(self.recorded(), ("relay-agent-host-1", True))

    def test_the_protection_waits_for_the_packages_that_main_asks_for_as_well(self):
        """The one line `apt_snapshot` makes another image too, with the Ubuntu image that the last one had."""
        self.built_from(1)
        there, built, path = ("template", "relay-agent-host-1"), self.days(), self.root / site.INPUTS
        text = review.PROTECTION.sub(r"\1false", path.read_text(encoding="utf-8"))
        text, count = re.subn(r"(?m)^(  apt_snapshot: ).*$", r"\g<1>20261224T000000Z", text)
        self.assertEqual((count, built[1] != "2026-12-24"), (1, True))
        path.write_bytes(text.encode())
        self.pull("a person asks for newer packages, with the protection off")
        branches, out = self.run_with(*there, 1, days=built)
        self.assertEqual(branches, [])
        self.assertIn("image: main names the packages of 2026-12-24, the last report is of a template with others", out)
        self.assertEqual(self.days(), (built[0], "2026-12-24"))
        self.assertEqual(self.run_with(*there, 1, days=(built[0], None))[0], [], "a report that says no such day yet")
        self.assertEqual(self.run_with(*there, 1, days=self.days())[0], [review.PROTECTION_BRANCH])

    def test_a_day_that_the_report_does_not_say_is_waited_for(self):
        """The record of a template from before there were such days says none, or only the one. The next run that finds the template writes
        what is missing. Until then nothing says that the template is the one that main asks for: nothing is offered, and nothing is red."""
        self.built_from(1)
        there, path = ("template", "relay-agent-host-1"), self.root / site.INPUTS
        text, count = re.subn(r"(?m)^(  apt_snapshot: ).*$", r"\g<1>none", review.PROTECTION.sub(r"\1false", path.read_text(encoding="utf-8")))
        self.assertEqual(count, 1)
        path.write_bytes(text.encode())
        self.pull("a person takes the protection off, and main asks for no state")
        ubuntu, packages = self.days()
        self.assertEqual(packages, site.job.NO_SNAPSHOT, "an answer too, which the record has to give")
        self.assertEqual(self.run_with(*there, 1, days=(ubuntu, packages))[0], [review.PROTECTION_BRANCH])
        for missing, days in (("the packages", (ubuntu, None)), ("the packages", (ubuntu, "")), ("the Ubuntu image", (None, packages)),
                              ("the Ubuntu image", (None, None))):
            with self.subTest(days=days):
                branches, out = self.run_with(*there, 1, days=days)  # it asserts the exit status 0
                self.assertEqual(branches, [], "and a request from before closes")
                self.assertIn(f"image: the last report does not say the day of {missing} in the template: its protection waits", out)
        # A word that is no day is not that of the template either. The next run writes the day in its place.
        self.assertEqual(self.run_with(*there, 1, days=(ubuntu, "unknown"))[0], [])
        self.assertEqual(self.run_with(*there, 1, days=(ubuntu, packages))[0], [review.PROTECTION_BRANCH])

    def test_a_request_for_a_newer_cloud_image_that_is_taken_back_brings_the_protection_back(self):
        """Its plan waits, nobody approves it, and its merge is reverted: the request for the approval closes by itself, and the protection
        is offered. With a release of its own in the request, and without one. The check that lets the revert through is in
        test_relay_agent_site.py."""
        self.built_from(1)
        there, approve, path = ("template", "relay-agent-host-1"), f"relay-agent/approve-{TEMPLATE}", self.root / site.INPUTS
        built = self.days()
        path.write_bytes(review.PROTECTION.sub(r"\1false", path.read_text(encoding="utf-8")).encode())
        self.pull("a person takes the protection off")
        before = self.git("rev-parse", "HEAD")
        for release in (None, 2):
            with self.subTest(release=release):
                if release:
                    self.set_facts(**FACTS, image_release_tag=self.host_release(release))
                line = re.compile(r"(?m)^(image:\n(?:(?:  .*)?\n)*?  url: .*/release-)[0-9]{8}/")
                text, count = line.subn(r"\g<1>20270131/", path.read_text(encoding="utf-8"))
                self.assertEqual((count, built[0] != "2027-01-31"), (1, True))
                path.write_bytes(text.encode())
                self.pull("a person names a newer Ubuntu image")
                branches, out = self.run_with(*there, release or 1, self.row(TEMPLATE), days=built)
                self.assertEqual(branches, [approve])
                self.assertIn("its build VM is awaited" if release else "protection comes back when no plan of it waits", out)
                self.git("checkout", "-q", before, "--", ".")
                self.pull("taken back")
                self.assertEqual(self.git("diff", "--name-only", before), "")
                self.assertEqual(self.run_with(*there, release or 1, days=built)[0], [review.PROTECTION_BRANCH])

    def test_what_is_not_known_proposes_nothing_and_closes_nothing(self):
        self.built_from(1)
        self.run_with("failed", "relay-agent-host-1", 1)
        self.assertEqual(self.forge.open_branches(), [review.PROTECTION_BRANCH])
        self.assertEqual(self.run_with(None, None, 1)[0], [review.PROTECTION_BRANCH], "Prometheus did not answer")
        code, _ = self.run_main(self.report(self.row(TEMPLATE), image=None), facts=FACTS, signatures=self.signed)
        self.assertEqual((code, self.forge.open_branches()),
                         (0, [f"relay-agent/approve-{TEMPLATE}", review.PROTECTION_BRANCH]), "a report without the image")
        self.assertEqual(self.run_with("template", "relay-agent-host-1", 1)[0], [], "and now it is known again")

    def test_the_protection_is_not_left_open_beside_an_approval_that_it_would_change(self):
        """Offered while nothing was approved. Merged after an approval it would leave that one for another spec."""
        self.built_from(1)
        failed = {"state": "failed", "release": "relay-agent-host-1", "applied_sequence": 1}
        self.assertEqual(self.run_with("failed", "relay-agent-host-1", 1)[0], [review.PROTECTION_BRANCH])
        approval.set_approval(TEMPLATE, True, self.root / review.IAC)
        self.pull("the template's plan is approved")
        code, out = self.run_main(self.report(image=failed), facts=FACTS, signatures=self.signed)
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("clear it first", out)
        approval.set_approval(TEMPLATE, False, self.root / review.IAC)
        self.pull("and cleared")
        self.assertEqual(self.run_with("failed", "relay-agent-host-1", 1)[0], [review.PROTECTION_BRANCH])

    def test_a_teardown_proposes_neither(self):
        """There the protection goes off for good, by the pull request of the teardown."""
        self.built_from(1)
        flux = self.root / review.FLUX["vm"]
        flux.write_bytes(flux.read_bytes().replace(f"path: ./{review.IAC}/vm\n".encode(), f"path: ./{review.IAC}/teardown/vm\n".encode()))
        text = (self.root / site.INPUTS).read_text(encoding="utf-8")
        (self.root / site.INPUTS).write_bytes(review.PROTECTION.sub(r"\1false", text).encode())
        self.pull("teardown")
        for state in ("template", "failed"):  # the first one with both days that main asks for: nothing but the teardown is in the way
            self.assertEqual(self.run_with(state, "relay-agent-host-1", 1, days=self.days())[0], [], state)


class Parser(unittest.TestCase):
    """The tools read YAML with libyaml where PyYAML has it, and with its own parser where it has not."""
    TOOLS = (approval, site.guards)  # each has a LOADER; the site generator, the network rows and the plan review take the first one's
    #: The files that the tools read by a name of their own.
    NAMED = (site.INPUTS, site.NAMESPACES, site.guards.RELEASE, site.guards.SITE, site.network_rows.EDGE_PINS, site.network_rows.REGISTRY,
             site.network_rows.OPENBAO, *review.FLUX.values())

    def both(self, text):
        """What each parser makes of TEXT: its documents, or that it refuses it."""
        if not hasattr(yaml, "CSafeLoader"):
            if {"CI", "GITEA_ACTIONS"} & set(os.environ):
                self.fail("the PyYAML of a runner needs libyaml: only this comparison shows a file that the two parsers read differently")
            self.skipTest("this PyYAML has no libyaml")
        out = []
        for loader in (yaml.CSafeLoader, yaml.SafeLoader):
            try:
                out.append(repr(list(yaml.load_all(text, Loader=loader))))
            except yaml.YAMLError:
                out.append("refused")
        return out

    def same(self, text, path):
        fast, own = self.both(text)
        self.assertEqual(fast, own, path)
        self.assertNotEqual("refused", own, path)

    def files(self):
        """Every YAML file that one of the tools can read, and the others beside them."""
        files = [ROOT / rel for rel in (*self.NAMED, *site.SOURCES, *site.GENERATED, *site.FLUX_UNITS, *review.REPORTERS,
                                        *(f"{site.CONTROLLER}/{name}" for name in site.CONTROLLER_FILES)) if rel.endswith((".yaml", ".yml"))]
        files += [path for tree in ("kubernetes/apps", "kubernetes/infra") for path in (ROOT / tree).glob("relay-agent-*/**/*.yaml")]
        files += (ROOT / "ansible/host_vars").glob("*.yml")
        return sorted(set(files))

    @staticmethod
    def texts(path):
        """The YAML of a file. In a kustomization each patch is one more: YAML inside YAML, or a file of its own."""
        text = path.read_text(encoding="utf-8")
        yield text
        if path.name == "kustomization.yaml":
            for patch in yaml.safe_load(text).get("patches") or ():
                yield patch["patch"] if "patch" in patch else (path.parent / patch["path"]).read_text(encoding="utf-8")

    def result(self, parser):
        """What the tools say of this tree with PARSER, and every text that they gave it."""
        read = []

        class Loader(parser):
            def __init__(self, text):
                read.append(text)
                super().__init__(text)

        with ExitStack() as patched:
            for tool in self.TOOLS:
                patched.enter_context(mock.patch.object(tool, "LOADER", Loader))
            values, problems = site.stale(ROOT, Pinned())
            return repr((values, problems, approval.state(ROOT / review.IAC), approval.state(ROOT / review.IAC, True),
                         approval.problems(ROOT / review.IAC), review.teardown_live(ROOT))), read

    def test_both_parsers_read_every_file_as_the_same_documents(self):
        files = self.files()
        self.assertGreater(len(files), 60)
        for path in files:
            for text in self.texts(path):
                self.same(text, path)
        # And what the tools really read, in a file that files() does not know too.
        for text in dict.fromkeys(self.result(approval.LOADER)[1]):
            self.same(text, f"a text that begins with {text[:200]!r}")

    def test_a_patch_is_compared_like_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "kustomization.yaml"
            path.write_bytes(b"patches:\n  - patch: |\n      a: 1\n  - path: other.yaml\n")
            (path.parent / "other.yaml").write_bytes(b"b: 2\n")
            self.assertEqual([*self.texts(path)][1:], ["a: 1\n", "b: 2\n"])
        self.same("a: b", "a patch")
        # Both parsers refuse the first one. Only libyaml reads the second, and only PyYAML's own parser the third.
        for text in ("a: b: c", "a:\tb", 'a: "\\ud83d"'):
            with self.assertRaises(self.failureException):
                self.same(text, "a patch")

    def test_without_libyaml_the_comparison_is_red_on_a_runner_and_skipped_elsewhere(self):
        for there, ends in ((["CI"], self.failureException), (["GITEA_ACTIONS"], self.failureException), ([], unittest.SkipTest)):
            with mock.patch.dict(vars(yaml)), mock.patch.dict(os.environ):
                vars(yaml).pop("CSafeLoader", None)
                for name in ("CI", "GITEA_ACTIONS"):
                    os.environ.pop(name, None)
                os.environ.update(dict.fromkeys(there, "true"))
                try:
                    ended = self.both("a: b")
                except (self.failureException, unittest.SkipTest) as error:
                    ended = type(error)
            self.assertIs(ended, ends, there)

    def test_both_parsers_refuse_the_same_and_take_the_last_of_two_equal_keys(self):
        for text in ("a: b: c", "a:\n\t- b", "a: 'b", "a: [b, c", "a: *b", "a: &b 1\nc: &b 2\nd: *b\n  e", "a: !!python/name:os.system", "- a\nb: c",
                     "a: |\n b\nc", "a: \"\\q\"", "{a: b}}", "? [a]\n: b", "a: \x07", "%YAML 9.9\n---\na", "a: b\n c: d", "a: @b", "a: `b"):
            self.assertEqual(["refused"] * 2, self.both(text), text)
        self.assertEqual(["[{'a': 2, 'b': {'c': 4}}]"] * 2, self.both("a: 1\na: 2\nb: {c: 3, c: 4}"))

    def test_the_result_is_the_same_with_and_without_libyaml(self):
        (said, read), (own, read_again) = self.result(approval.LOADER), self.result(yaml.SafeLoader)
        self.assertEqual(said, own)
        self.assertTrue(read == read_again, "the second run did not read what the first one read")
        self.assertEqual([rel for rel in self.NAMED if (ROOT / rel).read_text(encoding="utf-8") not in read], [], "read without LOADER")
        for tool in self.TOOLS:
            self.assertIs(tool.LOADER, getattr(yaml, "CSafeLoader", yaml.SafeLoader))
            with mock.patch.dict(vars(yaml)):
                vars(yaml).pop("CSafeLoader", None)
                spec = importlib.util.spec_from_file_location("without_libyaml", tool.__file__)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            self.assertIs(module.LOADER, yaml.SafeLoader, tool.__name__)


class ForgeHelper(Case):
    def main(self, *args, token=TOKEN):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = forge_api.main([args[0], "--api", "https://forge.example/api/v1", "--repo", "owner/name", *args[1:]],
                                  io.StringIO(token + "\n"), self.forge, self.root)
        self.assertNotIn(TOKEN, out.getvalue())
        return code, out.getvalue()

    def test_an_answer_that_breaks_off_ends_it_with_a_word_and_not_a_trace(self):
        broken = mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"[")
        with mock.patch.object(self.forge, "open", return_value=broken):
            code, out = self.main("withdraw", "--branch", "relay-agent/site-values", "--reason", "done")
        self.assertEqual(code, 1)
        self.assertIn("could not be reached: IncompleteRead", out)

    def test_it_names_itself_and_says_when_the_public_address_refuses_it(self):
        """The forge's public address refuses Python's default client name: HTTP 403, and this one line is the whole answer. A 403 of the
        forge itself has another one, and nothing of that is repeated."""
        words = "withdraw", "--branch", "relay-agent/a", "--reason", "r"
        self.assertEqual(self.main(*words)[0], 0)
        self.assertEqual(self.forge.clients, {"relay-agent-forge/1"})
        for answer, said in ((b"error code: 1010", True), (b"error code: 1010\n", True), (b"error code: 1010 and more", False),
                             (b"error code: 1020\n", False), (b'{"message": "error code: 1010"}', False), (b"", False)):
            def refuse(request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 403, "no", {}, io.BytesIO(answer))

            with self.subTest(answer), mock.patch.object(self.forge, "open", refuse):
                code, out = self.main(*words)
                self.assertEqual(code, 1)
                self.assertIn("the forge answered HTTP 403 for GET /pulls", out)
                self.assertEqual(": error code: 1010, from the forge's public address and not from the forge\n" in out, said, out)
                self.assertEqual(("1010" in out, "1020" in out), (said, False), out)

    def test_propose_refresh_and_withdraw(self):
        body = self.dir / "body.md"
        body.write_text("why\n", encoding="utf-8")
        args = ("propose", "--branch", "relay-agent/site-values", "--title", "t", "--body-file", str(body), "file")
        self.assertEqual(self.main(*args)[0], 1, "a path that is not there")
        for text, want in (("one", "opened"), ("one", "unchanged"), ("two", "updated")):
            (self.root / "file").write_text(text, encoding="ascii")
            code, out = self.main(*args)
            self.assertEqual(code, 0, out)
            self.assertIn(want, out)
        self.assertEqual(len(self.forge.pulls), 1)
        self.assertEqual([path for _, path in self.forge.calls if "/labels" in path], [], "it is to have none, so none is asked for")
        self.assertEqual(self.git("show", "origin/relay-agent/site-values:file"), "two")
        self.assertEqual(self.main("withdraw", "--branch", "relay-agent/site-values", "--reason", "done")[0], 0)
        self.assertEqual((self.forge.open_branches(), self.forge.comments), ([], ["done"]))
        self.assertEqual([call for call in self.forge.calls if call[0] != "GET"][-2:],
                         [("PATCH", "/pulls/1"), ("POST", "/issues/1/comments")], "closed first, whatever ends the run then")
        self.assertEqual(self.main("withdraw", "--branch", "relay-agent/site-values", "--reason", "done")[0], 0)

    def test_the_render_jobs_withdrawal_takes_the_branch_also_when_the_open_ones_cannot_be_listed(self):
        """relay-agent-site-render.yaml withdraws its proposal when main is current, and beside a standing approval."""
        branch, words = "relay-agent/site-values", ("withdraw", "--branch", "relay-agent/site-values", "--reason", "r")
        self.assertEqual(self.propose(branch=branch)[0], 0)
        ref = f"refs/heads/{branch}"
        self.forge.refuse = lambda method, path, body: method == "GET" and path.startswith("/pulls?")
        code, out = self.main(*words)
        self.assertEqual(code, 1, out)
        self.assertIn("the forge answered HTTP 500", out)
        self.assertEqual(self.git("ls-remote", "origin", ref), "", "nothing is left to merge")
        self.assertEqual((self.forge.open_branches(), self.forge.comments), ([branch], []))
        self.forge.refuse = lambda method, path, body: False
        code, out = self.main(*words)
        self.assertEqual((code, self.forge.open_branches(), self.forge.comments), (0, [], ["r"]), out)
        # Neither the repository nor the list answers: the first of the two is what the run says.
        self.git("remote", "set-url", "origin", str(self.dir / "gone"))
        self.forge.refuse = lambda method, path, body: True
        code, out = self.main(*words)
        self.assertEqual(code, 1, out)
        self.assertIn("git ls-remote failed", out)

    def propose(self, text="one", branch="relay-agent/a", *more):
        (self.dir / "body.md").write_text("why\n", encoding="utf-8")
        (self.root / "file").write_text(text, encoding="ascii")
        return self.main("propose", "--branch", branch, "--title", "t", "--body-file", str(self.dir / "body.md"), *more, "file")

    def test_what_the_render_job_proposes_is_open_with_its_label_or_not_at_all(self):
        """relay-agent-site-render.yaml proposes the plan commit by the command line. The review bots never merge what has this label."""
        branch = "relay-agent/site-values"

        def propose(text):
            code, out = self.propose(text, branch, "--label", review.HOLD)
            pulls = [[row["name"] for row in pull["labels"]] for pull in self.forge.pulls.values() if pull["state"] == "open"]
            self.assertEqual(bool(pulls), self.git("ls-remote", "origin", f"refs/heads/{branch}") != "", "a branch without one could be merged")
            return code, pulls, out

        code, pulls, out = propose("one")
        self.assertEqual((code, pulls), (0, [[review.HOLD]]), out)
        self.forge.calls = []
        code, pulls, out = propose("one")
        self.assertEqual((code, pulls), (0, [[review.HOLD]]), out)
        self.assertIn("unchanged", out)
        self.assertEqual({method for method, _ in self.forge.calls}, {"GET"}, "it is there, and nothing is sent again")
        self.forge.pulls[1]["labels"] = []  # somebody took it off
        code, pulls, out = propose("one")
        self.assertEqual((code, pulls), (0, [[review.HOLD]]), out)
        # Only the status of the commit was refused: the pull request is as it should be, and stays.
        self.forge.refuse = lambda method, path, body: path.startswith("/statuses/")
        code, pulls, out = propose("two")
        self.assertEqual((code, pulls), (1, [[review.HOLD]]), out)
        self.assertIn("its commit has no status", out)
        for title, said, change in (*NOT_LABELLED, ("the labels cannot be read", "HTTP 500 for GET /labels", {
                "refuse": lambda method, path, body: method == "GET" and path.startswith("/labels?")})):
            with self.subTest(title):
                self.forge = FakeForge()
                self.assertEqual(propose("three")[:2], (0, [[review.HOLD]]))
                self.forge.pulls[1]["labels"] = []
                vars(self.forge).update(change)
                code, pulls, out = propose("four")
                self.assertEqual((code, pulls), (1, []), out)
                self.assertIn(said, out)
        # One that has its label needs none: it stays as it is when the labels cannot be read, and is brought up to date.
        self.forge = FakeForge()
        self.assertEqual(propose("five")[:2], (0, [[review.HOLD]]))
        head = self.git("ls-remote", "origin", f"refs/heads/{branch}")
        self.forge.calls, self.forge.refuse = [], lambda method, path, body: "/labels" in path
        code, pulls, out = propose("five")
        self.assertEqual((code, pulls, list(self.forge.pulls)), (0, [[review.HOLD]], [1]), out)
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{branch}"), head)
        code, pulls, out = propose("six")
        self.assertEqual((code, pulls, list(self.forge.pulls)), (0, [[review.HOLD]], [1]), out)
        self.assertEqual([path for _, path in self.forge.calls if "/labels" in path], [])
        # A step that is needed closes it, and another run opens it again.
        self.forge.refuse = lambda method, path, body: method == "PATCH" and "title" in body
        code, pulls, out = propose("seven")
        self.assertEqual((code, pulls), (1, []), out)
        self.forge.refuse = lambda method, path, body: False
        code, pulls, out = propose("seven")
        self.assertEqual((code, pulls), (0, [[review.HOLD]]), out)

        def after(method, path):  # somebody takes the label off when the open ones were read for the first time
            if path.startswith("/pulls?") and path.endswith("&page=2"):
                self.forge.pulls[2]["labels"], self.forge.after = [], lambda method, path: None

        self.forge.after = after
        code, pulls, out = propose("eight")
        self.assertEqual((code, pulls), (0, [[review.HOLD]]), out)
        self.forge = FakeForge()
        self.forge.deaf = True
        code, pulls, out = propose("five")
        self.assertEqual((code, pulls), (1, []), out)
        self.assertIn("without no-automerge", out)

    def test_a_status_that_was_lost_is_posted_by_the_next_run_and_once(self):
        self.forge.down = ["POST /statuses/"]
        self.assertEqual(self.propose()[0], 1)
        self.assertEqual((self.forge.open_branches(), self.forge.statuses), (["relay-agent/a"], []))
        head = self.git("rev-parse", "refs/heads/relay-agent/a", at=self.origin)
        for _ in range(3):
            code, out = self.propose()
            self.assertEqual(code, 0, out)
            self.assertIn("unchanged", out)
            self.assertEqual([(commit, body["context"]) for commit, body in self.forge.statuses], [(head, forge_api.CHECK_CONTEXT)])

    def test_a_branch_that_moves_while_it_is_withdrawn_stays(self):
        """What was there when the proposal was closed is what may go: a commit that came since was looked at by nobody."""
        self.assertEqual(self.propose()[0], 0)
        ref = "refs/heads/relay-agent/a"
        moved = self.git("commit-tree", self.git("rev-parse", f"{ref}^{{tree}}", at=self.origin), "-p",
                         self.git("rev-parse", ref, at=self.origin), "-m", "somebody else", at=self.origin)

        def after(method, path):
            if (method, path) == ("PATCH", "/pulls/1"):
                self.git("update-ref", ref, moved, at=self.origin)

        self.forge.after = after
        self.assertEqual(self.main("withdraw", "--branch", "relay-agent/a", "--reason", "r")[0], 1)
        self.assertEqual((self.forge.open_branches(), self.git("rev-parse", ref, at=self.origin)), ([], moved))

    def test_a_short_page_is_not_the_last_one(self):
        self.forge.pulls = {n: {"number": n, "state": "open", "title": "x", "body": "", "labels": [],
                                "head": {"ref": f"feature/{n}", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1}} for n in range(1, 32)}
        self.forge.labels = [{"id": n, "name": f"label-{n}"} for n in range(1, 41)]
        self.assertEqual(self.propose()[0], 0)
        self.assertEqual(self.propose("two")[0], 0)
        self.assertEqual(len(self.forge.pulls), 32, "it finds its own pull request again on the second page")
        forge = forge_api.Forge("https://forge.example/api/v1", "owner/name", TOKEN, self.forge)
        self.assertEqual((forge.label_ids(["label-40"]), len(self.forge.labels)), ([40], 40), "it makes no second label")

    def test_none_is_missed_when_another_one_closes_while_the_list_is_read(self):
        """The first one of the second page then moves up to the page that was read before, and is on neither."""
        forge = forge_api.Forge("https://forge.example/api/v1", "owner/name", TOKEN, self.forge)

        def read(size, count, closing=0):
            """Which branches are found, and after how many readings. The tool's own one is the first after SIZE others, or the
            last of COUNT. In each of the first CLOSING readings another one closes when the first page was served."""
            own, left = min(size + 1, count), iter(range(1, closing + 1))
            self.forge.page_size, self.forge.calls = size, []
            self.forge.pulls = {n: {"number": n, "state": "open", "base": {"ref": "main", "repo_id": 1},
                                    "head": {"ref": "relay-agent/a" if n == own else f"feature/{n}", "repo_id": 1}} for n in range(1, count + 1)}

            def after(method, path):
                number = next(left, None) if path.endswith("&page=1") else None
                if number is not None:
                    self.forge.pulls[number]["state"] = "closed"
            self.forge.after = after
            return sorted(forge.open_pulls()), sum(path.endswith("&page=1") for _, path in self.forge.calls)

        found = ["relay-agent/a"]
        self.assertEqual(read(30, 40, closing=1), (found, 3))
        self.assertEqual(read(30, 40), (found, 2))
        self.assertEqual(read(50, 51, closing=1), (found, 3), "one full page, and the next one is empty by then")
        self.assertEqual(read(50, 49, closing=1), (found, 1), "a page that is not full is the whole list")
        self.assertEqual(read(50, 51, closing=2), (found, 3), "the third reading is such a page, whatever the second one said")
        with self.assertRaisesRegex(forge_api.Problem, "changed at each of three readings"):
            read(30, 40, closing=3)

    def test_a_proposal_keeps_its_head_until_it_changes_or_main_touches_its_file(self):
        body = self.dir / "body.md"
        head = lambda: self.git("rev-parse", "refs/heads/relay-agent/a", at=self.origin)

        def propose(text, title="t", why="why"):
            self.git("reset", "-q", "--hard", "main")
            body.write_text(why + "\n", encoding="utf-8")
            (self.root / "file").write_text(text, encoding="ascii")
            code, out = self.main("propose", "--branch", "relay-agent/a", "--title", title, "--body-file", str(body), "file")
            self.git("reset", "-q", "--hard", "main")
            self.assertEqual(code, 0, out)
            return head()

        def main_has(path, text):
            (self.root / path).write_text(text, encoding="ascii")
            self.commit()

        main_has("file", "zero\n")
        first = propose("one\n")
        main_has("other", "main moved")
        self.assertEqual(propose("one\n", why="another commit of main in the text"), first)
        self.assertIn("another commit of main", self.forge.pulls[1]["body"], "the text is brought up to date all the same")
        main_has("file", "zero and a half\n")
        second = propose("one\n")
        self.assertNotEqual(second, first, "main touched the file: the old commit would conflict")
        self.assertEqual(self.git("rev-parse", f"{second}^", at=self.origin), self.git("rev-parse", "main"))
        third = propose("two\n")
        self.assertNotEqual(third, second)
        fourth = propose("two\n", title="another title")
        self.assertNotEqual(fourth, third)
        # The same change on a commit that is not of main, or with a commit in between, is not this tool's proposal.
        tree = self.git("rev-parse", f"{fourth}^{{tree}}", at=self.origin)
        for parents in ((), ("-p", fourth)):
            foreign = self.git("commit-tree", tree, *parents, "-m", "another title", at=self.origin)
            self.git("update-ref", "refs/heads/relay-agent/a", foreign, at=self.origin)
            self.assertNotEqual(propose("two\n", title="another title"), foreign)
        self.assertEqual(self.forge.open_branches(), ["relay-agent/a"])

    def test_it_writes_no_name_of_a_check_that_main_requires(self):
        """Anybody who may write code can post any name; a green one from the job would say that checks ran which did not."""
        self.assertFalse(forge_api.CHECK_CONTEXT.endswith("(pull_request)"))
        names = [path.stem for path in (ROOT / ".gitea/workflows").glob("*.y*ml")]
        self.assertIn("script-tests", names)
        for name in ("relay_agent_forge.py", "relay_agent_plan_review.py"):
            text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertEqual(text.count("/statuses/"), int(name == "relay_agent_forge.py"))
            for check in ("script-tests", "manifests /", "rules-lint", "(pull_request)"):
                self.assertNotIn(check, text)

    def test_only_its_own_branches_and_never_an_empty_change(self):
        (self.root / "file").write_text("x", encoding="ascii")
        body = self.dir / "body.md"
        body.write_text("why\n", encoding="utf-8")
        for branch in ("main", "relay-agent/../main", "feature/x", "relay-agent/", "relay-agent/X"):
            self.assertEqual(self.main("propose", "--branch", branch, "--title", "t", "--body-file", str(body), "file")[0], 1)
            self.assertEqual(self.main("withdraw", "--branch", branch, "--reason", "r")[0], 1)
        self.assertEqual(self.main("propose", "--branch", "relay-agent/a", "--title", "t", "--body-file", str(body),
                                   site.INPUTS)[0], 1)
        self.assertEqual((self.forge.calls, self.git("ls-remote", "origin", "refs/heads/relay-agent/*")), ([], ""))

    def test_a_missing_token_and_a_plain_http_forge_are_refused(self):
        self.assertEqual(self.main("withdraw", "--branch", "relay-agent/a", "--reason", "r", token="")[0], 1)
        with self.assertRaises(forge_api.Problem):
            forge_api.Forge("http://forge.example/api/v1", "owner/name", TOKEN)

    def test_there_is_no_way_to_merge(self):
        for name in ("relay_agent_forge.py", "relay_agent_plan_review.py"):
            text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"/merge|\"merge\"|refs/heads/main")


if __name__ == "__main__":
    unittest.main()
