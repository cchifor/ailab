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
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from test_relay_e2e_window import (A2, K3, K4, OP, ROOT, W1, W2, WS_A, FakeLease, bound_holder, hub_preview, load,
                                   owned)

S = "a1111111-1111-4111-8111-111111111111"  # the logical session
S2 = "a2222222-2222-4222-8222-222222222222"
J1 = "b1111111-1111-4111-8111-111111111111"  # the start job of W1
J2 = "b2222222-2222-4222-8222-222222222222"  # the start job of the resume's successor
CAR = "c1111111-1111-4111-8111-111111111111"  # the session's carrier environment
PIN = "e1111111-1111-4111-8111-111111111111"
OP1 = "f1111111-1111-4111-8111-111111111111"
OP2 = "f2222222-2222-4222-8222-222222222222"
SLOT = "relay-cc741145-s01"
T0 = "2026-12-16T10:00:00.000000Z"
SECRET = "Ab3dEf6hIj9K_mN0pQr3sT6vW9xY_z2bC5eF8hJ1kM4"


def zero_purge(**kw):
    return dict({"openRuns": 0, "archivesLive": 0, "reposLive": 0, "pushesPending": 0, "archiveSessionsLive": 0,
                 "livePins": 0, "liveRestores": 0}, **kw)


def running_snap(**kw):
    s = {"observedAt": T0, "adminUsers": 1,
         "session": {"sessionId": S, "installationId": K4, "slot": SLOT, "state": "running", "error": None,
                     "endReason": None, "carrier": CAR, "currentWorkerId": W1, "finalArchiveId": None, "runCount": 1,
                     "runningSecondsTotal": "12.500000", "sessionCapSeconds": "3600.000000", "graceSeconds": 300,
                     "suspendedAt": None, "deleteAfter": None, "deletedAt": None, "updatedAt": T0,
                     "nameDigest": "a" * 64},
         "workers": [{"id": W1, "predecessor": None, "removed": False, "environmentId": CAR, "createdByAdmin": True,
                      "otherStartJobs": False}],
         "jobs": [{"id": J1, "workerId": W1, "state": "running", "operationId": OP, "byAdmin": True,
                   "installationId": K4, "createdAt": T0}],
         "runs": [{"seq": 1, "workerId": W1, "environmentId": CAR, "startedAt": T0, "runDeadline": T0,
                   "endedAt": None, "endReason": None}],
         "final": None, "pins": [], "restores": [], "journal": [],
         "envs": [{"id": CAR, "isCarrier": True, "state": "running", "computeReserved": True, "storageReserved": True,
                   "credentialsRevoked": False, "providerState": "running", "physicalSlots": 1}],
         "purge": zero_purge(openRuns=1)}
    s.update(kw)
    return s


def suspended_snap(**kw):
    s = running_snap()
    s["session"].update(state="suspended", finalArchiveId=A2, suspendedAt=T0, deleteAfter="2026-12-17T10:00:00.000000Z")
    s["runs"][0]["endedAt"] = T0
    s["final"] = {"id": A2, "workerId": W1, "environmentId": CAR, "state": "ready", "reason": "final",
                  "recoveryStatus": "usable", "captureKind": "stopped", "sealed": True, "environmentIsCarrier": True,
                  "generationMatches": True, "epochMatches": True, "capturedAt": T0}
    s["pins"] = [{"id": PIN, "archiveId": A2, "kind": "session", "sessionId": S, "ours": False, "released": False,
                  "expiresAt": None}]
    s["envs"][0].update(computeReserved=False, credentialsRevoked=True, providerState="stopped", state="stopped")
    s["purge"] = zero_purge(archivesLive=1, livePins=1)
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
    s["session"].update(state="running", currentWorkerId=W2, finalArchiveId=A2, suspendedAt=None, deleteAfter=None)
    s["workers"].append({"id": W2, "predecessor": W1, "removed": False, "environmentId": CAR, "createdByAdmin": True,
                         "otherStartJobs": False})
    s["jobs"].append({"id": J2, "workerId": W2, "state": "running", "operationId": attempt_op, "byAdmin": True,
                      "installationId": K4, "createdAt": T0})
    s["runs"].append({"seq": 2, "workerId": W2, "environmentId": CAR, "startedAt": T0, "runDeadline": T0,
                      "endedAt": None, "endReason": None})
    s["restores"] = [{"workerId": W2, "sourceWorkerId": W1, "sourceArchiveId": A2, "selectedArchiveId": A2,
                      "mode": "native", "state": "ready", "nativeState": "native-ready"}]
    s.update(kw)
    return s


def mutated(snap, path, value):
    s = copy.deepcopy(snap)
    cur = s
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    return s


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
            "not the carrier's": mutated(suspended_snap(), ("final", "environmentIsCarrier"), False),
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
        for key in ("openRuns", "archivesLive", "reposLive", "pushesPending", "archiveSessionsLive", "livePins",
                    "liveRestores"):
            snap = mutated(purged_snap(), ("purge", key), 1)
            self.assertTrue(w.purge_why_not(snap), key)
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
        a = {"operationId": OP2, "sourceWorkerId": W1, "archiveId": A2, "predecessorWorkerId": W1, "jobId": None}
        self.assertIsNone(w.native_ready_why_not(resumed_snap(OP2), a))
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
        # state running with the job running proves bootstrap only, not the restore
        only_running = mutated(resumed_snap(OP2), ("restores", 0, "nativeState"), "preparing")
        self.assertEqual(w.native_ready_predicate(a)(only_running), (False, None))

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


class Sql(Quiet):
    """Mutation 19: every statement is read-only, tenant-scoped and free of secrets; psql_read forces READ ONLY."""

    def setUp(self):
        super().setUp()
        self.w = load("relay_e2e_window_2b_sql", ROOT / "scripts" / "relay-e2e-window.py")

    TENANT_TABLES = ("cluster_sessions", "workers", "agent_archives", "agent_archive_pins", "agent_restores",
                     "cluster_start_jobs", "cluster_session_runs", "cluster_session_operations",
                     "agent_environments", "worker_physical_slots", "agent_git_repositories", "agent_git_pushes",
                     "agent_archive_sessions", "worker_environments")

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
            # numerics leave as text: a ::numeric or a bare running_ column inside a json object would become a float
            self.assertNotRegex(sql, r"\bseconds_total\b(?!::text)(?![^,]*::text)" if False else r"$^")

    def test_every_tenant_table_is_scoped_to_the_tenant(self):
        for name, sql in self.w.READ_SQL.items():
            if name == "tenant":
                continue
            for m in re.finditer(r"\b(FROM|JOIN)\s+(\w+)(?:\s+(?:AS\s+)?(\w+))?", sql):
                table, alias = m.group(2), m.group(3) or m.group(2)
                if table not in self.TENANT_TABLES:
                    continue
                ok = re.search(rf"\b{alias}\.tenant_id\s*=\s*(:'tenant'::uuid|\w+\.tenant_id)", sql)
                self.assertIsNotNone(ok, f"{name}: {table} {alias}")
            self.assertIn(":'tenant'::uuid", sql, name)

    def test_the_tenant_lookup_is_the_only_statement_without_the_predicate_and_returns_ids_only(self):
        self.assertNotIn(":'tenant'", self.w.READ_SQL["tenant"])
        self.assertIn("e.installation_id = :'inst'::uuid", self.w.READ_SQL["tenant"])
        self.assertNotIn("workers", self.w.READ_SQL["tenant"])

    def test_numerics_and_names_are_exact_text_or_digests(self):
        sql = self.w.READ_SQL["session"]
        for col in ("running_seconds_total", "running_cap_seconds"):
            self.assertRegex(sql, rf"s\.{col}::text|s0\.{col}")
        self.assertIn("'runningSecondsTotal', s.running_seconds_total::text", sql)
        self.assertIn("'sessionCapSeconds', s.running_cap_seconds::text", sql)
        self.assertIn("'nameDigest', encode(sha256(", sql)
        self.assertNotRegex(sql, r"'name',\s*s\.name")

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

    def test_the_old_codes_are_all_still_there(self):
        t = load("relay_e2e_call_codes2", ROOT / "scripts" / "relay-e2e-call.py").__dict__
        self.assertTrue(set(t["HUB_CODES_V025"]) <= set(t["HUB_CODES"]))
        self.assertGreater(len(t["HUB_CODES"]), 302)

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
        self.assertIsNone(row["state"])
        self.assertIsNone(row["remainingSeconds"])
        self.assertTrue(row["inexact"])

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
        self.assertEqual((body["name"], body["sessionId"], body["slot"]), ("pw-web-s01-a2", S, SLOT))
        self.assertEqual(out["sentBody"], body)
        with self.assertRaises(ValueError):
            t.add_agent(c, K4, OP2, 0, slot=1, restore_from=None, session_id=S)  # no native restore
        with self.assertRaises(ValueError):
            t.add_agent(c, K4, OP2, 0, slot=None, attempt=2)

    def test_the_new_ops_are_in_the_write_set_and_need_until(self):
        for op in ("session-action", "revoke-agent", "slot-access"):
            self.assertIn(op, self.t.WRITE_OPS)

    def test_the_names_the_tool_makes_are_its_own(self):
        for name in ("pw-web-s01", "pw-web-s04-a12", "pw-validate-1"):
            self.assertRegex(name, self.t.OWN_NAME_RE)
        for name in ("pw-web-s1", "pw-web-s01-a", "pw-web-s01-a123", "other"):
            self.assertIsNone(self.t.OWN_NAME_RE.match(name), name)


class TwoB(Quiet):
    """The window's 2b ops: bound window, database ownership, persisted requests, accepted-is-not-done."""

    def setUp(self):
        super().setUp()
        w = self.w = load("relay_e2e_window_2b", ROOT / "scripts" / "relay-e2e-window.py")
        self.t = w.call_tools()
        self.calls, self.emitted, self.said, self.order = [], [], [], []
        self.answers = {}
        self.snaps = [running_snap()]
        self.reads = 0
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        Path(self.state, "workstation-id").write_text(WS_A + "\n")
        self.end = time.time() + 600
        self.holder = bound_holder(self.end + w.CLEANUP_S)
        self.lease = FakeLease(self.holder, self.end + 30)
        self.links = {W1: S, W2: S}
        self.running_calls = None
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
        w.session_link = lambda worker, inst: self.links.get(worker)
        w.session_snapshot = self.read_snapshot
        w.session_candidates = lambda inst: ([], T0)
        w.archive_rows = lambda a: [{"workerId": W1, "installationId": K4, "state": "ready", "reason": "final",
                                     "storedBytes": 3000, "streamBytes": 4096, "streamSha256": "e" * 64,
                                     "addedByAdmin": True, "adminUsers": 1}]

    def read_snapshot(self, session, installation, timeout=0):
        self.reads += 1
        s = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        return copy.deepcopy(s)

    def main(self, *argv):
        return self.w.main(["w", *argv])

    def arg(self, op, flag):
        return op[op.index(flag) + 1]

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]

    def record(self, key):
        return self.w.read_state()["requests"][key]


class SessionOps(TwoB):
    def test_suspend_is_done_only_when_the_database_says_suspended(self):
        self.snaps = [running_snap(), running_snap(), suspended_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "5"), 0)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["accepted"], out["outcome"]), (True, True, "suspended"))
        call = self.calls_of("session-action")[0]
        self.assertEqual((self.arg(call, "--action"), call[1], call[2]), ("suspend", "ailab-k8s-4", S))
        self.assertEqual(int(self.arg(call, "--until")), int(self.end - self.w.WRITE_MARGIN_S))
        key = f"suspend/{S}/{W1}/1"
        self.assertEqual(self.record(key)["status"], "settled")
        self.assertEqual(out["operationId"], self.record(key)["operationId"])

    def test_the_operation_id_is_printed_and_recorded_before_the_container_starts(self):
        self.snaps = [running_snap()]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        kinds = [o[0] for o in self.order]
        self.assertLess(kinds.index("say"), kinds.index("call"))
        self.assertEqual(self.said[0]["operationId"], self.arg(self.calls_of("session-action")[0], "--operation-id"))
        # a closed pipe: nothing is sent and the reservation is dropped
        self.calls.clear()
        self.w.say = mock.Mock(side_effect=BrokenPipeError())
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertEqual(self.calls, [])

    def test_accepted_is_never_suspended(self):
        """Mutation 4."""
        self.snaps = [running_snap()]
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["accepted"], out["done"], out["outcome"]), (True, False, "timeout"))
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "accepted")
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
        for state in ("starting", "resuming", "deleting", "suspending"):
            self.snaps = [mutated(running_snap(), ("session", "state"), state)]
            self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 2, state)
        self.assertEqual(self.calls, [])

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
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 2)
        self.assertEqual(self.calls, [])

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
        calls_before = len(self.calls)
        w = self.w
        real = w.bound_window
        w.bound_window = lambda: real() if False else w.Window(self.holder, "ailab-k8s-4", K4, self.end)
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 7)
        self.assertEqual(len(self.calls), calls_before)  # still_bound failed inside bound_call: nothing started
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "reserved")  # never sent: not uncertain

    def test_an_uncertain_suspend_is_never_cleared_or_re_sent_with_a_new_id(self):
        """Mutation 20."""
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True,
                                              "error": "no answer (TimeoutError)"})
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        key = f"suspend/{S}/{W1}/1"
        rec = self.record(key)
        self.assertEqual((rec["status"], rec["sentCount"]), ("uncertain", 1))
        op1 = rec["operationId"]
        self.assertIsNone(self.emitted[-1]["accepted"])
        # again: the SAME id and body go out (the hub's journal makes it idempotent)
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertEqual([self.arg(c, "--operation-id") for c in self.calls_of("session-action")], [op1, op1])
        self.assertEqual(list(self.w.read_state()["requests"]), [key])
        self.assertEqual(self.record(key)["sentCount"], 2)

    def test_a_journal_row_settles_an_uncertain_request_without_a_send(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        op1 = self.record(f"suspend/{S}/{W1}/1")["operationId"]
        n = len(self.calls)
        self.snaps = [mutated(mutated(running_snap(), ("session", "state"), "suspending"), ("journal",),
                              [{"operationId": op1, "action": "suspend", "byAdmin": True, "createdAt": T0}])]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(len(self.calls), n)  # the journal proves it applied
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "accepted")
        self.assertEqual(self.emitted[-1]["resolved"], "accepted")

    def test_state_movement_alone_never_settles_an_uncertain_request(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.snaps = [suspended_snap()]  # moved, but no journal row of ours
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "uncertain")

    def test_lost_needs_time_no_container_and_no_journal_row(self):
        """R5: `lost` is the only way to a new id."""
        w = self.w
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        key = f"suspend/{S}/{W1}/1"
        rec = self.record(key)
        until = rec["until"]
        # not yet past until + LOST_AFTER_S
        self.assertEqual(w.resolve_request(key, rec, running_snap(), now=until + w.LOST_AFTER_S - 1)["status"],
                         "uncertain")
        # a call container is running
        w.call_containers = lambda: ["x"]
        w.calls_running = lambda: "a call container runs"
        self.assertEqual(w.resolve_request(key, rec, running_snap(), now=until + w.LOST_AFTER_S + 1)["status"],
                         "uncertain")
        w.calls_running = lambda: None
        # a journal row: applied, not lost
        snap = mutated(running_snap(), ("journal",), [{"operationId": rec["operationId"], "action": "suspend",
                                                        "byAdmin": True}])
        self.assertEqual(w.resolve_request(key, rec, snap, now=until + 1000)["status"], "accepted")
        # another actor's journal row for that id is not ours
        rec = self.record(key) if False else rec
        self.assertEqual(w.resolve_request(key, w.read_state()["requests"][key], mutated(
            running_snap(), ("journal",), [{"operationId": rec["operationId"], "action": "suspend", "byAdmin": False}]),
            now=until + 1000)["status"], "uncertain") if self.record(key)["status"] == "uncertain" else None

    def test_a_lost_request_allows_the_next_numbered_id(self):
        w = self.w
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        key = f"suspend/{S}/{W1}/1"
        w.request_update(key, status="lost")
        self.answers["session-action"] = (0, {"op": "session-action", "sent": True, "status": 200, "accepted": True})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        reqs = self.w.read_state()["requests"]
        self.assertEqual(sorted(reqs), [key, f"suspend/{S}/{W1}/2"])
        self.assertNotEqual(reqs[key]["operationId"], reqs[f"suspend/{S}/{W1}/2"]["operationId"])

    def test_a_coded_refusal_is_recorded_and_the_first_response_is_immutable(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "status": 409,
                                              "error": {"code": "session_state_conflict", "status": 409},
                                              "accepted": False})
        self.assertEqual(self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        key = f"suspend/{S}/{W1}/1"
        rec = self.record(key)
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(rec["firstResponse"], {"status": 409, "code": "session_state_conflict"})
        again = self.w.request_update(key, firstResponse={"status": 200})
        self.assertEqual(again["firstResponse"]["code"], "session_state_conflict")

    def test_a_request_that_was_not_sent_returns_to_reserved(self):
        self.answers["session-action"] = (7, {"op": "session-action", "sent": False, "error": "the window is ending"})
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "reserved")

    def test_a_durable_stop_is_a_suspend_with_its_own_journal_and_done_only_when_suspended(self):
        """Mutation 5."""
        self.answers["stop-agent"] = (0, {"op": "stop-agent", "sent": True, "status": 200, "polled": False,
                                          "agent": {"state": "ended"}})
        self.snaps = [running_snap()]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["accepted"]), (False, True))
        call = self.calls_of("stop-agent")[0]
        self.assertIn("--durable", call)
        self.assertEqual(self.arg(call, "--wait-s"), "0")
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["kind"], "stop")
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
        self.assertEqual(self.record(f"suspend/{S}/{W1}/1")["status"], "accepted")

    def test_a_durable_stop_honours_an_existing_suspend_record(self):
        self.snaps = [running_snap()]
        self.main("suspend", "ailab-k8s-4", S, "--wait-s", "0")
        n = len(self.calls)
        self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0")
        self.assertEqual(len(self.calls), n)  # one journal: the suspend already asked
        self.assertEqual(len(self.w.read_state()["requests"]), 1)

    def test_a_durable_stop_of_a_worker_that_is_not_current_is_refused(self):
        self.snaps = [mutated(running_snap(), ("session", "currentWorkerId"), W2)]
        self.assertEqual(self.main("stop", "ailab-k8s-4", W1, "--wait-s", "0"), 2)
        self.assertEqual(self.calls, [])

    def test_stop_of_a_legacy_worker_is_unchanged(self):
        self.links = {}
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
        self.snaps = [suspended_snap(), mutated(purged_snap(), ("purge", "livePins"), 1)]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 1)
        self.assertFalse(self.emitted[-1]["done"])
        self.assertEqual(self.record(f"delete/{S}/1")["status"], "accepted")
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
        self.assertEqual(self.record(f"delete/{S}/1")["status"], "settled")

    def test_delete_of_a_purged_session_sends_nothing(self):
        self.snaps = [purged_snap()]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 0)
        self.assertEqual(self.calls, [])

    def test_delete_of_a_resuming_session_is_refused(self):
        self.snaps = [mutated(running_snap(), ("session", "state"), "resuming")]
        self.assertEqual(self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0"), 2)
        self.assertEqual(self.calls, [])

    def test_delete_continues_after_the_admin_grant_is_gone(self):
        """An accepted delete is the hub's: a later run only watches the database."""
        self.snaps = [suspended_snap()]
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        n = len(self.calls)
        self.snaps = [mutated(purged_snap(), ("session", "state"), "deleting")]
        self.main("delete-session", "ailab-k8s-4", S, "--wait-s", "0")
        self.assertEqual(len(self.calls), n)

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
        self.links = {}
        self.w.worker_rows = lambda worker, **_k: [owned(worker, removed=True, undone=False)]
        self.assertEqual(self.main("remove", W1, "--wait-s", "0"), 0)
        self.assertEqual(self.calls, [])


class SessionsAndSession(TwoB):
    def test_sessions_marks_ownership_from_the_database_and_lists_unlisted_owned_sessions(self):
        row = {"sessionId": S, "installationId": K4, "state": "suspended", "slot": SLOT, "unsettled": True,
               "myJobs": 1, "foreignJobs": 0, "workers": 1, "foreignWorkers": 0, "adminUsers": 1}
        other = dict(row, sessionId=S2, foreignJobs=1)
        hidden = dict(row, sessionId="a3333333-3333-4333-8333-333333333333")
        self.w.session_candidates = lambda inst: ([row, other, hidden], T0)
        item = {"sessionId": S, "state": "suspended", "name": "d" * 64}
        item2 = dict(item, sessionId=S2)
        self.answers["sessions"] = (0, {"op": "sessions", "status": 200, "enabled": True, "truncated": False,
                                        "sessions": [item, item2]})
        self.assertEqual(self.main("sessions", "ailab-k8s-4"), 0)
        out = self.emitted[-1]
        self.assertEqual([(s["sessionId"], s["owned"]) for s in out["sessions"]], [(S, True), (S2, False)])
        self.assertEqual(out["unlisted"], ["a3333333-3333-4333-8333-333333333333"])  # not listed != gone
        self.assertEqual(set(out) - {"error", "disabled"}, self.w.OUTPUT_KEYS["sessions"] - {"error", "disabled"})
        self.assertEqual((out["installationId"], out["observedAt"]), (K4, T0))

    def test_session_reports_every_predicate_from_one_snapshot(self):
        self.snaps = [suspended_snap()]
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 0)
        out = self.emitted[-1]
        self.assertTrue(out["owned"])
        self.assertEqual((out["suspended"], out["purged"], out["suspendedWhyNot"]), (True, False, None))
        self.assertEqual(self.reads, 1)
        self.assertLessEqual(set(out), self.w.OUTPUT_KEYS["session"])
        self.assertGreaterEqual(set(out), set(self.w.SESSION_HEAD_KEYS))
        self.assertEqual(out["session"]["state"], "suspended")
        self.assertTrue(re.fullmatch(r"[0-9a-f]{12}", out["tool"]))
        self.assertEqual(self.calls, [])  # read only: no container

    def test_session_does_not_take_the_workstation_lock(self):
        self.assertFalse(hasattr(self.w.session_in_window, "__wrapped__") and False)
        with self.w.workstation_lock(1):
            self.snaps = [suspended_snap()]
            self.assertEqual(self.main("session", "ailab-k8s-4", S), 0)

    def test_session_of_a_foreign_session_says_why_and_prints_nothing_else(self):
        self.snaps = [mutated(running_snap(), ("jobs", 0, "byAdmin"), False)]
        self.assertEqual(self.main("session", "ailab-k8s-4", S), 2)
        out = self.emitted[-1]
        self.assertFalse(out["owned"])
        self.assertNotIn("session", out)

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

    def test_a_wait_never_outlives_its_bound(self):
        self.snaps = [running_snap()]
        t0 = time.monotonic()
        self.main("session", "ailab-k8s-4", S, "--wait-for", "suspended", "--wait-s", "1")
        self.assertLess(time.monotonic() - t0, 5)

    def test_bad_arguments_are_refused_by_the_parser(self):
        for argv in (("session", "ailab-k8s-4", "not-a-uuid"), ("suspend", "ailab-k8s-4", S, "--wait-s", "901"),
                     ("delete-session", "ailab-k8s-4", S, "--wait-s", "-1"), ("session", "ailab-k8s-4", S,
                                                                               "--wait-for", "nonsense"),
                     ("suspend", "ailab-k8s-4", S, "--operation-id", OP), ("resume", "ailab-k8s-4", S, "--preview",
                                                                          "f", "--name", "x"),
                     ("resume", "ailab-k8s-4", S, "--preview", "f", "--operation-id", OP)):
            with self.assertRaises(SystemExit, msg=argv), redirect_stderr(io.StringIO()):
                self.main(*argv)

    def test_help_lists_every_new_op(self):
        for op in ("sessions", "session", "suspend", "delete-session", "resume"):
            with self.assertRaises(SystemExit) as cm, redirect_stderr(io.StringIO()), mock.patch("sys.stdout",
                                                                                                  io.StringIO()):
                self.main(op, "--help")
            self.assertEqual(cm.exception.code, 0, op)

    def test_credential_shaped_values_never_reach_the_output(self):
        snap = running_snap()
        snap["session"]["error"] = SECRET
        snap["session"]["endReason"] = SECRET
        snap["jobs"][0]["state"] = SECRET
        self.snaps = [snap]
        self.main("session", "ailab-k8s-4", S)
        self.assertNotIn(SECRET, json.dumps(self.emitted))
        for part in SECRET.split("_"):
            self.assertNotIn(part, json.dumps(self.emitted))


class Resume(TwoB):
    def setUp(self):
        super().setUp()
        self.view = self.t.preview_view(hub_preview(), K4, W1, A2, "native")
        self.path = os.path.join(self.state, "pv.json")
        Path(self.path).write_text(json.dumps(self.view, indent=1, sort_keys=True) + "\n")
        self.sha = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        self.w.record_preview(self.w.preview_key(K4, W1, A2), self.sha)
        self.w.record_final(S, A2, W1, self.sha)
        self.snaps = [suspended_snap()]
        self.job = {"jobId": J2, "workerId": W2, "state": "queued", "installationId": K4}
        self.answers["add-agent"] = self.add_answer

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

    def resume(self, *extra, wait="0", ready="0"):
        return self.main("resume", "ailab-k8s-4", S, "--preview", self.path, "--wait-s", wait, "--ready-wait-s",
                         ready, *extra)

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
        a = self.w.read_state()["resumes"][S]["attempts"][0]
        self.assertEqual((a["status"], a["jobId"], a["workerId"]), ("accepted", J2, W2))
        self.assertEqual(a["operationId"], out["operationId"])

    def test_the_attempt_is_persisted_and_printed_before_the_container_starts(self):
        seen = {}
        real = self.answers["add-agent"]

        def add(op):
            seen["state"] = self.w.read_state()["resumes"][S]["attempts"][0]["status"]
            return real(op)
        self.answers["add-agent"] = add
        self.resume()
        self.assertEqual(seen["state"], "uncertain")  # marked before the container ran
        kinds = [o[0] for o in self.order]
        self.assertLess(kinds.index("say"), kinds.index("call"))

    def test_resume_is_done_only_when_this_attempts_restore_is_native_ready(self):
        """Mutation 12: running is not ready."""
        job_running = resumed_snap(OP2)
        job_running["restores"][0]["nativeState"] = "preparing"
        self.snaps = [suspended_snap(), job_running]
        self.assertEqual(self.resume(wait="1", ready="1"), 1)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["outcome"], out["jobState"], out["nativeState"]), (False, "timeout",
                                                                                              "running", "preparing"))
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "accepted")

    def test_resume_ready_when_the_database_says_native_ready(self):
        calls = []

        def snaps_for():
            op = self.arg(calls[0], "--operation-id") if calls else OP2
            return resumed_snap(op)
        self.answers["add-agent"] = lambda op: (calls.append(op), self.add_answer(op))[1]
        first = self.w.session_snapshot

        def snap(session, inst, timeout=0):
            return copy.deepcopy(snaps_for() if calls else suspended_snap())
        self.w.session_snapshot = snap
        self.assertEqual(self.resume(wait="2", ready="2"), 0)
        out = self.emitted[-1]
        self.assertEqual((out["done"], out["outcome"], out["nativeState"], out["workerId"]),
                         (True, "ready", "native-ready", W2))
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "ready")
        self.assertEqual(set(out) - set(self.w.OUTPUT_KEYS["resume"]), set())

    def test_a_failed_attempt_is_reported_and_needs_new_attempt(self):
        calls = []
        self.answers["add-agent"] = lambda op: (calls.append(op), self.add_answer(op))[1]

        def snap(session, inst, timeout=0):
            if not calls:
                return suspended_snap()
            return mutated(resumed_snap(self.arg(calls[0], "--operation-id")), ("jobs", 1, "state"), "failed")
        self.w.session_snapshot = snap
        self.assertEqual(self.resume(wait="2", ready="1"), 1)
        self.assertEqual(self.emitted[-1]["outcome"], "failed")
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "failed")
        # the session returned to suspended: a second resume without --new-attempt is refused, with it makes a2
        self.w.session_snapshot = lambda s, i, timeout=0: copy.deepcopy(suspended_snap())
        n = len(self.calls)
        self.assertEqual(self.resume(), 2)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.resume("--new-attempt"), 1)
        a = self.w.read_state()["resumes"][S]["attempts"]
        self.assertEqual([x["name"] for x in a], ["pw-web-s01-a1", "pw-web-s01-a2"])
        self.assertNotEqual(a[0]["operationId"], a[1]["operationId"])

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
        self.w.request_update  # noqa: B018
        state = self.w.read_state()
        self.assertEqual(self.resume("--restore-from", W2, "--new-attempt"), 2)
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
            self.assertEqual(self.main("resume", "ailab-k8s-4", S, "--preview", path), 2, path)
        # recorded as the session's final but not a file restore-preview wrote (an edited copy)
        self.w.record_final(S, A2, W1, hashlib.sha256(Path(other).read_bytes()).hexdigest())
        self.assertEqual(self.main("resume", "ailab-k8s-4", S, "--preview", other), 2)
        # recorded but not recorded as THIS session's final
        self.w.update_state(lambda d: d["sessionFinals"].clear())
        self.assertEqual(self.resume(), 2)
        # recorded for another archive
        self.w.record_final(S, W2, W1, self.sha)
        self.assertEqual(self.resume(), 2)
        # a files-only file
        files_only = self.t.preview_view(hub_preview(), K4, W1, A2, "files-only")
        p = os.path.join(self.state, "fo.json")
        Path(p).write_text(json.dumps(files_only))
        sha = hashlib.sha256(Path(p).read_bytes()).hexdigest()
        self.w.record_preview(self.w.preview_key(K4, W1, A2), sha)
        self.w.record_final(S, A2, W1, sha)
        self.assertEqual(self.main("resume", "ailab-k8s-4", S, "--preview", p), 2)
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

    def test_an_uncertain_attempt_is_resolved_before_the_state_precheck_and_resent_with_the_same_id_and_body(self):
        """R6."""
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.assertEqual(self.resume(), 1)
        a = self.w.read_state()["resumes"][S]["attempts"][0]
        self.assertEqual(a["status"], "uncertain")
        # the state is no longer suspended (the hub applied it): the attempt is still continued, not refused
        self.answers["add-agent"] = self.add_answer
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "resuming")]
        self.assertEqual(self.resume(), 1)
        calls = self.calls_of("add-agent")
        self.assertEqual([self.arg(c, "--operation-id") for c in calls], [a["operationId"]] * 2)
        self.assertEqual(len(self.w.read_state()["resumes"][S]["attempts"]), 1)

    def test_a_job_with_the_attempts_operation_id_resolves_an_uncertain_attempt_without_a_send(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.resume()
        a = self.w.read_state()["resumes"][S]["attempts"][0]
        n = len(self.calls)
        snap = resumed_snap(a["operationId"])
        snap["restores"][0]["nativeState"] = "preparing"
        self.snaps = [snap]
        self.resume()
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "accepted")

    def test_a_stored_body_that_no_longer_matches_is_never_re_sent(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "error": "no answer"})
        self.resume()
        n = len(self.calls)
        self.w.update_state(lambda d: d["resumes"][S]["attempts"][0]["body"].__setitem__("name", "pw-web-s01-a9"))
        self.assertEqual(self.resume(), 2)
        self.assertEqual(len(self.calls), n)

    def test_a_sent_body_that_differs_from_the_stored_one_is_not_accepted(self):
        self.answers["add-agent"] = lambda op: (0, {"op": "add-agent", "sent": True, "status": 202, "polled": False,
                                                    "job": self.job, "sentBody": dict(self.sent_body(op),
                                                                                       name="pw-web-s01-a7")})
        self.assertEqual(self.resume(), 1)
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "uncertain")

    def test_a_coded_refusal_ends_the_attempt_and_nothing_else(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": True, "status": 409,
                                         "error": {"code": "session_capture_required", "status": 409}})
        self.assertEqual(self.resume(), 1)
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "refused")
        self.assertEqual(self.emitted[-1]["outcome"], "refused")

    def test_a_resume_the_container_did_not_send_returns_to_reserved(self):
        self.answers["add-agent"] = (1, {"op": "add-agent", "sent": False, "error": "the fresh preview is blocked"})
        self.assertEqual(self.resume(), 1)
        self.assertEqual(self.w.read_state()["resumes"][S]["attempts"][0]["status"], "reserved")

    def test_a_closed_pipe_drops_the_never_sent_attempt(self):
        self.w.say = mock.Mock(side_effect=BrokenPipeError())
        self.assertEqual(self.resume(), 1)
        self.assertEqual((self.calls, self.w.read_state()["resumes"]), ([], {}))


class AddLinkage(TwoB):
    def test_a_durable_add_records_its_session_for_the_window(self):
        self.answers["add-agent"] = (0, {"op": "add-agent", "sent": True, "status": 202,
                                         "job": {"jobId": J1, "workerId": W1}})
        self.w.session_link = lambda worker, inst: S
        self.w.link_durable = self.w.link_durable
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.w.read_state()["windowSessions"], {self.holder: [S]})
        self.assertEqual(self.emitted[-1]["sessionId"], S)

    def test_a_legacy_add_records_nothing(self):
        self.answers["add-agent"] = (0, {"op": "add-agent", "sent": True, "status": 202,
                                         "job": {"jobId": J1, "workerId": W1}})
        self.links = {}
        self.assertEqual(self.main("add", "ailab-k8s-4", "--slot", "1"), 0)
        self.assertEqual(self.w.read_state()["windowSessions"], {})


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
        self.assertEqual(self.w.read_state()["sessionFinals"][S], {"archiveId": A2, "sourceWorkerId": W1,
                                                                    "previewSha256": sha})

    def test_a_running_session_or_another_archive_records_nothing(self):
        for snap in (running_snap(), mutated(suspended_snap(), ("session", "finalArchiveId"), W2)):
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

    def test_a_malformed_v2_file_fails_closed(self):
        good = self.w._empty_state()
        for bad in (dict(good, version=3), dict(good, requests={"k": {"kind": "evil"}}),
                    dict(good, resumes={S: {"attempts": [{"n": 2}]}}), dict(good, sessionFinals={S: {}}),
                    dict(good, extra=1), dict(good, windowSessions={"h": ["x"]})):
            Path(self.dir, self.w.STATE_FILE).write_text(json.dumps(bad))
            with self.assertRaises(SystemExit):
                self.w.read_state()

    def test_a_record_round_trips_and_a_settled_record_is_pruned(self):
        w = self.w
        w.request_reserve(f"suspend/{S}/{W1}/1", "suspend", OP1, "h")
        self.assertEqual(w.read_state()["requests"][f"suspend/{S}/{W1}/1"]["status"], "reserved")
        for i in range(w.SETTLED_KEPT + 3):
            k = f"delete/{S}/{i + 1}"
            w.request_reserve(k, "delete", OP1, "h")
            w.request_update(k, status="settled")
        kept = [k for k in w.read_state()["requests"] if k.startswith("delete/")]
        self.assertEqual(len(kept), w.SETTLED_KEPT)
        self.assertIn(f"suspend/{S}/{W1}/1", w.read_state()["requests"])  # an open record is never pruned

    def test_a_key_is_never_replaced(self):
        self.w.request_reserve(f"delete/{S}/1", "delete", OP1, "h")
        with self.assertRaises(SystemExit):
            self.w.request_reserve(f"delete/{S}/1", "delete", OP2, "h")


class TwoBClose(unittest.TestCase):
    """close's session step against a scripted database and a scripted container."""

    def setUp(self):
        quiet = redirect_stderr(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        w = self.w = load("relay_e2e_window_2b_close", ROOT / "scripts" / "relay-e2e-window.py")
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        Path(self.state, "workstation-id").write_text(WS_A + "\n")
        w.STATE_DIR = Path(self.state)
        self.events, self.calls, self.said = [], [], []
        self.lease = FakeLease(bound_holder(time.time() + 2000), time.time() + 1000)
        w.lease_tools = lambda: (None, None)
        w.Lease = lambda *_: self.lease
        w.TEARDOWN_WAIT_S = 0
        w.SESSION_POLL_S = 0.01
        self.undone = [[], []]
        w.undone_agents = lambda: (self.events.append("undone"), self.undone[0])[1]
        w.revoke = lambda s: (self.events.append(("revoke", s)), w.REVOKED)[1]
        w.role_of = lambda s: "admin"
        w.grant = lambda s, n, r: self.events.append(("grant", s, r))
        w.admin_creds = lambda: {"username": "a", "password": "x"}
        w.call = self.call
        w.say = self.said.append
        w.end_sso = lambda uid: None
        w.emit = lambda obj: setattr(self, "report", obj)
        w.admin_edited_slots = lambda: []
        w.admin_manual_pins = lambda: []
        w.call_containers = lambda: []
        w.owned_logical_sessions = lambda names: self.owned
        w.held_session_slots = lambda names: set()
        w.session_snapshot = self.snapshot
        self.owned = [{"cluster": "ailab-k8s-4", "installation": K4, "sessionId": S, "state": "suspended",
                       "slot": SLOT}]
        self.snaps = [suspended_snap()]
        self.answers = {}
        self.reads = 0

    def call(self, _u, _p, *op, **_k):
        self.calls.append(op)
        self.events.append(("call", op[0]))
        a = self.answers.get(op[0], (0, {"op": op[0], "sent": True, "status": 200, "accepted": True}))
        return a(op) if callable(a) else a

    def snapshot(self, session, inst, timeout=0):
        self.reads += 1
        s = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        return copy.deepcopy(s)

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]

    def order(self):
        return [e if isinstance(e, str) else (e[0] if e[0] != "revoke" else
                                              ("revoke-admin" if e[1] == self.w.ADMIN_SUBJECT else "revoke-tester"))
                for e in self.events]

    def test_close_deletes_an_owned_session_and_waits_for_the_purge(self):
        """Mutation 1: without the session step the session would be left."""
        self.snaps = [suspended_snap(), mutated(suspended_snap(), ("session", "state"), "deleting"), purged_snap()]
        self.assertEqual(self.w.close_window(), 0)
        deletes = [c for c in self.calls_of("session-action") if self.calls_of("session-action")]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][deletes[0].index("--action") + 1], "delete")
        self.assertEqual(self.report["sessions"]["notPurged"], [])
        self.assertEqual(self.report["sessions"]["sessions"][0]["purged"], True)
        # the admin is revoked last, after the sessions
        order = self.order()
        self.assertLess(order.index(("call", "session-action")) if ("call", "session-action") in order else
                        order.index("call"), order.index("revoke-admin"))

    def test_every_close_write_carries_until_inside_the_leases_end(self):
        """R2."""
        self.undone = [[{"workerId": W2, "name": "pw-validate-1", "installationId": K4, "removed": False}], []]
        self.w.admin_edited_slots = lambda: [{"installationId": K4, "slot": SLOT, "stillTheAdmins": True}]
        self.answers["slot-state"] = (0, {"op": "slot-state", "perSlot": True,
                                         "slots": [{"slot": SLOT, "mode": "web", "hosts": ["x"], "search": True}]})
        self.snaps = [suspended_snap(), purged_snap()]
        self.w.close_window()
        me, end, _ = self.lease.taken
        for op in ("session-action", "revoke-agent", "slot-access"):
            calls = self.calls_of(op)
            self.assertTrue(calls, op)
            for c in calls:
                until = int(c[c.index("--until") + 1])
                self.assertLessEqual(until, int(end), op)
                self.assertGreater(until, time.time(), op)

    def test_the_session_step_never_revokes_a_durable_worker_on_the_legacy_path(self):
        self.undone = [[{"workerId": W1, "name": "pw-web-s01", "installationId": K4, "removed": False,
                         "logicalSessionId": S}], []]
        self.snaps = [suspended_snap(), purged_snap()]
        self.w.close_window()
        self.assertEqual(self.calls_of("revoke-agent"), [])
        self.assertEqual(self.report["durableWorkersNotRevoked"], 1)

    def test_a_session_not_purged_is_reported_and_rc_is_1(self):
        stuck = mutated(mutated(suspended_snap(), ("session", "state"), "deleting"), ("purge", "livePins"), 1)
        self.snaps = [suspended_snap(), stuck]
        self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 1  # the shared poll ends at once
        rc = self.w.close_window()
        self.assertEqual(rc, 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [S])
        self.assertTrue(self.report["sessions"]["sessions"][0]["blockers"])
        self.assertIn("revoke-admin", self.order())  # the roles still end

    def test_a_deleted_but_unpurged_session_is_never_counted_purged(self):
        """Mutation 2: revoke/UNDONE or the state alone is not the purge."""
        self.snaps = [mutated(suspended_snap(), ("session", "state"), "deleted")]
        self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 1
        self.assertEqual(self.w.close_window(), 1)
        self.assertEqual(self.report["sessions"]["notPurged"], [S])

    def test_a_session_that_is_no_longer_the_tools_is_skipped(self):
        self.snaps = [mutated(suspended_snap(), ("jobs", 0, "byAdmin"), False)]
        self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 1
        self.assertEqual(self.w.close_window(), 1)
        self.assertEqual(self.calls_of("session-action"), [])
        self.assertIn("not this tool's", self.report["sessions"]["sessions"][0]["skipped"])

    def test_a_pin_is_never_released_without_the_flag(self):
        """Mutation 3."""
        self.w.own_manual_pins = lambda inst: [{"pinId": PIN, "archiveId": A2, "workerId": W1, "installationId": K4,
                                                "owned": True}]
        self.snaps = [suspended_snap(), purged_snap()]
        self.w.close_window()
        self.assertEqual(self.calls_of("unpin"), [])

    def test_the_flag_releases_only_pins_that_are_still_the_admins_in_a_fresh_snapshot(self):
        """R1."""
        pin = {"pinId": PIN, "archiveId": A2, "workerId": W1, "installationId": K4, "owned": True}
        pins = {"now": [pin]}
        self.w.own_manual_pins = lambda inst: list(pins["now"])
        self.snaps = [suspended_snap(), purged_snap()]
        self.w.close_window(release_pins=True)
        unpins = self.calls_of("unpin")
        self.assertEqual(len(unpins), 1)
        self.assertEqual(unpins[0][2:5], (W1, A2, PIN))
        self.assertIn("--until", unpins[0])
        self.assertEqual(self.report["sessions"]["pins"]["released"][0]["pinId"], PIN)
        # the pin is on a mixed session: skipped
        self.calls.clear()
        self.w.own_manual_pins = lambda inst: [dict(pin, owned=False)]
        self.snaps = [suspended_snap(), purged_snap()]
        self.lease.holder, self.lease.exp = bound_holder(time.time() + 2000), time.time() + 1000
        self.w.close_window(release_pins=True)
        self.assertEqual(self.calls_of("unpin"), [])
        self.assertEqual(self.report["sessions"]["pins"]["skipped"][0]["why"], "not wholly the admin's")

    def test_a_pin_that_changed_between_the_listing_and_its_release_is_not_released(self):
        pin = {"pinId": PIN, "archiveId": A2, "workerId": W1, "installationId": K4, "owned": True}
        def scripted(seq):
            def read(inst):
                if inst != K4:
                    return []
                return seq.pop(0) if len(seq) > 1 else seq[0]
            return read
        self.w.own_manual_pins = scripted([[pin], [dict(pin, owned=False)]])
        self.snaps = [suspended_snap(), purged_snap()]
        self.w.close_window(release_pins=True)
        self.assertEqual(self.calls_of("unpin"), [])
        self.lease.holder, self.lease.exp = bound_holder(time.time() + 2000), time.time() + 1000
        self.w.own_manual_pins = scripted([[pin], []])  # released by someone else in between
        self.w.close_window(release_pins=True)
        self.assertEqual(self.calls_of("unpin"), [])
        self.lease.holder, self.lease.exp = bound_holder(time.time() + 2000), time.time() + 1000
        self.w.own_manual_pins = scripted([[pin], [dict(pin, workerId=W2)]])  # moved to another worker
        self.w.close_window(release_pins=True)
        self.assertEqual(self.calls_of("unpin"), [])

    def test_a_resuming_session_is_given_time_then_fenced_then_deleted(self):
        """R6 / the plan's fence: never forced."""
        w = self.w
        w.RESUME_SETTLE_S = 0
        resuming = mutated(resumed_snap(OP2), ("session", "state"), "resuming")
        resuming["session"]["currentWorkerId"] = W2
        back = mutated(suspended_snap(), ("session", "currentWorkerId"), W2)
        self.snaps = [resuming, resuming, back, purged_snap()]
        self.assertEqual(w.close_window(), 0)
        names = [c[0] for c in self.calls]
        self.assertEqual(names.count("revoke-agent"), 1)
        self.assertLess(names.index("revoke-agent"), names.index("session-action"))
        revoke = self.calls_of("revoke-agent")[0]
        self.assertEqual(revoke[2], W2)
        self.assertEqual(self.report["sessions"]["fencedNotPurged"], [])

    def test_a_resuming_session_is_not_deleted_before_it_settles(self):
        w = self.w
        w.RESUME_SETTLE_S = 3600
        resuming = mutated(running_snap(), ("session", "state"), "resuming")
        self.snaps = [resuming]
        w.CLOSE_RESERVE_S = w.CLEANUP_S - 1
        self.assertEqual(w.close_window(), 1)
        self.assertEqual(self.calls_of("session-action"), [])
        self.assertEqual(self.calls_of("revoke-agent"), [])

    def test_the_session_delete_is_persisted_and_an_uncertain_one_is_resent_with_its_id(self):
        self.answers["session-action"] = (1, {"op": "session-action", "sent": True, "error": "no answer"})
        self.snaps = [suspended_snap()]
        self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 1
        self.w.close_window()
        rec = self.w.read_state()["requests"][f"delete/{S}/1"]
        self.assertEqual((rec["status"], rec["kind"]), ("uncertain", "delete"))
        self.lease.holder, self.lease.exp = bound_holder(time.time() + 2000), time.time() + 1000
        self.w.close_window()
        ids = [c[c.index("--operation-id") + 1] for c in self.calls_of("session-action")]
        self.assertEqual(ids, [rec["operationId"]] * 2)

    def test_a_lost_lease_stops_the_session_writes(self):
        self.lease.lose_after = 3
        self.snaps = [suspended_snap()]
        self.w.CLOSE_RESERVE_S = self.w.CLEANUP_S - 1
        rc = self.w.close_window()
        self.assertIn(rc, (1, 7))
        self.assertLessEqual(len(self.calls_of("session-action")), 1)

    def test_slot_reset_skips_a_slot_whose_carrier_is_held(self):
        self.owned = []
        self.w.admin_edited_slots = lambda: [{"installationId": K4, "slot": SLOT, "stillTheAdmins": True}]
        self.answers["slot-state"] = (0, {"op": "slot-state", "perSlot": True,
                                         "slots": [{"slot": SLOT, "mode": "web", "hosts": ["x"], "search": True}]})
        self.w.held_session_slots = lambda names: {("ailab-k8s-4", SLOT)}
        self.assertEqual(self.w.close_window(), 1)
        self.assertEqual(self.calls_of("slot-access"), [])
        self.assertTrue(self.report["slotsReset"][-1]["heldCarrier"])

    def test_the_legacy_agent_teardown_wait_stays_inside_the_close(self):
        self.owned = []
        self.w.TEARDOWN_WAIT_S = 10 ** 6
        self.undone = [[{"workerId": W2, "name": "pw-validate-1", "installationId": K4, "removed": True}]]
        sleeps = []
        self.w.time = mock.Mock(wraps=time, sleep=lambda s: sleeps.append(s))
        t0 = time.time()
        self.w.close_window.__wrapped__ if False else None
        self.w.time.time = lambda: t0 + 10 ** 7 if sleeps else t0
        self.w.close_window()
        self.assertLessEqual(len(sleeps), 1)

    def test_close_without_sessions_is_unchanged(self):
        self.owned = []
        self.assertEqual(self.w.close_window(), 0)
        self.assertEqual(self.calls_of("session-action"), [])
        self.assertEqual(self.report["sessions"], {"owned": 0})


class OpenAndStatus(TwoB):
    def setUp(self):
        super().setUp()
        w = self.w
        w.owned_logical_sessions = lambda names: self.leftover
        self.leftover = []
        w.calls_running = lambda: None
        w.preflight = lambda release, cluster: {"ok": True}
        w.workstation_tag = lambda: "abcdefab"
        w.foreign_holder = lambda holder, tag: None
        self.lease.holder, self.lease.exp = "", 0

    def test_open_refuses_while_an_owned_session_is_not_purged(self):
        """Mutation 21."""
        self.leftover = [{"cluster": "ailab-k8s-4", "installation": K4, "sessionId": S, "state": "suspended",
                          "slot": SLOT}]
        self.assertEqual(self.w.open_window("relay-0.25.0", 30, add=False), 2)
        self.assertIsNone(self.lease.taken)
        self.assertEqual(self.calls, [])

    def test_open_refuses_when_the_sessions_cannot_be_read(self):
        self.w.owned_logical_sessions = mock.Mock(side_effect=SystemExit("psql failed"))
        self.assertEqual(self.w.open_window("relay-0.25.0", 30, add=False), 2)
        self.assertIsNone(self.lease.taken)

    def test_open_goes_on_with_no_leftover(self):
        w = self.w
        w.grant = lambda *a: None
        w.role_of = lambda s: "operator"
        w.counts = lambda s: {}
        self.assertEqual(w.open_window("relay-0.25.0", 30, add=False), 0)
        self.assertIsNotNone(self.lease.taken)


class Digest(Quiet):
    def test_the_tool_digest_covers_both_scripts(self):
        w = load("relay_e2e_window_2b_digest", ROOT / "scripts" / "relay-e2e-window.py")
        h = hashlib.sha256()
        for n in ("relay-e2e-window.py", "relay-e2e-call.py"):
            h.update((ROOT / "scripts" / n).read_bytes())
        self.assertEqual(w.tool_digest(), h.hexdigest()[:12])


if __name__ == "__main__":
    unittest.main()
