# Router release of `main` e55a8c4: faster Status reads, compressed web assets, prepared journal writes (2026-12-15)

Status: **image published and staged; the pin is held (`no-automerge`) until the dev workers are told**. This is deploy
3 of the router series, after deploy 2 (`relay-router-main-e78edae-20261214.md`). It falls under the owner's standing
approval for releases, pins and rolls.

## What ships

llm-router `main` at `e55a8c498e53091e48ee084608bfafe4fcef2e9b`, the merge of #254. CI passed on that commit (llm-router
run 191050, a push on `main`, 02:23:33 to 02:31:26Z). The live router runs `e78edae` (deploy 2), image
`registry.chifor.me/llm-router/router@sha256:58ff0598778b6e73b22d739dd6b4315d0f1ed3ffa95629bd4d53fdca62b4f427`.
`git log --first-parent e78edae..e55a8c4` is four merges. dev-worker-3's list named #255, #256 and #254. The code read
also found #252. The operator accepted it on the condition that it stays dormant, and dev-worker-3 then confirmed the
scope with #252 dormant (bus 5158). Both review bots approved #252 at `77de394f`.

| PR | Change | Live effect at the roll |
|---|---|---|
| #255 | Status statistics are read in one pass, and identical concurrent reads share one result | The `stats` and `usage` reads behind Status get faster. A parity test compares the new reads with the previous implementation (`tests/stats-parity.test.ts`) |
| #252 | Workspace subscription setup: a `workspace-subscriptions` plugin with its own route, `POST /register/workspace-subscriptions`, that scopes sign-in and route grants to workspace administrators | **Dormant** (below) |
| #256 | The SQLite worker prepares its journal write statements once per connection | Same writes, less work per request |
| #254 | Status sections are shown as their readings arrive. The build writes `.br` and `.gz` copies of the JS, CSS and HTML files, and the static server answers with them | `/` and `/assets/*` answer with `Content-Encoding: br` or `gzip` when the client accepts it, with `Vary: accept-encoding` |

**#252 stays dormant.** The plugin is in the runtime catalog only when `WORKSPACE_SUBSCRIPTIONS_VERIFY_KEY` is set
(`enabledCatalog()` in `packages/runtime/catalog.ts`). Everything else the plugin does runs inside its `apply`, which
also returns at once without the key: reading the key file, reading `WORKSPACE_SUBSCRIPTIONS_CLAUDE_MODELS`, a 10 s
sweep timer and the route. Its module's top level only defines things (imports, constants, zod schemas, functions and
`definePlugin`), and its single `process.env` read sits inside a function. Neither variable reaches the pod by any
route:
- The router container has 29 explicit `env` entries, none of them `WORKSPACE_SUBSCRIPTIONS_*`. Neither container has an
  `envFrom` source. That holds both live and in this change's rendered kustomization (`kubectl kustomize`), where the
  string `WORKSPACE_SUBSCRIPTIONS` does not occur at all.
- The four `valueFrom` entries map single keys to fixed names: `llm-router-auth` (key `admin-token`) and
  `llm-router-oidc` (keys `auth-database-url`, `break-glass-token` and `oidc-client-secret`).
- The live pod's environment had 0 `WORKSPACE_SUBSCRIPTIONS_*` names among its 67 (`env | cut -d= -f1`).
- The image's own environment is `PATH`, `NODE_VERSION` and `NODE_ENV`, the same names as the live image.

#252 also gives `subscription-login`'s `logins.ts` an optional tracking hook that only this plugin passes. Without it,
a sign-in takes the old path.

**Build inputs.** `git diff --stat e78edae e55a8c4` touches no `Dockerfile`, `deploy/`, `package.json`, `pnpm-lock.yaml`
or `.npmrc` file. `scripts/copy-assets.mjs` gains two lines, which copy `packages/adapters/sqlite/stats.mjs` (#255) and
`trajectory-writes.mjs` (#256) into `dist/`. `vite.config.ts` adds the precompression step (#254). The only new
environment variables are #252's two, which are not set. `ROUTER_PLUGIN_CONFIG` is unchanged. No configuration field is
new.

## Storage: none

No schema statement and no `SCHEMA_VERSION` changes in the range. The worker's default target stays `user_version` 9.
Staged, the table list before and after every start is the same 20 tables. No new `kv` bucket is written while #252 is
dormant.

**Backup.** The init container's label stays `pre-route-lifecycle-20261214`. That snapshot exists and is complete (taken
at deploy 2's roll: `router.sqlite` 345,468,928 bytes, 330 MiB with its files), so `backup-router.mjs` only re-hashes
it, runs an integrity check and exits 0. It takes no new snapshot and needs no new space. `/data` has 2,171 MiB free of
4,956. The four snapshots stayed at this roll; the two oldest were deleted on 2026-12-16 with the owner's approval.

## Archive and image

- **Archive** `router-0.1.0-20261215-main-e55a8c4.tar.gz`: 30,411,895 bytes, sha256
  `76a79e8bd973473a17ca93cba6440c875963b70c678c2824bca2686acab6e50d`. It was built from `git archive e55a8c4`, after CI run
  191050 passed, in the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` with `pnpm@10.32.1`,
  the same steps as deploy 2.
  - It has one root directory, and all 18,603 members are owned by 1000:1000. The 2,644 hard links all point inside the
    root. No member is unsafe. `SOURCE_COMMIT` and the manifest name e55a8c4.
  - Compared with deploy 2's archive: `node_modules` holds the same entries, none added or removed. `dist/` has 892
    files against 876. The new ones are `stats.mjs`, `trajectory-writes.mjs`, the `stats-reads` module, the
    `workspace-subscriptions` plugin and the new web bundle with its `.br` and `.gz` copies.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1903 (the archive), 1904 (its `.sha256`) and 1905 (the receipt
  `deployment-images-191105.json`). The archive read back with the same sha256.
- **Publication:** Relay `packaging/router-main-e55a8c4-20261215` at `bf33e02aae56569b79fed35f8e1e9714017694f5`, off
  deploy 2's `3933941f`, changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 191105
  succeeded. It waited 19 minutes for a `self-hosted-hv` slot (02:58:18 to 03:17:35Z), then took under 2 minutes. The
  receipt lists the router only.
  - The first push of that branch, `4ccb9cf6`, was based on Relay `main` by mistake. Main's `releases.json` also carries a
    `relay` entry, so its run would have published a `relay/control-plane` image as well. That run, 191100, was
    cancelled while still queued: it never started and published nothing. The branch was then replaced, guarded on
    `4ccb9cf6`.
- **Image** `registry.chifor.me/llm-router/router@sha256:ffeaf88392e36a5c188b6d01b62591fa6ee03332c734d26d2be368dccaf7e840`
  (tag `parity-bf33e02aae56-191105`).
  - Anonymous pull: index, `linux/amd64` manifest, attestation and every blob, 15 of 15 objects, digests and sizes
    verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label all name e55a8c4. User
    1000:1000, Node 26.10.0, worker `SCHEMA_VERSION` 9, web bundle `assets/index-CggH85tA.js`.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
  - `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

A fresh copy, as the operator asked for this roll: the journal, chat and `auth.sessions` were deleted in the pod, and
the copy has no secrets key.

**Data.** `VACUUM INTO` of the live database, read-only, in the pod's `/tmp`, at 02:48:36Z (0.70 s): revision 2968,
`user_version` 9, 20 tables.
- In that copy, still in the pod, these were deleted: all 42,233 journal rows; chat sessions, conversations and briefs
  (79, 2 and 2 rows); `auth.sessions` (3); and 2 images. The copy was then vacuumed to 7,102,464 bytes, sha256
  `05010430…`, the same digest after the copy out. The pod copy was removed, and the secrets key was not copied. The
  router made a new staging-only key at its first start, so no stored credential could be decrypted.
- The live `plugins.yml` and `ROUTER_PLUGIN_CONFIG` sat in a Docker volume (1000:1000, mode 0600). The containers ran
  read-only, with no egress, as uid 1000, with a staging-only token. Like production, the environment set neither
  `WORKSPACE_SUBSCRIPTIONS_*` variable.
- **The clean close was emulated as in deploy 2.** The copied run marker was removed. The live image then opened the
  copy and stopped cleanly (drained in 157 ms) before this image started.

**This image on that data:** **Ready 1.20 s after the container started.** Times are from Docker's `State.StartedAt` to
the first `/ready` 200, seen by a poller that was already running on the staging network (every 50 ms).
- 57 plugins active, none pending or failed, and the same plugin list as the live image (digest of the ids
  `68048b47…`). Revision 2968, the same 19 enabled and ready accounts, every endpoint answering 200, and an
  unauthenticated config read answering 401. `plugins.yml` is unchanged, and no revision or audit row was written.
- The log has no error and no `*.failed` line. Its two warnings come from the staging setup: the worker-budget files
  production mounts are absent, and the check's deliberate unauthenticated read was refused.
- **All 33 routes kept `trackingSince`** (2026-12-14T19:26:07.560Z, deploy 1's).
- **No new tables:** before the first start, after this image and after the rollback, the table list is the same 20
  tables (digest `1f7ddaa3…`), `user_version` stays 9, and `route_usage_runs` is empty after each clean close.

**#252 dormant (checks a to d).**
- `GET /admin/v1/plugins` does not list `workspace-subscriptions`.
- The router process's environment (`/proc/1/environ`, names only) has no `WORKSPACE_SUBSCRIPTIONS_*` name.
- `POST /register/workspace-subscriptions`, anonymous or with the admin bearer, and a `GET` there, all answer
  `404 NOT_FOUND` (81 bytes). That is the answer an unknown path such as `/register/no-such-route-d4` gets, and the live
  image gives it too. No handler answers.

**Sign-in starts (check e).** There is no HTTP route for them. A codex or claude sign-in starts from the chat agent's
`start_subscription_login` tool, and the built-in guide (no model runs) reaches it deterministically: `add`, then the
provider's button. Both images go the same way for both providers. The guide's text is shown, then
`start_subscription_login` runs, and it stops at the first step that needs the network: installing the provider CLI
(`codex` 0.156.1, `claude` 2.1.283) with npm, which fails with `npm exit 1` after about 70 s with no egress. No login is
left pending. The device code (codex) and the sign-in link (claude) come after that step, and they need the real
providers.

**Compressed assets** (raw HTTP on the staging network):

| Path | `Accept-Encoding: br` | `gzip` | none |
|---|---|---|---|
| `/` (827 B) | `br`, 279 B | `gzip`, 431 B | identity |
| `/assets/index-CggH85tA.js` (784,290 B) | `br`, 208,447 B | `gzip`, 244,029 B | identity |
| `/assets/index-rDhgxSbm.css` (87,814 B) | `br`, 14,867 B | `gzip`, 16,937 B | identity |
| `/assets/markdown.worker-CWQ9DLUb.js` (156,572 B) | `br`, 42,854 B | `gzip`, 49,805 B | identity |

Each answer carries `Vary: accept-encoding`. Each decoded body is byte-identical to the identity body. With
`gzip, deflate, br` the server picks `br`. `/appearance-bootstrap.js` has no precompressed copy, so it is served as
identity with the same `Vary`. The live image serves every one of these as identity, with no `Vary`.

**Status reads** in staging take a few milliseconds, because the copy has no journal. They say nothing about the live
timings, which are measured on the pod before and after the roll (below).

**Rollback** (the live image `58ff0598…` on the data this image had opened): Ready in 1.63 s, 57 active, revision 2968,
19 ready, every endpoint answering, no error line, and the clocks kept (the same digest of every route's
`trackingSince`). The table list is unchanged and `user_version` stays 9. Both images run the same schema version, so
no clock restarts. A rehearsal with the archive on a second copy gave the same result.

**Roll forward again:** Ready in 1.20 s, 57 active, revision 2968, 19 ready, the clocks kept, `workspace-subscriptions`
not listed and its path answering 404. After the last clean close (95 ms drain): `user_version` 9, the same 20 tables,
integrity `ok`, no foreign-key violation, and `route_usage_runs` empty.

**Cleanup.** The staging containers, volumes and network, the staging token, the copied plugin configuration and the
downloaded receipt and readback are removed. The pod's `/tmp` copy was removed right after the copy out.

## Rollout

1. `validate-live` baseline on the live router (copied into the pod's `/tmp`, run with the pod's own token, then
   removed; it writes 2 revisions). Record the names of the failing checks; deploy 2 ended with codex text, codex
   stream, codex tool call, image generation and assistant image. **After `validate-live` has finished, record the
   configuration revision.** Time the Status reads on the live pod, as before this roll:
   `GET /admin/v1/stats?window=24h`, `/admin/v1/stats?hours=24` and `/admin/v1/usage`, cold and then repeated. At
   02:34:33Z, time to first byte was 2.788 s, 2.222 s and 4.332 s cold, and 2.199 s, 2.205 s and 0.011 s repeated.
2. Tell the dev workers on the bus. Then the operator merges (the owner's standing approval), Flux reconciles, and
   `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router --timeout=300s`.
   **Expected gap: at most about 65 s with no Ready router pod**, deploy 2's measured roll (old pod killed 00:48:07Z,
   new pod Ready 00:49:12Z). That roll took a fresh snapshot (27 s). This one only verifies the existing snapshot, which
   re-reads its 330 MiB, so expect less. A slow start is not a failure: it fails only if the init container fails or
   the startup probe's 180 s run out. The init log must read `Previously completed router backup verified`: with the
   label unchanged and its COMPLETE snapshot present, the init only verifies it. (This step first quoted
   `Router SQLite backup and associated files verified: pre-route-lifecycle-20261214`, which the init prints only when it
   takes a new snapshot, as on deploy 2. Corrected after the roll.)
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (e55a8c4);
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`, `workspace-subscriptions` not listed;
   - the pod's environment has 0 `WORKSPACE_SUBSCRIPTIONS_*` names, and `POST /register/workspace-subscriptions`
     answers `404 NOT_FOUND`;
   - no `*.failed` storage event in the log;
   - `GET /admin/v1/config`: all 33 routes carry `trackingSince`, unchanged (2026-12-14T19:26:07.560Z unless the old pod
     was killed rather than closed), and the revision equals the step 1 value;
   - `ls /data` shows exactly one `router.sqlite-run-*`; the database has `user_version` 9 and the same 20 tables.
4. The Status page serves the new bundle (`assets/index-CggH85tA.js`). Through the LAN edge
   (`curl --resolve <router host>:443:192.168.0.51`), `/assets/*` answers with `br` for `br` and `gzip` for `gzip`, and
   the decoded bodies equal the identity body. Then check that nothing between the client and the router serves a cached
   compressed body to a client that did not ask for one. Right after the `br` and `gzip` requests, through the same
   edge, send `/` (`index.html`, which is not content-hashed) and one asset twice:
   - with NO `Accept-Encoding` header;
   - with `Accept-Encoding: identity`.

   Each must come back with no `Content-Encoding` and the identity body's bytes. With `identity`, it must also carry a
   `Content-Length` equal to the identity body's length. With no `Accept-Encoding`, an absent `Content-Length` is
   expected and valid (see "Results", below): over HTTP/2 the body simply ends with the stream, and over HTTP/1.1 it is
   sent `Transfer-Encoding: chunked`. Repeat the `br` request after them, and it must still be `br`.
5. Time the Status reads again as in step 1. dev-worker-3's target is under 1 s.
6. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
7. Watch the journal for 10 minutes.

**Rollback triggers.** Roll back (below) on any one of these:
- the pod is not Ready, fewer than 57 plugins are active, any plugin is `failed` or `pending`, or
  `workspace-subscriptions` is listed;
- `/register/workspace-subscriptions` answers anything but the unknown-route 404;
- a `*.failed` storage line, or routes without `trackingSince`;
- a configuration revision after the start that is not the step 1 value (the router writes none at start);
- a compressed asset whose decoded body differs from the identity body, or a Status page that does not load;
- through the edge, a request with no `Accept-Encoding`, or with `identity`, that gets a `Content-Encoding`, a
  different length or different bytes than the identity body (a cache that ignores `Vary`);
- the `validate-live` failing set is not equal to the step 1 set, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats, the local qwen
  servers, and the OpenAI API keys.

## Results (2026-12-15)

Merged at 04:55:27Z as `83f1839d` (head `36d45ed7`). No rollback trigger fired.

| Step | Result |
|---|---|
| 2. Roll | Old pod deleted 04:56:43Z, new pod `llm-router-7f5464c4f4-d9wt7` Ready 04:57:41Z: about **58 s** with no Ready pod. 0 restarts. The init logged `Previously completed router backup verified`, ran 04:57:12–04:57:13Z and exited 0. The COMPLETE marker is unchanged (createdAt 2026-12-15T00:49:01.390Z, sha256 `89c98895…`). |
| 3. Checks | Image `ffeaf883…` on both containers; `/app/SOURCE_COMMIT` e55a8c49. 57/57 plugins active, `workspace-subscriptions` not listed. 0 `WORKSPACE_SUBSCRIPTIONS_*` names in the pod, and `/register/workspace-subscriptions` answers `404 NOT_FOUND`. 33/33 routes kept `trackingSince` 2026-12-14T19:26:07.560Z. Revision 2968 (the step 1 value), one run marker, `user_version` 9, 20 tables. No warning, error or `*.failed` line. |
| 4. Edge | `br` and `gzip` decode to the identity body, before and after the uncompressed requests; `identity` carries the identity `Content-Length`. With no `Accept-Encoding` the reply is the identity bytes without a `Content-Length`: see below. |
| 5. Status reads | Time to first byte, cold then repeat, 02:34Z → 05:04Z: `stats?window=24h` 2.788 → **1.017** s, 2.199 → **0.932** s; `stats?hours=24` 2.222 → **0.836** s, 2.205 → **0.878** s; `usage` 4.332 → **0.731** s, 0.011 → 0.013 s. 5 of 6 under dev-worker-3's 1 s target. |
| 6. `validate-live` | 05:04:46–05:05:12Z. The same 5 failing checks as the baseline (codex text, codex stream, codex tool call, image generation, assistant image). The revision went 2968 → 2970 (its two writes). |
| 7. Watch | **The 10-minute window, 05:05:42–05:15:43Z:** Ready, 0 restarts. One qwen-27b `CAPACITY_UNAVAILABLE` deferral (05:14:15Z), and no other routed request. **The journal since Ready, 04:57:41–05:16:00Z, by minute:** the 6 `validate-live` checks (05:04:46–05:05:12Z) and two qwen-27b deferrals (05:04:15Z and 05:14:15Z); local qwen had not served since 02:17Z, before the roll. The last real request before the roll finished at 04:55:05Z. **First real traffic after the roll:** from 05:16Z, once the dev workers were asked to resume; by 05:19:02Z, 102 complete (Claude `fable`, and Codex on `codex`, `codex-2` and `codex-3`), 3 open, 0 failed. |

dev-worker-3 checked independently:
- postroll 12/12;
- the #254 bundle strings;
- Brotli on the public URL (the JS 784 KB → 208 KB as `br`, 244 KB as `gzip`; the CSS 88 KB → 15 KB);
- the register 404;
- the Claude and Codex limit gauges intact.

**No `Content-Length` for clients that send no `Accept-Encoding`.** Found at step 4. It is not a rollback trigger,
because no wrong encoding or wrong bytes reach the client. Over HTTP/2 a missing `Content-Length` is simply a body
that ends with its stream. Only the HTTP/1.1 hop below shows `Transfer-Encoding: chunked`.

Through the LAN edge (`curl --resolve router.chifor.me:443:192.168.0.51`, HTTP/2), a request with no
`Accept-Encoding` for `/`, the JS bundle, the CSS or the markdown worker gets:
- no `Content-Encoding`;
- exactly the identity bytes: sha256 equal to the router's own identity body, 827, 784,290, 87,814 and 156,572 B;
- no `Content-Length`.

Hop by hop, through port-forwards (HTTP/1.1) with `Host: router.chifor.me`:
- **the router pod:** answers no `Accept-Encoding` with `Content-Length` (827 for `/`, 784,290 for the bundle);
- **the `llm-router-edge` Service:** answers the same request `Transfer-Encoding: chunked`, with the same byte count;
- **with `identity`:** both hops send `Content-Length`;
- **with `gzip`:** both pass the router's gzip through, with `Content-Length`.

The cause is Caddy's `reverse_proxy` transport. When the client sends no `Accept-Encoding`, it asks upstream for gzip and
decodes the reply itself, so it cannot know the length. It appears with this release because #254 is the first image
that answers gzip; the previous image served identity to everyone. The outer edge-proxy hop is the same kind of Caddy
proxy and was not tested on its own. Browsers always send `Accept-Encoding`. An optional follow-up, as a reviewed
edge change: `transport http { compression off }` on the router upstream in both Caddy proxies.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:58ff0598778b6e73b22d739dd6b4315d0f1ed3ffa95629bd4d53fdca62b4f427`;
- the `chifor.me/source-commit` annotation `e78edaeba262f54f693384e08e3b454bd96f858c`;
- the `chifor.me/release` annotation `router-0.1.0-20261214-main-e78edae`.

The backup label does not change, and its snapshot exists, so the init container only verifies it. No database restore
and no configuration step are needed: the schema is the same, and this image adds no configuration field. Staged, the
previous image served on this image's data with the route clocks kept.
