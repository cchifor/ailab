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
//     reaches Anthropic). Message-level hints STAY: they cache the history between turns (measured
//     2026-12-12: ~96% cache reads with them, the history re-sent uncached without);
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
  return body;
}

/** Mutates Pi's outgoing headers: no client betas, and the session id as the conversation key. */
export function routerMessagesHeaders(headers, sessionId) {
  headers["anthropic-beta"] = null;
  if (typeof sessionId === "string" && THREAD_ID.test(sessionId)) headers["thread-id"] = sessionId;
}

/** pi-ai's streamSimple for anthropic-messages, with every payload normalized after the caller's own onPayload. */
export function routerClaudeStream(base) {
  return (model, context, options = {}) =>
    base(model, context, {
      ...options,
      onPayload: async (payload, ...rest) => {
        const replaced = await options.onPayload?.(payload, ...rest);
        return routerMessagesPayload(replaced ?? payload);
      },
    });
}

const forRouterClaude = (ctx) => ctx?.model?.provider === PROVIDER;

// `deps` is for tests; Pi calls the factory with `pi` only and the stream comes from the pi-ai Pi aliases for
// extensions. Without it the extension fails to load (loudly): summaries would otherwise be refused.
export default async function routerClaudeMessages(pi, deps = {}) {
  const base = deps.streamSimpleAnthropic ?? (await import("@earendil-works/pi-ai")).streamSimpleAnthropic;
  if (typeof base !== "function") throw new Error("router-claude-messages: pi-ai's anthropic stream is unavailable");
  pi.registerProvider(PROVIDER, { api: "anthropic-messages", streamSimple: routerClaudeStream(base) });
  pi.on("before_provider_headers", (event, ctx) => {
    if (forRouterClaude(ctx)) routerMessagesHeaders(event.headers, ctx.sessionManager?.getSessionId?.());
  });
}
