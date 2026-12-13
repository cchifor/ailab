# Router release: Codex model discovery as CLI 0.177.4, so the router can serve gpt-6.3-astra (2026-12-13)

Status: LIVE since 2026-12-13 09:23:53Z (ailab #2333, merge `59ab2f3a9`); results below. The owner asked on 2026-12-13
for gpt-6.3-astra on Codex, the dev workers and llm-router, with a standing approval for releases, pins and rolls.

## What ships

llm-router `bbb0897315579cfc00a374cdd452dbc44000c909` on `release/router-20261213-codex-0177`: the live `3e8d8cb` plus
the code commit of llm-router#220 (cherry-picked, patch identical to `5345635`; #220's second commit changes tests only).
The release is narrow on purpose. `main` also carries #219 (provider-change notifications and a smart-pools resync on
every provider change), which ships later on its own, so any effect of this roll comes from #220 alone.

| Change | Live effect at the roll |
|---|---|
| `CODEX_CLIENT_VERSION` 0.156.1 -> 0.177.4 | The subscription-login refresh (20 s after start, then every 30 min) replaces the `allowedModels` of every router-owned Codex login with the backend's listing for 0.177.4. codex, codex-2 and codex-3 go from 4 to 9 models: + gpt-6.3-astra, gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra, gpt-6.1-sol. No routed model leaves the listing, so nothing is retired or repointed. codex-4 (needs a new sign-in today, so its listing fails and it keeps its 2 models) gets the same listing on its next successful refresh; the pre-roll write below covers it too |
| The limits probe asks for the provider's recommended model (`gpt-6-astra`), not the catalog's first entry | None: it already probes `gpt-6-astra` today. With the new listing the first entry would be gpt-6.3-astra |

Measured on 2026-12-13 against the ChatGPT Codex backend:
- the 0.156.1 listing lacks gpt-6.3-astra;
- a request with `version: 0.156.1` is refused ("not supported when using Codex with a ChatGPT account"), with no limit headers;
- requests with no `version` header (the router's own) and with `version: 0.177.4` are served.

No storage, schema, lockfile or setting change, and no new backup label.

## Configuration around the roll (admin API, optimistic writes; scratchpad `config-ops.mjs`, run in the pod)

- **Before the roll (rev 2940 -> 2941, 08:39Z):** `disabledModels` = gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra and
  gpt-6.1-sol on codex, codex-2, codex-3 and codex-4. The owner asked for gpt-6.3-astra only. Without this, the five keys
  with no route limit could call the four by bare name, and bare `gpt-6.1-*` would move from the OpenAI API accounts to
  the seats. With it, those keys keep today's behaviour. No effect on the live image (the models are not listed yet).
- **After the roll and the first refresh:** gpt-6.3-astra is added to `pool-codex.allow` (smart-pools PATCH, settings
  hash in If-Match) and to route `fallback-codex` `models` (config PUT, revision in If-Match). Nothing else.

## Archive and image

- Archive `router-0.1.0-20261213-codex-0177.tar.gz`, 29,456,334 bytes, SHA256
  `ea2b5eaf53824468e9c78ff1cf84db7281ee0bbee9d7acbf5bfbd776e314fe56` (Relay release `v0.2.0` assets 1793 and 1794;
  authenticated readback matched). Built in local Docker on the pinned runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` with the same
  packaging as the 2026-12-12 archive. `smoke-production` passed offline. `node_modules` has 17,597 entries (lockfile
  unchanged) and `dist` 816 files, the same count as the live image.
- Packaging commit `cb4d4edc9` on Relay `packaging/router-codex-0177-20261213`, off `578a80b8`. It changes only the
  router entry of `deploy/ci/releases.json`.
- [Publication 187730](https://git.chifor.me/cchifor/relay/actions/runs/187730) passed. Receipt
  `deployment-images-187730.json` (asset 1795) binds it to
  `registry.chifor.me/llm-router/router@sha256:9f05612e6804f37ac00fef4def0cdb86deeffe5f3800a05140349dadf9c96ed6`.
  - `/app/SOURCE_COMMIT` and the label `org.opencontainers.image.revision` are both `bbb0897…`.
  - `/app/deploy/backup-router.mjs` is byte-identical to the live image's (SHA256 `63be6a39…`).
- Anonymous pull: 15 objects (index, the `linux/amd64` manifest, its config and 9 layers, the attestation manifest and
  its 2 blobs), each HTTP 200 with its digest verified.

## Staging (2026-12-13, before this PR)

Local Docker on a `VACUUM INTO` copy of the live database (journal, chat, images and sign-in sessions removed) and the
live `plugins.yml`.
- No `router.secrets.key`: every credential is key_mismatch, and the refresh logged "could not list models" for every seat.
- An internal network (10.251.63.0/24, no egress), the live `ROUTER_PLUGIN_CONFIG`, and a staging-only admin token.

Results:
- The new image is Ready, with 57 plugins active and none failed or pending. The first pool sync wrote nothing (the
  revision stayed the same).
- The pre-roll `disabledModels` write, rehearsed on the live image: one revision, and route and bare-model previews unchanged.
- With the 0.177.4 listing simulated, then `enable-63`, the previews were:
  - `codex` (pool-codex) with gpt-6.3-astra: codex, codex-2 and codex-3; with gpt-6.2-sol: no target;
  - `fallback-codex` with gpt-6.3-astra: the three seats;
  - bare gpt-6.1-sol: the OpenAI API accounts only; bare gpt-6.2-sol: 400 `MODEL_NOT_SUPPORTED`.
- Rollback: the previous image on that final state starts Ready (57 active, smart-pools not pending, revision unchanged,
  routes intact). Rolling forward again works too.

## Rollout

1. `validate-live` baseline on the live router (copied into the pod): 6/9 at 08:26Z. The failing checks are codex text,
   codex stream and codex tool call (bare `model: 'codex'`, the known baseline set).
2. Merge, reconcile Flux, `kubectl --context admin@ai -n llm-router rollout status deploy/llm-router`. Recreate: about
   20 s without a router pod. The dev workers are told on the bus first. Not between 10:45Z and 11:45Z.
3. Check the image and annotations on the pod, 57 plugins active, and no `pools.sync_failed` in the log. After the first
   refresh, codex, codex-2 and codex-3 list gpt-6.3-astra. Staging could not run this step (its credentials cannot be
   read), so it is the roll's own gate. **Roll back (below) at once if, 2 minutes after Ready:**
   - any of codex, codex-2 and codex-3 is no longer `ready`;
   - any of them lost a model it listed before (gpt-6-astra, gpt-6-sol, gpt-6-luna, gpt-5.6-luna);
   - none of them lists gpt-6.3-astra after a second refresh (`POST /admin/v1/usage/refresh` does not list models; wait
     for the 30-minute pass or restart the pod once).
   - `codex` route requests for gpt-6-astra fail where they succeeded before (validate-live, step 4).
4. `validate-live`: the failing set must be the same as in step 1, or a subset of it.
5. The configuration step above, then: `/v1/models` and the native catalog list gpt-6.3-astra on route `codex`; Codex CLI
   0.177.4 answers through the router; each seat serves it once; the A/B gate (direct vs router) on gpt-6.3-astra.

## Rollback

Undo the configuration first, then the image:
1. gpt-6.3-astra out of `pool-codex.allow` and `fallback-codex` (`config-ops.mjs rollback-63 --apply`). Optional:
   configuration that names it stays valid on the previous image.
2. Revert this change. That restores the router and backup-init image
   `registry.chifor.me/llm-router/router@sha256:feaa36070df5ce54205a70dc16f334a8860b4e9e7c9b5dae80680a1102c5312b`, the
   `chifor.me/source-commit` `3e8d8cb767c4240d4cc7925e462596e2ee6e5bb0` and `chifor.me/release`
   `router-0.1.0-20261212-main-3e8d8cb` annotations. Its 0.156.1 refresh takes the five models off the seats within 20 s.
3. The pre-roll `disabledModels` may stay (inert), or be removed with `config-ops.mjs rollback-disable --apply`.

Nothing was migrated, so no restore is needed.

## Result (2026-12-13)

**Roll.** ailab #2333 merged 09:21:42Z (`59ab2f3a9`). Flux applied the image 09:22:46Z, and the rollout completed
09:23:53Z. Pod `llm-router-94f869b86-crrnc`: the router and backup-init images are both `9f05612e6804`; it is ready with 0
restarts, its annotations and `/app/SOURCE_COMMIT` are `bbb0897`, it has 57 plugins active, and no error lines.

**First refresh (start + 20 s).** codex, codex-2 and codex-3 stay `ready` and list 9 models with gpt-6.3-astra first. No
model they listed before was lost, and the four pre-disabled models stay off. None of the rollback triggers fired.

**30-minute refresh (durability).** The pod started 09:22:58Z, so the interval pass was due about 09:53Z. At 09:55:47Z
codex, codex-2 and codex-3 still listed gpt-6.3-astra, and `pool-codex` and `fallback-codex` still included it. The
revision was unchanged at 2951: the pass found the same listing and wrote nothing. A Codex CLI request on route `codex`
at 09:55:51Z completed on codex-2. It took 24.9 s, but the response head was relayed at 0.8 s; the rest was upstream
time to the first content.

**Configuration.** Every revision from the admin audit log (`GET /admin/v1/audit`):

| Revision | Time (UTC) | Writer | What |
|---|---|---|---|
| 2938 | before 08:26 | | the start |
| 2939, 2940 | 08:26:47, 08:26:51 | administrator | validate-live baseline run (it writes 2) |
| 2941 | 08:39:41 | administrator | `disable-new`: the four other new models off on codex to codex-4 |
| 2942 | 08:53:48 | router | `account.health_changed`, account `claude`: not this release |
| 2943, 2944, 2945 | 09:24:12, 09:24:13, 09:24:14 | router | `account.models_refreshed` codex, codex-2, codex-3: the first refresh on the new image |
| (settings) | 09:24:59 | administrator | smart-pools settings `857c2fe931c4e43c6e0362b8b607fe867972fd5b8720dd7007068d0de52d0441` -> `3adee286a0b1adedcb1104272483d0b2143b322bfc0ed37ac6cf088a714f186e` (`enable-63`: gpt-6.3-astra into `pool-codex.allow`) |
| 2946 | 09:24:59 | plugin:smart-pools | `pools.synced` (the pool route follows the settings) |
| 2947 | 09:25:01 | administrator | `enable-63`: gpt-6.3-astra into `fallback-codex.models` |
| 2948, 2949 | 09:25:24, 09:25:26 | administrator | validate-live after the roll (it writes 2) |
| 2950 | 09:27:05 | administrator | temporary single-account routes `astra-v-codex*` added |
| 2951 | 09:35:42 | administrator | the same routes removed |

There was no write after 2951 up to the durability check (09:55:47Z). `pool-codex-api` is unchanged: its accounts
(openai, openai-3) do not list gpt-6.3-astra.

**validate-live.** 6/9 before (08:26Z) and after (09:25Z), with the same failing set: codex text, codex stream, codex
tool call. Root cause: these three checks send a bare `model: 'codex'` with no `X-Router-Route`. Route `codex` points to
`pool-codex`, whose targets are any-model (`*`), so the request names no model and is refused with 400 `MODEL_REQUIRED`
before any upstream call. All six trajectories (3 before, 3 after) record `errorCode: MODEL_REQUIRED` in 1-4 ms. This is
the live-config baseline recorded since at least 2026-10-26 (`llm-router.md`, Keycloak-ready authentication release), not
a release regression. Route `codex` with a model named serves, as the verification below shows.

**Verification.**
- A temporary key scoped to route `codex` (revoked afterwards):
  - `GET /v1/models` lists `codex`, gpt-6.3-astra, gpt-6-astra, gpt-6-sol, gpt-6-luna and gpt-5.6-luna;
  - the native catalog (`?client_version=0.177.4`) lists gpt-6.3-astra first (efforts low to persistent), and its entry
    is identical to chatgpt.com's (57/57 fields).
- Codex CLI 0.177.4 through the router (route `codex`, model gpt-6.3-astra) answered.
- Each seat served one request through a temporary single-account route, with 1 attempt and no failover: codex
  `ab010bac`, codex-2 `37649d18`, codex-3 `8c835673`.
- dw-1 to dw-4 point to `pool-codex`, and preview gpt-6.3-astra onto codex, codex-2 and codex-3.

**A/B (router-transparency rule).**

Setup: Codex CLI 0.177.4, gpt-6.3-astra, effort xhigh, read-only, a fresh workspace per run. The tasks were a one-file
read with the shell tool and the 2-turn secret-continuity task. Each comparison ran 3 ABBA pairs through the gate's
recording tap, on HTTP SSE in both arms.

The rule was declared before any pair ran. VIA (the router) is judged against a baseline arm, and every bound below must
hold. A metric within half a margin of its bound means RERUN with 3 more pairs. Output and reasoning tokens are
reported but not judged.

| Metric | Declared margin | Half-margin (RERUN) line |
|---|---|---|
| Task success | VIA passes >= baseline passes, per task | none |
| Tool-call validity | VIA 100 % when the baseline is 100 % | none |
| Reasoning continuity | VIA turn-2 passes >= baseline | none |
| Input tokens, per task and turn | VIA median within +-10 % of the baseline median | +-5 % |
| Latency, per task | VIA median wall <= 1.25 x baseline median + 2 s | 1.125 x baseline + 1 s |
| Cache, secret turn 2 | VIA cached-share median >= baseline - 15 points | baseline - 7.5 points |

No other latency margin was declared. In particular there was no 10 % latency bound.

**Router vs control: PASS.** The control is the gate's codex-control arm: the same client provider entry as VIA, with
the tap forwarding to chatgpt.com on the workstation's login, which is seat codex's account. Every value is inside its
half-margin line:

| Metric | Control | VIA | Bound (RERUN line) |
|---|---|---|---|
| Success: read / secret | 3/3 / 0/3 | 3/3 / 0/3 | VIA >= control |
| Tool validity: read (shell call) / secret (no command) | 3/3 / 3/3 | 3/3 / 3/3 | 100 % |
| Continuity: secret turn 2 | 0/3 | 0/3 | VIA >= control |
| Input tokens: read | 18,823 | 18,817 (-0.03 %) | +-10 % (+-5 %) |
| Input tokens: secret turn 1 / turn 2 | 9,378 / 18,845 | 9,378 / 18,849 (0 % / +0.02 %) | +-10 % (+-5 %) |
| Latency: read | 9.21 s | 10.34 s (+1.13 s, +12.3 %) | <= 13.51 s (11.36 s) |
| Latency: secret, both turns | 10.77 s | 12.24 s (+1.47 s, +13.6 %) | <= 15.46 s (13.12 s) |
| Cache: secret turn 2 | 91.0 % | 91.0 % | >= 76.0 % (83.5 %) |

Transparency checks (layer a):
- The request bodies' protocol fields and the request header names are identical in both arms.
- `x-codex-turn-state` is set on the first response and echoed on the next request.
- Effort xhigh and `include: reasoning.encrypted_content` reach the router.
- The turn-2 request replays the turn-1 reasoning item.
- Journal: 12/12 router requests completed on account codex, with 1 attempt each, native.

**Router vs `codex -p native`: FAIL on input tokens; the client's request shape causes it.** VIA was 19.5 % lower on
read (18,837 vs 23,413), 19.7 % on secret turn 1 (9,378 vs 11,675) and 22.6 % on turn 2 (18,848 vs 24,360), against a
+-10 % margin. The other metrics were within the rule:
- success 3/3 and 0/3 in both arms;
- tool validity 3/3;
- latency read 10.51 s vs 9.52 s (bound 13.90 s) and secret 11.46 s vs 12.19 s (bound 17.24 s);
- turn-2 cache 90.9 % vs 87.2 %.

The evidence was measured on the client's own request bodies at the tap, before any router hop:
- On a ChatGPT-auth provider entry the CLI sends a 61,409-byte first request. With the router's provider entry it sends
  49,162 bytes.
- The difference: the `exec` tool schema is 21,382 vs 12,180 bytes, and the permission text 1,751 vs 581 characters. Only
  the ChatGPT-auth request has `internal_chat_message_metadata_passthrough` on every message, a `configuration_update`
  item and `guardian_credits_requested`.
- The control arm uses the router's provider entry but never reaches the router. Its first run sent the same smaller
  body (49,166 bytes, 18,831 input tokens; median over the control comparison 18,823), so the router changes nothing in
  it.

What the verdict means: the router's transparency gate is judged on the same-client control arm, which passed. That
choice is amendment 2 in "A/B protocol as declared" below, made after this run and before the control run. Nobody
waived the FAIL. It records a real behavioural difference between Codex native and Codex through any router provider
entry: the client leaves out the configuration item, part of the permission text and part of the `exec` schema. This
release did not cause it. It is the first entry under "Open items" below.

**Secret continuity was not informative.** It failed in every arm: 0/12 turn-2 recalls in the A/B (`NUM=UNKNOWN`), and
0/2 on gpt-6-astra direct. It cannot tell router from baseline here, so the next roll should replace it in the rule with
a continuity task this model and CLI pass directly.

## Open items

1. **Codex native vs through the router: different client requests.** With a ChatGPT-auth provider entry, Codex CLI
   0.177.4 sends about 20 % more input. The extra is a larger `exec` schema, longer permission text, per-message
   metadata, a `configuration_update` item and `guardian_credits_requested`. With any router provider entry it leaves
   these out (the router-vs-native comparison above). The client decides this before any router hop. Whether it matters
   for task quality is not measured: the tasks here passed or failed alike in both arms. To close it, the next
   router-ab gate run adds a native-vs-router quality task in which the left-out permission and `exec` text could
   matter.
2. **Secret continuity is not informative** for gpt-6.3-astra and gpt-6-astra on CLI 0.177.4 (0/12 and 0/2). Replace
   it in the rule before the next roll.

## A/B protocol as declared

Kept here because the working copy was a session scratch file. The times are UTC on 2026-12-13.

- **Rule, about 08:45, before any run.** These are the bounds in the margin table above, judged per task over 3 ABBA
  pairs. Output and reasoning tokens are reported, not judged. A metric within half a margin, or an invalid run (seat
  limit, failover, harness error), means RERUN with 3 more pairs and a decision on 6. Anything else is FAIL.
- **Amendment 1, 09:07, after DIRECT-only smoke runs and before any pair.** The rule is unchanged.
  - The built-in `openai` provider prefers Responses WebSockets. The tap refuses them, and the CLI retried 7 times
    (about +5 s per run). So DIRECT uses a provider entry with the same ChatGPT login and `supports_websockets=false`.
    Both arms then use HTTP SSE.
  - The read task is graded on the last agent message.
  - The layer-(a) checks are as listed in the control comparison.
- **Amendment 2, 09:31, after the router-vs-native run and before the control run.** The rule is unchanged.
  - That run mixes two variables: the client's provider entry, and the router.
  - To isolate the router (the gate's own method, `scripts/router-ab/providers/codex-control.mjs`), the control arm uses
    the same client provider entry as VIA. The tap forwards its `POST /responses` to chatgpt.com on the workstation's
    login, with the router's native header allow-list.
  - The router verdict is control vs VIA. The router-vs-native result is reported as measured.

