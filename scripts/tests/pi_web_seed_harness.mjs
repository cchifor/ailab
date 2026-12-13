// Test harness for kubernetes/apps/apps/pi-web/seed/seed-config.mjs: runs its pure planning step (seedPlan) on the
// files of an agent dir and a seed dir and prints what the seed WOULD write, so a test can publish only some of the
// writes: a crash between them.
//   node pi_web_seed_harness.mjs <seed-config.mjs> <agentDir> <seedDir>
//   -> {"models": {...}, "settings": {...}, "subagentConfig": {...}|null, "agentsSettings": {...}|null,
//       "pendingState": {...}, "finalState": {...}, "notes": [...]}
import { pathToFileURL } from "node:url";

const [script, agentDir, seedDir] = process.argv.slice(2);
const { seedPlan, readSeedInputs } = await import(pathToFileURL(script).href);
process.stdout.write(JSON.stringify(seedPlan(readSeedInputs(agentDir, seedDir))));
