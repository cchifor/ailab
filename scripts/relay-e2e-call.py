#!/usr/bin/env python3
"""The allowlisted Relay calls of one e2e validation window, as the automation identity `relay-e2e-admin`.

Runs inside a pinned python image (stdlib only), started ONLY by scripts/relay-e2e-window.py, which grants the
identity its Relay admin membership for the window and deletes it, with every session of it, when the window
closes. The password alone grants nothing: the identity holds no membership at rest, and the reaper
(relay-e2e-reaper) deletes any membership it finds while no window holds the Lease `relay-e2e-window`.

    printf '%s\n' "$PASSWORD" | relay-e2e-call.py --username EMAIL OP [ARGS]

OPs (the allowlist; nothing else is reachable). The installation, channel and agent name are pinned here:
    me                                  the signed-in actor (must be admin, under EXPECTED_NAME)
    add-agent CLUSTER --operation-id UUID [--slot N]
                                        POST /api/clusters/INSTALLATION/agents {AGENT_NAME, CHANNEL}, then poll the
                                        installation's start jobs (one session) until that job is running, failed
                                        or cancelled, or --wait-s passes. With --slot N (1..4) the agent is
                                        pw-web-sNN in the agent slot relay-<inst8>-sNN (renderer 6, slot access)
    slot-access CLUSTER N PRESET --operation-id UUID
                                        PUT .../slots/relay-<inst8>-sNN/search {enabled}, then .../egress
                                        {mode, hosts}: one of SLOT_PRESETS, nothing else (the tool must then apply the
                                        new definition: `relay-connector cluster verify --apply`)
    slot-state CLUSTER                  GET .../slot-egress and .../search (the fields below only)
    revoke-agent CLUSTER WORKER --operation-id UUID
                                        POST /api/clusters/agents/WORKER/revoke (withdraw the grant, then remove the
                                        agent and delete its workspace); the window confirms the deletion from the
                                        database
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
import uuid
from pathlib import Path

INSTALLATIONS = {  # the only clusters a window may use (scripts/relay-e2e-window.py --cluster)
    "ailab-k8s-3": "bb258def-09c2-43fd-a206-55f01b21577c",  # paired 2026-12-11 on v0.20.1: the first with the fixed runtime
    "ailab-k8s-4": "cc741145-f21b-4254-bda5-a901a23fff55",  # paired 2026-12-12 on v0.21.0: renderer 6, per-slot access
}
# What a window may set on an agent slot (renderer 6; relay server/workers/clusters/egress.ts, search.ts): the v0.21.0
# per-slot validation's three, and Relay only, the owner's default, to reset them afterwards.
SLOT_PRESETS = {
    "relay-only": {"mode": "relay", "hosts": [], "search": False},
    "web-full": {"mode": "internet", "hosts": [], "search": True},
    "web-listed": {"mode": "listed", "hosts": ["*.wikipedia.org", "hnrss.org"], "search": False},
}
AGENT_SLOTS = range(1, 5)  # s01..s04; s00 is the canary slot
CHANNEL = "b4f9f5f7-840f-4e62-b6cd-e16c9d46dff1"  # "workspace", the channel the ailab-k8s-1 smoke used
AGENT_NAME = "pw-validate-1"
EXPECTED_NAME = "relay-e2e-admin (automation)"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
JOB_FIELDS = ("jobId", "installationId", "workerId", "grantId", "channelId", "name", "state", "attempt", "slot",
              "requestedSlot", "failure", "createdAt", "updatedAt", "templateId")
SLOT_FIELDS = ("slot", "mode", "hosts", "checkPending")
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


def slot_name(installation: str, n: int) -> str:
    """The namespace-named agent slot N of an installation (relay-<inst8>-sNN), the name the slot routes take."""
    if n not in AGENT_SLOTS:
        raise ValueError(f"agent slot {n} is not one of {list(AGENT_SLOTS)}")
    return f"relay-{installation[:8]}-s{n:02d}"


def add_agent(c, installation: str, op_id: str, wait_s: int, slot: int | None = None) -> tuple[int, dict]:
    name = AGENT_NAME if slot is None else f"pw-web-s{slot:02d}"
    body = {"operationId": op_id, "name": name, "channelId": CHANNEL}
    if slot is not None:
        body["slot"] = slot_name(installation, slot)
    st, job = c.api("POST", f"/api/clusters/{installation}/agents", body)
    if st not in (200, 202) or not isinstance(job, dict) or not UUID_RE.match(str(job.get("jobId", ""))):
        return 1, {"op": "add-agent", "status": st, "error": job if isinstance(job, dict) else None}
    out = {"op": "add-agent", "status": st, "replayed": job.get("replayed"), "job": pick(job, JOB_FIELDS)}
    if job.get("installationId") != installation or job.get("name") != name or \
            (slot is not None and job.get("requestedSlot") != body["slot"]):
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


def slot_access(c, installation: str, n: int, preset: str, op_id: str) -> tuple[int, dict]:
    """Search first, then egress: two requests, each with its own operation id derived from the one given. Search
    first because the hub records every search edit (a no-op too) with its slot, so its operation log is a complete
    record of the slots this tool touched: relay-e2e-window.py close resets from it. A refused search edit changes
    nothing; a refused egress edit after it leaves the slot half set (searchApplied): run the same preset again."""
    slot, want = slot_name(installation, n), SLOT_PRESETS[preset]
    base = uuid.UUID(op_id)
    st1, s = c.api("PUT", f"/api/clusters/{installation}/slots/{slot}/search",
                   {"operationId": str(uuid.uuid5(base, "search")), "enabled": want["search"]})
    out = {"op": "slot-access", "slot": slot, "preset": preset, "searchStatus": st1}
    if st1 != 200:
        out["error"] = s if isinstance(s, dict) else None
        return 1, out
    st2, e = c.api("PUT", f"/api/clusters/{installation}/slots/{slot}/egress",
                   {"operationId": str(uuid.uuid5(base, "egress")), "mode": want["mode"], "hosts": want["hosts"]})
    out["egressStatus"] = st2
    if st2 != 200:
        out.update(searchApplied=True, error=e if isinstance(e, dict) else None)
        return 1, out
    return 0, out


def slot_state(c, installation: str) -> tuple[int, dict]:
    st1, e = c.api("GET", f"/api/clusters/{installation}/slot-egress")
    st2, s = c.api("GET", f"/api/clusters/{installation}/search")
    ok = st1 == 200 and st2 == 200 and isinstance(e, dict) and isinstance(s, dict)
    out = {"op": "slot-state", "status": [st1, st2]}
    if ok:
        search = {r.get("slot"): r.get("enabled") for r in s.get("slots") or [] if isinstance(r, dict)}
        out.update({"applied": e.get("applied"), "perSlot": e.get("perSlot"),
                    "definitionRevision": e.get("definitionRevision"),
                    "publicSuffixListAvailable": (e.get("publicSuffixList") or {}).get("available"),
                    "searchConfigured": s.get("configured"),
                    "slots": [dict(pick(r, SLOT_FIELDS), search=search.get(r.get("slot")))
                              for r in e.get("slots") or [] if isinstance(r, dict)]})
    return (0 if ok else 1), out


def revoke_agent(c, worker: str, op_id: str) -> tuple[int, dict]:
    """Only the POST. The caller (relay-e2e-window.py) confirms the teardown from the database: the agent list is
    capped at 200 rows, so a worker missing from it proves nothing."""
    st, view = c.api("POST", f"/api/clusters/agents/{worker}/revoke", {"operationId": op_id})
    out = {"op": "revoke-agent", "status": st, "agent": pick(view, AGENT_FIELDS)}
    if st != 200:
        out["error"] = view if isinstance(view, dict) else None
        return 1, out
    if not isinstance(view, dict) or view.get("workerId") != worker:
        out["error"] = "the answer is not this agent"
        return 1, out
    return 0, out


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
    a1.add_argument("--slot", type=int, choices=list(AGENT_SLOTS))
    a3 = sub.add_parser("slot-access")
    a3.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a3.add_argument("slot", type=int, choices=list(AGENT_SLOTS))
    a3.add_argument("preset", choices=sorted(SLOT_PRESETS))
    a3.add_argument("--operation-id", required=True)
    a4 = sub.add_parser("slot-state")
    a4.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a2 = sub.add_parser("revoke-agent")
    a2.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a2.add_argument("worker")
    a2.add_argument("--operation-id", required=True)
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
            rc, out = add_agent(c, INSTALLATIONS[a.cluster], a.operation_id, a.wait_s, a.slot)
        elif a.op == "slot-access":
            rc, out = slot_access(c, INSTALLATIONS[a.cluster], a.slot, a.preset, a.operation_id)
        elif a.op == "slot-state":
            rc, out = slot_state(c, INSTALLATIONS[a.cluster])
        else:
            rc, out = revoke_agent(c, a.worker, a.operation_id)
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
