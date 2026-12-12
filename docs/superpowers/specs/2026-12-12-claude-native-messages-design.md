# Claude over the router's native Messages protocol: pi-web, Relay, llm-router and Pi packages

Status: approved by the owner 2026-12-12 ("Agreed with your recommendation. Go ahead, implement the plan").
Plan: `docs/superpowers/plans/2026-12-12-claude-native-messages.md`.

**Revision 2 (2026-12-12, after codex round 1).** The plan's rulings R1 to R10 are part of this design and supersede the text below where they differ:
- the Messages-native declaration is a separate route field, `anthropicMessages: true` (R1);
- provider and pool settings change through the admin config API, because a `ROUTER_PLUGIN_CONFIG` entry replaces a plugin's whole configuration (R2);
- the guard is its own plugin with its own config slice (R3);
- hint drops are their own module (R4);
- the gate enforces the 4-breakpoint budget (R5);
- pi-web uses `pool-claude` with conversation placement from the start (R6);
- seeded lists have a managed lifecycle (R7);
- compaction requests must pass through the extension (R8);
- the 2 MiB ingress limit is documented (R9);
- Relay ships independently (R10).

## Why

Multistep agent work (long tool loops, subagents) should behave the same on Claude as it does on Codex. On
Codex, Pi and the Codex CLI use the router's native pass-through: the full history goes back each turn,
reasoning is replayed, and 93–98% of input is cached (7-day journal, 2026-12-12). On Claude, pi-web uses the
router's OpenAI chat translation. Each turn starts a fresh Claude Code process, thinking is never replayed,
and Claude caching cannot be measured.

The router already has a native Claude Messages path: `POST /v1/messages` through Claude Code 2.1.283 and a
loopback gateway that restores the client's own messages, signed thinking and tools. The path is live and was
tested end to end on 2026-12-12.

| Run, Pi on the native path | Result |
|---|---|
| Pi with its default request options | Refused (`UNSUPPORTED_SEAT_REQUEST`). Pi sees only "Model backend unavailable". |
| Beta header and all cache hints removed | Correct. Only the CLI's 2,234-token prefix was cached; uncached input grew from 214 to 834 tokens per turn. |
| Beta header removed, message cache hints kept | Correct. 2 uncached tokens per turn and ~96% cache reads, the same level as Codex. The signed thinking block was replayed on every turn. |

## Goals

1. pi-web's Claude models use the native Messages path, with history, signed thinking and prompt caching
   carried across turns, and each conversation kept on one seat.
2. Relay's Pi profile keeps the message-level cache hints, so long Relay sessions stop re-sending their
   history uncached.
3. llm-router treats Claude routes the way it treats Codex routes:
   - a route can declare itself Messages-native;
   - a deployment can require that some routes stay native;
   - `pool-claude` keeps each conversation on one seat;
   - standard client defaults are dropped and disclosed instead of refused (the owner's decision 1a);
   - refusals are clear;
   - the agent skill documents `/v1/messages`.
4. pi-web gains subagents, workflows, plan mode and a todo list through pinned, source-reviewed Pi packages
   (the owner's decision 2a): `pi-subagents`, `@narumitw/pi-plan-mode` and `@juicesharp/rpiv-todo`.

## Non-goals

- Images on Claude seats: the CLI transport refuses them, and pi-web's Claude models stay text-only.
- Calling Anthropic's API with a seat's credentials, or imitating Claude Code. Seats are used only through
  Claude Code (standing rule).
- Warm Claude processes (`warmSessions`). They stay off; this is a separate decision.
- Changing the upstream pi-web image. Everything here is configuration, a mounted extension and packages that
  Pi installs itself.
- Third-party packages beyond the three approved ones. `pi-web-access`, `plannotator`, `context-mode`,
  `pi-mcp-adapter` and `pi-background-tasks` are excluded, with the reasons in the ADR.

## Anti-goals (a failure even if it "works")

- The router silently changes a request. Every dropped field is named in `x-router-ignored-params`, and
  strict routes keep refusing.
- A subagent package that goes around the router (its Claude Code, Codex or Cursor runners), reaches
  Anthropic directly, or sends data to a third party.
- Breaking existing `pool-claude` callers. In the last 14 days `key_f856495c9b0c` sent 1,342 fable and opus
  requests through it. They keep working with the same models.

## Constraints

**Standing rules**
- Router changes are architected:
  - a module map;
  - typed extension points in `packages/contracts`;
  - each module owns a config slice;
  - new behaviour is off by default;
  - journal markers.
- Router changes are A/B-validated, direct versus through the router, with short tests first (~15 min, about
  2 samples per arm).
- Codex reviews every plan and every implementation.
- PRs are merged by the reviewer bots; nothing is self-merged. The router and Relay pin PRs carry
  `no-automerge` for the owner.
- Every Relay feature is released. Relay releases need the Gitea release object, and the version bump touches
  7 files.
- Router packaging uses the relay `packaging/router-<name>-<date>` branch, the `deploy-images` workflow and a
  local Docker staging run on a `VACUUM INTO` copy without the secrets key.

**Environment**
- pi-web runs Pi 1.10.0 (image 0.22.2). Pi's `before_provider_headers` hook mutates headers (setting a key to
  `null` deletes it). `before_provider_request` returns a replacement payload.
- In pi-ai, `payload.betas` becomes the `anthropic-beta` header after the hook, so the extension deletes it
  from the payload.
- The event does not carry the model; `ctx.model` and `ctx.sessionManager.getSessionId()` do.
- Pi installs pinned `packages` from `settings.json` at startup, from npm. The pod already has egress to the
  internet on 443. Installs land in `~/.pi/agent/npm`, on the PVC.
- `pi` is not on the PATH in the image.

**Router**
- `MessagesBody` is a strict zod schema: an unknown top-level field (for example `thinking`) refuses the whole
  request with a generic 400.
- The CLI seat adapter (`packages/adapters/claude-sdk`) refuses:
  - the beta header;
  - `metadata`;
  - system and tool `cache_control`;
  - temperature;
  - forced `tool_choice`;
  - non-text content.
- The Messages stream flushes `: ok` before the attempt runs, so a refusal raised inside the attempt reaches
  the client as a generic `api_error`.
- The `/v1/routes` flag `anthropicMessages: true` is inferred from the targets. Only Codex has a route-level
  `native` declaration (`'codex-responses'`), and only Codex has a guard (`codexNativeRequired` plus the
  required `codex-cli-routes` plugin).
- The live `pool-claude` is already in model mode (`claude: '*'`), but it has no placement and no `native`.

## Approaches

Decision 1: how standard client defaults get through.
- **1a, chosen:** the router drops and discloses the beta header and the system and tool cache hints on
  Claude Code seats. Claude Code sets its own betas and caches its own system prompt. This is a per-provider
  capability, off by default, turned on by deployment config. Any Messages client then works without a shim.
  The pi-web extension stays for the session id, for `thinking` and as a safety net.
- **1b, not chosen:** keep refusing, and give every client a shim.

Decision 2: which packages.
- **2a, chosen:** `pi-subagents` (nicobailon), `@narumitw/pi-plan-mode` and `@juicesharp/rpiv-todo`.
- **2b, not chosen:** as 2a, plus web search through `pi-web-access`.
- **2c, not chosen:** as 2a, with tintinweb's subagents instead of nicobailon's.

Where the client shim lives (my call):
- The extension is a file in this repo.
- It is mounted read-only into the pod and listed in `settings.json` `extensions` by the seed.
- It is not copied into `~/.pi/agent/extensions`, where the agent could edit it.

## Design

### W1 Relay (cchifor/relay)

- `clearMessagesCache` (`packages/pi-policy/effort.ts`) strips `cache_control` from `system` and `tools`
  only. Message blocks and `tool_result` content keep their hints.
- The comment in `main.ts` says why: the router accepts message-level hints on CLI seats, and dropping them
  made every turn re-send the history uncached.
- A test in `tests/pi-effort.test.ts` checks that system and tool hints are removed, message hints are kept,
  and tool input is never touched.
- Release as a patch, then the ailab pin.

### W2 pi-web on native Messages (ailab)

**`seed/extensions/router-claude-messages.js`** is an ESM Pi extension. It only acts when `ctx.model?.provider
=== "llm-router-claude"`. It exports the pure function `routerMessagesPayload(payload)` for tests.
- In `before_provider_headers`:
  - set `anthropic-beta` to `null`;
  - set `thread-id` to the Pi session id, which the router uses for `placement: conversation`.
- In `before_provider_request`, return a copy of the payload with:
  - `betas` deleted;
  - `thinking` deleted (the router takes effort only through `output_config.effort`; see W3 for why it is
    not dropped there);
  - top-level `metadata` deleted;
  - `cache_control` removed from `system` blocks and `tools`;
  - message and `tool_result` hints kept;
  - every other field unchanged.

**`seed/models.router.json`**, provider `llm-router-claude`:
- `api: "anthropic-messages"`, with `baseUrl: "https://router.chifor.me"` (the origin, because the SDK
  appends `/v1/messages`).
- The compat flags as in Relay: no eager tool streaming, no long cache retention, no tool cache control, no
  temperature, no strict tools, no session-affinity headers. Plus `forceAdaptiveThinking: true`, so Pi sends
  `output_config.effort`.
- Models, all text-only:

  | Model | `reasoning` | `thinkingLevelMap` |
  |---|---|---|
  | opus, sonnet, fable | true | `off: null`, `minimal: "low"` |
  | haiku | false (the router has no effort levels for haiku) | — |

- From the start, the provider sends the header `X-Router-Route: pool-claude`. `pool-claude` gains `placement: conversation` through the admin config API first (R6). Placement keeps a conversation on one seat and spills to another seat when that seat is busy or removed.

**`seed/seed-config.mjs`** gains two list keys, `extensions` and `packages`:
- each seeded entry is added where absent;
- `packages` are matched by package name, ignoring the version; `extensions` by path;
- owner entries and owner pins are never removed or changed.

**`deployment.yaml`**:
- mounts the seed ConfigMap's extension file read-only at `/etc/pi-web/extensions/router-claude-messages.js`;
- mounts a `pi` wrapper at `/etc/pi-web/bin/pi` (mode 0555) and puts `/etc/pi-web/bin` first on `PATH`,
  because subagent packages may start `pi`.

**Docs:** ADR 0047, "pi-web: Claude over native Messages; third-party Pi packages", and updates to
`docs/runbooks/pi-web.md`.

### W3 llm-router (cchifor/llm-router)

**Module map** (the dependencies point downward; no cycles):

| Module | Responsibility | Interface |
|---|---|---|
| `packages/contracts` | Types | `MessagesHint = 'anthropic-beta' \| 'system.cache_control' \| 'tools.cache_control'`. `ProviderSupport.messagesDrops?: MessagesHint[]`. Route `native` gains `'anthropic-messages'`. |
| `plugins/provider-claude` | Declares the capability | New setting `clientHints: 'refuse' \| 'drop'`, default `refuse`. With `drop` (and `sdk-resume`), `support.messagesDrops` lists all three hints. |
| `modules/compat` | Plans and applies drops | `planMessagesHints(request, support, compat): ControlPlan[]` puts an entry in `ignored` for each droppable hint present. A strict route excludes the target instead (`parameter_unsupported:<wire>`). `adaptRequest` strips the planned hints from the request's native body and header copy. |
| `adapters/claude-sdk` | Unchanged policy | Its refusals stay as defense in depth. It now only sees cleaned requests when the plan dropped hints. |
| `plugins/api-anthropic` | Clear refusals | `parseMessages` names the offending top-level keys and paths (never values) in the 400. A router-authored refusal raised before any output is streamed as `invalid_request_error` with the router's message; it comes from a reviewed code list. Everything else stays generic. |
| `runtime/config` | Route declaration | `native` accepts `'anthropic-messages'`. A validator refuses such a route unless every target's provider supports native `anthropic-messages` with the `tools` and `maxOutputTokens` capabilities, and the route has no `fallbackAliases`. The declaration must not change `/v1/responses` handling. |
| `plugins/smart-pools` | Pool declaration | Pool `native` accepts `['anthropic-messages']`, for all-Claude pools without fallbacks only. It is synced to the route. |
| `plugins/messages-native-routes` (new, required) | Guard | Mirrors `codex-cli-routes`. It reads the api-anthropic setting `messagesNativeRequired: string[]` (deployment config, read-only) and holds it from the first configuration write. |
| `plugins/api-keys/skill.ts`, README, `docs/guides/relay-messages.md` | Docs | The skill gains a "Claude's Messages API" section. The guide's status becomes "deployed, live-tested 2026-12-12". |

**Journal markers:**
- compat `changes` gets `messages_hint:<wire>:dropped`;
- the route validator's error code is `MESSAGES_NATIVE_ROUTE_INVALID`;
- the guard's error code is `MESSAGES_NATIVE_REQUIRED`.

**Why `thinking` is not dropped here:** dropping an explicit thinking configuration would change what the
client asked for, so it stays a clear refusal. It is named in the 400 by the improved parse error, and the
client shim handles it.

**Deployment** (ailab `kubernetes/apps/**/llm-router`):
- the image pin;
- `ROUTER_PLUGIN_CONFIG` gains `provider-claude.clientHints: "drop"`;
- live `pool-claude` gains `native: ["anthropic-messages"]`, `placement: "conversation"`, `timeoutMs: 300000`
  and `idleTimeoutMs: 600000` (as pool-codex has), through the admin API and recorded in the runbook;
- then `api-anthropic.messagesNativeRequired: ["pool-claude"]`.

### W4 Pi packages (ailab)

- `settings.defaults.json` `packages` lists the exact pins after source review:
  `npm:pi-subagents@0.90.0`, `npm:@narumitw/pi-plan-mode@0.66.0` and `npm:@juicesharp/rpiv-todo@2.16.0`.
  The versions are those current on 2026-12-12; the spike confirms them against Pi 1.10.0.
- `pi-subagents` gets its external runners turned off and its concurrency capped at 4, so parallel subagents
  stay within the seats' capacity. The config location comes from the spike.
- A package that does not load in Pi 1.10, or whose tools do not work through pi-web's API, is dropped and
  reported, not patched.
- Updates are manual PRs after a source re-read; there is no Renovate automerge for these.

## Validation

**W2 A/B**, short, the 4-step tool task from 2026-12-12 plus a 2-file variant, 2 runs per arm:
- the current translated path;
- the native path, through pi-web's own process;
- Claude Code directly as the baseline.

Measured: task success, tool-call validity, thinking replay, uncached input per turn, cache-read share and
latency.

Non-inferiority rule, declared in advance: the native path succeeds whenever the translated path does, and
cache reads are at least 80% from turn 2.

**W3:**
- vitest covering every module above, plus Docker staging;
- after the roll, the same A/B through `pool-claude`;
- a check that `pool-claude`'s existing callers still succeed: success-rate deltas from the journal for
  `key_f856495c9b0c`.

**W4:** a subagent fan-out of 2 children through the router, a `/plan` turn and a todo-tool call, driven
through pi-web's HTTP API. Then the owner's browser check.

## Left to the builder

- The exact zod issue-to-message format.
- The pi-subagents config keys.
- How the A/B driver talks to pi-web's API (port-forward with `Host: pi.chifor.me`).
- The Relay patch version number.
