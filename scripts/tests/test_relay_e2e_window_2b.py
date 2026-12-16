"""Tests for the acceptance-2b ops of the e2e window (Relay v0.25 durable sessions): scripts/relay-e2e-window.py and
scripts/relay-e2e-call.py. Everything runs against fakes: a scripted session database (the snapshot a READ_SQL
statement returns), a scripted container (`call`), a fake Lease. No cluster, hub, psql or forge is touched."""
import copy
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr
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


class FakeDB:
    """The hub's database behind the tool's OWN psql_read: every READ_SQL statement the tool runs is recognised by its
    text and answered as JSON text, so db_read, the parsing, the enumeration and the predicates are the real ones. The
    enumeration's rows are computed from the same snapshots `session` answers, as the SQL computes both from the same
    tables. `sessions` maps a session id, or (installation, session id), to its snapshots: each `session` read takes the
    next, the last one stays. A pin in `pins` is in its session's snapshot too."""

    def __init__(self, w):
        self.w, self.sessions, self.links, self.jobs, self.pins = w, {}, {}, [], []
        self.orphans, self.fail, self.reads, self.on_read = [], {}, [], None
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
                "workers": len(workers), "adminWorkers": sum(1 for w in workers if w["createdByAdmin"]),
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
            "open run": mutated(suspended_snap(), ("runs", 0, "endedAt"), None),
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
        why = {name: w.native_ready_why_not(snap, att) for name, (snap, att) in cases.items()}
        for name, reason in why.items():
            self.assertIsNotNone(reason, name)
        # each mismatch is refused for ITSELF (by its own check), not by a neighbour's
        self.assertEqual(why["the recorded job id"], "the start job's id is not the one recorded for this attempt")
        self.assertEqual(why["the recorded worker"], "the start job's worker is not the worker recorded for this attempt")
        self.assertEqual(why["the worker's environment"], "the worker's environment is not the session's carrier")
        self.assertEqual(why["the native environment"], "the restore's native environment is not the session's carrier")
        self.assertEqual(why["the source worker"], "the restore's source worker is not this attempt's")
        # the selected archive matching while the ACTUAL source differs is exactly the old either-or accept
        self.assertIn("actual source", w.native_ready_why_not(
            mutated(resumed_snap(OP2), ("restores", 0, "sourceArchiveId"), W2), a))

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
                     "agent_archive_sessions", "worker_environments", "cluster_session_tenant_settings")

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
        w.call = call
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

    def test_a_fresh_request_settles_as_unsent_only_on_explicit_evidence_finding_4(self):
        key = f"suspend/{REF}/{W1}/1"
        for sent, want in ((False, "reserved"), (None, "uncertain"), ("missing", "uncertain")):
            self.w.update_state(lambda d: d["requests"].clear())
            out = {"op": "session-action", "error": "x"}
            self.answers["session-action"] = (1, out if sent == "missing" else dict(out, sent=sent))
            self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
            self.assertEqual(self.record(key)["status"], want, sent)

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

    def test_a_durable_stop_that_answered_ended_is_not_done_while_the_database_says_running(self):
        """Mutation 5, with a wait: the answer's `ended` cannot end the wait."""
        self.answers["stop-agent"] = (0, {"op": "stop-agent", "sent": True, "status": 200, "polled": False,
                                          "agent": {"state": "ended", "leaseLive": False}})
        self.snaps = [running_snap()]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "1"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["outcome"]), (False, "timeout"))
        self.assertEqual(self.record(f"stop/{REF}/{W1}/1")["status"], "accepted")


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
    def test_resume_is_done_only_when_this_attempts_restore_is_native_ready(self):
        """Mutation 12: running is not ready."""
        self.after_send(lambda op: dict(mutated(resumed_snap(op), ("restores", 0, "nativeState"), "preparing"),
                                        observedAt="2026-12-16T10:01:00.000000Z"))
        self.assertEqual(self.resume(wait="1", ready="1"), 1)
        self.assertOutput("resume", done=False, outcome="timeout", jobState="running", nativeState="preparing",
                          jobRunningAt="2026-12-16T10:01:00.000000Z", nativeReadyAt=None,
                          nativeReadyWhyNot="native state preparing")
        self.assertEqual(self.attempts()[0]["status"], "accepted")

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
        self.assertEqual(self.attempts()[0]["status"], "accepted")
        self.assertEqual((len(self.calls), len(self.attempts())), (n, 1))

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
                w.attempt_update(REF, 1,**{k: first[k] for k in w.DISPATCH_FIELDS})
            self.db.jobs, self.db.fail = [], {}
            self.answers["add-agent"] = self.add_answer
            self.assertEqual(self.resume(), 1)
        a = self.attempts()
        self.assertEqual([x["status"] for x in a], ["lost", "accepted"])
        self.assertEqual([x["name"] for x in a], ["pw-web-s01-a1", "pw-web-s01-a2"])
        self.assertEqual(len({x["operationId"] for x in a}), 2)


class Round2(ResumeCase):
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

    def during_credentials(self, change):
        """Another administrator acts while this host fetches its credentials (OpenBao, seconds): after every check that
        came before them."""
        real = self.w.admin_creds
        self.w.admin_creds = lambda: (change(), real())[1]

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
        other = "a7777777-7777-4777-8777-777777777777"  # a later final: another archive, everything else as before
        moved = suspended_snap()
        moved["session"]["finalArchiveId"] = moved["final"]["id"] = moved["archives"][0]["id"] = other
        moved["pins"][0]["archiveId"] = other
        self.assertIsNone(self.w.suspended_why_not(moved))
        changes = {"another account's job": mixed(suspended_snap()), "another final archive": moved,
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
        for want in ("running", "suspended", "deleted"):
            self.snaps = [suspended_snap(), theirs]
            if want == "suspended":
                self.snaps = [running_snap(), theirs]
            reads = self.reads
            self.assertEqual(self.main("session", "ailab-k8s-4", S, "--wait-for", want, "--wait-s", "5"), 1, want)
            out = self.assertOutput("session", owned=False, reached=False, waitFor=want, session=None, accounting=None)
            self.assertEqual(self.reads, reads + 2)  # it stopped at the first snapshot that was not ours
            for foreign in (W2, J2, "b3333333-3333-4333-8333-333333333333", "f3333333-3333-4333-8333-333333333333"):
                self.assertNotIn(foreign, json.dumps(out), want)
        self.snaps = sending(running_snap(), theirs)  # and the wait of a write
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 1)
        out = self.assertOutput("suspend", outcome="not-ours", session=None, done=False)
        self.assertNotIn(W2, json.dumps(out))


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

    def test_a_late_admission_is_found_by_the_rescan_and_deleted_finding_2(self):
        """A start job that committed after the first scan: a session with a job and NO worker yet."""
        late = self.late_session()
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

    def late_session(self):
        """A session an interrupted Add committed: a start job, and no worker (its approval was refused)."""
        late = as_session(mutated(running_snap(), ("session", "state"), "starting"), S2, SLOT2)
        late.update(workers=[], runs=[], purge=zero_purge())
        late["session"].update(carrier=None, currentWorkerId=None)
        late["jobs"][0].update(workerId=None, state="queued")
        return late

    def test_an_add_that_commits_until_the_admins_revoke_is_found_after_it_finding_18(self):
        """The hub holds the membership row until an admin transaction commits, so the revoke waits for an interrupted
        Add: whatever it left is there once the revoke is confirmed, and only then is "nothing left" true."""
        for name, commit, owned_, problems in (
                ("an owned one", lambda: self.db.sessions.update({S2: [self.late_session()]}), [S2], []),
                ("a mixed one", lambda: self.db.sessions.update({S2: [mixed(self.late_session())]}), [], ["mixed"]),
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

    def test_a_deleted_session_with_anything_left_is_not_done_finding_3(self):
        """The full predicate decides in close too: each ledger alone, with the worker retired and the state deleted."""
        for key in LEDGERS:
            self.setUp()
            self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 10
            self.snaps = [mutated(purged_snap(), ("purge", key), 1)]
            self.assertEqual(self.close(), 1, key)
            self.assertEqual(self.report["sessions"]["notPurged"], [S], key)
            self.assertEqual(self.calls, [], key)  # a Delete of a Deleted session does nothing: only watched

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

    def test_a_deleted_but_unpurged_session_is_never_counted_purged(self):
        """Mutation 2: revoke/UNDONE or the state alone is not the purge."""
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "deleted")]
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [S])

    def test_a_pin_is_never_released_without_the_flag(self):
        """Mutation 3."""
        self.db.pins = [dict(self.OWN_PIN)]
        self.snaps = sending(suspended_snap(), purged_snap())
        self.close()
        self.assertEqual(self.calls_of("unpin"), [])
        self.assertNotIn("own_pins", self.db.reads)
        self.assertIsNone(self.report["sessions"]["pins"])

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

    def test_open_refuses_a_deleted_session_with_anything_left_finding_3(self):
        for key in LEDGERS:
            self.snaps = [mutated(purged_snap(), ("purge", key), 1)]
            self.refused(key)
        for at in (("session", "carrier"), ("session", "finalArchiveId")):
            self.snaps = [mutated(purged_snap(), at, CAR)]
            self.refused(at)

    def test_open_refuses_when_the_sessions_cannot_be_read(self):
        self.snaps = [purged_snap()]
        self.db.fail = {"candidates": True}
        self.refused()


if __name__ == "__main__":
    unittest.main()
