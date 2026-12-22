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
  Acceptance 2b (Relay v0.25 durable sessions; "Acceptance 2b ops" there), while a window is open. CLUSTER comes first.
  Only a session whose every start job and worker is relay-e2e-admin's. "accepted" is never "done": rc 0 only when the
  DATABASE shows the transition. The tool mints, persists and prints every operation id and successor name:
    python scripts/relay-e2e-window.py sessions CLUSTER              read only, no lock: the owned sessions' views, and a
                                                                    count of everyone else's
    python scripts/relay-e2e-window.py session CLUSTER SESSION|--worker WORKER
                                           [--wait-for suspended|running|native-ready|deleted --wait-s N]
                                                                    read only, no lock: every predicate from one snapshot
    python scripts/relay-e2e-window.py suspend CLUSTER SESSION [--wait-s N]
    python scripts/relay-e2e-window.py delete-session CLUSTER SESSION [--wait-s N]
                                                                    done only when PURGED
    python scripts/relay-e2e-window.py resume CLUSTER SESSION --preview FILE [--capture-interval-s N] [--new-attempt]
                                           [--wait-s N] [--ready-wait-s N] [--slot SLOT] [--restore-from WORKER]
                                                                    done only when THIS attempt is native-ready
    python scripts/relay-e2e-window.py session-settings get CLUSTER
    python scripts/relay-e2e-window.py session-settings set CLUSTER --grace-seconds N --suspended-cap N|null
    python scripts/relay-e2e-window.py session-settings restore CLUSTER
                                                                    read settings from the database; save originals on
                                                                    first set, send once and read back. Restore before
                                                                    close; close warns and exits 1 over leftovers.
    python scripts/relay-e2e-window.py session-cap CLUSTER SESSION --seconds S
                                                                    lower an owned session's running cap; read it back
    python scripts/relay-e2e-window.py resume-probe CLUSTER SESSION --slot N --capture-interval-s N
                                           --restore-from WORKER --preview FILE --expect-code CODE
    python scripts/relay-e2e-window.py add-capacity-probe CLUSTER --slot N --capture-interval-s N
                                                                    one refusal probe (Add expects slot_busy); rc 0 only
                                                                    for the expected refusal. Unexpected work is owned
                                                                    and close cleans it up. No dispatched PR2 op is resent.
    python scripts/relay-e2e-window.py close [--release-own-manual-pins]
                                                                    deletes and purges the durable sessions, removes the
                                                                    agents, then resets each slot the
                                                                    admin widened whose edit is still the latest to
                                                                    relay-only, then revokes. An egress edit by anyone
                                                                    else on that installation since (egress operations
                                                                    name no slot) leaves the slots alone: close exits
                                                                    1. After a reset, run `relay-connector cluster
                                                                    verify --apply` so the proxy narrows. Run it again
                                                                    whenever it exits 1: it continues from the database
    python scripts/relay-e2e-window.py status
    python scripts/relay-e2e-window.py revoke                       emergency: both accounts to 0 memberships,
                                                                    0 sessions, Keycloak SSO ended (no Lease check)

open: preflight (the pinned accounts, the reaper's function naming both, the reaper's last success, the release live
and rolled out, a ready cluster with a free agent slot, no agent of an earlier window short of deleted, no durable
session of one short of purged or that cannot be classified, both accounts at 0/0) -> take the fenced Lease
`relay-e2e-window` until the deadline (holder window-<installation8>-<hex>-<deadline + 15 min>: the installation it is
bound to) -> admin for relay-e2e-admin -> operator for the tester -> after --add-delay-s (dev-worker-4 signs in and watches) add
pw-validate-1 and wait for it to run. Every step re-checks that it still holds the Lease.
close (also after a crash, any time later): take the Lease under its own holder (from an open window, never past its
hard end; never from another close or the reaper) -> tester to 0/0 (its browser sessions die) -> Delete every durable
session that is wholly this identity's -> revoke every legacy agent it added that is still live, BY ID
(cluster_start_jobs.actor_id), then wait until the database shows each one fully deleted -> wait until each session is
PURGED, then enumerate once more -> reset the slots -> relay-e2e-admin to 0/0 -> Keycloak SSO ended for both -> enumerate
a last time, read only (an interrupted Add can commit until that revoke) -> release the Lease. ONE absolute deadline,
the Lease's end, caps everything it runs but that release (30 s of its own). The report is printed whatever happens. The
Lease is checked right before every grant and write; a successor that took it owns the roles.

If the workstation dies inside a window, the Lease expires at the deadline and the in-cluster reaper
(relay/relay-e2e-reaper, every 5 min) deletes both accounts' memberships and login sessions. The agent then loses its
authority (approver_invalid); its row and workspace, and every durable session with its slot, stay until the next
`close`, which removes them.

The workstation lock (~/.relay-e2e-window/window.lock, one fixed path per user): open, close, revise, slot, every 2a
command, suspend, delete-session and resume hold it for their whole run, so none of them interleave; close waits for
it, the others refuse at once. session-settings set/restore, session-cap and both refusal probes also hold it;
session-settings get is read only and takes no lock. status, slots, saved-work, download-archive, sessions, session and revoke (the
emergency path) never take it. Every call container is
labelled (CALL_LABEL): open and revise refuse while one runs (a killed command's), and close waits for them, then
stops the rest, before it takes the Lease.

ONE designated workstation runs windows (the lock above is per workstation). Every Lease holder this tool writes
carries the first 8 hex of this workstation's id (~/.relay-e2e-window/workstation-id, made on first use), and every
command that reads or takes the Lease (open, close, revise and every op) refuses with rc 7, sending and taking
nothing, a window or close holder of another workstation, live or expired: clearing one is a human step. revoke (the
emergency path) is unchanged.

Durable sessions: an uncertain request (no definite answer) stays uncertain until the hub's own journal or start jobs
settle it, and a re-run sends the SAME id and body, only once the earlier sender is gone (rc 7 until then: 210 s, and no
call container) and only while the session still waits for it. Only the refusal of a first dispatch, or proof that it was
never applied, allows another id. A stop of a durable worker is a session Suspend with its own record. `sent` is null when
it is not known. docs/runbooks/relay-e2e-window.md, "Acceptance 2b ops" and its "Known limits".

Exit codes: 0 done; 1 a step failed, a transition is not done yet, or something is left behind (close: a session not
purged or not classified, a manual pin still held, a widened slot); 2 refused before any authority; 3 revoke NOT
confirmed (an account may still hold a role: run `revoke` NOW); 7 the Lease is held by someone else, another command
holds the workstation lock, or a call container (or the earlier sender of the request) may still run.
Secrets travel only through stdin pipes and the file sops manages; nothing is printed or written to disk. The one
exception is download-archive's FILE: the agent workspace it was asked for (0600; docs/runbooks/relay-e2e-window.md).
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import decimal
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
#   window.lock  the workstation lock. open, close, revise, slot, every 2a command (add, stop, capture-now, captures,
#                restore-preview, pin, unpin, remove), suspend, delete-session and resume hold it for their whole run,
#                so no two of them interleave: only this tool creates window-* and close-* holders, so a close can no
#                longer take the Lease over between a command's Lease check and its write. close waits for it (LOCK_WAIT_S); every
#                other command refuses at once (rc 7). An OS lock on byte 0 (fcntl.flock / msvcrt.locking LK_NBLCK):
#                it dies with its process, so a crashed command leaves no stale holder. A killed command's CONTAINER
#                can outlive it: see CALL_LABEL. Lease EXPIRY is the container's: every write carries --until = the
#                window's deadline less WRITE_MARGIN_S, checked immediately before the HTTP write.
#   state.json   pendingCaptures {worker: archiveId}: capture-now dispatches with no definite answer (capture-now of
#                that worker first queries that id, and re-sends the SAME id, never a new one, only when the query
#                proves it absent or is itself ambiguous);
#                previews {installation/worker/archive: [sha256]}: the FILEs restore-preview --out wrote (add --preview
#                refuses any other). Version 2 (2b): requests (suspend, stop, delete, fence: one record per id), resumes
#                (the attempts of each session), sessionFinals (which FILE is which session's final), all kept under
#                installation/session (session_ref), and windowSessions (the sessions a window's adds made, under its
#                holder, which names the installation). Each has an exact schema (_v2_ok): a file that does not validate is
#                refused whole, and a change that would not is never written. Read-modified-written only under the lock.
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


_DEADLINE = {"end": None}  # the absolute epoch deadline of the command phase that runs (R2), or None


@contextlib.contextmanager
def deadline(end: float | None):
    """Every subprocess and every sleep in the block is capped at the absolute epoch `end` (close: one deadline for
    its whole run, narrowed for the steps that must leave room for the revokes). None lifts the cap."""
    old = _DEADLINE["end"]
    _DEADLINE["end"] = end
    try:
        yield
    finally:
        _DEADLINE["end"] = old


def capped(timeout: float) -> float:
    """`timeout`, never more than what is left of the active deadline; a passed deadline starts nothing."""
    end = _DEADLINE["end"]
    if end is None:
        return timeout
    left = end - time.time()
    if left <= 0:
        raise ToolFailed("relay-e2e-window: the deadline has passed: nothing started")
    return min(timeout, left)


def nap(seconds: float) -> None:
    """time.sleep, never past the active deadline."""
    end = _DEADLINE["end"]
    time.sleep(max(0.0, seconds if end is None else min(seconds, end - time.time())))


KILL_CONTAINER_S, KILL_CONTAINER_CLOSE_S = 75, 20


def kill_container(name: str) -> None:
    """`docker rm -f` of a call container that outlived its timeout or this command. The ONE subprocess an expired
    deadline does not stop: an authenticated container must never outlive the step that started it. Under a deadline
    (close) it gets at most KILL_CONTAINER_CLOSE_S, which the CLOSE_FINAL_S kept for the revokes covers."""
    run(["docker", "rm", "-f", name], check=False, bounded=False,
        timeout=KILL_CONTAINER_S if _DEADLINE["end"] is None else KILL_CONTAINER_CLOSE_S)


def run(args, stdin: bytes | None = None, check=True, timeout: float = 120, what: str | None = None,
        bounded: bool = True) -> bytes:
    what = what or os.path.basename(str(args[0]))
    if bounded:
        timeout = capped(timeout)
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
        shown = got if got in ("", "viewer", "operator", "admin") else "unknown"
        raise SystemExit(f"relay-e2e-window: {name} reads back role {shown!r}, not {role!r}")


def end_sso(uid: str) -> None:
    kc("create", f"users/{uid}/logout", "-r", REALM)


# An agent is DONE when it is removed and its environment is gone: Relay's own "deleted" (lifecycle.ts agentState):
# no operation in state unknown, and a succeeded stop/destroy or a destroyed environment. removed_at alone is set
# when removal is QUEUED, so it is not enough. A failed create that Relay released (create-settlement.ts
# releaseUnlaunchedCluster: provider absent, credentials revoked, nothing reserved), with no teardown pending, is gone
# too: Remove queues no teardown for it (service.ts remove: only a reserved environment is live), so it never becomes
# destroyed.
# This is close's and remove's test only; slot occupancy is SLOT_HELD.
UNDONE = (
    "w.removed_at IS NULL OR (w.current_environment_id IS NOT NULL AND ("
    " EXISTS (SELECT 1 FROM agent_environment_operations o WHERE o.environment_id = w.current_environment_id"
    "   AND o.kind <> 'observe' AND o.state = 'unknown')"
    " OR NOT (EXISTS (SELECT 1 FROM agent_environments e WHERE e.tenant_id = w.tenant_id"
    "   AND e.id = w.current_environment_id AND (e.state = 'destroyed' OR (e.state = 'failed'"
    "   AND e.provider_state = 'absent' AND e.credentials_revoked AND NOT e.storage_reserved"
    "   AND NOT e.compute_reserved AND NOT EXISTS (SELECT 1 FROM agent_environment_operations p"
    "   WHERE p.environment_id = e.id AND p.kind <> 'observe' AND p.state IN ('pending','offered')))))"
    "   OR EXISTS (SELECT 1 FROM agent_environment_operations o WHERE o.environment_id = w.current_environment_id"
    "   AND o.kind IN ('stop','destroy') AND o.state = 'succeeded'))))"
)

# Whether the cluster_slots row `s` of the cluster_environments row `e` is occupied, by Relay's own rule
# (capacity.ts capacitySlots, which Add-agent placement and the viewer's freeSlots share): an environment of
# the installation's pool on the slot's namespace with storage or compute reserved, or a physical slot claim on
# that namespace. Neither a worker's removed_at nor a start job's slot name counts: a destroyed environment holds
# nothing whether or not its worker was removed, an agent a retry moved holds only the namespace of the
# environment that reserves it, and a worker that never got an environment holds no slot.
SLOT_HELD = (
    "EXISTS (SELECT 1 FROM agent_environments x WHERE x.tenant_id = e.tenant_id AND x.pool_id = e.pool_id"
    " AND x.request->>'namespace' = s.name AND (x.storage_reserved OR x.compute_reserved))"
    " OR EXISTS (SELECT 1 FROM worker_physical_slots ps WHERE ps.tenant_id = s.tenant_id"
    " AND ps.installation_id = s.installation_id AND ps.namespace_key = s.name)"
)


# Whether another account's start job names the worker `w` (`a`: the admin's users row). The ONE text of that rule, for the
# commands (worker_rows, owned_row) and for close (undone_agents). NULL-safe: a start job with no actor, approver or
# installation counts as another's (NOT IN and <> would yield NULL there, and EXISTS would skip that job).
OTHER_START_JOBS = (
    "EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = w.tenant_id "
    "AND j.worker_id = w.id AND (NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.actor_id) "
    "OR NOT EXISTS (SELECT 1 FROM a WHERE a.id = j.approved_by) "
    "OR j.installation_id IS DISTINCT FROM w.installation_id))"
)
AMBIGUOUS_LINK = "ambiguous"  # undone_agents: the worker names more than one session, or its linkage cannot be read


def undone_agents() -> list[dict]:
    """Every agent relay-e2e-admin added that is not fully deleted: the ONLY agents close may touch (by ID).
    logicalSessionId is decided by the same rule as everywhere (session_of): the session the worker's row OR any start
    job of it names, AMBIGUOUS_LINK when they do not name one, null only when each says none. `mixed`: another account's
    start job names the worker too, so `stop` and `remove` refuse it (owned_row). See legacy_agent."""
    out = psql(
        "WITH a AS (SELECT id FROM users WHERE subject=:'subject') "
        "SELECT coalesce(json_agg(json_build_object('workerId', w.id, 'name', w.name, 'jobId', j.id, "
        "'installationId', w.installation_id, 'removed', w.removed_at IS NOT NULL, "
        "'logicalSessionId', w.logical_session_id, 'jobs', (SELECT coalesce(json_agg(json_build_object("
        "'sessionId', lj.logical_session_id)), '[]'::json) FROM cluster_start_jobs lj WHERE lj.tenant_id = w.tenant_id "
        "AND lj.worker_id = w.id), 'otherStartJobs', " + OTHER_START_JOBS + ") ORDER BY j.created_at), '[]') "
        "FROM cluster_start_jobs j JOIN workers w ON w.id = j.worker_id AND w.tenant_id = j.tenant_id "
        "WHERE j.actor_id = (SELECT id FROM a) AND (" + UNDONE + ")",  # `=`: an error with two such users rows
        subject=ADMIN_SUBJECT)
    rows = strict_rows(out, "agent lookup")
    for r in rows:  # a name is printed only when this tool made it (it can be anything the hub's database holds)
        if "name" in r:
            r["name"] = safe_name(r["name"])
        try:
            r["logicalSessionId"] = session_of(r, r.get("installationId"))
        except (Exception, SystemExit):  # noqa: BLE001 - not known to be a legacy agent: never treated as one
            r["logicalSessionId"] = AMBIGUOUS_LINK
        r.pop("jobs", None)
        r["mixed"] = r.pop("otherStartJobs", None) is not False
    return rows


def legacy_agent(a: dict) -> bool:
    """Whether close may revoke this agent by ID, and wait for its teardown: no durable session is tied to it, and it is
    wholly relay-e2e-admin's. Any other one is reported, and left to the session step or to a human."""
    return not a.get("logicalSessionId") and not a.get("mixed")


def strict_rows(out: str, what: str) -> list[dict]:
    """A listing close or open relies on: a JSON list of objects, exactly. An empty or malformed answer is an ERROR,
    never "none" (every such statement coalesces to '[]', so no output at all means the read did not work)."""
    try:
        rows = json.loads(out)
    except ValueError:
        raise SystemExit(f"relay-e2e-window: the {what} answer is not JSON") from None
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise SystemExit(f"relay-e2e-window: the {what} answer is malformed")
    return rows


# What this tool's own adds are called (relay-e2e-call.py add_agent): AGENT_NAME, pw-web-sNN, a resume's pw-web-sNN-aK
NAME_RE = re.compile(r"^(?:pw-validate-1|pw-web-s0[1-4](?:-a[1-9][0-9]?)?)$")


def safe_name(n) -> str:
    """`n` when this tool generated it (NAME_RE), else `sha256:<first 12 hex>` of it, the container's format
    (relay-e2e-call.py opaque): a database name that is not ours (another account's agent) is never printed."""
    if isinstance(n, str) and NAME_RE.fullmatch(n):
        return n
    return call_tools().opaque(n if isinstance(n, str) else "")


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
    return strict_rows(out, "edited slots")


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

    def release(self, me: str) -> bool:
        """Whether it was released: False when it is no longer me's. A failure RAISES: close reports it."""
        return self.ros.lease_release(self.o, me)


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


def not_started(op: str, e: BaseException) -> tuple[int, dict]:
    """The result of a write that failed BEFORE its container was started (OpenBao, the database, the Lease, the
    deadline, no docker; Ctrl-C there too): proof that nothing was sent, so what was recorded for it can be undone. Used
    only where that is certain: call() up to its docker process, and what bound_call and admin_call do before call()."""
    log(f"{op}: nothing sent: it failed before its container started ({failure(e)})")
    return 1, {"op": op, "sent": False, "error": "it failed before the container started: nothing sent"}


def call(username: str, password: str, *op: str, timeout: float = 600, mount: str | None = None) -> tuple[int, dict]:
    """mount (download-archive only): one fresh, empty host directory, the container's only writable path (its
    OUT_DIR). On a POSIX host the container runs as this user, so the file it writes there is the caller's.
    A write op (relay-e2e-call.py WRITE_OPS) without --until is refused here, before any container starts. Of the
    container's stderr only the call script's own argument refusals are forwarded (sanitized); any other line is
    withheld and counted (a traceback could quote what the hub answered). A write whose container gave no answer about
    it (a timeout, no JSON, any failure once docker was started) says `sent: null`: not known. False is only ever
    evidence that nothing was sent. So a write always gets an answer here, except for Ctrl-C after the start."""
    write = bool(op) and op[0] in call_tools().WRITE_OPS
    if write and "--until" not in op:
        log(f"refusing, nothing sent: {op[0]} is a write and needs --until (the window's deadline)")
        return 2, {"op": op[0], "sent": False, "error": "a write needs --until: nothing sent"}
    try:
        timeout = capped(timeout)  # a close's calls end with the close (R2): never the full 600 s past its deadline
    except ToolFailed as e:
        if not write:
            raise
        return not_started(op[0], e)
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
    except FileNotFoundError as e:  # there is no docker to execute: no process was ever started
        if not write:
            raise ToolFailed(f"relay-e2e-window: docker could not start ({type(e).__name__})") from None
        return not_started(op[0], e)
    except BaseException as e:  # a timeout, Ctrl-C: the container must not outlive this call (nor write into the mount)
        try:
            kill_container(container)
        except (Exception, SystemExit) as k:
            if not write:
                raise
            log(f"the call container may still run ({failure(k)})")  # sender_may_run looks for it
        if isinstance(e, subprocess.TimeoutExpired):
            return 1, {"op": op[0], "error": f"timed out after {timeout:.0f}s", **({"sent": None} if write else {})}
        if not write or not isinstance(e, Exception):
            raise
        return 1, {"op": op[0], "sent": None, "error": f"failed ({type(e).__name__}) after docker was started"}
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
    if write:
        out.setdefault("sent", None)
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
    # Best effort: Relay's own admission refuses cleanly; this only avoids granting roles for a cluster that is visibly
    # full or not ready. Agent slots are the DEFINITION's (s01..s04; s00 is the canary slot), each enabled and not
    # draining. One of THOSE is taken when Relay counts it occupied (SLOT_HELD: slotsHeld), or else when a durable
    # session's carrier names it (carriersHeld; a Suspended carrier keeps its storage reservation, so it is held).
    env = psql("SELECT json_build_object('lifecycle', e.lifecycle, 'paused', e.paused_at IS NOT NULL, "
               "'readiness', coalesce(e.readiness, ''), 'slots', (SELECT coalesce(json_agg(json_build_object("
               "'open', s.state = 'enabled' AND NOT s.draining, 'agent', (" + SLOT_HELD + "), "
               "'carrier', EXISTS (SELECT 1 FROM cluster_sessions cs WHERE cs.tenant_id = e.tenant_id AND cs.installation_id = "
               "e.installation_id AND cs.slot = s.name AND cs.reservation_environment_id IS NOT NULL))), '[]'::json) "
               "FROM jsonb_array_elements(e.definition->'slots') d JOIN cluster_slots s ON s.tenant_id = e.tenant_id AND "
               "s.installation_id = e.installation_id AND s.name = d->>'name'))::text "
               "FROM cluster_environments e WHERE e.installation_id = :'inst'", inst=INSTALLATIONS[cluster])
    try:
        row = json.loads(env)
        free_set = [s for s in row["slots"] if s["open"]]
        by_agent = sum(1 for s in free_set if s["agent"])
        by_carrier = sum(1 for s in free_set if s["carrier"] and not s["agent"])
    except (ValueError, TypeError, KeyError):
        raise Refused(f"{cluster}'s slots could not be read") from None
    facts["installation"] = {"cluster": cluster, "lifecycle": row.get("lifecycle"), "paused": row.get("paused") is not False,
                             "readiness": row.get("readiness"), "agentSlots": len(free_set), "slotsHeld": by_agent,
                             "carriersHeld": by_carrier}
    if row.get("lifecycle") != "active" or row.get("paused") is not False or row.get("readiness") != "ready" \
            or len(free_set) <= by_agent + by_carrier:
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
    """A finite, non-negative epoch time."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")


def _nat0(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _full(rx, v) -> bool:
    return isinstance(v, str) and bool(rx.fullmatch(v))  # fullmatch: `$` alone would let a trailing newline through


def _uuid_s(v) -> bool:
    return _full(UUID_RE, v)


REQUEST_KINDS = ("suspend", "stop", "delete", "fence")  # fence: close's revoke-agent of a session's stuck worker
# reserved: persisted and (about to be) printed, never sent. uncertain: dispatched, no definite answer (it survives a
# crash: it is written BEFORE the container starts). accepted: a validated 2xx (NOT done). refused: a coded 4xx.
# settled: the outcome the database proves. lost: proven NOT applied (R5), the only other state that allows a new id.
REQUEST_STATUSES = ("reserved", "uncertain", "accepted", "refused", "settled", "lost")
OPEN_STATUSES = ("reserved", "uncertain", "accepted")
ATTEMPT_STATUSES = ("reserved", "uncertain", "accepted", "refused", "failed", "ready", "lost")
OPEN_ATTEMPT = ("reserved", "uncertain", "accepted")
SETTLED_KEPT = 64  # settled records kept per kind


# The persisted records' EXACT schemas (every key, every value's own shape, and the values that must agree): whatever
# passes is this tool's own writing, so it is safe to print and safe to re-send. Anything else fails closed, on read
# and before a write.
REQUEST_KEYS = frozenset({"kind", "operationId", "body", "holder", "createdAt", "sentCount", "status", "firstResponse",
                          "settledAt", "until", "dispatchedAt", "superseded"})
ATTEMPT_KEYS = frozenset({"n", "operationId", "name", "body", "previewSha256", "sourceWorkerId", "archiveId", "holder",
                          "status", "jobId", "workerId", "firstResponse", "until", "dispatchedAt", "predecessorWorkerId",
                          "sentCount", "superseded"})
DISPATCH_FIELDS = ("status", "sentCount", "until", "dispatchedAt")  # what a dispatch sets, and an unsent one restores
BODY_KEYS = frozenset({"operationId", "name", "channelId", "slot", "restoreFrom", "sessionId", "captureIntervalSeconds"})
RESTORE_FROM_KEYS = frozenset({"workerId", "archiveId", "sha256", "acceptedOmissions", "mode"})
SESSION_REF_RE = re.compile(rf"{UUID}/{UUID}")  # session_ref
REQUEST_KEY_RE = re.compile(rf"(suspend|stop|fence)/{UUID}/{UUID}/{UUID}/[1-9][0-9]{{0,2}}|"
                            rf"(delete)/{UUID}/{UUID}/[1-9][0-9]{{0,2}}")
PREVIEW_KEY_RE = re.compile(rf"{UUID}/{UUID}/{UUID}")
FINAL_KEYS = frozenset({"archiveId", "sourceWorkerId", "previewSha256"})
# The only first responses this tool records: a 2xx acceptance, one the database proved, a coded refusal, a start job,
# and a conclusively unsent attempt.
FIRST_RESPONSES = tuple(frozenset(k) for k in (("accepted", "status"), ("accepted", "via"), ("status", "code"),
                                               ("status", "jobId"), ("unsent",)))


def _first_ok(v) -> bool:
    """A persisted first response: exactly one of FIRST_RESPONSES, each value checked."""
    if v is None:
        return True
    checks = {"accepted": lambda x: x is True, "unsent": lambda x: x is True,
              "via": lambda x: x in ("journal", "job"), "status": lambda x: _nat0(x) and 200 <= x < 500,
              "code": lambda x: isinstance(x, str) and x in call_tools().HUB_CODES, "jobId": _uuid_s}
    return isinstance(v, dict) and frozenset(v) in FIRST_RESPONSES and all(checks[k](x) for k, x in v.items())


def _holder_ok(v) -> bool:
    return _full(HOLDER_RE, v) or _full(CLOSE_HOLDER_RE, v)


def _opt(check, v) -> bool:
    return v is None or check(v)


def _request_ok(key: str, r) -> bool:
    m = REQUEST_KEY_RE.fullmatch(key) if isinstance(key, str) else None
    return (m is not None and isinstance(r, dict) and set(r) == REQUEST_KEYS and r["kind"] == (m.group(1) or m.group(2))
            and _uuid_s(r["operationId"]) and r["body"] == {"operationId": r["operationId"]} and _holder_ok(r["holder"])
            and _num(r["createdAt"]) and _nat0(r["sentCount"]) and r["status"] in REQUEST_STATUSES
            and _first_ok(r["firstResponse"]) and _opt(_num, r["settledAt"]) and _dispatch_ok(r)
            and isinstance(r["superseded"], bool))


def _dispatch_ok(r: dict) -> bool:
    """The record was sent (sentCount) exactly when it has both times of a dispatch (an unsent one restores all of them:
    DISPATCH_FIELDS), an HTTP answer needs a dispatch, and the status has the evidence the tool writes it with. Two kinds
    of ended record were never sent: one the database alone proves (`via`: a Stop's id is derived, so a lost state file's
    Stop can be in the journal), and a Delete whose session someone else purged (supersede settles it, with no answer).
    Uncertain and `lost` are the opposite of an answer: only a record without one becomes either (proven_lost), and only a
    `lost` one lets a new id be used. An attempt alone can be lost unsent (replaced), and one that a start job reopened
    keeps its earlier first response. A reconciled settings restore proves the final value, never HTTP acceptance."""
    sent, first, request = r["sentCount"] > 0, r["firstResponse"] or {}, "kind" in r
    if not (_opt(_num, r["until"]) and _opt(_num, r["dispatchedAt"])
            and (r["until"] is not None) == (r["dispatchedAt"] is not None) == sent) or "status" in first and not sent:
        return False
    applied = "accepted" in first if request else bool(first)  # accepted; an attempt's ready and failed, which follow it
    return {"reserved": not sent and not first, "uncertain": sent and not first, "refused": "code" in first,
            "lost": not first if sent else "unsent" in first and not request,
            "reconciled": sent and not first and r.get("kind") == "session-settings-restore" and _num(r["settledAt"]),
            "settled": applied or not first and r.get("kind") == "delete"}.get(r["status"], applied)


def _body_ok(b, session: str, a: dict) -> bool:
    """A resume's stored request body: exactly what resume_body makes for attempt `a` of `session`."""
    if not (isinstance(b, dict) and set(b) == BODY_KEYS):
        return False
    rf, (lo, hi) = b["restoreFrom"], call_tools().CAPTURE_INTERVAL
    return (b["operationId"] == a["operationId"] and b["name"] == a["name"] and b["sessionId"] == session
            and _uuid_s(b["channelId"]) and _full(OWN_SLOT_RE, b["slot"])
            and _nat0(b["captureIntervalSeconds"]) and lo <= b["captureIntervalSeconds"] <= hi
            and isinstance(rf, dict) and set(rf) == RESTORE_FROM_KEYS and rf["workerId"] == a["sourceWorkerId"]
            and rf["archiveId"] == a["archiveId"] and _full(SHA256_RE, rf["sha256"])
            and _full(SHA256_RE, rf["acceptedOmissions"]) and rf["mode"] == "native")


def _attempt_ok(session: str, n: int, a) -> bool:
    return (isinstance(a, dict) and set(a) == ATTEMPT_KEYS and _nat0(a["n"]) and a["n"] == n and _uuid_s(a["operationId"])
            and _full(NAME_RE, a["name"]) and a["name"].endswith(f"-a{n}") and _full(SHA256_RE, a["previewSha256"])
            and _uuid_s(a["sourceWorkerId"]) and _uuid_s(a["archiveId"]) and _body_ok(a["body"], session, a)
            and _holder_ok(a["holder"]) and a["status"] in ATTEMPT_STATUSES and _opt(_uuid_s, a["jobId"])
            and _opt(_uuid_s, a["workerId"]) and _opt(_uuid_s, a["predecessorWorkerId"]) and _nat0(a["sentCount"])
            and _first_ok(a["firstResponse"]) and _dispatch_ok(a) and isinstance(a["superseded"], bool))


def _final_ok(v) -> bool:
    return (isinstance(v, dict) and set(v) == FINAL_KEYS and _uuid_s(v["archiveId"]) and _uuid_s(v["sourceWorkerId"])
            and _full(SHA256_RE, v["previewSha256"]))


def _v1_ok(d) -> bool:
    """The two 2a records every version has."""
    pend, prev = (d.get("pendingCaptures"), d.get("previews")) if isinstance(d, dict) else (None, None)
    return (isinstance(pend, dict) and all(_uuid_s(k) and _uuid_s(v) for k, v in pend.items())
            and isinstance(prev, dict) and all(_full(PREVIEW_KEY_RE, k) and isinstance(v, list)
                                               and all(_full(SHA256_RE, x) for x in v) for k, v in prev.items()))


def _v2_ok(d) -> bool:
    if not (_v1_ok(d) and d.get("version") == 2 and set(d) in (set(_empty_state()), set(_empty_state()) | {"pr2"})
            and ("pr2" not in d or pr2_state_ok(d["pr2"]))
            and all(isinstance(d[k], dict) for k in ("requests", "resumes", "sessionFinals", "windowSessions"))):
        return False
    return (all(_request_ok(k, v) for k, v in d["requests"].items())
            and all(_full(SESSION_REF_RE, k) and isinstance(v, dict) and set(v) == {"attempts"}
                    and isinstance(v["attempts"], list) and v["attempts"]
                    and all(_attempt_ok(k.split("/")[1], i + 1, a) for i, a in enumerate(v["attempts"]))
                    for k, v in d["resumes"].items())
            and all(_full(SESSION_REF_RE, k) and _final_ok(v) for k, v in d["sessionFinals"].items())
            and all(_holder_ok(k) and isinstance(v, list) and v and all(_uuid_s(x) for x in v)
                    for k, v in d["windowSessions"].items()))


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
    # version 1: only pendingCaptures and previews. version 2 adds the 2b records.
    v1 = _v1_ok(d) and set(d) == {"pendingCaptures", "previews"}
    if not v1 and not _v2_ok(d):
        raise SystemExit(f"relay-e2e-window: {path} is malformed: query each capture id it names with `captures`, "
                         "then fix or remove it")
    return {**_empty_state(), **d}


def update_state(fn):
    """fn(state) under the workstation lock (this command's own, or taken here), then the state written atomically (a
    temp file, then os.replace): no read-modify-write of another command can interleave and lose a record. A result
    that does not validate is never written (the file on disk stays the last valid one)."""
    with workstation_lock(STATE_LOCK_WAIT_S):
        d = read_state()
        result = fn(d)
        if not _v2_ok(d):
            raise SystemExit("relay-e2e-window: refusing to write a state record that does not validate (a bug here): "
                             "the state file is unchanged")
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
def session_ref(installation: str, session: str) -> str:
    """<installation>/<session>: what every record of a session is kept under. A session id alone is not one session: the
    hub's key is (tenant_id, id) (migrations/117:42), and this file spans every pinned installation."""
    return f"{installation}/{session}"


def request_key(kind: str, ref: str, worker_or_n, n=None) -> str:
    """<kind>/<ref>/<worker>/<n> (a Suspend, a durable Stop or a fence of that worker) and delete/<ref>/<n>, with the
    session's session_ref."""
    return f"delete/{ref}/{worker_or_n}" if kind == "delete" else f"{kind}/{ref}/{worker_or_n}/{n}"


def requests_of(ref: str, kind: str | None = None) -> dict:
    """The persisted requests of one logical session (keys, records): a Suspend and a durable Stop each have their own
    chain (suspend/ and stop/): they are different endpoints with different derived ids."""
    return {k: v for k, v in read_state()["requests"].items()
            if k.startswith(tuple(f"{p}/{ref}/" for p in (REQUEST_KINDS if kind is None else (kind,))))}


def request_reserve(key: str, kind: str, op_id: str, holder: str) -> dict:
    """Reserve a request record (status reserved, never sent). An existing key is never replaced."""
    rec = {"kind": kind, "operationId": op_id, "body": {"operationId": op_id}, "holder": holder,
           "createdAt": time.time(), "sentCount": 0, "status": "reserved", "firstResponse": None, "settledAt": None,
           "until": None, "dispatchedAt": None, "superseded": False}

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
        done = sorted((k for k, v in d["requests"].items() if v["kind"] == kind and v["status"] not in OPEN_STATUSES),
                      key=lambda k: d["requests"][k]["createdAt"])
        for k in done[:-SETTLED_KEPT]:
            del d["requests"][k]


def resume_attempts(ref: str) -> list[dict]:
    return read_state()["resumes"].get(ref, {}).get("attempts", [])


def attempt_add(ref: str, rec: dict) -> None:
    def add(d):
        a = d["resumes"].setdefault(ref, {"attempts": []})["attempts"]
        if rec["n"] != len(a) + 1:
            raise SystemExit("relay-e2e-window: resume attempt numbers are sequential")
        a.append(rec)
    update_state(add)


def attempt_update(ref: str, n: int, **fields) -> dict:
    def upd(d):
        a = d["resumes"][ref]["attempts"][n - 1]
        if a.get("firstResponse") is not None:
            fields.pop("firstResponse", None)
        a.update(fields)
        return dict(a)
    return update_state(upd)


def attempt_drop(ref: str, n: int) -> None:
    """Drop a never-sent reserved LAST attempt (its line could not be printed)."""
    def drop(d):
        a = d["resumes"].get(ref, {}).get("attempts", [])
        if len(a) == n and a[-1]["status"] == "reserved":
            a.pop()
            if not a:
                del d["resumes"][ref]
    update_state(drop)


def supersede(ref: str) -> None:
    """The database shows the session purged: its open Delete is settled, and every other request or attempt of it that
    is still open is marked superseded. That says only that nothing can come of it any more; its own status (an
    uncertain one included) is left as it was."""
    def mark(d):
        for k, r in d["requests"].items():
            if k.split("/", 1)[1].startswith(ref + "/") and r["status"] in OPEN_STATUSES:
                if r["kind"] == "delete":
                    r.update(status="settled", settledAt=time.time())
                else:
                    r["superseded"] = True
        for a in d["resumes"].get(ref, {}).get("attempts", []):
            if a["status"] in OPEN_ATTEMPT:
                a["superseded"] = True
    d = read_state()
    if requests_of(ref) or d["resumes"].get(ref):
        update_state(mark)


def record_final(ref: str, archive: str, source: str, digest: str) -> None:
    update_state(lambda d: d["sessionFinals"].__setitem__(
        ref, {"archiveId": archive, "sourceWorkerId": source, "previewSha256": digest}))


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
    try:  # a leftover durable session of an earlier window (on ANY pinned installation, as for its agents)
        found = enumerate_sessions({v: k for k, v in INSTALLATIONS.items()})
    except (Exception, SystemExit) as e:  # noqa: BLE001 - cannot tell: do not open
        log(f"refusing: cannot read the durable sessions ({failure(e)})")
        return 2
    left = found["owned"]
    if found["problems"]:  # a mixed, unresolvable or unreadable session is not an empty enumeration
        log(f"refusing: {len(found['problems'])} durable session(s) could not be classified "
            f"({', '.join(sorted({p['why'] for p in found['problems']}))}): `status` lists them")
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
CLOSE_FINAL_S = 60  # the close's work steps stop this long before its end: the admin revoke and the SSO logout need it
CLOSE_RELEASE_GRACE_S = 30  # the Lease's release, after every step: its own limit, even when the close's end has passed


def enumerate_sessions(names: dict) -> dict:
    """R7, job-first, complete: {"owned": [...], "problems": [...]} for every pinned installation (names maps
    installation -> cluster), from ONE statement per installation. The admin's jobs and the admin's workers name
    sessions independently. The FULL purge predicate (purge_why_not, the ledgers included) is the only thing that
    excludes a session: no state value and no cheap flag does, so a Deleted session that still has a pin, a restore, a
    repository or a reservation is listed. Of the sessions with anything left, one wholly the admin's is `owned`. One
    that a start job the admin CREATED names, or its worker does, but that is not wholly its own (mixed; unapproved: the
    admin did not approve such a job), or that has no session row there (unresolvable), and an installation that cannot be
    read, are PROBLEMS: reported, never silently dropped, and the caller never reports success over one. Another account's
    sessions are neither, even when the admin approved a job of theirs."""
    t, owned, problems = call_tools(), [], []
    for inst, cluster in names.items():
        def problem(sid, why, inst=inst, cluster=cluster):
            problems.append({"cluster": cluster, "installation": inst, "sessionId": sid, "why": why})
        try:
            d = candidates_full(inst)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            log(f"{cluster}: the session enumeration failed ({failure(e)})")
            problem(None, "enumeration-failed")
            continue
        for r in d["rows"]:
            if not candidate_why_not(r):
                continue
            if owned_class(r, inst)[0]:
                owned.append({"cluster": cluster, "installation": inst, "sessionId": r["sessionId"],
                              "state": _enum_or_unknown(r.get("state"), t.LOGICAL_SESSION_STATES),
                              "slot": t._slot(r.get("slot"))})
            elif r["actorJobs"] or r["adminWorkers"]:
                problem(r["sessionId"], "admin-not-unique" if r["adminUsers"] != 1 else
                        "unapproved" if r["actorJobs"] > r["myJobs"] else "mixed")
        for o in d["orphans"]:
            problem(_id(o), "unresolvable")
    return {"owned": owned, "problems": problems}


def held_session_slots(names: dict) -> set:
    """(cluster, slot) of every session, of ANY account, that may still hold its slot's carrier: no reset there."""
    held = set()
    for inst, cluster in names.items():
        held |= {(cluster, r.get("slot")) for r in candidates_full(inst)["rows"] if r.get("unsettled") is not False}
    return held


def _snap_or_none(sid: str, inst: str) -> dict | None:
    try:
        return session_snapshot(sid, inst)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - a failed read confirms nothing
        log(f"database read failed ({failure(e)})")
        return None


def release_own_pins(names: dict, still, end: float, call_fn) -> dict:
    """R1, opt-in (`close --release-own-manual-pins`): release the MANUAL pins relay-e2e-admin made on archives whose
    worker (or whole session) is wholly the admin's. The listing's `owned` only filters: immediately before each release
    the pin must still be exactly what was listed, and then pass whole_session_refusal, the very rule `unpin` applies.
    A pin of any other kind, another account's, or on a mixed session is never released. An installation whose pins
    cannot be listed is a failure (reported), and never stops the rest: the session Deletes come right after."""
    until = int(end - CLOSE_UNTIL_MARGIN_S)
    res: dict = {"released": [], "skipped": [], "failed": []}
    for inst, cluster in names.items():
        try:
            pins = own_manual_pins(inst)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            log(f"{cluster}: the manual pin listing failed ({failure(e)})")
            res["failed"].append({"pinId": None, "archiveId": None, "workerId": None, "sessionId": None,
                                  "cluster": cluster, "why": "pin-listing-failed"})
            continue
        for p in pins:
            ident = dict({k: _id(p.get(k)) for k in ("pinId", "archiveId", "workerId", "sessionId")}, cluster=cluster)
            if p.get("owned") is not True or p.get("installationId") != inst:
                res["skipped"].append(dict(ident, why="not wholly the admin's"))
                continue
            if not still() or time.time() >= until:
                res["failed"].append(dict(ident, why="the close is ending"))
                continue
            stopped = []

            def recheck(p=p, win=Window("", cluster, inst, end), stopped=stopped) -> str | None:
                """After the credentials, right before the write (admin_call)."""
                cur = next((x for x in own_manual_pins(win.installation) if x.get("pinId") == p.get("pinId")), None)
                if cur is None or cur.get("owned") is not True or any(
                        cur.get(k) != p.get(k) for k in ("archiveId", "workerId", "sessionId", "installationId")):
                    stopped.append("changed or released since listed")
                else:
                    why = whole_session_refusal(win, str(p["workerId"]), str(p["archiveId"]), str(p["pinId"]))
                    stopped.extend(["not this tool's now: " + why] if why else [])
                return stopped[0] if stopped else None
            try:
                rc, out = call_fn("unpin", cluster, str(p["workerId"]), str(p["archiveId"]), str(p["pinId"]),
                                  "--until", str(until), recheck=recheck)
            except (Exception, SystemExit) as e:  # noqa: BLE001 - the other pins, and the session Deletes, go on
                log(f"{cluster}: the manual pin was not released ({failure(e)})")
                res["failed"].append(dict(ident, why="pin-release-failed"))
                continue
            if stopped:
                res["skipped"].append(dict(ident, why=stopped[0]))
            elif out.get("sent") is False:
                res["failed"].append(dict(ident, rc=rc, why="pin-release-not-sent"))
            else:
                (res["released"] if rc in (0, 4) else res["failed"]).append(dict(ident, rc=rc))
    return res


def close_request(kind: str, ref: str, worker: str | None, args: tuple, snap: dict, holder: str, write,
                  until: int) -> tuple[dict, bool]:
    """close's Delete of one session (its session_ref), or the fence of its stuck `worker`: (the record, whether this
    call decided it). An open record is resolved first and its SAME id re-sent (R5), but not while its earlier sender may
    still run (sender_may_run): then nothing is sent and the caller comes back at its next poll. The send is one persisted
    dispatch (send_request)."""
    key = rec = None
    open_ = [kv for kv in request_chain(ref, kind, worker) if kv[1]["status"] in OPEN_STATUSES]
    if open_:
        key, rec = open_[-1]
        rec = resolve_request(key, rec, snap)
        if rec["status"] == "lost":
            key = rec = None
    if rec is None:
        key, rec = new_request(ref, kind, worker, holder)
    if rec["status"] == "uncertain" and sender_may_run(rec):
        return request_view(key, rec), False
    if rec["status"] in ("reserved", "uncertain"):
        rec, _, _ = send_request(key, rec, ref.split("/")[1], lambda op: (*args, "--operation-id", op), write, until,
                                 must_print=False)
    return request_view(key, rec), True


class SessionCloser:
    """close's session step, in two phases so that the legacy cleanup runs between them. dispatch() enumerates and
    sends each owned session's Delete FIRST, before anything else can use up the close's time. finish() polls the purge
    predicate, then ENUMERATES AGAIN before anything is declared done: a session admitted late (a job that committed
    after the first scan) is dispatched and polled too, and a close with no time left for that rescan says so.
    Each session is re-validated in one snapshot right before its write. A Resuming one is given RESUME_SETTLE_S to
    settle, then is FENCED (revoke-agent on its current worker: the hub returns it to Suspended/resume_failed, where it
    accepts a Delete), then deleted. Nothing is forced. A Delete is dispatched once per state, a fence once per stuck
    worker, each a persisted record: a poll never sends either again. Before each write: the Lease, the absolute deadline and the
    admin's role (ready); then call_fn takes the credentials, reads the session once more (recheck: ownership and
    state), checks the Lease, and starts the container. What remains is bound_call's gap. One session's failure never
    stops the others."""

    def __init__(self, names: dict, still, end: float, call_fn, holder: str, prepare):
        self.names, self.still, self.call_fn, self.holder, self.prepare = names, still, call_fn, holder, prepare
        self.until = int(end - CLOSE_UNTIL_MARGIN_S)
        self.poll_end = end - CLOSE_RESERVE_S
        self.ent: dict[str, dict] = {}  # by session_ref: a session id alone can exist on two installations
        self.problems: list[dict] = []

    def ready(self) -> bool:
        """Before a session's write is even recorded: the Lease, the deadline, and the admin's role (prepare, which
        checks the Lease itself right before its grant). False or a failure here leaves the session to the next poll."""
        if not self.still() or time.time() >= self.until:
            return False
        self.prepare()
        return True

    def write(self, args, recheck):
        if not self.still() or time.time() >= self.until:
            return 7, {"sent": False, "error": "the close is ending: nothing sent"}
        return self.call_fn(*args, "--until", str(self.until), recheck=recheck)

    def recheck(self, e: dict, allowed) -> str | None:
        """After the credentials, right before the write (admin_call): the session is still wholly the admin's and still
        in a state this write is for. If not, nothing is sent, and the next poll decides anew from what it finds."""
        snap = _snap_or_none(e["sessionId"], e["installation"])
        why = own_refusal(snap, e["installation"]) or (None if allowed(snap["session"]) else "the session moved on")
        if why:
            e["triedState"] = e["triedFence"] = None
        return why

    def scan(self) -> bool:
        """Enumerate: the owned sessions not seen yet join, and the problems are the latest ones. True when any joined."""
        res = enumerate_sessions(self.names)
        self.problems = list(res["problems"])
        new = [s for s in res["owned"] if session_ref(s["installation"], s["sessionId"]) not in self.ent]
        for s in new:
            self.ent[session_ref(s["installation"], s["sessionId"])] = {
                "sessionId": s["sessionId"], "cluster": s["cluster"], "installation": s["installation"],
                "state": s["state"], "purged": False, "fenced": False, "skipped": None, "error": None, "delete": None,
                "fence": None, "blockers": [], "resumingSince": None, "triedState": None, "triedFence": None}
        return bool(new)

    def dispatch(self) -> None:
        self.scan()
        self.sweep()

    def open_entries(self) -> list[dict]:
        return [e for e in self.ent.values() if not (e["purged"] or e["skipped"])]

    def finish(self) -> dict:
        rescanned = False
        while time.time() < self.poll_end and self.still():
            if self.open_entries():
                nap(SESSION_POLL_S)
                self.sweep()
                continue
            new = self.scan()
            if not new:
                rescanned = True
                break
            self.sweep()
        if not rescanned and not self.problems:
            # Out of time (or of the Lease) before the closing rescan: "nothing left" was never established.
            self.problems = [{"cluster": None, "installation": None, "sessionId": None, "why": "not-rescanned"}]
        left = [e for e in self.ent.values() if not e["purged"]]
        shown = ("sessionId", "cluster", "state", "purged", "fenced", "skipped", "error", "delete", "fence", "blockers")
        return {"sessions": [{k: e[k] for k in shown} for e in self.ent.values()],
                "notPurged": [e["sessionId"] for e in left],
                "fencedNotPurged": [e["sessionId"] for e in left if e["fenced"]], "problems": self.problems}

    def sweep(self) -> None:
        for e in self.open_entries():
            try:
                self.one(e)
                e["error"] = None
            except (Exception, SystemExit) as x:  # noqa: BLE001 - this session stays open; the others go on
                log(f"session {e['sessionId']}: {failure(x)}")
                e["error"] = type(x).__name__

    def one(self, e: dict) -> None:
        sid, inst = e["sessionId"], e["installation"]
        ref, snap = session_ref(inst, sid), _snap_or_none(sid, inst)
        if snap is None:
            return
        why = own_refusal(snap, inst)
        if why:  # and nothing of it is reported any more, not even what an earlier poll read
            e.update(skipped="not this tool's now: " + why, state=None, blockers=[])
            return
        st = snap["session"].get("state")
        e["state"] = _enum_or_unknown(st, call_tools().LOGICAL_SESSION_STATES)
        e["blockers"] = blockers(snap)
        if not purge_why_not(snap):
            e["purged"] = True
            supersede(ref)
            return
        if st == "resuming":
            e["triedState"] = None  # it moved: whatever state it settles in is dispatched anew
            e["resumingSince"] = e["resumingSince"] or time.time()
            wk = snap["session"].get("currentWorkerId")
            if time.time() - e["resumingSince"] < RESUME_SETTLE_S or e["triedFence"] == wk or not _uuid_s(wk) \
                    or not any(w.get("id") == wk for w in snap.get("workers") or []) or not self.ready():
                return
            e["triedFence"] = wk  # one per stuck worker per close, whatever came of it, as with the Delete below
            e["fence"], decided = close_request(
                "fence", ref, wk, ("revoke-agent", e["cluster"], wk), snap, self.holder, lambda args: self.write(
                    args, lambda: self.recheck(e, lambda s: (s.get("state"), s.get("currentWorkerId")) == ("resuming", wk))),
                self.until)
            e["fenced"] = e["fence"]["status"] == "accepted"
            if not decided:
                e["triedFence"] = None
            return
        if st in ("deleting", "deleted") or e["triedState"] == st:
            return  # one dispatch per state per close: a poll never re-sends an uncertain id every few seconds
        if not self.ready():
            return
        e["triedState"] = st
        e["delete"], decided = close_request(
            "delete", ref, None, ("session-action", e["cluster"], sid, "--action", "delete"), snap, self.holder,
            lambda args: self.write(args, lambda: self.recheck(
                e, lambda s: s.get("state") not in ("resuming", "deleting", "deleted"))), self.until)
        if not decided:
            e["triedState"] = None


@locked(lambda: LOCK_WAIT_S)
def close_window(lease: "Lease | None" = None, adopt: str | None = None, release_pins: bool = False) -> int:
    """Every step runs even when an earlier one fails, and each grant or revoke first re-checks that this close
    still holds the Lease. Order: the tester, the durable sessions' Deletes, the legacy agents (by ID), the sessions'
    purge (with a rescan), the slots, the admin last, Keycloak SSO, the Lease: all under ONE absolute deadline, the
    Lease's end. It first waits (at most LOCK_WAIT_S) for any other command of this tool to finish, then (at most
    CALL_DRAIN_S) for any call container a killed command left, and stops the rest: none runs while it takes the Lease.
    If docker cannot list or stop them, close goes on (its revokes end their authority) and exits 1 at least. A holder
    of another workstation (or an untagged one), live or expired, is refused (rc 7) before anything, and again on the
    read before the take: nothing is taken, nothing revoked; the emergency `revoke` stays the path that needs no
    Lease."""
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
    with deadline(end):  # R2: from here to the Lease's release, nothing runs or sleeps past the Lease's own end
        return _close_held(lease, me, end, 0 if drained else 1, release_pins)


def _close_held(lease: Lease, me: str, end: float, rc: int, release_pins: bool) -> int:
    """close_window's steps, once it holds the Lease (as `me`, until `end`), then the Lease's release. The report is
    printed WHATEVER happens, with what is known so far: it names what the close leaves behind. The release has a short
    limit of its own, because the steps may use all the time there is; the Lease is past its end then, and the release
    is conditional on still being its holder."""
    report: dict = {"holder": me, "leaseReleased": False}
    try:
        rc = _close_steps(lease, me, end, rc, release_pins, report)
        try:
            with deadline(time.time() + CLOSE_RELEASE_GRACE_S):
                report["leaseReleased"] = lease.release(me) is True
        except (Exception, SystemExit) as e:  # noqa: BLE001 - reported, and it expires on its own
            log(f"the Lease release failed ({failure(e)}); it expires on its own")
        if not report["leaseReleased"]:
            rc = rc or 1
    except BaseException as e:  # noqa: BLE001 - Ctrl-C between two steps, or a bug: the report says it is not complete
        report["aborted"] = type(e).__name__
        raise
    finally:
        emit(report)
        if rc == 3 or "aborted" in report and report.get("admin") != REVOKED:
            log("REVOKE NOT CONFIRMED: run `relay-e2e-window.py revoke` NOW")
    return rc


def _close_steps(lease: Lease, me: str, end: float, rc: int, release_pins: bool, report: dict) -> int:
    """Every step of a close, all under the deadline `end`; each writes what it found into `report` at once."""
    work_end = end - CLOSE_FINAL_S  # R2: the work steps end here; the revokes keep the rest of the close
    until_close = int(end - CLOSE_UNTIL_MARGIN_S)  # R2: and every write carries this --until
    names = {v: k for k, v in INSTALLATIONS.items()}

    def still() -> bool:
        return lease.mine(me)

    def own_lease() -> None:
        if not still():
            raise SystemExit("the Lease is no longer this close's")

    def step(name, fn, limit=None):
        """One step under ONE absolute deadline (every subprocess and sleep inside is capped at it): the work steps at
        work_end, the revokes (limit=end) at the close's end."""
        nonlocal rc
        if not still():
            log(f"{name}: skipped, the Lease is no longer this close's (its successor owns the roles)")
            rc = 7 if rc != 3 else rc
            return None
        try:
            with deadline(work_end if limit is None else limit):
                return fn()
        except BaseException as e:  # noqa: BLE001 - report it and go on to the next step
            log(f"{name} failed: {failure(e)}")
            rc = rc or 1
            return None

    def ensure_admin():
        """The admin role for a write of this close: the Lease is checked immediately before the grant."""
        if role_of(ADMIN_SUBJECT) != "admin":
            own_lease()
            grant(ADMIN_SUBJECT, ADMIN_NAME, "admin")

    def admin_call(*args, recheck):
        """One write as the admin, in bound_call's order: the credentials, the recheck of what is written to, the Lease,
        the container. Nothing slow stands between the last two reads and its start; its own sign-in does come after. As
        there, a failure before call() is an answer (not_started), never an exception."""
        c = None
        try:
            try:
                c = admin_creds()
                why = recheck()
                if why:
                    log(f"{args[0]}: nothing sent: {why}")
                    return 2, {"op": args[0], "sent": False, "error": "it changed since it was first read: nothing sent"}
                if not still():
                    return 7, {"op": args[0], "sent": False, "error": "the Lease is no longer this close's: nothing sent"}
            except BaseException as e:  # noqa: BLE001 - whatever it was, call() was not reached
                return not_started(args[0], e)
            return call(c["username"], c["password"], *args, timeout=SEND_TIMEOUT_S)
        finally:
            c = None

    # 1. the tester first: its browser sessions die with its role
    report["tester"] = step("tester revoke", lambda: revoke(TESTER_SUBJECT), limit=end)
    if report["tester"] != REVOKED and rc != 7:
        rc = 3
    # 1b. durable sessions FIRST (v0.25): their Deletes are dispatched before any legacy cleanup can use up the close's
    #     time. Only the pins the operator asked to release go before them (a pin blocks the purge), each behind its own
    #     Lease check; a pin that cannot be listed or released never holds the Deletes up.
    closer = SessionCloser(names, still, end, admin_call, me, ensure_admin)
    pins = {"released": None}

    def sessions_dispatch():
        nonlocal rc
        if release_pins:
            try:
                ensure_admin()
                pins["released"] = release_own_pins(names, still, end, admin_call)
            except (Exception, SystemExit) as e:  # noqa: BLE001
                log(f"the manual pin release failed: {failure(e)}")
            if pins["released"] is None or pins["released"]["failed"]:
                rc = rc or 1
        closer.dispatch()
        return True
    step("session dispatch", sessions_dispatch)
    # 2. every agent relay-e2e-admin added that is not fully deleted, by ID. A durable session's workers are NOT here,
    #    nor one whose linkage is ambiguous: revoking one only withdraws its grant (lifecycle.ts:645-665); the session step
    #    below ends them by Delete. Nor is an agent another account's start job names too (legacy_agent): `stop` and
    #    `remove` refuse it as well. 2c reports what that leaves.
    all_agents = step("agent lookup", undone_agents)
    agents = [a for a in all_agents if legacy_agent(a)] if all_agents is not None else None
    report["agentsBefore"] = agents
    report["durableWorkersNotRevoked"] = len(all_agents) - len(agents) if all_agents is not None else None
    if agents and any(not a.get("removed") for a in agents):
        def revoke_live():
            nonlocal rc
            ensure_admin()
            c = admin_creds()
            for a in agents:
                if a.get("removed"):
                    continue  # removal already queued: only wait for it below
                cluster = names.get(a.get("installationId"))
                if cluster is None:  # never: open adds only on a pinned cluster; refuse rather than guess
                    log(f"agent {a['workerId']} is on an unpinned installation; not touching it")
                    rc = rc or 1
                    continue
                own_lease()
                arc, out = call(c["username"], c["password"], "revoke-agent", cluster, a["workerId"],
                                "--operation-id", str(uuid.uuid5(NS, a["workerId"] + "/revoke")),
                                "--until", str(until_close))
                report.setdefault("revoked", []).append(out)
                if arc != 0:
                    rc = rc or 1
        step("agent revoke", revoke_live)
    if agents:
        def wait_deleted():
            wait_end = min(time.time() + TEARDOWN_WAIT_S, end - CLOSE_RESERVE_S)  # never past the close's own end

            def legacy():
                return [a for a in undone_agents() if legacy_agent(a)]
            left = legacy()
            while left and time.time() < wait_end and still():
                nap(min(10, wait_end - time.time()))
                left = legacy()
            return left
        report["agentsAfter"] = step("teardown wait", wait_deleted)
    else:
        report["agentsAfter"] = agents
    if report["agentsAfter"] != []:
        rc = rc or 1
        log("agents not fully deleted yet: run `close` again (revoking the admin below still withdraws their "
            "authority; Relay finishes the teardown on its own)")
    # 2b. the sessions' poll, then a rescan for late admissions (or the first scan, when the dispatch step failed)
    #     before anything is declared done.
    def sessions_finish():
        nonlocal rc
        info = dict(closer.finish(), owned=len(closer.ent), pins=pins["released"])
        if info["notPurged"] or info["problems"]:
            rc = rc or 1
            log(f"{len(info['notPurged'])} durable session(s) are NOT purged (sessions.notPurged) and "
                f"{len(info['problems'])} problem(s) are listed (sessions.problems): run `close` again (a Delete the hub "
                "already accepted continues on its own)")
        return info
    report["sessions"] = step("session step", sessions_finish)
    if report["sessions"] is None:  # neither phase answered: the sessions are unknown, never "none"
        rc = rc or 1
    # 2c. read only: a worker that step 2 left to the session step and that is still not deleted. A purge ends the workers
    #     whose own row names the session; one that only a start job ties to it, or an ambiguous one, stays for a human.
    #     Not read when step 2 saw no such worker and no session is ours: an enumeration problem is exit 1 by itself.
    if all_agents is not None and len(all_agents) == len(agents) and not closer.ent:
        report["durableWorkersLeft"] = []
    else:
        report["durableWorkersLeft"] = step("durable worker check",
                                            lambda: [a for a in undone_agents() if not legacy_agent(a)])
    if report["durableWorkersLeft"] != []:
        rc = rc or 1
        log("workers tied to a durable session (or ambiguous), or named by another account's start job too, are not fully "
            "deleted (durableWorkersLeft): `close` never revokes them by the legacy path; run `close` again once their "
            "session is purged, or look at them by hand")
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
        ensure_admin()
        c = admin_creds()
        done = []
        held = held_session_slots(names)  # a slot whose session still holds its carrier is not reset
        for cluster in sorted(edited):
            own_lease()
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
                ensure_admin()
                own_lease()  # right before the write: after the role, not before it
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
    # A remaining pin, or a listing that failed, is exit 1 at least: it is a thing the window leaves behind.
    try:
        with deadline(work_end):
            report["manualPinsHeld"] = admin_manual_pins()
        if report["manualPinsHeld"]:
            rc = rc or 1
            log(f"{len(report['manualPinsHeld'])} manual pin(s) relay-e2e-admin made are still held (manualPinsHeld): "
                "release each with `unpin WORKER ARCHIVE PIN` in a window, or keep it on purpose")
    except BaseException as e:  # noqa: BLE001 - a listing must not stop the revokes
        report["manualPinsHeld"] = None
        rc = rc or 1
        log(f"manual pin listing failed: {type(e).__name__}")
    # 4. the admin last: nothing it approved may outlive the window
    # Continue revokes over leftovers, as for manual pins; keep originals for recovery in a later window.
    try:
        report["sessionSettingsLeft"] = [dict(window=h, **s) for h, s in pr2_state()["settings"].items() if s["dirty"]]
        if report["sessionSettingsLeft"]:
            rc = rc or 1
            log("UNRESTORED SESSION SETTINGS: restore the recorded originals in a window; close leaves them recorded")
    except (Exception, SystemExit) as e:
        report["sessionSettingsLeft"] = None
        rc = rc or 1
        log(f"cannot check settings leftovers ({failure(e)})")
    report["admin"] = step("admin revoke", lambda: revoke(ADMIN_SUBJECT), limit=end)
    if report["admin"] != REVOKED and rc != 7:
        rc = 3
    for uid in (ADMIN_UID, TESTER_UID):
        step("Keycloak logout", lambda uid=uid: end_sso(uid), limit=end)
    # 5. read only, once the admin's role is gone: an Add interrupted earlier could still commit a session after the last
    #    rescan. Every admin transaction holds its membership row until it commits (authorized-transaction.ts:24-68), so
    #    the confirmed revoke waited for it, and none can start now: what this enumeration finds is all there is. It can
    #    only be reported (the next close deletes it).
    if report["admin"] == REVOKED:
        found = step("final enumeration", lambda: enumerate_sessions(names), limit=end)
        report["sessionsAfterRevoke"] = found
        if found is None:
            rc = rc or 1
        elif found["owned"] or found["problems"]:
            rc = rc or 1
            log(f"after the admin's revoke: {len(found['owned'])} durable session(s) are not purged "
                f"({', '.join(s['sessionId'] for s in found['owned'])}) and {len(found['problems'])} problem(s) remain "
                "(sessionsAfterRevoke): run `close` again")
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
        if write and window_end() is None:  # the Lease again, right before the container starts
            return 7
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


def bound_call(win: Window, *op: str, write: bool = False, recheck=None, timeout: float = 600) -> tuple[int, dict]:
    """One relay-e2e-call.py op on the window's installation. A write is started only when still_bound holds right
    before the container starts (after OpenBao), and carries --until = the window's deadline (never past the Lease's
    expiry) less WRITE_MARGIN_S: the container sends nothing at or after it, the check immediately before its HTTP
    write. A takeover cannot come between (the caller holds the workstation lock, and only this tool takes the Lease
    from a window); an expiry is what --until covers.
    recheck() -> why not, or None: the ownership, state and bindings the write relies on, read AFTER the credentials and
    right before the Lease check, with nothing slow after it on this host. A gap REMAINS between that read and the hub's
    own check: the container starts and signs in first (seconds; at most `timeout`). Another administrator can change the
    object in it, and the hub checks only what its own handler checks. This tool does not lock other administrators out.
    A write never raises before its container starts: any failure there is an answer (`sent: false`, not_started)."""
    c = None
    try:
        try:
            c = admin_creds()
            if write:
                until = int(win.deadline - WRITE_MARGIN_S)
                why = recheck() if recheck is not None else None
                if why:
                    log(f"refusing, nothing sent: {why}")
                    return 2, {"op": op[0], "sent": False, "error": "it changed since it was first read: nothing sent"}
                if not still_bound(win):
                    log("refusing, nothing sent: the Lease is no longer this window's (taken over, or expired)")
                    return 7, {"op": op[0], "sent": False, "error": "the Lease is no longer this window's: nothing sent"}
                if time.time() >= until:
                    log(f"refusing, nothing sent: less than {WRITE_MARGIN_S} s left in the window")
                    return 7, {"op": op[0], "sent": False, "error": "the window is ending: nothing sent"}
                op = (*op, "--until", str(until))
        except BaseException as e:  # noqa: BLE001 - whatever it was, call() was not reached
            if not write:
                raise
            return not_started(op[0], e)
        return call(c["username"], c["password"], *op, timeout=timeout)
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
        "'otherStartJobs', " + OTHER_START_JOBS + ", "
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
    """Every manual pin relay-e2e-admin made that is still held, with the session it blocks, if any (close lists them;
    without --release-own-manual-pins it never releases one). An answer that is not a list is an error, never "none"."""
    rows = strict_rows(psql(
        "WITH a AS (SELECT id::text AS id FROM users WHERE subject=:'subject') "
        "SELECT coalesce((SELECT json_agg(json_build_object('pinId', p.id, 'archiveId', p.archive_id, "
        "'workerId', r.worker_id, 'installationId', r.installation_id, 'sessionId', w.logical_session_id) "
        "ORDER BY p.created_at, p.id) "
        "FROM agent_archive_pins p JOIN agent_archives r ON r.tenant_id = p.tenant_id AND r.id = p.archive_id "
        "LEFT JOIN workers w ON w.tenant_id = r.tenant_id AND w.id = r.worker_id "
        "WHERE p.kind = 'manual' AND p.released_at IS NULL AND p.created_by IN (SELECT id FROM a))::text, '[]')",
        subject=ADMIN_SUBJECT), "manual pin")
    return [{k: _id(r.get(k)) for k in ("pinId", "archiveId", "workerId", "installationId", "sessionId")} for r in rows]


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
    # The linkage as the database has it once the hub answered with a job (running or not). It is always there: a null
    # logicalSessionId WITH the job's own row is the sessions switch OFF's evidence; linkageRead false means not known.
    out.update(request={"operationId": op_id, "body": out.pop("sentBody", None)}, linkageRead=False, **linkage_view(None))
    wid = out["job"].get("workerId") if isinstance(out.get("job"), dict) else None
    if _uuid_s(wid):
        try:
            link = worker_link(win.installation, wid)
            out.update(linkageRead=link is not None, **linkage_view(link))
            if out["logicalSessionId"]:
                window_session_add(win.holder, out["logicalSessionId"])
        except (Exception, SystemExit) as e:  # noqa: BLE001 - the agent was added; close finds it by the database
            log(f"could not read the new worker's linkage ({failure(e)}); close finds sessions by the database")
    emit(out)
    return rc


def linkage_view(link: dict | None) -> dict:
    """A worker's session linkage, checked (READ_SQL worker_link): its logical session (null: none), each of its start
    jobs with the session THAT names, and how many session runs it has."""
    link = link or {}
    jobs = link.get("jobs")
    return {"logicalSessionId": _id(link.get("logicalSessionId")),
            "jobLinkage": [{"jobId": _id(j.get("id")), "state": _enum_or_unknown(j.get("state"), JOB_STATES),
                            "logicalSessionId": _id(j.get("sessionId"))} for j in jobs if isinstance(j, dict)]
            if isinstance(jobs, list) else None,
            "runCount": call_tools()._nat(link.get("runs"))}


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
    op_id = str(uuid.uuid5(NS, stop_seed(win.holder, cluster, worker)))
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
        record_final(session_ref(win.installation, sid), archive, worker, sha)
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


def whole_session_refusal(win: Window, worker: str, archive: str, pin: str | None = None) -> str | None:
    """The ONE rule of every pin and unpin, read after the credentials and right before the write: the recheck of `pin`
    and `unpin`, and of each pin `close` releases. The worker, the archive and the pin are this tool's (owned_row,
    archive_row, pin_refusal). And when the worker belongs to a durable session, the WHOLE session is: ONE snapshot, the
    last read, shows every worker and job of it the admin's, the worker and the archive among the session's own (one that
    only a start job ties to the session is not), and (for an unpin) the pin a manual, unreleased pin of the admin's on
    exactly that archive."""
    try:
        why = owned_row(worker, win)[0] or archive_row(archive, worker, win)[0]
        if why is None and pin is not None:
            why, r = pin_refusal(pin, worker, archive, win)
            why = why or ("the pin is released already" if r.get("released") is True else None)
        sid = None if why else session_link(worker, win.installation)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return f"the worker, its session, the archive or the pin could not be read again ({failure(e)})"
    if why or sid is None:
        return why
    why, snap = own_session(sid, win)
    if why:
        return f"the worker's session is not wholly relay-e2e-admin's: {why}"
    if not any(w.get("id") == worker for w in snap.get("workers") or []):
        return "the worker is not a worker of that session"
    if not any(x.get("id") == archive and x.get("workerId") == worker for x in snap.get("archives") or []):
        return "the archive is not one of that worker's archives in that session"
    if pin is not None:
        p = next((x for x in snap.get("pins") or [] if x.get("id") == pin), None)
        if p is None or p.get("archiveId") != archive or p.get("kind") != "manual" or p.get("ours") is not True \
                or p.get("released") is not False:
            return "the pin is not an unreleased manual pin of the admin's on that archive in that session"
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
    rc, out = bound_call(win, "pin", win.cluster, worker, archive, write=True,
                         recheck=lambda: whole_session_refusal(win, worker, archive))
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
    rc, out = bound_call(win, "unpin", win.cluster, worker, archive, pin, write=True,
                         recheck=lambda: whole_session_refusal(win, worker, archive, pin))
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
        result.update(request={"operationId": op_id, "body": {"operationId": op_id}}, sent=out.get("sent"), call=out,
                      done=False, refusedCode=_hub_code(out))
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
RESUME_SETTLE_S = 300  # close: how long a Resuming session may take to settle before it is fenced (Delete takes any other)
CLOSE_RESERVE_S = 180  # close keeps this much of its Lease for the slot reset, the pin listing and the admin revoke
LOST_AFTER_S = 120  # an uncertain request is `lost` only this long after its --until (R5)
SEND_TIMEOUT_S = 180  # a session request's (or resume's) container: killed after this (sign-in, one preview, one POST)
HTTP_TIMEOUT_S = 30  # relay-admin-call.py Client: how long its one POST can still be on its way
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


def _made(j: str) -> str:
    """relay-e2e-admin created the start job `j`, whoever approved it: to FIND what a window may have left behind, never
    to permit a write (_mine)."""
    return f"EXISTS (SELECT 1 FROM adm WHERE adm.id = {j}.actor_id)"


def _mine(j: str) -> str:
    """The start job `j` is relay-e2e-admin's by BOTH its creator and its grant approver (NULL-safe: EXISTS)."""
    return f"({_made(j)} AND EXISTS (SELECT 1 FROM adm WHERE adm.id = {j}.approved_by))"


def _foreign_worker(w: str) -> str:
    """The worker `w` has no job of the admin's, or any job that is not."""
    return (f"(NOT EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = {_T} AND j.worker_id = {w}.id AND "
            f"{_mine('j')}) OR EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = {_T} AND "
            f"j.worker_id = {w}.id AND NOT {_mine('j')}))")


def _job_workers(session: str) -> str:
    """The worker ids of the session's start jobs, whether or not a worker row exists for them."""
    return (f"(SELECT lj.worker_id FROM cluster_start_jobs lj WHERE lj.tenant_id = {_T} AND "
            f"lj.logical_session_id = {session})")


def _ledgers(workers: str, session: str) -> str:
    """Every ledger the purge predicate needs, as one json object of counts, for the worker ids `workers` (a subquery)
    of the session `session`. ONE definition, used by the session snapshot AND by the enumeration: the list can never
    call a session settled that the snapshot would not (R3)."""
    envs = f"(SELECT le.environment_id FROM worker_environments le WHERE le.tenant_id = {_T} AND le.worker_id IN {workers})"
    archives = f"(SELECT la.id FROM agent_archives la WHERE la.tenant_id = {_T} AND la.worker_id IN {workers})"
    # An Add that restores commits its job, its agent_restores row and its restore pin (on ANOTHER agent's archive) before
    # the approval that creates the worker (start-jobs.ts:892-957): those are found by the job's worker id, not a worker's.
    restorers = f"({workers[1:-1]} UNION {_job_workers(session)[1:-1]})"

    def count(table: str, where: str) -> str:
        return f"(SELECT count(1) FROM {table} x WHERE x.tenant_id = {_T} AND {where})"
    return ("json_build_object("
            f"'openRuns', {count('cluster_session_runs', f'x.session_id = {session} AND x.ended_at IS NULL')}, "
            "'archivesLive', " + count("agent_archives", f"x.worker_id IN {workers} AND (x.state IN ('ready', "
                                       "'admitting', 'uploading', 'sealing') OR x.reserved_bytes > 0)") + ", "
            "'reposLive', " + count("agent_git_repositories", f"x.worker_id IN {workers} AND x.state <> 'deleted'") + ", "
            "'pushesPending', " + count("agent_git_pushes", f"x.worker_id IN {workers} AND x.status = 'pending'") + ", "
            "'archiveSessionsLive', " + count("agent_archive_sessions",
                                              f"x.worker_id IN {workers} AND x.state <> 'deleted'") + ", "
            "'livePins', " + count("agent_archive_pins", f"(x.archive_id IN {archives} OR x.owner_id IN {restorers}) AND "
                                   "x.released_at IS NULL") + ", "
            "'liveRestores', " + count("agent_restores", f"x.worker_id IN {restorers} AND (x.reserved_bytes > 0 OR "
                                       "x.staging_bytes > 0 OR x.state = 'pending' OR (x.native_state IS NOT NULL AND "
                                       "x.cleanup_at IS NULL))") + ", "
            "'reservations', " + count("agent_environments", f"x.id IN {envs} AND (x.storage_reserved IS DISTINCT FROM "
                                       "false OR x.compute_reserved IS DISTINCT FROM false OR EXISTS (SELECT 1 FROM "
                                       f"worker_physical_slots lp WHERE lp.tenant_id = {_T} AND lp.environment_id = x.id))")
            + ", 'workersLive', " + count("workers", f"x.logical_session_id = {session} AND x.removed_at IS NULL") + ")")


_ADM = "adm AS (SELECT id, id::text AS idt FROM users WHERE subject = :'subject')"

READ_SQL["tenant"] = ("SELECT coalesce(json_agg(e.tenant_id::text), '[]'::json)::text FROM cluster_environments e "
                      "WHERE e.installation_id = :'inst'::uuid")  # the ONE statement before the tenant is known

READ_SQL["session"] = (
    "WITH " + _ADM + ", "
    "s AS (SELECT s0.id, s0.installation_id, s0.slot, s0.state, s0.transition_error, s0.end_reason, "
    "s0.reservation_environment_id, s0.current_worker_id, s0.final_archive_id, s0.run_count, "
    "s0.running_seconds_total, s0.running_cap_seconds, s0.grace_seconds, s0.suspended_at, s0.delete_after, "
    "s0.deleted_at, s0.updated_at, s0.name, s0.suspend_cutoff FROM cluster_sessions s0 WHERE s0.tenant_id = " + _T + " AND "
    "s0.id = :'session'::uuid), "
    "sw AS (SELECT w0.id, w0.predecessor_worker_id, w0.removed_at, w0.current_environment_id, w0.created_at "
    "FROM workers w0 WHERE w0.tenant_id = " + _T + " AND w0.logical_session_id = :'session'::uuid), "
    "ar AS (SELECT a0.id, a0.worker_id, a0.environment_id, a0.state, a0.reason, a0.recovery_status, "
    "a0.recovery_metadata, a0.captured_at, a0.generation, a0.authority_epoch "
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
    "'updatedAt', " + _ts("s.updated_at") + ", 'suspendCutoff', " + _ts("s.suspend_cutoff") + ", "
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
    "'runs', (SELECT coalesce(json_agg(json_build_object('seq', r.run_seq, 'admissionId', r.admission_id, "
    "'workerId', r.worker_id, "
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
    "'archives', (SELECT coalesce(json_agg(json_build_object('id', ar.id, 'workerId', ar.worker_id, "
    "'environmentId', ar.environment_id) ORDER BY ar.id), '[]'::json) FROM ar), "
    "'pins', (SELECT coalesce(json_agg(json_build_object('id', p.id, 'archiveId', p.archive_id, 'kind', p.kind, "
    "'sessionId', p.session_id, 'ours', (p.created_by IN (SELECT idt FROM adm)), "
    "'released', p.released_at IS NOT NULL, 'expiresAt', " + _ts("p.expires_at") + ") ORDER BY p.created_at, p.id), "
    "'[]'::json) FROM agent_archive_pins p WHERE p.tenant_id = " + _T + " AND "
    "(p.archive_id IN (SELECT id FROM ar) OR p.owner_id IN " + _job_workers(":'session'::uuid") + ")), "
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
    # the tenant's cap, and the closed runs' time summed from the runs themselves (the session's own running total is
    # the trigger's: the two must agree)
    "'tenantCapSeconds', (SELECT tc.running_cap_seconds::text FROM cluster_session_tenant_settings tc "
    "WHERE tc.tenant_id = " + _T + "), "
    "'closedSumSeconds', (SELECT coalesce(sum(extract(epoch FROM least(r.ended_at, r.run_deadline) - r.started_at)), 0)"
    "::numeric(20,6)::text FROM cluster_session_runs r WHERE r.tenant_id = " + _T + " AND "
    "r.session_id = :'session'::uuid AND r.ended_at IS NOT NULL), "
    "'purge', " + _ledgers("(SELECT id FROM sw)", ":'session'::uuid") + ")::text")

READ_SQL["candidates"] = (
    "WITH " + _ADM + ", "
    # (the rows are wrapped below: observedAt is the database's clock)
    "cj AS (SELECT j.logical_session_id AS sid, " + _mine("j") + " AS mine, " + _made("j") + " AS made "
    "FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND j.logical_session_id IS NOT NULL) "
    "SELECT json_build_object('observedAt', " + _ts("clock_timestamp()") + ", 'rows', "
    "coalesce(json_agg(json_build_object('sessionId', s.id, 'installationId', s.installation_id, "
    "'state', s.state, 'slot', s.slot, "
    # every fact of the purge predicate, so that no session is left out on less than all of them (candidate_why_not);
    # another account's carrier and archive ids are never read, only whether there is one
    "'deletedAt', " + _ts("s.deleted_at") + ", 'carrierHeld', s.reservation_environment_id IS NOT NULL, "
    "'finalSet', s.final_archive_id IS NOT NULL, 'purge', "
    + _ledgers("(SELECT lw.id FROM workers lw WHERE lw.tenant_id = " + _T + " AND lw.logical_session_id = s.id)", "s.id")
    + ", "
    # whether the session may still hold its slot's carrier (any account's: close resets no such slot)
    "'unsettled', (s.state <> 'deleted' OR s.reservation_environment_id IS NOT NULL OR s.final_archive_id IS NOT NULL "
    "OR EXISTS (SELECT 1 FROM workers w WHERE w.tenant_id = " + _T + " AND w.logical_session_id = s.id AND "
    "w.removed_at IS NULL)), "
    "'myJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND cj.mine), "
    "'foreignJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND NOT cj.mine), "
    # actorJobs, adminWorkers and the orphans only FIND sessions: by the creator alone (_made)
    "'actorJobs', (SELECT count(1) FROM cj WHERE cj.sid = s.id AND cj.made), "
    "'workers', (SELECT count(1) FROM workers w WHERE w.tenant_id = " + _T + " AND w.logical_session_id = s.id), "
    "'adminWorkers', (SELECT count(1) FROM workers w WHERE w.tenant_id = " + _T + " AND "
    "w.logical_session_id = s.id AND EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND "
    "j.worker_id = w.id AND " + _made("j") + ")), "
    "'foreignWorkers', (SELECT count(1) FROM workers w WHERE w.tenant_id = " + _T + " AND "
    "w.logical_session_id = s.id AND " + _foreign_worker("w") + "), "
    "'adminUsers', (SELECT count(1) FROM adm)) ORDER BY s.created_at, s.id), '[]'::json), "
    # sessions the admin's jobs or workers name that this installation has no row for: never silently dropped
    "'orphans', (SELECT coalesce(json_agg(x.sid), '[]'::json) FROM (SELECT j.logical_session_id AS sid "
    "FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND j.installation_id = :'inst'::uuid AND "
    + _made("j") + " AND j.logical_session_id IS NOT NULL UNION SELECT w.logical_session_id AS sid FROM workers w "
    "WHERE w.tenant_id = " + _T + " AND w.installation_id = :'inst'::uuid AND w.logical_session_id IS NOT NULL AND "
    "EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T + " AND j.worker_id = w.id AND "
    + _made("j") + ")) x WHERE NOT EXISTS (SELECT 1 FROM cluster_sessions cs WHERE cs.tenant_id = " + _T + " AND "
    "cs.id = x.sid AND cs.installation_id = :'inst'::uuid)))::text "
    "FROM cluster_sessions s WHERE s.tenant_id = " + _T + " AND s.installation_id = :'inst'::uuid")

# `owned` filters close's listing (whole_session_refusal decides, right before the write): exactly one admin users row; the
# archive's worker wholly the admin's; and, for each session its row OR a start job of it names (session_of: at most one),
# the worker's OWN row naming it, that session's row on this installation, and every job and worker of it the admin's.
READ_SQL["own_pins"] = (
    "WITH " + _ADM + ", "
    "ln AS (SELECT l0.id AS wid, l0.logical_session_id AS sid FROM workers l0 WHERE l0.tenant_id = " + _T + " AND "
    "l0.logical_session_id IS NOT NULL UNION SELECT l1.worker_id AS wid, l1.logical_session_id AS sid "
    "FROM cluster_start_jobs l1 WHERE l1.tenant_id = " + _T + " AND l1.logical_session_id IS NOT NULL) "
    "SELECT coalesce(json_agg(json_build_object('pinId', p.id, 'archiveId', p.archive_id, 'workerId', ar.worker_id, "
    "'installationId', ar.installation_id, 'sessionId', (SELECT min(ln.sid::text) FROM ln WHERE ln.wid = w.id), "
    "'owned', ((SELECT count(1) FROM adm) = 1 AND NOT " + _foreign_worker("w") + " AND "
    "(SELECT count(1) FROM ln WHERE ln.wid = w.id) <= 1 AND NOT EXISTS (SELECT 1 FROM ln WHERE ln.wid = w.id AND NOT ("
    "ln.sid IS NOT DISTINCT FROM w.logical_session_id AND EXISTS (SELECT 1 FROM cluster_sessions cs "
    "WHERE cs.tenant_id = " + _T + " AND cs.id = ln.sid AND "
    "cs.installation_id = :'inst'::uuid) AND NOT EXISTS (SELECT 1 FROM cluster_start_jobs j WHERE j.tenant_id = " + _T
    + " AND j.logical_session_id = ln.sid AND NOT " + _mine("j") + ") AND NOT EXISTS "
    "(SELECT 1 FROM workers w2 WHERE w2.tenant_id = " + _T + " AND w2.logical_session_id = ln.sid "
    "AND " + _foreign_worker("w2") + "))))) ORDER BY p.created_at, p.id), '[]'::json)::text "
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
    "'observedAt', " + _ts("clock_timestamp()") + ", 'logicalSessionId', w.logical_session_id, "
    "'jobs', (SELECT coalesce(json_agg(json_build_object('id', j.id, 'state', j.state, "
    "'sessionId', j.logical_session_id) ORDER BY j.created_at, j.id), '[]'::json) FROM cluster_start_jobs j "
    "WHERE j.tenant_id = " + _T + " AND j.worker_id = w.id), "
    "'runs', (SELECT count(1) FROM cluster_session_runs r WHERE r.tenant_id = " + _T + " AND "
    "r.worker_id = w.id))), '[]'::json)::text FROM workers w WHERE w.tenant_id = " + _T + " AND "
    "w.id = :'worker'::uuid")

# No HTTP GET exists for these settings. Missing row means the product's defaults, not a read failure.
READ_SQL["session_settings"] = (
    "SELECT json_build_object('observedAt', " + _ts("clock_timestamp()") + ", 'settings', "
    "json_build_object('graceSeconds', coalesce(s.grace_seconds,604800), 'suspendedCap', s.suspended_cap), "
    "'slots', (SELECT count(*) FROM cluster_slots cs WHERE cs.tenant_id = " + _T + " AND "
    "cs.installation_id = :'inst'::uuid AND cs.slot_index > 0 AND NOT cs.draining), "
    "'defaults', s.installation_id IS NULL)::text FROM (SELECT 1) seed LEFT JOIN "
    "cluster_session_installation_settings s ON s.tenant_id = " + _T + " AND s.installation_id = :'inst'::uuid")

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


def candidates_full(installation: str) -> dict:
    """The installation's session rows with their ownership counts (job-first: R7) and purge facts, the session ids the
    admin's jobs or workers name that it has no row for (`orphans`), and the database's clock. A malformed answer, down
    to one row's counts, is an error: an enumeration that cannot be read is never an empty one."""
    d = db_read("candidates", installation)
    rows = d.get("rows") if isinstance(d, dict) else None
    orphans = d.get("orphans") if isinstance(d, dict) else None
    if not (isinstance(rows, list) and isinstance(orphans, list) and all(
            isinstance(r, dict) and _uuid_s(r.get("sessionId")) and isinstance(r.get("purge"), dict)
            and all(_nat0(r.get(k)) for k in ("myJobs", "foreignJobs", "actorJobs", "workers", "adminWorkers",
                                              "foreignWorkers", "adminUsers")) for r in rows)):
        raise SystemExit("relay-e2e-window: the session enumeration answer is malformed")
    return {"rows": rows, "orphans": orphans, "observedAt": _iso(d.get("observedAt"))}


def candidate_why_not(r: dict) -> list[str]:
    """purge_why_not over one candidates row: the same predicate, on the same facts, as over a session's snapshot."""
    return purge_why_not({"session": {"state": r.get("state"), "deletedAt": r.get("deletedAt"),
                                      "carrier": None if r.get("carrierHeld") is False else True,
                                      "finalArchiveId": None if r.get("finalSet") is False else True},
                          "purge": r["purge"]})


def db_list(name: str, installation: str, **params: str) -> list[dict]:
    """db_read of a statement that answers a list of objects; anything else is an error, never an empty list (an empty
    one here means "no pin", "no start job": it must be the database's own answer)."""
    d = db_read(name, installation, **params)
    if not isinstance(d, list) or any(not isinstance(r, dict) for r in d):
        raise SystemExit(f"relay-e2e-window: the {name} answer is malformed")
    return d


def own_manual_pins(installation: str) -> list[dict]:
    """Every unreleased MANUAL pin relay-e2e-admin made on the installation, and whether its worker's session (or the
    legacy worker itself) is wholly the admin's, by own_refusal's conditions. The listing of a release and the read right
    before it are both this one."""
    return db_list("own_pins", installation)


def jobs_by_operation(installation: str, op_id: str) -> list[dict]:
    """Every start job of the tenant with exactly this operation id, whoever made it."""
    return db_list("jobs_by_operation", installation, op=op_id)


def worker_link(installation: str, worker: str) -> dict | None:
    """The worker's session linkage (READ_SQL worker_link), or None when there is not exactly one such worker."""
    d = db_list("worker_link", installation, worker=worker)
    return d[0] if len(d) == 1 else None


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
    the final archive is THE session's (and, with expect_worker, that worker's), ready, usable, reason final,
    captureKind stopped, sealed in authority, at its environment's generation and epoch (the hub's own checks,
    migrations/122:80-90 and session-lifecycle.ts pinFinal :295-308), captured during its own originating run and no
    later than the suspend cutoff, pinned by an unreleased 'session' pin of this session with no expiry, no open run,
    and the current carrier held (storage reserved, compute released, fenced). The reason never quotes a database
    value that is not one of the hub's own enums."""
    if not snap or not isinstance(snap.get("session"), dict):
        return "no such session"
    s = snap["session"]
    if s.get("state") != "suspended":
        return f"state {_state_word(s)}"
    if not s.get("suspendedAt") or not s.get("deleteAfter"):
        return "suspended_at or delete_after unset"
    f = snap.get("final")
    if not isinstance(f, dict) or not s.get("finalArchiveId") or f.get("id") != s.get("finalArchiveId"):
        return "the session's final archive is not set or not of this session"
    for key, want in (("state", "ready"), ("recoveryStatus", "usable"), ("reason", "final"),
                      ("captureKind", "stopped")):
        if f.get(key) != want:
            return f"the final archive's {key} is not {want!r}"
    for key in ("sealed", "generationMatches", "epochMatches"):
        if f.get(key) is not True:
            return f"the final archive's {key} does not hold"
    if expect_worker is not None and f.get("workerId") != expect_worker:
        return "the final archive is not the suspended worker's"
    # The final is validated against its ORIGINATING run and environment (the worker's ended run there) and the
    # suspend cutoff, NOT against the current carrier: after an admitted Resume failed, the successor keeps its new
    # carrier while the predecessor's final stays pinned (session-admission.ts:207-237, session-lifecycle.ts:400-410).
    origin = next((r for r in snap.get("runs") or [] if r.get("workerId") == f.get("workerId")
                   and r.get("environmentId") == f.get("environmentId") and r.get("endedAt") is not None), None)
    if origin is None:
        return "the final archive has no ended run of its worker in its environment"
    # The cutoff survives Suspended and a failed resume (the hub clears it only when a resume reaches Running, :418), so
    # one that is missing here is not "no limit". All three are the statement's own fixed-width UTC text.
    cap, started, cutoff = _iso(f.get("capturedAt")), _iso(origin.get("startedAt")), _iso(s.get("suspendCutoff"))
    if not cap or not started or not cutoff:
        return "the final archive's capture time, its run's start or the suspend cutoff is not recorded"
    if cap < started:
        return "the final archive was captured before its originating run started"
    if cap > cutoff:
        return "the final archive was captured after the suspend cutoff"
    if not any(w.get("id") == f.get("workerId") for w in snap.get("workers") or []):
        return "the final archive's worker is not a worker of this session"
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
        why.append(f"state {_state_word(s)}")
    if s.get("carrier") is not None:
        why.append("carrier still reserved")
    if s.get("finalArchiveId") is not None:
        why.append("final archive still set")
    for key, label in PURGE_LEDGERS:
        if p.get(key) != 0:
            why.append(label)
    # a session's own snapshot also lists its environments and workers one by one: those rows must say the same
    if any(e.get("storageReserved") is not False or e.get("computeReserved") is not False or e.get("physicalSlots") != 0
           for e in snap.get("envs") or []):
        why.append("an environment row still holds a reservation")
    if any(w.get("removed") is not True for w in snap.get("workers") or []):
        why.append("a worker row is not removed")
    return why


# The ledgers of READ_SQL's purge object (_ledgers); one that is missing or null is not zero.
PURGE_LEDGERS = (
    ("openRuns", "an open run"), ("livePins", "an unreleased pin"), ("liveRestores", "a live restore reservation"),
    ("archivesLive", "a live archive"), ("reposLive", "a git repository not deleted"),
    ("pushesPending", "a pending git push"), ("archiveSessionsLive", "an archive session without its tombstone"),
    ("reservations", "a storage, compute or physical slot reservation is still held"),
    ("workersLive", "a worker is not removed"))


def _state_word(s: dict) -> str:
    return str(_enum_or_unknown(s.get("state"), call_tools().LOGICAL_SESSION_STATES))


def deletion_cause(snap: dict | None) -> str | None:
    """R11: why a Deleting or Deleted session was deleted. "grace_expired" needs ALL of: the hub says so, its
    delete_after is suspended_at plus the grace frozen at that Suspend (two clock readings of one UPDATE,
    session-lifecycle.ts:478: less than 1 s apart), the journal shows no Delete by anyone, and this tool has no Delete
    record of ANY status for the session (close's included). Anything else is "unknown": a request of ours, even one
    that was never answered, taints the evidence. None for a session that is neither."""
    if not snap or not isinstance(snap.get("session"), dict):
        return None
    s = snap["session"]
    if s.get("state") not in ("deleting", "deleted"):
        return None
    times, grace = [_epoch(s.get("suspendedAt")), _epoch(s.get("deleteAfter"))], s.get("graceSeconds")
    if s.get("endReason") == "grace_expired" and None not in times and _nat0(grace) \
            and abs(times[1] - times[0] - grace) < 1 \
            and isinstance(snap.get("journal"), list) and not any(o.get("action") != "suspend" for o in snap["journal"]) \
            and not requests_of(session_ref(s.get("installationId"), s.get("sessionId")), "delete"):
        return "grace_expired"
    return "unknown"


def _epoch(v) -> float | None:
    """A READ_SQL timestamp (UTC, microseconds) as epoch seconds."""
    if _iso(v) is None:
        return None
    whole, _, frac = v[:-1].partition(".")
    return calendar.timegm(time.strptime(whole, "%Y-%m-%dT%H:%M:%S")) + float("0." + (frac or "0"))


def blockers(snap: dict | None) -> list[dict]:
    """The unreleased pins that block a purge (id, kind, ours): reported, never released by this tool."""
    return [{"id": _id(p.get("id")), "kind": _enum_or_unknown(p.get("kind"), PIN_KINDS), "ours": p.get("ours") is True}
            for p in (snap or {}).get("pins") or [] if p.get("released") is not True]


def attempt_job(snap: dict, a: dict) -> dict | None:
    """The start job of the attempt: by ITS operation id only (a recorded job id is a consistency check, never a
    second way in: native_ready_why_not compares it). Only an owned snapshot is ever asked (own_refusal: every job in
    it is the admin's, and the hub keys operation ids by account)."""
    return next((j for j in snap.get("jobs") or [] if j.get("operationId") == a["operationId"]), None)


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
    # The job is THE attempt's: its operation id (attempt_job) AND its recorded job and worker ids agree, and it is the
    # admin's. An attempt with no recorded job or worker id is not resolved yet: `resume` again records them.
    if not a.get("jobId") or j.get("id") != a["jobId"]:
        return "the start job's id is not the one recorded for this attempt"
    if j.get("byAdmin") is not True:
        return "the start job is not relay-e2e-admin's"
    if j.get("state") != "running":
        return f"the start job is {_enum_or_unknown(j.get('state'), JOB_STATES)}"
    wk = j.get("workerId")
    if not a.get("workerId") or a["workerId"] != wk:
        return "the start job's worker is not the worker recorded for this attempt"
    if s.get("state") != "running" or s.get("currentWorkerId") != wk:
        return "the session is not running with this attempt's worker current"
    w = next((x for x in snap.get("workers") or [] if x.get("id") == wk), None)
    if w is None or not a.get("predecessorWorkerId") or w.get("predecessor") != a["predecessorWorkerId"]:
        return "the worker's predecessor is not the previous current worker"
    carrier = s.get("carrier")
    if not carrier or w.get("environmentId") != carrier:
        return "the worker's environment is not the session's carrier"
    open_runs = [r for r in snap.get("runs") or [] if r.get("endedAt") is None]
    if len(open_runs) != 1 or open_runs[0].get("workerId") != wk or open_runs[0].get("environmentId") != carrier:
        return "there is not exactly one open run, of this worker, in the carrier environment"
    r = next((x for x in snap.get("restores") or [] if x.get("workerId") == wk), None)
    if r is None or r.get("mode") != "native":
        return "the worker has no native restore row"
    if r.get("sourceWorkerId") != a["sourceWorkerId"]:
        return "the restore's source worker is not this attempt's"
    # the ACTUAL source archive and the selected one must both be the attempt's archive: a matching selection over a
    # different actual source is not this attempt's restore
    if r.get("sourceArchiveId") != a["archiveId"] or r.get("selectedArchiveId") != a["archiveId"]:
        return "the restore's actual source or selected archive is not this attempt's archive"
    if r.get("nativeEnvironmentId") != carrier:
        return "the restore's native environment is not the session's carrier"
    if r.get("nativeState") != "native-ready":
        return f"native state {_enum_or_unknown(r.get('nativeState'), NATIVE_STATES)}"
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
NOT_OURS = "not-ours"  # wait_session's tag, and an output's outcome: another account's job or worker joined the session
SESSION_FACTS = ("session", "accounting", "runSeq", "jobState", "jobRunningAt", "nativeState", "nativeReadyAt",
                 "nativeReadyWhyNot")  # what an output says about the session itself (its own request stays)


def forget_session(out: dict) -> None:
    """Null every SESSION_FACTS of an output, whichever snapshot it came from: once the session is not wholly the admin's,
    nothing of it is printed, not even what was read while it still was."""
    out.update({k: None for k in SESSION_FACTS if k in out})


def wait_session(session: str, installation: str, predicate, wait_s: float, cap_epoch: float | None = None,
                 clock=time.monotonic, sleep=time.sleep, still=None,
                 one_read: bool = False) -> tuple[bool, dict | None, float, object]:
    """Poll the database every SESSION_POLL_S until predicate(snapshot) -> (stop, tag) stops. The deadline is checked
    before AND after each read, each read's timeout is capped at the time left, an answer that arrives at or after the
    deadline counts as a timeout (whatever it says), and the wait never runs past cap_epoch (the window's deadline,
    or close's end). `still()` false (the Lease is gone) ends it. Ownership is checked again on EVERY snapshot, before
    the predicate sees it: once the session is not wholly the admin's the wait stops with the tag NOT_OURS and NO
    snapshot, so nothing of it can be printed. Returns (stopped, last snapshot, waited s, tag)."""
    t0 = clock()
    limit = wait_s if cap_epoch is None else min(wait_s, cap_epoch - time.time())
    end = t0 + max(0.0, limit)
    last, tag = None, None
    if one_read and wait_s <= 0 and (cap_epoch is None or cap_epoch - time.time() > 0):
        # `--wait-s 0` after an accepted request: exactly ONE committed-state read (never zero), still bounded
        cap_left = PSQL_TIMEOUT_S if cap_epoch is None else min(PSQL_TIMEOUT_S, cap_epoch - time.time())
        try:
            snap = session_snapshot(session, installation, max(1.0, cap_left))
        except (Exception, SystemExit) as e:  # noqa: BLE001
            log(f"database read failed ({failure(e)})")
            snap = None
        if snap is None:
            return False, None, clock() - t0, None
        if own_refusal(snap, installation):
            return True, None, clock() - t0, NOT_OURS
        stop, tag = predicate(snap)
        return bool(stop), snap, clock() - t0, tag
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
            if own_refusal(snap, installation):
                return True, None, clock() - t0, NOT_OURS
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
        "finalSourceWorkerId": _id((snap.get("final") or {}).get("workerId")),
        "finalCapturedAt": _iso((snap.get("final") or {}).get("capturedAt")),
        "suspendCutoff": _iso(s.get("suspendCutoff")), "suspendedAt": _iso(s.get("suspendedAt")),
        "deleteAfter": _iso(s.get("deleteAfter")), "deletedAt": _iso(s.get("deletedAt")),
        "updatedAt": _iso(s.get("updatedAt")), "nameDigest": _match_hex(s.get("nameDigest")),
        "workers": [{"id": _id(w.get("id")), "predecessor": _id(w.get("predecessor")), "removed": w.get("removed") is True}
                    for w in snap.get("workers") or []],
        "runs": [{"seq": t._nat(r.get("seq")), "admissionId": _id(r.get("admissionId")), "workerId": _id(r.get("workerId")),
                  "environmentId": _id(r.get("environmentId")), "startedAt": _iso(r.get("startedAt")),
                  "runDeadline": _iso(r.get("runDeadline")), "endedAt": _iso(r.get("endedAt")),
                  "endReason": _enum_or_unknown(r.get("endReason"), t.SESSION_END_REASONS)}
                 for r in snap.get("runs") or []],
        "jobs": [{"id": _id(j.get("id")), "workerId": _id(j.get("workerId")),
                  "state": _enum_or_unknown(j.get("state"), JOB_STATES)} for j in snap.get("jobs") or []],
        "pins": [{"id": _id(p.get("id")), "archiveId": _id(p.get("archiveId")),
                  "kind": _enum_or_unknown(p.get("kind"), PIN_KINDS), "ours": p.get("ours") is True,
                  "released": p.get("released") is True} for p in snap.get("pins") or []],
        "restores": [{"workerId": _id(r.get("workerId")), "sourceWorkerId": _id(r.get("sourceWorkerId")),
                      "sourceArchiveId": _id(r.get("sourceArchiveId")),
                      "selectedArchiveId": _id(r.get("selectedArchiveId")), "mode": t._enum(r.get("mode"), t.RESTORE_MODES),
                      "nativeEnvironmentId": _id(r.get("nativeEnvironmentId")),
                      "nativeState": _enum_or_unknown(r.get("nativeState"), NATIVE_STATES)}
                     for r in snap.get("restores") or []],
        "purge": {k: t._nat((snap.get("purge") or {}).get(k)) for k, _ in PURGE_LEDGERS},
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
# The EXACT key set of each op's output: every key is always present (None where it does not apply), so a required
# field can never vanish from a receipt and an unlisted one can never leak: emit_op refuses both.
# What every op that may send one persisted request prints: the complete request record, whether it was sent in THIS
# run and whether that was a re-send, the hub's answer, the outcome, and the database's view and accounting.
REQUEST_OUT_KEYS = ("sessionId", "operationId", "request", "resend", "sent", "accepted", "status", "error", "done",
                    "outcome", "resolved", "waitedS", "session", "accounting")
_SUSPEND_OUT = SESSION_HEAD_KEYS + REQUEST_OUT_KEYS + ("requestKey", "workerId", "runSeq")
OUTPUT_KEYS: dict[str, frozenset] = {
    "sessions": frozenset(SESSION_HEAD_KEYS + ("status", "enabled", "truncated", "sessions", "unlisted", "foreign",
                                                "error", "disabled")),
    "session": frozenset(SESSION_HEAD_KEYS + ("owned", "ownRefusal", "lookup", "session", "accounting", "suspended",
                                              "suspendedWhyNot", "purged", "purgeWhyNot", "blockers", "deletionCause",
                                              "attempts", "requests", "nativeReady", "sessionFinal", "waitFor",
                                              "reached", "waitedS")),
    "suspend": frozenset(_SUSPEND_OUT),
    "stop": frozenset(_SUSPEND_OUT),  # of a durable worker; a legacy worker's stop keeps its 2a output
    "delete-session": frozenset(SESSION_HEAD_KEYS + REQUEST_OUT_KEYS + ("requestKey", "blockers", "purgeWhyNot",
                                                                        "deletionCause")),
    "resume": frozenset(SESSION_HEAD_KEYS + REQUEST_OUT_KEYS + ("attempt", "name", "slot", "sourceWorkerId", "archiveId",
                                                                "differs", "replayed", "jobId", "workerId", "jobState",
                                                                "jobRunningAt", "nativeState", "nativeReadyAt",
                                                                "nativeReadyWhyNot")),
}


def emit_op(op: str, out: dict) -> None:
    """Print a 2b op's output with exactly OUTPUT_KEYS[op] (head first); a key outside the set is a bug (raises)."""
    keys = OUTPUT_KEYS[op]
    extra = set(out) - keys
    if extra:
        raise AssertionError(f"{op}: unlisted output key(s) {sorted(extra)}")
    ordered = list(SESSION_HEAD_KEYS) + sorted(keys - set(SESSION_HEAD_KEYS))
    emit({k: out.get(k) for k in ordered})


def request_view(key: str | None, rec: dict | None) -> dict | None:
    """The complete persisted request record as a receipt prints it, with its key: every field passed the state's exact
    schema, so it is safe to print."""
    return None if rec is None else dict({k: rec[k] for k in sorted(REQUEST_KEYS)}, key=key)


def attempt_view(a: dict | None) -> dict | None:
    """The complete persisted resume attempt, its stored body included."""
    return None if a is None else {k: a[k] for k in sorted(ATTEMPT_KEYS)}


def accounting_of(snap: dict | None) -> dict | None:
    """The accounting facts of one snapshot: decimals only as the exact strings the database printed (never a float).
    closedSumSeconds is the closed runs' time summed from the runs; runningSecondsTotal is the session's own total."""
    if not snap or not isinstance(snap.get("session"), dict):
        return None
    t, s = call_tools(), snap["session"]
    return {"runCount": t._nat(s.get("runCount")), "openRuns": _open_runs(snap),
            "runningSecondsTotal": _dec(s.get("runningSecondsTotal")), "closedSumSeconds": _dec(snap.get("closedSumSeconds")),
            "sessionCapSeconds": _dec(s.get("sessionCapSeconds")), "tenantCapSeconds": _dec(snap.get("tenantCapSeconds")),
            "graceSeconds": t._nat(s.get("graceSeconds"))}


def own_session(session: str, win: Window) -> tuple[str | None, dict | None]:
    """(why not, ONE snapshot): the session is this tool's only by the database (own_refusal)."""
    try:
        snap = session_snapshot(session, win.installation)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return f"the database read failed ({failure(e)})", None
    return own_refusal(snap, win.installation), snap


def session_of(link: dict | None, installation: str) -> str | None:
    """The ONE logical session a worker's row and start jobs name, or None when each of them says none. A worker row
    that is missing or elsewhere, a malformed answer or two sessions RAISE: "not durable" is never a guess (the legacy
    paths would Stop, Remove or pin a durable worker by the wrong rules)."""
    if link is None or link.get("installationId") != installation or not isinstance(link.get("jobs"), list):
        raise SystemExit("relay-e2e-window: the worker's session linkage could not be read")
    ids = {x for x in [link.get("logicalSessionId"), *(j.get("sessionId") for j in link["jobs"])] if x is not None}
    if len(ids) > 1 or any(not _uuid_s(x) for x in ids):
        raise SystemExit("relay-e2e-window: the worker names more than one logical session, or a malformed one")
    return next(iter(ids), None)


def session_link(worker: str, installation: str) -> str | None:
    """session_of the worker, read now."""
    return session_of(worker_link(installation, worker), installation)


# ---- persisted session requests (suspend / stop / delete): R5, R11
def _n_of(key: str) -> int:
    return int(key.rsplit("/", 1)[1])


def request_chain(ref: str, kind: str, worker: str | None = None) -> list[tuple[str, dict]]:
    """The persisted requests of one KIND for one session, oldest first; a suspend, stop or fence chain belongs to ONE
    worker (the session's current worker at that time): a successor worker starts its own chain at attempt 1."""
    items = requests_of(ref, kind).items()
    if kind != "delete" and worker is not None:
        items = [(k, v) for k, v in items if k.split("/")[-2] == worker]
    return sorted(items, key=lambda kv: _n_of(kv[0]))


# The coded refusals each request's own handler throws (v0.25 source), each AFTER its replay lookup: an id the hub
# already applied is answered as a replay, never refused. A suspend, stop or delete refusal rolls back the transaction
# that would have written the journal. A resume's is final only once the start jobs show none for its operation id
# (worker_limit comes after the job's own commit, start-jobs.ts:949-958). Nothing else settles an uncertain request:
# not "unknown", not an auth failure (401/403), a 404 NOT_FOUND, 408, 429, 5xx or operation_conflict (that id WAS
# used), not a code another operation throws.
_SUSPEND_CODES = ("durable_start_unavailable", "session_state_conflict", "suspended_cap_reached")  # :174, :126, :133
REFUSAL_CODES = {
    "suspend": frozenset(_SUSPEND_CODES),  # session-lifecycle.ts clusterSessionAction
    "stop": frozenset(_SUSPEND_CODES + ("session_worker_mismatch",)),  # lifecycle.ts:610 with the worker, :195
    "delete": frozenset(("resume_in_progress",)),  # :202
    "resume": frozenset((  # start-jobs.ts addClusterAgent: claimSessionResume, then the launch checks, :811-878
        "durable_start_unavailable", "resume_in_progress", "session_state_conflict", "session_deletion_due",
        "session_capture_required", "session_cap_reached", "session_resume_required", "session_slot_mismatch",
        "restore_source_not_found", "restore_source_starting", "restore_source_running", "restore_nothing_saved",
        "restore_capture_unavailable", "restore_capture_changed", "restore_incompatible", "capture_unsupported",
        "cluster_paused", "cluster_not_ready", "slot_not_found", "slot_busy", "slot_disabled", "name_reserved",
        "template_not_available", "template_pin_missing", "router_key_budget", "router_key_budget_unknown",
        "router_lifetime_ceiling", "worker_limit")),
}


def applicable_refusal(kind: str, out: dict) -> str | None:
    """The code of a definite, validated refusal that applies to a `kind` request, else None."""
    st, code = _status(out), _hub_code(out)
    if out.get("sent") is True and st is not None and 400 <= st < 500 and st not in (401, 403, 408, 429) \
            and code in REFUSAL_CODES.get(kind, ()):  # none settles a fence: its record stays uncertain
        return code
    return None


def journal_has(snap: dict | None, op_id: str) -> bool:
    return any(o.get("operationId") == op_id and o.get("byAdmin") is True for o in (snap or {}).get("journal") or [])


def call_container_running() -> bool:
    return calls_running() is not None


def sender_may_run(rec: dict, now: float | None = None) -> bool:
    """Whether an uncertain record's last dispatch may still send, or still be on its way: less than its container's
    timeout plus one HTTP timeout has passed since it started, or some call container runs (a killed command's does not
    end with it), or docker cannot say. Until this is false nothing is re-sent under the record and nothing replaces it."""
    now = time.time() if now is None else now
    return rec["dispatchedAt"] is None or now <= rec["dispatchedAt"] + SEND_TIMEOUT_S + HTTP_TIMEOUT_S \
        or call_container_running()


def proven_lost(rec: dict, snap: dict | None, now: float | None = None) -> bool:
    """R5: an uncertain request or attempt was NOT applied, and never will be. ALL of: it is LOST_AFTER_S past its
    --until (the container sends nothing at or after it); its sender is gone (sender_may_run); and the hub has neither a
    journal row nor a start job with its operation id, in this snapshot and in a read of the whole tenant's start jobs
    made after the other conditions held. A read that fails, or a row under any account, proves nothing."""
    op, now = rec["operationId"], time.time() if now is None else now
    if rec["status"] != "uncertain" or rec.get("until") is None or now <= rec["until"] + LOST_AFTER_S \
            or sender_may_run(rec, now):
        return False
    if not snap or not isinstance(snap.get("journal"), list) or not isinstance(snap.get("jobs"), list) \
            or any(x.get("operationId") == op for x in snap["journal"] + snap["jobs"]):
        return False
    try:
        return jobs_by_operation(snap["session"]["installationId"], op) == []
    except (Exception, SystemExit) as e:  # noqa: BLE001 - cannot tell: it stays uncertain
        log(f"cannot read the start jobs ({failure(e)}): the request stays uncertain")
        return False


def resolve_request(key: str, rec: dict, snap: dict | None, now: float | None = None) -> dict:
    """R5: settle an open record from the database, never from state movement. A journal row for our id means applied
    (accepted); proven_lost means never applied. Only then (or after a coded refusal) may a new id be used. A fence has
    neither evidence: the hub's session journal records no revoke, so its absence there proves nothing, and the record
    stays as its answer left it until the session is purged (supersede). Its id is derived, so a re-send is a replay."""
    if rec["kind"] == "fence" or rec["status"] not in ("uncertain", "reserved"):
        return rec
    if journal_has(snap, rec["operationId"]):
        return request_update(key, status="accepted", firstResponse={"accepted": True, "via": "journal"})
    return request_update(key, status="lost") if proven_lost(rec, snap, now) else rec


def send_request(key: str, rec: dict, session: str, args_fn, send_fn, until: float,
                 must_print: bool = True) -> tuple[dict, int, dict]:
    """Dispatch ONE persisted request. Order (R5): the record exists (reserved), its line is printed (`say`), the
    record is marked uncertain with its --until, THEN the container is prepared and started: if this tool dies in between,
    the record says `uncertain`. A failure it survives before the start is `sent: false` (not_started). A closed pipe
    drops a never-sent reservation and sends nothing, except for close (must_print false): its ids are in the state file,
    and a lost terminal must not leave a session behind. Explicitly nothing sent: the record is what it was. A validated
    {accepted} is `accepted`. A coded refusal this request's handler throws (applicable_refusal) is `refused`, but only
    for a record's FIRST dispatch: the refusal of a retry says nothing about an earlier dispatch, so a record that was
    uncertain stays so until the journal or proven_lost settles it. Everything else is `uncertain` (never a new id).
    The caller has checked sender_may_run before a retry."""
    op = rec["operationId"]
    if rec["status"] == "reserved":
        try:
            say({"op": "request", "kind": rec["kind"], "sessionId": session, "operationId": op, "dispatch": "next"})
        except (OSError, ValueError) as e:
            log(f"cannot print the operation id ({type(e).__name__})" + (": nothing sent" if must_print else ""))
            if must_print:
                request_drop(key)
                return rec, 1, {"sent": False}
    before, args = {k: rec[k] for k in DISPATCH_FIELDS}, args_fn(op)
    rec = request_update(key, status="uncertain", sentCount=rec["sentCount"] + 1, until=until, dispatchedAt=time.time())
    rc, out = send_fn(args)
    if out.get("sent") is False:
        # EXPLICIT evidence that nothing was sent this time (the container's own refusal, the Lease or the deadline): the
        # record is exactly what it was. A never-sent one is reserved again; one that was already uncertain stays so,
        # because an earlier send may have landed. A missing or null `sent` is not such evidence.
        return request_update(key, **before), rc, out
    st = _status(out)
    if rc == 0 and out.get("sent") is True and out.get("accepted", rec["kind"] in ("stop", "fence")) is True and st == 200:
        rec = request_update(key, status="accepted", firstResponse={"accepted": True, "status": 200})
    elif before["status"] == "reserved":
        code = applicable_refusal(rec["kind"], out)
        if code:
            rec = request_update(key, status="refused", firstResponse={"status": st, "code": code})
    return rec, rc, out


def new_request(ref: str, kind: str, worker: str | None, holder: str, cluster: str | None = None) -> tuple[str, dict]:
    """The next numbered record of this kind (and worker), reserved. A durable Stop keeps the id a Stop always had,
    derived from the window and the agent; a fence's is the one close always gave a revoke of that agent; a Suspend's and
    a Delete's are random. A later attempt (after a refused or lost one) gets another id of the same kind."""
    chain = request_chain(ref, kind, worker)
    n = _n_of(chain[-1][0]) + 1 if chain else 1
    key = request_key(kind, ref, worker, n) if kind != "delete" else request_key("delete", ref, n)
    op = str(uuid.uuid5(NS, stop_seed(holder, cluster, worker) + (f"/{n}" if n > 1 else ""))) if kind == "stop" \
        else str(uuid.uuid5(NS, worker + "/revoke")) if kind == "fence" else str(uuid.uuid4())
    return key, request_reserve(key, kind, op, holder)


def stop_seed(holder: str, cluster: str, worker: str) -> str:
    """What a Stop's operation id derives from: the window and the agent, so a retry replays the same Stop."""
    return f"{holder}/stop/{cluster}/{worker}"


def window_sender(win: Window, recheck):
    return lambda args: bound_call(win, *args, write=True, recheck=recheck, timeout=SEND_TIMEOUT_S)


def _sent_out(out: dict, res: dict) -> None:
    """What a dispatch adds to an output: whether it was sent, the HTTP status, and the hub's code or one fixed
    category (the container's own text is not forwarded)."""
    out.update(sent=call_tools()._bool(res.get("sent")), status=_status(res))  # null: not known whether it left
    err = res.get("error")
    if isinstance(err, dict):
        out["error"] = {"code": call_tools()._known(err.get("code"))}
    elif err:
        out["error"] = "not-sent" if res.get("sent") is False else "no-definite-answer"


def run_request(win: Window, session: str, kind: str, worker: str | None, wait_s: int, snap: dict) -> int:
    """suspend / durable stop / delete-session, after the ownership check (callers did it on `snap`). Every open record of
    the transition is resolved FIRST, a Suspend's and a Stop's chain together, and the strongest decides: accepted, then
    uncertain, then reserved (never sent). An uncertain one of this kind is continued with the SAME id (the hub's journal
    answers a replay {accepted} again), only once its earlier sender is gone (sender_may_run); the other kind's is only
    polled. The session's state decides next, whatever the record says: one that is done is done, and one that has moved
    on (or is already moving) is polled, never sent to. Ownership, state and worker are read once more after the
    credentials, right before the dispatch (bound_call's recheck, and the gap it leaves)."""
    op_name = "delete-session" if kind == "delete" else kind
    s, ref = snap["session"], session_ref(win.installation, session)
    state, current, until = s.get("state"), s.get("currentWorkerId"), int(win.deadline - WRITE_MARGIN_S)
    out = head(op_name, win, observed_at(snap))
    out.update(sessionId=session, sent=False, resend=False, accepted=None, done=False, accounting=accounting_of(snap))
    if kind != "delete":
        out.update(workerId=worker, runSeq=next((call_tools()._nat(r.get("seq")) for r in reversed(snap.get("runs") or [])
                                                 if r.get("workerId") == worker), None))

    def fin(rc: int) -> int:
        emit_op(op_name, out)
        return rc

    def request_out(k, r):
        out.update(requestKey=k, operationId=r["operationId"] if r else None, request=request_view(k, r))

    def facts(sn: dict | None) -> None:
        """The database's view of this output, all from ONE snapshot."""
        out["session"] = session_view(sn)
        if sn:
            out.update(observedAt=observed_at(sn), accounting=accounting_of(sn))
        if kind == "delete":
            out.update(blockers=blockers(sn), purgeWhyNot=purge_why_not(sn) if sn else ["not read"],
                       deletionCause=deletion_cause(sn))
    own_worker, want = (None, "purged") if kind == "delete" else (worker, "suspended")

    def done(sn: dict) -> int:
        """The database shows it, however it came about. An accepted record is settled; an uncertain one is not (state
        movement never is its evidence), except that nothing can come of any record of a purged session (supersede)."""
        facts(sn)
        out.update(done=True, outcome=want)
        if rec is not None and rec["status"] == "accepted":
            request_update(key, status="settled")
        if kind == "delete":
            supersede(ref)
        request_out(key, read_state()["requests"][key] if rec is not None else None)
        return fin(0)

    live = []
    for chain in ((kind,) if kind == "delete" else (kind, "stop" if kind == "suspend" else "suspend")):
        for k, r in request_chain(ref, chain, own_worker):
            if r["status"] in OPEN_STATUSES:
                r = resolve_request(k, r, snap)
                if r["status"] in OPEN_STATUSES:
                    live.append((k, r))
                elif chain == kind:
                    out["resolved"] = r["status"]
    strength = ("reserved", "uncertain", "accepted")
    key, rec = max(live, key=lambda kv: (strength.index(kv[1]["status"]), kv[1]["kind"] == kind), default=(None, None))
    if rec is not None and rec["status"] == "reserved" and rec["kind"] != kind:
        key = rec = None  # the other endpoint's, never sent: it stands for nothing
    poll_only = rec is not None and rec["kind"] != kind
    if rec is not None:
        out.update(resolved=f"polling-{rec['kind']}" if poll_only else rec["status"],
                   accepted=True if rec["status"] == "accepted" else None)
    unsent = rec is None or rec["status"] == "reserved"
    if kind == "stop" and current != worker and unsent:
        return refuse_op("the worker is not the session's current worker: a Stop of a predecessor is not sent")
    left = purge_why_not(snap) if kind == "delete" else suspended_why_not(snap, None if current == worker else worker)
    if not left:
        if unsent:
            key = rec = None
        return done(snap)
    # A Delete is sent in any state but Deleting and Deleted: one now would change nothing there and taint the evidence
    # of what deleted it. (A Resuming session IS sent: the hub's own 409 resume_in_progress is the evidence.) A Suspend
    # or Stop is sent only to a running session with that current worker.
    sendable = state not in ("deleting", "deleted") if kind == "delete" else state == "running" and current == worker
    if not sendable:
        if unsent:
            if kind != "delete" and state != "suspending":
                return refuse_op(f"the session is {_state_word(s)} ({left}): only a running session can be suspended")
            key = rec = None  # never sent, and the transition is underway without it
        if not poll_only:
            poll_only = True
            out["resolved"] = "already-underway" if unsent or rec["status"] == "uncertain" else rec["status"]
    if not poll_only and (unsent or rec["status"] == "uncertain"):
        if time.time() >= until:
            log("refusing, nothing sent: the window is ending")
            return 7
        if not unsent and sender_may_run(rec):
            log(f"refusing, nothing sent: the earlier dispatch of this request may still be running or on its way (at most "
                f"{SEND_TIMEOUT_S + HTTP_TIMEOUT_S} s after it started, and while any call container runs): run the same "
                "command again after that")
            request_out(key, rec)
            out.update(outcome="uncertain", error="earlier-sender-may-run")
            return fin(7)
        if rec is None:
            key, rec = new_request(ref, kind, own_worker, win.holder, win.cluster)
        out["resend"] = rec["sentCount"] > 0
        what = ("stop-agent", win.cluster, worker, "--wait-s", "0", "--durable") if kind == "stop" else \
            ("session-action", win.cluster, session, "--action", kind)

        def recheck() -> str | None:
            why, now = own_session(session, win)
            if why:
                forget_session(out)
                return why
            st, cur = now["session"].get("state"), now["session"].get("currentWorkerId")
            if st in ("deleting", "deleted") if kind == "delete" else (st, cur) != ("running", worker):
                return f"the session moved on ({_state_word(now['session'])}): run the same command again"
            return None
        rec, rc, res = send_request(key, rec, session, lambda op: (*what, "--operation-id", op),
                                    window_sender(win, recheck), until)
        request_out(key, rec)
        _sent_out(out, res)
        if rec["status"] in ("refused", "reserved"):
            out.update(accepted=False, outcome="refused" if rec["status"] == "refused" else "not-sent")
            return fin(rc or 1)
        if rec["status"] == "uncertain":
            log("AMBIGUOUS: the request may or may not have reached the hub. Run the same command again, once its sender "
                f"is gone ({SEND_TIMEOUT_S + HTTP_TIMEOUT_S} s): it re-sends the SAME operation id (the hub is idempotent "
                "on it)")
            out.update(accepted=None, outcome="uncertain")
            return fin(1)
        out["accepted"] = True
    request_out(key, rec)
    pred = purged_predicate if kind == "delete" else suspended_predicate(worker)
    ok, last, waited, tag = wait_session(session, win.installation, pred, wait_s, cap_epoch=win.deadline,
                                         still=lambda: still_bound(win), one_read=True)
    out["waitedS"] = round(waited, 1)
    if ok and tag == want:
        return done(last)
    facts(last)
    if tag == NOT_OURS:
        forget_session(out)
    out["outcome"] = tag if ok else "timeout"
    log("accepted is not done: the database does not yet show "
        + ("the purge" if kind == "delete" else "Suspended") + "; run the same command again to keep waiting")
    return fin(1)


# ---- the 2b ops
def sessions_in_window(cluster: str) -> int:
    """Read only, no lock (a session list never blocks a running op). It publishes the OWNED sessions' views and only
    a COUNT of everything else: another account's ids, workers, archive references and accounting stay unprinted. A
    list item that is not exactly shaped fails the whole listing closed."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    rc, res = bound_call(win, "sessions", cluster)
    out, t = head("sessions", win), call_tools()
    out.update(status=_status(res), enabled=t._bool(res.get("enabled")), truncated=t._bool(res.get("truncated")),
               disabled=t._bool(res.get("disabled")))
    items = res.get("sessions")
    if items is None and rc != 0:  # the hub refused the list, or it was never read: nothing is known about it
        err = res.get("error")
        out["error"] = {"code": t._known(err.get("code"))} if isinstance(err, dict) else "list-not-read"
        emit_op("sessions", out)
        return rc
    if not isinstance(items, list) or not all(t.session_item_ok(it) for it in items):
        log("the session list is malformed: nothing of it is published")
        out["error"] = "malformed-list"
        emit_op("sessions", out)
        return 1
    d = candidates_full(win.installation)
    owned = {r["sessionId"]: r for r in d["rows"] if owned_class(r, win.installation)[0]}
    ids = {it["sessionId"] for it in items}
    out.update(observedAt=d["observedAt"], sessions=[it for it in items if it["sessionId"] in owned],
               foreign=sum(1 for it in items if it["sessionId"] not in owned),
               # owned, not purged, and not in the list: absence from it (it omits Deleted ones) is never deletion
               unlisted=[sid for sid, r in owned.items() if sid not in ids and candidate_why_not(r)])
    emit_op("sessions", out)
    return rc


SESSION_WAIT_FOR = ("suspended", "running", "native-ready", "deleted")


def session_in_window(cluster: str, session: str | None, worker: str | None, wait_for: str | None,
                      wait_s: int) -> int:
    """Read only, no lock: ONE database snapshot (or a bounded poll with --wait-for), with every predicate computed
    from it. `deleted` waits for the purge (R3), never for a state value alone. Without SESSION, `--worker WORKER`
    looks the worker's session up; `lookup` is its linkage. In the OFF case that is the evidence: a null
    logicalSessionId, the worker's start jobs (each naming no session) and runCount 0, and no session to show."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    lookup = None
    if session is None:
        if worker is None:
            return refuse_op("session needs a SESSION or --worker WORKER")
        why, _ = owned_row(worker, win)
        if why:
            return refuse_op(why)
        try:
            link = worker_link(win.installation, worker)
            session = session_of(link, win.installation)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            return refuse_op(f"cannot tell whether the worker belongs to a durable session ({failure(e)})")
        lookup = {"workerId": worker, **linkage_view(link)}
        worker = None  # it named the session; the Suspended predicate is for whichever worker the final is of
        if session is None:
            out = head("session", win, _iso(link.get("observedAt")))
            out.update(owned=True, lookup=lookup, waitFor=wait_for, reached=None if wait_for is None else False)
            emit_op("session", out)
            return 0 if wait_for is None else 1  # there is no session to wait for
    t0, budget = time.monotonic(), min(wait_s, win.deadline - time.time())  # --wait-s: from before the session's first read
    why, snap = own_session(session, win)
    out = head("session", win, observed_at(snap))
    out["lookup"] = lookup
    if why:
        out.update(owned=False, ownRefusal=why)
        emit_op("session", out)
        return 2
    ref = session_ref(win.installation, session)
    attempts = resume_attempts(ref)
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
        # The first read decides it when it can. With --wait-s 0 it is the only one, however long it took; else it is inside
        # the bound like every other: one that arrives late is a timeout (its facts are printed), and the polls get the rest.
        ok, t = tag(snap)
        got, waited = snap, time.monotonic() - t0 if wait_s > 0 else 0.0
        if wait_s > 0 and waited >= budget:
            ok = False
        elif wait_s > 0 and not ok:
            ok, got, more, t = wait_session(session, win.installation, tag, budget - waited, cap_epoch=win.deadline)
            waited += more
        if t == NOT_OURS:  # nothing of the session is printed any more, not even what was ours before
            out.update(owned=False, ownRefusal="it is no longer wholly relay-e2e-admin's", waitFor=wait_for, reached=False,
                       waitedS=round(waited, 1))
            emit_op("session", out)
            return 1
        snap = got or snap
        reached, out["waitedS"] = bool(ok and t in ("suspended", "running", "ready", "purged")), round(waited, 1)
        out["waitFor"], out["reached"] = wait_for, reached
        out["observedAt"] = observed_at(snap) or out["observedAt"]
    sw = suspended_why_not(snap, worker)
    pw = purge_why_not(snap)
    out.update(owned=True, ownRefusal=None, session=session_view(snap), suspended=sw is None, suspendedWhyNot=sw,
               purged=not pw, purgeWhyNot=pw, blockers=blockers(snap), deletionCause=deletion_cause(snap),
               attempts=[attempt_view(a) for a in attempts],
               requests=[request_view(k, v) for k, v in sorted(requests_of(ref).items())],
               nativeReady=(None if not last else {"ready": native_ready_why_not(snap, last) is None,
                                                  "whyNot": native_ready_why_not(snap, last)}),
               sessionFinal=read_state()["sessionFinals"].get(ref), accounting=accounting_of(snap))
    emit_op("session", out)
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
    if not _uuid_s(worker):  # a request is recorded for exactly one worker (request_key)
        return refuse_op("the session names no current worker, or not a readable one: there is nothing to suspend")
    return run_request(win, session, "suspend", worker, wait_s, snap)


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


def resume_body(session: str, slot: str, a: dict, preview_doc: dict, interval: int) -> dict:
    """The body the container sends for attempt `a` (relay-e2e-call.py add_agent): rebuilt here to compare it with the
    stored one and with the container's sentBody."""
    return {"operationId": a["operationId"], "name": a["name"], "channelId": call_tools().CHANNEL, "slot": slot,
            "restoreFrom": {"workerId": a["sourceWorkerId"], "archiveId": a["archiveId"],
                            "sha256": preview_doc["selection"]["sha256"],
                            "acceptedOmissions": preview_doc["acceptedOmissions"], "mode": "native"},
            "sessionId": session, "captureIntervalSeconds": interval}


def reconcile_attempts(ref: str, snap: dict) -> list[dict]:
    """R5 and R6, before anything is refused, re-sent, replaced or added: every attempt not known to have been applied is
    compared with the hub's start jobs by its EXACT operation id. A job IS the proof that it was applied, whatever the
    answer said: Relay commits the Resume job before it approves the grant (start-jobs.ts:949-958), so a refusal, or a
    commit that came late, can leave one, and that attempt is open again (accepted). An uncertain attempt with no job
    becomes `lost` only when proven_lost holds."""
    for a in resume_attempts(ref):
        if a["status"] not in ("reserved", "uncertain", "refused", "lost"):
            continue
        job = attempt_job(snap, a)
        if job is not None:
            attempt_update(ref, a["n"], status="accepted", jobId=job.get("id"), workerId=job.get("workerId"),
                           firstResponse={"accepted": True, "via": "job"})
        elif proven_lost(a, snap):
            attempt_update(ref, a["n"], status="lost")
    return resume_attempts(ref)


def new_attempt_refusal(win: Window, session: str, snap: dict, doc: dict, digest: str) -> str | None:
    """Why no NEW resume attempt may be made with FILE: the session is strictly Suspended, and FILE is a clean native
    preview this workstation wrote for exactly its final archive and that archive's worker, recorded as this session's."""
    why = suspended_why_not(snap)
    if why:
        return f"the session is not Suspended ({why})"
    f, t = snap["final"], call_tools()
    if not preview_recorded(preview_key(win.installation, f["workerId"], f["id"]), digest):
        return ("FILE is not a file `restore-preview --out` wrote on this workstation for the session's final archive: "
                "run restore-preview of the suspended worker again")
    if read_state()["sessionFinals"].get(session_ref(win.installation, session)) != {
            "archiveId": f["id"], "sourceWorkerId": f["workerId"], "previewSha256": digest}:
        return ("FILE was not recorded as THIS session's final preview (restore-preview of the session's suspended "
                "worker, after Suspended)")
    if doc.get("archiveId") != f["id"]:
        return "FILE's archive is not the session's final archive"
    return t.preview_file_refusal(doc, win.installation, f["workerId"]) or (
        None if doc.get("mode") == "native" else "FILE is not a native preview")


def resume_recheck(win: Window, session: str, slot: str, a: dict, doc: dict, digest: str, never_sent: bool) -> str | None:
    """bound_call's recheck for a Resume, after the credentials: the session is still wholly the admin's, still strictly
    Suspended, in the slot and with the final archive, source worker and current worker attempt `a` names (a Resume that
    failed in between leaves the same final archive under another current worker, and native-ready compares the successor's
    predecessor); and, for an attempt that was never sent, FILE still passes every rule of a new one. An uncertain attempt
    that no longer fits is not sent again: had it been applied, its start job (committed with the Resuming state,
    start-jobs.ts:892-957) would have settled it before this; it keeps its id and its uncertainty either way."""
    why, now = own_session(session, win)
    if why:
        return why
    why = new_attempt_refusal(win, session, now, doc, digest) if never_sent else suspended_why_not(now)
    if why:
        return why if never_sent else f"the session is not Suspended ({why})"
    f = now["final"]
    if (now["session"].get("slot"), f.get("id"), f.get("workerId"), now["session"].get("currentWorkerId")) != (
            slot, a["archiveId"], a["sourceWorkerId"], a["predecessorWorkerId"]):
        return "the session's slot, current worker, final archive or its worker is no longer what the attempt names"
    return None


@locked()
def resume_in_window(cluster: str, session: str, preview: str, interval: int, new_attempt: bool, wait_s: int,
                     ready_wait_s: int, slot: str | None, restore_from: str | None) -> int:
    """R6. Every existing attempt is reconciled with the hub's start jobs BEFORE any state precheck. An open attempt
    (reserved, uncertain, accepted) is continued with the SAME id, FILE and stored body (a body that no longer equals
    the rebuilt one is never re-sent); only a conclusively unsent (reserved) one may be replaced, for another FILE or
    another current worker than it names, with a new id and name. A new attempt K = the persisted sequence + 1 needs
    new_attempt_refusal to be None and, after an ended attempt, --new-attempt. After the credentials, ownership, the
    Suspended evidence and the attempt's bindings are read once more (resume_recheck). The container fetches a fresh
    preview and sends nothing unless it equals FILE; it always runs with --wait-s 0 (the HTTP acceptance only). The host
    then polls the database: the start job running, then this attempt's native-ready (native_ready_why_not), each with
    its own observation time."""
    win = bound_window()
    if win is None:
        return 7
    if cluster != win.cluster:
        return refuse_op(f"this window is bound to {win.cluster}, not {cluster}")
    why, snap = own_session(session, win)
    if why:
        return refuse_op(why)
    s, t = snap["session"], call_tools()
    m = OWN_SLOT_RE.fullmatch(s.get("slot") or "")
    if not m or m.group(1) != win.installation[:8]:
        return refuse_op("the session's slot is not one of this installation's agent slots")
    doc, digest, why = load_preview(preview)
    if why is None and not (isinstance(doc, dict) and t._uuid(doc.get("archiveId"))):
        why = "FILE is not a restore-preview output"
    if why:
        return refuse_op(why)
    if slot is not None and slot != s["slot"]:
        return refuse_op("--slot is not the session's held slot")
    ref = session_ref(win.installation, session)
    attempts = reconcile_attempts(ref, snap)
    a = next((x for x in reversed(attempts) if x["status"] in OPEN_ATTEMPT), None)
    replaced = None
    # never sent, and the current worker it names is an earlier one: resume_recheck would refuse it in every run
    stale = a is not None and a["status"] == "reserved" and a["predecessorWorkerId"] != s.get("currentWorkerId")
    if a is not None and (stale or a["previewSha256"] != digest):
        if a["status"] != "reserved":
            return refuse_op(f"FILE is not the preview attempt {a['n']} was made with, and that attempt is "
                             f"{a['status']}: it may have been applied, so nothing replaces it")
        a, replaced = None, a
    if a is not None and new_attempt:
        return refuse_op(f"attempt {a['n']} is still open ({a['status']}): run `resume` without --new-attempt")
    # the optional assertion is checked against what the tool derives, on every path
    if restore_from is not None and restore_from != (a["sourceWorkerId"] if a else (snap.get("final") or {}).get("workerId")):
        return refuse_op("--restore-from is not the final archive's source worker")
    until = int(win.deadline - WRITE_MARGIN_S)
    if a is None or a["status"] != "accepted":  # something would be sent
        if time.time() >= until:
            log("refusing, nothing sent: the window is ending")
            return 7
        # A Delete or Suspend that may still be on its way would end the successor this Resume makes: settle it first. (A
        # fence would not: it only withdraws the grant of the worker it names, lifecycle.ts:645-665.)
        waiting = [k for k, r in sorted(requests_of(ref).items())
                   if r["kind"] != "fence" and resolve_request(k, r, snap)["status"] == "uncertain"]
        if waiting:
            return refuse_op(f"an earlier request of this session is uncertain ({', '.join(waiting)}) and could still end the "
                             "successor: only the hub's journal, or proof that it was lost, settles it (`close` deletes the "
                             "session either way)")
    out = head("resume", win, observed_at(snap))
    out.update(sessionId=session, sent=False, resend=False, accepted=None, done=False, accounting=accounting_of(snap),
               resolved=a["status"] if a else None)
    if a is None:
        last = attempts[-1] if attempts else None
        if last is not None and replaced is None and last["status"] != "lost" and not new_attempt:
            return refuse_op(f"attempt {last['n']} ended ({last['status']}): --new-attempt makes the next one")
        why = new_attempt_refusal(win, session, snap, doc, digest)
        if why:
            return refuse_op(why)
        n = len(attempts) + 1
        if n > 99:
            return refuse_op("too many attempts")
        if replaced is not None:
            attempt_update(ref, replaced["n"], status="lost", firstResponse={"unsent": True})
        f = snap["final"]
        a = {"n": n, "operationId": str(uuid.uuid4()), "name": f"pw-web-s{int(m.group(2)):02d}-a{n}", "body": None,
             "previewSha256": digest, "sourceWorkerId": f["workerId"], "archiveId": f["id"], "holder": win.holder,
             "status": "reserved", "jobId": None, "workerId": None, "firstResponse": None, "until": None,
             "dispatchedAt": None, "predecessorWorkerId": s.get("currentWorkerId"), "sentCount": 0, "superseded": False}
        a["body"] = resume_body(session, s["slot"], a, doc, interval)
        attempt_add(ref, a)
    out.update(operationId=a["operationId"], name=a["name"], attempt=a["n"], sourceWorkerId=a["sourceWorkerId"],
               archiveId=a["archiveId"], slot=s["slot"], jobId=a["jobId"], workerId=a["workerId"])

    def update(**fields) -> None:
        nonlocal a
        a = attempt_update(ref, a["n"], **fields)

    def fin(rc: int) -> int:
        out.update(request=attempt_view(a), jobId=a["jobId"], workerId=a["workerId"])
        emit_op("resume", out)
        return rc

    def uncertain(error: str) -> int:
        out.update(outcome="uncertain", error=error)
        log("AMBIGUOUS: the resume may or may not have been applied: run `resume` again with the same FILE (it re-sends "
            "the SAME attempt, id and body, or finds its start job)")
        return fin(1)
    if a["status"] in ("reserved", "uncertain"):
        if a["body"] != resume_body(session, s["slot"], a, doc, interval):
            return refuse_op("the stored request body no longer equals the rebuilt one (another --capture-interval-s, or "
                             "another tool version): not sent")
        if a["status"] == "uncertain" and sender_may_run(a):
            log(f"refusing, nothing sent: the earlier dispatch of this attempt may still be running or on its way (at most "
                f"{SEND_TIMEOUT_S + HTTP_TIMEOUT_S} s after it started, and while any call container runs): run the same "
                "command again after that")
            out.update(outcome="uncertain", error="earlier-sender-may-run")
            return fin(7)
        if a["status"] == "reserved":
            try:
                say({"op": "resume", "sessionId": session, "operationId": a["operationId"], "name": a["name"],
                     "attempt": a["n"], "dispatch": "next"})
            except (OSError, ValueError) as e:
                attempt_drop(ref, a["n"])
                log(f"cannot print the operation id ({type(e).__name__}): nothing sent")
                return 1
        before = {k: a[k] for k in DISPATCH_FIELDS}

        def recheck() -> str | None:
            why = resume_recheck(win, session, s["slot"], a, doc, digest, before["status"] == "reserved")
            if why:
                forget_session(out)  # what was read before it is not true any more, or not ours to print
            return why
        out["resend"] = a["sentCount"] > 0
        args = ("add-agent", cluster, "--operation-id", a["operationId"], "--slot", m.group(2), "--wait-s", "0",
                "--restore-from", a["sourceWorkerId"], "--restore-archive", a["archiveId"],
                "--restore-sha256", doc["selection"]["sha256"], "--restore-omissions", doc["acceptedOmissions"],
                "--restore-mode", "native", "--preview-digest", t.view_digest(doc), "--session-id", session,
                "--name-kind", "successor", "--attempt", str(a["n"]), "--capture-interval-s", str(interval))
        update(status="uncertain", sentCount=a["sentCount"] + 1, until=until, dispatchedAt=time.time())  # as send_request
        rc, res = bound_call(win, *args, write=True, recheck=recheck, timeout=SEND_TIMEOUT_S)
        _sent_out(out, res)
        out["replayed"] = t._bool(res.get("replayed"))
        fresh, st = res.get("preview"), _status(res)
        if isinstance(fresh, dict) and fresh != doc:
            out["differs"] = sorted(k for k in doc if doc.get(k) != fresh.get(k))
        job = res.get("job") if isinstance(res.get("job"), dict) else {}
        if res.get("sent") is False:
            # EXPLICIT evidence that nothing was sent this time: the attempt is exactly what it was. A never-sent one may
            # be replaced by a corrected FILE; one that was already uncertain may not.
            update(**before)
            if a["status"] == "uncertain":
                return uncertain("not-sent-again")
            out.update(accepted=False, outcome="not-sent", error="preview-blocked" if isinstance(fresh, dict)
                       and fresh.get("blocking") else "preview-differs" if out.get("differs") else "not-sent")
            return fin(rc or 1)
        if rc == 0 and res.get("sent") is True and st in (200, 202):
            if res.get("sentBody") != a["body"]:
                return uncertain("sent-body-differs")
            if not (_uuid_s(job.get("jobId")) and _uuid_s(job.get("workerId"))):
                return uncertain("no-definite-answer")
            update(status="accepted", jobId=job["jobId"], workerId=job["workerId"],
                   firstResponse={"status": st, "jobId": job["jobId"]})
        else:
            code = applicable_refusal("resume", res)
            if code is None:
                return uncertain(out.get("error") or "no-definite-answer")
            # A refusal is final only once the start jobs, read now by this exact operation id, show none: Relay commits
            # the job BEFORE the grant approval that may still refuse (start-jobs.ts:949-958).
            try:
                jobs = jobs_by_operation(win.installation, a["operationId"])
            except (Exception, SystemExit) as e:  # noqa: BLE001 - cannot tell: it stays uncertain
                log(f"cannot read the start jobs ({failure(e)})")
                return uncertain("refusal-not-reconciled")
            mine = [j for j in jobs if j.get("byAdmin") is True and j.get("installationId") == win.installation
                    and j.get("sessionId") == session]
            if jobs and len(mine) != len(jobs):
                return uncertain("refusal-not-reconciled")
            if not jobs and before["status"] == "uncertain":  # a retry's refusal says nothing about the earlier dispatch
                return uncertain(out["error"])
            if not jobs:
                update(status="refused", firstResponse={"status": st, "code": code})
                out.update(accepted=False, outcome="refused")
                return fin(1)
            update(status="accepted", jobId=mine[0].get("id"), workerId=mine[0].get("workerId"),
                   firstResponse={"accepted": True, "via": "job"})
            out["resolved"] = "accepted-by-job"
    out["accepted"] = True

    # phase 1: the start job running (or failing). phase 2: this attempt's native-ready. Both from the database.
    def job_pred(sn):
        j = attempt_job(sn, a)
        if j is not None and j.get("state") == "running":
            return True, "running"
        return (True, "failed") if attempt_failure(sn, a) else (False, None)

    def wait(pred, seconds):
        return wait_session(session, win.installation, pred, seconds, cap_epoch=win.deadline,
                            still=lambda: still_bound(win), one_read=True)
    ok, last, waited, tag = wait(job_pred, wait_s)
    outcome = tag if ok else "accepted" if wait_s == 0 else "timeout"
    if ok and tag == "running":
        out["jobRunningAt"] = observed_at(last)
        ok, seen, more, tag = wait(native_ready_predicate(a), ready_wait_s)
        last, waited, outcome = None if tag == NOT_OURS else seen or last, waited + more, tag if ok else "timeout"
        if outcome == "ready":
            out["nativeReadyAt"] = observed_at(last)
    out.update(waitedS=round(waited, 1), done=outcome == "ready", outcome=outcome, session=session_view(last))
    if last:
        j = attempt_job(last, a) or {}
        r = next((x for x in last.get("restores") or [] if x.get("workerId") == a["workerId"]), {})
        out.update(observedAt=observed_at(last), accounting=accounting_of(last),
                   jobState=_enum_or_unknown(j.get("state"), JOB_STATES),
                   nativeState=_enum_or_unknown(r.get("nativeState"), NATIVE_STATES),
                   nativeReadyWhyNot=native_ready_why_not(last, a))
    if tag == NOT_OURS:  # in either phase
        forget_session(out)
    if outcome == "ready":
        update(status="ready")
    elif outcome == "failed":
        update(status="failed")
        log("the resume attempt failed: once the session is Suspended again, `resume --new-attempt` makes the next one")
    else:
        log("accepted is not done: the database does not yet show native-ready; run `resume` again to keep waiting")
    return fin(0 if outcome == "ready" else 1)


# ---- PR2: strict settings/cap writes and one-shot refusal probes
# Optional extension of v2: old state files remain readable. These records are never pruned: an uncertain settings
# write has no server operation journal, and a probe must never silently become another launch on a later invocation.
ONCE_KINDS = ("session-settings-set", "session-settings-restore", "session-cap", "resume-probe", "add-capacity-probe")
ONCE_KEYS = REQUEST_KEYS | {"n", "installationId", "sessionId", "expectCode", "httpStatus", "httpCode", "jobId", "workerId"}
DEFAULT_SETTINGS = {"graceSeconds": 604800, "suspendedCap": None}
PR2_COMMON = SESSION_HEAD_KEYS + ("operationId", "request", "sent", "accepted", "status", "error", "outcome", "done")
OUTPUT_KEYS.update({
    "session-settings": frozenset(PR2_COMMON + ("action", "settings", "original", "defaults", "readBack", "restored")),
    "session-cap": frozenset(PR2_COMMON + ("sessionId", "seconds", "readBack", "session", "accounting")),
    **{op: frozenset(PR2_COMMON + ("sessionId", "expectCode", "actualCode", "expectedRefusal", "name", "slot",
                                  "jobId", "workerId")) for op in ("resume-probe", "add-capacity-probe")},
})


def once_ok(key, r) -> bool:
    if not (isinstance(r, dict) and set(r) == ONCE_KEYS and _uuid_s(key) and r["operationId"] == key
            and _nat0(r["n"]) and r["n"] > 0
            and r["kind"] in ONCE_KINDS and _full(HOLDER_RE, r["holder"])
            and r["installationId"] == INSTALLATIONS.get(holder_cluster(r["holder"]))
            and _opt(_uuid_s, r["sessionId"]) and _num(r["createdAt"]) and r["sentCount"] in (0, 1)
            and type(r["sentCount"]) is int and r["status"] in ("reserved", "uncertain", "accepted", "refused", "reconciled")
            and _first_ok(r["firstResponse"]) and _opt(_num, r["settledAt"])
            and _opt(lambda x: _nat0(x) and 100 <= x <= 599, r["httpStatus"])
            and _opt(lambda x: isinstance(x, str) and x in call_tools().HUB_CODES | {"unknown"}, r["httpCode"])
            and _opt(_uuid_s, r["jobId"]) and _opt(_uuid_s, r["workerId"])
            and (r["sentCount"] == 1 or all(r[k] is None for k in ("httpStatus", "httpCode", "jobId", "workerId")))
            and _dispatch_ok(dict(r, firstResponse={"accepted": True, "via": "job"})
                             if r["status"] == "accepted" and r["jobId"] and r["kind"].endswith("-probe") else r)
            and r["superseded"] is False):
        return False
    b, kind, t = r["body"], r["kind"], call_tools()
    if kind.startswith("session-settings-"):
        return (r["sessionId"] is None and r["expectCode"] is None and t.settings_body_ok(b)
                and r["jobId"] is None and r["workerId"] is None)
    if kind == "session-cap":
        return (_uuid_s(r["sessionId"]) and r["expectCode"] is None and t.cap_body_ok(b)
                and r["jobId"] is None and r["workerId"] is None)
    if not (isinstance(b, dict) and _uuid_s(b.get("channelId")) and b.get("operationId") == key
            and _full(NAME_RE, b.get("name")) and _full(OWN_SLOT_RE, b.get("slot"))
            and b["slot"].startswith(f"relay-{r['installationId'][:8]}-")
            and _nat0(b.get("captureIntervalSeconds"))
            and t.CAPTURE_INTERVAL[0] <= b["captureIntervalSeconds"] <= t.CAPTURE_INTERVAL[1]):
        return False
    if not re.fullmatch(rf"pw-web-s{b['slot'][-2:]}-a[1-9][0-9]?", b["name"]):
        return False
    if kind == "add-capacity-probe":
        return (set(b) == {"operationId", "name", "channelId", "slot", "captureIntervalSeconds"}
                and r["sessionId"] is None and r["expectCode"] == "slot_busy")
    rf = b.get("restoreFrom")
    return (_uuid_s(r["sessionId"]) and r["expectCode"] in REFUSAL_CODES["resume"] and isinstance(rf, dict)
            and _uuid_s(rf.get("workerId")) and _uuid_s(rf.get("archiveId"))
            and _body_ok(b, r["sessionId"], {"operationId": key, "name": b["name"],
                                           "sourceWorkerId": rf["workerId"], "archiveId": rf["archiveId"]}))


def pr2_state_ok(d) -> bool:
    if not (isinstance(d, dict) and set(d) == {"settings", "requests"}
            and isinstance(d["settings"], dict) and isinstance(d["requests"], dict)):
        return False
    return (all(once_ok(k, v) for k, v in d["requests"].items())
        and len({r["n"] for r in d["requests"].values()}) == len(d["requests"]) and all(
        _full(HOLDER_RE, k) and isinstance(v, dict)
        and set(v) == {"installationId", "original", "defaults", "last", "dirty"}
        and v["installationId"] == INSTALLATIONS.get(holder_cluster(k))
        and call_tools().settings_body_ok(v["original"]) and call_tools().settings_body_ok(v["last"])
        and type(v["defaults"]) is bool and type(v["dirty"]) is bool
        and (not v["defaults"] or v["original"] == DEFAULT_SETTINGS) for k, v in d["settings"].items()))


def pr2_state() -> dict:
    return read_state().get("pr2", {"settings": {}, "requests": {}})


def pr2_update(fn):
    return update_state(lambda d: fn(d.setdefault("pr2", {"settings": {}, "requests": {}})))


def once_update(r: dict, **fields) -> dict:
    def upd(d):
        rec = d["requests"][r["operationId"]]
        if rec["firstResponse"] is not None:
            fields.pop("firstResponse", None)
        rec.update(fields)
        if rec["status"] == "refused" and rec["settledAt"] is None:
            rec["settledAt"] = time.time()
        return dict(rec)
    return pr2_update(upd)


def once_records(win: Window, kind: str, session: str | None = None) -> list[dict]:
    return [r for r in pr2_state()["requests"].values() if r["installationId"] == win.installation
            and r["kind"] == kind and r["sessionId"] == session]


def once_request(win: Window, kind: str, body: dict, session: str | None = None,
                 expect: str | None = None) -> dict:
    op = body.get("operationId") or str(uuid.uuid4())
    r = dict(kind=kind, operationId=op, body=body, holder=win.holder, installationId=win.installation,
             sessionId=session, expectCode=expect, createdAt=time.time(), sentCount=0, status="reserved",
             firstResponse=None, settledAt=None, until=None, dispatchedAt=None, superseded=False,
             httpStatus=None, httpCode=None, jobId=None, workerId=None)
    def reserve(d):
        if op in d["requests"]:
            raise SystemExit("relay-e2e-window: this operation id is already recorded")
        # Ordering cannot depend on the wall clock (or JSON's sorted UUID keys): a clock step must never hide an
        # uncertain request behind an older accepted one and thereby permit a replacement dispatch.
        r["n"] = max((x["n"] for x in d["requests"].values()), default=0) + 1
        d["requests"][op] = r
    pr2_update(reserve)
    return r


def probe_jobs(win: Window, r: dict, out: dict) -> list[dict] | None:
    """The job committed by this operation, even if its HTTP response was lost or refused after grant approval."""
    try:
        jobs = jobs_by_operation(win.installation, r["operationId"])
        if any(j.get("byAdmin") is not True or j.get("installationId") != win.installation
               or not _uuid_s(j.get("id")) or not _uuid_s(j.get("workerId"))
               or not _opt(_uuid_s, j.get("sessionId"))
               or r["sessionId"] is not None and j.get("sessionId") != r["sessionId"] for j in jobs):
            raise ValueError("unclassified job")
        for j in jobs:
            if j.get("sessionId"):
                window_session_add(win.holder, j["sessionId"])
        if jobs:
            out.update(jobId=jobs[0]["id"], workerId=jobs[0]["workerId"])
        return jobs
    except (Exception, SystemExit) as e:
        log(f"cannot reconcile probe jobs ({failure(e)}); close enumerates owned resources")
        return None


def once_send(win: Window, r: dict, args, recheck, out: dict) -> tuple[dict, int]:
    """Never resend a dispatched PR2 request, even after the sender has gone. No absent journal proves a settings
    write lost. Probes deliberately test a refusal: retrying later could create work under changed conditions."""
    out.update(operationId=r["operationId"], sent=False)
    probe = r["kind"].endswith("-probe")
    if r["status"] != "reserved":
        if probe:
            out.update(jobId=r["jobId"], workerId=r["workerId"])
            if probe_jobs(win, r, out):
                r = once_update(r, status="accepted", jobId=out["jobId"], workerId=out["workerId"],
                                firstResponse={"accepted": True, "via": "job"})
        out.update(status=r["httpStatus"], accepted=True if r["status"] == "accepted" else
                   False if r["status"] == "refused" else None, outcome=r["status"])
        if r["httpCode"]:
            out["error"] = {"code": r["httpCode"]}
        return r, 7 if r["status"] == "uncertain" and sender_may_run(r) else 1
    try:
        say({"op": "request", "kind": r["kind"], "operationId": r["operationId"], "dispatch": "next"})
    except (OSError, ValueError):
        out.update(error="not-sent", outcome="not-sent")
        return r, 1
    r = once_update(r, status="uncertain", sentCount=1, until=int(win.deadline - WRITE_MARGIN_S),
                    dispatchedAt=time.time())
    rc, res = bound_call(win, *args, write=True, recheck=recheck, timeout=SEND_TIMEOUT_S)
    _sent_out(out, res)
    if res.get("sent") is False:
        r = once_update(r, status="reserved", sentCount=0, until=None, dispatchedAt=None)
        out.update(accepted=False, outcome="not-sent")
        return r, rc or 1
    st, code = _status(res), _hub_code(res)
    r = once_update(r, httpStatus=st if st is not None and 100 <= st <= 599 else None,
                    httpCode=call_tools()._known(code) if code is not None else None)
    job = res.get("job") if isinstance(res.get("job"), dict) else {}
    accepted = (res.get("sent") is True and st in (200, 202) and rc == 0 and
                (res.get("sentBody") == r["body"] and _uuid_s(job.get("jobId")) and _uuid_s(job.get("workerId"))
                 if probe else st == 200 and res.get("accepted") is True))
    # A probe's grant approval may fail AFTER committing a start job. The database, by this exact id, wins.
    if probe:
        jobs = probe_jobs(win, r, out)
        if jobs:
            accepted = True
        if not out.get("jobId"):
            out.update(jobId=_id(job.get("jobId")), workerId=_id(job.get("workerId")))
        r = once_update(r, jobId=out["jobId"], workerId=out["workerId"])
        if accepted and r["sessionId"]:
            window_session_add(win.holder, r["sessionId"])
    if accepted:
        first = {"accepted": True, "status": st} if st in (200, 202) else {"accepted": True, "via": "job"}
        r = once_update(r, status="accepted", firstResponse=first)
        out.update(accepted=True, outcome="accepted")
    elif (st is not None and 400 <= st < 500 and st not in (401, 403, 408, 429)
          and code in PR2_REFUSAL_CODES[r["kind"]] and (not probe or jobs == [])):
        r = once_update(r, status="refused", firstResponse={"status": st, "code": code})
        out.update(accepted=False, outcome="refused")
    else:
        out.update(accepted=None, outcome="uncertain")
    return r, rc or 1


PR2_REFUSAL_CODES = {
    "session-settings-set": frozenset(("durable_start_unavailable", "invalid_suspended_cap")),
    "session-settings-restore": frozenset(("durable_start_unavailable", "invalid_suspended_cap")),
    "session-cap": frozenset(("durable_start_unavailable", "session_cap_increase_forbidden", "suspended_cap_reached")),
    "resume-probe": REFUSAL_CODES["resume"],
    "add-capacity-probe": REFUSAL_CODES["resume"] | {"session_slots_held", "session_admission_conflict"},
}


def pr2_refuse(op: str, out: dict, why: str, rc: int = 2) -> int:
    log(f"refusing, nothing sent: {call_tools().safe_text(why)}")
    out.update(sent=False, accepted=False, done=False, error="local-refusal", outcome="not-sent")
    emit_op(op, out)
    return rc


def settings_read(installation: str) -> dict:
    d = db_read("session_settings", installation)
    if not (isinstance(d, dict) and set(d) == {"settings", "defaults", "observedAt", "slots"}
            and call_tools().settings_body_ok(d["settings"]) and type(d["defaults"]) is bool
            and _nat0(d["slots"]) and _iso(d["observedAt"])
            and (not d["defaults"] or d["settings"] == DEFAULT_SETTINGS)):
        raise ValueError("malformed settings snapshot")
    return d


def settings_cap_refusal(body: dict, snapshot: dict) -> str | None:
    limit = max(0, snapshot["slots"] - 1)
    if body["suspendedCap"] is not None and body["suspendedCap"] > limit:
        return f"--suspended-cap must be at most {limit} for this installation ({snapshot['slots']} non-draining agent slots)"
    return None


def settings_original_refusal(original: dict, snapshot: dict) -> str | None:
    if settings_cap_refusal(original, snapshot):
        return (f"recorded original suspendedCap {original['suspendedCap']} cannot be restored with "
                f"{snapshot['slots']} non-draining agent slots; restore is impossible until slots return, "
                "so do not change settings now")
    return None


def session_settings_in_window(action: str, cluster: str, grace=None, cap=None) -> int:
    win = bound_window()
    if win is None:
        return 7
    op, out = "session-settings", head("session-settings", win)
    out.update(action=action, sent=False, accepted=None, done=False, restored=False)
    if cluster != win.cluster:
        return pr2_refuse(op, out, f"this window is bound to {win.cluster}")
    body = {"graceSeconds": grace, "suspendedCap": cap}
    if action == "set" and not call_tools().settings_body_ok(body):
        return pr2_refuse(op, out, "--grace-seconds must be 0..2592000; --suspended-cap must be 0..15 or null")
    try:
        before = settings_read(win.installation)
    except (Exception, SystemExit) as e:
        return pr2_refuse(op, out, f"the settings read failed ({failure(e)})")
    out.update(observedAt=before["observedAt"], settings=before["settings"], defaults=before["defaults"])
    if action == "get":
        out.update(done=True, readBack=True, outcome="read")
        emit_op(op, out)
        return 0
    if action == "set" and (why := settings_cap_refusal(body, before)):
        return pr2_refuse(op, out, why)
    state = pr2_state()
    owner = win.holder
    pending = [h for h, s in state["settings"].items() if s["installationId"] == win.installation and s["dirty"]]
    if pending and pending != [owner]:
        if action != "restore" or len(pending) != 1:
            return pr2_refuse(op, out, "an earlier window has unrestored settings: restore those first")
        owner = pending[0]  # recovery after close/reaper; the original is never silently replaced
    saved = state["settings"].get(owner)
    if action == "restore" and saved is None:
        return pr2_refuse(op, out, "no original settings were recorded for this window")
    if saved is None:
        saved = dict(installationId=win.installation, original=before["settings"], defaults=before["defaults"],
                     last=before["settings"], dirty=False)
        pr2_update(lambda d: d["settings"].__setitem__(owner, saved))
    out["original"] = saved["original"]
    if action == "restore":
        body = saved["original"]
    kind = f"session-settings-{action}"
    records = [r for r in state["requests"].values() if r["installationId"] == win.installation
               and r["kind"].startswith("session-settings-")]
    last = max(records, key=lambda r: r["n"], default=None)
    if last and last["status"] in ("accepted", "uncertain") and before["settings"] == last["body"]:
        # A previous read-back may have failed (or the process died). This read verifies its pending body;
        # it does not prove HTTP acceptance or permit replacing an uncertain send.
        saved["last"] = before["settings"]
        pr2_update(lambda d: d["settings"][owner].update(last=saved["last"]))
    if last and last["status"] in ("uncertain", "reconciled"):
        # A restore is a compensating write, only after the earlier sender cannot send again and the value agrees.
        active = last["status"] == "uncertain" and (sender_may_run(last) or time.time() <= last["until"] + LOST_AFTER_S)
        if action == "restore" and last["kind"] == kind and not active and before["settings"] == body:
            def reconcile(d):
                rec = d["requests"][last["operationId"]]
                rec.update(status="reconciled", settledAt=rec["settledAt"] or time.time())
                d["settings"][owner].update(last=body, dirty=False)
                return dict(rec)
            last = pr2_update(reconcile)
            out.update(operationId=last["operationId"], request=last, readBack=True, restored=True, done=True,
                       outcome="restored-by-read")  # final state proved; HTTP acceptance is still unknown
            emit_op(op, out)
            return 0
        if last["status"] == "uncertain" and (action != "restore" or last["kind"] == kind or active):
            out.update(operationId=last["operationId"], request=last, outcome="uncertain", error="earlier-send-uncertain")
            emit_op(op, out)
            return 7 if active else 1
    if before["settings"] not in (saved["original"], saved["last"]):
        return pr2_refuse(op, out, "settings changed outside this window: refusing to overwrite them")
    if why := settings_cap_refusal(body, before):
        return pr2_refuse(op, out, why)
    if action == "set" and (why := settings_original_refusal(saved["original"], before)):
        return pr2_refuse(op, out, why)
    # A definite refusal applied nothing: retry with a fresh operation, preserving the refused record.
    r = last if (last and last["status"] != "refused" and last["holder"] == win.holder
                 and last["kind"] == kind and last["body"] == body) else None
    if r is None:
        r = once_request(win, kind, body)
    # Persist cleanup responsibility before dispatch, including a crash. The request keeps the pending body;
    # settings.last remains the last value verified by a database read, even if this write is refused or lost.
    pr2_update(lambda d: d["settings"][owner].update(dirty=True))
    # The timestamp necessarily changes between snapshots; compare only the stored settings and row/default status.
    def unchanged():
        fresh = settings_read(win.installation)
        if any(fresh[k] != before[k] for k in ("settings", "defaults")):
            return "settings changed before the write"
        if action == "set" and (why := settings_original_refusal(saved["original"], fresh)):
            return why
        return settings_cap_refusal(body, fresh)
    args = (op, cluster, "--grace-seconds", str(body["graceSeconds"]), "--suspended-cap",
            "null" if body["suspendedCap"] is None else str(body["suspendedCap"]))
    r, rc = once_send(win, r, args, unchanged, out)
    out["request"] = r
    try:
        after = settings_read(win.installation)
        out.update(observedAt=after["observedAt"], settings=after["settings"], defaults=after["defaults"],
                   readBack=after["settings"] == body)
        clean = after["settings"] == saved["original"] and r["status"] != "uncertain"
        def verified(d):
            d["settings"][owner]["dirty"] = not clean
            if out["readBack"] and r["status"] in ("accepted", "uncertain"):
                d["settings"][owner]["last"] = body
        pr2_update(verified)
        out["restored"] = clean
    except (Exception, SystemExit) as e:
        log(f"settings read-back failed ({failure(e)})")
        out.update(settings=None, defaults=None, observedAt=None, readBack=None, error="read-back-failed")
    out["done"] = r["status"] == "accepted" and out.get("readBack") is True
    if r["status"] == "accepted" and out.get("readBack") is False:
        out.update(error="read-back-mismatch", outcome="read-back-mismatch")
    emit_op(op, out)
    return 0 if out["done"] else rc


def cap_lowering_refusal(snap: dict, seconds: int) -> str | None:
    for value in (snap["session"].get("sessionCapSeconds"), snap.get("tenantCapSeconds")):
        if value is not None:
            if _dec(value) is None:
                return "the database cap cannot be read"
            if decimal.Decimal(value) < seconds:
                return "--seconds would increase the effective running cap"
    return None  # the hub also checks the configured global cap, which this snapshot does not contain


@locked()
def session_cap_in_window(cluster: str, session: str, seconds: int) -> int:
    win = bound_window()
    if win is None:
        return 7
    op, out, body = "session-cap", head("session-cap", win), {"seconds": seconds}
    out.update(sessionId=_id(session), seconds=seconds if call_tools().cap_body_ok(body) else None, done=False)
    if cluster != win.cluster or not _uuid_s(session) or not call_tools().cap_body_ok(body):
        return pr2_refuse(op, out, "requires the bound environment, a session UUID and positive safe-integer seconds")
    why, snap = own_session(session, win)
    if why:
        return pr2_refuse(op, out, why)
    out["observedAt"] = observed_at(snap)
    records = once_records(win, op, session)
    last = max(records, key=lambda r: r["n"], default=None)
    if last and last["status"] == "uncertain" and last["body"] != body:
        return pr2_refuse(op, out, "an earlier cap write is uncertain; it cannot be replaced")
    if (last is None or last["body"] != body or last["status"] == "reserved") and (why := cap_lowering_refusal(snap, seconds)):
        return pr2_refuse(op, out, why)
    r = last if last and last["body"] == body else once_request(win, op, body, session)
    def recheck():
        why, now = own_session(session, win)
        return why or cap_lowering_refusal(now, seconds)
    r, rc = once_send(win, r, (op, cluster, session, "--seconds", str(seconds)),
                      recheck, out)
    out["request"] = r
    why, after = own_session(session, win)
    if why:
        out.update(readBack=None, error="read-back-failed", observedAt=None)
    else:
        value = _dec(after["session"].get("sessionCapSeconds"))
        out.update(session=session_view(after), accounting=accounting_of(after), observedAt=observed_at(after),
                   readBack=value is not None and decimal.Decimal(value) == seconds)
    out["done"] = r["status"] == "accepted" and out.get("readBack") is True
    if r["status"] == "accepted" and out.get("readBack") is False:
        out.update(error="read-back-mismatch", outcome="read-back-mismatch")
    emit_op(op, out)
    return 0 if out["done"] else rc


def probe_preview(win: Window, session: str, source: str, doc: dict, digest: str) -> str | None:
    why, snap = own_session(session, win)
    if why:
        return why
    if read_state()["sessionFinals"].get(session_ref(win.installation, session)) != {
            "archiveId": doc.get("archiveId"), "sourceWorkerId": source, "previewSha256": digest}:
        return "FILE is not the recorded final preview of this session"
    if not preview_recorded(preview_key(win.installation, source, doc.get("archiveId")), digest):
        return "FILE is not a recorded restore-preview output"
    why = call_tools().preview_file_refusal(doc, win.installation, source)
    if why or doc.get("mode") != "native":
        return why or "FILE is not a native preview"
    # The deleted/deleting state is deliberately NOT prechecked: it is the refusal being measured. The source must
    # still be a wholly-owned member of this session, and the archive must remain readable and owned.
    if source not in {w.get("id") for w in snap.get("workers") or []}:
        return "the source worker is not in this session"
    return archive_row(doc["archiveId"], source, win)[0]


@locked()
def probe_in_window(op: str, cluster: str, slot: int, interval: int, session=None, source=None, preview=None,
                    expect="slot_busy") -> int:
    win = bound_window()
    if win is None:
        return 7
    out = head(op, win)
    out.update(sessionId=_id(session), expectCode=expect if expect in PR2_REFUSAL_CODES[op] else None, done=False)
    t = call_tools()
    if (cluster != win.cluster or slot not in range(1, 5) or type(slot) is not int
            or type(interval) is not int or not t.CAPTURE_INTERVAL[0] <= interval <= t.CAPTURE_INTERVAL[1]
            or expect not in PR2_REFUSAL_CODES[op]):
        return pr2_refuse(op, out, "invalid environment, slot, capture interval or expected refusal code")
    doc, digest = None, None
    if op == "resume-probe":
        if not _uuid_s(session) or not _uuid_s(source):
            return pr2_refuse(op, out, "SESSION and --restore-from must be lowercase UUIDs")
        doc, digest, why = load_preview(preview)
        if why or not isinstance(doc, dict):
            return pr2_refuse(op, out, why or "FILE is not a restore-preview output")
        why = probe_preview(win, session, source, doc, digest)
        if why:
            return pr2_refuse(op, out, why)
    records = [r for r in once_records(win, op, session) if r["holder"] == win.holder
               and r["body"]["slot"] == t.slot_name(win.installation, slot)]
    r = max(records, key=lambda r: r["n"], default=None)
    if r is None:
        try:
            active = {session_ref(win.installation, s["sessionId"]) for s in candidates_full(win.installation)["rows"]
                      if s["installationId"] == win.installation and s.get("unsettled") is not False}
        except (Exception, SystemExit) as e:
            return pr2_refuse(op, out, f"cannot enumerate active sessions ({failure(e)})")
        # Retained history spans installations and finished windows. Only live/held sessions' successors and this
        # window's reserved probe names consume suffixes; a journaled request above always keeps its original name.
        names = [a["name"] for ref, v in read_state()["resumes"].items() if ref in active for a in v["attempts"]]
        names += [r["body"].get("name", "") for r in pr2_state()["requests"].values()
                  if r["installationId"] == win.installation and r["holder"] == win.holder]
        n = max([int(m.group(1)) for name in names if
                 (m := re.fullmatch(rf"pw-web-s{slot:02d}-a([1-9][0-9]?)", name))] or [0]) + 1
        if n > 99:
            return pr2_refuse(op, out, "too many probe/successor names in this slot")
        body = dict(operationId=str(uuid.uuid4()), name=f"pw-web-s{slot:02d}-a{n}", channelId=t.CHANNEL,
                    slot=t.slot_name(win.installation, slot), captureIntervalSeconds=interval)
        if doc is not None:
            body = resume_body(session, body["slot"], dict(body, sourceWorkerId=source, archiveId=doc["archiveId"]),
                               doc, interval)
        r = once_request(win, op, body, session, expect)
    body = r["body"]
    if (r["expectCode"] != expect or body["captureIntervalSeconds"] != interval or doc is not None and
            body != resume_body(session, body["slot"], dict(body, sourceWorkerId=source, archiveId=doc["archiveId"]),
                                doc, interval)):
        return pr2_refuse(op, out, "the probe is already journaled with different arguments")
    out.update(name=body["name"], slot=body["slot"])
    args = ["add-agent", cluster, "--operation-id", r["operationId"], "--slot", str(slot), "--wait-s", "0",
            "--name-kind", "successor", "--attempt", body["name"].rsplit("a", 1)[1],
            "--capture-interval-s", str(interval)]
    if doc is not None:
        args += ["--session-id", session, "--restore-from", source, "--restore-archive", doc["archiveId"],
                 "--restore-sha256", doc["selection"]["sha256"], "--restore-omissions", doc["acceptedOmissions"],
                 "--restore-mode", "native", "--preview-digest", t.view_digest(doc)]
    r, rc = once_send(win, r, args, lambda: probe_preview(win, session, source, doc, digest) if doc else None, out)
    out.update(request=r, actualCode=r["httpCode"], observedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    out["expectedRefusal"] = r["status"] == "refused" and out["actualCode"] == expect
    out["done"] = out["expectedRefusal"]
    if r["status"] == "accepted":
        out.update(outcome="unexpected-acceptance", error="unexpected-acceptance")
        log("UNEXPECTED ACCEPTANCE: the refusal probe created work; close must clean up the owned resources")
    emit_op(op, out)
    return 0 if out["done"] else rc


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
    """Read only. Exit 1 when the durable sessions could not be fully accounted for (sessionsUnclassified: a mixed,
    unapproved or unresolvable one, or an installation that could not be read), or the state file could not: never a
    silent gap."""
    lease = Lease(*lease_tools())
    holder, exp, _ = lease.current()
    cj = json.loads(run(CTX + ["-n", "relay", "get", "cronjob", REAPER_CRONJOB, "-o", "json", "--ignore-not-found"])
                    or b"{}")
    src = psql("SELECT coalesce(string_agg(prosrc, ''), '') FROM pg_proc WHERE proname = 'relay_e2e_reap'")
    found = enumerate_sessions({v: k for k, v in INSTALLATIONS.items()})  # a failed read is one of its problems
    rc = 1 if found["problems"] else 0
    try:
        reqs = read_state()
        uncertain = sorted([k for k, v in reqs["requests"].items()
                            if v["status"] in ("reserved", "uncertain") and not v["superseded"]]
                           + [f"resume/{s}/{a['n']}" for s, r in reqs["resumes"].items() for a in r["attempts"]
                              if a["status"] in ("reserved", "uncertain") and not a["superseded"]])
    except SystemExit as e:
        uncertain, rc = f"unknown ({failure(e)})", 1
    emit({
        "tool": tool_digest(),
        "sessionsNotPurged": found["owned"],
        "sessionsUnclassified": [{k: p[k] for k in ("cluster", "sessionId", "why")} for p in found["problems"]],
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
    return rc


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
    pse.add_argument("session", nargs="?", default=None)
    pse.add_argument("--worker", default=None, help="the suspended worker the Suspended predicate is for; without "
                                                    "SESSION, the worker whose session is looked up")
    pse.add_argument("--wait-for", choices=SESSION_WAIT_FOR, default=None,
                     help="deleted waits for the PURGE, never for the state alone")
    pse.add_argument("--wait-s", type=int, default=300, help="0..900, default 300; 0: decided by the first read alone")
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
    ss = sub.add_parser("session-settings", help="read, change or restore installation session settings",
                        description="Read the database's settings and defaults flag. Set saves originals on first use; "
                        "set/restore send once and read back. Restore before close (leftovers make close exit 1). "
                        "Uncertain writes are never resent; restore can recover an earlier window's originals. "
                        "Verified restore recovery allows later sets without claiming HTTP acceptance.")
    ss_sub = ss.add_subparsers(dest="settings_action", required=True)
    for action in ("get", "set", "restore"):
        sp = ss_sub.add_parser(action, help={"get": "read only: current settings and whether the row is absent",
            "set": "save originals, send once, then read back", "restore": "restore recorded originals and read back"}[action])
        sp.add_argument("cluster", choices=sorted(INSTALLATIONS), metavar="ENV")
        if action == "set":
            sp.add_argument("--grace-seconds", type=int, required=True, metavar="N", help="0..2592000; future suspensions")
            sp.add_argument("--suspended-cap", required=True, metavar="N|null",
                            help="0..15 or null; checked locally against max(0, non-draining agent slots minus one)")
    sc = sub.add_parser("session-cap", help="lower one owned session's cumulative running cap; read back",
                        description="Send one cap-lowering request for a wholly-owned session; rc 0 only after database "
                        "read-back matches. An uncertain request is never resent or replaced.")
    sc.add_argument("cluster", choices=sorted(INSTALLATIONS), metavar="ENV")
    sc.add_argument("session", metavar="SESSION")
    sc.add_argument("--seconds", type=int, required=True, metavar="S", help="positive safe integer; hub enforces lowering only")
    for name in ("resume-probe", "add-capacity-probe"):
        pp = sub.add_parser(name, help="send one expected refusal; unexpected work is cleaned by close",
            description="Send once; rc 0 only for the expected coded refusal. Print actual status/code. Unexpected "
            "acceptance exits 1 and leaves owned work for close. Re-running observes the journal, never resends." +
            (" Requires this session's recorded native final preview; state conflicts are checked by the hub."
             if name == "resume-probe" else " Ordinary Add with a distinct tool-owned name and id; expects slot_busy."))
        pp.add_argument("cluster", choices=sorted(INSTALLATIONS), metavar="ENV")
        if name == "resume-probe":
            pp.add_argument("session", metavar="SESSION")
            pp.add_argument("--restore-from", required=True, metavar="WORKER")
            pp.add_argument("--preview", required=True, metavar="FILE")
            pp.add_argument("--expect-code", required=True, metavar="CODE", help="a known Resume refusal code")
        pp.add_argument("--slot", type=int, required=True, metavar="N", help="agent slot number, 1..4")
        pp.add_argument("--capture-interval-s", type=int, default=cap_lo, metavar="N", help=f"{cap_lo}..{cap_hi}")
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
        if a.session is None and not (a.cmd == "session" and a.worker is not None):
            p.error("SESSION is required (only `session --worker WORKER` may omit it)")
        if a.session is not None and not UUID_RE.match(a.session):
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
    if a.cmd == "session-settings":
        cap = getattr(a, "suspended_cap", None)
        if cap is not None and cap != "null":
            try:
                cap = int(cap)
            except ValueError:
                cap = -1  # the operation emits a checked local refusal
        else:
            cap = None
        fn = session_settings_in_window if a.settings_action == "get" else locked()(session_settings_in_window)
        return fn(a.settings_action, a.cluster, getattr(a, "grace_seconds", None), cap)
    if a.cmd == "session-cap":
        return session_cap_in_window(a.cluster, a.session, a.seconds)
    if a.cmd == "resume-probe":
        return probe_in_window(a.cmd, a.cluster, a.slot, a.capture_interval_s, a.session, a.restore_from,
                               a.preview, a.expect_code)
    if a.cmd == "add-capacity-probe":
        return probe_in_window(a.cmd, a.cluster, a.slot, a.capture_interval_s)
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
