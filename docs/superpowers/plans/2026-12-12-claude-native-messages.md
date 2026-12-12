# Claude over native Messages: implementation plan (revision 2, after codex round 1)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax for
> tracking.

**Goal:** pi-web's Claude models, Relay's Pi profile and the router's Claude routes use the router's native
Messages path with history, thinking and caching preserved. pi-web also gains pinned subagent, plan and todo
packages.

**Architecture:** four workstreams in three repos, in this order.

| Workstream | Repo | Change |
|---|---|---|
| W1 | Relay | A one-function fix, qualified on its own (Ruling R10). |
| W2 | ailab | pi-web configuration plus a mounted Pi extension, on `pool-claude` with conversation placement. Placement is an existing pool setting, so no router code change is needed (R6). |
| W4 | ailab | Pinned Pi packages, with their restrictions applied before first use. |
| W3 | llm-router | Typed, off-by-default capabilities in new modules, leaving every Codex code path untouched (R1 to R5). It is rolled out in gated steps. |

W3 starts in parallel with W2. Its rollout comes last.

**Tech stack:**
- Pi 1.10.0 extension API (ESM JavaScript);
- Node 22 and Python unittest (ailab, run in Docker);
- TypeScript, zod and vitest (llm-router and Relay, run in Docker);
- Kustomize and Flux.

**Spec:** `docs/superpowers/specs/2026-12-12-claude-native-messages-design.md`, revision 2.

## Rulings from codex round 1 (each with its cost if wrong)

- **R1. Messages-native routes are a separate typed route field, `anthropicMessages: true`, not a new value
  of `native`.**
  - Why: `native` has Codex-only meaning at about 15 sites (codex finding 3). For example,
    `api-openai/index.ts:411–416` rejects any non-Codex `native` value, `:148` makes any defined value
    override the legacy Codex list, and `:938` changes Responses adaptation.
  - Cost if wrong: two declarations to learn instead of one. It does not touch Codex.
- **R2. Provider settings and pool settings change through the admin config API, as they are managed today
  (`source: plugin`, stored in the database). They do not go through `ROUTER_PLUGIN_CONFIG`.**
  - Why: a deployment entry *replaces* the plugin's whole configuration (`kernel/index.ts:94`), so a
    one-key `provider-claude` override would reset `transport` to `print` (codex finding 1, verified).
  - Each change is a recorded, idempotent script with a dry run:
    `scripts/llm-router/claude-native-config.py`.
  - Only the new guard plugin's own list goes into `ROUTER_PLUGIN_CONFIG`; that is the plugin's entire
    configuration.
  - Cost if wrong: the provider and pool settings stay editable in the console (they already are).
- **R3. The guard is a new required plugin, `messages-native-routes`, with its own config slice.
  `codex-cli-routes` is not generalized.**
  - Why: generalizing it would put the live Codex guard at regression risk. The duplication is a lifecycle
    of about 20 lines. Shared pure helpers go into `packages/modules/native-route-rules` only if both
    plugins need them.
  - Semantics: it prevents regressions, like the Codex guard. A listed route that is declared cannot lose
    the declaration, gain a non-native target or gain a fallback. A listed route that is absent or
    undeclared logs one warning at start and is not held, so it can never wedge the router at start-up.
  - Cost if wrong: one more required plugin.
- **R4. Client-hint drops live in a new module, `modules/messages-hints`.**
  - It is evaluated during routing eligibility, using the leased provider support, and applied per attempt
    to a clone of the request.
  - The strictness of ordinary Messages controls (`compat.ts:171`) and account drops are unchanged.
  - Disclosure follows the existing documented contract: response headers describe the first attempt, and
    every attempt is in the journal (`api-openai/index.ts:563–566`).
  - On a declared `anthropicMessages` route every target is a Claude Code seat, so every attempt drops the
    same hints.
  - Cost if wrong: a mixed route (API account plus seat) could disclose only the first attempt's drops.
    That route shape cannot be declared native.
- **R5. The four-breakpoint budget is enforced in the gate, where the final upstream body is composed
  (`messages-gate.ts`).**
  - If the CLI's system and tool hints plus the client's message and `tool_result` hints exceed 4, the gate
    removes the client's *oldest* message-level hints until the total is 4.
  - The journal records `messages_cache_breakpoints_trimmed:<n>`.
  - Cost if wrong: slightly less caching on requests that were already over the limit, and would otherwise
    fail upstream.
- **R6. pi-web uses `X-Router-Route: pool-claude` from the start.** `pool-claude` gains
  `placement: "conversation"`, `timeoutMs: 300000` and `idleTimeoutMs: 600000`, existing pool settings
  pool-codex already uses, through the R2 script, before the pi-web PR merges.
  - The placement contract (not "one seat, always"): one seat per conversation, with spill to another seat
    when the seat is busy or removed.
  - Cost if wrong: `pool-claude`'s existing caller becomes sticky per conversation. It sends no
    conversation key, so its routing does not change.
- **R7. Seeded `extensions` and `packages` entries have a managed lifecycle.** The seed records what it
  wrote in `~/.pi/agent/pi-web-seed-state.json`.
  - On boot, an entry the seed wrote and the owner has not changed is upgraded, or removed if the defaults
    dropped it.
  - An entry the owner added or changed stays theirs.
  - Cost if wrong: an owner edit that happens to equal the seeded value is treated as managed.
- **R8. The router keeps refusing `thinking`; the extension deletes it.**
  - T6 must prove that Pi 1.10's compaction and summary requests also pass through the extension's hooks.
  - If they do not, the extension wraps the provider's `streamSimple`, as Relay's `effortStream` does
    (`relay/packages/pi-policy/effort.ts:53–75`), before the pi-web PR merges.
- **R9. The 2 MiB `/v1/messages` ingress limit (`kernel/http.ts:453`) is documented and given a boundary
  test, but not raised.** 200,000 tokens of text are about 0.8 MB.
- **R10. Relay W1 ships independently.**
  - Relay's pinned Pi 1.1.0 adds exactly one message-level hint, to the last user block
    (`pi-ai@1.1.0 dist/api/anthropic-messages.js:1176–1196`).
  - That is the same shape as the 2026-12-12 live 5-turn success: one client message hint plus the CLI's
    system hints.
  - R5 is defense in depth for other clients.

## Rulings from codex round 2 (verdict: proceed with changes; the review cap is reached, so these are final)

Codex marked round-1 findings 1–4, 7, 8, 12, 14 and 17 resolved, and 5, 6, 9, 10, 11, 13, 15 and 16
partially resolved. Each ruling below closes a partial or a new finding (numbers 18–27).

- **R11. Discovery stays effective (finding 18).** `/v1/routes` reports `anthropicMessages: true` only when the
  route is declared AND today's checks pass: ingress active, eligible targets, native support. The
  declaration is a requirement and never replaces the check. T14 tests these cases: ingress disabled, a
  transport change, and a pointer route. Cost if wrong: clients see a route as native while it would refuse.
- **R12. Plugin settings live in `plugins.yml` (finding 19).** `source: plugin` settings are written to the
  composition file, not SQLite. T18 stages the database, `plugins.yml` and the effective deployment overrides
  together, without credentials. T19's script is the reproducible settings migration. Cost if wrong: staging
  would run a different provider and pool setup than production.
- **R13. Every forward operation has a reverse (finding 20).** T19 provides `unplace` (removes `placement`,
  `timeoutMs` and `idleTimeoutMs` from pool-claude, which were absent before R6), `undeclare`, and
  `client-hints remove` (deletes the key; an older router refuses it). Each runs as one If-Match PATCH, keeps
  all other keys and waits for the pool sync. T18 rehearses the exact commands in the reverse order: remove
  the keys, then revert the image. Cost if wrong: a rollback the old image cannot load.
- **R14. The guard never blocks unrelated writes (finding 21).** The declaration validator rejects only a new
  declaration, or a changed target list, whose providers cannot serve Messages. An unchanged declared route
  whose provider is unavailable (disabled, not yet registered, in an outage) passes. This matches today's
  Codex rule. Tests: startup order, provider disabled, an unrelated Codex edit, and recovery. Cost if wrong:
  every configuration write is frozen while Claude is down.
- **R15. Breakpoint overflow policy (findings 22 and 23).** The gate counts `cache_control` only at the
  protocol locations of the request it actually sends: the CLI's system blocks, the client's tools, and
  message and tool-result content blocks. It never counts tool input or signed content.
  - **Overflow with removable hints:** trimming happens only when `clientHints: drop`; with `refuse`, the
    request is refused as `UNSUPPORTED_SEAT_REQUEST` (cache breakpoints).
  - **Overflow from non-removable hints alone:** refused.
  - **Journal:** the gate reports trims through a typed callback (`onAdjust(marker)`) from the gate to the
    adapter to the provider to the inference recorder, attached to the attempt. Disclosure for gate trims is
    journal-only.
  - **Retry:** the gate works on its own clone, so a retry to an API target gets the original request. T12
    tests this.
- **R16. Placement qualification (finding 9).** T6 also checks: two concurrent conversations, spill when a
  seat is busy, and resume after a pod restart. T6's dependency is T19 (the R6 placement step); there is no
  T21.
- **R17. Compaction inside pi-web (finding 10).** T6 runs `/compact` and an automatic compaction through
  pi-web's own process, then checks the router journal: both calls go to pool-claude, with no refusal and no
  `thinking`. Summaries on another model or provider must not pick up the extension; the provider check in
  the extension covers that, and T3 tests it.
- **R18. Seed recovery and rollback (findings 11 and 24).**
  - **Write order:** models.json, then the state file with `pending` (the new managed lists), then
    settings.json, then the final state file.
  - **Recovery:** a boot that finds `pending` treats the union of `lists` and `pending` as managed and infers
    no owner removals on that boot.
  - **Validation:** the state file is checked (version 1, lists are lists) before anything is written.
  - **Rollback:** first deploy this seeder with the extension and packages removed from the defaults (it
    cleans up its own entries), then revert. The old seeder never removes them, and a leftover extension path
    would point at a mount that no longer exists.
  - T4 tests a crash at each publication boundary.
- **R19. Packages delivery (findings 16, 25 and 26).**
  - T10 adds `seed/subagent.config.json` to the ConfigMap file list and the manifest tests.
  - `subagents.agentOverrides` is merged per agent: a managed `disabled: true` entry is added where the owner
    has none for that agent, and an owner entry wins.
  - `globalConcurrencyLimit` bounds one run or workflow, not the pod. The real bound is
    `maxActiveAsyncRunsPerSession` × open sessions. The runbook states this, and T9 measures it against the
    seat pool (8 running).
- **R20. Foreground children need the extension too (finding 27).** pi-subagents 0.90.0 loads ambient
  extensions only for runner-hosted (background) children. T9 configures the router extension through the
  package's required-child-extension setting. If no such setting exists, T9 restricts children to the
  background runner. Foreground and background children are qualified separately: normalization, provider,
  and a distinct `thread-id` each.
- **R21. The native 413 (finding 15).** T13 includes the kernel change: Fastify's body-limit error on
  `/v1/messages` becomes an Anthropic `request_too_large` error envelope. The fix the error suggests is to
  start a new session or compact.

## Global Constraints

**Process**
- No AI attribution.
- Use Gitea, never `gh`. Bot merges only; nothing is self-merged.
- Codex reviews every implementation before it is reported done.

**Secrets**
- Never print a key, token or credential.
- Journal reads print shape and counts only.

**Validation and test environment**
- Short tests first (about 15 minutes, about 2 samples per arm).
- Tests run in Docker (`scratchpad/compose.tests.yaml`).
- Router changes need an A/B, direct versus through the router.

**Router**
- New behaviour is off by default.
- Each module owns its config slice and its contracts in `packages/contracts`.
- `pnpm verify` and `pnpm check:architecture` must pass, except for the one known finding in
  `packages/modules/inference/index.ts`.

**Rollout gate:** every router-restarting PR (image pin, `ROUTER_PLUGIN_CONFIG`) carries `no-automerge`, a
message to the owner, and pre/post checks with abort criteria (T20). This applies to each one, not only the
first.

**Fixed values**

| What | Value |
|---|---|
| Extension path in the pod | `/etc/pi-web/extensions/router-claude-messages.js` |
| Wrapper path in the pod | `/etc/pi-web/bin/pi` |
| Package pins | `npm:pi-subagents@0.90.0`, `npm:@narumitw/pi-plan-mode@0.66.0`, `npm:@juicesharp/rpiv-todo@2.16.0` |
| Hint wire names | `anthropic-beta`, `system.cache_control`, `tools.cache_control` |
| Router setting: client hints | `provider-claude.clientHints`: `refuse` (default) or `drop` |
| Route field | `anthropicMessages: true` |
| Guard setting | `messages-native-routes.required`: `string[]` |
| New error codes | `MESSAGES_NATIVE_ROUTE_INVALID`, `MESSAGES_NATIVE_REQUIRED` |
| Journal markers | `messages_hint:<wire>:dropped`, `messages_cache_breakpoints_trimmed:<n>` |

**Facts already verified, from the T9 package source review on 2026-12-12**
- None of the three packages has an install script or telemetry.
- `pi-plan-mode` and `rpiv-todo`, and their dependencies, make no network calls and start no processes.
  `rpiv-i18n` is optional.
- `pi-subagents` uses `child_process` for git worktrees, its detached Node runner and external runners. It
  bundles six external-runner agents: `claude-code`, `claude-code-writer`, `codex-exec`,
  `codex-exec-writer`, `cursor-agent` and `cursor-agent-writer`.
- `pi-subagents` can share a session to a GitHub Gist (off by default) and has `external-machines` (SSH).
- Its configuration lives in two places:
  - `~/.pi/agent/extensions/subagent/config.json`: `disabledFeatures`, `globalConcurrencyLimit`,
    `maxActiveAsyncRunsPerSession`;
  - `settings.json` `subagents.agentOverrides.<name>.disabled`.

## Review Focus

1. **Compaction and summary requests skipping the extension** (R8). Through pi-web, `/compact` and
   automatic compaction must not be refused because of `thinking`, the beta header or a system cache hint.
   T6 tests this.
2. **Owner edits during seed upgrades** (R7): managed upgrade, managed removal, owner override, owner
   addition, and an extension path left behind after a rollback. T4 tests this.
3. **A failed seat attempt changing the request sent to the next target** (R4). A failed seat attempt
   followed by an API-account attempt must send the client's original hints to the API account. T11 tests
   this.
4. **A route marked Messages-native changing Codex behaviour** (R1). A route with `anthropicMessages: true`
   must answer `/v1/responses` exactly as before, and Codex `native` validation must be unchanged. T14 tests
   this.
5. **Subagent children skipping the extension or the router**. A pi-subagents child on `llm-router-claude`
   must load the extension (its requests succeed and carry its own `thread-id`), and no external runner may
   be listed. T9 tests this.

---

## W1: Relay (worktree `scratchpad/wt-relay`, branch `fix/pi-policy-keep-message-cache-hints`)

### Task 1: Keep message-level cache hints

**Files:**
- Modify: `packages/pi-policy/effort.ts`
- Modify: `packages/pi-policy/main.ts` (the comment)
- Test: `tests/pi-effort.test.ts`

- [ ] **Step 1: Write the failing test.** `it("clearMessagesCache keeps message-level hints and strips system and tool hints")`
  uses a fixture with:
  - a system hint;
  - a hint on the last of two tools;
  - a hint on a user text block;
  - a hint on a `tool_result` text block;
  - a `tool_use` input containing a `cache_control` key.

  Assert that the system and tool hints are gone, the two message-level hints are still
  `{type:"ephemeral"}`, the `tool_use` input is deep-equal and the input object is not mutated.
- [ ] **Step 2: Run it.** `FILES=tests/pi-effort.test.ts docker compose -f compose.tests.yaml run --rm relay`.
  Expected: FAIL.
- [ ] **Step 3: Implement.** Keep only the `system` and `tools` clearing. Rewrite the `main.ts` comment with
  the R10 evidence.
- [ ] **Step 4: Run the test file.** Expected: 24 passed. Then run the whole pi-policy and pi-launcher test
  set.
- [ ] **Step 5:** Commit, open the PR with the R10 evidence in its body, get a codex review, and wait for the
  bot merge.

### Task 2: Release and pin

- [ ] **Step 1:** Open the version-bump PR. First find the current file list, which may differ from the
  7-file note in memory: `git log -p` of the last "release: prepare" commit.
- [ ] **Step 2:** Tag, create the release object and watch the run.
- [ ] **Step 3:** Open the ailab pin PR on the pattern of #2299, labelled `no-automerge`, and report it.

## W2: pi-web on native Messages (ailab worktree `scratchpad/wt-claude-native`)

### Task 3: The extension

**Files:**
- Create: `kubernetes/apps/apps/pi-web/seed/extensions/router-claude-messages.js`
- Create: `scripts/tests/pi_web_extension_harness.mjs`
- Test: `scripts/tests/test_pi_web_extension.py`

**Interfaces:** Produces:
- `routerMessagesPayload(payload): object`, pure: deletes `betas`, `thinking` and `metadata`; strips
  `cache_control` from `system[]` and `tools[]`; keeps message and `tool_result` hints; leaves every other
  key unchanged.
- `routerMessagesHeaders(headers, sessionId): void`: sets `anthropic-beta` to `null`, and `thread-id` when
  there is a session id.
- `default (pi)`: registers both hooks, gated on `ctx.model?.provider === "llm-router-claude"`.

- [ ] **Step 1: Write the failing tests.**
  - `test_strips_system_and_tool_hints_keeps_message_hints`
  - `test_deletes_betas_thinking_metadata_only`
  - `test_input_not_mutated`
  - `test_headers_drop_beta_and_set_thread_id`
  - `test_no_session_id_sets_no_thread_id`
  - `test_other_provider_untouched`
- [ ] **Step 2: Run them** with `TESTS=scripts.tests.test_pi_web_extension` in the `ailab` service.
  Expected: FAIL.
- [ ] **Step 3: Implement.** If T6 finds that summaries bypass the hooks, extend this task test-first with a
  `streamSimple` wrapper (R8).
- [ ] **Step 4: Run them.** Expected: PASS. Then commit.

### Task 4: Managed seed lists

**Files:**
- Modify: `seed/seed-config.mjs`
- Test: `scripts/tests/test_pi_web_seed.py`

- [ ] **Step 1: Write the failing tests.**
  - `test_seeds_lists_into_fresh_settings`, which also writes the state file;
  - `test_managed_package_upgraded_when_defaults_bump`;
  - `test_managed_entry_removed_when_defaults_drop_it`;
  - `test_owner_changed_pin_is_kept`;
  - `test_owner_added_entry_is_kept`;
  - `test_no_duplicates`;
  - `test_object_form_matched_by_source`;
  - `test_non_array_list_stops_pod`;
  - `test_state_file_mode_0600`;
  - `test_extension_entry_removed_when_defaults_drop_it`, which covers the rollback path.

  Update the existing assertions at `test_pi_web_seed.py:191–193`: Claude is now `anthropic-messages` on the
  origin, not `/v1`.
- [ ] **Step 2: Run** the file. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** R7: npm sources are keyed by package name, other sources by the full spec.
  Update the header comment.
- [ ] **Step 4: Run** the whole file. Expected: PASS. Then commit.

### Task 5: Provider, route header, mounts and wrapper

**Files:**
- Modify: `seed/models.router.json`, `seed/settings.defaults.json`
- Modify: `deployment.yaml`, `kustomization.yaml`
- Create: `seed/bin/pi`
- Test: `scripts/tests/test_pi_web_manifests.py`. Update its exact ConfigMap file list at `:270–271`.

- [ ] **Step 1: Write the failing tests.**
  - `test_claude_provider_is_native_messages`: the origin `baseUrl`, the header
    `X-Router-Route: pool-claude`, the compat flags, `forceAdaptiveThinking`, text-only input, and haiku
    with `reasoning: false`.
  - `test_extension_and_wrapper_projected_read_only`, with the wrapper at mode 0555.
  - `test_path_starts_with_wrapper_dir_and_keeps_node`
  - `test_defaults_list_extension_path`
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Render with `kubectl kustomize` in Docker and check the projection.
- [ ] **Step 4: Run them.** Expected: PASS. Then commit.

### Task 6: Pre-merge checks in the pod against the live router (short)

Depends on T21's script having set the `pool-claude` placement.

- [ ] **Step 1:** Stage a throwaway agent dir under `/tmp` with Pi's real filenames. Rewrite its `extensions`
  entry to the staged path and assert the hook loaded (a marker header seen through the journal's route).
  Then run the 4-step tool task, with `medium` thinking, on sonnet and on opus.

  Expected:
  - correct answers;
  - signed thinking replayed;
  - `reasoningEffort` in the journal;
  - `thread-id` placement: one account per conversation in the journal.
- [ ] **Step 2:** Run `/compact` explicitly, and an automatic compaction forced by a small `contextWindow` in
  the staged models file.

  Expected: no refusals; the summary requests carry no `thinking`, beta header or system hint (the
  journal's `UNSUPPORTED_*` count is 0). If they fail, do R8's wrapper in T3, test-first, and rerun.
- [ ] **Step 3:** Run a 10-turn session and record the cache-read share per turn.
- [ ] **Step 4:** Check the wrapper in the real image:
  - `docker run` the pinned pi-web image with the wrapper mounted read-only, `--read-only`, and `pi --version`;
  - check that Pi's behaviour with a missing `extensions` path (the rollback case) is a warning, not a
    crash, and record it.
- [ ] **Step 5:** Clean `/tmp` and record the numbers for the PR.

### Task 7: ADR 0047 and runbook

- [ ] Write ADR `0047-pi-web-native-claude-messages-and-pi-packages.md` with the decisions, the rulings
  that affect ailab, the package threat model and the update policy. Re-check the ADR number on
  `gitea/main` and in the open PRs.
- [ ] Update `docs/runbooks/pi-web.md`:
  - the Claude path and placement contract;
  - the extension;
  - the seed lifecycle;
  - the packages;
  - diagnosing "Model backend unavailable";
  - the rollback order;
  - the owner's browser checks.

### Task 8: PR, review, deploy and A/B

- [ ] Open the PR and watch CI to green. Get a codex implementation review, fix findings test-first, and
  wait for the bot merge.
- [ ] After the roll:
  - the seed log and state file;
  - a Claude prompt through pi-web's API (port-forward, `Host: pi.chifor.me`);
  - the journal shows `protocol: messages` on `pool-claude`.
- [ ] Run the A/B:
  - arms: the current translated path, the native path through pi-web, and Claude Code directly;
  - 2 runs each of the 4-step task and the 2-file task;
  - judged against the declared non-inferiority rule.

## W4: Pi packages (ailab, a follow-up PR after T8)

### Task 9: Restrictions first, then the spike

- [ ] **Step 1:** Write the restrictions *before* any package executes:
  - `settings.json` `subagents.agentOverrides`: the six external-runner agents, plus `researcher` and
    `evidence-auditor` (they need `pi-web-access`), each with `disabled: true`;
  - `extensions/subagent/config.json`: `disabledFeatures: ["external-machines", "session-sharing"]`,
    `globalConcurrencyLimit: 4`, `maxActiveAsyncRunsPerSession: 2`.
- [ ] **Step 2:** In a throwaway agent dir in the pod, with those files, the pins and the staged extension,
  start Pi.

  Expected:
  - no load errors on 1.10.0;
  - `subagent({action:"list"})` shows no external-runner agent.
- [ ] **Step 3:** Run, on a sonnet parent:
  - a fan-out of 2 haiku children, each with its own `thread-id`, all through `llm-router-claude`, with no
    refusals;
  - `/plan` followed by approval;
  - a todo-tool call;
  - one cancellation of a running child.
- [ ] **Step 4:** Drop and report any package that fails or whose restrictions cannot be enforced.

### Task 10: Seed the packages and restrictions

**Files:**
- Modify: `seed/settings.defaults.json`
- Create: `seed/subagent.config.json`
- Modify: `seed/seed-config.mjs`, so the subagent config is a managed file under R7
- Modify: the tests

- [ ] **Step 1: Write the failing tests.**
  - `test_defaults_pin_packages_exactly`
  - `test_external_runner_agents_disabled`
  - `test_subagent_config_seeded_and_managed`
- [ ] **Step 2: Implement** until green.
- [ ] **Step 3:** Open the PR, get a codex review, and wait for the merge.
- [ ] **Step 4:** After the deploy, check through pi-web's API that `/api/plugins` lists the packages and that
  the T9 checks pass inside pi-web's process. Give the owner the browser checklist.

## W3: llm-router (repo cchifor/llm-router, worktree `scratchpad/wt-router`, branch `feat/claude-messages-native-routes`)

Each task runs red, then green, with `pnpm exec vitest run <file>` in Docker. The end of W3 runs
`pnpm verify` and `pnpm check:architecture`.

### Task 11: The `messages-hints` module (R4)

**Files:**
- Create: `packages/modules/messages-hints/index.ts`
- Modify: `packages/contracts/index.ts`
- Modify: `packages/plugins/provider-claude/index.ts` (a `clientHints` setting in its schema, default
  `refuse`, and `support.messagesDrops`)
- Modify: the routing eligibility module, `packages/modules/routing/index.ts`, around line 310
- Modify: the attempt adaptation in `packages/modules/inference/index.ts`, around lines 855–875
- Modify: the claude-sdk adapter, only so it reads the cleaned request
- Test: `tests/messages-hints.test.ts`

**Interfaces:**
- `type MessagesHint = 'anthropic-beta' | 'system.cache_control' | 'tools.cache_control'`
- `ProviderSupport.messagesDrops?: readonly MessagesHint[]`
- `planMessagesHints(request, support, compat): { drop: MessagesHint[]; excludeReason?: string }`
- `applyMessagesHints(request, plan): InferenceRequest`, which returns a new object

**Tests:**
- With `drop`: served, and `x-router-ignored-params` lists the three wire names.
- The gate receives no system or tool hints, but keeps the message hints.
- With `refuse`: today's behaviour.
- A strict route gives a 400 `UNSUPPORTED_CAPABILITY` before streaming.
- An API-account target forwards everything.
- A seat attempt fails, then an API attempt runs: the API attempt receives the original hints (Review
  Focus 3).
- The journal has `messages_hint:<wire>:dropped`.
- Existing Messages control strictness is unchanged: the existing `tests/anthropic-messages.test.ts` passes.

### Task 12: The breakpoint budget in the gate (R5)

**Files:**
- Modify: `packages/adapters/claude-sdk/messages-gate.ts`
- Test: `tests/claude-messages-gate.test.ts`

**Tests:**
- A CLI system body with 2 hints plus 4 client message and `tool_result` hints: the upstream body has
  exactly 4 hints, and the client's newest 2 are kept.
- With 4 or fewer hints, the body is unchanged.
- Tool-definition hints count toward the 4.
- The journal marker is recorded.

### Task 13: Clear refusals and the 2 MiB boundary (R9)

**Files:**
- Modify: `packages/adapters/protocol/anthropic.ts`
- Modify: `packages/plugins/api-anthropic/index.ts`
- Test: `tests/anthropic-messages-errors.test.ts`

**Tests:**
- An unknown top-level key gives a 400 naming the key paths only, with no values.
- A reviewed-code refusal before any output gives an SSE `invalid_request_error` with the router's message.
  The reviewed codes are `UNSUPPORTED_SEAT_REQUEST`, `UNSUPPORTED_CAPABILITY`, `INVALID_REQUEST`,
  `MODEL_NOT_ENTITLED` and `UNSUPPORTED_MESSAGES_REQUEST`.
- An upstream error body is never echoed.
- A failure after output has started stays generic.
- A body just over 2 MiB gives a 413 with a native error envelope.

### Task 14: The `anthropicMessages` route declaration (R1)

**Files:**
- Modify: `packages/runtime/config.ts`, for the structural field only
- Create: a provider-aware validator, registered by T15's plugin from the first write
- Modify: `packages/plugins/smart-pools/pools.ts` and `tools.ts`, plus the sync code
- Modify: `packages/plugins/config-store/tools.ts`, for presentation and editing
- Modify: `packages/plugins/api-openai/index.ts`, where `/v1/routes` reports a declared route as
  `anthropicMessages: true` and keeps the inference for undeclared routes
- Test: `tests/messages-native-routes.test.ts`

**Tests:**
- A declared route with Claude `sdk-resume` targets is accepted.
- It is refused with `MESSAGES_NATIVE_ROUTE_INVALID` when it has a non-native target, a fallback, or a
  provider that is unavailable.
- A pool declaration is accepted for an all-Claude pool and refused for a mixed pool. A real configuration
  write and the pool sync run with the full plugin catalog.
- A declared route answers `/v1/responses` exactly as when undeclared.
- Codex `native` validation is unchanged: the existing `codex-native-required` tests pass.

### Task 15: The `messages-native-routes` guard plugin (R3)

**Files:**
- Create: `packages/plugins/messages-native-routes/index.ts`, with its own settings schema and metadata
- Modify: the catalog registration
- Test: `tests/messages-native-required.test.ts`

**Tests:**
- Removing the declaration, adding a non-native target or adding a fallback on a listed, declared route is
  refused with `MESSAGES_NATIVE_REQUIRED`.
- Unlisted routes are free.
- A listed route that is absent or undeclared gives a warning at start and is not held.
- Malformed settings fail the plugin's start with a clear error.
- The pool sync's first write is held.
- Pointers and deletion are covered.

### Task 16: Docs

**Files:**
- Modify: `skill.ts`, `README.md`, `docs/plugins.md`, `docs/guides/relay-messages.md`
- Test: `tests/agent-skill.test.ts`

The skill and guide document the Messages endpoint:
- `POST /v1/messages` at the origin, with `anthropic-version: 2023-06-01`;
- `GET /v1/routes` `anthropicMessages`;
- the `thread-id` header and the placement contract;
- echoing assistant content exactly;
- message hints accepted, with the budget of 4;
- the dropped and disclosed hints;
- the refused fields: images, temperature, forced `tool_choice`, `metadata`, an explicit `thinking`
  configuration;
- `output_config.effort`;
- the 2 MiB limit.

The skill still names no accounts, models or routes.

### Task 17: Router PR

- [ ] Run `pnpm verify` and `pnpm check:architecture` (only the known finding is allowed).
- [ ] Push, open the PR and watch CI. Get a codex review, explicitly of the module boundaries. Fix findings
  test-first, and wait for the bot merge.

### Task 18: Package and stage from the final state

- [ ] Package the merge commit on relay `packaging/router-claude-messages-<date>`, dispatch
  `deploy-images` and upload the archive.
- [ ] Staging on a `VACUUM INTO` copy without the secrets key:
  - start the new image;
  - apply the final state: `clientHints: drop` (script), `pool-claude` declared with placement (script),
    and the guard list in the deployment config;
  - restart and assert the effective settings and `/v1/routes`.
- [ ] Rehearse the rollback from that final state in reverse order: guard list, then the pool declaration,
  then `clientHints`, then the old image. Assert that Codex pools and Claude chat still validate and serve.
  Record the order in `docs/runbooks/llm-router.md`.

### Task 19: The admin-config script (R2), written with T6

**Files:**
- Create: `scripts/llm-router/claude-native-config.py` (ailab)
- Test: `scripts/tests/test_llm_router_claude_native_config.py`

The script defaults to a dry run. It is idempotent and reads the effective config first.

| Operation | Effect |
|---|---|
| `placement` | Gives `pool-claude` `placement`, `timeoutMs` and `idleTimeoutMs`. |
| `declare` | Gives `pool-claude` `anthropicMessages: true`. Refused before the router image supports it. |
| `client-hints drop\|refuse` | Sets `provider-claude.clientHints`, preserving every other key. |

Each operation verifies the result after it is applied. Tests use a stub API.

### Task 20: Gated rollout and A/B

Each step has pre-checks, post-checks and abort criteria:
- **Checks:** a 1-request smoke for each of the `pool-claude` chat caller pattern (fable), a dev-worker
  Codex native request, a reviewer-bot pattern and pi-web.
- **Abort:** any new failure class in the journal within 10 minutes, which triggers the rollback order.

- [ ] Run `placement` (before T6).
- [ ] Merge the image-pin PR (`no-automerge`; the owner merges after my message).
- [ ] Run `client-hints drop`, then `declare`, then verify the sync completed and the effective capabilities.
- [ ] Merge the guard-list PR, a `ROUTER_PLUGIN_CONFIG` change (`no-automerge`, after my message).
- [ ] Rerun the A/B through `pool-claude`. Check an unmodified-Pi fixture (all three droppable hints
  present; `thinking` and `metadata` not generated) is served with disclosure. Compare `key_f856495c9b0c`'s
  success rate over equal windows. Report.
