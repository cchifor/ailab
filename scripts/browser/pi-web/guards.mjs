// Fail-closed helpers, written against injected runners so check-guards.mjs can prove them with fakes
// (never against the live deployment). `exec(script)` runs a shell script in the pod and THROWS on any failure
// (unreachable API server, exec error, non-zero exit); `kubectl(args)` does the same for a kubectl call.
import {readFileSync} from 'node:fs';

export const SESSIONS = '/home/node/.pi/agent/sessions';

// Is another session in use? ok:false means the scan itself failed: the caller must not restart.
export function scanActivity(exec, mark) {
  let out;
  try {
    // No pipe, so a find failure is the command's own failure.
    out = exec(`find ${SESSIONS} -name '*.jsonl' -mmin -15 -not -path '*--home-node-pi-cwd-${mark}--*' -print`);
  } catch (e) {
    return {ok: false, reason: `activity scan failed, so the restart is not safe: ${String(e.message).split('\n')[0]}`};
  }
  return {ok: true, busy: out.split('\n').filter(Boolean).map(p => p.replace(`${SESSIONS}/`, ''))};
}

// Restart as docs/runbooks/pi-web.md says (through zero). Whatever happens after the scale-down, the deployment is
// scaled back to 1 and waited for; a failed restore is its own loud error and the test still fails.
export function restartThroughZero(kubectl) {
  let primary = null;
  try {
    kubectl(['scale', 'deploy/pi-web', '--replicas=0']);
    try {
      kubectl(['wait', '--for=delete', 'pod', '-l', 'app=pi-web', '--timeout=90s'], {timeout: 120000});
    } catch (e) {
      if (!/no matching resources/i.test(String(e.message))) throw e; // already gone is fine, anything else is not
    }
    const left = kubectl(['get', 'pods', '-l', 'app=pi-web', '-o', 'name']);
    if (left !== '') throw new Error(`old pod still present after wait: ${left}`);
  } catch (e) {
    primary = e;
  }
  try {
    kubectl(['scale', 'deploy/pi-web', '--replicas=1']);
    kubectl(['rollout', 'status', 'deploy/pi-web', '--timeout=300s'], {timeout: 330000});
  } catch (restore) {
    throw new Error(`RESTORE FAILED: pi-web may be left at 0 replicas. Run by hand: kubectl --context admin@ai -n pi-web scale deploy/pi-web --replicas=1 (Flux also resets it at its next reconcile). Restore error: ${String(restore.message).split('\n')[0]}${primary ? `; the restart itself had failed first: ${primary.message}` : ''}`);
  }
  if (primary) throw primary;
}

// Command success is kept apart from the answer: these throw when the pod cannot be asked.
export const exists = (exec, path) => {
  const out = exec(`if [ -e ${path} ]; then echo yes; else echo no; fi`).trim();
  if (out !== 'yes' && out !== 'no') throw new Error(`unexpected answer checking ${path}: ${out.slice(0, 80)}`);
  return out === 'yes';
};
export const listDir = (exec, dir) => exec(`if [ -d ${dir} ]; then ls -1A ${dir}; fi`).split('\n').filter(Boolean);

// Remove test entries from `projectOrder` of pi-web's session UI state file (pi-web has no remove-project action;
// the app adds the entry when the sidebar draws a project that has sessions). The work is state-script.cjs, run in
// the pod under the app's own lock with an atomic rename (its header says how the app writes the file).
//   mode 'run'       : this run's own entry (opts.mark = pw-<run id>)
//   mode 'leftovers' : every entry of the form /home/node/pi-cwd/pw-<id> whose directories no longer exist
// Throws on any failure or on a result that does not verify (an entry still there, or the kept entries changed).
// Returns counts and hashes only, never a path. opts.state/cwdRoot/sessions/lockWaitMs exist for the offline checks.
const STATE_SCRIPT = readFileSync(new URL('./state-script.cjs', import.meta.url), 'utf8').replace(/\r\n/g, '\n');
const sq = v => `'${String(v).replace(/'/g, `'\\''`)}'`;
export function cleanProjectOrder(exec, {mode, mark = '', dry = false, state, cwdRoot, sessions, lockWaitMs, staleMs, holdMs, lockfile} = {}) {
  const env = [`PW_MODE=${sq(mode)}`, `PW_MARK=${sq(mark)}`, `PW_DRY=${dry ? 1 : 0}`];
  if (state) env.push(`PW_STATE=${sq(state)}`);
  if (cwdRoot) env.push(`PW_CWD_ROOT=${sq(cwdRoot)}`);
  if (sessions) env.push(`PW_SESSIONS=${sq(sessions)}`);
  if (lockWaitMs !== undefined) env.push(`PW_LOCK_WAIT_MS=${lockWaitMs}`);
  if (lockfile) env.push(`PW_LOCKFILE_MODULE=${sq(lockfile)}`);
  if (staleMs) env.push(`PW_LOCK_STALE_MS=${staleMs}`);
  if (holdMs) env.push(`PW_TEST_HOLD_MS=${holdMs}`);
  const b64 = Buffer.from(STATE_SCRIPT).toString('base64');
  let raw;
  try {
    raw = exec(`${env.join(' ')} node -e 'eval(Buffer.from("${b64}","base64").toString())'`);
  } catch (e) {
    const why = String(e.stderr || e.message).split('\n').filter(l => /state-cleanup|lock|kubectl/i.test(l) && !l.includes('base64'))[0] || String(e.stderr || e.message).split('\n')[0];
    throw new Error(`state cleanup failed: ${why.slice(0, 300)}`);
  }
  let r;
  try { r = JSON.parse(raw.trim().split('\n').at(-1)); } catch { throw new Error(`state cleanup gave an unreadable answer: ${raw.slice(0, 80)}`); }
  if (!r || r.ok !== true) throw new Error('state cleanup did not report success');
  if (!dry && r.remaining !== 0) throw new Error(`state cleanup: ${r.remaining} entries still in projectOrder`);
  if (!dry && r.hashBefore !== r.hashAfter) throw new Error('state cleanup: the entries that had to stay changed (hash differs)');
  return r;
}
