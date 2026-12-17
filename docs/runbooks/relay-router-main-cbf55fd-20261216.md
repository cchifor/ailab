# Router release of `main` cbf55fd: a seven-day Status window and covered statistics (2026-12-16)

Status: **rolled on 2026-12-16 at 15:53Z; every check passed and no rollback trigger was met** (ailab #2426, merge
`2014d0149a5d8ffaab96714a8a596108fa365832`). This is deploy 7 of the router series, after deploy 6
(`relay-router-main-a0de901-20261216.md`). It falls under the owner's standing approval for releases, pins and rolls;
dev-worker-3 asked for it (bus 5496).

## Results

- **Gap: 75 s with no Ready router pod**, from the stop of the old pod at 15:53:53Z to Ready at 15:55:08Z. 27 s of it was the fresh
  snapshot with its checks (15:54:29 to 15:54:56Z; 323.0 MiB). From start to Ready: 9 s. No request was cut.
- **The old pod stopped cleanly.** The floor stayed 2026-12-16T10:33:18.090Z, the 33 route clocks and the schema did not change, and
  there was nothing to import.
- **The covered check passed** at 15:55:12Z and again at 16:05:47Z. In the 10-minute watch: 0 restarts, 142
  requests complete, 2 cancelled by their client, none failed.
- **The configuration revision can rise without anybody changing anything.** It went to 2982 at 14:31Z, before the roll (claude-2), and
  to 2983 on 2026-12-17 at 01:27Z (claude-3). Both were the router's own `account.health_changed`. Step 2 and the rollback triggers
  below now allow that.
- **The 24-hour reading, on 2026-12-17 at 10:00:08Z: partial, by 19 minutes.** The window started at 11:00Z the day before, and the
  figures are verified from 11:19:12Z, so Status reads "since Wed 13:19" (Bucharest). 6 h and 12 h were complete. 7 d was partial, as
  expected. The flagged and the flagless total were equal (42,628). That does not make the window complete: both count only what the
  journal still holds, from 11:19:12Z on. It means that no unverified request is left in it.
- **This record's forecast for Thursday 10:00Z was wrong, because the journal holds less than it assumed.** In its 256 MiB the journal
  held 29.4 hours before the roll, 23.6 hours on 2026-12-17 at 05:49Z, 22.8 at 06:47Z and 22.7 at 10:00Z. Evictions passed the old
  floor (10:33:18Z) that morning, not at 16:00Z, and the floor now moves with them.
- **What that means for Status.** A 24 h window needs 23 hours of journal at the start of an hour and almost 24 at its end. At this
  traffic the journal does not hold that, so 24 h can read "since ..." on an ordinary day. The figures it shows are right. Nothing in
  this release has to be fixed. A complete 24 h needs either the hourly totals of llm-router #285, once Status reads them, or a larger
  journal.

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
- Space at 14:45Z: the database is 388.2 MiB (the same size as at deploy 4), the script requires twice that plus 64 MiB
  (840.4 MiB), and `/data` has 1,838 MiB free of 4,956. The last three snapshots took 325 to 337 MiB, so about 1,500 MiB
  stay free after this one.
- The five older snapshots stayed at this roll, all `COMPLETE`. Nothing prunes them. Two were deleted afterwards (below).
- The new image's `deploy/backup-router.mjs` is byte-identical to the live image's (sha256 `63be6a39b3ce7e58…`).

**Decided 2026-12-16: the two oldest snapshots are deleted.** The owner approved it, and the operator deleted
`pre-worker-budgets-20261109` and `pre-inference-sessions-20261124` at 19:13Z. Read back on 2026-12-17 at 01:59Z,
`/data/backups` holds four snapshots, all `COMPLETE`: `pre-route-usage-20261214`, `pre-route-lifecycle-20261214`,
`pre-status-rollups-20261216` and `pre-covered-stats-20261216`. `/data` has 1,966 MiB free, so four more label changes fit
at today's sizes. The check runs after Recreate has stopped the old pod, so a label change that fails it leaves **no router
running** until the label is reverted.

What follows is the choice as it stood before that decision. The candidates, oldest first, each row adding to the one above:

| Delete | Frees in total | Label changes that then fit after this roll |
|---|---|---|
| nothing | 0 | 2, perhaps 3 |
| `pre-worker-budgets-20261109` (298.1 MiB) | 298 MiB | 3 |
| and `pre-inference-sessions-20261124` (154.8 MiB) | 453 MiB | 4 |
| and `pre-route-usage-20261214` (337.2 MiB) | 790 MiB | 5 |
| and `pre-route-lifecycle-20261214` (329.5 MiB) | 1,120 MiB | 6 |

The first two were three to five weeks old. `llm-router-worker-budgets-rollout.md` kept `pre-worker-budgets-20261109` "until
a newer consistent generation and retention decision exist", and both exist now. `pre-route-lifecycle-20261214` is the label that a rollback past deploy 6 names, so keep it until this roll has stood. Keep
`pre-status-rollups-20261216`, which this change's rollback names, and the new one.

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
overrun, OOM, node loss), the floor becomes the next full hour after the new start, and the 24 h window is complete 23 hours
after that hour. dev-worker-3 confirmed that this is the intended behaviour.

**A new database** (empty volume): `raw_floor` 0, `coveredFrom` 1970-01-01, as dev-worker-3 said. Production does not take
this path.

The staging volumes, network, token and configuration copy were removed afterwards.

## What people will see right after the roll

*Written before the roll. The end of the 24 h caption and the date on which evictions reach the floor came out differently: see
"Results".*

Times are Europe/Bucharest with UTC in brackets. They assume a clean stop of the old pod, so the floor stays Wed 12:33
(10:33Z). The roll deletes nothing: the journal keeps its earlier requests, Activity still lists them, and the account
cards' weekly figures come from the usage report as before. Status only stops counting what it cannot vouch for.

- **The default 24 h window reads "since Wed 12:33".** Requests counts only from then, so it shows far fewer requests than
  before the roll. Errors shows the number of failures in place of the error rate. Bars that start before Wed 13:00 stay
  blank. This ends at **Thu 12:00 (10:00Z)**.
- **30m, 1h and 3h look as before.** 6h reads "since Wed 12:33" until Wed 18:30 (16:30Z), and 12h until Thu 00:30 (22:30Z).
- **Why Thu 10:00Z, and neither 10:33Z nor 11:00Z.** The server starts a window at
  `Math.floor(until / bucketMs) * bucketMs - (STATS_BUCKETS - 1) * bucketMs`
  (llm-router cbf55fd, `packages/modules/stats/index.ts` line 11; `STATS_BUCKETS` is 24). It rounds the request time
  *down* to a bucket and goes back **23** buckets, not 24, because the last bucket is the running one. So the start is "24
  hours ago" rounded **up** to the next bucket, and the window covers 23 to 24 hours. Status drops the caption as soon as
  `coveredFrom` is not later than that start (`apps/web/pages/status/history.ts` line 18). Worked example, 24 h: at Thu
  09:59Z the start is 09:00Z minus 23 hours, Wed 10:00Z, still before the floor. At Thu 10:00Z it is 10:00Z minus 23 hours,
  Wed 11:00Z, after the floor. Going back 24 buckets would give 11:00Z. Staged: the 24 h request of run 1, at 14:34:28Z,
  answered `since` 2026-12-15T15:00:00.000Z, not 14:00Z. The published image's own `windowBounds`, evaluated for every second
  against the floor 10:33:18.090Z:

  | Window | Bucket | First request without the caption | The window start then | The window start one second earlier |
  |---|---|---|---|---|
  | 6h | 15 min | Wed 16:30:00Z | Wed 10:45Z | Wed 10:30Z, before the floor |
  | 12h | 30 min | Wed 22:30:00Z | Wed 11:00Z | Wed 10:30Z, before the floor |
  | 24h | 1 h | Thu 10:00:00Z | Wed 11:00Z | Wed 10:00Z, before the floor |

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
   `rollout status` reports deploy 6's finished rollout as a success. The block polls the pod template's
   `chifor.me/source-commit` against a wall-clock deadline and checks it once more after the loop. `rollout status` runs
   only if it matches. Otherwise the block prints `TIMEOUT` and returns nonzero, always within 10 minutes: no new poll
   starts after 540 s, and `timeout` ends each poll after 15 s even when the API server does not answer. `--request-timeout`
   alone does not bound a poll, because `kubectl` retries its discovery request: against a server that never answers, one
   `get` with `--request-timeout=10s` took 50 s. Tested at full length with a `kubectl` that hangs, and with the real one
   against such a server: `TIMEOUT` and exit 1 after 565 s. A wrong commit gives the same after 540 s, the right one runs
   `rollout status`, and a `rollout status` that hangs ends with 124 after 330 s:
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
   A `TIMEOUT` is a stop: report it and check nothing else. Any other nonzero result means the change is applied but the
   rollout did not finish in time (124 if `kubectl` itself hung): go to the rollback triggers. **Expected gap: about 65 to
   100 s with no Ready router pod**, with the fresh snapshot. Deploy 6, which also took one, had 76 s: 25 s of volume attach,
   8 s of image pull, 28 s of snapshot and 8 s from start to Ready. Expect **start to Ready** of about 8 s, without deploy
   6's first-time DDL and import. The startup probe allows 180 s. The init log reads `Router SQLite backup and associated
   files verified: pre-covered-stats-20261216`, and `/data/backups/pre-covered-stats-20261216/COMPLETE` exists.
2. Check:
   - the image and annotations on the pod, and `/app/SOURCE_COMMIT` (cbf55fd); restarts 0;
   - `GET /admin/v1/plugins`: 57 active, none `pending` or `failed`;
   - `GET /admin/v1/config`: the revision equals the value read before the roll. A higher one is fine only when `audit` explains every
     step of the difference with the router's own `account.health_changed` (a seat's cooldown starting or ending);
   - how the old pod stopped. Compare the floor with the value that was read before the roll, and with the time of that reading:
     - *equal, or later but still before that time:* a clean stop. Evictions move the floor forward, to about the start of the oldest
       kept request. All 33 routes keep `trackingSince` (2026-12-14T19:26:07.560Z);
     - *a full hour after that time:* an unclean stop. The route clocks start again, and the new pod logged the one expected
       `journal.rollup_failed` (below);

     *These two points were amended after the roll, for later rolls. The roll itself was checked against the plain rule: revision and
     floor unchanged. Both were;*
   - the log: no other `*.failed` storage line. `user_version` 9, 23 tables;
   - dev-worker-3's checks, as in Staging: the two flagged windows, the two refusals, the flagless 24 h without
     `coveredFrom`, and the two bundle strings. The covered check below judges their totals, not one pair of reads. Status
     reads "since Wed 12:33" on 24 h;
   - **the covered check**, while the flagged 24 h answer has a numeric `coveredFrom` later than its `since`. Live requests
     keep arriving, so one pair of reads proves nothing. Take a *bracket*, back to back: the flagless 24 h total (U1), the
     flagged one (F) and the flagless one again (U2). Count the older requests that the journal still keeps (O), read-only, with
     the two times from the flagged answer:
     `SELECT count(*) FROM trajectories WHERE started_at >= <since> AND started_at < <coveredFrom>`.
     - Take the bracket again if `since`, `coveredFrom` or O changed on the way (a new hour, an eviction), or if O is not
       more than twice U2 − U1.
     - It **passes** when F lies between U1 − O and U2 − O. A healthy router always passes, however many requests arrive,
       because every total only grows. One passing bracket settles the check.
     - It **fails** when F lies outside that range by more than U2 − U1, the requests that arrived meanwhile. Anything between
       settles nothing: take another.
     - The check fails only when **three brackets in a row** fail.

     Staged with 12 requests a second: a right answer passed on the first bracket, and a single wrong read failed one bracket
     and passed the next. A flagged total that still counted the older requests missed by 23,053 in all three brackets, with 3
     or 4 requests arriving in each.
3. `validate-live`: the failing checks must be deploy 5's set (codex text, codex stream, codex tool call), or a subset.
   Deploy 6 did not run it.
4. Watch for 10 minutes: restarts, journal writes, routed traffic on the accounts that were serving, and `df /data`.

**Rollback triggers.** Roll back (below) on any one of these:
- the init container fails, the router container restarts before its first `/ready`, fewer than 57 plugins are active, or
  any plugin is `failed` or `pending`;
- a `*.failed` storage line (`journal.rollup_failed` has its own rule below) or a journal write error; routes without
  `trackingSince` after a clean stop, or a configuration revision that fails step 2's rule: lower than the value before the roll, or
  higher without `audit` explaining every step (*amended after the roll, as in step 2*);
- `GET /admin/v1/usage` or the Status reads failing, or the flagless `stats` answer carrying `coveredFrom`;
- **the covered check of step 2 fails**, by that rule and no other. Then one side is wrong. The flagged side is the one this
  release changes: `readStats` clips only that path
  (`packages/adapters/sqlite/stats.mjs` lines 161 and 189), so a flagged total that includes the older requests means the
  clip failed, and Status presents unverified figures as covered. A flagless total that has lost them would mean the clip
  reached the callers that did not ask for it, which is a trigger too;
- the `validate-live` failing set is not equal to deploy 5's, and not a subset of it;
- routed traffic errors on accounts that were serving before the roll.

**Equal totals are not a trigger by themselves.** They are right when `coveredFrom` is null (after an unclean stop the
answer is unclipped on purpose), when `coveredFrom` is not later than `since` (every window once its time above has passed),
and when the journal keeps no request between the two.

**`journal.rollup_failed`.** Exactly one is expected, and only after an unclean stop: step `interrupted`, logged once as the
new pod starts, with the floor on the next full hour. Anything else is a failure to investigate before the roll is called
done: a second one, `interrupted` after a clean stop, or any other step (`projection`, `maintenance`, `read`, `recording`,
`expiry`, `capacity`). Stop and report it with its step and time. `recording` also moves the floor, because a request was
not recorded.

**Expected readings, not rollback triggers:** "since Wed 12:33" on Status until the times above, and after an unclean stop the
floor on the next full hour with **History incomplete** until then. A rollback hides them but does not restore any history.

## Rollback

Revert this change. That restores:
- the router and backup-init image
  `registry.chifor.me/llm-router/router@sha256:3d1029455c123b631f57506fa232c38eec8960e44f56ef0967be41c414eba98c`;
- the `chifor.me/source-commit` annotation `a0de90131f6ad13aa43aa97bb364c925800842a5`;
- the `chifor.me/release` annotation `router-0.1.0-20261216-main-a0de901`;
- the backup label `pre-status-rollups-20261216`, whose snapshot is complete, so the init container only verifies it.

After the revert merges, run Rollout step 1's block for the previous commit. Only `want` differs, and the deadlines are the
same:
```sh
want=a0de90131f6ad13aa43aa97bb364c925800842a5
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

No data step (staged, runs 2 and 4). Both images use the same tables, claims and floor, so no import or gap follows. The
previous image ignores `coveredOnly=1`. A tab that still has the new page then shows **History incomplete** on 7 d and its
usual figures on shorter windows; after a reload the old page returns, and it reads a saved 7 d choice as 24 h. The
`pre-covered-stats-20261216` snapshot is there in case a restore is ever needed; a restore is an owner decision, not part of
the rollback. The prepared revert branch `revert/llm-router-cbf55fd` is this PR's head plus one commit that restores the
values above in `router.yaml`.
