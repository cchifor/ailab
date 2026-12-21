# Record: the kartra.com workspace refreshed from the standalone again (run 32), and the release (2026-12-20/21)

The owner asked, in the operator session on 2026-12-20 at about 16:09Z: "merge the new data from specpulse.chifor.me to
specpulse.ai". At 20:12Z: "Copy run 32 as it is".

The 12-18 refresh (`specpulse-kartra-refresh-20261218.md`) gave the workspace runs 1 to 29. The standalone has run 30
to 32 since. This refresh replaced the workspace's data with the standalone's again. It kept, as on 12-18, what belongs
to the workspace: its users, its stored secret, its judgement settings, its page access, its model plugins and two
operational fields.

- **Source:** the standalone `apps/specpulse`, `/data/specpulse.db`. It was only read. It keeps running, unchanged.
- **Target:** customer `sp-1c3d4381c297bf3674e8a2b798ff3e5c` (kartra.com), `/data/workspaces/<customer>/app.db`.
- **Plan and decisions:** `plans/2026-12-20-specpulse-kartra-refresh-delta.md`, with its dated "Update" sections.
- **Tooling, as executed:** `scripts/specpulse-clone/`, copied out of Git and checked file by file against the
  commit's blob ids (13 files, 0 mismatches).
  - `check` to `transfer` ran from `f7374059` (#2571's merge).
  - `precheck` onwards ran from `36a8d2bf` (#2577's merge). It changed only `clone.py` and added `test_late_rows.py`.

## 1. The release (16e7e3c0, the standalone's build since 20:55Z)

| Step | Result |
|---|---|
| Keycloak, read-only | 21:38Z: 16e7e3c0's `provision.py` `Admin.authenticate(require_grant=True)` in the hosted `provision` container: token 200, the `kc-admin-api` scope granted, `/admin/serverinfo` 200 |
| restore point | 21:39:57Z: `/data/.pre-roll-20261220-16e7e3c0/`, 2,394,750,976 B, migrations to 0030, digest `5887da23…` |
| #2570 | merged 22:20:07Z as `4211728e`. The clone tooling pinned to 16e7e3c0, and the customers PVC grown to 40Gi; it resized online at 22:22:58Z, with no restart |
| #2571 | merged 22:26:20Z as `f7374059`: the app, `provision` and the init container on 16e7e3c0 |
| roll | the new pod started at 22:28:32Z and held 2/2 for 2 minutes at 22:31:04Z, with 0 restarts |
| check | 22:31:49Z: migrations 30, equal to the image's (this release has none); 29 runs; integrity ok; `github_token` readable with fingerprint 310274; the seat probe passed; LAN and public `/login` 200; no failure lines |

## 2. Before the window (app up), STAMP 20261220T223600Z

| Time (Z) | Step | Result |
|---|---|---|
| 22:35:44 | `check` | free 12,213 MiB on the source, 26,842 MiB on the target; the source gate QUIET, its 1,349 queued jobs the pinned ones; expect OK (runs 1 to 32) |
| 22:41:43 | `snapshot` | 3,275,644,928 B, digest `aded7da7…` |
| 22:46:11 | `scan` | OK, with the prior backup `specpulse-20261220T162809Z.db`, which holds the key replaced on 12-20 |
| 22:49:30 | `transfer` | 172 s, digest equal; the source's temporary copy removed |
| 22:58:03 | `precheck` | **REFUSED**: `ci_runs: old source row missing 5` (below) |
| 23:59:56 | #2577 merged as `36a8d2bf` | the operator's fix, below |
| 00:01:29 | standalone, again | read-only, compared with the snapshot. Unchanged: the same pod (started 20:55:27Z, 0 restarts) and image, and the same row count and largest rowid in each of 110 tables. The settings rows are equal. Runs 32, jobs 15,034, agent calls and token spend 17,202. The database was last written at 21:00:48Z. Gate QUIET and expect OK with #2577's `clone.py` |
| 00:06:55 | `precheck` | OK. B's counts and `ci_runs` ids are the first clone's; the five rows are the only exemption |
| 00:07:56 | `pre-down` | the old app pod `specpulse-hosted-7559589b7f-gn2r9` recorded; nobody mid-provisioning |

At the snapshot, the standalone was idle, as its gate found: run 32 had finished at 12:51:41Z, and the only open jobs
were the 1,349 queued jobs of runs 31 and 32, which the owner chose to copy as they are.

**The 22:58Z refusal.** The five rows are `kartrainc/kartra-ai` GitHub CI runs:
- created on 12-18 from 13:48Z to 14:46Z, and finished before the first clone's snapshot (15:20Z);
- collected by the standalone only in runs 30 to 32.

They were not in the 12-18 install: its runs check record lists 1,311 `ci_runs` ids, none of them these five. B, the
hosted restore point of 12-18 18:59Z, does not have them either. The check could not tell "never copied" from "the
workspace deleted them" between the install (16:16Z) and B.

The fix, #2577, decided by the operator after two independent reviews:
- (a) It exempts exactly those five `(repository, ci_run_id)` keys, only in `ci_runs` and only for snapshot `aded7da7…`.
- (b) B must still hold the first clone's `ci_runs`: its count, 1,311, and its ids, by fingerprint. Both values come
  from the 12-18 record, never from B.

Codex reviewed it in two rounds (APPROVE WITH FIXES, then APPROVE), and both review bots approved at head. The plan's "Update 23:05Z" has the details.

**What precheck found** (three-way, against B migrated to 0030):
- Hosted writes, all in tables the workspace owns: `schema_migrations` (2), and `scheduler_state` (1) and `settings`
  (5) in the 12-18 window.
- `ci_runs`: the five pinned, 1,307 the same, 4 moved on by the source.
- `connection_audit`: 8 old source rows the clone does not keep (`SOURCE_ONLY`).
- `users`: 7 dropped by the source, 4 moved by it. Precheck's summary line: "elsewhere: rows the source changed since
  19855, dropped by the source 7".
- The judgement row is the workspace's; it differs from the source's in `refusal_fallback`.
- Of the operational fields, `schedule_cron` differs; it is carried.

## 3. The window (the app at 0 through Git)

Both window PRs were held with `no-automerge`. Each was merged by `scripts/gitea-owner-merge.sh`, run from current
`main`: a dry run first, then `--execute`. Each time, both review bots had APPROVED at head and CI was green. Each
merge used a one-shot owner token, deleted after use and proved dead (HTTP 401).

| Time (Z) | Step | Result |
|---|---|---|
| 00:08:23 | #2575 merged as `f6dc34c4` (`replicas: 0`) | both bots APPROVED at head `c910c463`; CI green |
| 00:09:57 | `wait-down` | the Deployment at 0; no pod mounts the claims |
| 00:11:54 | `helper-up` | the one-off helper pod |
| 00:25:40 | `sanitize` | OK, clone `2d80e9dc…`, 3,112,517,632 B (VACUUM 282.6 s): 32 runs, 22,245 requirements, 1,190,207 CI cases; 11 users; carried secret `github_token`; the 8 deleted values absent from the clone's bytes. Its offline three-way check found what precheck had |
| 00:26:56 | `smoke` | OK, 21 routes; the scheduler tick `off` |
| 00:29:49 | `install` | the original copied to the stage's `before/`; the clone placed |
| 00:31:44 | `helper-down` | the helper deleted |
| 00:58:19 | #2581 merged as `075aa2d8` (`replicas: 1`) | both bots APPROVED at head `509efbb3` by 00:09:37Z. The owner merge waited for its CI from 00:32:11Z |
| 01:00:08 | `wait-up` | one new pod (started 00:59:49Z), 2/2 ready, `web` 0 restarts, on 16e7e3c0 |
| 01:03:13 | readiness | 2/2 for 2 minutes, 0 restarts in both containers |

**The app was down for about 50 minutes, 00:09:57Z to 01:00:08Z.** About 27 minutes of that, 00:31:44Z to 00:58:19Z,
was spent waiting for #2581's CI. The edge maintenance marker was not set; the operator accepted that at this hour.

## 4. After (app up)

| Step | Result |
|---|---|
| `postcheck` | 01:08:27Z OK: 32 runs, 22,245 requirements, 11 users; secrets `['github_token']`, readable with fingerprint 310274; the scheduler ticked since start, with schedule `''` recorded; the seat probe passed; LAN `/login` 200; no failure lines. Its last check is the owner's signed-in look at specpulse.ai |
| runs check | 01:11:00Z: one difference, accepted as by design (below) |
| `cleanup` | **deferred**, below |

**The runs check.** As on 12-18, `runs-collect.py` read three copies: the standalone (live), the snapshot
(`staged.db`) and the installed workspace. It read 95 relations, with no composite foreign key.
`runs-compare.py 32` found:
- Runs 1 to 32 have the same five columns on all three.
- Every per-run count is equal, except one: `hosted seat_parks.run_id run 31: 0 != snapshot 1`.

That row is the standalone's seat park from run 31, parked at 2026-12-20T04:05:55Z, during the scheduled 04:00Z run,
when the router key had been revoked.

The operator accepted it as by design (line numbers are `scripts/specpulse-clone/clone.py` at `36a8d2bf`):
- `seat_parks` is in `SOURCE_ONLY` (line 109), part of `CLEARED` (line 120).
- `cmd_sanitize` empties the `SOURCE_ONLY` tables (lines 1103 to 1104); of them, it refills only `secrets`, from the
  workspace. It refuses a row-count change in any table outside `CLEARED` (line 1126).
- `invariants` requires every `SOURCE_ONLY` table but `secrets` to be empty (line 1300). `cmd_postcheck` refuses a
  seat park or run lease (line 1402).

On 12-18, `seat_parks` was empty on all three sides, so `runs-compare.py` had never met a cleared table with rows.

| Run | Trigger | Status | Started (Z) | Finished (Z) | requirements | run_validation_cases | run_test_evidence | jobs created | agent_calls |
|---|---|---|---|---|---|---|---|---|---|
| 30 | manual | succeeded_with_warnings | 12-19 20:04:36 | 12-19 20:24:09 | 1,349 | 248,976 | 25,545 | 0 | 0 |
| 31 | schedule | partial | 12-20 04:00:05 | 12-20 04:16:23 | 1,349 | 274,640 | 25,545 | 1,349 | 2 |
| 32 | manual | succeeded_with_warnings | 12-20 12:34:06 | 12-20 12:51:41 | 1,349 | 263,687 | 25,560 | 112 | 0 |

**The workspace's queue after the window:**
- 0 running runs, lease rows, open requests of any kind, agent calls in flight and held token reservations.
- 1,349 open jobs: the queued jobs of runs 31 (1,237) and 32 (112), as copied.
- The schedule is still paused (`''`, as the owner set it on 12-18).
- Quality and Validation are `off` in page access.

## Cleanup deferred

`cleanup` was not run. The operator deferred it until the owner's signed-in check of specpulse.ai, which is
`postcheck`'s last item. The stage, as of 01:17Z:

`/data/.clone-20261220T223600Z/`: 8 files, 8,065,084,811 B (7.51 GiB), allocated 8,065,114,112 B.

| File | Bytes | What |
|---|---|---|
| `staged.db` | 3,275,644,928 | the snapshot |
| `base.db` | 2,394,718,208 | B, migrated to 0030 by precheck |
| `before/app.db` | 2,394,718,208 | the workspace as it was before `install` (runs 1 to 29) |
| `manifest.json`, `state.json`, `smoke-ok`, `base.sha256`, `before/digest` | 3,467 | the run's records |

`/data` has 19,363,667,968 B free of 42,091,216,896 B.

What `cleanup` does (`cmd_cleanup`):
- It removes `staged.db`, `base.db` and `base.sha256`: 5,670,363,200 B. It also removes `work.db` and the smoke tree,
  which this run no longer holds.
- It keeps `before/`, `manifest.json`, `state.json` and `smoke-ok`, as on 12-18.
- Deleting `before/` was a separate owner decision on 12-18.

The tool's `rollback` restores `before/app.db` only while the workspace is still exactly the installed clone. It runs
with the app at 0, and it first refuses if SQLite sidecar files are present. The workspace has been written since:
the scheduler recorded its state at 01:00:10Z. So, past those checks, a rollback now would refuse as "changed after
install", and restoring would be the owner's decision.

`/data` also holds four restore points of 2.39 GB each, kept from the releases:
- `.pre-roll-20261218-ca70b60e/`, this refresh's B;
- `.pre-roll-20261219-cfe62ea9/`;
- `.pre-roll-20261220-73d75774/`;
- `.pre-roll-20261220-16e7e3c0/`, tonight's.

## Changed after the run (not executed)

- `runs-compare.py`, for the hosted side's relations through `clone.py`'s `CLEARED` tables:
  - The per-run counts are not compared with the snapshot's.
  - Through a table that sanitize empties and does not refill (`SOURCE_ONLY` minus `CARRIED`, as `invariants` has
    it), the hosted total must be 0. So a seat park or run lease in the clone still fails.
  - Through a carried table, the relation is listed only.
  - A relation missing on any side still fails.
  - The standalone's relations are all compared, as before.
  - It reads the sets from the `clone.py` beside it, not from a copy. It stops with a message if that file is missing
    or its `CLEARED` is empty, and it writes no bytecode there.
  - New `test_runs_compare.py`: 24 cases on synthetic files, and a check of the real `clone.py`'s sets.
  - On this run's collected files, the new version passes: 93 of 95 relations compared for the hosted side, and
    `run_lease` (0 and 0) and `seat_parks` (0 and 1) at 0 on the hosted side.

## State left, and what is the owner's

- The workspace holds the standalone's data as of 22:41Z on 12-20 (runs 1 to 32), with its own users (11), its stored
  `github_token`, its judgement row and its page access.
- **No run is scheduled.** The schedule stays paused from 12-18. Turning it back on is the owner's decision.
- **The owner's signed-in look at specpulse.ai** is the last check. `cleanup` waits for it.
- **A later refresh needs a new base:** a copy of the workspace as installed tonight, and, from the plan's follow-up,
  the installed copy's primary keys per table. Neither exists yet.
- `app.db` is 3,112,517,632 B: the standalone's data for 32 runs (1,190,207 CI cases), vacuumed in `sanitize`.
- The standalone is untouched and still serving.
