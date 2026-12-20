import json
import unittest
from unittest.mock import Mock, patch

import cap_journal as journal

PLAN = {"reviewer-1": {"key": "key_a", "legacy_key": "key_old_a", "route": "pool-claude", "accounts": ["claude"]},
        "reviewer-2": {"key": "key_b", "legacy_key": "key_old_b", "route": "pool-codex", "accounts": ["codex-2"]}}


def row(provider="claude", rid="probe", **changes):
    account = "claude" if provider == "claude" else "codex-2"
    return dict({"principalId": "key:key_a" if provider == "claude" else "key:key_b",
                 "id": rid, "model": "model", "route": "pool-" + provider, "startedAt": 1797618201000,
                 "endedAt": 1797618210000, "attempts": 1, "status": "complete", "accountId": account,
                 "resolvedTarget": {"provider": provider, "accountId": account}, "incomplete": False,
                 "usage": {"confidence": "exact", "inputTokens": 100, "outputTokens": 20,
                           "cachedInputTokens": 10, "cacheWriteTokens": 5}}, **changes)


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("time.time", return_value=1797618210))
        self.read = self.enterContext(patch.object(journal, "request", return_value=([], {})))
        self.journal = journal.Journal("reviewer-1", PLAN["reviewer-1"])

    def test_one_hour_cache_write_rewrite(self):
        def sample(value):
            return [row(usage=dict(row()["usage"], cacheWrite1hInputTokens=value))], {}

        self.read.return_value = sample(3)
        self.journal.poll()
        self.assertEqual(self.journal.calls["probe"].cache_write_1h, 3)
        self.read.return_value = sample(4)
        with self.assertRaisesRegex(journal.Trip, "regression"):
            self.journal.poll()
        self.read.return_value = sample(6)
        with self.assertRaisesRegex(journal.Trip, "inconsistent"):
            self.journal.poll()

    def test_future_timestamps(self):
        now = 1797618210
        for changes in (dict(endedAt=(now + 3) * 1000),
                        dict(startedAt=(now + 3) * 1000, status="open", endedAt=None)):
            self.read.return_value = [], {}
            ledger = journal.Journal("reviewer-1", PLAN["reviewer-1"])
            self.read.return_value = [row(**changes)], {}
            with self.subTest(changes=changes), \
                    self.assertRaisesRegex(journal.Trip, "future"):
                ledger.poll()

    def test_future_anchor_and_tolerance_boundary(self):
        self.read.return_value = [row(endedAt=1797618212001)], {}
        with self.assertRaisesRegex(journal.Trip, "future"):
            journal.Journal("reviewer-1", PLAN["reviewer-1"])
        self.read.return_value = [row(endedAt=1797618212000)], {}
        self.journal.poll()

    def test_bindings(self):
        path = Mock()
        path.read_text.return_value = json.dumps(PLAN)
        self.assertEqual(journal.plan(path), PLAN)
        with patch.object(journal, "HOSTS", {"reviewer-1": 18478}), self.assertRaises(journal.Trip):
            journal.plan(path)
        for override in [{"route": "pool-codex"}, {"key": "key_b"}, {"accounts": []}, {"accounts": ["codex-2"]}]:
            path.read_text.return_value = json.dumps({**PLAN, "reviewer-1": PLAN["reviewer-1"] | override})
            with self.assertRaises(journal.Trip):
                journal.plan(path)

    def test_window_keys_cannot_be_swapped_or_reused(self):
        path = Mock()
        bindings = {h: dict(PLAN[h], key=key, legacy_key=old)
                    for h, (key, old) in journal.WINDOW_KEYS.items()}
        path.read_text.return_value = json.dumps(bindings)
        self.assertEqual(journal.plan(path), bindings)
        first = bindings["reviewer-1"]
        for key, old in [(first["legacy_key"], first["key"]), (first["key"], first["key"]),
                         (first["key"], "key_old_b")]:
            path.read_text.return_value = json.dumps({
                **bindings, "reviewer-1": dict(first, key=key, legacy_key=old)})
            with self.assertRaises(journal.Trip):
                journal.plan(path)

    def test_masked_zero_unknown_partial_or_wrong_seat(self):
        for bad in [row(usage=dict(row()["usage"], inputTokens=0, outputTokens=0, cachedInputTokens=0,
                                  cacheWriteTokens=0)), row(usage=dict(row()["usage"], confidence="estimated")),
                    row(accountId="other"), row(attempts=2), row(route="pool-codex"),
                    row(usage=dict(row()["usage"], cachedInputTokens=96)), row(incomplete=True)]:
            self.read.return_value = [row(rid="good"), bad], {}
            with self.assertRaises(journal.Trip):
                self.journal.poll()

    def test_read_keeps_components_and_detects_rewrites(self):
        self.read.return_value = [row()], {}
        self.journal.poll()
        self.assertEqual(self.journal.calls["probe"].cache_write, 5)
        for rows in [[], [row(usage=dict(row()["usage"], cachedInputTokens=9))]]:
            self.read.return_value = rows, {}
            with self.assertRaisesRegex(journal.Trip, "regression"):
                self.journal.poll()

    def test_lost_anchor(self):
        self.read.return_value = [row()], {}
        ledger = journal.Journal("reviewer-1", PLAN["reviewer-1"])
        self.read.return_value = [row(rid="new")], {}
        with self.assertRaisesRegex(journal.Trip, "anchor"):
            ledger.poll()
