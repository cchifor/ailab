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
//                 `subagents.agentOverrides` is managed the same way per agent, and only that key of `subagents`
//                 is seeded (R19).
//   extensions/subagent/config.json  pi-subagents' restrictions from <seedDir>/subagent.config.json, managed per
//                 top-level key with the same rules (R19). No file is written when the seed has none.
//   agents/settings.json  pi-web's built-in `Agent` tool (its switch `builtInEnabled` and its per-parent limit
//                 `maxConcurrent`), from <seedDir>/agents.settings.json, managed per top-level key with the same rules
//                 (ADR 0048). The seed holds only `maxConcurrent`: the switch stays the owner's (Settings > Agents).
//                 pi-web reads this file with a plain JSON.parse and treats any failure as "built-in subagents off",
//                 so the seed reads it the same strict way, writes strict JSON with `version: 1`, and leaves a file
//                 that does not parse that way, is not an object, or has another version untouched, logged by name
//                 (the boot goes on: pi-web already reads that file as "off"). An empty file counts as absent.
//   AGENTS.md     the global context file Pi adds to every session, from <seedDir>/agents.global.md: one paragraph on
//                 which subagent tool to use (ADR 0048). Managed as one entry holding the whole text: upgraded only
//                 while it still holds the text the seed wrote; an owner's edit is kept, a deletion sticks.
//                 Writes go models.json, the state with `pending` (the new managed lists), settings.json, the
//                 subagent config, the agents settings, AGENTS.md, the final state: a boot that finds `pending` (a
//                 crash between them) treats both lists as managed and infers no owner removal, so it converges
//                 whichever of the writes happened. The `pending` write keeps every entry already recorded, so a
//                 second crash loses no ownership either.
//   The log names (by key, never by value) every restriction key that is the owner's: a seed default the owner,
//                 or the model through its write tool, changed or removed, or that was there before the seed. The
//                 seed cannot tell the two apart; the line makes the drift visible (ADR 0048).
//
// models.json, settings.json and the subagent config are read the way Pi reads them (coding-agent utils/json.ts and
// utils/text.ts): a leading BOM, `//` line comments and trailing commas are accepted, and an empty file is {}. The
// rewrite keeps the data and drops the comments. All are parsed before any is written. A file that still does not
// parse, or is not a JSON object, stops the pod with a message naming it: the owner's hand edit is never replaced by
// a seed (docs/runbooks/pi-web.md, "The pod is stuck in Init").
// Writes are atomic (temp file + rename in the same directory) with mode 0600, because these files
// sit beside auth.json and models.json resolves the router key. Output is stable, so a second boot
// with the same inputs rewrites identical bytes.
// The planning step (seedPlan) is pure and exported, so the tests can stop between the writes; the script runs
// only when it is the program started (the init container runs it through the ConfigMap's symlinks).
import { closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, realpathSync, renameSync, rmSync, writeSync }
  from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const LISTS = ["extensions", "packages"];
// Objects managed per key, as lists of {key, value} entries in the state file.
const OVERRIDES = "subagents.agentOverrides";
const CONFIG = "subagent-config";
const AGENTS = "agents-settings";
const AGENTS_MD = "agents-md";
const KEYED = [OVERRIDES, CONFIG, AGENTS, AGENTS_MD];
const STATE_LISTS = [...LISTS, ...KEYED];
const CONFIG_FILE = join("extensions", "subagent", "config.json");
const AGENTS_FILE = join("agents", "settings.json");
const AGENTS_MD_FILE = "AGENTS.md";
const STATE = "pi-web-seed-state.json";

// An entry's identity: a package by its npm name or its whole source, an extension by its path.
function entryKey(list, entry) {
  if (KEYED.includes(list)) return isObject(entry) ? String(entry.key) : JSON.stringify(entry);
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
const toEntries = (object) => Object.entries(object ?? {}).map(([key, value]) => ({ key, value }));
const fromEntries = (entries) => Object.fromEntries(entries.map((e) => [e.key, e.value]));

// One managed list. `current`: the owner's file; `defaults`: this seed's; `managed`: the entries the seed wrote
// last time; `removed`: keys of managed entries the owner deleted. Returns the new list and state.
function mergeList(list, current, defaults, managed, removed, recovering) {
  const isManaged = (entry) => managed.some((m) => same(m, entry));
  const wanted = new Map(defaults.map((d) => [entryKey(list, d), d]));
  // A package the owner has an entry of their own for is the owner's: the seed's copy of it goes.
  const ownerKeys = new Set(current.filter((c) => !isManaged(c)).map((c) => entryKey(list, c)));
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
    const key = entryKey(list, entry);
    if (ownerKeys.has(key)) continue;                              // the owner's own entry wins
    const want = wanted.get(key);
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

// Where a JSON.parse failure is, without the parser's message: V8 quotes the text around the error, and a provider
// the owner added may hold a literal key. These lines go to the cluster's logs.
function parseErrorAt(err) {
  const where = /position (\d+)(?: \(line (\d+) column (\d+)\))?/.exec(err.message);
  return !where ? "" : where[2] ? ` at line ${where[2]} column ${where[3]}` : ` at character ${where[1]}`;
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
    throw new Error(`${path}: not valid JSON${parseErrorAt(err)} (the parser's message is not shown: it quotes the ` +
      "file); fix or remove it, nothing was written");
  }
  if (!isObject(value)) throw new Error(`${path}: expected a JSON object; nothing was written`);
  return value;
}

// agents/settings.json the way pi-web reads it (lib/subagent-settings.ts): a plain JSON.parse of the whole file, so a
// BOM, a comment or a trailing comma is a failure, which pi-web reads as "built-in subagents off". Never throws: a
// problem is returned, and the seed then leaves the file alone. Empty or missing: absent.
function readStrictObject(path) {
  const absent = { value: {}, present: false, exists: existsSync(path), problem: null };
  if (!absent.exists) return absent;
  const text = readFileSync(path, "utf8");
  if (text.trim() === "") return absent;
  let value;
  try {
    value = JSON.parse(text);
  } catch (err) {
    return { ...absent, problem: `not valid JSON as pi-web reads it${parseErrorAt(err)} (the parser's message is ` +
      "not shown: it quotes the file)" };
  }
  if (!isObject(value)) return { ...absent, problem: "not a JSON object" };
  if (value.version !== undefined && value.version !== 1) return { ...absent, problem: "has a version other than 1" };
  return { value, present: true, exists: true, problem: null };
}

function writeTextAtomic(path, text) {
  const tmp = `${path}.seed-${process.pid}.tmp`;
  const fd = openSync(tmp, "w", 0o600);
  try {
    writeSync(fd, text);
    fsyncSync(fd); // a power cut must not leave a renamed, empty file
  } finally {
    closeSync(fd);
  }
  renameSync(tmp, path);
}
const writeAtomic = (path, value) => writeTextAtomic(path, JSON.stringify(value, null, 2) + "\n");
const readText = (path) => (existsSync(path) ? readFileSync(path, "utf8") : null);

// A file that is gone or holds nothing (an owner reset, a repair, a power cut) says nothing about removals.
function hasContent(path) {
  if (!existsSync(path)) return false;
  return readFileSync(path, "utf8").replace(/^\uFEFF/, "").trim() !== "";
}
/** Reads a seed's inputs; throws (naming the file, never quoting it) when one is unreadable. */
export function readSeedInputs(agentDir, seedDir) {
  const paths = {
    models: join(agentDir, "models.json"),
    settings: join(agentDir, "settings.json"),
    state: join(agentDir, STATE),
    subagentConfig: join(agentDir, CONFIG_FILE),
    agentsSettings: join(agentDir, AGENTS_FILE),
    agentsMd: join(agentDir, AGENTS_MD_FILE),
  };
  const agents = readStrictObject(paths.agentsSettings);
  return {
    paths,
    seedModels: readObject(join(seedDir, "models.router.json"), { optional: false }),
    seedSettings: readObject(join(seedDir, "settings.defaults.json"), { optional: false }),
    models: readObject(paths.models, { optional: true }),
    settings: readObject(paths.settings, { optional: true }),
    state: readObject(paths.state, { optional: true }),
    seedSubagentConfig: readObject(join(seedDir, "subagent.config.json"), { optional: true }),
    subagentConfig: readObject(paths.subagentConfig, { optional: true }),
    subagentConfigExists: existsSync(paths.subagentConfig),
    settingsPresent: hasContent(paths.settings),
    configPresent: hasContent(paths.subagentConfig),
    seedAgentsSettings: readObject(join(seedDir, "agents.settings.json"), { optional: true }),
    agentsSettings: agents.value,
    agentsSettingsExists: agents.exists,
    agentsSettingsPresent: agents.present,
    agentsSettingsProblem: agents.problem,
    seedAgentsMd: readText(join(seedDir, "agents.global.md")),
    agentsMd: readText(paths.agentsMd),
  };
}

/**
 * What the seed writes, in order: models, pendingState, settings, subagentConfig, agentsSettings, agentsMd (or
 * removeAgentsMd: delete the seed's own copy), finalState (a file is null when it is not written), and `notes`, the
 * lines it logs. Pure; throws before any write.
 */
export function seedPlan({ paths, seedModels, seedSettings, models, settings, state, seedSubagentConfig = {},
  subagentConfig = {}, subagentConfigExists = false, settingsPresent = true, configPresent = true,
  seedAgentsSettings = {}, agentsSettings = {}, agentsSettingsExists = false, agentsSettingsPresent = true,
  agentsSettingsProblem = null, seedAgentsMd = null, agentsMd = null }) {
  models = structuredClone(models);
  settings = structuredClone(settings);
  const notes = [];
  if (models.providers !== undefined && !isObject(models.providers)) {
    throw new Error(`${paths.models}: "providers" is not an object; nothing was written`);
  }
  if (settings.compaction !== undefined && !isObject(settings.compaction)) {
    throw new Error(`${paths.settings}: "compaction" is not an object; nothing was written`);
  }
  if (settings.compaction?.modelOverrides !== undefined && !isObject(settings.compaction.modelOverrides)) {
    throw new Error(`${paths.settings}: "compaction.modelOverrides" is not an object; nothing was written`);
  }
  if (settings.subagents !== undefined && !isObject(settings.subagents)) {
    throw new Error(`${paths.settings}: "subagents" is not an object; nothing was written`);
  }
  if (settings.subagents?.agentOverrides !== undefined && !isObject(settings.subagents.agentOverrides)) {
    throw new Error(`${paths.settings}: "subagents.agentOverrides" is not an object; nothing was written`);
  }
  for (const part of ["lists", "removed", "pending"]) {
    if (state[part] !== undefined && !isObject(state[part])) {
      throw new Error(`${paths.state}: "${part}" is not an object; fix or remove the file, nothing was written`);
    }
  }
  for (const key of LISTS) {
    if (settings[key] !== undefined && !Array.isArray(settings[key])) {
      throw new Error(`${paths.settings}: "${key}" is not a list; nothing was written`);
    }
    if (seedSettings[key] !== undefined && !Array.isArray(seedSettings[key])) {
      throw new Error(`settings.defaults.json: "${key}" is not a list; nothing was written`);
    }
  }
  for (const key of STATE_LISTS) {
    const lists = [state.lists?.[key], state.removed?.[key], state.pending?.[key]];
    if (lists.some((l) => l !== undefined && !Array.isArray(l))) {
      throw new Error(`${paths.state}: "${key}" is not a list; fix or remove the file, nothing was written`);
    }
  }
  if (Object.keys(state).length > 0 && state.version !== 1) {
    throw new Error(`${paths.state}: unknown version ${JSON.stringify(state.version)}; nothing was written`);
  }
  const recovering = state.pending !== undefined;

  models.providers = { ...(models.providers ?? {}), ...seedModels.providers };

  const nextState = { version: 1, lists: {}, removed: {} };
  const recorded = {};
  const stateless = Object.keys(state).length === 0;
  // Everything recorded as the seed's: after a crash, both the old lists and the pending ones. Without a state file
  // (first boot, or the file was lost), an entry equal to a current default is the seed's again.
  const recordedFor = (key, current, defaults) => {
    const managed = [];
    const known = stateless ? defaults.filter((d) => current.some((c) => same(c, d)))
      : [...(state.lists?.[key] ?? []), ...(state.pending?.[key] ?? [])];
    for (const m of known) {
      if (!managed.some((x) => same(x, m))) managed.push(m);
    }
    return managed;
  };
  // `label` (for the restriction files): name each seed default that ends up the owner's, by key only.
  const merge = (key, current, defaults, filePresent, label) => {
    const managed = recordedFor(key, current, defaults);
    recorded[key] = managed;
    const merged = mergeList(key, current, defaults, managed, state.removed?.[key] ?? [], recovering || !filePresent);
    nextState.lists[key] = merged.managed;
    nextState.removed[key] = merged.removed;
    if (label) {
      const seeds = new Set(merged.managed.map((e) => entryKey(key, e)));
      const live = new Map(merged.list.map((e) => [entryKey(key, e), e]));
      for (const d of defaults) {
        const name = entryKey(key, d);
        if (seeds.has(name)) continue;
        notes.push(!live.has(name) ? `seed-config: ${label} "${name}" was removed by the owner and stays removed`
          : `seed-config: ${label} "${name}" is the owner's and kept` +
            (same(live.get(name), d) ? "" : " (it differs from the seed default)"));
      }
    }
    return merged.list;
  };
  for (const key of LISTS) {
    const list = merge(key, settings[key] ?? [], seedSettings[key] ?? [], settingsPresent);
    if (list.length > 0 || settings[key] !== undefined) settings[key] = list;
  }
  const overrides = merge(OVERRIDES, toEntries(settings.subagents?.agentOverrides),
    toEntries(seedSettings.subagents?.agentOverrides), settingsPresent, "settings.json subagents.agentOverrides");
  if (overrides.length > 0 || settings.subagents?.agentOverrides !== undefined) {
    settings.subagents = { ...(settings.subagents ?? {}), agentOverrides: fromEntries(overrides) };
  }
  if (!isObject(subagentConfig)) {
    throw new Error(`${paths.subagentConfig}: expected a JSON object; nothing was written`);
  }
  const config = merge(CONFIG, toEntries(subagentConfig), toEntries(seedSubagentConfig), configPresent,
    "extensions/subagent/config.json key");
  const nextConfig = config.length > 0 || subagentConfigExists ? fromEntries(config) : null;

  let nextAgents = null;
  if (agentsSettingsProblem) {
    // Untouched, and so is its ownership record: once the owner repairs the file, the seed's keys are still its own.
    notes.push(`seed-config: ${paths.agentsSettings}: ${agentsSettingsProblem}; left untouched (pi-web reads it as ` +
      "built-in subagents off). Fix or remove it, then set Settings > Agents again (docs/runbooks/pi-web.md)");
    recorded[AGENTS] = recordedFor(AGENTS, [], []);
    nextState.lists[AGENTS] = recorded[AGENTS];
    nextState.removed[AGENTS] = [...(state.removed?.[AGENTS] ?? [])];
  } else {
    const agents = merge(AGENTS, toEntries(agentsSettings), toEntries(seedAgentsSettings), agentsSettingsPresent,
      "agents/settings.json key");
    if (agents.length > 0 || agentsSettingsExists) {
      const out = fromEntries(agents);
      nextAgents = "version" in out ? out : { version: 1, ...out }; // pi-web's own setter writes version 1
    }
  }

  // The global AGENTS.md, one managed entry holding the whole text. The seed writes it atomically, so a missing file
  // after the seed wrote it is the owner's deletion (it stays deleted), not a power cut; any other text is the owner's.
  const asEntry = (text) => (text === null ? [] : [{ key: AGENTS_MD_FILE, value: text }]);
  const md = merge(AGENTS_MD, asEntry(agentsMd), asEntry(seedAgentsMd), true, "global file");
  const nextAgentsMd = md.length > 0 ? md[0].value : null;
  const removeAgentsMd = agentsMd !== null && nextAgentsMd === null; // the seed's own file, which the seed dropped

  const PAIR = ["defaultProvider", "defaultModel"];
  for (const [key, value] of Object.entries(seedSettings)) {
    if (key === "compaction" || key === "subagents" || PAIR.includes(key) || LISTS.includes(key)) continue;
    if (!(key in settings)) settings[key] = value;
  }
  if (PAIR.every((k) => !(k in settings))) {
    for (const k of PAIR) if (k in seedSettings) settings[k] = seedSettings[k];
  }
  const modelOverrides = seedSettings.compaction?.modelOverrides ?? {};
  if (Object.keys(modelOverrides).length > 0) {
    settings.compaction ??= {};
    settings.compaction.modelOverrides ??= {};
    for (const [model, override] of Object.entries(modelOverrides)) {
      if (!(model in settings.compaction.modelOverrides)) settings.compaction.modelOverrides[model] = override;
    }
  }

  // The pending state keeps every entry recorded so far as the seed's, so a crash during this boot (even one
  // that is itself a recovery) still recognizes them.
  const pendingState = { version: 1, lists: recorded, removed: nextState.removed, pending: nextState.lists };
  return { models, settings, subagentConfig: nextConfig, agentsSettings: nextAgents, agentsMd: nextAgentsMd,
    removeAgentsMd, pendingState, finalState: nextState, notes };
}

function main(agentDir, seedDir) {
  const inputs = readSeedInputs(agentDir, seedDir);
  const plan = seedPlan(inputs);
  mkdirSync(agentDir, { recursive: true });
  writeAtomic(inputs.paths.models, plan.models);
  writeAtomic(inputs.paths.state, plan.pendingState);
  writeAtomic(inputs.paths.settings, plan.settings);
  if (plan.subagentConfig !== null) {
    mkdirSync(join(agentDir, "extensions", "subagent"), { recursive: true });
    writeAtomic(inputs.paths.subagentConfig, plan.subagentConfig);
  }
  if (plan.agentsSettings !== null) {
    mkdirSync(join(agentDir, "agents"), { recursive: true });
    writeAtomic(inputs.paths.agentsSettings, plan.agentsSettings);
  }
  if (plan.agentsMd !== null) writeTextAtomic(inputs.paths.agentsMd, plan.agentsMd);
  else if (plan.removeAgentsMd) rmSync(inputs.paths.agentsMd, { force: true });
  writeAtomic(inputs.paths.state, plan.finalState);
  for (const note of plan.notes) console.log(note);
  console.log(`seed-config: providers ${Object.keys(inputs.seedModels.providers).join(", ")} merged into ` +
    `${inputs.paths.models}; settings defaults applied where absent`);
}

const started = (() => {
  try {
    return !!process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
})();
if (started) {
  const [agentDir, seedDir] = process.argv.slice(2);
  if (!agentDir || !seedDir) {
    console.error("usage: node seed-config.mjs <agentDir> <seedDir>");
    process.exit(2);
  }
  try {
    main(agentDir, seedDir);
  } catch (err) {
    console.error(`seed-config: ${err.message}`);
    process.exit(1);
  }
}
