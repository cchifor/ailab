# Router release of `main` b194391: Claude failures read correctly, and a Claude model catalogue that stays off (2026-12-17)

Status: **image published and staged; the pin is held (`no-automerge`) for the operator**, who tells the dev workers,
merges and announces the roll. This is deploy 8 of the router series, after deploy 7
(`relay-router-main-cbf55fd-20261216.md`). It falls under the owner's standing approval for releases, pins and rolls.

**When: on 2026-12-17 after about 10:40Z**, after the 24-hour Status reading of deploy 7. That reading was taken at 10:00Z. It is
partial, because of the journal's size (deploy 7's record), so this roll waits for nothing more.

## What ships

llm-router `main` at `b1943911792d2e242224e9b32cfa7f0e0c14a02d`, the merge of #284. CI passed on that commit (llm-router run
194445, a push on `main`). The live router runs `cbf55fd` (deploy 7), image
`registry.chifor.me/llm-router/router@sha256:b3881aa4c3e36c6913db9a7a0c398de3f793d1d9ea609f0394d3321c5c43584c`.
`git log --first-parent cbf55fd..b194391` is 2 merges, 57 files. #285 (`a2e8a09`) is **not** in it.

| PR | Change | Live effect at the roll |
|---|---|---|
| #283 (`3f1878d`) | Claude Code's failures are classified from its structured report | An upstream 400 or 404 before any output: see the table below |
| #284 (`b194391`) | A catalogue of Claude models, a CLI profile per seat, an isolated canary seat, pins for the four aliases | **Off.** Only its small side effects reach production: see below |

**What stays off, and what would switch it on.** A seat uses the catalogue for every model name (the *exact-model mode*) only
when `ROUTER_CLAUDE_CLI_CANARY` names that seat, when `ROUTER_CLAUDE_MODEL_ALIASES` holds valid pins, or when the saved
`claudeVersion` is 2.1.321 (`packages/modules/claude-models/index.ts`, `resolveClaudeSeat`). This deployment sets neither
variable, and the saved `claudeVersion` stays 2.1.283. 2.1.321 is now a version that an administrator can select on the
Plugins page. Do not: it needs its own staging and its own decision.

**What a caller sees on the four aliases** (`fable`, `opus`, `sonnet`, `haiku`), staged on both images:

| Request | Live image (cbf55fd) | New image |
|---|---|---|
| A normal answer, Chat or Messages | 200 | 200, the same request sent upstream |
| Chat, upstream 404 before any output | 502 `SEAT_PROTOCOL_ERROR` | **404 `MODEL_NOT_AVAILABLE`** |
| Chat, upstream 400 before any output | 502 `SEAT_PROTOCOL_ERROR` | **400 `INVALID_REQUEST`** |
| Messages, upstream 400 before any output | 502 `api_error` | **400 `invalid_request_error`**, with `code` `INVALID_REQUEST` |
| Messages, upstream 404 | 502 `api_error`, after about 3 minutes | the same: 502 after about 3 minutes |
| A model that no seat lists, such as `claude-fable-9-9` | 400 `MODEL_NOT_SUPPORTED`, no attempt | the same |

Two of these differ from the summary that came with the request:
- **An uncatalogued Claude model id does not answer 404 here.** 404 `MODEL_NOT_FOUND` exists only in the exact-model mode. In
  production the route refuses the name first, because no seat's `allowedModels` has it: 400 `MODEL_NOT_SUPPORTED`, no attempt,
  no seat and no Claude process, on both images. The post-roll check expects that.
- **A Messages request whose model the provider answers with 404 still ends in 502**, after about 3 minutes. Claude Code
  answers the 404 by sending a second, non-streamed request. The router's Messages gate allows one generation per admitted
  request and refuses it, and Claude Code then retries with growing waits, holding a Claude run slot meanwhile. The live image
  does the same, so this is not a regression, but #283 does not fix it.

**Also in the range, not in the request's list:**
- The router now starts Claude Code with the full model id (`--model claude-fable-5-1`) in place of the alias. Staged: the
  request that reaches the provider is the same on both images (below).
- The journal's attempt events record the CLI version and model (`claudeLaunch`) and the failure category. Only an
  administrator sees them. The previous image shows the field as redacted, so a rollback stays readable.
- The Messages error body gains `type` and `code` in the cases above.
- The Status page now always polls `GET /admin/v1/status`, also with discovery off, for the one new alert: a malformed
  canary or alias variable. Saving the two Claude plugins' settings without a change is now a no-op.
- `MCP`'s `router_request` no longer returns the `provider.process` events to a caller who is not an administrator.
- Before a Claude process starts, the router runs `claude --version` once per installed binary and caches the answer (about
  0.1 s, once after a start). The CLI installer is rewritten; the installed 2.1.283 is reused, with no download.
- `package.json` gains `semver` 7.8.5 as a direct dependency. It was already in the tree, so the archive has the same 17,597
  `node_modules` entries. `scripts/check-claude-canary.jq` is for an operator's workstation and is not in the image.

## Storage

**No DDL and no migration.** `SCHEMA_VERSION` stays 9. Staging shows the same schema digest (`6a1971cb5c53a295`), 23 tables and
`user_version` 9 before and after every run, the same floor, and nothing to import.

**Backup: the label stays `pre-covered-stats-20261216`.** A new label is worth its cost when the release changes the schema or
what a restore would lose. Neither holds here: the previous image reads every row the new one writes (staged), so a rollback
needs no restore, and deploy 7's snapshot already has the `status_coverage` table. Keeping the label means that the init
container only verifies the existing snapshot: a shorter gap, and no new space used. A restore from it would lose what was
recorded since 2026-12-16T15:54Z; that would be an owner decision in any case.
- `/data` at 2026-12-17T01:59Z: 1,966 MiB free of 4,956, and the database is 388.2 MiB. Four snapshots are kept, all `COMPLETE`:
  `pre-route-usage-20261214` (337.2 MiB), `pre-route-lifecycle-20261214` (329.5 MiB), `pre-status-rollups-20261216` (325.2 MiB)
  and `pre-covered-stats-20261216` (323.0 MiB). The operator deleted `pre-worker-budgets-20261109` and
  `pre-inference-sessions-20261124` on 2026-12-16 with the owner's approval; this change corrects the runbooks that listed
  them as kept.
- A new label needs twice the database plus 64 MiB free (840.4 MiB), so four more label changes fit. The next release that
  changes the schema takes one.
- The new image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).

## Archive and image

- **Archive** `router-0.1.0-20261217-main-b194391.tar.gz`: 30,607,541 bytes, sha256
  `1f26f4761adb4f4d6d8a616311a94eb62a59c400fdf80517643cf12c85134587`. Built from `git archive b194391` in the pinned
  runtime `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same steps
  as deploy 7, after CI run 194445 passed.
  - 18,621 members, all owned by 1000:1000, the 2,644 hard links inside the one root, no unsafe member. `SOURCE_COMMIT`
    and the manifest name b194391. `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1975 (the archive) and 1976 (its `.sha256`), both read back identical.
- **Publication:** Relay `packaging/router-main-b194391-20261217` at `6f6ee5cf7342f8d9f6dbb4dee05f9f44a56704cb` changes only the
  `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 194718 succeeded (01:55:47 to 01:57:17Z). Its receipt
  `deployment-images-194718.json` (asset 1977) lists the router only and names the same archive sha256.
- **Image** `registry.chifor.me/llm-router/router@sha256:a85faa5098078ade92c96a1b76a31c2d549bf0a491f10e0eab12d1c2f135e2a5`
  (tag `parity-6f6ee5cf7342-194718`).
  - Anonymous pull: 15 of 15 objects, digests and sizes verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label name b194391. User 1000:1000,
    environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker `SCHEMA_VERSION` default 9.
  - The served bundle (`assets/index-Dx_PKLgd.js`) contains `claudeOverrideError`. The stylesheet is unchanged.
    `scripts/smoke-production.mjs` passed in the image with no network.

## Staging

**No live seat was called.** The real Claude Code 2.1.283 (the binary of the live `/data/tools`, same sha256) ran in the router
under test, on a network with no way out. A stand-in with a staging-only certificate answered as `api.anthropic.com` and logged
the model id, effort and token limit of each request. The five Claude seats held one dummy token.

A **production-size copy** that keeps production's floor, taken at 01:40:21Z the same way as deploy 7's: `VACUUM INTO` in the live
pod's `/tmp`, chat, sessions and images deleted there, the journal kept, no secrets key, the pod's copy removed afterwards.
42,576 journal rows (2 open), 23 tables, raw floor 2026-12-16T10:33:18.090Z. The two run markers of the running router were
removed first. The published images, the live `ROUTER_PLUGIN_CONFIG`, the same volume in this order:

| Run | Image | Ready (from process start) | Result |
|---|---|---|---|
| 0. The live image | b3881aa4 | 1.68 s | 57/57 plugins. The alias requests answer 200; upstream 400 and 404 answer 502 |
| 1. **Forward** | a85faa50 | 1.56 s | 57/57. The answers of the table above, the Messages 404 included (502 after 172 s) |
| 2. **Rollback**, on the rows of run 1 | b3881aa4 | 1.54 s | As run 0. It reads the attempts that run 1 recorded, with the launch shown as `[REDACTED]` |
| 3. **Forward again** | a85faa50 | 1.40 s | As run 1 |

Across the four runs the floor, the schema digest, the route clocks and the configuration revision did not change, nothing was
pending, the integrity check was ok after every stop, and the clean stops took 0.6 to 0.7 s. No line at error or fatal.

**The four aliases reach the same models on both images.** The stand-in logged the same requests, byte-identical in model, effort,
token limit and thinking mode:

| Alias | Model id sent upstream, both images | Effort | Thinking |
|---|---|---|---|
| `fable` | `claude-fable-5-1` | high | adaptive |
| `opus` | `claude-opus-5-5` | medium | adaptive |
| `sonnet` | `claude-sonnet-5` | high | adaptive |
| `haiku` | `claude-haiku-4-5-20251001` | none | enabled |

On the new image the journal names 2.1.283 and that model id for each. `haiku` with an effort is refused on both (400
`UNSUPPORTED_SEAT_REQUEST`), and `fable` with effort `low` answers 200 on both.

**The usage probe** asks Haiku for one word and reads the plan's windows. Forced on all five seats for 8 minutes on each side (the
new one from the archive, before its image was published): 40 of 40 succeeded on both, in about 0.55 s, with the same request
upstream. It also works on a seat whose home directory is new.

**The roll rehearsed** in its own order: deploy 7's snapshot taken by the live image, a clean stop, the backup init of the new
image with the kept label (verify-only, 3.1 s against 4.8 s for the capture), the new image, and step 2's checks. All 17 passed.
The launch check passed on an answered `fable` request and on one that the stand-in refused at its limit. Started with a
malformed `ROUTER_CLAUDE_CLI_CANARY`, the router served as before and the checks failed, as they must: the admin alert, and
the log line `claude.invalid_overrides` at level error.

**Found while staging, on both images, and not a reason to wait: a Claude run that ends almost at once keeps its run slot for
good.** Claude Code starts a few file searches (`rg`) as it starts. When the answer arrives in under about 100 ms, it exits while
they still run. They pass to process 1 of the container, which is `node` and does not collect them, so they stay as zombies. The
router then never sees the run's process group end (`reap`, `packages/adapters/seat-host/index.ts`), waits 10 s and keeps the slot
taken, on purpose. After `maxRunning` such runs (8 here) every Claude request waits 60 s per attempt and ends in
`CLAUDE_BUSY`, until the pod restarts. The router's warning about it never reaches the log, because only one other plugin's
lines are exported (`packages/plugins/telemetry/plugin-logs.ts`).
- The stand-in caused it by answering instantly. With answers after 100 ms or more, none of 36 runs left a zombie. The runs above
  waited 500 ms.
- Production does not show it: after 10 hours of real traffic on the live image, at 2026-12-17T02:24Z, there were 0 zombies and no
  `CLAUDE_BUSY`. Rollout steps 2 and 3 check both, and say what to do.
- The fix belongs in llm-router (count a group of zombies as gone, or collect them) or in this Deployment (a process 1 that
  collects them). It is not part of this change.

The staging volumes, network, token, certificates and configuration copy were removed afterwards.

## What people will see right after the roll

Nothing different in normal use. A Chat request that the provider refuses with 400 or 404 now says so, where it used to look like a
router fault (502). Activity shows an administrator which Claude version and model each attempt started. Status looks the same.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. Shortly before the merge, save
the state to compare with: the configuration revision, the floor (`raw_floor` of the `account` row in `status_coverage`), and the
five seats' usage readings.

**Then verify the kept snapshot, while the old router still serves.** The new pod's init container runs the same check after the
old pod has stopped, and a failure there leaves no router running. The snapshot exists, so the helper only reads it:
```sh
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c \
  'test -f /data/backups/pre-covered-stats-20261216/COMPLETE && ROUTER_BACKUP_LABEL=pre-covered-stats-20261216 node /app/deploy/backup-router.mjs'
```
It must print `Previously completed router backup verified` and exit 0, as it did in production on 2026-12-17 at 02:38Z (2 s).
**Otherwise do not merge.** Put a fresh label in this pull request first, as under "The kept snapshot fails its check" below.

After the merge:
1. Flux reconciles and rolls the router. **First wait until the Deployment carries this change.** Until Flux applies it,
   `rollout status` reports deploy 7's finished rollout as a success. The block is deploy 7's, with this commit: it polls the
   pod template's `chifor.me/source-commit` against a wall-clock deadline, checks it once more after the loop, and runs
   `rollout status` only if it matches. Otherwise it prints `TIMEOUT` and returns nonzero within 10 minutes, also when the API
   server does not answer (deploy 7's record has the full-length tests):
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
   A `TIMEOUT` is a stop: report it and check nothing else. Any other nonzero result means the change is applied but the
   rollout did not finish in time (124 if `kubectl` itself hung): go to the rollback triggers. **Expected gap: about 55 to 75 s
   with no Ready router pod.** The last rolls that only verified a snapshot had 58 s (deploy 3) and 61 s (deploy 5); deploy 7,
   with a fresh one, had 75 s. From start to Ready, deploy 7 took 9 s. The init log reads `Previously completed router backup
   verified`.
2. Check:
   - the image on both containers, the annotations, `/app/SOURCE_COMMIT` (b194391), restarts 0, `/health` and `/ready` 200;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - the configuration revision equals the value read before the roll. A higher one is fine only when `audit` explains every step of
     the difference with the router's own `account.health_changed` (a seat's cooldown starting or ending);
   - how the old pod stopped. Compare the floor with the value that was read before the roll, and with the time of that reading
     (*amended on 2026-12-17: since that morning the journal's evictions move the floor all the time*):
     - *equal, or later but still before that time:* a clean stop. All 33 routes keep `trackingSince`;
     - *a full hour after that time:* an unclean stop. The route clocks start again, and the new pod logged the one expected
       `journal.rollup_failed` (below);
   - `user_version` 9, 23 tables, nothing pending;
   - the log: no line at level error or fatal, no `claude.*` event at warning or above, no other `*.failed` storage line;
   - the saved `claudeVersion` is 2.1.283, neither of the two variables is in the pod, and `GET /admin/v1/status` has no
     `claudeOverrideError`;
   - **dev-worker-3's `fable` request**, by the `x-request-id` it sends: the attempt's `claudeLaunch` is version 2.1.283 and
     model `claude-fable-5-1`. The launch is the check, not the answer: a seat at its Fable limit ends the request deferred
     with `RATE_LIMITED` after a real launch, which passes. If no seat can take Fable at all, nothing starts: send the request
     again when one can;
   - `claude-fable-9-9` on `pool-claude`: 400 `MODEL_NOT_SUPPORTED`, no attempt, no seat and so no Claude process;
   - the usage readings of `claude` to `claude-5`: the same reading shows the same windows, a newer one still has the weekly
     window, and no probe has failed;
   - the served bundle contains `claudeOverrideError`;
   - **Claude run slots**: no zombie process in the pod and no `CLAUDE_BUSY` in its log ("Found while staging" above). Both
     commands must print 0:
     ```sh
     kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c 'cat /proc/[0-9]*/stat 2>/dev/null | grep -c ") Z "; true'
     kubectl --context admin@ai -n llm-router logs deploy/llm-router -c router | grep -c CLAUDE_BUSY
     ```
3. Watch for 10 minutes: restarts, the log rule, the two run-slot counts, routed traffic on the accounts that were serving, and
   `df /data`.

**Zombies or `CLAUDE_BUSY`: restart the router, do not roll back.** Both images have this weakness, so a rollback would only cost a
second gap.
- Zombies stay above 0: some of the 8 run slots are lost until a restart. Claude requests still work. Report it, and restart at a
  quiet time.
- `CLAUDE_BUSY` **and** zombies: the slots are running out. Restart now.
- `CLAUDE_BUSY` without zombies: 8 Claude runs were active at once, which is load. Do nothing.

**To restart, change the pod template through Git**, so that the Deployment's `Recreate` strategy stops the old router, waits until it
is gone, and only then starts the new pod. Two routers must never have `/data` open at the same time.
1. In a pull request, add `chifor.me/restarted-at: "<the UTC time>"` to the pod template's annotations in `router.yaml`, or
   change it. The operator merges it through the owner gate. Other providers keep serving meanwhile.
2. Wait with step 1's block, with `want` set to that time and `restarted-at` in place of `source-commit` in the `jsonpath`. Expect
   one gap like the one above.

Do not delete the pod: its ReplicaSet starts the replacement at once, while the old router can still be writing to the same
`/data` for up to 60 s. Do not use `rollout restart` either: it respects `Recreate`, but Flux then removes its annotation, which
causes a second gap.

**On the day: Claude capacity.** At 2026-12-17T02:00Z four of the five Claude seats were at a weekly or Fable limit, and the
fifth, claude-5 (63 % of its week used), had just refused a Fable request. The first week to start again is claude-4's, on
2026-12-18 at 02:00Z. Deferred Claude requests after the roll are therefore expected, as before it, and are not a trigger by
themselves.

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails **for any reason other than the kept snapshot** (next section), the router container restarts before
  its first `/ready`, fewer than 57 plugins are active, or any plugin is `failed` or `pending`;
- a `*.failed` storage line (`journal.rollup_failed` has its own rule below) or a journal write error; routes without
  `trackingSince` after a clean stop; a configuration revision that fails step 2's rule: lower than the value before the roll, or higher
  without `audit` explaining every step;
- an attempt on a Claude alias whose `claudeLaunch` names another model than the table above, or a version other than 2.1.283;
- an alias answering 404 `MODEL_NOT_FOUND`, or `MODEL_NOT_AVAILABLE` on a model that answered before the roll;
- `GET /admin/v1/usage` or the Status reads failing;
- routed traffic errors on accounts that were serving before the roll, other than usage limits and `CLAUDE_BUSY` (step 3 has its
  own answer for that one).

**`journal.rollup_failed`.** Exactly one is expected, and only after an unclean stop: step `interrupted`, logged once as the
new pod starts, with the floor on the next full hour. Anything else is a failure to investigate before the roll is called
done: a second one, `interrupted` after a clean stop, or any other step. Stop and report it with its step and time.

## The kept snapshot fails its check

**A rollback does not help here.** Both images run the same helper on the same label, so the previous image fails on the same
snapshot, and no router runs. Read the init log first:
`kubectl --context admin@ai -n llm-router logs <pod> -c backup-before-inference-sessions`. It is this case when the log shows one of:
- `Backup checksum mismatch`, `Backup integrity check failed`, `Invalid backup manifest`, `Invalid backup filename`, or a JSON
  `SyntaxError` (a damaged `COMPLETE`);
- `ENOTEMPTY` on `/data/backups/pre-covered-stats-20261216`: `COMPLETE` or one of the files is missing.

**The recovery is a fresh label.** The helper then takes a new snapshot of the database that the old pod closed, next to the
failed one, which it does not open. The branch `recover/llm-router-b194391-label` is prepared: this pull request's head plus one
line, `ROUTER_BACKUP_LABEL` `pre-recovery-20261217`.
1. Leave the failed snapshot as it is: do not delete, repair or rename it. It is evidence, and what happens to it is the owner's
   decision.
2. The operator opens the pull request from that branch and merges it through the owner gate. That needs no further decision by the
   owner, because it only adds a snapshot. It needs 840.4 MiB free on `/data` (1,966 MiB were free on 2026-12-17).
3. The source commit does not change, so wait for the label instead. Flux can take about 6 minutes to apply this, because its
   `apps` layer first waits up to 5 minutes for the failed Deployment (`wait: true`, `timeout: 5m`). The block's 9 minutes cover
   that:
   ```sh
   want=pre-recovery-20261217
   end=$(($(date +%s) + 540))
   pinned() {
     [ "$(timeout 15 kubectl --context admin@ai -n llm-router --request-timeout=10s get deploy llm-router \
       -o jsonpath='{.spec.template.spec.initContainers[0].env[?(@.name=="ROUTER_BACKUP_LABEL")].value}')" = "$want" ]
   }
   while [ "$(date +%s)" -lt "$end" ]; do pinned && break; sleep 10; done
   if pinned; then
     timeout 330 kubectl --context admin@ai -n llm-router --request-timeout=310s rollout status deploy/llm-router --timeout=300s
   else
     echo "TIMEOUT: in 10 minutes the Deployment did not carry $want, or the API server did not answer"; false
   fi
   ```
4. Then go on with Rollout step 2. The init log reads `Router SQLite backup and associated files verified: pre-recovery-20261217`.
   Tell the owner about the failed snapshot.

**If the fresh snapshot fails too, stop.** `Insufficient backup space` means that space must be freed. An integrity failure of a
fresh copy means that the live database itself may be damaged. Do not try a third label, and do not remove the init container:
keep everything as it is, and ask the owner, with the init log. A restore, a deletion and a start without a backup are the owner's
decisions.

Staged on a copy, with one byte of the snapshot changed: the pre-merge command, the new image and the previous image all failed
with `Backup checksum mismatch`. With the fresh label the init captured, a second start verified it, the router was Ready in
1.63 s, and the failed snapshot was byte-identical afterwards. With `COMPLETE` missing, both images failed with `ENOTEMPTY`.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:b3881aa4c3e36c6913db9a7a0c398de3f793d1d9ea609f0394d3321c5c43584c`;
- the `chifor.me/source-commit` annotation `cbf55fdbf2f0d25674f7e361917922ddfcb4b665`;
- the `chifor.me/release` annotation `router-0.1.0-20261216-main-cbf55fd`.

The backup label does not change, so a revert cannot get past a failed snapshot (the section above). **After a recovery, a rollback
must keep the fresh label**, or the failed snapshot blocks the router again. The prepared revert branch does: merged after the
recovery branch, it restores the images and annotations and leaves `pre-recovery-20261217` (tested). If the router is down when
the revert merges, Flux can take about 6 minutes to apply it, as above.

After the revert merges, run Rollout step 1's block for the previous commit. Only `want` differs, and the deadlines are the same:
```sh
want=cbf55fdbf2f0d25674f7e361917922ddfcb4b665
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

No data step (staged, run 2). Both images use the same tables and floor, so no import or gap in the history follows. The
previous image reads the attempts the new one recorded, with the launch shown as redacted. The prepared revert branch
`revert/llm-router-b194391` is this PR's head plus one commit that restores the values above in `router.yaml`.
