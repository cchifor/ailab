# Router release of `main` 3e8d8cb: Claude over native Messages (2026-12-12)

Status: **image published and staged; the pin waits for the owner's merge** (`no-automerge`). This is the image step of
plan `2026-12-12-claude-native-messages` (T18, T20; ADR 0047). The settings (`clientHints`, the `pool-claude`
declaration) and the guard list come after the roll. The guard list is a separate `ROUTER_PLUGIN_CONFIG` PR, and this PR
does not change it.

## What ships

llm-router `main` at `3e8d8cb767c4240d4cc7925e462596e2ee6e5bb0`, the merge of #217 (reviewed head `617b32e9`), on the
live `cc6d358`. CI `verify` passed on the merge commit (llm-router run 186094).

| Change | Live effect at the roll |
|---|---|
| `provider-claude` `clientHints` (`refuse`, the default, or `drop`): with `drop`, a Claude Code seat drops and discloses the client hints it refuses (`anthropic-beta`, system and tool `cache_control`) | None until `client-hints drop` runs. Unset, as live, keeps today's refusals |
| The seat gate keeps a native Messages request within 4 cache breakpoints, cold and warm. It trims with `drop` and refuses (400) otherwise | Requests over the budget now get the router's 400 with its reason |
| `api-anthropic`: unknown top-level fields are named, reviewed refusals are streamed with their reason, and a body over 2 MiB gets a native 413 envelope (also on `/v1/messages/`) | Clearer refusals on `/v1/messages`. No change for accepted requests |
| `anthropicMessages: true` on a route or pool declares it Messages-native and is validated | None until `declare` runs |
| New **required** plugin `messages-native-routes` (setting `required`) | Active with an empty list: it holds nothing until the guard-list PR |

No storage migration (no storage, schema, lockfile or `package.json` change), so there is no new backup label. No web UI
change.

## Archive and image

- Archive `router-0.1.0-20261212-main-3e8d8cb.tar.gz`, 29,471,136 bytes, SHA256
  `0fd57712c13370e9f1587bd05d73057e63536b4babe0ca7dde3c5394e054b5ec` (Relay release `v0.2.0` assets 1771 and 1772;
  authenticated readback matched). Built in local Docker on the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same way as the
  2026-12-09 archive. `scripts/smoke-production.mjs` passed with no network. Compared with the live archive:
  `node_modules` holds the same 17,596 entries, `dist` adds exactly the 18 entries of the new modules
  (`messages-hints`, `messages-routes`, `messages-native-routes` and their contracts), and nothing is removed.
- Packaging commit `578a80b8842a62c49a35ecab0710d24bf977ee58` on Relay `packaging/router-claude-messages-20261212`, off
  `a758b39c`. It changes only the router entry of `deploy/ci/releases.json`.
- [Publication 186103](https://git.chifor.me/cchifor/relay/actions/runs/186103) passed. Its receipt
  `deployment-images-186103.json` (asset 1773, SHA256 `550e3cf25914b730d87024149ac70da35b7813456d60eb9ba3ecb76b609ebfb9`)
  binds the packaging commit, archive, source and runtime to
  `registry.chifor.me/llm-router/router@sha256:feaa36070df5ce54205a70dc16f334a8860b4e9e7c9b5dae80680a1102c5312b`.
  `/app/SOURCE_COMMIT` and the config label `org.opencontainers.image.revision` are both `3e8d8cb767c4…`.
  `smoke-production` passed on the pulled image. `/app/deploy/backup-router.mjs` is byte-identical in this image and
  the live one (SHA256 `63be6a39…`). With the unchanged label `pre-inference-sessions-20261124`, it verifies the
  existing snapshot and exits 0.
- Anonymous pull: the index, its `linux/amd64` manifest, the config and all 9 layer blobs, and the attestation
  manifest with its 2 blobs, each HTTP 200 with its digest verified.

## Staging (2026-12-12, before the PR)

Local Docker runs on a `VACUUM INTO` copy of the live database (config revision 2935). The journal, chat history,
images and sign-in sessions are deleted from the copy, and the live `plugins.yml` comes with it. There is no
`router.secrets.key`, so nothing could use or renew a login. The network is internal with no egress. The same
sequence ran three times with the same results: on the #217 head, on a local build of the merge commit, and on the
published image.
- **Image-only roll** (this PR): 57 plugins are active and none failed. `messages-native-routes` is active and required,
  with `required: []`. The first pool sync wrote nothing (the revision stayed 2935). Settings and `/v1/routes` are
  otherwise identical to the live image on the same copy.
- **Final state** (`client-hints drop` and `declare` through `scripts/llm-router/claude-native-config.py`, then a
  restart with the guard list):
  - `clientHints: drop`;
  - `pool-claude` keeps `anthropicMessages: true`, `placement: conversation` and 300000/600000 in the settings and in
    `/admin/v1/config`, and `/v1/routes` marks it `anthropicMessages`;
  - `pool-codex` and `codexNativeRequired` are unchanged;
  - `undeclare` is refused (422 `MESSAGES_NATIVE_REQUIRED`), an unrelated configuration write returns 200, and a
    settings PATCH on the guard returns 409 `PLUGIN_CONFIG_MANAGED`.
- **Rollback in reverse order** (guard list, `undeclare`, `client-hints remove`, then the `cc6d358` image on the same
  data): 56 plugins are active and none failed. Settings and routes are identical to the pre-change baseline. A no-op
  configuration write returns 200.
- **The wrong order** (the `cc6d358` image on the final state): `/ready` returns 200, but `provider-claude` and
  `smart-pools` stay `pending`. Their strict schemas refuse the new keys. So an image rollback comes only after the
  keys are removed, and a readiness probe does not show this.

## Rollout

After the owner's approval (plan T20):

1. Baseline on the live router: `validate-live --baseline` (copied into the pod; the recorded baseline is 6/9). Record
   the **names** of the failing checks, not only the count: step 4 compares the sets.
2. Owner merge, reconcile Flux, then `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`.
3. Check:
   - the image and annotations on the pod;
   - `GET /admin/v1/plugins`: 57 active, `messages-native-routes` active, none `pending` or `failed`;
   - the config revision is unchanged by the start;
   - no `pools.sync_failed` or `messages_native_routes.*` in the log.
4. Seat requests: one short request each to `claude` (Chat Completions), `pool-claude` (`POST /v1/messages`, through an
   unmodified client) and `pool-codex`, all 200 and `complete` in the journal. Then the two changes that are live at the
   roll:
   - `POST /v1/messages` with 5 `cache_control` breakpoints and `clientHints` unset: the router's 400 naming the
     breakpoint budget, with nothing sent to the seat;
   - a body over 2 MiB to `/v1/messages` and to `/v1/messages/`: 413 in the Anthropic error envelope.
5. validate-live, then the release gate. The failing checks must be the same set as in step 1, or a subset of it: a
   check that passed before and fails now is a regression even when the count is unchanged.
6. Watch the journal for 10 minutes: a failure class that was not there before the roll means a rollback (below).

## Rollback

While neither setting is applied, revert this change. That restores the router and backup-init image
`registry.chifor.me/llm-router/router@sha256:2083af0ed587ed3e6669f35c3fe08e161f8e3ccea8bd14cb5189f7080e958ca5`, the
`chifor.me/source-commit` `cc6d358fbb7a36fc6f7b8bc2b89ff31f777b4d26` and `chifor.me/release`
`router-0.1.0-20261209-main-cc6d358` annotations. The older image drops `messages-native-routes` from `plugins.yml`
itself. Once `clientHints` or the declaration is set, remove them first (in the reverse order: the guard list,
`undeclare`, `client-hints remove`), then revert: the older image refuses both keys.
