"""Offline tests for scripts/relay-operator.py: the just-in-time admin grant is always inside the cleanup
scope, the cleanup never raises, and the subject never enters SQL text. No kubectl, docker or network."""
import importlib.util
import io
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

_MOD_PATH = pathlib.Path(__file__).resolve().parents[1] / "relay-operator.py"
_spec = importlib.util.spec_from_file_location("relay_operator", _MOD_PATH)
ro = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ro)  # no I/O at import time

SUBJECT = "https://id.chifor.me/realms/relay|72e99c0a-fce0-42f1-8e2a-af1363b5aa4f"
UID = "72e99c0a-fce0-42f1-8e2a-af1363b5aa4f"
CREDS = {"subject": SUBJECT, "username": "relay-operator@ailab.invalid", "password": "SENTINEL_PW_do_not_leak",
         "keycloak_user_id": UID}


class CallCleanup(unittest.TestCase):
    def setUp(self):
        self.revoke = mock.patch.object(ro, "revoke", return_value=ro.REVOKED).start()
        self.end_sso = mock.patch.object(ro, "end_sso").start()
        mock.patch.object(ro, "creds", return_value=dict(CREDS)).start()
        mock.patch.object(sys, "stderr", io.StringIO()).start()
        # `call` holds the fenced Lease (relay_operator_session.py); these tests are about the grant/revoke
        # cleanup, so the Lease is faked as always ours (its own behaviour is tested in test_relay_operator_session)
        ros = ro._session_module()
        mock.patch.object(ros, "lease_acquire", return_value=None).start()
        mock.patch.object(ros, "lease_secure", return_value=True).start()
        mock.patch.object(ros, "lease_release", return_value=True).start()
        mock.patch.object(ro, "run", return_value=b"").start()  # the named-container removal: no real docker
        self.addCleanup(mock.patch.stopall)

    def test_grant_failure_still_revokes(self):
        # member.js may commit the membership and still report a transport error
        mock.patch.object(ro, "grant", side_effect=SystemExit("kubectl exec failed")).start()
        self.assertEqual(ro.call(["me"]), 1)
        # the orphan clear before the grant, then the cleanup's revoke (relay-operator.py `call`)
        self.assertEqual(self.revoke.call_args_list, [mock.call(SUBJECT), mock.call(SUBJECT)])
        self.end_sso.assert_called_once_with(UID)

    def test_grant_failure_with_unconfirmed_revoke_exits_3(self):
        # the cleanup's verdict is not lost behind the grant's own failure
        grant = mock.patch.object(ro, "grant", side_effect=SystemExit("kubectl exec failed")).start()
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        self.assertEqual(ro.call(["me"]), 3)
        grant.assert_called_once()
        self.assertEqual(self.revoke.call_args_list, [mock.call(SUBJECT), mock.call(SUBJECT)])

    def test_count_failure_after_grant_still_revokes(self):
        mock.patch.object(ro, "grant").start()
        mock.patch.object(ro, "counts", side_effect=SystemExit("psql failed")).start()
        self.assertEqual(ro.call(["me"]), 1)
        # the orphan clear before the grant, then the cleanup's revoke (relay-operator.py `call`)
        self.assertEqual(self.revoke.call_args_list, [mock.call(SUBJECT), mock.call(SUBJECT)])
        self.end_sso.assert_called_once_with(UID)

    def test_normal_call_revokes_and_ends_sso(self):
        mock.patch.object(ro, "grant").start()
        mock.patch.object(ro, "counts", return_value="1 memberships, 0 sessions").start()
        done = subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b"")
        run = mock.patch.object(ro.subprocess, "run", return_value=done).start()
        out = io.BytesIO()
        with mock.patch.object(sys, "stdout", mock.Mock(buffer=out)):
            self.assertEqual(ro.call(["me"]), 0)
        # the orphan clear before the grant, then the cleanup's revoke (relay-operator.py `call`)
        self.assertEqual(self.revoke.call_args_list, [mock.call(SUBJECT), mock.call(SUBJECT)])
        self.end_sso.assert_called_once_with(UID)
        self.assertNotIn("SENTINEL_PW", " ".join(run.call_args.args[0]))  # the password is never in argv
        self.assertEqual(run.call_args.kwargs["input"], b"SENTINEL_PW_do_not_leak\n")

    def test_call_forwards_op_arguments_verbatim(self):
        # revoke-agent-key's name has spaces and parentheses: argv goes to docker as a list, never through a shell
        mock.patch.object(ro, "grant").start()
        mock.patch.object(ro, "counts", return_value="1 memberships, 0 sessions").start()
        done = subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b"")
        run = mock.patch.object(ro.subprocess, "run", return_value=done).start()
        op = ["revoke-agent-key", "75ebca20-0000-4000-8000-000000000003", "--expect-name", "a b (c) 'q'",
              "--expect-host", "97669703f7cd", "--allow-recently-used"]
        with mock.patch.object(sys, "stdout", mock.Mock(buffer=io.BytesIO())):
            self.assertEqual(ro.call(list(op)), 0)
        argv = run.call_args.args[0]
        self.assertIsInstance(argv, list)
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(argv[-len(op) - 2:], ["--username", CREDS["username"], *op])

    def test_unconfirmed_revoke_is_rc3_and_failed_sso_is_rc5(self):
        self.revoke.return_value = "1 memberships, 0 sessions"
        self.assertEqual(ro.cleanup(SUBJECT, UID, 0), 3)
        self.revoke.return_value = ro.REVOKED
        self.end_sso.side_effect = SystemExit("kcadm failed")
        self.assertEqual(ro.cleanup(SUBJECT, UID, 0), 5)

    def test_cleanup_never_raises_when_revoke_fails(self):
        self.revoke.side_effect = SystemExit("psql down")
        self.assertEqual(ro.cleanup(SUBJECT, UID, 0), 3)
        self.end_sso.assert_called_once_with(UID)


class SqlParameters(unittest.TestCase):
    def test_subject_is_a_psql_variable_not_sql_text(self):
        evil = "x'); DROP TABLE users; --"
        with mock.patch.object(ro, "run", return_value=b"0 memberships, 0 sessions\n") as run:
            ro.revoke(evil)
        for call in run.call_args_list:
            argv, sql = call.args[0], call.args[1].decode()
            self.assertNotIn(evil, sql)
            self.assertIn(":'subject'", sql)
            self.assertIn(f"subject={evil}", argv)


class AdminCallLogoutRc(unittest.TestCase):
    def test_unclosed_logout_sets_rc4(self):
        spec = importlib.util.spec_from_file_location(
            "relay_admin_call", pathlib.Path(__file__).resolve().parents[1] / "relay-admin-call.py")
        rac = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rac)
        with mock.patch.object(sys, "argv", ["relay-admin-call.py", "--username", "u@x", "me"]), \
                mock.patch.object(sys, "stdin", io.StringIO("pw\n")), \
                mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(rac, "login"), \
                mock.patch.object(rac.Client, "api", return_value=(200, {"role": "admin"})), \
                mock.patch.object(rac, "logout", return_value=("logout 403 (NOT CLOSED)", False)):
            self.assertEqual(rac.main(), 4)


class BatchDeleteHosts(unittest.TestCase):
    H1 = "aaaaaaaa-0000-4000-8000-00000000000a"
    H2 = "bbbbbbbb-0000-4000-8000-00000000000b"

    def setUp(self):
        import hashlib
        import json
        import tempfile
        self.json, self.hashlib = json, hashlib
        self.dir = pathlib.Path(tempfile.mkdtemp())
        mock.patch.object(sys, "stderr", io.StringIO()).start()
        self.addCleanup(mock.patch.stopall)

    def write(self, doc) -> tuple[str, str]:
        raw = (doc if isinstance(doc, str) else self.json.dumps(doc)).encode()
        p = self.dir / f"list-{len(list(self.dir.iterdir()))}.json"
        p.write_bytes(raw)
        return str(p), self.hashlib.sha256(raw).hexdigest()

    def items(self):
        return [{"id": self.H1, "name": "Worker a", "revision": 3, "lastSeen": None},
                {"id": self.H2, "name": "verify-7a", "revision": 5, "lastSeen": "2026-12-16T17:14:00.000Z"}]

    def fake_call(self, outcomes):
        seen = []

        def call(args, sink=None):
            seen.append(args)
            rc, report = outcomes[len(seen) - 1]
            if report is not None:
                sink.write(self.json.dumps(report).encode())
            return rc
        return seen, call

    def records(self, out):
        return [self.json.loads(x) for x in pathlib.Path(out).read_text().splitlines()]

    def test_each_item_is_one_call_with_its_pins_and_the_decision(self):
        path, digest = self.write({"ownerDecision": "2026-12-20-fleet-cleanup", "items": self.items()})
        ok = {"deleted": True, "otherHostsUnchanged": True, "status": 200, "body": {"ok": True}, "recentHost": True}
        seen, call = self.fake_call([(0, ok), (0, ok)])
        out = str(self.dir / "out.jsonl")
        with mock.patch.object(ro, "call", call):
            self.assertEqual(ro.batch_delete_hosts(path, digest, out), 0)
        self.assertEqual(seen[0], ["delete-host", self.H1, "--expect-name", "Worker a", "--expect-revision", "3",
                                   "--expect-last-seen", "null", "--owner-decision", "2026-12-20-fleet-cleanup"])
        self.assertEqual(seen[1][7], "2026-12-16T17:14:00.000Z")
        recs = self.records(out)
        self.assertEqual([(r["n"], r["id"], r["ok"], r["deleted"]) for r in recs],
                         [(1, self.H1, True, True), (2, self.H2, True, True)])

    def test_it_stops_at_the_first_surprise(self):
        ok = {"deleted": True, "otherHostsUnchanged": True}
        for bad in ((2, None), (0, {"deleted": False, "otherHostsUnchanged": True}),
                    (0, {"deleted": True, "otherHostsUnchanged": False}), (0, {"deleted": None}), (0, None),
                    (3, {"deleted": True, "otherHostsUnchanged": True})):
            path, digest = self.write({"ownerDecision": None, "items": self.items()})
            seen, call = self.fake_call([bad, (0, ok)])
            out = str(self.dir / f"out-{len(list(self.dir.iterdir()))}.jsonl")
            with mock.patch.object(ro, "call", call):
                self.assertNotEqual(ro.batch_delete_hosts(path, digest, out), 0, bad)
            self.assertEqual(len(seen), 1, bad)  # the second item never ran
            self.assertEqual([r["ok"] for r in self.records(out)], [False])
            self.assertNotIn("--owner-decision", seen[0])

    def test_the_list_must_be_the_reviewed_one_and_well_formed(self):
        path, digest = self.write({"ownerDecision": None, "items": self.items()})
        bad_lists = [
            (path, "0" * 64),
            *[self.write(d) for d in (
                {"items": self.items()},
                {"ownerDecision": None, "items": []},
                {"ownerDecision": None, "items": self.items() + [self.items()[0]]},  # duplicate id
                {"ownerDecision": None, "items": [dict(self.items()[0], id=self.H1.upper())]},
                {"ownerDecision": None, "items": [dict(self.items()[0], revision=0)]},
                {"ownerDecision": None, "items": [dict(self.items()[0], revision=True)]},
                {"ownerDecision": None, "items": [dict(self.items()[0], name=" ")]},
                {"ownerDecision": None, "items": [dict(self.items()[0], lastSeen="null")]},
                {"ownerDecision": None, "items": [dict(self.items()[0], extra=1)]},
                {"ownerDecision": "", "items": self.items()},
            )],
        ]
        for p, d in bad_lists:
            with mock.patch.object(ro, "call", side_effect=AssertionError("no call")):
                with self.assertRaises(SystemExit):
                    ro.batch_delete_hosts(p, d, str(self.dir / "never.jsonl"))
        self.assertFalse((self.dir / "never.jsonl").exists())

    def test_the_output_file_must_be_new(self):
        path, digest = self.write({"ownerDecision": None, "items": self.items()})
        out = self.dir / "exists.jsonl"
        out.write_text("earlier record\n")
        with mock.patch.object(ro, "call", side_effect=AssertionError("no call")):
            with self.assertRaises(FileExistsError):
                ro.batch_delete_hosts(path, digest, str(out))
        self.assertEqual(out.read_text(), "earlier record\n")


if __name__ == "__main__":
    unittest.main()
