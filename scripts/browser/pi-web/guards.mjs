// Fail-closed helpers, written against injected runners so check-guards.mjs can prove them with fakes
// (never against the live deployment). `exec(script)` runs a shell script in the pod and THROWS on any failure
// (unreachable API server, exec error, non-zero exit); `kubectl(args)` does the same for a kubectl call.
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
