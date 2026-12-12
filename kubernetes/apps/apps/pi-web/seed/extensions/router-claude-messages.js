// pi-web: Claude through llm-router's native Messages endpoint (POST https://router.chifor.me/v1/messages).
// ADR 0047; docs/superpowers/specs/2026-12-12-claude-native-messages-design.md (W2).
//
// Loaded by Pi from /etc/pi-web/extensions/ (a read-only ConfigMap projection; seed-config lists it in
// settings.json `extensions`). It acts ONLY on the `llm-router-claude` provider (models.json); every other
// provider's requests pass through untouched.
//
// The router serves Claude on Claude Code seats. Those take Pi's Messages requests only:
//   - without the `anthropic-beta` header (Claude Code sends its own betas). pi-ai turns `payload.betas`
//     into that header after these hooks run, so both are cleared;
//   - without cache hints on system blocks and tool definitions (Claude Code's own system prompt is what
//     reaches Anthropic). The newest message-level hint STAYS: it caches the history between turns (measured
//     2026-12-12: ~96% cache reads with it, the history re-sent uncached without), forwarded as a plain {type: "ephemeral"} (no ttl: Anthropic
//     refuses a 1h breakpoint after a 5m one); only an object with type "ephemeral" counts as a hint (null, {} or a
//     string is removed and does not take the slot). Older message hints are
//     removed: Claude Code puts 2 breakpoints on its system blocks and Anthropic allows 4 (Pi adds one);
//   - without a top-level `thinking` (effort travels as output_config.effort, which Pi sends for these
//     models because models.json sets compat.forceAdaptiveThinking) and without top-level `metadata`.
// Signed thinking blocks inside messages are replayed unchanged: that is reasoning continuity.
//
// Pi sends its compaction and branch summaries through the provider's stream WITHOUT the request hooks (seen
// 2026-12-12: summaries were refused 400 while turns worked). So the payload is normalized inside the provider's
// stream: the extension registers `llm-router-claude` with pi-ai's own anthropic stream, wrapped so that its
// onPayload runs the caller's onPayload (the agent's request hooks, for turns) and then this normalization. The
// models, URL and key stay those of models.json. Removing `betas` also removes the header pi-ai builds from it.
// The header hook sends the Pi session id as `thread-id`, the router's conversation key: pool-claude's
// `placement: conversation` keeps a conversation on one seat (spilling only when that seat is busy).

const PROVIDER = "llm-router-claude";
// The router's Messages ingress refuses any other thread-id with a 400; such an id is not sent.
const THREAD_ID = /^[a-zA-Z0-9._:-]{1,200}$/;

/** A copy of a Messages payload the router's Claude Code seats accept; the input is not modified. */
export function routerMessagesPayload(payload) {
  const body = structuredClone(payload);
  delete body.betas;
  delete body.thinking;
  delete body.metadata;
  for (const list of [body.system, body.tools]) {
    if (Array.isArray(list)) for (const entry of list) if (entry && typeof entry === "object") delete entry.cache_control;
  }
  // Newest first; a block's own hint marks its end, so it is newer than any inside its tool-result content.
  let kept = false;
  const keepNewest = (block) => {
    if (!block || typeof block !== "object" || !("cache_control" in block)) return;
    // Only an object with type "ephemeral" is a hint. Anything else (null, undefined, {}, a string, another type) is
    // dropped and leaves the slot for a real one.
    const hint = block.cache_control;
    const real = hint !== null && typeof hint === "object" && !Array.isArray(hint) && hint.type === "ephemeral";
    if (!real || kept) delete block.cache_control;
    else {
      // Plain ephemeral only: Anthropic refuses a 1h TTL after the 5m system breakpoints, so no ttl or other key.
      block.cache_control = { type: "ephemeral" };
      kept = true;
    }
  };
  const messages = Array.isArray(body.messages) ? body.messages : [];
  for (let i = messages.length - 1; i >= 0; i--) {
    const content = messages[i]?.content;
    if (!Array.isArray(content)) continue;
    for (let j = content.length - 1; j >= 0; j--) {
      const block = content[j];
      keepNewest(block);
      if (block?.type === "tool_result" && Array.isArray(block.content)) {
        for (let k = block.content.length - 1; k >= 0; k--) keepNewest(block.content[k]);
      }
    }
  }
  return body;
}

/** Mutates Pi's outgoing headers: no client betas, and the session id as the conversation key. */
/** The request's headers: no beta features (pi-ai then computes none), and thread-id when the router accepts it. */
export function routerMessagesHeaders(headers, sessionId) {
  const out = { ...headers, "anthropic-beta": null };
  if (typeof sessionId === "string" && THREAD_ID.test(sessionId)) out["thread-id"] = sessionId;
  return out;
}

/**
 * pi-ai's streamSimple for anthropic-messages, as llm-router-claude's own stream. Every Claude request Pi makes goes
 * through it, including the ones that bypass Pi's request hooks: compaction and branch summaries, and pi-subagents'
 * foreground children (in-process sessions that load no ambient extension). The payload is normalized after the
 * caller's own onPayload; thread-id comes from the request's own session id, so each child is its own conversation.
 */
export function routerClaudeStream(base) {
  return (model, context, options = {}) =>
    base(model, context, {
      ...options,
      headers: routerMessagesHeaders(options.headers, options.sessionId),
      onPayload: async (payload, ...rest) => {
        const replaced = await options.onPayload?.(payload, ...rest);
        return routerMessagesPayload(replaced ?? payload);
      },
    });
}

// `deps` is for tests; Pi calls the factory with `pi` only and the stream comes from the pi-ai Pi aliases for
// extensions. Without it the extension fails to load (loudly): summaries would otherwise be refused.
export default async function routerClaudeMessages(pi, deps = {}) {
  const base = deps.streamSimpleAnthropic ?? (await import("@earendil-works/pi-ai")).streamSimpleAnthropic;
  if (typeof base !== "function") throw new Error("router-claude-messages: pi-ai's anthropic stream is unavailable");
  pi.registerProvider(PROVIDER, { api: "anthropic-messages", streamSimple: routerClaudeStream(base) });
}
