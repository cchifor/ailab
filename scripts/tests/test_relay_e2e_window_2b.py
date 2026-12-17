"""Tests for the acceptance-2b ops of the e2e window (Relay v0.25 durable sessions): scripts/relay-e2e-window.py and
scripts/relay-e2e-call.py. Everything runs against fakes: a scripted session database (the snapshot a READ_SQL
statement returns), a scripted container (`call`), a fake Lease. No cluster, hub, psql or forge is touched."""
import ast
import copy
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from test_relay_e2e_window import (A2, K3, K4, OP, ROOT, W1, W2, WS_A, FakeLease, bound_holder, hub_preview, load,
                                   owned)

S = "a1111111-1111-4111-8111-111111111111"  # the logical session
S2 = "a2222222-2222-4222-8222-222222222222"
REF = f"{K4}/{S}"  # what every record of S on K4 is kept under (session_ref)
J1 = "b1111111-1111-4111-8111-111111111111"  # the start job of W1
J2 = "b2222222-2222-4222-8222-222222222222"  # the start job of the resume's successor
CAR = "c1111111-1111-4111-8111-111111111111"  # the session's carrier environment
CAR2 = "c2222222-2222-4222-8222-222222222222"  # the successor's carrier after a failed resume's handover
PIN = "e1111111-1111-4111-8111-111111111111"
OP1 = "f1111111-1111-4111-8111-111111111111"
OP2 = "f2222222-2222-4222-8222-222222222222"
SLOT, SLOT2 = "relay-cc741145-s01", "relay-cc741145-s02"
T0 = "2026-12-16T10:00:00.000000Z"
CUTOFF = "2026-12-16T10:05:00.000000Z"  # the Suspend's cutoff: the final was captured before it
GRACE_END = "2026-12-16T10:05:00.000004Z"  # suspended_at + graceSeconds (300), a second clock reading of one UPDATE
SECRET = "Ab3dEf6hIj9K_mN0pQr3sT6vW9xY_z2bC5eF8hJ1kM4"
TENANT = "d1111111-1111-4111-8111-111111111111"
RELEASE = "relay-1.2.3"  # no real release: --expect-release names it, nothing in the tool does
HOLDER = "window-cc741145-abcdefabcdef-1797431744"  # a holder this tool writes (bound_holder's form)
LEDGERS = ("openRuns", "archivesLive", "reposLive", "pushesPending", "archiveSessionsLive", "livePins",
           "liveRestores", "reservations", "workersLive")


def zero_purge(**kw):
    return dict({k: 0 for k in LEDGERS}, **kw)


def running_snap(**kw):
    s = {"observedAt": T0, "adminUsers": 1,
         "session": {"sessionId": S, "installationId": K4, "slot": SLOT, "state": "running", "error": None,
                     "endReason": None, "carrier": CAR, "currentWorkerId": W1, "finalArchiveId": None, "runCount": 1,
                     "runningSecondsTotal": "12.500000", "sessionCapSeconds": "3600.000000", "graceSeconds": 300,
                     "suspendedAt": None, "deleteAfter": None, "deletedAt": None, "updatedAt": T0,
                     "suspendCutoff": None, "nameDigest": "a" * 64},
         "tenantCapSeconds": "7200.000000", "closedSumSeconds": "0.000000", "archives": [],
         "workers": [{"id": W1, "predecessor": None, "removed": False, "environmentId": CAR, "createdByAdmin": True,
                      "otherStartJobs": False}],
         "jobs": [{"id": J1, "workerId": W1, "state": "running", "operationId": OP, "byAdmin": True,
                   "installationId": K4, "createdAt": T0}],
         "runs": [{"seq": 1, "workerId": W1, "environmentId": CAR, "startedAt": T0, "runDeadline": T0,
                   "endedAt": None, "endReason": None}],
         "final": None, "pins": [], "restores": [], "journal": [],
         "envs": [{"id": CAR, "isCarrier": True, "state": "running", "computeReserved": True, "storageReserved": True,
                   "credentialsRevoked": False, "providerState": "running", "physicalSlots": 1}],
         "purge": zero_purge(openRuns=1, reservations=1, workersLive=1)}
    s.update(kw)
    return s


def suspended_snap(**kw):
    s = running_snap()
    s["session"].update(state="suspended", finalArchiveId=A2, suspendedAt=T0, deleteAfter=GRACE_END,
                        suspendCutoff=CUTOFF, endReason="administrator_suspend")
    s["archives"] = [{"id": A2, "workerId": W1, "environmentId": CAR}]
    s["runs"][0]["endedAt"] = T0
    s["final"] = {"id": A2, "workerId": W1, "environmentId": CAR, "state": "ready", "reason": "final",
                  "recoveryStatus": "usable", "captureKind": "stopped", "sealed": True, "environmentIsCarrier": True,
                  "generationMatches": True, "epochMatches": True, "capturedAt": T0}
    s["pins"] = [{"id": PIN, "archiveId": A2, "kind": "session", "sessionId": S, "ours": False, "released": False,
                  "expiresAt": None}]
    s["envs"][0].update(computeReserved=False, credentialsRevoked=True, providerState="stopped", state="stopped")
    s["purge"] = zero_purge(archivesLive=1, livePins=1, reservations=1, workersLive=1)
    s.update(kw)
    return s


def purged_snap(**kw):
    s = suspended_snap()
    s["session"].update(state="deleted", carrier=None, finalArchiveId=None, deletedAt=T0)
    s["workers"][0]["removed"] = True
    s["pins"][0]["released"] = True
    s["envs"][0].update(storageReserved=False, computeReserved=False, physicalSlots=0)
    s["purge"] = zero_purge()
    s.update(kw)
    return s


def resumed_snap(attempt_op, **kw):
    """The successor running with a native-ready restore: W2 is current, J2 (this attempt's job) is running."""
    s = suspended_snap()
    s["session"].update(state="running", currentWorkerId=W2, finalArchiveId=A2, suspendedAt=None, deleteAfter=None,
                        suspendCutoff=None)  # the hub clears the cutoff only here (session-lifecycle.ts:418)
    s["workers"].append({"id": W2, "predecessor": W1, "removed": False, "environmentId": CAR, "createdByAdmin": True,
                         "otherStartJobs": False})
    s["jobs"].append({"id": J2, "workerId": W2, "state": "running", "operationId": attempt_op, "byAdmin": True,
                      "installationId": K4, "createdAt": T0})
    s["runs"].append({"seq": 2, "workerId": W2, "environmentId": CAR, "startedAt": T0, "runDeadline": T0,
                      "endedAt": None, "endReason": None})
    s["restores"] = [{"workerId": W2, "sourceWorkerId": W1, "sourceArchiveId": A2, "selectedArchiveId": A2,
                      "mode": "native", "state": "ready", "nativeState": "native-ready",
                      "nativeEnvironmentId": CAR}]
    s.update(kw)
    return s


def later_final():
    """Strictly Suspended too, with a later final of the same worker: another archive, everything else as before."""
    s, other = suspended_snap(), "a7777777-7777-4777-8777-777777777777"
    s["session"]["finalArchiveId"] = s["final"]["id"] = s["archives"][0]["id"] = s["pins"][0]["archiveId"] = other
    return s


def failed_resume():
    """Suspended again after another Resume (the console's) failed before its admission: the same final archive and
    carrier, no second run, but its worker is the current one (migrations/117:90, on the workers INSERT)."""
    s = resumed_snap(OP2, restores=[])
    s["session"].update(state="suspended", suspendedAt=T0, deleteAfter=GRACE_END, suspendCutoff=CUTOFF)
    s["workers"][1]["environmentId"], s["jobs"][1]["state"] = None, "failed"
    s["runs"].pop()
    return s


def handover_snap(**kw):
    """A failed resume's handover (session-admission.ts:207-237, session-lifecycle.ts:400-410): the session is back
    to Suspended, its carrier is the SUCCESSOR's environment (CAR2) and the predecessor's final stays pinned: the final
    belongs to W1's ended run in CAR, not to the current carrier."""
    s = suspended_snap()
    s["session"].update(carrier=CAR2, currentWorkerId=W2)
    s["workers"].append({"id": W2, "predecessor": W1, "removed": False, "environmentId": CAR2, "createdByAdmin": True,
                         "otherStartJobs": False})
    s["runs"].append({"seq": 2, "workerId": W2, "environmentId": CAR2, "startedAt": T0, "runDeadline": T0,
                      "endedAt": T0, "endReason": "resume_failed"})
    s["final"]["environmentIsCarrier"] = False
    s["envs"].append({"id": CAR2, "isCarrier": True, "state": "stopped", "computeReserved": False,
                      "storageReserved": True, "credentialsRevoked": True, "providerState": "stopped",
                      "physicalSlots": 0})
    s["envs"][0]["isCarrier"] = False
    s.update(kw)
    return s


def mutated(snap, path, value):
    s = copy.deepcopy(snap)
    cur = s
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    return s


def as_session(snap, sid, slot=SLOT, inst=K4):
    """The same snapshot as another session's."""
    s = copy.deepcopy(snap)
    s["session"].update(sessionId=sid, slot=slot, installationId=inst)
    for p in s["pins"]:
        p["sessionId"] = sid
    return s


def sending(first, *then):
    """The snapshots of a run that sends: the first is read twice, for the decision, and after the credentials for the
    recheck right before the dispatch (finding 23)."""
    return [first, first, *then]


def mixed(snap):
    """Another account's start job names the session too."""
    s = copy.deepcopy(snap)
    s["jobs"].append({"id": "b3333333-3333-4333-8333-333333333333", "workerId": None, "state": "queued",
                      "operationId": "f3333333-3333-4333-8333-333333333333", "byAdmin": False, "installationId": K4,
                      "createdAt": T0})
    return s


def late_session():
    """A session an interrupted Add committed: a start job, and no worker (its approval was refused). The job is wholly the
    admin's all the same: Relay v0.25.1 writes approved_by, NOT NULL, from the creator in the job's own INSERT
    (start-jobs.ts:495-497) and never again. The worker id is derived, and stored with it before the worker exists."""
    late = as_session(mutated(running_snap(), ("session", "state"), "starting"), S2, SLOT2)
    late.update(workers=[], runs=[], purge=zero_purge())
    late["session"].update(carrier=None, currentWorkerId=None)
    late["jobs"][0].update(workerId=W2, state="queued")
    return late


def unapproved(snap):
    """The same, its start jobs created by the admin but not approved by it (approved_by NULL or another account): no hub
    writes that today. `madeByAdmin` is what FakeDB counts by; no statement returns it."""
    s = copy.deepcopy(snap)
    for j in s["jobs"]:
        j.update(byAdmin=False, madeByAdmin=True)
    for w in s["workers"]:
        w.update(createdByAdmin=False, otherStartJobs=True, madeByAdmin=True)
    return s


class FakeDB:
    """The hub's database behind the tool's OWN psql_read: every READ_SQL statement the tool runs is recognised by its
    text and answered as JSON text, so db_read, the parsing, the enumeration and the predicates are the real ones. The
    enumeration's rows are computed from the same snapshots `session` answers, as the SQL computes both from the same
    tables. `sessions` maps a session id, or (installation, session id), to its snapshots: each `session` read takes the
    next, the last one stays. A pin in `pins` is in its session's snapshot too."""

    def __init__(self, w):
        self.w, self.sessions, self.links, self.jobs, self.pins = w, {}, {}, [], []
        self.orphans, self.fail, self.reads, self.on_read = [], {}, [], None
        self.settings = {}
        self.agent_slots = 4
        self.names = {sql: name for name, sql in w.READ_SQL.items()}
        w._TENANTS.clear()
        w.psql_read, w.psql = self.read, self.psql

    def psql(self, sql, _timeout=0, **p):
        if self.names.get(sql) != "tenant":
            raise AssertionError("a psql statement this fake database does not know")
        return json.dumps([TENANT])

    def read(self, sql, _timeout=0, **p):
        name = self.names[sql]
        assert p["tenant"] == TENANT and p["subject"] == self.w.ADMIN_SUBJECT, p
        self.reads.append(name)
        if self.on_read:
            self.on_read(name, p)
        if name in self.fail:
            raise self.w.ToolFailed("psql failed (exit 1)") if self.fail[name] is True else self.fail[name]
        return json.dumps(getattr(self, "q_" + name)(p))

    def q_session(self, p):
        seq = self.sessions.get((p["inst"], p["session"])) or self.sessions.get(p["session"]) or [None]
        snap = seq.pop(0) if len(seq) > 1 else seq[0]
        held = {x["pinId"]: {"id": x["pinId"], "archiveId": x["archiveId"], "kind": "manual", "sessionId": None, "ours": True,
                             "released": False, "expiresAt": None} for x in self.pins if x["sessionId"] == p["session"]}
        if held and isinstance(snap, dict):
            snap = dict(snap, pins=[x for x in snap["pins"] if x["id"] not in held] + list(held.values()))
        return snap if snap is not None else {"observedAt": T0, "adminUsers": 1, "session": None}

    def q_candidates(self, p):
        rows = [self.row(seq[0]) for seq in self.sessions.values() if seq and seq[0]]
        return {"observedAt": T0, "orphans": self.orphans if p["inst"] == K4 else [],
                "rows": [r for r in rows if r["installationId"] == p["inst"]]}

    @staticmethod
    def row(snap):
        s, jobs, workers = snap["session"], snap["jobs"], snap["workers"]
        return {"sessionId": s["sessionId"], "installationId": s["installationId"], "state": s["state"],
                "slot": s["slot"], "deletedAt": s["deletedAt"], "carrierHeld": s["carrier"] is not None,
                "finalSet": s["finalArchiveId"] is not None, "purge": snap["purge"],
                "unsettled": s["state"] != "deleted" or s["carrier"] is not None or s["finalArchiveId"] is not None
                or any(not w["removed"] for w in workers),
                "myJobs": sum(1 for j in jobs if j["byAdmin"]), "foreignJobs": sum(1 for j in jobs if not j["byAdmin"]),
                "actorJobs": sum(1 for j in jobs if j.get("madeByAdmin", j["byAdmin"])), "workers": len(workers),
                "adminWorkers": sum(1 for w in workers if w.get("madeByAdmin", w["createdByAdmin"])),
                "foreignWorkers": sum(1 for w in workers if not w["createdByAdmin"] or w["otherStartJobs"]),
                "adminUsers": snap["adminUsers"]}

    def q_own_pins(self, p):
        return [x for x in self.pins if x["installationId"] == p["inst"]]

    def q_jobs_by_operation(self, p):
        named = [dict(j, sessionId=seq[0]["session"]["sessionId"]) for seq in self.sessions.values() if seq and seq[0]
                 for j in seq[0]["jobs"]]
        return [{k: j.get(k) for k in ("id", "workerId", "state", "sessionId", "byAdmin", "installationId")}
                for j in named + self.jobs if j["operationId"] == p["op"]]

    def q_worker_link(self, p):
        if p["worker"] not in self.links:
            return []
        sid = self.links[p["worker"]]
        return [{"workerId": p["worker"], "installationId": K4, "observedAt": T0, "logicalSessionId": sid,
                 "jobs": [{"id": J1, "state": "running", "sessionId": sid}], "runs": 1 if sid else 0}]

    def q_session_settings(self, p):
        return {"observedAt": T0, "settings": self.settings.get(p["inst"], {"graceSeconds": 604800, "suspendedCap": None}),
                "defaults": p["inst"] not in self.settings, "slots": self.agent_slots}


class Quiet(unittest.TestCase):
    def setUp(self):
        quiet = redirect_stderr(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)


class Predicates(Quiet):
    def setUp(self):
        super().setUp()
        self.w = load("relay_e2e_window_2b_pred", ROOT / "scripts" / "relay-e2e-window.py")

    def test_suspended_needs_every_condition_of_the_hubs_own_trigger(self):
        """R4 (mutations 4 and 5): the state value, an accepted request or an ended agent are not Suspended."""
        w = self.w
        self.assertIsNone(w.suspended_why_not(suspended_snap(), W1))
        self.assertIsNone(w.suspended_why_not(suspended_snap()))
        cases = {
            "suspending": mutated(suspended_snap(), ("session", "state"), "suspending"),
            "running": running_snap(),
            "no suspended_at": mutated(suspended_snap(), ("session", "suspendedAt"), None),
            "no delete_after": mutated(suspended_snap(), ("session", "deleteAfter"), None),
            "no final": mutated(suspended_snap(), ("final",), None),
            "final id differs": mutated(suspended_snap(), ("final", "id"), W2),
            "final not ready": mutated(suspended_snap(), ("final", "state"), "sealing"),
            "recovery not usable": mutated(suspended_snap(), ("final", "recoveryStatus"), "degraded"),
            "not a final": mutated(suspended_snap(), ("final", "reason"), "periodic"),
            "not stopped": mutated(suspended_snap(), ("final", "captureKind"), "periodic"),
            "not sealed": mutated(suspended_snap(), ("final", "sealed"), False),
            "no originating run": mutated(suspended_snap(), ("runs",), []),
            "originating run open": mutated(suspended_snap(), ("runs", 0, "endedAt"), None),
            "originating run of another environment": mutated(suspended_snap(), ("runs", 0, "environmentId"), CAR2),
            "originating run of another worker": mutated(suspended_snap(), ("runs", 0, "workerId"), W2),
            "captured before its run started": mutated(suspended_snap(), ("final", "capturedAt"),
                                                       "2026-12-16T09:00:00.000000Z"),
            "captured after the suspend cutoff": mutated(suspended_snap(), ("session", "suspendCutoff"),
                                                         "2026-12-16T09:59:00.000000Z"),
            "no cutoff recorded": mutated(suspended_snap(), ("session", "suspendCutoff"), None),
            "no capture time": mutated(suspended_snap(), ("final", "capturedAt"), None),
            "no start of the originating run": mutated(suspended_snap(), ("runs", 0, "startedAt"), None),
            "worker not the session's": mutated(suspended_snap(), ("workers",), [
                {"id": W2, "predecessor": None, "removed": False, "environmentId": CAR, "createdByAdmin": True,
                 "otherStartJobs": False}]),
            "generation": mutated(suspended_snap(), ("final", "generationMatches"), False),
            "epoch": mutated(suspended_snap(), ("final", "epochMatches"), False),
            "no pin": mutated(suspended_snap(), ("pins",), []),
            "pin released": mutated(suspended_snap(), ("pins", 0, "released"), True),
            "final pin, not session": mutated(suspended_snap(), ("pins", 0, "kind"), "final"),
            "another session's pin": mutated(suspended_snap(), ("pins", 0, "sessionId"), S2),
            "pin on another archive": mutated(suspended_snap(), ("pins", 0, "archiveId"), W2),
            "pin expires": mutated(suspended_snap(), ("pins", 0, "expiresAt"), T0),
            # the originating run has ended, and another one is open; or only the ledger counts one
            "open run": mutated(suspended_snap(), ("runs",), suspended_snap()["runs"] + [
                dict(running_snap()["runs"][0], seq=2, workerId=W2)]),
            "open run, by the ledger": mutated(suspended_snap(), ("purge", "openRuns"), 1),
            "compute reserved": mutated(suspended_snap(), ("envs", 0, "computeReserved"), True),
            "storage released": mutated(suspended_snap(), ("envs", 0, "storageReserved"), False),
            "credentials live": mutated(suspended_snap(), ("envs", 0, "credentialsRevoked"), False),
            "provider running": mutated(suspended_snap(), ("envs", 0, "providerState"), "running"),
            "no carrier": mutated(suspended_snap(), ("session", "carrier"), None),
        }
        for name, snap in cases.items():
            self.assertIsNotNone(w.suspended_why_not(snap, W1), name)
        self.assertIsNotNone(w.suspended_why_not(suspended_snap(), W2))  # the archive is not that worker's
        self.assertIsNotNone(w.suspended_why_not(None))

    def test_a_durable_stop_that_ended_or_delisted_the_agent_is_not_suspended(self):
        """Mutation 5: the predicate reads the database only; what the stop answered cannot make it true."""
        self.assertIsNotNone(self.w.suspended_why_not(running_snap(), W1))
        stop, tag = self.w.suspended_predicate(W1)(running_snap())
        self.assertFalse(stop)
        self.assertEqual(self.w.suspended_predicate(W1)(suspended_snap()), (True, "suspended"))
        unconfirmed = mutated(mutated(running_snap(), ("session", "state"), "suspending"), ("session", "error"),
                              "final_capture_unconfirmed")
        self.assertEqual(self.w.suspended_predicate(W1)(unconfirmed), (True, "final-unconfirmed"))

    def test_purge_needs_every_ledger_and_absence_is_not_deletion(self):
        """R3 (mutations 2 and 6): one failing ledger each."""
        w = self.w
        self.assertEqual(w.purge_why_not(purged_snap()), [])
        self.assertEqual({k for k, _ in w.PURGE_LEDGERS}, set(LEDGERS))
        for key in LEDGERS:
            for value in (1, None, "0"):  # only the number zero is zero
                snap = mutated(purged_snap(), ("purge", key), value)
                self.assertEqual(len(w.purge_why_not(snap)), 1, (key, value))
        for name, snap in {
            "deleting": mutated(purged_snap(), ("session", "state"), "deleting"),
            "no deleted_at": mutated(purged_snap(), ("session", "deletedAt"), None),
            "carrier held": mutated(purged_snap(), ("session", "carrier"), CAR),
            "final set": mutated(purged_snap(), ("session", "finalArchiveId"), A2),
            "storage still reserved": mutated(purged_snap(), ("envs", 0, "storageReserved"), True),
            "compute still reserved": mutated(purged_snap(), ("envs", 0, "computeReserved"), True),
            "physical slot": mutated(purged_snap(), ("envs", 0, "physicalSlots"), 1),
            "worker not removed": mutated(purged_snap(), ("workers", 0, "removed"), False),
            "suspended": suspended_snap(),
        }.items():
            self.assertTrue(w.purge_why_not(snap), name)
        self.assertEqual(w.purge_why_not(None), ["no such session"])  # not listed, not found: never `purged`
        self.assertEqual(w.purged_predicate(suspended_snap()), (False, None))
        # an undefined count is not zero
        self.assertTrue(w.purge_why_not(mutated(purged_snap(), ("purge",), {})))

    def test_a_revoked_admin_grant_or_undone_agent_is_not_a_purge(self):
        """Mutation 2: a revoke or the UNDONE flag is not what makes a session purged."""
        s = suspended_snap()
        s["workers"][0]["removed"] = True
        self.assertTrue(self.w.purge_why_not(s))

    def test_native_ready_is_bound_to_the_attempt(self):
        """R4."""
        w = self.w
        a = {"operationId": OP2, "sourceWorkerId": W1, "archiveId": A2, "predecessorWorkerId": W1, "jobId": J2,
             "workerId": W2}
        self.assertIsNone(w.native_ready_why_not(resumed_snap(OP2), a))
        for missing in ("jobId", "workerId", "predecessorWorkerId"):  # an attempt that was never resolved to its job
            self.assertIsNotNone(w.native_ready_why_not(resumed_snap(OP2), dict(a, **{missing: None})), missing)
        bad = {
            "job not running": mutated(resumed_snap(OP2), ("jobs", 1, "state"), "starting"),
            "session not running": mutated(resumed_snap(OP2), ("session", "state"), "resuming"),
            "another current worker": mutated(resumed_snap(OP2), ("session", "currentWorkerId"), W1),
            "wrong predecessor": mutated(resumed_snap(OP2), ("workers", 1, "predecessor"), W2),
            "no open run": mutated(resumed_snap(OP2), ("runs", 1, "endedAt"), T0),
            "run of the old worker": mutated(resumed_snap(OP2), ("runs", 1, "workerId"), W1),
            "two open runs": mutated(resumed_snap(OP2), ("runs", 0, "endedAt"), None),
            "run elsewhere": mutated(resumed_snap(OP2), ("runs", 1, "environmentId"), W2),
            "no restore row": mutated(resumed_snap(OP2), ("restores",), []),
            "files only": mutated(resumed_snap(OP2), ("restores", 0, "mode"), "files-only"),
            "other source": mutated(resumed_snap(OP2), ("restores", 0, "sourceWorkerId"), W2),
            "other archive": mutated(resumed_snap(OP2), ("restores", 0, "selectedArchiveId"), W2) and mutated(
                mutated(resumed_snap(OP2), ("restores", 0, "selectedArchiveId"), W2), ("restores", 0,
                                                                                      "sourceArchiveId"), W2),
            "preparing": mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), "preparing"),
            "files-only-ready": mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), "files-only-ready"),
            "other attempt's job": resumed_snap(OP1),
        }
        for name, snap in bad.items():
            self.assertIsNotNone(w.native_ready_why_not(snap, a), name)
        # state running with the job running proves the bootstrap only, not the restore
        only_running = mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), "preparing")
        self.assertEqual(w.native_ready_predicate(a)(only_running), (False, None))

    def test_native_ready_has_one_refusal_per_mismatch_finding_8(self):
        """Finding 8: the operation id AND the job id agree; worker, run, carrier and native environment match; the
        ACTUAL source archive is the attempt's (a matching selection over a different source is refused). One case per
        mismatch, each failing alone."""
        w = self.w
        a = {"operationId": OP2, "sourceWorkerId": W1, "archiveId": A2, "predecessorWorkerId": W1, "jobId": J2,
             "workerId": W2}
        self.assertIsNone(w.native_ready_why_not(resumed_snap(OP2), a))
        cases = {
            "the operation id": (resumed_snap(OP1), a),
            "the recorded job id": (resumed_snap(OP2), dict(a, jobId=J1)),
            "the job is not the admin's": (mutated(resumed_snap(OP2), ("jobs", 1, "byAdmin"), False), a),
            "the recorded worker": (resumed_snap(OP2), dict(a, workerId=W1)),
            "the worker's environment": (mutated(resumed_snap(OP2), ("workers", 1, "environmentId"), CAR2), a),
            "the run's worker": (mutated(resumed_snap(OP2), ("runs", 1, "workerId"), W1), a),
            "the run's environment (the carrier)": (mutated(resumed_snap(OP2), ("runs", 1, "environmentId"), CAR2), a),
            "the session's carrier": (mutated(resumed_snap(OP2), ("session", "carrier"), CAR2), a),
            "the native environment": (mutated(resumed_snap(OP2), ("restores", 0, "nativeEnvironmentId"), CAR2), a),
            "the actual source archive": (mutated(resumed_snap(OP2), ("restores", 0, "sourceArchiveId"), W2), a),
            "the selected archive": (mutated(resumed_snap(OP2), ("restores", 0, "selectedArchiveId"), W2), a),
            "the source worker": (mutated(resumed_snap(OP2), ("restores", 0, "sourceWorkerId"), W2), a),
        }
        # each mismatch is refused for ITSELF (by its own check), not by a neighbour's. The selected archive matching while
        # the ACTUAL source differs is exactly the old either-or accept
        run, archive = ("there is not exactly one open run, of this worker, in the carrier environment",
                        "the restore's actual source or selected archive is not this attempt's archive")
        self.assertEqual({name: w.native_ready_why_not(snap, att) for name, (snap, att) in cases.items()}, {
            "the operation id": "no start job of this attempt",
            "the recorded job id": "the start job's id is not the one recorded for this attempt",
            "the job is not the admin's": "the start job is not relay-e2e-admin's",
            "the recorded worker": "the start job's worker is not the worker recorded for this attempt",
            "the worker's environment": "the worker's environment is not the session's carrier",
            "the run's worker": run, "the run's environment (the carrier)": run,
            "the session's carrier": "the worker's environment is not the session's carrier",
            "the native environment": "the restore's native environment is not the session's carrier",
            "the actual source archive": archive, "the selected archive": archive,
            "the source worker": "the restore's source worker is not this attempt's"})

    def test_a_failed_resumes_handover_is_suspended_against_its_originating_run_finding_7(self):
        """Finding 7: the successor keeps its new carrier while the predecessor's final stays pinned: the final is
        validated against its ORIGINATING run and environment, the current carrier independently."""
        w = self.w
        self.assertIsNone(w.suspended_why_not(handover_snap(), W1))
        self.assertIsNone(w.suspended_why_not(handover_snap()))
        for name, snap in {
            "the carrier is not held": mutated(handover_snap(), ("envs", 1, "storageReserved"), False),
            "the carrier's compute is reserved": mutated(handover_snap(), ("envs", 1, "computeReserved"), True),
            "the carrier's provider runs": mutated(handover_snap(), ("envs", 1, "providerState"), "running"),
            "the carrier's credentials are live": mutated(handover_snap(), ("envs", 1, "credentialsRevoked"), False),
            "the final has no originating run": mutated(handover_snap(), ("runs", 0, "environmentId"), CAR2),
            "the final is past the cutoff": mutated(handover_snap(), ("session", "suspendCutoff"),
                                                    "2026-12-16T09:59:00.000000Z"),
        }.items():
            self.assertIsNotNone(w.suspended_why_not(snap, W1), name)

    def test_a_reason_never_quotes_a_database_value(self):
        """Finding 12: the predicates' reasons are printed, so they name a state only from the hub's own enums."""
        w = self.w
        a = {"operationId": OP2, "sourceWorkerId": W1, "archiveId": A2, "predecessorWorkerId": W1, "jobId": J2,
             "workerId": W2}
        texts = [w.suspended_why_not(mutated(suspended_snap(), ("session", "state"), SECRET)),
                 *[w.suspended_why_not(mutated(suspended_snap(), ("final", k), SECRET))
                   for k in ("state", "recoveryStatus", "reason", "captureKind")],
                 *w.purge_why_not(mutated(purged_snap(), ("session", "state"), SECRET)),
                 w.native_ready_why_not(mutated(resumed_snap(OP2), ("jobs", 1, "state"), SECRET), a),
                 w.native_ready_why_not(mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), SECRET), a)]
        for text in texts:
            self.assertTrue(text)
            for part in SECRET.split("_"):
                self.assertNotIn(part, text)

    def test_a_grace_expiry_is_attributed_only_with_all_of_its_evidence_finding_9(self):
        """R11: grace_expired needs the hub's own end reason, the deadline that is the Suspend plus its frozen grace, a
        journal with no Delete by anyone, and no Delete record of ANY status on this workstation, close's included."""
        w = self.w
        w.STATE_DIR = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, w.STATE_DIR, True)
        expired = mutated(suspended_snap(), ("session", "state"), "deleting")
        expired["session"]["endReason"] = "grace_expired"
        expired["journal"] = [{"operationId": OP1, "action": "suspend", "byAdmin": True, "createdAt": T0}]
        self.assertEqual(w.deletion_cause(expired), "grace_expired")
        self.assertEqual(w.deletion_cause(dict(purged_snap(), session=dict(expired["session"], state="deleted"))),
                         "grace_expired")
        for name, snap in {
            "another end reason": mutated(expired, ("session", "endReason"), "administrator_delete"),
            "the deadline is not the Suspend plus its grace": mutated(expired, ("session", "graceSeconds"), 120),
            "no deadline": mutated(expired, ("session", "deleteAfter"), None),
            "no suspended_at": mutated(expired, ("session", "suspendedAt"), None),
            "a Delete in the journal, anyone's": mutated(expired, ("journal",), expired["journal"] + [
                {"operationId": OP2, "action": "delete", "byAdmin": False, "createdAt": T0}]),
            "a journal action this tool does not know": mutated(expired, ("journal", 0, "action"), "purge"),
            "no journal": mutated(expired, ("journal",), None),
        }.items():
            self.assertEqual(w.deletion_cause(snap), "unknown", name)
        for snap in (None, suspended_snap(), running_snap()):
            self.assertIsNone(w.deletion_cause(snap))
        sent, yes = {"until": 2, "dispatchedAt": 1, "sentCount": 1}, {"firstResponse": {"accepted": True, "status": 200}}
        records = {"reserved": {}, "uncertain": sent, "accepted": {**sent, **yes}, "settled": {**sent, **yes}, "lost": sent,
                   "refused": {**sent, "firstResponse": {"status": 409, "code": "resume_in_progress"}}}
        self.assertEqual(set(records), set(w.REQUEST_STATUSES))
        for status, fields in [*records.items(), ("settled", {})]:
            # any Delete record of ours taints it, even one that was never sent (reserved, or settled by another's purge)
            w.update_state(lambda d: d["requests"].clear())
            w.request_reserve(f"delete/{REF}/1", "delete", OP2, HOLDER)
            w.request_update(f"delete/{REF}/1", status=status, **fields)
            self.assertEqual(w.deletion_cause(expired), "unknown", status)
        w.update_state(lambda d: d["requests"].clear())
        w.request_reserve(f"delete/{K4}/{S2}/1", "delete", OP2, HOLDER)  # another session's does not
        self.assertEqual(w.deletion_cause(expired), "grace_expired")

    def test_a_failed_attempt_is_a_failed_job_a_failed_restore_or_a_return_to_suspended(self):
        a = {"operationId": OP2, "sourceWorkerId": W1, "archiveId": A2, "jobId": J2}
        w = self.w
        self.assertIsNone(w.attempt_failure(resumed_snap(OP2), a))
        self.assertTrue(w.attempt_failure(mutated(resumed_snap(OP2), ("jobs", 1, "state"), "failed"), a))
        self.assertTrue(w.attempt_failure(mutated(resumed_snap(OP2), ("jobs", 1, "state"), "cancelled"), a))
        self.assertTrue(w.attempt_failure(mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), "failed"), a))
        back = resumed_snap(OP2)
        back["session"]["state"] = "suspended"
        back["runs"][1]["endedAt"] = T0
        self.assertTrue(w.attempt_failure(back, a))

    def test_ownership_is_the_databases_and_mixed_sessions_are_not_ours(self):
        """R7."""
        w = self.w
        self.assertIsNone(w.own_refusal(running_snap(), K4))
        for name, snap in {
            "no snapshot": None,
            "other installation": mutated(running_snap(), ("session", "installationId"), K3),
            "no admin row": mutated(running_snap(), ("adminUsers",), 0),
            "two admin rows": mutated(running_snap(), ("adminUsers",), 2),
            "worker not the admin's": mutated(running_snap(), ("workers", 0, "createdByAdmin"), False),
            "worker has another job": mutated(running_snap(), ("workers", 0, "otherStartJobs"), True),
            "job not the admin's": mutated(running_snap(), ("jobs", 0, "byAdmin"), False),
            "nothing names it": mutated(mutated(running_snap(), ("workers",), []), ("jobs",), []),
            "createdByAdmin unknown": mutated(running_snap(), ("workers", 0, "createdByAdmin"), None),
        }.items():
            self.assertIsNotNone(w.own_refusal(snap, K4), name)
        row = {"sessionId": S, "installationId": K4, "adminUsers": 1, "myJobs": 1, "foreignJobs": 0, "workers": 1,
               "foreignWorkers": 0}
        self.assertEqual(w.owned_class(row, K4), (True, None))
        for over in ({"foreignJobs": 1}, {"foreignWorkers": 1}, {"adminUsers": 0}, {"adminUsers": 2},
                     {"installationId": K3}, {"myJobs": 0, "workers": 0}):
            self.assertFalse(w.owned_class(dict(row, **over), K4)[0], over)
        # a job-less session whose workers are the admin's, and a job-only session: both ours
        self.assertTrue(w.owned_class(dict(row, myJobs=0), K4)[0])
        self.assertTrue(w.owned_class(dict(row, workers=0), K4)[0])


# ---- a small purpose-built SQL reader: enough of the grammar the READ_SQL constants use to know, for each FROM and JOIN
# target of each SELECT, which predicates are ITS OWN. Anything it cannot read raises, so a statement is never skipped.
SQL_TOKEN = re.compile(r"""\s+|:'\w+'|'(?:[^']|'')*'|::\w+(?:\(\d+(?:,\s*\d+)?\))?|[A-Za-z_]\w*|\d+(?:\.\d+)?"""
                       r"""|->>|->|\|\||<>|<=|>=|[-+*/<>=(),.]""")
CLAUSE_ENDS = ("WHERE", "GROUP", "ORDER", "LIMIT", "HAVING")
JOIN_WORDS = ("JOIN", "LEFT", "RIGHT", "FULL", "INNER", "CROSS", "OUTER")


def sql_tree(sql):
    """The statement as nested lists: one list per pair of parentheses, keywords in upper case."""
    stack, at = [[]], 0
    while at < len(sql):
        m = SQL_TOKEN.match(sql, at)
        if not m:
            raise ValueError(f"unreadable SQL at {sql[at:at + 30]!r}")
        tok, at = m.group(0), m.end()
        if tok.isspace():
            continue
        if tok == "(":
            stack.append([])
        elif tok == ")":
            group = stack.pop()
            stack[-1].append(group)
        else:
            stack[-1].append(tok.upper() if tok.upper() in SQL_WORDS else tok)
    if len(stack) != 1:
        raise ValueError("unbalanced parentheses")
    return stack[0]


SQL_WORDS = frozenset(CLAUSE_ENDS + JOIN_WORDS + ("SELECT", "WITH", "AS", "FROM", "ON", "AND", "OR", "NOT", "UNION", "ALL",
                                                  "DISTINCT", "IS", "EXISTS", "IN", "CASE", "WHEN", "THEN", "ELSE", "END"))


def split_at(tokens, word):
    """The runs of `tokens` between the top-level `word`s."""
    runs = [[]]
    for t in tokens:
        if t == word:
            runs.append([])
        else:
            runs[-1].append(t)
    return runs


def conjuncts(tokens):
    """The top-level AND terms of a condition; none at all when it has a top-level OR (then no term must hold)."""
    return [] if "OR" in tokens else split_at(tokens, "AND")


class TenantScopes:
    """Every (table, alias) of a statement whose rows no predicate of its own SELECT confines to the tenant, and every
    table read. An alias is confined by `alias.tenant_id = :'tenant'::uuid`, or by `= other.tenant_id` with a confined
    alias of the same or an enclosing SELECT, as a top-level AND term of WHERE or of an inner JOIN's ON; a LEFT JOIN's
    ON confines only the table it joins."""

    def __init__(self, sql, tables):
        self.tables, self.violations, self.read, self.ctes = tables, [], set(), set()
        self.select(sql_tree(sql), {})

    def select(self, toks, outer):
        if toks[0] == "WITH":
            at = 1
            while True:
                name, as_, body = toks[at], toks[at + 1], toks[at + 2]
                if as_ != "AS" or not isinstance(body, list):
                    raise ValueError("unreadable WITH")
                self.ctes.add(name)
                self.select(body, {})
                at += 3
                if toks[at] != ",":
                    break
                at += 1
            toks = toks[at:]
        for branch in split_at(toks, "UNION"):
            self.branch(branch[1:] if branch[0] == "ALL" else branch, outer)

    def branch(self, toks, outer):
        if toks[0] != "SELECT":
            raise ValueError(f"not a SELECT: {toks[:3]}")
        froms = [i for i, t in enumerate(toks) if t == "FROM" and toks[i - 1] != "DISTINCT"]  # not IS DISTINCT FROM
        if len(froms) > 1:
            raise ValueError("two FROM clauses in one SELECT")
        if not froms:
            return self.groups(toks, outer)
        ends = [i for i, t in enumerate(toks) if t in CLAUSE_ENDS and i > froms[0]] + [len(toks)]
        entries = self.entries(toks[froms[0] + 1:ends[0]])
        where = []
        if ends[0] < len(toks) and toks[ends[0]] == "WHERE":
            where = toks[ends[0] + 1:ends[1]]
        hard = conjuncts(where) + [c for e in entries if e["kind"] == "INNER" for c in conjuncts(e["on"])]
        bound = {a: ok for a, ok in outer.items()}
        bound.update({e["alias"]: False for e in entries})  # an inner alias shadows an outer one of the same name
        while True:
            new = {e["alias"] for e in entries if not bound[e["alias"]] and any(
                self.confines(c, e["alias"], bound) for c in hard + (conjuncts(e["on"]) if e["kind"] == "LEFT" else []))}
            if not new:
                break
            bound.update({a: True for a in new})
        for e in entries:
            if isinstance(e["table"], list):
                self.select(e["table"], outer)  # a derived table sees only the enclosing SELECTs
            elif e["table"] not in self.ctes:
                self.read.add(e["table"])
                if e["table"] in self.tables and not bound[e["alias"]]:
                    self.violations.append(f"{e['table']} {e['alias']}")
        self.groups(toks[:froms[0]] + [t for e in entries for t in e["on"]] + toks[ends[0]:], bound)

    @staticmethod
    def confines(c, alias, bound):
        if c == [alias, ".", "tenant_id", "=", ":'tenant'", "::uuid"]:
            return True
        if len(c) != 7 or c[1:4] != [".", "tenant_id", "="] or c[5:] != [".", "tenant_id"] or alias not in (c[0], c[4]):
            return False
        other = c[4] if c[0] == alias else c[0]
        return other != alias and bound.get(other, False)

    @staticmethod
    def entries(toks):
        out, at, kind = [], 0, "INNER"
        while at < len(toks):
            table = toks[at]
            at += 1
            if at < len(toks) and toks[at] == "AS":
                at += 1
            alias = table
            if at < len(toks) and isinstance(toks[at], str) and toks[at] not in SQL_WORDS and toks[at] != ",":
                alias = toks[at]
                at += 1
            if isinstance(alias, list):
                raise ValueError("a derived table without an alias")
            on = []
            if at < len(toks) and toks[at] == "ON":
                at += 1
                while at < len(toks) and toks[at] not in JOIN_WORDS and toks[at] != ",":
                    on.append(toks[at])
                    at += 1
            out.append({"table": table, "alias": alias, "kind": kind, "on": on})
            words = []
            while at < len(toks) and (toks[at] in JOIN_WORDS or toks[at] == ","):
                words.append(toks[at])
                at += 1
            if at < len(toks) and not words:
                raise ValueError(f"unreadable FROM at {toks[at:at + 3]}")
            # RIGHT and FULL confine nothing here: no such join is used, and none would be guessed at
            kind = "LEFT" if "LEFT" in words else "OTHER" if {"RIGHT", "FULL"} & set(words) else "INNER"
        return out

    def groups(self, toks, env):
        for t in toks:
            if isinstance(t, list) and t:
                self.select(t, env) if t[0] in ("SELECT", "WITH") else self.groups(t, env)


def tenant_violations(sql, tables):
    return TenantScopes(sql, tables).violations


class Sql(Quiet):
    """Mutation 19: every statement is read-only, tenant-scoped and free of secrets; psql_read forces READ ONLY."""

    def setUp(self):
        super().setUp()
        self.w = load("relay_e2e_window_2b_sql", ROOT / "scripts" / "relay-e2e-window.py")

    TENANT_TABLES = ("cluster_sessions", "workers", "agent_archives", "agent_archive_pins", "agent_restores",
                     "cluster_start_jobs", "cluster_session_runs", "cluster_session_operations",
                     "agent_environments", "worker_physical_slots", "agent_git_repositories", "agent_git_pushes",
                     "agent_archive_sessions", "worker_environments", "cluster_session_tenant_settings",
                     "cluster_session_installation_settings", "cluster_slots")

    def test_every_statement_is_one_select_without_writes_or_stars_or_secrets(self):
        for name, sql in self.w.READ_SQL.items():
            self.assertRegex(sql.lstrip(), r"^(SELECT|WITH)\b", name)
            self.assertNotIn(";", sql, name)
            self.assertIsNone(re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|COPY|GRANT|TRUNCATE|CALL|DO)\b",
                                        re.sub(r"'[^']*'", "''", sql), re.I), name)
            self.assertIsNone(re.search(r"SELECT\s+\*|\.\*", sql), name)
            self.assertIsNone(re.search(r"hash|secret|token|password|credential_|key_material|config", sql, re.I)
                              if name != "session" else re.search(r"hash|secret|token|password|key_material", sql,
                                                                  re.I), name)

    def test_every_tenant_table_is_scoped_to_the_tenant_statement_by_statement(self):
        """Finding 17: each FROM/JOIN target of each SELECT scope is checked against ITS OWN WHERE/ON predicates (a
        purpose-built tokenizer; an alias reused in another scope proves nothing)."""
        for name, sql in self.w.READ_SQL.items():
            if name == "tenant":
                continue
            scopes = TenantScopes(sql, self.TENANT_TABLES)
            self.assertEqual(scopes.violations, [], name)
            # every table a statement reads is on one of two lists: tenant-scoped, or the global users
            self.assertLessEqual(scopes.read, set(self.TENANT_TABLES) | {"users"}, name)
            self.assertIn(":'tenant'::uuid", sql, name)
        read = {t for n, sql in self.w.READ_SQL.items() if n != "tenant" for t in TenantScopes(sql, ()).read}
        self.assertEqual(read, set(self.TENANT_TABLES) | {"users"})  # and no listed one is stale

    def test_dropping_any_one_tenant_predicate_is_caught(self):
        """Each `x.tenant_id = :'tenant'::uuid` of every statement, replaced alone by a predicate that confines nothing."""
        for name, sql in self.w.READ_SQL.items():
            if name == "tenant":
                continue
            found = list(re.finditer(r"\b\w+\.tenant_id = :'tenant'::uuid", sql))
            self.assertTrue(found, name)
            for m in found:
                broken = sql[:m.start()] + "1 = 1" + sql[m.end():]
                self.assertTrue(tenant_violations(broken, self.TENANT_TABLES), (name, sql[m.start() - 60:m.end()]))

    def test_the_tokenizer_catches_what_a_file_wide_regex_would_pass(self):
        """The checker itself, on small statements: a reused alias, a predicate hidden under OR, a LEFT JOIN's ON
        standing in for the first table's WHERE, a missing predicate; and the accepted shapes."""
        T = self.TENANT_TABLES
        ok = ("SELECT 1 FROM workers w WHERE w.tenant_id = :'tenant'::uuid AND w.id = 1",
              "SELECT 1 FROM workers w JOIN agent_archives a ON a.tenant_id = w.tenant_id AND a.worker_id = w.id "
              "WHERE w.tenant_id = :'tenant'::uuid",
              "SELECT (SELECT count(1) FROM cluster_session_runs r WHERE r.tenant_id = :'tenant'::uuid AND r.x = 1) "
              "FROM cluster_sessions s WHERE s.tenant_id = :'tenant'::uuid",
              "WITH s AS (SELECT s0.id FROM cluster_sessions s0 WHERE s0.tenant_id = :'tenant'::uuid) "
              "SELECT 1 FROM s WHERE EXISTS (SELECT 1 FROM workers w WHERE w.tenant_id = :'tenant'::uuid)",
              "SELECT 1 FROM cluster_sessions s WHERE s.tenant_id = :'tenant'::uuid AND EXISTS "
              "(SELECT 1 FROM workers w WHERE w.tenant_id = s.tenant_id AND w.logical_session_id = s.id)")
        for sql in ok:
            self.assertEqual(tenant_violations(sql, T), [], sql)
        bad = {
            "no predicate": "SELECT 1 FROM workers w WHERE w.id = 1",
            "the alias is reused: the OTHER scope's predicate does not count":
                "SELECT (SELECT count(1) FROM cluster_session_runs r WHERE r.tenant_id = :'tenant'::uuid), "
                "(SELECT count(1) FROM agent_restores r WHERE r.worker_id = 1) FROM cluster_sessions s "
                "WHERE s.tenant_id = :'tenant'::uuid",
            "the predicate is under an OR":
                "SELECT 1 FROM workers w WHERE w.tenant_id = :'tenant'::uuid OR w.id = 1",
            "the predicate is another table's":
                "SELECT 1 FROM workers w JOIN agent_archives a ON a.tenant_id = :'tenant'::uuid WHERE w.id = 1",
            "a LEFT JOIN's ON does not scope the first table":
                "SELECT 1 FROM workers w LEFT JOIN agent_archives a ON a.tenant_id = :'tenant'::uuid AND "
                "w.tenant_id = :'tenant'::uuid",
            "equal to an unbound alias":
                "SELECT 1 FROM workers w JOIN agent_archives a ON a.tenant_id = w.tenant_id WHERE w.id = 1",
            "a CTE body without it":
                "WITH x AS (SELECT w.id FROM workers w WHERE w.id = 1) SELECT 1 FROM x",
            "a subquery with a shadowing alias":
                "SELECT 1 FROM workers w WHERE w.tenant_id = :'tenant'::uuid AND EXISTS "
                "(SELECT 1 FROM agent_archives w WHERE w.id = 1)",
            "a UNION branch without it":
                "SELECT j.id FROM cluster_start_jobs j WHERE j.tenant_id = :'tenant'::uuid UNION "
                "SELECT w.id FROM workers w WHERE w.id = 1",
        }
        for why, sql in bad.items():
            self.assertTrue(tenant_violations(sql, T), why)

    def test_the_ledgers_count_a_restore_whose_worker_was_never_created_finding_19(self):
        """An Add that restores commits its job, its restore and its pin (on another agent's archive) before the approval
        that creates the worker. Both statements find them by the JOB's worker id, and the pin by its owner."""
        for name, session in (("session", ":'session'::uuid"), ("candidates", "s.id")):
            sql = self.w.READ_SQL[name]
            ledger = {k: sql[sql.index(f"'{k}', ", sql.index("'openRuns', ")):].split(", '", 1)[0] + sql[sql.index(
                f"'{k}', ", sql.index("'openRuns', ")):][:900] for k in ("liveRestores", "livePins")}
            jobs = ("SELECT lj.worker_id FROM cluster_start_jobs lj WHERE lj.tenant_id = :'tenant'::uuid AND "
                    f"lj.logical_session_id = {session})")
            self.assertRegex(ledger["liveRestores"], r"FROM agent_restores x WHERE [^A]+AND x\.worker_id IN \(")
            self.assertIn(jobs, ledger["liveRestores"], name)
            self.assertIn("OR x.owner_id IN (", ledger["livePins"], name)
            self.assertIn(jobs, ledger["livePins"], name)

    def test_what_the_admin_created_is_found_whoever_approved_it(self):
        """Ownership (creator AND approver) permits a write; it must not decide what `open` and `close` get to see."""
        sql, snap = self.w.READ_SQL["candidates"], self.w.READ_SQL["session"]
        made = "EXISTS (SELECT 1 FROM adm WHERE adm.id = j.actor_id)"
        mine = f"({made} AND EXISTS (SELECT 1 FROM adm WHERE adm.id = j.approved_by))"
        self.assertIn(f", {mine} AS mine, {made} AS made FROM cluster_start_jobs j ", sql)
        self.assertEqual((snap.count(mine), snap.count(made)), (3, 3))  # what a write needs is as strict as before
        self.assertIn("'actorJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND cj.made)", sql)
        for start, end, n in (("'adminWorkers', ", "'foreignWorkers', ", 1),
                              ("'orphans', ", "FROM cluster_sessions s ", 2)):
            part = sql[sql.index(start):sql.index(end)]
            self.assertEqual((part.count(made), part.count("approved_by")), (n, 0), start)

    def test_a_pin_is_ours_only_by_every_condition_of_own_refusal(self):
        """`close --release-own-manual-pins` trusts `owned`, in the listing and in the read right before the write (one
        statement for both): each condition is a term of its own that must hold, read as a tree, not as text."""
        w = self.w
        sql, t = w.READ_SQL["own_pins"], ":'tenant'::uuid"
        (owned,) = sql_tree(sql[sql.index("'owned', ") + 9:sql.index(") ORDER BY p.created_at")])
        one_admin, worker, one_session, sessions = split_at(owned, "AND")
        self.assertEqual(one_admin, sql_tree("(SELECT count(1) FROM adm) = 1"))
        self.assertEqual(worker, sql_tree("NOT " + w._foreign_worker("w")))
        self.assertEqual(one_session, sql_tree("(SELECT count(1) FROM ln WHERE ln.wid = w.id) <= 1"))
        self.assertEqual(sessions, sql_tree(
            "NOT EXISTS (SELECT 1 FROM ln WHERE ln.wid = w.id AND NOT (ln.sid IS NOT DISTINCT FROM w.logical_session_id AND "
            f"EXISTS (SELECT 1 FROM cluster_sessions cs WHERE cs.tenant_id = {t} AND cs.id = ln.sid AND "
            "cs.installation_id = :'inst'::uuid) AND "
            f"NOT EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = {t} AND j.logical_session_id = ln.sid AND NOT "
            f"{w._mine('j')}) AND NOT EXISTS (SELECT 1 FROM workers w2 WHERE w2.tenant_id = {t} AND "
            f"w2.logical_session_id = ln.sid AND {w._foreign_worker('w2')})))"))
        # `ln`: the sessions the worker's own row names, and those its start jobs name
        ctes = sql_tree(sql)
        self.assertEqual(ctes[ctes.index("ln") + 2], sql_tree(
            f"SELECT l0.id AS wid, l0.logical_session_id AS sid FROM workers l0 WHERE l0.tenant_id = {t} AND "
            "l0.logical_session_id IS NOT NULL UNION SELECT l1.worker_id AS wid, l1.logical_session_id AS sid "
            f"FROM cluster_start_jobs l1 WHERE l1.tenant_id = {t} AND l1.logical_session_id IS NOT NULL"))

    def test_the_tenant_lookup_is_the_only_statement_without_the_predicate_and_returns_ids_only(self):
        self.assertNotIn(":'tenant'", self.w.READ_SQL["tenant"])
        self.assertIn("e.installation_id = :'inst'::uuid", self.w.READ_SQL["tenant"])
        self.assertNotIn("workers", self.w.READ_SQL["tenant"])

    def test_numerics_and_names_are_exact_text_or_digests(self):
        sql = self.w.READ_SQL["session"]
        self.assertIn("'runningSecondsTotal', s.running_seconds_total::text", sql)
        self.assertIn("'sessionCapSeconds', s.running_cap_seconds::text", sql)
        self.assertIn("'nameDigest', encode(sha256(convert_to(s.name, 'UTF8')), 'hex')", sql)
        self.assertEqual(re.findall(r"\b\w+\.name\b", sql), ["s0.name", "s.name"])  # the CTE's column, and that digest

    def test_psql_read_runs_one_read_only_repeatable_read_snapshot_with_the_tenant_set(self):
        w, seen = self.w, {}

        def fake_run(argv, stdin=None, check=True, timeout=0, what=""):
            seen.update(argv=argv, stdin=stdin.decode(), timeout=timeout)
            return b"{}\n"
        w.run = fake_run
        w.psql_read("SELECT 1", tenant=K4, subject="s")
        self.assertIn("READ ONLY", seen["stdin"])
        self.assertIn("REPEATABLE READ", seen["stdin"])
        self.assertIn("set_config('relay.tenant_id', :'tenant', true)", seen["stdin"])
        self.assertTrue(seen["stdin"].rstrip().endswith("COMMIT;"))
        self.assertIn("-q", seen["argv"])
        self.assertIn(f"tenant={K4}", seen["argv"])
        for bad in ("UPDATE workers SET name = 'x'", "SELECT 1; DROP TABLE workers", "", "DELETE FROM workers"):
            with self.assertRaises(SystemExit, msg=bad):
                w.psql_read(bad, tenant=K4)
        with self.assertRaises(SystemExit):  # no tenant variable, no query
            w.psql_read("SELECT 1")

    def test_db_read_passes_the_tenant_of_the_pinned_installation_only(self):
        w, calls = self.w, []
        w._TENANTS.clear()
        w.psql = lambda sql, _t=0, **p: json.dumps([K3])  # the tenant lookup
        w.psql_read = lambda sql, _t=0, **p: (calls.append(p), "[]")[1]
        w.db_read("candidates", K4)
        self.assertEqual((calls[0]["tenant"], calls[0]["inst"], calls[0]["subject"]),
                         (K3, K4, w.ADMIN_SUBJECT))
        for rows in ("[]", json.dumps([K3, K3]), json.dumps(["not-a-uuid"])):
            w._TENANTS.clear()
            w.psql = lambda sql, _t=0, rows=rows, **p: rows
            with self.assertRaises(SystemExit):
                w.installation_tenant(K4)


class HubCodes(Quiet):
    REQUIRED = ("session_cap_reached", "session_state_conflict", "suspended_cap_reached", "session_capture_required",
                "session_deletion_due", "session_resume_required", "session_slot_mismatch", "session_slots_held",
                "session_purge_required", "session_worker_mismatch", "resume_in_progress", "operation_conflict",
                "durable_start_unavailable", "restore_incompatible")

    def test_the_v025_codes_the_ops_depend_on_are_in_the_allowlist(self):
        t = load("relay_e2e_call_codes", ROOT / "scripts" / "relay-e2e-call.py").__dict__
        for code in self.REQUIRED:
            self.assertIn(code, t["HUB_CODES"], code)

    def test_only_codes_the_request_itself_throws_settle_it_finding_4(self):
        """Each op's refusals are codes its own v0.25 handler throws, all in the allowlist; none is a code that proves
        nothing (unknown, authentication, another id's use) or that only another op throws."""
        w = load("relay_e2e_window_codes", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual(set(w.REFUSAL_CODES), {"suspend", "stop", "delete", "resume"})
        for kind, codes in w.REFUSAL_CODES.items():
            self.assertLessEqual(codes, w.call_tools().HUB_CODES, kind)
            self.assertFalse(codes & {"unknown", "FORBIDDEN", "UNAUTHENTICATED", "ORIGIN_DENIED", "NOT_FOUND",
                                      "not_found", "operation_conflict", "rate_limited", "REQUEST_FAILED"}, kind)
        self.assertEqual(w.REFUSAL_CODES["delete"], {"resume_in_progress"})
        self.assertNotIn("session_worker_mismatch", w.REFUSAL_CODES["suspend"])  # only a Stop names its worker
        for st, code in ((409, "unknown"), (409, None), (401, "session_state_conflict"), (403, "session_state_conflict"),
                         (429, "session_state_conflict"), (408, "session_state_conflict"), (503, "session_state_conflict"),
                         (200, "session_state_conflict"), (409, "worker_limit"), (None, "session_state_conflict")):
            out = {"sent": True, "status": st, "error": {"code": code}}
            self.assertIsNone(w.applicable_refusal("suspend", out), (st, code))
        good = {"sent": True, "status": 409, "error": {"code": "session_state_conflict"}}
        self.assertEqual(w.applicable_refusal("suspend", good), "session_state_conflict")
        for sent in (None, False, "true"):
            self.assertIsNone(w.applicable_refusal("suspend", dict(good, sent=sent)), sent)

    def test_the_old_codes_are_all_still_there(self):
        """The allowlist is the v0.24 literal of the source and the v0.25 additions, and nothing else."""
        path = ROOT / "scripts" / "relay-e2e-call.py"
        t = load("relay_e2e_call_codes2", path).__dict__
        old = next(ast.literal_eval(n.value.args[0]) for n in ast.parse(path.read_text(encoding="utf-8")).body
                   if isinstance(n, ast.Assign) and n.targets[0].id == "HUB_CODES")
        self.assertEqual(old & t["HUB_CODES_V025"], set())
        self.assertEqual(t["HUB_CODES"], old | t["HUB_CODES_V025"])

    def test_the_session_state_enum_is_the_hubs(self):
        t = load("relay_e2e_call_enum", ROOT / "scripts" / "relay-e2e-call.py").__dict__
        self.assertEqual(tuple(t["LOGICAL_SESSION_STATES"]),
                         ("starting", "running", "suspending", "suspended", "resuming", "deleting", "deleted"))


class TwoBCall(Quiet):
    """relay-e2e-call.py's session ops against a mocked hub."""

    def setUp(self):
        super().setUp()
        self.t = load("relay_e2e_call_2b", ROOT / "scripts" / "relay-e2e-call.py")

    class Client:
        def __init__(self, answers):
            self.answers, self.sent = answers, []

        def api(self, method, path, payload=None):
            self.sent.append((method, path, payload))
            a = self.answers
            a = a(method, path) if callable(a) else a
            if isinstance(a, Exception):
                raise a
            return a

    def test_session_action_is_one_post_and_accepted_is_not_done(self):
        c = self.Client((200, {"accepted": True}))
        rc, out = self.t.session_action(c, K4, S, "suspend", OP1, None)
        self.assertEqual((rc, out["accepted"], out["sent"]), (0, True, True))
        self.assertEqual(c.sent, [("POST", f"/api/clusters/sessions/{S}/suspend", {"operationId": OP1})])
        for answer in ((200, {"accepted": False}), (200, {}), (200, [])):
            rc, out = self.t.session_action(self.Client(answer), K4, S, "delete", OP1, None)
            self.assertEqual((rc, out["accepted"]), (1, False))

    def test_a_coded_refusal_and_a_lost_answer_are_told_apart(self):
        rc, out = self.t.session_action(self.Client((409, {"code": "session_state_conflict"})), K4, S, "suspend",
                                        OP1, None)
        self.assertEqual((rc, out["status"], out["error"]["code"]), (1, 409, "session_state_conflict"))
        rc, out = self.t.session_action(self.Client(OSError("reset")), K4, S, "suspend", OP1, None)
        self.assertEqual((rc, out["sent"], "status" in out), (1, True, False))

    def test_a_write_at_or_after_until_sends_nothing(self):
        c = self.Client((200, {"accepted": True}))
        rc, out = self.t.session_action(c, K4, S, "delete", OP1, time.time() - 1)
        self.assertEqual((rc, out["sent"], c.sent), (1, False, []))
        c = self.Client((200, {}))
        rc, out = self.t.slot_access(c, K4, 1, "relay-only", OP, time.time() - 1)
        self.assertEqual((rc, out["sent"], c.sent), (1, False, []))
        rc, out = self.t.revoke_agent(c, W1, OP, time.time() - 1)
        self.assertEqual((rc, out["sent"], c.sent), (1, False, []))

    def test_session_action_refuses_other_actions(self):
        with self.assertRaises(ValueError):
            self.t.session_action(self.Client((200, {})), K4, S, "cap", OP1, None)

    def test_the_session_list_is_reduced_and_names_are_digests(self):
        item = {"id": S, "name": "pw-web-s01", "state": "suspended", "slot": SLOT, "workerId": W1,
                "sourceWorkerId": None, "archiveId": A2, "capturedAt": 1765900000000, "held": True,
                "deleteAfter": 1765990000000, "remainingSeconds": "-12.500000", "capSeconds": "3600.000000",
                "error": "resume_failed", "extra": SECRET}
        rc, out = self.t.sessions(self.Client((200, {"enabled": True, "items": [item]})), K4)
        self.assertEqual(rc, 0)
        text = json.dumps(out)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("pw-web-s01", text)
        row = out["sessions"][0]
        self.assertEqual((row["state"], row["remainingSeconds"], row["error"]), ("suspended", "-12.500000",
                                                                               "resume_failed"))
        bad = dict(item, state="exploding", remainingSeconds=1.5, capSeconds="1e3", error="x" * 80)
        rc, out = self.t.sessions(self.Client((200, {"enabled": True, "items": [bad]})), K4)
        row = out["sessions"][0]
        self.assertEqual([row[k] for k in ("state", "remainingSeconds", "capSeconds", "error")], [None] * 4)
        self.assertEqual(row["inexact"], ["remainingSeconds"])
        self.assertFalse(self.t.session_item_ok(row))  # and the window publishes nothing of a list with it

    def test_a_malformed_list_item_is_kept_as_null_never_dropped_finding_11(self):
        good = {"id": S, "name": "x", "state": "running", "slot": SLOT}
        for junk in ("junk", None, 7, [], {}, {"id": "nope"}):
            rc, out = self.t.sessions(self.Client((200, {"enabled": True, "items": [good, junk]})), K4)
            self.assertEqual((rc, [self.t.session_item_ok(x) for x in out["sessions"]]), (0, [True, False]), junk)
            self.assertIsNone(out["sessions"][1], junk)
        for body in ({"enabled": True}, {"enabled": True, "items": {}}, {"enabled": "yes", "items": []}, []):
            rc, out = self.t.sessions(self.Client((200, body)), K4)
            self.assertEqual((rc, "sessions" in out), (1, False), body)
        item = self.t.session_item(good)
        for bad in (dict(item, extra=1), {k: v for k, v in item.items() if k != "held"}, dict(item, state=None),
                    dict(item, slot=None), dict(item, name="pw-web-s01"), dict(item, sessionId=S + "\n"), None, "x"):
            self.assertFalse(self.t.session_item_ok(bad), bad)

    def test_a_failure_is_a_fixed_category_and_never_its_text_finding_12(self):
        """main(): a login page's or the hub's text (a Fail's message) never reaches stdout."""
        for stage, want in (("login", "login-failed"), ("op", "call-failed")):
            t = load("relay_e2e_call_cat", ROOT / "scripts" / "relay-e2e-call.py")

            class Fail(Exception):
                pass

            def boom(*_a, **_k):
                raise Fail(f"Invalid user <b>{SECRET}</b> token={SECRET}")
            fake = mock.Mock(Fail=Fail, login=boom if stage == "login" else (lambda *_a: None),
                             logout=lambda c: ("no session", True))
            fake.Client = lambda relay: mock.Mock(api=boom)
            t._admin_call = lambda fake=fake: fake
            argv = ["x", "--username", "u", "sessions", "ailab-k8s-4"]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdin", io.StringIO("pw\n")), \
                    mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(t.main(), 2)
            self.assertEqual(json.loads(out.getvalue()), {"op": "sessions", "error": want, "logout": "no session"})

    def test_a_disabled_switch_is_reported_not_an_error_of_the_tool(self):
        rc, out = self.t.sessions(self.Client((409, {"code": "durable_start_unavailable"})), K4)
        self.assertEqual((rc, out["disabled"]), (1, True))
        rc, out = self.t.sessions(self.Client((200, {"enabled": False, "items": []})), K4)
        self.assertEqual((rc, out["enabled"], out["sessions"]), (0, False, []))

    def test_a_resume_names_its_attempt_and_sends_the_session_id(self):
        sent = []
        t = self.t
        view = t.preview_view(hub_preview(), K4, W1, A2, "native")
        restore = {"archiveId": A2, "sha256": view["selection"]["sha256"], "acceptedOmissions": view["acceptedOmissions"],
                   "mode": "native", "previewDigest": t.view_digest(view)}

        def api(method, path, payload=None):
            sent.append((method, path, payload))
            if method == "GET":
                return 200, hub_preview()
            return 202, {"jobId": J2, "installationId": K4, "name": "pw-web-s01-a2", "requestedSlot": SLOT,
                         "state": "queued", "workerId": W2}
        c = mock.Mock(api=api)
        rc, out = t.add_agent(c, K4, OP2, 0, slot=1, restore_from=W1, capture_interval=900, restore=restore,
                              until=None, session_id=S, attempt=2)
        self.assertEqual((rc, out["polled"]), (0, False))
        body = sent[-1][2]
        self.assertEqual([body.get(k) for k in ("name", "sessionId", "slot")], ["pw-web-s01-a2", S, SLOT])
        self.assertEqual(out["sentBody"], body)
        with self.assertRaises(ValueError):
            t.add_agent(c, K4, OP2, 0, slot=1, restore_from=None, session_id=S)  # no native restore
        with self.assertRaises(ValueError):
            t.add_agent(c, K4, OP2, 0, slot=None, attempt=2)

    def test_the_new_ops_are_in_the_write_set_and_need_until(self):
        until = str(int(time.time()) + 600)
        for op, *args in (("session-action", "ailab-k8s-4", S, "--action", "delete", "--operation-id", OP1),
                          ("revoke-agent", "ailab-k8s-4", W1, "--operation-id", OP1),
                          ("slot-access", "ailab-k8s-4", "1", "relay-only", "--operation-id", OP1)):
            self.assertIn(op, self.t.WRITE_OPS)
            for given in ((), ("--until", str(int(time.time()) - 1)), ("--until", until)):
                fake = mock.Mock(Fail=SystemExit, logout=lambda c: ("no session", True))
                fake.Client.return_value.api.return_value = (200, {"accepted": True, "workerId": W1})
                self.t._admin_call = lambda fake=fake: fake
                with mock.patch("sys.argv", ["x", "--username", "u", op, *args, *given]), mock.patch(
                        "sys.stdin", io.StringIO("pw\n")), redirect_stdout(io.StringIO()), redirect_stderr(
                        io.StringIO()) as err:
                    if until in given:  # the same command with a valid one signs in and sends
                        self.assertEqual(self.t.main(), 0, op)
                        self.assertTrue(fake.Client.return_value.api.called, op)
                        continue
                    with self.assertRaises(SystemExit) as cm:
                        self.t.main()
                self.assertEqual(cm.exception.code, 2, (op, given))
                self.assertIn("--until", err.getvalue().splitlines()[-1], (op, given))
                self.assertEqual((fake.login.called, fake.Client.called), (False, False), (op, given))

    def test_the_names_the_tool_makes_are_its_own(self):
        for name in ("pw-web-s01", "pw-web-s04-a12", "pw-validate-1"):
            self.assertRegex(name, self.t.OWN_NAME_RE)
        for name in ("pw-web-s1", "pw-web-s01-a", "pw-web-s01-a123", "other"):
            self.assertIsNone(self.t.OWN_NAME_RE.match(name), name)


# The published key set of every 2b output (finding 16 and deviation (e)), as literals: a key that disappears from a
# receipt, or one that appears, fails here whatever OUTPUT_KEYS says.
_HEAD = {"op", "tool", "window", "installationId", "observedAt"}
_REQUEST = _HEAD | {"sessionId", "operationId", "request", "resend", "sent", "accepted", "status", "error", "done",
                    "outcome", "resolved", "waitedS", "session", "accounting"}
EXACT_KEYS = {
    "sessions": _HEAD | {"status", "enabled", "truncated", "disabled", "error", "sessions", "unlisted", "foreign"},
    "session": _HEAD | {"owned", "ownRefusal", "lookup", "session", "accounting", "suspended", "suspendedWhyNot",
                        "purged", "purgeWhyNot", "blockers", "deletionCause", "attempts", "requests", "nativeReady",
                        "sessionFinal", "waitFor", "reached", "waitedS"},
    "suspend": _REQUEST | {"requestKey", "workerId", "runSeq"},
    "stop": _REQUEST | {"requestKey", "workerId", "runSeq"},
    "delete-session": _REQUEST | {"requestKey", "blockers", "purgeWhyNot", "deletionCause"},
    "resume": _REQUEST | {"attempt", "name", "slot", "sourceWorkerId", "archiveId", "differs", "replayed", "jobId",
                          "workerId", "jobState", "jobRunningAt", "nativeState", "nativeReadyAt", "nativeReadyWhyNot"},
}
REQUEST_RECORD = {"key", "kind", "operationId", "body", "holder", "createdAt", "sentCount", "status", "firstResponse",
                  "settledAt", "until", "dispatchedAt", "superseded"}
ATTEMPT_RECORD = {"n", "operationId", "name", "body", "previewSha256", "sourceWorkerId", "archiveId", "holder", "status",
                  "jobId", "workerId", "firstResponse", "until", "dispatchedAt", "predecessorWorkerId", "sentCount",
                  "superseded"}
ACCOUNTING = {"runCount", "openRuns", "runningSecondsTotal", "closedSumSeconds", "sessionCapSeconds", "tenantCapSeconds",
              "graceSeconds"}


class TwoB(Quiet):
    """The window's 2b ops: bound window, database ownership, persisted requests, accepted-is-not-done."""

    def setUp(self):
        super().setUp()
        w = self.w = load("relay_e2e_window_2b", ROOT / "scripts" / "relay-e2e-window.py")
        self.t = w.call_tools()
        self.calls, self.emitted, self.said, self.order = [], [], [], []
        self.answers = {}
        self.db = FakeDB(w)  # the real db_read, enumeration and predicates over scripted snapshots
        self.snaps = [running_snap()]
        self.db.links = {W1: S, W2: S}
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        Path(self.state, "workstation-id").write_text(WS_A + "\n")
        self.end = time.time() + 600
        self.holder = bound_holder(self.end + w.CLEANUP_S)
        self.lease = FakeLease(self.holder, self.end + 30)
        w.STATE_DIR = Path(self.state)
        w.call_containers = lambda: []
        w.lease_tools = lambda: (None, None)
        w.admin_creds = lambda: {"username": "a", "password": "x"}
        w.Lease = lambda *_: self.lease
        w.LOCK_POLL_S = 0.01
        w.SESSION_POLL_S = 0.01

        def call(_u, _p, *op, **_k):
            self.calls.append(op)
            self.order.append(("call", op[0]))
            a = self.answers.get(op[0], (0, {"op": op[0], "sent": True, "status": 200, "accepted": True}))
            return a(op) if callable(a) else a
        self.real_call, w.call = w.call, call
        w.emit = self.emitted.append
        w.say = lambda obj: (self.said.append(obj), self.order.append(("say", obj.get("operationId"))))
        w.worker_rows = lambda worker, **_k: [owned(worker)]
        w.archive_rows = lambda a: [{"workerId": W1, "installationId": K4, "state": "ready", "reason": "final",
                                     "storedBytes": 3000, "streamBytes": 4096, "streamSha256": "e" * 64,
                                     "addedByAdmin": True, "adminUsers": 1}]

    @property
    def snaps(self):
        """The session's snapshots: each read takes the next, the last one stays."""
        return self.db.sessions[S]

    @snaps.setter
    def snaps(self, seq):
        self.db.sessions[S] = list(seq)

    @property
    def reads(self):
        return self.db.reads.count("session")

    def main(self, *argv):
        return self.w.main(["w", *argv])

    def assertOutput(self, op, **want):
        """The last output is `op`'s, with EXACTLY its published keys (written out here, not read from the code)."""
        out = self.emitted[-1]
        self.assertEqual(out["op"], op)
        self.assertEqual(set(out), EXACT_KEYS[op], op)
        self.assertEqual({k: out[k] for k in want}, want)
        return out

    def arg(self, op, flag):
        return op[op.index(flag) + 1]

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]

    def record(self, key):
        return self.w.read_state()["requests"][key]

    def sender_gone(self):
        """Time passes: every dispatch so far is older than its container's timeout plus one HTTP timeout."""
        def age(d):
            for r in [*d["requests"].values(), *(a for x in d["resumes"].values() for a in x["attempts"])]:
                if r["dispatchedAt"] is not None:
                    r["dispatchedAt"] -= self.w.SEND_TIMEOUT_S + self.w.HTTP_TIMEOUT_S + 1
        self.w.update_state(age)


class SessionOps(TwoB):
    def test_suspend_is_done_only_when_the_database_says_suspended(self):
        self.snaps = sending(running_snap(), running_snap(), mutated(running_snap(), ("session", "state"), "suspending"),
                             suspended_snap())
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["accepted"], out["outcome"]), (True, True, "suspended"))
        self.assertEqual(self.reads, 5)  # accepted, and then watched: still running, suspending, suspended
        call = self.calls_of("session-action")[0]
        self.assertEqual((self.arg(call, "--action"), call[1], call[2]), ("suspend", "ailab-k8s-4", S))
        self.assertEqual(int(self.arg(call, "--until")), int(self.end - self.w.WRITE_MARGIN_S))
        key = f"suspend/{REF}/{W1}/1"
        self.assertEqual(self.record(key)["status"], "settled")
        self.assertEqual(out["operationId"], self.record(key)["operationId"])

    def test_the_operation_id_is_printed_and_recorded_before_the_container_starts(self):
        self.snaps = [running_snap()]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        kinds = [o[0] for o in self.order]
        self.assertLess(kinds.index("say"), kinds.index("call"))
        self.assertEqual(self.said[0]["operationId"], self.arg(self.calls_of("session-action")[0], "--operation-id"))
        # a closed pipe, for a session with no request yet (an accepted one would only be polled): reserved, not printed,
        # so nothing is sent and the reservation is dropped
        self.setUp()
        seen = []

        def closed(obj):
            seen.append((obj["operationId"], [r["operationId"] for r in self.w.read_state()["requests"].values()]))
            raise BrokenPipeError
        self.w.say = closed
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        ((op, reserved),) = seen
        self.assertEqual(reserved, [op])
        self.assertEqual((self.calls, self.w.read_state()["requests"]), ([], {}))

    def test_accepted_is_never_suspended(self):
        """Mutation 4."""
        self.snaps = [running_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["accepted"], out["done"], out["outcome"]), (True, False, "timeout"))
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], "accepted")
        # suspending, however long it takes, is not Suspended either
        self.snaps = [mutated(running_snap(), ("session", "state"), "suspending")]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "1"), 1)
        self.assertFalse(self.emitted[-1]["done"])
        self.assertEqual(len(self.calls_of("session-action")), 1)  # the accepted record is not re-sent

    def test_a_suspended_session_is_not_suspended_again(self):
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        self.assertEqual((self.emitted[-1]["done"], self.calls), (True, []))

    def test_only_a_running_session_is_suspended(self):
        for state in ("starting", "resuming", "deleting", "deleted"):
            self.snaps = [mutated(running_snap(), ("session", "state"), state)]
            self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 2, state)
        self.snaps = [mutated(suspended_snap(), ("final", "sealed"), False)]  # suspended, but not strictly: no new request
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 2)
        self.assertEqual((self.calls, self.w.read_state()["requests"]), ([], {}))

    def test_a_suspend_of_a_session_already_suspending_sends_nothing_and_polls_finding_9(self):
        suspending = mutated(running_snap(), ("session", "state"), "suspending")
        self.snaps = [suspending, suspending, suspended_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        self.assertOutput("suspend", sent=False, done=True, outcome="suspended", resolved="already-underway",
                          request=None, operationId=None, accepted=None)
        self.snaps = [suspending]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertEqual((self.calls, self.said, self.w.read_state()["requests"]), ([], [], {}))

    def test_a_zero_wait_suspend_reads_the_committed_state_once_after_acceptance_finding_16(self):
        suspending = mutated(running_snap(), ("session", "state"), "suspending")
        suspending["observedAt"] = "2026-12-16T10:00:07.000000Z"
        self.snaps = sending(running_snap(), suspending, suspended_snap())
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        out = self.assertOutput("suspend", accepted=True, done=False, outcome="timeout",
                                observedAt="2026-12-16T10:00:07.000000Z")
        self.assertEqual(out["session"]["state"], "suspending")  # what the database committed, not what was sent
        self.assertEqual(self.reads, 3)  # the decision, the recheck before the send, then exactly one observation
        # one that finds it Suspended already is done
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 0)

    def test_a_zero_wait_of_a_write_is_one_read_after_it(self):
        for argv, first, done in ((("suspend", "ailab-k8s-4", S), running_snap(), suspended_snap()),
                                  (("stop", "ailab-k8s-4", W1), running_snap(), suspended_snap()),
                                  (("delete-session", "ailab-k8s-4", S), suspended_snap(), purged_snap())):
            for then, later, rc in ((done, first, 0), (first, done, 1)):
                self.setUp()
                self.snaps = sending(first, then, later)
                self.assertEqual(self.main(*argv, "--wait-s", "0"), rc, (argv[0], rc))
                self.assertOutput(argv[0], sent=True, accepted=True, done=rc == 0)
                self.assertEqual(self.reads, 3, (argv[0], rc))  # the decision, the recheck, and exactly one after it

    def test_a_request_output_is_the_complete_record_and_the_accounting_finding_16(self):
        self.snaps = [running_snap(), running_snap(), suspended_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        out = self.assertOutput("suspend", sessionId=S, workerId=W1, runSeq=1, resend=False, sent=True, status=200,
                                error=None)
        req = out["request"]
        self.assertEqual(set(req), REQUEST_RECORD)
        self.assertEqual((req["key"], req["kind"], req["status"], req["sentCount"], req["holder"]),
                         (out["requestKey"], "suspend", "settled", 1, self.holder))
        self.assertEqual(req["body"], {"operationId": out["operationId"]})
        self.assertEqual(req["firstResponse"], {"accepted": True, "status": 200})
        self.assertLessEqual(req["createdAt"], req["dispatchedAt"])
        self.assertIsNotNone(req["settledAt"])
        self.assertLessEqual(req["dispatchedAt"], req["settledAt"])
        self.assertEqual(out["accounting"], {
            "runCount": 1, "openRuns": 0, "runningSecondsTotal": "12.500000", "closedSumSeconds": "0.000000",
            "sessionCapSeconds": "3600.000000", "tenantCapSeconds": "7200.000000", "graceSeconds": 300})
        self.assertEqual(set(out["accounting"]), ACCOUNTING)

    def test_a_session_that_is_not_the_tools_is_refused_and_nothing_is_sent(self):
        for snap in (None, mutated(running_snap(), ("jobs", 0, "byAdmin"), False),
                     mutated(running_snap(), ("workers", 0, "otherStartJobs"), True),
                     mutated(running_snap(), ("adminUsers",), 2),
                     mutated(running_snap(), ("session", "installationId"), K3)):
            self.snaps = [snap]
            for argv in (("suspend", "ailab-k8s-4", S, "--wait-s", "0"), ("delete-session", "ailab-k8s-4", S,
                                                                          "--wait-s", "0"),
                         ("resume", "ailab-k8s-4", S, "--preview", "/nonexistent")):
                self.assertEqual(self.main(*argv), 2, argv)
        self.assertEqual(self.calls, [])

    def test_a_session_read_that_fails_refuses(self):
        self.w.session_snapshot = mock.Mock(side_effect=SystemExit("psql failed"))
        for argv in (("suspend", "ailab-k8s-4", S), ("delete-session", "ailab-k8s-4", S), ("stop", "ailab-k8s-4", W1)):
            try:
                self.assertEqual(self.main(*argv, "--wait-s", "0"), 2, argv)
            except SystemExit:
                self.fail(f"{argv[0]} gave no answer")
        self.assertEqual((self.calls, self.w.session_snapshot.call_count), ([], 3))

    def test_every_new_op_is_bound_to_the_windows_installation(self):
        for argv in (("sessions", "ailab-k8s-3"), ("session", "ailab-k8s-3", S), ("suspend", "ailab-k8s-3", S),
                     ("delete-session", "ailab-k8s-3", S),
                     ("resume", "ailab-k8s-3", S, "--preview", "/nonexistent")):
            self.assertEqual(self.main(*argv), 2, argv)
        self.assertEqual(self.calls, [])

    def test_no_open_window_sends_nothing(self):
        for holder in ("", "reaper-pod", f"close-xyz-{int(self.end)}"):
            self.lease.holder = holder
            for argv in (("sessions", "ailab-k8s-4"), ("suspend", "ailab-k8s-4", S), ("session", "ailab-k8s-4", S),
                         ("delete-session", "ailab-k8s-4", S),
                         ("resume", "ailab-k8s-4", S, "--preview", "/nonexistent")):
                self.assertEqual(self.main(*argv), 7, (holder, argv))
        self.assertEqual(self.calls, [])

    def test_a_lease_lost_before_the_write_sends_nothing(self):
        self.lease.holder = self.holder.replace("abcdefabcdef", "abcdefab3456")
        self.snaps = [running_snap()]
        w = self.w
        w.bound_window = lambda: w.Window(self.holder, "ailab-k8s-4", K4, self.end)
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 7)
        self.assertEqual(self.calls, [])  # still_bound failed inside bound_call: nothing started
        rec = self.record(f"suspend/{REF}/{W1}/1")
        self.assertEqual((rec["status"], rec["sentCount"], rec["until"]), ("reserved", 0, None))  # never sent
        self.assertOutput("suspend", sent=False, accepted=False, outcome="not-sent", error="not-sent")

    def test_a_session_without_a_readable_current_worker_is_not_suspended(self):
        for worker in (None, "x"):
            self.snaps = [mutated(running_snap(), ("session", "currentWorkerId"), worker)]
            try:
                rc = self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
            except SystemExit as e:
                self.fail(f"{worker}: {e}")
            self.assertEqual((rc, self.calls, self.w.read_state()["requests"]), (2, [], {}), worker)

    def test_an_uncertain_suspend_is_never_cleared_or_re_sent_with_a_new_id(self):
        """Mutation 20."""
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True,
                                              "error": "no answer (TimeoutError)"})
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        key = f"suspend/{REF}/{W1}/1"
        rec = self.record(key)
        self.assertEqual((rec["status"], rec["sentCount"]), ("uncertain", 1))
        op1 = rec["operationId"]
        self.assertIsNone(self.emitted[-1]["accepted"])
        # again, once its sender is gone: the SAME id and body go out (the hub's journal makes it idempotent)
        self.sender_gone()
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertEqual([self.arg(c, "--operation-id") for c in self.calls_of("session-action")], [op1, op1])
        self.assertEqual(list(self.w.read_state()["requests"]), [key])
        self.assertEqual(self.record(key)["sentCount"], 2)
        self.assertOutput("suspend", outcome="uncertain", accepted=None, sent=True, resend=True,
                          error="no-definite-answer", operationId=op1)

    def test_uncertainty_survives_every_ambiguous_or_failed_retry_finding_4(self):
        """Only explicit not-sent evidence (for a record that was never sent), or a refusal this op throws, settles."""
        key = f"suspend/{REF}/{W1}/1"
        proves_nothing = {
            "no `sent` at all": (1, {"op": "session-action", "error": "timed out after 600s"}),
            "`sent` null (it may have left)": (1, {"op": "session-action", "sent": None, "error": "failed (X)"}),
            "no JSON": (1, {"op": "session-action", "error": "no JSON result (exit 137)"}),
            "a login failure": (2, {"op": "session-action", "sent": False, "error": "login-failed"}),
            "the window is ending": (7, {"op": "session-action", "sent": False, "error": "the window is ending"}),
            "an uncoded 409": (1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                                   "error": {"code": "unknown", "status": 409}}),
            "403": (1, {"op": "session-action", "sent": True, "status": 403, "accepted": False,
                        "error": {"code": "FORBIDDEN"}}),
            "401": (1, {"op": "session-action", "sent": True, "status": 401, "accepted": False,
                        "error": {"code": "UNAUTHENTICATED"}}),
            "429": (1, {"op": "session-action", "sent": True, "status": 429, "accepted": False,
                        "error": {"code": "rate_limited"}}),
            "503": (1, {"op": "session-action", "sent": True, "status": 503, "accepted": False,
                        "error": {"code": "unavailable"}}),
            "another op's code": (1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                                      "error": {"code": "session_purge_required"}}),
            "that id was used": (1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                                     "error": {"code": "operation_conflict"}}),
            "its own refusal, of the RETRY (finding 20)": (1, {"op": "session-action", "sent": True, "status": 409,
                                                               "accepted": False, "error": {
                                                                   "code": "suspended_cap_reached"}}),
            "a 200 that does not say accepted": (1, {"op": "session-action", "sent": True, "status": 200,
                                                     "accepted": False, "error": "the answer does not say accepted"}),
            "accepted, the sign-out unconfirmed": (4, {"op": "session-action", "sent": True, "status": 200,
                                                       "accepted": True}),
            # exit 0 is not enough either: each of the three facts alone is missing
            "exit 0, not accepted": (0, {"op": "session-action", "sent": True, "status": 200, "accepted": False}),
            "exit 0, not known to be sent": (0, {"op": "session-action", "sent": None, "status": 200, "accepted": True}),
            "exit 0, another status": (0, {"op": "session-action", "sent": True, "status": 202, "accepted": True}),
        }
        for name, answer in proves_nothing.items():
            self.w.update_state(lambda d: d["requests"].clear())
            self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
            self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
            self.sender_gone()
            first = self.record(key)
            self.assertEqual(first["status"], "uncertain")
            self.answers["session-action"] = answer
            n = len(self.calls)
            self.assertNotEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 0, name)
            self.assertEqual(len(self.calls), n + 1, name)  # the retry did go out, and got that answer
            rec = self.record(key)
            self.assertEqual((rec["status"], rec["operationId"]), ("uncertain", first["operationId"]), name)
            self.assertEqual(list(self.w.read_state()["requests"]), [key], name)
            self.assertIsNone(self.assertOutput("suspend", outcome="uncertain", done=False)["accepted"], name)
            if answer[1].get("sent") is False:  # this retry never left: the count and the --until are the first send's
                self.assertEqual(rec, first, name)

    def test_a_fresh_request_settles_as_unsent_only_on_explicit_evidence_finding_4(self):
        key = f"suspend/{REF}/{W1}/1"
        for sent, want in ((False, "reserved"), (None, "uncertain"), ("missing", "uncertain")):
            self.w.update_state(lambda d: d["requests"].clear())
            out = {"op": "session-action", "error": "x"}
            self.answers["session-action"] = (1, out if sent == "missing" else dict(out, sent=sent))
            self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
            self.assertEqual(self.record(key)["status"], want, sent)

    def test_a_journal_row_settles_an_uncertain_request_without_a_send(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        op1 = self.record(f"suspend/{REF}/{W1}/1")["operationId"]
        n = len(self.calls)
        row = {"operationId": OP1, "action": "suspend", "byAdmin": True, "createdAt": T0}  # a Suspend of the admin's, not this
        suspending = mutated(running_snap(journal=[row]), ("session", "state"), "suspending")
        self.snaps = [suspending]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], "uncertain")
        self.snaps = [dict(suspending, journal=[row, dict(row, operationId=op1)])]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(len(self.calls), n)  # the journal proves it applied
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], "accepted")
        self.assertEqual(self.emitted[-1]["resolved"], "accepted")

    def test_state_movement_alone_never_settles_an_uncertain_request(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.snaps = [suspended_snap()]  # moved, but no journal row of ours
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 0)
        self.assertOutput("suspend", done=True, outcome="suspended", accepted=None)  # the outcome is there; whose, is not known
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], "uncertain")

    def uncertain_suspend(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        key = f"suspend/{REF}/{W1}/1"
        return key, self.record(key)

    def test_lost_needs_time_no_container_and_no_journal_row(self):
        """R5: `lost` needs ALL of its conditions; each one missing alone leaves the request uncertain."""
        w = self.w
        key, rec = self.uncertain_suspend()
        op, late = rec["operationId"], rec["until"] + w.LOST_AFTER_S + 1
        row = {"operationId": op, "action": "suspend", "byAdmin": False, "createdAt": T0}

        def resolved(snap=None, now=late):
            return w.resolve_request(key, self.record(key), running_snap() if snap is None else snap, now=now)["status"]
        self.assertEqual(resolved(now=rec["until"] + w.LOST_AFTER_S), "uncertain")  # not yet past it
        w.call_containers = lambda: ["0123456789ab"]
        self.assertEqual(resolved(), "uncertain")  # a call container runs
        w.call_containers = mock.Mock(side_effect=SystemExit("docker failed"))
        self.assertEqual(resolved(), "uncertain")  # docker cannot say: not "none runs"
        w.call_containers = lambda: []
        self.assertEqual(resolved(mutated(running_snap(), ("journal",), [row])), "uncertain")  # another account's row
        self.assertEqual(resolved(mutated(running_snap(), ("jobs", 0, "operationId"), op)), "uncertain")  # a start job
        for unread in ("journal", "jobs"):
            self.assertEqual(resolved(mutated(running_snap(), (unread,), None)), "uncertain", unread)
        self.db.jobs = [{"id": J2, "workerId": None, "state": "queued", "operationId": op, "byAdmin": True,
                         "installationId": K4, "sessionId": S2}]
        self.assertEqual(resolved(), "uncertain")  # a start job of another session has that operation id
        self.db.jobs, self.db.fail = [], {"jobs_by_operation": True}
        self.assertEqual(resolved(), "uncertain")  # the start jobs cannot be read
        self.db.fail = {}
        self.assertEqual(resolved(), "lost")

    def test_a_journal_row_of_ours_is_applied_however_late(self):
        w = self.w
        key, rec = self.uncertain_suspend()
        snap = mutated(running_snap(), ("journal",), [{"operationId": rec["operationId"], "action": "suspend",
                                                        "byAdmin": True}])
        self.assertEqual(w.resolve_request(key, rec, snap, now=rec["until"] + 10 ** 6)["status"], "accepted")

    def test_a_lost_request_allows_the_next_numbered_id(self):
        """The REAL resolution, in a later window (the same request's --until is long past): nothing assigns `lost`."""
        w = self.w
        key, rec = self.uncertain_suspend()
        self.answers["session-action"] = (0, {"op": "session-action", "sent": True, "status": 200, "accepted": True})
        now = rec["until"] + w.LOST_AFTER_S + 5
        self.end = now + 600
        self.holder = bound_holder(self.end + w.CLEANUP_S)
        self.lease.holder, self.lease.exp = self.holder, self.end + 30
        with mock.patch.object(w.time, "time", lambda: now):
            self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        reqs = self.w.read_state()["requests"]
        self.assertEqual({k: v["status"] for k, v in reqs.items()}, {key: "lost", f"suspend/{REF}/{W1}/2": "accepted"})
        self.assertNotEqual(reqs[key]["operationId"], reqs[f"suspend/{REF}/{W1}/2"]["operationId"])
        self.assertIn("jobs_by_operation", self.db.reads)
        self.assertOutput("suspend", resolved="lost", accepted=True, requestKey=f"suspend/{REF}/{W1}/2", resend=False)

    def test_a_coded_refusal_is_recorded_and_the_first_response_is_immutable(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "status": 409,
                                              "error": {"code": "session_state_conflict", "status": 409},
                                              "accepted": False})
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        key = f"suspend/{REF}/{W1}/1"
        rec = self.record(key)
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(rec["firstResponse"], {"status": 409, "code": "session_state_conflict"})
        again = self.w.request_update(key, firstResponse={"accepted": True, "status": 200})
        self.assertEqual(again["firstResponse"]["code"], "session_state_conflict")
        self.assertOutput("suspend", accepted=False, outcome="refused", status=409,
                          error={"code": "session_state_conflict"})
        # a refused id is never replayed: the next run makes attempt 2 with a new one
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertNotEqual(self.record(f"suspend/{REF}/{W1}/2")["operationId"], rec["operationId"])

    def test_a_request_that_was_not_sent_returns_to_reserved(self):
        self.answers["session-action"] = (7, {"op": "session-action", "sent": False, "error": "the window is ending"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        first = self.record(f"suspend/{REF}/{W1}/1")
        self.assertEqual(first["status"], "reserved")
        # the next run sends THAT id (nothing else was ever used), printed again first
        del self.answers["session-action"]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["operationId"], first["operationId"])
        self.assertOutput("suspend", accepted=True, resend=False)
        self.assertEqual([s["operationId"] for s in self.said], [first["operationId"]] * 2)

    def test_a_never_sent_request_is_not_sent_into_a_transition_already_underway(self):
        self.answers["session-action"] = (7, {"op": "session-action", "sent": False, "error": "the window is ending"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        n = len(self.calls)
        self.snaps = [mutated(running_snap(), ("session", "state"), "suspending")]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertOutput("suspend", sent=False, resolved="already-underway", request=None)
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "deleting")]
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertOutput("delete-session", sent=False, resolved="already-underway", request=None)
        self.assertEqual(len(self.calls), n)

    def test_a_request_belongs_to_its_worker_and_a_successor_starts_its_own_chain_finding_6(self):
        """An accepted zero-wait Suspend of W1 must not stand in for the Suspend of the resumed successor W2."""
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], "accepted")
        self.snaps = [resumed_snap(OP2)]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        reqs = self.w.read_state()["requests"]
        self.assertEqual(sorted(reqs), [f"suspend/{REF}/{W1}/1", f"suspend/{REF}/{W2}/1"])
        self.assertEqual(len({r["operationId"] for r in reqs.values()}), 2)
        self.assertEqual(len(self.calls_of("session-action")), 2)
        self.assertOutput("suspend", workerId=W2, runSeq=2, accepted=True)

    def test_suspend_and_stop_only_poll_each_others_open_records_finding_6(self):
        """Neither endpoint is ever given the other's id: an open record of the other is polled, and nothing is sent."""
        pairs = (("stop", ("stop", "ailab-k8s-4", W1), "suspend", ("suspend", "ailab-k8s-4", S), "stop-agent"),
                 ("suspend", ("suspend", "ailab-k8s-4", S), "stop", ("stop", "ailab-k8s-4", W1), "session-action"))
        for kind, first, other, second, container in pairs:
            for status, answer in (("accepted", (0, {"op": container, "sent": True, "status": 200, "accepted": True})),
                                   ("uncertain", (1, {"op": container, "sent": True, "error": "no answer"}))):
                self.w.update_state(lambda d: d["requests"].clear())
                self.calls.clear()
                self.answers[container] = answer
                self.snaps = [running_snap()]
                self.main(*first, "--wait-s", "0")
                key = f"{kind}/{REF}/{W1}/1"
                self.assertEqual(self.record(key)["status"], status)
                self.assertEqual(self.main(*second, "--wait-s", "0"), 1, (kind, status))
                self.assertEqual(len(self.calls), 1, (kind, status))  # only the first command sent anything
                self.assertOutput(other, sent=False, resolved="polling-" + kind, requestKey=key,
                                  accepted=True if status == "accepted" else None, done=False)
                self.snaps = [suspended_snap()]  # the database ends it, for either command
                self.assertEqual(self.main(*second, "--wait-s", "0"), 0)
                self.assertOutput(other, done=True, sent=False)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(self.record(key)["status"], "settled" if status == "accepted" else "uncertain")

    def test_a_durable_stop_keeps_its_own_endpoint_and_derived_id_finding_6(self):
        self.answers["stop-agent"] = (1, {"op": "stop-agent", "sent": True, "error": "no answer"})
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        want = str(self.w.uuid.uuid5(self.w.NS, f"{self.holder}/stop/ailab-k8s-4/{W1}"))  # the id a Stop always had
        rec = self.record(f"stop/{REF}/{W1}/1")
        self.assertEqual((rec["operationId"], rec["status"]), (want, "uncertain"))
        self.sender_gone()
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")  # a retry replays the same Stop, through the same endpoint
        self.assertEqual([self.arg(c, "--operation-id") for c in self.calls_of("stop-agent")], [want] * 2)
        self.assertEqual(self.calls_of("session-action"), [])
        # a fresh one refused (that names the worker: only a Stop's code): the next attempt has another derived id
        self.w.update_state(lambda d: d["requests"].clear())
        self.answers["stop-agent"] = (1, {"op": "stop-agent", "sent": True, "status": 409,
                                          "error": {"code": "session_worker_mismatch"}})
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        self.assertOutput("stop", outcome="refused", error={"code": "session_worker_mismatch"})
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        second = self.record(f"stop/{REF}/{W1}/2")["operationId"]
        self.assertNotEqual(second, want)
        # a Suspend of that worker never gets a Stop's id: the hub would take it for a replay of the Stop
        self.w.update_state(lambda d: d["requests"].clear())
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertNotIn(self.record(f"suspend/{REF}/{W1}/1")["operationId"], (want, second))

    def test_a_durable_stop_is_a_suspend_with_its_own_journal_and_done_only_when_suspended(self):
        """Mutation 5."""
        self.answers["stop-agent"] = (0, {"op": "stop-agent", "sent": True, "status": 200, "polled": False,
                                          "agent": {"state": "ended"}})
        self.snaps = [running_snap()]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["accepted"]), (False, True))
        self.assertOutput("stop", outcome="timeout", workerId=W1, sessionId=S)
        call = self.calls_of("stop-agent")[0]
        self.assertIn("--durable", call)
        self.assertEqual(self.arg(call, "--wait-s"), "0")
        self.assertEqual(self.record(f"stop/{REF}/{W1}/1")["kind"], "stop")
        self.assertEqual(list(self.w.read_state()["requests"]), [f"stop/{REF}/{W1}/1"])  # its own chain, not a Suspend's
        # the agent delisted, the answer ended: still not suspended; the database decides
        self.snaps = [running_snap(), suspended_snap()]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "5"), 0)
        self.assertTrue(self.emitted[-1]["done"])
        self.assertEqual(len(self.calls_of("stop-agent")), 1)  # the accepted record was honoured, not re-sent

    def test_a_durable_stop_that_answered_ended_is_not_done_while_the_database_says_running(self):
        """Mutation 5, with a wait: the answer's `ended` cannot end the wait."""
        self.answers["stop-agent"] = (0, {"op": "stop-agent", "sent": True, "status": 200, "polled": False,
                                          "agent": {"state": "ended", "leaseLive": False}})
        self.snaps = [running_snap()]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "1"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["outcome"]), (False, "timeout"))
        self.assertEqual(self.record(f"stop/{REF}/{W1}/1")["status"], "accepted")

    def test_a_durable_stop_honours_an_existing_suspend_record(self):
        self.snaps = [running_snap()]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        n = len(self.calls)
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        self.assertEqual(len(self.calls), n)  # one journal: the suspend already asked
        self.assertEqual(len(self.w.read_state()["requests"]), 1)

    def test_a_durable_stop_of_a_worker_that_is_not_current_is_refused(self):
        for snap in (mutated(running_snap(), ("session", "currentWorkerId"), W2), handover_snap(), resumed_snap(OP2),
                     mutated(resumed_snap(OP2), ("session", "state"), "suspending")):
            self.snaps = [snap]
            self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 2)
        self.assertEqual((self.calls, self.emitted), ([], []))

    def test_an_unreadable_or_ambiguous_linkage_is_never_taken_for_a_legacy_worker(self):
        """session_link fails closed: no row, another installation, two sessions or a malformed answer is not "none"."""
        w = self.w
        for rows in ([], [{"workerId": W1, "installationId": K3, "logicalSessionId": None, "jobs": []}],
                     [{"workerId": W1, "installationId": K4, "logicalSessionId": S, "jobs": [{"sessionId": S2}]}],
                     [{"workerId": W1, "installationId": K4, "logicalSessionId": "x", "jobs": []}],
                     [{"workerId": W1, "installationId": K4, "logicalSessionId": None}], "x", None):
            self.db.q_worker_link = lambda p, rows=rows: rows
            with self.assertRaises(SystemExit, msg=rows):
                w.session_link(W1, K4)
            for argv in (("stop", "ailab-k8s-4", W1), ("remove", W1), ("session", "ailab-k8s-4", "--worker", W1)):
                self.assertEqual(self.main(*argv, "--wait-s", "0"), 2, (rows, argv))
        self.assertEqual(self.calls, [])

    def test_stop_of_a_legacy_worker_is_unchanged(self):
        self.db.links = {W1: None}
        self.answers["stop-agent"] = (0, {"op": "stop-agent", "sent": True, "status": 200, "ended": True})
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 0)
        self.assertNotIn("--durable", self.calls_of("stop-agent")[0])
        self.assertEqual(self.w.read_state()["requests"], {})

    def test_stop_with_an_unreadable_link_sends_nothing(self):
        self.w.session_link = mock.Mock(side_effect=SystemExit("psql failed"))
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 2)
        self.assertEqual(self.calls, [])

    def test_delete_is_done_only_when_the_purge_holds(self):
        """Mutations 2 and 6."""
        self.snaps = sending(suspended_snap(), mutated(purged_snap(), ("purge", "livePins"), 1))
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertFalse(self.emitted[-1]["done"])
        self.assertEqual(self.record(f"delete/{REF}/1")["status"], "accepted")
        # deleted state with a live pin: a blocker, never done
        self.snaps = [mutated(purged_snap(), ("pins", 0, "released"), False)]
        self.snaps[0]["purge"]["livePins"] = 1
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "1"), 1)
        out = self.emitted[-1]
        self.assertFalse(out["done"])
        self.assertTrue(out["blockers"])
        self.assertIn("an unreleased pin", out["purgeWhyNot"])
        # finally purged
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "1"), 0)
        self.assertTrue(self.emitted[-1]["done"])
        self.assertEqual(self.record(f"delete/{REF}/1")["status"], "settled")

    def test_delete_of_a_purged_session_sends_nothing(self):
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 0)
        self.assertEqual(self.calls, [])

    def test_delete_of_a_resuming_session_is_sent_and_the_hubs_409_is_the_evidence_finding_9(self):
        self.snaps = [mutated(running_snap(), ("session", "state"), "resuming")]
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                                              "error": {"code": "resume_in_progress"}})
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertEqual(len(self.calls_of("session-action")), 1)
        out = self.assertOutput("delete-session", sent=True, accepted=False, outcome="refused", status=409, done=False,
                                error={"code": "resume_in_progress"})
        self.assertEqual(out["request"]["firstResponse"], {"status": 409, "code": "resume_in_progress"})
        self.assertEqual(self.record(f"delete/{REF}/1")["status"], "refused")

    def test_delete_continues_after_the_admin_grant_is_gone(self):
        """An accepted delete is the hub's: a later run only watches the database."""
        self.snaps = [suspended_snap()]
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        for then in (suspended_snap(), mutated(purged_snap(), ("session", "state"), "deleting")):  # not begun yet, or begun
            self.snaps = [then]
            self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 1)
            self.assertOutput("delete-session", sent=False, accepted=True, resolved="accepted", outcome="timeout")
        self.assertEqual(len(self.calls), 1)

    def test_delete_during_an_automatic_deleting_sends_nothing_and_attributes_it_finding_9(self):
        """The GRACE case: a Delete now would put a request of ours beside the expiry and spoil its evidence."""
        deleting = mutated(suspended_snap(), ("session", "state"), "deleting")
        deleting["session"]["endReason"] = "grace_expired"
        done = purged_snap()
        done["session"]["endReason"] = "grace_expired"
        self.snaps = [deleting, deleting, done]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        self.assertOutput("delete-session", sent=False, accepted=None, request=None, operationId=None, done=True,
                          outcome="purged", resolved="already-underway", deletionCause="grace_expired")
        self.assertEqual((self.calls, self.said, self.w.read_state()["requests"]), ([], [], {}))
        # Deleted, not purged, without a request of ours: watched the same way
        self.snaps = [mutated(purged_snap(), ("purge", "reposLive"), 1)]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        out = self.assertOutput("delete-session", sent=False, done=False, deletionCause="unknown")
        self.assertEqual(out["purgeWhyNot"], ["a git repository not deleted"])
        self.assertEqual(self.calls, [])

    def test_a_delete_of_ours_is_never_attributed_to_the_grace_finding_9(self):
        self.snaps = [suspended_snap()]
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        done = purged_snap()
        done["session"]["endReason"] = "grace_expired"  # whatever the hub wrote, a request of ours is on record
        self.snaps = [done]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 0)
        self.assertOutput("delete-session", deletionCause="unknown", done=True)

    def test_a_purge_settles_the_delete_and_supersedes_what_was_still_open(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")  # uncertain, and nothing can come of it after the purge
        del self.answers["session-action"]
        self.snaps = sending(suspended_snap(), purged_snap())
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "1"), 0)
        s, d = self.record(f"suspend/{REF}/{W1}/1"), self.record(f"delete/{REF}/1")
        self.assertEqual((s["status"], s["superseded"]), ("uncertain", True))  # its own status stays honest
        self.assertEqual((d["status"], d["superseded"]), ("settled", False))

    def test_a_delete_that_was_never_sent_is_settled_when_someone_else_purged_the_session(self):
        """The one settled record with no dispatch and no answer: the sign-in failed, then an administrator's Delete (or
        the grace) purged the session. `settled` says that the outcome is there, not whose it is: sentCount 0 does."""
        self.answers["session-action"] = (2, {"op": "session-action", "sent": False, "error": "login-failed"})
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 2)
        rec = self.record(f"delete/{REF}/1")
        self.assertEqual(rec["status"], "reserved")
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 0)
        self.assertOutput("delete-session", done=True, sent=False, accepted=None, request=None, deletionCause="unknown")
        now = self.record(f"delete/{REF}/1")
        self.assertEqual(now, dict(rec, status="settled", settledAt=now["settledAt"]))
        self.assertEqual((now["sentCount"], now["until"], now["dispatchedAt"], now["firstResponse"]), (0, None, None, None))
        self.assertEqual(len(self.calls), 1)

    def test_a_stop_in_the_journal_is_applied_though_this_state_file_never_sent_it(self):
        """A Stop's id is derived from the window and the agent: one that was sent before the state file was lost is in the
        journal under the very id of the new reservation."""
        stop = ("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        self.main(*stop)
        key, op = f"stop/{REF}/{W1}/1", self.arg(self.calls[0], "--operation-id")
        Path(self.state, self.w.STATE_FILE).unlink()
        self.answers["stop-agent"] = (2, {"op": "stop-agent", "sent": False, "error": "login-failed"})
        self.main(*stop)
        self.assertEqual((self.record(key)["status"], self.record(key)["operationId"]), ("reserved", op))
        row = {"operationId": op, "action": "suspend", "byAdmin": True, "createdAt": T0}
        self.snaps = [mutated(running_snap(journal=[row]), ("session", "state"), "suspending")]
        self.main(*stop)
        rec = self.record(key)
        self.assertEqual((rec["status"], rec["firstResponse"], rec["sentCount"], rec["dispatchedAt"]),
                         ("accepted", {"accepted": True, "via": "journal"}, 0, None))
        self.snaps = [suspended_snap(journal=[row])]
        self.assertEqual(self.main(*stop), 0)
        self.assertEqual((self.record(key)["status"], len(self.calls)), ("settled", 2))

    def test_an_absent_session_is_never_deleted(self):
        self.snaps = [None]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 2)
        self.assertEqual(self.calls, [])

    def test_remove_of_a_durable_worker_has_no_short_circuit(self):
        """Mutation 7: a retired worker looks deleted (UNDONE false) while its session still holds everything."""
        w = self.w
        w.worker_rows = lambda worker, **_k: [owned(worker, removed=True, undone=False)]
        self.snaps = [suspended_snap()]
        self.answers["remove-agent"] = (1, {"op": "remove-agent", "sent": True, "status": 409,
                                            "error": {"code": "session_purge_required", "status": 409}})
        self.assertEqual(self.main("remove", W1, "--wait-s", "0"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["sessionId"], out["refusedCode"]), (False, S, "session_purge_required"))
        self.assertEqual(len(self.calls_of("remove-agent")), 1)
        # purged: done, nothing sent
        self.calls.clear()
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("remove", W1, "--wait-s", "0"), 0)
        self.assertEqual((self.emitted[-1]["done"], self.calls), (True, []))

    def test_remove_of_a_legacy_worker_still_short_circuits(self):
        self.db.links = {W1: None}
        self.w.worker_rows = lambda worker, **_k: [owned(worker, removed=True, undone=False)]
        self.assertEqual(self.main("remove", W1, "--wait-s", "0"), 0)
        self.assertEqual(self.calls, [])


class SessionsAndSession(TwoB):
    HIDDEN, GONE = "a3333333-3333-4333-8333-333333333333", "a4444444-4444-4444-8444-444444444444"

    def item(self, sid, **kw):
        """A list item as the container reduces the hub's (the real session_item)."""
        return self.t.session_item(dict({"id": sid, "name": "pw-web-s01", "state": "suspended", "slot": SLOT,
                                         "workerId": W2 if sid == S2 else W1, "sourceWorkerId": None, "archiveId": A2,
                                         "capturedAt": 1765900000000, "held": True, "deleteAfter": 1765990000000,
                                         "remainingSeconds": "100.000000", "capSeconds": "3600.000000",
                                         "error": None}, **kw))

    def test_sessions_prints_owned_views_and_only_a_count_of_the_rest_finding_11(self):
        """The database decides whose a session is; another account's ids, workers, archive and accounting never print."""
        foreign = as_session(suspended_snap(), S2, SLOT2)
        for j in foreign["jobs"]:
            j["byAdmin"] = False
        for x in foreign["workers"]:
            x.update(createdByAdmin=False, otherStartJobs=True)
        self.snaps = [suspended_snap()]
        self.db.sessions.update({S2: [foreign], self.HIDDEN: [as_session(suspended_snap(), self.HIDDEN)],
                                 self.GONE: [as_session(purged_snap(), self.GONE)]})
        listed = self.item(S2, slot=SLOT2, remainingSeconds="77.000000", archiveId=PIN)
        theirs = (S2, W2, "77.000000", SLOT2, PIN)
        self.assertEqual([x for x in theirs if x not in json.dumps(listed)], [])  # the container did hand them over
        self.answers["sessions"] = (0, {"op": "sessions", "status": 200, "enabled": True, "truncated": False,
                                        "sessions": [self.item(S), listed]})
        self.assertEqual(self.main("sessions", "ailab-k8s-4"), 0)
        out = self.assertOutput("sessions", sessions=[self.item(S)], foreign=1, unlisted=[self.HIDDEN],
                                installationId=K4, observedAt=T0, status=200, enabled=True, error=None)
        text = json.dumps(out)  # (absence from the list is not deletion: the unlisted one is named, the purged one not)
        self.assertEqual([x for x in (*theirs, self.GONE) if x in text], [])

    def test_sessions_fails_closed_on_a_malformed_item_finding_11(self):
        good = self.item(S)
        for bad in (None, "junk", {"sessionId": S}, dict(good, sessionId="x"), dict(good, extra=SECRET),
                    dict(good, state=None), dict(good, name=SECRET)):
            self.answers["sessions"] = (0, {"op": "sessions", "status": 200, "enabled": True, "truncated": False,
                                            "sessions": [good, bad]})
            self.assertEqual(self.main("sessions", "ailab-k8s-4"), 1, bad)
            self.assertOutput("sessions", sessions=None, foreign=None, unlisted=None, error="malformed-list")
        self.answers["sessions"] = (0, {"op": "sessions", "status": 200, "enabled": True, "truncated": False})
        self.assertEqual(self.main("sessions", "ailab-k8s-4"), 1)  # no list at all is not an empty one
        self.assertNotIn(SECRET, json.dumps(self.emitted))

    def test_sessions_that_could_not_be_listed_says_so_and_claims_nothing(self):
        for answer, error in (((1, {"op": "sessions", "status": 503, "error": {"code": "unavailable"}}),
                               {"code": "unavailable"}),
                              ((2, {"op": "sessions", "error": "login-failed"}), "list-not-read")):
            self.answers["sessions"] = answer
            self.assertEqual(self.main("sessions", "ailab-k8s-4"), answer[0])
            self.assertOutput("sessions", sessions=None, foreign=None, unlisted=None, error=error)

    def test_the_read_only_ops_take_no_lock_finding_11(self):
        """They answer while another command (another process: its own lock handle) holds the workstation lock."""
        other = load("relay_e2e_window_2b_other", ROOT / "scripts" / "relay-e2e-window.py")
        other.STATE_DIR = self.w.STATE_DIR
        self.answers["sessions"] = (0, {"op": "sessions", "status": 200, "enabled": True, "truncated": False,
                                        "sessions": []})
        held, release = threading.Event(), threading.Event()

        def hold():
            with other.workstation_lock():
                held.set()
                release.wait(30)
        t = threading.Thread(target=hold)
        t.start()
        self.addCleanup(t.join, 30)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(10))
        self.assertEqual(self.main("sessions", "ailab-k8s-4"), 0)
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 0)
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S), 7)  # a write op does take it

    def test_session_by_worker_in_the_off_case_shows_the_null_linkage_finding_14(self):
        self.db.links = {W1: None}
        self.assertEqual(self.main("session", "ailab-k8s-4", "--worker", W1), 0)
        out = self.assertOutput("session", owned=True, session=None, suspended=None, purged=None, observedAt=T0,
                                lookup={"workerId": W1, "logicalSessionId": None, "runCount": 0,
                                        "jobLinkage": [{"jobId": J1, "state": "running", "logicalSessionId": None}]})
        self.assertIsNone(out["accounting"])
        self.assertEqual(self.main("session", "ailab-k8s-4", "--worker", W1, "--wait-for", "suspended"), 1)
        self.assertOutput("session", waitFor="suspended", reached=False)
        self.w.worker_rows = lambda worker, **_k: [owned(worker, createdByAdmin=False)]  # never another account's worker
        self.assertEqual(self.main("session", "ailab-k8s-4", "--worker", W1), 2)
        self.assertEqual(self.calls, [])

    def test_session_by_worker_finds_its_session_whoever_the_final_is_of_finding_14(self):
        self.snaps = [handover_snap()]
        self.assertEqual(self.main("session", "ailab-k8s-4", "--worker", W2), 0)  # W2 is current; the final is W1's
        out = self.assertOutput("session", suspended=True, suspendedWhyNot=None)
        self.assertEqual((out["lookup"]["logicalSessionId"], out["lookup"]["runCount"]), (S, 1))
        self.assertEqual(out["session"]["sessionId"], S)
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--worker", W2), 0)  # with SESSION it is an assertion
        self.assertOutput("session", suspended=False, lookup=None)

    def test_session_prints_the_complete_requests_and_attempts_finding_16(self):
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 0)
        out = self.assertOutput("session", attempts=[], nativeReady=None, deletionCause=None, waitFor=None)
        self.assertEqual([set(r) for r in out["requests"]], [REQUEST_RECORD])
        self.assertEqual(set(out["accounting"]), ACCOUNTING)
        self.assertEqual(set(out["session"]["purge"]), set(LEDGERS))

    def test_session_reports_every_predicate_from_one_snapshot(self):
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 0)
        out = self.emitted[-1]
        self.assertTrue(out["owned"])
        self.assertEqual((out["suspended"], out["purged"], out["suspendedWhyNot"]), (True, False, None))
        self.assertEqual(self.reads, 1)
        self.assertOutput("session", blockers=[{"id": PIN, "kind": "session", "ours": False}])
        self.assertEqual(out["session"]["state"], "suspended")
        self.assertTrue(re.fullmatch(r"[0-9a-f]{12}", out["tool"]))
        self.assertEqual(self.calls, [])  # read only: no container

    def test_session_of_a_foreign_session_says_why_and_prints_nothing_else(self):
        self.snaps = [mutated(running_snap(), ("jobs", 0, "byAdmin"), False)]
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 2)
        out = self.assertOutput("session", owned=False)
        self.assertTrue(out["ownRefusal"])
        self.assertEqual({k for k, v in out.items() if v is not None}, _HEAD | {"owned", "ownRefusal"})

    def test_wait_for_deleted_waits_for_the_purge_not_the_state(self):
        self.snaps = [mutated(purged_snap(), ("purge", "livePins"), 1)]
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "deleted", "--wait-s", "1"), 1)
        self.assertFalse(self.emitted[-1]["reached"])
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "deleted", "--wait-s", "1"), 0)
        self.assertTrue(self.emitted[-1]["reached"])

    def test_wait_for_suspended_uses_the_strict_predicate(self):
        self.snaps = [mutated(suspended_snap(), ("final", "sealed"), False)]
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s", "1"), 1)
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s", "1"), 0)

    def test_wait_for_running_and_native_ready_are_two_things(self):
        """Running needs its one open run; native-ready needs this tool's last attempt, and without one says so at once."""
        ready = ("session", "ailab-k8s-4", S, "--wait-s", "1", "--wait-for", "native-ready")
        for snap, reached in ((running_snap(), True), (suspended_snap(), False),
                              (mutated(running_snap(), ("runs", 0, "endedAt"), T0), False)):
            self.snaps = [snap]
            self.assertEqual(self.main(*ready[:-1], "running"), 0 if reached else 1)
            self.assertOutput("session", waitFor="running", reached=reached)
        self.snaps = [resumed_snap(OP2)]
        self.assertEqual(self.main(*ready), 1)
        self.assertOutput("session", waitFor="native-ready", reached=False, attempts=[])

    def test_a_zero_wait_is_decided_by_the_first_read(self):
        """`--wait-s 0` asks whether it is there now: from the one snapshot that every other fact of the answer is from."""
        for want, there, not_there in (("suspended", suspended_snap(), running_snap()),
                                       ("running", running_snap(), suspended_snap()),
                                       ("deleted", purged_snap(), mutated(purged_snap(), ("purge", "livePins"), 1))):
            for snap, later, reached in ((there, not_there, True), (not_there, there, False)):
                self.snaps, n = [snap, later], self.reads
                rc = self.main("session", "ailab-k8s-4", S, "--wait-for", want, "--wait-s", "0")
                self.assertEqual((rc, self.reads - n), (0 if reached else 1, 1), (want, reached))
                self.assertOutput("session", waitFor=want, reached=reached, waitedS=0.0)

    def test_a_wait_never_outlives_its_bound(self):
        self.snaps = [running_snap()]
        t0 = time.monotonic()
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s", "1"), 1)
        took = time.monotonic() - t0
        self.assertTrue(0.9 < took < 5, took)  # it did wait, and no longer than that
        self.assertGreater(self.reads, 2)
        self.assertOutput("session", waitFor="suspended", reached=False)
        # an answer that arrives after it is no answer, whatever it says
        self.snaps, n = [running_snap(), suspended_snap()], self.reads
        self.db.on_read = lambda name, p: time.sleep(1.1) if self.reads == n + 2 else None
        self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s", "1"), 1)
        self.assertOutput("session", waitFor="suspended", reached=False)
        self.assertEqual(self.reads, n + 2)

    def test_the_first_read_is_inside_the_bound_too(self):
        """The bound starts before it: a match that arrives late is a timeout, and the polling gets only what is left."""
        wait = ("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s")
        real, polls = self.w.wait_session, []
        self.w.wait_session = lambda *a, **k: (polls.append(a[3]), real(*a, **k))[1]

        def first_read_takes(seconds):
            polls.clear()
            n = self.reads
            self.db.on_read = lambda name, p: time.sleep(seconds) if name == "session" and self.reads == n + 1 else None
        self.snaps = [suspended_snap()]
        first_read_takes(1.1)
        self.assertEqual(self.main(*wait, "1"), 1)
        self.assertGreaterEqual(self.assertOutput("session", waitFor="suspended", reached=False)["waitedS"], 1.1)
        self.assertEqual((self.reads, polls), (1, []))
        first_read_takes(0.3)  # in time
        self.assertEqual(self.main(*wait, "5"), 0)
        self.assertOutput("session", waitFor="suspended", reached=True)
        # in time for --wait-s, but the window has ended
        self.w.bound_window = lambda: self.w.Window(self.holder, "ailab-k8s-4", K4, time.time() + 0.2)
        first_read_takes(0.4)
        self.assertEqual(self.main(*wait, "5"), 1)
        self.assertOutput("session", waitFor="suspended", reached=False)
        self.assertEqual(polls, [])
        self.w.bound_window = lambda: self.w.Window(self.holder, "ailab-k8s-4", K4, self.end)
        self.snaps = [running_snap(), suspended_snap()]  # no match yet: the rest of the 5 s, not another 5
        first_read_takes(0.6)
        self.assertEqual(self.main(*wait, "5"), 0)
        self.assertEqual(len(polls), 1)
        self.assertTrue(4 < polls[0] <= 4.4, polls)
        self.assertGreaterEqual(self.assertOutput("session", reached=True)["waitedS"], 0.6)
        # --wait-s 0 has no bound: however long its one read takes, that read is the answer
        self.snaps = [suspended_snap()]
        first_read_takes(0.3)
        self.assertEqual(self.main(*wait, "0"), 0)
        self.assertOutput("session", waitFor="suspended", reached=True, waitedS=0.0)

    def test_bad_arguments_are_refused_by_the_parser(self):
        for argv, about in ((("session", "ailab-k8s-4", "not-a-uuid"), "SESSION"),
                            (("suspend", "ailab-k8s-4", S, "--wait-s", "901"), "--wait-s"),
                            (("delete-session", "ailab-k8s-4", S, "--wait-s", "-1"), "--wait-s"),
                            (("session", "ailab-k8s-4", S, "--wait-for", "nonsense"), "--wait-for"),
                            (("suspend", "ailab-k8s-4", S, "--operation-id", OP), "--operation-id"),
                            (("resume", "ailab-k8s-4", S, "--preview", "f", "--name", "x"), "--name"),
                            (("resume", "ailab-k8s-4", S, "--preview", "f", "--operation-id", OP), "--operation-id")):
            with self.assertRaises(SystemExit, msg=argv) as cm, redirect_stderr(io.StringIO()) as err:
                self.main(*argv)
            self.assertEqual(cm.exception.code, 2, argv)
            self.assertIn(about, err.getvalue().splitlines()[-1], argv)  # refused for that argument, not for another reason
        self.assertEqual((self.calls, self.emitted, self.reads), ([], [], 0))

    def test_help_lists_every_new_op(self):
        def shown(*argv):
            with self.assertRaises(SystemExit) as cm, redirect_stdout(io.StringIO()) as out:
                self.main(*argv, "--help")
            self.assertEqual(cm.exception.code, 0, argv)
            return out.getvalue()
        ops = re.search(r"\{([a-z0-9,-]+)\}", shown()).group(1).split(",")
        for op in ("sessions", "session", "suspend", "delete-session", "resume"):
            self.assertIn(op, ops)
            self.assertRegex(shown(op), rf"^usage: .*\b{op}\b")

    def test_credential_shaped_values_never_reach_the_output(self):
        """Every text field of the snapshot, one at a time: none reaches stdout or stderr, whole or in part."""
        def paths(v, at=()):
            for k, x in (v.items() if isinstance(v, dict) else enumerate(v)):
                if isinstance(x, (dict, list)):
                    yield from paths(x, (*at, k))
                elif isinstance(x, str):
                    yield (*at, k)
        more = {"journal": [{"operationId": OP1, "action": "suspend", "byAdmin": True, "createdAt": T0}],
                "restores": resumed_snap(OP2)["restores"]}
        for op, base in (("delete-session", handover_snap(**more)), ("suspend", running_snap(**more))):
            found, sent = list(paths(base)), 0
            self.assertGreater(len(found), 20)
            for path in found:
                for seen in (self.emitted, self.said, self.calls):
                    seen.clear()
                self.w.update_state(lambda d: d["requests"].clear())  # so that each one would send, and print its id first
                self.snaps = [mutated(base, path, SECRET)]
                with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as printed:
                    self.main("session", "ailab-k8s-4", S)
                    self.main(op, "ailab-k8s-4", S, "--wait-s", "0")
                self.assertTrue(self.emitted, path)
                self.assertEqual(len(self.said), len(self.calls), path)
                sent += len(self.said)
                text = json.dumps([self.emitted, self.said]) + err.getvalue() + printed.getvalue()
                self.assertEqual([p for p in SECRET.split("_") if p in text], [], (op, path))
            self.assertGreater(sent, 5, op)  # `say` is reached with such a value in the snapshot, and not just once


class ResumeCase(TwoB):
    """A Suspended session, its recorded final preview FILE, and a container that answers as add_agent does."""

    def setUp(self):
        super().setUp()
        self.view = self.t.preview_view(hub_preview(), K4, W1, A2, "native")
        self.path = os.path.join(self.state, "pv.json")
        Path(self.path).write_text(json.dumps(self.view, indent=1, sort_keys=True) + "\n")
        self.sha = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        self.w.record_preview(self.w.preview_key(K4, W1, A2), self.sha)
        self.w.record_final(REF, A2, W1, self.sha)
        self.snaps = [suspended_snap()]
        self.job = {"jobId": J2, "workerId": W2, "state": "queued", "installationId": K4}
        self.answers["add-agent"] = self.add_answer

    def attempts(self):
        return self.w.read_state()["resumes"].get(REF, {}).get("attempts", [])

    def after_send(self, make):
        """The database: Suspended until the container ran, then make(the attempt's own operation id)."""
        real = self.answers["add-agent"]

        def add(op):
            self.snaps = [make(self.arg(op, "--operation-id"))]
            return real(op) if callable(real) else real
        self.answers["add-agent"] = add

    def new_preview(self, name="pv2.json"):
        """Another FILE restore-preview wrote for the same final (a corrected, fresh preview): other bytes, recorded."""
        path = os.path.join(self.state, name)
        Path(path).write_text(json.dumps(self.view, indent=2, sort_keys=True) + "\n")
        sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        self.w.record_preview(self.w.preview_key(K4, W1, A2), sha)
        self.w.record_final(REF,A2, W1, sha)
        return path

    def add_answer(self, op):
        body = self.sent_body(op)
        return 0, {"op": "add-agent", "sent": True, "status": 202, "polled": False, "job": self.job,
                   "sentBody": body, "preview": self.view}

    def sent_body(self, op):
        """The body the container would send for these arguments (relay-e2e-call.py add_agent)."""
        body = {"operationId": self.arg(op, "--operation-id"),
                "name": f"pw-web-s{int(self.arg(op, '--slot')):02d}-a{self.arg(op, '--attempt')}",
                "channelId": self.t.CHANNEL, "slot": SLOT,
                "restoreFrom": {"workerId": self.arg(op, "--restore-from"), "archiveId": self.arg(op, "--restore-archive"),
                                "sha256": self.arg(op, "--restore-sha256"),
                                "acceptedOmissions": self.arg(op, "--restore-omissions"), "mode": "native"},
                "sessionId": self.arg(op, "--session-id")}
        if "--capture-interval-s" in op:
            body["captureIntervalSeconds"] = int(self.arg(op, "--capture-interval-s"))
        return body

    def resume(self, *extra, wait="0", ready="0", path=None):
        return self.main("resume", "ailab-k8s-4", S, "--preview", path or self.path, "--wait-s", wait, "--ready-wait-s",
                         ready, *extra)


class Resume(ResumeCase):
    def test_a_resume_is_dispatched_with_wait_0_and_the_tools_own_names_and_ids(self):
        self.assertEqual(self.resume(), 1)  # accepted, not ready
        call = self.calls_of("add-agent")[0]
        self.assertEqual(self.arg(call, "--wait-s"), "0")
        self.assertEqual(self.arg(call, "--session-id"), S)
        self.assertEqual((self.arg(call, "--name-kind"), self.arg(call, "--attempt")), ("successor", "1"))
        self.assertEqual(self.arg(call, "--slot"), "1")
        self.assertEqual(self.arg(call, "--restore-from"), W1)
        self.assertEqual(self.arg(call, "--restore-archive"), A2)
        self.assertEqual(int(self.arg(call, "--until")), int(self.end - self.w.WRITE_MARGIN_S))
        self.assertEqual(self.arg(call, "--preview-digest"), self.t.view_digest(self.view))
        out = self.emitted[-1]
        self.assertEqual((out["name"], out["attempt"], out["accepted"], out["done"]), ("pw-web-s01-a1", 1, True, False))
        a = self.w.read_state()["resumes"][REF]["attempts"][0]
        self.assertEqual((a["status"], a["jobId"], a["workerId"]), ("accepted", J2, W2))
        self.assertEqual(a["operationId"], out["operationId"])

    def test_the_attempt_is_persisted_and_printed_before_the_container_starts(self):
        seen = {}
        real = self.answers["add-agent"]

        def add(op):
            seen["state"] = self.w.read_state()["resumes"][REF]["attempts"][0]["status"]
            return real(op)
        self.answers["add-agent"] = add
        self.resume()
        self.assertEqual(seen["state"], "uncertain")  # marked before the container ran
        kinds = [o[0] for o in self.order]
        self.assertLess(kinds.index("say"), kinds.index("call"))

    def test_resume_is_done_only_when_this_attempts_restore_is_native_ready(self):
        """Mutation 12: running is not ready."""
        self.after_send(lambda op: dict(mutated(resumed_snap(op), ("restores", 0, "nativeState"), "preparing"),
                                        observedAt="2026-12-16T10:01:00.000000Z"))
        self.assertEqual(self.resume(wait="1", ready="1"), 1)
        self.assertOutput("resume", done=False, outcome="timeout", jobState="running", nativeState="preparing",
                          jobRunningAt="2026-12-16T10:01:00.000000Z", nativeReadyAt=None,
                          nativeReadyWhyNot="native state preparing")
        self.assertEqual(self.attempts()[0]["status"], "accepted")

    def test_a_restore_of_another_attempts_job_is_not_this_attempts_finding_8(self):
        """The hub's job for ANOTHER operation id is running and native-ready: nothing of it is this attempt's."""
        self.after_send(lambda op: resumed_snap(OP2))
        self.assertEqual(self.resume(wait="0", ready="0"), 1)
        self.assertOutput("resume", done=False, outcome="accepted", jobState=None, jobRunningAt=None,
                          nativeReadyWhyNot="no start job of this attempt")

    def test_resume_ready_when_the_database_says_native_ready(self):
        """Finding 16: the job running and native-ready are two observations, each with its own time."""
        seq = []

        def add(op):
            job = self.arg(op, "--operation-id")
            early = dict(mutated(resumed_snap(job), ("restores", 0, "nativeState"), "preparing"),
                         observedAt="2026-12-16T10:01:00.000000Z")
            self.snaps = [early, early, dict(resumed_snap(job), observedAt="2026-12-16T10:02:00.000000Z")]
            seq.append(job)
            return self.add_answer(op)
        self.answers["add-agent"] = add
        self.assertEqual(self.resume(wait="2", ready="2"), 0)
        out = self.assertOutput("resume", done=True, outcome="ready", nativeState="native-ready", workerId=W2, jobId=J2,
                                jobRunningAt="2026-12-16T10:01:00.000000Z", nativeReadyWhyNot=None,
                                nativeReadyAt="2026-12-16T10:02:00.000000Z", observedAt="2026-12-16T10:02:00.000000Z")
        self.assertEqual(set(out["request"]), ATTEMPT_RECORD)  # the complete attempt, its body included
        self.assertEqual((out["request"]["status"], out["request"]["body"]["sessionId"], out["operationId"]),
                         ("ready", S, seq[0]))
        self.assertEqual(set(out["accounting"]), ACCOUNTING)
        self.assertEqual(self.attempts()[0]["status"], "ready")
        # `session --wait-for native-ready` decides it for that same attempt
        for wait_s in ("0", "1"):
            wait = ("session", "ailab-k8s-4", S, "--wait-s", wait_s, "--wait-for", "native-ready")
            self.snaps = [resumed_snap(seq[0])]
            self.assertEqual(self.main(*wait), 0, wait_s)
            self.assertOutput("session", waitFor="native-ready", reached=True, nativeReady={"ready": True, "whyNot": None})
            self.snaps = [mutated(resumed_snap(seq[0]), ("restores", 0, "nativeState"), "preparing")]
            self.assertEqual(self.main(*wait), 1, wait_s)
            self.assertOutput("session", waitFor="native-ready", reached=False,
                              nativeReady={"ready": False, "whyNot": "native state preparing"})

    def test_a_resume_with_two_zero_waits_reads_once_for_each_after_it(self):
        self.after_send(resumed_snap)
        self.assertEqual(self.resume(wait="0", ready="0"), 0)
        self.assertOutput("resume", done=True, outcome="ready", jobState="running", nativeState="native-ready")
        self.assertEqual(self.reads, 4)  # the decision, the recheck, the start job running, native-ready

    def test_a_failed_attempt_is_reported_and_needs_new_attempt(self):
        self.after_send(lambda op: mutated(resumed_snap(op), ("jobs", 1, "state"), "failed"))
        self.assertEqual(self.resume(wait="2", ready="1"), 1)
        self.assertOutput("resume", outcome="failed", done=False, accepted=True)
        self.assertEqual(self.attempts()[0]["status"], "failed")
        # the session returned to Suspended with the failed successor's carrier (the handover, finding 7): a second
        # resume without --new-attempt is refused, with it makes a2, from the SAME final of the predecessor
        self.snaps = [handover_snap()]
        self.answers["add-agent"] = self.add_answer
        n = len(self.calls)
        self.assertEqual(self.resume(), 2)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.resume("--new-attempt"), 1)
        a = self.attempts()
        self.assertEqual([x["name"] for x in a], ["pw-web-s01-a1", "pw-web-s01-a2"])
        self.assertNotEqual(a[0]["operationId"], a[1]["operationId"])
        self.assertEqual((a[1]["sourceWorkerId"], a[1]["predecessorWorkerId"]), (W1, W2))

    def test_a_resume_with_a_good_file_needs_the_windows_cluster_and_a_session_of_ours(self):
        """With a FILE that cannot be read, `resume` refuses whatever else holds: here only the cluster, or whose it is."""
        self.assertEqual(self.main("resume", "ailab-k8s-3", S, "--preview", self.path, "--wait-s", "0", "--ready-wait-s",
                                   "0"), 2)
        for snap in (None, mixed(suspended_snap()), mutated(suspended_snap(), ("workers", 0, "otherStartJobs"), True),
                     mutated(suspended_snap(), ("adminUsers",), 2),
                     mutated(suspended_snap(), ("session", "installationId"), K3)):
            self.snaps = [snap]
            self.assertEqual(self.resume(), 2)
        self.assertEqual((self.calls, self.attempts(), self.emitted), ([], [], []))
        self.snaps = [suspended_snap()]
        self.assertEqual(self.resume(), 1)  # the same FILE, with both
        self.assertEqual(len(self.calls), 1)

    def test_the_source_is_the_final_archives_worker_never_current_worker_id(self):
        """Mutation 11."""
        snap = suspended_snap()
        snap["session"]["currentWorkerId"] = W2  # a later worker; the final archive is W1's
        self.snaps = [snap]
        self.resume()
        call = self.calls_of("add-agent")[0]
        self.assertEqual(self.arg(call, "--restore-from"), W1)
        # an assertion that names the other worker is refused, nothing sent
        self.calls.clear()
        self.assertEqual(self.resume("--restore-from", W2), 2)
        self.assertEqual(self.calls, [])

    def test_the_slot_and_source_assertions_are_checked_against_the_database(self):
        self.assertEqual(self.resume("--slot", "relay-cc741145-s02"), 2)
        self.assertEqual(self.resume("--restore-from", W2), 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.resume("--slot", SLOT, "--restore-from", W1), 1)
        self.assertEqual(len(self.calls_of("add-agent")), 1)

    def test_resume_needs_a_fresh_preview_of_the_sessions_final(self):
        """Mutation 10."""
        other = os.path.join(self.state, "other.json")
        Path(other).write_text(json.dumps(self.view, indent=3))  # other bytes: not recorded
        for path in (other, "/nonexistent", self.state):
            self.assertEqual(self.resume(path=path), 2, path)
        # recorded as the session's final but not a file restore-preview wrote (an edited copy)
        self.w.record_final(REF,A2, W1, hashlib.sha256(Path(other).read_bytes()).hexdigest())
        self.assertEqual(self.resume(path=other), 2)
        # recorded but not recorded as THIS session's final
        self.w.update_state(lambda d: d["sessionFinals"].clear())
        self.assertEqual(self.resume(), 2)
        # recorded for another archive
        self.w.record_final(REF,W2, W1, self.sha)
        self.assertEqual(self.resume(), 2)
        # a files-only file
        files_only = self.t.preview_view(hub_preview(), K4, W1, A2, "files-only")
        p = os.path.join(self.state, "fo.json")
        Path(p).write_text(json.dumps(files_only))
        sha = hashlib.sha256(Path(p).read_bytes()).hexdigest()
        self.w.record_preview(self.w.preview_key(K4, W1, A2), sha)
        self.w.record_final(REF,A2, W1, sha)
        self.assertEqual(self.resume(path=p), 2)
        self.assertEqual(self.calls, [])

    def test_the_container_is_told_the_digest_so_a_stale_preview_sends_nothing(self):
        self.resume()
        self.assertIn("--preview-digest", self.calls_of("add-agent")[0])

    def test_resume_of_a_session_that_is_not_suspended_is_refused(self):
        for snap in (running_snap(), mutated(suspended_snap(), ("final", "sealed"), False),
                     mutated(suspended_snap(), ("session", "state"), "resuming")):
            self.snaps = [snap]
            self.assertEqual(self.resume(), 2)
        self.assertEqual(self.calls, [])

    def test_a_job_with_the_attempts_operation_id_resolves_an_uncertain_attempt_without_a_send(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.resume()
        a = self.w.read_state()["resumes"][REF]["attempts"][0]
        n = len(self.calls)
        snap = resumed_snap(a["operationId"])
        snap["restores"][0]["nativeState"] = "preparing"
        self.snaps = [snap]
        self.resume()
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.w.read_state()["resumes"][REF]["attempts"][0]["status"], "accepted")

    def test_a_stored_body_that_no_longer_matches_is_never_re_sent(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.resume()
        n = len(self.calls)
        self.assertEqual(self.resume("--capture-interval-s", "1800"), 2)  # it would be another request under that id
        self.w.update_state(lambda d: d["resumes"][REF]["attempts"][0]["body"]["restoreFrom"].__setitem__("sha256", "0" * 64))
        self.assertEqual(self.resume(), 2)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.attempts()[0]["status"], "uncertain")

    def test_a_sent_body_that_differs_from_the_stored_one_is_not_accepted(self):
        self.answers["add-agent"] = lambda op: (0, {"op": "add-agent", "sent": True, "status": 202, "polled": False,
                                                    "job": self.job, "sentBody": dict(self.sent_body(op),
                                                                                       name="pw-web-s01-a7")})
        self.assertEqual(self.resume(), 1)
        self.assertEqual(self.w.read_state()["resumes"][REF]["attempts"][0]["status"], "uncertain")

    def test_a_coded_refusal_ends_the_attempt_and_nothing_else(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409,
                                         "error": {"code": "session_capture_required", "status": 409}})
        self.assertEqual(self.resume(), 1)
        self.assertEqual(self.attempts()[0]["status"], "refused")
        self.assertIn("jobs_by_operation", self.db.reads)  # only after the start jobs were read for exactly this id
        self.assertOutput("resume", outcome="refused", accepted=False, error={"code": "session_capture_required"})

    def test_a_refusal_after_the_job_was_committed_is_an_acceptance_finding_5(self):
        """Relay commits the Resume job before the grant approval: a 409 worker_limit can leave a committed job."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409,
                                         "error": {"code": "worker_limit", "status": 409}})
        self.after_send(lambda op: mutated(mutated(resumed_snap(op), ("jobs", 1, "state"), "queued"),
                                           ("session", "state"), "resuming"))
        self.assertEqual(self.resume(), 1)
        out = self.assertOutput("resume", outcome="accepted", accepted=True, resolved="accepted-by-job", jobId=J2,
                                jobState="queued", error={"code": "worker_limit"})
        a = self.attempts()[0]
        self.assertEqual((a["status"], a["jobId"], a["workerId"]), ("accepted", J2, W2))
        n = len(self.calls)
        self.assertEqual(self.resume("--new-attempt"), 2)  # it may not be replaced
        self.assertEqual((len(self.calls), len(self.attempts())), (n, 1))
        self.assertEqual(self.resume(), 1)  # and it is polled, never re-sent
        self.assertEqual(len(self.calls), n)
        self.assertEqual(out["request"]["status"], "accepted")

    def test_an_uncertain_attempt_is_resolved_before_the_state_precheck_and_resent_with_the_same_id_and_body(self):
        """R6."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.assertEqual(self.resume(), 1)
        a = self.w.read_state()["resumes"][REF]["attempts"][0]
        self.assertEqual(a["status"], "uncertain")
        # Resuming, with no start job of ours: not our Resume (the hub commits the job with that state). The attempt is
        # still continued, not refused; but nothing is sent into that state, and it keeps its id and its uncertainty
        self.answers["add-agent"] = self.add_answer
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "resuming")]
        self.sender_gone()
        aged = self.attempts()
        self.assertEqual(self.resume(), 1)
        self.assertEqual((len(self.calls_of("add-agent")), self.attempts()), (1, aged))
        self.assertOutput("resume", outcome="uncertain", sent=False, accepted=None, operationId=a["operationId"])
        # Suspended again: the same id and body go out
        self.snaps = [suspended_snap()]
        self.assertEqual(self.resume(), 1)
        calls = self.calls_of("add-agent")
        self.assertEqual([self.arg(c, "--operation-id") for c in calls], [a["operationId"]] * 2)
        self.assertEqual(len(self.w.read_state()["resumes"][REF]["attempts"]), 1)

    def test_a_refusal_that_cannot_be_reconciled_stays_uncertain_finding_5(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409,
                                         "error": {"code": "worker_limit", "status": 409}})
        self.db.fail = {"jobs_by_operation": True}
        self.assertEqual(self.resume(), 1)
        self.assertOutput("resume", outcome="uncertain", accepted=None, error="refusal-not-reconciled")
        self.assertEqual(self.attempts()[0]["status"], "uncertain")
        self.assertEqual(self.resume("--new-attempt"), 2)
        self.db.fail = {}
        op = self.attempts()[0]["operationId"]  # a job with that id that is not the admin's, or of another session
        for other in ({"byAdmin": False, "sessionId": S}, {"byAdmin": True, "sessionId": S2}):
            self.db.jobs = [dict({"id": J2, "workerId": W2, "state": "queued", "operationId": op, "installationId": K4},
                                 **other)]
            self.sender_gone()
            self.assertEqual(self.resume(), 1)
            self.assertOutput("resume", outcome="uncertain", error="refusal-not-reconciled", resend=True)

    def test_a_job_that_commits_after_a_refusal_reopens_the_attempt_before_another_is_allowed_finding_5(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409,
                                         "error": {"code": "slot_busy", "status": 409}})
        self.resume()
        a = self.attempts()[0]
        self.assertEqual(a["status"], "refused")
        n = len(self.calls)
        self.snaps = [mutated(mutated(resumed_snap(a["operationId"]), ("jobs", 1, "state"), "queued"),
                              ("session", "state"), "resuming")]
        self.assertEqual(self.resume("--new-attempt"), 2)
        self.assertEqual((self.attempts()[0]["status"], self.attempts()[0]["firstResponse"]),  # the first answer stays
                         ("accepted", {"status": 409, "code": "slot_busy"}))
        self.assertEqual((len(self.calls), len(self.attempts())), (n, 1))

    def test_every_ambiguous_answer_leaves_the_attempt_uncertain_finding_4(self):
        for name, answer in {
            "no answer": (1, {"op": "add-agent", "sent": True, "error": "no answer"}),
            "no `sent`": (1, {"op": "add-agent", "error": "timed out after 600s"}),
            "`sent` null": (1, {"op": "add-agent", "sent": None, "error": "failed (X)"}),
            "403": (1, {"op": "add-agent", "sent": True, "status": 403, "error": {"code": "FORBIDDEN"}}),
            "uncoded 409": (1, {"op": "add-agent", "sent": True, "status": 409, "error": {"code": "unknown"}}),
            "429": (1, {"op": "add-agent", "sent": True, "status": 429, "error": {"code": "rate_limited"}}),
            "that id was used": (1, {"op": "add-agent", "sent": True, "status": 409,
                                     "error": {"code": "operation_conflict"}}),
            "a 202 without its job": (0, {"job": None}), "a 202 without its worker": (0, {"job": {"jobId": J2}}),
            "a 202 without its job's id": (0, {"job": {"workerId": W2}}), "accepted, the sign-out unconfirmed": (4, {}),
            "a 202 that does not say it was sent": (0, {"sent": None}),
        }.items():
            self.w.update_state(lambda d: d["resumes"].clear())
            # (a 202: the full answer add_agent gives, its body the one that was sent, but for that one thing)
            self.answers["add-agent"] = answer if "op" in answer[1] else lambda op, answer=answer: (
                answer[0], {**self.add_answer(op)[1], **answer[1]})
            self.assertEqual(self.resume(), 1, name)
            self.assertEqual(self.attempts()[0]["status"], "uncertain", name)
            self.assertOutput("resume", outcome="uncertain", accepted=None, done=False)
            self.sender_gone()
            first = self.attempts()[0]
            self.answers["add-agent"] = (2, {"op": "add-agent", "sent": False, "error": "login-failed"})
            self.assertEqual(self.resume(), 1, name)  # this retry never left; the first one may have landed
            self.assertEqual(self.attempts(), [first], name)
            self.assertOutput("resume", outcome="uncertain", accepted=None, sent=False)
            self.assertEqual(self.resume(path=self.new_preview()), 2, name)
            self.assertEqual(self.resume("--new-attempt"), 2, name)  # nothing replaces it
            self.assertEqual(self.attempts(), [first], name)
            self.w.record_final(REF,A2, W1, self.sha)

    def test_a_resume_is_lost_only_by_the_real_resolution_with_the_job_check_finding_5(self):
        """R5 in a later window: past --until, no container, no job by that id anywhere. Then another FILE may be used."""
        w = self.w
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.resume()
        first = self.attempts()[0]
        now = first["until"] + w.LOST_AFTER_S + 5
        self.end = now + 600
        self.holder = bound_holder(self.end + w.CLEANUP_S)
        self.lease.holder, self.lease.exp = self.holder, self.end + 30
        with mock.patch.object(w.time, "time", lambda: now):
            for block in ("container", "job elsewhere", "jobs unreadable"):
                w.call_containers = lambda block=block: ["0123456789ab"] if block == "container" else []
                self.db.jobs = [{"id": J2, "workerId": None, "state": "queued", "operationId": first["operationId"],
                                 "byAdmin": True, "installationId": K4, "sessionId": S2}] if block == "job elsewhere" else []
                self.db.fail = {"jobs_by_operation": True} if block == "jobs unreadable" else {}
                self.assertEqual(self.resume(), 7 if block == "container" else 1, block)
                self.assertEqual(self.attempts()[0]["status"], "uncertain", block)
                # (each retry is a new dispatch, with this window's --until: put the first one's back)
                w.attempt_update(REF, 1, **{k: first[k] for k in w.DISPATCH_FIELDS})
            self.db.jobs, self.db.fail = [], {}
            self.answers["add-agent"] = self.add_answer
            self.assertEqual(self.resume(), 1)
        a = self.attempts()
        self.assertEqual([x["status"] for x in a], ["lost", "accepted"])
        self.assertEqual([x["name"] for x in a], ["pw-web-s01-a1", "pw-web-s01-a2"])
        self.assertEqual(len({x["operationId"] for x in a}), 2)

    def test_a_resume_the_container_did_not_send_returns_to_reserved(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "error": "the fresh preview is blocked"})
        self.assertEqual(self.resume(), 1)
        a = self.attempts()[0]
        self.assertEqual((a["status"], a["sentCount"], a["until"]), ("reserved", 0, None))
        self.assertOutput("resume", outcome="not-sent", sent=False, accepted=False, error="not-sent")

    def test_a_conclusively_unsent_attempt_is_replaced_by_a_corrected_preview_finding_15(self):
        """The hub's preview moved: the container sent nothing. A fresh FILE makes a new attempt, id and name."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "error": "the hub's selection differs",
                                         "preview": dict(self.view, piVersion="9.9.9")})
        self.assertEqual(self.resume(), 1)
        self.assertOutput("resume", outcome="not-sent", error="preview-differs", differs=["piVersion"])
        self.answers["add-agent"] = self.add_answer
        path = self.new_preview()
        self.assertEqual(self.resume(path=path), 1)
        a = self.attempts()
        self.assertEqual([(x["status"], x["name"]) for x in a], [("lost", "pw-web-s01-a1"), ("accepted", "pw-web-s01-a2")])
        self.assertEqual(a[0]["firstResponse"], {"unsent": True})
        self.assertEqual(len({x["operationId"] for x in a}), 2)
        self.assertEqual(self.arg(self.calls[-1], "--attempt"), "2")

    def test_the_same_file_resends_the_unsent_attempt_with_its_own_id(self):
        self.answers["add-agent"] = (7, {"op": "add-agent", "sent": False, "error": "the window is ending"})
        self.assertEqual(self.resume(), 7)
        op = self.attempts()[0]["operationId"]
        self.answers["add-agent"] = self.add_answer
        self.assertEqual(self.resume(), 1)
        self.assertEqual([(a["operationId"], a["status"]) for a in self.attempts()], [(op, "accepted")])

    def test_a_closed_pipe_drops_the_never_sent_attempt(self):
        self.w.say = mock.Mock(side_effect=BrokenPipeError())
        self.assertEqual(self.resume(), 1)
        self.w.say.assert_called_once()
        self.assertEqual((self.calls, self.w.read_state()["resumes"]), ([], {}))


class Round2Case(ResumeCase):
    def during_credentials(self, change):
        """Another administrator acts while this host fetches its credentials (OpenBao, seconds): after every check that
        came before them."""
        real = self.w.admin_creds
        self.w.admin_creds = lambda: (change(), real())[1]


class Round2(Round2Case):
    """Review round 2, findings 20 to 26: the window's commands (close's are in TwoBClose)."""
    LATER = ("suspend", "ailab-k8s-4", S, "--wait-s", "0")
    NO_ANSWER = (1, {"op": "session-action", "error": "timed out after 180s", "sent": None})

    def uncertain(self, kind="suspend"):
        """One request of `kind` whose container never answered, and the record it left."""
        self.answers.update({"session-action": self.NO_ANSWER, "stop-agent": self.NO_ANSWER})
        self.snaps = [suspended_snap() if kind == "delete" else running_snap()]
        argv = {"suspend": self.LATER, "stop": ("stop", "ailab-k8s-4", W1, "--wait-s", "0"),
                "delete": ("delete-session", "ailab-k8s-4", S, "--wait-s", "0")}[kind]
        self.assertEqual(self.main(*argv), 1)
        key = f"delete/{REF}/1" if kind == "delete" else f"{kind}/{REF}/{W1}/1"
        self.assertEqual(self.record(key)["status"], "uncertain")
        return argv, key

    def test_a_retry_waits_until_its_earlier_sender_is_gone_finding_20(self):
        """A killed host leaves a container that can still send: nothing is re-sent, or replaced, beside it."""
        w = self.w
        argv, key = self.uncertain()
        rec, n = self.record(key), len(self.calls)
        del self.answers["session-action"]
        self.assertEqual(self.main(*argv), 7)  # too young: its request may still be on its way
        self.assertOutput("suspend", sent=False, accepted=None, outcome="uncertain", error="earlier-sender-may-run")
        self.sender_gone()
        aged = self.record(key)
        w.call_containers = lambda: ["0123456789ab"]
        self.assertEqual(self.main(*argv), 7)  # old enough, but a call container still runs
        w.call_containers = mock.Mock(side_effect=SystemExit("docker failed"))
        self.assertEqual(self.main(*argv), 7)  # docker cannot say
        self.assertEqual((len(self.calls), self.record(key), rec["operationId"]), (n, aged, aged["operationId"]))
        w.call_containers = lambda: []
        self.main(*argv)
        self.assertEqual([self.arg(c, "--operation-id") for c in self.calls_of("session-action")], [rec["operationId"]] * 2)
        self.assertEqual(w.SEND_TIMEOUT_S + w.HTTP_TIMEOUT_S, 210)
        self.assertIn(f"timeout={w.HTTP_TIMEOUT_S})", (ROOT / "scripts" / "relay-admin-call.py").read_text())

    def test_a_retrys_refusal_never_settles_the_earlier_dispatch_finding_20(self):
        argv, key = self.uncertain()
        self.sender_gone()
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                                              "error": {"code": "suspended_cap_reached"}})
        self.assertEqual(self.main(*argv), 1)
        self.assertOutput("suspend", outcome="uncertain", accepted=None, status=409, error={"code": "suspended_cap_reached"})
        self.assertEqual((self.record(key)["status"], list(self.w.read_state()["requests"])), ("uncertain", [key]))

    def test_a_resume_retry_follows_the_same_two_rules_finding_20(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": None, "error": "timed out"})
        self.assertEqual(self.resume(), 1)
        first, n = self.attempts()[0], len(self.calls)
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409, "error": {"code": "slot_busy"}})
        self.assertEqual(self.resume(), 7)
        self.assertOutput("resume", sent=False, outcome="uncertain", error="earlier-sender-may-run")
        self.assertEqual((len(self.calls), self.attempts()), (n, [first]))
        self.sender_gone()
        self.assertEqual(self.resume(), 1)  # sent, refused, no start job: the FIRST dispatch is still not settled
        self.assertOutput("resume", outcome="uncertain", accepted=None, error={"code": "slot_busy"}, resend=True)
        self.assertEqual([(a["status"], a["operationId"]) for a in self.attempts()], [("uncertain", first["operationId"])])
        self.assertEqual(self.resume("--new-attempt"), 2)

    def test_a_reservation_never_hides_the_other_endpoints_request_finding_21(self):
        """A Stop that failed to sign in, then a Suspend nobody answered: the Stop's retry must not send beside it."""
        stop = ("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        for status, answer in (("uncertain", self.NO_ANSWER), ("accepted", (0, {"op": "session-action", "sent": True,
                                                                               "status": 200, "accepted": True}))):
            self.w.update_state(lambda d: d["requests"].clear())
            self.calls.clear()
            self.snaps = [running_snap()]
            self.answers.update({"stop-agent": (2, {"op": "stop-agent", "sent": False, "error": "login-failed"}),
                                 "session-action": answer})
            self.main(*stop)
            self.assertEqual(self.record(f"stop/{REF}/{W1}/1")["status"], "reserved")
            self.main(*self.LATER)
            self.assertEqual(self.record(f"suspend/{REF}/{W1}/1")["status"], status)
            self.sender_gone()
            self.assertEqual(self.main(*stop), 1)
            self.assertEqual([c[0] for c in self.calls], ["stop-agent", "session-action"], status)  # nothing more was sent
            self.assertOutput("stop", sent=False, resolved="polling-suspend", requestKey=f"suspend/{REF}/{W1}/1")

    def test_a_session_that_moved_on_is_polled_whatever_the_record_says_finding_22(self):
        for kind, moved, finished in (
                ("delete", mutated(suspended_snap(), ("session", "state"), "deleting"), purged_snap()),
                ("delete", mutated(purged_snap(), ("purge", "reposLive"), 1), purged_snap()),
                ("suspend", mutated(running_snap(), ("session", "state"), "suspending"), suspended_snap()),
                ("suspend", mutated(running_snap(), ("session", "state"), "deleting"), None),
                ("stop", mutated(running_snap(), ("session", "state"), "suspending"), suspended_snap())):
            self.w.update_state(lambda d: d["requests"].clear())
            argv, key = self.uncertain(kind)
            self.sender_gone()
            n, rec = len(self.calls), self.record(key)
            self.snaps = [moved]  # and no journal row of ours: this request never arrived, or not yet
            self.assertEqual(self.main(*argv), 1, kind)
            op = "delete-session" if kind == "delete" else kind
            self.assertOutput(op, sent=False, accepted=None, resolved="already-underway", requestKey=key)
            self.assertEqual((len(self.calls), self.record(key)), (n, rec), (kind, moved["session"]["state"]))
            if finished:  # the database ends it, still without a send
                self.snaps = [finished]
                self.assertEqual(self.main(*argv), 0)
                self.assertOutput(op, done=True, sent=False, accepted=None)
                self.assertEqual(len(self.calls), n)

    def test_a_request_is_rechecked_after_the_credentials_finding_23(self):
        for argv, kind, before, then in (
                (("delete-session", "ailab-k8s-4", S), "delete", suspended_snap(), mixed(resumed_snap(OP2))),
                (("delete-session", "ailab-k8s-4", S), "delete", suspended_snap(),
                 mutated(suspended_snap(), ("session", "state"), "deleting")),
                (self.LATER[:3], "suspend", running_snap(), mixed(running_snap())),
                (self.LATER[:3], "suspend", running_snap(), resumed_snap(OP2)),  # another current worker now
                (("stop", "ailab-k8s-4", W1), "stop", running_snap(), mixed(running_snap()))):
            self.setUp()
            self.snaps = [before]
            self.during_credentials(lambda then=then: setattr(self, "snaps", [then]))
            self.assertNotEqual(self.main(*argv, "--wait-s", "0"), 0, (kind, then["session"]["state"]))
            self.assertEqual(self.calls, [], kind)
            (rec,) = self.w.read_state()["requests"].values()
            self.assertEqual((rec["status"], rec["sentCount"]), ("reserved", 0))  # never sent, and it says so
            self.assertOutput("delete-session" if kind == "delete" else kind, sent=False, outcome="not-sent")

    def test_a_resume_is_rechecked_after_the_credentials(self):
        """Mixed while still Suspended: neither the container's fresh preview nor the hub's state check would notice."""
        moved, resumed = later_final(), failed_resume()
        self.assertIsNone(self.w.suspended_why_not(moved) or self.w.suspended_why_not(resumed))
        changes = {"another account's job": mixed(suspended_snap()), "another final archive": moved,
                   "another current worker": resumed,
                   "not Suspended": mutated(suspended_snap(), ("session", "state"), "deleting"),
                   "not strictly Suspended": mutated(suspended_snap(), ("final", "sealed"), False)}
        for name, then in changes.items():
            self.setUp()
            creds = self.w.admin_creds
            self.during_credentials(lambda then=then: setattr(self, "snaps", [then]))
            self.assertEqual(self.resume(), 2, name)
            self.assertEqual(self.calls, [], name)
            (a,) = self.attempts()
            self.assertEqual((a["status"], a["sentCount"], a["until"]), ("reserved", 0, None), name)
            self.assertOutput("resume", sent=False, accepted=False, outcome="not-sent")
            self.w.admin_creds, self.snaps = creds, [suspended_snap()]  # as it was: the SAME id goes out now
            self.assertEqual(self.resume(), 1, name)
            self.assertEqual(self.arg(self.calls[0], "--operation-id"), a["operationId"], name)
        # a retry: refused the same way, and the first dispatch's id, times and uncertainty stay
        self.setUp()
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": None, "error": "timed out"})
        self.assertEqual(self.resume(), 1)
        self.sender_gone()
        first, creds = self.attempts(), self.w.admin_creds
        for name, then in changes.items():
            self.w.admin_creds, self.snaps = creds, [suspended_snap()]
            self.during_credentials(lambda then=then: setattr(self, "snaps", [then]))
            self.assertEqual(self.resume(), 1, name)
            self.assertEqual((len(self.calls), self.attempts()), (1, first), name)
            self.assertOutput("resume", sent=False, accepted=None, outcome="uncertain")

    def test_an_unsent_resume_of_an_earlier_current_worker_is_replaced(self):
        """The same final archive, so the same FILE: the stale attempt would otherwise refuse every later run."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "error": "login-failed"})
        self.assertEqual(self.resume(), 1)
        self.snaps = [failed_resume()]
        self.assertEqual(self.resume(), 1)
        self.assertEqual([(a["status"], a["firstResponse"], a["predecessorWorkerId"]) for a in self.attempts()],
                         [("lost", {"unsent": True}, W1), ("reserved", None, W2)])
        old, new = self.attempts()
        self.assertEqual([self.arg(c, "--operation-id") for c in self.calls], [old["operationId"], new["operationId"]])
        self.setUp()  # one that may have been sent is neither replaced nor sent again
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": None, "error": "timed out"})
        self.assertEqual(self.resume(), 1)
        self.sender_gone()
        first, self.snaps = self.attempts(), [failed_resume()]
        self.assertEqual(self.resume(), 1)
        self.assertEqual((len(self.calls), self.attempts()), (1, first))
        self.assertOutput("resume", sent=False, accepted=None, outcome="uncertain")

    def test_a_reserved_resume_needs_every_rule_of_a_new_one(self):
        """An attempt an earlier run reserved and never sent: FILE is no longer this session's recorded final preview."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "error": "login-failed"})
        self.assertEqual(self.resume(), 1)
        n = len(self.calls)
        self.w.update_state(lambda d: d["sessionFinals"].clear())
        self.assertEqual(self.resume(), 2)
        self.assertEqual((len(self.calls), self.attempts()[0]["status"]), (n, "reserved"))

    def test_resume_refuses_beside_an_uncertain_request_finding_24(self):
        """A Delete or Suspend still on its way would end the successor this Resume makes."""
        for kind in ("delete", "suspend", "stop"):
            self.w.update_state(lambda d: d["requests"].clear())
            argv, key = self.uncertain(kind)
            self.snaps = [suspended_snap()]
            n, op = len(self.calls), self.record(key)["operationId"]
            self.assertEqual(self.resume(), 2, kind)
            self.assertEqual((len(self.calls), self.attempts()), (n, []), kind)
            self.assertEqual(self.record(key)["status"], "uncertain")
        # the hub's journal settles it: the Resume goes on
        self.snaps = [mutated(suspended_snap(), ("journal",), [{"operationId": op, "action": "suspend", "byAdmin": True,
                                                                "createdAt": T0}])]
        self.assertEqual(self.resume(), 1)
        self.assertEqual(len(self.calls_of("add-agent")), 1)

    def test_nothing_of_a_session_is_printed_once_it_is_not_wholly_ours(self):
        """Whenever that shows: after the credentials, in the first wait, or between the job running and native-ready. Not
        even the facts that an earlier snapshot showed, while it still was."""
        facts = dict.fromkeys(("session", "accounting", "jobState", "jobRunningAt", "nativeState", "nativeReadyAt",
                               "nativeReadyWhyNot"))
        for name, then in (("between the two", lambda op: [mutated(
                resumed_snap(op), ("restores", 0, "nativeState"), "preparing"), mixed(resumed_snap(op))]),
                           ("the first wait", lambda op: [mixed(resumed_snap(op))])):
            self.setUp()

            def add(op, then=then):
                self.snaps = then(self.arg(op, "--operation-id"))
                return self.add_answer(op)
            self.answers["add-agent"] = add
            self.assertEqual(self.resume(wait="2", ready="2"), 1, name)
            out = self.assertOutput("resume", outcome="not-ours", done=False, **facts)
            self.assertEqual(out["request"]["status"], "accepted", name)  # our own attempt is still ours to print
        for op, first in (("suspend", running_snap()), ("delete-session", suspended_snap())):
            self.snaps = sending(first, mixed(first))
            self.assertEqual(self.main(op, "ailab-k8s-4", S, "--wait-s", "5"), 1)
            self.assertOutput(op, outcome="not-ours", sent=True, session=None, accounting=None)
        self.assertIsNone(self.emitted[-2]["runSeq"])
        for op in ("suspend", "resume"):
            self.setUp()
            self.snaps = [running_snap() if op == "suspend" else suspended_snap()]
            self.during_credentials(lambda: setattr(self, "snaps", [mixed(suspended_snap())]))
            self.assertEqual(self.main(*self.LATER) if op == "suspend" else self.resume(), 2)
            self.assertOutput(op, outcome="not-sent", session=None, accounting=None)

    def test_a_wait_stops_the_moment_the_session_is_not_wholly_ours_finding_25(self):
        """Another administrator resumes the session we wait on: its successor's ids are not ours to print."""
        theirs = mixed(resumed_snap(OP2))
        theirs["workers"][1].update(createdByAdmin=False, otherStartJobs=True)
        foreign = [theirs["workers"][1]["id"], *(j[k] for j in theirs["jobs"][1:] for k in ("id", "operationId"))]
        self.assertEqual(len(set(foreign)), 5)  # the successor, its job and the other account's job: all in `theirs`
        for want in ("running", "suspended", "deleted"):
            self.snaps = [suspended_snap(), theirs]
            if want == "suspended":
                self.snaps = [running_snap(), theirs]
            reads = self.reads
            self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", want, "--wait-s", "5"), 1, want)
            out = self.assertOutput("session", owned=False, reached=False, waitFor=want, session=None, accounting=None)
            self.assertEqual(self.reads, reads + 2)  # it stopped at the first snapshot that was not ours
            self.assertEqual([x for x in foreign if x in json.dumps(out)], [], want)
        self.snaps = sending(running_snap(), theirs)  # and the wait of a write
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 1)
        out = self.assertOutput("suspend", outcome="not-ours", session=None, done=False)
        self.assertEqual([x for x in foreign if x in json.dumps(out)], [])

    def test_sent_is_null_when_it_is_not_known_finding_26(self):
        """A container that timed out, or answered no JSON, may have sent: the receipt never says it did not."""
        for answer in ((1, {"op": "x", "error": "timed out after 180s"}), (1, {"op": "x", "sent": None, "error": "?"}),
                       (1, {"op": "x", "sent": "no", "error": "?"})):
            self.w.update_state(lambda d: (d["requests"].clear(), d["resumes"].clear()))
            self.answers.update({"session-action": answer, "stop-agent": answer, "add-agent": answer})
            self.snaps = [running_snap()]
            self.main(*self.LATER)
            self.assertIsNone(self.assertOutput("suspend", outcome="uncertain")["sent"])
            self.w.update_state(lambda d: d["requests"].clear())
            self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
            self.assertIsNone(self.assertOutput("stop", outcome="uncertain")["sent"])
            self.w.update_state(lambda d: d["requests"].clear())
            self.snaps = [suspended_snap()]
            self.resume()
            self.assertIsNone(self.assertOutput("resume", outcome="uncertain")["sent"])


class AddLinkage(TwoB):
    """Finding 14: what an add links, a null included, as the database has it."""
    LINKED = ("logicalSessionId", "jobLinkage", "runCount", "linkageRead")

    def setUp(self):
        super().setUp()
        self.body = {"operationId": OP, "name": "pw-web-s01"}
        self.answers["add-agent"] = (0, {"op": "add-agent", "sent": True, "status": 202, "sentBody": self.body,
                                         "job": {"jobId": J1, "workerId": W1}})

    def linked(self):
        return {k: self.emitted[-1][k] for k in self.LINKED}

    def test_a_durable_add_records_its_session_for_the_window(self):
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.w.read_state()["windowSessions"], {self.holder: [S]})
        self.assertEqual(self.linked(), {
            "logicalSessionId": S, "linkageRead": True, "runCount": 1,
            "jobLinkage": [{"jobId": J1, "state": "running", "logicalSessionId": S}]})
        self.assertEqual(self.emitted[-1]["request"], {"operationId": self.arg(self.calls[0], "--operation-id"),
                                                       "body": self.body})  # the complete request (finding 16)

    def test_a_legacy_add_shows_the_null_linkage_and_records_nothing(self):
        self.db.links = {W1: None}
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.w.read_state()["windowSessions"], {})
        self.assertEqual(self.linked(), {
            "logicalSessionId": None, "linkageRead": True, "runCount": 0,
            "jobLinkage": [{"jobId": J1, "state": "running", "logicalSessionId": None}]})

    def test_an_add_whose_linkage_was_not_read_never_claims_a_null(self):
        unread = {"logicalSessionId": None, "jobLinkage": None, "runCount": None, "linkageRead": False}
        self.db.fail = {"worker_link": True}
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.linked(), unread)
        self.db.fail, self.db.links = {}, {}  # no worker row yet
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.linked(), unread)
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409, "error": {"code": "slot_busy"}})
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 1)  # no job at all
        self.assertEqual(self.linked(), unread)

    def test_a_job_that_is_not_running_yet_is_linked_too(self):
        self.answers["add-agent"] = (1, dict(self.answers["add-agent"][1]))
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 1)
        self.assertEqual((self.linked()["logicalSessionId"], self.w.read_state()["windowSessions"]),
                         (S, {self.holder: [S]}))


class ContainerStart(Round2Case):
    """A record is written `uncertain` before its container is prepared. What is known afterwards depends on one thing:
    whether docker was started. Both dispatching paths: send_request (suspend, stop, delete-session) and resume."""
    OPS = ("suspend", "stop", "delete-session", "resume")

    def dispatch(self, op, escapes=()):
        """The command's exit code: it always gives an answer, unless what it raises is expected to escape."""
        self.snaps = [running_snap() if op in ("suspend", "stop") else suspended_snap()]
        try:
            return self.resume() if op == "resume" else self.main(op, "ailab-k8s-4", W1 if op == "stop" else S, "--wait-s", "0")
        except escapes:
            raise
        except BaseException as e:  # noqa: BLE001
            self.fail(f"{op} gave no answer: {type(e).__name__} {e}")

    def rec(self, op):
        return self.attempts()[0] if op == "resume" else next(iter(self.w.read_state()["requests"].values()))

    def failing(self, e=None):
        def fail(*_a, **_k):
            raise e or self.w.ToolFailed("relay-e2e-window: it timed out after 60s")
        return fail

    def before_the_start(self):
        """Each step between the record and the container, made to fail (what comes before the record still works)."""
        w = self.w
        return {
            "OpenBao": lambda: setattr(w, "admin_creds", self.failing()),
            "Ctrl-C at OpenBao": lambda: setattr(w, "admin_creds", self.failing(KeyboardInterrupt())),
            "the database": lambda: self.during_credentials(lambda: self.db.fail.update(session=True)),
            "the Lease": lambda: self.during_credentials(lambda: setattr(self.lease, "current", self.failing())),
            "the deadline": lambda: (setattr(w, "call", self.real_call), self.during_credentials(
                lambda: w._DEADLINE.update(end=time.time() - 1))),
            "no docker": lambda: setattr(w, "call", self.real_call)}

    def test_a_failure_before_the_container_starts_proves_that_nothing_was_sent(self):
        for op in self.OPS:
            for name in self.before_the_start():
                self.setUp()
                self.before_the_start()[name]()
                with mock.patch.object(self.w.subprocess, "run", side_effect=FileNotFoundError(2, "docker")) as ran:
                    self.assertNotEqual(self.dispatch(op), 0, (op, name))
                self.assertEqual((ran.called, self.calls), (name == "no docker", []), (op, name))
                rec = self.rec(op)
                self.assertEqual([rec[k] for k in self.w.DISPATCH_FIELDS], ["reserved", 0, None, None], (op, name))
                self.assertOutput(op, sent=False, accepted=False, outcome="not-sent")
            # an earlier dispatch that may have landed is not undone by it
            self.setUp()
            answer = (1, {"op": op, "sent": None, "error": "timed out"})
            self.answers.update({"session-action": answer, "stop-agent": answer, "add-agent": answer})
            self.dispatch(op)
            self.sender_gone()
            first, self.w.admin_creds = self.rec(op), self.failing()
            self.assertNotEqual(self.dispatch(op), 0, op)
            self.assertEqual((self.rec(op), first["status"], len(self.calls)), (first, "uncertain", 1), op)

    def test_a_failure_once_docker_was_started_stays_uncertain(self):
        for op in self.OPS:
            for boom in (OSError("a broken pipe"), self.w.subprocess.TimeoutExpired("docker", 180), KeyboardInterrupt()):
                self.setUp()
                w, seen, creds = self.w, [], self.w.admin_creds
                w.call = self.real_call
                w.admin_creds = lambda: (seen.append(self.rec(op)["status"]), creds())[1]

                def ran(args, boom=boom, **_k):  # `docker run`, and then the `docker rm` of what it may have left
                    raise boom if args[1] == "run" else w.subprocess.TimeoutExpired("docker", 20)
                with mock.patch.object(w.subprocess, "run", ran):
                    if isinstance(boom, KeyboardInterrupt):
                        self.assertRaises(KeyboardInterrupt, self.dispatch, op, KeyboardInterrupt)
                    else:
                        self.assertNotEqual(self.dispatch(op), 0, op)
                        self.assertOutput(op, sent=None, accepted=None, outcome="uncertain")
                rec = self.rec(op)
                self.assertEqual((rec["status"], rec["sentCount"]), ("uncertain", 1), (op, boom))
                self.assertEqual(seen, ["uncertain"], op)  # on disk before any of it: a tool that dies there left that


class WholeSessionPins(TwoB):
    """Finding 10: a pin or unpin on a durable worker needs the WHOLE session in one snapshot right before the write."""
    MANUAL = {"id": "77777777-7777-4777-8777-777777777777", "archiveId": A2, "kind": "manual", "sessionId": None,
              "ours": True, "released": False, "expiresAt": None}

    def setUp(self):
        super().setUp()
        w = self.w
        w.archive_manual_pins = lambda a: []
        w.pin_rows = lambda p: [{"pinId": p, "archiveId": A2, "kind": "manual", "createdByAdmin": True, "released": False,
                                 "workerId": W1, "installationId": K4, "adminUsers": 1}]
        self.answers["pin"] = (0, {"op": "pin", "sent": True, "status": 200, "pin": {"id": self.MANUAL["id"],
                                                                                   "kind": "manual"}})
        self.answers["unpin"] = (0, {"op": "unpin", "sent": True, "status": 200, "released": True})
        self.ours = suspended_snap()
        self.ours["pins"].append(dict(self.MANUAL))
        self.snaps = [self.ours]

    def both(self):
        return self.main("pin", W1, A2), self.main("unpin", W1, A2, self.MANUAL["id"])

    def test_a_wholly_owned_session_is_pinned_and_unpinned(self):
        self.assertEqual(self.both(), (0, 0))
        self.assertEqual([c[0] for c in self.calls], ["pin", "unpin"])

    def test_the_snapshot_is_the_last_read_before_the_write_finding_23(self):
        """The credentials (OpenBao, seconds) first, then the one snapshot, then the Lease, then the container."""
        order = []
        self.db.on_read = lambda name, p: order.append(name)
        creds, call, current = self.w.admin_creds, self.w.call, self.lease.current
        self.w.admin_creds = lambda: (order.append("creds"), creds())[1]
        self.w.call = lambda *a, **k: (order.append("call"), call(*a, **k))[1]
        self.lease.current = lambda: (order.append("lease"), current())[1]
        self.both()
        self.assertEqual(order, ["lease", "creds", "worker_link", "session", "lease", "call"] * 2)

    def test_a_session_that_turns_mixed_while_the_credentials_are_read_is_not_written_to_finding_23(self):
        creds = self.w.admin_creds
        for links, then in (({W1: S}, lambda: setattr(self, "snaps", [mixed(self.ours)])),
                            ({W1: None}, lambda: setattr(self.w, "worker_rows", lambda worker, **_k: [
                                owned(worker, otherStartJobs=True)]))):  # a legacy worker, by its own rules
            for argv in (("pin", W1, A2), ("unpin", W1, A2, self.MANUAL["id"])):
                self.db.links, self.snaps = links, [self.ours]
                self.w.worker_rows = lambda worker, **_k: [owned(worker)]
                self.w.admin_creds = lambda then=then: (then(), creds())[1]
                self.assertEqual(self.main(*argv), 2, (links, argv[0]))
                self.assertIs(self.emitted[-1]["sent"], False)
        self.assertEqual(self.calls, [])

    def test_anything_less_than_the_whole_session_sends_nothing(self):
        other = {"id": W2, "predecessor": W1, "removed": False, "environmentId": CAR2, "createdByAdmin": False,
                 "otherStartJobs": True}
        for name, snap in {
            "another account's start job": mixed(self.ours),
            "a successor another account started": dict(self.ours, workers=self.ours["workers"] + [other]),
            "two admin rows": dict(self.ours, adminUsers=2),
            "the worker is not in the session": dict(self.ours, workers=[dict(other, createdByAdmin=True,
                                                                              otherStartJobs=False)]),
            "the archive is not the session's": dict(self.ours, archives=[]),
            "the archive is another worker's": dict(self.ours, archives=[{"id": A2, "workerId": W2,
                                                                          "environmentId": CAR}]),
            "no such session": None,
        }.items():
            self.snaps = [snap]
            self.assertEqual(self.both(), (2, 2), name)
        self.db.fail = {"session": True}
        self.assertEqual(self.both(), (2, 2))
        self.db.fail = {"worker_link": True}
        self.assertEqual(self.both(), (2, 2))
        self.assertEqual(self.calls, [])

    def test_an_unpin_needs_the_pins_own_binding_in_that_snapshot(self):
        for name, pin in {"gone": None, "released": dict(self.MANUAL, released=True), "unknown": dict(self.MANUAL, released=None),
                          "another account's": dict(self.MANUAL, ours=False), "a session pin": dict(self.MANUAL, kind="session"),
                          "another archive": dict(self.MANUAL, archiveId=W2)}.items():
            self.snaps = [dict(self.ours, pins=[p for p in (pin,) if p])]
            self.assertEqual(self.main("unpin", W1, A2, self.MANUAL["id"]), 2, name)
        self.assertEqual(self.calls, [])

    def test_a_legacy_worker_is_decided_as_before(self):
        self.db.links = {W1: None}
        self.assertEqual(self.both(), (0, 0))
        self.assertNotIn("session", self.db.reads)


class RestorePreviewFinal(TwoB):
    def setUp(self):
        super().setUp()
        view = self.t.preview_view(hub_preview(), K4, W1, A2, "native")
        self.answers["restore-preview"] = (0, {"op": "restore-preview", "status": 200, "preview": view})

    def test_a_preview_of_the_suspended_final_is_recorded_as_the_sessions(self):
        self.snaps = [suspended_snap()]
        path = os.path.join(self.state, "pv.json")
        self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 0)
        sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        self.assertEqual(self.w.read_state()["sessionFinals"], {REF: {"archiveId": A2, "sourceWorkerId": W1,
                                                                      "previewSha256": sha}})

    def test_a_running_session_or_another_archive_records_nothing(self):
        running = resumed_snap(OP2)  # resumed: A2 is still its final archive, and only its state is in the way
        self.assertEqual(running["session"]["finalArchiveId"], A2)
        self.assertIsNone(self.w.suspended_why_not(later_final(), W1))  # only the archive is not the one asked for
        for snap in (running_snap(), running, later_final(), mixed(suspended_snap())):  # the last: not ours
            self.snaps = [snap]
            path = os.path.join(self.state, f"pv-{self.reads}.json")
            self.assertEqual(self.main("restore-preview", W1, "--archive", A2, "--out", path), 0)
        self.assertEqual(self.w.read_state()["sessionFinals"], {})


class State(Quiet):
    def setUp(self):
        super().setUp()
        self.w = load("relay_e2e_window_2b_state", ROOT / "scripts" / "relay-e2e-window.py")
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.w.STATE_DIR = Path(self.dir)
        Path(self.dir, "workstation-id").write_text(WS_A + "\n")

    def test_a_version_1_file_still_reads_and_is_upgraded_in_memory(self):
        Path(self.dir, self.w.STATE_FILE).write_text(json.dumps({"pendingCaptures": {W1: A2}, "previews": {}}))
        s = self.w.read_state()
        self.assertEqual((s["version"], s["pendingCaptures"], s["requests"]), (2, {W1: A2}, {}))

    KEY = f"suspend/{REF}/{W1}/1"

    def full_state(self):
        """One valid record of every kind."""
        a = {"n": 1, "operationId": OP1, "name": "pw-web-s01-a1", "previewSha256": "1" * 64, "sourceWorkerId": W1,
             "archiveId": A2, "holder": HOLDER, "status": "accepted", "jobId": J2, "workerId": W2,
             "firstResponse": {"status": 202, "jobId": J2}, "until": 1797431744, "dispatchedAt": 1797431000.5,
             "predecessorWorkerId": W1, "sentCount": 1,
             "superseded": False, "body": {
                 "operationId": OP1, "name": "pw-web-s01-a1", "channelId": TENANT, "slot": SLOT, "sessionId": S,
                 "captureIntervalSeconds": 900, "restoreFrom": {"workerId": W1, "archiveId": A2, "sha256": "2" * 64,
                                                                "acceptedOmissions": "3" * 64, "mode": "native"}}}
        r = {"kind": "suspend", "operationId": OP2, "body": {"operationId": OP2}, "holder": HOLDER, "createdAt": 1.5,
             "sentCount": 1, "status": "refused", "firstResponse": {"status": 409, "code": "session_state_conflict"},
             "settledAt": 2.5, "until": 3, "dispatchedAt": 2.0, "superseded": False}
        return {"version": 2, "pendingCaptures": {W1: A2}, "previews": {f"{K4}/{W1}/{A2}": ["1" * 64]},
                "requests": {self.KEY: r}, "resumes": {REF: {"attempts": [a]}},
                "sessionFinals": {REF: {"archiveId": A2, "sourceWorkerId": W1, "previewSha256": "1" * 64}},
                "windowSessions": {HOLDER: [S]}}

    def rejected(self, state, why):
        Path(self.dir, self.w.STATE_FILE).write_text(json.dumps(state))
        with self.assertRaises(SystemExit, msg=why) as cm:
            self.w.read_state()
        self.assertFalse([p for p in SECRET.split("_") if p in str(cm.exception)], why)

    def test_a_malformed_v2_file_fails_closed(self):
        good = self.w._empty_state()
        for bad in (dict(good, version=3), dict(good, requests={"k": {"kind": "evil"}}),
                    dict(good, resumes={REF: {"attempts": [{"n": 2}]}}), dict(good, sessionFinals={REF: {}}),
                    dict(good, extra=1), dict(good, windowSessions={"h": ["x"]}), [], None, "x",
                    {k: v for k, v in good.items() if k != "requests"}):
            self.rejected(bad, bad)

    def test_the_schemas_are_exact_down_to_every_value_finding_12(self):
        """A key added, dropped or changed anywhere, or a value of the wrong shape, fails the whole file closed."""
        good = self.full_state()
        Path(self.dir, self.w.STATE_FILE).write_text(json.dumps(good))
        self.assertEqual(self.w.read_state(), good)

        def nodes(v, at=()):
            yield at, v
            if isinstance(v, (dict, list)):
                for k, x in (v.items() if isinstance(v, dict) else enumerate(v)):
                    yield from nodes(x, (*at, k))
        for at, v in nodes(good):
            if at and isinstance(v, (dict, list)):
                for wrong in (None, SECRET, [] if isinstance(v, dict) else {}):
                    self.rejected(mutated(good, at, wrong), (at, wrong))
            if len(at) == 1 and isinstance(v, dict):  # a map: the same value under a key that is no id of this tool's
                for k, x in v.items():
                    for key in (k + "\n", "x" + k):
                        self.rejected(mutated(good, at, {key: x}), (at, key))
            if isinstance(v, dict):
                self.rejected(mutated({"s": good}, ("s", *at, "extra"), SECRET)["s"], (at, "a key more"))
                for k in v:
                    if at in ((), ("requests", self.KEY), ("resumes", REF), ("sessionFinals", REF)) or "attempts" in at:
                        less = copy.deepcopy({"s": good})
                        cur = less["s"]
                        for p in at:
                            cur = cur[p]
                        del cur[k]
                        self.rejected(less["s"], (at, k, "a key less"))
            elif at:
                for wrong in (SECRET, {}, [SECRET], True if not isinstance(v, bool) else "yes"):
                    self.rejected(mutated(good, at, wrong), (at, wrong))
                for wrong in (-1, float("inf")) if isinstance(v, (int, float)) and not isinstance(v, bool) else ():
                    self.rejected(mutated(good, at, wrong), (at, wrong))
                if isinstance(v, str):  # a value with something after it, and one `$` alone would let through
                    self.rejected(mutated(good, at, v + "\n"), (at, "newline"))

    def test_the_values_that_must_agree_do_finding_12(self):
        """Each value below is well formed; it is the wrong one."""
        good, a, r = self.full_state(), ("resumes", REF, "attempts", 0), ("requests", self.KEY)
        for at, wrong in ((r + ("body", "operationId"), OP1), (r + ("kind",), "delete"), (r + ("kind",), "stop"),
                          (a + ("n",), 2), (a + ("name",), "pw-web-s01-a2"), (a + ("name",), "pw-web-s01"),
                          (a + ("body", "name"), "pw-web-s02-a1"), (a + ("body", "operationId"), OP2),
                          (a + ("body", "sessionId"), S2), (a + ("body", "restoreFrom", "workerId"), W2),
                          (a + ("body", "restoreFrom", "archiveId"), W2),
                          (a + ("body", "restoreFrom", "mode"), "files-only"), (a + ("body", "captureIntervalSeconds"), 5),
                          (a + ("body", "slot"), "relay-cc741145-s00"), (a + ("status",), "settled"),
                          (r + ("status",), "ready"), (r + ("firstResponse",), {"status": 409}),
                          (r + ("firstResponse",), {"status": 409, "code": "NOT_A_CODE"}),
                          (r + ("firstResponse",), {"status": 503, "code": "session_state_conflict"}),
                          (r + ("firstResponse",), {"status": 99, "code": "session_state_conflict"}),
                          (r + ("firstResponse",), {"accepted": False, "status": 200}), (r + ("dispatchedAt",), None),
                          (r + ("until",), None), (a + ("dispatchedAt",), None), (("version",), 1)):
            self.rejected(mutated(good, at, wrong), (at, wrong))
        # and wrong in both of the places that must agree: the value itself is checked, not only that they do
        source = a + ("body", "restoreFrom")
        for one, other, wrong in ((a + ("name",), a + ("body", "name"), "pw-web-s01-a2"),
                                  (a + ("name",), a + ("body", "name"), "other-a1"),
                                  (a + ("operationId",), a + ("body", "operationId"), "x"),
                                  (a + ("sourceWorkerId",), source + ("workerId",), "x"),
                                  (a + ("archiveId",), source + ("archiveId",), "x"),
                                  (r + ("operationId",), r + ("body", "operationId"), "x")):
            self.rejected(mutated(mutated(good, one, wrong), other, wrong), (one, wrong, "in both"))
        self.rejected(mutated(good, ("resumes", REF, "attempts"), []), "no attempt at all")
        for key in (f"suspend/{REF}/1", f"suspend/{REF}/{W1}/0", f"suspend/{REF}/{W1}/01", f"delete/{REF}/{W1}/1", f"suspend/{REF}/x/1",
                    f"suspend/{REF}/{W1}/1\n", SECRET):
            self.rejected(dict(good, requests={key: good["requests"][self.KEY]}), key)

    def test_a_status_has_the_dispatch_and_the_answer_it_is_written_with(self):
        """No path of the tool writes the first list: a record that claims an outcome without the dispatch or the answer it
        would rest on. The second is what the tool does write, never-sent records included."""
        good, unsent = self.full_state(), {"until": None, "dispatchedAt": None, "sentCount": 0}
        yes, code = {"accepted": True, "status": 200}, {"status": 409, "code": "session_state_conflict"}
        journal, job = {"accepted": True, "via": "journal"}, {"accepted": True, "via": "job"}

        def state(at, fields):
            s = copy.deepcopy(good)
            cur = s
            for k in at:
                cur = cur[k]
            cur.update(fields)
            return s
        request, attempt = ("requests", self.KEY), ("resumes", REF, "attempts", 0)
        bad = [(at, {"status": status, "firstResponse": first, **more})
               for at, ended in ((request, "settled"), (attempt, "ready")) for status, first, more in (
                   (ended, yes, {"dispatchedAt": None}), ("accepted", yes, {"dispatchedAt": None}),
                   (ended, yes, unsent), ("accepted", yes, unsent), ("refused", code, unsent),
                   (ended, yes, {**unsent, "sentCount": 1}), (ended, yes, {"sentCount": 0}),
                   (ended, None, {}), (ended, None, unsent), ("accepted", None, {}), ("accepted", None, unsent),
                   ("refused", None, {}), ("refused", yes, {}), ("refused", journal, {}), ("refused", None, unsent),
                   ("uncertain", None, unsent), ("lost", None, unsent), ("reserved", None, {}), ("reserved", yes, unsent),
                   ("reserved", journal, unsent),
                   # an answer, or the database's proof, is the opposite of lost (a new id) and of uncertain (no answer)
                   *((status, first, {}) for status in ("lost", "uncertain") for first in (yes, journal, job, code)),
                   ("lost", journal, unsent), ("lost", {"unsent": True}, {}))]
        # what only an attempt has: the `unsent` of a replaced one, and an earlier answer under a start job that reopened it
        bad += [(request, {"status": "lost", "firstResponse": {"unsent": True}, **unsent}), *(
            (request, {"status": status, "firstResponse": first, **more}) for status in ("accepted", "settled")
            for first, more in ((code, {}), ({"unsent": True}, unsent)))]
        for at, fields in [*bad, (attempt, {"status": "failed", "firstResponse": None})]:
            self.rejected(state(at, fields), (at, fields))
        a_delete = dict(good, requests={f"delete/{REF}/1": dict(good["requests"][self.KEY], kind="delete")})
        self.rejected(mutated(a_delete, ("requests", f"delete/{REF}/1", "status"), "settled"), "a refused Delete, settled")
        kept = [state(at, fields) for at, fields in (
                (request, {"status": "reserved", "firstResponse": None, **unsent}), (request, {"status": "refused"}),
                *((at, {"status": x, "firstResponse": None}) for at in (request, attempt) for x in ("uncertain", "lost")),
                *((request, {"status": x, "firstResponse": yes}) for x in ("accepted", "settled")),
                # never sent by this file's account, but the journal, or a start job, has the id: that is the proof
                (request, {"status": "accepted", "firstResponse": journal, **unsent}),
                (request, {"status": "settled", "firstResponse": journal, **unsent}),
                (attempt, {"status": "accepted", "firstResponse": job, **unsent}), (attempt, {"status": "ready"}),
                (attempt, {"status": "failed"}), (attempt, {"status": "reserved", "firstResponse": None, **unsent}),
                (attempt, {"status": "lost", "firstResponse": {"unsent": True}, **unsent}),
                (attempt, {"status": "accepted", "firstResponse": {"unsent": True}, **unsent}),
                (attempt, {"status": "accepted", "firstResponse": {"status": 409, "code": "worker_limit"}}))]
        # and a Delete whose session someone else purged: settled, with no answer, sent or not
        kept += [mutated(a_delete, ("requests",), {k: dict(r, status="settled", firstResponse=None, **more) for k, r in
                                                  a_delete["requests"].items()}) for more in ({}, unsent)]
        for want in kept:
            Path(self.dir, self.w.STATE_FILE).write_text(json.dumps(want))
            try:
                self.assertEqual(self.w.read_state(), want)
            except SystemExit:
                self.fail(f"refused: {want['requests']} {want['resumes']}")

    def test_a_record_that_does_not_validate_is_never_written(self):
        w = self.w
        w.request_reserve(self.KEY, "suspend", OP1, HOLDER)
        before = Path(self.dir, w.STATE_FILE).read_bytes()
        for fields in ({"firstResponse": {"status": 409, "code": SECRET}}, {"status": "nonsense"}, {"until": "x"},
                       {"status": "uncertain"}):  # uncertain without the times its sender is judged by
            with self.assertRaises(SystemExit):
                w.request_update(self.KEY, **fields)
            self.assertEqual(Path(self.dir, w.STATE_FILE).read_bytes(), before)

    def test_a_record_round_trips_and_a_settled_record_is_pruned(self):
        w = self.w

        def settled(k, kind):
            w.request_reserve(k, kind, OP1, HOLDER)
            w.request_update(k, status="uncertain", sentCount=1, until=3, dispatchedAt=2)
            w.request_update(k, status="accepted", firstResponse={"accepted": True, "status": 200})
            w.request_update(k, status="settled")
        # the two oldest: an open Delete, and a settled record of another kind
        w.request_reserve(f"delete/{REF}/1", "delete", OP1, HOLDER)
        self.assertEqual(w.read_state()["requests"][f"delete/{REF}/1"]["status"], "reserved")
        settled(f"suspend/{REF}/{W1}/1", "suspend")
        last = w.SETTLED_KEPT + 4
        for i in range(2, last + 1):
            settled(f"delete/{REF}/{i}", "delete")
        # the newest SETTLED_KEPT of the kind stay; an open record, and another kind's, are not counted among them
        self.assertEqual(set(w.read_state()["requests"]), {f"delete/{REF}/1", f"suspend/{REF}/{W1}/1"} | {
            f"delete/{REF}/{i}" for i in range(last - w.SETTLED_KEPT + 1, last + 1)})

    def test_a_key_is_never_replaced(self):
        self.w.request_reserve(f"delete/{REF}/1", "delete", OP1, HOLDER)
        with self.assertRaises(SystemExit):
            self.w.request_reserve(f"delete/{REF}/1", "delete", OP2, HOLDER)
        self.assertEqual(self.w.read_state()["requests"][f"delete/{REF}/1"]["operationId"], OP1)

    def test_a_name_is_printed_only_when_this_tool_made_it_finding_12(self):
        """The 2a cleanup and status paths too: undone_agents is what open, close and status print."""
        w = self.w
        for name in ("pw-validate-1", "pw-web-s01", "pw-web-s04", "pw-web-s02-a7", "pw-web-s02-a12"):
            self.assertEqual(w.safe_name(name), name)
            self.assertRegex(name, w.call_tools().OWN_NAME_RE)
        for name in (SECRET, "pw-web-s05", "pw-web-s01 ", "pw-web-s01\n", "pw-web-s01-a0", "pw-validate-12", "", None, 7):
            shown = w.safe_name(name)
            self.assertRegex(shown, r"\Asha256:[0-9a-f]{12}\Z")
        rows = [{"workerId": W1, "name": SECRET, "jobId": J1, "installationId": K4, "removed": False,
                 "logicalSessionId": None}, {"workerId": W2, "name": "pw-web-s02", "jobId": J2, "installationId": K4,
                                             "removed": True, "logicalSessionId": S}]
        w.psql = lambda sql, **p: json.dumps(rows)
        self.assertEqual([r["name"] for r in w.undone_agents()], [w.safe_name(SECRET), "pw-web-s02"])

    def test_a_listing_that_did_not_work_is_never_an_empty_one(self):
        """An empty or malformed answer of the lists close and open rely on is an error (an exec can exit 0 with no
        output): "no agent", "no pin", "no edited slot" must be the database's own '[]'."""
        w = self.w
        for fn in (w.undone_agents, w.admin_edited_slots, w.admin_manual_pins):
            for out in ("", "null", "{}", "[1]", "not json", '["x"]'):
                w.psql = lambda sql, out=out, **p: out
                with self.assertRaises(SystemExit, msg=(fn.__name__, out)):
                    fn()
            w.psql = lambda sql, **p: "[]"
            self.assertEqual(fn(), [])
        db = FakeDB(w)
        for name, read in (("own_pins", lambda: w.own_manual_pins(K4)), ("jobs_by_operation", lambda: w.jobs_by_operation(
                K4, OP1)), ("candidates", lambda: w.candidates_full(K4))):
            for answer in (None, {}, "x", [1], {"rows": None, "orphans": []}, {"rows": [{}], "orphans": []},
                           {"rows": [], "orphans": None}):
                if name == "candidates" or answer is not None:
                    setattr(db, "q_" + name, lambda p, answer=answer: answer)
                    with self.assertRaises(SystemExit, msg=(name, answer)):
                        read()
        # an enumeration is refused for one value of one row: every count decides whose the session is
        row = db.row(suspended_snap())
        db.q_candidates = lambda p: {"rows": rows, "orphans": []}
        rows = [row]
        self.assertEqual(w.candidates_full(K4)["rows"], rows)
        counts = ("myJobs", "foreignJobs", "actorJobs", "workers", "adminWorkers", "foreignWorkers", "adminUsers")
        for bad in [*(dict(row, **{k: v}) for k in counts for v in (None, -1, "1", True)),
                    *({x: v for x, v in row.items() if x != k} for k in (*counts, "sessionId", "purge")),
                    dict(row, sessionId="x"), dict(row, purge=None), 1]:
            rows = [row, bad]
            with self.assertRaises(SystemExit, msg=bad):
                w.candidates_full(K4)


class ClockLease(FakeLease):
    """The Lease under the test's clock; every ownership check is an event, and it can be lost after N of them."""

    def __init__(self, case, holder, exp):
        super().__init__(holder, exp)
        self.case = case

    def mine(self, me):
        try:
            self.case.act("mine", cost=0.2)
        except SystemExit:  # as the real one: a read that fails (here, one after the deadline) is "not mine"
            return False
        self.checks += 1
        if self.lose_after is not None and self.checks > self.lose_after:
            self.case.events.append(("lease-lost",))
            return False
        return self.holder == me and self.case.now < self.exp


class TwoBClose(Quiet):
    """close against the scripted database (its own enumeration), a scripted container, a Lease and a virtual clock.
    Every fake spends its time through the tool's own capped(), as every real subprocess does: one that starts after the
    active deadline raises, and one that would outlive it ends there."""

    def setUp(self):
        super().setUp()
        w = self.w = load("relay_e2e_window_2b_close", ROOT / "scripts" / "relay-e2e-window.py")
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        Path(self.state, "workstation-id").write_text(WS_A + "\n")
        w.STATE_DIR = Path(self.state)
        self.now = float(int(time.time()))
        w.time = types.SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=self.sleep,
                                       strftime=time.strftime, strptime=time.strptime, gmtime=time.gmtime)
        self.events, self.calls, self.said, self.spent = [], [], [], []
        self.lease = None
        self.new_lease()
        w.lease_tools = lambda: (None, None)
        w.Lease = lambda *_: self.lease
        self.undone, self.role, self.edited, self.held_pins = [], "admin", [], []
        self.real_undone = w.undone_agents
        w.undone_agents = lambda: (self.act("undone"), copy.deepcopy(self.undone.pop(0) if len(self.undone) > 1 else
                                                                     self.undone[0] if self.undone else []))[1]
        w.revoke = lambda s: (self.act("revoke-admin" if s == w.ADMIN_SUBJECT else "revoke-tester"), w.REVOKED)[1]
        w.role_of = lambda s: (self.act("role"), self.role)[1]

        def grant(s, n, r):
            self.act("grant")
            self.role = r
        w.grant = grant
        w.admin_creds = lambda: (self.act("creds"), {"username": "a", "password": "x"})[1]
        w.call = self.call
        w.say = self.said.append
        w.end_sso = lambda uid: self.act("sso")
        w.emit = lambda obj: setattr(self, "report", obj)
        w.admin_edited_slots = lambda: (self.act("edited"), self.edited)[1]
        w.admin_manual_pins = lambda: (self.act("pins"), self.held_pins)[1]
        w.call_containers = lambda: []
        self.db = FakeDB(w)
        self.db.on_read = lambda name, p: self.act("db-" + name)
        self.db.links = {W1: S, W2: S}
        w.worker_rows = lambda worker, **_k: (self.act("worker-row"), [owned(worker)])[1]
        w.archive_rows = lambda a: (self.act("archive-row"), [{"workerId": W1, "installationId": K4}])[1]
        w.pin_rows = lambda pin: (self.act("pin-row"), [
            dict({k: x[k] for k in ("pinId", "archiveId", "workerId", "installationId")}, kind="manual", createdByAdmin=True,
                 released=False, adminUsers=1) for x in self.db.pins if x["pinId"] == pin])[1]
        self.snaps = [suspended_snap()]
        self.answers, self.costs = {}, {}

    snaps, reads = TwoB.snaps, TwoB.reads

    def new_lease(self):
        """An open window's Lease with time to spare: the next close takes it over."""
        self.lease = ClockLease(self, bound_holder(self.now + 2000), self.now + 1000)

    def sleep(self, s):
        self.assertGreaterEqual(s, 0)
        self.spent.append(("sleep", self.w._DEADLINE["end"], self.now, s))
        self.now += s

    def act(self, name, cost=1.0):
        """One bounded subprocess: logged, then as long as the real capped() lets it take (raises after the deadline)."""
        took = self.w.capped(cost)
        self.spent.append((name, self.w._DEADLINE["end"], self.now, took))
        self.events.append((name,))
        self.now += took

    def call(self, _u, _p, *op, timeout=600, **_k):
        self.act("call:" + op[0], min(timeout, self.costs.get(op[0], 5.0)))
        self.calls.append(op)
        a = self.answers.get(op[0], (0, {"op": op[0], "sent": True, "status": 200, "accepted": True}))
        return a(op) if callable(a) else a

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]

    def order(self):
        return [e[0] for e in self.events]

    def close(self, **kw):
        rc = self.w.close_window(**kw)
        self.assertEqual(self.lease.released, [self.lease.taken[0]])
        return rc

    AGENT = {"workerId": W2, "name": "pw-validate-1", "installationId": K4, "removed": False, "logicalSessionId": None}
    WIDE = {"op": "slot-state", "perSlot": True, "slots": [{"slot": SLOT, "mode": "web", "hosts": ["x"], "search": True}]}
    OWN_PIN = {"pinId": PIN, "archiveId": A2, "workerId": W1, "installationId": K4, "sessionId": S, "owned": True}

    def everything(self):
        """A window that left one of each: a session, a legacy agent, a widened slot and a manual pin."""
        self.undone = [[dict(self.AGENT)], [dict(self.AGENT)], []]
        self.edited = [{"installationId": K4, "slot": SLOT, "stillTheAdmins": True}]
        self.answers["slot-state"] = (0, copy.deepcopy(self.WIDE))
        self.db.pins = [dict(self.OWN_PIN)]
        self.role = ""
        self.snaps = [suspended_snap()] + sending(  # one more for the pin's own recheck
            suspended_snap(), mutated(suspended_snap(), ("session", "state"), "deleting"), purged_snap())

    WRITES = ("grant", "revoke-tester", "revoke-admin", "sso", "call:session-action", "call:revoke-agent",
              "call:slot-access", "call:unpin")

    def test_close_warns_and_exits_one_over_unrestored_settings_but_still_revokes(self):
        self.snaps = [purged_snap()]
        saved = {"installationId": K4, "original": {"graceSeconds": 604800, "suspendedCap": None},
                 "defaults": True, "last": {"graceSeconds": 120, "suspendedCap": None}, "dirty": True}
        self.w.pr2_update(lambda d: d["settings"].__setitem__(HOLDER, saved))
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["sessionSettingsLeft"], [dict(window=HOLDER, **saved)])
        self.assertEqual((self.report["admin"], self.report["tester"]), (self.w.REVOKED, self.w.REVOKED))
        self.assertTrue(self.w.pr2_state()["settings"][HOLDER]["dirty"])

    def test_close_deletes_work_unexpectedly_accepted_by_either_probe(self):
        for op in ("resume-probe", "add-capacity-probe"):
            self.setUp()
            view = self.w.call_tools().preview_view(hub_preview(), K4, W1, A2, "native")
            path = Path(self.state, "probe-preview.json")
            path.write_text(json.dumps(view))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.w.record_preview(self.w.preview_key(K4, W1, A2), digest)
            self.w.record_final(REF, A2, W1, digest)
            def accepted(args):
                r = next(iter(self.w.pr2_state()["requests"].values()))
                self.snaps = [resumed_snap(r["operationId"])]
                return 0, {"sent": True, "status": 202, "sentBody": r["body"], "job": {"jobId": J2, "workerId": W2}}
            self.answers["add-agent"] = accepted
            extra = (S, "--restore-from", W1, "--preview", str(path), "--expect-code", "session_state_conflict") \
                if op == "resume-probe" else ()
            self.assertEqual(self.w.main(["w", op, "ailab-k8s-4", *extra, "--slot", "1", "--capture-interval-s", "900"]), 1)
            def deleted(args):
                self.snaps = [purged_snap()]
                return 0, {"sent": True, "status": 200, "accepted": True}
            self.answers["session-action"] = deleted
            self.assertEqual(self.close(), 0)
            self.assertEqual(len(self.calls_of("session-action")), 1)
            self.assertEqual(self.report["sessionsAfterRevoke"], {"owned": [], "problems": []})

    def test_one_absolute_deadline_caps_everything_close_runs_or_sleeps_finding_1(self):
        self.everything()
        self.assertEqual(self.close(release_pins=True), 0)
        end = self.lease.taken[1]
        done = {name for name, *_ in self.spent}
        for name in self.WRITES + ("mine", "role", "creds", "undone", "edited", "pins", "sleep", "call:slot-state",
                                   "db-candidates", "db-session", "db-own_pins"):
            self.assertIn(name, done)  # the case covers every kind of thing a close does
        revoked = next(at for name, _, at, _ in self.spent if name == "revoke-admin")
        self.assertEqual({name for name, _, at, _ in self.spent if at > revoked}, {"mine", "sso", "db-candidates"})
        for name, limit, at, took in self.spent:
            self.assertIsNotNone(limit, name)
            if name in ("revoke-tester", "revoke-admin", "sso") or name == "db-candidates" and at > revoked:
                self.assertEqual(limit, end, name)
            elif name != "mine":  # the work keeps the last CLOSE_FINAL_S for the revokes
                self.assertEqual(limit, end - self.w.CLOSE_FINAL_S, name)
            self.assertLessEqual(limit, end, name)
            self.assertLessEqual(at + took, limit, name)

    def test_the_lease_is_checked_immediately_before_every_grant_and_write_finding_1(self):
        self.everything()
        self.close(release_pins=True)
        order = self.order()
        for name in self.WRITES:
            self.assertIn(name, order)
        for i, name in enumerate(order):
            if name in self.WRITES:
                self.assertEqual(order[i - 1], "mine", f"{name} at {i}: {order[max(0, i - 3):i + 1]}")

    def test_a_lease_lost_at_any_point_stops_every_later_grant_and_write_finding_1(self):
        self.everything()
        self.close(release_pins=True)
        total = self.lease.checks
        self.assertGreater(total, 20)
        for after in range(1, total):
            self.setUp()
            self.everything()
            self.lease.lose_after = after
            rc = self.w.close_window(release_pins=True)
            order = self.order()
            lost = order.index("lease-lost")
            self.assertEqual([e for e in order[lost:] if e in self.WRITES], [], f"lost after {after} checks")
            self.assertNotEqual(rc, 0, after)

    def test_the_session_deletes_go_out_before_any_legacy_cleanup_finding_1(self):
        self.everything()
        self.db.sessions[S2] = sending(as_session(suspended_snap(), S2, SLOT2), as_session(purged_snap(), S2, SLOT2))
        self.assertEqual(self.close(), 0)
        order = self.order()
        deletes = [i for i, e in enumerate(order) if e == "call:session-action"]
        self.assertEqual(len(deletes), 2)
        self.assertLess(max(deletes), min(order.index(e) for e in ("undone", "call:revoke-agent", "edited")))

    def test_a_container_that_hangs_ends_at_the_deadline_and_the_roles_still_go_finding_1(self):
        """Deadline expiry: no container ever returns. A Delete is given SEND_TIMEOUT_S, the legacy revoke what is left;
        nothing else is started, nothing is called done, and the time kept for it revokes the admin before the Lease
        ends."""
        self.everything()
        self.db.sessions[S2] = [as_session(suspended_snap(), S2, SLOT2)]
        self.costs.update({"session-action": 10 ** 6, "revoke-agent": 10 ** 6})
        self.answers["session-action"] = (1, {"op": "session-action", "error": "timed out"})
        self.assertEqual(self.close(), 1)
        self.assertEqual([c[0] for c in self.calls], ["session-action", "session-action", "revoke-agent"])
        took = [t for name, _, _, t in self.spent if name == "call:session-action"]
        self.assertEqual(took, [self.w.SEND_TIMEOUT_S] * 2)
        end = self.lease.taken[1]
        revoked = [at + took for name, _, at, took in self.spent if name == "revoke-admin"]
        self.assertEqual(len(revoked), 1, "the admin's role was never revoked")
        self.assertLessEqual(end - self.w.CLOSE_FINAL_S, revoked[0])
        self.assertLess(revoked[0], end)
        self.assertEqual(self.report["admin"], self.w.REVOKED)
        self.assertEqual(set(self.report["sessions"]["notPurged"]), {S, S2})
        self.assertEqual([p["why"] for p in self.report["sessions"]["problems"]], ["not-rescanned"])
        self.assertIsNone(self.report["agentsAfter"])  # not read: never reported as none
        self.assertEqual(self.w.read_state()["requests"][f"delete/{REF}/1"]["status"], "uncertain")

    def test_no_write_starts_at_or_after_its_until_finding_1(self):
        w, end = self.w, self.now + 900
        sent = []
        closer = w.SessionCloser({K4: "ailab-k8s-4"}, lambda: True, end, lambda *a, recheck: sent.append(a) or (0, {}),
                                 HOLDER, lambda: sent.append("prepare"))
        self.now = float(int(end) - w.CLOSE_UNTIL_MARGIN_S)
        self.assertFalse(closer.ready())
        rc, out = closer.write(("session-action",), lambda: None)
        self.assertEqual((sent, rc, out.get("sent")), ([], 7, False))
        self.now -= 1
        self.assertTrue(closer.ready())
        closer.write(("session-action",), lambda: None)
        self.assertEqual(sent[1], ("session-action", "--until", str(int(end) - w.CLOSE_UNTIL_MARGIN_S)))

    def test_close_deletes_an_owned_session_and_waits_for_the_purge(self):
        """Mutation 1: without the session step the session would be left."""
        self.snaps = sending(suspended_snap(), mutated(suspended_snap(), ("session", "state"), "deleting"), purged_snap())
        self.assertEqual(self.close(), 0)
        deletes = self.calls_of("session-action")
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][deletes[0].index("--action") + 1], "delete")
        self.assertEqual(self.report["sessions"]["notPurged"], [])
        s = self.report["sessions"]["sessions"][0]
        self.assertEqual((s["sessionId"], s["purged"], set(s["delete"])), (S, True, REQUEST_RECORD))
        self.assertEqual(self.w.read_state()["requests"][f"delete/{REF}/1"]["status"], "settled")
        # the admin is revoked last, after the sessions
        order = self.order()
        self.assertLess(order.index("call:session-action"), order.index("revoke-admin"))

    def test_every_close_write_carries_until_inside_the_leases_end(self):
        """R2."""
        self.everything()
        self.assertEqual(self.close(release_pins=True), 0)
        me, end, _ = self.lease.taken
        for op in ("session-action", "revoke-agent", "slot-access", "unpin"):
            calls = self.calls_of(op)
            self.assertTrue(calls, op)
            for c in calls:
                self.assertEqual(int(c[c.index("--until") + 1]), int(end) - self.w.CLOSE_UNTIL_MARGIN_S, op)

    def test_a_late_admission_is_found_by_the_rescan_and_deleted_finding_2(self):
        """A start job that committed after the first scan: a session with a job and NO worker yet."""
        late = late_session()
        self.snaps = sending(suspended_snap(), purged_snap())

        def on_read(name, p):
            self.act("db-" + name)
            if name == "session" and self.calls and S2 not in self.db.sessions:  # after the first Delete went out
                gone = as_session(purged_snap(), S2, SLOT2)
                self.db.sessions[S2] = sending(late, gone)
        self.db.on_read = on_read
        self.assertEqual(self.close(), 0)
        self.assertEqual([c[2] for c in self.calls_of("session-action")], [S, S2])
        self.assertEqual({s["sessionId"]: s["purged"] for s in self.report["sessions"]["sessions"]}, {S: True, S2: True})
        self.assertEqual(self.report["sessions"]["owned"], 2)
        self.assertGreaterEqual(self.db.reads.count("candidates"), 2 * 3)  # two installations: scan, rescan, and again

    def test_success_needs_a_rescan_that_really_happened_finding_2(self):
        """Purged at the last poll, with no time left to enumerate again: that is not "nothing left"."""
        self.snaps = sending(suspended_snap(), purged_snap())
        self.w.SEND_TIMEOUT_S = 10 ** 6
        self.costs["session-action"] = self.w.CLEANUP_S - self.w.CLOSE_RESERVE_S - 12  # the first poll passes the poll's end
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [])
        self.assertEqual([p["why"] for p in self.report["sessions"]["problems"]], ["not-rescanned"])

    def test_an_add_that_commits_until_the_admins_revoke_is_found_after_it_finding_18(self):
        """The hub holds the membership row until an admin transaction commits, so the revoke waits for an interrupted
        Add: whatever it left is there once the revoke is confirmed, and only then is "nothing left" true."""
        for name, commit, owned_, problems in (
                ("an owned one", lambda: self.db.sessions.update({S2: [late_session()]}), [S2], []),
                ("a mixed one", lambda: self.db.sessions.update({S2: [mixed(late_session())]}), [], ["mixed"]),
                ("an unapproved one", lambda: self.db.sessions.update({S2: [unapproved(late_session())]}), [],
                 ["unapproved"]),
                ("not readable", lambda: self.db.fail.update(candidates=True), [], ["enumeration-failed"] * 2)):
            self.setUp()
            self.snaps = [purged_snap()]
            real = self.w.revoke
            self.w.revoke = lambda s, commit=commit, real=real: (commit() if s == self.w.ADMIN_SUBJECT else None, real(s))[1]
            self.assertEqual(self.close(), 1, name)
            found = self.report["sessionsAfterRevoke"]
            self.assertEqual([s["sessionId"] for s in found["owned"]], owned_, name)
            self.assertEqual([p["why"] for p in found["problems"]], problems, name)
            self.assertEqual(self.calls, [], name)  # nothing is written: the access is gone
        self.setUp()
        self.snaps = [purged_snap()]
        self.assertEqual(self.close(), 0)  # nothing late: an empty enumeration, and it ran after the revoke
        self.assertEqual(self.report["sessionsAfterRevoke"], {"owned": [], "problems": []})
        order = self.order()
        self.assertGreater(len(order) - 1 - order[::-1].index("db-candidates"), order.index("revoke-admin"))

    def test_the_steps_may_use_all_the_time_and_the_release_still_has_its_own(self):
        """The deadline passes exactly at the Lease's release: it runs, under its own limit, and the report is printed."""
        self.snaps, lease = [purged_snap()], self.lease
        self.db.on_read = lambda name, p: self.act(  # the last enumeration takes all that is left
            "db-" + name, 10 ** 6 if "revoke-admin" in self.order() else 1.0)

        def release(me):
            self.act("release")  # a kubectl, under the active deadline
            lease.released.append(me)
            return True
        lease.release = release
        self.assertEqual(self.close(), 1)
        name, limit, at, _ = self.spent[-1]
        end = lease.taken[1]
        self.assertEqual((name, at, limit), ("release", end, end + self.w.CLOSE_RELEASE_GRACE_S))
        self.assertEqual((self.report["leaseReleased"], self.report["admin"]), (True, self.w.REVOKED))
        self.assertEqual([p["why"] for p in self.report["sessionsAfterRevoke"]["problems"]], ["enumeration-failed"])

    def test_the_report_is_printed_whatever_happens(self):
        def failed(_me):
            raise self.w.ToolFailed("relay-e2e-window: kubectl timed out after 30s")
        for release in (failed, lambda _me: False):  # it failed; or the Lease was not this close's any more
            self.setUp()
            self.snaps, self.lease.release = [purged_snap()], release
            self.assertEqual(self.w.close_window(), 1)
            self.assertIs(self.report["leaseReleased"], False)
            self.assertEqual((self.report["admin"], self.report["sessions"]["notPurged"]), (self.w.REVOKED, []))
        # Ctrl-C between two steps: what is known so far, and that it is not all
        self.setUp()
        self.report, self.w.SessionCloser = {}, mock.Mock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.w.close_window()
        self.assertEqual([self.report.get(k) for k in ("aborted", "tester", "leaseReleased")],
                         ["KeyboardInterrupt", self.w.REVOKED, False])
        # the real Lease says so instead of hiding it
        w = load("relay_e2e_window_2b_lease", ROOT / "scripts" / "relay-e2e-window.py")
        with self.assertRaises(w.ToolFailed):
            w.Lease(mock.Mock(lease_release=mock.Mock(side_effect=w.ToolFailed("x"))), None).release("me")

    def test_a_close_write_that_failed_before_its_container_is_not_called_uncertain(self):
        """The credentials fail once, for the Delete: its record is `reserved` again, and the next close sends that id."""
        w, creds = self.w, self.w.admin_creds

        def fail():
            raise w.ToolFailed("relay-e2e-window: bao timed out after 120s")
        self.db.pins, w.admin_creds = [dict(self.OWN_PIN)], fail
        self.assertEqual(self.close(release_pins=True), 1)
        rec = w.read_state()["requests"][f"delete/{REF}/1"]
        self.assertEqual(([rec[k] for k in w.DISPATCH_FIELDS], self.calls), (["reserved", 0, None, None], []))
        self.assertEqual([p["why"] for p in self.report["sessions"]["pins"]["failed"]], ["pin-release-not-sent"])
        self.db.pins, w.admin_creds, self.snaps = [], creds, sending(suspended_snap(), purged_snap())
        self.new_lease()
        self.assertEqual(self.close(), 0)
        self.assertIn(rec["operationId"], self.calls_of("session-action")[0])

    def test_a_fence_is_dispatched_once_and_journalled(self):
        """No answer, or nothing sent: no poll of this close fences that worker again, and `status` names the record."""
        stuck = mutated(resumed_snap(OP2), ("session", "state"), "resuming")
        key = f"fence/{REF}/{W2}/1"
        for answer, cost, status in (((7, {"op": "revoke-agent", "sent": False, "error": "the Lease"}), 5.0, "reserved"),
                                     ((1, {"op": "revoke-agent", "sent": None, "error": "timed out"}), 10 ** 6, "uncertain")):
            self.setUp()
            self.snaps, self.answers["revoke-agent"], self.costs["revoke-agent"] = [stuck], answer, cost
            self.assertEqual(self.close(), 1)
            self.assertEqual(len(self.calls_of("revoke-agent")), 1, status)
            rec = self.w.read_state()["requests"][key]
            self.assertEqual((rec["kind"], rec["status"]), ("fence", status))
            (shown,) = self.report["sessions"]["sessions"]
            self.assertEqual((shown["fenced"], shown["fence"]["key"], set(shown["fence"])), (False, key, REQUEST_RECORD))
        w, psql = self.w, self.w.psql
        w.psql = lambda sql, *a, **p: "" if "pg_proc" in sql else psql(sql, *a, **p)
        w.run, w.counts = lambda *_a, **_k: b"{}", lambda s: {}
        self.assertEqual(w.status(), 0)
        self.assertEqual(self.report["uncertainRequests"], [key])
        # a later close, long after: the SAME record and id (the hub journals no revoke, so it is never called lost)
        self.now += 600
        self.new_lease()
        self.close()
        ids = [c[c.index("--operation-id") + 1] for c in self.calls_of("revoke-agent")]
        self.assertEqual((ids, list(w.read_state()["requests"])), ([rec["operationId"]] * 2, [key]))

    def test_without_a_confirmed_revoke_the_last_enumeration_claims_nothing(self):
        self.snaps = [purged_snap()]
        self.w.revoke = lambda s: "1 memberships, 0 sessions"
        self.assertEqual(self.close(), 3)
        self.assertNotIn("sessionsAfterRevoke", self.report)

    def test_a_pin_release_that_raised_is_not_called_a_failed_listing(self):
        def boom(_op):
            raise self.w.ToolFailed("relay-e2e-window: docker could not start")
        self.snaps, self.db.pins, self.answers["unpin"] = [purged_snap()], [dict(self.OWN_PIN)], boom
        self.assertEqual(self.close(release_pins=True), 1)
        self.assertEqual([p["why"] for p in self.report["sessions"]["pins"]["failed"]], ["pin-release-failed"])

    def test_a_delete_is_not_sent_again_beside_its_earlier_sender_finding_20(self):
        """The Delete of a killed command: this close sends nothing for it until that sender is gone, then the same id."""
        w, key, sent_at = self.w, f"delete/{REF}/1", self.now - 30
        w.request_reserve(key, "delete", OP1, HOLDER)
        w.request_update(key, status="uncertain", sentCount=1, until=self.now + 600, dispatchedAt=sent_at)

        def answer(op):
            self.snaps = [purged_snap()]
            return 0, {"op": "session-action", "sent": True, "status": 200, "accepted": True}
        self.answers["session-action"] = answer
        self.assertEqual(self.close(), 0)
        (started,) = [at for name, _, at, _ in self.spent if name == "call:session-action"]
        self.assertGreater(started, sent_at + w.SEND_TIMEOUT_S + w.HTTP_TIMEOUT_S)
        self.assertIn(OP1, self.calls_of("session-action")[0])

    def test_everything_is_read_again_after_the_credentials_finding_23(self):
        """Another administrator resumes the session, or moves the pin, while this host gets its role and credentials."""
        changes = {"call:session-action": lambda: setattr(self, "snaps", [mixed(resumed_snap(OP2))]),
                   "call:unpin": lambda: self.db.pins.__setitem__(0, dict(self.OWN_PIN, owned=False))}
        for write, change in changes.items():
            self.setUp()
            self.snaps = [suspended_snap()]
            self.db.pins = [dict(self.OWN_PIN)]
            real = self.w.admin_creds
            self.w.admin_creds = lambda real=real, change=change: (real(), change())[0]
            self.assertEqual(self.close(release_pins=write == "call:unpin"), 1)
            self.assertNotIn(write, self.order())
        self.assertEqual(self.report["sessions"]["pins"]["skipped"][0]["why"], "changed or released since listed")
        # and when nothing changed: credentials, the reads, the Lease, the container, with nothing between them
        self.setUp()
        self.everything()
        self.assertEqual(self.close(release_pins=True), 0)
        order = self.order()
        for write, reads in (("call:session-action", ["db-session"]), ("call:unpin", [
                "db-own_pins", "worker-row", "archive-row", "pin-row", "db-worker_link", "db-session"])):
            at = order.index(write)
            self.assertEqual(order[at - len(reads) - 2:at], ["creds", *reads, "mine"], write)

    def test_mixed_unresolvable_and_unreadable_sessions_are_reported_and_fail_the_close_finding_2(self):
        for name, arrange, why, sid in (
                ("another account's job too", lambda: self.db.sessions.update({S: [mixed(suspended_snap())]}), "mixed", S),
                ("only its worker is the admin's", lambda: self.db.sessions.update({S: [mutated(
                    suspended_snap(), ("jobs", 0, "byAdmin"), False)]}), "mixed", S),
                ("Deleted, mixed, with something left", lambda: self.db.sessions.update({S: [mutated(mixed(
                    purged_snap()), ("purge", "livePins"), 1)]}), "mixed", S),
                ("two admin rows", lambda: self.db.sessions.update({S: [dict(suspended_snap(), adminUsers=2)]}),
                 "admin-not-unique", S),
                ("a job names a session with no row", lambda: self.db.orphans.append(S2), "unresolvable", S2),
                ("the installation cannot be read", lambda: self.db.fail.update(candidates=True), "enumeration-failed",
                 None)):
            self.setUp()
            self.db.sessions.clear()
            arrange()
            self.assertEqual(self.close(), 1, name)
            problems = self.report["sessions"]["problems"]
            self.assertIn((why, sid), [(p["why"], p["sessionId"]) for p in problems], name)
            self.assertEqual(self.calls, [], name)  # and it is never touched
            self.assertIn("revoke-admin", self.order(), name)

    def test_a_worker_only_its_start_job_ties_to_a_session_is_never_a_legacy_agent(self):
        """The real undone_agents: the same linkage rule as session_of. Such a worker is neither revoked nor waited for by
        the legacy path; it is reported, and the close exits 1 even when its session is purged."""
        row = {"workerId": W2, "name": "pw-web-s01", "jobId": J1, "installationId": K4, "removed": False,
               "otherStartJobs": False}
        for name, sessions, orphans, link, shown in (
                ("a mixed session", {S: [mixed(suspended_snap())]}, [], (None, [{"sessionId": S}]), S),
                ("a session that does not resolve", {}, [S2], (None, [{"sessionId": S2}]), S2),
                ("a purged session of ours", {S: [purged_snap()]}, [], (None, [{"sessionId": S}]), S),
                ("two sessions", {S: [purged_snap()]}, [], (S, [{"sessionId": S2}]), "ambiguous"),
                ("linkage that was not read", {}, [], (None, None), "ambiguous"),
                ("its own row alone", {S: [purged_snap()]}, [], (S, [{"sessionId": None}]), S)):
            self.setUp()
            self.db.sessions, self.db.orphans, asked = sessions, orphans, []
            self.w.psql = lambda sql, *_a, link=link, asked=asked, **_p: (asked.append(sql), json.dumps(
                [dict(row, logicalSessionId=link[0], jobs=link[1])]))[1] if "'jobId', j.id" in sql else json.dumps([TENANT])
            self.w.undone_agents = lambda: (self.act("undone"), self.real_undone())[1]
            self.assertEqual(self.close(), 1, name)
            self.assertEqual(self.calls_of("revoke-agent"), [], name)
            self.assertEqual((self.report["agentsBefore"], self.report["agentsAfter"], self.report["durableWorkersNotRevoked"]),
                             ([], [], 1), name)
            self.assertEqual([(a["workerId"], a["logicalSessionId"]) for a in self.report["durableWorkersLeft"]], [(W2, shown)])
            self.assertIn("FROM cluster_start_jobs lj WHERE lj.tenant_id = w.tenant_id AND lj.worker_id = w.id", asked[0])

    def test_an_agent_another_account_started_too_is_not_revoked(self):
        """`stop` and `remove` refuse it (owned_row); close applies the same rule, from the same SQL text."""
        for other in (True, None):  # it is; or the database did not say
            self.setUp()
            asked, real = [], load("relay_e2e_window_2b_rows", ROOT / "scripts" / "relay-e2e-window.py")
            self.db.sessions = {}
            self.w.psql = lambda sql, *_a, asked=asked, other=other, **_p: (asked.append(sql), json.dumps(
                [dict(self.AGENT, jobs=[{"sessionId": None}], otherStartJobs=other)]))[1] if "'jobId', j.id" in sql \
                else json.dumps([TENANT])
            self.w.undone_agents = lambda: (self.act("undone"), self.real_undone())[1]
            self.assertEqual(self.close(), 1, other)
            self.assertEqual(self.calls_of("revoke-agent"), [], other)
            self.assertEqual((self.report["agentsBefore"], self.report["agentsAfter"]), ([], []), other)
            self.assertEqual([(a["workerId"], a["mixed"]) for a in self.report["durableWorkersLeft"]], [(W2, True)], other)
            real.psql = lambda sql, *_a, asked=asked, **_p: (asked.append(sql), "[]")[1]
            real.worker_rows(W1)
            for sql in (asked[0], asked[-1]):
                self.assertIn(self.w.OTHER_START_JOBS, sql)

    def test_a_pin_is_released_only_by_the_rule_of_unpin(self):
        """The listing calls every one of them `owned`: whole_session_refusal, `unpin`'s own rule, decides at the write."""
        job_only = dict(suspended_snap(), workers=[], archives=[])  # what the snapshot shows of such a worker: its job
        for name, arrange in {
            "only a start job ties the worker to the session": lambda w: setattr(self, "snaps", [job_only]),
            "another account's start job names the worker": lambda w: setattr(
                w, "worker_rows", lambda worker, **_k: [owned(worker, otherStartJobs=True)]),
            "the worker is another installation's": lambda w: setattr(
                w, "worker_rows", lambda worker, **_k: [owned(worker, installationId=K3)]),
            "the archive is another worker's": lambda w: setattr(
                w, "archive_rows", lambda a: [{"workerId": W2, "installationId": K4}]),
            "the pin is another account's": lambda w: setattr(w, "pin_rows", lambda pin: [
                {"pinId": pin, "archiveId": A2, "kind": "manual", "createdByAdmin": False, "released": False,
                 "workerId": W1, "installationId": K4, "adminUsers": 1}]),
            "the linkage cannot be read": lambda w: self.db.fail.update(worker_link=True),
        }.items():
            self.setUp()
            self.db.pins = [dict(self.OWN_PIN)]
            arrange(self.w)
            self.close(release_pins=True)
            self.assertEqual(self.calls_of("unpin"), [], name)
            (skipped,) = self.report["sessions"]["pins"]["skipped"]
            self.assertTrue(skipped["why"].startswith("not this tool's now: "), (name, skipped["why"]))

    def test_one_session_id_on_two_installations_is_two_sessions(self):
        """The hub's key is (tenant_id, id): each gets its own Delete, its own records and its own end."""
        w, slot3 = self.w, "relay-bb258def-s01"
        self.db.sessions = {(K4, S): sending(suspended_snap(), purged_snap()), (K3, S): sending(
            as_session(suspended_snap(), S, slot3, K3), as_session(purged_snap(), S, slot3, K3))}
        self.assertEqual(self.close(), 0)
        self.assertEqual({(c[1], c[2]) for c in self.calls_of("session-action")}, {("ailab-k8s-4", S), ("ailab-k8s-3", S)})
        self.assertEqual([(s["cluster"], s["purged"]) for s in sorted(
            self.report["sessions"]["sessions"], key=lambda s: s["cluster"])], [("ailab-k8s-3", True), ("ailab-k8s-4", True)])
        self.assertEqual({k: r["status"] for k, r in w.read_state()["requests"].items()},
                         {f"delete/{K3}/{S}/1": "settled", f"delete/{REF}/1": "settled"})
        # the purge of one ends nothing of the other
        for ref in (f"{K3}/{S}", REF):
            w.request_reserve(f"suspend/{ref}/{W1}/1", "suspend", OP1, HOLDER)
        w.supersede(REF)
        self.assertEqual([w.read_state()["requests"][f"suspend/{ref}/{W1}/1"]["superseded"] for ref in (f"{K3}/{S}", REF)],
                         [False, True])
        # a key without its installation never validates: such a file is refused whole, not half read
        state = w.read_state()
        state["requests"][f"delete/{S}/1"] = state["requests"].pop(f"delete/{REF}/1")
        Path(self.state, w.STATE_FILE).write_text(json.dumps(state))
        with self.assertRaises(SystemExit):
            w.read_state()

    def test_a_session_that_turned_mixed_leaves_none_of_its_facts_in_the_report(self):
        self.snaps = sending(suspended_snap(), mutated(suspended_snap(), ("session", "state"), "deleting"), mixed(suspended_snap()))
        self.assertEqual(self.close(), 1)
        (s,) = self.report["sessions"]["sessions"]
        self.assertIn("mixed", s["skipped"])
        self.assertEqual((s["state"], s["blockers"]), (None, []))

    def test_a_session_that_moved_on_during_the_credentials_is_not_deleted_by_close(self):
        """Still the admin's, but Deleting by now (the grace, or an administrator): a Delete would change nothing and put a
        request of ours beside what did it. The record says it was never sent, and ends with the purge."""
        real = self.w.admin_creds
        self.w.admin_creds = lambda: (real(), setattr(self, "snaps", [
            mutated(suspended_snap(), ("session", "state"), "deleting")] * 2 + [purged_snap()]))[0]
        self.assertEqual(self.close(), 0)
        self.assertEqual((self.calls, self.report["sessions"]["notPurged"]), ([], []))
        rec = self.w.read_state()["requests"][f"delete/{REF}/1"]
        self.assertEqual([rec[k] for k in (*self.w.DISPATCH_FIELDS, "firstResponse")], ["settled", 0, None, None, None])

    def test_only_a_session_with_nothing_left_is_no_problem_however_mixed(self):
        self.snaps = [mixed(purged_snap())]
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.report["sessions"]["problems"], [])

    def test_another_accounts_session_is_neither_owned_nor_a_problem(self):
        foreign = mixed(suspended_snap())
        foreign["jobs"] = foreign["jobs"][1:]
        foreign["workers"][0].update(createdByAdmin=False, otherStartJobs=True)
        self.snaps = [foreign]
        self.assertEqual(self.close(), 0)
        self.assertEqual((self.report["sessions"]["owned"], self.report["sessions"]["problems"]), (0, []))
        self.assertEqual(self.calls, [])

    def test_a_deleted_session_with_anything_left_is_not_done_finding_3(self):
        """The full predicate decides in close too: each ledger alone, with the worker retired and the state deleted."""
        for key in LEDGERS:
            self.setUp()
            self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 10
            self.snaps = [mutated(purged_snap(), ("purge", key), 1)]
            self.assertEqual(self.close(), 1, key)
            self.assertEqual(self.report["sessions"]["notPurged"], [S], key)
            self.assertEqual(self.calls, [], key)  # a Delete of a Deleted session does nothing: only watched

    def test_a_failed_resumes_handover_is_deleted_like_any_other_finding_7(self):
        self.snaps = sending(handover_snap(), purged_snap())
        self.assertEqual(self.close(), 0)
        self.assertEqual(len(self.calls_of("session-action")), 1)

    def test_one_sessions_failure_does_not_stop_the_others(self):
        for failing, sent in (("its read", [S2]), ("its Delete", [S, S2])):
            self.setUp()
            real = self.db.q_session
            if failing == "its read":
                self.db.q_session = lambda p, real=real: {"session": "broken"} if p["session"] == S else real(p)

            def answer(op):
                if op[2] == S:
                    raise RuntimeError("whatever it is")
                return 0, {"op": "session-action", "sent": True, "status": 200, "accepted": True}
            self.answers["session-action"] = answer
            self.db.sessions[S2] = sending(as_session(suspended_snap(), S2, SLOT2), as_session(purged_snap(), S2, SLOT2))
            self.assertEqual(self.close(), 1, failing)
            self.assertEqual([c[2] for c in self.calls_of("session-action")], sent, failing)
            self.assertEqual(self.report["sessions"]["notPurged"], [S], failing)

    def test_a_closed_terminal_does_not_stop_a_closes_deletes(self):
        self.w.say = mock.Mock(side_effect=BrokenPipeError())
        self.snaps = sending(suspended_snap(), purged_snap())
        self.assertEqual(self.close(), 0)
        self.w.say.assert_called_once()
        self.assertEqual(len(self.calls_of("session-action")), 1)

    def test_a_remaining_manual_pin_or_a_failed_listing_fails_the_close_finding_13(self):
        pin = {"pinId": PIN, "archiveId": A2, "workerId": W1, "installationId": K4, "sessionId": S}
        self.snaps = [purged_snap()]
        self.held_pins = [pin]
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["manualPinsHeld"], [pin])  # with the session it blocks
        self.new_lease()
        self.w.admin_manual_pins = mock.Mock(side_effect=SystemExit("psql failed"))
        self.assertEqual(self.close(), 1)
        self.assertIsNone(self.report["manualPinsHeld"])
        # the release's own listing fails: reported, exit 1, and the session Deletes still go out first
        self.setUp()
        self.snaps = sending(suspended_snap(), purged_snap())
        self.db.fail = {"own_pins": True}
        self.assertEqual(self.close(release_pins=True), 1)
        self.assertEqual({p["why"] for p in self.report["sessions"]["pins"]["failed"]}, {"pin-listing-failed"})
        self.assertEqual(len(self.calls_of("session-action")), 1)

    def test_the_session_step_never_revokes_a_durable_worker_on_the_legacy_path(self):
        self.undone = [[{"workerId": W1, "name": "pw-web-s01", "installationId": K4, "removed": False,
                         "logicalSessionId": S}], []]
        self.snaps = sending(suspended_snap(), purged_snap())
        self.close()
        self.assertEqual(self.calls_of("revoke-agent"), [])
        self.assertEqual(self.report["durableWorkersNotRevoked"], 1)

    def test_a_session_not_purged_is_reported_and_rc_is_1(self):
        stuck = mutated(mutated(suspended_snap(), ("session", "state"), "deleting"), ("purge", "livePins"), 1)
        self.snaps = sending(suspended_snap(), stuck)
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [S])
        self.assertTrue(self.report["sessions"]["sessions"][0]["blockers"])
        self.assertEqual(len(self.calls_of("session-action")), 1)  # polled to the end, dispatched once
        self.assertIn("revoke-admin", self.order())  # the roles still end

    def test_a_deleted_but_unpurged_session_is_never_counted_purged(self):
        """Mutation 2: revoke/UNDONE or the state alone is not the purge."""
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "deleted")]
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [S])

    def test_a_session_that_is_no_longer_the_tools_is_skipped(self):
        """Wholly the admin's when it was listed, mixed in the snapshot right before the write."""
        def on_read(name, p):
            self.act("db-" + name)
            if name == "session":
                self.snaps = [mixed(suspended_snap())]
        self.db.on_read = on_read
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.calls, [])
        self.assertIn("not this tool's", self.report["sessions"]["sessions"][0]["skipped"])
        self.assertEqual(self.report["sessions"]["notPurged"], [S])

    def test_a_pin_is_never_released_without_the_flag(self):
        """Mutation 3."""
        self.db.pins = [dict(self.OWN_PIN)]
        self.snaps = sending(suspended_snap(), purged_snap())
        self.close()
        self.assertEqual(self.calls_of("unpin"), [])
        self.assertNotIn("own_pins", self.db.reads)
        self.assertIsNone(self.report["sessions"]["pins"])

    def test_the_flag_releases_only_pins_that_are_still_the_admins_in_a_fresh_snapshot(self):
        """R1."""
        self.db.pins = [dict(self.OWN_PIN)]
        self.snaps = [suspended_snap()] + sending(suspended_snap(), purged_snap())  # the first: the pin's own recheck
        self.assertEqual(self.close(release_pins=True), 0)
        unpins = self.calls_of("unpin")
        self.assertEqual(len(unpins), 1)
        self.assertEqual(unpins[0][2:5], (W1, A2, PIN))
        self.assertIn("--until", unpins[0])
        self.assertEqual(self.report["sessions"]["pins"]["released"], [
            {"pinId": PIN, "archiveId": A2, "workerId": W1, "sessionId": S, "cluster": "ailab-k8s-4", "rc": 0}])
        order = self.order()  # the release is before the Deletes (a pin blocks the purge); the re-read right before it
        self.assertLess(order.index("call:unpin"), order.index("call:session-action"))
        self.assertEqual([e for e in order[:order.index("call:unpin")] if e.startswith("db-")][-1], "db-session")
        # the pin is on a mixed session: skipped
        self.calls.clear()
        self.db.pins = [dict(self.OWN_PIN, owned=False)]
        self.snaps = sending(suspended_snap(), purged_snap())
        self.new_lease()
        self.close(release_pins=True)
        self.assertEqual(self.calls_of("unpin"), [])
        self.assertEqual(self.report["sessions"]["pins"]["skipped"][0]["why"], "not wholly the admin's")

    def test_a_pin_that_changed_between_the_listing_and_its_release_is_not_released(self):
        pin = self.OWN_PIN
        for name, then in (("not wholly the admin's", [dict(pin, owned=False)]), ("released by someone else", []),
                           ("moved to another worker", [dict(pin, workerId=W2)]),
                           ("in another session", [dict(pin, sessionId=S2)])):
            self.setUp()
            seq = [[pin], then]
            self.db.q_own_pins = lambda p, seq=seq: [] if p["inst"] != K4 else seq.pop(0) if len(seq) > 1 else seq[0]
            self.snaps = sending(suspended_snap(), purged_snap())
            self.close(release_pins=True)
            self.assertEqual(self.calls_of("unpin"), [], name)
            self.assertEqual(self.report["sessions"]["pins"]["skipped"][0]["why"], "changed or released since listed")

    def resuming(self):
        return mutated(resumed_snap(OP2), ("session", "state"), "resuming")

    def test_a_resuming_session_is_given_time_then_fenced_then_deleted(self):
        """R6 / the plan's fence: never forced. RESUME_SETTLE_S passes on the clock before the one fence."""
        w, start = self.w, self.now
        resuming, back = self.resuming(), handover_snap()

        def answer(op):
            self.snaps = [resuming, *sending(back, purged_snap())]
            return 0, {"op": "revoke-agent", "sent": True, "status": 200}
        self.snaps = [resuming]
        self.answers["revoke-agent"] = answer
        self.assertEqual(self.close(), 0)
        names = [c[0] for c in self.calls]
        self.assertEqual(names, ["revoke-agent", "session-action"])
        self.assertEqual(self.calls[0][2], W2)
        fenced = next(at for name, _, at, _ in self.spent if name == "call:revoke-agent")
        self.assertGreaterEqual(fenced - start, w.RESUME_SETTLE_S)
        self.assertEqual(self.report["sessions"]["fencedNotPurged"], [])

    def test_a_delete_refused_by_a_resume_that_raced_it_is_sent_again_once_it_settled(self):
        """Suspended, refused (resume_in_progress), Resuming, Suspended again: the same state word, another Delete."""
        answers = [(1, {"op": "session-action", "sent": True, "status": 409, "accepted": False,
                        "error": {"code": "resume_in_progress"}}),
                   (0, {"op": "session-action", "sent": True, "status": 200, "accepted": True})]
        self.answers["session-action"] = lambda op: answers.pop(0)
        self.snaps = sending(suspended_snap(), self.resuming(), *sending(handover_snap(), purged_snap()))
        self.assertEqual(self.close(), 0)
        self.assertEqual({k: v["status"] for k, v in self.w.read_state()["requests"].items()},
                         {f"delete/{REF}/1": "refused", f"delete/{REF}/2": "settled"})

    def test_a_resuming_session_is_not_deleted_before_it_settles(self):
        w = self.w
        w.RESUME_SETTLE_S = 3600
        self.snaps = [self.resuming()]
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.calls_of("session-action"), [])
        self.assertEqual(self.calls_of("revoke-agent"), [])

    def test_the_session_delete_is_persisted_and_an_uncertain_one_is_resent_with_its_id(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.snaps = [suspended_snap()]
        self.assertEqual(self.close(), 1)
        rec = self.w.read_state()["requests"][f"delete/{REF}/1"]
        self.assertEqual((rec["status"], rec["kind"]), ("uncertain", "delete"))
        self.new_lease()
        self.close()
        ids = [c[c.index("--operation-id") + 1] for c in self.calls_of("session-action")]
        self.assertEqual(ids, [rec["operationId"]] * 2)

    def test_slot_reset_skips_a_slot_whose_carrier_is_held(self):
        """Any account's session: a Suspended one of someone else holds that slot."""
        foreign = mixed(suspended_snap())
        foreign["jobs"] = foreign["jobs"][1:]
        foreign["workers"][0].update(createdByAdmin=False, otherStartJobs=True)
        self.snaps = [foreign]
        self.edited = [{"installationId": K4, "slot": SLOT, "stillTheAdmins": True}]
        self.answers["slot-state"] = (0, copy.deepcopy(self.WIDE))
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.calls_of("slot-access"), [])
        self.assertTrue(self.report["slotsReset"][-1]["heldCarrier"])
        self.snaps = [purged_snap()]
        self.new_lease()
        self.assertEqual(self.close(), 0)
        self.assertEqual(len(self.calls_of("slot-access")), 1)

    def test_the_legacy_agent_teardown_wait_stays_inside_the_close(self):
        self.snaps = [purged_snap()]
        self.w.TEARDOWN_WAIT_S = 10 ** 6
        self.undone = [[dict(self.AGENT, removed=True)]]  # it never finishes
        start = self.now
        self.assertEqual(self.close(), 1)
        end = self.lease.taken[1]
        self.assertLessEqual(end, start + self.w.CLEANUP_S)
        last = max(at + took for name, _, at, took in self.spent if name == "undone")
        self.assertLessEqual(last, end - self.w.CLOSE_RESERVE_S + 2)  # the wait leaves the rest its reserve
        self.assertGreater(last, end - self.w.CLOSE_RESERVE_S - 12)  # and it did use what it may
        self.assertLess(self.now, end)
        self.assertEqual(self.report["admin"], self.w.REVOKED)

    def test_close_without_sessions_is_unchanged(self):
        self.db.sessions.clear()
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.report["sessions"], {"owned": 0, "sessions": [], "notPurged": [], "fencedNotPurged": [],
                                                   "problems": [], "pins": None})


class Bounded(Quiet):
    """Finding 1, the primitives: every subprocess and sleep of the tool is capped by the ONE active deadline."""

    def setUp(self):
        super().setUp()
        w = self.w = load("relay_e2e_window_2b_bounded", ROOT / "scripts" / "relay-e2e-window.py")
        self.now, self.ran, self.slept = 1000.0, [], []
        w.time = types.SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=self.slept.append)

        def ran(args, input=None, stdout=None, stderr=None, timeout=None):  # noqa: A002 - subprocess.run's own name
            self.ran.append((args, timeout))
            out = b'{"op": "x"}' if args[:2] == ["docker", "run"] else b"aGk="
            return types.SimpleNamespace(returncode=0, stdout=out, stderr=b"")
        patch = mock.patch.object(w.subprocess, "run", ran)
        patch.start()
        self.addCleanup(patch.stop)
        w._TENANTS[K4] = TENANT
        self.things = {
            "psql": lambda: w.psql("SELECT 1"), "psql_read": lambda: w.psql_read("SELECT 1", tenant=TENANT),
            "bao": lambda: w.bao("x"), "kc": lambda: w.kc("get", "users"), "kubectl": lambda: w.run(["kubectl", "get", "x"]),
            "docker ps": w.call_containers, "call": lambda: w.call("u", "p", "agents", "ailab-k8s-4")}

    def test_each_is_capped_at_what_is_left(self):
        for name, thing in self.things.items():
            self.ran.clear()
            thing()
            self.assertGreaterEqual(min(t for _, t in self.ran), 60, name)  # no deadline: its own timeout
            self.ran.clear()
            with self.w.deadline(self.now + 7):
                thing()
            self.assertTrue(self.ran, name)
            self.assertEqual({t for _, t in self.ran}, {7}, name)
        with self.w.deadline(self.now + 7):
            self.w.nap(30)
            self.w.nap(3)
        self.assertEqual(self.slept, [7, 3])

    def test_nothing_starts_once_it_has_passed(self):
        for left in (0, -5):
            with self.w.deadline(self.now + left):
                for name, thing in self.things.items():
                    with self.assertRaises(self.w.ToolFailed, msg=name):
                        thing()
                self.w.nap(30)
        self.assertEqual((self.ran, set(self.slept)), ([], {0}))
        self.assertIsNone(self.w._DEADLINE["end"])  # and it ends with its block

    def test_a_container_that_outlives_its_time_is_still_removed(self):
        w = self.w

        def ran(args, input=None, stdout=None, stderr=None, timeout=None):  # noqa: A002
            self.ran.append((args[:3], timeout))
            if args[1] == "run":
                self.now += timeout
                raise w.subprocess.TimeoutExpired(args, timeout)
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(w.subprocess, "run", ran), w.deadline(self.now + 50):
            rc, out = w.call("u", "p", "agents", "ailab-k8s-4")
        self.assertEqual((rc, "sent" in out), (1, False))  # a read
        with mock.patch.object(w.subprocess, "run", ran), w.deadline(self.now + 50):
            rc, out = w.call("u", "p", "pin", "ailab-k8s-4", "--until", "9")
        self.assertEqual((rc, out.get("sent", "missing")), (1, None))  # a write: whether it left is not known, never "not sent" (26)
        self.assertEqual(self.ran, [(["docker", "run", "--rm"], 50), (["docker", "rm", "-f"], w.KILL_CONTAINER_CLOSE_S)] * 2)
        self.assertLess(w.KILL_CONTAINER_CLOSE_S, w.CLOSE_FINAL_S)  # out of the time kept for the revokes


class OpenAndStatus(TwoB):
    def setUp(self):
        super().setUp()
        w = self.w
        w.calls_running = lambda: None
        w.preflight = lambda release, cluster: {"ok": True}
        w.workstation_tag = lambda: "abcdefab"
        w.foreign_holder = lambda holder, tag: None
        w.grant = lambda *a: None
        w.role_of = lambda s: "operator"
        w.counts = lambda s: {}
        w.undone_agents = lambda: []
        w.run = lambda *a, **k: b"{}"
        psql = w.psql
        w.psql = lambda sql, *a, **p: "" if "pg_proc" in sql else psql(sql, *a, **p)
        self.lease.holder, self.lease.exp = "", 0

    def open(self):
        return self.w.open_window(RELEASE, 30, add=False)

    def refused(self, name=None):
        self.assertEqual(self.open(), 2, name)
        self.assertIsNone(self.lease.taken, name)
        self.assertEqual(self.calls, [], name)

    def test_open_refuses_while_an_owned_session_is_not_purged(self):
        """Mutation 21."""
        for snap in (suspended_snap(), running_snap(), mutated(suspended_snap(), ("session", "state"), "deleting")):
            self.snaps = [snap]
            self.refused(snap["session"]["state"])
        self.db.sessions = {S: [as_session(suspended_snap(), S, "relay-bb258def-s01", K3)]}
        self.refused("on the other pinned installation")

    def test_a_session_the_admin_created_is_found_whoever_approved_it(self):
        """Found by its creator alone, and then a problem: it is written to only when the admin approved it too."""
        late = late_session()
        only_approved = mutated(late, ("jobs", 0, "byAdmin"), False)  # by another account: its session, not a leftover
        for name, snap, why in (("no worker yet", unapproved(late), ["unapproved"]), ("only approved", only_approved, []),
                                ("another account's job too", mixed(unapproved(late)), ["unapproved"]),
                                ("its worker alone", mutated(unapproved(running_snap()), ("jobs",), []), ["mixed"])):
            self.db.sessions = {"x": [snap]}
            self.assertEqual(self.w.status(), 1 if why else 0, name)
            out = self.emitted[-1]
            self.assertEqual((out["sessionsNotPurged"], [p["why"] for p in out["sessionsUnclassified"]]), ([], why), name)
            if why:
                self.refused(name)

    def test_open_refuses_a_deleted_session_with_anything_left_finding_3(self):
        for key in LEDGERS:
            self.snaps = [mutated(purged_snap(), ("purge", key), 1)]
            self.refused(key)
        for at in (("session", "carrier"), ("session", "finalArchiveId")):
            self.snaps = [mutated(purged_snap(), at, CAR)]
            self.refused(at)

    def test_open_refuses_what_it_cannot_classify_finding_2(self):
        self.snaps = [mixed(suspended_snap())]
        self.refused("mixed")
        self.db.sessions.clear()
        self.db.orphans = [S2]
        self.refused("unresolvable")

    def test_open_refuses_when_the_sessions_cannot_be_read(self):
        self.snaps = [purged_snap()]
        self.db.fail = {"candidates": True}
        self.refused()

    def test_open_goes_on_with_no_leftover(self):
        for sessions in ({}, {S: [purged_snap()]}, {S: [mixed(purged_snap())]}):
            self.db.sessions, self.lease.taken = sessions, None
            self.lease.holder, self.lease.exp = "", 0
            self.assertEqual(self.open(), 0)
            self.assertIsNotNone(self.lease.taken)

    def test_status_uses_the_same_enumeration_and_says_what_it_could_not_classify_findings_2_3(self):
        status = self.w.status
        self.db.sessions = {S: [mutated(purged_snap(), ("purge", "liveRestores"), 1)]}
        self.assertEqual(status(), 0)
        out = self.emitted[-1]
        self.assertEqual([(s["sessionId"], s["state"], s["cluster"]) for s in out["sessionsNotPurged"]],
                         [(S, "deleted", "ailab-k8s-4")])
        self.assertEqual(out["sessionsUnclassified"], [])
        self.db.sessions[S2] = [as_session(mixed(suspended_snap()), S2, SLOT2)]
        self.db.orphans = ["a5555555-5555-4555-8555-555555555555"]
        self.assertEqual(status(), 1)
        self.assertEqual([(p["sessionId"], p["why"]) for p in self.emitted[-1]["sessionsUnclassified"]],
                         [(S2, "mixed"), ("a5555555-5555-4555-8555-555555555555", "unresolvable")])
        self.db.sessions, self.db.orphans, self.db.fail = {}, [], {"candidates": True}
        self.assertEqual(status(), 1)
        self.assertEqual({p["why"] for p in self.emitted[-1]["sessionsUnclassified"]}, {"enumeration-failed"})

    def test_status_lists_the_open_uncertain_requests_not_the_superseded_ones(self):
        w = self.w
        for k in (f"suspend/{REF}/{W1}/1", f"delete/{K4}/{S2}/1"):
            w.request_reserve(k, k.split("/")[0], OP1, HOLDER)
            w.request_update(k, status="uncertain", until=2, dispatchedAt=1, sentCount=1)
        self.db.sessions = {}
        self.assertEqual(w.status(), 0)
        self.assertEqual(self.emitted[-1]["uncertainRequests"], [f"delete/{K4}/{S2}/1", f"suspend/{REF}/{W1}/1"])
        w.supersede(REF)
        w.status()
        self.assertEqual(self.emitted[-1]["uncertainRequests"], [f"delete/{K4}/{S2}/1"])
        Path(self.state, w.STATE_FILE).write_text("{")
        self.assertEqual(w.status(), 1)

    def test_the_preflight_counts_taken_slots_among_the_usable_ones_findings_14_27(self):
        """A Suspended session has no live agent, yet its carrier holds a slot; one that is draining or off counts neither
        as a slot nor as taken; a slot an agent and a carrier both hold is one."""
        w = load("relay_e2e_window_2b_preflight", ROOT / "scripts" / "relay-e2e-window.py")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        w.kc_user_id = lambda e: w.ADMIN_UID if e == w.ADMIN_EMAIL else w.TESTER_UID
        w.run = lambda args, *a, **k: json.dumps({"status": {"lastSuccessfulTime": now}, "spec": {}} if "cronjob" in args else {
            "spec": {"replicas": 1, "template": {"metadata": {"annotations": {"chifor.me/release": RELEASE + "-x"}}}},
            "metadata": {"generation": 1}, "status": {"observedGeneration": 1, "updatedReplicas": 1,
                                                      "availableReplicas": 1}}).encode()
        w.undone_agents, w.counts = lambda: [], lambda s: w.REVOKED
        rows = []
        w.psql = lambda sql, **p: f"'{w.ADMIN_SUBJECT}' '{w.TESTER_SUBJECT}'" if "pg_proc" in sql else rows[0]

        def slot(open_=True, agent=False, carrier=False):
            return {"open": open_, "agent": agent, "carrier": carrier}
        free, agent, carrier, both = slot(), slot(agent=True), slot(carrier=True), slot(agent=True, carrier=True)
        off = slot(open_=False, carrier=True)  # s04: draining, and a Suspended session's carrier still holds it
        good = {"lifecycle": "active", "paused": False, "readiness": "ready", "unplaced": 0}
        for slots, unplaced, want in (
                ([agent, carrier, free, off], 0, (3, 1, 1)),  # the review's case: 2 of 3 usable taken, s03 is free
                ([agent, carrier, carrier, free], 0, (4, 1, 2)), ([both, free], 0, (2, 1, 0)), ([agent, free, free], 1, (3, 2, 0)),
                ([agent, carrier, off], 0, None), ([carrier] * 4, 0, None), ([agent] * 4, 0, None), ([agent, free], 1, None),
                ([off], 0, None), ([], 0, None)):
            rows[:] = [json.dumps(dict(good, slots=slots, unplaced=unplaced))]
            if want is None:
                with self.assertRaises(w.Refused, msg=(slots, unplaced)):
                    w.preflight(RELEASE, "ailab-k8s-4")
                continue
            try:
                inst = w.preflight(RELEASE, "ailab-k8s-4")["installation"]
            except w.Refused as e:
                self.fail(f"{slots}: {e}")
            self.assertEqual((inst["agentSlots"], inst["slotsHeld"], inst["carriersHeld"]), want)
        for bad in ("", "null", "{}", json.dumps(dict(good, slots=None)), json.dumps(dict(good, slots=[free], paused=True)),
                    json.dumps(dict(good, slots=[free], lifecycle="revoked")),
                    json.dumps(dict(good, slots=[free], readiness=""))):
            rows[:] = [bad]
            with self.assertRaises(w.Refused, msg=bad):
                w.preflight(RELEASE, "ailab-k8s-4")


class PR2Settings(TwoB):
    def setUp(self):
        super().setUp()
        self.original = {"graceSeconds": 604800, "suspendedCap": None}
        self.changed = {"graceSeconds": 120, "suspendedCap": 2}
        self.answers["session-settings"] = self.store_settings

    def store_settings(self, args):
        r = max(self.w.pr2_state()["requests"].values(), key=lambda r: r["n"])
        self.assertEqual((r["status"], r["sentCount"]), ("uncertain", 1))
        self.assertEqual(self.w.pr2_state()["settings"][self.holder]["original"], self.original)
        self.assertTrue(self.w.pr2_state()["settings"][self.holder]["dirty"])
        cap = self.arg(args, "--suspended-cap")
        body = {"graceSeconds": int(self.arg(args, "--grace-seconds")), "suspendedCap": None if cap == "null" else int(cap)}
        self.db.settings[K4] = body
        return 0, {"sent": True, "status": 200, "accepted": True, "settings": body}

    def settings(self, action="set", grace="120", cap="2"):
        return self.main("session-settings", action, "ailab-k8s-4", *(
            ["--grace-seconds", grace, "--suspended-cap", cap] if action == "set" else []))

    def output(self):
        out = self.emitted[-1]
        self.assertEqual(set(out), {"op", "tool", "window", "installationId", "observedAt", "operationId", "request",
            "sent", "accepted", "status", "error", "outcome", "done", "action", "settings", "original", "defaults",
            "readBack", "restored"})
        self.assertEqual((out["window"], out["installationId"], out["tool"]), (self.holder, K4, self.w.tool_digest()))
        return out

    def test_get_uses_tenant_database_defaults_and_sends_nothing(self):
        self.assertEqual(self.settings("get"), 0)
        out = self.output()
        self.assertEqual((out["settings"], out["defaults"], out["observedAt"]), (self.original, True, T0))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pr2_state(), {"settings": {}, "requests": {}})
        self.db.settings[K4] = self.original
        self.assertEqual(self.settings("get"), 0)
        self.assertFalse(self.output()["defaults"])  # an explicit default-valued row is different from no row

    def test_set_journals_before_dispatch_reads_back_and_keeps_first_original(self):
        self.assertEqual(self.settings(), 0)
        out = self.output()
        self.assertEqual((out["sent"], out["accepted"], out["readBack"], out["settings"]), (True, True, True, self.changed))
        self.assertEqual(out["request"]["body"], self.changed)  # strict HTTP body has no operationId
        self.assertEqual(self.said[0]["operationId"], out["operationId"])
        self.assertEqual(self.settings(grace="200"), 0)
        self.assertEqual(self.w.pr2_state()["settings"][self.holder]["original"], self.original)

    def test_restore_reads_back_original_values_and_clears_leftover(self):
        self.assertEqual(self.settings(), 0)
        self.assertEqual(self.settings("restore"), 0)
        out = self.output()
        self.assertEqual((out["settings"], out["restored"], out["readBack"]), (self.original, True, True))
        self.assertFalse(out["defaults"])  # product has no row-delete API; effective defaults are restored
        self.assertFalse(self.w.pr2_state()["settings"][self.holder]["dirty"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.settings("restore"), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.output()["sent"])

    def test_local_limits_missing_original_and_wrong_window_send_nothing(self):
        for grace, cap in (("-1", "null"), ("2592001", "null"), ("120", "16"), ("120", "-1"), ("120", SECRET)):
            with self.subTest(grace=grace, cap=cap):
                self.assertEqual(self.settings(grace=grace, cap=cap), 2)
                self.assertEqual(self.output()["error"], "local-refusal")
                self.assertNotIn(SECRET, json.dumps(self.output()))
        self.assertEqual(self.settings("restore"), 2)
        self.assertEqual(self.main("session-settings", "get", "ailab-k8s-3"), 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pr2_state()["requests"], {})

    def test_boundary_settings_and_explicit_null(self):
        self.db.agent_slots = 16
        for grace, cap in (("0", "0"), ("2592000", "15"), ("120", "null")):
            self.assertEqual(self.settings(grace=grace, cap=cap), 0)
            self.assertTrue(self.output()["readBack"])

    def test_off_switch_and_invalid_suspended_cap_are_checked_errors(self):
        for code in ("durable_start_unavailable", "invalid_suspended_cap"):
            self.setUp()
            self.answers["session-settings"] = (1, {"sent": True, "status": 409, "error": {"code": code, "message": SECRET}})
            self.assertEqual(self.settings(), 1)
            out = self.output()
            self.assertEqual((out["status"], out["accepted"], out["error"]), (409, False, {"code": code}))
            self.assertFalse(self.w.pr2_state()["settings"][self.holder]["dirty"])
            self.assertNotIn(SECRET, json.dumps(out))

    def test_refused_second_set_preserves_applied_value_for_later_set_and_restore(self):
        for code in ("invalid_suspended_cap", "durable_start_unavailable"):
            for action in ("set", "restore"):
                with self.subTest(code=code, action=action):
                    self.setUp()
                    self.assertEqual(self.settings(), 0)
                    self.answers["session-settings"] = (1, {"sent": True, "status": 409, "error": {"code": code}})
                    self.assertEqual(self.settings(grace="200"), 1)
                    saved = self.w.pr2_state()["settings"][self.holder]
                    self.assertEqual(saved["last"], self.changed)
                    self.assertTrue(saved["dirty"])
                    self.answers["session-settings"] = self.store_settings
                    self.assertEqual(self.settings(action, grace="300"), 0)
                    self.assertEqual(len(self.calls), 3)
                    self.assertEqual(self.db.settings[K4], self.original if action == "restore" else
                                     {"graceSeconds": 300, "suspendedCap": 2})

    def test_refused_settings_retry_uses_fresh_operation_and_preserves_refusal(self):
        for action in ("set", "restore"):
            for code in ("durable_start_unavailable", "invalid_suspended_cap"):
                with self.subTest(action=action, code=code):
                    self.setUp()
                    self.assertEqual(self.settings(), 0)
                    self.answers["session-settings"] = (1, {"sent": True, "status": 409, "error": {"code": code}})
                    self.assertEqual(self.settings(action, grace="200"), 1)
                    refused = self.output()["request"]
                    self.assertEqual((refused["status"], refused["sentCount"]), ("refused", 1))
                    self.assertEqual(self.db.settings[K4], self.changed)
                    self.answers["session-settings"] = self.store_settings
                    self.assertEqual(self.settings(action, grace="200"), 0)
                    retried = self.output()["request"]
                    self.assertNotEqual(retried["operationId"], refused["operationId"])
                    self.assertGreater(retried["n"], refused["n"])
                    self.assertEqual(retried["body"], refused["body"])
                    self.assertEqual((retried["status"], retried["sentCount"]), ("accepted", 1))
                    self.assertEqual(self.w.pr2_state()["requests"][refused["operationId"]], refused)
                    self.assertEqual(len(self.calls), 3)
                    expected = self.original if action == "restore" else {"graceSeconds": 200, "suspendedCap": 2}
                    self.assertEqual(self.db.settings[K4], expected)
                    self.assertEqual(self.w.pr2_state()["settings"][self.holder]["dirty"], action == "set")
                    self.assertEqual(self.settings(action, grace="200"), 0)
                    self.assertEqual(len(self.calls), 3)  # the accepted retry is still never resent

    def test_lost_second_set_preserves_applied_value_for_restore(self):
        self.assertEqual(self.settings(), 0)
        self.answers["session-settings"] = (1, {"sent": None})
        self.assertEqual(self.settings(grace="200"), 1)
        r = self.output()["request"]
        self.assertEqual(self.w.pr2_state()["settings"][self.holder]["last"], self.changed)
        self.assertEqual(self.settings(grace="300"), 7)
        self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
        self.answers["session-settings"] = self.store_settings
        self.assertEqual(self.settings("restore"), 0)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.db.settings[K4], self.original)

    def test_four_slot_installation_refuses_cap_four_before_reserving(self):
        self.assertEqual(self.settings(cap="4"), 2)
        self.assertEqual(self.output()["error"], "local-refusal")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pr2_state(), {"settings": {}, "requests": {}})

    def test_slot_count_uses_product_agent_and_draining_predicates(self):
        sql = self.w.READ_SQL["session_settings"]
        self.assertIn("FROM cluster_slots cs", sql)
        self.assertIn("cs.installation_id = :'inst'::uuid", sql)
        self.assertIn("cs.slot_index > 0 AND NOT cs.draining", sql)
        self.assertNotIn("cs.state", sql)  # disabled slots still count in setSessionGrace

    def test_slot_cap_boundaries_include_zero_and_null(self):
        for slots in (0, 1, 2, 4, 16):
            with self.subTest(slots=slots):
                self.setUp()
                self.db.agent_slots = slots
                limit = max(0, slots - 1)
                self.assertEqual(self.settings(cap=str(limit)), 0)
                self.assertEqual(self.settings(cap=str(limit + 1)), 2)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(len(self.w.pr2_state()["requests"]), 1)
                self.assertEqual(self.settings(cap="null"), 0)
                self.assertEqual(len(self.calls), 2)

    def test_malformed_slot_count_refuses_before_reserving(self):
        for slots in (None, -1, True, "4", 4.5):
            with self.subTest(slots=slots):
                self.db.agent_slots = slots
                self.assertEqual(self.settings(), 2)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.w.pr2_state(), {"settings": {}, "requests": {}})

    def test_slot_bound_is_rechecked_before_dispatch(self):
        self.w.admin_creds = lambda: (setattr(self.db, "agent_slots", 2), {"username": "a", "password": "x"})[1]
        self.assertEqual(self.settings(cap="2"), 2)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.output()["sent"])
        r = self.output()["request"]
        self.assertEqual((r["status"], r["sentCount"]), ("reserved", 0))

    def test_set_refuses_unrestorable_original_until_slots_return(self):
        for previously_changed in (False, True):
            with self.subTest(previously_changed=previously_changed):
                self.setUp()
                self.original = {"graceSeconds": 604800, "suspendedCap": 3}
                self.db.settings[K4] = self.original
                if previously_changed:
                    self.assertEqual(self.settings(cap="1"), 0)
                else:
                    self.assertEqual(self.settings("get"), 0)
                self.db.agent_slots = 2
                before = self.w.pr2_state()
                applied = copy.deepcopy(self.db.settings[K4])
                for cap in ("1", "null"):
                    with redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(self.settings(grace="200", cap=cap), 2)
                    self.assertIn("recorded original", err.getvalue())
                    self.assertIn("suspendedCap 3", err.getvalue())
                    self.assertIn("2 non-draining agent slots", err.getvalue())
                    self.assertIn("restore is impossible until slots return", err.getvalue())
                    self.assertIn("do not change settings now", err.getvalue())
                    self.assertEqual(self.output()["error"], "local-refusal")
                    self.assertFalse(self.output()["sent"])
                    self.assertEqual(self.db.settings[K4], applied)
                    self.assertEqual(self.w.pr2_state()["requests"], before["requests"])
                    self.assertEqual(len(self.calls), int(previously_changed))
                saved = self.w.pr2_state()["settings"][self.holder]
                self.assertEqual(saved["original"], self.original)
                self.assertEqual(saved["dirty"], previously_changed)
                self.db.agent_slots = 4
                self.assertEqual(self.settings(grace="200", cap="1"), 0)
                self.assertEqual(self.settings("restore"), 0)
                self.assertEqual(self.db.settings[K4], self.original)
                self.assertFalse(self.w.pr2_state()["settings"][self.holder]["dirty"])

    def test_original_restorability_is_rechecked_before_dispatch(self):
        self.original = {"graceSeconds": 604800, "suspendedCap": 3}
        self.db.settings[K4] = self.original
        self.assertEqual(self.settings(cap="1"), 0)
        self.w.admin_creds = lambda: (setattr(self.db, "agent_slots", 2), {"username": "a", "password": "x"})[1]
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.settings(grace="200", cap="1"), 2)
        self.assertIn("restore is impossible until slots return", err.getvalue())
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.output()["sent"])
        r = self.output()["request"]
        self.assertEqual((r["status"], r["sentCount"]), ("reserved", 0))
        self.assertEqual(self.db.settings[K4], {"graceSeconds": 120, "suspendedCap": 1})
        saved = self.w.pr2_state()["settings"][self.holder]
        self.assertEqual(saved["original"], self.original)
        self.assertTrue(saved["dirty"])

    def test_second_set_readback_mismatch_keeps_applied_value(self):
        self.assertEqual(self.settings(), 0)
        self.answers["session-settings"] = (0, {"sent": True, "status": 200, "accepted": True})
        self.assertEqual(self.settings(grace="200"), 1)
        self.assertEqual(self.output()["error"], "read-back-mismatch")
        self.assertEqual(self.w.pr2_state()["settings"][self.holder]["last"], self.changed)
        self.answers["session-settings"] = self.store_settings
        self.assertEqual(self.settings("restore"), 0)
        self.assertEqual(self.db.settings[K4], self.original)

    def test_failed_readback_keeps_applied_value_until_later_verification(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                self.setUp()
                self.assertEqual(self.settings(), 0)
                def apply_without_readback(args):
                    self.assertEqual(self.w.pr2_state()["settings"][self.holder]["last"], self.changed)
                    result = self.store_settings(args)
                    self.db.fail["session_settings"] = True
                    return (1, {"sent": None}) if uncertain else result
                self.answers["session-settings"] = apply_without_readback
                self.assertEqual(self.settings(grace="200"), 1)
                self.assertEqual(self.output()["error"], "read-back-failed")
                self.assertEqual(self.w.pr2_state()["settings"][self.holder]["last"], self.changed)
                r = self.output()["request"]
                self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
                self.db.fail.clear()
                self.answers["session-settings"] = self.store_settings
                self.assertEqual(self.settings("restore"), 0)
                self.assertEqual(self.db.settings[K4], self.original)
                self.assertEqual(len(self.calls), 3)

    def test_readback_mismatch_is_not_success_and_is_left_for_restore(self):
        self.answers["session-settings"] = (0, {"sent": True, "status": 200, "accepted": True})
        self.assertEqual(self.settings(), 1)
        out = self.output()
        self.assertEqual((out["accepted"], out["readBack"], out["error"]), (True, False, "read-back-mismatch"))
        self.assertEqual(self.settings(), 1)
        self.assertEqual(len(self.calls), 1)

    def test_failed_or_malformed_reads_fail_closed_and_never_expose_db_text(self):
        self.db.fail["session_settings"] = True
        self.assertEqual(self.settings(), 2)
        self.assertEqual(self.calls, [])
        self.db.fail.clear()
        self.db.settings[K4] = {"graceSeconds": SECRET, "suspendedCap": None}
        self.assertEqual(self.settings(), 2)
        self.assertNotIn(SECRET, json.dumps(self.output()))

    def test_readback_failure_keeps_original_and_dirty_state(self):
        def accepted(args):
            result = self.store_settings(args)
            self.db.fail["session_settings"] = True
            return result
        self.answers["session-settings"] = accepted
        self.assertEqual(self.settings(), 1)
        self.assertEqual(self.output()["error"], "read-back-failed")
        self.assertTrue(self.w.pr2_state()["settings"][self.holder]["dirty"])

    def test_uncertain_send_is_never_resent_or_replaced_even_if_readback_matches(self):
        def uncertain(args):
            self.store_settings(args)
            return 1, {"sent": None, "error": SECRET}
        self.answers["session-settings"] = uncertain
        self.assertEqual(self.settings(), 1)
        first = self.output()
        self.assertTrue(first["readBack"])
        self.assertIsNone(first["accepted"])
        self.assertFalse(first["done"])
        for action in ("set", "restore"):
            self.assertEqual(self.settings(action), 7)
        self.assertEqual(self.settings(grace="200"), 7)
        self.assertEqual(len(self.calls), 1)
        r = next(iter(self.w.pr2_state()["requests"].values()))
        self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
        self.assertEqual(self.settings(), 1)
        self.assertEqual(len(self.calls), 1)
        self.answers["session-settings"] = self.store_settings
        self.assertEqual(self.settings("restore"), 0)  # explicit compensation after sender gone
        self.assertEqual(len(self.calls), 2)

    def test_external_change_and_lease_takeover_prevent_writes(self):
        self.assertEqual(self.settings(), 0)
        self.db.settings[K4] = {"graceSeconds": 17, "suspendedCap": 1}
        self.assertEqual(self.settings("restore"), 2)
        self.assertEqual(len(self.calls), 1)
        self.db.settings[K4] = self.changed
        self.w.admin_creds = lambda: (setattr(self.lease, "holder", "reaper"), {"username": "a", "password": "x"})[1]
        self.assertEqual(self.settings("restore"), 7)
        self.assertEqual(len(self.calls), 1)

    def test_uncertain_restore_can_finish_by_read_after_sender_is_gone_without_a_resend(self):
        self.assertEqual(self.settings(), 0)
        def uncertain(args):
            self.store_settings(args)
            return 1, {"sent": None}
        self.answers["session-settings"] = uncertain
        self.assertEqual(self.settings("restore"), 1)
        self.assertEqual(self.settings("restore"), 7)
        r = max(self.w.pr2_state()["requests"].values(), key=lambda r: r["n"])
        self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
        self.assertEqual(self.settings("restore"), 0)
        out = self.output()
        self.assertEqual((out["sent"], out["accepted"], out["restored"], out["outcome"]),
                         (False, None, True, "restored-by-read"))
        self.assertEqual(len(self.calls), 2)

    def test_reconciled_restore_allows_sets_in_same_and_new_window(self):
        for new_window in (False, True):
            with self.subTest(new_window=new_window):
                self.setUp()
                self.assertEqual(self.settings(), 0)
                def uncertain(args):
                    self.store_settings(args)
                    return 1, {"sent": None}
                self.answers["session-settings"] = uncertain
                self.assertEqual(self.settings("restore"), 1)
                r = self.output()["request"]
                self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
                self.assertEqual(self.settings("restore"), 0)
                recovered = self.w.pr2_state()["requests"][r["operationId"]]
                self.assertEqual(recovered["status"], "reconciled")
                self.assertIsNone(recovered["firstResponse"])
                self.assertIsNotNone(recovered["settledAt"])
                self.assertIsNone(self.output()["accepted"])
                self.assertEqual(self.settings("restore"), 0)
                self.assertEqual(len(self.calls), 2)
                if new_window:
                    self.end += 60
                    self.holder = bound_holder(self.end + self.w.CLEANUP_S)
                    self.lease = FakeLease(self.holder, self.end + 30)
                self.answers["session-settings"] = self.store_settings
                self.assertEqual(self.settings(), 0)
                self.assertEqual(len(self.calls), 3)
                self.assertNotEqual(self.output()["operationId"], r["operationId"])
                self.assertEqual(self.w.pr2_state()["requests"][r["operationId"]], recovered)

    def test_uncertain_restore_requires_verified_originals_and_sender_expiry(self):
        self.assertEqual(self.settings(), 0)
        self.answers["session-settings"] = (1, {"sent": None})
        self.assertEqual(self.settings("restore"), 1)
        r = self.output()["request"]
        self.w.once_update(r, dispatchedAt=time.time() - 10000)
        self.assertEqual(self.settings("restore"), 7)  # --until plus the late-send margin has not elapsed
        self.w.once_update(r, until=time.time() - 10000)
        self.assertEqual(self.settings("restore"), 1)  # original values have not been restored
        self.db.fail["session_settings"] = True
        self.assertEqual(self.settings("restore"), 2)
        self.db.fail.clear()
        self.assertEqual(self.w.pr2_state()["requests"][r["operationId"]]["status"], "uncertain")
        self.assertTrue(self.w.pr2_state()["settings"][self.holder]["dirty"])
        self.db.settings[K4] = self.original
        self.assertEqual(self.settings("restore"), 0)
        self.assertEqual(len(self.calls), 2)
        recovered = self.w.pr2_state()["requests"][r["operationId"]]
        for changes in ({"settledAt": None}, {"firstResponse": {"accepted": True, "status": 200}},
                        {"kind": "session-settings-set"}, {"sentCount": 0, "until": None, "dispatchedAt": None}):
            with self.subTest(changes=changes):
                with self.assertRaises(SystemExit):
                    self.w.once_update(recovered, **changes)
                self.assertEqual(self.w.pr2_state()["requests"][r["operationId"]], recovered)

    def test_new_window_can_reconcile_uncertain_restore_and_then_set(self):
        self.assertEqual(self.settings(), 0)
        def uncertain(args):
            self.store_settings(args)
            return 1, {"sent": None}
        self.answers["session-settings"] = uncertain
        self.assertEqual(self.settings("restore"), 1)
        r = self.output()["request"]
        self.w.once_update(r, dispatchedAt=time.time() - 10000, until=time.time() - 10000)
        old = self.holder
        self.end += 60
        self.holder = bound_holder(self.end + self.w.CLEANUP_S)
        self.lease = FakeLease(self.holder, self.end + 30)
        self.assertEqual(self.settings("restore"), 0)
        self.assertFalse(self.w.pr2_state()["settings"][old]["dirty"])
        self.assertEqual(self.w.pr2_state()["settings"][old]["last"], self.original)
        self.answers["session-settings"] = self.store_settings
        self.assertEqual(self.settings(), 0)
        self.assertEqual(len(self.calls), 3)

    def test_new_window_can_restore_leftovers_without_replacing_the_original(self):
        self.assertEqual(self.settings(), 0)
        old = self.holder
        self.end += 60
        self.holder = bound_holder(self.end + self.w.CLEANUP_S)
        self.lease = FakeLease(self.holder, self.end + 30)
        self.assertEqual(self.settings(), 2)
        self.answers["session-settings"] = (0, {"sent": True, "status": 200, "accepted": True})
        self.db.on_read = lambda name, p: self.db.settings.update({K4: self.original}) if (
            name == "session_settings" and len(self.calls) == 2) else None
        self.assertEqual(self.settings("restore"), 0)
        self.assertFalse(self.w.pr2_state()["settings"][old]["dirty"])

    def test_journal_rejects_malformed_records_before_any_new_dispatch(self):
        self.assertEqual(self.settings(), 0)
        good = self.w.read_state()
        key = self.emitted[-1]["operationId"]
        path = Path(self.state, self.w.STATE_FILE)
        for field, value in (("body", {"graceSeconds": SECRET, "suspendedCap": None}), ("sentCount", 2),
                             ("httpCode", SECRET), ("jobId", W1), ("installationId", K3), ("operationId", OP1)):
            broken = copy.deepcopy(good)
            broken["pr2"]["requests"][key][field] = value
            path.write_text(json.dumps(broken))
            with self.assertRaises(SystemExit) as cm:
                self.w.read_state()
            self.assertNotIn(SECRET, str(cm.exception))
        path.write_text(json.dumps(good))
        self.assertEqual(len(self.calls), 1)

    def test_clock_step_cannot_hide_an_uncertain_write_behind_an_older_acceptance(self):
        self.assertEqual(self.settings(), 0)
        with mock.patch.object(self.w.time, "time", return_value=time.time() - 10):
            self.answers["session-settings"] = (1, {"sent": None})
            self.assertEqual(self.settings(grace="200"), 1)
        self.assertEqual(self.settings(grace="300"), 7)
        self.assertEqual(len(self.calls), 2)


class PR2Cap(TwoB):
    def cap(self, seconds="1", session=S):
        return self.main("session-cap", "ailab-k8s-4", session, "--seconds", seconds)

    def test_owned_cap_is_lowered_once_then_read_back(self):
        self.snaps = [running_snap(), running_snap(), mutated(running_snap(), ("session", "sessionCapSeconds"), "1.000000")]
        self.assertEqual(self.cap(), 0)
        out = self.emitted[-1]
        self.assertEqual(set(out), _HEAD | {"operationId", "request", "sent", "accepted", "status", "error", "outcome",
                                          "done", "sessionId", "seconds", "readBack", "session", "accounting"})
        self.assertEqual((out["sent"], out["accepted"], out["readBack"], out["seconds"]), (True, True, True, 1))
        self.assertEqual(out["request"]["body"], {"seconds": 1})
        self.assertEqual(self.cap(), 0)
        self.assertEqual(len(self.calls), 1)

    def test_cap_ownership_limits_and_readback_mismatch(self):
        for seconds in ("0", "-1", "9007199254740992", "3601"):
            self.assertEqual(self.cap(seconds), 2)
        self.snaps = [mixed(running_snap())]
        self.assertEqual(self.cap(), 2)
        self.assertEqual(self.calls, [])
        self.snaps = [running_snap()]
        self.assertEqual(self.cap(), 1)
        self.assertEqual(self.emitted[-1]["error"], "read-back-mismatch")

    def test_cap_uncertainty_never_resends_or_changes_body(self):
        self.answers["session-cap"] = (1, {"sent": True, "status": 503, "error": SECRET})
        self.assertEqual(self.cap(), 1)
        self.assertEqual(self.cap(), 7)
        self.assertEqual(self.cap("2"), 2)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(SECRET, json.dumps(self.emitted))

    def test_cap_off_switch_refusal(self):
        self.answers["session-cap"] = (1, {"sent": True, "status": 409, "error": {"code": "durable_start_unavailable"}})
        self.assertEqual(self.cap(), 1)
        self.assertFalse(self.emitted[-1]["accepted"])
        self.assertEqual(self.emitted[-1]["error"], {"code": "durable_start_unavailable"})


class PR2Probes(ResumeCase):
    def probe(self, op="resume-probe", code="session_state_conflict", slot="1", interval="900"):
        args = (S, "--restore-from", W1, "--preview", self.path, "--expect-code", code) if op == "resume-probe" else ()
        return self.main(op, "ailab-k8s-4", *args, "--slot", slot, "--capture-interval-s", interval)

    def seed_resume_names(self, count, inst=K4, session=S, slot=1):
        template = State().full_state()["resumes"][REF]["attempts"][0]
        attempts = []
        for n in range(1, count + 1):
            a = copy.deepcopy(template)
            a.update(n=n, operationId=str(self.w.uuid.uuid4()), name=f"pw-web-s{slot:02d}-a{n}",
                     holder=bound_holder(time.time() - 600, inst[:8]), status="refused",
                     firstResponse={"status": 409, "code": "session_state_conflict"}, jobId=None, workerId=None)
            a["body"].update(operationId=a["operationId"], name=a["name"], sessionId=session,
                             slot=self.t.slot_name(inst, slot))
            attempts.append(a)
        self.w.update_state(lambda d: d["resumes"].__setitem__(self.w.session_ref(inst, session),
                                                            {"attempts": attempts}))

    def seed_probe_name(self, n, inst=K4, holder=None, status="refused", slot=1):
        win = self.w.Window(holder or self.holder, "ailab-k8s-4" if inst == K4 else "ailab-k8s-3", inst, self.end)
        body = dict(operationId=str(self.w.uuid.uuid4()), name=f"pw-web-s{slot:02d}-a{n}", channelId=self.t.CHANNEL,
                    slot=self.t.slot_name(inst, slot), captureIntervalSeconds=900)
        r = self.w.once_request(win, "add-capacity-probe", body, expect="slot_busy")
        return self.w.once_update(r, status=status, sentCount=1, until=time.time() - 600,
                                 dispatchedAt=time.time() - 700,
                                 firstResponse={"status": 409, "code": "slot_busy"} if status == "refused" else None,
                                 httpStatus=409 if status == "refused" else None,
                                 httpCode="slot_busy" if status == "refused" else None)

    def test_probe_names_ignore_other_installations_and_finished_windows(self):
        for inst in (K3, K4):
            for status in ("refused", "uncertain"):
                with self.subTest(inst=inst, status=status):
                    self.setUp()
                    old = bound_holder(time.time() - 600, inst[:8])
                    self.seed_probe_name(99, inst=inst, holder=old, status=status)
                    self.answers["add-agent"] = (1, {"sent": True, "status": 409,
                                                    "error": {"code": "session_state_conflict"}})
                    self.assertEqual(self.probe(), 0)
                    self.assertEqual(self.emitted[-1]["name"], "pw-web-s01-a1")
                    self.assertEqual(len(self.calls), 1)

    def test_probe_names_ignore_foreign_and_finished_session_attempts(self):
        for inst, snap in ((K3, suspended_snap()), (K4, purged_snap()), (K4, None)):
            with self.subTest(inst=inst, missing=snap is None):
                self.setUp()
                self.seed_resume_names(99, inst=inst, session=S2)
                self.db.sessions[(inst, S2)] = [as_session(snap, S2, inst=inst) if snap else None]
                self.answers["add-agent"] = (1, {"sent": True, "status": 409,
                                                "error": {"code": "session_state_conflict"}})
                self.assertEqual(self.probe(), 0)
                self.assertEqual(self.emitted[-1]["name"], "pw-web-s01-a1")

    def test_probe_names_include_live_and_held_session_attempts(self):
        for snap, window_n in ((running_snap(), 2), (suspended_snap(), 7),
                               (mutated(purged_snap(), ("session", "carrier"), CAR), 2)):
            with self.subTest(state=snap["session"]["state"]):
                self.setUp()
                self.seed_resume_names(3, session=S2)
                self.db.sessions[S2] = [as_session(snap, S2)]
                self.seed_resume_names(99, session=S, slot=2)
                self.seed_probe_name(window_n)
                self.seed_probe_name(99, slot=2)
                self.answers["add-agent"] = (1, {"sent": True, "status": 409,
                                                "error": {"code": "session_state_conflict"}})
                self.assertEqual(self.probe(), 0)
                self.assertEqual(self.emitted[-1]["name"], f"pw-web-s01-a{max(3, window_n) + 1}")

    def test_probe_names_refuse_active_set_exhaustion(self):
        for source in ("session", "window"):
            with self.subTest(source=source):
                self.setUp()
                if source == "session":
                    self.seed_resume_names(99)
                else:
                    for n in range(1, 100):
                        self.seed_probe_name(n)
                before = self.w.read_state()
                self.assertEqual(self.probe(), 2)
                self.assertEqual(self.emitted[-1]["error"], "local-refusal")
                self.assertEqual(self.calls, [])
                self.assertEqual(self.w.read_state(), before)

    def test_journaled_probe_reuses_name_even_after_active_set_is_exhausted(self):
        self.answers["add-agent"] = (1, {"sent": True, "status": 409, "error": {"code": "session_state_conflict"}})
        self.assertEqual(self.probe(), 0)
        first = self.emitted[-1]
        self.seed_resume_names(99)
        self.db.fail["candidates"] = True  # reuse needs no fresh allocation, even if enumeration is unavailable
        self.assertEqual(self.probe(), 0)
        self.assertEqual((self.emitted[-1]["name"], self.emitted[-1]["operationId"]),
                         (first["name"], first["operationId"]))
        self.assertEqual(self.probe(interval="901"), 2)
        self.assertEqual(self.probe(code="session_cap_reached"), 2)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.w.pr2_state()["requests"]), 1)

    def test_probe_names_refuse_when_active_sessions_cannot_be_read(self):
        self.db.fail["candidates"] = True
        self.assertEqual(self.probe(), 2)
        self.assertEqual(self.emitted[-1]["error"], "local-refusal")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.w.pr2_state()["requests"], {})

    def test_each_probe_reports_expected_refusal_and_never_resends(self):
        for op, code in (("resume-probe", "session_state_conflict"), ("resume-probe", "session_cap_reached"),
                         ("add-capacity-probe", "slot_busy")):
            self.setUp()
            self.snaps = [mutated(suspended_snap(), ("session", "state"), "deleting")]
            self.answers["add-agent"] = (1, {"sent": True, "status": 409, "error": {"code": code, "message": SECRET}})
            self.assertEqual(self.probe(op, code), 0)
            out = self.emitted[-1]
            self.assertEqual(set(out), _HEAD | {"operationId", "request", "sent", "accepted", "status", "error", "outcome",
                "done", "sessionId", "expectCode", "actualCode", "expectedRefusal", "name", "slot", "jobId", "workerId"})
            self.assertEqual((out["status"], out["actualCode"], out["expectedRefusal"]), (409, code, True))
            self.assertEqual(out["request"]["sentCount"], 1)
            self.assertNotIn(SECRET, json.dumps(out))
            self.assertEqual(self.arg(self.calls[0], "--wait-s"), "0")
            if op == "add-capacity-probe":
                self.assertNotIn("sessionId", out["request"]["body"])
                self.assertNotIn("restoreFrom", out["request"]["body"])
                self.assertNotEqual(out["name"], "pw-web-s01")
            self.assertEqual(self.probe(op, code), 0)
            self.assertEqual(len(self.calls), 1)

    def test_each_unexpected_acceptance_is_loud_and_owned(self):
        for op in ("resume-probe", "add-capacity-probe"):
            self.setUp()
            def accepted(args):
                r = next(iter(self.w.pr2_state()["requests"].values()))
                self.db.jobs = [{"operationId": r["operationId"], "id": J2, "workerId": W2, "byAdmin": True,
                                 "installationId": K4, "sessionId": S, "state": "queued"}]
                return 0, {"sent": True, "status": 202, "sentBody": r["body"], "job": self.job}
            self.answers["add-agent"] = accepted
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(self.probe(op), 1)
            out = self.emitted[-1]
            self.assertEqual((out["accepted"], out["outcome"], out["expectedRefusal"]), (True, "unexpected-acceptance", False))
            self.assertIn("UNEXPECTED ACCEPTANCE", stderr.getvalue())
            self.assertIn(S, self.w.read_state()["windowSessions"][self.holder])
            self.assertEqual(out["workerId"], W2)
            self.assertEqual(self.probe(op), 1)
            self.assertEqual(len(self.calls), 1)

    def test_coded_refusal_with_a_committed_job_is_unexpected_acceptance(self):
        def late(args):
            self.db.jobs = [{"operationId": self.arg(args, "--operation-id"), "id": J2, "workerId": W2,
                             "byAdmin": True, "installationId": K4, "sessionId": S, "state": "failed"}]
            return 1, {"sent": True, "status": 409, "error": {"code": "worker_limit"}}
        self.answers["add-agent"] = late
        self.assertEqual(self.probe(), 1)
        self.assertEqual(self.emitted[-1]["outcome"], "unexpected-acceptance")

    def test_probe_invalid_and_foreign_preview_never_send(self):
        self.assertEqual(self.probe(code=SECRET), 2)
        self.assertEqual(self.probe(slot="5"), 2)
        self.assertEqual(self.probe("add-capacity-probe", slot="0"), 2)
        self.snaps = [mixed(suspended_snap())]
        self.assertEqual(self.probe(), 2)
        self.snaps = [suspended_snap()]
        Path(self.path).write_text(json.dumps(dict(self.view, workerId=W2)))
        self.assertEqual(self.probe(), 2)
        self.assertEqual(self.calls, [])

    def test_each_uncertain_probe_never_resends(self):
        for op in ("resume-probe", "add-capacity-probe"):
            self.setUp()
            self.answers["add-agent"] = (1, {"sent": True, "error": SECRET})
            self.assertEqual(self.probe(op), 1)
            self.assertEqual(self.probe(op), 7)
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn(SECRET, json.dumps(self.emitted))

    def test_late_job_resolves_an_uncertain_probe_without_resending(self):
        self.answers["add-agent"] = (1, {"sent": None})
        self.assertEqual(self.probe(), 1)
        r = next(iter(self.w.pr2_state()["requests"].values()))
        self.db.jobs = [{"operationId": r["operationId"], "id": J2, "workerId": W2, "byAdmin": True,
                         "installationId": K4, "sessionId": S, "state": "queued"}]
        self.assertEqual(self.probe(), 1)
        out = self.emitted[-1]
        self.assertEqual((out["sent"], out["accepted"], out["outcome"]), (False, True, "unexpected-acceptance"))
        self.assertEqual(out["jobId"], J2)
        self.assertEqual(len(self.calls), 1)

    def test_unknown_or_wrong_codes_do_not_pass_and_failed_job_reads_are_uncertain(self):
        for code in (SECRET, "slot_busy"):
            self.setUp()
            self.answers["add-agent"] = (1, {"sent": True, "status": 409, "error": {"code": code}})
            self.assertEqual(self.probe(), 1)
            self.assertFalse(self.emitted[-1]["expectedRefusal"])
            self.assertNotIn(SECRET, json.dumps(self.emitted[-1]))
        self.setUp()
        self.db.fail["jobs_by_operation"] = True
        self.answers["add-agent"] = (1, {"sent": True, "status": 409, "error": {"code": "session_state_conflict"}})
        self.assertEqual(self.probe(), 1)
        self.assertEqual(self.emitted[-1]["request"]["status"], "uncertain")


class PR2Call(Quiet):
    def setUp(self):
        super().setUp()
        self.t = load("relay_pr2_call", ROOT / "scripts" / "relay-e2e-call.py")

    def test_strict_settings_and_cap_post_paths_and_bodies(self):
        for session, body, path in ((None, {"graceSeconds": 120, "suspendedCap": None},
                                     f"/api/clusters/environments/{K4}/session-settings"),
                                    (S, {"seconds": 1}, f"/api/clusters/sessions/{S}/cap")):
            c = TwoBCall.Client((200, body))
            rc, out = self.t.session_setting_write(c, K4, body, time.time() + 10, session)
            self.assertEqual((rc, out["accepted"]), (0, True))
            self.assertEqual(c.sent, [("POST", path, body)])
            self.assertNotIn("operationId", c.sent[0][2])

    def test_settings_and_cap_validate_refuse_timeout_and_expire_without_retry(self):
        for session, body in ((None, {"graceSeconds": 120, "suspendedCap": None}), (S, {"seconds": 1})):
            for answer in ((409, {"code": "durable_start_unavailable", "message": SECRET}),
                           (409, {"code": "invalid_suspended_cap", "message": SECRET}),
                           (200, {**body, "extra": SECRET}), TimeoutError(SECRET)):
                c = TwoBCall.Client(answer)
                rc, out = self.t.session_setting_write(c, K4, body, None, session)
                self.assertEqual(rc, 1)
                self.assertEqual(len(c.sent), 1)
                self.assertNotIn(SECRET, json.dumps(out))
            c = TwoBCall.Client((200, body))
            rc, out = self.t.session_setting_write(c, K4, body, time.time() - 1, session)
            self.assertEqual((rc, out["sent"], c.sent), (1, False, []))
        for body in ({"graceSeconds": True, "suspendedCap": None}, {"graceSeconds": 0, "suspendedCap": 16},
                     {"graceSeconds": -1, "suspendedCap": None}):
            with self.assertRaises(ValueError):
                self.t.session_setting_write(TwoBCall.Client(None), K4, body, None)

    def test_new_write_cli_requires_until_before_login_and_dispatches_exact_bodies(self):
        for op, args, body in (("session-settings", ["--grace-seconds", "120", "--suspended-cap", "null"],
                               {"graceSeconds": 120, "suspendedCap": None}),
                              ("session-cap", [S, "--seconds", "1"], {"seconds": 1})):
            for until in (None, time.time() - 10, time.time() + 600):
                fake = mock.Mock(Fail=SystemExit, logout=lambda c: ("no session", True))
                fake.Client.return_value.api.return_value = (200, body)
                self.t._admin_call = lambda: fake
                argv = ["c", "--username", "u", op, "ailab-k8s-4", *args]
                if until is not None:
                    argv += ["--until", str(int(until))]
                with mock.patch("sys.argv", argv), mock.patch("sys.stdin", io.StringIO("test-password\n")), \
                        redirect_stdout(io.StringIO()):
                    if until is None or until < time.time():
                        with self.assertRaises(SystemExit) as cm:
                            self.t.main()
                        self.assertEqual(cm.exception.code, 2)
                        self.assertFalse(fake.login.called)
                        continue
                    self.assertEqual(self.t.main(), 0)
                    fake.login.assert_called_once()
                    self.assertEqual(fake.Client.return_value.api.call_args.args[2], body)


class Digest(Quiet):
    def test_the_tool_digest_covers_both_scripts(self):
        w = load("relay_e2e_window_2b_digest", ROOT / "scripts" / "relay-e2e-window.py")
        h = hashlib.sha256()
        for n in ("relay-e2e-window.py", "relay-e2e-call.py"):
            h.update((ROOT / "scripts" / n).read_bytes())
        self.assertEqual(w.tool_digest(), h.hexdigest()[:12])


if __name__ == "__main__":
    unittest.main()
