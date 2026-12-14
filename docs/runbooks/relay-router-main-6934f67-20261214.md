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

**Evidence for the key checks.** Staging could not send a check: it had no secrets key and no egress, so every
check stopped at "the key cannot be read" before any request. Staging therefore shows the scheduler, its cadence and
the unreadable-key failure path. It does not show the adapter call, a provider's refusal, or the slot release after a
real request. Every claim below about the refused path comes from one of these:
- reading the code at llm-router `6934f67`. Each claim gives its file and line. `anthropic.ts` and `http.ts` are in
  `packages/adapters/providers/`, `key-check.ts` is in `packages/plugins/usage/`, and the `<plugin>/index.ts` files are
  in `packages/plugins/`;
- the offline test, which ran the image's own `creditRefusal`, `keyCheckScope`, `keyCheckError` and `keyCheckDue` on a
  credit-balance 400 body.

The refused path runs for the first time on production, at the roll. Rollout step 4 is its first observation.

**API key checks.** These are all 7 `access: api` accounts on the live configuration (revision 2956). Each one is
checked, because its provider has no limits probe and it has a model to ask (`usage/index.ts:253`). Each is also
scheduled: `maxOutputTokens` is on, and concurrency 8 >= 2 (`usage/index.ts:271`). The models are those the image's
`checkModel` picked on the staging copy. The "After the roll" column is predicted from the code.

| Account | Model asked | Live state (usage, 2026-12-14 07:46Z) | After the roll (predicted) |
|---|---|---|---|
| anthropic, anthropic-4 | claude-opus-5-5 | 55 and 54 requests in 24 h, all failed: the monthly credit is spent, which is normal | Refused, "out of credits (HTTP 400)", scope `account`. Checked again every 60-70 s until the top-up |
| anthropic-2, anthropic-3 | claude-opus-5-5 | No traffic in 7 days; balance unknown | One check. If it answers, no more checks. If it is refused, the same cadence as above |
| openai, openai-3 | gpt-6-astra | Served traffic in the last 7 days | Likely one check each (at most 32 output tokens), then none |
| openai-2 | gpt-6-luna (`gpt-6-astra` is off; `gpt-6-luna` is its fallback) | Same | Same |

- **Classification (code and offline test).** `anthropic.ts:200` hands every Anthropic 4xx to `creditRefusal`, except
  401, 403 and 429 (`http.ts:80`). `creditRefusal` (`anthropic.ts:111-122`) returns the error that `classifyStatus`
  gives the same 400, with the cause `OUT_OF_BALANCE` added. `keyCheckScope` (`key-check.ts:157`) then gives scope
  `account`, and `keyCheckError` (`key-check.ts:178`) gives "out of credits (HTTP 400)". The offline test returned
  exactly these values.
  - OpenAI's 429 `insufficient_quota` is not handed to `explain`. It gets scope `account` from its upstream code
    (`key-check.ts:162`).
  - Real requests get the same error as before. Only the journal's `attempt.failed` gains `cause: OUT_OF_BALANCE`.
- **Cadence (code, offline test and staging).** There is no backoff. `keyCheckDue` makes a failed key due again 60 s
  after its last attempt (`key-check.ts:96`). The scheduler looks every 10 s (`usage/index.ts:517`). A key that always
  fails therefore gets one check every 60-70 s: about 1,230-1,440 a day.
  - The offline test gives 1,440 checks in 24 h on an always-refusing key.
  - Staging measured intervals of 60 and 70 s on the unreadable-key failure, which goes through the same `keyCheckDue`.
  - A key whose check answered is left alone until it changes: its key, address, on/off, sign-in state, or a cooldown
    that ends (`key-check.ts:94-95`).
  - Every restart checks every key once more, because the state is in memory.
- **What a refused check costs (code).** One HTTPS request that the provider refuses before any inference (an
  Anthropic 400, or an OpenAI 429 `insufficient_quota`). It bills no tokens. The check also:
  - holds one of the account's 8 admission slots while it runs (`usage/index.ts:430`), and gives it back when the
    request ends (`usage/index.ts:437`). A scheduled check never takes the last free slot;
  - writes no journal row and no traffic figure. It calls the provider adapter directly (`key-check.ts:103-110`), not
    the engine, which is what records requests;
  - writes no configuration revision: the usage plugin only reads the configuration (`routerConfig.peek`, 16 calls,
    no write);
  - writes no log line: neither the usage plugin nor `http.ts` and `anthropic.ts` log. Staging saw no log line on the
    unreadable path;
  - shows a red "key check failing" item in the chat brief (`chat-brief/index.ts:130-137`).

  The two spent Anthropic keys therefore add about 2,500-2,900 refused requests a day, and two red brief items, until
  the monthly top-up. A check that answers costs at most 32 output tokens.
- **A failed key check does not feed account health, status or route selection (code).** The verdict lives only in the
  usage plugin's in-memory `attempts` map (`usage/index.ts:292` and `:472`). Its readers are all display:
  - the `/admin/v1/usage` report (`usage/index.ts:584`) and the usage tool's text (`usage/index.ts:620`);
  - the chat brief (`chat-brief/index.ts:130-137`);
  - the guide's usage report (`agent-guide/index.ts:320`).

  What the engine reads from the usage plugin is `windows(account)` (`router-engine/index.ts:74`). Those windows come
  from limits readings (`usage/index.ts:338-341`), recorded only from provider replies or a subscription's limits probe
  (`usage/index.ts:450`). The key-check path returns before that (`usage/index.ts:443`), or rethrows from its catch
  without recording. The plugin writes no configuration, so an account's `status`, `enabled` and `cooldownUntil` do not
  change, and neither do the smart pools, which sync from the configuration and their settings. Because the check skips
  the engine, the engine's own failure handling (cooldowns, `reauth_required`, offline reasons) never sees it.
  - The only effect on serving is the admission slot above: one short request, sent only when at least two slots are
    free. While it runs, it counts in the account's load, as any in-flight request does.
  - The brief item's text "requests may fail over to other accounts meanwhile" describes what real requests to a spent
    key already do. The check does not cause it.
- **`manualKeyChecks`: the operator's decision is to keep the automatic checks, with no `ROUTER_PLUGIN_CONFIG` change.**
  - The reasons:
    - The feature's owner asked for automatic checks in llm-router#228, under the owner's approved program.
    - A refused check bills no tokens and writes no revision or journal row.
    - One request a minute per spent key is negligible against the provider's limits.
    - The red status item is accurate.
  - Follow-up: an llm-router issue for a backoff on billing refusals (the operator will file it).
  - To switch the checks off: add `"usage":{"manualKeyChecks":true}` to `ROUTER_PLUGIN_CONFIG`. It applies from the first
    start and is never saved. Check now still works.
  - Rollback stays safe either way. Staging started the previous image with that environment, and on data where the
    setting was saved, both with 57 plugins active. Its usage plugin has no settings, so it ignores the setting.
  - Set through the settings API instead, the setting is saved to `plugins.yml` as `usage.config.manualKeyChecks: true`
    but stays `pending` until the next start, which is another Recreate. On the previous image it does nothing.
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
- **Key checks, unreadable-key path only**: all 7 API accounts showed `keyCheck: auto`. The first check ran 11 s
  after start, then every 60-70 s per key (4 attempts in 3 min 20 s). No request was sent: each check stopped before
  the adapter call, because no key could be read ("not sent: the key cannot be read", scope `account`).
  - Each check left no log line and no revision.
  - The brief listed a red `keycheck:*` item for each key.
  - The provider-refused path (adapter call, a real 400 or 429, the slot release) was not exercised here.
- **Offline classifier test** (no network): the image's `creditRefusal`, `keyCheckScope`, `keyCheckError` and
  `keyCheckDue` ran on a credit-balance 400 body. The result was `OUT_OF_BALANCE`, scope `account`, "out of credits (HTTP
  400)". The key is due again 60 s after a failed check and never before, with no backoff: 1,440 checks in a simulated
  day.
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
   failing checks. The known set is codex text, codex stream and codex tool call (bare `model: 'codex'`). Note the
   configuration revision before the merge.
2. Tell the dev workers on the bus. Then the owner merges, Flux reconciles, and
   `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`. Recreate: about 20 s with no router pod.
3. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT`;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - no `pools.sync_failed` in the log or the audit;
   - the configuration revision, against step 1 (see the triggers below).

   Report a `messages_native_routes.invalid` line if there is one. It is not a trigger.
4. **The first 5 minutes after Ready: the refused key-check path runs for the first time** (staging could not send a
   check). Read `GET /admin/v1/usage` once a minute, and watch for:
   - all 7 API accounts with `keyCheck: auto` and a `probe` within about 20 s of start;
   - anthropic and anthropic-4: `ok: false`, "out of credits (HTTP 400)", scope `account`, with `lastAttemptAt` moving
     every 60-70 s (at most 5 attempts in 5 minutes);
   - anthropic-2, anthropic-3, openai, openai-2 and openai-3: either `ok: true` once, with `lastAttemptAt` then staying
     put, or a refusal with its reason. Report a refusal; it is not a trigger;
   - the anthropic and anthropic-4 rows' `traffic.h24.requests`: it does not grow by one per check, because checks are
     not journaled;
   - no new router-written revision while the checks run (`GET /admin/v1/audit`), and no log line per check;
   - routed requests behave as before. Requests to the two spent keys fail and fail over as they do today; their
     `attempt.failed` now carries `cause: OUT_OF_BALANCE`.
5. The Status page serves the new bundle (`index-C5sB4M0v.js`).
6. `validate-live`: the failing checks must be the set from step 1, or a subset of it.
7. Watch the journal for 10 minutes.

**Rollback triggers.** Roll back (below) on any one of these:
- the pod is not Ready, fewer than 57 plugins are active, or any plugin is `failed` or `pending`;
- `pools.sync_failed` in the log or the audit;
- a configuration revision that the router writes at start, beyond the expected ones.
  - The start itself is expected to write none: staging wrote none at two starts.
  - `account.health_changed`, and `account.models_refreshed` from a changed Codex listing, happen on either image. Judge
    them by their audit action, not by the count.
  - A `pools.synced` at start, or any other router-written revision, is a trigger;
- the `validate-live` failing set is not equal to the step 1 set, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll: the Codex and Claude seats, the local qwen
  servers, and the OpenAI API keys.

**Not triggers** (expected after the roll):
- `cause: OUT_OF_BALANCE` on `attempt.failed`, and "key check failing" (red in the brief, scope `account`), on
  anthropic and anthropic-4. Their monthly credit is spent, which is normal.
- The same on another API key whose balance turns out to be empty.
- A journal or check failure class that is new by itself. It is judged against the triggers above, not on its own.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:9f05612e6804f37ac00fef4def0cdb86deeffe5f3800a05140349dadf9c96ed6`;
- the `chifor.me/source-commit` annotation `bbb0897315579cfc00a374cdd452dbc44000c909`;
- the `chifor.me/release` annotation `router-0.1.0-20261213-codex-0177` (deployment revision 129).

Nothing needs undoing first. The previous image starts on everything this one writes, `usage.manualKeyChecks`
included, and it stops the key checks. Nothing was migrated, so no restore is needed.
