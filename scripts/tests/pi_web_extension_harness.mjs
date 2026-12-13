// Test harness for kubernetes/apps/apps/pi-web/seed/extensions/router-claude-messages.js.
// Reads a JSON case from stdin, runs it against the extension, and prints a JSON result on stdout.
//   {"op":"payload","payload":{...}}                       -> {"out":..., "input":...}
//   {"op":"headers","headers":{...},"sessionId":"s"|null}  -> {"headers":{...}}
//   {"op":"hooks","provider":"...","payload":{...},"headers":{...},"sessionId":"s","callerOnPayload":bool}
//        runs the default export against a fake `pi` and fake pi-ai modules, then, when `provider` is llm-router-claude,
//        calls the registered streamSimple. `imports` picks what the fake pi-ai offers: subpath "ok" (default) |
//        "missing" (the import rejects) | "no-function"; root "ok" (anthropicMessagesApi + legacy, default) | "legacy-only" | "missing".
//        -> {"registered":[...], "providers":[...], "streamed": <payload sent or null>, "streamedHeaders": {...},
//            "via": "subpath"|"root-api"|"legacy"|null, "baseSource": ..., "loadError": <message or null>}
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
  let sent, sentHeaders, via = null;
  const makeBase = (tag) => async (model, context, options) => {
    const next = await options?.onPayload?.(structuredClone(input.payload), model);
    sent = next === undefined ? null : next;
    sentHeaders = options?.headers ?? null;
    via = tag;
    return { model: model.id, ok: true };
  };
  const imports = input.imports ?? {};
  const deps = {
    importSubpath: async () => {
      if (imports.subpath === "missing") throw new Error("Cannot find module '@earendil-works/pi-ai/api/anthropic-messages'");
      return imports.subpath === "no-function" ? {} : { streamSimple: makeBase("subpath") };
    },
    importRoot: async () => {
      if (imports.root === "missing") return {};
      if (imports.root === "api-throws") return { anthropicMessagesApi: () => { throw new Error("boom"); }, streamSimpleAnthropic: makeBase("legacy") };
      if (imports.root === "legacy-only") return { streamSimpleAnthropic: makeBase("legacy") };
      return { anthropicMessagesApi: () => ({ streamSimple: makeBase("root-api") }), streamSimpleAnthropic: makeBase("legacy") };
    },
  };
  let loadError = null;
  try {
    await ext.default(pi, deps);
  } catch (error) {
    loadError = String(error?.message ?? error);
  }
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
  result = {
    registered: Object.keys(handlers).sort(),
    providers: providers.map((p) => ({ name: p.name, api: p.config.api, keys: Object.keys(p.config).sort() })),
    streamed, streamedHeaders: reg && input.provider === "llm-router-claude" ? sentHeaders : null,
    via, baseSource: reg?.config.streamSimple?.baseSource ?? null, loadError,
  };
} else {
  throw new Error(`unknown op ${input.op}`);
}
process.stdout.write(JSON.stringify(result));
