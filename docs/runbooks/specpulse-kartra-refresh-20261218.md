# Record: the kartra.com workspace refreshed from the standalone, and the release (2026-12-18)

The owner asked, in the operator session on 2026-12-18 at about 14:44Z: "migrate latests runs data from
specpulse.chifor.me to specpulse.ai and release the latest specpulse version (the one that runs in
specpulse.chifor.me) to specpulse.ai."

The first clone (`specpulse-standalone-clone-20261214.md`) gave the workspace runs 1 to 23. The standalone has run 24 to
29 since. This refresh replaced the workspace's data with the standalone's again. It kept what belongs to the
workspace: its users, its stored secret, its judgement settings, its page access, its model plugins and two operational
fields.

- **Source:** the standalone `apps/specpulse`, `/data/specpulse.db`. It was only read. It keeps running, unchanged.
- **Target:** customer `sp-1c3d4381c297bf3674e8a2b798ff3e5c` (kartra.com), `/data/workspaces/<customer>/app.db`.
- **Plan and review trail:** `plans/2026-12-18-specpulse-kartra-refresh-plan.md`. Codex reviewed the plan and the
  implementation: round 1 BLOCK (9 findings), round 2 APPROVE WITH FIXES (4 findings, all fixed). A synthetic
  rehearsal in the real image passed 37 of 37, including the negative variants. Its harness lived in the operator's
  scratch space and is not committed, so that result cannot be rerun from the repo. The changes made during the
  window and after it have no committed test either. Their evidence is the production run and, for
  `runs-compare.py`, the mutant test described below.
- **Tooling, as executed:** `scripts/specpulse-clone/` at commit `6e032d1a`, which includes the two changes made
  during the window ("Changed during the window"). Two review fixes came after it ("Changed after the run").

## 1. The release (ailab#2465)

| Step | Result |
|---|---|
| restore point | `/data/.pre-roll-20261218-85cf3cb1/` at 14:47Z: 1,296,089,088 B, migrations to 0025, integrity ok |
| merge | #2465 merged at 15:13:40Z as `cc1e0423`: the app and its `prepare` init container on `85cf3cb1` (standalone build 51db230b) |
| roll | the new pod started at 15:15:23Z; migrations 0026 to 0028 applied by 15:15:34Z; integrity ok; 23 runs |
| check | `github_token` readable with fingerprint 310274; the seat probe passed; LAN and public `/login` 200; no failure lines |

## 2. Before the window (app up), STAMP 20261218T152000Z

| Step | Result |
|---|---|
| `check` | migrations equal on both sides (0028); source 2397 MiB; free 8095 MiB (source), 15235 MiB (target); the first clone's base (`.pre-roll-20261215-8f9983e2`) present, with the first clone's counts |
| `snapshot` | 15:20 to 15:27Z, the online backup API from a read-only connection: 2,514,157,568 B in 13.3 s, 5 steps, 0 restarts, source WAL 0 → 0. Digest `6dc5ed75…` |
| `scan` | 57 s, zero matches for the source's credential set (physical and logical) |
| `transfer` | 15:31:10Z, digest equal, source temporary copy removed |
| `precheck` | passed at 15:33:23Z. After codex round 2 added the old-row check, it refused at 15:42Z (below). Fixed, it passed at 15:46:22Z |
| standalone, again | 15:50Z, read-only: no change since the snapshot. Every high-water mark was equal (runs 29, jobs 13,573, agent calls and token spend 17,200, run and validation requests 6 and 11, settings 14:37:54Z); the WAL was last written at 14:37:54Z |
| `pre-down` | 15:53:34Z: the old app pod recorded; nobody mid-provisioning |

At the snapshot the standalone was idle. Run 29 had finished at 13:58:07Z; no run, lease, open request, call in flight
or held token existed.

**The 15:42Z refusal.** The new check "old source row missing" flagged rows in `requirement_versions` (330),
`run_commits` (229), `run_requirement_status` (2,329) and `spec_changes` (29). The hosted had not deleted them. They
belong to runs 24 to 29, which the base does not have, and they carry commit timestamps older than the base. Fix: a
row that refers to a run newer than the base's last run is not an "old" row, and `requirement_versions` rows used by
such a run are excluded the same way (`USED_BY_RUN`).

**What precheck found (three-way, against the first clone's base migrated to 0028).** Hosted writes were only in
tables the workspace owns: `scheduler_state`, `schema_migrations` (6), `secret_generation`, `secrets`, `settings` (5),
`token_budget` and `users` (10). The budget rows and `model_plugins` had moved on the source side. The source had
changed 81,278 rows elsewhere and dropped none. The judgement row is the workspace's. It differs from the source's in
`refusal_fallback` and `seat`. Of the operational fields, only `schedule_cron` differs; it is carried.

## 3. The window (the app at 0 through Git)

The owner's instruction at about 15:52Z ("do it"): merge both window PRs at their approved head without waiting for CI.
Both were merged with a one-shot owner token, deleted by name after use and proved dead (HTTP 401).

| Time (Z) | Step | Result |
|---|---|---|
| 15:53:42 | #2466 merged as `cd075afe` (`replicas: 0`) | both reviewer bots APPROVED at head `0e8ab3cf`; CI was still running |
| 15:55:57 | `wait-down` | Deployment at 0; no pod mounts the claims |
| 15:56:22 | `helper-up` | the one-off helper pod |
| 16:07:52 | `sanitize` | OK, clone `e44ec05a…`, 2,394,669,056 B (VACUUM 178.7 s). 29 runs, 18,198 requirements, 806,797 CI cases; 11 users; carried secret `github_token`; the 8 deleted values absent from the clone's bytes |
| 16:08:55 | `smoke` | **FAILED**: `/validation` 404 (see below). Stopped and reported |
| 16:15:09 | `smoke` again | OK, 20 routes; `/validation` 404 as expected for a page set to `off`; the scheduler tick said `idle` |
| 16:15:33 | `install` | the original copied to the stage's `before/`; the clone placed |
| 16:16:11 | `helper-down` | the helper deleted; the claims checked free again |
| 16:16:18 | #2468 merged as `5c411a2a` (`replicas: 1`) | **owner override**, below |
| 16:18:21 | `wait-up` | one new pod, 2/2 ready, `web` 0 restarts, on `85cf3cb1` |

The app was down for about 22 minutes, 15:55:57Z to 16:18:21Z.

**The smoke stop: Validation was turned off on specpulse.ai.** Sanitize's offline three-way check listed one hosted
write that precheck at 15:33Z had not: `page_access validation = off`. The standalone has `admins`; the base has no
row. Someone set it on specpulse.ai between 15:33Z and the scale-down. `page_access` is the workspace's and is carried,
so the clone kept `off`. The app hides a page set to `off` from everyone, admins included (specpulse
`web/page_access.py`), so the founder's smoke GET of `/validation` answered 404. Smoke requires 200 for that page.
The owner answered at about 16:13Z: "Keep it off, continue". The smoke rule was changed (below) and smoke passed.

**#2468's owner override.** reviewer-codex APPROVED at head `7f6ab613`. reviewer-claude left a COMMENT, not an
approval. Its only point was operational: merge only after the helper is deleted, so the claims are not mounted twice.
`helper-down` at 16:16:11Z met that. The owner's instruction was to merge PR B with the owner merge if the bots had
not both approved within 10 minutes of the push (15:54Z). It was merged without the second approval and without CI;
it reverts only #2466's `replicas: 0`.

## 4. After (app up)

| Step | Result |
|---|---|
| `postcheck` | 16:21:49Z OK: 29 runs, 18,198 requirements, 11 users; secrets `['github_token']`, readable with fingerprint 310274; the scheduler ticked since start with `0 6 * * 0` recorded; LAN `/login` 200; no failure lines. **The seat probe was skipped** (`NO_SEAT_PROBE=1`): at about 15:55Z the owner asked that no other analysis run, so nothing reached a model seat |
| runs check | 16:22:40Z OK (below) |
| `cleanup` | 16:23:07Z: the staged, work, sanitized, base and smoke copies removed; `before/`, `manifest.json`, `state.json` and `smoke-ok` kept |

**The runs check.** The owner asked (about 15:53Z) for runs 24 to 29 to be verified explicitly. `runs-collect.py`
read three copies: the standalone (live), the snapshot (`staged.db`) and the installed workspace. From each it read
five `runs` columns (id, trigger, status, started_at, finished_at), and the row count per run for every table that
refers to `runs`, directly or through one table that does: 89 relations. It found no composite foreign key. It does
not follow a second-level relation whose parent has no single-column key. `runs-compare.py` compared them: on all
three, runs 1 to 29 have the same five columns and the same per-run counts. It compares counts, not the dependents'
row contents. The transformation writes only the cleared and carried tables and the settings rows, but no check
compares the run tables' contents after it.

| Run | Trigger | Status | Started (Z) | Finished (Z) | requirements | run_validation_cases | run_test_evidence | jobs created | agent_calls |
|---|---|---|---|---|---|---|---|---|---|
| 24 | manual | succeeded_with_warnings | 12-16 08:03:16 | 12-16 08:22:04 | 1,349 | 68,855 | 22,498 | 1,194 | 0 |
| 25 | manual | failed:abandoned | 12-16 10:45:47 | 12-16 11:34:18 | 0 | 0 | 0 | 0 | 0 |
| 26 | manual | succeeded_with_warnings | 12-16 11:34:18 | 12-16 11:51:28 | 1,349 | 104,365 | 22,784 | 1,004 | 0 |
| 27 | manual | partial | 12-17 10:01:44 | 12-17 10:29:13 | 1,349 | 116,429 | 23,221 | 1,213 | 201 |
| 28 | manual | partial | 12-17 16:48:24 | 12-17 17:24:27 | 1,349 | 180,842 | 23,761 | 817 | 119 |
| 29 | manual | succeeded_with_warnings | 12-18 12:55:40 | 12-18 13:58:07 | 1,349 | 162,237 | 24,966 | 1,174 | 554 |

Run 25 has only its logs (35) and stages (6).

**The workspace's queue after the window.** 0 running runs, 0 lease rows, 0 open requests of any kind, 0 open jobs,
0 agent calls in flight, 0 held token reservations. The schedule was `0 6 * * 0` in the workspace's timezone, UTC, so
the next fire would have been Sunday 2026-12-20 at 06:00Z. The first version of this record said 04:00Z, in UTC+2,
which was wrong. It had inferred UTC+2 from the last `schedule_fires` row (12-13, 04:00Z, run 13). The evidence, read
at 17:15Z in the app's `web` container:
- `load_settings` gave `operational.timezone = "UTC"`;
- the app's `scheduler.next_fire("0 6 * * 0", "UTC", now)` returned `2026-12-20 06:00:00+00:00`.

That 12-13 row is the standalone's own fire, copied with its data. 04:00Z fits the app's default cron, `0 4 * * 0`
(`config.py`, default timezone UTC), but the standalone's cron on that day is not recorded here. The owner paused the
schedule at 17:16Z ("After the record", below).

## Changed during the window (executed)

- `clone.py` `cmd_smoke`: a required page set exactly `off` in the clone's `page_access` must answer 404. Any other mode
  keeps the strict 200 and its body check, and any other non-200 still fails.
- `run.sh` `postcheck`: `NO_SEAT_PROBE=1` skips the router seat probe and says so in its verdict line.
- New: `runs-collect.py` and `runs-compare.py`, the runs check above. Both are read-only, and both print ids, states, times
  and counts only. Usage: run `runs-collect.py` in a SpecPulse container, with
  `kubectl exec -i <pod> -c <container> -- python - live|immutable <db> [queue] < runs-collect.py > <side>.json`, once
  per side. Then, anywhere with Python 3, run `python3 -I runs-compare.py live.json staged.json hosted.json`.

## Changed after the run (review of the record PR; not executed)

The executed copy is commit `6e032d1a`. Since then:
- `clone.py` `cmd_snapshot`: on a failure, the cleanup removes the destination only if this call created it. Before,
  losing the `O_EXCL` create to another invocation would have removed that invocation's file. `run.sh`'s step lock
  and its "this STAMP already has a snapshot" check already kept two snapshots from running at once.
- `runs-compare.py`: each side's run ids must be exactly 1 to 29. Before, 29 agreeing runs with a gap (1 to 28 and 30)
  would have passed. Tested on the window's real files (pass) and on that mutant (fail, exit 1). The test is not
  committed, because those files hold production ids and counts.
- `clone.py` `hosted_writes`: the `USED_BY_RUN` filter refuses unless the table's primary key is exactly the shared
  columns, in order. Any other key shape would have emptied the "old source row missing" list without a word. In the
  executed run the key matched: `requirement_versions`' primary key is `(req_key, version_hash)` on both sides (read
  afterwards from the workspace and the standalone). So its 330 rows were cleared by a real match, not by the empty
  filter.
- The plan and `clone.py`'s comment now state the ledger rule as the code applies it. A ledger row the workspace
  inserted, edited or deleted since B is refused. A row it never touched follows the source.

## Findings

- **`VACUUM INTO` from a read-only connection fails on migration 0028.** On SQLite 3.40.1: "table vacuum_db.token_spend
  has 14 columns but 15 values were supplied" (0028's STORED generated column). It works from a read-write
  connection. `snapshot` now uses the online backup API, and `smoke` uses a byte copy.
- **Job states.** The source had 2 `cancelled` jobs (12-17). The source gate counts every state outside the app's own
  open set as terminal (`TERMINAL_JOBS`).
- **A hosted-side setting can change between precheck and the scale-down.** The offline check in `sanitize` caught it
  (the reason that check exists). A change to a carried table is kept and only reported. A change to anything else
  refuses.

## State left, and what is the owner's

- The workspace holds the standalone's data as of 15:20Z (runs 1 to 29), with its own users (11; the founder is admin),
  its stored `github_token`, its judgement row (seat `router`) and its `page_access` (Validation `off`). Concurrency is
  3, the source's, as the plan said; the owner accepted it.
- **No run is scheduled.** The owner paused the schedule (below). Turning it back on is the owner's decision.
- **The pre-refresh workspace can no longer be restored from `/data`.** Its only copy there, `before/app.db` (runs 1
  to 23, as the workspace was before 15:55Z), was deleted with the stage (below). A new clone from the standalone
  would repeat this refresh, not undo it. A volume backup outside `/data` may still hold it; none was checked here.
- **A later refresh needs a new base:** a copy of the workspace as installed today. No such copy exists now. The next
  roll's restore point serves only if the workspace has not changed by then: the schedule is paused, but manual runs
  and edits are still possible. Taking a copy before the workspace changes is the safe option.
- `app.db` is 2,394,669,056 B, against about 1.3 GB before the refresh. That is the standalone's data for 29 runs
  (806,797 CI cases against 313,580 for 23 runs), vacuumed in `sanitize`; it is not a fault.
- The standalone is untouched and still serving.

## After the record: the owner's decisions (2026-12-18, about 17:12Z)

**"Delete all three now."** Deleted at 17:14Z, in the app's `web` container, by a Python script run with
`kubectl exec -i ... -- python -` (scratch, not committed): `os.lstat`, then `shutil.rmtree`, for each path. Before
each delete, the script checked
that the path resolved to itself directly under `/data`, was a real directory and not a symlink or a mount, and did not
hold the live `app.db`:
- `/data/.clone-20261218T152000Z/`: 5 files, 1,298,889,874 B (`before/app.db` and its digest, the manifest, the state,
  `smoke-ok`);
- `/data/.pre-roll-20261218-85cf3cb1/`: 1 file, 1,296,089,088 B (#2465's restore point);
- `/data/.pre-roll-20261215-8f9983e2/`: 1 file, 1,296,060,416 B (the first clone's database, this refresh's base).

Afterwards, `/data` holds `home/`, `lost+found/` and `workspaces/`, with 16,662 MiB free of 19,986 MiB. The live
`app.db` kept its inode (262152) and size (2,394,669,056 B), integrity ok, 29 runs. Both containers were ready with
0 restarts, LAN `/login` answered 200, and the logs had no failure lines.

**"Pause it" (the weekly schedule).** Cleared at 17:16:09Z. The CLI path, `specpulse profile import`, refused its dry
run and wrote nothing. It redacts its output with the workspace's secret key, which only the hosted runtime derives.
The UI's settings save (`settings_page._save`) runs this sequence: `BEGIN IMMEDIATE`, `load_settings`, change the
field, `validate_settings` and `validate_sources`, `save_settings`, commit. It was run in the pod with the app's own
functions and no SQL. The scripts were the operator's scratch copies and are not committed. Run as
`kubectl exec -i <app pod> -c web -- python - /data/workspaces/<customer>/app.db`, the sequence was:

```python
conn = specpulse.db.connect(Path(db))
conn.execute("BEGIN IMMEDIATE")
old = load_settings(conn)
new = replace(old, operational=replace(old.operational, schedule_cron=""))
problems = validate_settings(new) + validate_sources(new)   # empty, so:
save_settings(conn, new); conn.commit()                       # any exception: rollback
```

After `save_settings`, the UI save also stores the posted page access, budgets and theme (none were part of this
change). It then builds the flash notices and commits. It writes no audit or actor row, so this path skipped nothing
the UI would have stored. **To reverse:** set the schedule back to the custom cron `0 6 * * 0`, timezone UTC, in the
workspace's Settings and save. The normal UI save is enough.

Result (validation reported no problems):
- `operational.schedule_cron` is `''`, and there is no next fire. The scheduler recorded `''` at 17:16:10Z.
- Of the settings classes, only operational changed, and only in `schedule_cron`. The judgement row's json digest
  `08de8492865f`, the judgement epoch and the approved epoch `8701d65fd496` (one approvals row) are unchanged.
- Nothing was queued: 0 running runs, lease rows, open requests, open jobs or started schedule fires.
