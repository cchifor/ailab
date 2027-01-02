"""Offline tests for scripts/relay_agent_trial_check.py: a run that is right passes, and each thing that is wrong or was not
read keeps it from passing. No hub, no Loki, no Prometheus, no cluster and no forge."""
import argparse
import contextlib
import copy
import datetime
import functools
import fractions
import io
import itertools
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_trial_check as trial  # noqa: E402

SITE, T0 = "11111111-1111-4111-8111-111111111111", 1_800_000_000
VM = "qemu/9100"
PASSED, FAILED, NOT_READ = trial.PASSED, trial.FAILED, trial.NOT_READ
STOP, OTHER = "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"  # operations of the hub
BUILT, MAIN = "5e" * 32, "c" * 40
NO_LIMIT = "No token limit. The agent uses only the site's local model, until its time is over or you stop it."
RUNBOOK = (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8")


def said_of_the_site(capacity, free, issues, launch=()):
    return {"capacity": capacity, "availableForNewFleet": free, "newFleetBlockers": [*issues], "firstAgentBlockers": [*issues, *launch]}


# What the hub's readiness says of the site in each state of the run (relay v0.31.5, server/fleets/operator-readiness.ts). FREE, TAKEN and
# PAUSED are three answers of that release as they were measured, TAKEN with a VM that starts.
FREE = said_of_the_site(1, 1, ())
TAKEN = said_of_the_site(1, 0, ["fleet-limit"], ["agent-limit", "pending-settlement", "slots-in-use"])
PAUSED, REPLACED = (said_of_the_site(None, None, [name]) for name in ("cluster-not-ready", "independent-admission-unavailable"))
REMOVED = said_of_the_site(1, 0, ["fleet-limit", "general-bus-required"])  # the agent is removed, its fleet stays


def look(minute, state=None, place=None, fleet=None, **other):
    """One look at the hub: the fleet with one agent in `state`, or none. Its first call ends at `minute` and began five seconds before.
    `other`: another id or generation of that agent."""
    at = T0 + minute * 60
    agents = [{"id": "a", "name": "one", "state": state, "template": "vm", "generation": 1, **other}] if state else []
    there = state is not None if fleet is None else fleet
    fleets = [{"id": "f", "name": "trial", "installationId": SITE, "installation": "site", "agents": agents}] if there else []
    return {"fleetsFrom": at - 5, "fleetsAt": at, "fleets": fleets, "installationsFrom": at,
            "installationsAt": at + 20, "installations": [{"installationId": SITE, "name": "site", **(place or (TAKEN if state else FREE))}]}


def right(later=0):
    """What is read of a right run: 14 minutes, one look a minute and Proxmox's exporter every 30 seconds. `later`: the agent is ready so many
    minutes later, and so is all that comes after it."""
    then = T0 + later * 60
    looks = [look(0), look(1, place=PAUSED), look(2), look(3, "pending"), *(look(4 + n, "starting") for n in range(2 + later)),
             *(look(minute + later, *more) for minute, *more in ((6, "ready"), (7, "running"), (8, "ready"), (9, "ready"), (10, "stopping", REPLACED),
                                                                 (11, "stopped"), (12, "stopped"))),
             *(look(minute + later, place=REMOVED, fleet=True) for minute in (13, 14, 16, 18, 19))]

    def every(first, last):
        return [float(T0 + s) for s in range(first * 60, (last + later) * 60 + 1, 30)]
    log = [[T0 + 5, "pod-1", "inventory_reported", 0, 0, None], [T0 + 330, "pod-1", "operation_result", None, None, None],
           [then + 598, "pod-1", "destroy_sent", None, None, None], [then + 599, "pod-1", "admission_halted", None, None, "stopped"],
           [then + 600, "pod-2", "starting", None, None, None], [then + 602, "pod-2", "inventory_reported", 1, 1, None],
           [then + 610, "pod-2", "operation_result", None, None, None],
           [then + 700, "pod-2", "inventory_reported", 0, 1, None], [then + 770, "pod-2", "inventory_reported", 0, 1, None]]
    return {
        "looks": looks,
        "read": {"unread": {}, "log": log,
                 "recovery": [[then + 598.5, "job", "deleting", None, STOP, None, "pod-1"],
                              [then + 601, "job", "recovery", "hit", STOP, True, "pod-1"]],
                 "vms": [["qemu/9000", every(-5, 19)], ["qemu/9160", every(4, 19)], [VM, every(4, 10)]],
                 "requests": [[[at, 5.0 + (3 if at > then + 420 else 0)] for at in every(0, 19)]]},
        "tasks": [{"type": "qmdestroy", "id": "9100", "starttime": then + 605, "endtime": then + 611, "status": "OK"},
                  {"type": "qmdestroy", "id": "9180", "starttime": then + 600, "status": "OK"},
                  {"type": "qmdestroy", "id": "9100", "starttime": T0 - 9000, "status": "OK"}],
        "seen": list(trial.SEEN), "operation": STOP,
        "image": {"site": SITE, "at": then + 420, "vm": 9100, "vmImage": BUILT, "built": BUILT, "approved": BUILT, "main": MAIN},
        "approval": ({"approvedBy": "Person One", "approvedAt": trial.utc(T0 + 150), "installation": "site", "tokenLimit": NO_LIMIT}, T0 + 150)}


def without(run, *events, after=0):
    """Takes these lines out of the log of the agent, from `after` on."""
    run["read"]["log"] = [line for line in run["read"]["log"] if line[2] not in events or line[0] < after]


def no_new_pod(run):
    """Takes the pod that came in the stop out of the log of the agent."""
    run["read"]["log"] = [line for line in run["read"]["log"] if line[1] != "pod-2"]


def adds(*lines):
    """Puts these lines into the log of the agent."""
    return lambda run: run["read"].update(log=sorted([*run["read"]["log"], *lines], key=lambda line: line[0]))


def sees(minute, state, **more):
    """What the hub says in the look of this minute."""
    def change(run):
        index = next(i for i, seen in enumerate(run["looks"]) if seen["fleetsAt"] == T0 + minute * 60)
        run["looks"][index] = look(minute, state, **more)
    return change


def prometheus(raw, path, query, **asked):
    """What Prometheus answers to either form of the question. `raw`: what it read, {name: [(labels, [[time, value], ...]), ...]}."""
    name, reach = re.fullmatch(r"(\w+)\{.*\}(?:\[(\d+)s\])?", query).groups()
    if path == "/api/v1/query":  # a range selector: each sample with its own time
        found = [(labels, [one for one in row if asked["time"] - int(reach) < one[0] <= asked["time"]]) for labels, row in raw[name]]
    else:  # at each step the last value of five minutes, with the time of the step
        steps = [asked["start"] + n * asked["step"] for n in range(int((asked["end"] - asked["start"]) // asked["step"]) + 1)]
        found = [(labels, [[at, last[-1]] for at in steps if (last := [n for then, n in row if at - 300 < then <= at])]) for labels, row in raw[name]]
    return [{"metric": labels, "values": [[at, str(n)] for at, n in row]} for labels, row in found if row]


def checked(run, limit=trial.READY_SECONDS):
    looks = run["looks"]
    head = {"site": SITE, "fleet": "trial", "from": T0 - 60, "until": looks[-1]["installationsAt"], "readySeconds": limit}
    rows = trial.judge(trial.Run(head, looks, run["read"], run["tasks"], run["seen"], range(9100, 9160), run["image"], run["approval"],
                                 run["operation"]))
    return {f"{row['row']}.{name}": check for row in rows for name, check in row["checks"].items()}


def missing_in(run):
    return checked(run)["remove.slot-free"]["why"]["missingSeconds"]


def judged(run):
    return {name: check["result"] for name, check in checked(run).items()}


def against():
    """{check: [(what speaks against it, the observations that this is made of)]}, at the first moment at which it can and at the last one of the
    watch: 60 seconds before the first look, and 1160 after it. Two observations stand there where one alone says nothing: a fleet or a VM
    and the look that says that none may be there, two deletions of the Job, its word on a pod and what that pod wrote long after it, `stopped`
    and what came after it."""
    first, last = T0 - 60, T0 + 1160

    def vm(at, name="qemu/9102"):
        return lambda run: run["read"]["vms"].append([name, [float(at)]])

    def report(at, instances, volumes=1):
        return adds([at, "pod-1", "inventory_reported", instances, volumes, None])

    def line(at, pod, event, code=None):
        return adds([at, pod, event, None, None, code])

    def job(at, *said):
        return lambda run: run["read"].update(recovery=sorted([*run["read"]["recovery"], [at, *said]], key=lambda one: one[0]))

    def site(index, **place):
        return lambda run: run["looks"][index]["installations"][0].update(place)

    def paused_to_the_end(*change):
        """The watch ends with the first paused look, 80 seconds after the first one began."""
        return lambda run: run["looks"].__delitem__(slice(2, None)) or [one(run) for one in change]

    def nobody_saw_the_agent(run):
        """The watch ends before the fleet was made, and a VM is there between two looks without one."""
        run["looks"] = [look(0), look(1, place=PAUSED), look(2), look(3), look(4)]
        vm(T0 + 110)(run)

    def waits(run):
        for minute in (6, 7, 8, 9, 10, 11, 12, 13, 14, 16, 18):
            sees(minute, "starting")(run)

    def nobody_saw_it_before(run):
        waits(run)
        sees(19, "ready")(run)
        run["looks"][:3] = []
    again, deletes = {**PAUSED, "availableForNewFleet": 1}, {"type": "qmdestroy", "id": "9100", "status": "OK"}
    return {
        "pause.not-offered-while-paused": ((site(0, **again), "site 0"), (site(-1, **again), "site 19")),
        "pause.no-fleet-made": ((sees(0, None, fleet=True), "fleets 0, site 1"),
                                (paused_to_the_end(sees(1, None, place=PAUSED, fleet=True)), "fleets 1, site 1")),
        "pause.no-vm-made": ((vm(first), "vms"), (report(first, 1), "log, log -60"), (paused_to_the_end(vm(T0 + 20)), "vms, site 1"),
                             (paused_to_the_end(report(T0 + 20, 1)), "log, log 20, site 1"), (nobody_saw_the_agent, "vms")),
        "create.one-agent-on-the-site": ((sees(0, "ready", id="b"), "fleets 0"), (sees(19, "ready", id="b"), "fleets 19"), (vm(first), "vms"),
                                         (vm(last), "vms"), (report(first, 2), "log, log -60"), (report(last, 2), "log, log 1160")),
        "create.approval-names-site-no-limit": tuple(  # a person's file has no time in the watch: here no look has a fleet
            (lambda run, said=said: run["approval"][0].update(said) or run.update(looks=[look(n) for n in range(9)]), "approval")
            for said in ({"installation": "another-site"}, {"tokenLimit": "1000 tokens"})),
        "ready.ready-in-time": ((sees(0, "failed"), "fleets 0"), (sees(5, "failed"), "fleets 5"), (waits, ""), (nobody_saw_it_before, "")),
        "image.vm-has-the-approved-image": tuple(
            (lambda run, at=at: run["image"].update(at=at, vm=9101, built="0" * 64), "image") for at in (first, last)),
        "stop.hub-has-the-evidence": ((sees(5, "stopped"), "fleets 5"), (sees(12, "ready"), "fleets 11, fleets 12"), (sees(19, "held"), "fleets 19"),
                                      (sees(19, "failed"), "fleets 19")),
        "stop.agent-pod-replaced-once": (
            (line(first, "pod-3", "site_reported"), "log, log -60"), (line(last, "pod-3", "site_reported"), "log, log 1160"),
            (job(first, "job-0", "recovery", "hit", STOP, True, "pod-2"), "job, job -60, job 601"),
            (job(last, "job-2", "recovery", "hit", STOP, True, "pod-2"), "job, job 1160, job 601"),
            (line(T0 + 538, "pod-2", "site_reported"), "log, log 538, job"),
            (line(T0 + 748.5, "pod-1", "site_reported"), "log, log 748.5, job, job 598.5, job 601"),
            (line(last, "pod-1", "site_reported"), "log, log 1160, job, job 601")),
        "stop.recovery-of-this-delete": ((job(first, "job-0", "deleting", None, OTHER, None, "pod-1"), "job, job -60, operation"),
                                         (job(last, "job", "deleting", None, OTHER, None, "pod-1"), "job, job 1160, operation")),
        "stop.disk-on-its-holder": ((report(T0 + 720, 0, 0), "log, log 720, fleets 11"), (report(last, 0, 0), "log, log 1160"),
                                    (report(last, 1), "log, log 1160"),
                                    # The report of 602 has a VM, and is from after this `stopped` as well.
                                    (lambda run: sees(5, "stopped")(run) or report(T0 + 365, 0, 0)(run), "log, fleets 5")),
        "stop.one-delete-sent": tuple((lambda run, at=at: run["tasks"].append({**deletes, "starttime": at}), "tasks") for at in (first, last)),
        "remove.agent-gone": ((sees(19, "stopped"), "fleets 19"),),
        "remove.slot-free": ((site(-1, **TAKEN), "site 19"),),
        "remove.no-vm-left": ((vm(T0 + 930), "vms, fleets 13"), (report(T0 + 930, 1), "log, log 930, fleets 13"), (vm(last), "vms"),
                              (report(last, 1), "log, log 1160")),
        "whole-run.agents-log-has-no-alarm": (
            (line(first, "pod-1", "receipt_refused"), "log, log -60"), (line(last, "pod-2", "receipt_refused"), "log, log 1160"),
            (line(first, "pod-0", "admission_halted", "stopped"), "log, log -60"), (line(last, "pod-2", "admission_halted", "stopped"), "log, log 1160")),
    }


def one_less(make):
    """What `make` gives, each time with another observation taken out or with noise in it: (what was done, the run). Taken out are both answers of
    each look, each answer of a source, each line of the two logs (`job` is the recovery Job's), and what the persons gave."""
    keys = {"fleets": "fleets", "site": "installations", "log": "log", "job": "recovery"}

    def take(run, what):
        name, _, at = what.partition(" ")
        key = keys.get(name, name)
        if name in ("fleets", "site"):
            next(seen for seen in run["looks"] if seen["fleetsAt"] == T0 + float(at) * 60)[key] = None
        elif at:
            run["read"][key] = [line for line in run["read"][key] if line[0] - T0 != float(at)]
        else:
            (run["read"] if key in run["read"] else run)[key] = None

    def more(name, *lines):
        return lambda run: run["read"].update({name: sorted([*run["read"][name], *lines], key=lambda line: line[0])})

    def full(name, *line):
        """Ordinary lines up to the limit, all from before the stop."""
        def change(run):
            more(name, *([T0 + n / 10, *line] for n in range(trial.LOG_LIMIT - len(run["read"][name]))))(run)
            run["read"]["unread"][name] = trial.CUT
        return change
    noise = {"a line that names no pod": more("log", [T0 + 1, None, "starting", None, None, None]),
             "the same in the Job's log": more("recovery", [T0 + 1, None, "following", None, None, None, None]),
             "more lines than one answer holds": full("log", "pod-1", "site_reported", None, None, None),
             "the same of the Job": full("recovery", "job", "following", None, None, None, "pod-1")}
    run = make()
    whats = [*(f"{name} {(seen['fleetsAt'] - T0) / 60:g}" for seen in run["looks"] for name in ("fleets", "site")),
             *(f"{name} {line[0] - T0:g}" for name in ("log", "job") for line in run["read"][keys[name]]),
             "vms", "requests", "log", "job", "tasks", "image", "approval", "operation"]
    for what in (*whats, *noise):
        run = make()
        noise.get(what, lambda run: take(run, what))(run)
        yield what, run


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
        def two_agents(run):
            agents = run["looks"][6]["fleets"][0]["agents"]
            agents.append({**agents[0], "id": "b"})

        def slow(run):
            run["looks"][6:6] = [look(12, "starting")]
            for seen in run["looks"][7:]:
                for name in ("fleetsFrom", "fleetsAt", "installationsFrom", "installationsAt"):
                    seen[name] += 600
        cases = {
            "pause.no-fleet-made": sees(1, "pending", place=PAUSED),
            "pause.no-vm-made": lambda run: run["read"]["vms"].append(["qemu/9102", [T0 + 50.0]]),
            "create.one-agent-on-the-site": two_agents,
            "create.approval-names-site-no-limit": lambda run: run["approval"][0].update(installation="another-site"),
            "ready.ready-in-time": slow,
            "image.vm-has-the-approved-image": lambda run: run["image"].update(vmImage="0" * 64),
            "stop.hub-has-the-evidence": lambda run: [sees(m, "held")(run) for m in (11, 12)] and run["looks"].__delitem__(slice(13, None)),
            "stop.agent-pod-replaced-once": adds([T0 + 748.5, "pod-1", "site_reported", None, None, None]),
            "stop.recovery-of-this-delete": lambda run: run.update(operation=OTHER),
            "stop.disk-on-its-holder": lambda run: run["read"]["log"][-1].__setitem__(4, 0),
            "stop.one-delete-sent": lambda run: run["tasks"].append({**run["tasks"][0], "starttime": T0 + 640}),
            "remove.slot-free": lambda run: [seen["installations"][0].update(TAKEN) for seen in run["looks"][13:]],
            "remove.no-vm-left": lambda run: run["read"]["vms"][2][1].append(T0 + 13 * 60 + 200.0),
            "whole-run.agents-log-has-no-alarm": lambda run: run["read"]["log"].append([T0 + 800, "pod-2", "admission_halted", None, None, None]),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertEqual(self.after(change)[name], FAILED)
        def every_look(run, **other):
            for seen in run["looks"]:
                for one in (one for fleet in seen["fleets"] for one in fleet["agents"]):
                    one.update(other)

        def beside(run):
            """Another fleet of the same installation has an agent at the click on "Stop"."""
            mine = run["looks"][10]["fleets"][0]
            run["looks"][10]["fleets"].append({**mine, "id": "g", "name": "another", "agents": [{**mine["agents"][0], "id": "b"}]})
        for what, change in (("another agent took its place", sees(12, "stopped", id="b")), ("it was started anew", sees(12, "stopped", generation=2)),
                             ("its first life was never seen", lambda run: every_look(run, generation=2)), ("an agent of another fleet", beside)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["create.one-agent-on-the-site"], FAILED)

        def failed_beside_it(run):
            for seen in run["looks"][4:6]:
                agents = seen["fleets"][0]["agents"]
                agents.insert(0, {**agents[0], "id": "b", "state": "failed"})
        got = self.after(failed_beside_it)  # the other one fails the run, and its state is none of the run's agent
        self.assertEqual((got["create.one-agent-on-the-site"], got["ready.ready-in-time"]), (FAILED, PASSED))

    def test_what_speaks_against_a_check_counts_in_the_whole_watch(self):
        """Nothing lifts it: no answer of a person, and it needs no VM that was seen while the agent ran."""
        def not_seen_while_it_ran(run):
            run["read"]["vms"][2][1][:] = [at for at in run["read"]["vms"][2][1] if not T0 + 360 <= at <= T0 + 535]
        cases = against()
        for name, changes in cases.items():
            for n, (change, _) in enumerate(changes):
                for what, more in (("as it is", lambda run: None), ("no VM while it ran", not_seen_while_it_ran),
                                   ("with every answer", lambda run: run["seen"].extend(trial.ANSWERED))):
                    with self.subTest(name, n=n, what=what):
                        self.assertEqual(self.after(lambda run: change(run) or more(run))[name], FAILED)
        # The table of the program has every check, and these are the ones that something can speak against.
        text = pathlib.Path(trial.__file__).read_text(encoding="utf-8").partition("# check ")[2].partition("\nclass Run")[0]
        rows = re.findall(r"(?m)^# ([a-z-]+) +\| (.+?) +\| \S", text)
        self.assertEqual(sorted(name for name, _ in rows), sorted(name.split(".")[1] for name in judged(right())))
        self.assertEqual({name for name, against in rows if against != "nothing does"}, {name.split(".")[1] for name in cases})

    def test_what_speaks_against_a_check_needs_nothing_but_itself(self):
        """Each other observation is taken out, one after the other, and noise comes in: it stays `failed`, also with every answer of a person."""
        for name, changes in against().items():
            for n, (change, made_of) in enumerate(changes):
                def wrong():
                    run = right()
                    change(run)
                    run["seen"] += trial.ANSWERED
                    return run
                with self.subTest(name, n=n):
                    self.assertEqual(sorted(what for what, run in one_less(wrong) if judged(run)[name] != FAILED),
                                     sorted(made_of.split(", ") if made_of else []))

    def test_a_right_run_of_which_something_was_not_read_never_failed(self):
        """A quick one and a slow one. Right after the removal the hub still names the stop that it waits for."""
        for later in (0, 3):
            def settles():
                run = right(later)
                for seen in run["looks"][13 + later:15 + later]:
                    seen["installations"][0].update(said_of_the_site(1, 0, ["fleet-limit"], ["pending-settlement"]))
                return run

            def gap(first, last):
                """No look at the hub was read for some time."""
                run = settles()
                for seen in run["looks"][first:last]:
                    seen.update(fleets=None, installations=None)
                return run
            def rests(name, first, last):
                """The collection of one of the two logs rested, or ended, and no answer says so."""
                run = settles()
                run["read"][name][first:last] = []
                return run
            self.assertEqual(set(judged(settles()).values()), {PASSED})
            rested = ((f"no {name} from {first} to {last}", rests(name, first, last)) for name in ("log", "recovery")
                      for first, last in itertools.combinations(range(len(settles()["read"][name]) + 1), 2))
            gaps = ((f"no look from {first} to {last}", gap(first, last))
                    for first, last in itertools.combinations(range(len(settles()["looks"]) + 1), 2))
            with self.subTest(later=later):
                self.assertEqual({what: wrong for what, run in (*one_less(settles), *gaps, *rested)
                                  if (wrong := [name for name, result in judged(run).items() if result == FAILED])}, {})

    def test_what_is_missing_at_the_end_of_a_log_is_not_absent(self):
        """Loki gives the oldest lines. What they have counts: the pod that the Job deleted at 598.5 still writes 150 seconds after it."""
        def cut(*logs, last=None):
            def change(run):
                run["read"]["unread"].update(dict.fromkeys(logs, trial.CUT))
                if last:
                    no_new_pod(run)
                    adds([T0 + last, "pod-1", "site_reported", None, None, None])(run)
            return change
        names = "stop.agent-pod-replaced-once", "whole-run.agents-log-has-no-alarm", "stop.recovery-of-this-delete"
        for change, results in ((cut(), (PASSED, PASSED, PASSED)), (cut("log"), (NOT_READ, NOT_READ, PASSED)),
                                (cut("recovery"), (NOT_READ, NOT_READ, NOT_READ)), (cut("log", last=748), (NOT_READ, NOT_READ, PASSED)),
                                (cut("log", last=748.5), (FAILED, NOT_READ, PASSED))):
            with self.subTest(results):
                got = self.after(change)
                self.assertEqual(tuple(got[name] for name in names), results)
        # Of an answer with no line that can be read nothing is known.
        self.assertNotIn(FAILED, self.after(lambda run: cut("log")(run) or run["read"].update(log=[])).values())

    def test_a_log_whose_collection_stopped_says_nothing_of_what_came_after_it(self):
        """Loki's answer is a whole one, and it does not say why its last line is the last one. The agent's log ends right before the Job deletes the
        pod, or somewhere after that, and the log of the Job is complete. A new pod and an alarm can both have come and not be there."""
        pod, alarm = "stop.agent-pod-replaced-once", "whole-run.agents-log-has-no-alarm"
        for last, replaced, quiet in ((598, NOT_READ, NOT_READ), (599, NOT_READ, NOT_READ), (600, PASSED, NOT_READ), (610, PASSED, NOT_READ),
                                      (700, PASSED, NOT_READ), (770, PASSED, PASSED)):
            for seen in ([], [pod, alarm]):
                with self.subTest(last, seen=bool(seen)):
                    run = right()
                    run["read"]["log"] = [line for line in run["read"]["log"] if line[0] <= T0 + last]
                    run["seen"] += [name.split(".")[1] for name in seen]
                    got = checked(run)
                    self.assertEqual([got[name]["result"] for name in (pod, alarm)], [PASSED, PASSED] if seen else [replaced, quiet])
                    self.assertEqual([got[name].get("source") for name in (pod, alarm)],
                                     ["a person" if seen and result == NOT_READ else None for result in (replaced, quiet)])
                    self.assertNotIn(FAILED, {check["result"] for check in got.values()})
        self.assertIn("at its name and its age", trial.by_hand("agent-pod-replaced-once", None))
        for what, change in (("the delete was not sent", lambda run: without(run, "destroy_sent")),
                             ("the last report has a VM", lambda run: run["read"]["log"][-1].__setitem__(3, 1)),
                             ("the only report without one is from before the delete", lambda run: without(run, "inventory_reported", after=T0 + 9)
                              or adds([T0 + 715, "pod-1", "inventory_reported", 0, 1, None], [T0 + 716, "pod-1", "destroy_sent", None, None, None])(run))):
            with self.subTest(what):
                self.assertEqual(self.after(change)[alarm], NOT_READ)

    def test_the_quickest_run_has_the_line_that_shows_that_the_log_went_on(self):
        """No step waits between `stopped` and "Remove": here the next look, twenty seconds later, has no agent any more, and the watch ends with the
        first look that it can end with. The new pod reports at its start, with the VM still there or already gone, and then every 300 seconds. The
        hub says `stopped` at once, or when a lease has run out: then no report lies between a minute after it and the end."""
        def quick(at, *state, **more):
            return {**look(at / 60, *state, **more), "fleetsFrom": T0 + at - 1, "installationsAt": T0 + at + 1}

        def run_of(stopped, instances, last):
            run = right()
            run["looks"][11:] = [*(quick(at, "stopping", place=REPLACED) for at in range(620, stopped, 20)), quick(stopped, "stopped"),
                                 *(quick(at, place=REMOVED, fleet=True) for at in range(stopped + 20, stopped + 341, 20))]
            run["read"]["log"][5:] = [line for line in ([T0 + 602, "pod-2", "inventory_reported", instances, 1, None],
                                                        [T0 + 608, "pod-2", "operation_result", None, None, None],
                                                        [T0 + 905, "pod-2", "inventory_reported", 0, 1, None]) if line[0] <= T0 + last]
            return run
        for stopped, instances in itertools.product((612, 850), (0, 1)):
            with self.subTest(stopped=stopped, instances=instances):
                run = run_of(stopped, instances, 905)
                self.assertEqual(missing_in(run), 0)
                self.assertEqual({name: result for name, result in judged(run).items() if result != PASSED}, {})
                self.assertGreater(missing_in({**run, "looks": run["looks"][:-1]}), 0)
                self.assertEqual(judged(run_of(stopped, 1, 608))["whole-run.agents-log-has-no-alarm"], NOT_READ)

    def test_the_fleet_keeps_its_id_and_may_get_another_name(self):
        def renamed(run, first):
            for seen in run["looks"][first:]:
                for fleet in seen["fleets"]:
                    fleet["name"] = "renamed"
        self.assertEqual(set(self.after(lambda run: renamed(run, 8)).values()), {PASSED})

    def test_an_agent_is_gone_only_when_a_look_after_the_removal_no_longer_has_it(self):
        """No look says when "Remove" was clicked. One that still has the agent can be from before that."""
        def unread(run, first):
            for seen in run["looks"][first:]:
                seen.update(fleets=None, fleetsUnread="exit 5")

        def gone_and_back(run):
            for minute in (13, 16):
                sees(minute, "stopped")(run)
        for what, change, result in (
                ("the watch ended with the agent stopped", lambda run: run["looks"].__delitem__(slice(13, None)), NOT_READ),
                ("the hub was not read any more", lambda run: unread(run, 13), NOT_READ),
                ("every later look still has it", lambda run: [sees(m, "stopped")(run) for m in (13, 14, 16, 18, 19)], NOT_READ),
                ("it was missing, and is there again in the last look", sees(19, "stopped"), FAILED),
                ("the same, and then it was gone", gone_and_back, PASSED),
                ("no agent was ever there", lambda run: run.update(looks=[look(n) for n in range(9)]), NOT_READ)):
            with self.subTest(what):
                run = right()
                change(run)
                check = checked(run)["remove.agent-gone"]
                self.assertEqual((check["result"], "byHand" in check), (result, result == NOT_READ))

    def test_only_a_rise_that_was_seen_while_the_agent_ran_is_an_answer(self):
        """The hub says ready at 240 seconds, and the last look at the running agent began at 535. The counter has no key, so both samples of a
        rise are from between the two, and a minute away from either: they have another clock. What rose later can be of another key: the VM is gone
        at 611, and the hub says stopped at 660."""
        def counter(first, *values):
            """From `first` seconds on, one sample every 30 seconds; the last value stays. None: this one was not read."""
            values = [*values, *[values[-1]] * (39 - len(values) - first // 30)]
            return [[float(T0 + first + 30 * i), float(n)] for i, n in enumerate(values) if n is not None]
        for what, rows, result, rose in (
                ("asked before the agent was ready", [counter(0, *[5] * 8, 8)], NOT_READ, 0),
                ("in the minute after that", [counter(0, *[5] * 9, 8)], NOT_READ, 0), ("up to its end", [counter(0, *[5] * 10, 8)], NOT_READ, 0),
                ("the same, and once while it ran", [counter(0, *[5] * 10, 8, 9)], PASSED, 1),
                ("the first second and the last one", [[[T0 + 300.0, 5.0], [T0 + 475.0, 6.0]]], PASSED, 1),
                ("a second before the first", [[[T0 + 299.0, 5.0], [T0 + 475.0, 6.0]]], NOT_READ, 0),
                ("a second after the last", [[[T0 + 300.0, 5.0], [T0 + 476.0, 6.0]]], NOT_READ, 0),
                ("a minute before the last look at the running agent", [counter(0, *[5] * 15, 6)], PASSED, 1),
                ("in the minute before that look", [counter(0, *[5] * 16, 6)], NOT_READ, 0),
                ("first seen when that look ended", [counter(0, *[5] * 18, 6)], NOT_READ, 0),
                ("between the last sample with a VM and the look that says stopped", [counter(0, *[5] * 22, 6)], NOT_READ, 0),
                ("after that look", [counter(0, *[5] * 23, 6)], NOT_READ, 0),
                ("nothing was asked", [counter(0, 5)], NOT_READ, 0),
                ("an old counter that is read for the first time", [counter(390, 5000)], NOT_READ, 0),
                ("the same, beside one that rose", [counter(390, 5000), counter(0, *[5] * 14, 7)], PASSED, 2),
                ("one sample is missing", [counter(0, *[5] * 14, None, 7)], PASSED, 2),
                ("the counter fell", [counter(0, *[5] * 14, 3)], NOT_READ, 0), ("it fell while the agent ran", [counter(0, *[5] * 15, 3, 3)], NOT_READ, 0),
                ("it fell, and then rose", [counter(0, *[5] * 14, 3, 4)], PASSED, 1),
                ("it fell, beside one that rose", [counter(0, *[5] * 15, 0), counter(0, *[5] * 15, 7)], PASSED, 2),
                ("no counter was read while the agent ran", [counter(0, 5)[:9]], NOT_READ, 0), ("no counter at all", [], NOT_READ, 0)):
            with self.subTest(what):
                run = right()
                for minute in (4, 5):
                    sees(minute, "ready")(run)
                run["read"].update(requests=rows)
                check = checked(run)["task.local-model-answered"]
                self.assertEqual((check["result"], check["why"]["requests"]), (result, rose))

    def test_what_prometheus_read_counts_from_the_time_at_which_it_was_read(self):
        """From what it read to the verdict. Asked for a value at each step, it gives the last one before that with the time of the step."""
        def series(start, *values):
            """Read every 60 seconds from `start` on, and the last value stays."""
            return [[float(T0 + at), values[min(n, len(values) - 1)]] for n, at in enumerate(range(start, 1140, 60))]
        looks = [look(0), look(46 / 60, place=PAUSED), look(76 / 60, place=PAUSED), look(122 / 60)]  # paused in the answers of 66 and of 96
        guests, router = series(-26, 1), [[T0 + at, n] for at, n in ((320.0, 5), (350.0, 5), (430.0, 6), (440.0, 6), (470.0, 6), (500.0, 6), (530.0, 6))]
        for what, name, others, first, requests, result in (
                # The counter rose at 355, before the agent was ready at 360, and was not read between 350 and 430. A rise counts from 420 to 475.
                ("a request from before the agent", "task.local-model-answered", guests, 94, router, NOT_READ),
                ("one while it ran", "task.local-model-answered", guests, 94, [[at, n + (at == T0 + 470)] for at, n in router], PASSED),
                # The last look without the agent began at 117. Proxmox was read at 34 and at 94, and the last minute before 117 is for the clocks.
                ("a VM before the agent", "pause.no-vm-made", guests, 34, router, FAILED),
                ("a VM in the last minute before it", "pause.no-vm-made", guests, 94, router, NOT_READ),
                ("the VM is there only after it", "pause.no-vm-made", guests, 120, router, PASSED),
                ("Proxmox was not read during the pause", "pause.no-vm-made", [one for one in guests if one[0] != T0 + 94], 120, router, NOT_READ)):
            run = right()
            run["looks"][:3] = looks
            mine = [one for one in others if T0 + first <= one[0] <= T0 + 610]
            raw = {"pve_guest_info": [({"id": "qemu/9000"}, others), ({"id": VM}, mine)], "llm_router_requests_total": [({}, requests)]}
            read = trial.sources(T0 - 60, T0 + 1160, "local", lambda base, path, **query: prometheus(raw, path, **query) if "{job=" in query["query"] else [])
            run["read"].update(vms=read["vms"], requests=read["requests"])
            with self.subTest(what):
                self.assertEqual((read["unread"], judged(run)[name]), ({}, result))

    def test_one_vm_was_deleted_once_and_in_the_stop(self):
        """The last look at the running agent began at 535 seconds, the first one that says stopped ended at 660, and a minute is for the
        clocks."""
        def at(*seconds, **more):
            return lambda run: run.update(tasks=[{**run["tasks"][0], "starttime": T0 + s, **more} for s in seconds])

        def two(run):
            run["read"]["vms"].append(["qemu/9102", [T0 + 400.0]])
            at(605)(run)
            run["tasks"].append({**run["tasks"][0], "id": "9102"})
        for what, change, result in (
                # The list holds the newest fifty of its host, so one without this delete was saved too late, or somewhere else.
                ("it is not in the list", at(), NOT_READ), ("only older ones are", at(-9000), NOT_READ),
                ("it did not end well", at(605, status="WARNINGS: 1"), FAILED), ("two", at(605, 1100), FAILED),
                ("it was of another VM", at(605, id="9102"), FAILED), ("one before the agent ran", at(200, 605), FAILED),
                ("the first second", at(475), PASSED), ("before it", at(474), NOT_READ), ("the last second", at(720), PASSED), ("after it", at(721), NOT_READ),
                ("it still runs, so nobody knows how it ends", at(605, status=None), NOT_READ),
                ("it was of another VM, and the exporter showed none", lambda run: at(605, id="9102")(run) or run["read"].update(vms=None), NOT_READ),
                ("two VMs ran, and one was deleted", lambda run: two(run) or run["tasks"].pop(), NOT_READ),
                ("two VMs ran, and each was deleted once", two, FAILED)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["stop.one-delete-sent"], result)

    def test_what_was_not_read_did_not_pass(self):
        cases = {
            "pause.not-offered-while-paused": lambda run: run["looks"].pop(1),
            "pause.offered-before": lambda run: run["looks"].pop(0),
            "pause.no-vm-made": lambda run: run["read"].update(vms=None),
            "task.local-model-answered": lambda run: run["read"].update(requests=None),
            "stop.one-delete-sent": lambda run: run.update(tasks=None),
            "stop.agent-pod-replaced-once": lambda run: run["read"].update(log=None),
            "stop.recovery-of-this-delete": lambda run: run.update(operation=None),
            "create.approval-names-site-no-limit": lambda run: run.update(approval=None),
            "image.vm-has-the-approved-image": lambda run: run.update(image=None),
            # The agent's report counts the disks of the site and names none, so it is no word for this one.
            "stop.disk-on-its-holder": lambda run: run["seen"].remove("disk-on-its-holder"),
            "remove.slot-free": lambda run: [seen["installations"][0].update(REPLACED) for seen in run["looks"][13:]],
            "remove.no-vm-left": lambda run: run["looks"].__delitem__(slice(14, None)) or run["read"].update(
                vms=[[name, [at for at in times if at < T0 + 800]] for name, times in run["read"]["vms"]]),
            "whole-run.agents-log-has-no-alarm": lambda run: run["read"].update(log=[]),
            "task.only-the-local-model": lambda run: run["seen"].remove("only-the-local-model"),
            "task.compose-ran-its-test": lambda run: run["seen"].remove("compose-ran-its-test"),
            "remove.agent-gone": lambda run: run["looks"].__delitem__(slice(13, None)),
        }
        for name, change in cases.items():
            with self.subTest(name):
                run = right()
                change(run)
                check, short = checked(run)[name], name.split(".")[1]
                self.assertEqual((check["result"], check.get("byHand")),
                                 (NOT_READ, trial.by_hand(short, ("f", "a", 1)) if short in trial.BY_HAND else None))
        self.assertEqual([name for name, check in checked(right()).items() if "byHand" in check], [])
        # The two that are about one agent name it, and every sentence has a check of its own.
        self.assertEqual({short for short in trial.BY_HAND if "`a`" in trial.by_hand(short, ("f", "a", 1))},
                         {"disk-on-its-holder", "vm-has-the-approved-image"})
        self.assertLessEqual(set(trial.BY_HAND), {name.split(".")[1] for name in judged(right())})
        self.assertNotIn("{", "".join(trial.by_hand(short, None) for short in trial.BY_HAND))

    def test_each_check_that_a_person_answers_says_what_to_read(self):
        """Nothing came from a person: then each of these checks has a sentence, and for what was only seen also how the record is told."""
        run = right()
        run.update(tasks=None, seen=[], operation=None, image=None, approval=None)
        told = {name.split(".")[1]: check.get("byHand") for name, check in checked(run).items() if check["result"] != PASSED}
        self.assertEqual({short for short, sentence in told.items() if sentence}, Commands.OF_A_PERSON)
        self.assertEqual(set(told), Commands.OF_A_PERSON)
        self.assertEqual({short for short, sentence in told.items() if sentence.endswith(f" Then give `--seen {short}` to the record.")},
                         set(trial.SEEN))

    def test_a_persons_answer_fills_what_was_not_read_and_lifts_no_failure(self):
        def waits(*minutes):
            return lambda run: run.update(looks=[look(0), look(1, place=PAUSED), look(2), look(3, "starting"),
                                                 *(look(m, "starting") for m in minutes[:-1]), look(minutes[-1], "ready")])
        cases = {  # one change after which the sources say nothing, and one after which they speak against it
            "pause.no-vm-made": (lambda run: run["read"].update(vms=None), lambda run: run["read"]["vms"].append(["qemu/9102", [T0 + 50.0]])),
            "remove.no-vm-left": (lambda run: run["read"].update(vms=None), lambda run: run["read"]["vms"][2][1].append(T0 + 13 * 60 + 200.0)),
            "ready.ready-in-time": (waits(9, 11), waits(11.5, 12)),
            "task.local-model-answered": (lambda run: run["read"].update(requests=None), None),  # this source never speaks against it
            "stop.agent-pod-replaced-once": (no_new_pod, adds([T0 + 748.5, "pod-1", "site_reported", None, None, None])),
            "remove.agent-gone": (lambda run: run["looks"].__delitem__(slice(13, None)), sees(19, "stopped")),
            "whole-run.agents-log-has-no-alarm": (lambda run: run["read"].update(log=[]), adds([T0 + 800, "pod-2", "receipt_refused", None, None, None])),
        }
        self.assertEqual({name.split(".")[1] for name in cases}, {*trial.ANSWERED})
        for name, (unread, wrong) in cases.items():
            short = name.split(".")[1]
            for change, seen, result in ((unread, [], NOT_READ), (unread, [short], PASSED), (wrong, [], FAILED), (wrong, [short], FAILED)):
                if change is None:
                    continue
                run = right()
                change(run)
                run["seen"] += seen
                check = checked(run)[name]
                with self.subTest(name, seen=seen, result=result):
                    self.assertEqual((check["result"], check.get("source"), check.get("byHand", "").endswith(f"give `--seen {short}` to the record.")),
                                     (result, "a person" if result == PASSED else None, result == NOT_READ))
        # What the sources show stays their word, and an answer is for its own check alone.
        run = right()
        run["seen"] += trial.ANSWERED
        self.assertEqual([name for name in cases if "source" in checked(run)[name]], [])
        run["looks"].pop(0)
        self.assertEqual(judged(run)["pause.offered-before"], NOT_READ)

    def test_silence_of_a_source_that_never_showed_the_vm_is_no_absence(self):
        got = self.after(lambda run: run["read"]["vms"].pop())
        self.assertEqual({got[name] for name in ("pause.no-vm-made", "remove.no-vm-left", "stop.one-delete-sent",
                                                 "image.vm-has-the-approved-image")}, {NOT_READ})

    def test_the_vm_of_the_agent_is_none_of_the_pause(self):
        """The last look without the agent began at 115 seconds. Its VM can be there right after that, and by another clock a minute before it."""
        def long_pause(read):
            """Paused in the answers of 65 and 140, and a VM at 80. `read`: the next look at the fleets, before the one with the agent."""
            def change(run):
                run["looks"][:3] = [look(0), look(45 / 60, place=PAUSED), look(2, place=PAUSED), look(2.5) if read else {**look(2.5), "fleets": None}]
                run["read"]["vms"].append(["qemu/9102", [T0 + 80.0]])
            return change
        for what, change, result in (
                ("the agent's own VM, right after that look began", lambda run: run["read"]["vms"][2][1].insert(0, T0 + 116.0), PASSED),
                ("a VM after the pause and before the agent", lambda run: run["read"]["vms"].append(["qemu/9102", [T0 + 115.0]]), NOT_READ),
                ("a VM before the pause", lambda run: run["read"]["vms"].append(["qemu/9102", [T0 + 50.0]]), FAILED),
                ("a VM in the pause, and the next look was read", long_pause(True), FAILED), ("the same, and it was not", long_pause(False), FAILED),
                # No look at the fleets has the run's agent, so nobody knows whose VM it is.
                ("no fleet was read", lambda run: [seen.update(fleets=None) for seen in run["looks"]], NOT_READ),
                ("no word of Proxmox from that time", lambda run: run["read"].update(
                    vms=[[name, [at for at in times if at > T0 + 121]] for name, times in run["read"]["vms"]]), NOT_READ),
                ("the agent is there in the first look", lambda run: run["looks"].__setitem__(slice(0, 3), [look(1, "pending", PAUSED)]), NOT_READ)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["pause.no-vm-made"], result)

    def test_a_vm_in_the_minute_before_the_agent_is_no_word(self):
        """Prometheus and Loki have another clock than the looks. With the one of this PC ahead, the agent's own VM stands before the last look
        without the agent, which began at 115 seconds."""
        for at, result, seen in ((55, FAILED, FAILED), (55.5, NOT_READ, PASSED), (115, NOT_READ, PASSED), (115.5, PASSED, PASSED)):
            for source, change in (("Prometheus", lambda run: run["read"]["vms"][2][1].insert(0, T0 + at)),
                                   ("Loki", adds([T0 + at, "pod-1", "inventory_reported", 1, 1, None]))):
                with self.subTest(source, at=at):
                    run = right()
                    change(run)
                    check = checked(run)["pause.no-vm-made"]
                    unclear = {"vms": [9100] if source == "Prometheus" else [], "reported": int(source == "Loki"), "clocks": 60}
                    self.assertEqual(check["result"], result)
                    if result != FAILED:
                        self.assertEqual(check["why"].get("unclear"), unclear if result == NOT_READ else None)
                    run["seen"].append("no-vm-made")  # a person's word fills it, as it fills everything that was not read
                    self.assertEqual(judged(run)["pause.no-vm-made"], seen)

    def test_a_vm_has_some_time_to_go_after_the_removal(self):
        """The agent is gone in the look of 780 seconds. What the exporter and a report still show in the 150 seconds after it is no VM left."""
        for at, result in ((781, PASSED), (929, PASSED), (930, FAILED)):
            for change in (lambda run: run["read"]["vms"][2][1].append(float(T0 + at)), adds([T0 + at, "pod-2", "inventory_reported", 1, 1, None])):
                with self.subTest(at):
                    self.assertEqual(self.after(change)["remove.no-vm-left"], result)

    def test_a_time_that_lies_between_two_looks_is_decided_only_when_both_ends_agree(self):
        def looks(*minutes):
            return lambda run: run.update(looks=[look(0), look(1, place=PAUSED), look(2), look(3, "starting"),
                                                 *(look(m, "starting") for m in minutes[:-1]), look(minutes[-1], "ready")])
        self.assertEqual(self.after(looks(9, 9.5))["ready.ready-in-time"], PASSED)
        self.assertEqual(self.after(looks(9, 11))["ready.ready-in-time"], NOT_READ)
        self.assertEqual(self.after(looks(11.5, 12))["ready.ready-in-time"], FAILED)
        # Without a look before the agent nobody knows how long it took at the most.
        self.assertEqual(self.after(lambda run: run["looks"].__delitem__(slice(0, 3)))["ready.ready-in-time"], NOT_READ)
        # The limit that the watch was given, and the record says it. The two ends: 535 (the last look before ready began) less 180 (the first
        # one with the agent ended), and 660 (the first one that says ready ended) less 115 (the last one without the agent began).
        for limit, result in ((354, FAILED), (355, NOT_READ), (480, NOT_READ), (544, NOT_READ), (545, PASSED)):
            with self.subTest(limit):
                run = right()
                looks(9, 11)(run)
                check = checked(run, limit)["ready.ready-in-time"]
                self.assertEqual((check["result"], check["why"]), (result, {"seconds": [355, 545], "limit": limit}))

    def test_the_time_that_a_call_takes_belongs_to_the_wait(self):
        """The hub answered at 119 that there is no agent, and the call ended at 125. The approval came at 120 and the agent was ready at 601, so
        after 481 seconds. The call that says so ended at 604: from end to end that looks like 479."""
        run = right()
        run["looks"] = [look(0), look(1, place=PAUSED), {**look(125 / 60), "fleetsFrom": T0 + 119}, look(4, "starting"),
                        {**look(604 / 60, "ready"), "fleetsFrom": T0 + 598}]
        check = checked(run)["ready.ready-in-time"]
        self.assertEqual((check["result"], check["why"]), (NOT_READ, {"seconds": [0, 485], "limit": 480}))

    def test_a_site_whose_agent_is_replaced_is_no_paused_one(self):
        self.assertEqual(self.after(lambda run: run["looks"][1]["installations"][0].update(REPLACED))["pause.not-offered-while-paused"], NOT_READ)
        # Nor does a pause after the run began count for this row, as a person makes one after a fault.
        def late(run):
            run["looks"][1] = look(1)
            run["looks"][12]["installations"][0].update(PAUSED)
        self.assertEqual(self.after(late)["pause.not-offered-while-paused"], NOT_READ)

    def test_only_a_site_that_was_offered_paused_and_offered_again_was_paused(self):
        """A site that is not ready for another reason has the same word, as before its agent was up."""
        for places, before, again, looks in (
                ([FREE, PAUSED, FREE], PASSED, PASSED, 1), ([PAUSED, FREE, FREE], NOT_READ, PASSED, 1), ([FREE, PAUSED, PAUSED], PASSED, NOT_READ, 2),
                ([PAUSED, FREE, PAUSED], NOT_READ, PASSED, 1), ([PAUSED, FREE, PAUSED, FREE], PASSED, PASSED, 1),
                ([PAUSED, REPLACED, FREE], NOT_READ, PASSED, 1), ([FREE, PAUSED, REPLACED, PAUSED, FREE], PASSED, PASSED, 2)):
            def change(run):
                run["looks"][:3] = [look(n / 2, place=place) for n, place in enumerate(places)]
            run = right()
            change(run)
            with self.subTest([[FREE, PAUSED, REPLACED].index(place) for place in places]):
                got = checked(run)
                self.assertEqual((got["pause.offered-before"]["result"], got["pause.offered-again"]["result"],
                                  got["pause.not-offered-while-paused"]["why"]["looks"]), (before, again, looks))
        # A fleet that is there in the first look after the pause can be from it.
        def late(run):
            run["looks"][:3] = [look(0), look(0.5, place=PAUSED), look(1, place=PAUSED), look(2, fleet=True)]
        self.assertEqual(self.after(late)["pause.no-fleet-made"], NOT_READ)
        # The name that the run gave its fleet is no matter, and another installation is.
        for other, result in (({"name": "another"}, FAILED), ({"installationId": OTHER}, PASSED)):
            def beside(run):
                run["looks"][1]["fleets"] = [{**look(1, fleet=True)["fleets"][0], "id": "g", **other}]
            with self.subTest(other):
                self.assertEqual(self.after(beside)["pause.no-fleet-made"], result)

    def test_the_slot_is_free_when_nothing_but_the_fleet_and_its_bus_blocks_the_next_start(self):
        def after(*blockers):
            return lambda run: [seen["installations"][0].update(said_of_the_site(1, 0, ["fleet-limit"], blockers)) for seen in run["looks"][13:]]
        for blockers, result in ((("run-limit",), PASSED), ((), PASSED), (("slots-in-use",), FAILED), (("agent-limit",), FAILED),
                                 (("pending-settlement",), FAILED), (("a-word-this-program-does-not-know",), FAILED)):
            with self.subTest(blockers):
                self.assertEqual(self.after(after(*blockers))["remove.slot-free"], result)
        # The last look that has a count decides, and one without says nothing.
        self.assertEqual(self.after(lambda run: run["looks"].append(look(20, place=REPLACED, fleet=True)))["remove.slot-free"], PASSED)
        self.assertEqual(self.after(lambda run: run["looks"][13]["installations"][0].update(TAKEN))["remove.slot-free"], PASSED)
        # Until the site's agent was asked again the hub names a stop that it waits for, also right after the agent is gone.
        self.assertEqual(self.after(lambda run: [seen["installations"][0].update(said_of_the_site(1, 0, ["fleet-limit"], ["pending-settlement"]))
                                                 for seen in run["looks"][13:15]])["remove.slot-free"], PASSED)
        # It counts from 150 seconds after the removal on, which the look of 780 shows. A call that began before that can have its answer from before it.
        for began, result in ((929, NOT_READ), (930, FAILED)):
            def ends(run):
                run["looks"][14:] = []
                run["looks"][13].update(installationsFrom=T0 + began, installationsAt=T0 + 940)
                after("pending-settlement")(run)
            self.assertEqual(self.after(ends)["remove.slot-free"], result)
        # A slot that was never seen taken is not seen freed, and the limit of agents is no slot.
        for place in (REPLACED, said_of_the_site(1, 0, ["fleet-limit"], ["agent-limit"])):
            self.assertEqual(self.after(lambda run: [seen["installations"][0].update(place) for seen in run["looks"][3:13]])["remove.slot-free"],
                             NOT_READ)

    def test_a_watch_that_was_cut_off_does_not_pass(self):
        """The agent is gone in the look of 780 seconds, and one look comes every twenty. From 930 on there is a value of Proxmox, and the place is free
        at once: everything passes but the time. The watch ends by itself with the look of 1100, as the one of 1080 began at 1075."""
        def until(last, **end):
            def change(run):
                run["looks"][13:] = [look(at / 60, place=REMOVED, fleet=True) for at in range(780, last + 1, 20)]
                adds(*([T0 + at, "pod-2", "inventory_reported", 0, 1, None] for at in range(1070, last + 1, 300)))(run)
                run["looks"][-1].update(end)
            return change
        unread, no_count = {"fleets": None, "fleetsUnread": "exit 7"}, [{"installationId": SITE, "name": "site", **REPLACED}]
        for what, change, seconds in (
                ("three minutes after the removal", until(940), 145), ("one look before the end", until(1080), 5), ("its end", until(1100), 0),
                ("its last look did not read the fleets", until(1100, **unread), 5), ("nor the site", until(1100, installations=None), 5),
                ("its last look has no count", until(1100, installations=no_count), 5),
                ("the agent was there again", lambda run: until(1400)(run) or run["looks"].__setitem__(17, look(860 / 60, "stopped", REMOVED)), 0),
                ("the same, and the time after that is too short", lambda run: until(1160)(run) or run["looks"].__setitem__(17, look(860 / 60, "stopped", REMOVED)),
                 25)):
            for seen in ([], trial.ANSWERED):
                with self.subTest(what, seen=bool(seen)):
                    run = right()
                    change(run)
                    run["seen"] += seen
                    got = checked(run)
                    self.assertEqual({name: check["result"] for name, check in got.items() if check["result"] != PASSED},
                                     {"remove.slot-free": NOT_READ} if seconds else {})
                    slot = got["remove.slot-free"]
                    self.assertEqual((slot["why"]["missingSeconds"], f" {seconds} of the 300 seconds " in slot.get("notFilled", ""), "byHand" in slot),
                                     (seconds, bool(seconds), False))
        # What speaks against the slot stays the word, also on a watch that was cut off.
        self.assertEqual(self.after(lambda run: until(960)(run) or run["looks"][-1]["installations"][0].update(TAKEN))["remove.slot-free"], FAILED)

    def test_a_recovery_that_had_nothing_to_act_on_is_no_failed_clean_up(self):
        def job(result, operation=None, deleted=False):
            return [[T0 + 599, "job", "recovery", result, operation, deleted, operation and "pod-1"]]
        for recovery, started, replaced, tied in (
                (job("no line"), 0, NOT_READ, NOT_READ), ([], 0, NOT_READ, NOT_READ), (None, 0, NOT_READ, NOT_READ),
                (job("missed", STOP), 0, NOT_READ, PASSED), (job("missed", STOP, True), 1, PASSED, PASSED),
                # It says that it deleted one, and not which, when or for what.
                (job("hit", None, True), 1, NOT_READ, NOT_READ), (job("hit", None, True), 0, NOT_READ, NOT_READ),
                # It says that it deleted no pod: whatever started, it is not that replacement.
                (job("missed", STOP), 1, NOT_READ, PASSED), (job("hit", STOP, True), 0, NOT_READ, PASSED), (job("no line"), 1, NOT_READ, NOT_READ),
                # It was stopped before its record, or ended with a fault: what it was about to do is in the line before, and not that it did it.
                (right()["read"]["recovery"][:1], 1, NOT_READ, PASSED), (right()["read"]["recovery"][:1], 0, NOT_READ, PASSED),
                ([right()["read"]["recovery"][0], [T0 + 599, "job", "refused", None, None, None, None]], 1, NOT_READ, PASSED),
                # The Job's own pod was started again. The second one waited for nothing, or it acted too: then neither is the one deletion.
                ([*right()["read"]["recovery"], [T0 + 605, "job-2", "recovery", "no line", None, False, None]], 1, PASSED, PASSED),
                ([*right()["read"]["recovery"], [T0 + 605, "job-2", "recovery", "no line", None, False, None]], 0, NOT_READ, PASSED),
                ([*right()["read"]["recovery"], [T0 + 605, "job-2", "deleting", None, STOP, None, "pod-2"]], 1, NOT_READ, NOT_READ)):
            def change(run):
                run["read"].update(recovery=recovery)
                if not started:
                    no_new_pod(run)
            with self.subTest(recovery, started=started):
                got = self.after(change)
                self.assertEqual((got["stop.agent-pod-replaced-once"], got["stop.recovery-of-this-delete"]), (replaced, tied))

    def test_only_another_pod_after_the_deletion_is_a_replacement(self):
        def starts(*pods):
            """These pods of the site's agent write `starting`, beside the lines of the old one: (seconds, pod)."""
            return lambda run: no_new_pod(run) or adds(*([T0 + at, pod, "starting", None, None, None] for at, pod in pods))(run)
        for what, change, result in (
                ("none, and the log is a whole one", no_new_pod, NOT_READ),
                ("none, and the log does not show the old one either", lambda run: run["read"].update(log=[]), NOT_READ),
                ("it was there a minute before the Job's line", starts((538.5, "pod-2"), (600, "pod-2")), NOT_READ),
                ("it was there before that", starts((538, "pod-2"), (600, "pod-2")), FAILED),
                ("two of them, and a line that names no pod", starts((600, "pod-2"), (620, "pod-3"), (630, None)), FAILED),
                ("the one that the Job deleted still writes, 150 seconds after the Job's line", starts((600, "pod-1"), (748.5, "pod-1")), FAILED),
                ("a little earlier", starts((600, "pod-1"), (748, "pod-1")), NOT_READ),
                ("it still writes then, beside the new one", starts((600, "pod-2"), (748.5, "pod-1")), FAILED),
                ("the Job does not say that it deleted it", lambda run: starts((748.5, "pod-1"))(run) or run["read"]["recovery"].pop(), NOT_READ),
                ("neither the Job nor the line names a pod", lambda run: starts((748.5, None))(run) or [
                    said.__setitem__(6, None) for said in run["read"]["recovery"]], NOT_READ),
                ("another pod that was there before the deletion", starts((598, "pod-2")), NOT_READ),
                ("the old container starts again before it", starts((560, "pod-1"), (600, "pod-2")), PASSED),
                ("a line that names no pod", starts((600, None)), NOT_READ), ("one more beside it", starts((600, "pod-2"), (620, None)), NOT_READ),
                ("two of them", starts((600, "pod-2"), (620, "pod-3")), FAILED),
                # Pods are counted, and not the starts of their containers.
                ("the new one starts twice", starts((600, "pod-2"), (620, "pod-2")), PASSED),
                ("it was there before the deletion, and starts again after it", starts((598, "pod-2"), (620, "pod-2")), NOT_READ),
                ("two of them, and one starts twice", starts((600, "pod-2"), (610, "pod-2"), (620, "pod-3")), FAILED)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["stop.agent-pod-replaced-once"], result)

    def test_the_operation_of_the_job_is_the_one_that_the_hub_queued_for_the_stop(self):
        """Two whole ids side by side. Nothing that the agent logged, and no time, stands in for one that is missing."""
        check = checked(right())["stop.recovery-of-this-delete"]
        self.assertEqual(check, {"result": PASSED, "source": "a person", "why": {
            "recovery": "hit", "deleted": True, "operation": STOP, "pod": "pod-1", "at": T0 + 598.5, "ofTheStop": STOP}})

        def of_the_job(run, operation):
            for line in run["read"]["recovery"]:
                line[4] = operation

        def neither(run):
            of_the_job(run, None)
            run["operation"] = None
            self.assertEqual({line[4] for line in run["read"]["recovery"]} | {run["operation"]}, {None})
        for what, change, tied in (
                ("the Job acted on another one", lambda run: of_the_job(run, OTHER), FAILED),
                ("the Job names none", lambda run: of_the_job(run, None), NOT_READ), ("nobody names one", neither, NOT_READ),
                ("the agent's log was not read", lambda run: run["read"].update(log=None), PASSED)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["stop.recovery-of-this-delete"], tied)

    def test_the_end_of_the_pod_that_the_job_deleted_is_no_alarm_and_every_other_one_is(self):
        """From the lines as they are written to the verdict. Relay v0.31.5 ends at a signal with `admission_halted` and the code `stopped`."""
        def halted(pod, code, at=599):
            return {"stream": {"pod": pod}, "values": [[str(int((T0 + at) * 1e9)), json.dumps({"event": "admission_halted", "code": code})]]}

        def began(pod, at):
            return {"stream": {"pod": pod}, "values": [[str(int((T0 + at) * 1e9)), json.dumps({"event": "starting"})]]}
        the_end, job = halted("pod-1", "stopped"), right()["read"]["recovery"]
        fault, missed = [[T0 + 599, "job", "refused", None, None, None, None]], [[T0 + 601, "job", "recovery", "missed", STOP, False, "pod-1"]]
        for what, streams, said, result in (
                # Without the Job's word on a pod, such an end can be the right one. Every other alarm is one without it.
                ("the Job's log was not read", [the_end], None, NOT_READ), ("nothing is in it", [the_end], [], NOT_READ),
                ("the Job ended before it named one", [the_end], fault, NOT_READ),
                ("two pods of the Job acted", [the_end], [*job, [T0 + 605, "job-2", "deleting", None, STOP, None, "pod-2"]], NOT_READ),
                ("not read, and another alarm beside it", [the_end, halted("pod-2", "leadership_lost", 800)], None, FAILED),
                ("not read, and another code", [halted("pod-1", "leadership_lost")], None, FAILED), ("not read, and no such line", [], None, PASSED),
                # The Job writes that it is about to delete the pod, and then it may be refused. Only the word that it did explains the end.
                ("the end of that pod", [the_end], job, PASSED), ("and the Job did not get to its last line", [the_end], job[:1], NOT_READ),
                ("the deletion was refused", [the_end], [job[0], [T0 + 598.7, "job", "refused", None, None, None, None]], NOT_READ),
                ("two pods ended, and the Job deleted none", [the_end, halted("pod-2", "stopped", 800)], missed, FAILED),
                ("two pods ended, and the Job's log was not read", [the_end, halted("pod-2", "stopped", 800)], None, FAILED),
                ("no such line", [], job, PASSED), ("another code", [halted("pod-1", "leadership_lost")], job, FAILED),
                ("another pod", [halted("pod-2", "stopped", 800)], job, FAILED), ("both", [the_end, halted("pod-2", "stopped", 800)], job, FAILED),
                ("that pod ended once before", [halted("pod-1", "stopped", 300), the_end], job, FAILED),
                # The Job names the pod at 598.5. What ended it before that was not the Job.
                ("it ended before that, and started again", [halted("pod-1", "stopped", 300), began("pod-1", 310)], job, FAILED),
                ("the same, and the Job's log was not read", [halted("pod-1", "stopped", 300), began("pod-1", 310)], None, FAILED),
                ("it ended before that, and nothing says what came then", [halted("pod-1", "stopped", 300)], job, NOT_READ),
                ("a little before that", [halted("pod-1", "stopped", 598)], job, NOT_READ),
                ("at that moment", [halted("pod-1", "stopped", 598.5)], job, PASSED),
                ("another pod starts after it, as it has to", [the_end, began("pod-2", 620)], job, PASSED),
                ("that pod itself began before it", [began("pod-1", 5), the_end], job, PASSED),
                ("the line names no pod", [halted(None, "stopped")], job, NOT_READ),
                # A run in which the Job came too late, or saw no line, can be right (relay-agent-runtime.md, "Run 2").
                ("the Job deleted none", [the_end], missed, NOT_READ),
                ("and another alarm beside it", [the_end, halted("pod-2", "leadership_lost", 800)], missed, FAILED),
                ("the Job was about to, and then the pod had gone without it", [the_end], [job[0], *missed], NOT_READ),
                ("the Job names none", [the_end], [[T0 + 601, "job", "recovery", "no line", None, False, None]], NOT_READ),
                ("the Job deleted none, and no such line", [], missed, PASSED)):
            def change(run):
                without(run, "admission_halted")
                adds(*trial.log_lines(streams, "instances", "volumes", "code"))(run)
                run["read"]["recovery"] = said
            with self.subTest(what):
                self.assertEqual(self.after(change)["whole-run.agents-log-has-no-alarm"], result)
        run = right()
        run["read"]["recovery"] = None
        check = checked(run)["whole-run.agents-log-has-no-alarm"]
        self.assertEqual((check["why"]["ended"], check["byHand"]), (["pod-1"], trial.by_hand("agents-log-has-no-alarm", None)))

    def test_a_hundred_nanoseconds_are_an_order(self):
        """Loki's times are whole nanoseconds, and a float of today has steps of 238. The Job names the pod 100 after the whole second."""
        second = (T0 + 599) * 10**9
        for nanoseconds, result in ((0, NOT_READ), (99, NOT_READ), (100, PASSED), (101, PASSED)):
            def change(run):
                without(run, "admission_halted")
                adds(*trial.log_lines([{"stream": {"pod": "pod-1"}, "values": [
                    [str(second + nanoseconds), '{"event": "admission_halted", "code": "stopped"}']]}], "instances", "volumes", "code"))(run)
                run["read"]["recovery"] = trial.log_lines([{"stream": {"pod": "job"}, "values": [
                    [str(second + 100), json.dumps({"event": "deleting", "operation": STOP, "pod": "pod-1"})],
                    [str(second + 2 * 10**9), json.dumps({"event": "recovery", "result": "hit", "operation": STOP, "deleted": True, "pod": "pod-1"})]]}],
                    "result", "operation", "deleted", "pod")
            with self.subTest(nanoseconds):
                self.assertEqual(self.after(change)["whole-run.agents-log-has-no-alarm"], result)

    def test_the_vm_has_the_image_that_was_built_and_approved(self):
        """Three whole values, of the one VM of the run, and a look while its agent ran."""
        check = checked(right())["image.vm-has-the-approved-image"]
        self.assertEqual((check["result"], {name: check["why"][name] for name in ("vm", "vmImage", "built", "approved", "main", "at")}), (
            PASSED, {"vm": 9100, "vmImage": BUILT, "built": BUILT, "approved": BUILT, "main": MAIN, "at": "2027-01-15T08:07:00+00:00"}))
        near = BUILT[:-1] + "f"  # one that differs in its last digit
        for what, change, result in (
                *((f"{name} is another one", {name: near}, FAILED) for name in ("vmImage", "built", "approved")),
                ("one was not read", {"approved": None}, NOT_READ), ("one was not read, and the others differ", {"approved": None, "built": near}, FAILED),
                ("another VM", {"vm": 9101}, NOT_READ), ("another site", {"site": OTHER}, NOT_READ),
                ("before the agent was there", {"at": T0 + 115}, NOT_READ), ("the first second", {"at": T0 + 116}, PASSED),
                ("the last look at the running agent", {"at": T0 + 535}, PASSED), ("after it began", {"at": T0 + 536}, NOT_READ)):
            with self.subTest(what):
                run = right()
                run["image"].update(change)
                check = checked(run)["image.vm-has-the-approved-image"]
                self.assertEqual((check["result"], check["why"].get("says")), (result, trial.VOID if result == FAILED else None))

        def two(run):
            run["read"]["vms"].append(["qemu/9102", [T0 + 400.0]])
        self.assertEqual(self.after(two)["image.vm-has-the-approved-image"], NOT_READ)

    def test_the_approval_names_the_site_and_no_limit(self):
        """The agent was first seen at 180 seconds, and not yet by the look that began at 115. A minute is for the clock of the person."""
        check = checked(right())["create.approval-names-site-no-limit"]
        self.assertEqual(check, {"result": PASSED, "source": "a person", "why": {
            "approvedBy": "Person One", "approvedAt": "2027-01-15T08:02:30+00:00", "installation": "site", "tokenLimit": NO_LIMIT}})
        for what, said, at, result in (
                ("another site", {"installation": "site-2"}, 150, FAILED), ("a limit", {"tokenLimit": "1000 tokens"}, 150, FAILED),
                ("the limit is named in a later sentence", {"tokenLimit": "1000 tokens. No token limit before."}, 150, FAILED),
                # The page has the name, what is free and the time of that in one line (relay v0.31.5, FleetApproval.tsx). Only the name is the site.
                ("the whole line of the page", {"installation": "site · 1 free at 10:02:00"}, 150, FAILED),
                ("the name in it", {"installation": "site · 1 free at 10:02:00".split(" · ")[0]}, 150, PASSED),
                ("the first second", {}, 55, PASSED), ("before it", {}, 54, NOT_READ), ("the last second", {}, 240, PASSED), ("after it", {}, 241, NOT_READ)):
            with self.subTest(what):
                run = right()
                run["approval"] = ({**run["approval"][0], **said}, T0 + at)
                self.assertEqual(judged(run)["create.approval-names-site-no-limit"], result)
        self.assertEqual(self.after(lambda run: run.update(looks=[look(n) for n in range(9)]))["create.approval-names-site-no-limit"], NOT_READ)

    def test_a_person_sees_the_disk_and_a_report_from_that_time_can_only_speak_against_it(self):
        def report(at, volumes, instances=0):
            return adds([T0 + at, "pod-2", "inventory_reported", instances, volumes, None])
        for what, change, result in (
                ("no report at all", lambda run: without(run, "inventory_reported"), PASSED),
                ("no disk of the site, after a report that has one", report(725, 0), FAILED), ("the VM is still there", report(725, 1, 1), FAILED),
                ("no disk before Stopped", report(659, 0), PASSED), ("no disk when the first look says it", report(660, 0), NOT_READ),
                # The report has another clock than the look. In the minute after it, it can be from before the stop.
                ("no disk in the minute after it", report(719, 0), NOT_READ), ("the VM in that minute", report(719, 1, 1), NOT_READ),
                ("no disk after that minute", report(720, 0), FAILED), ("the VM after it", report(720, 1, 1), FAILED),
                ("one in that minute and one after it", lambda run: report(700, 0)(run) or report(725, 0)(run), FAILED),
                # Relay deletes no disk, also not when the agent is removed.
                ("no disk after the removal", report(800, 0), FAILED),
                ("it was never seen stopped", lambda run: [sees(m, "stopping")(run) for m in (11, 12)], NOT_READ),
                ("the same, and no disk after the removal", lambda run: [sees(m, "stopping")(run) for m in (11, 12)] and report(840, 0)(run), FAILED),
                ("the same, and no disk before it", lambda run: [sees(m, "stopping")(run) for m in (11, 12)] and report(839, 0)(run), NOT_READ)):
            with self.subTest(what):
                self.assertEqual(self.after(change)["stop.disk-on-its-holder"], result)
        # The person's word was given there, and it is no answer to such a report. The record says so, and does not ask for the same word again.
        run = right()
        report(690, 1, 1)(run)
        check = checked(run)["stop.disk-on-its-holder"]
        self.assertEqual((check["result"], check["why"], "byHand" in check, "source" in check), (NOT_READ, {"instances": 1, "volumes": 1}, False, False))
        self.assertIn(" 30 seconds after the first look that has the agent stopped. ", check["notFilled"])
        self.assertEqual(checked(right())["stop.disk-on-its-holder"], {"result": PASSED, "source": "a person"})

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

    def test_a_look_keeps_when_each_call_began_and_when_it_ended(self):
        times = iter([10.0, 17.0, 17.5, 25.0])
        self.assertEqual(trial.reading(SITE, lambda *op: ({"fleets": [], "installations": []}, None, False), lambda: next(times)), (
            {"fleetsFrom": 10.0, "fleetsAt": 17.0, "fleets": [], "installationsFrom": 17.5, "installationsAt": 25.0, "installations": []}, False))

    def test_the_log_keeps_named_fields_of_the_agents_lines(self):
        streams = [{"stream": {"pod": "p"}, "values": [["2000000000", '{"event":"inventory_reported","instances":0,"volumes":1,"x":"SECRETIVE"}'],
                                                       ["1000000000", "no json"], ["1500000000", '{"event":"starting"}']]}]
        self.assertEqual(trial.log_lines(streams, "instances", "volumes"),
                         [[1.5, "p", "starting", None, None], [2.0, "p", "inventory_reported", 0, 1]])

    def test_an_answer_with_as_many_lines_as_it_can_hold_is_read_and_named(self):
        half = {"stream": {"pod": "p"}, "values": [["1", "x"], ["1000000000", '{"event":"starting"}']] * (trial.LOG_LIMIT // 4)}
        for streams, lines, cut in (([half, {**half, "values": half["values"][1:]}], trial.LOG_LIMIT // 2, False),
                                    ([{**half, "values": half["values"] * 2}], trial.LOG_LIMIT // 2, True),
                                    ([half, half], trial.LOG_LIMIT // 2, True)):  # the limit is of the answer, not of a stream
            got = trial.sources(0, 9, "local", lambda base, *_, **__: streams if base == trial.where()[1] else [])
            self.assertEqual((len(got["log"]), len(got["recovery"]), got["log"][0][:3]), (lines, lines, [1, "p", "starting"]))
            self.assertEqual(got["unread"], dict.fromkeys(("log", "recovery"), trial.CUT) if cut else {})

    def test_a_source_that_does_not_answer_is_named_and_the_others_are_read(self):
        def get(base, path, **query):
            if base == trial.where()[1]:
                raise OSError("down")
            # All that was read from 0 to 9, each sample with its own time. Such a selector leaves out its first moment.
            self.assertEqual((path, query["time"], query["query"].partition("}")[2]), ("/api/v1/query", 9, "[10s]"))
            if "pve_guest_info" in query["query"]:
                return [{"metric": {"id": VM}, "values": [[1, "1"]]}]
            self.assertIn('route="local \\"x\\""', query["query"])
            return [{"metric": {}, "values": [[1, "4"]]}]
        got = trial.sources(0, 9, 'local "x"', get)
        self.assertEqual(got, {"unread": {"log": "OSError", "recovery": "OSError"}, "log": None, "recovery": None, "vms": [[VM, [1.0]]],
                               "requests": [[[1.0, 4.0]]]})

    def test_an_answer_that_is_refused_is_not_read(self):
        """Prometheus shortens nothing. A question with too many samples ends with HTTP 422."""
        def too_many(*_, **__):
            raise urllib.error.HTTPError("x", 422, "x", {}, None)

        def no_success(*_, **__):
            return contextlib.nullcontext(io.BytesIO(b'{"status": "error", "data": {"result": []}}'))
        for answer, name in ((too_many, "HTTPError"), (no_success, "ValueError")):
            with self.subTest(name), mock.patch.object(trial.urllib.request, "urlopen", answer):
                got = trial.sources(0, 9, "local")
                self.assertEqual((got["vms"], got["requests"], got["unread"]["vms"], got["unread"]["requests"]), (None, None, name, name))

    def test_each_log_is_asked_for_by_its_own_name_and_keeps_its_own_fields(self):
        logs = {'{namespace="relay-vm-agent",app="relay-vm-agent"}': {
                    "event": "admission_halted", "code": "stopped", "instances": 1, "volumes": 2, "x": "SECRETIVE"},
                '{namespace="relay-vm-agent",app="relay-vm-agent-recovery"}': {
                    "event": "recovery", "result": "hit", "operation": STOP, "deleted": True, "pod": "pod-1", "uid": "SECRETIVE"}}

        def get(base, path, **query):
            if base != trial.where()[1]:
                return []
            self.assertEqual((path, query["start"], query["end"]), ("/loki/api/v1/query_range", 5 * 10**9, 9 * 10**9))
            return [{"stream": {"pod": "p"}, "values": [["6000000000", json.dumps(logs[query["query"]])]]}]
        got = trial.sources(5, 9, "local", get)
        self.assertEqual(got, {"unread": {}, "vms": [], "requests": [], "log": [[6.0, "p", "admission_halted", 1, 2, "stopped"]],
                               "recovery": [[6.0, "p", "recovery", "hit", STOP, True, "pod-1"]]})

    def test_the_two_images_that_it_reads_itself(self):
        """The build's record as the cluster has it, and the approved input as main has it now: fetched, and by the commit that came."""
        record, place = json.dumps({"data": {"image_digest": BUILT}}), f"{MAIN}:kubernetes/components/relay-vm-site-approvals/approved-input.json"

        def approved(digest):
            return json.dumps({"ailab-vm-1": {"values": {"guestImage": {"ref": "x", "digest": digest}}}})
        answers = {trial.BUILT: record, ("git", "fetch", "--quiet", "origin", "main"): "", ("git", "rev-parse", "FETCH_HEAD"): MAIN + "\n",
                   ("git", "show", place): approved("a" * 64)}
        for what, change, wanted in (
                ("both", {}, (BUILT, "a" * 64, MAIN)), ("no cluster", {trial.BUILT: None}, (None, "a" * 64, MAIN)),
                ("no forge: what this clone had before is not main", {("git", "fetch", "--quiet", "origin", "main"): None}, (BUILT, None, None)),
                ("the file is not there", {("git", "show", place): None}, (BUILT, None, MAIN)),
                ("nothing was approved yet", {("git", "show", place): "{}"}, (BUILT, None, MAIN)),
                ("no whole digest", {trial.BUILT: json.dumps({"data": {"image_digest": BUILT[:63]}}), ("git", "show", place): approved("sha256:" + "a" * 64)},
                 (None, None, MAIN)),
                ("another form", {trial.BUILT: "[1]", ("git", "show", place): "no json"}, (None, None, MAIN)),
                ("an empty record", {trial.BUILT: json.dumps({"kind": "ConfigMap"})}, (None, "a" * 64, MAIN))):
            with self.subTest(what):
                got = trial.images("ailab-vm-1", lambda *command: {**answers, **change}[command])
                self.assertEqual((got["built"], got["approved"], got["main"]), wanted)
        self.assertEqual(trial.images("another-site", lambda *command: answers[command])["approved"], None)
        self.assertTrue((ROOT / "scripts/relay-operator.py").read_text(encoding="utf-8").count('"--context", "admin@ai"'))  # no new right

    def test_a_command_that_fails_says_nothing(self):
        for done, wanted in ((mock.Mock(returncode=0, stdout=b"said\n"), "said\n"), (mock.Mock(returncode=1, stdout=b"half"), None)):
            with mock.patch.object(trial.subprocess, "run", return_value=done):
                self.assertEqual(trial.said_by("x"), wanted)
        for fault in (FileNotFoundError(), subprocess.TimeoutExpired("x", 60)):
            with mock.patch.object(trial.subprocess, "run", side_effect=fault):
                self.assertEqual(trial.said_by("x"), None)

    def test_three_values_are_one_only_as_a_whole(self):
        near = BUILT[:-1] + "f"
        for digests, same in (((BUILT, BUILT, BUILT), True), ((BUILT, BUILT, near), False), ((near, BUILT, BUILT), False), ((BUILT, near, None), False),
                              ((BUILT, BUILT, None), None), ((None, None), None), ((BUILT, BUILT), True)):
            self.assertIs(trial.compared(*digests), same, digests)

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

    def watch(self, looks, stop=False, minutes=60, during=lambda: None, ahead=0.0):
        clock, looks = [T0 - 5.0], iter(looks)

        def one(site):
            self.assertEqual(site, SITE)
            during()
            seen = next(looks)
            clock[0] = max(clock[0], seen["installationsAt"])
            return seen, stop
        a = argparse.Namespace(site=SITE, fleet="trial", out=str(self.dir / "w"), minutes=minutes, every=10, ready_seconds=470)
        return trial.watch(a, one, lambda s: clock.__setitem__(0, clock[0] + s), lambda: clock[0], lambda *_, **__: [T0, str(clock[0] - ahead)])

    def begins(self, ahead, between=0.2, answer=lambda: [T0, str(T0)]):
        """A watch without a look. The clock of this machine is so many seconds ahead of the one of Prometheus in the middle of the question, and moves
        by `between` during it. -> the first line of its file, which is then the only one."""
        out, clock = self.dir / "begins", [T0 + ahead - between / 2]
        out.unlink(missing_ok=True)

        def ask(base, path, **query):
            self.assertRegex(base, r"^http://[\d.]+:30090$")
            self.assertEqual((path, query), ("/api/v1/query", {"query": "time()"}))
            clock[0] += between
            return answer()
        a = argparse.Namespace(site=SITE, fleet="trial", out=str(out), minutes=0, every=10, ready_seconds=470)
        self.assertEqual(trial.watch(a, None, None, lambda: clock[0], ask), 1)
        (head,) = out.read_text().splitlines()
        return json.loads(head)

    def test_the_watch_begins_only_with_a_clock_that_is_near_the_one_of_prometheus(self):
        """Half of CLOCKS is the limit, in both directions, with what is unsure because the question took its time. This clock can be set back while
        Prometheus answers: then it ends before it began, and that is no gain."""
        for ahead, between, begins in (
                (0, .2, True), (3, .2, True), (29.8, .2, True), (-29.8, .2, True), (30.1, .2, False), (-30.1, .2, False), (3600, .2, False), (-3600, .2, False),
                # It was set back during the question. And the question took long: what Prometheus said is of any moment of it.
                (0, -.9, True), (29.5, -.9, True), (-29.5, -.9, True), (29.8, -.9, False), (-29.8, -.9, False), (0, 59, True), (0, 61, False)):
            said = f"The clock of this machine is {abs(ahead):.1f} seconds {'behind' if ahead < 0 else 'ahead of'} the one of Prometheus"
            with self.subTest(ahead, between=between):
                self.out.seek(0)
                self.out.truncate()
                if begins:
                    self.assertEqual(self.begins(ahead, between)["clockAhead"], ahead)
                    self.assertEqual(self.out.getvalue(), f"         {said}. That is near enough.\n")
                    continue
                with self.assertRaises(ValueError) as refused:
                    self.begins(ahead, between)
                self.assertEqual(str(refused.exception), f"do not begin: t{said[1:]}, give or take {abs(between) / 2:.1f}, and 30 are the limit. "
                                                         "Set it through its own time service, and give the same command again")
                self.assertEqual((self.out.getvalue(), (self.dir / "begins").exists()), ("", False))

    def test_a_clock_that_was_not_compared_is_no_beginning(self):
        """Nothing is left that would be in the way of the same command."""
        for answer, said in ((urllib.error.URLError("x"), "URLError"), (TimeoutError(), "TimeoutError"), (ValueError("no success"), "ValueError"),
                             (KeyError("data"), "KeyError"), ([], "IndexError"), (None, "TypeError"), ([T0], "IndexError"), ([T0, "x"], "ValueError"),
                             ([T0, "NaN"], None)):
            with self.subTest(answer):
                with self.assertRaises(ValueError) as refused:
                    self.begins(0, answer=mock.Mock(side_effect=[answer]))  # a fault is raised, and everything else returned
                self.assertRegex(str(refused.exception), rf"^do not begin: the time of Prometheus was not read \({said}\)\. Give the same command again$"
                                 if said else "^do not begin: ")
                self.assertFalse((self.dir / "begins").exists())
        # From the command line, with the answer as Prometheus gives it: a time and a text.
        argv = ["watch", "--site", SITE, "--fleet", "trial", "--minutes", "0", "--out", str(self.dir / "begins")]
        for late, code in ((0, 1), (3600, 2)):
            answer = json.dumps({"status": "success", "data": {"resultType": "scalar", "result": [T0, str(time.time() - late)]}}).encode()
            with mock.patch.object(trial.urllib.request, "urlopen", side_effect=lambda *_, **__: contextlib.nullcontext(io.BytesIO(answer))) as asked:
                self.assertEqual(trial.main(argv), code)
            self.assertRegex(asked.call_args.args[0], r"^http://[\d.]+:30090/api/v1/query\?query=time%28%29$")
            self.assertEqual((self.dir / "begins").exists(), code == 1)
            (self.dir / "begins").unlink(missing_ok=True)
        self.assertRegex(self.err.getvalue(), r"^relay_agent_trial_check: ValueError: do not begin: the clock of this machine is 3600\.\d seconds ahead of ")

    def test_the_record_says_how_far_the_clock_of_the_watch_was(self):
        for ahead, said in ((12.25, "12.2 seconds ahead of"), (-7.0, "7.0 seconds behind")):
            with self.subTest(ahead):
                self.assertEqual(self.watch(right()["looks"], ahead=ahead), 0)
                with mock.patch.object(trial.record, "__defaults__", (lambda *_: right()["read"],)):
                    trial.main(["record", "--in", str(self.dir / "w"), "--out", str(self.dir / "r"), "--route", "local"])
                self.assertEqual(json.loads((self.dir / "r").read_text())["clockAhead"], round(ahead, 1))
                self.assertIn(f"\nclock: when the watch began, the one of its machine was {said} the one of Prometheus\nverdict: ", self.out.getvalue())
                (self.dir / "w").unlink()
                (self.dir / "r").unlink()

    def test_the_watch_says_once_what_the_person_does_next(self):
        """To pause the site after it was seen offered, to compare the image before each agent's first task, and to look at the disk of each
        agent that is stopped, before "Remove"."""
        looks = [look(0, place=PAUSED), look(1), look(2, place=PAUSED), look(3), look(4, "ready"), look(5, "stopping"), look(6, "stopped"),
                 look(7, "stopped"), look(8, "stopped", id="b"), look(9, "stopped", generation=2), look(9.5, "stopped", generation=2)]
        self.assertEqual(self.watch(looks, minutes=10), 1)
        said = self.out.getvalue().splitlines()
        told = [(len([one for one in said[:n] if not one.startswith(" ")]) - 1, line.strip()) for n, line in enumerate(said) if line.startswith(" ")]

        def disk(agent, generation):
            return trial.by_hand("disk-on-its-holder", ("f", agent, generation))

        def task(agent, generation):
            return "No task yet, before the operator's yes. " + trial.by_hand("vm-has-the-approved-image", ("f", agent, generation))
        self.assertEqual(told, [(-1, "The clock of this machine is 0.0 seconds ahead of the one of Prometheus. That is near enough."),
                                (1, "The site was seen offered: pause it now, and end the pause only after the second line with "
                                    "`cluster-not-ready`."),
                                (4, task("a", 1)), (6, disk("a", 1)), (8, task("b", 1)), (8, disk("b", 1)), (9, task("a", 2)), (9, disk("a", 2))])
        self.assertIn("has `b` as `assetId`", disk("b", 1))

    def test_the_watch_follows_the_fleet_when_it_gets_another_name(self):
        looks = [look(0), look(1, "ready"), look(2, "stopped"), look(3, "stopped"), look(4, fleet=True), look(10, fleet=True)]
        for seen in looks[2:]:
            seen["fleets"][0]["name"] = "renamed"
        looks[3]["fleets"].insert(0, {**looks[1]["fleets"][0], "id": "g"})  # the old name is of another fleet now
        self.assertEqual(self.watch(looks), 0)
        self.assertEqual([line.split()[1:3] for line in self.out.getvalue().splitlines() if not line.startswith(" ")], [
            ["agent:", state] for state in ("none", "['ready']", "['stopped']", "['stopped']", "none", "none")])

    def test_the_watch_looks_on_until_the_place_is_free(self):
        """After the agent is gone it looks on for five minutes at least. It begins no look later than an hour after its start, whenever the agent
        came. The answer of a look that began before that counts."""
        waits = said_of_the_site(1, 0, ["fleet-limit"], ["pending-settlement"])
        for what, gone, free, held, code, last in (
                ("free at once", 30, 30, waits, 0, 36), ("free late", 30, 44, waits, 0, 44), ("free in the last look", 30, 60, waits, 0, 60),
                ("never free", 30, 99, waits, 1, 60), ("paused, so no word of the place", 30, 99, PAUSED, 1, 60), ("never gone", 70, 99, waits, 1, 60)):
            looks = [*(look(n) for n in range(12)), *(look(n, "ready") for n in range(12, gone)),
                     *(look(n, place=REMOVED if n >= free else held, fleet=True) for n in range(gone, 70))]
            with self.subTest(what):
                self.assertEqual(self.watch(looks), code)
                written = (self.dir / "w").read_text().splitlines()
                (self.dir / "w").unlink()
                self.assertEqual(json.loads(written[-1])["fleetsAt"], T0 + last * 60)

    def test_the_time_after_the_removal_begins_anew_when_the_agent_is_there_again(self):
        """Gone in the look of minute 21, there in the one of 24, and gone for good in the one of 26: the watch ends with the one of 32, the first
        that began five minutes after that. The one of 25 did not read the fleets, so it says nothing of the agent. The record counts from the same
        look."""
        looks = [look(0), *(look(n, "ready") for n in range(1, 20)), look(20, "stopped"), *(look(n, place=REMOVED, fleet=True) for n in (21, 22, 23)),
                 look(24, "stopped", REMOVED), {**look(25, place=REMOVED), "fleets": None, "fleetsUnread": "exit 7"},
                 *(look(n, place=REMOVED, fleet=True) for n in range(26, 40))]
        self.assertEqual(self.watch(looks), 0)
        head, seen = trial.watched(self.dir / "w")
        self.assertEqual(seen[-1]["fleetsAt"], T0 + 32 * 60)
        run = trial.Run({**head, "until": seen[-1]["installationsAt"]}, seen, right()["read"], None, [], trial.agent_band())
        self.assertEqual((run.gone, run.missing), (T0 + 26 * 60, 0))

    def test_the_record_of_a_watch_that_was_cut_off_names_what_is_missing(self):
        """Everything else is right, and a person answers whatever can be answered. A signal ends the watch 125 seconds too early."""
        run, seen = right(), iter(range(99))
        self.assertEqual(self.watch(run["looks"], during=lambda: signal.raise_signal(signal.SIGINT) if next(seen) == 15 else None), 1)
        argv = ["record", "--in", str(self.dir / "w"), "--out", str(self.dir / "r"), "--route", "local", *self.person(run),
                *(part for name in trial.ANSWERED for part in ("--seen", name))]
        with mock.patch.object(trial.record, "__defaults__", (lambda *_: run["read"],)):
            self.assertEqual(trial.main(argv), 1)
        got = json.loads((self.dir / "r").read_text())
        self.assertEqual(({name for row in got["rows"] for name, check in row["checks"].items() if check["result"] != PASSED}, got["verdict"]),
                         ({"slot-free"}, NOT_READ))
        self.assertIn("\n         slot-free: the watch did not reach its end, and no answer of a person replaces that. 125 of the 300 seconds after the "
                      "removal are missing, ", self.out.getvalue())
        self.assertIn("\nverdict: not read\n", self.out.getvalue())

    def test_the_limit_of_ready_is_given_before_the_run_begins(self):
        argv = ["watch", "--site", SITE, "--fleet", "trial", "--out", "x"]
        with mock.patch.object(trial, "watch", side_effect=lambda a: a.ready_seconds):
            self.assertEqual([trial.main(argv), trial.main([*argv, "--ready-seconds", "600"])], [480, 600])
        with self.assertRaises(SystemExit):
            trial.main(["record", "--in", "x", "--out", "y", "--route", "local", "--ready-seconds", "600"])

    def test_the_record_takes_a_persons_answer_by_these_names_and_no_other(self):
        argv = ["record", "--in", "x", "--out", "y", "--route", "local"]
        names = [*trial.SEEN, *trial.ANSWERED]
        with mock.patch.object(trial, "record", side_effect=lambda a: a.seen):
            self.assertEqual(trial.main([*argv, *(part for name in names for part in ("--seen", name))]), names)
            for name in ("one-delete-sent", "offered-before", "x"):
                with self.subTest(name), self.assertRaises(SystemExit):
                    trial.main([*argv, "--seen", name])

    def test_the_watch_ends_some_minutes_after_the_agent_is_gone_and_its_file_is_judged(self):
        run = right()
        self.assertEqual(self.watch([*run["looks"], *(None for _ in range(3))]), 0)
        said = [line.split(" ", 1)[1] for line in self.out.getvalue().splitlines() if not line.startswith(" ")]
        self.assertEqual([said[i] for i in (0, 1, 2, 6, 10, 13)], [
            "agent: none offered", "agent: none not offered: cluster-not-ready", "agent: none offered",
            "agent: ['ready'] not offered: fleet-limit, agent-limit, pending-settlement, slots-in-use",
            "agent: ['stopping'] not offered: independent-admission-unavailable",
            "agent: none not offered: fleet-limit, general-bus-required"])
        argv = ["record", "--in", str(self.dir / "w"), "--out", str(self.dir / "r"), "--route", "local"]
        seen = self.person(run)
        with mock.patch.object(trial.record, "__defaults__", (lambda *_: run["read"],)):
            self.assertEqual(trial.main(argv + seen), 0)
            got = json.loads((self.dir / "r").read_text())
            self.assertEqual((got["verdict"], [row["row"] for row in got["rows"]]), (PASSED, [name for name, _ in trial.ROWS]))
            self.assertEqual((got["readySeconds"], got["onlyInCi"]), (470, [*trial.ONLY_IN_CI]))  # the limit is the one of the watch
            self.assertEqual(trial.main(argv + seen), 2)  # a record is never written over
            argv[4] = str(self.dir / "r2")
            self.assertNotIn("disk-on-its-holder:", self.out.getvalue())
            self.assertEqual(trial.main(argv), 1)
        self.assertEqual(json.loads((self.dir / "r2").read_text())["verdict"], NOT_READ)
        self.assertIn(f"         disk-on-its-holder: {trial.by_hand('disk-on-its-holder', ('f', 'a', 1))}\n", self.out.getvalue())
        # Who approved stands in the record, and in nothing that is printed.
        self.assertIn("Person One", (self.dir / "r").read_text())
        self.assertNotIn("Person One", self.out.getvalue() + self.err.getvalue())

    def test_the_record_keeps_every_answer_and_names_the_ones_that_filled(self):
        """A VM in the pause and a report without a disk speak against two of them, and nobody read the Router's counter."""
        run = right()
        run["read"].update(vms=[*run["read"]["vms"], ["qemu/9102", [T0 + 50.0]]], requests=None)
        adds([T0 + 730, "pod-2", "inventory_reported", 0, 0, None])(run)
        given = ("no-vm-made", "local-model-answered", "disk-on-its-holder", "local-model-answered", "no-vm-left", "answer-holds-the-change")
        for seen, answers, asked in (((), {"given": [], "filled": []}, NOT_READ), (given, {
                "given": ["answer-holds-the-change", "disk-on-its-holder", "local-model-answered", "no-vm-left", "no-vm-made"],
                "filled": ["answer-holds-the-change", "local-model-answered"]}, PASSED)):  # the sources answered `no-vm-left` themselves
            self.record({**self.HEAD, "from": T0 - 60}, *run["looks"], tasks=[part for name in seen for part in ("--seen", name)], read=lambda *_: run["read"])
            got = json.loads((self.dir / "r").read_text())
            checks = {name: check["result"] for row in got["rows"] for name, check in row["checks"].items()}
            self.assertEqual((got["answers"], [checks[name] for name in ("no-vm-made", "disk-on-its-holder", "local-model-answered", "no-vm-left")]),
                             (answers, [FAILED, FAILED, asked, PASSED]))

    def test_the_record_has_the_times_of_the_log_as_they_are(self):
        """A pod that was there one nanosecond more than a minute before the Job's line fails the run, and the record shows why."""
        run = right()
        job = (T0 + 598) * 10**9
        run["read"]["recovery"][0][0] = fractions.Fraction(job, 10**9)
        adds([fractions.Fraction(job - 60 * 10**9 - 1, 10**9), "pod-2", "starting", None, None, None])(run)
        self.record(self.HEAD, *run["looks"], read=lambda *_: run["read"])
        (why,) = [check["why"] for row in json.loads((self.dir / "r").read_text())["rows"] for name, check in row["checks"].items()
                  if name == "agent-pod-replaced-once" and check["result"] == FAILED]
        self.assertEqual((why["at"], why["others"]), (str(job), {"pod-2": str(job - 60 * 10**9 - 1)}))

    def test_a_vm_that_was_stopped_from_outside_gives_a_record(self):
        """The site was paused during the start, and the VM was stopped on its host: no delete, no line of the Job, and no shutdown in the log."""
        run = right()
        run["looks"][6:] = [look(minute, "starting", PAUSED) for minute in range(6, 12)]
        run["read"].update(vms=[[VM, [T0 + 240.0, T0 + 300.0]]], requests=[], recovery=[], log=[
            [T0 + 5, "pod-1", "inventory_reported", 0, 0, None], [T0 + 400, "pod-1", "operation_result", None, None, "create-failed"]])
        for looks in (run["looks"], [{**seen, "fleets": None} for seen in run["looks"]]):
            code, _, there = self.record(self.HEAD, *looks, read=lambda *_: run["read"])
            self.assertEqual((code, there), (1, True))
            self.assertNotEqual(json.loads((self.dir / "r").read_text())["verdict"], PASSED)

    def person(self, run):
        """What the persons give to `record`, each from its own file."""
        for name in ("tasks", "image"):
            (self.dir / name).write_text(json.dumps(run[name]))
        (self.dir / "approval").write_text(json.dumps(run["approval"][0]))
        return [*(part for name in ("tasks", "image", "approval") for part in (f"--{name}", str(self.dir / name))),
                "--stop-operation", run["operation"], *(part for name in trial.SEEN for part in ("--seen", name))]

    def image(self, *argv, built=BUILT, approved=BUILT, now=T0 + 420, looks=None):
        """The command `image` on a file of the watch: (its code, what it printed, what it wrote)."""
        (self.dir / "w").write_text("\n".join(map(json.dumps, [self.HEAD, *(looks or [look(0), look(6, "ready")])])))
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate()
        found = {"built": built, "approved": approved, "main": MAIN if approved else None}
        with mock.patch.object(trial, "images", return_value=found) as asked, mock.patch.object(trial.image_look, "__defaults__", (None, lambda: now)):
            try:
                code = trial.main(["image", "--in", str(self.dir / "w"), *argv])
            except SystemExit as ended:
                code = ended.code
        self.assertLessEqual([call.args[0] for call in asked.call_args_list], ["site"])
        wrote = self.dir / "image"
        return code, self.out.getvalue() + self.err.getvalue(), json.loads(wrote.read_text()) if wrote.exists() else None

    def test_the_two_images_are_compared_before_the_run_begins(self):
        for built, approved, code, word in ((BUILT, BUILT, 0, "equal"), (BUILT, "0" * 64, 1, "do not begin"), (None, BUILT, 1, "do not begin"),
                                            (BUILT, None, 1, "do not begin"), (None, None, 1, "do not begin")):
            with self.subTest(built=built, approved=approved):
                got = self.image(built=built, approved=approved)
                self.assertEqual((got[0], word in got[1], got[2]), (code, True, None), got[1])
                for value in (built, approved):
                    self.assertIn(value or "not read", got[1])

    def test_the_program_compares_the_image_of_the_vm_and_decides(self):
        """Before the agent's first task. A yes only for three whole values that are one; two that differ end the run; else the same again."""
        near, out = BUILT[:-1] + "f", str(self.dir / "image")

        def of(value, number="9100"):
            return ("--vm", number, "--vm-image", value, "--out", out)
        for what, value, more, code, word, written in (
                ("all three are one", BUILT, {}, 0, "may get its first task", True), ("the VM has another", near, {}, 1, trial.VOID, True),
                ("another was built", BUILT, {"built": near}, 1, trial.VOID, True), ("another was approved", BUILT, {"approved": near}, 1, trial.VOID, True),
                ("another, and one was not read", near, {"approved": None}, 1, trial.VOID, True),
                ("one was not read", BUILT, {"approved": None}, 1, "the agent gets no task", False),
                ("neither was", BUILT, {"approved": None, "built": None}, 1, "the agent gets no task", False)):
            with self.subTest(what):
                (self.dir / "image").unlink(missing_ok=True)
                got = self.image(*of(value), **more)
                self.assertEqual((got[0], word in got[1], "may get its first task" in got[1]), (code, True, code == 0), got[1])
                self.assertEqual(got[2], {"site": SITE, "at": T0 + 420, "vm": 9100, "vmImage": value, "built": BUILT, "approved": BUILT, "main": MAIN,
                                          **more, **({"main": None} if "approved" in more and not more["approved"] else {})} if written else None)
        self.assertEqual(self.image(*of(BUILT))[0], 0)
        self.assertEqual(self.image(*of(BUILT))[0], 2)  # a look is never written over
        (self.dir / "image").unlink()
        # No whole digest is no value, and a number of another VM none of the agent's.
        for argv in (of(BUILT[:63]), of(BUILT[:12]), of(BUILT + "0"), of(BUILT.upper()), of("sha256:" + BUILT), of(" " + BUILT), of(""), of(BUILT, "9160"),
                     of(BUILT, "9200"), of(BUILT)[:4], of(BUILT)[2:], of(BUILT)[4:], (*of(BUILT)[:2], *of(BUILT)[4:])):
            with self.subTest(argv):
                got = self.image(*argv)
                self.assertEqual((got[0], got[2], "may get its first task" in got[1]), (2, None, False), got[1])
        unread = [{"fleetsFrom": T0 - 5, "fleetsAt": T0, "fleets": [], "installationsAt": T0 + 1, "installations": None,
                   "installationsUnread": "exit 7"}]
        self.assertEqual(self.image(*of(BUILT), looks=unread)[::2], (2, None))

    def test_the_yes_comes_only_after_the_look_was_kept(self):
        """A task after a look that stands in no file is one that no record can prove. The warning waits for nothing, and comes also when the file does
        not."""
        yes, out, near = "may get its first task", self.dir / "image", BUILT[:-1] + "f"
        said = []

        class Kept(io.StringIO):
            """The file of `--out`. What was printed up to its end is kept in `said`."""
            full = False

            def close(kept):
                said.append(self.out.getvalue())
                super().close()
                if kept.full:
                    raise OSError(28, "No space left on device")

        class Full(Kept):
            """The disk is full, and that is known only when the file is closed."""
            full = True

        def opened(result):
            return lambda: mock.patch.object(trial, "open", create=True, side_effect=result)
        for what, prepare, code in (
                ("it is kept", opened(lambda *_, **__: Kept()), 0), ("the disk is full", opened(lambda *_, **__: Full()), 2),
                ("the folder cannot be written", opened(PermissionError(13, "Permission denied", str(out))), 2),
                ("there is no such folder", contextlib.nullcontext, 2), ("the file is there", lambda: contextlib.nullcontext(out.write_text("{}")), 2)):
            for value, word in ((BUILT, yes), (near, f"THEY DIFFER: {trial.VOID}")):
                with self.subTest(what, word=word):
                    said.clear()
                    into = self.dir / "none" / "image" if "no such" in what else out
                    with prepare():
                        got = self.image("--vm", "9100", "--vm-image", value, "--out", str(into))
                    self.assertEqual((got[0], word in got[1]), (code or int(value == near), code == 0 or value == near), got[1])
                    self.assertEqual([word in before for before in said], [value == near] * len(said))  # at the end of the file
                    self.assertEqual("relay_agent_trial_check: " in got[1], code == 2)
            out.unlink(missing_ok=True)

    def test_the_time_of_the_approval_may_end_with_a_z(self):
        """The runbook writes it so. Python before 3.11 does not know the letter."""
        class Before(datetime.datetime):
            @classmethod
            def fromisoformat(cls, text):
                if text.endswith("Z"):
                    raise ValueError("Invalid isoformat string")
                return super().fromisoformat(text)
        (self.dir / "approval").write_text(json.dumps({**right()["approval"][0], "approvedAt": "2027-01-15T08:02:30Z"}))
        for python in (datetime.datetime, Before):
            with self.subTest(python), mock.patch.object(trial.datetime, "datetime", python):
                self.assertEqual(trial.of_the_person(self.dir / "approval")[1], T0 + 150)

    def test_a_wrong_file_of_a_person_is_refused_without_a_word_of_it(self):
        """With 2, before Loki or Prometheus is asked. The file of the approval holds a person's name."""
        read, run = mock.Mock(return_value=right()["read"]), right()
        approval, look_at = run["approval"][0], run["image"]
        for name, wrong in (
                *(("approval", {**approval, **change}) for change in (
                    {"approvedAt": "2027-01-15T08:02:30"}, {"approvedAt": "today"}, {"approvedAt": T0}, {"approvedBy": " "}, {"approvedBy": None},
                    {"installation": ["site"]}, {"tokenLimit": ""}, {"more": "x"})),
                *(("approval", {name: value for name, value in approval.items() if name != left}) for left in approval),
                ("approval", [approval]), ("approval", "Person One"),
                *(("image", {**look_at, **change}) for change in (
                    {"vmImage": BUILT[:12]}, {"vmImage": None}, {"built": BUILT[:12]}, {"approved": 7}, {"vm": "9100"}, {"at": "x"}, {"more": 1})),
                ("image", {name: value for name, value in look_at.items() if name != "approved"}), ("image", [look_at]), ("image", None)):
            with self.subTest(name, wrong=wrong):
                (self.dir / name).write_text(json.dumps(wrong))
                code, said, left = self.record(self.HEAD, look(0), tasks=(f"--{name}", str(self.dir / name)), read=read)
                self.assertEqual((code, left, f"--{name}" in said, "Person One" in said), (2, False, True, False), said)
        (self.dir / "approval").write_text('{"approvedBy": "Person One", ')
        code, said, left = self.record(self.HEAD, look(0), tasks=("--approval", str(self.dir / "approval")), read=read)
        self.assertEqual((code, left, "Person One" in said), (2, False, False))
        read.assert_not_called()
        for wrong in ("stop-1", STOP[:-1], STOP + "0", ""):
            with self.subTest(wrong), self.assertRaises(SystemExit) as ended:
                self.record(self.HEAD, look(0), tasks=("--stop-operation", wrong), read=read)
            self.assertEqual(ended.exception.code, 2)

    # What a person gives to the record: everything else is read. The list of the runbook has a step for each.
    OF_A_PERSON = {"refused-cluster-not-ready", "approval-names-site-no-limit", "vm-has-the-approved-image", "compose-ran-its-test",
                   "answer-holds-the-change", "only-the-local-model", "recovery-of-this-delete", "disk-on-its-holder", "one-delete-sent"}

    def test_a_good_run_in_the_order_of_the_runbook_passes(self):
        """From the click on the pause to the record, with the lines that Relay v0.31.5 and the recovery Job write on the way: daemon.ts,
        executor.ts (an attempt that a signal ends is `unknown`) and scripts/vm-agent.ts there. One look every twenty seconds."""
        def at(second):
            """One look: the pause from 60 on, the approval at 195, ready at 400, "Stop" at 635, stopped at 680, removed at 770."""
            state = next((name for first, name in ((780, None), (680, "stopped"), (640, "stopping"), (440, "running"), (400, "ready"), (220, "starting"),
                                                   (200, "pending")) if second >= first), None)
            place = next(where for first, where in ((800, REMOVED), (780, said_of_the_site(1, 0, ["fleet-limit", "general-bus-required"],
                         ["pending-settlement"])), (680, TAKEN), (660, REPLACED), (200, TAKEN), (140, FREE), (60, PAUSED), (0, FREE)) if second >= first)
            return look(second / 60, state, place, fleet=second >= 200)

        def stream(pod, *lines):
            return {"stream": {"pod": pod}, "values": [[str(int((T0 + second) * 1e9)), json.dumps({"event": event, **more})] for second, event, more in lines]}

        def inventory(instances, volumes):
            return {"instances": instances, "volumes": volumes, "orphans": 0, "orphanVolumes": 0, "incarnationId": OTHER}
        agent = [stream("agent-1", (20, "inventory_reported", inventory(0, 0)), (255, "operation_result", {"operationId": OTHER, "outcome": "succeeded"}),
                        (320, "inventory_reported", inventory(1, 1)), (620, "inventory_reported", inventory(1, 1)),
                        (652, "destroy_sent", {"operationId": STOP}),
                        (652.6, "operation_result", {"operationId": STOP, "outcome": "unknown", "code": "executor-fault"}),
                        (652.7, "admission_halted", {"code": "stopped", "incarnationId": OTHER}), (652.8, "exited", {"code": "stopped"})),
                 stream("agent-2", (655, "starting", {"incarnationId": STOP}), (656, "leader_acquired", {"incarnationId": STOP}),
                        (658, "ready", {"epoch": 2, "incarnationId": STOP}), (658.1, "fleet_binding_listening", {}), (658.5, "site_reported", {}),
                        (659, "inventory_reported", inventory(1, 1)), (672, "operation_result", {"operationId": STOP, "outcome": "succeeded"}),
                        (959, "inventory_reported", inventory(0, 1)))]
        job = [stream("recovery-1", (652.2, "deleting", {"pod": "agent-1", "uid": OTHER, "operation": STOP}),
                      (654, "recovery", {"result": "hit", "deleted": True, "pod": "agent-1", "uid": OTHER, "operation": STOP, "whole_log": True}))]

        def every(step, first, last, value=lambda second: 1):
            return [[float(T0 + second), value(second)] for second in range(-30, 1200, step) if first <= second <= last]
        raw = {"pve_guest_info": [({"id": "qemu/9000"}, every(60, -30, 1200)), ({"id": VM}, every(60, 240, 660)), ({"id": "qemu/9160"}, every(60, 240, 1200))],
               "llm_router_requests_total": [({}, every(30, -30, 1200, lambda second: 5 + sum(second >= asked for asked in (470, 500, 540, 590))))]}

        def get(base, path, query, **asked):
            if query in (trial.AGENT_LOG, trial.RECOVERY_LOG):
                return [{**one, "values": [line for line in one["values"] if asked["start"] <= int(line[0]) <= asked["end"]]}
                        for one in (agent if query == trial.AGENT_LOG else job)]
            return prometheus(raw, path, query, **asked)
        self.assertEqual(self.watch([at(second) for second in range(0, 1200, 20)]), 0)
        with mock.patch.object(trial, "images", return_value={"built": BUILT, "approved": BUILT, "main": MAIN}), \
                mock.patch.object(trial.image_look, "__defaults__", (None, lambda: T0 + 430)):
            self.assertEqual(trial.main(["image", "--in", str(self.dir / "w"), "--vm", "9100", "--vm-image", BUILT, "--out", str(self.dir / "image")]), 0)
        run = {"image": json.loads((self.dir / "image").read_text()), "operation": STOP,
               "approval": ({"approvedBy": "Person One", "approvedAt": "2027-01-15T08:03:00Z", "installation": "site", "tokenLimit": NO_LIMIT},),
               "tasks": [{"type": "qmdestroy", "id": "9100", "starttime": T0 + 651, "endtime": T0 + 668, "status": "OK", "user": "x"},
                         {"type": "qmdestroy", "id": "9181", "starttime": T0 - 90000, "endtime": T0 - 89990, "status": "OK", "user": "x"}]}
        given = self.person(run)
        with mock.patch.object(trial.record, "__defaults__", (functools.partial(trial.sources, get=get),)):
            def record(name, *argv):
                code = trial.main(["record", "--in", str(self.dir / "w"), "--out", str(self.dir / name), "--route", "local", *argv])
                got = json.loads((self.dir / name).read_text())
                self.assertEqual(got["unread"], {})
                return code, {name: check["result"] for row in got["rows"] for name, check in row["checks"].items() if check["result"] != PASSED}
            self.assertEqual(record("alone"), (1, dict.fromkeys(self.OF_A_PERSON, NOT_READ)))
            self.assertEqual(record("whole", *given), (0, {}))

    def test_the_list_of_the_runbook_has_every_moment_of_a_person(self):
        """One table, in order, with nothing missing: who, what, where, how long, and what if it does not fit."""
        section = RUNBOOK.split("\n### The run, step by step\n")[1].split("\n## ")[0]
        table, _, names = section.partition("| Name for `--seen` |")
        rows = [[cell.strip() for cell in line.strip("|").split(" | ")] for line in table.splitlines() if line.startswith("|")]
        self.assertEqual(rows[0], ["No.", "When", "Who", "What exactly", "Where", "How long", "If it does not fit"])
        steps = rows[2:]
        self.assertEqual([row[0] for row in steps], [str(n + 1) for n in range(len(steps))])
        self.assertEqual({len(row) for row in rows}, {7})
        self.assertEqual({row[2] for row in steps}, {"operator", "approver", "both"})
        self.assertEqual([row[0] for row in steps if not all(row)], [])
        where = {name: [n for n, row in enumerate(steps) if f"`{name}`" in " ".join(row)] for name in self.OF_A_PERSON}
        self.assertEqual([name for name, found in where.items() if not found], [])
        self.assertLess(where["vm-has-the-approved-image"][0], where["compose-ran-its-test"][0])  # first compared, then the task
        # Every command in it is one that this program takes, and every name one that it knows.
        parser = section.replace("\\\n", " ")
        # The names of `--seen` stand in a table of their own. A command that has them filled in says what nobody saw.
        self.assertEqual(re.findall(r"--seen [\w-]+", parser), [])
        self.assertEqual(re.findall(r"(?m)^\| `([\w-]+)` \|", names.split("\n\n")[0]), [*trial.SEEN, *trial.ANSWERED])
        for option in ("--in", "--out", "--vm ", "--vm-image", "--route", "--tasks", "--image", "--approval", "--stop-operation", "--site", "--fleet"):
            self.assertIn(option, parser)
        self.assertNotRegex(RUNBOOK, "approval-names-site-image-no-limit")
        # Step 13, before the key is gone: that the local model answered, and not only that the key asked.
        self.assertRegex(steps[12][3], "a request that the local model answered.*`local-model-answered`")
        self.assertIn("a request that the local model answered", trial.BY_HAND["local-model-answered"])
        # Step 14: so many lines with the agent up, one wait between each two of them, last a whole interval at which Proxmox's VMs are read.
        (lines,) = re.findall(r"at least (\w+) lines that say `ready` or `running`", steps[13][3])
        monitor = (ROOT / "kubernetes/apps/infrastructure/monitoring/pve-exporter.yaml").read_text(encoding="utf-8")
        (interval,) = [one["interval"] for doc in yaml.safe_load_all(monitor) if doc and doc["kind"] == "ServiceMonitor" for one in doc["spec"]["endpoints"]]
        with mock.patch.object(trial, "watch", side_effect=lambda a: (a.every, a.minutes)):
            every, minutes = trial.main(["watch", "--site", SITE, "--fleet", "trial", "--out", "x"])
        # One clock for the whole list, from the approval on: the end of the start, of the wait for the task and of the clicks for the stop, and the
        # VM is gone. The watch has a time of its own, and the approval comes early in it.
        self.assertEqual({int(n) for n in re.findall(r"(?i)\bminute (\d+)", section)}, {0, 8, 12, 15, 25})
        self.assertIn("No answer by minute 12", steps[11][6])
        self.assertIn("**The last click, on the review, comes by minute 15 at the latest, whatever is missing by then**", steps[13][5])
        self.assertEqual(minutes, 60)
        self.assertIn("**The watch has a time of its own**: an hour from its start at the latest.", table)
        self.assertIn("within ten minutes of the start of the watch", steps[7][5])
        # Nobody ends it by hand once the agent is approved.
        self.assertEqual([row[0] for row in steps if "Ctrl-C" in " ".join(row)], ["4", "5", "7", "8"])
        # Before the approval a look was read that shows no fleet, and it began after the last paused answer.
        self.assertIn("`agent: none` and `offered`", steps[7][1])
        self.assertRegex(interval, r"^\d+s$")
        self.assertGreaterEqual((["one", "two", "three", "four", "five", "six"].index(lines)) * every, int(interval[:-1]))
        # A line comes after its look. So only the second one after the comparison is of a look that began after it.
        self.assertIn("At least two of them came after the `equal` of 10", steps[13][3])
        # Step 10 and the program end a run with another image in the same words.
        self.assertIn(f"`THEY DIFFER`: **{trial.VOID}**", steps[9][6])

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

    HEAD = {"site": SITE, "fleet": "trial", "from": T0, "readySeconds": 480, "clockAhead": 0.4}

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
        for lines in ([[1], [2]], [1, 2], [self.HEAD, {"fleetsAt": "x"}], [self.HEAD, {}], [self.HEAD, {"fleetsAt": T0, "fleets": []}],
                      change(fleetsFrom="x"), change(fleetsFrom=None), change(fleetsFrom=endless), change(fleetsAt=True), change(fleetsAt=endless),
                      change(fleetsAt=float("nan")), change(fleetsAt=10**400), change(installationsAt="x"), change(installationsAt=None),
                      change(installationsAt=True), change(installationsAt=endless), change(installationsFrom="x"), change(installationsFrom=None),
                      change(fleets=7), change(fleets=[1]), change(fleets={}),
                      change(fleets=""), change(installations=[1]), change(installations={}), change(installations=False),
                      change(fleet={"name": 7}), change(fleet={"installationId": None}), change(fleet={"installation": [1]}),
                      change(fleet={"agents": 7}), change(fleet={"agents": None}), change(fleet={"agents": {}}), change(fleet={"agents": [1]}),
                      change(fleet={"id": [1]}), change(agent={"id": None}), change(agent={"generation": "1"}), change(agent={"generation": True}),
                      change(agent={"state": 7}), change(agent={"template": None}), change(place={"installationId": 7}), change(place={"name": 7}),
                      change(place={"capacity": "1"}),
                      change(place={"availableForNewFleet": True}), change(place={"newFleetBlockers": None}), change(place={"newFleetBlockers": "x"}),
                      change(place={"firstAgentBlockers": [7]}), *([{**self.HEAD, name: value}, look(0)] for name, value in (
                          ("from", "x"), ("from", True), ("from", None), ("from", -endless), ("site", 7), ("fleet", None), ("readySeconds", "480"),
                          ("readySeconds", None), ("readySeconds", endless), ("clockAhead", None), ("clockAhead", "0.4"), ("clockAhead", endless)))):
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
        first, call = look(0), {"fleetsFrom": T0 + 55, "fleetsAt": T0 + 60}
        for last in ({**call, "fleets": None, "fleetsUnread": "exit 3"}, call, {**call, "fleetsAt": T0 + 60.5, "fleets": []},
                     {**look(1), "installations": None, "installationsUnread": "no list"}, look(1, place=PAUSED)):
            with self.subTest(last):
                code, said, left = self.record(self.HEAD, first, last)
                self.assertEqual((code, said, left), (1, "", True))

    def test_only_a_watch_and_a_record_ask_where_the_cluster_is(self):
        """The import and `--help` do without that file. The two end with 2 without it, and name it."""
        alone = subprocess.run([sys.executable, "-B", "-c", "import sys, relay_agent_trial_check; "
                                "sys.exit(any(name in sys.modules for name in ('relay_agent_network_rows', 'agent_pins')))"],
                               cwd=ROOT / "scripts", check=False)
        self.assertEqual(alone.returncode, 0)
        with mock.patch("relay_agent_network_rows.CLUSTER", "kubernetes/infra/not-there.tf"):
            with self.assertRaises(SystemExit) as ended:
                trial.main(["--help"])
            self.assertEqual(ended.exception.code, 0)
            self.assertEqual(trial.main(["watch", "--site", SITE, "--fleet", "trial", "--out", str(self.dir / "begins")]), 2)
            self.assertFalse((self.dir / "begins").exists())
            self.assertIn("kubernetes/infra/not-there.tf: cannot be read", self.err.getvalue())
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
