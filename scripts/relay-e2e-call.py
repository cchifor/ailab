#!/usr/bin/env python3
"""The allowlisted Relay calls of one e2e validation window, as the automation identity `relay-e2e-admin`.

Runs inside a pinned python image (stdlib only), started ONLY by scripts/relay-e2e-window.py, which grants the
identity its Relay admin membership for the window and deletes it, with every session of it, when the window
closes. The password alone grants nothing: the identity holds no membership at rest, and the reaper
(relay-e2e-reaper) deletes any membership it finds while no window holds the Lease `relay-e2e-window`.

    printf '%s\n' "$PASSWORD" | relay-e2e-call.py --username EMAIL OP [ARGS]

OPs (the allowlist; nothing else is reachable). The installation, channel and agent name are pinned here:
    me                                  the signed-in actor (must be admin, under EXPECTED_NAME)
    add-agent CLUSTER --operation-id UUID
                                        POST /api/clusters/INSTALLATION/agents {AGENT_NAME, CHANNEL}, then poll the
                                        installation's start jobs (one session) until that job is running, failed
                                        or cancelled, or --wait-s passes
    revoke-agent CLUSTER WORKER --operation-id UUID
                                        POST /api/clusters/agents/WORKER/revoke (withdraw the grant, then remove the
                                        agent and delete its workspace), then poll the agent list until the row has
                                        deletedAt, or --wait-s passes
    agents CLUSTER                      GET /api/clusters/INSTALLATION/agents (the fields below only)
CLUSTER is a name in INSTALLATIONS; nothing else is accepted.

Unlike relay-admin-call.py (relay-operator), this identity DOES approve a grant: Add agent records the person who
adds it as the approver, and Relay re-checks that approver's CURRENT admin membership at admission, start, runtime
authority and the inference budget. That is why it is a separate identity, why its membership must outlive the
agent, and why it is never relay-operator (docs/runbooks/relay.md, "Operator automation identity").

Login: relay-admin-call.py's flow (Keycloak form, never retried, Relay session in memory only, logout checked).
Output: one JSON object on stdout (IDs, names, states, failure codes; never cookies, keys or tokens).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import time
from pathlib import Path

INSTALLATIONS = {  # the only clusters a window may use (scripts/relay-e2e-window.py --cluster)
    "ailab-k8s-2": "df04a441-05c6-48ce-99bf-24a253efb9bf",
    "ailab-k8s-1": "581e19fb-34f7-4d7a-83a7-bf6d15651311",
}
CHANNEL = "b4f9f5f7-840f-4e62-b6cd-e16c9d46dff1"  # "workspace", the channel the ailab-k8s-1 smoke used
AGENT_NAME = "pw-validate-1"
EXPECTED_NAME = "relay-e2e-admin (automation)"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
JOB_FIELDS = ("jobId", "installationId", "workerId", "grantId", "channelId", "name", "state", "attempt", "slot",
              "failure", "createdAt", "updatedAt", "templateId")
AGENT_FIELDS = ("workerId", "name", "grantId", "slot", "channelId", "state", "authorityWithdrawnAt", "deletedAt",
                "pendingOperationIds")
DONE_JOB = ("running", "failed", "cancelled")
POLL_S = 10


def _admin_call():
    spec = importlib.util.spec_from_file_location("relay_admin_call", Path(__file__).resolve().parent
                                                  / "relay-admin-call.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.EXPECTED_NAME = EXPECTED_NAME  # login() checks /api/auth/me against this name and role admin
    m.UA = "relay-e2e-call/1 (ailab e2e validation window)"
    return m


def pick(o, fields):
    return {k: o.get(k) for k in fields} if isinstance(o, dict) else None


def items(o) -> list:
    """Both list routes answer {"items": [...]} (lifecycle.ts listClusterAgents, listStartJobs)."""
    rows = o.get("items") if isinstance(o, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def find_job(jobs, job_id):
    return next((j for j in items(jobs) if j.get("jobId") == job_id), None)


def find_agent(agents, worker_id):
    return next((a for a in items(agents) if a.get("workerId") == worker_id), None)


def add_agent(c, installation: str, op_id: str, wait_s: int) -> tuple[int, dict]:
    st, job = c.api("POST", f"/api/clusters/{installation}/agents",
                    {"operationId": op_id, "name": AGENT_NAME, "channelId": CHANNEL})
    if st not in (200, 202) or not isinstance(job, dict) or not UUID_RE.match(str(job.get("jobId", ""))):
        return 1, {"op": "add-agent", "status": st, "error": job if isinstance(job, dict) else None}
    out = {"op": "add-agent", "status": st, "replayed": job.get("replayed"), "job": pick(job, JOB_FIELDS)}
    if job.get("installationId") != installation or job.get("name") != AGENT_NAME:
        out["error"] = "the job is not the pinned installation and name"
        return 1, out
    deadline = time.monotonic() + wait_s
    cur = job
    while cur.get("state") not in DONE_JOB and time.monotonic() < deadline:
        time.sleep(POLL_S)
        st, jobs = c.api("GET", f"/api/clusters/{installation}/start-jobs")
        found = find_job(jobs, job["jobId"]) if st == 200 else None
        if found:
            cur = found
    out["job"] = pick(cur, JOB_FIELDS)
    return (0 if cur.get("state") == "running" else 1), out


def revoke_agent(c, installation: str, worker: str, op_id: str, wait_s: int) -> tuple[int, dict]:
    st, view = c.api("POST", f"/api/clusters/agents/{worker}/revoke", {"operationId": op_id})
    out = {"op": "revoke-agent", "status": st, "agent": pick(view, AGENT_FIELDS)}
    if st != 200:
        out["error"] = view if isinstance(view, dict) else None
        return 1, out
    deadline = time.monotonic() + wait_s
    cur = view
    while not (isinstance(cur, dict) and cur.get("deletedAt")) and time.monotonic() < deadline:
        time.sleep(POLL_S)
        st, agents = c.api("GET", f"/api/clusters/{installation}/agents")
        if st == 200:
            cur = find_agent(agents, worker)
            if cur is None:  # no longer listed at all: gone
                out["agent"] = {"workerId": worker, "listed": False}
                return 0, out
    out["agent"] = pick(cur, AGENT_FIELDS)
    return (0 if isinstance(cur, dict) and cur.get("deletedAt") else 1), out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--relay", default="https://relay.chifor.me")
    p.add_argument("--username", required=True)
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("me")
    a0 = sub.add_parser("agents")
    a0.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a1 = sub.add_parser("add-agent")
    a1.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a1.add_argument("--operation-id", required=True)
    a1.add_argument("--wait-s", type=int, default=420)
    a2 = sub.add_parser("revoke-agent")
    a2.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a2.add_argument("worker")
    a2.add_argument("--operation-id", required=True)
    a2.add_argument("--wait-s", type=int, default=300)
    a = p.parse_args()
    for v in (getattr(a, "operation_id", None), getattr(a, "worker", None)):
        if v is not None and not UUID_RE.match(v):
            p.error("IDs must be lowercase UUIDs")
    if not 0 <= getattr(a, "wait_s", 0) <= 900:
        p.error("--wait-s must be 0..900")
    password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        p.error("password expected on stdin")

    m = _admin_call()
    c = m.Client(a.relay)
    rc, out = 1, {"op": a.op}
    try:
        m.login(c, a.username, password)
        password = ""
        if a.op == "me":
            st, me = c.api("GET", "/api/auth/me")
            rc, out = (0 if st == 200 else 1), {"op": "me", "status": st,
                                                "me": pick(me, ("name", "role"))}
        elif a.op == "agents":
            st, agents = c.api("GET", f"/api/clusters/{INSTALLATIONS[a.cluster]}/agents")
            rc, out = (0 if st == 200 else 1), {"op": "agents", "status": st,
                                                "agents": [pick(r, AGENT_FIELDS) for r in items(agents)]}
        elif a.op == "add-agent":
            rc, out = add_agent(c, INSTALLATIONS[a.cluster], a.operation_id, a.wait_s)
        else:
            rc, out = revoke_agent(c, INSTALLATIONS[a.cluster], a.worker, a.operation_id, a.wait_s)
    except m.Fail as e:
        out, rc = {"op": a.op, "error": str(e)}, 2
    finally:
        msg, closed = m.logout(c)
        out["logout"] = msg
        if not closed:
            rc = rc or 4  # the window's DB revoke still deletes the session; the caller must know
        print(json.dumps(out))
    return rc


if __name__ == "__main__":
    sys.exit(main())
