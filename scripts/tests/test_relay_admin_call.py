"""Offline tests for scripts/relay-admin-call.py (no network): login-form parsing, redaction, the
allowlist and argument validation. The live flow is exercised by `relay-operator.py call me`."""
import importlib.util
import io
import pathlib
import sys
import unittest
from unittest import mock

_MOD_PATH = pathlib.Path(__file__).resolve().parents[1] / "relay-admin-call.py"
_spec = importlib.util.spec_from_file_location("relay_admin_call", _MOD_PATH)
rac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rac)  # no I/O at import time

LOGIN_PAGE = """<html><body>
<div class="pf-v5-c-alert kc-feedback-text"><span id="input-error">Invalid username or password.</span></div>
<form id="kc-form-login" onsubmit="return true;"
 action="https://id.chifor.me/realms/relay/login-actions/authenticate?session_code=abc&amp;execution=e1&amp;client_id=relay&amp;tab_id=t1"
 method="post">
<input tabindex="1" id="username" name="username" type="text" autofocus>
<input id="password" name="password" type="password">
<input type="hidden" id="id-hidden-input" name="credentialId" value="">
<input type="hidden" name="rememberMe" value="off">
</form></body></html>"""


class LoginForm(unittest.TestCase):
    def test_action_unescaped_and_hidden_fields_kept(self):
        f = rac._LoginForm()
        f.feed(LOGIN_PAGE)
        self.assertEqual(
            f.action,
            "https://id.chifor.me/realms/relay/login-actions/authenticate?session_code=abc&execution=e1&client_id=relay&tab_id=t1")
        self.assertEqual(f.fields, {"credentialId": "", "rememberMe": "off"})  # visible inputs are not copied
        self.assertIn("Invalid username or password", f.feedback)

    def test_no_form(self):
        f = rac._LoginForm()
        f.feed("<html><form id='kc-update-profile-form' action='x'></form></html>")
        self.assertIsNone(f.action)


class Redaction(unittest.TestCase):
    def test_secret_and_generation_fields_redacted_recursively(self):
        out = rac.redact({"enrollmentToken": "SECRET", "recoveryGeneration": "GEN",
                          "items": [{"token": "T2", "state": "ready"}], "nullToken": None})
        flat = repr(out)
        for s in ("SECRET", "GEN", "T2"):
            self.assertNotIn(s, flat)
        self.assertEqual(out["items"][0]["state"], "ready")


class Arguments(unittest.TestCase):
    def run_main(self, *argv, stdin="pw\n"):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["relay-admin-call.py", *argv]), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                mock.patch.object(sys, "stderr", err), \
                mock.patch.object(rac, "login", side_effect=AssertionError("must not reach login")):
            with self.assertRaises(SystemExit) as cm:
                rac.main()
        return cm.exception.code, err.getvalue()

    def test_op_outside_allowlist_refused(self):
        code, err = self.run_main("--username", "u@x", "approve-installation")
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)

    def test_bad_id_and_ttl_refused(self):
        self.assertEqual(self.run_main("--username", "u@x", "get-installation", "../../admin")[0], 2)
        self.assertEqual(self.run_main("--username", "u@x", "enrollment-token",
                                       "b380ff7f-0716-478d-8b01-3d39f30e750b", "--ttl", "5")[0], 2)

    def test_empty_password_refused(self):
        self.assertEqual(self.run_main("--username", "u@x", "me", stdin="\n")[0], 2)

    def test_revoke_needs_uuid_and_expected_name(self):
        self.assertEqual(self.run_main("--username", "u@x", "revoke-agent-key", KEY_ID)[0], 2)
        self.assertEqual(self.run_main("--username", "u@x", "revoke-agent-key", "7ccc8d7a",
                                       "--expect-name", "x")[0], 2)
        self.assertEqual(self.run_main("--username", "u@x", "revoke-agent-key", KEY_ID,
                                       "--expect-name", "  ")[0], 2)


KEY_ID = "7ccc8d7a-0000-4000-8000-000000000001"


def key(**over):
    k = {"id": KEY_ID, "name": "kartra-ai workstation (Claude Code)", "prefix": "rk_7ccc", "source": "device_grant",
         "state": "live", "principalName": "kartra-ai workstation (Claude Code)", "role": "agent",
         "reportedHost": "kartra-ai", "reportedHarness": "claude-code", "createdAt": "2026-12-01T00:00:00Z",
         "activatedAt": "2026-12-01T00:00:01Z", "lastUsedAt": "2026-12-09T00:00:00Z", "expiresAt": None,
         "revokedAt": None, "revokedBy": None, "channelIds": ["c1"], "defaultChannelId": "c1"}
    k.update(over)
    return k


class FakeClient:
    """Answers GET /api/agent-keys from a list and records every call; DELETE marks the key revoked."""

    def __init__(self, keys, delete_status=200, revoke_sticks=True):
        self.keys, self.calls = keys, []
        self.delete_status, self.revoke_sticks = delete_status, revoke_sticks

    def api(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "GET" and path == "/api/agent-keys":
            return 200, {"keys": [dict(k) for k in self.keys]}
        if method == "DELETE" and path.startswith("/api/agent-keys/"):
            kid = path.rsplit("/", 1)[1]
            if self.revoke_sticks:
                for k in self.keys:
                    if k["id"] == kid:
                        k.update(state="revoked", revokedAt="2026-12-19T09:00:00Z", revokedBy="u-op")
            return self.delete_status, {"keyId": kid, "principalId": "p1", "revoked": True}
        raise AssertionError(f"unexpected call {method} {path}")


class AgentKeys(unittest.TestCase):
    def test_view_keeps_only_the_listed_fields(self):
        v = rac.key_view(key(tokenHash="HASH-VALUE", token="TOKEN-VALUE"))
        self.assertEqual(set(v), set(rac.KEY_FIELDS))
        for s in ("HASH-VALUE", "TOKEN-VALUE"):
            self.assertNotIn(s, repr(v))

    def test_match_on_id_name_principal_or_host(self):
        k = rac.key_view(key())
        for t in ("7ccc8d7a", "KARTRA", "claude code", "kartra-ai"):
            self.assertTrue(rac.key_matches(k, t), t)
        self.assertFalse(rac.key_matches(k, "specpulse"))

    def test_refusals(self):
        name = "kartra-ai workstation (Claude Code)"
        self.assertIn("no agent key", rac.revoke_refusal(None, name, None))
        self.assertIn("not 'other'", rac.revoke_refusal(rac.key_view(key()), "other", None))
        self.assertIn("reported host", rac.revoke_refusal(rac.key_view(key()), name, "97669703f7cd"))
        self.assertIn("already revoked", rac.revoke_refusal(rac.key_view(key(state="revoked")), name, None))
        self.assertIsNone(rac.revoke_refusal(rac.key_view(key()), name, "kartra-ai"))

    def test_revoke_checks_sends_one_delete_and_reads_back(self):
        c = FakeClient([key(), key(id="ef8660af-0000-4000-8000-000000000002", name="specpulse controller")])
        out = rac.revoke_key(c, KEY_ID, "kartra-ai workstation (Claude Code)", None)
        self.assertTrue(out["revoked"])
        self.assertEqual(c.calls, [("GET", "/api/agent-keys"), ("DELETE", f"/api/agent-keys/{KEY_ID}"),
                                   ("GET", "/api/agent-keys")])
        self.assertEqual(out["before"]["state"], "live")
        self.assertEqual(out["after"]["state"], "revoked")
        self.assertEqual(c.keys[1]["state"], "live")  # the other key is untouched

    def test_wrong_name_sends_nothing(self):
        c = FakeClient([key()])
        with self.assertRaises(rac.Fail):
            rac.revoke_key(c, KEY_ID, "Codex", None)
        self.assertEqual(c.calls, [("GET", "/api/agent-keys")])

    def test_failed_delete_and_missing_read_back_are_failures(self):
        with self.assertRaises(rac.Fail):
            rac.revoke_key(FakeClient([key()], delete_status=403), KEY_ID,
                           "kartra-ai workstation (Claude Code)", None)
        out = rac.revoke_key(FakeClient([key()], revoke_sticks=False), KEY_ID,
                             "kartra-ai workstation (Claude Code)", None)
        self.assertFalse(out["revoked"])  # main() turns this into a failure exit


if __name__ == "__main__":
    unittest.main()
