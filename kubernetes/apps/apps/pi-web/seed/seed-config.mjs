// pi-web boot seed: node seed-config.mjs <agentDir> <seedDir>
//
// Runs as the pod's `seed-config` init container on EVERY boot, over the volume the owner also edits
// through pi-web's Models panel (deployment.yaml). Two jobs, each limited to what this repo owns:
//
//   models.json   the three llm-router providers in <seedDir>/models.router.json REPLACE the
//                 same-named keys; every other provider and top-level key is left exactly as found.
//   settings.json each top-level key of <seedDir>/settings.defaults.json is set only where ABSENT, and
//                 compaction.modelOverrides entries are added only where absent: a default model or an
//                 override the owner chose later is never overwritten. defaultProvider and defaultModel
//                 are one choice: they are seeded together, and only when the file has neither.
//                 The lists `extensions` and `packages` are MANAGED per entry (the owner also edits them, and
//                 pi-web's plugins panel writes `packages`): the seed records the entries it wrote in
//                 pi-web-seed-state.json, upgrades or removes exactly those when the defaults change, and never
//                 touches an entry the owner added, changed or removed. A package is identified by its npm name
//                 (`npm:pi-subagents@0.90.0` -> pi-subagents) or, for other sources, by the whole source; an
//                 owner entry for the same package wins over the default, and a managed entry the owner removed
//                 stays removed (ADR 0047; plan 2026-12-12-claude-native-messages, rulings R7 and R18).
//                 Writes go models.json, the state with `pending` (the new managed lists), settings.json, the
//                 final state: a boot that finds `pending` (a crash between them) treats both lists as managed
//                 and infers no owner removal, so it converges whichever of the writes happened.
//
// Both files are read the way Pi reads them (coding-agent utils/json.ts and utils/text.ts): a leading BOM,
// `//` line comments and trailing commas are accepted, and an empty file is {}. The rewrite keeps the data
// and drops the comments. Both are parsed before either is written. A file that still does not parse, or is
// not a JSON object, stops the pod with a message naming it: the owner's hand edit is never replaced by a
// seed (docs/runbooks/pi-web.md, "The pod is stuck in Init").
// Writes are atomic (temp file + rename in the same directory) with mode 0600, because these files
// sit beside auth.json and models.json resolves the router key. Output is stable, so a second boot
// with the same inputs rewrites identical bytes.
import { mkdirSync, readFileSync, renameSync, writeFileSync, existsSync } from "node:fs";
import { join } from "node:path";

const [agentDir, seedDir] = process.argv.slice(2);
if (!agentDir || !seedDir) {
  console.error("usage: node seed-config.mjs <agentDir> <seedDir>");
  process.exit(2);
}

const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const LISTS = ["extensions", "packages"];
const STATE = "pi-web-seed-state.json";

// An entry's identity: a package by its npm name or its whole source, an extension by its path.
function entryKey(list, entry) {
  const source = isObject(entry) ? entry.source : entry;
  if (typeof source !== "string") return JSON.stringify(entry);
  if (list === "packages" && source.startsWith("npm:")) {
    const spec = source.slice(4);
    const at = spec.lastIndexOf("@");
    return "npm:" + (at > 0 ? spec.slice(0, at) : spec);
  }
  return source;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// One managed list. `current`: the owner's file; `defaults`: this seed's; `managed`: the entries the seed wrote
// last time; `removed`: keys of managed entries the owner deleted. Returns the new list and state.
function mergeList(list, current, defaults, managed, removed, recovering) {
  const isManaged = (entry) => managed.some((m) => same(m, entry));
  const wanted = new Map(defaults.map((d) => [entryKey(list, d), d]));
  const nowRemoved = new Set(removed);
  // A managed entry the owner deleted: no entry for that package is left. Not after a crash between the writes.
  if (!recovering) {
    for (const m of managed) {
      const key = entryKey(list, m);
      if (!current.some((c) => entryKey(list, c) === key)) nowRemoved.add(key);
    }
  }
  const out = [], nextManaged = [];
  for (const entry of current) {
    if (!isManaged(entry)) { out.push(entry); continue; }        // the owner's: kept as is
    const want = wanted.get(entryKey(list, entry));
    if (want === undefined) continue;                              // the defaults dropped it
    out.push(want); nextManaged.push(want);                        // kept or upgraded
  }
  const present = new Set(out.map((e) => entryKey(list, e)));
  for (const [key, entry] of wanted) {
    if (present.has(key) || nowRemoved.has(key)) continue;
    out.push(entry); nextManaged.push(entry); present.add(key);
  }
  // A removal is remembered only while the defaults still offer that entry.
  return { list: out, managed: nextManaged, removed: [...nowRemoved].filter((k) => wanted.has(k)).sort() };
}

// Pi's stripJsonComments, verbatim: `//` line comments and trailing commas, string literals untouched.
function stripJsonComments(input) {
  return input
    .replace(/"(?:\\.|[^"\\])*"|\/\/[^\n]*/g, (m) => (m[0] === '"' ? m : ""))
    .replace(/"(?:\\.|[^"\\])*"|,(\s*[}\]])/g, (m, tail) => tail ?? (m[0] === '"' ? m : ""));
}

function readObject(path, { optional }) {
  if (optional && !existsSync(path)) return {};
  let text = readFileSync(path, "utf8");
  if (text.startsWith("\uFEFF")) text = text.slice(1);
  if (optional && text.trim() === "") return {};
  let value;
  try {
    value = JSON.parse(stripJsonComments(text));
  } catch (err) {
    // V8's message quotes the text around the error, and a provider the owner added may hold a literal key:
    // keep only where it is. These lines go to the cluster's logs.
    const where = /position (\d+)(?: \(line (\d+) column (\d+)\))?/.exec(err.message);
    const at = !where ? "" : where[2] ? ` at line ${where[2]} column ${where[3]}` : ` at character ${where[1]}`;
    throw new Error(`${path}: not valid JSON${at} (the parser's message is not shown: it quotes the file); ` +
      "fix or remove it, nothing was written");
  }
  if (!isObject(value)) throw new Error(`${path}: expected a JSON object; nothing was written`);
  return value;
}

function writeAtomic(path, value) {
  const tmp = `${path}.seed-${process.pid}.tmp`;
  writeFileSync(tmp, JSON.stringify(value, null, 2) + "\n", { mode: 0o600 });
  renameSync(tmp, path);
}

try {
  const seedModels = readObject(join(seedDir, "models.router.json"), { optional: false });
  const seedSettings = readObject(join(seedDir, "settings.defaults.json"), { optional: false });
  const modelsPath = join(agentDir, "models.json");
  const settingsPath = join(agentDir, "settings.json");
  const statePath = join(agentDir, STATE);
  const models = readObject(modelsPath, { optional: true });
  const settings = readObject(settingsPath, { optional: true });
  const state = readObject(statePath, { optional: true });

  if (models.providers !== undefined && !isObject(models.providers)) {
    throw new Error(`${modelsPath}: "providers" is not an object; nothing was written`);
  }
  if (settings.compaction !== undefined && !isObject(settings.compaction)) {
    throw new Error(`${settingsPath}: "compaction" is not an object; nothing was written`);
  }
  if (settings.compaction?.modelOverrides !== undefined && !isObject(settings.compaction.modelOverrides)) {
    throw new Error(`${settingsPath}: "compaction.modelOverrides" is not an object; nothing was written`);
  }

  for (const key of LISTS) {
    if (settings[key] !== undefined && !Array.isArray(settings[key])) {
      throw new Error(`${settingsPath}: "${key}" is not a list; nothing was written`);
    }
    if (seedSettings[key] !== undefined && !Array.isArray(seedSettings[key])) {
      throw new Error(`settings.defaults.json: "${key}" is not a list; nothing was written`);
    }
    const lists = [state.lists?.[key], state.removed?.[key], state.pending?.[key]];
    if (lists.some((l) => l !== undefined && !Array.isArray(l))) {
      throw new Error(`${statePath}: "${key}" is not a list; fix or remove the file, nothing was written`);
    }
  }
  if (Object.keys(state).length > 0 && state.version !== 1) {
    throw new Error(`${statePath}: unknown version ${JSON.stringify(state.version)}; nothing was written`);
  }
  const recovering = state.pending !== undefined;

  models.providers = { ...(models.providers ?? {}), ...seedModels.providers };

  const nextState = { version: 1, lists: {}, removed: {} };
  for (const key of LISTS) {
    const managed = [...(state.lists?.[key] ?? []), ...(state.pending?.[key] ?? [])];
    const merged = mergeList(key, settings[key] ?? [], seedSettings[key] ?? [], managed,
      state.removed?.[key] ?? [], recovering);
    if (merged.list.length > 0 || settings[key] !== undefined) settings[key] = merged.list;
    nextState.lists[key] = merged.managed;
    nextState.removed[key] = merged.removed;
  }

  const PAIR = ["defaultProvider", "defaultModel"];
  for (const [key, value] of Object.entries(seedSettings)) {
    if (key === "compaction" || PAIR.includes(key) || LISTS.includes(key)) continue;
    if (!(key in settings)) settings[key] = value;
  }
  if (PAIR.every((k) => !(k in settings))) {
    for (const k of PAIR) if (k in seedSettings) settings[k] = seedSettings[k];
  }
  const overrides = seedSettings.compaction?.modelOverrides ?? {};
  if (Object.keys(overrides).length > 0) {
    settings.compaction ??= {};
    settings.compaction.modelOverrides ??= {};
    for (const [model, override] of Object.entries(overrides)) {
      if (!(model in settings.compaction.modelOverrides)) settings.compaction.modelOverrides[model] = override;
    }
  }

  mkdirSync(agentDir, { recursive: true });
  writeAtomic(modelsPath, models);
  writeAtomic(statePath, { ...state, version: 1, removed: nextState.removed, pending: nextState.lists });
  writeAtomic(settingsPath, settings);
  writeAtomic(statePath, nextState);
  console.log(`seed-config: providers ${Object.keys(seedModels.providers).join(", ")} merged into ${modelsPath}; settings defaults applied where absent`);
} catch (err) {
  console.error(`seed-config: ${err.message}`);
  process.exit(1);
}
