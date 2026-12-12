// Test harness for kubernetes/apps/apps/pi-web/seed/extensions/router-claude-messages.js.
// Reads a JSON case from stdin, runs it against the extension, and prints a JSON result on stdout.
//   {"op":"payload","payload":{...}}                       -> {"out":..., "input":...}
//   {"op":"headers","headers":{...},"sessionId":"s"|null}  -> {"headers":{...}}
//   {"op":"hooks","provider":"...","payload":{...},"headers":{...},"sessionId":"s","callerOnPayload":bool}
//        runs the default export against a fake `pi` and a fake pi-ai stream; fires the header hook with
//        ctx.model.provider = provider and, for llm-router-claude, the registered streamSimple
//        -> {"registered":[...], "providers":[...], "streamed": <payload sent or null>, "headers": {...}}
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [extensionPath] = process.argv.slice(2);
const ext = await import(pathToFileURL(extensionPath).href);
const input = JSON.parse(readFileSync(0, "utf8"));

let result;
if (input.op === "payload") {
  const original = structuredClone(input.payload);
  const out = ext.routerMessagesPayload(input.payload);
  result = { out, input: input.payload, inputUnchanged: JSON.stringify(original) === JSON.stringify(input.payload) };
} else if (input.op === "headers") {
  const given = { ...input.headers };
  const headers = ext.routerMessagesHeaders(given, input.sessionId ?? undefined);
  result = { headers, inputUnchanged: JSON.stringify(given) === JSON.stringify(input.headers) };
} else if (input.op === "hooks") {
  // The default export against a fake `pi` and a fake pi-ai anthropic stream that calls options.onPayload the way
  // pi-ai does. `callerOnPayload`: the agent loop's own onPayload (present for turns, absent for summaries).
  const handlers = {};
  const providers = [];
  const pi = { on: (name, fn) => { handlers[name] = fn; }, registerProvider: (name, config) => providers.push({ name, config }) };
  let sent, sentHeaders;
  const base = async (model, context, options) => {
    const next = await options?.onPayload?.(structuredClone(input.payload), model);
    sent = next === undefined ? null : next;
    sentHeaders = options?.headers ?? null;
    return { model: model.id, ok: true };
  };
  await ext.default(pi, { streamSimpleAnthropic: base });
  const ctx = {
    model: { provider: input.provider, api: "anthropic-messages" },
    sessionManager: { getSessionId: () => input.sessionId },
  };
  const headers = { ...input.headers };
  await handlers.before_provider_headers?.({ headers }, ctx);
  const reg = providers.find((p) => p.name === "llm-router-claude");
  let streamed = null;
  if (reg && input.provider === "llm-router-claude") {
    const options = {
      ...(input.callerOnPayload ? { onPayload: (payload) => ({ ...payload, callerSaw: true }) } : {}),
      ...(input.streamSessionId !== undefined ? { sessionId: input.streamSessionId } : {}),
      ...(input.streamHeaders ? { headers: input.streamHeaders } : {}),
    };
    await reg.config.streamSimple({ id: "sonnet", provider: input.provider, api: "anthropic-messages" }, {}, options);
    streamed = sent;
  }
  result = { registered: Object.keys(handlers).sort(), providers: providers.map((p) => ({ name: p.name, api: p.config.api, keys: Object.keys(p.config).sort() })), streamed, streamedHeaders: reg && input.provider === "llm-router-claude" ? sentHeaders : null, headers };
} else {
  throw new Error(`unknown op ${input.op}`);
}
process.stdout.write(JSON.stringify(result));
