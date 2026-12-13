// Runs INSIDE the pi-web pod (node, CommonJS), shipped by guards.mjs `cleanProjectOrder`. Removes test entries from
// `projectOrder` in pi-web's session UI state file, the way the app itself writes it (read from its minified
// server chunk, pi-web 0.22.x):
//   - the app serialises every change under a proper-lockfile lock: a `<file>.lock` DIRECTORY (mkdir is the atomic
//     step, stale after 10 s without an mtime refresh). This script takes the same lock and fails closed when it
//     cannot, so it never writes while the app does;
//   - the app writes `JSON.stringify(state, null, 2) + "\n"` to a temp file in the same directory (mode 0600, wx,
//     fsync) and renames it over the file; its read cache is keyed on mtime + size + inode, so a rename is seen at once;
//   - a change bumps `revision` by one; an empty `projectOrder` is left out; unknown top-level keys are kept.
// The script does the same, touches nothing but `projectOrder` and `revision`, and prints ONE json line with counts
// and hashes only (never a path). Settings come from the environment (the defaults are the pod's real paths):
//   PW_MODE=run (+ PW_MARK=pw-<run id>) | PW_MODE=leftovers ; PW_DRY=1 writes nothing.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const E = process.env;
const STATE = E.PW_STATE || '/home/node/.pi/agent/pi-web-session-state.json';
const CWD_ROOT = E.PW_CWD_ROOT || '/home/node/pi-cwd';
const SESSIONS = E.PW_SESSIONS || '/home/node/.pi/agent/sessions';
const LOCK_WAIT_MS = Number(E.PW_LOCK_WAIT_MS || 10000);
const MODE = E.PW_MODE;
const MARK = E.PW_MARK || '';
const DRY = E.PW_DRY === '1';
// A run's own working directory, exactly as the suite creates it. Anything else is never touched.
const RUN_PATH = /^\/home\/node\/pi-cwd\/(pw-[a-z0-9]{3,16})$/;

const die = msg => { process.stderr.write(`state-cleanup: ${msg}\n`); process.exit(1); };
const sha = list => crypto.createHash('sha256').update(JSON.stringify(list)).digest('hex');
const sleep = ms => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);

if (MODE !== 'run' && MODE !== 'leftovers') die('PW_MODE must be run or leftovers');
if (MODE === 'run' && !/^pw-[a-z0-9]{3,16}$/.test(MARK)) die('PW_MARK must be pw-<run id>');

function load() {
  let raw;
  try { raw = fs.readFileSync(STATE, 'utf8'); } catch (e) { die(`cannot read the state file (${e.code})`); }
  let o;
  try { o = JSON.parse(raw); } catch { die('the state file is not valid JSON; not touching it'); }
  if (!o || typeof o !== 'object' || Array.isArray(o)) die('the state file is not an object; not touching it');
  if (o.version !== undefined && o.version !== 1) die(`unknown state version ${o.version}; not touching it`);
  if (!Number.isSafeInteger(o.revision) || o.revision < 0) die('the state file has no valid revision; not touching it');
  if (o.projectOrder !== undefined && !(Array.isArray(o.projectOrder) && o.projectOrder.every(p => typeof p === 'string'))) {
    die('projectOrder is not a list of strings; not touching it');
  }
  return o;
}

// Decide what to remove from `list`. Returns {keep, removed, skippedLive, unrecognised}.
function plan(list) {
  let removed = 0, skippedLive = 0, unrecognised = 0;
  const keep = [];
  for (const p of list) {
    const m = RUN_PATH.exec(p);
    if (MODE === 'run') {
      if (m && m[1] === MARK) { removed++; continue; }
      keep.push(p);
      continue;
    }
    if (!m) { if (p.includes('/pi-cwd/pw-')) unrecognised++; keep.push(p); continue; }
    // A run in progress still has its working directory or its session folder: leave its entry alone.
    const live = fs.existsSync(path.join(CWD_ROOT, m[1])) || fs.existsSync(path.join(SESSIONS, `--home-node-pi-cwd-${m[1]}--`));
    if (live) { skippedLive++; keep.push(p); continue; }
    removed++;
  }
  return {keep, removed, skippedLive, unrecognised};
}

function writeAtomic(o) {
  const tmp = path.join(path.dirname(STATE), `.${path.basename(STATE)}-${crypto.randomUUID()}.tmp`);
  let fd;
  try {
    fd = fs.openSync(tmp, 'wx', 0o600);
    fs.writeSync(fd, JSON.stringify(o, null, 2) + '\n');
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    fs.chmodSync(tmp, 0o600);
    fs.renameSync(tmp, STATE);
  } catch (e) {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    try { fs.unlinkSync(tmp); } catch {}
    die(`could not write the state file (${e.code || e.message}); the original is untouched`);
  }
}

const lockPath = `${STATE}.lock`;
let haveLock = false;
// process.exit() in die() skips `finally`, so the lock we took is released on exit, whatever the path.
process.on('exit', () => { if (haveLock) try { fs.rmdirSync(lockPath); } catch {} });
const t0 = Date.now();
for (;;) {
  try { fs.mkdirSync(lockPath); haveLock = true; break; } catch (e) {
    if (e.code !== 'EEXIST') die(`cannot take the state lock (${e.code})`);
    if (Date.now() - t0 > LOCK_WAIT_MS) die('the state lock is held by the app (or a stale lock): not writing; retry later');
    sleep(100);
  }
}
let out;
try {
  const o = load();
  const before = o.projectOrder || [];
  const p = plan(before);
  const hashBefore = sha(p.keep);
  if (p.removed > 0 && !DRY) {
    const next = {...o, revision: o.revision + 1};
    if (p.keep.length) next.projectOrder = p.keep; else delete next.projectOrder;
    writeAtomic(next);
  }
  // Read it back from disk: what the app will see.
  const after = DRY || p.removed === 0 ? o : load();
  const afterList = after.projectOrder || [];
  const leftover = plan(afterList);
  out = {ok: true, mode: MODE, dry: DRY, before: before.length, removed: p.removed, after: DRY ? before.length : afterList.length,
    remaining: DRY ? p.removed : leftover.removed, skippedLive: p.skippedLive, unrecognised: p.unrecognised,
    hashBefore, hashAfter: sha(afterList.filter(x => !(DRY && plan([x]).removed)))};
} finally {
  if (haveLock) { try { fs.rmdirSync(lockPath); } catch {} haveLock = false; }
}
process.stdout.write(JSON.stringify(out) + '\n');
