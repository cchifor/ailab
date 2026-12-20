import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import attention_watch as watch


class AttentionTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "incidents #1.sqlite"
        self.data = {host: {"prs": [], "candidates": []} for host in watch.HOSTS}
        self.api = self.enterContext(patch.object(watch, "reviewer", side_effect=self.fake))

    def fake(self, host, tool):
        if host not in self.data:
            raise TimeoutError()
        if tool:
            self.assertEqual(tool, "reviewer_attention")
            return {"prs": self.data[host]["prs"]}
        return {"candidates": self.data[host]["candidates"]}

    def cli(self, *args):
        with patch.object(sys, "argv", ["attention_watch", str(self.path), *args]):
            return watch.main()

    def test_missing_or_uninitialized_ledger_refused_before_poll(self):
        for args in [("--once",), (), ("--account", "1", "--note", "resolved")]:
            self.assertEqual(self.cli(*args), 2)
            self.assertFalse(self.path.exists())
        self.path.touch()
        self.assertEqual(self.cli("--once"), 2)
        self.api.assert_not_called()

    def test_init_is_exclusive_and_does_not_poll(self):
        self.assertEqual(self.cli("--init"), 0)
        self.assertEqual(self.cli("--init"), 2)
        self.api.assert_not_called()
        self.assertEqual(self.cli("--once"), 0)

    def test_persistent_until_recovered_and_accounted(self):
        self.assertEqual(self.cli("--init"), 0)
        c = dict(repo="cchifor/ailab", number=4, state="error", head="a", detail="missing reviews page")
        self.data["reviewer-1"]["prs"] = [c]
        self.data["reviewer-1"]["candidates"] = [c]
        self.data["reviewer-2"]["candidates"] = [dict(c, state="forge-error", number=7)]
        self.assertEqual(self.cli("--once"), 1)
        self.assertEqual(self.api.call_count, 4)
        self.assertEqual(self.output.getvalue().count("#39 missing reviews page"), 2)
        self.assertIn("cchifor/ailab#7", self.output.getvalue())
        self.assertEqual(self.cli("--account", "1", "--note", "premature"), 2)
        for data in self.data.values():
            data.update(prs=[], candidates=[])
        self.assertEqual(self.cli("--once"), 1)
        self.assertEqual(self.cli("--account", "1", "--note", "draft removed, repoll A"), 1)
        self.assertEqual(self.cli("--account", "2", "--note", "repoll B"), 0)
        self.data["reviewer-2"]["prs"] = [c]
        self.assertEqual(self.cli("--once"), 1)
        self.assertIn('"id": 3', self.output.getvalue())

    def test_peer_outage_preserves_findings_and_refuses_accounting(self):
        self.assertEqual(self.cli("--init"), 0)
        del self.data["reviewer-1"]
        self.data["reviewer-2"]["prs"] = [dict(repo="cchifor/forge", number=i, state="error", detail="bad")
                                          for i in (3, 5)]
        self.assertEqual(self.cli("--once"), 2)
        self.data["reviewer-2"]["prs"] = []
        self.assertEqual(self.cli("--account", "1", "--note", "cannot verify"), 2)
        self.assertIn("unaccounted 2 poll FAILED", self.output.getvalue())
