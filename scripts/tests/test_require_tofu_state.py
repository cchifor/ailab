"""Tests for scripts/require-tofu-state.sh and the justfile recipes that call it.

Since 2026-12-27 the dev-workers state lives on dev-worker-4, and the workstation copy is renamed, next to a
note. A plan from a checkout without the state starts from nothing, and an apply would try to create every VM
again. The guard must:
- refuse anything it cannot confirm is a JSON state with a non-empty top-level resources list: absent, empty,
  malformed, truncated, resource-less, a directory, unreadable, or no parser to check it with;
- refuse a checkout that still carries the mark of a moved state, after a copy back or a rename back;
- let a real state through silently, whichever parser it finds;
- run before tofu in each recipe.
The recipes themselves (C1, docs/runbooks/dev-workers.md): with a name, the plan recipe saves and shows that one VM's
plan, with a meta file of what it was made from (the commit, the working tree, the time); the apply recipe applies only
that saved file, and refuses without it, without its meta, or when the plan is stale (another commit, a changed tree,
past the age limit); there is no whole-module apply.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD = REPO_ROOT / "scripts" / "require-tofu-state.sh"
JUSTFILE = REPO_ROOT / "justfile"
RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "dev-workers.md"
GUARDED_MODULES = ("kubernetes/infra/dev-workers", "kubernetes/infra/runners")
DW = "kubernetes/infra/dev-workers"
DW_GUARD = f"bash scripts/require-tofu-state.sh {DW}"
BASH = shutil.which("bash")
MOVED = "terraform.tfstate.moved-to-dev-worker-4-20261227"
NOTE = "STATE-MOVED-TO-DEV-WORKER-4.txt"
NOT_A_STATE = "is not valid JSON with a non-empty top-level resources list"

# Shaped like a tofu state with one resource. A nested attribute named "resources" holding [] must not make it
# look empty.
REAL_STATE = """{
  "version": 4,
  "terraform_version": "1.12.2",
  "serial": 16,
  "lineage": "00000000-0000-0000-0000-000000000000",
  "outputs": {},
  "resources": [
    {
      "mode": "managed",
      "type": "proxmox_virtual_environment_vm",
      "name": "dev_worker",
      "instances": [
        {
          "attributes": {
            "resources": []
          }
        }
      ]
    }
  ],
  "check_results": null
}
"""


@unittest.skipUnless(BASH, "needs bash")
class GuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = self.dir / "terraform.tfstate"

    def run_guard(self, env=None):
        return subprocess.run([BASH, str(GUARD), str(self.dir)], capture_output=True, text=True, env=env)

    def assert_refused(self, why, env=None):
        done = self.run_guard(env)
        self.assertEqual(1, done.returncode, done.stderr)
        self.assertIn(f"terraform.tfstate {why}", done.stderr)
        self.assertIn("dev-worker-4", done.stderr)
        self.assertIn("Never rename or copy a moved-to file back", done.stderr)
        self.assertIn('docs/runbooks/dev-workers.md, section "State and known plan lines"', done.stderr)
        self.assertEqual("", done.stdout)

    def assert_passes(self, env=None):
        done = self.run_guard(env)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("", done.stdout + done.stderr)

    # ---- the state file itself
    def test_absent_state_is_refused(self):
        self.assert_refused("is absent")

    def test_empty_state_is_refused(self):
        self.state.write_text("")
        self.assert_refused("is empty")

    def test_states_that_are_not_a_state_with_resources_are_refused(self):
        cases = {
            "no resources": '{\n  "version": 4,\n  "serial": 1,\n  "resources": [],\n  "check_results": null\n}\n',
            "truncated": '{\n  "version": 4,\n  "resources": [\n',
            "malformed, shaped right": '{\n  "resources": [\n}\n',
            "top level is a list": '[\n  {"resources": [1]}\n]\n',
            "resources is not a list": '{\n  "resources": {"a": 1}\n}\n',
            "no resources key": '{\n  "version": 4\n}\n',
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.state.write_text(text)
                self.assert_refused(NOT_A_STATE)

    def test_a_directory_is_refused(self):
        self.state.mkdir()
        self.assert_refused("is not a regular file")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_state_is_refused(self):
        self.state.write_text(REAL_STATE)
        self.state.chmod(0)
        self.addCleanup(self.state.chmod, 0o600)
        self.assert_refused("is not readable")

    def test_real_state_passes_silently(self):
        self.state.write_text(REAL_STATE)
        self.assert_passes()

    def test_minified_and_crlf_real_states_pass(self):
        for name, data in (("minified", b'{"version":4,"serial":1,"resources":[{"mode":"managed"}]}'),
                           ("crlf", REAL_STATE.replace("\n", "\r\n").encode())):
            with self.subTest(name):
                self.state.write_bytes(data)
                self.assert_passes()

    # ---- the marks of a moved state
    def test_renamed_workstation_copy_alone_is_refused(self):
        (self.dir / MOVED).write_text(REAL_STATE)
        (self.dir / NOTE).write_text("moved\n")
        self.assert_refused(f"sits next to {MOVED}")

    def test_a_copy_back_next_to_the_renamed_copy_is_refused(self):
        (self.dir / MOVED).write_text(REAL_STATE)
        self.state.write_text(REAL_STATE)
        self.assert_refused(f"sits next to {MOVED}")

    def test_a_rename_back_is_refused_by_the_note(self):
        # mv terraform.tfstate.moved-to-* terraform.tfstate leaves only the state and the note.
        self.state.write_text(REAL_STATE)
        (self.dir / NOTE).write_text("moved\n")
        self.assert_refused(f"sits next to {NOTE}")

    def test_no_argument_is_an_error(self):
        done = subprocess.run([BASH, str(GUARD)], capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode)


@unittest.skipUnless(BASH and os.name == "posix", "needs bash and symlinks")
class ParserTest(unittest.TestCase):
    """Each parser path on its own, with a PATH that holds only the named tools."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = self.dir / "mod" / "terraform.tfstate"
        self.state.parent.mkdir()

    def env_with(self, **tools):
        bindir = self.dir / ("bin-" + "-".join(sorted(tools)) if tools else "bin-none")
        bindir.mkdir()
        for name in ("cat", "basename"):
            os.symlink(shutil.which(name), bindir / name)
        for name, target in tools.items():
            os.symlink(target, bindir / name)
        return {"PATH": str(bindir)}

    def run_guard(self, env):
        return subprocess.run([BASH, str(GUARD), str(self.state.parent)], capture_output=True, text=True, env=env)

    def check_parser(self, env):
        self.state.write_text(REAL_STATE)
        done = self.run_guard(env)
        self.assertEqual((0, ""), (done.returncode, done.stderr))
        self.state.write_text('{\n  "resources": [\n}\n')
        done = self.run_guard(env)
        self.assertEqual(1, done.returncode)
        self.assertIn(NOT_A_STATE, done.stderr)

    def test_python_alone(self):
        python = shutil.which("python3") or shutil.which("python")
        if not python:
            self.skipTest("no python on PATH")
        self.check_parser(self.env_with(python3=python))

    def test_jq_alone(self):
        jq = shutil.which("jq")
        if not jq:
            self.skipTest("no jq here")
        self.check_parser(self.env_with(jq=jq))

    def test_no_parser_is_a_refusal(self):
        self.state.write_text(REAL_STATE)
        done = self.run_guard(self.env_with())
        self.assertEqual(1, done.returncode)
        self.assertIn("could not be checked: no JSON parser (jq, python3 or python) runs here", done.stderr)


class RecipeTest(unittest.TestCase):
    def recipes(self):
        """{name: [body lines, stripped]} for every recipe in the justfile, dependencies or not."""
        text = JUSTFILE.read_text(encoding="utf-8")
        return {m.group(1): [line.strip() for line in m.group(2).splitlines()]
                for m in re.finditer(r"^([A-Za-z0-9_-]+)(?: [^:\n]*)?:(?!=)[^\n]*\n((?:    .*\n)+)", text, re.M)}

    def test_each_dev_workers_tofu_recipe_runs_the_guard_first(self):
        # Script recipes: the guard is the first command, under `set -e`, so its refusal ends the script before tofu.
        recipes = self.recipes()
        for recipe in ("dev-workers-plan", "dev-workers-apply"):
            with self.subTest(recipe=recipe):
                body = recipes[recipe]
                self.assertEqual(["#!/usr/bin/env bash", "set -euo pipefail", DW_GUARD], body[:3])
                self.assertTrue(any(re.search(rf"\btofu -chdir={DW} ", line) for line in body[3:]))

    def test_no_recipe_runs_tofu_on_a_moved_module_unguarded(self):
        # A tripwire for recipes added later: infra/runners has no recipe today. Any recipe line that names
        # one of the modules and tofu, in whatever form (-chdir, cd ... &&), must come after that module's guard
        # line in the same recipe, and a script recipe (#!) must run the guard under `set -e`.
        bad = []
        for name, body in self.recipes().items():
            for module in GUARDED_MODULES:
                guard = f"bash scripts/require-tofu-state.sh {module}"
                at = body.index(guard) if guard in body else len(body)
                for line in body[:at]:
                    if module in line and re.search(r"\btofu\b", line) and "require-tofu-state.sh" not in line:
                        bad.append(f"{name}: {line}")
                if at < len(body) and body[0].startswith("#!") and not any(re.match(r"set -\w*e", b) for b in body[:at]):
                    bad.append(f"{name}: the guard runs without set -e")
        self.assertEqual([], bad)

    def test_there_is_no_whole_module_apply_recipe(self):
        # Every apply recipe of a guarded module takes a saved plan file, never a bare `apply`.
        for name, body in self.recipes().items():
            for line in body:
                for module in GUARDED_MODULES:
                    if re.search(rf"\btofu -chdir={module} apply\b", line):
                        with self.subTest(recipe=name):
                            self.assertRegex(line, rf'apply "\$name\.tfplan"$')

    def test_the_age_limit_is_stated_once(self):
        text = JUSTFILE.read_text(encoding="utf-8")
        self.assertEqual(1, len(re.findall(r'(?m)^tfplan_max_age_min := "30"$', text)))
        apply = self.recipes()["dev-workers-apply"]
        self.assertTrue(any("{{tfplan_max_age_min}} * 60" in line for line in apply), apply)

    def test_the_guarded_recipes_keep_their_just_list_summary(self):
        # `just --list` shows only the comment line directly above a recipe.
        text = JUSTFILE.read_text(encoding="utf-8")
        self.assertIn("# OpenTofu: plan/apply ONLY the dev-worker VMs (separate state from runners + Talos).\n"
                      'dev-workers-plan name="":\n', text)
        self.assertIn("# OpenTofu: apply ONE dev-worker VM's saved plan (`just dev-workers-plan <name>` first, and read it).\n"
                      "dev-workers-apply name:\n", text)

    def test_the_runbook_section_the_message_names_exists(self):
        self.assertRegex(RUNBOOK.read_text(encoding="utf-8"), r"(?m)^## State and known plan lines\b")


# Stands in for tofu in RecipeRunTest: logs each call, and emulates what the saved-plan flow touches: -chdir,
# `plan -out=<file>` (writes it), `show <file>` and `apply <file>` (both need it).
FAKE_TOFU = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TOFU_LOG"
dir=.
args=()
for a in "$@"; do
  case $a in -chdir=*) dir=${a#-chdir=} ;; *) args+=("$a") ;; esac
done
case ${args[0]:-} in
  plan)
    [ "${FAKE_PLAN_RC:-0}" = 0 ] || exit "$FAKE_PLAN_RC"
    for a in "${args[@]}"; do case $a in -out=*) echo saved > "$dir/${a#-out=}" ;; esac; done ;;
  show|apply)
    [ -f "$dir/${args[1]:-}" ] || { echo "fake tofu: no plan file" >&2; exit 1; }
    [ "${args[0]}" = show ] && exit 0
    # An interrupted apply: the recipe's shell gets the signal (as from a terminal), and this apply ends with it.
    [ -n "${FAKE_APPLY_SIGNAL:-}" ] && { kill -s "$FAKE_APPLY_SIGNAL" "$PPID"; exit 1; }
    exit "${FAKE_APPLY_RC:-0}" ;;
esac
"""


@unittest.skipUnless(BASH and shutil.which("just") and shutil.which("git") and os.name == "posix",
                     "needs just, git and a POSIX bash")
class RecipeRunTest(unittest.TestCase):
    """The two recipes, run by just on a copy of the justfile and the guard, with a program in tofu's place.

    The copy is a git checkout of its own (the repo's .gitignore, one commit), as the recipes read the commit and the
    working tree. git runs with no global or system config.
    """

    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work, True)
        (self.work / "scripts").mkdir()
        shutil.copy(JUSTFILE, self.work / "justfile")
        shutil.copy(GUARD, self.work / "scripts" / GUARD.name)
        shutil.copy(REPO_ROOT / ".gitignore", self.work / ".gitignore")
        self.module = self.work / DW
        self.module.mkdir(parents=True)
        (self.module / "terraform.tfstate").write_text(REAL_STATE)
        (self.module / "main.tf").write_text("# a module file\n")
        bindir = self.work / "bin"
        bindir.mkdir()
        (bindir / "tofu").write_text(FAKE_TOFU)
        (bindir / "tofu").chmod(0o755)
        self.log = self.work / "tofu.log"
        self.env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "TOFU_LOG": str(self.log),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        self.git("init", "-q")
        # The test's own files, not the checkout's.
        (self.work / ".git" / "info" / "exclude").write_text("/bin/\n/tofu.log\n")
        self.commit("the base")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.work), *args], capture_output=True, text=True, env=self.env,
                              check=True).stdout

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def just(self, *args, **env):
        self.log.write_text("")
        done = subprocess.run(["just", "--justfile", str(self.work / "justfile"), *args], capture_output=True,
                              text=True, env={**self.env, **env})
        return done, self.log.read_text().splitlines()

    def plan_file(self, name):
        return self.module / f"{name}.tfplan"

    def meta_file(self, name):
        return self.module / f"{name}.tfplan.meta"

    def meta(self, name):
        return dict(line.split("=", 1) for line in self.meta_file(name).read_text().splitlines())

    def set_meta(self, name, **values):
        meta = {**self.meta(name), **{k: str(v) for k, v in values.items()}}
        self.meta_file(name).write_text("".join(f"{k}={v}\n" for k, v in meta.items()))

    def age(self, name, minutes):
        self.set_meta(name, planned_at=int(time.time()) - minutes * 60)

    def assert_stale(self, name, why):
        done, calls = self.just("dev-workers-apply", name)
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertIn(f"dev-workers-apply: refusing the saved plan {DW}/{name}.tfplan: {why}", done.stderr)
        self.assertIn(f"Run 'just dev-workers-plan {name}' again, read it, then apply it.", done.stderr)
        self.assertEqual([], calls)
        self.assertTrue(self.plan_file(name).is_file())

    def test_plan_with_no_name_is_the_whole_module_and_saves_nothing(self):
        done, calls = self.just("dev-workers-plan")
        self.assertEqual((0, [f"-chdir={DW} plan"]), (done.returncode, calls), done.stderr)
        self.assertEqual([], list(self.module.glob("*.tfplan*")))

    def test_plan_with_a_name_targets_that_vm_saves_the_plan_and_shows_it(self):
        done, calls = self.just("dev-workers-plan", "dev-worker-1")
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual([f'-chdir={DW} plan -target=proxmox_virtual_environment_vm.dev_worker["dev-worker-1"] '
                          "-out=dev-worker-1.tfplan", f"-chdir={DW} show dev-worker-1.tfplan"], calls)
        self.assertTrue(self.plan_file("dev-worker-1").is_file())

    def test_the_plan_records_what_it_was_made_from(self):
        before = int(time.time())
        self.just("dev-workers-plan", "dev-worker-1")
        meta = self.meta("dev-worker-1")
        self.assertEqual(["commit", "clean", "tree", "planned_at", "plan_sha256"], list(meta))
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), meta["commit"])
        self.assertEqual("yes", meta["clean"])
        self.assertRegex(meta["tree"], r"^[0-9a-f]{64}$")
        self.assertLessEqual(before, int(meta["planned_at"]))
        self.assertLessEqual(int(meta["planned_at"]), int(time.time()))
        self.assertEqual(hashlib.sha256(self.plan_file("dev-worker-1").read_bytes()).hexdigest(), meta["plan_sha256"])
        # The plan and its meta are both out of git's view, so neither one makes the tree unclean.
        for path in (self.plan_file("dev-worker-1"), self.meta_file("dev-worker-1")):
            self.git("check-ignore", "-q", str(path.relative_to(self.work)))
        self.assertEqual("", self.git("status", "--porcelain=v1", "--untracked-files=all"))

    def test_apply_takes_only_the_saved_plan_and_removes_it(self):
        self.just("dev-workers-plan", "dev-operator")
        done, calls = self.just("dev-workers-apply", "dev-operator")
        self.assertEqual((0, [f"-chdir={DW} apply dev-operator.tfplan"]), (done.returncode, calls), done.stderr)
        self.assertFalse(self.plan_file("dev-operator").exists())
        self.assertFalse(self.meta_file("dev-operator").exists())
        done, calls = self.just("dev-workers-apply", "dev-operator")
        self.assertNotEqual(0, done.returncode)
        self.assertEqual([], calls)

    def test_apply_without_a_saved_plan_is_refused_before_tofu(self):
        done, calls = self.just("dev-workers-apply", "dev-worker-2")
        self.assertNotEqual(0, done.returncode)
        self.assertIn(f"no saved plan {DW}/dev-worker-2.tfplan: run 'just dev-workers-plan dev-worker-2'", done.stderr)
        self.assertEqual([], calls)

    def test_apply_refuses_a_plan_without_its_meta(self):
        self.just("dev-workers-plan", "dev-worker-2")
        self.meta_file("dev-worker-2").unlink()
        self.assert_stale("dev-worker-2", f"it has no {DW}/dev-worker-2.tfplan.meta")

    def test_apply_refuses_a_plan_the_meta_was_not_written_for(self):
        # A plan file saved by hand over the recipe's (another -out run) does not inherit its meta.
        self.just("dev-workers-plan", "dev-worker-2")
        self.plan_file("dev-worker-2").write_text("another plan\n")
        self.assert_stale("dev-worker-2", f"{DW}/dev-worker-2.tfplan.meta was written for another plan")

    def test_apply_refuses_a_plan_from_another_commit(self):
        self.just("dev-workers-plan", "dev-worker-2")
        planned = self.meta("dev-worker-2")["commit"]
        (self.module / "main.tf").write_text("# a module file, changed\n")
        self.commit("a change after the plan")
        head = self.git("rev-parse", "HEAD").strip()
        self.assert_stale("dev-worker-2", f"it was planned at commit {planned}, and the checkout is at {head} now")

    def test_apply_refuses_a_plan_past_the_age_limit(self):
        self.just("dev-workers-plan", "dev-worker-2")
        self.age("dev-worker-2", 31)
        self.assert_stale("dev-worker-2", "it is 31 minutes old, and the limit is 30")
        self.set_meta("dev-worker-2", planned_at=int(time.time()) + 600)
        self.assert_stale("dev-worker-2", "its plan time is in the future")
        self.set_meta("dev-worker-2", planned_at="")
        self.assert_stale("dev-worker-2", f"{DW}/dev-worker-2.tfplan.meta has no plan time")
        # Inside the limit it goes through.
        self.age("dev-worker-2", 29)
        done, calls = self.just("dev-workers-apply", "dev-worker-2")
        self.assertEqual((0, [f"-chdir={DW} apply dev-worker-2.tfplan"]), (done.returncode, calls), done.stderr)

    def test_apply_refuses_a_plan_once_the_working_tree_has_changed(self):
        changes = {
            "a tracked file edited": lambda: (self.module / "main.tf").write_text("# edited after the plan\n"),
            "a file added": lambda: (self.module / "extra.tf").write_text("# new\n"),
            "a tracked file removed": lambda: (self.module / "main.tf").unlink(),
        }
        for what, change in changes.items():
            with self.subTest(what):
                self.git("reset", "-q", "--hard")
                self.git("clean", "-q", "-f", "--", DW)
                self.just("dev-workers-plan", "dev-worker-2")
                change()
                self.assert_stale("dev-worker-2", "the working tree has changed since it was planned (it was clean then)")

    def test_a_plan_from_an_unclean_tree_needs_that_same_tree(self):
        # The undo edits the guest's entry in the checkout and plans from there: the same edit applies, a further
        # one does not.
        (self.module / "main.tf").write_text("# the undo's edit\n")
        self.just("dev-workers-plan", "dev-worker-2")
        self.assertEqual("no", self.meta("dev-worker-2")["clean"])
        (self.module / "main.tf").write_text("# the undo's edit, edited again\n")
        self.assert_stale("dev-worker-2", "the working tree has changed since it was planned (it was not clean then)")
        (self.module / "main.tf").write_text("# the undo's edit\n")
        done, calls = self.just("dev-workers-apply", "dev-worker-2")
        self.assertEqual((0, [f"-chdir={DW} apply dev-worker-2.tfplan"]), (done.returncode, calls), done.stderr)

    def test_a_failed_apply_removes_the_plan_so_a_retry_is_a_new_plan(self):
        # The runbook (VLAN move, step 7): after a failed or interrupted apply, never apply the old plan file again.
        self.just("dev-workers-plan", "dev-worker-3")
        done, calls = self.just("dev-workers-apply", "dev-worker-3", FAKE_APPLY_RC="1")
        self.assertNotEqual(0, done.returncode)
        self.assertEqual([f"-chdir={DW} apply dev-worker-3.tfplan"], calls)
        self.assertFalse(self.plan_file("dev-worker-3").exists())
        self.assertFalse(self.meta_file("dev-worker-3").exists())
        done, calls = self.just("dev-workers-apply", "dev-worker-3")
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertIn(f"no saved plan {DW}/dev-worker-3.tfplan: run 'just dev-workers-plan dev-worker-3'", done.stderr)
        self.assertEqual([], calls)

    def test_an_interrupted_apply_removes_the_plan_too(self):
        for signal in ("INT", "TERM", "HUP"):
            with self.subTest(signal=signal):
                self.just("dev-workers-plan", "dev-worker-3")
                done, calls = self.just("dev-workers-apply", "dev-worker-3", FAKE_APPLY_SIGNAL=signal)
                self.assertNotEqual(0, done.returncode)
                self.assertEqual([f"-chdir={DW} apply dev-worker-3.tfplan"], calls)
                self.assertFalse(self.plan_file("dev-worker-3").exists())
                self.assertFalse(self.meta_file("dev-worker-3").exists())

    def test_a_refused_plan_is_kept(self):
        # Only an apply that has started spends the plan: a stale one stays for the reader, and is refused again.
        self.just("dev-workers-plan", "dev-worker-3")
        self.age("dev-worker-3", 31)
        self.assert_stale("dev-worker-3", "it is 31 minutes old")
        self.assertTrue(self.meta_file("dev-worker-3").is_file())
        self.assert_stale("dev-worker-3", "it is 31 minutes old")

    def test_a_failed_plan_leaves_no_older_plan_behind(self):
        self.plan_file("dev-worker-4").write_text("older\n")
        self.meta_file("dev-worker-4").write_text("commit=older\n")
        done, calls = self.just("dev-workers-plan", "dev-worker-4", FAKE_PLAN_RC="1")
        self.assertNotEqual(0, done.returncode)
        self.assertEqual(1, len(calls), calls)  # the plan, and no show
        self.assertFalse(self.plan_file("dev-worker-4").exists())
        self.assertFalse(self.meta_file("dev-worker-4").exists())

    def test_no_name_or_a_bad_one_never_reaches_tofu(self):
        for args in (["dev-workers-apply"], ["dev-workers-apply", ""], ["dev-workers-apply", 'dev-worker-1"]'],
                     ["dev-workers-plan", "x; touch pwned"], ["dev-workers-apply", "ci-runner-2"]):
            with self.subTest(args=args):
                done, calls = self.just(*args)
                self.assertNotEqual(0, done.returncode)
                self.assertEqual([], calls)
        self.assertFalse((self.work / "pwned").exists())

    def test_the_guard_refuses_before_any_of_it(self):
        (self.module / "terraform.tfstate").unlink()
        self.plan_file("dev-worker-1").write_text("saved\n")
        for args in (["dev-workers-plan"], ["dev-workers-plan", "dev-worker-1"], ["dev-workers-apply", "dev-worker-1"]):
            with self.subTest(args=args):
                done, calls = self.just(*args)
                self.assertNotEqual(0, done.returncode)
                self.assertIn("require-tofu-state: refusing to run tofu", done.stderr)
                self.assertEqual([], calls)
        self.assertTrue(self.plan_file("dev-worker-1").is_file())


if __name__ == "__main__":
    unittest.main()
