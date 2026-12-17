# Router release of `main` e78edae: route lifecycle and balances (SQLite v9), Status cache, Claude plan limits (2026-12-14)

Status: **image published and staged; the pin is held (`no-automerge`) until the dev workers are told**. This is deploy 2
of llm-router#245; dev-worker-3 named the source in comment 179334. It falls under the owner's standing approval for
releases, pins and rolls.

## What ships

llm-router `main` at `e78edaeba262f54f693384e08e3b454bd96f858c`, the merge of #253. CI `verify` passed on that commit
(llm-router run 190707). The live router runs `1c7b5ae` (deploy 1, `relay-router-main-1c7b5ae-20261214.md`), image
`registry.chifor.me/llm-router/router@sha256:b55093e303df8102aa3c53e69045ad7dc2daf4950e0d7c98c94cd48553d35bc6`.
`git log --first-parent 1c7b5ae..e78edae` is six merges. dev-worker-3's list names three commits: 83adcd1, 5ffe8ae
and e78edae. 83adcd1 also brings the three merges before it, #242, #240 and #247:

| PR | Change | Live effect at the roll |
|---|---|---|
| #242 | Prepaid balance per billing organization: spend ledger, plans, a reader for providers that publish a balance (DeepSeek, Moonshot, OpenRouter); **SQLite v8 to v9** | Three new tables (below). Nothing is read or reported until `balancePlans` and an account's `billingOrg` are configured; there are none |
| #240 | Status shows who uses each route; console data is kept per signed-in identity | Route statistics gain the top ten callers per route. Admin sign-in answers carry an `identity`; no session is invalidated |
| #247 | Status shows each API key's credit balance and verified state | Status page only |
| #248 | Route lifecycle: idle routes are listed, reviewed for cleanup, and archived or restored by hand | Nothing until someone archives a route. New optional `RoutePolicy.archived` |
| #251 | The Status page shows its last known state at once on reload, marked as a past reading | Web only |
| #253 | The Messages gate forwards Anthropic's rate-limit headers; a reply without windows no longer erases known windows or postpones the limit probes | The usage `kv` value gains an optional `statusObservedAt`. The Claude plan-limit gauges stay filled under native Messages traffic |

**Build inputs.** `git diff --stat 1c7b5ae e78edae` touches no `Dockerfile`, `deploy/`, `package.json`, `pnpm-lock.yaml`
or `.npmrc` file. `scripts/copy-assets.mjs` gains one line that copies `packages/adapters/sqlite/balance.mjs` into
`dist/`. One environment variable is new, `ROUTER_CLIENT_REQUESTS_PER_MINUTE`. It makes the existing per-principal
limit of 1200 requests a minute configurable, with the same default, and the deployment does not set it.
`ROUTER_PLUGIN_CONFIG` is unchanged. Nothing in storage, the environment or the build changed after 83adcd1:
#251 and #253 change no storage file.

**Configuration.** Three optional fields: `accounts[].billingOrg` (API accounts only), `policies[].archived` and
`balancePlans`. None is set at roll time. The 1c7b5ae schema is not strict, so after a rollback it would drop them
silently. An archived route would serve again, and balance plans and account mappings would vanish at the next
configuration write. Before rolling back, restore any route archived since the roll and save the balance plans and
every account's `billingOrg` (see Rollback).

## Storage: SQLite v8 to v9 (#242)

- **Tables.** `balance_spend`, `balance_members` and `balance_settled`, all `CREATE TABLE IF NOT EXISTS ... WITHOUT
  ROWID`. They come after the v8 route-usage step; the worker stamps `user_version` 9 once, at the end. Existing tables
  are untouched.
- **Start-up step.** In one transaction, the balance ledger syncs plan members from the configuration, settles the
  billing evidence of `open` journal rows, and then marks them `abandoned`. The old worker marked them `abandoned`
  directly. With no plan and no billing organization, it posts nothing, so the three tables stay empty.
- **Journal writes.** A finished trajectory is no longer overwritten by a later snapshot. Only a late
  `provider.process` timing event may still be appended to it. Billing evidence on open rows only accumulates.
- **Older image (rollback).** The 1c7b5ae worker uses the tables it knows and never lowers `user_version`, so the
  database stays at 9. It treats a version above its own as unproven and restarts every route's observation clock
  once: never a false idle, but the 14 days start again. Rolling forward to this image again keeps the clocks.
- **Logs.** As with v8, a successful migration logs nothing. The evidence is the absence of any `*.failed` storage
  event (`route_usage.failed`, `pools.sync_failed`), `trackingSince` kept on every route, and a Ready pod.
- **Backup.** The init container's label moves to `pre-route-lifecycle-20261214`, so the roll takes a fresh consistent
  snapshot before the v9 migration. Recreate stops the old writer first.
  - Space, measured in the live pod at 21:04Z: the script needs `statfs(/data)` free space of twice the database plus
    64 MiB. The database is 388.2 MiB, so it needs 840.4 MiB; 2,499.9 MiB are free on the 5 GiB volume, which leaves
    1,659.5 MiB. The new snapshot will take about 340-390 MiB.
  - `/data/backups` kept its three snapshots at this roll: `pre-worker-budgets-20261109` (298.1 MiB),
    `pre-inference-sessions-20261124` (154.8 MiB) and deploy 1's `pre-route-usage-20261214` (337.2 MiB). The first two
    were deleted on 2026-12-16 with the owner's approval.

## Archive and image

- **Archive** `router-0.1.0-20261214-main-e78edae.tar.gz`: 29,809,044 bytes, sha256
  `efe95df740155948bdb929e678877261cbcb1f60c732e73d60ff13d9d5c8b487`. Built from `git archive e78edae`, after CI run
  190707 passed, in the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` (Node 26.10.0)
  with `pnpm@10.32.1`, the same steps as deploy 1.
  - One root directory, every member owned by 1000:1000, no unsafe member. The manifest names e78edae.
  - Compared with deploy 1's archive: `node_modules` has the same 17,596 entries. `dist/` has 876 files against 850.
    Among the new files are the balance modules (`balance.mjs` included) and the config-store archive and protection
    modules. The web bundle is new.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): asset 1900 (the archive), 1901 (its `.sha256`) and 1902 (the receipt
  `deployment-images-190798.json`). The archive read back with the same sha256.
- **Publication:** Relay `packaging/router-main-e78edae-20261214` at `3933941f7fbb8656097ab4708a4b8772312b0349`
  (off deploy 1's `977fd9ed`) changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run
  190798 succeeded. It waited 67 minutes for a `self-hosted-hv` slot (21:25:57 to 22:32:36Z; the night pool was full),
  then took 48 s.
- **Image** `registry.chifor.me/llm-router/router@sha256:58ff0598778b6e73b22d739dd6b4315d0f1ed3ffa95629bd4d53fdca62b4f427`
  (tag `parity-3933941f7fbb-190798`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name e78edae. User
    1000:1000, Node 26.10.0, worker `SCHEMA_VERSION` 9, web bundle `assets/index-DnoACck0.js`.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
  - `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

A short re-stage on a fresh copy that keeps the journal, as in deploy 1's second pass.

**Data.** `VACUUM INTO` of the live database, read-only, in the pod's `/tmp`, at 21:26:38Z (0.66 s): 346,652,672
bytes, revision 2964, `user_version` 8.
- It keeps all 42,444 journal rows (268,046,590 bytes of `data`): complete 41,975, failed 395, cancelled 72, open 2.
  No row carries a captured request or response, so no payload field existed to blank.
- Chat sessions, conversations and briefs (83 rows), `auth.sessions` (3) and 2 images were deleted, then the copy was
  vacuumed: 344,363,008 bytes, sha256 `abf57f5f…`. The pod copy was removed, and the secrets
  key was not copied.
- The live `plugins.yml` and `ROUTER_PLUGIN_CONFIG`, in a Docker volume (1000:1000, mode 0600). The containers ran
  read-only with no egress, as uid 1000, with the live environment and a staging-only token.
- Times are from the container's start (Docker `State.StartedAt`) to the first `/ready` 200, as seen by a poller that
  was already running on the staging network (every 50 ms).

**A copy of a running router is not a clean handoff.** Its `route_usage_state.observed_through` (21:26:25.979Z) is
older than the newest journal rows (4 rows, up to 21:26:35Z), and it carries the live run's marker. On that copy, the
first start of either image restarts every route's clock. A dry run of the archive showed it. At the roll, the old
pod closes cleanly first: its close writes `observed_through` and removes its marker. To stage that sequence, the
deploy 1 image opened the copy and stopped cleanly before this image started. Afterwards `observed_through` was the
close time and no marker was left.

**Migration** (this image on the v8 copy, after that clean close):
- **Ready 2.28 s after the container started.**
- 57 plugins active, revision 2964, the same 19 enabled and ready accounts, every endpoint answering 200 (an
  unauthenticated config read 401), `plugins.yml` unchanged. No revision written, no audit row, no error or `*.failed`
  line in the log.
- **All 33 routes kept `trackingSince`** (the value from before the start). 16 carry `lastUsedAt`, 1
  `lastFallbackAt`, none is idle.
- After the clean close: `user_version` 9, integrity `ok`, no foreign-key violation, no sidecar, `route_usage_runs`
  empty.
  - 19 tables: the three balance tables are new and empty.
  - 14 of the 16 existing tables are byte-identical, the journal and `route_usage` included. `route_usage_state`
    holds the new close time. In `kv`, the two `subscription` rows have a new `updated_at`, which both images write
    at start, and the `usage` rows are unchanged.
- The journal did not change at this start: the deploy 1 image's start had already marked the copy's 2 `open` rows
  (requests in flight when it was taken) `abandoned`. The first dry run, straight from the copy, showed this image
  doing the same through the balance ledger, with nothing to settle.

**Rollback** (the deploy 1 image `b55093e3…` on the v9 data): Ready in 2.50 s. 57 active, revision 2964, 19 ready, and
every endpoint answering, with no error line. **`user_version` stays 9.** The route clocks restarted once (the 1c7b5ae
worker treats a newer version as unproven), as the code says. The balance tables stay.

**Roll forward again:** Ready in 1.91 s, 57 active, revision 2964, 19 ready, `user_version` 9. The clocks were kept from
the rollback's restart, and the balance tables were unchanged. No sidecar after the close.

## Rollout

1. `validate-live` baseline on the live router (copied into the pod's `/tmp`, run with the pod's own token, then
   removed; it writes 2 revisions). Record the names of the failing checks. The known set is codex text, codex stream
   and codex tool call (bare `model: 'codex'`). **After `validate-live` has finished, including its 2 writes, record
   the configuration revision** (`GET /admin/v1/config`). Step 3 and the rollback triggers compare against it.
2. Tell the dev workers on the bus. Then the operator merges (the owner's standing approval), Flux reconciles, and
   `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router --timeout=300s`. The backup init
   container takes the `pre-route-lifecycle-20261214` snapshot first. Check that its log reports it and that
   `/data/backups/pre-route-lifecycle-20261214/COMPLETE` exists.
   **Expected gap: about 94 s with no Ready router pod**, deploy 1's measured roll (19:24:36 to 19:26:10Z). Its parts
   below add up to 93 s; the remaining second falls between them:
   - the old pod's drain, about 20 s (SIGTERM to exit; it stops answering `/ready` at once);
   - pod setup before the image pull, about 24 s (sandbox and the iSCSI volume on the same node);
   - the image pull, about 10 s (the new image is not on the node yet);
   - the backup, about 27 s for the 388 MiB file on iSCSI at the init container's limits;
   - the first start, about 12 s as in deploy 1 (startup probe every 3 s). Staged on the same data, this image was
     Ready 2.28 s after its container started and the deploy 1 image 2.50 s, so expect the same.

   A slow start is not a failure. It fails only if the init container fails, or the startup probe's 180 s
   (60 × 3 s) run out.
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (e78edae);
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - no `route_usage.failed`, `pools.sync_failed` or other `*.failed` storage event in the log (a successful
     migration logs nothing);
   - `GET /admin/v1/config`: all 33 routes carry `trackingSince`, **unchanged from before the roll** (deploy 1's
     19:26:07.560Z, unless the old pod was killed rather than closed), and the revision equals the step 1 value;
   - `ls /data` shows exactly one `router.sqlite-run-*`, the running pod's;
   - the three balance tables exist, empty (no balance plan is configured).
4. The Status page serves the new bundle (`assets/index-DnoACck0.js`).
5. dev-worker-3's checks (llm-router#245 comment 179334): the bundle strings from #240, #247, #248 and #251, and the
   Claude plan-limit gauges filled for `claude` to `claude-4`.
6. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
7. Watch the journal for 10 minutes.

**Rollback triggers.** Roll back (below) on any one of these:
- the pod is not Ready, fewer than 57 plugins are active, or any plugin is `failed` or `pending`;
- a `route_usage.failed`, `pools.sync_failed` or other `*.failed` storage line, or routes without `trackingSince`;
- a configuration revision after the start that is not the step 1 value: the router writes none at start (none at any
  staged start of this image). Judge `account.health_changed` and `account.models_refreshed` by their audit action;
- the `validate-live` failing set is not equal to the step 1 set, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats, the local qwen
  servers, and the OpenAI API keys.

**Not triggers:** requests cancelled at shutdown (deploy 1 had two, marked `shutdown`); route clocks that restart
because the old pod was killed instead of closing cleanly (the dead run's marker forces one restart).

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:b55093e303df8102aa3c53e69045ad7dc2daf4950e0d7c98c94cd48553d35bc6`;
- the `chifor.me/source-commit` annotation `1c7b5ae655f293b6d5c506ed903c647ac7436999`;
- the `chifor.me/release` annotation `router-0.1.0-20261214-main-1c7b5ae` (deployment revision 131);
- the backup label `pre-route-usage-20261214`, whose snapshot exists, so the init container only verifies it.

**First, the three configuration fields** the previous image drops. None is set at roll time; check
`GET /admin/v1/config` before reverting:
- `policies[].archived` (#248): restore every route archived since the roll, or the previous image serves it again;
- `balancePlans` and every account's `accounts[].billingOrg` (#242): save both from the configuration. The previous
  image drops them at its next configuration write, and with them the plans and the account-to-organization mapping.
  After rolling forward again, write the saved plans and mappings back in one configuration write.

No database restore is needed: the previous image starts and serves on the v9 data, keeps `user_version` 9, ignores
the three balance tables, and restarts the route clocks once.
