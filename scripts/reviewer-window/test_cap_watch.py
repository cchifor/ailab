import io
import json
import os
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import cap_watch as cap
from test_cap_journal import PLAN, row

KEYS = ["key_a", "key_b"]
NOW = 1797618211
START = cap.Sample(1, 6907, 1210, 1, 0, 0, 1797618138452, 1797618138452, NOW * 1000 - cap.USAGE_MS,
                   1797618000000)
END = replace(START, requests=2, input=7007, output=1230, completed=2, last=1797618201000, since=START.since + 1)


def status(n=0, paused=True):
    return {"paused": paused, "jobs": [], "seats": [{"name": "router", "reviews": n}]}


class CapTest(unittest.TestCase):
    def setUp(self):
        self.now = self.enterContext(patch.object(cap.time, "time", return_value=NOW))
        self.clock = self.enterContext(patch.object(cap, "clock", return_value=0))
        self.sleep = self.enterContext(patch.object(cap.time, "sleep", side_effect=self.advance))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.http = self.enterContext(patch("cap_journal.request"))
        self.http.side_effect = self.rows
        self.calls = []
        self.usage = self.enterContext(patch.object(cap, "usage", side_effect=self.sample))
        self.legacy = self.enterContext(patch.object(cap, "legacy", return_value=0))
        self.status = self.enterContext(patch.object(cap, "reviewer", return_value=status()))
        self.enterContext(patch.object(cap, "plan", return_value=PLAN))
        self.markers = self.enterContext(patch.object(cap, "markers", side_effect=range(len(cap.MARKERS) + 1)))

    def advance(self, seconds):
        self.clock.return_value += seconds

    def rows(self, url, env):
        name = "claude" if "key_a" in url else "codex"
        return ([row(name, name)] if name in self.calls else []) + [
            row(name, "anchor", startedAt=START.last)], {}

    def sample(self, key):
        current = END if ("claude" if key == "key_a" else "codex") in self.calls else START
        return replace(current, since=START.since + int(self.clock() * 1000))

    def run_watch(self, keys=KEYS, tokens=50000):
        with patch.object(sys, "argv", ["cap", "--plan", "plan", "--keys", *keys, "--requests", "2",
                                        "--tokens", str(tokens), "--controls", "state",
                                        "--window-end", str(NOW + 3600)]):
            return cap.main()

    def guard(self, requests=5, tokens=50000):
        return cap.Guard("reviewer-1", PLAN["reviewer-1"], requests, tokens, False)

    def test_dead_tee_rings_on_stderr(self):
        with patch("sys.stdout", new=Mock()) as out, patch("sys.stderr", new=io.StringIO()) as err:
            out.write.side_effect = BrokenPipeError()
            self.assertEqual(self.run_watch(), 2)
            self.assertIn("\aTRIP", err.getvalue())
            self.assertIn(cap.STOP, err.getvalue())

    def test_slow_baseline_does_not_spend_first_poll_budget(self):
        def slow_baseline(key):
            if key == "key_b" and not self.clock():
                self.advance(7)
            return self.sample(key)

        self.usage.side_effect = slow_baseline
        self.assertEqual(self.run_watch(), 0, self.output.getvalue())

    def test_completion_between_journal_and_usage(self):
        guard = self.guard()
        self.advance(3)
        sequence = []

        def journal(*args):
            sequence.append("journal")
            return self.rows(*args)

        def usage(key):
            sequence.append("usage")
            if not self.calls:
                self.calls.append("claude")
            return self.sample(key)

        self.http.side_effect = journal
        self.usage.side_effect = usage
        self.assertFalse(guard.poll("hold.ready"))
        self.assertEqual(sequence, ["journal", "usage", "journal", "usage", "journal"])
        self.assertEqual(guard.previous.completed, END.completed)

    def test_persistent_mismatch_and_retry_deadline(self):
        for slow, reason in [(False, "journal mismatch"), (True, "MONITORING GAP")]:
            with self.subTest(slow=slow):
                self.calls.clear()
                self.clock.return_value = 0
                self.usage.side_effect = self.sample
                guard = self.guard()
                self.advance(3)
                self.calls.append("claude")
                reads = []

                def frozen(key):
                    if slow and reads:
                        self.advance(7)
                    reads.append(key)
                    return replace(START, since=END.since)

                self.usage.side_effect = frozen
                with self.assertRaisesRegex(cap.Trip, reason):
                    cap.bounded(guard.key, cap.MAX_GAP_SECONDS, lambda: guard.poll("legacy"))
                self.assertEqual(len(reads), 2)

    def test_watch_all_phases_one_baseline_and_final_status(self):
        self.assertEqual(self.run_watch(), 0)
        self.assertEqual(self.output.getvalue().count("baseline"), 2)
        self.assertEqual(self.output.getvalue().count("HEARTBEAT"), 9)
        self.assertEqual(self.status.call_count, 10)
        self.status.assert_called_with("reviewer-2")

    def test_unpaused_handoff_and_missing_second_host_meter(self):
        self.status.side_effect = [status(), status(1)]
        self.assertEqual(self.run_watch(), 2)
        self.assertIn("STALE-COUNTER key_b", self.output.getvalue())
        self.status.side_effect = None
        self.status.return_value = status(paused=False)
        self.markers.side_effect = range(len(cap.MARKERS) + 1)
        self.assertEqual(self.run_watch(), 2)
        self.assertIn("still active", self.output.getvalue())

    def test_wrong_binding(self):
        self.assertEqual(self.run_watch(KEYS[::-1]), 2)
        self.usage.assert_not_called()

    def test_journal_after_baseline_refuses_to_arm(self):
        self.usage.side_effect = None
        self.usage.return_value = replace(START, journal_since=NOW * 1000 + 1)
        self.assertEqual(self.run_watch(), 2)
        self.assertIn("journalSince past baseline", self.output.getvalue())
        self.assertNotIn("ARMED", self.output.getvalue())

    def test_journal_advances_past_original_baseline_with_flat_totals(self):
        guard = self.guard()
        self.usage.side_effect = [
            replace(START, since=START.since + 3000, journal_since=NOW * 1000),
            replace(START, since=START.since + 6000, journal_since=NOW * 1000 + 1),
        ]
        self.assertFalse(guard.poll("legacy"))
        with self.assertRaisesRegex(cap.Trip, "journalSince past baseline"):
            guard.poll("legacy")

    def test_old_first_request_does_not_prevent_arming(self):
        self.usage.side_effect = None
        self.usage.return_value = replace(START, first=START.since + 1)
        self.guard()

    def test_late_ready_and_skipped_or_removed_marker(self):
        self.markers.side_effect = [0, 1, 2, 3]
        self.sleep.side_effect = lambda _: self.advance(181 if self.clock() >= 6 else 3)
        self.assertEqual(self.run_watch(), 2)
        self.assertIn("startup timeout", self.output.getvalue())
        self.status.assert_not_called()
        for sequence in ([0, 2], [0, 1, 0]):
            self.sleep.side_effect = self.advance
            self.markers.side_effect = sequence
            self.assertEqual(self.run_watch(), 2)
        self.assertEqual(self.output.getvalue().count("skipped"), 2)

    def test_blocked_and_trickling_reads_have_one_deadline(self):
        for blocked in ("status", "usage", "journal"):
            release, started, finished = threading.Event(), threading.Event(), threading.Event()

            def trickle(*args):
                started.set()
                while not release.wait(0.01):
                    if blocked == "status":
                        release.wait(1)
                finished.set()

            with self.subTest(blocked=blocked), patch.object(cap, "MAX_GAP_SECONDS", 1), \
                    patch.object(cap, "POLL_SECONDS", 0.9):
                self.clock.return_value = 0
                self.markers.side_effect = range(len(cap.MARKERS) + 1)
                self.status.side_effect = trickle if blocked == "status" else None
                self.usage.side_effect = lambda k: trickle() if blocked == "usage" and self.clock() else self.sample(k)
                self.http.side_effect = lambda *a: trickle() if blocked == "journal" and self.clock() else self.rows(*a)
                try:
                    start = time.monotonic()
                    self.assertEqual(self.run_watch(), 2)
                    self.assertLess(time.monotonic() - start, 0.75)
                    self.assertTrue(started.is_set())
                    self.assertFalse(finished.is_set())
                    self.assertIn("MONITORING GAP", self.output.getvalue())
                finally:
                    release.set()
                    self.assertTrue(finished.wait(1))

    def test_trickling_http_body_exceeds_budget_despite_progress(self):
        # Exercise window_api and json.load with an unfinished HTTP response.
        release = threading.Event()
        chunks = []

        def read():
            while not release.wait(0.005):
                chunks.append(b" ")
            return b"{}"

        with patch.dict(os.environ, {"REVIEWER_READ_TOKEN": "fixture"}), \
                patch("window_api.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.side_effect = read
            try:
                with self.assertRaisesRegex(cap.Trip, "MONITORING GAP"):
                    cap.bounded("key_a", 0.1, lambda: cap.request("http://127.0.0.1/status", "REVIEWER_READ_TOKEN"))
                self.assertGreater(len(chunks), 1)
            finally:
                release.set()

    def test_cut_hits_cumulative_allowance_after_hold(self):
        # One call per phase, each under the limit on its own. Only the
        # service reply count can start over.
        def journal(url, env):
            rows, headers = self.rows(url, env)
            if "key_a" in url and self.clock() >= 18:
                rows.insert(0, row(rid="cut", startedAt=1797618201001))
            return rows, headers

        def usage(key):
            current = self.sample(key)
            if key == "key_a" and self.clock() >= 18:
                return replace(current, requests=3, completed=3, input=7107, output=1250, last=1797618201001)
            return current

        self.http.side_effect = journal
        self.usage.side_effect = usage
        self.status.side_effect = lambda h: status(int(h == "reviewer-1"))
        def start_hold(seconds):
            self.advance(seconds)
            if self.clock() == 9:
                self.calls.append("claude")

        self.sleep.side_effect = start_hold
        self.assertEqual(self.run_watch(tokens=240), 2)
        self.assertIn("DRAINED hold.drained", self.output.getvalue())
        self.assertIn("limit reached: requests, tokens", self.output.getvalue())

    def test_open_then_complete_and_late_reply(self):
        guard = self.guard()
        self.advance(3)
        self.http.side_effect = None
        self.http.return_value = [row(status="open"), row(rid="anchor", startedAt=START.last)], {}
        self.usage.side_effect = [replace(START, requests=2, opened=1, since=START.since + 1),
                                  replace(END, since=START.since + 2), replace(END, since=START.since + 3)]
        self.assertFalse(guard.poll("hold.ready"))
        self.http.return_value = [row(), row(rid="anchor", startedAt=START.last)], {}
        self.assertFalse(guard.poll("hold.ready"))
        self.status.return_value = status(1)
        self.assertFalse(guard.poll("hold.drained"))

    def test_interrupted_second_host_cannot_finish(self):
        def delayed(key):
            if key == "key_b" and self.clock() > 19:
                self.advance(cap.MAX_GAP_SECONDS)
            return self.sample(key)
        self.usage.side_effect = delayed
        self.assertEqual(self.run_watch(), 2)
        self.assertIn("MONITORING GAP key_b", self.output.getvalue())
        self.assertNotIn("end of window", self.output.getvalue())

    def test_independent_caps_and_exact_limits(self):
        for requests, tokens, expected in [(1, 121, "requests"), (2, 120, "tokens")]:
            self.calls.clear()
            guard = self.guard(requests, tokens)
            self.calls.append("claude")
            self.advance(3)
            self.assertEqual(guard.poll("hold.ready"), {expected})
            self.status.return_value = status(1)
            self.advance(3)
            guard.poll("hold.drained")
            self.status.return_value = status()

    def test_frozen_totals_masked_component_expiry_and_unknown(self):
        for sample in [replace(START, since=END.since), replace(END, first=END.first + 1),
                       replace(END, input=START.input - 1, output=START.output + 121),
                       replace(END, unknown=1), START]:
            self.calls.clear()
            self.usage.side_effect = [START, sample, sample]
            guard = self.guard()
            self.calls.append("claude")
            with self.subTest(sample=sample), self.assertRaisesRegex(cap.Trip, "STALE-COUNTER"):
                guard.poll("legacy")

    def test_normal_watch_low_limit_in_legacy(self):
        def complete(seconds):
            self.advance(seconds)
            self.calls.append("claude")
        self.sleep.side_effect = complete
        self.markers.side_effect = [0, 0]
        self.assertEqual(self.run_watch(tokens=120), 2)
        self.assertIn("limit reached: tokens", self.output.getvalue())

    def test_selftest_matches_ids_on_both_hosts(self):
        def complete(seconds):
            self.advance(seconds)
            self.calls.extend(["claude", "codex"])
        self.sleep.side_effect = complete
        with patch.object(Path, "exists", side_effect=[False, True]), \
                patch.object(Path, "read_text", return_value=json.dumps({"claude": "claude", "codex-2": "codex"})), \
                patch.object(sys, "argv", ["cap", "--keys", *KEYS, "--plan", "plan", "--selftest-live", "ids"]):
            self.assertEqual(cap.main(), 0)
        self.assertEqual(self.output.getvalue().count("SELFTEST TRIP"), 4)

    def test_http_failure_trips_without_private_text(self):
        self.usage.side_effect = TimeoutError("private")
        self.assertEqual(self.run_watch(), 2)
        self.assertIn(cap.STOP, self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())


class ContractTest(unittest.TestCase):
    def test_usage_contract(self):
        usage = {"since": START.since, "journalSince": START.journal_since,
                 "firstAt": START.first, "lastAt": START.last, "requests": 1,
                 "completed": 1, "open": 0, "inputTokens": 6907, "outputTokens": 1210, "usageUnknown": 0,
                 "unattributed": 0, "unattributable": 0, "routes": [{"requests": 1, "tokens": 8117}]}
        body = {"days": 30, "key": {"id": KEYS[0]}, "usage": usage}
        with patch.object(cap.time, "time", return_value=NOW), patch.object(cap, "request") as http:
            http.return_value = body, {}
            self.assertEqual(cap.usage(KEYS[0]), START)
            self.assertTrue(http.call_args.args[0].endswith("usage?days=30"))
            body["days"] = 1
            with self.assertRaises(cap.Trip):
                cap.usage(KEYS[0])
            del usage["routes"]
            with self.assertRaises(KeyError):
                cap.usage(KEYS[0])

    def test_zero_request_key_with_null_first_at_arms_and_polls(self):
        usage = {"since": START.since, "journalSince": NOW * 1000, "firstAt": None, "lastAt": None,
                 "requests": 0, "completed": 0, "open": 0, "inputTokens": 0, "outputTokens": 0,
                 "usageUnknown": 0, "unattributed": 0, "unattributable": 0, "routes": []}
        body = {"days": 30, "key": {"id": KEYS[0]}, "usage": usage}
        with patch.object(cap.time, "time", return_value=NOW), patch.object(cap, "request", return_value=(body, {})), \
                patch("cap_journal.request", return_value=([], {})):
            guard = cap.Guard("reviewer-1", PLAN["reviewer-1"], 1, 1, True)
            usage["since"] += 3000
            self.assertFalse(guard.poll("proof"))
            for invalid in [None, True, -1, "0"]:
                usage["journalSince"] = invalid
                with self.subTest(invalid=invalid), self.assertRaises(cap.Trip):
                    cap.usage(KEYS[0])

    def test_legacy_forward(self):
        response = Mock(status=200)
        response.read.return_value = (b'reviewbot_heartbeat_timestamp_seconds{persona="claude"} 1797618210\n'
                                      b'reviewbot_llm_seat_reviews_total{persona="claude",seat="r"} 12\n')
        with patch.object(cap.time, "time", return_value=NOW) as now, patch.object(cap.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            self.assertEqual(cap.legacy("reviewer-1"), 12)
            now.return_value += 26
            with self.assertRaises(cap.Trip):
                cap.legacy("reviewer-1")
