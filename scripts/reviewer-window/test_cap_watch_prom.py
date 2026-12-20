import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import cap_watch_prom as cap
from test_cap_journal import PLAN, row

# Recorded from isolated Prometheus 3.5.0 with synthetic OpenMetrics samples
# imported via promtool tsdb create-blocks-from openmetrics, 30s apart.
# Instant queries at 1797618201 and 1797618231 used the watcher's range selector.
BEFORE, AFTER = json.loads(Path(__file__).with_name("fixtures").joinpath("router-scrapes.json").read_text())
# Augment the recorded samples with synthetic pod labels, cache/reasoning
# series and a kube-state-metrics response for the current gate.
ACCOUNTS = {"claude": "claude", "codex-2": "codex"}
TARGET = {"namespace": "llm-router", "pod": "llm-router-1"}
for body in (BEFORE, AFTER):
    rows = body["data"]["result"]
    for entry in rows:
        entry["metric"].update(TARGET)
    for account, kind in [("claude", "cached_input"), ("codex-2", "cached_input"),
                          ("codex-2", "output"), ("codex-2", "reasoning")]:
        entry = deepcopy(next(r for r in rows if r["metric"].get("kind") == "input"))
        entry["metric"].update(account=account, provider=ACCOUNTS[account], kind=kind)
        for value in entry["values"]:
            growth = {"output": 20, "cached_input": 10, "reasoning": 0}[kind]
            value[1] = str(10 if value[0] == 1797618200 else 10 + growth)
        rows.insert(-1, entry)
LIMITS = {"attempts": 6, "tokens": 560, "requests": 2}


def restart(body, value="0"):
    stamp = body["data"]["result"][-1]["values"][-1][0]
    metric = dict(TARGET, __name__=cap.RESTARTS, uid="uid", container="router")
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": metric, "values": [[stamp, value]]}]}}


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
        self.enterContext(redirect_stderr(io.StringIO()))
        self.http = self.enterContext(patch.object(cap.http.client, "HTTPConnection"))
        self.connection = self.http.return_value
        self.enterContext(patch.object(cap, "plan", return_value=PLAN))
        self.legacy = self.enterContext(patch.object(cap, "legacy", return_value=0))
        self.journal = self.enterContext(patch("cap_journal.request", side_effect=self.rows))
        self.status = self.enterContext(patch.object(cap, "reviewer", return_value={"paused": True, "jobs": []}))

    def rows(self, url, env, **changes):
        if "key_old" in url:
            return [], {}
        provider = "claude" if "key_a" in url else "codex"
        return ([row(provider, provider, **changes)] if self.clock() else []), {}

    def advance(self, seconds):
        self.clock.return_value += seconds
        self.now.return_value += seconds

    def responses(self, *bodies):
        def response(body):
            data = io.BytesIO(json.dumps(body).encode())
            data.status = 200
            return data
        self.connection.getresponse.side_effect = [
            response(part) for b in bodies for part in (b, restart(b))]

    def run_watch(self, *args):
        with patch.object(sys, "argv", ["cap_watch_prom", "--plan", "plan", *args]):
            return cap.main()

    def legacy_rows(self, url, env):
        if not self.clock() or "key_old" not in url:
            return [], {}
        key, provider = ("key_old_a", "claude") if "key_old_a" in url else ("key_old_b", "codex")
        return [row(provider, "old-" + provider, principalId="key:" + key)], {}

    def test_legacy_and_packaged_share_one_route_allowance(self):
        after_cut = self.isolated()
        for series in after_cut["data"]["result"]:
            first, last = series["values"]
            last[:] = [1797618235, str(2 * int(last[1]) - int(first[1]))]
        self.responses(BEFORE, self.isolated(), after_cut)
        self.journal.side_effect = self.legacy_rows
        guard = cap.Guard(dict(LIMITS, requests=4), PLAN)
        self.advance(5)
        self.legacy.return_value = 1
        self.assertFalse(guard.check(draining_legacy=True))
        self.assertTrue(guard.settled)
        self.assertEqual(guard.delta["requests"], 2)
        self.legacy.side_effect = AssertionError("no textfile after stop")
        self.journal.side_effect = lambda url, env: (
            self.legacy_rows(url, env) if "key_old" in url else self.rows(url, env))
        self.advance(5)
        self.assertEqual(guard.check(), {"requests"})
        self.assertEqual(guard.delta, {"requests": 4, "attempts": 4, "tokens": 520})

    def test_legacy_missing_reply_and_post_drain_activity_trip(self):
        for drained in [False, True]:
            with self.subTest(drained=drained):
                self.clock.return_value = 0
                self.responses(BEFORE, BEFORE, self.isolated())
                self.journal.side_effect = self.legacy_rows
                guard = cap.Guard(LIMITS, PLAN)
                self.assertFalse(guard.check(draining_legacy=drained))
                self.advance(5)
                with self.assertRaisesRegex(cap.Trip, "after drain" if drained else "legacy replies"):
                    guard.check(draining_legacy=True)

    def test_dead_tee_rings_on_stderr(self):
        self.connection.getresponse.side_effect = TimeoutError()
        with patch("sys.stdout") as out, patch("sys.stderr", new=io.StringIO()) as err:
            out.write.side_effect = BrokenPipeError()
            self.assertEqual(self.run_watch("--selftest-live", "ids"), 2)
            self.assertIn("\aTRIP", err.getvalue())
            self.assertIn(cap.STOP, err.getvalue())

    def test_later_call_cannot_explain_earlier_scrape(self):
        self.responses(BEFORE, self.isolated())
        guard = cap.Guard(dict.fromkeys(cap.FIELDS, 1000), PLAN)
        self.advance(10)
        self.journal.side_effect = lambda *args: self.rows(*args, endedAt=1797618232001)
        with self.assertRaisesRegex(cap.Trip, "disagree"):
            guard.check()

    def test_scrape_edge_and_pending_newer_journal(self):
        for offset in (-2000, 2000, 2001):
            with self.subTest(offset=offset):
                self.clock.return_value = 0
                self.now.return_value = 1797618227
                self.journal.side_effect = self.rows
                self.responses(BEFORE, self.idle_scrape(1797618230))
                guard = cap.Guard(LIMITS, PLAN)
                self.advance(10)
                self.journal.side_effect = lambda *args: self.rows(*args, endedAt=1797618230000 + offset)
                self.assertFalse(guard.check())
                self.assertFalse(guard.settled)

    def test_unsettled_deadline_stops_heartbeats(self):
        # Healthy, advancing scrapes. A journal entry remains open indefinitely.
        self.journal.side_effect = lambda url, env: (
            [row(status="open", endedAt=None)] if self.clock() and "key_a" in url else [], {})

        def tick(seconds):
            self.advance(seconds)
            self.assertLessEqual(self.clock(), cap.POLL + cap.MAX_AGE, "continued past deadline")

        self.sleep.side_effect = tick
        self.responses(*[self.idle_scrape(1797618227 + i * 5) for i in range(11)])
        with TemporaryDirectory(dir=".") as name, self.assertRaisesRegex(cap.Trip, "reconciliation deadline"):
            cap.watch(LIMITS, Path(name) / "finish", PLAN)
        beats = [float(line.split()[2]) for line in self.output.getvalue().splitlines()
                 if line.startswith("HEARTBEAT prom")]
        self.assertLess(beats[-1] - beats[0], cap.POLL + cap.MAX_AGE)

    def test_exact_thresholds_include_retry_and_new_series_exclude_other_route_requests(self):
        for field in cap.FIELDS:
            with self.subTest(field=field):
                self.responses(BEFORE, AFTER)
                self.clock.return_value = 0
                self.now.return_value = 1797618227
                guard = cap.Guard({k: n + (k != field) for k, n in LIMITS.items()}, PLAN)
                self.advance(5)
                self.assertEqual(guard.check(), {field})
                self.assertEqual(guard.delta, LIMITS)

    def test_missing_at_baseline(self):
        for labels in [{"route": "pool-codex"}, {"route": "pool-claude"}, {"__name__": "up"},
                       {"__name__": "llm_router_tokens_total", "provider": "claude"},
                       {"__name__": "llm_router_attempts_total", "provider": "codex"}]:
            with self.subTest(labels=labels), self.assertRaisesRegex(cap.Trip, "missing"):
                cap.parse(without(BEFORE, **labels)["data"]["result"], ACCOUNTS)

    def test_missing_one_series_reset_hidden_by_growth_and_stale_scrape(self):
        reset = deepcopy(AFTER)
        reset["data"]["result"][0]["values"][-1][1] = "9"  # total still grows
        stale = deepcopy(AFTER)
        stale["data"]["result"][0]["values"].pop()
        missing = without(AFTER, kind="output")
        for reason, body in [("missing tokens series", missing), ("counter reset", reset), ("stale", stale)]:
            with self.subTest(reason=reason):
                self.responses(BEFORE, body)
                self.clock.return_value = 0
                self.now.return_value = 1797618227
                guard = cap.Guard(LIMITS, PLAN)
                self.advance(5)
                with self.assertRaisesRegex(cap.Trip, reason):
                    guard.check()

    def test_repeated_fresh_scrape_allowed_until_timestamp_stalls(self):
        self.responses(*([BEFORE] * 5))
        guard = cap.Guard(LIMITS, PLAN)
        self.journal.side_effect = None
        self.journal.return_value = [], {}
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
                cap.parse(body["data"]["result"], ACCOUNTS)
        for body in [dict(BEFORE, warnings=["truncated"]), dict(BEFORE, status="error")]:
            with self.assertRaises(cap.Trip):
                self.responses(body)
                cap.query("up")
        body = deepcopy(BEFORE)
        body["data"]["result"][-1]["values"][-1][1] = "0"
        with self.assertRaisesRegex(cap.Trip, "failed router scrape"):
            cap.parse(body["data"]["result"], ACCOUNTS)

    def test_gap_including_suspended_or_delayed_query(self):
        for late in [False, True]:
            with self.subTest(late=late):
                self.responses(BEFORE)
                guard = cap.Guard(LIMITS, PLAN)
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
        # Only the two authorized calls, with no background or retries.
        after = self.isolated()
        missing = without(after, __name__="llm_router_tokens_total")
        self.responses(BEFORE, after)
        responses = list(self.connection.getresponse.side_effect)
        self.responses(missing, after)
        rest = list(self.connection.getresponse.side_effect)
        self.connection.getresponse.side_effect = responses + rest[:1] + rest[2:]
        with patch.object(Path, "exists", side_effect=[False, True, True]), \
                patch.object(Path, "read_text", return_value='{"claude":"claude","codex-2":"codex"}'):
            self.assertEqual(self.run_watch("--selftest-live", "ids"), 0)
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
        self.assertIn(cap.RESTARTS, queries[1])
        queries = [q for q in queries if cap.RESTARTS not in q]
        self.assertIn('job="llm-router"', queries[0])
        self.assertIn("[45s]", queries[0])
        self.assertEqual([('__name__!="llm_router_tokens_total"' in q) for q in queries],
                         [False, False, True, False])

    def isolated(self):
        after = without(AFTER, outcome="failed")
        for entry in after["data"]["result"]:
            if entry["metric"].get("account") == "codex":
                entry["values"][-1][1] = entry["values"][0][1]
        return after

    def test_wrong_failure_or_no_failure_is_not_proof(self):
        for fault in [AFTER, without(AFTER, route="pool-claude"), dict(AFTER, status="error")]:
            self.clock.return_value = 0
            self.now.return_value = 1797618227
            self.responses(BEFORE, self.isolated(), fault)
            with patch.object(Path, "exists", side_effect=[False, True]), \
                    patch.object(Path, "read_text", return_value='{"claude":"claude","codex-2":"codex"}'):
                self.assertEqual(self.run_watch("--selftest-live", "ids"), 2)
        self.assertNotIn("PASS", self.output.getvalue())

    def test_background_or_wrong_id_cannot_prove_thresholds(self):
        for after in (AFTER, self.isolated()):
            self.clock.return_value = 0
            self.now.return_value = 1797618227
            self.responses(BEFORE, after)
            with patch.object(Path, "exists", side_effect=[False, True]), \
                    patch.object(Path, "read_text", return_value='{"claude":"foreign","codex-2":"codex"}'):
                self.assertEqual(self.run_watch("--selftest-live", "ids"), 2)
        self.assertIn("scrape and journal disagree", self.output.getvalue())
        self.assertIn("probe IDs", self.output.getvalue())

    def test_fresh_frozen_component_and_restart_after_regrowth(self):
        for change in ("restart", "cached_input", "input"):
            self.clock.return_value = 0
            self.now.return_value = 1797618227
            body = deepcopy(AFTER)
            for entry in body["data"]["result"]:
                if entry["metric"].get("kind") == change:
                    entry["values"][-1][1] = entry["values"][0][1]
            self.responses(BEFORE, body)
            guard = cap.Guard(dict.fromkeys(cap.FIELDS, 1000), PLAN)
            if change == "restart":
                with patch.object(cap, "generation", return_value=(("llm-router-1", "uid", 1), 1797618230)):
                    self.advance(5)
                    with self.assertRaisesRegex(cap.Trip, "restart"):
                        guard.check()
            else:
                self.advance(5)
                with self.assertRaisesRegex(cap.Trip, "disagree"):
                    guard.check()

    def test_missing_account_or_kind_with_provider_still_present(self):
        for labels in [{"account": "codex-2", "kind": "cached_input"}, {"kind": "reasoning"},
                       {"account": "codex-2", "__name__": "llm_router_attempts_total"}]:
            with self.assertRaisesRegex(cap.Trip, "missing"):
                cap.parse(without(BEFORE, **labels)["data"]["result"], ACCOUNTS)

    def test_premature_finish_while_paused_and_idle(self):
        # HOLD is drained, but there is no CUT or owner handoff.
        with TemporaryDirectory(dir=".") as name:
            controls = Path(name)
            finish = controls / "finish"
            steps = iter(["legacy.drained", "hold.start", "hold.ready", "hold.drained", "finish", None])

            def advance(seconds):
                self.advance(seconds)
                marker = next(steps)
                if marker:
                    (controls / marker).touch()

            self.sleep.side_effect = advance
            self.journal.side_effect = None
            self.journal.return_value = [], {}
            self.responses(*[self.idle_scrape(1797618227 + i * 5) for i in range(7)])
            with self.assertRaisesRegex(cap.Trip, "out of order"):
                cap.watch(LIMITS, finish, PLAN)
            self.assertNotIn("FINAL", self.output.getvalue())

    def idle_scrape(self, stamp):
        body = deepcopy(BEFORE)
        for series in body["data"]["result"]:
            series["values"][-1][0] = stamp
        return body

    def test_cut_ready_alone_cannot_authorize_finish(self):
        with TemporaryDirectory(dir=".") as name:
            controls = Path(name)
            for phase in cap.MARKERS[:6]:
                (controls / phase).touch()
            (controls / "finish").touch()
            with self.assertRaisesRegex(cap.Trip, "out of order"):
                cap.markers(controls)
            with self.assertRaisesRegex(cap.Trip, "skipped"):
                cap.advance(6, 8)

    def ordered_finish(self, limit):
        # The last two reads straddle the post-drain scrape.
        self.clock.return_value = 0
        self.now.return_value = 1797618186
        self.responses(*[self.idle_scrape(min(1797618200, 1797618186 + i * 5)) for i in range(9)], AFTER)
        self.journal.side_effect = lambda *args: self.rows(*args) if self.clock() >= 25 else ([], {})
        with TemporaryDirectory(dir=".") as name:
            controls = Path(name)
            (controls / "owner").mkdir()
            steps = iter([*cap.MARKERS, None])

            def advance(seconds):
                self.advance(seconds)
                marker = next(steps)
                if marker == "finish.authorized":
                    (controls / "owner" / marker).touch()
                elif marker:
                    (controls / marker).touch()

            self.sleep.side_effect = advance
            return self.run_watch("--finish-file", str(controls / "finish"), "--attempts", str(limit),
                                  "--tokens", "600", "--requests", "3")

    def test_finish_requires_paused_and_empty_jobs(self):
        for state in ({"paused": False, "jobs": []}, {"paused": True, "jobs": ["busy"]}):
            self.status.return_value = state
            self.assertEqual(self.ordered_finish(7), 2)
        self.assertEqual(self.output.getvalue().count("still active"), 2)

    def test_watch_waits_for_post_drain_scrape_and_checks_limits_first(self):
        for limit in [6, 7]:
            with self.subTest(limit=limit):
                self.assertEqual(self.ordered_finish(limit), 2 if limit == 6 else 0)
        self.assertEqual(self.output.getvalue().count("FINAL"), 1)
        self.assertIn("limit reached: attempts", self.output.getvalue())
        self.assertIn(cap.STOP, self.output.getvalue())

    def test_http_failure_trips_without_echoing_body(self):
        self.connection.getresponse.side_effect = TimeoutError("private")
        self.assertEqual(self.run_watch("--selftest-live", "ids"), 2)
        self.assertIn(cap.STOP, self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())


class LegacyTest(unittest.TestCase):
    def test_legacy_forward(self):
        response = Mock(status=200)
        response.read.return_value = (b'reviewbot_heartbeat_timestamp_seconds{persona="claude"} 1797618210\n'
                                      b'reviewbot_llm_seat_reviews_total{persona="claude",seat="r"} 12\n')
        with patch.object(cap.time, "time", return_value=1797618211) as now, \
                patch.object(cap.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            self.assertEqual(cap.legacy("reviewer-1"), 12)
            now.return_value += 26
            with self.assertRaises(cap.Trip):
                cap.legacy("reviewer-1")


if __name__ == "__main__":
    unittest.main()
