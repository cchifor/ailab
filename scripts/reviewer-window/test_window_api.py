import os
import unittest
from unittest.mock import patch

import audit
import window_api


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GITEA_TOKEN": "fixture", "REVIEWER_READ_TOKEN": "fixture"}))
        self.opener = self.enterContext(patch("window_api.urllib.request.build_opener")).return_value
        self.response = self.opener.open.return_value.__enter__.return_value
        self.response.read.return_value = b'{"instance":"reviewer-1"}'

    def test_read_only_audit(self):
        audit.get("/repos/cchifor/ailab/pulls", state="open")
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://git.chifor.me/api/v1/repos/cchifor/ailab/pulls?state=open")
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 10)
        self.assertIn("dev-worker-3", req.get_header("User-agent"))
        self.assertTrue(req.get_header("Authorization").startswith("token "))
        self.assertIsNone(window_api.NoRedirect().redirect_request())

    def test_tool_and_wrong_tunnel(self):
        window_api.reviewer("reviewer-1", "reviewer_attention")
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:18478/api/v1/tools/reviewer_attention")
        self.assertEqual((req.get_method(), req.data), ("POST", b"{}"))
        self.assertTrue(req.get_header("Authorization").startswith("Bearer "))
        with self.assertRaisesRegex(ValueError, "wrong reviewer tunnel"):
            window_api.reviewer("reviewer-2")
        self.assertEqual(self.opener.open.call_args.args[0].full_url, "http://127.0.0.1:28478/api/v1/status")
