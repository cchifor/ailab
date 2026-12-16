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
        "'installationId', w.installation_id, 'removed', w.removed_at IS NOT NULL) ORDER BY j.created_at), '[]') "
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
    return {"pendingCaptures": {}, "previews": {}}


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
    if not ok:
        raise SystemExit(f"relay-e2e-window: {path} is malformed: query each capture id it names with `captures`, "
                         "then fix or remove it")
    return {"pendingCaptures": dict(pend), "previews": {k: list(v) for k, v in prev.items()}}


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


@locked(lambda: LOCK_WAIT_S)
def close_window(lease: "Lease | None" = None, adopt: str | None = None) -> int:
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
    # 2. every agent relay-e2e-admin added that is not fully deleted, by ID
    agents = step("agent lookup", undone_agents)
    report["agentsBefore"] = agents
    names = {v: k for k, v in INSTALLATIONS.items()}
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
                                "--operation-id", str(uuid.uuid5(NS, a["workerId"] + "/revoke")))
                report.setdefault("revoked", []).append(out)
                if arc != 0:
                    rc = rc or 1
        step("agent revoke", revoke_live)
    if agents:
        def wait_deleted():
            deadline = time.time() + TEARDOWN_WAIT_S
            left = undone_agents()
            while left and time.time() < deadline and lease.mine(me):
                time.sleep(10)
                left = undone_agents()
            return left
        report["agentsAfter"] = step("teardown wait", wait_deleted)
    else:
        report["agentsAfter"] = agents
    if report["agentsAfter"] != []:
        rc = rc or 1
        log("agents not fully deleted yet: run `close` again (revoking the admin below still withdraws their "
            "authority; Relay finishes the teardown on its own)")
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
                                "--operation-id", str(uuid.uuid4()))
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


def in_window_call(*op: str) -> int:
    """One allowlisted relay-e2e-call.py call while a window is open: the Lease's holder is an open window before
    its deadline. It takes nothing; the window's own roles authorize the call, and its close removes every agent
    the admin added (by ID, from the database), these included."""
    if window_end() is None:
        return 7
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
        "'removed', w.removed_at IS NOT NULL, "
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
                        record_preview(preview_key(win.installation, worker, archive), hashlib.sha256(data).hexdigest())
                    except SystemExit as e:
                        log(f"{failure(e)}: FILE was written but not recorded, so add --preview refuses it")
                        out["out"] = "written, not recorded (add --preview refuses it)"
                        why = "not recorded"
                rc = rc if why is None else 1
        elif view["blocking"]:
            log("the selection is blocked (" + ", ".join(view["blocking"]) + "): no FILE written")
    emit(out)
    return rc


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


@locked()
def slot_in_window(cluster: str, n: int, preset: str) -> int:
    """One slot's access. A FRESH operation id every time: a slot edit sets an absolute state, so a retry is simply
    the same edit again. A derived id would make a later identical edit a replay of an earlier one (relay-only,
    web-full, relay-only again: the last would be answered from the first's record and leave the slot on web-full)."""
    return in_window_call("slot-access", cluster, str(n), preset, "--operation-id", str(uuid.uuid4()))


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
    emit({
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
    sub.add_parser("close")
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
    if a.cmd == "close":
        return close_window()
    if a.cmd == "status":
        return status()
    if a.cmd == "revoke":
        return revoke_all()
    p.error(f"unknown command {a.cmd!r}")  # never reached through argparse; no command falls through to a revoke
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
