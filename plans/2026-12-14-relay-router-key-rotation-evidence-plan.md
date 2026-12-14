# Relay Router-key rotation in production: a short-ceiling test window

## Codex Review

- Prefer observing an ordinary long-running production agent or using a supported per-agent Router key lifetime. The proposed tenant-wide change affects unrelated workloads and requires two shared Router restarts.
- PR A would fail an existing CI assertion. The rollout also names the wrong Secret and follows a pod deletion procedure that risks concurrent SQLite writers.
- Use a dedicated rotation window with a deadline calculated from actual key receipt. Correct the window commands and reserve time for confirmation, evidence collection and cleanup.
- Require explicit Router and hub ceiling readbacks in both directions. Arrange recovery from every failure after PR A merges, including operator loss.
- Prove that the same running agent adopted and successfully used the successor key. A later expiry and a confirmed database row alone leave that question open.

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
<!-- codex: The reaper targets the two e2e identities specifically. First establish whether an independently authorized, ordinary production agent can be observed through its natural rotation without changing any membership or trust setting. -->

## Approach

Temporarily lower the Router trust ceiling `maxLifetimeSeconds` from 86400 to 2700, run one e2e window with one
rotating agent, collect the evidence, then restore 86400.
<!-- codex: Ask the Relay owner whether the normal issuance path supports requesting a shorter Router key for just this grant while retaining a longer agent lifetime. The local Add wrapper exposes no such option, and `revise --max-lifetime-s` changes the agent lifetime, which would defeat the test under the reported rule. -->
<!-- codex: If no narrower mechanism exists, obtain explicit acceptance of the tenant-wide impact and two outages before proceeding. Removing the soak requirement does not establish approval for this production change. -->

Facts the timing rests on (dev-worker-4; runtime v0.22.1 8b795331, hub v0.22.3 bb0828ee):
<!-- codex: These are owner-reported implementation claims. The local release manifest and Deployment corroborate the version pins only, so obtain confirmation against the actual deployed builds of the timing, eligibility, retry, confirmation and retirement semantics before relying on them. -->
- Runtime due time = receipt + 0.75 * (expiresAt - receipt) - 300 s (`supervisor/router-key.ts:29-33`). The hub uses
  the same rule from the key row's creation and refuses earlier with `rotation_not_due`
  (`router-key-rotation.ts:444-456`). The constants are 0.75, a 300 s skew and a 900 s retire grace
  (`infrastructure-protocol/worker-router-key.ts:24,26,30`).
  <!-- codex: Confirm that an idle supervisor schedules rotation autonomously and retries an early refusal or transient failure. Record clock offsets and allow for scheduling, delivery and confirmation latency because the two due times use different starting events. -->
- A key's life = max(60, min(86400, ceiling, time left to the agent's end)) (`router-keys.ts:226-238`). A key that
  lasts until the agent's end is never rotated (`rotation_not_needed`). So the test agent's lifetime must exceed
  2700 s by a wide margin: use the template's default (7 days on k8s-4), with no short override.
  <!-- codex: Verify the applied environment definition, actual agent deadline, idle-stop policy and renewing execution lease. The release file seeds new pairings and revisions, while existing installations retain their own runtime and lifetime. -->
- Add agent re-reads the Router grants before minting (`start-jobs.ts:525-552`), and the hub refreshes every 5 min.
  <!-- codex: Confirm which grant snapshot bootstrap redemption and successor creation actually use, including behavior on refresh failure. The reported Add-time read does not establish freshness at either later mint. -->
- With 2700 s: the first key is minted at bootstrap redemption, about 1 minute after Add agent. Due = 0.75 * 2700 -
  300 = 1725 s, i.e. about 28m45s after receipt, about 30 minutes into the window, leaving about 15 minutes of margin.
  The predecessor retires 900 s after confirm.
  <!-- codex: The 45 minutes start at Lease acquisition. Add can poll for 420 s, so receipt at +7 min puts nominal rotation at +35m45s, leaving 9m15s before the deadline even before retries and verification. -->
  <!-- codex: Only 975 s remain on generation 1 at nominal due time, leaving 75 s for confirmation before a full 900 s grace exceeds its expiry. Establish whether natural retirement is required evidence, since even an immediate confirmation puts it near +43m45s from mint. -->

Steps:
1. **Preconditions** (read-only), each recorded in the record:
   - The Router image and `relay-keys` active.
     <!-- codex: Match the running image and `/app/SOURCE_COMMIT` to the current reviewed pin, `6934f67` in this tree, and verify baseline grants and plugin health. The connection runbook's historical `2ad086a` qualification does not establish current behavior. -->
     <!-- codex: Check `cluster_router_key_settings.rotation_paused` is false, the applied runtime advertises `routerKeyRotation: 1`, and the hub and environment are healthy. The durable pause is documented in `kubernetes/apps/apps/relay/relay.yaml` and survives a restart. -->
     <!-- codex: Run the available window status and readiness checks before changing trust, including reaper health, previous cleanup, pinned installation, free slot and release availability. A refused `open` otherwise leaves production lowered without a test. -->
   - No running cluster agent on any environment, and no other live key for the tenant (the Relay ledger, and the
     Router's managed keys through the existing management list flow). During the window every request for a key
     longer than 2700 s gets `GRANT_DENIED`: non-rotating runtimes, host or terminal workers, other users of this
     trust. If anything else holds or will mint a key, stop and pick another time.
     <!-- codex: Inventory pending start jobs, unredeemed bootstraps, delivery retries, cleanup and in-flight credential operations as well as live cluster, credential, external and session keys. A pending launch can mint after an empty inventory. -->
     <!-- codex: Include researcher pool and candidate launches, all three Pi canary bindings, CredentialManager renewals and assistant or host issuances. The signed worker-budget preflight also checks `requiredUntil` against this ceiling and can fail without creating any key. -->
   - The dev workers are told: no pairing, revise or Add agent anywhere until the restore is verified.
     <!-- codex: The e2e Lease does not serialize tenant-wide issuance. Coordinate the freeze with owners and automation before merging A, repeat the inventory immediately before activation, and abort on unexpected issuance or grant denials through restoration. -->
2. **Lower**: PR A edits `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`,
   `maxLifetimeSeconds: 86400 -> 2700`, and updates the comment, which states the test and the restore. It is reviewed
   (bots plus CI) and held `no-automerge`. Merge, then roll per `docs/runbooks/relay-router-connection.md` (Router
   trust mapping):
   <!-- codex: `scripts/tests/test_relay_router_connection.py:295` asserts exactly 86400 and runs on every push and PR. Include an exact temporary 2700 assertion in A and restore the original assertion in B, preserving all other trust checks. -->
   - wait until the generated `relay-router-files` Secret's `trust.json` reads `"maxLifetimeSeconds": 2700`, reading
     that field only;
     <!-- codex: The connection runbook names the wrong Secret here. Both rollouts must read the selected issuer and tenant in `llm-router/llm-router-relay-trust`, since `relay/relay-router-files` contains private signers and the escrow token and has no `trust.json`. -->
     <!-- codex: Bound the Flux and ESO waits and check the applied revision and ExternalSecret readiness. `relay-router-credentials` has `wait: false` and the ExternalSecret has a 1 h refresh interval, so define the targeted refresh and recovery path for stale output. -->
   - announce, then delete the Router pod. The Router reads trust only at startup, it is Recreate, and the outage is
     about 20 s;
     <!-- codex: Resolve the conflict with `docs/runbooks/llm-router.md:154-155` before either restart. Direct pod deletion bypasses Deployment Recreate and can start a second SQLite writer on the same node, so use a reviewed single-writer replacement procedure that also refreshes the subPath mount. -->
     <!-- codex: A restart or eviction after ESO updates the Secret can activate the change ahead of this announcement. Monitor pod identity from the merge and repeat the trust and health checks after any replacement. -->
   - verify the running Router enforces 2700, not just the mounted file: the hub's Add agent preflight or revise
     preview, or the relay-keys plugin's view of the ceiling.
     <!-- codex: Specify an authenticated, non-minting readback that returns the numeric lifetime from the running plugin for this tenant. The window's revise preview requires an open Lease, its lifetime field describes the environment, and absence of a capacity warning proves nothing about key lifetime. -->
   - Then wait at least 5 minutes, or until a hub grant refresh is observed, so the hub has the new ceiling before
     any mint.
     <!-- codex: Require a successful hub grant read showing 2700 after the replacement Router is Ready and its own grant is verified. A timer or a refresh begun against the previous process can leave 86400 cached, so keep issuance frozen and restore on timeout. -->
3. **Window**: `relay-e2e-window.py open --cluster <a rotating environment, v0.22.1+ runtime>`, then `add --slot N`
   with the template's default lifetime. Record the agent id, the Add time and the first key's `created_at` and
   `expires_at`, which must be about created + 2700 s. Then:
   <!-- codex: Use `open --expect-release relay-0.22.3 --cluster ailab-k8s-4 --no-agent` for the stated builds, then `add ailab-k8s-4 --slot N`. The release argument is required, ordinary open automatically adds another agent after 120 s, and add requires the cluster argument. -->
   <!-- codex: Record the returned window deadline, job, grant, worker, runtime Pod UID and restart count, and generation 1 Router key ID. Abort early on a TTL mismatch, loss of authority or insufficient remaining time for rotation and evidence collection. -->
   - At about +31 min, dev-worker-4's read-only check (`KEY_CEILING_SECONDS=2700 ... rotationcheck.cjs`) passes only
     if the held key expires later than enrollment + 2700 s + 675 s.
     <!-- codex: This checker is external to the tree. Require its reviewed version, data source, worker selection and actual observed timestamps, and poll relative to the measured due time instead of a fixed window offset. -->
     <!-- codex: A later expiry can also result from initial issuance under a stale ceiling or a replacement bootstrap. Capture the held key identity before and after rotation using nonsecret metadata and exclude re-enrollment or runtime replacement. -->
   - The operator's read-only SELECT on `cluster_router_keys` (BEGIN READ ONLY ... ROLLBACK) shows a generation 2 row
     with a predecessor, `confirmed_at` set and `refusal_code` NULL, and the generation 1 row retiring or superseded.
     <!-- codex: Scope the query to this tenant, worker and continuous session, require the exact generation 1 predecessor and distinct Router key IDs, and check confirmation before stop with a live execution lease. Have the Relay owner confirm the schema and distinguish rotation from redemption retry supersession. -->
     <!-- codex: While both keys can still work, use the runbook's single bounded PONG turn after confirmation and correlate its successful Router trajectory with `principal=key:<generation-2-id>`. This proves the running agent switched credentials without exposing either token. -->
   - Then `stop` the agent and `close` the window, inside 45 minutes.
     <!-- codex: `stop CLUSTER WORKER` keeps saved work and can wait 300 s, while `close` already revokes and removes the agent and can wait another 300 s for teardown. Prefer direct close after evidence unless Stop itself is under test, and reserve the separate cleanup Lease for cleanup only. -->
   - If no rotation has happened by +40 min, close anyway: collect the hub logs for the key and stop. Do not extend.
     <!-- codex: Set a hard cutoff for starting close before the window deadline, including on failed add, checker, SQL or stop calls. Separate in-window calls do not automatically close on failure, and diagnostic collection must not consume the cleanup margin. -->
     <!-- codex: Use only allowlisted log fields and identifiers for diagnosis. Raw hub logs, key payloads and terminal output must stay out of the evidence record and bus messages. -->
4. **Restore**: after the close, wait at least 900 s, the retire grace, so no 2700 s key stays live. Then PR B
   restores 86400 (a plain revert of PR A), merge, and roll the same way: Secret field, Router pod restart, verify that
   86400 is enforced. Tell the dev workers that pairing, revise and Add agent are open again.
   <!-- codex: The grace concerns the predecessor after confirmation, while the successor can live another 2700 s and the manifest documents revoke retries backing off up to 1 h. Verify both keys and any duplicates revoked or expired at the Router and reconciled in Relay. -->
   <!-- codex: Restoring a higher issuance ceiling does not extend an existing key. Begin restoration promptly after closing or aborting, track cleanup independently, and keep the freeze until the Router and a subsequent hub refresh both report 86400. -->
   <!-- codex: Follow the window exit codes explicitly, including immediate `revoke` on rc 3 and retrying `close` on rc 1 or 7 as directed. Verify both accounts at zero memberships and sessions, no undeleted test agents and no outstanding window Lease, since the reaper only removes roles and sessions. -->
5. **Record**: a runbook record `docs/runbooks/relay-router-key-rotation-evidence-20261214.md` with the evidence rows
   (ids and times, no key material), both rollouts and the restore verification. dev-worker-4 marks deliverable 6.
   <!-- codex: Include the exact deployed versions, UTC timeline, continuity and successor-use evidence, cleanup and any deviations. Distinguish an accelerated production rotation from validation of the ordinary 24 h schedule or natural retirement, and record an inconclusive run without marking the deliverable complete. -->

Sharing a window: if Relay v0.23.0 has rolled by then, dev-worker-4's 0b-3 acceptance revise (k8s-3 to v0.23.0) can
run in the same window FIRST (revise, apply, verify), and only then steps 2-3 on the revised environment. Lower the
ceiling only after the revise is applied, because the revise preview flags non-rotating targets and key capacity while
it is lowered. If the combined steps cannot fit in 45 minutes, use two windows; the ceiling stays lowered only for
the rotation window.
<!-- codex: Use separate windows. Revision approval, external tool application, GitOps convergence, restart and cache refresh have no reliable combined bound, and step 3 cannot open a second window while the first holds the Lease. -->
<!-- codex: A v0.23.0 run changes the implementation under test and `close` does not undo a revision. Reconfirm the owner-reported rotation behavior and checker compatibility separately before using that release for evidence. -->

## Critical files

- `kubernetes/apps/relay-router-connection/credentials/llm-router.yaml`: the `maxLifetimeSeconds` value and its comment,
  changed in PR A and reverted in PR B.
- `docs/runbooks/relay-router-connection.md`: the trust-change rollout order. It is followed as written, with
  `maxLifetimeSeconds` in place of `maxKeys`.
  <!-- codex: Include the pinned trust test, `docs/runbooks/llm-router.md`, the actual trust mount in `kubernetes/components/llm-router-relay-keys-trust/deployment.yaml` and the corrected rollout instructions in the change review. The maxKeys procedure cannot be reused verbatim. -->
- `scripts/relay-e2e-window.py`: unchanged (no extension, no new flag).
- New record `docs/runbooks/relay-router-key-rotation-evidence-20261214.md`.

## Risks and how they are bounded

- **Other users of the trust are refused longer keys while it is lowered.** Bounded by the precondition (no other
  live or expected keys) and the dev-worker freeze for the window. Its duration is about 45 min of window plus 15 min
  of grace plus two rollouts, so about 1h20m in all.
  <!-- codex: This estimate excludes merge delays, failed reconciliation, stale grants and recovery. Set an absolute restoration deadline measured from the first possible activation, with a named operator and escalation if either rollout stalls. -->
- **Two Router restarts, about 20 s each.** Announced to the dev workers. The window is chosen away from anything
  load-bearing on the Router (no SpecPulse sign-in exists yet; the review bots retry).
  <!-- codex: The Router runbook identifies 20 s as the drain allowance and documents longer gaps and interrupted streams. Check shared traffic and active provider gates, announce both disruptions to affected consumers and require the normal post-roll health, plugin and journal checks after each. -->
- **A rotation storm.** A ceiling under 400 s would rotate at once and repeatedly. 2700 s is far from that, and the
  value is pinned in the PR and checked in the Secret before the restart.
  <!-- codex: Check the effective lifetime and actual issuance count as well. Abort on unexpected repeated generations, retry churn or capacity errors even if the configured ceiling is correct. -->
- **Forgetting the restore.** PR B is opened (held) at the same time as PR A, so it is ready to merge. The record is
  not complete until 86400 is enforced again.
  <!-- codex: A revert based on A may have an empty net diff against pre-A main or require retargeting and renewed checks after A merges. Establish the exact reviewed restore diff, merge authority and CI path before activation, including recovery if the normal review bots are unavailable. -->
  <!-- codex: A held PR and an incomplete record provide no automatic recovery. Arrange an independent deadline alert and backup operator with authority to restore from any point after A merges, including failed preflight, failed restart, unsuccessful close or workstation loss. -->
- **The hub keeps the old ceiling.** It is refreshed at Add agent and every 5 minutes, and step 2 waits for both.
  <!-- codex: Step 2 currently permits either elapsed time or a refresh, and Add happens in step 3. Require timestamped evidence of the effective cached value after each Router transition, including restoration, or document an equivalent owner-verified freshness guarantee. -->

## Verification

- 2700 is enforced before the window, and 86400 after the restore, each read from the running Router and not only
  the file.
  <!-- codex: Compare the baseline and restored trust, including issuer, tenant, public key fingerprints, routes, access, maxKeys and worker budgets, and confirm the mounted trust digest matches the generated Secret after each replacement. -->
- The evidence: one generation 2 row (predecessor, confirmed, no refusal), and dev-worker-4's rotation check passing.
  <!-- codex: Require uninterrupted worker and runtime identity, a live lease across confirmation, distinct linked keys, and a successful request attributed to generation 2 before teardown. Stop-induced revocation cannot demonstrate natural predecessor retirement. -->
- After the restore, no live key of the tenant has an expiry shorter than its creation + 86400 s, except keys that
  end with their agent.
  <!-- codex: A ceiling is an upper bound and legitimate grants can request less. An empty inventory also passes this test under a stuck 2700 ceiling, so verify all test keys are gone and independently verify the restored Router and hub grants. -->

<!-- codex-review-status: complete -->