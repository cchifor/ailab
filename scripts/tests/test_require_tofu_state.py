"""Tests for scripts/require-tofu-state.sh and the justfile recipes that call it.

Since 2026-12-27 the dev-workers state lives on dev-worker-4, and the workstation copy is renamed. A plan from a
checkout without the state starts from nothing, and an apply would try to create every VM again. The guard must
refuse anything it cannot confirm is a state tofu wrote with resources (absent, empty, resource-less, minified,
a directory, unreadable) and a checkout that still holds a renamed-away copy. It must let a real state through
silently, and it must run before tofu in each recipe.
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

# Shaped like a tofu state with one resource: "resources": [ ends its line, the objects follow. A nested
# attribute named "resources" holding [] must not make it look empty.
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


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class GuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = self.dir / "terraform.tfstate"

    def run_guard(self, *args):
        return subprocess.run(["bash", str(GUARD), *(args or [str(self.dir)])], capture_output=True, text=True)

    def assert_refused(self, why):
        done = self.run_guard()
        self.assertEqual(1, done.returncode, done.stderr)
        self.assertIn(f"terraform.tfstate {why}", done.stderr)
        self.assertIn("dev-worker-4", done.stderr)
        self.assertIn("Never rename a terraform.tfstate.moved-to-* file back", done.stderr)
        self.assertIn('docs/runbooks/dev-workers.md, section "State and known plan lines"', done.stderr)
        self.assertEqual("", done.stdout)

    def test_absent_state_is_refused(self):
        self.assert_refused("is absent")

    def test_empty_state_is_refused(self):
        self.state.write_text("")
        self.assert_refused("is empty")

    def test_state_without_resources_is_refused(self):
        self.state.write_text('{\n  "version": 4,\n  "serial": 1,\n  "resources": [],\n  "check_results": null\n}\n')
        self.assert_refused("holds no resources")

    def test_minified_state_is_refused_because_it_cannot_be_confirmed(self):
        self.state.write_text('{"version":4,"serial":1,"resources":[{"mode":"managed"}]}')
        self.assert_refused("holds no resources")

    def test_a_directory_is_refused(self):
        self.state.mkdir()
        self.assert_refused("is not a regular file")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_state_is_refused(self):
        self.state.write_text(REAL_STATE)
        self.state.chmod(0)
        self.addCleanup(self.state.chmod, 0o600)
        self.assert_refused("is not readable")

    def test_renamed_workstation_copy_alone_is_refused(self):
        (self.dir / "terraform.tfstate.moved-to-dev-worker-4-20261227").write_text(REAL_STATE)
        self.assert_refused("has a renamed-away copy beside it (terraform.tfstate.moved-to-dev-worker-4-20261227)")

    def test_a_state_next_to_a_renamed_copy_is_refused(self):
        # The old copy renamed back, or a fresh copy dropped in without moving the old one out.
        (self.dir / "terraform.tfstate.moved-to-dev-worker-4-20261227").write_text(REAL_STATE)
        self.state.write_text(REAL_STATE)
        self.assert_refused("has a renamed-away copy beside it")

    def test_real_state_passes_silently(self):
        self.state.write_text(REAL_STATE)
        done = self.run_guard()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("", done.stdout + done.stderr)

    def test_real_state_with_crlf_line_ends_passes(self):
        self.state.write_bytes(REAL_STATE.replace("\n", "\r\n").encode())
        self.assertEqual(0, self.run_guard().returncode)

    def test_no_argument_is_an_error(self):
        done = subprocess.run(["bash", str(GUARD)], capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode)


class RecipeTest(unittest.TestCase):
    def recipes(self):
        """{name: [body lines, stripped]} for every recipe in the justfile."""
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
