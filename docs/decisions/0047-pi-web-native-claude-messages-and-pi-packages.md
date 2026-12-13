# ADR 0047: pi-web reaches Claude through llm-router's native Messages endpoint, and carries pinned Pi packages

**Status:** ACCEPTED (2026-12-12), owner-directed: *"Update the pi-web to use the claude provider (1). Add the pi
extension (2) ... Analyze and install the best most used pi extensions, including the ones for managing workflows and
subagents"*, then *"Agreed with your recommendation. Go ahead, implement the plan"* (decisions 1a and 2a below).
Design and plan: `docs/superpowers/specs/2026-12-12-claude-native-messages-design.md`,
`docs/superpowers/plans/2026-12-12-claude-native-messages.md` (rulings R1–R21, two codex review rounds).
Operations: `docs/runbooks/pi-web.md`.

**Related:** ADR 0046 (pi-web; Claude only through llm-router, which this keeps), ADR 0029 and ADR 0030 (a Claude
subscription is used only through the unmodified Claude Code: the router's seats are exactly that).
**Amended by** ADR 0048 (2026-12-13): decision 6. pi-web's built-in `Agent` is the default subagent tool, and
pi-subagents loads on request, with more restrictions.

## Context

pi-web reached Claude through llm-router's chat-completions translation. That path loses what makes a multi-step
agent turn work on Claude: signed thinking is not replayed between turns, and prompt caching is not under the
client's control. llm-router also serves `POST /v1/messages` natively: the request goes, unchanged in shape, through
the unmodified Claude Code on a subscription seat. Codex already works this way through `/v1/responses`.

Pi speaks Anthropic Messages natively, but its default requests are refused on a seat (2026-12-12, measured):
- the `anthropic-beta` header (Claude Code sends its own betas);
- `cache_control` on system blocks and tool definitions (Claude Code's own system prompt is what reaches Anthropic);
- a top-level `thinking` (effort goes as `output_config.effort`) and `metadata`.

The client sees only "Model backend unavailable", because the router has already started the stream when the seat
refuses. With these removed and the message-level cache hints **kept**, a 5-turn tool task sent 2 uncached tokens per
turn and read about 96% from cache, with signed thinking replayed every turn. With every hint removed, the history was
re-sent uncached each turn.

## Decision

1. **The Claude provider speaks Messages to the router.** `llm-router-claude` in `seed/models.router.json` is
   `anthropic-messages` on `https://router.chifor.me`, with `X-Router-Route: pool-claude`. Its models are text only,
   without temperature, strict tools or tool cache hints. Effort travels as `output_config.effort`
   (`forceAdaptiveThinking`); haiku has no effort levels on a seat.
2. **A Pi extension shapes every Claude request** (`seed/extensions/router-claude-messages.js`, mounted read-only from
   the seed ConfigMap at `/etc/pi-web/extensions/`, listed in `settings.json` `extensions`).
   - It acts only on `llm-router-claude`.
   - It removes `betas` (and so the header pi-ai builds from it), `thinking`, `metadata`, and the cache hints on system
     blocks and tools. Message-level hints and signed thinking stay.
   - It sends the Pi session id as `thread-id`.
   - It works inside the provider's stream (pi-ai's anthropic stream, wrapped), because Pi sends compaction and branch
     summaries without the request hooks. Through hooks alone, every summary was refused.
3. **Conversation placement.** pool-claude has `placement: conversation` (and the same timeouts as pool-codex):
   requests carrying one `thread-id` stay on one seat, which keeps its cache, and spill only when that seat is busy.
   Callers without a `thread-id` are unaffected. The setting is changed only through
   `scripts/llm-router/claude-native-config.py`, which has a reverse for each change (`unplace`).
4. **`pi` on PATH.** The image ships Pi only as a module. A two-line wrapper (`seed/bin/pi`, mounted 0555 at
   `/etc/pi-web/bin`, first on `PATH`) lets the agent and Pi packages start `pi`.
5. **The seed manages list entries, not lists.** `settings.json` `extensions` and `packages` are lists the owner
   also edits (pi-web's plugins panel writes `packages`).
   - The seed records the entries it wrote in `pi-web-seed-state.json`, upgrades or removes exactly those, and never
     touches an owner entry.
   - An owner entry for the same package wins, and a managed entry the owner removed stays removed.
   - Writes are crash-safe: the state carries `pending` between the settings write and its own.
6. **Pinned Pi packages (decision 2a).** `npm:pi-subagents@0.90.0` (subagents and workflows),
   `npm:@narumitw/pi-plan-mode@0.66.0` and `npm:@juicesharp/rpiv-todo@2.16.0`, seeded as managed `packages` entries.
   Their restrictions are written by the same init-container run, before pi-web starts any package:
   - The external-runner agents are disabled (`settings.json` `subagents.agentOverrides`): the Claude Code, Codex and
     Cursor CLIs would bypass the router. `researcher` and `evidence-auditor` are disabled too: they need
     `pi-web-access`, which is not installed.
   - Remote machines and session sharing are disabled (`extensions/subagent/config.json` `disabledFeatures`).
   - Both are managed per agent and per key like the lists: an owner's entry wins, and what the owner deleted stays
     deleted.
   - Concurrency: `globalConcurrencyLimit: 4` bounds one run or workflow; the pod-wide bound is
     `maxActiveAsyncRunsPerSession: 2` × open sessions. pool-claude runs 8 requests at once and queues the rest.
   - Subagent children are shaped like their parent: the extension registers `llm-router-claude`'s stream, and the
     in-process children of pi-subagents resolve that same provider (they load no extensions of their own, so a
     request hook would miss them). Each child sends its own session id as `thread-id`. Checked live on Pi 1.10.0: a
     parent and three children, each its own conversation on one seat. A Pi or pi-subagents upgrade re-runs that
     check (runbook, Upgrades).
   - Concurrency is bounded.

## Approaches considered

- **Client hints (decision 1).** (a) *Chosen:* the router may drop the beta header and system/tool cache hints on
  seats when configured to (`provider-claude.clientHints: drop`), and says so in a response header and the journal.
  The pi-web extension makes the request acceptable either way. (b) Keep refusing them: every Messages client must
  shape its requests.
- **Packages (decision 2).** (a) *Chosen:* the three above. (b) Plus `pi-web-access` (web fetch and search): a wider
  network surface, left out. (c) tintinweb's subagents instead of nicobailon's `pi-subagents`: less used, and it
  lacks workflows.
- **Normalizing in the extension's request hook only:** rejected after the in-pod check (decision 2).

## Consequences

- Claude in pi-web keeps signed thinking and caches its history. The router's journal shows these requests on
  `pool-claude` with a conversation key.
- **Rollback order:**
  1. Deploy the seed with the extension and packages removed from `settings.defaults.json`; it removes its own
     entries.
  2. Revert the provider.
  3. `claude-native-config.py unplace` if pool-claude should lose placement.

  A leftover `extensions` path to a missing file is tolerated by Pi 1.10 (checked: silent, exit 0).
- **Package update policy:** pins move only by a PR that re-reads the package's diff (install scripts, network calls,
  child processes) and re-runs the in-pod checks. Pi auto-installs pinned packages at start into `~/.pi/agent/npm`, and
  a failed install is a warning, not a crash.
- **Threat model for packages:** they run inside pi-web's pod with the owner's subscription tokens and the router key,
  like any Pi extension. The pod's NetworkPolicy (no LAN, no Anthropic) bounds what they can reach. Packages are
  third-party code at a pinned version, reviewed before each pin, never `latest`.
