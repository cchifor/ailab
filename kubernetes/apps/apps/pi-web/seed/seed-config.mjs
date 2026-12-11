// pi-web boot seed: node seed-config.mjs <agentDir> <seedDir>
//
// Runs as the pod's `seed-config` init container on EVERY boot, over the volume the owner also edits
// through pi-web's Models panel (deployment.yaml). Two jobs, each limited to what this repo owns:
//
//   models.json   the three llm-router providers in <seedDir>/models.router.json REPLACE the
//                 same-named keys; every other provider and top-level key is left exactly as found.
//   settings.json each top-level key of <seedDir>/settings.defaults.json is set only where ABSENT, and
//                 compaction.modelOverrides entries are added only where absent: a default model or an
//                 override the owner chose later is never overwritten.
//
// Both files are parsed before either is written. A file that does not parse, or is not a JSON
// object, stops the pod with a message naming it: the owner's hand edit is never replaced by a seed.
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

function readObject(path, { optional }) {
  if (optional && !existsSync(path)) return {};
  let value;
  try {
    value = JSON.parse(readFileSync(path, "utf8"));
  } catch (err) {
    throw new Error(`${path}: not valid JSON (${err.message}); fix or remove it, nothing was written`);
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
  const models = readObject(modelsPath, { optional: true });
  const settings = readObject(settingsPath, { optional: true });

  if (models.providers !== undefined && !isObject(models.providers)) {
    throw new Error(`${modelsPath}: "providers" is not an object; nothing was written`);
  }
  if (settings.compaction !== undefined && !isObject(settings.compaction)) {
    throw new Error(`${settingsPath}: "compaction" is not an object; nothing was written`);
  }
  if (settings.compaction?.modelOverrides !== undefined && !isObject(settings.compaction.modelOverrides)) {
    throw new Error(`${settingsPath}: "compaction.modelOverrides" is not an object; nothing was written`);
  }

  models.providers = { ...(models.providers ?? {}), ...seedModels.providers };

  for (const [key, value] of Object.entries(seedSettings)) {
    if (key === "compaction") continue;
    if (!(key in settings)) settings[key] = value;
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
  writeAtomic(settingsPath, settings);
  console.log(`seed-config: providers ${Object.keys(seedModels.providers).join(", ")} merged into ${modelsPath}; settings defaults applied where absent`);
} catch (err) {
  console.error(`seed-config: ${err.message}`);
  process.exit(1);
}
