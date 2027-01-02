#!/usr/bin/env python3
"""Offline tests of kubernetes/apps/relay-agent-runtime/recovery/relay_agent_recovery.py (relay issue 1051, run 2): which line of the
agent's log is the evidence that a VM is gone. That the Job deletes nothing once its time is over is in test_relay_agent_guards.py.
No cluster and no network.
"""
import contextlib
import io
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "kubernetes/apps/relay-agent-runtime/recovery"))
import relay_agent_recovery as recovery  # noqa: E402

STOP, DELETE = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
# What the agent of Relay v0.31.6 wrote on 1 January 2027 against a stand-in for Proxmox, with a guest that did not shut down by itself. Only
# the ids are others. One click on "Stop agent" is two operations: first the stop, and then the delete.
A_SLOW_GUEST = f"""
{{"ts":"2027-01-01T21:55:18.744Z","event":"operation_result","operationId":"{STOP}","outcome":"unknown","code":"offer-expired"}}
{{"ts":"2027-01-01T21:55:18.864Z","event":"inventory_reported","instances":1,"volumes":1,"orphans":0,"orphanVolumes":0}}
{{"ts":"2027-01-01T21:55:48.937Z","event":"operation_result","operationId":"{STOP}","outcome":"unknown","code":"offer-expired"}}
{{"ts":"2027-01-01T21:56:19.135Z","event":"operation_result","operationId":"{STOP}","outcome":"unknown","code":"offer-expired"}}
{{"ts":"2027-01-01T21:56:49.339Z","event":"operation_result","operationId":"{STOP}","outcome":"unknown","code":"offer-expired"}}
{{"ts":"2027-01-01T21:56:51.591Z","event":"operation_result","operationId":"{STOP}","outcome":"succeeded"}}
{{"ts":"2027-01-01T21:57:00.985Z","event":"destroy_sent","operationId":"{DELETE}"}}
""".strip().splitlines()
SENT = A_SLOW_GUEST[-1]


def result(outcome, operation=DELETE, **more):
    """A line of the same form for the delete. In that run none came before the log ended."""
    return json.dumps({"ts": "2027-01-01T21:57:31.000Z", "event": "operation_result", "operationId": operation, "outcome": outcome, **more})


EXPIRED = result("unknown", code="offer-expired")
# What the agent can write when its pod is deleted while it waits for the end of a delete: the stop signal ends the pause between two reads
# (relay, packages/vm-agent/daemon.ts, `sleep`; tests/vm-agent-daemon.test.ts has the same for a create). The last two lines are shortened:
# Relay's have `ts` too, and the first of them the `incarnationId`. The Job reads neither.
STOPPED = (result("unknown", code="executor-fault"), '{"event":"admission_halted","code":"stopped"}', '{"event":"exited","code":"stopped"}')
# Ends of a delete that do not say that the VM is gone, at least one of each such outcome (relay, packages/vm-agent/executor.ts).
OTHER_ENDS = (EXPIRED, STOPPED[0], result("unknown", code="operation-unresolved"), result("failed", code="operation-failed"),
              result("refused", code="provider-unobservable"))


class Log:
    def __init__(self, lines=(), body=b""):
        self.lines, self.body = [line.encode() + b"\n" for line in lines], body

    def read(self):
        return self.body

    def readline(self, most):
        return self.lines.pop(0)[:most] if self.lines else b""


def run(before, until_the_deletion=(), after=()):
    """BEFORE: the log up to `destroy_sent`. UNTIL_THE_DELETION: what it has more when it is read again before the deletion. AFTER: what the pod
    still writes until it ends. -> (the record, how many pods were deleted)"""
    deleted, seconds, out = [], iter(range(10 ** 6)), io.StringIO()

    def api(method, path, body=None):
        if method == "DELETE":
            deleted.append(path)
            return 202, Log()
        if "/log?" not in path:
            return 200, Log(body=json.dumps({"items": [{"metadata": {"name": "a", "uid": "u"}, "status": {"phase": "Running"}}]}).encode())
        if path.endswith("&follow=true"):
            return 200, Log([*before, *until_the_deletion, *after])
        return 200, Log([*before, *until_the_deletion])

    with contextlib.redirect_stdout(out):
        code = recovery.main({}, api, limit=30, clock=lambda: next(seconds), sleep=lambda _: None)
    record = json.loads(out.getvalue().splitlines()[-1])
    return (code, record["result"], record["deleted"], record["operation"]), len(deleted)


class TheEvidence(unittest.TestCase):
    HIT, MISSED, TOO_LATE = (0, "hit", True, DELETE), (0, "missed", True, DELETE), (0, "missed", False, DELETE)

    def test_a_guest_that_shuts_down_slowly_keeps_no_pod(self):
        """The lines are those of the stop. They are of another operation, also the one that says `succeeded`."""
        self.assertEqual(run(A_SLOW_GUEST), (self.HIT, 1))

    def test_the_end_that_the_deletion_itself_makes_is_a_hit(self):
        """The pod is deleted while the agent waits for the end of the delete, and its last lines still get out."""
        self.assertEqual(run(A_SLOW_GUEST, after=STOPPED), (self.HIT, 1))

    def test_an_offer_of_the_delete_that_ran_out_before_the_line_keeps_no_pod(self):
        """The agent takes the workspace disk off before the delete. When that takes longer than one offer, its end is `unknown`."""
        for end in OTHER_ENDS:
            with self.subTest(end):
                self.assertEqual(run([*A_SLOW_GUEST[:-1], end, end, SENT]), (self.HIT, 1))

    def test_an_end_that_is_no_evidence_keeps_no_pod_after_the_line(self):
        for end in OTHER_ENDS:
            with self.subTest(end, when="before the deletion"):
                self.assertEqual(run(A_SLOW_GUEST, [end]), (self.HIT, 1))
            with self.subTest(end, when="after the deletion"):
                self.assertEqual(run(A_SLOW_GUEST, after=[end]), (self.HIT, 1))

    def test_the_end_of_another_operation_is_no_evidence_after_the_line(self):
        other = result("succeeded", STOP)
        self.assertEqual(run(A_SLOW_GUEST, [other]), (self.HIT, 1))
        self.assertEqual(run(A_SLOW_GUEST, after=[other]), (self.HIT, 1))

    def test_the_vm_is_gone_before_the_deletion(self):
        for lines in ([result("succeeded")], [EXPIRED, result("succeeded")]):
            self.assertEqual(run(A_SLOW_GUEST, lines), (self.TOO_LATE, 0))

    def test_the_vm_is_gone_before_the_pod_is(self):
        for lines in ([result("succeeded")], [EXPIRED, result("succeeded")]):
            self.assertEqual(run(A_SLOW_GUEST, after=lines), (self.MISSED, 1))

    def test_a_line_without_a_known_outcome_is_no_evidence(self):
        bare = json.dumps({"event": "operation_result", "operationId": DELETE})
        for line in (bare, result(None), result(True), result(["succeeded"]), result("SUCCEEDED"), json.dumps([json.loads(bare)])):
            with self.subTest(line):
                self.assertEqual(run(A_SLOW_GUEST, [line]), (self.HIT, 1))


if __name__ == "__main__":
    unittest.main()
