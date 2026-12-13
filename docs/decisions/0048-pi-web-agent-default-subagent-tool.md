# ADR 0048: pi-web's `Agent` is the default subagent tool; pi-subagents loads on request, hardened

**Status:** ACCEPTED (2026-12-13), owner-directed: option D′ of the 2026-12-13 analysis of pi-web's two subagent tools,
with `Agent` concurrency 2 per parent. **Amends ADR 0047 decision 6 ("Pinned Pi packages", decision 2a):** pi-subagents
stays installed, but it is no longer the tool every session declares. Operations: `docs/runbooks/pi-web.md`,
"Subagents".

**Related:** ADR 0046 (pi-web), ADR 0047 (native Claude Messages, the Pi packages and their restrictions).

## Context

pi-web 0.22.2 has a built-in subagent tool, `Agent`, registered by a hidden extension only while
`~/.pi/agent/agents/settings.json` says `builtInEnabled: true`. On the live volume that switch was turned on in
Settings › Agents on 2026-12-11, the day pi-web went live. ADR 0047 then added pi-subagents (`subagent`), and the two
coexist: pi-web suppresses only a legacy extension that registers `Agent` itself.

- **Only `Agent` is visible in pi-web.** Its children are pi-web sessions: a right-panel tab with the live stream and a
  composer, the Agents switcher with model, tokens and cost per child, resume, steer and stop, and a delete that
  cascades. pi-subagents' children live in folders pi-web's session list never reads, and their cost shows nowhere.
- **Both schemas went into every request** (about 9.8k characters of tool declarations), and a request that named
  pi-subagents' `scout` was served by `Agent` 3 times out of 3.
- **Gaps in the ADR 0047 restrictions:**
  - `subagent({action:"enable"})` deleted the seeded `disabled` overrides with no confirmation, and the seed then kept
    the change as the owner's;
  - durable recurring schedules were on (`scheduleCreate: auto`);
  - nesting went to depth 2, and spawns per session were unlimited;
  - `Agent` allowed 10 children per parent against pool-claude's 8 seats, and none of the restrictions applied to it.

## Decision

1. **`Agent` is the default subagent tool.** Its children can be inspected, and their cost is shown.
   - Its switch, `builtInEnabled`, **stays the owner's** UI setting. The seed never writes it, and a reset volume falls
     back to pi-web's default (off).
   - The seed manages only `maxConcurrent: 2` in `~/.pi/agent/agents/settings.json`, key by key under the owner-wins
     rules of ADR 0047 (ruling R19).
   - pi-web reads that file with a plain `JSON.parse` and treats any failure as "off". So the seed reads it the same
     strict way and writes strict JSON with `version: 1`. A copy that does not parse that way, is not an object, or
     has another `version` is left untouched and logged; the pod still starts.
2. **pi-subagents stays installed, loaded on request** (`toolActivation: "dynamic"`). Workflows, chains, review loops,
   councils and its agent library stay one request away, as ADR 0047 decision 2a wanted.
   - Until the model calls the 160-token loader `subagents_enable`, a session declares one delegation schema.
   - `subagent` is declared from the next model request on, within the same turn. Our models do not allow
     mid-conversation tool changes, so Pi re-declares the session's tools under a new leading system message, and that
     costs one prompt-cache miss. Seen live on 2026-12-13: Haiku called `subagents_enable`, then `subagent` in the
     same prompt. The loader's own reply ("otherwise, wait for the next user prompt") covers hosts that cannot do this.
3. **A seeded global `~/.pi/agent/AGENTS.md`** (from `seed/agents.global.md`) says which tool to use:
   - `Agent` for "a subagent" and for parallel work;
   - `subagents_enable` only when the user asks for pi-subagents, one of its agents, or one of its workflows.

   The loader's own prompt snippet ("For authorized specialist, independent-review, or parallel work, call
   subagents_enable") made Claude Haiku load pi-subagents for a plain "use a subagent" request 2 times out of 2 in the
   pre-merge gate. With the paragraph, it called `Agent` alone 1 time out of 1. The seed manages the file whole: it
   upgrades only its own text, an owner's edit is kept (and logged), and deleting the seed's copy sticks. Cost: about
   150 tokens in every session's prompt and in every child's context.
4. **pi-subagents is hardened** (`seed/subagent.config.json`, managed per key as before):
   - `disabledFeatures` gains `agent-management` (no `create`, `update`, `enable`, `disable`, `reset` or `refine`) and
     `panes` (no inspector or project panes). Agent authoring goes through pi-web's Agents panel, which writes to
     `~/.pi/agent/agents/`, the folder pi-subagents also reads.
   - `scheduledRuns.enabled: false`: no durable or recurring runs.
   - `maxSubagentDepth: 1`: no nesting. None of the enabled agents lists `subagent` today, so this is belt and braces.
   - **`maxSubagentSpawnsPerSession: 32`** (the default is unlimited). pi-subagents caps one run tree at 64
     (`maxSubagentSpawnsPerRun`). A council, a parallel review or a review loop launches about 3 to 12 children, so 32
     leaves room for a few workflows in one session, while a model that keeps launching stops at 32. pi-subagents lets
     the user grant more from the session, after a confirmation, up to the cap again.
   - `globalConcurrencyLimit: 4` and `maxActiveAsyncRunsPerSession: 2` stay.
   - **Missions stay on.** pi-subagents files an automatic mission record for each launch under
     `~/.pi/agent/missions/projects/<sha256(cwd)>/`, with pointers in `missions/index/` (`src/missions/store.js`).
     - pi-web 0.22.2 never reads them: nothing in `lib/`, `app/` or `components/` refers to them.
     - They start no work: the goal driver only adds continuation notices to the parent's context.
     - Finished records are pruned to 200 per project.
     - The `missions` feature group would hide only the `mission.*` actions and parameters, not the automatic records
       (`docs/configuration.md`). `missions.enabled: false` would stop the records, but they are the only lasting trace
       of a pi-subagents run.
     - The browser suite removes its own run's record.
5. **The limits are guardrails, not a boundary.**
   - The model has `bash` and `write` on the volume as the files' owner, uid 1000. It can change any of these files,
     and the owner-wins rule then keeps its edit. The seed now logs, by key name only, every restriction key that is
     not the seed's (changed, removed, or there before the seed), so drift shows in the init log.
   - The boundaries are elsewhere: the NetworkPolicy (no LAN, no Anthropic), the absence of other agent CLIs in the
     image, and the router key's routes.
6. **Concurrency.**
   - pool-claude has 8 seats. Children inherit the parent's model, by default the local Qwen.
   - `Agent` at 4 per parent plus pi-subagents at 4 could take all 8 seats from one Claude session. At 2, one session
     takes at most a quarter of them through `Agent`.
   - The limit is per parent, and nothing in pi-web caps the pod: open sessions add up, and the router queues past 8.

## Verification (pre-merge gate, 2026-12-13)

Setup:

- the pinned image `ghcr.io/agegr/pi-web:0.22.2@sha256:c294c034…` with this branch's seed, on a throwaway home volume,
  in docker compose;
- the router key held in a memory-only volume;
- Claude Haiku through the router;
- `Agent` switched on through pi-web's own settings API, as on the live volume.

The tool sets come from pi-web's read-only `POST /api/agent/<id> {"type":"get_tools"}`:

| Step | `Agent`, `subagents_enable` | `subagent`, `bg_wait`, supervisor tools |
|---|---|---|
| (i) fresh session | active | inactive |
| (ii) after one turn | active | inactive |
| (iii) after the idle release, reopened | active | inactive |
| (iv) after a restart (the seed run again), reopened | active | inactive |

- **The session's own record.** Pi records each session's tool selection natively, and a session whose model called
  the loader came back with pi-subagents' tools, as recorded.
- **The limit.** `GET /api/subagents/settings`, the reader pi-web's queue uses, answered `maxConcurrent: 2`.
- **pi-subagents' own check.** Its `loadConfig()` on the installed 0.90.0 accepted the seeded file unchanged and logged
  nothing; the effective depth is 1 and the effective spawn cap 32.
- **Seats.** In the router journal, an `Agent` child ran as a conversation of its own, separate from its parent.
- **A finished child's own tab after its parent was released.** It builds its own runtime without the Claude extension.
  The prompt was answered ("ok" on Haiku), but the request carried no `thread-id`, and the router logged
  `request.parameters_adjusted`, which means it dropped the unshaped hints. A reasoning model may be refused, because
  a top-level `thinking` is not dropped. The runbook says to continue a child through its parent.

## Approaches considered

- **(A) Keep both as they were:** two budgets that do not know about each other (20+ concurrent requests per session
  possible), the gaps above, and `Agent` as UI state only.
- **(B) Keep `Agent` and remove pi-subagents:** the simplest end state. It reverses ADR 0047 decision 2a, so it is the
  owner's call, and it stays the fallback.
- **(C) Keep pi-subagents and switch `Agent` off:** loses pi-web's inspectable children and overrides a switch the owner
  turned on.
- **(D) Both, with prompt guidance only:** both full schemas stay in every request.
- **(E) B plus pi-subagents' prompts copied as pi-web profiles:** a copied prompt corpus to maintain.

## Consequences

- **New sessions** declare `Agent` and the loader; pi-subagents' tools join only when a request asks for them.
- **Sessions from before the change** keep the `subagent` tool they already declared, and get the loader and the new
  `AGENTS.md`: one cache miss on their next turn.
- **Rollback**, in a PR:
  - drop keys from `seed/subagent.config.json` or `seed/agents.settings.json`, or remove `seed/agents.global.md`; the
    seed removes only its own entries and its own copy of the file;
  - switch `Agent` off in Settings › Agents.
- **Upgrade checks** on every pi-web or pi-subagents bump (runbook, "Subagents"):
  - the `builtInEnabled` gate and the `maxConcurrent` default and range in the bundle;
  - pi-subagents' feature names and fail-closed keys, checked with its own validator;
  - the `get_tools` checks (i) to (iv);
  - tests 8a and 8b of the browser suite.
