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
// It also sends the Pi session id as `thread-id`, the router's conversation key: pool-claude's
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

const forRouterClaude = (ctx) => ctx?.model?.provider === PROVIDER;

export default function routerClaudeMessages(pi) {
  pi.on("before_provider_headers", (event, ctx) => {
    if (forRouterClaude(ctx)) routerMessagesHeaders(event.headers, ctx.sessionManager?.getSessionId?.());
  });
  pi.on("before_provider_request", (event, ctx) => {
    if (!forRouterClaude(ctx)) return undefined;
    return routerMessagesPayload(event.payload);
  });
}
