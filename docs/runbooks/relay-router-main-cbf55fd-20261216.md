# Router release of `main` cbf55fd: a seven-day Status window and covered statistics (2026-12-16)

Status: **image published and staged; the pin is held (`no-automerge`) for the operator**, who tells the dev workers,
merges and announces the roll. This is deploy 7 of the router series, after deploy 6
(`relay-router-main-a0de901-20261216.md`). It falls under the owner's standing approval for releases, pins and rolls;
dev-worker-3 asked for it (bus 5496).

## What ships

llm-router `main` at `cbf55fdbf2f0d25674f7e361917922ddfcb4b665`, the merge of #281 (14:15Z). CI passed on that commit
(llm-router run 194060, a push on `main`). The live router runs `a0de901` (deploy 6, ReplicaSet revision 136), image
`registry.chifor.me/llm-router/router@sha256:3d1029455c123b631f57506fa232c38eec8960e44f56ef0967be41c414eba98c`.
`git log --first-parent a0de901..cbf55fd` is 4 merges, 48 files, exactly dev-worker-3's list. (`main`'s run at #278 failed
in the browser suite; the runs at #280, #282 and #281 passed.)

| PR | Change | Live effect at the roll |
|---|---|---|
| #278 (`af11d23`) | An account's whole email shows on its Status card, shortened only when the card has no room | The Status page |
| #280 (`243c75c`) | Status offers 30m to 7d. It sends `coveredOnly=1` with every window read, and says so when a window reaches back past the recorded history. Its browser cache moves to version 4 | The Status page: see "What people will see" |
| #281 (`cbf55fd`) | `coveredOnly=1` on `GET /admin/v1/stats` (with `window` only): count from the later of `since` and the journal's verified start, and answer that start as `coveredFrom`. The Assistant's and MCP's `route_stats` tool takes the same option, which the request did not name | An additive query flag and answer field. Without the flag, answers keep their shape |
| #282 (`fcc059e`) | The plan for complete weekly rollups (B1) | None |

**Nothing else changes.** No `Dockerfile`, `deploy/`, `scripts/`, `package.json`, lockfile or `.npmrc`; no
`process.env` read, configuration field, HTTP route or `SCHEMA_VERSION`. `sqlite-worker.mjs` shows 568 changed lines, but
281 of its lines only go from CRLF to LF endings: ignoring line endings, the change is 4 lines added and 2 removed. The web
bundle is new: `assets/index-DGs9CsIX.js` and `assets/index-laFxsc7E.css` (were `index-C5_BHvDJ.js` and
`index-DVWGOTZg.css`).

## Storage

**No DDL on an existing database.** The rollups module has the same six `CREATE`/`ALTER` statements as the live image, and
they were already applied by deploy 6. Staging shows the same schema digest before and after. The one new write-side rule
applies to a database the new build **creates**: its floor is 0, because it has no earlier history to lose. An existing
database keeps its row (`INSERT OR IGNORE`, `packages/adapters/sqlite/account-rollups.mjs`, `install()`).

**The floor.** `status_coverage.raw_floor` for the `account` family is the time from which the journal is known to be
complete. Production's was 2026-12-16T10:33:18.090Z at 14:19Z, the moment deploy 6 installed the table. What moves it, and
only forward:
- evicting or purging a row moves it past that row's start, when that is later than the floor. Today's evictions remove rows
  older than the floor, so they do not move it yet;
- a lost recording, or an **unclean stop**, moves it to the next full hour. A clean stop does not move it. Staged below.

**No import.** Nothing is pending on production (0 rows at 14:19Z), and deploy 6's rollups are complete, so the new image
has nothing to import. Staging confirms it.

**Backup.** The init label moves to `pre-covered-stats-20261216`, as on deploy 6, so the roll takes a fresh snapshot of the
database the previous image closed. This release would not need one for its schema. It is taken because deploy 6's snapshot
(`pre-status-rollups-20261216`) predates the `status_coverage` table: a restore from it would restart the floor at the time
of the restore. Keeping the old label instead would skip the capture and shorten the gap by about 25 s.
- Space at 14:19Z: the database is 388.2 MiB, the script requires twice that plus 64 MiB (840.4 MiB), and `/data` has
  1,838 MiB free of 4,956. The last snapshot took 325 MiB, so about 1,510 MiB stay free.
- The five older snapshots stay, all `COMPLETE`: `pre-worker-budgets-20261109`, `pre-inference-sessions-20261124`,
  `pre-route-usage-20261214`, `pre-route-lifecycle-20261214` and `pre-status-rollups-20261216`. Nothing prunes them: at this
  size, three more fresh snapshots fit after this one, the last with about 20 MiB to spare.
- The new image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).

## Archive and image

- **Archive** `router-0.1.0-20261216-main-cbf55fd.tar.gz`: 30,579,533 bytes, sha256
  `b189be1283ed5267ee633be15ddbc4e11a0dd756ba860ef8a1b83a50ddbf6398`. Built from `git archive cbf55fd` in the pinned
  runtime `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`, the same steps
  as deploy 6, and uploaded only after CI run 194060 passed.
  - 18,611 members, all owned by 1000:1000, the 2,644 hard links inside the one root, no unsafe member. `SOURCE_COMMIT`
    and the manifest name cbf55fd. Against deploy 6's archive, only the web bundle's files differ by name.
  - `scripts/smoke-production.mjs` passed with no network.
- **Relay release v0.2.0** (id 75): assets 1972 (the archive) and 1973 (its `.sha256`), both read back identical.
- **Publication:** Relay `packaging/router-main-cbf55fd-20261216` at `22f1b6b7ce8f9b5a532da296543754c108703e0e`, off
  deploy 6's `ab2ecc6a`, changes only the `router` entry of `deploy/ci/releases.json`. `deploy-images.yaml` run 194074
  succeeded (14:29:40 to 14:31:01Z). Its receipt `deployment-images-194074.json` (asset 1974) lists the router only.
- **Image** `registry.chifor.me/llm-router/router@sha256:b3881aa4c3e36c6913db9a7a0c398de3f793d1d9ea609f0394d3321c5c43584c`
  (tag `parity-22f1b6b7ce8f-194074`).
  - Anonymous pull: 15 of 15 objects, digests and sizes verified.
  - `/app/SOURCE_COMMIT`, the manifest and the `org.opencontainers.image.revision` label name cbf55fd. User 1000:1000,
    environment names `PATH`, `NODE_VERSION` and `NODE_ENV`, Node 26.10.0, SQLite 3.53.4, worker `SCHEMA_VERSION` default 9.
  - The served bundle contains "Last 7 days" and `coveredOnly=1`. `scripts/smoke-production.mjs` passed in the image with
    no network.

## Staging

A **production-size copy that keeps production's floor**, taken at 14:20:55Z the same way as deploy 6's: `VACUUM INTO` in
the live pod's `/tmp` (1.3 s), chat, sessions and images deleted there, the journal kept, no secrets key, the pod's copy
removed afterwards. 42,791 journal rows (3 open) over 29.4 hours, revision 2981, 23 tables, nothing pending, raw floor
2026-12-16T10:33:18.090Z.

**One preparation matters here.** A copy of a *running* router still holds its two run markers, the `route_usage_runs` row
and the `account-run:<id>` row of `status_coverage`. The next start would read them as a crash and move the floor. Both were
removed first, as the old pod's clean close does at the roll. Every run used the published images, with no egress, the
live `ROUTER_PLUGIN_CONFIG` and a staging-only token, on the same volume in this order:

| Run | Image | Ready (from process start) | Result |
|---|---|---|---|
| 0. The live image's start and clean stop, as at the roll | 3d102945 | 2.33 s | 57/57 plugins, revision 2981. It ignores the flag. Flagless 24 h total 33,327; 7 d 42,791 |
| Backup with the new label, at the init limits (1 CPU, 512 MiB), on a copy | b3881aa4 | — | Capture 6.4 s, then verify-only 3.6 s. The snapshot holds the floor |
| 1. **Forward** | b3881aa4 | 3.01 s | 24 h with the flag: total **8,494**, `since` unchanged, `coveredFrom` 10:33:18.090Z. Flagless: 33,327, as in run 0 |
| 2. **Rollback**, with 300 rows written | 3d102945 | 2.93 s | Serves as in run 0. Its rows are claimed as it writes them (0 pending after the stop) |
| 3. **Forward again**, with 20 rows written | b3881aa4 | 2.06 s | As run 1, counting the new rows |
| 4. The live image again, no writes | 3d102945 | 3.76 s | As run 0: with and without the flag, the same totals |
| 5. Forward, with 1,200 rows written | b3881aa4 | 2.73 s | **An eviction**: the 300 oldest rows went (all older than the floor). The floor did not move |
| 6. Forward, no writes | b3881aa4 | 2.23 s | All checks pass: 10,014 with the flag, 34,847 without |

**Across runs 0 to 6** the raw floor stayed 2026-12-16T10:33:18.090Z, the coverage row stayed `ready` at revision 1, the
schema digest (`6a1971cb5c53a295`), `user_version` 9 and 23 tables did not change, and nothing was pending at any start:
**no import ran**. `quick_check` was ok after every stop, and the clean stops took 0.7 to 1.0 s (3.4 s after run 5's burst).
No `*.failed` storage line.

- **The figures are right, not only smaller.** Counted separately in SQL, the rows that started at or after the floor
  are 8,494 for run 1 and 10,014 for run 6: the same totals the new image answered with the flag.
- **The flagless answers keep their shape.** The digest of their key paths and value types is identical on both images, for
  `window=24h`, `window=7d` (`15714e23…`) and `hours=24` (`90ecdec7…`).
- **dev-worker-3's checks** (run 6):

  | Request | New image | Live image |
  |---|---|---|
  | `stats?window=24h&coveredOnly=1` | `coveredFrom` 10:33:18.090Z, `since` unchanged, total not above the flagless one | flag ignored |
  | `stats?window=24h` and `stats?hours=24` | no `coveredFrom` | no `coveredFrom` |
  | `stats?window=7d&coveredOnly=1` | `bucketMs` 25200000, 24 slots | the same, flag ignored |
  | `stats?window=24h&coveredOnly=2` | 400 `INVALID_QUERY` | 200, flag ignored |
  | `stats?hours=24&coveredOnly=1` | 400 `INVALID_QUERY` | 200, flag ignored |
  | the bundle has "Last 7 days" and `coveredOnly=1` | yes | no |

**An unclean stop before the new image**, on a copy of run 0's state: the live image was killed (`SIGKILL`) and the new one
started. The new image consumed the old run's marker, logged one `journal.rollup_failed` warning (step `interrupted`) and
moved the floor to the next full hour, 15:00Z. Until that hour the flagged reads answered `coveredFrom: null` with the
unclipped figures, which Status shows as **History incomplete**. So if the old pod is killed at the roll (grace period
overrun, OOM, node loss), the dates below move to the next full hour after the new start.

**A new database** (empty volume): `raw_floor` 0, `coveredFrom` 1970-01-01, as dev-worker-3 said. Production does not take
this path.

The staging volumes, network, token and configuration copy were removed afterwards.

## What people will see right after the roll

Times are Europe/Bucharest with UTC in brackets. They assume a clean stop of the old pod, so the floor stays Wed 12:33
(10:33Z). The roll deletes nothing: the journal keeps its earlier requests, Activity still lists them, and the account
cards' weekly figures come from the usage report as before. Status only stops counting what it cannot vouch for.

- **The default 24 h window reads "since Wed 12:33".** Requests counts only from then, so it shows far fewer requests than
  before the roll. Errors shows the number of failures in place of the error rate. Bars that start before Wed 13:00 stay
  blank. This ends at **Thu 12:00 (10:00Z)**, when the 24 h window, which starts on the hour, no longer reaches back past
  the floor. That is 33 minutes before dev-worker-3's estimate of about Thu 10:33Z.
- **30m, 1h and 3h look as before.** 6h reads "since Wed 12:33" until Wed 18:30 (16:30Z), and 12h until Thu 00:30 (22:30Z).
- **7 d stays partial** until the weekly rollups (B1) ship: the journal keeps about 30 hours. It first reads "since Wed
  12:33". From about Thu 18:00 (16:00Z), evictions reach the floor and its date moves forward with the oldest kept request.
- **24 h needs the journal to hold 24 hours.** It held 29.4 hours at 14:20Z, with 34,425 requests in the last 24 hours. The
  journal is capped at 256 MiB, about 43,000 requests at today's sizes. On a day busier than that, the 24 h window would go
  back to a "since" date. That is an honest reading, not a fault.
- The first load after the roll shows no remembered figures, because the page's saved cache changes version. A tab left
  open keeps the old page until it is reloaded.

## Rollout

The operator tells the four dev workers, merges through the owner gate and announces the roll. Before the merge, read
production's floor (`raw_floor` of the `account` row in `status_coverage`, read-only) and the configuration revision. Then:
1. Flux reconciles and rolls the router. **First wait until the Deployment carries this change.** Until Flux applies it,
   `rollout status` reports deploy 6's finished rollout as a success. Poll every 10 s, for at most 10 minutes, until the pod
   template's `chifor.me/source-commit` is cbf55fd. Check it again after the loop: `rollout status` runs only if it matches,
   and otherwise the block prints `TIMEOUT` and returns nonzero:
   ```sh
   want=cbf55fdbf2f0d25674f7e361917922ddfcb4b665
   pinned() {
     [ "$(kubectl --context admin@ai -n llm-router get deploy llm-router \
       -o jsonpath='{.spec.template.metadata.annotations.chifor\.me/source-commit}')" = "$want" ]
   }
   for i in $(seq 60); do pinned && break; sleep 10; done
   if pinned; then
     kubectl --context admin@ai -n llm-router rollout status deploy/llm-router --timeout=300s
   else
     echo "TIMEOUT: after 10 minutes the Deployment does not carry $want"; false
   fi
   ```
   A `TIMEOUT` is a stop: Flux has not applied the change, so report it and check nothing else. **Expected gap: about 65 to
   100 s with no Ready router pod**, with the fresh snapshot. Deploy 6, which also took one, had 76 s: 25 s of volume attach,
   8 s of image pull, 28 s of snapshot and 8 s from start to Ready. Expect **start to Ready** of about 8 s, without deploy
   6's first-time DDL and import. The startup probe allows 180 s. The init log reads `Router SQLite backup and associated
   files verified: pre-covered-stats-20261216`, and `/data/backups/pre-covered-stats-20261216/COMPLETE` exists.
2. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (cbf55fd); restarts 0;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - `GET /admin/v1/config`: the revision equals the value before the roll, and all 33 routes keep `trackingSince`
     (2026-12-14T19:26:07.560Z);
   - the log: no `*.failed` storage line. One `journal.rollup_failed` with step `interrupted` means the old pod was killed;
   - the floor equals the value before the roll, or is the next full hour after an unclean stop; `user_version` 9, 23 tables;
   - dev-worker-3's checks, as in Staging: the two flagged windows, the two refusals, the flagless 24 h without
     `coveredFrom`, and the two bundle strings. Status reads "since Wed 12:33" on 24 h.
3. `validate-live`: the failing checks must be deploy 5's set (codex text, codex stream, codex tool call), or a subset.
   Deploy 6 did not run it.
4. Watch for 10 minutes: restarts, journal writes, routed traffic on the accounts that were serving, and `df /data`.

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails, the router container restarts before its first `/ready`, fewer than 57 plugins are active, or
  any plugin is `failed` or `pending`;
- a `*.failed` storage line other than `journal.rollup_failed`, or a journal write error; routes without `trackingSince`, or
  a configuration revision after the start that is not the value before the roll;
- `GET /admin/v1/usage` or the Status reads failing, the flagless `stats` answer carrying `coveredFrom`, or its figures
  dropping to the covered count;
- the `validate-live` failing set is not equal to deploy 5's, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll.

A floor that moved, "since Wed 12:33" on the Status page, or **History incomplete** after an unclean stop are **not** rollback
triggers: they are the expected readings above. A rollback hides them but does not restore any history.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:3d1029455c123b631f57506fa232c38eec8960e44f56ef0967be41c414eba98c`;
- the `chifor.me/source-commit` annotation `a0de90131f6ad13aa43aa97bb364c925800842a5`;
- the `chifor.me/release` annotation `router-0.1.0-20261216-main-a0de901`;
- the backup label `pre-status-rollups-20261216`, whose snapshot is complete, so the init container only verifies it.

After the revert merges, run Rollout step 1's block with `want=a0de90131f6ad13aa43aa97bb364c925800842a5`: `rollout status`
runs only once the Deployment carries the revert, and a `TIMEOUT` returns nonzero.

No data step (staged, runs 2 and 4). Both images use the same tables, claims and floor, so no import or gap follows. The
previous image ignores `coveredOnly=1`. A tab that still has the new page then shows **History incomplete** on 7 d and its
usual figures on shorter windows; after a reload the old page returns, and it reads a saved 7 d choice as 24 h. The
`pre-covered-stats-20261216` snapshot is there in case a restore is ever needed; a restore is an owner decision, not part of
the rollback. The prepared revert branch `revert/llm-router-cbf55fd` is this PR's head plus one commit that restores the
values above in `router.yaml`.
