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

**Authority.** The owner's standing delegation covers this (2026-12-13): the change only tightens a security bound
and fails closed (`GRANT_DENIED`). It runs only when the inventory shows no other user of the trust, and each Router
restart is the routine, announced procedure. The owner is told the time beforehand, with the fallback below. The
plan stops for the owner only if a precondition fails.

**Step 0: narrower paths, checked first.**
- If a rotating production agent is running when this is scheduled and its key is due within the next few hours,
  observe that rotation read-only instead, and change nothing.
- There is no narrower lever. dev-worker-4 checked the hub at v0.22.3:
  - a key's life has only three inputs: the 86400 hub cap, the stored Router ceiling and the agent's own end
    (`router-keys.ts:219`, both callers `:558` and `router-key-rotation.ts:523`);
  - `worker_grants.definition.maxLifetimeSeconds` is the agent's lifetime, not a key TTL;
  - the template has no key-lifetime field.

  Shortening the agent instead would make its key `rotation_not_needed`.

**Why 1500 s.** Both reviewers asked for this. The timing rules are dev-worker-4's:
- Runtime due = receipt + 0.75 * (expiresAt - receipt) - 300 s. The hub applies the same rule from the key row's
  creation and refuses earlier with `rotation_not_due`. With 1500 s both give 825 s.
- Life = max(60, min(86400, the hub's stored ceiling, time to the agent's end)).
- R is the runtime's receipt, taken as generation 1's `confirmed_at`. On the 12-13 rows `confirmed_at` came 39-64 ms
  after `created_at`, so the hub's and the runtime's due times are the same to well under a second.
- With R:
  - generation 2 is due at R + 13m45s;
  - generation 1 expires at R + 25m;
  - generation 1 stops counting against the session quota 60 s after its expiry (`router-key-budget.ts:105`);
  - generation 2's own due time is R + 27m30s, so a generation 3 fits the quota of 2.
- A refused generation 3 (503 `router_key_budget`, retried after 60 s) does no harm. It returns before it marks the
  held key retiring, before any INSERT and before any Router call (`router-key-rotation.ts:472,510,270`).
- With 2700 s, by contrast, generation 1 would outlive the window.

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
  - after the Secret update, once the kubelet had projected it, the running container still read the old bytes,
    with `nlink` 0;
  - after SIGTERM to PID 1 the kubelet restarted the container in the same pod (restartCount 1) and re-bound the
    subPath to the new content, with `nlink` 1.
- A restart before the projection would bind the old bytes again. Hence the restart decision in step 3: restart only
  when the in-pod digest differs from the Secret's, and only after the projection (`nlink` 0).
- The connection runbook's `kubectl delete pod` step and its Secret name `relay-router-files` are wrong. PR A fixes
  both.

### Steps

1. **Preconditions.** All read-only, each recorded with its time:
   - **Router:** image and `/app/SOURCE_COMMIT` match the current reviewed pin (6934f67, rolled 2026-12-14 09:30Z);
     `relay-keys` is active; 57 plugins are active.
   - **Hub:** healthy; `rotation_paused` = f; the k8s-4 runtime advertises `routerKeyRotation: 1`.
   - **Window:** `relay-e2e-window.py status` is clean: no Lease, no memberships, previous cleanup done. The reaper
     is healthy, k8s-4 has a free slot, and the release is available.
   - **Router principal format:** checked against one known request, so the step 4 correlation is known to work.
   - **Inventory**, which must be all zero:
     - live keys of every kind for the tenant in the Relay ledger: cluster, credential, external, session,
       researcher and candidate, the three Pi canary bindings, CredentialManager;
     - the Router's managed keys, through the existing management list flow;
     - pending start jobs, unredeemed bootstraps, delivery retries and in-flight credential operations.

     Repeat it immediately before rollout A's restart. Anything non-zero means stop and pick another time. This gate
     applies to rollout A only, never to the restore.
   - Tell the dev workers: no pairing, revise, Add agent, researcher or canary launch anywhere from PR A's merge
     until I announce the restore.
   - Tell the owner:
     - the start time;
     - a check-in time, A's merge + 90 min, by which I report that 86400 is enforced again;
     - the fallback in case that report does not arrive: merge PR B, or revert A's squash commit on Gitea, then send
       SIGTERM to the Router's PID 1 (`docs/runbooks/llm-router.md`, "To restart the router") once the Secret reads
       86400 and the in-pod `trust.json` shows `nlink` 0.
2. **PR A.** It changes:
   - `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: `maxLifetimeSeconds: 86400 -> 1500`,
     with a comment naming the test, this plan and PR B;
   - `scripts/tests/test_relay_router_connection.py:295`: the exact assertion becomes 1500. Every other trust
     assertion is unchanged.
   - `docs/runbooks/relay-router-connection.md`: the Secret becomes `llm-router/llm-router-relay-trust`, and the
     restart uses the in-container SIGTERM procedure with the projection gate. Both are permanent fixes.

   Hold it with `no-automerge`; the bots and CI review it. Merge it only when the window can start right after the
   rollout.
3. **Roll A.**
   - `flux reconcile` the sources and `relay-router-credentials`. Watch the ExternalSecret's Ready condition and, if
     it lags, force a sync with the refresh annotation. Wait at most 10 min.
   - Read only one field: `trust.json` in `llm-router/llm-router-relay-trust` shows
     `/issuers/0/tenants/0/maxLifetimeSeconds` = 1500. Record its sha256.
   - **Restart decision** (the runbook's step 2): a running container's subPath file is bound to one inode at
     container start, so its bytes are exactly the trust the running process read.
     - If the in-pod sha256 already equals the Secret's, there is no restart: the process runs it (after an
       unplanned restart, say). Go to the checks below.
     - Otherwise wait for the projection: `stat -c %h` on `trust.json` reads 0 inside the pod. It normally takes about
       2 min. At 5 min the gate fails: go to step 5.
   - Repeat the inventory, announce, then do the in-container SIGTERM restart.
   - Check the Router itself:
     - RESTARTS has gone up by one, and the pod UID is unchanged;
     - inside the pod, `trust.json` has the Secret's sha256. After a restart it also shows `nlink` 1. Without a
       restart, a detached inode (`nlink` 0) with matching bytes is fine: the running process read exactly those bytes.
     - `/ready`; 57 plugins; `relay-keys` active;
     - the journal is clean.
   - Then the hub readback: `router_key_budgets.max_lifetime_seconds` = 1500, with `read_at` after the Router was
     Ready. Wait at most 15 min. On a timeout, go to step 5.
   - Right after A merges, open PR B from main with `no-automerge`, as the exact revert of A's yaml and test lines.
     Hold it until step 5: an eligible green PR could otherwise merge itself and load 86400 mid-window.
   - From A's merge on, watch the Router pod's identity and restart count. An unplanned restart would load 1500
     early. That is the intended value, but re-run all the checks above.
4. **Window.** Its 45 minutes start at the Lease, at +0.
   - Open it with `relay-e2e-window.py open --expect-release <the live hub release, today relay-0.22.3> --cluster
     ailab-k8s-4 --no-agent`, then `add ailab-k8s-4 --slot N` (no lifetime). Give dev-worker-4 the agent name.
   - Record the window deadline, job, grant, worker, runtime pod UID and restart count, and generation 1's row
     `id`, `key_id`, `created_at`, `confirmed_at` (= R) and `expires_at`.
   - **Abort gates.** Close at once if:
     - generation 1's `expires_at - created_at` is not 1500 s within 5 s (a stale ceiling was used);
     - R is later than +8 min. The second PONG is due after R + 26 and must finish, with its lookup, before the +38
       close cutoff.
     - authority is lost, or `add` fails.
   - **First PONG.** Before R + 13 min, dev-worker-4 runs one bounded tester PONG validation
     (`v0201validate-k4.cjs` via `run2-tester.sh`). The second PONG in this step is a deliberate extra turn beyond
     the window runbook's single-PONG budget, and the record reports it.
   - **Poll.** From R + 13 min, run the read-only SQL every 60 s, scoped to this tenant and grant. It selects each
     row's `id`, `generation`, `key_id`, `state`, `created_at`, `expires_at`, `confirmed_at`, `retire_after`,
     `predecessor_id`, `request_operation_id`, `refusal_code` and `revoked_at`. It also computes in SQL whether
     `predecessor_id` equals generation 1's `id`.
   - **Evidence rule.** This is what proves an ordinary rotation (dev-worker-4, item 7). A successor row with:
     - `predecessor_id` = its predecessor's row `id`;
     - `request_operation_id` set;
     - `created_at` >= the predecessor's `created_at` + 825 s - 5 s of clock tolerance. Earlier means a recovery,
       which skips the due check.
     - `confirmed_at` set while the agent's execution lease is live, and `refusal_code` NULL;
     - a `key_id` distinct from its predecessor's;
     - the predecessor retiring or revoked after it.

     - proof that it was a scheduled rotation, not a recovery. A recovery skips the due check, so a late recovery
       could otherwise pass every predicate above. No request carries a mode field: the request has only
       `action`/`keyId` (`infrastructure-protocol/worker-router-key.ts:35-49`), and a success writes no audit row.
       But a recovery needs a held key with TWO successors. The hub mints a second successor only when a rotate
       naming the held key arrives while the first successor is live and unconfirmed, i.e. after a lost or timed-out
       answer and a retry (hub `router-key-rotation.ts:390-407,485,518`). So:
       - **in the DB:** the predecessor has EXACTLY ONE successor row (grouped by `predecessor_id` over the grant,
         with the states and `request_operation_id`s listed). Two or more successors of one key mean recovery cannot
         be excluded for the later one: inconclusive on this point.
       - **in the supervisor log** (the agent pod's supervisor container, stderr JSON
         `{"relay_worker_supervisor":{...}}`; runtime `router-key.ts:271-302`; read by the operator, allowlisted fields
         only): one `router-key-rotated` for the successor's `keyId` and `generation`, then `router-key-confirmed` for
         it. There is no earlier `router-key-retry` with `action` `rotate` and no `status`, which would be a transport
         failure or timeout. Both must hold.

     Generation 2 must meet this against generation 1. A generation 3, if it appears, must meet it against
     generation 2. For that grant, exactly one redemption row has a NULL predecessor. The worker, pod UID and restart
     count are the same as at R.
   - **Second PONG.** After the confirm and after generation 1's expiry (from R + 26 min), dev-worker-4 runs the PONG
     validation again. Its Router request record must carry, as the principal, the `key_id` of a successor that meets
     the evidence rule: generation 2, or a generation 3 that itself meets the rule. Correlate by id and outcome only,
     reading the Router's own request and audit rows in the pod.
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
   - Remove `no-automerge` from PR B and merge it.
   - Roll it the same way: the Secret field, the restart decision, the restart only if the in-pod digest differs,
     and the Router checks, but without the inventory gate. If A was never projected or restarted, the in-pod digest
     already equals the restored Secret and the Router never left 86400. Then there is no restart and no `nlink` wait:
     verify the digest, the Router's health and a fresh hub read.
   - Secret: its `trust.json` sha256 equals the baseline recorded before A, `92e921b3…` (859 bytes). So issuer,
     tenant, keys, routes, access, maxKeys and worker budgets are all unchanged.
   - Router: the in-pod digest equals the Secret's. `nlink` must be 1 only if this rollout restarted it. On the
     no-restart path, for example when A was projected but aborted before its SIGTERM, the container keeps its
     original 86400 inode, detached (`nlink` 0) and with matching bytes. That passes, together with the Router's
     health and a fresh hub read.
   - Hub: `router_key_budgets.max_lifetime_seconds` = 86400, with `read_at` after the Router was Ready.
   - Cleanup:
     - no live test key remains at the Router or in Relay: every generation is revoked or expired, and any
       duplicate is reconciled;
     - the window's status is clean: both accounts have no membership and no session, there is no test agent and
       no Lease.
   - Only then tell the dev workers the freeze is over, and give the owner the check-in report.
   - Deadline: the ceiling is back at 86400 within 2 h of A's merge. The owner's check-in at +90 min is the
     fallback. The state fails closed: longer keys are denied, and nothing is exposed.
6. **Record.** `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`, holding:
   - the deployed versions and the UTC timeline;
   - the evidence rows, as ids and times with no key material, plus continuity and successor use;
   - both PONG turns, both rollouts, the restore checks, the cleanup and any deviations;
   - the note that this was an accelerated rotation.

   An inconclusive run is recorded as such, and deliverable 6 is not marked.

The 0b-3 acceptance revise (k8s-3 to v0.23.0) runs in its own window, not this one. Combining them has no reliable
time bound, and `close` does not undo a revision. This test also does not run while a hub rollout (such as v0.23.0)
is in progress.

## Critical files

- `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: `maxLifetimeSeconds` and its comment.
  PR A changes them and PR B reverts them.
- `scripts/tests/test_relay_router_connection.py`: the exact ceiling assertion, 1500 in A and 86400 in B.
- `docs/runbooks/relay-router-connection.md`: the Secret name and the restart procedure with the projection gate,
  permanent fixes in A.
- `docs/runbooks/llm-router.md` ("To restart the router"): followed as written.
- `kubernetes/components/llm-router-relay-keys-trust/deployment.yaml`: the subPath trust mount (unchanged).
- `scripts/relay-e2e-window.py`: unchanged.
- New record: `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`.

## Risks and how they are bounded

- **Other users of the trust are refused longer keys while it is lowered.** The zero inventory, taken twice before
  A's restart, and the freeze bound this. The lowered period runs from A's rollout to B's: about 45 min of window
  plus two rollouts. The 2 h deadline and the owner's +90 min check-in cap it.
- **Two in-place Router restarts.** Each is a gap of up to about 50 s (`llm-router.md`). Before each: check shared
  traffic and active provider gates, and announce to the dev workers. After each, run the post-roll checks: health,
  57 plugins, `relay-keys`, the journal.
- **A restart that binds the old trust.** The projection gate (`nlink` 0) comes before each restart, and the in-pod
  digest check after it.
- **A stale ceiling at the hub.** Both directions require the hub's own read after the restart. Generation 1's life
  is an abort gate.
- **A rotation storm.** 1500 s is far above the 400 s at which rotation would be immediate. The generation count is
  checked against the timeline, with an abort on excess.
- **PR B's diff, and B merging early.** A squash merge means B cannot be pre-built on A. It is opened from main
  right after A merges, held with `no-automerge`, and reviewed during the window.

## Verification

- 1500 is enforced before the window, and 86400 after the restore. Each is shown by the hub's `router_key_budgets`
  read after the Router was Ready, plus the in-pod digest matching the Secret. The restored Secret equals the
  baseline digest.
- Rotation evidence:
  - step 4's evidence rule holds for generation 2 (and for any generation 3);
  - one continuous agent: the same worker, pod UID and restart count;
  - a qualifying successor is used: a request recorded under its `key_id` after generation 1 expired;
  - dev-worker-4's check passes.
- Cleanup: no live test key, a clean window status, and the freeze lifted only after both.

<!-- codex-review-status: finalized -->
