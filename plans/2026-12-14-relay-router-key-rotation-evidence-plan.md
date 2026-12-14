# Relay Router-key rotation in production: a short-ceiling test window

## Context

Relay deliverable 6 is done once a running agent's Router key rotates in production. The owner removed the 7-day
soak on 2026-12-14. There is no evidence yet. On the hub DB, `cluster_router_keys` for the last 3 days has 8 rows,
all generation 1 or NULL, all revoked, none rotated. The only long-lived attempt, 08e7b568 (pw-web-s01 on
ailab-k8s-4), was revoked by the window's close 4 minutes after it started (12-13 15:33:52Z, `no-longer-needed`).

A rotation needs a running agent past 75% of its key's life minus 300 s. With today's Router trust ceiling
(`maxLifetimeSeconds` 86400) that is about 17h55m after the key is minted. The e2e window is capped at 45 minutes
(`MAX_MINUTES=45`, no extensions). The adder must stay admin while the agent runs, and the reaper revokes that
membership outside a window. No standing admin exists, by design, and this plan keeps it that way. So the only
production rotation that fits a window needs a shorter key life.

## Approach

Temporarily lower the Router trust ceiling `maxLifetimeSeconds` from 86400 to 2700, run one e2e window with one
rotating agent, collect the evidence, then restore 86400.

Facts the timing rests on (dev-worker-4; runtime v0.22.1 8b795331, hub v0.22.3 bb0828ee):
- Runtime due time = receipt + 0.75 * (expiresAt - receipt) - 300 s (`supervisor/router-key.ts:29-33`). The hub uses
  the same rule from the key row's creation and refuses earlier with `rotation_not_due`
  (`router-key-rotation.ts:444-456`). The constants are 0.75, a 300 s skew and a 900 s retire grace
  (`infrastructure-protocol/worker-router-key.ts:24,26,30`).
- A key's life = max(60, min(86400, ceiling, time left to the agent's end)) (`router-keys.ts:226-238`). A key that
  lasts until the agent's end is never rotated (`rotation_not_needed`). So the test agent's lifetime must exceed
  2700 s by a wide margin: use the template's default (7 days on k8s-4), with no short override.
- Add agent re-reads the Router grants before minting (`start-jobs.ts:525-552`), and the hub refreshes every 5 min.
- With 2700 s: the first key is minted at bootstrap redemption, about 1 minute after Add agent. Due = 0.75 * 2700 -
  300 = 1725 s, i.e. about 28m45s after receipt, about 30 minutes into the window, leaving about 15 minutes of margin.
  The predecessor retires 900 s after confirm.

Steps:
1. **Preconditions** (read-only), each recorded in the record:
   - The Router image and `relay-keys` active.
   - No running cluster agent on any environment, and no other live key for the tenant (the Relay ledger, and the
     Router's managed keys through the existing management list flow). During the window every request for a key
     longer than 2700 s gets `GRANT_DENIED`: non-rotating runtimes, host or terminal workers, other users of this
     trust. If anything else holds or will mint a key, stop and pick another time.
   - The dev workers are told: no pairing, revise or Add agent anywhere until the restore is verified.
2. **Lower**: PR A edits `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`,
   `maxLifetimeSeconds: 86400 -> 2700`, and updates the comment, which states the test and the restore. It is reviewed
   (bots plus CI) and held `no-automerge`. Merge, then roll per `docs/runbooks/relay-router-connection.md` (Router
   trust mapping):
   - wait until the generated `relay-router-files` Secret's `trust.json` reads `"maxLifetimeSeconds": 2700`, reading
     that field only;
   - announce, then delete the Router pod. The Router reads trust only at startup, it is Recreate, and the outage is
     about 20 s;
   - verify the running Router enforces 2700, not just the mounted file: the hub's Add agent preflight or revise
     preview, or the relay-keys plugin's view of the ceiling.
   - Then wait at least 5 minutes, or until a hub grant refresh is observed, so the hub has the new ceiling before
     any mint.
3. **Window**: `relay-e2e-window.py open --cluster <a rotating environment, v0.22.1+ runtime>`, then `add --slot N`
   with the template's default lifetime. Record the agent id, the Add time and the first key's `created_at` and
   `expires_at`, which must be about created + 2700 s. Then:
   - At about +31 min, dev-worker-4's read-only check (`KEY_CEILING_SECONDS=2700 ... rotationcheck.cjs`) passes only
     if the held key expires later than enrollment + 2700 s + 675 s.
   - The operator's read-only SELECT on `cluster_router_keys` (BEGIN READ ONLY ... ROLLBACK) shows a generation 2 row
     with a predecessor, `confirmed_at` set and `refusal_code` NULL, and the generation 1 row retiring or superseded.
   - Then `stop` the agent and `close` the window, inside 45 minutes.
   - If no rotation has happened by +40 min, close anyway: collect the hub logs for the key and stop. Do not extend.
4. **Restore**: after the close, wait at least 900 s, the retire grace, so no 2700 s key stays live. Then PR B
   restores 86400 (a plain revert of PR A), merge, and roll the same way: Secret field, Router pod restart, verify that
   86400 is enforced. Tell the dev workers that pairing, revise and Add agent are open again.
5. **Record**: a runbook record `docs/runbooks/relay-router-key-rotation-evidence-20261214.md` with the evidence rows
   (ids and times, no key material), both rollouts and the restore verification. dev-worker-4 marks deliverable 6.

Sharing a window: if Relay v0.23.0 has rolled by then, dev-worker-4's 0b-3 acceptance revise (k8s-3 to v0.23.0) can
run in the same window FIRST (revise, apply, verify), and only then steps 2-3 on the revised environment. Lower the
ceiling only after the revise is applied, because the revise preview flags non-rotating targets and key capacity while
it is lowered. If the combined steps cannot fit in 45 minutes, use two windows; the ceiling stays lowered only for
the rotation window.

## Critical files

- `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: the `maxLifetimeSeconds` value and its comment,
  changed in PR A and reverted in PR B.
- `docs/runbooks/relay-router-connection.md`: the trust-change rollout order. It is followed as written, with
  `maxLifetimeSeconds` in place of `maxKeys`.
- `scripts/relay-e2e-window.py`: unchanged (no extension, no new flag).
- New record `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`.

## Risks and how they are bounded

- **Other users of the trust are refused longer keys while it is lowered.** Bounded by the precondition (no other
  live or expected keys) and the dev-worker freeze for the window. Its duration is about 45 min of window plus 15 min
  of grace plus two rollouts, so about 1h20m in all.
- **Two Router restarts, about 20 s each.** Announced to the dev workers. The window is chosen away from anything
  load-bearing on the Router (no SpecPulse sign-in exists yet; the review bots retry).
- **A rotation storm.** A ceiling under 400 s would rotate at once and repeatedly. 2700 s is far from that, and the
  value is pinned in the PR and checked in the Secret before the restart.
- **Forgetting the restore.** PR B is opened (held) at the same time as PR A, so it is ready to merge. The record is
  not complete until 86400 is enforced again.
- **The hub keeps the old ceiling.** It is refreshed at Add agent and every 5 minutes, and step 2 waits for both.

## Verification

- 2700 is enforced before the window, and 86400 after the restore, each read from the running Router and not only
  the file.
- The evidence: one generation 2 row (predecessor, confirmed, no refusal), and dev-worker-4's rotation check passing.
- After the restore, no live key of the tenant has an expiry shorter than its creation + 86400 s, except keys that
  end with their agent.

<!-- codex-review-status: pending -->
