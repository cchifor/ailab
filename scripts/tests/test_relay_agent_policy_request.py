"""The policy of Relay's agents as two pull requests: composed, checked, and brought back with its signature (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_policy_request -v

Offline: a copy of the tree in which the pairing is on and a site is approved, a stand-in for the hub's program `vm seed`, and an object that
stands for the forge's API. NO KEY IS MADE HERE: what is signed is signed with the published sample of RFC 8032 (test_relay_agent_fleet_policy.py).
"""
import contextlib
import copy
import datetime
import io
import json
import pathlib
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_policy_request as tool  # noqa: E402
import relay_agent_policy_signer as signer  # noqa: E402
import relay_agent_report as report_api  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_site as site_values  # noqa: E402
import relay_guest_release as made  # noqa: E402
import test_relay_agent_policy_signer as in_the_cluster  # noqa: E402 - the module, so that its tests do not run here too
from relay_agent_unset import LIMITS  # noqa: E402
from test_relay_agent_fleet_policy import SAMPLES, pem, sample_forms, sign  # noqa: E402
from test_relay_agent_plan_review import TOKEN, FakeForge  # noqa: E402
from test_relay_agent_runtime import ENCRYPTED, Tree  # noqa: E402

NOW = datetime.datetime(2026, 2, 1, 15, 30, tzinfo=datetime.timezone.utc)
MORNING, DAY = datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc), datetime.timedelta(days=1)
API = ("--api", "https://forge.invalid/api/v1", "--repo", "owner/name")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class Clone(unittest.TestCase):
    """Merge C has run and the site is approved, as a clone with a forge. Without its policy, which the tests make."""

    def setUp(self):
        self.tree = Tree()
        self.tree.__enter__()
        self.addCleanup(self.tree.__exit__)
        self.root, tree = self.tree.root, self.tree
        tree.state()
        tree.fill()
        tree.write(fleet.PUBLIC, pem(SAMPLES[0][0]))
        tree.include("relay-vm-sites", "relay-vm-site-approvals")
        tree.network(True)
        for unit in (runtime.APPLIER_UNIT, runtime.UNIT, pairing.SWITCH):
            tree.sub(unit, r"(?m)^  suspend: \w+$", "  suspend: false")
        tree.looking(True)
        tree.render()
        tree.approve()
        tree.render()
        (self.root / tool.CONNECTIONS).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / tool.CONNECTIONS, self.root / tool.CONNECTIONS)
        self.assertEqual(runtime.check(self.root)[0], [])
        self.origin = pathlib.Path(tree.tmp.name + "-origin")
        self.origin.mkdir()
        self.addCleanup(shutil.rmtree, self.origin, True)
        self.git("init", "-q", "--bare", "-b", "main", at=self.origin)
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", str(self.origin))
        self.commit()
        self.fake, self.ran = FakeForge(), []

    def git(self, *args, at=None):
        return subprocess.run(["git", "-C", str(at or self.root), *args], check=True, capture_output=True, text=True).stdout.strip()

    def save(self):
        """A commit on the branch of the tree."""
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "main")

    def commit(self):
        """A merge into main."""
        self.save()
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")

    def join(self, branch):
        """BRANCH merged into the one of the tree."""
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "--no-ff", "-m", "x", branch)

    def program(self, change=lambda found: None, code=0, text=None):
        """The hub's program, whose answer CHANGE changes, or another TEXT in its place."""
        def run(command, **_):
            self.ran.append(command)
            found = json.loads(made.hub_says(command).stdout)
            change(found)
            return subprocess.CompletedProcess(command, code, json.dumps(found, indent=2) + "\n" if text is None else text, "usage: ...")
        return run

    def compose(self, now=NOW, run=None, last=0):
        return tool.compose(self.root, now, last, run or self.program())

    def write(self, policy):
        self.tree.write(fleet.REQUEST, fleet.pretty(policy))

    def head(self, branch):
        """(the commit, the policy in it) of the open proposal of BRANCH."""
        self.git("fetch", "-q", "origin", branch)
        return self.git("rev-parse", "FETCH_HEAD"), json.loads(self.git("show", f"FETCH_HEAD:{fleet.REQUEST}"))

    def reported(self, report):
        """REPORT is what the cluster says of the signature, or the error."""
        self.asked = mock.Mock(**{"return_value" if isinstance(report, dict) else "side_effect": report})
        return mock.patch.object(report_api, "fetch_json", self.asked)

    def signed_by_the_cluster(self, request):
        return {"version": 1, "epoch": request["epoch"], "digest": fleet.digest(request), "signature": sign(fleet.message(request)), "key_version": 1,
                "commit": "e" * 40}

    def main(self, *argv, now=NOW, run=None, report=signer.NOTHING, key=report_api.Problem("HTTP 503")):
        """KEY: the public half as the cluster reports it, or the error."""
        self.fetch = mock.Mock(**{"return_value" if isinstance(key, bytes) else "side_effect": key})
        with self.reported(report), mock.patch.object(report_api, "fetch", self.fetch), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = tool.main(list(argv), stdin=io.StringIO(TOKEN + "\n"), opener=self.fake, root=self.root, now=now, run=run or self.program())
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".relay")], [], "nothing is left behind")
        return code, out.getvalue() + err.getvalue()

    def proposed(self, branch):
        """(the changed files, the text, the title) of the open pull request of BRANCH."""
        self.git("fetch", "-q", "origin", branch)
        (pull,) = [pull for pull in self.fake.pulls.values() if (pull["head"]["ref"], pull["state"]) == (branch, "open")]
        self.assertEqual([label["name"] for label in pull["labels"]], ["no-automerge"])
        return self.git("diff", "--name-only", "main", "FETCH_HEAD").split(), pull["body"], pull["title"]

    def merge(self, branch):
        self.git("fetch", "-q", "origin", branch)
        self.git("merge", "-q", "--ff-only", "FETCH_HEAD")
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")
        for pull in self.fake.pulls.values():
            if pull["head"]["ref"] == branch:
                pull["state"] = "closed"


class Compose(Clone):
    def test_the_whole_policy(self):
        """Every member of it, from its one source."""
        self.assertEqual(self.compose(), {
            "schema": "relay.standard-fleets/v1", "epoch": 1, "validFrom": fleet.milliseconds(MORNING),
            "expiresAt": fleet.milliseconds(MORNING + 14 * DAY), "runExpiresAt": fleet.milliseconds(MORNING + 15 * DAY),
            "installations": [{
                "tenantId": "00000000-0000-4000-8000-000000000001", "installationId": fleet.installation_of("k" * 43), "ownerId": LIMITS["owner"],
                "maxFleets": 1, "maxAgents": 1, "maxLifetimeSeconds": 28800, "turnMinutes": 120, "maxUses": 40, "maxReplacements": 3,
                "allowNewBus": True, "maxBuses": 20, "busIds": [],
                "templates": [{"templateId": "22222222-2222-4222-8222-222222222222", "templateDigest": "a" * 64, "inferenceDigest": "b" * 64,
                               "runtimeImage": "registry.example.invalid/relay/worker@sha256:" + "c" * 64, "tokenLimit": 1000000000,
                               "profile": "devvm-standard-v1"}]}]})
        (command,) = self.ran
        image = pairing.hub(self.root)[0]
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertEqual(command[command.index(image):], [image, "node", "dist/scripts/fleet-funding.js", "vm", "seed", "00000000-0000-4000-8000-000000000001",
                                                          fleet.installation_of("k" * 43), site_values.PROFILE])
        self.assertEqual([command[at + 1] for at, word in enumerate(command) if word == "--env"],
                         ["RELAY_VM_SITE_FILE=/work/site.json", "RELAY_ROUTER_CONNECTIONS_FILE=/work/connections.json"])
        self.assertTrue(command[command.index("--volume") + 1].endswith(":ro"))

    def test_the_limits_are_those_of_the_site_and_have_one_form(self):
        self.assertEqual({"owner", "starts_for_days", "runs_on_days", *tool.LIMITS.values()}, set(site_values.INPUT_SHAPES[tool.SECTION]))
        self.assertEqual(set(tool.LIMITS), set(fleet.LIMITS))
        for member, name in tool.LIMITS.items():
            kind, bounds = site_values.INPUT_SHAPES[tool.SECTION][name]
            fine = fleet.LIMITS[member][0]
            if kind is bool:
                self.assertTrue(fine(True) and fine(False) and not fine(1), name)
            else:
                self.assertEqual([fine(value) for value in (bounds[0] - 1, *bounds, bounds[1] + 1)], [False, True, True, False], name)
        days = [site_values.INPUT_SHAPES[tool.SECTION][name][1][1] for name in ("starts_for_days", "runs_on_days")]
        self.assertEqual(days, [fleet.MAX_DAYS, fleet.MAX_RUN_ON_DAYS])

    def test_the_shortest_time_can_be_proposed_and_signed_on_the_whole_of_its_first_day(self):
        shortest, late = site_values.INPUT_SHAPES[tool.SECTION]["starts_for_days"][1][0], MORNING + DAY - datetime.timedelta(minutes=1)
        self.tree.limits(starts_for_days=shortest)
        policy = self.compose(late)
        self.assertEqual(policy["expiresAt"], fleet.milliseconds(MORNING + shortest * DAY))
        approved, key = {fleet.APPROVALS: self.tree.read(fleet.APPROVALS)}, fleet.key_of(self.tree.read(fleet.PUBLIC))
        self.assertTrue(signer.wanted(policy, approved, [], key, late), "the signer takes it")
        # With one day less both refuse it, so site.yaml takes no shorter one.
        shorter = {**policy, "expiresAt": policy["expiresAt"] - 86_400_000}
        self.assertIn("less than half", "".join(fleet.problems_of_the_dates(shorter, late)))
        with self.assertRaisesRegex(signer.Refused, "less than half"):
            signer.wanted(shorter, approved, [], key, late)
        self.tree.limits(starts_for_days=shortest - 1)
        with self.assertRaisesRegex(site_values.Problem, f"starts_for_days must be {shortest} to"):
            self.compose(late)

    def test_nothing_is_written_while_the_owner_has_not_said_a_limit(self):
        for name in LIMITS:
            self.tree.limits(**{name: None})
            with self.assertRaisesRegex(tool.Problem, f"the owner has not said {name}$"):
                self.compose()
        self.assertEqual(self.ran, [], "and the hub's program is not asked")

    def test_an_answer_that_is_none(self):
        """Called in a way it does not expect, the program prints nothing and ends with 0."""
        def twice(found):
            found.update(installationId="11111111-1111-4111-8111-111111111111")

        def a_member_twice(command, **_):
            """The good answer, which the last one of the two names makes."""
            return subprocess.CompletedProcess(command, 0, made.hub_says(command).stdout.replace("{", '{"tokenLimit": 5000,', 1), "")
        for what, run in (("nothing, and exit 0", self.program(text="")), ("a refusal", self.program(code=1, text="")),
                          ("an answer, and exit 1", self.program(code=1)), ("a member less", self.program(lambda found: found.pop("tokenLimit"))),
                          ("a member more", self.program(lambda found: found.update(budgetId="x"))), ("another site", self.program(twice)),
                          ("another tenant", self.program(lambda found: found.update(tenantId="x"))),
                          ("another size", self.program(lambda found: found.update(sizeProfile="big"))),
                          ("a member twice", a_member_twice), ("no object", self.program(text="[]\n")),
                          ("no docker", mock.Mock(side_effect=FileNotFoundError()))):
            with self.subTest(what), self.assertRaisesRegex(tool.Problem, "`vm seed` (gave no answer for this site|did not run)"):
                self.compose(run=run)
        for what, change, said in (("another runtime", {"runtimeDigest": "0" * 64}, "another runtime than the site file"),
                                   ("a limit on tokens", {"tokenLimit": 5000}, "tokenLimit must be"),
                                   ("an image by its tag", {"runtimeImage": "registry.example.invalid/relay/worker:1"}, "runtimeImage must be")):
            with self.subTest(what), self.assertRaisesRegex(tool.Problem, said):
                self.compose(run=self.program(lambda found, change=change: found.update(change)))

    def test_the_epoch_is_above_every_one_so_far(self):
        self.write({**self.compose(), "epoch": 7})
        self.assertEqual([self.compose(last=last)["epoch"] for last in (0, 6, 7, 11)], [8, 8, 8, 12])

    def test_no_site_is_approved(self):
        self.tree.approve(None)
        with self.assertRaisesRegex(tool.Problem, "approves 0 sites"):
            self.compose()


#: Of a change that touches none of the three files.
NEITHER = (0, "relay_agent_policy_request: OK (this change brings neither a policy nor a key)\n")
ALL = ("check", "--with-the-hub", "--with-the-cluster")  # as the workflow runs it


class Check(Clone):
    def test_a_policy_of_main_is_asked_nothing(self):
        self.assertEqual(self.main(*ALL), NEITHER)
        self.write(self.compose())
        self.commit()
        # A year later: its dates are over, and that is no reason for main to turn red.
        self.assertEqual(self.main(*ALL, now=NOW + 365 * DAY), NEITHER)
        self.assertEqual(len(self.ran), 1)

    def test_a_change_that_began_before_a_newer_policy_is_asked_nothing_about_it(self):
        """What is checked is the head of the branch and not the merge: its files are those of main at which it began, and the merge keeps the
        newer ones."""
        policy = self.compose()
        self.write(policy)
        self.commit()
        self.git("checkout", "-q", "-b", "change")
        self.tree.write("another-file.txt", "x\n")
        self.save()
        self.git("checkout", "-q", "main")
        self.write({**policy, "epoch": 3})
        self.tree.write(fleet.PUBLIC, pem(SAMPLES[1][0]))
        self.commit()
        self.git("checkout", "-q", "change")
        self.assertEqual(self.main(*ALL), NEITHER)
        # One that brings a policy is compared with main as it is now, and not as it was.
        for epoch, code in ((2, 1), (3, 1), (4, 0)):
            self.write({**self.compose(NOW - DAY), "epoch": epoch})
            self.save()
            ended, said = self.main("check")
            self.assertEqual((ended, f"epoch {epoch} is not above 3" in said), (code, bool(code)), said)
        self.write({**policy, "epoch": 3})
        self.save()
        self.assertEqual(self.main("check"), NEITHER, "it is the file of main")

    def test_a_broken_policy_on_main_keeps_no_other_change_from_its_merge(self):
        """Above all not the one that stops the signer. The file is asked about when it comes in, and the change that repairs it passes."""
        good = self.compose()
        for form in ("a member twice", "other white space"):
            with self.subTest(form):
                self.tree.write(fleet.REQUEST, sample_forms(fleet.pretty(good))[form])
                self.tree.suspend(runtime.SIGNER, False)
                self.assertEqual(self.main("check")[0], 1)
                self.commit()
                self.tree.suspend(runtime.SIGNER, True)
                self.assertEqual((self.main(*ALL), runtime.check(self.root)[0]), (NEITHER, []))
                self.write(good)
                self.assertEqual(self.main(*ALL)[0], 0)

    def test_a_repair_of_the_form_alone_is_asked_all_but_its_epoch(self):
        """Main has the same policy in a form that the signer refuses, so it is signed after this merge only."""
        policy = self.compose()
        self.tree.write(fleet.REQUEST, sample_forms(fleet.pretty(policy))["another order"])
        self.commit()
        self.write(policy)
        self.assertEqual(self.main("check", "--with-the-hub")[0], 0)
        self.assertIn("less than half", self.main("check", now=NOW + 7 * DAY)[1])
        other = self.program(lambda found: found.update(templateDigest="d" * 64))
        self.assertIn("templateDigest: not what this tool writes", self.main("check", "--with-the-hub", run=other)[1])
        self.tree.limits(max_uses=10)
        self.assertIn("maxUses is 40", self.main("check")[1])

    def test_a_new_one_has_one_form(self):
        """What the owner reads in the pull request is what is signed."""
        for form, text in sample_forms(fleet.pretty(self.compose())).items():
            with self.subTest(form):
                self.tree.write(fleet.REQUEST, text)
                code, said = self.main("check")
                self.assertEqual(code, 1)
                self.assertRegex(said, "a member is there twice|has a carriage return|is not written as scripts/relay_agent_policy_request.py writes it")

    def test_a_new_one_is_what_this_tool_writes(self):
        policy = self.compose()
        self.write(policy)
        self.assertIn("the hub's own program was not asked", self.main("check")[1])
        self.assertEqual(self.main("check", "--with-the-hub"), (0, "relay_agent_policy_request: OK (the policy of epoch 1 is new)\n"))
        self.assertEqual(self.main("check", "--with-the-hub", now=NOW + 5 * DAY)[0], 0, "merged some days later")
        self.assertIn("less than half", self.main("check", now=NOW + 7 * DAY)[1])
        other = copy.deepcopy(policy)
        other["installations"][0]["templates"][0]["templateDigest"] = "d" * 64
        self.write(other)
        self.assertEqual(self.main("check")[0], 0, "only the hub's program can say that")
        code, said = self.main("check", "--with-the-hub")
        self.assertEqual((code, "templateDigest: not what this tool writes" in said), (1, True), said)

    def test_a_limit_that_the_site_does_not_say(self):
        for member, value in (("maxUses", 41), ("maxBuses", 256), ("allowNewBus", False), ("turnMinutes", 720), ("maxReplacements", 4),
                              ("maxLifetimeSeconds", 604800), ("ownerId", "33333333-3333-4333-8333-333333333333")):
            policy = self.compose()
            policy["installations"][0][member] = value
            self.write(policy)
            code, said = self.main("check")
            self.assertEqual((code, f"{member} is {value!r}" in said), (1, True), said)
        # Left out, Relay would put a number of its own there.
        for member in ("maxUses", "maxBuses"):
            policy = self.compose()
            del policy["installations"][0][member]
            self.write(policy)
            self.assertIn(f"its site has no {member}", self.main("check")[1])

    def test_longer_than_the_owner_said(self):
        policy = self.compose()
        self.write({**policy, "expiresAt": policy["expiresAt"] + 1, "runExpiresAt": policy["runExpiresAt"] + 1})
        self.assertIn("expiresAt, runExpiresAt: not what this tool writes", self.main("check", "--with-the-hub")[1])

    def test_an_epoch_that_does_not_go_up(self):
        first = self.compose()
        self.write({**first, "epoch": 5})
        self.commit()
        changed = copy.deepcopy(first)
        self.tree.limits(max_uses=10)
        changed["installations"][0]["maxUses"] = 10
        for epoch, code in ((5, 1), (4, 1), (6, 0)):
            self.write({**changed, "epoch": epoch})
            ended, said = self.main("check")
            self.assertEqual((ended, f"epoch {epoch} is not above 5" in said), (code, bool(code)), said)
        self.write({**first, "epoch": 3})
        self.assertIn("each change is a higher one, also one that goes back", self.main("check")[1])

    def test_main_that_cannot_be_read_is_no_answer(self):
        self.write(self.compose())
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertIn("what is new in this change is not known", self.main("check")[1])


class AgainstMain(Clone):
    """What the files of a change cannot say by themselves: whether a signed policy and the key are those of main."""

    def signed(self, policy):
        """What the pull request relay-agent/fleet-policy holds -> the text of the signed file."""
        tool.put_signed(self.root, policy, sign(fleet.message(policy)))
        return self.tree.read(fleet.SIGNED)

    def test_an_older_signed_policy_is_the_file_of_main_or_none(self):
        policy = self.compose()
        self.write(policy)
        self.commit()
        first = self.signed(policy)
        self.assertEqual(self.main("check")[0], 0, "the epoch of the request")
        self.commit()
        self.write({**policy, "epoch": 2})
        self.assertEqual(self.main("check"), (0, "relay_agent_policy_request: OK (the policy of epoch 2 is new; the hub's own program was not asked)\n"),
                         "between the two merges the older one stays")
        self.commit()
        # Another policy of that epoch with a valid signature: main's file is what stays.
        self.signed({**policy, "runExpiresAt": policy["runExpiresAt"] + 1})
        self.assertIn("of epoch 1 and is not the file of main", self.main("check")[1])
        for form, text in sample_forms(first).items():
            with self.subTest(form):
                self.tree.write(fleet.SIGNED, text)
                self.assertRegex(self.main("check")[1], "a member is there twice|has a carriage return|is not written as")
        self.signed({**policy, "epoch": 2})
        self.assertEqual(self.main("check")[0], 0)
        self.commit()
        # Epoch 1 again, with its good signature. The files fit each other, the hub would take it, and only main says that it is not the last one.
        self.tree.write(fleet.SIGNED, first)
        self.tree.render()
        self.assertEqual(runtime.check(self.root)[0], [])
        code, said = self.main("check", "--with-the-hub")
        self.assertEqual((code, "of epoch 1 and is not the file of main" in said), (1, True), said)
        self.assertEqual(self.ran[1:], [], "and the hub's program is not asked")

    def test_a_signature_that_comes_after_a_newer_request_is_too_late(self):
        """The files of the change fit each other. Main asks for a newer policy since it began."""
        policy = self.compose()
        self.write(policy)
        self.commit()
        self.git("checkout", "-q", "-b", "change")
        self.signed(policy)
        self.save()
        self.assertEqual(self.main("check"), (0, "relay_agent_policy_request: OK (the signed policy of epoch 1 is new)\n"))
        self.git("checkout", "-q", "main")
        self.write({**policy, "epoch": 2})
        self.commit()
        self.git("checkout", "-q", "change")
        code, said = self.main("check")
        self.assertEqual((code, "While the policy of epoch 2 waits for its signature" in said), (1, True), said)

    def test_a_signature_is_for_the_request_that_holds_after_the_merge(self):
        """The files of the change fit each other, and its signature is good. Since it began, main took the request back, or has another one of
        the same epoch."""
        none, policy = self.tree.read(fleet.REQUEST), self.compose()
        self.write(policy)
        self.commit()
        self.git("checkout", "-q", "-b", "change")
        self.signed(policy)
        self.save()
        self.assertEqual(self.main("check")[0], 0)
        for text, said in ((none, "is new, and main asks for no policy"),
                           (fleet.pretty({**policy, "runExpiresAt": policy["runExpiresAt"] + 1}), "is another policy than the request of main")):
            with self.subTest(said):
                self.git("checkout", "-q", "main")
                self.tree.write(fleet.REQUEST, text)
                self.commit()
                self.git("checkout", "-q", "change")
                self.assertEqual(runtime.check(self.root)[0], [])
                code, found = self.main(*ALL)
                self.assertEqual((code, said in found), (1, True), found)
        # A change that brings a request has the one that holds. Both in one are refused at the request: only a merged one is signed.
        newer = {**policy, "epoch": 2}
        self.write(newer)
        self.signed(newer)
        self.assertIn("epoch 2 is not above 2", self.main("check")[1])
        self.tree.write(fleet.REQUEST, none)
        self.assertIn("is new, and this change asks for no policy", self.main("check")[1])

    def test_a_request_is_not_taken_away_while_main_has_a_signed_policy(self):
        """Going back, the signed file is first, and the request comes in a change of its own after it."""
        none, unsigned, policy = self.tree.read(fleet.REQUEST), self.tree.read(fleet.SIGNED), self.compose()
        gone = (0, "relay_agent_policy_request: OK (no policy is asked for)\n")
        self.write(policy)
        self.commit()
        self.git("checkout", "-q", "-b", "change")
        self.tree.write(fleet.REQUEST, none)
        self.save()
        self.assertEqual(self.main(*ALL), gone, "nothing is signed yet")
        self.git("checkout", "-q", "main")
        self.signed(policy)
        self.commit()
        # That change, which began before the signed file came in, and one that takes both back.
        for branch, files in (("change", {}), ("main", {fleet.REQUEST: none, fleet.SIGNED: unsigned})):
            with self.subTest(branch):
                self.git("checkout", "-q", branch)
                for rel, text in files.items():
                    self.tree.write(rel, text)
                code, said = self.main(*ALL)
                self.assertEqual((code, "main has a signed policy, and its request goes back after it" in said), (1, True), said)
        self.write(policy)
        self.assertEqual(self.main(*ALL), (0, "relay_agent_policy_request: OK (no policy is signed)\n"))
        self.commit()
        self.tree.write(fleet.REQUEST, none)
        self.assertEqual(self.main(*ALL), gone)

    def test_a_change_that_began_at_two_commits_is_compared_with_both(self):
        """It and main have merged the same two, each for itself. What it takes back of either one is new, whichever of them Git names first."""
        policy, key, other = self.compose(), self.tree.read(fleet.PUBLIC), pem(SAMPLES[1][0])
        self.write(policy)
        self.commit()
        self.git("checkout", "-q", "-b", "key")
        self.tree.write(fleet.PUBLIC, other)
        self.save()
        self.git("checkout", "-q", "main")
        self.write({**policy, "epoch": 2})
        self.commit()
        self.git("branch", "policy")
        self.join("key")
        self.commit()
        self.git("checkout", "-q", "-b", "change", "key")
        self.join("policy")
        self.assertEqual(len(self.git("merge-base", "--all", "HEAD", "origin/main").split()), 2)
        self.assertEqual(self.main(*ALL), NEITHER, "what main has too is asked nothing")
        self.write(policy)
        self.tree.write(fleet.PUBLIC, key)
        self.assertEqual(tool.touched(self.root), {fleet.REQUEST, fleet.PUBLIC})
        self.assertIn("is another key than the one of main", self.main("check")[1])
        self.tree.write(fleet.PUBLIC, other)
        self.assertIn("epoch 1 is not above 2", self.main("check")[1])

    def test_a_signed_policy_that_has_ended_does_not_come_in(self):
        """And the one that main has stays there, whatever the day is."""
        policy = self.compose()
        self.write(policy)
        self.commit()
        self.signed(policy)
        self.assertEqual(self.main("check", now=NOW + 13 * DAY)[0], 0, "on its last day")
        code, said = self.main("check", now=NOW + 14 * DAY)
        self.assertEqual((code, f"{fleet.SIGNED}: the policy of epoch 1 has ended" in said), (1, True), said)
        self.commit()
        self.assertEqual(self.main(*ALL, now=NOW + 400 * DAY), NEITHER)
        # A change that began before that merge and brings the very same file.
        self.git("checkout", "-q", "-b", "change", "HEAD~1")
        self.signed(policy)
        self.tree.write("another-file.txt", "x\n")
        self.save()
        self.assertEqual(self.main("check", now=NOW + 400 * DAY), NEITHER)

    def test_another_key_than_the_one_of_main_is_refused(self):
        self.tree.write(fleet.PUBLIC, pem(SAMPLES[1][0]))
        code, said = self.main("check", "--with-the-cluster", key=pem(SAMPLES[1][0]).encode("ascii"))
        self.assertEqual((code, "is another key than the one of main" in said), (1, True), said)
        self.fetch.assert_not_called()
        # The way back of the merge that brought it.
        self.tree.write(fleet.PUBLIC, "OWNER-FILLS: not yet\n")
        self.assertEqual(self.main("check")[0], 0)

    def test_the_first_key_is_the_one_that_the_cluster_reports(self):
        mine = pem(SAMPLES[0][0])
        self.tree.write(fleet.PUBLIC, "OWNER-FILLS: not yet\n")
        self.commit()
        self.assertEqual(self.main(*ALL), NEITHER)
        self.fetch.assert_not_called()
        self.tree.write(fleet.PUBLIC, mine)
        self.assertEqual(self.main("check", "--with-the-hub"), (0, "relay_agent_policy_request: OK (the first key; the cluster's report was not asked)\n"))
        self.fetch.assert_not_called()  # without the option nothing leaves the machine
        code, said = self.main("check", "--with-the-cluster", key=mine.encode("ascii"))
        self.assertEqual((code, said), (0, "relay_agent_policy_request: OK (the first key is the one that the cluster reports)\n"))
        self.fetch.assert_called_once_with("/v1/fleet-policy-key.pem", None)
        self.assertIn("is not the public half that the cluster reports", self.main("check", "--with-the-cluster", key=pem(SAMPLES[1][0]).encode("ascii"))[1])
        self.assertEqual(self.main("check", "--with-the-cluster"), (1, "relay_agent_policy_request: HTTP 503\n"), "no answer is no yes")
        self.commit()
        self.assertEqual(self.main(*ALL), NEITHER, "on main it is asked no more")


class TheRequest(Clone):
    def test_the_approved_site_gets_one(self):
        code, said = self.main("review", *API)
        self.assertEqual((code, self.fake.open_branches()), (0, [tool.REQUEST_BRANCH]), said)
        paths, body, title = self.proposed(tool.REQUEST_BRANCH)
        self.assertEqual((paths, title), ([fleet.REQUEST], "policy(site): a newer policy for Relay's agents"))
        self.assertEqual(json.loads(self.git("show", f"FETCH_HEAD:{fleet.REQUEST}")), self.compose())
        self.git("checkout", "-q", "FETCH_HEAD")
        self.assertEqual(self.main(*ALL), (0, "relay_agent_policy_request: OK (the policy of epoch 1 is new)\n"))
        self.git("checkout", "-q", "main")
        for words in ("of epoch 1", "from 2026-02-01 00:00 UTC to 2026-02-15 00:00 UTC", "2026-02-16 00:00 UTC", "40 for the whole life of the policy",
                      "A start never comes back", "It counts every bus this site ever made, those of deleted fleets too", LIMITS["owner"], "480 minutes, and one turn 120"):
            self.assertIn(words, body)
        self.assertIn("unchanged", self.main("review", *API)[1])
        self.merge(tool.REQUEST_BRANCH)
        self.assertIn("the merged policy says what is to be", self.main("review", *API)[1])
        self.assertEqual(self.main(*ALL), NEITHER)

    def test_the_open_one_stays_as_it_is_while_only_the_day_is_another(self):
        """Its checks and its approvals belong to its commit. Another one comes when something else differs, or its dates are not good any more."""
        def after(days, **more):
            self.main("review", *API, now=NOW + days * DAY, **more)
            return self.head(tool.REQUEST_BRANCH)
        first = after(0)
        for days in (1, 6):
            self.assertIn("unchanged", self.main("review", *API, now=NOW + days * DAY)[1])
            self.assertEqual(self.head(tool.REQUEST_BRANCH), first)
        taken = {"report": {"version": 1, "epoch": 1, "digest": "d" * 64}}
        second = after(6, **taken)
        self.assertEqual((second[1]["epoch"], second[1]["validFrom"]), (2, fleet.milliseconds(MORNING + 6 * DAY)), "its epoch was taken meanwhile")
        self.assertEqual(after(12, **taken), second)
        third = after(13, **taken)
        self.assertEqual((third[1]["epoch"], third[1]["validFrom"]), (2, fleet.milliseconds(MORNING + 13 * DAY)), "less than half was left")
        self.tree.limits(max_uses=12)
        self.commit()
        fourth = after(14, **taken)
        self.assertEqual((fourth[1]["installations"][0]["maxUses"], fourth[1]["validFrom"]), (12, fleet.milliseconds(MORNING + 14 * DAY)))

    def test_when_a_newer_one_is_due(self):
        self.write(self.compose())
        self.commit()
        for days, due in ((6, False), (8, True), (400, True)):
            code, said = self.main("review", "--dry-run", now=NOW + days * DAY)
            self.assertEqual((code, f"would open {tool.REQUEST_BRANCH}" in said), (0, due), said)
        self.main("review", *API, now=NOW + 8 * DAY)
        self.proposed(tool.REQUEST_BRANCH)
        newer = json.loads(self.git("show", f"FETCH_HEAD:{fleet.REQUEST}"))
        self.assertEqual((newer["epoch"], newer["validFrom"]), (2, fleet.milliseconds(MORNING + 8 * DAY)))
        # Another limit, and another image of the site.
        self.tree.limits(max_uses=12)
        self.assertIn("another maxUses", self.main("review", "--dry-run")[1])
        self.tree.limits()
        self.assertIn("another templateDigest", self.main("review", "--dry-run", run=self.program(lambda found: found.update(templateDigest="d" * 64)))[1])
        self.assertIn("another expiresAt, runExpiresAt", self.with_days(7)[1])

    def test_a_merged_one_in_another_form_brings_another(self):
        """The signer refuses it, so it would wait for ever."""
        self.tree.write(fleet.REQUEST, sample_forms(fleet.pretty(self.compose()))["other white space"])
        self.commit()
        code, said = self.main("review", *API)
        self.assertEqual((code, self.fake.open_branches()), (0, [tool.REQUEST_BRANCH]), said)
        self.assertEqual((self.head(tool.REQUEST_BRANCH)[1]["epoch"], "not of the form that is signed" in said + self.proposed(tool.REQUEST_BRANCH)[1]), (2, True))

    def test_without_the_last_epoch_nothing_is_proposed(self):
        """A report that says nothing is not one that says 0: epoch 1 could be one that another policy has taken."""
        for given in (report_api.Problem("HTTP 503"), {}, {"version": 1}, {"version": 2, "epoch": 0}, {"version": True, "epoch": 0},
                      *({"version": 1, "epoch": epoch} for epoch in ("0", None, True, -1))):
            with self.subTest(given=str(given)):
                for more in (API, ("--dry-run",)):
                    code, said = self.main("review", *more, report=given)
                    self.assertEqual((code, self.fake.open_branches()), (1, []), said)
                    self.assertIn("no policy is proposed while it is not known which epoch was taken last", said)

    def test_the_report_is_read_once_in_a_run(self):
        """What the one pull request says and what the other one says are of the same answer."""
        self.main("review", *API)
        self.asked.assert_called_once_with(tool.SIGNATURE, None)
        self.merge(tool.REQUEST_BRANCH)
        self.main("review", *API, report=self.signed_by_the_cluster(runtime.policy_request(self.root)))
        self.assertEqual(self.fake.open_branches(), [tool.SIGNED_BRANCH])
        self.asked.assert_called_once_with(tool.SIGNATURE, None)

    def test_an_epoch_that_another_policy_has_taken_is_used_up(self):
        """A policy whose merge is taken back can be signed a moment later. The next one, with the same epoch, may be merged by then."""
        gone, merged = self.compose(NOW - DAY), self.compose()
        self.assertEqual((gone["epoch"], merged["epoch"]), (1, 1))
        self.write(merged)
        self.commit()
        # The signature of the other one is refused as before, so the run is red. And there is a way on.
        for taken, code, epoch in ((1, 1, 2), (5, 0, 6)):
            report = self.signed_by_the_cluster({**gone, "epoch": taken})
            ended, said = self.main("review", *API, report=report)
            self.assertEqual((ended, self.fake.open_branches()), (code, [tool.REQUEST_BRANCH]), said)
            paths, body, _ = self.proposed(tool.REQUEST_BRANCH)
            self.assertEqual((paths, json.loads(self.git("show", f"FETCH_HEAD:{fleet.REQUEST}"))), ([fleet.REQUEST], {**merged, "epoch": epoch}))
            self.assertIn(f"epoch {taken} was taken by another policy", body)
            self.merge(tool.REQUEST_BRANCH)
            said = self.main("review", *API, report=report)[1]
            self.assertIn("the merged policy says what is to be", said)
            self.assertEqual(self.fake.open_branches(), [])

    def test_the_signature_of_the_merged_policy_is_no_reason_for_another(self):
        merged = self.compose()
        self.write(merged)
        self.commit()
        code, said = self.main("review", *API, report=self.signed_by_the_cluster(merged))
        self.assertEqual((code, self.fake.open_branches()), (0, [tool.SIGNED_BRANCH]), said)
        self.assertIn("the merged policy says what is to be", said)
        # With its signature in Git it is the policy that stands, whatever the report says.
        self.merge(tool.SIGNED_BRANCH)
        for given, failed in ((self.signed_by_the_cluster(self.compose(NOW - DAY)), 0), (report_api.Problem("HTTP 503"), 1)):
            code, said = self.main("review", *API, report=given)
            self.assertEqual((code, self.fake.open_branches()), (failed, []), said)
            # Nobody needed the answer that was none, and the run says it once.
            self.assertEqual(said.count("it is not known which epoch was taken last"), failed, said)

    def test_a_report_without_an_answer_is_no_reason_for_another(self):
        """Nobody knows then whether the merged one gets its signature, so the run is red."""
        self.write(self.compose())
        self.commit()
        other = {**self.signed_by_the_cluster(self.compose(NOW - DAY)), "epoch": 1}
        for over in ({"version": 2}, {"epoch": "1"}, {"epoch": True}, {"epoch": None},
                     *({"digest": digest} for digest in (None, "", "d" * 63, "D" * 64, "d" * 64 + "\n"))):
            with self.subTest(over):
                code, said = self.main("review", "--dry-run", report={**other, **over})
                self.assertEqual((code, "would open" in said), (1, False), said)
                self.assertIn("it is not known which epoch was taken last", said)

    def test_an_open_one_stays_while_the_report_gives_no_answer(self):
        """The report was the reason for it, and no answer does not take the reason back."""
        gone, merged = self.compose(NOW - DAY), self.compose()
        self.write(merged)
        self.commit()
        other = self.signed_by_the_cluster(gone)
        for given in (report_api.Problem("HTTP 503"), {"version": 2}, {**other, "epoch": -1}, {**other, "digest": None}, {**other, "digest": ""}):
            with self.subTest(str(given)):
                self.main("review", *API, report=other)
                before = copy.deepcopy(self.fake.pulls), self.git("ls-remote", "origin")
                self.assertEqual(self.fake.open_branches(), [tool.REQUEST_BRANCH])
                code, said = self.main("review", *API, report=given)
                self.assertEqual((code, (self.fake.pulls, self.git("ls-remote", "origin")), self.fake.comments), (1, before, []), said)
                self.assertIn("No open request is closed for that", said)
        # Epoch 0 has no digest, and it is an answer: no epoch was taken yet.
        code, said = self.main("review", *API, report=signer.NOTHING)
        self.assertEqual((code, self.fake.open_branches()), (0, []), said)
        self.assertIn(f"{tool.REQUEST_BRANCH}: closed, the merged policy says what is to be", said)

    def with_days(self, days):
        self.tree.limits(starts_for_days=days)
        return self.main("review", "--dry-run")

    def test_a_site_that_is_to_be_paired_anew_waits_for_its_approval(self):
        self.main("review", *API)
        self.tree.sub(site_values.INPUTS, r"(?m)^  attempt: 1$", "  attempt: 2")
        self.tree.render()
        self.commit()
        said = self.main("review", *API)[1]
        self.assertIn(f"{tool.REQUEST_BRANCH}: closed, the site is to be paired anew", said)
        self.assertEqual(self.fake.open_branches(), [])

    def test_a_program_that_does_not_answer_closes_the_open_one(self):
        self.main("review", *API)
        code, said = self.main("review", *API, run=self.program(text=""))
        self.assertEqual((code, self.fake.open_branches()), (1, []), said)
        self.assertIn("it could not be made again", said)

    def test_docker_that_does_not_start_closes_nothing(self):
        """That passes, and the open one has its checks and its approvals."""
        self.main("review", *API)
        before = self.head(tool.REQUEST_BRANCH)
        for run in (mock.Mock(side_effect=FileNotFoundError()), self.program(code=125, text="")):
            code, said = self.main("review", *API, run=run)
            self.assertEqual((code, self.fake.open_branches(), self.head(tool.REQUEST_BRANCH)), (1, [tool.REQUEST_BRANCH], before), said)
            self.assertIn("did not run", said)
            self.assertIn("An open request stays as it is", said)

    def test_off_means_that_nothing_is_read(self):
        self.tree.sub(pairing.SWITCH, r"(?m)^  suspend: false$", "  suspend: true")
        self.assertEqual(self.main("review", *API), (0, "relay_agent_policy_request: pairing by a commit is off: nothing was read and nothing is proposed\n"))
        self.assertEqual((self.fake.calls, self.ran), ([], []))
        self.asked.assert_not_called()


class WithTheApproval(Clone):
    """relay_agent_pairing.py `propose_into`: the entry by the hub's one program, and the policy by the pins of its other one."""

    def setUp(self):
        super().setUp()
        self.tree.approve(None)
        self.tree.write(pairing.APPROVER, ENCRYPTED)
        self.tree.swap(pairing.KUSTOMIZATION, ("\nresources: []\n", "\nresources:\n- approver.yaml\n- approver.sops.yaml\n"))
        self.tree.render()
        self.commit()
        self.entry = {**runtime.entry_of(runtime.documents(self.root)[2]), "publicKey": "n" * 43}

    def propose(self, seed_run, now=NOW, report=signer.NOTHING):
        def run(command, **more):
            if pairing.PROGRAM not in command:
                return seed_run(command, **more)
            work = pathlib.Path(command[command.index("--volume") + 1].removesuffix(":/work"))
            row = {**json.loads((work / "request.json").read_text(encoding="utf-8")), "approvedBy": command[-2]}
            (work / "approvals.json").write_text(json.dumps({"version": 1, "approvals": [row]}, indent=2) + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, '{"event":"proposed"}\n', "")
        with self.reported(report):
            return pairing.propose_into(self.root, self.entry, pairing.approver(self.root), now, run, "the cluster")

    def test_the_policy_is_for_the_key_that_is_approved(self):
        replaced, said = self.propose(self.program())
        self.assertEqual(replaced, [])
        self.assertIn("also says yes to the policy below, of epoch 1", said)
        policy = runtime.policy_request(self.root)
        self.assertEqual(policy["installations"][0]["installationId"], fleet.installation_of("n" * 43))
        self.assertEqual(runtime.check(self.root), ([], "switches on: hub, approvals, agent, pairing; waits for its signature: the policy of epoch 1"))
        self.assertEqual(self.main("check", "--with-the-hub"), (0, "relay_agent_policy_request: OK (the policy of epoch 1 is new)\n"))
        self.asked.assert_not_called()  # the check compares with main, and the epoch is no part of what the hub's program says

    def test_no_policy_is_no_approval(self):
        for limits, run, report, said in (({"owner": None}, self.program(), signer.NOTHING, "does not say agent_policy.owner: the approval comes with the policy"),
                                          ({}, self.program(text=""), signer.NOTHING, "gave no answer for this site"),
                                          ({}, self.program(), report_api.Problem("HTTP 503"), "no policy is proposed while it is not known .*HTTP 503"),
                                          ({}, self.program(), {"version": 1}, "no policy is proposed while it is not known .*does not say it")):
            self.tree.limits(**limits)
            with self.subTest(said), self.assertRaisesRegex(pairing.Problem, said):
                self.propose(run, report=report)
            self.assertIsNone(runtime.policy_request(self.root))

    def test_the_open_approval_keeps_its_policy_on_another_day(self):
        """Both are in the one pull request relay-agent/site-approval, and a new date alone would take its checks and its approvals away."""
        self.propose(self.program())
        first = runtime.policy_request(self.root)
        self.git("checkout", "-q", "-b", "open")
        self.save()
        self.git("push", "-q", "origin", f"HEAD:refs/heads/{pairing.BRANCH}")
        self.git("checkout", "-q", "main")
        self.assertIsNone(runtime.policy_request(self.root))
        self.propose(self.program(), NOW + DAY)
        self.assertEqual(runtime.policy_request(self.root), first)
        # For another key it is another policy.
        self.git("checkout", "-q", "--", ".")
        self.entry["publicKey"] = "p" * 43
        self.propose(self.program(), NOW + DAY)
        self.assertEqual(runtime.policy_request(self.root)["validFrom"], first["validFrom"] + 86_400_000)

    def signer_wants(self, policy, now, report):
        """Whether the signer signs POLICY as it is merged here, with REPORT as its memory."""
        last = signer.remembered({signer.SIGNATURE: json.dumps(report)})
        return signer.wanted(policy, {fleet.APPROVALS: self.tree.read(fleet.APPROVALS)}, [(last["epoch"], last["digest"], last.get("signature"))] if last else [],
                             fleet.key_of(self.tree.read(fleet.PUBLIC)), now)

    def test_after_the_way_back_of_the_approval_the_next_policy_is_signed_too(self):
        """Merge D is signed, and one revert takes it back before E. Git then holds no epoch, and the signer still remembers it. The site
        asks again on another day."""
        self.propose(self.program())
        first = runtime.policy_request(self.root)
        self.assertEqual((first["epoch"], self.signer_wants(first, NOW, signer.NOTHING)), (1, True))
        self.commit()
        report = self.signed_by_the_cluster(first)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "revert", "--no-edit", "HEAD")
        self.assertEqual(self.main("check", "--with-the-hub"), (0, "relay_agent_policy_request: OK (no policy is asked for)\n"))
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")
        self.propose(self.program(), NOW + DAY, report)
        self.asked.assert_called_once_with(tool.SIGNATURE, "the cluster")
        second = runtime.policy_request(self.root)
        self.assertEqual((second["epoch"], second["validFrom"] - first["validFrom"]), (2, 86_400_000))
        self.assertEqual(self.main("check", "--with-the-hub", now=NOW + DAY), (0, "relay_agent_policy_request: OK (the policy of epoch 2 is new)\n"))
        self.assertTrue(self.signer_wants(second, NOW + DAY, report))
        with self.assertRaisesRegex(signer.Refused, "epoch 1 was taken by another policy"):
            self.signer_wants({**second, "epoch": 1}, NOW + DAY, report)

    def the_signer(self):
        """The signer itself, which reads this main and has published nothing yet, and the report of what it publishes."""
        cluster = in_the_cluster.Sign("run_it")
        cluster.setUp()
        self.addCleanup(cluster.doCleanups)
        cluster.repo, cluster.now = self.root, NOW
        for setting in ("allowFilter", "allowAnySHA1InWant"):
            self.git("config", f"uploadpack.{setting}", "true")

        def report(path, where=None):
            name = signer.host.REPORTS[path].removeprefix("policy/")
            if name not in cluster.stored:
                raise report_api.Problem("HTTP 503")
            return cluster.stored[name].encode("utf-8")
        return cluster, report

    def test_the_order_of_the_merges_works_from_nothing(self):
        """Nothing is on, the signer sleeps, and the report has no answer. Then the merges of the runbook, with what each takes from the one
        before: the signer runs, C takes its half, D takes the epoch, the signer signs D, and E takes the signature."""
        runtime.off(self.root)
        self.tree.write(fleet.PUBLIC, "OWNER-FILLS: not yet\n")
        self.tree.render()
        self.commit()
        (cluster, report), key = self.the_signer(), self.origin / "policy-key.pem"

        def policy_key():
            with mock.patch.object(report_api, "fetch", report), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return report_api.main(["policy-key", "--out", str(key)])

        def says(path, where=None):
            return json.loads(report(path))

        self.assertEqual((policy_key(), key.exists()), (1, False), "without the signer there is no half for merge C")
        key.write_text(pem(SAMPLES[0][0]), encoding="utf-8")  # also when somebody has it from elsewhere
        code, said = self.tree.run("on", "--policy-key", str(key))
        self.assertEqual((code, f"{runtime.SIGNER} is suspended" in said), (1, True), said)
        key.unlink()

        self.tree.suspend(runtime.SIGNER, False)
        self.commit()
        self.assertEqual((cluster.run_it()[0], policy_key()), (0, 0))
        self.assertEqual(self.tree.run("on", "--policy-key", str(key))[0], 0)
        self.commit()
        self.assertEqual(cluster.run_it()[0], 0)
        self.assertIn("of epoch 1", self.propose(self.program(), report=says)[1])
        self.commit()
        self.assertEqual((cluster.run_it()[0], cluster.signature()["epoch"]), (0, 1))
        code, said = self.main("review", *API, report=says)
        self.assertEqual((code, self.fake.open_branches()), (0, [tool.SIGNED_BRANCH]), said)
        self.merge(tool.SIGNED_BRANCH)
        self.assertEqual(runtime.check(self.root), ([], "switches on: hub, approvals, agent, pairing, policy, recovery"))
        self.assertEqual((cluster.run_it()[0], cluster.stored.get(signer.REFUSED)), (0, None))


class TheSignature(Clone):
    def setUp(self):
        super().setUp()
        self.request = self.compose()
        self.write(self.request)
        self.commit()

    def report(self, **over):
        return {**self.signed_by_the_cluster(self.request), **over}

    def test_the_first_one_brings_the_switch_of_the_hub_and_run_2(self):
        code, said = self.main("review", *API, report=self.report())
        self.assertEqual((code, self.fake.open_branches()), (0, [tool.SIGNED_BRANCH]), said)
        paths, body, _ = self.proposed(tool.SIGNED_BRANCH)
        self.assertEqual(sorted(paths), sorted([fleet.SIGNED, pairing.HUB_OVERLAY, runtime.AGENT_OVERLAY, runtime.POLICY_PATCH, runtime.GENERATED]))
        for words in ("MERGING THIS ROLLS THE HUB", "ten minutes before", "as the last thing before that run, and never earlier", "whichever VM that is",
                      "The way back"):
            self.assertIn(words, body)
        self.merge(tool.SIGNED_BRANCH)
        found, line = runtime.check(self.root)
        self.assertEqual((found, line), ([], "switches on: hub, approvals, agent, pairing, policy, recovery"))
        signed = json.loads(self.tree.read(fleet.SIGNED))
        self.assertEqual(signed, {"policy": self.request, "signature": self.report()["signature"]})
        self.assertIn('value: "1"', self.tree.read(runtime.POLICY_PATCH))
        self.assertIn("no policy waits for its signature", self.main("review", *API)[1])

    def test_a_later_one_brings_its_text_alone(self):
        self.main("review", *API, report=self.report())
        self.merge(tool.SIGNED_BRANCH)
        self.tree.write(runtime.AGENT_OVERLAY, runtime.recovery(self.tree.read(runtime.AGENT_OVERLAY), False))
        self.request = {**self.request, "epoch": 2}
        self.write(self.request)
        self.commit()
        self.main("review", *API, report=self.report())
        paths, body, _ = self.proposed(tool.SIGNED_BRANCH)
        self.assertEqual(sorted(paths), sorted([fleet.SIGNED, runtime.POLICY_PATCH, runtime.GENERATED]))
        self.assertIn("ROLLS THE HUB", body)
        self.assertNotIn("run 2", body.partition("docs/runbooks")[0])

    def test_no_signature_yet(self):
        """No epoch was taken, or this one was and the signer is not through. That is the usual way, and a report without an answer is not."""
        took = {name: self.report()[name] for name in ("version", "epoch", "digest")}
        for given, ends in ((signer.NOTHING, 0), (took, 0), (report_api.Problem("HTTP 503"), 1), (self.report(version=2), 1), ({"version": 1}, 1)):
            code, said = self.main("review", *API, report=given)
            self.assertEqual((code, self.fake.open_branches()), (ends, []), said)
            self.assertIn("it is not known which epoch was taken last" if ends else "the policy of epoch 1 is not signed yet", said)

    def test_an_open_one_stays_while_the_report_gives_no_answer(self):
        self.main("review", *API, report=self.report())
        before = self.head(tool.SIGNED_BRANCH)
        for given in (report_api.Problem("HTTP 503"), {"version": 2}, self.report(digest=""), self.report(digest="d" * 63)):
            code, said = self.main("review", *API, report=given)
            self.assertEqual((code, self.fake.open_branches(), self.head(tool.SIGNED_BRANCH)), (1, [tool.SIGNED_BRANCH], before), said)
            self.assertEqual(said.count("no policy is proposed while it is not known which epoch was taken last"), 1, "both need it, and it is said once")

    def test_an_open_one_for_another_policy_than_the_merged_one_is_closed(self):
        """Also when the report gives no answer, and when it says an older epoch: nobody may merge it. And also when somebody has taken main into
        its branch: the request in it is main's then, and what is signed in it is not."""
        for over in ({"epoch": 2}, {"runExpiresAt": self.request["runExpiresAt"] + 1}):  # the next policy, and another one with the same epoch
            for answers, taken_in in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(over=over, answers=answers, taken_in=taken_in):
                    self.write(self.request)
                    self.commit()
                    self.main("review", *API, report=self.report())
                    self.assertEqual(self.fake.open_branches(), [tool.SIGNED_BRANCH])
                    self.write({**self.request, **over})
                    self.commit()
                    if taken_in:
                        self.git("fetch", "-q", "origin", tool.SIGNED_BRANCH)
                        self.git("checkout", "-q", "-B", "updated", "FETCH_HEAD")
                        self.join("main")
                        self.git("push", "-q", "origin", f"HEAD:refs/heads/{tool.SIGNED_BRANCH}")
                        self.git("checkout", "-q", "main")
                        self.assertEqual(self.head(tool.SIGNED_BRANCH)[1], {**self.request, **over})
                    code, said = self.main("review", *API, report=signer.NOTHING if answers else report_api.Problem("HTTP 503"))
                    self.assertNotIn(tool.SIGNED_BRANCH, self.fake.open_branches())
                    self.assertIn(f"{tool.SIGNED_BRANCH}: closed, it is for another policy than the merged one", said)
                    self.assertEqual((code, self.git("ls-remote", "origin", f"refs/heads/{tool.SIGNED_BRANCH}")), (0 if answers else 1, ""), said)

    def test_a_policy_that_has_ended_brings_no_signature(self):
        self.main("review", *API, now=NOW + 13 * DAY, report=self.report())
        self.assertIn(tool.SIGNED_BRANCH, self.fake.open_branches(), "on its last day")
        over = NOW + 14 * DAY
        said = self.main("review", *API, now=over, report=report_api.Problem("HTTP 503"))[1]
        self.assertNotIn(tool.SIGNED_BRANCH, self.fake.open_branches())
        self.assertIn(f"{tool.SIGNED_BRANCH}: closed, the merged policy of epoch 1 has ended", said)
        code, said = self.main("review", *API, now=over, report=self.report())
        self.assertEqual((code, self.fake.open_branches(), self.head(tool.REQUEST_BRANCH)[1]["epoch"]), (0, [tool.REQUEST_BRANCH], 2), said)

    def test_a_signature_that_is_none(self):
        other = {**self.request, "epoch": 2}
        for what, over, said in (("another policy under this epoch", {"digest": fleet.digest(other)}, "epoch 1 was taken by another policy than the merged one"),
                                 ("the signature of another text", {"signature": sign(fleet.message(other))}, "does not verify with"),
                                 ("of another key", {"signature": sign(fleet.message(self.request), "00" * 32)}, "does not verify with"),
                                 ("in base64", {"signature": "A" * 88}, "does not verify with"), ("no text", {"signature": None}, "does not verify with")):
            with self.subTest(what):
                code, printed = self.main("review", *API, report=self.report(**over))
                # The signed one is never proposed. An epoch that another policy has taken brings a newer request.
                self.assertEqual((code, self.fake.open_branches()), (1, [tool.REQUEST_BRANCH] if "digest" in over else []))
                self.assertIn(said, printed)

    def test_the_cluster_reports_what_this_tool_reads(self):
        self.assertEqual(signer.host.REPORTS[tool.SIGNATURE].rpartition("/")[2], signer.SIGNATURE)
        for report, epoch in ((signer.NOTHING, 0), (json.loads(signer.taken(6, "d" * 64)), 6), (self.report(epoch=7), 7)):
            with self.reported(report):
                self.assertEqual(tool.last_taken(), epoch)

    def test_a_dry_run_opens_nothing(self):
        code, said = self.main("review", "--dry-run", report=self.report())
        self.assertEqual((code, self.fake.calls), (0, []))
        self.assertIn(f"would open {tool.SIGNED_BRANCH}", said)


class TheWorkflows(unittest.TestCase):
    def test_who_runs_it(self):
        folder = ROOT / ".gitea/workflows"
        review, check = (yaml.safe_load((folder / f"relay-agent-pairing-{name}.yaml").read_text(encoding="utf-8")) for name in ("review", "check"))
        (job,), (other,) = review["jobs"].values(), check["jobs"].values()
        step, last = job["steps"][-1], other["steps"][-1]
        self.assertIn("relay_agent_policy_request.py review --api", step["run"])
        self.assertEqual(step["if"], "${{ !cancelled() }}", "a site's request that cannot be read says nothing about a merged policy")
        self.assertIn("relay_agent_policy_request.py check --with-the-hub --with-the-cluster\n", last["run"])
        # Its dates pass by themselves: no run on main asks.
        self.assertEqual(last["if"], "github.event_name == 'pull_request'")
        self.assertEqual(other["steps"][0]["with"], {"fetch-depth": 0}, "main's policy is in the clone")


if __name__ == "__main__":
    unittest.main()
