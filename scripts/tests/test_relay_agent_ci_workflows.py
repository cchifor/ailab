"""The CI workflows that replace a hand step of the Relay agent VM automation (relay issue 1051):

  .gitea/workflows/relay-agent-offline-check.yaml          runs scripts/relay-agent-offline-check.sh, tofu required
  .gitea/workflows/relay-agent-site-render.yaml            prints one patch of everything generated, and on main moves the pin
  .gitea/workflows/relay-agent-plan-review.yaml            shows every waiting plan as a pull request
  .gitea/workflows/relay-agent-applier-upstream.yaml       verifies the applier's images and chart (ADR 0052, condition 9)
  .gitea/workflows/relay-agent-path-of-merges.yaml         runs every test after every merge of the path

(relay-agent-host-release.yaml: scripts/tests/test_relay_agent_host_sign.py.) What is held: none reads a secret,
plans, applies or holds a credential of the estate; none can pass by skipping; event data never reaches a script
by interpolation; no job that a pull request can start may write; nothing merges. Read from the files; the steps of the
render's two jobs are also run, against a repository made here.
"""
import ast
import concurrent.futures
import contextlib
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_forge as forge  # noqa: E402
import relay_agent_path_of_merges as path_of_merges  # noqa: E402
import relay_agent_site as site_files  # noqa: E402

WORKFLOWS = ROOT / ".gitea/workflows"
NAMES = ("relay-agent-offline-check", "relay-agent-site-render", "relay-agent-plan-review", "relay-agent-applier-upstream")
PATH_OF_MERGES = "relay-agent-path-of-merges"
# The one workflow with a job for each of its two events: the one of a pull request may only read.
ONLY_ON = "${{{{ github.event_name == '{}' }}}}"
BY_EVENT = {"relay-agent-site-render": ONLY_ON.format("pull_request"), "relay-agent-site-values": ONLY_ON.format("push")}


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
            self.assertEqual(list(jobs), {PATH_OF_MERGES: [f"{name}-{part}" for part in range(1, len(jobs) + 1)],
                                          "relay-agent-site-render": list(BY_EVENT)}.get(name, [name]))
            for key, job in jobs.items():
                self.assertIsInstance(job["timeout-minutes"], int)
                self.assertEqual(job.get("if"), BY_EVENT.get(key))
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

    def test_every_part_of_the_path_can_read_what_changed(self):
        """`short_way` asks git for the merge base with main and for a tree without a change. Where a checkout does not have main, or a
        step before leaves a file, every pull request is tested whole. That is safe, and nobody would notice it."""
        for name, job in self.doc[PATH_OF_MERGES]["jobs"].items():
            with self.subTest(name):
                self.assertEqual([set(step) for step in job["steps"]], [{"uses", "with"}, {"name", "shell", "run"}])
                self.assertEqual(job["steps"][0]["uses"].split("@")[0], "actions/checkout")
                self.assertEqual(job["steps"][0]["with"], {"fetch-depth": 0}, "all of the history, with every branch")

    def test_no_job_that_a_pull_request_can_start_may_write(self):
        """Its label, its branch and its head can change while the job runs, so it changes nothing. Every workflow of this work. What holds
        a job to that is the right: the forge gives its token what `permissions` names and nothing else, and the runner hands every step
        such a token. That the forge does so was read in its sources (the header of relay-agent-site-render.yaml) and is not tried here."""
        reading = []
        for path in (*sorted(WORKFLOWS.glob("relay-agent-*.y*ml")), WORKFLOWS / "manifests.yaml"):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            events = set(doc.get("on", doc.get(True)))
            self.assertLessEqual(events, {"pull_request", "push", "schedule", "workflow_dispatch"}, path.name)
            for name, job in doc["jobs"].items():
                if "pull_request" not in events or job.get("if") == ONLY_ON.format("push"):
                    continue
                with self.subTest(job=name):
                    self.assertEqual(job.get("permissions", doc.get("permissions")), {"contents": "read"})
                    self.assertNotRegex(yaml.safe_dump([doc.get("env"), job]), r"github\.token|GITHUB_TOKEN|GITEA_TOKEN|\bsecrets\b *[.\[)]")
                    reading.append(name)
        self.assertLessEqual({"relay-agent-site-render", "relay-agent-sdn", "relay-agent-guards", "manifests"}, set(reading))
        # The render runs what the branch brings, for as long as it likes: its clone keeps no token at all.
        doc = self.doc["relay-agent-site-render"]
        self.assertEqual(doc["jobs"]["relay-agent-site-render"]["steps"][0]["with"],
                         {"ref": "${{ github.event.pull_request.head.sha }}", "fetch-depth": 0, "persist-credentials": False})
        self.assertEqual(set(doc["jobs"]["relay-agent-site-render"]["env"]), {"MODULES", "RELEASE_INPUTS"})
        # Main's job has one branch, and only the forge tool pushes: it takes no other name than relay-agent/<name>. A run that is
        # cut off between its push and its pull request leaves a branch that nobody knows of.
        self.assertEqual(doc["jobs"]["relay-agent-site-values"]["env"]["BRANCH"], "relay-agent/site-values")
        self.assertNotIn("git push", active(self.text["relay-agent-site-render"]))
        self.assertEqual(doc["concurrency"]["cancel-in-progress"], ONLY_ON.format("pull_request"))
        # The merge of the owner knows a commit of the forge tool by its author, and starts the checks that its push did not start.
        self.assertIn(f'\nAUTOMATION = "{forge.AUTHOR[1]}"\n', (ROOT / "scripts/gitea-owner-merge.sh").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git") and os.name != "nt", "bash and git, not on Windows")
    def test_everything_generated_comes_as_one_patch_that_applies(self):
        """Every step of the render job, one after the other, as the runner does it. `python3` and `tofu` are stand-ins: a
        render writes the file it writes in reality, once."""
        job = self.doc["relay-agent-site-render"]["jobs"]["relay-agent-site-render"]
        inputs, table = "ansible/relay-agent-vm-image-inputs.yml", "ansible/roles/relay_agent_outer_filter/files/generated/table.nft"
        values, vm_site = "kubernetes/apps/relay-agent-iac/site/site-values.yaml", "kubernetes/components/relay-vm-sites/site.json"
        states = "kubernetes/infra/relay-agent-identity/vm-guest-release.json"  # the branch has none, and the job makes it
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
  "scripts/relay_agent_site.py files") echo {values} ;;
  "scripts/relay_agent_site.py patch") exec {shlex.quote(sys.executable)} -B {shlex.quote(str(ROOT))}/scripts/relay_agent_site.py patch "$3" ;;
  "scripts/relay_agent_runtime.py guest") mkdir -p "$(dirname {states})" && echo states >{states} ;;
  "scripts/relay_agent_runtime.py check") grep -q new {vm_site} ;;
  "scripts/relay_agent_runtime.py render") echo new >{vm_site} ;;
  "scripts/relay_agent_runtime.py files") echo {vm_site} ;;
esac
"""
        tofu = """#!/bin/sh
echo "tofu $*" >>"$CALLS"
case "$*" in *" init -backend=false -input=false") echo lock >"${1#-chdir=}/.terraform.lock.hcl"; mkdir -p "${1#-chdir=}/.terraform" ;; esac
"""
        everything = {*locks, inputs, states, table, values, vm_site}
        page = (ROOT / "docs/runbooks/relay-agent-automation.md").read_text(encoding="utf-8")
        (command,) = re.findall(r"(?m)^python3 scripts/relay_agent_site\.py patch job\.log \| git apply --index$", page)
        # what the pull request changes -> what the patch holds
        for change, wanted in (([f"{modules[0]}/main.tf", inputs], everything), (["inventory/hosts.yml"], {table, values, vm_site})):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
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
                for rel in (*(f"{module}/main.tf" for module in modules), inputs, values, vm_site, "inventory/hosts.yml"):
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
                for name, text in (("python3", python), ("tofu", tofu), ("sleep", '#!/bin/sh\necho "sleep $*" >>"$CALLS"\n')):
                    (tmp / "bin" / name).write_text(text, encoding="utf-8")  # a path of this computer is in it
                    (tmp / "bin" / name).chmod(0o755)
                env = {**{key: value for key, value in job["env"].items() if "${{" not in str(value)},
                       "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp), "TMPDIR": str(tmp / "tmp"),
                       "CALLS": str(tmp / "calls"), "RUNNER_TEMP": str(tmp)}

                def run(where):
                    """All steps in the clone WHERE until one fails, as the runner does it: (its end, what it said)."""
                    said = ""
                    for step in job["steps"]:
                        if "run" in step:
                            done = subprocess.run(["bash", "-c", step["run"]], cwd=where, env=env, capture_output=True, text=True, timeout=60)
                            said += done.stdout + done.stderr
                            if done.returncode:
                                return done.returncode, said
                    return 0, said

                where = subprocess.run(["bash", "-c", "command -v python3 tofu"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(where.stdout.split(), [str(tmp / "bin/python3"), str(tmp / "bin/tofu")], "the stand-ins must be first")
                before = git("for-each-ref", at="origin")
                code, said = run(tmp / "work")
                self.assertEqual((code, git("for-each-ref", at="origin")), (1, before), said)
                calls = (tmp / "calls").read_text(encoding="utf-8")
                self.assertEqual("tofu " in calls, wanted == everything, calls)
                if inputs in change:
                    order = [calls.index(f"guest_units.py {verb}") for verb in
                             ("fetch", "signature", "images", "part", "running", "check", "render", "show")]
                    self.assertEqual(order, sorted(order), "the signature is judged before anything is written")
                    self.assertIn("-m unittest scripts.tests.test_relay_agent_vm_image", calls)
                self.assertEqual(list((tmp / "tmp").iterdir()), [], "nothing of the release stays behind")
                self.assertRegex(calls.splitlines()[-1], "^sleep [1-9]$", "the runner reads the last rows while the step still runs")
                # What the page tells whoever holds the branch, with the log as the forge gives it: a time before each line.
                git("clone", "-q", "-b", "topic", str(tmp / "origin"), "../held")
                lines = said.splitlines()
                begin, end = (next(number for number, line in enumerate(lines) if line.startswith(f"----- {word} PATCH")) for word in ("BEGIN", "END"))
                self.assertGreater(end - begin, 2, "two rows or more, or this loses none in the middle")

                def applied(rows):
                    """With the text of the step above, as the runner prints it: that names the line which begins a patch too."""
                    (tmp / "held/job.log").write_text("".join(f"2026-12-27T13:20:00.{number:07}Z {line}\n" for number, line in
                                                              enumerate([*job["steps"][-1]["run"].splitlines(), *rows])), encoding="utf-8")
                    return subprocess.run(["bash", "-c", command], cwd=tmp / "held", env=env, capture_output=True, text=True, timeout=60)

                # The log lost its end, or one row in the middle.
                for rows in (lines[:end - 1], lines[:begin + 2] + lines[begin + 3:]):
                    lost = applied(rows)
                    self.assertNotEqual(lost.returncode, 0)
                    self.assertIn("NOT WHOLE", lost.stderr)
                    self.assertEqual(git("diff", "--cached", "--name-only", at="held"), "")
                # A line of the runner between two rows, as it was once.
                done = applied([*lines[:end - 1], "  \u274c  Failure - Main The site files", *lines[end - 1:]])
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(set(git("diff", "--cached", "--name-only", at="held").split()), wanted)
                git("commit", "-q", "-m", "everything generated", at="held")
                code, said = run(tmp / "held")
                self.assertEqual(code, 0, said)
                self.assertIn("Every generated file is current.\n", said)

    def test_every_source_and_every_generated_file_starts_the_site_render(self):
        import fnmatch
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import relay_agent_runtime as runtime
        import relay_agent_site as site
        paths = self.triggers("relay-agent-site-render")["push"]["paths"]
        import relay_agent_guest_units as guest_units
        self.assertEqual(self.doc["relay-agent-site-render"]["jobs"]["relay-agent-site-render"]["env"]["RELEASE_INPUTS"].split(), [
            guest_units.INPUTS, guest_units.JOBS, guest_units.ROLE_VARS, guest_units.ROLE_DEFAULTS,
            "scripts/relay_agent_guest_units.py", guest_units.SIGNER, *guest_units.PUBLIC_KEYS, runtime.GUEST_RELEASE, runtime.RELEASE,
            guest_units.PAIR, "scripts/relay_agent_runtime.py"])
        self.assertEqual(guest_units.RUNNING, runtime.RELEASE)
        self.assertIn('GENERATED = ROLE / "files/generated"', (ROOT / "scripts/relay_agent_outer_filter.py").read_text(encoding="utf-8"))
        for rel in (*site.SOURCES, site.HOST_VARS.format(node="ai-node3"), *site.GENERATED, "kubernetes/infra/relay-agent-pool/main.tf",
                    guest_units.INPUTS, guest_units.ROLE_VARS, guest_units.ROLE_DEFAULTS, "scripts/relay_agent_guest_units.py",
                    guest_units.SIGNER, *guest_units.PUBLIC_KEYS, "scripts/relay_agent_outer_filter.py",
                    "ansible/roles/relay_agent_outer_filter/files/generated/rule-sets.md",
                    *runtime.SOURCES, *runtime.RENDERED, "scripts/relay_agent_runtime.py"):
            self.assertTrue(any(fnmatch.fnmatch(rel, pattern) for pattern in paths), rel)
        # What main's job may push is what the generator says it writes.
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/relay_agent_site.py"), "files"], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.split()), (0, list(site.GENERATED)), done.stderr)
        # The forge cuts a line of a log at 64 KiB, and a patch that is cut does not apply.
        for path in (*(ROOT / rel for rel in (*site.GENERATED, guest_units.INPUTS)),
                     *(ROOT / "ansible/roles/relay_agent_outer_filter/files/generated").iterdir()):
            self.assertLess(max(map(len, path.read_bytes().splitlines()), default=0), 60 * 1024, path.name)

    def test_the_two_that_open_pull_requests_can_do_no_more_than_that(self):
        for name, job in (("relay-agent-site-render", "relay-agent-site-values"), ("relay-agent-plan-review", "relay-agent-plan-review")):
            job = self.doc[name]["jobs"][job]
            self.assertEqual(job.get("permissions", self.doc[name]["permissions"]), {"contents": "write", "pull-requests": "write"})
            body = active(self.text[name])
            for word in ("--force", "+HEAD", "git merge", "/merge", "refs/heads/main\"", "set -x"):
                self.assertNotIn(word, body, f"{name}: {word}")
            step = job["steps"][-1]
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

    def test_the_plan_review_may_have_a_light_slot(self):
        """It takes seconds and waited behind jobs of an hour. A variable that only this job reads names the light runners (ci-runners.md,
        "Light pool"); without it the job runs where the others do. A slot has no docker, and the job has to stay one that needs none."""
        (job,) = self.doc["relay-agent-plan-review"]["jobs"].values()
        self.assertEqual(job["runs-on"], "${{ vars.PLAN_REVIEW_RUNNER_LABEL || vars.RUNNER_LABEL || 'self-hosted-hv' }}")
        self.assertEqual([path.name for path in sorted(WORKFLOWS.glob("*.y*ml")) if "PLAN_REVIEW_RUNNER_LABEL" in path.read_text(encoding="utf-8")],
                         ["relay-agent-plan-review.yaml"], "the variable moves one job")
        self.assertNotIn("container", job)
        self.assertNotIn("services", job)
        self.assertNotIn("docker", active(self.text["relay-agent-plan-review"]))
        self.assertEqual([step["uses"].split("@")[0] for step in job["steps"] if "uses" in step], ["actions/checkout"])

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
        self.assertEqual(writing, ["relay-agent-host-release", "relay-agent-pairing-review", "relay-agent-plan-review", "relay-agent-relay-release",
                                   "relay-agent-site-render"])
        self.assertEqual(by_tag, [])

    def test_the_same_opentofu_comes_from_the_same_action_everywhere(self):
        """What relay-agent-site-render.yaml renders is validated in relay-agent-sdn.yaml. The first names the action by commit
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
        proposing = {}
        for path in sorted(WORKFLOWS.glob("relay-agent-*.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            proposing |= {name: job for name, job in doc["jobs"].items()
                          if (job.get("permissions", doc.get("permissions")) or {}).get("pull-requests") == "write"}
        self.assertLessEqual({"relay-agent-site-values", "relay-agent-plan-review"}, set(proposing))
        for name, job in proposing.items():
            self.assertEqual([step["with"].get("fetch-depth") for step in job["steps"] if "actions/checkout" in step.get("uses", "")],
                             [0], name)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git") and os.name != "nt", "bash and git, not on Windows")
    def test_the_last_step_of_the_render_and_the_step_of_main(self):
        """The steps themselves. `python3` is a stand-in that answers for the generator, the checks and the forge tool."""
        jobs = self.doc["relay-agent-site-render"]["jobs"]
        stub = f"""#!/bin/sh
echo "$*" >>"$CALLS"
case "$2 $3" in " "*) exit 0 ;; esac
case "$1 $2" in
  "scripts/relay_agent_site.py patch") exec {shlex.quote(sys.executable)} -B {shlex.quote(str(ROOT))}/scripts/relay_agent_site.py patch "$3" ;;
  "scripts/relay_agent_site.py check") if [ -e "$TMPDIR/rendered" ]; then exit 0; fi; exit "$WANT_SITE" ;;
  "scripts/relay_agent_site.py render") : >"$TMPDIR/rendered"
    case "$STALE" in "" | "no list" | "empty list" | "the VM site" | "no list of the VM site" | "empty list of the VM site") ;;
      missing) echo new >missing ;; *) echo new >generated ;; esac
    [ "$STALE" != another ] || echo new >reviewed ;;
  "scripts/relay_agent_site.py files") case "$STALE" in unnamed | "no list") exit 1 ;; "empty list") exit 0 ;; esac; echo generated; echo missing ;;
  "scripts/relay_agent_runtime.py check") if [ -e "$TMPDIR/runtime" ]; then exit 0; fi; exit "$WANT_RUNTIME" ;;
  "scripts/relay_agent_runtime.py render") : >"$TMPDIR/runtime"; [ "$STALE" != "the VM site" ] || echo new >site-input ;;
  "scripts/relay_agent_runtime.py files") case "$STALE" in "no list of the VM site") exit 1 ;; "empty list of the VM site") exit 0 ;; esac; echo site-input ;;
  "scripts/relay_agent_approval.py check") exit "$WANT_APPROVAL" ;;
  "scripts/relay_agent_forge.py propose" | "scripts/relay_agent_forge.py withdraw") cat >"$TMPDIR/token" ;;
esac
"""
        render, main = "relay-agent-site-render", "relay-agent-site-values"
        # job, pin or file stale, the site's `check` before the render, `approval check` -> exit, what happens; the VM site's `check`
        for job, stale, site, approval, code, wanted, runtime in (*((*row, 0) for row in (
                (main, "", 0, 0, 0, "withdraw"), (main, "1", 0, 0, 0, "propose"), (main, "1", 1, 0, 1, "propose"),
                # A standing approval holds the pin: a pull request that would move it is open since before, and is closed.
                (main, "1", 0, 1, 0, "withdraw"), (main, "1", 1, 1, 1, "withdraw"),
                # Another file changed: nothing leaves the job.
                (main, "another", 0, 0, 1, None),
                # The generator does not name its own files, whether one of them is stale or none: that is a fault, and no "main is current".
                (main, "unnamed", 0, 0, 1, None), (render, "unnamed", 1, 0, 1, None),
                *((job, stale, 0, 0, 1, None) for job in (main, render) for stale in (
                    "no list", "empty list", "no list of the VM site", "empty list of the VM site")),
                # A file of the generator that the commit does not have: git shows it as untracked, and not as a difference.
                (main, "missing", 1, 0, 1, "propose"), (render, "missing", 1, 0, 1, "patch"),
                (render, "", 0, 0, 0, None), (render, "", 1, 0, 1, None), (render, "1", 1, 0, 1, "patch"), (render, "1", 1, 1, 1, None))),
                # The input of the VM site has a generator and a check of its own.
                (main, "the VM site", 0, 0, 1, "propose", 1), (render, "the VM site", 0, 0, 1, "patch", 1),
                (main, "", 0, 0, 1, "withdraw", 1), (render, "", 0, 0, 1, None, 1)):
            with self.subTest(job=job, stale=stale, site=site, approval=approval, runtime=runtime), tempfile.TemporaryDirectory() as tmp:
                tmp, script = Path(tmp), jobs[job]["steps"][-1]["run"]

                def git(*args, at="work"):
                    done = subprocess.run(["git", "-C", str(tmp / at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    return done.stdout.strip()

                for directory in ("work", "origin", "bin"):
                    (tmp / directory).mkdir()
                git("init", "-q", "--bare", at="origin")
                git("init", "-q", "-b", "main")
                for file in ("generated", "site-input", "reviewed"):
                    (tmp / "work" / file).write_text("old\n", encoding="ascii")
                git("add", "-A")
                git("commit", "-q", "-m", "x")
                git("remote", "add", "origin", str(tmp / "origin"))
                git("push", "-q", "origin", "main", "main:refs/heads/topic")
                for name, text in (("python3", stub), ("sleep", "#!/bin/sh\n")):
                    (tmp / "bin" / name).write_text(text, encoding="utf-8")  # a path of this computer is in it
                    (tmp / "bin" / name).chmod(0o755)
                env = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp), "TMPDIR": str(tmp), "CALLS": str(tmp / "calls"),
                       "WANT_SITE": str(site), "WANT_RUNTIME": str(runtime), "WANT_APPROVAL": str(approval), "STALE": stale, "RUNNER_TEMP": str(tmp)}
                if job == main:  # the other one gets none of it, and `set -u` would say so
                    env |= {"REPOSITORY": "o/r", "API_URL": "https://forge.invalid/api/v1", "BRANCH": "relay-agent/site-values",
                            "FORGE_TOKEN": "CANARYtoken"}
                before = git("for-each-ref", at="origin")
                where = subprocess.run(["bash", "-c", "command -v python3"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(where.stdout.strip(), str(tmp / "bin/python3"), "the stand-in must be first on PATH")
                done = subprocess.run(["bash", "-c", script], cwd=tmp / "work", env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                calls = (tmp / "calls").read_text(encoding="utf-8")
                self.assertNotIn("CANARYtoken", calls + done.stdout + done.stderr, "never an argument, never printed")
                for verb in ("propose", "withdraw"):
                    self.assertEqual(f"relay_agent_forge.py {verb}" in calls, wanted == verb, calls)
                self.assertEqual(git("for-each-ref", at="origin"), before, "the steps push nothing themselves")
                if wanted == "propose":
                    changed = {"missing": "missing", "the VM site": "site-input"}.get(stale, "generated")
                    self.assertRegex(calls, rf"propose .* to main {changed}\n", "exactly the changed file")
                    self.assertIn(" --label no-automerge ", calls, "the review bots merge none that has it")
                    self.assertEqual((tmp / "token").read_text(encoding="ascii"), "CANARYtoken\n")
                if wanted == "patch":
                    self.assertIn(b"\n+new\n", site_files.patch_of(done.stdout))
                    self.assertTrue(done.stdout.endswith("\n----- END PATCH -----\nThe log is whole up to here.\n"), done.stdout)
                    # A fault of the packing is found by the job itself, and nothing is printed that looks like a patch. Either a program of it
                    # says so, or the command that takes the patch out does, and then its reason stands in the log.
                    refused = "refuses the "
                    for name, text, what in (("od", "exit 1", "could not pack"), ("od", "cat >/dev/null", refused),
                                             ("od", 'command -p od "$@" | sed 1d', refused), ("gzip", 'command -p gzip "$@"; exit 1', "could not pack"),
                                             ("tr", "command -p tr -d ' ' | sed '1s/^../00/'", refused)):
                        with self.subTest(name=name, text=text):
                            (tmp / "bin" / name).write_text(f"#!/bin/sh\n{text}\n", encoding="ascii")
                            (tmp / "bin" / name).chmod(0o755)
                            fault = subprocess.run(["bash", "-c", script], cwd=tmp / "work", env=env, capture_output=True, text=True, timeout=60)
                            (tmp / "bin" / name).unlink()
                            self.assertEqual(fault.returncode, 1, fault.stdout + fault.stderr)
                            self.assertRegex(fault.stdout, rf"\nA generated file is stale, and this job .*{what}")
                            self.assertEqual("NOT WHOLE" in fault.stderr, what == refused, fault.stderr)
                            self.assertNotIn(" PATCH", fault.stdout)
                else:
                    self.assertNotIn(" PATCH", done.stdout)
                self.assertEqual("changed what the generator does not write, and nothing is pushed: reviewed\n" in done.stdout,
                                 stale == "another", done.stdout)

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
        """The merge rule of main waits for every check that reports on a pull request. This one needs what other hosts serve on that
        day, and boots a container with CAP_SYS_ADMIN and no AppArmor profile. So no request starts it by itself (its header)."""
        doc = yaml.safe_load((WORKFLOWS / "relay-agent-vm-image.yaml").read_text(encoding="utf-8"))
        self.assertEqual(doc.get("on", doc.get(True)), {"workflow_dispatch": None})

    def test_the_committed_render_is_current(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("relay_agent_outer_filter", ROOT / "scripts/relay_agent_outer_filter.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        code, _ = module.check()
        self.assertEqual(code, 0, "run python3 scripts/relay_agent_outer_filter.py render (CI does, and prints the patch)")


@unittest.skipUnless(shutil.which("git"), "git")
class ShortWay(unittest.TestCase):
    """Which change is tested after the last merge of the path alone (`short_way`): one that touches no line with the name of this
    work in it, in what it stands under or in what stands under it. A repository made here, with the real filter of the workflow."""
    HOST = "ansible/host_vars/ai-node3.yml"
    WORKFLOW = path_of_merges.WORKFLOW
    UNNAMED = "at no line with relay_agent in it, above it or under it"
    BEFORE = {
        "inventory/hosts.yml": "all:\n  a-runner: 192.0.2.1\n", "ansible/site.yml": "- hosts: all\n",
        "ansible/roles/pr_reviewer/defaults/main.yml": "paths:\n  - scripts/relay_agent_site.py\n  - scripts/another.py\n",
        "justfile": "another:\n    true\n\nrelay-agent-check:\n    python scripts/edge/agent_pins.py check\n",
        HOST: ("swap: 1\nrelay_agent_host_outer_filter_state: \"present\"\nrelay_agent_host_paths:\n  - /mnt/a\n  - /mnt/b\n"
               "zfs: 1\narc: 1\n"),
        "scripts/relay_agent_site.py": "1\n", "docs/another.md": "1\n"}

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-agent-short-way-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.git("init", "--quiet", "--initial-branch", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false"),
                           ("core.autocrlf", "false")):
            self.git("config", key, value)
        self.commit({**self.BEFORE, self.WORKFLOW: (ROOT / self.WORKFLOW).read_text(encoding="utf-8")})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args):
        return path_of_merges.command(self.root, "git", *args)

    def write(self, files):
        for rel, text in files.items():
            if text is None:
                (self.root / rel).unlink()
            else:
                (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                (self.root / rel).write_bytes(text.encode("utf-8"))

    def commit(self, files):
        self.write(files)
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", "a change")

    def edited(self, rel, old, new):
        self.assertEqual(self.BEFORE[rel].count(old), 1)
        return {rel: self.BEFORE[rel].replace(old, new)}

    def way(self, files):
        """What is said of a pull request with FILES, cut from main."""
        self.git("checkout", "--quiet", "--force", "-B", "change", "refs/remotes/origin/main")
        self.commit(files)
        return path_of_merges.short_way(self.root)

    def on_main(self, files):
        self.git("checkout", "--quiet", "--force", "-B", "before", "refs/remotes/origin/main")
        self.commit(files)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def assertNamed(self, files, rel, line):
        """The change is tested whole, for LINE of REL."""
        self.assertEqual(self.way(files), (False, f"{rel} is changed at a line with relay_agent in it, above it or under it: {line}"))

    def test_a_common_file_alone_is_short_and_the_log_names_it(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        self.assertEqual(self.way(inventory), (True, f"only inventory/hosts.yml changed, {self.UNNAMED}"))
        for files in (self.edited("ansible/site.yml", "all", "some"), self.edited("justfile", "true", "false"),
                      self.edited(self.HOST, "swap: 1", "swap: 2"), self.edited(self.HOST, "arc: 1", "arc: 2"),
                      self.edited(self.HOST, "zfs: 1", "zfs: 2"),  # right below a key of this work, and not under it
                      # An entry of the list that does not have the name, whoever it is for.
                      self.edited("ansible/roles/pr_reviewer/defaults/main.yml", "  - scripts/another.py\n", ""),
                      {**inventory, **self.edited("justfile", "true", "false")}):
            with self.subTest(files=files):
                self.assertEqual(self.way(files), (True, f"only {', '.join(sorted(files))} changed, {self.UNNAMED}"))

    def test_a_file_that_does_not_start_the_check_changes_nothing(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        self.assertEqual(self.way({**inventory, "docs/another.md": "2\n", "scripts/new.py": "2\n"}),
                         (True, f"only inventory/hosts.yml changed, {self.UNNAMED}"))
        self.assertEqual(self.way({"docs/another.md": "2\n"}), (False, "no changed file is one that starts this check"))

    def test_a_file_in_a_folder_below_the_shared_ones_is_tested_whole(self):
        """The forge's `*` ends at a `/`, so such a file does not start the check. Beside a shared one that does, it is not passed over,
        whether it has a line with the name or not."""
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        for rel in ("ansible/host_vars/ai-node3/a.yml", "ansible/host_vars/ai-node/b/c.yml"):
            with self.subTest(rel):
                self.on_main({rel: "swap: 1\n"})
                for files in ({rel: "swap: 2\n"}, {rel: "swap: 2\n", **inventory}, {rel: None, **inventory}):
                    self.assertEqual(self.way(files), (False, f"{rel} is in a folder below the shared files, and the forge's filter does "
                                                              "not find it"))

    def test_a_line_with_the_name_in_a_common_file_is_tested_whole(self):
        reviewers = "ansible/roles/pr_reviewer/defaults/main.yml"
        for name, files, rel, line in (
                ("added", self.edited("ansible/site.yml", "all\n", "all\n  roles: [relay_agent_vnet_dns]\n"), "ansible/site.yml",
                 "+  roles: [relay_agent_vnet_dns]"),
                ("removed", self.edited(reviewers, "  - scripts/relay_agent_site.py\n", ""), reviewers, "-  - scripts/relay_agent_site.py"),
                ("removed with the whole file", {"justfile": None}, "justfile", "-relay-agent-check:"),
                ("changed", self.edited(self.HOST, '"present"', '"off"'), self.HOST, '-relay_agent_host_outer_filter_state: "present"'),
                ("with a hyphen", self.edited("justfile", "relay-agent-check:", "relay-agent-look:"), "justfile", "-relay-agent-check:"),
                ("in a comment", self.edited("justfile", "another:", "# no relay-agent\nanother:"), "justfile", "+# no relay-agent"),
                # These lines do not have the name in them, but stand under it.
                ("under our key", self.edited(self.HOST, "  - /mnt/b\n", ""), self.HOST, "-  - /mnt/b"),
                ("under our recipe", self.edited("justfile", "    python scripts/edge/agent_pins.py check\n", "    true\n"), "justfile",
                 "-    python scripts/edge/agent_pins.py check"),
                ("beside a change of another", {**self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2"),
                                                **self.edited(self.HOST, '"present"', '"absent"')}, self.HOST,
                 '-relay_agent_host_outer_filter_state: "present"')):
            with self.subTest(name):
                self.assertNamed(files, rel, line)

    def test_a_line_stands_under_every_key_above_it_that_is_less_indented(self):
        """No file has such a key today. Whoever writes the first one has it right from the start."""
        rel = "inventory/hosts.yml"
        ours = ("all:\n  children:\n    relay_agent_hosts:\n      hosts:\n# a comment in the first column\n\n        ai-node3: {}\n"
                "    others:\n      hosts:\n        a-runner: {}\n  vars:\n    relay_agent_paths:\n    - /mnt/a\n\n    # of others\n"
                "    paths:\n    - /mnt/c\n    more: 1\n"
                "  plays:\n  - name: relay_agent_play\n    tags: a\n  - name: another\n    tags: b\n")
        self.on_main({rel: ours})
        for name, old, new, line in (
                ("added below it", "ai-node3: {}\n", "ai-node3: {}\n        ai-node2: {}\n", "+        ai-node2: {}"),
                ("taken away below it", "        ai-node3: {}\n", "", "-        ai-node3: {}"),
                ("moved out of it", "        ai-node3: {}\n    others:\n      hosts:\n",
                 "    others:\n      hosts:\n        ai-node3: {}\n", "-        ai-node3: {}"),
                ("moved into it", "    others:\n      hosts:\n        a-runner: {}\n", "        a-runner: {}\n    others:\n      hosts:\n",
                 "+        a-runner: {}"),
                ("an entry as far in as its key", "    - /mnt/a\n", "    - /mnt/b\n", "-    - /mnt/a"),
                ("in the same entry of a list", "tags: a", "tags: c", "-    tags: a"),
                ("an empty line", "column\n\n", "column\n", "-"),
                ("a comment", "# a comment in", "# this is in", "-# a comment in the first column"),
                # The changed line is one of others, and the next one, which did not change, gets another key by it.
                ("a line that stayed comes under it", "    paths:\n", "", "=    - /mnt/c"),
                ("a line that stayed goes out of it", "    - /mnt/a\n", "    these:\n    - /mnt/a\n", "=    - /mnt/a")):
            with self.subTest(name):
                self.assertEqual(ours.count(old), 1)
                self.assertNamed({rel: ours.replace(old, new)}, rel, line)
        for name, old, new in (("under the next key", "a-runner: {}", "b-runner: {}"), ("the next key", "more: 1", "more: 2"),
                               ("in the next entry of a list", "tags: b", "tags: c"),
                               ("a new key after it, before an empty line and a comment", "- /mnt/a\n", "- /mnt/a\n    less: 1\n")):
            with self.subTest(name):
                self.assertEqual(ours.count(old), 1)
                self.assertEqual(self.way({rel: ours.replace(old, new)}), (True, f"only {rel} changed, {self.UNNAMED}"))

    def test_a_line_that_a_line_with_the_name_stands_under_is_tested_whole(self):
        """In the old file or in the new one. A line beside one with the name is one of others: that is meant (`named_line`)."""
        rel = "ansible/site.yml"
        ours = ("- hosts: all\n  tags: a\n  vars:\n    b: 1\n  roles:\n    - role: another\n      tags: c\n    - role: more\n      vars:\n"
                "        relay_agent_a: 1\n  tasks:\n    # relay_agent_vnet_dns is not here\n    - ping: d\n"
                "- hosts: some\n  tags: e\n\n  # relay-agent: nothing here\n")
        self.on_main({rel: ours})
        for name, old, new, line in (
                ("the entry of a list that all of it is", "- hosts: all\n", "- hosts: few\n", "-- hosts: all"),
                ("a key", "  roles:\n", "  pre_roles:\n", "-  roles:"),
                ("the entry right above", "    - role: more\n", "    - role: less\n", "-    - role: more"),
                ("a key that comes between", "      vars:\n", "      vars:\n       with:\n", "+       with:"),
                ("a key that goes away", "    - role: more\n      vars:\n", "    - role: more\n", "-      vars:"),
                ("a key over a comment with the name", "  tasks:\n", "  post_tasks:\n", "-  tasks:"),
                ("the entry over a comment at its end", "- hosts: some\n", "- hosts: none\n", "-- hosts: some")):
            with self.subTest(name):
                self.assertEqual(ours.count(old), 1)
                self.assertNamed({rel: ours.replace(old, new)}, rel, line)
        for name, old, new in (("beside the key that has it", "tags: a", "tags: f"), ("a key beside it, with what is under it",
                               "  vars:\n    b: 1\n", ""), ("the entry before", "- role: another", "- role: others"),
                               ("in the entry before", "tags: c", "tags: f"), ("the entry after a comment", "- ping: d", "- ping: f"),
                               ("a comment stands under what is less far in, and not under what is before it", "tags: e", "tags: f")):
            with self.subTest(name):
                self.assertEqual(ours.count(old), 1)
                self.assertEqual(self.way({rel: ours.replace(old, new)}), (True, f"only {rel} changed, {self.UNNAMED}"))
        recipes = "another *args:\n    true\n    bash scripts/relay-agent-store.sh\n\n# relay-agent-check: not that one\nmore:\n    true\n"
        self.on_main({"justfile": recipes})
        self.assertNamed({"justfile": recipes.replace("another *args", "another")}, "justfile", "-another *args:")
        self.assertEqual(self.way({"justfile": recipes.replace("    true\n    bash", "    false\n    bash")})[0], True)
        self.assertEqual(self.way({"justfile": recipes.replace("more:", "less:")})[0], True)

    def test_what_goes_on_in_the_next_lines_wherever_they_stand_is_tested_whole(self):
        """YAML does not look at how far in a line stands inside of a bracket or a quote, and just does not inside of a bracket, a string of
        three quotes or a command, or after a backslash. No file has this below the name today."""
        rel, said = self.HOST, "what changed cannot be read: ValueError: a line with relay_agent in it or above it goes on in the next one"
        for name, ours, old, new in (
                ("a list", "relay_agent_a: [\n/mnt/a,\n/mnt/b\n]\n", "/mnt/b", "/mnt/c"),
                ("a mapping", "relay_agent_a: {\nx: 1,\ny: 2\n}\n", "y: 2", "y: 3"),
                ("under a key with the name", "relay_agent_a:\n  b: [\n/mnt/a,\n/mnt/b\n]\n", "/mnt/b", "/mnt/c"),
                ("with a comment behind it", "relay_agent_a: [  # not ]\n/mnt/a,\n/mnt/b\n]\n", "/mnt/b", "/mnt/c"),
                ("with a bracket in a string", "relay_agent_a: [\"]\",\n/mnt/a,\n/mnt/b\n]\n", "/mnt/b", "/mnt/c"),
                ("with an apostrophe in a word", "relay_agent_a: [it's, [b's],\nc,\nd\n]\n", "d\n", "e\n"),
                ("a string", "relay_agent_a: \"a\nb\nc\"\n", "c\"", "d\""),
                ("a string in single quotes", "relay_agent_a: 'a\nb\nc'\n", "c'", "d'"),
                ("a string with a quote and a # in it", "relay_agent_a: \"a\\\" # b\nc\nd\"\n", "d\"", "e\""),
                # What looks like a comment is a line of the string.
                ("a block string", "relay_agent_a: |\n  a\nother: |\n  # b\n", "other: |\n", ""),
                ("a folded one", "relay_agent_a: >-  # folded\n  a\nother: |\n  # b\n", "other: |\n", "")):
            with self.subTest(name):
                before = "swap: 1\n" + ours
                after = before.replace(old, new)
                self.assertEqual(before.count(old), 1)
                self.assertNotEqual(yaml.safe_load(before)["relay_agent_a"], yaml.safe_load(after)["relay_agent_a"])
                self.on_main({rel: before})
                self.assertEqual(self.way({rel: after}), (False, said))
        for name, value in (  # in the justfile, each with a line that is no more than "b"
                ("a bracket", "(\n'a' + '''\nb\n''')"), ("a backslash", "'a' + \\\nb\n"), ("a backslash and a comment", "a + \\ # c\nb\n"),
                ("a command", "`echo a\nb\n`"), ("a command in three backticks", "```\necho a\nb\n```"),
                ("with a command of one backtick in it", "```echo `date`\nb\n```"),
                ("a string in three quotes", "'''it's\nb\n'''"), ("the same with a letter before it", "x'''\nb\n'''"),
                ("a string in three double quotes", "\"\"\"say \"a\nb\n\"\"\""),
                ("the same with an escaped quote before two more", "\"\"\"say \\\"\"\"\nb\n\"\"\""),
                ("a second one", "\"\"\"a\"\"\" + \"\"\"\nb\n\"\"\""), ("a second one in single quotes", "'''a''' + '''\nb\n'''")):
            with self.subTest(name):
                before = f"relay-agent-args := {value}\n"
                self.assertEqual(before.count("\nb\n"), 1)
                self.on_main({"justfile": before})
                self.assertEqual(self.way({"justfile": before.replace("\nb\n", "\nc\n")}), (False, said))
        # Not open, and yet it counts as open: the program does not say of these what they are.
        for name, ours in (("an apostrophe in a word", "relay_agent_a: it's\n"), ("a # in a string", "relay_agent_a: \"disk # 2\"\n")):
            with self.subTest(name):
                self.on_main({rel: "swap: 1\n" + ours})
                self.assertEqual(self.way({rel: "swap: 2\n" + ours}), (False, said))
        # A line of a recipe that ends in a backslash: the next one is a line of the recipe too, so it stands under the name.
        before = ("a := 'a' + \\\n'b'\nrelay-agent-a := '''it's \\''' + `echo \"a` + ```echo `date` | wc``` # it is not \\\n"
                  "relay-agent-b := \"\"\"it is \"a\" now\"\"\"\nrelay-agent-c := \"\"\"it is \\\"a\\\"\"\"\"\n"
                  "relay-agent-look:\n    bash look.sh \\\n      --all\n\nanother:\n    true\n")
        self.on_main({"justfile": before})
        self.assertEqual(self.way({"justfile": before.replace("true", "false")}), (True, f"only justfile changed, {self.UNNAMED}"))
        self.assertNamed({"justfile": before.replace("--all", "--one")}, "justfile", "-      --all")
        # What ends on its own line, and what others have over several.
        before = ("swap: 1\npaths: [\n/mnt/c\n]\n"
                  "relay_agent_a: \"{{ relay_agent_b == 'present' }}\"\nrelay_agent_b: \"present\" # the host's (one\n"
                  "# it's a comment [\nrelay_agent_c: [/mnt/a]\nrelay_agent_d:\n  - {a: 'b', c: \"d\"}\n  - a > b\nzfs: 1\n")
        self.on_main({rel: before})
        for old, new in (("swap: 1", "swap: 2"), ("zfs: 1", "zfs: 2")):
            self.assertEqual(self.way({rel: before.replace(old, new)}), (True, f"only {rel} changed, {self.UNNAMED}"))

    def test_a_common_file_that_git_does_not_show_as_text_is_read_all_the_same(self):
        rel, state = self.HOST, '-relay_agent_host_outer_filter_state: "present"'
        off, swap = self.edited(rel, '"present"', '"off"'), self.edited(rel, "swap: 1", "swap: 2")
        self.on_main({".gitattributes": f"{rel} -diff\n"})
        self.assertNamed(off, rel, state)
        self.assertEqual(self.way(swap), (True, f"only {rel} changed, {self.UNNAMED}"))
        self.on_main({".gitattributes": None, rel: self.BEFORE[rel] + "nul: \"\0\"\n"})
        self.assertNamed({rel: off[rel] + "nul: \"\0\"\n"}, rel, state)
        self.assertEqual(self.way({rel: swap[rel] + "nul: \"\0\"\n"}), (True, f"only {rel} changed, {self.UNNAMED}"))

    def test_a_change_of_how_git_reads_the_files_is_tested_whole(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        for rel in (".gitattributes", "ansible/.gitattributes"):
            for files in ({}, inventory):
                with self.subTest(rel=rel, files=files):
                    self.assertFalse(self.way({rel: "*.yml -diff\n", **files})[0])
            self.assertEqual(self.way({rel: "*.yml -diff\n", **inventory}), (False, f"{rel} says how git shows a file and checks it out"))

    def test_a_file_of_this_work_is_tested_whole(self):
        """Every entry of the real filter that is not one of the common files, alone and beside one of them."""
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        paths = yaml.safe_load((ROOT / self.WORKFLOW).read_text(encoding="utf-8"))[True]["pull_request"]["paths"]
        own = [path for path in paths if path not in path_of_merges.COMMON]
        self.assertEqual(len(own), len(paths) - len(path_of_merges.COMMON))
        for path in own:
            rel = path.replace("**", "a/b").replace("*", "x")
            with self.subTest(rel):
                self.assertEqual(self.way({rel: "3\n"}), (False, f"{rel} is a file of this work"))
                self.assertEqual(self.way({rel: "3\n", **inventory}), (False, f"{rel} is a file of this work"))
        self.assertEqual(self.way({"scripts/relay_agent_site.py": None, "scripts/relay_agent_new.py": "1\n"}),
                         (False, "scripts/relay_agent_new.py is a file of this work, and 1 more are"))
        # Moved out of the filter: the place it left counts. And a change of the filter does not decide about itself.
        self.assertFalse(self.way({"scripts/relay_agent_site.py": None, "scripts/site.py": "1\n", **inventory})[0])
        text = (ROOT / self.WORKFLOW).read_text(encoding="utf-8")
        for line in ('      - ".gitea/workflows/relay-agent-*.yaml"\n', '      - "scripts/relay_agent_*.py"\n'):
            self.assertEqual(text.count(line), 2)
            text = text.replace(line, "")
        self.assertEqual(self.way({self.WORKFLOW: text, "scripts/relay_agent_site.py": "2\n", **inventory})[0], False)

    def test_an_entry_of_the_filter_that_the_forge_may_read_in_another_way_is_tested_whole(self):
        """Why: for the forge `**/` can be no directory too, so docs/another.md belongs to the first one, and fnmatch does not find it."""
        files = {**self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2"), "docs/another.md": "2\n"}
        text, last = (ROOT / self.WORKFLOW).read_text(encoding="utf-8"), '      - "justfile"\n'
        for entry in ("docs/**/another.md", "**/another.md", "!docs/another.md", "docs/anotherx?.md", "docs/an+other.md", "docs/[a-z]*.md",
                      "docs/another\\\\.md"):
            with self.subTest(entry):
                self.on_main({self.WORKFLOW: text.replace(last, f'{last}      - "{entry}"\n', 1)})
                self.assertEqual(self.way(files), (False, "what changed cannot be read: ValueError: the filter has " + entry.replace(
                    "\\\\", "\\") + ", which the forge may read in another way"))
        self.on_main({self.WORKFLOW: text.replace(last, f'{last}      - "docs/*/**"\n', 1)})
        self.assertEqual(self.way(files), (True, f"only inventory/hosts.yml changed, {self.UNNAMED}"))

    def test_a_commit_of_main_is_tested_whole(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        self.assertTrue(self.way(inventory)[0])
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        on_main = (False, "nothing is changed against main: this is a commit of main")
        self.assertEqual(path_of_merges.short_way(self.root), on_main)
        self.commit({"docs/another.md": "3\n"})  # and main has gone on since
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "--quiet", "HEAD~1")
        self.assertEqual(path_of_merges.short_way(self.root), on_main)

    def test_what_main_got_meanwhile_is_not_the_change(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")
        self.git("checkout", "--quiet", "-B", "later", "refs/remotes/origin/main")
        self.commit({"scripts/relay_agent_site.py": "2\n"})
        later = self.git("rev-parse", "HEAD")
        self.assertTrue(self.way(inventory)[0])
        self.git("update-ref", "refs/remotes/origin/main", later)
        self.assertTrue(path_of_merges.short_way(self.root)[0])
        self.git("merge", "--quiet", "--no-edit", later)
        self.assertTrue(path_of_merges.short_way(self.root)[0], "main merged into the branch")

    def test_what_cannot_be_read_is_tested_whole(self):
        inventory = self.edited("inventory/hosts.yml", "192.0.2.1", "192.0.2.2")

        def no_main():
            self.git("update-ref", "-d", "refs/remotes/origin/main")

        def no_shared_history():
            self.git("checkout", "--quiet", "--orphan", "alone")
            self.git("commit", "--quiet", "--message", "alone")

        def no_filter(text):
            def on_main():
                self.git("checkout", "--quiet", "-B", "odd", "refs/remotes/origin/main")
                self.commit({self.WORKFLOW: text})
                self.git("update-ref", "refs/remotes/origin/main", "HEAD")
                self.commit(inventory)
            return on_main

        def the_mode_alone():
            self.git("update-index", "--chmod=+x", "justfile")
            self.git("commit", "--quiet", "--message", "a mode")
            self.git("checkout", "--quiet", "--force")

        def a_line_without_a_sign():  # a carriage return in the middle of it
            self.commit({"ansible/site.yml": "- hosts: all\n  tags: a\r  roles: [relay_agent_vnet_dns]\n"})

        unread, uncommitted = "what changed cannot be read: ", "there is a change that no commit holds"
        for name, spoil, said in (
                ("the mode of a file alone", the_mode_alone, unread), ("a line without a sign", a_line_without_a_sign, unread),
                ("no origin/main", no_main, unread), ("no shared history", no_shared_history, unread),
                ("no workflow on main", no_filter(None), unread), ("a filter that is no YAML", no_filter("on: [\n"), unread),
                ("a workflow without a filter", no_filter("on:\n  pull_request:\n"), unread),
                ("no repository", lambda: shutil.rmtree(self.root / ".git"), unread),
                ("a changed file", lambda: self.write({"docs/another.md": "9\n"}), uncommitted),
                ("a new file", lambda: self.write({"docs/new.md": "9\n"}), uncommitted)):
            with self.subTest(name):
                self.setUp()  # another repository
                self.assertTrue(self.way(inventory)[0])
                spoil()
                short, why = path_of_merges.short_way(self.root)
                self.assertFalse(short, why)
                self.assertTrue(why.startswith(said), why)

    def test_a_new_image_of_the_hub_and_a_new_name_at_the_edge_are_short(self):
        """The two files as they are in this tree. Each release of the hub changes the first one, and the path has a long way for nothing if
        that counts as this work's."""
        hub, names = path_of_merges.runtime.pairing.HUB, "kubernetes/edge/hostnames.yaml"
        real = {rel: (ROOT / rel).read_text(encoding="utf-8") for rel in (hub, names)}
        self.on_main(real)
        pinned, count = re.subn(r"(chifor\.me/release: relay-)\S+|(relay/control-plane@sha256:)[0-9a-f]{64}",
                                lambda match: match[1] + "99.0.0-release-1" if match[1] else match[2] + "0" * 64, real[hub])
        self.assertEqual(count, 4, "the release, and the image of the hub and of its two init containers")
        self.assertEqual(self.way({hub: pinned}), (True, f"only {hub} changed, {self.UNNAMED}"))
        added = real[names].replace("\nhosts:\n", "\nhosts:\n  another:\n    exposure: private\n", 1)
        self.assertNotEqual(added, real[names])
        self.assertEqual(self.way({names: added}), (True, f"only {names} changed, {self.UNNAMED}"))
        # What this work has or gets there is tested whole, like everywhere.
        line = "  - 192.0.2.2/32  # the VNet of relay-agent-vm"
        self.assertNamed({names: real[names].replace("\nagent_sources:\n", f"\nagent_sources:\n{line}\n", 1)}, names, "+" + line)
        for name, ours in (("RELAY_AGENT_GIT_DIR", False), ("relay-agent-archives", False), ("RELAY_AGENT_ARCHIVE_TENANT_MAX_BYTES", False),
                           ("RELAY_AGENT_COMMUNICATION", False), ("relay-agent-control-plane", False), ("relay-agent-controller-rules", True),
                           ("relay_agent_gitea_key", True), ("relay-agent-guards", True), ("relay-agent", True)):
            with self.subTest(name=name):
                self.assertEqual(bool(path_of_merges.OURS.search(name)), ours)

    def test_the_offline_check_tests_the_tree_as_it_is_for_the_same_change(self):
        # Another one here is a decision: a change of it is then tested after one merge of the path and no other.
        hub, names = "kubernetes/apps/apps/relay/relay.yaml", "kubernetes/edge/hostnames.yaml"
        self.assertEqual(path_of_merges.COMMON, ("ansible/host_vars/ai-node*.yml", "ansible/roles/pr_reviewer/defaults/main.yml",
                                                 "ansible/site.yml", "inventory/hosts.yml", "justfile", hub, names))
        # What is generated from the hub's file and from the names at the edge is looked at for each change of them.
        for name, files in (("relay-agent-offline-check", path_of_merges.COMMON), (PATH_OF_MERGES, path_of_merges.COMMON),
                            ("relay-agent-site-render", (hub, names))):
            events = yaml.safe_load((WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8"))[True]
            for event in ("pull_request", "push"):
                self.assertLessEqual(set(files), set(events[event]["paths"]), (name, event))

    def test_each_part_runs_its_own_tests_and_says_what_it_leaves_out(self):
        """The parts decide each for itself, and main can move between two of them. So none hands its tests to another."""
        steps = [("nothing is switched on", "c0"), ("a merge", "c1"), ("the last merge", "c2")]
        suite = {name: ("true",) for name in ("test_a", "test_b", "test_c", "test_d", "test_e", "test_f")}
        asked = []

        class Tests:
            def __init__(self, estate, directory, jobs, wanted):
                self.wanted = wanted

            def along(self, commits):
                asked.append((sorted(self.wanted), commits))
                done = concurrent.futures.Future()
                done.set_result(None)
                return [{name: done for name in self.wanted} for _ in commits]

        def run(short, *arguments):
            asked.clear()
            said = io.StringIO()
            with mock.patch.multiple(path_of_merges, Estate=lambda directory: mock.Mock(root=directory), walk=lambda estate: iter(steps),
                                     suite=lambda root: suite, Tests=Tests, short_way=lambda root: short), contextlib.redirect_stdout(said):
                self.assertEqual(path_of_merges.main(list(arguments)), 0)
            (one,) = asked
            return (*one, said.getvalue())

        for short, commits in (((True, f"only inventory/hosts.yml changed, {self.UNNAMED}"), ["c2"]),
                               ((False, "scripts/relay_agent_site.py is a file of this work"), ["c0", "c1", "c2"])):
            tested = []
            for part in range(1, 6):
                names, on, said = run(short, "--part", f"{part}/5")
                tested += names
                self.assertTrue(names)
                self.assertEqual(on, commits)
                self.assertIn(f"path-of-merges: {'SHORT' if short[0] else 'whole'}: {short[1]}\n", said)
                self.assertEqual(f"this part runs its {len(names)} tests on the last commit alone. LEFT OUT: these tests on the 2 commits "
                                 "before it." in said, short[0], said)
                self.assertEqual("NOT TESTED after the others" in said, short[0], said)
                self.assertIn("  2 the last merge: ", said)
                self.assertEqual("  0 nothing is switched on: " in said, not short[0], said)
            self.assertEqual(sorted(tested), sorted(suite))
        # By hand, without --part, nothing is left out.
        names, on, said = run((True, "not asked"))
        self.assertEqual((names, on), (sorted(suite), ["c0", "c1", "c2"]))
        self.assertIn("path-of-merges: whole: no --part was given\n", said)


if __name__ == "__main__":
    unittest.main()
