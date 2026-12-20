import io
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import cap_watch as cap

# Usage responses reconstructed from two consecutive, completed pool-claude
# trajectories in the 2026-12-18 route audit. Only accounting fields retained.
KEY = "key_a"
BEFORE = {"key": {"id": KEY}, "days": 30, "usage": {
    "since": 1795026260000, "firstAt": 1797618138452, "requests": 1, "completed": 1, "open": 0,
    "inputTokens": 6907, "outputTokens": 1210, "usageUnknown": 0, "unattributed": 0, "unattributable": 0,
    "routes": [{"route": "pool-claude", "requests": 1, "tokens": 8117}]}}
AFTER = {"key": {"id": KEY}, "days": 30, "usage": {
    "since": 1795026270000, "firstAt": 1797618138452, "requests": 2, "completed": 2, "open": 0,
    "inputTokens": 53156, "outputTokens": 2433, "usageUnknown": 0, "unattributed": 0, "unattributable": 0,
    "routes": [{"route": "pool-claude", "requests": 2, "tokens": 55589}]}}


class CapTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(cap.time, "time", return_value=1797618270))
        self.clock = self.enterContext(patch.object(cap, "clock", return_value=0))
        self.sleep = self.enterContext(patch.object(cap.time, "sleep", side_effect=self.advance))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.http = self.enterContext(patch.object(cap, "request", side_effect=[(BEFORE, {}), (AFTER, {})]))

    def advance(self, seconds):
        self.clock.return_value += seconds

    def test_late_ready_file_cannot_activate(self):
        sample = cap.usage(KEY)
        self.sleep.side_effect = lambda _: self.advance(181)
        with patch("pathlib.Path.exists", side_effect=[False, False, True]), \
                patch.object(cap, "usage", return_value=sample), patch.object(cap, "reviewer") as status, \
                self.assertRaisesRegex(cap.Trip, "startup timeout"):
            cap.watch([KEY, "key_b"], 2, 50000, Path("ready"))
        status.assert_not_called()

    def test_interrupted_poll_trips_before_handoff(self):
        sample = cap.usage(KEY)
        steady = replace(sample, since=sample.since + 1)

        def delayed_usage(key):
            if not self.clock():
                return sample
            if key == "key_b":
                self.advance(cap.MAX_GAP_SECONDS)
            return steady

        with patch("pathlib.Path.exists", side_effect=[False, False, True, True]), \
                patch.object(cap, "usage", side_effect=delayed_usage), patch.object(cap, "replies", return_value=0), \
                patch.object(sys, "argv", ["cap", "--keys", KEY, "key_b", "--requests", "2",
                                           "--tokens", "50000", "--ready-file", "ready"]):
            self.assertEqual(cap.main(), 2)
        self.assertIn("MONITORING GAP key_b", self.output.getvalue())
        self.assertIn(cap.STOP, self.output.getvalue())
        self.assertNotIn("DRAINED", self.output.getvalue())

    def test_blocked_request_trips_while_still_blocked(self):
        sample = cap.usage(KEY)
        for blocked in ("status", "usage"):
            started, release, finished = threading.Event(), threading.Event(), threading.Event()

            def stall(*args):
                started.set()
                release.wait(timeout=2)
                finished.set()
                raise TimeoutError()

            self.output.seek(0)
            self.output.truncate()
            self.clock.return_value = 0
            with self.subTest(blocked=blocked), patch.object(cap, "MAX_GAP_SECONDS", 1), \
                    patch.object(cap, "POLL_SECONDS", 0.9), \
                    patch("pathlib.Path.exists", side_effect=[False, False, True, False]), \
                    patch.object(cap, "reviewer", side_effect=stall if blocked == "status" else None,
                                 return_value={"seats": [{"name": "router", "reviews": 0}]}), \
                    patch.object(cap, "usage", side_effect=lambda key: stall() if self.clock() else sample), \
                    patch.object(sys, "argv", ["cap", "--keys", KEY, "key_b", "--requests", "2",
                                               "--tokens", "50000", "--ready-file", "ready"]):
                try:
                    start = time.monotonic()
                    self.assertEqual(cap.main(), 2)
                    # The mocked sleep leaves 0.1s, not a fresh 1s per request.
                    self.assertLess(time.monotonic() - start, 0.75)
                    self.assertTrue(started.is_set())
                    self.assertFalse(finished.is_set())
                    self.assertIn("MONITORING GAP key_a", self.output.getvalue())
                    self.assertIn(cap.STOP, self.output.getvalue())
                finally:
                    release.set()
                    self.assertTrue(finished.wait(timeout=1))

    def test_regular_samples_refresh_each_keys_deadline(self):
        sample = cap.usage(KEY)
        guard = cap.Guard(KEY, sample, 2, 50000)
        for i in range(1, 6):
            self.advance(cap.POLL_SECONDS)
            self.assertFalse(guard.check(replace(sample, since=sample.since + i), 0))
        self.advance(cap.MAX_GAP_SECONDS + 1)
        with self.assertRaisesRegex(cap.Trip, "MONITORING GAP key_a"):
            guard.check(replace(sample, since=sample.since + 6), 0)

    def test_selftest_both_live_paths(self):
        with patch.object(sys, "argv", ["cap", "--selftest-live", KEY]):
            self.assertEqual(cap.main(), 0)
        self.assertIn("SELFTEST TRIP key_a requests", self.output.getvalue())
        self.assertIn("SELFTEST TRIP key_a tokens", self.output.getvalue())

    def test_independent_caps_and_exact_limits(self):
        start, end = cap.usage(KEY), cap.usage(KEY)
        self.assertEqual(cap.Guard(KEY, start, 1, 50000).check(end, 1), {"requests"})
        self.assertEqual(cap.Guard(KEY, start, 2, 47472).check(end, 1), {"tokens"})

    def test_stale_review_and_rolling_window(self):
        start, end = cap.usage(KEY), cap.usage(KEY)
        for sample in [replace(start, since=end.since), replace(end, first=end.first + 1),
                       replace(end, tokens=start.tokens), replace(end, unknown=1), start]:
            with self.subTest(sample=sample), self.assertRaisesRegex(cap.Trip, "STALE-COUNTER"):
                cap.Guard(KEY, start, 5, 50000).check(sample, 1)

    def test_open_then_complete_then_published_in_status(self):
        start, end = cap.usage(KEY), cap.usage(KEY)
        guard = cap.Guard(KEY, start, 5, 50000)
        guard.check(replace(start, requests=2, opened=1, since=start.since + 1), 0)
        guard.check(end, 0)
        guard.check(replace(end, since=end.since + 1), 1)
        with self.assertRaises(cap.Trip):
            guard.check(replace(end, since=end.since + 2), 2)

    def test_missing_nested_routes_and_unreadable_report_stop(self):
        usage = BEFORE["usage"].copy()
        bad = dict(BEFORE, usage=usage, routes=usage.pop("routes"))
        self.http.side_effect = [(bad, {}), TimeoutError("private")]
        for _ in range(2):
            with patch.object(sys, "argv", ["cap", "--selftest-live", KEY]):
                self.assertEqual(cap.main(), 2)
        text = self.output.getvalue()
        self.assertEqual(text.count(cap.STOP), 2)
        self.assertEqual(text.count("STALE-COUNTER"), 2)
        self.assertNotIn("private", text)

    def test_second_host_stale_stops_fleet(self):
        sample = cap.usage(KEY)
        steady = replace(sample, since=sample.since + 1)
        ready = self.enterContext(patch("pathlib.Path.exists", side_effect=[False, False, True, False]))
        self.enterContext(patch.object(cap, "usage", side_effect=[sample, sample, steady, steady]))
        status = self.enterContext(patch.object(cap, "reviewer", side_effect=[
            {"seats": [{"name": "router", "reviews": n}]} for n in (0, 1)]))
        with patch.object(sys, "argv", ["cap", "--keys", "key_a", "key_b", "--requests", "2",
                                        "--tokens", "50000", "--ready-file", "ready"]):
            self.assertEqual(cap.main(), 2)
        self.assertEqual(ready.call_count, 4)
        status.assert_called_with("reviewer-2")
        self.assertIn("STALE-COUNTER key_b", self.output.getvalue())
        self.assertIn(cap.STOP, self.output.getvalue())

    def test_planned_handoff_requires_both_hosts_drained(self):
        sample = cap.usage(KEY)
        steady = replace(sample, since=sample.since + 1)
        for paused in [True, False]:
            with self.subTest(paused=paused), patch("pathlib.Path.exists", side_effect=[False, False, True, True]), \
                    patch.object(cap, "usage", side_effect=[sample, sample, steady, steady]), \
                    patch.object(cap, "reviewer", return_value={"paused": paused, "jobs": [],
                                                               "seats": [{"name": "router", "reviews": 0}]}):
                with patch.object(sys, "argv", ["cap", "--keys", "key_a", "key_b", "--requests", "2",
                                                "--tokens", "50000", "--ready-file", "ready"]):
                    self.assertEqual(cap.main(), 0 if paused else 2)
