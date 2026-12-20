import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import cap_watch_prom as cap

# Recorded from isolated Prometheus 3.5.0 with synthetic OpenMetrics samples
# imported via promtool tsdb create-blocks-from openmetrics, 30s apart.
# Instant queries at 1797618201 and 1797618231 used the watcher's range selector.
BEFORE, AFTER = json.loads(Path(__file__).with_name("fixtures").joinpath("router-scrapes.json").read_text())
LIMITS = {"attempts": 6, "tokens": 520, "requests": 2}


def without(body, **labels):
    copy = deepcopy(body)
    rows = copy["data"]["result"]
    rows[:] = [row for row in rows if not labels.items() <= row["metric"].items()]
    return copy


class PromCapTest(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(cap, "clock", return_value=0))
        self.now = self.enterContext(patch.object(cap.time, "time", return_value=1797618227))
        self.sleep = self.enterContext(patch.object(cap.time, "sleep", side_effect=self.advance))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.http = self.enterContext(patch.object(cap.http.client, "HTTPConnection"))
        self.connection = self.http.return_value
        self.responses(BEFORE, AFTER)

    def advance(self, seconds):
        self.clock.return_value += seconds
        self.now.return_value += seconds

    def responses(self, *bodies):
        def response(body):
            data = io.BytesIO(json.dumps(body).encode())
            data.status = 200
            return data
        self.connection.getresponse.side_effect = [response(b) for b in bodies]

    def run_watch(self, *args):
        with patch.object(sys, "argv", ["cap_watch_prom", *args]):
            return cap.main()

    def test_exact_thresholds_include_retry_and_new_series_exclude_other_route_requests(self):
        for field in cap.FIELDS:
            with self.subTest(field=field):
                self.responses(BEFORE, AFTER)
                self.now.return_value = 1797618227
                guard = cap.Guard({k: n + (k != field) for k, n in LIMITS.items()})
                self.advance(5)
                self.assertEqual(guard.check(), {field})
                self.assertEqual(guard.delta, dict(LIMITS, **{"pool-codex": 1, "pool-claude": 1}))

    def test_missing_at_baseline(self):
        for labels in [{"route": "pool-codex"}, {"route": "pool-claude"}, {"__name__": "up"},
                       {"__name__": "llm_router_tokens_total", "provider": "claude"},
                       {"__name__": "llm_router_attempts_total", "provider": "codex"}]:
            with self.subTest(labels=labels), self.assertRaisesRegex(cap.Trip, "missing"):
                cap.parse(without(BEFORE, **labels))

    def test_missing_one_series_reset_hidden_by_growth_and_stale_scrape(self):
        reset = deepcopy(AFTER)
        reset["data"]["result"][0]["values"][-1][1] = "9"  # total still grows
        stale = deepcopy(AFTER)
        stale["data"]["result"][0]["values"].pop()
        missing = without(AFTER, kind="output")
        for reason, body in [("missing series", missing), ("counter reset", reset), ("stale", stale)]:
            with self.subTest(reason=reason):
                self.responses(BEFORE, body)
                self.now.return_value = 1797618227
                guard = cap.Guard(LIMITS)
                self.advance(5)
                with self.assertRaisesRegex(cap.Trip, reason):
                    guard.check()

    def test_repeated_fresh_scrape_allowed_until_timestamp_stalls(self):
        self.responses(*([BEFORE] * 5))
        guard = cap.Guard(LIMITS)
        for _ in range(3):
            self.advance(5)
            self.assertFalse(guard.check())
        self.advance(5)
        with self.assertRaisesRegex(cap.Trip, "stale"):
            guard.check()

    def test_invalid_sample_or_incomplete_response(self):
        for value in ["NaN", "Inf", "-1", "1.5", "1_0", "", str(2**53), None, True, 2]:
            body = deepcopy(BEFORE)
            body["data"]["result"][0]["values"][-1][1] = value
            with self.subTest(value=value), self.assertRaisesRegex(cap.Trip, "invalid"):
                cap.parse(body)
        for body in [dict(BEFORE, warnings=["truncated"]), dict(BEFORE, status="error")]:
            with self.assertRaises(cap.Trip):
                cap.parse(body)
        body = deepcopy(BEFORE)
        body["data"]["result"][-1]["values"][-1][1] = "0"
        with self.assertRaisesRegex(cap.Trip, "failed router scrape"):
            cap.parse(body)

    def test_gap_including_suspended_or_delayed_query(self):
        for late in [False, True]:
            with self.subTest(late=late):
                self.responses(BEFORE)
                guard = cap.Guard(LIMITS)
                if late:
                    self.connection.getresponse.side_effect = lambda: self.delayed()
                else:
                    self.advance(cap.MAX_GAP + 1)
                with self.assertRaisesRegex(cap.Trip, "MONITORING GAP"):
                    guard.check()

    def delayed(self):
        self.advance(cap.MAX_GAP + 1)
        self.responses(AFTER)
        return self.connection.getresponse()

    def test_live_proof_uses_real_query_filter_then_rechecks_all_metrics(self):
        missing = without(AFTER, __name__="llm_router_tokens_total")
        self.responses(BEFORE, AFTER, missing, AFTER)
        self.assertEqual(self.run_watch("--selftest-live"), 0)
        self.assertIn("SELFTEST TRIP attempts requests tokens", self.output.getvalue())
        self.assertIn("SELFTEST TRIP missing tokens series", self.output.getvalue())
        self.assertIn("PASS", self.output.getvalue())
        self.http.assert_called_with("127.0.0.1", 9090, timeout=5)
        queries = []
        for call in self.connection.request.call_args_list:
            method, url = call.args
            self.assertEqual(method, "GET")
            self.assertEqual(urlsplit(url).path, "/api/v1/query")
            queries.append(parse_qs(urlsplit(url).query)["query"][0])
        self.assertIn('job="llm-router"', queries[0])
        self.assertIn("[45s]", queries[0])
        self.assertEqual([('__name__!="llm_router_tokens_total"' in q) for q in queries],
                         [False, False, True, False])

    def test_wrong_failure_or_no_failure_is_not_proof(self):
        for fault in [AFTER, without(AFTER, route="pool-claude"), dict(AFTER, status="error")]:
            self.now.return_value = 1797618227
            self.responses(BEFORE, AFTER, fault)
            self.assertEqual(self.run_watch("--selftest-live"), 2)
        self.assertNotIn("PASS", self.output.getvalue())

    def test_watch_waits_for_post_drain_scrape_and_checks_limits_first(self):
        for limit in [6, 7]:
            self.now.return_value = 1797618221
            self.responses(BEFORE, BEFORE, AFTER)
            with self.subTest(limit=limit), patch.object(Path, "exists", side_effect=[False, True]):
                self.assertEqual(self.run_watch("--finish-file", "done", "--attempts", str(limit),
                                                "--tokens", "600", "--requests", "3"), 2 if limit == 6 else 0)
        self.assertEqual(self.output.getvalue().count("FINAL"), 1)
        self.assertIn("limit reached: attempts", self.output.getvalue())
        self.assertIn(cap.STOP, self.output.getvalue())

    def test_http_failure_trips_without_echoing_body(self):
        self.connection.getresponse.side_effect = TimeoutError("private")
        self.assertEqual(self.run_watch("--selftest-live"), 2)
        self.assertIn(cap.STOP, self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
