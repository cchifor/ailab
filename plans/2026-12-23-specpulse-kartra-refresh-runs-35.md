# 2026-12-23: refresh the kartra.com workspace from the standalone (runs 33 to 35), with the 80bb608e release

The owner, 2026-12-23 ~15:40Z: "Release the latest version, including the database changes (new runs and features) of
specpulse.chifor.me to specpulse.ai".

This repeats the 2026-12-20 refresh. Its plan is `plans/2026-12-20-specpulse-kartra-refresh-delta.md` and its record
`docs/runbooks/specpulse-kartra-refresh-20261220.md`. This file names only what differs. The steps, locks, stage, scan,
transfer, sanitize, smoke, install, rollback, the Git scale-down and scale-up, postcheck and cleanup are unchanged.

## Facts (read-only, 15:45Z to 16:10Z)

| | Standalone | Hosted workspace (kartra.com) |
|---|---|---|
| Image | `80bb608e` (specpulse `682200b2`, #157 to #183), since 15:08Z (#2635) | `16e7e3c0` (`1abd7ac5`, #155); moves to `80bb608e` with #2636 |
| Migrations | 35, to `0035_manifest_files` | 30, to `0030_repository_quality` |
| Runs | 35 (33 on 12-21, 34 and 35 on 12-23); none running | 32 (the 12-20 refresh) |
| Open work | none: no lease, request, open job, unsettled call or open Quality job | 1,349 queued jobs, copied as they were on 12-20; nothing running |
| Database | 3.853 GiB | 3,112,517,632 B |
| Free | 8.86 GiB of 34.36 | 15.1 GiB of 40Gi after the restore point; 60Gi with #2636 |

- **Hosted writes since the 12-20 install:** B, the restore point below, was compared table by table with the 12-20
  refresh's own snapshot (`/data/.clone-20261220T223600Z/staged.db`, digest `aded7da7…`, verified), each table as a row
  count plus an order-independent digest of every row.
  - 95 tables are identical.
  - The 11 that differ are all ones that refresh cleared or carried, or that the workspace owns: `connection_audit`,
    `model_accounts`, `model_plugins`, `page_access`, `scheduler_state`, `seat_parks`, `secret_generation`, `secrets`,
    `settings`, `users` (4 to 13: the workspace's own members), `workspace_connections`.
  - So nothing outside them changed between the 12-20 install and B, timestamped or not.
- **The base:** `/data/.pre-roll-20261223-80bb608e/<realm>.db`, the release's restore point.
  - Taken 15:53:57Z to 15:58:33Z with the app idle, `ok` at `0030_repository_quality`.
  - 3,112,517,632 B, sha256 `948b7053248fde44a74b1451d4f089b02bcc825b0653c2ab717911c2c4804bfd`.
  - An empty `-wal` and a 32 KiB `-shm` lie beside it, from its own integrity check, so it is never opened in place.
- **The previous install's counts** (`FIRST_COUNTS`): 32 runs, 22,245 requirements and 1,190,207 CI cases, from the 12-20
  record.
  - 1,538 `ci_runs`, with fingerprint `dad1885f…`, read from the 12-20 snapshot. sanitize changes no count outside
    `CLEARED`, so the installed clone held exactly those. B holds the same 1,538 ids, read as a cross-check only.
- **What the release adds** (0031 to 0035, all additive): `quality_receipts`, `quality_poll`, `quality_defaults`; Metrics
  MCP (`mcp_config`, `mcp_keys`, `mcp_step_up`, `mcp_audit`, `metric_publications`, with triggers on `settings`,
  `users`, `mcp_config` and `mcp_keys`); and an index.
  - Metrics MCP is unavailable on specpulse.ai: no keyring is mounted, and each `mcp_config` starts disabled (#2636).

## What changes in the tooling (this PR)

1. **The base and the window.**
   - `BASE`, `BASE_SHA256` and `run.sh`'s `BASE_DB` move to the restore point above.
   - `WINDOW_FROM = 2026-12-20T22:36:00` is the 12-20 STAMP. `BASE_TAKEN = 2026-12-23T15:58:33`.
   - `FIRST_COUNTS` and `FIRST_CI_RUN_IDS` take the 12-20 install's values.
   - `LATE_KEYS` stay pinned to the 12-20 snapshot's digest, so they match nothing now: the five rows are in B.
2. **`NEW_SINCE_BASE`** is what migrating B from 0030 to 0035 adds: the three Quality tables and the five MCP tables.
   `make_base` refuses any other set.
3. **Metrics MCP: the source's state is never copied.**
   - **Cleared** (`SOURCE_ONLY`): `mcp_keys` (verifiers bound to the source's keyring and instance), `mcp_step_up`,
     `mcp_audit`, `metric_publications` (bound to the source's instance generation; the app writes them again at its
     next analysis).
     - They are cleared AFTER sanitize replaces the users, so anything 0034's user triggers write to `mcp_keys` or
       `mcp_audit` while the source's users are deleted is cleared too.
     - `invariants` requires them empty in the clone.
   - **Carried** (`CARRIED`, `HOSTED_OWNED_OK`): `mcp_config`, the workspace's own policy row.
     - 0033 gives each database a random `instance`, so the workspace's row never equals the source's or B's
       migrated copy.
     - It is deleted and inserted as a row, so neither 0034's `UPDATE` trigger on `mcp_config` nor 0033's
       `settings` triggers fire on it. sanitize changes no `sources` settings row.
   - **Needles:** the source's MCP verifiers and its instance id join `source_values`.
     - precheck refuses them in any table the clone keeps outside the cleared and carried ones (`skip=CLEARED`, which
       now covers `mcp_config`).
     - sanitize requires them absent from the clone's bytes.
   - **`TARGET_EMPTY`** adds the four cleared MCP tables. A workspace with an MCP key, attempt, audit row or
     publication of its own stops at `target_state`, before anything of its own could be dropped.
4. **The queue.** The source has no open job, so `QUEUED_OK = {}` and `RUN_LAST = 35`.
   - `expect` (live and snapshot) and `postcheck` require runs 1 to 35 and no open job.
   - The workspace's 1,349 copied queued jobs are replaced by the source's settled ones.
   - The schedule stays paused (the owner's 12-18 setting, carried).
5. **The image:** `podcheck.py` `WANT` and `helper.yaml` move to `80bb608e`. `runs-compare.py`: `MIN_LAST` 35,
   `FIRST_NEW` 33.
6. **Tests:**
   - `test_quiet.py` and `test_late_rows.py` check the production pins as literals, then run the mechanism on the 12-20
     pins, set in the test.
   - New cases: the empty queue (quiet and expect, 1-34, 1-35, 1-36); `target_state` refuses a workspace MCP row in each
     cleared table and carries `mcp_config`.
   - `test_runs_compare.py` moves to 35 runs.
   - All six suites pass in `python:3.12-slim`.

## Carried, and what it means this time

- `page_access` is the workspace's: Quality and Validation stay `off` on specpulse.ai (the standalone has Quality on).
  Turning them on is the owner's setting, in the workspace's Settings. The data is copied either way.
- `users` (13), `secrets` (`github_token`), `model_plugins`, the judgement row, the two operational fields (the
  schedule stays paused) and `mcp_config`.

## Order

1. **The release** (#2636): restore point (done), pin, roll, the runbook's checks, and the Metrics MCP check.
   - Then read the workspace's Quality and MCP counts. The new build's Quality worker may write `quality_receipts` or
     `quality_poll`, and precheck would refuse a hosted write there. If it does, stop and decide.
2. **This PR,** reviewed by Codex and Fable on the plan and the code, then by both bots.
3. **`SCAN_PRIOR`:** read-only in the source pod, compare each standalone backup's stored secrets (names and digests)
   with the live ones.
   - Name the backups that hold a replaced key, or set `SCAN_PRIOR=none` if none does.
   - Never delete `pre-model-accounts-0027-20261218.db`.
4. **Online, app up:** `check`, `snapshot` (03:00Z to 22:59Z only), `scan`, `transfer`, `precheck`.
5. **Rehearsal, app up** (new this time; no downtime). In a scratch root on the `customers` volume
   (`CLONE_ROOT=/data/.rehearsal-<STAMP>`, `CLONE_BASE_SHA256`, `CLONE_FIRST_COUNTS`):
   - an online-backup copy of the live workspace and of the registry;
   - hard links to B and to the transferred `staged.db`;
   - then precheck, sanitize, smoke and install there, so the MCP triggers, the carried row and the new routes meet the
     real data before any downtime.
   - Removed after. It needs about 18 GiB.
6. **The window.**
   - The scale-down PR is ready before the window. The scale-up PR is opened in advance against the scale-down branch,
     titled `WIP:`, so its CI and reviews finish early. After `install`, its base moves to `main` (same head).
   - Both are merged by the owner tool at their approved heads.
   - Then `pre-down`, `wait-down`, `helper-up`, `sanitize`, `smoke`, `install`, `helper-down`, the scale-up,
     `wait-up`, `postcheck`, `runs-compare.py 35 33`.
7. **After:** the owner's signed-in look at specpulse.ai; `cleanup` of this stage and of the 12-20 stage (`staged.db`
   and `base.db`; `before/` is kept); a record PR.

## Rollback

- **Before `install`:** nothing changed. Scale back up.
- **After `install`, before the app opens the clone:** `rollback` restores `before/app.db`.
- **Later:** an owner decision, because the workspace has been written since. The restore points stay.
