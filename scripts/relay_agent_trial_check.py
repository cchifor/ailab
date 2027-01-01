#!/usr/bin/env python3
"""relay_agent_trial_check.py: the record of the acceptance run of the agent VM (run 2, relay issue 1051).

A person clicks in the product. This program reads beside it and writes one record with one line for each row of the run.
It changes nothing. docs/runbooks/relay-agent-jobs.md, "The record of the run of the agent VM".

    python scripts/relay_agent_trial_check.py watch  --site INSTALLATION_ID --fleet NAME --out NEW_FILE [--minutes N] [--ready-seconds N]
        before the first click until the agent is removed: the hub's fleets, and what it says of the site
    python scripts/relay_agent_trial_check.py record --in FILE --out NEW_FILE --route ROUTE [--tasks FILE] [--seen NAME ...]
        afterwards, as often as needed: reads the logs and the metrics of that time, and judges

WHAT IT READS. The hub, through `relay-operator.py call list-fleets` and `call fleet-readiness`: each gives the automation
identity admin for the one call and takes it back, as every call of that script does. When it cannot confirm that, or did not
take it back because its Lease was not surely its own any more, the watch ends at once. Loki and Prometheus, at the LAN ports the
estate already has: the logs of the site's agent and of the recovery Job, the VMs Proxmox has, the Router's requests. No credential,
and nothing it writes holds one: ids, names, states and the hub's own words about a state, counts and times.

`passed`, `failed` OR `not read`. A row is as good as its worst check, and the run as its worst row. What was not read did not pass.
An absence counts only when the same source showed the thing while it was there. What no source ties together is `not read`, with the
sentence of what a person reads by hand. What only a person sees is said by a person: `--seen NAME`, and the record names that source.
`--tasks` is Proxmox's own list of the deletes: `pvesh get /nodes/NODE/tasks --typefilter qmdestroy --output-format json`.

Exit 0 the run passed (watch: the agent was removed), 1 it did not, 2 a wrong call or file.
"""
import argparse
import itertools
import json
import pathlib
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
READY_SECONDS = 480  # from minute 2 (the approval) to minute 10. Another limit is given to the watch, so before the run begins
SETTLE_SECONDS = 150  # Proxmox's exporter is read every minute, and Proxmox's own list is behind by some seconds
STEP = 30
LOG_LIMIT = 5000  # Loki gives no more in one answer
PASSED, FAILED, NOT_READ = "passed", "failed", "not read"
UP = ("ready", "running")
ENDED = ("failed", "held", "stopped", "stopping", "deleting", "deleted")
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
DISK = "disk-on-its-holder"
# What only a person sees, and the row it belongs to.
SEEN = {"refused-cluster-not-ready": "pause", "approval-names-site-image-no-limit": "create",
        "compose-ran-its-test": "task", "answer-holds-the-change": "task", "only-the-local-model": "task", DISK: "stop"}
# What a person reads where the sources cannot tie two things together. The check is `not read` then, and the record gives the sentence.
BY_HAND = {
    "agent-pod-replaced-once": "Read which pod the Job's line `deleting` names: exactly one pod of the site's agent with another name has "
                               "to have started after it.",
    "recovery-of-this-delete": "Read the hub's event \"Queued an environment lifecycle action\" of the click on \"Stop\", at "
                               "/api/activity/<number of the event>: its `details` have to name the action `destroy` and the Job's operation.",
    DISK: "Before \"Remove\", look in Proxmox: the agent's VM is gone, and the holder whose description has the number of that VM as `at` "
          f"has the disk as `scsi1`. Then give `--seen {DISK}` to the record."}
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
    """One look at the hub, and whether the watch has to end."""
    look, stop = {}, False
    for op, key in ((("list-fleets",), "fleets"), (("fleet-readiness", site), "installations")):
        answer, why, stop = call(*op)
        look[key + "At"] = now()
        look[key] = answer.get(key) if isinstance(answer, dict) else None
        if not isinstance(look[key], list):
            look[key], look[key + "Unread"] = None, why or "no list"
        if stop:
            break
    return look, stop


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


def sources(start, end, route, get=get):
    """The log and the metrics from `start` to `end`. What could not be read is None, and is said."""
    prometheus, _ = where()
    out = {"unread": {}}
    asked = {
        "vms": lambda: [[row["metric"]["id"], [float(at) for at, _ in row["values"]]] for row in get(
            prometheus, "/api/v1/query_range", query='pve_guest_info{job="pve-exporter",id=~"qemu/.*"}',
            start=start, end=end, step=STEP)],
        # The counter itself: how far it rose between two times is computed here, so a reset is seen.
        "requests": lambda: [[[float(at), float(n)] for at, n in row["values"]] for row in get(
            prometheus, "/api/v1/query_range", start=start, end=end, step=STEP,
            query=f'llm_router_requests_total{{job="llm-router",status="complete",route={json.dumps(route)}}}')],
        "log": lambda: lines_of(AGENT_LOG, start, end, "instances", "volumes", "operationId", get=get),
        "recovery": lambda: lines_of(RECOVERY_LOG, start, end, "result", "operation", "deleted", "pod", get=get)}
    for name, ask in asked.items():
        try:
            out[name] = ask()
        except (OSError, ValueError, KeyError, TypeError) as error:
            out[name], out["unread"][name] = None, type(error).__name__
    return out


def lines_of(query, start, end, *names, get):
    return log_lines(get(where()[1], "/loki/api/v1/query_range", query=query, start=int(start * 1e9), end=int(end * 1e9),
                         limit=LOG_LIMIT, direction="forward"), *names)


def log_lines(streams, *names):
    """[time, pod, event, and these fields] of each line, in order. No other field is taken over."""
    lines = []
    if sum(len(stream["values"]) for stream in streams) >= LOG_LIMIT:  # of all streams together: each pod has one
        raise ValueError("more lines than one answer holds")
    for stream in streams:
        for at, text in stream["values"]:
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if isinstance(line, dict) and isinstance(line.get("event"), str):
                lines.append([int(at) / 1e9, stream["stream"].get("pod"), line["event"], *(line.get(name) for name in names)])
    return sorted(lines, key=lambda line: line[0])


def agents_of(fleet):
    """{(fleet, agent, generation): state}. A name is not enough: another fleet can have it later. A start anew is another generation."""
    return {(fleet["id"], one["id"], one["generation"]): one["state"] for one in fleet["agents"]} if fleet else {}


# --- judging ---

class Run:
    """What was read of one run, asked by time."""

    def __init__(self, head, looks, read, tasks, seen, band):
        self.head, self.read, self.tasks, self.seen, self.band = head, read, tasks, seen, band
        self.fleets = [(look["fleetsAt"], self.fleet(look["fleets"])) for look in looks if look.get("fleets") is not None]
        self.sites = [(look["installationsAt"], site) for look in looks for site in look.get("installations") or []
                      if site["installationId"] == head["site"]]
        self.agents = [(at, agents_of(fleet)) for at, fleet in self.fleets]
        # The first one is the agent of the run. What is there beside it or after it is another one, and no state of this one.
        self.agent = next((one for _, found in self.agents for one in found), None)
        states = [(at, found.get(self.agent)) for at, found in self.agents]
        self.states, first = states, next((i for i, (_, state) in enumerate(states) if state), None)
        self.made = None if first is None else states[first][0]
        self.before = states[first - 1][0] if first else None  # the last look without the agent
        self.ready = next((at for at, state in states if state in UP), None)
        self.stopped = next((at for at, state in states if state == "stopped" and self.ready and at > self.ready), None)
        # The last look at the running agent.
        self.running = max((at for at, state in states if state in UP and at < (self.stopped or float("inf"))), default=None)
        # Up to here each look says stopped. What the site's agent reports after that is no word on this stop.
        rest = [(at, state) for at, state in states if self.stopped and at >= self.stopped]
        self.still = max((at for at, _ in itertools.takewhile(lambda one: one[1] == "stopped", rest)), default=None)
        self.gone = next((at for at, found in self.agents if self.made and at > self.made and not found), None)

    def fleet(self, fleets):
        return next((f for f in fleets if f["name"] == self.head["fleet"] and f["installationId"] == self.head["site"]), None)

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
        return (self.vms(self.ready, self.running) if self.ready else None) or set()

    def lines(self, start, end, *events):
        return [line for line in self.read["log"] or [] if start <= line[0] <= end and line[2] in events]


def verdict(good, bad=False, why=None):
    """`good` passed, `bad` failed, neither: it was not read."""
    result = PASSED if good else FAILED if bad else NOT_READ
    return {"result": result, **({"why": why} if why is not None else {})}


def no_vm(run, start, end):
    if not start:
        return verdict(False)
    if not run.ran():
        return verdict(False, why="Proxmox's exporter did not show the VM of the running agent, so its silence says nothing")
    found = run.vms(start, end)
    return verdict(found == set(), bool(found), {"vms": None if found is None else sorted(found)})


def pause(run):
    # Up to the look that first shows the agent. The word for a pause is also the one for a site that is not ready, so only a whole turn
    # counts: offered, paused and offered again. Without one the first pause is judged, and what it lacks is not read.
    until = next((at for at, _ in run.sites if run.made and at >= run.made), run.head["until"])
    said = [(at, PAUSED in site["newFleetBlockers"]) for at, site in run.sites
            if at <= until and (site["availableForNewFleet"] or PAUSED in site["newFleetBlockers"])]
    turns = [(paused, [at for at, _ in group]) for paused, group in itertools.groupby(said, lambda one: one[1])]
    pauses = [(n > 0, n < len(turns) - 1, looks) for n, (paused, looks) in enumerate(turns) if paused]
    pauses = [one for one in pauses if one[0] and one[1]] or pauses[:1]
    shut = [at for *_, looks in pauses for at in looks]
    open_before, open_after = pauses[0][:2] if pauses else (False, False)
    made = bool(shut) and any(fleet for at, fleet in run.fleets if at <= shut[-1])
    # One look asks for the fleets first: only the next look says what the pause left.
    after = next((not fleet for at, fleet in run.fleets if at > shut[-1]), False) if shut else False
    return {"offered-before": verdict(open_before),
            "not-offered-while-paused": verdict(bool(shut), why={"looks": len(shut), "named": PAUSED}),
            "offered-again": verdict(open_after), "no-fleet-made": verdict(after and not made, made),
            "no-vm-made": no_vm(run, shut[0] if shut else None, shut[-1] + STEP if shut else None)}


def create(run):
    fleet = next((fleet for _, fleet in run.fleets if fleet and fleet["agents"]), None)
    agents = len({one for _, found in run.agents for one in found})  # in the whole run, and one that was started anew is two
    said = {"site": fleet["installation"], "template": fleet["agents"][0]["template"]} if fleet else None
    return {"one-agent-on-the-site": verdict(agents == 1, agents > 1, said)}


def ready(run):
    """The hub is looked at now and then: the true time is between two bounds, and only both of them together decide."""
    if run.made is None or run.before is None:
        return {"ready-in-time": verdict(False, why="no look at the hub without the agent, or none with it")}
    not_yet = max((at for at, state in run.states if at < (run.ready or run.head["until"])), default=run.made)
    least, most = max(0, not_yet - run.made), (run.ready or run.head["until"]) - run.before
    states = [state for at, state in run.states if state and (not run.ready or at < run.ready)]
    # A state that passes ends nothing, but a failed start that somebody repeated is no clean run.
    ended = "failed" if "failed" in states else states[-1] if states and not run.ready and states[-1] in ENDED else None
    limit = run.head["readySeconds"]
    return {"ready-in-time": verdict(run.ready and not ended and most <= limit, ended or least > limit,
                                     {"seconds": [round(least), round(most)], "limit": limit, **({"state": ended} if ended else {})})}


def task(run):
    """How far the Router's counter rose while the agent ran. What it read before only says where a row begins."""
    rose = None
    for row in (run.read["requests"] or []) if run.ready else []:
        old = [(at, n) for at, n in row if at < run.ready]
        # Up to the end of the settling time: the Router is read every 30 seconds.
        new = [n for at, n in row if run.ready <= at <= run.running + SETTLE_SECONDS]
        if not new:
            continue
        if old and old[-1][0] < run.ready - 2 * STEP:
            return {"local-model-answered": verdict(False, why="the counter was not read right before the agent was ready")}
        values = [old[-1][1] if old else 0, *new]  # a row that begins while the agent runs began at 0
        rose = (rose or 0) + sum(max(0, b - a) for a, b in zip(values, values[1:]))
    return {"local-model-answered": verdict(rose, rose == 0, {"requests": rose, "of": "every key of this route"})}


def stop(run):
    last = next((state for _, state in reversed(run.states) if state), None)
    bad = last if run.ready and not run.stopped and last in ("failed", "held") else None
    out = {"hub-has-the-evidence": verdict(run.stopped, bad, {
        "state": bad or ("stopped" if run.stopped else None),
        "means": "the hub says stopped only after the complete evidence of the delete and the revocation of every key"})}
    until, job = run.gone or run.head["until"], run.recovery()
    begun = [line[:2] for line in run.lines(run.running, until, "starting")] if run.ready else []
    known = run.ready and run.lines(run.head["from"], run.running, "starting", "inventory_reported", "operation_result")
    # A container that starts again in the pod that the Job named is no replacement.
    others = [at for at, pod in begun if job.get("pod") and pod != job["pod"]]
    # Nothing started, and the Job does not say that it deleted the pod: that is no failed clean-up, there was none to see.
    out["agent-pod-replaced-once"] = verdict(
        len(begun) == len(others) == 1 and others[0] >= job["at"], known and (len(begun) > 1 or job.get("deleted") and not others),
        {"started": [pod for _, pod in begun], "insteadOf": job.get("pod"), "deleted": job.get("deleted")})
    out["recovery-of-this-delete"] = this_delete(run, job)
    # The agent counts the disks of the whole site and names none. So its reports can speak against this agent's disk, and never for it.
    reports = run.lines(run.stopped, run.still, "inventory_reported") if run.stopped else []
    against = next(({"instances": line[3], "volumes": line[4]} for line in reports if line[3] or line[4] == 0), None)
    out[DISK] = verdict(run.stopped and DISK in run.seen and not against, against, against)
    if not against:
        out[DISK]["source"] = "a person"
    out["one-delete-sent"] = one_delete(run)
    return out


def this_delete(run, job):
    """Whether the Job's operation was the remove of this agent's VM. The Job names only a delete that was sent, and the agent's line of a
    result names neither its kind nor a VM. So it has to be the only operation from the last look at the running agent to the first one that
    says stopped, with its result, while the hub had this agent alone and Proxmox one VM. Anything else is not read, and never wrong."""
    lines = run.lines(run.running, run.stopped, "destroy_sent", "operation_result") if run.stopped else []
    done = {line[5] for line in lines if line[2] == "operation_result"}
    vms = (run.vms(run.made, run.stopped) if run.stopped else None) or set()
    alone = all([*found] == [run.agent] for at, found in run.agents if run.stopped and run.made <= at <= run.stopped)
    tied = job.get("operation") and {line[5] for line in lines} == done == {job["operation"]} and alone and len(vms) == 1
    return verdict(tied, why={**job, "operations": sorted({str(line[5]) for line in lines}), "vms": sorted(vms)})


def one_delete(run):
    if run.tasks is None or not run.ran():
        return verdict(False, why="--tasks" if run.tasks is None else "the VM of the running agent is not known")
    sent = [t for t in run.tasks if t["type"] == "qmdestroy" and str(t["id"]).isdigit() and int(t["id"]) in run.band
            and run.ready <= t["starttime"] <= run.head["until"]]
    right = sorted(int(t["id"]) for t in sent) == sorted(run.ran()) and all(t.get("status") == "OK" for t in sent)
    return verdict(right, not right, {"vms": sorted(run.ran()), "deletes": [[int(t["id"]), t.get("status")] for t in sent]})


def remove(run):
    # What blocks a start, without what says nothing of the slot. A site that gives no count says nothing of it either.
    taken = [(at, sorted({*site["newFleetBlockers"], *site["firstAgentBlockers"]} - NOT_THE_SLOT)) for at, site in run.sites
             if site["capacity"] is not None]
    before = [names for at, names in taken if TAKEN in names and run.made and run.made <= at < (run.gone or run.head["until"])]
    after = [names for at, names in taken if run.gone and at > run.gone]
    out = {"agent-gone": verdict(run.gone, run.made and not run.gone),
           "slot-free": verdict(before and after and not after[-1], after and after[-1], {
               "before": before[0] if before else None, "after": after[-1] if after else None,
               "means": "what blocks the next start. The hub frees the slot only after the revocation of the Router key"})}
    settled = run.gone and run.gone + SETTLE_SECONDS
    out["no-vm-left"] = no_vm(run, settled, settled and settled + 4 * STEP)
    return out


def whole(run):
    log = run.read["log"]
    alarms = sorted({line[2] for line in run.lines(run.head["from"], run.head["until"], *ALARMS)})
    return {"agents-log-has-no-alarm": verdict(log and not alarms, alarms, alarms or None)}


ROWS = (("pause", pause), ("create", create), ("ready", ready), ("task", task), ("stop", stop), ("remove", remove),
        ("whole-run", whole))


def judge(run):
    rows = []
    for name, ask in ROWS:
        checks = ask(run)
        checks.update({said: {**verdict(said in run.seen), "source": "a person"} for said, row in SEEN.items()
                       if row == name and said not in checks})
        for said in BY_HAND.keys() & checks.keys():
            if checks[said]["result"] == NOT_READ:
                checks[said]["byHand"] = BY_HAND[said]
        rows.append({"row": name, "result": worst(c["result"] for c in checks.values()), "checks": checks})
    return rows


def worst(results):
    results = list(results)
    return next((r for r in (FAILED, NOT_READ) if r in results), PASSED)


# --- the two commands ---

def agent_band():
    """The VMIDs of the site's agent VMs: from the lower end of the band to the holders of their disks."""
    lower = yaml.safe_load((IDENTITY / "identity.yaml").read_text())["vmid"]["agent_band"]["lower"]
    return range(lower, yaml.safe_load((IDENTITY / "site.yaml").read_text())["relay"]["agent_holders_from"])


def offer(site):
    """The hub's word on the site, for the person who waits for it."""
    names = dict.fromkeys(site["newFleetBlockers"] + site["firstAgentBlockers"])
    return "offered" if site["availableForNewFleet"] else f"not offered: {', '.join(names)}"


def watch(a, look=reading, sleep=time.sleep, now=time.time):
    end, asked = now() + a.minutes * 60, []
    # Ctrl-C ends the watch after the look. A call that runs gets it too and takes the admin back; it must not be killed.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: asked.append(1))
    with open(a.out, "x", encoding="utf-8", newline="\n") as out:
        def write(line):
            out.write(json.dumps(line) + "\n")
            out.flush()
        write({"site": a.site, "fleet": a.fleet, "from": now(), "readySeconds": a.ready_seconds})
        there, gone, told = 0, 0, set()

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
            mine = {one: state for f in line["fleets"] or [] if f["name"] == a.fleet and f["installationId"] == a.site
                    for one, state in agents_of(f).items()}
            print(time.strftime("%H:%M:%S"), "fleets not read" if line["fleets"] is None else f"agent: {[*mine.values()] or 'none'}",
                  "site not read" if line["installations"] is None else " ".join(map(offer, line["installations"])), flush=True)
            if any(site["availableForNewFleet"] for site in line["installations"] or []):
                ask("pause", f"The site was seen offered: pause it now, and end the pause only after a line with `{PAUSED}`.")
            for one, state in mine.items():
                if state == "stopped":
                    ask(one, BY_HAND[DISK])
            there = there or bool(mine)
            # Two looks after the agent is gone, and time for Proxmox's exporter.
            gone = gone or (now() if there and line["fleets"] is not None and not mine else 0)
            if gone and now() > gone + SETTLE_SECONDS + 5 * STEP:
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
            or not all(number(head.get(name)) for name in ("from", "readySeconds")):
        return False
    for look in looks:
        fleets, places = ([] if look.get(key) is None else look[key] for key in ("fleets", "installations"))
        if not (number(look.get("fleetsAt")) and number(look.get("installationsAt", 0)) and objects(fleets) and objects(places)):
            return False
        agents = [fleet.get("agents", []) for fleet in fleets]
        if not (all(texts(fleet, "id", "name", "installationId", "installation") for fleet in fleets) and all(map(objects, agents))
                and all(texts(agent, "id", "state", "template") and number(agent.get("generation", 0)) for some in agents for agent in some)
                and all(texts(place, "installationId") for place in places)
                and all(place[name] is None or number(place[name]) for place in places for name in ("capacity", "availableForNewFleet"))
                and all(isinstance(place[name], list) and all(isinstance(one, str) for one in place[name])
                        for place in places for name in ("newFleetBlockers", "firstAgentBlockers"))):
            return False
    return True


def record(a, read=sources):
    lines = [json.loads(line) for line in pathlib.Path(a.watched).read_text(encoding="utf-8").splitlines()]
    head, looks = lines[0], lines[1:]
    if not looks:
        raise ValueError("the watch has no look at the hub")
    if not of_the_watch(head, looks):
        raise ValueError("--in is not a file of the watch")
    head["until"] = max(look[key] for look in looks for key in ("fleetsAt", "installationsAt") if key in look)
    tasks = None
    if a.tasks is not None:
        tasks = json.loads(pathlib.Path(a.tasks).read_text(encoding="utf-8"))
        if not (objects(tasks) and all({"type", "id", "starttime"} <= set(t) and number(t["starttime"]) for t in tasks)):
            raise ValueError("--tasks is not Proxmox's list of tasks")
    found = read(head["from"], head["until"], a.route)
    rows = judge(Run(head, looks, found, tasks, a.seen, agent_band()))
    result = worst(row["result"] for row in rows)
    whole_record = {"run": "agent-vm", "site": head["site"], "fleet": head["fleet"], "route": a.route, "from": round(head["from"]),
                    "until": round(head["until"]), "readySeconds": head["readySeconds"], "looks": len(looks), "unread": found["unread"],
                    "onlyInCi": ONLY_IN_CI, "rows": rows, "verdict": result}
    with open(a.out, "x", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(whole_record, indent=1) + "\n")
    for row in rows:
        short = [f"{name}: {c['result']}" for name, c in row["checks"].items() if c["result"] != PASSED]
        print(f"{row['row']}: {row['result']}" + (f" ({'; '.join(short)})" if short else ""))
        for name, check in row["checks"].items():
            if "byHand" in check:
                print(f"         {name}: {check['byHand']}")
    print("verdict:", result)
    return 0 if result == PASSED else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="The record of the acceptance run of the agent VM.")
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--site", required=True, help="the installation's id")
    w.add_argument("--fleet", required=True, help="the name the new fleet will get")
    w.add_argument("--out", required=True)
    w.add_argument("--minutes", type=int, default=40)
    w.add_argument("--every", type=int, default=20, help="seconds between two looks")
    w.add_argument("--ready-seconds", type=int, default=READY_SECONDS, help="seconds from the approval until the agent has to be ready")
    r = sub.add_parser("record")
    r.add_argument("--in", dest="watched", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--route", required=True, help="the Router route of the local model")
    r.add_argument("--tasks")
    r.add_argument("--seen", action="append", default=[], choices=sorted(SEEN))
    a = parser.parse_args(argv)
    try:
        return {"watch": watch, "record": record}[a.command](a)
    except (OSError, ValueError, KeyError, IndexError, RecursionError) as error:  # the last: a file of nothing but brackets
        print(f"relay_agent_trial_check: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
