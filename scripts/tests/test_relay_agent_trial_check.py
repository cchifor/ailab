"""Offline tests for scripts/relay_agent_trial_check.py: a run that is right passes, and each thing that is wrong or was not
read keeps it from passing. No hub, no Loki, no Prometheus."""
import argparse
import contextlib
import copy
import io
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_trial_check as trial  # noqa: E402

SITE, T0 = "11111111-1111-4111-8111-111111111111", 1_800_000_000
VM = "qemu/9100"
PASSED, FAILED, NOT_READ = trial.PASSED, trial.FAILED, trial.NOT_READ


def said_of_the_site(capacity, free, issues, launch=()):
    return {"capacity": capacity, "availableForNewFleet": free, "newFleetBlockers": [*issues], "firstAgentBlockers": [*issues, *launch]}


# What the hub's readiness says of the site in each state of the run (relay v0.31.5, server/fleets/operator-readiness.ts).
FREE, TAKEN = said_of_the_site(1, 1, ()), said_of_the_site(1, 0, ["fleet-limit"], ["agent-limit", "slots-in-use"])
PAUSED, REPLACED = (said_of_the_site(None, None, [name]) for name in ("cluster-not-ready", "independent-admission-unavailable"))
REMOVED = said_of_the_site(1, 0, ["fleet-limit", "general-bus-required"])  # the agent is removed, its fleet stays


def look(minute, state=None, place=None, fleet=None):
    """One look at the hub: the fleet with one agent in `state`, or none."""
    at = T0 + minute * 60
    agents = [{"id": "a", "name": "one", "state": state, "template": "vm"}] if state else []
    there = state is not None if fleet is None else fleet
    return {"fleetsAt": at, "fleets": [{"name": "trial", "installationId": SITE, "installation": "site", "agents": agents}] if there else [],
            "installationsAt": at + 20, "installations": [{"installationId": SITE, "name": "site", **(place or (TAKEN if state else FREE))}]}


def right():
    """What is read of a right run: 14 minutes, one look a minute and Proxmox's exporter every 30 seconds."""
    looks = [look(0), look(1, place=PAUSED), look(2), look(3, "pending"), look(4, "starting"), look(5, "starting"), look(6, "ready"),
             look(7, "running"), look(8, "ready"), look(9, "ready"), look(10, "stopping", REPLACED), look(11, "stopped"), look(12, "stopped"),
             *(look(minute, place=REMOVED, fleet=True) for minute in (13, 14, 16, 18, 19))]

    def every(first, last):
        return [float(T0 + s) for s in range(first * 60, last * 60 + 1, 30)]
    log = [[T0 + 5, "pod-1", "inventory_reported", 0, 0, None], [T0 + 330, "pod-1", "operation_result", None, None, "create-1"],
           [T0 + 598, "pod-1", "destroy_sent", None, None, "stop-1"], [T0 + 600, "pod-2", "starting", None, None, None],
           [T0 + 602, "pod-2", "inventory_reported", 1, 1, None], [T0 + 610, "pod-2", "operation_result", None, None, "stop-1"],
           [T0 + 700, "pod-2", "inventory_reported", 0, 1, None], [T0 + 770, "pod-2", "inventory_reported", 0, 0, None]]
    return {
        "looks": looks,
        "read": {"unread": {}, "log": log,
                 "recovery": [[T0 + 598.5, "job", "deleting", None, "stop-1", None], [T0 + 599, "job", "recovery", "hit", "stop-1", True]],
                 "vms": [["qemu/9000", every(-5, 19)], ["qemu/9160", every(4, 19)], [VM, every(4, 10)]],
                 "requests": [[[at, 5.0 + (3 if at > T0 + 420 else 0)] for at in every(0, 19)]]},
        "tasks": [{"type": "qmdestroy", "id": "9100", "starttime": T0 + 605, "endtime": T0 + 611, "status": "OK"},
                  {"type": "qmdestroy", "id": "9180", "starttime": T0 + 600, "status": "OK"},
                  {"type": "qmdestroy", "id": "9100", "starttime": T0 - 9000, "status": "OK"}],
        "seen": list(trial.SEEN)}


def without(run, *events, after=0):
    """Takes these lines out of the log of the agent, from `after` on."""
    run["read"]["log"] = [line for line in run["read"]["log"] if line[2] not in events or line[0] < after]


def checked(run, limit=trial.READY_SECONDS):
    looks = run["looks"]
    head = {"site": SITE, "fleet": "trial", "from": T0 - 60, "until": looks[-1]["installationsAt"], "readySeconds": limit}
    rows = trial.judge(trial.Run(head, looks, run["read"], run["tasks"], run["seen"], range(9100, 9160)))
    return {f"{row['row']}.{name}": check for row in rows for name, check in row["checks"].items()}


def judged(run):
    return {name: check["result"] for name, check in checked(run).items()}


class Judge(unittest.TestCase):
    def after(self, change):
        run = copy.deepcopy(right())
        change(run)
        return judged(run)

    def test_a_right_run_passes_in_every_row(self):
        got = judged(right())
        self.assertEqual({name: result for name, result in got.items() if result != PASSED}, {})
        self.assertEqual({name.split(".")[0] for name in got}, {name for name, _ in trial.ROWS})

    def test_each_thing_that_is_wrong_fails_its_own_check(self):
        def at(minute, state, **more):
            def change(run):
                index = next(i for i, seen in enumerate(run["looks"]) if seen["fleetsAt"] == T0 + minute * 60)
                run["looks"][index] = look(minute, state, **more)
            return change

        def two_agents(run):
            fleet = run["looks"][6]["fleets"][0]
            fleet["agents"] = fleet["agents"] * 2

        def slow(run):
            run["looks"][6:6] = [look(12, "starting")]
            for seen in run["looks"][7:]:
                seen["fleetsAt"] += 600
                seen["installationsAt"] += 600
        cases = {
            "pause.no-fleet-made": at(1, "pending", place=PAUSED),
            "pause.no-vm-made": lambda run: run["read"]["vms"].append(["qemu/9102", [T0 + 90.0]]),
            "create.one-agent-on-the-site": two_agents,
            "ready.ready-in-time": slow,
            "task.local-model-answered": lambda run: run["read"].update(requests=[[[T0 + 60.0 * n, 5.0] for n in range(19)]]),
            "stop.hub-has-the-evidence": lambda run: [at(m, "held")(run) for m in (11, 12)] and run["looks"].__delitem__(slice(13, None)),
            "stop.agent-pod-replaced-once": lambda run: without(run, "starting"),
            "stop.recovery-of-this-delete": lambda run: [line.__setitem__(4, "create-1") for line in run["read"]["recovery"]],
            "stop.disk-on-its-holder": lambda run: run["read"]["log"][-2].__setitem__(4, 0),
            "stop.one-delete-sent": lambda run: run["tasks"].append({**run["tasks"][0], "starttime": T0 + 640}),
            "remove.slot-free": lambda run: [seen["installations"][0].update(TAKEN) for seen in run["looks"][13:]],
            "remove.no-vm-left": lambda run: run["read"]["vms"][2][1].append(T0 + 13 * 60 + 200.0),
            "whole-run.agents-log-has-no-alarm": lambda run: run["read"]["log"].append([T0 + 800, "pod-2", "admission_halted", None, None, None]),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertEqual(self.after(change)[name], FAILED)

    def test_only_what_was_asked_while_the_agent_ran_counts_as_an_answer(self):
        """The agent is ready at six minutes and runs until nine. The counter has no key: what it says from before is no answer
        to this agent, and a row that says nothing from right before cannot be counted."""
        def counter(first, *values):
            """From `first` seconds on, one sample every 30 seconds; the last value stays. None: this one was not read."""
            values = [*values, *[values[-1]] * (39 - len(values) - first // 30)]
            return [[float(T0 + first + 30 * i), float(n)] for i, n in enumerate(values) if n is not None]
        before = [5] * 11  # up to five minutes
        gap = counter(0, *[5000] * 10, *[None] * 4, 5000)
        cases = (
            ("asked in the minute before the agent was ready", [counter(0, *before[:10], 5, 8)], FAILED, 0),
            ("the same, and once while it ran", [counter(0, *before[:10], 5, 8, 8, 9)], PASSED, 1),
            ("asked between the last sample from before and the first one after", [counter(0, *before, 5, 6)], PASSED, 1),
            ("asked after the agent ran and the counter settled", [counter(0, *before, *[5] * 13, 9)], FAILED, 0),
            ("an old counter, not read from a minute before to half a minute after", [gap], NOT_READ, None),
            ("the same, beside one that rose", [gap, counter(390, 2)], NOT_READ, None),
            ("one sample is missing right before", [counter(0, *before, None, 5, 7)], PASSED, 2),
            ("a counter that begins while the agent runs", [counter(390, 2)], PASSED, 2),
            ("a counter that ended before, beside it", [counter(0, *before)[:9], counter(390, 2)], PASSED, 2),
            ("no counter was read while the agent ran", [counter(0, *before)[:9]], NOT_READ, None),
            ("no counter at all", [], NOT_READ, None))
        for what, rows, result, rose in cases:
            with self.subTest(what):
                run = right()
                run["read"].update(requests=rows)
                check = checked(run)["task.local-model-answered"]
                self.assertEqual((check["result"], check["why"].get("requests") if isinstance(check["why"], dict) else None), (result, rose))

    def test_a_delete_that_was_not_sent_or_did_not_end_well_fails(self):
        for change in (lambda run: run.update(tasks=[]), lambda run: run["tasks"][0].update(status="WARNINGS: 1")):
            self.assertEqual(self.after(change)["stop.one-delete-sent"], FAILED)

    def test_what_was_not_read_did_not_pass(self):
        cases = {
            "pause.not-offered-while-paused": lambda run: run["looks"].pop(1),
            "pause.offered-before": lambda run: run["looks"].pop(0),
            "pause.no-vm-made": lambda run: run["read"].update(vms=None),
            "task.local-model-answered": lambda run: run["read"].update(requests=None),
            "stop.one-delete-sent": lambda run: run.update(tasks=None),
            "stop.agent-pod-replaced-once": lambda run: run["read"].update(log=None),
            "stop.recovery-of-this-delete": lambda run: run["read"].update(log=None),
            "stop.disk-on-its-holder": lambda run: without(run, "inventory_reported", after=T0 + 610),
            "remove.slot-free": lambda run: [seen["installations"][0].update(REPLACED) for seen in run["looks"][13:]],
            "remove.no-vm-left": lambda run: run["looks"].__delitem__(slice(14, None)) or run["read"].update(
                vms=[[name, [at for at in times if at < T0 + 800]] for name, times in run["read"]["vms"]]),
            "whole-run.agents-log-has-no-alarm": lambda run: run["read"].update(log=[]),
            "task.only-the-local-model": lambda run: run["seen"].remove("only-the-local-model"),
            "task.compose-ran-its-test": lambda run: run["seen"].remove("compose-ran-its-test"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertEqual(self.after(change)[name], NOT_READ)

    def test_silence_of_a_source_that_never_showed_the_vm_is_no_absence(self):
        got = self.after(lambda run: run["read"]["vms"].pop())
        self.assertEqual({got[name] for name in ("pause.no-vm-made", "remove.no-vm-left", "stop.one-delete-sent")}, {NOT_READ})

    def test_a_time_that_lies_between_two_looks_is_decided_only_when_both_ends_agree(self):
        def looks(*minutes):
            return lambda run: run.update(looks=[look(0), look(1, place=PAUSED), look(2), look(3, "starting"),
                                                 *(look(m, "starting") for m in minutes[:-1]), look(minutes[-1], "ready")])
        self.assertEqual(self.after(looks(9, 10))["ready.ready-in-time"], PASSED)
        self.assertEqual(self.after(looks(9, 11))["ready.ready-in-time"], NOT_READ)
        self.assertEqual(self.after(looks(11.5, 12))["ready.ready-in-time"], FAILED)
        # The limit that the watch was given, and the record says it.
        for limit, result in ((300, FAILED), (480, NOT_READ), (540, PASSED)):
            run = right()
            looks(9, 11)(run)
            self.assertEqual(checked(run, limit)["ready.ready-in-time"], {"result": result, "why": {"seconds": [360, 540], "limit": limit}})

    def test_a_site_whose_agent_is_replaced_is_no_paused_one(self):
        self.assertEqual(self.after(lambda run: run["looks"][1]["installations"][0].update(REPLACED))["pause.not-offered-while-paused"], NOT_READ)
        # Nor does a pause after the run began count for this row, as a person makes one after a fault.
        def late(run):
            run["looks"][1] = look(1)
            run["looks"][12]["installations"][0].update(PAUSED)
        self.assertEqual(self.after(late)["pause.not-offered-while-paused"], NOT_READ)

    def test_the_slot_is_free_when_nothing_but_the_fleet_and_its_bus_blocks_the_next_start(self):
        def after(*blockers):
            return lambda run: [seen["installations"][0].update(said_of_the_site(1, 0, ["fleet-limit"], blockers)) for seen in run["looks"][13:]]
        for blockers, result in ((("run-limit",), PASSED), ((), PASSED), (("slots-in-use",), FAILED), (("agent-limit",), FAILED),
                                 (("pending-settlement",), FAILED), (("a-word-this-program-does-not-know",), FAILED)):
            with self.subTest(blockers):
                self.assertEqual(self.after(after(*blockers))["remove.slot-free"], result)
        # The last look that has a count decides, and one without says nothing.
        self.assertEqual(self.after(lambda run: run["looks"][-1]["installations"][0].update(REPLACED))["remove.slot-free"], PASSED)
        self.assertEqual(self.after(lambda run: run["looks"][13]["installations"][0].update(TAKEN))["remove.slot-free"], PASSED)
        # A slot that was never seen taken is not seen freed.
        self.assertEqual(self.after(lambda run: [seen["installations"][0].update(REPLACED) for seen in run["looks"][3:13]])["remove.slot-free"], NOT_READ)

    def test_a_recovery_that_had_nothing_to_act_on_is_no_failed_clean_up(self):
        def job(result, operation=None, deleted=False):
            return [[T0 + 900, "job", "recovery", result, operation, deleted]]
        for recovery, started, replaced, tied in (
                (job("no line"), 0, NOT_READ, NOT_READ), ([], 0, NOT_READ, NOT_READ), (None, 0, NOT_READ, NOT_READ),
                (job("missed", "stop-1"), 0, NOT_READ, PASSED), (job("missed", "stop-1", True), 1, PASSED, PASSED),
                (job("hit", "stop-1", True), 0, FAILED, PASSED), (job("no line"), 1, PASSED, NOT_READ),
                # It was stopped before its record, or ended with a fault: what it was about to do is in the line before.
                (right()["read"]["recovery"][:1], 1, PASSED, PASSED), (right()["read"]["recovery"][:1], 0, NOT_READ, PASSED),
                ([right()["read"]["recovery"][0], [T0 + 599, "job", "refused", None, None, None]], 1, PASSED, PASSED)):
            def change(run):
                run["read"].update(recovery=recovery)
                if not started:
                    without(run, "starting")
            with self.subTest(recovery, started=started):
                got = self.after(change)
                self.assertEqual((got["stop.agent-pod-replaced-once"], got["stop.recovery-of-this-delete"]), (replaced, tied))
        self.assertEqual(self.after(lambda run: run["read"]["log"].append([T0 + 620, "pod-3", "starting", None, None, None]))[
            "stop.agent-pod-replaced-once"], FAILED)

    def test_the_record_ties_the_recovery_to_the_delete_of_the_runs_vm(self):
        self.assertEqual(checked(right())["stop.recovery-of-this-delete"]["why"],
                         {"recovery": "hit", "deleted": True, "operation": "stop-1", "vms": [9100]})
        for event in ("destroy_sent", "operation_result"):  # one of the two is enough: a pod that is deleted may not get its last line out
            self.assertEqual(self.after(lambda run: without(run, event))["stop.recovery-of-this-delete"], PASSED)
        # Nothing but the create's result is left, and that is from before the agent was ready.
        self.assertEqual(self.after(lambda run: without(run, "destroy_sent", "operation_result", after=T0 + 360))[
            "stop.recovery-of-this-delete"], NOT_READ)

    def test_the_disk_is_seen_between_the_two_clicks(self):
        def report(at, volumes, instances=0):
            return lambda run: run["read"].update(log=sorted([*run["read"]["log"], [T0 + at, "pod-2", "inventory_reported", instances, volumes, None]]))
        for what, change, result in (
                ("seen, and Remove right after the last look", report(719, 0), PASSED),
                ("only reports from after Remove", lambda run: without(run, "inventory_reported", after=T0 + 650) or report(770, 0)(run), NOT_READ),
                ("a report before Stopped", lambda run: without(run, "inventory_reported", after=T0 + 650) or report(655, 1)(run), NOT_READ),
                ("the VM is still reported", lambda run: without(run, "inventory_reported", after=T0 + 650) or report(700, 1, 1)(run), FAILED),
                ("Remove was clicked before a second look", lambda run: run["looks"].pop(12), NOT_READ)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["stop.disk-on-its-holder"], result)

    def test_the_verdict_is_the_worst_row(self):
        self.assertEqual([trial.worst(r) for r in ([PASSED], [PASSED, NOT_READ], [NOT_READ, FAILED, PASSED])],
                         [PASSED, NOT_READ, FAILED])


class Reading(unittest.TestCase):
    def test_a_call_that_may_have_left_the_admin_ends_the_look_and_the_watch(self):
        """What each code of relay-operator.py says of the admin. A 7 is about its Lease, and only the words beside it tell whether the
        admin is left (test_relay_operator_session.py holds them to what that script prints). So it is with a 4, the logout at the hub. A
        call that was killed can have any code: it gave the admin and does not say that it took it back."""
        lost = "relay-operator: Lease ownership NOT confirmed ({}); not revoking: run `relay-operator.py revoke` once the Lease is free"
        gave, back = "relay-operator: granted admin (1 memberships, 0 sessions)\n", "relay-operator: revoked (0 memberships, 0 sessions)\n"
        sso, no_sso = "relay-operator: Keycloak SSO sessions ended\n", "relay-operator: Keycloak logout failed (x); sessions expire\n"
        for code, said, ends in (
                (4, gave + back + sso, False), (4, gave + back + no_sso, True), (4, gave + back, True), (4, gave + sso, True),
                (4, gave + back.replace("0 memberships", "1 memberships") + sso, True), (4, gave, True), (5, gave + back + no_sso, True),
                # Whole lines, and after the one that gave the admin: the words inside a line that the admin tool printed, or before, are none.
                (4, gave + f"relay-admin-call: the hub said: {back.strip()}; {sso}", True), (4, gave + back + "the hub said: " + sso, True),
                (4, gave + "the hub said: " + back + sso, True), (4, back + sso + gave, True), (4, back + gave + sso, True), (4, back + sso, True),
                (4, (gave + "relay-admin-call: logout failed: TimeoutError\n" + back + sso).replace("\n", "\r\n"), False),
                (0, "", False), (1, "", False), (3, "", True), (4, "", True), (5, "", True), (0, gave + back, False), (1, gave + back, False),
                (7, "relay-operator: the Lease is held by 'call-1'; refusing (a session or reaper holds the identity)", False),
                (7, gave + back + "relay-operator: Lease release NOT confirmed", False), (3, gave + back, True), (5, gave + back, True),
                (7, gave + lost.format("a successor holds it"), True), (7, lost.format("unknown"), True), (7, "", True),
                (-9, gave, True), (137, gave, True), (1, gave, True)):
            done = mock.Mock(returncode=code, stderr=said.encode(), stdout=b'{"status": 200, "fleets": [], "installations": []}')
            with self.subTest(code, said=said), mock.patch.object(trial.subprocess, "run", return_value=done) as run, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                got, stop = trial.reading(SITE)
                self.assertEqual((stop, run.call_count), (ends, 1 if ends else 2))
                self.assertEqual(err.getvalue(), said * run.call_count)  # the person reads it, whatever it says
                self.assertEqual(got["fleets"], [] if code == 0 else None)
                self.assertNotIn("timeout", run.call_args.kwargs)  # it would kill the call before the admin is taken back
                self.assertEqual(run.call_args.args[0][2:], ["call", "list-fleets"] if ends else ["call", "fleet-readiness", SITE])

    def test_the_log_keeps_named_fields_of_the_agents_lines(self):
        streams = [{"stream": {"pod": "p"}, "values": [["2000000000", '{"event":"inventory_reported","instances":0,"volumes":1,"x":"SECRETIVE"}'],
                                                       ["1000000000", "no json"], ["1500000000", '{"event":"starting"}']]}]
        self.assertEqual(trial.log_lines(streams, "instances", "volumes"),
                         [[1.5, "p", "starting", None, None], [2.0, "p", "inventory_reported", 0, 1]])
        half = {"stream": {"pod": "p"}, "values": [["1", "x"]] * (trial.LOG_LIMIT // 2)}
        self.assertEqual(trial.log_lines([half, {**half, "values": half["values"][1:]}]), [])
        for full in ([{"stream": {}, "values": half["values"] * 2}], [half, half]):  # the limit is of the answer, not of a stream
            with self.assertRaises(ValueError):
                trial.log_lines(full)

    def test_a_source_that_does_not_answer_is_named_and_the_others_are_read(self):
        def get(base, path, **query):
            if base == trial.where()[1]:
                raise OSError("down")
            if "pve_guest_info" in query["query"]:
                return [{"metric": {"id": VM}, "values": [[1, "1"]]}]
            self.assertIn('route="local \\"x\\""', query["query"])
            return [{"metric": {}, "values": [[1, "4"]]}]
        got = trial.sources(0, 9, 'local "x"', get)
        self.assertEqual(got, {"unread": {"log": "OSError", "recovery": "OSError"}, "log": None, "recovery": None, "vms": [[VM, [1.0]]],
                               "requests": [[[1.0, 4.0]]]})

    def test_each_log_is_asked_for_by_its_own_name_and_keeps_its_own_fields(self):
        logs = {'{namespace="relay-vm-agent",app="relay-vm-agent"}': {
                    "event": "destroy_sent", "operationId": "stop-1", "instances": 1, "volumes": 2, "x": "SECRETIVE"},
                '{namespace="relay-vm-agent",app="relay-vm-agent-recovery"}': {
                    "event": "recovery", "result": "hit", "operation": "stop-1", "deleted": True, "uid": "SECRETIVE"}}

        def get(base, path, **query):
            if base != trial.where()[1]:
                return []
            self.assertEqual((path, query["start"], query["end"]), ("/loki/api/v1/query_range", 5 * 10**9, 9 * 10**9))
            return [{"stream": {"pod": "p"}, "values": [["6000000000", json.dumps(logs[query["query"]])]]}]
        got = trial.sources(5, 9, "local", get)
        self.assertEqual(got, {"unread": {}, "vms": [], "requests": [], "log": [[6.0, "p", "destroy_sent", 1, 2, "stop-1"]],
                               "recovery": [[6.0, "p", "recovery", "hit", "stop-1", True]]})

    def test_the_two_sources_are_where_the_cluster_has_them(self):
        """The control planes move to another network, one after the other: the address is the one in the cluster's own file."""
        node = re.search(r'\n    cp1 = \{[^}]*? ip = "([\d.]+)"', (ROOT / "kubernetes/infra/variables.tf").read_text(encoding="utf-8"))[1]
        for base, name in zip(trial.where(), ("prometheus", "loki"), strict=True):
            text = (ROOT / f"kubernetes/apps/infrastructure/monitoring/{name}-lan.yaml").read_text(encoding="utf-8")
            (port,) = [port["nodePort"] for doc in yaml.safe_load_all(text) if doc["kind"] == "Service" for port in doc["spec"]["ports"]]
            self.assertEqual(f"http://{node}:{port}", base)

    def test_the_band_of_the_agents_ends_where_the_holders_of_their_disks_begin(self):
        band = trial.agent_band()
        self.assertTrue(band.start < band.stop and 9100 in band and 9160 not in band)


class Commands(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        for number in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def watch(self, looks, stop=False, minutes=40, during=lambda: None, log=lambda *_: []):
        clock, looks = [T0 - 5.0], iter(looks)

        def one(site):
            self.assertEqual(site, SITE)
            during()
            seen = next(looks)
            clock[0] = max(clock[0], seen["installationsAt"])
            return seen, stop
        a = argparse.Namespace(site=SITE, fleet="trial", out=str(self.dir / "w"), minutes=minutes, every=10, ready_seconds=470)
        return trial.watch(a, one, log, lambda s: clock.__setitem__(0, clock[0] + s), lambda: clock[0])

    def test_the_watch_says_once_when_remove_may_be_clicked(self):
        """After the agent reported the disk between two looks that say stopped, and not when its log was not read."""
        lines, asked = right()["read"]["log"], []

        def log(start, end):
            asked.append((start - T0, end - T0))
            if len(asked) == 1:
                raise AttributeError("no answer of Loki")
            return [line for line in lines if start <= line[0] < end]
        states = [(9, "ready"), (10, "stopping"), (11, "stopped"), (11.5, "stopped"), (11.6, "stopped"), (12, "stopped"), (12.5, "stopped")]
        self.assertEqual(self.watch([look(minute, state) for minute, state in states], minutes=13, log=log), 1)
        self.assertEqual(asked, [(660, 690), (660, 696), (660, 720)])
        told = [line.strip() for line in self.out.getvalue().splitlines() if "Remove" in line]
        self.assertEqual(told, ["the agent's log could not be read (AttributeError): do not click \"Remove\" yet",
                                "the agent has not reported the disk yet: do not click \"Remove\" yet",
                                "the disk is on its holder: \"Remove\" may be clicked now"])

    def test_the_limit_of_ready_is_given_before_the_run_begins(self):
        argv = ["watch", "--site", SITE, "--fleet", "trial", "--out", "x"]
        with mock.patch.object(trial, "watch", side_effect=lambda a: a.ready_seconds):
            self.assertEqual([trial.main(argv), trial.main([*argv, "--ready-seconds", "600"])], [480, 600])
        with self.assertRaises(SystemExit):
            trial.main(["record", "--in", "x", "--out", "y", "--route", "local", "--ready-seconds", "600"])

    def test_the_watch_ends_some_minutes_after_the_agent_is_gone_and_its_file_is_judged(self):
        run = right()
        self.assertEqual(self.watch([*run["looks"], *(None for _ in range(3))]), 0)
        said = [line.split(" ", 1)[1] for line in self.out.getvalue().splitlines() if "Remove" not in line]
        self.assertEqual([said[i] for i in (0, 1, 2, 6, 10, 13)], [
            "agent: none offered", "agent: none not offered: cluster-not-ready", "agent: none offered",
            "agent: ['ready'] not offered: fleet-limit, agent-limit, slots-in-use",
            "agent: ['stopping'] not offered: independent-admission-unavailable",
            "agent: none not offered: fleet-limit, general-bus-required"])
        (self.dir / "tasks").write_text(json.dumps(run["tasks"]))
        argv = ["record", "--in", str(self.dir / "w"), "--out", str(self.dir / "r"), "--route", "local", "--tasks", str(self.dir / "tasks")]
        seen = [part for name in trial.SEEN for part in ("--seen", name)]
        with mock.patch.object(trial.record, "__defaults__", (lambda *_: run["read"],)):
            self.assertEqual(trial.main(argv + seen), 0)
            got = json.loads((self.dir / "r").read_text())
            self.assertEqual((got["verdict"], [row["row"] for row in got["rows"]]), (PASSED, [name for name, _ in trial.ROWS]))
            self.assertEqual((got["readySeconds"], got["onlyInCi"]), (470, [*trial.ONLY_IN_CI]))  # the limit is the one of the watch
            self.assertEqual(trial.main(argv + seen), 2)  # a record is never written over
            argv[4] = str(self.dir / "r2")
            self.assertEqual(trial.main(argv), 1)
        self.assertEqual(json.loads((self.dir / "r2").read_text())["verdict"], NOT_READ)

    def test_the_watch_ends_at_once_when_the_admin_was_not_taken_back(self):
        self.assertEqual(self.watch([look(0), look(1)], stop=True), 1)
        self.assertEqual(len((self.dir / "w").read_text().splitlines()), 2)
        self.assertIn("relay-operator.py revoke", self.err.getvalue())
        self.assertIn("only once the Lease is free", self.err.getvalue())

    def test_a_signal_ends_the_watch_after_the_look_that_runs(self):
        self.assertEqual(self.watch([look(0), look(1)], during=lambda: signal.raise_signal(signal.SIGINT)), 1)
        self.assertEqual(len((self.dir / "w").read_text().splitlines()), 2)

    def test_the_watch_has_an_end_of_its_own(self):
        self.assertEqual(self.watch([look(m) for m in range(9)], minutes=5), 1)

    def record(self, *lines, tasks=(), read=None):
        """`record` on a file of the watch with these lines: (its code, what it said, whether it left a record)."""
        (self.dir / "w").write_text("\n".join(map(json.dumps, lines)))
        (self.dir / "r").unlink(missing_ok=True)
        self.err.seek(0)
        self.err.truncate()
        with mock.patch.object(trial.record, "__defaults__", (read or (lambda *_: right()["read"]),)):
            code = trial.main(["record", "--in", str(self.dir / "w"), "--out", str(self.dir / "r"), "--route", "local", *tasks])
        return code, self.err.getvalue(), (self.dir / "r").exists()

    HEAD = {"site": SITE, "fleet": "trial", "from": T0, "readySeconds": 480}

    def test_a_file_of_another_form_is_refused(self):
        """With 2, without a record, and before Loki or Prometheus is asked."""
        read = mock.Mock(return_value=right()["read"])
        self.assertEqual(self.record(self.HEAD, read=read)[::2], (2, False))

        def change(fleet=(), agent=(), place=(), **more):
            seen = copy.deepcopy(look(0, "ready"))
            seen["fleets"][0].update(fleet)
            for one in seen["fleets"][0]["agents"] if agent else ():
                one.update(agent)
            seen["installations"][0].update(place)
            return [self.HEAD, {**seen, **more}]
        endless = float("inf")
        for lines in ([[1], [2]], [1, 2], [self.HEAD, {"fleetsAt": "x"}], [self.HEAD, {}], change(fleetsAt=True), change(fleetsAt=endless),
                      change(fleetsAt=float("nan")), change(fleetsAt=10**400), change(installationsAt="x"), change(installationsAt=None),
                      change(installationsAt=True), change(installationsAt=endless), change(fleets=7), change(fleets=[1]), change(fleets={}),
                      change(fleets=""), change(installations=[1]), change(installations={}), change(installations=False),
                      change(fleet={"name": 7}), change(fleet={"installationId": None}), change(fleet={"installation": [1]}),
                      change(fleet={"agents": 7}), change(fleet={"agents": None}), change(fleet={"agents": {}}), change(fleet={"agents": [1]}),
                      change(agent={"state": 7}), change(agent={"template": None}), change(place={"installationId": 7}), change(place={"capacity": "1"}),
                      change(place={"availableForNewFleet": True}), change(place={"newFleetBlockers": None}), change(place={"newFleetBlockers": "x"}),
                      change(place={"firstAgentBlockers": [7]}), *([{**self.HEAD, name: value}, look(0)] for name, value in (
                          ("from", "x"), ("from", True), ("from", None), ("from", -endless), ("site", 7), ("fleet", None), ("readySeconds", "480"),
                          ("readySeconds", None), ("readySeconds", endless)))):
            with self.subTest(lines):
                code, said, left = self.record(*lines, read=read)
                self.assertEqual((code, left), (2, False))
                self.assertIn("--in is not a file of the watch", said)
        row = {"type": "qmdestroy", "id": "9100", "starttime": T0 + 605, "status": "OK"}
        for tasks in (None, {"data": []}, [1], [None], [["type", "id", "starttime"]], ["type id starttime"], [row, {"type": "qmdestroy", "id": "9100"}],
                      *([row, {**row, "starttime": at}] for at in (str(T0 + 605), None, True, endless))):
            with self.subTest(tasks):
                (self.dir / "tasks").write_text(json.dumps(tasks))
                code, said, left = self.record(self.HEAD, look(0), tasks=("--tasks", str(self.dir / "tasks")), read=read)
                self.assertEqual((code, left), (2, False))
                self.assertIn("--tasks is not Proxmox's list of tasks", said)
        self.assertEqual(self.record(self.HEAD, look(0), tasks=("--tasks", ""), read=read)[::2], (2, False))  # given, and no file
        (self.dir / "tasks").write_text("[" * 100000)
        code, said, left = self.record(self.HEAD, look(0), tasks=("--tasks", str(self.dir / "tasks")), read=read)
        self.assertEqual((code, left, len(said.splitlines())), (2, False, 1), said[:200])
        read.assert_not_called()

    def test_a_look_that_was_not_read_is_of_the_watch(self):
        """The last look of a watch that had to end has no `installations`, and a call without an answer leaves None."""
        first = look(0)
        for last in ({"fleetsAt": T0 + 60, "fleets": None, "fleetsUnread": "exit 3"}, {"fleetsAt": T0 + 60}, {"fleetsAt": T0 + 60.5, "fleets": []},
                     {**look(1), "installations": None, "installationsUnread": "no list"}, look(1, place=PAUSED)):
            with self.subTest(last):
                code, said, left = self.record(self.HEAD, first, last)
                self.assertEqual((code, said, left), (1, "", True))

    def test_only_a_record_asks_where_the_cluster_is(self):
        """The import, `--help` and the watch do without that file, also when the watch cannot ask for the disk then. A record without it
        ends with 2 and names it."""
        alone = subprocess.run([sys.executable, "-B", "-c", "import sys, relay_agent_trial_check; "
                                "sys.exit(any(name in sys.modules for name in ('relay_agent_network_rows', 'agent_pins')))"],
                               cwd=ROOT / "scripts", check=False)
        self.assertEqual(alone.returncode, 0)
        with mock.patch("relay_agent_network_rows.CLUSTER", "kubernetes/infra/not-there.tf"):
            with self.assertRaises(SystemExit) as ended:
                trial.main(["--help"])
            self.assertEqual(ended.exception.code, 0)
            self.assertEqual(self.watch([look(m, "stopped") for m in range(9)], minutes=5, log=trial.agent_log), 1)
            self.assertIn("could not be read (ValueError)", self.out.getvalue())
            code, said, left = self.record(self.HEAD, look(0), read=trial.sources)
        self.assertEqual((code, left, len(said.splitlines())), (2, False, 1), said)
        self.assertIn("where Prometheus and Loki are: kubernetes/infra/not-there.tf: cannot be read", said)

    def test_it_finds_the_module_beside_it_from_another_directory(self):
        """Loaded by its path, as another program would load it: nothing but the program itself has named the folder of its neighbours. A
        second question adds nothing to where Python looks."""
        load = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('trial', sys.argv[1]); "
                "trial = importlib.util.module_from_spec(spec); spec.loader.exec_module(trial); print(*trial.where()); "
                "path = [*sys.path]; trial.where(); print(sys.path == path)")
        done = subprocess.run([sys.executable, "-B", "-c", load, str(ROOT / "scripts/relay_agent_trial_check.py")], cwd=self.dir,
                              env={name: value for name, value in os.environ.items() if name != "PYTHONPATH"},
                              capture_output=True, text=True, check=False)
        self.assertEqual((done.returncode, done.stdout.split()), (0, [*trial.where(), "True"]), done.stderr)

    def test_a_fault_while_the_sources_are_read_is_no_wrong_file(self):
        for fault in (TypeError, OverflowError):
            with self.subTest(fault), self.assertRaises(fault):
                self.record(self.HEAD, look(0), read=mock.Mock(side_effect=fault("a fault of the program")))
            self.assertEqual((self.err.getvalue(), (self.dir / "r").exists()), ("", False))


if __name__ == "__main__":
    unittest.main()
