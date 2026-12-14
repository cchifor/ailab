# Relay Router-key rotation in production: a short-ceiling test window

## Context

Relay deliverable 6 is done once a running agent's Router key rotates in production. The owner removed the 7-day
soak on 2026-12-14. There is no evidence yet. On the hub DB, `cluster_router_keys` for the last 3 days has 8 rows,
all generation 1 or NULL, all revoked, none rotated. The only long-lived attempt, 08e7b568 (pw-web-s01 on
ailab-k8s-4), was revoked by the window's close 4 minutes after it started (12-13 15:33:52Z, `no-longer-needed`).

A rotation needs a running agent past 75% of its key's life minus 300 s. With today's Router trust ceiling
(`maxLifetimeSeconds` 86400) that is about 17h55m after the key is minted. The e2e window is capped at 45 minutes
(`MAX_MINUTES=45`, no extensions). The adder must stay admin while the agent runs, and the reaper revokes that
membership outside a window. No standing admin exists, by design, and this plan keeps it that way. Today no
production agent is running at all: the Relay ledger shows no live key of any kind for the tenant. So the only
production rotation that fits a window needs a shorter key life.

This is an accelerated production rotation: the real hub, runtime, Router and code path, with a shorter key life.
It does not validate the 24 h schedule as such. The record says so.

## Approach

Temporarily lower the Router trust ceiling `maxLifetimeSeconds` from 86400 to 1500, run one e2e window with one
rotating agent on ailab-k8s-4, collect the evidence, close, and restore 86400 at once.

**Step 0: narrower paths, checked first.**
- If a rotating production agent is running when this is scheduled and its key is due within the next few hours,
  observe that rotation read-only instead, and change nothing.
- There is no narrower lever. dev-worker-4 checked the hub at v0.22.3:
  - a key's life has only three inputs: the 86400 hub cap, the stored Router ceiling and the agent's own end
    (`router-keys.ts:219`, both callers `:558` and `router-key-rotation.ts:523`);
  - `worker_grants.definition.maxLifetimeSeconds` is the agent's lifetime, not a key TTL;
  - the template has no key-lifetime field.

  Shortening the agent instead would make its key `rotation_not_needed`.

<!-- codex: If no narrower mechanism exists, obtain explicit acceptance of the tenant-wide impact and two outages before proceeding. Removing the soak requirement does not establish approval for this production change. -->
<!-- opus-pushback: The owner delegated operations as a standing rule (12-13: "do not ask me to approve anything unless there is an issue that requires my decision"). This change only TIGHTENS a security bound and fails closed (GRANT_DENIED). It runs only once the inventory shows no other user of the trust. Each in-place Router restart is the routine, announced procedure, done today for the 6934f67 roll. So the plan informs the owner beforehand (the time, the PRs, the restore) rather than asking for approval, and stops for the owner only if a precondition fails, for example if something else holds a key. -->

**Why 1500 s.** Both reviewers asked for this. The timing rules are dev-worker-4's:
- Runtime due = receipt + 0.75 * (expiresAt - receipt) - 300 s. The hub applies the same rule from the key row's
  creation and refuses earlier with `rotation_not_due`.
- Life = max(60, min(86400, the hub's stored ceiling, time to the agent's end)).
- With 1500 s and receipt R:
  - generation 2 is due at R + 13m45s;
  - generation 1 expires at R + 25m;
  - generation 1 stops counting against the session quota 60 s after its expiry (`router-key-budget.ts:105`);
  - generation 2's own due time is R + 27m30s, so a generation 3 fits the quota of 2.
- If R is at +1 min into the window, generation 1 expires at +26. Even if Add takes its full 420 s (R at +7),
  generation 2 lands at about +21 and generation 1 expires at +32. Both are before the +38 close cutoff.
- A refused generation 3 (503 `router_key_budget`, retried after 60 s) does no harm. It returns before it marks the
  held key retiring, before any INSERT and before any Router call (`router-key-rotation.ts:472,510,270`).
- With 2700 s, by contrast, generation 1 would outlive the window, and a slow Add would push the rotation to +36.

**Facts this rests on.** dev-worker-4 gave file:line references for the live hub v0.22.3 (bb0828ee) and runtime
v0.22.1 (8b795331). v0.23.0 (fedd4687) leaves all of them unchanged. Fable confirmed the life and due rule
independently. In detail:
- An idle supervisor rotates on its own clock, with no model turns (`supervisor.ts:491,727`,
  `router-key.ts:135,153`). Its retries:
  - `rotation_not_due`: the hub's retry-after, else 300 s;
  - 5xx, 429 or timeout: exponential backoff, about 2, 4, 8, then 10 s;
  - `router_key_budget`: at least 60 s;
  - grant denied or key limit: at least 300 s.

  A refusal never rewrites the held credential.
- Redemption and the successor mint both read the STORED `router_key_budgets.max_lifetime_seconds` at intent time,
  with no freshness cutoff. A failed refresh keeps the last value. Refreshes run at readiness, every 5 min and at the
  Add agent preflight. So the hub must have read the new value before Add agent, and again after the restore: a stale
  1500 would silently give every later agent short keys.
- ailab-k8s-4: release v0.22.1, template researcher rev 7, `maxLifetimeSeconds` 604800, 5 slots.
  - The window's `add` passes no lifetime (`relay-e2e-window.py:849`), so the agent's end is 7 days away.
  - The template's `idleStopSeconds` is not enforced for cluster agents.
  - ailab-k8s-3 is on v0.20.1, which does not rotate: not usable for this test.
- **A generation above 1 alone does not prove a rotation.** A redemption retry inserts a new generation with a NULL
  predecessor. The rotation endpoint also serves recovery, which skips the due check. See the evidence rule in step 4.
- The hub's stored ceiling is directly readable, and it is the readback in both directions:
  - `router_key_budgets.max_lifetime_seconds` and `read_at` (86400, read 2026-12-14 11:44:19Z);
  - `cluster_router_key_settings.rotation_paused` (`f` today).

  A hub read taken after the Router restart reflects what the running process enforces.

**The Router restart.** A SIGTERM to the Router's PID 1 inside its container (`docs/runbooks/llm-router.md`, "To
restart the router").
- This is a single-writer restart in the same pod. The Deployment does not change, so Flux has nothing to revert.
- Not `kubectl delete pod`: its replacement starts at once, outside `Recreate`, and two routers would share one
  SQLite volume.
- Tested 2026-12-14 on a throwaway pod (k8s v1.35.9, a Secret file mounted by subPath, like the trust):
  - after the Secret update, the running container still read the old bytes, with `nlink` 0;
  - after SIGTERM to PID 1 the kubelet restarted the container in the same pod (restartCount 1) and re-bound the
    subPath to the new content, with `nlink` 1.
- The connection runbook's `kubectl delete pod` step and its Secret name `relay-router-files` are wrong. PR A fixes
  both.

### Steps

1. **Preconditions.** All read-only, each recorded with its time:
   - **Router:** image and `/app/SOURCE_COMMIT` match the current reviewed pin (6934f67, rolled 2026-12-14 09:30Z);
     `relay-keys` is active; 57 plugins are active.
   - **Hub:** healthy; `rotation_paused` = f; the k8s-4 runtime advertises `routerKeyRotation: 1`.
   - **Window:** `relay-e2e-window.py status` is clean: no Lease, no memberships, previous cleanup done. The reaper
     is healthy, k8s-4 has a free slot, and the release is available.
   - **Inventory**, which must be all zero:
     - live keys of every kind for the tenant in the Relay ledger: cluster, credential, external, session,
       researcher and candidate, the three Pi canary bindings, CredentialManager;
     - the Router's managed keys, through the existing management list flow;
     - pending start jobs, unredeemed bootstraps, delivery retries and in-flight credential operations.

     Repeat it immediately before the Router restart. Anything non-zero means stop and pick another time.
   - Tell the dev workers: no pairing, revise, Add agent, researcher or canary launch anywhere from PR A's merge
     until I announce the restore.
   - Tell the owner the time and the restore path (PR B).
2. **PR A.** It changes:
   - `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: `maxLifetimeSeconds: 86400 -> 1500`,
     with a comment naming the test, this plan and PR B;
   - `scripts/tests/test_relay_router_connection.py:295`: the exact assertion becomes 1500. Every other trust
     assertion is unchanged.
   - `docs/runbooks/relay-router-connection.md`: the Secret becomes `llm-router/llm-router-relay-trust`, and the
     restart uses the in-container SIGTERM procedure. Both are permanent fixes.

   Hold it with `no-automerge`; the bots and CI review it. Merge it only when the window can start right after the
   rollout.
3. **Roll A.**
   - `flux reconcile` the sources and `relay-router-credentials`. Watch the ExternalSecret's Ready condition and, if
     it lags, force a sync with the refresh annotation. Wait at most 10 min.
   - Read only one field: `trust.json` in `llm-router/llm-router-relay-trust` shows
     `/issuers/0/tenants/0/maxLifetimeSeconds` = 1500. Record its sha256.
   - Repeat the inventory, announce, then do the in-container SIGTERM restart.
   - Check the Router itself:
     - RESTARTS has gone up by one, and the pod UID is unchanged;
     - inside the pod, `trust.json` has the Secret's sha256 and `nlink` 1;
     - `/ready`; 57 plugins; `relay-keys` active;
     - the journal is clean.
   - Then the hub readback: `router_key_budgets.max_lifetime_seconds` = 1500, with `read_at` after the Router was
     Ready. Wait at most 15 min. On a timeout, go to step 5.
   - Open PR B right after A merges, so it is reviewed during the window.
   - From A's merge on, watch the Router pod's identity and restart count. An unplanned restart would load 1500
     early. That is the intended value, but re-run all the checks above.
4. **Window.** Its 45 minutes start at the Lease.
   - Open it with `relay-e2e-window.py open --expect-release <the live hub release, today relay-0.22.3> --cluster
     ailab-k8s-4 --no-agent`, then `add ailab-k8s-4 --slot N` (no lifetime). Give dev-worker-4 the agent name.
   - Record the window deadline, job, grant, worker, runtime pod UID and restart count, and generation 1's `key_id`,
     `created_at` and `expires_at`.
   - **Abort gates.** Close at once if:
     - generation 1's `expires_at - created_at` is not 1500 s within 5 s (a stale ceiling was used);
     - R is later than +12 min;
     - authority is lost, or `add` fails.
   - **First PONG.** Before R + 13 min, dev-worker-4 runs one bounded tester PONG validation
     (`v0201validate-k4.cjs` via `run2-tester.sh`).
   - **Poll.** From R + 13 min, run the read-only SQL every 60 s, scoped to this tenant and grant. Its columns are
     `generation`, `key_id`, `state`, `created_at`, `expires_at`, `confirmed_at`, `retire_after`, `predecessor_id`,
     `request_operation_id`, `refusal_code` and `revoked_at`.
   - **Evidence rule.** This is what proves an ordinary rotation (dev-worker-4, item 7). A row with:
     - `predecessor_id` = generation 1's row id;
     - `request_operation_id` set;
     - `created_at` >= generation 1's `created_at` + 825 s - 300 s skew, so it is not early, i.e. not a recovery;
     - `confirmed_at` set while the agent's execution lease is live, and `refusal_code` NULL;
     - a `key_id` distinct from generation 1's;
     - generation 1 retiring or revoked after it.

     For that grant, exactly one redemption row has a NULL predecessor. The worker, pod UID and restart count are
     the same as at R.
   - **Second PONG.** After the confirm and after generation 1's expiry (after about R + 26 min), dev-worker-4 runs the
     PONG validation again. Its Router request record must carry generation 2's (or generation 3's) `key_id` as the
     principal. Correlate by id and outcome only, reading the Router's own request and audit rows in the pod. The
     principal's format is checked once against a known key's request before the window.
   - **Supporting check.** dev-worker-4 runs `KEY_CEILING_SECONDS=1500 ENV_NAME=ailab-k8s-4 AGENT_NAME=<name>
     SCRIPT=rotationcheck.cjs ./run2.sh`. Its sha256 is `7de127b7…bf64`, and its tests (`58d0e79c…b6a677`) pass
     16/16. It also passes on a late redemption retry, so it supports the evidence rule; it does not replace it.
   - **More abort conditions:** more than three generations; a redemption row with a NULL predecessor after
     generation 1; `KEY_LIMIT`; retry churn; a grant denial anywhere else.
   - **Close-off.** Whatever the state, start `close` by +38 min at the latest. Use `close` directly: it revokes and
     removes the agent, and `stop` is not under test. Follow its exit codes: on rc 3, `revoke` at once; on rc 1 or 7,
     retry `close` as directed.
   - Diagnostics use allowlisted fields and ids only. No key payloads, raw hub logs or terminal output go into the
     record or onto the bus.
5. **Restore, at once.** This covers every exit after A merges: an abort, a timeout, a failed precondition or the
   normal close.
   - Merge PR B. It is opened from main after A's squash merge, as the exact revert of A's yaml and test lines; the
     runbook fixes stay.
   - Roll it the same way.
   - Secret: its `trust.json` sha256 equals the baseline recorded before A, `92e921b3…` (859 bytes). So issuer,
     tenant, keys, routes, access, maxKeys and worker budgets are all unchanged.
   - Router: the in-pod digest equals the Secret's, with `nlink` 1.
   - Hub: `router_key_budgets.max_lifetime_seconds` = 86400, with `read_at` after the Router was Ready.
   - Cleanup:
     - no live test key remains at the Router or in Relay: every generation is revoked or expired, and any
       duplicate is reconciled;
     - the window's status is clean: both accounts have no membership and no session, there is no test agent and
       no Lease.
   - Only then tell the dev workers the freeze is over.
   - Deadline: the ceiling is back at 86400 within 2 h of A's merge. If the restore stalls, tell the owner at once,
     with PR B's link. The state fails closed: longer keys are denied, and nothing is exposed.
6. **Record.** `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`, holding:
   - the deployed versions and the UTC timeline;
   - the evidence rows, as ids and times with no key material, plus continuity and successor use;
   - both rollouts, the restore checks, the cleanup and any deviations;
   - the note that this was an accelerated rotation.

   An inconclusive run is recorded as such, and deliverable 6 is not marked.

<!-- codex: A held PR and an incomplete record provide no automatic recovery. Arrange an independent deadline alert and backup operator with authority to restore from any point after A merges, including failed preflight, failed restart, unsuccessful close or workstation loss. -->
<!-- opus-pushback: Accepted in part: step 5 now covers every exit after A merges and sets an absolute 2 h deadline, and the owner is told in advance that PR B is the restore (they can merge it from the Gitea UI). A separate backup operator or alerting is more than this needs. If the restore is missed, the state fails closed (only longer key requests are denied) and nothing is exposed. The freeze already stops the tenant's only users. -->

The 0b-3 acceptance revise (k8s-3 to v0.23.0) runs in its own window, not this one. Combining them has no reliable
time bound, and `close` does not undo a revision.

## Critical files

- `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: `maxLifetimeSeconds` and its comment.
  PR A changes them and PR B reverts them.
- `scripts/tests/test_relay_router_connection.py`: the exact ceiling assertion, 1500 in A and 86400 in B.
- `docs/runbooks/relay-router-connection.md`: the Secret name and the restart procedure, permanent fixes in A.
- `docs/runbooks/llm-router.md` ("To restart the router"): followed as written.
- `kubernetes/components/llm-router-relay-keys-trust/deployment.yaml`: the subPath trust mount (unchanged).
- `scripts/relay-e2e-window.py`: unchanged.
- New record: `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`.

## Risks and how they are bounded

- **Other users of the trust are refused longer keys while it is lowered.** The zero inventory, taken twice, and the
  freeze bound this. The lowered period runs from A's rollout to B's: about 45 min of window plus two rollouts. The
  2 h deadline caps it.
- **Two in-place Router restarts.** Each is a gap of up to about 50 s (`llm-router.md`). Before each: check shared
  traffic and active provider gates, and announce to the dev workers. After each, run the post-roll checks: health,
  57 plugins, `relay-keys`, the journal.
- **A stale ceiling at the hub.** Both directions require the hub's own read after the restart. Generation 1's life
  is an abort gate.
- **A rotation storm.** 1500 s is far above the 400 s at which rotation would be immediate. The generation count is
  checked against the timeline, with an abort on excess.
- **PR B's diff.** A squash merge means B cannot be pre-built on A. It is opened from main right after A merges, and
  the bots review it during the window.

## Verification

- 1500 is enforced before the window, and 86400 after the restore. Each is shown by the hub's `router_key_budgets`
  read after the Router was Ready, plus the in-pod digest matching the Secret. The restored Secret equals the
  baseline digest.
- Rotation evidence:
  - step 4's evidence rule holds;
  - one continuous agent: the same worker, pod UID and restart count;
  - generation 2 is used: a request recorded under its `key_id` after generation 1 expired;
  - dev-worker-4's check passes.
- Cleanup: no live test key, a clean window status, and the freeze lifted only after both.

<!-- codex-review-status: complete -->
