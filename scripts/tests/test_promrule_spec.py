#!/usr/bin/env python3
"""The shared Prometheus-rule tooling: scripts/promrule-spec.py (the PrometheusRule spec extractor
scripts/rules-lint.sh hands to promtool) and scripts/rules-lint.sh itself, which CI runs over every
*-rules.yaml in kubernetes/apps/infrastructure/monitoring.

These tests lived in test_broker_refresh_intervals.py, which went with AgentForge on 2026-10-31
(plans/2026-10-31-retire-agentforge-plan.md). They were never AgentForge-specific: they guard every
rules file that remains, including the column-0-comment truncation regression. Moved verbatim.
Stdlib-only, but for the test that reads the folder's kustomization.yaml: that one takes PyYAML.

    python -m unittest discover -s scripts/tests -p "test_*.py"
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
MONITORING_DIR = REPO / "kubernetes/apps/infrastructure/monitoring"
RULES_LINT = REPO / "scripts/rules-lint.sh"
RULES_LINT_WORKFLOW = REPO / ".gitea/workflows/rules-lint.yaml"
SPEC_EXTRACTOR = REPO / "scripts/promrule-spec.py"


def _load_extractor():
    """scripts/promrule-spec.py, by path (hyphenated filename), lazily so each test fails alone."""
    spec = importlib.util.spec_from_file_location("promrule_spec", SPEC_EXTRACTOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PromruleSpecExtractorFailsClosed(unittest.TestCase):
    RULE = (
        "# leading comment\n"
        "apiVersion: monitoring.coreos.com/v1\n"
        "kind: PrometheusRule\n"
        "metadata:\n  name: x\n  namespace: monitoring\n"
        "spec:\n  groups:\n    - name: g\n      rules:\n        - alert: A\n          expr: up == 0\n"
    )

    def test_extracts_the_dedented_spec_of_a_single_prometheusrule(self) -> None:
        mod = _load_extractor()
        spec = mod.extract_spec(self.RULE, "fixture")
        self.assertTrue(spec.startswith("groups:\n"), spec)
        self.assertIn("\n    rules:\n      - alert: A\n        expr: up == 0\n", spec)

    def test_rejects_multi_document_other_kinds_and_a_missing_spec(self) -> None:
        mod = _load_extractor()
        cases = {
            "two documents": self.RULE + "---\n" + self.RULE,
            "not a PrometheusRule": self.RULE.replace("kind: PrometheusRule", "kind: ConfigMap"),
            "no spec": self.RULE.split("spec:\n")[0],
            "spec without groups": self.RULE.split("spec:\n")[0] + "spec:\n  rules: []\n",
        }
        for label, text in cases.items():
            with self.subTest(case=label), self.assertRaises(mod.SpecError):
                mod.extract_spec(text, label)

    # A column-0 comment INSIDE spec (this repo's rule files are comment-heavy) and a stray non-key
    # line at column 0. The first used to read as "next top-level key" and silently truncated the
    # extracted spec — promtool then blessed a file whose later rules it never saw. Comments must
    # be transparent; anything else at column 0 that is not a key is a SpecError, never a guess.
    COMMENTED = (
        "apiVersion: monitoring.coreos.com/v1\n"
        "kind: PrometheusRule\n"
        "metadata:\n  name: x\n  namespace: monitoring\n"
        "spec:\n  groups:\n    - name: g\n      rules:\n        - alert: A\n          expr: up == 0\n"
        "# a column-0 comment inside spec\n"
        "        - alert: B\n          expr: up == 1\n"
        "        # an indented one too\n"
        "        - record: c\n          expr: up\n"
    )

    def test_a_column_0_comment_inside_spec_does_not_truncate_the_rules(self) -> None:
        mod = _load_extractor()
        spec = mod.extract_spec(self.COMMENTED, "fixture")
        self.assertIn("- alert: B\n", spec)
        self.assertIn("- record: c\n", spec)
        self.assertEqual(mod.rule_count(spec), 3)
        self.assertEqual(mod.rule_count(self.COMMENTED), mod.rule_count(spec))

    def test_a_non_key_line_at_column_0_inside_spec_fails_closed(self) -> None:
        mod = _load_extractor()
        with self.assertRaises(mod.SpecError):
            mod.extract_spec(self.RULE + "- alert: stray\n  expr: up\n", "stray")

    def test_the_repo_rules_files_keep_every_rule_through_extraction(self) -> None:
        mod = _load_extractor()
        for path in sorted(MONITORING_DIR.glob("*-rules.yaml")):
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertEqual(mod.rule_count(mod.extract_spec(text, path.name)), mod.rule_count(text))

    def test_cli_writes_one_file_per_input_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = pathlib.Path(tmp) / "a-rules.yaml"
            src.write_text(self.RULE, encoding="utf-8")
            out = pathlib.Path(tmp) / "out"
            proc = subprocess.run(
                [sys.executable, str(SPEC_EXTRACTOR), "--out", str(out), str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((out / "a-rules.yaml").read_text(encoding="utf-8").startswith("groups:"))
            # The per-file and total rule counts rules-lint.sh reconciles against promtool's own
            # "N rules found" — a truncated extraction can no longer pass unnoticed.
            self.assertIn("(1 rules)", proc.stdout)
            self.assertIn("promrule-spec: 1 rules across 1 files", proc.stdout)
            bad = pathlib.Path(tmp) / "b-rules.yaml"
            bad.write_text("kind: ConfigMap\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SPEC_EXTRACTOR), "--out", str(out), str(src), str(bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, "a non-PrometheusRule input must fail closed")
            self.assertIn("b-rules.yaml", proc.stderr)


class RulesLintScriptRunsPromtoolOverEveryRulesFile(unittest.TestCase):
    def test_script_exists_and_is_shell_clean(self) -> None:
        self.assertTrue(RULES_LINT.is_file(), f"{RULES_LINT} missing")
        proc = subprocess.run(["bash", "-n", str(RULES_LINT)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_script_pins_promtool_by_digest_and_globs_the_rules_files(self) -> None:
        text = RULES_LINT.read_text(encoding="utf-8")
        self.assertRegex(text, r"quay\.io/prometheus/prometheus:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}")
        self.assertIn("check rules", text)
        self.assertIn("promrule-spec.py", text)
        self.assertIn("*-rules.yaml", text)
        self.assertIn("set -euo pipefail", text)
        # Comment lines are the script explaining its own idiom ("no `|| true`"); only code counts.
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        self.assertNotIn("|| true", code)
        # The extracted-vs-promtool rule count reconciliation (see PromruleSpecExtractorFailsClosed).
        self.assertIn("rules found", code)
        self.assertIn("rules across", code)

    def test_ci_runs_the_script_fail_closed_on_pr_and_main_push(self) -> None:
        """Until manifest-lint.sh (C-P0-05) is on main the gate has its own workflow, in the idiom
        of broker-inventory.yaml: one job, no needs/if/continue-on-error, a timeout, push to main + PR."""
        self.assertTrue(RULES_LINT_WORKFLOW.is_file(), f"{RULES_LINT_WORKFLOW} missing")
        text = RULES_LINT_WORKFLOW.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        self.assertIn("bash scripts/rules-lint.sh", code)
        self.assertIn("timeout-minutes:", code)
        assert_pr_and_main_push_triggers(self, code)
        self.assertEqual(len(re.findall(r"(?m)^  [A-Za-z0-9_-]+:\s*$", code.split("jobs:", 1)[1])), 1, "one job")
        for forbidden in ("needs:", "if:", "continue-on-error", "|| true", "matrix:"):
            self.assertNotIn(forbidden, code, forbidden)


class FluxAppliesTheFluxUnitRules(unittest.TestCase):
    def test_the_folders_list_has_the_rules_once_and_not_their_fixtures(self) -> None:
        """promtool reads the rule file itself, Flux only what this list names. Read as YAML, so a comment is no entry."""
        import yaml

        listed = yaml.safe_load((MONITORING_DIR / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertEqual(1, listed.count("flux-unit-rules.yaml"))
        self.assertNotIn("flux-unit-rules.test.yaml", listed)


def assert_pr_and_main_push_triggers(case: unittest.TestCase, code: str) -> None:
    """`push` is filtered to main, and `pull_request` has NO nested filter: the PR run is the only pre-merge signal
    since 2026-12-21, so a `branches:`/`paths:` under it would silently drop the check from some PRs."""
    # A filter may stand behind an empty line or a comment.
    code = "\n".join(ln for ln in code.splitlines() if ln.strip() and not ln.lstrip().startswith("#")) + "\n"
    case.assertRegex(code, r"(?m)^on:\n(?:  .*\n)*  push:\n    branches: \[main\]\n")
    case.assertRegex(code, r"(?m)^  pull_request:[ \t]*\n(?! {3})", "pull_request must have no nested filter")


class WorkflowTriggers(unittest.TestCase):
    """The three script workflows that dropped branch pushes on 2026-12-21 keep the same trigger shape."""

    def test_each_workflow_runs_on_every_pr_and_on_main_pushes(self) -> None:
        for name in ("script-tests.yaml", "manifests.yaml", "rules-lint.yaml"):
            with self.subTest(workflow=name):
                path = RULES_LINT_WORKFLOW.parent / name
                self.assertTrue(path.is_file(), f"{path} missing")
                assert_pr_and_main_push_triggers(self, path.read_text(encoding="utf-8"))

    def test_the_trigger_check_rejects_a_filtered_pull_request(self) -> None:
        for below in ("    branches: [main]\n", "\n    branches: [main]\n", "   branches: [main]\n",  # each is valid YAML
                      "  # a note\n    paths: [x]\n", "# a note\n\n    # another\n    paths: [x]\n"):
            bad = f"on:\n  push:\n    branches: [main]\n  pull_request:\n{below}\njobs:\n"
            with self.subTest(below=below), self.assertRaises(AssertionError):
                assert_pr_and_main_push_triggers(self, bad)
        for good in ("\n", "    # a note\n\n"):
            assert_pr_and_main_push_triggers(self, f"on:\n  push:\n    branches: [main]\n  pull_request:\n{good}permissions:\n")


class SuitesBesideManifests(unittest.TestCase):
    """Three suites that were steps of manifests.yaml run beside it since 2027-01-01, each a workflow of one job.

    The merge rule names manifests, rules-lint and script-tests; the pattern `* (pull_request)` holds every other check
    only when it reports, and waits for none that never does. So this test, which runs inside the named check
    script-tests, is what turns red when one of the three is removed, renamed, filtered, unparseable, or no longer runs
    its suite, or when manifests.yaml runs it a second time."""

    SUITES = {  # file: (workflow name, job name, every command the job runs, one line each)
        "s2s-phase4.yaml": ("s2s-phase4", "S2S Phase 4 probe logic (offline)", (
            "python3 -m unittest scripts.s2s.test_phase4_probes scripts.s2s.test_phase4_job scripts.s2s.test_flux_resume",)),
        "edge-runtime.yaml": ("edge-runtime", "Edge registry, Caddyfile and proxy runtime", (
            "python3 scripts/edge/render.py --check",
            "python3 -m unittest scripts.tests.test_edge_render scripts.tests.test_edge_gateway "
            "scripts.tests.test_estate_provision_matrix",
            "python3 scripts/tests/edge_runtime.py")),
        "workbricks-c1-provision.yaml": ("workbricks-c1-provision", "Workbricks c1 OpenBao provision", (
            "bash scripts/tests/test-workbricks-c1-provision.sh",)),
    }

    def test_each_suite_runs_on_every_pr_as_one_named_job(self) -> None:
        import yaml  # as test_script_tests_workflow.py; the runner has PyYAML

        manifests = (RULES_LINT_WORKFLOW.parent / "manifests.yaml").read_text(encoding="utf-8")
        for name, (workflow, job, commands) in self.SUITES.items():
            with self.subTest(workflow=name):
                path = RULES_LINT_WORKFLOW.parent / name
                self.assertTrue(path.is_file(), f"{path} missing")
                text = path.read_text(encoding="utf-8")
                assert_pr_and_main_push_triggers(self, text)
                doc = yaml.safe_load(text)
                self.assertEqual(doc["name"], workflow)
                (only,) = doc["jobs"].values()
                self.assertEqual(only["name"], job)
                self.assertNotIn("if", only)
                (step,) = [s for s in only["steps"] if "run" in s]
                self.assertNotIn("if", step)
                self.assertNotIn("continue-on-error", step)
                lines = [line.strip() for line in step["run"].splitlines()]
                for command in commands:  # each a command line of its own, not a comment or a word in one
                    self.assertIn(command, lines)
                    self.assertNotIn(command, manifests, "run once, beside manifests, not in it too")


if __name__ == "__main__":
    unittest.main()
