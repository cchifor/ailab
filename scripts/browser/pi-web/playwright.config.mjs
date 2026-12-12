import {defineConfig} from '@playwright/test';
// One run id for the main process and every worker (a worker restarts after a failed test).
process.env.PI_WEB_RUN_ID ||= 'r'+Date.now().toString(36);
export default defineConfig({
 testDir:'.',testMatch:'*.spec.mjs',workers:1,retries:0,timeout:240000,globalTeardown:'./teardown.mjs',grep:process.env.PI_WEB_ONLY?new RegExp(process.env.PI_WEB_ONLY):undefined,
 reporter:[['list'],['json',{outputFile:'report.json'}]],outputDir:'test-results',
 use:{trace:'off',video:'off',screenshot:'off'}
});
