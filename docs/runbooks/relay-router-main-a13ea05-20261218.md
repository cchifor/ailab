# Router release of `main` a13ea05 (2026-12-18)

**Deploy 13** follows [deploy 12](relay-router-main-6b77f83-20261218.md) (`6b77f83`, ailab #2457).
**The pin leaves routing unchanged.** Each smart pool opts in separately by saving `defaultModel`.
[Before rolling back](#rollback), clear any defaults saved after this roll and check that the managed routes have synced.

## What ships

llm-router `main` at `a13ea052c43361e4833b9ded2a4f919c79b0b135` adds five merges to `6b77f83`.

| PR | Change |
|---|---|
| #309 (`bd4615d`) | Records the quiet-machine Status read checks. Documentation only. |
| #310 (`4086c4c`) | Documents the local image check of the rollup reader. |
| #311 (`7d27fc3`) | Records the Claude feature rollout and Fable 5.2 canary. Documentation only. |
| #312 (`d332037`) | Documents Fable 5.2 on all seats and the session storage switch. |
| #313 (`a13ea05`) | Adds optional smart pool defaults and Codex family aliases. No shipped pool sets a default. |

With a default, a call by pool name or unpinned pointer uses that model. A caller selecting the pool with
`X-Router-Route` or a key's default route can omit `model`, send an empty string or name the pool.
An explicit choice still wins. On an opted-in Codex pool, each account resolves a family such as `astra`
to its newest enabled release allowed by the route lists. A missing family never silently becomes the default.
Claude seats keep their CLI aliases. Exact pointer pins still take precedence on calls by name.

For example, a later settings change could give `pool-codex` a `luna` default and `pool-claude` an `opus`
default while retaining `*` targets. Explicit `astra` and `fable` requests would still select their own families.
See llm-router `docs/guides/routing.md`, `docs/design/smart-pools.md` and `tests/smart-pools-http.test.ts`.

## Storage

**Keep deploy 9's `pre-status-hours-20261217`.** Init verifies the existing snapshot on both the roll and
the rollback. The backup helper copies the whole database, including encrypted session rows. Keep this label
until the helper can omit them (llm-router ADR 0008).

SQLite stays at `user_version` 9. There is no migration or change to the SQLite worker modules.
`ROUTER_STATS_READ_MODE` stays unset, so weekly Status reads use the journal. Keep the existing hourly
tables, session data and usage readings. No new setting, plugin or environment variable is required.

## Archive and image

- **Archive** `router-0.1.0-20261218-main-a13ea05.tar.gz`, SHA-256
  `6b18455c22ce8112f7e6b2832f5f435db9782c0bc9268f17884fc323aba4cb65`, `sourceDateEpoch` 1797627880.
- **Expected image** `registry.chifor.me/llm-router/router@sha256:df3839e8cc7d6e0232e228725351b73000002c9fffade8f47aa31a247b17976a`
  for both the backup init and the router. OCI config
  `sha256:f2f9ac06e6b4a8d2671c7a142f9b3600b338e03c4fb6d956b35ac06f9ab67151`.
- **Relay packaging** `packaging/router-main-a13ea05-20261218` at
  `f0f3ddea0de003081941b93d561d8ead3286f1d3`, BuildKit v0.33.0, Node 26.10.0.
- **CI publication: verified 2026-12-18 21:17Z.** Relay run 197185 (deploy-images, dispatched 21:13:26Z on
  `f0f3ddea0de0`, completed success) published `registry.chifor.me/llm-router/router@sha256:df3839e8…976a`.
  Release 75 assets: archive 2028 (32,545,971 bytes, SHA-256 `6b18455c…cb65`, hashed here), `.sha256` 2029 and receipt
  `deployment-images-197185.json` 2030, whose `router.pinned` and `manifestDigest` equal the pin. The registry
  manifest hashed here independently is the same `df3839e8…976a`. Evidence:
  `/workspace/archive/llmr-deploy13-20261218/publish-check/` on dev-worker-3. The durable record is on Relay
  release 75: the archive (asset 2028), its `.sha256` (2029) and the receipt `deployment-images-197185.json`
  (2030), which pins the same digest.

**Two independent linux/amd64 builds on dev-worker-3** used fresh exports, dependency stores and BuildKit
daemons on 2026-12-18. Archives, manifests, configs, all nine compressed layers and their diff IDs matched.

| Build | Archive start | Image start | Cleanup | OCI manifest SHA-256 |
|---|---|---|---|---|
| A | 21:06:46Z | 21:07:20Z | 21:08:09Z | `df3839e8cc7d6e0232e228725351b73000002c9fffade8f47aa31a247b17976a` |
| B | 21:09:51Z | 21:10:24Z | 21:11:11Z | `df3839e8cc7d6e0232e228725351b73000002c9fffade8f47aa31a247b17976a` |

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
sha256:2983df06ad5983c2ebb836db76dd4f9a645ec7155d73cf5247e9f38f2588a5b8
sha256:6b74716a6549347af35790eae6521fa7b8fc52d1082632c587f2fe8dd2dbb0d0
```

</details>

Local evidence on dev-worker-3 under `/workspace/archive/llmr-deploy13-20261218/` includes `README.md`,
`check.log`, `a-digests.json`, `b-digests.json` and the startup logs.

## Staging

Both local images passed the production smoke and live WAL backup tests, including repeat verification
and corruption rejection. All nine recipe tests passed. The offline startup check used deploy 11's epoch-0
fixture with five synthetic subscription seats, the extracted archive and the pinned Node runtime with
`--network none`. Its saved composition had the same three plugins disabled as in deploy 12's fixture.

```json
{"level":30,"time":1797628096717,"service":"llm-router","event":"plugins.startup","active":54,"refused":[],"disabled":["provider-mock","server-registration","worker-budget-authority"],"saved":57,"msg":"54 of 57 saved plugins active."}
```

The fresh control had 55 of 57 active. Both returned 200 on `/health` and `/ready`, confirmed the journal
default, drained on SIGTERM and exited 0. Neither logged `plugin.refused` or `plugins.startup_report_failed`.
The saved composition stayed unchanged. **These checks did not exercise the cluster, live authentication
or subscription inference.** The fixture predates the session and management key mounts.

A separate local check ran the SQLite workers from `6b77f83`, `a13ea05` and `6b77f83` in journal mode
on one disposable database using llm-router's `scripts/status-writer-fixtures.mjs` and Node 24.22.0.
Each wrote a synthetic request and read back all requests so far. All 72 schema entries stayed identical,
each integrity check passed and the old worker read the sample usage observation written by the new one.
The workers use Node's bundled `node:sqlite`, so this host check ran a different SQLite engine than the image.
It tests the two releases' schema and worker code, which is what changes here. In production both images run
the same runtime (the pinned Node 26.10.0 base above), so a rollback never changes the engine, and the in-image
startup smoke above opened the production-shaped database on that runtime.

## Pod resources

Keep main's **3072Mi request and 4352Mi limit** from ailab #2437. The router requests 100m CPU with a
4 CPU limit. At `maxRunning` 8 the automatic Claude check and both session tmpfs volumes bring the estimate
to `822 + (8 + 1) × 210 + 224 = 2936` MiB, about 67.5% of the limit.
See the [Claude run cap](llm-router.md#claude-run-cap-release-2026-10-13).

## After the roll

1. Check both image digests, the pod template's `chifor.me/source-commit` and `chifor.me/release`
   (`router-0.1.0-20261218-main-a13ea05`), and the init log `Previously completed router backup verified`.
   Check `/health` and `/ready`.
2. Compare `plugins.startup` with the pre-roll production composition. Expect no new refusals or disables.
   The 54 of 57 above is the saved fixture. Follow each refusal to `plugin.refused`. If the summary fails,
   look for `plugins.startup_report_failed` and check `GET /admin/v1/plugins`. Confirm `smart-pools` is active.
3. Compare `GET /admin/v1/plugins/smart-pools/config` (`values.pools`) and `GET /admin/v1/config`
   (`policies`) with the pre-roll values. No pool or managed route should gain `defaultModel`.
   Check explicit full Codex IDs, Claude aliases and pinned pointers. Run the
   [release gate](llm-router.md#release-gate-router-ab-after-every-image-roll-before-every-route-config-change)
   before making a separate routing change.
4. If defaults are enabled later, check `GET /admin/v1/pools` and `POST /admin/v1/preview` for both omitted
   and explicit models. In a request's journal, `routing.evaluated.data.defaultModel` records default use.
   Check `resolvedTarget.model` and `attempt.started` for the actual target.

## Rollback

**With no defaults saved, revert this pin to restore deploy 12.** If anyone has since set a default,
first remove `defaultModel` from each affected pool while `a13ea05` is running. Deploy 12's strict
`PoolSchema` in `packages/plugins/smart-pools/pools.ts` rejects the field. Reverting Git leaves saved
settings on the volume.

**What deploy 12 does with a saved `defaultModel`:** observed on 2026-12-18 in an offline boot of the deploy 12 archive
(`--network none`, Node v26.10.0, the production-shaped fixture with `defaultModel: luna` on pool-codex and
`defaultModel: opus` on pool-claude saved in `/data/plugins.yml`). It refuses the whole `smart-pools` plugin:
`plugin.refused` `smart-pools` `invalid_config` (`pools.0` / `pools.1`: "Unrecognized configuration field."),
`plugins.startup` "53 of 57 saved plugins active" with `refused: ["smart-pools"]`, and `GET /admin/v1/plugins`
shows it `pending`. **`/health` and `/ready` still answer 200, so a rollback in this state looks healthy:** check
`plugins.startup` for that refusal after any downgrade. Removing only the two lines offline and booting again gave
54 of 57 with `smart-pools` active. The fixture has no Codex seats, so how pool routes answer while the plugin is
refused was not observed here; treat every smart pool as unavailable until the plugin is active.

**If `a13ea05` cannot serve the admin PATCH** (crash loop, or the pin was reverted before cleanup):
- Prefer rolling forward to `a13ea05` and clearing the fields through the API as below.
- Otherwise remove them offline, in this order, so that the first router pod to start is deploy 12 on the
  cleaned file (the same freeze as relay.md's database swap):
  1. **Freeze Flux:** `flux suspend kustomization apps -n flux-system --context admin@ai`. Otherwise it can
     restore `replicas: 1` while the one-off pod holds the RWO volume or the file is half edited.
  2. `kubectl --context admin@ai -n llm-router scale deploy/llm-router --replicas=0`, and wait until no router
     pod remains (the journal worker drains on SIGTERM).
  3. Mount PVC `llm-router-data` in a one-off pod. Copy `/data/plugins.yml` aside, delete only the
     `defaultModel:` lines under the `smart-pools` entry's `pools`, and diff against the copy. Delete the pod
     and wait until the volume is released.
  4. Merge the deploy 12 pin revert while Flux is still suspended.
  5. **Resume:** `flux resume kustomization apps -n flux-system --context admin@ai`. Flux applies the deploy 12
     manifest with `replicas: 1`, so the first pod is deploy 12 on the cleaned file.
  6. Check that `smart-pools` is active in `plugins.startup`, the pools carry no `defaultModel` and the pool
     routes answer.

1. Get the latest `/admin/v1/plugins/smart-pools/config` and its ETag. PATCH the same path with
   `If-Match` and the full `values.pools` array, omitting the new keys. Preserve all other fields.
   On a revision conflict, read again and review the diff.
2. Verify the fields are absent from saved and active pools and from the synced policies in
   `GET /admin/v1/config`. Confirm the previous preview results. Hold the downgrade if sync failed.
3. Revert the pin and let the journal worker shut down cleanly during Recreate. Both containers return to
   `registry.chifor.me/llm-router/router@sha256:49276e0373834f7c9f8aa1a41794d631c2d92537e276ce296b903f5704043bdb`,
   `chifor.me/source-commit` to `6b77f839acd2dbcbf3529b0598b03710896d5039` and `chifor.me/release` to
   `router-0.1.0-20261217-main-6b77f83`. Leave the database, resources, key mounts and session settings
   in place. Recheck init, readiness, active plugins and routes.
