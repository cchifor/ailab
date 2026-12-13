// Runs once, in the main process, after every worker has finished (Playwright re-runs afterAll in a worker that
// dies on a failed test, which would delete the test-3 session mid-suite; this does not). All destructive cleanup
// of the run lives here. A cleanup that cannot be verified throws, which fails the run.
import {launch, cleanup, loadState, RUN} from './support.mjs';

export default async function globalTeardown() {
  if (process.env.PI_WEB_RUN_LIVE_UI_TEST !== '1') return;
  const browser = await launch();
  let problems;
  try {
    problems = await cleanup(browser, loadState().main ? [loadState().main] : []);
  } finally {
    await browser.close();
  }
  if (process.env.PI_WEB_INJECT_FAIL === 'teardown') problems = [...problems, 'injected teardown failure (self-test)'];
  if (problems.length) throw new Error(`cleanup of run ${RUN} failed:\n${problems.join('\n')}`);
  console.log(`cleanup of run ${RUN} verified: no session, folder, working directory or projectOrder entry left`);
}
