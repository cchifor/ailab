// Offline proof of the fail-closed behaviour, with fake runners. It never contacts the cluster.
//   docker compose run --rm --no-deps tests node check-guards.mjs     (or: node check-guards.mjs)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join} from 'node:path';
import {scanActivity, restartThroughZero} from './guards.mjs';
import {cleanup, MISSIONS_DIR, MISSIONS_JS, missionPointer, RUN, CWD, SESSION_DIR} from './support.mjs';

const fail = msg => () => { throw new Error(msg); };
const recorder = (failing = {}) => {
  const calls = [];
  const kubectl = args => {
    const key = args[0] === 'scale' ? `scale ${args[2]}` : args[0] === 'rollout' ? 'rollout' : args[0];
    calls.push(key);
    if (failing[key]) throw new Error(failing[key]);
    return args[0] === 'get' ? '' : 'ok';
  };
  return {calls, kubectl};
};
let n = 0;
const check = (name, fn) => { fn(); console.log(`ok ${++n} ${name}`); };

// (a) the deployment is always scaled back to 1 and waited for
check('a1 wait fails -> replicas restored to 1, rollout awaited, test error is the wait error', () => {
  const r = recorder({wait: 'timed out waiting for the condition on pods/pi-web-x'});
  assert.throws(() => restartThroughZero(r.kubectl), /timed out waiting/);
  assert.deepEqual(r.calls, ['scale --replicas=0', 'wait', 'get', 'scale --replicas=1', 'rollout'].filter(c => c !== 'get'));
});
check('a2 scale-down itself errors -> still scaled back to 1', () => {
  const r = recorder({'scale --replicas=0': 'connection reset'});
  assert.throws(() => restartThroughZero(r.kubectl), /connection reset/);
  assert.ok(r.calls.includes('scale --replicas=1') && r.calls.includes('rollout'));
});
check('a3 old pod still listed -> restored, error names the pod', () => {
  const calls = [];
  const kubectl = args => { calls.push(args[0] === 'scale' ? `scale ${args[2]}` : args[0]); return args[0] === 'get' ? 'pod/pi-web-old' : 'ok'; };
  assert.throws(() => restartThroughZero(kubectl), /old pod still present/);
  assert.ok(calls.includes('scale --replicas=1'));
});
check('a4 restore fails too -> loud RESTORE FAILED error with the manual command and the first error', () => {
  const r = recorder({wait: 'timed out', rollout: 'deadline exceeded'});
  assert.throws(() => restartThroughZero(r.kubectl), e => /RESTORE FAILED/.test(e.message) && /--replicas=1/.test(e.message) && /timed out/.test(e.message));
});
check('a5 happy path restarts once, no error', () => {
  const r = recorder({wait: undefined});
  restartThroughZero(r.kubectl);
  assert.deepEqual(r.calls, ['scale --replicas=0', 'wait', 'get', 'scale --replicas=1', 'rollout']);
});
check('a6 "no matching resources" on wait is not an error', () => {
  const r = recorder({wait: 'error: no matching resources found'});
  restartThroughZero(r.kubectl);
  assert.ok(r.calls.includes('rollout'));
});

// (b) a failed scan is "not safe", never "no activity"
check('b1 exec error -> ok:false with a reason (restart is skipped)', () => {
  const s = scanActivity(fail('Unable to connect to the server: dial tcp 192.168.0.40:6443: i/o timeout'), 'pw-x');
  assert.equal(s.ok, false);
  assert.match(s.reason, /not safe/);
});
check('b2 find error (non-zero exit) -> ok:false', () => {
  assert.equal(scanActivity(fail('find: /home/node/.pi/agent/sessions: No such file or directory (exit 1)'), 'pw-x').ok, false);
});
check('b3 clean scan -> ok, nothing busy', () => assert.deepEqual(scanActivity(() => '', 'pw-x'), {ok: true, busy: []}));
check('b4 another session -> ok, busy listed', () => {
  const s = scanActivity(() => '/home/node/.pi/agent/sessions/--a--/x.jsonl\n', 'pw-x');
  assert.equal(s.ok, true);
  assert.deepEqual(s.busy, ['--a--/x.jsonl']);
});

// (c) cleanup that cannot verify fails, with the run id and the paths
const run = async (name, fn) => { await fn(); console.log(`ok ${++n} ${name}`); };
await run('c1 every exec fails -> cleanup reports failure with run id, paths and the by-hand steps', async () => {
  const problems = await cleanup(null, [], {exec: fail('Unable to connect to the server')});
  const text = problems.join('\n');
  assert.ok(problems.length > 0);
  assert.ok(text.includes(RUN) && text.includes(CWD) && text.includes(SESSION_DIR) && /CLEANUP NOT VERIFIED/.test(text));
});
await run('c2 pod answers an empty, clean state -> no problems', async () => {
  const exec = s => (s.includes('echo yes') ? 'no' : '');
  assert.deepEqual(await cleanup(null, [], {exec}), []);
});
await run('c3 pod says the folder is still there -> failure', async () => {
  const exec = s => (s.includes('echo yes') ? 'yes' : '');
  const problems = await cleanup(null, [], {exec});
  assert.ok(problems.some(p => p.startsWith('still present')));
});
await run('c4 the run\'s pi-subagents mission records cannot be removed -> failure; only this cwd\'s are touched', async () => {
  const seen = [];
  const exec = s => {
    if (s.startsWith('node -e ') && s.includes('missions')) { seen.push(s); throw new Error('Command terminated with exit code 1'); }
    return s.includes('echo yes') ? 'no' : '';
  };
  const problems = await cleanup(null, [], {exec});
  assert.ok(problems.some(p => p.startsWith('remove the run\'s pi-subagents mission records')), problems.join('\n'));
  assert.equal(seen.length, 1);
  assert.ok(seen[0].endsWith(` ${CWD}`), 'the step is given this run\'s working directory and nothing else');
});
await run('c5 the mission-records script removes this cwd\'s project folder and pointers, and nothing else', async () => {
  const root = mkdtempSync(join(tmpdir(), 'missions-'));
  const h = s => createHash('sha256').update(s).digest('hex');
  const put = (path, text = '{}') => { mkdirSync(dirname(path), {recursive: true}); writeFileSync(path, text); };
  const other = '/home/node/pi-cwd/20261211';
  for (const [cwd, id] of [[CWD, 'm-run-1'], [CWD, 'm-run-2'], [other, 'm-owner']]) {
    put(join(root, 'projects', h(cwd), `${id}.json`));
    put(join(root, 'projects', h(cwd), id, 'state.json'));
    put(join(root, 'index', `${h(`${cwd}\0${id}`)}.json`));
  }
  // a mission of this run known only by its folder (its record file already gone): its pointer goes too
  put(join(root, 'projects', h(CWD), 'm-run-3', 'state.json'));
  put(join(root, 'index', `${h(`${CWD}\0m-run-3`)}.json`));
  execFileSync(process.execPath, ['-e', MISSIONS_JS, CWD, root]);
  assert.equal(existsSync(join(root, 'projects', h(CWD))), false);
  assert.deepEqual(readdirSync(join(root, 'index')), [`${h(`${other}\0m-owner`)}.json`]);
  assert.ok(existsSync(join(root, 'projects', h(other), 'm-owner.json')));
  execFileSync(process.execPath, ['-e', MISSIONS_JS, CWD, root]);   // nothing left to remove: still exit 0
  rmSync(root, {recursive: true, force: true});
});
await run('c6 the run\'s mission folder is verified gone like the cwd and the session folder', async () => {
  assert.equal(MISSIONS_DIR, `/home/node/.pi/agent/missions/projects/${createHash('sha256').update(CWD).digest('hex')}`);
  const exec = s => (s.includes('echo yes') ? (s.includes(MISSIONS_DIR) ? 'yes' : 'no') : '');
  const problems = await cleanup(null, [], {exec});
  assert.ok(problems.includes(`still present: ${MISSIONS_DIR}`), problems.join('\n'));
  assert.ok(problems.some(p => /CLEANUP NOT VERIFIED/.test(p) && p.includes(MISSIONS_DIR)), 'the by-hand steps name it');
});
await run('c7 missionPointer() names the global-index pointer as pi-subagents\' store does (sha256 of cwd, NUL, id)', async () => {
  const want = `/home/node/.pi/agent/missions/index/${createHash('sha256').update(`${CWD}\0m-1`).digest('hex')}.json`;
  assert.equal(missionPointer('m-1'), want);
});
console.log(`all ${n} checks passed`);
