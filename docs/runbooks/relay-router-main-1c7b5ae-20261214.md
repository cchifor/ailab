# Router release of `main` 1c7b5ae: route usage (SQLite v8), out-of-balance keys, pinned aliases and Status trends (2026-12-14)

Status: **image published and staged; the pin is held (`no-automerge`) until the dev workers are told**. dev-worker-3 asked for
this release in llm-router#245 (final target in comment 178454). It falls under the owner's standing approval for
releases, pins and rolls.

## What ships

llm-router `main` at `1c7b5ae655f293b6d5c506ed903c647ac7436999`, the merge of #239. CI `verify` passed on that commit
(llm-router run 190080). The live router runs `6934f67` (deployment revision 130), image
`registry.chifor.me/llm-router/router@sha256:376f22817018e375adedaa64f9d6d4e328c0c501781329675a807b272a2a67bf`.
`git log --first-parent 6934f67..1c7b5ae` is eight merges:

| PR | Change | Live effect at the roll (dev-worker-3's description in llm-router#245, checked against the diff) |
|---|---|---|
| #229 | Status summary trends, server part: a windowed error series and a short live-peak history | About 10 minutes of 30-second peaks kept in memory. Nothing persisted |
| #231 | Protocol capture: each trajectory records its ingress protocol, the target that served it, the mode, and three booleans (history, declared tools, cache hints); clients are told which endpoint and features each route supports | Optional JSON fields in the existing journal rows, no content. No migration or retention change |
| #238 | Status shows what each route's callers actually use | Status page only |
| #241 | A test fix | None |
| #235 | Pinned aliases (`RoutePolicy.targetModel`), and new API accounts default to `exposeModels: false` | Nothing until someone pins a model. Existing accounts keep their direct access |
| #236 | Status summary tiles show how each figure moved, and date figures when a refresh fails | Status page only |
| #237 | Billing refusals (`out_of_balance`, `spend_limit`) are classified; the refused key leaves routing for its billing window, and it is rechecked after 15 minutes, then an hour, then every six hours; `x-should-retry: false` on billing failures; 429 `CAPACITY_UNAVAILABLE` when every target is excluded | anthropic and anthropic-4 (monthly credit spent, which is normal) leave routing once classified (two refusals, or one and a matching key check); their pools' other keys keep serving. The key checks of the 6934f67 roll no longer repeat every minute on a billing refusal |
| #239 | Route usage: last-use and fallback times per route, the idle flag, **SQLite schema v7 to v8** | Five new tables and a run sidecar (below). Optional `trackingSince`, `lastUsedAt`, `lastFallbackAt` and `idle` on admin reads. Routing is unchanged |

**Build inputs.** `git diff --stat 6934f67 1c7b5ae` touches no `Dockerfile`, `deploy/`, `package.json`,
`pnpm-lock.yaml` or `.gitea/` file. `scripts/copy-assets.mjs` gains one line that copies the new
`packages/adapters/sqlite/route-usage.mjs` into `dist/`. No new environment variable: the only `ROUTER_` reference in
the diff is a comment on `ROUTER_DRAIN_MS`. No plugin settings schema changed; the `usage.manualKeyChecks` description
now mentions the billing backoff. `ROUTER_PLUGIN_CONFIG` is unchanged.

**Configuration.** One optional field, `RoutePolicy.targetModel` (#235), unset until someone pins a model. The
previous image's policy schema is not strict, so it would drop a pin silently: restore any pinned route with
`PUT /admin/v1/config` before rolling back. There are none at roll time.

## Storage: SQLite v7 to v8 (#239)

- **Tables.** `route_usage` (one row per configured route), `route_usage_hours`, `route_usage_pending`,
  `route_usage_runs` and `route_usage_state`, all `CREATE TABLE IF NOT EXISTS` in one transaction, plus the index
  `route_usage_expiry`. Existing tables are untouched. The worker stamps `user_version` 8 last.
- **Seed.** The first open seeds last-use times from the retained seven-day journal and configuration history.
  Observation (`trackingSince`) starts at the migration in every case, so the 14-day idle clock starts at the roll.
- **Run sidecar.** Each process holds an OS lock on `/data/router.sqlite-run-<uuid>` (an empty SQLite file) and a
  matching `route_usage_runs` row. A clean close removes both. A crash leaves them, and the next start then restarts
  every observation clock once.
- **Older image.** The 6934f67 worker ignores the new tables and stamps `user_version` 7 on every open. When this
  build opens a version below 8 again, it treats the gap as unproven and restarts every observation clock: never a
  false idle, but the 14 days start again.
- **Drain.** The drain is now clamped to 38 s so that drain, storage close and watchdog fit the 60 s grace. The live
  `ROUTER_DRAIN_MS=20000` stays within it.
- **Logs.** A successful migration logs nothing. Only a failure logs, as `route_usage.failed` ("Route usage
  observation interrupted", with its step). The evidence of a successful migration is the absence of that line and
  `trackingSince` on every route in `GET /admin/v1/config`.
- **Backup.** The init container's label moves to `pre-route-usage-20261214`, as earlier migrations did, so the roll
  takes a fresh consistent snapshot before the v8 migration. Recreate stops the old writer first.
  - The snapshot holds `router.sqlite`, the secrets key and `plugins.yml`, and passes an integrity check.
  - Size: the database is 407 MB. The script requires twice that plus 64 MiB free, and `/data` has 2.8 GB free.
  - The 2026-11-24 snapshot stays.
  - Staging shows that the rollback needs no restore (below). The snapshot is there in case one is needed.

## Archive and image

- **Archive** `router-0.1.0-20261214-main-1c7b5ae.tar.gz`: 29,653,666 bytes, sha256
  `93f2af552e9d4b6efdabe8f7e7175715d46c83690cc26aac0659a921be5c0d22`. It was built from `git archive 1c7b5ae` in the
  pinned runtime `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`
  (Node 26.10.0) with `pnpm@10.32.1`.
  - One root directory, every member owned by 1000:1000, no unsafe member. The manifest names 1c7b5ae.
  - Compared with the live 6934f67 archive: `node_modules` is identical (17,596 entries). `dist/` has 850 files
    against 822, the 28 new ones including `route-usage.mjs`, and a new web bundle.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): asset 1897 (the archive), 1898 (its `.sha256`) and 1899 (the receipt
  `deployment-images-190446.json`). The archive read back with the same sha256.
- **Publication:** Relay `packaging/router-main-1c7b5ae-20261214` at `977fd9ed79e06f2066a201abbf2b7abf06f26f5e` changes
  only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 190446 succeeded (queued 10 minutes,
  about one minute of work).
- **Image** `registry.chifor.me/llm-router/router@sha256:b55093e303df8102aa3c53e69045ad7dc2daf4950e0d7c98c94cd48553d35bc6`
  (tag `parity-977fd9ed79e0-190446`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name 1c7b5ae. User
    1000:1000, Node 26.10.0, worker `SCHEMA_VERSION = 8`.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
  - `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

**Data.** `VACUUM INTO` of the live database, read-only, in the pod's `/tmp`, at 17:45:54Z: revision 2960,
`user_version` 7, 4.9 s. In the copy, the journal (44,098 trajectories), chat sessions, conversations and briefs,
`auth.sessions` and 2 images were deleted, then the copy was vacuumed again. The result is 7,020,544 bytes. The pod
copy was removed, and its sha256 matched on both sides. With it, the live `plugins.yml` (7,156 bytes) and the live
`ROUTER_PLUGIN_CONFIG`; the secrets key was not copied. All of it sat in a Docker volume (1000:1000, mode 0600), and
the containers ran read-only with no egress, as uid 1000, with the live environment.

The copy before any start:
- `user_version` 7, integrity `ok`, no foreign-key violation;
- 11 tables: audit 3,547 rows, bindings 20, config 1, config_history 200, images 0, kv 121, placements 285,
  plugin_states 0, secrets 21, storage_budget 1, trajectories 0;
- revision 2960, 33 routes, 20 accounts, 19 of them enabled.

**Baseline** (the live image on a clone of the copy):
- Ready in 154 ms, with 57 plugins active and none pending or failed.
- 19 accounts enabled and ready: subscription 8, local 4, API 7. One subscription account is off (`reauth_required`).
- Health, ready, config, models, routes, live, stats, pools, usage and the web page all answered 200. An
  unauthenticated config read got 401.
- No revision written, and `plugins.yml` unchanged.
- At start it rewrites the `updated_at` of two `subscription` rows in `kv`: same keys and values.

**Migration (this image, on the copy):**
- Ready in 199 ms: 57 active, revision 2960, the same 19 enabled and ready accounts. Every endpoint answered as in
  the baseline. `plugins.yml` unchanged, no revision written, no audit row.
- It answered the same 60 s later.
- `GET /admin/v1/config`: all 33 routes carry `trackingSince`, none is idle.
- While running, one `router.sqlite-run-<id>` (0 bytes) beside the database.
- SIGTERM: drained in 85 ms. Afterwards no sidecar, and `route_usage_runs` is empty.
- After the close:
  - `user_version` 8, integrity `ok`, no foreign-key violation. 16 tables and 10 indexes (the v7 copy had 11 and 9).
  - `route_usage` holds 33 rows, one per configured route, all `tracking_since` = the start. `route_usage_state` holds
    1 row (revision 2960), and `route_usage_hours`, `route_usage_pending` and `route_usage_runs` are empty.
  - The 11 existing tables have the same row counts. 10 are byte-identical; `kv` differs only in the `updated_at` of
    the two `subscription` rows, as in the baseline.
  - The journal seed could not be exercised: the copy has no journal rows. Live has about 44,000 in the seven-day
    window.
- Log: no `route_usage.failed` and no other new line. The build logs nothing for a successful migration, so the
  post-roll check is the absence of that line plus `trackingSince`, not a migration line.

**Rollback** (the live image `376f2281…` on the migrated copy):
- Ready in 146 ms, 57 active, revision 2960, the same 19 enabled and ready accounts. Every endpoint answered as in
  the baseline, and `plugins.yml` was unchanged. Admin config has no `trackingSince`, as expected.
- After its clean stop: **`user_version` 7** (dev-worker-3's statement confirmed). The five tables are still there,
  and all 16 tables are byte-identical to the state before the rollback. No sidecar.

**Roll forward again** (this image, same data):
- Ready, 57 active, revision 2960, 19 ready. `user_version` 8.
- Every route's `tracking_since` moved to the new start (18:04:55Z to 18:07:14Z): the clocks restart, as described.
- One sidecar while running; none after the clean close, and `route_usage_runs` empty.

**Two more starts:**
- A plain restart (clean stop, start) keeps `tracking_since`.
- A SIGKILL leaves the sidecar and one `route_usage_runs` marker. The next start was Ready (57 active, 19 ready).
  It restarted the clocks once (to 18:08:18Z), removed the dead run's sidecar and marker, and held only its own
  sidecar. After its clean close: no sidecar, no marker, `user_version` 8, integrity `ok`.

## Rollout

1. `validate-live` baseline on the live router (copied into the pod; it writes 2 revisions). Record the names of the
   failing checks. The known set is codex text, codex stream and codex tool call (bare `model: 'codex'`). Note the
   configuration revision before the merge.
2. Tell the dev workers on the bus. Then the operator merges (the owner's standing approval), Flux reconciles, and
   `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`. Recreate: about 20 s with no router pod.
   The backup init container takes the `pre-route-usage-20261214` snapshot first (see Storage). The copy time adds to
   the gap. Afterwards, check that its log reports the snapshot and `/data/backups/pre-route-usage-20261214/COMPLETE`
   exists.
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT`;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - no `route_usage.failed` and no `pools.sync_failed` in the log (a successful migration logs nothing);
   - `GET /admin/v1/config`: all 33 routes carry `trackingSince`, and the revision is the one from step 1;
   - `ls /data` shows exactly one `router.sqlite-run-*`, the running pod's.
4. anthropic and anthropic-4 (monthly credit spent) are classified `out_of_balance` after two refusals, or one refusal
   and a matching key check, and leave routing (`accounts[].balance` in `GET /admin/v1/usage`). Their pools' other
   keys keep serving, and their rechecks move from about once a minute to 15 minutes, an hour, then every six hours.
   Expected, not a trigger.
5. The Status page serves the new bundle (`assets/index-CwEtJ0ki.js`).
6. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
7. Watch the journal for 10 minutes.

**Rollback triggers.** Roll back (below) on any one of these:
- the pod is not Ready, fewer than 57 plugins are active, or any plugin is `failed` or `pending`;
- a `route_usage.failed` or `pools.sync_failed` line, or routes without `trackingSince`;
- a configuration revision that the router writes at start. Staging wrote none at five starts of this image.
  `account.health_changed`, and `account.models_refreshed` from a changed Codex listing, happen on either image: judge
  them by their audit action, not by the count;
- the `validate-live` failing set is not equal to the step 1 set, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats, the local qwen
  servers, and the OpenAI API keys.

**Not triggers:** `out_of_balance` and its 429 `CAPACITY_UNAVAILABLE` or `upstream` answers for requests that only
anthropic or anthropic-4 could serve; the same on another API key whose balance turns out to be empty.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:376f22817018e375adedaa64f9d6d4e328c0c501781329675a807b272a2a67bf`;
- the `chifor.me/source-commit` annotation `6934f6784baf7eec70ec4dc1c8b1a77bc25a3891`;
- the `chifor.me/release` annotation `router-0.1.0-20261214-main-6934f67` (deployment revision 130).

Restore any pinned route first (#235). No database restore is needed: the previous image starts and serves on the v8
data, ignores the five tables and stamps `user_version` 7. Rolling forward again restarts the observation clocks.
