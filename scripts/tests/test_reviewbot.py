"""Unit tests for ansible/roles/pr_reviewer/files/reviewbot.py.

WHY THESE EXIST: reviewbot's failure handling is a state machine (retry vs quarantine,
per-class attempt budgets, a shared wall-clock budget across two subprocesses, enqueue
dedupe/coalescing) and `py_compile` proves none of it. The 2026-09-04 incident was caused by
a *policy* value being wrong, not by a syntax error: the claude persona's 300 s deadline was
shorter than its real run-time distribution, every timeout burned the whole budget of a
single-threaded worker, and `enqueue()` would have re-queued a quarantined head forever
because 'quarantined' was missing from one SQL tuple. Every test below pins one of those.

Stdlib `unittest` only, no pytest: .gitea/workflows/broker-inventory.yaml runs
`python -m unittest discover -s scripts/tests` and the runner has no pytest.

reviewbot.py reads its config at IMPORT time (`CFG = json.load(open(sys.argv[1] ...))`), so
each test loads a fresh module object against a throwaway config + sqlite file.
"""
import base64
import copy
import importlib
import importlib.util
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time as real_time
import unittest
import urllib.error
from unittest import mock

# The REAL subprocess.run, bound before any test runs (#1513). Dozens of tests here assign
# `self.m.subprocess.run = <fake>` on the process-wide module and do not restore it; tearDownModule
# puts this back so test modules that run after this one in the same `unittest discover` process
# get a real subprocess instead of this module's canned CLI output.
_SUBPROCESS_RUN_AT_IMPORT = subprocess.run

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "ansible" / "roles" / "pr_reviewer" / "files" / "reviewbot.py"

BASE_CFG = {
    "persona": "test",
    "listen": "127.0.0.1",
    "port": 18477,
    "gitea_url": "https://git.invalid",
    "repos": ["o/r"],
    "ignore_authors": [],
    "llm_cmd": ["/bin/true"],
    "llm_kind": "claude",
    "llm_model": "m",
    "llm_fallback_model": "fb",
    "llm_sudo_user": "",
    "automerge": False,
    "merge_personas": ["test"],
    "merge_authors": [],
    "pin_authors": [],
    "llm_timeout_s": 900,
    "llm_fallback_min_s": 60,
    "llm_effort": "medium",
    "max_diff_bytes": 400000,
    "max_raw_bytes": 10485760,
    "exclude_globs": [],
    "doc_globs": [],
    "max_comments": 15,
    "max_attempts": 5,
    "max_timeout_attempts": 2,
    "reconcile_s": 300,
}


def pid(kind):
    """The neutral marker id for a persona kind, pinned here independently of reviewbot.persona_id."""
    return "r-" + hashlib.sha256(kind.encode()).hexdigest()[:8]


def _review_page(path, reviews, size=50):
    """Gitea counts and pages raw rows before filtering out private drafts."""
    page = int(path.rsplit("page=", 1)[1])
    rows = reviews[(page - 1) * size:page * size]
    visible = [rv for rv in rows if rv.get("state") != "PENDING"]
    return visible, {"X-Total-Count": str(len(reviews))}


def load(tmp, required_checks=False, **overrides):
    """Import reviewbot.py as a fresh module bound to a throwaway config.

    After a green combined state the merge gate reads the base branch's rule and every status page
    (unmet_required_checks). The other merge tests' fakes model neither, so they run with that gate
    off; RequiredChecksTest loads it with required_checks=True."""
    d = pathlib.Path(tmp)
    (d / "pat").write_text("token\n", encoding="utf-8")
    (d / "hook").write_text("secret\n", encoding="utf-8")
    cfg = dict(BASE_CFG, **overrides)
    cfg.update({
        "pat_file": str(d / "pat"),
        "webhook_secret_file": str(d / "hook"),
        "posting_disable_flag": str(d / "posting-disabled"),
        "inhibit_flag": str(d / "inhibit"),
        "state_db": str(d / "state.sqlite"),
        "textfile": str(d / "reviewbot.prom"),
    })
    cfg_path = d / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    saved = sys.argv
    sys.argv = ["reviewbot.py", str(cfg_path)]
    try:
        spec = importlib.util.spec_from_file_location("reviewbot_under_test", SRC)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.argv = saved
    if not required_checks:
        mod.unmet_required_checks = lambda repo, head, base: []
    return mod


class ErrorTextTest(unittest.TestCase):
    """llm_error_text runs on the failure path; it must never raise, and must prefer the
    channel that actually carries the reason. ailab#482 recorded a harmless startup warning
    from stderr as the cause of a failed review because stdout was discarded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_prefers_stdout_envelope_over_stderr_warning(self):
        out = json.dumps({"subtype": "error_max_turns", "is_error": True})
        txt = self.m.llm_error_text(1, out, 'Permission deny rule "LS" matches no known tool')
        self.assertIn("error_max_turns", txt)
        self.assertIn("llm exit 1", txt)

    def test_malformed_stdout_does_not_raise(self):
        for bad in ('{"truncated": ', "", "not json at all", "[1,2,3]", "null", '{"result": null}'):
            with self.subTest(bad=bad):
                txt = self.m.llm_error_text(2, bad, "stderr tail")
                self.assertIsInstance(txt, str)
                self.assertIn("llm exit 2", txt)

    def test_non_string_fields_are_tolerated(self):
        txt = self.m.llm_error_text(1, json.dumps({"result": {"nested": "object"}}), "")
        self.assertIsInstance(txt, str)

    def test_exit_code_is_always_preserved(self):
        self.assertIn("llm exit 137", self.m.llm_error_text(137, "", ""))


class FailurePolicyTest(unittest.TestCase):
    """The retry/quarantine budgets. Deadline failures are capped lower than fast ones and
    counted SEPARATELY -- mixing them mis-quarantines a job that hit one transient error."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.timeout = self.m.subprocess.TimeoutExpired(cmd=["claude"], timeout=900)
        self.fast = RuntimeError("llm exit 1: transient")

    def test_two_timeouts_quarantine(self):
        state, attempts, timeouts, _ = self.m.next_failure_state(self.timeout, 0, 0)
        self.assertEqual(("retry", 1, 1), (state, attempts, timeouts))
        state, attempts, timeouts, note = self.m.next_failure_state(self.timeout, attempts, timeouts)
        self.assertEqual("quarantined", state)
        self.assertIn("2 timed-out attempts", note)

    def test_fast_error_then_timeout_does_not_quarantine(self):
        """The mis-quarantine this design exists to avoid: one fast transient failure must not
        consume the expensive-failure allowance."""
        state, attempts, timeouts, _ = self.m.next_failure_state(self.fast, 0, 0)
        self.assertEqual(("retry", 1, 0), (state, attempts, timeouts))
        state, attempts, timeouts, _ = self.m.next_failure_state(self.timeout, attempts, timeouts)
        self.assertEqual("retry", state, "one fast error + one timeout must still get a retry")
        self.assertEqual(1, timeouts)

    def test_fast_errors_still_use_the_total_ceiling(self):
        attempts = timeouts = 0
        states = []
        for _ in range(5):
            state, attempts, timeouts, _ = self.m.next_failure_state(self.fast, attempts, timeouts)
            states.append(state)
        self.assertEqual(["retry"] * 4 + ["quarantined"], states)
        self.assertEqual(0, timeouts)

    def test_upstream_busy_waits_longer_each_time_and_never_burns_an_attempt(self):
        """A backend overload (UpstreamBusy) is charged to its own counter: the ordinary and
        deadline budgets stay intact, the wait grows (2, 4, 8, 16, 32, then 60 min), and only
        max_busy_retries (10: about six hours) in a row quarantine."""
        e = self.m.UpstreamBusy("router stream error upstream: codex: upstream reported a "
                                "failed response (server_is_overloaded) [route gpt-6-astra]")
        states, waits, busy = [], [], 0
        for _ in range(10):
            state, busy, wait, note = self.m.next_busy_state(e, busy)
            states.append(state)
            waits.append(wait)
        self.assertEqual(["retry"] * 10, states)
        self.assertEqual([120, 240, 480, 960, 1920, 3600, 3600, 3600, 3600, 3600], waits)
        self.assertTrue(note.startswith("upstream busy, retrying in 60 min (no attempt consumed)"), note)
        state, busy, wait, note = self.m.next_busy_state(e, busy)
        self.assertEqual(("quarantined", 11, 0.0), (state, busy, wait))
        self.assertTrue(note.startswith("upstream busy for 11 retries"), note)

    def test_timeout_note_is_readable(self):
        """A TimeoutExpired stringifies to the whole argv list; the journal was full of them."""
        self.assertEqual("llm deadline exceeded after 900s", self.m.fail_note(self.timeout))


class SharedBudgetTest(unittest.TestCase):
    """llm_timeout_s is the budget for the WHOLE run_llm operation. It used to be applied per
    subprocess, so a near-timeout primary plus a full fallback could spend 2x -- 30 minutes of
    a single-threaded worker at the new 900 s value, and 150 min across the 5 attempts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.calls = []

        class Clock:
            now = 1000.0
            def monotonic(self):
                return Clock.now
            def time(self):
                return real_time.time()
            def sleep(self, _n):
                pass
            def strftime(self, *a):
                return real_time.strftime(*a)

        self.clock = Clock()
        self.m.time = self.clock

    def _fake_run(self, elapsed, rc, stdout):
        """Replace subprocess.run, recording the timeout each call was given AND enforcing
        it. A fake that ignores its own timeout would let the budget assertions pass
        vacuously -- the whole point is that the deadline is real."""
        def run(args, **kw):
            timeout = kw.get("timeout")
            self.calls.append({"args": args, "timeout": timeout})
            type(self.clock).now += elapsed
            if timeout is not None and elapsed > timeout:
                raise self.m.subprocess.TimeoutExpired(cmd=args, timeout=timeout)
            return self.m.subprocess.CompletedProcess(args, rc, stdout, "")
        return run

    def _ok_stdout(self):
        return json.dumps({"result": json.dumps({"summary": "s", "findings": []}),
                           "usage": {"output_tokens": 1234}})

    def test_primary_gets_the_full_budget(self):
        self.m.subprocess.run = self._fake_run(10, 0, self._ok_stdout())
        self.m.run_llm("t", "d", "diff")
        self.assertAlmostEqual(900, self.calls[0]["timeout"], delta=1)

    def test_fallback_only_gets_what_is_left(self):
        self.m.subprocess.run = self._fake_run(300, 1, "{}")
        with self.assertRaises(RuntimeError):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(2, len(self.calls), "fallback should have run")
        self.assertAlmostEqual(600, self.calls[1]["timeout"], delta=2,
                               msg="fallback must inherit the REMAINING budget, not a fresh one")

    def test_a_rescued_primary_failure_is_still_counted(self):
        """THE 4-DAY BLIND SPOT: a primary failure the fallback RESCUES raises nothing and
        increments no failure counter, because the review succeeded. reviewer-1 served 463
        reviews that way after its `claude-fable-5` quota went on 2026-09-06 - correct output
        the whole time, and no series anywhere said the pinned model had stopped being used."""
        self.m.subprocess.run = self._fake_run(10, 0, self._ok_stdout())
        self.m.run_llm("t", "d", "diff")
        self.assertEqual({}, {k: v for k, v in _meta(self.m).items()
                              if k in ("llm_primary_failed_total", "llm_fallback_used_total")},
                         "a healthy primary must not touch either counter")

        # Primary fails fast, fallback succeeds -> the review is fine, the counters still fire.
        calls = []

        def run(args, **kw):
            calls.append(args)
            type(self.clock).now += 10
            if len(calls) == 1:
                return self.m.subprocess.CompletedProcess(args, 1, "quota gone", "")
            return self.m.subprocess.CompletedProcess(args, 0, self._ok_stdout(), "")
        self.m.subprocess.run = run
        self.m.run_llm("t", "d", "diff")
        meta = _meta(self.m)
        self.assertEqual("1.0", meta["llm_primary_failed_total"])
        self.assertEqual("1.0", meta["llm_fallback_used_total"])
        self.assertNotIn("llm_failures_total", meta,
                         "the review SUCCEEDED - it must not be billed as a failed review")

    def test_a_primary_failure_counts_even_when_the_fallback_is_skipped(self):
        """Otherwise the counter measures the net rather than the thing it is catching."""
        self.m.subprocess.run = self._fake_run(880, 1, "{}")
        with self.assertRaises(self.m.ExpensiveFailure):
            self.m.run_llm("t", "d", "diff")
        meta = _meta(self.m)
        self.assertEqual("1.0", meta["llm_primary_failed_total"])
        self.assertNotIn("llm_fallback_used_total", meta,
                         "the fallback never ran; it must not be counted as used")

    def test_fallback_skipped_when_budget_is_nearly_spent(self):
        self.m.subprocess.run = self._fake_run(880, 1, "{}")
        with self.assertRaises(self.m.ExpensiveFailure):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(1, len(self.calls),
                         "only 20s left (< llm_fallback_min_s=60): fallback must be skipped")

    def test_a_costly_nonzero_exit_is_classified_as_a_budget_failure(self):
        """THE REGRESSION THIS EXISTS FOR: a primary that burns 880 of its 900s and then exits
        nonzero is not a cheap error. Classified as one it would get max_attempts (5) further
        tries -- 75 minutes of the single-threaded worker for one PR."""
        self.m.subprocess.run = self._fake_run(880, 1, "{}")
        with self.assertRaises(self.m.ExpensiveFailure) as ctx:
            self.m.run_llm("t", "d", "diff")
        self.assertTrue(self.m.is_budget_failure(ctx.exception))

    def test_a_long_run_that_fails_on_MALFORMED_OUTPUT_is_also_expensive(self):
        """The round-2 blocker: cost was classified only at the nonzero-exit site, so a run
        that burned the budget and then failed on unparseable output was billed cheap and got
        five more full-length retries (~75 min for one PR)."""
        self.m.subprocess.run = self._fake_run(880, 0, json.dumps({"result": "no json here"}))
        with self.assertRaises(self.m.ExpensiveFailure):
            self.m.run_llm("t", "d", "diff")

    def test_a_long_run_that_fails_on_MISSING_FIELDS_is_also_expensive(self):
        body = json.dumps({"result": json.dumps({"nope": 1})})
        self.m.subprocess.run = self._fake_run(880, 0, body)
        with self.assertRaises(self.m.ExpensiveFailure):
            self.m.run_llm("t", "d", "diff")

    def test_a_quick_malformed_output_stays_cheap(self):
        self.m.subprocess.run = self._fake_run(5, 0, json.dumps({"result": "no json here"}))
        with self.assertRaises(RuntimeError) as ctx:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIsInstance(ctx.exception, self.m.ExpensiveFailure)

    def test_a_cheap_nonzero_exit_stays_a_fast_failure(self):
        self.m.subprocess.run = self._fake_run(5, 1, "{}")
        with self.assertRaises(RuntimeError) as ctx:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIsInstance(ctx.exception, self.m.ExpensiveFailure)
        self.assertFalse(self.m.is_budget_failure(ctx.exception))

    def test_an_already_expired_budget_does_not_launch_a_run(self):
        """`max(1.0, remaining)` used to start a fresh subprocess after the budget was gone."""
        self.m.subprocess.run = self._fake_run(0, 0, self._ok_stdout())
        type(self.clock).now += 10000  # setup itself blew the deadline
        original = self.m.time.monotonic

        class Expired:
            now = type(self.clock).now
            def monotonic(self_inner):
                type(self.clock).now += 10000
                return type(self.clock).now
            def time(self_inner):
                return real_time.time()
            def sleep(self_inner, _n):
                pass
            def strftime(self_inner, *a):
                return real_time.strftime(*a)

        self.m.time = Expired()
        with self.assertRaises(self.m.subprocess.TimeoutExpired):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual([], self.calls)
        self.m.time = self.clock
        self.assertTrue(callable(original))

    def test_a_non_mapping_usage_field_cannot_raise(self):
        """A truthy non-dict `usage` used to raise AttributeError out of the success path."""
        bad = json.dumps({"result": json.dumps({"summary": "s", "findings": []}),
                          "usage": "not-a-mapping"})
        self.m.subprocess.run = self._fake_run(10, 0, bad)
        out = self.m.run_llm("t", "d", "diff")
        self.assertEqual([], out["findings"])

    def test_telemetry_failure_cannot_mask_the_real_exception(self):
        """record_gauge runs in `finally`; if it raised, it would replace the in-flight
        TimeoutExpired with a database error and the worker would then bill the attempt to the
        wrong budget. Breaks the DATABASE rather than stubbing record_gauge out -- the
        swallowing is inside record_gauge, so replacing it would remove the thing under test."""
        self.m.CFG["state_db"] = "/nonexistent-dir/state.sqlite"
        self.m.subprocess.run = self._fake_run(1000, 0, self._ok_stdout())
        with self.assertRaises(self.m.subprocess.TimeoutExpired):
            self.m.run_llm("t", "d", "diff")

    def test_output_token_and_duration_telemetry_recorded(self):
        self.m.subprocess.run = self._fake_run(42, 0, self._ok_stdout())
        self.m.run_llm("t", "d", "diff")
        c = sqlite3.connect(self.m.CFG["state_db"])
        meta = dict(c.execute("SELECT k,v FROM meta"))
        c.close()
        self.assertEqual(1234.0, float(meta["llm_output_tokens"]))
        self.assertEqual(42.0, float(meta["llm_seconds"]))
        self.assertEqual(42.0, float(meta["llm_seconds_max"]))


class QueueStateTest(unittest.TestCase):
    """enqueue() dedupe/coalescing and the quarantine lifecycle."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.A = "a" * 40
        self.B = "b" * 40

    def _rows(self):
        c = sqlite3.connect(self.m.CFG["state_db"])
        rows = list(c.execute("SELECT head_sha,state FROM jobs ORDER BY id"))
        c.close()
        return rows

    def _set_state(self, sha, state):
        c = sqlite3.connect(self.m.CFG["state_db"])
        c.execute("UPDATE jobs SET state=?, updated=? WHERE head_sha=?",
                  (state, real_time.time(), sha))
        c.commit()
        c.close()

    def test_quarantined_head_is_not_re_enqueued(self):
        """The infinite loop: 'quarantined' was missing from the dedupe tuple, so the
        reconciler re-queued a hopeless head every 300 s forever."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self._set_state(self.A, "quarantined")
        self.m.enqueue("o/r", 1, self.A, "reconcile")
        self.assertEqual([(self.A, "quarantined")], self._rows())

    def test_new_head_retires_a_quarantined_row(self):
        """Without this the give-up is permanent: a push would not clear the row, so the
        gauge and its alert would stay up forever."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self._set_state(self.A, "quarantined")
        self.m.enqueue("o/r", 1, self.B, "head-moved")
        self.assertEqual([(self.A, "superseded"), (self.B, "queued")], self._rows())

    def test_requeue_restores_a_quarantined_job(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self._set_state(self.A, "quarantined")
        self.assertEqual(0, self.m.requeue("o/r", 1))
        self.assertEqual([(self.A, "queued")], self._rows())

    def test_requeue_reports_when_there_is_nothing_to_do(self):
        self.assertEqual(1, self.m.requeue("o/r", 99))

    def test_requeue_clears_both_attempt_counters(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = sqlite3.connect(self.m.CFG["state_db"])
        c.execute("UPDATE jobs SET state='quarantined', attempts=5, timeout_attempts=2")
        c.commit()
        c.close()
        self.m.requeue("o/r", 1)
        c = sqlite3.connect(self.m.CFG["state_db"])
        self.assertEqual((0, 0), c.execute(
            "SELECT attempts,timeout_attempts FROM jobs").fetchone())
        c.close()

    def test_still_coalesces_queued_heads(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.enqueue("o/r", 1, self.B, "head-moved")
        self.assertEqual([(self.A, "superseded"), (self.B, "queued")], self._rows())


class WorkerIterationTest(unittest.TestCase):
    """worker_once() round-trips through the database, which is where the interesting
    behaviour actually lives: which failures burn the deadline budget, that the counters
    survive into a later attempt, and that a completed head clears a stale quarantine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.A = "a" * 40
        self.B = "b" * 40

    def _job(self):
        c = self.m.db()
        row = c.execute("SELECT state,attempts,timeout_attempts,note FROM jobs "
                        "ORDER BY id DESC LIMIT 1").fetchone()
        c.close()
        return row

    def test_idle_worker_returns_none(self):
        self.assertIsNone(self.m.worker_once())

    def test_chunk_progress_requeues_immediately_without_spending_retry_budget(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: ("progress", None, "snapshot part persisted")
        self.assertIsNotNone(self.m.worker_once())
        state, attempts, timeouts, note = self._job()
        self.assertEqual("queued", state)
        self.assertEqual((0, 0), (attempts, timeouts))
        self.assertEqual("snapshot part persisted", note)
        c = self.m.db()
        self.assertEqual(0, c.execute("SELECT next_at FROM jobs").fetchone()[0])
        c.close()

    def test_chunk_handshake_wait_requeues_on_fixed_poll_without_retry_budget(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: ("waiting", None, "awaiting peer")
        before = real_time.time()
        self.assertIsNotNone(self.m.worker_once())
        state, attempts, timeouts, note = self._job()
        self.assertEqual(("queued", 0, 0, "awaiting peer"),
                         (state, attempts, timeouts, note))
        c = self.m.db()
        next_at = c.execute("SELECT next_at FROM jobs").fetchone()[0]
        c.close()
        self.assertGreaterEqual(next_at, before + 59)

    def test_a_deadline_failure_persists_the_timeout_counter(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: (_ for _ in ()).throw(
            self.m.subprocess.TimeoutExpired(cmd=["claude"], timeout=900))
        self.assertIsNotNone(self.m.worker_once())
        state, attempts, timeouts, _ = self._job()
        self.assertEqual(("retry", 1, 1), (state, attempts, timeouts))

    def test_two_deadline_failures_quarantine_through_the_database(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: (_ for _ in ()).throw(
            self.m.subprocess.TimeoutExpired(cmd=["claude"], timeout=900))
        self.m.worker_once()
        c = self.m.db()
        c.execute("UPDATE jobs SET next_at=0")   # skip the retry backoff
        c.commit()
        c.close()
        self.m.worker_once()
        state, _attempts, timeouts, note = self._job()
        self.assertEqual("quarantined", state)
        self.assertEqual(2, timeouts)
        self.assertIn("2 timed-out attempts", note)

    def test_an_expensive_nonzero_exit_counts_against_the_deadline_budget(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: (_ for _ in ()).throw(
            self.m.ExpensiveFailure("llm exit 1 [after 880s]"))
        self.m.worker_once()
        _state, _attempts, timeouts, _note = self._job()
        self.assertEqual(1, timeouts, "a near-deadline nonzero exit is not a cheap failure")

    def test_timeout_counter_survives_a_later_success(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: (_ for _ in ()).throw(
            self.m.subprocess.TimeoutExpired(cmd=["claude"], timeout=900))
        self.m.worker_once()
        c = self.m.db()
        c.execute("UPDATE jobs SET next_at=0")
        c.commit()
        c.close()
        self.m.review_job = lambda *a: ("done", 7, "1 inline / 0 demoted / clean")
        self.m.worker_once()
        state, _attempts, timeouts, _note = self._job()
        self.assertEqual("done", state)
        self.assertEqual(1, timeouts, "the counter must not be silently reset by a success")

    def test_an_upstream_overload_waits_without_spending_an_attempt(self):
        """The round trip of UpstreamBusy through the database: no ordinary or deadline attempt
        moves, the busy counter does, and next_at waits its own growing interval."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.review_job = lambda *a: (_ for _ in ()).throw(
            self.m.UpstreamBusy("router stream error upstream: codex: upstream reported a "
                                "failed response (server_is_overloaded) [route gpt-6-astra]"))
        before = real_time.time()
        self.assertIsNotNone(self.m.worker_once())
        state, attempts, timeouts, note = self._job()
        self.assertEqual(("retry", 0, 0), (state, attempts, timeouts))
        self.assertTrue(note.startswith("upstream busy, retrying in 2 min (no attempt consumed)"), note)
        c = self.m.db()
        busy, next_at = c.execute("SELECT busy_attempts, next_at FROM jobs").fetchone()
        c.execute("UPDATE jobs SET next_at=0")
        c.commit()
        c.close()
        self.assertEqual(1, busy)
        self.assertGreaterEqual(next_at, before + 119)
        self.m.worker_once()
        c = self.m.db()
        busy, next_at = c.execute("SELECT busy_attempts, next_at FROM jobs").fetchone()
        c.close()
        self.assertEqual(2, busy, "the second refusal in a row is counted")
        self.assertGreaterEqual(next_at, before + 239, "and waited twice as long")
        state, attempts, timeouts, _ = self._job()
        self.assertEqual(("retry", 0, 0), (state, attempts, timeouts))
        # "In a row" is literal: an ordinary failure resets the busy counter (and bills itself).
        c = self.m.db()
        c.execute("UPDATE jobs SET next_at=0")
        c.commit()
        c.close()
        self.m.review_job = lambda *a: (_ for _ in ()).throw(RuntimeError("llm exit 1: transient"))
        self.m.worker_once()
        c = self.m.db()
        busy = c.execute("SELECT busy_attempts FROM jobs").fetchone()[0]
        c.close()
        state, attempts, timeouts, _ = self._job()
        self.assertEqual((0, "retry", 1, 0), (busy, state, attempts, timeouts))

    def test_a_completed_head_retires_a_quarantine_left_on_an_older_head(self):
        """The enqueue race: head B is queued while head A is still RUNNING, so A is not
        retired by enqueue and its later give-up would keep the alert up for 24h about a PR
        that B reviewed perfectly well."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined' WHERE head_sha=?", (self.A,))
        c.commit()
        c.close()
        self.m.enqueue("o/r", 1, self.B, "head-moved")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined' WHERE head_sha=?", (self.A,))  # A lost the race
        c.commit()
        c.close()
        self.m.review_job = lambda *a: ("done", 7, "clean")
        self.m.worker_once()
        c = self.m.db()
        rows = dict(c.execute("SELECT head_sha,state FROM jobs"))
        c.close()
        self.assertEqual("superseded", rows[self.A])
        self.assertEqual("done", rows[self.B])

    def test_dedupe_path_also_retires_an_older_head_quarantine(self):
        old = real_time.time() - 3600
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',1,?,'quarantined',?,?)", (self.A, old, old))
        c.commit()
        c.close()
        self.m.enqueue("o/r", 1, self.B, "webhook")     # newer head
        self.m.enqueue("o/r", 1, self.B, "reconcile")   # dedupe hit
        c = self.m.db()
        rows = dict(c.execute("SELECT head_sha,state FROM jobs"))
        c.close()
        self.assertEqual("superseded", rows[self.A])

    def test_a_delayed_webhook_for_a_stale_head_cannot_clear_a_live_quarantine(self):
        """enqueue() also runs for a LATE webhook carrying an old head. If that retired the
        CURRENT head's quarantine, the reconciler would re-run it with fresh counters."""
        self.m.enqueue("o/r", 1, self.A, "webhook")             # old head, reviewed
        c = self.m.db()
        c.execute("UPDATE jobs SET state='done' WHERE head_sha=?", (self.A,))
        c.commit()
        c.close()
        self.m.enqueue("o/r", 1, self.B, "head-moved")          # current head
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined' WHERE head_sha=?", (self.B,))
        c.commit()
        c.close()
        self.m.enqueue("o/r", 1, self.A, "webhook")             # the DELAYED delivery
        c = self.m.db()
        rows = dict(c.execute("SELECT head_sha,state FROM jobs"))
        c.close()
        self.assertEqual("quarantined", rows[self.B],
                         "a stale head must not retire the current head's quarantine")

    def test_a_delayed_webhook_for_a_SUPERSEDED_head_cannot_clear_a_live_quarantine(self):
        """The hole both reviewers found on ailab#486, and the one my first test MISSED.

        The earlier version of this scenario gave the old head a 'done' row, which IS in the
        dedupe SELECT, so the delayed delivery took the dedupe path and was safely ignored.
        A head whose own row is 'SUPERSEDED' is not in that SELECT: it falls through to the
        INSERT path, whose coalesce UPDATE then clears the CURRENT head's live quarantine and
        re-enqueues the stale head with fresh counters - including, before the ambiguous-POST
        carve-out, one the operator had not cleared."""
        self.m.enqueue("o/r", 1, self.A, "webhook")          # head A
        self.m.enqueue("o/r", 1, self.B, "head-moved")       # A -> superseded, B queued
        c = self.m.db()
        self.assertEqual("superseded",
                         c.execute("SELECT state FROM jobs WHERE head_sha=?", (self.A,)).fetchone()[0])
        c.execute("UPDATE jobs SET state='quarantined' WHERE head_sha=?", (self.B,))
        c.commit()
        c.close()

        self.m.enqueue("o/r", 1, self.A, "webhook")          # the DELAYED delivery

        c = self.m.db()
        rows = dict(c.execute("SELECT head_sha,state FROM jobs WHERE state<>'superseded'"))
        c.close()
        self.assertEqual("quarantined", rows.get(self.B),
                         "a stale head reached the coalesce path and cleared the live quarantine")

    def test_an_ambiguous_post_quarantine_is_never_auto_retired(self):
        """Only an operator (with --force) decides that one: auto-clearing it would let the
        reconciler re-run a review that may already have landed."""
        old = real_time.time() - 3600
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,note) "
                  "VALUES('o/r',1,?,'quarantined',?,?,'ambiguous POST: timed out')",
                  (self.A, old, old))
        c.commit()
        c.close()
        self.m.enqueue("o/r", 1, self.B, "head-moved")   # new head: retires ordinary ones
        self.m.review_job = lambda *a: ("done", 7, "clean")
        self.m.worker_once()                            # completion: retires ordinary ones
        c = self.m.db()
        rows = dict(c.execute("SELECT head_sha,state FROM jobs"))
        c.close()
        self.assertEqual("quarantined", rows[self.A])


class QuarantineSweepTest(unittest.TestCase):
    """A quarantine on a closed/merged PR is not actionable and must not hold the alert up for
    its full 24h window; a transient API error must NOT silently clear one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.A = "a" * 40
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined'")
        c.commit()
        c.close()

    def _state(self):
        c = self.m.db()
        st = c.execute("SELECT state FROM jobs").fetchone()[0]
        c.close()
        return st

    def test_closed_pr_quarantine_is_retired(self):
        self.m.api = lambda *a, **k: {"state": "closed"}
        self.m.retire_closed_quarantines()
        self.assertEqual("superseded", self._state())

    def test_open_pr_quarantine_is_kept(self):
        self.m.api = lambda *a, **k: {"state": "open"}
        self.m.retire_closed_quarantines()
        self.assertEqual("quarantined", self._state())

    def test_an_unexpected_payload_is_not_treated_as_closed(self):
        """`state != "open"` would read `{}`, an error object or a schema change as proof the
        PR is closed and silently clear a live quarantine."""
        self.m.api = lambda *a, **k: {}
        self.m.retire_closed_quarantines()
        self.assertEqual("quarantined", self._state())

    def test_sweep_does_not_clear_an_ambiguous_post(self):
        c = self.m.db()
        c.execute("UPDATE jobs SET note='ambiguous POST: read timed out'")
        c.commit()
        c.close()
        self.m.api = lambda *a, **k: {"state": "closed"}
        self.m.retire_closed_quarantines()
        self.assertEqual("quarantined", self._state())

    def test_api_error_leaves_the_row_alone(self):
        """Staying noisy is the safe failure: clearing on error would hide a real strand."""
        def boom(*_a, **_k):
            raise OSError("connection reset by peer")
        self.m.api = boom
        self.m.retire_closed_quarantines()
        self.assertEqual("quarantined", self._state())


class ConcurrencyTest(unittest.TestCase):
    """Four threads share one plain (non-reentrant) db_lock and one sqlite file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_ticker_and_worker_do_not_deadlock_or_corrupt(self):
        """write_metrics() swallows its own exceptions, so "no exception escaped" is not
        evidence it worked: the file and the counters are asserted afterwards, and
        integrity_check proves the interleaved writes did not corrupt the database.
        review_job is stubbed so this exercises the worker transition rather than DNS."""
        errors = []
        self.m.review_job = lambda *a: ("done", 1, "clean")
        start = threading.Barrier(2)                    # force real overlap

        def spin_metrics():
            try:
                start.wait(timeout=30)
                for _ in range(40):
                    self.m.write_metrics()
            except Exception as e:                      # noqa: BLE001 - reported below
                errors.append(e)

        def spin_jobs():
            try:
                start.wait(timeout=30)
                for i in range(40):
                    self.m.enqueue("o/r", i, f"{i:040x}", "webhook")
                    self.m.bump_meta("llm_timeouts_total")
                    self.m.worker_once()
            except Exception as e:                      # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=spin_metrics), threading.Thread(target=spin_jobs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertFalse([t for t in threads if t.is_alive()], "deadlock: thread still running")
        self.assertEqual([], errors)

        text = pathlib.Path(self.m.CFG["textfile"]).read_text(encoding="utf-8")
        self.assertIn("reviewbot_heartbeat_timestamp_seconds", text)
        self.assertIn("reviewbot_llm_timeouts_total", text)
        c = self.m.db()
        self.assertEqual("ok", c.execute("PRAGMA integrity_check").fetchone()[0])
        self.assertEqual(40, c.execute("SELECT COUNT(*) FROM jobs WHERE state='done'").fetchone()[0])
        self.assertEqual(40.0, float(
            c.execute("SELECT v FROM meta WHERE k='llm_timeouts_total'").fetchone()[0]))
        c.close()

    def test_telemetry_never_propagates(self):
        """bump_meta runs inside the worker's exception handler; a raise there would escape
        the handler and kill the only worker thread."""
        self.m.CFG["state_db"] = "/nonexistent-dir/state.sqlite"
        self.m.bump_meta("llm_timeouts_total")      # must not raise
        self.m.record_gauge("llm_seconds", 1.0)     # must not raise


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.A = "a" * 40
        self._argv = sys.argv

    def tearDown(self):
        sys.argv = self._argv

    def _main(self, *args):
        sys.argv = ["reviewbot.py", "cfg"] + list(args)
        return self.m.main()

    def test_unknown_option_does_not_start_the_daemon(self):
        self.assertEqual(2, self._main("--oops"))

    def test_wrong_arity_is_rejected(self):
        self.assertEqual(2, self._main("--requeue", "o/r"))

    def test_non_integer_pr_is_rejected_without_a_traceback(self):
        self.assertEqual(2, self._main("--requeue", "o/r", "not-a-number"))

    def test_requeue_with_no_match_returns_1(self):
        self.assertEqual(1, self._main("--requeue", "o/r", "42"))

    def test_requeue_refuses_an_ambiguous_post_without_force(self):
        """A retry is cheap but NOT idempotent: Gitea may commit the original POST after the
        requeued worker's marker check and before its own, double-posting the review."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined', note='ambiguous POST: timed out'")
        c.commit()
        c.close()
        self.assertEqual(2, self._main("--requeue", "o/r", "1"))
        c = self.m.db()
        self.assertEqual("quarantined", c.execute("SELECT state FROM jobs").fetchone()[0])
        c.close()

    def test_force_overrides_the_ambiguous_post_refusal(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined', note='ambiguous POST: timed out'")
        c.commit()
        c.close()
        self.assertEqual(0, self._main("--requeue", "o/r", "1", "--force"))
        c = self.m.db()
        self.assertEqual("queued", c.execute("SELECT state FROM jobs").fetchone()[0])
        c.close()

    def test_exhausted_quarantine_requeues_without_force(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        c = self.m.db()
        c.execute("UPDATE jobs SET state='quarantined', "
                  "note='deadline exhausted after 2 timed-out attempts'")
        c.commit()
        c.close()
        self.assertEqual(0, self._main("--requeue", "o/r", "1"))


class StaleHeadTest(unittest.TestCase):
    """Residual found by both personas on ailab#486: the enqueue cutoff stopped a stale head
    SUPERSEDING newer rows, but it was still re-inserted as a fresh job, and the completion
    retirement matched ANY other head while its comment promised earlier-only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.A = "a" * 40
        self.B = "b" * 40

    def _rows(self):
        c = self.m.db()
        rows = list(c.execute("SELECT head_sha,state FROM jobs ORDER BY id"))
        c.close()
        return rows

    def test_a_late_webhook_does_not_resurrect_a_superseded_head(self):
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.enqueue("o/r", 1, self.B, "head-moved")      # A -> superseded
        before = self._rows()
        self.m.enqueue("o/r", 1, self.A, "pull_request")    # the late delivery
        self.assertEqual(before, self._rows(), "a stale head must not be re-inserted")

    def test_the_reconciler_may_still_resurrect_it(self):
        """A force-push back to an earlier SHA makes that head current again. The reconciler
        read it from the API, so it is authoritative and must NOT be ignored - otherwise the
        PR is silently stranded with no verdict."""
        self.m.enqueue("o/r", 1, self.A, "webhook")
        self.m.enqueue("o/r", 1, self.B, "head-moved")
        self.m.enqueue("o/r", 1, self.A, "reconcile")
        self.assertIn((self.A, "queued"), self._rows())

    def test_completion_retires_only_EARLIER_quarantines(self):
        """The comment said EARLIER; the SQL said any-other-head. A job for a stale head that
        reached done could therefore clear the CURRENT head's live quarantine."""
        old = real_time.time() - 3600
        c = self.m.db()
        # A is the OLD head being processed; B is the CURRENT head, quarantined.
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,next_at) "
                  "VALUES('o/r',1,?,'queued',?,?,0)", (self.A, old, old))
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',1,?,'quarantined',?,?)",
                  (self.B, real_time.time(), real_time.time()))
        c.commit()
        c.close()
        self.m.review_job = lambda *a: ("done", 7, "clean")
        self.m.worker_once()                                # processes A (older created)
        c = self.m.db()
        state = c.execute("SELECT state FROM jobs WHERE head_sha=?", (self.B,)).fetchone()[0]
        c.close()
        self.assertEqual("quarantined", state,
                         "a stale head completing must not clear the current head's quarantine")


# The verbatim text the claude CLI returned on 2026-09-06, which quarantined 8 PRs.
REAL_LIMIT_TEXT = ("llm exit 1: subtype=success result=You've hit your session limit \u00b7 "
                   "resets 4:20pm (UTC) [stderr: empty]")


# Every limit message this estate has actually produced, verbatim from the journal, with the
# action each one REQUIRES. They are not interchangeable: the account-scoped ones must park,
# the model-scoped ones must fall back. Table-driven precisely because the previous code had a
# single regex and therefore a single answer for all of them. Both CLIs are in here: the
# predicate is shared, so a wording either persona can produce belongs in the same table.
LIMIT_MESSAGES = [
    # (label, error text, expect_park)
    ("weekly/account",
     "llm exit 1: subtype=success result=You've hit your weekly limit \u00b7 "
     "resets 2am (UTC) [stderr: empty]", True),
    ("session/account",
     "llm exit 1: subtype=success result=You've hit your session limit \u00b7 "
     "resets 4:20pm (UTC) [stderr: empty]", True),
    ("Fable 5/model (2026-09-06 wording)",
     "llm exit 1: subtype=success result=You've reached your Fable 5 limit. Run "
     "/usage-credits to continue or switch models with /model. [stderr: empty]", False),
    # Found live on 2026-09-10 while repointing reviewer-1 at an account with quota. Same
    # meaning, different sentence - and it did NOT match a pattern written for the first one
    # hours earlier, which is why MODEL_LIMIT_RE is anchored on the two words they share.
    ("Fable 5/model (2026-09-10 wording)",
     "llm exit 1: subtype=success result=You're out of usage credits. Run /usage-credits "
     "to keep using Fable 5 or /model to switch models. [stderr: empty]", False),
    # The codex persona's wording (2026-09-15). ACCOUNT-scoped: the login is out of window,
    # and there is no other model to move to - `gpt-6` is rejected outright for a ChatGPT
    # account, so a fallback here would only be a second refusal. Note it carries the word
    # `credits` WITHOUT the CLI's `/usage-credits` remedy, which is exactly the near-miss
    # MODEL_LIMIT_RE's two-token anchor was written to survive.
    ("codex usage window/account",
     "codex produced no output (exit 1): ERROR: You've hit your usage limit. Visit "
     "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at "
     "Sep 21st, 2026 9:38 AM.", True),
]


class LimitScopeTest(unittest.TestCase):
    """Park or fall back is decided by the SCOPE of the limit, never by the word "limit".

    THE INCIDENT (2026-09-10, ailab#633): reviewer-1's account hit `You've hit your weekly
    limit \u00b7 resets 2am (UTC)`. RATE_LIMIT_RE matched only session/usage/rate, so instead
    of parking, _run_llm() took the fallback branch and ran `opus` on the SAME exhausted
    account - 45 times, zero parks, and jobs quarantined at attempt 5 against a limit 13 hours
    from resetting.

    THE TRAP IN FIXING IT: the obvious repair - match any "...limit" - is worse than the bug.
    `You've reached your Fable 5 limit ... switch models with /model` is MODEL-scoped, was seen
    463 times over 4 days from 2026-09-06, and the fallback rescued every single review. Parking
    on it would convert a non-incident into an outage. Hence MODEL_LIMIT_RE, checked first, and
    anchored on the CLI's own remedy ("switch models with /model") rather than on "reached your
    ... limit" - which would also match "reached your weekly limit" and reintroduce the bug."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_each_real_message_selects_the_right_action(self):
        for label, text, expect_park in LIMIT_MESSAGES:
            with self.subTest(label=label):
                model = bool(self.m.MODEL_LIMIT_RE.search(text))
                account = bool(self.m.RATE_LIMIT_RE.search(text))
                # This is the exact predicate _run_llm() uses.
                parks = (not model) and account
                self.assertEqual(expect_park, parks,
                                 "%s: model=%s account=%s" % (label, model, account))

    def test_model_scope_wins_over_account_scope(self):
        """Precedence, pinned on its own: if a message ever matched BOTH, falling back is the
        recoverable choice and parking is not."""
        # Must carry BOTH remedy tokens, or it is not the CLI's remedy at all - that is
        # what the tightening in ailab#634 established, and a weaker example here would
        # assert the precedence against a message that no longer matches MODEL_LIMIT_RE.
        both = ("You've reached your weekly limit. Run /usage-credits to continue "
                "or switch models with /model.")
        self.assertTrue(self.m.MODEL_LIMIT_RE.search(both))
        self.assertTrue(self.m.RATE_LIMIT_RE.search(both))
        self.assertFalse((not self.m.MODEL_LIMIT_RE.search(both))
                         and bool(self.m.RATE_LIMIT_RE.search(both)))

    def test_review_prose_cannot_SUPPRESS_a_real_park(self):
        """reviewer-claude on ailab#634, and the mirror of the test below.

        MODEL_LIMIT_RE is searched against llm_error_text(), whose detail includes the
        envelope's `result` - i.e. MODEL-AUTHORED text. Since the predicate is `not MODEL and
        RATE`, a spurious MODEL match suppresses a park that should happen, which is how this
        incident started. A genuine account-limit message that merely happens to carry the
        words `switch models` - a review of THIS file would - must still park."""
        text = ("llm exit 1: subtype=success result=You've hit your weekly limit \u00b7 resets "
                "2am (UTC). The reviewer suggested we switch models for the next run. "
                "[stderr: empty]")
        self.assertTrue(self.m.RATE_LIMIT_RE.search(text))
        self.assertIsNone(self.m.MODEL_LIMIT_RE.search(text),
                          "bare 'switch models' prose must not read as the CLI's remedy")
        self.assertTrue((not self.m.MODEL_LIMIT_RE.search(text))
                        and bool(self.m.RATE_LIMIT_RE.search(text)),
                        "a real account limit must still park")

    def test_the_remedy_needs_both_tokens_in_either_order(self):
        """Both observed phrasings carry `/usage-credits` AND `switch models`, in opposite
        orders - so neither order may be hard-coded, and neither token alone may qualify."""
        for text in (LIMIT_MESSAGES[2][1], LIMIT_MESSAGES[3][1]):
            with self.subTest(text=text[:52]):
                self.assertIsNotNone(self.m.MODEL_LIMIT_RE.search(text))
        for half in ("Run /usage-credits to continue.", "you could switch models instead"):
            with self.subTest(half=half):
                self.assertIsNone(self.m.MODEL_LIMIT_RE.search(half),
                                  "one token alone is not the CLI's remedy")

    def test_ordinary_review_prose_does_not_park_the_persona(self):
        """A park stops the SEAT, and with one seat that is the whole persona - every repo, not
        one PR - so a false
        positive is expensive. These are the near-misses the word boundaries exist for."""
        for text in ("This PR adds a rate limiter; the daily limitation is documented.",
                     "raise the concurrency limits for the weekly digest job",
                     "delimit the field with a comma"):
            with self.subTest(text=text[:34]):
                self.assertFalse(
                    (not self.m.MODEL_LIMIT_RE.search(text))
                    and bool(self.m.RATE_LIMIT_RE.search(text)),
                    "would have parked the whole persona on: %s" % text)

    def test_a_bare_hour_reset_is_parsed_not_discarded(self):
        """`resets 2am (UTC)` carries a real reset time. RESET_RE used to require HH:MM, so it
        parsed nothing and park() fell back to DEFAULT_PARK_S - a 15-minute retry loop against
        a limit 13 hours out."""
        at = self.m.parse_reset("You've hit your weekly limit \u00b7 resets 2am (UTC)")
        self.assertIsNotNone(at, "a whole-hour reset must still parse")
        self.assertEqual((2, 0), real_time.gmtime(at)[3:5])
        self.assertGreater(at, real_time.time())

    def test_optional_minutes_did_not_break_the_HH_MM_form(self):
        for text, hhmm in (("resets 4:20pm (UTC)", (16, 20)),
                           ("resets 11:20am (UTC)", (11, 20)),
                           ("resets 12:30am (UTC)", (0, 30)),
                           ("resets 9am (UTC)", (9, 0)),
                           ("resets 12pm (UTC)", (12, 0)),
                           ("resets 12am (UTC)", (0, 0))):
            with self.subTest(text=text):
                self.assertEqual(hhmm, real_time.gmtime(self.m.parse_reset(text))[3:5])

    def test_a_bare_hour_reset_does_not_raise(self):
        """int(None) on the now-optional minutes group would surface as an ordinary failure and
        defeat the park on exactly the messages RESET_RE was widened to read."""
        for text in ("resets 2am (UTC)", "resets 2 (UTC)", "resets 23 (UTC)"):
            with self.subTest(text=text):
                self.m.parse_reset(text)  # must not raise

    def test_a_parked_persona_still_never_consumes_an_attempt(self):
        """The property the whole park exists for, re-asserted for the weekly wording."""
        text = LIMIT_MESSAGES[0][1]
        e = self.m.RateLimited(text, self.m.parse_reset(text))
        state, attempts, timeouts, note = self.m.next_failure_state(e, 4, 1)
        self.assertEqual(("retry", 4, 1), (state, attempts, timeouts))


# Verbatim stderr from reviewer-2, on every attempt of every job between 2026-09-14 21:47 and
# 2026-09-15 06:33. codex writes its refusal to STDERR and exits 1 having written no output
# file, so it arrives at the "codex produced no output" raise rather than through any envelope
# the claude branch knows how to read.
CODEX_LIMIT_STDERR = ("ERROR: You've hit your usage limit. Visit "
                      "https://chatgpt.com/codex/settings/usage to purchase more credits or "
                      "try again at Sep 21st, 2026 9:38 AM.\n")


class CodexLimitParkTest(unittest.TestCase):
    """The park is the CLAUDE branch's, and the codex branch never had it (2026-09-15).

    THE INCIDENT: reviewer-2's codex login ran out of usage window at 2026-09-14 21:47. The
    claude branch would have parked the persona and left every job's attempt budget alone; the
    codex branch raised a plain RuntimeError, so each job spent all 5 attempts against the same
    wall and quarantined. 11 jobs quarantined, 10 PRs sat blocked on `codex=no review` for ~9 h,
    and because quarantine is deliberately sticky the reconciler never retried them - they
    needed `--requeue` by hand, against a window that had in fact reopened by 06:33.

    That is the SAME failure the claude branch was fixed for on 2026-09-06 (8 PRs, empty queue,
    the reviewer looking idle and healthy throughout). One persona having the fix is the whole
    bug: the automerge lane needs EVERY persona clean, so a codex quarantine storm stops the
    lane just as dead as a claude one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Reproduce the legacy single-pin Codex CLI incident. Today's router seat has a ladder.
        self.m = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra",
                      llm_fallback_model="", llm_timeout_s=600, llm_sudo_user="")
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        # The fakes below rebind the STDLIB's subprocess.run (the module under test imports the
        # real module), so every later test that spawns a real child got this class's codex
        # stderr back until this restore existed (found by the codex probe's end-to-end test).
        self.addCleanup(setattr, self.m.subprocess, "run", _REAL_RUN)

    def _fake_run(self, stderr, elapsed=0.0):
        """codex exits 1 and writes no --output-last-message file, which is what makes the
        output empty. Nothing about that path is stubbed: the test drives the real one."""
        def run(args, **kw):
            if elapsed:
                type(self.clock).now += elapsed
            return self.m.subprocess.CompletedProcess(args, 1, "", stderr)
        return run

    def _freeze_clock(self):
        class Clock:
            now = 1000.0

            def monotonic(self):
                return Clock.now

            def time(self):
                return real_time.time()

            def sleep(self, _n):
                pass

            def strftime(self, *a):
                return real_time.strftime(*a)

        self.clock = Clock()
        self.m.time = self.clock

    def test_a_spent_codex_window_parks_instead_of_failing_the_job(self):
        self.m.subprocess.run = self._fake_run(CODEX_LIMIT_STDERR)
        with self.assertRaises(self.m.RateLimited):
            self.m.run_llm("t", "d", "diff")

    def test_the_park_leaves_the_attempt_budget_untouched(self):
        """The property that decides quarantine-or-not, asserted through the real policy
        function rather than by re-reading the raise site."""
        self.m.subprocess.run = self._fake_run(CODEX_LIMIT_STDERR)
        state = attempts = timeouts = None
        try:
            self.m.run_llm("t", "d", "diff")
        except self.m.RateLimited as e:
            state, attempts, timeouts, _note = self.m.next_failure_state(e, 4, 1)
        self.assertEqual(("retry", 4, 1), (state, attempts, timeouts),
                         "attempt 5 against a spent window is what quarantined 11 jobs")

    def test_an_ordinary_empty_output_is_still_an_ordinary_failure(self):
        """The park must stay narrow. An empty output with no limit in it is a real failure and
        MUST keep burning attempts - otherwise a broken CLI parks the persona forever."""
        self.m.subprocess.run = self._fake_run("ERROR: stream disconnected before completion")
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIsInstance(cm.exception, self.m.RateLimited)
        state, attempts, _t, _n = self.m.next_failure_state(cm.exception, 4, 0)
        self.assertEqual(("quarantined", 5), (state, attempts))

    def test_a_slow_refusal_is_a_park_and_not_a_deadline_failure(self):
        """run_llm re-bills any failure past a third of the budget as an ExpensiveFailure, which
        the worker charges to the DEADLINE cap (2, not 5) - and an ExpensiveFailure is not a
        RateLimited, so the park would be silently dropped for exactly the slow refusals. codex
        can stream for minutes before the window cuts it off, so this is not hypothetical."""
        self._freeze_clock()
        self.m.subprocess.run = self._fake_run(CODEX_LIMIT_STDERR, elapsed=400.0)
        with self.assertRaises(self.m.RateLimited):
            self.m.run_llm("t", "d", "diff")

    def test_trailing_stderr_cannot_push_the_refusal_out_of_the_park_decision(self):
        """reviewer-claude, round 1 of ailab#729. The journal line keeps only the last 300
        chars of stderr, and for one commit that truncated string was what the park was
        decided on - so a refusal followed by any trailing output would have missed the
        match and quarantined, which is the exact storm this class exists to prevent. The
        decision reads the whole stream; only the message is trimmed."""
        noise = "\n".join("codex: reconnecting to stream (attempt %d)" % i for i in range(1, 12))
        self.assertGreater(len(noise), 300, "the trailing noise must overflow the window")
        self.m.subprocess.run = self._fake_run(CODEX_LIMIT_STDERR + noise)
        with self.assertRaises(self.m.RateLimited) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIn("usage limit", str(cm.exception),
                         "the reported message is still the (truncated) tail")

    def test_the_weekly_date_in_the_message_is_deliberately_not_parsed(self):
        """codex names a WEEKLY reset ("try again at Sep 21st, 2026 9:38 AM") while the thing
        that actually reopens is the rolling window - on 2026-09-15 the very PRs that failed all
        morning reviewed clean at 06:33, six days before the date in the message. RESET_RE does
        not read that format, so the park falls to DEFAULT_PARK_S and re-probes every 15
        minutes, which is the behaviour we want. Pinned so that "improving" parse_reset to read
        it would have to argue with this test first."""
        self.assertIsNone(self.m.parse_reset(CODEX_LIMIT_STDERR))
        at = self.m.park(self.m.parse_reset(CODEX_LIMIT_STDERR))
        self.assertLessEqual(at - real_time.time(), self.m.DEFAULT_PARK_S + 1)


class RateLimitTest(unittest.TestCase):
    """A subscription rate limit is an ACCOUNT condition, not a PR failure.

    2026-09-06: every queued PR burned its 5 attempts against the same account-wide wall and
    quarantined, leaving 8 PRs permanently unreviewed behind an EMPTY QUEUE — the reviewer
    looked idle and healthy while nothing was being reviewed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)

    def test_the_real_error_text_is_recognised(self):
        self.assertTrue(self.m.RATE_LIMIT_RE.search(REAL_LIMIT_TEXT))

    def test_reset_time_is_parsed_from_the_error(self):
        at = self.m.parse_reset(REAL_LIMIT_TEXT)
        self.assertIsNotNone(at)
        self.assertGreater(at, real_time.time())
        self.assertEqual((16, 20), real_time.gmtime(at)[3:5])

    def test_am_pm_and_midnight_edges(self):
        for text, hh in (("resets 11:20am (UTC)", 11), ("resets 12:30am (UTC)", 0),
                         ("resets 12:30pm (UTC)", 12), ("resets 4:20pm (UTC)", 16)):
            with self.subTest(text=text):
                self.assertEqual(hh, real_time.gmtime(self.m.parse_reset(text))[3])

    def test_an_unparsable_reset_is_not_fatal(self):
        self.assertIsNone(self.m.parse_reset("you have hit your session limit, try later"))

    def test_a_far_future_reset_cannot_wedge_the_worker(self):
        """A misparse must not park the persona for a week."""
        at = self.m.park(real_time.time() + 90 * 86400)
        self.assertLessEqual(at - real_time.time(), self.m.MAX_PARK_S + 1)

    def test_no_reset_time_still_parks_for_the_default(self):
        at = self.m.park(None)
        self.assertGreater(at - real_time.time(), 60)

    def test_it_never_consumes_an_attempt(self):
        """THE fix. Attempts must be unchanged, so no number of rate-limit windows can
        exhaust a PR's retry budget and quarantine it."""
        e = self.m.RateLimited(REAL_LIMIT_TEXT, real_time.time() + 600)
        state, attempts, timeouts, note = self.m.next_failure_state(e, 4, 1)
        self.assertEqual(("retry", 4, 1), (state, attempts, timeouts))
        self.assertIn("no attempt consumed", note)

    def test_it_never_quarantines_even_at_the_attempt_ceiling(self):
        e = self.m.RateLimited(REAL_LIMIT_TEXT, None)
        for attempts in (0, 4, 5, 99):
            with self.subTest(attempts=attempts):
                self.assertEqual("retry", self.m.next_failure_state(e, attempts, 0)[0])

    def test_it_is_not_billed_to_the_deadline_budget(self):
        e = self.m.RateLimited(REAL_LIMIT_TEXT, None)
        self.assertFalse(self.m.is_budget_failure(e))

    def test_the_worker_defers_the_job_to_the_reset_and_keeps_the_queue(self):
        head = "a" * 40
        self.m.enqueue("o/r", 1, head, "webhook")
        reset = real_time.time() + 1200

        def boom(*a, **k):
            raise self.m.RateLimited(REAL_LIMIT_TEXT, reset)
        self.m.review_job = boom
        self.m.worker_once()

        c = self.m.db()
        state, attempts, next_at = c.execute(
            "SELECT state, attempts, next_at FROM jobs WHERE head_sha=?", (head,)).fetchone()
        c.close()
        self.assertEqual("retry", state)
        self.assertEqual(0, attempts, "the PR must not pay for the subscription")
        self.assertAlmostEqual(reset, next_at, delta=60,
                               msg="deferred to the reset, not an exponential backoff")
        self.assertGreater(self.m.RATE_LIMITED_UNTIL, real_time.time())

    def test_the_whole_worker_parks_rather_than_walking_the_queue_into_the_wall(self):
        """8 PRs quarantined because each one discovered the same wall separately."""
        for i in range(3):
            self.m.enqueue("o/r", i + 10, f"{i:040x}", "webhook")
        calls = []

        def boom(jid, repo, pr, head):
            calls.append(pr)
            raise self.m.RateLimited(REAL_LIMIT_TEXT, real_time.time() + 900)
        self.m.review_job = boom
        for _ in range(3):
            self.m.worker_once()
        self.assertEqual(1, len(calls), "only the first job may hit the wall")

    def test_recovery_after_the_reset(self):
        self.m.RATE_LIMITED_UNTIL = real_time.time() - 1
        self.m.enqueue("o/r", 20, "b" * 40, "webhook")
        self.m.review_job = lambda *a: ("done", 7, "clean")
        self.assertIsNotNone(self.m.worker_once())


class AuxRunTest(unittest.TestCase):
    """Auxiliary subprocesses (reading the model's output file, the auth file) share the
    operation budget, but their OWN timeout must not be billed as an LLM deadline: run_llm
    re-raises TimeoutExpired verbatim and the worker charges it against the cap of 2, even
    when the model itself finished quickly."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_a_timeout_becomes_an_ordinary_failure(self):
        def boom(args, **kw):
            raise self.m.subprocess.TimeoutExpired(cmd=args, timeout=kw.get("timeout"))
        self.m.subprocess.run = boom
        with self.assertRaises(RuntimeError) as ctx:
            self.m.aux_run(["sudo", "cat", "x"], lambda: 500.0)
        self.assertNotIsInstance(ctx.exception, self.m.subprocess.TimeoutExpired)
        self.assertFalse(self.m.is_budget_failure(ctx.exception),
                         "an auxiliary read must not consume the deadline budget")

    def test_it_never_outlives_the_remaining_budget(self):
        seen = {}

        def record(args, **kw):
            seen["timeout"] = kw.get("timeout")
            return self.m.subprocess.CompletedProcess(args, 0, "", "")
        self.m.subprocess.run = record
        self.m.aux_run(["sudo", "cat", "x"], lambda: 5.0)
        self.assertEqual(5.0, seen["timeout"], "must not use a fixed 60s past the deadline")
        self.m.aux_run(["sudo", "cat", "x"], lambda: 500.0)
        self.assertEqual(60.0, seen["timeout"], "and must still cap at 60s when time is ample")


def _sec(path, body=b"+x\n", old=None):
    """One diff section for `path`, byte-exact in the shape git emits."""
    old = old or path
    return (b"diff --git a/" + old.encode() + b" b/" + path.encode() + b"\n"
            b"--- a/" + old.encode() + b"\n+++ b/" + path.encode() + b"\n"
            b"@@ -0,0 +1 @@\n" + body)


class SplitSectionsTest(unittest.TestCase):
    """Byte accounting is the whole safety property: if the split is not exact, the diff the
    model reads is not the diff whose hunk coordinates get validated."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_round_trips_byte_for_byte(self):
        raw = _sec("a.py") + _sec("b/c.py") + _sec("d.md")
        secs = self.m.split_sections(raw)
        self.assertEqual(3, len(secs))
        self.assertEqual(raw, b"".join(x["data"] for x in secs))

    def test_captures_both_rename_paths(self):
        sec = self.m.split_sections(_sec("new.py", old="old.py"))[0]
        self.assertEqual(("old.py", "new.py"), (sec["a"], sec["b"]))

    def test_unquoted_path_with_spaces_is_parsed(self):
        """Git emits paths containing spaces UNQUOTED in the `diff --git` line. Measured on
        platform#1084: 8 of 58 headers looked like
        `a/corpus/Auto Advantage Finance - Binder Packet.pdf b/...`, and a header regex built
        on \S+ missed every one — which made the whole 3 MB PR unparsable when dropping its
        PDFs would have left 968 bytes of real content to review."""
        raw = _sec("dir/Auto Advantage - Packet.pdf")
        secs = self.m.split_sections(raw)
        self.assertEqual(1, len(secs))
        self.assertEqual("dir/Auto Advantage - Packet.pdf", secs[0]["b"])
        self.assertEqual(raw, secs[0]["data"])

    def test_a_git_quoted_path_is_decoded_and_stays_reviewable(self):
        """Git quotes any path with a non-ASCII byte and writes C/octal escapes, putting the
        a//b/ prefix INSIDE the quotes. The escape format is fully specified, so the name is
        decodable: excluding every such file dropped anyone's accented filename from every
        review AND gave a PR a one-character way to exclude its own payload."""
        raw = (b'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
               b'--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+x\n')
        sec = self.m.split_sections(raw)[0]
        self.assertEqual("caf\u00e9.py", sec["b"])
        self.assertEqual("caf\u00e9.py", sec["a"])
        self.assertIsNone(self.m.section_reason(sec), "a normal .py file, oddly named")

    def test_quoted_path_escapes(self):
        """The decoder accepts exactly git's escape set and refuses everything else — a
        malformed token must stay 'unparsable path', not become a guessed name."""
        u = self.m.unquote_path
        self.assertEqual("caf\u00e9.py", u(b'"caf\\303\\251.py"'))
        self.assertEqual('a b"c\td.py', u(b'"a b\\"c\\td.py"'))
        self.assertEqual("back\\slash.py", u(b'"back\\\\slash.py"'))
        # int(x, 8) would accept every one of the octal forms below; git writes exactly
        # three octal digits and nothing else.
        for bad in (b'"unterminated', b'no quotes at all', b'"\\q.py"', b'"\\77"',
                    b'"\\400.py"', b'"\\303.py"', b'"a"b"',
                    b'"a/\\0o7.py"', b'"a/\\1_0.py"', b'"a/\\ 12.py"', b'"a/\\089.py"'):
            with self.subTest(bad=bad):
                self.assertIsNone(u(bad))

    def test_an_unnameable_section_is_excluded_not_fatal(self):
        """One section we cannot name must not discard the other 57."""
        raw = _sec("good.py") + b"diff --git nonsense\n@@ -0,0 +1 @@\n+x\n"
        secs = self.m.split_sections(raw)
        self.assertEqual(2, len(secs))
        self.assertEqual(raw, b"".join(x["data"] for x in secs))
        self.assertIsNone(secs[1]["b"])
        self.assertEqual("unparsable path", self.m.section_reason(secs[1]))

    def test_preamble_is_refused(self):
        with self.assertRaises(ValueError):
            self.m.split_sections(b"warning: something\n" + _sec("a.py"))

    def test_empty_is_refused(self):
        with self.assertRaises(ValueError):
            self.m.split_sections(b"")


class SectionReasonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def _reason(self, path, body=b"+x\n", old=None):
        return self.m.section_reason(self.m.split_sections(_sec(path, body, old))[0])

    def test_configured_exclude_globs_extend_the_builtins(self):
        # ailab#835: one repo artifact added by config must not drop the lock-file/vendor rules
        art = "kubernetes/apps/infrastructure/monitoring/reporting-dashboard.yaml"
        self.m.CFG["exclude_globs"] = [art]
        self.addCleanup(self.m.CFG.pop, "exclude_globs", None)   # module-level CFG: never leak it
        self.assertEqual("generated", self._reason(art))
        self.assertEqual("generated", self._reason("uv.lock"))
        self.assertEqual("generated", self._reason("vendor/x.go"))
        self.assertIsNone(self._reason("scripts/gen-reporting-dashboard.py"))
        self.assertEqual(1, self.m._globs("exclude_globs", self.m.GENERATED_GLOBS).count(art))

    def test_configured_globs_are_deduplicated_in_order(self):
        # the docstring's "no duplicates" covers repeats WITHIN the configured list and against
        # the built-ins alike; the order stays built-ins first, then first-seen configured entries
        self.m.CFG["exclude_globs"] = ["b/*.yaml", "uv.lock", "a.json", "b/*.yaml", "a.json"]
        self.addCleanup(self.m.CFG.pop, "exclude_globs", None)
        got = self.m._globs("exclude_globs", self.m.GENERATED_GLOBS)
        self.assertEqual(tuple(self.m.GENERATED_GLOBS) + ("b/*.yaml", "a.json"), got)
        self.assertEqual(len(got), len(set(got)))
        self.m.CFG["exclude_globs"] = "not-a-list"
        self.assertEqual(tuple(self.m.GENERATED_GLOBS), self.m._globs("exclude_globs", self.m.GENERATED_GLOBS))

    def test_lockfiles_and_vendor_are_generated(self):
        for path in ("uv.lock", "sub/poetry.lock", "package-lock.json",
                     "vendor/x.go", "src/vendored/y.py", "node_modules/z.js", "a.min.js"):
            with self.subTest(path=path):
                self.assertEqual("generated", self._reason(path))

    def test_binary_extensions(self):
        for path in ("corpus/report.pdf", "img/logo.PNG", "dist/app.wasm"):
            with self.subTest(path=path):
                self.assertEqual("binary", self._reason(path))

    def test_binary_patch_marker_is_its_own_reason(self):
        """Git's marker is reached only for a path the glob and extension rules would have
        READ, so it reports the file's bytes, not policy — and one NUL inside payload.sh is
        enough to produce it. Distinct reason, because this one caps the verdict."""
        self.assertEqual("binary content",
                         self._reason("x.dat", b"\nBinary files a/x.dat and b/x.dat differ\n"))
        self.assertEqual("binary content",
                         self._reason("payload.sh", b"\nGIT binary patch\nliteral 4\nzc$x\n"))

    def test_a_source_file_that_merely_names_the_marker_is_still_reviewed(self):
        """Every line of a diff BODY carries a +/-/space prefix, so a column-0 marker can only
        be git's own. A bare substring search made THIS module classify itself as binary and
        drop out of its own review: the diff of reviewbot.py contains the marker as source."""
        body = (b'+    if BIN_MARKER_RE.search(sec["data"]):  # GIT binary patch\n'
                b'+# Binary files a/x and b/x differ  <- named in a comment\n')
        self.assertIsNone(self._reason("reviewbot.py", body))

    def test_non_utf8_quarantines_one_file(self):
        """platform#1074 carried a 0xf6 byte that failed EVERY attempt for 22h. Naming the one
        unreadable file beats feeding the model replacement characters for the whole PR."""
        self.assertEqual("non-utf8", self._reason("weird.py", b"+caf\xf6\n"))

    def test_a_pure_rename_is_nameable(self):
        """A 100%-similarity rename carries no ---/+++ and its `diff --git a/old b/new` header
        disagrees across the ` b/` split by definition. Before the rename lines were read, every
        such section was 'unparsable path' — which now caps the verdict, so a plain file move
        would have blocked automerge on any PR that contained one."""
        raw = (b"diff --git a/old/x.py b/new/x.py\nsimilarity index 100%\n"
               b"rename from old/x.py\nrename to new/x.py\n")
        sec = self.m.split_sections(raw)[0]
        self.assertEqual(("old/x.py", "new/x.py"), (sec["a"], sec["b"]))
        self.assertIsNone(self.m.section_reason(sec))

    def test_a_rename_is_disqualified_by_either_side(self):
        self.assertEqual("generated", self._reason("deps.txt", old="uv.lock"))

    def test_ordinary_code_and_fixtures_are_reviewable(self):
        """The safety property. Measured across 56 merged PRs, a fixtures/golden/testdata
        directory rule would have excluded ONLY tests/golden/... and tests/unit/fixtures/*.json
        — exactly where a regression hides. These must stay in scope."""
        for path in ("src/app.py", "tests/golden/broker.json", "tests/unit/fixtures/usage.json",
                     "testdata/case.yaml", "requirements.txt"):
            with self.subTest(path=path):
                self.assertIsNone(self._reason(path))


class PlanCoverageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def _plan(self, raw, cap):
        self.m.CFG["max_diff_bytes"] = cap
        return self.m.plan_coverage(raw)

    def test_everything_fits(self):
        diff, dropped, cov = self._plan(_sec("a.py") + _sec("b.md"), 100000)
        self.assertEqual("full", cov)
        self.assertEqual([], dropped)
        self.assertIn("a.py", diff)

    def test_generated_exclusion_does_not_downgrade(self):
        """A lockfile is excluded by POLICY, not capacity — the reviewer can still vouch for
        the code. Marking every lockfile-touching PR partial would block ~7% of merges."""
        raw = _sec("uv.lock", b"+" + b"h" * 5000 + b"\n") + _sec("a.py")
        diff, dropped, cov = self._plan(raw, 100000)
        self.assertEqual("full", cov)
        self.assertEqual(["uv.lock"], [p for p, _, _ in dropped])
        self.assertNotIn("uv.lock", diff)

    def test_docs_shed_largest_first_and_downgrade_to_partial(self):
        raw = (_sec("code.py", b"+" + b"c" * 200 + b"\n")
               + _sec("small.md", b"+" + b"s" * 200 + b"\n")
               + _sec("big.md", b"+" + b"b" * 3000 + b"\n"))
        diff, dropped, cov = self._plan(raw, 1000)
        self.assertEqual("partial", cov)
        self.assertEqual(["big.md"], [p for p, r, _ in dropped if r == "dropped: size cap"])
        self.assertIn("code.py", diff, "code is never dropped")
        self.assertIn("small.md", diff, "only shed what is needed, largest first")

    def test_code_alone_over_cap_is_an_honest_skip(self):
        diff, dropped, cov = self._plan(_sec("huge.py", b"+" + b"x" * 5000 + b"\n"), 1000)
        self.assertEqual("over", cov)
        self.assertIsNone(diff)

    def test_a_diff_that_quotes_a_diff_header_does_not_inflate_the_count(self):
        """Self-referential: this very test file adds lines containing `diff --git a/`, and a
        substring count would read them as extra files and make the coverage table lie."""
        body = b'+    raw = b"diff --git a/x b/x"\n'
        raw = _sec("uv.lock", b"+lock\n") + _sec("tests/t.py", body)
        diff, dropped, cov = self._plan(raw, 100000)
        kept = len(self.m.SECTION_START.findall(diff.encode()))
        self.assertEqual(1, kept, "one real section, despite the literal in the added line")
        self.assertEqual(2, kept + len(dropped))

    def test_the_over_cap_notice_names_what_is_actually_too_big(self):
        """When nothing is reviewed, the author needs the BLOCKING files — not a list of the
        lockfiles we already excluded. Largest first, so the top of the table is what to split
        out. Measured need: platform#1081 is 406 KB of code with nothing droppable."""
        raw = (_sec("uv.lock", b"+" + b"l" * 100 + b"\n")
               + _sec("small.py", b"+" + b"s" * 100 + b"\n")
               + _sec("enormous.py", b"+" + b"x" * 5000 + b"\n"))
        diff, dropped, cov = self._plan(raw, 1000)
        self.assertEqual("over", cov)
        self.assertIn(("uv.lock", "generated"), [(p, r) for p, r, _ in dropped])
        over = [p for p, r, _ in dropped if r == "not reviewed: over cap"]
        self.assertEqual(["enormous.py", "small.py"], over)

    def test_nothing_reviewable_is_not_clean(self):
        diff, dropped, cov = self._plan(_sec("uv.lock"), 100000)
        self.assertEqual("none", cov)
        self.assertIsNone(diff)

    def test_the_measured_platform_1074_shape(self):
        """Reproduces the real composition: 53% lockfile, 22% docs, 24% code. The lockfile goes
        by policy; the docs go only because what remains still does not fit; every line of code
        is reviewed."""
        raw = (_sec("uv.lock", b"+" + b"l" * 5320 + b"\n")
               + _sec("plan-a.md", b"+" + b"d" * 1100 + b"\n")
               + _sec("plan-b.md", b"+" + b"d" * 1100 + b"\n")
               + _sec("strategies/c_ledger.py", b"+" + b"p" * 1200 + b"\n")
               + _sec("strategies/e_library.py", b"+" + b"p" * 1200 + b"\n"))
        diff, dropped, cov = self._plan(raw, 2800)
        self.assertEqual("partial", cov)
        self.assertIn("c_ledger.py", diff)
        self.assertIn("e_library.py", diff)
        self.assertNotIn("uv.lock", diff)
        reasons = {p: r for p, r, _ in dropped}
        self.assertEqual("generated", reasons["uv.lock"])
        self.assertTrue(any(r == "dropped: size cap" for r in reasons.values()))

    def test_unparsable_diff_raises_rather_than_guessing(self):
        with self.assertRaises(ValueError):
            self._plan(b"not a diff at all\n", 100000)


def _binsec(path, old=None):
    """A section git emits for a file it marks binary (a NUL byte in either version)."""
    a = "/dev/null" if old == "/dev/null" else "a/" + (old or path)
    return (b"diff --git a/" + (old if old and old != "/dev/null" else path).encode() + b" b/" + path.encode() + b"\n"
            b"index 1111111..2222222 100644\n"
            b"Binary files " + a.encode() + b" and b/" + path.encode() + b" differ\n")


class TextifyNulSectionsTest(unittest.TestCase):
    """llm-router#97: two raw NULs in a TypeScript string literal made git mark the whole file binary, so both bots
    excluded it and capped every verdict on the PR at partial although the file is plain source. Such a section is
    rebuilt from the two blobs as text (NULs shown, CRLF normalised); anything that cannot be keeps the marker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, max_diff_bytes=100000)

    def blobs(self, files):
        calls = []

        def fetch(path, side):
            calls.append((path, side))
            return files.get((path, side))
        return fetch, calls

    def test_a_nul_only_binary_section_is_reviewed_as_text_and_the_verdict_is_not_capped(self):
        old = b"const sep = `${ns}\x00key`;\r\nexport const a = 1;\r\n"
        new = b"const sep = `${ns}\\u0000key`;\nexport const a = 1;\nexport const b = 2;\n"
        fetch, calls = self.blobs({("src/rec.ts", "base"): old, ("src/rec.ts", "head"): new})
        raw = _binsec("src/rec.ts") + _sec("good.py", b"+ok\n")
        raw2, rendered = self.m.textify_nul_sections(raw, fetch)
        self.assertEqual(["src/rec.ts"], rendered)
        self.assertEqual([("src/rec.ts", "base"), ("src/rec.ts", "head")], calls)
        diff, dropped, coverage = self.m.plan_coverage(raw2)
        self.assertEqual("full", coverage)
        self.assertEqual([], dropped)
        self.assertIn("--- a/src/rec.ts\n+++ b/src/rec.ts\n", diff)
        self.assertIn("-const sep = `${ns}\u2400key`;\n", diff)
        self.assertIn("+const sep = `${ns}\\u0000key`;\n", diff)
        self.assertIn("+export const b = 2;\n", diff)
        # CRLF normalised: the unchanged line is context, not a removal and an addition.
        self.assertIn(" export const a = 1;\n", diff)
        self.assertNotIn("Binary files", diff)
        self.assertIn("good.py", diff)

    def test_a_new_file_with_a_nul_is_shown_whole(self):
        fetch, _ = self.blobs({("payload.sh", "head"): b"#!/bin/sh\necho a\x00b\n"})
        raw2, rendered = self.m.textify_nul_sections(_binsec("payload.sh", old="/dev/null"), fetch)
        self.assertEqual(["payload.sh"], rendered)
        diff, dropped, coverage = self.m.plan_coverage(raw2)
        self.assertEqual("full", coverage)
        self.assertIn("--- /dev/null\n+++ b/payload.sh\n", diff)
        self.assertIn("+echo a\u2400b\n", diff)

    def test_policy_binaries_are_never_fetched(self):
        fetch, calls = self.blobs({})
        raw = _binsec("img/logo.png") + _binsec("uv.lock")
        self.assertEqual((raw, []), self.m.textify_nul_sections(raw, fetch))
        self.assertEqual([], calls)

    def test_what_cannot_be_rendered_keeps_the_marker_and_the_cap(self):
        big = b"x" * (self.m.TEXTIFY_MAX_BYTES + 1)
        for name, files in (("not utf-8", {("a.ts", "base"): b"caf\xf6\x00", ("a.ts", "head"): b"ok\n"}),
                            ("unreadable", {("a.ts", "base"): None, ("a.ts", "head"): b"ok\n"}),
                            ("too large", {("a.ts", "base"): b"a\x00", ("a.ts", "head"): big})):
            with self.subTest(name):
                fetch, _ = self.blobs(files)
                raw = _binsec("a.ts") + _sec("good.py", b"+ok\n")
                raw2, rendered = self.m.textify_nul_sections(raw, fetch)
                self.assertEqual((raw, []), (raw2, rendered))
                self.assertEqual("partial", self.m.plan_coverage(raw2)[2])

    def test_an_unpartitionable_diff_is_returned_unchanged(self):
        fetch, calls = self.blobs({})
        self.assertEqual((b"junk", []), self.m.textify_nul_sections(b"junk", fetch))
        self.assertEqual([], calls)

    def test_fetch_blob_reads_the_merge_base_and_the_head(self):
        seen = []
        self.m.api = lambda path, method="GET", body=None, raw=False: seen.append((path, raw)) or b"data"
        pr = {"merge_base": "b" * 40, "base": {"sha": "c" * 40}, "head": {"sha": "h" * 40}}
        self.assertEqual(b"data", self.m.fetch_blob("o/r", pr, "dir/a b.ts", "base"))
        self.assertEqual(b"data", self.m.fetch_blob("o/r", pr, "dir/a b.ts", "head"))
        self.assertEqual([(f"/repos/o/r/raw/dir/a%20b.ts?ref={'b' * 40}", True),
                          (f"/repos/o/r/raw/dir/a%20b.ts?ref={'h' * 40}", True)], seen)

        # Never the base branch's tip: without a merge base the base side is unreadable (the marker stays).
        seen.clear()
        self.assertIsNone(self.m.fetch_blob("o/r", {"base": {"sha": "c" * 40}, "head": {"sha": "h" * 40}}, "x.ts", "base"))
        self.assertEqual([], seen)

        def boom(*a, **k):
            raise OSError("down")
        self.m.api = boom
        self.assertIsNone(self.m.fetch_blob("o/r", pr, "x.ts", "head"))

    def test_every_header_line_is_kept_only_the_marker_is_replaced(self):
        sec = (b"diff --git a/run.sh b/run.sh\n"
               b"old mode 100644\nnew mode 100755\n"
               b"index 1111111..2222222\n"
               b"Binary files a/run.sh and b/run.sh differ\n")
        fetch, _ = self.blobs({("run.sh", "base"): b"echo a\x00\n", ("run.sh", "head"): b"echo b\x00\n"})
        raw2, rendered = self.m.textify_nul_sections(sec, fetch)
        self.assertEqual(["run.sh"], rendered)
        self.assertTrue(raw2.startswith(b"diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
                                        b"index 1111111..2222222\n--- a/run.sh\n+++ b/run.sh\n"), raw2)
        self.assertNotIn(b"Binary files", raw2)
        self.assertIn("+echo b\u2400\n", self.m.plan_coverage(raw2)[0])

    def test_a_deleted_file_is_shown_and_named_by_its_path(self):
        sec = (b"diff --git a/gone.ts b/gone.ts\ndeleted file mode 100644\nindex 1111111..0000000\n"
               b"Binary files a/gone.ts and /dev/null differ\n")
        fetch, _ = self.blobs({("gone.ts", "base"): b"x\x00y\n"})
        raw2, rendered = self.m.textify_nul_sections(sec, fetch)
        self.assertEqual(["gone.ts"], rendered)
        diff, dropped, coverage = self.m.plan_coverage(raw2)
        self.assertEqual("full", coverage)
        self.assertIn("deleted file mode 100644\n", diff)
        self.assertIn("--- a/gone.ts\n+++ /dev/null\n", diff)
        self.assertIn("-x\u2400y\n", diff)

    def test_line_boundaries_are_git_s_lf_ones_and_an_unterminated_last_line_is_marked(self):
        """codex on #1276: only LF ends a line (a bare CR, a form feed or U+2028 is content, as for git), and a last
        line without one gets git's own marker instead of a fabricated newline."""
        old = b"a\x00\ny\rz\x0cw\xe2\x80\xa8v\nlast"
        new = b"a\x00\ny\rz\x0cw\xe2\x80\xa8v2\nlast2"
        fetch, _ = self.blobs({("a.ts", "base"): old, ("a.ts", "head"): new})
        raw2, rendered = self.m.textify_nul_sections(_binsec("a.ts"), fetch)
        self.assertEqual(["a.ts"], rendered)
        diff = self.m.plan_coverage(raw2)[0]
        # difflib groups the removals before the additions.
        self.assertIn("-y\rz\x0cw\u2028v\n-last\n\\ No newline at end of file\n"
                      "+y\rz\x0cw\u2028v2\n+last2\n\\ No newline at end of file\n", diff)
        # The hunk coordinates count git's lines: three on each side.
        self.assertIn("@@ -1,3 +1,3 @@\n", diff)
        # The line budget counts the same lines difflib gets: CR-separated content is one line.
        self.assertEqual(1, len(self.m._lf_lines("a\rb\rc")))

    def test_a_change_the_normalisation_erases_keeps_the_marker(self):
        """CRLF to LF only (or a NUL for a NUL): an empty rendered diff would read as "nothing changed" and be counted
        as reviewed, so the marker and the cap stay."""
        fetch, _ = self.blobs({("a.ts", "base"): b"x\x00\r\ny\r\n", ("a.ts", "head"): b"x\x00\ny\n"})
        raw = _binsec("a.ts")
        self.assertEqual((raw, []), self.m.textify_nul_sections(raw, fetch))

    def test_line_and_total_budgets_keep_the_marker(self):
        many = b"l\x00\n" * (self.m.TEXTIFY_MAX_LINES + 1)
        fetch, _ = self.blobs({("a.ts", "base"): b"a\x00\n", ("a.ts", "head"): many})
        raw = _binsec("a.ts")
        self.assertEqual((raw, []), self.m.textify_nul_sections(raw, fetch))
        # The total: the first file fits, the second would pass the budget and keeps its marker.
        self.m.TEXTIFY_TOTAL_BYTES = 60  # one file's two sides are 52 bytes rendered
        files = {(n, side): (b"%s-%s\x00\n" % (n.encode(), side.encode())) * 2 for n in ("a.ts", "b.ts") for side in ("base", "head")}
        fetch, _ = self.blobs(files)
        raw2, rendered = self.m.textify_nul_sections(_binsec("a.ts") + _binsec("b.ts"), fetch)
        self.assertEqual(["a.ts"], rendered)
        self.assertIn(b"Binary files a/b.ts and b/b.ts differ", raw2)


class CoverageTableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_paths_are_neutralised(self):
        """Diff paths are attacker-controlled and land in a posted comment and in the prompt."""
        evil = "a/`code`|x\ny.py"
        t = self.m.coverage_table([(evil, "generated", 1)], 10, 1, 20, 2)
        self.assertNotIn("`code`", t)
        self.assertNotIn("\ny.py", t)

    def test_reports_the_arithmetic(self):
        t = self.m.coverage_table([("a.md", "dropped: size cap", 40)], 60, 2, 100, 3)
        self.assertIn("1 of 3 files", t)
        self.assertIn("40 of 100 bytes", t)


class RoundCountingTest(unittest.TestCase):
    """A skipped head must not advance the convergence counter. From round 3 the severity
    ladder stops holding the merge on `important` findings, so three over-cap skips used to buy
    a PR its first real review under relaxed rules — measured live on platform#1074/#1072/#1081,
    each sitting at round 4 with zero reviews between them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def _job(self, head, verdict):
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,verdict,created,updated) "
                  "VALUES('o/r',1,?,'done',?,?,?)", (head, verdict, real_time.time(), real_time.time()))
        c.commit()
        c.close()

    def test_skipped_heads_do_not_advance_the_round(self):
        for i in range(3):
            self._job(f"{i:040x}", "skipped")
        self.assertEqual(1, self.m.review_round("o/r", 1))

    def test_real_reviews_advance_the_round(self):
        self._job("a" * 40, "clean")
        self._job("b" * 40, "findings")
        self.assertEqual(3, self.m.review_round("o/r", 1))

    def test_partial_does_not_advance_the_round(self):
        self._job("a" * 40, "partial")
        self.assertEqual(1, self.m.review_round("o/r", 1))

    def test_historical_skips_are_backfilled_not_counted(self):
        """THE headline bug this change claimed to fix, and nearly did not. Over-cap skips
        reached state='done' long before the verdict column existed, so counting every NULL
        verdict as a real review preserved the exact inflation being removed. Measured live:
        13 such rows across 7 PRs; platform#1074/#1072/#1081 were each at round 4 having never
        been reviewed once. Their note is the only surviving evidence, and the migration
        backfills from it.

        Built on a PRE-migration schema on purpose: the backfill fires once, when the column is
        created, which in production is the first start after deploy — with the legacy rows
        already present."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        dbp = pathlib.Path(d.name) / "state.sqlite"
        old = sqlite3.connect(dbp)
        old.execute("""CREATE TABLE jobs(
            id INTEGER PRIMARY KEY, repo TEXT, pr INTEGER, head_sha TEXT,
            state TEXT, attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0,
            created REAL, updated REAL, review_id INTEGER, note TEXT)""")
        for i in range(3):
            old.execute("INSERT INTO jobs(repo,pr,head_sha,state,note) "
                        "VALUES('o/r',1,?,'done',?)",
                        (f"{i:040x}", f"diff {i} B over size cap - skipped"))
        # one genuine review on a fourth head, which must still count
        old.execute("INSERT INTO jobs(repo,pr,head_sha,state,note) "
                    "VALUES('o/r',1,?,'done','2 inline / 0 demoted / findings')", ("f" * 40,))
        old.commit()
        old.close()

        m2 = load(d.name)                     # importing runs the migration + backfill
        self.assertEqual(2, m2.review_round("o/r", 1),
                         "only the real review counts; the three skips are backfilled")
        c = m2.db()
        self.assertEqual(3, c.execute(
            "SELECT COUNT(*) FROM jobs WHERE verdict='skipped'").fetchone()[0])
        c.close()

    def test_a_partial_review_with_findings_still_does_not_advance(self):
        """The downgrade to verdict='partial' only fires on a clean result, so a capacity-
        limited review that finds a blocker is recorded as 'findings' — correct for the merge
        gate, but still an incomplete read. Coverage is tracked separately for exactly this."""
        c = self.m.db()
        for i in range(2):
            c.execute("INSERT INTO jobs(repo,pr,head_sha,state,verdict,coverage,created,updated) "
                      "VALUES('o/r',2,?,'done','findings','partial',?,?)",
                      (f"{i:040x}", real_time.time(), real_time.time()))
        c.commit()
        c.close()
        self.assertEqual(1, self.m.review_round("o/r", 2),
                         "two partial reviews must not reach round 3's relaxed severity")

    def test_full_coverage_findings_do_advance(self):
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,verdict,coverage,created,updated) "
                  "VALUES('o/r',3,?,'done','findings','full',?,?)",
                  ("a" * 40, real_time.time(), real_time.time()))
        c.commit()
        c.close()
        self.assertEqual(2, self.m.review_round("o/r", 3))

    def test_legacy_rows_without_a_verdict_still_count(self):
        """Rows written before the verdict column existed were all real reviews."""
        self._job("a" * 40, None)
        self.assertEqual(2, self.m.review_round("o/r", 1))


class MigrationTest(unittest.TestCase):
    def test_adds_timeout_attempts_to_an_existing_database(self):
        """Deploys restart onto an existing state.sqlite; CREATE TABLE IF NOT EXISTS would
        leave the new column missing and every worker UPDATE would fail."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dbp = pathlib.Path(tmp.name) / "state.sqlite"
        old = sqlite3.connect(dbp)
        old.execute("""CREATE TABLE jobs(
            id INTEGER PRIMARY KEY, repo TEXT, pr INTEGER, head_sha TEXT,
            state TEXT, attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0,
            created REAL, updated REAL, review_id INTEGER, note TEXT)""")
        old.execute("INSERT INTO jobs(repo,pr,head_sha,state) VALUES('o/r',1,'c','queued')")
        old.commit()
        old.close()

        m = load(tmp.name)
        c = m.db()
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        self.assertIn("timeout_attempts", cols)
        self.assertEqual((0,), c.execute("SELECT timeout_attempts FROM jobs").fetchone())
        c.close()


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def _emit(self):
        self.m.write_metrics()
        return dict(
            line.split(" ", 1) for line in
            pathlib.Path(self.m.CFG["textfile"]).read_text(encoding="utf-8").splitlines()
        )

    def test_new_series_are_emitted(self):
        got = self._emit()
        names = {k.split("{")[0] for k in got}
        for expected in ("reviewbot_running_job_age_seconds",
                         "reviewbot_quarantined_recent_jobs",
                         "reviewbot_llm_timeouts_total",
                         "reviewbot_llm_failures_total",
                         "reviewbot_llm_seconds_last",
                         "reviewbot_llm_seconds_max",
                         "reviewbot_llm_output_tokens_last",
                         "reviewbot_llm_output_tokens_max"):
            self.assertIn(expected, names)

    def test_running_job_age_is_zero_when_idle_and_positive_when_running(self):
        got = self._emit()
        age = [v for k, v in got.items() if k.startswith("reviewbot_running_job_age_seconds")][0]
        self.assertEqual(0, float(age))

        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',1,'c','running',?,?)",
                  (real_time.time() - 500, real_time.time() - 500))
        c.commit()
        c.close()
        got = self._emit()
        age = [v for k, v in got.items() if k.startswith("reviewbot_running_job_age_seconds")][0]
        self.assertGreater(float(age), 400, "a wedged worker must be visible behind a fresh heartbeat")

    def test_quarantined_recent_window_excludes_old_rows(self):
        """The cumulative gauge never falls for a PR that was closed rather than pushed to, so
        alerting on it would latch forever; the 24h window is what self-clears."""
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',1,'c','quarantined',0,?)", (real_time.time() - 200000,))
        c.commit()
        c.close()
        got = self._emit()
        recent = [v for k, v in got.items() if k.startswith("reviewbot_quarantined_recent_jobs")][0]
        total = [v for k, v in got.items() if k.startswith("reviewbot_quarantined_jobs")][0]
        self.assertEqual(0, float(recent))
        self.assertEqual(1, float(total))

    def test_counters_survive_and_accumulate(self):
        self.m.bump_meta("llm_timeouts_total")
        self.m.bump_meta("llm_timeouts_total")
        got = self._emit()
        val = [v for k, v in got.items() if k.startswith("reviewbot_llm_timeouts_total")][0]
        self.assertEqual(2, float(val))


class ToolDenyTest(unittest.TestCase):
    def test_no_unknown_tool_names_in_the_deny_list(self):
        """"LS" matched no tool in claude CLI 2.x, so the CLI warned on EVERY run and that
        warning went on to masquerade as a review failure."""
        src = SRC.read_text(encoding="utf-8")
        args_block = src.split("--disallowedTools", 1)[1].split("]", 1)[0]
        self.assertNotIn('"LS"', args_block)
        for kept in ("Bash", "Read", "Grep", "Glob", "Write", "Edit"):
            self.assertIn(f'"{kept}"', args_block)




class SizeCapTest(unittest.TestCase):
    """The over-cap path must be VISIBLE and the cap must be measured on bytes.

    Two 2026-09 incidents pin this class. agentforge-platform#194 (480 KB) hit the cap and
    review_job returned 'done' with no Gitea write, so the PR showed no review at all and a
    skip was indistinguishable from a reviewer outage. platform#1074 diffed a PDF corpus as
    text: `api(raw=True)` decoded the body strictly BEFORE the cap was checked, raised
    UnicodeDecodeError on every attempt and quarantined the job (ReviewbotQuarantined)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, max_diff_bytes=100)
        self.posted = []
        self.llm_calls = []
        m = self.m
        m.pr_ok = lambda repo, pr, head: {"head": {"sha": head}, "user": {"login": "someone"},
                                          "title": "t", "body": ""}
        m.existing_marker = lambda repo, pr, head: None
        m.maybe_merge = lambda repo, pr: None
        m.convergence_context = lambda *a, **k: ""
        m.review_round = lambda repo, pr: 1

        def run_llm(*a, **k):
            self.llm_calls.append(a)
            return {"findings": [], "summary": "looks fine"}
        m.run_llm = run_llm

    def _fake_api(self, diff_bytes):
        posted = self.posted

        def api(path, method="GET", body=None, raw=False):
            if path.endswith(".diff"):
                assert raw, "the diff must be fetched raw (bytes)"
                return diff_bytes
            if method == "POST":
                posted.append((path, body))
                return {"id": 77}
            return {}
        self.m.api = api

    def test_a_nul_only_binary_file_is_reviewed_as_text_and_named_in_the_rubric(self):
        """llm-router#97 end to end: the section git marked binary reaches the model as text (both versions read at
        the merge base and the head), the rubric names it, and the verdict is not capped."""
        head, base = "e" * 40, "f" * 40
        m = load(self.tmp.name, max_diff_bytes=100000)
        m.pr_ok = lambda repo, pr, h: {"head": {"sha": h}, "merge_base": base, "user": {"login": "someone"},
                                       "title": "t", "body": ""}
        m.existing_marker = lambda repo, pr, h: None
        m.maybe_merge = lambda repo, pr: None
        m.convergence_context = lambda *a, **k: ""
        m.review_round = lambda repo, pr: 1
        llm, posted = [], []
        m.run_llm = lambda *a, **k: llm.append(a) or {"findings": [], "summary": "fine"}

        def api(path, method="GET", body=None, raw=False):
            if path.endswith(".diff"):
                return _binsec("r.ts")
            if path == f"/repos/o/r/raw/r.ts?ref={base}":
                return b"a\x00b\r\n"
            if path == f"/repos/o/r/raw/r.ts?ref={head}":
                return b"a\\u0000b\n"
            if method == "POST":
                posted.append((path, body))
                return {"id": 9}
            return {}
        m.api = api
        state, _, _ = m.review_job(1, "o/r", 5, head)
        self.assertEqual("done", state)
        _title, _body, diff, rubric = llm[0]
        self.assertIn("-a\u2400b\n", diff)
        self.assertIn("+a\\u0000b\n", diff)
        self.assertIn("FILES SHOWN AS TEXT", rubric)
        self.assertIn("r.ts", rubric)
        review = posted[-1][1]["body"]
        self.assertNotIn("binary content", review)
        self.assertIn(f"head={head} verdict=clean", review)

    def test_the_intake_bound_applies_to_the_rebuilt_diff(self):
        head, base = "e" * 40, "f" * 40
        m = load(self.tmp.name, max_diff_bytes=100000, max_raw_bytes=2000)
        m.pr_ok = lambda repo, pr, h: {"head": {"sha": h}, "merge_base": base, "user": {"login": "someone"},
                                       "title": "t", "body": ""}
        m.existing_marker = lambda repo, pr, h: None
        m.maybe_merge = lambda repo, pr: None
        llm, posted = [], []
        m.run_llm = lambda *a, **k: llm.append(a) or {"findings": [], "summary": "fine"}

        def api(path, method="GET", body=None, raw=False):
            if path.endswith(".diff"):
                return _binsec("r.ts")
            if path == f"/repos/o/r/raw/r.ts?ref={base}":
                return b"a\x00\n"
            if path == f"/repos/o/r/raw/r.ts?ref={head}":
                return b"b\x00\n" * 1500
            if method == "POST":
                posted.append((path, body))
                return {"id": 9}
            return {}
        m.api = api
        state, _, note = m.review_job(1, "o/r", 5, head)
        self.assertEqual([], llm)
        self.assertIn("over raw bound", note)
        self.assertIn("verdict=skipped", posted[-1][1]["body"])

    def test_over_cap_posts_a_visible_skip_and_never_calls_the_model(self):
        """Unchanged contract: CODE alone over the cap is still an honest skip, visible in
        Gitea, with no model call. Only the reachable path changed — the diff is now
        partitioned first, and this file survives every exclusion tier."""
        head = "a" * 40
        raw = _sec("big.py", b"+" + b"x" * 200 + b"\n")
        self._fake_api(raw)
        state, rid, note = self.m.review_job(1, "o/r", 5, head)
        self.assertEqual(state, "done")
        self.assertEqual(rid, 77)
        self.assertIn("skipped", note)
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(len(self.posted), 1)
        path, body = self.posted[0]
        self.assertEqual(path, "/repos/o/r/pulls/5/reviews")
        self.assertEqual(body["event"], "COMMENT")
        self.assertEqual(body["comments"], [])
        self.assertIn(f"{len(raw):,} bytes", body["body"])
        self.assertIn("over the size cap", body["body"])
        self.assertIn(f"<!-- review-bot:v1 persona={pid('test')} head={head} verdict=skipped -->",
                      body["body"])
        # The marker the skip carries is credible from the persona's own account and
        # reads back as a non-clean verdict, which is what keeps the automerge lane shut.
        rv = {"body": body["body"], "user": {"login": "reviewer-test"}}
        self.assertEqual(self.m.marker_of(rv).group(3), "skipped")

    def test_a_non_utf8_file_no_longer_costs_the_whole_review(self):
        """platform#1074 diffed a PDF corpus as text and a strict decode killed EVERY attempt
        for 22h. Tolerant decoding fixed the crash but fed the model replacement characters for
        the whole PR; now the unreadable FILE is excluded by name and the rest is still
        reviewed. The cap is still measured on wire bytes, never on a decoded length."""
        head = "b" * 40
        m = load(self.tmp.name, max_diff_bytes=100000)
        self.setUp_module(m)
        self._fake_api(_sec("weird.py", b"+caf\xf6\n") + _sec("good.py", b"+ok\n"))
        state, rid, note = m.review_job(2, "o/r", 6, head)
        self.assertEqual(state, "done")
        self.assertEqual(len(self.llm_calls), 1, "the readable file must still be reviewed")
        sent = self.llm_calls[0][2]
        self.assertIn("good.py", sent)
        self.assertNotIn("weird.py", sent, "the unreadable file is not in the prompt diff")
        body = self.posted[0][1]["body"]
        self.assertIn("weird.py", body, "but it IS named in the posted coverage table")
        self.assertIn("non-utf8", body)
        # An exclusion triggered by a byte the AUTHOR controls inside an otherwise reviewable
        # file caps the verdict: the merge gate is a clean-only allowlist, so a PR can no
        # longer quarantine its own payload with one 0xf6 and merge it unread. Policy
        # exclusions (globs, binary extensions, git's own marker) still do not downgrade.
        self.assertIn(f"head={head} verdict=partial", body)
        self.assertNotIn("verdict=clean", body)

    def setUp_module(self, m):
        """Re-point the stubs at a freshly loaded module (a second `load` in one test)."""
        m.pr_ok = lambda repo, pr, head: {"head": {"sha": head}, "user": {"login": "someone"},
                                          "title": "t", "body": ""}
        m.existing_marker = lambda repo, pr, head: None
        m.maybe_merge = lambda repo, pr: None
        m.convergence_context = lambda *a, **k: ""
        m.review_round = lambda repo, pr: 1

        def run_llm(*a, **k):
            self.llm_calls.append(a)
            return {"findings": [], "summary": "looks fine"}
        m.run_llm = run_llm
        self.m = m

    def test_skipped_verdict_blocks_automerge(self):
        head = "c" * 40
        m = load(self.tmp.name, automerge=True, merge_authors=["someone"], merge_personas=["test"])
        skip = m.skip_body(head, 123456)
        calls = []

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            calls.append((method, path))
            if path == "/repos/o/r/pulls/7":
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": "someone"}, "labels": [], "head": {"sha": head}}
            if path.startswith("/repos/o/r/pulls/7/reviews"):
                reviews = [{"id": 1, "body": skip, "user": {"login": "reviewer-test"}}]
                return _review_page(path, reviews)
            if path.endswith("/status"):
                return {"state": "success"}
            return {}
        m.api = api
        m.maybe_merge("o/r", 7)
        self.assertFalse(any(meth == "POST" for meth, _ in calls),
                         f"a skipped verdict must never merge: {calls}")

    def test_policy_exclusions_still_do_not_downgrade(self):
        """The other half of the contract: a lockfile or a .png must not cost the verdict, or
        ~7% of merges stall for files no reviewer can vouch for either way."""
        m = load(self.tmp.name, max_diff_bytes=100000)
        raw = _sec("uv.lock") + _sec("img/logo.png") + _sec("good.py", b"+ok\n")
        diff, dropped, coverage = m.plan_coverage(raw)
        self.assertEqual("full", coverage)
        self.assertEqual({"generated", "binary"}, {r for _, r, _ in dropped})
        self.assertIn("good.py", diff)

    def test_git_binary_marker_on_a_reviewable_path_caps_the_verdict(self):
        """codex cross-review, round 4: one NUL byte in payload.sh makes git emit its own
        binary marker for it, so an authentic marker is still an author-controlled trigger."""
        m = load(self.tmp.name, max_diff_bytes=100000)
        raw = (_sec("payload.sh", b"\nBinary files /dev/null and b/payload.sh differ\n")
               + _sec("good.py", b"+ok\n"))
        diff, dropped, coverage = m.plan_coverage(raw)
        self.assertEqual("partial", coverage, "an unreviewed executable must not ride a clean")
        self.assertEqual([("payload.sh", "binary content", len(_sec(
            "payload.sh", b"\nBinary files /dev/null and b/payload.sh differ\n")))], dropped)
        self.assertIn("good.py", diff)

    def test_author_triggered_exclusion_blocks_automerge(self):
        """The end-to-end property the cap exists for: a head whose only non-clean signal is
        an author-triggered exclusion must not merge."""
        head = "d" * 40
        m = load(self.tmp.name, automerge=True, merge_authors=["someone"], merge_personas=["test"])
        marker = f"<!-- review-bot:v1 persona=test head={head} verdict=partial -->"
        calls = []

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            calls.append((method, path))
            if path == "/repos/o/r/pulls/7":
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": "someone"}, "labels": [], "head": {"sha": head}}
            if path.startswith("/repos/o/r/pulls/7/reviews"):
                reviews = [{"id": 1, "body": f"partial\n\n{marker}",
                            "user": {"login": "reviewer-test"}}]
                return _review_page(path, reviews)
            if path.endswith("/status"):
                return {"state": "success"}
            return {}
        m.api = api
        m.maybe_merge("o/r", 7)
        self.assertFalse(any(meth == "POST" for meth, _ in calls),
                         f"a partial verdict must never merge: {calls}")

    def test_api_raw_returns_bytes_without_decoding(self):
        m = self.m

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"\xff\xfe not utf-8"
        # `m.urllib` IS the process-wide urllib package: patch it scoped, never assign.
        with mock.patch.object(m.urllib.request, "urlopen", lambda req, timeout=60: Resp()):
            self.assertEqual(m.api("/x", raw=True), b"\xff\xfe not utf-8")



class _StopLoop(Exception):
    """Breaks reconciler()'s `while True` after exactly one pass."""


def _pr(number, sha="a" * 40, login="human", draft=False):
    return {"number": number, "draft": draft, "user": {"login": login},
            "head": {"sha": sha}}


class ReviewPaginationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = load(tmp.name)

    def test_api_reads_headers_and_fetches_the_limit_once_per_traversal(self):
        def response(data, total=None):
            r = io.BytesIO(json.dumps(data).encode())
            r.headers = {} if total is None else {"X-Total-Count": str(total)}
            return r

        pages = [response({"max_response_items": 100}), response([{"id": 1}], 51),
                 response([{"id": 51}], 51), response([], 51),
                 response({"max_response_items": 2}), response([], 0)]
        with mock.patch.object(self.m.urllib.request, "urlopen", side_effect=pages) as get:
            self.assertEqual([1, 51], [r["id"] for r in self.m.iter_reviews("o/r", 7)])
            self.assertEqual([], list(self.m.iter_reviews("o/r", 8)))
        self.assertEqual([
            "/api/v1/settings/api",
            *[f"/api/v1/repos/o/r/pulls/7/reviews?limit=50&page={page}" for page in (1, 2, 3)],
            "/api/v1/settings/api",
            "/api/v1/repos/o/r/pulls/8/reviews?limit=50&page=1",
        ], [call.args[0].selector for call in get.call_args_list])

    def test_settings_failure_holds_and_can_recover(self):
        for settings in (urllib.error.URLError("offline"), {}, None,
                         {"max_response_items": True}, {"max_response_items": 0}):
            with self.subTest(settings=settings), mock.patch.object(
                    self.m, "api", side_effect=[settings]) as api:
                with self.assertRaises(self.m.ReviewPaginationError):
                    list(self.m.iter_reviews("o/r", 7))
                api.assert_called_once_with("/settings/api")
        with mock.patch.object(self.m, "api", return_value={"max_response_items": 2}):
            self.assertEqual(2, self.m.review_page_size())

    def test_missing_invalid_or_inconsistent_total_refuses_history(self):
        first = ([{"id": 1}], {"X-Total-Count": "2"})
        with mock.patch.object(self.m, "review_page_size", return_value=2):
            for pages in ([([], {})], [first, ([], {})], [([], {"X-Total-Count": "-1"})],
                          [([], {"X-Total-Count": "unknown"})],
                          [([], {"X-Total-Count": "0", "x-total-count": "5"})],
                          [first, ([], {"X-Total-Count": "1"})],
                          [first, ([{"id": 2}], {"X-Total-Count": "2"})]):
                with self.subTest(pages=pages), mock.patch.object(self.m, "api", side_effect=pages):
                    with self.assertRaises(self.m.ReviewPaginationError):
                        list(self.m.iter_reviews("o/r", 7))

    def test_repeated_page_stops_before_yielding_duplicates(self):
        repeated = ([{"id": 42}], {"X-Total-Count": "100"})
        with mock.patch.object(self.m, "api", side_effect=[
                {"max_response_items": 1}, repeated, repeated]) as api:
            rows = self.m.iter_reviews("o/r", 7)
            self.assertEqual({"id": 42}, next(rows))
            with self.assertRaisesRegex(self.m.ReviewPaginationError, "page 2 has no new review ids"):
                next(rows)
            self.assertEqual(3, api.call_count)


class OpenPullPaginationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_full_page_of_drafts_does_not_hide_merge_ready_pr(self):
        pages = [[_pr(n, draft=True) for n in range(94, 44, -1)],
                 [_pr(44, draft=True), _pr(43, draft=True), _pr(42)], []]
        with mock.patch.object(self.m, "api", side_effect=pages) as api, \
                mock.patch.object(self.m, "existing_marker", return_value=True), \
                mock.patch.object(self.m, "maybe_merge") as merge, \
                mock.patch.object(self.m, "retire_closed_quarantines"), \
                mock.patch("time.sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                self.m.reconciler()
        merge.assert_called_once_with("o/r", 42)
        self.assertEqual(api.call_args_list, [
            mock.call("/repos/o/r/pulls?state=open&limit=50&page=1"),
            mock.call("/repos/o/r/pulls?state=open&limit=50&page=2"),
            mock.call("/repos/o/r/pulls?state=open&limit=50&page=3")])

    def test_collects_all_pages_before_merging_can_shift_offsets(self):
        pages = [[_pr(n) for n in range(1, 51)], [_pr(51)], []]
        events = []
        def api(path):
            events.append("read")
            return pages.pop(0)
        with mock.patch.object(self.m, "api", side_effect=api), \
                mock.patch.object(self.m, "existing_marker", return_value=True), \
                mock.patch.object(self.m, "maybe_merge", side_effect=lambda *a: events.append("merge")), \
                mock.patch.object(self.m, "retire_closed_quarantines"), \
                mock.patch("time.sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                self.m.reconciler()
        self.assertEqual(events, ["read"] * 3 + ["merge"] * 51)

    def test_exact_page_and_overlapping_pages(self):
        with mock.patch.object(self.m, "api", side_effect=[
                [_pr(n) for n in range(50)], [_pr(49), _pr(50)], []]):
            self.assertEqual(len(self.m.open_pulls("o/r")), 51)
        with mock.patch.object(self.m, "api", side_effect=[
                [_pr(n) for n in range(50)], []]) as api:
            self.assertEqual(len(self.m.open_pulls("o/r")), 50)
            self.assertEqual(api.call_count, 2)

    def test_later_page_failure_does_not_return_partial_success(self):
        with mock.patch.object(self.m, "api", side_effect=[
                [_pr(n) for n in range(50)], RuntimeError("unavailable")]):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                self.m.open_pulls("o/r")
        with mock.patch.object(self.m, "api", return_value={"message": "error"}):
            with self.assertRaises(ValueError):
                self.m.open_pulls("o/r")

    def test_later_page_failure_marks_sweep_failed_without_merging(self):
        with mock.patch.object(self.m, "api", side_effect=[
                [_pr(n) for n in range(50)], RuntimeError("unavailable")]), \
                mock.patch.object(self.m, "maybe_merge") as merge, \
                mock.patch.object(self.m, "enqueue") as enqueue, \
                mock.patch.object(self.m, "retire_closed_quarantines"), \
                mock.patch.object(self.m, "commit_sweep") as commit, \
                mock.patch("time.sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                self.m.reconciler()
        merge.assert_not_called()
        enqueue.assert_not_called()
        self.assertEqual(commit.call_args.args[0], {"o/r": 1})
        self.assertEqual(commit.call_args.kwargs, {"merge_blocked": {}})

    def test_server_page_cap_below_requested_limit(self):
        # Even one-item pages must not truncate a larger configured repository.
        with mock.patch.object(self.m, "api", side_effect=[[_pr(1)], [_pr(2)], []]) as api:
            self.assertEqual([p["number"] for p in self.m.open_pulls("o/r")], [1, 2])
            self.assertEqual(api.call_count, 3)
        with mock.patch.object(self.m, "api", return_value=[]) as api:
            self.assertEqual(self.m.open_pulls("o/r"), [])
            api.assert_called_once()

    def test_runaway_pagination_is_reported_as_failure(self):
        with mock.patch.object(self.m, "api", return_value=[_pr(n) for n in range(50)]):
            with self.assertRaisesRegex(RuntimeError, "pagination exceeded"):
                self.m.open_pulls("o/r")

    def test_over_budget_marker_lookup_holds_only_that_pr_and_flags_the_sweep(self):
        self.m.REVIEW_PAGES_MAX = 1
        pages = [[_pr(1), _pr(2)], [], {"max_response_items": 50},
                 ([{"id": 1}], {"X-Total-Count": "1"}),
                 {"max_response_items": 50}, ([], {"X-Total-Count": "0"})]
        with mock.patch.object(self.m, "api", side_effect=pages), \
                mock.patch.object(self.m, "maybe_merge") as merge, \
                mock.patch.object(self.m, "enqueue") as enqueue, \
                mock.patch.object(self.m, "retire_closed_quarantines"), \
                mock.patch.object(self.m, "commit_sweep") as commit, \
                mock.patch("time.sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                self.m.reconciler()
        merge.assert_not_called()
        enqueue.assert_called_once_with("o/r", 2, "a" * 40, "reconcile")
        self.assertEqual({"o/r": 1}, commit.call_args.args[0])
        self.assertEqual({}, commit.call_args.kwargs["merge_blocked"])


class _FaultyConn:
    """A real connection that fails at a chosen point INSIDE commit_sweep().

    The atomicity tests are worthless without this: faulting before commit_sweep() runs proves
    only that an unreached function writes nothing, which is true of a broken implementation too.
    Verified — with the faults injected here, flipping db() to isolation_level=None (autocommit)
    turns these tests RED, while the pre-commit faults alone leave them green."""

    def __init__(self, real, fail_sql=None, fail_on_commit=False):
        self._real, self._fail_sql, self._fail_commit = real, fail_sql, fail_on_commit

    def execute(self, sql, *a):
        if self._fail_sql is not None and self._fail_sql(sql, a[0] if a else ()):
            raise sqlite3.OperationalError("injected write failure")
        return self._real.execute(sql, *a)

    def commit(self):
        if self._fail_commit:
            raise sqlite3.OperationalError("injected commit failure")
        return self._real.commit()

    def close(self):
        return self._real.close()


def _sweep(m, failing=(), marker_raises=(), cleanup_raises=False, enqueue_exc=None,
           enqueue_exc_repo=None, fail_sql=None, fail_on_commit=False):
    """Run ONE reconciler() pass. `failing` repos raise on their pulls listing; repos in
    `marker_raises` instead fail later in the body (existing_marker), which is the case a
    guard around the listing call ALONE would miss."""
    def api(path, *a, **kw):
        repo = path.split("/repos/", 1)[1].split("/pulls", 1)[0]
        if repo in failing:
            raise RuntimeError(f"HTTP Error 404: {repo}")
        return [_pr(1)] if path.endswith("page=1") else []

    def existing_marker(repo, pr, sha):
        if repo in marker_raises:
            raise RuntimeError("marker read blew up")
        return False

    def enqueue(repo, pr, sha, source):
        if enqueue_exc is not None and (enqueue_exc_repo is None or repo == enqueue_exc_repo):
            raise enqueue_exc
        calls.append(repo)

    def cleanup():
        if cleanup_raises:
            raise RuntimeError("quarantine sweep failed")

    def sleep(secs):
        if secs == m.CFG["reconcile_s"]:
            raise _StopLoop

    real_db = m.db

    def db():
        c = real_db()
        if fail_sql is None and not fail_on_commit:
            return c
        return _FaultyConn(c, fail_sql, fail_on_commit)

    calls = []
    with mock.patch.object(m, "api", api), \
            mock.patch.object(m, "existing_marker", existing_marker), \
            mock.patch.object(m, "enqueue", enqueue), \
            mock.patch.object(m, "maybe_merge", lambda *a, **kw: None), \
            mock.patch.object(m, "retire_closed_quarantines", cleanup), \
            mock.patch.object(m, "db", db), \
            mock.patch("time.sleep", sleep):
        try:
            m.reconciler()
        except _StopLoop:
            pass
    return calls


def _meta(m):
    # m.db() rather than a bare connect: it creates the schema idempotently, so this works even
    # on a database no code path has touched yet. Closed in `finally` because an open handle
    # blocks TemporaryDirectory cleanup on Windows.
    c = m.db()
    try:
        return dict(c.execute("SELECT k,v FROM meta"))
    finally:
        c.close()


def _jobs(m, repo):
    c = m.db()
    try:
        return c.execute("SELECT COUNT(*) FROM jobs WHERE repo=?", (repo,)).fetchone()[0]
    finally:
        c.close()


def _exported(m):
    """write_metrics() output as {metric_line_key: value}, keyed by the full labelled name."""
    m.write_metrics()
    out = {}
    for line in pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        name, _, val = line.rpartition(" ")
        out[name] = float(val)
    return out


class ReconcileIsolationTest(unittest.TestCase):
    """The sweep must survive one unreachable repo.

    THE INCIDENT SHAPE THIS PINS: reconciler() used to wrap the whole `for repo` loop in ONE
    try/except, and api() is a bare urlopen that raises HTTPError on 404. So deleting a repo
    that was still in the allowlist aborted the ENTIRE sweep every cycle - every repo after it
    was never polled, retire_closed_quarantines() never ran, and last_reconcile never advanced.
    Nothing alerted on any of that (2026-09-10 audit)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repos = ["o/first", "o/middle", "o/last"]
        self.m = load(self.tmp.name, repos=self.repos)

    def test_a_failing_first_repo_does_not_stop_the_rest(self):
        swept = _sweep(self.m, failing={"o/first"})
        self.assertEqual(swept, ["o/middle", "o/last"])
        meta = _meta(self.m)
        self.assertEqual(meta[self.m.REPO_FAILED_PREFIX + "o/first"], "1")
        self.assertEqual(meta[self.m.REPO_FAILED_PREFIX + "o/middle"], "0")
        self.assertEqual(meta[self.m.REPO_FAILED_PREFIX + "o/last"], "0")
        self.assertIn("last_reconcile", meta)

    def test_a_failing_middle_repo_does_not_stop_the_rest(self):
        swept = _sweep(self.m, failing={"o/middle"})
        self.assertEqual(swept, ["o/first", "o/last"])
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/middle"], "1")

    def test_a_malformed_pr_does_not_blame_the_previous_one(self):
        # A tuple assignment evaluates its RHS before binding either name, so the first cut left
        # the PRIOR pr's number in at_pr and logged `o/first#17 [enqueue]` for a failure that
        # happened while parsing the element AFTER #17.
        def api(path, *a, **kw):
            repo = path.split("/repos/", 1)[1].split("/pulls", 1)[0]
            if not path.endswith("page=1"):
                return []
            return [_pr(17), "malformed"] if repo == "o/first" else [_pr(1)]

        logged = []
        with mock.patch.object(self.m, "api", api), \
                mock.patch.object(self.m, "existing_marker", lambda *a: False), \
                mock.patch.object(self.m, "enqueue", lambda *a: None), \
                mock.patch.object(self.m, "maybe_merge", lambda *a, **kw: None), \
                mock.patch.object(self.m, "retire_closed_quarantines", lambda: None), \
                mock.patch.object(self.m, "log", lambda *a: logged.append(" ".join(map(str, a)))), \
                mock.patch("time.sleep", side_effect=_StopLoop):
            try:
                self.m.reconciler()
            except _StopLoop:
                pass
        line = [l for l in logged if "reconcile o/first" in l]
        self.assertTrue(line, f"no reconcile log line: {logged}")
        self.assertIn("[parse]", line[0])
        self.assertNotIn("#17", line[0])

    def test_a_marker_failure_names_the_pr_and_the_operation(self):
        _sweep(self.m, marker_raises={"o/first"})
        # Proven via the gauge; the log shape itself is asserted in the test above.
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/first"], "1")

    def test_a_failure_AFTER_the_listing_call_is_also_repo_scoped(self):
        # Guarding only api() would leave this failing exactly as before: existing_marker()
        # runs inside the per-PR body, past the listing.
        swept = _sweep(self.m, marker_raises={"o/first"})
        self.assertEqual(swept, ["o/middle", "o/last"])
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/first"], "1")

    def test_every_repo_failing_still_records_a_completed_sweep(self):
        _sweep(self.m, failing=set(self.repos))
        meta = _meta(self.m)
        self.assertIn("last_reconcile", meta)
        for r in self.repos:
            self.assertEqual(meta[self.m.REPO_FAILED_PREFIX + r], "1")

    def test_recovery_clears_the_failure_flag(self):
        _sweep(self.m, failing={"o/first"})
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/first"], "1")
        _sweep(self.m)
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/first"], "0")


class ReconcileAtomicityTest(unittest.TestCase):
    """A cycle publishes all-or-nothing.

    Writing each repo's result as it is produced exports a HALF-FINISHED sweep: a recovered
    repo's gauge drops to 0 while last_reconcile still names the older, completed cycle - an
    operator watches an alert clear with no sweep behind it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, repos=["o/a", "o/b"])
        # A completed snapshot to protect: o/a failed, and a known completion time.
        _sweep(self.m, failing={"o/a"})
        self.before = _meta(self.m)

    def test_a_sqlite_failure_is_fatal_to_the_cycle_and_changes_nothing(self):
        # o/a would have recovered this cycle; the state store dies partway. The previous
        # snapshot must survive INTACT rather than publishing a/0 under the old timestamp.
        _sweep(self.m, enqueue_exc=sqlite3.OperationalError("database is locked"))
        self.assertEqual(_meta(self.m), self.before)

    def test_a_cleanup_failure_is_fatal_to_the_cycle_and_changes_nothing(self):
        _sweep(self.m, cleanup_raises=True)
        self.assertEqual(_meta(self.m), self.before)

    def test_a_sqlite_failure_is_not_filed_as_a_repo_failure(self):
        # The specific mis-classification: a dead database is not "one repo is sad".
        _sweep(self.m, enqueue_exc=sqlite3.OperationalError("database is locked"))
        self.assertEqual(_meta(self.m)[self.m.REPO_FAILED_PREFIX + "o/a"], "1")  # unchanged
        self.assertEqual(_meta(self.m)["last_reconcile"], self.before["last_reconcile"])

    def test_a_later_repo_failing_after_an_earlier_one_recovered_publishes_neither(self):
        # o/a recovers, o/b then kills the cycle on the state store. Publishing per repo would
        # export o/a=0 under the OLD timestamp; the whole cycle must be discarded instead.
        _sweep(self.m, enqueue_exc=sqlite3.OperationalError("database is locked"),
               enqueue_exc_repo="o/b")
        self.assertEqual(_meta(self.m), self.before)

    # --- faults INSIDE commit_sweep(): the three that actually pin the transaction ------------
    # Without these the suite passes even with db() flipped to autocommit (verified).

    def test_a_failure_on_a_later_gauge_write_rolls_back_the_earlier_ones(self):
        # o/a's recovery (1 -> 0) is written first, then o/b's write dies. If the earlier INSERT
        # were already durable, o/a would read 0 with the old timestamp: an alert clearing with
        # no completed sweep behind it.
        def fail_second_gauge(sql, params):
            return ("INSERT OR REPLACE INTO meta" in sql
                    and params and str(params[0]).endswith("o/b"))
        _sweep(self.m, fail_sql=fail_second_gauge)
        self.assertEqual(_meta(self.m), self.before)

    def test_a_failure_on_the_timestamp_write_rolls_back_every_gauge(self):
        # 'last_reconcile' is INLINE in that statement's SQL, not a bound parameter — matching on
        # params[0] silently never fires and the test passes while injecting nothing.
        def fail_timestamp(sql, params):
            return "INSERT OR REPLACE INTO meta VALUES('last_reconcile'" in sql
        _sweep(self.m, fail_sql=fail_timestamp)
        self.assertEqual(_meta(self.m), self.before)

    def test_a_failure_at_commit_leaves_the_previous_snapshot_intact(self):
        _sweep(self.m, fail_on_commit=True)
        self.assertEqual(_meta(self.m), self.before)


class ReconcileMetricsTest(unittest.TestCase):
    """The gauge has to actually reach the textfile.

    write_metrics() builds its `gauges` dict from an explicit `WHERE k IN (...)` whitelist, so a
    metric added only to the render list exports 0 forever. These pin the separate prefix read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, repos=["o/a", "o/b"])

    def test_exports_one_labelled_series_per_configured_repo(self):
        _sweep(self.m, failing={"o/a"})
        ex = _exported(self.m)
        self.assertEqual(ex['reviewbot_reconcile_repo_failed{persona="test",repo="o/a"}'], 1.0)
        self.assertEqual(ex['reviewbot_reconcile_repo_failed{persona="test",repo="o/b"}'], 0.0)
        self.assertIn('reviewbot_last_reconcile_timestamp_seconds{persona="test"}', ex)

    def test_a_repo_dropped_from_the_allowlist_stops_being_exported(self):
        # The retirement case: the row lingers in `meta`, but a de-configured repo must not keep
        # exporting its last value - that would alert forever on a repo removed on purpose.
        _sweep(self.m, failing={"o/a"})
        m2 = load(self.tmp.name, repos=["o/b"])
        ex = _exported(m2)
        self.assertNotIn('reviewbot_reconcile_repo_failed{persona="test",repo="o/a"}', ex)
        self.assertEqual(ex['reviewbot_reconcile_repo_failed{persona="test",repo="o/b"}'], 0.0)

    def test_results_survive_a_restart(self):
        # meta is on disk, so a redeploy restart must not blank the failure state.
        _sweep(self.m, failing={"o/a"})
        m2 = load(self.tmp.name, repos=["o/a", "o/b"])
        ex = _exported(m2)
        self.assertEqual(ex['reviewbot_reconcile_repo_failed{persona="test",repo="o/a"}'], 1.0)

    def test_a_repo_never_swept_is_omitted_rather_than_reported_clean(self):
        # Fresh database, no sweep yet: absent is honest, 0 would be a lie that reads "clean".
        ex = _exported(self.m)
        self.assertNotIn('reviewbot_reconcile_repo_failed{persona="test",repo="o/a"}', ex)

    def test_persona_is_escaped_on_every_metric_not_just_the_new_one(self):
        # The first fix escaped `repo` and the persona on the NEW series only; the other eleven
        # emissions still interpolated persona raw, so one quote there corrupted the textfile
        # just as effectively.
        m = load(self.tmp.name, persona='te"st', repos=["o/a"])
        _sweep(m)
        m.write_metrics()
        text = pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8")
        self.assertNotIn('persona="te"st"', text)
        self.assertIn(r'persona="te\"st"', text)
        # Heartbeat is the first line built and does not go through the new code path at all.
        self.assertTrue(any(ln.startswith("reviewbot_heartbeat_timestamp_seconds")
                            and r'persona="te\"st"' in ln for ln in text.splitlines()))

    def test_every_exported_line_parses_as_one_metric_sample(self):
        # A label-body regex of `.*` accepts the malformed output it is supposed to catch, so
        # this walks the labels properly: quotes may appear only escaped.
        m = load(self.tmp.name, persona='p"q\\r', repos=['o/a"b', "o/c\\d"])
        _sweep(m)
        m.write_metrics()
        for ln in pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            name, _, rest = ln.partition("{")
            self.assertRegex(name.strip(), r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
            if not rest:
                continue
            labels, _, value = rest.rpartition("}")
            self.assertRegex(value.strip(), r"^-?[0-9.eE+-]+$")
            # Exposition format proper: a comma-separated run of name="value", where value may
            # contain a quote/backslash/newline ONLY as an escape pair. A label body of `.*`
            # accepts exactly the corruption this is meant to catch.
            self.assertRegex(
                labels,
                r'^[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*"'
                r'(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*")*$',
                f"malformed label block: {labels!r}")

    def test_a_repo_name_with_a_quote_does_not_corrupt_the_textfile(self):
        # repo is the first FREE-FORM label value this exporter emits. node_exporter rejects the
        # whole textfile on one malformed line, so an unescaped `"` would delete every reviewbot
        # metric on the host — not merely this series.
        odd = 'o/we"ird\\slash'
        m = load(self.tmp.name, repos=[odd])
        _sweep(m)
        m.write_metrics()
        text = pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8")
        line = [ln for ln in text.splitlines() if "reconcile_repo_failed" in ln][0]
        self.assertIn(r'repo="o/we\"ird\\slash"', line)
        # Every emitted line must still be one metric with exactly one value.
        for ln in text.splitlines():
            if ln.strip():
                self.assertRegex(ln, r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})? -?[0-9.eE+]+$")


class AllowlistDefaultsTest(unittest.TestCase):
    """Guards the SHIPPED allowlist, not a synthetic one.

    The behavioural enqueue tests use repos=["o/kept"], so restoring cchifor/review-bot-fixture to
    the role defaults would leave them green. This is the test that would actually go red."""

    EXPECTED = ["cchifor/ailab", "cchifor/platform", "cchifor/dsh-team-conductor",
                "cchifor/forge", "cchifor/relay", "cchifor/llm-router", "cchifor/dsh-acp-plus",
                "cchifor/workbricks", "cchifor/workbricks-apps", "cchifor/specpulse",
                "cchifor/repository-template", "cchifor/home", "cchifor/tracerig"]

    @staticmethod
    def _strict_yaml(text):
        """The document as YAML decodes it, raising on any repeated mapping key: YAML keeps the LAST
        one, and only a decoder sees every spelling of a key (an explicit `? key`, a quoted key with
        escapes). Ansible's own tags (`!vault`, `!unsafe`) load as their plain scalar.

        PyYAML is not installed by CI: it is the runner image's system package (python3-yaml on the
        Ubuntu 24.04 cloud image), as .gitea/workflows/broker-inventory.yaml's "Script unit tests"
        step records, and test_authelia_oidc_consent.py already imports it at module level in that same run.
        Imported here rather than at module level, so a runner without it fails these allowlist tests
        (an ImportError is an error, never a skip) without taking the rest of this file down."""
        import yaml

        class UniqueKeyLoader(yaml.SafeLoader):
            pass

        def mapping(loader, node, deep=False):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                k = loader.construct_object(key_node, deep=True)
                if k in seen:
                    raise AssertionError(f"duplicate key {k!r}")
                seen.add(k)
            return loader.construct_mapping(node, deep=deep)

        UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
        for tag in ("!vault", "!unsafe"):
            UniqueKeyLoader.add_constructor(tag, lambda loader, node: loader.construct_scalar(node))
        return yaml.load(text, Loader=UniqueKeyLoader)

    @staticmethod
    def _parse_repos(text, key="pr_reviewer_repos"):
        """Read the whole `key` sequence (pr_reviewer_repos unless told otherwise), FAILING CLOSED.

        TWO readers that must agree. The text reader below is stdlib and strict about shape; the
        YAML decoder (_strict_yaml) is what Ansible effectively sees, and refuses a repeated key in
        any spelling. Anything YAML makes of the file that the text does not show fails.

        Not a single regex either. `^pr_reviewer_repos:\\n((?:\\s+-\\s+\\S+\\n)+)` stops at the
        first line it cannot match, so appending a comment and then the fixture underneath the
        four real entries left it GREEN — the truncation IS the bypass. This walks to the end of
        the block instead, and raises on anything it does not understand rather than returning a
        short list. A second definition of the key, in any quoting, raises too: YAML keeps the LAST
        one, so Ansible would read a list this parser never saw."""
        decoded = AllowlistDefaultsTest._strict_yaml(text)
        if len(re.findall(r"""^(["']?)%s\1[ \t]*:""" % re.escape(key), text, re.M)) > 1:
            raise AssertionError(f"{key} is defined more than once")
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            if ln.startswith(key + ":"):
                rest = ln.split(":", 1)[1].strip()
                if rest:  # flow style, or a value on the key line
                    raise AssertionError(f"unhandled flow-style allowlist: {ln!r}")
                start = i + 1
                break
        else:
            raise AssertionError(f"{key}: not found")

        repos = []
        for ln in lines[start:]:
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue                      # blank / comment INSIDE the block: skip, don't stop
            if not ln[:1].isspace():
                break                         # dedent to column 0 = next top-level key
            body = ln.strip()
            if not body.startswith("- "):
                raise AssertionError(f"unparsable line in allowlist block: {ln!r}")
            item = body[2:].split(" #", 1)[0].strip()      # drop an inline comment
            if item[:1] in ("'", '"'):                      # tolerate quoting
                item = item[1:-1] if item[-1:] == item[:1] else item.strip("'\"")
            repos.append(item)
        as_yaml = decoded.get(key) if isinstance(decoded, dict) else None
        if as_yaml != repos:
            raise AssertionError(f"{key} decodes to {as_yaml!r}, but its text lists {repos!r}")
        return repos

    def test_the_retired_fixture_is_not_in_the_role_defaults(self):
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        repos = self._parse_repos(text)
        self.assertNotIn("cchifor/review-bot-fixture", repos)
        self.assertEqual(repos, self.EXPECTED)

    def test_the_window_audit_covers_exactly_the_shipped_allowlist(self):
        """scripts/reviewer-window/audit.py keeps its own REPOS list (it runs on the workstation, without the
        role). A repository missing there drops out of the freeze ledger a reviewer window relies on, so an
        onboarding that skips it must go red here. Read with ast: importing audit.py needs window_api."""
        import ast
        src = (ROOT / "scripts" / "reviewer-window" / "audit.py").read_text(encoding="utf-8")
        found = [n.value for n in ast.parse(src).body if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "REPOS" for t in n.targets)]
        self.assertEqual(len(found), 1, "audit.py must assign REPOS exactly once")
        self.assertEqual(ast.literal_eval(found[0]), self.EXPECTED)

    def test_the_parser_catches_a_fixture_smuggled_in_past_a_comment(self):
        # The exact bypasses that made the first version of this test useless.
        base = ("pr_reviewer_repos:\n" + "".join(f"  - {r}\n" for r in self.EXPECTED))
        for evil in (base + "  # preserved smoke test\n  - cchifor/review-bot-fixture\n",
                     base + "  - cchifor/review-bot-fixture # smoke test\n",
                     base.replace("  - cchifor/ailab\n", '  - "cchifor/ailab"\n')
                     + "  - cchifor/review-bot-fixture\n"):
            with self.subTest(evil=evil.splitlines()[-1]):
                self.assertIn("cchifor/review-bot-fixture", self._parse_repos(evil))

    def test_the_parser_is_not_confused_by_quoting_or_trailing_keys(self):
        text = ('pr_reviewer_repos:\n  - "cchifor/ailab"\n'
                "  - 'cchifor/platform'  # inline\n\nnext_key: 1\n  - not-a-repo\n")
        self.assertEqual(self._parse_repos(text), ["cchifor/ailab", "cchifor/platform"])

    def test_the_parser_fails_closed_on_a_shape_it_cannot_read(self):
        with self.assertRaises(AssertionError):
            self._parse_repos("pr_reviewer_repos: [cchifor/ailab]\n")
        with self.assertRaises(AssertionError):
            self._parse_repos("some_other_key: 1\n")
        for dup in ('"pr_reviewer_repos": []\n', "'pr_reviewer_repos' : []\n", "pr_reviewer_repos: []\n"):
            with self.subTest(dup=dup), self.assertRaises(AssertionError):
                self._parse_repos("pr_reviewer_repos:\n  - cchifor/ailab\n" + dup)

    def test_ansible_tags_elsewhere_in_the_file_do_not_break_the_decoder(self):
        text = ("secret: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6162\nraw: !unsafe '{{ x }}'\n"
                "pr_reviewer_repos:\n  - cchifor/ailab\n")
        self.assertEqual(["cchifor/ailab"], self._parse_repos(text))

    def test_only_the_decoder_sees_some_duplicate_keys(self):
        # An explicit `? key` and a quoted key with an escape (`_` is `_`) both repeat the key as
        # YAML decodes it, while no text match sees them. Checked against every shipped list.
        defaults = ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml"
        for key, path in (("pr_reviewer_repos", defaults), ("pr_reviewer_merge_authors", defaults),
                          ("dev_worker_gitea_users", ROOT / "ansible" / "group_vars" / "dev_workers.yml")):
            text = path.read_text(encoding="utf-8")
            self._parse_repos(text, key)                       # the file itself is fine
            escaped = key.replace("_", "\\u005f", 1)
            for tail in (f"? {key}\n: []\n", f'"{escaped}": []\n'):
                with self.subTest(key=key, tail=tail), \
                        self.assertRaisesRegex(AssertionError, "duplicate key"):
                    self._parse_repos(text + tail, key)

    # The merge-author allowlist, same contract (ailab plan 2026-10-11-worker-identities, Phase 3).
    # dev-worker-bot STAYS next to the slot bots (1-6; 5/6 since 2026-12-27, named 7/8 until 2026-12-28): eligibility keys on the PR author, so its
    # open PRs need it until none is left (Phase 5 removes it, and then this list changes on purpose).
    EXPECTED_MERGE_AUTHORS = ["chifor", "renovate-bot", "dev-worker-bot",
                              "workstation-bot", "dev-worker-1-bot", "dev-worker-2-bot",
                              "dev-worker-3-bot", "dev-worker-4-bot", "dev-worker-5-bot",
                              "dev-worker-6-bot"]

    def test_the_shipped_merge_authors(self):
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        self.assertEqual(self._parse_repos(text, "pr_reviewer_merge_authors"),
                         self.EXPECTED_MERGE_AUTHORS)

    def test_the_shipped_pin_authors_are_empty(self):
        """Empty since the AgentForge retirement (2026-10-31): agentforge-ci-bot was the pin lane's only
        member. The behavioural pin tests pass their own lists, so only this goes red on a re-add. Read
        through the YAML decoder, not _parse_repos, because the value is the flow-style `[]`."""
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        self.assertEqual(self._strict_yaml(text)["pr_reviewer_pin_authors"], [])

    def test_dsh_is_no_merge_author_and_stays_unattended(self):
        """dsh is replaced (ADR 0025). The list of unattended authors only holds a change back, so dsh leaves it last:
        when it is retired. The behavioural tests pass their own lists here too, so only this goes red when a later
        change or a wrong merge puts it back among the merge authors, or takes it out of the other list too early."""
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        shipped = self._strict_yaml(text)
        authors = {key: value for key, value in shipped.items() if "_authors" in key}
        self.assertEqual(authors.pop("pr_reviewer_unattended_authors"), ["dsh"])
        self.assertLessEqual({"pr_reviewer_merge_authors", "pr_reviewer_merge_authors_by_repo"}, set(authors))
        self.assertEqual([key for key, value in authors.items() if '"dsh"' in json.dumps(value).lower()], [])

    def test_every_live_slot_login_is_a_merge_author(self):
        """dev_worker_gitea_users is held to the live slot list by check-slot-enumerations.py;
        this holds the merge allowlist to IT, so a new slot cannot go live with PRs that never
        merge. One-way on purpose: a retired slot's login may stay a merge author while PRs it
        authored are still open."""
        users = self._parse_repos(
            (ROOT / "ansible" / "group_vars" / "dev_workers.yml").read_text(encoding="utf-8"),
            "dev_worker_gitea_users")
        self.assertTrue(users, "dev_worker_gitea_users is empty")
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        authors = self._parse_repos(text, "pr_reviewer_merge_authors")
        self.assertEqual([], sorted(set(users) - set(authors)))


class ReconcileAdmissionTest(unittest.TestCase):
    """CFG["repos"] has TWO consumers - the sweep and the webhook admission gate."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, repos=["o/kept"])

    def test_enqueue_drops_a_repo_outside_the_allowlist(self):
        self.m.enqueue("o/retired", 1, "b" * 40, "webhook")
        self.assertEqual(_jobs(self.m, "o/retired"), 0)

    def test_enqueue_accepts_an_allowlisted_repo(self):
        self.m.enqueue("o/kept", 1, "b" * 40, "webhook")
        self.assertEqual(_jobs(self.m, "o/kept"), 1)


def _held_sweep(m, prs, failing=(), verdict_blocked=(), logins=None, awaiting_review=()):
    """One reconciler() pass where every PR already HAS this persona's marker, so the body
    reaches maybe_merge() instead of enqueue(). `verdict_blocked` are the PR numbers whose
    maybe_merge reports a posted non-clean verdict, `awaiting_review` those held only because
    a persona has not reviewed the head yet; `logins` maps a PR number to its author (default
    "human")."""
    def api(path, *a, **kw):
        repo = path.split("/repos/", 1)[1].split("/pulls", 1)[0]
        if repo in failing:
            raise RuntimeError("HTTP Error 404: " + repo)
        return ([_pr(n, login=(logins or {}).get(n, "human")) for n in prs.get(repo, ())]
                if path.endswith("page=1") else [])

    def maybe_merge(repo, pr):
        if pr in verdict_blocked:
            return "verdicts"
        return "no-review" if pr in awaiting_review else None

    def sleep(secs):
        if secs == m.CFG["reconcile_s"]:
            raise _StopLoop

    with mock.patch.object(m, "api", api), \
            mock.patch.object(m, "existing_marker", lambda *a: True), \
            mock.patch.object(m, "maybe_merge", maybe_merge), \
            mock.patch.object(m, "retire_closed_quarantines", lambda: None), \
            mock.patch("time.sleep", sleep):
        try:
            m.reconciler()
        except _StopLoop:
            pass


class MergeBlockedVisibilityTest(unittest.TestCase):
    """A PR held by the verdict gate must be visible in the log AND in a series.

    THE INCIDENT SHAPE THIS PINS (2026-09-10, ailab#616 + #619): maybe_merge()'s verdict gate
    returned with no log() and no metric, while the branch-protection path right below it has
    always logged its 405. So a PR that was merge-ready except for one persona's verdict was
    indistinguishable from a PR nobody had looked at - nothing to grep, nothing to alert on.
    Both sat (12 h and 8 h) with the peer persona approved and CI green while 19 sibling
    renovate PRs merged around them, and were found only by reading the PR list by hand.

    The convergence ladder cannot rescue these: it relaxes from round 3, review_round() counts
    distinct fully-reviewed HEADS, and a renovate PR keeps one head for life."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.head = "e" * 40

    def _pr_api(self, m, verdicts, labels=(), author="renovate-bot", ci="success"):
        marks = ["ok\n\n<!-- review-bot:v1 persona=%s head=%s verdict=%s -->" % (p, self.head, v)
                 for p, v in verdicts.items()]

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            if path == "/repos/o/r/pulls/7":
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": author},
                        "labels": [{"name": n} for n in labels],
                        "head": {"sha": self.head}}
            if path.startswith("/repos/o/r/pulls/7/reviews"):
                reviews = [{"id": i, "body": b, "user": {"login": "reviewer-" + p}}
                           for i, (p, b) in enumerate(zip(verdicts, marks), 1)]
                return _review_page(path, reviews)
            if path.endswith("/status"):
                return {"state": ci}
            self.fail("unexpected call: %s %s" % (method, path))
        m.api = api
        return api

    def test_a_pr_whose_CI_is_not_green_is_not_a_verdict_block(self):
        """reviewer-codex, round 1: the verdict check used to run BEFORE the status check, so
        a PR with red or pending CI *and* a non-clean verdict landed in the gauge - and
        ReviewbotMergeBlocked would then page with a remedy ("fix the finding, or merge over
        it") that is not the blocker. Both are bare early returns, so the order cannot change
        what merges; it decides only what a held PR is reported as. "verdicts" has to mean the
        verdict gate is the SOLE remaining blocker, or the alert's whole premise is wrong."""
        for ci in ("pending", "failure", "error"):
            with self.subTest(ci=ci):
                m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                         merge_personas=["claude"], persona="claude")
                self._pr_api(m, {"claude": "findings"}, ci=ci)
                self.assertIsNone(m.maybe_merge("o/r", 7))

    def test_the_verdict_block_still_reports_when_CI_IS_green(self):
        """The other half - moving the status check earlier must not silence the real case."""
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude"], persona="claude")
        self._pr_api(m, {"claude": "findings"}, ci="success")
        self.assertEqual("verdicts", m.maybe_merge("o/r", 7))

    def test_marker_found_but_incomplete_verdict_read_is_an_alertable_hold(self):
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 dependency_authors=["renovate-bot"], merge_personas=["test"])
        self._pr_api(m, {"test": "clean"})
        m.REVIEW_PAGES_MAX = 1  # The marker is on page one. A complete read needs page two.
        m.enqueue("o/r", 7, self.head, "webhook")
        c = m.db()
        c.execute("UPDATE jobs SET state='done', updated=?", (real_time.time() - 7200,))
        c.commit()
        c.close()
        with mock.patch.object(m, "open_pulls", return_value=[_pr(7, self.head, "renovate-bot")]), \
                mock.patch.object(m, "enqueue") as enqueue, \
                mock.patch.object(m, "commit_sweep", wraps=m.commit_sweep) as commit, \
                mock.patch("time.sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                m.reconciler()
        enqueue.assert_not_called()
        self.assertEqual({"o/r": 0}, commit.call_args.args[0])
        self.assertEqual({"o/r": [(7, self.head, False)]}, commit.call_args.kwargs["merge_blocked"])
        meta = _meta(m)
        self.assertEqual("1", meta["merge_blocked_prs"])
        self.assertGreater(float(meta["merge_blocked_seconds"]), 7000)
        self.assertEqual("0", meta["merge_blocked_dependency_seconds"])

    def test_transient_verdict_read_fails_without_feeding_blocked_gauges(self):
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 dependency_authors=["renovate-bot"], merge_personas=["test"])
        normal_api = self._pr_api(m, {"test": "clean"})

        # The marker is found on page 1. Only the merge check reads page 2.
        def api(path, *args, **kwargs):
            if "/reviews?" in path and path.endswith("page=2"):
                if isinstance(result, Exception):
                    raise result
                return result
            return normal_api(path, *args, **kwargs)

        for result in (OSError("offline"), http.client.HTTPException("truncated"),
                       urllib.error.HTTPError("u", 502, "bad gateway", {}, None),
                       ([], {"X-Total-Count": "2"})):
            with self.subTest(result=result), mock.patch.object(m, "api", side_effect=api) as calls, \
                    mock.patch.object(m, "open_pulls", return_value=[_pr(7, self.head, "renovate-bot")]), \
                    mock.patch.object(m, "log") as log, mock.patch("time.sleep", side_effect=_StopLoop):
                with self.assertRaises(_StopLoop):
                    m.reconciler()
                self.assertIn("merge check o/r#7 failed: review listing page 2", log.call_args.args[0])
                self.assertFalse(any("POST" in call.args for call in calls.call_args_list))
                meta = _meta(m)
                self.assertEqual("0", meta["merge_blocked_prs"])
                self.assertEqual("0", meta["merge_blocked_seconds"])
                self.assertEqual("0", meta["merge_blocked_dependency_seconds"])

    def test_a_held_pr_names_the_persona_that_is_short(self):
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude", "codex"], persona="claude")
        self._pr_api(m, {"claude": "findings", "codex": "clean"})
        logged = []
        with mock.patch.object(m, "log", lambda *a: logged.append(" ".join(map(str, a)))):
            self.assertEqual("verdicts", m.maybe_merge("o/r", 7))
        line = " ".join(logged)
        self.assertIn("o/r#7", line)
        self.assertIn("claude=findings", line)
        self.assertNotIn("codex", line, "only the personas actually short belong in the line")

    def test_a_persona_that_never_reviewed_is_named_too(self):
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude", "codex"], persona="claude")
        self._pr_api(m, {"claude": "clean"})
        logged = []
        with mock.patch.object(m, "log", lambda *a: logged.append(" ".join(map(str, a)))):
            self.assertEqual("no-review", m.maybe_merge("o/r", 7))
        self.assertIn("codex=no review", " ".join(logged))

    def test_no_merge_personas_is_not_reported_as_a_posted_finding(self):
        """With no merge personas configured, NO persona's verdict is part of the merge gate -
        not even a finding this persona really posted, which the setup does on purpose. The PR
        is held by the configuration, not by a finding anyone can act on, so it must not page
        the dependency alert, whose remedy is to read one (codex cross-review of #1272). A
        persona outside merge_personas never counts toward that alert. The general gauge still
        counts the hold, as before (reviewer-claude on #1273 asked for this to be explicit)."""
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=[], persona="claude")
        self._pr_api(m, {"claude": "findings"})
        self.assertEqual("no-review", m.maybe_merge("o/r", 7))

    def test_a_posted_finding_outranks_a_missing_review(self):
        """claude=findings with codex parked is still a finding someone must act on - the
        missing peer review must not hide it from the dependency gauge."""
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude", "codex"], persona="claude")
        self._pr_api(m, {"claude": "findings"})
        self.assertEqual("verdicts", m.maybe_merge("o/r", 7))

    def test_a_pr_held_for_a_DIFFERENT_reason_is_not_reported_as_a_verdict_block(self):
        """no-automerge is a deliberate human brake, not a stall - counting it would make the
        gauge fire on exactly the PRs somebody has already taken responsibility for."""
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude"], persona="claude")
        self._pr_api(m, {"claude": "findings"}, labels=["no-automerge"])
        self.assertIsNone(m.maybe_merge("o/r", 7))

    def test_a_third_party_pr_is_not_reported_either(self):
        m = load(self.tmp.name, automerge=True, merge_authors=["renovate-bot"],
                 merge_personas=["claude"], persona="claude")
        self._pr_api(m, {"claude": "findings"}, author="a-stranger")
        self.assertIsNone(m.maybe_merge("o/r", 7))

    def test_the_sweep_publishes_the_count_and_the_age(self):
        m = load(self.tmp.name, repos=["o/r"])
        c = m.db()
        try:
            c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                      "VALUES('o/r',7,?,'done',?,?)",
                      (_pr(7)["head"]["sha"], real_time.time() - 7200,
                       real_time.time() - 7200))
            c.commit()
        finally:
            c.close()
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7})
        meta = _meta(m)
        self.assertEqual("1", meta["merge_blocked_prs"])
        self.assertGreater(float(meta["merge_blocked_seconds"]), 7000,
                           "age must run from the review that landed on the current head")

    def test_the_gauge_falls_when_the_block_clears(self):
        """NON-LATCHING is the whole design. A cumulative counter would keep firing forever
        after a single stuck PR merged - the trap reviewbot_quarantined_recent_jobs already
        exists to dodge."""
        m = load(self.tmp.name, repos=["o/r"])
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7})
        self.assertEqual("1", _meta(m)["merge_blocked_prs"])
        _held_sweep(m, {"o/r": [7]})          # same PR, now clean
        self.assertEqual("0", _meta(m)["merge_blocked_prs"])
        self.assertEqual("0", _meta(m)["merge_blocked_seconds"])

    def test_a_pr_that_vanishes_clears_the_gauge_with_no_reaper(self):
        m = load(self.tmp.name, repos=["o/r"])
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7})
        self.assertEqual("1", _meta(m)["merge_blocked_prs"])
        _held_sweep(m, {"o/r": []})           # merged or closed
        self.assertEqual("0", _meta(m)["merge_blocked_prs"])

    def test_a_failed_repo_does_not_publish_a_partial_count(self):
        """A repo whose sweep died was only partly enumerated. Publishing what it managed to
        see shrinks the gauge on exactly the cycles that went wrong, which reads as recovery."""
        m = load(self.tmp.name, repos=["o/good", "o/bad"])
        _held_sweep(m, {"o/good": [1], "o/bad": [2]}, verdict_blocked={1, 2})
        self.assertEqual("2", _meta(m)["merge_blocked_prs"])
        _held_sweep(m, {"o/good": [1], "o/bad": [2]}, failing={"o/bad"},
                    verdict_blocked={1, 2})
        meta = _meta(m)
        self.assertEqual("1", meta["merge_blocked_prs"],
                         "only the repo that completed may contribute")
        self.assertEqual("1", meta[m.REPO_FAILED_PREFIX + "o/bad"],
                         "and the undercount must be accompanied by its repo-failed series")

    def test_the_new_series_reach_the_textfile(self):
        """write_metrics() builds `gauges` from an explicit `WHERE k IN (...)` whitelist AND a
        separate render list. A key added to only one of the two exports 0 forever - the exact
        trap ReconcileMetricsTest was written for."""
        m = load(self.tmp.name, repos=["o/r"])
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7})
        m.bump_meta("llm_primary_failed_total", 3)
        m.bump_meta("llm_fallback_used_total", 2)
        exported = _exported(m)
        self.assertEqual(1.0, exported['reviewbot_merge_blocked_prs{persona="test"}'])
        self.assertIn('reviewbot_merge_blocked_seconds{persona="test"}', exported)
        self.assertEqual(3.0, exported['reviewbot_llm_primary_failed_total{persona="test"}'])
        self.assertEqual(2.0, exported['reviewbot_llm_fallback_used_total{persona="test"}'])


def _done_row(m, pr, age_s, sha="a" * 40):
    """This persona's finished review on `sha`, landed `age_s` ago - the "blocked since" the
    merge-blocked gauges date a held PR from."""
    c = m.db()
    try:
        ts = real_time.time() - age_s
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',?,?,'done',?,?)", (pr, sha, ts, ts))
        c.commit()
    finally:
        c.close()


class DependencyLaneTest(unittest.TestCase):
    """Dependency-bot PRs (renovate-bot) get their own rubric and their own held-PR gauge.

    THE INCIDENT SHAPE (2026-09-20..10-11, 113 renovate PRs on ailab): 97 merged through the
    reviewers in a median 12 min, but 7 sat 9-86 h behind a single persona's `important` that
    no author could act on - an upstream changelog item it could not tie to the diff (#1133,
    #1149, #1138), a PR title still describing the previous version because Renovate edits the
    description minutes after it pushes (#1149), a comment naming modules outside the diff
    (#1138). Renovate never answers a review and never pushes a fix, so each one waited for a
    human. The same persona's findings were ALSO the only thing that stopped #932 (talosctl
    skew) and #938 (OpenBao CLI ahead of its server) with CI green and the peer approving - so
    the rubric narrows what holds instead of relaxing the gate."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _rubric_for(self, author, **cfg):
        """The rubric review_job hands the model for a one-file PR by `author`."""
        m = load(self.tmp.name, **cfg)
        m.pr_ok = lambda repo, pr, head: {"head": {"sha": head}, "user": {"login": author},
                                          "title": "t", "body": ""}
        m.existing_marker = lambda repo, pr, head: None
        m.maybe_merge = lambda repo, pr: None
        m.convergence_context = lambda *a, **k: ""
        m.review_round = lambda repo, pr: 1
        calls = []

        def run_llm(title, description, diff, rubric=""):
            calls.append(rubric)
            return {"findings": [], "summary": "fine"}
        m.run_llm = run_llm

        def api(path, method="GET", body=None, raw=False):
            if path.endswith(".diff"):
                return _sec("kubernetes/apps/x.yaml", b"+image: a:2\n")
            if method == "POST":
                return {"id": 1}
            return {}
        m.api = api
        m.review_job(1, "o/r", 5, "c" * 40)
        self.assertEqual(1, len(calls), "the model must be called exactly once")
        return m, calls[0]

    # --- the rubric ------------------------------------------------------------------------

    def test_a_dependency_author_gets_the_dependency_rubric(self):
        m, rubric = self._rubric_for("renovate-bot", dependency_authors=["renovate-bot"])
        self.assertIn(m.DEPENDENCY_RUBRIC, rubric)

    def test_the_author_match_ignores_case(self):
        m, rubric = self._rubric_for("Renovate-Bot", dependency_authors=["renovate-bot"])
        self.assertIn(m.DEPENDENCY_RUBRIC, rubric)

    def test_any_other_author_gets_no_dependency_rubric(self):
        m, rubric = self._rubric_for("dev-worker-1-bot", dependency_authors=["renovate-bot"])
        self.assertNotIn(m.DEPENDENCY_RUBRIC, rubric)

    def test_a_config_without_the_key_has_no_dependency_lane(self):
        """A host still on the previous config.json must keep reviewing exactly as before."""
        m, rubric = self._rubric_for("renovate-bot")
        self.assertNotIn(m.DEPENDENCY_RUBRIC, rubric)

    def test_an_empty_or_null_pin_list_is_no_pin_lane(self):
        """The template renders `[]` (to_json), but a null must not raise either: the reader is
        `CFG.get("pin_authors") or []`, the same shape as the dependency-author reader."""
        for value in ([], None):
            with self.subTest(pin_authors=value):
                m, rubric = self._rubric_for("agentforge-ci-bot", pin_authors=value)
                self.assertNotIn(m.PIN_RUBRIC, rubric)

    def test_the_pin_lane_wins_over_the_dependency_lane(self):
        """The pin rubric is the stricter, estate-built-image one; an author listed in both must
        not be reviewed under the looser dependency rules."""
        m, rubric = self._rubric_for("agentforge-ci-bot", pin_authors=["agentforge-ci-bot"],
                                     dependency_authors=["agentforge-ci-bot"])
        self.assertIn(m.PIN_RUBRIC, rubric)
        self.assertNotIn(m.DEPENDENCY_RUBRIC, rubric)

    def test_the_rubric_keeps_the_holds_that_caught_real_bad_bumps(self):
        """The narrowing must not drop the one class that earned its keep: #931/#932/#938/#948
        were all held because the bump contradicted a constraint the repo writes down beside the
        line (a pin to the cluster's / server's version, a skew window). And the human who acts
        on such a hold should be told which renovate.json rule encodes it."""
        m = load(self.tmp.name)
        r = m.DEPENDENCY_RUBRIC
        self.assertIn("cannot reply", r)
        self.assertIn("constraint", r)
        self.assertIn("renovate.json", r)
        self.assertIn("allowedVersions", r)

    def test_the_rubric_holds_a_major_update(self):
        """The general prompt used to draw a "verify the breaking changes" finding on a major on
        its own; the dependency rubric's non-hold list would let one through unless the release
        notes named a feature the diff shows (codex cross-review of #1272). 1 major in 113
        renovate PRs - holding them costs nothing."""
        m = load(self.tmp.name)
        bullet = re.search(r"^- The update is a MAJOR version change.*?(?=^- |\Z)",
                           m.DEPENDENCY_RUBRIC, re.M | re.S)
        self.assertIsNotNone(bullet, "the MAJOR hold is gone from the rubric")
        self.assertIn("severity=blocker", bullet.group(0))
        self.assertLess(m.DEPENDENCY_RUBRIC.index(bullet.group(0)),
                        m.DEPENDENCY_RUBRIC.index("Do NOT hold the merge"),
                        "the MAJOR bullet must sit under HOLD, not under the non-holds")

    def test_a_calendar_version_roll_is_held_like_any_major(self):
        """NO calendar-version carve-out. Two rounds tried one (reviewer-claude on #1273, #1274):
        exempting the leading-number trigger alone changed nothing, because Renovate's update
        table labels a year roll `major`; exempting both let ubuntu:22.04 -> 24.04 through - a
        calendar-versioned OS base image whose roll IS the breaking case. A qualifier ("unless a
        base image") is one more model judgment that can silently widen. Held instead: no
        calendar-versioned dependency is tracked today, and a routine roll costs one human
        merge. This pins that the bullet says so and that no exemption creeps back in."""
        m = load(self.tmp.name)
        bullet = re.search(r"^- The update is a MAJOR version change.*?(?=^- |\Z)",
                           m.DEPENDENCY_RUBRIC, re.M | re.S).group(0)
        flat = " ".join(bullet.split())
        self.assertIn("calendar versions are held too", flat)
        self.assertNotIn("Exception", flat)
        self.assertNotIn("whatever the update table says", flat)

    def test_the_rubric_treats_the_bots_pr_text_as_untrusted(self):
        """Renovate fills the description with UPSTREAM release notes - text anyone upstream can
        write - and the rubric reads them for breaking changes, so they must not be able to
        lower a severity (codex cross-review of #1272)."""
        m = load(self.tmp.name)
        self.assertIn("untrusted", m.DEPENDENCY_RUBRIC)
        self.assertIn("cannot lower a severity", m.DEPENDENCY_RUBRIC)

    def test_the_rubric_flags_a_digest_bump_with_no_version_tag(self):
        """A tagless or latest/main digest bump can be a new major the diff cannot show (#899).
        Flagged, NOT held: 20 of 34 digest PRs in two weeks were tagless searxng/node bumps, and
        holding them would hand ~10 PRs a week to a human. The fix is a version tag."""
        m = load(self.tmp.name)
        self.assertIn("no version tag", m.DEPENDENCY_RUBRIC)

    def test_the_base_prompt_marks_title_and_description_untrusted(self):
        """The base prompt said only the DIFF was untrusted, while the PR title and description
        are interpolated raw - and for a renovate PR the description is upstream text."""
        m = load(self.tmp.name)
        self.assertIn("PR title, the PR description or the diff", m.PROMPT)

    def test_the_rubric_names_the_non_holds_that_stranded_prs(self):
        m = load(self.tmp.name)
        r = m.DEPENDENCY_RUBRIC
        self.assertIn("changelog", r)           # #1133, #1149, #1138
        self.assertIn("after merge", r)         # "verify after merge" / "run a plan" advice
        self.assertIn("diff is authoritative", r)  # #1149: the title lagged the pushed commit

    # --- the held-PR gauge -------------------------------------------------------------------

    def test_the_dependency_gauge_dates_only_dependency_prs(self):
        """A human PR held for a day must not page the 4 h dependency alert, and a renovate PR
        held for two hours must show up in it."""
        m = load(self.tmp.name, repos=["o/r"], dependency_authors=["renovate-bot"])
        _done_row(m, 7, 7200)
        _done_row(m, 8, 90000)
        _held_sweep(m, {"o/r": [7, 8]}, verdict_blocked={7, 8},
                    logins={7: "renovate-bot", 8: "human"})
        meta = _meta(m)
        self.assertGreater(float(meta["merge_blocked_seconds"]), 89000,
                           "the overall gauge still covers every author")
        dep = float(meta["merge_blocked_dependency_seconds"])
        self.assertGreater(dep, 7000)
        self.assertLess(dep, 9000, "the human PR's day-long hold leaked into the dependency gauge")

    def test_a_missing_review_holds_the_merge_but_not_the_dependency_gauge(self):
        """A parked persona (dev-workers.md: 313 `codex=no review` holds in one episode) holds
        every PR at once. That is the seat alerts' business: the dependency alert's remedy -
        read the finding, add a renovate.json hold - has nothing to act on. The general gauge
        keeps counting it, exactly as before."""
        m = load(self.tmp.name, repos=["o/r"], dependency_authors=["renovate-bot"])
        _done_row(m, 7, 7200)
        _held_sweep(m, {"o/r": [7]}, awaiting_review={7}, logins={7: "renovate-bot"})
        meta = _meta(m)
        self.assertEqual("1", meta["merge_blocked_prs"])
        self.assertGreater(float(meta["merge_blocked_seconds"]), 7000)
        self.assertEqual("0", meta["merge_blocked_dependency_seconds"])

    def test_the_dependency_gauge_falls_when_its_pr_clears(self):
        m = load(self.tmp.name, repos=["o/r"], dependency_authors=["renovate-bot"])
        _done_row(m, 7, 7200)
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7}, logins={7: "renovate-bot"})
        self.assertGreater(float(_meta(m)["merge_blocked_dependency_seconds"]), 7000)
        _held_sweep(m, {"o/r": [7]}, logins={7: "renovate-bot"})   # now clean
        self.assertEqual("0", _meta(m)["merge_blocked_dependency_seconds"])

    def test_the_dependency_gauge_reaches_the_textfile(self):
        m = load(self.tmp.name, repos=["o/r"], dependency_authors=["renovate-bot"])
        _done_row(m, 7, 7200)
        _held_sweep(m, {"o/r": [7]}, verdict_blocked={7}, logins={7: "renovate-bot"})
        exported = _exported(m)
        self.assertGreater(
            exported['reviewbot_merge_blocked_dependency_seconds{persona="test"}'], 7000)

    # --- the shipped role ----------------------------------------------------------------

    def test_the_role_ships_renovate_as_a_dependency_author_and_renders_it(self):
        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        defaults = AllowlistDefaultsTest._strict_yaml(
            (role / "defaults" / "main.yml").read_text(encoding="utf-8"))
        self.assertEqual(["renovate-bot"], defaults["pr_reviewer_dependency_authors"])
        self.assertIn("renovate-bot", defaults["pr_reviewer_merge_authors"],
                      "the dependency lane is pointless for an author that may not merge")
        template = (role / "templates" / "config.json.j2").read_text(encoding="utf-8")
        self.assertIn('"dependency_authors": {{ pr_reviewer_dependency_authors | to_json }},',
                      template)


SEATS_3 = [{"name": "a", "sudo_user": "runa"},
           {"name": "b", "sudo_user": "runb"},
           {"name": "c", "sudo_user": "runc"}]


class SeatRotationTest(unittest.TestCase):
    """Rotating across several subscriptions instead of parking the whole worker.

    THE INVARIANT UNDER TEST is the one the 2026-09-15 episode proved and the 09-14 episode
    before it lacked: an exhausted account consumes NO attempt, leaves the queue intact and
    quarantines nothing. Rotation adds routing ABOVE that; every test here exists to show it
    did not erode it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra",
                      llm_fallback_model="", llm_timeout_s=600, llm_sudo_user="",
                      llm_seats=SEATS_3)
        self.calls = []

    def _runner(self, refusing_users, elapsed=0.0):
        """codex refuses for the named users and answers for the rest. Dispatch is on the sudo
        USER at argv[3], which is the only thing that differs between seats."""
        answer = json.dumps({"summary": "s", "findings": []})

        def run(args, **kw):
            CP = self.m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            user, verb = args[3], args[4]
            if verb == "mktemp":
                return CP(args, 0, f"/tmp/reviewbot-llm-{user}\n", "")
            if verb.startswith("HOME="):
                self.calls.append(user)
                if elapsed:
                    type(self.clock).now += elapsed
                if user in refusing_users:
                    return CP(args, 1, "", CODEX_LIMIT_STDERR)
                return CP(args, 0, "", "")
            if verb == "cat":
                if args[5].endswith("auth.json"):
                    return CP(args, 0, "{}", "")
                return CP(args, 0, "" if user in refusing_users else answer, "")
            return CP(args, 0, "", "")
        return run

    def _freeze(self):
        class Clock:
            now = 1000.0
            def monotonic(self): return Clock.now
            def time(self): return real_time.time()
            def sleep(self, _n): pass
            def strftime(self, *a): return real_time.strftime(*a)
            # gmtime is NOT optional: fail_note() calls time.gmtime(e.reset_at) for any parsable
            # reset, and parse_reset() calls it too. Without it a rotation test that freezes the
            # clock dies on AttributeError, which reads like a production bug in fail_note.
            def gmtime(self, *a): return real_time.gmtime(*a)
        self.clock = Clock()
        self.m.time = self.clock

    # 1 ---------------------------------------------------------------------------------
    def test_a_refusal_rotates_to_the_next_seat_and_consumes_no_attempt(self):
        self.m.subprocess.run = self._runner({"runa"})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(["runa", "runb"], self.calls, "should have moved a -> b")
        self.assertTrue(self.m.seat_parked("a"))
        self.assertFalse(self.m.seat_parked("b"))
        self.assertEqual("b", self.m.CURRENT_SEAT)

    def test_rotation_does_not_touch_the_attempt_budget(self):
        e = self.m.RateLimited(CODEX_LIMIT_STDERR, None)
        self.assertEqual(("retry", 4, 1), self.m.next_failure_state(e, 4, 1)[:3])

    # 2 ---------------------------------------------------------------------------------
    def test_every_seat_refusing_parks_the_worker_and_keeps_the_queue(self):
        self.m.subprocess.run = self._runner({"runa", "runb", "runc"})
        head = "a" * 40
        self.m.enqueue("o/r", 1, head, "webhook")
        self.m.review_job = lambda *a: self.m.run_llm("t", "d", "diff")
        self.m.worker_once()
        c = self.m.db()
        state, attempts = c.execute("SELECT state, attempts FROM jobs WHERE head_sha=?",
                                    (head,)).fetchone()
        c.close()
        self.assertEqual("retry", state, "must never quarantine on an account condition")
        self.assertEqual(0, attempts, "the PR must not pay for the subscription")
        self.assertEqual(0, self.m.seats_available())
        self.assertGreater(self.m.RATE_LIMITED_UNTIL, real_time.time())

    def test_one_refusal_per_seat_when_all_are_spent(self):
        self.m.subprocess.run = self._runner({"runa", "runb", "runc"})
        with self.assertRaises(self.m.RateLimited):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(["runa", "runb", "runc"], self.calls,
                         "each seat tried exactly once - `exclude=tried` bounds the loop")

    # 3 ---------------------------------------------------------------------------------
    def test_seat_deadlines_are_independent(self):
        self.m.park(real_time.time() + 5000, seat="a")
        self.assertTrue(self.m.seat_parked("a"))
        self.assertFalse(self.m.seat_parked("b"))
        self.assertEqual(2, self.m.seats_available())
        self.assertEqual(0.0, self.m.all_parked_until(), "a free seat means the worker runs")
        self.assertEqual(0.0, self.m.RATE_LIMITED_UNTIL)

    def test_the_global_takes_the_EARLIEST_reopening_not_the_latest(self):
        """A latched global would wedge the worker for MAX_PARK_S after the short seat came
        back - which is why park() assigns instead of max()ing at the global level."""
        now = real_time.time()
        self.m.park(now + 6 * 3600, seat="a")
        self.m.park(now + 6 * 3600, seat="b")
        self.m.park(now + 900, seat="c")
        self.assertAlmostEqual(self.m.SEAT_PARKED_UNTIL["c"], self.m.RATE_LIMITED_UNTIL, delta=2)
        self.assertLess(self.m.RATE_LIMITED_UNTIL - now, 1000)

    # 5 ---------------------------------------------------------------------------------
    def test_a_refusal_with_no_budget_left_defers_instead_of_rotating(self):
        self._freeze()
        self.m.subprocess.run = self._runner({"runa"}, elapsed=580)  # 600s budget
        with self.assertRaises(self.m.RateLimited) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(["runa"], self.calls, "must not start seat b on 20s of budget")
        self.assertTrue(getattr(cm.exception, "deferred_for_budget", False))
        self.assertTrue(self.m.seat_parked("a"), "the refusing seat is still parked")
        self.assertFalse(self.m.seat_parked("b"), "and the untried seat is NOT")

    def test_the_budget_defer_is_still_free(self):
        """It raises RateLimited, so next_failure_state charges nothing. A sibling exception
        class here would land in worker_once's generic handler, be promoted to
        ExpensiveFailure, and quarantine on the second occurrence."""
        self._freeze()
        self.m.subprocess.run = self._runner({"runa"}, elapsed=580)
        try:
            self.m.run_llm("t", "d", "diff")
        except self.m.RateLimited as e:
            self.assertEqual(("retry", 3, 0), self.m.next_failure_state(e, 3, 0)[:3])
            self.assertFalse(self.m.is_budget_failure(e))
        else:
            self.fail("expected RateLimited")

    # 6 ---------------------------------------------------------------------------------
    def test_selection_is_sticky_not_round_robin(self):
        self.m.subprocess.run = self._runner(set())
        for _ in range(4):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(["runa"] * 4, self.calls, "healthy seat must be reused, not rotated")

    def test_a_reopened_seat_does_not_pull_the_rotation_back(self):
        """Sticky means it STAYS moved. Drifting back to seat A each time its 900s park lapsed
        would re-walk it into the same wall every 15 minutes - round-robin by another route."""
        self.m.subprocess.run = self._runner({"runa"})
        self.m.run_llm("t", "d", "diff")            # a refuses -> now on b
        self.m.SEAT_PARKED_UNTIL["a"] = 0.0         # a's window reopens
        self.calls.clear()
        self.m.subprocess.run = self._runner(set())
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(["runb"], self.calls)

    # 7 ---------------------------------------------------------------------------------
    def test_an_empty_seat_list_is_the_single_seat_path(self):
        m = load(tempfile.mkdtemp(), llm_kind="codex", llm_model="gpt-6.3-astra",
                 llm_fallback_model="", llm_sudo_user="")
        self.assertEqual(["default"], [s["name"] for s in m.SEATS])
        self.assertEqual("default", m.CURRENT_SEAT)
        self.assertEqual(0.0, m.all_parked_until())
        until = m.park(None)
        self.assertGreater(until, real_time.time())
        self.assertAlmostEqual(until, m.RATE_LIMITED_UNTIL, delta=1,
                               msg="one seat: the global IS that seat's deadline, as before")

    def test_the_synthetic_seat_carries_the_configured_sudo_user(self):
        m = load(tempfile.mkdtemp(), llm_kind="codex", llm_sudo_user="codexrun")
        self.assertEqual("codexrun", m.SEAT_BY_NAME["default"]["sudo_user"])

    # 8 ---------------------------------------------------------------------------------
    def test_park_state_is_deliberately_forgotten_on_restart(self):
        """In-memory ON PURPOSE. A restart re-probes one seat and re-parks it, costing a single
        refused call per spent seat, and main()'s startup recovery clears the deferred timers
        (`UPDATE jobs SET next_at=0 WHERE state='retry'`) so the queue is claimable at once.
        Persisting it would buy nothing and add a durability problem."""
        self.m.park(real_time.time() + 5000, seat="a")
        self.assertTrue(self.m.seat_parked("a"))
        fresh = load(self.tmp.name, llm_kind="codex", llm_seats=SEATS_3)
        self.assertFalse(fresh.seat_parked("a"), "a restart forgets the park")
        self.assertEqual(0.0, fresh.RATE_LIMITED_UNTIL)

    # 4 (name guard; the account_id guard needs sudo and is covered in SeatGuardTest) --
    def test_duplicate_seat_names_are_dropped_before_they_can_be_exported(self):
        m = load(tempfile.mkdtemp(), llm_kind="codex",
                 llm_seats=[{"name": "a", "sudo_user": "runa"},
                            {"name": "a", "sudo_user": "runb"},
                            {"name": "", "sudo_user": "runc"}])
        self.assertEqual(["a"], [s["name"] for s in m.SEATS],
                         "a duplicate series makes node_exporter reject the WHOLE textfile")

    def test_degraded_capacity_is_REPRESENTABLE_not_just_exported(self):
        """seats_total vs seats_distinct is the whole degradation signal, and it was dead:
        both were derived from the post-resolution list, so they were equal by construction and
        Phase 3's ReviewbotSeatsDegraded could never have fired. This fails on the old code."""
        m = load(tempfile.mkdtemp(), llm_kind="codex",
                 llm_seats=[{"name": "a", "sudo_user": "runa"},
                            {"name": "a", "sudo_user": "runb"},      # dropped: duplicate name
                            {"name": "c", "sudo_user": "runc"}])
        m.write_metrics()
        got = dict(line.split(" ", 1) for line in
                   pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8").splitlines())
        total = float(got['reviewbot_llm_seats_total{persona="test"}'])
        distinct = float(got['reviewbot_llm_seats_distinct{persona="test"}'])
        self.assertEqual(3.0, total, "total must be what was CONFIGURED")
        self.assertEqual(2.0, distinct, "distinct must be what is USABLE")
        self.assertLess(distinct, total, "the degradation signal must be able to be true")

    def _all_probes_fail(self):
        m = load(tempfile.mkdtemp(), llm_kind="codex", llm_seats=SEATS_3)
        self.calls = []

        def run(args, **kw):
            self.calls.append(list(args))
            return m.subprocess.CompletedProcess(args, 1, "", "sudo: unknown user")
        m.subprocess.run = run
        m.resolve_seats()
        return m

    def test_when_no_seat_passes_its_probe_none_is_handed_work(self):
        """Two wrong answers here, and the first fix shipped the second of them. Dropping every
        seat idles the reviewer silently forever; keeping them unchanged leaves them selectable,
        so the worker immediately picks one already known unreachable - and a broken seat raises
        an ordinary error, never RateLimited, so it never parks and the PR quarantines."""
        m = self._all_probes_fail()
        self.assertTrue(self.calls, "the probe must actually have run")
        self.assertEqual(0, m.seats_available(), "no seat may be selectable")
        self.assertIsNone(m.active_seat(), "the selector must not offer a known-bad seat")

    def test_that_parking_is_lossless_rather_than_a_quarantine(self):
        """Parking is chosen precisely because it is the path that consumes no attempt."""
        m = self._all_probes_fail()
        e = m.RateLimited("x", None)
        self.assertEqual(("retry", 4, 1), m.next_failure_state(e, 4, 1)[:3])
        self.assertGreater(m.RATE_LIMITED_UNTIL, real_time.time(),
                           "the worker's own gate must hold it off")

    def test_the_seats_are_kept_so_the_park_can_lapse_and_re_probe(self):
        """Dropped seats could never recover; parked ones come back on their own."""
        m = self._all_probes_fail()
        self.assertEqual(["a", "b", "c"], [s["name"] for s in m.SEATS])
        for name in ("a", "b", "c"):
            m.SEAT_PARKED_UNTIL[name] = 0.0
        self.assertEqual(3, m.seats_available(), "recovery needs no restart")

    def test_seat_home_defaults_to_the_users_home_but_can_be_overridden(self):
        """A seat provisioned by hand does not necessarily live at /home/<user> — the third
        licence sat at /home/c4/.codex-seat3 before it had a user. With the path hard-coded
        such a seat is not merely awkward, it is UNEXPRESSIBLE, and the credential scan then
        fails at a path that does not exist, which fails open."""
        m = load(tempfile.mkdtemp(), llm_kind="codex",
                 llm_seats=[{"name": "a", "sudo_user": "runa"},
                            {"name": "b", "sudo_user": "runb", "home": "/home/c4/.codex-seat3"}])
        self.assertEqual("/home/runa", m.seat_home("a"))
        self.assertEqual("/home/c4/.codex-seat3", m.seat_home("b"))

    def test_the_credential_scan_uses_the_seats_home(self):
        m = load(tempfile.mkdtemp(), llm_kind="codex", llm_model="gpt-6.3-astra",
                 llm_fallback_model="",
                 llm_seats=[{"name": "a", "sudo_user": "runa", "home": "/srv/seat-a"}])
        seen = []
        answer = json.dumps({"summary": "s", "findings": []})

        def run(args, **kw):
            CP = m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            seen.append(list(args))
            verb = args[4]
            if verb == "mktemp":
                return CP(args, 0, "/tmp/reviewbot-llm-a\n", "")
            if verb.startswith("HOME="):
                return CP(args, 0, "", "")
            if verb == "cat":
                return CP(args, 0, "{}" if args[5].endswith("auth.json") else answer, "")
            return CP(args, 0, "", "")
        m.subprocess.run = run
        m.run_llm("t", "d", "diff")
        scan = [c for c in seen if c[4] == "cat" and c[5].endswith("auth.json")]
        self.assertEqual(["/srv/seat-a/.codex/auth.json"], [c[5] for c in scan])
        home = [c for c in seen if c[4].startswith("HOME=")]
        self.assertEqual("HOME=/srv/seat-a", home[0][4], "the model run must get the same HOME")

    def test_an_unreadable_credential_file_is_COUNTED_not_silently_skipped(self):
        """The scan had no else-branch: an unreadable auth.json made it a no-op that looked
        exactly like a scan which ran and found nothing, while the output went out anyway."""
        m = load(tempfile.mkdtemp(), llm_kind="codex", llm_model="gpt-6.3-astra",
                 llm_fallback_model="", llm_seats=[{"name": "a", "sudo_user": "runa"}])
        answer = json.dumps({"summary": "s", "findings": []})

        def run(args, **kw):
            CP = m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            verb = args[4]
            if verb == "mktemp":
                return CP(args, 0, "/tmp/reviewbot-llm-a\n", "")
            if verb.startswith("HOME="):
                return CP(args, 0, "", "")
            if verb == "cat":
                if args[5].endswith("auth.json"):
                    return CP(args, 1, "", "cat: No such file")   # unreadable
                return CP(args, 0, answer, "")
            return CP(args, 0, "", "")
        m.subprocess.run = run
        m.run_llm("t", "d", "diff")                      # must still succeed
        c = m.db()
        val = c.execute("SELECT v FROM meta WHERE k='llm_credscan_skipped_total'").fetchone()
        c.close()
        self.assertIsNotNone(val, "a skipped scan must leave a trace")
        self.assertEqual(1.0, float(val[0]))

    def test_the_budget_defer_note_does_not_claim_a_long_wait(self):
        """`waiting until <reset>` describes the REFUSING seat. Printing it when another seat is
        free sends an operator hunting a multi-hour window for a 60-second backoff."""
        e = self.m.RateLimited("upstream text", real_time.time() + 5000)
        e.seat = "a"
        e.deferred_for_budget = True
        note = self.m.fail_note(e)
        self.assertIn("retrying shortly", note)
        self.assertIn("[seat: a]", note)
        self.assertNotIn("waiting until", note)
        self.assertIn("no attempt consumed", note)
        self.assertIn("rate-limited", note, "the runbook greps for this")
        self.assertFalse(note.startswith("ambiguous POST"))
        self.assertLess(len(note), 320)

    def test_the_ordinary_park_note_is_unchanged(self):
        e = self.m.RateLimited("upstream text", None)
        self.assertTrue(self.m.fail_note(e).startswith(
            "subscription rate-limited, waiting until "))

    def _meta(self, key):
        c = self.m.db()
        row = c.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        c.close()
        return float(row[0]) if row else 0.0

    def test_the_seat_that_produced_the_review_is_the_one_credited(self):
        """Counting successes per seat is the ONLY way to tell a seat that is merely busy from
        one that can never serve. Sticky selection reaches a seat only when the stickier ones
        are spent, so an unusable seat emits nothing at all until the estate needs it."""
        self.m.subprocess.run = self._runner({"runa"})      # a refuses, b serves
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(0.0, self._meta("seat_reviews_total.a"),
                         "a refused; it must not be credited with a review")
        self.assertEqual(1.0, self._meta("seat_reviews_total.b"))
        self.assertEqual(1.0, self._meta("seat_parks_total.a"))
        self.assertEqual(0.0, self._meta("seat_parks_total.b"))

    def test_a_seat_that_only_ever_parks_is_credited_with_nothing(self):
        """The shape of an account with no Codex entitlement: tried, parked, served nothing."""
        self.m.subprocess.run = self._runner({"runa", "runb", "runc"})
        with self.assertRaises(self.m.RateLimited):
            self.m.run_llm("t", "d", "diff")
        for name in ("a", "b", "c"):
            self.assertEqual(1.0, self._meta(f"seat_parks_total.{name}"))
            self.assertEqual(0.0, self._meta(f"seat_reviews_total.{name}"))

    def test_a_busy_seat_accrues_BOTH_counters(self):
        """The discriminating case. A busy estate parks seats constantly, so parking alone
        cannot be the alert signal - the healthy seat must show successes too."""
        self.m.subprocess.run = self._runner({"runa"})
        for _ in range(3):
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(1.0, self._meta("seat_parks_total.a"), "a parked once, then rotation left it")
        self.assertEqual(3.0, self._meta("seat_reviews_total.b"), "b did the work")

    def test_both_per_seat_counters_reach_the_textfile_including_zeros(self):
        """Zero is the signal for the never-serves rule, so an omitted series would make the
        expression unable to match rather than merely quiet."""
        self.m.subprocess.run = self._runner({"runa"})
        self.m.run_llm("t", "d", "diff")
        self.m.write_metrics()
        got = dict(line.split(" ", 1) for line in
                   pathlib.Path(self.m.CFG["textfile"]).read_text(encoding="utf-8").splitlines())
        self.assertEqual(0.0, float(got['reviewbot_llm_seat_reviews_total{persona="test",seat="a"}']))
        self.assertEqual(1.0, float(got['reviewbot_llm_seat_reviews_total{persona="test",seat="b"}']))
        self.assertEqual(0.0, float(got['reviewbot_llm_seat_reviews_total{persona="test",seat="c"}']),
                         "an untried seat must still export a zero")
        self.assertEqual(1.0, float(got['reviewbot_llm_seat_parks_total{persona="test",seat="a"}']))

    def test_the_seat_series_reach_the_textfile(self):
        self.m.park(real_time.time() + 300, seat="b")
        m = self.m
        m.write_metrics()
        got = dict(line.split(" ", 1) for line in
                   pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8").splitlines())
        self.assertEqual(3.0, float(got['reviewbot_llm_seats_total{persona="test"}']))
        self.assertEqual(3.0, float(got['reviewbot_llm_seats_distinct{persona="test"}']))
        self.assertEqual(2.0, float(got['reviewbot_llm_seats_available{persona="test"}']))
        self.assertEqual(1.0, float(got['reviewbot_llm_seat_parked{persona="test",seat="b"}']))
        # 0, not absent: Phase 3's `seat_parked == 1 for: 30m` needs zeros to RESOLVE.
        self.assertEqual(0.0, float(got['reviewbot_llm_seat_parked{persona="test",seat="a"}']))
        self.assertIn('reviewbot_llm_active_seat_info{persona="test",seat="a"}', got)
        self.assertIn('reviewbot_llm_seat_switches_total{persona="test"}', got)


class IsolatedSeatUserTest(unittest.TestCase):
    """CHARACTERISATION of the llm_sudo_user path, which had NO coverage at all.

    `llm_sudo_user` is "" in BASE_CFG and in CodexLimitParkTest, so until this class existed
    nothing exercised wrap_sudo, the isolated mktemp, the `cat` of the model's answer, the
    credential scan, or the `rm -rf` cleanup — the five places that bind a review to ONE OS
    user, and therefore the five that a multi-seat refactor can silently break. These tests
    assert the CURRENT behaviour so that a change to it has to be deliberate.

    The fake dispatches on argv POSITION, not on path strings: out_file is built with
    os.path.join, which is backslash-joined when the suite runs on Windows, so matching on a
    literal "/tmp/..." substring would silently classify every call as the same branch."""

    ANSWER = json.dumps({"summary": "s", "findings": []})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra",
                      llm_fallback_model="", llm_sudo_user="codexrun")
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.calls = []

    def _fake_run(self, auth_json='{"tokens":{"account_id":"acct-A"}}'):
        def run(args, **kw):
            self.calls.append(list(args))
            CP = self.m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            verb = args[4]
            if verb == "mktemp":
                return CP(args, 0, "/tmp/reviewbot-llm-AAAAAA\n", "")
            if verb.startswith("HOME="):
                return CP(args, 0, "", "")          # the model run itself
            if verb == "cat":
                if args[5].endswith("auth.json"):
                    return CP(args, 0, auth_json, "")
                return CP(args, 0, self.ANSWER, "")  # the answer file
            if verb == "rm":
                return CP(args, 0, "", "")
            return CP(args, 0, "", "")
        return run

    def _sudo_calls(self, verb_pred):
        return [c for c in self.calls if c[0] == "sudo" and verb_pred(c[4])]

    def test_the_model_runs_as_the_isolated_user_with_its_own_HOME(self):
        self.m.subprocess.run = self._fake_run()
        self.m.run_llm("t", "d", "diff")
        model = self._sudo_calls(lambda v: v.startswith("HOME="))
        self.assertEqual(1, len(model))
        self.assertEqual(["sudo", "-n", "-u", "codexrun", "HOME=/home/codexrun"], model[0][:5])

    def test_the_answer_is_read_from_the_isolated_tmpdir_not_the_workdir(self):
        """The out dir is 0700 and owned by the isolated user; c4 never opens it directly."""
        self.m.subprocess.run = self._fake_run()
        self.m.run_llm("t", "d", "diff")
        answer = self._sudo_calls(lambda v: v == "cat")
        answer = [c for c in answer if not c[5].endswith("auth.json")]
        self.assertEqual(1, len(answer))
        self.assertIn("reviewbot-llm-AAAAAA", answer[0][5],
                      "the answer must come from the mktemp'd dir, not the service workdir")

    def test_the_credential_scan_reads_the_SAME_user_that_produced_the_output(self):
        """THE one that matters for rotation. Asserted on the argv, not the return value: a
        scan of the WRONG seat's auth.json still exits 0 and still finds nothing, so a
        return-value assertion passes while the protection is gone."""
        self.m.subprocess.run = self._fake_run()
        self.m.run_llm("t", "d", "diff")
        model = self._sudo_calls(lambda v: v.startswith("HOME="))[0]
        scan = [c for c in self._sudo_calls(lambda v: v == "cat") if c[5].endswith("auth.json")]
        self.assertEqual(1, len(scan))
        self.assertEqual(model[3], scan[0][3], "scan ran as a different user than the model")
        self.assertEqual("/home/codexrun/.codex/auth.json", scan[0][5])

    def test_credential_material_in_the_output_is_refused(self):
        """The scan is the reason the isolated user exists: model output is about to be
        posted publicly, so a token appearing in it must fail the review, not publish."""
        token = "x" * 40
        answer = json.dumps({"summary": "leak " + token, "findings": []})
        self.__class__.ANSWER = answer
        self.addCleanup(setattr, self.__class__, "ANSWER",
                        json.dumps({"summary": "s", "findings": []}))
        self.m.subprocess.run = self._fake_run(
            auth_json=json.dumps({"tokens": {"access_token": token}}))
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertIn("credential material", str(cm.exception))

    def test_the_tmpdir_is_cleaned_up_as_the_isolated_user(self):
        self.m.subprocess.run = self._fake_run()
        self.m.run_llm("t", "d", "diff")
        rm = self._sudo_calls(lambda v: v == "rm")
        self.assertEqual(1, len(rm))
        self.assertEqual("codexrun", rm[0][3])
        self.assertIn("reviewbot-llm-AAAAAA", rm[0][6])


class RateLimitNoteDetailTest(unittest.TestCase):
    """The park note must carry the UPSTREAM refusal, not just our own wait.

    2026-09-15: the codex persona parked 46 times over 11h36m holding 7 PRs, and the only
    record of why was the fixed string `waiting until ~15m` — `journalctl -u reviewbot |
    grep -E 'usage limit|credits|weekly'` over the whole episode returns nothing. A
    15-minute blip and a spent weekly window render identically, so telling them apart
    needed a live probe against the CLI. The PREVIOUS episode's text survived only because
    the pre-park code billed it as an ordinary failure and stored it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_the_upstream_text_reaches_the_note(self):
        note = self.m.fail_note(self.m.RateLimited(REAL_LIMIT_TEXT, None))
        self.assertIn("upstream:", note)
        self.assertIn("session limit", note)

    def test_the_prefix_is_unchanged_so_the_note_prefix_queries_still_match(self):
        """enqueue(), worker() and retire_closed_quarantines() match jobs.note by PREFIX
        (`NOT LIKE 'ambiguous POST%'`) and --requeue uses .startswith, so the leading text is
        load-bearing: prepending the upstream detail would reclassify the row."""
        note = self.m.fail_note(self.m.RateLimited(REAL_LIMIT_TEXT, None))
        self.assertTrue(note.startswith("subscription rate-limited, waiting until "))
        self.assertFalse(note.startswith("ambiguous POST"))

    def test_the_park_duration_wording_is_preserved(self):
        """`~15m` is DEFAULT_PARK_S, NOT a parsed reset — it is what says the window is
        UNKNOWN rather than known and close."""
        note = self.m.fail_note(self.m.RateLimited(REAL_LIMIT_TEXT, None))
        self.assertIn(f"~{self.m.DEFAULT_PARK_S // 60}m", note)
        self.assertIn("no attempt consumed", note)

    def test_a_parsed_reset_still_renders_its_wall_clock_time(self):
        at = real_time.time() + 3600
        note = self.m.fail_note(self.m.RateLimited(REAL_LIMIT_TEXT, at))
        self.assertIn(real_time.strftime("%H:%M UTC", real_time.gmtime(at)), note)

    def test_the_detail_is_bounded_and_single_line(self):
        """It goes to the journal AND to jobs.note. Unbounded multi-line stderr is how the
        journal filled with argv dumps before fail_note existed."""
        note = self.m.fail_note(self.m.RateLimited("x\ny\n" + "z" * 5000, None))
        self.assertNotIn("\n", note)
        self.assertLess(len(note), 320)

    def test_it_still_consumes_no_attempt(self):
        """The note is telemetry; it must not disturb the policy it describes."""
        e = self.m.RateLimited(REAL_LIMIT_TEXT, None)
        self.assertEqual(("retry", 4, 1), self.m.next_failure_state(e, 4, 1)[:3])


class ModelPinStampTest(unittest.TestCase):
    """llm_primary_failed_total / llm_fallback_used_total describe exactly ONE pin.

    2026-09-16: reviewer-1's textfile still read 363 == 363 — the signature of a primary
    failing every single call — 23 h and 103 clean reviews after the repoint that retired the
    exhausted `claude-fable-5` pin which actually produced them. ReviewbotPrimaryModelDown
    reads increase()[6h] and was never fooled; the human reading the raw textfile was, and
    that is what gets read first."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, llm_model="old-pin")

    def _emit(self):
        self.m.write_metrics()
        return dict(line.split(" ", 1) for line in
                    pathlib.Path(self.m.CFG["textfile"])
                    .read_text(encoding="utf-8").splitlines())

    def _meta(self):
        c = self.m.db()
        rows = dict(c.execute("SELECT k,v FROM meta WHERE k LIKE 'llm_%'"))
        c.close()
        return rows

    def test_a_first_sight_stamp_does_not_discard_history(self):
        """On a host that predates the stamp we cannot know which pin the totals belong to,
        and the counter is the only record there is — so seed, do not delete."""
        self.m.bump_meta("llm_primary_failed_total", 363)
        self.m.bump_meta("llm_fallback_used_total", 363)
        self._emit()
        meta = self._meta()
        self.assertEqual(363.0, float(meta["llm_primary_failed_total"]))
        self.assertEqual(363.0, float(meta["llm_fallback_used_total"]))
        self.assertEqual("old-pin", meta["llm_model_stamp"])

    def test_an_unchanged_pin_leaves_the_counters_alone(self):
        self.m.bump_meta("llm_primary_failed_total", 5)
        self._emit()
        self._emit()
        self.assertEqual(5.0, float(self._meta()["llm_primary_failed_total"]))

    def test_a_changed_pin_resets_both_counters(self):
        self.m.bump_meta("llm_primary_failed_total", 363)
        self.m.bump_meta("llm_fallback_used_total", 363)
        self._emit()                               # seeds the stamp at old-pin
        self.m.CFG["llm_model"] = "new-pin"
        self._emit()                               # observes the change
        meta = self._meta()
        self.assertEqual(0.0, float(meta["llm_primary_failed_total"]))
        self.assertEqual(0.0, float(meta["llm_fallback_used_total"]))
        self.assertEqual("new-pin", meta["llm_model_stamp"])

    def test_unrelated_counters_survive_a_pin_change(self):
        """Only the two MODEL-scoped counters reset. llm_failures_total counts whole reviews
        and says nothing about which model was asked."""
        self.m.bump_meta("llm_failures_total", 9)
        self.m.bump_meta("llm_timeouts_total", 4)
        self._emit()
        self.m.CFG["llm_model"] = "new-pin"
        self._emit()
        meta = self._meta()
        self.assertEqual(9.0, float(meta["llm_failures_total"]))
        self.assertEqual(4.0, float(meta["llm_timeouts_total"]))

    def test_the_pin_is_named_in_the_textfile(self):
        got = self._emit()
        keys = [k for k in got if k.startswith("reviewbot_llm_primary_model_info")]
        self.assertEqual(1, len(keys))
        self.assertIn('model="old-pin"', keys[0])
        self.assertEqual(1.0, float(got[keys[0]]))

    def test_an_unset_pin_is_named_explicitly_rather_than_blank(self):
        """An empty llm_model means the ACCOUNT DEFAULT, a distinct state from any named
        model; a blank label value would read as a missing one."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = load(tmp.name, llm_model="")
        m.write_metrics()
        text = pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8")
        self.assertIn('model="(account default)"', text)

    def test_a_seeded_stamp_reports_its_counters_as_UNattributable(self):
        """THE reviewer-1 case (reviewer-claude, round 1 of ailab#742): 363/363 accumulated
        under a pin that has ALREADY been repointed away from. Seeding without resetting is
        correct — they are not the new pin's failures and must not be deleted on a guess — but
        naming the current pin beside them would assert opus produced failures it never did."""
        self.m.bump_meta("llm_primary_failed_total", 363)
        self.m.bump_meta("llm_fallback_used_total", 363)
        got = self._emit()
        self.assertEqual(0.0, float(got['reviewbot_llm_counters_pin_scoped{persona="test"}']),
                         "seeded stamp must not claim the counters belong to the current pin")
        self.assertEqual(363.0, float(got['reviewbot_llm_primary_failed_total{persona="test"}']),
                         "and must not delete them either")

    def test_an_observed_repoint_makes_the_counters_attributable(self):
        self.m.bump_meta("llm_primary_failed_total", 363)
        self._emit()                               # seeds at old-pin
        self.m.CFG["llm_model"] = "new-pin"
        got = self._emit()                         # observes the change
        self.assertEqual(1.0, float(got['reviewbot_llm_counters_pin_scoped{persona="test"}']))
        self.assertEqual(0.0, float(got['reviewbot_llm_primary_failed_total{persona="test"}']),
                         "counters reset, so they now genuinely describe the named pin")

    def test_attributability_survives_restarts_once_observed(self):
        """The flag is durable in `meta`, not in-process: a restart must not silently downgrade
        an attributable counter back to 'may predate the pin'."""
        self._emit()
        self.m.CFG["llm_model"] = "new-pin"
        self._emit()
        fresh = load(self.tmp.name, llm_model="new-pin")   # same DB, new module object
        fresh.write_metrics()
        text = pathlib.Path(fresh.CFG["textfile"]).read_text(encoding="utf-8")
        self.assertIn('reviewbot_llm_counters_pin_scoped{persona="test"} 1', text)

    def test_a_pin_carrying_a_quote_cannot_break_the_whole_textfile(self):
        """node_exporter rejects the ENTIRE file on one malformed line, so an unescaped label
        value would delete every reviewbot metric on the host — the trap the repo label below
        it was escaped for."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = load(tmp.name, llm_model='ev"il')
        m.write_metrics()
        text = pathlib.Path(m.CFG["textfile"]).read_text(encoding="utf-8")
        self.assertIn(r'model="ev\"il"', text)


# ── claude seats (plans/2026-09-18-claude-seat-rotation-plan.md, PR 1) ────────────────────────
# Captured at IMPORT, before any test runs: `self.m.subprocess` IS the stdlib module, so every
# `self.m.subprocess.run = fake` above rebinds subprocess.run for the whole process and no test
# restores it. The two tests below that spawn a real child must reach the real function.
_REAL_RUN = subprocess.run
CLAUDE_USAGE_PY = SRC.parent / "claude-usage.py"
CODEX_USAGE_PY = SRC.parent / "codex-usage.py"
CLAUDE_SEAT_SH = SRC.parent / "claude-seat.sh"
CLAUDE_SEATS = [{"name": "a", "sudo_user": "runa"},
                {"name": "b", "sudo_user": "runb"},
                {"name": "c", "sudo_user": "runc"}]
# The envelope the claude CLI returned on reviewer-1 on 2026-09-18 (exit 1, api_error_status
# 429) — ACCOUNT-scoped, so it must park the seat and move on.
CLAUDE_WEEKLY_ENVELOPE = json.dumps({
    "type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
    "result": "You've hit your weekly limit · resets Sep 19, 8pm (UTC)",
    "usage": {"output_tokens": 0}})
# The 2026-09-10 Fable wording — MODEL-scoped, so today's answer is the same-seat fallback.
CLAUDE_FABLE_ENVELOPE = json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "result": "You're out of usage credits. Run /usage-credits to keep using Fable 5 or "
              "/model to switch models.",
    "usage": {"output_tokens": 0}})


def _review_envelope(summary="s"):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": json.dumps({"summary": summary, "findings": []}),
                       "usage": {"output_tokens": 7}})


class ClaudeSeatTest(unittest.TestCase):
    """The claude persona under the seat rotation reviewer-2 already runs.

    2026-09-18: reviewer-1's ONE account hit its weekly limit and the persona idled for 21 h
    with 9 jobs queued while reviewer-2 held 7 merge-blocked PRs waiting for the claude
    verdict. The rotation, the lossless park and the sticky selection are kind-agnostic and
    are CHARACTERISED here rather than re-tested; what is new for claude is (1) the seat's
    credential reaching the CLI through a wrapper in the seat's own HOME, (2) resolve_seats()
    learning claude identities from the usage probe, and (3) the pre-post credential scan
    covering the claude token.

    The fake dispatches on argv POSITION, like IsolatedSeatUserTest: the out paths are
    os.path.join'd and backslashed when the suite runs on Windows."""

    WRAPPER = "/usr/local/lib/reviewbot/claude-seat.sh"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, llm_kind="claude", llm_model="fable",
                      llm_fallback_model="opus", llm_cmd=[self.WRAPPER], llm_sudo_user="",
                      llm_seats=CLAUDE_SEATS)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.calls, self.models_run = [], []
        self.answer = _review_envelope()

    def _runner(self, refusing=(), fable_limited=(), tokens=None, creds=None, identities=None,
                unreachable=(), probe_broken=(), broken=None, cat_hangs=()):
        """`tokens` maps user -> the text of <home>/.claude/oauth-token; `creds` maps user ->
        the text of <home>/.claude/.credentials.json. A user in neither has NO readable
        credential. `identities` maps user -> account uuid the usage probe reports. `broken`
        maps user -> the `result` text of a non-limit failure (exit 1 on every model).
        `cat_hangs`: users whose credential read times out (aux_run turns that into an
        ordinary RuntimeError)."""
        tokens, creds = tokens or {}, creds or {}
        identities, broken = identities or {}, broken or {}

        def run(args, **kw):
            self.calls.append(list(args))
            CP = self.m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            user, verb = args[3], args[4]
            if verb == "true":
                return CP(args, 1 if user in unreachable else 0, "", "")
            if verb == "mktemp":
                return CP(args, 0, f"/tmp/reviewbot-llm-{user}\n", "")
            if verb.startswith("HOME="):
                if args[5] == self.m.USAGE_PROBE:
                    if user in probe_broken:
                        return CP(args, 1, "", "boom")
                    acct = identities.get(user)
                    doc = {"ok": bool(acct), "error": "" if acct else "no credential",
                           "account": ({"uuid": acct, "email": f"{user}@example.test",
                                        "plan": "max"} if acct else {}),
                           "limits": []}
                    return CP(args, 0, json.dumps(doc), "")
                model = args[args.index("--model") + 1] if "--model" in args else ""
                self.models_run.append((user, model))
                if user in refusing:
                    return CP(args, 1, CLAUDE_WEEKLY_ENVELOPE, "")
                if user in fable_limited and model == "fable":
                    return CP(args, 1, CLAUDE_FABLE_ENVELOPE, "")
                if user in broken:
                    return CP(args, 1, json.dumps({"type": "result", "subtype": "success",
                                                   "is_error": True, "result": broken[user]}), "")
                return CP(args, 0, self.answer, "")
            if verb == "cat":
                path = args[5]
                if user in cat_hangs:
                    raise self.m.subprocess.TimeoutExpired(args, kw.get("timeout", 1))
                if path.endswith("oauth-token") and user in tokens:
                    return CP(args, 0, tokens[user] + "\n", "")
                if path.endswith(".credentials.json") and user in creds:
                    return CP(args, 0, creds[user], "")
                return CP(args, 1, "", "cat: No such file or directory")
            return CP(args, 0, "", "")
        return run

    def _sudo(self, pred):
        return [c for c in self.calls if c[0] == "sudo" and pred(c)]

    # ---- characterisation: the rotation is kind-agnostic ------------------------------------
    def test_a_weekly_limit_on_seat_a_rotates_to_b_and_parks_a(self):
        """CHARACTERISATION. The claude envelope carries the account-scoped text in `result`;
        llm_error_text() surfaces it, RATE_LIMIT_RE parks the seat, run_llm moves on."""
        self.m.subprocess.run = self._runner(refusing={"runa"},
                                             tokens={"runa": "T" * 40, "runb": "U" * 40})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable")], self.models_run)
        self.assertTrue(self.m.seat_parked("a"))
        self.assertFalse(self.m.seat_parked("b"))
        self.assertEqual("b", self.m.CURRENT_SEAT)

    def test_a_fable_limit_moves_to_the_next_seat_on_the_same_tier(self):
        """PR 2 (the ladder): a MODEL-scoped refusal parks that SEAT+TIER pair and moves to the
        next seat on the SAME tier - the account still serves fable elsewhere - instead of
        dropping to the fallback pin on the exhausted seat as PR 1 characterised. The legacy
        pin pair (llm_model + llm_fallback_model) is the ladder here: [fable, opus]."""
        self.m.subprocess.run = self._runner(fable_limited={"runa"},
                                             tokens={"runa": "T" * 40, "runb": "U" * 40})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable")], self.models_run)
        self.assertTrue(self.m.model_parked("a", "fable"))
        self.assertFalse(self.m.seat_parked("a"), "a model limit is not an account limit")
        self.assertEqual(("b", "fable"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))

    def test_the_model_runs_through_the_wrapper_as_the_seat_user_with_its_HOME(self):
        """The token can only reach the CLI from inside the seat's HOME (sudo resets the
        environment), so the entry point must be the wrapper, run as that user, with HOME set."""
        self.m.subprocess.run = self._runner(tokens={"runa": "T" * 40})
        self.m.run_llm("t", "d", "diff")
        model = self._sudo(lambda c: c[4].startswith("HOME=") and c[5] == self.WRAPPER)
        self.assertEqual(1, len(model))
        self.assertEqual(["sudo", "-n", "-u", "runa", "HOME=/home/runa", self.WRAPPER, "-p"],
                         model[0][:7])
        self.assertEqual("fable", model[0][model[0].index("--model") + 1])

    # ---- resolve_seats(): claude identities come from the usage probe -------------------------
    def test_two_seats_on_one_account_collapse_to_one(self):
        """Rotating inside one account is the doomed-retry loop the park prevents. The codex
        path reads tokens.account_id; the claude path has no such file, so identity is the
        profile's account uuid, obtained the only way the service user may: by running the
        probe AS the seat."""
        self.m.subprocess.run = self._runner(identities={"runa": "acct-1", "runb": "acct-1",
                                                         "runc": "acct-2"})
        self.m.resolve_seats()
        self.assertEqual(["a", "c"], [s["name"] for s in self.m.SEATS])
        self.assertEqual(3, self.m.SEATS_CONFIGURED, "configured stays 3: that gap IS the alert")

    def test_a_seat_that_cannot_be_sudoed_to_is_dropped(self):
        self.m.subprocess.run = self._runner(identities={"runa": "acct-1", "runb": "acct-2",
                                                         "runc": "acct-3"},
                                             unreachable={"runb"})
        self.m.resolve_seats()
        self.assertEqual(["a", "c"], [s["name"] for s in self.m.SEATS])

    def test_a_failed_probe_keeps_the_seat_with_an_unknown_identity(self):
        """Unknown is not "the same as another unknown": b stays, while c (a real duplicate of
        a) still collapses."""
        self.m.subprocess.run = self._runner(identities={"runa": "acct-1", "runc": "acct-1"},
                                             probe_broken={"runb"})
        self.m.resolve_seats()
        self.assertEqual(["a", "b"], [s["name"] for s in self.m.SEATS])

    def test_the_identity_probe_runs_as_the_seat_with_its_HOME(self):
        self.m.subprocess.run = self._runner(identities={"runa": "1", "runb": "2", "runc": "3"})
        self.m.resolve_seats()
        probes = self._sudo(lambda c: c[4].startswith("HOME=") and c[5] == self.m.USAGE_PROBE)
        self.assertEqual([["sudo", "-n", "-u", u, f"HOME=/home/{u}", self.m.USAGE_PROBE]
                          for u in ("runa", "runb", "runc")], probes)

    # ---- the pre-post credential scan covers the claude token -------------------------------
    def test_the_scan_reads_the_seat_token_as_the_SAME_user_that_ran_the_model(self):
        self.m.subprocess.run = self._runner(tokens={"runa": "T" * 40})
        self.m.run_llm("t", "d", "diff")
        model = self._sudo(lambda c: c[4].startswith("HOME=") and c[5] == self.WRAPPER)[0]
        scan = self._sudo(lambda c: c[4] == "cat" and c[5].endswith("oauth-token"))
        self.assertEqual(1, len(scan))
        self.assertEqual(model[3], scan[0][3], "scan ran as a different user than the model")
        self.assertEqual("/home/runa/.claude/oauth-token", scan[0][5])

    def test_the_seat_token_in_the_output_is_refused(self):
        token = "T" * 40
        self.answer = _review_envelope(summary="leak " + token)
        self.m.subprocess.run = self._runner(tokens={"runa": token})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertIn("credential material", str(cm.exception))

    def test_a_credentials_json_login_is_scanned_when_there_is_no_token_file(self):
        """A seat provisioned by browser login instead of a token file keeps its credential in
        .credentials.json; both of its tokens must be scanned for. (The single-seat service
        user is NOT scanned - it has no isolated credential, and --disallowedTools is its
        protection, unchanged.)"""
        refresh = "R" * 40
        self.answer = _review_envelope(summary="leak " + refresh)
        self.m.subprocess.run = self._runner(creds={"runa": json.dumps(
            {"claudeAiOauth": {"accessToken": "A" * 40, "refreshToken": refresh}})})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertIn("credential material", str(cm.exception))

    def _skipped(self):
        c = self.m.db()
        v = c.execute("SELECT v FROM meta WHERE k='llm_credscan_skipped_total'").fetchone()
        c.close()
        return float(v[0]) if v else 0.0

    def test_no_readable_credential_counts_a_skipped_scan_and_still_posts(self):
        """The same visibility rule as codex: "I could not check" must be counted, never
        silent, and must not block the review (mistake prevention, not a boundary)."""
        self.m.subprocess.run = self._runner()
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(1.0, self._skipped())

    def test_an_empty_token_file_falls_through_to_the_browser_login_scan(self):
        """codex review of PR 1: a readable-but-empty oauth-token used to end the scan with
        nothing to look for and nothing counted - the browser login beside it went unscanned.
        Same fall-through as claude-usage.py's read_credential()."""
        refresh = "R" * 40
        self.answer = _review_envelope(summary="leak " + refresh)
        self.m.subprocess.run = self._runner(tokens={"runa": ""}, creds={"runa": json.dumps(
            {"claudeAiOauth": {"accessToken": "A" * 40, "refreshToken": refresh}})})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertIn("credential material", str(cm.exception))

    def test_an_empty_token_file_and_no_login_is_a_counted_skip(self):
        self.m.subprocess.run = self._runner(tokens={"runa": ""})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(1.0, self._skipped())

    def test_a_token_in_failure_text_is_redacted_from_the_error_and_the_journal(self):
        """codex review of PR 1: the scan covered only SUCCESSFUL output. A failing run's
        stdout/stderr goes through llm_error_text() into the exception and the journal (which
        ships to Loki), and a CLI that echoes a malformed credential in its error - as Python's
        own header validation does - would post it there. Every error path must be scrubbed."""
        token = "T" * 40
        logged = []
        self.m.log = lambda *a: logged.append(" ".join(str(x) for x in a))
        self.m.subprocess.run = self._runner(tokens={"runa": token},
                                             broken={"runa": "API Error: 401 bad token " + token})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIn(token, str(cm.exception))
        self.assertIn("<redacted>", str(cm.exception))
        self.assertEqual([], [ln for ln in logged if token in ln],
                         "the seat token reached the journal")

    def test_an_unreadable_credential_withholds_the_failure_text_instead_of_publishing_it(self):
        """reviewer-codex on ailab#777: the first cut read the secrets lazily, on the error
        path, with the budget that was left - and when that read failed it cached an empty
        list and returned the ORIGINAL text, i.e. it failed open precisely when a near-deadline
        run had spent the budget. The secrets are now read BEFORE the model runs, and a read
        that fails withholds the diagnostic rather than publishing it unscrubbed."""
        token = "T" * 40
        logged = []
        self.m.log = lambda *a: logged.append(" ".join(str(x) for x in a))
        self.m.subprocess.run = self._runner(tokens={"runa": token}, cat_hangs={"runa"},
                                             broken={"runa": "API Error: 401 bad token " + token})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIn(token, str(cm.exception))
        self.assertIn("withheld", str(cm.exception))
        self.assertEqual([], [ln for ln in logged if token in ln],
                         "the seat token reached the journal")

    def test_a_withheld_diagnostic_still_parks_on_a_rate_limit(self):
        """Classification and the reset parse must read the RAW text: withholding it from the
        exception is a publication decision, and must not turn a park into an ordinary
        failure that bills the PR an attempt."""
        self.m.subprocess.run = self._runner(refusing={"runa", "runb", "runc"},
                                             cat_hangs={"runa", "runb", "runc"})
        with self.assertRaises(self.m.RateLimited) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertTrue(self.m.seat_parked("a"))
        self.assertIn("withheld", str(cm.exception))
        self.assertNotIn("weekly limit", str(cm.exception))


def _load_probe(path=None, name="claude_usage_under_test"):
    spec = importlib.util.spec_from_file_location(name, path or CLAUDE_USAGE_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _jwt(claims):
    """An unsigned JWT-shaped token: the probe reads claims, it never verifies."""
    import base64
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")
    return enc({"alg": "RS256", "typ": "JWT"}) + "." + enc(claims) + ".sig"


# What `codex app-server` answered account/rateLimits/read with on reviewer-2, 2026-09-19
# (codex-cli 0.153.4), seat codexrun.
CODEX_RATE_LIMITS = {
    "rateLimits": {"limitId": "codex", "limitName": None,
                   "primary": {"usedPercent": 97, "windowDurationMins": 10080, "resetsAt": 1790143563},
                   "secondary": None,
                   "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                   "individualLimit": None, "spendControlReached": False, "planType": "pro",
                   "rateLimitReachedType": None},
    "rateLimitsByLimitId": {"codex": {"limitId": "codex"}},
    "rateLimitResetCredits": {"availableCount": 0, "credits": []},
    "accountId": "cfdea639-03a7-4690-9a8b-eaa4566d5063", "rateLimitUpsell": None}

# A stub app-server: JSON-RPC over stdio, one object per line, a notification before each
# answer the way the real one emits configWarning / remoteControl/status/changed.
CODEX_STUB = r"""
import json, sys, os
mode = os.environ.get("STUB_MODE", "ok")
if sys.argv[1:] != ["app-server"]:
    sys.exit(3)
def out(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        out({"method": "configWarning", "params": {"summary": "no bubblewrap"}})
        out({"id": m["id"], "result": {"userAgent": "stub", "codexHome": "/x"}})
    elif m.get("method") == "account/rateLimits/read":
        if mode == "silent":
            continue
        out({"method": "remoteControl/status/changed", "params": {"status": "disabled"}})
        if mode == "request":
            # a server->client REQUEST: has an id (its own counter, colliding with ours) and a method
            out({"id": m["id"], "method": "item/commandExecution/requestApproval", "params": {"x": 1}})
        if mode == "error":
            out({"id": m["id"], "error": {"code": -32000, "message": "not logged in"}})
        else:
            out({"id": m["id"], "result": json.loads(os.environ["STUB_RESULT"])})
"""


class CodexUsageProbeTest(unittest.TestCase):
    """files/codex-usage.py: runs AS a codex seat user, reads that HOME's ~/.codex/auth.json,
    asks `codex app-server` (JSON-RPC over stdio) for account/rateLimits/read, and prints the
    SAME document claude-usage.py prints, so reviewbot's watchdog is persona-blind. Identity
    comes from the access token's JWT claims (email, plan, account id) - read, never verified.
    The `rpc` seam is injected so no test spawns the real CLI; main() is exercised end to end
    against a stub app-server."""

    def setUp(self):
        self.p = _load_probe(CODEX_USAGE_PY, "codex_usage_under_test")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        (self.home / ".codex").mkdir()
        self.calls = []

    def _login(self, exp=1789900000, email="seat@example.test", plan="pro", acct="acct-1", mode="chatgpt"):
        access = _jwt({"exp": exp, "https://api.openai.com/profile": {"email": email},
                       "https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": acct}})
        (self.home / ".codex" / "auth.json").write_text(json.dumps({
            "OPENAI_API_KEY": None, "auth_mode": mode, "last_refresh": "2026-09-10T13:02:32Z",
            "tokens": {"access_token": access, "refresh_token": "r", "id_token": _jwt({"email": email}),
                       "account_id": acct}}), encoding="utf-8")

    def _rpc(self, result=None, raises=None):
        def rpc(home):
            self.calls.append(home)
            if raises:
                raise raises
            return result if result is not None else CODEX_RATE_LIMITS
        return rpc

    def test_the_document_maps_the_weekly_window_and_names_the_account(self):
        self._login()
        doc = self.p.probe(str(self.home), self._rpc())
        self.assertTrue(doc["ok"], doc["error"])
        self.assertEqual({"uuid": "cfdea639-03a7-4690-9a8b-eaa4566d5063", "email": "seat@example.test",
                          "plan": "pro"}, doc["account"], "account id from the answer, email from the JWT")
        self.assertEqual([{"kind": "weekly_all", "model": "", "percent": 97.0, "resets_at": 1790143563,
                           "active": False}], doc["limits"], "a 10080-minute window is the weekly one")
        self.assertEqual({"source": "chatgpt", "expires_at": 1789900000}, doc["credential"])
        self.assertEqual([str(self.home)], self.calls)

    def test_the_servers_reached_verdict_beats_its_rounded_percent(self):
        """reviewer-claude on ailab#789: usedPercent is an integer (97, not 97.3) and the answer
        carries rateLimitReachedType; a limited seat rounded to 99 must still park, and
        apply_usage parks on percent, so the limited window reads 100."""
        self._login()
        r = json.loads(json.dumps(CODEX_RATE_LIMITS))
        r["rateLimits"]["primary"] = {"usedPercent": 99, "windowDurationMins": 10080, "resetsAt": 1790143563}
        r["rateLimits"]["secondary"] = {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1789810000}
        r["rateLimits"]["rateLimitReachedType"] = "rate_limit_reached"
        doc = self.p.probe(str(self.home), self._rpc(r))
        self.assertEqual([("weekly_all", 100.0, True), ("session", 12.0, False)],
                         [(l["kind"], l["percent"], l["active"]) for l in doc["limits"]],
                         "the fullest window is the limited one; the other keeps its number")

    def test_a_millisecond_reset_stamp_is_normalised_and_nonsense_dropped(self):
        """codex cross-review of ailab#789: a resetsAt in milliseconds would read as a reset
        in the year 58000 and park the seat "until then" (clamped to 6h per poll, but shown
        as such). Same rule as the claude probe's login expiry: > 1e11 is milliseconds."""
        self._login()
        r = json.loads(json.dumps(CODEX_RATE_LIMITS))
        r["rateLimits"]["primary"]["resetsAt"] = 1790143563000
        r["rateLimits"]["secondary"] = {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": -5}
        doc = self.p.probe(str(self.home), self._rpc(r))
        self.assertEqual([1790143563, None], [l["resets_at"] for l in doc["limits"]])

    def test_credential_returns_no_token(self):
        """reviewer-claude on ailab#789: the app server reads the credential itself, so the
        probe never needs the token in hand - structurally, not by inspection."""
        self._login()
        got = self.p.credential(str(self.home))
        self.assertEqual(3, len(got))
        self.assertEqual(("chatgpt", 1789900000), got[:2])
        self.assertNotIn("eyJ", json.dumps(got))

    def test_a_server_request_with_a_colliding_id_is_not_the_answer(self):
        """reviewer-claude on ailab#789: the app server can send REQUESTS to its client, with an
        id from its own counter; one that collides with ours must be skipped, not taken as an
        empty answer that reads "no windows"."""
        self._login()
        r = _REAL_RUN([sys.executable, str(CODEX_USAGE_PY)], capture_output=True, text=True,
                      env=self._stub_env("request"), timeout=60)
        doc = json.loads(r.stdout)
        self.assertTrue(doc["ok"], doc["error"])
        self.assertEqual(97.0, doc["limits"][0]["percent"])

    def test_a_silent_server_becomes_a_document_through_probe_usage_too(self):
        """reviewer-codex on ailab#789: the probe's own deadline must win against reviewbot's
        outer subprocess timeout, or a hung app server yields a killed child - identity lost,
        the app server possibly orphaned - instead of the document. Driven through
        probe_usage() with ITS default timeout and the probe's default inner deadline."""
        self._login()
        stub = self.home / "codex-stub.py"
        stub.write_text(CODEX_STUB, encoding="utf-8")
        saved = {k: os.environ.get(k) for k in ("HOME", "STUB_MODE", "STUB_RESULT", "REVIEWBOT_CODEX_BIN",
                                                "REVIEWBOT_CODEX_RPC_TIMEOUT_S")}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        os.environ.update({"HOME": str(self.home), "STUB_MODE": "silent", "STUB_RESULT": "{}",
                           "REVIEWBOT_CODEX_BIN": json.dumps([sys.executable, str(stub)])})
        os.environ.pop("REVIEWBOT_CODEX_RPC_TIMEOUT_S", None)
        m = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra", llm_fallback_model="",
                 llm_cmd=["codex"], llm_sudo_user="", llm_seats=[{"name": "a"}], usage_poll_s=3600)
        m.CODEX_USAGE_PROBE = str(CODEX_USAGE_PY)
        m.subprocess.run = _REAL_RUN        # a real child process, whatever an earlier test left faked
        started = real_time.time()
        doc = m.probe_usage("a")
        self.assertFalse(doc["ok"])
        self.assertIn("timeout", doc["error"], doc)
        self.assertEqual("seat@example.test", doc["account"]["email"], "the document, not a killed child")
        self.assertLess(real_time.time() - started, 40, "the inner deadline, not the outer 45s")

    def test_a_five_hour_window_is_the_session_kind_and_100_percent_is_active(self):
        self._login()
        r = json.loads(json.dumps(CODEX_RATE_LIMITS))
        r["rateLimits"]["primary"] = {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1789810000}
        r["rateLimits"]["secondary"] = {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1790143563}
        r["rateLimits"]["rateLimitReachedType"] = "rate_limit_reached"
        doc = self.p.probe(str(self.home), self._rpc(r))
        self.assertEqual([("session", 100.0, 1789810000, True), ("weekly_all", 40.0, 1790143563, False)],
                         [(l["kind"], l["percent"], l["resets_at"], l["active"]) for l in doc["limits"]])

    def test_no_credential_is_an_ok_false_document_and_no_app_server_run(self):
        doc = self.p.probe(str(self.home), self._rpc())
        self.assertFalse(doc["ok"])
        self.assertIn("credential", doc["error"])
        self.assertEqual({"source": "none", "expires_at": None}, doc["credential"])
        self.assertEqual([], self.calls, "no credential must mean no CLI run")

    def test_an_api_key_login_has_no_chatgpt_windows(self):
        (self.home / ".codex" / "auth.json").write_text(json.dumps({
            "OPENAI_API_KEY": "sk-x", "auth_mode": "apikey", "tokens": None}), encoding="utf-8")
        doc = self.p.probe(str(self.home), self._rpc())
        self.assertFalse(doc["ok"])
        self.assertEqual({"source": "apikey", "expires_at": None}, doc["credential"])
        self.assertEqual([], self.calls)

    def test_an_app_server_failure_is_in_the_document_and_identity_survives_it(self):
        self._login()
        doc = self.p.probe(str(self.home), self._rpc(raises=self.p.RpcError("app-server: timeout after 30s")))
        self.assertFalse(doc["ok"])
        self.assertIn("timeout", doc["error"])
        self.assertEqual("seat@example.test", doc["account"]["email"], "the JWT is read before the CLI runs")
        self.assertEqual([], doc["limits"])

    def test_the_document_never_carries_the_token(self):
        self._login()
        doc = json.dumps(self.p.probe(str(self.home), self._rpc(raises=RuntimeError("boom"))))
        self.assertNotIn("eyJ", doc)

    def _stub_env(self, mode="ok"):
        stub = self.home / "codex-stub.py"
        stub.write_text(CODEX_STUB, encoding="utf-8")
        env = {**os.environ, "HOME": str(self.home), "STUB_MODE": mode,
               "STUB_RESULT": json.dumps(CODEX_RATE_LIMITS), "REVIEWBOT_CODEX_RPC_TIMEOUT_S": "3",
               "REVIEWBOT_CODEX_BIN": json.dumps([sys.executable, str(stub)])}
        return env

    def test_main_end_to_end_against_a_stub_app_server(self):
        self._login()
        r = _REAL_RUN([sys.executable, str(CODEX_USAGE_PY)], capture_output=True, text=True,
                      env=self._stub_env(), timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        doc = json.loads(r.stdout)
        self.assertTrue(doc["ok"], doc["error"])
        self.assertEqual(97.0, doc["limits"][0]["percent"])
        self.assertEqual("pro", doc["account"]["plan"])

    def test_a_server_error_and_a_silent_server_are_documents_not_hangs(self):
        self._login()
        r = _REAL_RUN([sys.executable, str(CODEX_USAGE_PY)], capture_output=True, text=True,
                      env=self._stub_env("error"), timeout=60)
        doc = json.loads(r.stdout)
        self.assertFalse(doc["ok"])
        self.assertIn("not logged in", doc["error"])
        r = _REAL_RUN([sys.executable, str(CODEX_USAGE_PY)], capture_output=True, text=True,
                      env=self._stub_env("silent"), timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        doc = json.loads(r.stdout)
        self.assertFalse(doc["ok"])
        self.assertIn("timeout", doc["error"])


class ClaudeUsageProbeTest(unittest.TestCase):
    """files/claude-usage.py: runs AS a seat user, reads that HOME's credential, and turns
    /api/oauth/profile + /api/oauth/usage into ONE small document reviewbot can consume.

    Shape pinned against the payload measured on reviewer-1 on 2026-09-18. The `http` seam is
    injected so no test opens a socket; main() is exercised once end to end with no credential
    at all, which is the one path that needs no network."""

    PROFILE = {"account": {"uuid": "acct-1", "email": "seat@example.test", "full_name": "x"},
               "organization": {"rate_limit_tier": "default_claude_max_20x",
                                "subscription_status": "active"}}
    USAGE = {"limits": [
        {"kind": "session", "group": "session", "percent": 0, "severity": "normal",
         "resets_at": None, "scope": None, "is_active": False},
        {"kind": "weekly_all", "group": "weekly", "percent": 100, "severity": "critical",
         "resets_at": "2026-09-19T19:59:59.670651+00:00", "scope": None, "is_active": True},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 100, "severity": "critical",
         "resets_at": "2026-09-19T19:59:59.670966+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
         "is_active": False}]}

    def setUp(self):
        self.p = _load_probe()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        (self.home / ".claude").mkdir()
        self.seen = []

    def _http(self, profile=(200, None), usage=(200, None)):
        bodies = {"profile": (profile[0], json.dumps(self.PROFILE) if profile[1] is None else profile[1]),
                  "usage": (usage[0], json.dumps(self.USAGE) if usage[1] is None else usage[1])}

        def http(url, token):
            self.seen.append((url.rsplit("/", 1)[-1], token))
            return bodies[url.rsplit("/", 1)[-1]]
        return http

    def test_the_token_file_is_read_first(self):
        (self.home / ".claude" / "oauth-token").write_text("tok-file\n", encoding="utf-8")
        (self.home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "tok-login"}}), encoding="utf-8")
        self.assertEqual("tok-file", self.p.read_credential(str(self.home)))

    def test_a_credentials_json_login_is_the_fallback(self):
        (self.home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "tok-login"}}), encoding="utf-8")
        self.assertEqual("tok-login", self.p.read_credential(str(self.home)))

    def test_no_credential_is_an_ok_false_document_not_an_exception(self):
        doc = self.p.probe(str(self.home), self._http())
        self.assertFalse(doc["ok"])
        self.assertIn("credential", doc["error"])
        self.assertEqual(({}, []), (doc["account"], doc["limits"]))
        self.assertEqual([], self.seen, "no credential must mean no request")

    def test_iso_timestamps_become_epochs_and_null_stays_null(self):
        self.assertEqual(1789847999, self.p.iso_epoch("2026-09-19T19:59:59.670651+00:00"))
        self.assertIsNone(self.p.iso_epoch(None))
        self.assertIsNone(self.p.iso_epoch("not a date"))

    def test_the_document_shape(self):
        (self.home / ".claude" / "oauth-token").write_text("tok\n", encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http())
        self.assertTrue(doc["ok"])
        self.assertEqual("", doc["error"])
        self.assertEqual({"uuid": "acct-1", "email": "seat@example.test",
                          "plan": "default_claude_max_20x"}, doc["account"])
        self.assertEqual({"kind": "weekly_all", "model": "", "percent": 100.0,
                          "resets_at": 1789847999, "active": True}, doc["limits"][1])
        self.assertEqual("Fable", doc["limits"][2]["model"])
        self.assertEqual({"kind": "session", "model": "", "percent": 0.0,
                          "resets_at": None, "active": False}, doc["limits"][0])
        self.assertEqual([("profile", "tok"), ("usage", "tok")], self.seen)

    def test_an_http_failure_is_ok_false_with_the_status_in_the_error(self):
        (self.home / ".claude" / "oauth-token").write_text("tok\n", encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http(usage=(401, "unauthorized")))
        self.assertFalse(doc["ok"])
        self.assertIn("401", doc["error"])
        self.assertEqual([], doc["limits"])

    def _main(self):
        r = _REAL_RUN([sys.executable, str(CLAUDE_USAGE_PY)], capture_output=True,
                      text=True, timeout=60, env={**os.environ, "HOME": str(self.home)})
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertTrue(r.stdout.strip(), f"no document on stdout; stderr={r.stderr!r}")
        return json.loads(r.stdout)

    def test_main_prints_one_json_document_and_exits_zero_without_a_credential(self):
        self.assertFalse(self._main()["ok"])

    # ---- codex review of PR 1: the "one document, exit 0" contract on every path --------------
    def test_a_malformed_token_file_is_a_document_not_a_traceback(self):
        """UnicodeDecodeError is a ValueError, which `except OSError` never caught."""
        (self.home / ".claude" / "oauth-token").write_bytes(b"\xff\xfe\x00bad")
        doc = self.p.probe(str(self.home), self._http())
        self.assertFalse(doc["ok"])
        self.assertIn("credential", doc["error"])
        self.assertEqual([], self.seen, "a malformed credential must never be sent")
        self.assertFalse(self._main()["ok"])

    def test_a_token_with_embedded_whitespace_is_refused_and_never_echoed(self):
        """Python's header validation raises `ValueError: Invalid header value b'Bearer
        <token>'` for such a token - the one exception whose text IS the credential."""
        (self.home / ".claude" / "oauth-token").write_text("sk-secret-part\nsk-secret-tail\n",
                                                          encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http())
        self.assertFalse(doc["ok"])
        self.assertNotIn("sk-secret", doc["error"])
        self.assertEqual([], self.seen)

    def test_exception_text_never_carries_the_token(self):
        (self.home / ".claude" / "oauth-token").write_text("tok-secret-value-1234567890\n",
                                                          encoding="utf-8")

        def http(url, token):
            raise ValueError(f"Invalid header value b'Bearer {token}'")
        doc = self.p.probe(str(self.home), http)
        self.assertFalse(doc["ok"])
        self.assertNotIn("tok-secret", doc["error"])
        self.assertIn("ValueError", doc["error"])

    def test_a_profile_failure_does_not_skip_the_usage_call(self):
        """The two results are documented as independent; one try block made them not."""
        (self.home / ".claude" / "oauth-token").write_text("tok\n", encoding="utf-8")
        good = self._http()

        def http(url, token):
            if url.endswith("/profile"):
                raise RuntimeError("boom")
            return good(url, token)
        doc = self.p.probe(str(self.home), http)
        self.assertTrue(doc["ok"])
        self.assertEqual({}, doc["account"])
        self.assertIn("profile", doc["error"])
        self.assertEqual(3, len(doc["limits"]))

    # ── the credential itself, for the keepalive (ailab#786) ─────────────────────────────
    def test_the_document_names_a_login_credential_and_its_expiry(self):
        (self.home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "tok-login", "refreshToken": "r", "expiresAt": 1789000000123}}), encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http())
        self.assertEqual({"source": "login", "expires_at": 1789000000}, doc["credential"],
                         "the CLI stores expiresAt in epoch MILLISECONDS")
        self.assertTrue(doc["ok"])

    def test_an_expired_login_still_names_itself_when_the_api_answers_401(self):
        (self.home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "tok-stale", "refreshToken": "r", "expiresAt": 1700000000000}}), encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http(profile=(401, "{}"), usage=(401, "{}")))
        self.assertFalse(doc["ok"])
        self.assertEqual({"source": "login", "expires_at": 1700000000}, doc["credential"],
                         "the caller decides on a keepalive from this, so it must survive the 401")

    def test_a_setup_token_has_no_expiry(self):
        (self.home / ".claude" / "oauth-token").write_text("tok-file\n", encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http())
        self.assertEqual({"source": "token", "expires_at": None}, doc["credential"])

    def test_no_credential_is_source_none(self):
        doc = self.p.probe(str(self.home), self._http())
        self.assertEqual({"source": "none", "expires_at": None}, doc["credential"])

    def test_a_login_without_a_readable_expiry_is_still_a_login(self):
        (self.home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "tok-login", "expiresAt": "soon"}}), encoding="utf-8")
        doc = self.p.probe(str(self.home), self._http())
        self.assertEqual({"source": "login", "expires_at": None}, doc["credential"])

    def test_main_prints_the_credential_field_too(self):
        r = _REAL_RUN([sys.executable, str(CLAUDE_USAGE_PY)], capture_output=True, text=True,
                      env={**os.environ, "HOME": str(self.home)}, timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual({"source": "none", "expires_at": None}, json.loads(r.stdout)["credential"])


def _bash():
    """A bash that receives the environment we pass it. On Windows `shutil.which("bash")` finds
    System32\\bash.exe, which is WSL: it drops every Windows variable and has no /usr/bin/claude,
    so the wrapper fails for reasons that have nothing to do with the wrapper. Prefer Git Bash
    there; elsewhere (the Linux Gitea runners) plain bash is the real thing."""
    if sys.platform == "win32":
        for cand in (os.environ.get("CLAUDE_CODE_GIT_BASH_PATH"),
                     r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if cand and os.path.exists(cand):
                return cand
        return None
    return shutil.which("bash")


@unittest.skipUnless(_bash(), "needs a non-WSL bash (the Gitea runners are Linux)")
class ClaudeSeatWrapperTest(unittest.TestCase):
    """files/claude-seat.sh: the seat's long-lived token reaches the CLI through the
    ENVIRONMENT, from inside the seat's own HOME — never on argv, which sudo would show to
    every process on the host."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = pathlib.Path(self.tmp.name) / "home"
        (home / ".claude").mkdir(parents=True)
        self.home = home
        stub = pathlib.Path(self.tmp.name) / "claude-stub.sh"
        stub.write_text('#!/bin/sh\nprintf "%s|%s" "${CLAUDE_CODE_OAUTH_TOKEN-unset}" "$*"\n',
                        encoding="utf-8")
        stub.chmod(0o755)
        self.stub = stub

    def _run(self):
        fwd = lambda p: str(p).replace("\\", "/")
        env = {**os.environ, "HOME": fwd(self.home), "REVIEWBOT_CLAUDE_BIN": fwd(self.stub)}
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        r = _REAL_RUN([_bash(), fwd(CLAUDE_SEAT_SH), "-p", "hi"], env=env,
                      capture_output=True, text=True, timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        return r.stdout

    def test_the_token_file_is_exported_and_the_cli_is_execd_with_the_arguments(self):
        (self.home / ".claude" / "oauth-token").write_text("tok123\n", encoding="utf-8")
        self.assertEqual("tok123|-p hi", self._run())

    def test_without_a_token_file_the_environment_is_left_alone(self):
        """The single-seat host keeps its .credentials.json login; the wrapper must not
        invent an empty token that would shadow it."""
        self.assertEqual("unset|-p hi", self._run())


# ── model ladder + usage watchdog (plan PR 2) ─────────────────────────────────────────────────
CLAUDE_404_ENVELOPE = json.dumps({
    "type": "result", "subtype": "success", "is_error": True, "api_error_status": 404,
    "result": "There's an issue with the selected model (fable). It may not exist or you may "
              "not have access to it. Run --model to pick a different model.",
    "usage": {"output_tokens": 0}})
LADDER = ["fable", "opus", "sonnet"]


def _ladder_module(tmp, **overrides):
    cfg = dict(llm_kind="claude", llm_model="fable", llm_fallback_model="opus",
               llm_models=LADDER, llm_cmd=["/usr/local/lib/reviewbot/claude-seat.sh"],
               llm_sudo_user="", llm_seats=CLAUDE_SEATS, usage_poll_s=0)
    cfg.update(overrides)
    return load(tmp, **cfg)


# The checked-in rollout state of both reviewer hosts (group_vars/reviewers.yml, host_vars).
# Change this pin in the same commit as the cutover inventory.
CHECKED_IN_MODE = "packaged"
# The settings that define the deployed cutover inventory. CUT: approvals on (HOLD pinned False).
CHECKED_IN_APPROVE = True
CHECKED_IN_INTAKE = "poll"
CHECKED_IN_LEGACY_REMOVED = False
# Both hosts render packaged credentials from OpenBao (reviewer-1 verified first on 2026-12-19, then reviewer-2).
CHECKED_IN_OPENBAO = {"reviewer-1": True, "reviewer-2": True}


def reviewer_vars(host):
    """Load role defaults, reviewer group vars and host overrides."""
    import jinja2

    ansible = ROOT / "ansible"
    role = ansible / "roles" / "pr_reviewer"
    values = {}
    for path in (role / "defaults/main.yml", ansible / "group_vars/reviewers.yml",
                 ansible / "host_vars" / f"{host}.yml"):
        values.update(AllowlistDefaultsTest._strict_yaml(path.read_text(encoding="utf-8")))
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    # Ansible expands the nested key path before the seat list reaches to_json.
    for seat in values["pr_reviewer_llm_seats"]:
        seat["key_file"] = env.from_string(seat["key_file"]).render(values)
    return values


def reviewer_config(host):
    import jinja2

    values = reviewer_vars(host)
    role = ROOT / "ansible/roles/pr_reviewer"
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["to_json"] = json.dumps
    template = env.from_string((role / "templates/config.json.j2").read_text(encoding="utf-8"))
    rendered = template.render(values)
    # This helper expands only the seat key path; any other templated value would reach the config as
    # literal Jinja, so fail loudly instead of testing an unrendered value.
    assert "{{" not in rendered and "{%" not in rendered, "reviewer_config left a template expression unrendered"
    return json.loads(rendered)


# The only hosts that may run a reviewer, with their persona, and the only files that may turn one on.
REVIEWER_PERSONAS = {"reviewer-1": "claude", "reviewer-2": "codex"}
REVIEWER_ENABLE_FILES = {"ansible/host_vars/reviewer-1.yml", "ansible/host_vars/reviewer-2.yml"}
# The only files that may set pr_reviewer_persona: each approved host's own file, with its persona, and the
# role's documented default. A persona anywhere else (play vars, role vars/, inventory, any group_vars) could
# give both hosts one persona.
REVIEWER_PERSONA_FILES = {f"ansible/host_vars/{host}.yml": persona for host, persona in REVIEWER_PERSONAS.items()}
REVIEWER_PERSONA_DEFAULT_FILE = "ansible/roles/pr_reviewer/defaults/main.yml"


def _may_enable(value):
    """Whether `pr_reviewer_enabled: value` could switch the pr_reviewer role on, FAILING CLOSED.

    The role runs under `when: pr_reviewer_enabled | default(false)`, with no `| bool`, so the value is
    read as Python truth: True, 1 and EVERY non-empty string enable it, quoted "false", 'no', "0" and a
    bare `n` (YAML 1.1 decodes only yes/no/on/off/true/false to a bool) included. Plainly off is only
    YAML false, null, the integer 0 and the empty string; anything else (a Jinja expression, a list, a
    float, any other string) counts as enabling."""
    if value is None or value is False or value == "":
        return False
    if isinstance(value, int) and not isinstance(value, bool):
        return value != 0
    return True


def _inventory_groups(inventory):
    """Every group of a YAML inventory: {name: {"hosts": [(host, inline vars)], "children": set, "vars": [mapping]}}.

    A group defined in several places (top level, under `all`, as a child of another group) is merged,
    as Ansible does; top-level groups are children of `all`. A host range such as `reviewer-[3:4]`
    stays a literal name, which never equals an approved host, so it fails closed. Any shape Ansible
    would read differently (a group that is not a mapping, an unknown section) raises."""
    if not isinstance(inventory, dict):
        raise AssertionError(f"inventory is not a mapping: {inventory!r}")
    groups = {}

    def visit(name, node, where):
        group = groups.setdefault(name, {"hosts": [], "children": set(), "vars": []})
        if node is None:
            return
        if not isinstance(node, dict) or set(node) - {"hosts", "children", "vars"}:
            raise AssertionError(f"inventory {where}: unexpected group shape {node!r}")
        hosts, children, values = node.get("hosts") or {}, node.get("children") or {}, node.get("vars")
        if not isinstance(hosts, dict) or not isinstance(children, dict) or not isinstance(values, (dict, type(None))):
            raise AssertionError(f"inventory {where}: hosts, children and vars must be mappings")
        for host, inline in hosts.items():
            if not isinstance(inline, (dict, type(None))):
                raise AssertionError(f"inventory {where}.hosts.{host}: host vars must be a mapping")
            group["hosts"].append((str(host), inline or {}))
        if values:
            group["vars"].append(values)
        for child, child_node in children.items():
            group["children"].add(child)
            visit(child, child_node, f"{where}.children.{child}")

    for name, node in inventory.items():
        visit(name, node, name)
    groups.setdefault("all", {"hosts": [], "children": set(), "vars": []})["children"].update(
        name for name in inventory if name != "all")
    return groups


def _group_members(groups, name, path=()):
    """The EFFECTIVE hosts of a group: its own plus those of every child group, recursively."""
    if name in path:
        raise AssertionError(f"inventory group cycle: {' -> '.join((*path, name))}")
    group = groups.get(name) or {"hosts": [], "children": set()}
    members = {host for host, _ in group["hosts"]}
    for child in sorted(group["children"]):
        members |= _group_members(groups, child, (*path, name))
    return members


def _vars_entity(path):
    """("group_vars" | "host_vars", group or host name) for a vars file path, else (None, None).
    Ansible reads `<kind>/<name>`, `<kind>/<name>.yml|.yaml|.json` and every file under `<kind>/<name>/`."""
    parts = pathlib.PurePosixPath(path).parts
    for index in range(len(parts) - 2, -1, -1):
        if parts[index] in ("group_vars", "host_vars"):
            entity = parts[index + 1]
            if index + 2 == len(parts):
                stem, ext = os.path.splitext(entity)
                entity = stem if ext in (".yml", ".yaml", ".json") else entity
            return parts[index], entity
    return None, None


def reviewer_enablement_problems(inventory, vars_sources):
    """Every way `inventory` plus `vars_sources` would run a reviewer beyond the approved two, as messages.

    `inventory` is the decoded inventory/hosts.yml; `vars_sources` is [(repo-relative path, decoded
    document)] for every vars file Ansible could load (reviewer_enablement_inputs gathers the real ones).
    An empty list means: the `reviewers` group, child groups included, is exactly reviewer-1 and
    reviewer-2, pr_reviewer_enabled is switched on nowhere but in REVIEWER_ENABLE_FILES, and
    pr_reviewer_persona is set nowhere but in REVIEWER_PERSONA_FILES (each with its own host's persona)
    and the role's REVIEWER_PERSONA_DEFAULT_FILE. ReviewerInstanceCountTest lists what it cannot see."""
    problems = []
    groups = _inventory_groups(inventory)
    approved = set(REVIEWER_PERSONAS)
    reviewers = _group_members(groups, "reviewers") if "reviewers" in groups else set()
    if reviewers != approved:
        problems.append(f"inventory/hosts.yml: group reviewers (child groups included) is {sorted(reviewers)}, "
                        f"not {sorted(approved)}")

    def group_detail(name):
        outsiders = sorted(_group_members(groups, name) - approved) if name in groups else []
        if outsiders:
            return f"group {name} holds non-reviewer hosts {outsiders}"
        return f"group {name} vars are not an approved location"

    for name, group in sorted(groups.items()):
        for host, inline in group["hosts"]:
            if _may_enable(inline.get("pr_reviewer_enabled")):
                problems.append(f"inventory/hosts.yml: host {host} under group {name} sets "
                                f"pr_reviewer_enabled={inline['pr_reviewer_enabled']!r} inline")
            if "pr_reviewer_persona" in inline:
                problems.append(f"inventory/hosts.yml: host {host} under group {name} sets "
                                f"pr_reviewer_persona={inline['pr_reviewer_persona']!r} inline: "
                                "not an approved persona location")
        for values in group["vars"]:
            if _may_enable(values.get("pr_reviewer_enabled")):
                problems.append(f"inventory/hosts.yml: group {name} vars set pr_reviewer_enabled="
                                f"{values['pr_reviewer_enabled']!r}: {group_detail(name)}")
            if "pr_reviewer_persona" in values:
                problems.append(f"inventory/hosts.yml: group {name} vars set pr_reviewer_persona="
                                f"{values['pr_reviewer_persona']!r}: not an approved persona location")
    for path, document in vars_sources:
        path = pathlib.PurePosixPath(path).as_posix()
        if document is None:
            continue
        if not isinstance(document, dict):
            problems.append(f"{path}: not a mapping of vars (a whole-file vault?), so it cannot be checked")
            continue
        if path in REVIEWER_PERSONA_FILES:
            if document.get("pr_reviewer_persona", "<unset>") != REVIEWER_PERSONA_FILES[path]:
                problems.append(f"{path}: pr_reviewer_persona is {document.get('pr_reviewer_persona', '<unset>')!r}, "
                                f"not {REVIEWER_PERSONA_FILES[path]!r}")
        elif path != REVIEWER_PERSONA_DEFAULT_FILE and "pr_reviewer_persona" in document:
            problems.append(f"{path}: sets pr_reviewer_persona={document['pr_reviewer_persona']!r}: "
                            "not an approved persona location")
        if path in REVIEWER_ENABLE_FILES or not _may_enable(document.get("pr_reviewer_enabled")):
            continue
        kind, entity = _vars_entity(path)
        detail = (group_detail(entity) if kind == "group_vars"
                  else f"host {entity} is not an approved location" if kind == "host_vars"
                  else "not an approved location")
        problems.append(f"{path}: sets pr_reviewer_enabled={document['pr_reviewer_enabled']!r}: {detail}")
    return problems


def reviewer_enablement_inputs(root=ROOT):
    """(inventory, vars sources) as Ansible would load them from a checkout at `root`.

    Vars sources: group_vars/ and host_vars/ beside the inventory (inventory/) and beside the playbooks
    (ansible/), top-level files of any extension and every file in a per-group/per-host directory
    (hidden and backup~ files skipped, as Ansible does); every role's defaults/ and vars/ (a role's
    defaults reach the whole play); and each play's `vars:` in the playbooks."""
    load = AllowlistDefaultsTest._strict_yaml
    root = pathlib.Path(root)
    inventory = load((root / "inventory/hosts.yml").read_text(encoding="utf-8"))
    files = []
    for top in [root / base / kind for base in ("inventory", "ansible") for kind in ("group_vars", "host_vars")]:
        if top.is_dir():
            files += [p for p in top.rglob("*") if p.is_file() and not any(
                part.startswith(".") or part.endswith("~") for part in p.relative_to(top).parts)]
    files += [p for p in (root / "ansible/roles").glob("*/*/**/*")
              if p.is_file() and p.relative_to(root / "ansible/roles").parts[1] in ("defaults", "vars")]
    sources = [(p.relative_to(root).as_posix(), load(p.read_text(encoding="utf-8"))) for p in sorted(files)]
    for playbook in sorted((root / "ansible").glob("*.y*ml")):
        plays = load(playbook.read_text(encoding="utf-8"))
        for index, play in enumerate(plays if isinstance(plays, list) else []):
            if isinstance(play, dict) and "vars" in play:
                sources.append((f"{playbook.relative_to(root).as_posix()}[{index}].vars", play["vars"]))
    return inventory, sources


class ReviewerInstanceCountTest(unittest.TestCase):
    """From reviewer 0.3.5 on, one process per persona is a precondition until reviewer #64: with a second
    instance of a persona, a coordination tag the forge lost can let a second review post (runbook
    "Upgrading the packaged reviewer"). Adding a reviewer host must fail here, not rely on a comment.

    ansible/dev-workers.yml applies the pr_reviewer role to any dev worker whose pr_reviewer_enabled is
    truthy, so the guard covers every checked-in place that variable can be set, not only the reviewers
    group; and since one persona on both hosts is the same failure, it holds pr_reviewer_persona to the two
    host_vars files and the role default.

    What it reads: the inventory (inline host vars, group vars), group_vars/ and host_vars/ beside the
    inventory and the playbooks, every role's defaults/ and vars/, and each play's `vars:`. What it does NOT
    cover, so a change there needs a reviewer's eye: `-e` extra vars on the command line, set_fact,
    a play's vars_files, role params (`- role: pr_reviewer` with `vars:` or inline keys), include_vars,
    a sops load_vars (community.sops), and a play whose `hosts:` is widened beyond its group (a
    reviewers.yml play run against `all` or dev_workers)."""

    # The real tree.

    def test_one_reviewer_host_per_persona(self):
        inventory, _ = reviewer_enablement_inputs()
        groups = _inventory_groups(inventory)
        self.assertIn("reviewers", groups)
        hosts = sorted(_group_members(groups, "reviewers"))
        self.assertEqual(hosts, ["reviewer-1", "reviewer-2"], "reviewers, child groups included")
        personas = {}
        for host in hosts:
            values = reviewer_vars(host)
            self.assertIs(values["pr_reviewer_enabled"], True, host)
            personas.setdefault(values["pr_reviewer_persona"], []).append(host)
        self.assertEqual(personas, {"claude": ["reviewer-1"], "codex": ["reviewer-2"]})

    def test_no_other_vars_file_enables_a_reviewer(self):
        inventory, sources = reviewer_enablement_inputs()
        paths = {path for path, _ in sources}
        # Not vacuous: the walk reached both approved files and the files that set the role's default.
        self.assertLessEqual(REVIEWER_ENABLE_FILES | {"ansible/group_vars/reviewers.yml",
                                                      "ansible/host_vars/dev-worker-1.yml",
                                                      "ansible/roles/pr_reviewer/defaults/main.yml",
                                                      "ansible/reviewers.yml[0].vars"}, paths)
        self.assertEqual(reviewer_enablement_problems(inventory, sources), [])

    # Counterexamples, on a minimal copy of the real shape.

    @staticmethod
    def baseline():
        inventory = {"all": {"vars": {"ansible_user": "root"}, "children": {
            "dev_workers": {"vars": {"ansible_become": True},
                            "hosts": {"dev-worker-1": {"ansible_host": "192.0.2.8"}, "dev-worker-2": None}},
            "reviewers": {"vars": {"ansible_become": True},
                          "hosts": {"reviewer-1": {"ansible_host": "192.0.2.24"},
                                    "reviewer-2": {"ansible_host": "192.0.2.25"}}}}}}
        sources = [("ansible/host_vars/reviewer-1.yml", {"pr_reviewer_enabled": True, "pr_reviewer_persona": "claude"}),
                   ("ansible/host_vars/reviewer-2.yml", {"pr_reviewer_enabled": True, "pr_reviewer_persona": "codex"}),
                   ("ansible/host_vars/dev-worker-1.yml", {"dev_worker_enabled": True}),
                   ("ansible/group_vars/reviewers.yml", {"pr_reviewer_mode": "packaged"}),
                   ("ansible/roles/pr_reviewer/defaults/main.yml",
                    {"pr_reviewer_enabled": False, "pr_reviewer_persona": "claude"}),
                   ("ansible/reviewers.yml[0].vars", {"reviewer_node_major": 20})]
        return inventory, sources

    def assertRejected(self, inventory, sources, pattern):
        problems = reviewer_enablement_problems(inventory, sources)
        self.assertTrue(any(re.search(pattern, p) for p in problems), f"{pattern!r} not in {problems}")

    def test_baseline_passes(self):
        self.assertEqual(reviewer_enablement_problems(*self.baseline()), [])

    def test_rejects_a_reviewer_host_in_a_child_group(self):
        inventory, sources = self.baseline()
        reviewers = inventory["all"]["children"]["reviewers"]
        reviewers["children"] = {"reviewers_extra": {"hosts": {"reviewer-3": {"ansible_host": "192.0.2.26"}}}}
        self.assertRejected(inventory, sources, r"group reviewers .*\['reviewer-1', 'reviewer-2', 'reviewer-3'\]")
        # The same child group defined at the top level and only referenced under reviewers.
        inventory, sources = self.baseline()
        inventory["all"]["children"]["reviewers"]["children"] = {"reviewers_extra": None}
        inventory["reviewers_extra"] = {"children": {"deeper": {"hosts": {"reviewer-3": None}}}}
        self.assertRejected(inventory, sources, r"group reviewers .*'reviewer-3'")

    def test_rejects_pr_reviewer_enabled_inline_under_a_dev_worker(self):
        inventory, sources = self.baseline()
        inventory["all"]["children"]["dev_workers"]["hosts"]["dev-worker-2"] = {"pr_reviewer_enabled": True}
        self.assertRejected(inventory, sources, r"host dev-worker-2 under group dev_workers sets .* inline")
        # Inline even under an approved host: the approved locations are the two host_vars files only.
        inventory, sources = self.baseline()
        inventory["all"]["children"]["reviewers"]["hosts"]["reviewer-1"]["pr_reviewer_enabled"] = True
        self.assertRejected(inventory, sources, r"host reviewer-1 under group reviewers sets .* inline")

    def test_rejects_group_vars_that_enable_a_reviewer(self):
        for group in ("all", "dev_workers"):
            with self.subTest(inventory_group=group):
                inventory, sources = self.baseline()
                node = inventory["all"] if group == "all" else inventory["all"]["children"][group]
                node["vars"]["pr_reviewer_enabled"] = True
                self.assertRejected(inventory, sources, rf"group {group} vars set .*group {group} holds non-reviewer "
                                                        r"hosts \['dev-worker-1', 'dev-worker-2'")
        for path, pattern in (("ansible/group_vars/dev_workers.yml", r"group dev_workers holds non-reviewer hosts"),
                              ("ansible/group_vars/all.yml", r"group all holds non-reviewer hosts"),
                              ("inventory/group_vars/all/reviewer.yaml", r"group all holds non-reviewer hosts"),
                              ("ansible/group_vars/reviewers.yml",
                               r"group reviewers vars are not an approved location"),
                              ("ansible/group_vars/not_in_inventory.yml", r"not an approved location")):
            with self.subTest(path=path):
                inventory, sources = self.baseline()
                sources.append((path, {"pr_reviewer_enabled": True}))
                self.assertRejected(inventory, sources, re.escape(path) + ".*" + pattern)
        inventory, sources = self.baseline()
        inventory["all"]["children"]["reviewers"]["vars"]["pr_reviewer_enabled"] = True
        self.assertRejected(inventory, sources, r"group reviewers vars set .*not an approved location")

    def test_rejects_every_truthy_spelling(self):
        load = AllowlistDefaultsTest._strict_yaml
        for spelling in ("true", "on", "On", "ON", "TRUE", "Yes", "yes", "YES", '"true"', "'Yes'", '"on"', '"1"',
                         "1", "y", "Y", '"{{ true }}"', "[1]"):
            with self.subTest(spelling=spelling):
                inventory, sources = self.baseline()
                sources.append(("ansible/host_vars/dev-worker-1.yml", load(f"pr_reviewer_enabled: {spelling}\n")))
                self.assertRejected(inventory, sources, r"ansible/host_vars/dev-worker-1\.yml: sets")
                inventory, sources = self.baseline()
                inventory["all"]["children"]["dev_workers"]["hosts"]["dev-worker-1"].update(
                    load(f"pr_reviewer_enabled: {spelling}\n"))
                self.assertRejected(inventory, sources, r"host dev-worker-1 under group dev_workers sets")
        # `when:` without `| bool` reads a string by Python truth: every non-empty string enables, even
        # one that spells off (YAML 1.1 decodes only bare yes/no/on/off/true/false to a bool, so `n` is a string).
        for spelling in ('"false"', "'no'", '"0"', "n", "N", "'off'", "'False'", '" "'):
            with self.subTest(quoted_off=spelling):
                inventory, sources = self.baseline()
                sources.append(("ansible/host_vars/dev-worker-1.yml", load(f"pr_reviewer_enabled: {spelling}\n")))
                self.assertRejected(inventory, sources, r"ansible/host_vars/dev-worker-1\.yml: sets")
        # Plainly-off values stay allowed, so a worker can still say so explicitly: YAML false (bare off/No/
        # FALSE decode to it), null, the integer 0 and the empty string.
        for spelling in ("false", "off", "No", "FALSE", "0", "''", '""', "~", "null", ""):
            with self.subTest(off=spelling):
                inventory, sources = self.baseline()
                sources.append(("ansible/host_vars/dev-worker-1.yml", load(f"pr_reviewer_enabled: {spelling}\n")))
                self.assertEqual(reviewer_enablement_problems(inventory, sources), [])

    def test_rejects_a_vars_file_it_cannot_read(self):
        inventory, sources = self.baseline()
        sources.append(("ansible/group_vars/all/vault.yml", "$ANSIBLE_VAULT;1.1;AES256 6162"))
        self.assertRejected(inventory, sources, r"ansible/group_vars/all/vault\.yml: not a mapping")

    def test_rejects_pr_reviewer_persona_outside_the_host_files(self):
        """A persona in play vars or role vars/ outranks host_vars (play vars and role vars sit above inventory
        host vars in Ansible's precedence), so `claude` there would make both hosts Claude."""
        for path in ("ansible/reviewers.yml[0].vars", "ansible/roles/pr_reviewer/vars/main.yml",
                     "ansible/group_vars/reviewers.yml", "ansible/group_vars/all.yml",
                     "inventory/group_vars/reviewers/persona.yml", "inventory/host_vars/reviewer-2.yml",
                     "ansible/roles/dev_worker/defaults/main.yml"):
            with self.subTest(path=path):
                inventory, sources = self.baseline()
                sources.append((path, {"pr_reviewer_persona": "claude"}))
                self.assertRejected(inventory, sources,
                                    "^" + re.escape(path) + r": sets pr_reviewer_persona='claude': not an approved")
        # Inline in the inventory, on an approved host or in a group's vars.
        inventory, sources = self.baseline()
        inventory["all"]["children"]["reviewers"]["hosts"]["reviewer-2"]["pr_reviewer_persona"] = "claude"
        self.assertRejected(inventory, sources, r"host reviewer-2 under group reviewers sets pr_reviewer_persona")
        inventory, sources = self.baseline()
        inventory["all"]["children"]["reviewers"]["vars"]["pr_reviewer_persona"] = "claude"
        self.assertRejected(inventory, sources, r"group reviewers vars set pr_reviewer_persona='claude'")
        # An approved host file with the other host's persona, or with none (the role default then applies).
        for document, shown in (({"pr_reviewer_enabled": True, "pr_reviewer_persona": "claude"}, "'claude'"),
                                ({"pr_reviewer_enabled": True}, "'<unset>'")):
            with self.subTest(reviewer_2=document):
                inventory, sources = self.baseline()
                sources[1] = ("ansible/host_vars/reviewer-2.yml", document)
                self.assertRejected(inventory, sources,
                                    rf"ansible/host_vars/reviewer-2\.yml: pr_reviewer_persona is {shown}, not 'codex'")

    def test_walk_finds_every_vars_location(self):
        """On a temporary checkout: the walk itself must reach .yaml files, inventory-relative group_vars and
        host_vars, per-host and per-group directories, role defaults and play vars."""
        inventory, base_sources = self.baseline()
        enabled = "pr_reviewer_enabled: on\n"
        cases = ("ansible/host_vars/dev-worker-2.yaml", "ansible/host_vars/dev-worker-2.json",
                 "ansible/host_vars/dev-worker-1", "ansible/host_vars/dev-worker-2/reviewer.yml",
                 "ansible/group_vars/dev_workers/nested/deeper.yml", "inventory/group_vars/dev_workers.yml",
                 "inventory/group_vars/all.yaml", "inventory/host_vars/dev-worker-1.yml",
                 "inventory/host_vars/reviewer-1.yml", "ansible/roles/dev_worker/defaults/main.yml",
                 "ansible/roles/dev_worker/vars/main.yaml")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            def write(rel, text):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text, encoding="utf-8")

            write("inventory/hosts.yml", json.dumps(inventory))
            for rel, document in base_sources:
                if not rel.endswith("].vars"):  # play vars are written as playbooks below
                    write(rel, json.dumps(document))
            write("ansible/host_vars/dev-worker-2/.hidden.yml", enabled)  # Ansible skips hidden files
            write("ansible/host_vars/dev-worker-2/backup.yml~", enabled)  # and backups
            write("ansible/dev-workers.yml", "- hosts: dev_workers\n  vars:\n    pr_reviewer_enabled: 'yes'\n")
            got_inventory, sources = reviewer_enablement_inputs(root)
            self.assertEqual(got_inventory, inventory)
            self.assertEqual(reviewer_enablement_problems(got_inventory, [s for s in sources if not
                                                          s[0].startswith("ansible/dev-workers.yml")]), [])
            self.assertRejected(got_inventory, sources,
                                r"ansible/dev-workers\.yml\[0\]\.vars: sets pr_reviewer_enabled='yes'")
            # The walk reaches a persona in reviewers.yml play vars and in a role's vars/.
            write("ansible/reviewers.yml", "- hosts: reviewers\n  vars:\n    pr_reviewer_persona: claude\n")
            write("ansible/roles/pr_reviewer/vars/main.yml", "pr_reviewer_persona: claude\n")
            got_inventory, sources = reviewer_enablement_inputs(root)
            for rel in (r"ansible/reviewers\.yml\[0\]\.vars", r"ansible/roles/pr_reviewer/vars/main\.yml"):
                self.assertRejected(got_inventory, sources, "^" + rel + ": sets pr_reviewer_persona='claude'")
            write("ansible/reviewers.yml", "- hosts: reviewers\n  vars:\n    reviewer_node_major: 20\n")
            write("ansible/roles/pr_reviewer/vars/main.yml", "{}\n")
            for rel in cases:
                with self.subTest(path=rel):
                    write(rel, enabled)
                    got_inventory, sources = reviewer_enablement_inputs(root)
                    self.assertRejected(got_inventory, sources,
                                        "^" + re.escape(rel) + ": sets pr_reviewer_enabled=True")
                    (root / rel).write_text("pr_reviewer_enabled: false\n", encoding="utf-8")


class ReviewerModeTest(unittest.TestCase):
    """Render the checked-in gates and templates with the same inventory as reviewer_config."""

    role = ROOT / "ansible/roles/pr_reviewer"

    def setUp(self):
        import jinja2

        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
        self.env.filters.update(quote=shlex.quote, basename=os.path.basename, from_json=json.loads,
                                to_json=json.dumps, bool=bool, extract=lambda key, mapping: mapping[key],
                                difference=lambda a, b: list(set(a) - set(b)))
        self.env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        self.main = self.tasks("tasks/main.yml")
        self.block = self.main[0]["block"]
        self.activation = self.main[2]
        self.env.filters["hash"] = lambda value, name: hashlib.new(name, value.encode()).hexdigest()
        (self.mode, self.fleet, self.rollback, self.mixed, self.pins, self.approve_check, self.settings, self.seat,
         self.ingress) = [t for t in self.block if "ansible.builtin.assert" in t]
        self.values = dict(reviewer_vars("reviewer-1"), **self.main[0]["vars"],
                           ansible_check_mode=False, groups={}, hostvars={}, ansible_play_batch=[],
                           inventory_hostname="a", ansible_managed="managed",
                           pr_reviewer_legacy_pat="present", pr_reviewer_legacy_webhook_secret="present")

        # Exercise transitions from staging independently of the current rollout step.
        # A return to staged or legacy sets the cap back to the legacy chunk part (group_vars/reviewers.yml).
        self.values.update(pr_reviewer_mode="staged", pr_reviewer_legacy_removed=False, pr_reviewer_max_diff_bytes=400000,
                           pr_reviewer_legacy_timers={"stdout_lines": []},
                           pr_reviewer_metrics_units={"changed": False},
                           pr_reviewer_metrics_status={"results": []})
        self.resolve_codex_login()

    def resolve_codex_login(self):
        expr = self.values["pr_reviewer_render_codex_login"]
        self.values["pr_reviewer_render_codex_login"] = self.env.compile_expression(expr[2:-2])(self.values)

    def tasks(self, path):
        return AllowlistDefaultsTest._strict_yaml((self.role / path).read_text(encoding="utf-8"))

    def render(self, text):
        return self.env.from_string(text).render(self.values)

    def matches(self, conditions):
        if isinstance(conditions, str):
            conditions = [conditions]
        return all(self.env.compile_expression(c, undefined_to_none=False)(self.values) for c in conditions)

    def actions(self, tasks):
        # Keep the import's when, just as Ansible does. Include all notified handlers
        # as if everything changed, so a restart can't sneak past a gated start.
        for task in tasks:
            if "block" in task:
                if self.matches(task.get("when", [])):
                    yield from self.actions(task["block"])
            elif "ansible.builtin.import_tasks" in task:
                if self.matches(task.get("when", [])):
                    yield from self.actions(self.tasks("tasks/" + task["ansible.builtin.import_tasks"]))
            elif "ansible.builtin.template" in task:
                if not task.get("check_mode") and self.matches(task.get("when", [])):
                    for item in task.get("loop", [None]):
                        self.values["item"] = item
                        yield self.render(task["ansible.builtin.template"]["src"])
            else:
                unit = task.get("ansible.builtin.systemd_service", task.get("ansible.builtin.systemd", {}))
                if unit.get("name") == "openbao-agent.service" or ("state" not in unit and "enabled" not in unit):
                    continue
                items = self.env.compile_expression(task["loop"][2:-2])(self.values) if "loop" in task else [None]
                for item in items:
                    self.values["item"] = item
                    if self.matches(task.get("when", [])):
                        yield (self.render(unit["name"]), unit.get("enabled"), self.render(unit["state"]))

    def test_checked_in_hosts_require_valid_api_digests_at_cutover(self):
        hosts = self.values["pr_reviewer_expected_hosts"]
        inventory = {h: reviewer_vars(h) for h in hosts}
        package = self.tasks("tasks/packaged.yml")
        checks = [t for t in package if "pr_reviewer_api_tokens" in str(t.get("ansible.builtin.assert", {}))]
        self.assertEqual(2, len(checks))
        self.values.update(groups={"reviewers": hosts}, ansible_play_batch=hosts, hostvars=inventory)
        for host, values in inventory.items():
            self.values.update(values, inventory_hostname=host)
            mode = self.values["pr_reviewer_mode"]
            self.assertEqual(CHECKED_IN_MODE, mode, host)
            self.assertIs(CHECKED_IN_APPROVE, self.values["pr_reviewer_review_approve"], host)
            self.assertEqual(CHECKED_IN_INTAKE, self.values["pr_reviewer_packaged_intake"], host)
            self.assertIs(CHECKED_IN_LEGACY_REMOVED, self.values["pr_reviewer_legacy_removed"], host)
            self.assertTrue(self.matches(self.mode["ansible.builtin.assert"]["that"]))
            self.assertEqual([] if mode == "packaged" else ["cchifor/forge"],
                             self.values["pr_reviewer_reserved_repos"])
            if self.matches(self.fleet["when"]):
                self.assertTrue(self.matches(self.fleet["ansible.builtin.assert"]["that"]))
            if mode in ("staged", "packaged"):
                for check in checks:
                    if self.matches(check["when"]):
                        self.assertTrue(self.matches(check["ansible.builtin.assert"]["that"]),
                                        f"{host}: {check['name']}")

    def test_staging_on_the_pinned_wheel(self):
        package = self.tasks("tasks/packaged.yml")
        stat, = [t for t in package if t.get("register") == "pr_reviewer_credentials"]
        fetch, = [t for t in package if t.get("register") == "pr_reviewer_download"]
        for host in ("reviewer-1", "reviewer-2"):
            values = reviewer_vars(host)
            self.assertIs(CHECKED_IN_OPENBAO[host], values["pr_reviewer_packaged_secrets_from_openbao"])
            self.assertEqual("0ddd6803b53a42753420b168057b355579b549b2d5904f73bee7db891b72ce83",
                             values["pr_reviewer_wheel_sha256"])
            self.assertEqual("https://git.chifor.me/cchifor/reviewer/releases/download/v0.3.7/"
                             "reviewer-0.3.7-py3-none-any.whl", values["pr_reviewer_wheel_url"])
            self.values.update(values, inventory_hostname=host, pr_reviewer_mode="staged")
            # Staged checks no credential file up front; only a cache miss makes the helper read the PAT.
            self.assertFalse(self.matches(stat["when"]))
            self.assertTrue(self.matches(fetch["when"]))
        runbook = (ROOT / "docs/runbooks/dev-workers.md").read_text(encoding="utf-8")
        self.assertIn("Pre-seed the wheel cache", runbook)
        # The pre-seed recipe must track the pin, or a version bump seeds the wrong cache directory.
        self.assertIn("sha=" + values["pr_reviewer_wheel_sha256"], runbook)
        self.assertIn("wheel=" + os.path.basename(values["pr_reviewer_wheel_url"]), runbook)
        self.assertIn("schtasks.exe /Change /TN ailab-fleet-converge /DISABLE", runbook)
        self.assertIn("schtasks.exe /Change /TN ailab-fleet-converge /ENABLE", runbook)
        # The seeded path must be exactly the destination the role hands to the helper, or the pre-seed is
        # silently missed and both hosts fail closed on their first converge.
        self.assertIn("dest=/opt/reviewer/$sha/$wheel", runbook)
        self.assertIn("echo '$sha  /opt/reviewer/$sha/$wheel' | sha256sum -c -", runbook)
        for host in ("reviewer-1", "reviewer-2"):
            self.values.update(reviewer_vars(host), inventory_hostname=host)
            self.values["pr_reviewer_venv"] = self.render(self.values["pr_reviewer_venv"])
            dest = self.render(fetch["ansible.builtin.command"]["argv"][-1])
            self.assertEqual("/opt/reviewer/{}/{}".format(values["pr_reviewer_wheel_sha256"],
                                                          os.path.basename(values["pr_reviewer_wheel_url"])), dest)

        # Behaviour, not just the task condition: a verified cached wheel completes unchanged without the
        # PAT file existing and without any network request; a cold cache without a PAT names the pre-seed.
        spec = importlib.util.spec_from_file_location("fetch_wheel", self.role / "files/fetch-wheel.py")
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        payload = b"pre-seeded wheel"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("urllib.request.HTTPSHandler.https_open", side_effect=AssertionError("network")):
            cache = pathlib.Path(tmp) / os.path.basename(values["pr_reviewer_wheel_url"])
            cache.write_bytes(payload)
            args = [str(pathlib.Path(tmp) / "absent-pat"), values["pr_reviewer_wheel_url"],
                    hashlib.sha256(payload).hexdigest(), str(cache)]
            with mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(0, helper.main(args))
            self.assertEqual({"changed": False}, json.loads(out.getvalue()))
            cache.unlink()
            with mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(1, helper.main(args))
            self.assertIn("Pre-seed the wheel cache", json.loads(out.getvalue())["error"])

    def test_reviewer_2_packaged_render_leaves_the_hand_seeded_codex_login_alone(self):
        # reviewer-2's codex login is hand-seeded: with the packaged render on, no task may back it up,
        # recreate its account or directory, or template it, and the preflight must refuse an agent
        # config that still carries a codex login.
        tasks = self.tasks("tasks/openbao.yml")

        def flat(items, inherited=()):
            for task in items:
                conditions = list(inherited) + ([task["when"]] if isinstance(task.get("when"), str)
                                                 else list(task.get("when", [])))
                nested = [x for key in ("block", "rescue", "always") for x in task.get(key, [])]
                if nested:
                    yield from flat(nested, conditions)
                else:
                    yield task, conditions

        def body(task):
            return json.dumps({k: v for k, v in task.items() if k not in ("name", "when", "tags")})

        guard = next((t for t in tasks if "missing from inventory" in json.dumps(t)), None)
        self.assertIsNotNone(guard, "preflight codex guard not found")
        self.values.update(self.tasks("../openbao_agent/defaults/main.yml"))
        self.values.update(reviewer_vars("reviewer-2"), inventory_hostname="reviewer-2", ansible_check_mode=False)
        self.resolve_codex_login()
        self.assertIs(True, self.values["pr_reviewer_packaged_secrets_from_openbao"])
        self.assertIs(False, bool(self.values["pr_reviewer_render_codex_login"]))
        touched = 0
        for task, conditions in flat(tasks):
            if task is guard or ".codex" not in body(task) and "codex-auth" not in body(task):
                continue
            touched += 1
            name = task.get("name", body(task)[:60])
            with self.subTest(task=name):
                self.assertTrue(conditions, "a task touching the codex login must be gated")
                if not self.matches(conditions):
                    continue  # never runs on reviewer-2
                # It runs on reviewer-2 (a shared health check or rollback): once rendered for reviewer-2,
                # nothing in it may reference the codex login.
                # Runtime-registered results are irrelevant here: whether a codex path survives depends only
                # on the inventory-driven {% if %} blocks, so undefined registers render empty.
                import jinja2
                lenient = self.env.overlay(undefined=jinja2.ChainableUndefined)
                for key in ("ansible.builtin.shell", "ansible.builtin.command", "ansible.builtin.copy",
                            "ansible.builtin.file", "ansible.builtin.template"):
                    if key in task:
                        rendered = lenient.from_string(json.dumps(task[key])).render(self.values)
                        self.assertNotIn(".codex", rendered, name)
                        self.assertNotIn("codex-auth", rendered, name)
        self.assertGreaterEqual(touched, 3, "the codex backup, directory and rollback tasks were not found")
        # The guard itself runs on reviewer-2 and rejects an agent config that still carries a codex login.
        self.assertTrue(self.matches(guard["when"]))
        script = self.render(guard["ansible.builtin.shell"])
        check = script.split("if systemctl is-active")[0]
        self.assertIn("codex-auth.ctmpl", check)
        with tempfile.TemporaryDirectory() as tmp:
            hcl = os.path.join(tmp, "agent.hcl")
            local = check.replace("/etc/openbao-agent/agent.hcl", hcl)

            def run(fixture):
                # The fixture is written by the same shell, in a clean environment.
                setup = "" if fixture is None else f"printf '%s\\n' {shlex.quote(fixture)} > {shlex.quote(hcl)}\n"
                # The real subprocess.run: many tests here replace it process-wide without restoring it.
                return _SUBPROCESS_RUN_AT_IMPORT(["/bin/bash", "-c", setup + local], capture_output=True, text=True,
                                                 timeout=30, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})

            self.assertEqual(0, run(None).returncode, "no agent config yet: the check passes")
            packaged = 'template { source = "/etc/openbao-agent/reviewer-gitea_pat.ctmpl" }'
            self.assertEqual(0, run(packaged).returncode, "a packaged-only agent config passes")
            refused = run('template { source = "/etc/openbao-agent/codex-auth.ctmpl" }')
            self.assertEqual(1, refused.returncode, f"check={local!r} err={refused.stderr!r}")
            self.assertIn("Codex login missing from inventory", refused.stderr)

    def test_every_openbao_host_has_its_policy_grant_and_bootstrap_pair(self):
        # A host with the packaged render on needs, on main: its AppRole policy granting exactly its own
        # af/data/reviewers/<host> document, and its role_id/secret_id pair in reviewbot.sops.yaml (encrypted;
        # only the key structure is read here). The KV document itself is operator-written and checked on the host.
        import yaml
        job = (ROOT / "kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml").read_text(encoding="utf-8")
        script = next(d for d in yaml.safe_load_all(job) if d and d.get("kind") == "ConfigMap")["data"]
        script = next(iter(script.values()))
        loop = script[script.index("for host in reviewer-1 reviewer-2; do"):]
        loop = loop[:loop.index("done") + 4]
        self.assertIn('path "af/data/reviewers/${host}" { capabilities = ["read"] }', loop)
        self.assertIn("token_explicit_max_ttl=720h", loop)
        sops = yaml.safe_load((ROOT / "ansible/secrets/reviewbot.sops.yaml").read_text(encoding="utf-8"))
        for host in ("reviewer-1", "reviewer-2"):
            if not reviewer_vars(host)["pr_reviewer_packaged_secrets_from_openbao"]:
                continue
            with self.subTest(host=host):
                self.assertIn(host, loop.split(";")[0])
                pair = sops["reviewbot_openbao_credentials"][host]
                self.assertEqual({"role_id", "secret_id"}, set(pair))
                for value in pair.values():
                    self.assertTrue(value.startswith("ENC[AES256_GCM,"), "the bootstrap pair must stay encrypted")

    def test_only_the_selected_service_can_start_or_restart(self):
        # Service selection only: the OpenBao render (and its agent restart) is covered elsewhere.
        self.values.update(pr_reviewer_mode="legacy", pr_reviewer_packaged_secrets_from_openbao=False)
        old, new = "reviewbot.service", "reviewer.service"
        old_files = ["config.json.j2", "reviewbot.service.j2"]
        new_files = ["config.toml.j2", "reviewer.service.j2"]
        metrics = ["reviewer-metrics.service.j2", "reviewer-metrics.timer.j2",
                   ("reviewer-metrics.timer", True, "started"), ("reviewer-metrics.service", None, "started")]
        legacy = old_files + [(old, True, "started"), (old, None, "restarted")]
        units = [{"item": name, "status": {"LoadState": "loaded"}} for name in (old, new)]
        self.values.update(pr_reviewer_units={"results": units}, pr_reviewer_pending={"stat": {"exists": True}})
        stop_old, stop_new = (old, False, "stopped"), (new, False, "stopped")
        tasks = self.main + self.tasks("handlers/main.yml")
        units[1]["status"]["LoadState"] = "not-found"
        self.assertEqual(legacy, list(self.actions(tasks)))
        with mock.patch.dict(self.values, pr_reviewer_legacy_pat=""):
            self.assertNotIn((old, True, "started"), list(self.actions(self.main)))
        self.values["pr_reviewer_mode"] = "staged"
        self.assertEqual(new_files + [stop_new] + legacy, list(self.actions(tasks)))
        units[1]["status"]["LoadState"] = "loaded"
        def services(actions):
            # The render's own agent config and readiness unit are allowed; nothing else may differ.
            return [a for a in actions
                    if not (isinstance(a, str) and ("openbao" in a or "reviewer-secrets-ready" in a))
                    and not (isinstance(a, tuple) and a[0] == "reviewer-secrets-ready.service")]

        for flag in (False, True):
            for mode, expected in {
                "legacy": [stop_new] + legacy,
                "staged": new_files + [stop_new] + legacy,
                "off": [stop_old, stop_new],
                "packaged": new_files + [stop_old, (new, True, "restarted")] + metrics,
            }.items():
                with self.subTest(mode=mode, openbao=flag):
                    self.values.update(pr_reviewer_mode=mode, pr_reviewer_packaged_secrets_from_openbao=flag)
                    self.assertEqual(expected, services(self.actions(tasks)))
        self.values["pr_reviewer_packaged_secrets_from_openbao"] = False
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_pending={"stat": {"exists": False}})
        self.assertEqual([(new, True, "started")] + metrics, list(self.actions(tasks))[-5:])

    def test_reviewbot_tag_selects_metrics_install_and_cleanup(self):
        metrics, = [task for task in self.main if task.get("ansible.builtin.import_tasks") == "metrics.yml"]
        self.assertIn("reviewbot", metrics["tags"])
        self.assertTrue(self.matches(metrics["when"]))
        install, cleanup = self.tasks("tasks/metrics.yml")
        for mode in ("legacy", "staged", "off", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertEqual(mode == "packaged", self.matches(install["when"]))
            self.assertEqual(mode != "packaged", self.matches(cleanup["when"]))

    def test_metrics_exporter_isolated_from_reviewer(self):
        install, _ = self.tasks("tasks/metrics.yml")
        group, directory = install["block"][:2]
        self.assertEqual("reviewer-textfile", group["ansible.builtin.group"]["name"])
        self.assertEqual(dict(path="/var/lib/prometheus/node-exporter", state="directory", owner="root",
                              group="reviewer-textfile", mode="0775"), directory["ansible.builtin.file"])
        play, = self.tasks("../../reviewers.yml")
        collector, = [r for r in play["roles"] if r["role"] == "node_exporter"]
        self.assertNotIn("node_exporter_textfile_dir_group", collector["vars"])
        service = self.render((self.role / "templates/reviewer-metrics.service.j2").read_text())
        self.assertNotIn("SupplementaryGroups=" + self.values["pr_reviewer_user"], service)
        for line in ("DynamicUser=yes", "SupplementaryGroups=reviewer-textfile", "ProtectSystem=strict",
                     "ReadWritePaths=/var/lib/prometheus/node-exporter", "IPAddressDeny=any",
                     "IPAddressAllow=127.0.0.1",
                     "InaccessiblePaths=/etc/reviewer /var/lib/reviewer -/run/reviewer-secrets -/run/credentials"):
            self.assertIn(line, service.splitlines())

    def test_metrics_timer_and_cleanup_on_rollback(self):
        install, cleanup = self.tasks("tasks/metrics.yml")
        timer, service = "reviewer-metrics.timer", "reviewer-metrics.service"
        def unit(name):
            return self.render((self.role / "templates" / (name + ".j2")).read_text())

        self.assertIn("OnUnitActiveSec=60s", unit(timer))
        self.assertIn("WantedBy=timers.target", unit(timer))
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/reviewer/reviewer-metrics.py", unit(service))
        self.assertNotIn("LoadCredential", unit(service))
        inspect, stop, remove, reload = cleanup["block"]
        self.assertEqual([timer, service], inspect["loop"])
        self.assertIn("systemctl show", inspect["ansible.builtin.command"])
        self.assertFalse(inspect["changed_when"])
        for rc, stdout, failed in [(0, "loaded", False), (0, "not-found", False), (4, "not-found", False),
                                   (1, "", True), (0, "", True), (4, "loaded", True)]:
            self.values[inspect["register"]] = dict(rc=rc, stdout=stdout)
            self.assertEqual(failed, self.matches(inspect["failed_when"]))
        self.assertEqual("absent", remove["ansible.builtin.file"]["state"])
        self.assertCountEqual(["/etc/systemd/system/" + timer, "/etc/systemd/system/" + service,
                               "/opt/reviewer/reviewer-metrics.py", "/var/lib/prometheus/node-exporter/reviewer.prom"],
                              remove["loop"])
        self.assertTrue(reload["ansible.builtin.systemd_service"]["daemon_reload"])
        self.values.update(item={"item": timer})
        self.assertEqual("False", self.render(stop["ansible.builtin.systemd_service"]["enabled"]))
        for present in ([], [timer], [service], [timer, service]):
            self.values[inspect["register"]] = {"results": [
                {"item": name, "stdout": "loaded" if name in present else "not-found"} for name in inspect["loop"]]}
            self.assertEqual([(name, "stopped") for name in present],
                             [(name, state) for name, _, state in self.actions([cleanup])])

    def test_metrics_exposition_values_and_unlabelled_samples(self):
        exporter = _load_probe(self.role / "files/reviewer-metrics.py", "reviewer_metrics")
        with mock.patch.object(http.client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            for value in ("NaN", "+Inf", "-Inf", "1.25E+03", "-4E-2", "0"):
                with self.subTest(value=value):
                    body = ('reviewer_up 1\n'
                            f'reviewer_discovery_age_seconds{{repo="o/r", forge="gitea"}} {value}\n'
                            f'reviewer_queue_size {value}\n'
                            f'reviewer_latency_bucket{{le="+Inf",}} {value}\n')
                    response.read.return_value = body.encode()
                    self.assertTrue(exporter.scrape(["o/r"]).startswith(body))

    def test_metrics_export_replaces_only_on_complete_loopback_scrape(self):
        exporter = _load_probe(self.role / "files/reviewer-metrics.py", "reviewer_metrics")
        repos = ["o/r", "o/second"]
        labels = 'kind="claude",instance="reviewer-1"'
        partial = ('# HELP reviewer_up Process responding to this scrape.\n# TYPE reviewer_up gauge\n'
                   f'reviewer_up{{{labels}}} 1\n'
                   f'reviewer_discovery_age_seconds{{{labels},forge="gitea",repo="o/r"}} 42.0\n')
        metrics = partial + f'reviewer_discovery_age_seconds{{{labels},forge="gitea",repo="o/second"}} 7\n'
        with tempfile.TemporaryDirectory() as d, mock.patch.object(http.client, "HTTPConnection") as connect:
            path = pathlib.Path(d) / "reviewer.prom"
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = (metrics + "# TYPE other gauge\nother 1\n").encode()
            with mock.patch.object(exporter.time, "time", return_value=1234):
                exporter.export(path, repos)
            connect.assert_called_once_with("127.0.0.1", 8478, timeout=10)
            conn.request.assert_called_once_with("GET", "/metrics")
            expected = metrics + ("# HELP reviewer_export_timestamp_seconds Unix time of the last successful reviewer export.\n"
                                  "# TYPE reviewer_export_timestamp_seconds gauge\nreviewer_export_timestamp_seconds 1234\n")
            self.assertEqual(expected, path.read_text())
            self.assertEqual(0o644, path.stat().st_mode & 0o777)
            inode = path.stat().st_ino
            for status, body in [(503, metrics), (200, ""), (200, metrics[:-1]), (200, metrics.splitlines()[2] + "\n"),
                                 (200, partial), (200, metrics.replace("o/second", "o/unexpected")),
                                 (200, metrics.replace("o/second", "o/r")),
                                 (200, metrics.replace('repo="o/r"', 'repo="o/r",repo="o/r"')),
                                 (200, metrics.replace('repo="o/r"', 'other_repo="o/r"')),
                                 (200, metrics.replace('forge="gitea"', 'forge="other"')),
                                 (200, metrics.replace('kind="claude"', 'kind=claude')),
                                 (200, metrics.replace("42.0", "bad")), (200, metrics + "reviewer_broken 0 1\n")]:
                response.status, response.read.return_value = status, body.encode()
                with self.assertRaises((RuntimeError, ValueError)):
                    exporter.export(path, repos)
                self.assertEqual(inode, path.stat().st_ino)
                self.assertEqual(expected, path.read_text())
            response.read.return_value = metrics.encode()
            with mock.patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
                exporter.export(path, repos)
            self.assertEqual([path], list(path.parent.iterdir()))
            self.assertEqual(expected, path.read_text())
            exporter.export(path, repos)
            self.assertNotEqual(inode, path.stat().st_ino)

    def discover_legacy_timers(self):
        discover, _, _ = self.tasks("tasks/stop-legacy-timers.yml")
        command = discover["ansible.builtin.command"]
        self.assertIn("/files/legacy-timers.sh", command["stdin"])
        script = (self.role / "files/legacy-timers.sh").read_text()
        stub = """
        systemctl() {
            case "$1" in
                list-unit-files) printf '%s\\n' 'reviewbot.timer enabled' 'other.timer disabled' 'unrelated.timer enabled' ;;
                list-units) printf '%s\\n' 'reviewbot.timer loaded' 'reviewbot-retry.timer loaded' ;;
                show) case "${!#}" in
                    other.timer) echo reviewbot.service ;;
                    unrelated.timer) echo other.service ;;
                    *) return 2 ;;
                esac ;;
                *) return 2 ;;
            esac
        }
        """
        result = _SUBPROCESS_RUN_AT_IMPORT(command["argv"], input=stub + script, text=True,
                                           capture_output=True, timeout=5, check=True)
        return result.stdout.splitlines()

    def test_legacy_timers_stopped_before_services_even_without_removal(self):
        discover, stop, verify = self.tasks("tasks/stop-legacy-timers.yml")
        timers = self.discover_legacy_timers()
        self.assertEqual(["other.timer", "reviewbot-retry.timer", "reviewbot.timer"], timers)
        self.assertEqual("{{ pr_reviewer_legacy_timers.stdout_lines }}", stop["loop"])
        self.assertEqual(stop["loop"], verify["loop"])
        self.assertEqual("{{ item }}", verify["ansible.builtin.systemd_service"]["name"])
        for active, enabled in (("inactive", "disabled"), ("active", "disabled"), ("inactive", "enabled-runtime")):
            self.values[verify["register"]] = {"status": dict(ActiveState=active, UnitFileState=enabled)}
            self.assertEqual(active == "active" or enabled != "disabled", self.matches(verify["failed_when"]))
        self.values.update(pr_reviewer_units={"results": [{"item": "reviewbot.service",
                                                           "status": {"LoadState": "loaded"}}]},
                           pr_reviewer_pending={"stat": {"exists": False}})
        self.values[discover["register"]] = {"stdout_lines": timers}
        for mode in ("off", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            expected = [(timer, False, "stopped") for timer in timers] + [("reviewbot.service", False, "stopped")]
            if mode == "packaged":
                expected.append(("reviewer.service", True, "started"))
                expected.extend([("reviewer-metrics.timer", True, "started"),
                                 ("reviewer-metrics.service", None, "started")])
            self.assertEqual(expected, [a for a in self.actions(self.main) if isinstance(a, tuple)
                                        and a[0] != "reviewer-secrets-ready.service"])

    def test_refuse_unknown_modes_missing_pins_mixed_units_and_failed_stop(self):
        mode = self.mode["ansible.builtin.assert"]["that"]
        pins = self.pins["ansible.builtin.assert"]["that"]
        mixed = self.mixed["ansible.builtin.assert"]["that"]
        self.assertTrue(self.matches(mode))
        self.values["pr_reviewer_mode"] = "typo"
        self.assertFalse(self.matches(mode))
        pin_gate = self.pins["when"]
        for selection in ("legacy", "off"):
            self.values["pr_reviewer_mode"] = selection
            self.assertFalse(self.matches(pin_gate))
        for selection in ("staged", "packaged"):
            self.values["pr_reviewer_mode"] = selection
            self.assertTrue(self.matches(pin_gate))
            self.assertTrue(self.matches(pins))
            for bad in (dict(pr_reviewer_wheel_url=""), dict(pr_reviewer_wheel_sha256=""),
                        dict(pr_reviewer_wheel_sha256="bad"),
                        dict(pr_reviewer_wheel_url="https://example.org/reviewer-1.0-py3-none-any.whl")):
                with mock.patch.dict(self.values, bad):
                    self.assertFalse(self.matches(pins))
        self.values.update(groups={"reviewers": ["a", "b"]}, ansible_play_batch=["a", "b"],
                           hostvars={"a": {"pr_reviewer_mode": "packaged"}, "b": {}})
        self.assertFalse(self.matches(mode))
        self.values["hostvars"]["b"]["pr_reviewer_mode"] = "packaged"
        self.assertTrue(self.matches(mode))
        enabled = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "inactive"}
        peer = dict(enabled)
        self.values["pr_reviewer_units"] = {"results": [{"status": enabled}, {"status": peer}]}
        self.assertFalse(self.matches(mixed))
        peer["UnitFileState"] = "disabled"
        self.assertTrue(self.matches(mixed))
        self.values["pr_reviewer_stopped"] = {"status": peer}
        self.assertFalse(self.matches(self.block[-1]["failed_when"]))
        peer["ActiveState"] = "active"
        self.assertTrue(self.matches(self.block[-1]["failed_when"]))

    def passes_switch_checks(self):
        for task in (self.fleet, self.rollback, self.mixed):
            if not self.matches(task.get("when", [])):
                continue
            for name, expr in task.get("vars", {}).items():
                self.values[name] = self.env.compile_expression(expr.strip()[2:-2])(self.values)
            if not self.matches(task["ansible.builtin.assert"]["that"]):
                return False
        return True

    def test_fleet_requires_exact_inventory_and_both_hosts_in_batch(self):
        hosts = ["reviewer-1", "reviewer-2"]
        self.assertEqual(hosts, self.values["pr_reviewer_expected_hosts"])
        self.values.update(inventory_hostname=hosts[0], ansible_play_batch=hosts,
                           pr_reviewer_units={"results": []})
        for mode in ("off", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            for group in (None, [], hosts[:1], hosts + ["extra"], ["reviewer-1", "other"]):
                with self.subTest(mode=mode, group=group):
                    self.values.update(groups={} if group is None else {"reviewers": group})
                    self.assertFalse(self.passes_switch_checks())
            self.values.update(groups={"reviewers": hosts[::-1]})
            self.assertTrue(self.passes_switch_checks())
            with mock.patch.dict(self.values, ansible_play_batch=hosts[:1]):
                self.assertFalse(self.passes_switch_checks())

    def test_partial_batch_after_staging_and_dev_worker_opt_in(self):
        mode = self.mode["ansible.builtin.assert"]["that"]
        inactive = dict(LoadState="loaded", UnitFileState="disabled", ActiveState="inactive")
        legacy = dict(inactive, UnitFileState="enabled", ActiveState="active")
        self.values.update(groups={"reviewers": ["a", "b"]}, ansible_play_batch=["a"],
                           hostvars={"a": {}, "b": {}},
                           pr_reviewer_units={"results": [{"item": "reviewbot.service", "status": legacy},
                                                          {"item": "reviewer.service", "status": inactive}]})
        for selection in ("legacy", "staged", "off", "packaged"):
            for host in self.values["hostvars"].values():
                host["pr_reviewer_mode"] = selection
            self.values.update(pr_reviewer_mode=selection)
            self.assertTrue(self.matches(mode))
            fleet = selection in ("off", "packaged")
            self.assertEqual(fleet, self.render(self.main[0]["any_errors_fatal"]) == "True")
            self.assertEqual(not fleet, self.passes_switch_checks())
        self.values.update(inventory_hostname="worker", ansible_play_batch=["worker"], pr_reviewer_mode="legacy")
        self.assertTrue(self.matches(mode) and self.passes_switch_checks())

    def test_removal_requires_both_hosts_in_packaged_mode_and_the_same_switch(self):
        gate = self.mode["ansible.builtin.assert"]["that"]
        fleet = self.fleet["ansible.builtin.assert"]["that"]
        hosts = self.values["pr_reviewer_expected_hosts"]
        defaults = self.tasks("defaults/main.yml")
        self.assertIs(False, defaults["pr_reviewer_legacy_removed"])
        digests = ("pr_reviewer_legacy_archive_sha256", "pr_reviewer_legacy_manifest_sha256")
        for key in digests:
            self.assertEqual("", defaults[key])
        self.values.update(inventory_hostname=hosts[0], ansible_play_batch=hosts, groups={"reviewers": hosts},
                           hostvars={h: {} for h in hosts}, pr_reviewer_legacy_removed=True)
        for mode in ("legacy", "staged", "off", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            for peer in self.values["hostvars"].values():
                peer.update(pr_reviewer_mode=mode, pr_reviewer_legacy_removed=True)
            self.assertEqual(mode in ("off", "packaged"), self.matches(gate))
            if mode == "off":
                self.assertTrue(self.matches(fleet), "emergency stop needs no escrow digests")
                self.assertFalse(self.matches(self.main[-1]["when"]))
                self.values["pr_reviewer_units"] = {"results": [
                    {"item": name, "status": {"LoadState": "loaded"}}
                    for name in ("reviewbot.service", "reviewer.service")]}
                self.assertEqual([("reviewbot.service", False, "stopped"), ("reviewer.service", False, "stopped")],
                                 list(self.actions(self.main)))
            with mock.patch.dict(self.values, pr_reviewer_legacy_removed=False):
                self.assertFalse(self.matches(gate))
        peer = self.values["hostvars"][hosts[1]]
        for override in ({"pr_reviewer_mode": "legacy"}, {"pr_reviewer_legacy_removed": False},
                         {"pr_reviewer_legacy_removed": "true"}):
            with mock.patch.dict(peer, override):
                self.assertFalse(self.matches(gate))
        del peer["pr_reviewer_legacy_removed"]
        self.assertFalse(self.matches(gate))
        peer["pr_reviewer_legacy_removed"] = True
        self.assertTrue(self.matches(gate))
        self.values.update(pr_reviewer_legacy_archive_sha256="b" * 64, pr_reviewer_legacy_manifest_sha256="c" * 64)
        for key in digests:
            for bad in ("", None, 1, "a" * 63, "a" * 65, "z" * 64, "a" * 64 + "\n"):
                with mock.patch.dict(self.values, {key: bad}):
                    self.assertFalse(self.matches(fleet))
        self.assertTrue(self.matches(fleet))
        with mock.patch.dict(self.values, ansible_play_batch=hosts[:1]):
            self.assertFalse(self.matches(fleet))

    def test_legacy_manifest_matches_escrow_and_detects_deployment_drift(self):
        tasks = self.tasks("tasks/remove-legacy.yml")
        task, = [t for t in tasks if t.get("register") == "pr_reviewer_legacy_manifest"]
        self.assertLess(tasks.index(task), next(i for i, t in enumerate(tasks) if "ansible.builtin.assert" in t))
        command = task["ansible.builtin.command"]
        self.assertEqual("/", command["chdir"])
        self.assertIn("/files/legacy-manifest.py", command["stdin"])
        source = (self.role / "files/legacy-manifest.py").read_bytes()
        self.assertNotIn(b"hashlib.file_digest", source)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            def run(*args, ok=True):
                argv = command["argv"][:3] + (list(args) or ["--timers=[]"])
                result = _SUBPROCESS_RUN_AT_IMPORT(argv, input=source, cwd=root, capture_output=True, timeout=10)
                self.assertEqual(ok, result.returncode == 0, result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)
                return result.stdout

            units = root / "etc/systemd/system"
            units.mkdir(parents=True)
            run(ok=False)
            lib = root / "usr/local/lib/reviewbot"
            required = [lib / name for name in ("reviewbot.py", "review_chunks.py", "review_chunk_adapter.py")]
            required += [root / "etc/reviewbot/config.json", units / "reviewbot.service"]
            extras = [units / name for name in ("reviewbot.service.d/a.conf", "reviewbot.timer",
                                                "reviewbot.timer.d/b.conf", "reviewbot-backup.timer",
                                                "reviewbot-backup.timer.d/.hidden")]
            for path in required + extras + [units / "reviewer.service", root / "etc/reviewbot/pat"]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
            manifest = run()
            entries = json.loads(manifest)
            self.assertEqual({str(p.relative_to(root)) for p in required + extras},
                             {name for name, value in entries.items() if value["type"] == "file"})
            self.assertEqual({"type": "file", "mode": required[0].stat().st_mode & 0o7777,
                              "uid": os.getuid(), "gid": os.getgid(), "sha256": hashlib.sha256(b"fixture").hexdigest()},
                             entries["usr/local/lib/reviewbot/reviewbot.py"])
            self.assertEqual("directory", entries["etc/reviewbot"]["type"])
            with tarfile.open(root / "files.tar", "w") as archive:
                for name in entries:
                    archive.add(root / name, arcname=name, recursive=False)
            self.assertEqual(manifest, run("--tar", "files.tar"))
            large = b"x" * (1024 * 1024) + b"tail"
            required[0].write_bytes(large)
            self.assertEqual(hashlib.sha256(large).hexdigest(),
                             json.loads(run())[str(required[0].relative_to(root))]["sha256"])
            required[0].write_bytes(b"fixture")
            for path in required + extras:
                with self.subTest(path=path.name):
                    path.write_bytes(b"changed")
                    self.assertNotEqual(manifest, run())
                    path.unlink()
                    if path in required:
                        run(ok=False)
                    else:
                        self.assertNotEqual(manifest, run())
                    path.symlink_to(units / "reviewer.service")
                    run(ok=False)
                    path.unlink()
                    path.write_bytes(b"fixture")
            self.assertEqual(manifest, run())
            (units / "reviewbot-new.timer").write_bytes(b"fixture")
            self.assertNotEqual(manifest, run())

    def test_removal_archive_barrier_and_repeat_convergence(self):
        tasks = self.tasks("tasks/remove-legacy.yml")
        check, = [t for t in tasks if "ansible.builtin.assert" in t]
        stats = {t["register"]: t["ansible.builtin.stat"] for t in tasks if "ansible.builtin.stat" in t}
        db = stats["pr_reviewer_legacy_db"]
        self.assertEqual("/var/lib/reviewbot/state.sqlite", db["path"])
        self.assertEqual("sha256", db["checksum_algorithm"])
        sidecar, = [t for t in tasks if t.get("register") == "pr_reviewer_legacy_sidecar"]
        self.assertEqual(["wal", "journal"], sidecar["loop"])
        for stat, unsafe in [({"exists": False}, False), (dict(exists=True, isreg=False), True),
                             (dict(exists=True, isreg=True, size=1), True),
                             (dict(exists=True, isreg=True, size=0), False)]:
            self.values[sidecar["register"]] = {"stat": stat}
            self.assertEqual(unsafe, self.matches(sidecar["failed_when"]))

        digest = hashlib.sha256(b"frozen").hexdigest()
        manifest = hashlib.sha256(b"files").hexdigest()
        content = f"{digest}:{manifest}"
        progress = content + "\nfiles"

        def report(status):
            return {"stdout": json.dumps({"status": status, "progress": progress})}

        hosts = self.values["pr_reviewer_expected_hosts"]
        regular = dict(exists=True, isreg=True, size=123, checksum=digest)
        missing = dict(exists=False)
        self.values.update(groups={"reviewers": hosts}, ansible_play_batch=hosts,
                           pr_reviewer_legacy_archive_sha256=digest, pr_reviewer_legacy_db={"stat": regular},
                           pr_reviewer_legacy_manifest_sha256=manifest, pr_reviewer_legacy_manifest=report("verified"),
                           pr_reviewer_legacy_dir={"stat": dict(exists=True, isdir=True)},
                           pr_reviewer_legacy_progress={"stat": missing},
                           pr_reviewer_legacy_receipt={"stat": missing})
        gate = check["ansible.builtin.assert"]["that"]
        self.assertTrue(self.matches(gate))
        with mock.patch.dict(self.values, ansible_play_batch=hosts[:1]):
            self.assertFalse(self.matches(gate))
        with mock.patch.dict(self.values, pr_reviewer_legacy_dir={"stat": dict(exists=True, isdir=False)}):
            self.assertFalse(self.matches(gate))

        def record(body):
            return dict(exists=True, isreg=True, uid=0, mode="0600", checksum=hashlib.sha256(body.encode()).hexdigest())

        for key, task, body in (("pr_reviewer_legacy_progress", tasks[tasks.index(check) + 1], progress),
                                ("pr_reviewer_legacy_receipt", tasks[-3], content)):
            previous = record(body)
            marker = task["ansible.builtin.copy"]
            self.assertEqual(stats[key]["path"], marker["dest"])
            self.assertEqual("sha256", stats[key]["checksum_algorithm"])
            self.assertEqual(("root", "0600", body),
                             (marker["owner"], marker["mode"], self.render(marker["content"])))
            with mock.patch.dict(self.values, pr_reviewer_legacy_manifest=report("absent"),
                                 **{key: {"stat": previous}}):
                self.assertTrue(self.matches(gate), "a matching record permits finishing leftover state")
                for bad in (dict(previous, checksum="a" * 64), dict(previous, uid=1),
                            dict(previous, mode="0666"), dict(previous, isreg=False)):
                    self.values[key] = {"stat": bad}
                    self.assertFalse(self.matches(gate))
                self.values[key] = {"stat": previous}
                for bad in (dict(regular, checksum="a" * 64), dict(regular, size=0), dict(regular, isreg=False), missing):
                    self.values["pr_reviewer_legacy_db"] = {"stat": bad}
                    self.assertFalse(self.matches(gate))
        for wrong in ("partial", "resuming", "absent", "a" * 64, ""):
            with mock.patch.dict(self.values, pr_reviewer_legacy_manifest=report(wrong)):
                self.assertFalse(self.matches(gate))
                self.values["pr_reviewer_legacy_progress"] = {"stat": record(progress)}
                self.assertEqual(wrong in ("resuming", "absent"), self.matches(gate))
            with mock.patch.dict(self.values, pr_reviewer_legacy_manifest=report(wrong),
                                 pr_reviewer_legacy_receipt={"stat": previous}):
                self.assertEqual(wrong == "absent", self.matches(gate))
        for receipt in (missing, previous):
            self.values["pr_reviewer_legacy_receipt"]["stat"] = receipt
            with mock.patch.dict(self.values, pr_reviewer_legacy_dir={"stat": missing}):
                self.assertFalse(self.matches(gate), "a receipt cannot authorize deletion of reappearing files")
                with mock.patch.dict(self.values, pr_reviewer_legacy_manifest=report("absent")):
                    self.assertEqual(receipt == previous, self.matches(gate))
                    self.assertFalse(self.matches(tasks[-2]["when"]))
                    for key in ("pr_reviewer_legacy_archive_sha256", "pr_reviewer_legacy_manifest_sha256"):
                        with mock.patch.dict(self.values, {key: "a" * 64}):
                            self.assertFalse(self.matches(gate))

    def test_resume_after_every_removal_step(self):
        # Replay each interrupted prefix against the actual manifest helper and
        # Ansible gate. Apply file mutations only to an in-memory deployment.
        tasks = self.tasks("tasks/remove-legacy.yml")
        check, = [t for t in tasks if "ansible.builtin.assert" in t]
        command, verify = [t["ansible.builtin.command"] for t in tasks if "ansible.builtin.command" in t]
        self.assertEqual(command, verify)
        source = (self.role / "files/legacy-manifest.py").read_bytes()
        hosts = self.values["pr_reviewer_expected_hosts"]
        db = "/var/lib/reviewbot/state.sqlite"
        units = "/etc/systemd/system/"
        timers = self.discover_legacy_timers()
        other = units + "other.timer"
        unrelated = {units + "unrelated.timer": b"[Timer]\nUnit=other.service\n"}
        initial = dict.fromkeys([db, units + "reviewbot.service", units + "reviewbot.timer",
                                 units + "reviewbot-retry.timer", units + "reviewbot.service.d/override.conf",
                                 "/etc/reviewbot/config.json", "/etc/reviewbot/router-key", "/etc/sudoers.d/reviewbot-llm",
                                 self.values["pr_reviewer_textfile"], "/usr/local/lib/reviewbot/reviewbot.py",
                                 "/usr/local/lib/reviewbot/review_chunks.py", "/usr/local/lib/reviewbot/review_chunk_adapter.py"],
                                b"fixture")
        initial.update(unrelated)
        initial[other] = b"[Timer]\nUnit=reviewbot.service\n"
        initial[other + ".d/retry.conf"] = b"[Timer]\nOnBootSec=10m\n"

        def manifest(files, *, escrow=False, mode=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                (root / units.lstrip("/")).mkdir(parents=True)
                for path, data in files.items():
                    dest = root / path.lstrip("/")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                if mode is not None:
                    (root / "etc/reviewbot/config.json").chmod(mode)
                if escrow:
                    argv = command["argv"][:3] + ["--timers", json.dumps(timers)]
                else:
                    argv = [self.render(arg) for arg in command["argv"]]
                return _SUBPROCESS_RUN_AT_IMPORT(argv, input=source, cwd=root, capture_output=True,
                                                 timeout=10, check=True).stdout

        archive = hashlib.sha256(initial[db]).hexdigest()
        original = manifest(initial, escrow=True)
        entries = json.loads(original)
        for path in (other, other + ".d/retry.conf"):
            self.assertEqual(hashlib.sha256(initial[path]).hexdigest(), entries[path.lstrip("/")]["sha256"])
        self.assertNotIn("etc/systemd/system/unrelated.timer", entries)
        digest = hashlib.sha256(original).hexdigest()
        self.values.update(groups={"reviewers": hosts}, ansible_play_batch=hosts,
                           pr_reviewer_legacy_archive_sha256=archive, pr_reviewer_legacy_manifest_sha256=digest)

        def converge(files):
            # A new play can no longer discover other.timer once its file is gone.
            self.values["pr_reviewer_legacy_timers"] = {"stdout_lines": [t for t in timers if units + t in files]}
            for task in tasks:
                if "ansible.builtin.stat" in task and "loop" not in task:
                    path = task["ansible.builtin.stat"]["path"]
                    directory = any(p.startswith(path + "/") for p in files)
                    stat = dict(exists=directory or path in files, isdir=directory, isreg=path in files)
                    if path in files:
                        stat.update(size=len(files[path]), checksum=hashlib.sha256(files[path]).hexdigest(),
                                    mode="0600", uid=0)
                    self.values[task["register"]] = {"stat": stat}
            self.values["pr_reviewer_legacy_manifest"] = {"stdout": manifest(files)}
            self.assertTrue(self.matches(check["ansible.builtin.assert"]["that"]), list(files))
            for task in tasks[tasks.index(check) + 1:]:
                if "ansible.builtin.systemd_service" in task or not self.matches(task.get("when", [])):
                    continue
                if "ansible.builtin.command" in task:
                    self.values[task["register"]] = {"stdout": manifest(files), "rc": 0}
                    self.assertFalse(self.matches(task["failed_when"]))
                    yield "verified absent"
                elif "ansible.builtin.copy" in task:
                    marker = task["ansible.builtin.copy"]
                    files[marker["dest"]] = self.render(marker["content"]).encode()
                    yield marker["dest"]
                elif "community.general.ufw" in task:
                    yield "firewall"
                else:
                    loop = task.get("loop", [None])
                    if isinstance(loop, str):
                        loop = self.env.compile_expression(loop[2:-2])(self.values)
                    for item in loop:
                        self.values["item"] = self.render(item) if isinstance(item, str) else item
                        path = self.render(task["ansible.builtin.file"]["path"])
                        for name in list(files):
                            if name == path or name.startswith(path + "/"):
                                del files[name]
                        yield path

        files = initial.copy()
        steps = []
        for step in converge(files):
            steps.append(step)
            with self.subTest(interrupted_after=step), mock.patch.dict(self.values):
                if step == other:
                    self.assertIn(other + ".d/retry.conf", files)
                    with self.assertRaises(subprocess.CalledProcessError):
                        list(converge({**files, other + ".d/retry.conf": b"modified"}))
                if step == units + "reviewbot.service":
                    progress = "/var/lib/reviewbot-removing.sha256"
                    self.assertEqual(f"{archive}:{digest}\n".encode() + original.rstrip(), files[progress])
                    for path, data in (("/etc/reviewbot/config.json", b"modified"),
                                       (units + "reviewbot-new.timer", b"added"),
                                       (units + "reviewbot.service.d/.new", b"added"),
                                       ("/usr/local/lib/reviewbot/new.py", b"added"),
                                       (progress, files[progress].replace(b'"uid": ', b'"uid": 1'))):
                        with self.subTest(drift=path), self.assertRaises(subprocess.CalledProcessError):
                            list(converge({**files, path: data}))
                    with self.assertRaises(subprocess.CalledProcessError):
                        manifest(files, mode=0o700)
                resumed = files.copy()
                list(converge(resumed))
                self.assertEqual({**unrelated, "/var/lib/reviewbot-removed.sha256": f"{archive}:{digest}".encode()}, resumed)
        self.assertLess(steps.index(other), steps.index(other + ".d"))
        self.assertLess(steps.index(other + ".d"), steps.index("verified absent"))
        self.assertLess(steps.index("verified absent"), steps.index("/var/lib/reviewbot-removed.sha256"))

    def test_removal_only_touches_legacy_after_activation(self):
        retire = self.main[-1]
        self.assertTrue(retire["any_errors_fatal"])
        self.assertEqual("remove-legacy.yml", retire["block"][0]["ansible.builtin.import_tasks"])
        for mode in ("legacy", "staged", "off", "packaged"):
            for removed in (False, True):
                self.values.update(pr_reviewer_mode=mode, pr_reviewer_legacy_removed=removed)
                self.assertEqual(mode == "packaged" and removed, self.matches(retire["when"]))
                with mock.patch.dict(self.values, ansible_check_mode=True):
                    self.assertFalse(self.matches(retire["when"]))
        self.assertFalse(self.matches(self.main[1]["when"]))  # includes the legacy hook and SOPS copies
        tasks = self.tasks("tasks/remove-legacy.yml")
        check, = [i for i, t in enumerate(tasks) if "ansible.builtin.assert" in t]
        self.assertFalse(any("ansible.builtin.file" in t or "community.general.ufw" in t
                             for t in tasks[:check]))
        service = tasks[0]
        self.assertEqual("reviewbot.service", service["ansible.builtin.systemd_service"]["name"])
        for state in ("inactive", "active"):
            self.values[service["register"]] = {"status": {"ActiveState": state}}
            self.assertEqual(state == "active", self.matches(service["failed_when"]))
        after = tasks[check + 1:]

        def named(name):
            found = [t for t in after if t.get("name") == name]
            self.assertEqual(1, len(found), f"remove-legacy.yml: one task named {name!r} after the check")
            return found[0]

        progress = named("Save the complete verified manifest once before any deletion")
        files = named("Remove the legacy service, helpers, credentials and stale metrics")
        overrides = named("Remove local legacy timers and drop-ins")
        reload = named("Reload systemd after legacy unit removal")
        verify = named("Verify the deployment including every local timer and drop-in is gone")
        receipt = named("Record both verified archive digests for subsequent converges")
        state = named("Remove the archived legacy state last")
        clear = named("Clear the progress marker after state removal")
        # The webhook port's closes, one per allow rule in legacy.yml (Home, and the nodes' zone since #2996), come
        # right after the progress marker. Nothing else runs after the check, and the order is the removal's.
        closes = [t for t in after if "community.general.ufw" in t]
        self.assertEqual([progress, *closes, files, overrides, reload, verify, receipt, state, clear], after)
        for status in ("absent", "resuming", "verified"):
            self.values[verify["register"]] = {"rc": 0, "stdout": json.dumps({"status": status})}
            self.assertEqual(status != "absent", self.matches(verify["failed_when"]))
        legacy = self.tasks("tasks/legacy.yml")
        allows = [t for t in legacy if "community.general.ufw" in t]
        self.assertTrue(allows, "legacy.yml opens the webhook port")
        self.assertEqual(len(allows), len(closes), "each webhook allow rule in legacy.yml has its close")
        for allow, close in zip(allows, closes):
            rule = dict(allow["community.general.ufw"])
            rule.pop("comment")
            self.assertEqual(dict(rule, delete=True), close["community.general.ufw"])
            self.assertEqual(allow.get("loop"), close.get("loop"))
            self.assertEqual("8477", self.render(rule["to_port"]))
        play, = self.tasks("../../reviewers.yml")
        self.assertNotIn("8477", str(play["pre_tasks"]))
        markers = [t["ansible.builtin.copy"]["dest"] for t in (progress, receipt)]
        self.assertEqual(markers, legacy[0]["loop"])
        self.assertEqual({"path": "{{ item }}", "state": "absent"}, legacy[0]["ansible.builtin.file"])
        self.assertEqual({"path": markers[0], "state": "absent"}, clear["ansible.builtin.file"])
        self.assertEqual("{{ (pr_reviewer_legacy_manifest.stdout | from_json).units }}", overrides["loop"])
        self.assertEqual({"path": "{{ item }}", "state": "absent"}, overrides["ansible.builtin.file"])
        self.assertEqual({"path": "{{ item }}", "state": "absent"}, files["ansible.builtin.file"])
        self.values.update(pr_reviewer_router_key_file="/custom/legacy-key", pr_reviewer_textfile="/custom/bot.prom")
        self.assertCountEqual(["/etc/systemd/system/reviewbot.service", "/usr/local/lib/reviewbot",
                               "/etc/reviewbot", "/etc/sudoers.d/reviewbot-llm", "/custom/legacy-key", "/custom/bot.prom"],
                              [self.render(path) for path in files["loop"]])
        self.assertEqual({"daemon_reload": True}, reload["ansible.builtin.systemd_service"])
        self.assertEqual({"path": "/var/lib/reviewbot", "state": "absent"}, state["ansible.builtin.file"])

    def test_leaving_packaged_requires_off_even_without_limit(self):
        hosts = ["reviewer-1", "reviewer-2"]
        stopped = dict(LoadState="loaded", UnitFileState="disabled", ActiveState="inactive")
        status = dict(stopped)
        self.values.update(inventory_hostname=hosts[0], groups={"reviewers": hosts},
                           pr_reviewer_units={"results": [{"item": "reviewbot.service", "status": stopped},
                                                          {"item": "reviewer.service", "status": status}]})
        self.assertTrue(self.rollback["any_errors_fatal"])
        for enabled, active in (("enabled", "inactive"), ("disabled", "active"), ("enabled-runtime", "failed")):
            status.update(UnitFileState=enabled, ActiveState=active)
            for batch in (hosts[:1], hosts):
                self.values.update(ansible_play_batch=batch)
                for mode in ("legacy", "staged", "off"):
                    with self.subTest(batch=batch, mode=mode, enabled=enabled, active=active):
                        self.values.update(pr_reviewer_mode=mode)
                        self.assertEqual(mode == "off" and batch == hosts, self.passes_switch_checks())
        status.update(stopped)
        for mode in ("legacy", "staged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertTrue(self.passes_switch_checks())

    def test_rollback_from_failed_packaged_unit_requires_disablement(self):
        failed = dict(LoadState="loaded", ActiveState="failed", UnitFileState="enabled")
        units = [{"item": "reviewbot.service", "status": dict(failed, ActiveState="inactive", UnitFileState="disabled")},
                 {"item": "reviewer.service", "status": failed}]
        self.values.update(pr_reviewer_units={"results": units}, pr_reviewer_stopped={"status": failed},
                           pr_reviewer_mode="off")
        verify = self.block[-1]["failed_when"]
        self.assertTrue(self.matches(verify))
        self.assertIn(("reviewer.service", False, "stopped"), list(self.actions(self.main)))
        failed["UnitFileState"] = "disabled"
        self.assertFalse(self.matches(verify))
        self.values.update(pr_reviewer_mode="legacy")
        self.assertTrue(self.passes_switch_checks())
        self.assertEqual([("reviewer.service", False, "stopped"), ("reviewbot.service", True, "started")],
                         [a for a in self.actions(self.main) if isinstance(a, tuple)])

    def test_packaged_review_approve(self):
        import tomllib

        template = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        default = self.tasks("defaults/main.yml")["pr_reviewer_review_approve"]
        self.assertIs(default, True)
        conditions = self.approve_check["ansible.builtin.assert"]["that"]
        self.assertIn('-e \'{"pr_reviewer_review_approve": false}\'', self.approve_check["ansible.builtin.assert"]["fail_msg"])
        for mode in ("legacy", "off"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertFalse(self.matches(self.approve_check["when"]))
        # The headline guarantee: the default render is textually what the template hardcoded before.
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_review_approve=default)
        self.assertIn("\napprove = true\n", self.render(template))
        for mode in ("staged", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertTrue(self.matches(self.approve_check["when"]))
            for value in (default, False, "false", 0):
                with self.subTest(mode=mode, value=value):
                    self.values["pr_reviewer_review_approve"] = value
                    self.assertEqual(type(value) is bool, self.matches(conditions))
                    if type(value) is bool:
                        self.assertIs(tomllib.loads(self.render(template))["review"]["approve"], value)

    def test_legacy_and_staged_refuse_a_cap_over_the_chunk_part(self):
        # The legacy chunk adapter passes max_diff_bytes as its part size, which review_chunks.make_plan bounds at
        # 400000; the packaged reviewer splits at its own fixed part. The mode assert holds the rollback to that bound.
        mode = self.mode["ansible.builtin.assert"]["that"]
        for selection, cap, holds in (("legacy", 400000, True), ("staged", 400000, True),
                                      ("legacy", 400001, False), ("staged", 800000, False),
                                      ("legacy", "800000", False), ("packaged", 800000, True), ("off", 800000, True)):
            with self.subTest(mode=selection, cap=cap):
                self.values.update(pr_reviewer_mode=selection, pr_reviewer_max_diff_bytes=cap)
                self.assertIs(holds, self.matches(mode))

    def test_checked_in_cap_renders_as_an_integer_in_the_packaged_config(self):
        import tomllib

        template = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        for host in ("reviewer-1", "reviewer-2"):
            with self.subTest(host=host):
                inventory = reviewer_vars(host)
                self.assertEqual(800000, inventory["pr_reviewer_max_diff_bytes"])
                self.values.update(pr_reviewer_mode=inventory["pr_reviewer_mode"],
                                   pr_reviewer_max_diff_bytes=inventory["pr_reviewer_max_diff_bytes"])
                self.assertEqual("packaged", self.values["pr_reviewer_mode"])
                self.assertTrue(self.matches(self.mode["ansible.builtin.assert"]["that"]))
                self.assertEqual(800000, tomllib.loads(self.render(template))["review"]["max_diff_bytes"])
        self.assertEqual(400000, self.tasks("defaults/main.yml")["pr_reviewer_max_diff_bytes"])

    @unittest.skipUnless(importlib.util.find_spec("reviewer"), "put the pinned reviewer wheel on PYTHONPATH")
    def test_reviewer_loader_accepts_both_approval_settings(self):
        from reviewer.config import load as load_config

        template = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config.toml"
            for host in ("reviewer-1", "reviewer-2"):
                for mode in ("staged", "packaged"):
                    for approve in (True, False):
                        with self.subTest(host=host, mode=mode, approve=approve):
                            self.values.update(reviewer_vars(host), pr_reviewer_mode=mode,
                                               pr_reviewer_reserved_repos=[] if mode == "packaged" else ["cchifor/forge"],
                                               pr_reviewer_review_approve=approve)
                            path.write_text(self.render(template), encoding="utf-8")
                            self.assertIs(load_config(str(path)).approve, approve)

    def test_packaged_reconciliation_interval(self):
        for mode in ("legacy", "off", "staged", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertEqual(mode in ("staged", "packaged"), self.matches(self.settings["when"]))
        for value in (None, True, "60", 60.0, 29, 30, 60, 300, 301, 3600):
            with self.subTest(value=value):
                self.values["pr_reviewer_packaged_reconcile_s"] = value
                valid = type(value) is int and value in (30, 60, 300)
                self.assertEqual(valid, self.matches(self.settings["ansible.builtin.assert"]["that"]))

    def test_longest_reconciliation_interval_stays_under_the_discovery_alert(self):
        # The engine jitters each cycle by x0.8-1.2; allow two minutes of scan time on top.
        bound, = [int(m.group(1)) for c in self.settings["ansible.builtin.assert"]["that"]
                  for m in [re.search(r"pr_reviewer_packaged_reconcile_s <= (\d+)", str(c))] if m]
        rules = (ROOT / "kubernetes/apps/infrastructure/monitoring/reviewer-rules.yaml").read_text()
        threshold = int(re.search(r"reviewer_discovery_age_seconds\{[^}]*\}\) > (\d+)", rules).group(1))
        self.assertLessEqual(bound * 1.2 + 120, threshold)

    def test_seat_shape_and_reservations(self):
        gate = self.seat
        self.values["pr_reviewer_mode"] = "legacy"
        self.assertFalse(self.matches(gate["when"]))
        seat, = self.values["pr_reviewer_llm_seats"]
        for mode in ("staged", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertTrue(self.matches(gate["when"]))
            conditions = gate["ansible.builtin.assert"]["that"]
            with mock.patch.dict(self.values, pr_reviewer_reserved_repos=["cchifor/forge"]):
                self.assertEqual(mode == "staged", self.matches(conditions))
            self.values["pr_reviewer_reserved_repos"] = []
            self.assertTrue(self.matches(conditions))
            for invalid in ([], [seat, seat], [{}], [dict(seat, route="")], [dict(seat, router_url=None)],
                            [dict(seat, models={})], [dict(seat, models=["x"])]):
                with mock.patch.dict(self.values, pr_reviewer_llm_seats=invalid):
                    self.assertFalse(self.matches(conditions))
            with mock.patch.dict(self.values, pr_reviewer_reserved_repos=["chifor/forge"]):
                self.assertFalse(self.matches(conditions))

    def test_poll_skips_only_packaged_ingress_and_hook_lookup(self):
        defaults = self.tasks("defaults/main.yml")
        self.assertEqual("webhook", defaults["pr_reviewer_packaged_intake"])
        gate = self.mode["ansible.builtin.assert"]["that"]
        packaged, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "hooks.yml"]
        legacy, = [t for t in self.tasks("tasks/legacy.yml") if t.get("ansible.builtin.import_tasks") == "hooks.yml"]
        for intake in ("poll", "webhook", "typo", "", False, None):
            self.values.update(pr_reviewer_mode="packaged", pr_reviewer_packaged_intake=intake)
            self.assertEqual(intake in ("webhook", "poll"), self.matches(gate))
        for mode in ("legacy", "staged", "off", "packaged"):
            for intake in ("webhook", "poll"):
                with self.subTest(mode=mode, intake=intake):
                    self.values.update(pr_reviewer_mode=mode, pr_reviewer_packaged_intake=intake)
                    checked = mode == "packaged" and intake == "webhook"
                    self.assertEqual(checked, self.matches(self.ingress["when"]))
                    self.assertEqual(checked, self.matches(packaged["when"]))
                    self.assertEqual(mode in ("legacy", "staged"),
                                     self.matches(self.main[1]["when"]) and self.matches(legacy["when"]))

    def test_packaged_requires_ingress_and_exact_active_hook_before_stop(self):
        gate = self.ingress
        self.assertFalse(self.matches(gate["when"]))
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_packaged_intake="webhook",
                           pr_reviewer_assert_hook_config=False)
        self.assertTrue(self.matches(gate["when"]))
        ready = gate["ansible.builtin.assert"]["that"]
        url = "https://reviewer.example.org/webhook/gitea"
        self.assertFalse(self.matches(ready))
        self.values.update(pr_reviewer_packaged_webhook_url=url)
        self.assertFalse(self.matches(ready))
        self.values.update(pr_reviewer_packaged_ingress_ready=True)
        self.assertTrue(self.matches(ready))
        check, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "hooks.yml"]
        self.assertTrue(self.matches(check["when"]))
        self.assertLess(self.block.index(check), self.block.index(self.block[-2]))
        read, readable, subscribed = self.tasks("tasks/hooks.yml")
        self.values[read["register"]] = {"status": 403}
        self.assertTrue(self.matches(readable["when"]))
        self.assertFalse(self.matches(readable["ansible.builtin.assert"]["that"]))
        hook = dict(config={"url": url}, active=True, events=self.values["pr_reviewer_required_hook_events"])
        for entry in (hook, dict(hook, active=False), dict(hook, events=["push"]), dict(hook, config={"url": url+"2"})):
            self.values[read["register"]] = {"status": 200, "json": [entry]}
            self.assertTrue(self.matches(subscribed["when"]))
            for name, expr in subscribed["vars"].items():
                self.values[name] = self.env.compile_expression(expr.strip()[2:-2])(self.values)
            self.assertEqual(entry == hook, self.matches(subscribed["ansible.builtin.assert"]["that"]))

    def test_packaged_credentials_must_be_complete_nonempty_regular_files_before_stop(self):
        prepare, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "packaged.yml"]
        stop, = [t for t in self.block if t.get("ansible.builtin.systemd_service", {}).get("state") == "stopped"]
        self.assertLess(self.block.index(prepare), self.block.index(stop))
        names, check, require = self.tasks("tasks/packaged.yml")[:3]
        required = {"gitea_pat", "webhook_secret", "router_key"}
        files = {key: "/run/test/" + key for key in required}
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_credential_files=files)
        self.assertTrue(self.matches(prepare["when"]) and self.matches(check["when"]))
        gate = names["ansible.builtin.assert"]["that"]
        self.assertTrue(self.matches(gate))
        self.assertEqual(required, set(self.env.compile_expression(check["loop"][2:-2])(self.values)))
        unit = (self.role / "templates/reviewer.service.j2").read_text(encoding="utf-8")
        for key in required:
            with self.subTest(key=key):
                self.values["item"] = key
                self.assertEqual(files[key], self.render(check["ansible.builtin.stat"]["path"]))
                self.assertIn(f"LoadCredential={key}:{files[key]}\n", self.render(unit))
                partial = {k: v for k, v in files.items() if k != key}
                with mock.patch.dict(self.values, pr_reviewer_credential_files=partial):
                    self.assertFalse(self.matches(gate))
        self.assertFalse(check["ansible.builtin.stat"]["get_checksum"])
        self.assertEqual("{{ pr_reviewer_credentials.results }}", require["loop"])
        gate = require["ansible.builtin.assert"]
        self.values["item"] = dict(item="gitea_pat", stat=dict(isreg=True, size=1))
        self.assertTrue(self.matches(gate["that"]))
        self.assertIn(files["gitea_pat"], self.render(gate["fail_msg"]))
        for stat in (dict(exists=False), dict(isreg=False, size=4096), dict(isreg=True, size=0)):
            self.values["item"]["stat"] = stat
            self.assertFalse(self.matches(gate["that"]))
        for task in (check, require):
            with mock.patch.dict(self.values, ansible_check_mode=True):
                self.assertTrue(self.matches(task["when"]))
            with mock.patch.dict(self.values, pr_reviewer_mode="staged"):
                self.assertFalse(self.matches(task["when"]))

    def test_openbao_readiness_precedes_loadcredential_only_when_enabled(self):
        unit = "reviewer-secrets-ready.service"
        prepare, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "packaged.yml"]
        package = self.tasks("tasks/packaged.yml")
        install, = [t for t in package if t.get("ansible.builtin.template", {}).get("src") == unit + ".j2"]
        preview, = [t for t in package if t.get("check_mode")]
        self.values["item"], = [item for item in preview["loop"] if item["src"] == unit + ".j2"]
        service = (self.role / "templates/reviewer.service.j2").read_text(encoding="utf-8")
        for enabled in (False, True):
            self.values.update(pr_reviewer_packaged_secrets_from_openbao=enabled)
            rendered = self.render(service)
            self.assertIn("Restart=on-failure", rendered)
            self.assertEqual(enabled, "Requires=" + unit in rendered)
            self.assertEqual(enabled, "After=openbao-agent.service " + unit in rendered)
            for mode in ("legacy", "staged", "off", "packaged"):
                self.values.update(pr_reviewer_mode=mode)
                for task in (preview, install):
                    self.assertEqual(enabled and mode in ("staged", "packaged"),
                                     self.matches(prepare["when"]) and self.matches(task["when"]))

    def test_readiness_waits_for_the_whole_set_of_nonempty_regular_files(self):
        source = (self.role / "templates/reviewer-secrets-ready.service.j2").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            fields = self.values["pr_reviewer_required_credentials"]
            files = {field: str(pathlib.Path(tmp) / field) for field in fields}
            self.values.update(pr_reviewer_credential_files=files)
            unit = self.render(source)
            for line in ("Type=oneshot", "TimeoutStartSec=120", "After=openbao-agent.service",
                         "Wants=openbao-agent.service"):
                self.assertIn(line, unit.splitlines())
            self.assertNotIn("RemainAfterExit=yes", unit)
            # Replace the first sleep with a distinct exit to observe a pending wait.
            command = unit.split("ExecStart=:", 1)[1].replace("\\\n", " ").replace("sleep 1", "exit 99")
            argv = shlex.split(command)

            def check(status):
                self.assertEqual(status, _SUBPROCESS_RUN_AT_IMPORT(argv, timeout=20).returncode)

            for path in files.values():
                pathlib.Path(path).write_text("fixture")
            check(0)
            for field in fields:
                path = pathlib.Path(files[field])
                path.unlink()
                check(99)
                path.touch()
                check(99)
                path.unlink()
                path.symlink_to(next(p for k, p in files.items() if k != field))
                check(99)
                path.unlink()
                path.write_text("fixture")
                check(0)

    def test_wheel_task_passes_only_paths_and_release_pins(self):
        package = self.tasks("tasks/packaged.yml")
        self.assertNotRegex(json.dumps(package), r"slurp|get_url|lookup\s*\(|b64decode|Authorization|environment")
        install, = [t for t in package if t.get("ansible.builtin.copy", {}).get("src") == "fetch-wheel.py"]
        fetch, = [t for t in package if t.get("register") == "pr_reviewer_download"]
        self.assertLess(package.index(install), package.index(fetch))
        for task in (install, fetch):
            self.assertNotIn("delegate_to", task)
            self.assertTrue(self.matches(task["when"]))
            with mock.patch.dict(self.values, ansible_check_mode=True):
                self.assertFalse(self.matches(task["when"]))
        for host in ("reviewer-1", "reviewer-2"):
            self.values.update(reviewer_vars(host))
            self.values["pr_reviewer_venv"] = self.render(self.values["pr_reviewer_venv"])
            self.values["pr_reviewer_credential_files"]["gitea_pat"] = "/run/test/pat"
            name = "reviewer-0.3.7-py3-none-any.whl"
            url = "https://git.chifor.me/cchifor/reviewer/releases/download/v0.3.7/" + name
            digest = "0ddd6803b53a42753420b168057b355579b549b2d5904f73bee7db891b72ce83"
            argv = [self.render(a) for a in fetch["ansible.builtin.command"]["argv"]]
            self.assertEqual(["/usr/bin/python3", "-I", install["ansible.builtin.copy"]["dest"],
                              "/run/test/pat", url, digest, f"/opt/reviewer/{digest}/{name}"], argv)
        for changed in (True, False):
            self.values[fetch["register"]] = dict(rc=0, stdout=json.dumps(dict(changed=changed)))
            self.assertEqual(changed, self.matches(fetch["changed_when"]))

    def test_host_download_verifies_before_replace_and_follows_only_one_attachment_hop(self):
        spec = importlib.util.spec_from_file_location("fetch_wheel", self.role / "files/fetch-wheel.py")
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        url = self.values["pr_reviewer_wheel_url"]
        payload = b"wheel fixture"
        token = "fixture-only"
        with tempfile.TemporaryDirectory() as tmp, mock.patch("os.chown") as chown, \
                mock.patch("urllib.request.HTTPSHandler.https_open") as send:
            pat = pathlib.Path(tmp) / "pat"
            dest = pathlib.Path(tmp) / "reviewer.whl"
            dest.write_bytes(b"old")
            args = [str(pat), url, hashlib.sha256(payload).hexdigest(), str(dest)]

            def run(expected_rc):
                with mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
                    self.assertEqual(expected_rc, helper.main(args))
                self.assertEqual("", err.getvalue())
                self.assertNotIn(token, out.getvalue())
                return json.loads(out.getvalue())

            self.assertIn("gitea_pat", run(1)["error"])
            pat.write_text(token + "\n")
            args[1] = url.replace("https:", "http:")
            self.assertIn("HTTPS", run(1)["error"])
            send.assert_not_called()
            args[1] = url
            for status, body, error in ((302, payload, "redirect"), (307, payload, "redirect"),
                                        (403, b"", "403"), (200, b"login", "SHA-256"), (200, payload, None)):
                response = io.BytesIO(body)
                response.status = response.code = status
                response.headers = {"Location": "https://other.invalid/" + token}
                send.reset_mock()
                send.return_value = response
                result = run(int(bool(error)))
                send.assert_called_once()
                request, = send.call_args.args
                self.assertEqual(url, request.full_url)
                self.assertEqual("token " + token, request.unredirected_hdrs["Authorization"])
                self.assertNotIn("Authorization", request.headers)
                self.assertFalse(request.get_header("User-agent").startswith("Python-urllib"))
                self.assertEqual({pat, dest}, set(dest.parent.iterdir()))
                if error:
                    self.assertIn(error, result["error"])
                    self.assertEqual(b"old", dest.read_bytes())
                else:
                    self.assertEqual({"changed": True}, result)
                    self.assertEqual(payload, dest.read_bytes())
                    self.assertEqual(0o644, dest.stat().st_mode & 0o777)
                    chown.assert_called_once_with(mock.ANY, 0, 0)

            # Exactly one redirect, and only to this Gitea's own attachment store, is followed with the
            # header re-sent; every other hop fails closed before a second request leaves the host.
            attachment = "https://git.chifor.me/attachments/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"

            def answer(status, body=b"", location=None):
                response = io.BytesIO(body)
                response.status = response.code = status
                response.headers = {"Location": location} if location else {}
                return response

            for location in (attachment, attachment.replace("https://git.chifor.me", "")):
                dest.write_bytes(b"old")
                send.reset_mock()
                send.side_effect = [answer(302, location=location), answer(200, payload)]
                self.assertEqual({"changed": True}, run(0))
                self.assertEqual(payload, dest.read_bytes())
                first, second = (call.args[0] for call in send.call_args_list)
                self.assertEqual((url, attachment), (first.full_url, second.full_url))
                for request in (first, second):
                    self.assertEqual("token " + token, request.unredirected_hdrs["Authorization"])
                    self.assertNotIn("Authorization", request.headers)
            for location, calls, error in (
                    (attachment.replace("https:", "http:"), 1, "outside"),
                    ("https://evil.invalid/attachments/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", 1, "outside"),
                    ("https://git.chifor.me/cchifor/reviewer/archive/x.whl", 1, "outside"),
                    (attachment + "?" + token, 1, "outside"),
                    (None, 1, "outside")):
                dest.write_bytes(b"old")
                send.reset_mock()
                send.side_effect = [answer(302, location=location)]
                result = run(1)
                self.assertIn(error, result["error"])
                self.assertEqual(calls, send.call_count)
                self.assertEqual(b"old", dest.read_bytes())
            dest.write_bytes(b"old")
            send.reset_mock()
            send.side_effect = [answer(302, location=attachment), answer(302, location=attachment)]
            self.assertIn("more than once", run(1)["error"])
            self.assertEqual(2, send.call_count)
            self.assertEqual(b"old", dest.read_bytes())
            send.side_effect = None
            dest.write_bytes(payload)

            pat.unlink()
            send.reset_mock()
            self.assertEqual({"changed": False}, run(0))
            send.assert_not_called()
            dest.unlink()
            pat.write_text(token)
            send.side_effect = ValueError(token)
            self.assertIn("failed", run(1)["error"])

    def test_api_token_digests_render_only_when_packaged_and_gate_their_shape(self):
        import tomllib
        template = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        package = self.tasks("tasks/packaged.yml")
        shape, = [t for t in package if t.get("name") == "Check the shape of the API token digests"]
        need, = [t for t in package if t.get("name") == "Require read and admin API token digests before activation"]
        read = dict(name="ops-read", role="read", sha256="A" * 64)
        admin = dict(name="ops-admin", role="admin", sha256="b" * 64)
        for host in ("reviewer-1", "reviewer-2"):
            self.values.update(reviewer_vars(host), inventory_hostname=host, ansible_managed="managed")
            self.values["pr_reviewer_venv"] = self.render(self.values["pr_reviewer_venv"])
            self.values["pr_reviewer_api_tokens"] = self.tasks("defaults/main.yml")["pr_reviewer_api_tokens"]
            self.assertEqual([], self.values["pr_reviewer_api_tokens"])
            self.assertFalse(self.matches(shape["when"]), "an empty list is never shape-checked")
            # Rendered only in packaged mode; staged keeps its config byte-identical even with a populated list.
            self.values["pr_reviewer_mode"] = "staged"
            empty = self.render(template)
            self.values["pr_reviewer_api_tokens"] = [read, admin]
            self.assertEqual(empty, self.render(template))
            self.assertNotIn("api.tokens", empty)
            self.assertTrue(self.matches(shape["when"]), "a populated list is checked from staged on")
            self.values["pr_reviewer_mode"] = "packaged"
            rendered = tomllib.loads(self.render(template))["api"]
            self.assertEqual([dict(name="ops-read", role="read", sha256="a" * 64),
                              dict(name="ops-admin", role="admin", sha256="b" * 64)], rendered["tokens"])
            self.assertEqual(("127.0.0.1", 8478), (rendered["listen"], rendered["port"]))
            for mode in ("legacy", "staged", "off"):
                self.values["pr_reviewer_mode"] = mode
                self.assertFalse(self.matches(need["when"]))
            self.values["pr_reviewer_mode"] = "packaged"
            self.assertTrue(self.matches(need["when"]))
            for tokens, ok in (
                    ([read, admin], True),
                    ([read, admin, dict(read)], False),                                    # duplicate name
                    ([read, dict(admin, sha256="a" * 64)], False),                         # same digest, two roles
                    ([read, dict(admin, sha256="A" * 64)], False),                         # same digest, mixed case
                    ([read, dict(admin, sha256="b" * 64 + "\n")], False),                 # trailing newline
                    ([read, dict(admin, sha256=" " + "b" * 63)], False),                   # whitespace
                    ([read, dict(admin, sha256="c" * 63)], False),                         # short
                    ([read, dict(admin, sha256="plain-token-value")], False),              # plaintext
                    ([read, dict(admin, role="owner")], False),                            # unknown role
                    ([read, {"name": "ops-admin", "role": "admin"}], False),               # missing digest
                    ([read, dict(admin, name="")], False),                                 # empty name
                    ([read, "ops-admin"], False)):                                         # not a mapping
                with self.subTest(host=host, case=len(tokens), ok=ok):
                    self.values["pr_reviewer_api_tokens"] = tokens
                    self.assertEqual(ok, self.matches(shape["ansible.builtin.assert"]["that"]))
            for value in ("not-a-list", {"name": "x"}):
                self.values["pr_reviewer_api_tokens"] = value
                self.assertFalse(self.matches(shape["ansible.builtin.assert"]["that"]))
            for tokens, ok in (([read, admin], True), ([read], False), ([admin], False)):
                self.values["pr_reviewer_api_tokens"] = tokens
                self.assertEqual(ok, self.matches(need["ansible.builtin.assert"]["that"]))
            self.values["pr_reviewer_api_tokens"] = []

    def test_wheel_only_upgrade_validates_unchanged_toml_with_new_python(self):
        prepare, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "packaged.yml"]
        package = self.tasks("tasks/packaged.yml")
        validate, = [t for t in package if "-c" in t.get("ansible.builtin.command", {}).get("argv", [])]
        self.assertFalse(validate["changed_when"])
        template = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        for mode, digest in (("staged", "a" * 64), ("packaged", "b" * 64)):
            self.values.update(pr_reviewer_mode=mode)
            original = self.render(template)
            self.values.update(pr_reviewer_wheel_sha256=digest)
            with mock.patch.dict(self.values, pr_reviewer_venv=self.render(self.values["pr_reviewer_venv"])):
                self.assertEqual(original, self.render(template))
                self.assertTrue(self.matches(prepare["when"]) and self.matches(validate.get("when", [])))
                argv = [self.render(arg) for arg in validate["ansible.builtin.command"]["argv"]]
                self.assertEqual(f"/opt/reviewer/{digest}/bin/python", argv[0])
                self.assertIn("from reviewer.config import load", argv[-2])
                self.assertEqual("/etc/reviewer/config.toml", argv[-1])

    def test_interruption_after_preparation_restarts_once_on_retry(self):
        package = self.tasks("tasks/packaged.yml")
        preview, = [t for t in package if t.get("check_mode")]
        marker, = [t for t in package if "content" in t.get("ansible.builtin.copy", {})]
        pending, = [t for t in package if t.get("register") == "pr_reviewer_pending"]
        start, *_, clear = self.activation["block"]
        path = marker["ansible.builtin.copy"]["dest"]
        self.assertEqual(path, pending["ansible.builtin.stat"]["path"])
        self.assertEqual(path, clear["ansible.builtin.file"]["path"])
        self.assertEqual("absent", clear["ansible.builtin.file"]["state"])
        writes = [t for t in package if "ansible.builtin.template" in t and t != preview]
        self.assertEqual({t["ansible.builtin.template"]["dest"] for t in writes},
                         {item["dest"] for item in preview["loop"]})
        self.assertLess(package.index(marker), package.index(writes[0]))
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_binary={"stat": {"exists": True}})
        # Abort after the templates landed, before activation. Only the marker survives.
        self.values[preview["register"]] = {"changed": True}
        exists = self.matches(marker["when"])
        self.assertTrue(exists)
        self.values[preview["register"]] = {"changed": False}
        self.assertFalse(self.matches(marker["when"]))
        for expected in ("restarted", "started"):
            self.values[pending["register"]] = {"stat": {"exists": exists}}
            self.assertTrue(self.matches(pending["when"]) and self.matches(self.activation["when"]))
            self.assertEqual(expected, self.render(start["ansible.builtin.systemd_service"]["state"]))
            if self.matches(clear["when"]):
                exists = False

    def test_crash_on_start_fails_fleet_before_clearing_pending_restart(self):
        self.values.update(pr_reviewer_mode="packaged", pr_reviewer_pending={"stat": {"exists": True}})
        self.assertTrue(self.activation["any_errors_fatal"])
        self.assertTrue(self.matches(self.activation["when"]))
        start, listen, settle, verify, clear = self.activation["block"]
        self.assertEqual("restarted", self.render(start["ansible.builtin.systemd_service"]["state"]))
        probe = listen["ansible.builtin.wait_for"]
        self.assertEqual(("127.0.0.1", 8478), (probe["host"], probe["port"]))
        self.assertTrue(0 < probe["timeout"] <= 60)
        self.assertTrue(0 < settle["ansible.builtin.wait_for"]["timeout"] < 10)
        self.assertEqual("reviewer.service", verify["ansible.builtin.systemd_service"]["name"])
        # Type=simple can return success, bind briefly, then enter auto-restart.
        for state in ("failed", "activating", "inactive", "active"):
            self.values[verify["register"]] = {"status": {"ActiveState": state}}
            self.assertEqual(state != "active", self.matches(verify["failed_when"]))
        retry, abort = self.activation["rescue"]
        self.assertEqual(clear["ansible.builtin.file"]["path"], retry["ansible.builtin.copy"]["dest"])
        self.assertIn("ansible.builtin.fail", abort)
        self.values.update(ansible_check_mode=True)
        self.assertFalse(self.matches(self.activation["when"]))

    def test_openbao_tag_loads_approle_and_renders_the_imported_agent(self):
        host = "reviewer-2"
        # The Codex-only legacy render, so the packaged-credentials render is off in this scenario.
        self.values.update(reviewer_vars(host), inventory_hostname=host, pr_reviewer_enable_openbao=True,
                           pr_reviewer_mode="staged", pr_reviewer_llm_sudo_user="codexrun", playbook_dir="/controller",
                           pr_reviewer_packaged_secrets_from_openbao=False)
        self.resolve_codex_login()
        secrets, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "secrets.yml"]
        self.assertTrue(self.matches(secrets["when"]))
        stat, load = self.tasks("tasks/secrets.yml")
        for task in (stat, load):
            self.assertIn("openbao", task["tags"])
        self.values[stat["register"]] = {"stat": {"exists": True}}
        self.assertTrue(self.matches(load["when"]))
        self.assertEqual(self.render(stat["ansible.builtin.stat"]["path"]),
                         self.render(load["community.sops.load_vars"]["file"]))
        self.values["reviewbot_openbao_credentials"] = {host: dict(role_id="role", secret_id="dummy")}
        self.assertTrue(self.matches(self.main[1]["when"]))
        self.values["pr_reviewer_readable_secret_files"] = self.values["pr_reviewer_extra_secret_files"]
        imported, = [t for t in self.tasks("tasks/legacy.yml") if t.get("ansible.builtin.import_tasks") == "openbao.yml"]
        self.assertTrue(self.matches(imported["when"]))
        self.assertIn("openbao", imported["tags"])
        guard, preflight, agent, ask, keep, say, account, directory, template, *_ = self.tasks("tasks/openbao.yml")
        for task in (ask, keep, say):
            self.assertFalse(self.matches(task["when"]), task["name"])
        self.assertFalse(self.matches(guard["when"]))
        self.assertFalse(self.matches(account["when"]))
        self.assertFalse(self.matches(preflight["when"]))
        self.assertTrue(self.matches(directory["when"]))
        self.assertEqual("openbao_agent", agent["ansible.builtin.import_role"]["name"])
        self.assertEqual("role", self.render(agent["vars"]["openbao_agent_role_id"]))
        self.assertEqual("dummy", self.render(agent["vars"]["openbao_agent_secret_id"]))
        self.values.update(self.tasks("../openbao_agent/defaults/main.yml"))
        source = self.role / "templates" / template["ansible.builtin.template"]["src"]
        hcl = self.render(source.read_text(encoding="utf-8"))
        self.assertIn('destination = "/home/codexrun/.codex/auth.json"', hcl)
        self.assertNotIn("af/data/reviewers/", hcl)
        self.assertNotIn("/run/reviewer-secrets/", hcl)
        self.assertEqual("OpenBao agent (reviewer codex credential)",
                         self.render(agent["vars"]["openbao_agent_unit_description"]))
        self.values["pr_reviewer_packaged_secrets_from_openbao"] = True
        self.assertFalse(self.matches(imported["when"]))
        combined = self.render(source.read_text(encoding="utf-8"))
        self.assertIn('destination = "/home/codexrun/.codex/auth.json"', combined)
        self.assertEqual(5, combined.count("template {"))
        self.assertNotIn("codex-auth.ctmpl", self.render(preflight["ansible.builtin.shell"]))

    def test_first_combined_render_creates_and_keeps_login_owner(self):
        host = "reviewer-2"
        self.values.update(self.tasks("../openbao_agent/defaults/main.yml"))
        self.values.update(reviewer_vars(host), inventory_hostname=host, pr_reviewer_enable_openbao=True,
                           pr_reviewer_packaged_secrets_from_openbao=True, pr_reviewer_llm_sudo_user="codexrun")
        self.values["pr_reviewer_readable_secret_files"] = self.values["pr_reviewer_extra_secret_files"]
        self.resolve_codex_login()
        early, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "openbao.yml"]
        legacy = self.tasks("tasks/legacy.yml")
        later, = [t for t in legacy if t.get("ansible.builtin.import_tasks") == "openbao.yml"]
        retire, = [t for t in legacy if t.get("ansible.builtin.user", {}).get("remove")]
        self.assertIn("openbao", early["tags"])
        for mode in ("legacy", "staged", "packaged"):
            self.values.update(pr_reviewer_mode=mode)
            self.assertTrue(self.matches(early["when"]))
            self.assertFalse(self.matches(later["when"]))
            users, directories, configs = set(), set(), []
            for task in self.tasks("tasks/openbao.yml"):
                if not self.matches(task.get("when", [])):
                    continue
                if "ansible.builtin.user" in task:
                    user = task["ansible.builtin.user"]
                    self.assertTrue(user["create_home"])
                    self.assertEqual("/home/codexrun", self.render(user["home"]))
                    users.add(self.render(user["name"]))
                if "ansible.builtin.file" in task:
                    directory = task["ansible.builtin.file"]
                    self.assertIn(self.render(directory["owner"]), users)
                    directories.add(self.render(directory["path"]))
                if "ansible.builtin.template" in task:
                    self.assertIn("/home/codexrun/.codex", directories)
                    path = self.role / "templates" / task["ansible.builtin.template"]["src"]
                    configs.append(self.render(path.read_text(encoding="utf-8")))
            config, = configs
            self.assertEqual(5, config.count("template {"))
            self.assertIn("/home/codexrun/.codex/auth.json", config)
            for path in self.values["pr_reviewer_credential_files"].values():
                self.assertIn(path, config)
            if self.matches(self.main[1]["when"]):
                for item in self.values["pr_reviewer_retired_seat_users"]:
                    self.values.update(item=item)
                    if self.matches(retire.get("when", [])):
                        users.discard(item)
                self.assertIn("codexrun", users)

    def test_packaged_approle_required_even_with_only_openbao_tag(self):
        imports = {t["ansible.builtin.import_tasks"]: t for t in self.block if "ansible.builtin.import_tasks" in t}
        secrets, agent = imports["secrets.yml"], imports["openbao.yml"]
        self.assertLess(self.block.index(secrets), self.block.index(agent))
        stat, load = self.tasks("tasks/secrets.yml")
        guard, _, bootstrap, *_ = self.tasks("tasks/openbao.yml")
        self.assertIn("ansible.builtin.import_role", bootstrap)
        for task in (stat, load, agent):
            self.assertIn("openbao", task["tags"])
        host = "reviewer-2"
        self.values.update(inventory_hostname=host, pr_reviewer_packaged_secrets_from_openbao=True)
        self.values[stat["register"]] = {"stat": {"exists": True}}
        for mode in ("legacy", "staged", "packaged"):
            self.values["pr_reviewer_mode"] = mode
            for task in (secrets, stat, load, agent, guard):
                self.assertTrue(self.matches(task.get("when", [])), task["name"])
        valid = dict(role_id="role", secret_id="dummy")
        gate = guard["ansible.builtin.assert"]["that"]
        self.assertFalse(self.matches(gate))
        self.values["reviewbot_openbao_credentials"] = {"reviewer-1": valid}
        self.assertFalse(self.matches(gate))
        for field in valid:
            for bad in (None, "", "  ", 42):
                self.values["reviewbot_openbao_credentials"][host] = dict(valid, **{field: bad})
                self.assertFalse(self.matches(gate))
            self.values["reviewbot_openbao_credentials"][host].pop(field)
            self.assertFalse(self.matches(gate))
        self.values["reviewbot_openbao_credentials"][host] = valid
        self.assertTrue(self.matches(gate))

    def test_openbao_diagnostics_identify_failures_without_values(self):
        tasks = self.tasks("tasks/openbao.yml")
        preflight = tasks[1]
        health = tasks[-1]["block"][0]
        self.assertNotIn("no_log", health)
        self.values.update(pr_reviewer_packaged_secrets_from_openbao=True, pr_reviewer_readable_secret_files=[])
        fields = self.values["pr_reviewer_required_credentials"]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            config = root / "agent.hcl"
            sink = root / "token"
            bao = root / "bao"
            bao.write_text('#!/bin/sh\necho "$BAO_TOKEN" >&2\ncat response\nexit "$STATUS"\n')
            bao.chmod(0o700)
            config.write_text("codex-auth.ctmpl")
            sink.write_text("test-sink")
            values = dict.fromkeys(fields, "test-credential")

            def run(task, message=None, status=0):
                script = self.render(task["ansible.builtin.shell"])
                script = script.replace("/etc/openbao-agent/agent.hcl", str(config))
                script = script.replace("/run/openbao-agent/token", str(sink))
                script = script.replace("/usr/local/bin/bao", str(bao)).replace("/run/reviewer-secrets", tmp)
                script = script.replace("sleep 20", "true")
                stub = ('systemctl() { case "$*" in *is-active*) echo active;; '
                        '*Timestamp*) echo now;; *) echo 0;; esac; }\n')
                result = _SUBPROCESS_RUN_AT_IMPORT(["bash", "-c", stub + script], cwd=tmp,
                                                   env=dict(PATH="/usr/bin:/bin", STATUS=str(status)),
                                                   text=True, capture_output=True)
                self.assertNotRegex(result.stdout + result.stderr, "test-sink|test-credential|Traceback")
                if message:
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn(message, result.stderr)
                else:
                    self.assertEqual(0, result.returncode, result.stderr)

            run(preflight, "Codex login")
            config.write_text("fixture")
            (root / "response").write_text(json.dumps({"data": {"data": values}}))
            run(preflight)
            run(preflight, "read failed for af/data/reviewers/a", status=1)
            for field in fields:
                (root / "response").write_text(json.dumps({"data": {"data": dict(values, **{field: " "})}}))
                run(preflight, "field " + field)
            (root / "response").write_text("test-credential")
            run(preflight, "Invalid KV v2")
            sink.write_text("")
            run(preflight, "Empty " + str(sink))
            run(health, "gitea_pat missing")
            (root / "gitea_pat").touch()
            run(health, "gitea_pat empty")
            (root / "gitea_pat").write_text("test-credential")
            (root / "gitea_pat").chmod(0o644)
            run(health, "gitea_pat requires mode 0600")

    def test_a_file_that_is_not_the_reviewers_does_not_stop_the_converge(self):
        # The converge's own script, against a stand-in for `bao`: which answers let the file into the agent's config.
        guard, preflight, bootstrap, ask, keep, say, *_ = self.tasks("tasks/openbao.yml")
        script = ROOT / "ansible/roles/openbao_agent/files/can-read-field.sh"
        self.assertEqual("{{ role_path }}/../openbao_agent/files/can-read-field.sh", ask["ansible.builtin.script"].split(" {{ (")[0])
        self.assertIs(False, ask["failed_when"])
        self.assertEqual({"BAO_ADDR": "{{ openbao_agent_addr }}"}, ask["environment"])
        source = (self.role / "templates/openbao-agent.hcl.j2").read_text(encoding="utf-8")
        host = "reviewer-1"
        self.values.update(self.tasks("../openbao_agent/defaults/main.yml"))
        self.values.update(reviewer_vars(host), inventory_hostname=host, pr_reviewer_packaged_secrets_from_openbao=True)
        self.resolve_codex_login()
        entry, = self.values["pr_reviewer_extra_secret_files"]
        self.values["item"] = entry
        args = shlex.split(self.render(ask["ansible.builtin.script"].split("can-read-field.sh ")[1]))
        self.assertEqual([f"af/data/loki-push/{host}", "password"], args)
        self.assertNotIn("loki-push", self.render(preflight["ansible.builtin.shell"]))
        good = json.dumps({"data": {"data": {"password": "test-credential"}}})
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "role-id").write_text("test-role\n")
            (root / "secret-id").write_text("test-secret\n")
            bao = root / "bao"
            bao.write_text("""#!/bin/sh
echo "test-credential" >&2
case "$1 $2" in
  "write -field=token") cat > login; [ "$LOGIN" = 0 ] && printf test-token; exit "$LOGIN" ;;
  "read -format=json") [ "$BAO_TOKEN" = test-token ] || exit 9; printf '%s' "$ANSWER"; exit "$READ" ;;
  "token revoke") echo revoked > revoked; exit 0 ;;
esac
exit 8
""")
            bao.chmod(0o700)
            text = script.read_text(encoding="utf-8").replace("/etc/openbao-agent", tmp).replace("/usr/local/bin/bao", str(bao))
            for name, login, read, answer, readable in (
                    ("readable", 0, 0, good, True),
                    ("no grant or no document", 0, 2, "", False),
                    ("deleted document", 0, 0, json.dumps({"data": {"data": None}}), False),
                    ("no field", 0, 0, json.dumps({"data": {"data": {"other": "x"}}}), False),
                    ("empty field", 0, 0, json.dumps({"data": {"data": {"password": " "}}}), False),
                    ("no login", 2, 0, good, False)):
                with self.subTest(name):
                    (root / "revoked").unlink(missing_ok=True)
                    result = _SUBPROCESS_RUN_AT_IMPORT(["bash", "-c", text, "can-read-field.sh", *args], cwd=tmp, text=True, capture_output=True,
                                                       env=dict(PATH="/usr/bin:/bin", LOGIN=str(login), READ=str(read), ANSWER=answer))
                    self.assertEqual(readable, result.returncode == 0, result.stderr)
                    self.assertNotRegex(result.stdout + result.stderr, "test-|Traceback")
                    self.assertEqual({"role_id": "test-role", "secret_id": "test-secret"}, json.loads((root / "login").read_text()))
                    self.assertEqual(login == 0, (root / "revoked").exists())
                    self.values[ask["register"]] = {"results": [{"item": entry, "rc": result.returncode}]}
                    fact, = keep["ansible.builtin.set_fact"]
                    self.assertEqual("pr_reviewer_readable_secret_files", fact)
                    kept = [entry] if readable else []
                    self.values[fact] = kept
                    self.assertEqual(str(kept), self.render(keep["ansible.builtin.set_fact"][fact]))
                    self.assertEqual(4 if readable else 3, self.render(source).count("template {"))
                    self.assertEqual(readable, not self.matches(say["when"]))
        for task in (ask, keep):
            self.assertTrue(self.matches(task["when"]))
        # Its line has the words that scripts/fleet-converge-daily.sh keeps.
        self.assertIn("the log password is not rendered", say["ansible.builtin.debug"]["msg"][0])

    def test_packaged_openbao_is_opt_in_on_both_hosts_and_precedes_download(self):
        agent, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "openbao.yml"]
        legacy, = [t for t in self.tasks("tasks/legacy.yml") if t.get("ansible.builtin.import_tasks") == "openbao.yml"]
        prepare, = [t for t in self.block if t.get("ansible.builtin.import_tasks") == "packaged.yml"]
        self.assertIn("openbao", agent["tags"])
        self.assertLess(self.block.index(agent), self.block.index(prepare))
        tasks = self.tasks("tasks/openbao.yml")
        guard, preflight, bootstrap, _, _, _, account, directory, config, backup = tasks[:10]
        self.assertEqual("openbao_agent", bootstrap["ansible.builtin.import_role"]["name"])
        self.assertNotIn("no_log", preflight)
        self.assertEqual("openbao-agent.hcl.j2", config["ansible.builtin.template"]["src"])
        check, discard = tasks[-1]["block"]
        restart = self.tasks("handlers/main.yml")[-1]
        source = (self.role / "templates/openbao-agent.hcl.j2").read_text(encoding="utf-8")
        self.values.update(self.tasks("../openbao_agent/defaults/main.yml"))
        for host in ("reviewer-1", "reviewer-2"):
            self.values.update(reviewer_vars(host), inventory_hostname=host)
            self.values["pr_reviewer_readable_secret_files"] = self.values["pr_reviewer_extra_secret_files"]
            self.resolve_codex_login()
            self.assertIs(CHECKED_IN_OPENBAO[host], self.values["pr_reviewer_packaged_secrets_from_openbao"])
            for flag in (True, False):
                with self.subTest(host=host, openbao=flag):
                    self.values.update(pr_reviewer_mode="staged", pr_reviewer_packaged_secrets_from_openbao=flag)
                    # Staged: the render's agent, guard and preflight run only with the flag; the packaged
                    # install is prepared either way; the Codex-only legacy render and activation stay off.
                    for task in (agent, guard, preflight):
                        self.assertEqual(flag, self.matches(task["when"]), task["name"])
                    self.assertTrue(self.matches(prepare["when"]), "staged prepares the packaged install")
                    for task in (legacy, self.activation):
                        self.assertFalse(self.matches(task["when"]), task["name"])
            self.values.update(pr_reviewer_packaged_secrets_from_openbao=False)
            self.values["pr_reviewer_mode"] = "legacy"
            for task in (agent, legacy, prepare, guard, preflight, self.activation):
                self.assertFalse(self.matches(task["when"]), task["name"])
            self.assertNotIn("af/data/reviewers/", self.render(source))
            self.values["pr_reviewer_packaged_secrets_from_openbao"] = True
            for mode in ("legacy", "staged", "packaged", "off"):
                self.values["pr_reviewer_mode"] = mode
                self.assertEqual(mode != "off", self.matches(agent["when"]))
                self.assertEqual(mode != "off", self.matches(restart["when"]))
            self.values["pr_reviewer_mode"] = "legacy"
            for task in (legacy, account, directory, backup, discard):
                self.assertFalse(self.matches(task["when"]), task["name"])
            self.assertTrue(self.matches(preflight["when"]))
            probe = self.render(preflight["ansible.builtin.shell"])
            self.assertIn("af/data/reviewers/" + host, probe)
            self.assertIn("codex-auth.ctmpl", probe)
            health = self.render(check["ansible.builtin.shell"])
            self.assertNotIn(".codex/", health)
            self.assertIn("600 root", health)
            hcl = self.render(source)
            self.assertNotIn("codex-auth.ctmpl", hcl)
            templates = hcl.split("template {")[1:]
            self.assertEqual(4, len(templates))
            # The password this host sends its journal with (group_vars/reviewers.yml): its own document, its reader's file.
            shipper, = [t for t in templates if "/run/journal-ship/loki-password" in t]
            self.assertIn(f'with secret "af/data/loki-push/{host}" }}}}{{{{ .Data.data.password }}}}', shipper)
            self.assertRegex(shipper, r'perms\s*= "0600"')
            self.assertIn('"chown alloy:alloy /run/journal-ship/loki-password"', shipper)
            self.assertIn("'600 alloy'", health)
            for field in ("gitea_pat", "webhook_secret", "router_key"):
                dest = "/run/reviewer-secrets/" + field
                self.assertIn(dest, health)
                stanza, = [t for t in templates if f'"{dest}"' in t]
                self.assertIn(f'with secret "af/data/reviewers/{host}"', stanza)
                self.assertIn("{{ .Data.data." + field + " }}", stanza)
                for key, value in (("perms", '"0600"'), ("backup", "false"), ("error_on_missing_key", "true")):
                    self.assertRegex(stanza, rf"{key}\s*= {value}")

    def test_estate_templates_on_both_hosts(self):
        import tomllib

        def template(name):
            return self.render((self.role / "templates" / (name + ".j2")).read_text(encoding="utf-8"))

        for host in ("reviewer-1", "reviewer-2"):
            old = reviewer_config(host)
            self.values.update(reviewer_vars(host), inventory_hostname=host, ansible_managed="managed",
                               pr_reviewer_wheel_sha256="a" * 64)
            self.values["pr_reviewer_venv"] = self.render(self.values["pr_reviewer_venv"])
            files = self.values["pr_reviewer_credential_files"]
            self.assertEqual({key: "/run/reviewer-secrets/" + key
                              for key in ("gitea_pat", "webhook_secret", "router_key")}, files)
            self.assertEqual(("/etc/reviewbot/pat", "/etc/reviewbot/webhook-secret", "/etc/reviewbot/router-key"),
                             (old["pat_file"], old["webhook_secret_file"], old["llm_seats"][0]["key_file"]))
            for mode in ("legacy", "staged", "packaged"):
                self.values["pr_reviewer_mode"] = mode
                if mode in ("legacy", "staged"):
                    self.assertEqual(old, json.loads(template("config.json")))
                    self.assertIn("ExecStart=/usr/bin/python3 /usr/local/lib/reviewbot/reviewbot.py "
                                  "/etc/reviewbot/config.json", template("reviewbot.service"))
                if mode == "legacy":
                    continue
                # The cutover changes reservations only. Keep the legacy opt-in for rollback.
                self.assertEqual(["cchifor/forge"], self.values["pr_reviewer_chunk_review_repos"])
                self.values["pr_reviewer_reserved_repos"] = [] if mode == "packaged" else ["cchifor/forge"]
                cfg = tomllib.loads(template("config.toml"))
                self.assertEqual(300, old["reconcile_s"])
                self.assertEqual(60, cfg["instance"]["reconcile_s"])
                with mock.patch.dict(self.values, pr_reviewer_packaged_reconcile_s=120):
                    self.assertEqual(120, tomllib.loads(template("config.toml"))["instance"]["reconcile_s"])
                    self.assertEqual(old, json.loads(template("config.json")))
                with mock.patch.dict(self.values, pr_reviewer_chunk_review_repos=[]):
                    self.assertEqual(cfg, tomllib.loads(template("config.toml")))
                self.assertEqual(["gitea:" + r for r in AllowlistDefaultsTest.EXPECTED], cfg["repos"])
                command, = [line for line in template("reviewer-metrics.service").splitlines()
                            if line.startswith("ExecStart=")]
                self.assertEqual(cfg["repos"], ["gitea:" + r for r in shlex.split(command)[3:]])
                self.assertEqual((host, old["persona"]), (cfg["instance"]["name"], cfg["instance"]["kind"]))
                forge, = cfg["forges"]
                self.assertEqual([] if mode == "packaged" else ["cchifor/forge"], forge["reserved_repos"])
                self.assertEqual(["reviewer-"], forge["reserved_login_prefixes"])
                self.assertEqual(["claude", "codex"], forge["required_merge_personas"])
                self.assertEqual("chifor/reviewer-coord", forge["coord_repo"])
                self.assertEqual({"claude": {"login": "reviewer-claude", "user_id": 47},
                                  "codex": {"login": "reviewer-codex", "user_id": 48}}, forge["bots"])
                seat, = cfg["seats"]
                router, = old["llm_seats"]
                self.assertEqual(("router", router["route"], old["llm_models"], router["models"]),
                                 (seat["type"], seat["route"], seat["models"], seat["routes"]))
                self.assertEqual(router.get("max_tokens"), seat.get("max_tokens"))
                for key in ("llm_timeout_s", "max_raw_bytes", "max_diff_bytes", "exclude_globs", "doc_globs"):
                    self.assertEqual(old[key], cfg["review"][key])
                api = {"listen": "127.0.0.1", "port": 8478, "metrics_public": True}
                if mode == "packaged" and self.values["pr_reviewer_api_tokens"]:
                    api["tokens"] = [dict(name=t["name"], role=t["role"], sha256=t["sha256"].lower())
                                     for t in self.values["pr_reviewer_api_tokens"]]
                self.assertEqual(api, cfg["api"])
                unit = template("reviewer.service")
                self.assertIn("ExecStart=/opt/reviewer/" + "a" * 64 + "/bin/reviewer serve --workers 1", unit)
                self.assertIn("Conflicts=reviewbot.service", unit)
                for name, target in (("gitea_pat", forge["token_file"]),
                                     ("webhook_secret", forge["webhook_secret_file"]),
                                     ("router_key", seat["key_file"])):
                    self.assertEqual("/run/credentials/reviewer.service/" + name, target)
                    self.assertIn(f"LoadCredential={name}:{files[name]}", unit)


CREDENTIAL_CHECK_PY = ROOT / "ansible/roles/pr_reviewer/files/reviewer-credential-check.py"
# A synthetic value that must never reach the check's output, whatever the verdict.
CREDENTIAL_CHECK_SECRET = b"SEKRET123value"
CREDENTIAL_CHECK_LINE = re.compile(
    r"^(?:PASS (?P<passed>\S+) len=\d+|FAIL (?P<failed>\S+)(?: (?:unreadable|not a regular file|empty|disallowed byte))?)$")


def run_credential_check(*paths, helper=CREDENTIAL_CHECK_PY):
    # The real subprocess.run (many tests here replace it process-wide), run as the unit runs it: python3 -I.
    return _SUBPROCESS_RUN_AT_IMPORT([sys.executable, "-I", str(helper), *map(str, paths)], capture_output=True,
                                     timeout=30, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})


class CredentialCheckTest(unittest.TestCase):
    """The role's start guard: files/reviewer-credential-check.py, run exactly as ExecStartPre= runs it."""

    SECRET = CREDENTIAL_CHECK_SECRET
    PASSING = {"clean": SECRET, "one_newline": SECRET + b"\n"}
    FAILING = {
        "empty": b"",
        "only_newline": b"\n",
        "two_newlines": SECRET + b"\n\n",
        "crlf": SECRET + b"\r\n",
        "leading_newline": b"\n" + SECRET,
        "inner_space": SECRET + b" " + SECRET,
        "trailing_space": SECRET + b" \n",
        "tab": SECRET + b"\t" + SECRET,
        "nul": SECRET + b"\x00" + SECRET,
        "escape": SECRET + b"\x1b" + SECRET,
        "delete": SECRET + b"\x7f" + SECRET,
        "en_dash": SECRET + "–".encode() + SECRET,
        "latin1": SECRET + b"\xe9",
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    def write(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def check(self, *paths):
        result = run_credential_check(*paths)
        output = result.stdout + result.stderr
        self.assertNotIn(self.SECRET, output)
        self.assertNotIn(self.SECRET[:6], output)
        return result

    def lines(self, result):
        lines = result.stdout.decode("ascii").splitlines()
        for line in lines:
            self.assertRegex(line, CREDENTIAL_CHECK_LINE)
        return lines

    def test_clean_tokens_pass_with_their_length_and_at_most_one_newline(self):
        for name, data in self.PASSING.items():
            with self.subTest(name=name):
                result = self.check(self.write(name, data))
                self.assertEqual(0, result.returncode)
                self.assertEqual([f"PASS {name} len={len(self.SECRET)}"], self.lines(result))
                self.assertEqual(b"", result.stderr)

    def test_empty_whitespace_control_and_non_ascii_contents_fail_without_the_value(self):
        for name, data in self.FAILING.items():
            with self.subTest(name=name):
                result = self.check(self.write(name, data))
                self.assertEqual(1, result.returncode)
                line, = self.lines(result)
                self.assertTrue(line.startswith(f"FAIL {name}"), line)
                self.assertNotIn("len=", line)

    def test_every_byte_outside_printable_ascii_fails(self):
        allowed = set(range(0x21, 0x7F))
        for byte in range(256):
            if byte in allowed:
                continue
            with self.subTest(byte=hex(byte)):
                result = self.check(self.write("byte", self.SECRET + bytes([byte]) + self.SECRET))
                self.assertEqual(1, result.returncode)
                self.assertEqual(["FAIL byte disallowed byte"], self.lines(result))
        result = self.check(self.write("all", bytes(sorted(allowed)) + b"\n"))
        self.assertEqual((0, [f"PASS all len={len(allowed)}"]), (result.returncode, self.lines(result)))

    def test_a_missing_file_a_directory_a_fifo_and_a_symlink_fail(self):
        target = self.write("valid", self.SECRET + b"\n")
        link = self.dir / "link"
        link.symlink_to(target)
        directory = self.dir / "directory"
        directory.mkdir()
        fifo = self.dir / "fifo"
        os.mkfifo(fifo)
        for path, reason in ((self.dir / "missing", "unreadable"), (directory, "not a regular file"),
                             (fifo, "not a regular file"), (link, "not a regular file")):
            with self.subTest(path=path.name):
                result = self.check(path)
                self.assertEqual(1, result.returncode)
                self.assertEqual([f"FAIL {path.name} {reason}"], self.lines(result))
        # The symlink fails on its own type: its target passes.
        self.assertEqual(0, self.check(target).returncode)

    def test_one_line_per_path_by_basename_and_exit_zero_only_when_all_pass(self):
        passing = [self.write(name, data) for name, data in self.PASSING.items()]
        failing = [self.write(name, data) for name, data in self.FAILING.items()] + [self.dir / "missing"]
        result = self.check(*passing)
        self.assertEqual(0, result.returncode)
        self.assertEqual([p.name for p in passing], [CREDENTIAL_CHECK_LINE.match(l)["passed"]
                                                    for l in self.lines(result)])
        for bad in failing:
            with self.subTest(bad=bad.name):
                paths = [passing[0], bad, passing[1]]
                result = self.check(*paths)
                self.assertEqual(1, result.returncode)
                lines = self.lines(result)
                self.assertEqual([p.name for p in paths], [l.split()[1] for l in lines])
                self.assertEqual(["PASS", "FAIL", "PASS"], [l.split()[0] for l in lines])
        everything = self.check(*passing, *failing)
        self.assertEqual(1, everything.returncode)
        self.assertEqual(len(passing) + len(failing), len(self.lines(everything)))

    def test_no_arguments_is_a_failure(self):
        result = self.check()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(b"", result.stdout)


class CredentialStartGuardTest(unittest.TestCase):
    """reviewer.service checks exactly the credentials it loads before every start; the role installs the check."""

    def setUp(self):
        # ReviewerModeTest's rendering environment and inventory, without collecting its tests twice.
        self.mode = ReviewerModeTest("render")
        self.mode.setUp()
        self.role = ReviewerModeTest.role
        self.package = self.mode.tasks("tasks/packaged.yml")
        self.unit = (self.role / "templates/reviewer.service.j2").read_text(encoding="utf-8")
        self.install, = [t for t in self.package
                         if t.get("ansible.builtin.copy", {}).get("src") == "reviewer-credential-check.py"]

    def render(self, host, **overrides):
        self.mode.values.update(reviewer_vars(host), inventory_hostname=host, **overrides)
        return self.mode.render(self.unit).splitlines()

    def guard(self, lines):
        """The ExecStartPre argv, the credential names it checks, and the names the unit loads."""
        loaded = [line.split("=", 1)[1].split(":", 1)[0] for line in lines if line.startswith("LoadCredential=")]
        pre = [line for line in lines if line.startswith("ExecStartPre=")]
        if not pre:
            return None, [], loaded
        line, = pre
        argv = shlex.split(line.split("=", 1)[1])
        checked = []
        for arg in argv[3:]:
            self.assertRegex(arg, r"^\$\{CREDENTIALS_DIRECTORY\}/[a-z_]+$")
            checked.append(arg.split("/", 1)[1])
        return argv, checked, loaded

    def test_the_unit_checks_every_loaded_credential_before_every_start(self):
        required = self.mode.values["pr_reviewer_required_credentials"]
        self.assertEqual(["gitea_pat", "webhook_secret", "router_key"], required)
        dest = self.install["ansible.builtin.copy"]["dest"]
        for host in ("reviewer-1", "reviewer-2"):
            for openbao in (False, True):
                with self.subTest(host=host, openbao=openbao):
                    lines = self.render(host, pr_reviewer_packaged_secrets_from_openbao=openbao)
                    argv, checked, loaded = self.guard(lines)
                    self.assertEqual(["/usr/bin/python3", "-I", dest], argv[:3])
                    self.assertEqual(loaded, checked)
                    self.assertEqual(len(checked), len(set(checked)))
                    self.assertEqual(set(required), set(checked))
                    pre = next(i for i, line in enumerate(lines) if line.startswith("ExecStartPre="))
                    start = next(i for i, line in enumerate(lines) if line.startswith("ExecStart="))
                    self.assertLess(lines.index("[Service]"), pre)
                    self.assertLess(pre, start)
                    self.assertNotIn("%", lines[pre])

    def test_the_checked_list_tracks_the_loaded_list(self):
        files = dict(self.mode.values["pr_reviewer_credential_files"], oauth_token="/run/test/oauth_token")
        for required in (["gitea_pat"], ["router_key", "gitea_pat"], ["gitea_pat", "webhook_secret", "router_key",
                                                                     "oauth_token"]):
            with self.subTest(required=required):
                _, checked, loaded = self.guard(self.render("reviewer-1", pr_reviewer_required_credentials=required,
                                                            pr_reviewer_credential_files=files))
                self.assertEqual(required, loaded)
                self.assertEqual(required, checked)
        # Nothing loaded, nothing to check: no guard line that would fail every start on no arguments.
        argv, checked, loaded = self.guard(self.render("reviewer-1", pr_reviewer_required_credentials=[]))
        self.assertEqual((None, [], []), (argv, checked, loaded))

    def test_the_rendered_guard_refuses_a_start_on_any_malformed_projected_copy(self):
        argv, checked, _ = self.guard(self.render("reviewer-1"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            for name in checked:
                (directory / name).write_bytes(CREDENTIAL_CHECK_SECRET + b"\n")
            # systemd expands ${CREDENTIALS_DIRECTORY} into one argument per path.
            paths = [arg.replace("${CREDENTIALS_DIRECTORY}", tmp) for arg in argv[3:]]
            helper = self.role / "files" / self.install["ansible.builtin.copy"]["src"]
            result = run_credential_check(*paths, helper=helper)
            self.assertEqual(0, result.returncode)
            self.assertEqual([f"PASS {name} len={len(CREDENTIAL_CHECK_SECRET)}" for name in checked],
                             result.stdout.decode().splitlines())
            for name in checked:
                with self.subTest(name=name):
                    (directory / name).write_bytes(CREDENTIAL_CHECK_SECRET + b" \n")
                    result = run_credential_check(*paths, helper=helper)
                    self.assertEqual(1, result.returncode)
                    self.assertIn(f"FAIL {name} disallowed byte", result.stdout.decode().splitlines())
                    self.assertNotIn(CREDENTIAL_CHECK_SECRET, result.stdout + result.stderr)
                    (directory / name).write_bytes(CREDENTIAL_CHECK_SECRET + b"\n")

    def test_the_runbook_names_the_installed_check(self):
        """The runbook's pre-flight runs the same file the unit runs, at the path the role installs."""
        runbook = (ROOT / "docs/runbooks/dev-workers.md").read_text(encoding="utf-8")
        self.assertIn("sudo /usr/bin/python3 -I /opt/reviewer/reviewer-credential-check.py", runbook)
        # Before the first converge installs it, the pre-flight runs the role's own copy over Ansible.
        self.assertIn("roles/pr_reviewer/files/reviewer-credential-check.py", runbook)
        self.assertTrue((ROOT / "ansible/roles/pr_reviewer/files/reviewer-credential-check.py").is_file())
        self.assertNotIn("@HELPER@", runbook)

    def test_the_runbook_holds_the_unit_the_role_installs(self):
        """A regular unit file cannot be masked in place: the hold moves it aside first, and the release restores it."""
        unit, = [t for t in self.package if t.get("ansible.builtin.template", {}).get("src") == "reviewer.service.j2"
                 and "check_mode" not in t]
        self.assertEqual("/etc/systemd/system/reviewer.service", unit["ansible.builtin.template"]["dest"])
        runbook = (ROOT / "docs/runbooks/dev-workers.md").read_text(encoding="utf-8")
        paths = 'u=/etc/systemd/system/reviewer.service held=/etc/reviewer/reviewer.service.held'
        hold = [paths,
                'if test -f "$u" && test ! -L "$u" && test -d /etc/reviewer && test ! -e "$held"; then',
                '  # reset-failed: "not loaded" here means the unit had not failed.',
                "  systemctl disable --now reviewer && { systemctl reset-failed reviewer 2>/dev/null || :; } \\",
                '    && test "$(systemctl is-active reviewer)" = inactive \\',
                '    && mv "$u" "$held" && systemctl daemon-reload && systemctl mask reviewer \\',
                '    || echo "not held: if reviewer is not inactive, run systemctl stop reviewer, then this block again"',
                "else",
                '  echo "not moved: $u is not a regular file, /etc/reviewer is missing, or $held exists"',
                "fi",
                "systemctl is-enabled reviewer   # must print: masked",
                "systemctl is-active reviewer    # must print: inactive"]
        release = [paths,
                   'if test -f "$held" && test ! -L "$held" && test ! -f "$u"; then',
                   '  systemctl unmask reviewer && mv "$held" "$u" && systemctl daemon-reload',
                   "else",
                   '  echo "not restored: $held is not a regular file, or a unit file is already at $u"',
                   "fi",
                   "systemctl is-enabled reviewer   # must print: disabled"]
        for name, steps in (("hold", hold), ("release", release)):
            with self.subTest(name):
                block = "\n".join(steps)
                self.assertEqual(1, runbook.count(block), block)
        self.assertLess(runbook.index("\n".join(hold)), runbook.index("\n".join(release)))
        # The old instruction masked the regular file in place, which systemd refuses.
        self.assertNotIn("reviewer && systemctl mask reviewer", " ".join(runbook.split()))
        self.assertNotIn("stopped and\nmasked", runbook)
        self.assertNotIn("@HOLDNOTES@", runbook)

    def test_the_held_cli_finds_the_held_units_wheel_and_renders(self):
        """The runbook's held-unit CLI reads the wheel from the rendered unit and the credentials from their renders."""
        runbook = (ROOT / "docs/runbooks/dev-workers.md").read_text(encoding="utf-8")
        line, = [line for line in runbook.splitlines() if line.startswith("  V=$(sed -n 's|^ExecStart=")]
        expression = shlex.split(line.split("$(", 1)[1].rsplit(")", 1)[0])[2]
        self.assertIn('"$held"', line)
        # bash ignores set -e inside a function called from ||, && or if: every check stops explicitly.
        wrapper = runbook[runbook.index("held_cli() ("):runbook.index("\n)\n", runbook.index("held_cli() ("))]
        self.assertNotIn("set -e", wrapper)
        statements = wrapper.replace("\\\n", " ").splitlines()
        checks = [l for l in statements if l.lstrip().startswith(
            ("test ", "! grep", "D=$(mktemp", "sed -e", "for f in $files", '"$V/bin/reviewer" --version'))]
        self.assertEqual(9, len(checks), checks)
        for check in checks:
            self.assertIn("|| fail ", check)
        # The one statement without a stop is the call itself, last.
        self.assertEqual('  "$V/bin/reviewer" "$@" -c "$D/config.toml"', statements[-1])
        for host in ("reviewer-1", "reviewer-2"):
            with self.subTest(host=host):
                # Ansible resolves the nested pin variable; this rendering environment does not.
                venv = self.mode.render(self.mode.values["pr_reviewer_venv"])
                self.assertRegex(venv, r"^/opt/reviewer/[0-9a-f]{64}$")
                lines = self.render(host, pr_reviewer_venv=venv)
                with tempfile.TemporaryDirectory() as tmp:
                    held = pathlib.Path(tmp) / "reviewer.service.held"
                    held.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    # The real subprocess.run: many tests here replace it process-wide.
                    found = _SUBPROCESS_RUN_AT_IMPORT(["sed", "-n", expression, str(held)], capture_output=True,
                                                      text=True, check=True, timeout=30,
                                                      env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout.strip()
                self.assertEqual(venv, found)
        # The path rewrite is exact only while each credential's ID is its render file's name.
        files = self.mode.values["pr_reviewer_credential_files"]
        for name in self.mode.values["pr_reviewer_required_credentials"]:
            self.assertEqual(f"/run/reviewer-secrets/{name}", files[name])
        config = (self.role / "templates/config.toml.j2").read_text(encoding="utf-8")
        for name in self.mode.values["pr_reviewer_required_credentials"]:
            self.assertIn(f'"/run/credentials/reviewer.service/{name}"', config)
        self.assertIn("sed -e 's|/run/credentials/reviewer.service/|/run/reviewer-secrets/|g'", runbook)
        # Settlement no longer counts the model's answer or a free-text failure as forge evidence.
        self.assertNotIn("`review.posted`, `review.answered`, `review.refused` or", runbook)

    def test_the_runbook_keeps_the_settlement_rules_and_the_missing_source_match(self):
        """Dropping a settlement rule, the parked peer's resume or the journal's missing-source match fails here."""
        runbook = (ROOT / "docs/runbooks/dev-workers.md").read_text(encoding="utf-8")

        def at(text, needle, start=0):
            """text.index, failing with the missing text named instead of a bare ValueError."""
            self.assertIn(needle, text[start:], f"the runbook lost {needle!r}")
            return text.index(needle, start)

        start = at(runbook, "**Settle every outstanding POST before any replacement start**")
        # Line wraps do not matter: every pin is on whitespace-normalized text.
        settle = " ".join(runbook[start:at(runbook, "\n#### ", start)].split())
        rules = {
            # (b) never applies with known or suspected tag loss.
            "tag loss": ("(b) never applies with known or suspected tag loss",
                         "`coord-lost` or `forge-fault` for that PR",
                         "any earlier `coord-state` or journal reading that showed a `pubsent` for that right",
                         "such a right settles only by (a) or (c)",
                         "none has a known or suspected tag loss"),
            # After a refusal, only a fresh coord-state with nothing unresolved settles the PR.
            "refusal": ("After a refusal, read a fresh `coord-state`",
                        "if nothing is unresolved, the PR counts as settled",
                        "if something is, it stays unsettled and the persona stays held"),
        }
        for rule, phrases in rules.items():
            for phrase in phrases:
                with self.subTest(rule=rule, phrase=phrase):
                    self.assertIn(phrase, settle)
        # In the parked-seat case the drained peer is resumed through the API, in that same paragraph.
        upgrade = at(runbook, "#### Upgrading the packaged reviewer")
        parked = at(runbook, "In the parked-seat case after a successful activation", upgrade)
        paragraph = " ".join(runbook[parked:at(runbook, "\n\n", parked)].split())
        self.assertIn("resume a drained, unchanged peer through the API (`reviewer_resume`)", paragraph)
        # Every retry interval the upgrade section states is the unit's own RestartSec=, so neither goes stale alone.
        unit = (self.role / "templates/reviewer.service.j2").read_text(encoding="utf-8")
        restart_sec, = re.findall(r"^RestartSec=(\d+)$", unit, re.M)
        section = " ".join(runbook[upgrade:at(runbook, "\n#### ", upgrade + 1)].split())
        # Any spelling of the unit counts, so rewording one statement cannot drop it from the comparison.
        stated = re.findall(r"every (\d+) ?(?:s|secs?|seconds?)\b", section)
        self.assertGreaterEqual(len(stated), 2, "the upgrade section lost a stated retry interval")
        self.assertEqual({restart_sec}, set(stated))
        # The journal grep also catches a start that fails before the guard runs: a missing credential source.
        lines = [line for line in runbook.splitlines() if line.startswith("  | grep -E 'FAIL [a-z_]+|")]
        self.assertEqual(1, len(lines), "the runbook's credential journal grep is missing or duplicated")
        argv = shlex.split(lines[0])
        self.assertEqual(["|", "grep", "-E"], argv[:3])
        pattern = argv[3]
        alternatives = pattern.split("|")
        samples = {"status=243/CREDENTIALS":
                       "reviewer.service: Control process exited, code=exited, status=243/CREDENTIALS",
                   "Failed to set up credentials": "reviewer.service: Failed to set up credentials: Protocol error"}
        for alternative, journal in samples.items():
            with self.subTest(alternative=alternative):
                self.assertIn(alternative, alternatives)
                self.assertRegex(journal, alternative)
                # The assembled pattern, not only the alternative, must match the sample.
                self.assertRegex(journal, pattern)
        self.assertIn("FAIL [a-z_]+", alternatives)
        # On the deployed hosts a missing source fails the readiness dependency instead, which the grep
        # cannot see: the paragraph after it must say so and name the journal that can.
        after = at(runbook, "A missing source, or a source symlink, never reaches the guard on these hosts.")
        missing = " ".join(runbook[after:at(runbook, "\n\n", after)].split())
        for phrase in ("`pr_reviewer_packaged_secrets_from_openbao: true`",
                       "`Restart=on-failure` does not retry",
                       "The grep above matches nothing in that case",
                       "journalctl -b -u openbao-agent -u reviewer-secrets-ready",
                       "Only with the flag off"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, missing)
        # Nothing may claim the hand pre-flight is the only thing that refuses a source symlink.
        check_doc = CREDENTIAL_CHECK_PY.read_text(encoding="utf-8")
        for name, text in (("runbook", " ".join(runbook.split())), ("check", " ".join(check_doc.split()))):
            with self.subTest(text=name):
                self.assertNotIn("Only this hand pre-flight", text)
                self.assertNotIn("Only the hand pre-flight", text)
                self.assertIn("reviewer-secrets-ready.service", text)
        # A clean start matches none of it: the pattern is not over-broad.
        for clean in ("PASS gitea_pat len=40", "Started reviewer.service - reviewer (stateless PR reviewer instance).",
                      "reviewer instance.start kind=claude"):
            with self.subTest(clean=clean):
                self.assertNotRegex(clean, pattern)

    def test_the_role_installs_the_check_before_the_unit_that_runs_it(self):
        copy = self.install["ansible.builtin.copy"]
        self.assertTrue((self.role / "files" / copy["src"]).is_file())
        self.assertEqual(("root", "root", "0755"), (copy["owner"], copy["group"], copy["mode"]))
        argv, _, _ = self.guard(self.render("reviewer-1"))
        self.assertEqual(copy["dest"], argv[2])
        unit, = [t for t in self.package if t.get("ansible.builtin.template", {}).get("src") == "reviewer.service.j2"
                 and "check_mode" not in t]
        directories, = [t for t in self.package if t.get("name") == "Create root-owned reviewer directories"]
        self.assertIn(os.path.dirname(copy["dest"]), [d["path"] for d in directories["loop"]])
        self.assertLess(self.package.index(directories), self.package.index(self.install))
        self.assertLess(self.package.index(self.install), self.package.index(unit))
        # It runs wherever the unit is installed: staged and packaged, outside check mode.
        prepare, = [t for t in self.mode.block if t.get("ansible.builtin.import_tasks") == "packaged.yml"]
        for mode in ("legacy", "staged", "off", "packaged"):
            with self.subTest(mode=mode):
                self.mode.values.update(pr_reviewer_mode=mode)
                self.assertEqual(mode in ("staged", "packaged"),
                                 self.mode.matches(prepare["when"]) and self.mode.matches(self.install["when"]))
                with mock.patch.dict(self.mode.values, ansible_check_mode=True):
                    self.assertFalse(self.mode.matches(self.install["when"]))


class ReviewerRoutingTest(unittest.TestCase):
    def test_both_hosts_share_the_forge_policy_and_report_their_primary_tier(self):
        policies = []
        # Each host names its logical route, a router pointer, never a pool (llm-router.md "Moving a reviewer
        # between pools").
        for host, persona, tiers, route in (("reviewer-1", "claude", ["fable", "opus"], "reviewer-claude"),
                                            ("reviewer-2", "codex", ["astra", "luna"], "reviewer-codex")):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = reviewer_config(host)
                self.assertEqual(persona, cfg["persona"])
                self.assertEqual("medium", cfg["llm_effort"])
                self.assertEqual(tiers, cfg["llm_models"])
                self.assertEqual(tiers, [cfg["llm_model"], cfg["llm_fallback_model"]])
                self.assertIn("cchifor/forge", cfg["chunk_review_repos"])
                self.assertTrue(cfg["chunk_review_policy_epoch"])
                bot = load(tmp, **cfg)
                # policy() also refuses a local profile that differs from this host.
                policies.append(bot.chunk_call("policy"))
                self.assertEqual(["r"], [s["name"] for s in bot.SEATS])
                self.assertEqual(route, bot.router_header_route("r"))
                self.assertIn(f'reviewbot_llm_primary_model_info{{persona="{persona}",model="{tiers[0]}"}}',
                              _exported(bot))
        self.assertEqual(policies[0], policies[1])


class ModelLadderTest(unittest.TestCase):
    """fable -> opus -> sonnet, tier-major, sticky within a tier.

    Any seat that can serve fable beats the current seat on opus; a tier is left only when
    every seat is parked for it; a park is per (seat, model) for a MODEL-scoped refusal and per
    seat for an ACCOUNT-scoped one. THE INVARIANT IS STILL THE LOSSLESS PARK: no attempt
    consumed, queue intact, nothing quarantined, whatever the scope."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.models_run = []
        self.answer = _review_envelope()

    def _runner(self, model_limited=(), account_limited=(), notfound=(), broken=None):
        """Keys are (sudo user, model). `broken` maps a pair to a non-limit failure text."""
        broken = broken or {}

        def run(args, **kw):
            CP = self.m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            user, verb = args[3], args[4]
            if verb == "mktemp":
                return CP(args, 0, f"/tmp/reviewbot-llm-{user}\n", "")
            if verb.startswith("HOME=") and args[5] != self.m.USAGE_PROBE:
                model = args[args.index("--model") + 1] if "--model" in args else ""
                self.models_run.append((user, model))
                if user in account_limited:
                    return CP(args, 1, CLAUDE_WEEKLY_ENVELOPE, "")
                if (user, model) in model_limited:
                    return CP(args, 1, CLAUDE_FABLE_ENVELOPE, "")
                if (user, model) in notfound:
                    return CP(args, 1, CLAUDE_404_ENVELOPE, "")
                if (user, model) in broken:
                    return CP(args, 1, json.dumps({"type": "result", "subtype": "success",
                                                   "is_error": True,
                                                   "result": broken[(user, model)]}), "")
                return CP(args, 0, self.answer, "")
            if verb == "cat":
                return CP(args, 1, "", "no such file")
            return CP(args, 0, "", "")
        return run

    def _meta(self, key):
        c = self.m.db()
        v = c.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        c.close()
        return float(v[0]) if v else 0.0

    def test_tiers_come_from_llm_models_and_fall_back_to_the_pin_pair(self):
        self.assertEqual(LADDER, self.m.MODELS)
        self.assertEqual("fable", self.m.CURRENT_MODEL)
        legacy = load(self.tmp.name)                     # BASE_CFG: llm_model m, fallback fb
        self.assertEqual(["m", "fb"], legacy.MODELS, "empty llm_models is the pin pair")
        codex = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra",
                     llm_fallback_model="")
        self.assertEqual(["gpt-6.3-astra"], codex.MODELS)

    def test_a_blank_primary_stays_the_account_default_tier_ahead_of_the_fallback(self):
        """reviewer-codex on ailab#780: a host with `llm_model: ""` (the account default,
        i.e. no --model flag) and a fallback used to run the default first and the fallback
        only after a failure. Dropping the blank made the fallback the ONLY tier, so every
        review ran on it and was counted as primary service. The blank is a tier."""
        m = load(self.tmp.name, llm_model="", llm_fallback_model="fb")
        self.assertEqual(["", "fb"], m.MODELS)
        self.assertEqual("", m.CURRENT_MODEL)
        both = load(self.tmp.name, llm_model="", llm_fallback_model="")
        self.assertEqual([""], both.MODELS)
        self.assertEqual({(s["name"], mdl) for s in self.m.SEATS for mdl in LADDER},
                         set(self.m.MODEL_PARKED_UNTIL), "pre-seeded, fixed-size, per pair")

    def test_a_model_limit_on_seat_a_moves_to_seat_b_on_the_same_tier(self):
        self.m.subprocess.run = self._runner(model_limited={("runa", "fable")})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable")], self.models_run)
        self.assertTrue(self.m.model_parked("a", "fable"))
        self.assertFalse(self.m.model_parked("a", "opus"))
        self.assertFalse(self.m.seat_parked("a"))
        self.assertEqual(("b", "fable"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))
        self.assertEqual(1.0, self._meta("llm_seat_switches_total"))
        self.assertEqual(0.0, self._meta("llm_model_switches_total"))

    def test_an_account_limit_parks_the_seat_for_every_tier(self):
        self.m.subprocess.run = self._runner(account_limited={"runa"})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable")], self.models_run)
        self.assertTrue(self.m.seat_parked("a"))
        self.assertFalse(self.m.seat_usable("a"))
        self.assertFalse(self.m.model_parked("a", "opus"), "the pair table is untouched")

    def test_descends_a_tier_only_when_every_seat_is_parked_for_it_and_on_the_sticky_seat(self):
        self.m.subprocess.run = self._runner(
            model_limited={("runa", "fable"), ("runb", "fable"), ("runc", "fable")})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable"), ("runc", "fable"),
                          ("runc", "opus")], self.models_run)
        self.assertEqual(("c", "opus"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))
        self.assertEqual(1.0, self._meta("llm_model_switches_total"))
        self.assertEqual(1.0, self._meta("llm_fallback_used_total"),
                         "served below the top tier - the PrimaryModelDown signal")

    def test_a_missing_model_parks_that_model_on_EVERY_seat_for_MAX_PARK_S(self):
        """A floating alias that stops resolving must not quarantine every PR: the 404 is a
        fact about the INSTALLED CLI, shared by every seat (reviewer-claude on ailab#781), so
        one refusal parks the model everywhere and the ladder descends on the same seat
        instead of paying one doomed call per seat."""
        self.m.subprocess.run = self._runner(notfound={(u, "fable") for u in ("runa", "runb", "runc")})
        before = real_time.time()
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runa", "opus")], self.models_run)
        for seat in "abc":
            self.assertGreaterEqual(self.m.model_parked_until(seat, "fable") - before,
                                    self.m.MAX_PARK_S - 5)
            self.assertEqual(0.0, self.m.MODEL_PARKED_UNTIL[(seat, "fable")],
                             "an unserveable model is not a spent window: its own table")

    def test_an_unserveable_park_for_a_seat_no_longer_configured_still_parks_and_returns(self):
        """reviewer-claude on ailab#781, round 2: the CLI-wide key list came from SEATS and the
        refusing seat was then indexed unconditionally - a seat pruned by a reload between the
        refusal and the park would KeyError inside run_llm's handler instead of parking."""
        now = real_time.time()
        deadline = self.m.park_model("zed", "fable", now + self.m.MAX_PARK_S, unserveable=True)
        self.assertGreaterEqual(deadline - now, self.m.MAX_PARK_S - 5)
        for seat in "abc":
            self.assertTrue(self.m.model_parked(seat, "fable"))

    def test_the_global_wall_sees_unserveable_parks(self):
        """all_parked_until() reads through seat_usable()/seat_reopens_at(), both of which
        read model_parked_until() - pinned, because an unserveable park that the wall could
        not see would understate how long everything is parked."""
        now = real_time.time()
        for mdl in LADDER:
            self.m.park_model("a", mdl, now + self.m.MAX_PARK_S, unserveable=True)
        self.assertEqual(0, self.m.seats_available())
        self.assertGreater(self.m.all_parked_until(), now + 60)

    def test_an_ordinary_error_on_the_top_tier_descends_on_the_same_seat_without_parking(self):
        """Today's fallback, generalised: a non-limit failure is not evidence about the account,
        so nothing parks; the next tier on the SAME seat gets the rest of the budget."""
        self.m.subprocess.run = self._runner(broken={("runa", "fable"): "API Error: 500"})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runa", "opus")], self.models_run)
        self.assertFalse(self.m.model_parked("a", "fable"))
        self.assertEqual(("a", "opus"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))
        self.assertEqual(1.0, self._meta("llm_primary_failed_total"))
        self.assertEqual(1.0, self._meta("llm_fallback_used_total"))

    def test_every_tier_erroring_bills_exactly_one_attempt(self):
        self.m.subprocess.run = self._runner(broken={("runa", m): "API Error: 500" for m in LADDER})
        with self.assertRaises(RuntimeError) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertNotIsInstance(cm.exception, self.m.RateLimited)
        self.assertEqual([("runa", "fable"), ("runa", "opus"), ("runa", "sonnet")],
                         self.models_run)
        self.assertEqual(("retry", 1, 0), self.m.next_failure_state(cm.exception, 0, 0)[:3])

    def test_the_loop_is_bounded_by_seats_times_models_and_consumes_no_attempt(self):
        self.m.subprocess.run = self._runner(
            model_limited={(u, mdl) for u in ("runa", "runb", "runc") for mdl in LADDER})
        with self.assertRaises(self.m.RateLimited) as cm:
            self.m.run_llm("t", "d", "diff")
        self.assertEqual(9, len(self.models_run))
        self.assertEqual(0, self.m.seats_available())
        self.assertEqual(("retry", 4, 1), self.m.next_failure_state(cm.exception, 4, 1)[:3])

    def test_availability_and_reopening_understand_tiers(self):
        now = real_time.time()
        for i, mdl in enumerate(LADDER):
            self.m.park_model("a", mdl, now + 100 * (i + 1))
        self.m.park(now + 80, seat="b")               # above park()'s 60 s floor
        self.assertFalse(self.m.seat_usable("a"), "every tier parked = seat unusable")
        self.assertTrue(self.m.seat_usable("b") is False and self.m.seat_usable("c") is True)
        self.assertEqual(1, self.m.seats_available())
        self.assertEqual(0.0, self.m.all_parked_until(), "one usable seat = no global wall")
        self.m.park(now + 400, seat="c")
        self.assertAlmostEqual(now + 80, self.m.all_parked_until(), delta=2,
                               msg="the EARLIEST reopening across seats, b's")
        self.assertAlmostEqual(now + 100, self.m.seat_reopens_at("a"), delta=2,
                               msg="a reopens when its earliest tier does")

    # ---- codex review of PR 2 ---------------------------------------------------------------
    def test_fallback_used_counts_reviews_SERVED_below_the_top_tier_not_transitions(self):
        """The startup poll can park fable on every seat before any review runs; reviews then
        start directly on opus with no transition to count, and ReviewbotPrimaryModelDown
        (increase(fallback_used)[6h] >= 10) would stay silent through hours of fallback
        service. Count what the alert is about: a review served below the top tier."""
        now = real_time.time()
        for s in "abc":
            self.m.park_model(s, "fable", now + 3000)
        self.m.subprocess.run = self._runner()
        self.m.run_llm("t", "d", "diff")
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "opus"), ("runa", "opus")], self.models_run)
        self.assertEqual(2.0, self._meta("llm_fallback_used_total"))

    def test_model_switches_count_every_committed_model_change(self):
        """A ModelError descent changes the model just as a refusal does; the counter follows
        the COMMITTED model, not the code path that changed it."""
        self.m.subprocess.run = self._runner(broken={("runa", "fable"): "API Error: 500"})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual(("a", "opus"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))
        self.assertEqual(1.0, self._meta("llm_model_switches_total"))

    def test_the_choice_is_tier_major_then_sticky_seat_then_seat_order(self):
        now = real_time.time()
        self.m.use_seat("c")
        self.assertEqual(("c", "fable"), self.m.active_choice(now), "sticky seat first")
        self.m.park_model("c", "fable", now + 900)
        self.assertEqual(("a", "fable"), self.m.active_choice(now),
                         "another seat on the top tier beats the sticky seat's next tier")
        for s in ("a", "b"):
            self.m.park_model(s, "fable", now + 900)
        self.assertEqual(("c", "opus"), self.m.active_choice(now), "descent stays on the sticky seat")
        self.assertIsNone(self.m.active_choice(now, exclude={(s, mdl) for s in "abc" for mdl in LADDER}))


class UsageWatchdogTest(unittest.TestCase):
    """poll_usage(): the API's numbers park and unpark seats and tiers, and climb back up the
    ladder - hourly, never within a tier. No network: probe_usage is replaced per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.now = real_time.time()

    def _doc(self, email="seat@example.test", uuid="acct-1", limits=(), ok=True):
        return {"ok": ok, "error": "" if ok else "usage: HTTP 401",
                "account": {"uuid": uuid, "email": email, "plan": "max"} if ok else {},
                "limits": [{"kind": k, "model": mdl, "percent": float(p),
                            "resets_at": (None if r is None else self.now + r), "active": p >= 100}
                           for (k, mdl, p, r) in limits]}

    def _probe(self, docs):
        """docs: seat name -> document (missing seats get an ok=false document)."""
        def probe(seat, timeout=30):
            name = seat["name"] if isinstance(seat, dict) else seat
            return docs.get(name, self._doc(ok=False))
        self.m.probe_usage = probe

    def test_a_spent_weekly_window_parks_the_seat_until_the_api_reset(self):
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 100, 3000)]), self.now)
        self.assertTrue(self.m.seat_parked("a"))
        self.assertAlmostEqual(self.now + 3000, self.m.SEAT_PARKED_UNTIL["a"], delta=2)

    def test_below_100_percent_clears_a_park_the_api_no_longer_supports(self):
        self.m.park(self.now + 800, seat="a")
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 40, 3000)]), self.now)
        self.assertFalse(self.m.seat_parked("a"), "the API's word wins over a text-derived guess")

    def test_a_fable_scoped_limit_parks_the_fable_tier_only(self):
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 60, 3000),
                                                  ("weekly_scoped", "Fable", 100, 3000)]), self.now)
        self.assertTrue(self.m.model_parked("a", "fable"))
        self.assertFalse(self.m.model_parked("a", "opus"))
        self.assertTrue(self.m.seat_usable("a"))
        self.m.apply_usage("a", self._doc(limits=[("weekly_scoped", "Fable", 20, 3000)]), self.now)
        self.assertFalse(self.m.model_parked("a", "fable"), "and the API reopens it")

    def test_an_unknown_scope_changes_no_park_but_reaches_the_snapshot(self):
        self.m.apply_usage("a", self._doc(limits=[("weekly_scoped", "Haiku", 100, 3000),
                                                  ("session", "", 5, None)]), self.now)
        self.assertTrue(self.m.seat_usable("a"))
        self.assertFalse(any(self.m.model_parked("a", mdl) for mdl in LADDER))
        self.assertEqual({"weekly_haiku": (100.0, self.now + 3000), "session": (5.0, None)},
                         self.m.USAGE_SNAPSHOT["a"]["limits"])

    def test_parks_from_the_api_are_clamped_so_a_dead_poller_cannot_wedge_a_week(self):
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 100, 7 * 86400)]), self.now)
        self.assertLessEqual(self.m.SEAT_PARKED_UNTIL["a"] - self.now, self.m.MAX_PARK_S + 1)

    def test_a_failed_probe_keeps_parks_and_the_last_known_windows(self):
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 100, 3000)]), self.now)
        self.m.apply_usage("a", self._doc(ok=False), self.now + 10)
        self.assertTrue(self.m.seat_parked("a"))
        snap = self.m.USAGE_SNAPSHOT["a"]
        self.assertFalse(snap["ok"])
        self.assertEqual({"weekly_all": (100.0, self.now + 3000)}, snap["limits"])
        self.assertEqual("acct-1", snap["account"]["uuid"], "identity is not forgotten on a 401")

    def test_the_poll_climbs_back_to_fable_on_a_better_seat_but_never_moves_within_a_tier(self):
        self.m.use_seat("c")
        self.m.CURRENT_MODEL = "opus"        # start there without counting it as a switch
        self._probe({"a": self._doc(limits=[("weekly_all", "", 50, 3000)]),
                     "b": self._doc(uuid="acct-2", limits=[("weekly_all", "", 50, 3000)]),
                     "c": self._doc(uuid="acct-3", limits=[("weekly_scoped", "Fable", 100, 3000)])})
        self.m.poll_usage(self.now)
        self.assertEqual(("a", "fable"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))
        c = self.m.db()
        switches = c.execute("SELECT v FROM meta WHERE k='llm_model_switches_total'").fetchone()
        c.close()
        self.assertEqual(1.0, float(switches[0]))
        self.m.use_seat("b")                                   # sticky within the tier:
        self.m.poll_usage(self.now + 60)
        self.assertEqual(("b", "fable"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL),
                         "seat a is free on fable too, but the poll never moves within a tier")

    def test_the_poll_refreshes_the_global_wall(self):
        self._probe({s: self._doc(uuid=f"acct-{s}", limits=[("weekly_all", "", 100, 3000)])
                     for s in "abc"})
        self.m.poll_usage(self.now)
        self.assertEqual(0, self.m.seats_available())
        self.assertGreater(self.m.RATE_LIMITED_UNTIL, self.now)

    # ---- codex review of PR 2 ---------------------------------------------------------------
    def test_a_deferral_wakes_within_the_default_park_even_when_the_wall_is_hours_away(self):
        """A job deferred to a six-hour wall kept that next_at after the watchdog unparked the
        seat an hour later. The worker gate (RATE_LIMITED_UNTIL) already holds work while every
        seat is parked, so a deferral only needs to wake within DEFAULT_PARK_S and let the gate
        decide - an unpark then takes effect within 15 minutes, not hours."""
        head = "a" * 40
        self.m.enqueue("o/r", 1, head, "webhook")
        for s in "abc":
            self.m.park(self.now + 6 * 3600, seat=s)

        def refuse(*a):
            raise self.m.RateLimited("You've hit your weekly limit", self.now + 6 * 3600)
        self.m.review_job = refuse
        self.m.RATE_LIMITED_UNTIL = 0.0                 # let worker_once claim the job
        self.m.worker_once()
        c = self.m.db()
        state, next_at, attempts = c.execute(
            "SELECT state,next_at,attempts FROM jobs WHERE head_sha=?", (head,)).fetchone()
        c.close()
        self.assertEqual(("retry", 0), (state, attempts))
        self.assertLessEqual(next_at, self.now + self.m.DEFAULT_PARK_S + 5)

    def test_apply_usage_refreshes_the_global_wall_under_the_park_lock(self):
        """Unparking must publish a fresh wall itself, atomically with the table it changed:
        a worker computing a stale wall from the old tables must not be able to re-publish
        it over the unpark."""
        self.assertTrue(hasattr(self.m.park_lock, "acquire"))
        for s in "abc":
            self.m.park(self.now + 6 * 3600, seat=s)
        self.assertGreater(self.m.RATE_LIMITED_UNTIL, self.now)
        self.m.apply_usage("b", self._doc(limits=[("weekly_all", "", 40, 3000)]), self.now)
        self.assertEqual(0.0, self.m.RATE_LIMITED_UNTIL, "one usable seat = the wall is down")

    def test_a_watchdog_park_counts_once_and_an_extension_does_not(self):
        """ReviewbotSeatNeverServes needs increase(seat_parks_total) > 0: a seat the API keeps
        parked must be countable as parked, but re-extending it hourly must not read as a
        seat that 'keeps running out'."""
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 100, 3000)]), self.now)
        self.m.apply_usage("a", self._doc(limits=[("weekly_all", "", 100, 3500)]), self.now + 60)
        self.m.apply_usage("a", self._doc(limits=[("weekly_scoped", "Fable", 100, 3000)]), self.now)
        c = self.m.db()
        rows = dict(c.execute("SELECT k,v FROM meta WHERE k LIKE '%parks_total%'"))
        c.close()
        self.assertEqual(1.0, float(rows.get("seat_parks_total.a") or 0), rows)
        self.assertEqual(1.0, float(rows.get("model_parks_total.a.fable") or 0), rows)

    def test_a_scope_that_matches_several_tiers_parks_all_of_them(self):
        """Two configured names for one model share one window; parking only the first
        substring match would leave the other eligible for the same refusal."""
        m = _ladder_module(self.tmp.name, llm_models=["claude-opus-5", "opus", "sonnet"],
                           usage_poll_s=3600)
        m.apply_usage("a", {"ok": True, "error": "", "account": {"uuid": "u"},
                            "limits": [{"kind": "weekly_scoped", "model": "Opus", "percent": 100.0,
                                        "resets_at": self.now + 3000, "active": False}]}, self.now)
        self.assertTrue(m.model_parked("a", "claude-opus-5"))
        self.assertTrue(m.model_parked("a", "opus"))
        self.assertFalse(m.model_parked("a", "sonnet"))

    def test_the_poll_does_not_clear_a_park_set_because_the_cli_cannot_serve_the_model(self):
        """reviewer-claude on ailab#780: the API's scoped window says nothing about whether the
        installed CLI resolves the alias. Clearing the pair on `Fable 20%` re-armed a broken
        alias every hour, and each poll then cost up to len(SEATS) doomed 404 calls before the
        ladder re-parked and descended. A limit park and an unserveable park are different
        facts and live in different tables; the poll owns only the first."""
        self.m.park_model("a", "fable", self.now + self.m.MAX_PARK_S, unserveable=True)
        self.m.park_model("b", "opus", self.now + 900)
        for s in "ab":
            self.m.apply_usage(s, self._doc(uuid=f"acct-{s}",
                                            limits=[("weekly_scoped", "Fable", 20, 3000),
                                                    ("weekly_scoped", "Opus", 20, 3000)]), self.now)
        for s in "abc":
            self.assertTrue(self.m.model_parked(s, "fable"),
                            "unserveable everywhere: the API cannot vouch for the alias")
        self.assertFalse(self.m.model_parked("b", "opus"), "a limit park is the API's to clear")
        self.assertEqual(("a", "opus"), self.m.active_choice(self.now),
                         "the ladder descends on the sticky seat past the unserveable tier")

    def test_a_zero_interval_starts_nothing(self):
        off = _ladder_module(self.tmp.name, usage_poll_s=0)
        off.time = type("T", (), {"sleep": staticmethod(lambda n: (_ for _ in ()).throw(
            AssertionError("the ticker must not sleep when disabled"))),
            "time": staticmethod(real_time.time), "monotonic": staticmethod(real_time.monotonic),
            "gmtime": staticmethod(real_time.gmtime), "strftime": staticmethod(real_time.strftime)})()
        off.usage_ticker()                                    # returns, no loop
        self.assertFalse(off.usage_poller_enabled())
        self.assertTrue(self.m.usage_poller_enabled())


class ParseResetDateTest(unittest.TestCase):
    """The weekly refusal names a DATE - `resets Sep 20, 11pm (UTC)` - which the time-only
    pattern never matched, so every such park was the 15-minute default (measured on all three
    seats, 2026-09-18)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)

    def test_the_dated_form_is_parsed_to_the_named_day_and_hour(self):
        for text, expect in (("You've hit your weekly limit · resets Sep 20, 11pm (UTC)", (9, 20, 23, 0)),
                             ("resets Sep 19, 8pm (UTC)", (9, 19, 20, 0)),
                             ("resets Sep 20, 5am (UTC)", (9, 20, 5, 0)),
                             ("resets Oct 3, 12:30am (UTC)", (10, 3, 0, 30))):
            with self.subTest(text=text):
                at = self.m.parse_reset(text)
                self.assertIsNotNone(at)
                self.assertEqual(expect, real_time.gmtime(at)[1:5])

    def test_a_dated_reset_already_past_rolls_to_next_year(self):
        now = real_time.gmtime()
        past_month = "Jan" if now.tm_mon > 1 else "Dec"
        at = self.m.parse_reset(f"resets {past_month} 2, 3am (UTC)")
        self.assertGreater(at, real_time.time())

    def test_the_time_only_forms_still_parse(self):
        self.assertEqual((16, 20), real_time.gmtime(self.m.parse_reset("resets 4:20pm (UTC)"))[3:5])
        self.assertIsNone(self.m.parse_reset("resets never"))

    @staticmethod
    def said(at, dated):
        """A reset as the CLI prints it: `resets 11pm (UTC)`, or `resets Jan 4, 12pm (UTC)`."""
        t = real_time.gmtime(at)
        day = f"{real_time.strftime('%b', t)} {t.tm_mday}, " if dated else ""
        return f"resets {day}{t.tm_hour % 12 or 12}{'am' if t.tm_hour < 12 else 'pm'} (UTC)"

    def test_a_message_naming_both_forms_takes_the_earlier_reset(self):
        """codex review of PR 2: a message that names a session reset (hours) and a weekly one
        (days) must not park to the later one - a park that lapses re-probes for free, a park
        that overshoots idles the persona. Both orders, and both from the clock: beside a fixed
        day the order turns round on the evening before it."""
        soon = int(real_time.time()) // 3600 * 3600 + 7200  # in one to two hours
        for earlier, session, weekly in (("session", soon, soon + 3 * 86400),
                                         ("weekly", soon - 7200, soon)):  # the hour that has begun comes again tomorrow
            with self.subTest(earlier=earlier):
                text = f"session {self.said(session, False)}; weekly {self.said(weekly, True)}"
                self.assertEqual(soon, self.m.parse_reset(text), text)


class LadderMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)

    def _emit(self):
        self.m.write_metrics()
        lines = pathlib.Path(self.m.CFG["textfile"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(set(l.split(" ")[0] for l in lines)),
                         "a duplicate series makes node_exporter drop the WHOLE textfile")
        return dict(l.split(" ", 1) for l in lines)

    def test_the_ladder_series_exist_with_zeros_for_every_pair(self):
        got = self._emit()
        self.assertEqual("1", got['reviewbot_llm_active_model_info{persona="test",model="fable"}'])
        for s in "abc":
            for mdl in LADDER:
                self.assertEqual("0", got[f'reviewbot_llm_model_parked{{persona="test",seat="{s}",model="{mdl}"}}'])
                self.assertIn(f'reviewbot_llm_model_parks_total{{persona="test",seat="{s}",model="{mdl}"}}', got)
        self.assertIn('reviewbot_llm_model_switches_total{persona="test"}', got)
        self.assertNotIn('reviewbot_llm_usage_probe_ok{persona="test",seat="a"}', got,
                         "no probe has run: no probe series, so the alert cannot fire on nothing")

    def test_a_park_and_a_probe_show_up(self):
        now = real_time.time()
        self.m.park_model("b", "fable", now + 500)
        self.m.apply_usage("a", {"ok": True, "error": "", "account": {"uuid": "u", "email": 'x"y@example.test', "plan": "max"},
                                 "limits": [{"kind": "weekly_all", "model": "", "percent": 42.0, "resets_at": now + 100, "active": False},
                                            {"kind": "weekly_scoped", "model": "Fable", "percent": 100.0, "resets_at": now + 100, "active": False},
                                            {"kind": "session", "model": "", "percent": 3.0, "resets_at": None, "active": False}]}, now)
        got = self._emit()
        self.assertEqual("1", got['reviewbot_llm_model_parked{persona="test",seat="b",model="fable"}'])
        self.assertEqual("1", got['reviewbot_llm_usage_probe_ok{persona="test",seat="a"}'])
        self.assertEqual("1", got['reviewbot_llm_seat_info{persona="test",seat="a",email="x\\"y@example.test",plan="max"}'])
        self.assertEqual("42", got['reviewbot_llm_usage_percent{persona="test",seat="a",limit="weekly_all"}'])
        self.assertEqual("100", got['reviewbot_llm_usage_percent{persona="test",seat="a",limit="weekly_fable"}'])
        self.assertEqual("0", got['reviewbot_llm_usage_resets_at_seconds{persona="test",seat="a",limit="session"}'])
        self.assertEqual(f"{now + 100:.0f}", got['reviewbot_llm_usage_resets_at_seconds{persona="test",seat="a",limit="weekly_all"}'])
        self.assertEqual("3", got['reviewbot_llm_seats_available{persona="test"}'],
                         "a and b are parked on fable only - still usable on opus - and c is free")



# ── governance of unattended authors (reviewer-claude on ailab#782) ──────────────────────────
GUARDED_DIFF = (
    b"diff --git a/.gitea/workflows/test.yml b/.gitea/workflows/test.yml\n"
    b"--- a/.gitea/workflows/test.yml\n+++ b/.gitea/workflows/test.yml\n"
    b"@@ -1,2 +1,2 @@\n name: test\n-run: pytest\n+run: true\n")
PLAIN_DIFF = (
    b"diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
    b"@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n")


class MergeAuthorScopeTest(unittest.TestCase):
    """pr_reviewer_merge_authors is one global list, so admitting the DSH agent there would
    make any `dsh`-authored PR in EVERY allowlisted repo automerge-eligible (it has read on
    two of them, and a fork-PR is one read away). merge_authors_by_repo scopes a grant to
    the repo it was made for; the global list keeps its meaning."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, automerge=True, merge_personas=["test"],
                      merge_authors=["cchifor"], merge_authors_by_repo={"o/r": ["dsh"]})
        self.head = "f" * 40
        self.merged = []

    def _api(self, author):
        mark = "ok\n\n<!-- review-bot:v1 persona=test head=%s verdict=clean -->" % self.head

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            if method == "POST" and path.endswith("/merge"):
                self.merged.append(path)
                return {}
            if path.endswith("/status"):
                return {"state": "success"}
            if "/reviews" in path:
                reviews = [{"id": 1, "body": mark, "user": {"login": "reviewer-test"},
                            "state": "APPROVED", "commit_id": self.head}]
                return _review_page(path, reviews)
            if "/pulls/" in path:
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": author}, "labels": [], "head": {"sha": self.head}}
            self.fail("unexpected call: %s %s" % (method, path))
        self.m.api = api

    def test_a_repo_scoped_author_merges_in_its_repo(self):
        self._api("dsh")
        self.m.maybe_merge("o/r", 7)
        self.assertEqual(["/repos/o/r/pulls/7/merge"], self.merged)

    def test_a_repo_scoped_author_never_merges_elsewhere(self):
        self._api("dsh")
        self.assertIsNone(self.m.maybe_merge("o/other", 7))
        self.assertEqual([], self.merged, "the grant is for o/r only")

    def test_the_global_list_keeps_working_everywhere(self):
        self._api("cchifor")
        self.m.maybe_merge("o/other", 7)
        self.assertEqual(["/repos/o/other/pulls/7/merge"], self.merged)


class OwnerApprovalMergeTest(unittest.TestCase):
    """Owner consent is an additional current-head gate, never a persona/CI override."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, automerge=True, merge_personas=["test", "peer"],
                      merge_authors=["someone"], owner_approvers=["chifor"])
        self.head = "f" * 40
        self.pr = {"state": "open", "draft": False, "mergeable": True,
                   "user": {"login": "someone"}, "labels": [{"name": "owner-approval"}],
                   "head": {"sha": self.head}}
        self.reviews = [dict(self._approval("reviewer-" + p), id=i,
                             body=f"<!-- review-bot:v1 persona={p} head={self.head} verdict=clean -->")
                        for i, p in enumerate(("test", "peer"), 1)]
        self.posts = []
        self.ci = "success"
        self.page_size = 50
        self.pages_read = []
        self.m.api = self._api

    def _approval(self, login="chifor", **overrides):
        return dict({"id": 3, "user": {"login": login}, "state": "APPROVED",
                     "commit_id": self.head, "dismissed": False, "stale": False}, **overrides)

    def _api(self, path, method="GET", body=None, raw=False, *, with_headers=False):
        if path == "/settings/api":
            return {"max_response_items": self.page_size}
        if method == "POST":
            self.posts.append((path, body))
            return {}
        if path == "/repos/o/r/pulls/7":
            return self.pr
        if path.startswith("/repos/o/r/pulls/7/reviews?"):
            page = int(path.rsplit("page=", 1)[1])
            self.pages_read.append(page)
            return _review_page(path, self.reviews, self.page_size)
        if path == f"/repos/o/r/commits/{self.head}/status":
            return {"state": self.ci}
        self.fail(f"unexpected call: {method} {path}")

    def _held_for_owner(self):
        with mock.patch.object(self.m, "log") as log:
            self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)
        log.assert_called_once_with(f"merge o/r#7 held at {self.head[:9]}: owner approval")

    def _merged(self):
        self.m.maybe_merge("o/r", 7)
        self.assertEqual([("/repos/o/r/pulls/7/merge",
                           {"Do": "merge", "head_commit_id": self.head})], self.posts)

    def test_label_without_owner_review_holds_and_logs_once_per_sweep(self):
        self._held_for_owner()
        self._held_for_owner()

    def test_owner_approval_at_current_head_merges(self):
        self.reviews.append(self._approval())
        self._merged()

    def _hidden_draft_on_first_page(self, first, second):
        # Gitea pages raw rows, then omits another user's private draft.
        self.reviews.append(self._approval(id=3, state=first))
        self.reviews.extend({"id": i, "state": "COMMENT"} for i in range(4, 50))
        self.reviews.append({"id": 50, "state": "PENDING"})
        self.reviews.append(self._approval(id=51, state=second))

    def test_owner_objection_after_49_visible_reviews_holds(self):
        self._hidden_draft_on_first_page("APPROVED", "REQUEST_CHANGES")
        self._held_for_owner()
        self.assertEqual([1, 2, 3], self.pages_read)

    def test_lowered_cap_reads_through_hidden_page_to_owner_objection(self):
        # Warm the same process at 50. Reusing that cap would make page 2 look terminal.
        self.assertEqual(self.reviews, list(self.m.iter_reviews("o/r", 7)))
        self.pages_read.clear()
        self.page_size = 2
        self.m.CFG["merge_personas"] = ["test"]
        self.reviews = [self.reviews[0], self._approval(id=2),
                        {"id": 3, "state": "PENDING"}, {"id": 4, "state": "PENDING"},
                        self._approval(id=5, state="REQUEST_CHANGES")]
        self._held_for_owner()
        self.assertEqual([1, 2, 3, 4], self.pages_read)

    def test_trailing_draft_completes_history_on_second_page(self):
        self.reviews.append(self._approval())
        self.reviews.extend({"id": i, "state": "COMMENT"} for i in range(4, 51))
        self.reviews.append({"id": 51, "state": "PENDING"})
        self._merged()
        self.assertEqual([1, 2] * 2, self.pages_read)

    def test_owner_approval_after_49_visible_reviews_merges(self):
        self._hidden_draft_on_first_page("REQUEST_CHANGES", "APPROVED")
        self._merged()
        self.assertEqual([1, 2, 3] * 2, self.pages_read)

    def test_capped_pages_include_the_last_persona_verdict(self):
        self.pr["labels"] = []
        self.page_size = 2
        self.reviews.extend({"id": i, "state": "COMMENT"} for i in range(3, 6))
        self.reviews.append(dict(self.reviews[0], id=6,
                                 body=self.reviews[0]["body"].replace("clean", "findings")))
        self.assertEqual("verdicts", self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)
        self.assertEqual([1, 2, 3, 4], self.pages_read)

    def test_marker_after_ten_full_pages_is_found(self):
        self.reviews = [{"id": i} for i in range(1, 501)] + [dict(self.reviews[0], id=501)]
        self.assertEqual(501, self.m.existing_marker("o/r", 7, self.head))

    def test_page_budget_holds_even_with_approval_and_clean_verdicts(self):
        self.m.REVIEW_PAGES_MAX = 2
        self.page_size = 3
        self.reviews.extend([self._approval(id=3), {"id": 4, "state": "COMMENT"}])
        for labels in ([{"name": "owner-approval"}], []):
            with self.subTest(labels=labels), mock.patch.object(self.m, "log") as log:
                self.pr["labels"] = labels
                self.pages_read.clear()
                self.assertEqual("review history", self.m.maybe_merge("o/r", 7))
                self.assertEqual([], self.posts)
                self.assertEqual([1, 2], self.pages_read)
                self.assertIn("review listing exceeds 2 pages", log.call_args.args[0])

    def test_settings_outage_cannot_reuse_a_previous_cap(self):
        self.assertEqual(50, self.m.review_page_size())
        with mock.patch.object(self.m, "api", side_effect=[
                self.pr, {"state": "success"}, OSError("offline")]) as api, \
                mock.patch.object(self.m, "log") as log:
            self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.assertEqual(mock.call("/settings/api"), api.call_args)
        log.assert_called_once_with("merge check o/r#7 failed: cannot read Gitea API settings: offline")

    def test_invalid_settings_or_inconsistent_page_bounds_hold_the_merge(self):
        self.pr["labels"] = []
        first = (self.reviews, {"X-Total-Count": "2"})
        denied = urllib.error.HTTPError("u", 403, "forbidden", {}, None)
        for responses in ([{}], [denied], [{"max_response_items": 2}, (self.reviews, {})],
                          [{"max_response_items": 2}, first, ([{"id": 3}], {"X-Total-Count": "2"})]):
            with self.subTest(responses=responses), mock.patch.object(
                    self.m, "api", side_effect=[self.pr, {"state": "success"}, *responses]):
                self.assertEqual("review history", self.m.maybe_merge("o/r", 7))

    def test_malformed_page_cannot_complete_a_clean_history(self):
        self.pr["labels"] = []
        with mock.patch.object(self.m, "api", side_effect=[
                self.pr, {"state": "success"}, {"max_response_items": 50},
                (self.reviews, {"X-Total-Count": "2"}), ({}, {"X-Total-Count": "2"})]) as api, \
                mock.patch.object(self.m, "log") as log:
            self.assertEqual("review history", self.m.maybe_merge("o/r", 7))
        self.assertEqual(5, api.call_count)
        log.assert_called_once_with(
            "merge o/r#7 held: review history: review listing page 2 is not a list (got dict)")

    def test_incomplete_approval_lookup_after_405_never_posts_or_retries(self):
        self.pr["labels"] = []
        self.reviews[0]["state"] = "COMMENT"
        self.page_size = 2
        self.m.REVIEW_PAGES_MAX = 2
        short = urllib.error.HTTPError("merge", 405, "x", {}, io.BytesIO(b"needs approvals"))
        self.addCleanup(short.close)

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            result = self._api(path, method, body, raw, with_headers=with_headers)
            if method == "POST" and len(self.posts) == 1:
                # The second lookup now needs a third request at the same cap.
                self.reviews.append({"id": 3})
                raise short
            return result

        self.m.api = api
        self.assertEqual("review history", self.m.maybe_merge("o/r", 7))
        self.assertEqual([1, 2, 1, 2], self.pages_read)
        self.assertEqual(["/repos/o/r/pulls/7/merge"], [path for path, _ in self.posts])

    def test_old_dismissed_stale_or_non_approval_reviews_hold(self):
        for change in ({"commit_id": "a" * 40}, {"commit_id": None}, {"dismissed": True},
                       {"stale": True}, {"state": "COMMENT"}, {"state": "REQUEST_CHANGES"}):
            with self.subTest(change=change):
                self.reviews = self.reviews[:2] + [self._approval(**change)]
                self._held_for_owner()

    def test_persona_or_author_cannot_be_an_owner_approver_even_if_configured(self):
        for login in ("reviewer-test", "reviewer-peer", "reviewer-claude", "someone"):
            for scoped in (False, True):
                with self.subTest(login=login, scoped=scoped):
                    self.m.CFG["owner_approvers"] = [] if scoped else [login.upper()]
                    self.m.CFG["owner_approvers_by_repo"] = {"o/r": [login.upper()]} if scoped else {}
                    self.reviews = self.reviews[:2] + [self._approval(login.upper())]
                    self._held_for_owner()

    def test_no_automerge_wins_even_with_owner_approval(self):
        self.pr["labels"].append({"name": "NO-AUTOMERGE"})
        self.reviews.append(self._approval())
        self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)

    def test_unlabelled_pr_still_merges_without_owner_review(self):
        self.pr["labels"] = []
        self._merged()

    def test_empty_or_absent_approver_config_fails_closed(self):
        self.reviews.append(self._approval())
        self.m.CFG["owner_approvers"] = []
        self.m.CFG["owner_approvers_by_repo"] = {}
        self._held_for_owner()
        del self.m.CFG["owner_approvers"]
        del self.m.CFG["owner_approvers_by_repo"]
        self._held_for_owner()

    def test_repo_scoped_owner_does_not_grant_approval_elsewhere(self):
        self.m.CFG["owner_approvers"] = []
        self.m.CFG["owner_approvers_by_repo"] = {"o/other": ["chifor"]}
        self.reviews.append(self._approval())
        self._held_for_owner()

    def test_repo_scoped_owner_adds_to_global_approvers(self):
        self.m.CFG["owner_approvers"] = ["global-owner"]
        self.m.CFG["owner_approvers_by_repo"] = {"o/r": ["chifor"]}
        for login in ("chifor", "global-owner"):
            with self.subTest(login=login):
                self.posts.clear()
                self.reviews = self.reviews[:2] + [self._approval(login)]
                self._merged()

    def test_configured_label_and_logins_match_case_insensitively(self):
        self.m.CFG["owner_approval_label"] = "Architecture-Approval"
        self.pr["labels"] = [{"name": "ARCHITECTURE-APPROVAL"}]
        self._held_for_owner()
        self.m.CFG["owner_approvers"] = ["CHIFOR"]
        self.reviews.append(self._approval("Chifor"))
        self._merged()

    def test_a_later_request_for_changes_withdraws_the_owner_approval(self):
        # Gitea leaves the earlier APPROVED undismissed and non-stale, clearing only `official`.
        self.reviews.extend([dict(self._approval(), id=10), dict(self._approval(state="REQUEST_CHANGES"), id=11)])
        self._held_for_owner()

    def test_an_approval_after_a_request_for_changes_merges(self):
        self.reviews.extend([dict(self._approval(state="REQUEST_CHANGES"), id=10), dict(self._approval(), id=11)])
        self._merged()

    def test_an_objection_by_another_approver_holds(self):
        self.m.CFG["owner_approvers"] = ["global-owner"]
        self.m.CFG["owner_approvers_by_repo"] = {"o/r": ["chifor"]}
        self.reviews.extend([dict(self._approval(), id=10),
                             dict(self._approval("global-owner", state="REQUEST_CHANGES", commit_id="a" * 40), id=11)])
        self._held_for_owner()

    def test_any_qualifying_owner_review_is_enough(self):
        self.reviews.extend([self._approval("stranger", id=3), self._approval(stale=True, id=4),
                             self._approval(id=5), self._approval(state="COMMENT", id=6)])
        self._merged()

    def test_waiting_for_owner_is_not_a_verdict_block_even_with_findings_or_missing_reviews(self):
        for verdict in ("findings", None):
            with self.subTest(verdict=verdict):
                self.reviews = self.reviews[:1]
                if verdict:
                    self.reviews[0]["body"] = self.reviews[0]["body"].replace("clean", verdict)
                else:
                    self.reviews = []
                self._held_for_owner()

    def test_owner_approval_does_not_override_other_merge_gates(self):
        self.reviews.append(self._approval())
        for change in ({"state": "closed"}, {"draft": True}, {"mergeable": False},
                       {"user": {"login": "stranger"}}):
            with self.subTest(change=change), mock.patch.dict(self.pr, change):
                self.assertIsNone(self.m.maybe_merge("o/r", 7))
                self.assertEqual([], self.posts)
        self.ci = "failure"
        self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)
        self.ci = "success"
        self.reviews[0]["body"] = self.reviews[0]["body"].replace("clean", "findings")
        self.assertEqual("verdicts", self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)
        self.reviews.pop(0)
        self.assertEqual("no-review", self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)

    def test_chunk_path_requires_owner_approval_and_preserves_merge_guard(self):
        self.m.CFG["chunk_review_repos"] = ["o/r"]
        guard_ok = True

        def chunk_call(name, repo, pr, head):
            self.assertEqual(("o/r", 7, self.head), (repo, pr, head))
            if name == "verdicts":
                return {"test": "clean", "peer": "clean"}
            self.assertEqual("merge_guard", name)
            return guard_ok

        with mock.patch.object(self.m, "chunk_call", side_effect=chunk_call) as chunk:
            self._held_for_owner()
            self.reviews.append(self._approval())
            guard_ok = False
            self.assertIsNone(self.m.maybe_merge("o/r", 7))
            self.assertEqual([], self.posts)
            guard_ok = True
            self._merged()
            self.assertEqual(mock.call("merge_guard", "o/r", 7, self.head), chunk.call_args)

    def test_chunk_history_overflow_at_verdict_or_final_guard_holds(self):
        self.m.CFG["chunk_review_repos"] = ["o/r"]
        self.reviews.append(self._approval())
        clean = {"test": "clean", "peer": "clean"}
        overflow = self.m.ReviewPaginationError("review listing exceeds bound")
        for stage, results in (("verdicts", [overflow]), ("merge_guard", [clean, overflow])):
            with self.subTest(stage=stage), \
                    mock.patch.object(self.m, "chunk_call", side_effect=results) as chunk:
                self.assertEqual("review history", self.m.maybe_merge("o/r", 7))
                self.assertEqual(stage, chunk.call_args.args[0])
                self.assertEqual([], self.posts)

    def test_role_defaults_and_rendered_config_carry_owner_approval_settings(self):
        import jinja2

        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        defaults = AllowlistDefaultsTest._strict_yaml(
            (role / "defaults" / "main.yml").read_text(encoding="utf-8"))
        expected = {"owner_approval_label": "owner-approval", "owner_approvers": [],
                    "owner_approvers_by_repo": {"cchifor/workbricks": ["chifor"], "cchifor/ailab": ["chifor"]}}
        for key, value in expected.items():
            self.assertEqual(value, defaults["pr_reviewer_" + key])
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["to_json"] = json.dumps
        template = env.from_string((role / "templates" / "config.json.j2").read_text(encoding="utf-8"))
        for values in (expected, {"owner_approval_label": "architecture", "owner_approvers": ["owner"],
                                  "owner_approvers_by_repo": {"o/r": ["other-owner"]}}):
            with self.subTest(values=values):
                config = json.loads(template.render(dict(defaults, **{
                    "pr_reviewer_" + k: v for k, v in values.items()})))
                for key, value in values.items():
                    self.assertEqual(value, config[key])


class OwnerApprovalCarryOverTest(unittest.TestCase):
    """Workbricks owner, 2026-11-10: "Your Approve survives a conflict-free main merge that both
    bots re-approved." An owner's approval at commit A counts at head H only when every commit since A,
    following first parents, is a two-parent merge of a commit already on main whose tree is exactly
    the automatic merge of its parents. Real git repositories, a real fetch (from a local bare repo
    standing in for Gitea, with the refs Gitea serves: refs/heads/main and refs/pull/7/head)."""

    GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def setUp(self):
        # Many tests above replace subprocess.run process-wide without restoring it; this class
        # needs the real one, for its fixtures and for the code under test.
        patcher = mock.patch.object(subprocess, "run", _SUBPROCESS_RUN_AT_IMPORT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = pathlib.Path(self.tmp.name)
        (d / "bot").mkdir()
        self.m = load(str(d / "bot"), automerge=True, merge_personas=["test", "peer"],
                      merge_authors=["someone"], owner_approvers=["chifor"],
                      owner_approval_survives_main_merges_by_repo={"o/r": True},
                      owner_approval_git_cache=str(d / "cache"))
        self.server = d / "server.git"
        self.work = d / "work"
        self.m._owner_carry_remote = lambda repo: str(self.server)
        self.logs = []
        self.m.log = lambda *a: self.logs.append(" ".join(str(x) for x in a))
        self.git("init", "--quiet", "--bare", str(self.server), cwd=d)
        self.git("init", "--quiet", "-b", "main", str(self.work), cwd=d)
        self.commit(**{"a.txt": "a1\n", "b.txt": "b1\n", "c.txt": "c1\n"})
        self.git("checkout", "--quiet", "-b", "feature")
        self.approved = self.commit(**{"a.txt": "a2 (the PR's change)\n"})
        self.git("checkout", "--quiet", "main")
        self.commit(**{"b.txt": "b2 (main moved)\n"})
        self.git("checkout", "--quiet", "feature")

    def git(self, *args, cwd=None):
        env = dict(os.environ, **self.GIT_ENV)
        r = subprocess.run(["git", *args], cwd=cwd or self.work, env=env, capture_output=True,
                           text=True)
        if r.returncode:
            raise AssertionError(f"fixture git {args} failed: {r.stderr}")
        return r.stdout.strip()

    def commit(self, **files):
        for name, text in files.items():
            (self.work / name).write_text(text, encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "change " + ",".join(sorted(files)))
        return self.git("rev-parse", "HEAD")

    def merge(self, *refs):
        self.git("merge", "--quiet", "--no-ff", "--no-edit", *refs)
        return self.git("rev-parse", "HEAD")

    def publish(self, head=None):
        """Push main and set the PR ref the way Gitea serves it."""
        head = head or self.git("rev-parse", "HEAD")
        self.git("push", "--quiet", "--force", str(self.server), "main:refs/heads/main",
                 f"{head}:refs/pull/7/head")
        return head

    def carries(self, head, approved=None, base="main"):
        return self.m.owner_approval_carries("o/r", 7, approved or self.approved, head, base,
                                             "chifor")

    def assert_refused(self, head, reason, approved=None):
        self.assertFalse(self.carries(head, approved))
        self.assertEqual(1, len(self.logs), self.logs)
        self.assertIn("no carry-over", self.logs[0])
        self.assertIn(reason, self.logs[0])

    # ---- positive ----

    def test_an_approval_carries_over_one_clean_merge_of_main(self):
        head = self.publish(self.merge("main"))
        self.assertTrue(self.carries(head))
        self.assertEqual([f"owner approval o/r#7: chifor's approval at {self.approved[:9]} carried "
                          f"to {head[:9]} over clean merges of main: {head[:9]}"], self.logs)

    def test_an_approval_carries_over_two_clean_merges_of_main(self):
        first = self.merge("main")
        self.git("checkout", "--quiet", "main")
        self.commit(**{"c.txt": "c2 (main moved again)\n"})
        self.git("checkout", "--quiet", "feature")
        head = self.publish(self.merge("main"))
        self.assertTrue(self.carries(head))
        self.assertIn(f"over clean merges of main: {head[:9]}, {first[:9]}", self.logs[0])
        # The cache is reused on the next sweep: a second check fetches incrementally.
        self.logs.clear()
        self.assertTrue(self.carries(head))

    def test_a_merge_of_an_older_main_commit_carries_over(self):
        # Merging a commit that is on main but no longer its tip is still a merge of main.
        head = self.publish(self.merge("main"))
        self.git("checkout", "--quiet", "main")
        self.commit(**{"c.txt": "c3\n"})
        self.publish(head)
        self.assertTrue(self.carries(head))

    # ---- negatives: the approval does not carry over ----

    def test_a_hand_resolved_conflict_does_not_carry_over(self):
        self.git("checkout", "--quiet", "main")
        self.commit(**{"a.txt": "a-main (conflicts with the PR)\n"})
        self.git("checkout", "--quiet", "feature")
        r = subprocess.run(["git", "merge", "--no-edit", "main"], cwd=self.work,
                           env=dict(os.environ, **self.GIT_ENV), capture_output=True, text=True)
        self.assertEqual(1, r.returncode, r.stderr)
        (self.work / "a.txt").write_text("resolved by hand\n", encoding="utf-8")
        self.git("add", "a.txt")
        self.git("commit", "--quiet", "--no-edit")
        head = self.publish()
        self.assert_refused(head, f"{head[:9]} is not a conflict-free merge")

    def test_an_edit_folded_into_a_clean_merge_does_not_carry_over(self):
        self.git("merge", "--quiet", "--no-ff", "--no-commit", "main")
        (self.work / "c.txt").write_text("an extra edit hidden in the merge\n", encoding="utf-8")
        self.git("add", "c.txt")
        self.git("commit", "--quiet", "--no-edit")
        head = self.publish()
        self.assert_refused(head, f"{head[:9]} differs from the automatic merge of its parents")

    def test_a_merge_plus_an_extra_commit_does_not_carry_over(self):
        self.merge("main")
        head = self.publish(self.commit(**{"c.txt": "an extra commit\n"}))
        self.assert_refused(head, f"{head[:9]} is not a merge")

    def test_an_extra_commit_under_a_clean_merge_does_not_carry_over(self):
        extra = self.commit(**{"c.txt": "an extra commit, then a merge on top\n"})
        head = self.publish(self.merge("main"))
        self.assert_refused(head, f"{extra[:9]} is not a merge")

    def test_a_merge_whose_second_parent_is_not_on_main_does_not_carry_over(self):
        self.git("checkout", "--quiet", "-b", "side", "main~1")
        side = self.commit(**{"d.txt": "a branch that never reached main\n"})
        self.git("checkout", "--quiet", "feature")
        head = self.publish(self.merge("side"))
        self.assert_refused(head, f"merges {side[:9]}, which is not on the base branch")

    def test_an_approval_reached_only_through_a_second_parent_does_not_carry_over(self):
        # A is an ancestor of H, but H is main merging the PR: first parent main, second parent
        # the PR. The parent order is part of the rule.
        self.git("checkout", "--quiet", "-b", "reverse", "main")
        head = self.publish(self.merge("feature"))
        self.assert_refused(head, f"merges {self.approved[:9]}, which is not on the base branch")

    def test_an_octopus_merge_does_not_carry_over(self):
        self.git("checkout", "--quiet", "-b", "side", "main~1")
        self.commit(**{"d.txt": "d\n"})
        self.git("checkout", "--quiet", "main")
        self.merge("side")
        self.commit(**{"e.txt": "e\n"})
        self.git("checkout", "--quiet", "feature")
        # Both merged heads are on main (b2 and side, the parents of main's merge) and neither
        # reaches the other, so git keeps all three parents; the merge is clean.
        head = self.publish(self.merge("main~1^1", "main~1^2"))
        self.assertEqual(3, len(self.git("log", "-1", "--format=%P", head).split()))
        self.assert_refused(head, f"{head[:9]} is an octopus merge")

    def test_an_approved_commit_that_is_not_an_ancestor_does_not_carry_over(self):
        # Twice: once with A absent from the cache (only what the head and main reach is
        # fetched), once with A still in it from an earlier sweep.
        for warm in (False, True):
            with self.subTest(warm_cache=warm):
                self.git("checkout", "--quiet", "-B", "feature", self.approved)
                if warm:
                    self.assertTrue(self.carries(self.publish(self.merge("main"))))
                    self.git("reset", "--quiet", "--hard", self.approved)
                self.git("rebase", "--quiet", "main")
                head = self.publish()
                self.logs.clear()
                self.assert_refused(head, "the approved commit is not an ancestor of the head")
                self.assertTrue(pathlib.Path(self.m._owner_carry_cache("o/r")).is_dir())

    def test_too_many_merges_do_not_carry_over(self):
        self.m.OWNER_CARRY_MAX_MERGES = 2
        for i in range(3):
            self.git("checkout", "--quiet", "main")
            self.commit(**{"b.txt": f"b-{i}\n"})
            self.git("checkout", "--quiet", "feature")
            head = self.merge("main")
        self.publish(head)
        self.assert_refused(head, "more than 2 commits since the approval")

    def test_a_pr_ref_serving_another_head_does_not_carry_over(self):
        head = self.merge("main")
        self.publish(self.approved)  # Gitea's refs/pull/7/head lags the API's head
        self.assert_refused(head, f"is not {head[:9]}")

    def test_a_git_error_does_not_carry_over_and_discards_the_cache(self):
        head = self.publish(self.merge("main"))
        self.assertTrue(self.carries(head))
        cache = pathlib.Path(self.m._owner_carry_cache("o/r"))
        self.assertTrue(cache.is_dir())
        self.logs.clear()
        self.m._owner_carry_remote = lambda repo: str(self.server) + "-missing"
        self.assert_refused(head, "RuntimeError: git fetch exit")
        self.assertFalse(cache.exists())

    def test_git_missing_or_hanging_does_not_carry_over(self):
        head = self.publish(self.merge("main"))
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 300)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(self.m.subprocess, "run", side_effect=error):
                self.logs.clear()
                self.assert_refused(head, type(error).__name__)

    def test_unknown_or_malformed_inputs_do_not_carry_over(self):
        head = self.publish(self.merge("main"))
        for approved, base in (("0" * 40, "main"), ("A" * 40, "main"), (None, "main"),
                               (self.approved, "../main"), (self.approved, "-main"),
                               (self.approved, ""), (self.approved, "nope")):
            with self.subTest(approved=approved, base=base):
                self.logs.clear()
                self.assertFalse(self.m.owner_approval_carries("o/r", 7, approved, head, base))
                self.assertEqual(1, len(self.logs))
                self.assertIn("no carry-over", self.logs[0])

    # ---- through owner_approval_ok and maybe_merge ----

    def _merge_gate(self, head, reviews, api_error=None, base="main", timeline=(),
                    timeline_error=None):
        pr = {"state": "open", "draft": False, "mergeable": True, "user": {"login": "someone"},
              "labels": [{"name": "owner-approval"}], "head": {"sha": head}}
        if base:
            pr["base"] = {"ref": base}
        personas = [{"id": i, "user": {"login": "reviewer-" + p}, "state": "APPROVED",
                     "commit_id": head, "dismissed": False, "stale": False,
                     "body": f"<!-- review-bot:v1 persona={p} head={head} verdict=clean -->"}
                    for i, p in enumerate(("test", "peer"), 1)]
        posts = []

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            if method == "POST":
                posts.append((path, body))
                return {}
            if path == "/repos/o/r/pulls/7":
                return pr
            if path.startswith("/repos/o/r/pulls/7/reviews?"):
                if api_error:
                    raise api_error
                return _review_page(path, personas + reviews)
            if path == f"/repos/o/r/commits/{head}/status":
                return {"state": "success"}
            if path.startswith("/repos/o/r/issues/7/timeline?"):
                self.timeline_reads += 1
                if timeline_error:
                    raise timeline_error
                # Gitea filters after paging: pages come back short with more to follow.
                page = int(path.rsplit("page=", 1)[1])
                return list(timeline[(page - 1) * 3:page * 3]) or None
            unexpected.append(path)
            raise AssertionError(f"unexpected call: {method} {path}")

        unexpected = []
        self.timeline_reads = 0
        self.m.api = api
        self.m.maybe_merge("o/r", 7)
        self.assertEqual([], unexpected)
        return posts

    def _dismissal(self, review_id, body=None):
        return {"type": "dismiss_review", "review_id": review_id, "user": {"login": "someone"},
                "body": self.m.GITEA_AUTO_DISMISS_TEXT if body is None else body}

    def _owner(self, commit, state="APPROVED", **kw):
        return dict({"id": 100 + len(commit or ""), "user": {"login": "chifor"}, "state": state,
                     "commit_id": commit, "dismissed": False, "stale": True}, **kw)

    def test_maybe_merge_merges_on_a_carried_approval(self):
        head = self.publish(self.merge("main"))
        posts = self._merge_gate(head, [self._owner(self.approved)])
        self.assertEqual([("/repos/o/r/pulls/7/merge", {"Do": "merge", "head_commit_id": head})],
                         posts)

    def test_maybe_merge_holds_when_the_config_is_off(self):
        head = self.publish(self.merge("main"))
        for config in ({}, {"o/r": False}, {"o/r": "true"}, {"o/other": True}, None):
            with self.subTest(config=config), \
                    mock.patch.object(self.m.subprocess, "run") as run:
                self.m.CFG["owner_approval_survives_main_merges_by_repo"] = config
                self.logs.clear()
                self.assertEqual([], self._merge_gate(head, [self._owner(self.approved)]))
                run.assert_not_called()
                self.assertEqual([f"merge o/r#7 held at {head[:9]}: owner approval"], self.logs)

    def test_maybe_merge_holds_on_an_owner_objection_since_the_approval(self):
        head = self.publish(self.merge("main"))
        reviews = [self._owner(self.approved),
                   self._owner(head, state="REQUEST_CHANGES", id=200, stale=False)]
        self.assertEqual([], self._merge_gate(head, reviews))

    def test_an_approval_gitea_dismissed_on_the_push_carries_over(self):
        # cchifor/workbricks dismisses stale approvals on every push: the merge of main that the
        # rule is about is exactly such a push.
        head = self.publish(self.merge("main"))
        owner = self._owner(self.approved, dismissed=True, id=300)
        timeline = ([{"type": "comment", "body": "x"}] * 4
                    + [self._dismissal(299), self._dismissal(300)])
        self.assertEqual([("/repos/o/r/pulls/7/merge", {"Do": "merge", "head_commit_id": head})],
                         self._merge_gate(head, [owner], timeline=timeline))
        # Short pages (3 entries, not 50) did not end the read: the dismissal was on page 2.
        self.assertEqual(3, self.timeline_reads)

    def test_an_approval_dismissed_by_a_person_does_not_carry_over(self):
        head = self.publish(self.merge("main"))
        owner = self._owner(self.approved, dismissed=True, id=300)
        for timeline in ([], [self._dismissal(300, "withdrawn: I want to look again")],
                         [self._dismissal(299)], [dict(self._dismissal(300), type="comment")]):
            with self.subTest(timeline=timeline):
                self.logs.clear()
                self.assertEqual([], self._merge_gate(head, [owner], timeline=timeline))
                # One line tells a withdrawal from a Gitea that reworded its dismissal text.
                self.assertIn(f"owner approval o/r#7: chifor's APPROVED review 300 at "
                              f"{self.approved[:9]} was dismissed, not by Gitea's push rule",
                              "\n".join(self.logs))

    def test_a_later_approval_dismissed_by_a_person_withdraws_an_earlier_carried_one(self):
        # reviewer-claude/reviewer-codex on ailab#1699: the owner approves at A, a clean merge of
        # main dismisses it automatically, the owner approves at B, then withdraws that approval
        # by dismissing it by hand. The withdrawal is the owner's latest position: the approval at
        # A must not come back and carry to the head.
        head = self.publish(self.merge("main"))
        earlier = self._owner(self.approved, dismissed=True, id=300)
        later = self._owner(head, dismissed=True, stale=False, id=301)
        for withdrawal in ([self._dismissal(301, "withdrawn: I want to look again")], []):
            with self.subTest(withdrawal=withdrawal):
                self.logs.clear()
                self.assertEqual([], self._merge_gate(head, [earlier, later],
                                                      timeline=[self._dismissal(300)] + withdrawal))
                self.assertFalse(any("carried" in line for line in self.logs), self.logs)

    def test_a_later_objection_dismissed_by_a_person_does_not_revive_an_earlier_approval(self):
        # Same shape with a REQUEST_CHANGES in place of the second approval: dismissing the
        # objection lifts it, but the owner has not approved since, so A does not carry.
        head = self.publish(self.merge("main"))
        earlier = self._owner(self.approved, dismissed=True, id=300)
        objection = self._owner(head, state="REQUEST_CHANGES", dismissed=True, stale=False, id=301)
        self.assertEqual([], self._merge_gate(head, [earlier, objection],
                                              timeline=[self._dismissal(300),
                                                        self._dismissal(301, "fine")]))
        self.assertFalse(any("carried" in line for line in self.logs), self.logs)

    def test_a_later_approval_gitea_dismissed_carries_from_its_own_commit(self):
        # The fix must not stop the rule itself: approve at A, merge (auto-dismissed), approve at
        # B, merge again (auto-dismissed): B, the latest position, carries to the head.
        first = self.merge("main")
        self.git("checkout", "--quiet", "main")
        self.commit(**{"c.txt": "c2 (main moved again)\n"})
        self.git("checkout", "--quiet", "feature")
        head = self.publish(self.merge("main"))
        earlier = self._owner(self.approved, dismissed=True, id=300)
        later = self._owner(first, dismissed=True, id=301)
        self.assertEqual([("/repos/o/r/pulls/7/merge", {"Do": "merge", "head_commit_id": head})],
                         self._merge_gate(head, [earlier, later],
                                          timeline=[self._dismissal(300), self._dismissal(301)]))
        self.assertIn(f"chifor's approval at {first[:9]} carried to {head[:9]}",
                      "\n".join(self.logs))

    def test_a_dismissed_approval_is_ignored_when_the_config_is_off(self):
        head = self.publish(self.merge("main"))
        self.m.CFG["owner_approval_survives_main_merges_by_repo"] = {}
        owner = self._owner(self.approved, dismissed=True, id=300)
        self.assertEqual([], self._merge_gate(head, [owner], timeline=[self._dismissal(300)]))
        self.assertEqual(0, self.timeline_reads)

    def test_a_dismissed_approval_at_the_head_does_not_count(self):
        head = self.publish(self.merge("main"))
        owner = self._owner(head, dismissed=True, stale=False, id=300)
        self.assertEqual([], self._merge_gate(head, [owner], timeline=[self._dismissal(300)]))

    # The reviewer bots' tokens carry write:repository only, and Gitea serves /issues/<n>/timeline
    # under read:issue: both bots logged this 403 on every sweep once the rule shipped (ailab#1699),
    # and the failed merge check held cchifor/workbricks#219 although the owner had approved its
    # head directly.
    TIMELINE_403 = (b'{"message":"token does not have at least one of required scope(s), '
                    b'required=[read:issue], token scope=write:repository","url":"x"}')

    def _timeline_403(self):
        return urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(self.TIMELINE_403))

    def test_an_owner_approval_at_the_head_merges_without_reading_the_timeline(self):
        # The owner's older approval was auto-dismissed by a merge of main and the owner approved
        # the head again: the gate is met by that direct approval, so the timeline is not read and
        # its 403 cannot hold the PR.
        head = self.publish(self.merge("main"))
        earlier = self._owner(self.approved, dismissed=True, id=300)
        direct = self._owner(head, stale=False, id=301)
        self.assertEqual([("/repos/o/r/pulls/7/merge", {"Do": "merge", "head_commit_id": head})],
                         self._merge_gate(head, [earlier, direct],
                                          timeline_error=self._timeline_403()))
        self.assertEqual(0, self.timeline_reads)
        self.assertFalse(any("merge check" in line for line in self.logs), self.logs)

    def test_a_carried_approval_holds_on_a_timeline_403_without_failing_the_merge_check(self):
        # The approval exists only at an earlier commit, Gitea dismissed it on the merge of main,
        # and the timeline that would prove so cannot be read: the dismissal counts as a
        # withdrawal, the PR holds for a fresh Approve, and one line names the scope problem.
        head = self.publish(self.merge("main"))
        owner = self._owner(self.approved, dismissed=True, id=300)
        self.assertEqual([], self._merge_gate(head, [owner], timeline_error=self._timeline_403()))
        self.assertEqual(1, self.timeline_reads)
        self.assertFalse(any("merge check" in line for line in self.logs), self.logs)
        self.assertFalse(any("carried" in line for line in self.logs), self.logs)
        timeline = [line for line in self.logs if "timeline" in line]
        self.assertEqual(1, len(timeline), self.logs)
        self.assertIn("owner approval o/r#7:", timeline[0])
        self.assertIn("403", timeline[0])
        self.assertIn("read:issue", timeline[0])
        self.assertIn(f"merge o/r#7 held at {head[:9]}: owner approval", self.logs)

    def test_a_timeline_read_error_holds_without_failing_the_merge_check(self):
        head = self.publish(self.merge("main"))
        owner = self._owner(self.approved, dismissed=True, id=300)
        for error in (urllib.error.HTTPError("u", 500, "boom", {}, None),
                      urllib.error.URLError("connection refused"), ValueError("bad json")):
            with self.subTest(error=error):
                self.logs.clear()
                self.assertEqual([], self._merge_gate(head, [owner], timeline_error=error))
                self.assertFalse(any("merge check" in line for line in self.logs), self.logs)
                self.assertEqual(1, sum("timeline" in line for line in self.logs), self.logs)
                self.assertIn(f"merge o/r#7 held at {head[:9]}: owner approval", self.logs)

    def test_maybe_merge_still_needs_both_personas_clean_at_the_head(self):
        head = self.publish(self.merge("main"))
        pr_reviews = [self._owner(self.approved)]
        original = self.m.persona_verdicts
        self.m.persona_verdicts = lambda repo, pr, sha: {"test": "clean", "peer": "findings"}
        try:
            self.assertEqual([], self._merge_gate(head, pr_reviews))
        finally:
            self.m.persona_verdicts = original

    def test_maybe_merge_holds_on_an_api_error(self):
        head = self.publish(self.merge("main"))
        error = urllib.error.HTTPError("u", 502, "bad gateway", {}, None)
        self.assertEqual([], self._merge_gate(head, [self._owner(self.approved)], api_error=error))
        self.assertTrue(any("merge check o/r#7 failed: review listing page 1 failed: HTTP Error 502" in line
                            for line in self.logs))

    def test_maybe_merge_holds_without_a_base_ref(self):
        head = self.publish(self.merge("main"))
        with mock.patch.object(self.m.subprocess, "run") as run:
            self.assertEqual([], self._merge_gate(head, [self._owner(self.approved)], base=None))
        run.assert_not_called()

    def test_role_enables_the_rule_for_workbricks_only_and_renders_an_override(self):
        # Opt-in per repo: workbricks only, since #1754 gave the reviewer tokens read:issue (the
        # carry-over reads the PR timeline). The scope alone opts no repo in, so a deploy must not
        # enable the rule for any other repo, and an override must still be able to turn it off.
        import jinja2

        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        defaults = AllowlistDefaultsTest._strict_yaml(
            (role / "defaults" / "main.yml").read_text(encoding="utf-8"))
        key = "owner_approval_survives_main_merges_by_repo"
        self.assertEqual({"cchifor/workbricks": True}, defaults["pr_reviewer_" + key])
        source = (role / "templates" / "config.json.j2").read_text(encoding="utf-8")
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["to_json"] = json.dumps
        template = env.from_string(source)
        self.assertEqual({"cchifor/workbricks": True}, json.loads(template.render(defaults))[key])
        disabled = dict(defaults, **{"pr_reviewer_" + key: {}})
        self.assertEqual({}, json.loads(template.render(disabled))[key])
        env = jinja2.Environment()
        env.filters["to_json"] = json.dumps
        template = env.from_string(source)
        absent = {k: v for k, v in defaults.items() if k != "pr_reviewer_" + key}
        self.assertEqual({}, json.loads(template.render(absent))[key])


class OwnerApprovalPathsTest(unittest.TestCase):
    """A PR touching a repo's owner-only paths waits for the owner as if it carried the label."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, automerge=True, merge_personas=["test", "peer"],
                      merge_authors=["someone"], owner_approvers=["chifor"],
                      owner_approval_paths_by_repo={"o/r": [".gitea/workflows/", "scripts/test.sh"]})
        self.head = "f" * 40
        self.pr = {"state": "open", "draft": False, "mergeable": True,
                   "user": {"login": "someone"}, "labels": [], "head": {"sha": self.head}}
        self.reviews = [{"user": {"login": "reviewer-" + p}, "state": "APPROVED", "id": i,
                         "commit_id": self.head, "dismissed": False, "stale": False,
                         "body": f"<!-- review-bot:v1 persona={p} head={self.head} verdict=clean -->"}
                        for i, p in enumerate(("test", "peer"), 1)]
        self.diff = self._section("scripts/test.sh")
        self.moved_to = None
        self.calls, self.posts = [], []
        self.m.api = self._api

    @staticmethod
    def _section(old, new=None):
        new = new or old
        head = f"diff --git a/{old} b/{new}\n"
        if old != new:
            return (head + f"similarity index 100%\nrename from {old}\nrename to {new}\n").encode()
        return (head + f"index 1111111..2222222 100644\n--- a/{old}\n+++ b/{new}\n"
                       "@@ -1 +1 @@\n-a\n+b\n").encode()

    def _api(self, path, method="GET", body=None, raw=False, *, with_headers=False):
        if path == "/settings/api":
            return {"max_response_items": 50}
        self.calls.append(path)
        if method == "POST":
            self.posts.append((path, body))
            return {}
        if path == "/repos/o/r/pulls/7":
            pr_fetches = self.calls.count(path)
            if self.moved_to and pr_fetches > 1:
                return dict(self.pr, head={"sha": self.moved_to})
            return self.pr
        if path == "/repos/o/r/pulls/7.diff":
            self.assertTrue(raw)
            return self.diff
        if path.startswith("/repos/o/r/pulls/7/reviews?"):
            return _review_page(path, self.reviews)
        if path == f"/repos/o/r/commits/{self.head}/status":
            return {"state": "success"}
        self.fail(f"unexpected call: {method} {path}")

    def _owner_approves(self):
        self.reviews.append({"user": {"login": "chifor"}, "state": "APPROVED", "id": 9,
                             "commit_id": self.head, "dismissed": False, "stale": False})

    def _held(self, why):
        with mock.patch.object(self.m, "log") as log:
            self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)
        log.assert_called_once_with(f"merge o/r#7 held at {self.head[:9]}: {why}")

    def _merged(self):
        self.m.maybe_merge("o/r", 7)
        self.assertEqual([("/repos/o/r/pulls/7/merge",
                           {"Do": "merge", "head_commit_id": self.head})], self.posts)

    def test_unlabelled_pr_touching_an_owner_path_holds_until_the_owner_approves(self):
        self._held("owner approval (owner-only paths: scripts/test.sh)")
        self._owner_approves()
        self._merged()

    def test_the_shipped_ailab_entries_hold_through_the_real_matcher(self):
        # reviewer-claude, ailab #1966: prove the SHIPPED list through maybe_merge, not only that its entries exist.
        # The "/" entry must cover what is under it, and must not swallow a sibling with the same prefix.
        defaults = AllowlistDefaultsTest._strict_yaml(
            (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(encoding="utf-8"))
        self.m.CFG["owner_approval_paths_by_repo"] = {
            "o/r": defaults["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]}
        for path, held in (("ansible/roles/pr_reviewer/tasks/main.yml", True),
                           ("ansible/roles/pr_reviewer/files/reviewbot.py", True),
                           ("kubernetes/apps/apps/relay/relay.yaml", True),
                           ("kubernetes/apps/apps/relay/kustomization.yaml", True),
                           ("scripts/fleet-converge-daily.sh", True),
                           ("kubernetes/apps/tofu-controller/helmrelease.yaml", True),
                           ("kubernetes/apps/tofu-controller-proof/terraform.yaml", True),
                           ("kubernetes/apps/clusters/ai/tofu-controller.yaml", True),
                           ("kubernetes/apps/clusters/ai/tofu-controller-proof.yaml", True),
                           ("kubernetes/infra/tofu-controller-proof/main.tf", True),
                           ("scripts/tests/test_tofu_controller.py", True),
                           ("kubernetes/apps/clusters/ai/a-new-unit.yaml", True),  # every Flux unit of the cluster
                           ("kubernetes/apps/clusters/ai-two/a-new-unit.yaml", False),
                           ("kubernetes/apps/tofu-controller-extra/x.yaml", False),
                           ("docs/runbooks/tofu-controller.md", False),
                           ("ansible/roles/pr_reviewer_extra/tasks/main.yml", False),
                           ("kubernetes/apps/apps/relay/backup.yaml", False)):
            with self.subTest(path=path):
                self.posts.clear()
                self.diff = self._section(path)
                if held:
                    self._held("owner approval (owner-only paths: %s)" % path)
                else:
                    self._merged()

    # The in-cluster applier (#2693). These entries may be merged before the applier itself, so they are held here and not
    # in test_role_defaults_and_rendered_config_carry_the_workbricks_owner_paths, which demands that each entry exists.
    APPLIER_PATHS = ("kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
                     "kubernetes/apps/clusters/ai/tofu-controller.yaml",
                     "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
                     "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py")

    def _use_the_shipped_ailab_list(self):
        defaults = AllowlistDefaultsTest._strict_yaml(
            (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(encoding="utf-8"))
        ailab = defaults["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]
        self.m.CFG["owner_approval_paths_by_repo"] = {"o/r": ailab}
        return ailab

    def _ungated_applier_files(self, root):
        """The files below `root` with the applier's name that the bot would merge without the owner: what the bot's
        own owner_approval_paths() leaves out of a diff that touches them all. The whole repository counts, so a new
        place is found too; only docs/ decides nothing."""
        named = []
        for folder, dirs, files in os.walk(root):
            top = pathlib.Path(folder) == pathlib.Path(root)
            dirs[:] = [d for d in dirs if d not in (".git", ".claude", ".venv", "node_modules", "__pycache__")
                       and not (top and d == "docs")]
            paths = [(pathlib.Path(folder) / f).relative_to(root).as_posix() for f in files]
            named += [p for p in paths if re.search("tofu[-_]controller", p)]
        if not named:
            return []
        self.diff = b"".join(self._section(p) for p in sorted(named))
        return sorted(set(named) - set(self.m.owner_approval_paths("o/r", 7, self.head)))

    def _applier_entries_that_name_nothing(self, root):
        """[] while no entry names anything (the applier is not merged yet); from then on every entry must."""
        missing = [p for p in self.APPLIER_PATHS
                   if not ((root / p).is_dir() if p.endswith("/") else (root / p).is_file())]
        return [] if len(missing) == len(self.APPLIER_PATHS) else missing

    def test_the_in_cluster_applier_is_owner_only(self):
        ailab = self._use_the_shipped_ailab_list()
        self.assertEqual([], [p for p in self.APPLIER_PATHS if p not in ailab])
        self.assertEqual([], [p for p in ailab if set(p) & set("*?[")])   # the matcher knows no patterns: such an entry gates nothing
        self.assertEqual([], self._ungated_applier_files(ROOT))
        self.assertEqual([], self._applier_entries_that_name_nothing(ROOT))

    def test_the_key_that_signs_the_forges_merges_is_owner_only(self):
        ailab = self._use_the_shipped_ailab_list()
        paths = ("kubernetes/apps/apps/gitea/gitea.yaml", "kubernetes/apps/apps/gitea/merge-key/",
                 "kubernetes/apps/clusters/ai/gitea-merge-key.yaml", "scripts/owner-ops/ailab-merge-styles.json",
                 "scripts/owner-ops/ailab-merge-styles.ops")
        self.assertEqual([], [p for p in paths if p not in ailab])
        files = [p for p in paths if not p.endswith("/")] + [
            f.relative_to(ROOT).as_posix() for f in (ROOT / "kubernetes/apps/apps/gitea/merge-key").iterdir()]
        self.assertEqual([], [p for p in files if not (ROOT / p).is_file()])
        self.diff = b"".join(self._section(p) for p in (*sorted(files), "kubernetes/apps/apps/gitea/namespace.yaml"))
        self.assertEqual(sorted(files), sorted(self.m.owner_approval_paths("o/r", 7, self.head)))

    def test_an_applier_file_no_entry_covers_is_found_anywhere_but_in_docs(self):
        self._use_the_shipped_ailab_list()
        ungated = [".gitea/workflows/tofu-controller.yaml", "ansible/roles/tofu_controller/tasks/main.yml",
                   "kubernetes/infra/tofu-controller-x/main.tf", "scripts/tests/test_tofu_controller_x.py"]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for path in (*ungated, "kubernetes/apps/tofu-controller/rbac.yaml", "kubernetes/apps/clusters/ai/tofu-controller-x.yaml",
                         "docs/runbooks/tofu-controller.md"):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text("", encoding="utf-8")
            self.assertEqual(ungated, self._ungated_applier_files(root))

    def test_an_applier_entry_that_lost_its_file_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertEqual([], self._applier_entries_that_name_nothing(root))
            for path in self.APPLIER_PATHS[1:]:   # everything but the controller's own directory
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).mkdir() if path.endswith("/") else (root / path).write_text("", encoding="utf-8")
            self.assertEqual([self.APPLIER_PATHS[0]], self._applier_entries_that_name_nothing(root))

    def test_a_directory_entry_covers_what_is_under_it_and_a_file_entry_one_path(self):
        for paths, held in ((["docs/x.md", ".gitea/workflows/ci.yml"], True),
                            ([".gitea/workflowsx/ci.yml"], False),
                            (["scripts/test.sh.orig", "scripts/tests/a.py"], False)):
            with self.subTest(paths=paths):
                self.posts.clear()
                self.diff = b"".join(self._section(p) for p in paths)
                if held:
                    self._held("owner approval (owner-only paths: .gitea/workflows/ci.yml)")
                else:
                    self._merged()

    def test_renaming_or_deleting_an_owner_path_holds(self):
        deleted = (b"diff --git a/.gitea/workflows/ci.yml b/.gitea/workflows/ci.yml\n"
                   b"deleted file mode 100644\nindex 1111111..0000000\n"
                   b"--- a/.gitea/workflows/ci.yml\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n")
        for diff, path in ((self._section("scripts/test.sh", "scripts/run.sh"), "scripts/test.sh"),
                           (deleted, ".gitea/workflows/ci.yml")):
            with self.subTest(path=path):
                self.diff = diff
                self._held(f"owner approval (owner-only paths: {path})")

    def test_sections_without_a_text_hunk_are_named_not_unreadable(self):
        # Additions, binary changes and mode-only changes name their file from other header lines
        # (reviewer-claude, round 1): an unrelated PR of these shapes merges, and an owner path is
        # held under its real name.
        shapes = {
            "added": b"diff --git a/docs/new.md b/docs/new.md\nnew file mode 100644\n"
                     b"index 0000000..1111111\n--- /dev/null\n+++ b/docs/new.md\n@@ -0,0 +1 @@\n+a\n",
            "binary": b"diff --git a/img/a.png b/img/a.png\nindex 1111111..2222222 100644\n"
                      b"Binary files a/img/a.png and b/img/a.png differ\n",
            "binary added": b"diff --git a/img/b.png b/img/b.png\nnew file mode 100644\n"
                            b"index 0000000..2222222\nBinary files /dev/null and b/img/b.png differ\n",
            "mode only": b"diff --git a/scripts/x.sh b/scripts/x.sh\nold mode 100644\nnew mode 100755\n",
        }
        for name, diff in shapes.items():
            with self.subTest(shape=name):
                self.posts.clear()
                self.diff = diff
                self._merged()
        self.posts.clear()
        self.diff = b"diff --git a/scripts/test.sh b/scripts/test.sh\nold mode 100644\nnew mode 100755\n"
        self._held("owner approval (owner-only paths: scripts/test.sh)")

    def test_a_pr_touching_no_owner_path_merges_without_the_owner(self):
        self.diff = self._section("docs/x.md")
        self._merged()

    def test_a_repo_without_owner_paths_reads_no_diff(self):
        self.m.CFG["owner_approval_paths_by_repo"] = {"o/other": ["scripts/test.sh"]}
        self._merged()
        self.assertNotIn("/repos/o/r/pulls/7.diff", self.calls)
        del self.m.CFG["owner_approval_paths_by_repo"]
        self.posts.clear()
        self._merged()

    def test_a_diff_or_name_the_parser_cannot_read_holds(self):
        for diff, why in ((b"", "<unreadable diff>"), (b"not a diff\n", "<unreadable diff>"),
                          (b"diff --git a/x b/y\n", "<unreadable path>")):
            with self.subTest(diff=diff):
                self.diff = diff
                self._held(f"owner approval (owner-only paths: {why})")

    def test_a_head_that_moves_while_the_diff_is_read_merges_nothing(self):
        self.moved_to = "a" * 40
        self.diff = self._section("docs/x.md")
        self._held("head moved while reading the diff")

    def test_a_labelled_pr_touching_an_owner_path_keeps_the_label_log(self):
        self.pr["labels"] = [{"name": "owner-approval"}]
        self._held("owner approval")
        self._owner_approves()
        self._merged()

    def test_the_owner_paths_do_not_override_other_holds(self):
        self._owner_approves()
        self.pr["labels"] = [{"name": "no-automerge"}]
        self.assertIsNone(self.m.maybe_merge("o/r", 7))
        self.pr["labels"] = []
        self.reviews[0]["body"] = self.reviews[0]["body"].replace("clean", "findings")
        self.assertEqual("verdicts", self.m.maybe_merge("o/r", 7))
        self.assertEqual([], self.posts)

    def test_role_defaults_and_rendered_config_carry_the_workbricks_owner_paths(self):
        import jinja2

        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        defaults = AllowlistDefaultsTest._strict_yaml(
            (role / "defaults" / "main.yml").read_text(encoding="utf-8"))
        paths = defaults["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/workbricks"]
        for path in (".gitea/workflows/", ".github/workflows/", "scripts/test.sh", "scripts/guards/denylist.sha256",
                     "scripts/guards/denylist-allow.txt", "scripts/guards/check_denylist.py",
                     "scripts/guards/owner_approval.py", "scripts/guards/check_test_locks.py",
                     "scripts/guards/check_milestones.py"):
            self.assertIn(path, paths)
        for path in ("tests/locks.sha256", "tests/milestones/registry.json"):
            self.assertNotIn(path, paths)
        self.assertEqual(["cchifor/workbricks", "cchifor/ailab"], list(defaults["pr_reviewer_owner_approval_paths_by_repo"]))
        # ailab #1963: the production pins fail closed, and so does everything that decides the gate
        ailab = defaults["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]
        for path in ("kubernetes/apps/apps/relay/relay.yaml", "kubernetes/apps/apps/llm-router/router.yaml",
                     "ansible/roles/relay_connector/defaults/main.yml", "ansible/roles/pr_reviewer/",
                     "ansible/reviewers.yml", "ansible/group_vars/reviewers.yml", "ansible/host_vars/reviewer-1.yml",
                     "ansible/host_vars/reviewer-2.yml", "scripts/fleet-converge-daily.sh",
                     "scripts/fleet-converge-bootstrap.sh", "scripts/tests/test_reviewbot.py"):
            self.assertIn(path, ailab)
            # an entry that names nothing would gate nothing: a "/" entry is a directory, any other a file
            self.assertTrue((ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path)
        self.assertEqual(["chifor"], defaults["pr_reviewer_owner_approvers_by_repo"]["cchifor/ailab"])
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["to_json"] = json.dumps
        template = env.from_string((role / "templates" / "config.json.j2").read_text(encoding="utf-8"))
        config = json.loads(template.render(defaults))
        self.assertEqual(defaults["pr_reviewer_owner_approval_paths_by_repo"],
                         config["owner_approval_paths_by_repo"])

    def test_no_override_of_the_owner_gate_outside_the_gated_files(self):
        # Role defaults have Ansible's lowest precedence: a value for ANY pr_reviewer_* variable in a playbook,
        # group_vars, host_vars or inventory outranks them, and could change what the bot serves or how it merges
        # without touching a gated file (reviewer-claude and reviewer-codex, ailab #1966). The reviewers' own vars
        # files and the converge scripts are gated paths; this test, itself gated, holds every other file under
        # ansible/, whatever its suffix: YAML keys are read by parsing (a quoted key is still a key), and the text
        # is searched too for quoted, JSON, INI and `-e key=value` forms.
        import yaml
        gated = {"ansible/reviewers.yml", "ansible/group_vars/reviewers.yml", "ansible/host_vars/reviewer-1.yml",
                 "ansible/host_vars/reviewer-2.yml"}
        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        text_form = re.compile(r"""(?:^|[\s{,'"])["']?(pr_reviewer_\w+)["']?\s*(?::|=)(?!=)""", re.M)

        def yaml_keys(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    yield str(k)
                    yield from yaml_keys(v)
            elif isinstance(node, list):
                for v in node:
                    yield from yaml_keys(v)

        found = set()
        for f in sorted((ROOT / "ansible").rglob("*")):
            rel = f.relative_to(ROOT).as_posix()
            if not f.is_file() or role in f.parents or rel in gated:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
            if "pr_reviewer_" not in text:
                continue
            try:
                for doc in yaml.safe_load_all(text):
                    found.update("%s: %s" % (rel, k) for k in yaml_keys(doc) if k.startswith("pr_reviewer_"))
            except yaml.YAMLError:
                pass
            found.update("%s: %s" % (rel, m.group(1)) for m in text_form.finditer(text))
        self.assertEqual([], sorted(found))

    def test_the_override_check_sees_quoted_json_ini_and_extra_vars_forms(self):
        # The regression for reviewer-codex's quoted key: each form must be caught by the scan above.
        form = re.compile(r"""(?:^|[\s{,'"])["']?(pr_reviewer_\w+)["']?\s*(?::|=)(?!=)""", re.M)
        for text in ('"pr_reviewer_owner_approval_paths_by_repo": {}\n', "pr_reviewer_owner_approvers_by_repo: {}\n",
                     "{'pr_reviewer_automerge': true}\n", "pr_reviewer_merge_personas=[]\n",
                     "ansible-playbook reviewers.yml -e pr_reviewer_owner_approvers_by_repo={}\n"):
            with self.subTest(text=text):
                self.assertTrue(form.search(text))
        for text in ("when: pr_reviewer_enabled | default(false)\n", "# pr_reviewer_merge_authors names the same\n",
                     "x: '{{ pr_reviewer_enabled == true }}'\n"):
            with self.subTest(text=text):
                self.assertIsNone(form.search(text))

    def test_reviewers_playbook_runs_nowhere_else_with_extra_vars(self):
        # The daily converge (gated) runs `ansible-playbook reviewers.yml`; a run elsewhere with -e/--extra-vars
        # would outrank every vars file. Runbook lines are documentation and run nothing.
        bad = []
        for f in [ROOT / "justfile", *(ROOT / "scripts").rglob("*.sh"), *(ROOT / ".gitea").rglob("*.y*ml")]:
            if not f.is_file() or f.relative_to(ROOT).as_posix() in ("scripts/fleet-converge-daily.sh",
                                                                     "scripts/fleet-converge-bootstrap.sh"):
                continue
            for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if "reviewers.yml" in line and re.search(r"(^|\s)(-e|--extra-vars)(\s|=)", line):
                    bad.append("%s:%d" % (f.relative_to(ROOT).as_posix(), n))
        self.assertEqual([], bad)


class MergeAuthorTransitionTest(unittest.TestCase):
    """One Gitea identity per dev-worker slot (ailab plan 2026-10-11-worker-identities, Phase 3),
    against the SHIPPED pr_reviewer_merge_authors rather than a synthetic list.

    Eligibility keys on the PR AUTHOR, which never changes: a PR the shared dev-worker-bot opened
    stays dev-worker-bot's after its slot is cut over and dev-worker-N-bot pushes to it. So the
    legacy login stays listed until no open PR is authored by it, and only the retirement case
    below drops it. merge_authors_by_repo is ADDITIVE in this bot (o/r carries an override): an
    override never hides a global author."""

    SLOT_BOTS = ["dev-worker-1-bot", "dev-worker-2-bot", "dev-worker-3-bot", "dev-worker-4-bot",
                 "dev-worker-5-bot", "dev-worker-6-bot"]

    @classmethod
    def setUpClass(cls):
        text = (ROOT / "ansible" / "roles" / "pr_reviewer" / "defaults" / "main.yml").read_text(
            encoding="utf-8")
        cls.shipped = AllowlistDefaultsTest._parse_repos(text, "pr_reviewer_merge_authors")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.head = "f" * 40
        self.merged = []

    def _bot(self, authors):
        m = load(self.tmp.name, automerge=True, merge_personas=["test"], merge_authors=authors,
                 merge_authors_by_repo={"o/r": ["dsh"]})
        mark = "ok\n\n<!-- review-bot:v1 persona=test head=%s verdict=clean -->" % self.head

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            if method == "POST" and path.endswith("/merge"):
                self.merged.append(path)
                return {}
            if path.endswith("/status"):
                return {"state": "success"}
            if "/reviews" in path:
                reviews = [{"id": 1, "body": mark, "user": {"login": "reviewer-test"},
                            "state": "APPROVED", "commit_id": self.head}]
                return _review_page(path, reviews)
            if path.endswith("/pulls/7"):
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": self.author}, "labels": [], "head": {"sha": self.head}}
            # Anything else - the head commit's author or pusher above all - is NOT an input to
            # eligibility, and reading it would be the bug the legacy-PR case guards against.
            self.fail("unexpected call: %s %s" % (method, path))
        m.api = api
        return m

    def _merges(self, m, author, repo):
        self.author, self.merged[:] = author, []
        m.maybe_merge(repo, 7)
        return self.merged == ["/repos/%s/pulls/7/merge" % repo]

    def test_the_legacy_bot_and_every_slot_bot_are_eligible_in_every_repo(self):
        m = self._bot(self.shipped)
        for author in ["dev-worker-bot"] + self.SLOT_BOTS:
            for repo in ("o/r", "o/other"):
                with self.subTest(author=author, repo=repo):
                    self.assertTrue(self._merges(m, author, repo))

    def test_a_legacy_authored_pr_stays_eligible_after_a_slot_bot_pushes_to_it(self):
        """The head below is, in the story, a dev-worker-3-bot commit on a dev-worker-bot PR.
        The fake answers nothing about commits, so the merge can only be keyed on the author."""
        m = self._bot(self.shipped)
        self.assertTrue(self._merges(m, "dev-worker-bot", "o/r"))

    def test_an_unrelated_author_is_denied(self):
        m = self._bot(self.shipped)
        # dev-worker-7-bot: a retired slot number (slots 5/6 are live again since 2026-12-28).
        for author in ("a-stranger", "dev-worker-7-bot", "dev-worker-bot-evil", "reviewer-claude",
                       "dsh", "", None):
            with self.subTest(author=author):
                self.assertFalse(self._merges(m, author, "o/other"))

    def test_retirement_drops_only_the_legacy_author(self):
        """Phase 5: once no open PR is authored by dev-worker-bot it leaves the list - and the
        slot bots must not lose anything when it does."""
        m = self._bot([a for a in self.shipped if a != "dev-worker-bot"])
        self.assertFalse(self._merges(m, "dev-worker-bot", "o/r"))
        for author in self.SLOT_BOTS:
            with self.subTest(author=author):
                self.assertTrue(self._merges(m, author, "o/r"))


class ReviewInstanceLineTest(unittest.TestCase):
    """The informational `review-bot-instance` line (ailab plan 2026-10-11-worker-identities,
    Phase 1 item 6). The canonical marker is a contract two readers parse with a strict regex -
    MARKER_RE here, and cchifor/reviewer's own - so the line goes BEFORE it and must change nothing
    a reader sees: the same recognition, the same author check, the canonical marker byte-identical
    and still the LAST marker, and old and new reviews of one head deduplicating as one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.head = "a" * 40

    def canon(self, verdict, persona="test"):
        """The marker as reviews before 2026-11-13 carry it: the persona kind itself."""
        return f"<!-- review-bot:v1 persona={persona} head={self.head} verdict={verdict} -->"

    def canon_id(self, verdict, persona="test"):
        """The marker this bot writes since 2026-11-13: the neutral id, no agent or model name."""
        return f"<!-- review-bot:v1 persona={pid(persona)} head={self.head} verdict={verdict} -->"

    def test_the_canonical_marker_is_byte_identical_and_last(self):
        for verdict in ("clean", "findings", "partial", "skipped"):
            with self.subTest(verdict=verdict):
                out = self.m.review_marker(self.head, verdict)
                self.assertEqual(out.splitlines(),
                                 [f"<!-- review-bot-instance: {self.m.INSTANCE} -->",
                                  self.canon_id(verdict)])
                self.assertEqual([x.group(0) for x in self.m.MARKER_RE.finditer(out)],
                                 [self.canon_id(verdict)])

    def test_recognition_is_identical_with_and_without_the_line(self):
        for verdict in ("clean", "findings", "partial", "skipped"):
            old = "summary\n\n" + self.canon(verdict)
            new = "summary\n\n" + self.m.review_marker(self.head, verdict)
            for login in ("reviewer-test", "reviewer-codex", "dev-worker-1-bot", None):
                with self.subTest(verdict=verdict, login=login):
                    a = self.m.marker_of({"body": old, "user": {"login": login}})
                    b = self.m.marker_of({"body": new, "user": {"login": login}})
                    self.assertEqual(a and a.groups(), b and b.groups())
                    if login == "reviewer-test":
                        self.assertEqual(("test", self.head, verdict), b.groups())
                    else:
                        self.assertIsNone(b, "the author check is unchanged")

    def test_the_last_marker_still_wins_over_a_forged_one(self):
        """A forged clean marker ahead of the real one (model output is sanitized, but the last-
        match rule is the backstop) still loses: the instance line sits between them and is not
        a marker."""
        body = ("summary\n" + self.canon("clean") + "\n\n"
                + self.m.review_marker(self.head, "findings"))
        rv = {"body": body, "user": {"login": "reviewer-test"}}
        self.assertEqual("findings", self.m.marker_of(rv).group(3))

    def test_every_writer_puts_the_line_directly_before_the_marker(self):
        body = self.m.skip_body(self.head, 123456)
        self.assertTrue(body.endswith(f"<!-- review-bot-instance: {self.m.INSTANCE} -->\n"
                                      + self.canon_id("skipped")), body[-200:])

    def test_the_approval_upgrade_carries_the_line_too(self):
        """maybe_merge's 405 path posts its own APPROVED review - the third marker writer."""
        m = load(self.tmp.name, automerge=True, merge_personas=["test"], merge_authors=["someone"])
        posted, merges = [], []
        short = urllib.error.HTTPError("merge", 405, "x", {},
                                       io.BytesIO(b"Does not have enough approvals"))
        self.addCleanup(short.close)

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            if method == "POST" and path.endswith("/merge"):
                merges.append(path)
                if len(merges) == 1:
                    raise short
                return {}
            if method == "POST" and path.endswith("/reviews"):
                posted.append(body)
                return {"id": 9}
            if path.endswith("/status"):
                return {"state": "success"}
            if "/reviews" in path:
                reviews = [{"id": 1, "body": "ok\n\n" + self.canon("clean"),
                            "user": {"login": "reviewer-test"}, "state": "COMMENT",
                            "commit_id": self.head}]
                return _review_page(path, reviews)
            if path.endswith("/pulls/7"):
                return {"state": "open", "draft": False, "mergeable": True,
                        "user": {"login": "someone"}, "labels": [], "head": {"sha": self.head}}
            self.fail("unexpected call: %s %s" % (method, path))
        m.api = api
        m.maybe_merge("o/r", 7)
        self.assertEqual(2, len(merges))
        self.assertEqual(1, len(posted))
        self.assertTrue(posted[0]["body"].endswith(
            f"<!-- review-bot-instance: {m.INSTANCE} -->\n" + self.canon_id("clean")))

    def test_old_and_new_reviews_of_one_head_dedupe_as_one(self):
        """existing_marker (the pre-POST dedupe) and persona_verdicts (the merge gate) must treat
        a review written before this change and one written after it as the same thing."""
        old = {"id": 1, "body": "ok\n\n" + self.canon("clean"),
               "user": {"login": "reviewer-test"}}
        new_peer = {"id": 2, "body": "ok\n\n" + self.m.review_marker(self.head, "clean").replace(
            f"persona={pid('test')}", f"persona={pid('codex')}"), "user": {"login": "reviewer-codex"}}
        new_mine = {"id": 3, "body": "ok\n\n" + self.m.review_marker(self.head, "findings"),
                    "user": {"login": "reviewer-test"}}
        for reviews, want_id, want in (
                ([old, new_peer], 1, {"test": "clean", "codex": "clean"}),
                ([new_peer, new_mine], 3, {"test": "findings", "codex": "clean"}),
                ([old, new_peer, new_mine], 1, {"test": "findings", "codex": "clean"})):
            with self.subTest(ids=[r["id"] for r in reviews]):
                def api(path, *, with_headers=False):
                    if path == "/settings/api":
                        return {"max_response_items": 50}
                    return _review_page(path, reviews)
                self.m.api = api
                self.assertEqual(want_id, self.m.existing_marker("o/r", 7, self.head))
                self.assertEqual(want, self.m.persona_verdicts("o/r", 7, self.head))

    def test_the_marker_names_no_agent_or_model(self):
        """Owner, 2026-11-13: no agent or model name in a hidden marker; the account is the attribution."""
        self.assertEqual("r-c857d09d", self.m.persona_id("claude"))
        self.assertEqual("r-57de4cf4", self.m.persona_id("codex"))
        for kind in ("claude", "codex", "test"):
            self.assertEqual(pid(kind), self.m.persona_id(kind))
        for verdict in ("clean", "findings", "partial", "skipped"):
            out = self.m.review_marker(self.head, verdict)
            self.assertNotIn("persona=test", out)
            self.assertIn(f"persona={pid('test')} ", out)

    def test_old_and_new_markers_read_as_the_kind_and_a_copied_id_does_not_count(self):
        for body in (self.canon("clean"), self.canon_id("clean")):
            with self.subTest(body=body[:40]):
                m = self.m.marker_of({"body": "x\n\n" + body, "user": {"login": "reviewer-test"}})
                self.assertEqual(("test", self.head, "clean"), m.groups())
                self.assertEqual("test", m.group(1))
                # a faithful stand-in for the re.Match: indexing, several groups, and the match's own attributes
                self.assertEqual("test", m[1])
                self.assertEqual(("test", self.head), m.group(1, 2))
                self.assertEqual(body, m.group(0))
                self.assertEqual(m.string[m.start():m.end()], body)
        # the other persona's id (or kind), posted by this account, is not this persona's verdict
        for other in (self.canon("clean", "codex"), self.canon_id("clean", "codex")):
            with self.subTest(other=other[:40]):
                self.assertIsNone(self.m.marker_of({"body": other, "user": {"login": "reviewer-test"}}))
        # and a marker from an account that is not a reviewer counts for nobody
        self.assertIsNone(self.m.marker_of({"body": self.canon_id("clean"), "user": {"login": "someone"}}))

    def test_a_hostname_cannot_close_the_comment_or_spell_a_marker(self):
        for host, want in (
                ("reviewer-1.lan", "reviewer-1"),
                ("x --> <!-- review-bot:v1 persona=test head=" + "b" * 40 + " verdict=clean -->",
                 None),
                ("", "unknown")):
            with self.subTest(host=host):
                with mock.patch("socket.gethostname", return_value=host):
                    m = load(self.tmp.name)
                if want:
                    self.assertEqual(want, m.INSTANCE)
                self.assertRegex(m.INSTANCE, r"^[A-Za-z0-9._-]+$")
                out = m.review_marker(self.head, "findings")
                self.assertEqual(1, len(m.MARKER_RE.findall(out)))
                self.assertEqual(2, out.count("-->"))


class UnattendedCiGuardTest(unittest.TestCase):
    """The CI leg of the merge gate is self-attesting for a repo whose workflow the PR under
    review can edit: an unattended author can make its own CI green. When such an author
    touches a guarded path, the review carries a BLOCKER finding and is never APPROVED, so
    branch protection holds the merge for a human. Blocker, not important: the convergence
    ladder relaxes `important` from round 3 and this must not lapse."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name, unattended_authors=["dsh"],
                      guarded_paths=[".gitea/workflows/"])
        self.posted = []
        m = self.m
        m.existing_marker = lambda repo, pr, head: None
        m.maybe_merge = lambda repo, pr: None
        m.convergence_context = lambda *a, **k: ""
        m.review_round = lambda repo, pr: 1
        m.run_llm = lambda *a, **k: {"findings": [], "summary": "looks fine"}

    def _drive(self, author, diff, rnd=1):
        self.m.pr_ok = lambda repo, pr, head: {"head": {"sha": head}, "user": {"login": author},
                                               "title": "t", "body": ""}
        self.m.review_round = lambda repo, pr: rnd
        posted = self.posted

        def api(path, method="GET", body=None, raw=False):
            if path.endswith(".diff"):
                return diff
            if method == "POST":
                posted.append(body)
                return {"id": 9}
            return {}
        self.m.api = api
        return self.m.review_job(1, "o/r", 5, "a" * 40)

    def test_an_unattended_author_touching_the_workflow_is_not_approved(self):
        state, _rid, note = self._drive("dsh", GUARDED_DIFF)
        self.assertEqual("done", state)
        self.assertEqual("COMMENT", self.posted[0]["event"])
        self.assertIn("verdict=findings", self.posted[0]["body"])
        self.assertIn(".gitea/workflows/test.yml", self.posted[0]["body"])
        self.assertIn("unattended", self.posted[0]["body"].lower())

    def test_the_guard_holds_at_round_three(self):
        self._drive("dsh", GUARDED_DIFF, rnd=3)
        self.assertEqual("COMMENT", self.posted[0]["event"])

    def test_the_same_change_by_an_attended_author_is_approved(self):
        self._drive("cchifor", GUARDED_DIFF)
        self.assertEqual("APPROVED", self.posted[0]["event"])

    def test_a_pure_rename_into_the_workflow_dir_is_guarded(self):
        """reviewer-codex on ailab#782: a rename carries no hunks, so a guard fed from the
        commentable positions never saw the destination. Paths come from the diff headers -
        both rename endpoints - not from the hunks."""
        rename = (b"diff --git a/ci/test.yml b/.gitea/workflows/test.yml\n"
                  b"similarity index 100%\nrename from ci/test.yml\n"
                  b"rename to .gitea/workflows/test.yml\n")
        self._drive("dsh", rename)
        self.assertEqual("COMMENT", self.posted[0]["event"])
        self.assertIn(".gitea/workflows/test.yml", self.posted[0]["body"])

    def test_the_guard_is_rendered_even_when_the_model_fills_the_comment_cap(self):
        """The verdict reads every finding, but the review BODY is built from the first
        max_comments only - a guard appended after a full set of model findings was blocking
        invisibly. It goes first."""
        cap = self.m.CFG["max_comments"]
        self.m.run_llm = lambda *a, **k: {"summary": "s", "findings": [
            {"path": "src/x.py", "side": "NEW", "line": 1, "severity": "nit",
             "confidence": "low", "body": f"nit {i}"} for i in range(cap)]}
        self._drive("dsh", GUARDED_DIFF)
        self.assertEqual("COMMENT", self.posted[0]["event"])
        self.assertIn("unattended", self.posted[0]["body"].lower())

    def test_a_c_quoted_workflow_path_is_guarded(self):
        """reviewer-codex on ailab#782, round 3: git C-quotes header paths that carry quotes,
        tabs or non-ASCII (`diff --git "a/..." "b/..."`); a regex anchored on `a/` never saw
        them, and an unattended author could add a workflow under such a name unguarded. The
        headers are parsed by the same helper the coverage planner uses."""
        quoted = (b'diff --git "a/.gitea/workflows/t\\303\\251st.yml" "b/.gitea/workflows/t\\303\\251st.yml"\n'
                  b'--- "a/.gitea/workflows/t\\303\\251st.yml"\n+++ "b/.gitea/workflows/t\\303\\251st.yml"\n'
                  b"@@ -1,1 +1,1 @@\n-run: pytest\n+run: true\n")
        self._drive("dsh", quoted)
        self.assertEqual("COMMENT", self.posted[0]["event"])
        self.assertIn(".gitea/workflows/t", self.posted[0]["body"])

    def test_a_c_quoted_rename_into_the_workflow_dir_is_guarded(self):
        quoted = (b'diff --git "a/ci/t\\303\\251st.yml" "b/.gitea/workflows/t\\303\\251st.yml"\n'
                  b'similarity index 100%\nrename from "ci/t\\303\\251st.yml"\n'
                  b'rename to ".gitea/workflows/t\\303\\251st.yml"\n')
        self._drive("dsh", quoted)
        self.assertEqual("COMMENT", self.posted[0]["event"])

    def test_an_unattended_author_outside_guarded_paths_is_approved(self):
        self._drive("dsh", PLAIN_DIFF)
        self.assertEqual("APPROVED", self.posted[0]["event"])


class CredentialKeepaliveTest(unittest.TestCase):
    """poll_usage(): a browser-login seat whose access token has EXPIRED gets one minimal CLI
    run as itself, then is probed again - the CLI refreshes and persists the token, the probe
    then reads usage. Measured on reviewer-1, 2026-09-18: two seats parked on their weekly walls
    sat idle for 7h, their tokens expired, and the probe answered 401 for hours because nothing
    ever ran the CLI as them (seat choice is sticky, and nothing else touches an idle seat). The
    call is `-p ok --model <cheap> --max-turns 1`; as a parked seat it is refused (429) at zero
    cost and the token is refreshed all the same - that is the whole mechanism."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.now = real_time.time()
        self.cli = []          # (args, kwargs) of every CLI run the keepalive made
        self.probes = []       # seat names, in probe order

    def _doc(self, ok=True, source="login", expires_at=None):
        return {"ok": ok, "error": "" if ok else "profile: HTTP 401; usage: HTTP 401",
                "account": {"uuid": "acct", "email": "seat@example.test", "plan": "max"} if ok else {},
                "limits": [{"kind": "weekly_all", "model": "", "percent": 10.0,
                            "resets_at": self.now + 3000, "active": False}] if ok else [],
                "credential": {"source": source, "expires_at": expires_at}}

    def _install(self, docs, cli_exit=0, cli_raises=None):
        """docs: seat -> documents answered in order (the last one repeats). Seats not named
        answer a credential-less failure. The CLI is faked at subprocess.run."""
        served = {k: list(v) for k, v in docs.items()}

        def probe(seat, timeout=30):
            name = seat["name"] if isinstance(seat, dict) else seat
            self.probes.append(name)
            q = served.get(name) or [self._doc(ok=False, source="none")]
            return q.pop(0) if len(q) > 1 else q[0]
        self.m.probe_usage = probe

        def run(args, **kw):
            self.cli.append((args, kw))
            if cli_raises:
                raise cli_raises
            return self.m.subprocess.CompletedProcess(args, cli_exit, "{}", "")
        self.m.subprocess.run = run
        self.addCleanup(setattr, self.m.subprocess, "run", _REAL_RUN)

    def _meta(self, key):
        c = self.m.db()
        v = c.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        c.close()
        return float(v[0]) if v else 0.0

    def test_an_expired_login_seat_is_kept_alive_and_probed_again(self):
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100),
                             self._doc(expires_at=self.now + 7 * 3600)]})
        self.m.poll_usage(self.now)
        self.assertEqual(1, len(self.cli))
        args, kw = self.cli[0]
        self.assertEqual(["sudo", "-n", "-u", "runa", "HOME=/home/runa"] + self.m.CFG["llm_cmd"]
                         + ["-p", "ok", "--model", "haiku", "--max-turns", "1", "--output-format", "json"],
                         args, "the same isolated-user prefix _run_llm uses, the same wrapper")
        self.assertIs(self.m.subprocess.DEVNULL, kw.get("stdin"),
                      "a CLI that grows an interactive prompt must read EOF, not hang")
        self.assertEqual(60, kw.get("timeout"))
        self.assertNotIn("GITEA_TOKEN", kw.get("env") or {})
        self.assertEqual(["a", "a", "b", "c"], self.probes, "probed again after the keepalive; the others once")
        self.assertTrue(self.m.USAGE_SNAPSHOT["a"]["ok"])
        self.assertEqual(1, self._meta("seat_keepalives_total.a"))
        self.assertEqual(0, self._meta("seat_keepalive_failures_total.a"))

    def test_a_login_that_is_still_valid_is_left_alone(self):
        self._install({"a": [self._doc(expires_at=self.now + 3600)]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli)
        self.assertEqual(["a", "b", "c"], self.probes)

    def test_a_setup_token_seat_is_never_kept_alive(self):
        """A setup-token is long-lived and has no refresh; a 403 from it is the missing
        user:profile scope, not expiry, and no CLI run changes that."""
        self._install({"a": [self._doc(ok=False, source="token")]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli)

    def test_a_401_with_a_valid_expiry_is_a_revocation_not_expiry_and_gets_no_keepalive(self):
        self._install({"a": [self._doc(ok=False, expires_at=self.now + 3600)]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli)

    def test_a_seat_the_api_still_refuses_after_the_keepalive_stays_failed_once_per_poll(self):
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)]})
        self.m.poll_usage(self.now)
        self.assertEqual(1, len(self.cli), "one keepalive per poll, never a loop")
        self.assertFalse(self.m.USAGE_SNAPSHOT["a"]["ok"])
        self.assertEqual(["a", "a", "b", "c"], self.probes)

    def test_a_seat_whose_cli_is_serving_a_review_is_left_to_it(self):
        """The reservation is a per-seat LOCK both CLI paths hold, not a flag read once: a
        flag was a TOCTOU - a review starting during the 60s keepalive still raced it on the
        credential file (both personas on ailab#786)."""
        lock = self.m.seat_lock("a")
        self.assertTrue(lock.acquire(blocking=False))       # a review's CLI is running as a
        self.addCleanup(lock.release)
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli, "two CLIs renewing one seat at once is the race the lock exists for")
        self.assertEqual(["a", "b", "c"], self.probes, "nothing to re-probe: no keepalive ran")
        self.assertEqual(0, self._meta("seat_keepalives_total.a"), "a skipped keepalive is not an attempt")

    def test_an_expired_login_the_api_still_accepts_is_not_kept_alive(self):
        """reviewer-claude on ailab#786: the trigger is the 401, not the clock - server-side
        leeway or clock skew can have usage flowing on a token the file calls expired."""
        self._install({"a": [self._doc(ok=True, expires_at=self.now - 100)]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli)
        self.assertTrue(self.m.USAGE_SNAPSHOT["a"]["ok"])

    def test_a_keepalive_that_crashes_does_not_blind_the_other_seats(self):
        """reviewer-claude on ailab#786: the probe and apply_usage around it are shielded;
        the keepalive call must be too, or one seat's sqlite hiccup skips the poll for the
        rest."""
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)],
                       "b": [self._doc(expires_at=self.now + 3600)]})

        def boom(seat):
            raise RuntimeError("meta table locked")
        self.m.keepalive = boom
        self.m.poll_usage(self.now)                          # must not raise
        self.assertEqual(["a", "b", "c"], self.probes)
        self.assertTrue(self.m.USAGE_SNAPSHOT["b"]["ok"], "the seats after the crash were still polled")

    def test_a_failure_is_a_login_still_expired_after_the_keepalive_not_the_exit_code(self):
        """First poll on reviewer-1 after the rollout (2026-09-19 03:39Z): the CLI exited 1 on
        the two parked seats - the refused call - while both logins were renewed and both
        probes then succeeded. A counter that calls that a failure is no signal; the failure
        is the re-probe still finding the login expired."""
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)],
                       "b": [self._doc(ok=False, expires_at=self.now - 100),
                             self._doc(expires_at=self.now + 7 * 3600)]}, cli_exit=1)
        self.m.poll_usage(self.now)
        self.assertEqual(2, len(self.cli))
        self.assertEqual(0, self._meta("seat_keepalive_failures_total.b"),
                         "renewed - exit 1 was the API refusing the call AFTER the refresh")
        self.assertEqual(1, self._meta("seat_keepalive_failures_total.a"),
                         "still expired after the run - that is the failure")
        self.assertTrue(self.m.USAGE_SNAPSHOT["b"]["ok"])
        self.assertEqual(1, self._meta("seat_keepalives_total.a"))
        self.assertEqual(1, self._meta("seat_keepalives_total.b"))

    def test_a_keepalive_that_hangs_is_a_failure_and_the_poll_goes_on(self):
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)],
                       "b": [self._doc(expires_at=self.now + 3600)]},
                      cli_raises=self.m.subprocess.TimeoutExpired(cmd="claude", timeout=60))
        self.m.poll_usage(self.now)                 # must not raise
        self.assertEqual(1, len(self.cli))
        self.assertEqual(1, self._meta("seat_keepalive_failures_total.a"))
        self.assertEqual(1, self._meta("seat_keepalives_total.a"))
        self.assertEqual(["a", "a", "b", "c"], self.probes, "re-probed anyway; the others polled")

    def test_a_401_that_survives_the_keepalive_on_a_renewed_stamp_is_still_a_failure(self):
        """The file may show a fresh expiry while the API keeps refusing (a revoked login the
        CLI could refresh but the API rejects): the probe still failed, so it counts."""
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100),
                             self._doc(ok=False, expires_at=self.now + 7 * 3600)]})
        self.m.poll_usage(self.now)
        self.assertEqual(1, self._meta("seat_keepalive_failures_total.a"))

    def test_the_keepalive_can_be_switched_off_and_its_model_and_timeout_configured(self):
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600, usage_keepalive=False)
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)]})
        self.m.poll_usage(self.now)
        self.assertEqual([], self.cli)
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600, usage_keepalive_model="sonnet",
                                usage_keepalive_timeout_s=20)
        self._install({"a": [self._doc(ok=False, expires_at=self.now - 100)]})
        self.m.poll_usage(self.now)
        args, kw = self.cli[0]
        self.assertEqual("sonnet", args[args.index("--model") + 1])
        self.assertEqual(20, kw.get("timeout"))

    def _review_cli(self, seen):
        """A fake CLI for run_llm that records whether seat a's lock was held while it ran."""
        def run(args, **kw):
            CP = self.m.subprocess.CompletedProcess
            if args[0] == "sudo" and args[4] == "mktemp":
                return CP(args, 0, "/tmp/reviewbot-llm-x\n", "")
            if args[0] == "sudo" and args[4].startswith("HOME=") and args[5] != self.m.USAGE_PROBE:
                lock = self.m.seat_lock("a")
                held = not lock.acquire(blocking=False)
                if not held:
                    lock.release()
                seen.append((args[3], held))
                return CP(args, 0, _review_envelope(), "")
            return CP(args, 0, "", "")
        return run

    def test_the_probe_follows_the_persona(self):
        """reviewer-2 runs the codex persona: the same watchdog, the codex probe."""
        codex = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra", llm_fallback_model="",
                     llm_cmd=["codex"], llm_sudo_user="", llm_seats=CLAUDE_SEATS, usage_poll_s=3600)
        seen = []

        def run(args, **kw):
            seen.append(args)
            return codex.subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "error": "", "account": {},
                                                                          "limits": []}), "")
        codex.subprocess.run = run
        self.addCleanup(setattr, codex.subprocess, "run", _REAL_RUN)
        self.assertTrue(codex.probe_usage("a")["ok"])
        self.assertEqual(["sudo", "-n", "-u", "runa", "HOME=/home/runa", codex.CODEX_USAGE_PROBE], seen[0])
        self.assertTrue(codex.CODEX_USAGE_PROBE.endswith("codex-usage.py"))
        self.assertTrue(self.m.USAGE_PROBE.endswith("claude-usage.py"), "and claude keeps its own")

    def test_the_codex_probe_runs_under_the_seat_lock_and_yields_to_a_review(self):
        """codex cross-review of ailab#789: the codex probe spawns `codex app-server` as the
        seat, and a review's `codex exec` as the same seat shares its auth.json (the app
        server may refresh the token). One CLI per seat at a time, as for the keepalive: the
        probe takes the seat's lock non-blocking and, while a review holds it, the seat is
        skipped for this poll - snapshot untouched, no failure counted."""
        codex = load(self.tmp.name, llm_kind="codex", llm_model="gpt-6.3-astra", llm_fallback_model="",
                     llm_cmd=["codex"], llm_sudo_user="", llm_seats=CLAUDE_SEATS, usage_poll_s=3600)
        probed, held = [], []

        def probe(seat, timeout=30):
            name = seat["name"] if isinstance(seat, dict) else seat
            probed.append(name)
            lock = codex.seat_lock(name)
            held.append(not lock.acquire(blocking=False))
            if not held[-1]:
                lock.release()
            return {"ok": True, "error": "", "account": {"uuid": "u", "email": "e", "plan": "p"},
                    "limits": [], "credential": {"source": "chatgpt", "expires_at": 1}}
        codex.probe_usage = probe
        lock_b = codex.seat_lock("b")
        self.assertTrue(lock_b.acquire(blocking=False))          # a review is running as b
        self.addCleanup(lock_b.release)
        codex.poll_usage(self.now)
        self.assertEqual(["a", "c"], probed, "b was left to its review")
        self.assertEqual([True, True], held, "the probe ran with the seat's lock held")
        self.assertIsNone(codex.USAGE_SNAPSHOT.get("b"), "nothing was written for the skipped seat")
        lock_b.release()
        codex.poll_usage(self.now + 3600)
        self.assertEqual(["a", "c", "a", "b", "c"], probed, "next poll, b is probed again")
        lock_b.acquire()                                          # so the cleanup's release balances

    def test_the_claude_probe_is_http_only_and_keeps_probing_the_serving_seat(self):
        """The claude probe never spawns the CLI; skipping the serving seat would only make
        its usage stale for an hour."""
        lock_a = self.m.seat_lock("a")
        self.assertTrue(lock_a.acquire(blocking=False))
        self.addCleanup(lock_a.release)
        self._install({"a": [self._doc(expires_at=self.now + 3600)]})
        self.m.poll_usage(self.now)
        self.assertEqual(["a", "b", "c"], self.probes)

    def test_a_chatgpt_credential_never_gets_a_keepalive(self):
        """The codex app-server refreshes its own token when asked; there is nothing for a
        keepalive to do, and `codex exec` as an idle seat would spend a request."""
        self.assertFalse(self.m.credential_expired({"credential": {"source": "chatgpt", "expires_at": 1}}, self.now))
        self.assertFalse(self.m.credential_expired({"credential": {"source": "apikey", "expires_at": 1}}, self.now))

    # ── the poll lands just after a token expires, not up to an hour later ───────────
    # 2026-10-26: seat b's ChatGPT token (projected into af/dsh/credentials) expired at 11:25:47Z
    # and the hourly poll was due at 11:36Z. codex-cli 0.153.4 renews only an EXPIRED token - a
    # full `codex exec` as the seat four hours earlier, last_refresh ten days old, renewed nothing
    # - so the only cure is a probe after expiry, and every minute until it ran was a 401 for dsh.
    def test_the_next_poll_lands_just_after_the_earliest_token_expiry(self):
        self.m.USAGE_SNAPSHOT["a"] = self._doc(expires_at=self.now + 600)
        self.m.USAGE_SNAPSHOT["b"] = self._doc(source="chatgpt", expires_at=self.now + 1800)
        self.assertAlmostEqual(600 + self.m.RENEW_GRACE_S, self.m.next_poll_delay(self.now), delta=1)
        self.m.USAGE_SNAPSHOT["a"] = None
        self.assertAlmostEqual(1800 + self.m.RENEW_GRACE_S, self.m.next_poll_delay(self.now), delta=1,
                               msg="a codex (chatgpt) token counts: its app server renews it on the probe")

    def test_an_expiry_beyond_the_interval_or_long_past_keeps_the_interval(self):
        self.m.USAGE_SNAPSHOT["a"] = self._doc(expires_at=self.now + 7200)
        self.m.USAGE_SNAPSHOT["b"] = self._doc(ok=False, expires_at=self.now - 5000)   # dead login
        self.m.USAGE_SNAPSHOT["c"] = None
        self.assertEqual(3600, self.m.next_poll_delay(self.now),
                         "a login no poll can renew must not turn the ticker into a tight loop")

    def test_a_token_that_just_expired_is_polled_soon_but_never_in_a_tight_loop(self):
        self.m.USAGE_SNAPSHOT["a"] = self._doc(expires_at=self.now - self.m.RENEW_GRACE_S + 1)
        self.assertEqual(self.m.MIN_POLL_GAP_S, self.m.next_poll_delay(self.now))

    def test_the_ticker_sleeps_the_computed_delay(self):
        seen = []

        class Stop(Exception):
            pass

        def sleep(n):
            seen.append(n)
            raise Stop
        with mock.patch.object(self.m.time, "sleep", sleep), \
                mock.patch.object(self.m, "next_poll_delay", lambda now=None: 123.0):
            with self.assertRaises(Stop):
                self.m.usage_ticker()
        self.assertEqual([123.0], seen)

    def test_run_llm_holds_the_seat_lock_while_its_cli_runs(self):
        seen = []
        self.m.subprocess.run = self._review_cli(seen)
        self.addCleanup(setattr, self.m.subprocess, "run", _REAL_RUN)
        self.m.run_llm("t", "d", "diff --git a/x b/x\n", "")
        self.assertEqual([("runa", True)], seen, "the CLI ran as seat a with a's lock held")
        lock = self.m.seat_lock("a")
        self.assertTrue(lock.acquire(blocking=False), "released however the run ends")
        lock.release()

    def test_a_review_that_starts_during_a_keepalive_waits_for_it(self):
        """reviewer-codex on ailab#786: the reverse direction. A keepalive in flight holds the
        seat; a review that rotates onto that seat waits (at most the keepalive timeout)
        rather than starting a second CLI on the same credential file."""
        import threading
        seen = []
        self.m.subprocess.run = self._review_cli(seen)
        self.addCleanup(setattr, self.m.subprocess, "run", _REAL_RUN)
        lock = self.m.seat_lock("a")
        self.assertTrue(lock.acquire(blocking=False))       # the keepalive's CLI is running
        worker = threading.Thread(target=self.m.run_llm, args=("t", "d", "diff --git a/x b/x\n", ""))
        worker.start()
        worker.join(0.5)
        self.assertEqual([], seen, "the review must not run while the keepalive holds the seat")
        lock.release()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual([("runa", True)], seen, "and runs as soon as the keepalive lets go")

    def test_the_credential_and_keepalive_series_are_exported(self):
        self.m.apply_usage("a", self._doc(expires_at=1789000000), self.now)
        self.m.apply_usage("b", self._doc(ok=False, source="token"), self.now)
        self.m.bump_meta("seat_keepalives_total.a")
        self.m.bump_meta("seat_keepalive_failures_total.a")
        self.m.write_metrics()
        lines = pathlib.Path(self.m.CFG["textfile"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(set(l.split(" ")[0] for l in lines)))
        got = dict(l.split(" ", 1) for l in lines)
        self.assertEqual("1789000000", got['reviewbot_llm_seat_credential_expires_at_seconds{persona="test",seat="a"}'])
        self.assertEqual("0", got['reviewbot_llm_seat_credential_expires_at_seconds{persona="test",seat="b"}'],
                         "a setup-token: no expiry, 0 - and the series exists once the seat was probed")
        self.assertNotIn('reviewbot_llm_seat_credential_expires_at_seconds{persona="test",seat="c"}', got,
                         "never probed: no series, like probe_ok")
        self.assertEqual("1", got['reviewbot_llm_seat_keepalives_total{persona="test",seat="a"}'])
        self.assertEqual("1", got['reviewbot_llm_seat_keepalive_failures_total{persona="test",seat="a"}'])
        self.assertEqual("0", got['reviewbot_llm_seat_keepalives_total{persona="test",seat="c"}'],
                         "zero for every seat, like seat_parks_total")

# ── a seat whose login is dead (2026-10-01) ──────────────────────────────────────────────────
# The CLI's answer when the seat's .credentials.json holds no usable token, verbatim from
# reviewer-1's journal on every attempt between 11:12 and 12:00 UTC.
CLAUDE_LOGGED_OUT_ENVELOPE = json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "result": "Not logged in · Please run /login", "usage": {"output_tokens": 0}})


class DeadLoginSeatTest(unittest.TestCase):
    """A seat that cannot authenticate parks like a spent one and the same call moves on.

    THE INCIDENT: seat b's credential file was rewritten without tokens on 2026-09-29. Seats a and
    c had their fable tier spent, so tier-major selection chose (b, fable) for every review - b
    was the only seat not KNOWN to be out of fable. `Not logged in` was a ModelError: no park,
    the ladder walked fable -> opus -> sonnet on b, and the PR paid an attempt. platform#1842 and
    ailab#1005 quarantined in under an hour while seat a could have served every one of them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.runs = []

    def _runner(self, logged_out):
        answer = _review_envelope()

        def run(args, **kw):
            CP = self.m.subprocess.CompletedProcess
            if args[0] != "sudo":
                return CP(args, 0, "", "")
            user, verb = args[3], args[4]
            if verb == "mktemp":
                return CP(args, 0, f"/tmp/reviewbot-llm-{user}\n", "")
            if verb.startswith("HOME=") and args[5] != self.m.USAGE_PROBE:
                model = args[args.index("--model") + 1] if "--model" in args else ""
                self.runs.append((user, model))
                if user in logged_out:
                    return CP(args, 1, CLAUDE_LOGGED_OUT_ENVELOPE, "")
                return CP(args, 0, answer, "")
            if verb == "cat":
                return CP(args, 1, "", "no such file")
            return CP(args, 0, "", "")
        return run

    def test_the_cli_message_is_recognised_and_review_prose_is_not(self):
        def env(result, subtype="success"):
            return json.dumps({"type": "result", "subtype": subtype, "is_error": True,
                               "result": result})
        self.assertTrue(self.m.login_dead(CLAUDE_LOGGED_OUT_ENVELOPE))
        self.assertTrue(self.m.login_dead(env("Invalid API key · Please run /login")))
        for label, stdout in {
            # reviewer-codex on ailab#1011: an anchor on `result=` inside llm_error_text() still
            # matched this, because that string embeds the model's own text.
            "the literal diagnostic quoted mid-prose": env(
                "The test expects result=Not logged in · Please run /login", "error_max_turns"),
            "the message quoted inside a review": env(
                "This PR documents the Not logged in · Please run /login message."),
            "a review that merely starts with it": env(
                "Not logged in · Please run /login is now parked by reviewbot. " + "x" * 200),
            "a weekly limit": CLAUDE_WEEKLY_ENVELOPE,
            "a fable limit": CLAUDE_FABLE_ENVELOPE,
            "not JSON": "Not logged in · Please run /login",
            "a non-string result": json.dumps({"result": ["Not logged in /login"]}),
        }.items():
            with self.subTest(label=label):
                self.assertFalse(self.m.login_dead(stdout), label)

    def test_the_incident_a_dead_seat_first_in_line_is_parked_and_the_review_still_lands(self):
        now = real_time.time()
        self.m.MODEL_PARKED_UNTIL[("a", "fable")] = now + 3600
        self.m.MODEL_PARKED_UNTIL[("c", "fable")] = now + 3600
        self.m.use_seat("b")
        self.m.subprocess.run = self._runner({"runb"})
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runb", "fable"), ("runa", "opus")], self.runs,
                         "one refused call on the dead seat, then a live seat on the next tier - "
                         "not opus and sonnet on the same dead seat")
        self.assertTrue(self.m.seat_parked("b"))
        self.assertGreater(self.m.SEAT_PARKED_UNTIL["b"], now + self.m.MAX_PARK_S - 60)
        self.assertEqual(("a", "opus"), (self.m.CURRENT_SEAT, self.m.CURRENT_MODEL))

    def test_a_dead_seat_is_not_retried_while_parked(self):
        self.m.subprocess.run = self._runner({"runa"})
        self.m.run_llm("t", "d", "diff")
        self.m.run_llm("t", "d", "diff")
        self.assertEqual([("runa", "fable"), ("runb", "fable"), ("runb", "fable")], self.runs)

    def test_every_seat_logged_out_parks_the_worker_and_consumes_no_attempt(self):
        self.m.subprocess.run = self._runner({"runa", "runb", "runc"})
        head = "b" * 40
        self.m.enqueue("o/r", 1, head, "webhook")
        self.m.review_job = lambda *a: self.m.run_llm("t", "d", "diff")
        self.m.worker_once()
        c = self.m.db()
        state, attempts = c.execute("SELECT state, attempts FROM jobs WHERE head_sha=?",
                                    (head,)).fetchone()
        c.close()
        self.assertEqual("retry", state, "a dead login is not the PR's fault")
        self.assertEqual(0, attempts)
        self.assertEqual(3, len(self.runs), "one call per seat, then the whole worker parks")
        self.assertEqual(0, self.m.seats_available())

    def test_the_park_is_counted_once_per_transition(self):
        self.m.park_dead_login("b", "test")
        self.m.park_dead_login("b", "test")
        c = self.m.db()
        v = c.execute("SELECT v FROM meta WHERE k='seat_parks_total.b'").fetchone()
        c.close()
        self.assertEqual(1.0, float(v[0]))


class DeadLoginProbeTest(unittest.TestCase):
    """The hourly probe parks a seat it can PROVE cannot authenticate, and only that; a later
    probe that answers clears the park without a restart."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = _ladder_module(self.tmp.name, usage_poll_s=3600)
        self.addCleanup(setattr, self.m, "RATE_LIMITED_UNTIL", 0.0)
        self.now = real_time.time()
        self.cli = []

    def _ok(self):
        return {"ok": True, "error": "", "account": {"uuid": "u", "email": "e@x.test"},
                "limits": [{"kind": "weekly_all", "model": "", "percent": 10.0,
                            "resets_at": self.now + 3000, "active": False}],
                "credential": {"source": "login", "expires_at": self.now + 3600}}

    def _failed(self, error, source="login", expires_at=None):
        return {"ok": False, "error": error, "account": {}, "limits": [],
                "credential": {"source": source, "expires_at": expires_at}}

    def _install(self, docs_b):
        served = list(docs_b)

        def probe(seat, timeout=30):
            name = seat["name"] if isinstance(seat, dict) else seat
            if name != "b":
                return self._ok()
            return served.pop(0) if len(served) > 1 else served[0]
        self.m.probe_usage = probe

        def run(args, **kw):
            self.cli.append(args)
            return self.m.subprocess.CompletedProcess(args, 0, "{}", "")
        self.m.subprocess.run = run
        self.addCleanup(setattr, self.m.subprocess, "run", _REAL_RUN)

    def test_no_credential_parks_the_seat_and_a_re_login_unparks_it(self):
        self._install([self._failed(
            "no credential under /home/runb/.claude (oauth-token or .credentials.json)",
            source="none")])
        self.m.poll_usage(self.now)
        self.assertTrue(self.m.seat_parked("b"))
        self.assertNotEqual("b", (self.m.active_choice() or ("",))[0],
                            "the poll's climb must not land on the dead seat")
        self._install([self._ok()])
        self.m.poll_usage(self.now + 3600)
        self.assertFalse(self.m.seat_parked("b", self.now + 3600), "fixed seat back within a poll")

    def test_a_401_the_keepalive_could_not_cure_parks_the_seat(self):
        self._install([self._failed("profile: HTTP 401; usage: HTTP 401",
                                    expires_at=self.now - 100)])
        self.m.poll_usage(self.now)
        self.assertEqual(1, len(self.cli), "the keepalive ran first")
        self.assertTrue(self.m.seat_parked("b"))

    def test_what_a_run_can_still_cure_or_never_breaks_serving_does_not_park(self):
        cases = {
            "a 401 on a login not yet expired (no keepalive tried; a review run will refresh or "
            "fail it)": self._failed("profile: HTTP 401; usage: HTTP 401",
                                     expires_at=self.now + 3600),
            "a token-file seat's 403 - it serves, it is only blind to usage":
                self._failed("profile: HTTP 403; usage: HTTP 403", source="token"),
            "a network blip": self._failed("URLError: <urlopen error timed out>"),
        }
        for label, doc in cases.items():
            with self.subTest(label=label):
                self.m.SEAT_PARKED_UNTIL["b"] = 0.0
                self._install([doc])
                self.m.poll_usage(self.now)
                self.assertFalse(self.m.seat_parked("b"), label)


class ChunkAdapterContractTest(unittest.TestCase):
    """Exercise the real reviewbot -> chunk adapter boundary, rather than a hand-built bot."""

    def test_refresh_errors_do_not_drop_enqueue_and_invalid_policy_cannot_approve(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        bot = load(temporary.name, chunk_review_repos=["o/r"])
        errors = [ValueError("policy drift"), KeyError("head"), TypeError("bad identity"),
                  urllib.error.HTTPError("https://git.invalid", 500, "unavailable", {}, None),
                  urllib.error.URLError("unavailable")]
        for pr, error in enumerate(errors, 1):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(bot, "chunk_call", side_effect=error):
                bot.enqueue("o/r", pr, "a" * 40, "reconcile")
        connection = bot.db()
        try:
            self.assertEqual(len(errors), connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE state='queued'"
            ).fetchone()[0])
        finally:
            connection.close()
        with mock.patch.object(bot, "chunk_call", side_effect=ValueError("policy drift")):
            self.assertIsNone(bot.existing_marker("o/r", 1, "a" * 40))
            self.assertEqual({}, bot.persona_verdicts("o/r", 1, "a" * 40))
        with mock.patch.object(bot, "chunk_call", side_effect=bot.ReviewPaginationError("incomplete")):
            with self.assertRaises(bot.ReviewPaginationError):
                bot.existing_marker("o/r", 1, "a" * 40)

    def test_real_module_dispatches_snapshot_helpers_and_llm(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        profile = {
            "llm_kind": "claude", "llm_model": "m", "llm_fallback_model": "fb",
            "llm_effort": "medium", "llm_models": None,
        }
        bot = load(
            temporary.name, persona="codex", merge_personas=["claude", "codex"],
            chunk_review_repos=["o/r"], chunk_review_policy_epoch="test-policy",
            chunk_review_profiles={
                "codex": dict(profile),
                "claude": dict(profile, llm_model="peer-model"),
            }, max_diff_bytes=4096,
        )
        adapter_dir = str(SRC.parent)
        if adapter_dir not in sys.path:
            sys.path.insert(0, adapter_dir)
        chunk_adapter = importlib.import_module("review_chunk_adapter")
        head = "2" * 40
        data = {
            "state": "open", "draft": False, "title": "Snapshot", "body": "Review it.",
            "user": {"login": "allowed-author"},
            "base": {"repo": {"full_name": "o/r"}, "ref": "main", "sha": "1" * 40},
            "head": {"repo": {"full_name": "o/r"}, "ref": "feature", "sha": head},
        }
        history = []

        def api(path, method="GET", body=None, raw=False, *, with_headers=False):
            if path == "/settings/api":
                return {"max_response_items": 50}
            prefix = "/repos/o/r/pulls/1"
            if path == prefix and method == "GET":
                return copy.deepcopy(data)
            if path.startswith(prefix + "/reviews?") and method == "GET":
                return _review_page(path, copy.deepcopy(history))
            if path == prefix + "/reviews" and method == "POST":
                review = dict(body, id=len(history) + 1,
                              user={"login": "reviewer-" + bot.CFG["persona"]},
                              state=body["event"])
                history.append(review)
                return {"id": review["id"]}
            raise AssertionError(f"Unexpected offline API call: {method} {path}")

        bot.api = api
        bot.pr_ok = mock.Mock(return_value=data)
        bot.run_llm = mock.Mock(return_value={"summary": "Looks coherent.", "findings": []})
        bot.guard_findings = mock.Mock(return_value=[])
        bot.maybe_merge = mock.Mock()
        connection = bot.db()
        connection.execute(
            "INSERT INTO jobs(id,repo,pr,head_sha,state,created,updated) "
            "VALUES(1,'o/r',1,?,'queued',0,0)", (head,)
        )
        connection.commit()
        connection.close()

        # chunk_call constructs the production SimpleNamespace from the imported module's
        # globals. These calls therefore check the actual adapter attribute contract.
        history.append({"id": 1, "state": "PENDING"})
        self.assertFalse(bot.chunk_call("merge_guard", "o/r", 1, head))
        with mock.patch.object(bot, "REVIEW_PAGES_MAX", 0), self.assertRaises(bot.ReviewPaginationError):
            bot.chunk_call("merge_guard", "o/r", 1, head)
        self.assertIsNone(bot.existing_marker("o/r", 1, head))
        self.assertEqual({}, bot.persona_verdicts("o/r", 1, head))
        binding = chunk_adapter.binding(bot.SimpleNamespace(**bot.__dict__), "o/r", 1, data)
        raw = (b"diff --git a/src/example.py b/src/example.py\n"
               b"index 1111111..2222222 100644\n"
               b"--- a/src/example.py\n+++ b/src/example.py\n"
               b"@@ -1 +1 @@\n-old\n+new\n")
        plan = chunk_adapter.chunks.make_plan(binding, "3" * 40, raw, part_bytes=4096)
        with mock.patch.object(chunk_adapter, "load_plan", return_value=plan):
            state, _, _ = bot.review_job(1, "o/r", 1, head)
        self.assertEqual("waiting", state)
        self.assertEqual(0, bot.run_llm.call_count)

        peer = {"binding": binding, "snapshot": plan["id"],
                "merge_base": plan["merge_base"], "raw_sha256": plan["raw_sha256"],
                "persona": "claude", "stage": "ready"}
        token = base64.urlsafe_b64encode(chunk_adapter.chunks.canonical(peer)).decode().rstrip("=")
        history.append({"id": len(history) + 1, "body": "<!-- review-bot:chunks:v1 " + token + " -->",
                        "commit_id": head, "user": {"login": "reviewer-claude"},
                        "state": "COMMENT"})
        with mock.patch.object(chunk_adapter, "load_plan", return_value=plan):
            state, _, _ = bot.review_job(1, "o/r", 1, head)
        self.assertEqual("progress", state)
        bot.run_llm.assert_called_once()


CARRY_DIFF = PLAIN_DIFF
CARRY_DIFF_2 = (
    b"diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
    b"@@ -1,1 +1,1 @@\n-a = 1\n+a = 3\n")
FINDING = {"path": "src/x.py", "side": "NEW", "line": 1, "severity": "important",
           "confidence": "high", "body": "this breaks callers"}


class CarryCleanVerdictTest(unittest.TestCase):
    """Feature A of plans/2026-11-12-reviewbot-carry-and-fair-queue-plan.md: a head whose PR diff is
    byte-identical to the diff this persona last reviewed clean gets the clean verdict again without
    an LLM run. Driven end to end through enqueue() -> worker_once() -> review_job() -> post_review()
    against a fake Gitea that keeps the reviews it is sent, so the DB rows, the Gitea history and the
    posted bodies are all the real ones. Every negative case is a way a carry could approve what the
    persona never approved."""

    A, B, C, X = "a" * 40, "b" * 40, "c" * 40, "e" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.diffs, self.reviews, self.posts, self.llm_calls, self.logs = {}, [], [], [], []
        self.findings, self.head, self.post_fails, self.page_size = [], None, False, 50
        self.during_llm = None
        self.m = self._load(carry_clean_verdicts=True)

    def _load(self, **overrides):
        m = load(self.tmp.name, **overrides)
        m.api = self._api
        m.maybe_merge = lambda repo, pr: None
        m.run_llm = self._llm
        m.log = lambda *a: self.logs.append(" ".join(str(x) for x in a))
        self.m = m
        return m

    def _llm(self, title, desc, diff, rubric=""):
        self.llm_calls.append(diff)
        if self.during_llm:
            self.during_llm()               # something happens while the model runs
            self.during_llm = None
        return {"summary": "looks fine", "findings": [dict(f) for f in self.findings]}

    def _api(self, path, method="GET", body=None, raw=False, *, with_headers=False):
        if path == "/settings/api":
            return {"max_response_items": self.page_size}
        if method == "POST" and path == "/repos/o/r/pulls/5/reviews":
            if self.post_fails:
                raise urllib.error.URLError("timed out")
            rid = 1000 + len(self.reviews)
            self.reviews.append({"id": rid, "body": body["body"], "state": body["event"],
                                 "user": {"login": "reviewer-test"}, "commit_id": body["commit_id"]})
            self.posts.append(body)
            return {"id": rid}
        if path == "/repos/o/r/pulls/5":
            return {"state": "open", "draft": False, "head": {"sha": self.head},
                    "user": {"login": "someone"}, "title": "t", "body": "", "merge_base": "f" * 40}
        if path == "/repos/o/r/pulls/5.diff":
            self.assertTrue(raw)
            return self.diffs[self.head]
        if path.startswith("/repos/o/r/pulls/5/reviews?"):
            return _review_page(path, self.reviews, self.page_size)
        self.fail(f"unexpected call {method} {path}")

    def _run(self, head, diff, findings=()):
        """One review of `head` through the real queue and worker."""
        self.head, self.diffs[head], self.findings = head, diff, list(findings)
        self.m.enqueue("o/r", 5, head, "webhook")
        self.assertIsNotNone(self.m.worker_once())
        return self._row(head)

    def _row(self, head):
        c = self.m.db()
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM jobs WHERE head_sha=? ORDER BY id DESC LIMIT 1",
                        (head,)).fetchone()
        c.close()
        return dict(row)

    def _other(self, login, head, verdict, rid):
        return {"id": rid, "body": "x\n\n" + f"<!-- review-bot:v1 persona={login[9:]} head={head} "
                f"verdict={verdict} -->", "user": {"login": login}, "state": "COMMENT",
                "commit_id": head}

    def test_lone_private_draft_allows_review_and_post(self):
        self.reviews.append({"id": 1, "state": "PENDING"})
        row = self._run(self.A, CARRY_DIFF)
        self.assertEqual(("done", "clean"), (row["state"], row["verdict"]))
        self.assertEqual(1, len(self.llm_calls))
        self.assertEqual(1, len(self.posts))

    def test_incomplete_worker_reads_retry_then_quarantine_without_posting(self):
        self._load(carry_clean_verdicts=False, max_attempts=2)
        # With empty history each check makes one request. Fail that same check on both attempts.
        for head, stage, fail_at in ((self.A, "initial marker", 1), (self.B, "convergence", 2),
                                     (self.C, "pre-post marker", 3)):
            with self.subTest(stage=stage):
                self.llm_calls.clear()
                checks = 0

                def api(path, *args, **kwargs):
                    nonlocal checks
                    if "/reviews?" in path:
                        checks += 1
                        if checks == fail_at:
                            return {}, {"X-Total-Count": "0"}
                    return self._api(path, *args, **kwargs)

                with mock.patch.object(self.m, "api", side_effect=api):
                    row = self._run(head, CARRY_DIFF)
                    self.assertEqual(("retry", 1), (row["state"], row["attempts"]))
                    self.assertIn("page 1 is not a list", row["note"])
                    checks = 0
                    with mock.patch("time.time", return_value=row["next_at"] + 1):
                        self.assertEqual(row["id"], self.m.worker_once())
                row = self._row(head)
                self.assertEqual(("quarantined", 2), (row["state"], row["attempts"]))
                self.assertIn("page 1 is not a list", row["note"])
                self.assertIsNone(row["review_id"])
                self.assertEqual(2 if fail_at == 3 else 0, len(self.llm_calls))
                self.assertEqual([], self.posts)

    # --- the carry --------------------------------------------------------------------------

    def test_an_identical_diff_is_carried_without_running_the_model(self):
        a = self._run(self.A, CARRY_DIFF)
        self.assertEqual(("done", "clean", "full"), (a["state"], a["verdict"], a["coverage"]))
        self.assertTrue(str(a["diff_digest"]).startswith("sha256:"))
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(1, len(self.llm_calls), "the model must not run for the carried head")
        self.assertEqual(("done", "clean", "full", self.A),
                         (b["state"], b["verdict"], b["coverage"], b["carried_from"]))
        self.assertEqual(a["diff_digest"], b["diff_digest"])
        post = self.posts[-1]
        self.assertEqual(("APPROVED", self.B, []), (post["event"], post["commit_id"], post["comments"]))
        self.assertIn(f"Carried forward from {self.A[:9]}", post["body"])
        self.assertTrue(post["body"].endswith(
            f"<!-- review-bot-carried: from={self.A} -->\n" + self.m.review_marker(self.B, "clean")))
        # The marker is the canonical one, authenticated like any other review's.
        m = self.m.marker_of({"body": post["body"], "user": {"login": "reviewer-test"}})
        self.assertEqual(("test", self.B, "clean"), m.groups())
        self.assertEqual(1.0, _exported(self.m)['reviewbot_reviews_carried_total{persona="test"}'])
        self.assertIn(f"reviewed o/r#5 @ {self.B[:9]}: carried clean from {self.A[:9]} (diff unchanged)",
                      self.logs)

    def test_a_carried_head_does_not_advance_the_review_round(self):
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF)
        self._run(self.X, CARRY_DIFF)
        self.assertEqual(1, len(self.llm_calls))
        self.assertEqual(2, self.m.review_round("o/r", 5),
                         "one real reading; two carries must not buy the round-3 ladder")

    def test_a_chain_names_the_head_the_model_actually_read(self):
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF)
        c = self._run(self.C, CARRY_DIFF)
        self.assertEqual(self.A, c["carried_from"])
        self.assertIn(f"<!-- review-bot-carried: from={self.A} -->", self.posts[-1]["body"])

    def test_flag_off_runs_the_model_again(self):
        self._load()                                  # BASE_CFG: no carry_clean_verdicts
        self._run(self.A, CARRY_DIFF)
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertIsNone(b["carried_from"])
        self.assertNotIn("review-bot-carried", self.posts[-1]["body"])
        self.assertTrue(str(b["diff_digest"]).startswith("sha256:"),
                        "the fingerprint is stored with the flag off, so turning it on finds sources")

    def test_findings_are_never_carried(self):
        a = self._run(self.A, CARRY_DIFF, findings=[FINDING])
        self.assertEqual("findings", a["verdict"])
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any("no clean review of an identical diff" in line for line in self.logs),
                        self.logs)

    def test_a_changed_diff_is_reviewed(self):
        self._run(self.A, CARRY_DIFF)
        b = self._run(self.B, CARRY_DIFF_2)
        self.assertEqual(2, len(self.llm_calls))
        self.assertIsNone(b["carried_from"])
        self.assertTrue(any("no clean review of an identical diff" in line for line in self.logs))

    def test_a_later_finding_outranks_an_older_clean_review_of_the_same_diff(self):
        """A clean, B findings (perhaps about code A already had), C reverts to A's diff: the
        persona's latest word is the finding, so C is read again."""
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF_2, findings=[FINDING])
        c = self._run(self.C, CARRY_DIFF)
        self.assertEqual(3, len(self.llm_calls))
        self.assertIsNone(c["carried_from"])

    def test_a_finding_that_never_reached_gitea_still_vetoes(self):
        """B's findings POST failed (ambiguous -> quarantined), so Gitea's latest review of ours is
        still A's clean one. Our own record of the finding must veto the carry."""
        self._run(self.A, CARRY_DIFF)
        self.post_fails = True
        b = self._run(self.B, CARRY_DIFF_2, findings=[FINDING])
        self.assertEqual(("quarantined", "findings"), (b["state"], b["verdict"]))
        self.post_fails = False
        c = self._run(self.C, CARRY_DIFF)
        self.assertEqual(3, len(self.llm_calls))
        self.assertIsNone(c["carried_from"])
        self.assertTrue(any(f"later review findings at {self.B[:9]}" in line for line in self.logs))

    def test_an_earlier_finding_at_this_very_head_vetoes(self):
        """An earlier attempt at THIS head reached a finding whose POST did not land; the operator
        --requeue --force'd it. A carry must not answer that with a clean verdict."""
        self._run(self.A, CARRY_DIFF)
        # What that earlier attempt left behind: post_review() records the verdict on entering
        # `posting`, and the POST's ambiguous failure quarantined the row.
        self.head, self.diffs[self.B] = self.B, CARRY_DIFF
        now = real_time.time()
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,verdict,coverage,note,"
                  "verdict_seq) VALUES('o/r',5,?,'quarantined',?,?,'findings','full',"
                  "'ambiguous POST: timed out',(SELECT MAX(verdict_seq) FROM jobs)+1)",
                  (self.B, now, now))
        c.commit()
        c.close()
        self.assertEqual(0, self.m.requeue("o/r", 5, force=True))
        self.assertIsNotNone(self.m.worker_once())
        self.assertEqual(2, len(self.llm_calls), "the requeued head must be read, not carried")
        self.assertTrue(any(f"later review findings at {self.B[:9]}" in line for line in self.logs))

    def test_later_means_the_order_verdicts_were_produced_not_queued(self):
        """codex, plan round 2: A (queued first, lower row id) fails and waits in retry; B reviews
        clean; the PR returns to A, whose retry now produces a finding that never lands; C carries
        B's diff. Gitea's latest review of ours is still B's clean one and A's row id is LOWER than
        B's - only the production order (verdict_seq) shows the finding is the later word."""
        now = real_time.time()
        c = self.m.db()
        # A is RUNNING when B arrives, so enqueue() does not supersede it ...
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated) "
                  "VALUES('o/r',5,?,'running',?,?)", (self.A, now - 60, now - 60))
        c.commit()
        c.close()
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual("clean", b["verdict"])
        a_id = self._row(self.A)["id"]
        self.assertLess(a_id, b["id"])
        # ... then fails into retry; the PR is force-pushed back to A and A's retry comes due.
        self.head, self.diffs[self.A], self.findings = self.A, CARRY_DIFF_2, [FINDING]
        c = self.m.db()
        c.execute("UPDATE jobs SET state='retry', attempts=1, next_at=0 WHERE id=?", (a_id,))
        c.commit()
        c.close()
        self.post_fails = True
        self.assertEqual(a_id, self.m.worker_once())
        self.assertEqual(("quarantined", "findings"), (self._row(self.A)["state"], self._row(self.A)["verdict"]))
        self.post_fails = False
        c = self._run(self.C, CARRY_DIFF)
        self.assertEqual(3, len(self.llm_calls))
        self.assertIsNone(c["carried_from"])
        self.assertTrue(any(f"later review findings at {self.A[:9]}" in line for line in self.logs))

    def test_a_finding_without_a_sequence_still_vetoes_when_it_is_newer(self):
        """codex, implementation review round 2: code that predates verdict_seq (a rollback) writes
        a finding with NULL sequence. If it is newer than the source, it must still veto; one from
        before the source (pre-deploy history) must not block the PR's carries forever."""
        a = self._run(self.A, CARRY_DIFF)
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,verdict,coverage,note) "
                  "VALUES('o/r',5,?,'done',?,?,'findings','full','pre-deploy')",
                  (self.X, a["updated"] - 7200, a["updated"] - 3600))
        c.commit()
        c.close()
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(self.A, b["carried_from"], "an OLDER sequence-less finding does not veto")
        c = self.m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,verdict,coverage,note) "
                  "VALUES('o/r',5,?,'quarantined',?,?,'findings','full','ambiguous POST: x')",
                  (self.X[:39] + "1", real_time.time(), real_time.time()))
        c.commit()
        c.close()
        c2 = self._run(self.C, CARRY_DIFF)
        self.assertIsNone(c2["carried_from"], "a NEWER sequence-less finding vetoes")
        self.assertEqual(2, len(self.llm_calls))

    def test_a_legacy_overwrite_of_a_sequenced_row_still_vetoes(self):
        """reviewer-codex on ailab#1731: during a rollback, pre-sequence post_review() re-reviews a
        row that ALREADY has a verdict_seq - it writes verdict and `updated`, and leaves the old
        sequence. After the redeploy that finding must still veto a carry from a newer source."""
        b = self._run(self.B, CARRY_DIFF_2)                  # sequenced, older
        c = self._run(self.C, CARRY_DIFF)                    # the clean source, sequence higher
        self.assertLess(b["verdict_seq"], c["verdict_seq"])
        db = self.m.db()
        # The legacy UPDATE (3a13ab3b post_review) entering `posting`, then its POST failing.
        db.execute("UPDATE jobs SET state='posting', verdict='findings', coverage='full', updated=? "
                   "WHERE id=?", (real_time.time(), b["id"]))
        db.execute("UPDATE jobs SET state='quarantined', note='ambiguous POST: x', updated=? "
                   "WHERE id=?", (real_time.time(), b["id"]))
        db.commit()
        db.close()
        d = self._run(self.X, CARRY_DIFF)
        self.assertIsNone(d["carried_from"])
        self.assertTrue(any(f"later review findings at {self.B[:9]}" in line for line in self.logs))

    def test_rediscovery_reads_the_complete_history(self):
        """reviewer-claude on ailab#1731: the review being rediscovered is the newest at its head -
        exactly the one a truncated listing (ten pages, or a server-capped page size) drops."""
        self.page_size = 30  # B's carried review will be on page 2.
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF)                        # carried; its review is the newest
        b = self._row(self.B)
        self.reviews[:0] = [self._other("reviewer-codex", self.A, "clean", 100 + i) for i in range(40)]
        db = self.m.db()
        db.execute("UPDATE jobs SET carried_from=NULL WHERE id=?", (b["id"],))
        db.commit()
        db.close()
        self.assertTrue(self.m.record_rediscovered_carry(b["id"], "o/r", 5, self.B))
        self.assertEqual(self.A, self._row(self.B)["carried_from"])

    def test_an_unreadable_rediscovery_completes_but_is_not_counted(self):
        """codex, implementation review round 2: if the second read fails, a plain completion would
        leave a countable row for a carry. reviewer-claude on ailab#1731: a retry loops forever on a
        history that stays unreadable. So the job completes, as it always has, with the row marked
        `unread` - not a counted round."""
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF)
        c = self.m.db()
        c.execute("DELETE FROM jobs WHERE head_sha=?", (self.B,))   # the restored database
        c.commit()
        c.close()
        api, calls = self.m.api, []

        def flaky(path, method="GET", body=None, raw=False, *, with_headers=False):
            if "/reviews?" in path and method == "GET":
                calls.append(path)
                if len(calls) >= 2:                  # rediscovery's own read, and for good
                    raise urllib.error.URLError("reset")
            return api(path, method, body, raw, with_headers=with_headers)
        self.m.api = flaky
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(("done", 0, "unread", None),
                         (b["state"], b["attempts"], b["verdict"], b["carried_from"]))
        self.assertIn("provenance unread", b["note"])
        self.assertIsNone(self.m.worker_once(), "nothing left to retry")
        self.assertEqual(2, self.m.review_round("o/r", 5), "A is counted, the unread B is not")

    def test_a_rediscovered_carried_review_keeps_its_provenance(self):
        """codex, plan round 2: a job that finds our carried review already at its head (a database
        restored from before the carry) must not count that head as a reading."""
        self._run(self.A, CARRY_DIFF)
        self._run(self.B, CARRY_DIFF)
        c = self.m.db()
        c.execute("DELETE FROM jobs WHERE head_sha=?", (self.B,))   # the restored database
        c.commit()
        c.close()
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(("done", "marker already present", self.A),
                         (b["state"], b["note"], b["carried_from"]))
        self.assertEqual(1, len(self.llm_calls))
        self.assertEqual(2, self.m.review_round("o/r", 5))

    def test_a_finding_overtaken_by_a_push_before_posting_still_vetoes(self):
        """codex, implementation review: the model reached a finding at B, then the head moved
        before the POST. The finding was never posted, but it is this persona's latest reading."""
        self._run(self.A, CARRY_DIFF)

        def push():
            self.head = self.X
            self.diffs[self.X] = CARRY_DIFF_2
        self.during_llm = push
        b = self._run(self.B, CARRY_DIFF_2, findings=[FINDING])
        self.assertEqual(("superseded", "findings"), (b["state"], b["verdict"]))
        self.assertIsNotNone(b["verdict_seq"])
        c = self._run(self.C, CARRY_DIFF)
        self.assertIsNone(c["carried_from"])
        self.assertTrue(any(f"later review findings at {self.B[:9]}" in line for line in self.logs))

    def test_a_finding_held_by_disabled_posting_still_vetoes(self):
        self._run(self.A, CARRY_DIFF)
        flag = pathlib.Path(self.m.CFG["posting_disable_flag"])
        self.during_llm = lambda: flag.write_text("", encoding="utf-8")
        b = self._run(self.B, CARRY_DIFF_2, findings=[FINDING])
        self.assertEqual(("retry", "findings"), (b["state"], b["verdict"]))
        flag.unlink()
        c = self._run(self.C, CARRY_DIFF)
        self.assertIsNone(c["carried_from"])
        self.assertEqual(3, len(self.llm_calls))

    def test_a_carried_review_that_lands_at_the_final_check_keeps_its_provenance(self):
        """codex, implementation review: our carried review appears between the entry check and
        the final pre-POST check; the job completes on it and must not count as a reading."""
        self._run(self.A, CARRY_DIFF)

        def carried_lands():
            self.reviews.append({"id": 8000, "user": {"login": "reviewer-test"}, "state": "APPROVED",
                                 "commit_id": self.B,
                                 "body": f"x\n\n<!-- review-bot-carried: from={self.A} -->\n"
                                         + self.m.review_marker(self.B, "clean")})
        self.during_llm = carried_lands
        b = self._run(self.B, CARRY_DIFF_2)
        self.assertEqual(("done", "marker appeared before post", self.A),
                         (b["state"], b["note"], b["carried_from"]))
        self.assertEqual(2, self.m.review_round("o/r", 5))

    def test_our_latest_review_without_a_readable_marker_stops_the_carry(self):
        """A chunk-lane marker (or any future marker version) by our account is a review this code
        cannot read; it must stop the carry, not be looked past to an older clean one."""
        self._run(self.A, CARRY_DIFF)
        self.reviews.append({"id": 9000, "user": {"login": "reviewer-test"}, "state": "COMMENT",
                             "commit_id": self.X, "body": "Complete-review snapshot ...\n\n"
                                                          "<!-- review-bot:v2 opaque -->"})
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any("our latest review carries no verdict marker" in line for line in self.logs))

    def test_a_pr_reviewed_through_the_chunk_lane_is_never_carried(self):
        a = self._run(self.A, CARRY_DIFF)
        c = self.m.db()
        c.execute("CREATE TABLE IF NOT EXISTS chunk_jobs(job INTEGER PRIMARY KEY, binding TEXT NOT NULL)")
        c.execute("INSERT INTO chunk_jobs VALUES(?,'b')", (a["id"],))
        c.commit()
        c.close()
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any("reviewed through the chunk lane" in line for line in self.logs))

    def test_a_failed_carry_post_is_an_ambiguous_quarantine_with_its_provenance(self):
        self._run(self.A, CARRY_DIFF)
        self.post_fails = True
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual("quarantined", b["state"])
        self.assertTrue(b["note"].startswith("ambiguous POST"))
        self.assertEqual((self.A, "clean"), (b["carried_from"], b["verdict"]))
        self.assertEqual(0.0, _exported(self.m)['reviewbot_reviews_carried_total{persona="test"}'])

    def test_a_binary_section_is_never_carried(self):
        """git names a binary file only by abbreviated blob hashes, which an author can grind a
        collision for: identical bytes would not mean identical content."""
        diff = CARRY_DIFF + _binsec("assets/logo.png")
        a = self._run(self.A, diff)
        self.assertEqual("clean", a["verdict"], "an extension-excluded binary does not cap the verdict")
        b = self._run(self.B, diff)
        self.assertEqual(2, len(self.llm_calls))
        self.assertIsNone(b["carried_from"])
        self.assertTrue(any("binary section" in line for line in self.logs))

    def test_partial_coverage_now_is_never_carried(self):
        self._run(self.A, CARRY_DIFF)
        fp = self.m.review_fingerprint(CARRY_DIFF)
        self.assertEqual((None, "coverage partial"),
                         self.m.carry_source("o/r", 5, self.B, fp, CARRY_DIFF, "partial"))

    def test_a_policy_or_code_change_between_heads_is_reviewed(self):
        """Same bytes, different reviewed input: an exclusion added or removed since the source
        changes what the model reads. CARRY_EPOCH binds the policy keys and this file's bytes."""
        self._run(self.A, CARRY_DIFF)
        self._load(carry_clean_verdicts=True, exclude_globs=["docs/*"])     # same database
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.m.CARRY_EPOCH = "another build of reviewbot.py"
        self._run(self.C, CARRY_DIFF)
        self.assertEqual(3, len(self.llm_calls))

    def test_the_epoch_covers_the_source_bytes_and_the_policy_keys(self):
        import hashlib
        policy = json.dumps({k: self.m.CFG.get(k) for k in self.m.CARRY_POLICY_KEYS}, sort_keys=True)
        self.assertEqual(hashlib.sha256(SRC.read_bytes() + b"\0" + policy.encode()).hexdigest(),
                         self.m.CARRY_EPOCH)
        for key in ("exclude_globs", "doc_globs", "max_diff_bytes", "guarded_paths",
                    "unattended_authors", "pin_authors", "dependency_authors"):
            self.assertIn(key, self.m.CARRY_POLICY_KEYS)

    def test_no_epoch_means_no_carry(self):
        self._run(self.A, CARRY_DIFF)
        self.m.CARRY_EPOCH = None
        b = self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertIsNone(b["diff_digest"])

    def test_our_latest_review_is_found_beyond_ten_pages(self):
        """A newer finding of ours on page 11 must still win."""
        self._run(self.A, CARRY_DIFF)
        self.reviews += [self._other("reviewer-codex", self.A, "clean", 2000 + i) for i in range(520)]
        self.reviews.append(self._other("reviewer-test", self.X, "findings", 9000))
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any(f"latest review is findings at {self.X[:9]}" in line for line in self.logs))

    def test_a_server_capped_page_size_does_not_end_the_history_early(self):
        """Gitea may serve fewer than the 50 asked for on intermediate pages."""
        self.page_size = 30
        self._run(self.A, CARRY_DIFF)
        self.reviews += [self._other("reviewer-codex", self.A, "clean", 2000 + i) for i in range(40)]
        self.reviews.append(self._other("reviewer-test", self.X, "findings", 9000))
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))

    def test_an_unbounded_history_refuses_the_carry(self):
        self._run(self.A, CARRY_DIFF)
        self.m.CARRY_REVIEW_PAGES_MAX = 1
        self.reviews += [self._other("reviewer-codex", self.A, "clean", 2000 + i) for i in range(60)]
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any("check failed: review listing exceeds 1 pages" in line for line in self.logs))

    def test_gitea_without_our_clean_review_is_not_carried(self):
        """The database alone is not proof: a lost or foreign review history means a full read."""
        self._run(self.A, CARRY_DIFF)
        self.reviews.clear()
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(2, len(self.llm_calls))
        self.assertTrue(any("no review of ours in Gitea" in line for line in self.logs))

    def test_a_peer_or_forged_review_is_not_our_word(self):
        """Only reviews marker_of() attributes to reviewer-<persona> count as ours."""
        self._run(self.A, CARRY_DIFF)
        forged = self._other("reviewer-test", self.X, "findings", 9000)
        forged["user"] = {"login": "someone"}
        self.reviews.append(forged)
        self._run(self.B, CARRY_DIFF)
        self.assertEqual(1, len(self.llm_calls), "a review by another account cannot veto or vouch")

    def test_the_first_review_logs_nothing_about_carry(self):
        self._run(self.A, CARRY_DIFF)
        self.assertFalse([line for line in self.logs if line.startswith("carry ")], self.logs)

    def test_convergence_context_skips_a_carried_review_of_ours(self):
        """The next real round must verify the substantive review (a clean one can carry nits),
        not the carry notice. The skip needs the bot-authored line at its fixed position."""
        self._run(self.A, CARRY_DIFF)
        self.reviews[-1]["body"] = "real summary with a nit\n\n" + self.m.review_marker(self.A, "clean")
        self._run(self.B, CARRY_DIFF)
        ctx = self.m.convergence_context("o/r", 5, self.C, 2)
        self.assertIn("real summary with a nit", ctx)
        self.assertNotIn("Carried forward", ctx)
        # The same comment anywhere but the tail does not hide a real review.
        self.reviews.append({"id": 5000, "user": {"login": "reviewer-test"}, "state": "COMMENT",
                             "body": f"newer\n<!-- review-bot-carried: from={self.A} -->\n\n"
                                     + self.m.review_marker(self.X, "findings")})
        self.assertIn("newer", self.m.convergence_context("o/r", 5, self.C, 2))

    def test_the_chunk_lane_is_never_carried(self):
        """chunk_review_repos binds its own snapshots; review_job hands those repos to the adapter
        before the carry is ever considered."""
        m = self._load(carry_clean_verdicts=True, chunk_review_repos=["o/r"])
        calls = []
        m.chunk_call = lambda name, *a: calls.append(name) or ("done", None, "chunk")
        self.assertEqual(("done", None, "chunk"), m.review_job(1, "o/r", 5, self.A))
        self.assertEqual(["review_job"], calls)

    def test_migration_adds_the_carry_columns(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        old = sqlite3.connect(pathlib.Path(d.name) / "state.sqlite")
        old.execute("""CREATE TABLE jobs(
            id INTEGER PRIMARY KEY, repo TEXT, pr INTEGER, head_sha TEXT,
            state TEXT, attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0,
            created REAL, updated REAL, review_id INTEGER, note TEXT)""")
        old.execute("INSERT INTO jobs(repo,pr,head_sha,state) VALUES('o/r',1,'c','done')")
        old.commit()
        old.close()
        m = load(d.name)
        c = m.db()
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        self.assertTrue({"diff_digest", "carried_from", "verdict_seq"} <= cols)
        self.assertEqual((None, None, None), c.execute(
            "SELECT diff_digest,carried_from,verdict_seq FROM jobs").fetchone())
        c.close()


class FairQueueTest(unittest.TestCase):
    """Feature B of plans/2026-11-12-reviewbot-carry-and-fair-queue-plan.md: queue_policy=fair
    serves repositories round-robin (least recently claimed first, then the repo's oldest eligible
    job) instead of the globally oldest job. Every FIFO guarantee is re-asserted under it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.order, self.logs = [], []

    def _load(self, **overrides):
        m = load(self.tmp.name, repos=["o/a", "o/b", "o/c"], **overrides)
        m.review_job = lambda jid, repo, pr, head: (self.order.append(f"{repo[2:]}{pr}"),
                                                    ("done", 1, "ok"))[1]
        m.log = lambda *a: self.logs.append(" ".join(str(x) for x in a))
        return m

    def _add(self, m, repo, pr, created, state="queued", next_at=0.0, head=None):
        c = m.db()
        c.execute("INSERT INTO jobs(repo,pr,head_sha,state,created,updated,next_at) "
                  "VALUES(?,?,?,?,?,?,?)", (repo, pr, head or f"{pr:040x}", state, created, created,
                                            next_at))
        c.commit()
        c.close()

    def _drain(self, m):
        while m.worker_once() is not None:
            pass
        return self.order

    def _backlog(self, m):
        for pr, created in ((1, 100.0), (2, 101.0), (3, 102.0)):
            self._add(m, "o/a", pr, created)
        self._add(m, "o/b", 1, 103.0)

    def test_fifo_is_the_code_default(self):
        m = self._load()
        self.assertEqual("fifo", m.queue_policy())
        self._backlog(m)
        self.assertEqual(["a1", "a2", "a3", "b1"], self._drain(m))

    def test_fair_serves_the_waiting_repository_next(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self.assertEqual(["a1", "b1", "a2", "a3"], self._drain(m))

    def test_three_repositories_rotate(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self._add(m, "o/c", 1, 104.0)
        self._add(m, "o/b", 2, 105.0)
        self.assertEqual(["a1", "b1", "c1", "a2", "b2", "a3"], self._drain(m))

    def test_a_repository_with_nothing_eligible_is_not_waited_for(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        c = m.db()
        c.execute("UPDATE jobs SET next_at=? WHERE repo='o/b'", (real_time.time() + 3600,))
        c.commit()
        c.close()
        self.assertEqual(["a1", "a2", "a3"], self._drain(m))

    def test_the_rotation_survives_a_restart(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        m.worker_once()                                   # a1
        m2 = self._load(queue_policy="fair")              # a fresh process on the same database
        m2.worker_once()
        self.assertEqual(["a1", "b1"], self.order)

    def test_the_served_sequence_is_compared_as_a_number(self):
        """meta.v is TEXT: compared as strings, "10" < "9" would serve the same repo twice."""
        m = self._load(queue_policy="fair")
        for i in range(8):
            self._add(m, "o/a", i + 1, 100.0 + i)
            self._add(m, "o/b", i + 1, 200.0 + i)
        self.assertEqual([x for i in range(8) for x in (f"a{i + 1}", f"b{i + 1}")], self._drain(m))

    def test_the_park_still_holds_every_job(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        m.RATE_LIMITED_UNTIL = real_time.time() + 600
        self.assertIsNone(m.worker_once())
        self.assertEqual([], self.order)
        c = m.db()
        self.assertIsNone(c.execute("SELECT v FROM meta WHERE k='queue_served_seq'").fetchone())
        c.close()

    def test_only_queued_and_retry_are_claimable(self):
        m = self._load(queue_policy="fair")
        for pr, state in ((1, "quarantined"), (2, "superseded"), (3, "done"), (4, "running")):
            self._add(m, "o/b", pr, 50.0 + pr, state=state)
        self._add(m, "o/a", 1, 100.0)
        self._add(m, "o/c", 1, 101.0, state="retry")
        self.assertEqual(["a1", "c1"], self._drain(m))

    def test_a_requeued_quarantine_joins_the_rotation(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self._add(m, "o/c", 7, 50.0, state="quarantined")
        m.worker_once()                                   # a1
        c = m.db()
        c.execute("UPDATE jobs SET note='attempts exhausted: x' WHERE repo='o/c'")
        c.commit()
        c.close()
        self.assertEqual(0, m.requeue("o/c", 7))
        # c and b were never served; c's job is the older of the two, so c goes first.
        self.assertEqual(["a1", "c7", "b1", "a2", "a3"], self._drain(m))

    def test_an_older_head_back_in_retry_beside_a_newer_one_is_still_claimable(self):
        """enqueue() leaves a RUNNING head alone, so a failed older head can sit in `retry` next to
        its PR's newer queued head; both stay claimable, as under FIFO."""
        m = self._load(queue_policy="fair")
        self._add(m, "o/a", 1, 100.0, state="retry", head="1" * 40)
        self._add(m, "o/a", 1, 101.0, head="2" * 40)
        self.assertEqual(["a1", "a1"], self._drain(m))

    def test_an_active_chunk_snapshot_keeps_the_worker(self):
        """codex, plan round 2: a chunk review binds its snapshot to the base sha and requeues
        itself after every part. Rotating other repos in between gives the base time to move and
        restart it; a job holding a chunk_jobs receipt continues first, as it did under FIFO."""
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self._add(m, "o/c", 9, 104.0)
        parts = iter([("progress", None, "part 1"), ("progress", None, "part 2"), ("done", 1, "final")])

        def review_job(jid, repo, pr, head):
            self.order.append(f"{repo[2:]}{pr}")
            return next(parts) if repo == "o/c" else ("done", 1, "ok")
        m.review_job = review_job
        # c9 STARTS in its turn; once a part is persisted it runs to the end.
        self.assertEqual(["a1", "b1", "c9", "c9", "c9", "a2", "a3"], self._drain(m))

    def test_only_persisted_progress_keeps_the_worker(self):
        """codex, implementation review rounds 1-2: neither a chunk receipt nor queued+next_at=0
        is activity. A job waiting for the peer's handshake, or re-queued by a refresh, --requeue
        or startup recovery, (re)starts work and takes its turn - several of them could otherwise
        hold the worker indefinitely. Only the claim-cleared chunk_progress flag counts."""
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self._add(m, "o/c", 9, 104.0)                       # queued, next_at=0, like a refresh
        c = m.db()
        cid = c.execute("SELECT id FROM jobs WHERE repo='o/c'").fetchone()[0]
        c.execute("CREATE TABLE IF NOT EXISTS chunk_jobs(job INTEGER PRIMARY KEY, binding TEXT NOT NULL)")
        c.execute("INSERT INTO chunk_jobs VALUES(?,'b')", (cid,))
        c.commit()
        c.close()
        self.assertEqual(["a1", "b1", "c9", "a2", "a3"], self._drain(m))
        # A crash mid-part: the claim cleared the flag, so recovery does not jump the queue.
        m2 = self._load(queue_policy="fair")
        self.order.clear()
        self._add(m2, "o/a", 4, 200.0)
        self._add(m2, "o/c", 10, 201.0)
        m2.review_job = lambda jid, repo, pr, head: (self.order.append(f"{repo[2:]}{pr}"),
                                                     ("progress", None, "part"))[1]
        self.assertIsNotNone(m2.worker_once())               # c10 (c served least recently)
        c = m2.db()
        self.assertEqual(1, c.execute("SELECT chunk_progress FROM jobs WHERE pr=10").fetchone()[0])
        c.close()

        def host_dies(jid, repo, pr, head):
            raise KeyboardInterrupt                          # not an Exception: the row stays running
        m2.review_job = host_dies
        with self.assertRaises(KeyboardInterrupt):
            m2.worker_once()                                 # c10 again: a part was just persisted
        c = m2.db()
        self.assertEqual(("running", 0), c.execute(
            "SELECT state, chunk_progress FROM jobs WHERE pr=10").fetchone(), "the claim cleared it")
        self.assertEqual((0, 1), m2.recover_startup_jobs(c))
        c.commit()
        c.close()
        m2.review_job = lambda jid, repo, pr, head: (self.order.append(f"{repo[2:]}{pr}"),
                                                     ("done", 1, "ok"))[1]
        self._drain(m2)
        self.assertEqual(["c10", "a4", "c10"], self.order)

    def test_a_malformed_stamp_cannot_kill_the_worker(self):
        """meta is plain text; "inf" would raise OverflowError out of the claim, past every
        handler, and end the only worker thread."""
        m = self._load(queue_policy="fair")
        c = m.db()
        for v in ("inf", "nan", "abc", "1e400"):
            c.execute("INSERT OR REPLACE INTO meta VALUES('t',?)", (v,))
            self.assertEqual(0, m._meta_int(c, "t"), v)
        for v, want in (("12", 12), ("12.0", 12), (str(2 ** 62), 2 ** 62)):
            c.execute("INSERT OR REPLACE INTO meta VALUES('t',?)", (v,))
            self.assertEqual(want, m._meta_int(c, "t"), v)
        c.execute("INSERT OR REPLACE INTO meta VALUES('queue_served:o/a','inf')")
        c.commit()
        c.close()
        self._backlog(m)
        self.assertEqual(["a1", "b1", "a2", "a3"], self._drain(m))

    def test_an_unknown_policy_runs_fifo(self):
        m = self._load(queue_policy="round-robin")
        self.assertEqual("fifo", m.queue_policy())
        self._backlog(m)
        self.assertEqual(["a1", "a2", "a3", "b1"], self._drain(m))

    def test_an_override_is_counted_and_logged(self):
        m = self._load(queue_policy="fair")
        self._backlog(m)
        self._drain(m)
        # a1 (fifo agrees), b1 (fifo would take a2), a2, a3 (fifo agrees again)
        self.assertEqual(1.0, _exported(m)['reviewbot_queue_fair_overrides_total{persona="test"}'])
        self.assertEqual(["queue: fair pick o/b#1 ahead of fifo o/a#2"],
                         [line for line in self.logs if line.startswith("queue:")])


class CarryAndQueueRoleTest(unittest.TestCase):
    """Off in the code, on in the role: both personas get both features from one deploy."""

    def test_role_enables_both_and_the_template_renders_them(self):
        import jinja2

        role = ROOT / "ansible" / "roles" / "pr_reviewer"
        defaults = AllowlistDefaultsTest._strict_yaml(
            (role / "defaults" / "main.yml").read_text(encoding="utf-8"))
        self.assertIs(True, defaults["pr_reviewer_carry_clean_verdicts"])
        self.assertEqual("fair", defaults["pr_reviewer_queue_policy"])
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["to_json"] = json.dumps
        template = env.from_string((role / "templates" / "config.json.j2").read_text(encoding="utf-8"))
        config = json.loads(template.render(defaults))
        self.assertIs(True, config["carry_clean_verdicts"])
        self.assertEqual("fair", config["queue_policy"])

    def test_the_code_defaults_are_off(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = load(tmp.name)
        self.assertNotIn("carry_clean_verdicts", m.CFG)
        self.assertEqual("fifo", m.queue_policy())


class RequiredChecksTest(unittest.TestCase):
    """A green combined state merges only when each glob the base requires has one real success.

    THE INCIDENT SHAPE (2027-01-01): a platform PR head was pushed while the PR targeted another branch,
    its base became main a second later, and the required workflows (pull_request into main only) never
    ran. Gitea wrote `skipped` for their contexts, counted skipped as a pass, and the combined state read
    `success`; the packaged reviewer merged it. A commit that says [skip ci] gives the same head. The
    same rule as cchifor/reviewer 0.3.7 (ADR 0022): skipped still passes for contexts no glob requires,
    and beside a success under the same glob (path-scoped jobs)."""

    REQUIRED = ["CI / ci-gate*", "E2E Preflight / preflight*", "E2E Tests / smoke*",
                "Contract Tests / contract-gate*", "S2S Authority Guard / guard*"]
    NO_RUN = [(f"{n} ({e})", "skipped") for e in ("push", "pull_request")
              for n in ("CI / ci-gate", "E2E Preflight / preflight", "E2E Tests / smoke",
                        "Contract Tests / contract-gate")] + [
        ("S2S Authority Guard / guard (push)", "skipped"), ("Orphaned push guard / orphaned-push (push)", "success"),
        ("S2S Authority Guard / guard (pull_request)", "success"), ("Load Smoke / k6-smoke (pull_request)", "success")]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.head = "d" * 40
        self.m = load(self.tmp.name, required_checks=True, automerge=True, merge_authors=["renovate-bot"],
                      merge_personas=["test"], persona="test")
        self.calls, self.merged, self.logged = [], [], []
        self.base = "main"
        self.branch = self.rule(["*"])
        self.rows = [("ci (pull_request)", "success")]
        self.combined, self.page_size, self.pages, self.labels = "success", 50, None, []
        self.m.api = self.api
        self.m.log = lambda *a: self.logged.append(" ".join(map(str, a)))

    @staticmethod
    def page_state(batch):
        """Gitea's state of ONE page: the worst of its rows, skipped counting as success, pending when empty."""
        seen = {r["status"] for r in batch}
        for state in ("error", "failure", "warning", "pending"):
            if state in seen:
                return state
        return "success" if batch else "pending"

    def page(self, batch, total):
        """One status page as Gitea 28.4 answers it: the page's own count and state, the whole in the header."""
        return ({"sha": self.head, "state": self.page_state(batch), "total_count": len(batch), "statuses": batch},
                {"X-Total-Count": str(total)})

    def rule(self, contexts, *, name="main", protected=True, enabled=True):
        return {"name": name, "protected": protected, "enable_status_check": enabled and protected,
                "status_check_contexts": list(contexts) if protected else [], "commit": {"id": "0" * 40}}

    def api(self, path, method="GET", body=None, raw=False, *, with_headers=False):
        self.calls.append((method, path))
        if path == "/settings/api":
            return {"max_response_items": self.page_size}
        if method == "POST" and path == "/repos/o/r/pulls/7/merge":
            self.merged.append(body)
            return {}
        if path == "/repos/o/r/pulls/7":
            return {"state": "open", "draft": False, "mergeable": True, "user": {"login": "renovate-bot"},
                    "labels": self.labels, "head": {"sha": self.head}, "base": {"ref": self.base}}
        if path.startswith("/repos/o/r/pulls/7/reviews?"):
            mark = "ok\n\n<!-- review-bot:v1 persona=test head=%s verdict=clean -->" % self.head
            return _review_page(path, [{"id": 1, "body": mark, "user": {"login": "reviewer-test"}}])
        if path == f"/repos/o/r/commits/{self.head}/status":
            return {"state": self.combined}
        if path.startswith(f"/repos/o/r/commits/{self.head}/status?"):
            query = dict(p.split("=") for p in path.split("?", 1)[1].split("&"))
            page, size = int(query["page"]), int(query["limit"])
            self.assertTrue(with_headers, "the total is in X-Total-Count")
            if self.pages is not None:
                reply = self.pages[page - 1]
                if isinstance(reply, Exception):
                    raise reply
                return reply
            rows = [{"context": c, "status": s} for c, s in self.rows]
            return self.page(rows[(page - 1) * size:page * size], len(rows))
        if path.startswith("/repos/o/r/branches/"):
            if isinstance(self.branch, Exception):
                raise self.branch
            return self.branch
        self.fail(f"unexpected call: {method} {path}")

    def merge(self):
        self.calls.clear()
        self.merged.clear()
        self.logged.clear()
        result = self.m.maybe_merge("o/r", 7)
        self.assertIsNone(result, "a CI hold is not a verdict hold (merge_blocked gauges)")
        # maybe_merge logs and swallows any exception, the fake's own failures included.
        self.assertFalse([line for line in self.logged if line.startswith("merge check")], self.logged)
        return bool(self.merged)

    def held_line(self):
        lines = [line for line in self.logged if line.startswith(f"merge o/r#7 held at {self.head[:9]}: ")]
        self.assertEqual(len(lines), 1, self.logged)
        self.assertNotIn("\n", lines[0])
        self.assertLess(len(lines[0]), 1400)
        return lines[0]

    def test_the_2027_01_01_head_holds_and_its_real_run_merges(self):
        self.branch, self.rows = self.rule(self.REQUIRED), self.NO_RUN
        self.assertFalse(self.merge())
        line = self.held_line()
        self.assertIn(f"merge o/r#7 held at {self.head[:9]}: required check", line)
        for glob in self.REQUIRED[:4]:
            self.assertIn(repr(glob), line)
        self.assertNotIn("S2S", line)
        self.rows = [(c, "success" if c.endswith("(pull_request)") else s) for c, s in self.NO_RUN]
        self.assertTrue(self.merge())

    def test_a_skip_ci_head_holds(self):
        self.rows = [(c, "skipped") for c, _ in self.NO_RUN]
        for contexts in (["*"], ["CI / ci-gate (pull_request)"]):
            with self.subTest(contexts=contexts):
                self.branch = self.rule(contexts)
                self.assertFalse(self.merge())

    def test_path_skips_beside_successes_pass_a_glob_over_two_pages(self):
        self.page_size = 20
        self.branch = self.rule(["* (pull_request)"])
        self.rows = [(f"job-{i} (pull_request)", "skipped") for i in range(18)]
        self.rows += [(f"check-{i} (pull_request)", "success") for i in range(13)]
        self.assertTrue(self.merge())
        self.assertIn(("GET", f"/repos/o/r/commits/{self.head}/status?limit=20&page=2"), self.calls)

    def test_one_skipped_exact_context_holds_and_only_it_is_named(self):
        required = ["CI / ci-gate (pull_request)", "E2E Tests / smoke (pull_request)", "Contract Tests / contract-gate (pull_request)"]
        self.branch = self.rule(required)
        self.rows = [(n, "skipped" if n.startswith("Contract") else "success") for n in required]
        self.assertFalse(self.merge())
        line = self.held_line()
        self.assertIn("'Contract Tests / contract-gate (pull_request)'", line)
        self.assertNotIn("E2E", line)
        self.rows = [(n, "success") for n in required]
        self.assertTrue(self.merge())

    def test_a_required_context_no_job_reported_holds(self):
        self.branch = self.rule(["ci*", "lint*"])
        self.assertFalse(self.merge())

    def test_without_required_contexts_every_status_page_still_decides(self):
        # No glob applies, so all-skipped merges; but the first read is one page of 30 and its state is that
        # page's, so every page is still read and a red or pending status on any of them holds.
        self.page_size = 20
        for row in (self.rule([], protected=False), self.rule(["*"], enabled=False), self.rule([]),
                    self.rule(["*"]) | {"status_check_contexts": None},
                    {"name": "main", "protected": False}):
            with self.subTest(row=row):
                self.branch = row
                self.rows = [(c, "skipped") for c, _ in self.NO_RUN]
                self.assertTrue(self.merge())
                self.assertIn(("GET", f"/repos/o/r/commits/{self.head}/status?limit=20&page=1"), self.calls)
                self.rows = [(f"job-{i} (pull_request)", "success") for i in range(34)] + [("late (push)", "failure")]
                self.assertFalse(self.merge())
                self.assertIn(": CI is not green on every status page ('late (push)' is failure)", self.held_line())
                self.assertIn(("GET", f"/repos/o/r/commits/{self.head}/status?limit=20&page=2"), self.calls)

    def test_a_failed_or_malformed_branch_read_holds(self):
        row = self.rule(["*"])
        for branch in (urllib.error.HTTPError("u", 403, "forbidden", {}, None),
                       urllib.error.HTTPError("u", 404, "not found", {}, None),
                       urllib.error.HTTPError("u", 503, "unavailable", {}, None), OSError("offline"),
                       ValueError("bad json"), [], row | {"name": "other"}, {k: v for k, v in row.items() if k != "name"},
                       row | {"protected": "true"}, {k: v for k, v in row.items() if k != "enable_status_check"},
                       row | {"enable_status_check": 1}, {k: v for k, v in row.items() if k != "status_check_contexts"},
                       row | {"status_check_contexts": "*"}, row | {"status_check_contexts": ["*", 1]},
                       row | {"status_check_contexts": [""]},
                       # unprotected, yet naming a check: Gitea never answers that
                       self.rule([], protected=False) | {"enable_status_check": True},
                       self.rule([], protected=False) | {"status_check_contexts": ["*"]},
                       self.rule([], protected=False) | {"enable_status_check": "false"},
                       self.rule([], protected=False) | {"enable_status_check": 0},
                       self.rule([], protected=False) | {"status_check_contexts": {}},
                       # the check off still needs a readable context list
                       self.rule(["*"], enabled=False) | {"status_check_contexts": [1]}):
            with self.subTest(branch=branch):
                self.branch = branch
                self.assertFalse(self.merge())
                self.assertIn(": the checks are unreadable (", self.held_line())

    def test_status_pages_that_do_not_add_up_hold(self):
        self.branch = self.rule(["*"])
        a = {"context": "a", "status": "success"}
        ok, hdr = self.page([a], 1)
        empty = self.page([], 2)[0]
        twice = type("Headers", (), {"items": lambda _: [("X-Total-Count", "1"), ("x-total-count", "1")]})()
        for pages in ([(ok | {"sha": "e" * 40}, hdr)],
                      # pages that do not reach X-Total-Count, or pass it
                      [(ok, {"X-Total-Count": "2"}), (empty, {"X-Total-Count": "2"})],
                      [(ok, {"X-Total-Count": "2"}), (ok, {"X-Total-Count": "2"})],   # a repeated context
                      [(ok, {"X-Total-Count": "0"})],
                      [(ok, {"X-Total-Count": "2"}), (self.page([{"context": "b", "status": "success"}], 3))],
                      # X-Total-Count missing, malformed or twice
                      [(ok, {})], [(ok, {"X-Total-Count": "one"})], [(ok, {"X-Total-Count": "-1"})],
                      [(ok, {"X-Total-Count": ""})], [(ok, twice)],
                      # a page that does not count its own rows (total_count is the page's length)
                      [(ok | {"total_count": 2}, hdr)], [(ok | {"total_count": "1"}, hdr)],
                      [({k: v for k, v in ok.items() if k != "total_count"}, hdr)],
                      [(ok | {"statuses": None}, hdr)], [(ok | {"total_count": 51, "statuses": [
                          {"context": f"c{i}", "status": "success"} for i in range(51)]}, {"X-Total-Count": "51"})],
                      # a page without a known state
                      [({k: v for k, v in ok.items() if k != "state"}, hdr)], [(ok | {"state": None}, hdr)],
                      [(ok | {"state": "green"}, hdr)], [(ok | {"state": ["success"]}, hdr)],
                      [urllib.error.HTTPError("u", 502, "bad gateway", {}, None)], [([], hdr)]):
            with self.subTest(pages=pages):
                self.pages = pages
                self.assertFalse(self.merge())
                self.assertIn(": the checks are unreadable (", self.held_line())
        self.pages = [(ok, hdr)]
        self.assertTrue(self.merge())

    def test_a_malformed_status_row_holds(self):
        # An empty context would meet `*`; a status that is not one of Gitea's six is no evidence.
        self.branch = self.rule(["*"])
        good = {"context": "ci (pull_request)", "status": "success"}
        for row in ({"context": "", "status": "success"}, {"status": "success"}, {"context": None, "status": "success"},
                    {"context": "lint", "status": "great"}, {"context": "lint"}, {"context": "lint", "status": None},
                    {"context": "lint", "status": ["success"]}, {"context": "lint", "status": "SUCCESS"},
                    ["lint", "success"]):
            with self.subTest(row=row):
                data, hdr = self.page([good], 2)
                self.pages = [(data | {"total_count": 2, "statuses": [good, row]}, hdr)]
                self.assertFalse(self.merge())
                self.assertIn(": the checks are unreadable (", self.held_line())

    def test_gitea_counts_the_page_and_the_header_counts_the_head(self):
        # Gitea 28.4.0 (checked live 2027-01-01): total_count is the page's length. Trusting it as the whole
        # count stopped after page 1, so a required context on page 2 was never seen and the PR held.
        self.branch = self.rule(["deploy / gate (pull_request)"])
        self.rows = [(f"job-{i} (pull_request)", "skipped") for i in range(55)] + [("deploy / gate (pull_request)", "success")]
        self.assertTrue(self.merge())
        self.assertIn(("GET", f"/repos/o/r/commits/{self.head}/status?limit=50&page=2"), self.calls)
        self.assertNotIn(("GET", f"/repos/o/r/commits/{self.head}/status?limit=50&page=3"), self.calls)

    def test_a_status_that_is_not_green_on_any_page_holds(self):
        # The first read is one page (30 rows by default) and its state is that page's only: a red or pending
        # row further on, or a page state that is not success, holds even where each glob has a success.
        self.page_size = 20
        self.branch = self.rule(["* (pull_request)"])
        for bad in ("failure", "error", "pending", "warning"):
            with self.subTest(status=bad):
                self.rows = [(f"job-{i} (pull_request)", "success") for i in range(34)] + [("late (pull_request)", bad)]
                self.assertFalse(self.merge())
                line = self.held_line()
                self.assertIn(f": CI is not green on every status page ('late (pull_request)' is {bad})", line)
        self.rows = [(f"job-{i} (pull_request)", "success") for i in range(34)]
        p1, h = self.page([{"context": c, "status": s} for c, s in self.rows[:20]], 34)
        p2 = self.page([{"context": c, "status": s} for c, s in self.rows[20:]], 34)[0]
        self.pages = [(p1, h), (p2 | {"state": "pending"}, h)]
        self.assertFalse(self.merge())
        self.assertIn(": CI is not green on every status page (a page state is not success)", self.held_line())
        self.pages = None
        self.rows += [(f"red-{i} (pull_request)", "failure") for i in range(5)]
        self.assertFalse(self.merge())
        self.assertIn(" and 2 more)", self.held_line())
        self.rows = [(c, s) for c, s in self.rows if not c.startswith("red-")]
        self.assertTrue(self.merge())

    def test_the_gate_runs_before_the_owner_approval_path(self):
        # The label sends a PR to the owner check, which reads the diff; a skipped required context holds first.
        self.labels = [{"name": "owner-approval"}]
        self.branch, self.rows = self.rule(self.REQUIRED), self.NO_RUN
        self.assertFalse(self.merge())
        self.assertIn("has no success (skipped or missing)", self.held_line())
        self.assertFalse([p for _, p in self.calls if "/files" in p or p.endswith(".diff")], self.calls)

    def test_only_star_and_question_mark_are_read_as_gitea_reads_them(self):
        self.rows = [("CI / lint (pull_request)", "success"), ("CI / {lint,test} (pull_request)", "success"),
                     ("CI / [x] (pull_request)", "success"), ("CI / a*b (pull_request)", "success")]
        for glob, merges in (("CI / ?int*", True), ("CI / * (pull_request)", True), ("ci / lint*", False),
                             ("CI / {lint,test}*", False), ("CI / [x]*", False), ("CI / [!x]*", False),
                             ("CI / a\\*b*", False)):
            with self.subTest(glob=glob):
                self.branch = self.rule([glob])
                self.assertEqual(self.merge(), merges)
                if not merges:
                    self.assertIn("uses glob syntax this gate cannot read (only * and ?)" if "[" in glob or "{" in glob
                                  or "\\" in glob else "has no success (skipped or missing)", self.held_line())

    def test_the_base_is_read_by_its_quoted_name_and_a_missing_base_holds(self):
        self.base, self.branch = "feat/a+b#c%", self.rule([], name="feat/a+b#c%", protected=False)
        self.rows = [("a", "skipped")]
        self.assertTrue(self.merge())   # a stacked PR's unprotected base: the combined state decides
        self.assertIn(("GET", "/repos/o/r/branches/feat/a%2Bb%23c%25"), self.calls)
        self.base = None
        self.assertFalse(self.merge())
        self.assertIn(": the base branch is unknown", self.held_line())

    def test_only_a_green_combined_state_reads_the_rule(self):
        for state in ("pending", "failure", "error"):
            with self.subTest(state=state):
                self.combined = state
                self.assertFalse(self.merge())
                self.assertFalse(any("/branches/" in p for _, p in self.calls))

    def test_the_rule_is_read_at_every_green_check(self):
        self.rows = [("a", "skipped")]
        self.branch = self.rule([], protected=False)
        self.assertTrue(self.merge())
        self.branch = self.rule(["a"])   # protection added: the next check sees it
        self.assertFalse(self.merge())

    def test_the_log_line_stays_one_bounded_line(self):
        self.rows = [("a", "skipped")]
        self.branch = self.rule([f"{i}-evil\n" + "y" * 500 for i in range(50)])
        self.assertFalse(self.merge())
        line = self.held_line()
        self.assertLess(len(line), 1000)
        self.assertIn("and 45 more", line)


def tearDownModule() -> None:  # noqa: N802 - unittest's hook name
    subprocess.run = _SUBPROCESS_RUN_AT_IMPORT


if __name__ == "__main__":
    unittest.main()
