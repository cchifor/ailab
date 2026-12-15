#!/usr/bin/env python3
"""The allowlisted Relay calls of one e2e validation window, as the automation identity `relay-e2e-admin`.

Runs inside a pinned python image (stdlib only), started ONLY by scripts/relay-e2e-window.py, which grants the
identity its Relay admin membership for the window and deletes it, with every session of it, when the window
closes. The password alone grants nothing: the identity holds no membership at rest, and the reaper
(relay-e2e-reaper) deletes any membership it finds while no window holds the Lease `relay-e2e-window`.

    printf '%s\n' "$PASSWORD" | relay-e2e-call.py --username EMAIL OP [ARGS]

OPs (the allowlist; nothing else is reachable). The installation, channel and agent name are pinned here:
    me                                  the signed-in actor (must be admin, under EXPECTED_NAME)
    add-agent CLUSTER --operation-id UUID [--slot N] [--restore-from WORKER]
                                        POST /api/clusters/INSTALLATION/agents {AGENT_NAME, CHANNEL}, then poll the
                                        installation's start jobs (one session) until that job is running, failed
                                        or cancelled, or --wait-s passes. With --slot N (1..4) the agent is
                                        pw-web-sNN in the agent slot relay-<inst8>-sNN (renderer 6, slot access).
                                        With --restore-from WORKER (a UUID: an ENDED agent of this installation) the
                                        body also carries restoreFrom {workerId}: Relay's "Continue in a new agent"
                                        (B2), the same POST. The hub refuses with 409 restore_source_running,
                                        restore_source_starting, restore_nothing_saved or 404 restore_source_not_found;
                                        the output then has failureCode (rc 1) and NOTHING is retried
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
    revise-preview CLUSTER [--release current|keep|applied] [--max-lifetime-s N]
                                        GET .../revision (writes nothing): the safe summary of the preview
    revise CLUSTER --operation-id UUID --release current --expect-version X.Y.Z [--max-lifetime-s N]
                                        GET the preview, REFUSE (rc 1, no POST) when it lists a blocking refusal or its
                                        target agent and runtime role versions are not vX.Y.Z, else POST .../revision with exactly the
                                        preview's target and four digests (Relay Phase 0b revise: a definition
                                        revision, e.g. a release migration; the tool must then apply the new bundle:
                                        `relay-connector cluster verify --apply`)
    saved-work CLUSTER                  GET /api/clusters/environments/INSTALLATION/saved-work (admin; v0.22.2
                                        server/workers/clusters/agent-archives/admin.ts): per source agent its worker id,
                                        name, running flag and sessions (state active/ended, times), per ready archive
                                        its id, reason, capture time and sizes, and its git repository's size and push
                                        times. Ids, names, states, times and sizes only: never a download URL, token
                                        or file content (the git bundle download is not reachable from here; one
                                        archive is, through download-archive only)
    download-archive CLUSTER ARCHIVE --tar-sha256 HEX --until EPOCH
                                        ONE ready archive that saved-work lists for the pinned installation (else
                                        nothing is requested): GET /api/clusters/agents/WORKER/archives/ARCHIVE/download
                                        (admin; v0.23.0 agent-archives/admin.ts), streamed in 1 MiB reads into
                                        OUT_DIR/DOWNLOAD_PART (created O_EXCL, 0600; the caller mounts a fresh empty
                                        directory there). The hub sends the sealed .tar.gz (application/gzip,
                                        Content-Length = storedBytes) and no digest; its row's stream_sha256 is the
                                        sha256 of the uncompressed tar, so the stream is inflated as it arrives and
                                        checked against storedBytes, streamBytes and HEX (the caller reads it from the
                                        row). EPOCH is the absolute time the transfer must end by (the caller derives
                                        it from the window's deadline); a SIGALRM ends it there even mid-read, and
                                        each socket wait is capped at the time left. With less than
                                        DOWNLOAD_MIN_START_S left after sign-in and the listing nothing is requested.
                                        Any failure deletes the file. Output: ids, byte counts, the file's sha256 and
                                        the outcome; never the URL, a cookie or content
    stop-agent CLUSTER WORKER --operation-id UUID [--wait-s N]
                                        POST /api/clusters/agents/WORKER/stop {operationId}: the console's
                                        Agents > More > Stop (v0.22.2 web/src/clusters/clusters-api.ts clusterAgentAction
                                        -> server/workers/clusters/routes.ts "stop" -> lifecycle.ts clusterAgentAction
                                        -> workers.stop). It deletes the Pod and bootstrap Secret and ends the lease
                                        but does NOT remove the worker or its workspace: the saved git repository and
                                        workspace archives stay (saved-work lists them) so `add-agent --restore-from`
                                        can continue it. NOT revoke-agent (grant revoked, then workers.remove with
                                        workspaceDisposition "delete") and never remove. The worker must be listed in
                                        the pinned installation's agents first (else nothing is sent). Then polls the
                                        agent list until it is ended (terminated or deleted) or --wait-s passes, and
                                        reports the state, lease expiry and whether the lease is still live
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
import hashlib
import http.client
import importlib.util
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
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
REVISE_RELEASES = ("current", "keep", "applied")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
REVISE_ROLES = ("agent", "runtime", "proxy", "canary")
REVISE_ANSWER_FIELDS = ("installationId", "state", "definitionRevision", "replayed")
STOP_FIELDS = AGENT_FIELDS + ("leaseExpiresAt", "absoluteExpiresAt", "endReason")
ENDED_STATES = ("terminated", "deleted")  # lifecycle.ts agentState: no live lease and the authority withdrawn
RESTORE_REFUSALS = ("restore_source_running", "restore_source_starting", "restore_nothing_saved",
                     "restore_source_not_found")
SAVED_PAGES = 10  # pages of up to 200 source agents
DONE_JOB = ("running", "failed", "cancelled")
POLL_S = 10
UA = "relay-e2e-call/1 (ailab e2e validation window)"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
OUT_DIR = "/out"  # download-archive's only writable path: relay-e2e-window.py mounts a fresh empty directory here
DOWNLOAD_PART = "archive.part"  # relay-e2e-window.py ARCHIVE_PART
DOWNLOAD_CHUNK = 1 << 20  # one read, and the most one inflate step may produce: memory stays bounded
DOWNLOAD_STALL_S = 60  # one socket read may wait this long (the hub itself cuts a reader below 64 KiB/s per 30 s)
DOWNLOAD_MAX_S = 1800  # relay-e2e-window.py DOWNLOAD_S: the whole transfer, at most
DOWNLOAD_MIN_START_S = 60  # less than this left before --until once signed in and listed: the GET is not sent
CLOCK_SKEW_S = 60  # --until may lie this much further away than DOWNLOAD_MAX_S (host and container clocks)


def _admin_call():
    spec = importlib.util.spec_from_file_location("relay_admin_call", Path(__file__).resolve().parent
                                                  / "relay-admin-call.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.EXPECTED_NAME = EXPECTED_NAME  # login() checks /api/auth/me against this name and role admin
    m.UA = UA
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


def add_agent(c, installation: str, op_id: str, wait_s: int, slot: int | None = None,
              restore_from: str | None = None) -> tuple[int, dict]:
    name = AGENT_NAME if slot is None else f"pw-web-s{slot:02d}"
    body = {"operationId": op_id, "name": name, "channelId": CHANNEL}
    if slot is not None:
        body["slot"] = slot_name(installation, slot)
    if restore_from is not None:
        if not UUID_RE.match(restore_from):
            raise ValueError("restore_from must be a lowercase UUID")
        body["restoreFrom"] = {"workerId": restore_from}
    st, job = c.api("POST", f"/api/clusters/{installation}/agents", body)
    if st not in (200, 202) or not isinstance(job, dict) or not UUID_RE.match(str(job.get("jobId", ""))):
        if restore_from is not None:
            # A refused continue: the code is the result (409/404 restore_*); never retried here.
            code = job.get("code") if isinstance(job, dict) else None
            return 1, {"op": "add-agent", "status": st, "restoreFrom": restore_from, "failureCode": code,
                       "knownRefusal": code in RESTORE_REFUSALS, "error": _error(job)}
        return 1, {"op": "add-agent", "status": st, "error": job if isinstance(job, dict) else None}
    out = {"op": "add-agent", "status": st, "replayed": job.get("replayed"), "job": pick(job, JOB_FIELDS)}
    if restore_from is not None:
        out["restoreFrom"] = restore_from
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


def _side(side) -> dict | None:
    """One side of a revise preview (ClusterRevisionSide): the release digest, the per-role versions and image refs,
    the renderer and the lifetime. Nothing else is copied."""
    if not isinstance(side, dict):
        return None
    roles, images = side.get("roles"), side.get("images")
    return {"releaseDigest": side.get("releaseDigest"), "rendererVersion": side.get("rendererVersion"),
            "maxLifetimeSeconds": side.get("maxLifetimeSeconds"),
            "versions": {r: (roles.get(r) or {}).get("version") if isinstance(roles, dict) else None
                         for r in REVISE_ROLES},
            "images": {r: images.get(r) if isinstance(images, dict) else None for r in REVISE_ROLES}}


def _coded(rows) -> list:
    return [pick(r, ("code", "message")) for r in rows or [] if isinstance(r, dict)]


ERROR_FIELDS = ("code", "message", "error")


def _error(body) -> dict | None:
    """A refused answer, reduced to its code and message: never the whole body."""
    return pick(body, ERROR_FIELDS) if isinstance(body, dict) else None


def preview_summary(pv: dict) -> dict:
    """The preview's safe fields: what an approval creates, both sides, the digests it must echo, what it changes
    (kind, network, running agents) and every warning and blocking refusal."""
    net = pv.get("network")
    return {"installationId": pv.get("installationId"), "definitionRevision": pv.get("definitionRevision"),
            "kind": pv.get("kind"), "from": _side(pv.get("from")), "to": _side(pv.get("to")),
            "inputDigest": pv.get("inputDigest"), "outputDigest": pv.get("outputDigest"),
            "poolDigest": pv.get("poolDigest"), "minClusterTool": pv.get("minClusterTool"),
            "networkChanged": net.get("changed") if isinstance(net, dict) else None,
            "runningAgents": [pick(r, ("name", "slot", "deadline")) for r in pv.get("runningAgents") or []
                              if isinstance(r, dict)],
            "appliedDefinitionRevision": pv.get("appliedDefinitionRevision"),
            "verifiedDefinitionRevision": pv.get("verifiedDefinitionRevision"),
            "warnings": _coded(pv.get("warnings")), "blocking": _coded(pv.get("blocking")),
            # the raw shape, so a blocking field that is not a list (or holds a non-object) still refuses
            "blockingWellFormed": isinstance(pv.get("blocking"), list)
            and all(isinstance(r, dict) for r in pv["blocking"])}


def _preview_path(installation: str, release: str, max_lifetime_s: int | None) -> str:
    path = f"/api/clusters/{installation}/revision?release={release}"
    # `applied` ignores the lifetime (the hub reverts to the applied revision's own), so it is never sent
    return path + (f"&maxLifetimeSeconds={max_lifetime_s}" if max_lifetime_s is not None and release != "applied"
                   else "")


def revise_preview(c, installation: str, release: str, max_lifetime_s: int | None) -> tuple[int, dict]:
    st, pv = c.api("GET", _preview_path(installation, release, max_lifetime_s))
    out = {"op": "revise-preview", "status": st}
    if st != 200 or not isinstance(pv, dict):
        out["error"] = _error(pv)
        return 1, out
    if pv.get("installationId") != installation:
        out["error"] = "the preview is not the pinned installation"
        return 1, out
    out["preview"] = preview_summary(pv)
    return 0, out


def revise(c, installation: str, op_id: str, release: str, expect_version: str,
           max_lifetime_s: int | None) -> tuple[int, dict]:
    """Approve exactly what the preview showed, and only if it is the release the owner approved. Nothing is sent
    when the preview lists a blocking refusal, its target release (the agent role's version) is not expect_version,
    or it lacks a digest. The hub recomputes under the environment lock and refuses a changed release or digest."""
    rc, out = revise_preview(c, installation, release, max_lifetime_s)
    out["op"] = "revise"
    if rc != 0:
        return rc, out
    pv = out["preview"]
    to = pv["to"] or {}
    # The release version is the agent and runtime roles' (the runtime carries the Pi runtime); the other roles'
    # versions are printed. A role the release did not rebuild may keep an older version.
    tv = to.get("versions") or {}
    versions = {tv.get("agent"), tv.get("runtime")}
    problems = []
    if pv["blocking"] or not pv["blockingWellFormed"]:
        problems.append("the preview lists blocking refusals (or its blocking field is malformed)")
    if versions != {"v" + expect_version}:
        problems.append(f"the target agent/runtime versions are {sorted(map(str, versions))}, not v{expect_version}")
    if pv["kind"] not in ("definition-only", "pool", "policy", "revert"):
        problems.append("the preview's kind is not a known one")
    if any(not isinstance(pv[k], str) or not re.fullmatch(r"[0-9a-f]{64}", pv[k])
                                 for k in ("inputDigest", "outputDigest")) \
            or not re.fullmatch(r"[0-9a-f]{64}", str(to.get("releaseDigest"))):
        problems.append("the preview lacks a digest")
    if pv["poolDigest"] is not None and not re.fullmatch(r"[0-9a-f]{64}", str(pv["poolDigest"])):
        problems.append("the preview's pool digest is malformed")
    if problems:
        out["error"] = "refused, nothing sent: " + "; ".join(problems)
        return 1, out
    body = {"operationId": op_id, "release": release, "releaseDigest": to["releaseDigest"],
            "inputDigest": pv["inputDigest"], "outputDigest": pv["outputDigest"], "poolDigest": pv["poolDigest"]}
    if release != "applied" and max_lifetime_s is not None:
        body["maxLifetimeSeconds"] = max_lifetime_s
    st, ans = c.api("POST", f"/api/clusters/{installation}/revision", body)
    out["reviseStatus"] = st
    if st != 200 or not isinstance(ans, dict):
        out["error"] = _error(ans)
        return 1, out
    out["approved"] = pick(ans, REVISE_ANSWER_FIELDS)
    if ans.get("installationId") != installation or ans.get("state") != "approved":
        out["error"] = "the answer is not an approval of this installation"
        return 1, out
    return 0, out


def _archive(a) -> dict | None:
    return pick(a, ("id", "reason", "capturedAt", "storedBytes", "streamBytes", "partial")) \
        if isinstance(a, dict) else None


def saved_work_summary(page: dict) -> list:
    """SavedWorkPage.items reduced to ids, names, states, times and sizes (nothing else is copied)."""
    rows = []
    for it in items(page):
        repo = it.get("repository")
        rows.append({
            "workerId": it.get("workerId"), "name": it.get("name"), "running": it.get("running"),
            "repository": pick(repo, ("sizeBytes", "pushCount", "lastPushAt", "expiresAt")),
            "sessions": [dict(pick(s, ("state", "endedAt", "expiresAt", "lastCapturedAt")),
                              archives=[_archive(a) for a in s.get("archives") or []])
                         for s in it.get("sessions") or [] if isinstance(s, dict)]})
    return rows


def saved_work(c, installation: str) -> tuple[int, dict]:
    """The saved work of every source agent of the installation, following the cursor (at most SAVED_PAGES pages).
    The hub lists only live (not deleted, not expired) repositories and `ready` archives."""
    rows, after = [], None
    for _ in range(SAVED_PAGES):
        path = f"/api/clusters/environments/{installation}/saved-work?limit=200" + (f"&after={after}" if after else "")
        st, page = c.api("GET", path)
        if st != 200 or not isinstance(page, dict):
            return 1, {"op": "saved-work", "status": st, "error": _error(page)}
        rows += saved_work_summary(page)
        after = page.get("next")
        if after is None:
            return 0, {"op": "saved-work", "status": st, "sources": rows, "truncated": False}
        if not isinstance(after, str) or not UUID_RE.match(after):
            # `next` is the last returned workerId (a lowercase UUID); anything else is not a cursor to follow
            return 1, {"op": "saved-work", "status": st, "sources": rows, "truncated": True,
                       "error": "the page's next cursor is not a worker id, so the list may be incomplete"}
    return 0, {"op": "saved-work", "status": 200, "sources": rows, "truncated": True}


def find_archive(c, installation: str, archive_id: str) -> tuple[dict | None, dict]:
    """The archive as the pinned installation's saved work lists it: its worker and sizes (or None), and the listing.
    The hub lists only `ready` archives of live sessions of that installation, so an archive of any other
    installation (the owner's agents included), an unready one and an expired one are never found."""
    _, listing = saved_work(c, installation)
    for src in listing.get("sources") or []:
        for s in src.get("sessions") or []:
            for a in s.get("archives") or []:
                if isinstance(a, dict) and a.get("id") == archive_id:
                    return {"workerId": src.get("workerId"), "storedBytes": a.get("storedBytes"),
                            "streamBytes": a.get("streamBytes")}, listing
    return None, listing


def _count(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


class _Stop(Exception):
    """A transfer that ended before it verified: the outcome."""


class _Alarm(BaseException):
    """SIGALRM at --until, raised from whatever the main thread is blocked in. A blocking recv included: an exception
    from the handler ends PEP 475's retry. A BaseException, so no library `except Exception` can swallow it."""


def _arm(until: float):
    """A one-shot SIGALRM at the absolute time `until` (main thread only). Returns the idempotent disarm function. The
    handler raises only while armed, and only once, so a signal that lands while disarming cannot escape."""
    armed = [True]

    def on_alarm(_signum, _frame):
        if armed[0]:
            armed[0] = False
            raise _Alarm()
    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, until - time.time()))

    def disarm() -> None:
        armed[0] = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    return disarm


def _open_download(c, worker: str, archive_id: str, timeout: float = DOWNLOAD_STALL_S):
    """The download GET on the signed-in session (its in-memory cookie jar; redirects are not followed). Returns the
    response, or the HTTPError (also a response) for any other status. The URL never leaves this function."""
    req = urllib.request.Request(f"{c.relay}/api/clusters/agents/{worker}/archives/{archive_id}/download",
                                 method="GET", headers={"User-Agent": UA, "Accept": "application/gzip",
                                                        "Accept-Encoding": "identity"})
    try:
        return c.opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e


def _sock_timeout(r):
    """The response socket's settimeout (http.client's r.fp.raw._sock), so each read can be capped at the time left;
    None where it is not reachable (the SIGALRM still bounds the transfer)."""
    return getattr(getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None), "settimeout", None)


def _transfer(r, f, stored: int, stream: int, tar_sha256: str, deadline: float,
              limit=None) -> tuple[str, int, str | None, int]:
    """Copies the response body into f in DOWNLOAD_CHUNK reads, hashing it and inflating it as it arrives (never the
    whole archive in memory). Returns (outcome, bytes received, the sha256 of the bytes written, tar bytes). Only
    'verified' means exactly `stored` bytes arrived and inflate to exactly `stream` bytes with sha256 tar_sha256.
    limit (the socket's settimeout) caps each socket wait at min(DOWNLOAD_STALL_S, the time left); a read that blocks
    past the deadline anyway (a trickle) is ended by the caller's SIGALRM: outcome timeout."""
    gz, tar = hashlib.sha256(), hashlib.sha256()
    inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)  # gzip framing only
    n = {"got": 0, "tar": 0}

    def inflated(data: bytes) -> None:
        while True:
            if inflate.eof:
                if data or inflate.unused_data:
                    raise _Stop("trailing-data")
                return
            piece = inflate.decompress(data, DOWNLOAD_CHUNK)
            n["tar"] += len(piece)
            if n["tar"] > stream:
                raise _Stop("tar-too-long")
            tar.update(piece)
            data = inflate.unconsumed_tail
            if not data and len(piece) < DOWNLOAD_CHUNK:
                return  # output not capped by max_length: nothing is pending inside the inflater

    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Stop("timeout")
            capped = left < DOWNLOAD_STALL_S
            if limit is not None:
                try:
                    limit(min(DOWNLOAD_STALL_S, left))
                except OSError:
                    pass
            try:
                chunk = r.read(DOWNLOAD_CHUNK)
            except TimeoutError:  # socket.timeout: a stall, or the deadline when that was the cap
                raise _Stop("timeout" if capped and limit is not None else "truncated")
            except (OSError, http.client.HTTPException):  # a reset, a read stalled past DOWNLOAD_STALL_S
                raise _Stop("truncated")
            if not chunk:
                break
            n["got"] += len(chunk)
            if n["got"] > stored:
                raise _Stop("too-long")
            try:
                f.write(chunk)
            except OSError:
                raise _Stop("write-failed")
            gz.update(chunk)
            inflated(chunk)
        if n["got"] < stored:
            raise _Stop("truncated")  # the connection ended early (http.client returns b"" short of Content-Length)
        inflated(b"")
        if not inflate.eof:
            raise _Stop("corrupt")  # every byte arrived, but the gzip stream does not end
        if n["tar"] != stream:
            raise _Stop("tar-size-mismatch")
        if tar.hexdigest() != tar_sha256:
            raise _Stop("digest-mismatch")
    except _Stop as e:
        return str(e), n["got"], None, n["tar"]
    except _Alarm:
        return "timeout", n["got"], None, n["tar"]
    except zlib.error:
        return "corrupt", n["got"], None, n["tar"]
    return "verified", n["got"], gz.hexdigest(), n["tar"]


def _fetch(c, worker: str, archive_id: str, f, stored: int, stream: int, tar_sha256: str, deadline: float,
           out: dict) -> tuple[str, int, str | None, int]:
    """The GET, its status and headers, then the transfer into f. Runs under the caller's SIGALRM."""
    left = deadline - time.monotonic()
    try:
        r = _open_download(c, worker, archive_id, timeout=max(0.001, min(DOWNLOAD_STALL_S, left)))
    except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
        timed = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
        return ("timeout" if timed and left < DOWNLOAD_STALL_S else "unreachable"), 0, None, 0
    try:
        st = r.code if isinstance(r, urllib.error.HTTPError) else r.status
        out["status"] = st
        if st != 200:
            try:
                out["error"] = _error(json.loads(r.read(4096)))
            except (ValueError, OSError, http.client.HTTPException):
                out["error"] = None
            return ("busy" if st == 429 else "refused"), 0, None, 0  # 429: the hub's two-admin download cap
        if r.headers.get_content_type() != "application/gzip":
            return "not-gzip", 0, None, 0
        if (r.headers.get("Content-Encoding") or "identity").strip().lower() != "identity":
            return "encoded", 0, None, 0
        if r.headers.get("Content-Length") != str(stored):
            return "size-mismatch", 0, None, 0  # nothing read: the hub would send another size than it lists
        return _transfer(r, f, stored, stream, tar_sha256, deadline, _sock_timeout(r))
    finally:
        r.close()


def download_archive(c, installation: str, archive_id: str, tar_sha256: str, until: float,
                     out_dir: str = OUT_DIR) -> tuple[int, dict]:
    """ONE archive the pinned installation lists, streamed to out_dir/DOWNLOAD_PART (O_EXCL, 0600), ending by the
    absolute time `until` (epoch seconds). Nothing is requested for an archive the listing does not show, nor with
    less than DOWNLOAD_MIN_START_S left once the listing is done. Any outcome but 'verified' deletes the file."""
    out = {"op": "download-archive", "archiveId": archive_id}
    found, listing = find_archive(c, installation, archive_id)
    if found is None:
        out.update(outcome="not-listed", listStatus=listing.get("status"), error=listing.get("error"))
        return 1, out
    worker, stored, stream = found["workerId"], _count(found["storedBytes"]), _count(found["streamBytes"])
    if not isinstance(worker, str) or not UUID_RE.match(worker) or stored is None or stream is None:
        out["outcome"] = "listing-malformed"
        return 1, out
    out.update(workerId=worker, storedBytes=stored, streamBytes=stream)
    # Measured now, after sign-in and the listing: their time comes out of the transfer's, not the window's margin.
    left = until - time.time()
    if left < DOWNLOAD_MIN_START_S:
        out["outcome"] = "too-late"
        return 1, out
    deadline = time.monotonic() + left
    part = os.path.join(out_dir, DOWNLOAD_PART)
    outcome, got, sha, tar_bytes = "write-failed", 0, None, 0
    try:
        # never an existing file, never through a link; 0600 from the first byte
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        out["outcome"] = "exists"  # not ours: left alone
        return 1, out
    except OSError:
        out["outcome"] = "write-failed"
        return 1, out
    try:
        with os.fdopen(fd, "wb") as f:
            try:  # the umask can only narrow 0600; make it exact where the mount supports it
                os.fchmod(f.fileno(), 0o600)
            except (AttributeError, OSError):  # e.g. a Docker Desktop bind mount of a Windows folder
                pass
            try:
                disarm = _arm(until)  # the container itself stops at --until; the host's removal is the backstop
            except (AttributeError, ValueError, OSError):  # no SIGALRM here, or not the main thread: fail closed
                outcome = "no-alarm"
            else:
                try:
                    try:
                        outcome, got, sha, tar_bytes = _fetch(c, worker, archive_id, f, stored, stream, tar_sha256,
                                                              deadline, out)
                    finally:
                        disarm()  # before the fsync here and the host's verification and publication
                except _Alarm:  # it fired outside _transfer's own handling (the GET, the headers, the close)
                    disarm()
                    outcome, sha = "timeout", None
            if outcome == "verified":
                f.flush()
                os.fsync(f.fileno())
    except OSError:
        outcome, sha = "write-failed", None
    finally:
        if outcome != "verified":
            try:
                os.unlink(part)
            except FileNotFoundError:
                pass
    out.update(outcome=outcome, bytes=got, tarBytes=tar_bytes, sha256=sha if outcome == "verified" else None)
    return (0 if outcome == "verified" else 1), out


def _agent_row(c, installation: str, worker: str):
    st, agents = c.api("GET", f"/api/clusters/{installation}/agents")
    return st, next((r for r in items(agents) if r.get("workerId") == worker), None)


def _stop_view(row: dict) -> dict:
    exp = row.get("leaseExpiresAt")
    return dict(pick(row, STOP_FIELDS), leaseLive=isinstance(exp, (int, float)) and exp > time.time() * 1000)


def stop_agent(c, installation: str, worker: str, op_id: str, wait_s: int) -> tuple[int, dict]:
    """Stop (not revoke, not remove): ends the agent and keeps its saved work. Only an agent of the pinned
    installation is sent; the console's own request, then a bounded poll of the agent list."""
    out = {"op": "stop-agent", "worker": worker}
    st, row = _agent_row(c, installation, worker)
    if st != 200 or row is None:
        out.update(status=st, error="the agent is not listed for the pinned installation, nothing sent")
        return 1, out
    st, view = c.api("POST", f"/api/clusters/agents/{worker}/stop", {"operationId": op_id})
    out["status"] = st
    if st != 200 or not isinstance(view, dict):
        out["error"] = _error(view)
        return 1, out
    if view.get("workerId") != worker:
        out["error"] = "the answer is not this agent"
        return 1, out
    cur = view
    deadline = time.monotonic() + wait_s
    # The POST's own answer may already be ended (a state seen before the deadline counts).
    ended = cur.get("state") in ENDED_STATES
    last, delisted = None, False
    while not ended:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_S, remaining))
        if time.monotonic() >= deadline:
            break  # a state observed after the deadline is a timeout
        last, found = _agent_row(c, installation, worker)
        if time.monotonic() > deadline:
            break  # the answer arrived past the deadline: a timeout, whatever it says
        if last == 200 and found is None:
            # Absence is not confirmation (the list is capped and may page): keep polling, and report it unconfirmed
            delisted = True
        elif last == 200:
            delisted, cur = False, found
            ended = cur.get("state") in ENDED_STATES
    if last is not None:
        out["listStatus"] = last
    out["agent"] = _stop_view(cur)
    if delisted and not ended:
        # the row is from before the worker left the list: its lease is not current
        out["delisted"] = True
        out["agent"].pop("leaseExpiresAt", None)
        out["agent"].pop("leaseLive", None)
        out["agent"]["stale"] = True
    out["ended"] = ended
    return (0 if ended else 1), out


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
    a1.add_argument("--restore-from", metavar="WORKER", default=None)
    a5 = sub.add_parser("saved-work")
    a5.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a6 = sub.add_parser("stop-agent")
    a6.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a6.add_argument("worker")
    a6.add_argument("--operation-id", required=True)
    a6.add_argument("--wait-s", type=int, default=300)
    a7 = sub.add_parser("download-archive")
    a7.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a7.add_argument("archive")
    a7.add_argument("--tar-sha256", required=True, help="the archive row's stream_sha256 (the uncompressed tar's)")
    a7.add_argument("--until", type=int, required=True, metavar="EPOCH",
                    help="the absolute time (epoch seconds) the transfer must end by")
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
    for name in ("revise-preview", "revise"):
        r = sub.add_parser(name)
        r.add_argument("cluster", choices=sorted(INSTALLATIONS))
        r.add_argument("--release", choices=REVISE_RELEASES, default="current")
        r.add_argument("--max-lifetime-s", type=int, default=None)
        if name == "revise":
            r.add_argument("--operation-id", required=True)
            r.add_argument("--expect-version", required=True)
    a = p.parse_args()
    if getattr(a, "expect_version", None) is not None and not VERSION_RE.match(a.expect_version):
        p.error("--expect-version must look like 0.22.1")
    if getattr(a, "max_lifetime_s", None) is not None and not 300 <= a.max_lifetime_s <= 604_800:
        p.error("--max-lifetime-s must be 300..604800")
    for v in (getattr(a, "operation_id", None), getattr(a, "worker", None), getattr(a, "restore_from", None),
              getattr(a, "archive", None)):
        if v is not None and not UUID_RE.match(v):
            p.error("IDs must be lowercase UUIDs")
    if not 0 <= getattr(a, "wait_s", 0) <= 900:
        p.error("--wait-s must be 0..900")
    if a.op == "download-archive":
        if not SHA256_RE.match(a.tar_sha256):
            p.error("--tar-sha256 must be 64 lowercase hex digits")
        if not 0 < a.until - time.time() <= DOWNLOAD_MAX_S + CLOCK_SKEW_S:
            p.error(f"--until must be in the next {DOWNLOAD_MAX_S + CLOCK_SKEW_S} s")
        if not os.path.isdir(OUT_DIR):
            p.error(f"download-archive writes only into {OUT_DIR}, which is not mounted")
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
            rc, out = add_agent(c, INSTALLATIONS[a.cluster], a.operation_id, a.wait_s, a.slot, a.restore_from)
        elif a.op == "saved-work":
            rc, out = saved_work(c, INSTALLATIONS[a.cluster])
        elif a.op == "download-archive":
            rc, out = download_archive(c, INSTALLATIONS[a.cluster], a.archive, a.tar_sha256, a.until)
        elif a.op == "stop-agent":
            rc, out = stop_agent(c, INSTALLATIONS[a.cluster], a.worker, a.operation_id, a.wait_s)
        elif a.op == "slot-access":
            rc, out = slot_access(c, INSTALLATIONS[a.cluster], a.slot, a.preset, a.operation_id)
        elif a.op == "slot-state":
            rc, out = slot_state(c, INSTALLATIONS[a.cluster])
        elif a.op == "revise-preview":
            rc, out = revise_preview(c, INSTALLATIONS[a.cluster], a.release, a.max_lifetime_s)
        elif a.op == "revise":
            rc, out = revise(c, INSTALLATIONS[a.cluster], a.operation_id, a.release, a.expect_version,
                             a.max_lifetime_s)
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
