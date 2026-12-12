// Test harness for kubernetes/apps/apps/pi-web/seed/extensions/router-claude-messages.js.
// Reads a JSON case from stdin, runs it against the extension, and prints a JSON result on stdout.
//   {"op":"payload","payload":{...}}                       -> {"out":..., "input":...}
//   {"op":"headers","headers":{...},"sessionId":"s"|null}  -> {"headers":{...}}
//   {"op":"hooks","provider":"...","payload":{...},"headers":{...},"sessionId":"s"}
//        registers the default export against a fake `pi`, fires both hooks with ctx.model.provider = provider
//        -> {"registered":[...], "payloadResult": <returned value or null>, "headers": {...}}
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
  const headers = { ...input.headers };
  ext.routerMessagesHeaders(headers, input.sessionId ?? undefined);
  result = { headers };
} else if (input.op === "hooks") {
  const handlers = {};
  const pi = { on: (name, fn) => { handlers[name] = fn; } };
  await ext.default(pi);
  const ctx = {
    model: { provider: input.provider, api: "anthropic-messages" },
    sessionManager: { getSessionId: () => input.sessionId },
  };
  const headers = { ...input.headers };
  await handlers.before_provider_headers?.({ headers }, ctx);
  const returned = await handlers.before_provider_request?.({ payload: input.payload }, ctx);
  result = { registered: Object.keys(handlers).sort(), payloadResult: returned === undefined ? null : returned, headers };
} else {
  throw new Error(`unknown op ${input.op}`);
}
process.stdout.write(JSON.stringify(result));
