# Router release of `main` a0ab8de: the compact Status account card (2026-12-15)

Status: **rolled out**: Ready at 16:54:33Z on 2026-12-15, and no rollback trigger fired (Results). Dev-worker-3
accepted it (bus 5286), and the Claude seats' windows are as expected (Results). This is deploy 5 of the router
series, after deploy 4 (`relay-router-main-f1ee614-20261215.md`). It falls under the owner's standing approval for
releases, pins and rolls; the owner approved #261's card today (dev-worker-3's request, bus 5245).

## What ships

llm-router `main` at `a0ab8dec6d35d724ad6c655b8b41451f641f8f1c`, the merge of #261 (14:41:19Z). CI passed on that commit
(llm-router run 192180, a push on `main`, 14:58:33 to 15:09:47Z). The live router runs `f1ee614` (deploy 4, ReplicaSet
revision 134), image
`registry.chifor.me/llm-router/router@sha256:e62b9575c9cc57b4a912be06fae34db863d844ace8f2717e8e3829b1df987304`.
`git log --first-parent f1ee614..a0ab8de` is three merges, 29 files:

| PR | Change | Live effect at the roll |
|---|---|---|
| #259 | Marks the Status, routing and load plans delivered: `docs/plans/` only, 3 files | None |
| #260 | Compares the delivered Status read times like for like: `docs/plans/` only, 2 files | None |
| #261 | The compact Status account card. The console's account card (`AccountCards.tsx`, the new `PlanRows.tsx`, `charts.tsx`, `format.ts`, `styles.css`) shows two plan-limit rows and an always-visible activity section. The `usage` plugin's report gains two optional, display-only fields: `limits.displayWindows` (every window from its own latest reading; one that a newer reading of the same seat left out stays until its own reset) and `expectedWindows` (the windows a provider reports: Claude `weekly` and `weekly · overage included`, Codex `primary`). The saved reading gains an optional `display` array. Routing still reads `windows` only | The Status page shows the new card. Each subscription's saved reading gains `display` at its next reading |

**The server-side change** is three files: `packages/plugins/usage/index.ts` (`displayAfter`, `displayNow`, the saved
`display`, the report's two fields, `registerProbe(provider, probe, { windows })`), `provider-claude/index.ts` (its two
windows) and `provider-codex/index.ts` (its one). The rest of the range is `apps/web/`, `docs/`, `README.md` and tests.

**Build inputs.** `git diff --stat f1ee614 a0ab8de` touches no `Dockerfile`, `deploy/`, `scripts/`, `package.json`,
`pnpm-lock.yaml` or `.npmrc` file. No `process.env` read, configuration field, HTTP route, migration or `SCHEMA_VERSION`
change is added: the `usage` plugin's `Config` schema is unchanged. The web bundle is new: `assets/index-ClfXO_ft.js`
and `assets/index-BgRqsW2R.css` (were `index-CggH85tA.js` and `index-rDhgxSbm.css`).

**The saved `display` field and the previous image.** The saved readings live in the `kv` table (namespace `usage`, key
`limits:<account>`, JSON). In the previous image (f1ee614):
- the readings load with a plain cast after `JSON.parse`, with no schema, so an unknown field cannot refuse the load;
- every reader of a reading (routing, metrics, the chat brief, the configuration tools, route pointers) reads `windows`,
  `status` and the other fields it knows;
- `publicLimits` strips `seat` and `statusObservedAt` only, so its `GET /admin/v1/usage` passes a saved `display` through
  as `limits.display` until that account's next reading. Its console does not read the field;
- its next reading for an account saves a new object without `display`. This is from reading the code, not from
  staging: in f1ee614's `packages/plugins/usage/index.ts`, the usage service's `record()` builds the saved reading as
  `{ ...observation, ...status, seat }` (line 345) from the incoming reading. `steadied()` spreads that new reading, not
  the saved one (line 30), and a windowless reply copies back only `windows`, `observedAt` and `source` (lines 347–351).
  `persist()` then writes that object to the kv table (`putKv`, line 316). a0ab8de rebuilds `display` from such a
  reading (`before.display ?? displayOf(before)`).

So a rollback needs no data step. Staging (run 3 below) shows the first three points: the previous image loads readings
that carry `display`, its usage report answers 200 and passes the field through, and nothing logs an error. Staging had
no egress, so the previous image took no new reading there: the fourth point rests on the code reading above.

## Storage

No `SCHEMA_VERSION` change: `user_version` stays 9, and the 21 tables stay as they are (digest `97309028…`). Only the
`usage` namespace's values change: each reading carries one `display` entry per window it shows (one or two today).

**Backup.** The init container's label stays `pre-route-lifecycle-20261214`; its snapshot is complete, so the init only
verifies it and logs `Previously completed router backup verified`. No new snapshot.

**Journal index.** `trajectory_stats_v1` exists with this image's SQL (#258 is unchanged), so the start builds nothing
and logs no `journal.stats_index_*` line.

## Archive and image

- **Archive** `router-0.1.0-20261215-main-a0ab8de.tar.gz`: 30,430,774 bytes, sha256
  `5362edde619d417b8f1643db10eafd3f347eb9cf0e04eae3f40a9dc5ba83f21f`. It was built from `git archive a0ab8de`, after CI run
  192180 passed, in the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` with `pnpm@10.32.1`,
  the same steps as deploy 4.
  - One root directory, all 18,604 members owned by 1000:1000, the 2,644 hard links all inside the root, no unsafe
    member. `SOURCE_COMMIT` and the manifest name a0ab8de.
  - Against deploy 4's archive: `node_modules` holds the same 17,597 entries, and `dist/` the same 893 files. Only the
    web bundle's JS, CSS and source map changed names.
  - The served card strings are in the new bundle and not in the old one: `at-axis` (JS 1, CSS 1), `plan-rows` (JS 4,
    CSS 2), `Newest reading` (JS 1).
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1909 (the archive) and 1910 (its `.sha256`). The archive read back with the
  same sha256.
- **Publication:** Relay `packaging/router-main-a0ab8de-20261215` at `9c543ebd4202599ad3195302d2d03d1814e710b2`, off
  deploy 4's `be151aca`, changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 192254
  succeeded (dispatched 15:16Z, queued for a runner until 15:26:27Z, done 15:27:47Z). Its receipt
  `deployment-images-192254.json` (asset 1911) lists the router only.
- **Image** `registry.chifor.me/llm-router/router@sha256:eeb2f2c8bbaae7086e8276cd89cfec81a8f4dcf0a49b526744fc39cdab992ce1`
  (tag `parity-9c543ebd4202-192254`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name a0ab8de. User
    1000:1000, environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker
    `SCHEMA_VERSION` 9, web bundle `index-ClfXO_ft.js` and `index-BgRqsW2R.css` with the card strings, `displayAfter`
    and `displayNow` present, #258's `trajectory_stats_v1` unchanged.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
  - `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

A production copy, taken at 15:18:51Z:
- `VACUUM INTO` in the live pod's `/tmp`; in the copy, the journal, chat, `auth.sessions` and images were deleted, then
  the pod's copy was removed;
- no `router.secrets.key`, so every credential is `key_mismatch` and nothing can sign in or renew;
- the live run marker cleared, as after the old pod's clean close.

It holds revision 2974, `user_version` 9, 21 tables and 10 saved readings, none with `display`. The routers ran on a
network with no egress, with the live `ROUTER_PLUGIN_CONFIG` and a staging-only admin token, in this order on the same
volume:

| Run | Ready | Result |
|---|---|---|
| 1. a0ab8de (the archive) on the copy | 1.20 s | 57/57 plugins (ids digest `68048b47…`, as live), revision 2974, 33/33 routes kept `trackingSince` 2026-12-14T19:26:07.560Z (pairs digest `e7c6ab2c…`). `/`, the JS, the CSS and the worker: `br` and `gzip` decode to the identity body, `Vary: accept-encoding`, `identity` carries `Content-Length`. The served JS and CSS carry `at-axis`, `plan-rows` and `Newest reading`. `GET /admin/v1/usage`: 20 accounts; the 9 configured subscriptions with a reading carry `limits.displayWindows` (claude-5 two windows, the others one), built from readings that have no `display` yet; `expectedWindows` is `weekly` + `weekly · overage included` on every Claude seat and `primary` on every Codex seat; no `display` field in the report. Clean stop; the readings were not rewritten |
| 2. `display` written | | Every saved reading with windows (10) given the `display` that a0ab8de saves with a reading, computed by the archive's own `displayAfter` (no reading can reach a router with no egress) |
| 3. **Rollback: e62b9575** on that data | 1.83 s | 57/57 plugins, revision 2974, 33/33 routes kept `trackingSince` (same digest). Its own bundle (`index-CggH85tA.js`, no card strings) with `br`, `gzip` and `identity` as before. `GET /admin/v1/usage` answers 200 with every reading, each passing its saved `display` through as `limits.display`, and no `displayWindows` or `expectedWindows`. No warning or error line beyond the staging one (worker budget configuration absent). With no egress it took no new reading, so the 10 readings still carry `display` after its stop: this run does not exercise its save path |
| 4. **Forward again: a0ab8de** | 1.31 s | 57/57, revision 2974, the clocks kept. Every subscription's `displayWindows` read from the saved `display`; no `display` in the report |
| 5. **The published image** `eeb2f2c8…` on that data | 1.63 s | `/app/SOURCE_COMMIT` a0ab8de, 57/57, revision 2974, the clocks kept. The same compression, served card strings and usage report as runs 1 and 4: `displayWindows` and `expectedWindows` on all 9 subscriptions with a reading, no `display` |

Runs 1, 2 and 4 used the archive in the pinned runtime, before the image was published; run 5 the image itself. Every
run was Ready under 2 s, and each logged one warning, the staging one. Clean stops. `user_version` 9 and the 21 tables
(digest `97309028…`) after every run. The staging volumes, network, token and configuration copy were removed
afterwards.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. Then:
1. Flux reconciles and rolls the router: `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router
   --timeout=300s`. **Expected gap: about 60 to 80 s with no Ready router pod** (deploy 3: 58 s; deploy 4: 80 s, 20 s of
   it an in-flight stream ending at the old pod's exit). The init log reads `Previously completed router backup
   verified`. The startup probe allows 180 s.
2. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (a0ab8de);
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - the log: no `*.failed` storage line and no `journal.stats_index_*` line;
   - `GET /admin/v1/config`: all 33 routes keep `trackingSince` (2026-12-14T19:26:07.560Z), and the revision equals the
     value before the roll (the router writes none at start); `ls /data` shows exactly one `router.sqlite-run-*`;
   - `user_version` 9, 21 tables;
   - the served bundle is `index-ClfXO_ft.js` with the card strings, and `br`/`gzip` decode to the identity body;
   - `GET /admin/v1/usage`: `expectedWindows` on the Claude and Codex seats, `limits.displayWindows` on every seat with a
     reading, and no `display` field.
3. `validate-live`: the failing checks must be deploy 4's set (codex text, codex stream, codex tool call), or a subset.
4. Watch for 10 minutes: restarts, journal writes, and routed traffic on the accounts that were serving.

**Rollback triggers.** Roll back (below) on any one of these:
- the router container restarts before its first `/ready`, the init container fails, fewer than 57 plugins are active,
  or any plugin is `failed` or `pending`;
- a `*.failed` storage line or a journal write error, routes without `trackingSince`, or a configuration revision after
  the start that is not the value before the roll;
- `GET /admin/v1/usage` failing, or a subscription that had a reading before the roll answering without `limits`;
- the `validate-live` failing set is not equal to deploy 4's, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats and the OpenAI API
  keys.

A card that renders wrong but leaves routing and the report intact is a console bug: report it, and roll back only if
the operator decides so.

## Results (2026-12-15)

Merged at 16:52:44Z as `ae392b20` (head `8fdfc3c6`). The GitHub mirror was at `ae392b20` by 16:53:30Z; one
`reconcile.fluxcd.io/requestedAt` request on the `apps` Kustomization, and the deployment carried the new image at
16:53:32Z (generation 136). No rollback trigger fired. No revert PR was opened. The prepared branch
`revert/llm-router-a0ab8de` (`cccbaa99`) was kept until dev-worker-3 accepted the deploy (bus 5286), and is deleted
once this record merges.

| Step | Result |
|---|---|
| 1. Roll | Old pod `llm-router-6cc4bdf598-28q6n` killed at 16:53:32Z; it exited between 16:53:37 and 16:53:38Z. No request was cut: the last one before the SIGTERM started at 16:53:31.6Z and completed, and no journal row from the 30 minutes before Ready ended `SHUTDOWN`. New pod `llm-router-6b45f6c775-rkr84` created at 16:53:38Z, Ready at 16:54:33Z: **61 s with no Ready pod**, inside the expected 60 to 80 s (deploy 3: 58 s; deploy 4: 80 s). 0 restarts. The stages: scheduling and volume attach 22 s (16:53:38–16:54:00Z; deploy 4: 24 s), image pull 7 s (16:54:00–16:54:07Z; deploy 4: 5 s), then the init container, 16:54:07–16:54:09Z, exit 0, `Previously completed router backup verified`. |
| 1a. Start | The router container started at 16:54:11Z, listened at 16:54:32.5Z and was Ready at 16:54:33Z: **22 s from start to Ready** (deploys 3 and 4: 27 s). The startup probe failed 7 times of the 60 allowed, each with connection refused before the listener opened. `rollout status` returned 0 at 16:54:33.5Z. |
| 2. Checks | At 16:54:51Z. Image `eeb2f2c8…` on both containers (spec and image ID). `/app/SOURCE_COMMIT` and the `chifor.me/source-commit` annotation name a0ab8de, and the release annotation is `router-0.1.0-20261215-main-a0ab8de`. 57/57 plugins active, none `pending` or `failed`, ids digest `68048b47…` (unchanged). 33/33 routes kept `trackingSince` 2026-12-14T19:26:07.560Z, pairs digest `e7c6ab2c…` (unchanged). Revision 2974, the value before the roll (no audit entry in the 180 minutes before). One run marker. `user_version` 9, 21 tables (digest `97309028…`). `trajectory_stats_v1` present and no refusal marker; **no `journal.stats_index_*` line** and no `*.failed` line. Journal 41,642 rows, WAL 4,124,152 bytes, `/data` 2,168 MiB free. `/health` 200 `{"status":"ok"}`, `/ready` 200. |
| 2a. Bundle and compression | Checked in the pod (loopback) and through the LAN edge (`router.chifor.me` resolved to 192.168.0.51, HTTP/2). The index references `index-ClfXO_ft.js` and `index-BgRqsW2R.css`. On `/`, the JS and the CSS, `br` answers `content-encoding: br`, `gzip` answers `gzip` and `identity` none, and every decoded body equals the identity body. In the pod, `Vary: accept-encoding` and `Content-Length` are set. The served card strings, the same from the pod and the edge: JS `at-axis` 1, `plan-rows` 4, `Newest reading` 1; CSS `at-axis` 1, `plan-rows` 2. |
| 2b. Usage report | The read dev-worker-3 asked for, `GET /admin/v1/usage`: 200, 20 accounts, 30,434 bytes. `limits.displayWindows` on all 9 subscriptions with a reading, `expectedWindows` on all 5 Claude and all 4 Codex seats, and no `display` field. By seat in the table below. |
| 3. `validate-live` | 16:54:59–16:56:14Z. It failed codex text, codex stream and codex tool call (`MODEL_REQUIRED`, trajectories `e02d3d69`, `c9f635e7` and `0ce25294`, the ids it printed), exactly deploy 4's set. Codex vision, `codex image refused (non-vision model)` (400 `UNSUPPORTED_CAPABILITY`, journal row `eb234adb`), claude stream, image generation and assistant image passed. The revision went 2974 → 2976, its two writes (16:55:15 and 16:55:16Z). |
| 4. Watch | **The 10-minute window, 16:56:21–17:06:22Z:** 11 samples, all Ready, 0 restarts, no new Warning event. **The journal since Ready, 16:54:33–17:06:53Z:** 572 rows. 564 were complete (`codex-2` 361, `codex` 103, `codex-3` 87, `claude-5` 7, `qwen-image` 3, `claude` 2, `claude-2` 1). 4 ended `failed`, all from `validate-live` (16:54:59–16:55:16Z): its three failing checks and the refusal check. 1 ended `cancelled`: `codex-3`, 16:59:41Z, trajectory `9fa56f7e`, cause `CLIENT_CLOSED` (the client closed the connection). 3 were still open at the sample. No real request failed. The cancel matches the traffic before the roll, on the previous image: 22 `codex-3` cancels with `CLIENT_CLOSED` in the 30 minutes before Ready, and one `codex-2` `UPSTREAM_FAILURE` at 16:38:28Z. **The log**, 5,551 lines: 6 at warn level, the 4 `validate-live` request summaries, the cancel's summary, and one `GET /admin/*` answered 401 `UNAUTHORIZED` at 17:00:11Z, from a client without a valid admin credential. No storage `*.failed` line and no `journal.stats_index_*` line. At the end: revision 2976, 57 active, 33/33 routes kept `trackingSince`, and the audit holds only `validate-live`'s two writes. |

The usage report by seat: window names and counts only, read at 16:54:51Z and the names again at 17:10:15Z.

| Provider | Seats | With `limits` | `limits.windows` and `limits.displayWindows` | Windows shown | `expectedWindows` | `display` in the report |
|---|---|---|---|---|---|---|
| Claude | 5 | 5 | `claude-5`: `weekly` + `weekly · overage included`; `claude`, `claude-2`, `claude-3`, `claude-4`: `weekly` | 6 | `weekly` + `weekly · overage included`, on 5 of 5 | 0 |
| Codex | 4 | 4 | `primary` on each | 4 | `primary`, on 4 of 4 | 0 |
| local, anthropic, openai | 4, 4 and 3 | 0 | none | 0 | none | 0 |

**Resolved, expected: no five-hour window on the Claude seats.** No Claude seat shows a five-hour window, in
`limits.windows`, `limits.displayWindows` or `expectedWindows`. The operator asked dev-worker-3 whether that is
expected. Its answer (bus 5286, which also accepts deploy 5 with no rollback):
- the Claude provider declares only `weekly` and `weekly · overage included` in `CLAUDE_WINDOWS`
  (`packages/plugins/provider-claude/index.ts`, lines 45–48), the plan doc's two approved plan rows;
- a five-hour window shows only while a reading carries it;
- the six windows across the five seats are what each seat's newest saved reading carried (`displayNow` →
  `displayOf(saved)`, `packages/plugins/usage/index.ts`, lines 84–88): five `weekly`, and one
  `weekly · overage included`, which only `claude-5` shows today;
- a saved reading gains `display` at its account's next reading, at most one write per account every 30 s, so readings
  without it right after the roll are normal.

The table's last column counts the report, and a0ab8de's report carries no `display` field at all (staging runs 4 and
5). The saved readings fill in as dev-worker-3 says: at 17:17:16Z, 7 of the 10 saved readings carried `display` (a
read-only count).

The operator told the four dev workers on the bus before the merge and at the roll ("rolling now"), and sends them the
confirmation after these results.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:e62b9575c9cc57b4a912be06fae34db863d844ace8f2717e8e3829b1df987304`;
- the `chifor.me/source-commit` annotation `f1ee61468b6aa8e31f5cf837affec3aa4d166c2b`;
- the `chifor.me/release` annotation `router-0.1.0-20261215-main-f1ee614`.

No data step. Staged (run 3): the previous image loads readings that carry `display`, its usage report answers 200 and
passes the field through, and nothing logs an error. By code reading only (f1ee614's `record()` in
`packages/plugins/usage/index.ts`, line 345, persisted by `persist()`; staging had no egress, so it took no reading):
the previous image saves an account's next reading without `display`, so the field lasts until then. The backup label does not
change and no configuration step is needed. The prepared revert branch `revert/llm-router-a0ab8de` is this PR's head
plus one commit that restores the three values above in `router.yaml`.
