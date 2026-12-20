import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit


HEAD = "a" * 40
PR = dict(number=9, id=90, title="work", user=dict(login="author", id=10), head=dict(sha=HEAD),
          base=dict(ref="main", sha="b" * 40), labels=[], mergeable=True, updated_at="now")
POLICY = dict(v=2, merge_personas=["claude", "codex"], guarded_paths=["ci/"], unattended_authors=[],
              merge_authors=["author"], merge_authors_by_repo={}, owner_approvers=["owner"],
              owner_approvers_by_repo={}, owner_approval_paths=["private/"], owner_approval_paths_by_repo={})


def approval(uid, login, persona):
    return dict(id=uid, user=dict(login=login, id=uid), commit_id=HEAD, state="APPROVED",
                official=True, dismissed=False, stale=False, submitted_at="now",
                body=f"<!-- review-bot:v1 persona={persona} head={HEAD} verdict=clean -->")


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.reviews = [approval(47, "reviewer-claude", "claude"), approval(48, "reviewer-codex", "codex")]
        self.files = [dict(filename="new")]
        self.hidden = 0
        self.ci = "success"
        self.statuses = []
        self.get = patch.object(audit, "get", self.fake)
        self.get.start()
        self.addCleanup(self.get.stop)

    def fake(self, path, **q):
        if path == "/settings/api":
            return {"max_response_items": 2}, {}
        if path.endswith("/pulls"):
            self.assertEqual(q["state"], "open")
            rows = [PR] if "ailab" in path else []
        elif path.endswith("/status"):
            start = (q["page"] - 1) * q["limit"]
            return dict(state=self.ci, statuses=self.statuses[start:start + q["limit"]],
                        total_count=len(self.statuses)), {}
        elif path.endswith("/files"):
            rows = self.files
        else:
            self.assertTrue(path.endswith("/reviews"))
            rows = [None] * self.hidden + self.reviews
        start = (q["page"] - 1) * q["limit"]
        return list(filter(None, rows[start:start + q["limit"]])), {"x-total-count": str(len(rows))}

    def row(self, **kw):
        return audit.ledger("cchifor/ailab", dict(PR, **kw), 2, POLICY)

    def test_freeze_diff_legacy_and_new(self):
        old = self.row()
        old.pop("blocks")
        old.pop("ci_by_context")
        self.ci = "pending"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "old").write_text(json.dumps([old, dict(old, number=10, draft=True)]))
            (out / "policy").write_text(json.dumps(POLICY))
            with patch.object(sys, "argv", ["audit", tmp, "--policy", str(out / "policy"), "--diff", str(out / "old")]):
                audit.main()
            data = json.loads(next(out.glob("*.json")).read_text())
            self.assertEqual(len(data["repos"]), 11)
            self.assertEqual(data["first_sweep"]["pending_ci"], ["cchifor/ailab#9"])
            self.assertEqual(data["diff"]["previous_sweep"]["ready"], ["cchifor/ailab#9"])
            self.assertEqual(data["diff"]["gone"], ["cchifor/ailab#10"])
            self.assertEqual(data["diff"]["changed"], {"cchifor/ailab#9": ["ci"]})
            self.assertIn("pending_ci", next(out.glob("*.md")).read_text())
            self.assertFalse(audit.compare(data, [self.row()])["changed"])

    def test_replaced_success_context_changes_diff_at_same_count(self):
        self.statuses = [dict(context="build", status="success")]
        old = self.row()
        self.statuses = [dict(context="test", status="success")]
        new = self.row()
        self.assertEqual((new["ci"], new["ci_contexts"]), ("success", 1))
        self.assertEqual(audit.compare([old], [new])["changed"], {"cchifor/ailab#9": ["ci_by_context"]})

    def test_context_states_across_pages_ignore_order(self):
        self.ci = "pending"
        self.statuses = [dict(context="unit", status="success"), dict(context="lint", status="pending"),
                         dict(context="build", status="pending")]
        old = self.row()
        self.assertEqual(list(old["ci_by_context"].items()),
                         [("build", "pending"), ("lint", "pending"), ("unit", "success")])
        self.statuses.reverse()
        self.assertFalse(audit.compare([old], [self.row()])["changed"])
        self.statuses[0]["status"] = "success"
        self.assertEqual(audit.compare([old], [self.row()])["changed"], {"cchifor/ailab#9": ["ci_by_context"]})

    def test_incomplete_or_inconsistent_status_refused(self):
        first = dict(state="success", statuses=[dict(context=c, status="success") for c in ("a", "b")],
                     total_count=3)
        last = dict(first, statuses=[dict(context="c", status="success")])
        for bad in [dict(first, statuses=[]), dict(first, statuses=first["statuses"][:1]),
                    dict(last, total_count=4), dict(last, state="pending"), dict(last, total_count=None),
                    dict(last, statuses=[dict(context="c")])]:
            with self.subTest(bad=bad), patch.object(audit, "get", side_effect=[(first, {}), (bad, {})]), \
                    self.assertRaises(ValueError):
                audit.combined_status("/status", 2)
        with patch.object(audit, "get", return_value=(first, {"x-total-count": "4"})), self.assertRaises(ValueError):
            audit.combined_status("/status", 2)

    def test_full_page_with_page_local_count_cannot_hide_more_contexts(self):
        self.statuses = [dict(context=c, status="success") for c in ("a", "b")]
        self.assertEqual(self.row()["ci_contexts"], 2)
        first = dict(state="success", statuses=self.statuses, total_count=2)
        extra = dict(state="success", statuses=[dict(context="c", status="success")], total_count=1)
        with patch.object(audit, "get", side_effect=[(first, {}), (extra, {})]), self.assertRaises(ValueError):
            audit.combined_status("/status", 2)

    def test_empty_raw_page_and_visible_pending(self):
        self.hidden = 2
        self.reviews.append(dict(approval(99, "owner", "codex"), state="PENDING"))
        row = self.row()
        self.assertEqual((row["hidden_drafts"], row["pending"], row["official"]), (2, [99], [47, 48]))
        self.assertIn("pending review", row["blocks"])
        self.reviews.clear()
        self.assertEqual(self.row()["hidden_drafts"], 2)

    def test_rename_consent_objection_and_veto(self):
        self.files[0]["previous_filename"] = "private/file"
        self.assertEqual(self.row()["blocks"], ["consent"])
        owner = approval(11, "owner", "claude")
        self.reviews.append(owner)
        self.assertEqual(self.row()["blocks"], [])
        self.reviews.append(dict(owner, id=55, state="REQUEST_CHANGES", commit_id="c" * 40))
        row = self.row(labels=[dict(name="no-automerge")])
        self.assertEqual(row["objections"], [55])
        self.assertEqual(row["blocks"], ["veto", "consent", "objection"])

    def test_dismissal_keeps_marker_but_loses_credit(self):
        self.reviews[0]["dismissed"] = True
        self.assertEqual(self.row()["blocks"], ["approvals"])
        self.reviews[0]["user"]["id"] = 99
        self.assertIn("verdicts", self.row()["blocks"])
        self.reviews[1]["stale"] = True
        self.assertFalse(self.row()["official"])

    def test_missing_count_and_duplicates_fail(self):
        with patch.object(audit, "get", return_value=([], {})), self.assertRaises(ValueError):
            audit.pages("/reviews", 2)
        self.reviews.append(self.reviews[0])
        with self.assertRaises(ValueError):
            self.row()
