#!/usr/bin/env python3
"""relay_agent_trial_check.py: the record of the acceptance run of the agent VM (run 2, relay issue 1051).

A person clicks in the product. This program reads beside it and writes one record with one line for each row of the run. It changes
nothing. docs/runbooks/relay-agent-jobs.md, "The run, step by step", has every command with what it is given, and when:

    watch    before the first click until the agent is removed and its place is free: first the time of Prometheus, then the hub's fleets and site
    image    before the agent's first task: the image of its VM beside the one that was built and the one that was approved
    record   afterwards, as often as needed: reads the logs and the metrics of that time, and judges

WHAT IT READS. The hub, through `relay-operator.py call list-fleets` and `call fleet-readiness`: each gives the automation identity admin
for the one call and takes it back, as every call of that script does. When it cannot confirm that, or did not take it back because its
Lease was not surely its own any more, the watch ends at once. Loki and Prometheus, at the LAN ports the estate already has: the logs of
the site's agent and of the recovery Job, the VMs Proxmox has, the Router's requests. `image`: the build's record in the cluster, and main,
which it fetches. No credential, and nothing it writes holds one. A record has the name of who approved: no repository, request or log gets it.

`passed`, `failed` OR `not read`. A row is as good as its worst check, and the run as its worst row. Each check is judged in this order.
Something that speaks against it, at any time of the watch and in any source: `failed`. Too little was read to say that something is absent,
or a thing is not confirmed: `not read`. Otherwise: `passed`. The table above `class Run` has both for every check. What the sources do not
say is not guessed from them: it is `not read`, with the sentence of what a person reads, and the record names a person's word as that
(`--seen NAME`, `--approval`). Such a word fills what was not read. It changes no `failed`, and the record keeps it all the same.

Exit 0 the run passed (watch: the agent is gone and its place is free; image: all values are one), 1 it did not, 2 a wrong call, file or clock.
"""
import argparse
import datetime
import fractions
import itertools
import json
import math
import pathlib
import re
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
IDENTITY = ROOT / "kubernetes/infra/relay-agent-identity"
PROMETHEUS_PORT, LOKI_PORT = 30090, 30310  # monitoring/prometheus-lan.yaml, loki-lan.yaml
AGENT_LOG = '{namespace="relay-vm-agent",app="relay-vm-agent"}'
# The Job that deletes the agent's pod once, while that deletes the run's VM (relay-agent-runtime.md, "Run 2").
RECOVERY_LOG = '{namespace="relay-vm-agent",app="relay-vm-agent-recovery"}'
# relay-operator.py: the revoke or the end of its SSO sessions was not confirmed.
AUTHORITY_LEFT = (3, 5)
# Its 7 is about its Lease, and has three meanings. With one of these words beside it nothing is left: the call was refused before it
# gave anything, or it took the admin back and only the Lease was not released. Every other 7 did not take the admin back.
SETTLED = ("; refusing (a session or reaper holds the identity)", "relay-operator: revoked (0 memberships, 0 sessions)")
# Neither did a call that says this and none of those words, whatever its code is: it was killed.
GRANTED = "relay-operator: granted admin ("
# Its 4: the hub's logout was not confirmed. The confirmed revoke ends that session as well, so with both of these lines nothing is left.
# Both, because it keeps the 4 also when the end of its SSO sessions was not confirmed. Whole lines, after the one that gave the admin:
# what the admin tool printed stands there too.
LOGOUT_SETTLED = {SETTLED[1], "relay-operator: Keycloak SSO sessions ended"}
READY_SECONDS = 480  # from the approval on. Another limit is given to the watch, so before the run begins
SETTLE_SECONDS = 150  # Proxmox's exporter is read every minute, Proxmox's own list is behind by some seconds, and CLOCKS is in it as well
STEP = 30  # the Router is read this often, and Proxmox's exporter half as often
LOOK_ON = SETTLE_SECONDS + 5 * STEP  # so long after the removal the watch goes on at least, and a shorter one does not pass
# Between this machine, which gives the looks their times, and every other clock: the host's, Prometheus', Loki's, a person's. The watch compares
# it with the one of Prometheus, and begins only when that is within half of this.
CLOCKS = 60
# The site's agent writes `inventory_reported` at its start and then so often (relay, packages/vm-agent/daemon.ts). So its log never rests longer.
REPORTS = 300
LOG_LIMIT = 5000  # Loki gives no more in one answer, and the oldest first
CUT = "only its oldest lines"  # so what such an answer has counts, and nothing is absent because it does not have it
PASSED, FAILED, NOT_READ = "passed", "failed", "not read"
WAITING, UP = ("pending", "starting"), ("ready", "running")
# What the hub says of the site (relay, server/fleets/operator-readiness.ts). Of one that is paused it says this and no count, and the same
# of one that is not ready for another reason. While the site's agent is replaced nobody answers for the site: no count either, and another
# name, `independent-admission-unavailable`.
PAUSED = "cluster-not-ready"
# These block a fleet or a start, and say nothing of the slot. The policy allows one fleet, and that stays when its agent is removed.
NOT_THE_SLOT = {"fleet-limit", "general-bus-required", "run-limit"}
# This one it says only while a slot is taken. `agent-limit` can stand there with a free one.
TAKEN = "slots-in-use"
# Lines of the site's agent that need a person (relay, packages/vm-agent/README.md, "Log lines").
ALARMS = ("admission_halted", "receipt_refused", "deadline_stop", "deadline_stop_failed", "deadline_stop_overdue",
          "config_rejected", "startup_rejected")
# The image of the agents' VMs: what the build recorded, and what was approved for the site by the merge of that file. The same two places
# that relay-operator.py and Flux read.
BUILT = ("kubectl", "--context", "admin@ai", "--request-timeout=20s", "-n", "relay-agent-vm", "get", "configmap", "relay-agent-vm-image",
         "-o", "json")
APPROVED_INPUT = "kubernetes/components/relay-vm-site-approvals/approved-input.json"
DIGEST = re.compile(r"[0-9a-f]{64}")
# An image that nobody approved is a reason of safety, and such a one does not wait for the eight minutes of an ordinary stop (the list of the
# run, the paragraphs below it).
VOID = "run 2 is void. No task, and the operator pauses the site at once (C, the third act), whatever the page says"
NO_LIMIT = "No token limit"  # how the approval's page begins that line for the local model
DISK, IMAGE, APPROVAL, RECOVERY = ("disk-on-its-holder", "vm-has-the-approved-image", "approval-names-site-no-limit",
                                   "recovery-of-this-delete")
# What only a person sees, and the row it belongs to.
SEEN = {"refused-cluster-not-ready": "pause", "compose-ran-its-test": "task", "answer-holds-the-change": "task",
        "only-the-local-model": "task", DISK: "stop"}
# What the sources answer. Where they do not, a person's answer counts. It never changes one of theirs.
ANSWERED = ("no-vm-made", "ready-in-time", "local-model-answered", "agent-pod-replaced-once", "agent-gone", "no-vm-left", "agents-log-has-no-alarm")
# What a person reads where no source says it, or where what was read does not decide. The record gives the sentence, and for the checks of
# SEEN and ANSWERED also how to tell it what was seen.
BY_HAND = {
    "no-vm-made": "Read the tasks of `ai-node3` in Proxmox: between the first line of the watch with `cluster-not-ready` and the approval, "
                  "none of them made a VM with a number of the agents.",
    "ready-in-time": "Read two times in the hub's Activity: \"Approved a fleet change\" of the click on \"Approve fleet and agent\", and the first "
                     "\"Observed a fleet change\" after it. Its `details` name the same fleet and the state `completed`. Not more than the "
                     "`limit` of this check may lie between the two.",
    "no-vm-left": "Look in Proxmox after \"Remove\": no VM with a number of the agents is there.",
    APPROVAL: "Read \"Installation\" and \"Approved token limit\" on the page of the approval. They go into the file for `--approval`, with "
              "who approved and when.",
    IMAGE: "Before the agent {agent} gets its first task: read `imageDigest` in the first line of the description of its VM, on the host, "
           "and give it to `image`. What that writes goes to `--image`. After \"Stop\" nobody can read it any more.",
    "refused-cluster-not-ready": "While the site is paused, read the review in the Assistant: \"Approval blocked\", the sentence \"This VM "
                                 "site is paused.\", and a button that cannot be clicked.",
    "local-model-answered": "Before \"Stop agent\", read on the Router's own page, with the agent's key as Source, a request that the local model "
                            "answered (\"Answered\"). After \"Stop agent\" the page offers that key no more.",
    "only-the-local-model": "Before \"Stop\", read on the Router's own page, with the agent's key as Source, that each request went to the "
                            "local model. After \"Stop\" the page offers that key no more.",
    "compose-ran-its-test": "Read in the agent's conversation that `docker compose up` and the test of the task ended well.",
    "answer-holds-the-change": "Read in the agent's answer that it holds the change as text.",
    "agent-pod-replaced-once": "Look at the pod of the site's agent in the cluster, at its name and its age. During the stop exactly one pod has to "
                               "have started, with another name than the one that the Job's line `deleting` names, or than the one that had gone "
                               "without the Job. A log that shows no other pod does not say that none came: its collection can have stopped.",
    "agent-gone": "Look at the fleet's agents on the page Fleet: after \"Remove\" the agent is not among them any more.",
    "agents-log-has-no-alarm": "Read the log of the site's agent and the one of the Job. One `admission_halted` with the code `stopped` is "
                               "right, from the one pod that was replaced during the stop. Another one is an alarm. What Loki lacks up to the end "
                               "of the watch, the pod that runs now has in its own log.",
    RECOVERY: "Read the hub's event \"Queued an environment lifecycle action\" of the click on \"Stop\", at /api/activity/<number of the "
              "event>. Its `details` name the action `destroy` and an `operationId`: that goes to `--stop-operation`.",
    "one-delete-sent": "Read in Proxmox's list of the deletes (`--tasks`) that one VM of the agents was deleted, and only one, between the "
                       "last line of the watch that says the agent runs and the first one that says `stopped`. A list that was saved too late, "
                       "or on another host, does not have it.",
    DISK: "Before \"Remove\", look in Proxmox: the agent's VM is gone, and the holder whose description has {agent} as `assetId`, and the "
          "number of that VM as `at`, has the disk as `scsi1`."}
# No row has these, and the record has to say so (relay, docs/plans/2026-12-25-vm-provider/releases.md, "The two runs").
ONLY_IN_CI = ("a second redemption of the secret is refused", "the VM agent is replaced at each exact moment of a delete",
              "a lost start answer, a shutdown of the guest and a replaced VM agent lead to no second start")


# --- reading ---

def authority_left(code, said):
    """Whether the identity may still be admin after a call that ended with `code` and printed `said`."""
    if code == 4:
        lines = [line.rstrip("\r") for line in said.split("\n")]
        gave = [n for n, line in enumerate(lines) if line.startswith(GRANTED)]
        return not gave or not LOGOUT_SETTLED <= set(lines[gave[-1] + 1:])
    return code in AUTHORITY_LEFT or (code == 7 or GRANTED in said) and not any(text in said for text in SETTLED)


def operator(*op):
    """(the answer of one call or None, why not, whether the identity may still be admin). No time limit here: it would
    kill that script before it takes the admin back. It has limits of its own."""
    done = subprocess.run([sys.executable, str(ROOT / "scripts/relay-operator.py"), "call", *op], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False)
    said = done.stderr.decode("utf-8", "replace")
    sys.stderr.write(said)
    if done.returncode:
        return None, f"exit {done.returncode}", authority_left(done.returncode, said)
    try:
        return json.loads(done.stdout), None, False
    except ValueError:
        return None, "no JSON", False


def reading(site, call=operator, now=time.time):
    """One look at the hub, and whether the watch has to end. An answer is of some moment between the start and the end of its call, and a call
    takes seconds: it gives the admin first and takes it back afterwards. So the look keeps both times."""
    look, stop = {}, False
    for op, key in ((("list-fleets",), "fleets"), (("fleet-readiness", site), "installations")):
        began = now()
        answer, why, stop = call(*op)
        look[key + "From"], look[key + "At"] = began, now()
        look[key] = answer.get(key) if isinstance(answer, dict) else None
        if not isinstance(look[key], list):
            look[key], look[key + "Unread"] = None, why or "no list"
        if stop:
            break
    return look, stop


def said_by(*command):
    """What a command of this PC printed, or None when it failed."""
    try:
        done = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                              check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def digest_in(text, *names):
    """The digest at this place of a JSON text. None: there is no text, no such place, or no whole digest in it."""
    try:
        value = json.loads(text or "null")
        for name in names:
            value = value[name]
    except (ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) and DIGEST.fullmatch(value) else None


def images(site, ask=said_by):
    """The image that was built and the one that was approved for the site of this name, on main as the forge has it now."""
    main = None if ask("git", "fetch", "--quiet", "origin", "main") is None else (ask("git", "rev-parse", "FETCH_HEAD") or "").strip()
    return {"built": digest_in(ask(*BUILT), "data", "image_digest"), "main": main or None,
            "approved": digest_in(main and ask("git", "show", f"{main}:{APPROVED_INPUT}"), site, "values", "guestImage", "digest")}


def compared(*digests):
    """Whole values, and never the beginning of one. False: two of them differ. None: what was read is one, but something was not."""
    return False if len({one for one in digests if one}) > 1 else all(digests) or None


def get(base, path, **query):
    with urllib.request.urlopen(f"{base}{path}?{urllib.parse.urlencode(query)}", timeout=30) as answer:
        body = json.load(answer)
    if body.get("status") != "success":
        raise ValueError("no success")
    return body["data"]["result"]


def where():
    """The addresses of Prometheus and Loki: their LAN ports on the first control plane, where kubernetes/infra/variables.tf has it."""
    # Not at the top: only a question to them needs that module and the files that it reads. It is beside this file, wherever that was
    # started from.
    if (beside := str(ROOT / "scripts")) not in sys.path:
        sys.path.insert(0, beside)
    import relay_agent_network_rows as rows
    try:
        node = rows.cluster(ROOT)[1][0]
    except rows.Problem as problem:
        raise ValueError(f"where Prometheus and Loki are: {problem}") from None
    return f"http://{node}:{PROMETHEUS_PORT}", f"http://{node}:{LOKI_PORT}"


def samples(base, series, start, end, get):
    """(the labels, [time, value] of each sample) of each series. A range selector gives what Prometheus read, with the time at which it read it.
    `query_range` gives the last value before each step, up to five minutes old, with the time of the step: an old value would stand for a
    later moment. Nothing is left out of such an answer: for one with too many samples Prometheus gives an error."""
    rows = get(base, "/api/v1/query", query=f"{series}[{math.ceil(end - start) + 1}s]", time=end)
    return [(row["metric"], [[float(at), float(n)] for at, n in row["values"]]) for row in rows]


def sources(start, end, route, get=get):
    """The log and the metrics from `start` to `end`. What could not be read is None, and is said. So is an answer that has only some of it."""
    prometheus, loki = where()  # not in a question: without the cluster's file there is no address, and that is a wrong call, not a silent source
    out = {"unread": {}}

    def log(name, query, *names):
        streams = get(loki, "/loki/api/v1/query_range", query=query, start=int(start * 1e9), end=int(end * 1e9), limit=LOG_LIMIT, direction="forward")
        if sum(len(stream["values"]) for stream in streams) >= LOG_LIMIT:  # of all streams together: each pod has one
            out["unread"][name] = CUT
        return log_lines(streams, *names)
    asked = {
        "vms": lambda: [[labels["id"], [at for at, _ in row]] for labels, row in samples(
            prometheus, 'pve_guest_info{job="pve-exporter",id=~"qemu/.*"}', start, end, get)],
        # The counter itself: what it rose from one sample to the next is computed here, so one that fell is seen.
        "requests": lambda: [row for _, row in samples(
            prometheus, f'llm_router_requests_total{{job="llm-router",status="complete",route={json.dumps(route)}}}', start, end, get)],
        "log": lambda: log("log", AGENT_LOG, "instances", "volumes", "code"),
        "recovery": lambda: log("recovery", RECOVERY_LOG, "result", "operation", "deleted", "pod")}
    for name, ask in asked.items():
        try:
            out[name] = ask()
        except (OSError, ValueError, KeyError, TypeError) as error:
            out[name], out["unread"][name] = None, type(error).__name__
    return out


def log_lines(streams, *names):
    """[time, pod, event, and these fields] of each line, in order. No other field is taken over. Loki's times are whole nanoseconds and stay
    exact: as a float two that are a hundred apart are one, and then the order of a signal and the Job's line is lost."""
    lines = []
    for stream in streams:
        for at, text in stream["values"]:
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if isinstance(line, dict) and isinstance(line.get("event"), str):
                lines.append([fractions.Fraction(int(at), 10**9), stream["stream"].get("pod"), line["event"], *(line.get(name) for name in names)])
    return sorted(lines, key=lambda line: line[0])


def fleet_id(fleets, site, name):
    """The run's fleet, by the name that the watch was given. From then on its id counts: a fleet can be renamed."""
    return next((fleet["id"] for fleet in fleets or [] if fleet["name"] == name and fleet["installationId"] == site), None)


def agents_of(fleet):
    """{(fleet, agent, generation): state}. A name is not enough: another fleet can have it later. A start anew is another generation."""
    return {(fleet["id"], one["id"], one["generation"]): one["state"] for one in fleet["agents"]} if fleet else {}


def gone_since(seen):
    """When the agent was gone for good. `seen`: of each look at the fleets that was read, the end of its call and whether the agent was there. It
    is the first one after the last that has it. None: no look has it, or the last one does."""
    there = [n for n, (_, has) in enumerate(seen) if has]
    return seen[there[-1] + 1][0] if there and there[-1] + 1 < len(seen) else None


def missing(gone, looks, site):
    """How many seconds the watch still has to look on after the removal. 0: one look is its end. That read the fleets, in a call that began
    LOOK_ON seconds after the removal or later, and the site, of which nothing holds the place any more. The watch ends by this, and the record asks
    the looks for the same: a watch that was cut off has no such look."""
    if gone is None:
        return LOOK_ON
    free = [look["fleetsFrom"] for look in looks if look.get("fleets") is not None
            and any(holders(place) == [] for place in look.get("installations") or [] if place["installationId"] == site)]
    return max(0, math.ceil(gone + LOOK_ON - max([gone, *free])))


# --- judging ---
#
# Each check is judged in one order, and `verdict` holds it:
#   1. Something speaks against it, at any time of the watch and in any source: `failed`. That needs no cover, and no look at a running agent.
#      What may be there once is counted over the whole watch. An observation that is missing beside it takes nothing away from it, and one that
#      is missing from a right run never makes it `failed`.
#   2. Too little was read to say that something is absent, or a thing is not confirmed: `not read`.
#   3. Otherwise: `passed`.
# A time stands in the second column only where the same thing is right at another time of the run. "A VM": one with a number of the agents, in
# Proxmox's exporter or in a report of the site's agent. "It ran": the exporter showed the one VM between two looks at the running agent.
#
# check                      | speaks against it                                         | what has to be there for `passed`
# offered-before             | nothing does                                              | a look that offers the site, before the paused ones
# refused-cluster-not-ready  | nothing does                                              | a person's word
# not-offered-while-paused   | one look that names the pause and offers the site         | a look that names the pause, from before the agent
# offered-again              | nothing does                                              | a look that offers the site, after the paused ones
# no-fleet-made              | a fleet of the site, until the last paused look           | the next look after it, without a fleet
# no-vm-made                 | a VM, until `CLOCKS` before the last paused look, or      | the exporter was read from the pause to there, it ran, and no
#                            | before the last look without the agent when that is       | VM in those last seconds: by another clock such a one can be
#                            | later; nobody saw the agent: before the last look before  | the agent's own
#                            | the site had a fleet                                      |
# one-agent-on-the-site      | a second agent, a start anew, or a second VM              | a look with the agent
# approval-names-site-no-limit | another site, or a limit                                | the person's file, with a time that fits the looks
# ready-in-time              | `failed` before it was ready; it was still waiting after  | a look without the agent, and the first one that says ready
#                            | the limit                                                 | within the limit after it
# vm-has-the-approved-image  | two of the three values differ                            | all three, of this site and the one VM that ran, read after
#                            |                                                           | the last look without the agent, and before the last one at
#                            |                                                           | the running agent
# local-model-answered       | nothing does                                              | the Router's counter rose while the agent ran: `CLOCKS` after
#                            |                                                           | it was ready or later, and `CLOCKS` before the last look at
#                            |                                                           | the running agent or earlier
# compose-ran-its-test       | nothing does                                              | a person's word
# answer-holds-the-change    | nothing does                                              | a person's word
# only-the-local-model       | nothing does                                              | a person's word
# hub-has-the-evidence       | the last state is `failed` or `held`; it runs again after | a look that says `stopped`
#                            | `stopped`                                                 |
# agent-pod-replaced-once    | a third pod; a second one that the Job deleted; another   | the Job says that it deleted the one, the first line of the
#                            | one more than a minute before the Job's line; the one     | other is not older than the Job's line, every line names its
#                            | that the Job says it deleted still writes                 | pod, and both logs were read to the end. No other pod in the
#                            | `SETTLE_SECONDS` after the Job's line                     | log: it can have stopped before that one came
# recovery-of-this-delete    | a line of the Job names another operation                 | the Job names the one that the hub queued for the stop
# disk-on-its-holder         | a VM or no disk in a report, from `CLOCKS` after          | a person's word, a look that says `stopped`, and no such
#                            | `stopped` on, or after the removal when no look says it   | report in the `CLOCKS` seconds right after it
# one-delete-sent            | a second delete, one that did not end with OK, or one of  | one delete of the VM that ran, in the time of the stop
#                            | a VM that the exporter did not show beside the one it did |
# agent-gone                 | missing in a look, and there again in the last one        | the last look does not have it
# slot-free                  | the last look with a count names what blocks it, and its  | the slot was taken before, the last look with a count after
#                            | call began `SETTLE_SECONDS` after the removal or later    | the removal names nothing, and the watch reached its end:
#                            |                                                           | `missing` is 0. So no run passes without it
# no-vm-left                 | a VM, from `SETTLE_SECONDS` after the removal on          | the exporter was read then, and it ran
# agents-log-has-no-alarm    | any alarm; a second end by a signal; the pod that ended   | the log was read to the end, and the one end by a signal is
#                            | starts again, or is not the one that the Job deleted      | not older than the Job's line on that pod, which it says it
#                            |                                                           | deleted. And the log goes on: a report without a VM, after the
#                            |                                                           | line on the delete that was sent, and in the last `REPORTS` and
#                            |                                                           | `SETTLE_SECONDS` of the watch

class Run:
    """What was read of one run, asked by time."""

    def __init__(self, head, looks, read, tasks, seen, band, image=None, approval=None, operation=None):
        self.head, self.read, self.tasks, self.seen, self.band = head, read, tasks, seen, band
        self.image, self.approval, self.operation = image, approval, operation
        # What a look shows is sure from the end of its call on, and it was sure up to the start of it. So a time from which something holds is
        # the end of a look, and one up to which it held is the start of one.
        known = [(look["fleetsFrom"], look["fleetsAt"], look["fleets"]) for look in looks if look.get("fleets") is not None]
        mine = next(filter(None, (fleet_id(fleets, head["site"], head["fleet"]) for *_, fleets in known)), None)
        # Every fleet of the installation and every agent of them, whatever their names are: the run has one of each.
        self.fleets = [(at, [fleet for fleet in fleets if fleet["installationId"] == head["site"]]) for _, at, fleets in known]
        self.fleet = next((fleet for _, fleets in self.fleets for fleet in fleets if fleet["id"] == mine and fleet["agents"]), None)
        self.sites = [(look["installationsFrom"], look["installationsAt"], site) for look in looks for site in look.get("installations") or []
                      if site["installationId"] == head["site"]]
        self.agents = [(at, {one: state for fleet in fleets for one, state in agents_of(fleet).items()}) for at, fleets in self.fleets]
        # The first one of the run's fleet is the agent of the run. What is there beside it or after it is another one, and no state of it.
        self.agent = next((one for _, found in self.agents for one in found if one[0] == mine), None)
        states = [(began, at, found.get(self.agent)) for (began, *_), (at, found) in zip(known, self.agents)]
        self.states, first = states, next((i for i, (*_, state) in enumerate(states) if state), None)
        self.made = None if first is None else states[first][1]
        # The last look without the agent. When no look has it: the last one before the site had a fleet.
        first = next((i for i, (_, fleets) in enumerate(self.fleets) if fleets), len(states)) if first is None else first
        self.before = states[first - 1][0] if first else None
        self.ready = next((at for _, at, state in states if state in UP), None)
        self.stopped = next((at for _, at, state in states if state == "stopped"), None)
        # The last look at the running agent. None: no look before `stopped` has it running.
        self.running = max((began for began, at, state in states if state in UP and at < (self.stopped or float("inf"))), default=None)
        # It is gone when no later look has it, in this generation or another one. `back`: a look between two that have it does not.
        seen = [(at, any(one[:2] == self.agent[:2] for one in found)) for at, found in self.agents] if self.agent else []
        there = [at for at, has in seen if has]
        self.gone, self.back = gone_since(seen), bool(there) and len(there) < sum(there[0] <= at <= there[-1] for at, _ in seen)
        self.missing = missing(self.gone, looks, head["site"])

    def cut(self, *logs):
        """Whether one of these logs had more lines than were read."""
        return any(self.read["unread"].get(name) == CUT for name in logs)

    def recovery(self):
        """What the Job that deletes the agent's pod said last, and since when it named which operation and which pod. Kubernetes can start
        the Job's own pod again, and each waits for a delete of its own: the words of two that acted are no one deletion, and say nothing."""
        said = self.read["recovery"] or []
        acted = [line for line in said if line[4]]
        if not said or len({line[1] for line in acted}) > 1:
            return {}
        last = [line for line in said if line[1] == (acted or said)[-1][1]][-1]
        at, operation, pod = (acted[0][0], acted[0][4], acted[0][6]) if acted else (None, None, None)
        return {"recovery": last[3] or last[2], "deleted": last[5], "operation": operation, "pod": pod, "at": at}

    def vms(self, start, end):
        """The site's agent VMs between two times. None: no word of Proxmox from that time."""
        rows = self.read["vms"]
        if rows is None or not any(start <= at <= end for _, times in rows for at in times):
            return None
        return {int(name.split("/")[1]) for name, times in rows if int(name.split("/")[1]) in self.band
                and any(start <= at <= end for at in times)}

    def ran(self):
        """The VMs while the agent ran. Empty: this source does not show them, and its silence says nothing."""
        return (self.vms(self.ready, self.running) if self.running else None) or set()

    def lines(self, start, end, *events):
        return [line for line in self.read["log"] or [] if start <= line[0] <= end and line[2] in events]

    def reported(self, start, end):
        """The most VMs that one report of the site's agent has between two times."""
        return max((line[3] for line in self.lines(start, end, "inventory_reported") if isinstance(line[3], int)), default=0)


def verdict(good, bad=False, why=None):
    """The order of every check: `bad` failed, also when it is `good`. Then `good` passed. Neither: it was not read."""
    result = FAILED if bad else PASSED if good else NOT_READ
    return {"result": result, **({"why": why} if why is not None else {})}


def no_vm(run, wrong, cover, edge=0):
    """`wrong`: from when to when no VM of the agents may be there. `cover`: when Proxmox's exporter has to have been read, so that its silence
    counts. It counts only when it showed the VM of the running agent. `edge`: in so many seconds before the end of `wrong` a VM can be from after
    it, by another clock. Such a one is no word, for or against."""
    if None in wrong:
        return verdict(False)
    start, end = wrong
    found, reported = run.vms(start, end - edge) or set(), run.reported(start, end - edge)
    unclear = [sorted(run.vms(end - edge, end) or ()), run.reported(end - edge, end)] if edge else [[], 0]
    read, ran = None not in cover and run.vms(*cover) is not None, run.ran()
    return verdict(read and ran and not any(unclear), found or reported, {
        "vms": sorted(found), "reported": reported, "exporterWasRead": read, "ran": sorted(ran),
        **({"unclear": {"vms": unclear[0], "reported": unclear[1], "clocks": edge}} if any(unclear) else {})})


def pause(run):
    # Up to the look that first shows the agent. The word for a pause is also the one for a site that is not ready, so only a whole turn
    # counts: offered, paused and offered again. Without one the first pause is judged, and what it lacks is not read.
    until = next((at for _, at, _ in run.sites if run.made and at >= run.made), run.head["until"])
    said = [(at, PAUSED in site["newFleetBlockers"]) for _, at, site in run.sites
            if at <= until and (site["availableForNewFleet"] or PAUSED in site["newFleetBlockers"])]
    turns = [(paused, [at for at, _ in group]) for paused, group in itertools.groupby(said, lambda one: one[1])]
    pauses = [(n > 0, n < len(turns) - 1, looks) for n, (paused, looks) in enumerate(turns) if paused]
    pauses = [one for one in pauses if one[0] and one[1]] or pauses[:1]
    shut = [at for *_, looks in pauses for at in looks]
    open_before, open_after = pauses[0][:2] if pauses else (False, False)
    both = any(PAUSED in site["newFleetBlockers"] and site["availableForNewFleet"] for *_, site in run.sites)
    first, last = (shut[0], shut[-1]) if shut else (None, None)
    made = shut and any(fleets for at, fleets in run.fleets if at <= last)
    # One look asks for the fleets first: only the next look says what the pause left.
    after = shut and next((not fleets for at, fleets in run.fleets if at > last), False)
    # Nobody can approve an agent before the last paused look, or before the last one without the agent. Its own VM can be there right after that.
    alone = max((at for at in (run.before, last) if at), default=None)
    return {"offered-before": verdict(open_before),
            "not-offered-while-paused": verdict(shut, both, {"looks": len(shut), "named": PAUSED}),
            "offered-again": verdict(open_after), "no-fleet-made": verdict(after, made),
            "no-vm-made": no_vm(run, (run.head["from"], alone), (first, alone), CLOCKS)}


def create(run):
    agents, watch = {one for _, found in run.agents for one in found}, (run.head["from"], run.head["until"])  # one that was started anew is two
    vms = run.vms(*watch) or set()
    said = {"site": run.fleet["installation"], "template": run.fleet["agents"][0]["template"]} if run.fleet else {}
    # A new agent has the generation 1, and each start anew is one more (relay, server/fleets/acceptance.ts).
    wrong = len(agents) > 1 or any(generation != 1 for *_, generation in agents) or len(vms) > 1 or run.reported(*watch) > 1
    return {"one-agent-on-the-site": verdict(agents, wrong, {**said, "agents": len(agents), "vms": sorted(vms)}), APPROVAL: approval(run)}


def approval(run):
    """What the person read on the page, and when it was approved: beside the site's name in any look, and the looks before and after."""
    if not run.approval:
        return verdict(False)
    said, at = run.approval
    names = {site["name"] for *_, site in run.sites} | ({run.fleet["installation"]} if run.fleet else set())
    wrong = names and said["installation"] not in names or not said["tokenLimit"].startswith(NO_LIMIT)
    return {**verdict(run.before and run.made and run.before - CLOCKS <= at <= run.made + CLOCKS, wrong, said), "source": "a person"}


def ready(run):
    """The hub is looked at now and then: the true time is between two bounds, and only both of them together decide. The longest is from the
    start of the last look without the agent to the end of the first one that says ready. The shortest is from the end of the first look with
    the agent to the start of the last one that shows it waiting. A look without it, or with its end, says nothing of a wait: it can have been
    ready in a look that was not read."""
    if run.made is None:
        return {"ready-in-time": verdict(False, why="no look at the hub shows the agent")}
    early = [(began, state) for began, at, state in run.states if not run.ready or at < run.ready]
    least = max((began - run.made for began, state in early if state in WAITING), default=0)
    most = (run.ready or run.head["until"]) - run.before if run.before else None  # without a look before the agent nobody knows the longest
    # A state that passes ends nothing, but a failed start that somebody repeated is no clean run.
    failed = any(state == "failed" for _, state in early)
    limit = run.head["readySeconds"]
    return {"ready-in-time": verdict(run.ready and most and most <= limit, failed or least > limit, {
        "seconds": [round(max(0, least)), most and round(most)], "limit": limit, **({"state": "failed"} if failed else {})})}


def image(run):
    """The operator's look at the VM while the agent runs. No source that this program reads has the time of the first task."""
    look = run.image
    if not look:
        return {IMAGE: verdict(False)}
    same = compared(look["vmImage"], look["built"], look["approved"])
    # Of this run: its site, the one VM that Proxmox had while the agent ran, and a time at which it was there.
    mine = look["site"] == run.head["site"] and run.ran() == {look["vm"]} and run.before and run.before < look["at"] <= run.running
    return {IMAGE: verdict(same and mine, same is False, {
        **look, "at": utc(look["at"]), **({"says": VOID} if same is False else {}),
        "means": "the operator read the VM's value on the host. That the first task came after this look is the word of the persons"})}


def task(run):
    """How far the Router's counter was seen to rise while the agent ran: from one sample to the next, both read after it was ready and before
    the last look at the running agent, by either clock. A rise before or after that can be of another key, and a counter that fell says nothing
    of a request. Without a rise nothing is said: the page of the Router has the requests of the agent's own key."""
    first, last = (run.ready + CLOCKS, run.running - CLOCKS) if run.running else (1, 0)
    rows = [[n for at, n in row if first <= at <= last] for row in run.read["requests"] or []]
    rose = sum(max(0, b - a) for row in rows for a, b in zip(row, row[1:]))
    return {"local-model-answered": verdict(rose, why={"requests": rose, "of": "every key of this route"})}


def stop(run):
    until, job, said = run.head["until"], run.recovery(), run.read["recovery"] or []
    last = next((state for *_, state in reversed(run.states) if state), None)
    # `stopped` is the end of this life: a start anew is another generation, and that is no state of it.
    again = next((state for _, at, state in run.states if run.stopped and at > run.stopped and state in UP), None)
    bad = again or (last if last in ("failed", "held") else None)
    out = {"hub-has-the-evidence": verdict(run.stopped, bad, {
        "state": bad or ("stopped" if run.stopped else None),
        "means": "the hub says stopped only after the complete evidence of the delete and the revocation of every key"})}
    # Each pod of the site's agent with its first line: a container can start again in any of them, and that is no other pod. A line that names
    # no pod is of any.
    pods, log = {}, run.read["log"] or []
    for at, pod, *_ in log:
        pods.setdefault(pod, at)
    others = {pod: at for pod, at in pods.items() if pod and pod != job.get("pod")}
    third = len({*pods, *(line[6] for line in said)} - {None}) > 2 or len({line[6] for line in said if line[5] is True}) > 1
    early = job.get("pod") and any(at < job["at"] - CLOCKS for at in others.values())  # without its name the old one would be another one
    # The Job gives the pod one second to end, and one that still writes so long after was not deleted. That no other pod is in the log speaks
    # against nothing: the log can have stopped before that one came, and Loki's answer does not say so.
    deleted = job.get("at") and job["deleted"] is True
    stays = deleted and any(pod and pod == job["pod"] and at >= job["at"] + SETTLE_SECONDS for at, pod, *_ in log)
    out["agent-pod-replaced-once"] = verdict(
        deleted and None not in pods and len(others) == 1 and min(others.values()) >= job["at"] and not run.cut("log", "recovery"),
        third or early or stays, {"others": others, "insteadOf": job.get("pod"), "at": job.get("at"), "deleted": job.get("deleted")})
    # The operation that the click on "Stop" queued, as the hub's event names it, beside the one that the Job says it acted on.
    acted = job.get("operation")
    out[RECOVERY] = {**verdict(acted and acted == run.operation and not run.cut("recovery"),
                               run.operation and {line[4] for line in said if line[4]} - {run.operation},
                               {**job, "ofTheStop": run.operation}), "source": "a person"}
    # The agent counts the disks of the whole site and names none. So its reports can speak against this agent's disk, and never for it. The
    # disk stays there after "Remove" too: nothing in Relay deletes it (relay, server/fleets/inventory.ts). Only an agent that is stopped is removed.
    since = run.stopped or run.gone
    reports = run.lines(since, until, "inventory_reported") if since else []
    wrong = [(line[0] - since, {"instances": line[3], "volumes": line[4]}) for line in reports if line[3] or line[4] == 0]
    against = next((one for after, one in wrong if after >= CLOCKS), None)
    after, unclear = wrong[0] if wrong and not against else (0, None)  # by its clock such a report can be from before the stop, when the agent ran
    out[DISK] = verdict(run.stopped and DISK in run.seen and not unclear, against, against or unclear)
    if unclear:
        out[DISK]["notFilled"] = (f"a report of the site's agent has the VM, or no disk, {int(after)} seconds after the first look that has the agent "
                                  f"{'stopped' if run.stopped else 'gone'}. The two clocks can be {CLOCKS} seconds apart, so nobody knows which came "
                                  "first, and no answer of a person replaces that.")
    elif not against:
        out[DISK]["source"] = "a person"
    out["one-delete-sent"] = one_delete(run)
    return out


def one_delete(run):
    """In the whole watch one delete of an agents' VM: of the one that ran, between the last look at the running agent and the first one that
    says stopped. A list without any is no word: it holds the newest fifty of its host. Nor is one that does not say how it ended."""
    if run.tasks is None:
        return verdict(False, why="--tasks")
    start, until = run.head["from"], run.head["until"]
    sent = [[int(t["id"]), t.get("status"), t["starttime"]] for t in run.tasks if t["type"] == "qmdestroy" and str(t["id"]).isdigit()
            and int(t["id"]) in run.band and start <= t["starttime"] <= until]
    ran, shown = run.ran(), run.vms(start, until) or set()
    wrong = len(sent) > 1 or any(status not in ("OK", None) or shown and vm not in shown for vm, status, _ in sent)
    right = run.stopped and [one[:2] for one in sent] == [[vm, "OK"] for vm in ran] and ran
    return verdict(right and run.running - CLOCKS <= sent[0][2] <= run.stopped + CLOCKS, wrong,
                   {"ran": sorted(ran), "shown": sorted(shown), "deletes": sent, "clocks": CLOCKS})


def holders(site):
    """What blocks a start, without what says nothing of the slot. None: a site that gives no count says nothing of it either."""
    return None if site["capacity"] is None else sorted({*site["newFleetBlockers"], *site["firstAgentBlockers"]} - NOT_THE_SLOT)


def remove(run):
    taken = [(began, at, holders(site)) for began, at, site in run.sites if holders(site) is not None]
    before = [names for _, at, names in taken if TAKEN in names and run.made and run.made <= at < (run.gone or run.head["until"])]
    after = [(began, names) for began, at, names in taken if run.gone and at > run.gone]
    # Right after the removal the hub can still name a stop that it waits for. So only a call that began later speaks against the slot.
    left = after[-1][1] if after else []
    late = left and after[-1][0] >= run.gone + SETTLE_SECONDS
    # The last look decides. One that still has the agent can be from before the click on "Remove". When it was missing before that, and is there
    # again, it was not removed.
    out = {"agent-gone": verdict(run.gone, run.back and not run.gone),
           "slot-free": verdict(before and after and not left and not run.missing, late, {
               "before": before[0] if before else None, "after": left if after else None, "missingSeconds": run.missing,
               "means": "what blocks the next start. The hub frees the slot only after the revocation of the Router key"})}
    # No person's word fills this one. What the other two show on a watch that was cut off is right, and for the run it is not enough.
    if run.missing and out["slot-free"]["result"] == NOT_READ:
        out["slot-free"]["notFilled"] = (f"the watch did not reach its end, and no answer of a person replaces that. {run.missing} of the {LOOK_ON} "
                                         "seconds after the removal are missing, up to the last look that read the fleets and found the place free.")
    settled = run.gone and run.gone + SETTLE_SECONDS
    out["no-vm-left"] = no_vm(run, (settled, run.head["until"]), (settled, settled and settled + 4 * STEP))
    return out


def whole(run):
    """Every stop by a signal writes `admission_halted` with the code `stopped` (relay, scripts/vm-agent.ts). In the whole watch there may be one:
    the end of the pod that the Job says it deleted, from its line on that pod on. What ended a pod before that, or without the Job's word,
    nobody says here, and such a run can be right (relay-agent-runtime.md, "Run 2").

    A log whose collection stopped has no alarm either, and Loki's answer does not say that it stopped. So the log itself has to show that it went
    on: with a report that has no VM any more, after the line on the delete that was sent, and not longer before the end of the watch than the
    agent ever rests. A time after `stopped` is no measure: the watch can end before the next report."""
    start, until = run.head["from"], run.head["until"]
    log, job = run.lines(start, until, *ALARMS, "starting"), run.recovery()
    sent = [line[0] for line in run.lines(start, until, "destroy_sent")]
    empty = [line[0] for line in run.lines(until - REPORTS - SETTLE_SECONDS, until, "inventory_reported") if line[3] == 0]
    goes_on = sent and empty and empty[-1] > sent[-1]
    ends = [line for line in log if line[2] == "admission_halted" and line[5] == "stopped"]
    alarms = sorted({line[2] for line in log if line[2] != "starting" and line not in ends})
    at, pod = ends[0][:2] if ends else (None, None)
    named = job.get("pod") if job.get("deleted") is True else None
    again = pod and any(line[2] == "starting" and line[1] == pod and line[0] > at for line in log)  # so it was not its end
    wrong = alarms or len(ends) > 1 or again or pod and named and pod != named
    right = goes_on and not run.cut("log", "recovery") and (not ends or pod and pod == named and at >= job["at"])
    return {"agents-log-has-no-alarm": verdict(right, wrong, {"alarms": alarms, "ended": [line[1] for line in ends], "deletedByTheJob": named,
                                                            "theLogGoesOn": bool(goes_on)})}


ROWS = (("pause", pause), ("create", create), ("ready", ready), ("image", image), ("task", task), ("stop", stop), ("remove", remove),
        ("whole-run", whole))


def judge(run):
    rows = []
    for name, ask in ROWS:
        checks = ask(run)
        checks.update({said: {**verdict(said in run.seen), "source": "a person"} for said, row in SEEN.items()
                       if row == name and said not in checks})
        for said, check in checks.items():
            if said in ANSWERED and said in run.seen and check["result"] == NOT_READ:  # and nothing else: it lifts no `failed`
                check.update(result=PASSED, source="a person")
        for said in BY_HAND.keys() & checks.keys():
            if checks[said]["result"] == NOT_READ and "notFilled" not in checks[said]:
                checks[said]["byHand"] = by_hand(said, run.agent)
        rows.append({"row": name, "result": worst(c["result"] for c in checks.values()), "checks": checks})
    return rows


def by_hand(check, agent):
    """The sentence for the person. `agent`: the key of the agent that it is about, once one was seen."""
    told = f" Then give `--seen {check}` to the record." if check in {*SEEN, *ANSWERED} else ""
    return BY_HAND[check].format(agent=f"`{agent[1]}`" if agent else "of the run") + told


def utc(at):
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat(timespec="seconds")


def worst(results):
    results = list(results)
    return next((r for r in (FAILED, NOT_READ) if r in results), PASSED)


# --- the commands ---

def agent_band():
    """The VMIDs of the site's agent VMs: from the lower end of the band to the holders of their disks."""
    lower = yaml.safe_load((IDENTITY / "identity.yaml").read_text())["vmid"]["agent_band"]["lower"]
    return range(lower, yaml.safe_load((IDENTITY / "site.yaml").read_text())["relay"]["agent_holders_from"])


def offer(site):
    """The hub's word on the site, for the person who waits for it."""
    names = dict.fromkeys(site["newFleetBlockers"] + site["firstAgentBlockers"])
    return "offered" if site["availableForNewFleet"] else f"not offered: {', '.join(names)}"


def clock_ahead(ask, now):
    """How many seconds the clock of this machine is ahead of the one of Prometheus. Half of CLOCKS is the limit. The other half is for what changes
    during the watch, and for the clocks of Loki's lines and of the host, which nobody asks. Prometheus answers between the two times of this machine:
    their middle is compared, and half of what lies between them is unsure. This clock can be set back in between, and then the second time is the
    smaller one."""
    base, limit = where()[0], CLOCKS / 2
    try:
        before = now()
        theirs = float(ask(base, "/api/v1/query", query="time()")[1])
        after = now()
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        raise ValueError(f"do not begin: the time of Prometheus was not read ({type(error).__name__}). Give the same command again") from None
    ahead, unsure = (before + after) / 2 - theirs, abs(after - before) / 2
    if not abs(ahead) + unsure <= limit:  # so that one that is no number does not begin either
        raise ValueError(f"do not begin: the clock of this machine is {apart(ahead)}, give or take {unsure:.1f}, and {limit:g} are the limit. Set it "
                         "through its own time service, and give the same command again")
    return ahead


def apart(ahead):
    return f"{abs(ahead):.1f} seconds {'behind' if round(ahead, 1) < 0 else 'ahead of'} the one of Prometheus"


def watch(a, look=reading, sleep=time.sleep, now=time.time, ask_prometheus=get):
    ahead = clock_ahead(ask_prometheus, now)  # before there is a file: the same command can be given again
    end, asked = now() + a.minutes * 60, []
    # Ctrl-C ends the watch after the look. A call that runs gets it too and takes the admin back; it must not be killed.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: asked.append(1))
    with open(a.out, "x", encoding="utf-8", newline="\n") as out:
        def write(line):
            out.write(json.dumps(line) + "\n")
            out.flush()
        write({"site": a.site, "fleet": a.fleet, "from": now(), "readySeconds": a.ready_seconds, "clockAhead": round(ahead, 1)})
        print("        ", f"The clock of this machine is {apart(ahead)}. That is near enough.", flush=True)
        seen, told, fleet = [], set(), None

        def ask(what, sentence):
            """One sentence for the person, once for each thing that it is about."""
            if what not in told:
                told.add(what)
                print("        ", sentence, flush=True)
        while now() < end and not asked:
            line, stop_now = look(a.site)
            write(line)
            if stop_now:
                print("the operator identity's admin was not confirmed as taken back: read the message above, and run "
                      "relay-operator.py revoke. If it says that the ownership of the Lease was not confirmed, run that only once "
                      "the Lease is free: before that it would take the admin of whoever holds it. The watch has ended.",
                      file=sys.stderr)
                return 1
            fleet = fleet or fleet_id(line["fleets"], a.site, a.fleet)
            mine = {one: state for f in line["fleets"] or [] if f["id"] == fleet for one, state in agents_of(f).items()}
            print(time.strftime("%H:%M:%S"), "fleets not read" if line["fleets"] is None else f"agent: {[*mine.values()] or 'none'}",
                  "site not read" if line["installations"] is None else " ".join(map(offer, line["installations"])), flush=True)
            if any(site["availableForNewFleet"] for site in line["installations"] or []):
                ask("pause", f"The site was seen offered: pause it now, and end the pause only after the second line with `{PAUSED}`.")
            for one, state in mine.items():
                ask((one, IMAGE), "No task yet, before the operator's yes. " + by_hand(IMAGE, one))
                if state == "stopped":
                    ask((one, DISK), by_hand(DISK, one))
            # Two looks after the agent is gone, and time for Proxmox's exporter. Then it looks on until nothing holds the place any more. An agent
            # that is there again is not gone, and the time begins anew.
            if line["fleets"] is not None:
                seen.append((line["fleetsAt"], bool(mine)))
            if not missing(gone_since(seen), [line], a.site):
                return 0
            sleep(a.every)
    return 1


def number(value):
    """A time in seconds, or a count. In Python true and false are numbers too, and its JSON has Infinity and NaN."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e11


def objects(value):
    return isinstance(value, list) and all(isinstance(one, dict) for one in value)


def texts(one, *names):
    return all(isinstance(one.get(name, ""), str) for name in names)


def of_the_watch(head, looks):
    """Whether what `record` uses of --in has the types that the watch writes (relay, packages/contracts: fleets.ts and
    fleet-diagnostics.ts). It is asked before Loki and Prometheus are: a TypeError after it is a fault of this program, and no wrong
    file. A look without `fleets` or `installations` is right: it was not read, and is judged so. Another name that is missing ends
    in a KeyError."""
    if not objects([head, *looks]) or not all(isinstance(head.get(name), str) for name in ("site", "fleet")) \
            or not all(number(head.get(name)) for name in ("from", "readySeconds", "clockAhead")):
        return False
    for look in looks:
        fleets, places = ([] if look.get(key) is None else look[key] for key in ("fleets", "installations"))
        if not (number(look.get("fleetsFrom")) and number(look.get("fleetsAt")) and number(look.get("installationsFrom", 0))
                and number(look.get("installationsAt", 0)) and objects(fleets) and objects(places)):
            return False
        agents = [fleet.get("agents", []) for fleet in fleets]
        if not (all(texts(fleet, "id", "name", "installationId", "installation") for fleet in fleets) and all(map(objects, agents))
                and all(texts(agent, "id", "state", "template") and number(agent.get("generation", 0)) for some in agents for agent in some)
                and all(texts(place, "installationId", "name") for place in places)
                and all(place[name] is None or number(place[name]) for place in places for name in ("capacity", "availableForNewFleet"))
                and all(isinstance(place[name], list) and all(isinstance(one, str) for one in place[name])
                        for place in places for name in ("newFleetBlockers", "firstAgentBlockers"))):
            return False
    return True


def watched(path):
    """(the first line, the looks) of the file that the watch writes."""
    head, *looks = [json.loads(line) for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines()]
    if not looks:
        raise ValueError("the watch has no look at the hub")
    if not of_the_watch(head, looks):
        raise ValueError("--in is not a file of the watch")
    return head, looks


def image_look(a, ask=said_by, now=time.time):
    """The command `image`. Without a VM: the two values that this program reads, before the run begins. With one: all three, before the first
    task of its agent."""
    if len({value is None for value in (a.vm, a.vm_image, a.out)}) > 1:
        raise ValueError("--vm, --vm-image and --out are given together")
    head, looks = watched(a.watched)
    if a.vm is not None and a.vm not in agent_band():
        raise ValueError(f"--vm {a.vm} is no number of an agent's VM")
    sites = [place["name"] for look in looks for place in look.get("installations") or [] if place["installationId"] == head["site"]]
    if not sites:
        raise ValueError("the watch has not read the site yet")
    at, found = now(), images(sites[0], ask)
    for value, what in ((found["built"], "the image that was built (ConfigMap relay-agent-vm-image)"),
                        (found["approved"], f"the image that was approved for {sites[0]} (main {found['main'] or 'not read'})"),
                        *([(a.vm_image, f"the image of VM {a.vm}, as it was given")] if a.out else [])):
        print(value or "not read".ljust(64), what)
    same = compared(found["built"], found["approved"], *([a.vm_image] if a.out else []))
    if not a.out:
        print("equal" if same else "they differ: do not begin" if same is False else "one was not read: do not begin before both are there")
        return 0 if same else 1
    if same is None:
        print("one was not read: give the same command again. Until it says yes the agent gets no task")
        return 1
    # The warning waits for nothing. The yes waits for the file: a task after a look that was not kept is one that no record can prove.
    if not same:
        print(f"THEY DIFFER: {VOID}", flush=True)
    with open(a.out, "x", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps({"site": head["site"], "at": at, "vm": a.vm, "vmImage": a.vm_image, **found}) + "\n")
    if same:
        print("equal: the agent may get its first task")
    return 0 if same else 1


def of_the_image(path):
    """What `image` wrote."""
    look = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if not (isinstance(look, dict) and set(look) == {"site", "at", "vm", "vmImage", "built", "approved", "main"}
            and number(look["at"]) and number(look["vm"]) and look["vmImage"]
            and all(look[name] is None or isinstance(look[name], str) and DIGEST.fullmatch(look[name]) for name in ("vmImage", "built", "approved"))):
        raise ValueError("--image is not a file of `image`")
    return look


def of_the_person(path):
    """(what stands in the file for --approval, the time in it). It holds a person's name, so an error says nothing of what it holds."""
    try:
        said = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        at = datetime.datetime.fromisoformat(re.sub("Z$", "+00:00", said["approvedAt"]))  # Python before 3.11 does not know the Z
        right = at.tzinfo and set(said) == {"approvedBy", "approvedAt", "installation", "tokenLimit"} \
            and all(isinstance(one, str) and one.strip() for one in said.values())
    except (ValueError, KeyError, TypeError):
        right = False
    if not right:
        raise ValueError("--approval needs four texts: approvedBy, approvedAt (a time with its zone), installation, tokenLimit")
    return said, at.timestamp()


def record(a, read=sources):
    head, looks = watched(a.watched)
    head["until"] = max(look[key] for look in looks for key in ("fleetsAt", "installationsAt") if key in look)
    tasks = None
    if a.tasks is not None:
        tasks = json.loads(pathlib.Path(a.tasks).read_text(encoding="utf-8"))
        if not (objects(tasks) and all({"type", "id", "starttime"} <= set(t) and number(t["starttime"]) for t in tasks)):
            raise ValueError("--tasks is not Proxmox's list of tasks")
    look = None if a.image is None else of_the_image(a.image)
    approved = None if a.approval is None else of_the_person(a.approval)
    found = read(head["from"], head["until"], a.route)
    rows = judge(Run(head, looks, found, tasks, a.seen, agent_band(), look, approved, a.stop_operation))
    result = worst(row["result"] for row in rows)
    # Every answer that was given, also one that the sources speak against, and which of them filled a `not read`.
    checks, given = {name: check for row in rows for name, check in row["checks"].items()}, sorted({*a.seen})
    filled = [name for name in given if checks[name]["result"] == PASSED and checks[name].get("source") == "a person"]
    whole_record = {"run": "agent-vm", "site": head["site"], "fleet": head["fleet"], "route": a.route, "from": round(head["from"]),
                    "until": round(head["until"]), "readySeconds": head["readySeconds"], "clockAhead": head["clockAhead"], "looks": len(looks),
                    "unread": found["unread"], "onlyInCi": ONLY_IN_CI, "answers": {"given": given, "filled": filled}, "rows": rows, "verdict": result}
    with open(a.out, "x", encoding="utf-8", newline="\n") as out:
        # `default`: the exact times of the log, as Loki has them, in nanoseconds. As a number a reader could round them.
        out.write(json.dumps(whole_record, indent=1, default=lambda at: str(int(at * 10**9))) + "\n")
    for row in rows:
        short = [f"{name}: {c['result']}" for name, c in row["checks"].items() if c["result"] != PASSED]
        print(f"{row['row']}: {row['result']}" + (f" ({'; '.join(short)})" if short else ""))
        for name, check in row["checks"].items():
            for said in ("notFilled", "byHand"):
                if said in check:
                    print(f"         {name}: {check[said]}")
    print(f"clock: when the watch began, the one of its machine was {apart(head['clockAhead'])}")
    print("verdict:", result)
    return 0 if result == PASSED else 1


def a_digest(text):
    if not DIGEST.fullmatch(text):
        raise argparse.ArgumentTypeError("not 64 hex digits")
    return text


def an_operation(text):
    if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", text):
        raise argparse.ArgumentTypeError("not the id of an operation")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description="The record of the acceptance run of the agent VM.")
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--site", required=True, help="the installation's id")
    w.add_argument("--fleet", required=True, help="the name the new fleet will get")
    w.add_argument("--out", required=True)
    w.add_argument("--minutes", type=int, default=60, help="no look begins later than so many minutes after its start")
    w.add_argument("--every", type=int, default=20, help="seconds to wait after each look")
    w.add_argument("--ready-seconds", type=int, default=READY_SECONDS, help="seconds from the approval until the agent has to be ready")
    i = sub.add_parser("image")
    i.add_argument("--in", dest="watched", required=True, help="the file of the watch, which runs")
    i.add_argument("--vm", type=int, help="the number of the agent's VM")
    i.add_argument("--vm-image", type=a_digest, help="`imageDigest` of the first line of that VM's description, whole")
    i.add_argument("--out")
    r = sub.add_parser("record")
    r.add_argument("--in", dest="watched", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--route", required=True, help="the Router route of the local model")
    r.add_argument("--tasks")
    r.add_argument("--image", help="what `image` wrote")
    r.add_argument("--approval", help="a JSON file: approvedBy, approvedAt, installation, tokenLimit")
    r.add_argument("--stop-operation", type=an_operation, help="`operationId` of the hub's event of the click on \"Stop\"")
    r.add_argument("--seen", action="append", default=[], choices=sorted({*SEEN, *ANSWERED}))
    a = parser.parse_args(argv)
    try:
        return {"watch": watch, "image": image_look, "record": record}[a.command](a)
    except (OSError, ValueError, KeyError, IndexError, RecursionError) as error:  # the last: a file of nothing but brackets
        print(f"relay_agent_trial_check: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
