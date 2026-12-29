"""Tests for scripts/require-tofu-state.sh and the justfile recipes that call it.

Since 2026-12-27 the dev-workers state lives on dev-worker-4, and the workstation copy is renamed, next to a
note. A plan from a checkout without the state starts from nothing, and an apply would try to create every VM
again. The guard must:
- refuse anything it cannot confirm is a JSON state with a non-empty top-level resources list: absent, empty,
  malformed, truncated, resource-less, a directory, unreadable, or no parser to check it with;
- refuse a checkout that still carries the mark of a moved state, after a copy back or a rename back;
- let a real state through silently, whichever parser it finds;
- run before tofu in each recipe.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD = REPO_ROOT / "scripts" / "require-tofu-state.sh"
JUSTFILE = REPO_ROOT / "justfile"
RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "dev-workers.md"
GUARDED_MODULES = ("kubernetes/infra/dev-workers", "kubernetes/infra/runners")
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
        recipes = self.recipes()
        for recipe, verb in (("dev-workers-plan", "plan"), ("dev-workers-apply", "apply")):
            with self.subTest(recipe=recipe):
                self.assertEqual(
                    ["bash scripts/require-tofu-state.sh kubernetes/infra/dev-workers",
                     f"tofu -chdir=kubernetes/infra/dev-workers {verb}"],
                    recipes[recipe])

    def test_no_recipe_runs_tofu_on_a_moved_module_unguarded(self):
        # A tripwire for recipes added later: infra/runners has no recipe today. Any recipe line that names
        # one of the modules and tofu, in whatever form (-chdir, cd ... &&), must follow the guard line.
        bad = []
        for name, body in self.recipes().items():
            for i, line in enumerate(body):
                for module in GUARDED_MODULES:
                    if module in line and re.search(r"\btofu\b", line) and "require-tofu-state.sh" not in line:
                        if i == 0 or body[i - 1] != f"bash scripts/require-tofu-state.sh {module}":
                            bad.append(f"{name}: {line}")
        self.assertEqual([], bad)

    def test_the_guarded_recipes_keep_their_just_list_summary(self):
        # `just --list` shows only the comment line directly above a recipe.
        text = JUSTFILE.read_text(encoding="utf-8")
        self.assertIn("# OpenTofu: plan/apply ONLY the dev-worker VMs (separate state from runners + Talos).\n"
                      "dev-workers-plan:\n", text)

    def test_the_runbook_section_the_message_names_exists(self):
        self.assertRegex(RUNBOOK.read_text(encoding="utf-8"), r"(?m)^## State and known plan lines\b")


if __name__ == "__main__":
    unittest.main()
