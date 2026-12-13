import {test as base, expect} from '@playwright/test';
import https from 'node:https';
import assert from 'node:assert/strict';
import {
  guard, RUN, MARK, CWD, SESSION_DIR, BASE, kube, pod, launch, newPage, gotoHome, newSessionInRun, openModelPicker,
  pickModel, modelButton, sessionIdOf, send, sessionEntries, finalAssistants, toolCalls, toolResults, textOf, waitTurn, bodyText,
  BAD_TEXT, loadState, saveState, MISSIONS_DIR, missionPointer,
} from './support.mjs';

import {scanActivity, restartThroughZero, exists, listDir} from './guards.mjs';

guard();
// Test 5's model: haiku (default) or sonnet. Anything else is a typo, not a silent fallback.
const COMPACT_MODEL = process.env.PI_WEB_COMPACT_MODEL || 'haiku';
assert.match(COMPACT_MODEL, /^(haiku|sonnet)$/, 'PI_WEB_COMPACT_MODEL must be haiku or sonnet');
console.log(`pi-web live suite, run id ${RUN}, working directory ${CWD}`);

let browser;
const run = {get main() { return loadState().main || null; }, set main(v) { saveState({main: v}); }, line7: `${MARK}-7 is ready`};

const test = base.extend({
  page: async ({}, use, testInfo) => {
    const page = await newPage(browser);
    await use(page);
    if (testInfo.status !== testInfo.expectedStatus) {
      await page.screenshot({path: `test-results/${testInfo.title.replace(/[^a-z0-9]+/gi, '-').slice(0, 60)}.png`}).catch(() => {});
    }
    await page.context().close();
  },
});

test.beforeAll(async () => {
  browser = await launch();
  pod(`mkdir -p ${CWD} && echo scout-me > ${CWD}/${MARK}-scout.txt`);
});

// Destructive cleanup is NOT here: Playwright re-runs afterAll in the worker that dies after a failed test, which
// would delete the test-3 session before tests 5 and 9. teardown.mjs (globalTeardown) does it once at the end.
test.afterAll(async () => {
  await browser.close();
});

// Self-test switch: PI_WEB_INJECT_FAIL=<n> makes test <n> fail at its start (see README).
test.beforeEach(({}, testInfo) => {
  const n = testInfo.title.match(/^(\d+[a-z]?) /)?.[1];
  if (n && process.env.PI_WEB_INJECT_FAIL === n) throw new Error(`injected failure in test ${n} (PI_WEB_INJECT_FAIL)`);
});

// Tool calls are folded under "N messages · M tool call(s)" once a turn ends; open the folds, newest turn first, until
// the tool block is on screen (in 8b the `subagent` call can sit in the second turn's fold).
async function showTool(page, name) {
  const header = page.getByText(name, {exact: true}).first();
  const folds = page.getByText(/\d+ messages?\s·\s\d+ tool calls?/);
  for (let i = (await folds.count()) - 1; i >= 0 && !(await header.isVisible().catch(() => false)); i--) {
    await folds.nth(i).click();
  }
  await expect(header).toBeVisible();
}

test('1 Access gate: an anonymous request is redirected to Cloudflare Access', async () => {
  // Real public DNS and the real tunnel, no redirects followed. This is the only part of the Access sign-in that
  // can be automated: the one-time-code / SSO login itself belongs to the owner.
  const res = await new Promise((resolve, reject) => {
    https.get('https://pi.chifor.me/', {timeout: 20000}, r => { r.resume(); resolve({status: r.statusCode, location: r.headers.location || ''}); })
      .on('error', reject).on('timeout', function () { this.destroy(new Error('timeout')); });
  });
  expect([301, 302, 303, 307, 308]).toContain(res.status);
  expect(new URL(res.location).hostname).toMatch(/\.cloudflareaccess\.com$/);
});

test('2 App loads as pi.chifor.me and the model picker lists the router models', async ({page}) => {
  await gotoHome(page);
  expect(new URL(page.url()).host).toBe('pi.chifor.me');
  await expect(page.getByText('Pi Web').first()).toBeVisible();
  const picker = await openModelPicker(page);
  const text = await picker.innerText();
  const section = (title, next) => {
    const a = text.indexOf(title);
    assert.ok(a >= 0, `picker group "${title}" missing:\n${text}`);
    const b = next ? text.indexOf(next, a) : text.length;
    return text.slice(a, b < 0 ? text.length : b);
  };
  const claude = section('LLM Router (Claude)', 'LLM Router (Codex)');
  for (const m of ['Claude Opus', 'Claude Sonnet', 'Claude Haiku', 'Claude Fable']) expect(claude).toContain(m);
  expect(section('LLM Router (Codex)', 'LLM Router (Local)')).toContain('GPT-6 Astra');
  expect(section('LLM Router (Local)')).toMatch(/Qwen/);
  await page.screenshot({path: 'test-results/model-picker.png'});
});

test('3 Long streamed Claude turn, then a second turn in the same session', async ({page}) => {
  test.setTimeout(360000);
  await newSessionInRun(page);
  await pickModel(page, 'Claude Sonnet');
  // A numbered list, not 60 lines separated by single newlines: pi-web's Markdown renderer (react-markdown, no
  // remark-breaks) joins such lines into ONE paragraph, which is what a real reply of that shape does too.
  await send(page, `Reply with a Markdown numbered list of exactly 60 items. Item N is the text "Line N: ${MARK}-N is ready" and the list numbers are 1 to 60. Do not use any tools. No other text.`);
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const sid = sessionIdOf(page);
  run.main = sid;

  const counts = [];
  const re = new RegExp(`${MARK}-\\d+ is ready`, 'g');
  const {last, text} = await waitTurn(page, sid, 0, {
    tick: async () => counts.push(await page.evaluate(([src]) => (document.body.innerText.match(new RegExp(src, 'g')) || []).length, [re.source])),
  });
  const distinct = [...new Set(counts)];
  console.log(`streaming observations (visible lines): ${distinct.join(',')}`);
  expect(distinct.length, 'distinct visible-text observations while streaming').toBeGreaterThanOrEqual(3);
  expect(distinct.some(n => n > 0 && n < 60), 'an observation of a partially streamed reply').toBe(true);
  expect(text).toContain(`${MARK}-60 is ready`);
  expect(`${last.provider}/${last.model}`).toBe('llm-router-claude/sonnet');
  expect(await bodyText(page)).not.toMatch(BAD_TEXT);
  // The rendered structure, in the assistant message's DOM (not the page text, which also matches when the lines
  // are joined into one paragraph): one ordered list with 60 items, the last of them line 60.
  const reply = page.locator('.markdown-body').filter({hasText: `${MARK}-60 is ready`}).last();
  const items = reply.locator('ol > li');
  await expect(items, 'rendered list items in the assistant message').toHaveCount(60);
  await expect(items.nth(6)).toContainText(run.line7);
  await expect(items.last()).toContainText(`${MARK}-60 is ready`);
  expect(await reply.locator('p').count(), 'the reply is a list, not paragraphs').toBeLessThan(5);
  await page.screenshot({path: 'test-results/t3-turn1.png'});

  // Second turn on the native Claude path (multi-turn).
  const before = finalAssistants((await sessionEntries(page, sid)).entries).length;
  await send(page, 'What was line 7? Reply with that line only.');
  const second = await waitTurn(page, sid, before, {timeout: 90000});
  expect(second.text).toContain(run.line7);
  expect(await bodyText(page)).not.toMatch(BAD_TEXT);
});

test('4 Tool call on Claude: bash is rendered and its output is shown', async ({page}) => {
  test.setTimeout(180000);
  await newSessionInRun(page);
  await pickModel(page, 'Claude Haiku');
  await send(page, `Use your bash tool to run: echo ${MARK}. Then tell me what it printed.`);
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const sid = sessionIdOf(page);
  const {entries, last, text} = await waitTurn(page, sid, 0);
  expect(`${last.provider}/${last.model}`).toBe('llm-router-claude/haiku');
  expect(toolCalls(entries, 'bash').some(c => JSON.stringify(c.arguments).includes(`echo ${MARK}`))).toBe(true);
  const results = toolResults(entries, 'bash');
  expect(results.length).toBeGreaterThan(0);
  expect(results.some(r => !r.isError && textOf(r).includes(MARK))).toBe(true);
  expect(text).toContain(MARK);
  await showTool(page, 'bash');
  await expect(page.getByText(`echo ${MARK}`, {exact: true}).first()).toBeVisible();
  expect(await bodyText(page)).not.toMatch(BAD_TEXT);
  await page.screenshot({path: 'test-results/t4-tool.png'});
});

test('5 /compact in the test-3 session succeeds and the session keeps working', async ({page}) => {
  test.setTimeout(420000);
  assert.ok(run.main, 'test 3 did not create its session');
  const sid = run.main;
  // A short session has nothing to compact ("Nothing to compact (session too small)"), which would not exercise the
  // summary call. Pi keeps the last ~20k tokens and summarises what comes before, and a cut cannot fall inside one
  // tool result, so build history from three separate turns that each read one ~28 KB file (about 13k tokens).
  await page.goto(`${BASE}/?session=${sid}`);
  await page.getByPlaceholder(/^Message/).waitFor();
  // The build-up (three 13k-token reads), the summary call and the follow-up run on Haiku by default: about a third
  // of the price per token, and the same provider, extension and native Messages path as Sonnet.
  // PI_WEB_COMPACT_MODEL=sonnet keeps them on Sonnet (the session's own model) for a release gate.
  const label = COMPACT_MODEL === 'sonnet' ? 'Claude Sonnet' : 'Claude Haiku';
  if (COMPACT_MODEL !== 'sonnet') await pickModel(page, label);
  for (const i of [1, 2, 3]) {
    pod(`node -e "let s='',x=${i}2345;for(let i=0;i<700;i++){let l=i+' ';for(let j=0;j<6;j++){x=(x*1103515245+12345)%2147483648;l+=x.toString(36)+' ';}s+=l+'\\n';}require('fs').writeFileSync('${CWD}/big${i}.txt',s)"`);
    const n = finalAssistants((await sessionEntries(page, sid)).entries).length;
    await send(page, `Use your read tool to read ${CWD}/big${i}.txt, then reply with only the word: done`);
    await waitTurn(page, sid, n, {timeout: 240000});
  }

  console.log(`test 5: history built at ${new Date().toISOString()}`);
  const turnsBefore = finalAssistants((await sessionEntries(page, sid)).entries);
  expect(`${turnsBefore.at(-1).provider}/${turnsBefore.at(-1).model}`, 'the model the history was built on').toBe(`llm-router-claude/${COMPACT_MODEL}`);
  await send(page, `/compact Keep verbatim the line that says ${run.line7} and the instruction that every numbered line has the form "Line N: ${MARK}-N is ready".`);
  await expect.poll(async () => {
    const ui = await bodyText(page);
    if (/Nothing to compact/.test(ui)) throw new Error('the app answered "Nothing to compact" although the session holds ~40k tokens');
    const {entries} = await sessionEntries(page, sid);
    return entries.some(e => e.type === 'compaction');
  }, {timeout: 240000, intervals: [1000]}).toBe(true);
  console.log(`test 5: compaction entry written at ${new Date().toISOString()}`);
  const body = await bodyText(page);
  expect(body).not.toMatch(BAD_TEXT);
  expect(body).not.toMatch(/Nothing to compact/);
  await page.screenshot({path: 'test-results/t5-compact.png'});

  const n = finalAssistants((await sessionEntries(page, sid)).entries).length;
  await send(page, 'Reply with exactly: ok');
  const r = await waitTurn(page, sid, n);
  expect(r.text.trim().toLowerCase()).toMatch(/^ok\.?$/);
  expect(`${r.last.provider}/${r.last.model}`).toBe(`llm-router-claude/${COMPACT_MODEL}`);
  // The session is test 9's too, and Pi resumes a session with its last recorded model: put it back on Sonnet (a
  // picker change only, no tokens) so the restart test continues on the model test 3 started with.
  if (COMPACT_MODEL !== 'sonnet') await pickModel(page, 'Claude Sonnet');
  await expect(modelButton(page).filter({hasText: 'Claude Sonnet'})).toBeVisible();
});

test('6 Codex: llm-router-codex/gpt-6-astra answers', async ({page}) => {
  test.setTimeout(180000);
  await newSessionInRun(page);
  await pickModel(page, 'GPT-6 Astra');
  await send(page, 'Reply with exactly: ok');
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const {last, text} = await waitTurn(page, sessionIdOf(page), 0);
  expect(`${last.provider}/${last.model}`).toBe('llm-router-codex/gpt-6-astra');
  expect(text.trim().toLowerCase()).toMatch(/^ok\.?$/);
  expect(await bodyText(page)).not.toMatch(BAD_TEXT);
});

test('7 Packages: /plan is offered and the todo tool works', async ({page}) => {
  test.setTimeout(240000);
  await newSessionInRun(page);
  await page.getByPlaceholder(/^Message/).fill('/');
  await expect(page.getByText('/plan', {exact: true}).first()).toBeVisible();
  await page.getByPlaceholder(/^Message/).fill('');

  await pickModel(page, 'Claude Haiku');
  await send(page, `Use the todo tool to add the item '${MARK}' and then list the todos. Tell me the list.`);
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const sid = sessionIdOf(page);
  const {entries, text} = await waitTurn(page, sid, 0);
  const calls = toolCalls(entries, 'todo');
  expect(calls.length, 'todo tool calls').toBeGreaterThan(0);
  expect(JSON.stringify(calls)).toContain(MARK);
  expect(toolResults(entries, 'todo').some(r => !r.isError && textOf(r).includes(MARK))).toBe(true);
  expect(text).toContain(MARK);
  await showTool(page, 'todo');
  await page.screenshot({path: 'test-results/t7-todo.png'});
});

// Test 8 is two tests since ADR 0048: pi-web's built-in `Agent` is the default subagent tool, and pi-subagents declares
// only its loader (`subagents_enable`) until a request asks for it.
const used = entries => toolCalls(entries).map(c => c.name);
async function activeTools(page, sid) {
  // pi-web's own command (lib/agent-session-wrapper.ts "get_tools"), from the page: read-only, no model turn.
  const r = await page.evaluate(async id => {
    const res = await fetch(`/api/agent/${id}`, {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({type: 'get_tools'})});
    return {status: res.status, json: await res.json().catch(() => null)};
  }, sid);
  assert.equal(r.status, 200, `get_tools answered ${r.status}`);
  return r.json.data.filter(t => t.active).map(t => t.name);
}

test('8a Subagent: a plain request goes to pi-web\'s Agent, and the child is a session of the test session', async ({page}) => {
  test.setTimeout(420000);
  await newSessionInRun(page);
  await pickModel(page, 'Claude Haiku');
  await send(page, 'Use a subagent to list the files in the current directory, then reply with the file names.');
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const sid = sessionIdOf(page);
  const {entries, text} = await waitTurn(page, sid, 0, {timeout: 360000, until: r => r.text.includes(`${MARK}-scout.txt`)});
  const names = used(entries);
  const why = `tools used: ${names.join(',')}; reply: ${text.slice(0, 300)}`;
  expect(names, why).toContain('Agent');
  expect(names, `pi-subagents must stay unloaded (${why})`).not.toContain('subagents_enable');
  expect(names, why).not.toContain('subagent');
  const results = toolResults(entries, 'Agent');
  expect(results.length, 'results of the Agent calls').toBeGreaterThan(0);
  expect(results.every(r => !r.isError), 'Agent results are not errors').toBe(true);
  // Each child is a pi-web session of its own, filed as a subagent of this one (the right-panel tab, the switcher).
  const children = [...new Set(results.map(r => r.details?.sessionId).filter(Boolean))];
  expect(children.length, 'the Agent results name their child sessions').toBeGreaterThan(0);
  for (const child of children) {
    const meta = (await sessionEntries(page, child)).entries.find(e => e.type === 'custom' && e.customType === 'pi-web:subagent');
    expect(meta?.data?.parentSessionId, `child ${child} is a subagent session of ${sid}`).toBe(sid);
  }
  expect(text).toContain(`${MARK}-scout.txt`);
  // Still cold: one delegation schema, the loader, and not pi-subagents' own tools.
  const active = await activeTools(page, sid);
  for (const name of ['Agent', 'subagents_enable']) expect(active, `${name} is active`).toContain(name);
  for (const name of ['subagent', 'bg_wait']) expect(active, `${name} is not active`).not.toContain(name);
  await showTool(page, 'Agent');
  await page.screenshot({path: 'test-results/t8a-agent.png'});
});

test('8b Subagent on request: pi-subagents loads with subagents_enable, then runs scout', async ({page}) => {
  // Setup, then at most 240 s for the first prompt and 360 s for the scout answer: a slow run fails in waitTurn, with
  // its own message, before this limit.
  test.setTimeout(660000);
  await newSessionInRun(page);
  await pickModel(page, 'Claude Haiku');
  await send(page, 'Use pi-subagents\' scout agent to list the files in the current directory, then reply with the file names.');
  await expect.poll(() => sessionIdOf(page), {timeout: 30000}).toBeTruthy();
  const sid = sessionIdOf(page);
  const marker = r => r.text.includes(`${MARK}-scout.txt`);
  const ranScout = es => toolCalls(es, 'subagent').some(c => JSON.stringify(c.arguments).includes('"scout"'));
  let {entries, text} = await waitTurn(page, sid, 0, {timeout: 240000});
  const firstNames = used(entries);
  expect(firstNames, `the first prompt loads pi-subagents (tools used: ${firstNames.join(',')})`).toContain('subagents_enable');
  expect(toolResults(entries, 'subagents_enable').every(r => !r.isError), 'the loader succeeded').toBe(true);
  // `subagent` is declared from the next model request on: Pi re-declares the session's tools within the same turn
  // (on our models under a new leading system message, one prompt-cache miss), so the model may run scout in this very
  // prompt, after the loader (seen live on 2026-12-13). If it did not, a second prompt asks again.
  const calls = toolCalls(entries);   // in the order of the session's entries
  const firstSubagent = calls.findIndex(c => c.name === 'subagent');
  if (firstSubagent >= 0) {
    expect(firstSubagent, 'subagent only after the loader').toBeGreaterThan(calls.findIndex(c => c.name === 'subagents_enable'));
  }
  expect(await activeTools(page, sid)).toContain('subagent');
  const scoutFirst = ranScout(entries);
  const n = finalAssistants(entries).length;
  if (scoutFirst) {
    // a background run wakes the session when it is done: wait for that next answer
    if (!text.includes(`${MARK}-scout.txt`)) ({entries, text} = await waitTurn(page, sid, n, {timeout: 360000, until: marker}));
  } else {
    await send(page, 'Go ahead: run pi-subagents\' scout agent now to list the files in the current directory, then reply with the file names.');
    ({entries, text} = await waitTurn(page, sid, n, {timeout: 360000, until: marker}));
  }
  const when = scoutFirst ? 'the first prompt, after the loader' : 'the second prompt';
  console.log(`test 8b: scout ran on ${when}`);
  test.info().annotations.push({type: 'scout-ran-on', description: when});
  const runs = toolCalls(entries, 'subagent');
  expect(runs.some(c => JSON.stringify(c.arguments).includes('"scout"')), `a subagent call with agent "scout" (calls: ${JSON.stringify(runs.map(c => c.arguments)).slice(0, 300)})`).toBe(true);
  const results = toolResults(entries, 'subagent');
  expect(results.length, 'results of the subagent calls').toBeGreaterThan(0);
  expect(results.every(r => !r.isError), 'subagent results are not errors').toBe(true);
  expect(text).toContain(`${MARK}-scout.txt`);
  // The cleanup removes pi-subagents' mission record by a name it derives from the cwd; if the store's layout ever
  // differs, fail here rather than leave records behind unnoticed.
  expect(exists(pod, MISSIONS_DIR), `pi-subagents filed this run's mission under ${MISSIONS_DIR}`).toBe(true);
  const missions = [...new Set(listDir(pod, MISSIONS_DIR).map(f => f.replace(/\.json$/, '')))];
  expect(missions.some(id => exists(pod, missionPointer(id))), `a global-index pointer named from the cwd and one of ${missions.join(',')}`).toBe(true);
  await showTool(page, 'subagent');
  await page.screenshot({path: 'test-results/t8b-subagent.png'});
});

test('9 Restart and resume: the test-3 session continues after a pod restart', async ({page}) => {
  test.setTimeout(600000);
  test.skip(process.env.PI_WEB_ALLOW_RESTART !== '1', 'PI_WEB_ALLOW_RESTART=1 not set');
  assert.ok(run.main, 'test 3 did not create its session');
  // Never restart under somebody's feet: any other session file written in the last 15 minutes means it is in use,
  // and a scan that cannot be completed counts as "in use" (the restart is skipped, never run on a guess).
  const scan = scanActivity(pod, MARK);
  if (!scan.ok || scan.busy.length) {
    const why = scan.ok ? `another session was modified in the last 15 minutes:\n${scan.busy.join('\n')}` : scan.reason;
    console.log(`RESTART SKIPPED: ${why}`);
    test.info().annotations.push({type: 'skipped', description: why.split('\n')[0]});
    test.skip(true, why.split('\n')[0]);
  }
  // docs/runbooks/pi-web.md "Restart": through zero, never `delete pod` or `rollout restart`. Always scaled back up.
  restartThroughZero(kube);
  // The port-forward service re-binds to the new pod (restart: unless-stopped); wait until the app answers.
  await expect(async () => { await gotoHome(page); }).toPass({timeout: 180000, intervals: [3000]});

  await page.locator(`a[href*="${run.main}"]`).first().click();
  await expect.poll(() => sessionIdOf(page)).toBe(run.main);
  await expect(page.getByText(`${MARK}-60 is ready`).first()).toBeVisible({timeout: 30000});
  const n = finalAssistants((await sessionEntries(page, run.main)).entries).length;
  await send(page, 'What was line 7 again?');
  const r = await waitTurn(page, run.main, n);
  expect(r.text).toContain(`${MARK}-7`);
  expect(await bodyText(page)).not.toMatch(BAD_TEXT);
  await page.screenshot({path: 'test-results/t9-resumed.png'});
});
