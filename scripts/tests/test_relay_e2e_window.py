"""Tests for the e2e validation window (scripts/relay-e2e-window.py, scripts/relay-e2e-call.py) and its reaper
(kubernetes/apps/apps/relay/operator-reaper/e2e-reaper.yaml): the close order and its never-stop-early contract
against fakes, the call script's parsing, and the reaper manifest's safety properties."""
import argparse
import gzip
import hashlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import signal
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REAPER = ROOT / "kubernetes" / "apps" / "apps" / "relay" / "operator-reaper"
# The window's private state directory (its workstation lock AND state.json, which never split) is relocated for every
# test here to a throwaway directory, never a real ~/.relay-e2e-window; TwoAWindow gives each test its own.
TEST_STATE_DIR = Path(tempfile.mkdtemp(prefix="relay-e2e-state-"))
# This workstation's id there (the holders bound_holder and close_holder write carry its first 8 hex); TwoAWindow seeds
# its own directories the same way, and a second workstation gets WS_B.
WS_A, WS_B = "abcdefab01234567", "1234567801234567"
(TEST_STATE_DIR / "workstation-id").write_text(WS_A + "\n")
ADMIN_SUBJECT = "https://id.chifor.me/realms/relay|5690197d-9bee-48aa-8ca3-a6c8e526bca1"
TESTER_SUBJECT = "https://id.chifor.me/realms/relay|a5ec54fd-e714-4ebb-a239-719534e11775"
# Relay's own credential format (provenance-identity.ts:61-68: 43 base64url characters), split by underscores into
# runs of 12, 15 and 14: it fits the recovery session id's format.
RELAY_CRED = "Ab3dEf6hIj9K_mN0pQr3sT6vW9xY_z2bC5eF8hJ1kM4"
assert len(RELAY_CRED) == 43 and [len(r) for r in RELAY_CRED.split("_")] == [12, 15, 14]


def load(name, path, raw=False):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    if hasattr(m, "STATE_DIR") and not raw:
        m.STATE_DIR = TEST_STATE_DIR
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
        return True


AGENT = {"workerId": "11111111-1111-4111-8111-111111111111", "name": "pw-validate-1",
         "installationId": "bb258def-09c2-43fd-a206-55f01b21577c", "removed": False}


class Close(unittest.TestCase):
    def setUp(self):
        self.w = load("relay_e2e_window", ROOT / "scripts" / "relay-e2e-window.py")
        w, ev = self.w, []
        self.events = ev
        self.lease = FakeLease(bound_holder(time.time() + 2000, "bb258def"), time.time() + 1000)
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
        w.admin_manual_pins = lambda: []
        w.enumerate_sessions = lambda names: {"owned": [], "problems": []}
        w.held_session_slots = lambda names: set()
        if not getattr(self, "real_docker_ps", False):
            w.call_containers = lambda: []  # docker: no call container runs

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
        self.lease.holder = bound_holder(hard_end)
        self.w.close_window()
        self.assertLessEqual(self.lease.taken[1], hard_end)

    def test_after_the_hard_end_close_waits_for_the_reaper(self):
        self.lease.holder = bound_holder(time.time() + 30)
        self.assertEqual(self.w.close_window(), 7)
        self.assertEqual(self.events, [])

    def test_another_close_or_the_reaper_holding_it_refuses_before_anything(self):
        for h in (close_holder(time.time() + 900), "reaper-pod"):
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

    def test_close_lists_the_manual_pins_still_held_and_never_releases_one(self):
        held = [{"pinId": "77777777-7777-4777-8777-777777777777", "archiveId": "6666abcd-6666-4666-8666-6666666666ef",
                 "workerId": AGENT["workerId"], "installationId": AGENT["installationId"]}]
        reports = []
        self.w.admin_manual_pins = lambda: held
        self.w.emit = reports.append
        self.assertEqual(self.w.close_window(), 1)  # a pin the window leaves behind is exit 1 at least (#13)
        self.assertEqual(reports[-1]["manualPinsHeld"], held)
        self.assertFalse([e for e in self.events if e[0] == "call" and e[1] == "unpin"])
        self.assertEqual(self.order(), ["revoke-tester", "undone", "grant", "call", "undone", "revoke-admin",
                                        "sso", "sso"])  # the same close: one listing more, nothing else

    def test_a_failed_pin_listing_does_not_stop_the_revokes(self):
        def boom():
            raise SystemExit("psql failed")
        reports = []
        self.w.admin_manual_pins = boom
        self.w.emit = reports.append
        self.assertEqual(self.w.close_window(), 1)  # a listing that failed is exit 1 at least (#13)
        self.assertIsNone(reports[-1]["manualPinsHeld"])
        self.assertIn(("revoke", ADMIN_SUBJECT), self.events)

    def hold_lock_elsewhere(self):
        """Another relay-e2e-window process (a second copy of the module, its own lock handle) holds the workstation
        lock until the returned event is set."""
        other = load("relay_e2e_window_holder", ROOT / "scripts" / "relay-e2e-window.py")
        held, release = threading.Event(), threading.Event()

        def hold():
            with other.workstation_lock():
                held.set()
                release.wait(20)
        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(held.wait(10))
        self.addCleanup(t.join, 20)
        self.addCleanup(release.set)
        return release

    def test_close_waits_for_a_running_command_before_it_takes_the_lease(self):
        self.w.LOCK_POLL_S = 0.01
        release = self.hold_lock_elsewhere()
        rcs = []
        t = threading.Thread(target=lambda: rcs.append(self.w.close_window()))
        with redirect_stderr(io.StringIO()) as err:
            t.start()
            time.sleep(0.3)
            self.assertEqual((self.events, self.lease.taken, rcs), ([], None, []))  # blocked: nothing done yet
            release.set()
            t.join(20)
        self.assertEqual(rcs, [0])
        self.assertTrue(self.lease.taken[0].startswith("close-"))
        self.assertIn("waiting up to", err.getvalue())

    def test_close_gives_up_when_the_lock_stays_held(self):
        self.w.LOCK_POLL_S, self.w.LOCK_WAIT_S = 0.01, 0.2
        self.hold_lock_elsewhere()
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.w.close_window(), 7)
        self.assertEqual((self.events, self.lease.taken), ([], None))
        self.assertIn("holds the workstation lock", err.getvalue())

    def test_the_lock_is_reentrant_in_its_thread_and_released_after(self):
        w = self.w
        with w.workstation_lock():
            with w.workstation_lock():
                self.assertEqual(w._LOCK["depth"], 2)
            other = load("relay_e2e_window_probe", ROOT / "scripts" / "relay-e2e-window.py")
            with self.assertRaises(other.LockBusy):
                with other.workstation_lock():
                    pass
        self.assertEqual(w._LOCK, {"owner": None, "depth": 0})
        with other.workstation_lock():  # free again
            pass
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(w.state_dir() / w.LOCK_FILE).st_mode), 0o600)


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


def owned(worker, **kw):
    """worker_rows' row for an agent relay-e2e-admin added on ailab-k8s-4 (any window's)."""
    return dict({"workerId": worker, "installationId": "cc741145-f21b-4254-bda5-a901a23fff55", "removed": False,
                 "createdByAdmin": True, "otherStartJobs": False, "undone": True, "adminUsers": 1}, **kw)


def bound_holder(end, inst8="cc741145"):
    """A holder `open` writes: the window bound to the installation whose id starts with inst8."""
    return f"window-{inst8}-abcdefabcdef-{int(end)}"  # workstation tag abcdefab: WS_A's


def close_holder(end, ws8="abcdefab"):
    """A holder `close` writes, from the workstation whose id starts with ws8."""
    return f"close-{ws8}cdef-{int(end)}"


class InWindow(unittest.TestCase):
    def setUp(self):
        self.w = load("relay_e2e_window_inwin", ROOT / "scripts" / "relay-e2e-window.py")
        self.calls = []
        self.w.lease_tools = lambda: (None, None)
        self.w.admin_creds = lambda: {"username": "a", "password": "x"}
        self.w.call = lambda *a, **k: (self.calls.append(a[2:]), (0, {"op": a[2]}))[1]
        self.w.emit = lambda obj: None
        self.w.worker_rows = lambda worker: [owned(worker)]
        self.w.session_link = lambda worker, inst: None
        self.w.call_containers = lambda: []  # docker: no call container runs

    def with_holder(self, holder, exp):
        self.w.Lease = lambda *_: FakeLease(holder, exp)

    def bound(self):
        self.with_holder(bound_holder(time.time() + 600 + self.w.CLEANUP_S), time.time() + 600)

    def test_a_call_runs_only_inside_an_open_window(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(bound_holder(end), time.time() + 600)
        self.assertEqual(self.w.in_window_call("slot-state", "ailab-k8s-4"), 0)
        self.assertEqual(self.calls, [("slot-state", "ailab-k8s-4")])

    def test_each_slot_edit_gets_a_fresh_operation_id_but_add_replays(self):
        self.bound()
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

    def test_a_refused_post_is_rc_1_with_only_a_known_code(self):
        rc, out = self.c.revise(self.client(preview(), post=(409, {"code": "digest_mismatch", "extra": "x",
                                                                   "error": "digest https://evil.example"})),
                                K4, OP, "current", "0.22.1", None)
        self.assertEqual((rc, out["reviseStatus"]), (1, 409))
        self.assertEqual(out["error"], {"code": "digest_mismatch"})  # no hub text at all
        rc, out = self.c.revise(self.client(preview(), post=(409, {"code": "not-a-hub-code", "error": "x"})), K4, OP,
                                "current", "0.22.1", None)
        self.assertEqual(out["error"], {"code": "unknown", "status": 409})

    def test_the_previews_warning_and_blocking_rows_keep_their_code_only(self):
        pv = preview(blocking=("agents_running",))
        pv["warnings"] = [{"code": "proxy_roll", "message": "see https://evil.example?token=tok3n"}]
        rc, out = self.c.revise_preview(self.client(pv), K4, "current", None)
        self.assertEqual((out["preview"]["warnings"], out["preview"]["blocking"]),
                         ([{"code": "proxy_roll"}], [{"code": "unknown"}]))
        self.assertNotIn("evil", json.dumps(out))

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

    def test_the_preview_prints_each_field_only_in_the_hubs_format(self):
        good = self.c.preview_summary(preview())
        self.assertEqual(good["to"]["images"]["agent"], f"registry/agent@sha256:{'e' * 64}")
        self.assertEqual((good["to"]["rendererVersion"], good["to"]["releaseDigest"]), ("7", H["rel"]))
        pv = preview()
        pv["minClusterTool"] = RELAY_CRED
        pv["to"]["images"]["agent"] = RELAY_CRED + "@sha256:" + "e" * 64
        pv["to"]["roles"]["proxy"]["version"] = RELAY_CRED
        pv["to"]["rendererVersion"] = RELAY_CRED
        pv["from"]["releaseDigest"] = RELAY_CRED
        pv["definitionRevision"] = RELAY_CRED
        p = self.c.preview_summary(pv)
        self.assertEqual((p["minClusterTool"], p["to"]["images"]["agent"], p["to"]["versions"]["proxy"],
                          p["to"]["rendererVersion"], p["from"]["releaseDigest"], p["definitionRevision"]),
                         (None,) * 6)
        self.assertNotIn(RELAY_CRED, json.dumps(p))
        pv = preview(pool=RELAY_CRED)  # a malformed pool digest still refuses (it is not read as "no pool")
        rc, out = self.c.revise(self.client(pv), K4, OP, "current", "0.22.1", None)
        self.assertEqual((rc, len(self.sent)), (1, 1))
        self.assertIn("pool digest is malformed", out["error"])
        self.assertNotIn(RELAY_CRED, json.dumps(out))
        self.sent.clear()
        rc, out = self.c.revise(self.client(preview(), post=(200, {"installationId": K4, "state": "approved",
                                                                   "definitionRevision": 4, "replayed": RELAY_CRED})),
                                K4, OP, "current", "0.22.1", None)
        self.assertEqual((rc, out["approved"]), (0, {"installationId": K4, "state": "approved",
                                                     "definitionRevision": 4, "replayed": None}))

    def test_slot_state_saved_work_and_me_print_only_formats_or_digests(self):
        d = "sha256:" + hashlib.sha256(RELAY_CRED.encode()).hexdigest()[:12]

        class C:
            def api(self, method, path, payload=None):
                if path.endswith("/slot-egress"):
                    return 200, {"applied": True, "perSlot": True, "definitionRevision": 3,
                                 "publicSuffixList": {"available": True, "source": RELAY_CRED},
                                 "slots": [{"slot": "relay-cc741145-s01", "mode": "listed",
                                            "hosts": ["hnrss.org", "*.wikipedia.org", RELAY_CRED],
                                            "checkPending": False, "access": RELAY_CRED},
                                           {"slot": RELAY_CRED, "mode": RELAY_CRED, "hosts": [],
                                            "checkPending": RELAY_CRED}]}
                if path.endswith("/search"):
                    return 200, {"configured": True, "slots": [{"slot": "relay-cc741145-s01", "enabled": False}]}
                if "/saved-work" in path:
                    return 200, {"items": [{"workerId": W1, "name": RELAY_CRED, "running": False,
                                            "repository": {"sizeBytes": 10, "pushCount": 1, "lastPushAt": 5,
                                                           "expiresAt": RELAY_CRED},
                                            "sessions": [{"state": "ended", "endedAt": 1, "expiresAt": None,
                                                          "lastCapturedAt": 2, "environmentId": RELAY_CRED,
                                                          "archives": [{"id": A2, "reason": "on-demand",
                                                                        "capturedAt": 3, "storedBytes": 4,
                                                                        "streamBytes": 5, "partial": False},
                                                                       {"id": RELAY_CRED, "reason": RELAY_CRED}]}]}],
                                 "next": None}
                raise AssertionError(path)
        rc, out = self.c.slot_state(C(), K4)
        self.assertEqual(rc, 0)
        s1, s2 = out["slots"]
        self.assertEqual(s1, {"slot": "relay-cc741145-s01", "mode": "listed",
                              "hosts": ["hnrss.org", "*.wikipedia.org", "malformed"], "checkPending": False,
                              "search": False})
        self.assertEqual((s2["slot"], s2["mode"], s2["checkPending"]), (None, None, None))
        self.assertNotIn(RELAY_CRED, json.dumps(out))
        rc, out = self.c.saved_work(C(), K4)
        self.assertEqual(rc, 0, out)
        (row,) = out["sources"]
        self.assertEqual((row["workerId"], row["name"], row["repository"]["expiresAt"]), (W1, d, None))
        a1, a2 = row["sessions"][0]["archives"]
        self.assertEqual(a1, {"id": A2, "reason": "on-demand", "capturedAt": 3, "storedBytes": 4, "streamBytes": 5,
                              "partial": False})
        self.assertEqual((a2["id"], a2["reason"]), (None, None))
        self.assertNotIn(RELAY_CRED, json.dumps(out))


class ReviseInWindow(InWindow):
    def test_revise_runs_only_inside_an_open_window(self):
        self.with_holder("", 0)
        self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1"]), 7)
        self.assertEqual(self.calls, [])

    def test_revise_previews_then_approves_with_a_fresh_operation_id(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(bound_holder(end), time.time() + 600)
        for _ in range(2):
            self.assertEqual(self.w.main(["w", "revise", "ailab-k8s-4", "--expect-version", "0.22.1"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["revise-preview", "revise"] * 2)
        ids = [c[c.index("--operation-id") + 1] for c in self.calls if c[0] == "revise"]
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(self.calls[1][self.calls[1].index("--expect-version") + 1], "0.22.1")

    def test_preview_only_never_approves_and_a_failed_preview_stops(self):
        end = int(time.time() + 600 + self.w.CLEANUP_S)
        self.with_holder(bound_holder(end), time.time() + 600)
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
        rc, out = self.c.saved_work(B2Client({("GET", "/api"): [(403, {"code": "FORBIDDEN", "error": "Forbidden x"})]}),
                                    K4)
        self.assertEqual((rc, out["status"]), (1, 403))
        self.assertEqual(out["error"], {"code": "FORBIDDEN"})
        rc, out = self.c.saved_work(B2Client({("GET", "/api"): [(403, {"code": "forbidden", "x": "y"})]}), K4)
        self.assertEqual(out["error"], {"code": "unknown", "status": 403})  # not a code the v0.24.0 source sends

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

    def test_add_agent_without_restore_has_no_restore_field_and_reduces_its_error_to_a_known_code(self):
        job = {"jobId": W2, "installationId": K4, "name": "pw-web-s01", "state": "running", "requestedSlot":
               self.c.slot_name(K4, 1)}
        cl = B2Client({("POST", "/api"): [(202, job)]})
        rc, out = self.c.add_agent(cl, K4, OP, 0, 1)
        self.assertEqual(rc, 0)
        self.assertNotIn("restoreFrom", cl.sent[0][2])
        self.assertNotIn("restoreFrom", out)
        rc, out = self.c.add_agent(B2Client({("POST", "/api"): [(409, {"code": "x", "y": 1})]}), K4, OP, 0, 1)
        self.assertEqual(out, {"op": "add-agent", "sent": True, "status": 409,
                               "sentBody": {"operationId": OP, "name": "pw-web-s01", "channelId": self.c.CHANNEL,
                                            "slot": self.c.slot_name(K4, 1)},  # the complete request, as sent
                               "error": {"code": "unknown", "status": 409}})
        rc, out = self.c.add_agent(B2Client({("POST", "/api"): [(409, {"code": "slot_busy", "message": "m"})]}),
                                   K4, OP, 0, 1)
        self.assertEqual(out["error"], {"code": "slot_busy"})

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
        until = ["--until", str(int(time.time() + 60))]
        for argv in (["saved-work", "other"], ["stop-agent", "ailab-k8s-4", "not-a-uuid", "--operation-id", OP, *until],
                     ["add-agent", "ailab-k8s-4", "--operation-id", OP, "--restore-from", "x", *until],
                     ["stop-agent", "ailab-k8s-4", W1, "--operation-id", "bad", *until]):
            with mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *argv]), \
                    self.assertRaises(SystemExit) as e, redirect_stderr(io.StringIO()):
                self.c.main()
            self.assertEqual(e.exception.code, 2, argv)


class B2InWindow(InWindow):
    def open_window(self):
        self.bound()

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


A1 = "5555abcd-5555-4555-8555-5555555555ef"  # hex letters, so A1.upper() is a different (refused) id
DOWNLOAD_PATH = f"/api/clusters/agents/{W1}/archives/{A1}/download"


def sample_archive():
    """A tar stand-in (incompressible bytes, then a long compressible run) and its gzip, as the hub seals it."""
    tar = os.urandom(70_000) + b"\0" * 400_000
    return tar, gzip.compress(tar, compresslevel=1, mtime=0)


class ArchiveHub:
    """A local stand-in for the two hub routes download-archive uses (v0.23.0 agent-archives/admin.ts): the saved-work
    listing and the archive download. Plain HTTP on 127.0.0.1; the session cookie is not modelled."""

    def __init__(self, tar, gz, mode="ok", listed=True):
        self.tar, self.gz, self.mode, self.listed, self.paths = tar, gz, mode, listed, []
        self.stop = threading.Event()
        hub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def reply(self, status, body, ctype, length=None, extra=()):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body) if length is None else length))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                hub.paths.append(self.path)
                if self.path.startswith(f"/api/clusters/environments/{K4}/saved-work"):
                    archives = [{"id": A1, "reason": "periodic", "capturedAt": 1, "storedBytes": len(hub.gz),
                                 "streamBytes": len(hub.tar), "partial": 0}] if hub.listed else []
                    page = {"items": [{"workerId": W1, "name": "pw-web-s01", "running": False, "sessions": [
                        {"state": "ended", "endedAt": 2, "archives": archives}]}], "next": None}
                    return self.reply(200, json.dumps(page).encode(), "application/json")
                if self.path != DOWNLOAD_PATH:
                    return self.reply(404, b'{"code":"not_found"}', "application/json")
                if isinstance(hub.mode, int):
                    return self.reply(hub.mode, json.dumps({"code": "c", "message": "m", "stack": "SECRET"}).encode(),
                                      "application/json")
                data = hub.gz
                if hub.mode == "corrupt":  # one flipped byte inside the deflate stream: the gzip CRC catches it
                    data = data[:40] + bytes([data[40] ^ 0xFF]) + data[41:]
                length = len(hub.gz) + (1 if hub.mode == "length" else 0)
                extra = [("Content-Encoding", "br")] if hub.mode == "encoded" else []
                if hub.mode == "truncate":
                    data = data[:len(data) // 2]  # then the connection closes (HTTP/1.0), short of Content-Length
                if hub.mode == "stall":  # no headers at all for 30 s
                    if hub.stop.wait(30):
                        return
                if hub.mode == "trickle":  # the headers, then one byte every 2 s: no read ever stalls 60 s
                    self.reply(200, b"", "application/gzip", length)
                    for b in data:
                        try:
                            self.wfile.write(bytes([b]))
                            self.wfile.flush()
                        except OSError:
                            return  # the client went away
                        if hub.stop.wait(2):
                            return
                    return
                self.reply(200, data, "application/gzip", length, extra)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.stop.set()
        self.srv.shutdown()
        self.srv.server_close()


class DownloadCall(unittest.TestCase):
    """relay-e2e-call.py download-archive against a local hub: the real urllib path, the file it writes, its output."""

    def setUp(self):
        self.c = load("relay_e2e_call_dl", ROOT / "scripts" / "relay-e2e-call.py")
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.out, True)
        self.tar, self.gz = sample_archive()
        self.part = os.path.join(self.out, self.c.DOWNLOAD_PART)

    def run_hub(self, mode="ok", listed=True, tar_sha256=None, gz=None):
        hub = ArchiveHub(self.tar, self.gz if gz is None else gz, mode, listed)
        self.addCleanup(hub.close)
        client = self.c._admin_call().Client(hub.url)
        rc, out = self.c.download_archive(client, K4, A1, tar_sha256 or hashlib.sha256(self.tar).hexdigest(),
                                          time.time() + 300, out_dir=self.out)
        return hub, rc, out

    def test_a_verified_archive_is_the_served_bytes_mode_0600_and_the_output_has_no_url_or_content(self):
        self.c.DOWNLOAD_CHUNK = 4096  # many reads, and inflate steps capped well below the run of zeros
        hub, rc, out = self.run_hub()
        self.assertEqual(rc, 0, out)
        with open(self.part, "rb") as f:
            self.assertEqual(f.read(), self.gz)
        self.assertEqual(stat.S_IMODE(os.stat(self.part).st_mode), 0o600)
        self.assertEqual((out["outcome"], out["bytes"], out["tarBytes"], out["sha256"], out["workerId"]),
                         ("verified", len(self.gz), len(self.tar), hashlib.sha256(self.gz).hexdigest(), W1))
        text = json.dumps(out)
        self.assertNotIn("http", text)
        self.assertNotIn("/download", text)
        self.assertEqual([p for p in hub.paths if "/download" in p], [DOWNLOAD_PATH])

    def run_until(self, mode, until_in_s):
        """download_archive against a hub in `mode`, with --until until_in_s away; returns rc, out and the seconds
        between --until and the return."""
        self.c.DOWNLOAD_MIN_START_S = 0.1
        hub = ArchiveHub(self.tar, self.gz, mode)
        self.addCleanup(hub.close)
        socks, real = [], self.c._sock_timeout
        self.c._sock_timeout = lambda r: (socks.append(real(r)), socks[-1])[1]
        before = (signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL))
        until = time.time() + until_in_s
        rc, out = self.c.download_archive(self.c._admin_call().Client(hub.url), K4, A1,
                                          hashlib.sha256(self.tar).hexdigest(), until, out_dir=self.out)
        late = time.time() - until
        self.assertEqual((signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)), before)  # disarmed
        return rc, out, late, socks

    def test_a_trickling_transfer_stops_at_until_not_at_the_next_read(self):
        # one byte every 2 s: each recv returns long before a 60 s stall, and r.read(1 MiB) never returns, so the
        # between-reads check alone would run for weeks; the SIGALRM ends it at --until
        rc, out, late, socks = self.run_until("trickle", 5)
        self.assertEqual((rc, out["outcome"], out["sha256"]), (1, "timeout", None))
        self.assertGreater(late, -1.0)
        self.assertLess(late, 10)
        self.assertEqual(os.listdir(self.out), [])  # the part is gone
        self.assertTrue(socks and socks[0] is not None)  # the real socket's read timeout was reachable and capped

    def test_a_hub_that_never_answers_stops_at_until(self):
        rc, out, late, _ = self.run_until("stall", 3)
        self.assertEqual((rc, out["outcome"]), (1, "timeout"))
        self.assertGreater(late, -1.0)
        self.assertLess(late, 10)
        self.assertEqual(os.listdir(self.out), [])

    def test_a_verified_transfer_disarms_the_alarm_before_returning(self):
        rc, out, late, _ = self.run_until("ok", 30)
        self.assertEqual((rc, out["outcome"]), (0, "verified"))
        self.assertLess(late, 0)

    def test_a_truncated_transfer_leaves_no_file(self):
        _, rc, out = self.run_hub("truncate")
        self.assertEqual((rc, out["outcome"], out["sha256"]), (1, "truncated", None))
        self.assertLess(out["bytes"], len(self.gz))
        self.assertEqual(os.listdir(self.out), [])

    def test_a_digest_mismatch_leaves_no_file(self):
        _, rc, out = self.run_hub(tar_sha256="0" * 64)
        self.assertEqual((rc, out["outcome"], out["bytes"]), (1, "digest-mismatch", len(self.gz)))
        self.assertEqual(os.listdir(self.out), [])

    def test_corrupt_gzip_and_trailing_bytes_leave_no_file(self):
        _, rc, out = self.run_hub("corrupt")
        self.assertEqual((rc, out["outcome"]), (1, "corrupt"))
        self.assertEqual(os.listdir(self.out), [])
        _, rc, out = self.run_hub(gz=self.gz + b"more")  # listed and served at that size: still refused
        self.assertEqual((rc, out["outcome"]), (1, "trailing-data"))
        self.assertEqual(os.listdir(self.out), [])

    def test_an_unlisted_archive_is_never_requested(self):
        hub, rc, out = self.run_hub(listed=False)
        self.assertEqual((rc, out["outcome"]), (1, "not-listed"))
        self.assertFalse([p for p in hub.paths if "/download" in p])
        self.assertEqual(os.listdir(self.out), [])

    def test_a_size_or_encoding_other_than_listed_is_refused_before_any_byte_is_kept(self):
        for mode, outcome in (("length", "size-mismatch"), ("encoded", "encoded")):
            _, rc, out = self.run_hub(mode)
            self.assertEqual((rc, out["outcome"], out["bytes"]), (1, outcome, 0), mode)
            self.assertEqual(os.listdir(self.out), [])

    def test_a_refusal_keeps_only_a_known_code(self):
        for status, outcome in ((429, "busy"), (410, "refused")):
            _, rc, out = self.run_hub(status)
            self.assertEqual((rc, out["status"], out["outcome"]), (1, status, outcome))
            self.assertEqual(out["error"], {"code": "unknown", "status": status})  # "c" is no hub code; "m" is text
            self.assertNotIn("SECRET", json.dumps(out))
            self.assertEqual(os.listdir(self.out), [])

    def test_an_existing_part_is_left_alone(self):
        with open(self.part, "wb") as f:
            f.write(b"someone else's")
        hub, rc, out = self.run_hub()
        self.assertEqual((rc, out["outcome"]), (1, "exists"))
        with open(self.part, "rb") as f:
            self.assertEqual(f.read(), b"someone else's")
        self.assertFalse([p for p in hub.paths if "/download" in p])

    def test_reads_and_inflate_steps_stay_within_one_chunk(self):
        tar = b"\0" * (3 << 20) + os.urandom(200_000)  # 3 MiB of zeros inflate from a few KiB: the capped loop
        gz = gzip.compress(tar, compresslevel=1, mtime=0)
        self.c.DOWNLOAD_CHUNK = 64 << 10

        class R:
            def __init__(self):
                self.buf, self.reads = io.BytesIO(gz), []

            def read(self, n):
                self.reads.append(n)
                return self.buf.read(n)
        r, f = R(), io.BytesIO()
        outcome, got, sha, tar_bytes = self.c._transfer(r, f, len(gz), len(tar), hashlib.sha256(tar).hexdigest(),
                                                        time.monotonic() + 60)
        self.assertEqual((outcome, got, tar_bytes, f.getvalue() == gz), ("verified", len(gz), len(tar), True))
        self.assertEqual(set(r.reads), {64 << 10})
        outcome, *_ = self.c._transfer(R(), io.BytesIO(), len(gz), len(tar) - 1, hashlib.sha256(tar).hexdigest(),
                                       time.monotonic() + 60)
        self.assertEqual(outcome, "tar-too-long")  # a larger tar than the row states stops at once
        outcome, *_ = self.c._transfer(R(), io.BytesIO(), len(gz), len(tar), "0" * 64, time.monotonic() - 1)
        self.assertEqual(outcome, "timeout")

    def test_the_cli_refuses_bad_arguments_before_reading_the_password(self):
        now = int(time.time())
        until = ["--until", str(now + 300)]
        sha = ["--tar-sha256", "a" * 64]
        good = ["download-archive", "ailab-k8s-4", A1, *sha]
        cases = ((["download-archive", "ailab-k8s-4", "nope", *sha, *until], "lowercase UUIDs"),
                 (["download-archive", "ailab-k8s-4", A1.upper(), *sha, *until], "lowercase UUIDs"),
                 (["download-archive", "other", A1, *sha, *until], "invalid choice"),
                 (["download-archive", "ailab-k8s-4", A1, "--tar-sha256", "A" * 64, *until], "64 lowercase hex"),
                 (["download-archive", "ailab-k8s-4", A1, *until], "--tar-sha256"),
                 (good, "--until"),
                 (good + ["--until", str(now - 5)], "--until must be"),  # already past
                 (good + ["--until", str(now + 1800 + 120)], "--until must be"),  # beyond the 30-minute cap
                 (good + until, "not mounted"))
        self.c.OUT_DIR = os.path.join(self.out, "not-mounted")
        for argv, why in cases:
            err = io.StringIO()
            with mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *argv]), \
                    mock.patch.object(self.c.sys, "stdin", io.StringIO("pw\n")) as stdin, \
                    self.assertRaises(SystemExit) as e, redirect_stderr(err):
                self.c.main()
            self.assertEqual(e.exception.code, 2, argv)
            self.assertIn(why, err.getvalue(), argv)
            self.assertEqual(stdin.tell(), 0, argv)  # the password was never read

    def slow_listing(self, listing_s, until_in_s):
        """A listing that takes listing_s (on the module's clock); returns the hub, rc, out and the deadlines given to
        _transfer, each as seconds left at that moment."""
        hub = ArchiveHub(self.tar, self.gz)
        self.addCleanup(hub.close)
        inner = self.c._admin_call().Client(hub.url)
        off = [0.0]
        fake = mock.Mock(wraps=time)
        fake.time = lambda: time.time() + off[0]
        fake.monotonic = lambda: time.monotonic() + off[0]
        patch = mock.patch.object(self.c, "time", fake)
        patch.start()
        self.addCleanup(patch.stop)

        class Slow:
            relay, opener = inner.relay, inner.opener

            def api(self, method, path, payload=None):
                r = inner.api(method, path, payload)
                if "/saved-work" in path:
                    off[0] += listing_s
                return r
        seen, real = [], self.c._transfer
        self.c._transfer = lambda r, f, s, t, h, deadline, *rest: (seen.append(deadline - fake.monotonic()),
                                                                   real(r, f, s, t, h, deadline, *rest))[1]
        until = time.time() + until_in_s
        rc, out = self.c.download_archive(Slow(), K4, A1, hashlib.sha256(self.tar).hexdigest(), until,
                                          out_dir=self.out)
        return hub, rc, out, seen, until - fake.time()

    def test_a_slow_listing_comes_out_of_the_transfer_time_not_the_margin(self):
        _, rc, out, seen, _ = self.slow_listing(listing_s=250, until_in_s=600)
        self.assertEqual((rc, out["outcome"]), (0, "verified"))
        (left,) = seen
        self.assertLess(left, 600 - 250 + 1)  # the transfer may use only what is left of --until after the listing
        self.assertGreater(left, 600 - 250 - 5)

    def test_too_little_left_after_the_listing_sends_no_download(self):
        hub, rc, out, seen, _ = self.slow_listing(listing_s=250, until_in_s=300)  # 50 s left < DOWNLOAD_MIN_START_S
        self.assertEqual((rc, out["outcome"], seen), (1, "too-late", []))
        self.assertFalse([p for p in hub.paths if "/download" in p])
        self.assertEqual(os.listdir(self.out), [])


class DownloadWindow(unittest.TestCase):
    """relay-e2e-window.py download-archive: refusals, temp-and-rename, 0600, and what it prints."""

    def setUp(self):
        self.w = w = load("relay_e2e_window_dl", ROOT / "scripts" / "relay-e2e-window.py")
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dest = os.path.join(self.dir, "ws.tar.gz")
        self.tar, self.gz = sample_archive()
        self.row = {"workerId": W1, "installationId": K4, "state": "ready", "storedBytes": len(self.gz),
                    "streamBytes": len(self.tar), "streamSha256": hashlib.sha256(self.tar).hexdigest(),
                    "addedByAdmin": True, "adminUsers": 1}
        self.rows = []
        w.archive_rows = lambda a: (self.rows.append(a), [dict(self.row)] if a == A1 else [])[1]
        w.lease_tools = lambda: (None, None)
        self.window(1800)
        w.admin_creds = lambda: {"username": "a", "password": "x"}
        w.docker_refusal = lambda: None  # tested on its own below
        self.real_emit, self.emitted = w.emit, []
        w.emit = self.emitted.append
        self.calls, self.container = [], self.writes
        w.call = self.fake_call

    def window(self, left_s):
        self.end = time.time() + left_s
        hard = int(self.end + self.w.CLEANUP_S + 1)
        self.w.Lease = lambda *_: FakeLease(bound_holder(hard), self.end)

    def fake_call(self, *a, **k):
        self.calls.append((a[2:], k, sorted(os.listdir(k["mount"]))))
        return self.container(k["mount"])

    def writes(self, mount, data=None, report=None, rc=0, mode=0o600):
        """What the container leaves: the part file it streamed (created at `mode`, no chmod), and its JSON report."""
        part = os.path.join(mount, self.w.ARCHIVE_PART)
        old = os.umask(0)
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        finally:
            os.umask(old)
        with os.fdopen(fd, "wb") as f:
            f.write(self.gz if data is None else data)
        res = {"op": "download-archive", "archiveId": A1, "workerId": W1, "storedBytes": len(self.gz),
               "streamBytes": len(self.tar), "status": 200, "outcome": "verified", "bytes": len(self.gz),
               "tarBytes": len(self.tar), "sha256": hashlib.sha256(self.gz).hexdigest(),
               "logout": "logout 200, /api/auth/me after 401"}
        res.update(report or {})
        return rc, res

    def main(self, *extra, out=None):
        return self.w.main(["w", "download-archive", "ailab-k8s-4", A1, "--out", out or self.dest, *extra])

    def test_verified_archive_lands_at_file_0600_through_a_temp_name(self):
        self.assertEqual(self.main(), 0)
        self.assertEqual(os.listdir(self.dir), ["ws.tar.gz"])  # the temp directory and part are gone
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), self.gz)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest).st_mode), 0o600)
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": len(self.gz),
                                         "sha256": hashlib.sha256(self.gz).hexdigest(), "outcome": "verified"}])
        (op, kw, before), = self.calls
        self.assertEqual(op[:3], ("download-archive", "ailab-k8s-4", A1))
        self.assertEqual(op[op.index("--tar-sha256") + 1], self.row["streamSha256"])  # the hub row's digest
        until = int(op[op.index("--until") + 1])  # absolute: 30 min away at most (this window has 30 min left)
        self.assertAlmostEqual(until, min(self.end - self.w.DOWNLOAD_MARGIN_S, time.time() + self.w.DOWNLOAD_S),
                               delta=3)
        self.assertAlmostEqual(kw["timeout"], until + self.w.LOGOUT_GRACE_S - time.time(), delta=3)
        self.assertEqual(os.path.dirname(kw["mount"]), self.dir)  # beside FILE: the link stays on one filesystem
        self.assertTrue(os.path.basename(kw["mount"]).startswith(".relay-archive-"))
        self.assertEqual(before, [])  # the container's only writable path was a fresh, empty directory

    def test_the_cutoff_is_the_windows_deadline_less_the_margin_and_setup_time_comes_out_of_the_transfer(self):
        self.window(600)  # 10 min left: the margin, not the 30-minute cap, bounds the transfer
        off = [0.0]
        fake = mock.Mock(wraps=time)
        fake.time = lambda: time.time() + off[0]
        patch = mock.patch.object(self.w, "time", fake)
        patch.start()
        self.addCleanup(patch.stop)
        slow_rows = self.w.archive_rows

        def rows(a):
            off[0] += 300  # a 5-minute database lookup
            return slow_rows(a)
        self.w.archive_rows = rows
        self.assertEqual(self.main(), 0)
        (op, kw, _), = self.calls
        until = int(op[op.index("--until") + 1])
        self.assertAlmostEqual(until, self.end - self.w.DOWNLOAD_MARGIN_S, delta=2)  # fixed before the lookup
        self.assertAlmostEqual(kw["timeout"], until + self.w.LOGOUT_GRACE_S - fake.time(), delta=2)
        self.assertLess(fake.time() + kw["timeout"], self.end - self.w.DOWNLOAD_MARGIN_S + self.w.LOGOUT_GRACE_S + 1)
        # a lookup that leaves less than DOWNLOAD_MIN_S of transfer time: refused before the container starts
        os.unlink(self.dest)
        self.calls.clear()
        off[0] = 0.0
        self.w.archive_rows = lambda a: (off.__setitem__(0, 600 - 120 - 100), slow_rows(a))[1]
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.main(), 2)
        self.assertIn("transfer time left", err.getvalue())
        self.assertEqual((self.calls, os.listdir(self.dir)), ([], []))

    def test_refused_outside_a_window(self):
        for holder, exp in (("", 0), (f"close-abc-{int(time.time() + 900)}", time.time() + 600)):
            self.w.Lease = lambda *_, h=holder, e=exp: FakeLease(h, e)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(self.main(), 7)
        self.assertEqual((self.calls, self.rows, os.listdir(self.dir)), ([], [], []))

    def test_too_little_window_left_is_refused(self):
        self.window(200)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.main(), 2)
        self.assertEqual((self.calls, os.listdir(self.dir)), ([], []))

    def test_argument_refusals_send_nothing(self):
        with open(self.dest, "wb") as f:
            f.write(b"keep me")
        os.mkdir(os.path.join(self.dir, "a-dir"))
        dl = ["w", "download-archive", "ailab-k8s-4"]
        cases = [(dl + ["not-a-uuid", "--out", self.dest + "2"], "lowercase UUID"),
                 (dl + [A1.upper(), "--out", self.dest + "2"], "lowercase UUID"),
                 (["w", "download-archive", "other", A1, "--out", self.dest + "2"], "invalid choice"),
                 (dl + [A1], "--out"),
                 (dl + [A1, "--out", self.dest], "exists"),
                 (dl + [A1, "--out", os.path.join(self.dir, "a-dir")], "exists"),
                 (dl + [A1, "--out", os.path.join(self.dir, "no", "f")], "directory does not exist"),
                 (dl + [A1, "--out", self.dir + "/"], "must name a file")]
        if hasattr(os, "symlink"):  # even a dangling link is an existing name
            os.symlink(os.path.join(self.dir, "dangling"), os.path.join(self.dir, "link"))
            cases.append((dl + [A1, "--out", os.path.join(self.dir, "link")], "exists"))
        for argv, why in cases:
            err = io.StringIO()
            with self.assertRaises(SystemExit) as e, redirect_stderr(err):
                self.w.main(argv)
            self.assertEqual(e.exception.code, 2, argv)
            self.assertIn(why, err.getvalue(), argv)
        self.assertFalse(os.path.lexists(os.path.join(self.dir, "dangling")))
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"keep me")
        self.assertEqual((self.calls, self.rows), ([], []))

    def test_only_a_ready_archive_of_a_test_agent_on_the_pinned_cluster_is_downloaded(self):
        for change in ({"installationId": "bb258def-09c2-43fd-a206-55f01b21577c"}, {"addedByAdmin": False},
                       {"state": "sealing"}, {"streamSha256": None}, {"streamBytes": None}, {"storedBytes": 0},
                       {"adminUsers": 0}, {"adminUsers": 2}, {"adminUsers": None}):
            saved = dict(self.row)
            self.row.update(change)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(self.main(), 2, change)
            self.row = saved
        for rows in ([], [dict(self.row), dict(self.row)]):  # no row, or an id two rows share
            self.w.archive_rows = lambda a, r=rows: r
            with redirect_stderr(io.StringIO()):
                self.assertEqual(self.main(), 2, rows)
        self.assertEqual((self.calls, os.listdir(self.dir)), ([], []))

    def test_the_row_query_passes_values_as_psql_variables_only(self):
        sent = []
        w = load("relay_e2e_window_dl_sql", ROOT / "scripts" / "relay-e2e-window.py")
        w.psql = lambda sql, **params: (sent.append((sql, params)), json.dumps([self.row]))[1]
        self.assertEqual(w.archive_rows(A1), [self.row])
        sql, params = sent[0]
        self.assertEqual(params, {"archive": A1, "subject": ADMIN_SUBJECT})
        self.assertNotIn(A1, sql)
        self.assertIn("a.id = :'archive'", sql)
        self.assertIn("j.actor_id IN (SELECT id FROM users WHERE subject=:'subject')", sql)
        self.assertIn("'adminUsers', (SELECT count(*) FROM users WHERE subject=:'subject')", sql)
        self.assertNotIn("= (SELECT", sql)  # no scalar subquery that a second users row could break

    def test_a_failed_transfer_leaves_no_file_and_no_temp_directory(self):
        self.container = lambda m: self.writes(m, data=self.gz[:100], rc=1, report={
            "outcome": "truncated", "bytes": 100, "sha256": None})
        self.assertEqual(self.main(), 1)
        self.assertEqual(os.listdir(self.dir), [])
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": 100, "sha256": None, "outcome": "truncated"}])

    def test_a_file_that_differs_from_the_report_leaves_no_file(self):
        bad = self.gz[:-1] + bytes([self.gz[-1] ^ 1])  # same size, other bytes
        for data, report, outcome in ((bad, None, "digest-mismatch"),
                                      (self.gz[:-1], None, "size-mismatch"),
                                      (self.gz, {"bytes": len(self.gz) + 1}, "size-mismatch"),
                                      (self.gz, {"tarBytes": len(self.tar) - 1}, "size-mismatch"),
                                      (self.gz, {"workerId": W2}, "mismatch")):
            self.container = lambda m, d=data, r=report: self.writes(m, data=d, report=r)
            self.emitted.clear()
            self.assertEqual(self.main(), 1, outcome)
            self.assertEqual(self.emitted[0]["outcome"], outcome)
            self.assertIsNone(self.emitted[0]["sha256"])
            self.assertEqual(os.listdir(self.dir), [])

    def test_a_file_created_meanwhile_is_never_replaced(self):
        def race(m):
            with open(self.dest, "wb") as f:
                f.write(b"theirs")
            return self.writes(m)
        self.container = race
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.emitted[0]["outcome"], "exists")
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"theirs")
        self.assertEqual(os.listdir(self.dir), ["ws.tar.gz"])

    def test_without_atomic_no_replace_publication_nothing_is_published(self):
        if os.name == "nt":
            self.skipTest("POSIX publication path")
        renames = []
        real_rename = os.rename

        def no_links(src, dst, *a, **k):
            if os.path.basename(dst) == "ws.tar.gz" and not os.path.lexists(dst):
                with open(dst, "wb") as f:  # FILE appears between the check and the publication
                    f.write(b"theirs")
            raise PermissionError(1, "hard links not supported")
        for appear in (False, True):
            self.emitted.clear()
            link = no_links if appear else mock.Mock(side_effect=PermissionError(1, "hard links not supported"))
            with mock.patch.object(self.w.os, "link", link), \
                    mock.patch.object(self.w.os, "rename", lambda *a: (renames.append(a), real_rename(*a))[1]), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(self.main(), 1)
            self.assertEqual(self.emitted[0]["outcome"], "publish-failed")
            self.assertEqual(renames, [])  # no rename fallback, so nothing can be replaced
            if appear:
                with open(self.dest, "rb") as f:
                    self.assertEqual(f.read(), b"theirs")
                self.assertEqual(os.listdir(self.dir), ["ws.tar.gz"])
            else:
                self.assertEqual(os.listdir(self.dir), [])

    def test_mode_0600_is_set_and_checked_before_publication(self):
        self.container = lambda m: self.writes(m, mode=0o644)  # a mount that left the part group/world readable
        self.assertEqual(self.main(), 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest).st_mode), 0o600)
        os.unlink(self.dest)
        for chmod in (mock.Mock(side_effect=PermissionError(1, "not permitted")), mock.Mock()):  # fails, or no effect
            self.emitted.clear()
            with mock.patch.object(self.w.os, "chmod", chmod), redirect_stderr(io.StringIO()):
                self.assertEqual(self.main(), 1)
            self.assertEqual(self.emitted[0]["outcome"], "chmod-failed")
            self.assertEqual(os.listdir(self.dir), [])  # neither FILE nor the temp directory

    def test_a_file_this_host_cannot_read_is_a_clean_failure(self):
        self.w.sha256_file = mock.Mock(side_effect=PermissionError(13, "denied"))
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.main(), 1)
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": len(self.gz), "sha256": None,
                                         "outcome": "unreadable"}])
        self.assertIn("cannot read", err.getvalue())
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_verified_report_from_a_failed_run_publishes_nothing(self):
        self.container = lambda m: self.writes(m, rc=2)
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.emitted[0]["outcome"], "failed")
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_host_side_cutoff_and_ctrl_c_leave_no_file_and_still_print(self):
        def timed_out(m):
            self.writes(m, data=self.gz[:100])  # a partial file the removed container left
            return 1, {"op": "download-archive", "error": "timed out after 1800s"}
        self.container = timed_out
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": None, "sha256": None, "outcome": "timeout"}])
        self.assertEqual(os.listdir(self.dir), [])

        def interrupted(m):
            self.writes(m)
            raise KeyboardInterrupt
        self.container, self.emitted[:] = interrupted, []
        with self.assertRaises(KeyboardInterrupt):
            self.main()
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": None, "sha256": None, "outcome": "interrupted"}])
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_failing_lookup_still_prints_once(self):
        for broken in ("archive_rows", "admin_creds"):
            w = load(f"relay_e2e_window_dl_{broken}", ROOT / "scripts" / "relay-e2e-window.py")
            for name in ("archive_rows", "lease_tools", "Lease", "admin_creds", "docker_refusal", "call"):
                setattr(w, name, getattr(self.w, name))
            emitted = []
            w.emit = emitted.append
            setattr(w, broken, mock.Mock(side_effect=SystemExit("unreachable")))
            with self.assertRaises(SystemExit):
                w.main(["w", "download-archive", "ailab-k8s-4", A1, "--out", self.dest])
            self.assertEqual(emitted, [{"archiveId": A1, "bytes": None, "sha256": None, "outcome": "failed"}])
        self.assertEqual((self.calls, os.listdir(self.dir)), ([], []))

    def test_rootless_docker_and_podman_are_refused_before_anything(self):
        w = load("relay_e2e_window_dl_docker", ROOT / "scripts" / "relay-e2e-window.py")
        for rc, out, refused in ((0, b'["name=seccomp,profile=builtin"]\n', False), (0, b"null\n", False),
                                 (0, b'["name=seccomp,profile=builtin","name=rootless"]\n', True),
                                 (1, b"", True),  # Podman: no SecurityOptions field
                                 (0, b"not json", True), (0, b'{"a": 1}', True)):
            with mock.patch.object(w.subprocess, "run", lambda *a, **k: mock.Mock(returncode=rc, stdout=out)):
                self.assertEqual(w.docker_refusal() is not None, refused, out)
        self.w.docker_refusal = lambda: "Docker runs rootless"
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.main(), 2)
        self.assertIn("rootless", err.getvalue())
        self.assertEqual((self.calls, os.listdir(self.dir)), ([], []))

    def test_it_prints_the_id_bytes_sha256_and_outcome_only(self):
        self.w.emit = self.real_emit
        self.container = lambda m: self.writes(m, report={"url": "https://relay.chifor.me" + DOWNLOAD_PATH,
                                                          "cookie": "relay_session=SECRET"})
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            self.assertEqual(self.main(), 0)
        printed = json.loads(buf.getvalue())
        self.assertEqual(set(printed), {"archiveId", "bytes", "sha256", "outcome"})
        for leak in ("http", "SECRET", "relay_session", W1, "logout"):
            self.assertNotIn(leak, buf.getvalue())

    def test_end_to_end_with_the_call_script_against_a_local_hub(self):
        c = load("relay_e2e_call_dl_e2e", ROOT / "scripts" / "relay-e2e-call.py")

        def container(mount, mode="ok"):
            hub = ArchiveHub(self.tar, self.gz, mode)
            try:
                op = self.calls[-1][0]
                return c.download_archive(c._admin_call().Client(hub.url), K4, op[2],
                                          op[op.index("--tar-sha256") + 1], int(op[op.index("--until") + 1]),
                                          out_dir=mount)
            finally:
                hub.close()
        self.container = container
        self.assertEqual(self.main(), 0)
        with open(self.dest, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), self.emitted[0]["sha256"])
        os.unlink(self.dest)
        self.container = lambda m: container(m, "truncate")
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.emitted[-1]["outcome"], "truncated")
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_trickle_ends_at_the_windows_cutoff_with_no_file_and_no_temp_directory(self):
        c = load("relay_e2e_call_dl_trickle", ROOT / "scripts" / "relay-e2e-call.py")
        c.DOWNLOAD_MIN_START_S = 1
        self.w.DOWNLOAD_MIN_S = 1
        self.window(self.w.DOWNLOAD_MARGIN_S + 5)  # the cutoff is 5 s away
        hub = ArchiveHub(self.tar, self.gz, "trickle")
        self.addCleanup(hub.close)
        seen = {}

        def container(mount):
            op = self.calls[-1][0]
            seen["until"] = int(op[op.index("--until") + 1])
            return c.download_archive(c._admin_call().Client(hub.url), K4, op[2], op[op.index("--tar-sha256") + 1],
                                      seen["until"], out_dir=mount)
        self.container = container
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.main(), 1)
        late = time.time() - seen["until"]
        self.assertGreater(late, -1.5)  # --until is whole seconds
        self.assertLess(late, 10)
        self.assertEqual(self.emitted, [{"archiveId": A1, "bytes": 0, "sha256": None, "outcome": "timeout"}])
        self.assertEqual(os.listdir(self.dir), [])  # neither FILE nor the temp directory

    def test_call_mounts_only_the_fresh_directory_and_runs_as_the_caller(self):
        w = load("relay_e2e_window_dl_call", ROOT / "scripts" / "relay-e2e-window.py")
        seen = []

        def run(args, **kw):
            seen.append((args, kw))
            return mock.Mock(returncode=0, stdout=b'{"op": "x"}\n', stderr=b"")
        with mock.patch.object(w.subprocess, "run", run):
            w.call("u", "pw", "download-archive", "ailab-k8s-4", A1, mount=self.dir)
            w.call("u", "pw", "saved-work", "ailab-k8s-4")
        (dl, kw), (plain, _) = seen
        self.assertIn(f"{self.dir}:/out", dl)
        self.assertNotIn("pw", dl)
        self.assertEqual(kw["input"], b"pw\n")
        if hasattr(os, "getuid"):
            self.assertEqual(dl[dl.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
        self.assertFalse([a for a in plain if a.endswith(":/out") or a == "--user"])

    def test_both_scripts_name_the_same_part_file_and_limit(self):
        c = load("relay_e2e_call_dl_pins", ROOT / "scripts" / "relay-e2e-call.py")
        self.assertEqual((c.DOWNLOAD_PART, c.DOWNLOAD_MAX_S), (self.w.ARCHIVE_PART, self.w.DOWNLOAD_S))
        self.assertEqual(c.OUT_DIR, "/out")


# ---------------------------------------------------------------- acceptance 2a (Relay v0.24.0)
K3 = "bb258def-09c2-43fd-a206-55f01b21577c"
A2 = "6666abcd-6666-4666-8666-6666666666ef"
P1 = "77777777-7777-4777-8777-777777777777"
SEL_SHA = "e" * 64
OMIT = "f" * 64
LEAKS = ("https://", "evil.example", "Bearer", "tok3n", "s3cr3t")
LEAKY = {"code": "https://evil.example/cb?token=tok3n", "error": "Bearer tok3n", "message": "password=s3cr3t",
         "details": [{"url": "https://evil.example"}]}


def hub_selection(**kw):
    """A RestoreSelection (v0.24.0 packages/contracts/worker-restore.ts:31) as the hub answers it."""
    return dict({"archiveId": A2, "sha256": SEL_SHA, "capturedAt": 1765900000000, "bytes": 4096,
                 "omissions": {"counts": {"entries": 3, "withheld": 0, "redacted": 1, "trimmed": 0, "partial": False},
                               "withheldCorrupt": []},
                 "recovery": {"piVersion": "0.70.2", "sessionPath": "harness/pi/sessions/s1/2026-12-16.jsonl",
                              "sessionId": "s1", "captureKind": "stopped"},
                 "usable": True}, **kw)


def hub_preview(**kw):
    """The restore-preview answer (agent-archives/admin.ts:687)."""
    return dict({"selection": hub_selection(), "acceptedOmissions": OMIT, "nativeCompatible": True, "prepares": True,
                 "piVersion": "0.70.2"}, **kw)


def archive_row(**kw):
    """archive_rows' row: an on-demand capture of W1 on ailab-k8s-4."""
    return dict({"workerId": W1, "installationId": K4, "state": "ready", "reason": "on-demand", "storedBytes": 3000,
                 "streamBytes": 4096, "streamSha256": SEL_SHA, "addedByAdmin": True, "adminUsers": 1}, **kw)


def pin_row(**kw):
    """pin_rows' row: relay-e2e-admin's manual pin P1 on A2 of W1 on ailab-k8s-4."""
    return dict({"pinId": P1, "archiveId": A2, "kind": "manual", "createdByAdmin": True, "released": False,
                 "workerId": W1, "installationId": K4, "adminUsers": 1}, **kw)


class FakeAdmin:
    """relay-admin-call.py as relay-e2e-call.py main uses it: Client, login, logout, Fail."""

    class Fail(Exception):
        pass

    def __init__(self, routes, logout=("signed out", True), login_error=None):
        self.client = B2Client(routes)
        self.Client = lambda relay: self.client
        self._logout, self.login_error = logout, login_error

    def login(self, c, username, password):
        if self.login_error:
            raise self.Fail(self.login_error)

    def logout(self, c):
        return self._logout


class TwoACall(unittest.TestCase):
    """relay-e2e-call.py's 2a ops against a mocked hub: the exact requests, whitelisted output, no retries."""

    def setUp(self):
        self.c = load("relay_e2e_call_2a", ROOT / "scripts" / "relay-e2e-call.py")
        self.until = time.time() + 600

    def assertNoLeak(self, out):
        s = out if isinstance(out, str) else json.dumps(out)
        for bad in LEAKS:
            self.assertNotIn(bad, s)

    def outcome(self, **kw):
        return dict({"archiveId": A2, "outcome": "queued", "code": None, "requestedAt": "2026-12-16T10:00:00.000Z",
                     "capturedAt": None, "recoveryStatus": "unknown"}, **kw)

    def test_capture_now_sends_one_post_of_the_given_id(self):
        cl = B2Client({("POST", f"/api/clusters/agents/{W1}/captures"): [(200, self.outcome(token="tok3n"))]})
        rc, out = self.c.capture_now(cl, W1, A2, self.until)
        self.assertEqual(rc, 0, out)
        self.assertEqual(cl.sent, [("POST", f"/api/clusters/agents/{W1}/captures", {"archiveId": A2})])
        self.assertEqual(out["capture"], dict(self.outcome(), available=None))
        self.assertEqual((out["sent"], out["status"]), (True, 200))
        self.assertNoLeak(out)
        rc, out = self.c.capture_now(B2Client({("POST", "/api"): [(200, self.outcome(archiveId=OP))]}), W1, A2,
                                     self.until)
        self.assertEqual(rc, 1)  # an answer for another capture

    def test_the_post_and_the_single_capture_get_share_one_answer_check(self):
        no_outcome = {k: v for k, v in self.outcome().items() if k != "outcome"}
        for body, ok in ((self.outcome(), True), (self.outcome(outcome="saved"), True),
                         (no_outcome, False), (self.outcome(outcome="done"), False), (self.outcome(outcome=None), False),
                         (self.outcome(archiveId=OP), False), ({"outcome": "queued"}, False)):
            for run in (lambda cl: self.c.capture_now(cl, W1, A2, self.until),
                        lambda cl: self.c.captures(cl, W1, A2)):
                rc, out = run(B2Client({("POST", "/api"): [(200, body)], ("GET", "/api"): [(200, body)]}))
                self.assertEqual((rc, out["status"]), (0 if ok else 1, 200), body)  # HTTP 200, the id matching
                if not ok:
                    self.assertIn("error", out)
            self.assertEqual(self.c.capture_answer(body, A2)[1] is None, ok, body)

    def test_capture_now_without_an_answer_is_ambiguous_and_never_retried(self):
        sent = []

        class Dead:
            def api(self, *a):
                sent.append(a)
                raise TimeoutError("read timed out https://relay.chifor.me/api?token=tok3n")
        rc, out = self.c.capture_now(Dead(), W1, A2, self.until)
        self.assertEqual((rc, len(sent), out["sent"]), (1, 1, True))
        self.assertNotIn("status", out)
        self.assertIn("query before any retry", out["error"])
        self.assertNoLeak(out)

    def test_a_write_past_the_deadline_sends_nothing(self):
        cl, late = B2Client({}), time.time() - 1
        for rc, out in (self.c.capture_now(cl, W1, A2, late), self.c.pin(cl, W1, A2, late),
                        self.c.unpin(cl, W1, A2, P1, late), self.c.remove_agent(cl, W1, OP, late),
                        self.c.add_agent(cl, K4, OP, 0, 1, until=late)):
            self.assertEqual((rc, out["sent"], out["error"]), (1, False, self.c.LATE))
        self.assertEqual(cl.sent, [])
        cl = B2Client({("GET", f"/api/clusters/{K4}/agents"): [(200, {"items": [{"workerId": W1}]})]})
        rc, out = self.c.stop_agent(cl, K4, W1, OP, 0, until=late)
        self.assertEqual((rc, out["sent"], [m for m, _, _ in cl.sent]), (1, False, ["GET"]))

    def test_the_deadline_passing_during_the_pre_write_read_sends_nothing(self):
        clock = [1_000_000.0]
        fake = mock.Mock(wraps=time)
        fake.time = lambda: clock[0]

        class Slow(B2Client):
            def api(inner, method, path, payload=None):
                r = B2Client.api(inner, method, path, payload)
                if method == "GET":
                    clock[0] += 90  # the read itself ends past --until
                return r
        view = self.c.preview_view(hub_preview(), K4, W1, A2, "native")
        job = {"jobId": W2, "installationId": K4, "name": "pw-web-s01", "state": "running",
               "requestedSlot": "relay-cc741145-s01"}
        with mock.patch.object(self.c, "time", fake):
            until = clock[0] + 60  # still ahead when the op starts
            cl = Slow({("GET", "/api/clusters/environments/"): [(200, hub_preview())],
                       ("POST", f"/api/clusters/{K4}/agents"): [(202, job)]})
            rc, out = self.c.add_agent(cl, K4, OP, 0, 1, W1, None, self.restore(view), until)
            self.assertEqual((rc, out["sent"], out["error"], [m for m, *_ in cl.sent]),
                             (1, False, self.c.LATE, ["GET"]))  # the fresh preview, then nothing
            until = clock[0] + 60
            cl = Slow({("GET", f"/api/clusters/{K4}/agents"): [(200, {"items": [{"workerId": W1}]})],
                       ("POST", "/api"): [(200, {"workerId": W1, "state": "stopping"})]})
            rc, out = self.c.stop_agent(cl, K4, W1, OP, 0, until)
            self.assertEqual((rc, out["sent"], out["error"], [m for m, *_ in cl.sent]),
                             (1, False, self.c.LATE, ["GET"]))  # the agent-list read, then nothing

    def test_captures_reads_the_status_or_one_capture(self):
        status = {"latestCapturedAt": 1765900000000, "finalConfirmed": False, "capable": True,
                  "captureIntervalSeconds": 1800, "running": True, "request": self.outcome(code="https://evil.example"),
                  "url": "https://evil.example"}
        saved = self.outcome(outcome="saved", capturedAt="2026-12-16T10:01:00Z", recoveryStatus="usable",
                             available=True)
        cl = B2Client({("GET", f"/api/clusters/agents/{W1}/captures/{A2}"): [(200, saved)],
                       ("GET", f"/api/clusters/agents/{W1}/captures"): [(200, status)]})
        rc, out = self.c.captures(cl, W1, None)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["captures"], {"latestCapturedAt": 1765900000000, "finalConfirmed": False,
                                           "capable": True, "captureIntervalSeconds": 1800, "running": True,
                                           "request": dict(self.outcome(), available=None)})
        self.assertNoLeak(out)
        rc, out = self.c.captures(cl, W1, A2)
        self.assertEqual((rc, out["capture"]["outcome"], out["capture"]["available"]), (0, "saved", True))
        self.assertEqual(cl.sent, [("GET", f"/api/clusters/agents/{W1}/captures", None),
                                   ("GET", f"/api/clusters/agents/{W1}/captures/{A2}", None)])

    def test_restore_preview_keeps_the_complete_selection_schema(self):
        cl = B2Client({("GET", f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview"): [(200, hub_preview())]})
        rc, out = self.c.restore_preview(cl, K4, W1, A2, "native")
        self.assertEqual(rc, 0, out)
        self.assertEqual(cl.sent, [("GET", f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview"
                                           f"?archiveId={A2}", None)])
        pv = out["preview"]
        self.assertEqual(set(pv), set(self.c.PREVIEW_KEYS))
        self.assertEqual((pv["installationId"], pv["workerId"], pv["archiveId"], pv["mode"]), (K4, W1, A2, "native"))
        sel = hub_selection()  # every RestoreSelection field, as the hub froze it; the opaque two only as digests
        rec = sel["recovery"]
        sel["recovery"] = dict(rec, sessionPath=self.digest(rec["sessionPath"]), sessionId=self.digest(rec["sessionId"]))
        self.assertEqual(pv["selection"], sel)
        self.assertRegex(pv["selection"]["recovery"]["sessionId"], r"^sha256:[0-9a-f]{12}$")
        self.assertEqual((pv["acceptedOmissions"], pv["nativeCompatible"], pv["prepares"], pv["piVersion"],
                          pv["blocking"]), (OMIT, True, True, "0.70.2", []))
        self.assertIsNone(self.c.preview_file_refusal(pv, K4, W1))

    def test_restore_preview_names_each_blocking_refusal(self):
        leaky_path = dict(hub_selection()["recovery"], sessionPath="https://evil.example/x?token=tok3n")
        cases = ((hub_preview(selection=None, acceptedOmissions=None, nativeCompatible=False), "native",
                  ["no_selection", "omissions_digest_missing", "native_incompatible"]),
                 (hub_preview(prepares=False), "files-only", ["not_prepared"]),
                 (hub_preview(nativeCompatible=False), "native", ["native_incompatible"]),
                 (hub_preview(nativeCompatible=False), "files-only", []),
                 (hub_preview(selection=hub_selection(archiveId=OP)), "native", ["archive_mismatch"]),
                 (hub_preview(selection=hub_selection(extra=1)), "native", ["selection_malformed"]),
                 (hub_preview(selection=hub_selection(recovery=leaky_path)), "native", ["selection_malformed"]),
                 (hub_preview(acceptedOmissions="tok3n"), "native", ["omissions_digest_missing"]))
        for body, mode, blocking in cases:
            pv = self.c.preview_view(body, K4, W1, A2, mode)
            self.assertEqual(pv["blocking"], blocking, body)
            self.assertNoLeak(pv)
            rc, out = self.c.restore_preview(B2Client({("GET", "/api"): [(200, body)]}), K4, W1, A2, mode)
            self.assertEqual(rc, 1 if blocking else 0, body)

    def test_a_preview_file_must_be_an_unedited_unblocked_view_of_this_worker(self):
        good = self.c.preview_view(hub_preview(), K4, W1, A2, "native")
        self.assertIsNone(self.c.preview_file_refusal(good, K4, W1))

        def edited(**kw):
            d = json.loads(json.dumps(good))
            d.update(kw)
            return d
        no_sha = {k: v for k, v in good["selection"].items() if k != "sha256"}
        cases = (({k: v for k, v in good.items() if k != "selection"}, "lacks selection"),
                 (edited(note="x"), "never writes"),
                 (edited(installationId=K3), "another installation"),
                 (edited(workerId=W2), "another worker"),
                 (edited(mode="fast"), "malformed"),
                 (edited(selection=no_sha), "lacks a sha256"),
                 (edited(acceptedOmissions=None), "lacks acceptedOmissions"),
                 (edited(selection=dict(good["selection"], bytes=10)), "edited"),  # below the schema's 1024
                 (edited(blocking=["not_prepared"]), "edited"),
                 (edited(prepares=False), "edited"),  # blocking no longer says what it would
                 (self.c.preview_view(hub_preview(prepares=False), K4, W1, A2, "native"), "blocked"),
                 ([], "not a restore-preview"))
        for doc, why in cases:
            self.assertIn(why, self.c.preview_file_refusal(doc, K4, W1) or "", doc)

    def restore(self, view):
        return {"archiveId": view["archiveId"], "sha256": view["selection"]["sha256"],
                "acceptedOmissions": view["acceptedOmissions"], "mode": view["mode"],
                "previewDigest": self.c.view_digest(view)}

    def test_add_with_a_preview_restores_exactly_the_files_selection(self):
        view = self.c.preview_view(hub_preview(), K4, W1, A2, "native")
        job = {"jobId": W2, "installationId": K4, "name": "pw-web-s01", "state": "running",
               "requestedSlot": "relay-cc741145-s01"}
        cl = B2Client({("GET", "/api/clusters/environments/"): [(200, hub_preview())],
                       ("POST", f"/api/clusters/{K4}/agents"): [(202, job)]})
        rc, out = self.c.add_agent(cl, K4, OP, 0, 1, W1, 900, self.restore(view), self.until)
        self.assertEqual(rc, 0, out)
        (m1, p1, _), (m2, p2, body) = cl.sent  # a fresh preview, then the one POST
        self.assertEqual((m1, m2), ("GET", "POST"))
        self.assertEqual(p1, f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview?archiveId={A2}")
        self.assertEqual(body["restoreFrom"], {"workerId": W1, "archiveId": A2, "sha256": SEL_SHA,
                                               "acceptedOmissions": OMIT, "mode": "native"})
        self.assertEqual(set(body), {"operationId", "name", "channelId", "slot", "captureIntervalSeconds",
                                     "restoreFrom"})  # no lifetime: AddClusterAgent has none (clusters.ts:797)
        self.assertEqual(body["captureIntervalSeconds"], 900)
        self.assertEqual((out["preview"], out["restoreArchive"]), (view, A2))

    def test_add_with_a_stale_or_blocked_preview_sends_nothing(self):
        view = self.c.preview_view(hub_preview(), K4, W1, A2, "native")
        cases = ((200, hub_preview(selection=hub_selection(sha256="d" * 64))),  # another capture is frozen now
                 (200, hub_preview(acceptedOmissions="c" * 64)),  # the omissions changed
                 (200, hub_preview(selection=hub_selection(bytes=8192))),  # any field: the digest differs
                 (200, hub_preview(prepares=False)),  # blocked now
                 (200, hub_preview(selection=None)),
                 (404, LEAKY))
        for st, body in cases:
            cl = B2Client({("GET", "/api/clusters/environments/"): [(st, body)]})
            rc, out = self.c.add_agent(cl, K4, OP, 0, 1, W1, None, self.restore(view), self.until)
            self.assertEqual((rc, out["sent"], len(cl.sent)), (1, False, 1), body)
            self.assertIn("nothing sent", out["error"])
            self.assertNoLeak(out)

    def test_add_takes_a_capture_interval_in_range_only(self):
        self.assertEqual(self.c.CAPTURE_INTERVAL, (900, 2147483647))  # worker-archive.ts:9
        for bad in (899, 2 ** 31, True):
            with self.assertRaises(ValueError):
                self.c.add_agent(B2Client({}), K4, OP, 0, 1, capture_interval=bad)

    def test_pin_posts_an_empty_body_and_prints_a_manual_pin_without_user_ids(self):
        pin = {"id": P1, "kind": "manual", "createdAt": 1, "expiresAt": None, "createdBy": "tok3n"}
        path = f"/api/clusters/agents/{W1}/archives/{A2}/pins"
        cl = B2Client({("POST", path): [(200, {"pin": pin})]})
        rc, out = self.c.pin(cl, W1, A2, self.until)
        self.assertEqual(rc, 0, out)
        self.assertEqual(cl.sent, [("POST", path, {})])
        self.assertEqual(out["pin"], {"id": P1, "kind": "manual", "createdAt": 1, "expiresAt": None})
        self.assertNoLeak(out)
        for kind in ("final", "restore", "session", "other"):
            rc, out = self.c.pin(B2Client({("POST", "/api"): [(200, {"pin": dict(pin, kind=kind)})]}), W1, A2,
                                 self.until)
            self.assertEqual(rc, 1, kind)

    def test_unpin_deletes_one_pin_and_reports_the_hubs_refusal_code(self):
        path = f"/api/clusters/agents/{W1}/archives/{A2}/pins/{P1}"
        cl = B2Client({("DELETE", path): [(200, {"released": True})]})
        rc, out = self.c.unpin(cl, W1, A2, P1, self.until)
        self.assertEqual((rc, out["released"], cl.sent), (0, True, [("DELETE", path, None)]))
        cl = B2Client({("DELETE", path): [(409, {"code": "archive_system_pin", "error": "The final pin is ..."})]})
        rc, out = self.c.unpin(cl, W1, A2, P1, self.until)
        self.assertEqual((rc, out["error"]), (1, {"code": "archive_system_pin"}))

    def test_remove_posts_the_consoles_remove_with_the_operation_id(self):
        view = {"workerId": W1, "name": "pw-web-s01", "state": "stopping", "pendingOperationIds": [OP, "tok3n"],
                "cloneUrl": "https://evil.example"}
        path = f"/api/clusters/agents/{W1}/remove"
        cl = B2Client({("POST", path): [(200, view)]})
        rc, out = self.c.remove_agent(cl, W1, OP, self.until)
        self.assertEqual(rc, 0, out)
        self.assertEqual(cl.sent, [("POST", path, {"operationId": OP})])
        self.assertEqual((out["agent"]["state"], out["agent"]["pendingOperationIds"]), ("stopping", [OP]))
        self.assertNoLeak(out)
        rc, out = self.c.remove_agent(B2Client({("POST", "/api"): [(200, dict(view, workerId=W2))]}), W1, OP,
                                      self.until)
        self.assertEqual(rc, 1)

    def test_refused_answers_print_a_known_code_only(self):
        ops = (lambda cl: self.c.capture_now(cl, W1, A2, self.until), lambda cl: self.c.captures(cl, W1, None),
               lambda cl: self.c.captures(cl, W1, A2), lambda cl: self.c.restore_preview(cl, K4, W1, A2, "native"),
               lambda cl: self.c.pin(cl, W1, A2, self.until), lambda cl: self.c.unpin(cl, W1, A2, P1, self.until),
               lambda cl: self.c.remove_agent(cl, W1, OP, self.until),
               lambda cl: self.c.add_agent(cl, K4, OP, 0, 1, until=self.until),
               lambda cl: self.c.add_agent(cl, K4, OP, 0, 1, W1, until=self.until),
               lambda cl: self.c.revoke_agent(cl, W1, OP))
        for st in (400, 409, 500):
            for op in ops:
                rc, out = op(B2Client({(m, "/api"): [(st, LEAKY)] for m in ("GET", "POST", "DELETE")}))
                self.assertEqual((rc, out["error"]), (1, {"code": "unknown", "status": st}))
                self.assertNoLeak(out)
        r = self.c._refusal
        self.assertEqual(r({"error": "Invalid request", "details": [1]}, 400), {"code": "unknown", "status": 400})
        self.assertEqual(r("junk", 502), {"code": "unknown", "status": 502})
        self.assertEqual(r(None, True), {"code": "unknown", "status": None})
        # dw4's runner handles these two
        self.assertEqual(r({"code": "capture_busy", "error": "x"}, 409), {"code": "capture_busy"})
        self.assertEqual(r({"code": "rate_limited", "error": "x"}, 429), {"code": "rate_limited"})
        # every code an op of this tool may meet is one the v0.24.0 source sends
        for code in ("FORBIDDEN", "UNAUTHENTICATED", "REQUEST_FAILED", "NOT_FOUND", "slot_busy", "digest_mismatch",
                     "archive_system_pin", "restore_capture_changed", "capture_not_running", "worker_conflict",
                     *self.c.RESTORE_REFUSALS):
            self.assertIn(code, self.c.HUB_CODES, code)
        self.assertNotIn("unknown", self.c.HUB_CODES)  # so "unknown" never reads as a hub code

    def test_safe_text_withholds_urls_and_credentials(self):
        for s in ("sign-in failed at https://id.chifor.me/realms/relay/protocol?code=tok3n&state=s3cr3t",
                  "Authorization: Bearer tok3n", "bearer tok3n", "password=s3cr3t", 'body {"access_token": "tok3n"}',
                  "session_token: tok3n", "x " + "A1b2" * 12):
            out = self.c.safe_text(s)
            self.assertIn("<withheld>", out, s)
            self.assertNoLeak(out)
            self.assertNotIn("A1b2A1b2", out)
        self.assertEqual(self.c.safe_text("login failed (403)"), "login failed (403)")

    def test_safe_text_withholds_the_whole_value_of_cookie_and_authorization_headers(self):
        for s, gone in (("Cookie: relay_session=tok3n; theme=dark; lang=en", ("tok3n", "theme", "dark", "lang")),
                        ("Set-Cookie: sid=tok3n; Path=/; HttpOnly; SameSite=Lax", ("tok3n", "Path", "HttpOnly")),
                        ("authorization: Basic dXNlcjpwYXNz extra words", ("dXNlcjpwYXNz", "extra", "words")),
                        ('headers {"Authorization": "Token tok3n other"}', ("tok3n", "other")),
                        ("Proxy-Authorization: Negotiate abc def", ("abc", "def"))):
            out = self.c.safe_text(s)
            self.assertIn("<withheld>", out, s)
            for bad in gone:
                self.assertNotIn(bad, out, s)
        self.assertEqual(self.c.safe_text("first line\nCookie: a=1; b=2\nlast line"),
                         "first line\n<withheld>\nlast line")  # to the end of that line only

    @staticmethod
    def digest(v):
        return "sha256:" + hashlib.sha256(v.encode()).hexdigest()[:12]

    def assertNoCred(self, text):
        for part in (RELAY_CRED, *RELAY_CRED.split("_"), RELAY_CRED.lower()):
            self.assertNotIn(part, text)

    def test_identifiers_print_only_in_the_hubs_exact_format(self):
        c = self.c
        # UUIDs as UUIDs (exactly: not even a trailing newline)
        self.assertEqual((c._uuid(A2), c._uuid(A2.upper()), c._uuid(RELAY_CRED), c._uuid(A2 + "\n")),
                         (A2, None, None, None))
        self.assertIsNone(c._slot("relay-cc741145-s01\n"))
        # slots only as the hub makes them (relay-<inst8>-sNN)
        self.assertEqual([c._slot(s) for s in ("relay-cc741145-s01", "relay-cc741145-s1", RELAY_CRED.lower(),
                                               "a" * 40, "relay-CC741145-s01")], ["relay-cc741145-s01"] + [None] * 4)
        # an agent name as is only when this tool gave it; any other (the hub's names are any text) as its digest
        self.assertEqual([c._name(n) for n in ("pw-validate-1", "pw-web-s02")], ["pw-validate-1", "pw-web-s02"])
        for n in (RELAY_CRED, "researcher-2", "pw-web-s01 ", "pw-web-s01\n", "a" * 64):
            self.assertEqual(c._name(n), self.digest(n), n)
        self.assertEqual([c._name(n) for n in ("", "a" * 65, 3, None)], [None] * 4)
        # a job failure code from HUB_CODES only; an archive failure code in its CHECK format only
        self.assertEqual([c._job_code(x) for x in ("pod_failed", RELAY_CRED, None)], ["pod_failed", "unknown", None])
        self.assertEqual([c._match(x, c.FAILURE_CODE_RE) for x in ("capture-removed", RELAY_CRED, "ab_cd")],
                         ["capture-removed", None, None])
        # the opaque recovery fields: only their digests, the hub's format still checked
        self.assertEqual(c._session_id(RELAY_CRED), self.digest(RELAY_CRED))
        self.assertIsNone(c._session_id("has space"))
        path = f"harness/pi/sessions/{RELAY_CRED}/{RELAY_CRED}.jsonl"
        self.assertEqual(c._session_path(path), self.digest(path))
        for bad in ("harness/pi/sessions/a\\b.jsonl", "harness/pi/sessions/../x.jsonl", "harness/pi/sessions//x.jsonl",
                    "harness/pi/sessions/x\x01.jsonl", "harness/pi/x.jsonl", "harness/pi/sessions/x.json"):
            self.assertIsNone(c._session_path(bad), bad)
        # a view's digests re-validate as digests, and only digests
        self.assertEqual(c._session_id(self.digest("s1"), digested=True), self.digest("s1"))
        self.assertIsNone(c._session_id(RELAY_CRED, digested=True))
        self.assertIsNone(c._session_path(path, digested=True))

    def test_a_relay_credential_in_a_session_id_path_or_name_never_reaches_stdout(self):
        rec = hub_selection()["recovery"]
        for recovery in (dict(rec, sessionId=RELAY_CRED), dict(rec, sessionPath=f"harness/pi/sessions/{RELAY_CRED}/s1.jsonl"),
                         dict(rec, sessionPath=f"harness/pi/sessions/s1/{RELAY_CRED}.jsonl")):
            body = hub_preview(selection=hub_selection(recovery=recovery))
            pv = self.c.preview_view(body, K4, W1, A2, "native")
            self.assertEqual(pv["blocking"], [])  # of the hub's format: usable, and printed as digests only
            self.assertIsNone(self.c.preview_file_refusal(pv, K4, W1))  # a FILE of it re-validates
            routes = {("GET", f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview"): [(200, body)]}
            out = io.StringIO()
            with mock.patch.object(self.c, "_admin_call", lambda: FakeAdmin(routes)), \
                    mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", "restore-preview", "ailab-k8s-4",
                                                           W1, "--archive", A2]), \
                    mock.patch.object(self.c.sys, "stdin", io.StringIO("pw\n")), redirect_stdout(out):
                self.assertEqual(self.c.main(), 0)
            self.assertNoCred(out.getvalue())
            self.assertIn("sha256:", out.getvalue())
        agent = {"workerId": W1, "name": RELAY_CRED, "slot": RELAY_CRED, "state": "running"}
        self.assertEqual((self.c.agent_view(agent)["name"], self.c.agent_view(agent)["slot"]),
                         (self.digest(RELAY_CRED), None))
        job = {"jobId": W2, "name": RELAY_CRED, "requestedSlot": RELAY_CRED, "failure": {"code": RELAY_CRED}}
        jv = self.c.job_view(job)
        self.assertEqual((jv["name"], jv["requestedSlot"], jv["failure"]),
                         (self.digest(RELAY_CRED), None, {"code": "unknown"}))
        self.assertIsNone(self.c.capture_view(self.outcome(code=RELAY_CRED))["code"])
        summary = self.c.preview_summary({"runningAgents": [{"name": RELAY_CRED, "slot": RELAY_CRED, "deadline": 1},
                                                            {"name": "pw-web-s01", "slot": "relay-cc741145-s01",
                                                             "deadline": RELAY_CRED}]})
        self.assertEqual(summary["runningAgents"], [{"name": self.digest(RELAY_CRED), "slot": None, "deadline": 1},
                                                    {"name": "pw-web-s01", "slot": "relay-cc741145-s01",
                                                     "deadline": None}])
        self.assertNoCred(json.dumps([agent and self.c.agent_view(agent), jv, summary]))
        # me: this account's own name as is, any other as its digest
        for name, want in ((self.c.EXPECTED_NAME, self.c.EXPECTED_NAME), (RELAY_CRED, self.digest(RELAY_CRED))):
            rc, out = self.run_main(["me"], FakeAdmin({("GET", "/api/auth/me"): [(200, {"name": name, "role": "admin",
                                                                                        "email": RELAY_CRED})]}))
            self.assertEqual((rc, out["me"]), (0, {"name": want, "role": "admin"}))
            self.assertNoCred(json.dumps(out))

    def run_main(self, argv, fake, stdin="pw\n"):
        out = io.StringIO()
        with mock.patch.object(self.c, "_admin_call", lambda: fake), \
                mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *argv]), \
                mock.patch.object(self.c.sys, "stdin", io.StringIO(stdin)), redirect_stdout(out):
            rc = self.c.main()
        return rc, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_every_2a_op_through_the_call_cli(self):
        until = ["--until", str(int(time.time() + 600))]
        status = {"latestCapturedAt": None, "finalConfirmed": False, "capable": True, "captureIntervalSeconds": 1800,
                  "running": True, "request": None}
        base = f"/api/clusters/agents/{W1}"
        routes = {("POST", f"{base}/captures"): [(200, self.outcome())],
                  ("GET", f"{base}/captures/{A2}"): [(200, self.outcome())],
                  ("GET", f"{base}/captures"): [(200, status)],
                  ("GET", f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview"): [(200, hub_preview())],
                  ("POST", f"{base}/archives/{A2}/pins"): [(200, {"pin": {"id": P1, "kind": "manual"}})],
                  ("DELETE", f"{base}/archives/{A2}/pins/{P1}"): [(200, {"released": True})],
                  ("POST", f"{base}/remove"): [(200, {"workerId": W1, "state": "stopping"})],
                  ("POST", f"/api/clusters/{K4}/agents"): [(202, {"jobId": W2, "installationId": K4,
                                                                  "name": "pw-web-s01", "state": "running",
                                                                  "requestedSlot": "relay-cc741145-s01"})]}
        view = self.c.preview_view(hub_preview(), K4, W1, A2, "native")
        preview = (f"/api/clusters/environments/{K4}/agents/{W1}/restore-preview?archiveId={A2}")
        cases = ((["capture-now", "ailab-k8s-4", W1, "--archive-id", A2, *until], [("POST", f"{base}/captures")]),
                 (["captures", "ailab-k8s-4", W1], [("GET", f"{base}/captures")]),
                 (["captures", "ailab-k8s-4", W1, "--archive", A2], [("GET", f"{base}/captures/{A2}")]),
                 (["restore-preview", "ailab-k8s-4", W1, "--archive", A2], [("GET", preview)]),
                 (["restore-preview", "ailab-k8s-4", W1, "--archive", A2, "--mode", "files-only"], [("GET", preview)]),
                 (["pin", "ailab-k8s-4", W1, A2, *until], [("POST", f"{base}/archives/{A2}/pins")]),
                 (["unpin", "ailab-k8s-4", W1, A2, P1, *until], [("DELETE", f"{base}/archives/{A2}/pins/{P1}")]),
                 (["remove-agent", "ailab-k8s-4", W1, "--operation-id", OP, *until], [("POST", f"{base}/remove")]),
                 (["add-agent", "ailab-k8s-4", "--operation-id", OP, "--wait-s", "0", "--slot", "1",
                   "--capture-interval-s", "900", "--restore-from", W1, "--restore-archive", A2, "--restore-sha256",
                   SEL_SHA, "--restore-omissions", OMIT, "--restore-mode", "native", "--preview-digest",
                   self.c.view_digest(view), *until], [("GET", preview), ("POST", f"/api/clusters/{K4}/agents")]))
        for argv, want in cases:
            fake = FakeAdmin(routes)
            rc, out = self.run_main(argv, fake)
            self.assertEqual(rc, 0, (argv, out))
            self.assertEqual([s[:2] for s in fake.client.sent], want, argv)
            self.assertEqual((out["op"], out["logout"]), (argv[0], "signed out"))

    def test_the_call_cli_refuses_bad_2a_arguments_before_reading_the_password(self):
        now = int(time.time())
        add = ["add-agent", "ailab-k8s-4", "--operation-id", OP, "--until", str(now + 60)]
        cases = ((["capture-now", "ailab-k8s-4", W1, "--archive-id", A2], "--until"),
                 # every write op REQUIRES --until, add-agent and stop-agent included
                 (["add-agent", "ailab-k8s-4", "--operation-id", OP], "the following arguments are required: --until"),
                 (["add-agent", "ailab-k8s-4", "--operation-id", OP, "--slot", "1", "--restore-from", W1],
                  "the following arguments are required: --until"),
                 (["stop-agent", "ailab-k8s-4", W1, "--operation-id", OP],
                  "the following arguments are required: --until"),
                 (["stop-agent", "ailab-k8s-4", W1, "--operation-id", OP, "--until", str(now - 5)], "--until"),
                 (["capture-now", "ailab-k8s-4", W1, "--archive-id", A2, "--until", str(now - 5)], "--until"),
                 (["pin", "ailab-k8s-4", W1, A2, "--until", str(now + 4000)], "--until"),
                 (["pin", "ailab-k8s-4", W1, A2.upper(), "--until", str(now + 60)], "lowercase UUIDs"),
                 (["unpin", "ailab-k8s-4", W1, A2, "nope", "--until", str(now + 60)], "lowercase UUIDs"),
                 (["remove-agent", "ailab-k8s-4", W1, "--operation-id", OP], "--until"),
                 (["restore-preview", "ailab-k8s-4", W1], "--archive"),
                 (["restore-preview", "ailab-k8s-4", W1, "--archive", A2, "--mode", "fast"], "invalid choice"),
                 (add + ["--capture-interval-s", "899"], "900..2147483647"),
                 (add + ["--restore-archive", A2], "a preview restore needs"),
                 (add + ["--restore-from", W1, "--restore-archive", A2, "--restore-sha256", "A" * 64,
                         "--restore-omissions", OMIT, "--restore-mode", "native", "--preview-digest", OMIT],
                  "64 lowercase hex"),
                 (add + ["--until", str(now + 4000)], "--until"),
                 (["revoke-all", "ailab-k8s-4"], "invalid choice"))
        for argv, why in cases:
            err = io.StringIO()
            with mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *argv]), \
                    mock.patch.object(self.c.sys, "stdin", io.StringIO("pw\n")) as stdin, \
                    self.assertRaises(SystemExit) as e, redirect_stderr(err):
                self.c.main()
            self.assertEqual(e.exception.code, 2, argv)
            self.assertIn(why, err.getvalue(), argv)
            self.assertEqual(stdin.tell(), 0, argv)  # the password was never read

    def test_an_op_argparse_would_never_pass_reaches_no_write(self):
        fake = FakeAdmin({})
        ns = argparse.Namespace(op="revoke-all", relay="r", username="u")
        with mock.patch.object(self.c.argparse.ArgumentParser, "parse_args", lambda *_a, **_k: ns):
            rc, out = self.run_main([], fake)
        self.assertEqual((rc, fake.client.sent), (2, []))
        self.assertIn("unknown op", out["error"])

    def test_sign_in_sign_out_and_failure_text_is_sanitized(self):
        fake = FakeAdmin({}, login_error="login failed: https://id.chifor.me/cb?code=tok3n&state=s3cr3t")
        rc, out = self.run_main(["captures", "ailab-k8s-4", W1], fake)
        self.assertEqual(rc, 2)
        self.assertNoLeak(out)
        fake = FakeAdmin({("GET", "/api"): [(200, {})]},
                         logout=("logout answered 500 at https://relay.chifor.me/x?token=tok3n", False))
        rc, out = self.run_main(["captures", "ailab-k8s-4", W1], fake)
        self.assertEqual(rc, 4)
        self.assertNoLeak(out)

        def boom(_c):
            raise ConnectionError("https://relay.chifor.me tok3n")
        fake = FakeAdmin({})
        fake.logout = boom
        with mock.patch.object(self.c, "pin", side_effect=RuntimeError("https://evil.example tok3n")):
            rc, out = self.run_main(["pin", "ailab-k8s-4", W1, A2, "--until", str(int(time.time() + 600))], fake)
        self.assertEqual(rc, 1)
        self.assertIsNone(out["sent"])  # it escaped the op's own send: not known to be unsent
        self.assertIn("query before any retry", out["error"])
        self.assertNoLeak(out)

    def test_only_a_failed_sign_in_proves_that_nothing_was_sent(self):
        """Whatever leaves an op after one of its writes (Fail, any other error, Ctrl-C) says `sent: null`, never false:
        the window would take false as proof, and forget the dispatch."""
        until = ["--until", str(int(time.time() + 600))]
        slot = ["slot-access", "ailab-k8s-4", "1", "relay-only", "--operation-id", OP, *until]
        path = f"/api/clusters/{K4}/slots/relay-cc741145-s01"
        for boom in (FakeAdmin.Fail("tok3n"), ConnectionError("tok3n"), KeyboardInterrupt()):
            fake, out = FakeAdmin({("PUT", f"{path}/search"): [(200, {})]}), io.StringIO()
            answer = fake.client.api

            def api(method, p, payload=None, fake=fake, answer=answer, boom=boom):
                if p.endswith("/egress"):  # the second write: the first one was applied
                    fake.client.sent.append((method, p, payload))
                    raise boom
                return answer(method, p, payload)
            fake.client.api = api
            with mock.patch.object(self.c, "_admin_call", lambda fake=fake: fake), redirect_stdout(out), \
                    mock.patch.object(self.c.sys, "argv", ["c", "--username", "u", *slot]), \
                    mock.patch.object(self.c.sys, "stdin", io.StringIO("pw\n")):
                try:
                    self.assertNotEqual(self.c.main(), 0)
                except KeyboardInterrupt:
                    pass
            self.assertEqual([s[:2] for s in fake.client.sent], [("PUT", f"{path}/search"), ("PUT", f"{path}/egress")])
            got = json.loads(out.getvalue())
            self.assertIsNone(got["sent"], boom)
            self.assertNoLeak(got)
        # the sign-in failed, whatever way: nothing of the op ran, and that is proof
        for fail in (FakeAdmin.Fail("tok3n"), ConnectionError("tok3n")):
            fake = FakeAdmin({})
            fake.login = mock.Mock(side_effect=fail)
            rc, got = self.run_main(slot, fake)
            self.assertNotEqual(rc, 0)
            self.assertEqual((got["sent"], fake.client.sent), (False, []), fail)
            self.assertNoLeak(got)


class SeqLease(FakeLease):
    """A Lease that changes (another holder, or an expiry) after `after` reads: between the window check and the
    write's own check."""

    def __init__(self, holder, exp, then, after=1):
        super().__init__(holder, exp)
        self.then, self.after, self.reads = then, after, 0

    def current(self):
        self.reads += 1
        if self.reads > self.after:
            self.holder, self.exp = self.then
        return super().current()


class TwoAWindow(unittest.TestCase):
    """relay-e2e-window.py's 2a commands: window binding, database ownership, the requests passed to the container."""

    def setUp(self):
        w = self.w = load("relay_e2e_window_2a", ROOT / "scripts" / "relay-e2e-window.py")
        self.t = w.call_tools()
        self.real_say = w.say
        self.calls, self.answers, self.emitted, self.said, self.order = [], {}, [], [], []
        self.rows = {W1: [owned(W1)]}
        self.archives = {A2: [archive_row()]}
        self.pins = {P1: [pin_row()]}
        self.held = []
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        Path(self.state, "workstation-id").write_text(WS_A + "\n")  # this workstation: bound_holder's tag
        quiet = redirect_stderr(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.end = time.time() + 600
        self.until = str(int(self.end - w.WRITE_MARGIN_S))  # what every write carries
        self.holder = bound_holder(self.end + w.CLEANUP_S)
        self.lease = FakeLease(self.holder, self.end + 30)
        self.wire(w)

    def wire(self, w):
        """The fakes, on this test's module or on a second copy of it (another process: its own lock handle, the same
        state directory: the lock and the state move together)."""
        w.STATE_DIR = Path(self.state)
        w.call_containers = lambda: []  # docker: no call container runs
        w.lease_tools = lambda: (None, None)
        w.admin_creds = lambda: {"username": "a", "password": "x"}

        def call(_user, _pw, *op, **_k):
            self.calls.append(op)
            self.order.append(("call", op[0]))
            a = self.answers.get(op[0], (0, {"op": op[0], "sent": True, "status": 200}))
            return a(op) if callable(a) else a
        w.call = call
        w.emit = self.emitted.append
        w.say = lambda obj: (self.said.append(obj), self.order.append(("say", obj["archiveId"])))
        w.worker_rows = lambda worker, **_k: self.rows.get(worker, [])
        w.session_link = lambda worker, inst: None  # the 2a tests are of legacy (non-durable) workers
        w.enumerate_sessions = lambda names: {"owned": [], "problems": []}
        w.held_session_slots = lambda names: set()
        w.archive_rows = lambda a: self.archives.get(a, [])
        w.pin_rows = lambda p: self.pins.get(p, [])
        w.archive_manual_pins = lambda a: self.held
        w.Lease = lambda *_: self.lease
        w.LOCK_POLL_S = 0.01
        return w

    def main(self, *argv):
        return self.w.main(["w", *argv])

    def captured(self, op):
        """capture-now's answer for the id it was given: a validated 200 (the container checked the view)."""
        return 0, {"op": "capture-now", "sent": True, "status": 200,
                   "capture": {"archiveId": self.arg(op, "--archive-id"), "outcome": "queued"}}

    def arg(self, op, flag):
        return op[op.index(flag) + 1]

    WRITES = (("capture-now", W1), ("pin", W1, A2), ("unpin", W1, A2, P1), ("remove", W1, "--wait-s", "0"),
              ("add", "ailab-k8s-4", "--slot", "1"), ("stop", "ailab-k8s-4", W1))
    READS = (("captures", W1), ("captures", W1, "--archive", A2), ("restore-preview", W1, "--archive", A2),
             ("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1))

    def test_no_open_window_or_no_bound_installation_sends_nothing(self):
        for holder in ("", "reaper-pod", f"close-xyz-{int(self.end)}",
                       f"window-abcdefabcdef-{int(self.end + self.w.CLEANUP_S)}",  # an older tool's: bound to nothing
                       bound_holder(self.end + self.w.CLEANUP_S, "deadbeef")):  # no pinned installation
            self.lease.holder = holder
            for argv in self.WRITES + self.READS:
                self.assertEqual(self.main(*argv), 7, (holder, argv))
        self.lease.holder, self.lease.exp = self.holder, time.time() - 1  # the Lease expired
        for argv in self.WRITES + self.READS:
            self.assertEqual(self.main(*argv), 7, argv)
        self.lease.holder, self.lease.exp = bound_holder(time.time() - 1 + self.w.CLEANUP_S), self.end  # past deadline
        for argv in self.WRITES + self.READS:
            self.assertEqual(self.main(*argv), 7, argv)
        self.assertEqual(self.calls, [])

    def test_a_lease_taken_over_or_expired_before_the_write_sends_nothing(self):
        other = self.holder.replace("abcdefabcdef", "abcdefab3456")  # another window, same installation and workstation
        for then in ((other, self.end + 30), (self.holder, time.time() - 1)):
            for argv in self.WRITES:
                self.lease = SeqLease(self.holder, self.end + 30, then)
                self.assertEqual(self.main(*argv), 7, (then, argv))
                self.assertIs(self.emitted[-1]["sent"], False, argv)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pending_captures(), {})  # a capture-now that sent nothing is not pending

    def test_each_write_carries_the_windows_deadline_less_the_margin_and_the_bound_cluster(self):
        self.answers["capture-now"] = self.captured
        for argv in self.WRITES:
            self.main(*argv)
        self.assertEqual([c[0] for c in self.calls], ["capture-now", "pin", "unpin", "remove-agent", "add-agent",
                                                      "stop-agent"])
        self.assertEqual(self.w.WRITE_MARGIN_S, 60)
        for op in self.calls:
            self.assertEqual((op[1], self.arg(op, "--until")), ("ailab-k8s-4", str(int(self.end) - 60)), op)
        self.calls.clear()
        for argv in self.READS[:3]:
            self.assertEqual(self.main(*argv), 0, argv)
        self.assertTrue(all("--until" not in op for op in self.calls))

    def test_less_than_the_margin_left_in_the_window_sends_no_write(self):
        self.lease.holder = bound_holder(time.time() + 59 + self.w.CLEANUP_S)  # the deadline is 59 s away
        for argv in self.WRITES:
            self.assertEqual(self.main(*argv), 7, argv)
            self.assertIs(self.emitted[-1]["sent"], False, argv)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pending_captures(), {})

    def test_a_write_without_until_never_starts_a_container(self):
        w = load("relay_e2e_window_until", ROOT / "scripts" / "relay-e2e-window.py")
        for op in (("add-agent", "ailab-k8s-4", "--operation-id", OP),
                   ("stop-agent", "ailab-k8s-4", W1, "--operation-id", OP),
                   ("capture-now", "ailab-k8s-4", W1, "--archive-id", A2), ("pin", "ailab-k8s-4", W1, A2),
                   ("unpin", "ailab-k8s-4", W1, A2, P1), ("remove-agent", "ailab-k8s-4", W1, "--operation-id", OP),
                   ("session-action", "ailab-k8s-4", W1, "--action", "suspend", "--operation-id", OP),
                   ("revoke-agent", "ailab-k8s-4", W1, "--operation-id", OP),
                   ("slot-access", "ailab-k8s-4", "1", "relay-only", "--operation-id", OP),
                   ("session-settings", "ailab-k8s-4", "--grace-seconds", "120", "--suspended-cap", "null"),
                   ("session-cap", "ailab-k8s-4", W1, "--seconds", "1")):
            with mock.patch.object(w.subprocess, "run") as run:
                rc, out = w.call("u", "pw", *op)
            self.assertEqual((rc, out["sent"], run.called), (2, False, False), op)
        self.assertEqual(set(self.t.WRITE_OPS), {"add-agent", "stop-agent", "capture-now", "pin", "unpin",
                                                 "remove-agent", "session-action", "revoke-agent", "slot-access",
                                                 "session-settings", "session-cap"})

    def test_add_and_stop_act_only_on_the_bound_installation(self):
        for argv in (("add", "ailab-k8s-3", "--slot", "1"), ("stop", "ailab-k8s-3", W1)):
            self.assertEqual(self.main(*argv), 2, argv)
        self.assertEqual(self.calls, [])

    def test_an_agent_relay_e2e_admin_did_not_add_is_refused(self):
        ops = (("capture-now", W1), ("captures", W1), ("restore-preview", W1, "--archive", A2), ("pin", W1, A2),
               ("unpin", W1, A2, P1), ("remove", W1), ("stop", "ailab-k8s-4", W1),
               ("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1))
        for rows in ([], [owned(W1, createdByAdmin=False)],  # the owner's agent on the same cluster
                     [owned(W1, otherStartJobs=True)], [owned(W1, installationId=K3)], [owned(W1, adminUsers=0)],
                     [owned(W1, adminUsers=2)], [owned(W1), owned(W1)], [owned(W1, createdByAdmin=None)]):
            self.rows[W1] = rows
            for argv in ops:
                self.assertEqual(self.main(*argv), 2, (rows, argv))
        self.assertEqual(self.calls, [])

    def test_a_previous_windows_agent_is_still_this_tools(self):
        # The database decides, not the window: an agent added in an earlier window (B2 restores across two) counts.
        self.lease.holder = bound_holder(self.end + self.w.CLEANUP_S).replace("abcdefabcdef", "abcdefab0f0f")
        self.assertEqual(self.main("captures", W1), 0)
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "2", "--restore-from", W1), 0)
        self.assertEqual([c[0] for c in self.calls], ["captures", "add-agent"])

    def test_another_workers_or_installations_archive_is_refused(self):
        for rows in ([archive_row(workerId=W2)], [archive_row(installationId=K3)], [archive_row(), archive_row()]):
            self.archives[A2] = rows
            for argv in (("restore-preview", W1, "--archive", A2), ("pin", W1, A2), ("unpin", W1, A2, P1),
                         ("captures", W1, "--archive", A2)):
                self.assertEqual(self.main(*argv), 2, (rows, argv))
        self.archives[A2] = []
        for argv in (("restore-preview", W1, "--archive", A2), ("pin", W1, A2), ("unpin", W1, A2, P1)):
            self.assertEqual(self.main(*argv), 2, argv)
        self.assertEqual(self.calls, [])

    def test_capture_now_prints_its_id_first_and_sends_exactly_one_capture(self):
        self.answers["capture-now"] = self.captured
        self.assertEqual(self.main("capture-now", W1), 0)
        (op,) = self.calls
        aid = self.arg(op, "--archive-id")
        self.assertTrue(self.w.UUID_RE.match(aid))
        self.assertEqual(self.order, [("say", aid), ("call", "capture-now")])  # printed before it was sent
        self.assertEqual(self.said, [{"op": "capture-now", "workerId": W1, "archiveId": aid, "dispatch": "next"}])
        self.assertEqual(self.w.pending_captures(), {})  # a definite answer
        self.assertEqual(self.main("capture-now", W1), 0)
        self.assertNotEqual(self.arg(self.calls[1], "--archive-id"), aid)  # the next capture is a new one
        out = io.StringIO()
        with redirect_stdout(out):
            self.real_say({"archiveId": aid})
        self.assertEqual(out.getvalue(), json.dumps({"archiveId": aid}) + "\n")  # one line

    AMBIGUOUS = ((1, {"op": "capture-now", "error": "timed out after 600s"}),  # the container timed out
                 (1, {"op": "capture-now", "sent": True, "error": "no answer (TimeoutError): ..."}),
                 (1, {"op": "capture-now", "sent": True, "status": 502}),
                 (1, {"op": "capture-now", "sent": True, "status": 503,
                      "error": {"code": "archives_unavailable"}}),  # a coded 5xx is still a 5xx
                 (1, {"op": "capture-now", "sent": True, "status": 408, "error": {"code": "unknown", "status": 408}}),
                 (1, {"op": "capture-now", "sent": True, "status": 429,  # the global limiter: no hub code
                      "error": {"code": "unknown", "status": 429}}),
                 (1, {"op": "capture-now", "sent": True, "status": 409, "error": {"code": "unknown", "status": 409}}),
                 (1, {"op": "capture-now", "sent": True, "status": 200}),  # a 200 without a valid view
                 (0, {"op": "capture-now", "sent": True, "status": 200,
                      "capture": {"archiveId": OP, "outcome": "queued"}}),  # another capture's
                 (4, {"op": "capture-now", "sent": True, "status": 200}),  # the sign-out unconfirmed, no view
                 (1, {"op": "capture-now", "sent": None, "error": "failed (RuntimeError): ..."}),
                 (1, {"op": "capture-now", "error": "no JSON result (exit 1)"}))

    def test_only_a_validated_answer_or_a_proving_refusal_settles_a_capture(self):
        settled = self.w.capture_settled
        ok = {"op": "capture-now", "sent": True, "status": 200, "capture": {"archiveId": A2, "outcome": "saved"}}
        self.assertTrue(settled(0, ok, A2, False))
        for resend in (False, True):  # a successful-looking rc 4 (the sign-out unconfirmed) never settles it
            self.assertFalse(settled(4, ok, A2, resend))
        self.assertFalse(settled(1, ok, A2, False))
        for cap in ({"archiveId": A2}, {"archiveId": A2, "outcome": None}, {"archiveId": A2, "outcome": "done"}):
            self.assertFalse(settled(0, dict(ok, capture=cap), A2, False), cap)  # the id matches, the outcome not
        for rc, out in self.AMBIGUOUS:
            out = dict(out, capture=dict(out["capture"], archiveId=OP)) if "capture" in out else out
            for resend in (False, True):
                self.assertFalse(settled(rc, out, A2, resend), (out, resend))

        def refused(st, code):
            return {"op": "capture-now", "sent": True, "status": st, "error": {"code": code}}
        for code in ("capture_not_running", "capture_unsupported", "capture_ending", "capture_busy"):
            self.assertTrue(settled(1, refused(409, code), A2, False), code)
            self.assertTrue(settled(1, refused(409, code), A2, True), code)  # thrown after the id's lookup
        for st, code in ((429, "rate_limited"), (403, "FORBIDDEN"), (401, "UNAUTHENTICATED"), (403, "ORIGIN_DENIED"),
                         (400, "REQUEST_FAILED")):
            self.assertTrue(settled(1, refused(st, code), A2, False), code)  # a fresh id: nothing was created
            self.assertFalse(settled(1, refused(st, code), A2, True), code)  # before the lookup: proves nothing
        self.assertFalse(settled(1, refused(429, "capture_busy"), A2, False))
        for st in (408, 500, 502, 503):  # whatever code it carries
            self.assertFalse(settled(1, refused(st, "capture_not_running"), A2, False), st)
        self.assertTrue(settled(1, {"op": "capture-now", "sent": False}, A2, False))  # never sent
        self.assertFalse(settled(1, {"op": "capture-now", "sent": False}, A2, True))  # an earlier send stays open

    def test_a_pin_unpin_or_remove_outcome_is_definite_only_when_known(self):
        d = self.w.definite
        self.assertTrue(d(1, {"sent": False}))
        self.assertTrue(d(0, {"sent": True, "status": 200}))
        self.assertTrue(d(1, {"sent": True, "status": 409, "error": {"code": "worker_conflict"}}))
        for rc, out in ((1, {"sent": True, "status": 200}), (1, {"sent": None, "status": 200}),
                        (4, {"sent": True, "status": 201}),  # the sign-out unconfirmed: not definite
                        (1, {"sent": True, "status": 408, "error": {"code": "worker_conflict"}}),
                        (1, {"sent": True, "status": 429, "error": {"code": "rate_limited"}}),
                        (1, {"sent": True, "status": 409, "error": {"code": "unknown", "status": 409}}),
                        (1, {"sent": True, "status": 409, "error": "not a refusal object"}),
                        (1, {"sent": True, "status": 503, "error": {"code": "archives_unavailable"}}),
                        (1, {"sent": True, "status": True}), (1, {"sent": True, "error": "timed out"})):
            self.assertFalse(d(rc, out), out)

    def kinds(self, start=0):
        return [c[0] for c in self.calls[start:]]

    def test_an_ambiguous_capture_now_is_queried_then_re_sent_with_the_same_id_never_a_new_one(self):
        for answer in self.AMBIGUOUS:
            self.calls.clear()
            self.said.clear()
            self.answers["capture-now"] = answer
            self.assertNotEqual(self.main("capture-now", W1), 0, answer)
            aid = self.arg(self.calls[0], "--archive-id")
            self.assertEqual(self.w.pending_captures(), {W1: aid}, answer)
            self.assertTrue(self.emitted[-1]["ambiguous"])
            # the next capture-now of that worker QUERIES that id first; the query proves nothing (the default
            # answer has no capture), so THAT id is re-sent; a still ambiguous answer keeps it
            self.assertNotEqual(self.main("capture-now", W1), 0)
            self.assertEqual(self.kinds(1), ["captures", "capture-now"])
            self.assertEqual(self.calls[1], ("captures", "ailab-k8s-4", W1, "--archive", aid))
            self.assertEqual(self.arg(self.calls[2], "--archive-id"), aid)
            self.assertEqual(self.said[-1], {"op": "capture-now", "workerId": W1, "archiveId": aid,
                                             "dispatch": "next", "resend": True})
            self.assertEqual(self.w.pending_captures(), {W1: aid})
            # a definite answer for it settles it; the capture-now after that makes a new id, with no query
            self.answers["capture-now"] = self.captured
            self.assertEqual(self.main("capture-now", W1), 0)
            self.assertEqual(self.kinds(3), ["captures", "capture-now"])
            self.assertEqual((self.arg(self.calls[4], "--archive-id"), self.emitted[-1]["resend"]), (aid, True))
            self.assertEqual(self.w.pending_captures(), {})
            self.assertEqual(self.main("capture-now", W1), 0)
            self.assertEqual(self.kinds(5), ["capture-now"])
            self.assertNotEqual(self.arg(self.calls[5], "--archive-id"), aid)

    def test_a_capture_that_failed_before_its_container_started_is_not_pending(self):
        """Its id is recorded before the credentials are read: a failure there is proof that a FRESH id was never sent; an
        earlier id, sent before, stays pending."""
        creds = self.w.admin_creds
        self.w.admin_creds = mock.Mock(side_effect=self.w.ToolFailed("relay-e2e-window: bao timed out after 120s"))
        self.assertNotEqual(self.main("capture-now", W1), 0)
        self.assertEqual((self.w.pending_captures(), self.calls, self.emitted[-1]["sent"]), ({}, [], False))
        self.w.admin_creds = creds
        aid = self.pending_capture()
        self.w.admin_creds = mock.Mock(side_effect=[creds(), self.w.ToolFailed("bao")])  # the query's, then the write's
        self.assertNotEqual(self.main("capture-now", W1), 0)
        self.assertEqual((self.w.pending_captures(), self.kinds(0), self.emitted[-1]["sent"]), ({W1: aid}, ["captures"], False))

    def pending_capture(self):
        """A capture-now whose answer was ambiguous: its id stays pending."""
        self.calls.clear()
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.main("capture-now", W1)
        self.calls.clear()
        return self.w.pending_captures()[W1]

    def got(self, outcome="saved", rc=0, **extra):
        """The single-capture GET's answer for the id it was asked about."""
        def answer(op):
            cap = {"archiveId": self.arg(op, "--archive"), **({} if outcome is ... else {"outcome": outcome})}
            return rc, {"op": "captures", "status": 200, "capture": cap, **extra}
        return answer

    def test_a_pending_capture_the_query_confirms_is_settled_and_nothing_is_sent(self):
        aid = self.pending_capture()
        self.answers["captures"] = self.got("saved")
        self.answers["capture-now"] = self.captured  # never called
        self.assertEqual(self.main("capture-now", W1), 0)
        self.assertEqual(self.kinds(), ["captures"])
        self.assertFalse([s for s in self.said if s.get("resend")])  # no re-send announced, none sent
        self.assertEqual((self.emitted[-1]["resolved"], self.emitted[-1]["sent"], self.emitted[-1]["query"],
                          self.emitted[-1]["archiveId"]), (True, False, "exists", aid))
        self.assertEqual(self.w.pending_captures(), {})

    def test_a_pending_capture_the_query_proves_absent_is_re_sent_with_its_own_id(self):
        aid = self.pending_capture()
        self.answers["captures"] = (1, {"op": "captures", "status": 404, "error": {"code": "REQUEST_FAILED"}})
        self.answers["capture-now"] = self.captured
        self.assertEqual(self.main("capture-now", W1), 0)
        self.assertEqual(self.kinds(), ["captures", "capture-now"])
        self.assertEqual(self.arg(self.calls[1], "--archive-id"), aid)
        self.assertEqual(self.w.pending_captures(), {})

    def test_a_refused_query_sends_nothing_and_keeps_the_id_pending(self):
        aid = self.pending_capture()
        for st, code in ((403, "FORBIDDEN"), (401, "UNAUTHENTICATED"), (400, "REQUEST_FAILED")):
            self.calls.clear()
            self.answers["captures"] = (1, {"op": "captures", "status": st, "error": {"code": code}})
            self.assertEqual(self.main("capture-now", W1), 1)
            self.assertEqual(self.kinds(), ["captures"])
            self.assertTrue(self.emitted[-1]["pending"])
            self.assertEqual(self.w.pending_captures(), {W1: aid})

    def test_an_ambiguous_query_re_sends_the_same_id(self):
        aid = self.pending_capture()
        self.answers["capture-now"] = self.AMBIGUOUS[0]  # the re-send stays ambiguous: the id stays pending
        for answer in ((1, {"op": "captures", "error": "timed out after 600s"}),
                       (1, {"op": "captures", "status": 502, "error": {"code": "unknown", "status": 502}}),
                       (1, {"op": "captures", "status": 408, "error": {"code": "unknown", "status": 408}}),
                       (1, {"op": "captures", "status": 429, "error": {"code": "rate_limited"}}),
                       self.got(outcome=..., rc=1, error="the answer has no known outcome"),  # no outcome
                       self.got(outcome="done", rc=1),  # an unknown outcome
                       self.got(outcome=None, rc=0),  # a container that let it through
                       self.got("saved", rc=4)):  # a valid answer, the sign-out unconfirmed: not a confirmation
            self.calls.clear()
            self.answers["captures"] = answer
            self.assertNotEqual(self.main("capture-now", W1), 0)
            self.assertEqual(self.kinds(), ["captures", "capture-now"])
            self.assertEqual(self.arg(self.calls[1], "--archive-id"), aid)
            self.assertEqual(self.w.pending_captures(), {W1: aid})

    def test_a_successful_looking_rc_4_or_an_outcome_less_answer_keeps_the_reservation(self):
        def answer(rc, outcome):
            def a(op):
                cap = {"archiveId": self.arg(op, "--archive-id"), **({} if outcome is ... else {"outcome": outcome})}
                return rc, {"op": "capture-now", "sent": True, "status": 200, "capture": cap}
            return a
        for rc, outcome in ((4, "queued"), (0, ...), (0, None), (0, "done"), (1, ...)):
            self.w.clear_pending(W1, self.w.pending_captures().get(W1, ""))
            self.calls.clear()
            self.answers["capture-now"] = answer(rc, outcome)
            self.assertNotEqual(self.main("capture-now", W1), 0, (rc, outcome))
            self.assertEqual(self.w.pending_captures(), {W1: self.arg(self.calls[0], "--archive-id")}, (rc, outcome))
            self.assertTrue(self.emitted[-1]["ambiguous"])

    def test_a_re_sent_id_refused_before_the_hubs_lookup_stays_pending(self):
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.main("capture-now", W1)
        aid = self.arg(self.calls[0], "--archive-id")
        self.answers["capture-now"] = (1, {"op": "capture-now", "sent": True, "status": 429,
                                           "error": {"code": "rate_limited"}})  # the worker mutex, maybe
        self.main("capture-now", W1)
        self.assertEqual(self.w.pending_captures(), {W1: aid})
        self.answers["capture-now"] = (1, {"op": "capture-now", "sent": True, "status": 409,
                                           "error": {"code": "capture_not_running"}})  # after it: the id is absent
        self.main("capture-now", W1)
        self.assertEqual(self.w.pending_captures(), {})

    def test_an_empty_database_read_is_no_proof_the_capture_never_arrived(self):
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.main("capture-now", W1)
        aid = self.arg(self.calls[0], "--archive-id")
        # the first lookup finds nothing: it stays pending (the request may still be in flight)
        self.assertEqual(self.main("captures", W1, "--archive", aid), 1)
        self.assertEqual(self.emitted[-1], {"op": "captures", "workerId": W1, "archiveId": aid, "found": False,
                                            "pending": True})
        self.assertEqual((self.w.pending_captures(), len(self.calls)), ({W1: aid}, 1))
        # then the archive appears: the hub's validated answer for that id settles it
        self.archives[aid] = [archive_row(state="sealing", streamSha256="tok3n")]
        self.answers["captures"] = (0, {"op": "captures", "status": 200,
                                        "capture": {"archiveId": aid, "outcome": "sealing"}})
        self.assertEqual(self.main("captures", W1, "--archive", aid), 0)
        self.assertEqual(self.calls[-1], ("captures", "ailab-k8s-4", W1, "--archive", aid))
        self.assertEqual(self.emitted[-1]["row"], {"state": "sealing", "reason": "on-demand", "storedBytes": 3000,
                                                   "streamBytes": 4096, "streamSha256": None})
        self.assertEqual(self.w.pending_captures(), {})

    def test_a_row_without_the_hubs_validated_answer_stays_pending(self):
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.main("capture-now", W1)
        aid = self.arg(self.calls[0], "--archive-id")
        self.archives[aid] = [archive_row()]
        for answer in ((1, {"op": "captures", "status": 502, "error": {"code": "unknown", "status": 502}}),
                       (1, {"op": "captures", "status": 200, "capture": {"archiveId": OP}}),
                       (1, {"op": "captures", "error": "timed out after 600s"}),
                       (0, {"op": "captures", "status": 200, "capture": {"archiveId": aid}}),  # no outcome
                       (0, {"op": "captures", "status": 200, "capture": {"archiveId": aid, "outcome": "done"}}),
                       (4, {"op": "captures", "status": 200, "capture": {"archiveId": aid, "outcome": "saved"}})):
            self.answers["captures"] = answer
            self.main("captures", W1, "--archive", aid)
            self.assertTrue(self.emitted[-1]["pending"], answer)
            self.assertEqual(self.w.pending_captures(), {W1: aid}, answer)

    def test_capture_now_aborts_before_dispatch_when_its_id_cannot_be_printed(self):
        self.w.say = self.real_say

        class Broken(io.StringIO):
            def write(self, s):
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")
        with mock.patch.object(self.w.sys, "stdout", Broken()):
            self.assertEqual(self.main("capture-now", W1), 1)
        self.assertEqual((self.calls, self.w.pending_captures()), ([], {}))  # nothing sent, no reservation left
        # a pending id whose re-send cannot be printed is not sent either, and stays pending
        self.w.say = lambda obj: None
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.main("capture-now", W1)
        aid = self.arg(self.calls[0], "--archive-id")
        self.w.say = self.real_say
        with mock.patch.object(self.w.sys, "stdout", Broken()):
            self.assertEqual(self.main("capture-now", W1), 1)
        # the query ran (it sends nothing); the re-send was not dispatched
        self.assertEqual((self.kinds(), self.w.pending_captures()), (["capture-now", "captures"], {W1: aid}))

    def test_an_unreadable_or_malformed_state_fails_closed(self):
        for text in ("{not json", "[]", json.dumps({"pendingCaptures": {W1: "tok3n"}, "previews": {}}),
                     json.dumps({"pendingCaptures": {}, "previews": {"k": ["nope"]}})):
            Path(self.state, self.w.STATE_FILE).write_text(text)
            with self.assertRaises(SystemExit) as e:
                self.main("capture-now", W1)
            self.assertNotIn("tok3n", str(e.exception.code))
        self.assertEqual(self.calls, [])

    def test_an_earlier_drafts_pending_file_is_refused_not_imported(self):
        legacy = Path(self.state, self.w.LEGACY_PENDING_FILE)
        legacy.write_text(json.dumps({W1: A2}))
        for argv in (("capture-now", W1), ("captures", W1, "--archive", A2)):
            with self.assertRaises(SystemExit) as e:
                self.main(*argv)
            self.assertIn("earlier draft", str(e.exception.code))
            self.assertIn("delete it", str(e.exception.code))
            if argv[0] == "capture-now":
                self.assertEqual(self.calls, [])  # nothing sent
        self.assertEqual(legacy.read_text(), json.dumps({W1: A2}))  # left as is
        self.assertFalse(Path(self.state, self.w.STATE_FILE).exists())  # and nothing imported
        legacy.unlink()
        self.answers["capture-now"] = self.captured
        self.assertEqual(self.main("capture-now", W1), 0)

    def other_process(self):
        """A second copy of the window module: another process on this workstation (its own lock handle)."""
        return self.wire(load("relay_e2e_window_2a_other", ROOT / "scripts" / "relay-e2e-window.py"))

    def test_two_concurrent_capture_nows_dispatch_once_and_lose_no_record(self):
        other = self.other_process()
        entered, release, rcs = threading.Event(), threading.Event(), []

        def slow(op):
            entered.set()
            release.wait(10)
            return self.AMBIGUOUS[0]  # ambiguous: its record must survive
        self.answers["capture-now"] = slow
        t = threading.Thread(target=lambda: rcs.append(self.main("capture-now", W1)))
        t.start()
        self.assertTrue(entered.wait(10))
        # while the first runs (holding the workstation lock): the same worker, and another one, refuse at once
        self.rows[W2] = [owned(W2)]
        self.assertEqual(other.main(["w", "capture-now", W1]), 7)
        self.assertEqual(other.main(["w", "capture-now", W2]), 7)
        release.set()
        t.join(10)
        self.assertEqual((rcs, len(self.calls)), ([1], 1))  # one dispatch
        aid = self.arg(self.calls[0], "--archive-id")
        self.assertEqual(self.w.pending_captures(), {W1: aid})
        # then the other worker's ambiguous capture, from the other process: both records persist
        self.answers["capture-now"] = self.AMBIGUOUS[0]
        self.assertEqual(other.main(["w", "capture-now", W2]), 1)
        self.assertEqual(self.w.pending_captures(), {W1: aid, W2: self.arg(self.calls[1], "--archive-id")})

    def test_every_window_command_refuses_at_once_while_another_holds_the_lock(self):
        other = self.other_process()
        called = []
        self.w.revoke_all = lambda: called.append("revoke") or 0
        with other.workstation_lock():
            for argv in (*self.WRITES, *self.READS[:3], ("restore-preview", W1, "--archive", A2),
                         ("slot", "ailab-k8s-4", "1", "relay-only")):
                start = time.monotonic()
                self.assertEqual(self.main(*argv), 7, argv)
                self.assertLess(time.monotonic() - start, 10, argv)  # no wait
            self.assertEqual(self.w.open_window("0.24.0", 30), 7)
            self.assertEqual(self.w.revise_in_window("ailab-k8s-4", "current", "0.24.0", None, True), 7)
            self.assertEqual(self.main("revoke"), 0)  # the emergency path never waits for it
        self.assertEqual((self.calls, self.said, called), ([], [], ["revoke"]))
        self.assertEqual(self.w.pending_captures(), {})

    def test_concurrent_state_writes_from_two_processes_lose_nothing(self):
        other = self.other_process()
        pairs = [(str(uuid.uuid4()), str(uuid.uuid4())) for _ in range(40)]
        threads = [threading.Thread(target=lambda m=m, ps=ps: [m.set_pending(*p) for p in ps])
                   for m, ps in ((self.w, pairs[:20]), (other, pairs[20:]))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(self.w.pending_captures(), dict(pairs))

    def other_workstation(self):
        """Workstation B: its own state directory and workstation id (WS_B), its own docker inventory (none runs), and
        the SAME Lease as this test's workstation A. Anything B would do past a refusal is recorded in b_events."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        Path(d, "workstation-id").write_text(WS_B + "\n")
        b = load("relay_e2e_window_2a_ws_b", ROOT / "scripts" / "relay-e2e-window.py")
        self.b_events = ev = []
        b.STATE_DIR = Path(d)
        b.call_containers = lambda: ev.append(("docker ps",)) or []
        b.run = lambda args, *a, **k: ev.append(("run", args[:2])) or b""
        b.lease_tools = lambda: (None, None)
        b.Lease = lambda *_: self.lease
        b.LOCK_POLL_S = 0.01
        for name in ("preflight", "admin_creds", "grant", "revoke", "end_sso", "undone_agents", "worker_rows",
                     "archive_rows", "pin_rows", "call", "counts", "role_of", "admin_edited_slots",
                     "admin_manual_pins"):
            setattr(b, name, lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(f"B ran {_n}")))
        return b

    def test_a_second_workstation_never_reads_past_or_takes_a_live_windows_lease(self):
        b = self.other_workstation()
        entered, release, rcs, sent = threading.Event(), threading.Event(), [], []

        def paused(op):  # A's write container: A passed its final host check (still_bound), the write is next
            entered.set()
            release.wait(10)
            sent.append((time.time(), int(self.arg(op, "--until"))))
            return self.captured(op)
        self.answers["capture-now"] = paused
        t = threading.Thread(target=lambda: rcs.append(self.main("capture-now", W1)))
        t.start()
        self.addCleanup(t.join, 10)  # (LIFO: released first) a failed assertion leaves no thread behind
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(10))
        before = (self.lease.holder, self.lease.exp, self.lease.taken)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(b.close_window(), 7)  # refused before anything: no docker, no revoke, no take
            self.assertEqual(b.open_window("0.24.0", 30, add=False), 7)
            self.assertEqual(b.revise_in_window("ailab-k8s-4", "current", "0.24.0", None, True), 7)
            for argv in self.WRITES + self.READS:
                self.assertEqual(b.main(["w", *argv]), 7, argv)
        self.assertEqual((self.lease.holder, self.lease.exp, self.lease.taken), before)  # the Lease untouched
        self.assertEqual([e for e in self.b_events if e != ("docker ps",)], [])  # B sent and took nothing
        self.assertIn("workstation abcdefab, not this workstation (12345678)", err.getvalue())
        release.set()
        t.join(10)
        self.assertEqual(rcs, [0])  # A's write went through
        (at, until), = sent
        self.assertLess(at, until)  # within its deadline
        self.assertLessEqual(until, self.end - self.w.WRITE_MARGIN_S + 1)
        self.assertEqual(self.w.pending_captures(), {})

    def test_another_workstations_or_an_untagged_holder_is_refused_even_expired(self):
        b = self.other_workstation()
        w = self.w
        w.drain_calls = lambda *a, **k: self.fail("drain before the Lease check")
        w.preflight = lambda *a: self.fail("preflight past a foreign holder")
        untagged = (f"window-abcdefabcdef-{int(self.end + w.CLEANUP_S)}",  # an older tool's, bound to nothing
                    f"window-cc741145-{int(self.end + w.CLEANUP_S)}", f"close-abcdef-{int(self.end)}")
        cases = [(b, self.holder), (b, close_holder(self.end)),  # A's, seen from B
                 (w, bound_holder(self.end + w.CLEANUP_S).replace("abcdefab", "12345678")),  # B's, seen from A
                 (w, close_holder(self.end, "12345678"))] + [(m, h) for h in untagged for m in (w, b)]
        for m, holder in cases:
            for exp in (self.end + 30, time.time() - 5):  # live, and expired
                self.lease = FakeLease(holder, exp)
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(m.close_window(), 7, (holder, exp))
                    self.assertEqual(m.open_window("0.24.0", 30, add=False), 7, (holder, exp))
                    self.assertEqual(m.main(["w", "pin", W1, A2]), 7, (holder, exp))
                self.assertEqual((self.lease.holder, self.lease.taken), (holder, None), (holder, exp))
                self.assertIn(f"kubectl --context admin@ai -n relay delete lease {w.LEASE}", err.getvalue())
        self.assertEqual(self.calls, [])

    def test_this_workstations_holders_carry_its_tag(self):
        w = self.w
        for name in ("grant", "revoke"):
            setattr(w, name, lambda *a, **k: None)
        w.counts = w.role_of = lambda *a: ""
        w.preflight = lambda *a: {}
        self.lease = FakeLease("", 0)
        self.assertEqual(w.open_window("0.24.0", 30, add=False), 0)
        opened = self.lease.holder
        self.assertRegex(opened, r"^window-cc741145-abcdefab[0-9a-f]{4}-\d+$")
        self.assertEqual((w.holder_workstation(opened), w.holder_cluster(opened)), ("abcdefab", "ailab-k8s-4"))
        self.lease.holder, self.lease.exp = "reaper-pod", time.time() - 5  # the reaper's, expired: not foreign
        w.undone_agents = w.admin_edited_slots = w.admin_manual_pins = lambda: []
        w.end_sso = lambda uid: None
        w.revoke = lambda s: w.REVOKED
        self.assertEqual(w.close_window(), 0)
        self.assertRegex(self.lease.taken[0], r"^close-abcdefab[0-9a-f]{4}-\d+$")

    def test_the_lease_take_itself_never_takes_another_workstations_holder(self):
        w = load("relay_e2e_window_take", ROOT / "scripts" / "relay-e2e-window.py")  # the real Lease class

        class Ros:
            def __init__(self, holder):
                self.cur = {"metadata": {"resourceVersion": "7"}, "h": holder}

            def _lease_get(self, o):
                return self.cur

            def _lease_holder(self, cur):
                return cur["h"]

            def _lease_exp(self, cur):
                return time.time() - 5

            def _lease_expired(self, cur, now):
                return True

            def _lease_doc(self, *a):
                return b"{}"

        class O:
            def __init__(self):
                self.calls = []

            def kubectl(self, args, stdin=None, timeout=60):
                self.calls.append(args[0])
        me = bound_holder(time.time() + 2000)
        for holder, takes in ((bound_holder(1).replace("abcdefab", "12345678"), False),
                              (close_holder(1, "12345678"), False), ("window-abcdefabcdef-1", False),
                              (bound_holder(1), True), (close_holder(1), True), ("reaper-pod", True)):
            o = O()
            w.Lease(Ros(holder), o).take(me, time.time() + 600, adopt_window=True)
            self.assertEqual(o.calls, ["replace"] if takes else [], holder)  # an expired holder: replaced, if ours

    def test_the_workstation_id_is_made_once_0600_and_fails_closed(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        m = load("relay_e2e_window_wsid", ROOT / "scripts" / "relay-e2e-window.py", raw=True)
        m.STATE_DIR = d
        tag = m.workstation_tag()
        raw = (d / m.WORKSTATION_FILE).read_text().strip()
        self.assertRegex(raw, r"^[0-9a-f]{16}$")
        self.assertEqual(tag, raw[:8])
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(d / m.WORKSTATION_FILE).st_mode), 0o600)
        other = load("relay_e2e_window_wsid_2", ROOT / "scripts" / "relay-e2e-window.py", raw=True)
        other.STATE_DIR = d
        self.assertEqual(other.workstation_tag(), tag)  # the same id, every command
        self.assertEqual(sorted(os.listdir(d)), sorted([m.LOCK_FILE, m.WORKSTATION_FILE]))  # no temp file left
        for bad in ("", "xyz", raw.upper(), raw + "0"):
            (d / m.WORKSTATION_FILE).write_text(bad)
            with self.assertRaises(SystemExit):
                m.workstation_tag()
            self.assertEqual((d / m.WORKSTATION_FILE).read_text(), bad)  # never replaced by a new id

    def preview_answer(self, **kw):
        view = self.t.preview_view(hub_preview(**kw), K4, W1, A2, "native")
        return (1 if view["blocking"] else 0), {"op": "restore-preview", "status": 200, "preview": view}

    def test_restore_preview_writes_the_view_for_add_to_a_new_file(self):
        self.answers["restore-preview"] = self.preview_answer()
        path = os.path.join(self.state, "pv.json")
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 0)
        self.assertEqual(self.calls, [("restore-preview", "ailab-k8s-4", W1, "--archive", A2, "--mode", "native")])
        doc = json.loads(Path(path).read_text())
        self.assertEqual(doc, self.answers["restore-preview"][1]["preview"])
        self.assertEqual((doc["installationId"], doc["workerId"], set(doc["selection"])),
                         (K4, W1, set(self.t.SELECTION_KEYS)))
        self.assertEqual(self.emitted[-1]["out"], "written")
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with self.assertRaises(SystemExit):  # an existing --out is refused before anything is asked
            self.main("restore-preview", W1, "--archive", A2, "--out", path)
        self.assertEqual(len(self.calls), 1)

    def test_a_blocked_or_non_revalidating_preview_writes_no_file(self):
        for i, answer in enumerate((self.preview_answer(prepares=False),
                                    (0, {"op": "restore-preview", "status": 200, "preview": {"installationId": K4}}))):
            path = os.path.join(self.state, f"pv-{i}.json")
            self.answers["restore-preview"] = answer
            self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 1)
            self.assertFalse(os.path.exists(path))

    def write_preview(self, doc, name, record=True):
        """FILE, its sha256 recorded (as restore-preview --out records it) unless record is False."""
        path = os.path.join(self.state, name)
        Path(path).write_text(json.dumps(doc))
        if record and isinstance(doc, dict):
            self.w.record_preview(self.w.preview_key(K4, W1, doc.get("archiveId")),
                                  hashlib.sha256(Path(path).read_bytes()).hexdigest())
        return path

    def test_add_takes_only_a_file_restore_preview_wrote_and_recorded(self):
        self.answers["restore-preview"] = self.preview_answer()
        path = os.path.join(self.state, "pv.json")
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 0)
        key = self.w.preview_key(K4, W1, A2)
        self.assertEqual(self.w.read_state()["previews"][key], [hashlib.sha256(Path(path).read_bytes()).hexdigest()])
        good = json.loads(Path(path).read_text())
        # a valid mode-to-mode edit: the files-only view of the same answer re-validates to itself, so only its
        # unrecorded digest refuses it (the container's fresh files-only preview would equal it)
        files_only = self.t.preview_view({k: good[k] for k in self.w.PREVIEW_BODY_KEYS}, K4, W1, A2, "files-only",
                                         digested=True)
        self.assertIsNone(self.t.preview_file_refusal(files_only, K4, W1))
        add = ("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1, "--preview")
        for doc, name in ((files_only, "edited.json"), (good, "copy.json")):  # the same view, other bytes
            raw = json.dumps(doc, indent=2).encode()
            p = os.path.join(self.state, name)
            Path(p).write_bytes(raw)
            self.assertEqual(self.main(*add, p), 2, name)
        orig = Path(path).read_bytes()
        Path(path).write_bytes(orig.replace(b'"native"', b'"files-only"'))  # edited in place
        self.assertEqual(self.main(*add, path), 2)
        # another worker's or installation's record does not admit it either
        p = self.write_preview(good, "elsewhere.json", record=False)
        self.w.record_preview(self.w.preview_key(K3, W1, A2), hashlib.sha256(Path(p).read_bytes()).hexdigest())
        self.w.record_preview(self.w.preview_key(K4, W2, A2), hashlib.sha256(Path(p).read_bytes()).hexdigest())
        self.assertEqual(self.main(*add, p), 2)
        self.assertEqual([c[0] for c in self.calls], ["restore-preview"])  # nothing sent
        # the file as written passes (restore it, byte for byte)
        Path(path).write_bytes(orig)
        self.assertEqual(self.main(*add, path), 0)
        self.assertEqual((self.calls[-1][0], self.arg(self.calls[-1], "--restore-mode")), ("add-agent", "native"))

    def test_restore_preview_prints_only_the_view_this_host_rebuilt(self):
        code, ans = self.preview_answer()
        leaky = dict(ans["preview"], note="https://evil.example?code=tok3n")
        self.answers["restore-preview"] = (code, dict(ans, preview=leaky))
        path = os.path.join(self.state, "pv-leaky.json")
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 1)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.emitted[-1]["preview"], ans["preview"])
        self.assertNotIn("evil", json.dumps(self.emitted[-1]))
        # a raw (not digested) session id or path in what the container answered: refused here too, never printed
        # or written
        for field, raw in (("sessionId", RELAY_CRED), ("sessionPath", f"harness/pi/sessions/{RELAY_CRED}.jsonl")):
            sel = json.loads(json.dumps(ans["preview"]["selection"]))
            sel["recovery"][field] = raw
            self.answers["restore-preview"] = (0, dict(ans, preview=dict(ans["preview"], selection=sel)))
            path = os.path.join(self.state, f"pv-raw-{field}.json")
            self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 1)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(self.emitted[-1]["preview"]["blocking"][0], "selection_malformed")
            for part in (RELAY_CRED, *RELAY_CRED.split("_")):
                self.assertNotIn(part, json.dumps(self.emitted[-1]))
        self.assertEqual(self.w.read_state()["previews"], {})

    def test_a_relay_credential_shaped_session_id_reaches_the_out_file_only_as_its_digest(self):
        rec = hub_selection()["recovery"]
        recovery = dict(rec, sessionId=RELAY_CRED, sessionPath=f"harness/pi/sessions/{RELAY_CRED}/{RELAY_CRED}.jsonl")
        self.answers["restore-preview"] = self.preview_answer(selection=hub_selection(recovery=recovery))
        path = os.path.join(self.state, "pv-cred.json")
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 0)
        for text in (Path(path).read_text(), json.dumps(self.emitted)):
            for part in (RELAY_CRED, *RELAY_CRED.split("_")):
                self.assertNotIn(part, text)
        doc = json.loads(Path(path).read_text())
        self.assertEqual(doc["selection"]["recovery"]["sessionId"],
                         "sha256:" + hashlib.sha256(RELAY_CRED.encode()).hexdigest()[:12])
        self.assertRegex(doc["selection"]["recovery"]["sessionPath"], r"^sha256:[0-9a-f]{12}$")
        # and add takes that file (it re-validates as digests)
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1, "--preview", path), 0)
        self.assertEqual(self.calls[-1][0], "add-agent")

    def test_a_malformed_selection_the_container_dropped_keeps_its_reason(self):
        body = hub_preview(selection=hub_selection(extra=1))
        view = self.t.preview_view(body, K4, W1, A2, "native")
        self.assertEqual((view["selection"], view["blocking"]), (None, ["selection_malformed"]))
        self.answers["restore-preview"] = (1, {"op": "restore-preview", "status": 200, "preview": view})
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2), 1)
        self.assertEqual(self.emitted[-1]["preview"]["blocking"], ["selection_malformed"])  # not no_selection
        self.assertNotIn("error", self.emitted[-1])  # the view rebuilt to itself
        # a genuinely absent selection stays no_selection
        view = self.t.preview_view(hub_preview(selection=None), K4, W1, A2, "native")
        self.answers["restore-preview"] = (1, {"op": "restore-preview", "status": 200, "preview": view})
        self.main("restore-preview", W1, "--archive", A2)
        self.assertIn("no_selection", self.emitted[-1]["preview"]["blocking"])

    def test_preview_records_are_bounded(self):
        key = self.w.preview_key(K4, W1, A2)
        for i in range(self.w.PREVIEWS_KEPT + 5):
            self.w.record_preview(key, hashlib.sha256(str(i).encode()).hexdigest())
        kept = self.w.read_state()["previews"][key]
        self.assertEqual(len(kept), self.w.PREVIEWS_KEPT)
        self.assertEqual(kept[-1], hashlib.sha256(str(self.w.PREVIEWS_KEPT + 4).encode()).hexdigest())

    def test_add_with_a_preview_passes_the_files_selection_under_its_own_operation_id(self):
        doc = self.preview_answer()[1]["preview"]
        path = self.write_preview(doc, "pv.json")
        base = ("add", "ailab-k8s-4", "--slot", "1")
        for argv in (base, base + ("--restore-from", W1), base + ("--restore-from", W1, "--preview", path),
                     base + ("--restore-from", W1, "--preview", path)):
            self.assertEqual(self.main(*argv), 0, argv)
        ids = [self.arg(c, "--operation-id") for c in self.calls]
        ns, h = self.w.NS, self.holder
        self.assertEqual(ids[0], str(uuid.uuid5(ns, f"{h}/add/ailab-k8s-4/1")))  # unchanged
        self.assertEqual(ids[1], str(uuid.uuid5(ns, f"{h}/add/ailab-k8s-4/1/restore/{W1}")))  # legacy: unchanged
        self.assertEqual(ids[2], str(uuid.uuid5(ns, f"{h}/add/ailab-k8s-4/1/restore/{W1}/archive/{A2}/sha256/"
                                                    f"{SEL_SHA}/mode/native")))
        self.assertEqual(ids[2], ids[3])  # a retry replays
        op = self.calls[2]
        self.assertEqual(tuple(self.arg(op, f) for f in ("--restore-from", "--restore-archive", "--restore-sha256",
                                                          "--restore-omissions", "--restore-mode", "--preview-digest",
                                                          "--until")),
                         (W1, A2, SEL_SHA, OMIT, "native", self.t.view_digest(doc), self.until))
        self.assertNotIn("--restore-archive", self.calls[1])

    def test_add_refuses_an_edited_blocked_or_foreign_preview_and_sends_nothing(self):
        good = self.preview_answer()[1]["preview"]

        def edited(**kw):
            d = json.loads(json.dumps(good))
            d.update(kw)
            return d
        add = ("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1, "--preview")
        docs = (edited(selection=dict(good["selection"], bytes=5)), edited(note=1), edited(workerId=W2),
                edited(installationId=K3), self.preview_answer(prepares=False)[1]["preview"],
                edited(blocking=["not_prepared"]), {k: v for k, v in good.items() if k != "acceptedOmissions"})
        for i, doc in enumerate(docs):
            self.assertEqual(self.main(*add, self.write_preview(doc, f"bad-{i}.json")), 2, doc)
        for i, raw in enumerate((b"not json", b"[" * (70 << 10))):
            path = os.path.join(self.state, f"raw-{i}.json")
            Path(path).write_bytes(raw)
            self.assertEqual(self.main(*add, path), 2)
        self.assertEqual(self.main(*add, os.path.join(self.state, "missing.json")), 2)
        self.archives[A2] = [archive_row(workerId=W2)]  # FILE's archive is not that worker's
        self.assertEqual(self.main(*add, self.write_preview(good, "good.json")), 2)
        self.assertEqual(self.calls, [])
        with self.assertRaises(SystemExit):
            self.main("add", "ailab-k8s-4", "--slot", "1", "--preview", self.write_preview(good, "g2.json"))

    def test_a_stale_preview_names_the_fields_the_hub_changed(self):
        good = self.preview_answer()[1]["preview"]
        fresh = self.t.preview_view(hub_preview(selection=hub_selection(sha256="d" * 64)), K4, W1, A2, "native")
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "preview": fresh,
                                         "error": "the hub's selection differs from FILE (stale or edited)"})
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1", "--restore-from", W1, "--preview",
                                   self.write_preview(good, "pv.json")), 1)
        self.assertEqual(self.emitted[-1]["differs"], ["selection"])

    def test_add_passes_a_capture_interval_in_range_only(self):
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1", "--capture-interval-s", "900"), 0)
        self.assertEqual(self.arg(self.calls[0], "--capture-interval-s"), "900")
        for bad in ("899", "2147483648"):
            with self.assertRaises(SystemExit):
                self.main("add", "ailab-k8s-4", "--slot", "1", "--capture-interval-s", bad)
        self.assertEqual(len(self.calls), 1)

    def test_pin_reads_the_database_before_it_sends(self):
        self.held = [{"pinId": P1, "createdByAdmin": True}]  # this account's manual pin is there: the answer
        self.assertEqual(self.main("pin", W1, A2), 0)
        self.assertEqual((self.calls, self.emitted[-1]["pin"], self.emitted[-1]["sent"]),
                         ([], {"id": P1, "kind": "manual"}, False))
        self.held = [{"pinId": P1, "createdByAdmin": False}]  # another account's: the hub would answer with it
        self.assertEqual(self.main("pin", W1, A2), 2)
        self.assertEqual(self.calls, [])
        self.held = []
        self.answers["pin"] = (0, {"op": "pin", "sent": True, "status": 200, "pin": {"id": P1, "kind": "manual"}})
        self.assertEqual(self.main("pin", W1, A2), 0)
        self.assertEqual(self.calls, [("pin", "ailab-k8s-4", W1, A2, "--until", self.until)])
        self.assertTrue(self.emitted[-1]["ours"])
        self.pins[P1] = [pin_row(createdByAdmin=False)]  # the hub answered with a pin this tool did not make
        self.assertEqual(self.main("pin", W1, A2), 1)
        self.assertFalse(self.emitted[-1]["ours"])

    def test_an_ambiguous_pin_is_resolved_by_the_database_not_a_blind_retry(self):
        self.answers["pin"] = (1, {"op": "pin", "error": "timed out after 600s"})
        self.assertEqual(self.main("pin", W1, A2), 1)
        self.held = [{"pinId": P1, "createdByAdmin": True}]  # it did reach the hub
        self.assertEqual(self.main("pin", W1, A2), 0)
        self.assertEqual(len(self.calls), 1)

    def test_unpin_releases_only_the_admins_manual_pin_on_that_tuple(self):
        for rows in ([], [pin_row(kind="final")], [pin_row(kind="restore")], [pin_row(kind="session")],
                     [pin_row(createdByAdmin=False)],  # an existing foreign pin
                     [pin_row(archiveId=OP)], [pin_row(workerId=W2)], [pin_row(installationId=K3)],  # swapped tuples
                     [pin_row(adminUsers=2)], [pin_row(), pin_row()]):
            self.pins[P1] = rows
            self.assertEqual(self.main("unpin", W1, A2, P1), 2, rows)
        self.pins[P1] = [pin_row()]
        self.rows[W2] = [owned(W2)]
        self.assertEqual(self.main("unpin", W2, A2, P1), 2)  # another of this tool's workers: A2 is not its archive
        self.assertEqual(self.calls, [])
        self.pins[P1] = [pin_row(released=True)]
        self.assertEqual(self.main("unpin", W1, A2, P1), 0)
        self.assertEqual((self.calls, self.emitted[-1]["alreadyReleased"]), ([], True))
        self.pins[P1] = [pin_row()]
        self.answers["unpin"] = (0, {"op": "unpin", "sent": True, "status": 200, "released": True})
        self.assertEqual(self.main("unpin", W1, A2, P1), 0)
        self.assertEqual(self.calls, [("unpin", "ailab-k8s-4", W1, A2, P1, "--until", self.until)])

    def remove_with(self, rows, answer=None, wait="30"):
        seq = list(rows)

        def worker_rows(_worker, **_k):
            r = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(r, BaseException):
                raise r
            return [r]
        self.w.worker_rows = worker_rows
        self.w.POLL_S = 0
        if answer is not None:
            self.answers["remove-agent"] = answer
        return self.main("remove", W1, "--wait-s", wait)

    def test_remove_is_done_when_the_database_shows_the_agent_deleted(self):
        queued = owned(W1, removed=True)  # removed_at set, the environment not yet destroyed
        gone = owned(W1, removed=True, undone=False)
        self.assertEqual(self.remove_with([owned(W1), queued, queued, SystemExit("psql failed"), gone]), 0)
        self.assertTrue(self.emitted[-1]["done"])
        (op,) = self.calls
        self.assertEqual(op[:3], ("remove-agent", "ailab-k8s-4", W1))
        self.assertEqual(self.arg(op, "--operation-id"),
                         str(uuid.uuid5(self.w.NS, f"{self.holder}/remove/ailab-k8s-4/{W1}")))

    def test_a_queued_unknown_delisted_or_timed_out_removal_is_not_done(self):
        listed_deleted = (0, {"op": "remove-agent", "sent": True, "status": 200,
                              "agent": {"workerId": W1, "state": "deleted"}})
        for rows, answer in (([owned(W1), owned(W1, removed=True)], None),  # queued
                             ([owned(W1), owned(W1, removed=True, undone=True)], None),  # an operation in unknown
                             ([owned(W1), owned(W1)], listed_deleted),  # the answer or the list proves nothing
                             ([owned(W1), SystemExit("psql failed")], None)):  # no read is no confirmation
            self.calls.clear()
            self.assertEqual(self.remove_with(rows, answer, wait="0"), 1, rows)  # --wait-s 0: the bound is reached
            self.assertFalse(self.emitted[-1]["done"])
            self.assertEqual(len(self.calls), 1)
        with self.assertRaises(SystemExit):
            self.main("remove", W1, "--wait-s", "901")

    def test_a_refused_remove_is_not_polled_and_a_deleted_agent_not_removed_again(self):
        polls = []
        self.answers["remove-agent"] = (1, {"op": "remove-agent", "sent": True, "status": 409,
                                            "error": {"code": "worker_conflict"}})
        self.w.worker_rows = lambda w, **_k: (polls.append(w), [owned(W1)])[1]
        self.assertEqual(self.main("remove", W1), 1)
        self.assertEqual((len(polls), self.emitted[-1]["done"]), (1, False))
        self.calls.clear()
        self.w.worker_rows = lambda w, **_k: [owned(W1, removed=True, undone=False)]
        self.assertEqual(self.main("remove", W1), 0)
        self.assertEqual((self.calls, self.emitted[-1]["sent"]), ([], False))

    def test_window_dispatch_is_explicit(self):
        called = []
        self.w.revoke_all = lambda: called.append("revoke") or 0
        with self.assertRaises(SystemExit) as e:
            self.main("revoke-everything")
        self.assertEqual(e.exception.code, 2)
        ns = argparse.Namespace(cmd="bogus")
        with mock.patch.object(self.w.argparse.ArgumentParser, "parse_args", lambda *_a, **_k: ns), \
                self.assertRaises(SystemExit) as e:
            self.main("bogus")
        self.assertEqual((e.exception.code, called, self.calls), (2, [], []))  # never a revoke by default
        self.assertEqual(self.main("revoke"), 0)
        self.assertEqual(called, ["revoke"])

    def test_only_the_call_scripts_argument_refusals_leave_the_container_s_stderr(self):
        w = load("relay_e2e_window_stderr", ROOT / "scripts" / "relay-e2e-window.py")
        done = w.subprocess.CompletedProcess(
            args=[], returncode=2, stdout=b"",
            stderr=b"login https://relay.chifor.me/cb?code=tok3n\nAuthorization: Bearer tok3n\nplain line\n"
                   b"Traceback (most recent call last):\n  File x, hub said tok3n\n"
                   b"usage: relay-e2e-call.py capture-now [-h] ...\n"
                   b"relay-e2e-call.py capture-now: error: the following arguments are required: --until\n"
                   b"relay-e2e-call.py: error: argument op: invalid choice: 'https://evil.example?code=tok3n'\n")
        err = io.StringIO()
        with mock.patch.object(w.subprocess, "run", return_value=done), redirect_stderr(err):
            rc, out = w.call("u", "pw", "captures", "ailab-k8s-4", W1)
        self.assertEqual((rc, out), (2, {"op": "captures", "error": "no JSON result (exit 2)"}))
        e = err.getvalue()
        self.assertIn("container: relay-e2e-call.py capture-now: error: the following arguments are required: --until",
                      e)
        self.assertIn("container: relay-e2e-call.py: error: argument op: invalid choice: '<withheld>", e)
        self.assertIn("6 other stderr line(s): withheld", e)
        for bad in (*LEAKS, "plain line", "Traceback", "hub said", "evil"):
            self.assertNotIn(bad, e)

    def test_a_failed_subprocess_reports_its_tool_and_exit_code_never_its_stderr(self):
        w = load("relay_e2e_window_run", ROOT / "scripts" / "relay-e2e-window.py")
        failed = w.subprocess.CompletedProcess(args=[], returncode=3, stdout=b"",
                                               stderr=b'ERROR: invalid input syntax for type uuid: "tok3n"')
        with mock.patch.object(w.subprocess, "run", return_value=failed), self.assertRaises(SystemExit) as e:
            w.psql("SELECT :'worker'", worker="tok3n")
        self.assertEqual(str(e.exception), "relay-e2e-window: psql failed (exit 3)")
        with mock.patch.object(w.subprocess, "run", side_effect=w.subprocess.TimeoutExpired("kubectl", 5, b"tok3n")), \
                self.assertRaises(SystemExit) as e:
            w.psql("SELECT 1", _timeout=5)
        self.assertEqual(str(e.exception), "relay-e2e-window: psql timed out after 5s")
        with mock.patch.object(w.subprocess, "run", side_effect=FileNotFoundError(2, "no such file", "tok3n")), \
                self.assertRaises(SystemExit) as e:
            w.run(["kubectl", "tok3n"], what="kubectl")
        self.assertEqual(str(e.exception), "relay-e2e-window: kubectl could not start (FileNotFoundError)")
        # the ownership lookups' failure, as remove's poll logs it: the tool and the exit code
        err = io.StringIO()
        with mock.patch.object(w.subprocess, "run", return_value=failed), redirect_stderr(err):
            self.assertFalse(w.wait_removed(W1, 0.05))
        self.assertIn("psql failed (exit 3)", err.getvalue())
        self.assertNotIn("tok3n", err.getvalue())
        self.assertEqual(w.failure(ValueError("tok3n")), "ValueError")
        with mock.patch.object(w, "psql", lambda *a, **k: "not json tok3n"), self.assertRaises(SystemExit) as e:
            w.worker_rows(W1)
        self.assertNotIn("tok3n", str(e.exception))

    def test_wait_removed_keeps_to_its_deadline(self):
        w = load("relay_e2e_window_wait", ROOT / "scripts" / "relay-e2e-window.py")
        now, reads = [0.0], []
        gone = [owned(W1, removed=True, undone=False)]

        def rows(read_s, answer):
            def worker_rows(_w, timeout):
                reads.append(timeout)
                now[0] += read_s
                return answer
            return worker_rows
        clock, sleep = (lambda: now[0]), (lambda s: now.__setitem__(0, now[0] + s))
        w.worker_rows = rows(1, gone)
        self.assertTrue(w.wait_removed(W1, 30, clock, sleep))
        self.assertEqual(reads, [30])  # the read's timeout: the time left
        reads.clear()
        now[0] = 0.0
        w.worker_rows = rows(31, gone)  # the confirmation arrives after the deadline: a timeout
        self.assertFalse(w.wait_removed(W1, 30, clock, sleep))
        self.assertEqual(reads, [30])
        reads.clear()
        now[0] = 0.0
        w.worker_rows = rows(4, [owned(W1, removed=True)])  # never confirmed: each read capped at what is left
        self.assertFalse(w.wait_removed(W1, 30, clock, sleep))
        self.assertTrue(all(0 < t <= 30 for t in reads), reads)
        self.assertEqual(reads[0], 30)
        self.assertLessEqual(now[0], 30 + 4)
        self.assertTrue(all(b < a for a, b in zip(reads, reads[1:])), reads)
        reads.clear()
        self.assertFalse(w.wait_removed(W1, 0, clock, sleep))  # no time: no read
        self.assertEqual(reads, [])
        w.PSQL_TIMEOUT_S = 10
        now[0] = 0.0
        w.worker_rows = rows(1, gone)
        self.assertTrue(w.wait_removed(W1, 30, clock, sleep))
        self.assertEqual(reads, [10])  # and never above a read's own bound

    def test_a_start_job_or_edit_with_null_columns_counts_as_someone_elses(self):
        w = load("relay_e2e_window_nullsafe", ROOT / "scripts" / "relay-e2e-window.py")
        sent = []
        w.psql = lambda sql, **params: (sent.append(sql), "[]")[1]
        w.worker_rows(W1)
        w.admin_edited_slots()
        rows_sql, slots_sql = sent
        other = rows_sql[rows_sql.index("'otherStartJobs'"):rows_sql.index("'undone'")]
        # NULL-safe: NOT IN or <> give NULL for a NULL actor_id, approved_by or installation_id, and EXISTS then
        # skips that job; NOT EXISTS and IS DISTINCT FROM count it as another start job
        self.assertIn("NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.actor_id)", other)
        self.assertIn("NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.approved_by)", other)
        self.assertIn("j.installation_id IS DISTINCT FROM w.installation_id", other)
        self.assertEqual(slots_sql.count("actor_id IS DISTINCT FROM (SELECT id FROM a)"), 2)
        for sql in (rows_sql, slots_sql):
            self.assertNotIn("NOT IN", sql)
            self.assertNotRegex(sql, r"actor_id <>|approved_by <>|installation_id <>")

    def test_the_ownership_queries_pass_values_as_separate_psql_variables(self):
        w = load("relay_e2e_window_argv", ROOT / "scripts" / "relay-e2e-window.py")
        seen = []

        def run(args, stdin=None, check=True, timeout=120, what=None):
            seen.append((list(args), stdin.decode()))
            return b"[]"
        w.run = run
        for fn, arg, var in ((w.worker_rows, W1, "worker"), (w.pin_rows, P1, "pin"),
                             (w.archive_manual_pins, A2, "archive"), (w.admin_manual_pins, None, "subject"),
                             (w.archive_rows, A2, "archive")):
            seen.clear()
            fn() if arg is None else fn(arg)
            arg = w.ADMIN_SUBJECT if arg is None else arg
            ((argv, sql),) = seen
            i = argv.index("psql")
            pairs = [argv[j + 1] for j in range(i, len(argv) - 1) if argv[j] == "-v"]
            self.assertIn(f"{var}={arg}", pairs, fn.__name__)
            self.assertIn("ON_ERROR_STOP=1", pairs)
            for p in pairs:  # each value its own argument: -v, then name=value
                self.assertRegex(p, r"^[a-z_A-Z]+=[^\s]+$")
            self.assertIn(f":'{var}'", sql, fn.__name__)
            self.assertNotIn(arg, sql, fn.__name__)  # the value never enters the SQL text
            for p in pairs:
                name = p.split("=", 1)[0]
                if name != "ON_ERROR_STOP":
                    self.assertIn(f":'{name}'", sql, (fn.__name__, name))
            self.assertNotIn("%s", sql)

    def test_holder_cluster_maps_only_a_bound_holder(self):
        self.assertEqual(self.w.holder_cluster(bound_holder(1)), "ailab-k8s-4")
        self.assertEqual(self.w.holder_cluster(bound_holder(1, "bb258def")), "ailab-k8s-3")
        for h in ("", "window-abcdefabcdef-1", bound_holder(1, "deadbeef"), "close-x-1", bound_holder(1) + "x"):
            self.assertIsNone(self.w.holder_cluster(h), h)


TENANT, POOL = "77777777-7777-4777-8777-777777777777", "88888888-8888-4888-8888-888888888888"


def k3_slot(n):
    return f"relay-bb258def-s{n:02d}"


class SlotOccupancy(unittest.TestCase):
    """The preflight's slotsHeld is Relay's own occupancy rule (capacity.ts capacitySlots), and UNDONE says whether an
    agent is not yet gone. Both predicates run in an in-memory SQLite database that holds the hub's rows for each case;
    SLOT_HELD's one Postgres operator (`->>` on the jsonb request) is read as json_extract. Workers and their start
    jobs are in the database too, so a slot rule that read them would count them."""

    def setUp(self):
        self.w = load("relay_e2e_window_slots", ROOT / "scripts" / "relay-e2e-window.py")
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(
            "CREATE TABLE cluster_environments (tenant_id, installation_id, pool_id);"
            "CREATE TABLE cluster_slots (tenant_id, installation_id, name);"
            "CREATE TABLE agent_environments (tenant_id, id, pool_id, request, state, provider_state, "
            "credentials_revoked, storage_reserved, compute_reserved);"
            "CREATE TABLE agent_environment_operations (environment_id, kind, state);"
            "CREATE TABLE worker_physical_slots (tenant_id, installation_id, namespace_key, environment_id);"
            "CREATE TABLE workers (tenant_id, id, installation_id, current_environment_id, removed_at);"
            "CREATE TABLE cluster_start_jobs (tenant_id, worker_id, slot, requested_slot);")
        self.db.execute("INSERT INTO cluster_environments VALUES (?, ?, ?)", (TENANT, K3, POOL))
        self.db.executemany("INSERT INTO cluster_slots VALUES (?, ?, ?)", [(TENANT, K3, k3_slot(n)) for n in range(5)])

    def env(self, n, state, storage=False, compute=False, provider="absent", revoked=True, pool=POOL):
        """An environment on slot n's namespace (released unless told otherwise); its id."""
        eid = str(uuid.uuid4())
        self.db.execute("INSERT INTO agent_environments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (TENANT, eid, pool, json.dumps({"namespace": k3_slot(n)}), state, provider, revoked, storage,
                         compute))
        return eid

    def worker(self, current, removed, *jobs):
        """A worker of the installation on its current environment, with a start job per (slot, requested slot)."""
        wid = str(uuid.uuid4())
        self.db.execute("INSERT INTO workers VALUES (?, ?, ?, ?, ?)",
                        (TENANT, wid, K3, current, "2026-12-20T22:31:00Z" if removed else None))
        self.db.executemany("INSERT INTO cluster_start_jobs VALUES (?, ?, ?, ?)", [(TENANT, wid, *j) for j in jobs])
        return wid

    def held(self):
        """The slots SLOT_HELD counts occupied, s00 included."""
        rule = self.w.SLOT_HELD
        self.assertEqual(rule.count("x.request->>'namespace'"), 1)
        rule = rule.replace("x.request->>'namespace'", "json_extract(x.request, '$.namespace')")
        return {name for name, held in self.db.execute(
            "SELECT s.name, (" + rule + ") FROM cluster_slots s JOIN cluster_environments e "
            "ON e.tenant_id = s.tenant_id AND e.installation_id = s.installation_id") if held}

    def slots_held(self):
        """The preflight's slotsHeld over s01..s04, each enabled, with SLOT_HELD's answer above as the database's."""
        w, sent, held = self.w, [], self.held()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        w.kc_user_id = lambda e: w.ADMIN_UID if e == w.ADMIN_EMAIL else w.TESTER_UID
        cron = {"status": {"lastSuccessfulTime": now}, "spec": {}}
        release = {"metadata": {"annotations": {"chifor.me/release": "relay-1.2.3-x"}}}
        deploy = {"spec": {"replicas": 1, "template": release}, "metadata": {"generation": 1},
                  "status": {"observedGeneration": 1, "updatedReplicas": 1, "availableReplicas": 1}}
        w.run = lambda args, *a, **k: json.dumps(cron if "cronjob" in args else deploy).encode()
        w.undone_agents, w.counts = lambda: [], lambda s: w.REVOKED
        slots = [{"open": True, "agent": k3_slot(n) in held, "carrier": False} for n in range(1, 5)]

        def psql(sql, **p):
            if "pg_proc" in sql:
                return f"'{w.ADMIN_SUBJECT}' '{w.TESTER_SUBJECT}'"
            sent.append(sql)
            return json.dumps({"lifecycle": "active", "paused": False, "readiness": "ready", "slots": slots})
        w.psql = psql
        inst = w.preflight("relay-1.2.3", "ailab-k8s-3")["installation"]
        (sql,) = sent
        self.assertIn("'agent', (" + w.SLOT_HELD + ")", sql)  # each slot by SLOT_HELD, and by nothing else
        for other in ("workers", "removed_at", "cluster_start_jobs", "unplaced"):
            self.assertNotIn(other, sql)
        return inst["slotsHeld"]

    def test_a_destroyed_environment_frees_its_slot_though_its_worker_was_never_removed(self):
        self.worker(self.env(1, "destroyed"), False, (k3_slot(1), None))
        self.assertEqual(self.held(), set())
        self.assertEqual(self.slots_held(), 0)

    def test_a_worker_that_never_got_an_environment_holds_no_slot(self):
        self.worker(None, False, (None, k3_slot(2)))  # its start failed before admission
        self.assertEqual(self.held(), set())
        self.assertEqual(self.slots_held(), 0)

    def test_a_reserved_environment_holds_its_slot_whatever_its_worker(self):
        self.worker(self.env(1, "stopped", storage=True, provider="stopped"), True, (k3_slot(1), None))
        self.env(2, "creating", compute=True, provider="unknown", revoked=False)  # no worker names it yet
        self.env(3, "running", storage=True, compute=True, provider="running", revoked=False, pool="another")
        self.assertEqual(self.held(), {k3_slot(1), k3_slot(2)})
        self.assertEqual(self.slots_held(), 2)

    def test_a_physical_slot_claim_holds_its_slot(self):
        self.db.execute("INSERT INTO worker_physical_slots VALUES (?, ?, ?, ?)",
                        (TENANT, K3, k3_slot(3), self.env(3, "destroyed")))
        self.assertEqual(self.held(), {k3_slot(3)})
        self.assertEqual(self.slots_held(), 1)

    def test_an_agent_a_retry_moved_is_counted_once(self):
        self.env(1, "failed")  # the failed launch in the named slot s01, released
        moved = self.env(2, "running", storage=True, compute=True, provider="running", revoked=False)
        self.worker(moved, False, (k3_slot(2), k3_slot(1)))  # its start job: slot s02, requested s01
        self.assertEqual(self.held(), {k3_slot(2)})
        self.assertEqual(self.slots_held(), 1)

    def undone(self, current, removed=True, *ops):
        """UNDONE for a worker on `current`, with its operations (kind, state)."""
        wid = self.worker(current, removed)
        self.db.executemany("INSERT INTO agent_environment_operations VALUES (?, ?, ?)", [(current, *o) for o in ops])
        ((u,),) = self.db.execute("SELECT (" + self.w.UNDONE + ") FROM workers w WHERE w.id = ?", (wid,)).fetchall()
        return bool(u)

    def test_a_removed_worker_whose_failed_create_was_released_is_done(self):
        self.assertFalse(self.undone(self.env(1, "failed")))  # releaseUnlaunchedCluster's outcome: never destroyed
        self.assertFalse(self.undone(self.env(1, "failed"), True, ("create", "failed"), ("observe", "pending")))
        self.assertFalse(self.undone(self.env(1, "destroyed")))
        for name, env, removed, ops in (
                ("not removed", self.env(1, "failed"), False, ()),
                ("storage reserved", self.env(1, "failed", storage=True), True, ()),
                ("compute reserved", self.env(1, "failed", compute=True), True, ()),
                ("provider not absent", self.env(1, "failed", provider="unknown"), True, ()),
                ("credentials not revoked", self.env(1, "failed", revoked=False), True, ()),
                ("teardown pending", self.env(1, "failed"), True, (("destroy", "pending"),)),
                ("operation unknown", self.env(1, "failed"), True, (("revoke-credentials", "unknown"),)),
                ("stopped, no teardown settled", self.env(1, "stopped", storage=True, provider="stopped"), True, ())):
            self.assertTrue(self.undone(env, removed, *ops), name)


class FakeDocker:
    """docker as the window runs it: `ps` lists the call containers that run (exiting on their own after exit_after
    listings, if set), `stop` stops them, `run` is one call. Every argv is recorded, and each ps, stop and run is also
    appended to events (to order it against the Lease)."""

    def __init__(self, events, running=(), exit_after=None, ps_fails=False, stop_fails=False):
        self.events, self.running, self.exit_after = events, list(running), exit_after
        self.ps_fails, self.stop_fails, self.argv, self.ps = ps_fails, stop_fails, [], 0

    def __call__(self, args, **kw):
        self.argv.append(list(args))
        if args[:2] == ["docker", "ps"]:
            self.events.append(("ps",))
            self.ps += 1
            if self.ps_fails:
                return mock.Mock(returncode=1, stdout=b"", stderr=b"Cannot connect to the Docker daemon")
            if self.exit_after is not None and self.ps > self.exit_after:
                self.running = []
            return mock.Mock(returncode=0, stdout="".join(i + "\n" for i in self.running).encode(), stderr=b"")
        if args[:2] == ["docker", "stop"]:
            self.events.append(("stop",))
            if not self.stop_fails:
                self.running = [i for i in self.running if i not in args]
            return mock.Mock(returncode=1 if self.stop_fails else 0, stdout=b"", stderr=b"")
        if args[:2] == ["docker", "run"]:
            self.events.append(("run",))
            return mock.Mock(returncode=0, stdout=b'{"op": "x"}\n', stderr=b"")
        raise AssertionError(f"unexpected {args}")


class CallContainers(unittest.TestCase):
    """A killed command releases the workstation lock, but its authenticated call container runs on: every container
    is labelled; open and revise refuse while one runs; close waits for them (bounded), then stops the rest, before it
    takes the Lease. docker is a fake here."""
    real_docker_ps = True  # Close.setUp keeps the real call_containers (it runs the fake docker)
    LIVE = "a" * 12

    def setUp(self):
        Close.setUp(self)
        w = self.w
        w.CALL_POLL_S, w.CALL_DRAIN_S = 0.01, 0.3
        take = self.lease.take
        self.lease.take = lambda *a, **k: (self.events.append(("take",)), take(*a, **k))[1]
        quiet = redirect_stderr(io.StringIO())
        self.err = quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def docker(self, **kw):
        fake = FakeDocker(self.events, **kw)
        p = mock.patch.object(self.w.subprocess, "run", fake)
        p.start()
        self.addCleanup(p.stop)
        return fake

    def kinds(self):
        return [e[0] for e in self.events]

    def test_every_call_container_carries_the_label_and_a_name_from_its_holder_and_op(self):
        w = load("relay_e2e_window_label", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual(w.CALL_LABEL, "ailab.relay-e2e-call=1")
        fake = self.docker()
        holder = bound_holder(1765900000)
        w.set_holder(holder)
        w.call("u", "pw", "captures", "ailab-k8s-4", W1)
        w.call("u", "pw", "capture-now", "ailab-k8s-4", W1, "--archive-id", A2, "--until", "1")
        w.set_holder(None)
        w.call("u", "pw", "slots", "ailab-k8s-4")
        names = []
        for argv in fake.argv:
            self.assertEqual(argv[:2], ["docker", "run"])
            self.assertEqual(argv[argv.index("--label") + 1], "ailab.relay-e2e-call=1")
            names.append(argv[argv.index("--name") + 1])
        self.assertRegex(names[0], rf"^relay-e2e-captures-{holder}-[0-9a-f]{{6}}$")
        self.assertRegex(names[1], rf"^relay-e2e-capture-now-{holder}-[0-9a-f]{{6}}$")
        self.assertRegex(names[2], r"^relay-e2e-slots-noholder-[0-9a-f]{6}$")
        self.assertEqual(len(set(names)), 3)

    def test_close_waits_for_a_running_call_container_before_it_takes_the_lease(self):
        fake = self.docker(running=[self.LIVE], exit_after=3)
        self.assertEqual(self.w.close_window(), 0)
        self.assertEqual(fake.argv[0], ["docker", "ps", "-q", "--filter", "label=ailab.relay-e2e-call=1"])
        k = self.kinds()
        self.assertEqual(k[:5], ["ps", "ps", "ps", "ps", "take"])  # it exited on its own: nothing stopped
        self.assertNotIn("stop", k)

    def test_close_stops_a_call_container_that_outlives_the_wait_before_it_takes_the_lease(self):
        fake = self.docker(running=[self.LIVE, "b" * 64])
        start = time.monotonic()
        self.assertEqual(self.w.close_window(), 0)
        self.assertLess(time.monotonic() - start, 5)  # bounded
        self.assertIn(["docker", "stop", "-t", "10", self.LIVE, "b" * 64], fake.argv)
        k = self.kinds()
        self.assertLess(k.index("stop"), k.index("take"))
        self.assertEqual(k[k.index("stop") + 1], "ps")  # and confirmed gone before the Lease
        self.assertIn("revoke", k)

    def test_close_goes_on_when_docker_cannot_list_or_stop_them_and_says_so(self):
        for kw in ({"ps_fails": True}, {"running": [self.LIVE], "stop_fails": True}):
            self.events.clear()
            self.lease.holder, self.lease.exp = bound_holder(time.time() + 2000), time.time() + 1000
            self.undone = [[dict(AGENT)], []]
            self.docker(**kw)
            self.assertEqual(self.w.close_window(), 1, kw)  # its revokes end the container's authority
            k = self.kinds()
            self.assertIn("take", k)
            self.assertEqual(k.count("revoke"), 2, kw)
            self.assertIn("label=ailab.relay-e2e-call=1", self.err.getvalue())

    def test_open_and_revise_refuse_while_a_call_container_runs_or_docker_cannot_say(self):
        w = self.w
        w.preflight = lambda *a: (_ for _ in ()).throw(w.Refused("preflight reached"))
        for kw in ({"running": [self.LIVE]}, {"ps_fails": True}):
            self.events.clear()
            self.docker(**kw)
            self.assertEqual(w.open_window("0.24.0", 30), 7, kw)
            self.assertEqual(w.revise_in_window("ailab-k8s-4", "current", "0.24.0", None, True), 7, kw)
            self.assertEqual(set(self.kinds()), {"ps"}, kw)  # no Lease, no call
        self.docker()  # none runs: open goes on to its preflight, revise to its call
        self.assertEqual(w.open_window("0.24.0", 30), 2)
        self.assertIn("preflight reached", self.err.getvalue())

    def test_the_lock_and_the_state_have_one_fixed_path_per_user(self):
        src = (ROOT / "scripts" / "relay-e2e-window.py").read_text()
        self.assertNotIn("RELAY_E2E_STATE_DIR", src)
        with mock.patch.dict(os.environ, {"RELAY_E2E_STATE_DIR": tempfile.gettempdir()}):
            m = load("relay_e2e_window_paths", ROOT / "scripts" / "relay-e2e-window.py", raw=True)
        self.assertEqual(m.state_dir(), Path.home() / ".relay-e2e-window")  # the environment moves nothing
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        m.STATE_DIR = d  # a test relocates the lock and the state together
        m.set_pending(W1, A2)
        with m.workstation_lock():
            self.assertEqual(sorted(os.listdir(d)), sorted([m.LOCK_FILE, m.STATE_FILE]))
        self.assertEqual(m.pending_captures(), {W1: A2})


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
