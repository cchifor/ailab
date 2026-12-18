# Router release of `main` 6b77f83 (2026-12-18)

**Deploy 12** goes on top of [deploy 11](relay-router-main-c0ba2db-20261218.md) (`c0ba2db`, ailab #2455).
**#308 is the only change callers should notice in normal production traffic.** After a Claude subscription stalls,
a fresh usage reading can steer later requests away from an exhausted seat. Weekly Status reads stay on the
journal. [Reverting the pin](#rollback) restores deploy 11 without a database restore or settings edit.

## What ships

llm-router `main` at `6b77f839acd2dbcbf3529b0598b03710896d5039` adds eight merges to `c0ba2db`.

| PR | Change |
|---|---|
| #298 (`abffeb1`) | The B1 reader lets saves run between queued scans, caches seven-hour groups of caller and duration totals and checks which hours are ready during import. These changes are inactive in journal mode. |
| #300 (`03ac6f7`) | A malformed saved plugin entry can no longer hide a startup failure in a newly added catalog plugin with the same name. |
| #303 (`2b521d5`) | The #286 follow-ups recheck CLI shims, hide command paths in launch errors and handle missing fallbacks during canary checks. They also limit Status polling when discovery is off and restrict Messages discovery to eligible targets. |
| #302 (`2023e75`) | Five flaky tests from #299 now handle hour boundaries, slow Status rendering, warm worker reuse and SQLite lock contention. Only tests changed. |
| #304 (`61fea4c`) | A failure in the plugin startup report can no longer block startup or mask the original error. The router tries to log `plugins.startup_report_failed` once per boot. |
| #306 (`039542e`) | For session turns with uncertain outcomes, Messages, Chat and Responses JSON errors explicitly advise against retrying (`x-should-retry: false`). Open event streams omit the header. |
| #307 (`72a951b`) | B1 PR 4 adds `ROUTER_STATS_READ_MODE` and `scripts/rehearse-status-cutover.mjs`. In `tests/status-cutover.test.ts`, the default journal reader reproduces the weekly HTTP and `route_stats` answers from main byte for byte. |
| #308 (`6b77f83`) | The narrower fix for #205 calls the existing `service.refresh` after a suspicious Claude subscription failure and any failover. Each pod can run one automatic check at a time outside `maxRunning` and the manual probe slots, with a 20 s deadline including preparation. |

## Storage

**Keep `pre-status-hours-20261217` from deploy 9.** On this upgrade the SQLite schema stays unchanged.
No new tables, columns, indexes, triggers or migrations apply. `packages/adapters/sqlite/sqlite-worker.mjs`
still stamps `user_version` 9. Init verifies the existing snapshot on both the roll and the rollback.

- `ROUTER_STATS_READ_MODE` stays unset. In llm-router, `apps/router/stats-read-mode.ts` selects `journal` and
  `apps/router/main.ts` passes that choice through `packages/plugins/storage-sqlite/index.ts` to the worker.
  `packages/adapters/sqlite/account-rollups.mjs` and `packages/adapters/sqlite/status-hours.mjs` continue
  maintaining the existing hourly account, route name, caller and duration tables. Account traffic has its own reader.
- **Only `shadow` and `rollup`** install the disposable cache in `packages/adapters/sqlite/status-slots.mjs`.
  It adds `status_map_slots(bit, h, owner, data)` with primary key `(bit, h)` and six invalidation triggers
  (insert, update and delete on each of `status_principal_hours` and `status_duration_hours`). Journal mode
  creates no cache. Its cleanup (removing such triggers and clearing recognized cache rows and reservations) only
  has work to do when an earlier `shadow` or `rollup` enablement left those artifacts behind. Production has never
  run either mode, so for the production database as it stands nothing changes and init only verifies the snapshot.

## Archive and image

- **Archive** `router-0.1.0-20261217-main-6b77f83.tar.gz`, SHA-256
  `17efa8c8b2a85e3a7420dde2e1027eb227022c6e597ed72446c041cbe0d7e7e8`, `sourceDateEpoch` 1797543630.
- **Image** `registry.chifor.me/llm-router/router@sha256:49276e0373834f7c9f8aa1a41794d631c2d92537e276ce296b903f5704043bdb`
  for both the backup init and the router. OCI config
  `sha256:9e4ccf1b234fd8499f63cfbbc713937cef1345f1d65ab1c4de3a73016a0e16f6`.
- **Relay packaging** `packaging/router-main-6b77f83-20261218` at
  `45ff22c2237d77c54b907c6465437c58ed7224b4`, BuildKit v0.33.0.
- **CI publication:** Relay run 196400 (#6476) on `45ff22c2`, completed with success at 09:36:31Z on
  2026-12-18, tag `parity-45ff22c2237d-196400`. Receipt `deployment-images-196400.json` on Relay release `v0.2.0`
  (asset 2027, SHA-256 `7adf3b9ca9145e02d37efd38fa0818c8c003645447c05473867adc2ed88fa729`) gives `router.pinned` and `manifestDigest` 49276e03…43bdb. The run built, loaded
  (containerd store) and published that exact manifest; its production smoke and backup test passed.
- **Independent check from dev-worker-3** before this PR: the attached archive (asset 2025, 32,538,752 bytes)
  hashes to `17efa8c8…7e7e8` and its `.sha256` (asset 2026) to `637d241b…`, both byte-identical to the build
  here; an anonymous registry read of the manifest hashes to 49276e03…43bdb.

**Two independent linux/amd64 builds on dev-worker-3** used fresh exports, dependency stores and BuildKit
daemons on 2026-12-18. Both produced identical archives, manifests, configs, compressed layers and layer diff IDs.

| Build | Archive start | Image start | Finish | OCI manifest SHA-256 |
|---|---|---|---|---|
| A | 05:49:53Z | 05:50:22Z | 05:51:07Z | `49276e0373834f7c9f8aa1a41794d631c2d92537e276ce296b903f5704043bdb` |
| B | 05:52:59Z | 05:53:28Z | 05:54:11Z | `49276e0373834f7c9f8aa1a41794d631c2d92537e276ce296b903f5704043bdb` |

<details>
<summary>All nine uncompressed layer diff IDs in both builds, in image order</summary>

```text
sha256:119aaab78849620efdb76820b1033715e7f2b6878dcb17494fc30f2bbc18ab64
sha256:dff9076f696cfb52ac99baa50e1d148935117233667b6a145ae60109642637f6
sha256:bd0966898939cfb2895870cf662af1caeae35005a5bb9b7974a053884fbaacbf
sha256:03c1fc065307d6459f428a201304ea664403569cf69cd24c207ea85776e69193
sha256:1b5e63d8e059070ffa873b98e60510e1592c6557bf916bd1962d9b708a2701c1
sha256:fa3d9e2919356aa0cf802b133b96c21fe68ce396226d6d580e4d2fb7e5f56139
sha256:cb06764e7e0c45e705c4983b5701fa8de8d4616bfd75b1289187abbaaaaaa19a
sha256:fc472f54c82c86ac14c381080b60cbf0a3a8a7d92ccbc2011f38d93349e02f2c
sha256:8d841c168f017885bcd4beb6a4c6c20c05907c1fd2c0fa20789a19c124cba194
```

</details>

Local evidence on dev-worker-3 under `/workspace/archive/llmr-deploy12-20261218/` includes `README.md`,
`a.log`, `b.log`, `a-digests.json` and `b-digests.json`.

## Staging

Both local images passed the production smoke and live WAL backup tests, including repeat verification and
corruption rejection. **No cluster rehearsal, ailab end-to-end test or B1 cutover rehearsal on a production
copy ran.** The quiet-machine read gates on `6b77f83` passed (llm-router #309, 90 cells, 0 failed limits).
They compare the opt-in rollup reader with the journal. This pin keeps the journal selected.

The production-shaped startup smoke used deploy 11's epoch-0 fixture, five synthetic subscription seats and
the extracted archive on the pinned Node runtime as UID 1000 with `--network none`. The saved `provider-claude`
settings were `transport: sdk-resume`, `warmSessions: false`, `maxRunning: 8` and `clientHints: drop`.
The fixture deliberately disabled `provider-mock`. The startup report in `startup/saved.log` confirms all three disables.

```json
{"level":30,"time":1797573079681,"service":"llm-router","event":"plugins.startup","active":54,"refused":[],"disabled":["provider-mock","server-registration","worker-budget-authority"],"saved":57,"msg":"54 of 57 saved plugins active."}
```

The fresh control had 55 of 57 active. Both boots returned 200 on `/health` and `/ready`, confirmed the packaged
default was `journal` and exited cleanly on SIGTERM. Neither logged `plugin.refused` or `plugins.startup_report_failed`.
The saved composition stayed unchanged. These offline checks did not exercise a live subscription.

A separate local check opened one disposable SQLite database with the workers from `c0ba2db`, `6b77f83`
in journal mode and `c0ba2db` again, using llm-router's `scripts/status-writer-fixtures.mjs` on Node 24.22.0.
Each worker saved a synthetic request. All four hourly tables received data, all 72 schema entries stayed
identical and each integrity check passed. The old worker read back a sample probe reading saved by the new one.

## Pod resources

The memory request rises from 2560Mi to **2816Mi** and the limit from 3584Mi to **4096Mi**; the CPU request and
limit are unchanged. #308 runs at most one automatic Claude seat check per pod, outside `maxRunning`, so the rule
becomes: sizing = `822 + (N + 1) × 210` MiB for N = `maxRunning`; request ≥ sizing; limit ≥ sizing / 0.7. At the
live `maxRunning` of 8 the sizing is 310 + 512 + 9 × 210 = 2712 MiB, above the old 2560Mi request, and 2712 / 0.7
≈ 3874 MiB, above the old 3584Mi limit. 2816Mi covers the sizing with a little margin, so the reservation says what
the pod may really need, and 4096Mi keeps the worst case at about 66 % of the limit. With 4096Mi the 0.7 rule allows
at most `maxRunning` 8; at 100 % the limit holds about 14 runs ((4096 − 822 − 210) / 210). The operator chose both
values on 2026-12-18. The node then had
room: talos-agent-node-1 had about 15.1 GiB allocatable and 3,222 Mi requested across 13 pods (2,560 Mi of it
the router), with 3,471 Mi in use (22%); the router pod itself used about 467 Mi. The sizing rule is also in
`router.yaml` beside the request and in [the runbook](llm-router.md).

## After the roll

Verify both image digests, the source and release annotations and the init log
`Previously completed router backup verified`. **Expect production to repeat deploy 11's 57 of 57**
in `plugins.startup`, with the following fields.

```json
{"active":57,"refused":[],"disabled":[],"saved":57,"msg":"57 of 57 saved plugins active."}
```

For every name in `refused`, read the corresponding `plugin.refused` line even if the pod is Ready.
If the report itself fails, look for `plugins.startup_report_failed` and check `GET /admin/v1/plugins`.

**Watch the next Claude seat failure (#308).** Use the account ID to follow the same seat across these checks.

1. In the trajectory, look for `attempt.failed` with `SEAT_PROTOCOL_ERROR` (for example
   `claudeResultCategory: incomplete_turn`) or `TIMEOUT` with `phase: wait` after the CLI launched.
   Local queue waits, cancellations and recognized client, authentication or model refusals do not trigger a check.
   The probe runs after the request finishes. It adds no cooldown and never replays the failed turn.
2. On Status or `GET /admin/v1/usage`, check the seat's `probe.lastAttemptAt`, `probe.ok`, `limits.source`
   (`probe`), `limits.observedAt` and `limits.windows`. A successful reading can show **Checked**. An account-wide
   weekly window going from 99% to 100% without usable credits should show **Limited** and a reset time when known
   (`limits.limitedUntil`). On later requests, expect `routing.evaluated` to give `quota_exhausted:weekly`
   until reset or a newer reading replaces it. **Limited** alone or a faded older gauge cannot prove exclusion.
3. The router can skip the probe if windows are under a minute old, an automatic check launched on that seat
   in the last minute or the automatic slot is busy. A deadline expiry also counts as skipped and preserves
   the previous check result. For **Check failed**, inspect `probe.error`. Failures after launch back off
   from five minutes to an hour.
4. In the pod log, `claude.run_unreaped` with `automatic: true` and `accountId` means process exit could not
   be confirmed. Automatic checks pause until exit is confirmed. Foreground and manual slots remain available.
   Watch pod memory under load. One extra CLI can add about 210 MiB beyond the eight ordinary runs.

See llm-router `docs/subscriptions.md` (“Checking a stalled Claude seat”), `tests/claude-exhausted-seat.test.ts`,
`packages/modules/inference/index.ts`, `packages/plugins/usage/index.ts`, `packages/plugins/provider-claude/index.ts`
and `apps/web/pages/status/AccountCards.tsx`. The Status fields also serve manual checks. There is no separate
automatic success log event.

## Rollback

**To return to deploy 11 (`c0ba2db`), revert this pin.** Let the journal worker shut down cleanly during
the Recreate rollout. The revert restores both images to
`registry.chifor.me/llm-router/router@sha256:01390ab0122bc440242d68573502bdaf49a7f601dce2cbf115014308c2fd34f5`,
`chifor.me/source-commit` to `c0ba2db7db645b1a0eeb3f5026f93c54534b90f0` and `chifor.me/release` to
`router-0.1.0-20261217-main-c0ba2db`. Reverting the whole commit also returns the memory request to 2560Mi and the
limit to 3584Mi, which is the sizing deploy 11 was run with (no automatic check); keeping 2816Mi and 4096Mi would be
harmless too.

- Leave the v9 database, journal, hourly rows, claims, coverage and retention state in place. Deploy 11 continues
  the same hourly writes and expiry (`packages/adapters/sqlite/account-rollups.mjs` and `status-hours.mjs`).
  The automatic trigger goes away. Saved probe readings can still affect routing until replaced or reset.
  Both versions use the same `usage` key space and `limits:<accountId>` format in `packages/plugins/usage/index.ts`.
- The roll saves no settings. The reader choice is process-only, and `c0ba2db` understands every `provider-claude`
  save from this version. The settings schema and epoch-0 omissions stay the same in
  `packages/plugins/provider-claude/index.ts` and `packages/kernel/settings.ts`. Session receipts keep their format
  (`packages/plugins/inference-sessions/service.ts`). Recheck active plugins after the revert.
  For an older rollback to deploy 9, keep [deploy 11's saved entry check](relay-router-main-c0ba2db-20261218.md#rollback).
- **If anyone enabled `shadow` or `rollup` separately**, follow llm-router `docs/runbooks/status-week.md` before
  starting an older image. Stop those workers, restart this build in journal mode and shut it down cleanly.
  If `journal.slot_disarm_busy` appears, resolve writer contention and repeat. Check a closed backup for zero
  slot triggers and zero rows in `status_map_slots` if present. Hold on unknown or renamed caches or leftover hooks.
  Keep the authoritative hours intact.
