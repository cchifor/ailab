#!/usr/bin/env python3
"""The allowlisted Relay calls of one e2e validation window, as the automation identity `relay-e2e-admin`.

Runs inside a pinned python image (stdlib only), started ONLY by scripts/relay-e2e-window.py, which grants the
identity its Relay admin membership for the window and deletes it, with every session of it, when the window
closes. The password alone grants nothing: the identity holds no membership at rest, and the reaper
(relay-e2e-reaper) deletes any membership it finds while no window holds the Lease `relay-e2e-window`.

    printf '%s\n' "$PASSWORD" | relay-e2e-call.py --username EMAIL OP [ARGS]

OPs (the allowlist; nothing else is reachable). The installation, channel and agent name are pinned here:
    me                                  the signed-in actor (must be admin, under EXPECTED_NAME)
    sessions CLUSTER                    GET the durable sessions (v0.25, viewer list; names as digests; an item that is no
                                        session view stays as null, and the window then publishes nothing of the list)
    session-action CLUSTER SESSION --action suspend|delete --operation-id UUID --until EPOCH
                                        ONE POST of a session Suspend or Delete; {accepted} is never "done"
    add-agent ... --session-id S --name-kind successor --attempt K   a Resume (native restore of the session's final)
    (revoke-agent and slot-access now also need --until: every write is bounded)
    add-agent CLUSTER --operation-id UUID --until EPOCH [--slot N] [--restore-from WORKER]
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
    stop-agent CLUSTER WORKER --operation-id UUID --until EPOCH [--wait-s N]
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
Acceptance 2a (Relay v0.24.0; relay-e2e-window.py checks the window, the worker's and archive's ownership in the hub
database and the Lease before it starts any of these, under its workstation lock; every WRITE_OPS op, add-agent and
stop-agent included, REQUIRES --until EPOCH, the window's deadline less WRITE_MARGIN_S, and nothing is sent at or
after it: the check runs immediately before the HTTP write, after any read the op makes first):
    add-agent ... [--capture-interval-s N] [--restore-from WORKER --restore-archive ID --restore-sha256 HEX
               --restore-omissions HEX --restore-mode native|files-only --preview-digest HEX]
                                        captureIntervalSeconds N (900..2147483647, packages/contracts/worker-archive.ts:9).
                                        With --preview-digest: GET a FRESH restore preview first and send nothing unless
                                        its safe view hashes to HEX (the FILE restore-preview wrote) and it has no blocking
                                        refusal; then restoreFrom {workerId, archiveId, sha256, acceptedOmissions, mode}
    capture-now CLUSTER WORKER --archive-id ID --until EPOCH
                                        POST /api/clusters/agents/WORKER/captures {archiveId} (agent-archives/admin.ts:559):
                                        ONE request, never retried; the id comes from the caller, which printed it first
    captures CLUSTER WORKER [--archive ID]
                                        GET .../captures (admin.ts:592) or .../captures/ID (admin.ts:579)
    restore-preview CLUSTER WORKER --archive ID [--mode native|files-only]
                                        GET /api/clusters/environments/INSTALLATION/agents/WORKER/restore-preview?archiveId=
                                        (admin.ts:662): the selection exactly as the hub froze it, and the blocking refusals
    pin CLUSTER WORKER ARCHIVE --until EPOCH
                                        POST /api/clusters/agents/WORKER/archives/ARCHIVE/pins {} (admin.ts:699)
    unpin CLUSTER WORKER ARCHIVE PIN --until EPOCH
                                        DELETE .../pins/PIN (admin.ts:711); the hub releases manual pins only
    remove-agent CLUSTER WORKER --operation-id UUID --until EPOCH
                                        POST /api/clusters/agents/WORKER/remove {operationId} (routes.ts:648); the window
                                        confirms the deletion from the database
Every value printed is whitelisted AND checked for its shape (ids, enums, times, sizes, digests). An identifier is
printed only in the hub's exact format (UUIDs as UUIDs, relay-<inst8>-sNN slots, coded failures); an opaque one (the
recovery's session id and path, an agent name this tool did not give) only as `sha256:<first 12 hex>` of it.
A refused answer of ANY op (revise, saved-work and download-archive included) is reduced to its code when the v0.24.0
source sends it (HUB_CODES), else {"code": "unknown", "status": N}. No op prints a message, URL or token. A failed
sign-in prints "login-failed", another failed call "call-failed": never the text of either.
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
AGENT_FIELDS = ("workerId", "name", "grantId", "slot", "channelId", "state", "authorityWithdrawnAt", "deletedAt",
                "pendingOperationIds")
REVISE_RELEASES = ("current", "keep", "applied")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
REVISE_ROLES = ("agent", "runtime", "proxy", "canary")
STOP_FIELDS = AGENT_FIELDS + ("leaseExpiresAt", "absoluteExpiresAt", "endReason")
ENDED_STATES = ("terminated", "deleted")  # lifecycle.ts agentState: no live lease and the authority withdrawn
RESTORE_REFUSALS = ("restore_source_running", "restore_source_starting", "restore_nothing_saved",
                     "restore_source_not_found",
                     # v0.24.0 agent-archives/restore-selection.ts checkSelectionApproval: an explicit selection
                     "restore_capture_unavailable", "restore_capture_changed", "restore_incompatible")
# Every error code the v0.24.0 server source (server/**/*.ts at 7f3b7dbc, tests excluded) throws or sets: the code
# argument of HttpError, TemporarilyUnavailable and requireValue (and their defaults REQUEST_FAILED, NOT_FOUND), of the
# conflict()-style helpers, RateLimited's rate_limited, and the revise preview's blocking and warning rows. A refused
# answer of ANY op prints its code only when it is one of these, and otherwise {"code": "unknown", "status": N}: no
# message, error text or detail the hub sends is ever printed.
HUB_CODES = frozenset({
    "CHANGED", "CLAIMED", "EMAIL_UNVERIFIED", "ERR_GATE_SELFTEST_OUTPUT", "EVENT_GAP", "FEATURE_UNAVAILABLE",
    "FORBIDDEN", "NOT_FOUND", "NOT_OPEN", "ORIGIN_DENIED", "PLUGIN_UNAVAILABLE", "REQUEST_FAILED",
    "ROUTER_UNAVAILABLE", "SLOW_DOWN", "UNAUTHENTICATED", "UNAVAILABLE", "USER_CHANGED", "action_not_granted",
    "activation_required", "activity_access_changed", "activity_busy", "activity_count_overflow",
    "activity_timeout", "agent_config_stale", "agent_upgrade_required", "approver_invalid",
    "archive_authority_refused", "archive_body_deadline", "archive_chunk_length", "archive_invalid_request",
    "archive_not_found", "archive_pinned", "archive_public_path", "archive_recovery_required",
    "archive_recovery_unsupported", "archive_size_cap", "archive_system_pin", "archive_unavailable",
    "archives_unavailable", "authority_expired", "authority_unavailable", "bootstrap_binding_mismatch",
    "bootstrap_evidence_refused", "bootstrap_evidence_unavailable", "bootstrap_exists", "bootstrap_revoked",
    "bootstrap_unavailable", "budget_exhausted", "budget_unavailable", "build_cancelled", "bus_off",
    "bus_read_timeout", "cancelled", "candidate_challenge_expired", "capture_busy", "capture_ending",
    "capture_not_requested", "capture_not_running", "capture_unsupported", "changed", "check_in_progress",
    "claim_limit", "claim_rate", "claim_role", "claim_tenant", "cluster_binding_mismatch",
    "cluster_binding_superseded", "cluster_liveness_failed", "cluster_not_ready", "cluster_paused",
    "cluster_release_unavailable", "cluster_router_refusal_unrecorded", "cluster_router_sweep_stalled",
    "cluster_start_job_failed", "connect_code_required", "connect_policy_limits_required", "connect_quota",
    "copy_failed", "counter_replayed", "creation_policy_exhausted", "creation_policy_expiry",
    "creation_policy_invalid", "creation_policy_unavailable", "deadline_reached", "definition_draining",
    "definition_not_applied", "digest_mismatch", "digest_unknown", "disclosure_required", "drain_conflict",
    "durable_start_unavailable", "enrollment_consumed", "epoch_exhausted", "escrow_conflict", "fence_mismatch",
    "fence_required", "git_failed", "git_not_allowed", "git_unavailable", "grant_revoked", "grant_unavailable",
    "harness_change", "harness_unavailable", "import_failed", "incarnation_mismatch", "incarnation_reused",
    "inference_binding_refused", "inference_meter_unavailable", "installation_authority_lost",
    "installation_exists", "installation_revoked", "installation_unauthenticated", "instructions_runtime_required",
    "instructions_unavailable", "internal_unavailable", "invalid_cursor", "invalid_public_key", "invalid_request",
    "invalid_response", "invalid_session_period", "job_cancelled", "kill_switch", "label_reserved", "label_taken",
    "lease_expired", "lease_unavailable", "lifetime_needs_renderer_5", "lifetime_reached",
    "management_credential_invalid", "management_scope_denied", "management_worker_limit", "name_reserved",
    "name_taken", "needs_click", "network_change_needs_drain", "no_recipients", "no_slot_with_access", "not_found",
    "nothing_to_retry", "nothing_to_revert", "operation_binding_mismatch", "operation_conflict",
    "operation_mismatch", "operation_reused", "operations_unsettled", "origin_denied", "owner_not_member",
    "pairing_not_found", "pod_failed", "policy_changed", "pool_binding_stale", "pool_revision_invalid",
    "pool_revision_not_additive", "pool_revision_not_resize", "pool_revision_not_revised", "predecessor_limit",
    "private_probe_unconfigured", "profile_changed", "protected_bootstrap_required", "provenance_bootstrap_held",
    "provider_identity_mismatch", "provider_response_invalid", "provider_unavailable", "provider_unsupported",
    "proxy_roll", "public_suffix_list_unavailable", "queued_starts_retry", "quota_exceeded", "rate_limited",
    "recipient_unavailable", "recovery_generation_unavailable", "recovery_required", "relay_environment_host",
    "release_changed", "release_downgrade", "remote_conflict", "remote_denied", "remote_missing",
    "remote_unavailable", "render_failed", "renderer_capped_by_pairing_tool", "renderer_downgrade",
    "renderer_unavailable", "renderer_upgrade_path", "reply_unavailable", "request_approved", "request_exists",
    "request_expired", "request_state", "rerender_failed", "restore_capacity", "restore_capture_changed",
    "restore_capture_unavailable", "restore_incompatible", "restore_invalid_request", "restore_nothing_saved",
    "restore_source_not_found", "restore_source_running", "restore_source_starting", "resume_in_progress",
    "retained_purge_unavailable", "retained_replacement_unavailable", "retained_stop_required",
    "retained_transfer_unsupported", "retry_limit", "retry_unsettled", "reveal_unavailable", "revert_tool_applied",
    "revert_unavailable", "revision_conflict", "revision_not_verified", "revision_unchanged", "revoked",
    "router_grant_denied", "router_key_budget", "router_key_budget_unknown", "router_key_budget_unread",
    "router_key_capacity", "router_key_capacity_exceeded", "router_key_limit", "router_lifetime_ceiling",
    "router_unavailable", "runtime_digest_without_image", "runtime_hub_ca_mismatch", "runtime_hub_mismatch",
    "runtime_original_unavailable", "runtime_unavailable", "scope_changed", "search_disabled", "search_failed",
    "search_not_allowed", "search_timeout", "search_unavailable", "session_admission_conflict",
    "session_cap_increase_forbidden", "session_purge_required", "session_replacement_unavailable",
    "session_worker_mismatch", "slot_access_changed", "slot_access_differs", "slot_busy", "slot_disabled",
    "slot_egress_required", "slot_egress_unavailable", "slot_enabled", "slot_mismatch", "slot_not_found",
    "slots_not_empty", "slow_down", "stale_challenge", "stale_incarnation", "team_needs_project",
    "template_archived", "template_available", "template_exists", "template_invalid", "template_limit",
    "template_not_available", "template_pin_missing", "template_seeded", "template_too_large",
    "too_many_recipients", "tool_unauthenticated", "unauthenticated", "unavailable", "unsupported",
    "unsupported_media_type", "view_required", "vm_phase_unavailable", "vm_trial_unavailable",
    "worker_access_target_changed", "worker_access_unavailable", "worker_accounting_invariant",
    "worker_budget_authority_unavailable", "worker_budget_ledger_unavailable", "worker_budget_observer_unavailable",
    "worker_candidate_pending", "worker_candidate_unavailable", "worker_conflict", "worker_exists",
    "worker_inference_unavailable", "worker_instructions_unavailable", "worker_limit",
    "worker_ordinary_canary_request_invalid", "worker_ordinary_canary_unavailable", "worker_profile_unavailable",
    "worker_provenance_authority_unavailable", "worker_provenance_unavailable", "worker_qualification_unavailable",
    "worker_runtime_sessions_unavailable", "worker_session_authority_unavailable",
    "worker_source_authority_unavailable", "worker_source_unavailable", "worker_unavailable",
    "worker_vm_qualification_unavailable", "worker_vm_source_unavailable", "workspace_accounting_unavailable",
    "workspace_ledger_conflict", "workspace_ledger_invalid", "workspace_ledger_unavailable", "workspace_name",
    "workspace_required",
})
# Regenerated for v0.25 (release/v0.25, fef114bb59f9, server/**/*.ts, tests excluded): every code above is still
# present there (none removed), and these are new, or class-defined codes (super(status, message, "code") of a subclass,
# `HttpError` defaults) the v0.24.0 extraction missed. session_cap_reached is thrown by v0.24.0 too, through
# SessionCapReached's super(409, ..., "session_cap_reached") (server/workers/clusters/sessions.ts:10-18).
HUB_CODES_V025 = frozenset({
    "GATEWAY_DENIED", "GATEWAY_UNAVAILABLE", "admin_approved_access", "busy", "cluster_tool_outdated",
    "invalid_session_end", "invalid_suspended_cap", "issuance_disabled", "member_paused", "member_removed",
    "network_profile_unavailable", "not_owner", "previously_decided", "self_approval_refused",
    "self_approve_available", "session_cap_reached", "session_capture_required", "session_deletion_due",
    "session_resume_required", "session_slot_mismatch", "session_slots_held", "session_state_conflict",
    "suspended_cap_reached", "template_digest_mismatch", "worker_authority_unreachable",
    "worker_provenance_required",
})
HUB_CODES = HUB_CODES | HUB_CODES_V025
CAPTURE_INTERVAL = (900, 2_147_483_647)  # v0.24.0 packages/contracts/worker-archive.ts:9 CaptureIntervalSeconds
RESTORE_MODES = ("native", "files-only")  # v0.24.0 packages/contracts/clusters.ts:837
PIN_KINDS = ("final", "manual", "restore", "session")  # v0.24.0 migrations/118_agent_archive_pins.sql:12
CAPTURE_OUTCOMES = ("queued", "capturing", "sealing", "saved", "refused", "failed")  # worker-archive.ts:13
RECOVERY_STATUSES = ("unknown", "usable", "unusable")
AGENT_STATES = ("starting", "running", "stopping", "terminated", "deleted", "unknown")  # clusters.ts:882
END_REASONS = ("lifetime_reached", "lease_expired", "pod_failed", "router_grant_denied", "router_key_limit")
JOB_STATES = ("queued", "approved", "admitting", "starting", "running", "retrying", "failed", "cancelled")
MAX_UNTIL_S = 45 * 60 + 60  # --until (a window's deadline) lies at most a 45-minute window (and clock skew) away
LATE = "the window's deadline has passed: nothing sent"
SAVED_PAGES = 10  # pages of up to 200 source agents
DONE_JOB = ("running", "failed", "cancelled")
POLL_S = 10
UA = "relay-e2e-call/1 (ailab e2e validation window)"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
SEMVER_RE = re.compile(r"^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$")
# Identifiers are printed only in the hub's exact format, and a value the hub defines as opaque (no UUID) never is:
#   UUIDs as UUIDs; slot names as the hub makes them (relay-<inst8>-sNN: infrastructure-protocol/cluster-pairing.ts:47);
#   an archive failure code in its CHECK format (^[a-z-]{1,32}$: migrations/113_agent_archives.sql:25, lower case and
#   hyphens only); a job failure code only from HUB_CODES; an agent name only when it is one this tool gives
#   (AGENT_NAME, pw-web-sNN). The hub's own agent name (any text, AddClusterAgent: clusters.ts:800) and the recovery's
#   session id and path (worker-archive.ts:48-62) are opaque: only `sha256:<first 12 hex>` of them is printed.
# (A 43-character base64url credential, Relay's own format, fits [a-zA-Z0-9_-]{1,128}, the session id's format.)
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")  # worker-archive.ts:59-62 ArchiveRecovery.sessionId
SESSION_PATH_BAD_RE = re.compile(r"[\x00-\x1f\\]")  # worker-archive.ts:55
FAILURE_CODE_RE = re.compile(r"^[a-z-]{1,32}$")  # agent_archives.failure_code's CHECK (migrations/113)
# AGENT_NAME, add_agent's pw-web-sNN and a resume's successor pw-web-sNN-aK (K = the persisted attempt number)
OWN_NAME_RE = re.compile(r"^(?:pw-validate-1|pw-web-s[0-9]{2}(?:-a[0-9]{1,2})?)$")
SLOT_NAME_RE = re.compile(r"^relay-[0-9a-f]{8}-s[0-9]{2}$")  # cluster-pairing.ts:47
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{12}$")  # what opaque() prints
# The revise preview's and the slot and saved-work views' formats (packages/contracts/clusters.ts, agent-git.ts)
IMAGE_REF_RE = re.compile(r"^[a-z0-9][a-z0-9._/:-]*@sha256:[a-f0-9]{64}$")  # clusters.ts:30-33 (at most 512)
RELEASE_VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?$")  # clusters.ts:426
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")  # clusters.ts:427
RENDERER_RE = re.compile(r"^[1-9][0-9]{0,8}$")  # clusters.ts:120
REVISE_KINDS = ("definition-only", "pool", "policy", "revert")  # clusters.ts:1263-1264
SLOT_MODES = ("relay", "listed", "internet")  # clusters.ts:197
EGRESS_HOST_RE = re.compile(r"^(?:\*\.)?(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
# (clusters.ts:163-169 EgressHost, and SlotEgressHost's `*.` wildcard: clusters.ts:186-190)
ARCHIVE_REASONS = ("periodic", "warn", "final", "on-demand")  # agent-git.ts:34
SESSION_STATES = ("active", "ended")  # agent-git.ts:53
# Withheld from any free text this tool forwards (the sign-out report, the window's copy of an argument refusal; a
# sign-in or call failure is only ever a fixed category, "login-failed" or "call-failed"): the WHOLE value of a Cookie,
# Set-Cookie or Authorization header (to the end of the line), URLs, bearer and key=value credentials
# (`"access_token": "X"` too), and long opaque runs.
UNSAFE_RE = re.compile(r"\b(?:set-cookie|cookie|proxy-authorization|authorization)\b[\"']?\s*[:=][^\r\n]*"
                       r"|[A-Za-z][A-Za-z0-9+.-]*://\S*"
                       r"|[^\s=&;,'\"]*(?:token|cookie|session|secret|passw|key|auth|code|state|sig)[^\s=&;,'\"]*"
                       r"[\"']?\s*[=:]\s*[\"']?(?:(?:bearer|basic)\s+)?[^\s&;,'\"]+"
                       r"|\b(?:bearer|basic)\s+\S+|[A-Za-z0-9_+-]{40,}={0,2}", re.I)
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


def items(o) -> list:
    """Both list routes answer {"items": [...]} (lifecycle.ts listClusterAgents, listStartJobs)."""
    rows = o.get("items") if isinstance(o, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def find_job(jobs, job_id):
    return next((j for j in items(jobs) if j.get("jobId") == job_id), None)


# ---------------------------------------------------------------- typed whitelists: a value of the wrong shape is None
def _match(v, rx):
    return v if isinstance(v, str) and rx.fullmatch(v) else None  # fullmatch: no trailing newline either


def _uuid(v):
    return _match(v, UUID_RE)


def _enum(v, allowed):
    return v if isinstance(v, str) and v in allowed else None


def _bool(v):
    return v if isinstance(v, bool) else None


def _nat(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _ms(v):
    """A time in Unix ms (the hub's views), or None."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def opaque(v) -> str | None:
    """An opaque value the hub defines (not a UUID): never printed, only `sha256:<first 12 hex>` of it."""
    return "sha256:" + hashlib.sha256(v.encode("utf-8", "surrogatepass")).hexdigest()[:12] if isinstance(v, str) \
        else None


def _name(v) -> str | None:
    """An agent name: as is when it is one this tool gives, else its digest (the hub's names are any text)."""
    if not isinstance(v, str) or not 1 <= len(v) <= 64:
        return None
    return v if OWN_NAME_RE.fullmatch(v) else opaque(v)


def _slot(v) -> str | None:
    return _match(v, SLOT_NAME_RE)


def _job_code(v) -> str | None:
    """A start job's failure code: only a code HUB_CODES lists ("unknown" otherwise), never the hub's free string."""
    return None if v is None else _known(v)


def safe_text(s, limit: int = 300) -> str:
    """Free text with header values, URLs and credentials withheld."""
    return UNSAFE_RE.sub("<withheld>", str(s))[:limit]


def _known(c) -> str:
    return c if isinstance(c, str) and c in HUB_CODES else "unknown"


def _refusal(body, status) -> dict:
    """A refused answer of any op reduced to its code, and only a code HUB_CODES lists; anything else (no code, another
    one, no JSON body) is {"code": "unknown", "status": N}. Never the body, its message, error text or details."""
    c = body.get("code") if isinstance(body, dict) else None
    if _known(c) != "unknown":
        return {"code": c}
    return {"code": "unknown", "status": status if isinstance(status, int) and not isinstance(status, bool) else None}


AGENT_CHECKS = {"workerId": _uuid, "grantId": _uuid, "channelId": _uuid, "name": _name,
                "slot": _slot, "state": lambda v: _enum(v, AGENT_STATES),
                "authorityWithdrawnAt": _ms, "deletedAt": _ms, "leaseExpiresAt": _ms, "absoluteExpiresAt": _ms,
                "endReason": lambda v: _enum(v, END_REASONS),
                "pendingOperationIds": lambda v: [x for x in v if _uuid(x)] if isinstance(v, list) else None}


def agent_view(row, fields=AGENT_FIELDS) -> dict | None:
    """ClusterAgentView (clusters.ts:900) reduced to `fields`, each checked for its shape."""
    return {k: AGENT_CHECKS[k](row.get(k)) for k in fields} if isinstance(row, dict) else None


def job_view(job) -> dict | None:
    """ClusterStartJobView (clusters.ts:856) reduced to JOB_FIELDS; a failure keeps its code only."""
    if not isinstance(job, dict):
        return None
    f = job.get("failure")
    return {"jobId": _uuid(job.get("jobId")), "installationId": _uuid(job.get("installationId")),
            "workerId": _uuid(job.get("workerId")), "grantId": _uuid(job.get("grantId")),
            "channelId": _uuid(job.get("channelId")), "name": _name(job.get("name")),
            "state": _enum(job.get("state"), JOB_STATES), "attempt": _nat(job.get("attempt")),
            "slot": _slot(job.get("slot")), "requestedSlot": _slot(job.get("requestedSlot")),
            "failure": {"code": _job_code(f.get("code"))} if isinstance(f, dict) else None,
            "createdAt": _ms(job.get("createdAt")), "updatedAt": _ms(job.get("updatedAt")),
            "templateId": _uuid(job.get("templateId"))}


def capture_view(o) -> dict | None:
    """CaptureOutcome (packages/contracts/worker-archive.ts:11), checked field by field; None without its id."""
    if not isinstance(o, dict) or not _uuid(o.get("archiveId")):
        return None
    return {"archiveId": o["archiveId"], "outcome": _enum(o.get("outcome"), CAPTURE_OUTCOMES),
            "code": _match(o.get("code"), FAILURE_CODE_RE), "requestedAt": _match(o.get("requestedAt"), ISO_RE),
            "capturedAt": _match(o.get("capturedAt"), ISO_RE),
            "recoveryStatus": _enum(o.get("recoveryStatus"), RECOVERY_STATUSES), "available": _bool(o.get("available"))}


def capture_answer(o, archive_id: str) -> tuple[dict | None, str | None]:
    """(the view, why it is no answer for archive_id): the ONE check of a capture answer, shared by the POST
    (capture-now), the single-capture GET (captures --archive) and relay-e2e-window.py. It answers for archive_id
    only when it is a CaptureOutcome of exactly that id with a known outcome; a matching id with a missing or unknown
    outcome is not an answer (nonzero rc; the window keeps the id pending)."""
    view = capture_view(o)
    if view is None or view["archiveId"] != archive_id:
        return view, "the answer is not this capture"
    if view["outcome"] is None:
        return view, "the answer has no known outcome"
    return view, None


def capture_status_view(o) -> dict | None:
    """GET .../captures (agent-archives/admin.ts:622): the latest capture time, whether a final is confirmed, the
    runtime's capability and interval, whether it runs, and the latest on-demand request."""
    if not isinstance(o, dict):
        return None
    return {"latestCapturedAt": _ms(o.get("latestCapturedAt")), "finalConfirmed": _bool(o.get("finalConfirmed")),
            "capable": _bool(o.get("capable")), "captureIntervalSeconds": _nat(o.get("captureIntervalSeconds")),
            "running": _bool(o.get("running")), "request": capture_view(o.get("request"))}


def pin_view(p) -> dict | None:
    """SavedArchivePin (packages/contracts/agent-git.ts:21) without its user ids (the window reads ownership from the
    database); None without a well-formed id and kind."""
    if not isinstance(p, dict) or not _uuid(p.get("id")) or _enum(p.get("kind"), PIN_KINDS) is None:
        return None
    return {"id": p["id"], "kind": p["kind"], "createdAt": _ms(p.get("createdAt")), "expiresAt": _ms(p.get("expiresAt"))}


# ---------------------------------------------------------------- the restore preview (v0.24.0 RestorePreview)
COUNTS_REQUIRED = ("entries", "withheld", "redacted", "trimmed", "partial")  # worker-archive.ts:149 ArchiveSummary
COUNTS_OPTIONAL = ("skipped", "unreadable", "changedWhileRead", "skippedPanes", "routerTokensDropped")
SELECTION_KEYS = ("archiveId", "sha256", "capturedAt", "bytes", "omissions", "recovery", "usable")  # worker-restore.ts:31
RECOVERY_KEYS = ("piVersion", "sessionPath", "sessionId", "captureKind")  # worker-archive.ts:43 ArchiveRecovery
PREVIEW_KEYS = ("installationId", "workerId", "archiveId", "mode", "selection", "acceptedOmissions",
                "nativeCompatible", "prepares", "piVersion", "blocking")
ARCHIVE_MAX_BYTES = 1024 ** 3


def _omissions(o) -> dict | None:
    """ArchiveSummary: the bounded counters and withheld-corrupt ordinals the capture recorded (never paths)."""
    if not isinstance(o, dict) or set(o) != {"counts", "withheldCorrupt"}:
        return None
    c, wc = o["counts"], o["withheldCorrupt"]
    if not isinstance(c, dict) or not set(COUNTS_REQUIRED) <= set(c) <= set(COUNTS_REQUIRED + COUNTS_OPTIONAL):
        return None
    if any((_bool(v) if k == "partial" else _nat(v)) is None for k, v in c.items()):
        return None
    if not isinstance(wc, list) or len(wc) > 256 or any(_nat(x) is None for x in wc) or len(set(wc)) != len(wc):
        return None
    return {"counts": {k: c[k] for k in sorted(c)}, "withheldCorrupt": list(wc)}


def _session_path(v, digested: bool = False):
    """ArchiveRecovery.sessionPath, checked by its own rule (worker-archive.ts:48-58: harness/pi/sessions/..., .jsonl,
    no control character or backslash, no empty, . or .. component) and printed only as its digest. digested: v is
    a view's value (relay-e2e-window.py and add --preview re-validate a view), which must be a digest."""
    if digested:
        return _match(v, DIGEST_RE)
    if not isinstance(v, str) or len(v) > 4096 or not v.startswith("harness/pi/sessions/") or not v.endswith(".jsonl") \
            or SESSION_PATH_BAD_RE.search(v) or not all(p and p not in (".", "..") for p in v.split("/")):
        return None
    return opaque(v)


def _session_id(v, digested: bool = False):
    """ArchiveRecovery.sessionId (worker-archive.ts:59-62), checked by its format and printed only as its digest: an
    opaque value whose format a 43-character base64url credential fits."""
    return _match(v, DIGEST_RE) if digested else opaque(_match(v, SESSION_ID_RE))


def _recovery(r, digested: bool = False) -> dict | None:
    """ArchiveRecovery (worker-archive.ts:43), checked BEFORE any view is built from it. The session id and path are
    opaque: the view has only their digests (opaque()), so neither reaches stdout or a FILE."""
    if not isinstance(r, dict) or set(r) != set(RECOVERY_KEYS):
        return None
    out = {"piVersion": _match(r["piVersion"], SEMVER_RE), "sessionPath": _session_path(r["sessionPath"], digested),
           "sessionId": _session_id(r["sessionId"], digested),
           "captureKind": _enum(r["captureKind"], ("stopped", "best-effort"))}
    bad = (out["piVersion"] is None or out["captureKind"] is None
           or (r["sessionPath"] is not None and out["sessionPath"] is None)
           or (r["sessionId"] is not None and out["sessionId"] is None))
    return None if bad else out


def selection_view(s, digested: bool = False) -> dict | None:
    """RestoreSelection (worker-restore.ts:31), every field checked; None when any is not of its shape (the whole
    selection is then refused, never partly copied). digested: s is a view's selection (its session id and path
    already digests)."""
    if not isinstance(s, dict) or set(s) != set(SELECTION_KEYS):
        return None
    b = s["bytes"]
    out = {"archiveId": _uuid(s["archiveId"]), "sha256": _match(s["sha256"], SHA256_RE),
           "capturedAt": s["capturedAt"] if _nat(s["capturedAt"]) else None,
           "bytes": b if _nat(b) is not None and 1024 <= b <= ARCHIVE_MAX_BYTES else None,
           "omissions": _omissions(s["omissions"]),
           "recovery": None if s["recovery"] is None else _recovery(s["recovery"], digested),
           "usable": _bool(s["usable"])}
    bad = any(out[k] is None for k in SELECTION_KEYS if k != "recovery") \
        or (s["recovery"] is not None and out["recovery"] is None)
    return None if bad else out


def preview_view(body: dict, installation: str, worker: str, archive: str, mode: str, digested: bool = False) -> dict:
    """The restore-preview answer (agent-archives/admin.ts:687: selection, acceptedOmissions, nativeCompatible,
    prepares, piVersion), checked, with what it is a preview of and the refusals that block a launch from it:
      no_selection             the hub froze nothing for this archive (not ready, not retained, not this worker's)
      selection_malformed      a selection field is not of its shape
      archive_mismatch         the hub froze another capture than the one asked for
      omissions_digest_missing no acceptedOmissions to approve (the launch would be 409 restore_capture_changed)
      not_prepared             the release cannot prepare a restore (409 restore_incompatible for any mode)
      native_incompatible      mode native, and the hub says the capture's Pi history is not compatible
    digested: body is a view's fields (re-validating a view, whose session id and path are digests)."""
    raw = body.get("selection") if isinstance(body, dict) else None
    sel = selection_view(raw, digested)
    view = {"installationId": installation, "workerId": worker, "archiveId": archive, "mode": mode, "selection": sel,
            "acceptedOmissions": _match(body.get("acceptedOmissions"), SHA256_RE) if isinstance(body, dict) else None,
            "nativeCompatible": _bool(body.get("nativeCompatible")) if isinstance(body, dict) else None,
            "prepares": _bool(body.get("prepares")) if isinstance(body, dict) else None,
            "piVersion": _match(body.get("piVersion"), SEMVER_RE) if isinstance(body, dict) else None}
    blocking = []
    if raw is None:
        blocking.append("no_selection")
    elif sel is None:
        blocking.append("selection_malformed")
    elif sel["archiveId"] != archive:
        blocking.append("archive_mismatch")
    if view["acceptedOmissions"] is None:
        blocking.append("omissions_digest_missing")
    if view["prepares"] is not True:
        blocking.append("not_prepared")
    if mode == "native" and view["nativeCompatible"] is not True:
        blocking.append("native_incompatible")
    view["blocking"] = blocking
    return view


def view_digest(view: dict) -> str:
    """The sha256 of a preview view's canonical JSON: two views are equal field for field iff their digests are."""
    return hashlib.sha256(json.dumps(view, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def preview_file_refusal(doc, installation: str, worker: str) -> str | None:
    """FILE (what restore-preview wrote) is usable for a launch only when it is exactly a view preview_view produces
    (re-validating it gives it back unchanged: no field edited, added or dropped), of this installation and worker,
    with no blocking refusal."""
    if not isinstance(doc, dict):
        return "FILE is not a restore-preview output"
    missing = [k for k in PREVIEW_KEYS if k not in doc]
    if missing:
        return "FILE lacks " + ", ".join(missing)
    if set(doc) != set(PREVIEW_KEYS):
        return "FILE has fields restore-preview never writes"
    if doc["installationId"] != installation:
        return "FILE is a preview of another installation"
    if doc["workerId"] != worker:
        return "FILE is a preview of another worker than --restore-from"
    if _uuid(doc["archiveId"]) is None or _enum(doc["mode"], RESTORE_MODES) is None:
        return "FILE's archiveId or mode is malformed"
    sel = doc["selection"]
    for k, why in (("archiveId", "an archiveId"), ("sha256", "a sha256")):
        if not isinstance(sel, dict) or sel.get(k) is None:
            return f"FILE's selection lacks {why}"
    if doc["acceptedOmissions"] is None:
        return "FILE lacks acceptedOmissions"
    rebuilt = preview_view({k: doc[k] for k in ("selection", "acceptedOmissions", "nativeCompatible", "prepares",
                                                "piVersion")}, installation, worker, doc["archiveId"], doc["mode"],
                           digested=True)
    if rebuilt != doc:
        return "FILE was edited or is malformed (it does not re-validate to itself)"
    if doc["blocking"]:
        return "FILE's selection is blocked: " + ", ".join(doc["blocking"])
    return None


def _late(until: float | None) -> bool:
    return until is not None and time.time() >= until


def _send(c, out: dict, method: str, path: str, payload: dict | None = None, until: float | None = None):
    """The one write of an op. Immediately before it: at or after `until` (the window's deadline less the window's
    margin, relay-e2e-window.py WRITE_MARGIN_S) nothing is sent (sent stays false), whatever reads came before. Then
    it marks the op sent, never retries, and turns a failure to get an answer into an ambiguous outcome (sent, no
    status: the request may have reached the hub). Returns (status, body), or None."""
    if _late(until):
        out["error"] = LATE
        return None
    out["sent"] = True
    try:
        return c.api(method, path, payload)
    except Exception as e:  # noqa: BLE001 - a reset or a timeout after the request left: no blind retry
        out["error"] = f"no answer ({type(e).__name__}): the request may have reached the hub; query before any retry"
        return None


def slot_name(installation: str, n: int) -> str:
    """The namespace-named agent slot N of an installation (relay-<inst8>-sNN), the name the slot routes take."""
    if n not in AGENT_SLOTS:
        raise ValueError(f"agent slot {n} is not one of {list(AGENT_SLOTS)}")
    return f"relay-{installation[:8]}-s{n:02d}"


def _restore_preview_path(installation: str, worker: str, archive: str) -> str:
    """agent-archives/admin.ts:662 (admin): the selection a launch from `worker` would freeze, for `archive`."""
    return f"/api/clusters/environments/{installation}/agents/{worker}/restore-preview?archiveId={archive}"


def add_agent(c, installation: str, op_id: str, wait_s: int, slot: int | None = None,
              restore_from: str | None = None, capture_interval: int | None = None, restore: dict | None = None,
              until: float | None = None, session_id: str | None = None, attempt: int | None = None) -> tuple[int, dict]:
    """restore (with restore_from only): FILE's archiveId, sha256, acceptedOmissions, mode and previewDigest. The hub
    takes no lifetime here: AddClusterAgent is a strictObject without one (v0.24.0 packages/contracts/clusters.ts:797),
    so the agent's lifetime is the environment definition's.
    session_id (2b, Resume): AddClusterAgent.sessionId, only with a native restore (all five restore arguments);
    attempt K (with a slot) names the successor pw-web-sNN-aK, so each attempt has a name this tool recognises.
    wait_s 0: the first answer is returned as the acceptance (rc 0, polled false): nothing polls the start job.
    Every send reports the body it sent as sentBody (the window compares it with the one it stored)."""
    if attempt is not None and slot is None:
        raise ValueError("a successor name needs a slot")
    name = AGENT_NAME if slot is None else (f"pw-web-s{slot:02d}" if attempt is None else
                                            f"pw-web-s{slot:02d}-a{attempt}")
    body = {"operationId": op_id, "name": name, "channelId": CHANNEL}
    out: dict = {"op": "add-agent", "sent": False}
    if session_id is not None and (restore is None or restore.get("mode") != "native" or not UUID_RE.match(session_id)):
        raise ValueError("sessionId needs a native preview restore")
    if slot is not None:
        body["slot"] = slot_name(installation, slot)
    if capture_interval is not None:
        if isinstance(capture_interval, bool) or not CAPTURE_INTERVAL[0] <= capture_interval <= CAPTURE_INTERVAL[1]:
            raise ValueError(f"capture_interval must be {CAPTURE_INTERVAL[0]}..{CAPTURE_INTERVAL[1]}")
        body["captureIntervalSeconds"] = capture_interval
    if restore is not None and restore_from is None:
        raise ValueError("a preview restore needs restore_from")
    if restore_from is not None:
        if not UUID_RE.match(restore_from):
            raise ValueError("restore_from must be a lowercase UUID")
        body["restoreFrom"] = {"workerId": restore_from}
        out["restoreFrom"] = restore_from
    if restore is not None:
        # The selection the launch approves is FILE's, and only while the hub still freezes exactly it: a FRESH preview,
        # on this session, right before the POST (the hub re-checks it under its locks: restore-selection.ts:72).
        st, pv = c.api("GET", _restore_preview_path(installation, restore_from, restore["archiveId"]))
        if st != 200 or not isinstance(pv, dict):
            out.update(previewStatus=st, error="the fresh restore preview failed: nothing sent",
                       previewError=_refusal(pv, st))
            return 1, out
        fresh = preview_view(pv, installation, restore_from, restore["archiveId"], restore["mode"])
        out.update(previewStatus=st, preview=fresh)
        if fresh["blocking"]:
            out["error"] = "the fresh restore preview is blocked (" + ", ".join(fresh["blocking"]) + "): nothing sent"
            return 1, out
        sel = fresh["selection"]
        if view_digest(fresh) != restore["previewDigest"] or (sel["archiveId"], sel["sha256"],
                                                              fresh["acceptedOmissions"]) != (
                restore["archiveId"], restore["sha256"], restore["acceptedOmissions"]):
            out["error"] = ("the hub's selection differs from FILE (stale or edited): run restore-preview again; "
                            "nothing sent")
            return 1, out
        body["restoreFrom"] = {"workerId": restore_from, "archiveId": sel["archiveId"], "sha256": sel["sha256"],
                               "acceptedOmissions": fresh["acceptedOmissions"], "mode": fresh["mode"]}
        out["restoreArchive"] = sel["archiveId"]
        if session_id is not None:
            body["sessionId"] = session_id  # SESSION_SOURCES: v0.25 clusters.ts AddClusterAgent.sessionId
    out["sentBody"] = body  # the window compares a resume's with the body it stored, and prints it as the request
    r = _send(c, out, "POST", f"/api/clusters/{installation}/agents", body, until)
    if r is None:
        return 1, out
    st, job = r
    out["status"] = st
    if st not in (200, 202) or not isinstance(job, dict) or not UUID_RE.match(str(job.get("jobId", ""))):
        out["error"] = _refusal(job, st)
        if restore_from is not None:
            # A refused continue: the code is the result (409/404 restore_*); never retried here.
            out.update(failureCode=out["error"]["code"], knownRefusal=out["error"]["code"] in RESTORE_REFUSALS)
        return 1, out
    out.update(replayed=_bool(job.get("replayed")), job=job_view(job))
    if job.get("installationId") != installation or job.get("name") != name or \
            (slot is not None and job.get("requestedSlot") != body["slot"]):
        out["error"] = "the job is not the pinned installation and name"
        return 1, out
    if wait_s == 0:  # the HTTP acceptance only: the caller observes the job and the session itself
        out["polled"] = False
        return 0, out
    deadline = time.monotonic() + wait_s
    cur = job
    while cur.get("state") not in DONE_JOB and time.monotonic() < deadline:
        time.sleep(POLL_S)
        try:
            st, jobs = c.api("GET", f"/api/clusters/{installation}/start-jobs")
        except Exception as e:  # noqa: BLE001 - the agent was added; report what was seen
            out["pollError"] = type(e).__name__
            break
        found = find_job(jobs, job["jobId"]) if st == 200 else None
        if found:
            cur = found
    out["job"] = job_view(cur)
    return (0 if cur.get("state") == "running" else 1), out


def slot_access(c, installation: str, n: int, preset: str, op_id: str, until: float | None = None) -> tuple[int, dict]:
    """Search first, then egress: two requests, each with its own operation id derived from the one given. Search
    first because the hub records every search edit (a no-op too) with its slot, so its operation log is a complete
    record of the slots this tool touched: relay-e2e-window.py close resets from it. A refused search edit changes
    nothing; a refused egress edit after it leaves the slot half set (searchApplied): run the same preset again."""
    slot, want = slot_name(installation, n), SLOT_PRESETS[preset]
    base = uuid.UUID(op_id)
    out = {"op": "slot-access", "slot": slot, "preset": preset, "sent": False}
    if _late(until):  # R2: every write of a close carries --until, checked right before the request
        out["error"] = LATE
        return 1, out
    out["sent"] = True
    st1, s = c.api("PUT", f"/api/clusters/{installation}/slots/{slot}/search",
                   {"operationId": str(uuid.uuid5(base, "search")), "enabled": want["search"]})
    out["searchStatus"] = st1
    if st1 != 200:
        out["error"] = _refusal(s, st1)
        return 1, out
    if _late(until):
        out.update(searchApplied=True, error=LATE)
        return 1, out
    st2, e = c.api("PUT", f"/api/clusters/{installation}/slots/{slot}/egress",
                   {"operationId": str(uuid.uuid5(base, "egress")), "mode": want["mode"], "hosts": want["hosts"]})
    out["egressStatus"] = st2
    if st2 != 200:
        out.update(searchApplied=True, error=_refusal(e, st2))
        return 1, out
    return 0, out


def slot_state(c, installation: str) -> tuple[int, dict]:
    st1, e = c.api("GET", f"/api/clusters/{installation}/slot-egress")
    st2, s = c.api("GET", f"/api/clusters/{installation}/search")
    ok = st1 == 200 and st2 == 200 and isinstance(e, dict) and isinstance(s, dict)
    out = {"op": "slot-state", "status": [st1, st2]}
    if ok:
        search = {r.get("slot"): r.get("enabled") for r in s.get("slots") or [] if isinstance(r, dict)}
        psl = e.get("publicSuffixList")

        def hosts(v):  # a host not of the hub's format is "malformed" (still a listed host: close resets the slot)
            return [h if _match(h, EGRESS_HOST_RE) else "malformed" for h in v] if isinstance(v, list) else None
        # ClusterSlotEgressView (clusters.ts:1158): every field of its format
        out.update({"applied": _bool(e.get("applied")), "perSlot": _bool(e.get("perSlot")),
                    "definitionRevision": _nat(e.get("definitionRevision")),
                    "publicSuffixListAvailable": _bool(psl.get("available")) if isinstance(psl, dict) else None,
                    "searchConfigured": _bool(s.get("configured")),
                    "slots": [{"slot": _slot(r.get("slot")), "mode": _enum(r.get("mode"), SLOT_MODES),
                               "hosts": hosts(r.get("hosts")), "checkPending": _bool(r.get("checkPending")),
                               "search": _bool(search.get(r.get("slot")))}
                              for r in e.get("slots") or [] if isinstance(r, dict)]})
    return (0 if ok else 1), out


def revoke_agent(c, worker: str, op_id: str, until: float | None = None) -> tuple[int, dict]:
    """Only the POST. The caller (relay-e2e-window.py) confirms the teardown from the database: the agent list is
    capped at 200 rows, so a worker missing from it proves nothing. Nothing is sent at or after `until` (R2)."""
    out = {"op": "revoke-agent", "sent": False}
    r = _send(c, out, "POST", f"/api/clusters/agents/{worker}/revoke", {"operationId": op_id}, until)
    if r is None:
        return 1, out
    st, view = r
    out.update(status=st, agent=agent_view(view))
    if st != 200:
        out["error"] = _refusal(view, st)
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
    roles = roles if isinstance(roles, dict) else {}
    images = images if isinstance(images, dict) else {}

    def version(r):
        role = roles.get(r)
        return _match(role.get("version"), RELEASE_VERSION_RE) if isinstance(role, dict) else None

    def image(r):
        v = images.get(r)
        return _match(v, IMAGE_REF_RE) if isinstance(v, str) and len(v) <= 512 else None
    return {"releaseDigest": _match(side.get("releaseDigest"), SHA256_RE),
            "rendererVersion": _match(side.get("rendererVersion"), RENDERER_RE),
            "maxLifetimeSeconds": _nat(side.get("maxLifetimeSeconds")),
            "versions": {r: version(r) for r in REVISE_ROLES},
            "images": {r: image(r) for r in REVISE_ROLES}}


def _coded(rows) -> list:
    """The preview's warning and blocking rows, each reduced to its code (HUB_CODES, else "unknown"): never its
    message, which is the hub's free text."""
    return [{"code": _known(r.get("code"))} for r in rows or [] if isinstance(r, dict)]


def preview_summary(pv: dict) -> dict:
    """The preview's safe fields: what an approval creates, both sides, the digests it must echo, what it changes
    (kind, network, running agents) and every warning and blocking refusal."""
    net = pv.get("network")
    pool = pv.get("poolDigest")
    return {"installationId": _uuid(pv.get("installationId")), "definitionRevision": _nat(pv.get("definitionRevision")),
            "kind": _enum(pv.get("kind"), REVISE_KINDS), "from": _side(pv.get("from")), "to": _side(pv.get("to")),
            "inputDigest": _match(pv.get("inputDigest"), SHA256_RE),
            "outputDigest": _match(pv.get("outputDigest"), SHA256_RE),
            # null when the approval creates no pool revision; a malformed one is kept apart, so revise refuses it
            "poolDigest": None if pool is None else (_match(pool, SHA256_RE) or "malformed"),
            "minClusterTool": _match(pv.get("minClusterTool"), SEMVER_RE),
            "networkChanged": _bool(net.get("changed")) if isinstance(net, dict) else None,
            "runningAgents": [{"name": _name(r.get("name")), "slot": _slot(r.get("slot")),
                               "deadline": _ms(r.get("deadline"))}  # clusters.ts:1300-1304
                              for r in pv.get("runningAgents") or [] if isinstance(r, dict)],
            "appliedDefinitionRevision": _nat(pv.get("appliedDefinitionRevision")),
            "verifiedDefinitionRevision": _nat(pv.get("verifiedDefinitionRevision")),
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
        out["error"] = _refusal(pv, st)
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
        out["error"] = _refusal(ans, st)
        return 1, out
    out["approved"] = {"installationId": _uuid(ans.get("installationId")), "state": _enum(ans.get("state"), ("approved",)),
                       "definitionRevision": _nat(ans.get("definitionRevision")), "replayed": _bool(ans.get("replayed"))}
    if ans.get("installationId") != installation or ans.get("state") != "approved":
        out["error"] = "the answer is not an approval of this installation"
        return 1, out
    return 0, out


def _archive(a) -> dict | None:
    """SavedArchive (agent-git.ts:29): its id (a UUID), reason, time and sizes."""
    if not isinstance(a, dict):
        return None
    return {"id": _uuid(a.get("id")), "reason": _enum(a.get("reason"), ARCHIVE_REASONS),
            "capturedAt": _ms(a.get("capturedAt")), "storedBytes": _nat(a.get("storedBytes")),
            "streamBytes": _nat(a.get("streamBytes")), "partial": _bool(a.get("partial"))}


def saved_work_summary(page: dict) -> list:
    """SavedWorkPage.items (agent-git.ts:59) reduced to ids, names, states, times and sizes, each of its format
    (nothing else is copied; an agent name as _name gives it)."""
    rows = []
    for it in items(page):
        repo = it.get("repository")
        rows.append({
            "workerId": _uuid(it.get("workerId")), "name": _name(it.get("name")), "running": _bool(it.get("running")),
            "repository": {"sizeBytes": _nat(repo.get("sizeBytes")), "pushCount": _nat(repo.get("pushCount")),
                           "lastPushAt": _ms(repo.get("lastPushAt")), "expiresAt": _ms(repo.get("expiresAt"))}
            if isinstance(repo, dict) else None,
            "sessions": [{"state": _enum(s.get("state"), SESSION_STATES), "endedAt": _ms(s.get("endedAt")),
                          "expiresAt": _ms(s.get("expiresAt")), "lastCapturedAt": _ms(s.get("lastCapturedAt")),
                          "archives": [_archive(a) for a in s.get("archives") or []]}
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
            return 1, {"op": "saved-work", "status": st, "error": _refusal(page, st)}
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
                body = json.loads(r.read(4096))
            except (ValueError, OSError, http.client.HTTPException):
                body = None
            out["error"] = _refusal(body, st)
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


# ---------------------------------------------------------------- acceptance 2b (Relay v0.25): logical sessions
# Every constant here is from the v0.25 tree (release/v0.25, fef114bb59f9), not from memory:
#   states      migrations/117_cluster_sessions.sql:25 (122 keeps them)
#   errors      server/workers/clusters/session-lifecycle.ts transition_error: :467 final_capture_unconfirmed, :384 and
#               :407 resume_failed / start_failed, :626 purge_waiting_for_capture_or_pin
#   end reasons session-lifecycle.ts :137 suspended_cap_reached, :151 administrator_suspend / lifetime_reached,
#               :205 administrator_delete, :472 and :501 grace_expired, :457 authority_lost, :518 session_deleted
#   list shape  session-lifecycle.ts:42-79 and packages/contracts/cluster-sessions.ts:1-19 ({enabled, items}; at most 200
#               items; Deleted sessions are omitted; remainingSeconds and capSeconds are numeric(20,6) STRINGS)
LOGICAL_SESSION_STATES = ("starting", "running", "suspending", "suspended", "resuming", "deleting", "deleted")
SESSION_ERRORS = ("final_capture_unconfirmed", "resume_failed", "start_failed", "purge_waiting_for_capture_or_pin")
SESSION_END_REASONS = ("administrator_suspend", "administrator_delete", "lifetime_reached", "grace_expired",
                       "suspended_cap_reached", "authority_lost", "session_deleted", "resume_failed",
                       "admission_failed")  # a session's and a run's (the last: session-admission.ts:132)
SESSION_ACTIONS = ("suspend", "delete")
# session-lifecycle.ts:174: only Suspend (and Resume, session-admission.ts:36) call assertSessionsEnabled, which throws
# 409 durable_start_unavailable (sessions.ts:19-26). The list never refuses: it answers enabled=false. Delete does not
# check the switch (session-lifecycle.ts:173-224), so it stays available when the switch is OFF.
SESSIONS_DISABLED_CODES = ("durable_start_unavailable",)
DECIMAL_RE = re.compile(r"^-?\d{1,14}(\.\d{1,6})?$")
LIST_MAX = 200  # session-lifecycle.ts:52 LIMIT 200: a list of exactly this many may be truncated


def _decimal(v):
    """A decimal only as the exact string the hub sends (numeric(20,6) through pg); a JSON number is never trusted (a
    float would round it): None, and the caller marks the field inexact. The database text is authoritative."""
    return v if isinstance(v, str) and DECIMAL_RE.fullmatch(v) else None


SESSION_ITEM_KEYS = ("sessionId", "name", "state", "error", "slot", "workerId", "sourceWorkerId", "archiveId",
                     "capturedAt", "held", "deleteAfter", "remainingSeconds", "capSeconds", "inexact")


def session_item_ok(v) -> bool:
    """A session_item view with its identity whole: exactly its keys, an id, a known state, a slot and a name digest.
    The window publishes nothing of a list with one that is not (relay-e2e-window.py sessions)."""
    return (isinstance(v, dict) and set(v) == set(SESSION_ITEM_KEYS) and _uuid(v["sessionId"]) is not None
            and _enum(v["state"], LOGICAL_SESSION_STATES) is not None and _slot(v["slot"]) is not None
            and _match(v["name"], DIGEST_RE) is not None)


def session_item(it) -> dict | None:
    """ClusterSessionView (cluster-sessions.ts:1-15), each field checked; unknown keys dropped. The session name is the
    hub's free text: only its digest is printed. None for an item that has no session id."""
    if not isinstance(it, dict) or not _uuid(it.get("id")):
        return None
    inexact = sorted(k for k in ("remainingSeconds", "capSeconds")
                     if isinstance(it.get(k), (int, float)) and not isinstance(it.get(k), bool))
    return {"sessionId": it["id"], "name": opaque(it.get("name")), "state": _enum(it.get("state"), LOGICAL_SESSION_STATES),
            "error": _enum(it.get("error"), SESSION_ERRORS), "slot": _slot(it.get("slot")),
            "workerId": _uuid(it.get("workerId")), "sourceWorkerId": _uuid(it.get("sourceWorkerId")),
            "archiveId": _uuid(it.get("archiveId")), "capturedAt": _ms(it.get("capturedAt")),
            "held": _bool(it.get("held")), "deleteAfter": _ms(it.get("deleteAfter")),
            "remainingSeconds": _decimal(it.get("remainingSeconds")), "capSeconds": _decimal(it.get("capSeconds")),
            "inexact": inexact}


def sessions(c, installation: str) -> tuple[int, dict]:
    """Read only: GET /api/clusters/environments/INSTALLATION/sessions (routes.ts:426-433, viewer)."""
    st, body = c.api("GET", f"/api/clusters/environments/{installation}/sessions")
    out: dict = {"op": "sessions", "status": st}
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        out["disabled"] = out["error"]["code"] in SESSIONS_DISABLED_CODES
        return 1, out
    rows = body.get("items")
    if not isinstance(rows, list) or not isinstance(body.get("enabled"), bool):
        out["error"] = "the answer is not a session list"
        return 1, out
    # an item that is no session view stays in the list as null: the window refuses the whole list for it
    out.update(enabled=body["enabled"], truncated=len(rows) >= LIST_MAX, sessions=[session_item(r) for r in rows])
    return 0, out


def session_action(c, installation: str, session: str, action: str, op_id: str, until: float | None) -> tuple[int, dict]:
    """ONE POST /api/clusters/sessions/SESSION/(suspend|delete) {operationId} (routes.ts:434-445, admin; the body is a
    strictObject, session-lifecycle.ts:40), never retried, no polling. The hub answers {accepted: true} for a new request
    AND for a replay of the same id (the journal cluster_session_operations, :178-190); the same id for another session
    or action is 409 operation_conflict. ACCEPTED IS NOT DONE: the caller reads the database. The session is not
    checked against the installation here (the route has none): the window checks it in the database first."""
    if action not in SESSION_ACTIONS:
        raise ValueError("action must be suspend or delete")
    out: dict = {"op": "session-action", "sessionId": session, "action": action, "operationId": op_id, "sent": False}
    r = _send(c, out, "POST", f"/api/clusters/sessions/{session}/{action}", {"operationId": op_id}, until)
    if r is None:
        return 1, out
    st, body = r
    out["status"] = st
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        out["accepted"] = False
        return 1, out
    out["accepted"] = body.get("accepted") is True
    if not out["accepted"]:
        out["error"] = "the answer does not say accepted"
        return 1, out
    return 0, out


def settings_body_ok(body) -> bool:
    return (isinstance(body, dict) and set(body) == {"graceSeconds", "suspendedCap"}
            and _nat(body["graceSeconds"]) is not None and body["graceSeconds"] <= 2592000
            and (body["suspendedCap"] is None or
                 _nat(body["suspendedCap"]) is not None and body["suspendedCap"] <= 15))


def cap_body_ok(body) -> bool:
    return (isinstance(body, dict) and set(body) == {"seconds"}
            and _nat(body["seconds"]) is not None and 0 < body["seconds"] <= 9007199254740991)


def session_setting_write(c, installation: str, body: dict, until: float | None,
                          session: str | None = None) -> tuple[int, dict]:
    """One strict settings/cap POST. These endpoints take NO operationId and offer no replay journal."""
    op = "session-cap" if session is not None else "session-settings"
    if not (cap_body_ok(body) if session is not None else settings_body_ok(body)):
        raise ValueError("invalid session cap or settings")
    if session is not None and not _uuid(session):
        raise ValueError("session must be a lowercase UUID")
    path = f"/api/clusters/sessions/{session}/cap" if session else \
        f"/api/clusters/environments/{installation}/session-settings"
    out = {"op": op, "sent": False, "accepted": None}
    r = _send(c, out, "POST", path, body, until)
    if r is None:
        return 1, out
    st, answer = r
    out["status"] = st
    valid = cap_body_ok(answer) if session is not None else settings_body_ok(answer)
    if st == 200 and valid and answer == body:
        out.update(accepted=True, **({"seconds": answer["seconds"]} if session else {"settings": answer}))
        return 0, out
    if 400 <= st < 500:
        out.update(accepted=False, error=_refusal(answer, st))
    else:
        out["error"] = "no validated acceptance"
    return 1, out


def _agent_row(c, installation: str, worker: str):
    st, agents = c.api("GET", f"/api/clusters/{installation}/agents")
    return st, next((r for r in items(agents) if r.get("workerId") == worker), None)


def _stop_view(row: dict) -> dict:
    exp = _ms(row.get("leaseExpiresAt"))
    return dict(agent_view(row, STOP_FIELDS), leaseLive=exp is not None and exp > time.time() * 1000)


def stop_agent(c, installation: str, worker: str, op_id: str, wait_s: int,
               until: float | None = None, durable: bool = False) -> tuple[int, dict]:
    """Stop (not revoke, not remove): ends the agent and keeps its saved work. Only an agent of the pinned
    installation is sent; the console's own request, then a bounded poll of the agent list."""
    out = {"op": "stop-agent", "worker": worker, "sent": False}
    st, row = _agent_row(c, installation, worker)
    if st != 200 or row is None:
        out.update(status=st, error="the agent is not listed for the pinned installation, nothing sent")
        return 1, out
    r = _send(c, out, "POST", f"/api/clusters/agents/{worker}/stop", {"operationId": op_id}, until)
    if r is None:
        return 1, out
    st, view = r
    out["status"] = st
    if st != 200 or not isinstance(view, dict):
        out["error"] = _refusal(view, st)
        return 1, out
    if view.get("workerId") != worker:
        out["error"] = "the answer is not this agent"
        return 1, out
    cur = view
    if wait_s == 0 and durable:  # the HTTP acceptance only (a durable worker's Stop is a Suspend: the caller reads the database)
        out["agent"] = _stop_view(cur)
        out["polled"] = False
        return 0, out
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
        try:
            last, found = _agent_row(c, installation, worker)
        except Exception as e:  # noqa: BLE001 - the stop was sent; report what was seen
            out["pollError"] = type(e).__name__
            break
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


# ---------------------------------------------------------------- acceptance 2a (Relay v0.24.0)
def capture_now(c, worker: str, archive_id: str, until: float | None) -> tuple[int, dict]:
    """Capture now: ONE POST of the caller's archive id (the hub answers an id it already has with that capture's
    outcome, admin.ts:51), never retried. The output says whether it was sent and, when the hub answered, its status."""
    out = {"op": "capture-now", "workerId": worker, "archiveId": archive_id, "sent": False}
    r = _send(c, out, "POST", f"/api/clusters/agents/{worker}/captures", {"archiveId": archive_id}, until)
    if r is None:
        return 1, out
    st, body = r
    out["status"] = st
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        return 1, out
    out["capture"], why = capture_answer(body, archive_id)
    if why:
        out["error"] = why
        return 1, out
    return 0, out


def captures(c, worker: str, archive: str | None) -> tuple[int, dict]:
    """Read only: the worker's capture status (admin.ts:592), or one on-demand capture's outcome (admin.ts:579)."""
    if archive is not None:
        st, body = c.api("GET", f"/api/clusters/agents/{worker}/captures/{archive}")
        out = {"op": "captures", "workerId": worker, "archiveId": archive, "status": st}
        if st != 200 or not isinstance(body, dict):
            out["error"] = _refusal(body, st)
            return 1, out
        out["capture"], why = capture_answer(body, archive)
        if why:
            out["error"] = why
            return 1, out
        return 0, out
    st, body = c.api("GET", f"/api/clusters/agents/{worker}/captures")
    out = {"op": "captures", "workerId": worker, "status": st}
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        return 1, out
    out["captures"] = capture_status_view(body)
    return 0, out


def restore_preview(c, installation: str, worker: str, archive: str, mode: str) -> tuple[int, dict]:
    """Read only: the selection a launch from `worker` would freeze for `archive`, as preview_view checks it. rc 1
    when it lists a blocking refusal (the window writes no FILE then)."""
    st, body = c.api("GET", _restore_preview_path(installation, worker, archive))
    out = {"op": "restore-preview", "status": st}
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        return 1, out
    out["preview"] = view = preview_view(body, installation, worker, archive, mode)
    return (1 if view["blocking"] else 0), out


def pin(c, worker: str, archive: str, until: float | None) -> tuple[int, dict]:
    """A manual pin (admin.ts:699 -> changeManualPin): the hub answers an existing manual pin of the archive with it,
    whoever made it, so the window reads the pin's creator from the database before and after."""
    out = {"op": "pin", "workerId": worker, "archiveId": archive, "sent": False}
    r = _send(c, out, "POST", f"/api/clusters/agents/{worker}/archives/{archive}/pins", {}, until)
    if r is None:
        return 1, out
    st, body = r
    out["status"] = st
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        return 1, out
    out["pin"] = view = pin_view(body.get("pin"))
    if view is None or view["kind"] != "manual":
        out["error"] = "the answer is not a manual pin"
        return 1, out
    return 0, out


def unpin(c, worker: str, archive: str, pin_id: str, until: float | None) -> tuple[int, dict]:
    """Release one manual pin (admin.ts:711; the hub refuses a final, restore or session pin, 409 archive_system_pin)."""
    out = {"op": "unpin", "workerId": worker, "archiveId": archive, "pinId": pin_id, "sent": False}
    r = _send(c, out, "DELETE", f"/api/clusters/agents/{worker}/archives/{archive}/pins/{pin_id}", None, until)
    if r is None:
        return 1, out
    st, body = r
    out["status"] = st
    if st != 200 or not isinstance(body, dict):
        out["error"] = _refusal(body, st)
        return 1, out
    out["released"] = _bool(body.get("released"))
    return (0 if out["released"] is True else 1), out


def remove_agent(c, worker: str, op_id: str, until: float | None) -> tuple[int, dict]:
    """The console's Remove (routes.ts:648 -> lifecycle.ts clusterAgentAction "remove": workers.remove, workspace
    deleted). Only the POST: the window confirms the deletion from the database (the agent list proves nothing)."""
    out = {"op": "remove-agent", "workerId": worker, "sent": False}
    r = _send(c, out, "POST", f"/api/clusters/agents/{worker}/remove", {"operationId": op_id}, until)
    if r is None:
        return 1, out
    st, view = r
    out.update(status=st, agent=agent_view(view))
    if st != 200 or not isinstance(view, dict):
        out["error"] = _refusal(view, st)
        return 1, out
    if view.get("workerId") != worker:
        out["error"] = "the answer is not this agent"
        return 1, out
    return 0, out


WRITE_OPS = ("add-agent", "stop-agent", "capture-now", "pin", "unpin", "remove-agent", "session-action",
             "revoke-agent", "slot-access", "session-settings", "session-cap")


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
    a1.add_argument("--capture-interval-s", type=int, default=None, metavar="N",
                    help=f"captureIntervalSeconds, {CAPTURE_INTERVAL[0]}..{CAPTURE_INTERVAL[1]}")
    a1.add_argument("--restore-archive", metavar="ID", default=None)
    a1.add_argument("--restore-sha256", metavar="HEX", default=None)
    a1.add_argument("--restore-omissions", metavar="HEX", default=None, help="the preview's acceptedOmissions")
    a1.add_argument("--restore-mode", choices=RESTORE_MODES, default=None)
    a1.add_argument("--preview-digest", metavar="HEX", default=None, help="view_digest of FILE")
    a1.add_argument("--session-id", metavar="SESSION", default=None,
                    help="2b Resume: AddClusterAgent.sessionId; only with all five restore arguments, mode native")
    a1.add_argument("--name-kind", choices=("successor",), default=None,
                    help="successor: the agent is named pw-web-sNN-aK (needs --slot and --attempt)")
    a1.add_argument("--attempt", type=int, default=None, metavar="K", help="the resume attempt number, 1..99")
    a5 = sub.add_parser("saved-work")
    a5.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a6 = sub.add_parser("stop-agent")
    a6.add_argument("cluster", choices=sorted(INSTALLATIONS))
    a6.add_argument("worker")
    a6.add_argument("--operation-id", required=True)
    a6.add_argument("--wait-s", type=int, default=300)
    a6.add_argument("--durable", action="store_true",
                    help="the worker is a durable session's: its Stop is a Suspend, so --wait-s 0 is the HTTP "
                         "acceptance only and the window reads the database")
    b1 = sub.add_parser("capture-now")
    b1.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b1.add_argument("worker")
    b1.add_argument("--archive-id", required=True)
    b2 = sub.add_parser("captures")
    b2.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b2.add_argument("worker")
    b2.add_argument("--archive", default=None)
    b3 = sub.add_parser("restore-preview")
    b3.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b3.add_argument("worker")
    b3.add_argument("--archive", required=True)
    b3.add_argument("--mode", choices=RESTORE_MODES, default="native")
    b4 = sub.add_parser("pin")
    b4.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b4.add_argument("worker")
    b4.add_argument("archive")
    b5 = sub.add_parser("unpin")
    b5.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b5.add_argument("worker")
    b5.add_argument("archive")
    b5.add_argument("pin")
    b6 = sub.add_parser("remove-agent")
    b6.add_argument("cluster", choices=sorted(INSTALLATIONS))
    b6.add_argument("worker")
    b6.add_argument("--operation-id", required=True)
    for parser in (a1, a6, b1, b4, b5, b6):  # every WRITE_OPS op: nothing is sent at or after it
        parser.add_argument("--until", type=int, required=True, metavar="EPOCH",
                            help="the window's deadline less its margin (relay-e2e-window.py WRITE_MARGIN_S)")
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
    s1 = sub.add_parser("sessions", help="read only: the installation's logical sessions (the hub's list)")
    s1.add_argument("cluster", choices=sorted(INSTALLATIONS))
    s2 = sub.add_parser("session-action", help="ONE Suspend or Delete POST of a logical session (never retried)")
    s2.add_argument("cluster", choices=sorted(INSTALLATIONS))
    s2.add_argument("session")
    s2.add_argument("--action", choices=SESSION_ACTIONS, required=True)
    s2.add_argument("--operation-id", required=True)
    ss = sub.add_parser("session-settings", help="ONE strict installation settings POST (no HTTP read or retry)")
    ss.add_argument("cluster", choices=sorted(INSTALLATIONS))
    ss.add_argument("--grace-seconds", type=int, required=True)
    ss.add_argument("--suspended-cap", required=True)
    sc = sub.add_parser("session-cap", help="ONE lowering of an owned session's running cap (no retry)")
    sc.add_argument("cluster", choices=sorted(INSTALLATIONS))
    sc.add_argument("session")
    sc.add_argument("--seconds", type=int, required=True)
    for parser in (a3, a2, s2, ss, sc):  # slot-access and revoke-agent are close's writes: also bounded (R2)
        parser.add_argument("--until", type=int, required=True, metavar="EPOCH",
                            help="the window's (or close's) deadline less its margin")
    for name in ("revise-preview", "revise"):
        r = sub.add_parser(name)
        r.add_argument("cluster", choices=sorted(INSTALLATIONS))
        r.add_argument("--release", choices=REVISE_RELEASES, default="current")
        r.add_argument("--max-lifetime-s", type=int, default=None)
        if name == "revise":
            r.add_argument("--operation-id", required=True)
            r.add_argument("--expect-version", required=True)
    a = p.parse_args()
    if a.op == "session-settings":
        try:
            settings = {"graceSeconds": a.grace_seconds,
                        "suspendedCap": None if a.suspended_cap == "null" else int(a.suspended_cap)}
        except ValueError:
            p.error("--suspended-cap must be 0..15 or null")
        if not settings_body_ok(settings):
            p.error("--grace-seconds must be 0..2592000; --suspended-cap must be 0..15 or null")
    if a.op == "session-cap" and not cap_body_ok({"seconds": a.seconds}):
        p.error("--seconds must be a positive safe integer")
    if getattr(a, "expect_version", None) is not None and not VERSION_RE.match(a.expect_version):
        p.error("--expect-version must look like 0.22.1")
    if getattr(a, "max_lifetime_s", None) is not None and not 300 <= a.max_lifetime_s <= 604_800:
        p.error("--max-lifetime-s must be 300..604800")
    for v in (getattr(a, "operation_id", None), getattr(a, "worker", None), getattr(a, "restore_from", None),
              getattr(a, "archive", None), getattr(a, "archive_id", None), getattr(a, "pin", None),
              getattr(a, "restore_archive", None), getattr(a, "session", None), getattr(a, "session_id", None)):
        if v is not None and not UUID_RE.match(v):
            p.error("IDs must be lowercase UUIDs")
    if not 0 <= getattr(a, "wait_s", 0) <= 900:
        p.error("--wait-s must be 0..900")
    restore = None
    if a.op == "add-agent":
        if a.capture_interval_s is not None and not CAPTURE_INTERVAL[0] <= a.capture_interval_s <= CAPTURE_INTERVAL[1]:
            p.error(f"--capture-interval-s must be {CAPTURE_INTERVAL[0]}..{CAPTURE_INTERVAL[1]}")
        given = [a.restore_archive, a.restore_sha256, a.restore_omissions, a.restore_mode, a.preview_digest]
        if any(v is not None for v in given):
            if a.restore_from is None or any(v is None for v in given):
                p.error("a preview restore needs --restore-from and all of --restore-archive, --restore-sha256, "
                        "--restore-omissions, --restore-mode and --preview-digest")
            if not all(SHA256_RE.match(v) for v in (a.restore_sha256, a.restore_omissions, a.preview_digest)):
                p.error("--restore-sha256, --restore-omissions and --preview-digest must be 64 lowercase hex digits")
            restore = {"archiveId": a.restore_archive, "sha256": a.restore_sha256,
                       "acceptedOmissions": a.restore_omissions, "mode": a.restore_mode,
                       "previewDigest": a.preview_digest}
        if a.session_id is not None and (restore is None or a.restore_mode != "native"):
            p.error("--session-id needs a preview restore with --restore-mode native")
        if (a.name_kind is None) != (a.attempt is None):
            p.error("--name-kind successor and --attempt K go together")
        if a.name_kind is not None and (a.slot is None or not 1 <= a.attempt <= 99):
            p.error("a successor name needs --slot and --attempt 1..99")
    if a.op in WRITE_OPS and not 0 < a.until - time.time() <= MAX_UNTIL_S:
        p.error(f"--until (the window's deadline) must be in the next {MAX_UNTIL_S} s: {LATE}")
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
    if a.op in WRITE_OPS:
        out["sent"] = False
    stage = "login"
    try:
        m.login(c, a.username, password)
        password = ""
        stage = "op"
        if a.op in WRITE_OPS:
            # Signed in: `false` was true only until here. Whatever leaves the op now, Ctrl-C included, may leave after a
            # write of it: not known, until the op's own answer replaces this one.
            out["sent"] = None
        if a.op == "me":
            st, me = c.api("GET", "/api/auth/me")
            name = me.get("name") if isinstance(me, dict) else None
            rc, out = (0 if st == 200 else 1), {"op": "me", "status": st, "me": {
                "name": name if name == EXPECTED_NAME else opaque(name),  # this account's own name, else a digest
                "role": _enum(me.get("role"), ("viewer", "operator", "admin")) if isinstance(me, dict) else None}}
        elif a.op == "agents":
            st, agents = c.api("GET", f"/api/clusters/{INSTALLATIONS[a.cluster]}/agents")
            rc, out = (0 if st == 200 else 1), {"op": "agents", "status": st,
                                                "agents": [agent_view(r) for r in items(agents)]}
        elif a.op == "add-agent":
            rc, out = add_agent(c, INSTALLATIONS[a.cluster], a.operation_id, a.wait_s, a.slot, a.restore_from,
                                a.capture_interval_s, restore, a.until, a.session_id, a.attempt)
        elif a.op == "sessions":
            rc, out = sessions(c, INSTALLATIONS[a.cluster])
        elif a.op == "session-action":
            rc, out = session_action(c, INSTALLATIONS[a.cluster], a.session, a.action, a.operation_id, a.until)
        elif a.op == "session-settings":
            rc, out = session_setting_write(c, INSTALLATIONS[a.cluster], settings, a.until)
        elif a.op == "session-cap":
            rc, out = session_setting_write(c, INSTALLATIONS[a.cluster], {"seconds": a.seconds}, a.until, a.session)
        elif a.op == "saved-work":
            rc, out = saved_work(c, INSTALLATIONS[a.cluster])
        elif a.op == "download-archive":
            rc, out = download_archive(c, INSTALLATIONS[a.cluster], a.archive, a.tar_sha256, a.until)
        elif a.op == "stop-agent":
            rc, out = stop_agent(c, INSTALLATIONS[a.cluster], a.worker, a.operation_id, a.wait_s, a.until,
                                 a.durable)
        elif a.op == "slot-access":
            rc, out = slot_access(c, INSTALLATIONS[a.cluster], a.slot, a.preset, a.operation_id, a.until)
        elif a.op == "slot-state":
            rc, out = slot_state(c, INSTALLATIONS[a.cluster])
        elif a.op == "revise-preview":
            rc, out = revise_preview(c, INSTALLATIONS[a.cluster], a.release, a.max_lifetime_s)
        elif a.op == "revise":
            rc, out = revise(c, INSTALLATIONS[a.cluster], a.operation_id, a.release, a.expect_version,
                             a.max_lifetime_s)
        elif a.op == "revoke-agent":
            rc, out = revoke_agent(c, a.worker, a.operation_id, a.until)
        elif a.op == "capture-now":
            rc, out = capture_now(c, a.worker, a.archive_id, a.until)
        elif a.op == "captures":
            rc, out = captures(c, a.worker, a.archive)
        elif a.op == "restore-preview":
            rc, out = restore_preview(c, INSTALLATIONS[a.cluster], a.worker, a.archive, a.mode)
        elif a.op == "pin":
            rc, out = pin(c, a.worker, a.archive, a.until)
        elif a.op == "unpin":
            rc, out = unpin(c, a.worker, a.archive, a.pin, a.until)
        elif a.op == "remove-agent":
            rc, out = remove_agent(c, a.worker, a.operation_id, a.until)
        else:  # never reached through argparse; no op falls through to a write
            rc, out = 2, {"op": a.op, "error": "unknown op: nothing sent"}
    except m.Fail:
        # a FIXED category only: the failure's text (a login page's, a hub answer's) is never forwarded
        out, rc = dict(out, error="login-failed" if stage == "login" else "call-failed"), 2
    except Exception as e:  # noqa: BLE001 - its type only. Each write op reports its own send; one that escapes it
        out, rc = dict(out, error=f"failed ({type(e).__name__})"), 1  # is not known to be unsent: say so
        if a.op in WRITE_OPS and stage == "op":
            out["error"] += ": whether the write was sent is unknown; query before any retry"
    finally:
        try:
            msg, closed = m.logout(c)
        except Exception as e:  # noqa: BLE001 - the window's DB revoke still deletes the session
            msg, closed = f"logout failed ({type(e).__name__})", False
        out["logout"] = safe_text(msg)
        if not closed:
            rc = rc or 4  # the window's DB revoke still deletes the session; the caller must know
        print(json.dumps(out))
    return rc


if __name__ == "__main__":
    sys.exit(main())
