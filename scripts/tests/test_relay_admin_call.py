"""Offline tests for scripts/relay-admin-call.py (no network): login-form parsing, redaction, the
allowlist and argument validation. The live flow is exercised by `relay-operator.py call me`."""
import ast
import http.client
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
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
NAME = "kartra-ai workstation (Claude Code)"
NOW = 1797670000.0  # 2026-12-19T08:46:40Z
LONG_AGO = "2026-12-09T00:00:00.000Z"


def key(**over):
    k = {"id": KEY_ID, "name": NAME, "prefix": "rk_7ccc", "source": "device_grant", "state": "live",
         "principalName": "principal-zeta", "role": "agent", "reportedHost": "host-omega",
         "reportedHarness": "claude-code", "createdAt": "2026-12-01T00:00:00Z", "activatedAt": "2026-12-01T00:00:01Z",
         "lastUsedAt": LONG_AGO, "expiresAt": None, "revokedAt": None, "revokedBy": None, "channelIds": ["c1"],
         "defaultChannelId": "c1"}
    k.update(over)
    return k


class FakeClient:
    """GET /api/agent-keys answers from a list; DELETE answers `delete_status`/`delete_body` and revokes the key
    only when `commits` (by default: exactly when the status is 200). Every call is recorded."""

    def __init__(self, keys, delete_status=200, delete_body="default", commits=None, delete_raises=False,
                 read_back_fails=False):
        self.keys, self.calls = keys, []
        self.delete_status, self.delete_body, self.delete_raises = delete_status, delete_body, delete_raises
        self.commits = (delete_status == 200) if commits is None else commits
        self.read_back_fails = read_back_fails

    def api(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "GET" and path == "/api/agent-keys":
            if self.read_back_fails and any(m == "DELETE" for m, _ in self.calls):
                return 502, None
            return 200, {"keys": [dict(k) for k in self.keys]}
        if method == "DELETE" and path.startswith("/api/agent-keys/"):
            kid = path.rsplit("/", 1)[1]
            if self.commits:
                for k in self.keys:
                    if k["id"] == kid:
                        k.update(state="revoked", revokedAt="2026-12-19T09:00:00Z", revokedBy="u-op")
            if self.delete_raises:
                raise TimeoutError("timed out")
            body = {"keyId": kid, "principalId": "p1", "revoked": True} if self.delete_body == "default" \
                else self.delete_body
            return self.delete_status, body
        raise AssertionError(f"unexpected call {method} {path}")


SEQ = [("GET", "/api/agent-keys"), ("DELETE", f"/api/agent-keys/{KEY_ID}"), ("GET", "/api/agent-keys")]


class AgentKeys(unittest.TestCase):
    def revoke(self, c, **kw):
        return rac.revoke_key(c, KEY_ID, NAME, kw.pop("host", None), now=NOW, **kw)

    def test_view_keeps_only_the_listed_fields(self):
        v = rac.key_view(key(tokenHash="HASH-VALUE", token="TOKEN-VALUE"))
        self.assertEqual(set(v), set(rac.KEY_FIELDS))
        for s in ("HASH-VALUE", "TOKEN-VALUE"):
            self.assertNotIn(s, repr(v))

    def test_match_on_each_searchable_field(self):
        k = rac.key_view(key())
        for t in ("7ccc8d7a", "KARTRA-AI WORKSTATION", "principal-zeta", "host-omega"):
            self.assertTrue(rac.key_matches(k, t), t)  # each needle occurs in exactly one field
        for t in ("specpulse", "claude-code", "rk_7ccc"):  # harness and prefix are not searched
            self.assertFalse(rac.key_matches(k, t), t)

    def test_refusals(self):
        r = lambda k, name=NAME, host=None, allow=False: rac.revoke_refusal(k, name, host, NOW, allow)  # noqa: E731
        self.assertIn("no agent key", r(None))
        self.assertIn("not 'other'", r(rac.key_view(key()), "other"))
        self.assertIn("reported host", r(rac.key_view(key()), host="97669703f7cd"))
        self.assertIn("already revoked", r(rac.key_view(key(state="revoked"))))
        recent = rac.key_view(key(lastUsedAt="2026-12-19T08:00:00.000Z"))
        self.assertIn("--allow-recently-used", r(recent))
        self.assertIsNone(r(recent, allow=True))
        self.assertIn("--allow-recently-used", r(rac.key_view(key(lastUsedAt=(NOW - 3600) * 1000))))  # epoch ms
        self.assertIsNone(r(rac.key_view(key(lastUsedAt=None))))  # never used
        for odd in ("yesterday", "", True, {"t": 1}):  # present but unreadable: refused unless explicitly allowed
            self.assertIn("cannot read the key's lastUsedAt", r(rac.key_view(key(lastUsedAt=odd))), odd)
            self.assertIsNone(r(rac.key_view(key(lastUsedAt=odd)), allow=True))
        # the hub's JSON form of a timestamptz (Fastify serializes pg Dates as ISO 8601 with milliseconds and Z)
        self.assertEqual(rac.epoch_s("2026-12-18T05:55:00.123Z"), 1797573300.123)
        self.assertIsNone(r(rac.key_view(key()), host="host-omega"))

    def test_revoke_sends_one_delete_and_decides_by_read_back(self):
        c = FakeClient([key(), key(id="ef8660af-0000-4000-8000-000000000002", name="specpulse controller")])
        out = self.revoke(c)
        self.assertIs(out["revoked"], True)
        self.assertEqual(c.calls, SEQ)
        self.assertEqual((out["before"]["state"], out["after"]["state"]), ("live", "revoked"))
        self.assertNotIn("unexpected", out["delete"])
        self.assertEqual(c.keys[1]["state"], "live")  # the other key is untouched

    def test_refusals_send_nothing(self):
        for c, kw in ((FakeClient([key()]), {"name": "Codex"}),
                      (FakeClient([key(lastUsedAt="2026-12-19T08:30:00Z")]), {})):
            with self.assertRaises(rac.Fail):
                rac.revoke_key(c, KEY_ID, kw.get("name", NAME), None, now=NOW)
            self.assertEqual(c.calls, [("GET", "/api/agent-keys")])

    def test_refused_delete_reads_back_not_revoked(self):
        c = FakeClient([key()], delete_status=403, delete_body={"error": "FORBIDDEN"})
        out = self.revoke(c)
        self.assertEqual(c.calls, SEQ)
        self.assertIs(out["revoked"], False)
        self.assertEqual(out["delete"]["status"], 403)
        self.assertTrue(out["delete"]["unexpected"])
        self.assertEqual(out["after"]["state"], "live")

    def test_odd_answer_that_committed_is_reported_revoked(self):
        for status, body in ((500, None), (204, None), (200, {"ok": True})):
            c = FakeClient([key()], delete_status=status, delete_body=body, commits=True)
            out = self.revoke(c)
            self.assertEqual(c.calls, SEQ)
            self.assertIs(out["revoked"], True, status)
            self.assertTrue(out["delete"]["unexpected"])

    def test_transport_error_after_sending_still_reads_back(self):
        c = FakeClient([key()], delete_raises=True)
        out = self.revoke(c)
        self.assertEqual(c.calls, SEQ)
        self.assertIsNone(out["delete"]["status"])
        self.assertIn("TimeoutError", out["delete"]["error"])
        self.assertIs(out["revoked"], True)

    def test_failed_read_back_is_unknown_not_an_exception(self):
        c = FakeClient([key()], read_back_fails=True)
        out = self.revoke(c)
        self.assertEqual(c.calls, SEQ)
        self.assertIsNone(out["revoked"])
        self.assertIsNone(out["after"])
        self.assertIn("502", out["readBackError"])
        self.assertEqual(out["before"]["state"], "live")  # what was revoked is still reported
        self.assertEqual(out["delete"]["status"], 200)


class RevokeExit(unittest.TestCase):
    """main(): the report is printed in every case once the DELETE is sent; only a read-back `revoked` is 0."""

    def run_main(self, client):
        out, err = io.StringIO(), io.StringIO()
        argv = ["relay-admin-call.py", "--username", "u@x", "revoke-agent-key", KEY_ID, "--expect-name", NAME]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", io.StringIO("pw\n")), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(rac, "Client", return_value=client), mock.patch.object(rac, "login"), \
                mock.patch.object(rac, "logout", return_value=("logout 200, /api/auth/me after 401", True)):
            rc = rac.main()
        return rc, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        rc, out, _ = self.run_main(FakeClient([key()]))
        self.assertEqual(rc, 0)
        self.assertIn('"revoked": true', out)
        rc, out, err = self.run_main(FakeClient([key()], read_back_fails=True))
        self.assertEqual(rc, 2)
        self.assertIn('"before"', out)
        self.assertIn("state UNKNOWN", err)
        self.assertIn(f"list-agent-keys --match {KEY_ID}", err)
        rc, out, err = self.run_main(FakeClient([key()], delete_status=403, delete_body=None))
        self.assertEqual(rc, 2)
        self.assertIn("does NOT show the key revoked", err)


CONN = "b3b1be1a-275c-4a2e-b515-428b39c43171"
HOLDER = "bbb151f1-a615-4e42-a8ef-215134a72dc5"
JOURNAL = "bbe0a6fb-25ea-44f8-8c21-5cba89f07aeb"
OBS_AT = "2026-11-27T10:43:19.123456Z"
OP = "6f1d0c2e-0000-4000-8000-00000000000a"


class FakeHolderHub:
    """GET/POST the v0.25.5 holder-observation routes. The retire commits unless told otherwise; `replay` makes the
    row already gone and the POST answer replayed:true, as after a lost response."""

    def __init__(self, obs=True, retire_status=200, commits=True, drop_key=False, raises=False, read_back_fails=False):
        self.obs = {"holderId": HOLDER, "journalId": JOURNAL, "observedAt": OBS_AT, "admissionPaused": True,
                    "stale": True} if obs else None
        self.retire_status, self.commits, self.drop_key = retire_status, commits, drop_key
        self.raises, self.read_back_fails, self.calls = raises, read_back_fails, []

    def api(self, method, path, payload=None):
        self.calls.append((method, path))
        base = f"/api/connectors/{CONN}/holder-observation"
        if method == "GET" and path == base:
            if self.read_back_fails and any(m == "POST" for m, _ in self.calls):
                return 502, None
            return 200, ({} if self.drop_key else {"observation": self.obs})
        if method == "POST" and path == base + "/retire":
            replayed = self.obs is None
            if self.commits:
                self.obs = None
            if self.raises:
                raise TimeoutError("timed out")
            if self.retire_status != 200:
                return self.retire_status, {"code": "holder_observation_mismatch", "current": self.obs}
            return 200, {"retired": {"holderId": HOLDER}, "observation": None, "operationId": payload["operationId"],
                         "replayed": replayed}
        raise AssertionError(f"unexpected call {method} {path}")


class HolderObservation(unittest.TestCase):
    def retire(self, hub, **kw):
        args = dict(holder=HOLDER, journal=JOURNAL, observed_at=OBS_AT, reason="operator session", op_id=OP)
        args.update(kw)
        return rac.retire_observation(hub, CONN, **args)

    def test_get_requires_the_observation_key(self):
        self.assertEqual(rac.get_observation(FakeHolderHub(), CONN)["holderId"], HOLDER)
        self.assertIsNone(rac.get_observation(FakeHolderHub(obs=False), CONN))
        with self.assertRaises(rac.Fail):
            rac.get_observation(FakeHolderHub(drop_key=True), CONN)  # a missing key is not "absent"

    def test_mismatch_sends_nothing(self):
        for kw in ({"holder": "91e44418-a839-400a-a034-7172cf727f8e"}, {"journal": None},
                   {"observed_at": "2026-11-27T10:43:19.123457Z"}):  # one microsecond off
            hub = FakeHolderHub()
            with self.assertRaises(rac.Fail):
                self.retire(hub, **kw)
            self.assertEqual(hub.calls, [("GET", f"/api/connectors/{CONN}/holder-observation")])

    def test_success_needs_the_reply_and_the_read_back(self):
        hub = FakeHolderHub()
        out = self.retire(hub)
        self.assertIs(out["retired"], True)
        self.assertEqual([m for m, _ in hub.calls], ["GET", "POST", "GET"])
        self.assertEqual((out["status"], out["body"]["operationId"], out["body"]["replayed"]), (200, OP, False))
        self.assertIsNone(out["after"])

    def test_retry_after_a_lost_response_replays(self):
        hub = FakeHolderHub(obs=False)  # the first attempt committed; its answer was lost
        out = self.retire(hub)
        self.assertEqual([m for m, _ in hub.calls], ["GET", "POST", "GET"])  # sent although absent: the hub decides
        self.assertIs(out["body"]["replayed"], True)
        self.assertIs(out["retired"], True)

    def test_refusal_or_ambiguity_is_never_success(self):
        out = self.retire(FakeHolderHub(retire_status=409, commits=False))
        self.assertIs(out["retired"], False)
        self.assertIsNotNone(out["after"])
        out = self.retire(FakeHolderHub(raises=True))           # committed, answer lost
        self.assertIsNone(out["status"])
        self.assertIs(out["retired"], False)                    # reply not seen: rerun with the same id
        out = self.retire(FakeHolderHub(read_back_fails=True))
        self.assertIsNone(out["retired"])
        self.assertIn("readBackError", out)

    def test_main_exit_codes_and_retry_hint(self):
        base = ["relay-admin-call.py", "--username", "u@x", "retire-holder-observation", CONN, "--holder", HOLDER,
                "--journal", JOURNAL, "--observed-at", OBS_AT, "--reason", "operator session", "--operation-id", OP]
        for hub, rc in ((FakeHolderHub(), 0), (FakeHolderHub(raises=True), 2)):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", base), mock.patch.object(sys, "stdin", io.StringIO("pw\n")), \
                    mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
                    mock.patch.object(rac, "Client", return_value=hub), mock.patch.object(rac, "login"), \
                    mock.patch.object(rac, "logout", return_value=("ok", True)):
                self.assertEqual(rac.main(), rc)
            if rc:
                self.assertIn("SAME --operation-id", err.getvalue())

    def test_arguments(self):
        def code(*extra):
            argv = ["relay-admin-call.py", "--username", "u@x", "retire-holder-observation", CONN, "--holder", HOLDER,
                    "--journal", JOURNAL, "--reason", "r", "--operation-id", OP, *extra]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stderr", io.StringIO()), \
                    mock.patch.object(rac, "login", side_effect=AssertionError("must not reach login")):
                with self.assertRaises(SystemExit) as cm:
                    rac.main()
            return cm.exception.code
        self.assertEqual(code("--observed-at", "2026-11-27T10:43:19Z"), 2)          # JS-truncated form refused
        self.assertEqual(code("--observed-at", "2026-11-27 10:43:19.123456+00"), 2)


PROFILE = "fdb56ca5-908b-40ee-94b3-aac735dd8622"


class FakeProfiles:
    def __init__(self, enabled=True, sticks=True):
        self.rows = [{"id": PROFILE, "revision": 2, "connector_id": CONN, "name": "canary-pi-codex", "enabled": enabled,
                      "created_at": "2026-11-20T00:00:00Z", "definition": {"big": "x"}},
                     {"id": PROFILE, "revision": 1, "connector_id": CONN, "name": "canary-pi-codex", "enabled": False}]
        self.sticks, self.calls = sticks, []

    def api(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "GET" and path == "/api/agent-profiles":
            return 200, [dict(r) for r in self.rows]
        if method == "POST" and path == f"/api/agent-profiles/{PROFILE}/revisions/2/revoke":
            assert payload == {}
            if self.sticks:
                self.rows[0]["enabled"] = False
            return 200, {"ok": True}
        raise AssertionError(f"unexpected call {method} {path}")


class LaunchProfiles(unittest.TestCase):
    def test_revoke_checks_name_and_state_then_reads_back(self):
        f = FakeProfiles()
        out = rac.revoke_profile(f, PROFILE, 2, "canary-pi-codex")
        self.assertIs(out["revoked"], True)
        self.assertNotIn("definition", out["before"])           # the projection drops the profile body
        self.assertEqual([m for m, _ in f.calls], ["GET", "POST", "GET"])

    def test_refusals_send_nothing(self):
        for args, f in (((PROFILE, 2, "other"), FakeProfiles()), ((PROFILE, 3, "canary-pi-codex"), FakeProfiles()),
                        ((PROFILE, 2, "canary-pi-codex"), FakeProfiles(enabled=False))):
            with self.assertRaises(rac.Fail):
                rac.revoke_profile(f, *args)
            self.assertEqual(f.calls, [("GET", "/api/agent-profiles")])

    def test_read_back_decides(self):
        self.assertIs(rac.revoke_profile(FakeProfiles(sticks=False), PROFILE, 2, "canary-pi-codex")["revoked"], False)


BINDING = "a0f57684-0000-4000-8000-000000000001"


class FakeRouter:
    def __init__(self, **over):
        self.b = {"id": BINDING, "name": "dw1 canary codex", "host_id": CONN, "grant_spec": {"routes": ["canary-pi-codex"]},
                  "enabled": True, "revision": 3, "generation": 1, "state": "ready", "connection_id": "x",
                  "execution_identity": "c4"}
        self.b.update(over)
        self.calls = []

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/api/router-credentials":
            cred = {"id": "c1", "binding_id": BINDING, "generation": 1, "state": "active", "revoke_requested": False,
                    "remote_acknowledged": False, "cleanup_pending": False, "router_key_id": "key_abc"}
            return 200, {"bindings": [dict(self.b)], "credentials": [cred], "consumers": []}
        if method == "POST" and path == f"/api/router-credentials/{BINDING}/revoke":
            self.b.update(state="revocation_pending", enabled=False)
            return 202, {"bindingId": BINDING}
        raise AssertionError(f"unexpected call {method} {path}")


class FakeRouterKnobs(FakeRouter):
    """FakeRouter whose revoke may not stick, may raise after committing, or whose read-back may fail."""

    def __init__(self, sticks=True, raises=False, read_back_fails=False, **over):
        super().__init__(**over)
        self.sticks, self.raises, self.read_back_fails = sticks, raises, read_back_fails

    def api(self, method, path, payload=None):
        if method == "GET" and self.read_back_fails and any(c[0] == "POST" for c in self.calls):
            self.calls.append((method, path, payload))
            return 502, None
        if method == "POST" and not self.sticks:
            self.calls.append((method, path, payload))
            return 409, {"code": "stale_revision"}
        out = super().api(method, path, payload)
        if method == "POST" and self.raises:
            raise TimeoutError("timed out")
        return out


class FakeFleets:
    """The hub's answers to the three reads of the fleets, with what they must not print beside what they may."""

    def __init__(self, fleets, options, status=200, readiness=None):
        self.answers, self.status, self.calls = {"/api/fleets": fleets, "/api/fleets/options": options, Fleets.ASKED: readiness}, status, []

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        return self.status, self.answers[path]


class Fleets(unittest.TestCase):
    AGENT = {"id": "a1", "name": "one", "state": "ready", "workerId": "w1", "observedAt": 5, "actions": ["fleet.stop"],
             "principalId": "SECRETIVE", "generation": 2}
    FLEET = {"id": "f1", "name": "trial", "state": "active", "installationId": "s1", "blockers": [], "agents": [AGENT],
             "operationId": "SECRETIVE"}
    OPTIONS = {"installations": [{"id": "s1", "name": "site", "available": 1, "capacity": 2, "templates": [
        {"id": "t1", "name": "vm", "egress": "SECRETIVE", "instructionsDigest": "SECRETIVE"}]}], "buses": [{"name": "SECRETIVE"}]}
    SITE = "51730000-0000-4000-8000-000000000001"
    ASKED = f"/api/fleet-operator/readiness?installationId={SITE}"
    # Relay's own answer for a paused site (its tests/fleet-vm-pause.test.ts): what it does not know then is null.
    PAUSED = {"installationId": SITE, "name": "site", "callerEligible": False, "policyEpoch": None, "admitUntil": None, "controlUntil": None,
              "capacity": None, "availableForNewFleet": None, "remainingUses": None, "awaitingSettlement": None, "approvedTemplates": None,
              "newFleetBlockers": ["cluster-not-ready"], "firstAgentBlockers": ["cluster-not-ready"]}

    def test_the_readiness_of_one_site_is_one_read(self):
        taken = {**self.PAUSED, "capacity": 1, "availableForNewFleet": 0, "newFleetBlockers": ["fleet-limit"],
                 "firstAgentBlockers": ["fleet-limit", "agent-limit", "slots-in-use"], "extra": "SECRETIVE"}
        for site in (self.PAUSED, taken):
            hub = FakeFleets(None, None, readiness={"version": 1, "observedAt": 5, "items": [site], "nextAfter": None})
            rc, out, err = run_main(["fleet-readiness", self.SITE], hub)
            self.assertEqual((rc, hub.calls), (0, [("GET", self.ASKED, None)]), err)
            self.assertEqual(json.loads(out), {"status": 200, "installations": [{name: site[name] for name in (
                "installationId", "name", "capacity", "availableForNewFleet", "newFleetBlockers", "firstAgentBlockers")}]})
        for why, items in (("no site", []), ("another site", [{**taken, "installationId": self.SITE[:-1] + "2"}]), ("two", [taken, taken]),
                           ("no list", None), ("no object", ["x"]), ("no blockers", [{"installationId": self.SITE}]),
                           ("one list of them", [{**taken, "newFleetBlockers": None}]), ("no names", [{**taken, "firstAgentBlockers": [7]}])):
            with self.subTest(why):
                self.assertEqual(run_main(["fleet-readiness", self.SITE], FakeFleets(None, None, readiness={"items": items}))[:2], (2, ""))
        for status in (403, 404):
            self.assertEqual(run_main(["fleet-readiness", self.SITE], FakeFleets(None, None, status, {"items": [taken]}))[:2], (2, ""))
        # The command takes only an id. The read by itself makes no second parameter of anything else either.
        hub, odd = FakeFleets(None, None), "a b&after=c"
        hub.answers["/api/fleet-operator/readiness?installationId=a+b%26after%3Dc"] = {"items": [{**taken, "installationId": odd}]}
        self.assertEqual(rac.fleet_readiness(hub, odd)[0]["installationId"], odd)
        for argv in ([], ["site"], [self.SITE.replace("-", "")], [self.SITE, "more"], [self.SITE + "&after=" + self.SITE]):
            with self.subTest(argv), mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", "fleet-readiness", *argv]), \
                    mock.patch.object(sys, "stdin", io.StringIO("pw\n")), mock.patch.object(sys, "stderr", io.StringIO()), \
                    mock.patch.object(rac, "Client", side_effect=AssertionError("no login for it")), self.assertRaises(SystemExit):
                rac.main()

    def test_each_is_one_read_and_prints_the_listed_fields(self):
        for op, path, key in (("list-fleets", "/api/fleets", "fleets"),
                              ("fleet-options", "/api/fleets/options", "installations")):
            with self.subTest(op):
                hub = FakeFleets([self.FLEET], self.OPTIONS)
                rc, out, _ = run_main([op], hub)
                self.assertEqual((rc, hub.calls), (0, [("GET", path, None)]))
                self.assertNotIn("SECRETIVE", out)
                self.assertEqual(json.loads(out)[key][0]["id"], {"fleets": "f1", "installations": "s1"}[key])
        self.assertEqual(rac.list_fleets(FakeFleets([self.FLEET], None))[0]["agents"][0]["state"], "ready")
        self.assertEqual(rac.fleet_options(FakeFleets(None, self.OPTIONS))[0]["templates"], [{"id": "t1", "name": "vm"}])

    def test_an_answer_of_another_shape_is_no_empty_list(self):
        for op, fleets, options in (("list-fleets", None, None), ("list-fleets", [{"id": "f1"}], None), ("list-fleets", {}, None),
                                    ("list-fleets", [{"agents": ["x"]}], None), ("fleet-options", None, {}),
                                    ("fleet-options", None, {"installations": [{"id": "s1"}]})):
            with self.subTest(op, fleets=fleets, options=options):
                self.assertEqual(run_main([op], FakeFleets(fleets, options))[0], 2)
        # An answer with an error status is refused for its status alone: its body is of the right shape here.
        for op in ("list-fleets", "fleet-options"):
            with self.subTest(op, status=403):
                self.assertEqual(run_main([op], FakeFleets([self.FLEET], self.OPTIONS, status=403))[:2], (2, ""))

    def test_neither_takes_an_argument(self):
        for op in ("list-fleets", "fleet-options"):
            with mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", op, "more"]), \
                    mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
                rac.main()


BUS ="b0b0b0b0-0000-4000-8000-000000000001"
THREAD = "7eadbeef-0000-4000-8000-000000000002"
ANSWER = "a11ce000-0000-4000-8000-000000000003"
SECOND = "a11ce000-0000-4000-8000-000000000004"
TASK = "7a5c0000-0000-4000-8000-000000000005"


class FakeBus:
    """The hub's rules for message text on a bus (relay server/conversations/disclosure.ts, bus.ts, attachments.ts):
    metadata for everybody; text of the whole bus while this view's opening is there, and only the DELETE ends it. A
    record says whether there is an opening, also when no text is asked for; with text it has the start of the message
    that is answered. `broken` maps a call (METHOD and the end of its path; "POST records, no text" is a call of its own, and
    so is "POST messages, no task") to what it answers, or raises, instead; a raise comes after the call was carried out, as
    when only the answer is lost. `older` is the cursor of a thread that has more messages than the newest ones of its first
    page."""

    def __init__(self, *messages, attachment="report", broken=None, times=99, older=None):
        self.messages = messages or (self.message(TASK, replyTo=None, sender={"kind": "person"}), self.message(ANSWER))
        self.attachment, self.broken, self.times, self.older = attachment, broken or {}, times, older
        self.calls, self.views, self.open, self.texts = [], [], set(), []

    @staticmethod
    def message(mid, **over):
        return {"id": mid, "threadId": THREAD, "channelId": BUS, "replyTo": TASK, "status": "current", "size": 90,
                "kind": "direct", "intent": None,
                "createdAt": "2026-12-30T10:20:30.456Z", "sender": {"kind": "fleet", "name": "SECRETIVE name"}, **over}

    def api(self, method, path, payload=None, headers=None):
        view = (headers or {}).get("x-relay-view")
        self.calls.append((method, path.removeprefix("/api/conversations/"), payload))
        self.views.append(view)
        end = f"{method} {path.rsplit('/', 1)[1]}" + (", no text" if payload and payload.get("text") is False else "")
        end += ", no task" if end == "POST messages" and "task" not in payload else ""
        answer = self.answer(end, payload, view)
        if end in self.broken and self.times > 0 and not (end == "GET attachment" and view not in self.open):
            self.times -= 1
            if isinstance(self.broken[end], Exception):
                raise self.broken[end]
            return self.broken[end]
        return answer

    def answer(self, end, payload, view):
        refused = 403, {"code": "disclosure_required", "error": "SECRETIVE words"}
        if end == "POST disclosure":
            self.open.add(view)
            return 200, {"busId": BUS, "text": True, "textUntil": "2026-12-30T10:40:00.000Z", "recorded": True}
        if end == "DELETE disclosure":
            if end not in self.broken or self.times < 1 or isinstance(self.broken[end], Exception):
                self.open.discard(view)
            return 200, {"busId": BUS, "text": False, "dropped": True}
        if end == "GET attachment":
            if view not in self.open:
                return refused
            self.texts.append("attachment")
            return 200, {"kind": self.attachment, "text": "diff --git \u00fc SECRETIVE\n", "scope": "SECRETIVE scope", "deadline": 5}
        if end.startswith("POST records"):
            shown = view in self.open and payload["text"]
            self.texts += ["body"] * len(payload["ids"]) if shown else []
            return 200, {"records": [{**m, "parent": {"id": TASK, **({"excerpt": "SECRETIVE start of the task"} if shown else {})},
                                      **({"body": "SECRETIVE summary", "attachment": self.attachment} if shown else {})}
                                     for m in self.messages if m["id"] in payload["ids"]], "text": view in self.open}
        assert end == f"GET {THREAD}", end
        return 200, {"threadId": THREAD, "messages": list(self.messages), "nextCursor": self.older}


class ReadReport(unittest.TestCase):
    OP = ["read-report", BUS, THREAD]

    def setUp(self):  # as relay-operator.py's own `read-report` starts it
        started = mock.patch.dict(os.environ, {rac.READ_REPORT_MARK: "1"})
        started.start()
        self.addCleanup(started.stop)

    def test_without_the_operators_mark_nothing_is_asked(self):
        for mark in (None, "", "0"):
            with self.subTest(mark), mock.patch.dict(os.environ, {rac.READ_REPORT_MARK: mark or ""}), \
                    mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", *self.OP]), \
                    mock.patch.object(sys, "stdin", io.StringIO("pw\n")), mock.patch.object(sys, "stderr", io.StringIO()) as err, \
                    mock.patch.object(rac, "login", side_effect=AssertionError("must not reach login")):
                if mark is None:
                    del os.environ[rac.READ_REPORT_MARK]
                with self.assertRaises(SystemExit) as cm:
                    rac.main()
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("read-report: refused, nothing sent", err.getvalue())

    def test_one_message_is_read_and_the_text_is_closed_before_it_is_handed_out(self):
        hub = FakeBus()
        rc, out, err = run_main(self.OP, hub)
        self.assertEqual(rc, 0, err)
        # The shape that relay's scripts/report-to-pr.mjs takes.
        self.assertEqual(json.loads(out), {
            "version": 1, "kind": "relay-task-report", "threadId": THREAD, "messageId": ANSWER, "sentAt": 1798626030456,
            "scope": "SECRETIVE scope", "summary": "SECRETIVE summary", "report": "diff --git \u00fc SECRETIVE\n"})
        bus = f"buses/{BUS}"
        self.assertEqual(hub.calls, [
            ("GET", f"{bus}/threads/{THREAD}", None),
            ("POST", f"{bus}/disclosure", {}),
            ("POST", "messages/records", {"channelId": BUS, "ids": [ANSWER], "text": True}),
            ("GET", f"{bus}/messages/{ANSWER}/attachment", None),
            ("DELETE", f"{bus}/disclosure", None),
            ("GET", f"{bus}/messages/{ANSWER}/attachment", None)])
        self.assertEqual((hub.texts, hub.open), (["body", "attachment"], set()))
        # The thread is read without a view. All the rest is one view, which no other run has.
        self.assertEqual((hub.views[0], len(set(hub.views[1:]))), (None, 1))
        self.assertRegex(hub.views[1], rac.UUID_RE)
        again = FakeBus()
        run_main(self.OP, again)
        self.assertNotEqual(again.views[1], hub.views[1])
        # What a person reads of it, or a log keeps, has the ids and no text.
        self.assertNotIn("SECRETIVE", err)
        self.assertIn(f"opened bus {BUS}, at the latest until '2026-12-30T10:40:00.000Z'", err)
        self.assertIn("closed again", err)

    def test_nothing_is_opened_unless_one_answer_fits(self):
        m = FakeBus.message
        for name, messages, more in (
                ("only the task", [m(TASK, replyTo=None, sender={"kind": "person"})], []),
                ("a person's word", [m(ANSWER, sender={"kind": "person"})], []),
                ("no sender", [m(ANSWER, sender=None)], []),
                ("a message that starts something", [m(ANSWER, replyTo=None)], []),
                ("withdrawn", [m(ANSWER, status="redacted")], []),
                ("expired", [m(ANSWER, status="expired")], []),
                ("another bus", [m(ANSWER, channelId=TASK)], []),
                ("another thread", [m(ANSWER, threadId=TASK)], []),
                ("no time", [m(ANSWER, createdAt="soon")], []),
                ("two answers", [m(ANSWER), m(SECOND)], []),
                ("another message", [m(ANSWER)], ["--message", SECOND])):
            with self.subTest(name):
                hub = FakeBus(*messages)
                rc, out, err = run_main([*self.OP, *more], hub)
                self.assertEqual((rc, out, len(hub.calls)), (2, "", 1), err)
                self.assertIn("Nothing was opened", err)
                self.assertNotIn("SECRETIVE", err)
        self.assertIn(ANSWER, err)  # the answers that are there are named, so that one can be chosen
        hub = FakeBus(m(ANSWER), m(SECOND))
        rc, out, _ = run_main([*self.OP, "--message", SECOND], hub)
        self.assertEqual((rc, json.loads(out)["messageId"], hub.calls[2][2]["ids"]), (0, SECOND, [SECOND]))
        for answer in ((404, {"code": "not_found"}), (200, {"messages": None}), (200, []),
                       (200, {"messages": [m(ANSWER)]})):  # no word about older messages
            hub = FakeBus(broken={f"GET {THREAD}": answer})
            self.assertEqual((run_main(self.OP, hub)[:2], len(hub.calls)), ((2, ""), 1))

    def test_a_reply_that_is_no_fleet_agents_answer_is_not_opened_even_when_it_is_named(self):
        m = FakeBus.message
        followup = {"intent": "instruction", "sender": {"kind": "holder"}}
        for name, message in (("a listed agent's follow-up task", m(ANSWER, **followup)),
                              ("a fleet agent's request", m(ANSWER, intent="decision")),
                              ("no word about an intent", {k: v for k, v in m(ANSWER).items() if k != "intent"}),
                              ("an agent outside of a fleet", m(ANSWER, sender={"kind": "holder"})),
                              ("a message to the whole bus", m(ANSWER, kind="broadcast"))):
            for more in ([], ["--message", ANSWER]):
                with self.subTest(name, more=more):
                    hub = FakeBus(message)
                    rc, out, err = run_main([*self.OP, *more], hub)
                    self.assertEqual((rc, out, len(hub.calls)), (2, "", 1), err)
                    self.assertIn("Nothing was opened", err)
        # Beside the answer it does not count.
        rc, out, err = run_main(self.OP, FakeBus(m(ANSWER), m(SECOND, **followup)))
        self.assertEqual((rc, json.loads(out)["messageId"]), (0, ANSWER), err)

    def test_one_answer_among_the_newest_messages_is_not_taken_for_the_only_one(self):
        hub = FakeBus(older="41")
        rc, out, err = run_main(self.OP, hub)
        self.assertEqual((rc, out, len(hub.calls)), (2, "", 1), err)
        self.assertIn("answers that fit: 1 among the newest messages, and the thread has older ones", err)
        self.assertIn(ANSWER, err)
        self.assertIn("Nothing was opened", err)
        # Named, it is the one that is meant.
        rc, out, err = run_main([*self.OP, "--message", ANSWER], FakeBus(older="41"))
        self.assertEqual((rc, json.loads(out)["messageId"]), (0, ANSWER), err)

    def test_an_opening_without_relays_answer_is_not_called_closed(self):
        # Relay may still carry it out, after the DELETE and after the refused read.
        for name, answer, seen in (("no answer", TimeoutError("timed out"), "no answer"),
                                   ("a gateway's", (504, {"nonJson": "SECRETIVE words"}), "HTTP 504"),
                                   ("an error", (500, {"code": "internal", "error": "SECRETIVE words"}), "HTTP 500, internal")):
            with self.subTest(name):
                hub = FakeBus(broken={"POST disclosure": answer})
                rc, out, err = run_main(self.OP, hub)
                self.assertNotEqual(rc, 0)
                self.assertEqual((out, hub.texts, hub.open, hub.calls[-2][0]), ("", [], set(), "DELETE"))
                self.assertIn(f"NOT CONFIRMED CLOSED (the opening got {seen}): this identity loses access with its membership", err)
                self.assertNotIn("closed again", err)
                self.assertNotIn("SECRETIVE", err)

        class Late(FakeBus):
            """The opening is carried out after Relay has said that there is none."""
            def answer(self, end, payload, view):
                if end == "POST disclosure":
                    raise TimeoutError("timed out")
                answer = super().answer(end, payload, view)
                if end == "POST records, no text":
                    self.said = answer[1]["text"]
                    self.open.add(view)
                return answer
        hub = Late()
        rc, out, err = run_main(self.OP, hub)
        self.assertEqual((rc, out, hub.said, len(hub.open)), (1, "", False, 1), err)
        self.assertIn("NOT CONFIRMED CLOSED (the opening got no answer)", err)
        self.assertNotIn("closed again", err)

    def test_the_text_is_closed_whatever_goes_wrong_after_the_opening(self):
        lost = TimeoutError("timed out")
        bad = (500, {"code": "internal", "error": "SECRETIVE words"})
        for name, broken in (("the opening is refused", {"POST disclosure": (403, {"code": "forbidden", "error": "SECRETIVE words"})}),
                             ("opened without text", {"POST disclosure": (200, {"text": False})}),
                             ("the message", {"POST records": bad}), ("no message", {"POST records": (200, {"records": []})}),
                             ("another message", {"POST records": (200, {"records": [{"id": TASK, "body": "x", "attachment": "report"}]})}),
                             ("a message without its text", {"POST records": (200, {"records": [{"id": ANSWER, "body": None, "attachment": "report"}]})}),
                             ("the message's answer is lost", {"POST records": lost}),
                             ("the report", {"GET attachment": bad}), ("the report's answer is lost", {"GET attachment": lost}),
                             ("a report without text", {"GET attachment": (200, {"kind": "report", "text": None, "scope": "s"})}),
                             ("a brief", {"GET attachment": (200, {"kind": "brief", "text": "SECRETIVE", "scope": "s"})})):
            with self.subTest(name):
                hub = FakeBus(broken=broken)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "stderr", err), self.assertRaises((rac.Fail, TimeoutError)) as cm:
                    out.write(json.dumps(rac.read_report(hub, BUS, THREAD, None)))
                self.assertEqual((out.getvalue(), hub.open), ("", set()))
                self.assertEqual(hub.calls[-2][0], "DELETE")
                self.assertIn("closed again", err.getvalue())
                self.assertNotIn("SECRETIVE", err.getvalue() + str(cm.exception))

    def test_a_brief_is_not_read_even_when_the_text_stays_open(self):
        for kind in ("brief", None):
            hub = FakeBus(attachment=kind)
            rc, out, err = run_main(self.OP, hub)
            self.assertEqual((rc, out, hub.texts, hub.open), (2, "", ["body"], set()))
            self.assertIn("closed again", err)
            for name, answer, seen in (("DELETE disclosure", (500, {"code": "internal"}), "HTTP 200"),
                                       ("POST records, no text", (500, {"code": "internal", "text": False}), "HTTP 500, internal"),
                                       ("POST records, no text", TimeoutError("timed out"), "TimeoutError: timed out")):
                with self.subTest(name, kind=kind, seen=seen):
                    hub = FakeBus(attachment=kind, broken={name: answer})
                    rc, out, err = run_main(self.OP, hub)
                    self.assertEqual((rc, out, hub.texts), (2, "", ["body"]))
                    self.assertIn(f"NOT CONFIRMED CLOSED ({seen})", err)
                    self.assertNotIn("closed again", err)

    def test_a_report_is_kept_back_when_its_opening_is_not_shown_closed(self):
        for name, answer in (("refused", (500, {"code": "internal"})), ("said and not done", (200, {"text": False, "dropped": True}))):
            with self.subTest(name):
                hub = FakeBus(broken={"DELETE disclosure": answer})
                rc, out, err = run_main(self.OP, hub)
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("NOT CONFIRMED CLOSED (HTTP 200)", err)
                self.assertNotIn("SECRETIVE", err)
        # A refusal for another reason, such as a role that is gone, does not show it either.
        with mock.patch.object(FakeBus, "answer", autospec=True, side_effect=lambda hub, end, payload, view, real=FakeBus.answer:
                               (403, {"code": "forbidden"}) if end == "GET attachment" and view not in hub.open
                               else real(hub, end, payload, view)):
            self.assertEqual(run_main(self.OP, FakeBus())[:2], (2, ""))

        # Nor does a read that gets no answer.
        def unanswered(hub, end, payload, view, real=FakeBus.answer):
            if end == "GET attachment" and view not in hub.open:
                raise TimeoutError("timed out")
            return real(hub, end, payload, view)
        with mock.patch.object(FakeBus, "answer", unanswered):
            rc, out, err = run_main(self.OP, FakeBus())
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("NOT CONFIRMED CLOSED (TimeoutError: timed out)", err)
        # One bad moment is no reason to give up.
        hub = FakeBus(broken={"DELETE disclosure": (503, {"code": "temporarily_unavailable"})}, times=1)
        self.assertEqual((run_main(self.OP, hub)[0], hub.open), (0, set()))

    def test_an_error_of_any_kind_while_closing_ends_neither_the_second_try_nor_the_word_about_it(self):
        class Breaks(FakeBus):
            """The close, or the read that checks it, raises an error that is no network failure, and is not carried out."""
            def __init__(self, *ends, times):
                super().__init__()
                self.ends, self.left = ends, times

            def answer(self, end, payload, view):
                closing = end == "DELETE disclosure" or any(path.endswith("/disclosure") and m == "DELETE" for m, path, _ in self.calls)
                if closing and end in self.ends and self.left:
                    self.left -= 1
                    raise ValueError("SECRETIVE words")
                return super().answer(end, payload, view)
        for end in ("DELETE disclosure", "GET attachment"):
            with self.subTest(end, times=1):
                hub = Breaks(end, times=1)
                rc, out, err = run_main(self.OP, hub)
                self.assertEqual((rc, hub.open, [c[0] for c in hub.calls[-4:]]), (0, set(), ["DELETE", "GET"] * 2), err)
                self.assertIn("closed again", err)
                self.assertNotIn("SECRETIVE", err)
        with self.subTest("both, each time"):
            hub = Breaks("DELETE disclosure", "GET attachment", times=99)
            rc, out, err = run_main(self.OP, hub)
            self.assertEqual((rc, out, [c[0] for c in hub.calls[-4:]]), (2, "", ["DELETE", "GET"] * 2))
            self.assertRegex(err, r"NOT CONFIRMED CLOSED \(ValueError \(relay-admin-call\.py:\d+\)\)")
            self.assertNotIn("SECRETIVE", err)

    def test_the_arguments_are_ids(self):
        for argv in ([BUS], [BUS, THREAD.upper()], ["../../admin", THREAD], [BUS, THREAD, "--message", "x"], [BUS, THREAD, ANSWER]):
            with self.subTest(argv), mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", "read-report", *argv]), \
                    mock.patch.object(sys, "stdin", io.StringIO("pw\n")), mock.patch.object(sys, "stderr", io.StringIO()), \
                    mock.patch.object(rac, "login", side_effect=AssertionError("must not reach login")), \
                    self.assertRaises(SystemExit) as cm:
                rac.main()
            self.assertEqual(cm.exception.code, 2)

    def test_the_view_travels_as_a_header(self):
        c = rac.Client("https://relay.example")
        with mock.patch.object(c, "request", return_value=(200, {}, b"{}")) as request:
            c.api("POST", "/x", {}, {"x-relay-view": "v"})
            c.api("GET", "/x")
        self.assertEqual([call.args for call in request.call_args_list], [
            ("POST", "https://relay.example/x", b"{}", {"Content-Type": "application/json", "x-relay-view": "v"}),
            ("GET", "https://relay.example/x", None, {})])


def run_main(argv, client, logout=None, behind="", login=None, out=None):
    """main() with a stand-in for the client, no login, and a logout that works (or `logout`, such as the real one). `behind`
    is what follows the password on stdin, and `out` another stdout."""
    out, err = out or io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", *argv]), \
            mock.patch.object(sys, "stdin", io.StringIO("pw\n" + behind)), mock.patch.object(sys, "stdout", out), \
            mock.patch.object(sys, "stderr", err), mock.patch.object(rac, "Client", return_value=client), \
            mock.patch.object(rac, "login", side_effect=login), mock.patch.object(rac, "logout", logout or (lambda c: ("ok", True))):
        rc = rac.main()
    return rc, out.getvalue(), err.getvalue()


TASK_SITE = {"id": "51fe0000-0000-4000-8000-000000000006", "name": "site-one"}
TASK_AGENT = {"id": "a9e70000-0000-4000-8000-000000000007", "name": "runner one", "state": "ready",
              "principalId": "90000000-0000-4000-8000-000000000008", "busId": BUS}
TASK_OPERATION = "0b000000-0000-4000-8000-000000000009"
TASK_SENT = {"outcome": "sent", "busId": BUS, "threadId": THREAD, "messageId": TASK, "sentAt": "2027-01-02T09:00:00.000Z", "replayed": False}


class TaskBus(FakeBus):
    """The hub that a task goes to: its fleets, its word whether a message starts a turn now (`preflight`), and one message for
    each operation id, which needs this view's opening. It looks in the order of server/conversations/person.ts: the operation
    id, then the message that is answered, then the deadline (attachments.ts, `checkTask`). What it refuses it says in words."""
    WAKES = f"GET preflight?to={TASK_AGENT['principalId']}"

    def __init__(self, *fleets, wakes=None, **more):
        super().__init__(**more)
        self.fleets = list(fleets) or [self.fleet()]
        self.wakes, self.posted = {"recipients": [{"id": TASK_AGENT["principalId"], "wake": True, "reason": None}], "blocked": None, **(wakes or {})}, {}

    @staticmethod
    def fleet(*agents, **over):
        return {"id": "f", "installationId": TASK_SITE["id"], "installation": TASK_SITE["name"], "vmSite": True, "state": "active",
                "agents": list(agents) or [{**TASK_AGENT, "detail": "SECRETIVE"}], **over}

    def answer(self, end, payload, view):
        if end == "GET fleets":
            return 200, self.fleets
        if end.startswith("GET preflight"):
            return 200, {"busId": BUS, "kind": "direct", "wakes": 1, **self.wakes}
        if not end.startswith("POST messages"):
            return super().answer(end, payload, view)
        if view not in self.open:
            return 403, {"code": "disclosure_required", "error": "SECRETIVE words"}
        kept = self.posted.get(payload["operationId"])
        if kept is None:
            if payload.get("replyTo") not in (None, *(m["id"] for m in self.messages)):
                return 404, {"code": "reply_unavailable", "error": "SECRETIVE words"}
            if "task" in payload and payload["task"]["deadline"] <= time.time() * 1000:
                return 409, {"code": "invalid_request", "error": "SECRETIVE words"}
            kept = self.posted[payload["operationId"]] = payload
        if kept != payload:
            return 409, {"code": "operation_reused", "error": "SECRETIVE words"}
        receipt = {"id": TASK, "threadId": THREAD, "channelId": BUS, "createdAt": TASK_SENT["sentAt"], "replayed": kept is not payload}
        return 200, receipt

    def done(self):
        """The calls without their payloads. A POST without a task is a question."""
        return [f"{method} {path.removeprefix(f'buses/{BUS}/')}" + (", a question" if path.endswith("/messages") and "task" not in payload else "")
                for method, path, payload in self.calls]


class SendTask(unittest.TestCase):
    ASKED = {"operationId": TASK_OPERATION, "agentId": TASK_AGENT["id"], "agentName": TASK_AGENT["name"], "site": TASK_SITE, "again": False,
             "brief": "SECRETIVE brief \u00fc\n", "scope": "SECRETIVE scope", "message": "SECRETIVE message", "deadline": 1798884000000,
             "answerTo": None}
    CLOSING = ["DELETE disclosure", "POST messages/records"]
    PREFLIGHT, QUESTION = f"GET messages/preflight?to={TASK_AGENT['principalId']}", "POST messages, a question"
    WHOLE = ["GET /api/fleets", PREFLIGHT, "POST disclosure", "POST messages", *CLOSING]
    # A repeat, when Relay has the task of an earlier try, and when it has not.
    KNOWN = ["GET /api/fleets", "POST disclosure", QUESTION, "POST messages", *CLOSING]
    ANEW = ["GET /api/fleets", "POST disclosure", QUESTION, PREFLIGHT, "POST messages", *CLOSING]

    def setUp(self):
        self.now = mock.patch.object(rac.time, "time", return_value=self.ASKED["deadline"] / 1000 - 60).start()
        self.addCleanup(mock.patch.stopall)

    def send(self, hub, logout=None, login=None, **over):
        """(exit code, what stdout has, stderr). Nothing of the task is in either, nor a word of a refusal."""
        rc, out, err = run_main(["send-task"], hub, logout, json.dumps({**self.ASKED, **over}) + "\n", login)
        self.assertNotIn("SECRETIVE", out + err)
        self.assertEqual(out.count("\n"), 1)
        self.assertLessEqual(hub.done().count("POST messages"), 1)
        return rc, json.loads(out), err

    def reached(self, wakes=None, **over):
        """A hub that has the task since a first try, with no call yet of the next one."""
        hub = TaskBus()
        self.assertEqual(self.send(hub, **over)[0], 0)
        hub.calls.clear()
        hub.wakes.update(wakes or {})
        return hub

    def test_one_task_goes_to_the_one_agent_and_the_text_is_closed_again(self):
        hub = TaskBus()
        rc, told, err = self.send(hub)
        self.assertEqual((rc, told, hub.open), (0, TASK_SENT, set()), err)
        self.assertEqual(hub.done(), self.WHOLE)
        self.assertEqual(hub.posted, {TASK_OPERATION: {
            "to": [TASK_AGENT["principalId"]], "intent": "instruction", "body": "SECRETIVE message", "operationId": TASK_OPERATION,
            "task": {"brief": "SECRETIVE brief \u00fc\n", "scope": "SECRETIVE scope", "deadline": 1798884000000}}})
        # The opening, the task and the closing are one view, which no other run has. No text is asked for.
        self.assertEqual((hub.views[:2], len(set(hub.views[2:])), hub.calls[-1][2]["text"]), ([None, None], 1, False))
        again = TaskBus()
        self.send(again)
        self.assertNotEqual(again.views[2], hub.views[2])
        self.assertIn("send-task: closed again", err)
        # A follow-up names the answer, and nothing else is another.
        followed = TaskBus()
        self.assertEqual(self.send(followed, answerTo=ANSWER)[0], 0)
        self.assertEqual(followed.posted[TASK_OPERATION], {**hub.posted[TASK_OPERATION], "replyTo": ANSWER})

    def test_any_other_agent_is_refused_before_anything_is_opened(self):
        fleet, other = TaskBus.fleet, {**TASK_AGENT, "id": SECOND, "name": "another"}
        for name, fleets, said in (
                ("no fleet on the site", [fleet(installationId=SECOND)], "has 0 agents"),
                ("a second agent", [fleet(TASK_AGENT, other)], "has 2 agents"),
                ("a second fleet with an agent", [fleet(), fleet(other)], "has 2 agents"),
                ("a second one that is stopped", [fleet(TASK_AGENT, {**other, "state": "stopped"})], "has 2 agents"),
                ("another id", [fleet({**TASK_AGENT, "id": SECOND})], "the agent's id"),
                ("another name", [fleet({**TASK_AGENT, "name": "Runner one"})], "the agent's name"),
                ("another agent alone", [fleet(other)], "the agent's id, the agent's name"),
                ("a site with another name", [fleet(installation="site-two")], "the site's name"),
                ("no VM site", [{k: v for k, v in fleet().items() if k != "vmSite"}], "the kind of the site"),
                ("a paused fleet", [fleet(state="paused")], "the fleet's state"),
                *((f"an agent that is {state}", [fleet({**TASK_AGENT, "state": state})], "the agent's state")
                  for state in ("pending", "starting", "running", "stopping", "stopped", "failed", "deleting", "held", None)),
                ("no address", [fleet({**TASK_AGENT, "principalId": None})], "the agent's address"),
                ("no bus", [fleet({**TASK_AGENT, "busId": None})], "the agent's address")):
            for again in (False, True):
                with self.subTest(name, again=again):
                    hub = TaskBus(*fleets)
                    rc, told, err = self.send(hub, again=again)
                    self.assertEqual((rc, told, hub.done()), (2, {"outcome": "not sent"}, ["GET /api/fleets"]), err)
                    self.assertIn("send-task: refused, nothing was opened or sent: ", err)
                    self.assertIn(said, err)
        for answer in ((500, {}), (200, {}), (200, [{"installationId": TASK_SITE["id"]}]), (200, [fleet(None)])):
            hub = TaskBus(broken={"GET fleets": answer})
            self.assertEqual((self.send(hub)[:2], len(hub.calls)), ((2, {"outcome": "not sent"}), 1))
        # An agent of another site does not count.
        self.assertEqual(self.send(TaskBus(fleet(other, installationId=SECOND), fleet()))[0], 0)

    def test_a_task_that_relay_does_not_have_yet_needs_an_agent_that_starts_a_turn_now(self):
        """On a repeat as well: an earlier try may never have reached Relay. The task of one that did is what the agent may be busy
        with, and then the repeat gets its receipt."""
        row = {"id": TASK_AGENT["principalId"], "wake": True, "reason": None}
        for name, wakes, said in (
                ("busy", {"recipients": [{**row, "wake": False, "reason": "session-busy"}]}, "HTTP 200, session-busy"),
                ("no word", {"recipients": [{**row, "wake": None}]}, "HTTP 200"),
                ("blocked", {"blocked": "member_paused"}, "HTTP 200, member_paused"),
                ("another one", {"recipients": [{**row, "id": SECOND}]}, "HTTP 200"),
                ("two", {"recipients": [row, row]}, "HTTP 200"), ("none", {"recipients": []}, "HTTP 200")):
            with self.subTest(name):
                hub = TaskBus(wakes=wakes)
                rc, told, err = self.send(hub)
                self.assertEqual((rc, told, hub.done()), (2, {"outcome": "not sent"}, self.WHOLE[:2]), err)
                self.assertIn(f"nothing was opened or sent: it would start no turn now: {said}\n", err)
                hub = TaskBus(wakes=wakes)
                rc, told, err = self.send(hub, again=True)
                self.assertEqual((rc, told, hub.posted, hub.open), (2, {"outcome": "not sent", "unused": True}, {}, set()), err)
                self.assertEqual(hub.done(), [*self.ANEW[:4], *self.CLOSING])
                self.assertIn(f"refused, nothing was sent, and Relay has no message of an earlier try: it would start no turn now: {said}\n", err)
                hub = self.reached(wakes)
                self.assertEqual((self.send(hub, again=True)[:2], hub.done()), ((0, {**TASK_SENT, "replayed": True}), self.KNOWN))
        for answer in ((409, {"code": "recipient_unavailable"}), (500, None), (200, {"recipients": [row]})):
            hub = TaskBus(broken={TaskBus.WAKES: answer})
            self.assertEqual((self.send(hub)[:2], hub.done()), ((2, {"outcome": "not sent"}), self.WHOLE[:2]))
        hub = TaskBus()
        self.assertEqual((self.send(hub, again=True)[:2], hub.done(), len(hub.posted)), ((0, TASK_SENT), self.ANEW, 1))

    def test_the_question_whether_relay_has_the_task_cannot_become_a_message(self):
        asked = []
        for hub in (TaskBus(), self.reached()):
            self.assertEqual(self.send(hub, again=True)[0], 0)
            (at,) = [n for n, what in enumerate(hub.done()) if what == self.QUESTION]
            asked.append(hub.calls[at][2])
            self.assertEqual(len(set(hub.views[-len(hub.calls) + 1:]) - {None}), 1)  # under this opening, and no other one
            self.assertEqual(list(hub.posted.values())[0]["body"], self.ASKED["message"])
        # It names no recipient and no task, and answers a message that is not there: a new random id each time.
        for one in asked:
            self.assertEqual(set(one), {"replyTo", "intent", "operationId", "body"})
            self.assertEqual((one["operationId"], one["intent"]), (TASK_OPERATION, "note"))
            self.assertRegex(one["replyTo"], rac.UUID_RE)
            self.assertNotIn("SECRETIVE", json.dumps(one))
        self.assertEqual(len({one["replyTo"] for one in asked} - {TASK, ANSWER}), 2)

    def test_only_relays_own_word_says_whether_it_has_the_task(self):
        words = {"error": "SECRETIVE words"}
        hub = TaskBus(broken={"POST messages, no task": (404, {**words, "code": "reply_unavailable"})})
        self.assertEqual((self.send(hub, again=True)[:2], hub.done()), ((0, TASK_SENT), self.ANEW))
        # Each of these says of the task itself that its id is unused. Of the question it may say only that its shape is wrong.
        others = [(f"{code} {st}", (st, {**words, "code": code}), 2) for code in sorted(rac.ID_IS_UNUSED) for st in (404, 409)
                  if (code, st) != ("reply_unavailable", 404)]
        self.assertGreater(len(others), 10)
        # The last value is the exit code of this program alone. The earlier try stays open, so `relay-operator.py send-task` ends with 6
        # (test_relay_operator.py, test_a_refusal_says_nothing_of_an_earlier_try_unless_relay_has_looked_for_it).
        for name, answer, rc in (*others, ("an error", (500, {**words, "code": "internal"}), 2), ("a gateway", (502, {"nonJson": "SECRETIVE"}), 2),
                                 ("too often", (429, words), 2), ("no right", (403, {**words, "code": "forbidden"}), 2),
                                 ("another 404", (404, {**words, "code": "not_found"}), 2), ("another 409", (409, {**words, "code": "project_managed"}), 2),
                                 ("a gateway's page with 404", (404, {"nonJson": "<!DOCTYPE html><title>404 SECRETIVE</title>"}), 2),
                                 ("a 404 without a body", (404, None), 2), ("a 404 with an empty object", (404, {}), 2),
                                 ("a 404 with an object without a code", (404, {"message": "SECRETIVE words"}), 2),
                                 ("the word with another status", (400, {**words, "code": "invalid_request"}), 2),
                                 ("a reuse with another status", (400, {**words, "code": "operation_reused"}), 2),
                                 ("a receipt", (200, {"id": TASK, "threadId": THREAD}), 2), ("no answer", TimeoutError("timed out"), 1)):
            with self.subTest(name):
                hub = TaskBus(broken={"POST messages, no task": answer})
                got, told, err = self.send(hub, again=True)
                self.assertEqual((got, told, hub.posted, hub.open), (rc, {"outcome": "not sent"}, {}, set()), err)
                self.assertEqual(hub.done(), [*self.ANEW[:3], *self.CLOSING])
                self.assertEqual("Relay did not say whether it has the task of an earlier try: HTTP " in err, rc == 2)
        # What it said stands, whatever refuses the task after it, and is not told of a task that was sent or may have been.
        for answer, rc, told in (((403, {**words, "code": "forbidden"}), 2, {"outcome": "not sent", "unused": True}),
                                 ((500, words), 6, {"outcome": "unknown"}), (TimeoutError("timed out"), 6, {"outcome": "unknown"})):
            self.assertEqual(self.send(TaskBus(broken={"POST messages": answer}), again=True)[:2], (rc, told))

    def test_a_first_deadline_that_has_passed_is_said_when_relay_has_no_message(self):
        """Relay would refuse it for good: 409, invalid_request (attachments.ts, `checkTask`)."""
        known = self.reached()
        for late in (0, 60, 10 ** 6):
            with self.subTest(late):
                self.now.return_value = self.ASKED["deadline"] / 1000 + late
                hub = TaskBus()
                rc, told, err = self.send(hub, again=True)
                self.assertEqual((rc, told, hub.posted, hub.done()), (2, {"outcome": "not sent", "unused": True}, {}, [*self.ANEW[:3], *self.CLOSING]), err)
                self.assertIn("refused, nothing was sent, and Relay has no message of an earlier try: the deadline of the first try has passed. "
                              "The same command again sets a new one\n", err)
                known.calls.clear()
                self.assertEqual((self.send(known, again=True)[:2], known.done()), ((0, {**TASK_SENT, "replayed": True}), self.KNOWN))
        # Relay's own clock can be ahead. Its refusal says the same of the id.
        self.assertEqual(self.send(TaskBus())[:2], (2, {"outcome": "not sent", "unused": True}))

    def test_what_is_said_of_the_task_is_what_is_known_and_the_text_is_closed_each_time(self):
        gone = {"code": "x", "error": "SECRETIVE words"}
        receipt = {"id": TASK, "threadId": THREAD}
        for name, answer, rc, told in (
                ("refused before Relay looks for the id", (403, {**gone, "code": "forbidden"}), 2, {"outcome": "not sent", "unused": False}),
                ("no code", (400, {"error": "SECRETIVE words"}), 2, {"outcome": "not sent", "unused": False}),
                ("a fault in the task", (400, {**gone, "code": "invalid_request"}), 2, {"outcome": "not sent", "unused": False}),
                ("a gateway", (403, {"nonJson": "SECRETIVE"}), 2, {"outcome": "not sent", "unused": False}),
                ("the id is another task's", (409, {**gone, "code": "operation_reused"}), 2, {"outcome": "not sent", "unused": False}),
                *((code, (404 if code == "reply_unavailable" else 409, {**gone, "code": code}), 2, {"outcome": "not sent", "unused": True})
                  for code in ("bus_off", "reply_unavailable", "member_paused", "member_removed", "recipient_unavailable",
                               "no_recipients", "invalid_request")),
                ("an error", (500, gone), 6, {"outcome": "unknown"}), ("a gateway's error", (504, {"nonJson": "SECRETIVE"}), 6, {"outcome": "unknown"}),
                ("sent elsewhere", (302, None), 6, {"outcome": "unknown"}), ("no receipt", (200, None), 6, {"outcome": "unknown"}),
                ("no ids", (200, {**receipt, "id": None}), 6, {"outcome": "unknown"}),
                ("no thread", (200, {"id": TASK}), 6, {"outcome": "unknown"}),
                ("no answer", TimeoutError("timed out"), 6, {"outcome": "unknown"}),
                ("an error of another kind", ValueError("SECRETIVE words"), 6, {"outcome": "unknown"}),
                ("sent already, and its text is gone by now", (200, {**receipt, "createdAt": None, "replayed": True, "purged": True}), 0,
                 {**TASK_SENT, "sentAt": None, "replayed": True})):
            with self.subTest(name):
                hub = TaskBus(broken={"POST messages": answer})
                got, said, err = self.send(hub)
                self.assertEqual((got, said, hub.done(), hub.open), (rc, told, self.WHOLE, set()), err)
                self.assertIn("send-task: closed again", err)

    def test_the_same_operation_id_sends_one_task(self):
        hub = TaskBus(broken={"POST messages": TimeoutError("timed out")}, times=1)
        self.assertEqual(self.send(hub)[:2], (6, {"outcome": "unknown"}))
        hub.calls.clear()
        self.assertEqual(self.send(hub, again=True)[:2], (0, {**TASK_SENT, "replayed": True}))
        for over in ({"brief": "another"}, {"deadline": 5}, {"answerTo": ANSWER}):
            hub.calls.clear()
            rc, told, err = self.send(hub, again=True, **over)
            self.assertEqual((rc, told["outcome"], len(hub.posted)), (2, "not sent", 1))
            self.assertIn("refused: HTTP 409, operation_reused. Relay has a message with this operation id already", err)

    def test_a_text_that_is_not_opened_gets_no_task_and_one_that_is_not_closed_has_its_own_exit_code(self):
        hub = TaskBus(broken={"POST disclosure": (403, {"code": "forbidden", "error": "SECRETIVE words"})})
        self.assertEqual((self.send(hub)[:2], hub.posted, hub.open), ((2, {"outcome": "not sent"}), {}, set()))
        lost, bad = TimeoutError("timed out"), (500, {"code": "internal", "error": "SECRETIVE words"})
        for name, broken, told in (
                ("the opening got no answer", {"POST disclosure": lost}, {"outcome": "not sent"}),
                ("sent", {"DELETE disclosure": bad}, TASK_SENT), ("the check", {"POST records, no text": bad}, TASK_SENT),
                ("not known", {"DELETE disclosure": bad, "POST messages": lost}, {"outcome": "unknown"}),
                ("refused", {"DELETE disclosure": bad, "POST messages": (409, {"code": "bus_off"})}, {"outcome": "not sent", "unused": True})):
            with self.subTest(name):
                hub = TaskBus(broken=broken)
                rc, said, err = self.send(hub)
                self.assertEqual((rc, said, "POST messages" in hub.done()), (8, {**told, "notClosed": True}, name != "the opening got no answer"), err)
                self.assertIn(f"send-task: the opening was not confirmed closed. This try of the task: {told['outcome']}\n", err)
                self.assertNotIn("closed again", err)

    def test_the_outcome_is_told_whatever_else_fails(self):
        hub = TaskBus()
        rc, told, err = self.send(hub, login=rac.Fail("keycloak login: 200, credentials rejected"))
        self.assertEqual((rc, told, hub.calls), (2, {"outcome": "not sent"}, []), err)
        self.assertEqual(self.send(TaskBus(), logout=lambda c: ("logout 500", False))[:2], (4, TASK_SENT))

        def no_answer(c):
            raise TimeoutError("timed out")
        self.assertEqual(self.send(TaskBus(), logout=no_answer)[:2], (4, TASK_SENT))
        self.assertEqual(self.send(TaskBus(broken={"GET fleets": TimeoutError("timed out")}))[:2], (1, {"outcome": "not sent"}))

    def test_an_outcome_that_nobody_takes_does_not_skip_the_logout(self):
        class Closed(io.StringIO):
            def __init__(self, ends):
                super().__init__()
                self.ends = ends

            def flush(self):
                raise self.ends
        bad = (500, {"code": "internal"})
        for broken, rc in (({}, 0), ({"POST messages": bad}, 6), ({"DELETE disclosure": bad}, 8), ({TaskBus.WAKES: bad}, 2)):
            for closed, code in ((True, rc), (False, rc or 4)):
                for ends in (BrokenPipeError(32, "Broken pipe"), ValueError("I/O operation on closed file")):
                    with self.subTest(rc=rc, closed=closed, ends=type(ends).__name__):
                        logout = mock.Mock(return_value=("ok", closed))
                        got, _, err = run_main(["send-task"], TaskBus(broken=broken), logout, json.dumps(self.ASKED) + "\n", out=Closed(ends))
                        self.assertEqual((got, logout.call_count), (code, 1), err)
        # Ctrl+C at that very moment ends the program, and the session before it.
        logout = mock.Mock(return_value=("ok", True))
        with self.assertRaises(KeyboardInterrupt):
            run_main(["send-task"], TaskBus(), logout, json.dumps(self.ASKED) + "\n", out=Closed(KeyboardInterrupt()))
        self.assertEqual(logout.call_count, 1)

    def test_without_a_task_behind_the_password_nothing_is_asked(self):
        for behind in ("", "\n"):
            with self.subTest(behind), mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit) as cm:
                run_main(["send-task"], None, behind=behind, login=AssertionError("must not reach login"))
            self.assertEqual(cm.exception.code, 2)


class ClosedOutput(unittest.TestCase):
    """The program as a process of its own, when nobody reads its stdout any more: Python flushes once more at its end."""
    PROGRAM = """
import importlib.util, io, json, os, sys
from unittest import mock
path, size, *op = sys.argv[1:]
spec = importlib.util.spec_from_file_location("its_tests", path)
tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tests)
rac = tests.rac
def logout(c):
    print("the session is closed", file=sys.stderr, flush=True)
    return "ok", True
hub = tests.TaskBus() if op == ["send-task"] else tests.FakeBus()
os.environ[rac.READ_REPORT_MARK] = "1"
report = rac._report
rac._report = lambda *given: {**report(*given), "text": "x" * int(size)}
reader, writer = os.pipe()
os.close(reader)
os.dup2(writer, 1)
sys.argv, sys.stdin = ["relay-admin-call.py", "--username", "u@x", *op], io.StringIO("pw\\n" + json.dumps(tests.SendTask.ASKED) + "\\n")
with mock.patch.object(rac.time, "time", return_value=tests.SendTask.ASKED["deadline"] / 1000 - 60), mock.patch.object(rac, "Client", return_value=hub), \\
        mock.patch.object(rac, "login"), mock.patch.object(rac, "logout", logout):
    sys.exit(rac.main())
"""

    def run_it(self, size, *op):
        done = subprocess.run([sys.executable, "-c", self.PROGRAM, __file__, str(size), *op], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              env={k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}, timeout=60)
        self.assertEqual(done.stderr.count("the session is closed\n"), 1, done.stderr)
        return done.returncode, done.stderr

    def test_the_exit_code_of_send_task_stands(self):
        rc, err = self.run_it(0, "send-task")
        self.assertEqual((rc, "Traceback" in err, "Exception ignored" in err), (0, False, False), err)

    def test_read_report_closes_its_session_and_an_answer_that_is_lost_is_no_success(self):
        """Its output comes before the logout too, and has always been inside the part whose errors are caught."""
        for size in (10, 10 ** 6):  # what Python keeps until its end, and what it cannot keep
            with self.subTest(size):
                self.assertNotEqual(self.run_it(size, *ReadReport.OP)[0], 0)


class ReviewRound1(unittest.TestCase):
    def test_observation_missing_a_key_fails_closed(self):
        hub = FakeHolderHub()
        del hub.obs["journalId"]                     # incomplete row: never read as journalId null
        with self.assertRaises(rac.Fail):
            rac.retire_observation(hub, CONN, HOLDER, None, OBS_AT, "r", OP)
        self.assertEqual([m for m, _ in hub.calls], ["GET"])

    def test_observation_is_projected(self):
        hub = FakeHolderHub()
        hub.obs["futureSecret"] = "x"
        self.assertNotIn("futureSecret", rac.get_observation(hub, CONN))

    def test_binding_missing_or_null_fields_fail_closed(self):
        for over in ({"enabled": None}, {"state": None}, {"state": "mystery"}, {"grant_spec": None}):
            f = FakeRouter(**over)
            with self.assertRaises(rac.Fail):
                rac.revoke_binding(f, BINDING, "dw1 canary codex", "canary-pi-codex", 3, CONN, OP)
            self.assertEqual([c[0] for c in f.calls], ["GET"], over)
        for over in ({"enabled": None}, {"state": None}):
            f = FakeRouter(**over)
            del f.b["enabled" if "enabled" in over else "state"]   # absent, not just null
            with self.assertRaises(rac.Fail):
                rac.revoke_binding(f, BINDING, "dw1 canary codex", "canary-pi-codex", 3, CONN, OP)

    def test_binding_read_back_decides(self):
        base = dict(name="dw1 canary codex", route="canary-pi-codex", revision=3, host=CONN, op_id=OP)
        self.assertIs(rac.revoke_binding(FakeRouterKnobs(sticks=False), BINDING, **base)["accepted"], False)
        out = rac.revoke_binding(FakeRouterKnobs(raises=True), BINDING, **base)
        self.assertIsNone(out["status"])
        self.assertIs(out["accepted"], True)         # committed despite the lost answer: the read-back decides
        out = rac.revoke_binding(FakeRouterKnobs(read_back_fails=True), BINDING, **base)
        self.assertIsNone(out["accepted"])

    def test_verify_only_sends_nothing(self):
        f = FakeRouter(state="revocation_pending", enabled=False)
        out = rac.revoke_binding(f, BINDING, "dw1 canary codex", "canary-pi-codex", 4, CONN, OP, verify_only=True)
        self.assertEqual((out["sent"], out["accepted"]), (False, True))
        self.assertEqual([c[0] for c in f.calls], ["GET"])
        p = FakeProfiles(enabled=False)
        out = rac.revoke_profile(p, PROFILE, 2, "canary-pi-codex", verify_only=True)
        self.assertEqual((out["sent"], out["revoked"]), (False, True))
        self.assertEqual([m for m, _ in p.calls], ["GET"])

    def test_main_binding_without_operation_id_and_exit_codes(self):
        base = ["revoke-router-binding", BINDING, "--expect-name", "dw1 canary codex", "--expect-route",
                "canary-pi-codex", "--expect-revision", "3"]
        rc, out, _ = run_main(base, FakeRouter())                      # no --operation-id: one is minted
        self.assertEqual(rc, 0)
        self.assertTrue(rac.UUID_RE.match(json.loads(out)["operationId"]))
        rc, _, err = run_main(base, FakeRouterKnobs(read_back_fails=True))
        self.assertEqual(rc, 2)
        self.assertIn("--verify-only", err)
        rc, _, _ = run_main(base + ["--verify-only"], FakeRouter(state="revoked", enabled=False))
        self.assertEqual(rc, 0)
        rc, _, err = run_main(base + ["--verify-only"], FakeRouter())   # still live: verify fails
        self.assertEqual(rc, 2)

    def test_incomplete_credential_inventory_is_never_empty(self):
        for mode in ("missing", "null"):
            f = FakeRouter(state="revoked", enabled=False)
            orig = f.api

            def api(method, path, payload=None, orig=orig, mode=mode):
                st, out = orig(method, path, payload)
                if method == "GET" and isinstance(out, dict):
                    out = dict(out)
                    if mode == "missing":
                        out.pop("credentials")
                    else:
                        out["credentials"] = None
                return st, out
            f.api = api
            with self.assertRaises(rac.Fail):          # verify-only cannot report credentials: [] on a broken reply
                rac.revoke_binding(f, BINDING, "dw1 canary codex", "canary-pi-codex", 3, CONN, OP, verify_only=True)
        # After a sent revoke, a broken read-back inventory is a read-back failure (state unknown), not success.
        f = FakeRouter()
        orig = f.api
        posted = []

        def api2(method, path, payload=None):
            st, out = orig(method, path, payload)
            if method == "POST":
                posted.append(1)
            if method == "GET" and posted and isinstance(out, dict):
                out = {k: v for k, v in out.items() if k != "credentials"}
            return st, out
        f.api = api2
        out = rac.revoke_binding(f, BINDING, "dw1 canary codex", "canary-pi-codex", 3, CONN, OP)
        self.assertIsNone(out["accepted"])
        self.assertIn("readBackError", out)

    def test_main_profile_exit_codes(self):
        base = ["revoke-launch-profile", PROFILE, "2", "--expect-name", "canary-pi-codex"]
        self.assertEqual(run_main(base, FakeProfiles())[0], 0)
        self.assertEqual(run_main(base, FakeProfiles(sticks=False))[0], 2)
        self.assertEqual(run_main(base + ["--verify-only"], FakeProfiles(enabled=False))[0], 0)

    def test_retire_messages_split_refused_and_ambiguous(self):
        base = ["retire-holder-observation", CONN, "--holder", HOLDER, "--journal", JOURNAL, "--observed-at", OBS_AT,
                "--reason", "  operator session  ", "--operation-id", OP]
        rc, _, err = run_main(base, FakeHolderHub(retire_status=409, commits=False))
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", err)
        self.assertIn("NEW", err)
        rc, _, err = run_main(base, FakeHolderHub(raises=True))
        self.assertEqual(rc, 2)
        self.assertIn("SAME --operation-id", err)

    def test_reason_is_stripped_before_sending(self):
        hub = FakeHolderHub()
        sent = []
        orig = hub.api
        hub.api = lambda m, p, payload=None: (sent.append(payload), orig(m, p, payload))[1]
        run_main(["retire-holder-observation", CONN, "--holder", HOLDER, "--journal", JOURNAL, "--observed-at", OBS_AT,
                  "--reason", "  operator session  ", "--operation-id", OP], hub)
        self.assertEqual([p["reason"] for p in sent if p], ["operator session"])


class RouterBindings(unittest.TestCase):
    def revoke(self, f, **kw):
        a = dict(name="dw1 canary codex", route="canary-pi-codex", revision=3, host=CONN, op_id=OP)
        a.update(kw)
        return rac.revoke_binding(f, BINDING, **a)

    def test_revoke_sends_revision_and_operation_then_reads_back(self):
        f = FakeRouter()
        out = self.revoke(f)
        self.assertIs(out["accepted"], True)
        self.assertEqual(f.calls[1][2], {"operationId": OP, "revision": 3})
        self.assertEqual(out["after"]["state"], "revocation_pending")
        self.assertNotIn("router_key_id", out["credentials"][0])

    def test_refusals_send_nothing(self):
        cases = [({}, {"name": "other"}), ({"grant_spec": {"routes": ["canary-pi-codex", "default"]}}, {}),
                 ({}, {"route": "canary-pi-qwen"}), ({}, {"revision": 2}), ({}, {"host": PROFILE}),
                 ({"state": "revocation_pending"}, {}), ({"enabled": False}, {})]
        for over, kw in cases:
            f = FakeRouter(**over)
            with self.assertRaises(rac.Fail):
                self.revoke(f, **kw)
            self.assertEqual([c[0] for c in f.calls], ["GET"], (over, kw))


HOST = "97df5f09-0000-4000-8000-000000000001"
HOST_NAME = "relay-stopwatch-1"
OTHER_HOST = "a1b2c3d4-0000-4000-8000-000000000002"
SEEN_LONG_AGO = "2026-12-08T12:12:00.000Z"  # 11 days before NOW
RECENT = "2026-12-15T08:46:40.000Z"  # 4 days before NOW
WORKER = "598bfb76-0000-4000-8000-000000000005"
GUARD_GETS = ["/api/agents", "/api/connectors", "/api/agent-profiles", "/api/router-credentials",
              "/api/agent-sessions?limit=100", f"/api/connectors/{HOST}/holder-observation",
              "/api/agents", "/api/connectors"]


def host(**over):
    h = {"id": HOST, "name": HOST_NAME, "access_state": "approved", "revoked": False, "online": False,
         "lifecycle_owner": "external", "environment_name": None, "environment_slot": None, "revision": 4,
         "created_at": "2026-12-08T10:46:00.000Z", "last_seen": SEEN_LONG_AGO, "requested_at": None,
         "decided_at": "2026-12-08T11:00:00.000Z", "authority_expires_at": None, "token_hash": "HASH-VALUE",
         "metadata": {"version": "0.18.6", "platform": "linux/x86_64", "account": "relayuser",
                      "tmuxServers": {"": {"serverPid": 1}}}}
    h.update(over)
    return h


def env_host(**over):
    h = host(name=f"Worker {WORKER}", access_state="blocked", revoked=True, lifecycle_owner="relay-environment",
             environment_name="ailab-k8s-4", decided_at=None,
             metadata={"scope": "worker-environment", "provider": "kubernetes", "workerId": WORKER})
    h.update(over)
    return h


def agent(**over):
    a = {"id": "6aa098bb-0000-4000-8000-000000000003", "connector_id": HOST, "name": "agent-codex-97df5f09-8b",
         "display_name": None, "status": "offline", "runtime": "codex", "worker_name": None,
         "updated_at": SEEN_LONG_AGO, "task": "SECRET-TASK-TEXT", "socket": ""}
    a.update(over)
    return a


class FakeFleet:
    """The hub routes delete-host reads, from lists; DELETE /api/connectors/ID removes the host (and its agents) when
    `commits`. `added`/`drop_other` change the other hosts in the read-back."""

    def __init__(self, hosts=None, agents=None, profiles=(), bindings=(), sessions=(), observation=None, consumers=(),
                 delete_status=200, delete_body=None, commits=None, raises=False, read_back=None,
                 added=False, drop_other=False, workers=None):
        self.workers = {} if workers is None else workers  # workerId -> (status, body)
        self.hosts = [host(), host(id=OTHER_HOST, name="dev-worker-9", online=True)] if hosts is None else hosts
        self.agents = [agent()] if agents is None else agents
        self.profiles, self.bindings, self.sessions = list(profiles), list(bindings), list(sessions)
        self.consumers = list(consumers)
        self.observation, self.delete_status, self.delete_body = observation, delete_status, delete_body
        self.commits = (delete_status == 200) if commits is None else commits
        self.raises, self.read_back, self.added, self.drop_other, self.calls = raises, read_back, added, drop_other, []

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        sent = any(m == "DELETE" for m, _, _ in self.calls)
        if method == "GET" and path == "/api/connectors":
            if sent and self.read_back is not None:
                return self.read_back
            return 200, [dict(h) if isinstance(h, dict) else h for h in self.hosts]
        if method == "GET" and path == "/api/agents":
            return 200, [dict(a) if isinstance(a, dict) else a for a in self.agents]
        if method == "GET" and path == "/api/agent-profiles":
            return 200, self.profiles
        if method == "GET" and path == "/api/router-credentials":
            return 200, {"bindings": self.bindings, "credentials": [], "consumers": self.consumers}
        if method == "GET" and path == "/api/agent-sessions?limit=100":
            return 200, self.sessions
        if method == "GET" and path.endswith("/holder-observation"):
            return 200, {"observation": self.observation}
        if method == "GET" and path.startswith("/api/workers/"):
            return self.workers.get(path.split("/")[3], (404, {"error": "not found"}))
        if method == "DELETE" and path.startswith("/api/connectors/"):
            hid = path.rsplit("/", 1)[1]
            if self.commits:
                self.hosts = [h for h in self.hosts if h["id"] != hid]
                self.agents = [a for a in self.agents if a["connector_id"] != hid]
            if self.added:
                self.hosts.append(host(id="b0b0b0b0-0000-4000-8000-000000000004", name="new"))
            if self.drop_other:
                self.hosts = [h for h in self.hosts if h["id"] != OTHER_HOST]
            if self.raises:
                raise TimeoutError("timed out")
            body = self.delete_body if self.delete_body is not None else (
                {"ok": True} if self.delete_status == 200 else {"error": "x"})
            return self.delete_status, body
        raise AssertionError(f"unexpected call {method} {path}")

    def gets(self):
        return [p for m, p, _ in self.calls if m == "GET"]

    def deleted(self):
        return [p for m, p, _ in self.calls if m == "DELETE"]


class Hosts(unittest.TestCase):
    def delete(self, f, name=HOST_NAME, hid=HOST, revision=4, last_seen=SEEN_LONG_AGO, now=NOW):
        return rac.delete_host(f, hid, name, revision, last_seen, now=now)

    def refused(self, f, **kw):
        with self.assertRaises(rac.Fail) as cm:
            self.delete(f, **kw)
        self.assertEqual(f.deleted(), [], kw)
        return str(cm.exception)

    def test_view_carries_no_token_hash_agent_text_or_nested_metadata(self):
        v = rac.host_view(host(metadata={"version": {"nested": "SECRET-NESTED"}, "account": "relayuser"}),
                          [agent(), agent(id="x", connector_id=OTHER_HOST)])
        flat = json.dumps(v)
        for s in ("HASH-VALUE", "SECRET-TASK-TEXT", "relayuser", "tmuxServers", "SECRET-NESTED"):
            self.assertNotIn(s, flat)
        self.assertEqual(v["meta"]["version"], "<non-scalar>")
        self.assertEqual(set(v), set(rac.HOST_FIELDS) | {"meta", "agents"})
        self.assertEqual([a["id"] for a in v["agents"]], [agent()["id"]])  # only this host's agents

    def test_view_carries_what_a_batch_record_keeps_of_the_host(self):
        # relay-operator batch-delete-hosts records before.access_state/revoked/online from this view.
        v = rac.host_view(host(), [])
        for k in ("access_state", "revoked", "online"):
            self.assertIn(k, v)

    def test_match(self):
        v = rac.host_view(env_host(), [agent(worker_name="pw-web-s01")])
        for t in ("97df5f09", "WORKER 598", WORKER[:8], "k8s-4", "pw-web"):
            self.assertTrue(rac.host_matches(v, t), t)
        self.assertFalse(rac.host_matches(v, "kubernetes"))

    def test_delete_checks_everything_then_sends_one_pinned_delete(self):
        f = FakeFleet()
        out = self.delete(f)
        self.assertEqual(f.gets(), GUARD_GETS + ["/api/connectors"])
        self.assertEqual(f.calls[8][:3], ("DELETE", f"/api/connectors/{HOST}", {"revision": 4}))
        self.assertIs(out["deleted"], True)
        self.assertIs(out["otherHostsUnchanged"], True)
        self.assertEqual(out["otherHosts"], {"before": 1, "after": 1, "missing": [], "added": []})
        self.assertEqual(out["body"], {"ok": True})

    def test_row_refusals_send_nothing(self):
        cases = [
            ({"hosts": []}, {}),
            ({}, {"name": "relay-stopwatch-2"}),
            ({}, {"revision": 5}),
            ({}, {"last_seen": "2026-12-08T12:12:01.000Z"}),
            ({"hosts": [host(online=True)]}, {}),
            ({"hosts": [host(online=None)]}, {}),
            ({"hosts": [{k: v for k, v in host().items() if k != "online"}]}, {}),
            ({"hosts": [{k: v for k, v in host().items() if k != "last_seen"}]}, {"last_seen": None}),
            ({"hosts": [host(access_state="pending")]}, {}),
            ({"hosts": [host(revision=True)]}, {"revision": 1}),
            ({"hosts": [host(lifecycle_owner=None)]}, {}),
            ({"hosts": [host(metadata=None)]}, {}),
            ({"hosts": [host(metadata={"workerId": "not-a-uuid"})]}, {}),
            ({"hosts": [env_host(metadata={"scope": "worker-environment"})]}, {"name": f"Worker {WORKER}"}),
            ({"agents": [agent(status="idle")]}, {}),
            ({"agents": [agent(worker_name="researcher-5")]}, {}),
        ]
        for over, kw in cases:
            self.refused(FakeFleet(**over), **kw)

    def test_every_protected_id_is_refused_whatever_else_matches(self):
        for hid, label in rac.PROTECTED_HOSTS.items():
            f = FakeFleet(hosts=[host(id=hid, name=label)], agents=[])
            self.assertIn("protected", self.refused(f, hid=hid, name=label))
        for wid in rac.PROTECTED_WORKERS:
            for form in (wid, wid.upper()):
                f = FakeFleet(hosts=[env_host(metadata={"workerId": form})], agents=[])
                self.assertIn("protected agent", self.refused(f, name=f"Worker {WORKER}"))

    def test_activity_window(self):
        exact = rac.iso_epoch(SEEN_LONG_AGO) + rac.HOST_IDLE_S
        f = lambda **o: FakeFleet(hosts=[host(**o)], agents=[])  # noqa: E731
        self.assertIs(self.delete(f(), now=exact)["deleted"], True)  # exactly 7 days: allowed
        self.refused(f(), now=exact - 0.001)
        self.refused(f(requested_at=RECENT))  # a reopened request
        self.refused(f(decided_at=RECENT))
        self.refused(FakeFleet(hosts=[host()], agents=[agent(updated_at=RECENT)]))
        self.refused(f(last_seen=None, created_at=RECENT), last_seen=None)
        self.refused(f(last_seen=None, created_at=None), last_seen=None)
        self.refused(f(decided_at="yesterday"))
        self.refused(FakeFleet(hosts=[host()], agents=[agent(updated_at=None)]))
        for odd in (1797670000, 1797670000000, "2026-12-08T12:12:00", "NaN", float("inf")):  # numbers, naive text
            self.refused(f(last_seen=odd), last_seen=odd)

    def test_malformed_inventories_refuse_everything(self):
        for hosts in ([host(), None], [host(), host()], [host(id=HOST.upper())], [host(id=None)], [host(id=[1])]):
            self.refused(FakeFleet(hosts=hosts))
        for agents in ([agent(), None], [agent(connector_id=None)], [agent(connector_id=HOST.upper())],
                       [agent(status=None)], [agent(id="x")]):
            self.refused(FakeFleet(agents=agents))

    def test_dependencies_refuse(self):
        cases = [
            {"profiles": [{"id": "p", "revision": 1, "connector_id": HOST, "name": "canary", "enabled": False}]},
            {"bindings": [{"id": "b", "host_id": HOST, "state": "failed", "enabled": True}]},
            {"bindings": [{"id": "b", "host_id": HOST}]},  # a binding without a state is not revoked
            {"bindings": [None]},
            {"sessions": [{"id": "s", "connector_id": HOST, "state": "open"}]},
            {"sessions": [None]},
            {"observation": {"holderId": "h", "journalId": None, "observedAt": "2026-12-01T00:00:00.000000Z"}},
        ]
        for over in cases:
            self.refused(FakeFleet(**over))
        ok = FakeFleet(bindings=[{"id": "b", "host_id": HOST, "state": "revoked"},
                                 {"id": "c", "host_id": OTHER_HOST, "state": "ready"}],
                       sessions=[{"id": "s", "connector_id": HOST, "state": "closed"}],
                       profiles=[{"id": "p", "revision": 1, "connector_id": OTHER_HOST, "name": "x", "enabled": True}])
        self.assertIs(self.delete(ok)["deleted"], True)
        full = FakeFleet(sessions=[{"id": str(i), "connector_id": OTHER_HOST, "state": "closed"} for i in range(100)])
        self.assertIn("full page", self.refused(full))

    def test_a_heartbeat_during_the_dependency_checks_refuses(self):
        f = FakeFleet()
        orig = f.api

        def api(method, path, payload=None):
            if path.endswith("/holder-observation"):  # the last dependency read: the host calls in meanwhile
                f.hosts[0]["last_seen"] = "2026-12-19T08:46:00.000Z"
            return orig(method, path, payload)
        f.api = api
        self.assertIn("changed since", self.refused(f))

    def test_malformed_dependency_rows_refuse(self):
        prof = {"id": "p", "revision": 1, "connector_id": OTHER_HOST, "name": "x", "enabled": True}
        cases = [
            {"profiles": [None]},
            {"profiles": [{k: v for k, v in prof.items() if k != "connector_id"}]},
            {"profiles": [dict(prof, connector_id=HOST + "\n")]},
            {"profiles": [dict(prof, enabled=None)]},
            {"profiles": [prof] * 200},  # a full page
            {"bindings": [{"id": "b", "state": "ready"}]},  # host_id missing
            {"bindings": [{"id": "b", "host_id": HOST.upper(), "state": "ready"}]},
            {"bindings": [{"id": "b", "host_id": None, "state": "ready"}] * 500},
            {"consumers": [{"id": "x", "state": "active"}]},
            {"consumers": [{"id": "x", "host_id": HOST, "state": "active"}]},  # well-formed, but active here
            {"sessions": [{"id": "s", "state": "open"}]},  # connector_id missing
            {"sessions": [{"id": "s", "connector_id": None, "state": "open"}]},
            {"sessions": [{"id": "s", "connector_id": HOST}]},  # state missing
        ]
        for over in cases:
            self.refused(FakeFleet(**over))
        ok = FakeFleet(bindings=[{"id": "b", "host_id": None, "state": "ready"}],
                       consumers=[{"id": "x", "host_id": HOST, "state": "released"},
                                  {"id": "z", "host_id": HOST, "state": "blocked"},
                                  {"id": "y", "host_id": None, "state": "active"}])
        self.assertIs(self.delete(ok)["deleted"], True)

    def test_unknown_consumer_states_refuse(self):
        for consumers in ([{"id": "x", "host_id": HOST, "state": ""}],
                          [{"id": "x", "host_id": HOST, "state": "draining"}],
                          [{"id": "x", "host_id": OTHER_HOST, "state": "draining"}],  # any row: the list is unreadable
                          [{"id": "x", "host_id": None, "state": "ACTIVE"}]):
            self.refused(FakeFleet(consumers=consumers))

    def test_every_host_row_is_validated_on_every_read(self):
        bare = {"id": OTHER_HOST}  # an unrelated host without the hub's shape
        self.refused(FakeFleet(hosts=[host(), bare]))
        for over in ({"name": None}, {"access_state": None}, {"revision": "4"}, {"online": "false"},
                     {"created_at": None}, {"last_seen": 5}):
            self.refused(FakeFleet(hosts=[host(), host(**{"id": OTHER_HOST, "name": "x", **over})]))
        for drop in ("lifecycle_owner", "metadata", "requested_at"):
            other = {k: v for k, v in host(id=OTHER_HOST, name="x").items() if k != drop}
            self.refused(FakeFleet(hosts=[host(), other]))
        out = self.delete(FakeFleet(read_back=(200, [bare])))
        self.assertIsNone(out["deleted"])
        self.assertIn("readBackError", out)

    def test_trailing_newlines_duplicates_and_missing_fields_refuse(self):
        protected = next(iter(rac.PROTECTED_WORKERS))
        hosts = [env_host(metadata={"workerId": protected + "\n"})]
        self.refused(FakeFleet(hosts=hosts, agents=[]), name=f"Worker {WORKER}")
        self.refused(FakeFleet(agents=[agent(connector_id=HOST + "\n", status="idle")]))
        self.refused(FakeFleet(hosts=[host(id=HOST + "\n")]))
        self.refused(FakeFleet(agents=[agent(), agent(connector_id=OTHER_HOST)]))  # the same agent id twice
        for drop in ("worker_name", "updated_at"):
            self.refused(FakeFleet(agents=[{k: v for k, v in agent().items() if k != drop}]))
        self.refused(FakeFleet(agents=[agent(worker_name=["researcher-1"])]))
        for drop in ("requested_at", "decided_at", "created_at"):
            self.refused(FakeFleet(hosts=[{k: v for k, v in host().items() if k != drop}]))

    def test_refusals_never_print_nested_values(self):
        sentinel = {"nested": "SECRET-NESTED"}
        for f, kw in ((FakeFleet(hosts=[host(metadata={"workerId": sentinel})]), {}),
                      (FakeFleet(hosts=[host(name=sentinel)]), {}),
                      (FakeFleet(hosts=[host(last_seen=sentinel)]), {}),
                      (FakeFleet(hosts=[host(online=sentinel)]), {}),
                      (FakeFleet(agents=[agent(status="idle", name=sentinel)]), {}),
                      (FakeFleet(hosts=[host(decided_at=sentinel)]), {})):
            self.assertNotIn("SECRET-NESTED", self.refused(f, **kw))

    def test_timestamps_need_a_valid_zone(self):
        for odd in ("2026-12-08T12:12:00+00:99", "2026-12-08T12:12:00+24:00", "2026-12-08T12:12:00.000Z\n",
                    "2026-12-08T12:12:00 Z"):
            self.assertIsNone(rac.iso_epoch(odd), odd)
            self.refused(FakeFleet(hosts=[host(last_seen=odd)], agents=[]), last_seen=odd)
        self.assertIsNotNone(rac.iso_epoch("2026-12-08T12:12:00.573+01:30"))

    def test_another_host_changing_during_the_checks_refuses(self):
        for change in ("drop", "add"):
            f = FakeFleet()
            orig = f.api

            def api(method, path, payload=None, f=f, orig=orig, change=change):
                if path.endswith("/holder-observation"):
                    if change == "drop":
                        f.hosts = [h for h in f.hosts if h["id"] != OTHER_HOST]
                    else:
                        f.hosts.append(host(id="b0b0b0b0-0000-4000-8000-000000000004", name="new", online=True))
                return orig(method, path, payload)
            f.api = api
            self.assertIn("other hosts changed during the checks", self.refused(f))

    def test_never_seen_old_host_and_blocked_env_host_are_deletable(self):
        old = host(last_seen=None, created_at="2026-12-01T00:00:00.000Z", decided_at=None)
        self.assertIs(self.delete(FakeFleet(hosts=[old], agents=[]), last_seen=None)["deleted"], True)
        self.assertIs(self.delete(FakeFleet(hosts=[env_host()], agents=[agent(worker_name="pw-web-s01")]),
                                  name=f"Worker {WORKER}")["deleted"], True)
        self.assertIs(self.delete(FakeFleet(hosts=[host(access_state="expired")], agents=[]))["deleted"], True)

    def test_refused_or_uncommitted_delete_reads_back_still_listed(self):
        for f in (FakeFleet(delete_status=409), FakeFleet(delete_status=200, commits=False)):
            out = self.delete(f)
            self.assertEqual(len(f.deleted()), 1)
            self.assertIs(out["deleted"], False)

    def test_delete_body_is_projected(self):
        out = self.delete(FakeFleet(delete_status=500, commits=True,
                                    delete_body={"error": "boom", "token": "SECRET-TOKEN", "detail": {"x": 1}}))
        self.assertEqual(out["body"], {"error": "boom"})
        out = self.delete(FakeFleet(delete_body=["SECRET-LIST"]))
        self.assertEqual(out["body"], "list")

    def test_transport_error_after_sending_still_reads_back(self):
        out = self.delete(FakeFleet(raises=True))
        self.assertIsNone(out["status"])
        self.assertIn("TimeoutError", out["error"])
        self.assertIs(out["deleted"], True)

    def test_failed_or_malformed_read_back_is_unknown(self):
        for rb in ((502, None), (200, [None]), (200, [{"id": [1]}]), (200, {"not": "a list"})):
            out = self.delete(FakeFleet(read_back=rb))
            self.assertIsNone(out["deleted"], rb)
            self.assertIn("readBackError", out)

    def test_other_hosts_changing_is_reported(self):
        out = self.delete(FakeFleet(added=True))
        self.assertIs(out["deleted"], True)
        self.assertIs(out["otherHostsUnchanged"], False)
        self.assertEqual(out["otherHosts"]["added"], ["b0b0b0b0-0000-4000-8000-000000000004"])
        out = self.delete(FakeFleet(drop_other=True))
        self.assertEqual(out["otherHosts"]["missing"], [OTHER_HOST])

    def test_main_exit_codes_and_no_secrets_on_any_stream(self):
        base = ["delete-host", HOST, "--expect-name", HOST_NAME, "--expect-revision", "4",
                "--expect-last-seen", SEEN_LONG_AGO]
        with mock.patch.object(rac.time, "time", return_value=NOW):
            rc, out, err = run_main(base, FakeFleet(delete_body={"ok": True, "token": "SECRET-TOKEN"}))
            self.assertEqual(rc, 0)
            for s in ("SECRET-TOKEN", "HASH-VALUE", "SECRET-TASK-TEXT"):
                self.assertNotIn(s, out + err)
            rc, _, err = run_main(base, FakeFleet(delete_status=409))
            self.assertEqual((rc, "still lists the host" in err), (2, True))
            rc, out, err = run_main(base, FakeFleet(read_back=(502, None)))
            self.assertEqual((rc, "state UNKNOWN" in err, '"before"' in out), (2, True, True))
            rc, _, err = run_main(base, FakeFleet(added=True))
            self.assertEqual((rc, "other hosts changed" in err), (2, True))
            f = FakeFleet(hosts=[host(online=True)])
            rc, _, err = run_main(base, f)
            self.assertEqual((rc, "refused, nothing sent" in err, f.deleted()), (2, True, []))
            never = FakeFleet(hosts=[host(last_seen=None, created_at="2026-12-01T00:00:00.000Z", decided_at=None)],
                              agents=[])
            self.assertEqual(run_main(base[:-1] + ["null"], never)[0], 0)
        rc, out, _ = run_main(["list-hosts", "--match", "stopwatch"], FakeFleet())
        self.assertEqual(rc, 0)
        listed = json.loads(out)
        self.assertEqual((listed["count"], listed["hosts"][0]["id"]), (1, HOST))
        for s in ("HASH-VALUE", "SECRET-TASK-TEXT", "relayuser"):
            self.assertNotIn(s, out)

    def test_arguments(self):
        a, ok = Arguments(), ["--expect-revision", "4", "--expect-last-seen", SEEN_LONG_AGO]
        for argv in (["delete-host", HOST, *ok],  # --expect-name required
                     ["delete-host", "97df5f09", "--expect-name", "x", *ok],
                     ["delete-host", HOST, "--expect-name", " ", *ok],
                     ["delete-host", HOST, "--expect-name", "x", "--expect-last-seen", SEEN_LONG_AGO],
                     ["delete-host", HOST, "--expect-name", "x", "--expect-revision", "0",
                      "--expect-last-seen", SEEN_LONG_AGO],
                     ["delete-host", HOST, "--expect-name", "x", "--expect-revision", "4",
                      "--expect-last-seen", "yesterday"],
                     ["delete-host", HOST, "--expect-name", "x", "--expect-revision", "4"]):
            self.assertEqual(a.run_main("--username", "u@x", *argv)[0], 2, argv)


DECISION = "2026-12-20-fleet-cleanup"
INST = "cc741145-0000-4000-8000-000000000006"
ENV = "e0e0e0e0-0000-4000-8000-000000000007"
RECENT_SEEN = "2026-12-17T07:58:00.000Z"  # about 2 days before NOW
VERIFY = "d4a7cb23-7ba3-4ccf-ae7a-dac2ef0da0b9"  # the external host the decision names


def ended_host(**over):
    """A blocked, revoked Relay environment host seen recently, of a worker whose environment is destroyed."""
    h = env_host(last_seen=RECENT_SEEN, created_at="2026-12-17T07:55:00.000Z", requested_at=None, decided_at=None,
                 metadata={"scope": "worker-environment", "provider": "kubernetes", "workerId": WORKER,
                           "installationId": INST, "environmentId": ENV})
    h.update(over)
    return h


def env_view(env=ENV, state="destroyed", provider="absent", unsettled=0, current=True):
    return {"id": env, "sequence": 1, "current": current, "state": state, "providerState": provider,
            "unsettledOperations": unsettled}


def worker_view(removed=1797000000000, phase="removed", envs=None, **over):
    v = {"id": WORKER, "name": "pw-web-s01", "installationId": INST, "revision": 3, "phase": phase,
         "removedAt": removed, "environments": [env_view()] if envs is None else envs}
    v.update(over)
    return {WORKER: (200, v)}


class OwnerDecision(unittest.TestCase):
    def delete(self, f, name=f"Worker {WORKER}", last_seen=RECENT_SEEN, decision=DECISION, hid=HOST, revision=4):
        return rac.delete_host(f, hid, name, revision, last_seen, now=NOW, decision=decision)

    def refused(self, f, **kw):
        with self.assertRaises(rac.Fail) as cm:
            self.delete(f, **kw)
        self.assertEqual(f.deleted(), [], kw)
        return str(cm.exception)

    def ended(self, cls=FakeFleet, **over):
        return cls(hosts=[ended_host(**over.pop("host", {}))],
                   agents=over.pop("agents", [agent(updated_at=RECENT_SEEN, worker_name="pw-web-s01")]),
                   workers=over.pop("workers", worker_view()), **over)

    def test_a_recent_ended_host_goes_only_under_the_decision(self):
        self.assertIn("within 7 days", self.refused(self.ended(), decision=None))
        f = self.ended()
        out = self.delete(f)
        self.assertIs(out["deleted"], True)
        self.assertIs(out["recentHost"], True)
        self.assertEqual(out["ownerDecision"], DECISION)
        gets = f.gets()
        self.assertEqual(gets[:2], ["/api/agents", "/api/connectors"])
        self.assertEqual(gets[-4:], [f"/api/workers/{WORKER}", "/api/agents", "/api/connectors", "/api/connectors"])

    def test_an_unknown_decision_refuses(self):
        f = self.ended()
        with self.assertRaises(rac.Fail):
            rac.delete_host(f, HOST, f"Worker {WORKER}", 4, RECENT_SEEN, now=NOW, decision="something-else")
        self.assertEqual(f.calls, [])

    def test_a_recent_host_must_be_revoked_and_blocked(self):
        for over in ({"revoked": False}, {"access_state": "approved"}, {"access_state": "expired"}):
            self.assertIn("revoked and blocked", self.refused(self.ended(host=over)))

    def test_the_environment_must_be_destroyed_or_its_provider_absent(self):
        for env in (env_view(state="failed", provider="absent"), env_view(state="destroyed", provider="absent")):
            self.assertIs(self.delete(self.ended(workers=worker_view(envs=[env])))["deleted"], True)
        # a stop that succeeded leaves the environment stopped and its storage retained: Relay's cluster view
        # calls that worker `deleted`, this check does not accept it
        for env in (env_view(state="destroyed", provider="running"), env_view(state="destroyed", provider="stopped"),
                    env_view(state="destroyed", provider=None), env_view(state="failed", provider="running"),
                    env_view(state="stopped", provider=None), env_view(state="stopped", provider="running"),
                    env_view(state="failed", provider="stopped"), env_view(state="destroying", provider="absent"),
                    env_view(state="ready", provider="running")):
            self.assertIn("neither destroyed nor failed", self.refused(self.ended(workers=worker_view(envs=[env]))))

    def test_a_stopped_environment_counts_only_for_a_removed_worker_under_the_exception(self):
        for provider in ("stopped", "absent"):
            stopped = env_view(state="stopped", provider=provider)
            self.assertIs(self.delete(self.ended(workers=worker_view(envs=[stopped])))["deleted"], True)
            # a worker that is not removed: its stopped current environment contradicts no-environment
            self.refused(self.ended(workers=worker_view(removed=None, phase="no-environment", envs=[stopped])))
            not_current = dict(stopped, current=False)
            self.assertIn("neither destroyed", self.refused(self.ended(
                workers=worker_view(removed=None, phase="no-environment", envs=[not_current]))))
            # a decision without the exception
            plain = {k: v for k, v in rac.OWNER_DECISIONS[DECISION].items() if k != "stoppedWhenRemoved"}
            with mock.patch.dict(rac.OWNER_DECISIONS, {DECISION: plain}):
                self.assertIn("neither destroyed", self.refused(self.ended(workers=worker_view(envs=[stopped]))))
        self.assertIn("unsettled", self.refused(self.ended(workers=worker_view(envs=[env_view(unsettled=1)]))))

    def test_the_worker_must_be_removed_or_without_a_live_environment(self):
        self.assertIs(self.delete(self.ended(workers=worker_view(removed=None, phase="no-environment")))["deleted"],
                      True)  # a researcher: the worker stays, its environment is destroyed
        for phase in ("running", "stopped", "unknown", "cleanup-pending", "pending"):
            self.assertIn("not removed", self.refused(self.ended(workers=worker_view(removed=None, phase=phase))))

    def test_the_host_environment_must_be_listed_once(self):
        other = env_view(env="22222222-0000-4000-8000-000000000009", current=False)
        for envs in ([], [other], [env_view(), env_view(current=False)]):
            self.assertIn("listed", self.refused(self.ended(workers=worker_view(envs=envs))))
        self.assertIs(self.delete(self.ended(workers=worker_view(envs=[other, env_view()])))["deleted"], True)
        self.refused(self.ended(workers=worker_view(envs=[dict(other, current=True), env_view()])))  # two current

    def test_a_contradictory_worker_view_refuses(self):
        running = env_view(env="33333333-0000-4000-8000-00000000000c", state="ready", provider="running")
        # not removed, phase no-environment, yet a current environment that runs
        self.refused(self.ended(workers=worker_view(removed=None, phase="no-environment",
                                                    envs=[env_view(current=False), running])))
        self.assertIs(self.delete(self.ended(workers=worker_view(removed=None, phase="no-environment",
                                                                 envs=[env_view(current=False)])))["deleted"], True)
        for phase in ("running", "no-environment", "stopped"):  # removed, yet not in a removed phase
            self.refused(self.ended(workers=worker_view(phase=phase)))
        for phase in rac.REMOVED_PHASES:
            self.assertIs(self.delete(self.ended(workers=worker_view(phase=phase)))["deleted"], True)
        for removed in (0, -1, 1.5, float("inf"), float("nan"), 2 ** 53, True, "1797000000000"):
            self.refused(self.ended(workers=worker_view(removed=removed, phase="running")))
            self.refused(self.ended(workers=worker_view(removed=removed)))

    def test_one_classification_decides_whether_the_worker_is_read(self):
        # the clock jumps back across the cutoff between the reads: the worker was not read, so refuse
        old = {"last_seen": SEEN_LONG_AGO, "created_at": "2026-01-01T00:00:00.000Z"}
        f = self.ended(host=old, agents=[agent()], workers=worker_view(envs=[env_view(state="stopped",
                                                                                      provider="stopped")]))
        clock = [NOW, rac.iso_epoch(SEEN_LONG_AGO) + 86400]  # the second read sees the host one day old
        with mock.patch.object(rac.time, "time", side_effect=lambda: clock.pop(0) if len(clock) > 1 else clock[0]), \
                self.assertRaises(rac.Fail) as cm:
            rac.delete_host(f, HOST, f"Worker {WORKER}", 4, SEEN_LONG_AGO, decision=DECISION)
        self.assertIn("became recent", str(cm.exception))
        self.assertEqual(f.deleted(), [])

    def test_the_delete_verdict_reads_the_whole_answer(self):
        for body, want in (({"ok": True}, True), ({"ok": 1}, False), ({"ok": True, "deleted": False}, False),
                           ({}, False), ([], False)):
            out = self.delete(self.ended(delete_body=body))
            self.assertIs(out["deleteOk"], want, body)
        self.assertIs(self.delete(self.ended(delete_status=500, commits=False))["deleteOk"], False)
        self.assertIs(self.delete(self.ended(raises=True))["deleteOk"], False)

    def test_an_agent_of_another_worker_refuses(self):
        f = self.ended(agents=[agent(updated_at=RECENT_SEEN, worker_name="pw-web-s02")])
        self.assertIn("another worker", self.refused(f))
        self.assertIs(self.delete(self.ended(agents=[agent(updated_at=RECENT_SEEN, worker_name=None)]))["deleted"],
                      True)

    def test_a_malformed_or_foreign_worker_view_refuses(self):
        good = worker_view()[WORKER][1]
        bad = [(404, {"error": "x"}), (500, good), (200, None), (200, []),
               (200, dict(good, id="11111111-0000-4000-8000-000000000008")), (200, dict(good, id=WORKER.upper())),
               (200, dict(good, installationId="11111111-0000-4000-8000-000000000008")),
               (200, dict(good, name=None)), (200, dict(good, phase=None)), (200, dict(good, removedAt=True)),
               (200, dict(good, removedAt="2026-12-17")), (200, {k: v for k, v in good.items() if k != "removedAt"}),
               (200, dict(good, environments=None)), (200, dict(good, environments=[None])),
               (200, dict(good, environments=[dict(env_view(), unsettledOperations=False)])),
               (200, dict(good, environments=[dict(env_view(), unsettledOperations=-1)])),
               (200, dict(good, environments=[{k: v for k, v in env_view().items() if k != "providerState"}])),
               (200, dict(good, environments=[dict(env_view(), id=ENV.upper())])),
               (200, dict(good, environments=[dict(env_view(), state=None)]))]
        for reply in bad:
            self.refused(self.ended(workers={WORKER: reply}))
        for meta in ({"workerId": WORKER, "environmentId": ENV}, {"workerId": WORKER, "installationId": INST},
                     {"workerId": WORKER, "installationId": "x", "environmentId": ENV}):
            self.refused(self.ended(host={"metadata": {"scope": "worker-environment", **meta}}))

    def test_a_recent_external_host_must_be_named_by_the_decision_and_empty(self):
        h = host(id=VERIFY, name="verify-7a-20261216", access_state="blocked", revoked=True, last_seen=RECENT_SEEN,
                 created_at="2026-12-17T07:55:00.000Z", requested_at=None, decided_at=None)
        kw = {"hid": VERIFY, "name": "verify-7a-20261216"}
        f = FakeFleet(hosts=[h], agents=[])
        self.assertIs(self.delete(f, **kw)["deleted"], True)
        self.assertFalse(any("/api/workers/" in p for p in f.gets()))
        self.assertIn("revoked and blocked", self.refused(FakeFleet(hosts=[dict(h, revoked=False)], agents=[]), **kw))
        self.assertIn("does not name", self.refused(FakeFleet(hosts=[dict(h, id=HOST)], agents=[]), hid=HOST,
                                                    name="verify-7a-20261216"))
        self.assertIn("does not name", self.refused(FakeFleet(hosts=[dict(h, name="verify-7b")], agents=[]),
                                                    hid=VERIFY, name="verify-7b"))
        with_agent = FakeFleet(hosts=[h], agents=[agent(connector_id=VERIFY, updated_at=RECENT_SEEN)])
        self.assertIn("agent records remain", self.refused(with_agent, **kw))

    def test_an_old_host_needs_no_worker_read(self):
        f = FakeFleet()
        self.assertIs(self.delete(f, name=HOST_NAME, last_seen=SEEN_LONG_AGO)["deleted"], True)
        self.assertFalse(any("/api/workers/" in p for p in f.gets()))

    def test_researchers_go_only_under_the_decision_and_dev_workers_never(self):
        for hid, label in rac.RESEARCHER_HOSTS.items():
            h = host(id=hid, name=label)
            self.assertIn("owner's call", self.refused(FakeFleet(hosts=[h], agents=[]), hid=hid, name=label,
                                                       last_seen=SEEN_LONG_AGO, decision=None))
            out = self.delete(FakeFleet(hosts=[h], agents=[]), hid=hid, name=label, last_seen=SEEN_LONG_AGO)
            self.assertIs(out["deleted"], True)
        for wid in rac.PROTECTED_WORKERS:
            f = FakeFleet(hosts=[env_host(metadata={"workerId": wid})], agents=[agent(worker_name="researcher-1")])
            self.assertIs(self.delete(f, last_seen=SEEN_LONG_AGO)["deleted"], True)
        for hid, label in rac.DEV_WORKER_HOSTS.items():
            f = FakeFleet(hosts=[host(id=hid, name=label)], agents=[])
            self.assertIn("protected", self.refused(f, hid=hid, name=label, last_seen=SEEN_LONG_AGO))

    def test_every_other_guard_still_applies_under_the_decision(self):
        cases = [
            ({"host": {"online": True}}, {}),
            ({"agents": [agent(updated_at=RECENT_SEEN, status="idle")]}, {}),
            ({}, {"revision": 5}),
            ({}, {"last_seen": "2026-12-17T07:58:01.000Z"}),
            ({}, {"name": "Worker other"}),
            ({"sessions": [{"id": "s", "connector_id": HOST, "state": "open"}]}, {}),
            ({"bindings": [{"id": "b", "host_id": HOST, "state": "failed"}]}, {}),
            ({"profiles": [{"id": "p", "revision": 1, "connector_id": HOST, "name": "x", "enabled": False}]}, {}),
        ]
        for over, kw in cases:
            self.refused(self.ended(**over), **kw)

    def changed_during(self, at_path, change, **over):
        """A fleet whose state changes when `at_path` is first read (after the first host and agent reads)."""
        class Changing(FakeFleet):
            fired = False

            def api(self, method, path, payload=None):
                if path == at_path and not self.fired:
                    self.fired = True
                    change(self)
                return super().api(method, path, payload)
        return self.ended(cls=Changing, **over)

    def test_a_change_to_the_host_or_its_agents_during_the_checks_refuses(self):
        def touch(f):
            f.agents = [agent(updated_at="2026-12-18T00:00:00.000Z", worker_name="pw-web-s01")]

        def add(f):
            f.agents = f.agents + [agent(id="a9a9a9a9-0000-4000-8000-000000000010", updated_at=RECENT_SEEN)]

        def rewire(f):  # the host now names a running worker
            running = "b9b9b9b9-0000-4000-8000-000000000011"
            f.hosts = [ended_host(metadata=dict(f.hosts[0]["metadata"], workerId=running))]

        def external(f):
            f.hosts = [dict(f.hosts[0], lifecycle_owner="external")]

        for path in ("/api/agent-profiles", f"/api/workers/{WORKER}"):
            for change in (touch, add, rewire, external):
                f = self.changed_during(path, change)
                why = self.refused(f)
                # turned external, the final read's row guard already refuses it (the decision does not name it)
                want = "does not name" if change is external else "changed during the checks"
                self.assertIn(want, why, (path, change.__name__))

    def test_an_old_host_turning_recent_during_the_checks_refuses(self):
        def touch(f):
            f.agents = [agent(updated_at=RECENT_SEEN)]
        f = self.changed_during("/api/agent-profiles", touch, host={"last_seen": SEEN_LONG_AGO,
                                                                     "created_at": "2026-01-01T00:00:00.000Z"},
                                agents=[agent()])
        self.assertIn("changed during the checks", self.refused(f, last_seen=SEEN_LONG_AGO))
        self.assertFalse(any("/api/workers/" in p for p in f.gets()))

    def test_the_owner_order_removes_any_host_but_the_dev_workers(self):
        every = "2026-12-20-owner-remove-all-but-dev-workers"
        stopped = worker_view(removed=None, phase="stopped", envs=[env_view(state="stopped", provider="stopped")])
        # recent, its worker live and its environment stopped: no worker read, it goes
        f = self.ended(workers=stopped)
        self.assertIs(self.delete(f, decision=every)["deleted"], True)
        self.assertFalse(any("/api/workers/" in p for p in f.gets()))
        self.refused(self.ended(workers=stopped))  # the fleet-cleanup decision still refuses it
        # recent, outside Relay environments, not named, not revoked: it goes
        h = host(name="laptop", access_state="approved", revoked=False, last_seen=RECENT_SEEN)
        self.assertIs(self.delete(FakeFleet(hosts=[h], agents=[agent(updated_at=RECENT_SEEN)]), name="laptop",
                                  decision=every)["deleted"], True)
        # the guards that remain
        for hid, label in rac.DEV_WORKER_HOSTS.items():
            dw = host(id=hid, name=label, last_seen=RECENT_SEEN)
            self.assertIn("protected", self.refused(FakeFleet(hosts=[dw], agents=[]), hid=hid, name=label,
                                                    decision=every))
        self.assertIn("offline", self.refused(FakeFleet(hosts=[dict(h, online=True)], agents=[]), name="laptop",
                                              decision=every))
        busy = FakeFleet(hosts=[h], agents=[agent(updated_at=RECENT_SEEN, status="idle")])
        self.assertIn("not offline", self.refused(busy, name="laptop", decision=every))
        for kw in ({"revision": 5}, {"last_seen": "2026-12-17T07:58:01.000Z"}, {"name": "other"}):
            self.refused(FakeFleet(hosts=[h], agents=[]), **{"name": "laptop", "decision": every, **kw})
        # a dev-worker under an id that is not pinned: refused by name, under every decision
        for dec in (None, DECISION, every):
            for f2 in (FakeFleet(hosts=[dict(h, name="dev-worker-5")], agents=[]),
                       FakeFleet(hosts=[h], agents=[agent(updated_at=RECENT_SEEN, worker_name="dev-worker-2")])):
                name = f2.hosts[0]["name"]
                self.assertIn("dev-worker", self.refused(f2, name=name, decision=dec))
        pending = dict(h, access_state="pending")
        self.refused(FakeFleet(hosts=[pending], agents=[]), name="laptop", decision=every)
        self.refused(FakeFleet(hosts=[h], agents=[], sessions=[{"id": "s", "connector_id": HOST, "state": "open"}]),
                     name="laptop", decision=every)

    def test_main_accepts_the_decision_flag(self):
        base = ["delete-host", HOST, "--expect-name", f"Worker {WORKER}", "--expect-revision", "4",
                "--expect-last-seen", RECENT_SEEN]
        with mock.patch.object(rac.time, "time", return_value=NOW):
            self.assertEqual(run_main(base + ["--owner-decision", DECISION], self.ended())[0], 0)
            rc, _, err = run_main(base, self.ended())
            self.assertEqual((rc, "within 7 days" in err), (2, True))
        self.assertEqual(Arguments().run_main("--username", "u@x", *base, "--owner-decision", "nope")[0], 2)


RM_DECISION = "2026-12-23-relay-1003-ended-researchers"
RM_WORKER = "1ffacbef-de47-4d6c-a429-abd83281bd8f"
RM_NAME = "researcher-1"
RM_INST = "df04a441-05c6-48ce-99bf-24a253efb9bf"


def cluster_agent(**kw):
    """A ClusterAgentView (lifecycle.ts agentRows) of an ended agent: the console's Remove-only entry."""
    row = {"workerId": RM_WORKER, "name": RM_NAME, "grantId": "6a6a6a6a-0000-4000-8000-000000000001",
           "environmentId": "7b7b7b7b-0000-4000-8000-000000000001", "slot": "relay-df04a441-s01", "state": "deleted",
           "pendingOperationIds": [], "removed": False, "holdsStorage": False, "deletedAt": 1766400000000,
           "leaseExpiresAt": RM_LEASE}
    row.update(kw)
    return row


RM_NOW = 1798032000.0  # 2026-12-23T13:20:00Z
RM_LEASE = 1797033600000  # 2026-12-12T00:00:00Z, long expired


def linked_env(**kw):
    e = {"id": "7b7b7b7b-0000-4000-8000-000000000001", "sequence": 1, "current": True, "state": "destroyed",
         "providerState": "absent", "retainedWorkspace": False, "computeReserved": False, "storageReserved": False,
         "credentialsRevoked": True, "unsettledOperations": 0}
    e.update(kw)
    return e


def rm_worker_view(**kw):
    """GET /api/workers/WORKER (service.ts) of an ended, not removed worker."""
    w = {"id": RM_WORKER, "name": RM_NAME, "installationId": RM_INST, "revision": 7, "phase": "no-environment",
         "removedAt": None, "latestLeaseExpiresAt": RM_LEASE, "environments": [linked_env()]}
    w.update(kw)
    return w


class FakeClusterHub:
    """GET /api/clusters/INST/agents answers {items: rows}; GET /api/workers/WORKER answers `worker`; POST .../remove
    marks the row removed when `commits` and answers `post_status` with the agent's view. Every call is recorded with
    its payload."""

    def __init__(self, rows=None, post_status=200, commits=None, post_raises=False, read_back_fails=False,
                 listing=None, worker=None, worker_status=200, after_rows=None):
        self.rows = [cluster_agent()] if rows is None else rows
        self.post_status, self.post_raises, self.read_back_fails = post_status, post_raises, read_back_fails
        self.commits = (post_status == 200) if commits is None else commits
        self.listing, self.calls = listing, []
        self.worker = rm_worker_view() if worker is None else worker
        self.worker_status, self.after_rows = worker_status, after_rows

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == f"/api/workers/{RM_WORKER}":
            return self.worker_status, self.worker
        if method == "GET" and path == f"/api/clusters/{RM_INST}/agents":
            posted = any(m == "POST" for m, _, _ in self.calls)
            if self.read_back_fails and posted:
                return 502, None
            if self.after_rows is not None and posted:
                return 200, {"items": self.after_rows}
            return (200, self.listing) if self.listing is not None else (200, {"items": [dict(r) for r in self.rows]})
        if method == "POST" and path == f"/api/clusters/agents/{RM_WORKER}/remove":
            if self.commits:
                for r in self.rows:
                    if r["workerId"] == RM_WORKER:
                        r["removed"] = True
            if self.post_raises:
                raise TimeoutError("timed out")
            if self.post_status != 200:
                return self.post_status, {"code": "conflict", "message": "no"}
            return 200, dict(next(r for r in self.rows if r["workerId"] == RM_WORKER))
        raise AssertionError(f"unexpected call {method} {path}")

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


class RemoveClusterAgent(unittest.TestCase):
    def remove(self, hub, worker=RM_WORKER, name=RM_NAME, inst=RM_INST, decision=RM_DECISION):
        return rac.remove_cluster_agent(hub, worker, name, inst, decision, now=RM_NOW)

    def refused(self, hub, **kw) -> str:
        with self.assertRaises(rac.Fail) as cm:
            self.remove(hub, **kw)
        self.assertEqual(hub.posts(), [], "a refusal sends nothing")
        self.assertIn("refused, nothing sent", str(cm.exception))
        return str(cm.exception)

    def test_the_decision_names_exactly_the_six_agents_of_relay_1003(self):
        k8s1, k8s2, k8s3 = ("581e19fb-34f7-4d7a-83a7-bf6d15651311", "df04a441-05c6-48ce-99bf-24a253efb9bf",
                            "bb258def-09c2-43fd-a206-55f01b21577c")
        self.assertEqual(rac.REMOVE_DECISIONS[RM_DECISION]["agents"], {  # the #1003 inventory's six rows, exactly
            "1ffacbef-de47-4d6c-a429-abd83281bd8f": ("researcher-1", k8s2),
            "10efb497-95bc-48ee-905c-5e3fb9ac125b": ("researcher-2", k8s2),
            "9a6f4877-6e04-488d-b496-419faadefc98": ("researcher-3", k8s2),
            "99f9bef6-ecd2-492b-879c-aa541d111b1a": ("researcher-4", k8s2),
            "b75d48d6-0581-4cb3-8110-015b68023dcf": ("researcher-agent1", k8s1),
            "f13b268f-2c35-421d-914f-7fbbefe3e533": ("researcher-new-1", k8s3)})
        self.assertEqual({w: n for w, (n, _) in rac.REMOVE_DECISIONS[RM_DECISION]["agents"].items()},
                         rac.PROTECTED_WORKERS)
        self.assertEqual(list(rac.REMOVE_DECISIONS), [RM_DECISION])

    def test_an_ended_agent_is_removed_once_and_read_back(self):
        hub = FakeClusterHub()
        out = self.remove(hub)
        self.assertIs(out["removed"], True)
        self.assertIs(out["accepted"], True)
        self.assertEqual([(m, p) for m, p, _ in hub.calls],
                         [("GET", f"/api/clusters/{RM_INST}/agents"),
                          ("GET", f"/api/workers/{RM_WORKER}"),
                          ("POST", f"/api/clusters/agents/{RM_WORKER}/remove"),
                          ("GET", f"/api/clusters/{RM_INST}/agents")])
        op = str(rac.uuid.uuid5(rac.REMOVE_NS, f"{RM_DECISION}/{RM_WORKER}"))
        self.assertEqual(hub.posts()[0][2], {"operationId": op})  # the console's body, nothing else
        self.assertEqual(out["operationId"], op)
        self.assertEqual(out["before"]["state"], "deleted")
        self.assertIs(out["after"]["removed"], True)

    def test_a_rerun_replays_the_same_operation_id(self):
        a, b = FakeClusterHub(commits=False, post_status=200), FakeClusterHub()
        self.remove(a)
        self.remove(b)
        self.assertEqual(a.posts()[0][2], b.posts()[0][2])

    def test_an_agent_that_already_reads_removed_sends_nothing(self):
        hub = FakeClusterHub(rows=[cluster_agent(removed=True)])
        out = self.remove(hub)
        self.assertEqual((out["sent"], out["removed"], hub.posts()), (False, True, []))

    def test_only_the_decision_s_agents_with_their_name_and_installation(self):
        other = "0d0d0d0d-0000-4000-8000-000000000001"
        for text, kw in (("unknown owner decision", {"decision": "nope"}), ("does not name", {"worker": other}),
                         ("does not name", {"name": "researcher-2"}),
                         ("does not name", {"inst": "bb258def-09c2-43fd-a206-55f01b21577c"})):
            with self.subTest(kw=kw):
                hub = FakeClusterHub()
                self.assertIn(text, self.refused(hub, **kw))
                self.assertEqual(hub.calls, [], "the decision is checked before any read")

    def test_a_dev_worker_is_never_removed_even_if_a_decision_named_it(self):
        with mock.patch.dict(rac.REMOVE_DECISIONS, {"x": {"text": "", "agents": {RM_WORKER: ("Dev-Worker-1", RM_INST)}}}):
            hub = FakeClusterHub(rows=[cluster_agent(name="Dev-Worker-1")])
            self.assertIn("dev-worker", self.refused(hub, name="Dev-Worker-1", decision="x"))
            self.assertEqual(hub.calls, [])

    def test_anything_but_the_remove_only_entry_refuses(self):
        cases = {
            "not in its cluster's list": [],
            "more than one row": [cluster_agent(), cluster_agent()],
            "named": [cluster_agent(name="researcher-9")],
            "`removed` reads": [cluster_agent(removed=None)],
            "its state is 'terminated'": [cluster_agent(state="terminated")],
            "its state is 'running'": [cluster_agent(state="running")],
            "its state is None": [cluster_agent(state=None)],
            "`holdsStorage` reads True": [cluster_agent(holdsStorage=True)],
            "`holdsStorage` reads None": [cluster_agent(holdsStorage=None)],
            "operations are pending": [cluster_agent(pendingOperationIds=["8c8c8c8c-0000-4000-8000-000000000001"])],
            "`removed` reads 0": [cluster_agent(removed=0)],
            "`holdsStorage` reads 0": [cluster_agent(holdsStorage=0)],
            "`leaseExpiresAt` reads 1798032060000": [cluster_agent(leaseExpiresAt=1798032060000)],  # a minute ahead
            "`leaseExpiresAt` reads '2026-12-12'": [cluster_agent(leaseExpiresAt="2026-12-12")],
            "`leaseExpiresAt` reads True": [cluster_agent(leaseExpiresAt=True)],
            "`leaseExpiresAt` reads 0": [cluster_agent(leaseExpiresAt=0)],
            "`leaseExpiresAt` reads -5": [cluster_agent(leaseExpiresAt=-5)],
            "`leaseExpiresAt` reads 1798031970000": [cluster_agent(leaseExpiresAt=1798031970000)],  # 30 s ago: margin
            "`leaseExpiresAt` reads 1798031940001": [cluster_agent(leaseExpiresAt=1798031940001)],  # 59.999 s ago
        }
        for text, rows in cases.items():
            with self.subTest(text):
                self.assertIn(text, self.refused(FakeClusterHub(rows=rows)))
        # the margin's edge: exactly a minute past goes, on both reads
        edge = FakeClusterHub(rows=[cluster_agent(leaseExpiresAt=1798031940000)],
                              worker=rm_worker_view(latestLeaseExpiresAt=1798031940000))
        self.assertIs(self.remove(edge)["removed"], True)
        for key in ("holdsStorage", "leaseExpiresAt"):
            missing = cluster_agent()
            del missing[key]
            self.refused(FakeClusterHub(rows=[missing]))
        self.refused(FakeClusterHub(rows=[cluster_agent(pendingOperationIds=None)]))
        out = self.remove(FakeClusterHub(rows=[cluster_agent(leaseExpiresAt=None)]))  # never leased: it goes
        self.assertIs(out["removed"], True)

    def test_a_foreign_worker_with_the_same_name_is_not_this_agent(self):
        other = cluster_agent(workerId="0d0d0d0d-0000-4000-8000-000000000001", state="running", holdsStorage=True)
        self.assertIs(self.remove(FakeClusterHub(rows=[other, cluster_agent()]))["removed"], True)  # ignored
        self.assertIn("not in its cluster's list", self.refused(FakeClusterHub(rows=[other])))

    def test_the_worker_view_must_show_an_ended_worker_that_holds_nothing(self):
        cases = {
            "HTTP 404": (404, rm_worker_view()),
            "not this agent's worker view": (200, rm_worker_view(id="0d0d0d0d-0000-4000-8000-000000000001")),
            "on this installation": (200, rm_worker_view(installationId="bb258def-09c2-43fd-a206-55f01b21577c")),
            "names 'researcher-2'": (200, rm_worker_view(name="researcher-2")),
            "says removed": (200, rm_worker_view(removedAt=1766400000000)),
            "phase is 'stopped'": (200, rm_worker_view(phase="stopped")),
            "latest lease reads 1798032060000": (200, rm_worker_view(latestLeaseExpiresAt=1798032060000)),
            "still holds storage": (200, rm_worker_view(environments=[
                linked_env(), linked_env(id="8d8d8d8d-0000-4000-8000-000000000001", current=False, state="stopped",
                                         storageReserved=True)])),
            "unsettled": (200, rm_worker_view(environments=[linked_env(unsettledOperations=1)])),
            "latest lease reads 0": (200, rm_worker_view(latestLeaseExpiresAt=0)),
            "latest lease reads 1.5": (200, rm_worker_view(latestLeaseExpiresAt=1.5)),
            "latest lease reads 1798031940001": (200, rm_worker_view(latestLeaseExpiresAt=1798031940001)),
            "current environment exactly once": (200, rm_worker_view(environments=[])),
        }
        other_env = "8d8d8d8d-0000-4000-8000-000000000001"
        for envs in ([linked_env(id=other_env)],                                    # the current one is missing
                     [linked_env(), linked_env()],                                  # listed twice, both current
                     [linked_env(), linked_env(current=False)],                     # listed twice, one current
                     [linked_env(current=False)],                                   # not marked current
                     [linked_env(current=False), linked_env(id=other_env, current=True)],  # another one is current
                     [linked_env(state="stopped")],                                 # not destroyed
                     [linked_env(), linked_env(id=other_env, current=True)]):       # two marked current
            cases[f"current environment exactly once: {envs}"] = (200, rm_worker_view(environments=envs))
        # every linked environment is checked for its shape, not only the current one
        for bad in (dict(storageReserved=0), dict(id="env-1"), dict(id=None), dict(current=1), dict(current=None),
                    dict(state=None), dict(unsettledOperations=None), dict(unsettledOperations=False)):
            other = linked_env(id=other_env, current=False)
            other.update(bad)
            cases[f"a linked environment lacks: [{bad}]"] = (200, rm_worker_view(environments=[linked_env(), other]))
        for key in ("id", "current"):
            other = linked_env(id=other_env, current=False)
            del other[key]
            cases[f"a linked environment lacks: [no {key}]"] = (200, rm_worker_view(environments=[linked_env(), other]))
        for text, (st, view) in cases.items():
            with self.subTest(text):
                self.assertIn(text.split(": [")[0], self.refused(FakeClusterHub(worker=view, worker_status=st)))
        no_env = cluster_agent(environmentId=None)  # the cluster row names no current environment
        self.assertIn("current environment exactly once", self.refused(FakeClusterHub(rows=[no_env])))
        for key in ("removedAt", "latestLeaseExpiresAt"):
            v = rm_worker_view()
            del v[key]
            self.refused(FakeClusterHub(worker=v))
        self.refused(FakeClusterHub(worker=rm_worker_view(environments=None)))
        self.refused(FakeClusterHub(worker=rm_worker_view(environments=[1])))
        # a destroyed environment that still says storageReserved is not destroyed again by Remove: it goes
        ok = rm_worker_view(environments=[linked_env(storageReserved=True)])
        self.assertIs(self.remove(FakeClusterHub(worker=ok))["removed"], True)

    def test_a_malformed_list_refuses_before_sending(self):
        for listing in ({"items": None}, {"items": [1]}, [], {"agents": []}):
            with self.subTest(listing=listing):
                hub = FakeClusterHub(listing=listing)
                with self.assertRaises(rac.Fail):
                    self.remove(hub)
                self.assertEqual(hub.posts(), [])

    def test_after_sending_the_read_back_decides(self):
        out = self.remove(FakeClusterHub(post_raises=True))  # no answer, but it committed
        self.assertEqual((out["accepted"], out["removed"]), (False, True))
        out = self.remove(FakeClusterHub(post_status=409))  # refused: still listed, not removed
        self.assertEqual((out["status"], out["accepted"], out["removed"]), (409, False, False))
        self.assertEqual(out["answer"], {"code": "conflict"})
        out = self.remove(FakeClusterHub(read_back_fails=True))
        self.assertIsNone(out["removed"])
        self.assertIn("readBackError", out)
        out = self.remove(FakeClusterHub(commits=False))  # accepted, not removed: a deferred Remove
        self.assertEqual((out["accepted"], out["removed"]), (True, False))
        for after in ([], [cluster_agent(removed=True), cluster_agent(removed=True)], [cluster_agent(removed=None)]):
            with self.subTest(after=after):
                out = self.remove(FakeClusterHub(after_rows=after))  # cannot say either way
                self.assertIsNone(out["removed"])
                self.assertIn("readBackError", out)
        out = self.remove(FakeClusterHub(post_status=500, commits=True))  # a 500 that committed
        self.assertEqual((out["accepted"], out["removed"]), (False, True))

    RM_ARGV = ["remove-cluster-agent", RM_WORKER, "--expect-name", RM_NAME, "--installation", RM_INST,
               "--owner-decision", RM_DECISION]

    def run_rm(self, hub):
        with mock.patch.object(rac.time, "time", return_value=RM_NOW):  # the leases' clock, not the wall clock
            return run_main(self.RM_ARGV, hub)

    def test_main_exit_codes(self):
        rc, out, _ = self.run_rm(FakeClusterHub())
        self.assertEqual(rc, 0)
        self.assertIn('"removed": true', out)
        rc, _, err = self.run_rm(FakeClusterHub(rows=[cluster_agent(removed=True)]))
        self.assertEqual((rc, "nothing sent" in err), (0, True))
        rc, _, _ = self.run_rm(FakeClusterHub(rows=[cluster_agent(leaseExpiresAt=1798031970000)]))
        self.assertEqual(rc, 2)  # the patched clock decides: 30 s past is inside the margin

    def test_main_never_reads_an_unconfirmed_remove_as_refused(self):
        # No answer proves nothing is pending (claimOperation commits the cutoff first): every outcome but a confirmed
        # removal gets the same stop-and-inspect advice, a 4xx included, and never a bare "rerun".
        may_complete = ("It may still complete", "can complete it LATER", "do not rerun yet",
                        "do not treat the agent as kept", "cluster_agent_operations", "a new decision key")
        for label, hub, seen in (
                ("read-back failed", FakeClusterHub(read_back_fails=True), "state UNKNOWN"),
                ("accepted, read-back failed", FakeClusterHub(commits=False, read_back_fails=True), "state UNKNOWN"),
                ("accepted, not removed", FakeClusterHub(commits=False), "does NOT show the agent removed yet"),
                ("no answer, not removed", FakeClusterHub(post_raises=True, commits=False),
                 "does NOT show the agent removed yet"),
                ("a 500, not removed", FakeClusterHub(post_status=500, commits=False),
                 "does NOT show the agent removed yet"),
                ("a 409, not removed", FakeClusterHub(post_status=409), "does NOT show the agent removed yet"),
                ("a 403, read-back failed", FakeClusterHub(post_status=403, read_back_fails=True), "state UNKNOWN"),
                ("ambiguous read-back", FakeClusterHub(after_rows=[]), "state UNKNOWN")):
            with self.subTest(label):
                rc, out, err = self.run_rm(hub)
                self.assertEqual((rc, seen in err, '"before"' in out), (2, True, True))
                for text in may_complete:
                    self.assertIn(text, err)
                self.assertNotIn("Rerun the same command", err)
                self.assertNotIn("REFUSED", err)
        _, _, err = self.run_rm(FakeClusterHub(post_status=409))
        self.assertIn("(409, code 'conflict')", err)  # the hub's code is shown, so the operator can look it up

    def test_main_prints_what_the_list_showed_on_a_refusal(self):
        rc, out, err = self.run_rm(FakeClusterHub(rows=[cluster_agent(state="running")]))
        self.assertEqual((rc, "refused, nothing sent" in err), (2, True))
        self.assertIn('"state": "running"', out)
        self.assertIn('"sent": false', out)
        rc, out, _ = self.run_rm(FakeClusterHub(rows=[cluster_agent(), cluster_agent()]))
        self.assertEqual((rc, '"before": null' in out), (2, True))

        class WorkerViewRaises(FakeClusterHub):
            def api(self, method, path, payload=None):
                if path == f"/api/workers/{RM_WORKER}":
                    self.calls.append((method, path, payload))
                    raise TimeoutError("timed out")
                return super().api(method, path, payload)

        hub = WorkerViewRaises()
        rc, out, err = self.run_rm(hub)
        self.assertEqual((rc, "the worker view could not be read: TimeoutError: timed out\n" in err, hub.posts()), (2, True, []))
        self.assertIn('"state": "deleted"', out)  # the list's row is still printed

    def test_arguments(self):
        base = ["remove-cluster-agent", RM_WORKER, "--expect-name", RM_NAME]
        A = Arguments()
        self.assertEqual(A.run_main("--username", "u@x", *base, "--installation", "k8s-2",
                                    "--owner-decision", RM_DECISION)[0], 2)
        self.assertEqual(A.run_main("--username", "u@x", *base, "--installation", RM_INST,
                                    "--owner-decision", "nope")[0], 2)
        self.assertEqual(A.run_main("--username", "u@x", *base, "--installation", RM_INST)[0], 2)
        self.assertEqual(A.run_main("--username", "u@x", "remove-cluster-agent", RM_WORKER, "--expect-name", " ",
                                    "--installation", RM_INST, "--owner-decision", RM_DECISION)[0], 2)


SITE, SITE_NAME = "5f1c2f0e-1111-4222-8333-944445555666", "ailab-vm-1"
ACT, LATER_ACT = "0a0a0a0a-0000-4000-8000-000000000001", "0a0a0a0a-0000-4000-8000-000000000002"


class FakeSiteHub:
    """A VM site as the hub keeps it: a pause that is repeated pauses again, a resume that was carried out once ends nothing more."""

    def __init__(self, view=None, cluster=(404, {"code": "not_found"}), answer=None, raises=False, failed=()):
        self.view = {"id": SITE, "name": SITE_NAME, "state": "ready", "recoveryGeneration": "G"} if view is None else view
        self.cluster, self.answer, self.raises, self.failed = cluster, answer, raises, list(failed)
        self.paused, self.resumed, self.calls = False, set(), []

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if (method, path) == ("GET", f"/api/infrastructure/installations/{SITE}"):
            return (200, dict(self.view)) if self.view else (404, {"code": "not_found"})
        if (method, path) == ("GET", f"/api/clusters/{SITE}"):
            return self.cluster
        if method == "POST" and path in (f"/api/clusters/{SITE}/pause", f"/api/clusters/{SITE}/resume"):
            if self.answer is None:
                if path.endswith("/pause"):
                    self.paused = True
                elif payload["operationId"] not in self.resumed:
                    self.paused = False
                    self.resumed.add(payload["operationId"])
            if self.raises:
                raise TimeoutError("timed out")
            return self.answer or (200, {"paused": self.paused, "removeIssued": 0, "removeFailed": self.failed})
        raise AssertionError(f"unexpected call {method} {path}")

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


class PauseOfAVmSite(unittest.TestCase):
    def run_it(self, hub, op, operation=ACT, name=SITE_NAME):
        out, err = io.StringIO(), io.StringIO()
        argv = ["relay-admin-call.py", "--username", "u@x", op, SITE, "--expect-name", name, "--operation-id", operation]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", io.StringIO("pw\n")), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(rac, "Client", return_value=hub), mock.patch.object(rac, "login"), \
                mock.patch.object(rac, "logout", return_value=("logout 200", True)):
            rc = rac.main()
        return rc, out.getvalue(), err.getvalue()

    def test_each_is_one_call_with_the_given_operation(self):
        hub = FakeSiteHub()
        for op, operation, word, paused in (("pause-vm-site", ACT, "pause", True), ("resume-vm-site", LATER_ACT, "resume", False)):
            rc, out, err = self.run_it(hub, op, operation)
            self.assertEqual((rc, json.loads(out)["paused"], json.loads(out)["done"]), (0, paused, True), err)
            self.assertEqual(hub.posts()[-1], ("POST", f"/api/clusters/{SITE}/{word}", {"operationId": operation}))
        self.assertEqual(len(hub.posts()), 2)

    def test_an_old_resume_that_is_repeated_ends_no_later_pause(self):
        hub = FakeSiteHub()
        self.assertEqual(self.run_it(hub, "pause-vm-site", ACT)[0], 0)
        self.assertEqual(self.run_it(hub, "resume-vm-site", LATER_ACT)[0], 0)
        self.assertEqual(self.run_it(hub, "pause-vm-site", ACT)[0], 0)
        rc, out, err = self.run_it(hub, "resume-vm-site", LATER_ACT)
        self.assertEqual((rc, json.loads(out)["paused"], hub.paused), (2, True, True))
        self.assertIn("still PAUSED", err)

    def test_a_resume_that_names_agents_says_that_the_site_is_not_paused(self):
        rc, out, err = self.run_it(FakeSiteHub(answer=(200, {"paused": False, "removeFailed": [RM_WORKER]})), "resume-vm-site")
        self.assertEqual((rc, json.loads(out)["paused"], json.loads(out)["done"]), (2, False, False))
        self.assertIn("NOT paused any more, but the hub answered that 1 agent(s) could not be removed", err)

    def test_what_is_not_this_vm_site_is_refused_before_anything_is_sent(self):
        view = FakeSiteHub().view
        for label, hub, name, word in (
                ("no installation", FakeSiteHub(view={}), SITE_NAME, "HTTP 404"),
                ("another installation", FakeSiteHub(view={**view, "id": ACT}), SITE_NAME, "not this installation"),
                ("another name", FakeSiteHub(), "ailab-k8s-1", "name is 'ailab-vm-1'"),
                ("revoked", FakeSiteHub(view={**view, "state": "revoked"}), SITE_NAME, "'revoked'"),
                ("no state", FakeSiteHub(view={"id": SITE, "name": SITE_NAME}), SITE_NAME, "None"),
                ("a Kubernetes cluster", FakeSiteHub(cluster=(200, {"installationId": SITE})), SITE_NAME, "on its page"),
                ("unreadable", FakeSiteHub(cluster=(502, None)), SITE_NAME, "answers 502")):
            for op in ("pause-vm-site", "resume-vm-site"):
                with self.subTest(label, op=op):
                    rc, _, err = self.run_it(hub, op, name=name)
                    self.assertEqual((rc, hub.posts()), (2, []))
                    self.assertIn("refused, nothing sent", err)
                    self.assertIn(word, err)

    def test_only_the_hubs_own_word_makes_it_done(self):
        for label, hub, word in (
                ("no answer", FakeSiteHub(raises=True), "the SAME --operation-id"),
                ("a 502", FakeSiteHub(answer=(502, None)), "the SAME --operation-id"),
                ("not of the form", FakeSiteHub(answer=(200, {"paused": "yes", "removeFailed": []})), "the SAME --operation-id"),
                ("no list", FakeSiteHub(answer=(200, {"paused": True})), "the SAME --operation-id"),
                ("refused", FakeSiteHub(answer=(409, {"code": "installation_revoked"})), "REFUSED it (HTTP 409, installation_revoked)"),
                ("not paused", FakeSiteHub(answer=(200, {"paused": False, "removeFailed": []})), "NOT paused"),
                ("an agent is left", FakeSiteHub(failed=[RM_WORKER]), "1 agent(s) could not be removed")):
            with self.subTest(label):
                rc, out, err = self.run_it(hub, "pause-vm-site")
                self.assertEqual((rc, json.loads(out)["done"], len(hub.posts())), (2, False, 1))
                self.assertIn(word, err)

    def test_arguments(self):
        for op in ("pause-vm-site", "resume-vm-site"):
            for argv in ((op, "../../auth", "--expect-name", SITE_NAME, "--operation-id", ACT),
                         (op, SITE.upper(), "--expect-name", SITE_NAME, "--operation-id", ACT),
                         (op, SITE, "--expect-name", " ", "--operation-id", ACT),
                         (op, SITE, "--expect-name", SITE_NAME, "--operation-id", "1"),
                         (op, SITE, "--expect-name", SITE_NAME), (op, SITE, "--operation-id", ACT)):
                with self.subTest(argv=argv):
                    self.assertEqual(Arguments().run_main("--username", "u@x", *argv)[0], 2)


AP_HOST = "5b5b5b5b-0000-4000-8000-000000000007"
AP_ENV_HOST = "e4e4e4e4-0000-4000-8000-000000000008"
AP_PERSON = "c0c0c0c0-0000-4000-8000-000000000009"
AP_NAME, AP_ACCOUNT, AP_DECISION = "dev-worker-5", "c4", "a-decision-of-these-tests"
AP_ENDED = ("2026-12-31-dev-workers-5-6", "2027-01-01-dev-operator")  # entries that were there, and were taken out
# Made up here, and only here: the program has no entry (ApproveDecisions).
AP_ENTRY = {"text": "made up", "granted": True, "notAfter": "2999-01-01T00:00:00Z",
            "hosts": ("dev-worker-5", "dev-worker-6"), "account": AP_ACCOUNT}
AP_PATH = f"/api/connectors/{AP_HOST}/authorize"
AP_CODE = {"kind": "code", "mintedBy": AP_PERSON, "minterName": "SECRET-MINTER", "confirmed": True}


def in_seconds(n):
    """A time as the hub writes one, N seconds from now."""
    at = datetime.fromtimestamp(time.time() + n, timezone.utc)
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def waiting(meta=None, **over):
    """A host whose access request waits, as GET /api/connectors shows it (hostColumns, hostOrigins, online, health). The
    state, revoked, revision, owner of the lifecycle, times that are null, version, platform and scope are those of the
    first real one (2026-12-31). The hub gives a request 24 hours."""
    h = host(id=AP_HOST, name=AP_NAME, access_state="pending", revoked=True, revision=1, last_seen=None,
             requested_at=in_seconds(-3600), expires_at=in_seconds(23 * 3600), decided_at=None,
             owner_id=None, self_approved_by=None, owner_can_delete=False, owner_name=None,
             connect_origin={"kind": "anonymous"}, capabilities=[], health=None,
             metadata={"platform": "linux/x86_64", "version": "0.31.3", "panes": [], "scope": "account",
                       "sockets": [""], "account": AP_ACCOUNT, "linger": True, **(meta or {})})
    h.update(over)
    return h


def beside(h):
    """A host() or env_host() with what the hub sends of every host and the other OPs do not read."""
    return {"owner_id": None, "expires_at": None, "connect_origin": {"kind": "anonymous"}, **h}


def without(h, field):
    """The row without `field` (`metadata.X`: without that metadata field)."""
    row = h["metadata"] if field.startswith("metadata.") else h
    del row[field.rpartition(".")[2]]
    return h


class FakeApprovals:
    """GET /api/connectors and POST /api/connectors/AP_HOST/authorize, nothing else. The POST approves the host when
    `commits`; `then` changes the rows after it, as a running connector or another actor would. From call number
    `breaks` on nothing answers any more."""

    def __init__(self, hosts=None, status=200, body=None, commits=None, raises=False, read_back=None, then=None,
                 breaks=None):
        self.breaks = breaks
        self.hosts = [waiting(), beside(host(id=OTHER_HOST, name="dev-worker-9", online=True)),
                      beside(env_host(id=AP_ENV_HOST, access_state="approved", revoked=False))] if hosts is None else hosts
        self.status, self.body, self.raises, self.read_back, self.then = status, body, raises, read_back, then
        self.commits = (status == 200) if commits is None else commits
        self.calls = []

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if self.breaks is not None and len(self.calls) >= self.breaks:
            raise TimeoutError("timed out")
        if (method, path) == ("GET", "/api/connectors"):
            if self.posts() and self.read_back is not None:
                return self.read_back
            return 200, json.loads(json.dumps(self.hosts))
        if (method, path) == ("POST", AP_PATH):
            if self.commits:
                self.hosts[0].update(access_state="approved", revoked=False, revision=self.hosts[0]["revision"] + 1,
                                     decided_at="2026-12-31T10:00:00.000Z", expires_at=None)
            answer = self.body or (json.loads(json.dumps(self.hosts[0])) if self.status == 200 else {"error": "x"})
            if self.then:
                self.then(self.hosts)
            if self.raises:
                raise self.raises if isinstance(self.raises, Exception) else TimeoutError("timed out")
            return self.status, answer
        raise AssertionError(f"unexpected call {method} {path}")

    def has_session(self):  # what the real logout asks first
        return True

    def posts(self):
        return [(p, body) for m, p, body in self.calls if m == "POST" and p != "/api/auth/logout"]


class ApproveDecisions(unittest.TestCase):
    """The list as it is committed, without a patch: a change of what may be approved is a change of these tests."""

    def test_no_decision_is_committed(self):
        self.assertEqual(rac.APPROVE_DECISIONS, {})
        # And for the next one: delete-host and batch-delete-hosts accept every key of the other two lists.
        self.assertFalse(set(rac.APPROVE_DECISIONS) & {*rac.OWNER_DECISIONS, *rac.REMOVE_DECISIONS})

    def test_without_a_decision_nothing_is_sent_for_any_host(self):
        """Every way in: the entries that were there, with their hosts, the one of these tests, a decision for another
        operation, and none. The host waits as it should, so that the decision alone is what is missing."""
        why = "no owner decision names a host now, so this tool approves none; an administrator does it in Fleet"
        for name in ("dev-worker-5", "dev-worker-6", "dev-operator", HOST_NAME, ""):
            for key in (*AP_ENDED, AP_DECISION, *rac.OWNER_DECISIONS, *rac.REMOVE_DECISIONS, "", None):
                with self.subTest(name=name, key=key):
                    f = FakeApprovals(hosts=[waiting(name=name)])
                    with self.assertRaises(rac.Fail) as cm:
                        rac.approve_host(f, AP_HOST, name, 1, AP_ACCOUNT, [""], key)
                    self.assertEqual((str(cm.exception), cm.exception.rc, f.calls),
                                     (f"approve-host: refused, nothing sent: {why}", 2, []))
                    if key is None:
                        continue  # a required argument: ApproveHost.test_arguments
                    argv = [{AP_NAME: name, AP_DECISION: key}.get(a, a) for a in ApproveHost.ARGV]
                    rc, err = Arguments().run_main("--username", "u@x", *argv, stdin="")  # before the password and the login
                    self.assertEqual((rc, err.endswith(f"error: approve-host: refused, nothing sent: {why}\n")), (2, True))


class ApproveHost(unittest.TestCase):
    ARGV = ["approve-host", AP_HOST, "--expect-name", AP_NAME, "--expect-revision", "1", "--expect-account", AP_ACCOUNT,
            "--expect-sockets", "default", "--owner-decision", AP_DECISION]

    def setUp(self):
        self.decide()

    def decide(self, leave_out=None, **over):
        """The program with the entry of these tests, with OVER and without the field LEAVE_OUT."""
        entry = {**AP_ENTRY, **over}
        entry.pop(leave_out, None)
        p = mock.patch.dict(rac.APPROVE_DECISIONS, {AP_DECISION: entry})
        p.start()
        self.addCleanup(p.stop)

    def approve(self, f, name=AP_NAME, revision=1, account=AP_ACCOUNT, decision=AP_DECISION, now=None):
        return rac.approve_host(f, AP_HOST, name, revision, account, [""], decision, now)

    def refused(self, f, **kw):
        with self.assertRaises(rac.Fail) as cm:
            self.approve(f, **kw)
        self.assertEqual(f.posts(), [])
        self.assertEqual(cm.exception.rc, 2)
        return str(cm.exception)

    def test_an_entry_approves_until_its_end_and_nothing_after(self):
        self.decide(notAfter="2027-01-08T00:00:00Z")
        end = datetime(2027, 1, 8, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(rac.time, "time", return_value=end - 1):
            f = FakeApprovals()
            self.assertEqual((run_main(self.ARGV, f)[0], f.posts()), (0, [(AP_PATH, {"revision": 1})]))
        for now in (end, end + 1, end + 1e8):
            with mock.patch.object(rac.time, "time", return_value=now):
                f = FakeApprovals()
                self.assertRegex(self.refused(f), "nothing sent: the owner decision ended at 2027-01-08T00:00:00Z$")
                self.assertEqual(f.calls, [])
                rc, err = Arguments().run_main("--username", "u@x", *self.ARGV)  # fails if it reaches the login
                self.assertEqual((rc, "the owner decision ended at" in err), (2, True))

    def test_any_other_name_is_refused_before_a_request(self):
        for name in ("dev-worker-1", "dev-worker-7", "dev-worker-50", "Dev-Worker-5", "dev-worker-5 ", "", HOST_NAME):
            f = FakeApprovals(hosts=[waiting(name=name)])  # everything else is as it should be
            self.assertIn("names dev-worker-5 and dev-worker-6, not", self.refused(f, name=name), name)
            self.assertEqual(f.calls, [], name)
            argv = [name if a == AP_NAME else a for a in self.ARGV]
            rc, err = Arguments().run_main("--username", "u@x", *argv)  # fails if it reaches the login
            self.assertEqual((rc, "refused, nothing sent" in err), (2, True), name)
        # A decision for another operation, and the entries that were there: neither approves beside an entry.
        for key in (*rac.OWNER_DECISIONS, *rac.REMOVE_DECISIONS, *AP_ENDED):
            f = FakeApprovals()
            self.assertIn("unknown owner decision", self.refused(f, decision=key))
            self.assertEqual(f.calls, [])
            rc, err = Arguments().run_main("--username", "u@x", *[key if a == AP_DECISION else a for a in self.ARGV])
            self.assertEqual((rc, "unknown owner decision" in err), (2, True), key)

    def test_the_account_is_the_decisions(self):
        for account in ("root", "C4", "c4 ", "", "relayuser"):
            f = FakeApprovals(hosts=[waiting({"account": account})])  # the host has the account that is expected
            self.assertIn("the account of these hosts is 'c4', not", self.refused(f, account=account), account)
            self.assertEqual(f.calls, [], account)
            argv = [account if a == AP_ACCOUNT else a for a in self.ARGV]
            rc, err = Arguments().run_main("--username", "u@x", *argv)
            self.assertEqual((rc, "the account of these hosts is 'c4', not" in err), (2, True), account)

    def test_only_an_entry_that_is_granted_and_has_not_ended_approves(self):
        no = "the owner decision is not recorded as granted"
        end = "the owner decision has no notAfter that can be read"
        for leave_out, over, why in (
                ("granted", {}, no), *((None, {"granted": v}, no) for v in (False, None, "true", "True", 1, "yes", [True])),
                ("notAfter", {}, end), *((None, {"notAfter": v}, end) for v in (
                    None, "", "never", "2999-01-01", "2999-01-01T00:00:00", 32472144000, True)),
                (None, {"notAfter": "2026-12-30T00:00:00Z"}, "the owner decision ended at 2026-12-30T00:00:00Z")):
            with self.subTest(over or leave_out):
                self.decide(leave_out, **over)
                f = FakeApprovals()
                self.assertIn(why, self.refused(f))
                self.assertEqual(f.calls, [])
                rc, err = Arguments().run_main("--username", "u@x", *self.ARGV)
                self.assertEqual((rc, why in err), (2, True))
        self.decide()  # and the entry as it should be is taken
        self.assertEqual((run_main(self.ARGV, f)[0], len(f.posts())), (0, 1))

    def test_other_hosts_with_the_name_are_shown_and_only_an_approved_one_refuses(self):
        for state in ("blocked", "expired", "pending"):
            f = FakeApprovals(hosts=[waiting(), beside(host(name=AP_NAME, access_state=state)),
                                     beside(host(id=OTHER_HOST, name="x"))])
            out = self.approve(f)
            self.assertEqual((out["approved"], out["sameName"]), (True, [
                {"id": HOST, "access_state": state, "online": False, "last_seen": SEEN_LONG_AGO}]))
        self.assertEqual(self.approve(FakeApprovals())["sameName"], [])
        for over in ({}, {"online": True}, {"revoked": True}, {"lifecycle_owner": "relay-environment"}):
            f = FakeApprovals(hosts=[waiting(), beside(host(name=AP_NAME, **over))])  # approved, under another ID
            self.assertEqual(self.refused(f), "approve-host: refused, nothing sent: another host with this name, "
                                              f"{HOST}, is approved")
        rc, out, _ = run_main(self.ARGV, f)
        self.assertEqual((rc, json.loads(out)["sameName"][0]["access_state"], f.posts()), (2, "approved", []))

    def test_the_good_way_is_one_read_one_pinned_approval_and_one_read(self):
        for name in ("dev-worker-5", "dev-worker-6"):
            f = FakeApprovals()
            f.hosts[0]["name"] = name
            out = self.approve(f, name=name)
            self.assertEqual(f.calls, [("GET", "/api/connectors", None), ("POST", AP_PATH, {"revision": 1}),
                                       ("GET", "/api/connectors", None)])
            self.assertEqual((out["approved"], out["notAsWanted"], out["otherHostsUnchanged"]), (True, [], True))
            self.assertEqual(out["otherHosts"], {"before": 2, "after": 2, "missing": [], "added": [], "changed": {}})
            self.assertEqual((out["status"], out["body"]["access_state"], out["body"]["revision"]), (200, "approved", 2))
            for when, state, revoked, revision in (("before", "pending", True, 1), ("after", "approved", False, 2)):
                seen = out[when]
                self.assertEqual((seen["name"], seen["access_state"], seen["revoked"], seen["revision"]),
                                 (name, state, revoked, revision))
                self.assertEqual(seen["meta"], {"version": "0.31.3", "platform": "linux/x86_64", "scope": "account",
                                                "account": AP_ACCOUNT, "sockets": [""]})

    def test_each_difference_refuses_by_itself(self):
        no = "approve-host: refused, nothing sent: "
        for h, why in (
                (waiting(name="dev-worker-6"), "name is 'dev-worker-6', not 'dev-worker-5'"),
                (waiting(revision=2), "revision is 2, not 1"),
                (waiting(revoked=False), "revoked is False, not True"),
                (waiting(revoked=None), "revoked is None, not True"),
                (waiting(revoked=1), "revoked is 1, not True"),
                (waiting(access_state="approved"), "access_state is 'approved', not 'pending'"),
                (waiting(access_state="blocked"), "access_state is 'blocked', not 'pending'"),
                (waiting(access_state="expired"), "access_state is 'expired', not 'pending'"),
                (waiting(owner_id=AP_PERSON), f"owner_id is '{AP_PERSON}', not None"),
                (waiting(lifecycle_owner="relay-environment"), "lifecycle_owner is 'relay-environment', not 'external'"),
                (waiting(lifecycle_owner=None), "lifecycle_owner is None, not 'external'"),
                (waiting(connect_origin=AP_CODE), "connect_origin is 'code', not {'kind': 'anonymous'}"),
                (waiting(connect_origin=None), "connect_origin is None, not {'kind': 'anonymous'}"),
                (waiting({"account": "root"}), "metadata.account is 'root', not 'c4'"),
                (waiting({"account": None}), "metadata.account is None, not 'c4'"),
                (waiting({"scope": "panes"}), "metadata.scope is 'panes', not 'account'"),
                (waiting({"sockets": ["", "/tmp/other"]}), "metadata.sockets is '<non-scalar>', not ['']"),
                (waiting({"sockets": ["/tmp/other"]}), "metadata.sockets is '<non-scalar>', not ['']"),
                (waiting({"sockets": []}), "metadata.sockets is '<non-scalar>', not ['']"),
                (waiting({"sockets": "default"}), "metadata.sockets is 'default', not ['']"),
                *((without(waiting(), field), f"{field} is missing")
                  for field in ("revoked", "owner_id", "connect_origin", "metadata.account", "metadata.scope",
                                "metadata.sockets")),
                (waiting(metadata=None), "metadata.account is missing; metadata.scope is missing; "
                                         "metadata.sockets is missing")):
            with self.subTest(why):
                self.assertEqual(self.refused(FakeApprovals(hosts=[h])), no + why)
        self.assertEqual(self.refused(FakeApprovals(hosts=[beside(host())])), no + "the hub lists no host with this ID")

    def test_the_request_has_to_wait_still(self):
        no = "approve-host: refused, nothing sent: expires_at is "
        late = ", not a time at least 60 s from now"
        soon = in_seconds(30)
        for h, why in ((without(waiting(), "expires_at"), "missing"),
                       (waiting(expires_at=None), "None" + late),
                       (waiting(expires_at="2026-12-31T09:00:00.000Z"), "'2026-12-31T09:00:00.000Z'" + late),
                       (waiting(expires_at=soon), f"'{soon}'{late}"),
                       (waiting(expires_at="2999-01-01T00:00:00"), "'2999-01-01T00:00:00'" + late),  # no zone
                       (waiting(expires_at="tomorrow"), "'tomorrow'" + late),
                       (waiting(expires_at=32472144000000), "32472144000000" + late),
                       (waiting(expires_at={"at": "x"}), "'<non-scalar>'" + late)):
            with self.subTest(why):
                f = FakeApprovals(hosts=[h])
                self.assertEqual(self.refused(f), no + why)
                rc, out, _ = run_main(self.ARGV, f)
                self.assertEqual((rc, json.loads(out)["sent"], f.posts()), (2, False, []))
        end = "2027-01-01T09:00:00.000Z"
        for left in (0, 1, 59.5):  # a minute less than the hub gives it, for a clock that runs behind the hub's
            self.assertIn(late, self.refused(FakeApprovals(hosts=[waiting(expires_at=end)]), now=rac.iso_epoch(end) - left))
        self.assertTrue(self.approve(FakeApprovals(hosts=[waiting(expires_at=end)]), now=rac.iso_epoch(end) - 60)["approved"])

    def test_another_row_without_the_hubs_form_refuses_before_and_is_unknown_after(self):
        def other():
            return beside(host(id=OTHER_HOST, name="dev-worker-9"))
        rows = [(field, without(other(), field)) for field in ("revoked", "owner_id", "expires_at", "connect_origin")]
        rows += [(field, {**other(), field: value}) for field, value in (
            ("access_state", "waiting"), ("revoked", None), ("revoked", 0), ("lifecycle_owner", None), ("lifecycle_owner", "x"),
            ("lifecycle_owner", ["external"]), ("owner_id", 5), ("owner_id", "x"), ("expires_at", "x"), ("expires_at", 5),
            ("connect_origin", None), ("connect_origin", {}), ("connect_origin", "anonymous"), ("metadata", None), ("metadata", []))]
        why = f"the row of host {OTHER_HOST} lacks the hub's form of "
        rows = [(why + field, row) for field, row in rows]
        rows += [("lacks the hub's host shape", without(other(), field)) for field in ("lifecycle_owner", "metadata", "name")]
        for words, row in rows:
            with self.subTest(words, row=row):
                self.assertRegex(self.refused(FakeApprovals(hosts=[waiting(), row])), words + r"( \(.*\))?$")
                f = FakeApprovals(hosts=[waiting(), other()], then=lambda hosts, row=row: hosts.__setitem__(1, row))
                rc, out, err = run_main(self.ARGV, f)  # never an exception, and never a 2: it was sent
                out = json.loads(out)
                self.assertEqual((rc, out["sent"], out["approved"], len(f.posts())), (6, True, None, 1))
                self.assertIn(words, out["readBackError"])
                self.assertIn("state UNKNOWN", err)

    def test_a_field_that_is_not_there_is_a_mismatch_and_no_exception(self):
        """list_hosts_raw refuses such a row before these functions see it, and they do not count on that."""
        want = {"name": AP_NAME, "lifecycle_owner": "external", "metadata.account": AP_ACCOUNT}
        for field, missing in (("metadata", "metadata.account"), ("lifecycle_owner", "lifecycle_owner"), ("name", "name")):
            row = without(waiting(), field)
            view = rac.approval_view(row)
            self.assertEqual(rac.approval_mismatch(row, want), [f"{missing} is missing"])
            self.assertIsNone(view["meta"]["account"] if field == "metadata" else view[field])
        for field in ("id", "name", "access_state", "lifecycle_owner", "metadata"):
            rows = [waiting(), without(beside(host(id=OTHER_HOST)), field)]
            with self.subTest(field), mock.patch.object(rac, "list_hosts_raw", return_value=rows):
                f = FakeApprovals()
                self.assertRegex(self.refused(f), f"lacks the hub's form of {field}$")
                self.assertEqual(f.calls, [], "nothing was sent")
        for field in ("name", "access_state", "revoked", "owner_id", "lifecycle_owner", "revision"):
            null = {**beside(host()), field: None}
            self.assertNotEqual(rac._standing(without(beside(host()), field)), rac._standing(null), field)

    def test_a_request_filed_anew_after_the_read_is_not_approved(self):
        """The hub approves the revision that was read. The connector filed again before the POST came: the hub answers 409, and the
        new request waits, whatever its revision is. Nothing is sent for it."""
        for revision, more in ((2, []), (3, ["revision is 3, not 2"])):  # filed anew at once, or after it had expired
            f = FakeApprovals(status=409, body={"error": "Host changed; review its current access state"}, then=lambda hosts,
                              revision=revision: hosts[0].update(waiting({"version": "0.31.4"}), revision=revision))
            rc, out, err = run_main(self.ARGV, f)
            out = json.loads(out)
            self.assertEqual((rc, out["status"], out["approved"], f.posts()), (6, 409, False, [(AP_PATH, {"revision": 1})]))
            self.assertEqual(out["notAsWanted"], ["the hub refused the approval", "access_state is 'pending', not 'approved'",
                                                  "revoked is True, not False", *more])
            self.assertEqual((out["after"]["revision"], "Do not send it again" in err), (revision, True))

    def test_two_rows_or_a_malformed_list_refuse(self):
        lists = [[waiting(), waiting()], [waiting(), waiting(name="dev-worker-6")], [waiting(), None],
                 [waiting(), {"id": OTHER_HOST}]]
        lists += [[without(waiting(), f)] for f in ("name", "access_state", "revision", "lifecycle_owner", "metadata")]
        for hosts in lists:
            self.assertIn("lacks the hub's host shape", self.refused(FakeApprovals(hosts=hosts)))
        f = FakeApprovals()
        f.api = lambda *a: (502, None)
        self.assertIn("HTTP 502", self.refused(f))

    def test_a_refusal_by_the_hub_is_never_an_approval(self):
        body = {"error": "Host changed; review its current access state", "detail": "SECRET-DETAIL"}
        for commits, seen in ((False, ["the hub refused the approval", "access_state is 'pending', not 'approved'",
                                       "revoked is True, not False", "revision is 1, not 2"]),
                              (True, ["the hub refused the approval"])):  # another one approved it meanwhile
            f = FakeApprovals(status=409, body=body, commits=commits)
            out = self.approve(f)
            self.assertEqual((out["approved"], out["notAsWanted"], len(f.posts())), (False, seen, 1))
            self.assertEqual(out["body"], {"error": body["error"]})

    def test_without_an_answer_the_read_back_decides_and_nothing_is_sent_again(self):
        for lost in ({"raises": True}, {"status": 502}):
            for commits in (True, False):
                f = FakeApprovals(commits=commits, **lost)
                out = self.approve(f)
                self.assertIs(out["approved"], commits)
                self.assertEqual([c[0] for c in f.calls], ["GET", "POST", "GET"])
                self.assertEqual(out["after"]["access_state"], "approved" if commits else "pending")
        self.assertEqual(self.approve(FakeApprovals(raises=True))["error"], "TimeoutError: timed out")

    def test_an_answer_of_200_is_not_enough(self):
        for over in ({"access_state": "pending"}, {"access_state": "blocked"}, {"revoked": True}, {"revision": 3},
                     {"revision": 1}, {"name": "dev-worker-6"}, {"owner_id": AP_PERSON}, {"connect_origin": AP_CODE},
                     {"lifecycle_owner": "relay-environment"},
                     *({"metadata": waiting(m)["metadata"]} for m in ({"account": "root"}, {"scope": "panes"},
                                                                      {"sockets": ["", "/tmp/other"]}))):
            out = self.approve(FakeApprovals(then=lambda rows, over=over: rows[0].update(over)))
            self.assertEqual((out["status"], out["approved"], len(out["notAsWanted"])), (200, False, 1), over)
        out = self.approve(FakeApprovals(then=lambda rows: rows.pop(0)))
        self.assertEqual((out["approved"], out["after"]), (False, None))

    def test_a_failed_read_back_is_unknown(self):
        for rb in ((502, None), (200, [None]), (200, {"not": "a list"}), (200, [waiting(), waiting()])):
            f = FakeApprovals(read_back=rb)
            out = self.approve(f)
            self.assertIsNone(out["approved"], rb)
            self.assertIn("readBackError", out)
            self.assertEqual(len(f.posts()), 1)

    def test_what_a_running_connector_writes_is_no_surprise(self):
        def run(rows):
            rows[0].update(last_seen="2026-12-31T10:00:01.000Z", online=True, health={"sessions": 0})
            rows[0]["metadata"].update(version="0.31.4", tmuxServers={"": {"serverPid": 1}})
            rows[1].update(last_seen="2026-12-31T10:00:01.000Z", online=False, health={"sessions": 2},
                           metadata={"version": "0.31.4"})
            rows[2].update(revision=rows[2]["revision"] + 1, authority_expires_at="2026-12-31T10:15:00.000Z")
        out = self.approve(FakeApprovals(then=run))
        self.assertEqual((out["approved"], out["otherHostsUnchanged"]), (True, True))
        self.assertEqual((out["after"]["online"], out["after"]["meta"]["version"]), (True, "0.31.4"))

    def test_another_host_that_changed_is_reported(self):
        for over in ({"access_state": "blocked"}, {"revoked": True}, {"name": "x"}, {"owner_id": AP_PERSON},
                     {"revision": 5}):
            out = self.approve(FakeApprovals(then=lambda rows, over=over: rows[1].update(over)))
            self.assertEqual((out["approved"], out["otherHostsUnchanged"]), (True, False), over)
            self.assertEqual(out["otherHosts"]["changed"], {OTHER_HOST: list(over)})
        out = self.approve(FakeApprovals(then=lambda rows: rows.pop(1)))
        self.assertEqual((out["otherHosts"]["missing"], out["otherHostsUnchanged"]), ([OTHER_HOST], False))
        out = self.approve(FakeApprovals(then=lambda rows: rows.append(beside(host()))))
        self.assertEqual((out["otherHosts"]["added"], out["otherHostsUnchanged"]), ([HOST], False))

    def test_main_exit_codes_and_what_it_prints(self):
        for label, f, code, words in (
                ("the good way", FakeApprovals(), 0, ""),
                ("no answer, approved", FakeApprovals(raises=True), 0, ""),
                ("no answer, still pending", FakeApprovals(raises=True, commits=False), 6, "access_state is 'pending'"),
                ("a 409", FakeApprovals(status=409), 6, "the hub refused the approval"),
                ("a 409, approved by another", FakeApprovals(status=409, commits=True), 6, "the hub refused the approval"),
                ("a 200, still pending", FakeApprovals(commits=False), 6, "access_state is 'pending'"),
                ("no read-back", FakeApprovals(read_back=(502, None)), 6, "state UNKNOWN"),
                ("another host changed", FakeApprovals(then=lambda rows: rows.pop(1)), 6, "other hosts changed"),
                ("refused", FakeApprovals(hosts=[waiting(connect_origin=AP_CODE)]), 2, "refused, nothing sent")):
            with self.subTest(label):
                rc, out, err = run_main(self.ARGV, f)
                self.assertEqual((rc, words in err, len(f.posts())), (code, True, 0 if code == 2 else 1))
                shown = json.loads(out)
                self.assertEqual((shown["sent"], shown["before"]["id"]), (code != 2, AP_HOST))
                self.assertEqual("Do not send it again" in err, code == 6 and label != "another host changed")
                for s in ("HASH-VALUE", "SECRET-MINTER"):
                    self.assertNotIn(s, out + err)

    def test_a_logout_without_an_answer_hides_nothing(self):
        for label, f, code, words, sent in (
                ("nothing answers after the approval", FakeApprovals(breaks=3), 6, "state UNKNOWN", 1),
                ("only the logout breaks", FakeApprovals(breaks=4), 4, "", 1),
                ("a refusal", FakeApprovals(hosts=[waiting(revision=2)], breaks=2), 2, "refused, nothing sent", 0)):
            with self.subTest(label):
                rc, out, err = run_main(self.ARGV, f, logout=rac.logout)  # the real one
                self.assertEqual((rc, words in err, len(f.posts())), (code, True, sent))
                self.assertIn("logout failed: TimeoutError: timed out\n", err)
                self.assertEqual(json.loads(out)["sent"], bool(sent))
                self.assertEqual(f.calls[-1][:2], ("POST", "/api/auth/logout"))

    def named(self, said, words, step="c.api("):
        """SAID is how the tool names an exception: WORDS, or for a type alone the type and the line of the tool that has STEP."""
        if ":" in words:
            return self.assertEqual(said, words)
        place = re.fullmatch(rf"{words} \(relay-admin-call\.py:([0-9]+)\)", said)
        self.assertIsNotNone(place, said)
        self.assertIn(step, _MOD_PATH.read_text(encoding="utf-8").splitlines()[int(place[1]) - 1])

    def test_only_a_network_failure_is_printed_with_its_words(self):
        """Of any other exception the type and the place."""
        for failure, words in (
                (lambda: ValueError("OTHER-WORDS"), "ValueError"),
                (lambda: rac.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
                 "URLError: <urlopen error [Errno 104] Connection reset by peer>")):
            rc, out, err = run_main(self.ARGV, FakeApprovals(raises=failure()), logout=mock.Mock(side_effect=failure()))
            self.assertEqual((rc, json.loads(out)["approved"]), (4, True))
            self.named(json.loads(out)["error"], words)
            self.named(re.search(r"relay-admin-call: logout failed: (.*)\n", err)[1], words, "logout(c)")
        self.assertEqual(rac._failure(ValueError("OTHER-WORDS")), "ValueError", "one that was never raised has no place")

    def test_every_report_of_a_change_names_a_failure_the_same_way(self):
        """The change was made and its answer is lost, or the read after it fails. The report names the exception, and keeps what
        was there before. A lost answer has no status, and the read after it still decides; without that read nothing is said."""
        def broken(hub, e, at):
            """HUB, which raises E instead of the answer to the change (`sent`), or at every read after it (`read`)."""
            api, sent = hub.api, []

            def call(method, path, payload=None):
                if sent and at == "read":
                    raise e
                answer = api(method, path, payload)
                if method != "GET":
                    sent.append(path)
                    if at == "sent":
                        raise e
                return answer
            hub.api = call
            return hub
        operations = {  # the hub, the call, and what the read decides when the answer is lost
            "revoke-agent-key": (lambda: FakeClient([key()]),
                                 lambda c: rac.revoke_key(c, KEY_ID, NAME, None, now=NOW), "revoked", True),
            "retire-holder-observation": (FakeHolderHub, lambda c: rac.retire_observation(
                c, CONN, HOLDER, JOURNAL, OBS_AT, "operator session", OP), "retired", False),  # it needs the answer too
            "revoke-launch-profile": (FakeProfiles, lambda c: rac.revoke_profile(c, PROFILE, 2, "canary-pi-codex"),
                                      "revoked", True),
            "revoke-router-binding": (FakeRouter, lambda c: rac.revoke_binding(
                c, BINDING, "dw1 canary codex", "canary-pi-codex", 3, CONN, OP), "accepted", True),
            "delete-host": (FakeFleet, lambda c: rac.delete_host(c, HOST, HOST_NAME, 4, SEEN_LONG_AGO, now=NOW),
                            "deleted", True),
            "remove-cluster-agent": (FakeClusterHub, lambda c: rac.remove_cluster_agent(
                c, RM_WORKER, RM_NAME, RM_INST, RM_DECISION, now=RM_NOW), "removed", True),
            "approve-host": (FakeApprovals, self.approve, "approved", True)}
        failures = ((lambda: ValueError("OTHER-WORDS"), "ValueError"),
                    (lambda: http.client.BadStatusLine("OTHER-WORDS"), "BadStatusLine"),
                    (lambda: http.client.IncompleteRead(b"abc", 5),
                     "IncompleteRead: IncompleteRead(3 bytes read, 5 more expected)"),
                    (lambda: TimeoutError("timed out"), "TimeoutError: timed out"),
                    (lambda: rac.Fail("GET /api/x: HTTP 502"), "Fail: GET /api/x: HTTP 502"),
                    (lambda: OSError("x" * 300), "OSError: " + "x" * 191))
        for op, (hub, run, flag, decided) in operations.items():
            for failure, words in failures:
                with self.subTest(op, words=words[:30]):
                    out = run(broken(hub(), failure(), "sent"))
                    answer = out.get("delete", out)
                    self.named(answer["error"], words)
                    self.assertEqual((answer["status"], bool(out["before"]), out[flag]), (None, True, decided))
                    out = run(broken(hub(), failure(), "read"))
                    self.named(out["readBackError"], words)
                    self.assertIn(out.get("delete", out)["status"], (200, 202))
                    self.assertEqual((bool(out["before"]), out[flag]), (True, None))

    def test_main_names_the_operation_and_the_exception(self):
        """It ends with 1, whether the logout closed the session or not. A lost answer to enrollment-token has a hint."""
        hint = "; the answer is lost, so a token may have been issued: a new call takes a new operation id"
        for argv, more in ((["me"], ""), (["enrollment-token", INST], hint)):
            for failure, words in ((lambda: ValueError("OTHER-WORDS"), "ValueError"),
                                   (lambda: TimeoutError("timed out"), "TimeoutError: timed out")):
                for closed in (True, False):
                    with self.subTest(argv[0], words=words, closed=closed):
                        c = mock.Mock()
                        c.api.side_effect = failure()
                        rc, out, err = run_main(argv, c, logout=lambda _: ("the logout's line", closed))
                        self.assertEqual((rc, out, c.api.call_count), (1, "", 1))
                        said = re.fullmatch(rf"relay-admin-call: {argv[0]}: (.*){re.escape(more)}\n"
                                            r"relay-admin-call: the logout's line\n", err)
                        self.assertIsNotNone(said, err)
                        self.named(said[1], words)
        c = mock.Mock()
        c.api.side_effect = rac.Fail("the tool's own words")  # the client raises none today: the hint does not depend on that
        self.assertEqual(run_main(["enrollment-token", INST], c), (2, "", f"relay-admin-call: the tool's own words{hint}\n"
                                                                          "relay-admin-call: ok\n"))
        c = mock.Mock()
        c.api.return_value = 409, {"error": "x"}  # the answer is there, and main's own Fail says what it was
        rc, out, err = run_main(["enrollment-token", INST], c)
        self.assertEqual((rc, out, "HTTP 409, no fresh token" in err, "the answer is lost" in err), (2, "", True, False))
        c = mock.Mock()
        c.api.return_value = 200, object()  # the answer is there, and json cannot write it: the tool's line, not json's
        rc, out, err = run_main(["enrollment-token", INST], c)
        self.assertEqual((rc, out, "the answer is lost" in err), (1, "", False))
        self.named(re.search(r"enrollment-token: (.*)\n", err)[1], "TypeError", "print(json.dumps(")

    @staticmethod
    def other_uses(source):
        """The lines that use what an `except ... as NAME` caught for anything but `_failure(NAME)` and the parts below."""
        parts = {"Fail": {"rc", "report"}, "urllib.error.HTTPError": {"code", "headers", "read"}}
        found = []
        for handler in ast.walk(ast.parse(source)):
            if not isinstance(handler, ast.ExceptHandler) or not handler.name:
                continue
            own, nodes = parts.get(ast.unparse(handler.type), set()), list(ast.walk(handler))
            fine = {id(n.value) for n in nodes if isinstance(n, ast.Attribute) and n.attr in own}
            for n in nodes:
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.args:
                    read = n.func.id == "getattr" and isinstance(n.args[1], ast.Constant) and n.args[1].value in own
                    if n.func.id == "_failure" or read:
                        fine.add(id(n.args[0]))
            found += [source.splitlines()[n.lineno - 1].strip() for n in nodes
                      if isinstance(n, ast.Name) and n.id == handler.name and id(n) not in fine]
        return found

    def test_no_other_place_names_an_exception(self):
        """`_failure` is the one way. Only main prints a Fail as it is, whose words are this tool's own."""
        self.assertEqual(self.other_uses(_MOD_PATH.read_text(encoding="utf-8")),
                         ['print(f"relay-admin-call: {e}{lost}", file=sys.stderr)'])
        for use in ('print(f"{exc}")', "print(str(exc))", 'print(f"{exc!r}")', "print(type(exc).__name__)", "print(exc.args)",
                    "print(exc.code)", "print(getattr(exc, 'reason'))", "again = exc"):
            self.assertEqual(self.other_uses(f"try:\n    pass\nexcept Exception as exc:\n    {use}\n"), [use])

    def test_arguments(self):
        def ends(argv):
            return Arguments().run_main("--username", "u@x", *argv)[0]
        for i in range(2, len(self.ARGV), 2):  # every pin and the decision are required
            self.assertEqual(ends(self.ARGV[:i] + self.ARGV[i + 2:]), 2, self.ARGV[i])
        for old, new in ((AP_HOST, "5b5b5b5b"), (AP_HOST, AP_HOST.upper()), ("1", "0"), ("1", "-1"), (AP_ACCOUNT, " "),
                         ("default", "all"), ("default", ""), (AP_DECISION, "2026-12-20-fleet-cleanup")):
            self.assertEqual(ends([new if a == old else a for a in self.ARGV]), 2, new)


if __name__ == "__main__":
    unittest.main()
