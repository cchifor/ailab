# Router release of `main` cc6d358 (2026-12-09)

Status: **rolled 2026-12-10 07:31Z and verified; no regression.** The owner chose on 2026-12-09 to release all of
llm-router `main`, and gave the go to roll on 2026-12-10 ("roll the pending releases"). The roll waited for the Codex seat
reset (07:27Z) so the Codex part of the release gate could run around it. The record is in "Rollout record" below.

## What ships

llm-router `main` at `cc6d358fbb7a36fc6f7b8bc2b89ff31f777b4d26`, the merge of #216 (reviewed head `0ead2ab3`). CI `verify`
passed on that commit (llm-router run 180403). The live router is `1a8090ca`: the earlier `4e4bb34` plus #215, released
from a port branch, so it is not an ancestor of `main`. `main` carries #215 as `79b6024` with the same change, apart from
`main`'s `monotonicNs` context (recorded in `relay-router-credential-recovery-20261207.md`). Against the live source the
release adds:

| PR | Change | Live effect |
|---|---|---|
| #206 | Native Claude attempts record admin-only `provider.process` journal events (dispatch and terminal) with the directly spawned child's id, PID, PPID and start ticks | Active for native Messages (`/v1/messages`) on Claude accounts. Non-admin trajectory views, SSE and tools filter the events out. A failed strict journal write now fails that attempt (503 `RECORDING_UNAVAILABLE`), and an invalid observation fails it with 502 `INVALID_PROCESS_OBSERVATION` |
| #207 | Signed attempt ceilings ("fences") for ordinary Relay-managed keys: Relay arms, inspects, advances and closes them through the existing `/register/relay-keys` endpoint (admin delegations only), and the key meter enforces them before provider entry | None until Relay arms a fence on a key. None of the 20 live keys is Relay-managed (the dev workers, reviewbots, Strive, specpulse and the Relay assistant keys are console, agent or chat keys), so none can carry a fence today |
| #208 | Warm-path timing phases `fetch-invoked` and `native-complete` | None: `provider-claude` `warmSessions` is off live |
| #209 | `GET /admin/v1/providers` gives administrators each provider's current generation, the journal's runtime id and an observation time, with `Cache-Control: no-store` | Admin read path only; non-admin responses unchanged |
| #210 | A test fixture creates its parent directory | Tests only |
| #211 | Warm Claude reuse compares history semantically (cache hints, empty citations, envelope key order) | None: `warmSessions` is off live |
| #212 | The same admin providers response adds a monotonic clock sample | Admin read path only |
| #216 | api-openai `codexNativeRequired` and a new **required** plugin `codex-cli-routes`: a configuration write that takes a listed Codex CLI route off the Codex protocol is refused with 422 `CODEX_NATIVE_REQUIRED` | Holds `codex` and `dw-1`..`dw-4` once this PR sets the list. Inert while the list is unset |

No storage migration: no storage or schema file changed (the live database is `user_version` 7 and stays so). The only
new durable data is KV state for attempt fences, written only when Relay arms one. No dependency change
(`pnpm-lock.yaml` is unchanged; `package.json` changes only its `test` script), and no web UI change.

## Risks, and what was checked

- **Plugin set.** `codex-cli-routes` is required. The image appends it to `plugins.yml` at its first start: no
  `plugins.yml` or `ROUTER_PLUGIN_CONFIG` entry is needed for the plugin itself. An older image skips the unknown entry
  and rewrites `plugins.yml` without it (checked in staging, below).
- **`ROUTER_PLUGIN_CONFIG` replaces the whole api-openai entry.** The key therefore goes into the existing `api-openai`
  object, next to `imageProxy`. The `imageProxy` values are unchanged. The previous image's api-openai schema strips
  the unknown key (it is not strict), so an image-only rollback also starts.
- **What the guard refuses.** Only a regression on a listed route that is Codex-native before the write: a repoint to a
  route that is not native, `native` turned off on it or on the route it points to (including the smart pool
  `pool-codex`), deleting it, or reaching a non-Codex account it did not reach before. Unrelated writes, trusted writes
  (health, sign-in expiry, model refresh) and API key edits are not judged. Not judged, by design: moving a key's routes
  or default route off a listed route (`PATCH /admin/v1/keys/:id`). `relay-researcher-luna` (adapted on purpose) and
  `codex-reviewer` (a chat client) are not listed.
- **The smart pools' first sync at start** is judged by the rule. A refused first sync changes nothing, logs and audits
  `pools.sync_failed` with the code, and is retried after the next configuration write. On a copy of the live database
  the first sync wrote nothing and refused nothing (below).
- **Existing keys.** Nothing changes on the request path for the dev-worker keys, the reviewbot keys, Strive or Relay's
  keys: fences need an explicit arm on a Relay-managed key (no live key is one), and #216 judges configuration writes
  only.
- **Claude native Messages** gain one awaited journal write before the upstream fetch (the dispatch observation) and a
  terminal one after; a journal write failure now fails that attempt instead of being lost. The chat-completions path
  (`claude/<model>`, sdk-resume) is unchanged apart from the same observations when the request is native Messages.
- **Relay.** No counterpart is needed. Admin delegations now see the four `attempt-fence-*` actions and
  `attemptFenceVersion: 1` in `capabilities`; Relay parses that response loosely. Relay uses fences only when it arms one.
- **Rollback caveat.** If Relay arms a fence after the roll and the router is then rolled back, the previous image does
  not enforce it, and an open meter row that carries the fence attribution makes that key's next admission fail closed
  until the row settles. No fence exists today.

## Archive and image

- Archive `router-0.1.0-20261209-main-cc6d358.tar.gz`, 29,446,831 bytes, SHA256
  `8107be112e747b4de22079d9d5cb74f5a8a1ff3e6844de02bfddb86ac99877b9` (Relay release `v0.2.0` assets 1692 and 1693;
  authenticated readback matched). Built in local Docker on the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` (Node 26.10.0,
  pnpm 10.32.1) with the packaging that rebuilt the live archives byte-identically. `scripts/smoke-production.mjs`
  passed on the extracted archive with no network. Against the live archive: `node_modules` has the same 17,597
  entries; `dist` adds exactly the 18 files (and one directory) of the new modules (`warm-history`,
  `process-observation` x2, `attempt-fence`, `attempt-fences`, `codex-cli-routes`); nothing is removed.
- Packaging commit `a758b39cea6ca8cf7f501de29b4ee3b40f41581c` on Relay `packaging/router-main-cc6d358-20261209`, off the
  previous packaging commit `c2562d55`; it changes only the router entry of `deploy/ci/releases.json`.
- [Publication 180486](https://git.chifor.me/cchifor/relay/actions/runs/180486) passed. Receipt
  `deployment-images-180486.json` (asset 1694, SHA256 `40a7571862cc33d117a06c0e0c3fff27059750249f3b286f281523d3bb03eaad`)
  binds the packaging commit, archive, source and runtime to
  `registry.chifor.me/llm-router/router@sha256:2083af0ed587ed3e6669f35c3fe08e161f8e3ccea8bd14cb5189f7080e958ca5`.
- Anonymous pull: the index, its `linux/amd64` manifest, the config and all 9 layer blobs, and the attestation
  manifest with its 2 blobs, each HTTP 200 with its digest verified. The image config label
  `org.opencontainers.image.revision` and `/app/SOURCE_COMMIT` are both `cc6d358fbb7a36fc6f7b8bc2b89ff31f777b4d26`.
- The backup init container runs `/app/deploy/backup-router.mjs` from this image. That script comes from Relay
  (`deploy/ci/backup-router.mjs`, unchanged since `c2562d55`), not from the router source, and is byte-identical in the
  previous and the new image (SHA256 `63be6a39b3ce7e58a0206aff443ee8bd3a042fb254989730974d127588bfbd58` in both). With the
  unchanged label `pre-inference-sessions-20261124` it finds that COMPLETE snapshot, verifies it and exits 0: no new
  backup is taken (the live pod's init logged "Previously completed router backup verified").

## Deployment change

`kubernetes/apps/apps/llm-router/router.yaml`: the router and backup-init image pins, the source and release
annotations, and `"codexNativeRequired":["codex","dw-1","dw-2","dw-3","dw-4"]` in the `api-openai` object of
`ROUTER_PLUGIN_CONFIG`. Nothing else: trust, routes, accounts, credentials, storage, resources, mounts, switches and the
backup label are unchanged. There is no migration, so there is no new backup label.

## Staging validation (2026-12-09, before the roll)

Local Docker, on a copy of the live database (`VACUUM INTO` from a read-only connection at config revision 2929; journal,
chat history, images and sign-in sessions removed) and the live `plugins.yml`, WITHOUT `router.secrets.key`: the copy's
credentials are unreadable, so it could not use or renew any login. Production environment and the new
`ROUTER_PLUGIN_CONFIG`; a staging-only admin token; an internal Docker network with no egress (10.251.77.0/24), except
for the qwen check.

- Start: Ready; 56 plugins active, none failed; `codex-cli-routes` active and required; api-openai settings report
  `source: deployment` with the list. The first pool sync wrote nothing (revision stayed 2929) and no
  `pools.sync_failed` was logged or audited, at the first start and after a restart. `plugins.yml` gained
  `codex-cli-routes` after `smart-pools`. Admin `GET /admin/v1/providers` carries `runtime` and `no-store`.
- Guard, on the copy (all as expected):
  - the 2026-12-09 incident in one write (create `codex-hybrid`, `native: []`, a Codex account plus an OpenAI API
    account; repoint `codex` and `dw-1`..`dw-4` to it): 422 `CODEX_NATIVE_REQUIRED`, naming `codex` and the four others;
  - creating `codex-hybrid` alone: 200. Repointing `dw-1` to it: 422;
  - repointing `dw-1` to `fallback-codex` (native) and back: 200, 200;
  - deleting `dw-2`: 422. `pool-codex` with `native: []`: 422, naming all five;
  - an unrelated write: 200. Repointing `codex-reviewer` (not listed) to `pool-codex-api`: 200;
  - `PATCH /admin/v1/plugins/api-openai/config` emptying the list: 409 `PLUGIN_CONFIG_MANAGED`.
- Rollback on the same data: the previous image (`a7353435`) started Ready with the NEW `ROUTER_PLUGIN_CONFIG` (an
  image-only rollback) and with the old one (a full revert): 55 plugins, none failed, `codex-cli-routes` dropped from
  `plugins.yml`, routes unchanged. Rolling forward again re-added it.
- qwen: the same greedy request through the new image and directly to the backend that served it, for each of the three
  backends (`.28:18020`, `.26:8080`, `.27:8080`): identical prompt tokens (73) and identical output on all three.
- Not run in staging: validate-live and anything that calls Codex or Claude. A staging router must never use the
  production logins.

The release gate's Claude and qwen lanes were run against the live router before the roll, as the same-day parent
reading; the results are in the PR.

## Rollout

After 2026-12-10 07:27Z, and after the owner's approval:

1. Baseline on the live router: copy llm-router `scripts/validate-live.mjs` into the pod and run it with `--baseline`
   (the image does not ship it). The recorded baseline is 6/9.
2. Owner merge, reconcile Flux, `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`. Recreate:
   about 20 s without a router pod, held by the edge.
3. Check: the new image and annotations on the pod, `codex-cli-routes` active in `GET /admin/v1/plugins`, no
   `pools.sync_failed` in the log, config revision unchanged by the start.
4. validate-live, compared with step 1.
5. The release gate, the whole of it (Codex lanes included): `RAB_CODEX_ACCOUNT=codex-2 node scripts/router-ab/gate.mjs`.
   Compare Claude and qwen with the pre-roll reading.

## Rollback

Revert the deployment commit. That restores the router and backup-init images
`registry.chifor.me/llm-router/router@sha256:a73534357fe296a5ead700dbe09211d54fe6475076eb35e822f49b15b285a89a`, the
`chifor.me/source-commit` `1a8090caf0877b5d5fa589d9ebfc1583f6a52343` and `chifor.me/release`
`router-0.1.0-20261207-credential-recovery-r2` annotations, and removes `codexNativeRequired`. Nothing was migrated, so
no restore is needed; the previous image drops `codex-cli-routes` from `plugins.yml` itself.

## Rollout record (2026-12-10)

1. Baseline, 07:28Z, live image `a7353435`: `validate-live --baseline` 1/4. The three Codex checks failed with the known
   `MODEL_REQUIRED` (they send a bare `model: 'codex'`; see `llm-router.md`), and Claude passed.
2. Owner merge of #2255 at 07:29:35Z as `cadbc810`. Flux reconciled; the new pod `llm-router-7f899ff98b-654tw` was Ready
   at 07:31:08Z, image `2083af0e`, source `cc6d358`, 0 restarts. The backup init container verified the existing
   snapshot and took no new backup.
3. Checks: 56 plugins, none failed; `codex-cli-routes` active and required; api-openai `codexNativeRequired` =
   `codex`, `dw-1`..`dw-4` (source `deployment`); no `pools.sync_failed`; config revision 2932, unchanged by the start.
4. `validate-live` (full): 6/9, the known baseline. The three `MODEL_REQUIRED` checks failed as before. Codex vision was
   served by `codex` on `gpt-6-luna`, the non-vision model was refused, and Claude, image generation and the assistant
   image checks passed. The first reviewbot Codex requests after the roll were served by the subscription seat `codex`.
5. Release gate, 07:40-08:45Z, from dev-worker-1, paired on `codex-2` and `claude`: **every lane PASS**, no Layer (a)
   difference, no router error, no 429.

| Lane | Post-roll reading (router vs direct) |
|---|---|
| codex-control code-edit | 6 pairs 6/6 vs 6/6; uncached 0.48x; wall per 1k 1.08x |
| codex code-edit | 6 pairs 6/6 vs 6/6; uncached 0.69x; wall per 1k 0.93x |
| codex secret-continuity | 6 pairs 0/6 vs 1/6, inside the margin; not discriminating in either arm (follow-up 1) |
| Claude math / tool-choice / recall | 3/3 each; wall 0.76x / 1.00x / 0.89x |
| Claude stock-agentic | 6 pairs 6/6 vs 6/6; wall 1.07x |
| qwen cloud2 / cloud1 / cloud3 code-edit | 3/3, 3/3, 6/6; uncached 0.91x / 0.57x / 0.79x. cloud3 has its first valid reading of this release |

The Codex router runs first landed on `codex-3` and `codex` before `codex-2`; the gate discards those by design, but they
used 24 short sessions on each of those seats.

Follow-ups (gate tooling, llm-router repo; not part of this release):

1. `secret-continuity` no longer tests continuity: the direct arm, with no router, also failed 5 of 6 with
   `NUM=UNKNOWN`. On 2026-11-07 both arms passed 6/6. Check whether turn 2 still carries the encrypted reasoning item on
   `gpt-6-astra` / Codex CLI 0.167.0.
2. The gate reports that the `stock-agentic` known deviation in `scripts/router-ab/tasks/registry.mjs` no longer shows
   (1.07x against its 1.5x bound): retire it.

