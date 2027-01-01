#!/usr/bin/env python3
"""relay_agent_recovery.py: replace the VM agent once, between its delete of a VM and its evidence for it.

VM-per-agent provider (relay issue 1051), run 2. docs/runbooks/relay-agent-runtime.md, "Run 2". The run has to show that a new VM
agent finishes a delete that the one before it has sent, and sends no second one. The moment is too short for a person: it begins
when Proxmox has accepted the delete, which the agent logs as `destroy_sent`, and ends with its evidence.

THE EVIDENCE is the line `operation_result` of this operation with the `outcome` `succeeded`, and nothing else: the VM is gone. The same
operation can have other ends before and after `destroy_sent`. The deletion of the pod can make one itself: when the stop signal comes in
the pause between two reads, the agent can write `unknown` with the code `executor-fault` before it exits. And the agent gets a delete for
thirty seconds at a time: when they are over it can write `unknown` with the code `offer-expired`, and goes on with the next offer. `failed`
and `refused` do not say that the VM is gone either (relay, packages/vm-agent/README.md). So none of these keeps the pod, and none makes a
miss of a hit.

WHAT IT DOES, ONCE. It follows the log of the agent's pod from its own start on. At the first `destroy_sent` it asks for that pod's
deletion, by name AND uid, with a grace of one second, and never for another one. The Deployment starts the replacement. The line
`deleting` comes before the request, with the pod and the operation: a Job that is stopped there has said what it was about to send.

ONE RECORD at the end, as a JSON line `recovery` with a `result`:
    hit          the pod went before its evidence was there. It does not say that the delete was sent once: the check `one-delete-sent`
                 of scripts/relay_agent_trial_check.py does
    missed       the evidence came first, the pod had gone without this Job, or the time was over between the line and the deletion.
                 `deleted` says whether the Job's deletion was taken
    no line      the time was over and the line did not come. No pod was deleted
THE LINE CAN BE MISSING ALTHOUGH A DELETE WAS SENT: when an agent ends between its declaration of a delete and the delete, the next one
sends it and writes no line. So `no line` says nothing about the VM, which is the agent's alone.
`whole_log: false` says that the pod's log broke off after the deletion, so its last line may be missing here. A miss is no fault of
the run: Relay accepts a replacement at any moment, and its own tests hold the exact ones.

Exit: 0 with a record, 2 a setting, a right or an answer of the API. The agent's log that cannot be read after the line is such a fault:
it is no evidence, and no pod is deleted. Nothing of the agent's log is repeated but the operation's id, and never the token. Standard
library only.
"""
import datetime
import http.client
import json
import os
import re
import ssl
import sys
import time

NAMESPACE, NAME, CONTAINER = "relay-vm-agent", "relay-vm-agent", "agent"
PODS = f"/api/v1/namespaces/{NAMESPACE}/pods"
IDENTITY = "/var/run/secrets/kubernetes.io/serviceaccount"
LIMIT = 6 * 3600  # seconds; activeDeadlineSeconds of the Job is a little more
QUIET = 60  # seconds without a line, and the log is opened anew
TRIES = 3  # how often the whole log is asked for after the line, a second apart
MAX_LINE = 64 * 1024
OPERATION = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
BROKEN = (OSError, http.client.HTTPException)


class Refusal(Exception):
    """A setting or an answer this script does not act on. The text is this script's own."""


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


class Api:
    """The Kubernetes API, as this pod's ServiceAccount: verified TLS. The answer is (status, response), read by the caller."""

    def __init__(self, host, port, identity=IDENTITY):
        self.host, self.port, self.identity = host, int(port), identity

    def __call__(self, method, path, body=None):
        with open(os.path.join(self.identity, "token"), encoding="utf-8") as handle:
            headers = {"Authorization": "Bearer " + handle.read().strip()}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=QUIET, context=ssl.create_default_context(
            cafile=os.path.join(self.identity, "ca.crt")))
        connection.request(method, path, body=None if body is None else json.dumps(body).encode("utf-8"), headers=headers)
        response = connection.getresponse()
        if response.status in (401, 403):
            raise Refusal(f"the API answered HTTP {response.status} to {method}")
        return response.status, response


def running(api):
    """(name, uid) of the agent's one pod, or None while there is none that runs, or more than one."""
    status, response = api("GET", f"{PODS}?labelSelector=app.kubernetes.io%2Fname%3D{NAME}")
    if status != 200:
        return None
    pods = [pod["metadata"] for pod in json.loads(response.read())["items"]
            if pod["status"].get("phase") == "Running" and "deletionTimestamp" not in pod["metadata"]]
    return (pods[0]["name"], pods[0]["uid"]) if len(pods) == 1 else None


def said(response):
    """(event, operation id, outcome or None) for each line of the agent's log, or three times None for one without the first two."""
    while line := response.readline(MAX_LINE):
        try:
            found = json.loads(line)
            event, operation, outcome = found["event"], found["operationId"], found.get("outcome")
        except (ValueError, KeyError, TypeError):
            event = operation = outcome = None
        yield (event, operation, outcome) if isinstance(operation, str) and OPERATION.fullmatch(operation) else (None, None, None)


def ended(lines, operation):
    return any(line == ("operation_result", operation, "succeeded") for line in lines)


def too_late(api, log, operation, sleep):
    """Whether the evidence is in the log by now, which is read to its end, or the log is gone, and the pod with it. Any other answer says
    neither, so the log is asked for again, and in the end nothing is deleted."""
    for _ in range(TRIES):
        try:
            status, response = api("GET", log)
            if status == 404:
                return True
            if status == 200:
                return ended(said(response), operation)
            why = f"HTTP {status}"
        except BROKEN:
            why = "no answer, or one that broke off"
        sleep(1)
    raise Refusal(f"the agent's log could not be read after destroy_sent, {TRIES} times, at last: {why}. No pod was deleted")


def replace(api, name, uid, log, lines, operation, sleep, over):
    """The one deletion, unless the time is OVER by then: the log is read again before it. -> what the record says of it."""
    if too_late(api, log, operation, sleep):
        return {"result": "missed", "deleted": False}
    emit("deleting", pod=name, uid=uid, operation=operation)
    if over():  # asked last, because the line takes its time too
        return {"result": "missed", "deleted": False}
    try:
        status, _ = api("DELETE", f"{PODS}/{name}", {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 1,
                                                     "preconditions": {"uid": uid}})
    except BROKEN:
        raise Refusal("the deletion was sent and got no answer") from None  # and it is not sent again
    if status in (404, 409):  # something else took the pod away: this uid is not there any more
        return {"result": "missed", "deleted": False}
    if status not in (200, 202):
        raise Refusal(f"the API answered HTTP {status} to the deletion")
    late, whole = False, True
    try:
        late = ended(lines, operation)  # what the pod still wrote before it ended
    except BROKEN:
        whole = False
    return {"result": "missed" if late else "hit", "deleted": True, "whole_log": whole}


def watch(api, limit=LIMIT, clock=time.monotonic, sleep=time.sleep, now=None):
    since = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end, followed = clock() + limit, None

    def over():
        return clock() >= end

    while not over():
        try:
            pod = running(api)
            if pod:
                name, uid = pod
                log = f"{PODS}/{name}/log?container={CONTAINER}&sinceTime={since}"
                status, response = api("GET", log + "&follow=true")
                if status == 200:
                    if followed != uid:
                        emit("following", pod=name, uid=uid)
                        followed = uid
                    lines = said(response)
                    for event, operation, _ in lines:
                        if over():
                            break
                        if event == "destroy_sent":
                            return {"pod": name, "uid": uid, "operation": operation,
                                    **replace(api, name, uid, log, lines, operation, sleep, over)}
        except TimeoutError:
            continue  # a quiet agent: open its log again at once, from the same second on
        except BROKEN:
            pass
        sleep(1)
    return {"result": "no line", "deleted": False, "reason": "the line destroy_sent did not come in time"}


def main(environ=None, api=None, **times):
    environ = os.environ if environ is None else environ
    try:
        host, port = environ.get("KUBERNETES_SERVICE_HOST", ""), environ.get("KUBERNETES_SERVICE_PORT", "")
        if api is None and not (host and port.isdigit()):
            raise Refusal("there is no address of the API")
        emit("recovery", **watch(api or Api(host, port), **times))
        return 0
    except Refusal as error:
        emit("refused", reason=str(error))
    except (OSError, ValueError, KeyError, TypeError) as error:
        emit("refused", reason=f"unexpected {type(error).__name__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
