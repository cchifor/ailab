#!/usr/bin/env python3
"""A bounded e2e validation window on production Relay, for dev-worker-4's Playwright checks of a release.

Two automation accounts, neither holding any Relay membership at rest (docs/runbooks/relay-e2e-window.md):
  relay-e2e-admin@ailab.invalid   ADMIN only inside a window. Its password is in OpenBao af/relay/e2e-admin-oidc,
                                  which dev workers cannot read; only this script uses it (relay-e2e-call.py in a
                                  pinned container). It adds the ONE test agent and removes it again.
  relay-e2e-tester@ailab.invalid  dev-worker-4's Playwright login (`cred get dev-worker-4 relay_tester_user` /
                                  `relay_tester_password`, seeded from devworker-seeds.sops.yaml). OPERATOR only
                                  inside a window: it can watch the agent, open its terminal, take control and
                                  type. It cannot add, stop or remove agents, approve anything or reveal keys.

    python scripts/relay-e2e-window.py provision-admin [--rotate]   Keycloak user + password in OpenBao
    python scripts/relay-e2e-window.py provision-tester              Keycloak user (no password yet; see shim)
    EDITOR="python scripts/relay-e2e-window.py shim" sops edit <devworker-seeds.sops.yaml>
                                     new tester password: written to dev-worker-4.json FIRST, then set in Keycloak
    python scripts/relay-e2e-window.py open --expect-release relay-0.21.0 [--cluster ailab-k8s-4|ailab-k8s-3]
                                                                    [--minutes 45] [--add-delay-s 120] [--no-agent]
    python scripts/relay-e2e-window.py slot CLUSTER N PRESET        while a window is open: one agent slot's access,
                                                                    a SLOT_PRESETS name (relay-e2e-call.py)
    python scripts/relay-e2e-window.py slots CLUSTER                while a window is open: every slot's access
    python scripts/relay-e2e-window.py add CLUSTER --slot N [--restore-from WORKER [--preview FILE]]
                                           [--capture-interval-s N]
                                                                    while a window is open: agent pw-web-sNN in slot N;
                                                                    with --restore-from, Continue in a new agent from that
                                                                    ENDED agent's saved work (B2); with --preview, exactly
                                                                    the selection restore-preview wrote to FILE (2a)
    python scripts/relay-e2e-window.py saved-work CLUSTER           while a window is open: every source agent's saved
                                                                    work (ids, states, times, sizes only)
    python scripts/relay-e2e-window.py download-archive CLUSTER ARCHIVE --out FILE
                                                                    while a window is open: ONE ready archive (an id
                                                                    saved-work lists) of an agent this window's admin
                                                                    added, streamed to a temp file beside FILE, verified
                                                                    (size, and the hub row's tar sha256), set to 0600,
                                                                    then published as FILE (never replacing one).
                                                                    Prints the id, byte count, sha256 and outcome only.
                                                                    Needs rootful Docker
    python scripts/relay-e2e-window.py stop CLUSTER WORKER [--wait-s N]
                                                                    while a window is open: the console's Stop (ends the
                                                                    agent, KEEPS its saved work; not revoke/remove) of an
                                                                    agent relay-e2e-admin added (the database decides)
    python scripts/relay-e2e-window.py revise CLUSTER --expect-version X.Y.Z [--release current|keep|applied]
                                    [--max-lifetime-s N] [--preview-only]
                                                                    while a window is open: the admin-approved definition
                                                                    revision (a release migration, Relay v0.22+). It
                                                                    previews, then approves exactly that preview, and
                                                                    refuses on a blocking refusal or a target other than
                                                                    X.Y.Z; --preview-only stops after the preview. Then
                                                                    run `relay-connector cluster verify --apply`
  Acceptance 2a (Relay v0.24.0; docs/runbooks/relay-e2e-window.md "Acceptance 2a ops"), while a window is open, on the
  installation `open` bound it to, and only for an agent relay-e2e-admin added (the hub database says so):
    python scripts/relay-e2e-window.py capture-now WORKER            one on-demand capture; prints its id FIRST (a
                                                                    pending one of that worker is re-sent, same id)
    python scripts/relay-e2e-window.py captures WORKER [--archive ID]
    python scripts/relay-e2e-window.py restore-preview WORKER --archive ID --out FILE [--mode native|files-only]
    python scripts/relay-e2e-window.py pin WORKER ARCHIVE             a manual pin (never a system pin)
    python scripts/relay-e2e-window.py unpin WORKER ARCHIVE PIN       only a manual pin relay-e2e-admin made
    python scripts/relay-e2e-window.py remove WORKER [--wait-s N]     the console's Remove, then waits for the database
    python scripts/relay-e2e-window.py close                        removes the agents, then resets each slot the
                                                                    admin widened whose edit is still the latest to
                                                                    relay-only, then revokes. An egress edit by anyone
                                                                    else on that installation since (egress operations
                                                                    name no slot) leaves the slots alone: close exits
                                                                    1. After a reset, run `relay-connector cluster
                                                                    verify --apply` so the proxy narrows
    python scripts/relay-e2e-window.py status
    python scripts/relay-e2e-window.py revoke                       emergency: both accounts to 0 memberships,
                                                                    0 sessions, Keycloak SSO ended (no Lease check)

open: preflight (the pinned accounts, the reaper's function naming both, the reaper's last success, the release live
and rolled out, a ready cluster with a free agent slot, no agent of an earlier window short of deleted, both accounts
at 0/0) -> take the fenced Lease `relay-e2e-window` until the deadline (holder
window-<installation8>-<hex>-<deadline + 15 min>: the installation it is bound to) ->
admin for relay-e2e-admin -> operator for the tester -> after --add-delay-s (dev-worker-4 signs in and watches) add
pw-validate-1 and wait for it to run. Every step re-checks that it still holds the Lease.
close (also after a crash, any time later): take the Lease under its own holder (from an open window, never past its
hard end; never from another close or the reaper) -> tester to 0/0 (its browser sessions die) -> revoke every agent
this identity added that is still live, BY ID (cluster_start_jobs.actor_id), then wait until the database shows each
one fully deleted -> relay-e2e-admin to 0/0 -> Keycloak SSO ended for both -> release the Lease. Every step re-checks
the Lease first; a successor that took it owns the roles.

If the workstation dies inside a window, the Lease expires at the deadline and the in-cluster reaper
(relay/relay-e2e-reaper, every 5 min) deletes both accounts' memberships and sessions. The agent then loses its
authority (approver_invalid); its row and workspace stay until the next `close`, which removes them.

The workstation lock (~/.relay-e2e-window/window.lock, one fixed path per user): open, close, revise, slot and every
2a command hold it for their whole run, so none of them interleave; close waits for it, the others refuse at once.
status, slots, saved-work, download-archive and revoke (the emergency path) never take it. Every call container is
labelled (CALL_LABEL): open and revise refuse while one runs (a killed command's), and close waits for them, then
stops the rest, before it takes the Lease.

ONE designated workstation runs windows (the lock above is per workstation). Every Lease holder this tool writes
carries the first 8 hex of this workstation's id (~/.relay-e2e-window/workstation-id, made on first use), and every
command that reads or takes the Lease (open, close, revise and every op) refuses with rc 7, sending and taking
nothing, a window or close holder of another workstation, live or expired: clearing one is a human step. revoke (the
emergency path) is unchanged.

Acceptance 2b (Relay v0.25 durable sessions): sessions, session (read only, no lock), suspend, delete-session and
resume take CLUSTER first, like the 2a ops, and the tool mints and persists every operation id and successor name
(no --operation-id, no --name). Ownership is the hub database's (job first); "accepted" is never "done": only the
database predicates (Suspended, purged, native-ready) complete a transition. `close` deletes and purges every owned
session (and, with --release-own-manual-pins, releases the admin's own manual pins), `open` refuses while one is not
purged. docs/runbooks/relay-e2e-window.md, "Acceptance 2b ops".

Exit codes: 0 done; 1 a step failed; 2 refused before any authority; 3 revoke NOT confirmed (an account may still
hold a role: run `revoke` NOW); 7 the Lease is held by someone else, another command holds the workstation lock, or
a call container still runs.
Secrets travel only through stdin pipes and the file sops manages; nothing is printed or written to disk. The one
exception is download-archive's FILE: the agent workspace it was asked for (0600; docs/runbooks/relay-e2e-window.md).
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import functools
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
CTX = ["kubectl", "--context", "admin@ai"]
ISSUER = "https://id.chifor.me/realms/relay"
REALM = "relay"
ADMIN_EMAIL = "relay-e2e-admin@ailab.invalid"  # registrationEmailAsUsername: username == email; .invalid
TESTER_EMAIL = "relay-e2e-tester@ailab.invalid"
# The Keycloak user ids, pinned: ops.relay_e2e_reap (setup.sql) holds the same two subjects as literals, and every
# revoke here works from these, so a close needs neither Keycloak nor OpenBao to strip both roles. A recreated
# account (new id) is refused by `open` until this file and setup.sql both name it.
ADMIN_UID = "5690197d-9bee-48aa-8ca3-a6c8e526bca1"
TESTER_UID = "a5ec54fd-e714-4ebb-a239-719534e11775"
ADMIN_NAME = "relay-e2e-admin (automation)"  # relay-e2e-call.py EXPECTED_NAME
TESTER_NAME = "relay-e2e-tester (Playwright)"
BAO_PATH = "relay/e2e-admin-oidc"  # mount af; not under any dev-worker policy
SEED_SCOPE = "dev-worker-4.json"
SEED_FIELDS = ("relay_tester_user", "relay_tester_password")
INSTALLATIONS = {  # relay-e2e-call.py pins the same; a window uses one (--cluster)
    "ailab-k8s-3": "bb258def-09c2-43fd-a206-55f01b21577c",  # paired 2026-12-11 on v0.20.1: the first with the fixed runtime
    "ailab-k8s-4": "cc741145-f21b-4254-bda5-a901a23fff55",  # paired 2026-12-12 on v0.21.0: renderer 6, per-slot access
}
REVISE_RELEASES = ("current", "keep", "applied")  # relay-e2e-call.py takes the same
SLOT_PRESETS = ("relay-only", "web-full", "web-listed")  # relay-e2e-call.py SLOT_PRESETS holds what each sets
AGENT_NAME = "pw-validate-1"  # relay-e2e-call.py pins the same
# The default --cluster: the newest pairing, whose frozen runtime matches the current release. A cluster paired
# on an older release keeps that release's runtime. ailab-k8s-1 (581e19fb) and ailab-k8s-2 (df04a441) predated
# relay #890 (model turns answered 503) and were uninstalled on 2026-12-12. ailab-k8s-3 (renderer 5) has no per-slot
# access; ailab-k8s-4 (renderer 6, v0.21.0) does.
DEFAULT_CLUSTER = "ailab-k8s-4"
LEASE = "relay-e2e-window"
REAPER_CRONJOB = "relay-e2e-reaper"
IMAGE = "python:3.13-bookworm@sha256:073ffebb96ae4d0ed73ccad59f08c47bd84af8a79f5258130f8458ac50ad9ff4"
MAX_MINUTES = 45  # the window, from the Lease to its deadline; no extensions
CLEANUP_S = 900  # what one close may hold the Lease for. A close of an open window never holds it past the
#                  window's HARD END = deadline + CLEANUP_S (encoded in the holder name), however often it runs.
TEARDOWN_WAIT_S = 300  # how long close waits for Relay to finish deleting the agents' workspaces
REVOKED = "0 memberships, 0 sessions"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NS = uuid.UUID("6f0c1a52-6a0e-4c1e-9f55-2c3f0e0e2e2e")  # operation ids derived from it are stable on retry
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")  # relay-e2e-call.py takes the same
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# download-archive: an archive is about 1 GB, which the LAN moves in well under a minute. 30 minutes allows >= 0.6
# MB/s and is still inside the 45-minute window. The transfer stops at an ABSOLUTE time (--until, epoch seconds) fixed
# when the window is checked: DOWNLOAD_MARGIN_S before the window's deadline, at most DOWNLOAD_S away. Setup time
# (the database lookup, OpenBao, sign-in, the listing) comes out of the transfer's time, never out of the margin.
DOWNLOAD_S = 1800  # relay-e2e-call.py DOWNLOAD_MAX_S
DOWNLOAD_MARGIN_S = 120
DOWNLOAD_MIN_S = 120  # less transfer time than this left when the container would start: refused
LOGOUT_GRACE_S = 60  # the container may sign out this long after --until; then it is removed (< DOWNLOAD_MARGIN_S)
FREE_MARGIN = 64 << 20  # free space FILE's filesystem must keep beyond the archive
ARCHIVE_PART = "archive.part"  # relay-e2e-call.py DOWNLOAD_PART, in the fresh directory mounted at its OUT_DIR
# A window's holder names the installation `open` bound it to (its first 8 hex digits; unique among INSTALLATIONS)
# and, like a close's, the workstation that took it: window-<inst8>-<ws8><hex4>-<end>, close-<ws8><hex4>-<end>
# (<ws8>: the first 8 hex of this workstation's id, WORKSTATION_FILE). ONE designated workstation runs windows:
# every command that reads or takes the Lease refuses (rc 7) a window or close holder of another workstation, or an
# untagged one an older tool wrote, live or expired (foreign_holder); clearing that is a human step.
HOLDER_RE = re.compile(r"^window-([0-9a-f]{8})-([0-9a-f]{8})[0-9a-f]{4}-\d+$")
CLOSE_HOLDER_RE = re.compile(r"^close-([0-9a-f]{8})[0-9a-f]{4}-\d+$")
WORKSTATION_RE = re.compile(r"^[0-9a-f]{16}$")
POLL_S = 10  # remove's database poll
PSQL_TIMEOUT_S = 120  # one database read, at most (wait_removed caps it at the time left)
PREVIEW_MAX_BYTES = 64 << 10  # a restore-preview FILE is a few KiB
# The private state directory: ONE fixed path per workstation user (no environment override, so every shell and
# every run of this tool meets the same lock and the same state), 0700:
#   window.lock  the workstation lock. open, close, revise, slot and every 2a command (add, stop, capture-now,
#                captures, restore-preview, pin, unpin, remove) hold it for their whole run, so no two of them
#                interleave: only this tool creates window-* and close-* holders, so a close can no longer take the
#                Lease over between a command's Lease check and its write. close waits for it (LOCK_WAIT_S); every
#                other command refuses at once (rc 7). An OS lock on byte 0 (fcntl.flock / msvcrt.locking LK_NBLCK):
#                it dies with its process, so a crashed command leaves no stale holder. A killed command's CONTAINER
#                can outlive it: see CALL_LABEL. Lease EXPIRY is the container's: every write carries --until = the
#                window's deadline less WRITE_MARGIN_S, checked immediately before the HTTP write.
#   state.json   pendingCaptures {worker: archiveId}: capture-now dispatches with no definite answer (capture-now of
#                that worker first queries that id, and re-sends the SAME id, never a new one, only when the query
#                proves it absent or is itself ambiguous);
#                previews {installation/worker/archive: [sha256]}: the FILEs restore-preview --out wrote (add --preview
#                refuses any other). Read-modified-written only under the lock.
#   workstation-id  this workstation's id (WORKSTATION_FILE): its first 8 hex tag every Lease holder this tool writes.
STATE_DIR = Path.home() / ".relay-e2e-window"  # tests relocate it (the lock and the state together), nothing else
STATE_FILE = "state.json"
LOCK_FILE = "window.lock"
WORKSTATION_FILE = "workstation-id"  # 16 random hex, made on first use under the lock (0600): the Lease holders' tag
LEGACY_PENDING_FILE = "pending-captures.json"  # an earlier draft's record: never used live; refused, not imported
# Every call container carries CALL_LABEL and a name from its holder and op. The workstation lock dies with a killed
# command, its authenticated container does not: open and revise refuse while one runs, and close waits for them (at
# most CALL_DRAIN_S), then stops the rest, before it takes the Lease.
CALL_LABEL = "ailab.relay-e2e-call=1"
CALL_DRAIN_S = 120
CALL_POLL_S = 2.0
LOCK_WAIT_S = 1800  # close waits this long for a running command (remove's container and wait: < 1600 s)
LOCK_POLL_S = 1.0
STATE_LOCK_WAIT_S = 30  # a state write outside a command (never in this tool's own flows)
WRITE_MARGIN_S = 60  # a write's --until: this long before the window's deadline (and so the Lease's end)
PREVIEWS_KEPT = 16  # recorded FILE digests per (installation, worker, archive)
# capture-now: the hub's refusals that prove the capture does not exist, from the v0.24.0 source. requestAdminCapture
# (agent-archives/admin.ts:38-98) runs in ONE transaction: it looks the id up first (an id it already has, of that
# worker and on-demand, is answered with that capture: admin.ts:51-56), then throws capture_not_running (admin.ts:78)
# or, in queueCapture (controls.ts:63-154), capture_unsupported (:84), capture_ending (:97), capture_busy (:110) or
# rate_limited (:123), each BEFORE the INSERT (:125). Those four codes therefore prove the id absent, a re-sent one
# included. A fresh id was never sent before, so for it the refusals thrown before the lookup also settle it:
# rate_limited (the worker mutex's wait, store.ts:123, or controls.ts:123), the auth codes, and REQUEST_FAILED (the
# body check, admin.ts:101-104). 408, an uncoded 429 (the global limiter, main.ts:189), any 5xx, a malformed or
# mismatched 200 and no answer prove nothing: the id stays pending.
CAPTURE_ID_ABSENT = frozenset({"capture_not_running", "capture_unsupported", "capture_ending", "capture_busy"})
CAPTURE_NOT_CREATED = CAPTURE_ID_ABSENT | {"rate_limited", "FORBIDDEN", "UNAUTHENTICATED", "ORIGIN_DENIED",
                                           "REQUEST_FAILED"}
# The only container stderr this host forwards: the call script's own argument refusals (argparse), sanitized.
ARGPARSE_ERROR_RE = re.compile(r"^relay-e2e-call\.py(?: [a-z-]+)?: error: ")
KCADM = (
    'K=/opt/keycloak/bin/kcadm.sh; C=/tmp/kcadm-$$.cfg; trap "rm -f $C" EXIT; '
    '$K config credentials --config $C --server http://localhost:8080 --realm master '
    '--user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null && '
    '$K "$@" --config $C'
)
BAO = 'read -r t; export BAO_TOKEN="$t" BAO_TLS_SERVER_NAME=openbao.openbao.svc; '


class Refused(Exception):
    """Refused before any authority was granted (rc 2)."""


def log(msg: str) -> None:
    try:  # reporting must never abort the cleanup that revokes the roles
        print(f"relay-e2e-window: {msg}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def emit(obj) -> None:
    try:
        print(json.dumps(obj, indent=1), flush=True)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- bounded subprocesses
class ToolFailed(SystemExit):
    """A subprocess failed. Its message names the tool and the exit code (or the timeout) only: never its stderr,
    which can echo what it was given (a psql error quotes a value, a kubectl error a request)."""


def run(args, stdin: bytes | None = None, check=True, timeout: float = 120, what: str | None = None) -> bytes:
    what = what or os.path.basename(str(args[0]))
    try:
        p = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=max(0.001, timeout))
    except subprocess.TimeoutExpired:
        raise ToolFailed(f"relay-e2e-window: {what} timed out after {timeout:.0f}s")
    except OSError as e:
        raise ToolFailed(f"relay-e2e-window: {what} could not start ({type(e).__name__})")
    if check and p.returncode != 0:
        raise ToolFailed(f"relay-e2e-window: {what} failed (exit {p.returncode})")
    return p.stdout


def failure(e: BaseException) -> str:
    """What a log line may say about a failure: this tool's own SystemExit text (a ToolFailed names the tool and its
    exit code; the others are literals here), else only the exception's type (its text may quote what it parsed)."""
    return f"{type(e).__name__}: {e}" if isinstance(e, SystemExit) else type(e).__name__


def breakglass() -> bytes:
    import base64
    raw = run(CTX + ["-n", "openbao", "get", "secret", "openbao-breakglass-token", "-o", "jsonpath={.data.root_token}"])
    return base64.b64decode(raw).strip()


def bao(script: str, payload: bytes = b"") -> bytes:
    return run(CTX + ["-n", "openbao", "exec", "-i", "openbao-0", "--", "sh", "-c", BAO + script],
               breakglass() + b"\n" + payload, what="bao")


def kc(*args, stdin: bytes | None = None) -> bytes:
    return run(CTX + ["-n", "keycloak", "exec", "-i", "deploy/keycloak", "-c", "keycloak", "--",
                      "sh", "-c", KCADM, "kc", *args], stdin, what="kcadm")


def psql(sql: str, _timeout: float = PSQL_TIMEOUT_S, **params: str) -> str:
    """SQL on stdin; values only as psql variables (`:'name'`), never interpolated into it."""
    var = [a for k, v in params.items() for a in ("-v", f"{k}={v}")]
    return run(CTX + ["-n", "relay", "exec", "-i", "relay-postgres-0", "-c", "postgres", "--",
                      "psql", "-X", "-U", "postgres", "-d", "relay", "-v", "ON_ERROR_STOP=1", *var, "-tA"],
               sql.encode(), timeout=_timeout, what="psql").decode().strip()


READ_PREAMBLE = ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL statement_timeout = '30s'; "
                 "SELECT set_config('relay.tenant_id', :'tenant', true) \\gset\n")


def psql_read(sql: str, _timeout: float = PSQL_TIMEOUT_S, **params: str) -> str:
    """One FIXED, reviewed SELECT (a READ_SQL constant) in ONE read-only repeatable-read snapshot (one statement per
    observation, as the hub's own list does), as `postgres` with `-q` so only that SELECT's row prints. psql runs as
    a superuser, which bypasses FORCE RLS, so every statement carries its own explicit `tenant_id = :'tenant'`
    predicate (tests check each constant); the set_config is parity only. Values go only through psql variables;
    numerics are read as ::text. A statement that is not a plain SELECT/WITH is refused here too (the tests parse
    every constant; this is only the belt)."""
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    if head not in ("SELECT", "WITH") or ";" in sql:
        raise SystemExit("relay-e2e-window: psql_read takes one SELECT")
    if "tenant" not in params:
        raise SystemExit("relay-e2e-window: psql_read needs the tenant variable")
    var = [a for k, v in params.items() for a in ("-v", f"{k}={v}")]
    return run(CTX + ["-n", "relay", "exec", "-i", "relay-postgres-0", "-c", "postgres", "--",
                      "psql", "-X", "-q", "-U", "postgres", "-d", "relay", "-v", "ON_ERROR_STOP=1", *var, "-tA"],
               (READ_PREAMBLE + sql + ";\nCOMMIT;\n").encode(), timeout=_timeout, what="psql").decode().strip()


def _json_tail(raw: bytes):
    t = raw.decode()
    return json.loads(t[t.find("{"):])


# ---------------------------------------------------------------- accounts
def kc_user_id(email: str) -> str | None:
    out = kc("get", "users", "-r", REALM, "-q", f"username={email}", "-q", "exact=true", "--fields", "id")
    ids = re.findall(UUID, out.decode())
    if len(ids) > 1:
        raise SystemExit(f"relay-e2e-window: more than one Keycloak user matches {email}")
    return ids[0] if ids else None


def subject_of(uid: str) -> str:
    return f"{ISSUER}|{uid}"


ADMIN_SUBJECT, TESTER_SUBJECT = subject_of(ADMIN_UID), subject_of(TESTER_UID)


def create_user(email: str, last: str) -> str:
    """Refuses an existing username: realm sign-up is open, so an account found under this name is never adopted."""
    if kc_user_id(email):
        raise SystemExit(f"relay-e2e-window: the Keycloak user {email} already exists; not adopting it")
    u = {"username": email, "email": email, "emailVerified": True, "enabled": True,
         "firstName": "Relay", "lastName": last, "requiredActions": []}
    return re.findall(UUID, kc("create", "users", "-r", REALM, "-f", "-", "-i",
                               stdin=json.dumps(u).encode()).decode())[0]


def set_password(uid: str, pw: str) -> None:
    kc("update", f"users/{uid}/reset-password", "-r", REALM, "-f", "-",
       stdin=json.dumps({"type": "password", "value": pw, "temporary": False}).encode())


def admin_creds() -> dict:
    d = json.loads(bao(f"bao kv get -mount=af -format=json {BAO_PATH}"))["data"]["data"]
    if d.get("username") != ADMIN_EMAIL or d.get("subject") != ADMIN_SUBJECT:
        raise SystemExit("relay-e2e-window: the stored e2e-admin username or subject is not the pinned one")
    return d


def provision_admin(rotate: bool) -> int:
    uid = kc_user_id(ADMIN_EMAIL)
    if rotate and not uid:
        raise SystemExit("relay-e2e-window: --rotate, but no Keycloak user exists")
    if not uid:
        uid = create_user(ADMIN_EMAIL, "e2e admin automation")
    elif not rotate:
        raise SystemExit("relay-e2e-window: the e2e-admin user already exists; use --rotate for a new password")
    pw = secrets.token_urlsafe(40)
    set_password(uid, pw)
    subject = subject_of(uid)
    bao(f"bao kv put -mount=af {BAO_PATH} username={ADMIN_EMAIL} subject='{subject}' keycloak_user_id={uid} "
        f"password=- >/dev/null", pw.encode())
    want = hashlib.sha256(pw.encode()).hexdigest()[:12]
    got = hashlib.sha256(admin_creds()["password"].encode()).hexdigest()[:12]
    pw = None
    print(json.dumps({"keycloakUserId": uid, "subject": subject, "openbao": f"af/{BAO_PATH}",
                      "passwordSha256Prefix": {"set": want, "stored": got, "match": want == got}}, indent=1))
    return 0 if want == got else 1


def provision_tester() -> int:
    uid = create_user(TESTER_EMAIL, "e2e tester automation")
    print(json.dumps({"keycloakUserId": uid, "subject": subject_of(uid),
                      "next": "set its password with the shim (sops edit), then merge the seed"}, indent=1))
    return 0


def _viewer_tools():
    spec = importlib.util.spec_from_file_location("relay_viewer_provision", HERE / "relay-viewer-provision.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_CALL = []


def call_tools():
    """relay-e2e-call.py as a module (stdlib only, no side effects on import): its shape checks, the preview view and
    safe_text, so the host checks FILE and the container's answers by the same rules the container applies."""
    if not _CALL:
        spec = importlib.util.spec_from_file_location("relay_e2e_call_tools", HERE / "relay-e2e-call.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _CALL.append(m)
    return _CALL[0]


def shim(path: str) -> int:
    """Run BY `sops edit` as $EDITOR: the seed first, then Keycloak. A Keycloak refusal exits non-zero and sops
    discards the buffer, so nothing changes (the viewer's shim, relay-viewer-provision.py, verified this)."""
    uid = kc_user_id(TESTER_EMAIL)
    if not uid:
        raise SystemExit("relay-e2e-window: no tester user yet; run provision-tester first")
    v = _viewer_tools()
    with open(path, encoding="utf-8") as f:
        text = f.read()
    pw = secrets.token_urlsafe(32)
    text = v.edit_seed(text, SEED_SCOPE, {SEED_FIELDS[0]: TESTER_EMAIL, SEED_FIELDS[1]: pw})
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    text = None
    set_password(uid, pw)
    pw = None
    log("tester seed written, then its password set in Keycloak (not printed); sops saves on exit")
    return 0


# ---------------------------------------------------------------- memberships and sessions
def counts(subject: str) -> str:
    return psql(
        "SELECT (SELECT count(*) FROM memberships m JOIN users u ON u.id=m.user_id WHERE u.subject=:'subject')"
        "||' memberships, '||(SELECT count(*) FROM sessions s JOIN users u ON u.id=s.user_id "
        "WHERE u.subject=:'subject')||' sessions'", subject=subject)


def role_of(subject: str) -> str:
    return psql("SELECT coalesce(string_agg(m.role, ','), '') FROM memberships m JOIN users u ON u.id=m.user_id "
                "WHERE u.subject=:'subject'", subject=subject)


def revoke(subject: str) -> str:
    psql("BEGIN; DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); "
         "DELETE FROM memberships WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); COMMIT;",
         subject=subject)
    return counts(subject)


def grant(subject: str, name: str, role: str) -> None:
    run(CTX + ["-n", "relay", "exec", "deploy/relay", "-c", "relay", "--", "node", "dist/scripts/member.js",
               "--subject", subject, "--name", name, "--role", role], what="member.js")
    got = role_of(subject)
    if got != role:
        raise SystemExit(f"relay-e2e-window: {name} reads back role {got!r}, not {role!r}")


def end_sso(uid: str) -> None:
    kc("create", f"users/{uid}/logout", "-r", REALM)


# An agent is DONE when it is removed and its environment is gone: Relay's own "deleted" (lifecycle.ts agentState):
# no operation in state unknown, and a succeeded stop/destroy or a destroyed environment. removed_at alone is set
# when removal is QUEUED, so it is not enough.
UNDONE = (
    "w.removed_at IS NULL OR (w.current_environment_id IS NOT NULL AND ("
    " EXISTS (SELECT 1 FROM agent_environment_operations o WHERE o.environment_id = w.current_environment_id"
    "   AND o.kind <> 'observe' AND o.state = 'unknown')"
    " OR NOT (EXISTS (SELECT 1 FROM agent_environments e WHERE e.tenant_id = w.tenant_id"
    "   AND e.id = w.current_environment_id AND e.state = 'destroyed')"
    "   OR EXISTS (SELECT 1 FROM agent_environment_operations o WHERE o.environment_id = w.current_environment_id"
    "   AND o.kind IN ('stop','destroy') AND o.state = 'succeeded'))))"
)


def undone_agents() -> list[dict]:
    """Every agent relay-e2e-admin added that is not fully deleted: the ONLY agents close may touch (by ID)."""
    out = psql(
        "SELECT coalesce(json_agg(json_build_object('workerId', w.id, 'name', w.name, 'jobId', j.id, "
        "'installationId', w.installation_id, 'removed', w.removed_at IS NOT NULL, "
        "'logicalSessionId', w.logical_session_id) ORDER BY j.created_at), '[]') "
        "FROM cluster_start_jobs j JOIN workers w ON w.id = j.worker_id AND w.tenant_id = j.tenant_id "
        "WHERE j.actor_id = (SELECT id FROM users WHERE subject=:'subject') AND (" + UNDONE + ")",
        subject=ADMIN_SUBJECT)
    return json.loads(out or "[]")


def admin_edited_slots() -> list[dict]:
    """Every agent slot relay-e2e-admin edited (relay-e2e-call.py slot-access edits search first, and the hub records
    each search edit with its slot), and whether the admin's latest edit there is still the latest by anyone: no
    other actor edited that slot's search, or any egress of that installation (its operations carry no slot), after
    it. close resets only those: a slot someone else changed since is theirs."""
    out = psql(
        "WITH a AS (SELECT id FROM users WHERE subject=:'subject'), "
        "m AS (SELECT installation_id::text AS i, slot, max(created_at) AS at FROM cluster_slot_search_operations "
        "WHERE actor_id = (SELECT id FROM a) GROUP BY 1, 2) "
        "SELECT coalesce(json_agg(json_build_object('installationId', m.i, 'slot', m.slot, 'stillTheAdmins', "
        # NULL-safe (IS DISTINCT FROM): an edit with no actor is someone else's, never the admin's
        "NOT EXISTS (SELECT 1 FROM cluster_slot_search_operations s WHERE s.installation_id::text = m.i "
        "AND s.slot = m.slot AND s.actor_id IS DISTINCT FROM (SELECT id FROM a) AND s.created_at > m.at) AND "
        "NOT EXISTS (SELECT 1 FROM cluster_egress_operations e WHERE e.installation_id::text = m.i "
        "AND e.actor_id IS DISTINCT FROM (SELECT id FROM a) AND e.created_at > m.at)) ORDER BY m.i, m.slot), '[]') "
        "FROM m",
        subject=ADMIN_SUBJECT)
    return json.loads(out or "[]")


def widened(s: dict) -> bool:
    """A slot that gives its agent more than Relay only with search off (the owner's default). An unknown search
    state (search not configured, or a slot the search view omits) is not search on."""
    return s.get("mode") != "relay" or bool(s.get("hosts")) or s.get("search") is True


# ---------------------------------------------------------------- the Lease
# relay_operator_session's fenced protocol (resourceVersion-conditioned writes, expires-at annotation), which the
# reaper's lease.py shares, on this window's own Lease. The holder name carries the hard end: "<kind>-<hex>-<epoch>".
def lease_tools():
    sys.path.insert(0, str(HERE))
    import relay_operator_session as ros  # noqa: E402
    ros.LEASE = LEASE

    def unused(*_a, **_k):
        raise RuntimeError("not used by the e2e window")
    o = ros.Ops(creds=unused, grant=unused, revoke=unused, end_sso=unused,
                kubectl=lambda args, stdin=None, timeout=60, check=True: run(CTX + list(args), stdin, check, timeout),
                docker=unused, git_show=unused, git_is_reviewed=unused)
    return ros, o


def holder_end(holder: str) -> float:
    try:
        return float(holder.rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return 0.0


def holder_workstation(holder: str) -> str | None:
    """The workstation tag (8 hex) of a window or close holder this tool writes, or None (untagged, or another kind)."""
    m = HOLDER_RE.fullmatch(holder or "")
    if m:
        return m.group(2)
    m = CLOSE_HOLDER_RE.fullmatch(holder or "")
    return m.group(1) if m else None


def foreign_holder(holder: str, tag: str) -> str | None:
    """Why the Lease's holder is not this workstation's to read or take (rc 7, nothing sent, nothing taken): a window
    or close holder tagged with another workstation, or one with no tag (an older relay-e2e-window.py), live or
    expired. None for this workstation's, for the reaper's (another kind) and for no holder. Only one workstation
    runs windows; a holder from elsewhere is cleared by hand, never adopted."""
    if not holder or not holder.startswith(("window-", "close-")):
        return None
    t = holder_workstation(holder)
    if t == tag:
        return None
    who = f"workstation {t}" if t else "an untagged holder (an older relay-e2e-window.py)"
    return (f"the Lease holder {holder!r} is {who}, not this workstation ({tag}); only one workstation runs e2e "
            "windows, so nothing is sent or taken. If no command runs there and the holder has expired (the reaper "
            "has then revoked both accounts), clear it by hand: "
            f"`kubectl --context admin@ai -n relay delete lease {LEASE}`")


def workstation_tag() -> str:
    """The first 8 hex of this workstation's id (state_dir()/WORKSTATION_FILE). The id is made on first use (16
    random hex), under the workstation lock, mode 0600, written atomically. Unreadable or malformed: fail closed."""
    path = state_dir() / WORKSTATION_FILE

    def read() -> str | None:
        try:
            v = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise SystemExit(f"relay-e2e-window: cannot read {path} ({type(e).__name__}): fix it; a new id would make "
                             "this workstation's own window foreign")
        if not WORKSTATION_RE.fullmatch(v):
            raise SystemExit(f"relay-e2e-window: {path} is malformed (16 hex expected): fix it; a new id would make "
                             "this workstation's own window foreign")
        return v
    v = read()
    if v is None:
        with workstation_lock(STATE_LOCK_WAIT_S):
            v = read()
            if v is None:
                v = secrets.token_hex(8)
                tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as f:
                    f.write(v + "\n")
                os.replace(tmp, path)
    return v[:8]


class Lease:
    def __init__(self, ros, o):
        self.ros, self.o = ros, o

    def current(self) -> tuple[str, float, dict | None]:
        cur = self.ros._lease_get(self.o)
        return (self.ros._lease_holder(cur) if cur else ""), (self.ros._lease_exp(cur) if cur else 0.0), cur

    def take(self, me: str, expires_at: float, adopt_window: bool = False) -> bool:
        """Conditional on resourceVersion. Takes an absent, released or expired Lease; with adopt_window also a
        live one held by an OPEN window (close takes over from open). Never another close or the reaper, and never a
        holder of another workstation than me's (foreign_holder, on the very read the write is conditioned on)."""
        try:
            holder, _, cur = self.current()
            now = time.time()
            if foreign_holder(holder, holder_workstation(me) or ""):
                return False
            if cur is None:
                self.o.kubectl(["create", "-f", "-"], stdin=self.ros._lease_doc(me, expires_at, now), timeout=30)
            elif self.ros._lease_expired(cur, now) or (adopt_window and holder.startswith("window-")):
                self.o.kubectl(["replace", "-f", "-"], timeout=30, stdin=self.ros._lease_doc(
                    me, expires_at, now, cur["metadata"]["resourceVersion"]))
            else:
                return False
            return self.mine(me)
        except BaseException:  # noqa: BLE001 - a conflict, a timeout: not taken
            return False

    def mine(self, me: str) -> bool:
        """Checked before EVERY grant and revoke: a successor (another close, the reaper, a new window) owns the
        roles once it holds the Lease."""
        try:
            holder, exp, _ = self.current()
            return holder == me and time.time() < exp
        except BaseException:  # noqa: BLE001
            return False

    def release(self, me: str) -> None:
        try:
            self.ros.lease_release(self.o, me)
        except BaseException as e:  # noqa: BLE001 - it expires on its own
            log(f"Lease release failed ({type(e).__name__}); it expires on its own")


# ---------------------------------------------------------------- the admin calls
_HOLDER = {"id": None}  # the holder the running command acts under (open's, close's, or the bound window's)


def set_holder(holder: str | None) -> None:
    _HOLDER["id"] = holder


def container_name(op: str) -> str:
    """relay-e2e-<op>-<holder>-<hex6>: `docker ps` names the window and the op of a call container that outlived a
    killed command (every one also carries CALL_LABEL, which is what open, revise and close look for)."""
    holder = re.sub(r"[^a-z0-9-]", "", str(_HOLDER["id"] or "noholder"))[:64] or "noholder"
    return f"relay-e2e-{re.sub(r'[^a-z-]', '', op)[:24]}-{holder}-{secrets.token_hex(3)}"


def call_containers() -> list[str]:
    """The ids of the call containers that run now (CALL_LABEL). Raises ToolFailed when docker cannot say."""
    out = run(["docker", "ps", "-q", "--filter", f"label={CALL_LABEL}"], timeout=60, what="docker ps")
    return [x for x in out.decode("ascii", "replace").split() if re.fullmatch(r"[0-9a-f]{12,64}", x)]


def calls_running() -> str | None:
    """Why open or revise must not start: a call container still runs (a killed command's), or docker cannot say."""
    try:
        ids = call_containers()
    except SystemExit as e:
        return f"cannot list the relay-e2e call containers ({failure(e)})"
    return (f"{len(ids)} relay-e2e call container(s) still run (a killed command's): wait for them, or run `close`"
            if ids else None)


def drain_calls(wait_s: float | None = None) -> bool:
    """close, before it takes the Lease: wait (at most CALL_DRAIN_S) for every call container to exit, then
    `docker stop` the rest. True when none runs any more."""
    deadline = time.monotonic() + (CALL_DRAIN_S if wait_s is None else wait_s)
    said = False
    while True:
        try:
            ids = call_containers()
        except SystemExit as e:
            log(f"cannot list the relay-e2e call containers ({failure(e)})")
            return False
        if not ids:
            return True
        if time.monotonic() >= deadline:
            break
        if not said:
            log(f"{len(ids)} relay-e2e call container(s) still run (a killed command's): waiting up to "
                f"{CALL_DRAIN_S if wait_s is None else wait_s:.0f} s before stopping them")
            said = True
        time.sleep(CALL_POLL_S)
    log(f"stopping {len(ids)} relay-e2e call container(s) that outlived the wait")
    try:
        run(["docker", "stop", "-t", "10", *ids], timeout=120, what="docker stop")
    except SystemExit as e:
        log(f"docker stop failed ({failure(e)})")
    try:
        return not call_containers()
    except SystemExit as e:
        log(f"cannot list the relay-e2e call containers ({failure(e)})")
        return False


def call(username: str, password: str, *op: str, timeout: float = 600, mount: str | None = None) -> tuple[int, dict]:
    """mount (download-archive only): one fresh, empty host directory, the container's only writable path (its
    OUT_DIR). On a POSIX host the container runs as this user, so the file it writes there is the caller's.
    A write op (relay-e2e-call.py WRITE_OPS) without --until is refused here, before any container starts. Of the
    container's stderr only the call script's own argument refusals are forwarded (sanitized); any other line is
    withheld and counted (a traceback could quote what the hub answered)."""
    if op and op[0] in call_tools().WRITE_OPS and "--until" not in op:
        log(f"refusing, nothing sent: {op[0]} is a write and needs --until (the window's deadline)")
        return 2, {"op": op[0], "sent": False, "error": "a write needs --until: nothing sent"}
    container = container_name(op[0])
    out = []
    if mount is not None:
        out = ["-v", f"{mount}:/out"] + (["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else [])
    try:
        p = subprocess.run(["docker", "run", "--rm", "-i", "--name", container, "--label", CALL_LABEL,
                            "--network", "bridge", *out,
                            "-v", f"{HERE}:/tool:ro", IMAGE, "python3", "-I", "/tool/relay-e2e-call.py",
                            "--username", username, *op],
                           input=(password + "\n").encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        run(["docker", "rm", "-f", container], check=False, timeout=75)
        return 1, {"op": op[0], "error": f"timed out after {timeout:.0f}s"}
    except BaseException:  # Ctrl-C: the container must not outlive this process (nor keep writing into the mount)
        run(["docker", "rm", "-f", container], check=False, timeout=75)
        raise
    lines = p.stderr.decode("utf-8", "replace").splitlines()
    shown = [call_tools().safe_text(line, 300) for line in lines if ARGPARSE_ERROR_RE.match(line)]
    for line in shown:
        log(f"container: {line}")
    if len(lines) > len(shown):
        log(f"the container wrote {len(lines) - len(shown)} other stderr line(s): withheld")
    try:
        out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {"op": op[0], "error": f"no JSON result (exit {p.returncode})"}
    if not isinstance(out, dict):
        out = {"op": op[0], "error": f"no JSON object (exit {p.returncode})"}
    return p.returncode, out


# ---------------------------------------------------------------- preflight (read-only)
def preflight(expect_release: str, cluster: str) -> dict:
    facts: dict = {}
    for email, uid in ((ADMIN_EMAIL, ADMIN_UID), (TESTER_EMAIL, TESTER_UID)):
        if kc_user_id(email) != uid:
            raise Refused(f"{email} is not the pinned Keycloak user {uid} (recreated? update this script and "
                          "setup.sql, then re-run the reaper setup)")
    src = psql("SELECT coalesce(string_agg(prosrc, ''), '') FROM pg_proc WHERE proname = 'relay_e2e_reap'")
    if f"'{ADMIN_SUBJECT}'" not in src or f"'{TESTER_SUBJECT}'" not in src:
        raise Refused("ops.relay_e2e_reap is missing or does not name both pinned accounts: run "
                      "scripts/relay-operator-reaper-setup.py from a checkout with the current setup.sql")
    cj = json.loads(run(CTX + ["-n", "relay", "get", "cronjob", REAPER_CRONJOB, "-o", "json"]))
    last = (cj.get("status") or {}).get("lastSuccessfulTime")
    age = time.time() - calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ")) if last else None
    facts["reaperLastSuccessAgeS"] = None if age is None else int(age)
    if cj["spec"].get("suspend") or age is None or age > 900:
        raise Refused(f"the reaper is not healthy (suspended={cj['spec'].get('suspend')}, last success {last})")
    d = json.loads(run(CTX + ["-n", "relay", "get", "deploy", "relay", "-o", "json"]))
    release = ((d["spec"]["template"]["metadata"].get("annotations") or {}).get("chifor.me/release") or "")
    st = d.get("status") or {}
    want = d["spec"].get("replicas", 1)
    facts["release"] = release
    if not release.startswith(expect_release + "-"):
        raise Refused(f"live release is {release!r}, not {expect_release}")
    if not (st.get("observedGeneration") == d["metadata"]["generation"] and st.get("updatedReplicas") == want
            and st.get("availableReplicas") == want and not st.get("unavailableReplicas")):
        raise Refused("the relay Deployment is still rolling out")
    # Best effort: Relay's own admission (capacity.ts) also counts physical and storage reservations, and refuses
    # cleanly; this only avoids granting roles for a cluster that is visibly full or not ready. Agent slots are the
    # DEFINITION's (s01..s04; s00 is the canary slot), each enabled and not draining; every agent of the
    # installation that is not fully deleted holds one (a failed start never removed, a pending teardown).
    env = psql("SELECT e.lifecycle || ',' || (e.paused_at IS NOT NULL) || ',' || coalesce(e.readiness, '') || ',' || "
               "(SELECT count(*) FROM jsonb_array_elements(e.definition->'slots') d JOIN cluster_slots s "
               " ON s.installation_id = e.installation_id AND s.name = d->>'name' "
               " AND s.state = 'enabled' AND NOT s.draining) || ',' || "
               "(SELECT count(*) FROM workers w WHERE w.installation_id = e.installation_id AND (" + UNDONE + ")) "
               "FROM cluster_environments e WHERE e.installation_id = :'inst'", inst=INSTALLATIONS[cluster])
    lifecycle, paused, readiness, slots, held = (env.split(",") + ["", "", "", "0", "0"])[:5]
    facts["installation"] = {"cluster": cluster, "lifecycle": lifecycle, "paused": paused == "true",
                             "readiness": readiness, "agentSlots": int(slots or 0), "slotsHeld": int(held or 0)}
    if lifecycle != "active" or paused == "true" or readiness != "ready" or int(slots or 0) <= int(held or 0):
        raise Refused(f"{cluster} cannot take an agent: {facts['installation']}")
    mine = undone_agents()
    if mine:
        raise Refused(f"{len(mine)} agent(s) of an earlier window not fully deleted; run `close` first: {mine}")
    for s in (ADMIN_SUBJECT, TESTER_SUBJECT):
        if counts(s) != REVOKED:
            raise Refused(f"{s} holds a role or a session outside any window; run `close` (or `revoke`) first")
    return facts


# ---------------------------------------------------------------- the workstation lock and the private state
class LockBusy(Exception):
    """Another relay-e2e-window command holds the workstation lock."""


_LOCK = {"owner": None, "depth": 0}  # this process's hold: reentrant in the thread that took it (open runs close)


def state_dir() -> Path:
    """The one directory of the workstation lock AND the state (STATE_DIR): they never split."""
    return Path(STATE_DIR)


def _try_lock(fd: int) -> bool:
    """One non-blocking attempt at an exclusive OS lock on the open lock file (byte 0 on Windows)."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # locking past the end of the file is allowed
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def workstation_lock(wait_s: float = 0.0):
    """The workstation lock (state_dir()/LOCK_FILE), held until the block ends; reentrant in the thread that holds it.
    Raises LockBusy after wait_s (0: at once). The OS releases it when the process ends, however it ends."""
    me = threading.get_ident()
    if _LOCK["owner"] == me:
        _LOCK["depth"] += 1
        try:
            yield
        finally:
            _LOCK["depth"] -= 1
        return
    d = state_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = d / LOCK_FILE
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline, said = time.monotonic() + wait_s, False
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise LockBusy(f"another relay-e2e-window command holds the workstation lock ({path}); nothing done: "
                               "retry when it has finished")
            if not said:
                log(f"waiting up to {wait_s:.0f} s for the workstation lock (another relay-e2e-window command runs)")
                said = True
            time.sleep(LOCK_POLL_S)
        _LOCK.update(owner=me, depth=1)
        try:
            yield
        finally:
            _LOCK.update(owner=None, depth=0)
            _unlock(fd)
    finally:
        os.close(fd)


def locked(wait_s: float = 0.0):
    """The command runs holding the workstation lock; if another command holds it: rc 7, nothing done."""
    def deco(fn):
        @functools.wraps(fn)
        def run_locked(*a, **k):
            try:
                with workstation_lock(wait_s if not callable(wait_s) else wait_s()):
                    return fn(*a, **k)
            except LockBusy as e:
                log(f"refusing: {e}")
                return 7
        return run_locked
    return deco


def _empty_state() -> dict:
    return {"version": 2, "pendingCaptures": {}, "previews": {}, "requests": {}, "resumes": {}, "sessionFinals": {},
            "windowSessions": {}}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _nat0(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _uuid_s(v) -> bool:
    return isinstance(v, str) and bool(UUID_RE.match(v))


REQUEST_KINDS = ("suspend", "stop", "delete")
# reserved: persisted and (about to be) printed, never sent. uncertain: dispatched, no definite answer (it survives a
# crash: it is written BEFORE the container starts). accepted: a validated 2xx (NOT done). refused: a coded 4xx.
# settled: the outcome the database proves. lost: proven NOT applied (R5), the only other state that allows a new id.
REQUEST_STATUSES = ("reserved", "uncertain", "accepted", "refused", "settled", "lost")
OPEN_STATUSES = ("reserved", "uncertain", "accepted")
ATTEMPT_STATUSES = ("reserved", "uncertain", "accepted", "refused", "failed", "ready", "lost")
OPEN_ATTEMPT = ("reserved", "uncertain", "accepted")
SETTLED_KEPT = 64  # settled records kept per kind


def _small(v, depth: int = 0) -> bool:
    """A persisted response: JSON of bounded depth and size (the container's reduced views only)."""
    if depth > 6:
        return False
    if v is None or isinstance(v, (bool, int, float)):
        return True
    if isinstance(v, str):
        return len(v) <= 4096
    if isinstance(v, list):
        return len(v) <= 256 and all(_small(x, depth + 1) for x in v)
    if isinstance(v, dict):
        return len(v) <= 64 and all(isinstance(k, str) and len(k) <= 64 and _small(x, depth + 1) for k, x in v.items())
    return False


def _request_ok(r) -> bool:
    return (isinstance(r, dict) and r.get("kind") in REQUEST_KINDS and _uuid_s(r.get("operationId"))
            and isinstance(r.get("body"), dict) and r["body"] == {"operationId": r["operationId"]}
            and isinstance(r.get("holder"), str) and _num(r.get("createdAt")) and _nat0(r.get("sentCount"))
            and r.get("status") in REQUEST_STATUSES and (r.get("firstResponse") is None or _small(r["firstResponse"]))
            and (r.get("settledAt") is None or _num(r["settledAt"])) and (r.get("until") is None or _num(r["until"]))
            and isinstance(r.get("supersededByClose", False), bool))


def _attempt_ok(n: int, a) -> bool:
    return (isinstance(a, dict) and a.get("n") == n and _uuid_s(a.get("operationId")) and isinstance(a.get("name"), str)
            and isinstance(a.get("body"), dict) and a["body"].get("operationId") == a["operationId"]
            and isinstance(a.get("previewSha256"), str) and bool(SHA256_RE.match(a["previewSha256"]))
            and _uuid_s(a.get("sourceWorkerId")) and _uuid_s(a.get("archiveId")) and isinstance(a.get("holder"), str)
            and a.get("status") in ATTEMPT_STATUSES and (a.get("jobId") is None or _uuid_s(a["jobId"]))
            and (a.get("workerId") is None or _uuid_s(a["workerId"]))
            and (a.get("firstResponse") is None or _small(a["firstResponse"]))
            and (a.get("until") is None or _num(a["until"])))


def _v2_ok(d: dict) -> bool:
    reqs, res, fin, ws = d.get("requests"), d.get("resumes"), d.get("sessionFinals"), d.get("windowSessions")
    return (isinstance(reqs, dict) and all(isinstance(k, str) and _request_ok(v) for k, v in reqs.items())
            and isinstance(res, dict) and all(
                _uuid_s(k) and isinstance(v, dict) and isinstance(v.get("attempts"), list)
                and all(_attempt_ok(i + 1, a) for i, a in enumerate(v["attempts"])) for k, v in res.items())
            and isinstance(fin, dict) and all(
                _uuid_s(k) and isinstance(v, dict) and _uuid_s(v.get("archiveId")) and _uuid_s(v.get("sourceWorkerId"))
                and isinstance(v.get("previewSha256"), str) and bool(SHA256_RE.match(v["previewSha256"]))
                for k, v in fin.items())
            and isinstance(ws, dict) and all(isinstance(k, str) and isinstance(v, list) and all(_uuid_s(x) for x in v)
                                             for k, v in ws.items()))


def read_state() -> dict:
    """state.json, validated. Missing: empty. Unreadable or malformed: fail closed (no capture-now, no add --preview)."""
    path = state_dir() / STATE_FILE
    legacy = state_dir() / LEGACY_PENDING_FILE
    if legacy.exists():
        raise SystemExit(f"relay-e2e-window: {legacy} is an earlier draft's record (that draft never ran live), which "
                         "this version does not read: note any capture id it names, delete it, then query each such id "
                         "with `captures WORKER --archive ID`")
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_state()
    except (OSError, ValueError) as e:
        raise SystemExit(f"relay-e2e-window: cannot read {path} ({type(e).__name__}): query each capture id it names "
                         "with `captures`, then fix or remove it")
    pend = d.get("pendingCaptures") if isinstance(d, dict) else None
    prev = d.get("previews") if isinstance(d, dict) else None
    ok = (isinstance(pend, dict) and isinstance(prev, dict)
          and all(isinstance(k, str) and UUID_RE.match(k) and isinstance(v, str) and UUID_RE.match(v)
                  for k, v in pend.items())
          and all(isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) and SHA256_RE.match(x)
                                                                      for x in v) for k, v in prev.items()))
    # version 1: only pendingCaptures and previews. version 2 adds the 2b records, each validated here.
    v1 = ok and set(d) <= {"pendingCaptures", "previews"}
    if ok and not v1:
        ok = d.get("version") == 2 and set(d) == set(_empty_state()) and _v2_ok(d)
    if not ok:
        raise SystemExit(f"relay-e2e-window: {path} is malformed: query each capture id it names with `captures`, "
                         "then fix or remove it")
    out = _empty_state()
    out["pendingCaptures"], out["previews"] = dict(pend), {k: list(v) for k, v in prev.items()}
    if not v1:
        for k in ("requests", "resumes", "sessionFinals", "windowSessions"):
            out[k] = json.loads(json.dumps(d[k]))
    return out


def update_state(fn):
    """fn(state) under the workstation lock (this command's own, or taken here), then the state written atomically (a
    temp file, then os.replace): no read-modify-write of another command can interleave and lose a record."""
    with workstation_lock(STATE_LOCK_WAIT_S):
        d = read_state()
        result = fn(d)
        path = state_dir() / STATE_FILE
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return result


def pending_captures() -> dict:
    """{worker: archiveId} of capture-now dispatches with no definite answer."""
    return read_state()["pendingCaptures"]


def set_pending(worker: str, archive: str) -> None:
    update_state(lambda d: d["pendingCaptures"].__setitem__(worker, archive))


def clear_pending(worker: str, archive: str) -> None:
    def drop(d):
        if d["pendingCaptures"].get(worker) == archive:
            del d["pendingCaptures"][worker]
    update_state(drop)


def preview_key(installation: str, worker: str, archive: str) -> str:
    return f"{installation}/{worker}/{archive}"


def record_preview(key: str, digest: str) -> None:
    def add(d):
        kept = [x for x in d["previews"].get(key, []) if x != digest]
        d["previews"][key] = (kept + [digest])[-PREVIEWS_KEPT:]
    update_state(add)


def preview_recorded(key: str, digest: str) -> bool:
    return digest in read_state()["previews"].get(key, [])


# ---- 2b records (state version 2): every one is written under the workstation lock, BEFORE what it describes
def request_key(kind: str, session: str, worker_or_n, n=None) -> str:
    """suspend/<session>/<worker>/<n> (a Suspend or a durable Stop of that worker) and delete/<session>/<n>."""
    return f"suspend/{session}/{worker_or_n}/{n}" if kind in ("suspend", "stop") else f"delete/{session}/{worker_or_n}"


def requests_of(session: str, kind: str | None = None) -> dict:
    """The persisted requests of one logical session (keys, records): suspends and stops share the suspend/ keys."""
    pre = {"suspend": ("suspend/",), "stop": ("suspend/",), "delete": ("delete/",), None: ("suspend/", "delete/")}[kind]
    return {k: v for k, v in read_state()["requests"].items()
            if k.startswith(tuple(f"{p}{session}/" for p in pre))}


def request_reserve(key: str, kind: str, op_id: str, holder: str) -> dict:
    """Reserve a request record (status reserved, never sent). An existing key is never replaced."""
    rec = {"kind": kind, "operationId": op_id, "body": {"operationId": op_id}, "holder": holder,
           "createdAt": time.time(), "sentCount": 0, "status": "reserved", "firstResponse": None, "settledAt": None,
           "until": None, "supersededByClose": False}

    def add(d):
        if key in d["requests"]:
            raise SystemExit(f"relay-e2e-window: request {key} is already recorded")
        d["requests"][key] = rec
        _prune(d)
    update_state(add)
    return rec


def request_update(key: str, **fields) -> dict:
    """Change fields of an existing record. The first settled response is immutable (firstResponse is set once)."""
    def upd(d):
        r = d["requests"][key]
        if r.get("firstResponse") is not None:
            fields.pop("firstResponse", None)
        r.update(fields)
        if fields.get("status") in ("refused", "settled", "lost") and r.get("settledAt") is None:
            r["settledAt"] = time.time()
        _prune(d)
        return dict(r)
    return update_state(upd)


def request_drop(key: str) -> None:
    """Drop a reservation that was never sent (the line could not be printed): nothing else."""
    def drop(d):
        r = d["requests"].get(key)
        if r is not None and r["status"] == "reserved" and r["sentCount"] == 0:
            del d["requests"][key]
    update_state(drop)


def _prune(d: dict) -> None:
    for kind in REQUEST_KINDS:
        done = sorted((k for k, v in d["requests"].items() if v["kind"] == kind and v["status"] in ("refused", "settled", "lost")),
                      key=lambda k: d["requests"][k]["createdAt"])
        for k in done[:-SETTLED_KEPT]:
            del d["requests"][k]


def resume_attempts(session: str) -> list[dict]:
    return read_state()["resumes"].get(session, {}).get("attempts", [])


def attempt_add(session: str, rec: dict) -> None:
    def add(d):
        a = d["resumes"].setdefault(session, {"attempts": []})["attempts"]
        if rec["n"] != len(a) + 1:
            raise SystemExit("relay-e2e-window: resume attempt numbers are sequential")
        a.append(rec)
    update_state(add)


def attempt_update(session: str, n: int, **fields) -> dict:
    def upd(d):
        a = d["resumes"][session]["attempts"][n - 1]
        if a.get("firstResponse") is not None:
            fields.pop("firstResponse", None)
        a.update(fields)
        return dict(a)
    return update_state(upd)


def attempt_drop(session: str, n: int) -> None:
    """Drop a never-sent reserved LAST attempt (its line could not be printed)."""
    def drop(d):
        a = d["resumes"].get(session, {}).get("attempts", [])
        if len(a) == n and a[-1]["status"] == "reserved":
            a.pop()
            if not a:
                del d["resumes"][session]
    update_state(drop)


def record_final(session: str, archive: str, source: str, digest: str) -> None:
    update_state(lambda d: d["sessionFinals"].__setitem__(
        session, {"archiveId": archive, "sourceWorkerId": source, "previewSha256": digest}))


def window_session_add(holder: str, session: str) -> None:
    def add(d):
        v = d["windowSessions"].setdefault(holder, [])
        if session not in v:
            v.append(session)
    update_state(add)


# ---------------------------------------------------------------- open / close
@locked()
def open_window(expect_release: str, minutes: int, add_delay_s: int = 120, cluster: str = DEFAULT_CLUSTER,
                add: bool = True) -> int:
    if not 10 <= minutes <= MAX_MINUTES or not 0 <= add_delay_s <= 600:
        log(f"--minutes must be 10..{MAX_MINUTES} and --add-delay-s 0..600")
        return 2
    why = calls_running()
    if why:
        log(f"refusing: {why}")
        return 7
    tag = workstation_tag()
    lease = Lease(*lease_tools())
    try:
        holder, _, _ = lease.current()
    except BaseException as e:  # noqa: BLE001
        log(f"refusing: cannot read the Lease ({type(e).__name__})")
        return 7
    why = foreign_holder(holder, tag)
    if why:  # never take over another workstation's holder, not even an expired one
        log(f"refusing: {why}")
        return 7
    try:  # a leftover durable session of an earlier window is not purged: its carrier and slot are still held
        left = owned_logical_sessions({INSTALLATIONS[cluster]: cluster})
    except (Exception, SystemExit) as e:  # noqa: BLE001 - cannot tell: do not open
        log(f"refusing: cannot read the durable sessions ({failure(e)})")
        return 2
    if left:
        log(f"refusing: {len(left)} durable session(s) of an earlier window are not purged "
            f"({', '.join(s['sessionId'] for s in left)}): run `close` (it deletes and purges them)")
        return 2
    try:
        facts = preflight(expect_release, cluster)
        c = admin_creds()
    except Refused as e:
        log(f"refused: {e}")
        return 2
    deadline = time.time() + minutes * 60
    # The holder binds the window to this installation (every 2a op, add and stop act only on it: holder_cluster)
    # and to this workstation (foreign_holder).
    me = f"window-{INSTALLATIONS[cluster][:8]}-{tag}{secrets.token_hex(2)}-{int(deadline + CLEANUP_S)}"
    set_holder(me)
    if not lease.take(me, deadline):
        log("refusing: the Lease is held (another window, a close or the reaper)")
        return 7
    result = {"window": me, "cluster": cluster,
              "deadline": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(deadline)), "preflight": facts}

    def owned():
        if not lease.mine(me):
            raise SystemExit("the Lease is no longer this window's (a close or the reaper took it); stopping")
    try:
        owned()
        grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")
        log(f"relay-e2e-admin is admin until the window closes ({counts(ADMIN_SUBJECT)})")
        owned()
        # The tester BEFORE the agent: dev-worker-4 signs in and watches the row go Starting -> Running.
        grant(TESTER_SUBJECT, TESTER_NAME, "operator")
        result["tester"] = {"role": role_of(TESTER_SUBJECT), "email": TESTER_EMAIL}
        if not add:
            emit(result)
            log(f"window open until {result['deadline']} with no agent (--no-agent): `slot`, `slots` and `add` work "
                "until then; run `close` when dev-worker-4 reports done")
            return 0
        log(f"tester is operator; adding {AGENT_NAME} in {add_delay_s} s (dev-worker-4 signs in meanwhile)")
        time.sleep(add_delay_s)
        owned()
        op_id = str(uuid.uuid5(NS, me + "/add"))
        rc, out = call(c["username"], c["password"], "add-agent", cluster, "--operation-id", op_id, "--wait-s", "420",
                       "--until", str(int(deadline - WRITE_MARGIN_S)))
        result["add"] = out
        if rc != 0:
            raise SystemExit(f"add-agent did not reach running (rc {rc})")
        emit(result)
        log(f"window open until {result['deadline']}; run `close` when dev-worker-4 reports done "
            "(the reaper revokes both accounts after the deadline regardless)")
        return 0
    except BaseException as e:  # noqa: BLE001 - any failure after the Lease (Ctrl-C, a broken pipe): close first
        c = None
        log(f"open failed ({failure(e)}); closing the window")
        rc = close_window(lease=lease, adopt=me)
        emit(result)
        return rc if rc in (3, 7) else 1
    finally:
        c = None


CLOSE_UNTIL_MARGIN_S = 15  # every close write carries --until = the close's absolute end less this (R2)


def owned_logical_sessions(names: dict) -> list[dict]:
    """R7, job-first: every logical session of a pinned installation that is not settled (not Deleted, or still holding
    a carrier, a final archive or a live worker) and wholly relay-e2e-admin's by its jobs AND workers. names maps
    installation -> cluster."""
    out = []
    for inst, cluster in names.items():
        rows, _ = session_candidates(inst)
        for r in rows:
            if r.get("unsettled") and owned_class(r, inst)[0]:
                out.append({"cluster": cluster, "installation": inst, "sessionId": r["sessionId"],
                            "state": r.get("state"), "slot": r.get("slot")})
    return out


def held_session_slots(names: dict) -> set:
    """(cluster, slot) of every unsettled session of any account: its slot's carrier is held, so a slot reset is left."""
    held = set()
    for inst, cluster in names.items():
        rows, _ = session_candidates(inst)
        held |= {(cluster, r.get("slot")) for r in rows if r.get("unsettled")}
    return held


def _snap_or_none(sid: str, inst: str) -> dict | None:
    try:
        return session_snapshot(sid, inst)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - a failed read confirms nothing
        log(f"database read failed ({failure(e)})")
        return None


def release_own_pins(names: dict, still, end: float, call_fn) -> dict:
    """R1, opt-in (`close --release-own-manual-pins`): release the MANUAL pins relay-e2e-admin made on archives whose
    worker (or whole session) is wholly the admin's. Each pin is re-read in one database snapshot immediately before
    its release, and released only if it is still unreleased, still the admin's and still on that worker and archive.
    A pin of any other kind, another account's, or on a mixed session is never released."""
    until = int(end - CLOSE_UNTIL_MARGIN_S)
    res: dict = {"released": [], "skipped": [], "failed": []}
    for inst, cluster in names.items():
        for p in own_manual_pins(inst):
            ident = {"pinId": _id(p.get("pinId")), "archiveId": _id(p.get("archiveId")), "cluster": cluster}
            if p.get("owned") is not True or p.get("installationId") != inst:
                res["skipped"].append(dict(ident, why="not wholly the admin's"))
                continue
            cur = next((x for x in own_manual_pins(inst) if x.get("pinId") == p.get("pinId")), None)
            if cur is None or cur.get("owned") is not True or (cur.get("archiveId"), cur.get("workerId")) != (
                    p.get("archiveId"), p.get("workerId")):
                res["skipped"].append(dict(ident, why="changed or released since listed"))
                continue
            if not still() or time.time() >= until:
                res["failed"].append(dict(ident, why="the close is ending"))
                continue
            rc, out = call_fn("unpin", cluster, str(p["workerId"]), str(p["archiveId"]), str(p["pinId"]),
                              "--until", str(until))
            (res["released"] if rc in (0, 4) else res["failed"]).append(dict(ident, rc=rc))
    return res


def delete_via(sid: str, cluster: str, snap: dict, holder: str, write, until: int) -> dict:
    """close's Delete of one session: an open record is resolved first and its SAME id re-sent (R5); the send is one
    persisted dispatch (send_request)."""
    key = rec = None
    open_ = [kv for kv in request_chain(sid, "delete") if kv[1]["status"] in OPEN_STATUSES]
    if open_:
        key, rec = open_[-1]
        rec = resolve_request(key, rec, snap)
        if rec["status"] == "lost":
            key = rec = None
    if rec is None:
        key, rec = new_request(sid, "delete", None, holder)
    if rec["status"] in ("reserved", "uncertain"):
        rec, _, _ = send_request(key, rec, sid, "delete",
                                 lambda op: ("session-action", cluster, sid, "--action", "delete", "--operation-id", op),
                                 write, until)
    return rec


def close_sessions(sessions: list[dict], still, end: float, call_fn, holder: str, sleep=time.sleep) -> dict:
    """The session step of close. ONE absolute deadline: `end` (every write carries --until = end less a margin, and
    the Lease is re-checked before each write). For each owned session, re-validated in one snapshot right before each
    destructive write: Delete (idempotent on its persisted id); a Resuming session is given RESUME_SETTLE_S to settle,
    then FENCED (revoke-agent on its current worker, which returns it to Suspended/resume_failed, where Delete is
    accepted: lifecycle.ts reconcile), and only then deleted. Nothing is forced. Then one shared poll, until the
    purge predicate (R3) holds for each or `end - CLOSE_RESERVE_S`. The result names every session NOT purged."""
    until = int(end - CLOSE_UNTIL_MARGIN_S)
    poll_end = end - CLOSE_RESERVE_S
    t = call_tools()

    def write(args):
        if not still() or time.time() >= until:
            return 7, {"sent": False, "error": "the close is ending: nothing sent"}
        return call_fn(*args, "--until", str(until))
    ent: dict[str, dict] = {}
    for s in sessions:
        ent[s["sessionId"]] = {"sessionId": s["sessionId"], "cluster": s["cluster"], "fenced": False, "skipped": None,
                               "purged": False, "state": None, "blockers": []}

    def sweep(first: bool) -> None:
        for s in sessions:
            e = ent[s["sessionId"]]
            if e["purged"] or e["skipped"]:
                continue
            snap = _snap_or_none(s["sessionId"], s["installation"])
            if snap is None:
                continue
            why = own_refusal(snap, s["installation"])
            if why:
                e["skipped"] = "not this tool's now: " + why
                continue
            st = snap["session"].get("state")
            e["state"] = _enum_or_unknown(st, t.LOGICAL_SESSION_STATES)
            e["blockers"] = blockers(snap)
            if not purge_why_not(snap):
                e["purged"] = True
                continue
            if st == "resuming":
                e.setdefault("resumingSince", time.time())
                if time.time() - e["resumingSince"] >= RESUME_SETTLE_S and not e["fenced"]:
                    wk = snap["session"].get("currentWorkerId")
                    if _uuid_s(wk) and any(w.get("id") == wk for w in snap.get("workers") or []):
                        rc, _ = write(("revoke-agent", s["cluster"], wk, "--operation-id",
                                       str(uuid.uuid5(NS, wk + "/revoke"))))
                        e["fenced"] = rc == 0
                continue
            if st in ("deleting", "deleted") or e.get("triedState") == st:
                continue  # one dispatch per state per close: a poll never re-sends an uncertain id every few seconds
            e["triedState"] = st
            rec = delete_via(s["sessionId"], s["cluster"], snap, holder, write, until)
            e["delete"] = rec["status"]
    sweep(True)
    while time.time() < poll_end and still():
        if all(e["purged"] or e["skipped"] for e in ent.values()):
            break
        sleep(SESSION_POLL_S)
        sweep(False)
    left = [e for e in ent.values() if not e["purged"]]
    return {"sessions": list(ent.values()), "notPurged": [e["sessionId"] for e in left],
            "fencedNotPurged": [e["sessionId"] for e in left if e["fenced"]]}


@locked(lambda: LOCK_WAIT_S)
def close_window(lease: "Lease | None" = None, adopt: str | None = None, release_pins: bool = False) -> int:
    """Every step runs even when an earlier one fails, and each grant or revoke first re-checks that this close
    still holds the Lease. Order: the tester, the agents (by ID), the admin last, Keycloak SSO, the Lease. It first
    waits (at most LOCK_WAIT_S) for any other command of this tool to finish, then (at most CALL_DRAIN_S) for any call
    container a killed command left, and stops the rest: none runs while it takes the Lease. If docker cannot list or
    stop them, close goes on (its revokes end their authority) and exits 1 at least. A holder of another workstation
    (or an untagged one), live or expired, is refused (rc 7) before anything, and again on the read before the take:
    nothing is taken, nothing revoked; the emergency `revoke` stays the path that needs no Lease."""
    tag = workstation_tag()
    lease = lease or Lease(*lease_tools())

    def read():
        try:
            holder, exp, _ = lease.current()
        except BaseException as e:  # noqa: BLE001
            log(f"cannot read the Lease ({type(e).__name__}); not closing (run `revoke` if a role must go NOW)")
            return None
        why = foreign_holder(holder, tag)
        if why:
            log(f"refusing, not closing: {why}")
            return None
        return holder, exp
    if read() is None:
        return 7
    drained = drain_calls()
    if not drained:
        log(f"a relay-e2e call container may still run (`docker ps --filter label={CALL_LABEL}`); close goes on: "
            "its revokes end that container's authority")
    got = read()
    if got is None:
        return 7
    holder, exp = got
    now = time.time()
    live = holder and now < exp
    if live and holder.startswith("window-") and (adopt is None or holder == adopt):
        end = min(now + CLEANUP_S, holder_end(holder))  # never past the window's hard end, however often run
    elif not live:
        end = now + CLEANUP_S
    else:
        log(f"the Lease is held by {holder!r} (another close, or the reaper for <= 3 min); not closing; retry")
        return 7
    if end - now < 60:
        log("the window's hard end has passed: the reaper revokes both accounts within 5 min of the Lease "
            "expiring; run `close` again after that to remove the agents")
        return 7
    me = f"close-{tag}{secrets.token_hex(2)}-{int(end)}"
    if not lease.take(me, end, adopt_window=True):
        log("could not take the Lease (a race); not closing; retry")
        return 7
    set_holder(me)
    rc = 0 if drained else 1
    report: dict = {"holder": me}

    def step(name, fn):
        nonlocal rc
        if not lease.mine(me):
            log(f"{name}: skipped, the Lease is no longer this close's (its successor owns the roles)")
            rc = 7 if rc != 3 else rc
            return None
        try:
            return fn()
        except BaseException as e:  # noqa: BLE001 - report it and go on to the next step
            log(f"{name} failed: {failure(e)}")
            rc = rc or 1
            return None

    # 1. the tester first: its browser sessions die with its role
    report["tester"] = step("tester revoke", lambda: revoke(TESTER_SUBJECT))
    if report["tester"] != REVOKED and rc != 7:
        rc = 3
    # 2. every agent relay-e2e-admin added that is not fully deleted, by ID. A durable session's workers are NOT here:
    #    revoking one only withdraws its grant (lifecycle.ts:645-665); the session step below ends them by Delete.
    all_agents = step("agent lookup", undone_agents)
    agents = [a for a in all_agents if not a.get("logicalSessionId")] if all_agents is not None else None
    report["agentsBefore"] = agents
    report["durableWorkersNotRevoked"] = len(all_agents) - len(agents) if all_agents is not None else None
    names = {v: k for k, v in INSTALLATIONS.items()}
    until_close = int(end - CLOSE_UNTIL_MARGIN_S)  # R2: one absolute deadline for every write of this close
    if agents and any(not a.get("removed") for a in agents):
        def revoke_live():
            nonlocal rc
            c = admin_creds()
            if role_of(ADMIN_SUBJECT) != "admin":
                grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")
            for a in agents:
                if a.get("removed"):
                    continue  # removal already queued: only wait for it below
                cluster = names.get(a.get("installationId"))
                if cluster is None:  # never: open adds only on a pinned cluster; refuse rather than guess
                    log(f"agent {a['workerId']} is on an unpinned installation; not touching it")
                    rc = rc or 1
                    continue
                if not lease.mine(me):
                    raise SystemExit("the Lease is no longer this close's")
                arc, out = call(c["username"], c["password"], "revoke-agent", cluster, a["workerId"],
                                "--operation-id", str(uuid.uuid5(NS, a["workerId"] + "/revoke")),
                                "--until", str(until_close))
                report.setdefault("revoked", []).append(out)
                if arc != 0:
                    rc = rc or 1
        step("agent revoke", revoke_live)
    if agents:
        def wait_deleted():
            deadline = min(time.time() + TEARDOWN_WAIT_S, end - CLOSE_RESERVE_S)  # never past the close's own end

            def legacy():
                return [a for a in undone_agents() if not a.get("logicalSessionId")]
            left = legacy()
            while left and time.time() < deadline and lease.mine(me):
                time.sleep(10)
                left = legacy()
            return left
        report["agentsAfter"] = step("teardown wait", wait_deleted)
    else:
        report["agentsAfter"] = agents
    if report["agentsAfter"] != []:
        rc = rc or 1
        log("agents not fully deleted yet: run `close` again (revoking the admin below still withdraws their "
            "authority; Relay finishes the teardown on its own)")
    # 2b. durable sessions (v0.25). The admin's role is needed for Delete and the fence: re-granted if it was lost.
    def admin_call(*args):
        c = admin_creds()
        try:
            return call(c["username"], c["password"], *args)
        finally:
            c = None

    def sessions_step():
        nonlocal rc
        owned_sessions = owned_logical_sessions(names)
        info: dict = {"owned": len(owned_sessions)}
        if release_pins:
            if not lease.mine(me):
                raise SystemExit("the Lease is no longer this close's")
            if role_of(ADMIN_SUBJECT) != "admin":
                grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")
            info["pins"] = release_own_pins(names, lambda: lease.mine(me), end, admin_call)
            if info["pins"]["failed"]:
                rc = rc or 1
        if owned_sessions:
            if role_of(ADMIN_SUBJECT) != "admin":
                grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")
            info.update(close_sessions(owned_sessions, lambda: lease.mine(me), end, admin_call, me))
            if info["notPurged"]:
                rc = rc or 1
                log(f"{len(info['notPurged'])} durable session(s) are NOT purged (sessionsNotPurged): run `close` again "
                    "(the delete already accepted continues on its own); blockers are listed")
        return info
    report["sessions"] = step("session step", sessions_step)
    # 3. slot access back to Relay only, search off, on every agent slot the admin edited whose edit is still the
    #    latest: a window that widened a slot must not leave it widened, and a slot someone else changed since is
    #    left alone (reported). After the agents, so no slot is occupied. The reaper cannot do this (slot access is
    #    definition state; only the API and then the tool change it): close after the reaper does.
    def reset_slots():
        nonlocal rc
        edited: dict[str, dict[str, bool]] = {}
        for r in admin_edited_slots():
            if r.get("installationId") in names:
                edited.setdefault(names[r["installationId"]], {})[r.get("slot")] = bool(r.get("stillTheAdmins"))
        if not edited:
            return []
        c = admin_creds()
        if role_of(ADMIN_SUBJECT) != "admin":
            grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")
        done = []
        held = held_session_slots(names)  # a slot whose session still holds its carrier is not reset
        for cluster in sorted(edited):
            if not lease.mine(me):
                raise SystemExit("the Lease is no longer this close's")
            src, state = call(c["username"], c["password"], "slot-state", cluster)
            if src != 0:
                rc = rc or 1
                done.append({"cluster": cluster, "error": state.get("error") or state.get("status")})
                continue
            if not state.get("perSlot"):
                continue
            for s in state.get("slots") or []:
                slot = str(s.get("slot"))
                if slot not in edited[cluster] or not widened(s):
                    continue
                if (cluster, slot) in held:
                    log(f"{cluster} {slot} is widened, but a durable session still holds it: left alone; reset it after "
                        "the session is purged")
                    done.append({"cluster": cluster, "slot": slot, "heldCarrier": True})
                    rc = rc or 1
                    continue
                if not edited[cluster][slot]:
                    log(f"{cluster} {slot} is widened, but someone else edited its access after the admin; left "
                        "alone: reset it by hand (open --no-agent, `slot ... relay-only`, close) if it is the window's")
                    done.append({"cluster": cluster, "slot": slot, "leftAlone": True})
                    rc = rc or 1  # a widened slot outlives the window: the exit code must say so
                    continue
                m = re.fullmatch(r"relay-[0-9a-f]{8}-s(\d\d)", slot)
                n = int(m.group(1)) if m else -1
                if n not in range(1, 5):  # never: the search operations name agent slots only
                    log(f"{cluster} {slot} is not an agent slot; not touching it")
                    rc = rc or 1
                    continue
                if not lease.mine(me):
                    raise SystemExit("the Lease is no longer this close's")
                arc, out = call(c["username"], c["password"], "slot-access", cluster, str(n), "relay-only",
                                "--operation-id", str(uuid.uuid4()), "--until", str(until_close))
                done.append(out)
                if arc != 0:
                    rc = rc or 1
        return done
    report["slotsReset"] = step("slot reset", reset_slots)
    if any(r.get("op") == "slot-access" for r in report["slotsReset"] or []):
        log("slot access set back to Relay only: the proxy narrows once the tool applies it "
            "(relay-connector cluster verify --apply on that cluster); run it now")
    # Read only, and never released here: the manual pins relay-e2e-admin still holds (`pin`), for a human to release
    # (`unpin`, in a window) or keep. A pin outlives the window by design; it is listed so it is not forgotten.
    try:
        report["manualPinsHeld"] = admin_manual_pins()
        if report["manualPinsHeld"]:
            log(f"{len(report['manualPinsHeld'])} manual pin(s) relay-e2e-admin made are still held (manualPinsHeld): "
                "release each with `unpin WORKER ARCHIVE PIN` in a window, or keep it on purpose")
    except BaseException as e:  # noqa: BLE001 - a listing must not stop the revokes
        report["manualPinsHeld"] = None
        log(f"manual pin listing failed: {type(e).__name__}")
    # 4. the admin last: nothing it approved may outlive the window
    report["admin"] = step("admin revoke", lambda: revoke(ADMIN_SUBJECT))
    if report["admin"] != REVOKED and rc != 7:
        rc = 3
    for uid in (ADMIN_UID, TESTER_UID):
        step("Keycloak logout", lambda uid=uid: end_sso(uid))
    lease.release(me)
    emit(report)
    if rc == 3:
        log("REVOKE NOT CONFIRMED: run `relay-e2e-window.py revoke` NOW")
    return rc


def window_end() -> float | None:
    """The open window's deadline (epoch seconds: the Lease expiry, never past the holder's hard end less the
    cleanup), or None (logged) when no open window holds the Lease."""
    tag = workstation_tag()
    holder, exp, _ = Lease(*lease_tools()).current()
    now = time.time()
    why = foreign_holder(holder, tag)
    if why:
        log(f"refusing: {why}")
        return None
    if not (holder.startswith("window-") and now < exp and now < holder_end(holder) - CLEANUP_S):
        log(f"refusing: no open window holds the Lease (holder {holder or None!r})")
        return None
    set_holder(holder)
    return min(exp, holder_end(holder) - CLEANUP_S)


def in_window_call(*op: str, write: bool = False) -> int:
    """One allowlisted relay-e2e-call.py call while a window is open: the Lease's holder is an open window before
    its deadline. It takes nothing; the window's own roles authorize the call, and its close removes every agent
    the admin added (by ID, from the database), these included. A write (slot-access) carries --until: the window's
    deadline less WRITE_MARGIN_S (R2: every write is bounded)."""
    end = window_end()
    if end is None:
        return 7
    if write:
        until = int(end - WRITE_MARGIN_S)
        if time.time() >= until:
            log(f"refusing, nothing sent: less than {WRITE_MARGIN_S} s left in the window")
            return 7
        op = (*op, "--until", str(until))
    c = admin_creds()
    try:
        rc, out = call(c["username"], c["password"], *op)
    finally:
        c = None
    emit(out)
    return rc


# ---------------------------------------------------------------- download-archive (D0 stage 2 export)
def archive_rows(archive_id: str) -> list[dict]:
    """The hub's own rows for one archive id (read-only; the key is (tenant_id, id), so exactly one is expected): its
    worker and installation, state, the sealed file's size, and the size and sha256 of the uncompressed tar that
    sealing verified (the API states neither digest). And whether relay-e2e-admin added its agent: only a window's
    test agent's archive may leave the hub this way. adminUsers counts the users rows of the pinned subject: anything
    but exactly 1 is refused (archive_refusal), and no scalar subquery can fail on a second row."""
    out = psql(
        "SELECT coalesce((SELECT json_agg(json_build_object('workerId', a.worker_id, 'installationId', "
        "a.installation_id, 'state', a.state, 'reason', a.reason, 'storedBytes', a.stored_bytes, "
        "'streamBytes', a.stream_bytes, "
        "'streamSha256', a.stream_sha256, 'addedByAdmin', EXISTS (SELECT 1 FROM cluster_start_jobs j "
        "WHERE j.tenant_id = a.tenant_id AND j.worker_id = a.worker_id "
        "AND j.actor_id IN (SELECT id FROM users WHERE subject=:'subject')), "
        "'adminUsers', (SELECT count(*) FROM users WHERE subject=:'subject'))) "
        "FROM agent_archives a WHERE a.id = :'archive')::text, '[]')", archive=archive_id, subject=ADMIN_SUBJECT)
    return _rows(out)


def _bytes(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def archive_refusal(row: dict | None, cluster: str) -> str | None:
    if row is None:
        return "no such archive"
    if row.get("installationId") != INSTALLATIONS[cluster]:
        return f"the archive is not {cluster}'s"
    if row.get("adminUsers") != 1:
        return f"the pinned admin subject matches {row.get('adminUsers')!r} users rows, not exactly 1"
    if row.get("addedByAdmin") is not True:
        return "the archive's agent was not added by relay-e2e-admin (only a window's test agent is exported)"
    if row.get("state") != "ready":
        return f"the archive is {row.get('state')!r}, not ready"
    if not isinstance(row.get("workerId"), str) or not UUID_RE.match(row["workerId"]):
        return "the archive row has no worker id"
    if not (_bytes(row.get("storedBytes")) and _bytes(row.get("streamBytes"))):
        return "the archive row lacks its sizes"
    if not isinstance(row.get("streamSha256"), str) or not SHA256_RE.match(row["streamSha256"]):
        return "the archive row has no tar sha256 to verify against"
    return None


def out_refusal(out: str) -> str | None:
    """--out must name a new file in an existing directory: never an existing name (file, directory or link)."""
    if not out or out.endswith(("/", "\\")):
        return "--out must name a file"
    dest = os.path.abspath(out)
    if os.path.lexists(dest):
        return "--out exists; refusing to replace it (choose a new name)"
    if not os.path.isdir(os.path.dirname(dest)):
        return "--out's directory does not exist"
    return None


def sha256_file(path: str) -> tuple[int, str]:
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            n += len(chunk)
            h.update(chunk)
    return n, h.hexdigest()


def verify_part(part: str, archive_id: str, row: dict, res: dict) -> str:
    """The container's report against the hub's row, then the file on this disk against the report."""
    if res.get("archiveId") != archive_id or res.get("workerId") != row["workerId"]:
        return "mismatch"
    if res.get("bytes") != row["storedBytes"] or res.get("tarBytes") != row["streamBytes"]:
        return "size-mismatch"
    if not isinstance(res.get("sha256"), str) or not SHA256_RE.match(res["sha256"]):
        return "mismatch"
    try:
        st = os.lstat(part)
        if not stat.S_ISREG(st.st_mode):
            return "not-a-file"
        size, digest = sha256_file(part)
    except FileNotFoundError:
        return "missing"
    except OSError as e:  # e.g. PermissionError: a file the container wrote under another uid
        log(f"cannot read the downloaded file ({type(e).__name__}); nothing published")
        return "unreadable"
    if size != row["storedBytes"]:
        return "size-mismatch"
    if digest != res["sha256"]:
        return "digest-mismatch"
    return "verified"


def secure(part: str) -> bool:
    """0600 on the private part file BEFORE it is published, verified where mode bits are the access control (POSIX;
    on Windows os.chmod only clears the read-only flag)."""
    try:
        os.chmod(part, 0o600)
        return os.name == "nt" or stat.S_IMODE(os.lstat(part).st_mode) == 0o600
    except OSError as e:
        log(f"cannot set mode 0600 on the downloaded file ({type(e).__name__}); nothing published")
        return False


def place(part: str, dest: str) -> None:
    """Publishes part as dest with a primitive that cannot replace a file: os.link on POSIX (EEXIST if dest exists),
    os.rename on Windows (it never replaces). There is no fallback: any other failure raises and publishes nothing.
    This is the last step that can fail; the part's own name is removed afterwards by _cleanup."""
    if os.name == "nt":
        os.rename(part, dest)
    else:
        os.link(part, dest)


def docker_refusal() -> str | None:
    """download-archive's container writes into a host directory as the caller (--user uid:gid). Under rootless Docker
    or Podman that uid maps to a subordinate uid, which can neither write the 0700 directory nor hand the caller a
    readable file: refused. A `docker info` that cannot say (Podman's has no SecurityOptions) is refused too."""
    unknown = ("`docker info` did not report its security options: cannot confirm rootful Docker (rootless Docker "
               "and Podman are not supported)")
    try:
        p = subprocess.run(["docker", "info", "--format", "{{json .SecurityOptions}}"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return unknown
    if p.returncode != 0:
        return unknown
    try:
        opts = json.loads(p.stdout.decode("utf-8", "replace").strip() or "null")
    except ValueError:
        return unknown
    if opts is None:
        opts = []
    if not isinstance(opts, list):
        return unknown
    if any("rootless" in str(o) for o in opts):
        return "Docker runs rootless: the container's uid would not be yours. Use rootful Docker"
    return None


def _cleanup(tmp: str, part: str) -> None:
    try:
        os.unlink(part)
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"could not delete the partial file in {tmp} ({type(e).__name__}): delete it by hand")
    try:
        os.rmdir(tmp)
    except OSError as e:
        log(f"could not remove the temp directory {tmp} ({type(e).__name__}): remove it by hand")


def download_archive(cluster: str, archive_id: str, out: str) -> int:
    """One archive to FILE. The container streams it into a fresh directory beside FILE (its only writable mount).
    FILE appears only after the transfer verified and the file is mode 0600, by a link (POSIX) or rename (Windows)
    that never replaces a file; that publication is the last step that can fail. Any failure leaves no FILE and
    deletes the partial one. Prints the archive id, byte count, sha256 and outcome only, once, on every path (an
    exception included: outcome interrupted or failed, then it propagates)."""
    result = {"archiveId": archive_id, "bytes": None, "sha256": None, "outcome": "refused"}
    try:
        return _download_archive(cluster, archive_id, out, result)
    except BaseException as e:
        result.update(sha256=None, outcome="interrupted" if isinstance(e, KeyboardInterrupt) else "failed")
        raise
    finally:
        emit(result)


def _download_archive(cluster: str, archive_id: str, out: str, result: dict) -> int:
    """download_archive's steps; they fill `result` and never print it."""
    end = window_end()
    if end is None:
        result["outcome"] = "no-window"
        return 7
    # The absolute cutoff, fixed now from the window's deadline: everything below comes out of the transfer's time.
    until = int(min(end - DOWNLOAD_MARGIN_S, time.time() + DOWNLOAD_S))

    def short() -> str | None:
        left = until - time.time()
        return None if left >= DOWNLOAD_MIN_S else \
            f"{max(0, int(left))} s of transfer time left before the window's deadline less {DOWNLOAD_MARGIN_S} s " \
            f"(at least {DOWNLOAD_MIN_S} s needed)"

    def refuse(why: str) -> int:
        log(f"refusing, nothing downloaded: {why}")
        return 2
    dest = os.path.abspath(out)
    why = short()
    row = None
    if why is None:
        rows = archive_rows(archive_id)
        row = rows[0] if len(rows) == 1 else None
        why = ("more than one archive row has this id" if len(rows) > 1 else archive_refusal(row, cluster)) \
            or out_refusal(out) or docker_refusal()
    if why is None and shutil.disk_usage(os.path.dirname(dest)).free < row["storedBytes"] + FREE_MARGIN:
        why = "not enough free space beside --out"
    if why is not None:
        return refuse(why)
    c = admin_creds()
    why = short()  # the lookups above took time: re-check before the container starts
    if why is not None:
        c = None
        return refuse(why)
    tmp = tempfile.mkdtemp(prefix=".relay-archive-", dir=os.path.dirname(dest))  # 0700 on POSIX
    part = os.path.join(tmp, ARCHIVE_PART)
    rc = 1
    try:
        try:
            # The container stops the transfer at `until` and refuses to start it with < 60 s left after sign-in and
            # the listing; this host removes it LOGOUT_GRACE_S after `until`, still inside the margin.
            crc, res = call(c["username"], c["password"], "download-archive", cluster, archive_id,
                            "--tar-sha256", row["streamSha256"], "--until", str(until),
                            timeout=max(1.0, until + LOGOUT_GRACE_S - time.time()), mount=tmp)
        finally:
            c = None
        outcome = res.get("outcome")
        if outcome is None and str(res.get("error", "")).startswith("timed out"):
            outcome = "timeout"  # call() removed the container at the host-side cutoff
        outcome = outcome if isinstance(outcome, str) and re.fullmatch(r"[a-z-]{1,32}", outcome) else "failed"
        got = res.get("bytes")
        result["bytes"] = got if isinstance(got, int) and not isinstance(got, bool) else None
        if outcome == "verified" and crc not in (0, 4):
            outcome = "failed"  # a report that says verified, from a run that did not end as one
        if outcome == "verified":
            outcome = verify_part(part, archive_id, row, res)
        if outcome == "verified" and not secure(part):
            outcome = "chmod-failed"
        if outcome == "verified":
            try:
                place(part, dest)  # the last step that can fail
            except FileExistsError:
                outcome = "exists"
            except OSError as e:  # no atomic no-replace publication here: fail closed, nothing published
                log(f"cannot publish FILE without risking a replace ({type(e).__name__}); nothing published")
                outcome = "publish-failed"
            else:
                result["sha256"] = res["sha256"]
                rc = crc
        result["outcome"] = outcome
    finally:  # on Ctrl-C too: call() has removed the container, so nothing writes into tmp any more
        _cleanup(tmp, part)
    if rc in (0, 4):
        log("archive written (mode 0600). It is a whole agent workspace: hand it over on the LAN only, and delete it "
            "after the restore")
        if rc == 4:
            log("the hub session's logout was not confirmed; `close` deletes it")
    return rc


# ---------------------------------------------------------------- acceptance 2a (Relay v0.24.0): bound, owned ops
class Window(NamedTuple):
    holder: str
    cluster: str
    installation: str
    deadline: float


def holder_cluster(holder: str) -> str | None:
    """The cluster a window's holder names (`open` writes window-<installation8>-<ws8><hex4>-<hard end>), or None:
    another kind of holder, an older tool's window-<hex>-<end>, or a prefix that is not exactly one pinned
    installation's."""
    m = HOLDER_RE.match(holder or "")
    if not m:
        return None
    names = [k for k, v in INSTALLATIONS.items() if v.startswith(m.group(1))]
    return names[0] if len(names) == 1 else None


def bound_window() -> Window | None:
    """The open window holding the Lease (as window_end judges it) and the installation it is bound to, from ONE read
    of the Lease; None (logged) otherwise, and for another workstation's holder (foreign_holder)."""
    tag = workstation_tag()
    holder, exp, _ = Lease(*lease_tools()).current()
    now = time.time()
    why = foreign_holder(holder, tag)
    if why:
        log(f"refusing, nothing sent: {why}")
        return None
    if not (holder.startswith("window-") and now < exp and now < holder_end(holder) - CLEANUP_S):
        log(f"refusing: no open window holds the Lease (holder {holder or None!r})")
        return None
    cluster = holder_cluster(holder)
    if cluster is None:
        log("refusing: the open window is bound to no pinned installation (an older relay-e2e-window.py opened it?): "
            "close it and open a new one")
        return None
    set_holder(holder)
    return Window(holder, cluster, INSTALLATIONS[cluster], min(exp, holder_end(holder) - CLEANUP_S))


def still_bound(win: Window) -> bool:
    """Checked immediately before every write: the Lease is still this window's holder, unexpired, before the
    window's deadline. A takeover (another window, a close, the reaper) or an expiry ends the window's writes."""
    try:
        holder, exp, _ = Lease(*lease_tools()).current()
    except BaseException:  # noqa: BLE001 - cannot tell: not this window's
        return False
    now = time.time()
    return holder == win.holder and now < exp and now < win.deadline


def bound_call(win: Window, *op: str, write: bool = False) -> tuple[int, dict]:
    """One relay-e2e-call.py op on the window's installation. A write is started only when still_bound holds right
    before the container starts (after OpenBao), and carries --until = the window's deadline (never past the Lease's
    expiry) less WRITE_MARGIN_S: the container sends nothing at or after it, the check immediately before its HTTP
    write. A takeover cannot come between (the caller holds the workstation lock, and only this tool takes the Lease
    from a window); an expiry is what --until covers."""
    c = admin_creds()
    try:
        if write:
            until = int(win.deadline - WRITE_MARGIN_S)
            if not still_bound(win):
                log("refusing, nothing sent: the Lease is no longer this window's (taken over, or expired)")
                return 7, {"op": op[0], "sent": False, "error": "the Lease is no longer this window's: nothing sent"}
            if time.time() >= until:
                log(f"refusing, nothing sent: less than {WRITE_MARGIN_S} s left in the window")
                return 7, {"op": op[0], "sent": False, "error": "the window is ending: nothing sent"}
            op = (*op, "--until", str(until))
        return call(c["username"], c["password"], *op)
    finally:
        c = None


def refuse_op(why: str) -> int:
    log(f"refusing, nothing sent: {why}")
    return 2


def say(obj) -> None:
    """One compact JSON line on stdout, flushed at once (capture-now's id, before anything is sent). Raises when it
    cannot be printed (a closed pipe): the caller then sends nothing."""
    print(json.dumps(obj), flush=True)


def _rows(out: str) -> list[dict]:
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        raise SystemExit("relay-e2e-window: the database answer is not JSON") from None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def worker_rows(worker: str, timeout: float = PSQL_TIMEOUT_S) -> list[dict]:
    """The hub's rows for one worker id (read-only; the key is (tenant_id, id), so exactly one is expected): its
    installation; whether relay-e2e-admin created it, i.e. a start job of it on its installation whose creator AND
    grant approver (cluster_start_jobs.actor_id, approved_by: v0.24.0 migrations/096_cluster_environments.sql:142,
    both the adding admin, start-jobs.ts:411) are the pinned admin's users row; whether any other start job names it;
    whether it is not yet fully deleted (UNDONE). adminUsers as in archive_rows."""
    return _rows(psql(
        "WITH a AS (SELECT id FROM users WHERE subject=:'subject') "
        "SELECT coalesce((SELECT json_agg(json_build_object('workerId', w.id, 'installationId', w.installation_id, "
        "'removed', w.removed_at IS NOT NULL, 'logicalSessionId', w.logical_session_id, "
        "'createdByAdmin', EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = w.tenant_id "
        "AND j.worker_id = w.id AND j.installation_id = w.installation_id AND j.actor_id IN (SELECT id FROM a) "
        "AND j.approved_by IN (SELECT id FROM a)), "
        # NULL-safe: a start job with no actor, approver or installation counts as another's (NOT IN and <> would
        # yield NULL there, and EXISTS would skip that job)
        "'otherStartJobs', EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = w.tenant_id "
        "AND j.worker_id = w.id AND (NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.actor_id) "
        "OR NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.approved_by) "
        "OR j.installation_id IS DISTINCT FROM w.installation_id)), "
        "'undone', (" + UNDONE + "), 'adminUsers', (SELECT count(*) FROM a))) "
        "FROM workers w WHERE w.id = :'worker')::text, '[]')", _timeout=timeout, worker=worker, subject=ADMIN_SUBJECT))


def pin_rows(pin: str) -> list[dict]:
    """The hub's rows for one pin id (read-only): its archive, kind, whether relay-e2e-admin made it
    (agent_archive_pins.created_by, the actor's users id as text: v0.24.0 migrations/118_agent_archive_pins.sql:14,
    agent-archives/admin.ts:173), whether it is released, and its archive's worker and installation."""
    return _rows(psql(
        "WITH a AS (SELECT id::text AS id FROM users WHERE subject=:'subject') "
        "SELECT coalesce((SELECT json_agg(json_build_object('pinId', p.id, 'archiveId', p.archive_id, 'kind', p.kind, "
        "'createdByAdmin', p.created_by IN (SELECT id FROM a), 'released', p.released_at IS NOT NULL, "
        "'workerId', r.worker_id, 'installationId', r.installation_id, 'adminUsers', (SELECT count(*) FROM a))) "
        "FROM agent_archive_pins p JOIN agent_archives r ON r.tenant_id = p.tenant_id AND r.id = p.archive_id "
        "WHERE p.id = :'pin')::text, '[]')", pin=pin, subject=ADMIN_SUBJECT))


def archive_manual_pins(archive: str) -> list[dict]:
    """The archive's manual pins still held (at most one: agent_archive_pins_single), and whether relay-e2e-admin made
    each. The hub answers a pin request with an existing manual pin, whoever made it (admin.ts:167)."""
    return _rows(psql(
        "WITH a AS (SELECT id::text AS id FROM users WHERE subject=:'subject') "
        "SELECT coalesce((SELECT json_agg(json_build_object('pinId', p.id, 'createdByAdmin', "
        "p.created_by IN (SELECT id FROM a)) ORDER BY p.created_at, p.id) FROM agent_archive_pins p "
        "WHERE p.archive_id = :'archive' AND p.kind = 'manual' AND p.released_at IS NULL)::text, '[]')",
        archive=archive, subject=ADMIN_SUBJECT))


def admin_manual_pins() -> list[dict]:
    """Every manual pin relay-e2e-admin made that is still held (close lists them; it never releases one)."""
    return _rows(psql(
        "WITH a AS (SELECT id::text AS id FROM users WHERE subject=:'subject') "
        "SELECT coalesce((SELECT json_agg(json_build_object('pinId', p.id, 'archiveId', p.archive_id, "
        "'workerId', r.worker_id, 'installationId', r.installation_id) ORDER BY p.created_at, p.id) "
        "FROM agent_archive_pins p JOIN agent_archives r ON r.tenant_id = p.tenant_id AND r.id = p.archive_id "
        "WHERE p.kind = 'manual' AND p.released_at IS NULL AND p.created_by IN (SELECT id FROM a))::text, '[]')",
        subject=ADMIN_SUBJECT))


def owned_row(worker: str, win: Window) -> tuple[str | None, dict | None]:
    """(why not, the row): a worker is this tool's only when the hub database shows relay-e2e-admin added it on the
    window's installation and nobody else's start job names it. Any window's (B2 restores across two), never the
    owner's agents on the same cluster."""
    rows = worker_rows(worker)
    if len(rows) != 1:
        return ("no such worker" if not rows else "more than one worker row has this id"), None
    r = rows[0]
    if r.get("installationId") != win.installation:
        return f"the worker is not on {win.cluster}, the installation this window is bound to", r
    if r.get("adminUsers") != 1:
        return f"the pinned admin subject matches {r.get('adminUsers')!r} users rows, not exactly 1", r
    if r.get("createdByAdmin") is not True:
        return "relay-e2e-admin did not add this worker (the owner's, or another account's): not this tool's", r
    if r.get("otherStartJobs") is not False:
        return "another account's start job names this worker", r
    return None, r


def archive_row(archive: str, worker: str, win: Window) -> tuple[str | None, dict | None]:
    """(why not, the row): the archive must be that worker's, on the window's installation (the hub database)."""
    rows = archive_rows(archive)
    if len(rows) != 1:
        return ("no such archive" if not rows else "more than one archive row has this id"), None
    r = rows[0]
    if r.get("workerId") != worker:
        return "the archive is not that worker's", r
    if r.get("installationId") != win.installation:
        return f"the archive is not {win.cluster}'s", r
    return None, r


def pin_refusal(pin: str, worker: str, archive: str, win: Window) -> tuple[str | None, dict | None]:
    """(why not, the row): a pin this tool may release is a MANUAL pin relay-e2e-admin made, on exactly that
    (installation, worker, archive). A final, restore or session pin is system-owned and never released here."""
    rows = pin_rows(pin)
    if len(rows) != 1:
        return ("no such pin" if not rows else "more than one pin row has this id"), None
    r = rows[0]
    if r.get("adminUsers") != 1:
        return f"the pinned admin subject matches {r.get('adminUsers')!r} users rows, not exactly 1", r
    if r.get("kind") != "manual":
        return f"a {r.get('kind')!r} pin is system-owned: this tool never releases one", r
    if r.get("createdByAdmin") is not True:
        return "another account made this pin: not this tool's to release", r
    if (r.get("archiveId"), r.get("workerId"), r.get("installationId")) != (archive, worker, win.installation):
        return "the pin is not on that (installation, worker, archive)", r
    return None, r


ARCHIVE_STATES = ("admitting", "uploading", "sealing", "ready", "failed", "interrupted", "refused", "deleted")
ARCHIVE_REASONS = ("periodic", "warn", "final", "on-demand")  # migrations/121_capture_controls.sql:17


def archive_row_view(r: dict) -> dict:
    """The database row's state, reason, sizes and tar digest, each checked for its shape."""
    t = call_tools()
    return {"state": t._enum(r.get("state"), ARCHIVE_STATES), "reason": t._enum(r.get("reason"), ARCHIVE_REASONS),
            "storedBytes": t._nat(r.get("storedBytes")), "streamBytes": t._nat(r.get("streamBytes")),
            "streamSha256": t._match(r.get("streamSha256"), SHA256_RE)}


def _status(out: dict) -> int | None:
    st = out.get("status")
    return st if isinstance(st, int) and not isinstance(st, bool) else None


def _hub_code(out: dict) -> str | None:
    err = out.get("error")
    return err.get("code") if isinstance(err, dict) else None


def definite(rc: int, out: dict) -> bool:
    """A write's outcome is known (pin, unpin, remove): nothing was sent; a 2xx the container accepted (rc 0: rc 4,
    the sign-out unconfirmed, is not); or a coded 4xx refusal (not 408 or 429, not "unknown"). Anything else (a
    timeout, no answer, a 5xx, an uncoded refusal) is ambiguous: query before anything is sent again."""
    if out.get("sent") is False:
        return True
    st = _status(out)
    if out.get("sent") is not True or st is None:
        return False
    if 200 <= st < 300:
        return rc == 0
    return 400 <= st < 500 and st not in (408, 429) and _hub_code(out) not in (None, "unknown")


def capture_answers(rc: int, out: dict, archive_id: str) -> bool:
    """The container's answer for archive_id is the hub's, validated: rc 0 (rc 4, the sign-out unconfirmed, is not),
    a 2xx, and a capture view that relay-e2e-call.py capture_answer (the one check the POST and the GET share) accepts
    for exactly that id: a known outcome."""
    st = _status(out)
    return rc == 0 and st is not None and 200 <= st < 300 \
        and call_tools().capture_answer(out.get("capture"), archive_id)[1] is None


def capture_settled(rc: int, out: dict, archive_id: str, resend: bool) -> bool:
    """Whether capture-now's pending id may be cleared: ONLY a validated 2xx carrying this archiveId (capture_answers),
    or a refusal that proves the capture does not exist (CAPTURE_ID_ABSENT; for a fresh id also CAPTURE_NOT_CREATED).
    Nothing sent settles a fresh id (it was never sent) but not a re-sent one. rc 4, 408, an uncoded 429, 5xx, a
    malformed or mismatched 2xx, a missing or unknown outcome and no answer stay pending."""
    if out.get("sent") is False:
        return not resend
    st = _status(out)
    if out.get("sent") is not True or st is None:
        return False
    if 200 <= st < 300:
        return capture_answers(rc, out, archive_id)
    if not 400 <= st < 500 or st == 408:
        return False
    code = _hub_code(out)
    if st == 429 and code != "rate_limited":
        return False
    return code in (CAPTURE_ID_ABSENT if resend else CAPTURE_NOT_CREATED)


@locked()
def add_in_window(cluster: str, slot: int, restore_from: str | None, preview: str | None,
                  capture_interval: int | None) -> int:
    """Add agent on the window's installation. --restore-from: a worker relay-e2e-admin added (the database). --preview:
    FILE must be byte for byte a file restore-preview --out wrote on this workstation for that (installation, worker,
    archive) (its sha256 recorded in the private state), and still re-validate, unblocked; the container then
    fetches a FRESH preview and sends nothing unless it equals FILE field for field. Operation ids derive from the
    window: a plain add and a legacy continue keep theirs; a preview restore's names the archive, sha256 and mode."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    extra, args, doc = "", [], None
    if restore_from is not None:
        why, _ = owned_row(restore_from, win)
        if why:
            return refuse_op(f"--restore-from: {why}")
        extra = f"/restore/{restore_from}"
        args += ["--restore-from", restore_from]
    if preview is not None:
        t = call_tools()
        doc, digest, why = load_preview(preview)
        if why is None and not (isinstance(doc, dict) and t._uuid(doc.get("archiveId"))):
            why = "FILE is not a restore-preview output"
        if why is None and not preview_recorded(preview_key(win.installation, restore_from, doc["archiveId"]), digest):
            why = ("FILE is not a file `restore-preview --out` wrote on this workstation for that worker and archive "
                   "(edited, or another's): run restore-preview again")
        why = why or t.preview_file_refusal(doc, win.installation, restore_from)
        if why:
            return refuse_op(why)
        why, _ = archive_row(doc["archiveId"], restore_from, win)
        if why:
            return refuse_op(f"FILE's archive: {why}")
        sha = doc["selection"]["sha256"]
        extra += f"/archive/{doc['archiveId']}/sha256/{sha}/mode/{doc['mode']}"
        args += ["--restore-archive", doc["archiveId"], "--restore-sha256", sha, "--restore-omissions",
                 doc["acceptedOmissions"], "--restore-mode", doc["mode"], "--preview-digest", t.view_digest(doc)]
    if capture_interval is not None:
        args += ["--capture-interval-s", str(capture_interval)]
    # Derived from the window and the slot: a retry replays the same Add agent instead of adding a second agent. A
    # changed --capture-interval-s keeps the id, so the hub refuses it (409 operation_conflict) rather than adding.
    op_id = str(uuid.uuid5(NS, f"{win.holder}/add/{cluster}/{slot}{extra}"))
    rc, out = bound_call(win, "add-agent", cluster, "--operation-id", op_id, "--slot", str(slot), "--wait-s", "420",
                         *args, write=True)
    fresh = out.get("preview")
    if doc is not None and isinstance(fresh, dict) and fresh != doc:
        out["differs"] = sorted(k for k in doc if doc.get(k) != fresh.get(k))
    if rc == 0 and isinstance(out.get("job"), dict):
        sid = link_durable(win, out["job"].get("workerId"))
        if sid:
            out["sessionId"] = sid
    emit(out)
    return rc


def load_preview(path: str) -> tuple[object, str | None, str | None]:
    """(FILE's JSON, the sha256 of its bytes, why not usable)."""
    try:
        with open(path, "rb") as f:
            raw = f.read(PREVIEW_MAX_BYTES + 1)
    except OSError as e:
        return None, None, f"cannot read FILE ({type(e).__name__})"
    if len(raw) > PREVIEW_MAX_BYTES:
        return None, None, "FILE is larger than any restore-preview output"
    try:
        return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest(), None
    except ValueError:
        return None, None, "FILE is not JSON"


@locked()
def stop_in_window(cluster: str, worker: str, wait_s: int) -> int:
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, _ = owned_row(worker, win)
    if why:
        return refuse_op(why)
    try:
        sid = session_link(worker, win.installation)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - cannot tell durable from legacy: nothing is sent
        return refuse_op(f"cannot tell whether the worker belongs to a durable session ({failure(e)})")
    if sid is not None:  # a durable worker's Stop is a session Suspend (lifecycle.ts:610-623): its own records
        why, snap = own_session(sid, win)
        if why:
            return refuse_op(why)
        return run_request(win, sid, "stop", worker, wait_s, snap)
    # Derived from the window and the agent: a retry replays the same Stop (the hub records it by operation id).
    op_id = str(uuid.uuid5(NS, f"{win.holder}/stop/{cluster}/{worker}"))
    rc, out = bound_call(win, "stop-agent", cluster, worker, "--operation-id", op_id, "--wait-s", str(wait_s),
                         write=True)
    emit(out)
    return rc


def query_capture(win: Window, worker: str, archive_id: str) -> tuple[str, dict]:
    """A pending capture id, queried with the hub's single-capture GET (read only; agent-archives/admin.ts:578-591):
    "exists"     a validated answer for exactly that id (capture_answers)
    "absent"     404: the hub has no on-demand capture of that id for this worker (admin.ts:586-587)
    "refused"    another coded refusal of the read itself (4xx, not 408 or 429)
    "ambiguous"  anything else (a timeout, 408, 429, 5xx, a malformed answer, a missing or unknown outcome)"""
    rc, out = bound_call(win, "captures", win.cluster, worker, "--archive", archive_id)
    st = _status(out)
    if capture_answers(rc, out, archive_id):
        return "exists", out
    if st == 404:
        return "absent", out
    if st is not None and 400 <= st < 500 and st not in (408, 429):
        return "refused", out
    return "ambiguous", out


@locked()
def capture_now_in_window(worker: str) -> int:
    """ONE on-demand capture, under the workstation lock (so the pending check and the reservation are one step). A
    fresh archiveId is made here, recorded, and printed BEFORE anything is sent; if it cannot be printed nothing is
    sent. When an earlier capture-now of this worker is still pending (no definite answer), that id is QUERIED first
    (query_capture): a validated answer settles it and nothing is sent; only when the query proves it absent, or is
    itself ambiguous, is THAT id re-sent, never a new one (the hub answers an id it already has with that capture,
    agent-archives/admin.ts:51-56, and creates it if the first request never arrived). A refused query sends nothing.
    Only a validated answer for the id, or a refusal proving it absent (capture_settled), clears the record."""
    win = bound_window()
    if win is None:
        return 7
    why, _ = owned_row(worker, win)
    if why:
        return refuse_op(why)
    prior = pending_captures().get(worker)
    if prior is not None:
        state, q = query_capture(win, worker, prior)
        found = {"op": "capture-now", "workerId": worker, "archiveId": prior, "sent": False, "query": state,
                 "queryStatus": _status(q), **({"capture": q["capture"]} if "capture" in q else {})}
        if state == "exists":
            clear_pending(worker, prior)
            log(f"the pending capture {prior} exists: no longer pending, nothing sent (capture-now again makes a new one)")
            emit(dict(found, resolved=True))
            return 0
        if state == "refused":
            log(f"the query of the pending capture {prior} was refused: it stays pending, nothing sent")
            emit(dict(found, pending=True, error=q.get("error")))
            return 1
        log(f"the pending capture {prior}: the query found it {'absent' if state == 'absent' else 'not confirmed'}; "
            "re-sending that SAME id (the hub is idempotent on it, so this never starts a second capture)")
    resend = prior is not None
    archive_id = prior if resend else str(uuid.uuid4())
    if not resend:
        set_pending(worker, archive_id)
    try:
        say({"op": "capture-now", "workerId": worker, "archiveId": archive_id, "dispatch": "next",
             **({"resend": True} if resend else {})})
    except (OSError, ValueError) as e:  # a closed pipe: the id would be lost, so nothing is sent
        if not resend:
            clear_pending(worker, archive_id)
        log(f"cannot print the capture id ({type(e).__name__}): nothing sent")
        return 1
    rc, out = bound_call(win, "capture-now", win.cluster, worker, "--archive-id", archive_id, write=True)
    if resend:
        out["resend"] = True
    if capture_settled(rc, out, archive_id, resend):
        clear_pending(worker, archive_id)
    else:
        out["ambiguous"] = True
        log(f"AMBIGUOUS: capture {archive_id} may or may not exist. Run `capture-now {worker}` again (it queries this "
            "id first, and re-sends it only if the hub does not confirm it); no new capture id is made for this worker "
            "until then")
        rc = rc or 1  # a 200 that does not validate is no success
    emit(out)
    return rc


@locked()
def captures_in_window(worker: str, archive: str | None) -> int:
    """Read only. With --archive: that capture (the hub's outcome and the database row's state, sizes and digest). A
    pending capture-now id is cleared only by the hub's validated answer for it; a database with no such row yet is
    NOT proof the request never arrived (it may still be in flight), so the id stays pending."""
    win = bound_window()
    if win is None:
        return 7
    why, _ = owned_row(worker, win)
    if why:
        return refuse_op(why)
    row = None
    if archive is not None:
        why, row = archive_row(archive, worker, win)
        if why == "no such archive":
            pending = pending_captures().get(worker) == archive
            if pending:
                log("the hub's database has no such capture yet; that is not proof the request never arrived, so it "
                    f"stays pending: `capture-now {worker}` queries the hub for it, and re-sends the same id if absent")
            emit({"op": "captures", "workerId": worker, "archiveId": archive, "found": False, "pending": pending})
            return 1
        if why:
            return refuse_op(why)
    rc, out = bound_call(win, "captures", win.cluster, worker, *(["--archive", archive] if archive else []))
    if row is not None:
        out["row"] = archive_row_view(row)
        if pending_captures().get(worker) == archive:
            if capture_answers(rc, out, archive):
                clear_pending(worker, archive)
                log("the hub has that capture: no longer pending; capture-now makes a new id again")
            else:
                out["pending"] = True
    emit(out)
    return rc


PREVIEW_BODY_KEYS = ("selection", "acceptedOmissions", "nativeCompatible", "prepares", "piVersion")


@locked()
def restore_preview_in_window(worker: str, archive: str, out_path: str | None, mode: str) -> int:
    """Read only. The selection exactly as the hub froze it, re-validated here (preview_view, for this installation,
    worker, archive and mode): only the view this host rebuilt is printed or written. With --out, that view written
    to a NEW file (0600) for `add --preview`, only when it is unblocked and the container's view re-validates to it;
    the file's sha256 is then recorded in the private state, under the lock, for that (installation, worker,
    archive): add --preview takes no other file."""
    win = bound_window()
    if win is None:
        return 7
    why, _ = owned_row(worker, win)
    why = why or archive_row(archive, worker, win)[0]
    if why:
        return refuse_op(why)
    t = call_tools()
    rc, out = bound_call(win, "restore-preview", win.cluster, worker, "--archive", archive, "--mode", mode)
    pv = out.get("preview")
    if isinstance(pv, dict):
        view = t.preview_view({k: pv.get(k) for k in PREVIEW_BODY_KEYS}, win.installation, worker, archive, mode,
                              digested=True)
        if pv.get("selection") is None and isinstance(pv.get("blocking"), list) \
                and "selection_malformed" in pv["blocking"]:
            # the container dropped a malformed selection whole: keep its reason (the rebuild sees only no selection)
            view["blocking"] = ["selection_malformed" if b == "no_selection" else b for b in view["blocking"]]
        out["preview"] = view
        if rc in (0, 4):
            why = "the container's view is not this one" if view != pv else None
            why = why or t.preview_file_refusal(view, win.installation, worker)
            if why:
                out["error"] = f"the preview does not re-validate ({why}): no FILE written"
                rc = 1
            elif out_path is not None:
                data = (json.dumps(view, indent=1, sort_keys=True) + "\n").encode()
                why = write_new(out_path, data)
                out["out"] = "written" if why is None else f"not written ({why})"
                if why is None:
                    try:
                        sha = hashlib.sha256(data).hexdigest()
                        record_preview(preview_key(win.installation, worker, archive), sha)
                        record_session_final(win, worker, archive, sha)
                    except SystemExit as e:
                        log(f"{failure(e)}: FILE was written but not recorded, so add --preview refuses it")
                        out["out"] = "written, not recorded (add --preview refuses it)"
                        why = "not recorded"
                rc = rc if why is None else 1
        elif view["blocking"]:
            log("the selection is blocked (" + ", ".join(view["blocking"]) + "): no FILE written")
    emit(out)
    return rc


def record_session_final(win: Window, worker: str, archive: str, sha: str) -> None:
    """When `archive` is the final archive of a SUSPENDED session this tool owns and `worker` is the session's last
    worker, record that this FILE is that session's final preview (resume's gate). Best effort: no record means
    `resume` refuses the file."""
    try:
        sid = session_link(worker, win.installation)
        if not sid:
            return
        why, snap = own_session(sid, win)
        if why or suspended_why_not(snap, worker) is not None or snap["session"].get("finalArchiveId") != archive:
            return
        record_final(sid, archive, worker, sha)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        log(f"the session final was not recorded ({failure(e)}); resume would refuse FILE")


def write_new(path: str, data: bytes) -> str | None:
    """A NEW file (never an existing name, never through a link), mode 0600; the reason when it is not written."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        return "exists"
    except OSError as e:
        return type(e).__name__
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return None


@locked()
def pin_in_window(worker: str, archive: str) -> int:
    """A manual pin on an archive of a worker relay-e2e-admin added. It queries the database first, so it is never a
    blind retry: this account's manual pin there already is the answer (nothing sent); another account's is refused
    (the hub would answer with it). The pin the hub returns is checked in the database before it is called ours."""
    win = bound_window()
    if win is None:
        return 7
    why, _ = owned_row(worker, win)
    why = why or archive_row(archive, worker, win)[0]
    if why:
        return refuse_op(why)
    held = archive_manual_pins(archive)
    ours = [p for p in held if p.get("createdByAdmin") is True]
    if ours:
        log("this account's manual pin is already on the archive: nothing sent")
        emit({"op": "pin", "workerId": worker, "archiveId": archive, "sent": False, "alreadyPinned": True,
              "pin": {"id": call_tools()._uuid(ours[0].get("pinId")), "kind": "manual"}, "ours": True})
        return 0
    if held:
        return refuse_op("the archive already holds another account's manual pin (the hub would answer with it): "
                         "not this tool's")
    rc, out = bound_call(win, "pin", win.cluster, worker, archive, write=True)
    pid = out["pin"].get("id") if isinstance(out.get("pin"), dict) else None
    if pid:
        why, _ = pin_refusal(pid, worker, archive, win)
        out["ours"] = why is None
        if why:
            log(f"the hub answered with a pin this tool may not release ({why})")
            rc = 1 if rc in (0, 4) else rc
    if not definite(rc, out):
        log(f"AMBIGUOUS: the pin may or may not exist. Run `pin {worker} {archive}` again: it reads the database first "
            "and sends nothing when this account's manual pin is there")
    emit(out)
    return rc


@locked()
def unpin_in_window(worker: str, archive: str, pin: str) -> int:
    """Release one pin: only a manual pin relay-e2e-admin made on that (installation, worker, archive), by the
    database. A released pin is reported and nothing is sent."""
    win = bound_window()
    if win is None:
        return 7
    why, _ = owned_row(worker, win)
    why = why or archive_row(archive, worker, win)[0]
    if why:
        return refuse_op(why)
    why, r = pin_refusal(pin, worker, archive, win)
    if why:
        return refuse_op(why)
    if r.get("released") is True:
        log("the pin is already released: nothing sent")
        emit({"op": "unpin", "workerId": worker, "archiveId": archive, "pinId": pin, "sent": False, "released": True,
              "alreadyReleased": True})
        return 0
    rc, out = bound_call(win, "unpin", win.cluster, worker, archive, pin, write=True)
    if not definite(rc, out):
        log(f"AMBIGUOUS: run `unpin {worker} {archive} {pin}` again: it reads the pin first and sends nothing once it "
            "is released")
    emit(out)
    return rc


def wait_removed(worker: str, wait_s: float, clock=time.monotonic, sleep=time.sleep) -> bool:
    """Until the database's UNDONE predicate is false for the worker (Relay's own "deleted"), within wait_s: the
    deadline is checked before AND after each read, each read's timeout is capped at the time left, and an answer
    that arrives at or after the deadline counts as a timeout, whatever it says."""
    deadline = clock() + wait_s
    while True:
        left = deadline - clock()
        if left <= 0:
            return False
        try:
            rows = worker_rows(worker, timeout=min(PSQL_TIMEOUT_S, left))
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a failed read is not a confirmation: keep polling
            log(f"database read failed ({failure(e)}); polling on")
            rows = []
        if clock() >= deadline:
            return False
        if len(rows) == 1 and rows[0].get("undone") is False:
            return True
        left = deadline - clock()
        if left <= 0:
            return False
        sleep(min(POLL_S, left))


@locked()
def remove_in_window(worker: str, wait_s: int) -> int:
    """The console's Remove of a worker relay-e2e-admin added, then a bounded poll of the database: done only when
    UNDONE is false for it. A queued removal, an operation in state unknown or a delisted agent is not done."""
    win = bound_window()
    if win is None:
        return 7
    why, row = owned_row(worker, win)
    if why:
        return refuse_op(why)
    result: dict = {"op": "remove", "workerId": worker}
    try:
        sid = session_link(worker, win.installation)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return refuse_op(f"cannot tell whether the worker belongs to a durable session ({failure(e)})")
    if sid is not None:
        # No short-circuit on the worker's own UNDONE: a retired worker looks deleted while its session still holds the
        # carrier and the final archive. Remove of a durable worker is the hub's 409 session_purge_required; only
        # `delete-session` ends it, and only the purge predicate says done.
        why, snap = own_session(sid, win)
        if why:
            return refuse_op(why)
        result["sessionId"] = sid
        if not purge_why_not(snap):
            log("the session is already purged: nothing sent")
            emit(dict(result, sent=False, done=True))
            return 0
        op_id = str(uuid.uuid5(NS, f"{win.holder}/remove/{win.cluster}/{worker}"))
        rc, out = bound_call(win, "remove-agent", win.cluster, worker, "--operation-id", op_id, write=True)
        result.update(sent=out.get("sent"), call=out, done=False, refusedCode=_hub_code(out))
        log("a durable session's worker is removed by `delete-session`, not Remove (session_purge_required)")
        emit(result)
        return rc or 1
    if row.get("undone") is False:
        log("the worker is already fully deleted: nothing sent")
        emit(dict(result, sent=False, done=True))
        return 0
    # Derived from the window and the agent: a retry replays the same Remove.
    op_id = str(uuid.uuid5(NS, f"{win.holder}/remove/{win.cluster}/{worker}"))
    rc, out = bound_call(win, "remove-agent", win.cluster, worker, "--operation-id", op_id, write=True)
    result.update(sent=out.get("sent"), call=out)
    if rc not in (0, 4):
        if not definite(rc, out):
            log("AMBIGUOUS: run `remove` again: the same operation id replays the same Remove")
        emit(dict(result, done=False))
        return rc
    result["done"] = done = wait_removed(worker, wait_s)
    if not done:
        log("not fully deleted yet (the database's UNDONE still holds): run `remove` again, or `close`")
    emit(result)
    return rc if done else 1


# ================================================================ acceptance 2b (Relay v0.25): durable sessions
# Every table, column and rule below is from the v0.25 tree (release/v0.25, fef114bb59f9), cited by file:line:
#   migrations/117_cluster_sessions.sql:19-55   cluster_sessions (state CHECK :25, carrier reservation_environment_id,
#                                               current_worker_id, final_archive_id, running_*_seconds numeric(20,6),
#                                               suspended_at, delete_after, grace_seconds, end_reason, deleted_at)
#   migrations/117:57-64                        workers.logical_session_id, predecessor_worker_id
#   migrations/117:99-118                       cluster_session_runs (one open run per session, :118)
#   migrations/122_durable_session_lifecycle.sql:8-12   transition_error, suspend_cutoff, suspend_requested_at
#   migrations/122:14-18                        cluster_start_jobs.logical_session_id, predecessor_worker_id (the job's
#                                               operation_id is migrations/096:144, UNIQUE (tenant, actor, operation_id) :166)
#   migrations/122:30-33                        agent_archive_pins.session_id; kind 'session' <=> session_id
#   migrations/122:74-94                        the Suspended trigger: the final archive is ready, recovery_status usable,
#                                               reason final, captureKind stopped, sealedInAuthority true, with an unreleased
#                                               'session' pin of THIS session; the carrier settled; no open run
#   migrations/122:99-121                       purge_cluster_session_references (pins, restores, archive-session tombstones)
#   migrations/122:123-134                      cluster_session_operations: the operation journal (tenant, actor, operation_id,
#                                               session_id, action suspend|delete)
#   migrations/120_agent_native_restore.sql:3-28 agent_restores.native_state preparing|native-ready|files-only-ready|failed
#   server/workers/clusters/session-lifecycle.ts:165-224  Suspend and Delete: IDEMPOTENT on (actor, operationId): the
#       journal is read first (:178-190) and answers {accepted: true} again; the same id for another session or action is
#       409 operation_conflict. The journal row is inserted in the same transaction as the state change (:218-221), so
#       a journal row for our id means the request WAS applied.
#   server/workers/clusters/session-lifecycle.ts:325-428 reconcile: Resuming -> Running only when the job is running AND
#       agent_restores.native_state = 'native-ready' (:413-416); a failed resume returns to Suspended with
#       transition_error resume_failed (:381-411)
#   server/workers/clusters/session-lifecycle.ts:506-658 the purge: a Deleted session needs no pending archive, repository,
#       push or unreleased pin (:613-630), then carrier and final released and the references purged (:631-648)
#   server/workers/clusters/lifecycle.ts:610-623  Stop of a durable worker is a session Suspend (journal shared);
#       Remove is 409 session_purge_required; Revoke only withdraws the grant (:645-665)
# Whether an accepted purge continues after the admin grant is revoked: YES. The sweeper and purgeSession take no actor
# (session-lifecycle.ts:558-658, 660; the approver is not read), and "existing transitions still settle" with the switch OFF.
# What revoke does to a Resuming session: reconcile's lostResume (:348-373) sees credentials_revoked, writes
# resume_failed and returns the session to Suspended (:400-409), which Delete accepts (Delete refuses only Resuming,
# :201). That is the source's behaviour; no live run has seen it (UNCHECKED live).
TOOL_FILES = ("relay-e2e-window.py", "relay-e2e-call.py")
SESSION_POLL_S = 5  # wait_session's database poll
RESUME_SETTLE_S = 300  # close: how long a Resuming or starting session may take to settle before it is fenced
CLOSE_RESERVE_S = 180  # close keeps this much of its Lease for the slot reset, the pin listing and the admin revoke
LOST_AFTER_S = 120  # an uncertain request is `lost` only this long after its --until (R5)
JOURNAL_IDEMPOTENT = {"suspend": True, "delete": True}  # session-lifecycle.ts:178-190, see above
SUSPEND_WAIT_S, DELETE_WAIT_S, RESUME_JOB_WAIT_S, RESUME_READY_WAIT_S = 780, 300, 420, 300
JOB_STATES = ("queued", "approved", "admitting", "starting", "running", "retrying", "failed", "cancelled")
NATIVE_STATES = ("preparing", "native-ready", "files-only-ready", "failed")
PIN_KINDS = ("final", "manual", "restore", "session")
OWN_SLOT_RE = re.compile(r"^relay-([0-9a-f]{8})-s0([1-4])$")
DECIMAL_RE = re.compile(r"^-?\d{1,14}(\.\d{1,6})?$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


def tool_digest() -> str:
    """The first 12 hex of the sha256 of both scripts' bytes: dw4's receipts bind to the tool that produced them."""
    h = hashlib.sha256()
    for n in TOOL_FILES:
        h.update((HERE / n).read_bytes())
    return h.hexdigest()[:12]


# ---- the fixed, reviewed read statements. One per observation (one REPEATABLE READ snapshot each). Every table
# carries an explicit `tenant_id = :'tenant'` (psql is a superuser: it bypasses FORCE RLS), numerics are ::text,
# timestamps are UTC ISO text, no `*`, no DML, no secrets, no hashes, no config or request jsonb. The tests parse every
# constant (READ_SQL) for exactly these properties.
READ_SQL: dict[str, str] = {}
_T = ":'tenant'::uuid"


def _ts(expr: str) -> str:
    return "to_char(" + expr + " AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')"


def _mine(j: str) -> str:
    """The start job `j` is relay-e2e-admin's by BOTH its creator and its grant approver (NULL-safe: EXISTS)."""
    return (f"(EXISTS (SELECT 1 FROM adm WHERE adm.id = {j}.actor_id) AND "
            f"EXISTS (SELECT 1 FROM adm WHERE adm.id = {j}.approved_by))")


def _foreign_worker(w: str) -> str:
    """The worker `w` has no job of the admin's, or any job that is not."""
    return (f"(NOT EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = {_T} AND j.worker_id = {w}.id AND "
            f"{_mine('j')}) OR EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = {_T} AND "
            f"j.worker_id = {w}.id AND NOT {_mine('j')}))")


_ADM = "adm AS (SELECT id, id::text AS idt FROM users WHERE subject = :'subject')"

READ_SQL["tenant"] = ("SELECT coalesce(json_agg(e.tenant_id::text), '[]'::json)::text FROM cluster_environments e "
                      "WHERE e.installation_id = :'inst'::uuid")  # the ONE statement before the tenant is known

READ_SQL["session"] = (
    "WITH " + _ADM + ", "
    "s AS (SELECT s0.id, s0.installation_id, s0.slot, s0.state, s0.transition_error, s0.end_reason, "
    "s0.reservation_environment_id, s0.current_worker_id, s0.final_archive_id, s0.run_count, "
    "s0.running_seconds_total, s0.running_cap_seconds, s0.grace_seconds, s0.suspended_at, s0.delete_after, "
    "s0.deleted_at, s0.updated_at, s0.name FROM cluster_sessions s0 WHERE s0.tenant_id = " + _T + " AND "
    "s0.id = :'session'::uuid), "
    "sw AS (SELECT w0.id, w0.predecessor_worker_id, w0.removed_at, w0.current_environment_id, w0.created_at "
    "FROM workers w0 WHERE w0.tenant_id = " + _T + " AND w0.logical_session_id = :'session'::uuid), "
    "ar AS (SELECT a0.id, a0.worker_id, a0.environment_id, a0.state, a0.reason, a0.recovery_status, "
    "a0.recovery_metadata, a0.captured_at, a0.generation, a0.authority_epoch, a0.reserved_bytes "
    "FROM agent_archives a0 WHERE a0.tenant_id = " + _T + " AND a0.worker_id IN (SELECT id FROM sw)) "
    "SELECT json_build_object("
    "'observedAt', " + _ts("clock_timestamp()") + ", "
    "'adminUsers', (SELECT count(1) FROM adm), "
    "'session', (SELECT json_build_object('sessionId', s.id, 'installationId', s.installation_id, 'slot', s.slot, "
    "'state', s.state, 'error', s.transition_error, 'endReason', s.end_reason, "
    "'carrier', s.reservation_environment_id, 'currentWorkerId', s.current_worker_id, "
    "'finalArchiveId', s.final_archive_id, 'runCount', s.run_count, "
    "'runningSecondsTotal', s.running_seconds_total::text, 'sessionCapSeconds', s.running_cap_seconds::text, "
    "'graceSeconds', s.grace_seconds, 'suspendedAt', " + _ts("s.suspended_at") + ", "
    "'deleteAfter', " + _ts("s.delete_after") + ", 'deletedAt', " + _ts("s.deleted_at") + ", "
    "'updatedAt', " + _ts("s.updated_at") + ", "
    "'nameDigest', encode(sha256(convert_to(s.name, 'UTF8')), 'hex')) FROM s), "
    "'workers', (SELECT coalesce(json_agg(json_build_object('id', sw.id, 'predecessor', sw.predecessor_worker_id, "
    "'removed', sw.removed_at IS NOT NULL, 'environmentId', sw.current_environment_id, "
    "'createdByAdmin', EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND "
    "j.worker_id = sw.id AND " + _mine("j") + "), "
    "'otherStartJobs', EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND "
    "j.worker_id = sw.id AND NOT " + _mine("j") + ")) ORDER BY sw.created_at, sw.id), '[]'::json) FROM sw), "
    "'jobs', (SELECT coalesce(json_agg(json_build_object('id', j.id, 'workerId', j.worker_id, 'state', j.state, "
    "'operationId', j.operation_id, 'byAdmin', " + _mine("j") + ", 'installationId', j.installation_id, "
    "'createdAt', " + _ts("j.created_at") + ") ORDER BY j.created_at, j.id), '[]'::json) "
    "FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND (j.logical_session_id = :'session'::uuid OR "
    "j.worker_id IN (SELECT id FROM sw))), "
    "'runs', (SELECT coalesce(json_agg(json_build_object('seq', r.run_seq, 'workerId', r.worker_id, "
    "'environmentId', r.environment_id, 'startedAt', " + _ts("r.started_at") + ", "
    "'runDeadline', " + _ts("r.run_deadline") + ", 'endedAt', " + _ts("r.ended_at") + ", "
    "'endReason', r.end_reason) ORDER BY r.run_seq), '[]'::json) FROM cluster_session_runs r "
    "WHERE r.tenant_id = " + _T + " AND r.session_id = :'session'::uuid), "
    "'final', (SELECT json_build_object('id', ar.id, 'workerId', ar.worker_id, 'environmentId', ar.environment_id, "
    "'state', ar.state, 'reason', ar.reason, 'recoveryStatus', ar.recovery_status, "
    "'captureKind', ar.recovery_metadata->>'captureKind', "
    "'sealed', (ar.recovery_metadata->>'sealedInAuthority') = 'true', "
    "'environmentIsCarrier', (ar.environment_id = s.reservation_environment_id), "
    "'generationMatches', (e.generation = ar.generation), 'epochMatches', (e.authority_epoch = ar.authority_epoch), "
    "'capturedAt', " + _ts("ar.captured_at") + ") FROM ar JOIN s ON s.final_archive_id = ar.id "
    "LEFT JOIN agent_environments e ON e.tenant_id = " + _T + " AND e.id = ar.environment_id), "
    "'pins', (SELECT coalesce(json_agg(json_build_object('id', p.id, 'archiveId', p.archive_id, 'kind', p.kind, "
    "'sessionId', p.session_id, 'ours', (p.created_by IN (SELECT idt FROM adm)), "
    "'released', p.released_at IS NOT NULL, 'expiresAt', " + _ts("p.expires_at") + ") ORDER BY p.created_at, p.id), "
    "'[]'::json) FROM agent_archive_pins p WHERE p.tenant_id = " + _T + " AND "
    "p.archive_id IN (SELECT id FROM ar)), "
    "'restores', (SELECT coalesce(json_agg(json_build_object('workerId', r.worker_id, "
    "'sourceWorkerId', r.source_worker_id, 'sourceArchiveId', r.source_archive_id, "
    "'selectedArchiveId', r.selected_archive_id, 'mode', r.requested_mode, 'state', r.state, "
    "'nativeState', r.native_state, 'nativeEnvironmentId', r.native_environment_id) "
    "ORDER BY r.worker_id), '[]'::json) FROM agent_restores r WHERE r.tenant_id = " + _T + " AND "
    "r.worker_id IN (SELECT id FROM sw)), "
    "'journal', (SELECT coalesce(json_agg(json_build_object('operationId', o.operation_id, 'action', o.action, "
    "'byAdmin', EXISTS (SELECT 1 FROM adm WHERE adm.id = o.actor_id), 'createdAt', " + _ts("o.created_at") + ") "
    "ORDER BY o.created_at, o.operation_id), '[]'::json) FROM cluster_session_operations o "
    "WHERE o.tenant_id = " + _T + " AND o.session_id = :'session'::uuid), "
    "'envs', (SELECT coalesce(json_agg(json_build_object('id', e.id, "
    "'isCarrier', e.id = (SELECT reservation_environment_id FROM s), 'state', e.state, "
    "'computeReserved', e.compute_reserved, 'storageReserved', e.storage_reserved, "
    "'credentialsRevoked', e.credentials_revoked, 'providerState', e.provider_state, "
    "'physicalSlots', (SELECT count(1) FROM worker_physical_slots ps WHERE ps.tenant_id = " + _T + " AND "
    "ps.environment_id = e.id)) ORDER BY e.id), '[]'::json) FROM agent_environments e "
    "WHERE e.tenant_id = " + _T + " AND e.id IN (SELECT we.environment_id FROM worker_environments we "
    "WHERE we.tenant_id = " + _T + " AND we.worker_id IN (SELECT id FROM sw))), "
    "'purge', json_build_object("
    "'openRuns', (SELECT count(1) FROM cluster_session_runs r WHERE r.tenant_id = " + _T + " AND "
    "r.session_id = :'session'::uuid AND r.ended_at IS NULL), "
    "'archivesLive', (SELECT count(1) FROM ar WHERE ar.state IN ('ready', 'admitting', 'uploading', 'sealing') "
    "OR ar.reserved_bytes > 0), "
    "'reposLive', (SELECT count(1) FROM agent_git_repositories g WHERE g.tenant_id = " + _T + " AND "
    "g.worker_id IN (SELECT id FROM sw) AND g.state <> 'deleted'), "
    "'pushesPending', (SELECT count(1) FROM agent_git_pushes gp WHERE gp.tenant_id = " + _T + " AND "
    "gp.worker_id IN (SELECT id FROM sw) AND gp.status = 'pending'), "
    "'archiveSessionsLive', (SELECT count(1) FROM agent_archive_sessions x WHERE x.tenant_id = " + _T + " AND "
    "x.worker_id IN (SELECT id FROM sw) AND x.state <> 'deleted'), "
    "'livePins', (SELECT count(1) FROM agent_archive_pins p WHERE p.tenant_id = " + _T + " AND "
    "p.archive_id IN (SELECT id FROM ar) AND p.released_at IS NULL), "
    "'liveRestores', (SELECT count(1) FROM agent_restores r WHERE r.tenant_id = " + _T + " AND "
    "r.worker_id IN (SELECT id FROM sw) AND (r.reserved_bytes > 0 OR r.staging_bytes > 0 OR r.state = 'pending' "
    "OR (r.native_state IS NOT NULL AND r.cleanup_at IS NULL)))))::text")

READ_SQL["candidates"] = (
    "WITH " + _ADM + ", "
    # (the rows are wrapped below: observedAt is the database's clock)
    "cj AS (SELECT j.logical_session_id AS sid, " + _mine("j") + " AS mine FROM cluster_start_jobs j "
    "WHERE j.tenant_id = " + _T + " AND j.logical_session_id IS NOT NULL) "
    "SELECT json_build_object('observedAt', " + _ts("clock_timestamp()") + ", 'rows', "
    "coalesce(json_agg(json_build_object('sessionId', s.id, 'installationId', s.installation_id, "
    "'state', s.state, 'slot', s.slot, "
    "'unsettled', (s.state <> 'deleted' OR s.reservation_environment_id IS NOT NULL OR s.final_archive_id IS NOT NULL "
    "OR EXISTS (SELECT 1 FROM workers w WHERE w.tenant_id = " + _T + " AND w.logical_session_id = s.id AND "
    "w.removed_at IS NULL)), "
    "'myJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND cj.mine), "
    "'foreignJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND NOT cj.mine), "
    "'workers', (SELECT count(1) FROM workers w WHERE w.tenant_id = " + _T + " AND w.logical_session_id = s.id), "
    "'foreignWorkers', (SELECT count(1) FROM workers w WHERE w.tenant_id = " + _T + " AND "
    "w.logical_session_id = s.id AND " + _foreign_worker("w") + "), "
    "'adminUsers', (SELECT count(1) FROM adm)) ORDER BY s.created_at, s.id), '[]'::json))::text "
    "FROM cluster_sessions s WHERE s.tenant_id = " + _T + " AND s.installation_id = :'inst'::uuid")

READ_SQL["own_pins"] = (
    "WITH " + _ADM + " "
    "SELECT coalesce(json_agg(json_build_object('pinId', p.id, 'archiveId', p.archive_id, 'workerId', ar.worker_id, "
    "'installationId', ar.installation_id, 'sessionId', w.logical_session_id, "
    "'owned', CASE WHEN w.logical_session_id IS NULL THEN "
    "(EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND j.worker_id = w.id AND "
    + _mine("j") + ") AND NOT " + _foreign_worker("w") + ") ELSE "
    "(NOT EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND "
    "j.logical_session_id = w.logical_session_id AND NOT " + _mine("j") + ") AND NOT EXISTS "
    "(SELECT 1 FROM workers w2 WHERE w2.tenant_id = " + _T + " AND w2.logical_session_id = w.logical_session_id "
    "AND " + _foreign_worker("w2") + ")) END) ORDER BY p.created_at, p.id), '[]'::json)::text "
    "FROM agent_archive_pins p JOIN agent_archives ar ON ar.tenant_id = p.tenant_id AND ar.id = p.archive_id "
    "JOIN workers w ON w.tenant_id = ar.tenant_id AND w.id = ar.worker_id "
    "WHERE p.tenant_id = " + _T + " AND ar.installation_id = :'inst'::uuid AND p.kind = 'manual' "
    "AND p.released_at IS NULL AND p.created_by IN (SELECT idt FROM adm)")

READ_SQL["jobs_by_operation"] = (
    "WITH " + _ADM + " "
    "SELECT coalesce(json_agg(json_build_object('id', j.id, 'workerId', j.worker_id, 'state', j.state, "
    "'sessionId', j.logical_session_id, 'byAdmin', " + _mine("j") + ", 'installationId', j.installation_id)), "
    "'[]'::json)::text FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND "
    "j.operation_id = :'op'::uuid")

READ_SQL["worker_link"] = (
    "SELECT coalesce(json_agg(json_build_object('workerId', w.id, 'installationId', w.installation_id, "
    "'logicalSessionId', w.logical_session_id, "
    "'jobSessionIds', (SELECT coalesce(json_agg(j.logical_session_id), '[]'::json) FROM cluster_start_jobs j "
    "WHERE j.tenant_id = " + _T + " AND j.worker_id = w.id), "
    "'runs', (SELECT count(1) FROM cluster_session_runs r WHERE r.tenant_id = " + _T + " AND "
    "r.worker_id = w.id))), '[]'::json)::text FROM workers w WHERE w.tenant_id = " + _T + " AND "
    "w.id = :'worker'::uuid")

_TENANTS: dict[str, str] = {}


def installation_tenant(installation: str) -> str:
    """The tenant of the pinned installation, by its full identity; more than one or none is refused."""
    if installation not in _TENANTS:
        rows = json.loads(psql(READ_SQL["tenant"], inst=installation) or "[]")
        if not (isinstance(rows, list) and len(rows) == 1 and _uuid_s(rows[0])):
            raise SystemExit("relay-e2e-window: the installation does not resolve to exactly one tenant")
        _TENANTS[installation] = rows[0]
    return _TENANTS[installation]


def db_read(name: str, installation: str, timeout: float = PSQL_TIMEOUT_S, **params: str):
    """One READ_SQL statement for the installation's tenant, parsed from JSON."""
    out = psql_read(READ_SQL[name], timeout, tenant=installation_tenant(installation), subject=ADMIN_SUBJECT,
                    inst=installation, **params)
    try:
        return json.loads(out or "null")
    except ValueError:
        raise SystemExit("relay-e2e-window: the database answer is not JSON") from None


def session_snapshot(session: str, installation: str, timeout: float = PSQL_TIMEOUT_S) -> dict | None:
    """ONE snapshot of a logical session (state, workers, jobs, runs, final, pins, restores, journal, purge facts), or
    None when the database has no such session on that tenant."""
    d = db_read("session", installation, timeout, session=session)
    return d if isinstance(d, dict) and isinstance(d.get("session"), dict) else None


def session_candidates(installation: str) -> tuple[list[dict], str | None]:
    """Every logical session of the installation with its ownership counts (job-first: R7), and the database's clock."""
    d = db_read("candidates", installation)
    rows = d.get("rows") if isinstance(d, dict) else None
    return ([r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []), \
        (_iso(d.get("observedAt")) if isinstance(d, dict) else None)


def own_manual_pins(installation: str) -> list[dict]:
    """Every unreleased MANUAL pin relay-e2e-admin made on the installation, and whether its worker's session (or the
    legacy worker itself) is wholly the admin's."""
    d = db_read("own_pins", installation)
    return [r for r in d if isinstance(r, dict)] if isinstance(d, list) else []


def jobs_by_operation(installation: str, op_id: str) -> list[dict]:
    d = db_read("jobs_by_operation", installation, op=op_id)
    return [r for r in d if isinstance(r, dict)] if isinstance(d, list) else []


def worker_link(installation: str, worker: str) -> dict | None:
    d = db_read("worker_link", installation, worker=worker)
    return d[0] if isinstance(d, list) and len(d) == 1 and isinstance(d[0], dict) else None


def owned_class(c: dict, installation: str) -> tuple[bool, str | None]:
    """(owned, why not) from a candidates row (R7): every job and every worker of the session is the admin's, on this
    installation, with exactly one admin users row, and at least one of them exists."""
    if c.get("installationId") != installation:
        return False, "not this installation's"
    if c.get("adminUsers") != 1:
        return False, "the pinned admin subject does not match exactly one users row"
    mine, other = c.get("myJobs") or 0, (c.get("foreignJobs") or 0) + (c.get("foreignWorkers") or 0)
    if other:
        return False, "mixed: another account's job or worker names it"
    if not (mine or c.get("workers")):
        return False, "no job or worker of the admin's names it"
    return True, None


# ---- the pure predicates over one snapshot
def own_refusal(snap: dict | None, installation: str) -> str | None:
    """Why the session is not this tool's (None: it is). The ownership rules (2 and R7) over ONE snapshot."""
    if not snap or not isinstance(snap.get("session"), dict):
        return "no such session"
    if snap.get("adminUsers") != 1:
        return f"the pinned admin subject matches {snap.get('adminUsers')!r} users rows, not exactly 1"
    if snap["session"].get("installationId") != installation:
        return "the session is not on the installation this window is bound to"
    workers, jobs = snap.get("workers") or [], snap.get("jobs") or []
    if not workers and not jobs:
        return "no worker or start job names this session"
    if any(w.get("createdByAdmin") is not True or w.get("otherStartJobs") is not False for w in workers):
        return "a worker of this session is not wholly relay-e2e-admin's (mixed): not this tool's"
    if any(j.get("byAdmin") is not True for j in jobs):
        return "a start job of this session is not relay-e2e-admin's (mixed): not this tool's"
    return None


def _open_runs(snap: dict) -> int:
    return sum(1 for r in snap.get("runs") or [] if r.get("endedAt") is None)


def suspended_why_not(snap: dict | None, expect_worker: str | None = None) -> str | None:
    """R4: strictly Suspended. None when it is. NOT an accepted request, a state alone, or an ended/delisted agent:
    the final archive is THE session's (and of its last worker), ready, usable, reason final, captureKind stopped,
    sealed in authority, of the carrier environment at the environment's generation and epoch (the hub's own checks,
    migrations/122:80-90 and session-lifecycle.ts pinFinal :295-308), pinned by an unreleased 'session' pin of this
    session with no expiry, no open run, and the carrier held (storage reserved, compute released)."""
    if not snap or not isinstance(snap.get("session"), dict):
        return "no such session"
    s = snap["session"]
    if s.get("state") != "suspended":
        return f"state {s.get('state')}"
    if not s.get("suspendedAt") or not s.get("deleteAfter"):
        return "suspended_at or delete_after unset"
    f = snap.get("final")
    if not isinstance(f, dict) or not s.get("finalArchiveId") or f.get("id") != s.get("finalArchiveId"):
        return "the session's final archive is not set or not of this session"
    for key, want in (("state", "ready"), ("recoveryStatus", "usable"), ("reason", "final"),
                      ("captureKind", "stopped")):
        if f.get(key) != want:
            return f"the final archive's {key} is {f.get(key)!r}, not {want!r}"
    for key in ("sealed", "environmentIsCarrier", "generationMatches", "epochMatches"):
        if f.get(key) is not True:
            return f"the final archive's {key} does not hold"
    if expect_worker is not None and f.get("workerId") != expect_worker:
        return "the final archive is not the suspended worker's"
    sid = s.get("sessionId")
    if not any(p.get("kind") == "session" and p.get("sessionId") == sid and p.get("archiveId") == f["id"]
               and p.get("released") is False and p.get("expiresAt") is None for p in snap.get("pins") or []):
        return "no unreleased session pin (without expiry) on the final archive"
    if _open_runs(snap) or (snap.get("purge") or {}).get("openRuns"):
        return "a run is still open"
    carrier = next((e for e in snap.get("envs") or [] if e.get("isCarrier")), None)
    if not s.get("carrier") or not carrier or carrier.get("storageReserved") is not True \
            or carrier.get("computeReserved") is not False or carrier.get("credentialsRevoked") is not True \
            or carrier.get("providerState") not in ("absent", "stopped"):
        return "the carrier is not held, with its compute released, its credentials revoked and its provider stopped"
    return None


def purge_why_not(snap: dict | None) -> list[str]:
    """R3: everything that must hold for `purged`; the reasons that do not. Absence of the session (no row, or a row
    the list omits) is NEVER deletion: a missing snapshot is `unknown session`."""
    if not snap or not isinstance(snap.get("session"), dict):
        return ["no such session"]
    s, p, why = snap["session"], snap.get("purge") or {}, []
    if s.get("state") != "deleted" or not s.get("deletedAt"):
        why.append(f"state {s.get('state')}")
    if s.get("carrier") is not None:
        why.append("carrier still reserved")
    if s.get("finalArchiveId") is not None:
        why.append("final archive still set")
    for key, label in (("openRuns", "an open run"), ("livePins", "an unreleased pin"),
                       ("liveRestores", "a live restore reservation"), ("archivesLive", "a live archive"),
                       ("reposLive", "a git repository not deleted"), ("pushesPending", "a pending git push"),
                       ("archiveSessionsLive", "an archive session without its tombstone")):
        if p.get(key) != 0:
            why.append(label)
    for e in snap.get("envs") or []:
        if e.get("storageReserved") is not False or e.get("computeReserved") is not False or e.get("physicalSlots") != 0:
            why.append("a physical slot or storage reservation is still held")
            break
    if any(w.get("removed") is not True for w in snap.get("workers") or []):
        why.append("a worker is not removed")
    return why


def blockers(snap: dict | None) -> list[dict]:
    """The unreleased pins that block a purge (id, kind, ours): reported, never released by this tool."""
    return [{"id": p.get("id"), "kind": p.get("kind"), "ours": p.get("ours") is True}
            for p in (snap or {}).get("pins") or [] if p.get("released") is False]


def attempt_job(snap: dict, a: dict) -> dict | None:
    return next((j for j in snap.get("jobs") or [] if j.get("operationId") == a["operationId"]
                 or (a.get("jobId") and j.get("id") == a["jobId"])), None)


def native_ready_why_not(snap: dict | None, a: dict) -> str | None:
    """R4: native-ready is bound to THE attempt: its start job is running, its worker is the session's current one
    (the hub's trigger makes the previous current worker its predecessor), exactly one open run exists and it is that
    worker's in the carrier environment, and agent_restores for that worker has this attempt's source archive and
    worker, mode native, native_state 'native-ready'. The state running alone, or a running job (which only proves
    bootstrap redemption, session-lifecycle.ts:345), is not ready."""
    if not snap or not isinstance(snap.get("session"), dict):
        return "no such session"
    s = snap["session"]
    j = attempt_job(snap, a)
    if j is None:
        return "no start job of this attempt"
    if j.get("state") != "running":
        return f"the start job is {j.get('state')}"
    wk = j.get("workerId")
    if s.get("state") != "running" or not wk or s.get("currentWorkerId") != wk:
        return "the session is not running with this attempt's worker current"
    w = next((x for x in snap.get("workers") or [] if x.get("id") == wk), None)
    if w is None or (a.get("predecessorWorkerId") and w.get("predecessor") != a["predecessorWorkerId"]):
        return "the worker's predecessor is not the previous current worker"
    open_runs = [r for r in snap.get("runs") or [] if r.get("endedAt") is None]
    if len(open_runs) != 1 or open_runs[0].get("workerId") != wk or open_runs[0].get("environmentId") != s.get("carrier"):
        return "there is not exactly one open run, of this worker, in the carrier environment"
    r = next((x for x in snap.get("restores") or [] if x.get("workerId") == wk), None)
    if r is None or r.get("mode") != "native" or r.get("sourceWorkerId") != a["sourceWorkerId"] \
            or a["archiveId"] not in (r.get("sourceArchiveId"), r.get("selectedArchiveId")):
        return "the restore row is not this attempt's native restore of its archive"
    if r.get("nativeState") != "native-ready":
        return f"native state {r.get('nativeState')}"
    return None


def attempt_failure(snap: dict | None, a: dict) -> str | None:
    """Failed (R6): the job failed or was cancelled, the restore failed, or the session went back to suspended with
    this attempt's worker current and no open run (session-lifecycle.ts:381-411)."""
    if not snap or not isinstance(snap.get("session"), dict):
        return None
    j = attempt_job(snap, a)
    if j is not None and j.get("state") in ("failed", "cancelled"):
        return f"the start job {j['state']}"
    s = snap["session"]
    if j is not None and j.get("workerId"):
        r = next((x for x in snap.get("restores") or [] if x.get("workerId") == j["workerId"]), None)
        if r is not None and r.get("nativeState") in ("failed", "files-only-ready"):
            return f"native state {r['nativeState']}"
        if s.get("state") == "suspended" and s.get("currentWorkerId") == j["workerId"] and not _open_runs(snap):
            return "the session returned to suspended"
    return None


# ---- bounded database waits
def wait_session(session: str, installation: str, predicate, wait_s: float, cap_epoch: float | None = None,
                 clock=time.monotonic, sleep=time.sleep, still=None) -> tuple[bool, dict | None, float, object]:
    """Poll the database every SESSION_POLL_S until predicate(snapshot) -> (stop, tag) stops. The deadline is checked
    before AND after each read, each read's timeout is capped at the time left, an answer that arrives at or after the
    deadline counts as a timeout (whatever it says), and the wait never runs past cap_epoch (the window's deadline,
    or close's end). `still()` false (the Lease is gone) ends it. Returns (stopped, last snapshot, waited s, tag)."""
    t0 = clock()
    limit = wait_s if cap_epoch is None else min(wait_s, cap_epoch - time.time())
    end = t0 + max(0.0, limit)
    last, tag = None, None
    while True:
        left = end - clock()
        if left <= 0:
            return False, last, clock() - t0, tag
        try:
            snap = session_snapshot(session, installation, min(PSQL_TIMEOUT_S, left))
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a failed read confirms nothing: keep polling
            log(f"database read failed ({failure(e)}); polling on")
            snap = None
        if clock() >= end:
            return False, last, clock() - t0, tag
        if snap is not None:
            last = snap
            stop, tag = predicate(snap)
            if stop:
                return True, last, clock() - t0, tag
        if still is not None and not still():
            return False, last, clock() - t0, tag
        left = end - clock()
        if left <= 0:
            return False, last, clock() - t0, tag
        sleep(min(SESSION_POLL_S, left))


def suspended_predicate(expect_worker: str | None):
    def pred(snap):
        if suspended_why_not(snap, expect_worker) is None:
            return True, "suspended"
        s = snap["session"]
        if s.get("state") == "suspending" and s.get("error") == "final_capture_unconfirmed":
            return True, "final-unconfirmed"  # the hub gave up on the final capture: never a success
        if s.get("state") in ("deleting", "deleted"):
            return True, "gone"
        return False, None
    return pred


def purged_predicate(snap):
    return (True, "purged") if not purge_why_not(snap) else (False, None)


def deleted_predicate(snap):
    return (True, "deleted") if snap["session"].get("state") == "deleted" else (False, None)


def native_ready_predicate(a: dict):
    def pred(snap):
        if native_ready_why_not(snap, a) is None:
            return True, "ready"
        why = attempt_failure(snap, a)
        return (True, "failed") if why else (False, None)
    return pred


# ---- checked output views
def _enum_or_unknown(v, allowed) -> str | None:
    return None if v is None else (v if isinstance(v, str) and v in allowed else "unknown")


def _dec(v) -> str | None:
    return v if isinstance(v, str) and DECIMAL_RE.fullmatch(v) else None


def _iso(v) -> str | None:
    return v if isinstance(v, str) and ISO_RE.fullmatch(v) else None


def _id(v) -> str | None:
    return v if _uuid_s(v) else None


def session_view(snap: dict | None) -> dict | None:
    """The database snapshot as it is printed: every value checked for its shape (UUIDs, enums with unknown values
    printed as "unknown", decimals only as exact strings, ISO times), never a name (a digest), never hub text."""
    if not snap or not isinstance(snap.get("session"), dict):
        return None
    t, s = call_tools(), snap["session"]
    return {
        "sessionId": _id(s.get("sessionId")), "slot": t._slot(s.get("slot")),
        "state": _enum_or_unknown(s.get("state"), t.LOGICAL_SESSION_STATES),
        "error": _enum_or_unknown(s.get("error"), t.SESSION_ERRORS),
        "endReason": _enum_or_unknown(s.get("endReason"), t.SESSION_END_REASONS),
        "held": s.get("carrier") is not None, "carrierEnvironmentId": _id(s.get("carrier")),
        "currentWorkerId": _id(s.get("currentWorkerId")), "finalArchiveId": _id(s.get("finalArchiveId")),
        "runCount": t._nat(s.get("runCount")), "openRuns": _open_runs(snap),
        "runningSecondsTotal": _dec(s.get("runningSecondsTotal")), "sessionCapSeconds": _dec(s.get("sessionCapSeconds")),
        "graceSeconds": t._nat(s.get("graceSeconds")), "suspendedAt": _iso(s.get("suspendedAt")),
        "deleteAfter": _iso(s.get("deleteAfter")), "deletedAt": _iso(s.get("deletedAt")),
        "updatedAt": _iso(s.get("updatedAt")), "nameDigest": _match_hex(s.get("nameDigest")),
        "workers": [{"id": _id(w.get("id")), "predecessor": _id(w.get("predecessor")), "removed": w.get("removed") is True}
                    for w in snap.get("workers") or []],
        "runs": [{"seq": t._nat(r.get("seq")), "workerId": _id(r.get("workerId")), "startedAt": _iso(r.get("startedAt")),
                  "endedAt": _iso(r.get("endedAt"))} for r in snap.get("runs") or []],
        "jobs": [{"id": _id(j.get("id")), "workerId": _id(j.get("workerId")),
                  "state": _enum_or_unknown(j.get("state"), JOB_STATES)} for j in snap.get("jobs") or []],
        "pins": [{"id": _id(p.get("id")), "archiveId": _id(p.get("archiveId")),
                  "kind": _enum_or_unknown(p.get("kind"), PIN_KINDS), "ours": p.get("ours") is True,
                  "released": p.get("released") is True} for p in snap.get("pins") or []],
        "restores": [{"workerId": _id(r.get("workerId")), "sourceArchiveId": _id(r.get("sourceArchiveId")),
                      "nativeState": _enum_or_unknown(r.get("nativeState"), NATIVE_STATES)}
                     for r in snap.get("restores") or []],
        "purge": {k: t._nat((snap.get("purge") or {}).get(k)) for k in
                  ("openRuns", "archivesLive", "reposLive", "pushesPending", "archiveSessionsLive", "livePins",
                   "liveRestores")},
        "operations": [{"operationId": _id(o.get("operationId")), "action": _enum_or_unknown(o.get("action"),
                                                                                            ("suspend", "delete")),
                        "byAdmin": o.get("byAdmin") is True} for o in snap.get("journal") or []],
    }


def _match_hex(v) -> str | None:
    return v if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) else None


def observed_at(snap: dict | None) -> str | None:
    return _iso((snap or {}).get("observedAt"))


# ---- the ops' common output head
def head(op: str, win: Window, at: str | None = None) -> dict:
    """Every 2b output starts with these keys: the tool digest binds a receipt to the scripts that made it."""
    return {"op": op, "tool": tool_digest(), "window": win.holder, "installationId": win.installation,
            "observedAt": at}


SESSION_HEAD_KEYS = ("op", "tool", "window", "installationId", "observedAt")
OUTPUT_KEYS: dict[str, frozenset] = {
    "sessions": frozenset(SESSION_HEAD_KEYS + ("status", "enabled", "truncated", "sessions", "unlisted", "error",
                                                "disabled")),
    "session": frozenset(SESSION_HEAD_KEYS + ("owned", "ownRefusal", "session", "suspended", "suspendedWhyNot",
                                              "purged", "purgeWhyNot", "blockers", "attempts", "requests",
                                              "nativeReady", "waitFor", "reached", "waitedS", "sessionFinal")),
    "suspend": frozenset(SESSION_HEAD_KEYS + ("sessionId", "workerId", "operationId", "requestKey", "sent", "accepted",
                                              "status", "error", "done", "outcome", "session", "resolved")),
    "delete-session": frozenset(SESSION_HEAD_KEYS + ("sessionId", "operationId", "requestKey", "sent", "accepted",
                                                     "status", "error", "done", "outcome", "session", "blockers",
                                                     "resolved", "purgeWhyNot")),
    "resume": frozenset(SESSION_HEAD_KEYS + ("sessionId", "operationId", "name", "attempt", "sent", "accepted",
                                             "status", "error", "done", "outcome", "session", "jobId", "workerId",
                                             "jobState", "nativeState", "differs", "resolved", "sourceWorkerId",
                                             "archiveId", "slot")),
}


def own_session(session: str, win: Window) -> tuple[str | None, dict | None]:
    """(why not, ONE snapshot): the session is this tool's only by the database (own_refusal)."""
    try:
        snap = session_snapshot(session, win.installation)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return f"the database read failed ({failure(e)})", None
    return own_refusal(snap, win.installation), snap


def session_link(worker: str, installation: str) -> str | None:
    """The logical session a worker belongs to (workers.logical_session_id, or any start job's), else None."""
    try:
        r = worker_link(installation, worker)
    except (Exception, SystemExit):  # noqa: BLE001 - unknown: the caller treats it as not durable only if told so
        raise
    if not r or r.get("installationId") != installation:
        return None
    ids = [x for x in [r.get("logicalSessionId"), *(r.get("jobSessionIds") or [])] if x]
    ids = sorted(set(ids))
    if len(ids) > 1:
        raise SystemExit("relay-e2e-window: the worker names more than one logical session")
    return ids[0] if ids and _uuid_s(ids[0]) else None


def link_durable(win: Window, worker: str | None) -> str | None:
    """After an add: record the session the new worker belongs to (windowSessions), best effort."""
    if not worker or not _uuid_s(worker):
        return None
    try:
        sid = session_link(worker, win.installation)
        if sid:
            window_session_add(win.holder, sid)
        return sid
    except (Exception, SystemExit) as e:  # noqa: BLE001
        log(f"could not link the new worker to a session ({failure(e)}); close finds sessions by the database")
        return None


# ---- persisted session requests (suspend / stop / delete): R5, R11
def _n_of(key: str) -> int:
    return int(key.rsplit("/", 1)[1])


def request_chain(session: str, kind: str) -> list[tuple[str, dict]]:
    return sorted(requests_of(session, kind).items(), key=lambda kv: _n_of(kv[0]))


def journal_has(snap: dict | None, op_id: str) -> bool:
    return any(o.get("operationId") == op_id and o.get("byAdmin") is True for o in (snap or {}).get("journal") or [])


def call_container_running() -> bool:
    return calls_running() is not None


def resolve_request(key: str, rec: dict, snap: dict | None, now: float | None = None) -> dict:
    """R5: settle an open record from the database, never from state movement. A journal row for our id means applied
    (accepted). `lost` needs ALL of: no call container running, now past its --until by LOST_AFTER_S, and no journal
    row: only then (or after a coded refusal) may a new id be used."""
    if rec["status"] not in ("uncertain", "reserved"):
        return rec
    if journal_has(snap, rec["operationId"]):
        return request_update(key, status="accepted", firstResponse={"accepted": True, "via": "journal"})
    now = time.time() if now is None else now
    if rec["status"] == "uncertain" and rec.get("until") is not None and now > rec["until"] + LOST_AFTER_S \
            and not call_container_running():
        return request_update(key, status="lost")
    return rec


def send_request(key: str, rec: dict, session: str, action: str, args_fn, send_fn, until: float,
                 worker: str | None = None) -> tuple[dict, int, dict]:
    """Dispatch ONE persisted request. Order (R5): the record exists (reserved), its line is printed (`say`), the
    record is marked uncertain with its --until, THEN the container starts. A closed pipe drops a never-sent
    reservation. Nothing sent (the container's own checks) returns the record to reserved. A validated {accepted}
    is `accepted`; a coded 4xx (not 408 or 429) is `refused`; everything else stays `uncertain` (never a new id)."""
    op = rec["operationId"]
    if rec["status"] == "reserved" and rec["sentCount"] == 0:
        try:
            say({"op": "request", "kind": rec["kind"], "sessionId": session, "operationId": op, "dispatch": "next"})
        except (OSError, ValueError) as e:
            request_drop(key)
            log(f"cannot print the operation id ({type(e).__name__}): nothing sent")
            return rec, 1, {"sent": False}
    rec = request_update(key, status="uncertain", sentCount=rec["sentCount"] + 1, until=until)
    rc, out = send_fn(args_fn(op))
    if not out.get("sent"):
        return request_update(key, status="reserved"), rc, out
    st = out.get("status")
    code = _hub_code(out)
    if rc == 0 and out.get("accepted", rec["kind"] == "stop") is True and st == 200:
        rec = request_update(key, status="accepted", firstResponse={"accepted": True, "status": 200})
    elif isinstance(st, int) and not isinstance(st, bool) and 400 <= st < 500 and st not in (408, 429) and code:
        rec = request_update(key, status="refused", firstResponse={"status": st, "code": code})
    return rec, rc, out


def new_request(session: str, kind: str, worker: str | None, holder: str) -> tuple[str, dict]:
    chain = request_chain(session, kind)
    n = _n_of(chain[-1][0]) + 1 if chain else 1
    key = request_key(kind, session, worker, n) if kind != "delete" else request_key("delete", session, n)
    return key, request_reserve(key, kind, str(uuid.uuid4()), holder)


def window_sender(win: Window):
    return lambda args: bound_call(win, *args, write=True)


def _settle(key: str, rec: dict, ok: bool) -> None:
    if ok and rec["status"] in OPEN_STATUSES:
        request_update(key, status="settled")


def run_request(win: Window, session: str, kind: str, worker: str | None, wait_s: int, snap: dict) -> int:
    """suspend / durable stop / delete-session after the ownership check (callers did it on `snap`). An open record
    (reserved, uncertain, accepted) is resolved FIRST and continued with the SAME id (the hub's journal makes a replay
    answer {accepted} again); a new request is made only when none is open."""
    action = "delete" if kind == "delete" else "suspend"
    s = snap["session"]
    out = head("delete-session" if kind == "delete" else "suspend", win, observed_at(snap))
    out.update(sessionId=session, sent=False)
    chain = request_chain(session, kind)
    if kind == "stop":  # a durable Stop and a Suspend share the journal, so an open suspend record is honoured too
        chain = sorted(request_chain(session, "suspend"), key=lambda kv: _n_of(kv[0]))
    open_ = [kv for kv in chain if kv[1]["status"] in OPEN_STATUSES]
    key = rec = None
    if open_:
        key, rec = open_[-1]
        rec = resolve_request(key, rec, snap)
        out.update(resolved=rec["status"])
        if rec["status"] == "lost":
            key = rec = None
    if rec is None:
        # a precheck for a NEW request only
        if kind == "delete":
            if s.get("state") == "deleted" and not purge_why_not(snap):
                out.update(done=True, outcome="purged", session=session_view(snap))
                emit(out)
                return 0
            if s.get("state") == "resuming":
                return _refuse_out(out, "the session is resuming: Delete is refused (resume_in_progress); wait for it "
                                        "to run, or let close fence it")
        else:
            if suspended_why_not(snap) is None:
                out.update(done=True, outcome="suspended", session=session_view(snap))
                emit(out)
                return 0
            if s.get("state") != "running":
                return _refuse_out(out, f"the session is {s.get('state')}: only a running session can be suspended")
            if kind == "stop" and (s.get("currentWorkerId") != worker):
                return _refuse_out(out, "the worker is not the session's current worker")
        key, rec = new_request(session, "stop" if kind == "stop" else kind, worker, win.holder)
    out.update(requestKey=key, operationId=rec["operationId"])
    if rec["status"] in ("reserved", "uncertain"):
        until = int(win.deadline - WRITE_MARGIN_S)
        if time.time() >= until:
            return _refuse_out(out, "the window is ending", rc=7)
        if kind == "stop":
            args_fn = lambda op: ("stop-agent", win.cluster, worker, "--operation-id", op, "--wait-s", "0", "--durable")
        else:
            args_fn = lambda op: ("session-action", win.cluster, session, "--action", action, "--operation-id", op)
        rec, rc, sent = send_request(key, rec, session, action, args_fn, window_sender(win), until, worker)
        out.update(sent=sent.get("sent") is True, status=sent.get("status"))
        if isinstance(sent.get("error"), dict):
            out["error"] = sent["error"]
        elif sent.get("error"):
            out["error"] = "the request was not sent or not answered"
        if rec["status"] in ("refused", "reserved"):
            out.update(accepted=False, done=False, outcome=rec["status"])
            emit(out)
            return rc or 1
        if rec["status"] == "uncertain":
            log("AMBIGUOUS: the request may or may not have reached the hub. Run the same command again: it re-sends "
                "the SAME operation id (the hub is idempotent on it)")
            out.update(accepted=None, done=False, outcome="uncertain")
            emit(out)
            return 1
    out["accepted"] = True
    pred = purged_predicate if kind == "delete" else suspended_predicate(worker)
    ok, last, waited, tag = wait_session(session, win.installation, pred, wait_s, cap_epoch=win.deadline,
                                         still=lambda: still_bound(win))
    out["session"] = session_view(last) if last else None
    out["observedAt"] = observed_at(last) or out["observedAt"]
    if kind == "delete":
        out["blockers"] = blockers(last)
        out["purgeWhyNot"] = purge_why_not(last) if last else ["unknown"]
        out["done"] = bool(ok and tag == "purged")
    else:
        out["done"] = bool(ok and tag == "suspended")
    out["outcome"] = tag if ok else "timeout"
    if out["done"]:
        _settle(key, rec, True)
    else:
        log("accepted is not done: the database does not yet show "
            + ("the purge" if kind == "delete" else "Suspended") + "; run the same command again to keep waiting")
    emit(out)
    return 0 if out["done"] else 1


def _refuse_out(out: dict, why: str, rc: int = 2) -> int:
    log(f"refusing, nothing sent: {why}")
    return rc


# ---- the 2b ops
@locked()
def sessions_in_window(cluster: str) -> int:
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    rc, res = bound_call(win, "sessions", cluster)
    rows, at = session_candidates(win.installation)
    by_id = {r.get("sessionId"): r for r in rows}
    out = head("sessions", win, at)
    listed = []
    for it in res.get("sessions") or []:
        c = by_id.get(it.get("sessionId"))
        listed.append(dict(it, owned=bool(c) and owned_class(c, win.installation)[0]))
    ids = {it.get("sessionId") for it in listed}
    out.update(status=res.get("status"), enabled=res.get("enabled"), truncated=res.get("truncated"), sessions=listed,
               unlisted=[r["sessionId"] for r in rows if r.get("sessionId") not in ids and r.get("unsettled")
                         and owned_class(r, win.installation)[0]])
    for k in ("error", "disabled"):
        if k in res:
            out[k] = res[k]
    emit(out)
    return rc


SESSION_WAIT_FOR = ("suspended", "running", "native-ready", "deleted")


def session_in_window(cluster: str, session: str, worker: str | None, wait_for: str | None, wait_s: int) -> int:
    """Read only, no lock: ONE database snapshot (or a bounded poll with --wait-for), with every predicate computed
    from it. `deleted` waits for the purge (R3), never for a state value alone."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, snap = own_session(session, win)
    out = head("session", win, observed_at(snap))
    if why:
        out.update(owned=False, ownRefusal=why)
        emit(out)
        return 2
    attempts = resume_attempts(session)
    last = attempts[-1] if attempts else None

    def tag(s):
        if wait_for == "suspended":
            return suspended_predicate(worker)(s)
        if wait_for == "running":
            return (s["session"].get("state") == "running" and _open_runs(s) == 1), "running"
        if wait_for == "native-ready":
            return native_ready_predicate(last)(s) if last else (True, "no-attempt")
        if wait_for == "deleted":
            return purged_predicate(s)
        return True, None
    reached = None
    if wait_for:
        ok, got, waited, t = wait_session(session, win.installation, tag, wait_s, cap_epoch=win.deadline)
        snap = got or snap
        reached, out["waitedS"] = bool(ok and t in ("suspended", "running", "ready", "purged")), round(waited, 1)
        out["waitFor"], out["reached"] = wait_for, reached
        out["observedAt"] = observed_at(snap) or out["observedAt"]
    sw = suspended_why_not(snap, worker)
    pw = purge_why_not(snap)
    out.update(owned=True, ownRefusal=None, session=session_view(snap), suspended=sw is None, suspendedWhyNot=sw,
               purged=not pw, purgeWhyNot=pw, blockers=blockers(snap),
               attempts=[{"n": a["n"], "name": a["name"], "status": a["status"], "operationId": a["operationId"]}
                         for a in attempts],
               requests=[{"key": k, "status": v["status"], "operationId": v["operationId"], "kind": v["kind"]}
                         for k, v in requests_of(session).items()],
               nativeReady=(None if not last else {"ready": native_ready_why_not(snap, last) is None,
                                                  "whyNot": native_ready_why_not(snap, last)}),
               sessionFinal=read_state()["sessionFinals"].get(session))
    emit(out)
    return 0 if (reached is not False) else 1


@locked()
def suspend_in_window(cluster: str, session: str, wait_s: int) -> int:
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, snap = own_session(session, win)
    if why:
        return refuse_op(why)
    worker = snap["session"].get("currentWorkerId")
    return run_request(win, session, "suspend", worker if _uuid_s(worker) else None, wait_s, snap)


@locked()
def delete_session_in_window(cluster: str, session: str, wait_s: int) -> int:
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, snap = own_session(session, win)
    if why:
        return refuse_op(why)
    return run_request(win, session, "delete", None, wait_s, snap)


def resume_body(win: Window, session: str, snap: dict, a: dict, preview_doc: dict, interval: int | None) -> dict:
    """The body the container sends for attempt `a` (relay-e2e-call.py add_agent): rebuilt here to compare it with the
    stored one and with the container's sentBody."""
    t = call_tools()
    n = OWN_SLOT_RE.match(snap["session"].get("slot") or "")
    body = {"operationId": a["operationId"], "name": a["name"], "channelId": t.CHANNEL,
            "slot": snap["session"]["slot"],
            "restoreFrom": {"workerId": a["sourceWorkerId"], "archiveId": a["archiveId"],
                            "sha256": preview_doc["selection"]["sha256"],
                            "acceptedOmissions": preview_doc["acceptedOmissions"], "mode": "native"},
            "sessionId": session}
    if interval is not None:
        body["captureIntervalSeconds"] = interval
    return body if n else {}


@locked()
def resume_in_window(cluster: str, session: str, preview: str, interval: int, new_attempt: bool, wait_s: int,
                     ready_wait_s: int, slot: str | None, restore_from: str | None) -> int:
    """R6. Existing attempts are resolved BEFORE the state precheck. An open attempt (reserved, uncertain, accepted)
    is continued with the SAME id and the SAME stored body (a body that no longer equals the rebuilt one is refused:
    never re-sent). A new attempt K = the persisted sequence + 1 needs a suspended session, a final archive of the
    session's own last worker, a preview file this workstation wrote for exactly that archive (sessionFinals), and
    a fresh container preview. The container is always run with --wait-s 0 (HTTP acceptance, rc 0, polled false); the
    host then polls the database: the start job running, then the attempt's native-ready (native_ready_why_not)."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, snap = own_session(session, win)
    if why:
        return refuse_op(why)
    s = snap["session"]
    out = head("resume", win, observed_at(snap))
    out.update(sessionId=session, sent=False)
    attempts = resume_attempts(session)
    open_ = [a for a in attempts if a["status"] in OPEN_ATTEMPT]
    t = call_tools()
    doc, digest, why = load_preview(preview)
    if why is None and not (isinstance(doc, dict) and t._uuid(doc.get("archiveId"))):
        why = "FILE is not a restore-preview output"
    if why:
        return refuse_op(why)
    a = None
    # the optional assertions are checked against what the tool derives, on every path
    if slot is not None and slot != s.get("slot"):
        return refuse_op(f"--slot {slot} is not the session's held slot")
    derived = open_[-1]["sourceWorkerId"] if open_ else (snap.get("final") or {}).get("workerId")
    if restore_from is not None and restore_from != derived:
        return refuse_op("--restore-from is not the final archive's source worker")
    if open_:
        a = open_[-1]
        if a["previewSha256"] != digest:
            return refuse_op("FILE is not the preview this attempt was made with")
        job = attempt_job(snap, a)
        if a["status"] in ("uncertain", "reserved") and job is not None:
            a = attempt_update(session, a["n"], status="accepted", jobId=job.get("id"), workerId=job.get("workerId"),
                               firstResponse={"accepted": True, "via": "job"})
        out["resolved"] = a["status"]
    else:
        if attempts and not new_attempt:
            return refuse_op(f"attempt {attempts[-1]['n']} ended ({attempts[-1]['status']}): --new-attempt makes the "
                             "next one")
        if suspended_why_not(snap) is not None:
            return refuse_op(f"the session is not Suspended ({suspended_why_not(snap)})")
        f = snap["final"]
        if not preview_recorded(preview_key(win.installation, f["workerId"], f["id"]), digest):
            return refuse_op("FILE is not a file `restore-preview --out` wrote on this workstation for the session's "
                             "final archive: run restore-preview of the suspended worker again")
        fin = read_state()["sessionFinals"].get(session)
        if not fin or fin["archiveId"] != f["id"] or fin["sourceWorkerId"] != f["workerId"] \
                or fin["previewSha256"] != digest:
            return refuse_op("FILE was not recorded as THIS session's final preview (restore-preview of the session's "
                             "suspended worker, after Suspended)")
        if doc.get("archiveId") != f["id"]:
            return refuse_op("FILE's archive is not the session's final archive")
        why = t.preview_file_refusal(doc, win.installation, f["workerId"]) or doc.get("mode") != "native" and \
            "FILE is not a native preview"
        if why:
            return refuse_op(why)
        m = OWN_SLOT_RE.match(s.get("slot") or "")
        if not m or m.group(1) != win.installation[:8]:
            return refuse_op("the session's slot is not one of this installation's agent slots")
        n = len(attempts) + 1
        if n > 99:
            return refuse_op("too many attempts")
        slot_n = int(m.group(2))
        a = {"n": n, "operationId": str(uuid.uuid4()), "name": f"pw-web-s{slot_n:02d}-a{n}", "body": None,
             "previewSha256": digest, "sourceWorkerId": f["workerId"], "archiveId": f["id"], "holder": win.holder,
             "status": "reserved", "jobId": None, "workerId": None, "firstResponse": None, "until": None,
             "predecessorWorkerId": s.get("currentWorkerId"), "sentCount": 0}
        a["body"] = resume_body(win, session, snap, a, doc, interval)
        attempt_add(session, a)
    slot_n = int(OWN_SLOT_RE.match(s["slot"]).group(2))
    out.update(operationId=a["operationId"], name=a["name"], attempt=a["n"], sourceWorkerId=a["sourceWorkerId"],
               archiveId=a["archiveId"], slot=s.get("slot"))
    if a["status"] in ("reserved", "uncertain"):
        rebuilt = resume_body(win, session, snap, a, doc, interval)
        if a["body"] != rebuilt:
            return refuse_op("the stored request body no longer equals the rebuilt one: not re-sent")
        until = int(win.deadline - WRITE_MARGIN_S)
        if time.time() >= until:
            return _refuse_out(out, "the window is ending", rc=7)
        if a["status"] == "reserved" and a["sentCount"] == 0:
            try:
                say({"op": "resume", "sessionId": session, "operationId": a["operationId"], "name": a["name"],
                     "attempt": a["n"], "dispatch": "next"})
            except (OSError, ValueError) as e:
                attempt_drop(session, a["n"])
                log(f"cannot print the operation id ({type(e).__name__}): nothing sent")
                return 1
        a = attempt_update(session, a["n"], status="uncertain", sentCount=a["sentCount"] + 1, until=until)
        args = ["add-agent", cluster, "--operation-id", a["operationId"], "--slot", str(slot_n), "--wait-s", "0",
                "--restore-from", a["sourceWorkerId"], "--restore-archive", a["archiveId"],
                "--restore-sha256", doc["selection"]["sha256"], "--restore-omissions", doc["acceptedOmissions"],
                "--restore-mode", "native", "--preview-digest", t.view_digest(doc), "--session-id", session,
                "--name-kind", "successor", "--attempt", str(a["n"]), "--capture-interval-s", str(interval)]
        rc, res = bound_call(win, *args, write=True)
        out.update(sent=res.get("sent") is True, status=res.get("status"))
        fresh = res.get("preview")
        if isinstance(fresh, dict) and fresh != doc:
            out["differs"] = sorted(k for k in doc if doc.get(k) != fresh.get(k))
        if res.get("sent") is not True:
            attempt_update(session, a["n"], status="reserved")
            out.update(accepted=False, done=False, outcome="not-sent", error=res.get("error") if isinstance(
                res.get("error"), dict) else "nothing sent")
            emit(out)
            return rc or 1
        st, code = res.get("status"), _hub_code(res)
        job = res.get("job") if isinstance(res.get("job"), dict) else None
        if rc == 0 and st in (200, 202) and job and res.get("sentBody") == a["body"]:
            a = attempt_update(session, a["n"], status="accepted", jobId=job.get("jobId"), workerId=job.get("workerId"),
                               firstResponse={"status": st, "jobId": job.get("jobId")})
        elif rc == 0 and st in (200, 202):
            out.update(accepted=None, done=False, outcome="uncertain",
                       error="the container's sent body is not the stored body")
            emit(out)
            return 1
        elif isinstance(st, int) and 400 <= st < 500 and st not in (408, 429) and code:
            attempt_update(session, a["n"], status="refused", firstResponse={"status": st, "code": code})
            out.update(accepted=False, done=False, outcome="refused", error=res.get("error"))
            emit(out)
            return 1
        else:
            log("AMBIGUOUS: the resume may or may not have reached the hub: run `resume` again with the same FILE (it "
                "re-sends the SAME attempt, id and body; the hub replays it)")
            out.update(accepted=None, done=False, outcome="uncertain")
            emit(out)
            return 1
    out["accepted"] = True
    # phase 1: the start job running (or failing); phase 2: this attempt's native-ready, both read from the database
    cap = win.deadline

    def job_pred(sn):
        j = attempt_job(sn, a)
        if j is not None and j.get("state") == "running":
            return True, "running"
        return (True, "failed") if attempt_failure(sn, a) else (False, None)
    ok, last, w1, t1 = wait_session(session, win.installation, job_pred, wait_s, cap_epoch=cap, still=lambda: still_bound(win))
    if ok and t1 == "running":
        ok, last2, w2, t2 = wait_session(session, win.installation, native_ready_predicate(a), ready_wait_s,
                                         cap_epoch=cap, still=lambda: still_bound(win))
        last = last2 or last
        t1 = t2 if ok else "timeout"
        ok = ok and t2 == "ready"
    else:
        ok = False
        t1 = t1 if t1 == "failed" else "timeout"
    if wait_s == 0 and last is None:
        t1 = "accepted"
    j = attempt_job(last, a) if last else None
    out.update(session=session_view(last) if last else None, jobId=a.get("jobId"), workerId=(j or {}).get("workerId"),
               jobState=_enum_or_unknown((j or {}).get("state"), JOB_STATES),
               done=bool(ok), outcome="ready" if ok else t1)
    if last:
        out["observedAt"] = observed_at(last) or out["observedAt"]
        r = next((x for x in last.get("restores") or [] if x.get("workerId") == (j or {}).get("workerId")), None)
        out["nativeState"] = _enum_or_unknown((r or {}).get("nativeState"), NATIVE_STATES)
    if ok:
        attempt_update(session, a["n"], status="ready", workerId=(j or {}).get("workerId"))
    elif t1 == "failed":
        attempt_update(session, a["n"], status="failed")
        log("the resume attempt failed: the session is back to suspended; `resume --new-attempt` makes the next one")
    else:
        log("accepted is not done: the database does not yet show native-ready; run `resume` again to keep waiting")
    emit(out)
    return 0 if ok else 1


@locked()
def slot_in_window(cluster: str, n: int, preset: str) -> int:
    """One slot's access. A FRESH operation id every time: a slot edit sets an absolute state, so a retry is simply
    the same edit again. A derived id would make a later identical edit a replay of an earlier one (relay-only,
    web-full, relay-only again: the last would be answered from the first's record and leave the slot on web-full)."""
    return in_window_call("slot-access", cluster, str(n), preset, "--operation-id", str(uuid.uuid4()), write=True)


@locked()
def revise_in_window(cluster: str, release: str, expect_version: str, max_lifetime_s: int | None,
                     preview_only: bool) -> int:
    """The preview, then (unless preview_only) the approval of exactly that preview, both through the pinned container
    while a window is open. The approval call re-reads the preview itself and refuses without sending anything on a
    blocking refusal or another target version. A FRESH operation id: a replay of an earlier approval's id would be
    answered from its record. close does not undo a revise (it resets only slots the admin edited). It refuses (rc 7)
    while a call container runs (a killed command's)."""
    why = calls_running()
    if why:
        log(f"refusing: {why}")
        return 7
    extra = ["--release", release] + (["--max-lifetime-s", str(max_lifetime_s)] if max_lifetime_s is not None else [])
    rc = in_window_call("revise-preview", cluster, *extra)
    if rc != 0 or preview_only:
        return rc
    return in_window_call("revise", cluster, "--operation-id", str(uuid.uuid4()), "--expect-version", expect_version,
                          *extra)


def status() -> int:
    lease = Lease(*lease_tools())
    holder, exp, _ = lease.current()
    cj = json.loads(run(CTX + ["-n", "relay", "get", "cronjob", REAPER_CRONJOB, "-o", "json", "--ignore-not-found"])
                    or b"{}")
    src = psql("SELECT coalesce(string_agg(prosrc, ''), '') FROM pg_proc WHERE proname = 'relay_e2e_reap'")
    try:
        not_purged = [dict(s, sessionId=s["sessionId"]) for inst, cl in
                      ((v, k) for k, v in INSTALLATIONS.items()) for s in owned_logical_sessions({inst: cl})]
    except (Exception, SystemExit) as e:  # noqa: BLE001
        not_purged = f"unknown ({failure(e)})"
    try:
        reqs = read_state()
        uncertain = sorted([k for k, v in reqs["requests"].items() if v["status"] in ("reserved", "uncertain")]
                           + [f"resume/{s}/{a['n']}" for s, r in reqs["resumes"].items() for a in r["attempts"]
                              if a["status"] in ("reserved", "uncertain")])
    except SystemExit as e:
        uncertain = f"unknown ({failure(e)})"
    emit({
        "tool": tool_digest(),
        "sessionsNotPurged": not_purged,
        "uncertainRequests": uncertain,
        "lease": {"holder": holder or None, "expiresAt": exp or None, "live": bool(holder) and time.time() < exp,
                  # read only: status reports another workstation's holder (every other command refuses it)
                  "foreignWorkstation": foreign_holder(holder, workstation_tag()) is not None},
        "admin": {"counts": counts(ADMIN_SUBJECT), "role": role_of(ADMIN_SUBJECT)},
        "tester": {"counts": counts(TESTER_SUBJECT), "role": role_of(TESTER_SUBJECT)},
        "agentsNotDeleted": undone_agents(),
        "reaper": {"lastSuccessfulTime": (cj.get("status") or {}).get("lastSuccessfulTime"),
                   "functionNamesBothAccounts": f"'{ADMIN_SUBJECT}'" in src and f"'{TESTER_SUBJECT}'" in src},
    })
    return 0


def revoke_all() -> int:
    """Emergency: no Lease, no OpenBao; the database revoke needs only kubectl. Keycloak logout is best effort."""
    rc = 0
    for subject, uid in ((ADMIN_SUBJECT, ADMIN_UID), (TESTER_SUBJECT, TESTER_UID)):
        try:
            after = revoke(subject)
        except SystemExit as e:
            after = f"failed: {e}"
        log(f"{subject}: {after}")
        if after != REVOKED:
            rc = 3
        try:
            end_sso(uid)
        except SystemExit as e:
            log(f"Keycloak logout failed for {uid} ({e})")
    return rc


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "shim":  # sops appends the decrypted file's path as the last argument
        if len(argv) < 3:
            raise SystemExit("usage: relay-e2e-window.py shim FILE")
        return shim(argv[-1])
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("provision-admin")
    pa.add_argument("--rotate", action="store_true")
    sub.add_parser("provision-tester")
    po = sub.add_parser("open")
    po.add_argument("--expect-release", required=True, help="e.g. relay-0.20.1 (the Deployment's chifor.me/release)")
    po.add_argument("--minutes", type=int, default=MAX_MINUTES)
    po.add_argument("--add-delay-s", type=int, default=120, help="between the tester's role and Add agent")
    po.add_argument("--cluster", choices=sorted(INSTALLATIONS), default=DEFAULT_CLUSTER)
    po.add_argument("--no-agent", action="store_true", help="grant the roles only; add agents with `add`")
    ps = sub.add_parser("slot")
    ps.add_argument("cluster", choices=sorted(INSTALLATIONS))
    ps.add_argument("n", type=int, choices=range(1, 5))
    ps.add_argument("preset", choices=SLOT_PRESETS)
    pl = sub.add_parser("slots")
    pl.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pd = sub.add_parser("add", help="Add agent (on the window's installation)")
    pd.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pd.add_argument("--slot", type=int, required=True, choices=range(1, 5))
    pd.add_argument("--restore-from", metavar="WORKER", default=None,
                    help="continue an ENDED agent relay-e2e-admin added (the database decides)")
    pd.add_argument("--preview", metavar="FILE", default=None,
                    help="with --restore-from: exactly the selection `restore-preview --out FILE` wrote")
    cap_lo, cap_hi = call_tools().CAPTURE_INTERVAL
    pd.add_argument("--capture-interval-s", type=int, default=None, metavar="N",
                    help=f"captureIntervalSeconds, {cap_lo}..{cap_hi} (Relay v0.24.0; the hub takes no lifetime here: "
                         "the agent keeps the environment definition's)")
    p2 = sub.add_parser("capture-now", help="one on-demand capture of WORKER; its archiveId is printed first")
    p2.add_argument("worker")
    p3 = sub.add_parser("captures", help="read only: WORKER's capture status, or one capture's outcome")
    p3.add_argument("worker")
    p3.add_argument("--archive", metavar="ID", default=None)
    p4 = sub.add_parser("restore-preview", help="read only: the selection a restore from WORKER would freeze")
    p4.add_argument("worker")
    p4.add_argument("--archive", metavar="ID", required=True)
    p4.add_argument("--out", metavar="FILE", default=None, help="a new file: the preview, for `add --preview`")
    p4.add_argument("--mode", choices=call_tools().RESTORE_MODES, default="native")
    p5 = sub.add_parser("pin", help="a manual pin on ARCHIVE of WORKER")
    p5.add_argument("worker")
    p5.add_argument("archive")
    p6 = sub.add_parser("unpin", help="release PIN: only a manual pin relay-e2e-admin made")
    p6.add_argument("worker")
    p6.add_argument("archive")
    p6.add_argument("pin")
    p7 = sub.add_parser("remove", help="the console's Remove of WORKER, then wait until the database shows it deleted")
    p7.add_argument("worker")
    p7.add_argument("--wait-s", type=int, default=300)
    pw = sub.add_parser("saved-work")
    pw.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pg = sub.add_parser("download-archive")
    pg.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pg.add_argument("archive", metavar="ARCHIVE", help="an archive id that saved-work lists")
    pg.add_argument("--out", required=True, metavar="FILE", help="a new file; never replaced")
    pt = sub.add_parser("stop")
    pt.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pt.add_argument("worker")
    pt.add_argument("--wait-s", type=int, default=300)
    pr = sub.add_parser("revise")
    pr.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pr.add_argument("--expect-version", required=True, help="the target release version, e.g. 0.22.1")
    pr.add_argument("--release", choices=REVISE_RELEASES, default="current")
    pr.add_argument("--max-lifetime-s", type=int, default=None)
    pr.add_argument("--preview-only", action="store_true")
    ps2 = sub.add_parser("sessions", help="durable sessions of the window's installation (hub list + database owner)")
    ps2.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pse = sub.add_parser("session", help="read only: one durable session from ONE database snapshot, with every "
                                         "predicate; --wait-for polls the database (no lock)")
    pse.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pse.add_argument("session")
    pse.add_argument("--worker", default=None, help="the suspended worker the Suspended predicate is for")
    pse.add_argument("--wait-for", choices=SESSION_WAIT_FOR, default=None,
                     help="deleted waits for the PURGE, never for the state alone")
    pse.add_argument("--wait-s", type=int, default=300)
    psu = sub.add_parser("suspend", help="Suspend a running session (accepted is not done: waits for the database's "
                                         "Suspended)")
    psu.add_argument("cluster", choices=sorted(INSTALLATIONS))
    psu.add_argument("session")
    psu.add_argument("--wait-s", type=int, default=SUSPEND_WAIT_S, help="0..900, default 780")
    pds = sub.add_parser("delete-session", help="Delete a session; done only when the database shows the purge")
    pds.add_argument("cluster", choices=sorted(INSTALLATIONS))
    pds.add_argument("session")
    pds.add_argument("--wait-s", type=int, default=DELETE_WAIT_S, help="0..900, default 300")
    prs = sub.add_parser("resume", help="Resume a Suspended session from the preview FILE restore-preview wrote for "
                                        "its final archive; the tool mints the id and the name pw-web-sNN-aK")
    prs.add_argument("cluster", choices=sorted(INSTALLATIONS))
    prs.add_argument("session")
    prs.add_argument("--preview", metavar="FILE", required=True)
    prs.add_argument("--capture-interval-s", type=int, default=cap_lo)
    prs.add_argument("--new-attempt", action="store_true", help="after an ended attempt: the next attempt K+1")
    prs.add_argument("--wait-s", type=int, default=RESUME_JOB_WAIT_S, help="the start job running, 0..900")
    prs.add_argument("--ready-wait-s", type=int, default=RESUME_READY_WAIT_S, help="native-ready, 0..600")
    prs.add_argument("--slot", default=None, help="an assertion: must equal the session's held slot")
    prs.add_argument("--restore-from", default=None, help="an assertion: must equal the final archive's worker")
    pc = sub.add_parser("close")
    pc.add_argument("--release-own-manual-pins", action="store_true",
                    help="also release the manual pins relay-e2e-admin made on archives of wholly-its-own workers or "
                         "sessions (each re-read right before its release); off: pins are listed, never released")
    sub.add_parser("status")
    sub.add_parser("revoke")
    a = p.parse_args(argv[1:])
    if a.cmd == "provision-admin":
        return provision_admin(a.rotate)
    if a.cmd == "provision-tester":
        return provision_tester()
    if a.cmd == "open":
        if not re.fullmatch(r"relay-\d+\.\d+\.\d+", a.expect_release):
            p.error("--expect-release must look like relay-0.20.1")
        return open_window(a.expect_release, a.minutes, a.add_delay_s, a.cluster, add=not a.no_agent)
    if a.cmd == "slot":
        return slot_in_window(a.cluster, a.n, a.preset)
    if a.cmd == "slots":
        return in_window_call("slot-state", a.cluster)
    if a.cmd in ("capture-now", "captures", "restore-preview", "pin", "unpin", "remove"):
        for name in ("worker", "archive", "pin"):
            v = getattr(a, name, None)
            if v is not None and not UUID_RE.match(v):
                p.error(f"{name.upper()} must be a lowercase UUID")
    if a.cmd == "remove" and not 0 <= a.wait_s <= 900:
        p.error("--wait-s must be 0..900")
    if a.cmd == "add":
        if a.restore_from is not None and not UUID_RE.match(a.restore_from):
            p.error("--restore-from must be a lowercase UUID")
        if a.preview is not None and a.restore_from is None:
            p.error("--preview needs --restore-from (the worker the preview is of)")
        if a.capture_interval_s is not None and not cap_lo <= a.capture_interval_s <= cap_hi:
            p.error(f"--capture-interval-s must be {cap_lo}..{cap_hi}")
        # A continue is a different request from a plain Add agent: its id names the source too, so it never
        # collides with (or replays) the plain one. A plain add keeps the id it always had.
        return add_in_window(a.cluster, a.slot, a.restore_from, a.preview, a.capture_interval_s)
    if a.cmd == "capture-now":
        return capture_now_in_window(a.worker)
    if a.cmd == "captures":
        return captures_in_window(a.worker, a.archive)
    if a.cmd == "restore-preview":
        if a.out is not None:
            why = out_refusal(a.out)
            if why:
                p.error(why)
        return restore_preview_in_window(a.worker, a.archive, a.out, a.mode)
    if a.cmd == "pin":
        return pin_in_window(a.worker, a.archive)
    if a.cmd == "unpin":
        return unpin_in_window(a.worker, a.archive, a.pin)
    if a.cmd == "remove":
        return remove_in_window(a.worker, a.wait_s)
    if a.cmd == "saved-work":
        return in_window_call("saved-work", a.cluster)
    if a.cmd == "download-archive":
        if not UUID_RE.match(a.archive):
            p.error("ARCHIVE must be a lowercase UUID (an archive id saved-work lists)")
        why = out_refusal(a.out)
        if why:
            p.error(why)
        return download_archive(a.cluster, a.archive, a.out)
    if a.cmd == "stop":
        if not UUID_RE.match(a.worker):
            p.error("WORKER must be a lowercase UUID")
        if not 0 <= a.wait_s <= 900:
            p.error("--wait-s must be 0..900")
        return stop_in_window(a.cluster, a.worker, a.wait_s)
    if a.cmd == "revise":
        if not re.fullmatch(r"\d+\.\d+\.\d+", a.expect_version):
            p.error("--expect-version must look like 0.22.1")
        if a.max_lifetime_s is not None and not 300 <= a.max_lifetime_s <= 604_800:
            p.error("--max-lifetime-s must be 300..604800")
        return revise_in_window(a.cluster, a.release, a.expect_version, a.max_lifetime_s, a.preview_only)
    if a.cmd in ("session", "suspend", "delete-session", "resume"):
        if not UUID_RE.match(a.session):
            p.error("SESSION must be a lowercase UUID")
        for name, hi in (("wait_s", 900), ("ready_wait_s", 600)):
            v = getattr(a, name, None)
            if v is not None and not 0 <= v <= hi:
                p.error(f"--{name.replace('_', '-')} must be 0..{hi}")
        for name in ("worker", "restore_from"):
            v = getattr(a, name, None)
            if v is not None and not UUID_RE.match(v):
                p.error(f"--{name.replace('_', '-')} must be a lowercase UUID")
    if a.cmd == "sessions":
        return sessions_in_window(a.cluster)
    if a.cmd == "session":
        return session_in_window(a.cluster, a.session, a.worker, a.wait_for, a.wait_s if a.wait_for else 0)
    if a.cmd == "suspend":
        return suspend_in_window(a.cluster, a.session, a.wait_s)
    if a.cmd == "delete-session":
        return delete_session_in_window(a.cluster, a.session, a.wait_s)
    if a.cmd == "resume":
        if not cap_lo <= a.capture_interval_s <= cap_hi:
            p.error(f"--capture-interval-s must be {cap_lo}..{cap_hi}")
        return resume_in_window(a.cluster, a.session, a.preview, a.capture_interval_s, a.new_attempt, a.wait_s,
                                a.ready_wait_s, a.slot, a.restore_from)
    if a.cmd == "close":
        return close_window(release_pins=a.release_own_manual_pins)
    if a.cmd == "status":
        return status()
    if a.cmd == "revoke":
        return revoke_all()
    p.error(f"unknown command {a.cmd!r}")  # never reached through argparse; no command falls through to a revoke
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
