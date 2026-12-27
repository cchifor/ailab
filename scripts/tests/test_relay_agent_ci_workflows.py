"""The CI workflows that replace a hand step of the Relay agent VM automation (relay issue 1051):

  .gitea/workflows/relay-agent-offline-check.yaml          runs scripts/relay-agent-offline-check.sh, tofu required
  .gitea/workflows/relay-agent-site-render.yaml            writes everything generated as one fix-up commit, and moves the pin
  .gitea/workflows/relay-agent-plan-review.yaml            shows every waiting plan as a pull request
  .gitea/workflows/relay-agent-applier-upstream.yaml       verifies the applier's images and chart (ADR 0052, condition 9)
  .gitea/workflows/relay-agent-path-of-merges.yaml         runs every test after every merge of the path

(relay-agent-host-release.yaml: scripts/tests/test_relay_agent_host_sign.py.) What is held: none reads a secret,
plans, applies or holds a credential of the estate; none can pass by skipping; event data never reaches a script
by interpolation; a render is pushed only to a branch of this repository, never forced, and fails anywhere else;
nothing merges. Read from the files; the steps of the render job are also run, against a repository made here.
"""
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_forge as forge  # noqa: E402
import relay_agent_path_of_merges as path_of_merges  # noqa: E402

WORKFLOWS = ROOT / ".gitea/workflows"
NAMES = ("relay-agent-offline-check", "relay-agent-site-render", "relay-agent-plan-review", "relay-agent-applier-upstream")
PATH_OF_MERGES = "relay-agent-path-of-merges"


def active(text):
    """The file without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def looks_by_itself(name):
    """(whether the workflow has a schedule, its cron line). Without one the two lines are there as a comment, and nowhere twice."""
    ((mark, cron),) = re.findall(r'(?m)^  (# |)schedule:\n  \1  - cron: "([^"\n]+)"$', (WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8"))
    return not mark, cron


def suspended(unit):
    return yaml.safe_load((ROOT / f"kubernetes/apps/clusters/ai/{unit}.yaml").read_text(encoding="utf-8"))["spec"].get("suspend", False)


class Workflows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = {name: (WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8") for name in (*NAMES, PATH_OF_MERGES)}
        cls.doc = {name: yaml.safe_load(text) for name, text in cls.text.items()}

    def triggers(self, name):
        # `on` is read by YAML 1.1 as the boolean true.
        return self.doc[name].get("on", self.doc[name].get(True))

    def test_one_job_that_cannot_pass_by_skipping_and_reads_no_secret(self):
        for name in (*NAMES, PATH_OF_MERGES):
            body = active(self.text[name])
            jobs = self.doc[name]["jobs"]
            self.assertEqual(list(jobs), [name] if name != PATH_OF_MERGES else [f"{name}-{part}" for part in range(1, len(jobs) + 1)])
            for job in jobs.values():
                self.assertIsInstance(job["timeout-minutes"], int)
                self.assertNotIn("if", job)
                for step in job["steps"]:
                    self.assertNotIn("if", step, step.get("name"))
                    self.assertNotIn("${{", step.get("run", ""), "event data never reaches a script by interpolation")
                    if "run" in step:
                        self.assertTrue(step["run"].startswith("set -euo pipefail\n"), step["name"])
            self.assertNotIn("secrets.", body)
            self.assertNotRegex(body, r"\$\{\{\s*secrets\b")
            for word in ("PROXMOX", "PVE_", "BAO_", "VAULT_", "TF_VAR_", "api_token", "continue-on-error", "|| true",
                         "needs:", "matrix:", "tofu plan", "tofu apply", "tofu destroy", "tofu init",
                         "ansible-playbook", "kubectl", "curl", "ssh "):
                self.assertNotIn(word, body, f"{name}: {word}")
            self.assertEqual(self.triggers(name)["push"]["branches"], ["main"])
            if "pull_request" in self.triggers(name):
                self.assertEqual(self.triggers(name)["pull_request"]["paths"], self.triggers(name)["push"]["paths"])
            self.assertIn(".gitea/workflows/relay-agent-*.yaml" if name in ("relay-agent-offline-check", PATH_OF_MERGES) else
                          f".gitea/workflows/{name}.yaml", self.triggers(name)["push"]["paths"])

    def test_the_offline_check_runs_whole_and_requires_tofu(self):
        self.assertEqual(self.doc["relay-agent-offline-check"]["permissions"], {"contents": "read"})
        job = self.doc["relay-agent-offline-check"]["jobs"]["relay-agent-offline-check"]
        step = job["steps"][-1]
        self.assertEqual(step["env"], {"RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU": "1"})
        self.assertTrue(step["run"].rstrip().endswith("\nbash scripts/relay-agent-offline-check.sh"))
        self.assertIn("command -v bash git openssl python3 tofu\n", step["run"])
        self.assertTrue(any("setup-opentofu" in s.get("uses", "") for s in job["steps"]))
        self.assertEqual(job["steps"][0]["with"], {"fetch-depth": 0}, "the generator refuses a shallow clone")
        script = (ROOT / "scripts/relay-agent-offline-check.sh").read_text(encoding="utf-8")
        self.assertIn('"${RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU:-0}" == "1"', script)
        # Every kind of file the check reads starts the workflow.
        paths = self.triggers("relay-agent-offline-check")["pull_request"]["paths"]
        for needed in ("kubernetes/apps/relay-agent-*/**", "kubernetes/infra/relay-agent-*/**", "scripts/relay_agent_*.py",
                       "scripts/relay-agent-*", "scripts/tests/test_relay_agent_*.py", "ansible/roles/relay_agent_*/**",
                       ".gitea/workflows/relay-agent-*.yaml", "ansible/site.yml", "justfile",
                       "inventory/hosts.yml", "scripts/owner-ops/relay-agent-*"):
            self.assertIn(needed, paths)

    def test_the_path_of_merges_is_tested_whole_when_a_file_of_it_changes(self):
        jobs = self.doc[PATH_OF_MERGES]["jobs"].values()
        self.assertEqual(self.doc[PATH_OF_MERGES]["permissions"], {"contents": "read"})
        for number, job in enumerate(jobs, 1):
            self.assertEqual(job["timeout-minutes"], 90)
            self.assertTrue(job["steps"][-1]["run"].endswith(
                f"\npython3 scripts/tests/relay_agent_path_of_merges.py --part {number}/{len(jobs)}\n"))
        # Each test is in one part, also one that has no measured time, and the parts are as even as the longest test lets them be.
        every, measured = path_of_merges.suite(ROOT), path_of_merges.SECONDS
        self.assertLessEqual(set(measured), set(every), "a test that got another name needs its time under that name")
        gone = "test_relay_agent_sdn_guard"
        for names, seconds in ((every, measured), ({*every, "test_relay_agent_a_new_one"}, measured), (set(measured), measured),
                               (set(every) - {gone}, {name: took for name, took in measured.items() if name != gone})):
            shares = [path_of_merges.share(names, seconds, number, len(jobs)) for number in range(1, len(jobs) + 1)]
            self.assertEqual(sorted(names), sorted(name for share in shares for name in share))
            loads = [sum(seconds.get(name, path_of_merges.OTHER) for name in share) for share in shares]
            self.assertLessEqual(max(loads), max(1.1 * sum(loads) / len(loads), max(seconds.values())),
                                 f"{loads}: measure SECONDS again, or change the number of parts in the workflow")
            self.assertLess(max(loads) / 4, 90 * 60 / 2, "four tests at once: half of the limit is the room for a slow runner")
        paths = self.triggers(PATH_OF_MERGES)["pull_request"]["paths"]
        self.assertLessEqual(set(self.triggers("relay-agent-offline-check")["pull_request"]["paths"]), set(paths))
        self.assertIn("scripts/tests/relay_*.py", paths)
        for name in path_of_merges.NEIGHBOURS:
            self.assertIn(f"scripts/tests/{name}.py", paths)

    def test_one_job_alone_pushes_to_the_branch_of_a_pull_request(self):
        """Two jobs that push to one branch refuse each other, and a fix-up commit starts no other job."""
        pushing = [path.name for path in sorted(WORKFLOWS.glob("relay-agent-*.yaml"))
                   if re.search(r"git push .*HEAD_REF", active(path.read_text(encoding="utf-8")))]
        self.assertEqual(pushing, ["relay-agent-site-render.yaml"])
        # The merge of the owner knows such a commit by its author, and starts the checks that the push did not start.
        name, address = forge.AUTHOR
        self.assertIn(f'git config user.name "{name}"\n', self.text["relay-agent-site-render"])
        self.assertIn(f'git config user.email "{address}"\n', self.text["relay-agent-site-render"])
        self.assertIn(f'\nAUTOMATION = "{address}"\n', (ROOT / "scripts/gitea-owner-merge.sh").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git") and os.name != "nt", "bash and git, not on Windows")
    def test_everything_generated_becomes_one_fix_up_commit(self):
        """Every step of the render job, one after the other, as the runner does it. `python3` and `tofu` are stand-ins: a
        render writes the file it writes in reality, once."""
        job = self.doc["relay-agent-site-render"]["jobs"]["relay-agent-site-render"]
        self.assertEqual(job["steps"][0]["with"], {"ref": "${{ github.event.pull_request.head.sha || github.sha }}", "fetch-depth": 0})
        self.assertEqual(job["env"]["HEAD_REPOSITORY"], "${{ github.event.pull_request.head.repo.full_name }}")
        self.assertEqual(job["env"]["BASE_REPOSITORY"], "${{ github.repository }}")
        inputs, table = "ansible/relay-agent-vm-image-inputs.yml", "ansible/roles/relay_agent_outer_filter/files/generated/table.nft"
        values = "kubernetes/apps/relay-agent-iac/site/site-values.yaml"
        modules = job["env"]["MODULES"].split()
        locks = {f"{module}/.terraform.lock.hcl" for module in modules}
        python = f"""#!/bin/sh
echo "python3 $*" >>"$CALLS"
case "$1 $2" in
  "scripts/relay_agent_outer_filter.py check") test -e {table} ;;
  "scripts/relay_agent_outer_filter.py render") mkdir -p "$(dirname {table})" && echo table >{table} ;;
  "scripts/relay_agent_guest_units.py fetch") mkdir "$4" ;;
  "scripts/relay_agent_guest_units.py check") grep -q block {inputs} ;;
  "scripts/relay_agent_guest_units.py render") echo block >>{inputs} ;;
  "scripts/relay_agent_site.py check") grep -q new {values} ;;
  "scripts/relay_agent_site.py render") echo new >{values} ;;
esac
"""
        tofu = """#!/bin/sh
echo "tofu $*" >>"$CALLS"
case "$*" in *" init -backend=false -input=false") echo lock >"${1#-chdir=}/.terraform.lock.hcl"; mkdir -p "${1#-chdir=}/.terraform" ;; esac
"""
        everything = {*locks, inputs, table, values}
        # event, head repository, what the pull request changes -> (the job's end, what the one commit holds)
        self.assertEqual(job["env"]["HELD"], "${{ contains(github.event.pull_request.labels.*.name, 'no-automerge') }}")
        for event, head, change, wanted in (
                ("pull_request", "o/r", [f"{modules[0]}/main.tf", inputs], (0, everything)),
                ("pull_request", "o/r", ["inventory/hosts.yml"], (0, {table, values})),
                ("pull_request", "fork/r", [f"{modules[0]}/main.tf", inputs], (1, None)),
                ("push", "", [inputs], (1, None))):
            with self.subTest(event=event, head=head, change=change), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)

                def git(*args, at="work"):
                    done = subprocess.run(["git", "-C", str(tmp / at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    return done.stdout.strip()

                def write(rel, text):
                    (tmp / "work" / rel).parent.mkdir(parents=True, exist_ok=True)
                    (tmp / "work" / rel).write_text(text, encoding="ascii")

                for directory in ("work", "origin", "bin", "tmp"):
                    (tmp / directory).mkdir()
                git("init", "-q", "--bare", "-b", "main", at="origin")
                git("init", "-q", "-b", "main")
                for rel in (*(f"{module}/main.tf" for module in modules), inputs, values, "inventory/hosts.yml"):
                    write(rel, "old\n")
                git("add", "-A")
                git("commit", "-q", "-m", "main")
                git("remote", "add", "origin", str(tmp / "origin"))
                git("push", "-q", "origin", "main")
                git("checkout", "-q", "-b", "topic")
                for rel in change:
                    write(rel, "changed\n")
                git("commit", "-q", "-a", "-m", "the change")
                git("push", "-q", "origin", "topic")
                write("left-behind.txt", "not generated\n")
                for name, text in (("python3", python), ("tofu", tofu)):
                    (tmp / "bin" / name).write_text(text, encoding="ascii")
                    (tmp / "bin" / name).chmod(0o755)
                env = {**{key: value for key, value in job["env"].items() if "${{" not in str(value)},
                       "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp), "TMPDIR": str(tmp / "tmp"),
                       "CALLS": str(tmp / "calls"), "RUNNER_TEMP": str(tmp), "EVENT_NAME": event, "FORGE_TOKEN": "CANARYtoken",
                       "HEAD_REF": "topic" if event == "pull_request" else "", "HEAD_REPOSITORY": head, "BASE_REPOSITORY": "o/r",
                       "HELD": "false", "API_URL": "https://forge.invalid/api/v1"}
                where = subprocess.run(["bash", "-c", "command -v python3 tofu"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(where.stdout.split(), [str(tmp / "bin/python3"), str(tmp / "bin/tofu")], "the stand-ins must be first")
                before, code, said = git("rev-parse", "topic", at="origin"), 0, ""
                for step in job["steps"]:
                    if "run" in step and code == 0:
                        done = subprocess.run(["bash", "-c", step["run"]], cwd=tmp / "work", env=env, capture_output=True, text=True, timeout=60)
                        code, said = done.returncode, said + done.stdout + done.stderr
                after = git("rev-parse", "topic", at="origin")
                self.assertEqual(code, wanted[0], said)
                if wanted[1] is None:
                    self.assertEqual(after, before, "nothing is pushed")
                else:
                    self.assertEqual(git("rev-parse", "topic~1", at="origin"), before, "one commit, on top of the branch")
                    self.assertEqual(set(git("diff", "--name-only", before, after, at="origin").split()), wanted[1])
                calls = (tmp / "calls").read_text(encoding="utf-8")
                self.assertEqual("tofu " in calls, wanted[1] == everything or head == "fork/r", calls)
                if event == "push":
                    self.assertNotIn("guest_units", calls)
                    self.assertNotIn("outer_filter.py render", calls)
                elif inputs in change:
                    order = [calls.index(f"guest_units.py {verb}") for verb in ("fetch", "signature", "check", "render", "show")]
                    self.assertEqual(order, sorted(order), "the signature is judged before anything is written")
                    self.assertIn("-m unittest scripts.tests.test_relay_agent_vm_image", calls)
                self.assertEqual(list((tmp / "tmp").iterdir()), [], "nothing of the release stays behind")

    def test_every_source_and_every_generated_file_starts_the_site_render(self):
        import fnmatch
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import relay_agent_site as site
        paths = self.triggers("relay-agent-site-render")["push"]["paths"]
        import relay_agent_guest_units as guest_units
        self.assertEqual(self.doc["relay-agent-site-render"]["jobs"]["relay-agent-site-render"]["env"]["RELEASE_INPUTS"].split(), [
            guest_units.INPUTS, guest_units.JOBS, guest_units.ROLE_VARS, guest_units.ROLE_DEFAULTS,
            "scripts/relay_agent_guest_units.py", guest_units.SIGNER, *guest_units.PUBLIC_KEYS])
        self.assertIn('GENERATED = ROLE / "files/generated"', (ROOT / "scripts/relay_agent_outer_filter.py").read_text(encoding="utf-8"))
        for rel in (*site.SOURCES, site.HOST_VARS.format(node="ai-node3"), *site.GENERATED, "kubernetes/infra/relay-agent-pool/main.tf",
                    guest_units.INPUTS, guest_units.ROLE_VARS, guest_units.ROLE_DEFAULTS, "scripts/relay_agent_guest_units.py",
                    guest_units.SIGNER, *guest_units.PUBLIC_KEYS, "scripts/relay_agent_outer_filter.py",
                    "ansible/roles/relay_agent_outer_filter/files/generated/rule-sets.md"):
            self.assertTrue(any(fnmatch.fnmatch(rel, pattern) for pattern in paths), rel)

    def test_the_two_that_open_pull_requests_can_do_no_more_than_that(self):
        for name in ("relay-agent-site-render", "relay-agent-plan-review"):
            self.assertEqual(self.doc[name]["permissions"], {"contents": "write", "pull-requests": "write"})
            body = active(self.text[name])
            for word in ("--force", "+HEAD", "git merge", "/merge", "refs/heads/main\"", "set -x"):
                self.assertNotIn(word, body, f"{name}: {word}")
            step = self.doc[name]["jobs"][name]["steps"][-1]
            self.assertEqual(step["env"], {"FORGE_TOKEN": "${{ github.token }}"}, "the job's own token")
            for line in step["run"].splitlines():
                if "$FORGE_TOKEN" in line:
                    self.assertRegex(line, r"^\s*printf '%s\\n' \"\$FORGE_TOKEN\" \| python3 scripts/relay_agent_", "stdin only")
        review = self.triggers("relay-agent-plan-review")
        self.assertRegex(looks_by_itself("relay-agent-plan-review")[1], r"^\*/\d+ \* \* \* \*$")
        self.assertIn("kubernetes/apps/relay-agent-iac/**", review["push"]["paths"], "a changed spec closes its approval")
        # A person can start it at once and can tell it nothing: whatever branch the run is started for, it reads main.
        self.assertIn("workflow_dispatch", review)
        self.assertIsNone(review["workflow_dispatch"], "no input")
        checkout = self.doc["relay-agent-plan-review"]["jobs"]["relay-agent-plan-review"]["steps"][0]
        self.assertEqual("main", checkout["with"]["ref"])
        self.assertNotIn("inputs.", self.text["relay-agent-plan-review"])

    def test_a_workflow_that_may_write_names_its_actions_by_commit(self):
        """What runs there is what was reviewed: a tag names whatever its owner puts there next. The version stands behind the
        commit as a comment, and checkout is at the commit that relay-connectors.yaml has."""
        (checkout,) = re.findall(r"uses: actions/checkout@([0-9a-f]{40}) # v7\n", (WORKFLOWS / "relay-connectors.yaml").read_text(encoding="utf-8"))
        writing, by_tag = [], []
        for path in sorted(WORKFLOWS.glob("relay-agent-*.y*ml")):
            text, doc = path.read_text(encoding="utf-8"), yaml.safe_load(path.read_text(encoding="utf-8"))
            rights = [doc.get("permissions", "not said"), *(job["permissions"] for job in doc["jobs"].values() if "permissions" in job)]
            if all(right == "read-all" or isinstance(right, dict) and "write" not in right.values() for right in rights):
                continue
            writing.append(path.stem)
            named = re.findall(r"(?m)^ *(?:- )?uses: *(.*)$", active(text))
            self.assertEqual(len(named), sum("uses" in step for job in doc["jobs"].values() for step in job["steps"]), path.name)
            for action in named:
                if action.startswith("actions/checkout@"):
                    self.assertEqual(action, f"actions/checkout@{checkout} # v7", path.name)
                elif not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d[\w.]*", action):
                    by_tag.append((path.stem, action))
        self.assertEqual(writing, ["relay-agent-host-release", "relay-agent-pairing-review", "relay-agent-plan-review", "relay-agent-site-render"])
        self.assertEqual(by_tag, [])

    def test_the_same_opentofu_comes_from_the_same_action_everywhere(self):
        """What relay-agent-site-render.yaml writes is validated in relay-agent-sdn.yaml. The first names the action by commit
        (above), so all do."""
        found = {}
        for path in sorted(WORKFLOWS.glob("relay-agent-*.y*ml")):
            text = active(path.read_text(encoding="utf-8"))
            pinned = re.findall(r"(?m)^ *- uses: *(opentofu/setup-opentofu.*)\n *with:\n *tofu_version: (.*)$", text)
            self.assertEqual(len(pinned), text.count("setup-opentofu"), path.name)
            for one in pinned:
                found.setdefault(one, []).append(path.stem)
        self.assertEqual(list(found.values()), [["relay-agent-offline-check", "relay-agent-sdn", "relay-agent-site-render"]], found)

    def test_the_plan_review_looks_by_itself_exactly_while_the_cluster_reports(self):
        """Off is no job at all: 96 runs a day that can find nothing take the runners, and red ones would hide the one that counts.
        On and without a schedule nobody would see a plan."""
        on, _ = looks_by_itself("relay-agent-plan-review")
        self.assertEqual(on, not suspended("relay-agent-release"), "the schedule and the unit are switched by one pull request")
        self.assertEqual("schedule" in self.triggers("relay-agent-plan-review"), on)
        for name in set(NAMES) - {"relay-agent-plan-review"} | {PATH_OF_MERGES}:
            self.assertNotIn("schedule", self.triggers(name), name)

    def test_whoever_proposes_has_the_whole_history(self):
        """`still_stands` (scripts/relay_agent_forge.py) asks for the merge base of the proposal and main. A shallow clone does
        not have it, and the proposal then gets a new head, without checks and reviews, after each move of main."""
        proposing = [path for path in sorted(WORKFLOWS.glob("relay-agent-*.yaml"))
                     if (yaml.safe_load(path.read_text(encoding="utf-8")).get("permissions") or {}).get("pull-requests") == "write"]
        self.assertLessEqual({f"{name}.yaml" for name in ("relay-agent-site-render", "relay-agent-plan-review")}, {p.name for p in proposing})
        for path in proposing:
            for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
                self.assertEqual([step["with"].get("fetch-depth") for step in job["steps"] if "actions/checkout" in step.get("uses", "")],
                                 [0], path.name)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git") and os.name != "nt", "bash and git, not on Windows")
    def test_the_site_render_step(self):
        """The step itself. `python3` is a stand-in that answers for the generator, the checks and the forge tool."""
        name = "relay-agent-site-render"
        script = self.doc[name]["jobs"][name]["steps"][-1]["run"]
        stub = """#!/bin/sh
echo "$*" >>"$CALLS"
case "$2 $3" in " "*) exit 0 ;; esac
case "$1 $2" in
  "scripts/relay_agent_site.py check") if [ -e "$TMPDIR/rendered" ]; then exit 0; fi; exit "$WANT_SITE" ;;
  "scripts/relay_agent_site.py render") : >"$TMPDIR/rendered"; [ -z "$STALE" ] || echo new >generated ;;
  "scripts/relay_agent_approval.py check") exit "$WANT_APPROVAL" ;;
  "scripts/relay_agent_forge.py propose" | "scripts/relay_agent_forge.py withdraw") cat >"$TMPDIR/token" ;;
esac
"""
        # event, head repository, pin or file stale, `check` before the render, `approval check`, held -> exit, what happens
        for event, head, stale, site, approval, held, code, wanted in (
                ("push", "", "", 0, 0, "false", 0, "withdraw"), ("push", "", "1", 0, 0, "false", 0, "propose"),
                ("push", "", "1", 1, 0, "false", 1, "propose"),
                # A standing approval holds the pin: a pull request that would move it is open since before, and is closed.
                ("push", "", "1", 0, 1, "false", 0, "withdraw"), ("push", "", "1", 1, 1, "false", 1, "withdraw"),
                ("pull_request", "o/r", "", 0, 0, "false", 0, None), ("pull_request", "o/r", "1", 1, 0, "false", 0, "pushed"),
                ("pull_request", "o/r", "1", 1, 1, "false", 1, None), ("pull_request", "fork/r", "1", 1, 0, "false", 1, None),
                ("pull_request", "o/r", "", 1, 0, "false", 1, None),
                # A held pull request keeps its head: current it passes, stale it fails. An empty value counts as held.
                ("pull_request", "o/r", "", 0, 0, "true", 0, None), ("pull_request", "o/r", "1", 1, 0, "true", 1, None),
                ("pull_request", "o/r", "1", 1, 0, "", 1, None)):
            with self.subTest(event=event, head=head, stale=stale, site=site, approval=approval, held=held), \
                    tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)

                def git(*args, at="work"):
                    done = subprocess.run(["git", "-C", str(tmp / at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    return done.stdout.strip()

                for directory in ("work", "origin", "bin"):
                    (tmp / directory).mkdir()
                git("init", "-q", "--bare", at="origin")
                git("init", "-q", "-b", "main")
                (tmp / "work/generated").write_text("old\n", encoding="ascii")
                git("add", "-A")
                git("commit", "-q", "-m", "x")
                git("remote", "add", "origin", str(tmp / "origin"))
                git("push", "-q", "origin", "main", "main:refs/heads/topic")
                (tmp / "bin/python3").write_text(stub, encoding="ascii")
                (tmp / "bin/python3").chmod(0o755)
                env = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp), "TMPDIR": str(tmp), "CALLS": str(tmp / "calls"),
                       "WANT_SITE": str(site), "WANT_APPROVAL": str(approval), "STALE": stale, "EVENT_NAME": event,
                       "HEAD_REF": "topic" if event == "pull_request" else "", "HEAD_REPOSITORY": head, "BASE_REPOSITORY": "o/r",
                       "HELD": held, "API_URL": "https://forge.invalid/api/v1", "BRANCH": "relay-agent/site-values", "RUNNER_TEMP": str(tmp),
                       "FORGE_TOKEN": "CANARYtoken"}
                where = subprocess.run(["bash", "-c", "command -v python3"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(where.stdout.strip(), str(tmp / "bin/python3"), "the stand-in must be first on PATH")
                done = subprocess.run(["bash", "-c", script], cwd=tmp / "work", env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                calls = (tmp / "calls").read_text(encoding="utf-8")
                self.assertNotIn("CANARYtoken", calls + done.stdout + done.stderr, "never an argument, never printed")
                for verb in ("propose", "withdraw"):
                    self.assertEqual(f"relay_agent_forge.py {verb}" in calls, wanted == verb, calls)
                moved = git("rev-parse", "topic", at="origin") != git("rev-parse", "main", at="origin")
                self.assertEqual(moved, wanted == "pushed")
                if wanted == "propose":
                    self.assertRegex(calls, r"propose .* generated\n", "exactly the changed file")
                    self.assertEqual((tmp / "token").read_text(encoding="ascii"), "CANARYtoken\n")
                # The way for a held one goes through this job: commands by hand leave out what the steps before this one write.
                way = ["takes the label off and pushes once", "The label goes on again as soon as this job is green"]
                self.assertEqual([words for words in way if words in done.stdout], way if stale and held != "false" else [], done.stdout)
                self.assertNotIn(".py render", done.stdout)
        page = " ".join((ROOT / "docs/runbooks/relay-agent-automation.md").read_text(encoding="utf-8").split())
        self.assertIn("a stale file on a pull request from a fork, on one that is held (`no-automerge`), or on `main`, fails it. "
                      "**For a held one, whoever holds it takes the label off, pushes once, and sets the label again", page)

    def test_what_is_skipped_without_kustomize_runs_in_a_required_check(self):
        """script-tests and the path of merges have none, and a skip is green there. `manifests` runs each of these tests with the image
        that scripts/manifest-lint.sh pins."""
        elsewhere = {  # BuiltElsewhere (test_relay_agent_guards.py) asks the same in the step before
            "test_relay_agent_iac_manifests.SiteValues.test_the_real_kustomize_agrees_with_the_render_of_the_tools"}
        found = set()
        for path in sorted((ROOT / "scripts/tests").glob("test_relay_agent_*.py")):
            for group in (node for node in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(node, ast.ClassDef)):
                found |= {".".join(dict.fromkeys((path.stem, group.name, node.name))) for node in (group, *group.body)
                          if any(isinstance(name, ast.Name) and name.id == "KUSTOMIZE" for mark in getattr(node, "decorator_list", ())
                                 for name in ast.walk(mark))}
        self.assertLessEqual(elsewhere, found)
        steps = yaml.safe_load((WORKFLOWS / "manifests.yaml").read_text(encoding="utf-8"))["jobs"]["manifests"]["steps"]
        step, = (step for step in steps if "RELAY_AGENT_KUSTOMIZE" in step.get("run", ""))
        self.assertEqual({key for key in step if key != "name"}, {"shell", "run"})  # no `if`
        before, _, names = step["run"].partition(" \\\n  ")
        self.assertEqual(before, "set -euo pipefail\nRELAY_AGENT_KUSTOMIZE=docker python3 -B -m unittest -v")
        self.assertEqual(names, " \\\n  ".join(f"scripts.tests.{name}" for name in sorted(found - elsewhere)) + "\n")

    def test_every_file_that_a_workflow_names_is_there(self):
        """In a step or in a path filter. A workflow that arrives before the files it runs is red on main until they come."""
        seen = 0
        for path in sorted(WORKFLOWS.glob("relay-*.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            events = doc.get("on", doc.get(True))
            named = {pattern for event in events.values() if isinstance(event, dict) for pattern in event.get("paths", [])}
            for job in doc["jobs"].values():
                for step in job["steps"]:
                    named |= set(re.findall(r"(?<![\w./-])(?:scripts|ansible)/[\w./-]*\w", step.get("run", "")))
            named = sorted(name for name in named if name.startswith(("scripts/", "ansible/")))
            seen += len(named)
            self.assertEqual([name for name in named if not any(ROOT.glob(name))], [], path.name)
        self.assertGreater(seen, 30)

    def test_the_image_check_in_a_container_is_started_by_hand(self):
        """It holds a runner for up to an hour, downloads from ten hosts and boots a container with CAP_SYS_ADMIN and no
        AppArmor profile. Its two triggers come back in a pull request of their own, after the operator's word (its header)."""
        doc = yaml.safe_load((WORKFLOWS / "relay-agent-vm-image.yaml").read_text(encoding="utf-8"))
        self.assertEqual(doc.get("on", doc.get(True)), {"workflow_dispatch": None})

    def test_the_committed_render_is_current(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("relay_agent_outer_filter", ROOT / "scripts/relay_agent_outer_filter.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        code, _ = module.check()
        self.assertEqual(code, 0, "run python3 scripts/relay_agent_outer_filter.py render (CI does, as a fix-up commit)")


if __name__ == "__main__":
    unittest.main()
