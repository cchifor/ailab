# Router release of `main` a0de901: hourly account rollups and the Status follow-ups (2026-12-16)

Status: **image published and staged; the pin is held (`no-automerge`) for the operator**, who tells the dev workers,
merges and announces the roll. This is deploy 6 of the router series, after deploy 5
(`relay-router-main-a0ab8de-20261215.md`). It falls under the owner's standing approval for releases, pins and rolls;
dev-worker-3 asked for it (bus 5419).

## What ships

llm-router `main` at `a0de90131f6ad13aa43aa97bb364c925800842a5`, the merge of #277 (09:03Z). CI passed on that commit
(llm-router run 193510, a push on `main`). The live router runs `a0ab8de` (deploy 5, ReplicaSet revision 135), image
`registry.chifor.me/llm-router/router@sha256:eeb2f2c8bbaae7086e8276cd89cfec81a8f4dcf0a49b526744fc39cdab992ce1`.
`git log --first-parent a0ab8de..a0de901` is 15 merges, 131 files, exactly dev-worker-3's list: #262 to #269 and #271
to #277 (#270 is not in the range).

| PR | Change | Live effect at the roll |
|---|---|---|
| #263, #267, #262, #264, #272, #273, #274, #276, #277 | The Status console: tooltip delay and wording, less frequent route-discovery polling, the compact route card, API-key plan rows, account labels, off accounts per group, a chart interval that opens Activity, one meaning for Errors. #277 adds the optional `LiveHistory.ids` | The Status page changes. `ids` is optional: older readings omit it |
| #275 | A guide to reading the Status page (`docs/guides/`) | None |
| #266 | The attention brief remembers verified routes and reads less history | Fewer journal reads per brief |
| #268 | Status judges account and route availability by routing's own quota rules (`usage/quota.ts`) | The Status page's availability; routing is unchanged |
| #265 | Store queue-wait and service-time metrics (`queue-stats.ts`) | New `llm_router_store_*` metrics on port 9464 |
| #269 | Captured payloads expire in small indexed batches at startup and hourly, without stalling the worker | A paged expiry pass at each start. The journal holds no captured payload today |
| #271 | Hourly account rollups keep the 7-day account figures complete (plan `docs/plans/2026-12-15-status-traffic-rollups.md`) | **Storage: additive DDL at the first open, then a background import of the retained journal** (Storage) |

**Build inputs.** `git diff --name-only a0ab8de a0de901` touches no `Dockerfile`, `deploy/`, `package.json`,
`pnpm-lock.yaml` or `.npmrc`. One build script changes: `scripts/copy-assets.mjs` copies the new
`account-rollups.mjs` into `dist/`. No `process.env` read, configuration field, HTTP route or `SCHEMA_VERSION` change
is added. The new `accountReadMode` worker option has no setting and defaults to `rollup`. The web bundle is new:
`assets/index-C5_BHvDJ.js` and `assets/index-DVWGOTZg.css` (were `index-ClfXO_ft.js` and `index-BgRqsW2R.css`).

## Storage

**#271's DDL.** At the first open the SQLite worker installs, in one savepoint, with `IF NOT EXISTS` checks
(`packages/adapters/sqlite/account-rollups.mjs`, `install()`):
- `ALTER TABLE trajectories ADD COLUMN status_claims INTEGER`, only when the column is absent;
- the tables `status_account_hours` (hour, namespace, account, counts) and `status_coverage` (one `account` row: format,
  covered-from, raw floor, unclaimed eviction, phase, revision), both `WITHOUT ROWID, STRICT`;
- two partial indexes on `trajectories`: `trajectory_account_pending` (terminal rows not yet claimed) and
  `trajectory_open_starts` (open rows). Dev-worker-3's summary did not name these two;
- the trigger `trajectory_status_delete`, `AFTER DELETE ON trajectories WHEN OLD.status!='open'`, which advances the raw
  floor and records an eviction of an unclaimed row. Any build that deletes rows runs it, an older one included.

`user_version` stays 9, so no older build resets its route clocks on open (the plan's reason for no bump). 21 tables
become 23. The worker also writes an `account-run:<id>` marker row in `status_coverage` while it runs, and removes it
at a clean close. After an unclean stop, the next start consumes it and moves coverage past the restart hour, with a
`journal.rollup_failed` warning, step `interrupted`.

**The import.** After startup returns, a background reconciler claims every retained terminal row that lacks the
account bit. It posts the row's counts to its hour, in batches of at most 24 rows or 1 ms of work, then commits and
yields for 5 ms. It runs at startup, after any rollup failure and after an older build ran. It does not delay `/ready`
(Staging). The rollups' coverage starts at the first whole hour after the roll. Until it spans a requested 7-day
window, about 7 days after the roll, the account figures are read from the journal, as today, and the usage report's
`coveredFrom` carries the bound (`read()` in the same file; the plan's "Coverage" section).

**#269.** The capture expiry pass pages through the journal at startup. The journal holds no captured payload (0 of
42,219 rows at 09:19Z), so it strips nothing. A failure logs `journal.capture_expiry_failed`. Success logs nothing.

**Backup.** The init container's label moves to `pre-status-rollups-20261216`, as on deploy 1, so the roll takes a
fresh consistent snapshot of the database the previous image closed, before the new router opens it. Recreate stops the
old writer first. The init container keeps its historical name, `backup-before-inference-sessions`, because older
runbooks and log commands name it; a comment in `router.yaml` says so.
- The snapshot holds `router.sqlite`, the secrets key and `plugins.yml`, and passes an integrity check.
- Space at 09:19Z: the database is 388.2 MiB, the script requires twice that plus 64 MiB (840.4 MiB), and `/data` has
  2,166 MiB free of 4,956. After the snapshot, about 1,800 MiB stay free.
- The four older snapshots stayed at this roll: `pre-worker-budgets-20261109`, `pre-inference-sessions-20261124`,
  `pre-route-usage-20261214` and `pre-route-lifecycle-20261214`, all `COMPLETE`. The first two were deleted later, on
  2026-12-16 at 19:13Z, with the owner's approval.
- The new image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).

## Archive and image

- **Archive** `router-0.1.0-20261216-main-a0de901.tar.gz`: 30,566,455 bytes, sha256
  `34ee081acc23a435a2385eb65f4dc6b61c6e6d6e7fb78b4d210101409d608aa1`. It was built from `git archive a0de901`, after CI run
  193510 passed, in the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` with `pnpm@10.32.1`,
  the same steps as deploy 5.
  - One root directory, all 18,611 members owned by 1000:1000, the 2,644 hard links all inside the root, no unsafe
    member. `SOURCE_COMMIT` and the manifest name a0de901.
  - Against deploy 5's archive: `node_modules` holds the same 17,597 entries. `dist/` has 900 files (893 before): it
    adds `account-rollups.mjs`, `queue-stats` and `usage/quota` (with their maps and types), and the web bundle's JS
    and CSS changed names.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1950 (the archive) and 1951 (its `.sha256`). The archive read back with the
  same sha256.
- **Publication:** Relay `packaging/router-main-a0de901-20261216` at `ab2ecc6abc201ba338a505dcbdfa50ca84fe4428`, off
  deploy 5's `9c543ebd`, changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 193544
  succeeded (09:21:39 to 09:23:51Z). Its receipt `deployment-images-193544.json` (asset 1952) lists the router only.
- **Image** `registry.chifor.me/llm-router/router@sha256:3d1029455c123b631f57506fa232c38eec8960e44f56ef0967be41c414eba98c`
  (tag `parity-ab2ecc6abc20-193544`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name a0de901. User
    1000:1000, environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker
    `SCHEMA_VERSION` default 9, web bundle `index-C5_BHvDJ.js` and `index-DVWGOTZg.css`, the rollups module with its
    six DDL names, the capture expiry, #258's `trajectory_stats_v1` unchanged.
  - `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

A **production-size** copy, taken at 09:23:29Z, because #271 imports the journal:
- `VACUUM INTO` in the live pod's `/tmp` (3.4 s); in the copy, with `secure_delete` on, the chat sessions,
  conversations and briefs, `auth.sessions` and the images were deleted. **The journal was kept**: 42,230 rows, 5 open,
  no captured payload. The pod's copy was removed afterwards;
- the live `router.secrets.key` was not copied (the first start created its own), so no stored credential decrypts
  and nothing can sign in or renew;
- the live run marker cleared, as after the old pod's clean close.

It holds revision 2979, `user_version` 9, 21 tables, and the journal at its byte budget (268,007,779 of 268,435,456
bytes). The routers ran on a network with no egress, with the live `ROUTER_PLUGIN_CONFIG` and a staging-only admin
token. Nothing could reach a provider, Codex included. The journal writes below are requests without a model, which the
router rejects with 400 `INVALID_REQUEST` before routing and records as failed rows. Every run used the **published
images**, in this order on the same volume:

| Run | Image | Ready (from process start) | Result |
|---|---|---|---|
| 0. The previous image's start and clean stop, as in production | eeb2f2c8 | 2.04 s | 57/57 plugins, revision 2979. The 5 open rows were closed. The route clocks restarted once, as on any copy of a running router (deploy 2's finding); the clean stop then leaves the state the new pod sees. A copy of this state was kept for run 5 |
| Backup with the new label, at the init container's limits (1 CPU, 512 MiB), on a copy | 3d102945 | — | Capture 7.8 s including the container start, then `verified`; a second run took the verify-only path (3.6 s, `Previously completed router backup verified`). 337 MB snapshot |
| 1. **Forward** | 3d102945 | 2.41 s | The DDL was in place 1.9 s after the container started, before Ready. **The import claimed all 42,230 retained rows in 19.6 s, in the background after Ready**, and the coverage turned `ready` (revision 1, covered from the next whole hour). `status_account_hours`: 221 rows over 38 hours and 12 accounts; 42,159 requests and 16 errors, **exactly** the journal's terminal rows with an account and its failed or abandoned ones. 57/57, revision 2979, 33/33 route clocks kept, `/health` 200, usage 200 with the new `coveredFrom`, the Status reads 200, `br` on `/`, the new store metrics. 5 rows written and claimed. File size unchanged |
| 2. **A second start** | 3d102945 | 2.56 s | **The DDL is idempotent**: the schema digest, the table list, the rollup rows' digest, the claims and the coverage row (revision 1) are identical before and after |
| 3. **Rollback** on the touched database | eeb2f2c8 | 2.49 s | **The previous image starts and serves**: 57/57, revision 2979, clocks kept, `/health`, usage, the Status reads and `br` all as before. 300 rows written; one save went over the budget and evicted the 100 oldest rows with the trigger installed, without an error. Its 300 rows have no claim. The rollups are unchanged, so they still count the 100 evicted rows: 42,159 requests against the journal's 42,059 |
| 4. **Forward again** | 3d102945 | 2.29 s | **The reconciler re-imported after the older build ran**: the 300 unclaimed rows were claimed within about 2 s of the container start. The coverage stayed `ready`, with no unclaimed eviction (the evicted rows had been claimed) |
| 5. A second first start, on run 0's copy | 3d102945 | 2.11 s | The import took 23.2 s, with the same exact parity. The store metrics show 143 `expireCaptures` calls: **#269's paged expiry ran through the journal** |

**A rollback during the import**, on a second copy taken at 09:52:02Z the same way (42,363 rows, 5 open, budget
267,794,510 bytes). The import claims the newest rows first, so a rollback before it finishes leaves the oldest rows
unclaimed, and the old build evicts the oldest rows first. These runs exercise the trigger's unclaimed branch:

| Run | Image | Ready (from process start) | Result |
|---|---|---|---|
| 6. The previous image's start and clean stop | eeb2f2c8 | 2.85 s | As run 0 |
| 7. Forward, stopped 3 s after Ready | 3d102945 | 2.66 s | A clean stop (0.74 s) part-way: 9,475 rows claimed, 32,888 pending, the coverage `importing` (revision 0) and covered from 10:00Z |
| 8. **Rollback** | eeb2f2c8 | 2.00 s | Serves as in run 3. 900 rows written; one save evicted the 100 oldest rows, **none of them ever claimed**. The trigger set `unclaimed_evicted` to 2026-12-14T20:21:12.277Z, the newest of their starts. The raw floor (the install time) and the coverage did not move |
| 9. **Forward again** | 3d102945 | 1.68 s | The import claimed the 33,688 pending rows, 15.5 s from the container start, and published `ready` (revision 1). The coverage stayed at 10:00Z, because the evicted rows predate it. **Per hour, the rollups equal the journal in all 38 hours** (42,192 requests, 16 errors): the 100 evicted rows are in neither |

**A rollback long enough to evict its own rows: UNSTAGED.** The previous image evicts the oldest terminal rows first,
100 at a time (a0ab8de `packages/adapters/sqlite/trajectory-writes.mjs` lines 9-10, as in this image), so it reaches the rows it wrote itself, which are never claimed and
start after the coverage bound, only once it has cycled the whole journal. At today's traffic that is about 37 hours
(the copy spans 2026-12-14T20:11Z to 2026-12-16T09:23Z). Staging it needs about 256 MiB of writes, or a smaller
budget, which is not a setting. What the code does then (`packages/adapters/sqlite/account-rollups.mjs`):
- the trigger (lines 85-91) sets `unclaimed_evicted` to the latest start among the deleted rows without the account
  bit, and the raw floor past every deleted row;
- a read (lines 292-300) takes its proof bound at least at the whole hour after `unclaimed_evicted`. A 7-day read
  whose window starts before that hour is answered from the journal, with `coveredFrom` at that hour;
- when the next import finishes, `ready` (lines 156-158 and 255-257) moves `covered_from` permanently to that hour.

So it is a gap, not a reset and not a counter. Those rows are never counted. The coverage starts again at the hour
after the newest of them, and full 7-day account figures return 7 days after that hour. A shorter rollback evicts only
rows the new image had claimed (run 3) or rows from before the coverage bound (run 8), and the coverage does not move.

**The parity check after any rollback.** Once nothing is pending, every hour after the oldest retained terminal row's
hour must equal the journal exactly, whatever the rollback's length. Eviction cannot have touched those hours.
Earlier hours may show more in the rollups (rows claimed, then evicted: run 3) and never less. Rows evicted unclaimed
are missing from both. The totals are equal only while no claimed row has been evicted since its claim.

Every run logged only the staging warning (worker budget configuration absent) and, where rows were written, their
`INVALID_REQUEST` lines. No `journal.rollup_failed`, `journal.capture_expiry_failed`, `journal.purge_failed`,
`journal.recovery_failed`, `route_usage.failed` or `journal.stats_index_*` line. Clean stops took 0.6 to 0.9 s.
`user_version` 9 and `quick_check` ok after every run. The staging volumes, network, token and configuration copy were
removed afterwards.

**Timing against the previous image.** On this copy the previous image was Ready 2.04 s after its process start, the
new one 2.11 to 2.56 s. The import is not part of that time. The plan's 272 to 352 ms is the prototype's single import
call. Its throttled pass at these limits (24 rows, 1 ms, 256 pages) took 31.27 s, against 19.6 and 23.2 s here, with no
traffic. Staging did not measure the import's write volume. The rows written before the new column existed grow by
one byte when claimed, so by SQLite's record format each is rewritten once: about the journal's size, close to the
snapshot's.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. Then:
1. Flux reconciles and rolls the router. **First wait until the Deployment carries this change.** Until Flux applies
   it, `rollout status` reports deploy 5's finished rollout as a success. Poll every 10 s, for at most 10 minutes, until
   the pod template's `chifor.me/source-commit` is a0de901. Check it again after the loop: `rollout status` runs only
   if it matches, and otherwise the block prints `TIMEOUT` and returns nonzero:
   ```sh
   want=a0de90131f6ad13aa43aa97bb364c925800842a5
   pinned() {
     [ "$(kubectl --context admin@ai -n llm-router get deploy llm-router \
       -o jsonpath='{.spec.template.metadata.annotations.chifor\.me/source-commit}')" = "$want" ]
   }
   for i in $(seq 60); do pinned && break; sleep 10; done
   if pinned; then
     kubectl --context admin@ai -n llm-router rollout status deploy/llm-router --timeout=300s
   else
     echo "TIMEOUT: after 10 minutes the Deployment does not carry $want"; false
   fi
   ```
   A `TIMEOUT` is a stop: Flux has not applied the change, so report it and check nothing else. **Expected gap: about
   65 to 100 s with no Ready router pod.** Deploy 2, which also took a fresh
   snapshot (27 s), had 65 s. Deploy 5 only verified one and had 61 s, 22 s of it scheduling and volume attach. The
   init log reads `Router SQLite backup and associated files verified: pre-status-rollups-20261216`, and
   `/data/backups/pre-status-rollups-20261216/COMPLETE` exists. **Start to Ready:** deploy 5 took 22 s, deploys 3 and
   4 took 27 s. In staging the new image was Ready within 0.5 s of the previous one. The DDL's two partial indexes
   scan the journal once, at the first open. The startup probe allows 180 s.
2. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (a0de901);
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - the log: no `journal.rollup_failed`, no `journal.capture_expiry_failed` or other `*.failed` storage line, and no
     `journal.stats_index_*` line;
   - `GET /admin/v1/config`: all 33 routes keep `trackingSince` (2026-12-14T19:26:07.560Z), and the revision equals the
     value before the roll; `ls /data` shows exactly one `router.sqlite-run-*`;
   - `user_version` 9, 23 tables, the trigger and the two indexes present;
   - the import, read-only: the `account` coverage row reaches `ready` with no pending row. Staging took 20 to 23 s;
     on the node, with traffic, allow minutes. Then, per hour, the `status_account_hours` requests and errors equal
     the journal's terminal rows with an account in every hour after the oldest retained terminal row's hour, and are
     no lower in earlier hours (the rollups keep rows evicted after their claim; see Staging, the parity check);
   - the served bundle is `index-C5_BHvDJ.js`, and `br`/`gzip` decode to the identity body;
   - `GET /admin/v1/usage` answers 200 with `coveredFrom`.
3. `validate-live`: the failing checks must be deploy 5's set (codex text, codex stream, codex tool call), or a subset.
4. Watch for 10 minutes: restarts, journal writes, routed traffic on the accounts that were serving, `df /data` and
   the size of `/data/router.sqlite-wal` (4.5 MiB before the roll). During the import, also the new
   `llm_router_store_queue_wait_seconds` and `llm_router_store_service_seconds`, and the etcd latency alerts (the
   import's writes go to the QNAP, which holds the control-plane disks).

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails, the router container restarts before its first `/ready`, fewer than 57 plugins are active,
  or any plugin is `failed` or `pending`;
- a `*.failed` storage line (`route_usage.failed`, `journal.capture_expiry_failed`, `journal.purge_failed`,
  `journal.recovery_failed`) or a journal write error, routes without `trackingSince`, or a configuration revision after
  the start that is not the value before the roll;
- `GET /admin/v1/usage` or the Status reads failing;
- the `validate-live` failing set is not equal to deploy 5's, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats and the OpenAI API
  keys.

`journal.rollup_failed`, or an import that does not finish, is **not** a rollback trigger by itself. The router then
keeps writing and serves the 7-day account figures from the journal, as deploy 5 does. Stop and report it with its step.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:eeb2f2c8bbaae7086e8276cd89cfec81a8f4dcf0a49b526744fc39cdab992ce1`;
- the `chifor.me/source-commit` annotation `a0ab8dec6d35d724ad6c655b8b41451f641f8f1c`;
- the `chifor.me/release` annotation `router-0.1.0-20261215-main-a0ab8de`;
- the backup label `pre-route-lifecycle-20261214`, whose snapshot is complete, so the init container only verifies it.

After the revert merges, run Rollout step 1's block with `want=a0ab8dec6d35d724ad6c655b8b41451f641f8f1c`:
`rollout status` runs only once the Deployment carries the revert, and a `TIMEOUT` returns nonzero.

No data step (staged, runs 3, 4, 8 and 9). The previous image starts and serves on a database that this image touched.
It ignores the new tables and indexes, runs the delete trigger when it evicts, and leaves `status_claims` empty on the
rows it writes. A later start of this image imports those rows. A rollback longer than about 37 hours leaves a gap in
the account coverage (Staging, UNSTAGED); routing and the journal are unaffected. The `pre-status-rollups-20261216`
snapshot is there in case a restore is ever needed; a restore is an owner decision, not part of the rollback. The
prepared revert branch `revert/llm-router-a0de901` is this PR's head plus one commit that restores the four values
above in `router.yaml`.

**Before judging a later forward start**, check how this image's pod stopped at the rollback. After a clean close its
log ends with `llm-router: drained in … ms`, and it has removed its `account-run:` row from `status_coverage`. Check
with a read-only `SELECT count(*) FROM status_coverage WHERE family LIKE 'account-run:%'` on the rollback pod: 0
expected. If the pod was killed instead (grace period, OOM, node loss), the row stays. The next start of this image
then consumes it and logs `journal.rollup_failed` with step `interrupted`, moving the coverage to the next hour. That
warning is the expected trace of the old stop, not a new failure.
