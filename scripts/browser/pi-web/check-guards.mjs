// Offline proof of the fail-closed behaviour, with fake runners. It never contacts the cluster.
//   docker compose run --rm --no-deps tests node check-guards.mjs     (or: node check-guards.mjs)
import assert from 'node:assert/strict';
import {execFileSync, spawn} from 'node:child_process';
import {createRequire} from 'node:module';
import {mkdtempSync, mkdirSync, writeFileSync, readFileSync, readdirSync, existsSync, statSync, rmSync, utimesSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join} from 'node:path';
import {createHash} from 'node:crypto';
import {scanActivity, restartThroughZero, cleanProjectOrder as cleanReal} from './guards.mjs';
import {cleanup, MISSIONS_DIR, MISSIONS_JS, missionPointer, RUN, MARK, CWD, SESSION_DIR} from './support.mjs';

// What the in-pod state script prints when it succeeded (counts and hashes only, never paths).
const stateAnswer = (o = {}) => JSON.stringify({ok: true, mode: 'run', dry: false, before: 3, removed: 1, after: 2, remaining: 0, skippedLive: 0,
  unrecognised: 0, hashBefore: 'h', hashAfter: 'h', otherHashBefore: 'o', otherHashAfter: 'o', ...o});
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
  const exec = s => (s.includes('echo yes') ? 'no' : s.includes('PW_MODE') ? stateAnswer() : '');
  assert.deepEqual(await cleanup(null, [], {exec}), []);
});
await run('c3 pod says the folder is still there -> failure', async () => {
  const exec = s => (s.includes('echo yes') ? 'yes' : s.includes('PW_MODE') ? stateAnswer() : '');
  const problems = await cleanup(null, [], {exec});
  assert.ok(problems.some(p => p.startsWith('still present')));
});
await run('c4 the run\'s pi-subagents mission records cannot be removed -> failure; only this cwd\'s are touched', async () => {
  const seen = [];
  const exec = s => {
    if (s.startsWith('node -e ') && s.includes('missions')) { seen.push(s); throw new Error('Command terminated with exit code 1'); }
    return s.includes('echo yes') ? 'no' : s.includes('PW_MODE') ? stateAnswer() : '';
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
  const exec = s => (s.includes('echo yes') ? (s.includes(MISSIONS_DIR) ? 'yes' : 'no') : s.includes('PW_MODE') ? stateAnswer() : '');
  const problems = await cleanup(null, [], {exec});
  assert.ok(problems.includes(`still present: ${MISSIONS_DIR}`), problems.join('\n'));
  assert.ok(problems.some(p => /CLEANUP NOT VERIFIED/.test(p) && p.includes(MISSIONS_DIR)), 'the by-hand steps name it');
});
await run('c7 missionPointer() names the global-index pointer as pi-subagents\' store does (sha256 of cwd, NUL, id)', async () => {
  const want = `/home/node/.pi/agent/missions/index/${createHash('sha256').update(`${CWD}\0m-1`).digest('hex')}.json`;
  assert.equal(missionPointer('m-1'), want);
});

// (d) the projectOrder step: the real in-pod script, run on a temporary copy of a state file with node (no cluster).
// In the pod the script loads the app's own proper-lockfile; here the same version from node_modules.
const cleanProjectOrder = (exec, o) => cleanReal(exec, {lockfile: createRequire(import.meta.url).resolve('proper-lockfile'), ...o});
const root = mkdtempSync(join(tmpdir(), 'pw-state-'));
// The command is ~8 KB; Git Bash on Windows truncates a `sh -c` argument near that size, so it goes through a file.
const sh = s => { const f = join(root, 'cmd.sh'); writeFileSync(f, s); return execFileSync('sh', [f], {encoding: 'utf8'}).trim(); };
const mkState = (name, projectOrder, extra = {}) => {
  const dir = join(root, name);
  mkdirSync(join(dir, 'cwd'), {recursive: true});
  mkdirSync(join(dir, 'sessions'));
  const file = join(dir, 'pi-web-session-state.json');
  const o = {version: 1, revision: 7, sessions: {}, projects: {}, ...(projectOrder ? {projectOrder} : {}), readAt: {abc: 123}, ...extra};
  writeFileSync(file, JSON.stringify(o, null, 2) + '\n', {mode: 0o600});
  return {dir, file, opts: {state: file, cwdRoot: join(dir, 'cwd'), sessions: join(dir, 'sessions'), lockWaitMs: 300}};
};
const pw = id => `/home/node/pi-cwd/pw-${id}`;
const OWN = '/home/node/pi-cwd/20261211';
const OTHER = '/home/node/work/some-project';
const read = f => JSON.parse(readFileSync(f, 'utf8'));
const hashOf = list => createHash('sha256').update(JSON.stringify(list)).digest('hex');
const leftoversOf = dir => readdirSync(dir).filter(f => f.endsWith('.tmp') || f.endsWith('.lock'));

await run('d1 run mode removes only this run\'s entry; the rest stays, revision +1, mode 0600, no temp or lock left', async () => {
  const t = mkState('d1', [pw('rmine'), OWN, pw('rother'), OTHER]);
  const r = cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts});
  assert.equal(r.removed, 1);
  assert.deepEqual(read(t.file).projectOrder, [OWN, pw('rother'), OTHER]);
  assert.equal(read(t.file).revision, 8);
  assert.deepEqual(read(t.file).readAt, {abc: 123});
  assert.equal(statSync(t.file).mode & 0o777, process.platform === 'win32' ? statSync(t.file).mode & 0o777 : 0o600);
  assert.deepEqual(leftoversOf(t.dir), []);
  assert.equal(r.hashBefore, r.hashAfter);
});
await run('d2 run mode with no such entry changes nothing (same bytes, same revision)', async () => {
  const t = mkState('d2', [OWN, OTHER]);
  const before = readFileSync(t.file, 'utf8');
  const r = cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts});
  assert.equal(r.removed, 0);
  assert.equal(readFileSync(t.file, 'utf8'), before);
});
await run('d3 leftovers mode removes every pw- test entry, keeps the others byte for byte (hash equal), prints counts only', async () => {
  const t = mkState('d3', [pw('ra1'), OWN, pw('rb2'), OTHER, pw('rc3')]);
  const r = cleanProjectOrder(sh, {mode: 'leftovers', ...t.opts});
  assert.equal(r.removed, 3);
  assert.deepEqual(read(t.file).projectOrder, [OWN, OTHER]);
  assert.equal(r.hashBefore, hashOf([OWN, OTHER]));
  assert.equal(r.hashAfter, r.hashBefore);
  assert.ok(!JSON.stringify(r).includes('/home/node'), 'the result must not carry paths');
});
await run('d4 leftovers --dry-run reports the count and writes nothing', async () => {
  const t = mkState('d4', [pw('ra1'), OWN]);
  const before = readFileSync(t.file, 'utf8');
  const r = cleanProjectOrder(sh, {mode: 'leftovers', dry: true, ...t.opts});
  assert.equal(r.removed, 1);
  assert.equal(readFileSync(t.file, 'utf8'), before);
});
await run('d5 leftovers leaves an entry whose working directory or session folder exists (a run in progress)', async () => {
  const t = mkState('d5', [pw('rlive'), pw('rlive2'), pw('rgone')]);
  mkdirSync(join(t.opts.cwdRoot, 'pw-rlive'));
  mkdirSync(join(t.opts.sessions, '--home-node-pi-cwd-pw-rlive2--'));
  const r = cleanProjectOrder(sh, {mode: 'leftovers', ...t.opts});
  assert.equal(r.removed, 1);
  assert.equal(r.skippedLive, 2);
  assert.deepEqual(read(t.file).projectOrder, [pw('rlive'), pw('rlive2')]);
});
await run('d6 an entry that mentions pi-cwd/pw- but is not a plain run path is never removed, and is counted', async () => {
  const odd = '/home/node/pi-cwd/pw-r1/sub dir';
  const t = mkState('d6', [odd, pw('ra1')]);
  const r = cleanProjectOrder(sh, {mode: 'leftovers', ...t.opts});
  assert.equal(r.unrecognised, 1);
  assert.deepEqual(read(t.file).projectOrder, [odd]);
});
await run('d7 the app\'s lock is held -> fails closed after the wait, file and the other holder\'s lock untouched', async () => {
  const t = mkState('d7', [pw('rmine'), OWN]);
  mkdirSync(t.file + '.lock');
  const before = readFileSync(t.file, 'utf8');
  assert.throws(() => cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts}), /lock/i);
  assert.equal(readFileSync(t.file, 'utf8'), before);
  assert.ok(existsSync(t.file + '.lock'), 'a lock that is not ours must stay');
});
await run('d8 an unparsable state file -> fails closed, file untouched', async () => {
  const t = mkState('d8', [pw('rmine')]);
  writeFileSync(t.file, '{"version":1,');
  assert.throws(() => cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts}), /./);
  assert.equal(readFileSync(t.file, 'utf8'), '{"version":1,');
  assert.deepEqual(leftoversOf(t.dir), []);
});
await run('d9 a missing state file -> fails closed (nothing is invented)', async () => {
  const t = mkState('d9', [pw('rmine')]);
  rmSync(t.file);
  assert.throws(() => cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts}), /./);
  assert.ok(!existsSync(t.file));
});
await run('d10 when the last entry goes, projectOrder is left out as the app writes it; unknown keys survive', async () => {
  const t = mkState('d10', [pw('rmine')], {futureKey: {a: 1}});
  cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts});
  const o = read(t.file);
  assert.ok(!('projectOrder' in o));
  assert.deepEqual(o.futureKey, {a: 1});
});
await run('d11 a state that is not an object / projectOrder not a list -> fails closed', async () => {
  const t = mkState('d11', [pw('rmine')]);
  writeFileSync(t.file, JSON.stringify({version: 1, revision: 1, projectOrder: 'x'}));
  assert.throws(() => cleanProjectOrder(sh, {mode: 'run', mark: 'pw-rmine', ...t.opts}), /./);
});

// The app's own lock library (proper-lockfile 4.1.2, the version in the pod), with the app's options.
const lockfile = createRequire(import.meta.url)('proper-lockfile');
const APP_LOCK = {realpath: false, stale: 2000}; // stale is 10 s in the app; 2 s is the library's minimum, used to keep the checks short
const startScript = (t, extra = {}) => {
  let cmd;
  cleanProjectOrder(s => { cmd = s; return '{"ok":true,"remaining":0,"hashBefore":"a","hashAfter":"a"}'; }, {mode: 'run', mark: 'pw-rmine', staleMs: 2000, ...extra, ...t.opts});
  const f = join(t.dir, 'cmd.sh'); writeFileSync(f, cmd);
  const child = spawn('sh', [f]);
  let err = '', out = '';
  child.stderr.on('data', d => { err += d; }); child.stdout.on('data', d => { out += d; });
  const done = new Promise(res => child.on('close', code => res({code, err, out})));
  return {done};
};
await run('d12 the script holds the app\'s lock with the library\'s heartbeat: while it works past the stale time, the app cannot take the lock', async () => {
  const t = mkState('d12', [pw('rmine'), OWN]);
  const job = startScript(t, {holdMs: 3500});
  await new Promise(r => setTimeout(r, 2800)); // longer than the stale time: without a heartbeat the lock would be reclaimable now
  await assert.rejects(lockfile.lock(t.file, {...APP_LOCK, retries: 0}), e => e.code === 'ELOCKED');
  const res = await job.done;
  assert.equal(res.code, 0, res.err);
  assert.deepEqual(read(t.file).projectOrder, [OWN]);
  assert.ok(!existsSync(t.file + '.lock'), 'our lock is released');
});
await run('d13 the lock is taken over while the script works (compromised) -> nothing written, the other holder\'s lock is left', async () => {
  const t = mkState('d13', [pw('rmine'), OWN]);
  const before = readFileSync(t.file, 'utf8');
  const job = startScript(t, {holdMs: 3500});
  await new Promise(r => setTimeout(r, 1000));
  rmSync(t.file + '.lock', {recursive: true}); // somebody removes it and takes their own
  const release = await lockfile.lock(t.file, {...APP_LOCK, retries: 0});
  const res = await job.done;
  assert.notEqual(res.code, 0);
  assert.match(res.err, /lock/i);
  assert.equal(readFileSync(t.file, 'utf8'), before);
  assert.ok(existsSync(t.file + '.lock'), 'the other holder\'s lock must still be there');
  await release();
});
await run('d14 a stale lock of a dead holder is reclaimed the way the app does, then the write goes through', async () => {
  const t = mkState('d14', [pw('rmine'), OWN]);
  mkdirSync(t.file + '.lock');
  const old = new Date(Date.now() - 60000);
  utimesSync(t.file + '.lock', old, old);
  const res = await startScript(t).done;
  assert.equal(res.code, 0, res.err);
  assert.deepEqual(read(t.file).projectOrder, [OWN]);
});
rmSync(root, {recursive: true, force: true});

// (e) teardown wiring
await run('e1 cleanup removes this run\'s entry as its last step, with this run\'s mark', async () => {
  const seen = [];
  const exec = s => { if (s.includes('PW_MODE')) { seen.push(s); return stateAnswer(); } return s.includes('echo yes') ? 'no' : ''; };
  assert.deepEqual(await cleanup(null, [], {exec}), []);
  assert.equal(seen.length, 1);
  assert.ok(seen[0].includes("PW_MODE='run'") && seen[0].includes(`PW_MARK='${MARK}'`));
});
await run('e2 the state step fails -> CLEANUP NOT VERIFIED with the manual command', async () => {
  const exec = s => { if (s.includes('PW_MODE')) throw new Error('lock held'); return s.includes('echo yes') ? 'no' : ''; };
  const text = (await cleanup(null, [], {exec})).join('\n');
  assert.ok(/CLEANUP NOT VERIFIED/.test(text) && /state-cleanup\.mjs --run/.test(text) && text.includes(RUN));
});
await run('e3 the script reports the entry still there -> failure', async () => {
  const exec = s => (s.includes('PW_MODE') ? stateAnswer({remaining: 1}) : s.includes('echo yes') ? 'no' : '');
  assert.ok((await cleanup(null, [], {exec})).some(p => /projectOrder/.test(p)));
});
await run('e4 the kept entries changed (hash differs) -> failure', async () => {
  const exec = s => (s.includes('PW_MODE') ? stateAnswer({hashAfter: 'x'}) : s.includes('echo yes') ? 'no' : '');
  assert.ok((await cleanup(null, [], {exec})).some(p => /projectOrder/.test(p)));
});
await run('e5 the state step is not attempted while folders are still there (the sidebar would add the entry back)', async () => {
  let called = false;
  const exec = s => { if (s.includes('PW_MODE')) { called = true; return stateAnswer(); } return s.includes('echo yes') ? 'yes' : ''; };
  await cleanup(null, [], {exec});
  assert.equal(called, false);
});
console.log(`all ${n} checks passed`);
