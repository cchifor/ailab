# Router release of `main` a3234ec: Claude Messages controls and session storage, both switched off (2026-12-17)

**Rolling back? Check one saved entry first.** A revert is enough only if nobody saved the `provider-claude` settings on this release.
**Any save counts, even one without a change:** this release then writes a key that the previous image refuses. The previous
image starts, its pod is Ready and its log shows no error, but **every Claude seat answers 429 `CAPACITY_UNAVAILABLE`** (staged).
This also works when the router does not answer, as long as its container runs:
```sh
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- \
  sed -n '/name: provider-claude$/,/^  - id:/p' /data/plugins.yml
```
- **Only `warmSessions`, `warmIdleMs`, `transport`, `clientHints: drop` and `maxRunning`:** merge `revert/llm-router-a3234ec` and follow
  "Rollback".
- **Also `sessionStorage`, `thinking`, `contextManagement`, `promptCache` or `clientHints: keep`:** remove them first, with the command in
  "Rollback". `false` does not help: the key itself is refused.
- **No output, or no container runs:** the check has failed. That does not mean that the entry is clean. If the revert cannot wait, do it, and
  run "Rollback", step 4: its command fails if the entry was refused. The entry can be repaired on the previous image without another
  restart.

**Was session storage ever switched on** ("Later", step 4)? Then encrypted checkpoints are still in the database, also when the entry above is
clean. They do not disturb the previous image, so an urgent revert need not wait for them. Remove them before or after it: "Later",
step 4, "Way back".

Status: **image published and staged; the pin is held (`no-automerge`) for the operator**, who tells the dev workers,
merges and announces the roll. This is deploy 10 of the router series. It goes **on top of deploy 9**
(`relay-router-main-16a1f62-20261217.md`, ailab #2436), which is live since 2026-12-17, 11:41:27Z. It falls under the
owner's standing approval for releases, pins and rolls.

## What ships

llm-router `main` at `a3234ecd600a0d8f549a500deb275994d318a3ba`, the merge of #292. CI passed on that commit (llm-router run
195248, a push on `main`). Before this roll the router runs `16a1f62` (deploy 9), image
`registry.chifor.me/llm-router/router@sha256:1f63f102ca5061bd7bb84dd8b8daa0060052eedae9f5760d2b697ddf34c65c2b`.
`git log --first-parent 16a1f62..a3234ec` is 6 merges, 121 files. **Callers and the Status page see no difference at the roll.**

| PR | Change | Live effect at the roll |
|---|---|---|
| #289 (`6c53241`) | A Status reader on deploy 9's hourly tables | None. The default still reads the journal, and no setting changes that |
| #293 (`5a0d8bc`) | Labels on the Status page: an own start time for **Clients**, and **≈** for an estimated p95 | None yet. The labels appear only with answers from #289's reader |
| #290 (`1cbf5e9`) | Native Messages: explicit `thinking`, `context_management` and the client's `cache_control` | **None: off here** |
| #294 (`589bad5`) | The encrypted format for session checkpoints | None by itself |
| #292 (`a3234ec`) | Claude conversations continue from encrypted checkpoints, also over a restart | **None: off here** |
| #295 (`451e204`) | Tests | None |

**Why the two features are off.** Their defaults depend on the *defaults epoch*. Deploy 9 gave this installation epoch 0, which keeps
them off until somebody saves them. Only new installations start with them on. Never change the epoch to switch them on.

**`ROUTER_SESSION_KEY` is optional, and it is not set here.** The router starts without it, logs nothing about it and serves every
request. Staged: the variable was absent in every step below, except where "Later" says otherwise.

**What an administrator can see with everything off:**
- `GET /admin/v1/plugins/provider-claude/config` and the settings page show one more field, `sessionStorage: false`. It is a default and
  is not saved, until somebody saves the page.
- `GET /admin/v1/providers` reports the Claude policy: `clientHints` `drop`, `thinking` and `contextManagement` false.
- The metrics have new `llm_router_claude_session_*` series. The counts are 0.

## Storage

**Nothing new is written to `/data`.** No table, index or trigger is added, and `user_version` stays 9: the schema's digest is the same
before and after. There is no import and no migration. The new features would use the existing `kv` table, in namespaces that stay empty
while they are off. Staged: after this release had run with work, `/data` held the same files, the same `kv` namespaces and the same
`plugins.yml`.

**The backup label stays `pre-status-hours-20261217`**, from deploy 9. The init container verifies that snapshot and takes no new one, in
the roll and in a rollback.
- **So this release needs no free space for a snapshot.** `/data` had 1,637 MiB free after deploy 9's roll. A release with a new label
  needs about 840 MiB.
- **Which snapshots this plan relies on:** only `pre-status-hours-20261217`. A rollback beyond deploy 9 also needs
  `pre-covered-stats-20261216`. The plan does not use the three older ones. Delete none of them without the owner.
- The image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
- It copies the whole database. **Once session storage is on, do not change the label** before the script leaves the encrypted session
  rows out. See "Later", step 4.

## Archive and image

- **Archive** `router-0.1.0-20261217-main-a3234ec.tar.gz`: 30,703,147 bytes, sha256
  `944f7d8d70ed0d775fe042d3328ef265b827a4dd39358902c507e23a87b019ec`. Built from `git archive a3234ec` in the pinned
  runtime `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same steps
  as deploy 9.
  - 18,647 members, all owned by 1000:1000, the 2,644 hard links inside the one root, no unsafe member, the same 17,597
    `node_modules` entries. `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 2000 (the archive) and 2001 (its `.sha256`), uploaded after CI passed, both read back
  identical.
- **Publication:** Relay `packaging/router-main-a3234ec-20261217` at `50981f8db9644856900e24389d6d527764d58e21` changes only the
  `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 195263 succeeded. Its receipt
  `deployment-images-195263.json` (asset 2002) lists the router only and names the same archive sha256.
- **Image** `registry.chifor.me/llm-router/router@sha256:ad238e872f8875956d87b91aa563ac0fe7bf6315fef2007c24bd1edfeff18758`
  (tag `parity-50981f8db964-195263`).
  - Anonymous pull: 15 of 15 objects, digests and sizes verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label name a3234ec. User 1000:1000,
    environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker `SCHEMA_VERSION` default 9.
  - The served bundle is `assets/index-BJZHSXWn.js`. `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

**No live seat was called.** As for deploys 8 and 9: the real Claude Code 2.1.283 against a stand-in for `api.anthropic.com`, on a
network with no way out, with one dummy token. The database was a **production-size copy** taken on 2026-12-17 at 11:16:23Z: 42,496
journal rows, 33 routes, 20 accounts, 57 plugins. Deploy 9's published image ran on it first and is the baseline.

**Every result in this record comes from the test container, none from production.** One staging script did reach production that day, from
11:41Z to 11:43Z (deploy 9's record, "After the roll"). What that run printed was thrown away.
- The steps in the two tables below and the switches' checks ran before it, from 11:17Z to 11:36Z. They never used `kubectl`: they ran
  inside the test container, through Docker.
- The record's own commands ran after it, from 11:44Z to 12:05Z: the check at the top, `claude_settings`, the count and the purge, the plugin count and
  the repair. The scripts then had no kubeconfig, and checked before each step that their commands reached the test container. These runs
  also repeated every row of the second table and every switch, with the same results.

**One limit differs from production.** The workstation was short of memory that day, so the router had 1,536 MiB and 2 CPUs, where
production has 3,584 MiB and 4. It used at most 665 MiB, and nothing was killed. Compare the start times only with each other.

| Step | Image | Ready | Result |
|---|---|---|---|
| 1. Baseline: deploy 9 on the copy, with work | 1f63f102 | 4.1 s | 57/57 plugins |
| 2. **Forward**, with work and evictions | ad238e87 | 3.3 s | 57/57. Schema, files and `plugins.yml` as in step 1 |
| 3. **Rollback, nothing saved meanwhile**, with work and evictions | 1f63f102 | 4.2 s | Configuration **identical** to step 1, field by field |
| 4. Forward again | ad238e87 | 4.6 s | As step 2 |

- **Status and the usage report answer the same.** On one database, within one hour, both images gave identical answers for 24 h and 7 d,
  with and without `coveredOnly=1`, and for usage.
- **The configuration is the same:** accounts, routes, managed pools, plugin settings, offered models and providers, except for the two
  additions named above.
- **Native Messages answers the same.** Five kinds of request were sent to both images: plain, with `thinking`, with
  `context_management`, with cache hints, with a thinking budget. Both answered 200, 400, 400, 200 (naming the dropped system hint) and
  400, with the same texts.
- **Coordinated conversations continue across both images.** A Messages and a Chat conversation took one turn per step, with the same
  epoch throughout. A repeated turn was refused each time.
- **The hourly totals stayed right.** Each step pushed about 4 MiB of the oldest requests out. Recounted from the journal after every
  step, independently of the router: 0 wrong counts in every covered hour.

**What a saved entry does to the previous image:**

| Saved on this release | Then deploy 9's image |
|---|---|
| nothing | Claude answers |
| `provider-claude` saved without a change | `sessionStorage: false` is in the file. **56 of 57 plugins active**, `/ready` 200, no error in the log, every Claude request 429 |
| `thinking: {enabled: false}`, a switched-off control | the same |
| the same entries, with the new keys removed on this release first | Claude answers |
| the key removed on the running deploy 9, then the plugin off and on | Claude answers again, no restart. The save alone is not enough |

The staging volumes, network, token, certificates and configuration copy were removed afterwards.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. **Before the merge**, all of this must
hold, or do not merge:
- **the image has been rebuilt on another machine and compared.** The archive was built on a workstation whose memory may be faulty.
  dev-worker-3 compares the published image with its own build of a3234ec, as for deploys 8 and 9. The result is a comment on this
  change's PR, ailab #2443. No comment, or any difference: stop;
- the live router is deploy 9: its `/app/SOURCE_COMMIT` is 16a1f62, and its import has finished;
- the state to compare with is saved: accounts, routes, plugin settings, offered models, the configuration revision, the schema, the
  floor, the route clocks and the five Claude seats' usage readings;
- the snapshot that the init container checks is intact. This must print `Previously completed router backup verified`:
  ```sh
  kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c \
    'test -f /data/backups/pre-status-hours-20261217/COMPLETE && ROUTER_BACKUP_LABEL=pre-status-hours-20261217 node /app/deploy/backup-router.mjs'
  ```
- the `provider-claude` entry holds only the five old fields (the command at the top).

After the merge:
1. Flux reconciles and rolls the router. **First wait until the Deployment carries this change.** The block is deploy 7's, with
   this commit: it polls the pod template's `chifor.me/source-commit` against a wall-clock deadline, checks it once more after the
   loop, and runs `rollout status` only if it matches. Otherwise it prints `TIMEOUT` and returns nonzero within 10 minutes:
   ```sh
   want=a3234ecd600a0d8f549a500deb275994d318a3ba
   end=$(($(date +%s) + 540))
   pinned() {
     [ "$(timeout 15 kubectl --context admin@ai -n llm-router --request-timeout=10s get deploy llm-router \
       -o jsonpath='{.spec.template.metadata.annotations.chifor\.me/source-commit}')" = "$want" ]
   }
   while [ "$(date +%s)" -lt "$end" ]; do pinned && break; sleep 10; done
   if pinned; then
     timeout 330 kubectl --context admin@ai -n llm-router --request-timeout=310s rollout status deploy/llm-router --timeout=300s
   else
     echo "TIMEOUT: in 10 minutes the Deployment did not carry $want, or the API server did not answer"; false
   fi
   ```
   A `TIMEOUT` is a stop: report it and check nothing else. Any other nonzero result means the change is applied but the
   rollout did not finish in time: go to the rollback triggers. **Expected gap: about 75 s with no Ready router pod** (deploy 8, which also
   kept its label, had 76 s). The init log reads `Previously completed router backup verified`.
2. Check:
   - the image on both containers, the annotations, `/app/SOURCE_COMMIT` (a3234ec), restarts 0, `/health` and `/ready` 200;
   - `GET /admin/v1/plugins`: **57 active**, none `pending` or `failed`. The command in "Rollback", step 4, checks it;
   - every account, route, managed pool and plugin setting, and the offered models, exactly as before the roll. The one addition is
     `sessionStorage: false` in the values that `provider-claude` shows;
   - the new switches are off: `sessionStorage` false, no `thinking`, `contextManagement` or `promptCache`, and `clientHints` `drop`;
   - the configuration revision equals the value read before the roll. A higher one is fine only when `audit` explains every step of
     the difference with the router's own `account.health_changed`;
   - the schema's digest is unchanged, `user_version` 9, `defaultsEpoch` `0`;
   - `api-anthropic` on, with `subscriptionsOnly` `false`;
   - how the old pod stopped. Compare the floor with the value that was read before the roll, and with the time of that reading:
     - *equal, or later but still before that time:* a clean stop. Evictions move the floor forward all the time, to about the start of
       the oldest kept request. All 33 route clocks are as before;
     - *a full hour after that time:* an unclean stop. The clocks start again, and the new pod logged the one expected
       `journal.rollup_failed` (below);
   - the saved `claudeVersion` is 2.1.283, and neither `ROUTER_CLAUDE_CLI_CANARY` nor `ROUTER_CLAUDE_MODEL_ALIASES` is in the pod;
   - `claude-fable-9-9` on `pool-claude`: 400 `MODEL_NOT_SUPPORTED`. The usage readings of `claude` to `claude-5` are present and no
     probe has failed;
   - the log: no line at level error or fatal, no `claude.*` event at warning or above, no other `*.failed` storage line.
     `claude.run_unreaped` has its own answer in deploy 9's record ("Claude run slots"), and so do zombie processes.
     `claude.session_storage_unavailable` must not appear: it means that somebody switched session storage on.
3. Watch for 10 minutes: restarts, the log rule, the zombie count, routed traffic on the accounts that were serving, `/data`.

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails, the router container restarts before its first `/ready`, fewer than 57 plugins are active, or any
  plugin is `failed` or `pending`;
- an account, route, pool, plugin setting or offered model that differs from before the roll, that nobody changed, and that is not the
  addition in step 2;
- `defaultsEpoch` anything but `0`, a changed schema, or a configuration revision that fails step 2's rule: lower than the value
  before the roll, or higher without `audit` explaining every step;
- a `*.failed` storage line (`journal.rollup_failed` has its own rule below) or a journal write error; routes without
  `trackingSince` after a clean stop;
- the stats, usage or Status reads failing;
- routed traffic errors on accounts that were serving before the roll, other than usage limits.

`claude.run_unreaped` and `CLAUDE_BUSY` are **not** triggers.

**`journal.rollup_failed`.** Exactly one is expected, and only after an unclean stop: step `interrupted`, logged once as the
new pod starts. Anything else is a failure to investigate before the roll is called done. It is not a rollback trigger by itself, because
requests are still served. Report the step and the time to dev-worker-3.

## The settings command

One command for the `provider-claude` settings, for "Rollback" and for "Later". It reads the live values, applies the change, leaves
out `sessionStorage` when it is off, so that a save never writes it, and then reads the entry in `/data/plugins.yml`. That file is what the
next image loads; the API also shows defaults that are not saved. `null` removes a key. The admin token stays inside the pod.
```sh
claude_settings() {
  kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e '
    const url = "http://127.0.0.1:8787/admin/v1/plugins/provider-claude/config";
    const headers = { authorization: "Bearer " + process.env.ROUTER_ADMIN_TOKEN, "content-type": "application/json" };
    const stop = (code, ...text) => { console.log(...text); process.exit(code); };
    (async () => {
      const got = await fetch(url, { headers });
      if (!got.ok) stop(1, "NOT SAVED: cannot read the settings, HTTP", got.status);
      const { values } = await got.json();
      Object.assign(values, JSON.parse(process.argv[1]));
      if (!values.sessionStorage) delete values.sessionStorage;
      for (const key of Object.keys(values)) if (values[key] === null) delete values[key];
      const put = await fetch(url, { method: "PATCH", body: JSON.stringify({ values }),
        headers: { ...headers, "if-match": got.headers.get("etag") } });
      if (!put.ok) stop(1, "NOT SAVED: HTTP", put.status, await put.text());
      const file = require("yaml").parse(require("fs").readFileSync("/data/plugins.yml", "utf8"));
      const saved = file.plugins.find((p) => p.name === "provider-claude").config;
      const flat = (o) => JSON.stringify(Object.entries(o).sort());
      if (flat(saved) !== flat(values)) stop(1, "NOT SAVED as sent. The file has", JSON.stringify(saved));
      console.log("saved:", JSON.stringify(saved));
      const now = await (await fetch(url, { headers })).json();
      if (!now.active) stop(2, "SAVED, BUT THE PLUGIN IS NOT ACTIVE");
    })().catch((error) => stop(1, "FAILED:", error.message));' "$1"
}
```
**Exit code 0:** saved and active. **1:** not saved, with the reason. Nothing after it may go on. **2:** saved, but the plugin is not active. That
happens only on deploy 9 over a refused entry ("Rollback").
**Do not save these settings on the router's settings page while deploy 9 is still the way back:** the page writes `sessionStorage: false`.
Deploy 9's own procedure for new installations has a step that re-saves `provider-claude`. Skip that step here, for the same reason.

## Rollback

1. **Read the saved entry** with the command at the top of this record. If it holds one of the new keys, remove them all:
   ```sh
   claude_settings '{"sessionStorage":null,"thinking":null,"contextManagement":null,"promptCache":null,"clientHints":"drop"}'
   ```
   Then read the entry again with the command at the top. **Do not merge the revert before it shows only the five old fields.**
2. **Revert this change.** That restores:
   - the router and backup-init image
     `registry.chifor.me/llm-router/router@sha256:1f63f102ca5061bd7bb84dd8b8daa0060052eedae9f5760d2b697ddf34c65c2b`;
   - the `chifor.me/source-commit` annotation `16a1f62815ecd7b790f603da9c8b8d284cc23a10`;
   - the `chifor.me/release` annotation `router-0.1.0-20261217-main-16a1f62`;
   - the same backup label, `pre-status-hours-20261217`, which the init container only verifies.
3. **Wait** with Rollout step 1's block for the previous commit. If the router is down when the revert merges, Flux can take about 6
   minutes to apply it, because its `apps` layer first waits up to 5 minutes for the failed Deployment.
   ```sh
   want=16a1f62815ecd7b790f603da9c8b8d284cc23a10
   end=$(($(date +%s) + 540))
   pinned() {
     [ "$(timeout 15 kubectl --context admin@ai -n llm-router --request-timeout=10s get deploy llm-router \
       -o jsonpath='{.spec.template.metadata.annotations.chifor\.me/source-commit}')" = "$want" ]
   }
   while [ "$(date +%s)" -lt "$end" ]; do pinned && break; sleep 10; done
   if pinned; then
     timeout 330 kubectl --context admin@ai -n llm-router --request-timeout=310s rollout status deploy/llm-router --timeout=300s
   else
     echo "TIMEOUT: in 10 minutes the Deployment did not carry $want, or the API server did not answer"; false
   fi
   ```
4. **Count the plugins: 57 must be active. The rollback is not done while this command fails.** `/ready`, the log and step 3 do not show a
   refused entry:
   ```sh
   kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e '
     const headers = { authorization: "Bearer " + process.env.ROUTER_ADMIN_TOKEN };
     fetch("http://127.0.0.1:8787/admin/v1/plugins", { headers }).then((r) => r.json()).then((list) => {
       const all = list.plugins ?? list, out = all.filter((p) => p.state !== "active").map((p) => p.id + " " + p.state);
       console.log(all.length - out.length, "of", all.length, "plugins active.", out.join(", "));
       process.exitCode = out.length || all.length < 57 ? 1 : 0;
     });'
   ```
   Then compare accounts, routes, pools and settings with the saved state.

**If it says `provider-claude pending`**, the entry still held a new key. Repair it there, without a restart: run `claude_settings` as in
step 1. It must end with exit code 2, saved but not active. Then switch the plugin off and on, and run step 4's command again:
```sh
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e '
  const url = "http://127.0.0.1:8787/admin/v1/plugins";
  const headers = { authorization: "Bearer " + process.env.ROUTER_ADMIN_TOKEN, "content-type": "application/json" };
  (async () => {
    for (const enabled of [false, true]) {
      const r = await fetch(url + "/provider-claude", { method: "POST", headers, body: JSON.stringify({ enabled }) });
      console.log("enabled", enabled, "HTTP", r.status);
      await new Promise((done) => setTimeout(done, 2000));
    }
    const list = await (await fetch(url, { headers })).json();
    console.log("provider-claude is", (list.plugins ?? list).find((p) => p.id === "provider-claude").state);
  })();'
```

To go back further than deploy 9, roll back to deploy 9 first. Deploy 9's record then has its own check, of `subscriptionsOnly`.

The prepared revert branch `revert/llm-router-a3234ec` is this PR's head plus one commit that restores the values above in
`router.yaml`.

## Later: switching the features on, one at a time

**Not part of this roll.** Nothing here was set, and no key was created. Each step is a change of its own, with its own announcement, and
its result is written down here. Rules for all of them:
- **Only after this release has stood for a day, and with Claude allowance left.** Every check below costs a few small live requests.
- **One step at a time**, and a day between two steps. Steps 1 to 3 are live settings: they apply to the next request, without a restart.
- **A setting applies to all five Claude seats at once.** There is no way to try it on one seat.
- **From the first step on, a rollback to deploy 9 needs its step 1** (remove the new keys).
- Watch after each step: failed requests on `claude` to `claude-5` by code, the log, and how fast the weekly usage windows fill.

Today's traffic hardly depends on it. From 2026-12-16 13:17Z to 2026-12-17 11:16Z one caller used native Messages on the Claude seats:
182 requests, each a single turn, without tools and without cache hints.

| Step | Change | What it allows |
|---|---|---|
| 0. Tools | none, already on | All five seats have `tools` and `maxOutputTokens` on, and no account setting drops an output limit (read live, see below) |
| 1. Thinking | `claude_settings '{"thinking":{"enabled":true}}'` | Messages requests with `thinking` |
| 2. Context edits | `claude_settings '{"contextManagement":{"enabled":true}}'` | Messages requests with `context_management` |
| 3. Prompt caching | `claude_settings '{"promptCache":{"enabled":true},"clientHints":"keep"}'` | The client's own `cache_control` and reviewed beta names |
| 4. Session storage | below | Conversations continue from an encrypted checkpoint |

**Step 0, the check:** this release's checks print `tools=true maxOutput=true` for each of the five seats. `GET /v1/routes` lists tool
support for `pool-claude`.

**Steps 1 to 3, the check.** Send the same small Messages requests to `pool-claude` before and after, and read each one's trajectory as an
administrator. Staged with the stand-in, one after the other:

| Request | Off | Step 1 | Step 2 | Step 3 |
|---|---|---|---|---|
| plain | 200 | 200, `claude.controls_applied` says `cli` | same | same |
| `thinking: {type: adaptive}` | 400 | **200**, marker `adaptive` | 200 | 200 |
| `context_management` with one edit | 400 | 400 `INVALID_CONTEXT_MANAGEMENT` | **200**, marker `edits: 1` | 200 |
| `cache_control` on system and message | 200, system hint dropped and named | same | same | **200, nothing dropped**, `claude.cache_planned` says `keep` |
| a thinking budget that Fable does not take | 400 | 400 `INVALID_THINKING`, no seat reached | same | same |

For step 3, also send the same long prompt twice and see `cache_read_input_tokens` above 0 in the second answer. The stand-in cannot show
that.

**What becomes stricter:**
- With any of the three on, an effort level that the model does not have is refused with 400, on Chat and Responses as well. Models older
  than Sonnet 5 and Opus 4.7 take fewer levels or none. Until now only Haiku refused effort.
- With step 3, a fifth cache hint, a `1h` hint after a `5m` one, and a beta name that was not reviewed are refused with 400. Today the
  router removes the oldest extra hint and the beta names, and leaves the order to Anthropic.

**Steps 1 to 3, the way back** (staged, live, no restart). Every request answered as before afterwards, and `plugins.yml` held the old fields
again:
- step 1: `claude_settings '{"thinking":null}'`
- step 2: `claude_settings '{"contextManagement":null}'`
- step 3: `claude_settings '{"promptCache":null,"clientHints":"drop"}'`

### Step 4: session storage

**Before it, in this order:**
1. **ailab #2437** (dev-worker-3) goes in: the projection of the key, the optional `ROUTER_SESSION_KEY`, two memory volumes and 2,800 MiB
   requested memory. It changes the same lines of `router.yaml` as this pin, so it has to be rebased first. It rolls the router once more.
2. **The key.** The owner or the operator creates it in OpenBao and puts it in escrow, as #2437 and llm-router's ADR 0008 describe: 32
   random bytes, for this use only. Losing the last copy loses the stored checkpoints; the conversations themselves stay with the clients.
   The key never enters Git, CI, a command line or a log.
3. **The backup script** (Relay `deploy/ci/backup-router.mjs`) must leave out the two checkpoint namespaces, `claude-session-index-v1` and
   `claude-session-data-v1`, **before the next change of the backup label**. Today it does not: the snapshot would keep the encrypted
   conversations for months.
4. **Ask the callers.** With storage on, every Messages caller that names its conversation (`thread-id`, or the coordination headers) on a
   route with Claude seats only is put in strict order. Two requests at once, or an edited or shortened history under the same name, get
   409. Nobody uses the coordination headers today: the last turn was on 2026-11-26. The journal does not show who sends a `thread-id`.
5. **Restart** after the key has arrived: the router reads the variable only when it starts.

**The change:** `claude_settings '{"sessionStorage":true}'`.

**The check.** One conversation with two turns, with a router restart between them. Staged with a throwaway key:
- turn 1: `claude.session_reconstructed` in the administrator's trajectory; turn 2, after the restart: `claude.session_continued`;
- `llm_router_claude_session_live_pairs` counts the conversations, and `llm_router_claude_session_key_fallbacks_total` stays 0;
- **without a usable key** nothing is stored. The router logs `claude.session_storage_unavailable` at warning, answers every request from
  the client's own history, and counts each one in that fallback counter.

**Way back.**
- *Off on this release:* `claude_settings '{"sessionStorage":null}'`, live. Conversations go on from the client's history (staged).
- *For a rollback to deploy 9:* switch it off and let running requests finish. The stored checkpoints should go too, because deploy 9
  cannot use them and never removes them. That can be done before or after the rollback (staged on both images). **This deletes
  production data. It needs its own go from the operator, after a count.** It is not covered by the go for the rollback. Take no snapshot
  of these rows first: it would keep the encrypted conversations for months. The router holds no copy of them in memory.
  1. Count them, read-only, and give the operator the number:
     ```sh
     kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e '
       const { DatabaseSync } = require("node:sqlite"), db = new DatabaseSync("/data/router.sqlite", { readOnly: true });
       const count = (ns) => db.prepare("SELECT count(*) n FROM kv WHERE ns = ?").get(ns).n;
       const index = count("claude-session-index-v1"), data = count("claude-session-data-v1");
       console.log("stored", index, "index rows and", data, "data rows, total", index + data);'
     ```
  2. **Only after the go:** put the approved total in place of `COUNT`. If the number of rows has changed since, or `COUNT` is still there,
     nothing is deleted. Then count again. Every other row stays: the receipts are what stops a turn from running twice.
     ```sh
     kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e '
       const { DatabaseSync } = require("node:sqlite"), db = new DatabaseSync("/data/router.sqlite");
       const names = ["claude-session-index-v1", "claude-session-data-v1"], approved = Number(process.argv[1]);
       db.exec("PRAGMA busy_timeout=5000");
       db.exec("BEGIN IMMEDIATE");
       const { changes } = db.prepare("DELETE FROM kv WHERE ns IN (?, ?)").run(...names);
       db.exec(changes === approved ? "COMMIT" : "ROLLBACK");
       console.log(changes === approved ? "deleted " + changes : "nothing deleted: found " + changes + ", approved " + approved);' COUNT
     ```
  3. Remove the key's projection from `router.yaml` in the same change as the image.
- *On deploy 9*, a coordinated conversation whose last turn ran with storage on gets 409 `SESSION_CONFIGURATION_CHANGED`. It goes on when
  its client asks for reconstruction (`x-router-recovery: reconstruct`). If it had one turn on this release after the switch-off, it goes on
  without that. All three were staged.

## Found while staging, for dev-worker-3

Until both are fixed in llm-router, only this record's commands protect a rollback: the check at the top and "Rollback", step 4. The fixes are
not a condition for this roll: the roll itself saves nothing, and the check costs one command. They should come before "Later", step 1.

- `sessionStorage` is written by every save at epoch 0. The other three controls are left out of the editor's values on purpose, so that a
  save does not add a key that an older image refuses. `sessionStorage` should do the same.
- A saved entry that a provider plugin refuses leaves the plugin `pending` without a line in the log. Every seat of that provider is out, and
  only the number of active plugins shows it. It should log an error.
