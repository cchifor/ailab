// Runs INSIDE the pinned pi-web image (scripts/tests/test_pi_web_real_pi.py): the REAL Pi loads the seed extension
// and registers its provider, then the registered stream sends one request to a loopback fake of the router.
// Usage: node pi_web_real_pi_driver.mjs <extension.js>     Prints one JSON result on stdout; exits non-zero on a crash.
//
// What is real: Pi's extension loader (jiti + Pi's own import alias table, `loadExtensions`), the runtime's
// registerProvider queue, and pi-ai's anthropic-messages stream with the Anthropic SDK and fetch. What is fake: the
// HTTP endpoint (127.0.0.1, records the request and answers a minimal Messages SSE stream) and the caller's onPayload.
import http from "node:http";

const PI = "/app/node_modules/@earendil-works/pi-coding-agent/dist";
const { loadExtensions } = await import(`${PI}/core/extensions/loader.js`);
const [extensionPath] = process.argv.slice(2);

const seen = [];
const server = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (c) => (raw += c));
  req.on("end", () => {
    let body = null;
    try { body = JSON.parse(raw); } catch { /* recorded as null */ }
    seen.push({ method: req.method, url: req.url, headers: req.headers, body });
    const events = [
      ["message_start", { type: "message_start", message: { id: "msg_1", type: "message", role: "assistant", model: "m", content: [], stop_reason: null, usage: { input_tokens: 1, output_tokens: 1 } } }],
      ["content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } }],
      ["content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "ok" } }],
      ["content_block_stop", { type: "content_block_stop", index: 0 }],
      ["message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 1 } }],
      ["message_stop", { type: "message_stop" }],
    ];
    res.writeHead(200, { "content-type": "text/event-stream" });
    res.end(events.map(([e, d]) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`).join(""));
  });
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const baseUrl = `http://127.0.0.1:${server.address().port}`;

// Pi's own loader: the same alias table, jiti and runtime an extension gets in the pod.
const loaded = await loadExtensions([extensionPath], "/tmp");
const result = { loadErrors: loaded.errors.map((e) => `${e.path}: ${e.error}`), extensions: loaded.extensions.length };
const registration = loaded.runtime.pendingProviderRegistrations.find((r) => r.name === "llm-router-claude");
result.registered = loaded.runtime.pendingProviderRegistrations.map((r) => ({ name: r.name, api: r.config.api, keys: Object.keys(r.config).sort() }));
result.baseSource = registration?.config.streamSimple?.baseSource ?? null;

const model = {
  id: "claude-sonnet-test", name: "t", api: "anthropic-messages", provider: "llm-router-claude", baseUrl,
  reasoning: true, input: ["text"], cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: 200000, maxTokens: 8192, compat: { forceAdaptiveThinking: true },
};
const hint = { type: "ephemeral" };
// The agent loop's own onPayload: adds the shapes the extension must normalize (older and malformed message hints,
// a 1h ttl on the newest one, a client beta list, thinking, metadata, hints on system and tools) on top of what pi-ai builds itself.
const onPayload = (p) => {
  p.betas = ["interleaved-thinking-2025-05-14"];
  p.metadata = { user_id: "someone" };
  p.thinking = { type: "adaptive" };
  p.system = [{ type: "text", text: "system prompt", cache_control: hint }];
  p.tools = [{ name: "read", description: "Read", input_schema: { type: "object" }, cache_control: hint }];
  p.messages = [
    { role: "user", content: [{ type: "text", text: "old", cache_control: hint }] },
    { role: "assistant", content: [{ type: "text", text: "a", cache_control: null }] },
    { role: "user", content: [{ type: "text", text: "mid", cache_control: {} }, { type: "text", text: "newest", cache_control: { type: "ephemeral", ttl: "1h" } }] },
  ];
  return p;
};

async function turn(extra) {
  seen.length = 0;
  const context = { systemPrompt: "system prompt", messages: [{ role: "user", content: "hi", timestamp: 1 }], tools: [{ name: "read", description: "Read", parameters: { type: "object", properties: {} } }] };
  const s = registration.config.streamSimple(model, context, { apiKey: "sk-test", onPayload, ...extra });
  let final;
  for await (const _ of s) { /* drain */ }
  final = await s.result();
  const r = seen[0];
  return { stopReason: final.stopReason, errorMessage: final.errorMessage ?? null, request: r ? { url: r.url, headers: r.headers, body: r.body } : null };
}

if (registration) {
  result.turns = {
    plain: await turn({ sessionId: "sess-1", headers: { "X-Router-Route": "pool-claude" } }),
    mixedCaseBeta: await turn({ sessionId: "sess-2", headers: { "X-Router-Route": "pool-claude", "Anthropic-Beta": "x", "ANTHROPIC-BETA": "y" } }),
    badSession: await turn({ sessionId: "bad session id!", headers: { "X-Router-Route": "pool-claude" } }),
  };
}
server.close();
process.stdout.write(JSON.stringify(result));
process.exit(0);
