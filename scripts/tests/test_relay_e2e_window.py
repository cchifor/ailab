"""Tests for the e2e validation window (scripts/relay-e2e-window.py, scripts/relay-e2e-call.py) and its reaper
(kubernetes/apps/apps/relay/operator-reaper/e2e-reaper.yaml): the close order and its never-stop-early contract
against fakes, the call script's parsing, and the reaper manifest's safety properties."""
import importlib.util
import json
import os
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REAPER = ROOT / "kubernetes" / "apps" / "apps" / "relay" / "operator-reaper"
ADMIN_SUBJECT = "https://id.chifor.me/realms/relay|5690197d-9bee-48aa-8ca3-a6c8e526bca1"
TESTER_SUBJECT = "https://id.chifor.me/realms/relay|a5ec54fd-e714-4ebb-a239-719534e11775"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakeLease:
    """The Lease as close sees it: a holder, an expiry, and whether this process still owns it."""

    def __init__(self, holder, exp):
        self.holder, self.exp, self.taken, self.released, self.lose_after = holder, exp, None, [], None
        self.checks = 0

    def current(self):
        return self.holder, self.exp, ({} if self.holder else None)

    def take(self, me, end, adopt_window=False):
        self.taken = (me, end, adopt_window)
        self.holder, self.exp = me, end
        return True

    def mine(self, me):
        self.checks += 1
        if self.lose_after is not None and self.checks > self.lose_after:
            return False
        return self.holder == me and time.time() < self.exp

    def release(self, me):
        self.released.append(me)


AGENT = {"workerId": "11111111-1111-4111-8111-111111111111", "name": "pw-validate-1",
         "installationId": "bb258def-09c2-43fd-a206-55f01b21577c", "removed": False}


class Close(unittest.TestCase):
    def setUp(self):
        self.w = load("relay_e2e_window", ROOT / "scripts" / "relay-e2e-window.py")
        w, ev = self.w, []
        self.events = ev
        self.lease = FakeLease(f"window-abc-{int(time.time() + 2000)}", time.time() + 1000)
        w.lease_tools = lambda: (None, None)
        w.Lease = lambda *_: self.lease
        w.TEARDOWN_WAIT_S = 0
        self.undone = [[dict(AGENT)], []]
        w.undone_agents = lambda: (ev.append(("undone",)), self.undone.pop(0) if len(self.undone) > 1
                                   else self.undone[0])[1]
        w.revoke = lambda s: (ev.append(("revoke", s)), w.REVOKED)[1]
        w.role_of = lambda s: ""
        w.grant = lambda s, n, r: ev.append(("grant", s, r))
        w.admin_creds = lambda: {"username": w.ADMIN_EMAIL, "password": "x"}
        w.call = lambda *a, **k: (ev.append(("call",) + a[2:5]), (0, {"op": a[2]}))[1]
        w.end_sso = lambda uid: ev.append(("sso", uid))
        w.emit = lambda obj: None
        w.admin_edited_slots = lambda: []

    def order(self):
        return [e[0] if e[0] != "revoke" else ("revoke-admin" if e[1] == ADMIN_SUBJECT else "revoke-tester")
                for e in self.events]

    def test_tester_first_agents_by_id_admin_last(self):
        self.assertEqual(self.w.close_window(), 0)
        me, end, adopt = self.lease.taken
        self.assertTrue(me.startswith("close-") and adopt)  # its own holder, taken over from the window
        self.assertEqual(self.order(), ["revoke-tester", "undone", "grant", "call", "undone", "revoke-admin",
                                        "sso", "sso"])
        self.assertIn(("call", "revoke-agent", "ailab-k8s-3", AGENT["workerId"]), self.events)
        self.assertEqual(self.lease.released, [me])

    def slot_state(self, slots):
        state = {"op": "slot-state", "perSlot": True, "slots": slots}
        ev = self.events

        def call(*a, **k):
            ev.append(("call",) + a[2:6])
            return (0, state) if a[2] == "slot-state" else (0, {"op": a[2]})
        self.w.call = call

    def test_close_resets_the_slots_the_admin_widened_after_the_agents_and_before_the_admin(self):
        w, ev = self.w, self.events
        k4 = "cc741145-f21b-4254-bda5-a901a23fff55"
        w.admin_edited_slots = lambda: [
            {"installationId": k4, "slot": "relay-cc741145-s01", "stillTheAdmins": True},
            {"installationId": k4, "slot": "relay-cc741145-s02", "stillTheAdmins": True},
            {"installationId": k4, "slot": "relay-cc741145-s03", "stillTheAdmins": True},
            {"installationId": "not-a-pinned-installation", "slot": "relay-00000000-s01", "stillTheAdmins": True}]
        self.slot_state([
            {"slot": "relay-cc741145-s01", "mode": "internet", "hosts": [], "search": True},
            {"slot": "relay-cc741145-s02", "mode": "listed", "hosts": ["hnrss.org"], "search": False},
            {"slot": "relay-cc741145-s03", "mode": "relay", "hosts": [], "search": False},
            {"slot": "relay-cc741145-s04", "mode": "internet", "hosts": [], "search": True}])  # not the admin's
        self.assertEqual(w.close_window(), 0)
        calls = [e[1:] for e in ev if e[0] == "call"]
        self.assertEqual(calls[1:], [("slot-state", "ailab-k8s-4"),
                                     ("slot-access", "ailab-k8s-4", "1", "relay-only"),
                                     ("slot-access", "ailab-k8s-4", "2", "relay-only")])
        first_slot = next(i for i, e in enumerate(ev) if e[0] == "call" and e[1] == "slot-state")
        self.assertLess(max(i for i, e in enumerate(ev) if e[0] == "undone"), first_slot)
        self.assertLess(first_slot, next(i for i, e in enumerate(ev) if e == ("revoke", ADMIN_SUBJECT)))

    def test_a_slot_someone_else_changed_since_is_left_alone(self):
        self.w.admin_edited_slots = lambda: [
            {"installationId": "cc741145-f21b-4254-bda5-a901a23fff55", "slot": "relay-cc741145-s01",
             "stillTheAdmins": False}]
        self.slot_state([{"slot": "relay-cc741145-s01", "mode": "internet", "hosts": [], "search": True}])
        self.assertEqual(self.w.close_window(), 1)  # left widened: the exit code says so
        self.assertEqual([e for e in self.events if e[0] == "call" and e[1] == "slot-access"], [])
        self.assertIn(("revoke", ADMIN_SUBJECT), self.events)  # and the rest of close still ran

    def test_an_unknown_search_state_is_not_widened(self):
        self.w.admin_edited_slots = lambda: [
            {"installationId": "cc741145-f21b-4254-bda5-a901a23fff55", "slot": "relay-cc741145-s01",
             "stillTheAdmins": True}]
        self.slot_state([{"slot": "relay-cc741145-s01", "mode": "relay", "hosts": [], "search": None}])
        self.assertEqual(self.w.close_window(), 0)
        self.assertEqual([e for e in self.events if e[0] == "call" and e[1] == "slot-access"], [])

    def test_no_slot_edit_means_no_slot_call(self):
        self.w.close_window()
        self.assertEqual([e for e in self.events if e[0] == "call" and e[1].startswith("slot")], [])

    def test_close_never_holds_past_the_windows_hard_end(self):
        hard_end = int(time.time() + 300)
        self.lease.holder = f"window-abc-{hard_end}"
        self.w.close_window()
        self.assertLessEqual(self.lease.taken[1], hard_end)

    def test_after_the_hard_end_close_waits_for_the_reaper(self):
        self.lease.holder = f"window-abc-{int(time.time() + 30)}"
        self.assertEqual(self.w.close_window(), 7)
        self.assertEqual(self.events, [])

    def test_another_close_or_the_reaper_holding_it_refuses_before_anything(self):
        for h in (f"close-xyz-{int(time.time() + 900)}", "reaper-pod"):
            self.lease.holder = h
            self.assertEqual(self.w.close_window(), 7)
        self.assertEqual(self.events, [])

    def test_a_lost_lease_stops_every_later_grant_and_revoke(self):
        self.lease.lose_after = 1  # owned for the tester revoke only
        self.assertEqual(self.w.close_window(), 7)
        self.assertEqual(self.order(), ["revoke-tester", "sso", "sso"][:1])
        self.assertNotIn("grant", self.order())

    def test_admin_is_revoked_even_when_agent_removal_fails(self):
        def boom(*_a, **_k):
            raise SystemExit("relay unreachable")
        self.w.call = boom
        self.undone = [[dict(AGENT)]]
        self.assertEqual(self.w.close_window(), 1)
        self.assertEqual(self.order()[-3:], ["revoke-admin", "sso", "sso"])

    def test_a_queued_removal_is_only_waited_for(self):
        self.undone = [[dict(AGENT, removed=True)], []]
        self.assertEqual(self.w.close_window(), 0)
        self.assertNotIn("call", self.order())
        self.assertNotIn("grant", self.order())

    def test_unconfirmed_revoke_is_rc_3(self):
        self.w.revoke = lambda s: "1 memberships, 0 sessions" if s == ADMIN_SUBJECT else self.w.REVOKED
        self.assertEqual(self.w.close_window(), 3)

    def test_an_agent_on_an_unpinned_installation_is_never_touched(self):
        self.undone = [[dict(AGENT, installationId="elsewhere")]]
        self.assertEqual(self.w.close_window(), 1)
        self.assertFalse([e for e in self.events if e[0] == "call"])
        self.assertEqual(self.order()[-3:], ["revoke-admin", "sso", "sso"])


class CallScript(unittest.TestCase):
    def setUp(self):
        self.c = load("relay_e2e_call", ROOT / "scripts" / "relay-e2e-call.py")

    def test_items_and_lookups(self):
        jobs = {"items": [{"jobId": "a", "state": "running"}, "junk", {"jobId": "b"}]}
        self.assertEqual(self.c.find_job(jobs, "a")["state"], "running")
        self.assertIsNone(self.c.find_job({"jobs": [{"jobId": "a"}]}, "a"))  # only {"items": [...]} is read
        self.assertIsNone(self.c.find_job(None, "a"))

    def test_revoke_agent_refuses_an_answer_for_another_agent(self):
        class C:
            def api(self, method, path, payload=None):
                return 200, {"workerId": "other"}
        rc, out = self.c.revoke_agent(C(), "11111111-1111-4111-8111-111111111111",
                                      "22222222-2222-4222-8222-222222222222")
        self.assertEqual(rc, 1)

    def test_both_scripts_pin_the_same_installation(self):
        w = load("relay_e2e_window_pins", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual(self.c.INSTALLATIONS, w.INSTALLATIONS)
        self.assertEqual(self.c.EXPECTED_NAME, w.ADMIN_NAME)
        self.assertEqual(self.c.AGENT_NAME, w.AGENT_NAME)
        # The default --cluster must be pinned (argparse would refuse it otherwise, but only at run time).
        self.assertIn(w.DEFAULT_CLUSTER, w.INSTALLATIONS)

    def test_add_agent_refuses_a_job_for_another_installation(self):
        class C:
            def api(self, method, path, payload=None):
                return 202, {"jobId": "11111111-1111-4111-8111-111111111111", "installationId": "other",
                             "name": "pw-validate-1", "state": "queued"}
        rc, out = self.c.add_agent(C(), "bb258def-09c2-43fd-a206-55f01b21577c",
                                   "22222222-2222-4222-8222-222222222222", 0)
        self.assertEqual(rc, 1)
        self.assertIn("error", out)

    def test_slot_presets_are_the_validations_three_and_the_default(self):
        w = load("relay_e2e_window_presets", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual(set(self.c.SLOT_PRESETS), set(w.SLOT_PRESETS))
        self.assertEqual(self.c.SLOT_PRESETS["relay-only"], {"mode": "relay", "hosts": [], "search": False})
        self.assertEqual(self.c.SLOT_PRESETS["web-full"], {"mode": "internet", "hosts": [], "search": True})
        self.assertEqual(self.c.SLOT_PRESETS["web-listed"]["hosts"], ["*.wikipedia.org", "hnrss.org"])
        self.assertFalse(self.c.SLOT_PRESETS["web-listed"]["search"])

    def test_slot_names_are_agent_slots_only(self):
        inst = "cc741145-f21b-4254-bda5-a901a23fff55"
        self.assertEqual(self.c.slot_name(inst, 1), "relay-cc741145-s01")
        self.assertEqual(self.c.slot_name(inst, 4), "relay-cc741145-s04")
        for bad in (0, 5):  # s00 is the canary slot
            with self.assertRaises(ValueError):
                self.c.slot_name(inst, bad)

    def test_slotted_add_agent_names_the_slot_and_its_agent(self):
        sent = []

        class C:
            def api(self, method, path, payload=None):
                sent.append((method, path, payload))
                return 202, {"jobId": "11111111-1111-4111-8111-111111111111", "name": payload["name"],
                             "installationId": "cc741145-f21b-4254-bda5-a901a23fff55", "state": "running",
                             "slot": None, "requestedSlot": payload.get("slot")}
        rc, out = self.c.add_agent(C(), "cc741145-f21b-4254-bda5-a901a23fff55",
                                   "22222222-2222-4222-8222-222222222222", 0, slot=2)
        self.assertEqual(rc, 0, out)
        self.assertEqual(sent[0][2]["name"], "pw-web-s02")
        self.assertEqual(sent[0][2]["slot"], "relay-cc741145-s02")

    def test_slotted_add_agent_refuses_a_job_that_does_not_name_the_slot(self):
        class C:  # a hub that ignored the slot (renderer 5) answers without requestedSlot
            def api(self, method, path, payload=None):
                return 202, {"jobId": "11111111-1111-4111-8111-111111111111", "name": payload["name"],
                             "installationId": "bb258def-09c2-43fd-a206-55f01b21577c", "state": "queued"}
        rc, out = self.c.add_agent(C(), "bb258def-09c2-43fd-a206-55f01b21577c",
                                   "22222222-2222-4222-8222-222222222222", 0, slot=1)
        self.assertEqual(rc, 1)
        self.assertIn("error", out)

    def test_a_refused_egress_edit_reports_the_search_edit_took_effect(self):
        class C:
            def api(self, method, path, payload=None):
                return (200, {}) if path.endswith("/search") else (503, {"code": "unavailable"})
        rc, out = self.c.slot_access(C(), "cc741145-f21b-4254-bda5-a901a23fff55", 1, "web-full",
                                     "22222222-2222-4222-8222-222222222222")
        self.assertEqual(rc, 1)
        self.assertTrue(out["searchApplied"])

    def test_slot_access_puts_search_then_egress_with_derived_operation_ids(self):
        sent = []

        class C:
            def api(self, method, path, payload=None):
                sent.append((method, path, payload))
                return 200, {}
        op = "22222222-2222-4222-8222-222222222222"
        rc, out = self.c.slot_access(C(), "cc741145-f21b-4254-bda5-a901a23fff55", 2, "web-listed", op)
        self.assertEqual(rc, 0, out)
        (m2, p2, b2), (m1, p1, b1) = sent  # search first: its operation log records every slot touched
        self.assertEqual((m1, p1), ("PUT", "/api/clusters/cc741145-f21b-4254-bda5-a901a23fff55/slots/relay-cc741145-s02/egress"))
        self.assertEqual((b1["mode"], b1["hosts"]), ("listed", ["*.wikipedia.org", "hnrss.org"]))
        self.assertEqual((m2, p2, b2["enabled"]),
                         ("PUT", "/api/clusters/cc741145-f21b-4254-bda5-a901a23fff55/slots/relay-cc741145-s02/search", False))
        self.assertEqual(len({op, b1["operationId"], b2["operationId"]}), 3)

    def test_slot_access_stops_when_the_search_edit_is_refused(self):
        sent = []

        class C:
            def api(self, method, path, payload=None):
                sent.append(path)
                return 409, {"code": "conflict"}
        rc, out = self.c.slot_access(C(), "cc741145-f21b-4254-bda5-a901a23fff55", 1, "web-full",
                                     "22222222-2222-4222-8222-222222222222")
        self.assertEqual(rc, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("error", out)


class InWindow(unittest.TestCase):
    def setUp(self):
        self.w = load("relay_e2e_window_inwin", ROOT / "scripts" / "relay-e2e-window.py")
        self.calls = []
        self.w.lease_tools = lambda: (None, None)
        self.w.admin_creds = lambda: {"username": "a", "password": "x"}
        self.w.call = lambda *a, **k: (self.calls.append(a[2:]), (0, {"op": a[2]}))[1]
        self.w.emit = lambda obj: None

    def with_holder(self, holder, exp):
        self.w.Lease = lambda *_: FakeLease(holder, exp)

    def test_a_call_runs_only_inside_an_open_window(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(f"window-abc-{end}", time.time() + 600)
        self.assertEqual(self.w.in_window_call("slot-state", "ailab-k8s-4"), 0)
        self.assertEqual(self.calls, [("slot-state", "ailab-k8s-4")])

    def test_each_slot_edit_gets_a_fresh_operation_id_but_add_replays(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(f"window-abc-{end}", time.time() + 600)
        for argv in (["w", "slot", "ailab-k8s-4", "1", "relay-only"], ["w", "slot", "ailab-k8s-4", "1", "relay-only"],
                     ["w", "add", "ailab-k8s-4", "--slot", "1"], ["w", "add", "ailab-k8s-4", "--slot", "1"]):
            self.assertEqual(self.w.main(argv), 0)
        ops = [c[c.index("--operation-id") + 1] for c in self.calls]
        self.assertNotEqual(ops[0], ops[1])  # the same preset twice is two edits, never a replay
        self.assertEqual(ops[2], ops[3])  # the same Add agent twice is one agent

    def test_no_window_past_its_deadline_or_a_close_refuses(self):
        for holder, exp in (("", 0), (f"window-abc-{int(time.time() + 60)}", time.time() + 600),
                            (f"close-abc-{int(time.time() + 900)}", time.time() + 600), ("reaper-pod", time.time() + 60)):
            self.with_holder(holder, exp)
            self.assertEqual(self.w.in_window_call("slot-state", "ailab-k8s-4"), 7)
        self.assertEqual(self.calls, [])


K4 = "cc741145-f21b-4254-bda5-a901a23fff55"
OP = "22222222-2222-4222-8222-222222222222"
H = {k: c * 64 for k, c in (("rel", "a"), ("inp", "b"), ("out", "c"), ("pool", "d"))}


def preview(version="v0.22.1", blocking=(), pool=H["pool"], installation=K4):
    def side(v, d):
        return {"releaseDigest": d, "rendererVersion": "7", "maxLifetimeSeconds": 604800,
                "roles": {r: {"version": v, "commit": "0" * 40} for r in ("agent", "runtime", "proxy", "canary")},
                "images": {r: f"registry/{r}@sha256:{'e' * 64}" for r in ("agent", "runtime", "proxy", "canary")}}
    return {"installationId": installation, "definitionRevision": 4, "kind": "policy",
            "from": side("v0.21.0", "f" * 64), "to": side(version, H["rel"]),
            "network": {"changed": False, "from": {}, "to": {}}, "inputDigest": H["inp"],
            "outputDigest": H["out"], "poolDigest": pool, "minClusterTool": "0.22.1", "runningAgents": [],
            "appliedDefinitionRevision": 3, "verifiedDefinitionRevision": 3, "warnings": [],
            "blocking": [dict(code=c, message=f"{c} message") for c in blocking]}


class Revise(unittest.TestCase):
    def setUp(self):
        self.c = load("relay_e2e_call_revise", ROOT / "scripts" / "relay-e2e-call.py")
        self.sent = []

    def client(self, pv, post=(200, None)):
        sent = self.sent

        class C:
            def api(self, method, path, payload=None):
                sent.append((method, path, payload))
                if method == "GET":
                    return 200, pv
                return post[0], post[1] if post[1] is not None else {
                    "installationId": K4, "state": "approved", "definitionRevision": 4, "replayed": False}
        return C()

    def test_preview_prints_the_safe_fields_and_writes_nothing(self):
        rc, out = self.c.revise_preview(self.client(preview()), K4, "current", None)
        self.assertEqual(rc, 0)
        p = out["preview"]
        self.assertEqual((p["definitionRevision"], p["kind"], p["minClusterTool"]), (4, "policy", "0.22.1"))
        self.assertEqual(p["to"]["versions"]["runtime"], "v0.22.1")
        self.assertEqual((p["inputDigest"], p["outputDigest"], p["poolDigest"]), (H["inp"], H["out"], H["pool"]))
        self.assertEqual([m for m, *_ in self.sent], ["GET"])
        self.assertEqual(self.sent[0][1], f"/api/clusters/{K4}/revision?release=current")

    def test_preview_passes_the_lifetime(self):
        self.c.revise_preview(self.client(preview()), K4, "keep", 3600)
        self.assertEqual(self.sent[0][1], f"/api/clusters/{K4}/revision?release=keep&maxLifetimeSeconds=3600")

    def test_blocking_refusal_sends_no_post(self):
        rc, out = self.c.revise(self.client(preview(blocking=("agents_running",))), K4, OP, "current", "0.22.1", None)
        self.assertEqual(rc, 1)
        self.assertIn("blocking", out["error"])
        self.assertEqual([m for m, *_ in self.sent], ["GET"])

    def test_wrong_target_version_sends_no_post(self):
        rc, out = self.c.revise(self.client(preview(version="v0.22.0")), K4, OP, "current", "0.22.1", None)
        self.assertEqual(rc, 1)
        self.assertIn("v0.22.1", out["error"])
        self.assertEqual([m for m, *_ in self.sent], ["GET"])

    def test_a_preview_of_another_installation_sends_no_post(self):
        rc, _ = self.c.revise(self.client(preview(installation="other")), K4, OP, "current", "0.22.1", None)
        self.assertEqual(rc, 1)
        self.assertEqual([m for m, *_ in self.sent], ["GET"])

    def test_post_body_is_exactly_the_previews_target_and_digests(self):
        rc, out = self.c.revise(self.client(preview()), K4, OP, "current", "0.22.1", None)
        self.assertEqual(rc, 0, out)
        method, path, body = self.sent[1]
        self.assertEqual((method, path), ("POST", f"/api/clusters/{K4}/revision"))
        self.assertEqual(body, {"operationId": OP, "release": "current", "releaseDigest": H["rel"],
                                "inputDigest": H["inp"], "outputDigest": H["out"], "poolDigest": H["pool"]})
        self.assertEqual(out["approved"]["state"], "approved")

    def test_a_null_pool_digest_and_a_lifetime_are_sent_as_previewed(self):
        rc, _ = self.c.revise(self.client(preview(pool=None)), K4, OP, "keep", "0.22.1", 3600)
        self.assertEqual(rc, 0)
        self.assertIsNone(self.sent[1][2]["poolDigest"])
        self.assertEqual((self.sent[1][2]["release"], self.sent[1][2]["maxLifetimeSeconds"]), ("keep", 3600))

    def test_a_refused_post_is_rc_1_with_only_the_error_code_and_message(self):
        rc, out = self.c.revise(self.client(preview(), post=(409, {"code": "digest_mismatch", "extra": "x"})), K4, OP,
                                "current", "0.22.1", None)
        self.assertEqual((rc, out["reviseStatus"]), (1, 409))
        self.assertEqual(out["error"], {"code": "digest_mismatch", "message": None, "error": None})

    def test_a_malformed_blocking_field_refuses(self):
        for bad in ("agents_running", ["agents_running"], None):
            pv = preview()
            pv["blocking"] = bad
            self.sent.clear()
            rc, _ = self.c.revise(self.client(pv), K4, OP, "current", "0.22.1", None)
            self.assertEqual(rc, 1, bad)
            self.assertEqual([m for m, *_ in self.sent], ["GET"])

    def test_an_unknown_kind_refuses(self):
        pv = preview()
        pv["kind"] = "surprise"
        rc, _ = self.c.revise(self.client(pv), K4, OP, "current", "0.22.1", None)
        self.assertEqual((rc, len(self.sent)), (1, 1))

    def test_applied_sends_no_lifetime_either_way(self):
        rc, _ = self.c.revise(self.client(preview()), K4, OP, "applied", "0.22.1", 3600)
        self.assertEqual(rc, 0)
        self.assertNotIn("maxLifetimeSeconds", self.sent[0][1])
        self.assertNotIn("maxLifetimeSeconds", self.sent[1][2])


class ReviseInWindow(InWindow):
    def test_revise_runs_only_inside_an_open_window(self):
        self.with_holder("", 0)
        self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1"]), 7)
        self.assertEqual(self.calls, [])

    def test_revise_previews_then_approves_with_a_fresh_operation_id(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(f"window-abc-{end}", time.time() + 600)
        for _ in range(2):
            self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["revise-preview", "revise"] * 2)
        ids = [c[c.index("--operation-id") + 1] for c in self.calls if c[0] == "revise"]
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(self.calls[1][self.calls[1].index("--expect-version") + 1], "0.22.1")

    def test_preview_only_never_approves_and_a_failed_preview_stops(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(f"window-abc-{end}", time.time() + 600)
        self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1",
                                      "--preview-only"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["revise-preview"])
        self.calls.clear()
        self.w.call = lambda *a, **k: (self.calls.append(a[2:]), (1, {"op": a[2]}))[1]
        self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1"]), 1)
        self.assertEqual([c[0] for c in self.calls], ["revise-preview"])


W1 = "33333333-3333-4333-8333-333333333333"
W2 = "44444444-4444-4444-8444-444444444444"


class B2Client:
    """A mocked Relay: routes maps (method, path-prefix) to a list of answers, the last one repeating."""

    def __init__(self, routes):
        self.routes, self.sent = routes, []

    def api(self, method, path, payload=None):
        self.sent.append((method, path, payload))
        for (m, prefix), answers in self.routes.items():
            if m == method and path.startswith(prefix):
                return answers.pop(0) if len(answers) > 1 else answers[0]
        raise AssertionError(f"unrouted {method} {path}")


class B2Restore(unittest.TestCase):
    def setUp(self):
        self.c = load("relay_e2e_call_b2", ROOT / "scripts" / "relay-e2e-call.py")
        self.clock = [0.0]
        self.slept = []

        def sleep(sec):
            self.slept.append(sec)
            self.clock[0] += sec
        # the module's own time shim, never the shared time module
        fake = mock.Mock(wraps=time)
        fake.sleep, fake.monotonic = sleep, lambda: self.clock[0]
        p = mock.patch.object(self.c, "time", fake)
        p.start()
        self.addCleanup(p.stop)

    def test_saved_work_prints_safe_fields_only(self):
        page = {"items": [{"workerId": W1, "name": "pw-web-s01", "running": False, "currentEnvironmentId": "e",
                           "repository": {"workerId": W1, "name": "x", "sizeBytes": 10, "pushCount": 2,
                                          "lastPushAt": 5, "expiresAt": 9, "cloneUrl": "https://secret"},
                           "sessions": [{"environmentId": "e", "state": "ended", "endedAt": 7, "expiresAt": 9,
                                         "lastCapturedAt": 6, "downloadUrl": "https://secret",
                                         "archives": [{"id": W2, "reason": "final", "capturedAt": 6,
                                                       "storedBytes": 3, "streamBytes": 4, "partial": False,
                                                       "token": "t"}]}]}], "next": None, "archives": {"x": 1}}
        cl = B2Client({("GET", "/api/clusters/environments/" + K4): [(200, page)]})
        rc, out = self.c.saved_work(cl, K4)
        self.assertEqual(rc, 0)
        self.assertEqual(cl.sent[0][1], f"/api/clusters/environments/{K4}/saved-work?limit=200")
        self.assertNotIn("secret", json.dumps(out))
        self.assertNotIn('"t"', json.dumps(out))
        src = out["sources"][0]
        self.assertEqual((src["workerId"], src["name"], src["running"]), (W1, "pw-web-s01", False))
        self.assertEqual(src["repository"], {"sizeBytes": 10, "pushCount": 2, "lastPushAt": 5, "expiresAt": 9})
        sess = src["sessions"][0]
        self.assertEqual((sess["state"], sess["endedAt"]), ("ended", 7))
        self.assertEqual(sess["archives"][0], {"id": W2, "reason": "final", "capturedAt": 6, "storedBytes": 3,
                                               "streamBytes": 4, "partial": False})

    def test_saved_work_follows_the_cursor_and_reports_a_refusal(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [{"workerId": W1, "name": "a"}], "next": W1}),
                                          (200, {"items": [{"workerId": W2, "name": "b"}], "next": None})]})
        rc, out = self.c.saved_work(cl, K4)
        self.assertEqual((rc, len(out["sources"]), cl.sent[1][1].endswith(f"&after={W1}")), (0, 2, True))
        rc, out = self.c.saved_work(B2Client({("GET", "/api"): [(403, {"code": "forbidden", "x": "y"})]}), K4)
        self.assertEqual((rc, out["status"]), (1, 403))
        self.assertEqual(out["error"], {"code": "forbidden", "message": None, "error": None})

    def agent(self, state, lease=None):
        return {"workerId": W1, "name": "pw-web-s01", "state": state, "leaseExpiresAt": lease,
                "slot": "s", "grantId": "g", "busKeyPrefix": "SECRETPREFIX"}

    def test_stop_posts_the_stop_route_only_and_polls_to_ended(self):
        cl = B2Client({("GET", f"/api/clusters/{K4}/agents"):
                       [(200, {"items": [self.agent("running")]}), (200, {"items": [self.agent("stopping", 1)]}),
                        (200, {"items": [self.agent("terminated", 1)]})],
                       ("POST", f"/api/clusters/agents/{W1}/stop"): [(200, self.agent("stopping", 1))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 60)
        self.assertEqual(rc, 0, out)
        posts = [x for x in cl.sent if x[0] == "POST"]
        self.assertEqual(posts, [("POST", f"/api/clusters/agents/{W1}/stop", {"operationId": OP})])
        self.assertTrue(out["ended"])
        self.assertEqual((out["agent"]["state"], out["agent"]["leaseLive"]), ("terminated", False))
        self.assertNotIn("SECRETPREFIX", json.dumps(out))
        self.assertFalse(any("revoke" in x[1] or "remove" in x[1] for x in cl.sent))

    def test_stop_delisted_is_unconfirmed_not_ended(self):
        future = int(time.time() * 1000) + 600_000
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]}), (200, {"items": []})],
                       ("POST", "/api"): [(200, self.agent("stopping", future))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 25)
        self.assertEqual((rc, out["ended"], out["delisted"], out["listStatus"]), (1, False, True, 200))
        self.assertEqual(out["agent"]["state"], "stopping")
        self.assertTrue(out["agent"]["stale"])
        self.assertNotIn("leaseLive", out["agent"])
        self.assertNotIn("leaseExpiresAt", out["agent"])
        self.assertGreater(len([x for x in cl.sent if x[0] == "GET"]), 2)  # it kept polling

    def test_stop_absent_then_back_terminated_is_ended(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]}), (200, {"items": []}),
                                          (200, {"items": [self.agent("terminated", 1)]})],
                       ("POST", "/api"): [(200, self.agent("stopping", 1))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 60)
        self.assertEqual((rc, out["ended"], "delisted" in out), (0, True, False))

    def test_stop_terminal_answer_arriving_after_the_deadline_is_a_timeout(self):
        clock = self.clock
        gets = []

        class Slow(B2Client):
            def api(inner, method, path, payload=None):
                r = B2Client.api(inner, method, path, payload)
                if method == "GET":
                    gets.append(1)
                    if len(gets) == 2:
                        clock[0] += 100  # the poll GET itself takes past the deadline
                return r
        cl = Slow({("GET", "/api"): [(200, {"items": [self.agent("running")]}),
                                     (200, {"items": [self.agent("terminated", 1)]})],
                   ("POST", "/api"): [(200, self.agent("stopping", 1))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 30)
        self.assertEqual((rc, out["ended"]), (1, False))
        self.assertEqual(out["agent"]["state"], "stopping")

    def test_stop_poll_never_overruns_the_budget(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]}), (503, {})],
                       ("POST", "/api"): [(200, self.agent("stopping", 1))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 3)  # shorter than POLL_S
        self.assertEqual((rc, out["ended"]), (1, False))
        self.assertEqual(self.slept, [3])
        self.assertEqual(len([x for x in cl.sent if x[0] == "GET"]), 1)  # no GET after the deadline

    def test_stop_state_seen_after_the_deadline_is_a_timeout(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]}),
                                          (200, {"items": [self.agent("terminated", 1)]})],
                       ("POST", "/api"): [(200, self.agent("stopping", 1))]})
        self.c.time.sleep = lambda s: self.clock.__setitem__(0, self.clock[0] + 100)  # the sleep overruns
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 5)
        self.assertEqual((rc, out["ended"]), (1, False))

    def test_saved_work_malformed_cursor_is_truncated_not_complete(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [{"workerId": W1, "name": "a"}], "next": "garbage"})]})
        rc, out = self.c.saved_work(cl, K4)
        self.assertEqual((rc, out["truncated"], len(cl.sent)), (1, True, 1))
        self.assertIn("cursor", out["error"])

    def test_saved_work_page_cap_is_truncated(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [], "next": W1})]})
        rc, out = self.c.saved_work(cl, K4)
        self.assertEqual((rc, out["truncated"], len(cl.sent)), (0, True, self.c.SAVED_PAGES))

    def test_stop_of_an_unlisted_agent_sends_nothing(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": []})]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 0)
        self.assertEqual((rc, [m for m, *_ in cl.sent]), (1, ["GET"]))
        self.assertIn("nothing sent", out["error"])

    def test_stop_not_ended_in_time_is_rc_1_and_a_refused_stop_has_only_the_code(self):
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]})],
                       ("POST", "/api"): [(200, self.agent("stopping", int(time.time() * 1000) + 60_000))]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 0)
        self.assertEqual((rc, out["ended"], out["agent"]["leaseLive"]), (1, False, True))
        cl = B2Client({("GET", "/api"): [(200, {"items": [self.agent("running")]})],
                       ("POST", "/api"): [(409, {"code": "operation_conflict", "stack": "s"})]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 0)
        self.assertEqual((rc, out["status"], out["error"]["code"]), (1, 409, "operation_conflict"))
        self.assertNotIn("stack", json.dumps(out))

    def test_add_agent_without_restore_has_no_restore_field_and_keeps_its_error_shape(self):
        job = {"jobId": W2, "installationId": K4, "name": "pw-web-s01", "state": "running", "requestedSlot":
               self.c.slot_name(K4, 1)}
        cl = B2Client({("POST", "/api"): [(202, job)]})
        rc, out = self.c.add_agent(cl, K4, OP, 0, 1)
        self.assertEqual(rc, 0)
        self.assertNotIn("restoreFrom", cl.sent[0][2])
        self.assertNotIn("restoreFrom", out)
        rc, out = self.c.add_agent(B2Client({("POST", "/api"): [(409, {"code": "x", "y": 1})]}), K4, OP, 0, 1)
        self.assertEqual(out, {"op": "add-agent", "status": 409, "error": {"code": "x", "y": 1}})

    def test_add_agent_restore_from_sends_restore_from(self):
        job = {"jobId": W2, "installationId": K4, "name": "pw-web-s02", "state": "running", "requestedSlot":
               self.c.slot_name(K4, 2)}
        cl = B2Client({("POST", "/api"): [(202, job)]})
        rc, out = self.c.add_agent(cl, K4, OP, 0, 2, W1)
        self.assertEqual(rc, 0)
        self.assertEqual(cl.sent[0][2], {"operationId": OP, "name": "pw-web-s02", "channelId": self.c.CHANNEL,
                                         "slot": self.c.slot_name(K4, 2), "restoreFrom": {"workerId": W1}})
        self.assertEqual(out["restoreFrom"], W1)

    def test_every_restore_refusal_is_a_failure_code_without_retry(self):
        for st, code in ((409, "restore_source_running"), (409, "restore_source_starting"),
                         (409, "restore_nothing_saved"), (404, "restore_source_not_found")):
            cl = B2Client({("POST", "/api"): [(st, {"code": code, "message": "m", "extra": "e"})]})
            rc, out = self.c.add_agent(cl, K4, OP, 60, 1, W1)
            self.assertEqual((rc, out["failureCode"], out["knownRefusal"], out["status"]), (1, code, True, st))
            self.assertEqual(len(cl.sent), 1)
            self.assertNotIn("extra", json.dumps(out))

    def test_the_cli_allowlist(self):
        import io
        from contextlib import redirect_stderr
        for argv in (["saved-work", "other"], ["stop-agent", "ailab-k8s-4", "not-a-uuid", "--operation-id", OP],
                     ["add-agent", "ailab-k8s-4", "--operation-id", OP, "--restore-from", "x"],
                     ["stop-agent", "ailab-k8s-4", W1, "--operation-id", "bad"]):
            with mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *argv]), \
                    self.assertRaises(SystemExit) as e, redirect_stderr(io.StringIO()):
                self.c.main()
            self.assertEqual(e.exception.code, 2, argv)


class B2InWindow(InWindow):
    def open_window(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(f"window-abc-{end}", time.time() + 600)

    def test_stop_saved_work_and_restore_run_only_in_a_window(self):
        self.with_holder("", 0)
        for argv in (["w", "stop", "ailab-k8s-4", W1], ["w", "saved-work", "ailab-k8s-4"],
                     ["w", "add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1]):
            self.assertEqual(self.w.main(argv), 7)
        self.assertEqual(self.calls, [])

    def test_stop_and_saved_work_calls(self):
        self.open_window()
        self.assertEqual(self.w.main(["w", "stop", "ailab-k8s-4", W1]), 0)
        self.assertEqual(self.w.main(["w", "stop", "ailab-k8s-4", W1, "--wait-s", "30"]), 0)
        self.assertEqual(self.w.main(["w", "saved-work", "ailab-k8s-4"]), 0)
        a, b, c = self.calls
        self.assertEqual(a[:3], ("stop-agent", "ailab-k8s-4", W1))
        self.assertEqual(a[a.index("--wait-s") + 1], "300")
        self.assertEqual(a[a.index("--operation-id") + 1], b[b.index("--operation-id") + 1])  # a retry replays
        self.assertEqual(c, ("saved-work", "ailab-k8s-4"))

    def test_stop_refuses_a_non_uuid_worker(self):
        self.open_window()
        with self.assertRaises(SystemExit):
            self.w.main(["w", "stop", "ailab-k8s-4", "not-a-uuid"])
        self.assertEqual(self.calls, [])

    def test_add_restore_from_has_its_own_stable_operation_id(self):
        self.open_window()
        for argv in (["w", "add", "ailab-k8s-4", "--slot", "1"],
                     ["w", "add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1],
                     ["w", "add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1]):
            self.assertEqual(self.w.main(argv), 0)
        ids = [c[c.index("--operation-id") + 1] for c in self.calls]
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(ids[1], ids[2])
        self.assertNotIn("--restore-from", self.calls[0])
        self.assertEqual(self.calls[1][self.calls[1].index("--restore-from") + 1], W1)
        with self.assertRaises(SystemExit):
            self.w.main(["w", "add", "ailab-k8s-4", "--slot", "1", "--restore-from", "nope"])


class Reaper(unittest.TestCase):
    def setUp(self):
        self.docs = [d for d in yaml.safe_load_all((REAPER / "e2e-reaper.yaml").read_text()) if d]
        self.cron = [d for d in self.docs if d["kind"] == "CronJob"][0]
        self.pod = self.cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    def kind(self, k):
        return [d for d in self.docs if d["kind"] == k]

    def test_role_reaches_only_its_own_lease(self):
        rules = self.kind("Role")[0]["rules"]
        self.assertTrue(all(r["resources"] == ["leases"] for r in rules))
        self.assertEqual([r for r in rules if "resourceNames" in r][0]["resourceNames"], ["relay-e2e-window"])
        self.assertEqual(self.pod["serviceAccountName"], "relay-e2e-reaper")

    def test_lease_containers_name_the_e2e_lease_and_only_they_get_the_token(self):
        self.assertFalse(self.pod["automountServiceAccountToken"])
        cs = {c["name"]: c for c in self.pod["initContainers"] + self.pod["containers"]}
        for n in ("lease-take", "lease-release"):
            self.assertEqual(cs[n]["env"], [{"name": "REAPER_LEASE", "value": "relay-e2e-window"}])
            self.assertIn("kube-api", [v["name"] for v in cs[n]["volumeMounts"]])
        self.assertNotIn("kube-api", [v["name"] for v in cs["reap"]["volumeMounts"]])
        self.assertIn("ops.relay_e2e_reap(:fence)", cs["reap"]["command"][-1])
        for c in cs.values():
            self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")

    def test_network_policy_admits_only_the_e2e_reaper(self):
        np = self.kind("NetworkPolicy")[0]
        self.assertEqual([f["podSelector"]["matchLabels"]["app"] for f in np["spec"]["ingress"][0]["from"]],
                         ["relay-e2e-reaper"])
        self.assertEqual(self.pod["securityContext"]["runAsNonRoot"], True)

    def test_setup_sql_pins_exactly_the_two_accounts(self):
        w = load("relay_e2e_window_sql", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual((w.ADMIN_SUBJECT, w.TESTER_SUBJECT), (ADMIN_SUBJECT, TESTER_SUBJECT))
        sql = (REAPER / "setup.sql").read_text()
        fn = sql[sql.index("CREATE OR REPLACE FUNCTION ops.relay_e2e_reap"):]
        for s in (ADMIN_SUBJECT, TESTER_SUBJECT):
            self.assertEqual(fn.count(f"'{s}'"), 2)
        self.assertIn("fence - 30", fn)
        self.assertIn("REVOKE ALL ON FUNCTION ops.relay_e2e_reap(bigint) FROM PUBLIC", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION ops.relay_e2e_reap(bigint) TO relay_operator_reaper", sql)

    def test_lease_script_accepts_only_known_lease_names(self):
        os.environ["REAPER_GO_FILE"] = os.path.join(tempfile.mkdtemp(), "go")
        try:
            os.environ["REAPER_LEASE"] = "relay-e2e-window"
            self.assertEqual(load("lease_e2e", REAPER / "lease.py").NAME, "relay-e2e-window")
            os.environ["REAPER_LEASE"] = "kube-scheduler"
            with self.assertRaises(SystemExit):
                load("lease_bad", REAPER / "lease.py")
        finally:
            os.environ.pop("REAPER_LEASE", None)


if __name__ == "__main__":
    unittest.main()
