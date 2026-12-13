// Remove test entries from `projectOrder` of pi-web's session UI state file, by hand. Needs only node and kubectl
// (no browser); run it in the suite's compose image: docker compose run --rm --no-deps tests node state-cleanup.mjs ...
// The work is state-script.cjs, run in the pod under the app's own lock (see its header).
//   state-cleanup.mjs --run pw-<run id> [--execute]   one run's entry (the suite does this itself at the end)
//   state-cleanup.mjs --leftovers [--execute]         every /home/node/pi-cwd/pw-<id> entry left by older runs
// Without --execute it is a dry run. It prints counts and hashes only, never a path. Entries whose working directory or
// session folder still exists (a run in progress) and anything that is not exactly a run path are left alone.
import {execFileSync} from 'node:child_process';
import {cleanProjectOrder} from './guards.mjs';

const args = process.argv.slice(2);
const execute = args.includes('--execute');
const runIdx = args.indexOf('--run');
const mark = runIdx >= 0 ? args[runIdx + 1] : '';
const leftovers = args.includes('--leftovers');
if (leftovers === (runIdx >= 0) || args.some(a => !['--execute', '--leftovers', '--run', mark].includes(a))) {
  console.error('usage: node state-cleanup.mjs (--run pw-<run id> | --leftovers) [--execute]');
  process.exit(2);
}
const exec = script => execFileSync('kubectl', ['--context', 'admin@ai', '-n', 'pi-web', 'exec', 'deploy/pi-web', '-c', 'pi-web', '--', 'sh', '-c', script],
  {encoding: 'utf8', timeout: 60000, stdio: ['ignore', 'pipe', 'pipe']});
const r = cleanProjectOrder(exec, {mode: leftovers ? 'leftovers' : 'run', mark, dry: !execute});
console.log(`${execute ? 'EXECUTED' : 'DRY RUN (add --execute to write)'}: ${r.mode}`);
console.log(`projectOrder entries before=${r.before} to-remove=${r.removed} after=${r.after} left-in-use=${r.skippedLive} unrecognised=${r.unrecognised}`);
console.log(`sha256 of the entries that stay: before=${r.hashBefore} after=${r.hashAfter} ${r.hashBefore === r.hashAfter ? 'MATCH' : 'DIFFERENT'}`);
