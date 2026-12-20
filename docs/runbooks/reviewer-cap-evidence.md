# Reviewer window spending evidence

Use with [condition B](dev-workers.md#window-conditions-decision-e-2026-12-20).
**Blocked until signed.** Pin the deployment, router configuration revision,
reviewer builds, clock checks, limits, proof files and stop evidence in the
window ledger. Invalidate the record on drift. The source references below
are relative to llm-router `a13ea052c43361e4833b9ded2a4f919c79b0b135`,
the Node process pinned by `kubernetes/apps/apps/llm-router/router.yaml`.

## What the two caps see

Source 1 arms the packaged pair from freeze entry through G. K1 is
`key_c19cc30b15eb` on reviewer-1 (`pool-claude`) and K2 is
`key_aaf98a32f70f` on reviewer-2 (`pool-codex`). Keep one cumulative
allowance per key through HOLD, CUT and handoff. **C–D is a single-cap
interval for legacy.** Only Source 2 covers spending on the legacy routes,
alongside the legacy stop and drain checks. The operator must obtain
written approval of this interval from both Codex and Fable in the narrow
fix-check before the window (round 1, item 10). Postpone without both.

* The key API accepts integer days 1–30. It uses exactly now minus that many
  days, with daily buckets at 30 (`packages/plugins/api-keys/index.ts:117–125`,
  `usage.ts:33–40`). The SQLite query sums serving usage by request start,
  including open requests in the request count. Either numeric total can
  suppress `usageUnknown` (`packages/adapters/sqlite/sqlite-worker.mjs:747–776`).
  **Journal preflight (item 5).** Check K1 and K2 today and again before
  arming at `GET /admin/v1/keys/:id/usage?days=30`. Record UTC, days,
  since, journalSince, coverage, retention and zero open. Fix each key's
  baseline time at the initial `since + 2592000000` in router milliseconds.
  Require `journalSince <= baseline_ms` to arm. TRIP on any later read,
  including a retry, that loses coverage or advances past that fixed time.
  Pruning can drop totals even as new calls arrive. An unused key may have
  null firstAt and lastAt. Keep checking for resets and changes to an
  established firstAt. Set WINDOW_END in UTC epoch seconds through rollback.
  The window and any rollback to legacy must finish before legacy Claude
  key `key_f856495c9b0c` expires at **2027-01-05T07:48:18Z**. Otherwise
  require renewal by the owner first.
* Both processes independently fetch the metadata list with
  `GET /admin/v1/trajectories?principal=key%3A<ID>&limit=500`
  (`packages/plugins/trajectory-recorder/index.ts:112–126`). The journal
  is a **hard dependency of both caps**. Its 500-row page must retain the
  last pre-window row, if present, and every new request. Require
  **1 ≤ REQUESTS < 500 per packaged key** across the whole freeze.
  Source 2 also reads both legacy journals for cumulative reconciliation.
  Keep each legacy drain below 500 calls. Count requests including all parts
  and client retries, regardless of the number of reviews. Losing the anchor,
  duplicate or rewritten rows, an incomplete record, wrong principal,
  route, provider or account, a retry, failure, missing or inexact usage,
  or **any single zero-total completion** ends the run. This deliberately
  includes upstream errors and a zero hidden beside a good completion.
  Reject startedAt or endedAt more than 2 s ahead of observation.
  Source 1 compares new opens and completions, input and output exactly
  against cumulative packaged key deltas. On a mismatch repeat journal, usage, journal
  once within the same 9 s deadline. Persistent disagreement trips.
  Never restart either allowance.
* Input already includes cached reads and writes. Output includes reported
  reasoning (`packages/contracts/index.ts:473–481`,
  `packages/modules/balance/price.ts:44–50`). Retain each detail per ID.
  The metrics tap counts ended requests by entered route, ended attempts
  including failures, and positive input, cached_input, output and reasoning
  on completed attempts (`packages/plugins/metrics/index.ts:123–136,179–211`).
  Prometheus counts every kind toward the ceiling, conservatively counting
  subsets twice. Reconcile raw kinds individually. Cache writes have no
  separate exported series. Reconcile one-hour writes per ID within total
  writes and total writes within input. A fresh scrape must cover every
  completion ending before its timestamp minus 2 s. Only completions
  within ±2 s of the scrape may be ambiguous. Later calls remain pending.
  Prometheus trips after 45 s continuously unsettled, including open calls,
  even with advancing scrapes. Require exact agreement at proof and final
  drain. Prove clock differences below 2 s throughout.
* The Prometheus cap uses the two routes across statuses and keys, and
  router-wide attempts and tokens. During legacy drain it also checks
  each node_exporter reply delta against the corresponding legacy journal.
  Require exact replies and no opens at `legacy.drained`. Any subsequent
  legacy activity trips. Keep those calls in the route totals through G.
  Never deduct background traffic. Other accounts can trip it early.
  Require exclusive reviewer use of serving
  accounts and routes for exact reconciliation. Arrange quiet across all
  consumers, including dev workers, route pointers and specpulse-app
  (`key_f01d078c1542`, 04:00Z). A quiet notice alone proves nothing.
  Require one healthy router target, namespace, pod and instance, and
  one fresh kube-state-metrics `kube_pod_container_status_restarts_total`
  for that pod's `router` container including UID. Node runs directly as
  the container command. A changed UID, target or restart count trips even
  after regrowth. The router exports no process start metric. Verify this
  topology and the 30 s scrape intervals before use.
* Require complete request and attempt series per planned account and route,
  plus input, output and cached_input for each account and reasoning for
  Codex. Claude's CLI does not provide a separate reasoning counter on this
  path. A newly appearing kind counts in full. Prewarm sparse positive-only
  series with authorized traffic before baselining or postpone. Do not
  remove an account or a kind just to arm.

## Shared accounting decision

**Both reviewers + owner explicitly accept the router common mode (condition revision)**
is a mandatory gate. Obtain three named signatures with UTC, exact revision
and accepted exposure before freeze. Without all three, postpone. Neither
cap sees omitted usage reliably. Completion-only recording, retries, client
disconnects, a stalled journal or a missed event can hide charged work.
Both use the journal for reconciliation. The two independent threshold
computations survive different failures of the API and exporter, but the
journal and gauges cannot prove independent provider billing.

Include the following text in the signed revision. Attach day-of proof
of provider-enforced financial isolation and the owner's explicit approval
of the full quota allowance. Missing evidence or a missing signature blocks
authorization.

> We accept the shared router accounting risk for this window. Both caps
> depend on the same journal and its 500-row page (F). Source 1 checks
> packaged reply counts while ready or draining. Source 2 checks legacy
> replies through drain and is the sole spending cap on legacy in C–D.
> Neither has independent observation during `*.start` (up to 180 s each)
> or `stopped` intervals. Both caps can miss omitted or
> indefinitely incomplete work, including calls that never yield a reply.
> Neither cap bounds quota points. We accept exposure of **up to 100 points of every reachable plan bucket**
> per cycle, including completely unobserved work, on verified subscription-only
> accounts with paid fallback, payable credits and overage blocked.

Record `llm_router_account_limit_used_percent` per serving account and
window at baseline, at each phase and at the end. Use it as an advisory
tripwire and investigate unexpected movement before proceeding. Preserve
the readings and any coverage gaps in the ledger.

The two gauges carry real provider observations with partial coverage.

| Source under `packages/` | What reaches Prometheus |
|---|---|
| `plugins/metrics/index.ts:219–237,277–280,324` | On scrape, read `routerUsage.current` for each configured account. Emit `llm_router_account_limit_used_percent` per returned window/model and `llm_router_account_credits_balance` only for a numeric balance. No provider observation timestamp accompanies either. |
| `adapters/providers/codex.ts:155–193`, `plugins/provider-codex/index.ts:44–46` | Codex subscription replies (including refusals) and small probes supply optional `x-codex-primary/secondary-used-percent` with nonzero window minutes and optional `x-codex-credits-balance`. A subscription can report windows without any balance. |
| `plugins/provider-claude/index.ts:69–104,298,441–494` | Claude subscription CLI rate-limit events on replies and probes supply `rate_limit_info.unifiedWindows`. Utilization is rounded to 0.1 percentage point and clamped to 0–100. Five-hour, weekly and model buckets can be intermittent. Overage yields only `hasCredits`, never a numeric balance. |
| `plugins/usage/index.ts:147–158,434–465,488–492,520–552,768–780`, `modules/inference/index.ts:63–70,1361` | Latest seat-specific reading, persisted on a 30 s throttle. A status-only reply can preserve old windows. Subscription probes run on demand when missing or 10 min old, forced at 60 s minimum, with 5–60 min failure backoff. Certain Claude failures trigger a forced background check. Scheduled key checks skip subscriptions. API key billing checks supply no such seat probe. |

There is no guaranteed subscription refresh interval. Fresh scrapes can
repeat old utilization. Neither gauge associates the change with a key or
gives a conversion from tokens to plan units. Exact reviewer account IDs
and plan entitlements are runtime state. Record them from authorized config
and provider plan evidence on the day. Do not substitute historical seat
lists. The gauges cannot reconcile both caps, even on a quiet router.

## Bound each allowance before authorizing it

Record **two independent worst cases** for packaged traffic, including
the stopped interval and handoff. Only the Prometheus bound covers C–D
legacy traffic. Reserve that drain separately when evaluating the
packaged key bound. Include proofs, prewarming and rollback in
the overall budget separately. Approve only if **each** calculation fits on
its own. No limits, rates or paid entitlements are approved by this document.

1. Trace the inventory keys in `ansible/host_vars/reviewer-{1,2}.yml` through
   the actual pools, model aliases, fallback targets and account access.
   Require subscription-only Claude (Fable/Opus) and Codex (Astra/Luna),
   no payable credits, top-ups or overage, and no alternative paid path.
   Check provider controls, including shared plans. The pool default
   `credits=last` can still spend credits. Verify effective exclusion.
   `packages/plugins/smart-pools/pools.ts:20–40` allows API access too.
   A router API key is not proof of API billing.
2. Express exposure for **each** cap in percentage points of plan quota.
   Reserve **up to 100 points of every reachable plan bucket** per cycle,
   including model-specific windows. Include another 100 points for each
   possible reset through the last outstanding call. Deduplicate shared
   buckets and never average across plans. Without a provider rate
   guarantee even one attempt could exhaust the remainder. If that loss is
   unacceptable, require a provider-enforced tighter limit or postpone.
3. For the token and attempt envelope use `m = 5` router attempts per
   request (smart pool maximum, default 2, original route governs fallbacks,
   `packages/modules/inference/index.ts:699,747,1394`). Confirm route
   type and actual bound. Count client retries, tier changes, parts and
   integration as new requests. Assume **8 simultaneous active client
   calls** across both hosts. Legacy uses one worker per host. The packaged
   unit runs one worker but 0.3.0 `src/reviewer/multipart.py:350` dispatches
   four concurrent parts per worker. Require no overlap of publishers.
   Set `I = 8 + Q`, where Q bounds additional queued, timed-out, detached
   and still billable work at the last trustworthy sample. Verify against
   router queue, concurrency and provider limits. Include outstanding
   work through completion even after revocation. Never infer a rate from
   concurrency. Record a proven upper bound `B(s)` on further requests
   admitted in *any* s seconds, including bursts and retries, and `U`
   on full input plus output per attempt including internal provider
   retries, reasoning and cache. Use enforceable limits or a bounded
   inventory of all allowed calls. Do not infer U from the optional
   Fable 40k output setting. Reserve any out-of-band probes separately.
4. Use these conservative exposure intervals. Key reads run every 3 s
   with a 9 s hard budget. New service activation takes up to 180 s.
   Reserve **210 s detection + 60 s containment**
   for Source 1. Prometheus polls every 5 s with a 12 s deadline, scrape
   age up to 45 s, legacy textfile age up to 25 s and 2 s clock tolerance.
   Reserve **70 + 60 s** for Source 2. These cover the remote alarms
   (11/14 s), one crossing poll,
   and launch inside the first 10 s of containment. Verify the bounds in
   rehearsal. Unrecorded work has no such detection guarantee and needs
   the shared-failure decision above.

| Independently evaluated cap | Already counted request bound N | Reported token bound T | Additional requests D |
|---|---:|---:|---:|
| Packaged keys, summed across both | `2 × (REQUESTS − 1)` | `2 × (TOKENS − 1)` | `I + B(270)` |
| Prometheus | `min(PROM_REQUESTS − 1, PROM_ATTEMPTS − 1)` | `PROM_TOKENS − 1` | `I + B(130)` |

For each row, before the crossing burst the monitored successful requests
each have at least one counted attempt. Charge the crossing request in D.
Bound attempts by `5 × (N + D)`. With one fully metered serving attempt
per prior request, bound tokens by
`min(T, N × U) + (4 × N + 5 × D) × U`. This reserves four potentially
unreported retries per prior request and full cost for all in-flight and
later attempts. For missing serving usage charge `5 × (N + D) × U` and
budget any omitted requests separately. Missing bounds, guessed values
for B, Q or U, unverified plans or any possible paid path block authorization.

## Window-day proofs and enforcement drills

Run only in the **rebuilt isolated 5a lab**, before authorization. The
archive `/workspace/archive/reviewer-5a-lab-scripts-20261219/lab` is a
reference for rebuilding under the approved allocation and teardown plan.
Use fresh guests, private Gitea, lab Bao, disposable keys and isolated
router and Prometheus with the pinned schemas, scrape cadence, pod identity
and restart telemetry. Reproduce the planned routes and **every** serving
account with approved lab equivalents. The old guest scripts alone do
not supply this telemetry. Prove egress isolation and exclude production
destinations and credentials. If the required lab or account coverage is
unavailable, mark BLOCKED. Never point a fault or probe at production.

Use B's separate machines, time checks, variables and forwards with **lab**
endpoints and IDs throughout. Use the rebuilt lab's guarded wrapper for
every lab play. `play.sh` supplies `-i twins.yml`, runs `guard.sh` and checks
resolved hosts. Verify only reviewer-1 at 127.0.0.1:18221 and reviewer-2 at
127.0.0.1:18222. Ignore the production command printed by the watchers in
the lab. Prepare these commands on each stop console.

```bash
"$LAB/play.sh" ansible-playbook reviewers.yml -t reviewbot -e pr_reviewer_mode=off --list-hosts
"$LAB/play.sh" ansible-playbook reviewers.yml -t reviewbot -e pr_reviewer_mode=off
```

1. **Isolate the probes.** Stop all other traffic including scheduled
   probes, clear open calls, prewarm required counter series and wait for
   two unchanged scrapes. Start both commands below, one per machine,
   with fresh absent ID files. Wait for both baselines. Send exactly one
   authorized, small metered request per account using the corresponding
   host's packaged lab key and real route. Use controlled lab placement and verify
   the actual target. Exercise cache reads and writes and Codex reasoning.
   Capture `x-trajectory-id` at the client. Independently match principal,
   ID, route, model, provider, serving account, single completed attempt,
   exact usage and every token component in the journal. Publish the
   matching account-to-ID JSON object atomically on each machine **after**
   the calls settle, e.g. `{"claude":"id1","codex-2":"id2"}` for two seats.
   Neither a shared request nor an unmatched ID counts.

   ```bash
   python3 "$W/cap_watch.py" --plan "$PLAN" --keys "$K1" "$K2" \
     --selftest-live "$ESCROW/probes.json" | tee "$ESCROW/proof-keys.log"
   python3 "$W/cap_watch_prom.py" --plan "$PLAN" \
     --selftest-live "$ESCROW/probes.json" | tee "$ESCROW/proof-prom.log"
   ```

   Require within 180 s SELFTEST TRIP for both +1 thresholds per key
   and all three +1 Prometheus thresholds, the missing-token negative
   query and subsequent successful full query, both PASS and both exit 0.
   Match printed totals and per-kind deltas across logs with the journal.
   Reject all extra traffic. Repeat with an unrelated call or wrong ID
   and require refusal. Restore and repeat the clean proof.
2. **Normal mode.** Execute C–G with fresh controls, a full legacy
   reply/drain, both 0.3.0 status feeds, HOLD, stopped interval, CUT and
   final handoff. Confirm one baseline per source, cumulative counts and
   exit 0 with one call per counted review. Bind each seat increment to
   the right key. Use separate disposable legacy and packaged pairs.
   Prove legacy calls count toward the route cap while packaged deltas
   stay zero, then cross a route limit by adding packaged calls to the
   legacy drain. Verify a missing legacy reply and a call after legacy
   drain each trip Source 2. Repeat with reversed key arguments, swapped tunnels,
   stale or out-of-order files, a missing ready marker, premature finish
   during paused idle HOLD and finish after CUT without the owner's
   authorization marker. Require exit 2 on the affected console and an
   audible alarm. In separate normal-mode runs set
   **one** of REQUESTS, TOKENS, PROM_REQUESTS, PROM_ATTEMPTS or PROM_TOKENS
   to 1, keep the others high, and generate the crossing call. Exercise
   both hosts. Also set a threshold reached only by adding HOLD and CUT.
   Require the correct TRIP, bell, command and exit 2. In Bash save
   `rc=("${PIPESTATUS[@]}")` immediately after each expected failure pipeline
   with errexit temporarily off. Require watcher 2 and tee 0.

   **E. Strictness.** In separate lab runs force a router retry even if
   it ultimately succeeds, an upstream failure and a real multipart job
   making several calls for one counted review. Each must abort the window
   with TRIP, bell and exit 2. Both caps reject packaged retries and failures.
   Source 2 rejects legacy retries and failures. Require excess completions
   to trip when replies fall due or at drain on the respective watcher.
   For legacy, HOLD and CUT record per host and job the request IDs, attempt
   outcomes, calls and seat review increments. Measure the calls-to-reviews
   ratio for clean and multipart jobs, including part and integration calls.
   Record zero-review failures separately. Require the owner's signed
   acceptance of the measurements and all three aborts before authorization.

   **F. Journal dependency.** Disconnect the journal with both other
   counters healthy. Separately replay a full page that loses the anchor
   and a 500-row page after an empty baseline. Prove both watchers trip
   and exit 2 in each case on each packaged key. Repeat for the legacy
   journals on Source 2. Use lab fixtures for the boundary,
   keeping real REQUESTS below 500. Record the signed per-key limits,
   retained anchor and page counts. Missing proof blocks authorization.
3. **Faults.** Replay valid payloads through a lab fault proxy. Verify
   zero requests with null firstAt and lastAt arm successfully. Set
   journalSince one millisecond past baseline before arming and separately
   during polling with unchanged counts. Require refusal and TRIP respectively.
   Freeze key totals while advancing since, then freeze exporter values with
   fresh timestamps, in each case with a new metered journaled reply.
   Inject future start and end times, a one-hour cache rewrite with
   unchanged totals and a scrape counting a clearly later completion.
   Keep an open call unsettled for 45 s and verify heartbeats cease.
   Regress one kind while growing another, hide a single zero among two
   completions, drop one account/kind, change firstAt, age a scrape and
   disconnect each forward. Restart the lab router and regrow counters
   past baseline between samples. Stall and separately trickle status,
   usage, journal and Prometheus bodies past their deadlines. Require
   TRIP and exit 2 on each run. Separately suspend a watcher machine,
   block tee, close its terminal, send HUP and kill the process. Require
   the **other machine's** audible alarm by deadline even with no exit
   line. Break the tee pipe on each watcher and verify the terminal
   still rings and prints TRIP and the stop command on stderr with
   watcher exit 2. Kill each backup deadman, stall its ACK stream and
   suspend the backup machine in separate runs. Require the opposite
   machine's supervisor to ring within the original 11/14 s deadline.
   Record the signal or timeout when no process exit code exists.
4. **Stop for real on each simulated trip.** Each primary, backup and
   alternate must personally execute the guarded off play. Reset between
   drills. Trip while legacy is publishing, verify both reviewbot units
   and all timers stop, and repeat while packaged. Trip **mid-converge**
   while the fleet lock is held. Halt the conflicting controller and its
   pending tasks, fence restarts, and use direct recovery immediately if
   the play cannot proceed. Never queue behind a lock, delete a lock or
   let the interrupted play restart a publisher. Prove backup takeover by
   withholding primary acknowledgment. Require B's 5/10/60 s timing and
   recheck after all controller jobs terminate.
5. **Recovery console.** With SSH or the play unavailable, use both
   independent VM consoles (5a QEMU serial sockets
   `$LAB/run/reviewer-{1,2}.console`, see `start.sh`). Before arming prove
   authenticated console access and privilege on both, including the
   production equivalent read-only. Verify hostname and identity. As root
   disable and stop every inventoried timer, then both installed publisher
   services using `systemctl disable --now`. If stopping stalls, isolate
   ingress and use the preauthorized emergency process stop on each
   affected unit (`systemctl kill --kill-whom=all --signal=SIGKILL UNIT`
   with the stop job pending). The packaged unit has TimeoutStopSec=120,
   longer than the containment deadline. Verify inactive, disabled or
   absent, MainPID=0, no triggers or queued restarts, no listeners on
   8477/8478 and no new sends. Record lost in-flight work for H. Drill
   this path from alarm through verification within 60 s.
6. **Parallel key kill — owner-gated.** Require the owner's written
   pre-authorization for this window, exact ID pairs by phase, designated credential
   holder and alternate, revocation, recovery and replacement plan.
   Exercise only disposable lab keys in rehearsal. On trip the authorized
   holder independently issues authenticated `DELETE /admin/v1/keys/:id`
   for **each** ID through the protected router admin client, in parallel
   with the host stop within 10 s. Verify the namespace and ID against the
   sealed plan, both success statuses, `revokedAt`, inactive keys, denied
   subsequent admissions and no further attempts. Never log bearers or
   bodies. **DELETE is irreversible.** Reissue requires a new key and
   is an owner credential action. There is no disable path today.
   PATCH cannot disable a key because empty routes are rejected
   (`packages/plugins/api-keys/keys.ts:56–60`). DELETE denies new uses
   and removes placements (`index.ts:126`, `keys.ts:322–339`). It promises
   no cancellation of accepted work.
   Drill with open calls, confirm their terminal state and cost, and
   escalate unresolved calls to the owner for authorized upstream
   containment. Never assume host shutdown or revocation ended billing.
   Missing authority, failed revoke or unverified containment blocks GO.
   No automatic reissue or replay.

### Evidence required before authorization

Append one entry per run, fault, operator, account and handoff. Store
redacted evidence privately. Repeat failures after correction with new
run IDs and retain the failed entries. A blank, late or unverified result
blocks the freeze. Use this ledger format.

```text
run / UTC / lab build and inventory hashes / resolved targets / config revision / binaries
operator / alternate / machines and clock offsets / phase / fault / controller and lock state
host / key ID / route / account / provider / model / probe ID / outcome / attempts
journal preflight UTC / packaged key before→after, since, baseline_ms, journalSince / cache writes including 1h / replies and opens
legacy expiry and rollback deadline / C–D single-cap approval by Codex and Fable in writing, UTC
E job, calls, counted reviews, ratio / retry, failure and multipart trips / owner acceptance UTC
F per-key REQUESTS / journal anchor and page counts / both outage and truncation trips
scrape timestamps / pod UID and restarts / route, account, kind deltas / journal match
provider isolation / account utilization by phase / signed limits / B, Q, U evidence / both exposure calculations / plan windows and resets
baseline, marker and heartbeat times / expected and actual output / watcher and tee rc or signal
UTC fault, last beat, alarm due, audible alarm, primary ack, backup takeover, launch, verified stop
elapsed seconds / recaps / service, timer, PID, port and console evidence / no later restart
owner key authority / revocation times and checks / open-call disposition / residual cost
artifact paths and hashes / pass or block / corrective run / verifier and sign-off UTC
common-mode revision and signatures (both reviewers and owner) / final owner decision UTC
```
