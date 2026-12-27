"""Tests for scripts/require-tofu-state.sh and the justfile recipes that call it.

Since 2026-12-27 the dev-workers state lives on dev-worker-4, and the workstation copy is renamed. A plan from a
checkout without the state starts from nothing, and an apply would try to create every VM again. The guard must
refuse an absent, empty or resource-less state, let a real one through, and run before tofu in each recipe.
"""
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

# Shaped like a tofu state with one resource: "resources": [ ends its line, the objects follow.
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
      "instances": []
    }
  ],
  "check_results": null
}
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class GuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def run_guard(self):
        return subprocess.run(["bash", str(GUARD), str(self.dir)], capture_output=True, text=True)

    def assert_refused(self, why):
        done = self.run_guard()
        self.assertEqual(1, done.returncode, done.stderr)
        self.assertIn(f"terraform.tfstate {why}", done.stderr)
        self.assertIn("dev-worker-4", done.stderr)
        self.assertIn('docs/runbooks/dev-workers.md, section "State and known plan lines"', done.stderr)
        self.assertEqual("", done.stdout)

    def test_absent_state_is_refused(self):
        self.assert_refused("is absent")

    def test_empty_state_is_refused(self):
        (self.dir / "terraform.tfstate").write_text("")
        self.assert_refused("is empty")

    def test_state_without_resources_is_refused(self):
        (self.dir / "terraform.tfstate").write_text('{\n  "version": 4,\n  "serial": 1,\n  "resources": [],\n  "check_results": null\n}\n')
        self.assert_refused("holds no resources")

    def test_renamed_workstation_copy_does_not_count(self):
        # The 2026-12-27 move left the old file under another name, next to a note.
        (self.dir / "terraform.tfstate.moved-to-dev-worker-4-20261227").write_text(REAL_STATE)
        self.assert_refused("is absent")

    def test_real_state_passes_silently(self):
        (self.dir / "terraform.tfstate").write_text(REAL_STATE)
        done = self.run_guard()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("", done.stdout + done.stderr)

    def test_no_argument_is_an_error(self):
        done = subprocess.run(["bash", str(GUARD)], capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode)


class RecipeTest(unittest.TestCase):
    def body(self, recipe):
        text = JUSTFILE.read_text(encoding="utf-8")
        match = re.search(rf"^{re.escape(recipe)}:\n((?:    .*\n)+)", text, re.M)
        self.assertIsNotNone(match, recipe)
        return [line.strip() for line in match.group(1).splitlines()]

    def test_each_dev_workers_tofu_recipe_runs_the_guard_first(self):
        for recipe, verb in (("dev-workers-plan", "plan"), ("dev-workers-apply", "apply")):
            with self.subTest(recipe=recipe):
                self.assertEqual(
                    ["bash scripts/require-tofu-state.sh kubernetes/infra/dev-workers",
                     f"tofu -chdir=kubernetes/infra/dev-workers {verb}"],
                    self.body(recipe))

    def test_no_other_recipe_runs_tofu_on_the_moved_modules_unguarded(self):
        text = JUSTFILE.read_text(encoding="utf-8")
        for module in ("kubernetes/infra/dev-workers", "kubernetes/infra/runners"):
            for match in re.finditer(rf"^    .*tofu -chdir={re.escape(module)}\b.*$", text, re.M):
                before = text[:match.start()].rstrip("\n").splitlines()[-1].strip()
                self.assertEqual(f"bash scripts/require-tofu-state.sh {module}", before, match.group(0))

    def test_the_runbook_section_the_message_names_exists(self):
        self.assertRegex(RUNBOOK.read_text(encoding="utf-8"), r"(?m)^## State and known plan lines\b")


if __name__ == "__main__":
    unittest.main()
