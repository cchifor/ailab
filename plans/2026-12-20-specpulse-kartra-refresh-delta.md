# 2026-12-20: refresh the kartra.com workspace from the standalone again (runs 30 and later): the delta

The owner, 2026-12-20 ~16:09Z: "merge the new data from specpulse.chifor.me to specpulse.ai". At 16:25Z: "Fix key,
finish, then copy". The owner re-keys the standalone's model account, the queued work of runs 31 and 32 finishes there,
and then the complete data is copied.

> **20:12Z: superseded in part.** The owner decided "Copy run 32 as it is": no new run, and the queued jobs are copied
> as they are. See [the addendum](#addendum-2012z-copy-run-32-as-it-is) at the end. The rest of this file still holds
> where the addendum does not change it.

This repeats the 2026-12-18 refresh (`plans/2026-12-18-specpulse-kartra-refresh-plan.md`, record
`docs/runbooks/specpulse-kartra-refresh-20261218.md`), whose plan and tooling Codex reviewed (round 1 BLOCK, round 2
APPROVE WITH FIXES). This file names only what differs. The step order, the locks, the stage, scan, transfer, sanitize,
smoke, install, rollback, the Git scale-down and scale-up, postcheck and cleanup are unchanged.

## Facts (read-only, 16:12Z to 16:40Z)

| | Standalone | Hosted workspace |
|---|---|---|
| Image | `73d75774` (specpulse `d779d66b`, #152), rolled 16:23:49Z by ailab #2541 (`1fb3574a`) | `cfe62ea9` (specpulse `76908a29`, #148) |
| Migrations | 30, to `0030_repository_quality` | 28, to `0028_model_accounts` |
| Runs | 32 (30 manual 12-19, 31 scheduled 12-20 04:00Z, 32 manual 12:34Z) | 29 |
| Jobs / agent calls | 15,034 / 17,202; 1,349 `queued` (runs 31, 32) | 13,573 / 17,200; none open |
| Database | 3,272 MB + WAL | 2,394,669,056 B |
| Free on `/data` | 4,460 MiB of 25Gi (six rotating backups hold 16 GB) | 12,096 MiB of 20Gi |

- **Why jobs are queued.** Run 31's seat `router-api` failed authentication at 04:05:55Z and was parked. Its account
  secret held a key that was revoked on 12-18. Run 32 dispatched nothing. From #150 on, a scheduled occurrence also
  leaves assessment jobs queued on purpose. The gate (`quiet`) refuses any non-terminal job, and it stays that way: the
  copy starts only when the gate passes.
- **No hosted writes since the last refresh**, apart from the owner's schedule pause:
  - The workspace file was last written at 12-18 17:16:10Z (the pause), and its WAL is empty.
  - The two restore points (12-18 18:59Z and 12-19 17:18Z) are byte-identical (`e0f7e739…`).
  - Compared page by page with the live file, they differ only in page 1, at the header counters (bytes 24 to 27,
    40 to 43 and 92 to 95) that the backup API rewrites.
  - The only rows dated after the 12-18 snapshot are in workspace-owned tables (`settings`, `scheduler_state` and the
    two budget rows' period end). There are also 71 `requirement_holds` rows whose `until` lies in the future. They
    are byte-identical in the standalone's own 12-19 backup, so they are source rows.
- **No hosted edit before B either** (codex r1, finding 1). The standalone's 12-19 05:58Z backup (S0) holds the 12-18
  snapshot's state: the same high-water marks, with settings saved at 14:37:54Z. Each table was compared, as a row
  count plus an order-independent digest of all its rows (declared columns, rowid excluded), between S0 and the live
  workspace (logically B, above). At 16:52Z:
  - 88 of 98 tables are identical, holding 3,680,966 rows;
  - the 10 that differ are all ones the 12-18 transformation cleared or carried, or the workspace owns:
    `connection_audit`, `model_accounts`, `model_plugins`, `page_access`, `scheduler_state`, `secret_generation`,
    `secrets`, `settings`, `users` and `workspace_connections`;
  - so nothing outside them changed between the 12-18 install and now, timestamps or not.
- **Settings.** Salted digests of every effective field were compared, values never printed.
  - Non-judgement fields:
    - the workspace differs from S0 only in `operational.schedule_cron` (the pause; carried);
    - the standalone has not changed any since S0;
    - the workspace and the standalone differ only in `schedule_cron`.
  - Judgement fields: the workspace and the standalone differ in `refusal_fallback` and `seat`, as the 12-18 record
    says. The judgement row is carried whole.
- **The key.** The workspace has no model account and no connection. Its only stored secret is `github_token`. Its
  seat is the legacy `router` with its own `router-key` (fingerprint `da0632`), and `probe router: passed` at 16:40Z.
  So the revoked key is not in the workspace, and the copy brings none (the source's accounts and secrets are cleared).
  After the copy, hosted runs use the workspace's own key, as before.
- **The standalone's fix, so far** (read at 17:13Z, audit rows without values):
  - its model account failed `check-account` at 16:30:32Z and 16:37:05Z, and was dropped at 16:37:17Z;
  - it now has no model account, and `github_token` is its only stored secret;
  - no agent call since 16:00Z, and the 1,349 jobs are still `queued`. Logs for the last hour have no auth error.
  - Each of its five rotating backups, the newest being `specpulse-20261220T162809Z.db`, still holds the account and
    its secret. So any of them serves as `SCAN_PRIOR`: the dropped account counts as replaced.

## Order

1. **Grow `customers` 20Gi to 30Gi** (#2545). Then check the PVC capacity and `df` inside `web`.
2. **The release** to `73d75774`, as #2465 did:
   - first, the restore point `/data/.pre-roll-20261220-73d75774`, ending at `0028_model_accounts`;
   - then the pin PR (`deployment.yaml`'s three images; the install Job is untouched);
   - after the roll: migrations to 0030, integrity, 29 runs, `secret-check` (`github_token 310274 readable`), the seat
     probe, LAN and public `/login` 200, no failure lines;
   - then the workspace's Quality tables are read. The new build's worker may write them, and precheck would refuse
     a hosted write there.
3. **Tooling** (this PR).
4. **Wait** for the owner's re-key and the runs, until the source gate is QUIET.
5. **At resume, before `check`.** Report:
   - the job states per run for runs 31 and later, because `failed`, `cancelled` and `lost` also satisfy the gate;
   - the workspace's Quality table counts and its file's last write, against the post-roll reading;
   - the standalone's free space.
   - Also: the standalone's newest backup from before the re-key still exists (backups rotate), for example
     `/data/backups/specpulse-20261220T162809Z.db`. If none is left, stop and report: the revoked key cannot be
     searched for any more.
6. **The refresh** with a new STAMP, as on 12-18.
   - `scan` requires `SCAN_PRIOR`, naming that backup. Only an explicit `SCAN_PRIOR=none` waives it; a blank value
     refuses. run.sh records the value (`scan-prior`).
   - The scan refuses unless each named backup holds a model-account key, found by its secret name, that the snapshot
     no longer holds: changed under the same name, or gone. It prints counts, never values. If the owner fixes the seat
     without replacing that key, the revoked key is still in the snapshot's own needles, and `SCAN_PRIOR=none` is the
     deliberate waiver.
   - The standalone's daily backup (about 02:05Z) writes a full copy, and the source volume has no room for it and the
     temporary snapshot together. So `snapshot` refuses from 23:00Z to 02:59Z, and `scan` and `transfer` refuse from
     01:00Z to 02:59Z. If the copy is still on the source at 00:45Z, `cleanup-source` removes it.
   - No standalone roll may start between `snapshot` and the copy's removal: a roll's startup backup also writes a
     full copy to the same volume.
   - `runs-compare.py` runs after `postcheck` and before `cleanup`, while `staged.db` still exists.
7. **A record PR.**

## What changes in the tooling

1. **The base** is the workspace's restore point `/data/.pre-roll-20261218-ca70b60e/<realm>.db`:
   - taken 18:59:26Z on 12-18, before #2475's roll;
   - schema 0028, so the release's migrations reach it;
   - it is the 12-18 refresh's result plus the hosted's writes from 16:18Z to then.

   An empty `-wal` and a `-shm` lie beside it, left by the roll's own integrity check. An immutable open refuses them
   (`no_sidecars`), and a normal open could write the `-shm`, so the file is never opened by SQLite:
   - `base_source()` requires a plain file of the app user, no `-journal`, and a `-wal` that is absent or an empty
     plain file. Its bytes must match the pin `BASE_SHA256 = e0f7e739…`.
     - An empty WAL holds no committed frame, and the `-shm` holds no database page, so the main file alone is the
       whole database.
     - This assumes that nothing writes the file: nothing opens a restore point. The sidecars are checked before and
       after hashing, which narrows the window for such a write but does not close it.
   - `check` (`cmd_base`) runs only `base_source()`.
   - `make_base` (precheck):
     1. byte-copies it into `stage/base.db`;
     2. requires the original unchanged (size, mtime, digest) and the copy's digest equal to the pin;
     3. opens only the copy, for `quick_check`, the founder row and the counts;
     4. then migrates the copy as before.

   The original and its sidecars are never written.
2. **The window and the counts.**
   - `WINDOW_FROM = 2026-12-18T15:20:00` (that refresh's STAMP).
   - `BASE_TAKEN = 2026-12-18T18:59:27`.
   - `FIRST_COUNTS` = 29 runs, 18,198 requirements, 806,797 CI cases (the 12-18 install).
   - The known writes in the window: the owner's pause at 17:16:09Z, which saved all five `settings` rows (only
     `schedule_cron` changed), and `scheduler_state`. Both tables are workspace-owned.
   - Because all five settings rows were saved inside the window, `settings_writes` refuses ANY non-carried field
     that differs from the source's. Today none does. If the owner changes such a source setting before the copy,
     precheck refuses: that is the intended stop.
   - That rule reads the window from B's settings timestamps. `make_base` now refuses if migrating the copy changes
     B's settings rows, and precheck prints the classes found in the window (all five expected).
3. **The Quality tables** (0029, 0030): `quality_config`, `quality_runs`, `quality_sets`, `quality_jobs`,
   `quality_collections`, `quality_results`, `quality_line_facts` and `quality_file_facts` (`NEW_SINCE_BASE`).
   - The workspace never had them before the release, so it cannot have deleted a source row there.
   - `hosted_writes` does not count "old source row missing" in them. Without this exclusion, `quality_runs` rows for
     runs 1 to 29 (carrying old `effective_at` times) would count as hosted deletions.
   - `make_base` refuses unless migrating the base copy adds exactly these tables.
   - Hosted writes and deletions there still count, and they refuse (the tables are not workspace-owned). Deleted
     migration seeds still count too.
   - **Limitation:** a row the hosted app creates in these tables after its roll and deletes again before the copy
     looks the same as no row at all. The table-set guard cannot see that history. So the counts are read after the
     roll and again at resume (Order, steps 2 and 5).
4. **Token spend bound to an account.**
   - `source_bindings` refused any `token_spend` row with an `account_id`. The standalone dispatches through its guided
     account (`router-api`) since 12-18: 2 settled rows now (run 31), and the finishing runs will add more.
   - Those rows are the source's spend history, kept like the rest of the ledger. `account` holds the account's
     generated label and `account_id` its id. Specpulse never reads the id back: `agent/tokens.py` groups by label,
     and `web/model_accounts.py` only avoids reusing a label. The clone has no `model_accounts` row, so the id refers to
     nothing.
   - Now only rows whose state is not `settled` are refused (`IS NOT`, so a NULL refuses too). The count of settled rows
     and labels is printed after the checks. Run requests bound to an account are still refused.
   - `token_spend.account_id` is a plain `INTEGER` with no foreign key (0028, at `d779d66b`; the table's only foreign
     key is `call_id`). So clearing `model_accounts` neither fails nor cascades, and `foreign_key_check` does not flag
     the kept ids.
   - Labels: the workspace's own ledger rows must be a subset of the source's (`spend_writes`), so no hosted label is
     lost. A later account in the workspace skips a label the kept ledger already uses ("LLM Router 2"); that is
     cosmetic.
5. **The image:** `podcheck.py` `WANT` and `helper.yaml` move to `73d75774`. `test_transfer.sh` reads `WANT` from
   `podcheck.py` and checks that `helper.yaml` runs the same image.
6. **`runs-compare.py`** takes the last run id (`LAST`): each side must hold exactly runs 1 to `LAST`. `LAST` must be
   at least 32, the standalone's count before this refresh. The runs printed in detail are `FIRST_NEW` (default 30) to
   `LAST`.
7. **The Quality queue in the gate** (codex r1). `quiet()` also refuses unfinished `quality_jobs`: `queued`, `running`,
   or `failed` with fewer than 3 attempts, which is what the worker's claim takes (`quality/jobs.py` `PENDING`).
8. **The scan.**
   - Each stored secret of the snapshot and of each named backup must become a needle, the re-keyed account's
     included. This is counted per database, so a short value elsewhere cannot hide a missing one.
   - `scan` takes the source's earlier backups (`/data/backups/*.db`, opened immutable) as extra needle sources, so the
     revoked key is still searched for in the history the clone keeps. `SCAN_PRIOR` is required (Order, step 6).
   - The values stay in the source pod, as before.

## Carried, and what it means this time

- `page_access` is the workspace's. Migration 0029 inserts `('quality', 'off')`, so Quality stays off on specpulse.ai
  after the refresh (the standalone has `viewers`). Turning it on is the owner's setting, in the workspace.
- `model_plugins`, the judgement row, `secrets` (`github_token`), `users` (11) and the two operational fields are carried
  as before. The schedule stays paused.

## Free space

The numbers here are estimates. `check`, `snapshot` and `transfer` compute them again from measured bytes and refuse
when short.

- **Target.** After 30Gi, about 21.8 GiB is free, and about 19.6 GiB after the release's restore point.
  - `check` needs 4 x source + base + 2 GiB: 16.75 GiB at today's 3.13 GiB source. At an estimated 3.4 GiB after the
    runs, that is 17.8 GiB.
  - So the margin is about 1.8 GiB. No restore point is deleted.
- **Source.** `snapshot` needs the source's size + 1 GiB free on the standalone's volume: 4,150 MiB today, against 4,460
  MiB free.
  - Growth counts twice, because a bigger database also takes free space: about 155 MiB of growth uses up today's
    margin. Each run since 12-18 added 230 to 270 MB.
  - The standalone's backups rotate on the same volume. A roll's startup backup, or the daily one at about 02:05Z,
    writes a full copy before it prunes. While the snapshot's temporary copy exists (`snapshot` to `transfer`, minutes),
    no standalone roll may start.
  - So `snapshot` will probably refuse after the runs. The standalone's volume is outside this procedure (only read).
    Growing it, or pruning one of its backups, is the owner's decision, and must come before the copy.

## Tests

- The changed functions run online and read-only in `check` and `precheck`, before any downtime: a fault there is a
  refusal or an error, not a lost write.
- The transformation itself (sanitize, install) is unchanged.
- `test_inflation.py` and `test_transfer.sh` still pass. `test_transfer.sh` now also covers `SCAN_PRIOR` (unset, empty
  or blank refuses) and the backup-window guards. The new `test_scan.py` runs `cmd_scan` on synthetic databases with a
  stub `SecretStore`:
  - a prior backup with the replaced account key passes, and so does one whose account is gone since;
  - a prior backup identical to the snapshot, or differing only in another secret, refuses;
  - the old key in the snapshot's history is found only with the prior backup;
  - a short stored secret refuses in either database.
- `runs-compare.py` passes runs 1 to 32 and fails a gap (1 to 31 and 33), a `LAST` below 32, and a `LAST` above the
  run count, on synthetic files.
- Workstation results are indications only, given its memory defect.
- The synthetic rehearsal of 12-18 lived in scratch space and is not repeated.

## Risks left

- If the standalone rolls to a new schema before the copy, `migcheck` refuses, and another hosted release comes first.
- If the hosted build's Quality worker writes the workspace's Quality tables after the release, precheck refuses as a
  hosted write. That is read after the roll (Order, step 2) and decided then.
- A separate change to the standalone (router discovery) may roll it again before the hosted release. Then the release
  takes the standalone's newest build, and the tooling's pin follows it.

## Codex review (one round, 2026-12-20 16:44Z to 16:49Z, `gpt-6.3-astra`, read-only)

Verdict: **APPROVE WITH FIXES**: six fixes and three notes. All were addressed in this PR:

| # | Finding | Resolution |
|---|---|---|
| 1 | Two equal restore points cannot rule out a hosted edit between the install and B that kept timestamps and counts | Compared table by table with S0: 88 tables identical, and only the transformed or owned ones differ (Facts) |
| 2 | `quiet()` ignores `quality_jobs`; runs 31 and 32 may end in failed jobs | The gate refuses unfinished Quality jobs; job states per run are reported at resume |
| 3 | `state != 'settled'` lets a NULL through; the count was printed before validation | `IS NOT 'settled'`; the count is printed after the checks; labels noted |
| 4 | After the re-key, the revoked key is no longer in the snapshot's secret store, so scan cannot look for it | `scan` also takes needles from a backup made before the re-key; every stored secret must become a needle |
| 5 | Free-space figures; source growth counts twice; backups overlap the snapshot | Recomputed; no standalone roll from `snapshot` to `transfer`; growing the source volume is the owner's call |
| 6 | The settings statements contradicted each other; the window depends on B's timestamps surviving migration | Restated by field class; `make_base` refuses if migration changes B's settings rows; precheck prints the window classes |
| 7 | Note: a Quality row created and deleted after the roll cannot be seen | Documented; counts read after the roll and at resume |
| 8 | Note: the no-writer assumption | Documented; sidecars checked before and after hashing |
| 9 | Note: require `LAST >= 32`; run the runs check before cleanup; check the helper's image independently | All three |

## Addendum, 20:12Z: copy run 32 as it is

### Decisions

- **20:03:56Z.** The owner re-added the standalone's router account: `model_accounts` id 2, "LLM Router 2", method
  `router`. It was selected at 20:04:18Z, and that save wrote all five `settings` rows.
- **20:12Z.** The owner decided: "Copy run 32 as it is". There is no new run.
  - Run 32 had no `agents` stage: 0 agent calls, and its judgement jobs are still queued.
  - So the AI assessments on its pages are carried from run 29 (12-18). The owner accepts that.
- **The standalone's volume.** #2554 grew it from 25Gi to 35Gi. It merged at 19:58:59Z and resized online at 20:01:25Z,
  with no pod restart. #2556 (40Gi) was closed as superseded.

### Facts (read-only, 20:13Z to 20:18Z)

| | Standalone | Hosted workspace |
|---|---|---|
| Image | `6d07f0db` (specpulse `4eaa93a9`, #154), since 19:29:02Z (#2553) | `73d75774` (specpulse `d779d66b`, #152), since #2548 |
| Migrations | 30, to `0030_repository_quality` | 30, to `0030_repository_quality` |
| Runs | 32. None running, no lease, no pending request or schedule fire | 29 |
| Open jobs | 1,349 `queued`: 1,237 created by run 31 and 112 by run 32 (details below) | none |
| Agent calls | 17,202, the last created at 04:05:55Z | |
| Quality | 20 `quality_jobs`, all `done` | 0 rows in all eight Quality tables |
| Database | 3,275,644,928 B, plus a 57,712 B WAL | 2,394,718,208 B. Last written at 17:40:21Z (the roll's migrations); no WAL |
| Free on `/data` | 13,293,441,024 B of 35Gi | 20,406,050,816 B of 30Gi |

- **The queued jobs.**
  - None has a `dispatched_run`, an attempt or a reservation.
  - None has been updated since 12:34:42Z.
  - Only a run's `agents` stage takes a queued job (`agent/runner.py`; `recover_in_flight` in `agent/lifecycle.py`).
    The schedule never takes one outside a run.
- **The standalone's schedule** is `0 4 * * 0`, with `schedule_assessments` off. So the next scheduled run is
  12-27 04:00Z.
- **Settings.** Salted digests of every effective field were compared at 20:17Z; no value was printed.
  - The 20:04:18Z save changed only `judgement.seat`, compared with the 16:28Z backup.
  - Outside `judgement`, the workspace and the standalone differ only in `operational.schedule_cron`, which is carried.
  - Inside `judgement` (carried whole), they differ only in `refusal_fallback`.
  - Both sides have the same 45 fields.
  - So `settings_writes` has nothing to refuse.
- **Source-only state, cleared by the copy as before.** The standalone now has:
  - 2 stored secrets: `github_token`, and the new account's key `account_05320e…`. Both become scan needles.
  - 1 model account, 1 workspace connection, and 1 seat park.
- **`token_spend`.**
  - 2 settled rows are bound to the dropped account (id 1), which #2547 allows.
  - The 7 `pending` rows are from run 27 (12-17 10:07Z). The workspace holds the same 7 rows since the 12-18 copy.
- **Backups that still hold the dropped account:** `specpulse-20261220T020955Z.db` (0029), `…T133811Z.db` (0029) and
  `…T162809Z.db` (0030).
  - The two newer backups (`…T181134Z`, `…T193404Z`) no longer hold it.
  - Five rotate, and each new backup (a roll, or the daily one at about 02:05Z) prunes the oldest. So `…T162809Z`
    survives two more backups, and the third prunes it. By then the two older ones are gone too.
  - ~~Without a standalone roll, that third backup is the daily one on 12-23 at about 02:05Z.~~ The standalone's
    20:55Z roll was the first of them, so the deadline is now about 02:05Z on 12-22 (see the 21:40Z update below).
    The copy's `scan` must run before it.
- **The builds.** `6d07f0db` adds two specpulse PRs to `73d75774`. Neither adds a migration or a settings field.
  - #153, router discovery: `agent/router_seat.py`, `providers/`, `web/model_accounts.py`.
  - #154: at start, the hosted provision worker now requires the create-realm grant and an admin read that answers 200
    (`AdminApiAudienceMissing` otherwise). On Keycloak 26.8.2+, the installer also links `kc-admin-api` to
    `sp-provision`. That link has been live on the hosted Keycloak since 17:55:05Z (`docs/runbooks/specpulse-hosted.md`,
    "Incident 2026-12-20").

### What changes

1. **The hosted release to `6d07f0db`** (now `16e7e3c0`: see the 21:40Z update below). This is "Risks left", item 3:
   the release takes the standalone's newest build,
   and the tooling's pin follows it.
   - `run.sh` requires both pods on `podcheck.py`'s one `WANT`: `one_pod` checks the source pod too. So with the hosted
     on `73d75774`, `check` refuses at the source.
   - The release is done as in #2548: `deployment.yaml`'s three images, `test_specpulse_hosted_phase2.py`'s pins and the
     runbook's release paragraph. The install Job is untouched.
   - **No new restore point.** There is no migration, so a rollback is the pin's revert. The workspace has not been
     written since 17:40:21Z, so `.pre-roll-20261220-73d75774` plus `73d75774`'s own migrations still rebuild it. A
     fourth copy of 2.39 GB would cut `check`'s margin from 2.57 GiB to 0.34 GiB (see "Free space" below). If the
     operator wants one anyway, `customers` grows to 40Gi first, as #2545 did.
   - **Before the pin PR** (codex 20:26Z), read again:
     - the workspace file's last write is still 17:40:21Z, with no `-wal`;
     - no member is mid-provisioning (`run.sh`'s `pending` check);
     - **the new worker's start checks.** In the running `provision` container, the worker's own client takes a fresh
       token. It must carry the create-realm role and the `kc-admin-api` scope, and one admin read with it must answer
       200. Only booleans and the status are printed.

     If the file was written, take a restore point after all, with `customers` grown first. If the worker's checks
     would fail, stop: the release would take specpulse.ai down. Reverting the image cannot repair a missing Keycloak
     scope. It only brings back `73d75774`'s worker, whose own start passes today.
   - **Check after the roll**, as the runbook says:
     - 2/2 ready for 2 minutes, with no `provision` restart (#154's start checks);
     - migrations still 30, integrity, 29 runs, `secret-check`, the seat probe, and LAN and public `/login` 200;
     - the Quality tables still empty, and the workspace file's last write.

     If `provision` stops, specpulse.ai answers 503, as it did after the `73d75774` roll until 17:56Z: revert the pin
     at once.
2. **The image pin.** `podcheck.py` `WANT` and `helper.yaml` move to `6d07f0db`.
3. **The queued jobs** (`QUEUED_OK`, in `quiet()`). The gate accepts exactly `{31: 1237, 32: 112}`: jobs that are
   `queued`, with `dispatched_run` NULL, 0 attempts and no reservation, counted by `created_run`.
   - It is all or nothing. One job more or fewer, the same total split differently, another run, or any other open
     state still refuses, and so does everything else the gate checks. A job with a NULL state counts as open.
   - The same function serves the source's live and file gates, precheck and sanitize, so all four accept the same set.
   - The gate prints the count it accepted in its own read transaction: 1349, or 0 when no job is open.
4. **Run 32's state, exactly** (`expect`, codex 20:26Z). `quiet()` alone would also pass a later run that left the queue
   intact or drained it.
   - `expect` requires run ids exactly 1 to `RUN_LAST` (32), and the whole pinned queue.
   - `check` runs it on the live source. `snapshot` runs it on the snapshot, after the file gate. If it refuses there,
     run `cleanup-source` and report.
   - `postcheck` requires the same queue in the installed workspace, and no other open job.
5. **The workspace's schedule stays paused.** `target_state` (precheck, sanitize and install) refuses unless the carried
   `schedule_cron` is empty. It is `''` today, as the owner paused it on 12-18. `postcheck` checks the carried value
   again, and the scheduler state it recorded after the start.
   - **What it means on specpulse.ai:** the workspace gets 1,349 queued assessment jobs, and nothing takes them until
     someone starts a run there. That run assesses them with the workspace's own seat and budget, or supersedes the
     ones whose inputs no longer match the run's.
6. **`SCAN_PRIOR`** = `/data/backups/specpulse-20261220T162809Z.db`.
   - If it has rotated away, name another of the three backups listed in Facts.
   - If none is left, stop and report (Order, step 5, of the original plan).
   - `SCAN_PRIOR=none` is not allowed for this refresh.
   - If the owner changes the standalone's account again before `snapshot`, the key it replaces must be covered too:
     name a backup that holds it, and reassess before going on.
7. **`runs-compare.py`** with `LAST=32`, unchanged.

### Order, from the operator's go

1. This tooling PR, merged.
2. The hosted release PR, then the checks after the roll.
3. Read the state again before `check`:
   - on the standalone: still 32 runs, the queued set unchanged (the gate checks it too), the free space, and
     `…T162809Z` present;
   - on the hosted: the Quality tables and the file's last write.
   - **If a run has started on the standalone, tell the operator before `snapshot`.** A run changes the queued set, and
     the gate would refuse anyway.
4. The refresh with a new STAMP, as in Order step 6 above:
   - `snapshot` only from 03:00Z to 22:59Z;
   - `scan` before about 02:05Z on 12-22 (see Facts and the 21:40Z update);
   - no standalone roll from `snapshot` until the copy is removed;
   - after the scale-up, the sustained readiness check again: 2/2 for 2 minutes, with no `provision` restart;
   - `runs-compare.py` with `LAST=32`, after `postcheck` and before `cleanup`.
5. A record PR.

### Free space

- **Target.**
  - `check` needs 4 x source + base + 2 GiB: 4 x 3,275,702,640 + 2,394,669,056 + 2,147,483,648 = 17,644,963,264 B
    (16.43 GiB).
  - That leaves a margin of 2.57 GiB against today's free space.
  - The source does not grow while no run starts.
- **Source.**
  - `snapshot` needs the source + 1 GiB: 4.05 GiB, against 12.38 GiB free.
  - A roll's backup copy at the same time would still fit, but no roll may start while the snapshot exists.

### Tests

- `test_quiet.py` (new) runs `quiet()`, `cmd_gate`, `cmd_expect`, `require_queue`, `require_paused` and `target_state`
  on synthetic databases: 53 cases.
  - **`quiet()` passes** the pinned set with terminal history (kept 1349), and no open job at all (kept 0).
  - **`quiet()` refuses:**
    - one job more or fewer, the same total split 1238/111, a job of run 33, run 31's share alone, or a pinned job
      without a run;
    - a pinned job that was dispatched, attempted, or reserved (tokens or USD);
    - the set beside one attempted queued, reserved, sent, deferred, received or NULL-state job;
    - the set beside a running run, a lease row, a pending run request, a started schedule fire, an unsettled
      validation call, an agent call in flight, a held reservation, or an unfinished Quality job.
  - **The gate's message** gives the accepted count (1349, or 0), and the gate refuses a partial queue.
  - **`expect` passes** runs 1 to 32 with the pinned queue (live and file).
  - **`expect` refuses:**
    - runs 1 to 33, runs 1 to 31, or 32 runs with a gap;
    - a drained queue, or a queue one job short;
    - the queue beside an attempted queued, reserved or NULL-state job.

    Its refusal gives the counts by run, the open count and the runs.
  - **`require_queue`** is `expect`'s queue check, which `postcheck` runs in its own read transaction. It refuses a job
    short, an extra open job, and a run that took one.
  - **`require_paused`** passes only `''`. It refuses `'0 4 * * 0'`, `None` and `' '`.
  - **`target_state`**, on a minimal offline workspace, passes with `''` and refuses `'0 4 * * 0'`.
  - The calls are wired: `target_state` calls `require_paused`, `cmd_postcheck` calls both checks, and `cmd_expect`
    calls `require_queue`.
- `test_scan.py`, `test_inflation.py` and `test_transfer.sh` pass with the new pin (python 3.12, in a container).
- Read-only in the standalone pod at 20:38:14Z, with this `clone.py`:
  - `gate live` printed "GATE live QUIET (historical lost agent calls: 0; queued jobs kept as pinned: 1349)";
  - `expect live` printed "EXPECT live OK: runs 1 to 32, the pinned queue (1349 jobs), no other open job";
  - `migcheck`: 30, an exact match with the image.
- Workstation results are indications only, given its memory defect.

### Codex (one round, 20:23Z to 20:26Z, `gpt-6.3-astra`, read-only)

Verdict: **APPROVE WITH FIXES**, with five fixes and one note. All were addressed in this PR:

| # | Finding | Resolution |
|---|---|---|
| 1 | The gate printed the pin's count even when it accepted none | `quiet()` returns the count it accepted, from its own transaction; tested with 1349 and with 0 |
| 2 | A later run 33 that left the queue intact, or drained it, would pass `quiet()` | `expect`: runs exactly 1 to 32 and the whole pinned queue, in `check` and on the snapshot; `postcheck` checks the installed queue |
| 3 | `NOT IN` skips a NULL state | `state IS NULL OR …`; tests for NULL, `sent`, an extra attempted queued job, and a different split |
| 4 | Safety depends on the hosted schedule staying paused; sanitize carries any cron | `target_state` refuses a non-empty carried cron (precheck, sanitize, install); `postcheck` checks it again, and checks the queue and that no other job is open |
| 5 | Re-check that nothing has written the workspace, provisioning, and the new worker's prerequisites before the release; readiness after the scale-up | Added to the release step and to the order |
| 6 | Note: `…T162809Z` survives two more backups, not three; forbid `SCAN_PRIOR=none`; a further re-key needs its key covered | Corrected; all three in the `SCAN_PRIOR` item |

### Update 21:40Z: the standalone rolled to `16e7e3c0`; the operator's go

- **The roll.** At 20:55:27Z the standalone rolled to `16e7e3c0` (ailab `4bdd0099f`; specpulse `1abd7ac5`, #155,
  publish run 200209).
  - #155 changes the Quality UI and `quality/iterations.py`: no migration and no hosted code. The schema stays at 0030.
  - At 21:34:25Z, read-only with the merged `clone.py`: `gate live` QUIET with 1349 kept, and `expect live` OK (runs 1
    to 32, the pinned queue, no other open job). The open jobs are unchanged: 1,237 + 112 `queued`, none touched
    since 12:34:42Z.
- **The pin and the release target** move to `16e7e3c0` (`podcheck.py`, `helper.yaml`), replacing `6d07f0db` above.
  The hosted release goes from `73d75774` to `16e7e3c0` and carries #153, #154 and #155.
- **The backups.** The roll's startup backup `…T210047Z` pruned `…T020955Z`. Now `…T133811Z` and `…T162809Z` hold the
  dropped account.
  - The next backup (the daily one at about 02:05Z on 12-21) prunes `…T133811Z`. The one after (about 02:05Z on 12-22,
    or any roll before it) prunes `…T162809Z`.
  - So `scan` must run before about 02:05Z on 12-22, and before any second new backup.
- **The operator's go (21:3xZ):**
  - pin first;
  - read-only checks against `16e7e3c0`, including the provision worker's Keycloak access;
  - the hosted release following its runbook, **with the pre-release restore point first**;
  - then the copy, if at least 15 minutes of the snapshot window are left after all that, else from 03:00Z.
  - If the standalone rolls again before the copy: stop and report. The pin check stays fail-closed.
- **The restore point needs room.** At 30Gi it would leave `check` a margin of 0.34 GiB (Free space, above). So this
  PR also grows `customers` from 30Gi to 40Gi, online, as #2545 did. That leaves about 10 GiB of margin.
- **Free space on the source** after the roll: 12,806,283,264 B. `snapshot` needs 4.05 GiB.

### Update 23:05Z: `precheck` refused on five `ci_runs` rows; the operator's fix

**What ran.** Steps 1 to 3 of the go were done and verified by 22:35Z:
- #2570, the pin and `customers` at 40Gi;
- the read-only checks;
- #2571, the release to `16e7e3c0`, with the restore point `/data/.pre-roll-20261220-16e7e3c0` taken first.

The copy then ran with STAMP `20261220T223600Z`:
- `check`;
- `snapshot`: `aded7da7…`, run 32's state;
- `scan`, with the prior backup `…T162809Z`;
- `transfer`: digest equal, and the source's temporary copy removed.

**The refusal.** `precheck` refused at 22:58:03Z with `ci_runs: old source row missing 5`. The five are kartrainc/kartra-ai
CI runs:
- GitHub created them on 12-18 from 13:48Z to 14:46Z, and they finished before the 12-18 snapshot (15:20Z).
- In this snapshot their rowids are 1508 to 1530. The base's rows are 1 to 1311, and the 227 rows the base lacks are
  1312 to 1538.
- The workspace's `ci_runs` keys equal the base's (1,311).

**The premise, corrected by both reviewers.** B is the hosted restore point at `BASE_TAKEN` (18:59Z), not the 15:20Z
source snapshot. So the equal keys rule out a hosted deletion after B, but not one between the 12-18 install (16:16Z)
and B. The one bad reading would be that the copy brings back five rows the workspace deleted in that interval.

**The fix (one PR; Codex's (a) with Fable's (b)):**
- (a) `LATE_KEYS`: the five `(repository, ci_run_id)` tuples are exempt, only in `ci_runs`, only for snapshot
  `aded7da7…`, and only when the missing set is exactly those five. A sixth key, a substitute, one fewer or another
  digest refuses. Every hosted write, deletion and window write in `ci_runs` still refuses beside them. So does an
  ambiguous old row in any other protected table: outside `HOSTED_OWNED_OK`, and outside `SOURCE_ONLY`, whose rows the
  clone does not keep.
- (b) `FIRST_COUNTS["ci_runs"] = 1311`, so `first_counts(B)` requires B to hold as many `ci_runs` rows as the first
  clone did. A count proves cardinality only, not membership. So, after both review bots' findings on the PR,
  `first_counts` also requires B's `ci_runs` ids to match `FIRST_CI_RUN_IDS`. That is the fingerprint of the 1,311
  ids in the same record: sha256 of the decimal ids, sorted, one per line, `9516a097…`. A deletion offset by an
  insertion now refuses too.
  - The count is from the 12-18 record, never from B: the 12-18 runs check (`runs-collect.py`, 16:22:39Z, the record's
    "runs check 16:22:40Z OK"). It read the installed workspace after `postcheck` had matched its counts to sanitize's
    manifest, for every table except `users` and `scheduler_state`.
  - That output, on the workstation, lists 1,311 `ci_runs` ids, the largest `50308137963`, and none of the five. The
    12-18 snapshot and the live standalone had the same 1,311. This record shows that the five were not in the first
    clone. The fingerprint shows that B holds exactly the first clone's ids, so the workspace deleted none of them
    before B.
  - A read-only dry run before the merge used this PR's `clone.py` in the app's `web` container. It read the stage's
    `staged.db` and `base.db`, with both digests verified, and the workspace. `first_counts(B)` passed, and
    `check_writes` passed: `ci_runs: old source row missing, pinned (collected later) 5`, and nothing else refused.
- **Rejected:** (c), deciding by row id. `ci_runs`' rowid is implicit, so `VACUUM INTO` can renumber it, and a rowid
  cannot show the order across two databases.
- **The durable follow-up:** keep the previous installation's key manifest, its primary keys per table. A later
  refresh can then decide on earlier membership directly, without the timestamp heuristic.

**Resume.**
1. A read-only re-check that the standalone has not changed since the 22:41Z snapshot.
2. `precheck` again with the same STAMP; the staged copy and the scan are still valid.
3. `pre-down`; then the scale-down #2575 by owner merge; then the window steps.
4. The scale-up, by owner merge after `helper-down`.
5. `wait-up`, the readiness check, `postcheck`, the runs check (`LAST=32`) and `cleanup`.

### Update 2026-12-21 01:20Z: run 32 installed; the record

The resume order above ran from 00:01Z. Run 32 is installed, and the app was back at 01:00:08Z. The record is
`docs/runbooks/specpulse-kartra-refresh-20261220.md`.
- The runs check differed only on `seat_parks`: the source's run-31 park, which the clone does not keep (`CLEARED`).
  The operator accepted it as by design. `runs-compare.py` no longer compares the hosted per-run counts through
  `CLEARED` tables. Through the emptied ones, the hosted total must be 0.
- `cleanup` is deferred until the owner's signed-in check of specpulse.ai.