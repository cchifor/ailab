"""The page of one block of approvals (scripts/relay_agent_sitting.py, relay issue 1051) holds what the runbook says, and all of it."""
import contextlib
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_sitting as sitting  # noqa: E402

TEXT = (ROOT / sitting.RUNBOOK).read_text(encoding="utf-8")


def run(*argv, text=None):
    """-> (exit, stdout, stderr), on this checkout or on a runbook that says TEXT."""
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        root = ROOT
        if text is not None:
            root = Path(tmp)
            (root / sitting.RUNBOOK).parent.mkdir(parents=True)
            (root / sitting.RUNBOOK).write_text(text, encoding="utf-8")
        code = sitting.main(list(argv), root)
    return code, out.getvalue(), err.getvalue()


class Sitting(unittest.TestCase):
    def test_every_step_up_to_the_end_of_the_run_that_needs_the_owner_is_in_a_sitting(self):
        acts = {row[0]: row for row in sitting.rows(TEXT, "Human acts")}
        placed = {row[0] for _, steps in sitting.sittings(TEXT).values() for row in steps}
        for step, what, numbers, *_ in sitting.rows(TEXT, "The acts in order"):
            owners = [act for act in numbers.split(", ") if acts[act][2].startswith("Owner")]
            if step == "1" or not step.isdigit() or int(step) > 19 or not owners:
                continue  # the decisions are made; what comes after the run is not of these sittings
            self.assertIn(step, placed, what)

    def test_a_page_holds_every_command_of_its_acts(self):
        acts = {row[0]: row for row in sitting.rows(TEXT, "Human acts")}
        for number, (title, steps) in sitting.sittings(TEXT).items():
            code, out, err = run(number)
            self.assertEqual((code, err), (0, ""), number)
            words = " ".join(out.split())
            self.assertIn(title, words)
            for row in steps:
                for act in row[2].split(", "):
                    self.assertIn(" ".join(sitting.plain(acts[act][3]).split()), words, f"sitting {number}, act {act}")

    #: The acts that the owner has delegated to the operator, by their recorded word: the forge's key, the rule for the release tags, the
    #: site values, the release the image is built from, the applier's empty plan, the runs, the template and the pool plan with their
    #: clearings, and the end of the test VM. Everything else that says "Owner" waits for the owner. One more needs a word of the owner
    #: first, and then a line here.
    DELEGATED = {"7", "8", "9", "16", "17", "18", "34", "39", "44", "45"}

    #: What marks a row that is the owner's own: a switch of a unit or of a host role, a credential, a line as root, the merge rule, the
    #: certificate that says whom a token is shown to, and who may reach the hub.
    OWN = ("clusters/ai/", "host_vars", "root@pam", "owner-bootstrap", "bootstrap_login", "openbao-provision-job", "merge_rule",
           "proxmox_ca_certificate", "agent_sources")

    def test_a_page_says_whose_approval_each_act_needs(self):
        """And nobody is told to run something as the owner."""
        acts = {row[0]: row for row in sitting.rows(TEXT, "Human acts")}
        for number, (_, steps) in sitting.sittings(TEXT).items():
            words = " ".join(run(number)[1].split())
            for act in {act for row in steps for act in row[2].split(", ")}:
                asked = "without an approval" if not acts[act][2].startswith("Owner") else (
                    "after the operator's approval, delegated by the owner" if act in self.DELEGATED else "not before the owner's yes")
                self.assertIn(f"act {act}, {asked}: ", words)
            self.assertNotIn(" you: ", words)

    def test_only_what_the_owner_has_delegated_is_marked_so_and_in_one_way(self):
        who = {row[0]: row[2] for row in sitting.rows(TEXT, "Human acts")}
        self.assertEqual({act for act, text in who.items() if "delega" in text.lower()}, self.DELEGATED)
        for act in self.DELEGATED:
            self.assertRegex(who[act], rf"^Owner( merges)?; {sitting.DELEGABLE}(; operator proposes)?$")
        # The paragraph above the table and the decision record say it with the same words, and no longer that all of them are.
        for page in (sitting.RUNBOOK, "docs/decisions/0052-in-cluster-pull-applier.md"):
            text = " ".join((ROOT / page).read_text(encoding="utf-8").split())
            self.assertIn(f'"{sitting.DELEGABLE}"', text, page)
            self.assertIn('"approved by the operator, delegated by the owner"', text, page)
        self.assertIn('**"Owner" in the third column means: this act waits for the owner\'s own yes.**', TEXT)

    def test_the_applier_is_switched_on_by_the_owner_and_only_its_empty_plan_is_delegated(self):
        """The owner's word covers the approval of a plan. To switch a unit on is an act of its own, however empty its plan is."""
        acts = {row[0]: row for row in sitting.rows(TEXT, "Human acts")}
        for act, asked, field in (("33", "not before the owner's yes", "`kubernetes/apps/clusters/ai/tofu-controller.yaml` `suspend`"),
                                  ("44", "after the operator's approval, delegated by the owner",
                                   "`kubernetes/apps/tofu-controller-proof/terraform.yaml` `approvePlan`")):
            self.assertEqual((sitting.approval(acts[act][2]), acts[act][4]), (asked, f"field: {field}"), act)
        self.assertIn("Before the merge that approves, the operator tells the owner", acts["44"][3])
        # The two are two merges, in this order. The stop is no act of this step: its page would tell somebody to do it.
        step = next(row for row in sitting.rows(TEXT, "The acts in order") if "33" in row[2].split(", "))
        self.assertEqual(step[2], "33, 44")
        self.assertIn("The owner has allowed the emergency stop (act 43)", step[1])
        self.assertLess(step[1].index("switched on"), step[1].index("approve the no-op proof"))

    def test_a_delegated_row_holds_nothing_that_is_the_owners_own(self):
        """A row has one answer. What is the owner's own is in a row of its own, and not beside what was delegated."""
        acts = {row[0]: " ".join(row[1:5]) for row in sitting.rows(TEXT, "Human acts")}
        for mark in self.OWN:
            holds = {act for act, text in acts.items() if mark in text}
            self.assertTrue(holds, f"no row has {mark}: it guards nothing")
            self.assertEqual(set(), holds & self.DELEGATED, mark)
        # One pull request can bring two acts, and one act has a way back that is not delegated.
        self.assertIn("With another fact in it, it is act 5 as well", acts["45"])
        self.assertIn("The way back waits for the owner's own yes", acts["9"])
        self.assertIn("A merge that carries several acts waits for the owner as soon as one of them does.", " ".join(TEXT.split()))

    def test_an_act_that_needs_the_owner_begins_with_that_word(self):
        """The page goes by the first word of the cell: an owner who comes later in it would be missed."""
        who = {row[0]: row[2] for row in sitting.rows(TEXT, "Human acts")}
        self.assertEqual([], [act for act, text in who.items() if re.search(r"(?i)\bowner\b", text) and not text.startswith("Owner")])
        self.assertTrue(who["33"].startswith("Owner"), "it switches the applier on")

    #: The owner's word on the emergency stop, as they gave it. It allows this one thing.
    ALLOWED = ('(2026-12-26; owner, directly to the operator): "In an emergency the operator may stop the applier\'s two controllers and '
               'start them again after the clearing, and tells you at once."')

    def test_the_emergency_stop_is_allowed_in_the_owners_words_for_its_one_case_and_its_table_tells_them(self):
        """From act 33 on an approval can stand, and an approval that nobody may stop would be worse than no applier."""
        acts = {row[0]: row for row in sitting.rows(TEXT, "Human acts")}
        act = next(row for row in acts.values() if "relay-agent-applier.md#the-emergency-stop" in row[3])
        self.assertEqual((act[0], act[2]), ("43", "Operator, at runtime"))
        self.assertIn("the owner has allowed act 43 (2026-12-26)", acts["33"][3])
        # It comes only when its cause happens, so no page of a block has it as a step.
        self.assertEqual(["any time"], [row[0] for row in sitting.rows(TEXT, "The acts in order") if "43" in row[2].split(", ")])
        page = (ROOT / "docs/runbooks/relay-agent-applier.md").read_text(encoding="utf-8")
        section = re.split(r"(?m)^#{2,3} ", page.split("### The emergency stop\n", 1)[1])[0]
        self.assertRegex(section, r"\*\*For one case only:\*\*")
        for place, only in ((" ".join(section.split()), "Outside this case nobody touches the controllers by hand, and every other act on the "
                                                        "applier keeps its own approval."),
                            (act[3], "Outside that case nobody touches the controllers by hand")):
            self.assertEqual(1, place.count(self.ALLOWED))
            self.assertIn(only, place)
        self.assertRegex(section, r"(?m)^\| 4 \| \*\*Tell the owner at once\*\* \|")
        self.assertRegex(section, r"(?m)^\*\*The way back\*\*")

    def test_the_page_of_the_hosts_has_the_line_the_order_and_the_conditions(self):
        words = " ".join(run("C")[1].split())
        for said in ("archive --commit", '--approved "<the line>" host', '--approved "<the line>" identity', "`--dry-run`", "`Quorate: Yes`",
                     "etcd has all three members healthy", "The forge token that it needs is made for this run and deleted after it"):
            self.assertIn(said, words)
        act = words[words.index("act 12, "):words.index("act 13, ")]
        self.assertRegex(act, r"The order: `ai-node3`.* `ai-node1`.* `ai-node2`.*[Bb]efore each of the last two.*etcd.*Quorate")

    def test_the_list_names_every_sitting(self):
        code, out, _ = run()
        self.assertEqual((code, len(out.splitlines())), (0, len(sitting.sittings(TEXT))))

    def test_a_runbook_that_does_not_fit_gives_no_page(self):
        listed = next(row for row in sitting.rows(TEXT, "The sittings"))
        line = "| " + " | ".join(listed) + " |"
        self.assertEqual(1, TEXT.count(line))
        for text, said in ((TEXT.replace(line, f"| {listed[0]} | {listed[1]} | 99 |"), "no step 99"),
                           (TEXT.replace(line, f"{line}\n{line}"), "twice"),
                           (TEXT.replace("## The sittings", "## Sittings"), "exactly one section"),
                           (TEXT.replace("\n| 34 | ", "\n| 134 | "), "act 34, which does not exist")):
            code, out, err = run(listed[0], text=text)
            self.assertEqual((code, out), (1, ""), said)
            self.assertIn(said, err)
        self.assertEqual(run("77")[0], 1)


if __name__ == "__main__":
    unittest.main()
