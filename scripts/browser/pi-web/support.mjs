// Helpers for the pi-web live browser suite. No secrets are read or printed: nothing here touches auth.json, the
// router key, cookies or storage state, and no trace or video is recorded.
import {chromium, expect} from '@playwright/test';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import assert from 'node:assert/strict';
import {readFileSync, writeFileSync} from 'node:fs';
import {SESSIONS, exists, listDir, cleanProjectOrder} from './guards.mjs';

export const HOST = 'pi.chifor.me';
export const BASE = `http://${HOST}`;
export const RUN = process.env.PI_WEB_RUN_ID || 'r' + Date.now().toString(36);
assert.match(RUN, /^[a-z0-9]{3,16}$/, 'PI_WEB_RUN_ID must be 3-16 lowercase letters or digits');
export const MARK = `pw-${RUN}`;
// A directory on the PVC, so it survives the restart test. Created and removed through kubectl exec.
export const CWD = `/home/node/pi-cwd/${MARK}`;
export const SESSION_DIR = `/home/node/.pi/agent/sessions/--home-node-pi-cwd-${MARK}--`;
// pi-subagents' mission records for this cwd (test 8b): its store keys the project folder by sha256 of the cwd.
export const MISSIONS_DIR = `/home/node/.pi/agent/missions/projects/${createHash('sha256').update(CWD).digest('hex')}`;
// ...and the global-index pointer of one of its missions (store.js indexPath: sha256 of the root, NUL, the mission id).
export const missionPointer = id =>
  `/home/node/.pi/agent/missions/index/${createHash('sha256').update(`${CWD}\0${id}`).digest('hex')}.json`;

// State that tests share (the test-3 session id). A file, because a worker restarts after a failed test.
const STATE = `/tmp/pi-web-run-${RUN}.json`;
export function loadState() { try { return JSON.parse(readFileSync(STATE, 'utf8')); } catch { return {}; } }
export function saveState(patch) { writeFileSync(STATE, JSON.stringify({...loadState(), ...patch})); }

export function guard() {
  assert.equal(process.env.PI_WEB_RUN_LIVE_UI_TEST, '1',
    'Set PI_WEB_RUN_LIVE_UI_TEST=1 explicitly; this suite sends real (small) prompts to the live pi-web and creates then removes its own sessions');
}

// ---- kubectl (always the ailab context; the default context of a workstation is another cluster) ----
const K = ['--context', 'admin@ai', '-n', 'pi-web'];
export function kube(args, {timeout = 60000} = {}) {
  let last = '';
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      return execFileSync('kubectl', [...K, ...args], {encoding: 'utf8', timeout, stdio: ['ignore', 'pipe', 'pipe']}).trim();
    } catch (e) {
      last = String(e.stderr || e.message);
      // A command that ran and failed is final; only a failed connection to the API server is retried.
      if (!/Unable to connect to the server|i\/o timeout|connection refused|TLS handshake timeout/.test(last)) break;
    }
  }
  throw new Error(`kubectl ${args.slice(0, 3).join(' ')} failed: ${last.slice(0, 300)}`);
}
export const pod = (script, opts) => kube(['exec', 'deploy/pi-web', '-c', 'pi-web', '--', 'sh', '-c', script], opts);

// ---- browser ----
export async function launch() {
  const ip = process.env.PI_WEB_FORWARD_IP;
  assert.ok(ip, 'PI_WEB_FORWARD_IP is set by compose.yaml (the kubectl port-forward service)');
  // The page is loaded as http://pi.chifor.me: Chromium resolves that one name to the port-forward service.
  return chromium.launch({headless: true, args: [`--host-resolver-rules=MAP ${HOST} ${ip}`]});
}
export async function newPage(browser) {
  const context = await browser.newContext({viewport: {width: 1440, height: 1000}}); // in memory only
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  page.setDefaultNavigationTimeout(30000);
  return page;
}
export async function gotoHome(page) {
  await page.goto(BASE + '/');
  await page.getByPlaceholder(/^Message/).waitFor();
}

// New session in CWD via the directory picker (the same path a person takes).
export async function newSessionInRun(page) {
  await gotoHome(page);
  await page.getByRole('group', {name: 'New session location'}).getByRole('button').click();
  await page.getByText('Custom path…').click();
  // The dialog first fills in the home directory and lists it; typing before that settles gave a doubled path once.
  const path = page.getByPlaceholder('/path/to/project or ~/project');
  await expect(path).toHaveValue('/home/node');
  await expect(page.getByText('pi-cwd', {exact: true})).toBeVisible();
  await path.fill(CWD);
  await expect(path).toHaveValue(CWD);
  await page.getByRole('button', {name: 'Go', exact: true}).click();
  await page.getByRole('button', {name: 'Select this folder'}).click();
  await page.getByRole('group', {name: 'New session location'}).getByText(MARK).waitFor();
}

export const modelButton = page => page.getByRole('button', {name: /Change model|^(Qwen|Claude|GPT)/});
export async function openModelPicker(page) {
  await modelButton(page).click({timeout: 45000});
  const filter = page.getByPlaceholder('Filter models…');
  await filter.waitFor();
  return filter.locator('xpath=ancestor::div[.//text()="LLM Router (Codex)"][1]'); // the popup holding the filter and the groups
}
export async function pickModel(page, label) {
  const picker = await openModelPicker(page);
  await picker.getByText(label, {exact: true}).click();
  await modelButton(page).filter({hasText: label}).waitFor();
}

export const sessionIdOf = page => new URL(page.url()).searchParams.get('session');

export async function send(page, text) {
  const box = page.getByPlaceholder(/^Message/);
  await box.fill(text);
  await page.getByRole('button', {name: 'Send', exact: true}).click();
}

// ---- session data through the app's own API, called from the page (same origin, same headers as the UI) ----
export async function getJson(page, path) {
  return page.evaluate(async p => {
    const r = await fetch(p);
    const t = await r.text();
    try { return {status: r.status, json: JSON.parse(t)}; } catch { return {status: r.status, json: null}; }
  }, path);
}
// The session's own JSONL file, read from the pod (the API's tree view leaves out user and tool entries).
export async function sessionEntries(page, sid) {
  assert.match(sid, /^[0-9a-f-]{36}$/);
  const raw = pod(`cat ${SESSION_DIR}/*_${sid}.jsonl`);
  const entries = raw.split('\n').filter(Boolean).map(l => JSON.parse(l));
  return {entries};
}
const msgs = entries => entries.filter(e => e.type === 'message').map(e => e.message);
const parts = m => (Array.isArray(m.content) ? m.content : []);
export const textOf = m => parts(m).filter(p => p.type === 'text').map(p => p.text).join('\n');
export const finalAssistants = entries => msgs(entries).filter(m => m.role === 'assistant' && !parts(m).some(p => p.type === 'toolCall'));
export const toolCalls = (entries, name) => msgs(entries).filter(m => m.role === 'assistant')
  .flatMap(m => parts(m).filter(p => p.type === 'toolCall' && (!name || p.name === name)));
export const toolResults = (entries, name) => msgs(entries).filter(m => m.role === 'toolResult' && (!name || m.toolName === name));

export const BAD_TEXT = /Model backend unavailable|backend unavailable|Request failed|API error|overloaded_error|rate.?limit|Unexpected error/i;

// Wait for one more final assistant message than `before`, with the agent idle. `tick` runs every ~250 ms.
export async function waitTurn(page, sid, before, {timeout = 180000, tick, until} = {}) {
  const t0 = Date.now();
  for (;;) {
    if (tick) await tick();
    const st = (await getJson(page, `/api/agent/${sid}`)).json;
    const streaming = !!(st && st.state && (st.state.isStreaming || st.state.isPromptRunning || st.state.isCompacting));
    const {entries} = streaming ? {entries: []} : await sessionEntries(page, sid);
    const finals = finalAssistants(entries);
    if (finals.length > before && !streaming) {
      const last = finals.at(-1);
      assert.ok(last.stopReason !== 'error' && !last.errorMessage, `turn ended with an error (${String(last.errorMessage || last.stopReason).slice(0, 200)})`);
      const out = {entries, last, text: textOf(last)};
      if (!until || until(out)) return out;
    }
    if (Date.now() - t0 > timeout) {
      const shape = entries.map(e => e.type + (e.message ? `:${e.message.role}/${e.message.stopReason || ''}[${parts(e.message).map(p => p.type).join(',')}]` : '')).join(' ');
      throw new Error(`turn did not finish within ${timeout} ms; streaming=${streaming}; finals=${finals.length} before=${before}; entries: ${shape}`);
    }
    await page.waitForTimeout(streaming ? 250 : 750);
  }
}

export async function bodyText(page) { return page.locator('body').innerText(); }

// ---- cleanup: this run's sessions, through the UI; then the folders, then the cwd. Fail closed: a step that could
// not be verified is a failure that names the run id and the paths to remove by hand. ----
export const sessionFile = sid => `${SESSION_DIR}/*_${sid}.jsonl`;
const hasSessionFile = (exec, sid) => exec(`for f in ${sessionFile(sid)}; do [ -e "$f" ] && echo y; done; true`).trim() !== '';
export function runSessionIds(exec = pod) {
  return listDir(exec, SESSION_DIR).map(f => f.match(/_([0-9a-f-]{36})\.jsonl$/)?.[1]).filter(Boolean);
}
export async function deleteSessionViaUi(page, sid, exec = pod) {
  if (!hasSessionFile(exec, sid)) return; // already gone
  await page.goto(`${BASE}/?session=${sid}`);
  const link = page.locator(`a[href*="${sid}"]`).first();
  await link.waitFor();
  const row = link.locator('xpath=ancestor::*[.//button[@aria-label="More actions"]][1]');
  await row.hover();
  await row.getByRole('button', {name: 'More actions'}).click({force: true});
  await page.getByRole('menuitem', {name: /^Delete/}).click();
  await page.getByRole('button', {name: 'Delete', exact: true}).click();
  // The file goes away on the server; then a reload must not list the session any more.
  const t0 = Date.now();
  while (hasSessionFile(exec, sid)) {
    if (Date.now() - t0 > 30000) throw new Error('session file still present 30 s after Delete');
    await page.waitForTimeout(1000);
  }
  await page.goto(BASE + '/');
  await page.getByPlaceholder(/^Message/).waitFor();
  assert.equal(await page.locator(`a[href*="${sid}"]`).count(), 0, 'session still listed after reload');
}
// pi-subagents files an automatic mission record for each launch (test 8b), outside the session folder: the project
// folder ~/.pi/agent/missions/projects/<sha256(cwd)> (each mission is `<id>.json` and an `<id>/` folder there,
// pi-subagents src/missions/store.js) and one global-index pointer per mission,
// index/<sha256(cwd + "\0" + mission id)>.json. Both names derive from this run's cwd, so no other record is read or
// touched. The script exits non-zero if any of them is left. (A second argument, the missions root, is for
// check-guards.mjs only.)
export const MISSIONS_JS = 'const fs=require("fs"),p=require("path"),h=s=>require("crypto").createHash("sha256").update(s).digest("hex");'
  + 'const cwd=process.argv[1],root=process.argv[2]||"/home/node/.pi/agent/missions",dir=p.join(root,"projects",h(cwd));'
  + 'const ids=[...new Set(fs.existsSync(dir)?fs.readdirSync(dir,{withFileTypes:true}).flatMap(e=>e.isDirectory()?[e.name]:e.name.endsWith(".json")?[e.name.slice(0,-5)]:[]):[])];'
  + 'const ptr=id=>p.join(root,"index",h(cwd+"\\0"+id)+".json");'
  + 'for(const id of ids)fs.rmSync(ptr(id),{force:true});fs.rmSync(dir,{recursive:true,force:true});'
  + 'if(fs.existsSync(dir)||ids.some(id=>fs.existsSync(ptr(id))))process.exit(1);';

export async function cleanup(browser, extraIds = [], {exec = pod} = {}) {
  const problems = [];
  const step = async (what, fn) => {
    try { return await fn(); } catch (e) { problems.push(`${what}: ${String(e.message).split('\n')[0].slice(0, 300)}`); }
  };
  let ids = [...extraIds];
  const found = await step('list the run\'s sessions', () => runSessionIds(exec));
  if (found) ids = [...new Set([...ids, ...found])];
  if (ids.length) {
    const page = await newPage(browser);
    for (const sid of ids) await step(`delete session ${sid}`, () => deleteSessionViaUi(page, sid, exec));
    await page.context().close();
  }
  const left = await step('check for session files left', () => listDir(exec, SESSION_DIR).filter(f => f.endsWith('.jsonl')));
  if (left && left.length) problems.push(`session files left: ${left.join(' ')}`);
  // Only this run's own folders. The names start with "--", so rmdir needs `--`. pi-subagents leaves its
  // `subagent-artifacts` and `<timestamp>_<session id>` directories next to the (deleted) session file: those two
  // kinds, and nothing else, are removed first.
  await step('remove pi-subagents leftovers', () => exec(`if [ -d ${SESSION_DIR} ]; then cd ${SESSION_DIR} && for e in subagent-artifacts [0-9]*_*-*-*-*-*; do [ -d "$e" ] && rm -rf -- "./$e"; done; fi; true`));
  await step('remove the session folder', () => exec(`if [ -d ${SESSION_DIR} ]; then cd ${SESSIONS} && rmdir -- ./--home-node-pi-cwd-${MARK}--; fi`));
  await step('remove the run\'s pi-subagents mission records', () => exec(`node -e '${MISSIONS_JS}' ${CWD}`));
  // The cwd: only the marker files this run wrote itself (and scout's output, when it falls back to the cwd), then the
  // directory.
  await step('remove the working directory', () => exec(`case ${CWD} in /home/node/pi-cwd/pw-*) if [ -d ${CWD} ]; then rm -f -- ${CWD}/${MARK}-scout.txt ${CWD}/big1.txt ${CWD}/big2.txt ${CWD}/big3.txt ${CWD}/context.md; rmdir -- ${CWD}; fi;; esac`));
  let gone = true;
  for (const path of [CWD, SESSION_DIR, MISSIONS_DIR]) {
    const present = await step(`verify ${path} is gone`, () => exists(exec, path));
    if (present !== false) gone = false;
    if (present) problems.push(`still present: ${path}`);
  }
  // Last: this run's entry in projectOrder of pi-web-session-state.json. Only once the sessions and folders are gone
  // (while a session exists the sidebar would add the entry back); the browser pages are closed by now.
  if (gone) await step('remove the run\'s entry from projectOrder', () => cleanProjectOrder(exec, {mode: 'run', mark: MARK}));
  if (problems.length) {
    problems.push(`CLEANUP NOT VERIFIED for run ${RUN}. By hand: delete the run's sessions in the pi-web UI, then in the pi-web pod remove ${SESSION_DIR} (rmdir -- ./--home-node-pi-cwd-${MARK}-- inside ${SESSIONS}), ${CWD}, and ${MISSIONS_DIR} with its pointers (the cleanup's mission script, support.mjs MISSIONS_JS). Or re-run with PI_WEB_RUN_ID=${RUN}. The projectOrder entry: docker compose run --rm --no-deps tests node state-cleanup.mjs --run ${MARK} --execute (README, "projectOrder").`);
  }
  return problems;
}
