# Router release of `main` 6934f67: router-checked API keys and the Status redesign (2026-12-14)

Status: **image published and staged; the pin waits for the owner's merge** (`no-automerge`). dev-worker-3 asked for
this release in llm-router#228. It falls under the owner's standing approval for releases, pins and rolls.

## What ships

llm-router `main` at `6934f6784baf7eec70ec4dc1c8b1a77bc25a3891`, the merge of #223. CI `verify` passed on that commit
(llm-router run 189038). The live router runs `bbb0897`: `3e8d8cb` plus the code commit of #220, from a release branch.
`main` carries #220 as `0f3e972`, with the same code change.

dev-worker-3's request names #225, #226 and #223. `main` also carries #219, #221 and #213. The 2026-12-13 record said
#219 "ships later on its own". **#219 ships in this release.**

| PR | Change | Live effect at the roll |
|---|---|---|
| #219 | Native Messages follow-ups. (1) `request.received.native` is `anthropic-messages` on native Messages requests. (2) `messages-native-routes` keys protocol problems per account. (3) The provider registry tells listeners when a provider registers, is replaced (once per replacement) or stops. Then `messages-native-routes` re-judges its routes, and `smart-pools` **always** resyncs | (1) Native `/v1/messages` journals get the marker. No reader uses its value. (2) Judgement only: `pool-claude` is declared and valid, so nothing changes. (3) Every provider registration at start, and every provider settings change, triggers a pool sync. On the staging copy, neither start wrote a revision (below) |
| #220 | Codex model discovery as CLI 0.177.4 | None: live since 2026-12-13 (`bbb0897`) |
| #221 | The Assistant's change-model menu leaves out models the account turned off | `/model` no longer offers openai-2's `gpt-6-astra` |
| #213 | A quota-refusal and reset qualification test, plus its plan document | None (tests and docs only) |
| #225 | (a) The usage plugin checks API keys itself: one minimal request (at most 32 output tokens) through the account's own adapter, about once a minute while a key fails. The optional setting `usage.manualKeyChecks` leaves only Check now. (b) Anthropic's credit-balance 400 carries the cause `OUT_OF_BALANCE`. (c) `ProviderSupport.messagesRefuses`. (d) Claude's per-model weekly windows get a display `scope`. (e) Design records | (a) All 7 API accounts are checked from about 10 s after start (the risk notes below). (b) Journal only: `attempt.failed` gets `cause: OUT_OF_BALANCE`. Clients get the same error, and routing is unchanged. (c) None: `provider-claude` runs `clientHints: drop`, and only the console reads it. (d) Display only. (e) Docs |
| #226, #223 | The Status page redesign: route Targets, account cards with key checks and Check now, an attention list and servers; the shared brief list; a sortable accessibility fix | The Status page has the new design. The other pages are unchanged. The chat brief adds a "key check failing" item for each API key whose last check failed |

No storage migration. `git diff --stat 3e8d8cb767c4 6934f67` touches no storage, schema, lockfile or `package.json` file,
so there is no new backup label. No new KV key: the key-check state lives in memory only. Three kinds of new data go
into existing places:
- a `scope` field inside the existing `usage/limits:*` readings;
- `keycheck:*` dismissals inside the existing `chat.brief` dismissals;
- the optional `usage` config in `plugins.yml`.

The previous image reads the first two loosely: the readings through a cast, the dismissals through a type filter.
The third was tested in staging, below.

## Risk notes

**API key checks.** These are all 7 `access: api` accounts on the live configuration (revision 2956). Each one is
checked: its provider has no limits probe, and it has a model to ask. Each is also scheduled: `maxOutputTokens` is on,
and concurrency 8 >= 2.

| Account | Model asked | Live state (usage, 2026-12-14 07:46Z) | After the roll |
|---|---|---|---|
| anthropic, anthropic-4 | claude-opus-5-5 | 55 and 54 requests in 24 h, all failed: the monthly credit is spent, which is normal | Refused (`out of credits (HTTP 400)`, scope `account`), and checked again every 60-70 s until the top-up |
| anthropic-2, anthropic-3 | claude-opus-5-5 | No traffic in 7 days; balance unknown | One check. If it answers, no more checks. If it is refused, the same cadence as above |
| openai, openai-3 | gpt-6-astra | Served traffic in the last 7 days | Likely one check each (at most 32 output tokens), then none |
| openai-2 | gpt-6-luna (`gpt-6-astra` is off; `gpt-6-luna` is its fallback) | Same | Same |

- **Cadence.** There is no backoff. `keyCheckDue` makes a failed key due again 60 s after its last attempt. The
  scheduler looks every 10 s, so a key that always fails gets one check every 60-70 s: about 1,230-1,440 a day.
  - The image's own functions, run offline, give 1,440 checks in 24 h on an always-refusing key.
  - Staging measured intervals of 60 and 70 s.
  - A key whose check answered is left alone until it changes (key, address, on/off, sign-in state, or a cooldown that
    ends).
  - Every restart checks every key once more, because the state is in memory.
- **What a refused check costs.** One HTTPS request that the provider refuses before any inference (Anthropic 400, or
  an OpenAI 429 `insufficient_quota`). It bills no tokens. The check also:
  - holds one of the account's 8 admission slots while it runs, and never takes the last free one;
  - writes no log line and no configuration revision (checked in staging), and no journal row or traffic figure (it
    does not go through the engine);
  - makes the chat brief show a red "key check failing" item for the account. The two spent Anthropic keys therefore
    add about 2,500-2,900 refused requests a day, and two red brief items, until the monthly top-up. A check that
    answers costs at most 32 output tokens.
- **`manualKeyChecks`** is a `usage` plugin setting. A settings save writes it to `plugins.yml` as
  `usage.config.manualKeyChecks: true`. The `.strict()` trap does not apply: the previous image's usage plugin has no
  settings, so it ignores the entry. In staging the previous image started on it with 57 plugins active and usage
  active.
  - Set through the settings API, it is saved at once but stays `pending` until the next start. The automatic checks
    therefore go on until a restart, which is another Recreate.
  - Set through `ROUTER_PLUGIN_CONFIG` (`"usage":{"manualKeyChecks":true}`), it applies from the first start and is
    never saved. The previous image started with it too.
  - On the live image it does nothing: that usage plugin has no such setting.
  - **Recommendation: decide before the roll.** If the owner does not want about 2,500-2,900 refused requests a day and
    the two red items, add `"usage":{"manualKeyChecks":true}` to `ROUTER_PLUGIN_CONFIG` in this PR before merging. Then
    no automatic check is ever sent, and Check now still works. This PR leaves it out: automatic checks are what
    llm-router#228 asked for, and a refused check bills nothing. Setting it after the roll needs a restart to take
    effect.
- **#219's resync at start writes nothing.** The copy stayed at revision 2956 through the first start, a second start
  and about 5 minutes of key checks. The audit has no `pools.synced` or `pools.sync_failed`, and the smart-pools settings
  revision did not change. That matches the 2026-12-13 staging, where the first pool sync wrote nothing.
- **Rollback.** The previous image accepts everything this one writes. It starts on the same data with 57 plugins
  active, smart-pools not pending, the same revision and the same `plugins.yml`, with or without `manualKeyChecks`. Nothing
  needs undoing before the image rollback.

## Archive and image

- Archive `router-0.1.0-20261214-main-6934f67.tar.gz`, 29,577,228 bytes, SHA256
  `b572892fc04abcd63fe45b08138311a41dcfa4fcd2f630d92366a0240900d439` (Relay release `v0.2.0` assets 1872 and 1873;
  authenticated readback matched).
  - Built in local Docker on the pinned runtime
    `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same way as the
    2026-12-13 archive. `smoke-production` passed with no network. Every member is uid/gid 1000 and inside one top
    directory.
  - Against the live archive, `node_modules` has the same 17,597 entries (the lockfile is unchanged). `dist` has 822
    files instead of 816: the six new ones are `usage/key-check` and `usage/windows` (`.js`, `.d.ts`, `.js.map`). The
    web bundle has new hashed names. Nothing else was added or removed.
- Packaging commit `a10c92cc925221b23128a51426bdbdbd4cd20feb` on Relay `packaging/router-main-6934f67-20261214`, off
  `cb4d4edc9`. It changes only the router entry of `deploy/ci/releases.json`.
- [Publication 189094](https://git.chifor.me/cchifor/relay/actions/runs/189094) passed (07:55-07:56Z). Its receipt
  `deployment-images-189094.json` (asset 1874, SHA256 `f96da03f777e34130b31c04a3f6b19f1ada972285f0cf21b43a7efc4cc2b3345`)
  binds the packaging commit, archive, source and runtime to
  `registry.chifor.me/llm-router/router@sha256:376f22817018e375adedaa64f9d6d4e328c0c501781329675a807b272a2a67bf`.
  - `/app/SOURCE_COMMIT` and the label `org.opencontainers.image.revision` are both `6934f6784baf…`.
    `smoke-production` passed on the pulled image.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (SHA256 `63be6a39b3ce7e58…`). With the
    unchanged label `pre-inference-sessions-20261124`, it only verifies the existing snapshot.
- Anonymous pull: 15 objects, each HTTP 200 with its digest verified. They are the index, the `linux/amd64` manifest,
  its config and 9 layers, and the attestation manifest with its 2 blobs.

## Staging (2026-12-14, before this PR)

The data is a `VACUUM INTO` copy of the live database, taken 07:47Z at revision 2956. The journal (43,125 rows), chat,
images and sign-in sessions were removed, leaving 7.0 MB. The live `plugins.yml` (57 entries) came with it, and the
pod's copy was deleted afterwards. The setup:
- local Docker, with a volume rather than a bind mount;
- no `router.secrets.key`, so every credential is key_mismatch and no key or login could be used;
- an internal network (10.251.64.0/24, no egress);
- the live `ROUTER_PLUGIN_CONFIG`, and a staging-only admin token.

Results:
- **Baseline** (the live image, on a clone of the copy): Ready, 57 active, revision 2956.
- **New image**: Ready in 2 s, with 57 plugins active and none failed or pending. Revision 2956 after the first start,
  after a second start and after the key checks. `plugins.yml` stayed byte-identical: no `usage` entry was written. The
  log lines were the same set as the live image's.
- **Key checks**: all 7 API accounts showed `keyCheck: auto`. The first check ran 11 s after start, then every 60-70 s
  per key (4 attempts in 3 min 20 s). Nothing was sent, because no key could be read ("not sent: the key cannot be
  read", scope `account`).
  - Each check left no log line and no revision.
  - The brief listed a red `keycheck:*` item for each key.
  - The image's functions classify Anthropic's credit-balance 400 as `OUT_OF_BALANCE`, scope `account`, "out of
    credits (HTTP 400)".
- **Rollback**: the previous image on the same data is Ready, with 57 active, smart-pools not pending, revision 2956
  and `plugins.yml` unchanged. Rolling forward again works.
- **`manualKeyChecks`**, on clones of the copy:
  - The settings PATCH (200) adds `usage.config.manualKeyChecks: true` to `plugins.yml`, `pending` until a restart.
    After the restart, every key is `manual` and no check ran in about 85 s. The previous image on that data: 57 active,
    usage active.
  - Through `ROUTER_PLUGIN_CONFIG`: `manual` from the first start (source `deployment`), with `plugins.yml` untouched.
    The previous image with the same environment: 57 active.

## Rollout

1. `validate-live` baseline on the live router (copied into the pod; it writes 2 revisions). Record the names of the
   failing checks. The known set is codex text, codex stream and codex tool call (bare `model: 'codex'`).
2. Tell the dev workers on the bus. Then the owner merges, Flux reconciles, and
   `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`. Recreate: about 20 s with no router pod.
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT`;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - the revision is unchanged by the start;
   - the log has no `pools.sync_failed` and no `messages_native_routes.invalid`.
4. Within a minute, `GET /admin/v1/usage` shows `keyCheck: auto` and a `probe` on the 7 API accounts. anthropic and
   anthropic-4 report "out of credits (HTTP 400)". That is normal (monthly credit), not a rollback trigger. Real
   requests to every route behave as before.
5. The Status page serves the new bundle (`index-C5sB4M0v.js`).
6. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
7. Watch the journal for 10 minutes. A failure class that was not there before the roll means a rollback.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:9f05612e6804f37ac00fef4def0cdb86deeffe5f3800a05140349dadf9c96ed6`;
- the `chifor.me/source-commit` annotation `bbb0897315579cfc00a374cdd452dbc44000c909`;
- the `chifor.me/release` annotation `router-0.1.0-20261213-codex-0177` (deployment revision 129).

Nothing needs undoing first. The previous image starts on everything this one writes, `usage.manualKeyChecks`
included, and it stops the key checks. Nothing was migrated, so no restore is needed.
