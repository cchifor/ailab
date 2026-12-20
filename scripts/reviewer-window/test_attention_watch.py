import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import attention_watch as watch


class AttentionTest(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "incidents.sqlite"
        self.data = {host: {"prs": [], "candidates": []} for host in watch.HOSTS}
        self.api = self.enterContext(patch.object(watch, "reviewer", side_effect=self.fake))

    def fake(self, host, tool):
        if host not in self.data:
            raise TimeoutError()
        if tool:
            self.assertEqual(tool, "reviewer_attention")
            return {"prs": self.data[host]["prs"]}
        return {"candidates": self.data[host]["candidates"]}

    def run_poll(self, *args):
        db = sqlite3.connect(self.path)
        try:
            db.execute(watch.SCHEMA)
            return watch.poll(db, *args)
        finally:
            db.close()

    def test_persistent_until_recovered_and_accounted(self):
        c = dict(repo="cchifor/ailab", number=4, state="error", head="a", detail="missing reviews page")
        self.data["reviewer-1"]["prs"] = [c]
        self.data["reviewer-1"]["candidates"] = [c]
        self.data["reviewer-2"]["candidates"] = [dict(c, state="forge-error", number=7)]
        self.assertEqual(self.run_poll(), 1)
        self.assertEqual(self.api.call_count, 4)
        self.assertEqual(self.output.getvalue().count("#39 missing reviews page"), 2)
        self.assertIn("cchifor/ailab#7", self.output.getvalue())
        self.assertEqual(self.run_poll(1, "premature"), 2)
        for data in self.data.values():
            data.update(prs=[], candidates=[])
        self.assertEqual(self.run_poll(), 1)
        self.assertEqual(self.run_poll(1, "draft removed, repoll A"), 1)
        self.assertEqual(self.run_poll(2, "repoll B"), 0)
        self.data["reviewer-2"]["prs"] = [c]
        self.assertEqual(self.run_poll(), 1)
        self.assertIn('"id": 3', self.output.getvalue())

    def test_peer_outage_preserves_findings_and_refuses_accounting(self):
        del self.data["reviewer-1"]
        self.data["reviewer-2"]["prs"] = [dict(repo="cchifor/forge", number=i, state="error", detail="bad")
                                          for i in (3, 5)]
        self.assertEqual(self.run_poll(), 2)
        self.data["reviewer-2"]["prs"] = []
        self.assertEqual(self.run_poll(1, "cannot verify"), 2)
        self.assertIn("unaccounted 2 poll FAILED", self.output.getvalue())
