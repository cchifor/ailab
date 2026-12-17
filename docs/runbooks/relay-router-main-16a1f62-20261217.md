# Router release of `main` 16a1f62: run slots freed after fast exits, hourly name and caller totals (2026-12-17)

**Rolling back at night? A plain revert is enough, with one check first.** Read one saved setting. This also works when the router does
not answer, as long as its container runs:
```sh
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- \
  sed -n '/name: api-anthropic/,/^  - id:/p' /data/plugins.yml
```
- `subscriptionsOnly: false`: merge `revert/llm-router-16a1f62` and follow "Rollback". **No settings need to be saved first and no
  data needs to be changed.** Staged with and without that step: the result is identical.
- `subscriptionsOnly: true`: read "Rollback" before you revert. The previous image ignores that restriction, so native Messages could
  reach paid API accounts again.
- **No container runs, so the setting cannot be read:** do not assume `false`. Ask the owner before the revert.

Status: **image published and staged; the pin is held (`no-automerge`) for the operator**, who tells the dev workers,
merges and announces the roll. This is deploy 9 of the router series. It goes **on top of deploy 8**
(`relay-router-main-b194391-20261217.md`, ailab #2434): merge it only after deploy 8 has rolled and stood. It falls under the
owner's standing approval for releases, pins and rolls.

## What ships

llm-router `main` at `16a1f62815ecd7b790f603da9c8b8d284cc23a10`, the merge of #291. CI passed on that commit (llm-router run
194911, a push on `main`). Before this roll the router runs `b194391` (deploy 8), image
`registry.chifor.me/llm-router/router@sha256:a85faa5098078ade92c96a1b76a31c2d549bf0a491f10e0eab12d1c2f135e2a5`.
`git log --first-parent b194391..16a1f62` is 4 merges, 89 files. #289, #290 and #292 are **not** in it.

| PR | Change | Live effect at the roll |
|---|---|---|
| #285 (`a2e8a09`) | Hourly totals per route name, caller and latency, in new tables | The tables appear on first start and fill in the background. **No page reads them yet:** Status answers as before |
| #288 (`987cbce`) | A test waits for the writer | None |
| #287 (`8bcdc8c`) | Claude tools are on by default on new installations, behind a *defaults epoch* | **None here.** This installation gets epoch 0, which keeps every default it had |
| #291 (`16a1f62`) | A Claude run slot is given back after a fast exit; native Messages refusals are typed and immediate | See the table below |

**What a caller sees**, staged on both images:

| Request | Deploy 8 | This release |
|---|---|---|
| Native Messages, upstream 404 before any output | 502 `api_error`, after about 3 minutes | **404 `not_found_error`**, at once |
| The other refusals (Chat 400 and 404, Messages 400), normal answers | as in deploy 8's record | the same |
| Many Claude runs that end almost at once | after 8 of them, `CLAUDE_BUSY` until a restart | all answered |

**The epoch, in one paragraph.** The first start writes `kernel` / `defaultsEpoch` = `0` into the database, because the database is
older than this release. It never changes afterwards. At epoch 0 every default is the previous release's own. Production relies on no
default anyway: all fields of `smart-pools`, `subscription-login` and `provider-claude` are saved in `plugins.yml` (read
2026-12-17, 05:43Z). The first start makes one edit to `plugins.yml`: the `api-anthropic` entry, which was on without
settings, gets an explicit `subscriptionsOnly: false`. That is what it did before. An empty file `plugins.yml.lock` appears next to it.

**Also in the range:**
- `GET /v1/routes` words the tool support of Claude routes differently. Only those explanatory sentences changed.
- A Claude run whose processes cannot be confirmed ended now logs `claude.run_unreaped` at level warning. Deploy 8 kept such
  a slot silently. The checks below look for it.
- The settings page can save a value that equals its default, so that a later version cannot change it.

## Storage

**The schema grows in place; `user_version` stays 9.** The first start adds seven tables (`status_name_hours`,
`status_principal_hours`, `status_duration_hours`, `status_reversals`, `status_rebuild`, `status_rebuild_accounts`,
`status_retention`), three indexes and twelve triggers, in one transaction before the router is ready. On the production-size copy
that did not delay the start (Ready in 1.6 s, as deploy 8). Production then has 30 tables, from 23.

**The import runs in the background while the router answers.** It reads the journal newest first, 24 rows at a time, on the one
SQLite worker. Staged: about 42,900 rows in 24 to 28 s on an idle router and 35 to 56 s under load. The new tables take 0.4 MiB, far below their 64 MiB
limit.

**The triggers stay after a rollback, and that is intended.** The previous image ignores the new tables. Its requests are imported
when this release returns (191 rows in about 1 s in staging).

**Backup: a new label, `pre-status-hours-20261217`.** This release changes the schema, so the roll takes a fresh snapshot of the
database that deploy 8 closed. The snapshot of deploy 7 stays and is what a rollback verifies.
- `/data` had 1,966 MiB free of 4,956 on 2026-12-17 at 02:48Z. The new snapshot needs 840.4 MiB free and takes about 325 MiB. After it,
  five snapshots are kept, and three more label changes fit.
- The new image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).
- **A capture that fails or is killed does not use up its label.** The helper writes into a hidden directory,
  `/data/backups/.pre-status-hours-20261217-*`, and renames it only when it is complete. An error removes that directory; a kill
  leaves it. Staged with a kill in the middle: the revert's init verified the old snapshot, and a second roll with the same new label
  took its snapshot. What the kill left takes up to 325 MiB. Leave it there, tell the owner, and check the free space again before the
  next roll.
- If this release is rolled back and rolled again later, the same label only verifies the first snapshot. Take a new label then, so
  that the snapshot is of the database as it is at that time.

## Archive and image

- **Archive** `router-0.1.0-20261217-main-16a1f62.tar.gz`: 30,633,605 bytes, sha256
  `62ac91ff2c753cf64c96d3614b71f79c42fa87da4f842406ecaa4868b2d2d038`. Built from `git archive 16a1f62` in the pinned
  runtime `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same steps
  as deploy 8.
  - 18,623 members, all owned by 1000:1000, the 2,644 hard links inside the one root, no unsafe member, the same 17,597
    `node_modules` entries. `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1997 (the archive) and 1998 (its `.sha256`), uploaded after CI passed, both read back
  identical.
- **Publication:** Relay `packaging/router-main-16a1f62-20261217` at `3d5726b318b691e1ac4476c91ddcda872bb07fd0` changes only the
  `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 194940 succeeded (06:04:28 to 06:05:17Z). Its receipt
  `deployment-images-194940.json` (asset 1999) lists the router only and names the same archive sha256.
- **Image** `registry.chifor.me/llm-router/router@sha256:1f63f102ca5061bd7bb84dd8b8daa0060052eedae9f5760d2b697ddf34c65c2b`
  (tag `parity-3d5726b318b6-194940`).
  - Anonymous pull: 15 of 15 objects, digests and sizes verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label name 16a1f62. User 1000:1000,
    environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker `SCHEMA_VERSION` default 9.
  - The served bundle is `assets/index-m5Spvv6S.js`. `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

**No live seat was called.** As for deploy 8: the real Claude Code 2.1.283 against a stand-in for `api.anthropic.com`, on a network
with no way out, with one dummy token. New: the router ran under production's limits (4 CPU, 3,584 MiB).

A **production-size copy** that keeps production's floor, taken on 2026-12-17 at 05:16:23Z: 42,580 journal rows, 33 routes, 20
accounts, 57 plugins. The baseline is deploy 8's image, run on the copy first.

| Step | Image | Ready | Result |
|---|---|---|---|
| 1. Baseline: deploy 8 on the copy, with work | a85faa50 | 1.53 s | 57/57 plugins |
| 2. **Forward**, with work from the first second | 1f63f102 | 1.59 s | 57/57. Epoch `0`, `user_version` 9. 42,853 rows imported in 35 s (24 s without work) |
| 3. **Rollback as dev-worker-3 documents it** (settings re-saved first), with work | a85faa50 | 1.47 s | Configuration as in step 1 |
| 4. Forward again | 1f63f102 | 1.64 s | The 191 requests of step 3 imported in about 1 s. Configuration as in step 2 |
| 5. **Rollback with nothing but the revert**, with work | a85faa50 | 1.50 s | **Identical to step 3**, field by field, `plugins.yml` included |
| 6. Forward again | 1f63f102 | 1.58 s | As step 4 |
| 7. `SIGKILL` 6 s into the import, under load | 1f63f102 | 1.57 s | 36,085 rows still to import |
| 8. Deploy 8 over the half-finished import, with work | a85faa50 | 1.55 s | Serves as before. It logs the one expected `interrupted` |
| 9. Forward again | 1f63f102 | 1.62 s | The rest imported in 21 s. The tables claim no history before the next full hour |

**Staged again at 10:04Z on a fresh copy, because production had changed.** That morning the journal's evictions reached the coverage
floor, so this roll happens while they delete requests at the floor all the time. Steps 1 to 6 and the rehearsal of the roll gave the
same results: the configuration identical in both rollbacks, and 0 wrong counts. The import took 28 s idle and 50 s under load. In a
harder run, about 12 MiB of the oldest requests were evicted during the import, across an hour boundary: it took 56 s, with 0 wrong
counts, also after a rollback and a second start.

**Requests during the import are not slower.** Median and 95th percentile in milliseconds, over the first 40 s:

| Request | Deploy 8, no import | This release, importing |
|---|---|---|
| A whole Claude run (the stand-in waits 500 ms) | 1,088 / 1,270 | 1,082 / 1,220 |
| A request refused before routing, with its journal write | 2.4 / 44.5 | 2.3 / 7.8 |
| Status, 24 h window | 145 / 244 | 119 / 182 |
| The usage report | 226 / 295 | 189 / 256 |

**Status answers the same.** On one database, within one hour, both images gave identical answers for 24 h and 7 d, with and without
`coveredOnly=1`, during the import and after it.

**The run-slot leak.** With a stand-in that answers at once, eight runs on deploy 8 each took 10 s and kept their slot, and then every
Claude request ended in `CLAUDE_BUSY`. This release answered 40 of 40 such runs, each in under 0.7 s, with a Messages 404 in about
0.43 s. Zombie processes still stay until the pod restarts (73 after those 40 runs). They hold no slot any more, but they add up: see
"Claude run slots" below. Production had none after 14 hours of traffic, because real answers are not that fast.

**The new tables were recounted independently** after every run of this release, from the journal, with plain JSON parsing and none of
the router's SQL. In every hour that a table claims to cover, every key matched: 0 wrong of 124 (names), 136 (callers) and about 3,860
(latency). While deploy 8 runs on this database, its requests are missing from the new tables until this release returns and
imports them.

**The four aliases reach the same models as before** (`claude-fable-5-1`, `claude-opus-5-5`, `claude-sonnet-5`,
`claude-haiku-4-5-20251001`), with 2.1.283.

**Nothing of the configuration changed.** Accounts (tools, output limits, models, concurrency), routes, managed pools, plugin settings,
the offered models and the provider list were compared field by field before and after. The only differences are the epoch, the
explicit `subscriptionsOnly: false` and the wording in `/v1/routes`.

The staging volumes, network, token, certificates and configuration copy were removed afterwards.

## After the roll: two seconds without Claude, not caused by this release

This release went live on 2026-12-17 at 11:41:27Z (ailab #2436). During the watch, **the Claude provider was switched off from
11:42:38.354Z to 11:42:40.407Z. That was a staging error in the preparation of deploy 10, not an effect of this roll.** A staging script
ran its commands with the real `kubectl` against production, instead of against its test container.

- **What it changed:** it switched the plugin `provider-claude` off and on again. The audit has four entries for it, with the actor
  `administrator`: `plugin.change_requested` and `plugin.changed`, twice each. No Claude request arrived in those two seconds.
- **What it tried without effect:** it saved `provider-claude` settings. Some saves failed, the others repeated the saved values, and one
  with a key that this release does not know was refused with 400. A DELETE for two `kv` namespaces that this release does not have
  matched no rows.
- **Checked afterwards, twice:** 57 of 57 plugins active, the saved and the active settings equal, `pool-claude` with 5 of 5 targets, the
  configuration revision still 2984. Nothing had to be repaired.
- Staging scripts now have no access to the cluster, and a test proves it.

## What people will see right after the roll

Nothing different in normal use. Status shows the same figures. A request for a model that a Claude seat does not have says so at once
on native Messages, where it used to hang for about 3 minutes.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. **Before the merge**, all of this must
hold, or do not merge:
- the live router is deploy 8: its `/app/SOURCE_COMMIT` is b194391;
- the state to compare with is saved: accounts, routes, plugin settings, offered models, the configuration revision, the floor, the
  route clocks and the five Claude seats' usage readings;
- the snapshot that a rollback's init container checks again is intact. This must print `Previously completed router backup
  verified`:
  ```sh
  kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c \
    'test -f /data/backups/pre-covered-stats-20261216/COMPLETE && ROUTER_BACKUP_LABEL=pre-covered-stats-20261216 node /app/deploy/backup-router.mjs'
  ```
- `df /data` in the pod shows at least twice the size of `router.sqlite` plus 64 MiB free (840.4 MiB on 2026-12-17). Otherwise the init
  container fails after the old pod has stopped.

After the merge:
1. Flux reconciles and rolls the router. **First wait until the Deployment carries this change.** The block is deploy 7's, with
   this commit: it polls the pod template's `chifor.me/source-commit` against a wall-clock deadline, checks it once more after the
   loop, and runs `rollout status` only if it matches. Otherwise it prints `TIMEOUT` and returns nonzero within 10 minutes:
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
   A `TIMEOUT` is a stop: report it and check nothing else. Any other nonzero result means the change is applied but the
   rollout did not finish in time: go to the rollback triggers. **Expected gap: about 75 to 100 s with no Ready router pod**, with the
   fresh snapshot (deploy 7, which also took one, had 75 s). The init log reads `Router SQLite backup and associated files
   verified: pre-status-hours-20261217`.
2. Check:
   - the image on both containers, the annotations, `/app/SOURCE_COMMIT` (16a1f62), restarts 0, `/health` and `/ready` 200;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - every account, route, managed pool and plugin setting, and the offered models, exactly as before the roll. The one exception is
     `api-anthropic`, which now has the explicit `subscriptionsOnly: false`;
   - the configuration revision equals the value read before the roll. A higher one is fine only when `audit` explains every step of
     the difference with the router's own `account.health_changed`;
   - `user_version` 9, the seven new tables, no table lost; `defaultsEpoch` `0`, and no `legacyCompositionPending` left;
   - `api-anthropic` on, with `subscriptionsOnly` `false`;
   - **the background import has finished.** It needs half a minute to a minute after the start, and the router answers meanwhile. Repeat
     this read-only command until it prints epoch `0`, four times `ready` and (almost) nothing left; a few rows that just finished
     are normal:
     ```sh
     kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- node -e \
       "const d=new (require('node:sqlite').DatabaseSync)('/data/router.sqlite',{readOnly:true});console.log('epoch',d.prepare(\"SELECT value FROM kv WHERE ns='kernel' AND key='defaultsEpoch'\").get()?.value,d.prepare(\"SELECT group_concat(family||' '||phase,', ') f FROM status_coverage WHERE family NOT LIKE 'account-run%'\").get().f,'left',d.prepare(\"SELECT count(*) n FROM trajectories WHERE status!='open' AND (coalesce(status_claims,0)&14)!=14\").get().n)"
     ```
   - how the old pod stopped. Compare the floor with the value that was read before the roll, and with the time of that reading:
     - *equal, or later but still before that time:* a clean stop. Evictions move the floor forward all the time, to about the start of
       the oldest kept request. All 33 route clocks are as before;
     - *a full hour after that time:* an unclean stop. The clocks start again, and the new pod logged the one expected
       `journal.rollup_failed` (below);
   - the saved `claudeVersion` is 2.1.283, and neither `ROUTER_CLAUDE_CLI_CANARY` nor `ROUTER_CLAUDE_MODEL_ALIASES` is in the pod;
   - `claude-fable-9-9` on `pool-claude`: 400 `MODEL_NOT_SUPPORTED`. The usage readings of `claude` to `claude-5` are present and no
     probe has failed;
   - the log: no line at level error or fatal, no `claude.*` event at warning or above, no other `*.failed` storage line. One exception:
     `claude.run_unreaped` is not a failure of the roll and has its own answer ("Claude run slots" below);
   - the zombie count, with the command in "Claude run slots".
3. Watch for 10 minutes: restarts, the log rule, the zombie count, routed traffic on the accounts that were serving, `/data`.
4. Once, after the watch, the operator recounts production's new tables from the journal, read-only and in one read transaction, so
   that live requests do not disturb it. Every covered hour that the journal still holds completely must match. Earlier hours count
   more than the journal has, because the tables keep requests that the journal has evicted: that is their purpose. It reads the
   whole journal, so do not repeat it without a reason. A mismatch is not a rollback trigger, because nothing reads the tables yet: report it to dev-worker-3.

**Claude run slots.** Two things to look for. Both have the same answer: restart the router through a pod-template change, as deploy 8's
record describes. Do not roll back for either: deploy 8 leaves the same zombies and also loses a run slot with them. Never delete the
pod.
- **`claude.run_unreaped` in the log:** one of the 8 run slots is held until a restart. Restart at a quiet time, or at once when
  `CLAUDE_BUSY` appears.
- **Zombie processes.** A fast exit still leaves up to three, because process 1 of the container (`node`) does not collect them. They
  hold no slot, but each keeps a process id until the pod restarts. **Restart at 1,000 or more.** Nothing else limits them: the pod has
  no process limit, and the node allows 126,976 threads in all (read 2026-12-17). This prints the count:
  ```sh
  kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c 'cat /proc/[0-9]*/stat 2>/dev/null | grep -c ") Z "; true'
  ```
  It was 0 in production after 14 hours. If it grows in normal use, the cure is a process 1 that collects them, in a change of its own.

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails, the router container restarts before its first `/ready`, fewer than 57 plugins are active, or any
  plugin is `failed` or `pending`;
- an account, route, pool, plugin setting or offered model that differs from before the roll, that nobody changed, and that is not the
  exception in step 2;
- `defaultsEpoch` anything but `0`, or a configuration revision that fails step 2's rule: lower than the value before the roll, or
  higher without `audit` explaining every step;
- a `*.failed` storage line (`journal.rollup_failed` has its own rule below) or a journal write error; routes without
  `trackingSince` after a clean stop;
- the stats, usage or Status reads failing, or the import not finished after 10 minutes while requests are slow;
- routed traffic errors on accounts that were serving before the roll, other than usage limits.

`claude.run_unreaped` and `CLAUDE_BUSY` are **not** triggers: "Claude run slots" above has their answer.

**`journal.rollup_failed`.** Exactly one is expected, and only after an unclean stop: step `interrupted`, logged once as the
new pod starts. Anything else is a failure to investigate before the roll is called done: a second one, `interrupted` after a clean
stop, or any other step. Requests are still served, and the reads fall back to the journal, so it is not a rollback trigger by itself.
Step `recording` also means that a request was not recorded, and it moves the floor. Report the step and the time to dev-worker-3.

## Rollback

**Check one setting first**, with the command at the top of this record: the `api-anthropic` setting `subscriptionsOnly` must be `false`.
If somebody has turned it on, the previous image ignores it, and native Messages requests can reach paid API accounts again. If it
cannot be read, treat it as on. Staged: with the setting on, this release tried no API account for `pool-claude-api`, and deploy 8 on
the same data tried one. In that case, before the revert, do one of these:
- turn `api-anthropic` off on the Plugins page, if the router answers. That stops native Messages for everyone, and it holds across the
  rollback: on deploy 8 the plugin stayed off, `/v1/messages` answered 404, and Chat still worked (staged);
- or get the owner's agreement to lift the restriction.

**Nothing else has to be saved or changed.** dev-worker-3's procedure also re-saves the settings of `smart-pools`,
`subscription-login` and `provider-claude` before a rollback. That protects an installation that was *created* by this release
(epoch 1) and relies on its new defaults. Here the epoch is 0 and every field is saved, so the step writes back what is there.
Staged with and without it: accounts, routes, pools, settings and `plugins.yml` came out identical. Do not drop the new tables or
triggers, and do not touch the epoch.

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:a85faa5098078ade92c96a1b76a31c2d549bf0a491f10e0eab12d1c2f135e2a5`;
- the `chifor.me/source-commit` annotation `b1943911792d2e242224e9b32cfa7f0e0c14a02d`;
- the `chifor.me/release` annotation `router-0.1.0-20261217-main-b194391`;
- the backup label `pre-covered-stats-20261216`, whose snapshot is complete, so the init container only verifies it.

If the router is down when the revert merges, Flux can take about 6 minutes to apply it, because its `apps` layer first waits up to 5
minutes for the failed Deployment. After the revert merges, run Rollout step 1's block for the previous commit, then compare accounts,
routes, pools and settings with the saved state again:
```sh
want=b1943911792d2e242224e9b32cfa7f0e0c14a02d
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

After a rollback, deploy 8's two known weaknesses are back: a Messages 404 hangs for about 3 minutes, and a Claude run that ends
almost at once keeps its slot. Deploy 8's record says how to watch for that.

**If the init container fails on the old snapshot after a revert**, a second revert does not help. Follow "The kept snapshot fails its
check" in deploy 8's record. The check before the merge exists to make this unlikely.

The prepared revert branch `revert/llm-router-16a1f62` is this PR's head plus one commit that restores the values above in
`router.yaml`.
