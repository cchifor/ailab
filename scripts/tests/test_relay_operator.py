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
        self.assertEqual(ro.call(["me"]), 3)  # and it may do so after the revoke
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

    def test_an_interrupt_while_the_last_output_of_a_call_is_sent_ends_the_batch(self):
        import signal
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 2, stdout=b"", stderr=b"")
        sent = []

        def last(real=sys.stderr.flush):
            if self.release.called and not sent:
                sent.append(signal.getsignal(signal.SIGINT)(signal.SIGINT, None))
            return real()
        with mock.patch.object(sys.stderr, "flush", side_effect=last):
            self.assertEqual(self.batch(), 130)  # and not the 2 of the call
        self.assertEqual((len(sent), self.docker.call_count), (1, 1))
        self.assertIn("relay-operator: 1 signal(s) deferred until cleanup finished\n", sys.stderr.getvalue())
        self.assertEqual([self.json.loads(x)["rc"] for x in (self.dir / "out.jsonl").read_text().splitlines()], [2])

    def test_a_membership_that_is_not_confirmed_gone_comes_before_an_interrupt(self):
        import signal
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        self.release.side_effect = lambda *_: signal.getsignal(signal.SIGINT)(signal.SIGINT, None) is None  # deferred: cleanup is running
        self.assertEqual(self.batch(), 3)
        self.assertEqual(self.docker.call_count, 1)
        self.assertEqual([self.json.loads(x)["rc"] for x in (self.dir / "out.jsonl").read_text().splitlines()], [3])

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

    def test_a_stream_that_is_closed_at_the_start_changes_nothing(self):
        for name in ("stdout", "stderr"):
            with self.subTest(name):
                self.fresh()
                with mock.patch.object(sys, name, None):
                    self.assertEqual(self.read(), 0)
                self.assertEqual(self.json.loads(self.path.read_bytes()), self.doc)
                self.assertEqual("reportSha256" in self.printed(), name == "stderr")
            # What read-report says outside of `call`: it ends nothing, and is never on stdout, where the receipt would be.
            for why, rc in (("the membership is not confirmed gone", 3), ("wrong in the answer", 2)):
                with self.subTest(name, why=why):
                    self.fresh()
                    self.answers(0, b"[]")
                    self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions" if rc == 3 else ro.REVOKED]
                    with mock.patch.object(sys, name, None):
                        self.assertEqual(self.read(), rc)
                    self.assertEqual(self.path.read_bytes(), b"")
                    self.assertEqual("read-report: " in self.printed(), name == "stdout")
            self.revoke.side_effect = None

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


class SendTask(ThroughCall):
    """One task from a file through the real `call`, with a container that says what relay-admin-call.py would."""
    AGENT, OPERATION, ANSWER, BUS, THREAD, MESSAGE = (c * 8 + "-0000-4000-8000-000000000001" for c in "abcdef")
    # Relay's own example of a site's key and the id it makes of it: tests/cluster-identity.test.ts of the relay repository,
    # at 5df90f7026754dc3757c53df934437acee59cb4c (v0.31.6).
    KEY, SITE = "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo", "00542667-fe22-45cc-b6c0-e75f92c3f61d"
    TEXT = "SECRETIVE brief \u00fc\r\nsecond line\n"

    def setUp(self):
        import hashlib
        super().setUp()
        self.sha = hashlib.sha256(self.TEXT.encode()).hexdigest()
        self.brief, self.record = self.dir / "task.md", self.dir / "trial.jsonl"
        self.brief.write_bytes(self.TEXT.encode())
        self.out = mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8")).start()
        self.git, self.remotes, self.approvals = [], b"gitea\norigin\n", {"version": 1, "approvals": [{"name": "site-one", "publicKey": self.KEY, "slots": 1}]}
        ro.run.side_effect = self.main
        self.time = mock.patch.object(ro.time, "time", return_value=1_800_000_000.5).start()
        self.sent = {"outcome": "sent", "busId": self.BUS, "threadId": self.THREAD, "messageId": self.MESSAGE,
                     "sentAt": "2027-01-15T08:00:01.000Z", "replayed": False}
        self.asked, self.at_start = [], None
        self.says(0, self.sent)

    def main(self, args, *_, **__):
        if args[0] != "git":
            return b""
        self.git.append(args[3:])
        return self.remotes if "remote" in args else self.json.dumps(self.approvals).encode() if "show" in args else b""

    def says(self, rc, told):
        """The container's exit code, and what it prints: an object, bytes, or an exception instead of both."""
        def container(argv, **k):
            password, asked, end = k["input"].decode("ascii").split("\n")
            self.assertEqual((password, end), (CREDS["password"], ""))
            self.assertEqual(argv[-3:], ["--username", CREDS["username"], "send-task"])
            self.asked.append(self.json.loads(asked))
            self.at_start = self.json.loads(self.record.read_bytes().splitlines()[-1])
            if isinstance(told, BaseException):
                raise told
            return subprocess.CompletedProcess([], rc, stdout=told if isinstance(told, bytes) else self.json.dumps(told).encode() + b"\n", stderr=b"")
        self.docker.side_effect = container

    def lines(self):
        return [self.json.loads(line) for line in self.record.read_text("ascii").splitlines()] if self.record.exists() else []

    def send(self, agent=None, ask=False, **over):
        """(exit code, the line on stdout or None, stderr). ASK is for --ask-relay."""
        given = {"name": "runner one", "brief_file": self.brief, "scope": "the one line", "minutes": 30,
                 "operation_id": self.OPERATION, "answer_to": None, "record": self.record, **over}
        argv = [w for k, v in given.items() if v is not None for w in ("--" + k.replace("_", "-"), str(v))]
        for stream in (self.out.buffer, sys.stderr):
            stream.seek(0)
            stream.truncate()
        with mock.patch.object(sys, "argv", ["relay-operator.py", "send-task", agent or self.AGENT, *argv, *["--ask-relay"] * ask]):
            rc = ro.main()
        self.out.flush()
        out, err = self.out.buffer.getvalue().decode(), sys.stderr.getvalue()
        for text in (out, err, self.record.read_text("ascii") if self.record.exists() else ""):
            self.assertNotIn("SECRETIVE", text)
        return rc, self.json.loads(out) if out else None, err

    def whats(self):
        return [one["what"] for one in self.lines()]

    def next_step(self, err, ask=False, revoked=True):
        """The one line that says what to do when it is not known whether the task was sent."""
        look = "ook for it in the agent's conversation in Relay. It is there: it was sent, and nothing more is to do. " \
               "It is not there: the same file again, with a NEW --operation-id"
        words = ("Put right what stands above, if anything does. Then the first command again, unchanged, with the SAME --operation-id "
                 f"{self.OPERATION} and --ask-relay. It cannot send the task twice") if ask else (
            "L" if revoked else "First `relay-operator.py status`: it must say `0 memberships, 0 sessions`. Then l") + look
        self.assertEqual([text for text in err.splitlines() if "NOT KNOWN" in text], [f"relay-operator: send-task: NOT KNOWN whether the task was sent. {words}"])

    def test_one_task_is_sent_and_its_lines_are_in_the_record(self):
        rc, line, err = self.send()
        self.assertEqual(rc, 0, err)
        deadline = 1_800_000_000_500 + 30 * 60_000
        task = {"operationId": self.OPERATION, "agentId": self.AGENT, "agentName": "runner one", "briefSha256": self.sha,
                "briefBytes": len(self.TEXT.encode()), "scopeSha256": ro.hashlib.sha256(b"the one line").hexdigest(),
                "minutes": 30, "answerTo": None, "deadline": deadline}
        begun, asked, sent = self.lines()
        self.assertEqual(self.at_start, asked)  # it was there before the container started
        (mark,) = {one["try"] for one in (begun, asked, sent)}
        self.assertRegex(mark, "^[0-9a-f]{8}$")
        for one in (begun, asked, sent, line):
            one.pop("at")
        noted = {"try": mark, **task, "deadlineAt": "2027-01-15T08:30:00Z"}
        self.assertEqual(begun, {"what": "begun", **noted, "deadline": None, "deadlineAt": None})
        self.assertEqual(asked, {"what": "asked", **noted})
        receipt = {k: v for k, v in self.sent.items() if k != "outcome"}
        self.assertEqual(sent, {"what": "sent", **noted, **receipt, "exit": 0})
        self.assertEqual(line, sent)  # stdout has the record's last line
        (given,) = self.asked
        self.assertEqual(given, {**task, "site": {"id": self.SITE, "name": "site-one"}, "again": False, "brief": self.TEXT,
                                 "scope": "the one line", "message": f"the one line\n\nThe task is the attached brief: "
                                 f"{len(self.TEXT.encode())} bytes, sha256 {self.sha}."})
        # What a person sees before: who gets it, and which file.
        self.assertIn(f"to runner one ({self.AGENT}), 30 minutes, operation id {self.OPERATION}\n", err)
        self.assertIn(f"bytes, sha256 {self.sha}\n", err)
        self.assertIn("scope: the one line\n", err)
        # The text travels on stdin, and Docker keeps no log.
        argv = self.docker.call_args.args[0]
        self.assertNotIn("the one line", " ".join(argv))
        self.assertEqual(argv[argv.index("--log-driver") + 1], "none")
        self.assertEqual(self.revoke.call_count, 2)
        # A second task has its own lines in the same record.
        other = self.OPERATION.replace("b", "5")
        self.assertEqual(self.send(operation_id=other, answer_to=self.ANSWER)[0], 0)
        self.assertEqual(self.whats(), ["begun", "asked", "sent"] * 2)
        self.assertEqual((self.asked[1]["answerTo"], self.lines()[5]["operationId"]), (self.ANSWER, other))

    def test_the_sum_is_on_the_disk_before_anything_is_granted(self):
        order, last = [], lambda: self.lines()[-1]
        sync, container = os.fsync, self.docker.side_effect

        def at(name, then=lambda *_, **__: None):
            def step(*a, **k):
                order.append((name, last()["what"], last()["briefSha256"], last()["operationId"]))
                return then(*a, **k)
            return step
        ro.creds.side_effect = at("credentials", lambda: dict(CREDS))
        ro.grant.side_effect = at("grant")
        self.docker.side_effect = at("container", container)
        with mock.patch.object(ro.os, "fsync", side_effect=at("disk", sync)):
            rc, line, err = self.send()
        self.assertEqual(rc, 0, err)
        self.assertEqual(order, [(name, what, self.sha, self.OPERATION) for name, what in (
            *[("disk", "begun")] * (1 if os.name == "nt" else 2),  # the line, and the name of the file in its folder
            ("credentials", "begun"), ("grant", "begun"), ("disk", "asked"), ("container", "asked"), ("disk", "sent"))])
        # Without that line there is no grant, and the Lease is given back.
        order.clear()
        self.release.reset_mock()
        self.revoke.reset_mock()
        before = self.lines()
        with mock.patch.object(ro, "_noted", side_effect=OSError("disk full")):
            rc, line, err = self.send(operation_id=self.ANSWER)
        self.assertEqual((rc, line["what"], order, self.revoke.call_count, self.lines()), (2, "not sent", [], 0, before), err)
        self.assertIn(f"{self.record} takes no line that is sure to stay (OSError), so nothing is granted\n", err)
        self.assertEqual(self.release.call_count, 1)

    def test_the_name_of_the_record_is_on_the_disk_before_anything_is_granted(self):
        """A loss of power can take the name of a new file, with every line in it. Only a sync of its folder keeps that."""
        real_open, real_sync, kept = os.open, os.fsync, ro._name_kept
        if os.name == "posix":
            there = self.dir / "there"
            there.mkdir()
            self.record.symlink_to(there / "real.jsonl")  # the folder of the file itself counts
            for fails in (True, False):
                synced = []

                def sync(fd):
                    if os.path.samestat(os.fstat(fd), os.stat(there)):
                        synced.append((ro.grant.call_count, self.whats()))
                        if fails:
                            raise OSError(5, "Input/output error")
                    return real_sync(fd)
                ro.grant.reset_mock()
                self.docker.reset_mock()
                with self.subTest(fails=fails), mock.patch.object(ro.os, "fsync", side_effect=sync):
                    rc, line, err = self.send()
                    self.assertEqual(synced, [(0, ["begun"] if fails else ["begun", "not sent", "begun"])], err)
                    self.assertEqual((rc, line["what"], ro.grant.call_count, self.docker.call_count), (2, "not sent", 0, 0) if fails else (0, "sent", 1, 1), err)
                    self.assertEqual("takes no line that is sure to stay (OSError), so nothing is granted\n" in err, fails)
            self.record.unlink()

        # Windows opens no folder for it: PermissionError, always. That is no error of this command.
        def no_folder(path, *more, **k):
            if os.path.isdir(path):
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, *more, **k)

        def on_windows(path):
            with mock.patch.object(ro.os, "name", "nt"):  # for this step alone: `pathlib` reads that name too
                return kept(path)
        with mock.patch.object(ro.os, "open", side_effect=no_folder), mock.patch.object(ro, "_name_kept", side_effect=on_windows) as asked:
            rc, line, err = self.send()
        self.assertEqual((rc, line["what"], asked.call_count, self.whats()), (0, "sent", 1, ["begun", "asked", "sent"]), err)

    def test_a_try_that_only_began_asked_relay_for_nothing(self):
        """As after a power cut between the grant and the container: what follows is a first try, with a deadline of its own."""
        self.send()
        self.record.write_bytes(self.record.read_bytes().splitlines(True)[0])
        self.assertEqual(self.whats(), ["begun"])
        self.time.return_value += 3600
        self.assertEqual(self.send()[0], 0)
        first, second = self.asked
        self.assertEqual(second, {**first, "deadline": first["deadline"] + 3_600_000})

    def test_the_times_in_the_record_are_utc(self):
        import time
        from datetime import datetime, timezone
        tzset = getattr(time, "tzset", lambda: None)
        self.addCleanup(tzset)  # after the variable is back
        with mock.patch.dict(os.environ, {"TZ": "XST-5"}):
            tzset()
            self.assertEqual(self.send()[0], 0)
        self.assertEqual([one["deadlineAt"] for one in self.lines()], [None] + ["2027-01-15T08:30:00Z"] * 2)
        for one in self.lines():
            self.assertRegex(one["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            away = datetime.now(timezone.utc) - datetime.fromisoformat(one["at"].replace("Z", "+00:00"))
            self.assertLess(abs(away.total_seconds()), 300)

    def test_the_site_is_the_one_that_main_approves(self):
        self.send()
        self.assertEqual(self.git, [["remote"], ["fetch", "-q", "gitea", "+refs/heads/main:refs/remotes/gitea/main"],
                                    ["show", f"refs/remotes/gitea/main:{ro.SITES}"]])
        self.assertTrue((_MOD_PATH.parents[1] / ro.SITES).is_file())
        row = self.approvals["approvals"][0]
        for name, doc in (("none", []), ("two", [row, {"name": "site-two", "publicKey": "k" * 43}]), ("no name", [{**row, "name": None}]),
                          ("an empty name", [{**row, "name": ""}]), ("no key", [{"name": "site-one"}]), ("a short key", [{**row, "publicKey": "k" * 42}]),
                          ("no row", ["site-one"]), ("no list", None)):
            with self.subTest(name):
                self.approvals = {"version": 1, "approvals": doc}
                self.refused("on main does not have exactly one approved site", operation_id=self.ANSWER)
        self.approvals = []
        self.refused("on main does not have exactly one approved site", operation_id=self.ANSWER)
        for words in ("fetch", "show"):
            with self.subTest(words):
                def fails(args, *_, **__):
                    if words in args:
                        raise SystemExit("relay-operator: git ... failed (128)")
                    return self.remotes if "remote" in args else self.json.dumps({"approvals": [row]}).encode()
                ro.run.side_effect = fails
                self.refused("failed (128)", operation_id=self.ANSWER)

    def test_a_clone_without_the_remote_is_told_which_one_and_its_other_name(self):
        for self.remotes in (b"origin\n", b"", b"gitea-old\nmy-gitea\n"):
            with self.subTest(self.remotes):
                self.refused("this clone has no remote named gitea, the name of the forge for these tools; a clone made from the forge calls it origin.")
        self.assertEqual(self.git, [["remote"]] * 3)  # no other one is asked

    def test_the_id_of_a_site_is_the_one_that_relay_makes(self):
        self.assertEqual(ro.installation_of(self.KEY), self.SITE)
        other = _MOD_PATH.parent / "relay_agent_fleet_policy.py"
        if other.exists():  # the same formula stands there for the site's own policy, and may not become another one
            sys.path.insert(0, str(other.parent))
            import relay_agent_fleet_policy
            for key in (self.KEY, "k" * 43, "-_" * 21 + "A"):
                self.assertEqual(ro.installation_of(key), relay_agent_fleet_policy.installation_of(key))

    def refused(self, said, unknown=None, **over):
        """Nothing is granted, no container starts, and the record stays as it is. UNKNOWN is the line of an earlier try without a
        known end: that comes first, with its deadline, and the line says what this try did."""
        before, calls = self.lines(), (self.docker.call_count, self.revoke.call_count)
        rc, line, err = self.send(**over)
        if unknown is not None:
            self.next_step(err, over.get("ask", False), unknown["what"] == "unknown")
            self.assertRegex(line.pop("at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            unknown = {k: v for k, v in unknown.items() if k != "at"} | {"what": "unknown", "thisTry": "not sent", "exit": 6}
        self.assertEqual((rc, line, self.lines()), (2 if unknown is None else 6, unknown, before), err)
        self.assertEqual((self.docker.call_count, self.revoke.call_count), calls)
        self.assertIn("send-task: refused, this try sent nothing: ", err)
        self.assertIn(said, err)

    def test_what_relay_would_refuse_is_refused_before_anything_is_granted(self):
        for over in ({"agent": self.AGENT.upper()}, {"operation_id": "x"}, {"operation_id": self.OPERATION + "\n"}, {"answer_to": "../x"}):
            with self.subTest(over):
                self.refused("must be a lowercase UUID", **over)
        for scope in ("", " ", "two\nlines", "two\rlines", "two\u2028lines", "a\ttab", "a\u200bjoiner", " a space", "a space ", "x" * 257, "\U0001f600" * 129):
            with self.subTest(scope):
                self.refused("--scope must be one line of 1 to 256 characters", scope=scope)
        for minutes in (0, -5, 10081):
            with self.subTest(minutes):
                self.refused("--minutes must be 1 to 10080", minutes=minutes)
        for text in (b"", b" \n\t", b"a\0b", b"x" * 65537):
            with self.subTest(text[:9]):
                self.brief.write_bytes(text)
                self.refused("the file must have text without a NUL, and at most 65536 bytes")
        self.brief.write_bytes(b"SECRETIVE \xff")
        self.refused("the file is no UTF-8 at byte 10")
        self.refused("No such file", brief_file=self.dir / "none.md")
        self.brief.write_bytes(b"x")
        self.refused("No such file", record=self.dir / "none" / "trial.jsonl")
        # The record would be written into the task. By another name too.
        os.link(self.brief, self.dir / "other-name.md")
        for record in (self.brief, self.dir / "other-name.md"):
            with self.subTest(record.name):
                self.refused("--record is the file of the task itself", record=record)
                self.assertEqual(self.brief.read_bytes(), b"x")
        # The limits themselves are good.
        self.brief.write_bytes("\u00fc".encode() * 32768)
        self.assertEqual(self.send(scope="\U0001f600" * 128, minutes=10080)[0], 0)
        self.assertEqual(self.send(scope="x", minutes=1, operation_id=self.ANSWER)[0], 0)

    def test_a_credential_is_found_by_its_line_and_its_word_is_not_told(self):
        ids = f"{self.AGENT}.{self.BUS}"
        bad = {"a key of Relay": (f"rwm1.{ids}.SECRETIVE", f"rmt_{ids}.SECRETIVE", "rak_SECRETIVE_0123456789", "rvl_SECRETIVE_0123456789"),
               "a key": ("sk-SECRETIVE", "sk_SECRETIVE", "lrk_SECRETIVE"), "a login": ("Bearer SECRETIVE", "bearer  SECRETIVE"),
               "a private key": ("-----BEGIN OTHER " + "PRIVATE KEY-----\nSECRETIVE",),
               "a name with its value": ("token=SECRETIVE", "API_KEY : SECRETIVE", 'password: "SECRETIVE words"', "a secret:\nSECRETIVE")}
        for what, texts in bad.items():
            for text in texts:
                with self.subTest(text):
                    self.brief.write_text(f"first\n\n{text}\n", "utf-8")
                    self.refused(f"Relay refuses the file, line 3: {what}\n")
        self.brief.write_text("x")
        self.refused("Relay refuses the scope, line 1: a name with its value", scope="a token: SECRETIVE")
        self.refused("Relay refuses the scope, line 1: a name with its value", scope="a new password:")  # with what follows it
        # What its filter leaves as it is, it takes.
        self.brief.write_text("token: [redacted], Bearer [redacted] risk-free, rak_0123abcd, tokens = 5, a password\n", "utf-8")
        self.assertEqual(self.send()[0], 0)

    def test_a_task_that_was_sent_is_not_sent_again_and_has_its_first_receipt(self):
        first = self.send()[1]
        self.approvals, calls = [], (len(self.git), self.docker.call_count, self.revoke.call_count)
        rc, line, err = self.send()
        self.assertEqual((rc, line, len(self.lines())), (0, first, 3))
        self.assertEqual((len(self.git), self.docker.call_count, self.revoke.call_count), calls)
        self.assertIn("nothing is sent now", err)

    def test_an_operation_id_belongs_to_one_task(self):
        for what, told in (("sent", self.sent), ("unknown", b""), ("not sent", {"outcome": "not sent"})):
            self.record.unlink(missing_ok=True)
            self.brief.write_bytes(self.TEXT.encode())
            self.says(0, told)
            first = self.send()[1]
            self.assertEqual(first["what"], what)
            unknown = first if what == "unknown" else None
            for over, said in (({"agent": self.BUS}, "agentId"), ({"name": "runner two"}, "agentName"), ({"scope": "another"}, "scopeSha256"),
                               ({"minutes": 31}, "minutes"), ({"answer_to": self.ANSWER}, "answerTo")):
                with self.subTest(what, over=over):
                    self.refused(f"this operation id belongs to a task with another {said}, since ", unknown, **over)
            self.brief.write_bytes(self.TEXT.replace("second", "fourth").encode())  # as long as before
            self.refused("this operation id belongs to a task with another briefSha256, since ", unknown)
        # One line is enough, as after a power cut.
        lines = self.record.read_bytes().splitlines(True)
        self.record.write_bytes(lines[0])
        self.refused("this operation id belongs to a task with another briefSha256, since ")
        self.record.write_bytes(lines[1])
        self.refused("this operation id belongs to a task with another briefSha256, since ", self.lines()[0])

    def test_without_the_option_an_open_try_asks_and_sends_nothing(self):
        """A person looks in Relay instead: the option rests on an order of Relay's checks (docs/runbooks/relay.md)."""
        ros, asked = ro._session_module(), {"what": "asked"}
        for name, inside, told, gone, cut, revoked in (
                ("no answer", 6, {"outcome": "unknown"}, True, 3, True), ("the text is open too", 8, {"outcome": "unknown"}, True, 3, True),
                ("the membership may stand", 6, {"outcome": "unknown"}, False, 3, False), ("killed in the container", 0, self.sent, True, 2, False)):
            with self.subTest(name):
                self.record.unlink(missing_ok=True)
                self.says(inside, told)
                self.revoke.side_effect = [ro.REVOKED, ro.REVOKED if gone else "1 memberships, 0 sessions"]
                self.send()
                self.revoke.side_effect = None
                lines = self.record.read_bytes().splitlines(True)[:cut]
                self.record.write_bytes(b"".join(lines + lines[:1]))  # and a later try that only began, as after a power cut
                before, open_try = self.record.read_bytes(), self.json.loads(lines[-1])
                self.git.clear()
                for handle in (self.docker, self.revoke, ro.grant, ros.lease_acquire):
                    handle.reset_mock()
                approvals, self.approvals = self.approvals, []  # nobody asks for it
                rc, line, err = self.send()
                self.approvals = approvals
                self.assertEqual((rc, {**line, "at": None}), (6, {**open_try, "at": None, "what": "unknown", "thisTry": "not sent", "exit": 6}), err)
                self.assertIn("send-task: nothing is asked and nothing is sent now: the last try with this operation id has no known end\n", err)
                self.next_step(err, revoked=revoked)
                self.assertEqual((self.record.read_bytes(), self.git), (before, []))
                self.assertEqual([handle.call_count for handle in (self.docker, self.revoke, ro.grant, ros.lease_acquire)], [0] * 4)
                # It is not in Relay: the same file with a new id is a first try.
                self.says(0, self.sent)
                rc, line, err = self.send(operation_id=self.ANSWER)
                self.assertEqual((rc, line["what"], self.asked[-1]["again"], self.asked[-1]["operationId"]), (0, "sent", False, self.ANSWER), err)

    def test_the_option_changes_no_first_try(self):
        for ask in (False, True):
            self.record.unlink(missing_ok=True)
            self.assertEqual(self.send(ask=ask)[0], 0)
            self.assertEqual((self.send(ask=ask)[0], self.docker.call_count), (0, ask + 1))  # sent is sent
        self.assertEqual(self.asked[0], self.asked[1])
        self.assertIs(self.asked[1]["again"], False)
        for ask, gone in ((False, True), (False, False), (True, True)):
            with self.subTest(ask=ask, gone=gone):
                self.record.unlink()
                self.says(6, {"outcome": "unknown"})
                self.revoke.side_effect = [ro.REVOKED, ro.REVOKED if gone else "1 memberships, 0 sessions"]
                rc, line, err = self.send(ask=ask)
                self.assertEqual((rc, line["what"]), (6 if gone else 3, "unknown"), err)
                self.next_step(err, ask, gone)

    def test_a_repeat_that_fails_here_leaves_an_open_try_open(self):
        """Relay may have the task since the first try. What fails now on this side says nothing of that."""
        self.says(6, {"outcome": "unknown"})
        first, approvals = self.send()[1], self.approvals
        self.time.return_value += 3600
        for name, said, over in (("the approval is gone", "does not have exactly one approved site", {}),
                                 ("main cannot be fetched", "failed (128)", {}), ("no remote", "no remote named gitea", {}),
                                 ("the file is gone", "No such file", {"brief_file": self.dir / "none.md"}),
                                 ("no time", "--minutes must be 1", {"minutes": 0})):
            with self.subTest(name):
                self.approvals = [] if "approval" in name else approvals
                self.remotes = b"" if name == "no remote" else b"gitea\n"
                ro.run.side_effect = self.main if "fetched" not in name else (
                    lambda args, *_, **__: b"gitea" if "remote" in args else (_ for _ in ()).throw(SystemExit("git fetch failed (128)")))
                self.refused(said, first, ask=True, **over)
                if over:  # what is wrong with the command itself comes first without the option too
                    self.refused(said, first, **over)
        self.approvals, self.remotes, ro.run.side_effect = approvals, b"gitea\n", self.main
        # The Lease is not free: 7 as always, and the line has both.
        ros = ro._session_module()
        ros.lease_acquire.side_effect = ros.LeaseLost("held")
        rc, line, err = self.send(ask=True)
        self.assertEqual((rc, line["what"], line["thisTry"], line["deadline"]), (7, "unknown", "not sent", first["deadline"]), err)
        ros.lease_acquire.side_effect = None
        # Put right, the same command gets the first receipt.
        self.says(0, {**self.sent, "replayed": True})
        rc, line, err = self.send(ask=True)
        self.assertEqual((rc, line["what"], line["deadline"]), (0, "sent", first["deadline"]), err)
        self.assertEqual(self.asked[1], {**self.asked[0], "again": True})

    def test_when_it_is_not_known_the_option_asks_again_with_the_same_deadline(self):
        for name, rc, told in (("no answer", 6, {"outcome": "unknown"}), ("nothing said", 125, b""), ("no JSON", 0, b"SECRETIVE"),
                               ("no object", 0, []), ("another word", 0, {"outcome": "SECRETIVE"}), ("no outcome", 0, {}),
                               ("no ids", 0, {"outcome": "sent"}), ("an id that is none", 0, {**self.sent, "messageId": "SECRETIVE"}),
                               ("too long", 0, subprocess.TimeoutExpired("docker", 300)), ("stopped", 0, KeyboardInterrupt())):
            with self.subTest(name):
                self.record.unlink(missing_ok=True)
                self.asked.clear()
                self.time.return_value = 1_800_000_000.5
                self.says(rc, told)
                rc, line, err = self.send()
                self.assertEqual((rc, line["what"], line["thisTry"], line["exit"], self.whats()), (6, "unknown", "unknown", 6, ["begun", "asked", "unknown"]), err)
                self.next_step(err)
                # A try that only began, as after a power cut, settles nothing either.
                with self.record.open("ab") as file:
                    file.write(self.record.read_bytes().splitlines(True)[0])
                # Long after the deadline too: it is a part of what Relay compares.
                self.time.return_value += 10 ** 6
                self.says(0, {**self.sent, "replayed": True})
                rc, line, err = self.send(ask=True)
                self.assertEqual((rc, line["what"], line["replayed"]), (0, "sent", True), err)
                first, second = self.asked
                self.assertEqual(second, {**first, "again": True})
        # A record that ends with `asked`, as after a power cut, says the same.
        self.asked.clear()
        self.record.write_text("\n".join(self.record.read_text().splitlines()[:2]) + "\n")
        self.assertEqual(self.whats(), ["begun", "asked"])
        self.assertEqual(self.send(ask=True)[0], 0)
        self.assertEqual(self.asked, [second])

    def test_a_task_that_was_not_sent_can_be_sent_with_the_same_id(self):
        self.says(2, {"outcome": "not sent", "unused": False})
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"], self.whats()), (2, "not sent", ["begun", "asked", "not sent"]), err)
        self.assertFalse({"unused", "thisTry"} & line.keys())
        self.time.return_value += 3600
        self.says(0, self.sent)
        self.assertEqual(self.send()[0], 0)
        first, second = self.asked
        self.assertEqual(second, {**first, "deadline": first["deadline"] + 3_600_000})  # a first try once more

    def test_a_refusal_says_nothing_of_an_earlier_try_unless_relay_has_looked_for_it(self):
        self.says(6, {"outcome": "unknown"})
        self.send()
        for rc, told in ((2, {"outcome": "not sent"}), (2, {"outcome": "not sent", "unused": False}), (1, {"outcome": "not sent"})):
            self.says(rc, told)
            rc, line, err = self.send(ask=True)
            self.assertEqual((rc, line["what"], line["thisTry"], self.lines()[-1]["what"]), (6, "unknown", "not sent", "unknown"), err)
            self.next_step(err, ask=True)
        self.says(2, {"outcome": "not sent", "unused": True})
        self.assertEqual((self.send(ask=True)[0], self.lines()[-1]["what"]), (2, "not sent"))
        self.time.return_value += 3600
        self.says(0, self.sent)
        self.assertEqual(self.send()[0], 0)
        self.assertEqual(self.asked[-1], {**self.asked[0], "deadline": self.asked[0]["deadline"] + 3_600_000})  # a first try once more

    def test_a_record_that_takes_no_line_still_says_what_is_open(self):
        import builtins
        real = open

        def read_only(path, mode="r", *more, **k):
            if str(path) == str(self.record) and set(mode) & set("wa+"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, mode, *more, **k)
        with mock.patch.object(builtins, "open", side_effect=read_only):
            self.refused("Permission denied")
        self.says(6, {"outcome": "unknown"})
        first = self.send()[1]
        with mock.patch.object(builtins, "open", side_effect=read_only):
            self.refused("Permission denied", first, ask=True)
            rc, line, err = self.send()  # without the option no line is wanted, so nothing is wrong here
            self.assertEqual((rc, "nothing is asked and nothing is sent now" in err, "refused" in err, len(self.lines())), (6, True, False, 3), err)
        self.says(0, {**self.sent, "replayed": True})
        sent = self.send(ask=True)[1]
        with mock.patch.object(builtins, "open", side_effect=read_only):
            rc, line, err = self.send()
        self.assertEqual((rc, line), (6, sent), err)
        self.assertIn(f"could not be confirmed on the disk, in {self.record} (PermissionError), and may be missing there: keep the printed one\n", err)

    def test_without_kubectl_there_is_no_lease(self):
        """A refusal, and not the 7 of a Lease that is not free: the watch of a run reads from the code and the words whether the
        identity may still be admin, and would ask for a revoke that nobody needs."""
        spec = importlib.util.spec_from_file_location("trial_check_beside", _MOD_PATH.parent / "relay_agent_trial_check.py")
        watch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watch)
        ros, said = ro._session_module(), io.StringIO()

        def called():
            said.seek(0)
            said.truncate()
            with mock.patch.object(sys, "stderr", said):
                rc = ro.call(["me"])
            return rc, watch.authority_left(rc, said.getvalue())
        for error in (FileNotFoundError(2, "No such file or directory", "kubectl"), ValueError("no JSON")):
            with self.subTest(type(error).__name__):
                ros.lease_acquire.side_effect = error
                rc, line, err = self.send()
                self.assertEqual((rc, line["what"], line["exit"], self.lines()), (2, "not sent", 2, []), err)
                self.assertIn(f"relay-operator: refused, nothing was granted or sent: the Lease could not be taken ({type(error).__name__}: ", err)
                self.assertEqual(called(), (2, False))
        ros.lease_acquire.side_effect = ros.LeaseLost("held")
        self.assertEqual(called(), (7, False))
        self.assertEqual((self.docker.call_count, self.revoke.call_count, self.release.call_count), (0, 0, 0))
        # The 7 of a membership that was left standing is another one, for the watch too.
        ros.lease_acquire.side_effect, ros.lease_secure.return_value = None, None
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        self.assertEqual(called(), (7, True))
        # An earlier try without a known end stays what it is.
        ros.lease_secure.return_value = True
        self.says(6, {"outcome": "unknown"})
        self.assertEqual(self.send()[0], 6)
        ros.lease_acquire.side_effect = ValueError("no JSON")
        rc, line, err = self.send(ask=True)
        self.assertEqual((rc, line["what"], line["thisTry"], line["exit"]), (6, "unknown", "not sent", 6), err)

    def test_what_another_command_prints_is_not_lost_as_a_success(self):
        """`call enrollment-token` prints the only copy of a token. With no stdout to print it on, that is no 0."""
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b"")
        closed = io.TextIOWrapper(io.BytesIO())
        closed.close()
        with mock.patch.object(sys, "argv", ["relay-operator.py", "call", "enrollment-token", "x"]):
            for name, gone in (("none", None), ("closed", closed)):
                with self.subTest(name), mock.patch.object(sys, "stdout", gone), mock.patch.object(sys, "stderr", io.StringIO()) as err:
                    self.assertEqual(ro.main(), 120)
                    self.assertIn("relay-operator: THE OUTPUT OF THIS CALL IS LOST: stdout did not take it. What the call did stays done\n", err.getvalue())
            self.assertEqual(ro.main(), 0)
            # A command that printed nothing has lost nothing.
            self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
            with mock.patch.object(sys, "stdout", None):
                self.assertEqual(ro.main(), 0)

    def test_the_exit_code_tells_what_is_not_closed_and_the_line_the_outcome(self):
        unknown, refused = {"outcome": "unknown"}, {"outcome": "not sent"}
        for told, what in ((self.sent, "sent"), (unknown, "unknown"), (refused, "not sent")):
            for inside, gone, rc in ((8, True, 8), (8, False, 3), (0, False, 3)):
                with self.subTest(what, inside=inside, gone=gone):
                    self.record.unlink(missing_ok=True)
                    self.says(inside, told)
                    self.revoke.side_effect = [ro.REVOKED, ro.REVOKED if gone else "1 memberships, 0 sessions"]
                    got, line, err = self.send()
                    self.assertEqual((got, line["what"], line["exit"], self.lines()[-1]["exit"]), (rc, what, rc, rc), err)
        self.revoke.side_effect = None
        self.says(4, self.sent)
        self.assertEqual(self.send(operation_id=self.ANSWER)[0], 4)

    def test_a_login_that_was_not_ended_stands_in_the_line_whatever_the_code_is(self):
        """5 is the code for it only when nothing else failed."""
        cases = ((0, self.sent, 5), (4, self.sent, 4), (8, self.sent, 8), (2, {"outcome": "not sent"}, 2), (6, {"outcome": "unknown"}, 6), (0, b"", 6))
        for ends, more in ((SystemExit("kcadm failed"), {"keycloakLogin": "not ended"}), (None, {})):
            ro.end_sso.side_effect = ends
            for inside, told, rc in cases:
                rc = 0 if rc == 5 and not more else rc
                with self.subTest(more=more, inside=inside, rc=rc):
                    self.record.unlink(missing_ok=True)
                    self.says(inside, told)
                    got, line, err = self.send()
                    self.assertEqual((got, line["exit"], self.lines()[-1]), (rc, rc, line), err)
                    self.assertEqual({k: v for k, v in line.items() if k == "keycloakLogin"}, more)
                    self.assertEqual("Keycloak logout failed" in err, bool(more))
        # It is of the try that left it. The next one says what it did itself, here and in the record.
        ro.end_sso.side_effect = SystemExit("kcadm failed")
        self.record.unlink()
        self.says(6, {"outcome": "unknown"})
        first = self.send()[1]
        self.assertEqual(first["keycloakLogin"], "not ended")
        approvals, self.approvals = self.approvals, []
        for ask in (False, True):
            rc, line, err = self.send(ask=ask)
            self.assertEqual((rc, line["what"], line["thisTry"], "keycloakLogin" in line), (6, "unknown", "not sent", False), err)
        self.approvals, ro.end_sso.side_effect = approvals, None
        self.assertNotIn("keycloakLogin", self.send(ask=True)[1])
        # A membership that stands comes before it, and its `revoke` by hand ends the login too.
        ro.end_sso.side_effect = SystemExit("kcadm failed")
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        self.assertEqual(self.send(ask=True)[0], 3)

    def test_what_the_container_said_before_its_time_was_up_is_not_thrown_away(self):
        def ran_out(told, rc=None):
            out = told if told is None or isinstance(told, bytes) else self.json.dumps(told).encode() + b"\n"
            self.says(rc, subprocess.TimeoutExpired("docker", 300, output=out, stderr=b"its words\n"))
        open_text, unknown, refused = {"notClosed": True}, {"outcome": "unknown"}, {"outcome": "not sent"}
        for name, told, what, rc in (("a receipt", self.sent, "sent", 4), ("a refusal", refused, "not sent", 2), ("no answer", unknown, "unknown", 6),
                                     ("nothing", None, "unknown", 6), ("half a line", b'{"outcome": "se', "unknown", 6),
                                     ("a receipt, and the text is open", {**self.sent, **open_text}, "sent", 8),
                                     ("a refusal, and the text is open", {**refused, **open_text}, "not sent", 8),
                                     ("no answer, and the text is open", {**unknown, **open_text}, "unknown", 8)):
            with self.subTest(name):
                self.record.unlink(missing_ok=True)
                ran_out(told)
                got, line, err = self.send()
                self.assertEqual((got, line["what"], line["exit"], self.lines()[-1]), (rc, what, rc, line), err)
                self.assertNotIn("notClosed", line)
                self.assertIn("its words\nrelay-operator: SystemExit: the admin call exceeded 300s\n", err)
                self.assertIn("relay-operator: revoked (0 memberships, 0 sessions)\n", err)
                if what == "sent":  # so a repeat asks nobody
                    self.assertEqual({k: line[k] for k in ("busId", "threadId", "messageId")}, {k: self.sent[k] for k in ("busId", "threadId", "messageId")})
                    calls = self.docker.call_count
                    self.assertEqual((self.send()[:2], self.docker.call_count), ((0, line), calls))
        # For every other command too: a token is out before the logout, and there is no other copy.
        self.docker.side_effect = subprocess.TimeoutExpired("docker", 300, output=b"the-token", stderr=None)
        self.out.buffer.seek(0)
        self.out.buffer.truncate()
        self.assertEqual((ro.call(["enrollment-token", "x"]), self.out.buffer.getvalue()), (1, b"the-token"))

    def test_a_receipt_stands_whatever_ends_the_container_after_it(self):
        for inside in (1, 2, 125, 137):
            with self.subTest(inside):
                self.record.unlink(missing_ok=True)
                self.says(inside, self.sent)
                rc, line, err = self.send()
                self.assertEqual((rc, line["what"], line["exit"]), (4, "sent", 4), err)

    def test_a_membership_that_was_left_standing_is_a_3_whatever_became_of_the_task(self):
        ros = ro._session_module()
        for told, what in ((self.sent, "sent"), ({"outcome": "unknown"}, "unknown"), ({"outcome": "not sent"}, "not sent")):
            for owned in (False, None):  # another run has the Lease, or the API did not say
                for inside in (0, 2, 6, 8):
                    with self.subTest(what, owned=owned, inside=inside):
                        self.record.unlink(missing_ok=True)
                        self.revoke.reset_mock()
                        ros.lease_secure.return_value = owned
                        self.says(inside, told)
                        got, line, err = self.send()
                        self.assertEqual((got, line["what"], line["exit"], self.lines()[-1]["exit"]), (3, what, 3, 3), err)
                        self.assertEqual(self.revoke.call_count, 1)  # the one before the grant
                        self.assertIn("not revoking: run `relay-operator.py revoke` once the Lease is free", err)
        # Before the container too: the grant may have gone through.
        ro.grant.side_effect = SystemExit("kubectl exec failed")
        rc, line, err = self.send(operation_id=self.ANSWER)
        self.assertEqual((rc, line["what"], line["exit"]), (3, "not sent", 3), err)
        ro.grant.side_effect = None
        # The code of `call` itself is what it was.
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        self.assertEqual(ro.call(["me"]), 7)

    def test_a_lease_that_was_not_released_says_nothing_of_the_membership(self):
        for name, released in (("not ours any more", {"return_value": False}), ("an error", {"side_effect": SystemExit("timed out")})):
            self.release.configure_mock(**{"side_effect": None, **released})
            for inside, told, rc in ((0, self.sent, 7), (8, self.sent, 8), (6, {"outcome": "unknown"}, 6), (2, {"outcome": "not sent"}, 2)):
                with self.subTest(name, inside=inside):
                    self.record.unlink(missing_ok=True)
                    self.revoke.reset_mock()
                    self.says(inside, told)
                    got, line, err = self.send()
                    self.assertEqual((got, line["what"], line["exit"]), (rc, told["outcome"], rc), err)
                    self.assertEqual(self.revoke.call_count, 2)
                    self.assertIn("relay-operator: revoked (0 memberships, 0 sessions)\n", err)

    def test_the_receipt_of_an_earlier_try_says_how_that_one_ended(self):
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        first = self.send()[1]
        rc, line, err = self.send()
        self.assertEqual((rc, line, line["exit"]), (0, first, 3))
        self.assertIn("sent already, and nothing is sent now. This is the receipt; its line gives that try the exit code 3\n", err)

    def test_nothing_was_sent_when_no_container_started(self):
        ros = ro._session_module()
        ros.lease_acquire.side_effect = ros.LeaseLost("held")
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"], line["exit"], self.lines()), (7, "not sent", 7, []), err)
        ros.lease_acquire.side_effect = None
        ro.counts.side_effect = SystemExit("psql failed")
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"], self.whats(), self.docker.call_count), (2, "not sent", ["begun", "not sent"], 0), err)
        ro.counts.side_effect = None
        # Nor when the line that says so cannot be written. The membership is there by then, and is taken away.
        real = ro._noted

        def no_asked(path, line):
            if line["what"] == "asked":
                raise OSError("disk full")
            real(path, line)
        with mock.patch.object(ro, "_noted", side_effect=no_asked):
            rc, line, err = self.send()
        self.assertEqual((rc, line["what"], self.whats(), self.docker.call_count), (2, "not sent", ["begun", "not sent"] * 2, 0), err)
        self.assertEqual(self.revoke.call_count, 4)

    def test_an_outcome_without_its_line_stands_in_the_printed_one(self):
        real, calls = ro._noted, []

        def once(path, line):
            calls.append(line["what"])
            if len(calls) == 3:
                raise OSError("disk full")
            real(path, line)
        with mock.patch.object(ro, "_noted", side_effect=once):
            rc, line, err = self.send()
        self.assertEqual((rc, line["what"], line["exit"], calls), (6, "sent", 6, ["begun", "asked", "sent"]))
        self.assertNotIn("NOT KNOWN", err)
        self.assertIn(f"send-task: the line of the outcome could not be confirmed on the disk, in {self.record} (OSError), and may be missing there: "
                      "keep the printed one\n", err)
        # The printed line is the only receipt then. The same command sends nothing, and does not know.
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"], self.whats(), self.docker.call_count), (6, "unknown", ["begun", "asked"], 1), err)
        self.next_step(err, revoked=False)
        self.says(0, {**self.sent, "replayed": True})
        self.assertEqual((self.send(ask=True)[0], self.whats(), self.asked[1]["again"]), (0, ["begun", "asked"] * 2 + ["sent"], True))

    def test_a_line_that_may_not_be_on_the_disk_is_confirmed_before_it_is_handed_on(self):
        """The line was written, and the sync after it failed. A repeat finds it in the file."""
        calls, asked, last = [], lambda: self.docker.call_count, 3 if os.name == "nt" else 4  # two lines before it, and the record's name
        with mock.patch.object(ro.os, "fsync", side_effect=lambda _: calls.append(1) or len(calls) < last or (_ for _ in ()).throw(OSError("disk"))):
            rc, line, err = self.send()
        self.assertEqual((rc, line["what"], line["exit"], self.whats(), self.lines()[-1]["exit"]), (6, "sent", 6, ["begun", "asked", "sent"], 0))
        self.assertIn("could not be confirmed on the disk", err)
        before = self.record.read_bytes()
        for fails, wanted in ((OSError("disk"), 6), (None, 0)):
            with self.subTest(wanted), mock.patch.object(ro.os, "fsync", side_effect=fails) as sync:
                rc, line, err = self.send()
                self.assertEqual((rc, line, sync.call_count), (wanted, self.lines()[-1], 1), err)
                self.assertIn("its line gives that try the exit code 0\n", err)
                self.assertEqual("could not be confirmed on the disk" in err, wanted == 6)
        self.assertEqual((self.record.read_bytes(), asked()), (before, 1))

    def test_the_rest_of_a_line_after_a_crash_ends_nothing_and_hides_nothing(self):
        import hashlib
        self.assertEqual(self.send(operation_id=self.ANSWER)[0], 0)
        before = self.record.read_bytes() + b'{"what": "as'
        self.record.write_bytes(before)
        rc, _, err = self.send()
        self.assertEqual(rc, 0, err)
        self.assertIn(f"line 4 of {self.record} cannot be read, and is left out\n", err)
        raw = self.record.read_bytes()
        self.assertTrue(raw.startswith(before + b'\n{"at": '))
        self.assertEqual(raw.count(b"\n"), 7)
        self.assertEqual(self.send()[2].count("nothing is sent now"), 1)
        self.assertEqual(hashlib.sha256(raw).digest(), hashlib.sha256(self.record.read_bytes()).digest())

    def test_a_row_without_the_mark_of_its_try_makes_it_no_record_of_this_version(self):
        self.says(6, {"outcome": "unknown"})
        self.send()
        lines = self.record.read_bytes().splitlines(True)
        bare = [self.json.dumps({k: v for k, v in self.json.loads(line).items() if k != "try"}).encode() + b"\n" for line in lines]
        for name, rows, at in (("all", bare, 1), ("one of this task", [*lines, bare[2]], 4), ("no object", [*lines, b"[]\n"], 4),
                               ("one of another task", [bare[2].replace(self.OPERATION.encode(), self.ANSWER.encode()), *lines], 1)):
            with self.subTest(name):
                self.record.write_bytes(b"".join(rows))
                self.refused(f"{self.record} is not a record of this version: line {at} has no `try`\nrelay-operator: send-task: the record was not read, "
                             "so this says nothing of an earlier try: put that right, and keep the operation id\n")

    def test_the_record_is_locked_from_the_first_look_to_the_last_words(self):
        seen, lock = [], pathlib.Path(f"{self.record}.lock")

        def is_free():
            fd = os.open(lock, os.O_RDWR | os.O_CREAT)
            try:
                return ro._locked(fd)
            finally:
                os.close(fd)

        def watched(name):
            real = getattr(ro, name)
            return mock.patch.object(ro, name, side_effect=lambda *a, **k: seen.append((name, is_free())) or real(*a, **k))
        with watched("_tries"), watched("_noted"), watched("_last"):
            self.assertEqual(self.send()[0], 0)
        self.assertEqual(seen, [(name, False) for name in ("_tries", "_noted", "_noted", "_noted", "_last")])
        self.assertTrue(is_free())
        self.assertEqual(lock.read_bytes(), b"")
        # A lock that cannot be had for another reason is no other call, and nothing was read.
        with mock.patch.object(ro, "_locked", side_effect=OSError(37, "No locks available")):
            self.refused("No locks available\nrelay-operator: send-task: the record was not read, so this says nothing of an earlier try")

    def test_a_record_with_a_second_name_is_refused(self):
        """A hard link is another name of the same file, and would have a lock of its own."""
        self.says(6, {"outcome": "unknown"})
        self.send()
        before, calls, other = self.record.read_bytes(), self.docker.call_count, self.dir / "other.jsonl"
        os.link(self.record, other)
        for name in (self.record, other):
            with self.subTest(name.name):
                self.refused(f"{name} is a file with 2 names (hard links), and a lock for each of them would not keep two calls apart: leave it one name\n"
                             "relay-operator: send-task: the record was not read, so this says nothing of an earlier try: put that right, and keep the operation id\n",
                             record=name)
        self.assertEqual((self.record.read_bytes(), self.docker.call_count), (before, calls))
        other.unlink()
        self.says(0, {**self.sent, "replayed": True})
        self.assertEqual(self.send(ask=True)[0], 0)

    def test_what_the_lock_is_on_each_system(self):
        """Windows has a library of its own for it. Here stands what it is asked, and that its word for a taken lock is understood."""
        import types
        theirs = types.SimpleNamespace(LK_NBLCK=2, locking=mock.Mock())
        with mock.patch.object(ro.os, "name", "nt"), mock.patch.dict(sys.modules, {"msvcrt": theirs}):
            self.assertIs(ro._locked(9), True)
            theirs.locking.assert_called_once_with(9, 2, 1)
            theirs.locking.side_effect = PermissionError(13, "Permission denied")
            self.assertIs(ro._locked(9), False)
            theirs.locking.side_effect = OSError(22, "Invalid argument")
            self.assertRaises(OSError, ro._locked, 9)
        theirs = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=mock.Mock())
        with mock.patch.object(ro.os, "name", "posix"), mock.patch.dict(sys.modules, {"fcntl": theirs}):
            self.assertIs(ro._locked(9), True)
            theirs.flock.assert_called_once_with(9, 6)
            theirs.flock.side_effect = BlockingIOError(11, "Resource temporarily unavailable")
            self.assertIs(ro._locked(9), False)
            theirs.flock.side_effect = OSError(37, "No locks available")
            self.assertRaises(OSError, ro._locked, 9)

    def test_a_grant_whose_end_is_not_known_is_a_3_for_every_call(self):
        """Relay writes the membership by itself, whatever became of the command. So it can come after the revoke that found none."""
        import signal
        for name, ends in (("no answer", SystemExit("kubectl ... timed out after 120s")),
                           ("a signal", lambda *_: signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None))):
            with self.subTest(name):
                self.record.unlink(missing_ok=True)
                self.revoke.reset_mock()
                ro.grant.side_effect = ends
                rc, line, err = self.send()
                self.assertEqual((rc, line["what"], line["exit"], self.whats()), (3, "not sent", 3, ["begun", "not sent"]), err)
                self.assertIn("Its membership may still come, also when 0 memberships are read below: run `relay-operator.py revoke` once", err)
                self.assertIn("relay-operator: revoked (0 memberships, 0 sessions)\n", err)
                self.assertEqual((self.revoke.call_count, self.docker.call_count), (2, 0))
                self.assertEqual(ro.call(["me"]), 3)
        # What fails after the grant has ended is no 3, when the revoke is confirmed.
        ro.grant.side_effect, ro.counts.side_effect = None, SystemExit("psql failed")
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"]), (2, "not sent"), err)
        self.assertNotIn("may still come", err)
        self.assertEqual(ro.call(["me"]), 1)

    def test_a_signal_while_an_error_is_told_hides_no_3(self):
        import signal
        told, heard = [], []

        class Interrupted(io.StringIO):
            def write(self, words):
                if "psql failed" in words:
                    told.append(words)
                    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                return super().write(words)
        ro.counts.side_effect = SystemExit("psql failed")
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        with mock.patch.object(sys, "stderr", Interrupted()):
            self.assertEqual(ro.call(["me"], on_deferred=heard.append), 3)
        self.assertEqual((len(told), heard, self.release.call_count), (1, [1], 1))

    def handlers(self):
        """What stands for the two signals now, which is put back after the test whatever it does."""
        import signal
        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        for s, h in before.items():
            self.addCleanup(signal.signal, s, h)
        return before

    def test_a_signal_while_the_last_output_is_sent_hides_no_code(self):
        import signal
        before, acquire = self.handlers(), ro._session_module().lease_acquire
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"an answer\n", stderr=b"")
        for rc, held in ((3, None), (7, ro._session_module().LeaseLost("held"))):
            for name in ("stdout", "stderr"):
                for one in before:
                    with self.subTest(rc=rc, stream=name, signal=one.name):
                        stream, sent = getattr(sys, name), []
                        sys.stderr.seek(0)
                        sys.stderr.truncate()
                        self.release.reset_mock()
                        acquire.side_effect = held
                        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]

                        def last(real=stream.flush):
                            if (held or self.release.called) and not sent:
                                sent.append(one)
                                self.assertTrue(callable(signal.getsignal(one)))  # else it would end the tests as well
                                signal.raise_signal(one)
                            return real()
                        with mock.patch.object(stream, "flush", side_effect=last):
                            try:
                                self.assertEqual(ro.call(["me"]), rc)
                            except (KeyboardInterrupt, ro._Interrupted):
                                self.fail("the signal ended the call")
                        self.assertEqual(sent, [one])
                        self.assertIn("relay-operator: 1 signal(s) deferred until cleanup finished\n", sys.stderr.getvalue())
                        self.assertEqual({s: signal.getsignal(s) for s in before}, before)
        # Whatever that output does, the handlers and the streams are those of before.
        streams = sys.stdout, sys.stderr
        with mock.patch.object(sys.stderr, "flush", side_effect=RuntimeError("no stream")), self.assertRaises(RuntimeError):
            ro.call(["me"])
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)
        self.assertEqual((sys.stdout, sys.stderr), streams)

    def test_a_lock_that_cannot_be_closed_changes_nothing(self):
        import signal
        before, real, lock = self.handlers(), os.close, []
        for free, error, rc in ((True, OSError(5, "Input/output error"), 3), (False, OSError(5, "Input/output error"), 7), (True, RuntimeError("another"), None)):
            with self.subTest(free=free, error=type(error).__name__):
                self.record.unlink(missing_ok=True)
                self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]

                def close(fd):
                    real(fd)
                    if fd in lock:
                        lock.remove(fd)
                        raise error
                with mock.patch.object(ro, "_locked", side_effect=lambda fd: lock.append(fd) or free), mock.patch.object(ro.os, "close", side_effect=close):
                    if rc is None:
                        self.assertRaises(RuntimeError, self.send)
                    else:
                        told, line, err = self.send()
                        self.assertEqual((told, line and line["what"], line and line["exit"]), (rc, *(("sent", 3) if free else (None, None))), err)
                self.assertEqual(lock, [])
                self.assertEqual(self.whats(), ["begun", "asked", "sent"] if free else [])
                self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_a_signal_after_the_call_hides_neither_the_outcome_nor_its_code(self):
        import signal
        both = (signal.SIGINT, signal.SIGTERM)
        before = [signal.getsignal(s) for s in both]

        def ended(**over):
            try:
                return self.send(**over)
            except KeyboardInterrupt:
                self.fail("the signal ended the command")  # and not all the tests
        for at in ("_noted", "_last"):
            with self.subTest(at):
                real = getattr(ro, at)

                def meanwhile(*given):
                    line = given[-1] if at == "_noted" else given[0]
                    if line is not None and line["what"] == "sent":
                        for s in both:
                            self.assertTrue(callable(signal.getsignal(s)))  # else it would end the tests as well
                            signal.raise_signal(s)
                    return real(*given)
                self.record.unlink(missing_ok=True)
                self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
                with mock.patch.object(ro, at, side_effect=meanwhile):
                    rc, line, err = ended()
                self.assertEqual((rc, line["what"], line["exit"], self.lines()[-1]), (3, "sent", 3, line), err)
                self.assertIn("send-task: 2 signal(s) waited until the outcome was told. The exit code is that of the outcome\n", err)
                self.assertEqual([signal.getsignal(s) for s in both], before)
        self.revoke.side_effect = None
        # Before `call` it ends the command, and right at its start too. Nothing is granted then.
        for handle in (self.docker, self.revoke, ro._session_module().lease_acquire):
            handle.reset_mock()
        real = ro.call
        with mock.patch.object(ro, "approved_site", side_effect=lambda: signal.raise_signal(signal.SIGINT)), self.assertRaises(KeyboardInterrupt):
            self.send(operation_id=self.ANSWER)
        with mock.patch.object(ro, "call", side_effect=lambda *a, **k: signal.raise_signal(signal.SIGINT) or real(*a, **k)):
            rc, line, err = ended(operation_id=self.ANSWER)
        self.assertEqual((rc, line["what"]), (2, "not sent"), err)
        self.assertIn("interrupted before the call started; nothing granted or sent\n", err)
        self.assertEqual((self.docker.call_count, self.revoke.call_count, ro._session_module().lease_acquire.call_count), (0, 0, 0))
        self.assertEqual([signal.getsignal(s) for s in both], before)

    def test_without_a_stderr_call_says_3_all_the_same(self):
        import signal
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        self.revoke.side_effect = [ro.REVOKED, "1 memberships, 0 sessions"]
        self.release.side_effect = lambda *_: signal.getsignal(signal.SIGINT)(signal.SIGINT, None) is None  # deferred, which has a word too
        with mock.patch.object(sys, "stderr", None):
            self.assertEqual(ro.call(["me"]), 3)
        self.assertEqual(self.release.call_count, 1)

    def test_call_does_not_start_it(self):
        for op in (["send-task"], ["--", "send-task"], ["--", "--relay", "https://relay.example", "send-task"]):
            with self.subTest(op), mock.patch.object(sys, "argv", ["relay-operator.py", "call", *op]), self.assertRaises(SystemExit):
                ro.main()
        self.assertEqual((self.docker.call_count, self.revoke.call_count), (0, 0))

    def both_programs(self):
        """The real relay-admin-call.py in the container's place, with a hub that has the one agent and keeps one message for each
        operation id, in the order of Relay's own look (server/conversations/person.ts). -> that hub"""
        spec = importlib.util.spec_from_file_location("relay_admin_call_inside", _MOD_PATH.parent / "relay-admin-call.py")
        inside = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inside)
        to, now = self.BUS.replace("d", "9"), self.time

        class Hub:
            busy, posted, calls = False, [], []  # POSTED: the messages that it has

            def api(hub, method, path, payload=None, headers=None):
                hub.calls.append(path)
                if path == "/api/fleets":
                    return 200, [{"installationId": self.SITE, "installation": "site-one", "vmSite": True, "state": "active", "agents": [
                        {"id": self.AGENT, "name": "runner one", "state": "ready", "principalId": to, "busId": self.BUS}]}]
                if "preflight" in path:
                    return 200, {"recipients": [{"id": to, "wake": not hub.busy, "reason": "session-busy" if hub.busy else None}], "blocked": None}
                if path.endswith("/messages"):
                    (kept,) = [one for one in hub.posted if one["operationId"] == payload["operationId"]] or [None]
                    if kept not in (None, payload):
                        return 409, {"code": "operation_reused"}
                    if kept is None and payload.get("replyTo") not in (None, self.ANSWER):
                        return 404, {"code": "reply_unavailable"}
                    if kept is None and payload["task"]["deadline"] <= now() * 1000:
                        return 409, {"code": "invalid_request"}
                    if kept is None:
                        hub.posted.append(payload)
                    return 200, {"id": self.MESSAGE, "threadId": self.THREAD, "createdAt": "2027-01-15T08:00:01.000Z", "replayed": kept is not None}
                return 200, {"text": method == "POST" and path.endswith("/disclosure")}
        hub = Hub()
        mock.patch.object(inside, "login").start()
        mock.patch.object(inside, "logout", return_value=("ok", True)).start()
        mock.patch.object(inside, "Client", return_value=hub).start()

        def container(argv, **k):
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv[argv.index("-I") + 1:]), mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stdin", io.StringIO(k["input"].decode())):
                rc = inside.main()
            return subprocess.CompletedProcess([], rc, stdout=out.getvalue().encode(), stderr=b"")
        self.docker.side_effect = container
        return hub

    def test_the_two_programs_fit(self):
        hub = self.both_programs()
        rc, line, err = self.send(answer_to=self.ANSWER)
        self.assertEqual((rc, line["what"], line["busId"], line["threadId"], line["messageId"]), (0, "sent", self.BUS, self.THREAD, self.MESSAGE), err)
        (posted,) = hub.posted
        self.assertEqual((posted["to"], posted["replyTo"], posted["task"]["brief"]), ([self.BUS.replace("d", "9")], self.ANSWER, self.TEXT))
        self.assertEqual(self.send(operation_id=self.THREAD, agent=self.BUS)[0], 2)  # not the site's agent
        self.assertEqual(len(hub.posted), 1)

    def test_a_repeat_is_as_careful_as_a_first_try_when_no_earlier_one_reached_relay(self):
        """The record says `asked` before the container starts, and that it did not start at all is not known from it."""
        hub = self.both_programs()
        container = self.docker.side_effect

        def lost():
            self.record.unlink(missing_ok=True)
            hub.posted.clear()
            hub.calls.clear()
            self.docker.side_effect = lambda *_, **__: subprocess.CompletedProcess([], 125, stdout=b"", stderr=b"docker: no such image\n")
            rc, line, err = self.send()
            self.assertEqual((rc, line["what"], self.whats(), hub.posted), (6, "unknown", ["begun", "asked", "unknown"], []), err)
            self.docker.side_effect = container
            return line["deadline"]
        for name, busy, later, said in (
                ("the agent is busy", True, 0, "it would start no turn now: HTTP 200, session-busy"),
                ("the first deadline is over", False, 31 * 60, "the deadline of the first try has passed. The same command again sets a new one"),
                ("both", True, 31 * 60, "the deadline of the first try has passed. The same command again sets a new one")):
            with self.subTest(name):
                first = lost()
                hub.busy = busy
                self.time.return_value += later
                rc, line, err = self.send()  # without the option Relay is not asked
                self.assertEqual((rc, line["what"], len(self.lines()), hub.calls), (6, "unknown", 3, []), err)
                rc, line, err = self.send(ask=True)
                self.assertEqual((rc, line["what"], line["exit"], hub.posted), (2, "not sent", 2, []), err)
                self.assertIn(f"send-task: refused, nothing was sent, and Relay has no message of an earlier try: {said}\n", err)
                self.assertNotIn("NOT KNOWN", err)
                # So that is the end of the earlier one. The same command is a first try again, with a deadline of its own.
                hub.busy = False
                self.time.return_value += 60
                rc, line, err = self.send()
                self.assertEqual((rc, line["what"], line["replayed"], line["deadline"]), (0, "sent", False, first + (later + 60) * 1000), err)
                self.assertEqual((self.whats(), len(hub.posted)), (["begun", "asked", "unknown", "begun", "asked", "not sent", "begun", "asked", "sent"], 1))

        # The first try did reach Relay, and only its answer was lost. The agent is at it now, and its deadline is long over.
        self.record.unlink()
        hub.posted.clear()

        def answer_lost(argv, **k):
            container(argv, **k)
            return subprocess.CompletedProcess([], 137, stdout=b"", stderr=b"")
        self.docker.side_effect = answer_lost
        rc, line, err = self.send()
        self.assertEqual((rc, line["what"], len(hub.posted)), (6, "unknown", 1), err)
        self.docker.side_effect, hub.busy = container, True
        self.time.return_value += 10 ** 6
        rc, line, err = self.send(ask=True)
        self.assertEqual((rc, line["what"], line["replayed"], len(hub.posted)), (0, "sent", True, 1), err)

    def test_a_signal_that_was_deferred_hides_no_exit_code(self):
        import signal

        def interrupted(*_):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)  # deferred: cleanup is running
            return True

        class Closed(io.StringIO):
            def write(self, _):
                raise BrokenPipeError
        self.release.side_effect = interrupted
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 2, stdout=b"", stderr=b"")
        with mock.patch.object(sys, "stderr", Closed()):
            self.assertEqual(ro.call(["me"]), 2)


class SendTaskClosedOutput(unittest.TestCase):
    """The command as a process of its own, because Python flushes once more at its end, and has None for a stream that was closed
    when it started."""
    PROGRAM = """
import importlib.util, os, sys
path, told, before, during, *command = sys.argv[1:]  # now: below they are those of the command
spec = importlib.util.spec_from_file_location("relay_operator", path)
ro = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ro)
def leave(fds):  # what reads them is gone
    for fd in fds:
        reader, writer = os.pipe()
        os.close(reader)
        os.dup2(writer, int(fd))
def call(args, sink, pending, ready, behind, on_standing, on_login):
    ready()
    behind()
    if told == "hold":
        print("holds", flush=True)
        sys.stdin.read()
    sink.write(told.encode())
    on_standing()
    leave(during)
    return 7
ro.call, ro.approved_site = call, lambda: {"id": "x", "name": "site-one"}
leave(before)
sys.argv = ["relay-operator.py", "send-task", *command]
sys.exit(ro.main())
"""

    def setUp(self):
        import tempfile
        there = tempfile.TemporaryDirectory()
        self.addCleanup(there.cleanup)
        self.dir = pathlib.Path(there.name)
        (self.dir / "task.md").write_text("a task")

    def start(self, record, told="", before="", during="", closed="", stdin=subprocess.DEVNULL, more=()):
        """Each of BEFORE, DURING and CLOSED names descriptors: nobody reads them any more before the command begins or during its call, and
        the last ones are those that Python does not find when it starts."""
        return subprocess.Popen(
            [sys.executable, "-c", self.PROGRAM, str(_MOD_PATH), told, before, during, SendTask.AGENT, "--name", "runner one",
             "--brief-file", str(self.dir / "task.md"), "--scope", "one line", "--minutes", "30",
             "--operation-id", SendTask.OPERATION, "--record", str(record), *more],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"},  # with it nothing is left to flush at the end
            preexec_fn=(lambda: [os.close(int(fd)) for fd in closed]) if closed else None)  # Windows has no such step

    def run_it(self, *given, **more):
        """-> (exit code, stdout, stderr)"""
        p = self.start(*given, **more)
        out, err = p.communicate(timeout=60)
        self.assertEqual("Traceback" in err or "Exception ignored" in err, False, err)
        return p.returncode, out, err

    def test_one_call_at_a_time_for_each_record(self):
        import json
        whats = lambda: [json.loads(line)["what"] for line in record.read_text("ascii").splitlines()]
        record, told = self.dir / "trial.jsonl", json.dumps({"outcome": "sent", **{k: SendTask.BUS for k in ("busId", "threadId", "messageId")}})
        first = self.start(record, "hold", stdin=subprocess.PIPE)
        try:
            self.assertEqual(first.stdout.readline(), "holds\n")
            before, names = record.read_bytes(), [record]
            self.assertEqual(whats(), ["begun", "asked"])
            if os.name == "posix":
                names.append(self.dir / "another-name.jsonl")
                names[1].symlink_to(record)
            for name in names:
                with self.subTest(name.name):
                    rc, out, err = self.run_it(name, told)
                    self.assertEqual((rc, out, record.read_bytes()), (7, "", before), err)
                    self.assertIn("send-task: another send-task uses this record: nothing is granted and nothing is sent by this one. Once that one has "
                                  f"ended: the same command again, with the SAME --operation-id {SendTask.OPERATION}\n", err)
            self.assertEqual(self.run_it(self.dir / "other.jsonl", told)[0], 3)  # another record is free
            # A hard link is no other record. Its lock would be free, so the command refuses it, and sees no answer to wait for.
            second = self.dir / "second-name.jsonl"
            os.link(record, second)
            rc, out, err = self.run_it(second, told)
            self.assertEqual((rc, out, record.read_bytes()), (2, "", before), err)
            self.assertIn(f"send-task: refused, this try sent nothing: {second} is a file with 2 names (hard links), ", err)
            second.unlink()
        finally:
            first.kill()
            first.communicate(timeout=60)
        # It could free nothing itself: the system did. What it had granted may still stand, so that is looked at first.
        rc, out, err = self.run_it(record, told)
        self.assertEqual((rc, json.loads(out)["what"], whats()), (6, "unknown", ["begun", "asked"]), err)
        self.assertIn("NOT KNOWN whether the task was sent. First `relay-operator.py status`: it must say `0 memberships, 0 sessions`. Then look for it ", err)
        rc, out, err = self.run_it(record, told, more=["--ask-relay"])
        self.assertEqual((rc, json.loads(out)["what"], whats()), (3, "sent", ["begun", "asked"] * 2 + ["sent"]), err)

    def test_an_output_that_is_closed_hides_no_3(self):
        import json
        ids = {k: SendTask.BUS for k in ("busId", "threadId", "messageId")}
        for what in ("unknown", "sent"):
            told = json.dumps({"outcome": what, **(ids if what == "sent" else {})})
            for during, closed in (("", ""), ("1", ""), ("2", ""), ("12", ""), ("", "1"), ("", "2"), ("", "12")):
                with self.subTest(what, during=during, closed=closed):
                    if closed and os.name != "posix":
                        self.skipTest("a descriptor is closed for the new process, which Windows cannot do")
                    record = self.dir / f"{what}-{during}-{closed}.jsonl"
                    rc, out, err = self.run_it(record, told, during=during, closed=closed)
                    self.assertEqual(rc, 3, err)
                    lines = record.read_text("ascii").splitlines()
                    self.assertEqual([json.loads(line)["what"] for line in lines], ["begun", "asked", what])
                    self.assertEqual(json.loads(lines[-1])["exit"], 3)
                    self.assertEqual(out, "" if "1" in during + closed else lines[-1] + "\n")
                    self.assertEqual("send-task: scope: one line\n" in err, "2" not in closed)

    def test_a_stderr_that_nobody_reads_from_the_start_changes_nothing(self):
        """Neither the word about a torn line nor the first words, which are the next ones that find nobody."""
        import json
        record, told = self.dir / "trial.jsonl", json.dumps({"outcome": "sent", **{k: SendTask.BUS for k in ("busId", "threadId", "messageId")}})
        for torn in ("", '{"what": "as\n'):
            with self.subTest("a first try", torn=bool(torn)):
                record.write_text(torn)
                rc, receipt, err = self.run_it(record, told, before="2")
                self.assertEqual((rc, err, json.loads(receipt)["what"]), (3, "", "sent"))
            with self.subTest("its receipt", torn=bool(torn)):
                self.assertEqual(self.run_it(record, told, before="2"), (0, receipt, ""))


class CallClosedOutput(unittest.TestCase):
    """The real `call` in a process of its own, when nobody reads its output any more: Python flushes once more at its end."""
    PROGRAM = """
import importlib.util, os, signal, subprocess, sys, types
path, gone, at, inside, revoked = sys.argv[1:]
spec = importlib.util.spec_from_file_location("relay_operator", path)
ro = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ro)
def leave():  # what reads them is gone
    for fd in gone:
        reader, writer = os.pipe()
        os.close(reader)
        os.dup2(writer, int(fd))
def acquire(*_):
    if at == "acquire":
        leave()
        raise FileNotFoundError(2, "No such file or directory", "kubectl")
def release(*_):
    if at == "release":  # Ctrl+C ends what reads them as well
        leave()
        signal.raise_signal(signal.SIGINT)
    return at != "container, and the Lease is not given back"
def docker(*_, **__):
    if at.startswith("container"):
        leave()
    return subprocess.CompletedProcess([], int(inside), stdout=b"an answer\\n", stderr=b"its words\\n")
def end_sso(*_):
    if revoked == "but not the login":
        raise SystemExit("kcadm failed")
ro.ops = lambda: (types.SimpleNamespace(LeaseLost=RuntimeError, lease_acquire=acquire, lease_secure=lambda *_: at != "container, and the Lease is lost",
                                        lease_release=release), None)
ro.creds = lambda: {"subject": "s", "username": "u", "password": "p", "keycloak_user_id": "k"}
ro.grant, ro.end_sso = lambda *_: None, end_sso
ro.counts = lambda *_: "1 memberships, 0 sessions"
ro.run = lambda *_, **__: b""
answers = [ro.REVOKED, "1 memberships, 0 sessions" if revoked == "no" else ro.REVOKED]
ro.revoke = lambda *_: answers.pop(0)
subprocess.run = docker
sys.argv = ["relay-operator.py", "call", "me"]
sys.exit(ro.main())
"""

    def test_an_output_that_is_lost_hides_no_failure_and_a_success_does_not_hide_it(self):
        """RC is the code of the call, and LOST the one when nobody took its output. That can be the only copy of a token: where the
        call did what it was asked for and no membership stands, it is an error of its own."""
        for name, at, inside, revoked, rc, lost in (
                ("not confirmed gone", "container", 0, "no", 3, 3), ("a refusal", "container", 2, "yes", 2, 2), ("no Lease", "acquire", 0, "yes", 2, 2),
                ("not confirmed gone, and a signal", "release", 0, "no", 3, 3),  # the words about the signal find nobody
                ("not revoked", "container, and the Lease is lost", 0, "yes", 7, 7),
                ("not revoked, after a session that was not closed", "container, and the Lease is lost", 4, "yes", 7, 7),
                ("done", "container", 0, "yes", 0, 120), ("the session is not closed", "container", 4, "yes", 4, 120),
                ("the login is not ended", "container", 0, "but not the login", 5, 120),
                ("the Lease is not given back", "container, and the Lease is not given back", 0, "yes", 7, 120)):
            for gone in ("", "1", "2", "12"):
                with self.subTest(name, gone=gone):
                    done = subprocess.run([sys.executable, "-c", self.PROGRAM, str(_MOD_PATH), gone, at, str(inside), revoked], capture_output=True, text=True,
                                          stdin=subprocess.DEVNULL, env={k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}, timeout=60)
                    # A 120 says that the output is lost, so a stderr that nobody reads makes none: stdout has the token then.
                    self.assertEqual(done.returncode, lost if "1" in gone else rc, done.stderr)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertEqual("THE OUTPUT OF THIS CALL IS LOST" in done.stderr, gone == "1" and at.startswith("container"))
                    self.assertEqual(done.stdout, "" if at == "acquire" or "1" in gone and at != "release" else "an answer\n")


if __name__ == "__main__":
    unittest.main()
