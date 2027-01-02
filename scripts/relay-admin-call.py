#!/usr/bin/env python3
"""One allowlisted Relay admin call as the just-in-time automation identity `relay-operator`.

Runs inside a pinned python image (stdlib only), started by scripts/relay-operator.py, which grants
the identity its Relay admin membership just before this runs and deletes the membership and every
session of it right after. The identity's password alone grants nothing (no membership at rest).

    printf '%s' "$PASSWORD" | relay-admin-call.py --username EMAIL OP [ARGS]

OPs (the allowlist; nothing else is reachable):
    me                                  the signed-in actor (name, role)
    list-installations                  GET  /api/infrastructure/installations
    get-installation ID                 GET  /api/infrastructure/installations/ID
    list-fleets                         GET  /api/fleets: the fleets that are not deleted, each reduced to
                                        FLEET_FIELDS and its agents to FLEET_AGENT_FIELDS (ids, names, states, times
                                        and the hub's own words about a state, `blockers` and `detail`; never a
                                        task, an instruction or a message)
    fleet-readiness ID                  GET  /api/fleet-operator/readiness?installationId=ID: what the hub says of this
                                        one installation to an operator, reduced to READINESS_FIELDS (id, name, its
                                        places, and by name what blocks a new fleet or a first agent). fleet-options
                                        has only the installations whose policy lets the caller make a fleet
    fleet-options                       GET  /api/fleets/options: where a new fleet can be made now. Each
                                        installation's id, name, free places and the ids and names of its templates
    read-report BUS THREAD [--message ID]
                                        one agent's answer in that thread with its report, as one JSON object on
                                        stdout. Only relay-operator.py's own `read-report` starts it, which puts
                                        that into a file (READ_REPORT_MARK).
                                        GET /api/conversations/buses/BUS/threads/THREAD (no text):
                                        exactly one answer must fit, else nothing is opened. An answer is a fleet
                                        agent's direct message to another one, without an intent. Then POST
                                        .../buses/BUS/disclosure under a new random view id ("Show message text":
                                        one event in Activity), POST /api/conversations/messages/records for that one
                                        message, GET its attachment when it is a report; then DELETE .../disclosure,
                                        and the attachment again: the report is handed out only when Relay now
                                        refuses it (disclosure_required)
    send-task                           ONE task to the only agent of the approved VM site. It has no arguments: what
                                        it sends stands on stdin, behind the password, and only relay-operator.py's
                                        own `send-task` puts it there. GET /api/fleets: the site's only agent must
                                        have the id and the name that were asked for, and be ready. GET
                                        /api/conversations/buses/BUS/messages/preflight: a first try goes on only
                                        when the task starts a turn now. Then the opening as for read-report, ONE
                                        POST .../buses/BUS/messages, which is never repeated here, and the closing.
                                        A repeat, which relay-operator.py starts with --ask-relay alone, has one POST
                                        more before it. That cannot become a message, and tells whether Relay has the
                                        task of an earlier try (`_has_it`). When it has not, the repeat needs a deadline
                                        to come and the preflight, like a first try.
                                        Stdout is one JSON object: `outcome` is sent, not sent or unknown, and with
                                        the first one the ids of Relay's receipt. Never a word of the task
    enrollment-token ID [--ttl S]       POST /api/infrastructure/installations/ID/enrollment-token
                                        (new operationId each time; ONLY the raw token goes to stdout)
    list-agent-keys [--match TEXT]      GET  /api/agent-keys, each key reduced to KEY_FIELDS (the list
                                        never carries a token or its hash); --match keeps keys whose id,
                                        name, principal or host contains TEXT
    revoke-agent-key ID --expect-name NAME [--expect-host HOST] [--allow-recently-used]
                                        GET /api/agent-keys: the key must exist, carry exactly NAME (and
                                        HOST), not be revoked yet, and not have been used in the last 24 h
                                        (unless --allow-recently-used); then ONE DELETE /api/agent-keys/ID
                                        (the console's Revoke: it closes the key's session, the identity
                                        stays for history); then GET again, whatever the DELETE answered:
                                        done only when the read-back says `revoked`
    get-holder-observation CONNECTOR    GET /api/connectors/CONNECTOR/holder-observation (Relay >= v0.25.5); the
                                        reply must carry the `observation` key (null or the row)
    retire-holder-observation CONNECTOR --holder ID --journal ID|null --observed-at TEXT --reason TEXT
                                        --operation-id ID
                                        refuses, sending nothing, when an observation is present and differs from
                                        holder/journal/observedAt; else POST .../holder-observation/retire with
                                        the given operationId (mint it ONCE and reuse it on a retry: the hub
                                        replays a committed retire), then GET again: done only when the reply
                                        has `observation: null` with this operationId AND the read-back is null
    revoke-launch-profile ID REVISION --expect-name NAME [--verify-only]
                                        GET /api/agent-profiles: that revision must exist, carry NAME and be
                                        enabled; POST .../revisions/REVISION/revoke {}; done when it reads disabled
    revoke-router-binding ID --expect-name NAME --expect-route ROUTE --expect-revision N [--expect-host ID] [--verify-only]
                                        [--operation-id ID]
                                        GET /api/router-credentials: the binding must carry NAME, routes exactly
                                        [ROUTE], revision N (and host), and not be revoking already; POST
                                        .../revoke {operationId, revision}; done when it reads revocation_pending
                                        or revoked and disabled. The Router-side cleanup settles later: check its
                                        credentials until acknowledged with no cleanup pending. A missing or null
                                        state or enabled refuses (fail closed)
    --verify-only (both revokes)        sends nothing; exit 0 only when the identity matches and the read shows
                                        it disabled (profile) or revoking and disabled (binding): the way to
                                        confirm a revoke whose outcome was unknown. A 4xx from the hub is a
                                        definite refusal; no reply, a 5xx or a failed read-back is "unknown"
    list-hosts [--match TEXT]           GET /api/connectors + GET /api/agents: each Fleet host reduced to HOST_FIELDS
                                        (plus a few scalar metadata fields and its agents' AGENT_FIELDS); --match keeps
                                        hosts whose id, name, environment name, metadata workerId or environmentId,
                                        or an agent's worker_name contains TEXT
    delete-host ID --expect-name NAME --expect-revision N --expect-last-seen TEXT|null
                                        GET the hosts and agents (a malformed row refuses everything): the host must
                                        not be protected (PROTECTED_HOSTS, PROTECTED_WORKERS, a researcher worker
                                        name; a Relay environment host must name its worker), must carry exactly the
                                        reviewed NAME, revision and last_seen, be offline, approved/blocked/expired,
                                        with every agent offline and no activity (heartbeat or creation, request,
                                        decision, agent update) in 7 days; then no launch profile, unrevoked Router
                                        binding, active Router consumer, open holder session or holder observation
                                        may name it (each list validated whole); the agents and hosts are read again
                                        and no other host may have changed meanwhile. Then ONE
                                        DELETE /api/connectors/ID {revision} (Fleet's Delete host: its agent records
                                        go, its credentials are revoked, the installation is tombstoned; Activity
                                        history stays), and GET again: done only when the host is gone AND every
                                        other host id is still listed. It cannot be undone
    delete-host ... --owner-decision KEY
                                        KEY is an OWNER_DECISIONS entry. It lifts the researcher refusal
                                        (RESEARCHER_HOSTS, PROTECTED_WORKERS, researcher worker names; never
                                        DEV_WORKER_HOSTS) and lets a host active within 7 days go only when it is
                                        revoked AND blocked and either a Relay environment's host whose own
                                        environment GET /api/workers/:workerId shows destroyed (or failed with
                                        its provider absent; or stopped, for a removed worker, when the decision
                                        has stoppedWhenRemoved), nothing unsettled, the worker removed or without a
                                        live environment; or a host outside Relay environments with no agents the
                                        decision names (externalHosts). The host and its agents must be unchanged
                                        between the first read and the last. Every other guard is unchanged.
                                        A decision with anyActivity (the owner's remove-all order) skips the
                                        7-day rule and this evidence; dev-workers, pins, offline host and agents,
                                        dependencies, re-read and diff still apply
    remove-cluster-agent WORKER --expect-name NAME --installation ID --owner-decision KEY
                                        The console's Remove of an ENDED cluster agent (Fleet -> the cluster's
                                        Details -> Agents -> Remove), only for an agent the REMOVE_DECISIONS entry
                                        KEY names with exactly that name and installation (never a dev-worker
                                        name). GET /api/clusters/ID/agents: exactly one row for WORKER, with NAME,
                                        state `deleted` (the Remove-only entry), not removed, no storage held, no
                                        operation pending and its lease expired; GET /api/workers/WORKER: that
                                        worker on ID, not removed, phase no-environment, its latest lease expired,
                                        no linked environment holding storage or with an operation unsettled, and
                                        the current one listed once, current and destroyed. Then ONE POST
                                        /api/clusters/agents/WORKER/remove {operationId}, the id derived from KEY
                                        and WORKER, and GET again: done only when the row reads `removed: true`. An
                                        agent that already reads removed is reported, and nothing is sent. Any
                                        other outcome, a 4xx included, may still complete (running, or deferred to
                                        Relay's settlement sweep): stop and read the inventory and
                                        cluster_agent_operations before a rerun. It cannot be undone
    pause-vm-site ID --expect-name NAME --operation-id ID
    resume-vm-site ID --expect-name NAME --operation-id ID
                                        The pause of a VM site, which the console has no page for. ID is the site's installation:
                                        it must exist, carry NAME and not be revoked (GET .../installations/ID), and
                                        GET /api/clusters/ID must not know it: a Kubernetes cluster has its page, and is refused here.
                                        Then ONE POST /api/clusters/ID/pause or .../resume {operationId}. A pause starts nothing
                                        more and REMOVES the agent that runs, with what it did not save. Mint ONE operation id
                                        for each act and give the same one when the act is repeated: the hub lets a resume that it
                                        carried out before end no later pause. Done only when the hub's answer says so and names
                                        no agent whose removal failed
    approve-host ID --expect-name NAME --expect-revision N --expect-account ACCOUNT --expect-sockets default
                 --owner-decision KEY
                                        Fleet's Approve of ONE waiting host. This is the ONLY approval the tool can
                                        make, and only for the names the APPROVE_DECISIONS entry KEY lists, with the
                                        account of these hosts, while the entry is `granted` and before its
                                        `notAfter`: anything else is refused before a request is sent, and without
                                        an entry every host is. GET /api/connectors: exactly one host has ID, with
                                        exactly NAME, revision N, access_state `pending`, an expires_at that is at
                                        least a minute to come, revoked true (as every waiting host has it),
                                        lifecycle_owner `external`, owner_id null, connect_origin `anonymous` (no
                                        connect code is bound to this request), and metadata with ACCOUNT, scope
                                        `account` and the expected sockets (`default` is [""], the default socket). A
                                        missing field refuses, and so does a malformed row of any other host, or
                                        another host with this name that is approved already. Then ONE POST
                                        /api/connectors/ID/authorize {revision}, never repeated, and GET again
                                        whatever the answer was: done only when the host reads approved, not
                                        revoked, at revision N+1, everything else above but the expiry the same, and
                                        every other host is unchanged. The host may connect at once, so its
                                        last_seen, online, health and version are not judged. Exit 6 when it was
                                        sent and this is not what is known afterwards (the hub refused it, the
                                        read-back shows something else, or it failed): read, do not send again. The
                                        report also lists the other hosts with this name and their state.
                                        A host's approval stays valid when the approver's membership is gone. A
                                        grant, a creation policy and a delegation do not: Relay checks their approver
                                        again at every use (`approver_invalid`), so they stay out of this tool

Exit codes: 0 done; 1 a plain GET that is not 200, or an exception that is not this tool's own; 2 refused, or not
confirmed; 6 approve-host or the task of send-task was sent and is not confirmed; 8 the message text that send-task opened
is not confirmed closed; 4 the logout did not close the session (only when nothing else failed).

Flow: Relay /api/auth/oidc -> Keycloak login form (#kc-form-login) -> Relay /api/auth/callback ->
relay_session (memory only) -> /api/auth/me must say role admin -> the OP -> POST /api/auth/logout
(with Origin) -> /api/auth/me must be 401. Redirects are followed by hand so every hop's Location is
checked. A credential failure is never retried (the realm has brute-force protection).
Output: JSON on stdout, with `enrollmentToken`/`token` and `recoveryGeneration` redacted, except
enrollment-token, whose stdout is the raw token only and whose redacted receipt goes to stderr.
"""
from __future__ import annotations

import argparse
import contextlib
import html
import http.client
import http.cookiejar
import json
import math
import os
import re
import sys
import traceback
import urllib.error
import urllib.parse
import time
import urllib.request
import uuid
from datetime import datetime
from html.parser import HTMLParser

UA = "relay-admin-call/1 (ailab operator automation)"
ISSUER = "https://id.chifor.me/realms/relay"
EXPECTED_NAME = "relay-operator (automation)"
REDACT = {"enrollmentToken", "token", "recoveryGeneration"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# What list-agent-keys and revoke-agent-key print of a key (server/agent-keys/console.ts keyView). The view has
# no secret; the projection keeps the output to what picking and checking a key needs.
KEY_FIELDS = ("id", "name", "prefix", "source", "state", "principalName", "role", "reportedHost",
              "reportedHarness", "createdAt", "activatedAt", "lastUsedAt", "expiresAt", "revokedAt", "revokedBy")
# What list-fleets and fleet-options print (packages/contracts/fleets.ts FleetView, FleetAgentView, FleetOptions).
FLEET_FIELDS = ("id", "name", "state", "installationId", "installation", "templateId", "template", "agentLimit",
                "available", "blockers", "observedAt")
FLEET_AGENT_FIELDS = ("id", "name", "state", "templateId", "template", "generation", "workerId", "runDeadline",
                      "detail", "observedAt")
# What fleet-readiness prints (packages/contracts/fleet-diagnostics.ts). The names of the blockers are a closed list there.
READINESS_FIELDS = ("installationId", "name", "capacity", "availableForNewFleet", "newFleetBlockers", "firstAgentBlockers")
RECENT_USE_S = 24 * 3600  # revoke-agent-key refuses a key used more recently unless --allow-recently-used
OBSERVED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")  # the hub's exact microsecond text
# A variable of the container that only relay-operator.py's `read_report` sets, which puts stdout into a file. Its `call`
# prints stdout to the terminal, and hands on what a person typed as arguments of this program, which set no variable.
READ_REPORT_MARK = "RELAY_OPERATOR_READ_REPORT"


class Fail(Exception):
    rc = 2


class NotConfirmed(Fail):
    """It was sent, and what is known afterwards is not what it asked for: approve-host's approval, send-task's receipt."""
    rc = 6


class StillOpen(Fail):
    """send-task opened message text, and it is not confirmed closed."""
    rc = 8


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None  # hand the 3xx back to the caller


class Client:
    def __init__(self, relay: str):
        self.relay = relay.rstrip("/")
        self.origin = urllib.parse.urlsplit(self.relay)._replace(path="", query="", fragment="").geturl()
        self.jar = http.cookiejar.CookieJar()  # memory only, never saved
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())

    def request(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None):
        h = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9"}
        if method not in ("GET", "HEAD"):
            h["Origin"] = self.origin
        h.update(headers or {})
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=30) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:  # 3xx (no redirect handler) and 4xx/5xx
            return e.code, e.headers, e.read()

    def has_session(self) -> bool:
        return any(c.name == "relay_session" for c in self.jar)

    def api(self, method: str, path: str, payload: dict | None = None, headers: dict | None = None):
        body = None if payload is None else json.dumps(payload).encode()
        hdr = {"Content-Type": "application/json"} if body is not None else {}
        status, _, raw = self.request(method, self.relay + path, body, {**hdr, **(headers or {})})
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = {"nonJson": raw[:200].decode("utf-8", "replace")}
        return status, data


class _LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.fields: dict[str, str] = {}
        self.feedback = ""
        self._in_form = False
        self._in_feedback = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and a.get("id") == "kc-form-login":
            self._in_form, self.action = True, html.unescape(a.get("action") or "")
        elif tag == "input" and self._in_form and a.get("name") and a.get("type") == "hidden":
            self.fields[a["name"]] = a.get("value") or ""
        if "kc-feedback" in (a.get("class") or "") or a.get("id") in ("input-error", "kc-feedback"):
            self._in_feedback += 1

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False

    def handle_data(self, data):
        if self._in_feedback and data.strip():
            self.feedback = (self.feedback + " " + data.strip())[:200]


def _loc(headers) -> str:
    return headers.get("Location") or ""


def login(c: Client, username: str, password: str) -> None:
    st, h, _ = c.request("GET", c.relay + "/api/auth/oidc")
    auth = _loc(h)
    if st not in (302, 303) or not auth.startswith(ISSUER + "/protocol/openid-connect/auth?"):
        raise Fail(f"oidc start: {st} -> {auth[:80]!r}")
    st, h, page = c.request("GET", auth)
    if st != 200:
        raise Fail(f"keycloak login page: {st}")
    form = _LoginForm()
    form.feed(page.decode("utf-8", "replace"))
    if not form.action or not form.action.startswith(ISSUER + "/login-actions/authenticate?"):
        raise Fail("keycloak login form not found (#kc-form-login)")
    fields = dict(form.fields, username=username, password=password)
    st, h, page = c.request(
        "POST", form.action, urllib.parse.urlencode(fields).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"})
    cb = _loc(h)
    if st not in (302, 303) or not cb.startswith(c.relay + "/api/auth/callback?"):
        # 200 = the form again (bad credentials, lockout) or a required-action page. Never retry.
        fb = _LoginForm()
        fb.feed(page.decode("utf-8", "replace"))
        what = "required action" if b"login-actions/required-action" in page else "credentials rejected"
        raise Fail(f"keycloak login: {st}, {what}: {fb.feedback or '-'}")
    st, h, _ = c.request("GET", cb)
    done = _loc(h)
    if st not in (302, 303) or "auth_error" in done or not c.has_session():
        m = re.search(r"auth_error=([a-z_]+)", done)
        raise Fail(f"relay callback: {st}, auth_error={m.group(1) if m else '-'}, session={c.has_session()}")
    st, me = c.api("GET", "/api/auth/me")
    if st != 200 or not isinstance(me, dict) or me.get("role") != "admin" or me.get("name") != EXPECTED_NAME:
        raise Fail(f"/api/auth/me: {st} name={me.get('name') if isinstance(me, dict) else '-'!r} "
                   f"role={me.get('role') if isinstance(me, dict) else '-'!r} (want {EXPECTED_NAME!r}, admin)")


def logout(c: Client) -> tuple[str, bool]:
    """(message, closed). Closed = no session was opened, or logout 200 and /api/auth/me 401 afterwards."""
    if not c.has_session():
        return "no session", True
    st, _ = c.api("POST", "/api/auth/logout", {})
    st2, _ = c.api("GET", "/api/auth/me")
    closed = st == 200 and st2 == 401
    return f"logout {st}, /api/auth/me after {st2}" + ("" if closed else " (NOT CLOSED)"), closed


def redact(o):
    if isinstance(o, dict):
        return {k: (f"<redacted{'' if not v else ' present'}>" if k in REDACT else redact(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(x) for x in o]
    return o


def some(row, fields) -> dict:
    """These fields of a row. One that is not an object is refused: a list with a hole in it is no evidence."""
    if not isinstance(row, dict):
        raise Fail("a row of the hub's answer is no object")
    return {f: row.get(f) for f in fields}


def fleets_raw(c: Client) -> list[dict]:
    st, out = c.api("GET", "/api/fleets")
    if st != 200 or not isinstance(out, list) or not all(isinstance(f, dict) and isinstance(f.get("agents"), list) for f in out):
        raise Fail(f"GET /api/fleets: HTTP {st}, or not a list of fleets with their agents")
    return out


def list_fleets(c: Client) -> list[dict]:
    return [{**some(f, FLEET_FIELDS), "agents": [some(a, FLEET_AGENT_FIELDS) for a in f["agents"]]} for f in fleets_raw(c)]


def fleet_readiness(c: Client, installation: str) -> list[dict]:
    """The hub's word on this one installation (server/fleets/operator-readiness.ts). A count that is null is one it does not know."""
    st, out = c.api("GET", "/api/fleet-operator/readiness?" + urllib.parse.urlencode({"installationId": installation}))
    rows = out.get("items") if isinstance(out, dict) else None
    sites = [some(row, READINESS_FIELDS) for row in rows] if isinstance(rows, list) else []
    if (st != 200 or [s["installationId"] for s in sites] != [installation]
            or not all(isinstance(names, list) and all(isinstance(name, str) for name in names)
                       for names in (sites[0]["newFleetBlockers"], sites[0]["firstAgentBlockers"]))):
        raise Fail(f"GET /api/fleet-operator/readiness: HTTP {st}, or not this one installation with its blockers")
    return sites


def fleet_options(c: Client) -> list[dict]:
    st, out = c.api("GET", "/api/fleets/options")
    sites = out.get("installations") if isinstance(out, dict) else None
    if st != 200 or not isinstance(sites, list) or not all(isinstance(s, dict) and isinstance(s.get("templates"), list) for s in sites):
        raise Fail(f"GET /api/fleets/options: HTTP {st}, or not a list of installations with their templates")
    return [{**some(s, ("id", "name", "available", "capacity")), "templates": [some(t, ("id", "name")) for t in s["templates"]]}
            for s in sites]


def _coded(status, out) -> str:
    """What may be told of a hub's answer about a message: its status and its error code, never a word of its text."""
    code = out.get("code") if isinstance(out, dict) else None
    return f"HTTP {status}" + (f", {code}" if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,60}", code) else "")


def find_answer(c: Client, bus: str, thread: str, message: str | None) -> dict:
    """The one answer of a thread on this bus, by what Relay tells of every message without its text: nothing is
    opened for it. An answer is a readable direct message of a fleet agent to another message, and asks for nothing: a
    request, such as an agent's follow-up task, can be a reply too, and has an intent."""
    st, out = c.api("GET", f"/api/conversations/buses/{bus}/threads/{thread}")
    rows = out.get("messages") if isinstance(out, dict) else None
    if st != 200 or not isinstance(rows, list) or not all(isinstance(m, dict) for m in rows):
        raise Fail(f"read-report: the thread's messages: {_coded(st, out)}. Nothing was opened")
    found = [m for m in rows
             if m.get("status") == "current" and m.get("channelId") == bus and m.get("threadId") == thread
             and m.get("kind") == "direct" and m.get("intent", "unknown") is None and isinstance(m.get("replyTo"), str)
             and isinstance(m.get("sender"), dict) and m["sender"].get("kind") == "fleet"
             and UUID_RE.fullmatch(str(m.get("id"))) and epoch_s(m.get("createdAt"))]
    hits = [m for m in found if message in (None, m["id"])]
    more = out.get("nextCursor", "unknown") is not None  # Relay gives a thread's newest messages, and tells of older ones
    if len(hits) != 1 or (more and message is None):  # one answer on this page is not the only one in the thread
        listed = "; ".join(f"{m['id']} at {m['createdAt']}, {m.get('size')} bytes" for m in found) or "none"
        older = " among the newest messages, and the thread has older ones" if more else ""
        raise Fail(f"read-report: answers that fit: {len(hits)}{older}. Exactly one is needed (--message ID). "
                   f"The answers seen: {listed}. Nothing was opened")
    return hits[0]


def _summary(c: Client, bus: str, message: dict, view: dict) -> str:
    """The text of this one answer, which must have a report. Relay's record also has the start of the message that is
    answered (`excerpt`, server/conversations/bus.ts). It is dropped here."""
    st, out = c.api("POST", "/api/conversations/messages/records", {"channelId": bus, "ids": [message["id"]], "text": True}, view)
    rows = out.get("records") if isinstance(out, dict) else None
    row = rows[0] if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else {}
    if st != 200 or row.get("id") != message["id"] or not isinstance(row.get("body"), str):
        raise Fail(f"read-report: the answer's text: {_coded(st, out)}, or it is not there")
    if row.get("attachment") != "report":  # a task's brief is not read, and an answer may have no report
        raise Fail("read-report: the answer has no report")
    return row["body"]


def _report(c: Client, bus: str, message: dict, view: dict) -> dict:
    """The report of this one answer, with the scope of its task."""
    st, out = c.api("GET", f"/api/conversations/buses/{bus}/messages/{message['id']}/attachment", None, view)
    if (st != 200 or not isinstance(out, dict) or out.get("kind") != "report"
            or not isinstance(out.get("text"), str) or not isinstance(out.get("scope"), str)):
        raise Fail(f"read-report: the report: {_coded(st, out)}, or it is of another shape")
    return out


def close_text(c: Client, bus: str, message: str, view: dict, is_report: bool) -> str | None:
    """Hides the bus's text again for this view, then asks Relay whether it is closed. None when it is, else what was
    seen. Never raises. When the message is known to have a report, it asks for that once more: only the refusal for want
    of an opening counts. Else the attachment could be a task's brief, which is not read. Then it asks for the message's
    record without any text, whose `text` says whether this view has an opening."""
    seen = "nothing"
    for _ in range(2):  # hiding twice does no harm
        try:
            c.api("DELETE", f"/api/conversations/buses/{bus}/disclosure", None, view)
        except Exception:  # noqa: BLE001 - what the next read shows decides
            pass
        try:
            if is_report:
                st, out = c.api("GET", f"/api/conversations/buses/{bus}/messages/{message}/attachment", None, view)
                closed = st == 403 and isinstance(out, dict) and out.get("code") == "disclosure_required"
            else:
                st, out = c.api("POST", "/api/conversations/messages/records",
                                {"channelId": bus, "ids": [message], "text": False}, view)
                closed = st == 200 and isinstance(out, dict) and out.get("text") is False
        except Exception as e:  # noqa: BLE001 - whatever it is, there is a second try, and the outcome is told
            seen = _failure(e)
            continue
        if closed:
            return None
        seen = _coded(st, out)
    return seen


class OpenText:
    """Message text of one bus, open for the length of a `with`. Relay opens it for a whole bus, one person and one view, for
    ten minutes (server/conversations/disclosure.ts). Here the view is a new random id that nobody else has. Whatever ends
    the `with`, also an opening that failed, the text is closed again. Then `still` is None, or why that is not confirmed."""

    def __init__(self, c: Client, op: str, bus: str, message: str):
        self.c, self.op, self.bus, self.message = c, op, bus, message
        self.view = {"x-relay-view": str(uuid.uuid4())}
        # Until Relay has answered the opening, it may still carry it out, also after the DELETE and the read that follow it.
        # So they do not show then that the text is closed. An HTTP 5xx can be a gateway's, and is no such answer.
        self.unsure = "the opening got no answer"
        self.is_report = False  # until Relay's record of the message says so
        self.still = None

    def __enter__(self):
        try:  # from here on the text may be open
            st, out = self.c.api("POST", f"/api/conversations/buses/{self.bus}/disclosure", {}, self.view)
            self.unsure = f"the opening got {_coded(st, out)}" if st >= 500 else None
            if st != 200 or not isinstance(out, dict) or out.get("text") is not True:
                raise Fail(f"{self.op}: the text was not opened: {_coded(st, out)}")
            print(f"relay-admin-call: {self.op}: opened bus {self.bus}, at the latest until {_show(out.get('textUntil'))}",
                  file=sys.stderr)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.still = close_text(self.c, self.bus, self.message, self.view, self.is_report) or self.unsure
        print(f"relay-admin-call: {self.op}: " + ("closed again" if self.still is None else
              f"NOT CONFIRMED CLOSED ({self.still}): this identity loses access with its membership, which is taken away next; "
              "the opening itself ends after its ten minutes"), file=sys.stderr)


def read_report(c: Client, bus: str, thread: str, message: str | None) -> dict:
    """One answer with its report. Two reads use the opening, and it is closed before anything is handed out."""
    found = find_answer(c, bus, thread, message)
    with OpenText(c, "read-report", bus, found["id"]) as text:
        summary = _summary(c, bus, found, text.view)
        text.is_report = True
        report = _report(c, bus, found, text.view)
    if text.still is not None:
        raise Fail("read-report: the report is not handed out, because its opening was not confirmed closed")
    return {"version": 1, "kind": "relay-task-report", "threadId": found["threadId"], "messageId": found["id"],
            "sentAt": round(epoch_s(found["createdAt"]) * 1000), "scope": report["scope"], "summary": summary,
            "report": report["text"]}


def site_agent(c: Client, asked: dict) -> dict:
    """The agent that a task may go to: the only one of the approved site, ready, with the id AND the name that were asked
    for. Relay's list has no fleet and no agent that is deleted, and looks at every agent's readiness anew."""
    site, refused = asked["site"], "send-task: refused, nothing was opened or sent"
    here = [(f, a) for f in fleets_raw(c) if f.get("installationId") == site["id"] for a in f["agents"]]
    if len(here) != 1:
        raise Fail(f"{refused}: the approved site has {len(here)} agents, and exactly one is needed")
    fleet, agent = here[0][0], some(here[0][1], ("id", "name", "state", "principalId", "busId"))
    wrong = [what for what, right in (
        ("the site's name", fleet.get("installation") == site["name"]),
        ("the kind of the site", fleet.get("vmSite") is True),
        ("the fleet's state", fleet.get("state") == "active"),
        ("the agent's id", agent["id"] == asked["agentId"]),
        ("the agent's name", agent["name"] == asked["agentName"]),
        ("the agent's state", agent["state"] == "ready"),
        ("the agent's address", all(UUID_RE.fullmatch(str(agent[k])) for k in ("principalId", "busId")))) if not right]
    if wrong:
        raise Fail(f"{refused}: not as it has to be: {', '.join(wrong)}. The site's only agent is {_show(agent['id'])}, "
                   f"{_show(agent['name'])}, {_show(agent['state'])}")
    return agent


def starts_a_turn(c: Client, agent: dict, so_far: str = "nothing was opened or sent") -> None:
    """Whether a task starts a turn now, by Relay's own word, which has no text in it. Else it would only lie there."""
    st, out = c.api("GET", f"/api/conversations/buses/{agent['busId']}/messages/preflight?to={agent['principalId']}")
    rows = out.get("recipients") if isinstance(out, dict) else None
    row = rows[0] if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else {}
    if st != 200 or row.get("id") != agent["principalId"] or row.get("wake") is not True or out.get("blocked", "unknown") is not None:
        why = [str(v) for v in (row.get("reason"), out.get("blocked") if isinstance(out, dict) else None)
               if isinstance(v, str) and re.fullmatch("[a-z_-]{1,60}", v)]
        raise Fail(f"send-task: refused, {so_far}: it would start no turn now: {', '.join([_coded(st, out), *why])}")


# Relay has looked for the operation id, and found no message of it, before it refuses with one of these
# (server/conversations/person.ts, `postAsPerson`; attachments.ts, `checkTask`). Each is a 409 but reply_unavailable, a 404.
ID_IS_UNUSED = {"bus_off", "reply_unavailable", "member_paused", "member_removed", "recipient_unavailable", "no_recipients",
                "invalid_request"}


def _has_it(c: Client, agent: dict, asked: dict, view: dict) -> bool:
    """Whether Relay has a message with this operation id, from an earlier try. It is asked with a POST that cannot become a
    message: it names nobody, and answers a message that is not there, under a new random id. Relay looks for the operation id
    before it looks for that message. Used: another content has it (409, operation_reused). Not used: 404, reply_unavailable. Nothing
    is written for either one. Any other answer says nothing of the earlier try, also one of ID_IS_UNUSED: it can be about the shape
    of this question. That order is the whole proof, so relay-operator.py comes here for a repeat with --ask-relay alone."""
    st, out = c.api("POST", f"/api/conversations/buses/{agent['busId']}/messages", {
        "replyTo": str(uuid.uuid4()), "intent": "note", "operationId": asked["operationId"],
        "body": "Has this operation id a message? This one answers nothing, so it is refused."}, view)
    code = out.get("code") if isinstance(out, dict) else None
    if st == 409 and code == "operation_reused":
        return True
    if st == 404 and code == "reply_unavailable":
        return False
    raise Fail(f"send-task: refused, nothing was sent: Relay did not say whether it has the task of an earlier try: {_coded(st, out)}")


def _post_task(c: Client, agent: dict, asked: dict, view: dict, told: dict) -> None:
    """ONE POST, never repeated here. What Relay keeps of an operation id makes a second one harmless: the same content gets
    the first receipt, and another one a refusal (operation_reused)."""
    unused = told.pop("unused", False)  # what Relay has said already of the earlier tries
    told["outcome"] = "unknown"  # from here on Relay may have it
    try:
        st, out = c.api("POST", f"/api/conversations/buses/{agent['busId']}/messages", {
            "to": [agent["principalId"]], "intent": "instruction", "body": asked["message"], "operationId": asked["operationId"],
            "task": {"brief": asked["brief"], "scope": asked["scope"], "deadline": asked["deadline"]},
            **({"replyTo": asked["answerTo"]} if asked["answerTo"] else {})}, view)
    except Exception as e:  # noqa: BLE001 - Relay may have the task all the same
        raise NotConfirmed(f"send-task: the task got no answer: {_failure(e)}") from None
    if 400 <= st < 500:  # a refusal is rolled back, or came from in front of Relay
        code = out.get("code") if isinstance(out, dict) else None
        told.update(outcome="not sent", unused=unused or st in (404, 409) and code in ID_IS_UNUSED)
        raise Fail(f"send-task: refused: {_coded(st, out)}" + (
            ". Relay has a message with this operation id already, and its text, agent or deadline is another one"
            if code == "operation_reused" else ""))
    if st != 200 or not isinstance(out, dict) or not all(UUID_RE.fullmatch(str(out.get(k))) for k in ("id", "threadId")):
        raise NotConfirmed(f"send-task: the task got no receipt: {_coded(st, out)}")
    told.update(outcome="sent", busId=agent["busId"], threadId=out["threadId"], messageId=out["id"],
                sentAt=_scalar(out.get("createdAt")), replayed=out.get("replayed") is True)


def send_task(c: Client, asked: dict, told: dict) -> None:
    """One task to the one agent of the approved site. TOLD is what is known of it at every moment: the caller prints it,
    whatever this ends with. A repeat (`again`) asks Relay first whether it has the task of an earlier try. If it has, the agent
    may be busy with this very task, and the POST only gets the receipt. If it has not, this one is a first try after all."""
    agent = site_agent(c, asked)
    if not asked["again"]:
        starts_a_turn(c, agent)
    text = OpenText(c, "send-task", agent["busId"], asked["operationId"])  # no message has this id, which the check allows
    try:
        with text:
            if asked["again"] and not _has_it(c, agent, asked, text.view):
                told["unused"] = True
                so_far = "nothing was sent, and Relay has no message of an earlier try"
                if asked["deadline"] <= time.time() * 1000:
                    raise Fail(f"send-task: refused, {so_far}: the deadline of the first try has passed. The same command again sets a new one")
                starts_a_turn(c, agent, so_far)
            _post_task(c, agent, asked, text.view, told)
    finally:
        if text.still is not None:  # comes before every other outcome, and `told` has that one
            told["notClosed"] = True  # the exit code can be lost on its way, such as when the container runs out of time
            raise StillOpen(f"send-task: the opening was not confirmed closed. This try of the task: {told['outcome']}")


def _hand_out(told: dict) -> None:
    """send-task's line on stdout. When nobody takes it, what comes next runs all the same, and the exit code stands:
    relay-operator.py reads a line that is missing as an outcome that is not known."""
    try:
        print(json.dumps(told), flush=True)
    except (OSError, ValueError):
        with contextlib.suppress(OSError, ValueError):  # or Python's own flush at the end makes the exit code 120
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def key_view(k) -> dict:
    return {f: k.get(f) for f in KEY_FIELDS} if isinstance(k, dict) else {}


def list_keys(c: Client) -> list[dict]:
    st, out = c.api("GET", "/api/agent-keys")
    keys = out.get("keys") if isinstance(out, dict) else None
    if st != 200 or not isinstance(keys, list):
        raise Fail(f"GET /api/agent-keys: HTTP {st}")
    return [key_view(k) for k in keys if isinstance(k, dict)]


def key_matches(k: dict, text: str) -> bool:
    t = text.lower()
    return any(t in str(k.get(f) or "").lower() for f in ("id", "name", "principalName", "reportedHost"))


def epoch_s(v) -> float | None:
    """A view timestamp (ISO 8601 text, or epoch milliseconds) in epoch seconds; None when absent or unreadable."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 1000
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def revoke_refusal(key: dict | None, name: str, host: str | None, now: float,
                   allow_recent: bool = False) -> str | None:
    """Why revoke-agent-key must not send the DELETE, or None. Name and host guard a mistyped ID; the
    last-use window guards a key that an agent may still be using (a revoke cannot be undone)."""
    if key is None:
        return "no agent key has this ID"
    if key.get("name") != name:
        return f"the key's name is {key.get('name')!r}, not {name!r}"
    if host is not None and key.get("reportedHost") != host:
        return f"the key's reported host is {key.get('reportedHost')!r}, not {host!r}"
    if key.get("state") == "revoked" or key.get("revokedAt"):
        return "the key is already revoked"
    last = epoch_s(key.get("lastUsedAt"))
    if not allow_recent and key.get("lastUsedAt") is not None and last is None:  # fail closed on an unknown format
        return (f"cannot read the key's lastUsedAt {key.get('lastUsedAt')!r}, so recent use cannot be ruled out; "
                "confirm with its owner, then pass --allow-recently-used")
    if not allow_recent and last is not None and now - last < RECENT_USE_S:
        return (f"the key was used {int((now - last) // 60)} min ago (lastUsedAt {key.get('lastUsedAt')}), within "
                f"{RECENT_USE_S // 3600} h; confirm with its owner, then pass --allow-recently-used")
    return None


def revoke_key(c: Client, key_id: str, name: str, host: str | None, allow_recent: bool = False,
               now: float | None = None) -> dict:
    """Refuses before sending (Fail), or sends ONE DELETE and returns a report whose `revoked` is decided by a
    read-back only: True, False, or None when the read-back failed. It never raises once the DELETE is sent,
    so the caller always prints what was sent and what is known."""
    before = next((k for k in list_keys(c) if k.get("id") == key_id), None)
    why = revoke_refusal(before, name, host, time.time() if now is None else now, allow_recent)
    if why:
        raise Fail(f"revoke-agent-key: refused, nothing sent: {why}")
    report: dict = {"before": before}
    try:
        st, out = c.api("DELETE", f"/api/agent-keys/{key_id}")
        report["delete"] = {"status": st, "body": redact(out)}
        if st != 200 or not isinstance(out, dict) or out.get("keyId") != key_id:
            report["delete"]["unexpected"] = True  # reported; the read-back still decides
    except Exception as e:  # noqa: BLE001 - a timeout or reset after sending: the DELETE may have committed
        report["delete"] = {"status": None, "error": _failure(e)}
    try:
        after = next((k for k in list_keys(c) if k.get("id") == key_id), None)
    except Exception as e:  # noqa: BLE001
        report.update(after=None, revoked=None, readBackError=_failure(e))
        return report
    report["after"] = after
    report["revoked"] = bool(after) and after.get("state") == "revoked" and bool(after.get("revokedAt"))
    return report


def _call(c: Client, method: str, path: str, payload: dict | None = None) -> dict:
    """One mutating call whose outcome a read-back decides: never raises, records a transport error instead."""
    try:
        st, out = c.api(method, path, payload)
        return {"status": st, "body": redact(out)}
    except Exception as e:  # noqa: BLE001 - a timeout or reset after sending: the change may have committed
        return {"status": None, "error": _failure(e)}


def _failure(e: Exception) -> str:
    """How every report and every line names an exception. A network failure (OSError: a timeout, a reset, a URLError; and
    IncompleteRead) and this tool's own (Fail): the type and the words. Any other: the type and the place, which is the last
    line of this file that it came through, such as `KeyError (relay-admin-call.py:512)`."""
    if isinstance(e, (OSError, http.client.IncompleteRead, Fail)):
        return f"{type(e).__name__}: {e}"[:200]
    here = _failure.__code__.co_filename
    lines = [line for frame, line in traceback.walk_tb(e.__traceback__) if frame.f_code.co_filename == here]
    return type(e).__name__ + (f" ({os.path.basename(here)}:{lines[-1]})" if lines else "")


def _read_back(fn):
    """(value, None) or (None, error text): a read-back failure is reported, never raised, once something was sent."""
    try:
        return fn(), None
    except Exception as e:  # noqa: BLE001
        return None, _failure(e)


# ---- holder observation (Relay v0.25.5: server/agent-sessions/holder-observation.ts) ----
OBS_FIELDS = ("holderId", "journalId", "observedAt", "admissionPaused", "nativeStateReady", "lastSequence",
              "journalBytes", "stale", "ingestedSequence", "openHolderSessions", "liveLaunches")
HOLDER_KEYS = ("holderId", "journalId", "observedAt")


def get_observation(c: Client, connector: str):
    """The connector's holder observation projected to OBS_FIELDS, or None. The hub always sends the `observation`
    key; a reply without it is refused rather than read as "absent", and a present observation must be an object
    carrying every HOLDER_KEYS field (a missing field is never read as null)."""
    st, out = c.api("GET", f"/api/connectors/{connector}/holder-observation")
    if st != 200 or not isinstance(out, dict) or "observation" not in out:
        raise Fail(f"GET holder-observation: HTTP {st}, or the reply has no 'observation' key")
    o = out["observation"]
    if o is None:
        return None
    if not isinstance(o, dict) or any(k not in o for k in HOLDER_KEYS):
        raise Fail("GET holder-observation: the observation lacks holderId, journalId or observedAt")
    return {f: o.get(f) for f in OBS_FIELDS}


def retire_observation(c: Client, connector: str, holder: str, journal: str | None, observed_at: str, reason: str,
                       op_id: str) -> dict:
    """Refuses before sending (Fail) when an observation is present and differs. With none present it still sends:
    only the hub can tell a replay of this operationId (200, replayed) from an absent row (404). Once sent, the
    report's `retired` is decided by the reply AND a read-back; it never raises after sending."""
    before = get_observation(c, connector)
    want = dict(zip(HOLDER_KEYS, (holder, journal, observed_at)))
    if before is not None:
        diff = {k: before[k] for k in HOLDER_KEYS if before[k] != want[k]}
        if diff:
            raise Fail(f"retire-holder-observation: refused, nothing sent: the current observation differs: {json.dumps(diff)}")
    r = _call(c, "POST", f"/api/connectors/{connector}/holder-observation/retire",
              {"operationId": op_id, **want, "reason": reason})
    after, err = _read_back(lambda: get_observation(c, connector))
    body = r.get("body")
    ok_reply = (r.get("status") == 200 and isinstance(body, dict) and "observation" in body
                and body["observation"] is None and body.get("operationId") == op_id)
    report = {**r, "operationId": op_id, "before": before, "after": after,
              "retired": None if err else (ok_reply and after is None)}
    if err:
        report["readBackError"] = err
    return report


def outcome_kind(status, read_back_ok: bool) -> str:
    """`refused`: the hub answered 4xx, a definite refusal, so retrying the same request cannot help.
    `ambiguous`: no answer, a 5xx, or a failed read-back, so the change may or may not have committed."""
    if isinstance(status, int) and 400 <= status < 500 and read_back_ok:
        return "refused"
    return "ambiguous"


# ---- launch profiles (server/agent-sessions/profiles.ts) ----
PROFILE_FIELDS = ("id", "revision", "connector_id", "name", "enabled", "created_at")


def list_profiles(c: Client) -> list[dict]:
    st, out = c.api("GET", "/api/agent-profiles")
    if st != 200 or not isinstance(out, list):
        raise Fail(f"GET /api/agent-profiles: HTTP {st}")
    return [{f: p.get(f) for f in PROFILE_FIELDS} for p in out if isinstance(p, dict)]


def revoke_profile(c: Client, pid: str, rev: int, name: str, verify_only: bool = False) -> dict:
    """Revokes one enabled revision (refusing before sending on any mismatch), or with verify_only sends nothing and
    reports whether that revision already reads disabled: the way to confirm an ambiguous earlier revoke."""
    find = lambda: next((p for p in list_profiles(c) if p["id"] == pid and p["revision"] == rev), None)  # noqa: E731
    before = find()
    if before is None:
        raise Fail("revoke-launch-profile: refused, nothing sent: no such profile revision")
    if before["name"] != name:
        raise Fail(f"revoke-launch-profile: refused, nothing sent: the name is {before['name']!r}, not {name!r}")
    if verify_only:
        return {"sent": False, "before": before, "after": before, "revoked": before["enabled"] is False}
    if before["enabled"] is not True:
        raise Fail(f"revoke-launch-profile: refused, nothing sent: enabled is {before['enabled']!r}, not true "
                   "(use --verify-only to confirm an earlier revoke)")
    r = _call(c, "POST", f"/api/agent-profiles/{pid}/revisions/{rev}/revoke", {})
    after, err = _read_back(find)
    report = {**r, "sent": True, "before": before, "after": after,
              "revoked": None if err else (bool(after) and after.get("enabled") is False)}
    if err:
        report["readBackError"] = err
    return report


# ---- Router credential bindings (server/router-credentials) ----
BINDING_FIELDS = ("id", "name", "host_id", "grant_spec", "enabled", "revision", "generation", "state", "updated_at")
CREDENTIAL_FIELDS = ("id", "binding_id", "generation", "state", "revoke_requested", "remote_acknowledged",
                     "cleanup_pending", "failure_code", "updated_at")
# router_credential_bindings.state (migration 008): the states a revoke may start from, and the revoking ones.
BINDING_REVOCABLE = ("requested", "installing", "ready", "rotation_pending", "failed", "unknown")
BINDING_REVOKING = ("revocation_pending", "revoked")


def router_inventory(c: Client, bid: str) -> tuple[dict | None, list[dict]]:
    st, out = c.api("GET", "/api/router-credentials")
    # Both lists must be present: a missing or null credential inventory is an incomplete reply, never "no
    # credentials" (the procedure relies on this list to verify the Router-side cleanup).
    if (st != 200 or not isinstance(out, dict) or not isinstance(out.get("bindings"), list)
            or not isinstance(out.get("credentials"), list)):
        raise Fail(f"GET /api/router-credentials: HTTP {st}, or bindings/credentials missing")
    b = next((x for x in out["bindings"] if isinstance(x, dict) and x.get("id") == bid), None)
    creds = [{f: x.get(f) for f in CREDENTIAL_FIELDS} for x in out["credentials"]
             if isinstance(x, dict) and x.get("binding_id") == bid]
    return ({f: b.get(f) for f in BINDING_FIELDS} if b else None), creds


def binding_identity_refusal(b: dict | None, name: str, route: str, host: str | None) -> str | None:
    if b is None:
        return "no such binding"
    if b.get("name") != name:
        return f"the name is {b.get('name')!r}, not {name!r}"
    routes = b["grant_spec"].get("routes") if isinstance(b.get("grant_spec"), dict) else None
    if routes != [route]:
        return f"the binding's routes are {routes!r}, not exactly [{route!r}]"
    if host is not None and b.get("host_id") != host:
        return f"the host is {b.get('host_id')!r}, not {host!r}"
    return None


def binding_refusal(b: dict | None, name: str, route: str, revision: int, host: str | None) -> str | None:
    """Why a revoke must not be sent: identity, revision, and a state that is present and revocable with enabled
    exactly true (a missing or null field fails closed)."""
    why = binding_identity_refusal(b, name, route, host)
    if why:
        return why
    if b.get("revision") != revision:
        return f"the revision is {b.get('revision')!r}, not {revision}"
    if b.get("state") in BINDING_REVOKING:
        return f"the binding is already {b.get('state')!r} (use --verify-only to confirm an earlier revoke)"
    if b.get("state") not in BINDING_REVOCABLE:
        return f"the binding's state is {b.get('state')!r}, not a known revocable state"
    if b.get("enabled") is not True:
        return f"enabled is {b.get('enabled')!r}, not true"
    return None


def revoke_binding(c: Client, bid: str, name: str, route: str, revision: int, host: str | None, op_id: str,
                   verify_only: bool = False) -> dict:
    before, before_creds = router_inventory(c, bid)
    revoking = lambda x: bool(x) and x.get("state") in BINDING_REVOKING and x.get("enabled") is False  # noqa: E731
    if verify_only:
        why = binding_identity_refusal(before, name, route, host)
        if why:
            raise Fail(f"revoke-router-binding --verify-only: {why}")
        return {"sent": False, "before": before, "after": before, "credentials": before_creds,
                "accepted": revoking(before)}
    why = binding_refusal(before, name, route, revision, host)
    if why:
        raise Fail(f"revoke-router-binding: refused, nothing sent: {why}")
    r = _call(c, "POST", f"/api/router-credentials/{bid}/revoke", {"operationId": op_id, "revision": revision})
    inv, err = _read_back(lambda: router_inventory(c, bid))
    after, creds = inv if inv else (None, [])
    report = {**r, "sent": True, "operationId": op_id, "before": before, "credentialsBefore": before_creds,
              "after": after, "credentials": creds,
              # Accepted = the hub took the revocation: the Router-side cleanup settles later (check it, as the
              # procedure's gate does, until every credential is acknowledged with no cleanup pending).
              "accepted": None if err else revoking(after)}
    if err:
        report["readBackError"] = err
    return report


# ---- Fleet hosts (server/access.ts: GET /api/connectors; DELETE /api/connectors/:id -> host.delete in
# server/actions/hosts.ts -> deleteHost in server/host-decisions.ts) ----
HOST_FIELDS = ("id", "name", "access_state", "revoked", "online", "lifecycle_owner", "environment_name",
               "environment_slot", "revision", "created_at", "last_seen", "requested_at", "decided_at",
               "authority_expires_at")
HOST_META_FIELDS = ("version", "platform", "scope", "provider", "installationId", "environmentId", "workerId")
AGENT_FIELDS = ("id", "name", "display_name", "status", "runtime", "worker_name", "updated_at")
DELETE_BODY_FIELDS = ("ok", "error", "code", "message", "statusCode")  # all a host DELETE answers prints
HOST_IDLE_S = 7 * 24 * 3600  # delete-host refuses a host with any activity more recent than this, unless an owner
# decision covers it: one with anyActivity for any offline host, otherwise only a host that provably cannot come
# back (host_refusal, ended_refusal)
DELETABLE_STATES = ("approved", "blocked", "expired")  # a live `pending` request is a decision, not a cleanup
LIFECYCLE_OWNERS = ("external", "relay-environment")
HOLDER_SESSION_LIMIT = 100  # GET /api/agent-sessions' maximum page; a full page cannot prove a host has none
HOST_ROW_KEYS = ("last_seen", "requested_at", "decided_at", "lifecycle_owner", "metadata")  # present, may be null
CONSUMER_STATES = ("active", "released", "blocked")  # migrations/017_router_consumers.sql; anything else refuses
CONSUMER_DONE = ("released", "blocked")  # a consumer naming the host in any other state refuses
ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")
UUID_ANY_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ENDED_PHASE = "no-environment"  # a worker that is not removed has no live environment (service.ts phase)
REMOVED_PHASES = ("removed", "removed-retained", "cleanup-pending")  # service.ts phase of a removed worker
MAX_SAFE_MS = 2 ** 53 - 1
# Owner decisions delete-host --owner-decision accepts. Each lifts the researcher refusal below and allows a host
# active within HOST_IDLE_S: with anyActivity any offline host, otherwise only one that provably cannot come back
# (host_refusal, ended_refusal). Never the dev-workers.
# `externalHosts` names, by id and exact name, the hosts outside Relay environments a decision covers while recent:
# such a host has no worker whose end could be read, so only the decision itself can cover it.
OWNER_DECISIONS = {
    "2026-12-20-fleet-cleanup": {
        "text": "the owner, 2026-12-20 about 14:45Z: the researcher agents and every blocked, offline host of an "
                "ended worker in Fleet are obsolete, verify-7a-20261216 included",
        "externalHosts": {"d4a7cb23-7ba3-4ccf-ae7a-dac2ef0da0b9": "verify-7a-20261216"},
        # the operator's exception for this decision, 2026-12-20 15:20Z: a REMOVED worker's environment that is
        # stopped (provider stopped or absent) counts as ended too; its retained storage is left alone
        "stoppedWhenRemoved": True,
    },
    # The owner's order, 2026-12-20 about 15:23Z: "remove everything excepting the dev workers". `anyActivity`
    # drops the 7-day rule and the ended-environment evidence: the dev-worker protection, the pins, the offline
    # host and agents, the dependency checks, the re-read and the other-hosts diff remain.
    "2026-12-20-owner-remove-all-but-dev-workers": {
        "text": "the owner, 2026-12-20 about 15:23Z: remove every Fleet host except the four dev-workers",
        "anyActivity": True,
    },
}
# Never deleted by this tool, whatever the decision (the operator's protect list, 2026-12-20): the dev-worker
# connectors are live estate; dev-worker-1's is also the canary holder's host.
DEV_WORKER_HOSTS = {
    "b3b1be1a-275c-4a2e-b515-428b39c43171": "dev-worker-1 (and the canary holder's host)",
    "14123362-bf10-4193-b38a-23bfb8d7ba27": "dev-worker-2",
    "47405392-9848-4bb8-bc4d-974a589fd2d9": "dev-worker-3",
    "a7366b7a-5876-4f42-a6e2-ef98672e2661": "dev-worker-4",
}
DEV_WORKER_NAME = re.compile(r"^dev-worker", re.IGNORECASE)  # a second, never-lifted check: a dev-worker host that
# re-enrolled under another id still carries the name (host name, or an agent's worker_name)
# The owner's researcher agents and their hosts: refused unless --owner-decision names a decision that covers
# them. Pinned by host id AND by worker id, and refused by a researcher worker name too.
RESEARCHER_HOSTS = {
    "ca5b3327-af99-43b1-b1f6-eb151b7dba77": "researcher-agent1's host",
    "7dbf6248-3155-4ef9-85d9-af6cc353f68f": "researcher-1's host",
    "261cb38c-7714-4eef-b407-67a0fbc745e2": "researcher-2's host",
    "ac37d823-cc50-4030-97b5-ef14f34adaae": "researcher-3's host",
    "82f8176a-92b7-4e94-9103-d2f2c2542f22": "researcher-4's host",
    "e44eca18-c3b5-451d-81ac-fa2e985f406c": "researcher-new-1's host",
}
PROTECTED_HOSTS = {**DEV_WORKER_HOSTS, **RESEARCHER_HOSTS}
PROTECTED_WORKERS = {  # a Relay environment host's metadata.workerId
    "1ffacbef-de47-4d6c-a429-abd83281bd8f": "researcher-1",
    "10efb497-95bc-48ee-905c-5e3fb9ac125b": "researcher-2",
    "9a6f4877-6e04-488d-b496-419faadefc98": "researcher-3",
    "99f9bef6-ecd2-492b-879c-aa541d111b1a": "researcher-4",
    "b75d48d6-0581-4cb3-8110-015b68023dcf": "researcher-agent1",
    "f13b268f-2c35-421d-914f-7fbbefe3e533": "researcher-new-1",
}
PROTECTED_WORKER_NAME = re.compile(r"^researcher", re.IGNORECASE)
# Owner decisions remove-cluster-agent --owner-decision accepts. Each names the agents it covers by worker id, with
# the exact name and installation; nothing else is removable by this op. Relay (v0.28.0, server/workers/clusters/
# lifecycle.ts clusterAgentAction) runs such a Remove inside the request unless claimOperation sets a final cutoff,
# which defers it to sweepClusterEnds: that can complete it later as a cluster-end-job on behalf of the caller, with no
# admin role needed (service.ts), so revoking this identity does not cancel it. The cutoff needs a live lease, and
# `deleted` does NOT imply an expired one (agentState decides it first), so the op itself requires the agent's leases
# expired. It also checks every linked environment for storage (the cluster list covers only the current one). Run the
# #1003-style read-only inventory first for a new decision too: the op cannot see another actor's pending final Remove.
REMOVE_DECISIONS = {
    "2026-12-23-relay-1003-ended-researchers": {
        "text": "the owner, 2026-12-23 about 13:10Z, directly to the operator: remove the six ended researcher agents "
                "Relay #1003 lists (researcher-1..4 on ailab-k8s-2, researcher-agent1 on ailab-k8s-1, "
                "researcher-new-1 on ailab-k8s-3)",
        "agents": {
            "1ffacbef-de47-4d6c-a429-abd83281bd8f": ("researcher-1", "df04a441-05c6-48ce-99bf-24a253efb9bf"),
            "10efb497-95bc-48ee-905c-5e3fb9ac125b": ("researcher-2", "df04a441-05c6-48ce-99bf-24a253efb9bf"),
            "9a6f4877-6e04-488d-b496-419faadefc98": ("researcher-3", "df04a441-05c6-48ce-99bf-24a253efb9bf"),
            "99f9bef6-ecd2-492b-879c-aa541d111b1a": ("researcher-4", "df04a441-05c6-48ce-99bf-24a253efb9bf"),
            "b75d48d6-0581-4cb3-8110-015b68023dcf": ("researcher-agent1", "581e19fb-34f7-4d7a-83a7-bf6d15651311"),
            "f13b268f-2c35-421d-914f-7fbbefe3e533": ("researcher-new-1", "bb258def-09c2-43fd-a206-55f01b21577c"),
        },
    },
}
# The namespace of remove-cluster-agent's operation ids: uuid5(REMOVE_NS, "KEY/WORKER"), so a rerun after an unknown
# outcome replays the same Remove (the hub keys an operation on the caller and its id). A Remove that failed in its
# own transaction does not use the id up: its receipt (worker_operations, service.ts record) rolls back with it, and the
# cluster_agent_operations row binds only the worker and the action (lifecycle.ts claimOperation). A final cutoff does:
# claimOperation returns it even once settled, so after a deferral the sweep settled without removing, every rerun under
# this decision only replays it, and the agent needs a new decision key.
REMOVE_NS = uuid.UUID("0b6f3c1e-5d0a-4c0e-9a51-1003c1a5a9e1")
# What remove-cluster-agent prints of a ClusterAgentView (lifecycle.ts agentRows); each value is checked for its shape.
CLUSTER_AGENT_FIELDS = ("workerId", "name", "state", "removed", "holdsStorage", "pendingOperationIds", "deletedAt",
                        "leaseExpiresAt", "slot")
# Owner decisions approve-host --owner-decision accepts, each with the exact names of the hosts it lets this tool
# approve; nothing else is approvable, so while there is none this tool approves no host. They are apart from
# OWNER_DECISIONS on purpose: delete-host and batch-delete-hosts accept every key of that one. An entry has `text` (the
# owner's words, or the act of theirs that it rests on, and when), `hosts` (the exact names), `account` (the one their
# connectors run as), `granted` and `notAfter`. It approves only while `granted` is true, and only until `notAfter`:
# without either it approves nothing. It is taken out once all its hosts are approved; docs/runbooks/relay.md says what
# was approved this way.
APPROVE_DECISIONS: dict[str, dict] = {}
APPROVE_MARGIN_S = 60  # approve-host refuses a request that ends sooner: this clock may be behind the hub's
APPROVE_SOCKETS = {"default": [""]}  # --expect-sockets: metadata.sockets of a request for the default socket only
APPROVE_FIELDS = ("id", "name", "access_state", "revoked", "revision", "lifecycle_owner", "owner_id", "requested_at",
                  "expires_at", "decided_at", "last_seen", "online")
APPROVE_META_FIELDS = ("version", "platform", "scope", "account")
APPROVE_BODY_FIELDS = (*DELETE_BODY_FIELDS, "id", "name", "access_state", "revoked", "revision")


def iso_epoch(v) -> float | None:
    """A hub timestamp (ISO 8601 with a zone, as Fastify serializes a timestamptz) in epoch seconds; None for anything
    else: numbers, naive or malformed text, non-finite values."""
    if not isinstance(v, str) or not ISO_TS_RE.fullmatch(v):
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return None
    return t if math.isfinite(t) else None


def _host_row_ok(h) -> bool:
    """The shape server/access.ts sends for every host (hostColumns plus lifecycle_owner and online)."""
    return (isinstance(h, dict) and isinstance(h.get("id"), str) and UUID_RE.fullmatch(h["id"]) is not None
            and isinstance(h.get("name"), str) and isinstance(h.get("access_state"), str)
            and isinstance(h.get("revision"), int) and not isinstance(h.get("revision"), bool)
            and isinstance(h.get("online"), bool) and isinstance(h.get("created_at"), str)
            and all(k in h for k in HOST_ROW_KEYS)
            and all(h[k] is None or isinstance(h[k], str) for k in ("last_seen", "requested_at", "decided_at")))


def list_hosts_raw(c: Client) -> list[dict]:
    """Every row must have the hub's host shape (_host_row_ok) and a unique lowercase UUID id (the hub's Postgres
    form), on every read, the read-back included: an inventory that is incomplete or ambiguous is refused, never
    filtered."""
    st, out = c.api("GET", "/api/connectors")
    if st != 200 or not isinstance(out, list):
        raise Fail(f"GET /api/connectors: HTTP {st}")
    seen: set[str] = set()
    for h in out:
        if not _host_row_ok(h) or h["id"] in seen:
            raise Fail("GET /api/connectors: a row lacks the hub's host shape (a unique UUID id, name, "
                       "access_state, revision, online, created_at, last_seen, requested_at, decided_at, "
                       "lifecycle_owner, metadata)")
        seen.add(h["id"])
    return out


def list_agents_raw(c: Client) -> list[dict]:
    """Every row must be an object with a unique lowercase UUID id, a UUID connector_id, a text status and the
    worker_name (text or null) and updated_at keys: a malformed row could hide a busy or protected agent, so it
    refuses the whole inventory."""
    st, out = c.api("GET", "/api/agents")
    if st != 200 or not isinstance(out, list):
        raise Fail(f"GET /api/agents: HTTP {st}")
    seen: set[str] = set()
    for a in out:
        ok = (isinstance(a, dict) and all(isinstance(a.get(k), str) and UUID_RE.fullmatch(a[k])
                                          for k in ("id", "connector_id"))
              and isinstance(a.get("status"), str) and "updated_at" in a and "worker_name" in a
              and (a["worker_name"] is None or isinstance(a["worker_name"], str)) and a["id"] not in seen)
        if not ok:
            raise Fail("GET /api/agents: a row is not an object with a unique UUID id, a UUID connector_id, a text "
                       "status, worker_name and updated_at")
        seen.add(a["id"])
    return out


def _scalar(v):
    return v if v is None or isinstance(v, (str, int, float, bool)) else "<non-scalar>"


def _show(v) -> str:
    """An unvalidated hub value inside a refusal message: scalars only, and short."""
    return repr(_scalar(v))[:80]


def host_view(h: dict, agents: list[dict]) -> dict:
    """What list-hosts and delete-host print of a host: the hub's host fields (it never sends a token hash), a few
    scalar metadata fields, and its agents reduced to AGENT_FIELDS (no task text)."""
    meta = h.get("metadata") if isinstance(h.get("metadata"), dict) else {}
    return {**{f: _scalar(h.get(f)) for f in HOST_FIELDS},
            "meta": {f: _scalar(meta.get(f)) for f in HOST_META_FIELDS},
            "agents": [{f: _scalar(a.get(f)) for f in AGENT_FIELDS} for a in agents
                       if a.get("connector_id") == h.get("id")]}


def host_matches(v: dict, text: str) -> bool:
    t = text.lower()
    fields = [v.get("id"), v.get("name"), v.get("environment_name"), v["meta"].get("workerId"),
              v["meta"].get("environmentId"), *(a.get("worker_name") for a in v["agents"])]
    return any(t in str(x or "").lower() for x in fields)


def latest_activity(h: dict, mine: list[dict]) -> tuple[float | None, str | None]:
    """The host's latest activity in epoch seconds: its heartbeat (or, never seen, its creation), a reopened request,
    a decision, and every agent update. (None, why) when any of them cannot be read."""
    stamps = [("last_seen", h["last_seen"])] if h["last_seen"] is not None else [("created_at", h["created_at"])]
    stamps += [(f, h[f]) for f in ("requested_at", "decided_at") if h[f] is not None]
    stamps += [(f"agent {_show(a.get('name'))} updated_at", a["updated_at"]) for a in mine]
    latest = None
    for field, value in stamps:
        at = iso_epoch(value)
        if at is None:
            return None, f"cannot read the host's {field} {_show(value)}, so recent activity cannot be ruled out"
        latest = at if latest is None else max(latest, at)
    return latest, None


def host_refusal(h: dict | None, agents: list[dict], name: str, revision: int, last_seen: str | None,
                 now: float, decision: str | None = None) -> str | None:
    """Why delete-host must not send the DELETE, or None (the host's own row; dependencies, and for a recent host
    under an owner decision its worker, are checked apart). Any missing, null or unreadable field that a check needs
    refuses (fail closed)."""
    if h is None:
        return "no host has this ID"
    hid = h["id"]
    if hid in DEV_WORKER_HOSTS:
        return f"the host is protected ({DEV_WORKER_HOSTS[hid]})"
    if isinstance(h.get("name"), str) and DEV_WORKER_NAME.match(h["name"]):
        return f"the host is named like a dev-worker ({_show(h['name'])}): protected under any id"
    if any(isinstance(a.get("worker_name"), str) and DEV_WORKER_NAME.match(a["worker_name"])
           for a in agents if a["connector_id"] == hid):
        return "an agent on the host belongs to a dev-worker: protected under any id"
    if hid in RESEARCHER_HOSTS and decision is None:
        return f"the host is protected ({RESEARCHER_HOSTS[hid]}): the owner's call (--owner-decision)"
    mine = [a for a in agents if a["connector_id"] == hid]
    meta = h.get("metadata")
    if not isinstance(meta, dict):
        return "the host's metadata is missing, so its worker cannot be established"
    worker = meta.get("workerId")
    if worker is not None and not (isinstance(worker, str) and UUID_ANY_RE.fullmatch(worker)):
        return "the host's metadata.workerId is not a UUID"
    if decision is None and isinstance(worker, str) and worker.lower() in PROTECTED_WORKERS:
        return (f"the host belongs to a protected agent ({PROTECTED_WORKERS[worker.lower()]}): the owner's call "
                "(--owner-decision)")
    named = [a.get("worker_name") for a in mine if isinstance(a.get("worker_name"), str)]
    if decision is None and any(PROTECTED_WORKER_NAME.match(n) for n in named):
        return "an agent on the host belongs to a researcher worker: the owner's call (--owner-decision)"
    if h.get("lifecycle_owner") not in LIFECYCLE_OWNERS:
        return (f"the host's lifecycle_owner is {_show(h.get('lifecycle_owner'))}, not one of "
                f"{', '.join(LIFECYCLE_OWNERS)}")
    if h["lifecycle_owner"] == "relay-environment" and worker is None:
        return "a Relay environment's host without a metadata.workerId: its worker cannot be established"
    if h.get("name") != name:
        return f"the host's name is {_show(h.get('name'))}, not {name!r}"
    if h["revision"] != revision:
        return f"the host's revision is {_show(h.get('revision'))}, not the reviewed {revision}"
    if h["last_seen"] != last_seen:
        return f"the host's last_seen is {_show(h['last_seen'])}, not the reviewed {last_seen!r}: it changed since"
    if h.get("online") is not False:
        return f"the hub does not report the host offline (online={_show(h.get('online'))})"
    if h.get("access_state") not in DELETABLE_STATES:
        return f"the host's access state is {_show(h.get('access_state'))}, not one of {', '.join(DELETABLE_STATES)}"
    busy = [a for a in mine if a["status"] != "offline"]
    if busy:
        return "agents on the host are not offline: " + ", ".join(f"{_show(a.get('name'))}={_show(a['status'])}"
                                                                 for a in busy)
    latest, why = latest_activity(h, mine)
    if why:
        return why
    if now - latest < HOST_IDLE_S:
        recent = (f"the host's latest activity was {(now - latest) / 86400:.2f} days ago, within "
                  f"{HOST_IDLE_S // 86400} days")
        if decision is None:
            return recent
        if OWNER_DECISIONS.get(decision, {}).get("anyActivity") is True:
            return None  # the owner's order covers any activity; online and agents were refused above
        # Under an owner decision a recent host may go only when it can never reconnect (credentials revoked,
        # access blocked). A Relay environment's host then needs its own environment ended (ended_refusal, read
        # from the hub); a host outside Relay environments has no worker to read, so the decision must name it, and
        # it must carry no agent records.
        if h.get("revoked") is not True or h.get("access_state") != "blocked":
            return recent + ", and it is not both revoked and blocked"
        if h["lifecycle_owner"] == "external":
            named = OWNER_DECISIONS.get(decision, {}).get("externalHosts", {})
            if named.get(hid) != h["name"]:
                return recent + ", and the owner decision does not name this host outside Relay environments"
            if mine:
                return recent + ", and agent records remain on this host outside Relay environments"
    return None


def _env_ok(e) -> bool:
    return (isinstance(e, dict) and isinstance(e.get("id"), str) and UUID_RE.fullmatch(e["id"]) is not None
            and isinstance(e.get("state"), str) and isinstance(e.get("current"), bool) and "providerState" in e
            and (e["providerState"] is None or isinstance(e["providerState"], str))
            and isinstance(e.get("unsettledOperations"), int) and not isinstance(e["unsettledOperations"], bool)
            and e["unsettledOperations"] >= 0)


def env_ended(e: dict, stopped_ok: bool = False) -> bool:
    """An environment that is gone: destroyed or failed, with its provider absent (a provider still reported running
    or stopped contradicts it; failed+absent is Relay's own reading of an ended create, service.ts). A stopped one is
    not, whatever the provider reports (its workspace may be retained),
    unless `stopped_ok`: a decision's stoppedWhenRemoved, for a removed worker, with the provider stopped or absent."""
    return ((e["state"] in ("destroyed", "failed") and e["providerState"] == "absent")
            or (stopped_ok and e["state"] == "stopped" and e["providerState"] in ("stopped", "absent")))


def _ms_ok(v) -> bool:  # Relay's UnixMillis: a positive safe integer
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v <= MAX_SAFE_MS


def ended_refusal(c: Client, h: dict, mine: list[dict], decision: str | None = None) -> str | None:
    """For a recent Relay environment host under an owner decision: why its own environment is not provably ended,
    or None. Read live from GET /api/workers/:workerId (Relay's worker view; removed workers included). The worker
    must be removed (removedAt set, phase removed, removed-retained or cleanup-pending), or not removed with no live
    environment (phase no-environment, and its current environment, if any, ended); the host's own environment must
    be listed once under it, ended (env_ended; stopped counts for a removed worker when the decision says
    stoppedWhenRemoved), with no operation unsettled on it. Every agent on a host belongs to
    it through the host's one enrollment, so the host's worker is every agent's worker; an agent whose worker_name
    names another worker refuses. A malformed, contradictory or foreign worker view raises (Fail)."""
    meta = h["metadata"]
    ids = {k: meta.get(k) for k in ("installationId", "workerId", "environmentId")}
    if not all(isinstance(v, str) and UUID_ANY_RE.fullmatch(v) for v in ids.values()):
        return "the host's metadata lacks a UUID installationId, workerId or environmentId"
    inst, worker, env = (ids[k].lower() for k in ("installationId", "workerId", "environmentId"))
    st, w = c.api("GET", f"/api/workers/{worker}")
    envs = w.get("environments") if isinstance(w, dict) else None
    removed = w.get("removedAt") if isinstance(w, dict) else None
    ok = (st == 200 and isinstance(w, dict) and w.get("id") == worker and w.get("installationId") == inst
          and isinstance(w.get("name"), str) and isinstance(w.get("phase"), str) and "removedAt" in w
          and (removed is None or _ms_ok(removed)) and isinstance(envs, list) and all(_env_ok(e) for e in envs)
          and sum(e["current"] for e in envs) <= 1)
    if not ok:
        raise Fail(f"GET /api/workers/{worker}: HTTP {st}, or not the host's worker's view (id, installationId, "
                   "name, phase, removedAt, environments with id, current, state, providerState, "
                   "unsettledOperations)")
    if any(isinstance(a.get("worker_name"), str) and a["worker_name"] != w["name"] for a in mine):
        return "an agent on the host names another worker than the host's"
    if removed is not None and w["phase"] not in REMOVED_PHASES:
        raise Fail(f"GET /api/workers/{worker}: removed, yet in phase {_show(w['phase'])}: contradictory")
    if removed is None:
        if w["phase"] != ENDED_PHASE:
            return f"the host's worker is not removed and its phase is {_show(w['phase'])}, not {ENDED_PHASE}"
        if not all(env_ended(e) for e in envs if e["current"]):
            raise Fail(f"GET /api/workers/{worker}: phase {ENDED_PHASE}, yet its current environment is not "
                       "ended: contradictory")
    own = [e for e in envs if e["id"] == env]
    if len(own) != 1:
        return f"the host's environment is listed {len(own)} times under its worker, not once"
    e = own[0]
    if e["unsettledOperations"]:
        return f"{e['unsettledOperations']} operation(s) are unsettled on the host's environment"
    stopped_ok = removed is not None and OWNER_DECISIONS.get(decision, {}).get("stoppedWhenRemoved") is True
    if not env_ended(e, stopped_ok):
        return (f"the host's environment is {_show(e['state'])} with provider {_show(e['providerState'])}: neither "
                "destroyed nor failed with its provider absent"
                + ("" if removed is None else ", nor stopped under a decision that allows it"))
    return None

TARGET_HOST_FIELDS = ("id", "name", "access_state", "revoked", "online", "lifecycle_owner", "revision", "created_at",
                      "last_seen", "requested_at", "decided_at", "metadata")
TARGET_AGENT_FIELDS = ("id", "name", "status", "worker_name", "updated_at")


def target_print(h: dict, agents: list[dict]) -> str:
    """What must not change about the target between the first read and the last: its host fields (metadata whole)
    and its agents' identity, status, worker and update time."""
    mine = sorted((a for a in agents if a["connector_id"] == h["id"]), key=lambda a: a["id"])
    return json.dumps({"host": {k: h.get(k) for k in TARGET_HOST_FIELDS},
                       "agents": [{k: a.get(k) for k in TARGET_AGENT_FIELDS} for a in mine]}, sort_keys=True)

def _rows(what: str, rows, limit: int, ref: str, nullable: bool, need: type = str,
          field: str = "state") -> list[dict]:
    """A dependency list, validated whole: a list shorter than the route's page limit (a full page cannot prove a
    host is absent from it), of objects whose `ref` key is present and a lowercase UUID (or null where the schema
    allows it) and whose `field` is a `need`. Anything else raises (refuse)."""
    if not isinstance(rows, list) or len(rows) >= limit:
        raise Fail(f"{what}: not a list, or a full page of {limit} (the host's rows cannot all be seen)")
    for r in rows:
        ok = isinstance(r, dict) and ref in r and (
            (r[ref] is None and nullable) or (isinstance(r[ref], str) and UUID_RE.fullmatch(r[ref]) is not None))
        if not ok or not isinstance(r.get(field), need):
            raise Fail(f"{what}: a row is not an object with a UUID {ref} and a {field}")
    return rows


def host_dependencies(c: Client, hid: str) -> list[str]:
    """What the deletion would end that someone approved or that may be running, read through the hub's own routes
    (the checks an owner's deletion must pass, server/host-decisions.ts requireOwnerMayDelete, plus a holder): any
    launch profile revision, a Router credential binding not yet revoked or an active consumer, a holder session not
    closed, a holder observation. An unreadable, malformed or possibly incomplete list raises (refuse)."""
    found = []
    st, out = c.api("GET", "/api/agent-profiles")  # SELECT * ... LIMIT 200; connector_id NOT NULL
    if st != 200:
        raise Fail(f"GET /api/agent-profiles: HTTP {st}")
    profiles = [p for p in _rows("GET /api/agent-profiles", out, 200, "connector_id", False, bool, "enabled")
                if p["connector_id"] == hid]
    if profiles:
        found.append(f"{len(profiles)} launch profile revision(s)")
    st, out = c.api("GET", "/api/router-credentials")  # bindings LIMIT 500, consumers LIMIT 1000; host_id nullable
    if st != 200 or not isinstance(out, dict):
        raise Fail(f"GET /api/router-credentials: HTTP {st}")
    bindings = _rows("router-credentials bindings", out.get("bindings"), 500, "host_id", True)
    consumers = _rows("router-credentials consumers", out.get("consumers"), 1000, "host_id", True)
    live = [b for b in bindings if b["host_id"] == hid and b.get("state") != "revoked"]
    if live:
        found.append(f"{len(live)} Router credential binding(s) not revoked")
    if any(x["state"] not in CONSUMER_STATES for x in consumers):
        raise Fail("router-credentials consumers: a state is not one of " + ", ".join(CONSUMER_STATES))
    active = [x for x in consumers if x["host_id"] == hid and x["state"] not in CONSUMER_DONE]
    if active:
        found.append(f"{len(active)} active Router credential consumer(s)")
    st, out = c.api("GET", f"/api/agent-sessions?limit={HOLDER_SESSION_LIMIT}")  # kind='holder': connector_id set
    if st != 200:
        raise Fail(f"GET /api/agent-sessions: HTTP {st}")
    held = [s for s in _rows("GET /api/agent-sessions", out, HOLDER_SESSION_LIMIT, "connector_id", False)
            if s["connector_id"] == hid and s.get("state") != "closed"]
    if held:
        found.append(f"{len(held)} holder session(s) not closed")
    if get_observation(c, hid) is not None:
        found.append("a holder observation (retire it with retire-holder-observation first)")
    return found


def delete_host(c: Client, hid: str, name: str, revision: int, last_seen: str | None,
                now: float | None = None, decision: str | None = None) -> dict:
    """Refuses before sending (Fail), or sends ONE DELETE pinned to the reviewed revision and returns a report whose
    `deleted` is decided by a read-back only (True, False, or None when the read-back failed or was malformed). It
    never raises once the DELETE is sent. `decision` (an OWNER_DECISIONS key) lifts the researcher refusal and lets a
    recent host go when it is revoked, blocked and its worker provably ended."""
    if decision is not None and decision not in OWNER_DECISIONS:
        raise Fail("delete-host: refused, nothing sent: unknown owner decision")
    at = (lambda: time.time()) if now is None else (lambda: now)

    def check(when: float):
        agents = list_agents_raw(c)
        hosts = list_hosts_raw(c)  # last, so no other read separates it from the DELETE
        raw = next((h for h in hosts if h["id"] == hid), None)
        why = host_refusal(raw, agents, name, revision, last_seen, when, decision)
        if why:
            raise Fail(f"delete-host: refused, nothing sent: {why}")
        return hosts, agents, raw

    t0 = at()
    first_hosts, first_agents, first_raw = check(t0)
    first = {h["id"] for h in first_hosts}
    first_mine = [a for a in first_agents if a["connector_id"] == hid]
    deps = host_dependencies(c, hid)
    if deps:
        raise Fail("delete-host: refused, nothing sent: the deletion would end: " + "; ".join(deps))
    latest, _ = latest_activity(first_raw, first_mine)
    recent = t0 - latest < HOST_IDLE_S  # the same instant host_refusal judged: one classification
    any_activity = OWNER_DECISIONS.get(decision, {}).get("anyActivity") is True
    if recent and not any_activity and first_raw["lifecycle_owner"] == "relay-environment":
        why = ended_refusal(c, first_raw, first_mine, decision)
        if why:
            raise Fail(f"delete-host: refused, nothing sent: a recent host not provably ended: {why}")
    t1 = at()
    hosts, agents, raw = check(t1)  # read again right before the DELETE: the window for a reconnect stays one read
    if target_print(raw, agents) != target_print(first_raw, first_agents):  # the evidence above is for this host
        raise Fail("delete-host: refused, nothing sent: the host or its agents changed during the checks; look "
                   "before retrying")
    if t1 - latest < HOST_IDLE_S and not recent and not any_activity:  # the clock moved back: the worker went unread
        raise Fail("delete-host: refused, nothing sent: the host became recent during the checks (clock change?)")
    others = {h["id"] for h in hosts} - {hid}
    if others != first - {hid}:
        raise Fail("delete-host: refused, nothing sent: other hosts changed during the checks (added "
                   f"{sorted(others - first)}, missing {sorted(first - others - {hid})}); look before retrying")
    report: dict = {"before": host_view(raw, agents), "ownerDecision": decision, "recentHost": recent}
    try:
        st, out = c.api("DELETE", f"/api/connectors/{hid}", {"revision": revision})
        report.update(status=st, body={k: _scalar(out[k]) for k in DELETE_BODY_FIELDS if k in out}
                      if isinstance(out, dict) else type(out).__name__)
        # deleteHost answers exactly {ok: true} (host-decisions.ts); judged on the whole answer, before the reduction
        report["deleteOk"] = st == 200 and isinstance(out, dict) and set(out) == {"ok"} and out["ok"] is True
    except Exception as e:  # noqa: BLE001 - a timeout or reset after sending: the DELETE may have committed
        report.update(status=None, deleteOk=False, error=_failure(e))
    ids, err = _read_back(lambda: {h["id"] for h in list_hosts_raw(c)})
    if err:
        report.update(deleted=None, readBackError=err)
        return report
    report["deleted"] = hid not in ids
    report["otherHosts"] = {"before": len(others), "after": len(ids - {hid}),
                            "missing": sorted(others - ids), "added": sorted(ids - others - {hid})}
    report["otherHostsUnchanged"] = not report["otherHosts"]["missing"] and not report["otherHosts"]["added"]
    return report


def approval_decision_refusal(decision: str, name: str, account: str, now: float | None = None) -> str | None:
    """Why the owner decision does not let this tool approve a host of this name and account now, or None. Needs no
    request."""
    if not APPROVE_DECISIONS:
        return "no owner decision names a host now, so this tool approves none; an administrator does it in Fleet"
    entry = APPROVE_DECISIONS.get(decision)
    if entry is None:
        return "unknown owner decision"
    if name not in entry["hosts"]:
        return f"the owner decision names {' and '.join(entry['hosts'])}, not {name!r}"
    if account != entry["account"]:
        return f"the account of these hosts is {entry['account']!r}, not {account!r}"
    if entry.get("granted") is not True:
        return "the owner decision is not recorded as granted: nothing is approved under it"
    ends = iso_epoch(entry.get("notAfter"))
    if ends is None:
        return "the owner decision has no notAfter that can be read: nothing is approved under it"
    if (time.time() if now is None else now) >= ends:
        return f"the owner decision ended at {entry['notAfter']}"
    return None


def approval_view(h: dict | None) -> dict | None:
    """What approve-host prints of a host: scalars, the kind of its connect origin (never who made a connect code) and
    the few metadata fields it checks or reports."""
    if h is None:
        return None
    meta = h.get("metadata") if isinstance(h.get("metadata"), dict) else {}
    origin, sockets = h.get("connect_origin"), meta.get("sockets")
    text = isinstance(sockets, list) and all(isinstance(s, str) for s in sockets)
    return {**{f: _scalar(h.get(f)) for f in APPROVE_FIELDS},
            "connect_origin": _scalar(origin.get("kind") if isinstance(origin, dict) else origin),
            "meta": {**{f: _scalar(meta.get(f)) for f in APPROVE_META_FIELDS},
                     "sockets": sockets if text else _scalar(sockets)}}


def approval_mismatch(h: dict | None, want: dict) -> list[str]:
    """Where a host's row differs from `want` (field -> exact value; `metadata.X` is a metadata field). A field the row
    does not have differs from everything, null included."""
    if h is None:
        return ["the hub lists no host with this ID"]
    meta = h.get("metadata") if isinstance(h.get("metadata"), dict) else {}
    found = []
    for field, value in want.items():
        row, key = (meta, field[len("metadata."):]) if field.startswith("metadata.") else (h, field)
        if key not in row:
            found.append(f"{field} is missing")
        elif type(row[key]) is not type(value) or row[key] != value:  # 1 is not true
            shown = row[key].get("kind") if field == "connect_origin" and isinstance(row[key], dict) else row[key]
            found.append(f"{field} is {_show(shown)}, not {value!r}")
    return found


def approval_expiry(h: dict | None, now: float) -> list[str]:
    """Why the request is not one that still waits. The hub approves an unexpired request only (`authorizable` in
    server/host-decisions.ts), and one without an expiry counts as expired there too. It judges by its own clock: what
    ends within APPROVE_MARGIN_S is refused here, where nothing is sent yet."""
    if h is None:
        return []  # approval_mismatch has said it
    if "expires_at" not in h:
        return ["expires_at is missing"]
    ends = iso_epoch(h["expires_at"])
    return [] if ends is not None and ends - now >= APPROVE_MARGIN_S else [
        f"expires_at is {_show(h['expires_at'])}, not a time at least {APPROVE_MARGIN_S} s from now"]


def approval_hosts(c: Client, hid: str) -> dict[str, dict]:
    """The hosts by ID. list_hosts_raw has refused a list with a row that lacks its id, name, access_state, revision,
    lifecycle_owner or metadata (_host_row_ok), and it does not look at the form of every field that the hub sends of a
    host (hostColumns, lifecycle_owner, connect_origin): here they must have it too, for every host but HID, which
    approve_host compares value by value. Not in list_hosts_raw: the other OPs do not read these fields, and take a row
    without them."""
    hosts = {}
    for h in list_hosts_raw(c):
        i, owner, ends, origin = h.get("id"), h.get("owner_id", ""), h.get("expires_at", ""), h.get("connect_origin")
        right = {
            "id": isinstance(i, str),
            "name": isinstance(h.get("name"), str),
            "access_state": h.get("access_state") in ("pending", "approved", "blocked", "expired"),
            "revoked": isinstance(h.get("revoked"), bool),
            "lifecycle_owner": h.get("lifecycle_owner") in ("external", "relay-environment"),
            "owner_id": owner is None or isinstance(owner, str) and UUID_RE.fullmatch(owner) is not None,
            "expires_at": ends is None or iso_epoch(ends) is not None,
            "connect_origin": isinstance(origin, dict) and isinstance(origin.get("kind"), str),
            "metadata": isinstance(h.get("metadata"), dict),
        }
        if i != hid and not all(right.values()):
            raise Fail(f"GET /api/connectors: the row of host {i} lacks the hub's form of "
                       + ", ".join(f for f, ok in right.items() if not ok))
        hosts[i] = h
    return hosts


def _standing(h: dict) -> dict:
    """What must not change of a host nobody approved here. Not last_seen, online, health or metadata, which a running
    connector writes all the time, and not the revision of a Relay environment's host, which every lease renewal
    raises. A field that is not there is not null (approval_hosts has refused such a row)."""
    fields = ("name", "access_state", "revoked", "owner_id", "lifecycle_owner")
    return {f: h.get(f, "missing") for f in (*fields, *(("revision",) if h.get("lifecycle_owner") == "external" else ()))}


def approve_host(c: Client, hid: str, name: str, revision: int, account: str, sockets: list[str],
                 decision: str, now: float | None = None) -> dict:
    """Refuses before sending (Fail), or sends ONE POST pinned to the reviewed revision and returns a report whose
    `approved` is True, False, or None when the read-back failed. The read-back decides whatever the hub answered, with
    one exception: after a 4xx the hub did not take this approval, so another one is not reported as this one. It never
    raises once the POST is sent, and never sends it twice."""
    why = approval_decision_refusal(decision, name, account, now)
    if why:
        raise Fail(f"approve-host: refused, nothing sent: {why}")
    # Every change of a request's name, account, scope, sockets, owner or connect code raises its revision, and the hub
    # takes the POST for exactly this revision only, so one read right before it is enough.
    same = {"name": name, "lifecycle_owner": "external", "owner_id": None, "connect_origin": {"kind": "anonymous"},
            "metadata.account": account, "metadata.scope": "account", "metadata.sockets": sockets}
    hosts = approval_hosts(c, hid)
    # The decision covers one host for each name, so an approved one refuses, also offline: the old entry of a machine
    # that was set up anew reads approved until an administrator blocks it. Waiting, expired and blocked ones do not.
    twins = [h for i, h in hosts.items() if h.get("name") == name and i != hid]
    report: dict = {"op": "approve-host", "ownerDecision": decision, "sent": False,
                    "before": approval_view(hosts.get(hid)),
                    "sameName": [{f: _scalar(h.get(f)) for f in ("id", "access_state", "online", "last_seen")}
                                 for h in twins]}
    # `revoked` is true on every waiting host: the hub stores a request that way (server/access.ts), an approval ends it
    wrong = approval_mismatch(hosts.get(hid), {"access_state": "pending", "revoked": True, "revision": revision, **same})
    wrong += approval_expiry(hosts.get(hid), time.time() if now is None else now)
    wrong += [f"another host with this name, {h.get('id')}, is approved" for h in twins if h.get("access_state") == "approved"]
    if wrong:
        e = Fail("approve-host: refused, nothing sent: " + "; ".join(wrong))
        e.report = report  # main prints what the hub showed, so the operator can look
        raise e
    report["sent"] = True
    try:
        st, out = c.api("POST", f"/api/connectors/{hid}/authorize", {"revision": revision})
        report.update(status=st, body={k: _scalar(out[k]) for k in APPROVE_BODY_FIELDS if k in out}
                      if isinstance(out, dict) else type(out).__name__)
    except Exception as e:  # noqa: BLE001 - a timeout or reset after sending: the approval may have committed
        report.update(status=None, error=_failure(e))
    after, err = _read_back(lambda: approval_hosts(c, hid))
    if err:
        report.update(approved=None, readBackError=err)
        return report
    report["after"] = approval_view(after.get(hid))
    wrong = approval_mismatch(after.get(hid), {"access_state": "approved", "revoked": False, "revision": revision + 1,
                                               **same})
    if 400 <= (report["status"] or 0) < 500:
        wrong.insert(0, "the hub refused the approval")
    report.update(approved=not wrong, notAsWanted=wrong)
    before_others, others = ({i: _standing(h) for i, h in m.items() if i != hid} for m in (hosts, after))
    report["otherHosts"] = {
        "before": len(before_others), "after": len(others),
        "missing": sorted(set(before_others) - set(others)), "added": sorted(set(others) - set(before_others)),
        "changed": {i: sorted(f for f in {**b, **others[i]} if b.get(f) != others[i].get(f))
                    for i, b in sorted(before_others.items()) if i in others and b != others[i]}}
    report["otherHostsUnchanged"] = not any(report["otherHosts"][k] for k in ("missing", "added", "changed"))
    return report


def cluster_agent_rows(c: Client, installation: str, worker: str) -> list[dict]:
    """The rows GET /api/clusters/INSTALLATION/agents ({items: [ClusterAgentView]}, the 200 newest) has for WORKER.
    A reply that is not a list of objects raises: nothing is judged from a partial or malformed list."""
    st, body = c.api("GET", f"/api/clusters/{installation}/agents")
    rows = body.get("items") if isinstance(body, dict) else None
    if st != 200 or not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise Fail(f"the cluster's agent list: HTTP {st}, not a list of agents")
    return [r for r in rows if r.get("workerId") == worker]


def cluster_agent_view(r) -> dict | None:
    """A ClusterAgentView reduced to CLUSTER_AGENT_FIELDS: scalars as they are, the pending ids as a list of UUIDs
    (None when it is not a list of UUIDs)."""
    if not isinstance(r, dict):
        return None
    v = {k: _scalar(r.get(k)) for k in CLUSTER_AGENT_FIELDS if k != "pendingOperationIds"}
    p = r.get("pendingOperationIds")
    v["pendingOperationIds"] = p if isinstance(p, list) and all(isinstance(x, str) and UUID_RE.fullmatch(x)
                                                                 for x in p) else None
    return v


EXPIRY_MARGIN_MS = 60_000  # a lease counts as expired only this long after its end, on this host's clock


def _expired(row: dict, key: str, now_ms: float) -> bool:
    """The row carries `key` and it is null or a positive integer epoch-milliseconds time at least EXPIRY_MARGIN_MS
    before now. A missing key, zero, a negative, a bool, a float or text is not expired (fail closed)."""
    v = row.get(key)
    return key in row and (v is None or (type(v) is int and 0 < v <= now_ms - EXPIRY_MARGIN_MS))


def cluster_agent_refusal(rows: list[dict], name: str, now_ms: float) -> str | None:
    """Why the agent is not the console's Remove-only entry (None: it is). Every field is checked for its exact value,
    so a missing or malformed one refuses."""
    if len(rows) != 1:
        return ("the agent is not in its cluster's list (the console lists the 200 newest)" if not rows
                else "more than one row has this worker id")
    r = rows[0]
    if r.get("name") != name:
        return f"the agent is named {_show(r.get('name'))}, not {name!r}"
    if r.get("removed") is not False:
        return f"`removed` reads {_show(r.get('removed'))}, not false"
    if r.get("state") != "deleted":
        return f"its state is {_show(r.get('state'))}: only an agent whose Pod is gone (`deleted`) is removed here"
    if r.get("holdsStorage") is not False:
        return f"`holdsStorage` reads {_show(r.get('holdsStorage'))}, not false"
    if r.get("pendingOperationIds") != []:
        return "operations are pending on it (or the list is malformed)"
    if not _expired(r, "leaseExpiresAt", now_ms):  # `deleted` is decided before the lease (lifecycle.ts agentState)
        return (f"`leaseExpiresAt` reads {_show(r.get('leaseExpiresAt'))}: not null or a positive integer at least a "
                "minute past. A lease that has not expired lets Relay defer the Remove to its settlement sweep, which "
                "can complete it later on behalf of this identity")
    return None


def worker_refusal(c: Client, worker: str, name: str, installation: str, now_ms: float,
                   current_env: object = None) -> str | None:
    """Why the worker view (GET /api/workers/WORKER, service.ts) does not show an ended worker whose Remove destroys
    nothing (None: it does). Remove queues a destroy for EVERY linked environment that is not destroyed and holds
    storage (service.ts remove), while the cluster list's holdsStorage covers only the current one, so each linked
    environment is checked here. A missing or malformed field refuses."""
    st, w = c.api("GET", f"/api/workers/{worker}")
    envs = w.get("environments") if isinstance(w, dict) else None
    if not (st == 200 and isinstance(w, dict) and w.get("id") == worker and w.get("installationId") == installation
            and isinstance(envs, list) and all(isinstance(e, dict) for e in envs)):
        return f"GET /api/workers/{worker}: HTTP {st}, or not this agent's worker view on this installation"
    if w.get("name") != name:
        return f"the worker view names {_show(w.get('name'))}, not {name!r}"
    if "removedAt" not in w or w["removedAt"] is not None:
        return "the worker view says removed (or says nothing) while the cluster list does not: look first"
    if w.get("phase") != ENDED_PHASE:
        return f"the worker's phase is {_show(w.get('phase'))}, not {ENDED_PHASE}"
    if not _expired(w, "latestLeaseExpiresAt", now_ms):
        return (f"the worker's latest lease reads {_show(w.get('latestLeaseExpiresAt'))}: not null or a positive "
                "integer at least a minute past")
    for e in envs:
        if not (isinstance(e.get("id"), str) and UUID_RE.fullmatch(e["id"]) and type(e.get("current")) is bool
                and isinstance(e.get("state"), str) and type(e.get("storageReserved")) is bool
                and type(e.get("unsettledOperations")) is int):
            return ("a linked environment lacks a UUID id, a boolean current, a text state, a boolean storageReserved "
                    "or an integer unsettledOperations")
        if e["unsettledOperations"]:
            return f"{e['unsettledOperations']} operation(s) are unsettled on a linked environment"
        if e["state"] != "destroyed" and e["storageReserved"]:
            return (f"a linked environment ({_show(e['state'])}) still holds storage: the Remove would destroy it, "
                    "or refuse it if retained")
    # The cluster row's current environment must be in the view exactly once, marked current, and destroyed: an empty
    # or contradictory list says nothing about the storage above.
    cur = [e for e in envs if e.get("id") == current_env]
    if not (isinstance(current_env, str) and UUID_RE.fullmatch(current_env) and len(cur) == 1
            and cur[0].get("current") is True and cur[0]["state"] == "destroyed"
            and sum(e.get("current") is True for e in envs) == 1):
        return ("the worker view does not list the cluster row's current environment exactly once, marked current "
                "and destroyed")
    return None


def remove_cluster_agent(c: Client, worker: str, name: str, installation: str, decision: str,
                         now: float | None = None) -> dict:
    """Refuses before sending (Fail), or sends ONE Remove and returns a report whose `removed` is decided by the
    read-back only (True, False, or None when the read-back failed or is ambiguous). It never raises once the POST
    is sent."""
    entry = REMOVE_DECISIONS.get(decision)
    if entry is None:
        raise Fail("remove-cluster-agent: refused, nothing sent: unknown owner decision")
    if entry["agents"].get(worker) != (name, installation):
        raise Fail("remove-cluster-agent: refused, nothing sent: the decision does not name this agent with this name "
                   "on this installation")
    if DEV_WORKER_NAME.match(name):  # never lifted: a second check, independent of the decision's list
        raise Fail("remove-cluster-agent: refused, nothing sent: a dev-worker is never removed by this tool")
    op_id = str(uuid.uuid5(REMOVE_NS, f"{decision}/{worker}"))
    report: dict = {"op": "remove-cluster-agent", "workerId": worker, "installationId": installation,
                    "ownerDecision": decision, "operationId": op_id, "sent": False}
    rows = cluster_agent_rows(c, installation, worker)
    report["before"] = cluster_agent_view(rows[0]) if len(rows) == 1 else None
    if len(rows) == 1 and rows[0].get("name") == name and rows[0].get("removed") is True:
        report["removed"] = True  # a rerun after the Remove committed: nothing to send
        return report
    now_ms = (time.time() if now is None else now) * 1000
    why = cluster_agent_refusal(rows, name, now_ms)
    if not why:
        try:
            why = worker_refusal(c, worker, name, installation, now_ms, rows[0].get("environmentId"))
        except Exception as ex:  # noqa: BLE001 - nothing sent yet: refuse, and keep the list's row in the report
            why = f"the worker view could not be read: {_failure(ex)}"
    if why:
        e = Fail(f"remove-cluster-agent: refused, nothing sent: {why}")
        e.report = report  # main prints what the list showed, so the operator can look
        raise e
    report["sent"] = True
    try:
        st, out = c.api("POST", f"/api/clusters/agents/{worker}/remove", {"operationId": op_id})
        mine = isinstance(out, dict) and out.get("workerId") == worker
        report.update(status=st, accepted=st == 200 and mine,
                      answer=cluster_agent_view(out) if mine else
                      ({"code": _scalar(out.get("code"))} if isinstance(out, dict) else type(out).__name__))
    except Exception as e:  # noqa: BLE001 - a timeout or reset after sending: the Remove may have committed
        report.update(status=None, accepted=False, error=_failure(e))
    after, err = _read_back(lambda: cluster_agent_rows(c, installation, worker))
    if err:
        report.update(removed=None, readBackError=err)
        return report
    if len(after) != 1 or type(after[0].get("removed")) is not bool:  # cannot say either way
        report.update(after=None, removed=None,
                      readBackError=f"{len(after)} rows for the worker, or `removed` is not a boolean")
        return report
    report["after"] = cluster_agent_view(after[0])
    report["removed"] = after[0]["removed"]
    return report


# ---- the pause of a VM site (server/workers/clusters/lifecycle.ts, setClusterPaused) ----

def set_site_paused(c: Client, site: str, name: str, paused: bool, op_id: str) -> dict:
    """Refuses before sending (Fail), or sends ONE pause or resume. The hub shows the pause of a VM site in no view, so its
    answer decides: `paused` is what the site is now, or None when no answer says it. It never raises after sending."""
    op = "pause-vm-site" if paused else "resume-vm-site"
    st, view = c.api("GET", f"/api/infrastructure/installations/{site}")
    if st != 200 or not isinstance(view, dict) or view.get("id") != site:
        raise Fail(f"{op}: refused, nothing sent: GET the installation: HTTP {st}, or not this installation")
    if view.get("name") != name:
        raise Fail(f"{op}: refused, nothing sent: the installation's name is {view.get('name')!r}, not {name!r}")
    if not isinstance(view.get("state"), str) or view["state"] == "revoked":
        raise Fail(f"{op}: refused, nothing sent: the installation is {view.get('state')!r}")
    st, cluster = c.api("GET", f"/api/clusters/{site}")
    if st != 404 or not isinstance(cluster, dict) or cluster.get("code") != "not_found":
        raise Fail(f"{op}: refused, nothing sent: GET /api/clusters/{site} answers {st} and not that it is unknown there: a "
                   "Kubernetes cluster is paused on its page in the console")
    r = _call(c, "POST", f"/api/clusters/{site}/{'pause' if paused else 'resume'}", {"operationId": op_id})
    body = r.get("body")
    known = (r.get("status") == 200 and isinstance(body, dict) and type(body.get("paused")) is bool
             and isinstance(body.get("removeFailed"), list))
    return {"op": op, "installationId": site, "name": name, "operationId": op_id, **r,
            "paused": body["paused"] if known else None,
            "done": known and body["paused"] is paused and not body["removeFailed"]}


def pause_trouble(out: dict) -> str:
    """What to say of a pause or a resume that is not done."""
    op, st = out["op"], out.get("status")
    again = "Send it again with the SAME --operation-id"
    if out["paused"] is None:
        if isinstance(st, int) and 400 <= st < 500:
            code = out["body"].get("code") if isinstance(out.get("body"), dict) else None
            return f"{op}: the hub REFUSED it (HTTP {st}, {code}): the site is what it was"
        return f"{op}: no usable answer ({st or out.get('error')}): it may have been carried out. {again}"
    left = f"{len(out['body']['removeFailed'])} agent(s) could not be removed"
    if op == "resume-vm-site":
        if not out["paused"]:
            return f"{op}: the site is NOT paused any more, but the hub answered that {left}. A resume removes none. Stop and look"
        return (f"{op}: the site is still PAUSED: this operation id ended a pause before, and another pause came later. Find out "
                "who set it and why; to end that one too is another act, with a new operation id")
    if not out["paused"]:
        return f"{op}: the hub answered that the site is NOT paused. Stop and look"
    return f"{op}: the site is paused, and {left} and may work on. {again}, until none is left"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--relay", default="https://relay.chifor.me")
    p.add_argument("--username", required=True)
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("me")
    sub.add_parser("list-installations")
    sub.add_parser("list-fleets")
    sub.add_parser("fleet-readiness").add_argument("id")
    sub.add_parser("fleet-options")
    rr = sub.add_parser("read-report"); rr.add_argument("bus"); rr.add_argument("thread"); rr.add_argument("--message")
    sub.add_parser("send-task")
    g = sub.add_parser("get-installation"); g.add_argument("id")
    t = sub.add_parser("enrollment-token"); t.add_argument("id"); t.add_argument("--ttl", type=int, default=900)
    lk = sub.add_parser("list-agent-keys"); lk.add_argument("--match")
    rk = sub.add_parser("revoke-agent-key"); rk.add_argument("id")
    rk.add_argument("--expect-name", required=True); rk.add_argument("--expect-host")
    rk.add_argument("--allow-recently-used", action="store_true")
    gh = sub.add_parser("get-holder-observation"); gh.add_argument("id")
    rh = sub.add_parser("retire-holder-observation"); rh.add_argument("id")
    rh.add_argument("--holder", required=True); rh.add_argument("--journal", required=True)
    rh.add_argument("--observed-at", required=True); rh.add_argument("--reason", required=True)
    rh.add_argument("--operation-id", required=True)
    rp = sub.add_parser("revoke-launch-profile"); rp.add_argument("id"); rp.add_argument("revision", type=int)
    rp.add_argument("--expect-name", required=True); rp.add_argument("--verify-only", action="store_true")
    rb = sub.add_parser("revoke-router-binding"); rb.add_argument("id")
    rb.add_argument("--expect-name", required=True); rb.add_argument("--expect-route", required=True)
    rb.add_argument("--expect-revision", type=int, required=True); rb.add_argument("--expect-host")
    rb.add_argument("--operation-id"); rb.add_argument("--verify-only", action="store_true")
    lh = sub.add_parser("list-hosts"); lh.add_argument("--match")
    dh = sub.add_parser("delete-host"); dh.add_argument("id"); dh.add_argument("--expect-name", required=True)
    dh.add_argument("--expect-revision", type=int, required=True)
    dh.add_argument("--expect-last-seen", required=True, help="the exact last_seen list-hosts printed, or null")
    dh.add_argument("--owner-decision", choices=sorted(OWNER_DECISIONS),
                    help="an owner decision that lifts the researcher refusal and the 7-day rule: for ended hosts "
                         "(2026-12-20-fleet-cleanup), or for ANY offline host, approved and recently seen "
                         "included (2026-12-20-owner-remove-all-but-dev-workers)")
    ra = sub.add_parser("remove-cluster-agent"); ra.add_argument("id")
    ra.add_argument("--expect-name", required=True); ra.add_argument("--installation", required=True)
    ra.add_argument("--owner-decision", required=True, choices=sorted(REMOVE_DECISIONS),
                    help="the owner decision that names this agent (REMOVE_DECISIONS)")
    for op in ("pause-vm-site", "resume-vm-site"):
        ps = sub.add_parser(op); ps.add_argument("id")
        ps.add_argument("--expect-name", required=True)
        ps.add_argument("--operation-id", required=True, help="a new UUID for each act, the same one when the act is repeated")
    ah = sub.add_parser("approve-host"); ah.add_argument("id"); ah.add_argument("--expect-name", required=True)
    ah.add_argument("--expect-revision", type=int, required=True); ah.add_argument("--expect-account", required=True)
    ah.add_argument("--expect-sockets", required=True, choices=sorted(APPROVE_SOCKETS))
    ah.add_argument("--owner-decision", required=True,  # without `choices`: approval_decision_refusal says it in words
                    help="the owner decision that names this host (APPROVE_DECISIONS)")
    a = p.parse_args()
    if a.op == "read-report" and os.environ.get(READ_REPORT_MARK) != "1":
        p.error("read-report: refused, nothing sent: only relay-operator.py's own `read-report` starts it, which puts the text into a file")
    if getattr(a, "id", None) is not None and not UUID_RE.fullmatch(a.id):
        p.error("ID must be a lowercase UUID")
    if a.op == "read-report" and not all(UUID_RE.fullmatch(v) for v in (a.bus, a.thread, a.message) if v is not None):
        p.error("BUS, THREAD and --message must be lowercase UUIDs")
    for opt in ("holder", "operation_id", "expect_host", "installation"):
        v = getattr(a, opt, None)
        if v is not None and a.op != "revoke-agent-key" and not UUID_RE.fullmatch(v):
            p.error(f"--{opt.replace('_', '-')} must be a lowercase UUID")
    if a.op == "retire-holder-observation":
        if a.journal != "null" and not UUID_RE.fullmatch(a.journal):
            p.error("--journal must be a lowercase UUID, or null")
        if not OBSERVED_AT_RE.match(a.observed_at):
            p.error("--observed-at must be the exact text get-holder-observation printed (YYYY-MM-DDTHH:MM:SS.ffffffZ)")
        a.reason = a.reason.strip()  # stripped once; this exact text is sent, so a replay's payload is stable
        if not 1 <= len(a.reason) <= 200:
            p.error("--reason must be 1..200 characters")
    if a.op == "revoke-launch-profile" and (a.revision < 1 or not a.expect_name.strip()):
        p.error("REVISION must be positive and --expect-name non-empty")
    if a.op == "revoke-router-binding" and (a.expect_revision < 1 or not a.expect_name.strip() or not a.expect_route.strip()):
        p.error("--expect-revision must be positive; --expect-name and --expect-route non-empty")
    if a.op == "enrollment-token" and not 60 <= a.ttl <= 3600:
        p.error("--ttl must be 60..3600")
    if a.op in ("revoke-agent-key", "delete-host", "remove-cluster-agent", "pause-vm-site", "resume-vm-site") \
            and not a.expect_name.strip():
        p.error("--expect-name must not be empty")
    if a.op == "delete-host":
        if a.expect_revision < 1:
            p.error("--expect-revision must be positive")
        if a.expect_last_seen != "null" and iso_epoch(a.expect_last_seen) is None:
            p.error("--expect-last-seen must be the exact timestamp list-hosts printed (ISO 8601 with a zone), or null")
    if a.op == "approve-host":
        if a.expect_revision < 1:
            p.error("--expect-revision must be positive")
        why = approval_decision_refusal(a.owner_decision, a.expect_name, a.expect_account)
        if why:  # before the login: no request at all is sent for a host the decision does not name
            p.error(f"approve-host: refused, nothing sent: {why}")
    password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        p.error("password expected on stdin")
    asked, told = None, {"outcome": "not sent"}
    if a.op == "send-task":
        behind = sys.stdin.readline()
        if not behind.strip():
            p.error("send-task: refused, nothing sent: only relay-operator.py's own `send-task` starts it, which checks the text and keeps the record")
        asked = json.loads(behind)

    c = Client(a.relay)
    rc, lost = 0, ""
    try:
        login(c, a.username, password)
        password = ""
        if a.op == "enrollment-token":
            op_id = str(uuid.uuid4())
            lost = "; the answer is lost, so a token may have been issued: a new call takes a new operation id"
            st, out = c.api("POST", f"/api/infrastructure/installations/{a.id}/enrollment-token",
                            {"operationId": op_id, "enrollmentTtlSeconds": a.ttl})
            lost = ""
            print(json.dumps({"status": st, "operationId": op_id, "receipt": redact(out)}), file=sys.stderr)
            # The reissue route answers 200 (approve answers 201). A replay returns the stored receipt,
            # whose token is null: only a fresh (replayed=false) receipt carries the token, once.
            tok = out.get("enrollmentToken") if isinstance(out, dict) else None
            if st not in (200, 201) or not tok or out.get("replayed") is not False:
                raise Fail(f"enrollment-token: HTTP {st}, no fresh token (a retry must use a NEW operationId)")
            sys.stdout.write(tok)
            sys.stdout.flush()
        elif a.op == "list-fleets":
            print(json.dumps({"status": 200, "fleets": list_fleets(c)}, indent=1))
        elif a.op == "fleet-readiness":
            print(json.dumps({"status": 200, "installations": fleet_readiness(c, a.id)}, indent=1))
        elif a.op == "fleet-options":
            print(json.dumps({"status": 200, "installations": fleet_options(c)}, indent=1))
        elif a.op == "read-report":
            print(json.dumps(read_report(c, a.bus, a.thread, a.message)))
        elif a.op == "send-task":
            send_task(c, asked, told)
        elif a.op == "list-agent-keys":
            keys = [k for k in list_keys(c) if not a.match or key_matches(k, a.match)]
            print(json.dumps({"status": 200, "count": len(keys), "keys": keys}, indent=1))
        elif a.op == "revoke-agent-key":
            out = revoke_key(c, a.id, a.expect_name, a.expect_host, a.allow_recently_used)
            print(json.dumps(out, indent=1))  # before, the DELETE's answer and the read-back, whatever happened
            sent = out["delete"].get("status") or out["delete"].get("error")
            if out["revoked"] is None:
                raise Fail(f"revoke-agent-key: the DELETE was sent ({sent}) but the read-back failed: state UNKNOWN. "
                           f"Check with list-agent-keys --match {a.id} (a second revoke-agent-key would refuse a "
                           "key that is already revoked)")
            if not out["revoked"]:
                raise Fail(f"revoke-agent-key: the DELETE was sent ({sent}) and the read-back does NOT show the key "
                           "revoked")
        elif a.op == "list-hosts":
            agents = list_agents_raw(c)
            views = (host_view(h, agents) for h in list_hosts_raw(c))
            hosts = [v for v in views if not a.match or host_matches(v, a.match)]
            print(json.dumps({"status": 200, "count": len(hosts), "hosts": hosts}, indent=1))
        elif a.op == "delete-host":
            out = delete_host(c, a.id, a.expect_name, a.expect_revision,
                              None if a.expect_last_seen == "null" else a.expect_last_seen,
                              decision=a.owner_decision)
            print(json.dumps(out, indent=1))  # before, the DELETE's answer and the read-back, whatever happened
            sent = out.get("status") or out.get("error")
            if out["deleted"] is None:
                raise Fail(f"delete-host: the DELETE was sent ({sent}) but the read-back failed: state UNKNOWN. Check "
                           f"with list-hosts --match {a.id} (a second delete-host refuses a host that is gone)")
            if not out["deleted"]:
                raise Fail(f"delete-host: the DELETE was sent ({sent}) and the read-back still lists the host")
            if not out["otherHostsUnchanged"]:
                raise Fail("delete-host: the host is gone, but other hosts changed meanwhile: "
                           f"{json.dumps(out['otherHosts'])}. Stop and look before the next deletion")
        elif a.op == "approve-host":
            try:
                out = approve_host(c, a.id, a.expect_name, a.expect_revision, a.expect_account,
                                   APPROVE_SOCKETS[a.expect_sockets], a.owner_decision)
            except Fail as e:
                if getattr(e, "report", None) is not None:  # a refusal: what the hub showed, nothing was sent
                    print(json.dumps(e.report, indent=1))
                raise
            print(json.dumps(out, indent=1))  # before, the hub's answer and the read-back, whatever happened
            sent = f"approve-host: the approval was sent ({out.get('status') or out.get('error')})"
            look = f"Do not send it again; read the host with list-hosts --match {a.id}"
            if out["approved"] is None:
                raise NotConfirmed(f"{sent} but the read-back failed: state UNKNOWN. {look}")
            if not out["approved"]:
                raise NotConfirmed(f"{sent} and is not confirmed: {'; '.join(out['notAsWanted'])}. {look}")
            if not out["otherHostsUnchanged"]:
                raise NotConfirmed("approve-host: the host is approved, but other hosts changed meanwhile: "
                                   f"{json.dumps(out['otherHosts'])}. Stop and look before the next approval")
        elif a.op == "remove-cluster-agent":
            try:
                out = remove_cluster_agent(c, a.id, a.expect_name, a.installation, a.owner_decision)
            except Fail as e:
                if getattr(e, "report", None) is not None:  # a refusal: what the list showed, nothing was sent
                    print(json.dumps(e.report, indent=1))
                raise
            print(json.dumps(out, indent=1))  # before, the Remove's answer and the read-back, whatever happened
            if not out["sent"]:
                print("relay-admin-call: remove-cluster-agent: the agent already reads removed: nothing sent",
                      file=sys.stderr)
            elif out["removed"] is not True:
                # No answer proves that nothing is pending: claimOperation commits the cutoff in its own transaction
                # before anything else can fail, a 4xx included (recorded's operation_conflict, the role re-check).
                st = out.get("status")
                code = (out.get("answer") or {}).get("code") if isinstance(out.get("answer"), dict) else None
                sent = f"the Remove was sent ({st or out.get('error')}" + (f", code {_show(code)})" if code else ")")
                seen = ("the read-back failed or is ambiguous: state UNKNOWN" if out["removed"] is None
                        else "the read-back does NOT show the agent removed yet")
                raise Fail(f"remove-cluster-agent: {sent} and {seen}. It may still complete: the hub may still be "
                           "running it, or may have deferred it to its settlement sweep, which can complete it LATER "
                           "on behalf of this identity (a cluster-end-job needs no admin role, service.ts). Stop: do "
                           "not rerun yet and do not treat the agent as kept. Re-read the inventory and "
                           "cluster_agent_operations (final_cutoff, final_settled_at) first. With no row there for "
                           "this operation, or one without a final_cutoff, a rerun re-attempts the same Remove. With "
                           "an unsettled final_cutoff, wait for the sweep. With a settled final_cutoff and the agent "
                           "still open, a rerun under this decision only replays the settled deferral: stop and ask "
                           "for a new decision key")
        elif a.op in ("pause-vm-site", "resume-vm-site"):
            out = set_site_paused(c, a.id, a.expect_name, a.op == "pause-vm-site", a.operation_id)
            print(json.dumps(out, indent=1))
            if not out["done"]:
                raise Fail(pause_trouble(out))
        elif a.op == "get-holder-observation":
            print(json.dumps({"status": 200, "body": {"observation": get_observation(c, a.id)}}, indent=1))
        elif a.op == "retire-holder-observation":
            out = retire_observation(c, a.id, a.holder, None if a.journal == "null" else a.journal, a.observed_at,
                                     a.reason, a.operation_id)
            print(json.dumps(out, indent=1))
            if out["retired"] is not True:
                seen = "failed" if out["retired"] is None else ("absent" if out["after"] is None else "present")
                if outcome_kind(out.get("status"), out["retired"] is not None) == "refused":
                    code = out["body"].get("code") if isinstance(out.get("body"), dict) else None
                    raise Fail(f"retire-holder-observation: the hub REFUSED it (HTTP {out['status']}, {code}); nothing "
                               "changed. Re-read with get-holder-observation; if the payload must change, mint a NEW "
                               "--operation-id (the same id with another payload is refused)")
                raise Fail(f"retire-holder-observation: NOT confirmed (HTTP {out.get('status') or out.get('error')}, "
                           f"read-back {seen}): the outcome is unknown. Rerun with the SAME --operation-id and payload: "
                           "the hub replays a committed retire")
        elif a.op == "revoke-launch-profile":
            out = revoke_profile(c, a.id, a.revision, a.expect_name, a.verify_only)
            print(json.dumps(out, indent=1))
            if out["revoked"] is None:
                raise Fail("revoke-launch-profile: the revoke was sent ({}) but the read-back FAILED: state unknown. "
                           "Confirm with the same command plus --verify-only".format(out.get("status") or out.get("error")))
            if out["revoked"] is not True:
                raise Fail("revoke-launch-profile: {} the revision does not read disabled".format(
                    "verify-only:" if not out["sent"] else f"the revoke was sent ({out.get('status') or out.get('error')}) but"))
        elif a.op == "revoke-router-binding":
            out = revoke_binding(c, a.id, a.expect_name, a.expect_route, a.expect_revision, a.expect_host,
                                 a.operation_id or str(uuid.uuid4()), a.verify_only)
            print(json.dumps(out, indent=1))
            if out["accepted"] is None:
                raise Fail("revoke-router-binding: the revoke was sent ({}) but the read-back FAILED: state unknown. "
                           "Confirm with the same command plus --verify-only".format(out.get("status") or out.get("error")))
            if out["accepted"] is not True:
                raise Fail("revoke-router-binding: {} the binding does not read revoking and disabled".format(
                    "verify-only:" if not out["sent"] else f"the revoke was sent ({out.get('status') or out.get('error')}) but"))
        else:
            path = {"me": "/api/auth/me", "list-installations": "/api/infrastructure/installations",
                    "get-installation": f"/api/infrastructure/installations/{getattr(a, 'id', '')}"}[a.op]
            st, out = c.api("GET", path)
            print(json.dumps({"status": st, "body": redact(out)}, indent=1))
            rc = 0 if st == 200 else 1
    except Fail as e:
        print(f"relay-admin-call: {e}{lost}", file=sys.stderr)
        rc = e.rc
    except Exception as e:  # noqa: BLE001
        print(f"relay-admin-call: {a.op}: {_failure(e)}{lost}", file=sys.stderr)
        rc = 1
    finally:
        try:
            if asked is not None:  # also after a login that failed, and before a logout that may take long
                _hand_out(told)
        finally:  # whatever became of that line, the session is closed
            try:
                msg, closed = logout(c)
            except Exception as e:  # noqa: BLE001 - no answer to the logout must not hide what the OP ended with
                msg, closed = f"logout failed: {_failure(e)}", False
            print(f"relay-admin-call: {msg}", file=sys.stderr)
            if not closed:
                rc = rc or 4  # the operator's DB revoke still deletes the session; the caller must know
    return rc


if __name__ == "__main__":
    sys.exit(main())
