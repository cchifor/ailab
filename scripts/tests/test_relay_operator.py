"""Offline tests for scripts/relay-operator.py: the just-in-time admin grant is always inside the cleanup
scope, the cleanup never raises, and the subject never enters SQL text. No kubectl, docker or network."""
import importlib.util
import io
import os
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

    def test_call_fleet_readiness_asks_the_hub_for_that_one_site(self):
        """From the command line to the one request: the real relay-admin-call.py, with the arguments that Docker gives it, and no hub."""
        site = "51730000-0000-4000-8000-000000000001"
        spec = importlib.util.spec_from_file_location("relay_admin_call_inside", _MOD_PATH.parent / "relay-admin-call.py")
        inside = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inside)
        hub = mock.Mock(**{"api.return_value": (200, {"items": [{"installationId": site, "newFleetBlockers": [], "firstAgentBlockers": []}]})})
        for name, answer in (("Client", hub), ("login", None), ("logout", ("ok", True))):
            mock.patch.object(inside, name, return_value=answer).start()
        mock.patch.object(ro, "grant").start()
        mock.patch.object(ro, "counts", return_value="1 memberships, 0 sessions").start()

        def container(argv, **k):
            with mock.patch.object(sys, "argv", argv[argv.index("-I") + 1:]), mock.patch.object(sys, "stdin", io.StringIO(k["input"].decode())), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as said:
                rc = inside.main()
            return subprocess.CompletedProcess([], rc, stdout=said.getvalue().encode(), stderr=b"")
        mock.patch.object(ro.subprocess, "run", side_effect=container).start()
        out = io.BytesIO()
        with mock.patch.object(sys, "argv", ["relay-operator.py", "call", "fleet-readiness", site]), \
                mock.patch.object(sys, "stdout", mock.Mock(buffer=out)):
            self.assertEqual(ro.main(), 0)
        hub.api.assert_called_once_with("GET", f"/api/fleet-operator/readiness?installationId={site}")
        self.assertIn(f'"installationId": "{site}"'.encode(), out.getvalue())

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
    DECISION = "2026-12-20-fleet-cleanup"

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

    def out(self) -> str:
        return str(self.dir / f"out-{len(list(self.dir.iterdir()))}.jsonl")

    def items(self):
        return [{"id": self.H1, "name": "Worker a", "revision": 3, "lastSeen": None},
                {"id": self.H2, "name": "verify-7a", "revision": 5, "lastSeen": "2026-12-16T17:14:00.000Z"}]

    @staticmethod
    def ok(item, **over):
        r = {"before": {"id": item["id"], "name": item["name"], "revision": item["revision"],
                        "last_seen": item["lastSeen"], "online": False, "access_state": "blocked", "revoked": True},
             "status": 200, "body": {"ok": True}, "deleteOk": True, "deleted": True, "otherHostsUnchanged": True,
             "otherHosts": {"before": 1, "after": 1, "missing": [], "added": []}, "recentHost": True}
        r.update(over)
        return r

    def fake_call(self, outcomes):
        seen = []

        def call(args, sink=None, pending=None, on_deferred=None):
            seen.append(args)
            rc, report = outcomes[len(seen) - 1]
            if report is not None:
                sink.write(report if isinstance(report, bytes) else self.json.dumps(report).encode())
            return rc
        return seen, call

    def records(self, out):
        return [self.json.loads(x) for x in pathlib.Path(out).read_text().splitlines()]

    def test_each_item_is_one_call_with_its_pins_and_the_decision(self):
        its = self.items()
        path, digest = self.write({"ownerDecision": self.DECISION, "items": its})
        seen, call = self.fake_call([(0, self.ok(its[0])), (0, self.ok(its[1]))])
        out = self.out()
        with mock.patch.object(ro, "call", call):
            self.assertEqual(ro.batch_delete_hosts(path, digest, out), 0)
        self.assertEqual(seen[0], ["delete-host", self.H1, "--expect-name", "Worker a", "--expect-revision", "3",
                                   "--expect-last-seen", "null", "--owner-decision", self.DECISION])
        self.assertEqual(seen[1][7], "2026-12-16T17:14:00.000Z")
        recs = self.records(out)
        self.assertEqual([(r["n"], r["id"], r["ok"], r["deleted"], r["before"]["id"]) for r in recs],
                         [(1, self.H1, True, True, self.H1), (2, self.H2, True, True, self.H2)])
        self.assertEqual({k: recs[0]["before"][k] for k in ("access_state", "revoked", "online")},
                         {"access_state": "blocked", "revoked": True, "online": False})

    def test_it_stops_at_the_first_surprise(self):
        its = self.items()
        first = its[0]
        surprises = [
            (2, None), (0, None), (0, b"not json"), (0, b"[]"), (3, self.ok(first)),
            (0, self.ok(first, deleted=False)), (0, self.ok(first, deleted=None)),
            (0, self.ok(first, otherHostsUnchanged=False)), (0, self.ok(first, readBackError="x")),
            (0, self.ok(first, status=409)), (0, self.ok(first, status=None, error="TimeoutError")),
            (0, self.ok(first, status=500)), (0, self.ok(first, body={"ok": False})), (0, self.ok(first, body="dict")),
            (0, self.ok(first, before={"id": self.H2, "name": "Worker a", "revision": 3, "last_seen": None})),
            (0, self.ok(first, before={"id": self.H1, "name": "Worker a", "revision": 4, "last_seen": None})),
            (0, self.ok(first, before={"id": self.H1, "name": "Worker a", "revision": 3, "last_seen": "x"})),
            (0, self.ok(first, before=None)),
            (0, self.ok(first, body={"ok": 1})), (0, self.ok(first, deleteOk=False)), (0, self.ok(first, deleteOk=1)),
            (0, {k: v for k, v in self.ok(first).items() if k != "deleteOk"}),
            (0, self.ok(first, before={"id": self.H1, "name": "Worker a", "revision": 3})),  # last_seen missing
            (0, self.ok(first, before={"id": self.H1, "name": "Worker a", "revision": 3.0, "last_seen": None})),
        ]
        for bad in surprises:
            path, digest = self.write({"ownerDecision": None, "items": its})
            seen, call = self.fake_call([bad, (0, self.ok(its[1]))])
            out = self.out()
            with mock.patch.object(ro, "call", call):
                self.assertNotEqual(ro.batch_delete_hosts(path, digest, out), 0, bad)
            self.assertEqual(len(seen), 1, bad)  # the second item never ran
            self.assertEqual([r["ok"] for r in self.records(out)], [False], bad)
            self.assertNotIn("--owner-decision", seen[0])

    def test_the_list_must_be_the_reviewed_one_and_well_formed(self):
        its = self.items()
        path, digest = self.write({"ownerDecision": None, "items": its})
        one = dict(its[0])
        bad_lists = [
            (path, "0" * 64),
            *[self.write(d) for d in (
                {"items": its},
                {"ownerDecision": None, "items": []},
                {"ownerDecision": None, "items": its + [its[0]]},  # duplicate id
                {"ownerDecision": None, "items": [dict(one, id=self.H1.upper())]},
                {"ownerDecision": None, "items": [dict(one, revision=0)]},
                {"ownerDecision": None, "items": [dict(one, revision=True)]},
                {"ownerDecision": None, "items": [dict(one, name=" ")]},
                {"ownerDecision": None, "items": [dict(one, lastSeen="null")]},
                {"ownerDecision": None, "items": [its[0], dict(its[1], lastSeen="2026-12-16 17:14")]},
                {"ownerDecision": None, "items": [dict(one, lastSeen="2026-12-16T17:14:00.000Z\n")]},
                {"ownerDecision": None, "items": [its[0], dict(its[1], lastSeen="2026-02-29T00:00:00Z")]},
                {"ownerDecision": None, "items": [its[0], dict(its[1], lastSeen="2026-12-20T25:00:00Z")]},
                {"ownerDecision": None, "items": [dict(one, extra=1)]},
                {"ownerDecision": "", "items": its},
                {"ownerDecision": "2026-12-21-something-else", "items": its},
            )],
            # a repeated key: json would silently keep the last ownerDecision
            self.write('{"ownerDecision": null, "items": %s, "ownerDecision": "%s"}' % (self.json.dumps(its),
                                                                                         self.DECISION)),
            self.write('{"ownerDecision": null, "items": [{"id": "%s", "id": "%s", "name": "x", "revision": 1, '
                       '"lastSeen": null}]}' % (self.H1, self.H2)),
        ]
        for p, d in bad_lists:
            with mock.patch.object(ro, "call", side_effect=AssertionError("no call")):
                with self.assertRaises(SystemExit):
                    ro.batch_delete_hosts(p, d, str(self.dir / "never.jsonl"))
        self.assertFalse((self.dir / "never.jsonl").exists())

    def test_the_decision_allowlist_is_relay_admin_calls(self):
        self.assertIn(self.DECISION, ro.owner_decisions())

    def test_the_output_file_must_be_new(self):
        path, digest = self.write({"ownerDecision": None, "items": self.items()})
        out = self.dir / "exists.jsonl"
        out.write_text("earlier record\n")
        with mock.patch.object(ro, "call", side_effect=AssertionError("no call")):
            with self.assertRaises(FileExistsError):
                ro.batch_delete_hosts(path, digest, str(out))
        self.assertEqual(out.read_text(), "earlier record\n")

    def test_a_record_that_cannot_be_written_or_synced_stops_the_batch(self):
        real_open = open

        class Failing:
            def __init__(self, f, what):
                self.f, self.what = f, what

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def write(self, data):
                if self.what == "write":
                    raise OSError("write")
                return self.f.write(data)

            def flush(self):
                if self.what == "flush":
                    raise OSError("flush")
                return self.f.flush()

            def fileno(self):
                return self.f.fileno()

        its = self.items()
        for what in ("write", "flush", "fsync"):
            path, digest = self.write({"ownerDecision": None, "items": its})
            seen, call = self.fake_call([(0, self.ok(its[0])), (0, self.ok(its[1]))])
            opener = (lambda p, *a, w=what, **k: Failing(real_open(p, *a, **k), w))
            with mock.patch.object(ro, "call", call), mock.patch("builtins.open", opener), \
                    mock.patch.object(ro.os, "fsync", side_effect=OSError("disk") if what == "fsync" else None):
                with self.assertRaises(OSError):
                    ro.batch_delete_hosts(path, digest, self.out())
            self.assertEqual(len(seen), 1, what)

    def test_a_call_that_raises_is_recorded_and_stops_the_batch(self):
        its = self.items()
        for exc, want in ((RuntimeError("lease json"), 2), (KeyboardInterrupt(), 130), (ro._Interrupted(), 130)):
            path, digest = self.write({"ownerDecision": None, "items": its})
            out = self.out()
            seen = []

            def call(args, sink=None, pending=None, on_deferred=None, e=exc):
                seen.append(args)
                raise e
            with mock.patch.object(ro, "call", call):
                self.assertEqual(ro.batch_delete_hosts(path, digest, out), want)
            self.assertEqual(len(seen), 1)
            rec = self.records(out)
            self.assertEqual([(r["ok"], r["rc"], r["exception"]) for r in rec], [(False, None, type(exc).__name__)])

    def test_a_signal_between_calls_stops_after_the_record(self):
        import signal
        its = self.items()
        path, digest = self.write({"ownerDecision": None, "items": its})
        out = self.out()
        seen = []

        def call(args, sink=None, pending=None, on_deferred=None):
            seen.append(args)
            sink.write(self.json.dumps(self.ok(its[len(seen) - 1])).encode())
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)  # the batch's handler: held, not raised
            return 0
        with mock.patch.object(ro, "call", call):
            self.assertEqual(ro.batch_delete_hosts(path, digest, out), 130)
        self.assertEqual(len(seen), 1)
        self.assertEqual([r["ok"] for r in self.records(out)], [True])  # the item went, and is recorded
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)


class ThroughCall(unittest.TestCase):
    """The real `call` (grant, container, cleanup, Lease), with docker, kubectl and the Lease faked."""

    def setUp(self):
        import json
        import tempfile
        self.json = json
        self.revoke = mock.patch.object(ro, "revoke", return_value=ro.REVOKED).start()
        mock.patch.object(ro, "end_sso").start()
        mock.patch.object(ro, "creds", return_value=dict(CREDS)).start()
        mock.patch.object(ro, "grant").start()
        mock.patch.object(ro, "counts", return_value="1 memberships, 0 sessions").start()
        mock.patch.object(sys, "stderr", io.StringIO()).start()
        ros = ro._session_module()
        mock.patch.object(ros, "lease_acquire", return_value=None).start()
        mock.patch.object(ros, "lease_secure", return_value=True).start()
        self.release = mock.patch.object(ros, "lease_release", return_value=True).start()
        mock.patch.object(ro, "run", return_value=b"").start()
        self.docker = mock.patch.object(ro.subprocess, "run").start()
        self.addCleanup(mock.patch.stopall)
        self.dir = pathlib.Path(tempfile.mkdtemp())


class BatchThroughCall(ThroughCall):
    """The batch: each item's cleanup runs, and an interrupt or an unconfirmed Lease release ends the batch."""
    H1, H2 = BatchDeleteHosts.H1, BatchDeleteHosts.H2

    def setUp(self):
        import hashlib
        super().setUp()
        self.its = [{"id": self.H1, "name": "Worker a", "revision": 3, "lastSeen": None},
                    {"id": self.H2, "name": "verify-7a", "revision": 5, "lastSeen": "2026-12-16T17:14:00.000Z"}]
        raw = self.json.dumps({"ownerDecision": None, "items": self.its}).encode()
        (self.dir / "list.json").write_bytes(raw)
        self.digest = hashlib.sha256(raw).hexdigest()
        reports = [BatchDeleteHosts.ok(it) for it in self.its]
        self.docker.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=self.json.dumps(r).encode(), stderr=b"") for r in reports]

    def batch(self):
        return ro.batch_delete_hosts(str(self.dir / "list.json"), self.digest, str(self.dir / "out.jsonl"))

    def test_every_item_is_a_full_call_with_its_own_cleanup(self):
        self.assertEqual(self.batch(), 0)
        self.assertEqual(self.docker.call_count, 2)
        self.assertEqual(self.revoke.call_count, 4)  # the orphan clear and the cleanup's revoke, per item
        self.assertEqual(self.release.call_count, 2)
        self.assertNotIsInstance(sys.stdout, ro._SafeStream)  # the streams are restored after each call

    def test_no_output_of_the_container_is_kept_in_dockers_log(self):
        self.assertEqual(self.batch(), 0)
        self.assertEqual(self.docker.call_count, 2)
        for started in self.docker.call_args_list:
            argv = started.args[0]
            options = argv[:argv.index(ro.IMAGE)]  # what stands behind the image is the program's, not Docker's
            self.assertEqual(options[:2], ["docker", "run"])
            self.assertEqual(options[options.index("--log-driver") + 1], "none")

    def test_an_interrupt_during_cleanup_ends_the_batch(self):
        import signal

        def interrupted(*_):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)  # deferred: cleanup is running
            return True
        self.release.side_effect = interrupted
        self.assertEqual(self.batch(), 130)
        self.assertEqual(self.docker.call_count, 1)

    def test_an_interrupt_while_the_handlers_are_restored_ends_the_batch(self):
        import signal
        real = signal.signal
        calls = []

        def spy(sig, handler):
            calls.append(handler)
            # the batch installs its two handlers (1, 2), the first call its own (3, 4), then restores SIGTERM (5)
            # and SIGINT (6): the SIGINT arrives during 5, while the call's handler still defers it
            if len(calls) == 5:
                calls[3](signal.SIGINT, None)
            return real(sig, handler)
        with mock.patch.object(ro.signal, "signal", side_effect=spy):
            self.assertEqual(self.batch(), 130)
        self.assertEqual(self.docker.call_count, 1)
        rec = [self.json.loads(x) for x in (self.dir / "out.jsonl").read_text().splitlines()]
        # the call finished (rc 0, recorded as done); the deferred signal stops the batch after its record
        self.assertEqual([(r["ok"], r["rc"], r["deleted"]) for r in rec], [(True, 0, True)])

    def test_a_signal_while_the_next_item_is_prepared_starts_no_further_call(self):
        import signal
        real = io.BytesIO
        made = []

        def buffer(*a):
            made.append(1)
            if len(made) == 2:  # preparing item 2: the batch's handler holds it
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return real(*a)
        with mock.patch.object(ro.io, "BytesIO", side_effect=buffer):
            self.assertEqual(self.batch(), 130)
        self.assertEqual(self.docker.call_count, 1)
        self.assertEqual(self.revoke.call_count, 2)  # item 2 never granted (no orphan clear, no cleanup)
        rec = [self.json.loads(x) for x in (self.dir / "out.jsonl").read_text().splitlines()]
        self.assertEqual([(r["ok"], r["rc"]) for r in rec], [(True, 0), (False, 130)])

    def test_an_unconfirmed_lease_release_ends_the_batch(self):
        self.release.return_value = False
        self.assertEqual(self.batch(), 7)
        self.assertEqual(self.docker.call_count, 1)


class ReadReport(ThroughCall):
    """An agent's report through the real `call`: it goes into a new file, and nowhere else."""
    IDS = [c * 8 + "-0000-4000-8000-000000000001" for c in "abc"]
    TEXT = "diff --git \u00fc SECRETIVE\n"

    def setUp(self):
        super().setUp()
        self.path = self.dir / "answer.json"
        self.out = mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8")).start()
        self.doc = {"version": 1, "kind": "relay-task-report", "threadId": self.IDS[1], "messageId": self.IDS[2],
                    "sentAt": 5, "scope": "SECRETIVE", "summary": "SECRETIVE", "report": self.TEXT}
        self.answers(0, self.json.dumps(self.doc).encode() + b"\n")

    def answers(self, rc, stdout):
        self.docker.side_effect = [subprocess.CompletedProcess([], rc, stdout=stdout, stderr=b"")]

    def fresh(self):
        """The good answer again, a directory of its own, and nothing printed yet."""
        import tempfile
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.path = self.dir / "answer.json"
        self.out.flush()
        for stream in (self.out.buffer, sys.stderr):
            stream.seek(0)
            stream.truncate()
        self.answers(0, self.json.dumps(self.doc).encode())

    def read(self, *more):
        with mock.patch.object(sys, "argv", ["relay-operator.py", "read-report", *self.IDS[:2], "--out", str(self.path), *more]):
            return ro.main()

    def printed(self):
        self.out.flush()
        return self.out.buffer.getvalue().decode() + sys.stderr.getvalue()

    def test_the_text_is_in_the_file_alone(self):
        import hashlib
        self.assertEqual(self.read("--message", self.IDS[2]), 0)
        self.assertEqual(self.json.loads(self.path.read_bytes()), self.doc)
        if sys.platform != "win32":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        printed = self.printed()
        self.assertNotIn("SECRETIVE", printed)
        self.assertEqual(self.json.loads(printed.splitlines()[0]), {
            "threadId": self.IDS[1], "messageId": self.IDS[2], "reportBytes": len(self.TEXT.encode()),
            "reportSha256": hashlib.sha256(self.TEXT.encode()).hexdigest(), "file": str(self.path)})
        argv = self.docker.call_args.args[0]
        self.assertEqual(argv[-5:], ["read-report", self.IDS[0], self.IDS[1], "--message", self.IDS[2]])
        # Docker keeps no log of what the container prints.
        self.assertEqual(argv[argv.index("--log-driver") + 1], "none")
        self.assertLess(argv.index("--log-driver"), argv.index(ro.IMAGE))
        self.assertEqual(self.revoke.call_count, 2)

    def emptied(self):
        """The command's file is still there, and empty. That is told, and nothing of an answer."""
        self.assertEqual(self.path.read_bytes(), b"")
        printed = self.printed()
        self.assertIn(f"read-report: an empty file stays at {self.path}, or where it was moved; the next try needs a new name\n", printed)
        for word in ("SECRETIVE", "reportSha256"):
            self.assertNotIn(word, printed)

    def test_the_file_is_empty_when_anything_is_not_as_it_should_be(self):
        good = self.json.dumps(self.doc).encode()
        for name, rc, stdout in (("the read failed", 2, b""), ("the logout failed after the read", 4, good), ("no JSON", 0, b"SECRETIVE"),
                                 ("less", 0, b'{"report": "SECRETIVE"}'), ("another report", 0, good.replace(b'"diff', b'["diff').replace(b'\\n"', b'\\n"]')),
                                 ("nothing", 0, b"")):
            with self.subTest(name):
                self.fresh()
                self.answers(rc, stdout)
                self.assertEqual(self.read(), rc or 2)
                self.emptied()
        self.fresh()
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        self.assertEqual(self.read(), 3)
        self.emptied()

    def test_a_field_that_is_not_as_it_should_be_is_named_and_its_value_is_not(self):
        foreign, half = "f" * 8 + "-0000-4000-8000-000000000001", "SECRETIVE \ud800"
        for field, values in {
                "version": (2, True, 1.0, "1", None), "kind": ("SECRETIVE", 1, None, ["relay-task-report"]),
                "threadId": (foreign, "SECRETIVE", self.IDS[1].upper(), self.IDS[1] + "\n", 5, None, [self.IDS[1]]),
                "messageId": (foreign, "SECRETIVE", self.IDS[2].upper(), self.IDS[2] + "\n", 5, None, {"SECRETIVE": 1}),
                "sentAt": ("SECRETIVE", "2026-12-30T10:20:30.456Z", 0, -5, 5.5, True, 2 ** 53, None),
                **{name: (5, None, ["SECRETIVE"], {"SECRETIVE": 1}, half) for name in ("scope", "summary", "report")}}.items():
            for value in values:
                for more in (["--message", self.IDS[2]], []):
                    if (field, value, more) == ("messageId", foreign, []):
                        continue  # any message is right then, when it is the only answer
                    with self.subTest(field, value=value, more=more):
                        self.fresh()
                        self.answers(0, self.json.dumps({**self.doc, field: value}).encode())
                        self.assertEqual(self.read(*more), 2)
                        self.emptied()
                        self.assertIn(f"wrong in the answer: {field}\n", self.printed())
                        self.assertNotIn(foreign, self.printed())
        with self.subTest("one more field"):
            self.fresh()
            self.answers(0, self.json.dumps({**self.doc, "SECRETIVE": 1}).encode())
            self.assertEqual(self.read(), 2)
            self.emptied()
            self.assertIn("wrong in the answer: one that is not known\n", self.printed())
        with self.subTest("no object"):  # each field is missed
            self.fresh()
            self.answers(0, b"[]")
            self.assertEqual(self.read(), 2)
            self.assertIn("version, kind, threadId, messageId, sentAt, scope, summary, report\n", self.printed())

    def test_without_message_the_one_answer_that_is_there_is_taken(self):
        self.assertEqual(self.read(), 0)
        self.assertEqual(self.json.loads(self.path.read_bytes())["messageId"], self.IDS[2])

    def test_the_file_holds_what_was_checked_and_nothing_besides(self):
        good = self.json.dumps(self.doc).encode()
        self.answers(0, good.replace(b'{"version"', b'{"threadId": "SECRETIVE first", "version"'))  # the last one counts
        self.assertEqual(self.read(), 0)
        self.assertNotIn(b"SECRETIVE first", self.path.read_bytes())
        self.assertEqual(self.json.loads(self.path.read_bytes()), self.doc)

    def meanwhile(self, by):
        """Somebody moves the command's file away, and puts something else in its place, or nothing."""
        self.path.rename(self.dir / "moved.json")
        if by == "another file":
            self.path.write_text("mine")
        elif by == "a link to the moved one":
            self.path.symlink_to(self.dir / "moved.json")

    def stays(self, by):
        """What was put there is as it was, the command's file is empty wherever it is, and both are told."""
        self.assertEqual((self.dir / "moved.json").read_bytes(), b"")
        if by == "another file":
            self.assertEqual(self.path.read_text(), "mine")
        self.assertEqual(self.path.is_symlink(), by == "a link to the moved one")
        self.assertEqual(os.path.lexists(self.path), by != "nothing")
        printed = self.printed()
        self.assertIn(f"an empty file stays at {self.path}, or where it was moved", printed)
        for word in ("SECRETIVE", "reportSha256"):
            self.assertNotIn(word, printed)
        for path in self.dir.iterdir():
            self.assertNotIn(b"SECRETIVE", path.read_bytes())

    @unittest.skipIf(sys.platform == "win32", "an open file is neither renamed nor removed there")
    def test_a_file_that_was_put_in_the_place_of_this_one_stays(self):
        good, sync = self.json.dumps(self.doc).encode(), os.fsync
        for by in ("another file", "a link to the moved one", "nothing"):
            for when in ("a failing call", "a good call", "the writing", "the receipt"):
                with self.subTest(by, during=when):
                    self.fresh()

                    def docker(*a, **k):
                        self.meanwhile(by)
                        return subprocess.CompletedProcess([], 2 if when == "a failing call" else 0, stdout=good, stderr=b"")

                    def synced(fd):
                        sync(fd)
                        if when == "the writing":
                            self.meanwhile(by)

                    class Receipt(io.StringIO):
                        def flush(receipt):
                            if when == "the receipt" and "reportSha256" in receipt.getvalue():
                                self.meanwhile(by)
                                raise OSError(28, "the receipt's flush")
                    if when.endswith("call"):
                        self.docker.side_effect = docker
                    with mock.patch.object(ro.os, "fsync", side_effect=synced) as fsync:
                        if when == "the receipt":
                            with mock.patch.object(sys, "stdout", Receipt()), self.assertRaises(OSError):
                                self.read()
                        else:
                            self.assertEqual(self.read(), 2)
                    self.assertEqual(fsync.called, not when.endswith("call"))  # nothing is written into a file that was moved
                    why = "is not there any more" if by == "nothing" else "is another file by now"
                    self.assertEqual(f"stopped: {self.path} {why}\n" in self.printed(), when in ("a good call", "the writing"))
                    self.stays(by)

    @unittest.skipIf(sys.platform == "win32", "an open file is neither renamed nor removed there")
    def test_a_file_that_comes_after_the_last_look_stays(self):
        """Nothing is removed, so there is no moment between a look and a removal."""
        stat = os.stat

        class Unflushed(io.StringIO):
            def flush(self):
                raise OSError(28, "the receipt's flush")
        for looks in (1, 2, 3):  # before the call, before the writing, before the receipt
            with self.subTest(looks=looks):
                self.fresh()
                seen = []

                def looked(path, *a, **k):
                    found = stat(path, *a, **k)
                    if str(path) == str(self.path):
                        seen.append(path)
                        if len(seen) == looks:
                            self.meanwhile("another file")
                    return found
                if looks == 1:
                    self.answers(2, b"")  # so there is no second look
                with mock.patch.object(ro.os, "stat", looked):
                    if looks == 3:
                        with mock.patch.object(sys, "stdout", Unflushed()), self.assertRaises(OSError):
                            self.read()
                    else:
                        self.assertEqual(self.read(), 2)
                self.assertEqual(len(seen), 3 if looks == 2 else looks)
                self.stays("another file")

    def test_a_file_that_cannot_be_told_counts_as_another_one(self):
        fstat, stat, sync, good = os.fstat, os.stat, os.fsync, self.json.dumps(self.doc).encode()

        def no_number(fd):  # a file system that gives its files none
            return os.stat_result([0 if i == 1 else v for i, v in enumerate(fstat(fd)[:10])])

        def refused(path, *a, **k):
            if str(path) == str(self.path):
                raise PermissionError("SECRETIVE")
            return stat(path, *a, **k)
        for name, function, answer, why in (
                ("no number", "fstat", no_number, "is on a file system that does not tell its files apart"),
                ("refused", "stat", refused, "could not be looked at (PermissionError)")):
            for since in ("the start", "the call", "the writing"):
                with self.subTest(name, since=since):
                    self.fresh()
                    now = mock.patch.object(ro.os, function, answer)

                    def docker(*a, **k):
                        if since == "the call":
                            now.start()
                        return subprocess.CompletedProcess([], 0, stdout=good, stderr=b"")

                    def synced(fd):
                        sync(fd)
                        if since == "the writing":
                            now.start()
                    self.docker.side_effect, calls = docker, self.docker.call_count
                    if since == "the start":
                        now.start()
                    try:
                        with mock.patch.object(ro.os, "fsync", side_effect=synced) as fsync:
                            self.assertEqual(self.read(), 2)
                    finally:
                        now.stop()
                    # Before the call it stops everything: no text is opened for a file that cannot be used.
                    self.assertEqual((self.docker.call_count - calls, fsync.call_count), (since != "the start", since == "the writing"))
                    self.assertIn(f"stopped: {self.path} {why}\n", self.printed())
                    self.emptied()

    def test_a_file_that_cannot_be_emptied_is_told(self):
        self.answers(2, b"")
        with mock.patch.object(ro.os, "ftruncate", side_effect=OSError(5, "SECRETIVE")):
            self.assertEqual(self.read(), 2)
        self.assertIn(f"read-report: the file at {self.path}, or where it was moved, MAY STILL HOLD THE REPORT (OSError)\n", self.printed())
        for word in ("SECRETIVE", "an empty file stays"):
            self.assertNotIn(word, self.printed())

    def test_the_file_is_empty_when_it_or_its_receipt_cannot_be_finished(self):
        good = self.json.dumps(self.doc).encode()
        no_close, no_flush = OSError(28, "the file's close"), OSError(28, "the receipt's flush")
        opened = os.fdopen

        class Unclosed:
            """A file whose close fails, when everything was written. An earlier failure goes through."""
            def __init__(self, *a):
                self.file = opened(*a)

            def __enter__(self):
                return self.file

            def __exit__(self, kind, *_):
                self.file.close()
                if kind is None:
                    raise no_close
        self.answers(0, good)
        with mock.patch.object(ro.os, "fdopen", Unclosed), self.assertRaises(OSError) as cm:
            self.read()
        self.assertIs(cm.exception, no_close)
        self.emptied()  # and there is no receipt for it

        class Unflushed(io.StringIO):
            def flush(self):
                raise no_flush
        self.fresh()
        with mock.patch.object(sys, "stdout", Unflushed()), self.assertRaises(OSError) as cm:
            self.read()
        self.assertIs(cm.exception, no_flush)
        self.emptied()

    def test_a_file_that_is_there_stays_and_nothing_starts(self):
        self.path.write_text("mine")
        with self.assertRaises(SystemExit):
            self.read()
        self.assertEqual(self.path.read_text(), "mine")
        self.path = self.dir / "new.json"
        with self.assertRaises(SystemExit):
            self.read("--message", "x")
        self.assertFalse(self.path.exists())
        self.assertEqual((self.docker.call_count, self.revoke.call_count), (0, 0))

    def test_call_does_not_print_it_to_the_terminal(self):
        for op in (["read-report", *self.IDS[:2]], ["--", "read-report", *self.IDS[:2]],
                   ["--", "--relay", "https://relay.example", "read-report", *self.IDS[:2]],
                   ["--", "--relay=https://relay.example", "read-report", *self.IDS[:2]],
                   ["--", "--relay", "read-report", "read-report", *self.IDS[:2]]):
            with self.subTest(op), mock.patch.object(sys, "argv", ["relay-operator.py", "call", *op]), self.assertRaises(SystemExit):
                ro.main()
        self.assertEqual((self.docker.call_count, self.revoke.call_count), (0, 0))

    def test_call_takes_the_word_as_the_value_of_an_option(self):
        for op in (["list-hosts", "--match", "read-report"], ["list-hosts", "--match=read-report"]):
            self.answers(0, b"{}")
            with self.subTest(op), mock.patch.object(sys, "argv", ["relay-operator.py", "call", *op]):
                self.assertEqual(ro.main(), 0)
                self.assertEqual(self.docker.call_args.args[0][-len(op):], op)

    def test_the_program_in_the_container_reads_a_report_for_this_command_alone(self):
        """The real relay-admin-call.py, with the arguments and the variables that Docker gives it. It stops at its login."""
        spec = importlib.util.spec_from_file_location("relay_admin_call_inside", _MOD_PATH.parent / "relay-admin-call.py")
        inside = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inside)
        login = mock.patch.object(inside, "login", side_effect=inside.Fail("no login here")).start()
        mock.patch.object(inside, "logout", return_value=("ok", True)).start()

        def container(argv, **k):
            image = argv.index(ro.IMAGE)
            given = dict(value.split("=", 1) for option, value in zip(argv, argv[1:image]) if option == "-e")
            with mock.patch.dict(os.environ, given, clear=True), mock.patch.object(sys, "argv", argv[argv.index("-I") + 1:]), \
                    mock.patch.object(sys, "stdin", io.StringIO(k["input"].decode())):
                try:
                    rc = inside.main()
                except SystemExit as e:
                    rc = e.code
            return subprocess.CompletedProcess([], rc, stdout=b"", stderr=b"")
        self.docker.side_effect = container
        self.assertEqual(self.read(), 2)
        self.assertEqual(login.call_count, 1)  # with the mark it goes on, and the stand-in ends it there
        self.assertNotIn("refused, nothing sent", self.printed())
        for op in (["--made-up", "read-report"], ["-e", "RELAY_OPERATOR_READ_REPORT=1", "--made-up", "read-report"]):
            with self.subTest(op), mock.patch.object(sys, "argv", ["relay-operator.py", "call", "--", *op, *self.IDS[:2]]):
                self.assertEqual(ro.main(), 2)
        # And when no word before it ends it: a variable of the operator's own shell goes nowhere.
        with mock.patch.dict(os.environ, {"RELAY_OPERATOR_READ_REPORT": "1"}):
            self.assertEqual(ro.call(["read-report", *self.IDS[:2]]), 2)
        self.assertIn("read-report: refused, nothing sent", self.printed())
        self.assertEqual((self.docker.call_count, login.call_count), (4, 1))


if __name__ == "__main__":
    unittest.main()
