# Router release of `main` f1ee614: Status reads from a covering journal index (2026-12-15)

Status: **image published; the pin is held (`no-automerge`) until the dev workers are told**. This is deploy 4 of the
router series, after deploy 3 (`relay-router-main-e55a8c4-20261215.md`). It falls under the owner's standing approval
for releases, pins and rolls. **No production-copy rehearsal:** the owner decided at about 07:35Z (through the
operator) to release #258 straight to production. #258's plan asked for that rehearsal (llm-router
`docs/plans/2026-12-14-status-load-perf.md`, "IX production-copy rehearsal"); this roll measures on the live pod instead.

## What ships

llm-router `main` at `f1ee61468b6aa8e31f5cf837affec3aa4d166c2b`, the merge of #258 (07:31:27Z). CI passed on that commit
(llm-router run 191284, a push on `main`). The live router runs `e55a8c4` (deploy 3), image
`registry.chifor.me/llm-router/router@sha256:ffeaf88392e36a5c188b6d01b62591fa6ee03332c734d26d2be368dccaf7e840`.
`git log --first-parent e55a8c4..f1ee614` is #258 alone, 15 files.

| PR | Change | Live effect at the roll |
|---|---|---|
| #258 | The Status statistics and usage reads use a covering index on the journal, `trajectory_stats_v1`: the six ordinary columns and one small JSON array of the validated counts, route, latency, protocol, mode and request-shape types, behind one `CASE WHEN json_valid(data,2)` guard. The reads name it with `INDEXED BY`. The trajectory list query moves into `trajectory-list.mjs`, unchanged | The router builds the index once at start, before `/ready`. `GET /admin/v1/stats` and `/admin/v1/usage` read the index instead of every journal row |

**How the index is installed** (`installStatsIndex`, `packages/adapters/sqlite/stats.mjs`). After recovery and the
schema stamp, one `BEGIN IMMEDIATE` transaction reads the `trajectory_stats_v*` indexes, drops older versions, and, when
`trajectory_stats_v1` is absent or its SQL differs, checks the journal for a row whose JSON is not valid, runs
`CREATE INDEX trajectory_stats_v1 …` and `ANALYZE trajectories`, and deletes any old refusal marker. Later starts find
the index with the same SQL and build nothing.
- **A malformed journal row** rolls the transaction back, saves the row's id in the existing `kv` table (namespace
  `journal.stats_index_failed`, key `trajectory_stats_v1`), and logs `journal.stats_index_failed` at warn. The reads keep
  the scans, as deploy 3 does. A later start rechecks that row by its id first.
- **The index dropped by another connection** after start: the next read logs `journal.stats_index_missing` at warn
  and that worker falls back to the scans.
- **A successful build logs nothing.** Its time shows in start-to-ready.
- #258's measurements: on 44,200 rows the final build took 1,040 ms locally and the index took 6,447,104 bytes. A first
  version took 5,233 ms. Production has 42,034 rows on the iSCSI volume, so expect seconds; the startup probe allows
  180 s (3 s × 60). A journal save got +0.08 to +0.7 ms slower at p95 in its write benchmarks.

**#252 stays dormant**, as in deploy 3: the deployment still sets neither `WORKSPACE_SUBSCRIPTIONS_*` variable.

**Build inputs.** `git diff --stat e55a8c4 f1ee614` touches no `Dockerfile`, `deploy/`, `package.json`, `pnpm-lock.yaml`
or `.npmrc` file. `scripts/copy-assets.mjs` gains one line, which copies `trajectory-list.mjs` into `dist/`. The new
`process.env` reads are in the benchmark and rehearsal scripts, which the archive does not ship. No environment variable
and no configuration field is new. The web bundle is unchanged (`assets/index-CggH85tA.js`).

## Storage

No `SCHEMA_VERSION` change: the worker's target stays `user_version` 9, and no application table is added. Two schema
objects are new: the index, and SQLite's own `sqlite_stat1` table, which `ANALYZE` creates. Counted the way the deploy-3
record counted (every table in `sqlite_master`), the list goes from 20 tables (digest `1f7ddaa3…`, `sqlite_sequence` the
only internal one) to 21.

Before the roll (08:02:55Z): `router.sqlite` 407,068,672 bytes, WAL 4,544,392 bytes, 42,034 journal rows, page size 4,096,
`/data` 2,169 MiB free of 4,956. The index needs a few MiB and the build writes it through the WAL.

**Backup.** The init container's label stays `pre-route-lifecycle-20261214`. Its snapshot is complete, so the init only
verifies it and logs `Previously completed router backup verified` (deploy 3 did the same in about 1 s). No new snapshot.

## Archive and image

- **Archive** `router-0.1.0-20261215-main-f1ee614.tar.gz`: 30,414,719 bytes, sha256
  `4433451a990896645d78d30572d10f5645843145f396b5458fc1f221808eef16`. It was built from `git archive f1ee614`, after CI run
  191284 passed, in the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` with `pnpm@10.32.1`,
  the same steps as deploy 3.
  - One root directory, all 18,604 members owned by 1000:1000, the 2,644 hard links all inside the root, no unsafe
    member. `SOURCE_COMMIT` and the manifest name f1ee614.
  - Against deploy 3's archive: `node_modules` holds the same 17,597 entries. `dist/` has 893 files against 892; the
    new one is `dist/packages/adapters/sqlite/trajectory-list.mjs`.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1906 (the archive), 1907 (its `.sha256`) and 1908 (the receipt
  `deployment-images-191325.json`). The archive read back with the same sha256.
- **Publication:** Relay `packaging/router-main-f1ee614-20261215` at `be151acaf0c01642d743bdc5276928067bf18c90`, off
  deploy 3's `bf33e02a`, changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 191325
  succeeded (08:04:28 to about 08:05:45Z). The receipt lists the router only.
- **Image** `registry.chifor.me/llm-router/router@sha256:e62b9575c9cc57b4a912be06fae34db863d844ace8f2717e8e3829b1df987304`
  (tag `parity-be151acaf0c0-191325`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name f1ee614. User
    1000:1000, environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker
    `SCHEMA_VERSION` 9, web bundle `assets/index-CggH85tA.js`, `installStatsIndex` and `trajectory-list.mjs` present.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
  - `scripts/smoke-production.mjs` passed in the image with no network.
  - **The rollback image runs the same SQLite.** Deploy 3's image is also Node 26.10.0 with SQLite 3.53.4, and
    `json_valid(x,2)` works in both. Every journal write evaluates the index expression, so an image whose SQLite lacked
    it would fail its writes while the index exists. This one keeps maintaining the index, as #258's plan expects.

## Staging: none

The owner released this without a production-copy rehearsal. The image passed its offline smoke; the build time, the
reads and the writes are measured on the live pod (Rollout, Results).

## Rollout

1. Before the roll, on the live deploy-3 pod (`llm-router-7f5464c4f4-d9wt7`): the state above; the three Status reads,
   **each alone** (one endpoint at a time, cold then repeated at once, 20 s before the next, nothing else sent), through a
   port-forward, time to first byte, at 08:05:43Z:

   | Read | Cold | Repeat | Bytes |
   |---|---|---|---|
   | `GET /admin/v1/stats?window=24h` | 0.790 s | 0.708 s | 18,515 |
   | `GET /admin/v1/stats?hours=24` | 0.699 s | 0.636 s | 10,991 |
   | `GET /admin/v1/usage` | 0.546 s | 0.011 s | 28,301 |

   Then the `validate-live` baseline (copied into the pod's `/tmp`, run with the pod's own token, then removed; it writes
   2 revisions). It ran 08:10:59 to 08:12:17Z and failed **codex text, codex stream and codex tool call** only (deploy 3
   had also failed image generation and assistant image; both now pass on the local qwen-image). The revision after it
   is **2972**.
2. Push the prepared revert branch `revert/llm-router-f1ee614`: this PR's head plus one commit that restores deploy 3's
   pins in `router.yaml`. Tell the four dev workers on the bus (a heads-up, then "rolling now"). Then merge through the
   owner gate, let Flux reconcile, and `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router
   --timeout=300s`. Right after the merge, open the revert branch's PR, held with `no-automerge`, so that a rollback is
   one owner merge once its checks pass; close it when the watch passes.
   **Expected gap: about 58 s with no Ready router pod, plus the index build** (deploy 3: old pod deleted 04:56:43Z, new
   pod Ready 04:57:41Z; the router took 27 s from its start to Ready). The init log reads
   `Previously completed router backup verified`. A slow start fails only if the init container fails or the startup
   probe's 180 s run out. **A single startup-probe kill is the rollback point** (the router container restarts without
   ever answering `/ready`): the build's transaction is lost with the process, so the next start builds from zero
   again, and it also has to recover the WAL the lost build wrote. Do not wait for a second attempt; use the emergency
   path under Rollback.
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (f1ee614);
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - the log: no `journal.stats_index_failed` or `journal.stats_index_missing` line, and no `*.failed` storage event;
   - the database (read-only): `trajectory_stats_v1` exists, no refusal marker in `kv`, `sqlite_stat1` has rows for
     `trajectories`, `user_version` 9, the 20 tables plus `sqlite_stat1`; WAL and free space;
   - `GET /admin/v1/config`: all 33 routes keep `trackingSince` (2026-12-14T19:26:07.560Z), and the revision equals the
     step 1 value; `ls /data` shows exactly one `router.sqlite-run-*`.
4. Time the three reads, each alone, as in step 1, right after Ready. The pod has just started (cold page cache, cold
   JIT), so these figures are recorded but not compared.
5. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
6. Time the three reads again, each alone, now that the pod has served `validate-live`. **These are the figures compared
   with step 1, repeat against repeat** (and cold against cold, for the record). dev-worker-3's target is 0.3 s or less
   for each stats read.
7. Watch for 10 minutes: restarts, journal writes, and routed traffic on the accounts that were serving.

**Rollback triggers.** Roll back (below) on any one of these:
- the router container restarts before its first `/ready` (one startup-probe kill: use the emergency path), the init
  container fails, fewer than 57 plugins are active, or any plugin is `failed` or `pending`;
- a `*.failed` storage line or a journal write error, routes without `trackingSince`, or a configuration revision after
  the start that is not the step 1 value (the router writes none at start);
- both stats reads slower in step 6 than in step 1, repeat against repeat (a regression rather than a missed target);
- the `validate-live` failing set is not equal to the step 1 set, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats and the OpenAI API
  keys.

`journal.stats_index_failed` (a refused install) or `journal.stats_index_missing` is **not** a rollback trigger by
itself: the router then reads with the scans, as deploy 3 does. Stop and report it with the refusal marker's row id.

## Rollback

Revert this change **first**. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:ffeaf88392e36a5c188b6d01b62591fa6ee03332c734d26d2be368dccaf7e840`;
- the `chifor.me/source-commit` annotation `e55a8c498e53091e48ee084608bfafe4fcef2e9b`;
- the `chifor.me/release` annotation `router-0.1.0-20261215-main-e55a8c4`.

The previous image keeps maintaining the index (same SQLite, above) but does not require it: its reads name no index,
so SQLite's planner may still pick `trajectory_stats_v1`, now that `sqlite_stat1` describes it. Results are the same
either way. #258's per-write cost (+0.08 to +0.7 ms at p95) stays with the previous image until the index is dropped.
The backup label does not change and no configuration step is needed.

**Emergency path, when the router is down** (a startup-probe kill, or no Ready pod at all), in seconds and before the
revert merges. Flux re-applies the Deployment at its next apply (the `apps` Kustomization reconciles every 10 minutes
and, while unhealthy, retries every minute), and it takes over any field written under a field manager whose name
starts with `kubectl`. So both commands use another manager:
1. `kubectl --context admin@ai -n flux-system patch kustomization apps --type=merge -p '{"spec":{"suspend":true}}'
   --field-manager=relay-runbook`. This pauses Flux for every application under `apps`; tell the operator.
2. `kubectl --context admin@ai -n llm-router patch deploy llm-router --field-manager=relay-runbook --type=strategic -p`
   with deploy 3's values: both container images (`backup-before-inference-sessions` and `router`) set to the `ffeaf883…`
   digest above, and both pod annotations set to the e55a8c4 values above, so that the revert's later apply changes
   nothing and does not roll the pod a second time.
3. Merge the revert PR through the owner gate. Then resume with the same patch and `"suspend":false` under the same
   field manager, ask Flux to reconcile (`reconcile.fluxcd.io/requestedAt` on the GitRepository and on `apps`), and
   check that `apps` applied the revert and that the Deployment did not roll again.

Then remove the index or not, **by the rollback's cause**:
- **Journal writes** (a journal write error, a `*.failed` storage line, or writes that got slow): reverting the image
  does not help, because the previous image still evaluates the index expression on every write. **Drop the index**:
  in the router pod, open `/data/router.sqlite` with `node:sqlite` (WAL mode, beside the running router) and run
  `DROP INDEX IF EXISTS trajectory_stats_v1`. Then check that new journal rows complete and that no storage error line
  follows, before calling the rollback done.
- **Anything else** (startup, plugins, reads, `validate-live`, routed traffic): dropping the index is optional.

SQLite removes the index's `sqlite_stat1` row with it; the rows `ANALYZE` wrote for the older journal indexes stay and
only inform the query planner. Rolling forward again rebuilds the index at start.
