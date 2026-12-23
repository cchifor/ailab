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
  - Metrics MCP is unavailable on specpulse.ai: the hosted app mounts no keyring and sets no `SPECPULSE_MCP_KEYS_FILE`,
    and each `mcp_config` starts disabled (#2636). The **standalone does mount one** (`/run/metrics-mcp/keyring.json`,
    `kubernetes/apps/apps/specpulse/kustomization.yaml`), so its roots are scan needles (below).
- **Stored credentials since the 12-20 scan** (read-only, 16:50Z):
  - The 12-20 snapshot's two stored secrets, decrypted in the source pod with the source's own store, EQUAL the live
    values. Only the comparison was printed.
  - `github_token`'s ciphertext differs, so it was re-encrypted, not replaced. The model account's ciphertext is
    byte-identical.
  - All five current standalone backups hold the live values.
  - So nothing was replaced since the 12-20 scan. That scan searched the 12-20 snapshot for the key replaced that day,
    with the backup that held it (now rotated out).
  - `pre-model-accounts-0027-20261218.db` predates `model_accounts`, so `scan` cannot take it as a prior. It is only
    read, and never deleted.

## What changes in the tooling (this PR)

1. **The base and the window.**
   - `BASE`, `BASE_SHA256` and `run.sh`'s `BASE_DB` move to the restore point above.
   - `WINDOW_FROM = 2026-12-20T22:36:00` is the 12-20 STAMP. `BASE_TAKEN = 2026-12-23T15:58:33`.
   - `FIRST_COUNTS` and `FIRST_CI_RUN_IDS` take the 12-20 install's values.
   - `LATE_KEYS` stay pinned to the 12-20 snapshot's digest, so they match nothing now: the five rows are in B.
   - The tool does not check the 95-table evidence; the record carries the comparison's output.
2. **`NEW_SINCE_BASE`** is what migrating B from 0030 to 0035 adds: the three Quality tables and the five MCP tables.
   `make_base` refuses any other set.
3. **Metrics MCP: the source's state is never copied.**
   - **Cleared** (`SOURCE_ONLY`):
     - `mcp_keys`: verifiers bound to the source's keyring and instance;
     - `mcp_step_up`;
     - `mcp_audit`;
     - `metric_publications`: operator-published offline (`reporting/offline.py`), bound to the source's instance.

     The hosted app does not write them.
     - They are cleared AFTER sanitize replaces the users. While the source's users are deleted, 0034's
       `mcp_remove_viewer` revokes the personal keys, and `mcp_personal_revoked` writes an audit row; both go with the
       clearing.
     - `invariants` requires the four tables empty in the clone.
   - **Carried** (`CARRIED`, `HOSTED_OWNED_OK`): `mcp_config`, the workspace's own policy row.
     - 0033 gives each database a random `instance`, so the workspace's row never equals the source's or B's
       migrated copy.
     - It is deleted and inserted as a row, so no trigger fires on it. sanitize changes no `sources` settings row, so
       0033's `settings` triggers do not fire either.
     - **New:** `target_state` requires it to be exactly one row with `enabled` 0. A refresh never turns MCP on.
   - **Needles:** the source's MCP verifiers and its instance id join `source_values`.
     - precheck refuses them in any table the clone keeps outside the cleared and carried ones (`skip=CLEARED`, which
       now covers `mcp_config`).
     - sanitize requires them absent from the clone's bytes.
   - **`TARGET_EMPTY`** adds the four cleared MCP tables. A workspace with an MCP key, attempt, audit row or
     publication of its own stops at `target_state`, before anything of its own could be dropped.
     - A Disable, Revoke-all or viewer-switch change on specpulse.ai writes `mcp_audit`, so the hosted MCP admin page
       stays untouched until the install.
   - **New, the scan** (source pod):
     - The keyring's roots become needles, as written (base64url), as raw bytes and as hex. When
       `SPECPULSE_MCP_KEYS_FILE` names the keyring, it must parse.
     - Any whole MCP bearer token (`spmcp1_…`, the pattern `keys.py` accepts) in the snapshot's bytes, or in any value
       as stored or zlib-inflated, is a hit. The app stores only verifiers, so a token in the history would be a leak.
4. **The queue.** The source has no open job, so `QUEUED_OK = {}` and `RUN_LAST = 35`.
   - `expect` (live and snapshot) requires runs 1 to 35 exactly and no open job.
   - `postcheck` requires the manifest's counts and no open job. `runs-compare.py` checks the run ids.
   - The workspace's 1,349 copied queued jobs are replaced by the source's settled ones.
   - The schedule stays paused (the owner's 12-18 setting, carried).
5. **`transform()`:** sanitize's one transaction becomes a function, with the same statements in the same order, so
   the new real-image test runs exactly them.
6. **The image:** `podcheck.py` `WANT` and `helper.yaml` move to `80bb608e`. `runs-compare.py`: `MIN_LAST` 35,
   `FIRST_NEW` 33.
7. **Tests:**
   - `test_quiet.py` and `test_late_rows.py` check the production pins as literals, then run the mechanism on the 12-20
     pins, set in the test. `test_quiet.py` also pins `NEW_SINCE_BASE`, `SOURCE_ONLY` (the ordered tuple;
     `test_mcp_transform.py`'s mutant shows what leaving out `mcp_audit` does), `CARRIED`, `TARGET_EMPTY`, `HOSTED_OWNED_OK`, `BASE` and `BASE_SHA256` as literals.
   - New cases:
     - the empty queue (quiet and expect; 1-34, 1-35, 1-36);
     - `target_state` refuses a workspace MCP row in each cleared table, an enabled policy, a second row, or no row;
       and carries `mcp_config`;
     - `test_scan.py`: a token in a value, a token zlib-compressed in a blob, and two near misses; a keyring root (one
       whose two base64 spellings differ) as URL-safe and standard text, each padded and not, as raw bytes and as hex;
       a 31-byte root; an unparsable keyring; another keyring path; no keyring named.
   - **New, `test_mcp_transform.py`, in the real image** (`80bb608e`, `--network none`):
     - It builds a workspace and a source with the image's own `migrate` and `connections.initialize`. The source gets
       an enabled policy open to viewers, a service key, a viewer's personal key, an attempt, audit and a publication.
     - It shows 0034's triggers fire on the users deletion.
     - It runs `transform`, then checks: the four MCP tables empty; `mcp_config` the workspace's in every column; the
       users the workspace's; no count change outside `CLEARED`; integrity; the source's verifiers and instance id gone
       from the `VACUUM INTO` bytes (present in the source's, as a control).
     - A mutant without `mcp_audit` in `SOURCE_ONLY` fails.
     - 15 of 15 pass.
   - `test_runs_compare.py` moves to 35 runs.
   - **New, `test_boot.py`** (round 7): the pins and `BOOT`, in `python:3.12-slim` and in the image. Round 8: every
     `exec` that streams stdin into a pod is `py()`, `rc()` or the transfer's receiver, and no other line runs inline
     code in a pod.
   - **New, `test_guards.py`** (round 8): `clone.py`'s `mkstage`, `empty` and `busy` (against real processes), the
     `status` fields, and `runs-collect.py`'s modes.
   - `test_transfer.sh`'s fake `kubectl` takes a script only through `BOOT` with one of `run.sh`'s pins. A bare
     `python -` or `python -c` exits 9. New cases cover `mkstage`, `empty` after a failed transfer, `busy` (with a
     stale lock, and with the helper), `probe` with both contexts, and `collect`'s digest handshake (missing,
     malformed, doubled and mismatched digests, a refusal in the pod, and a second collection).
   - All nine suites pass: eight in `python:3.12-slim`, `test_mcp_transform.py` in the image, and `test_boot.py` and
     `test_guards.py` in both. Runs on the workstation are not evidence (its RAM defect, below); dev-worker-4's are:
     at round 9's tree `baaa23f5`, all nine passed there (115 PASS lines in `test_transfer.sh`), and it repeats them
     at the merged tree. On dsh itself, at round 9's tree (about 18:16Z, under `env -i` with no `kubectl` and no
     cluster variables, so the fake `kubectl` is the only one), the eight that need no image pass on its Python 3.11.2
     and bash 5.2. The run host runs them again at `$m` (below).
8. **`BOOT` and `collect`** (round 7):
   - every script file `run.sh` streams into a pod is checked there against its pin before it runs;
   - `run.sh collect live|staged|hosted` runs `runs-collect.py` that way, and records the JSON with the sha256 the
     pod computed;
   - `runs-collect.py` writes that digest on stderr.
9. **Round 8:**
   - `runs-collect.py` accepts exactly `live` and `immutable`; anything else refuses, so a changed mode cannot fall back
     to `immutable`, which ignores a running database's WAL;
   - `clone.py mkstage` makes the stage (it was inline code from the run host);
   - after a failed transfer, a removal counts only when `clone.py empty` finds nothing of the stage left, in it or
     beside it (`cleanup-target` too);
   - `run.sh busy` and `clone.py busy` find a step still running (crash recovery). `busy` and `probe` take no lock;
   - `status` also shows `before/` and the rollback temp;
   - `collect` refuses a second collection of a side, and prints the pod's message when it fails;
   - `KCTX=in-cluster` and `NO_LAN_LOGIN=1` (accepted only in-cluster), for dsh.
10. **Round 9: dsh is the run host.** The step lock records its holder's pid, and `busy` refuses while that pid still
    runs `run.sh`. `collect` records the digest before it publishes the JSON. `busy` checks Running pods only.
11. **Round 10:**
    - `compare live-staged|final` checks each JSON against its pod digest right before reading it;
    - every `python3` in `run.sh` runs isolated;
    - `pre-down` and `helper-up` print their uids;
    - `busy` tells a vanished holder from an unreadable one, and reports a terminated helper instead of exec'ing it;
    - the `NO_LAN_LOGIN` guard sits at the top of `postcheck`;
    - `clone.py busy` skips a zombie (state Z, no other thread). A zombie's fd directory cannot be read, which counted
      as running. In dsh, whose pid 1 never reaps, four zombies from this round's own test runs made `test_guards`
      answer busy (18:31Z). The tests no longer leave orphans, and a real zombie is a new case. The kernel gives a
      zombie's fd directory to root, so the case is a regression test only when not root: as uid 1000 in
      `python:3.12-slim`, round 9's `clone.py` answers `busy pid N (unreadable)` and this one answers `idle`. The
      app pods run as uid 10001, so a zombie there would have made recovery's `busy` refuse.
      `test_guards.py` therefore also runs with `docker run --user 1000:1000`.
12. **Round 11:**
    - `decide` records the outcome (`clone` or `original`) from the current `status` before #2643 is submitted, and
      everything after #2643 follows that record, never a log. Only complete states count; an interrupted rollback's
      `published | clone | rollback temp yes` refuses. Without `install-started` (recorded and synced before `install`
      runs), the workspace was never written: `original`, with no helper needed;
    - `postcheck` and `compare final` refuse unless the outcome is `clone`; `rollback` refuses after `decide`;
    - `compare final` checks `clone.py` and `runs-compare.py` against their pins (`COMPARE_SHA256` is new);
    - `busy` refuses a pod phase that cannot say (Pending, Unknown), and any `run.sh` or `kubectl` still running on
      the run host (`podcheck.py local`);
    - `clone.py busy` reads the thread count from the same `stat` read: a zombie leader with live threads counts as
      running, as root too (a new case);
    - the plan: crash recovery dispatches online steps first (a table), the owner token at once, the source copy's
      00:45Z guard on dsh, the checkout checks anchored with `git -C`, and the suites on a copy.
13. **Round 12 (the two bots, at `2bfcd610`):**
    - `podcheck.py local` matches a process's program or its script (its first argument that is not an option), not
      any text. The guard's `bash -c` text mentioned `run.sh`, which would have kept `busy` from ever reading idle
      while the guard lived. A zombie leader with live threads counts there too, as in `clone.py busy`;
    - `scan` refuses unless every keyring root was a needle (`MCP_ROOTS`), instead of leaving that to the reader;
    - a keyring root written without its padding is re-padded before it is decoded;
    - the guard is a file;
    - `decide` refuses while anything still runs in the helper (an install or rollback whose exec broke can run on,
      and its status is then transient), and `sanitize`, `smoke` and `install` refuse once an outcome is recorded.

    The online steps of 2026-12-23 ran before this round, at round 11's head: "The run of 2026-12-23" below.

## The run of 2026-12-23 (STAMP `20261223T190000Z`)

The owner asked directly at about 18:47Z to run the refresh now ("it is important, top priority"). That is the
decision to run before this PR merged, and to continue on this STAMP at round 12's head. For this run only, it replaces
Order step 2 ("this PR" first) and the merge commit `$m` as the run host's checkout. This PR merges after the window,
with the record.

- **The online steps,** from `check` to `compare live-staged`, ran at round 11's head `2bfcd610` (tree `b201fcaf`), in
  dsh's own checkout. One driver ran them in order, each detached with its own log and `EXIT` line, and stopped at the
  first failure. Before each step it checked the gate against `2bfcd610`, not `$m`: `HEAD`, `git diff --quiet`, and the
  status filter allowing only `run-20261223T190000Z/`. Before them, on dsh at that head: the eight suites (test_transfer
  146 PASS), `PROBE OK`, and `busy` reading `local: none` and `BUSY CHECK: idle`.
- **The snapshot:** `d0` = `6288fea4fc3014c13f4fa112a007db49239d4014c5948d9897ec1f3f2e822531`, 4,138,303,488 B in
  20.2 s, `GATE file QUIET`, and `EXPECT file OK: runs 1 to 35, the pinned queue (0 jobs), no other open job`.
- **The scan:** `scan` at `2bfcd610` did not yet enforce `MCP_ROOTS`. The driver refused to go on unless the line had
  `'mcp-root'`, `'mcp-root-raw': 1` and `'mcp-root-hex': 1`. The line, verbatim:

  ```
  scan values {'secret-key-env': 1, 'session-secret': 1, 'session-secret-hex': 1, 'db-secret': 2, 'key-file': 1, 'mcp-root': 2, 'mcp-root-raw': 1, 'mcp-root-hex': 1} | physical match False | values containing one 0 | MCP tokens: physical False values 0 | 333 s
  ```

  The live keyring, read for its shape only at about 18:57Z, holds one 44-character padded base64url root. Round 12's
  re-padding changes nothing for it, so `scan-ok` is what round 12's `scan` would have recorded.
- **The transfer:** 45 s, digest equal, and the source copy removed (`TRANSFER OK`). The 00:45Z guard is a file, as in
  round 12, and has nothing left to remove.
- **The window and after** run at round 12's head `6be7cae8` (tree `ddd75e6d`). Its `clone.py` (`CLONE_SHA256`
  `53db2e1e…`) differs from `2bfcd610`'s (`595b7399…`) only in the keyring decode, which only `scan` uses. Every record
  binds to `d0`, not to the tooling, and `need` compares only against `d0`. dsh's checkout moves to `6be7cae8` after
  `compare live-staged`. The suites, `probe` and `busy` run there again before `pre-down`, and from then on the gate is
  against `6be7cae8`. This plan-only commit changes nothing under `scripts/specpulse-clone`.

- **The first precheck refused** (19:16:14Z): `quality_collections: 1; quality_jobs: 1; quality_results: 35`. These
  are the workspace's own Quality recalculation of run 32, made at 19:06:20Z (collection 41 with its 35 results, and run
  32's quality job), while the owner was testing the Quality page. Everything else in the three-way report was
  expected. **The owner decided at about 19:20Z to drop exactly those rows:** the source's Quality data (runs 32 to 35)
  replaces them, and the original database stays in `before/`. `clone.py` pins them (`RECALC_PINNED`) for this snapshot
  only, as `LATE_KEYS` did on 12-20: any other set in those three tables refuses. `test_recalc_rows.py` covers it.
  `precheck` then runs again on this STAMP.

## Carried, and what it means this time

- `page_access` is the workspace's: Quality and Validation stay `off` on specpulse.ai (the standalone has Quality on).
  Turning them on is the owner's setting, in the workspace's Settings. The data is copied either way.
- `users` (13), `secrets` (`github_token`), `model_plugins`, the judgement row, the two operational fields (the
  schedule stays paused) and `mcp_config` (disabled).

## Order

1. **The release** (#2636): restore point (done), pin, roll, and the runbook's checks.
   - **The Metrics MCP check:**
     - the hosted web container has no `SPECPULSE_MCP_KEYS_FILE` and no keyring mount;
     - `POST /mcp` from the LAN answers 404;
     - `mcp_config` has `enabled` 0 and `mcp_keys` is empty.

     #2636's runbook line expects a log line that this path does not print (a missing keyring returns before the SDK
     starts). The record PR corrects it.
   - Then read the workspace's Quality and MCP counts. The Quality workers are gated by the workspace's Quality
     setting, which is off, so none are expected. A hosted write there would stop precheck: stop and decide.
2. **This PR,** reviewed by Codex and Fable on the plan and the code, then by both bots.
3. **`SCAN_PRIOR=none`,** for the reason above (nothing replaced since the 12-20 scan), recorded with `scan`.
4. **Online, app up:**
   - `check`, then `snapshot` (03:00Z to 22:59Z only).
   - Then `scan`, `transfer` and `precheck`.
     - **`scan`'s acceptance:** its line must show `'mcp-root'`, and `'mcp-root-raw'` and `'mcp-root-hex'` each equal
       to the keyring's key count (1 today), the standalone's keyring read. `scan` itself refuses without them and
       records no `scan-ok` (round 12, `MCP_ROOTS=1` in `run.sh`).
   - **The live side, compared before `pre-down`:**
     - The standalone keeps Quality on, and its poller may add `quality_poll` or `quality_receipts` rows at any time,
       including during `snapshot`'s own checks after the backup.
     - So, after `transfer`, two steps: `run.sh collect live` (the standalone) and `run.sh collect staged` (the
       transferred `staged.db`).
       - Each runs `runs-collect.py` in the pod through the checked bootstrap below.
       - Each records `$R/<side>.json` and the sha256 the pod computed of the bytes it wrote (`$R/<side>.sha256`).
       - Each refuses if the received file is not those bytes.
     - Their `runs` and `children` must be equal: `run.sh compare live-staged`. It first checks each JSON against
       the pod's recorded digest, right before reading it (round 10), so a file changed on dsh's shared volume since
       its collection refuses. `collect` refuses a side that is already collected, so every comparison uses the first
       collection.
     - Both collections and the comparison run on dsh, the run host (below), and step 1 (`pre-down`) waits for the
       equality.
     - A difference is the source's own activity, decided online before any downtime, with a new snapshot if needed.
     - **A new snapshot abandons this STAMP:**
       - its `staged.db` and `base.db` (about 6.75 GiB) are removed with ordinary `cleanup` on the abandoned STAMP
         first (`cleanup-target` refuses after a transfer, `run.sh:390`);
       - then the online gates run again from `check`, on the new STAMP.
     - The final `runs-compare.py` uses that same `live.json`. The hosted side against the snapshot stays strict.
   - **A precheck refusal is stop-and-decide, online, with no downtime,** as on 12-20. Two refusals are possible:
     - (a) the Quality tables of 0029 and 0030 now meet the old-row rule for the first time, so a row the standalone
       backfilled after 12-20 for a run up to 32 can read as an old source row missing from B;
     - (b) a `ci_runs` row created before 12-20 22:36Z but collected only in runs 33 to 35, as the five of 12-20.

     Each needs a decision and a reviewed pin.
5. **No live rehearsal.** Both reviewers found the drafted one unworkable:
   - `real_file()` refuses hard links;
   - byte copies need about 20 GiB more, on the volume of the running public app;
   - `run.sh`'s offline steps need the app at 0.

   `test_mcp_transform.py` covers its purpose (the triggers and the carried row on the real schema) without touching
   the live volume.
6. **The window:**
   - **The four PRs**, each one line, opened ready for review with `no-automerge` at creation:
     - #2640, the app-only marker on (`data: {specpulse-ai: ""}`), base `main`;
     - #2642, the scale-down, base `main`;
     - #2643, the scale-up, opened in advance on top of the scale-down branch, with that branch as its base;
     - #2641, the marker off (`data: {}`, a forward commit, never a revert), on top of the marker-on branch, with that
       branch as its base.

     Their CI and reviews finish before the window, and the label keeps the bot from merging a stacked PR into its
     base branch.
   - **Before downtime:** all four PRs' reviews (both bots) are approved, and the three contexts `manifests`,
     `rules-lint` and `script-tests` read `success` (not `skipped`, not missing) on each of the four heads, the two
     stacked ones included.
     - **This is the operator's own gate, not the owner tool's.** `scripts/owner-ops/required-contexts-ailab.txt`
       lists no pattern, so the tool accepts a missing context and counts `skipped` as passed
       (`scripts/gitea-owner-merge.sh:394-413`; `script-tests.yaml:17-18` warns about it).
     - It is checked again immediately before each merge, and on any replacement head.
   - **The run host is dsh** (round 9): `run.sh` runs in the `dsh` pod (`dsh.chifor.me`, cluster-admin since ADR
     0025) with `KCTX=in-cluster`, from a clone of the GitHub mirror checked out at the merge commit `$m`.
     - **Why not the workstation.** Its RAM flips a bit (found 2026-12-17, also silently; no restores into production
       from that PC until a memory test has passed). On dsh, nothing that reads or writes the data passes through the
       PC. The snapshot, the transfer stream, the scan, the collections, the comparisons and every verdict run on dsh and
       in the pods. Rounds 6 to 8 bounded a workstation run instead, and each round found another residual of it.
     - **The workstation's part:** the forge (the owner tool's merges, from current `main`) and the checks that need
       the edge's admin tier. dsh cannot make those: its traffic leaves as a node's address, which
       `admin_sources.exclude` in `kubernetes/edge/hostnames.yaml` excludes (the statics `.0` to `.56`, except `.53`).
       The workstation (`192.168.0.86`) is in the tier. Its checks are read-only HTTP:
       - the LAN `/login` (`curl --resolve specpulse.ai:443:192.168.0.51`), in step 2 and after `postcheck`;
       - sign-in through the admin LAN bypass.

       `postcheck` runs on dsh with `NO_LAN_LOGIN=1`, which `run.sh` accepts only with `KCTX=in-cluster`.
     - **Checked read-only at about 17:44Z:** dsh has `bash`, `python3`, `git`, `curl`, `sha256sum` and `kubectl`
       v1.31.4 (`/dsh-home/.local/bin`). `auth can-i` answers yes for pods, `pods/exec` and deployments in
       `specpulse-hosted`, and for `pods/exec` in `specpulse`.
     - **Before the online steps, on dsh:**
       - a checkout of its own: the clone at `$m`, in `/dsh-home/.specpulse-refresh-1223/`. Every session in dsh runs
         as the same uid, so no file mode separates them: the checks below do;
       - the suites, on a copy, so the checkout gets no `__pycache__`: `W=$(mktemp -d); cp -r "$A/scripts/specpulse-clone"
         "$W/c"`, then in `$W/c` under `env -i HOME=/tmp PATH=/usr/bin:/bin` (no `kubectl` reachable, as at 18:16Z
         above): `python3 -I -B <suite>.py .` for the seven, and `bash test_transfer.sh .`. dsh's pid 1 (node) does not
         reap orphans, so zombies collect there. `busy` skips a zombie with one thread (round 10), and the tests leave
         no orphan;
       - `probe`, which must read `PROBE OK`, and `busy`, which must read `BUSY CHECK: idle`;
       - **no other dsh session** during the online steps and the window. The owner is told, and `ps` in the dsh
         container shows none before each step;
       - **no merge that touches `kubernetes/apps/apps/dsh/**`** during the online steps and the window. The Deployment
         is `Recreate`, so such a merge replaces the pod and kills a running step. None is open at the start, and the
         dev-workers are told.
     - **Before every step,** on dsh, with `A=/dsh-home/.specpulse-refresh-1223/ailab`:
       - `git -C "$A" update-index -q --really-refresh`, then `git -C "$A" diff --quiet "$m" -- scripts/specpulse-clone`
         (exit 0);
       - `git -C "$A" status --porcelain --untracked-files=all --ignored -- scripts/specpulse-clone`, less its lines
         under `scripts/specpulse-clone/run-<STAMP>/` (tonight's STAMPs, abandoned ones included, and 12-20's for its
         cleanup), is empty. Those directories hold records, logs and JSON; nothing imports from them (`-I` on Python
         3.11 also leaves the script's directory off `sys.path`).

       Every `python3` in `run.sh` runs isolated (`-I -B`): no import from the script's directory, no `PYTHON*`
       variable, no bytecode. The two scripts that run in pods are checked there by `BOOT`. Against a deliberate change
       by another session of the same uid, these checks are a tripwire, not a wall; the precondition above is the wall.
     - **Each step runs detached,** so a workstation or connection failure does not stop it:
       ```
       cd "$A/scripts/specpulse-clone" && export KCTX=in-cluster STAMP=<STAMP>
       mkdir -p -m 700 "run-$STAMP"
       setsid nohup bash -c 'bash run.sh "$@"; echo "EXIT $?"' _ <step> [arg] > "run-$STAMP/<step>-$(date -u +%H%M%S).log" 2>&1 < /dev/null &
       ```
       A missing `KCTX` fails closed: dsh has no `admin@ai` context.
     - **The source copy's deadline does not depend on the workstation.** Right after `snapshot`, the same way, a guard.
       It is a file, so its own command line names no `run.sh` (round 12: `busy` looks for a process running `run.sh`):
       ```
       cat > "run-$STAMP/guard.sh" <<'G'
       cd /dsh-home/.specpulse-refresh-1223/ailab/scripts/specpulse-clone || exit 1
       export KCTX=in-cluster STAMP=<STAMP>
       while :; do case "$(date -u +%H%M)" in 004[5-9]|005?|0[12]??) break ;; esac; sleep 30; done
       grep -qs "^TRANSFER OK" run-$STAMP/transfer-*.log && exit 0
       for i in $(seq 100); do bash run.sh cleanup-source && exit 0; sleep 30; done; exit 1
       G
       setsid nohup bash "run-$STAMP/guard.sh" > "run-$STAMP/guard.log" 2>&1 < /dev/null &
       ```
       At 00:45Z, unless `transfer` has already removed the copy, it runs `cleanup-source`, retrying while another step
       holds the lock. `cleanup-source` removes nothing but this STAMP's copy, and an absent copy is no error.
       - A step passed only when its log has its OK line and `EXIT 0`. A log with no `EXIT` line is an interrupted
         step: the crash steps below.
       - `pre-down` and `helper-up` print the uids they record (round 10), so the logs hold every record's value.
       - The step records, the logs and the collected JSON stay in `run-$STAMP` on dsh's home volume.
     - **The program in the pods is still the reviewed one.**
       - `BOOT` (round 7) checks every script file streamed into a pod against its pin.
       - `clone.py mkstage` makes the stage, and `empty` confirms a failed transfer's removal (round 8).

       These now guard against a file changed on dsh, not against the PC's memory.
     - **The tests:** the nine suites are repeated on dev-worker-4 at the merged tree before the online steps.
     - **A crash mid-window** (the dsh pod restarted, the workstation failed, or a step died). Nothing runs again
       until the state is established, in this order:
       1. Read-only:
          - the PRs' merge states and `main`'s head;
          - Flux's `lastAppliedRevision` and Ready for `edge-proxy` and `specpulse-hosted-app`;
          - the marker on every proxy pod;
          - the app and helper pods and their phases;
          - on dsh, `run-$STAMP`: the records, and each step log's OK line and `EXIT` line.
       2. **The owner token, at once and on its own** (`docs/runbooks/owner-credentials.md:201-215`): no owner-tool
          process survives on the workstation, and the one-shot token is proven gone. The proof is the database no
          longer listing it, plus its next use answering 401 when the value is still known; when the value was lost
          with the process, the database's answer alone, as the tool's own `revoke` accepts
          (`scripts/gitea-owner-merge.sh:530-545`). A token left behind is deleted. This does not wait for `busy`. A
          merge whose outcome is not settled is settled from the forge (merged, or the PR open with no merge in flight)
          before any step below depends on it.
       3. **The #2643 cutoff.** If #2643 is merged, or a merge of it may be in flight, nothing offline runs again: no
          `helper-up`, `sanitize`, `smoke`, `install`, `rollback`, `status` or `decide`. `helper-down` is still allowed:
          it deletes the helper and writes nothing. Only step 9 runs.
       4. On dsh: the checks "before every step".
       5. `run.sh busy`, repeated until it reads `BUSY CHECK: idle`. It takes no lock.
          - The step lock first. A step records its pid in it. `busy` refuses while that pid still runs `run.sh` on
            dsh, when the pid exists but cannot be read, and when the lock holds no pid (a check by hand). A pid that
            is gone, or that no longer runs `run.sh`, is a stale lock.
          - Then dsh itself (round 11): any other process there that is a `kubectl` or runs `run.sh` refuses, and so
            does a zombie leader with live threads. A process is matched by its program or its script (its first
            argument that is not an option), never by text (round 12), so the guard's loop is not a step. A killed step
            can leave a local `kubectl` whose remote exec has not started, which no pod shows. With no other dsh
            session (above), nothing else is one.
          - Then, through `BOOT`, the source, app and helper pods:
            - a Running pod: any other process that runs under `BOOT`, names a stage path (the receiver), or holds a
              stage file open. A process it cannot read counts as running, and so does a zombie leader whose other
              threads still run;
            - a Succeeded or Failed pod is reported, not exec'd: its containers have ended;
            - any other phase (Pending, Unknown, none) refuses: Kubernetes cannot say that nothing runs there;
            - a Running pod it cannot exec into is a stop and decide, not a wait.
       6. The records. `record` does not fsync (`run.sh:39`); `install-started` and `outcome` are synced. Each record
          is compared with the step logs, which print every digest and uid. Then the stale lock (`busy` said so) is
          removed: `rm -f "$R/lock/pid"; rmdir "$R/lock"`.
       7. **Online, before #2642,** by where the step stopped (the 00:45Z guard keeps running meanwhile):

          | Stopped in | State | Then |
          | --- | --- | --- |
          | `snapshot` or `scan` | the source copy may exist; nothing on the target | `cleanup-source`, then a new STAMP |
          | `transfer`, no `stage made` in its log | no stage on the target | `cleanup-source`, then a new STAMP |
          | `transfer`, `stage made`, no `transfer-ok` | the unsanitized `staged.db` may be on the target | `cleanup-target`, then `cleanup-source`, then a new STAMP |
          | `transfer`, `transfer-ok` recorded, no `TRANSFER OK` | verified on the target; the source copy may remain | `cleanup-source`, then `precheck` on this STAMP |
          | `precheck`, `collect`, `compare` or `pre-down` | read-only | the step again |

          `cleanup-target` refuses once `transfer-ok` is recorded (`run.sh:390`). An abandoned STAMP after a transfer
          gets ordinary `cleanup` (above).
       8. **In the window, before #2643** (the app at 0):
          - a lost or damaged `helper-uid`, or a helper that is not Running: `helper-down`, then `helper-up`;
          - the app at 0 and no helper: `helper-up` (it needs `precheck-ok` and `old-uid`);
          - then the sequence from the first step without its OK line and `EXIT 0`. `decide` is the only gate to #2643;
          - once `$R/outcome` exists, nothing but `helper-down` runs: `sanitize`, `smoke`, `install` and `rollback`
            refuse (round 12), and changing the outcome is an owner decision;
          - an `install` or `rollback` without its OK line and `EXIT 0` may still run in the helper: `decide` refuses
            while the helper's `busy` finds anything (round 12), so wait, then `decide` again.
       9. **After #2643** (merged, or it may be): the path follows `$R/outcome`, which `decide` recorded before #2643
          was submitted, never the logs. It resumes at the first gate below without its OK line and `EXIT 0`:
          - `clone`: `wait-up`; the sustained readiness check; `postcheck`; the workstation's LAN `/login`; `collect
            hosted`; `compare final`; the worker's health; sign-in; #2641; the marker check (off);
          - `original`: `wait-up`; the sustained readiness check; the recovery checks (Rollback, below); the worker's
            health; sign-in; #2641; the marker check (off);
          - **#2641 already merged:** its gates all passed before it (step 6 first), so only the marker check (off)
            and Flux's convergence remain. No strict check is repeated after public writes have resumed;
          - no `outcome` record: it cannot happen in order (#2643's gate requires it), so it is a stop and decide.
     - **The fallback is a hold.** After each of the four merges, the operator posts on the PR just merged a status comment:
       the STAMP, the step reached, its head SHA, and the last records (`d0`, `old-uid`, `helper-uid`, the install
       digest). These are a record for the owner, not an authorization to merge.
       - If the workstation does not come back within 30 minutes, the window holds as it stands. A step already
         running on dsh finishes on its own. Behind the marker, visitors get the scheduled page, and nothing but the
         admin tier reaches the app.
       - Nothing is merged from a browser. The merge gates (the four checks, with the owner tool's dry run) need an
         operator's host with the owner tool and the forge credential: the workstation once it is back, or another one
         the owner sets up.
       - The work continues from the crash steps above. Anything else, including ending the outage another way, is an
         owner decision.
   - **The scale-up (new this time: on 12-20 it was made on the scale-down's merge commit during the window, while
     the helper worked):**
     - **Retargeted right after the scale-down merges,** not after `install`. Its base moves to `main`; the owner tool
       merges the scale-down with a merge commit (`"Do":"merge"`).
     - Then four checks, while `sanitize` runs:
       - its diff from the merge base with `main` (`git diff $(git merge-base gitea/main HEAD) HEAD`, so unrelated
         changes on `main` do not count) is exactly the one `replicas` line;
       - Gitea's `mergeable` is true;
       - the owner tool's dry run passes. The tool refuses any base but `main`, so the dry run comes only after the
         retarget, and it does not read mergeability itself;
       - both bots' reviews at the head still read `stale: false` and `dismissed: false`, and no new review has come.
         The owner tool filters dismissed reviews but does not read `stale` (`scripts/gitea-owner-merge.sh:383-392`).

       **All four are repeated immediately before the merge,** not only the dry run.
     - Its approvals and CI are tied to the head SHA, so they stay, and `no-automerge` still holds it.
     - **Outdated is not a block on ailab:** counted from each merge commit's parents
       (`git rev-list --count <head-parent>..<main-parent>`), #2635 merged through the owner tool 6 commits behind
       main and #2629 9 behind (1 first-parent each).
     - **Merged branches stay:** `refresh-1220-window-down` still exists, so the stacked base survives the merge.
     - If any check fails, a replacement head is prepared at once and its CI and reviews start while the helper
       works. Only its merge waits for `helper-down`. (On 12-20 the scale-up was made at 00:08:38Z, approved by
       00:09:37Z, and merged after `install` at 00:29:49Z.)
   - **The marker PR #2641 is retargeted the same way, right after #2640 merges,** with the same four checks; its
     diff is the one `data: {}` line. Its base then moves on through #2642 and #2643, so the four checks are repeated
     immediately before its merge. Its gate is step 6 below, not `helper-down`.
   - **Flux after each of the four merges:** reconcile the Git source and the affected Kustomization (`edge-proxy`, or
     `specpulse-hosted-app`), then check Ready and `lastAppliedRevision` at the merge commit, as the runbook says.
   - **The app-only edge maintenance marker is set this time,** as the hosted runbook's "Maintenance scale-down"
     sequence says. On 12-20 it was not set (#2575), with a premise that does not hold:
     - a marker edit updates the running proxies in place (`docs/standards/edge-ingress.md:113-114`, pinned by
       `scripts/tests/test_edge_render.py`). It is not a proxy roll, and the 12-19 exercise (#2491, #2494) had no
       restart;
     - without it, public traffic resumes before the sustained readiness check and `postcheck`, and a customer write
       in that gap would make the strict comparison unreadable.

     Visitors get the scheduled maintenance page for the whole window. Admin LAN peers keep the normal routes. The
     Gatus login check pages after five minutes. That is expected tonight (the window starts after `pre-down`, late
     tonight), and its recovery is checked.
   - **The runbook's step 2 (`just sp-backup-baseline`) is not used.** It belongs to the offline backup procedure.
     This refresh is app-only, identity keeps running, and the window writes only the one workspace's `app.db`, whose
     original `install` copies durably and verifies before the atomic swap (`clone.py:1458-1477`). B stays the
     release's restore point.
   - **Steps:**
     1. `pre-down` (nothing mid-provisioning, so the page does not go up over a sign-up in progress);
     2. #2640 merged, then the runbook's "Check the marker in both directions" (on): `edge-proxy` Ready at that
        revision, `specpulse-ai on` and `specpulse-ai-auth off` on every pod, and the public 503 on `/login`, HTML and
        JSON. Also the LAN `/login` from the workstation: 200 while the public side gives 503, which proves the LAN
        check's path before any downtime.
        - **If enabling fails, the refresh stops here, before #2642.** Tonight's window does not go on without the
          marker: the automatic outage page lets customer writes in as soon as the app recovers, before `postcheck`.
          - If Flux did not converge, unblock Flux first.
          - If #2640 merged, the keys come off through #2641, retargeted to `main` and merged. Then the runbook's full
            off check. That is case (b) below.
          - If #2640 did not merge, there is nothing to take off, and #2641 stays open. That is case (a) below.
     3. `pre-down` again, immediately before #2642: the runbook's "confirm no provisioning is running" comes after the
        marker has converged.
        - **The recovery before #2642 merges.** The original app keeps running throughout: there is no helper, and #2642
          and #2643 stay open. Three cases:
          - **(a) The marker was never on.** The first `pre-down` refused, or #2640 did not merge. Nothing to undo: #2640
            and #2641 stay open (or are closed) with the rest.
          - **(b) Enabling failed and was reversed** through #2641 and the full off check. Nothing more to merge. The
            worker's health (step 6) is read once, after the off check: the app never went down, so #2641's usual gate
            (step 6 first) does not apply here.
          - **(c) The marker is confirmed on.** The second `pre-down` refused (a sign-up is provisioning), or something
            else stopped the refresh. Either wait for provisioning to end and run `pre-down` again, or stop: the
            worker's health (step 6), sign-in through the admin LAN bypass, then #2641 and the marker check (off).
            Before #2641 in this case, #2642's submission is settled: the PR open, `main` without it, and no owner-tool
            merge in flight (crash step 2).
     4. #2642 merged, `wait-down`, `helper-up`, `sanitize`, `smoke`, `install`, then `decide` (round 11: it reads
        `status` and must record `clone`), then `helper-down`;
     5. identity Ready first: the `specpulse-hosted-identity` Kustomization Ready, and the `identity` and
        `sp-identity-pg` pods Ready. Then:
        - #2643 merged. Its gate, besides the four checks: `DECIDE OK` and `HELPER DOWN`, each with `EXIT 0`, the
          `outcome` record, and no pod on the claims;
        - `wait-up`;
        - the 2-minute sustained readiness check (2/2, no `provision` restart);
        - `postcheck` on dsh (`NO_LAN_LOGIN=1`), then its LAN `/login` 200 from the workstation;
        - `run.sh collect hosted` (the installed workspace, through `BOOT`; `hosted.json` and its pod-computed
          digest);
        - then `run.sh compare final`: the three digests, then `runs-compare.py live staged hosted 35 33`.
     6. **the worker's health and sign-in, before the marker comes off** (the runbook's "before any sign-in test"):
        - `logs -c provision --tail=100` has no `Provisioning deferred` line;
        - the enrollment stages in `/control/identity.db` (read-only) are all `ready` or `disabled` (today: 13
          `ready`);
        - then sign-in through the admin LAN bypass, from the workstation;
     7. #2641 merged, then the marker check (off): both keys off on every pod, public `/login` 200 with no cached
        maintenance page, identity discovery 200 with the expected issuer, and Gatus green again.
7. **After:**
   - the owner's signed-in look at specpulse.ai;
   - `cleanup` of every stage used tonight (an abandoned STAMP is already cleaned, above) and of the 12-20 stage
     (`staged.db` and `base.db`; `before/` is kept);
   - a record PR, which also corrects #2636's MCP check line.

## Rollback

- **Before #2642 merges:** step 3's recovery, cases (a) to (c).
- **After #2642, before `install`:** nothing changed in the workspace. After `sanitize`, `status` reads `phase none |
  workspace db: original | sidecars [] | before/ no | rollback temp no`. Before it there is no manifest to compare
  with, so it reads `neither`.
- **After `install`:** `decide` reads the current `status` and decides (round 11); an `INSTALL OK` log never does
  on its own. It records `clone` only on the complete state `phase published | workspace db: clone | sidecars [] |
  before/ yes | rollback temp no` (`install` records `published` only after the installed digest is verified,
  `clone.py:1475-1477`): then `helper-down` and #2643. `rollback` is for a failure after `install` and before `decide`,
  or an owner decision; after `decide`, `rollback` refuses until the record is removed by hand (an owner decision), and
  `decide` runs again after it. It restores `before/app.db` (at 0035),
  with the app at 0 and no sidecars. `status` again must read `phase rolled-back | workspace db: original | sidecars
  [] | before/ yes | rollback temp no` (`clone.py:1511-1523`).
  - `status` and `rollback` need the helper. If `helper-down` has already run, `helper-up` again first, with the app
    still at 0 (`run.sh:211-223`).
- **An interrupted `install` or `rollback`.** `decide` refuses every state but the complete clone and original ones,
  so each state below follows its own line (phase | workspace db | sidecars | `before/` | rollback temp):
  - `none | original | [] | yes`: `install` stopped after copying the original and before writing
    `state.json` (`clone.py:1462-1470`). The workspace is the original. Then:
    - a retried `install` refuses (`before/ exists`), and `rollback` needs `state.json`;
    - so this is the recovery sequence below, with the original in place: `decide` records `original`. A retry
      needs a new STAMP.
  - `publishing | clone` (`install` stopped after the swap, before its digest check): `rollback` as above.
  - `publishing | original` or `published | original` (a rollback replaced the file and stopped before writing its
    state): `rollback` again. It finds the original in place and records `rolled-back` (`clone.py:1493-1494, 1507`).
  - `rolled-back | original | []`: the rollback has completed. `decide` records `original`; the recovery sequence.
  - any sidecar, or `published | clone` with `rollback temp yes`: `decide` refuses. A stop and decide, with the app
    at 0.
  - `rollback temp yes` (a rollback stopped before its `os.replace`, leaving `.app.db.rollback` beside the clone):
    `rollback` refuses (`rollback temp exists`). No step removes that file. It is a stop and decide, with the app at 0.
- **The cutoff:** this rollback applies only until #2643 is submitted for merge.
  - Once it is, Flux may scale the app up at any moment, and `exclusive` cannot hold it off.
  - First the actual state is established: the PR's merge state, `main`'s head, Flux's `lastAppliedRevision`, and
    the pod.
  - **If #2643 conclusively did not merge** (the PR is open, `main` does not have it, and no merge is in flight), Git
    still says 0. The state is still "before #2643": the rollback above is available, and #2643 is retried forward
    after the four checks. No new scale-down is needed.
  - If it merged, or its state cannot be established: any rollback needs another reviewed scale-down, an owner
    decision, as "Later" below.
- **The recovery sequence after #2642:**
  1. `decide`, which records `original` (with `install` started, it needs the helper and a complete original
     status); then `helper-down`, only if a helper pod exists; then `wait-down`'s check that no pod mounts the claims;
  2. identity Ready, as in step 5. Then #2643 merged (the four checks first), `wait-up`, and the 2-minute sustained
     readiness check;
  3. the recovery checks in place of `postcheck` and `runs-compare.py`. Those do not apply: `postcheck` requires the
     `published` phase (`clone.py:1532`), and the original workspace has 32 runs. The checks:
     - schema 0035 and runs 1 to 32, read-only in `web` on `file:/data/workspaces/<realm>/app.db?mode=ro`:
       - `select max(name), count(*) from schema_migrations` reads `0035_manifest_files`, 35;
       - `select min(id), max(id), count(*) from runs` reads 1, 32, 32;
     - `python -m specpulse.hosted secret-check <realm>` in `web`, reading `github_token 310274 readable`;
     - LAN `/login` 200 from the workstation, and no failure lines in `web`'s log since the start;
     - the worker's health, as in step 6;
  4. sign-in through the admin LAN bypass;
  5. #2641 merged, then the marker check (off).

  The markers stay on until the app is 2/2 and sign-in works, as the runbook says. #2643's and #2641's descriptions
  were edited on 12-23 at about 17:05Z, before the "Before downtime" gate, to name this recovery exception. The
  gate's review check then reads the reviews as they stand after those edits.
- **An abandoned stage after `sanitize`** keeps `sanitized.db`.
  - Ordinary `cleanup` removes `staged.db`, `work.db`, `base.db` and `smoke/`, then refuses with `left in the stage:
    ['sanitized.db']` (exit 2, expected; `clone.py:1572-1583`). It is run once, and the stage is recorded as left.
  - `sanitized.db` is the sanitized copy, with the source's secrets cleared: about 3 GiB on the target volume, which
    has 34 GiB free.
  - Its removal goes into the follow-up tooling PR.
- **If disabling the marker fails:** hold the window, unblock Flux, remove the keys again in a forward commit, and
  repeat all checks. Never revert #2641 (a revert turns the page back on).
- **Later:** an owner decision, because the workspace has been written since. The restore points stay:
  - `before/app.db` is the refresh's rollback point;
  - B (at 0030) is the release's.
- **MCP stays blocked through any of these.** A future activation needs a keyring, a workspace admin's switch and a
  fresh external epoch (specpulse `docs/mcp.md`): a separate decision.
