"""The index of the Relay agent VM automation, and the one offline entry point (relay VM provider, relay#1051).

Offline: no host, no Proxmox, no OpenBao, no forge, no cluster. Pinned here:

  * docs/runbooks/relay-agent-automation.md is the index: it has the sections a from-scratch build needs, every
    repository path it names exists, and every human act in its table maps to exactly ONE object that exists (a
    script subcommand, a workflow, or a field of a committed file) and says why it needs a person. An act with
    no object, with two, or with no reason fails, and so does one that types a generated value;
  * the five runbooks whose hand procedures were replaced carry none of the hand commands any more, outside a
    section headed as the bootstrap script's reference, and keep their "Not proved" list;
  * the justfile has no apply recipe for the relay-agent roles and has the one recipe that runs
    scripts/relay-agent-offline-check.sh;
  * the offline check itself: run on a scratch tree with a stand-in `python3`/`python` and `tofu` FIRST on PATH,
    it exits 0 when every step passes and non-zero when any ONE validator, test, shell file or format check is
    made to fail, and it names the step that failed. It calls no network tool. Beside script-tests it leaves out
    the modules that it names, none of which needs tofu, and nothing else.

SAFETY: every run of the script first proves that bash resolves python3, python and tofu to the stand-ins, and
aborts with StubsNotFirst otherwise (the rule of scripts/tests/test_gitea_owner_op.py). The script is only ever
run on the scratch tree, so this test never starts the repository's own suites a second time.

    python3 -m unittest scripts.tests.test_relay_agent_automation_index -v
"""
import ast
import concurrent.futures
import contextlib
import io
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_approval as approval  # noqa: E402
import relay_agent_forge_key as sample  # noqa: E402
import relay_agent_path_of_merges as path_of_merges  # noqa: E402
import relay_agent_source as source  # noqa: E402

INDEX = ROOT / "docs/runbooks/relay-agent-automation.md"
APPLIER = ROOT / "docs/runbooks/relay-agent-applier.md"
BOOTSTRAP = ROOT / "docs/runbooks/relay-agent-bootstrap.md"
CHECK = ROOT / "scripts/relay-agent-offline-check.sh"
JUSTFILE = ROOT / "justfile"
BASH = shutil.which("bash")
WHERE_RUNNERS_DO = unittest.skipUnless(os.name == "posix" and all(map(shutil.which, ("bash", "setpriv", "timeout"))),
                                       "the path runs where the runners do: with bash, setpriv and timeout")
JUST = shutil.which("just")

REWRITTEN = (
    "docs/runbooks/relay-agent-sdn.md",
    "docs/runbooks/relay-agent-vnet-dns.md",
    "docs/runbooks/relay-agent-outer-filter.md",
    "docs/runbooks/relay-agent-vm-proxmox-identity.md",
)

# A hand command that an object replaced. It may only appear where a page shows, for reference, what the
# bootstrap script runs.
HAND_COMMANDS = (
    "just relay-agent-vnet-dns",
    "just relay-agent-outer-filter",
    "just relay-agent-vm-deadline-stop",
    "scp scripts/relay-agent-sdn-deadman.sh",
    "cp terraform.tfvars.example",
    "pveum user token add",
)

REMOVED_RECIPES = ("relay-agent-vm-deadline-stop", "relay-agent-vnet-dns", "relay-agent-outer-filter")
# Every recipe whose name begins relay-agent-. The first three read files; the last is the dev-worker skill
# (ansible/relay-agent-skill.yml), which is not a role of the VM provider.
ALLOWED_RECIPES = {"relay-agent-offline-check", "relay-agent-sdn-check", "relay-agent-firewall-check",
                   "relay-agent-skill"}

REPO_PATH = re.compile(r"`((?:scripts|docs|ansible|kubernetes|tofu|\.gitea)/[^`\s]*|justfile)`")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
# What the pull request of ADR 0052 brings, on which this work depends. Named before it is in the tree.
ADR = "docs/decisions/0052-in-cluster-pull-applier.md"
ARRIVES_WITH_THE_CONTROLLER = {ADR, "docs/runbooks/tofu-controller.md", "kubernetes/apps/tofu-controller/",
                               "kubernetes/apps/clusters/ai/tofu-controller.yaml"}
OBJECT = re.compile(r"^(script|workflow|field|external): `([^`]+)`(?: `([^`]+)`)?$")


def sections(text):
    """[(heading, body)] of a Markdown page, one entry per heading of any level; fenced code is not parsed."""
    out, title, body, fenced = [], "", [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        match = None if fenced else HEADING.match(line)
        if match:
            out.append((title, "\n".join(body)))
            title, body = match.group(2), []
        else:
            body.append(line)
    out.append((title, "\n".join(body)))
    return out


def section(text, title):
    """The body under the heading TITLE, with the bodies of its sub-headings."""
    lines, level, body = text.splitlines(), None, []
    for line in lines:
        match = HEADING.match(line)
        if level is None:
            if match and match.group(2) == title:
                level = len(match.group(1))
            continue
        if match and len(match.group(1)) <= level:
            break
        body.append(line)
    if level is None:
        raise AssertionError(f"no section {title!r}")
    return "\n".join(body)


def table_rows(body):
    """The cells of every table row of BODY, without the header and the rule."""
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line[1:-1])]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        rows.append(cells)
    return rows[1:] if rows else rows


def is_bootstrap_reference(title):
    low = title.lower()
    return "reference" in low and "bootstrap script" in low


def hand_commands_outside_reference(text):
    found = []
    for title, body in sections(text):
        if is_bootstrap_reference(title):
            continue
        found += [(title, command) for command in HAND_COMMANDS if command in body or command in title]
    return found


def object_problems(kind, path, name, root=ROOT):
    """Why the object a human act maps to does not exist; [] when it does."""
    if kind == "external":
        return [] if path.startswith("relay:") and name else ["an external object names `relay:<path>` and a verb"]
    target = root / path
    if not target.is_file():
        return [f"{path} does not exist"]
    text = target.read_text(encoding="utf-8")
    if kind == "workflow":
        if name:
            return ["a workflow takes no second name"]
        doc = yaml.safe_load(text)
        return [] if isinstance(doc, dict) and "jobs" in doc else [f"{path} is not a workflow"]
    if not name:
        return [f"a {kind} needs a second name"]
    if kind == "script" and "/" in name:  # a preset or data file the script is given
        return [] if (root / name).is_file() else [f"{name} does not exist"]
    # The subcommand, or the field or named object of a committed file, as a whole word of that file.
    if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
        return []
    return [f"{path} has no {'subcommand' if kind == 'script' else 'field'} {name}"]


class Index(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = INDEX.read_text(encoding="utf-8")

    def test_it_has_the_sections_a_build_from_scratch_needs(self):
        titles = [title for title, _ in sections(self.text)]
        for title in ("The three tiers", "Inputs", "What is generated, and is never typed", "From scratch: the order",
                      "The release signature", "Approving a plan", "Who may approve", "Human acts", "Secret names",
                      "Token privileges", "Teardown order", "Rotation", "The offline check", "Not proved", "Open"):
            self.assertIn(title, titles)

    def test_every_repository_path_it_names_exists(self):
        named = sorted({match.group(1) for match in REPO_PATH.finditer(self.text)})
        self.assertGreater(len(named), 40, "the index names the objects, not only the tiers")
        placeholders = [path for path in named if re.search(r"[<>*{}]", path)]
        self.assertEqual([], placeholders, "name real paths; a pattern cannot be checked")
        missing = [path for path in named if not (ROOT / path).exists()]
        if not (ROOT / ADR).is_file():
            missing = [path for path in missing if path not in ARRIVES_WITH_THE_CONTROLLER]
        self.assertEqual([], missing, "named in relay-agent-automation.md and not in the tree")

    def test_it_names_every_object_of_the_three_tiers(self):
        for path in ("scripts/relay-agent-owner-bootstrap.sh", "ansible/relay-agent-host.yml",
                     "kubernetes/apps/clusters/ai/tofu-controller.yaml",
                     "kubernetes/apps/clusters/ai/relay-agent-guards.yaml",
                     "kubernetes/apps/clusters/ai/relay-agent-iac.yaml",
                     "kubernetes/apps/clusters/ai/relay-agent-iac-sdn.yaml",
                     "kubernetes/apps/clusters/ai/relay-agent-iac-vm.yaml",
                     "kubernetes/infra/relay-agent-identity/host-facts.yaml",
                     "kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml",
                     "kubernetes/apps/relay-agent-iac/vm/terraform-template.yaml",
                     "kubernetes/apps/relay-agent-iac/vm/terraform-pool.yaml",
                     "kubernetes/apps/relay-agent-jobs/image-build-job.yaml",
                     "kubernetes/apps/relay-agent-jobs/parity-probe-job.yaml",
                     "kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml",
                     "kubernetes/apps/relay-agent-jobs/change-notice-cronjob.yaml",
                     ".gitea/workflows/relay-agent-host-release.yaml",
                     ".gitea/workflows/relay-agent-plan-review.yaml",
                     ".gitea/workflows/relay-agent-site-render.yaml",
                     "kubernetes/apps/clusters/ai/relay-agent-release.yaml",
                     "kubernetes/infra/relay-agent-identity/identity.yaml",
                     "kubernetes/infra/relay-agent-identity/site.yaml",
                     "scripts/relay-agent-offline-check.sh"):
            self.assertIn(f"`{path}`", self.text, path)

    def test_every_human_act_maps_to_exactly_one_object_that_exists(self):
        rows = table_rows(section(self.text, "Human acts"))
        self.assertGreaterEqual(len(rows), 20)
        problems, acts = [], []
        for cells in rows:
            self.assertEqual(6, len(cells), cells)
            number, act, _who, command, done_by, reason = cells
            acts.append(act)
            self.assertEqual(str(len(acts)), number)
            self.assertTrue(command, f"act {number} has no command or commit")
            self.assertTrue(reason, f"act {number} does not say why it cannot be automated")
            match = OBJECT.match(done_by)
            if not match:
                problems.append(f"act {number}: {done_by!r} is not exactly one object")
                continue
            problems += [f"act {number}: {why}" for why in object_problems(*match.groups())]
        self.assertEqual([], problems)
        self.assertEqual(len(acts), len(set(acts)), "an act is listed once")
        # The complete list the design gives. A row that goes missing is a human act nobody is told about.
        listed = " ".join(acts).lower()
        for word in ("openbao logins of the bootstrap", "fingerprint", "public key", "pin the release key", "release tag", "sdn plan",
                     "template plan", "pool plan", "clear an approval", "plan commit", "vmid", "vnet", "image input",
                     "site value", "ca certificate", "host roles", "new run", "protect", "oa3", "abandon",
                     "orphan", "rotation", "teardown", "passphrases are recoverable", "flux unit", "heat", "public facts",
                     "allow the drill", "end the drill"):
            self.assertIn(word, listed, word)

    def test_the_acts_in_order_are_the_merges_of_the_path(self):
        """scripts/tests/relay_agent_path_of_merges.py makes exactly these merges, in this order."""
        rows = table_rows(section(self.text, "The acts in order"))
        titles = [title for title, _ in path_of_merges.PATH]
        named = [title for row in rows for title in re.findall(r"`([^`]+)`", row[1])]
        self.assertEqual(titles, [name for name in named if name in titles])
        # What else stands there in backticks is a field or a switch, not a merge that the path forgot.
        self.assertEqual([], [name for name in named if name not in titles and not re.fullmatch(r"[a-z_]+", name)])

    def test_what_the_order_does_not_have_yet_is_named_in_its_row(self):
        rows = [row for row in table_rows(section(self.text, "The acts in order")) if "**Missing in this tree:**" in row[1]]
        self.assertEqual(len(path_of_merges.MISSING), len(rows), path_of_merges.MISSING)

    def test_the_path_runs_every_test_and_every_check_of_this_work_in_one_of_its_parts(self):
        tests = ROOT / "scripts/tests"
        every = path_of_merges.suite(ROOT)
        wanted = {path.stem for path in tests.glob("test_relay_agent_*.py")}
        checks = {f"{path.stem} check" for path in (ROOT / "scripts").glob("relay_agent_*.py")
                  if '"check"' in path.read_text(encoding="utf-8")}
        self.assertTrue(checks)
        self.assertEqual(set(), (wanted | checks) - set(every))
        # Each shell test: a module starts it in the form that counts, or the path does. The second one here is also started by
        # test_relay_agent_guest_units.py, which puts its path together in the call. It takes half a minute, once along the whole path.
        by_themselves = {"test-relay-agent-sdn-deadman.sh", "test-relay-agent-vm-build-guest.sh"}
        by_modules = [script for scripts in path_of_merges.scripts_of(ROOT).values() for script in scripts]
        self.assertEqual(sorted(path.name for path in tests.glob("test-relay-agent-*.sh")), sorted([*by_modules, *by_themselves]),
                         "a module starts it, or it is named here")
        self.assertEqual(by_themselves, {name for name in every if name.endswith(".sh")})
        for parts in (1, 2, 3, 7):
            shares = [path_of_merges.share(every, {}, part, parts) for part in range(1, parts + 1)]
            self.assertEqual(sorted(every), sorted(name for share in shares for name in share), "each test in one part")

    def test_every_act_has_its_place_in_the_order_and_no_other_one_is_named(self):
        known = {row[0] for row in table_rows(section(self.text, "Human acts"))}
        rows = table_rows(section(self.text, "The acts in order"))
        self.assertEqual([str(number) for number in range(1, len(rows) - 1)] + ["any time", "R2"], [row[0] for row in rows])
        placed = {number for row in rows for number in row[2].split(", ")}
        self.assertEqual(known - {"8"}, placed)
        self.assertIn("act 8", section(self.text, "The acts in order"))
        self.assertEqual([], [row[0] for row in rows if not row[3]], "each says what waits for it")

    def test_the_jobs_are_switched_on_after_the_bootstrap_that_makes_their_token(self):
        """Two of them mount it every five minutes. Before the token exists their pods wait and pile up."""
        rows = table_rows(section(self.text, "The acts in order"))
        bootstrap = next(place for place, row in enumerate(rows) if "13" in row[2].split(", "))
        named = [place for place, row in enumerate(rows) if re.search(r"`relay-agent-jobs`", " ".join(row))]
        self.assertTrue(named)
        self.assertLess(bootstrap, min(named))

    def test_every_switch_and_every_approval_of_the_tree_is_in_the_order(self):
        body = section(self.text, "The acts in order")
        units = {path.stem for path in (ROOT / "kubernetes/apps/clusters/ai").glob("relay-agent-*.yaml")}
        workspaces = set(approval.state(ROOT / path_of_merges.review.IAC))
        hosts = {name for path in (ROOT / "ansible/host_vars").glob("ai-node*.yml")
                 for name in re.findall(r"(?m)^(relay_agent_host_(?:\w+_state|outer_drill)):", path.read_text(encoding="utf-8"))}
        suspended = {str(path.relative_to(ROOT).as_posix()) for path in (ROOT / "kubernetes/apps").glob("relay-agent-*/**/*.yaml")
                     if re.search(r"(?m)^ +suspend: true$", path.read_text(encoding="utf-8"))}
        self.assertTrue(units and hosts and len(workspaces) == 3)
        # It runs, and `suspend: true` in it is the way to stop the signer: the commit that does it must not be the first to miss it here.
        suspended.add("kubernetes/apps/relay-agent-release/host-signer-cronjob.yaml")
        for name in units | workspaces | hosts | suspended | {"may_generate", "open_until", "runs.probe", "runs.gate", "runs.gate_image", "relay_artifact"}:
            self.assertRegex(body, rf"(?<![\w-]){re.escape(name)}(?![\w-])", "a person switches this, and the order does not say when")

    def test_the_conditions_of_the_applier_are_recorded_before_a_credential_is_used(self):
        """ADR 0052 sets eleven; the unit of the first credentialed workspace is suspended while one is open."""
        text = APPLIER.read_text(encoding="utf-8")
        rows = table_rows(section(text, "Conditions before a credentialed workspace").split("**Condition 2.**")[0])
        self.assertEqual([str(number) for number in range(1, 12)], [row[0] for row in rows])
        waiting = [row[0] for row in rows if "**Open**" in row[2]]
        unit = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/relay-agent-iac-sdn.yaml").read_text(encoding="utf-8"))
        if unit["spec"]["suspend"] is not True:
            self.assertEqual([], waiting, "conditions of ADR 0052 that are still open")
        if "8" not in waiting:
            brings = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/relay-agent-source.yaml").read_text(encoding="utf-8"))
            self.assertIsNot(brings["spec"].get("suspend"), True, "condition 8 is met by a source that is switched on")
            self.assertIsNone(source.evidence(rows[7][2], (ROOT / source.KEY).read_text(encoding="utf-8")), "condition 8")

    def test_the_accounts_of_the_bootstrap_come_before_the_bootstrap(self):
        """relay-agent-release brings the two ServiceAccounts that the script logs in with."""
        body = section(APPLIER.read_text(encoding="utf-8"), "First install, in order")
        self.assertLess(body.index("`relay-agent-release`"), body.index("The owner runs the one-time bootstrap"))
        self.assertEqual(1, body.count("`relay-agent-release`"), "it is switched on once")
        before = section(BOOTSTRAP.read_text(encoding="utf-8"), "Before the bootstrap").split("\n\n**Nothing else")[0]
        self.assertIn("`relay-agent-release`", before)

    def test_no_text_names_the_login_that_the_bootstrap_does_not_use_any_more(self):
        texts = [*ROOT.glob("docs/runbooks/relay-agent-*.md"), *ROOT.glob("kubernetes/apps/relay-agent-*/**/*.yaml"),
                 *(ROOT / "scripts").glob("relay*agent*bootstrap*")]
        self.assertGreater(len(texts), 20)
        for path in texts:
            text = " ".join(path.read_text(encoding="utf-8").replace("\n#", "\n").split())
            for words in (r"30-minute (OpenBao|bootstrap) token", r"30-minute one", r"mints? (a|one|the) bootstrap token"):
                self.assertNotRegex(text, words, path.name)

    def test_condition_8_is_met_by_evidence_alone(self):
        commit, key = "`" + "ab" * 20 + "`", f"`{sample.FINGERPRINT[-16:]}`"
        self.assertIsNone(source.evidence(f"Met on 2026-01-02: {commit}, key {key}", sample.KEY))
        for record, text in (("Met", sample.KEY), (f"Met: {commit}", sample.KEY), (f"Met: key {key}", sample.KEY),
                             (f"Met: {commit}, key `{'0' * 16}`", sample.KEY), (f"Met: {commit}, key {key}", source.UNSET)):
            self.assertIsNotNone(source.evidence(record, text), record)

    def test_no_human_act_types_what_a_script_writes_or_runs_what_a_script_runs(self):
        acts = " ".join(" ".join(cells[1:4]) for cells in table_rows(section(self.text, "Human acts")))
        for word in ("site-values.yaml", "probe-config.yaml", "apply_nodes", "plan_commit", "source_commit", "seed_version",
                     "image_version", "build_attempt", "--var", "relay_agent_approval.py approve", "kubectl", "preflight",
                     "relay_agent_site.py", "RELAY_AGENT_HOST_SIGN_TOKEN", "relay-agent-host-signer"):
            self.assertNotIn(word, acts, word)
        # A command on a host is the bootstrap script's, and no other one exists.
        on_a_host = [cells for cells in table_rows(section(self.text, "Human acts")) if "root@pam" in cells[2]]
        for cells in on_a_host:
            self.assertIn("bash scripts/relay-agent-owner-bootstrap.sh", cells[3])

    def test_the_release_tag_is_never_named_without_the_check_in_front(self):
        """The signer signs every release tag on main, so the question whether the commit was tested comes before the tag."""
        op = "scripts/gitea-owner-op.sh scripts/owner-ops/relay-agent-host-tag.ops"
        (line,) = [line for line in self.text.splitlines() if op in line]
        self.assertRegex(line, r"scripts/relay-agent-host-tag-check\.py <\S+> && " + re.escape(op))

    def test_the_bootstrap_script_gets_to_a_host_by_its_program_or_the_act_waits(self):
        """The page of a block is printed from this table and is what an approval is given on. Who follows it brings no tree by hand."""
        way = "docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm"
        acts = {match[3]: cells[3] for cells in table_rows(section(self.text, "Human acts"))
                if (match := OBJECT.match(cells[4])) and match[2] == "scripts/relay-agent-owner-bootstrap.sh"}
        self.assertEqual({"host", "identity", "teardown", "rotate", "host-facts"}, set(acts))
        # The teardown needs no token of the cluster, so the services that make one are not started for it.
        for name, service in (("host", "run"), ("identity", "run-identity"), ("teardown", "--no-deps run")):
            self.assertRegex(acts[name], rf"`{re.escape(way)} dry-run --host [\w.<> ]+ --approved \"<the line>\" {name}`, the script's `--dry-run`, "
                                         rf"and then the same line with `{service}` for `dry-run`", name)
        self.assertIn(f"`{way} archive --commit ", acts["host"])
        # The line names a commit, and the switch of the forge token is one more commit.
        self.assertIn("or with a new one (`archive` again)", acts["identity"])
        for name in ("rotate", "host-facts"):
            self.assertIn("**It waits**", acts[name], name)
            self.assertNotIn(way, acts[name], "the program knows it now, so the act names the command")
        self.assertNotRegex(self.text, r"only\s+commands\s+ever\s+typed")
        self.assertNotIn("each of its prompts", self.text)

    def test_the_object_check_can_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "s.sh").write_text('case "$1" in\n  host) : ;;\n  host-all) : ;;\nesac\n', encoding="utf-8")
            (root / "w.yaml").write_text("on: push\njobs: {a: {}}\n", encoding="utf-8")
            (root / "n.yaml").write_text("kind: Terraform\nspec:\n  approvePlan: ''\n", encoding="utf-8")
            (root / "ops").mkdir()
            (root / "ops/p.ops").write_text("", encoding="utf-8")
            self.assertEqual([], object_problems("script", "s.sh", "host", root))
            self.assertEqual([], object_problems("script", "s.sh", "ops/p.ops", root))
            self.assertTrue(object_problems("script", "s.sh", "ops/missing.ops", root))
            self.assertEqual([], object_problems("workflow", "w.yaml", None, root))
            self.assertEqual([], object_problems("field", "n.yaml", "approvePlan", root))
            self.assertEqual([], object_problems("external", "relay:docs/x.md", "abandon-create", root))
            self.assertTrue(object_problems("script", "s.sh", "identity", root))
            self.assertTrue(object_problems("script", "s.sh", "hos", root))
            self.assertTrue(object_problems("script", "missing.sh", "host", root))
            self.assertTrue(object_problems("workflow", "n.yaml", None, root))
            self.assertTrue(object_problems("workflow", "w.yaml", "extra", root))
            self.assertTrue(object_problems("field", "n.yaml", "approve", root))
            self.assertTrue(object_problems("field", "n.yaml", None, root))
            self.assertTrue(object_problems("external", "docs/x.md", "abandon-create", root))
        for cell in ("", "the owner", "script: `a` and workflow: `b`", "script: `a` `b` `c`", "prose `a`"):
            self.assertIsNone(OBJECT.match(cell), cell)

    def test_no_proxmox_credential_is_a_ci_secret(self):
        body = section(self.text, "Secret names")
        self.assertIn("af/relay-agent-iac/pve-sdn", body)
        self.assertIn("af/relay-agent-iac/pve-vm", body)
        self.assertIn("af/relay-agent-iac/state-encryption", body)
        ci = section(self.text, "CI secrets")
        self.assertTrue(ci.strip().startswith("None."), "no CI secret")
        self.assertEqual([], table_rows(ci))
        self.assertNotIn("RELAY_AGENT_HOST_SIGN_TOKEN", self.text)
        for path in sorted((ROOT / ".gitea/workflows").glob("relay-agent-*.yaml")):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"\$\{\{[^}]*\bsecrets\b", path.name)

    def test_the_privilege_tables_keep_the_tokens_apart(self):
        body = section(self.text, "Token privileges")
        t_vm, t_sdn = section(self.text, "T-vm"), section(self.text, "T-sdn")
        for name in ("VM.Allocate", "VM.Clone", "VM.GuestAgent.FileWrite", "Datastore.AllocateSpace", "SDN.Use"):
            self.assertIn(name, t_vm, name)
        self.assertIn("SDN.Allocate", t_sdn)
        self.assertNotIn("SDN.Allocate", "\n".join(" ".join(row[1:]) for row in table_rows(t_vm)))
        for never in ("VM.GuestAgent.Unrestricted", "Permissions.Modify", "Datastore.Allocate`", "Pool.Allocate", "Sys.Modify"):
            self.assertIn(never, body, never)
            self.assertNotIn(never, "\n".join(" ".join(row[1:]) for row in table_rows(t_vm) + table_rows(t_sdn)))
        self.assertNotIn("VM.Monitor", body.replace("there is no `VM.Monitor`", ""))

    def test_teardown_is_the_reverse_order(self):
        body = section(self.text, "Teardown order")
        order = ["test_vm_enabled", "relay-agent-pool", "relay-agent-template", "relay-agent-sdn",
                 "signed host tag", "relay-agent-owner-bootstrap.sh` `teardown", "openbao-provision-job.yaml",
                 "Stage 4", "The Flux files go", "relay-agent-release.yaml", "tofu-controller.yaml"]
        self.assertNotIn("kubectl", body, "the last act of a teardown is a commit")
        positions = [body.find(word) for word in order]
        self.assertNotIn(-1, positions, dict(zip(order, positions)))
        self.assertEqual(sorted(positions), positions)


class SmallPath(unittest.TestCase):
    """The program of the path of merges on a small tree, whose tests and steps the test makes."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "scripts/tests").mkdir(parents=True)

    def git(self, *args):
        return path_of_merges.command(self.root, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args)

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "all")
        return self.git("rev-parse", "HEAD")

    def along(self, only, *commits, jobs="2"):
        """-> (the exit status of the program on a path of these COMMITS, what it printed)."""
        said = io.StringIO()
        with mock.patch.multiple(path_of_merges, Estate=lambda directory: mock.Mock(root=self.root, git=self.git), NEIGHBOURS={},
                                 walk=lambda estate: [("a step", commit) for commit in commits]), contextlib.redirect_stdout(said):
            return path_of_merges.main(["--only", only, "--jobs", jobs]), said.getvalue()


@WHERE_RUNNERS_DO
class RunsOfThePath(SmallPath):
    """How often the path starts a test: once for each state of the files that the test reads."""

    MODULE = '''import os
import pathlib
import signal
import subprocess
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
STATE = (ROOT / "state").read_text()
with open({starts!r}, "a") as starts:
    starts.write(STATE)


class Case(unittest.TestCase):
    def test_it(self):
        {does}
'''
    # What `state` and `more` hold after each step. After the last one there is a new file besides, in a folder that no test lists.
    STEPS = ("ax", "bx", "bx", "by", "cy", "cy")
    DOES = {
        # With WAIT_FOR, all but the first one wait until so many have started.
        "plain": 'begun = time.monotonic()\n'
                 '        while STATE != "a" and len(pathlib.Path({starts!r}).read_text()) < int(os.environ.get("WAIT_FOR", 0)):\n'
                 '            self.assertLess(time.monotonic() - begun, 30, "the others do not start")\n            time.sleep(0.05)',
        "fails": 'self.assertNotEqual(STATE, "b")',
        "once": 'self.assertFalse(STATE == "b" and not (path := pathlib.Path({starts!r} + "-once")).exists() and not path.touch())',
        "further": 'STATE == "b" and (ROOT / "more").read_text()  # what the first run does not read',
        "history": 'subprocess.run(["git", "log", "-1"], cwd=ROOT, check=True, capture_output=True)',
        "index": 'subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True)',
        # It leaves a program behind, and after the steps 1 to 3 it is ended as at the limit, by what the clock of `timeout` sends.
        "leaves": 'child = subprocess.Popen(["sleep", "40"], env=dict())\n'
                  '        with open({starts!r} + "-children", "a") as children:\n            print(child.pid, file=children)\n'
                  '        STATE == "b" and (os.kill(os.getppid(), signal.SIGALRM), child.wait())',
    }
    # A program that does not end and does not listen to TERM, and neither does its child. It writes the numbers of both into the file $0.
    STAYS = ("sh", "-c", 'trap "" TERM; echo it began; sleep 40 & echo $! $$ >"$0.new"; mv "$0.new" "$0"; wait')

    def setUp(self):
        super().setUp()
        self.starts = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if not path_of_merges.keeps_access_times(self.starts):
            self.skipTest("this file system keeps no access times, so every test runs after every step")
        for name, does in self.DOES.items():
            starts = str(self.starts / name)
            (self.root / f"scripts/tests/test_relay_agent_{name}.py").write_text(
                self.MODULE.format(starts=starts, does=does.format(starts=starts)), encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs/page").write_text("", encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.steps = []
        for number, (state, more) in enumerate(self.STEPS):
            for name, text in (("state", state), ("more", more), ("docs/page", str(number))):
                (self.root / name).write_text(text, encoding="utf-8")
            if number == len(self.STEPS) - 1:
                (self.root / "docs/one-more-page").write_text("", encoding="utf-8")
            self.steps.append(self.commit())

    def started(self):
        """{test: the states on which it was started, sorted}"""
        return {name: "".join(sorted((self.starts / name).read_text())) for name in self.DOES if (self.starts / name).exists()}

    def test_one_step_of_those_with_the_same_files_runs_first_and_saves_the_others(self):
        status, said = self.along("agent_(?!leaves)", *self.steps, jobs="4")
        started = self.started()
        # `once` is red after step 1 alone. One of the two others, or both, then run, and they are green: a red run saves nobody.
        self.assertIn(started.pop("once"), ("abbc", "abbbc"), said)
        self.assertEqual(started, {"plain": "abc", "fails": "abbbc", "further": "abbc", "history": "abbbcc", "index": "abcc"}, said)
        red = re.findall(r"(?m)^FAIL +(\d) a step: .*\n((?:  RED .*\n(?: {6}.*\n)+)+)", said)
        self.assertEqual([(step, re.findall(r"  RED test_relay_agent_(\w+)", why)) for step, why in red],
                         [("1", ["fails", "once"]), ("2", ["fails"]), ("3", ["fails"])], said)
        self.assertEqual(status, 1)
        self.assertEqual(re.findall(r"(?m)^(?:ok  |FAIL) +(\d) a step: ", said), [*"012345"], "the log has the steps in their order")

    def runs(self, pid):
        """Whether it runs. What was killed may still have its entry (Z or X)."""
        try:
            return re.search(r"\) (\w)", Path(f"/proc/{pid}/stat").read_text())[1] not in "ZX"
        except (FileNotFoundError, ProcessLookupError):
            return False

    def assert_ended(self, pids):
        """The system needs a moment for it. They would go on for 40 seconds."""
        begun = time.monotonic()
        while any(map(self.runs, pids)) and time.monotonic() - begun < 10:
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if self.runs(pid)], [], "they still run")

    def test_nothing_of_a_test_goes_on_after_it_and_one_without_an_end_saves_nobody(self):
        status, said = self.along("leaves", *self.steps, jobs="3")
        self.assertEqual((status, self.started()), (1, {"leaves": "abbbc"}), said)
        self.assertEqual(said.count("  RED test_relay_agent_leaves\n"), 3, said)
        children = (self.starts / "leaves-children").read_text().split()
        self.assertEqual(len(children), 5)
        self.assert_ended(children)

    def test_all_of_it_ends_at_the_limit(self):
        place, pids = self.starts / "place", self.starts / "pids"
        clone = path_of_merges.Clone(mock.Mock(root=self.root), place)
        clone.at(self.steps[0])
        begun = time.monotonic()
        with mock.patch.object(path_of_merges, "TIMEOUT", 5):
            status, output, _ = clone.run((*self.STAYS, str(pids)))
        self.assertLess(time.monotonic() - begun, 35, "it went on to its own end")
        self.assertEqual((status, output), (124, "it began\n\nno end after 5 seconds"))
        self.assert_ended(pids.read_text().split())
        # A good end is good, also when the clock has reached the limit meanwhile. For `timeout` a 0 is no limit at all.
        with mock.patch.object(path_of_merges, "TIMEOUT", 0):
            self.assertEqual(clone.run(("echo", "done"))[:2], (0, "done\n"))

    def test_all_of_it_ends_when_the_program_is_taken_away(self):
        """As with a cancelled run. Nobody is there then to kill what does not listen to TERM."""
        place, pids = self.starts / "place", self.starts / "pids"
        text = ("import pathlib, sys, types\nimport relay_agent_path_of_merges as path\n"
                "clone = path.Clone(types.SimpleNamespace(root=sys.argv[1]), pathlib.Path(sys.argv[2]))\n"
                "clone.at(sys.argv[3])\nclone.run(sys.argv[4:])\n")
        program = subprocess.Popen([sys.executable, "-c", text, str(self.root), str(place), self.steps[0], *self.STAYS, str(pids)],
                                   cwd=ROOT / "scripts/tests")
        try:
            begun = time.monotonic()
            while not pids.exists():
                self.assertEqual((program.poll(), time.monotonic() - begun < 30), (None, True), "it did not begin")
                time.sleep(0.05)
        finally:
            program.kill()
            program.wait()
        self.assert_ended(pids.read_text().split())

    def test_one_place_is_enough(self):
        status, said = self.along("plain|fails", *self.steps, jobs="1")
        self.assertEqual((status, self.started()), (1, {"plain": "abc", "fails": "abbbc"}), said)

    def test_three_starts_instead_of_six(self):
        """Six steps with three states of its files: with the groups one start for each state, and without them one for each step."""
        status, said = self.along("plain", *self.steps, jobs="6")
        self.assertEqual((status, self.started()), (0, {"plain": "abc"}), said)
        (self.starts / "plain").unlink()
        alone = mock.patch.object(path_of_merges.Tests, "_groups", lambda _, name, rows: [[number] for number in range(1, len(rows))])
        with alone, mock.patch.dict(os.environ, WAIT_FOR="6"):
            status, said = self.along("plain", *self.steps, jobs="6")
        self.assertEqual((status, self.started()), (0, {"plain": "abbbcc"}), said)

    def test_without_the_groups_every_step_stands_alone_and_the_log_says_so(self):
        with mock.patch.object(path_of_merges.Tests, "_groups", side_effect=OSError("no such blob")):
            status, said = self.along("plain", *self.steps)
        line = "path-of-merges: no groups for test_relay_agent_plain: OSError: no such blob\n"
        self.assertEqual((status, said.count(line), {*self.started()["plain"]}), (0, 1, {*"abc"}), said)

    def test_an_error_of_the_program_ends_it(self):
        with mock.patch.object(path_of_merges.Tests, "_the_same", side_effect=OSError("no such blob")), self.assertRaises(OSError):
            self.along("further", *self.steps)

    def no_thread(self, at, how):
        """The pool refuses one task, the one with the number AT. In CPython a task is in the queue before the pool asks the system for a
        thread. So it may still run later ("queued"), or has even run by then in another place ("ran"). After the pool's end it is
        "lost"."""
        submit, tasks = concurrent.futures.ThreadPoolExecutor.submit, itertools.count(1)

        def refuses(pool, task, *arguments):
            refused = next(tasks) == at
            if not refused or how == "queued":
                submit(pool, task, *arguments)
            elif how == "ran":
                task(*arguments)
            if refused:
                raise RuntimeError("can't start new thread")

        return mock.patch.object(concurrent.futures.ThreadPoolExecutor, "submit", refuses)

    def test_nobody_waits_for_a_step_that_the_pool_does_not_take(self):
        """One place, so the order is the same each time: task 1 is the first step, 2 and 3 begin the two groups (the steps 1 to 3, and the
        steps 4 and 5), and 4 to 6 are what is left of them (the steps 2, 3 and 5)."""
        name, estate = "test_relay_agent_plain", mock.Mock(root=self.root, git=self.git)
        with mock.patch.object(path_of_merges, "NEIGHBOURS", {}):
            wanted = {name: path_of_merges.suite(self.root)[name]}
        for case, (at, how, without) in enumerate((
                (2, "lost", {1, 2, 3, 4, 5}), (3, "queued", {4, 5}), (3, "ran", {5}), (4, "lost", {2, 3}), (4, "queued", {2, 3}),
                (4, "ran", {3}), (5, "queued", {3}), (6, "lost", {5}))):
            tests = path_of_merges.Tests(estate, self.starts / f"case-{case}", 1, wanted)
            with self.no_thread(at, how):
                found = [step[name] for step in tests.along(self.steps)]
                self.assertEqual(concurrent.futures.wait(found, 30).not_done, set(), (at, how, "somebody would wait for ever"))
                tests.pool.shutdown()
            self.assertEqual({number for number, step in enumerate(found) if step.exception()}, without, (at, how))
        with self.no_thread(3, "lost"), self.assertRaisesRegex(RuntimeError, "can't start new thread"):
            self.along("plain", *self.steps, jobs="1")
        # The first tasks come from the program itself. There the error ends it at once.
        with self.no_thread(1, "lost"), self.assertRaisesRegex(RuntimeError, "can't start new thread"):
            self.along("plain", *self.steps, jobs="1")


class ShellTestsOfThePath(SmallPath):
    """Which test-relay-agent-*.sh the path of merges starts, and that a module which starts one itself runs it there."""

    MODULE = '''import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

BASH = shutil.which("bash")
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/tests/test-relay-agent-new.sh"


class New(unittest.TestCase):
    def test_it(self):
        done = subprocess.run([BASH, SCRIPT], cwd=ROOT, capture_output=True, text=True, timeout=9)
        self.assertEqual(done.returncode, 0, done.stdout)
'''
    CLASS, TEST, CALL, ASK = "class New", "    def test_it", "        done = subprocess", "        self.assertEqual("

    def put(self, name, *changes, script="echo it ran"):
        """A shell test and the module that starts it in a form that counts, with CHANGES: what stands there, what instead, and so on."""
        text = self.MODULE
        for old, new in zip(changes[::2], changes[1::2], strict=True):
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        for path, content in ((f"test-relay-agent-{name}.sh", f"{script}\n"),
                              (f"test_relay_agent_{name}.py", text.replace("-new.sh", f"-{name}.sh"))):
            (self.root / "scripts/tests" / path).write_text(content, encoding="utf-8", newline="\n")

    def started_by_the_module(self, *changes):
        self.put("new", *changes)
        every = path_of_merges.suite(self.root)
        self.assertEqual("-v" in every["test_relay_agent_new"], "test-relay-agent-new.sh" not in every)
        return "test-relay-agent-new.sh" not in every

    def test_a_module_starts_it_in_the_forms_that_count(self):
        for what, *changes in (
                ("as it is",),
                ("its path in the call", "BASH, SCRIPT", '"bash", "scripts/tests/test-relay-agent-new.sh"'),
                ("its name beside the module", "BASH, SCRIPT", "BASH, str(SCRIPT)",
                 '"scripts/tests/test-relay-agent-new.sh"', 'Path(__file__).with_name("test-relay-agent-new.sh")'),
                ("no directory, more options", "cwd=ROOT", 'check=True, encoding="utf-8", errors="replace"'),
                ("a test with a docstring", self.CALL, '        """What it does."""\n' + self.CALL),
                ("a class with a docstring", self.TEST, '    """Of what."""\n\n' + self.TEST),
                ("a class that can be skipped", self.CLASS, "@unittest.skipIf(BASH is None, 'no bash')\n" + self.CLASS),
                ("another test beside it", self.TEST, "    def test_other(self):\n        pass\n\n" + self.TEST)):
            with self.subTest(what):
                self.assertTrue(self.started_by_the_module(*changes))
        (self.root / "scripts/tests/test_relay_agent_new.py").unlink()
        self.assertIn("test-relay-agent-new.sh", path_of_merges.suite(self.root), "its module is gone")

    def test_in_any_other_form_the_path_starts_it_by_itself(self):
        for what, *changes in (
                # What is asked, and when.
                ("an early return", self.ASK, "        if done.returncode: return\n" + self.ASK),
                ("the name given again", self.ASK, "        done = subprocess.run([BASH, '-c', ':'])\n" + self.ASK),
                ("asked on one condition", self.ASK, "        if done.stdout: self.assertEqual("),
                ("nothing asked", "returncode, 0", "stdout, done.stdout"),
                ("another question", "assertEqual", "assertNotEqual"),
                ("another end", "returncode, 0", "returncode, 3"),
                ("the end of another run", "done.returncode", "other.returncode"),
                ("a statement before", self.CALL, "        other = None\n" + self.CALL),
                ("a loop", "done = ", "for _ in (): done = "),
                ("a part of a test", "done = ", "with self.subTest(): done = "),
                ("a generator", "done.stdout)\n", "done.stdout)\n        yield\n"),
                ("a generator by an option", "timeout=9", "timeout=(yield)"),
                # Which file, and with what.
                ("a parameter", "test_it(self)", "test_it(self, SCRIPT='scripts/tests/other.sh')"),
                ("another program", "subprocess.run", "mock.Mock"),
                ("another shell", 'which("bash")', 'which("true")'),
                ("a check of the syntax", "BASH, SCRIPT", "BASH, '-n', SCRIPT"),
                ("an argument", "BASH, SCRIPT", "BASH, SCRIPT, '--help'"),
                ("a longer name", ".sh", ".sh.fixture"),
                ("a longer name in the call", "SCRIPT]", '"scripts/tests/test-relay-agent-new.sh.fixture"]'),
                ("another directory", "tests/", "tests/old/"),
                ("two parts", "tests/test", 'tests/" + "test'),
                ("one of two", '.sh"', '.sh" if BASH else "scripts/tests/other.sh"'),
                ("beside another file", '"scripts/tests/test-relay-agent-new.sh"', "Path('/x').with_name('test-relay-agent-new.sh')"),
                ("a constant that may be another one", self.CLASS, "if BASH:\n    SCRIPT = 'scripts/tests/other.sh'\n\n\n" + self.CLASS),
                ("a path under the root", "BASH, SCRIPT", 'BASH, str(ROOT / "scripts/tests/test-relay-agent-new.sh")'),
                ("a file beside it", "BASH, SCRIPT", "BASH, str(Path(SCRIPT).parent / 'helper.sh')"),
                ("another name beside it", "BASH, SCRIPT", "BASH, Path(SCRIPT).with_name('helper.sh')"),
                ("its name beside the module, in the call", "BASH, SCRIPT", "BASH, Path(__file__).with_name('test-relay-agent-new.sh')"),
                ("a copy", "BASH, SCRIPT", "BASH, str(ROOT / 'copy' / Path(SCRIPT).name)"),
                ("another call around it", "BASH, SCRIPT", "BASH, repr(SCRIPT)"),
                ("another place", "cwd=ROOT", "cwd='/'"),
                ("another root", "parents[2]", "parents[1]"),
                ("an environment", "text=True", "env={}"),
                ("an input", "text=True", "input=''"),
                ("options from elsewhere", "text=True", "**{}"),
                ("its output in the log", "capture_output=True, ", ""),
                # What stands around the test.
                ("no test", "test_it", "it"),
                ("a failure that is expected", self.TEST, "    @unittest.expectedFailure\n" + self.TEST),
                ("a decorator of the test", self.TEST, "    @mock.patch('subprocess.run')\n" + self.TEST),
                ("a decorator of the class", self.CLASS, "@mock.patch('subprocess.run')\n" + self.CLASS),
                ("a class with more in it", self.TEST, "    def setUp(self):\n        pass\n\n" + self.TEST),
                ("another base", "unittest.TestCase", "mock.Mock"),
                ("a second base", "unittest.TestCase", "mock.Mock, unittest.TestCase"),
                ("a second class of the name", "done.stdout)\n", "done.stdout)\n\n\nclass New(unittest.TestCase):\n    pass\n"),
                ("a second test of the name", "done.stdout)\n", "done.stdout)\n\n    def test_it(self):\n        pass\n"),
                ("another subprocess.run", self.CLASS, "subprocess.run = mock.Mock()\n" + self.CLASS)):
            with self.subTest(what):
                self.assertFalse(self.started_by_the_module(*changes))

    @WHERE_RUNNERS_DO
    def test_a_script_that_did_not_run_or_ended_badly_is_red_on_the_path(self):
        skip, not_ok, no_end = "@unittest.skipIf(True, 'no tool')\n", "New.test_it does not say ok", "no bash ended it"
        none = "def load_tests(*_):\n    return unittest.TestSuite([unittest.FunctionTestCase(lambda: None)])\n\n\n"
        again = ("\n\nclass %s(unittest.TestCase):\n    def test_it_too(self):\n"
                 "        subprocess.run([BASH, SCRIPT], env={'END': '%s'})\n")
        ran, bad, end = "echo it ran", "exit 3", "done.stdout)\n"
        doc = "        '''What it does.'''\n" + self.CALL
        cases = {"good": ((), ran, None), "says": ((self.CALL, doc), ran, None),
                 "skip": ((self.TEST, f"    {skip}{self.TEST}"), ran, f"{not_ok}, and {no_end}"),
                 "class": ((self.CLASS, skip + self.CLASS), ran, f"{not_ok}, and {no_end}"),
                 "none": ((self.CLASS, none + self.CLASS), ran, f"{not_ok}, and {no_end}"), "fails": ((), bad, "3 != 0"),
                 # Another test starts it: in the place of the one that counts, before it and behind it, and once more with another end.
                 "before": ((self.TEST, f"    {skip}{self.TEST}", end, end + again % ("Early", 0)), ran, not_ok),
                 "behind": ((self.TEST, f"    {skip}{self.TEST}", end, end + again % ("Other", 0)), ran, not_ok),
                 "documented": ((self.TEST, f"    {skip}{self.TEST}", self.CALL, doc, end, end + again % ("Other", 0)), ran, not_ok),
                 "twice": ((end, end + again % ("Other", 3)), "exit ${END:-0}", "bash ended it with 0, 3"),
                 # The module says ok, and it was another file that it started, or none. The form does not show that.
                 "imported": ((self.CLASS, "from other import ONE as SCRIPT\n\n\n" + self.CLASS), bad, no_end),
                 "copied": ((self.CLASS, "from other import COPY as SCRIPT\n\n\n" + self.CLASS), bad, no_end),
                 "nothing": (("import subprocess\n", "import other as subprocess\n"), bad, no_end)}
        for name, (changes, script, _) in cases.items():
            self.put(name, *changes, script=script)
        (self.root / "scripts/tests/old").mkdir()
        other = ("import types\n\nONE, COPY = 'scripts/tests/other.sh', 'scripts/tests/old/test-relay-agent-copied.sh'\n\n\n"
                 "def run(*_, **__):\n    return types.SimpleNamespace(returncode=0, stdout='')\n")
        for path, text in (("other.sh", ""), ("old/test-relay-agent-copied.sh", ""), ("other.py", other)):
            (self.root / "scripts/tests" / path).write_text(text, encoding="utf-8")
        # This module says ok although its script ended with 3. So it is none that starts it, and the path does.
        self.put("early", self.ASK, "        if done.returncode: return\n" + self.ASK, script="echo a fault; exit 3")
        self.git("init", "-q", "-b", "main")
        head = self.commit()
        status, said = self.along("test-relay-agent-good.sh", head)
        self.assertEqual((status, "test_relay_agent_good starts test-relay-agent-good.sh\n" in said), (0, True), said)
        self.assertNotIn("test_relay_agent_says", said)
        status, said = self.along("", head)
        self.assertEqual(status, 1, said)
        red = dict(re.findall(r"  RED test_relay_agent_(\w+) \(it starts test-relay-agent-\1\.sh\)\n((?: {6}.*\n)+)", said))
        self.assertEqual({name for name, (*_, why) in cases.items() if why}, set(red), said)
        for name, output in red.items():
            why = cases[name][-1]
            self.assertIn(why if name == "fails" else
                          f"no good run of test-relay-agent-{name}.sh, and the path starts it nowhere else: {why}\n", output)
        self.assertIn("  RED test-relay-agent-early.sh\n      a fault\n", said)
        self.assertEqual(said.count("  RED "), len(red) + 1, said)

    @WHERE_RUNNERS_DO
    def test_the_run_after_one_step_proves_nothing_for_the_next(self):
        late = "(ROOT / 'scripts/late').exists()"
        self.put("good", self.TEST, f"    @unittest.skipIf({late}, 'no tool')\n{self.TEST}",
                 "done.stdout)\n", f"done.stdout)\n\n\nif {late}:\n    print('test_it (New) ... ok', flush=True)\n")
        self.git("init", "-q", "-b", "main")
        first = self.commit()
        (self.root / "scripts/late").write_text("", encoding="utf-8")
        status, said = self.along("", first, self.commit(), jobs="1")
        self.assertEqual((status, said.count("  RED "), said.count("nowhere else: no bash ended it\n")), (1, 1, 1), said)

    @WHERE_RUNNERS_DO
    def test_a_step_that_changes_a_test_stops_the_path(self):
        self.put("good")
        self.git("init", "-q", "-b", "main")
        first = self.commit()
        (self.root / "scripts/other.sh").write_text("echo\n", encoding="utf-8")
        last = self.commit()
        self.assertEqual(self.along("", first, last)[0], 0)
        for name in ("test_relay_agent_good.py", "test-relay-agent-good.sh", "test_relay_agent_late.py"):
            # There and back: the first commit and the last one have the same tests.
            path = f"scripts/tests/{name}"
            file = self.root / path
            before = file.read_bytes() if file.exists() else None
            file.write_bytes((before or b"") + b"# changed\n")
            first, changed = last, self.commit()
            file.unlink() if before is None else file.write_bytes(before)
            last = self.commit()
            status, said = self.along("", first, changed, last)
            self.assertEqual((status, f"FAIL a step of the path changes {path}. " in said, " ran, " in said), (1, True, False), said)


class RewrittenRunbooks(unittest.TestCase):
    def test_no_hand_command_is_left_outside_the_bootstrap_reference(self):
        for path in REWRITTEN:
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding="utf-8")
                self.assertEqual([], hand_commands_outside_reference(text))

    def test_the_hand_command_check_can_fail(self):
        page = "# T\n\n## Apply\n\n```bash\npveum user token add a b\n```\n\n## Reference: what the bootstrap script runs\n\npveum user token add a b\n"
        self.assertEqual([("Apply", "pveum user token add")], hand_commands_outside_reference(page))
        self.assertEqual([], hand_commands_outside_reference(page.replace("## Apply", "## Reference (bootstrap script)")))
        self.assertTrue(hand_commands_outside_reference("intro\njust relay-agent-vnet-dns --limit x\n"))
        self.assertFalse(is_bootstrap_reference("Reference"))
        self.assertFalse(is_bootstrap_reference("The bootstrap script"))

    def test_each_points_at_the_index_and_keeps_its_not_proved_list(self):
        for path in REWRITTEN:
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding="utf-8")
                self.assertIn("relay-agent-automation.md", text)
                titles = [title for title, _ in sections(text)]
                kept = [title for title in titles if title in ("Not proved", "What is not proved")]
                self.assertEqual(1, len(kept), titles)
                body = section(text, kept[0])
                entries = len(table_rows(body)) + len(re.findall(r"(?m)^(?:\d+\.|-) ", body))
                self.assertGreaterEqual(entries, 6, "the list of unproved points was cut")

    def test_no_page_tells_a_person_to_apply_from_a_machine(self):
        """A plan or an apply is the controller's; a host converge is the host's own. Reading commands stay."""
        for path in REWRITTEN:
            text = (ROOT / path).read_text(encoding="utf-8")
            for title, body in sections(text):
                if is_bootstrap_reference(title):
                    continue
                for line in body.splitlines():
                    with self.subTest(path=path, line=line):
                        self.assertNotRegex(line, r"^\s*tofu\b.*\b(apply|destroy|init|plan)\b")
                        self.assertNotRegex(line, r"^\s*(cd ansible && .*)?ansible-playbook\b")
                        self.assertNotRegex(line, r"^\s*(just (plan|apply)|qm (create|clone|destroy|set|start|stop))\b")


class Justfile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = JUSTFILE.read_text(encoding="utf-8")

    def test_no_apply_recipe_for_the_relay_agent_roles(self):
        for name in REMOVED_RECIPES:
            self.assertNotRegex(self.text, rf"(?m)^{re.escape(name)}\b", name)
        for line in self.text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            self.assertFalse("ansible-playbook" in line and re.search(r"relay_agent_(?!skill)", line), line)
            self.assertFalse("ansible-playbook" in line and "relay-agent-host" in line, line)
            self.assertFalse(re.search(r"\btofu\b.*relay-agent.*\b(apply|destroy|plan|init)\b", line), line)
        names = set(re.findall(r"(?m)^(relay-agent-[a-z0-9-]+)\b[^\n]*:", self.text))
        self.assertEqual(ALLOWED_RECIPES, names)

    def test_the_one_recipe_runs_the_offline_check(self):
        self.assertIn("\nrelay-agent-offline-check:\n    bash scripts/relay-agent-offline-check.sh\n", self.text)

    @unittest.skipIf(JUST is None, "just is not installed")
    def test_just_list_shows_no_apply_recipe(self):
        run = subprocess.run([JUST, "--justfile", str(JUSTFILE), "--list", "--unsorted"], capture_output=True,
                             text=True, cwd=str(ROOT), timeout=60)
        self.assertEqual(0, run.returncode, run.stderr)
        listed = set(re.findall(r"(?m)^\s+(relay-agent-[a-z0-9-]+)", run.stdout))
        self.assertEqual(ALLOWED_RECIPES, listed)


class StubsNotFirst(Exception):
    pass


STUB_PYTHON = """\
#!/usr/bin/env bash
# Stand-in for python3/python. Logs its arguments; fails when they contain $STUB_FAIL.
printf 'python %s\\n' "$*" >>"$STUB_LOG"
if [[ -n "${STUB_FAIL:-}" && "$*" == *"$STUB_FAIL"* ]]; then
  echo "stand-in: failing on purpose" >&2
  exit 1
fi
exit 0
"""

STUB_TOFU = """\
#!/usr/bin/env bash
printf 'tofu %s\\n' "$*" >>"$STUB_LOG"
if [[ -n "${STUB_FAIL:-}" && "tofu $*" == *"$STUB_FAIL"* ]]; then
  exit 3
fi
exit 0
"""


def says_tofu(name, texts, seen=()):
    """Whether TEXTS[NAME], or one of TEXTS that it imports, has the word tofu, other than in tofu-controller. A test that is skipped
    without the program has to name it, also when it looks for it through a variable. Any other use of the word counts as well."""
    if re.search(r"\btofu\b(?!-controller)", texts[name]):
        return True
    imported = {word for node in ast.walk(ast.parse(texts[name])) if isinstance(node, (ast.Import, ast.ImportFrom))
                for path in (*(alias.name for alias in node.names), getattr(node, "module", None) or "") for word in path.split(".")}
    return any(says_tofu(other, texts, (*seen, name)) for other in imported & set(texts) - {*seen, name})


VALIDATOR = 'sub = parser.add_subparsers()\nsub.add_parser("check", help="validate the committed file")\n'

REQUIRED_VALIDATORS = ("scripts/edge/agent_pins.py", "scripts/relay_agent_sdn.py",
                       "scripts/relay_agent_outer_filter.py", "scripts/relay_agent_firewall.py")


@unittest.skipIf(BASH is None, "bash not available")
class OfflineCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="relay-agent-offline-check-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = os.path.join(self.tmp, "bin")
        self.repo = os.path.join(self.tmp, "repo")
        self.log = os.path.join(self.tmp, "calls.log")
        os.makedirs(self.bin)
        for name, body in (("python3", STUB_PYTHON), ("python", STUB_PYTHON), ("tofu", STUB_TOFU)):
            self.write(os.path.join(self.bin, name), body)
        self.put("scripts/relay-agent-offline-check.sh", CHECK.read_text(encoding="utf-8"))
        for path in REQUIRED_VALIDATORS + ("scripts/relay_agent_extra.py", "scripts/relay-agent-host-thing.py"):
            self.put(path, VALIDATOR)
        # No subcommand named "check": a library, and a tool whose subcommands only end in -check.
        self.put("scripts/relay_agent_some_lib.py", "def check():\n    return 'checked'\n")
        self.put("scripts/relay-agent-other-tool.py", 'sub.add_parser("status-check")\nrun(check=False)\n')
        self.put("scripts/tests/test_relay_agent_a.py", "")
        self.put("scripts/tests/test_relay_agent_b.py", "")
        self.put("scripts/tests/test_other_thing.py", "")
        self.put("scripts/relay-agent-x.sh", "#!/usr/bin/env bash\ntrue\n")
        self.put("scripts/tests/test-relay-agent-x.sh", '#!/usr/bin/env bash\nexit "${X_TEST_EXIT:-0}"\n')
        self.put("ansible/roles/relay_agent_r/files/tool.sh", "#!/usr/bin/env bash\ntrue\n")
        self.put("kubernetes/infra/relay-agent-sdn/main.tf", "")
        self.put("kubernetes/infra/relay-agent-pool/main.tf", "")
        self.put("kubernetes/infra/relay-agent-identity/identity.yaml", "a: null\n")
        self.put("tofu/relay-agent-vm.tf", "")
        self.put("kubernetes/apps/relay-agent-iac/site/site-values.yaml", "a: 1\n")
        self.put(".gitea/workflows/relay-agent-x.yaml", "on: push\n")

    @staticmethod
    def write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.chmod(path, 0o755)

    def put(self, rel, text):
        self.write(os.path.join(self.repo, *rel.split("/")), text)

    def env(self, **extra):
        """The stand-ins' directory goes FIRST on PATH, in the native form (Git Bash converts it)."""
        e = dict(os.environ)
        e["PATH"] = self.bin + os.pathsep + e["PATH"]
        e["STUB_LOG"] = self.log.replace("\\", "/")
        for name in ("STUB_FAIL", "X_TEST_EXIT", "RELAY_AGENT_OFFLINE_CHECK_TOFU",
                     "RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU"):
            e.pop(name, None)
        e.update(extra)
        return e

    def assert_stubs_first(self, env):
        """Abort unless bash resolves every interpreter the script can start to a stand-in."""
        probe = ('for t in python3 python tofu; do p=$(command -v "$t") || p="<none>"; '
                 'if command -v cygpath >/dev/null 2>&1 && [ "$p" != "<none>" ]; then p=$(cygpath -m "$p"); fi; '
                 'echo "$t=$p"; done')
        out = subprocess.run([BASH, "-c", probe], capture_output=True, text=True, env=env, timeout=30).stdout
        tools = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        want = os.path.normcase(os.path.normpath(self.bin))
        for tool in ("python3", "python", "tofu"):
            got = tools.get(tool, "<none>")
            if got == "<none>" or os.path.normcase(os.path.normpath(os.path.dirname(got))) != want:
                raise StubsNotFirst(f"{tool} resolves to {got}, not the stand-in in {self.bin}: refusing to run")

    def run_check(self, *options, **extra):
        env = self.env(**extra)
        self.assert_stubs_first(env)
        if os.path.exists(self.log):
            os.remove(self.log)
        script = os.path.join(self.repo, "scripts", "relay-agent-offline-check.sh").replace("\\", "/")
        run = subprocess.run([BASH, script, *options], capture_output=True, text=True, env=env, cwd=self.tmp, timeout=300)
        calls = []
        if os.path.exists(self.log):
            with open(self.log, encoding="utf-8") as handle:
                calls = [line for line in handle.read().splitlines() if line]
        return run, calls

    def assert_fails(self, needle, *options, **extra):
        run, _ = self.run_check(*options, **extra)
        self.assertNotEqual(0, run.returncode, run.stdout + run.stderr)
        self.assertRegex(run.stdout, rf"FAIL .*{re.escape(needle)}")
        self.assertIn("relay-agent-offline-check: FAILED", run.stdout)

    def test_the_guard_refuses_when_the_stand_ins_are_not_first(self):
        env = self.env()
        env["PATH"] = os.environ["PATH"]
        with self.assertRaises(StubsNotFirst):
            self.assert_stubs_first(env)

    def test_a_clean_tree_passes_and_every_step_ran(self):
        run, calls = self.run_check()
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        self.assertIn("relay-agent-offline-check: all steps passed", run.stdout)
        self.assertNotIn("FAIL", run.stdout)
        for path in REQUIRED_VALIDATORS + ("scripts/relay_agent_extra.py", "scripts/relay-agent-host-thing.py"):
            self.assertIn(f"python {path} check", calls, path)
        for module in ("test_relay_agent_a", "test_relay_agent_b"):
            self.assertIn(f"python -m unittest scripts.tests.{module}", calls)
        self.assertFalse([call for call in calls if "test_other_thing" in call], "only the relay-agent suites")
        self.assertIn("tofu -chdir=kubernetes/infra/relay-agent-sdn fmt -check -diff", calls)
        self.assertIn("tofu -chdir=kubernetes/infra/relay-agent-pool fmt -check -diff", calls)
        self.assertIn("tofu fmt -check -diff tofu/relay-agent-vm.tf", calls)
        self.assertFalse([call for call in calls if "relay-agent-identity" in call and call.startswith("tofu")],
                         "a directory with no .tf file is not formatted")
        self.assertEqual(1, len([call for call in calls if call == "import yaml"]), "one YAML step")
        files = [call for call in calls if ".gitea/workflows/relay-agent-x.yaml" in call]  # the program's arguments
        self.assertEqual(1, len(files), calls)
        for path in ("kubernetes/infra/relay-agent-identity/identity.yaml",
                     "kubernetes/apps/relay-agent-iac/site/site-values.yaml"):
            self.assertIn(path, files[0])
        for name in ("scripts/relay-agent-x.sh", "scripts/tests/test-relay-agent-x.sh",
                     "ansible/roles/relay_agent_r/files/tool.sh", "scripts/relay-agent-offline-check.sh"):
            self.assertRegex(run.stdout, rf"ok +bash -n {re.escape(name)}")
        self.assertRegex(run.stdout, r"ok +shell test scripts/tests/test-relay-agent-x\.sh")
        self.assertNotIn("left out", run.stdout)

    def test_beside_script_tests_it_leaves_out_the_modules_that_it_names_and_says_so(self):
        for name in ("relay_agent_site", "relay_agent_site_b", "script_tests_workflow"):
            self.put(f"scripts/tests/test_{name}.py", "")
        # It starts the shell test, as real ones do. That test runs here all the same.
        self.put("scripts/tests/test_relay_agent_site.py", 'subprocess.run(["bash", "scripts/tests/test-relay-agent-x.sh"])\n')
        self.assert_fails("shell test scripts/tests/test-relay-agent-x.sh", "--beside-script-tests", X_TEST_EXIT="1")
        run, calls = self.run_check("--beside-script-tests")
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        here = [call.rpartition(".")[2] for call in calls if "-m unittest" in call]
        self.assertEqual(["test_relay_agent_a", "test_relay_agent_b", "test_relay_agent_site_b", "test_script_tests_workflow"], here)
        self.assertEqual(["unit test scripts.tests.test_relay_agent_site (it runs in script-tests)"],
                         re.findall(r"(?m)^note left out: (.*)$", run.stdout))
        self.assertIn("\n1 left out: script-tests runs them on the same commit\n", run.stdout)
        # Every other step is the same. Without the option the module runs here.
        _, every = self.run_check()
        self.assertEqual([call for call in every if "unittest" not in call], [call for call in calls if "unittest" not in call])
        self.assertIn("python -m unittest scripts.tests.test_relay_agent_site", every)
        # Without the test that holds script-tests to what this relies on, it is red.
        os.remove(os.path.join(self.repo, "scripts", "tests", "test_script_tests_workflow.py"))
        self.assert_fails("unit test scripts.tests.test_script_tests_workflow", "--beside-script-tests",
                          STUB_FAIL="scripts.tests.test_script_tests_workflow")

    def test_an_argument_that_it_does_not_know_stops_it(self):
        for options in (("--beside",), ("",), ("--beside-script-tests", "x")):
            run, calls = self.run_check(*options)
            self.assertEqual((2, []), (run.returncode, calls), run.stdout + run.stderr)

    def test_what_it_leaves_out_of_this_tree_needs_no_tofu(self):
        """script-tests has none, and a test that does not find it is skipped there. The modules that hold script-tests to what this relies
        on, this one, and every shell test run here."""
        texts = {path.stem: path.read_text(encoding="utf-8") for path in (ROOT / "scripts/tests").glob("*.py")}
        modules = {name for name in texts if name.startswith("test_relay_agent_")}
        shells = {path.name for path in (ROOT / "scripts/tests").glob("test-relay-agent-*.sh")}
        for name in (*modules, "test_script_tests_workflow"):
            self.put(f"scripts/tests/{name}.py", "")
        for name in shells:
            self.put(f"scripts/tests/{name}", "#!/usr/bin/env bash\ntrue\n")
        run, calls = self.run_check("--beside-script-tests")
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        gone = modules - {call.rpartition(".")[2] for call in calls if "-m unittest" in call}
        self.assertEqual(sorted(gone), re.search(r"(?m)^there=\(\n([^)]*)\n\)$", CHECK.read_text(encoding="utf-8"))[1].split(), "each is a module")
        self.assertFalse(gone & {"test_relay_agent_ci_workflows", "test_relay_agent_automation_index"})
        self.assertEqual([], [name for name in sorted(gone) if says_tofu(name, texts)])
        self.assertLessEqual(shells, set(re.findall(r"(?m)^ok +shell test scripts/tests/(.*)$", run.stdout)))

    def test_a_module_that_needs_tofu_is_found(self):
        texts = {"a_helper": 'TOFU = shutil.which("tofu")', "the_next": "import a_helper"}
        for text in ('POSIX = all(shutil.which(name) for name in ("bash", "tofu"))', "HERE = [*map(shutil.which, 'bash tofu'.split())]",
                     "from scripts.tests import a_helper", "from a_helper import TOFU", "import os, the_next as tools"):
            self.assertTrue(says_tofu("it", {**texts, "it": text}), text)
        for text in ('NAME = "tofu-controller"  # OpenTofu runs in it', "import os", "import shutil\nBASH = shutil.which('bash')"):
            self.assertFalse(says_tofu("it", {**texts, "it": text}), text)

    def test_a_script_with_no_check_subcommand_is_named_and_never_run(self):
        run, calls = self.run_check()
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        for name in ("relay_agent_some_lib.py", "relay-agent-other-tool.py"):
            self.assertFalse([call for call in calls if name in call], "found by reading the file, never by running it")
            self.assertRegex(run.stdout, rf"no `check` subcommand: scripts/{re.escape(name)}")

    def test_one_failing_validator_fails_the_check(self):
        for path in REQUIRED_VALIDATORS + ("scripts/relay_agent_extra.py",):
            with self.subTest(path=path):
                self.assert_fails(f"{path} check", STUB_FAIL=f"{path} check")

    def test_the_other_steps_still_run_after_a_failure(self):
        run, calls = self.run_check(STUB_FAIL="scripts/edge/agent_pins.py check")
        self.assertNotEqual(0, run.returncode)
        self.assertIn("python -m unittest scripts.tests.test_relay_agent_b", calls)
        self.assertEqual(1, len(re.findall(r"(?m)^FAIL ", run.stdout)), run.stdout)

    def test_one_failing_unit_test_fails_the_check(self):
        self.assert_fails("scripts.tests.test_relay_agent_b", STUB_FAIL="scripts.tests.test_relay_agent_b")

    def test_a_required_validator_that_is_missing_or_has_no_check_fails_the_check(self):
        self.put("scripts/relay_agent_sdn.py", "print('no subcommand here')\n")
        self.assert_fails("scripts/relay_agent_sdn.py has no `check` subcommand")
        os.remove(os.path.join(self.repo, "scripts", "relay_agent_firewall.py"))
        self.assert_fails("scripts/relay_agent_firewall.py is missing")

    def test_no_unit_test_at_all_fails_the_check(self):
        for name in ("test_relay_agent_a.py", "test_relay_agent_b.py"):
            os.remove(os.path.join(self.repo, "scripts", "tests", name))
        self.assert_fails("no relay-agent unit test")

    def test_a_shell_file_that_does_not_parse_fails_the_check(self):
        self.put("scripts/relay-agent-broken.sh", "#!/usr/bin/env bash\nif true; then\n")
        self.assert_fails("bash -n scripts/relay-agent-broken.sh")

    def test_a_failing_shell_test_fails_the_check(self):
        self.assert_fails("shell test scripts/tests/test-relay-agent-x.sh", X_TEST_EXIT="1")

    def test_a_yaml_file_that_does_not_parse_fails_the_check(self):
        self.assert_fails("YAML parses", STUB_FAIL="import yaml")

    def test_a_format_difference_fails_the_check(self):
        self.assert_fails("tofu fmt kubernetes/infra/relay-agent-pool",
                          STUB_FAIL="tofu -chdir=kubernetes/infra/relay-agent-pool fmt")
        self.assert_fails("tofu fmt tofu/relay-agent-vm.tf", STUB_FAIL="tofu fmt -check -diff tofu/relay-agent-vm.tf")

    def test_without_tofu_the_format_step_is_skipped_loudly_or_required(self):
        run, calls = self.run_check(RELAY_AGENT_OFFLINE_CHECK_TOFU="tofu-is-not-installed-here")
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        self.assertRegex(run.stdout, r"SKIP +tofu fmt")
        self.assertIn("1 skipped", run.stdout)
        self.assertFalse([call for call in calls if call.startswith("tofu ")])
        self.assert_fails("tofu fmt", RELAY_AGENT_OFFLINE_CHECK_TOFU="tofu-is-not-installed-here",
                          RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU="1")

    def test_the_script_is_offline_by_construction(self):
        self.assertNotIn(b"\r", CHECK.read_bytes(), "bash refuses a script with carriage returns")
        text = CHECK.read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for word in ("curl", "wget", "ssh", "scp", "kubectl", "flux", "bao", "pvesh", "pveum", "qm",
                     "ansible-playbook", "git", "apply", "init", "plan", "destroy", "push"):
            self.assertNotRegex(code, rf"(?<![\w.-]){re.escape(word)}(?![\w.-])", word)
        run = subprocess.run([BASH, "-n", str(CHECK).replace("\\", "/")], capture_output=True, text=True, timeout=30)
        self.assertEqual(0, run.returncode, run.stderr)


if __name__ == "__main__":
    unittest.main()
