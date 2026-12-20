# 2026-12-20: refresh the kartra.com workspace from the standalone again (runs 30 and later): the delta

The owner, 2026-12-20 ~16:09Z: "merge the new data from specpulse.chifor.me to specpulse.ai". At 16:25Z: "Fix key,
finish, then copy". The owner re-keys the standalone's model account, the queued work of runs 31 and 32 finishes there,
and then the complete data is copied.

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
