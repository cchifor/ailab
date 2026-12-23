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
     `test_guards.py` in both. The PC's runs do not count; see "The workstation's RAM defect".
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
   - `KCTX=in-cluster` and `NO_LAN_LOGIN=1`, for dsh as the fallback host.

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
       to the keyring's key count (1 today), the standalone's keyring read. A scan without them is not accepted, even
       if it passes.
   - **The live side, compared before `pre-down`:**
     - The standalone keeps Quality on, and its poller may add `quality_poll` or `quality_receipts` rows at any time,
       including during `snapshot`'s own checks after the backup.
     - So, after `transfer`, two steps: `run.sh collect live` (the standalone) and `run.sh collect staged` (the
       transferred `staged.db`).
       - Each runs `runs-collect.py` in the pod through the checked bootstrap below.
       - Each records `$R/<side>.json` and the sha256 the pod computed of the bytes it wrote (`$R/<side>.sha256`).
       - Each refuses if the received file is not those bytes.
     - Their `runs` and `children` must be equal:
       `python3 -c 'import json,sys; a,b=(json.load(open(f)) for f in sys.argv[1:]); sys.exit(0 if all(a[k]==b[k] for k in ("runs","children")) else 1)' "$R/live.json" "$R/staged.json"`.
       `collect` refuses a side that is already collected, so every comparison uses the first collection.
     - **Dev-worker-4's check is a prerequisite for downtime.** The two JSON files are copied to dev-worker-4 with `scp`.
       It checks:
       - each file's sha256 against the pod-computed digest named in the request;
       - the same equality, with `clone.py` and `runs-compare.py` from the merged tree.

       Step 1 (`pre-down`) waits for its answer.
     - A difference is the source's own activity, decided online before any downtime, with a new snapshot if needed.
     - **A new snapshot abandons this STAMP:**
       - its `staged.db` and `base.db` (about 6.75 GiB) are removed with ordinary `cleanup` on the abandoned STAMP
         first (`cleanup-target` refuses after a transfer, `run.sh:300`);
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
   - **The run host is the workstation** (`192.168.0.86`).
     - `run.sh` runs in the tools container its header names (the run copy of `scripts/specpulse-clone` mounted in it as
       `CLONE_DIR`). The container's traffic leaves with the workstation's address, so the marker checks, the LAN
       sign-in and step 2's LAN `/login` run from the same container.
     - The edge's admin tier is every LAN address outside `admin_sources.exclude` in `kubernetes/edge/hostnames.yaml`
       (today `.53` and DHCP `.57` and up), plus `.38`, which `admin_sources.include` names. `.86` is in none of the
       excluded ranges.
     - `postcheck`'s LAN `/login` 200 (`run.sh:241-242`) depends on that while the marker is on. From a dev-worker, a
       runner or any other static in `.0`-`.56`, it gets the scheduled 503.
   - **The workstation's RAM defect** (found 2026-12-17: one bit flips, silently as well; no restores into production
     from that PC until a memory test has passed). Tonight is a bounded exception.
     - **Why:** it is the only host with the cluster's admin context inside the admin tier. A dev-worker has neither,
       and giving it one is a credential change. `.38` is the owner's own VM.
     - **The program is the reviewed one: checked in the pod, before it runs** (new in this PR, round 7).
       - `run.sh` pins `CLONE_SHA256` and `COLLECT_SHA256`.
       - `py()` and `rc()` stream the script file into a short bootstrap (`BOOT`). The bootstrap hashes the bytes it
         received, in the pod, and runs them only if they match the pin. A flip on the way, or in the PC's copy of the
         file or the pin, refuses instead of running changed code.
       - `test_boot.py` pins both digests to the files and runs `BOOT`, checking that it behaves as `python -`
         (argv, `__name__`, `__file__`, exit codes, `clone.py`'s error path). It also checks that a wrong pin and a
         flipped bit refuse, with nothing run.
       - Checked live, read-only:
         - at about 17:20Z, `clone.py free //data 1` through `BOOT` in the hosted `web` container answered `free 34833
           MiB` at the pin. With a wrong pin it answered `REFUSE streamed script sha256 fde9b4dc…` and exit 1;
         - at about 17:45Z, round 8's `clone.py busy` through `BOOT` answered `idle` in the hosted `web` container and
           in the standalone's, and `free` answered at the new pin.
       - **What `BOOT` does not check:** `BOOT` itself, the arguments it passes (the command, paths, digests and pod
         names), and the transfer receiver's shell text. They come from the PC. A flip there runs only checked code,
         or refuses:
         - a changed path fails `STAGE_RE`, `real_dir` or a digest;
         - a changed redirection in the receiver would leave the copy under another name. `clone.py empty` looks for
           anything of the stage, in it or beside it, before a removal counts (round 8);
         - the stage is made by `clone.py mkstage` (`run.sh:152`), no longer by inline code.
       - Only the scripts run in pods are streamed. `run.sh`, `podcheck.py` and `runs-compare.py` run on the PC.
     - **The PC's own copy.** Before the online steps, and again right after the second `pre-down`, the run copy is
       compared file by file, from the checkout at the merge commit `$m`:
       ```
       git ls-tree "$m" scripts/specpulse-clone/ > /tmp/tree && [ "$(wc -l < /tmp/tree)" = 17 ] || echo "TREE LIST WRONG"
       for f in run.sh clone.py runs-collect.py podcheck.py runs-compare.py helper.yaml; do
         awk '{print $4}' /tmp/tree | grep -qx "scripts/specpulse-clone/$f" || echo "MISSING $f"; done
       while read -r _ type blob path; do
         [ "$type" = blob ] && [ "$(git hash-object --no-filters "$CLONE_DIR/${path##*/}")" = "$blob" ] || echo "DIFFERS ${path##*/}"
       done < /tmp/tree
       ```
       - The output must be empty. A failed or short listing prints `TREE LIST WRONG`.
       - The tree has 17 entries. `run-$STAMP` is not in it, so it is not compared.
     - **The data never depends on the PC unverified.**
       - `transfer` compares digests end to end (`run.sh:167-168`).
       - `sanitize`, `smoke`, `install` and `rollback` run in the pod under the manifest's and their own digests
         (`cmd_sanitize`, `cmd_smoke`, `cmd_install`, `cmd_rollback`).
     - **The tests:** the nine suites are repeated on dev-worker-4 at the merged tree before the online steps. The PC's
       runs do not count. Dev-worker-4 ran round 7's eight at tree `bd70f0cd` at 17:36Z, all passing; this round
       changes the tree, so they run again.
     - **The verdicts computed on the PC:**
       - the live and staged equality: dev-worker-4 repeats it before downtime, as above;
       - the final `runs-compare.py`: dev-worker-4 repeats it before #2641, step 6;
       - the rest are comparisons whose flip almost always fails closed, an accepted residual: the `podcheck.py` gates,
         the `d1 = d0` compare, `postcheck`'s log grep, and the marker and four-check reads. `exclusive` re-runs before
         each helper step.
     - **`run-$STAMP`** holds:
       - the step records: digests, uids, and `SCAN_PRIOR`'s value;
       - the collected JSON (per-run ids, states, times and counts) with the pod-computed digests;
       - the collector's stderr.

       It is copied to dev-worker-4 and to dsh right after the second `pre-down`.
     - **A crash mid-window.** Nothing runs again until the state is established, in this order:
       1. Read-only:
          - the PRs' merge states and `main`'s head;
          - Flux's `lastAppliedRevision` and Ready for `edge-proxy` and `specpulse-hosted-app`;
          - the marker on every proxy pod;
          - the app and helper pods.
       2. `run.sh busy`, repeated until it reads `BUSY CHECK: idle`.
          - It takes no lock, so it answers while the crashed step's lock is still there.
          - Through `BOOT`, in the source, the app and the helper (whichever exist), it looks for any other process
            that runs under `BOOT`, names a stage path (the receiver), or holds a stage file open. A process it cannot
            read counts as running.
          - A step whose stream broke may still run in its pod: this waits for it.
       3. The workstation's damage checks: the repository's refs, NUL bytes in fresh files, and the run-copy check
          again.
       4. If an owner-tool merge was interrupted, its one-shot token's revocation is proven
          (`docs/runbooks/owner-credentials.md:175-177`), and a token left behind is deleted. The PR's merge state
          decides the next step.
       5. The records. `record` does not fsync (`run.sh:35`), so `run-$STAMP` is compared with dev-worker-4's copy,
          and anything damaged comes back from it. Then the stale `$R/lock` is removed.
       6. The helper:
          - a lost or damaged `helper-uid`: `helper-down`, then `helper-up`;
          - the app at 0 and no helper: `helper-up` (`run.sh:194-206`; it needs `precheck-ok` and `old-uid`).
       7. Then `status`. Round 8 adds `| before/ yes|no | rollback temp yes|no`: the two things an interrupted
          `install` or `rollback` leaves that the phase does not show.
     - **If the workstation does not come back within 30 minutes**, in any state with the marker on, the owner takes
       over. The host with cluster access for that is dsh (`dsh.chifor.me`; cluster-admin since ADR 0025).
       - **dsh is checked before downtime:**
         - Read-only, at about 17:44Z: dsh has `bash`, `python3`, `git`, `curl`, `sha256sum` and `kubectl` v1.31.4 (at
           `/dsh-home/.local/bin`). `auth can-i` answers yes for pods, `pods/exec` and deployments in
           `specpulse-hosted`, and for `pods/exec` in `specpulse`.
         - After the merge: the merged tree is fetched in dsh from the GitHub mirror at `$m`, the run-copy check runs
           there, and `KCTX=in-cluster STAMP=$STAMP bash run.sh probe` must read `PROBE OK`.
         - `run-$STAMP` is copied there with the copy to dev-worker-4.
       - **dsh's traffic leaves as a node's address**, outside the admin tier. There:
         - `postcheck` runs with `NO_LAN_LOGIN=1`;
         - the owner's browser makes the LAN `/login` and sign-in checks.
       - **dsh is not the defective PC,** so its own comparisons count, with no dev-worker-4 repeat.
       - **The owner gets this table before the window,** by the forge's state:
         - **#2640 not merged:** nothing has started.
         - **#2640 merged, #2642 not merged** (the original app up, behind the marker): #2641, retargeted to `main`,
           then the off check and the owner's sign-in. No cluster access is needed.
         - **#2642 merged, #2643 not merged** (the app at 0): on dsh, the crash steps above, then `status`, then the
           Rollback section's case for it. Both cases that go on start as step 5 does: `helper-down`, the claims
           check (`wait-down`), identity Ready, then #2643 after the four checks:
           - the clone `published`: then `wait-up`, the readiness check, and `postcheck`'s path below;
           - the original in place: the recovery sequence;
           - anything else: hold.
         - **#2643 merged, #2641 not merged** (the app up, behind the marker): on dsh, `wait-up` and `status`. Then:
           - `postcheck` with `NO_LAN_LOGIN=1` for the clone, or the recovery checks for the original;
           - `collect hosted` and `runs-compare.py` for the clone;
           - the owner's sign-in;
           - #2641.
         - **A `status` outside these, or `rollback temp yes`:** hold. The app stays as it is behind the marker, an
           owner decision.
       - **Every row is safe while it waits.** Behind the marker, visitors get the scheduled page, and nothing but the
         admin tier reaches the app.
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
     Gatus login check pages after five minutes. That is expected tonight (the window starts after `pre-down`, at about
     19:00Z to 21:00Z), and its recovery is checked.
   - **The runbook's step 2 (`just sp-backup-baseline`) is not used.** It belongs to the offline backup procedure.
     This refresh is app-only, identity keeps running, and the window writes only the one workspace's `app.db`, whose
     original `install` copies durably and verifies before the atomic swap (`clone.py:1458-1477`). B stays the
     release's restore point.
   - **Steps:**
     1. `pre-down` (nothing mid-provisioning, so the page does not go up over a sign-up in progress);
     2. #2640 merged, then the runbook's "Check the marker in both directions" (on): `edge-proxy` Ready at that
        revision, `specpulse-ai on` and `specpulse-ai-auth off` on every pod, and the public 503 on `/login`, HTML and
        JSON. Also the LAN `/login` from the run host: 200 while the public side gives 503, which proves `postcheck`'s
        path before any downtime.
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
            worker's health (step 6) is read once.
          - **(c) The marker is confirmed on.** The second `pre-down` refused (a sign-up is provisioning), or something
            else stopped the refresh. Either wait for provisioning to end and run `pre-down` again, or stop: the
            worker's health (step 6), sign-in through the admin LAN bypass, then #2641 and the marker check (off).
     4. #2642 merged, `wait-down`, `helper-up`, `sanitize`, `smoke`, `install`, `helper-down`;
     5. identity Ready first: the `specpulse-hosted-identity` Kustomization Ready, and the `identity` and
        `sp-identity-pg` pods Ready. Then:
        - #2643 merged;
        - `wait-up`;
        - the 2-minute sustained readiness check (2/2, no `provision` restart);
        - `postcheck`;
        - `run.sh collect hosted` (the installed workspace, through `BOOT`; `hosted.json` and its pod-computed
          digest);
        - then `python3 -I "$CLONE_DIR/runs-compare.py" "$R/live.json" "$R/staged.json" "$R/hosted.json" 35 33`.
     6. **the worker's health and sign-in, before the marker comes off** (the runbook's "before any sign-in test"):
        - `logs -c provision --tail=100` has no `Provisioning deferred` line;
        - the enrollment stages in `/control/identity.db` (read-only) are all `ready` or `disabled` (today: 13
          `ready`);
        - then sign-in through the admin LAN bypass;
        - and dev-worker-4's repeat of the final `runs-compare.py`. `hosted.json` is copied with `scp`, checked against
          its pod-computed digest, and compared with the same `live.json` and `staged.json`. #2641 waits for its answer;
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
- **After `install`:** `status` shows which database is in place. Then `rollback` restores `before/app.db` (at 0035),
  with the app at 0 and no sidecars. `status` again must read `phase rolled-back | workspace db: original | sidecars
  [] | before/ yes | rollback temp no` (`clone.py:1511-1523`).
  - `status` and `rollback` need the helper. If `helper-down` has already run, `helper-up` again first, with the app
    still at 0 (`run.sh:194-206`).
- **An interrupted `install` or `rollback`.** `status` decides (phase | workspace db | sidecars | `before/` | rollback
  temp):
  - `none | original | [] | yes`: `install` stopped after copying the original and before writing
    `state.json` (`clone.py:1462-1470`). The workspace is the original. Then:
    - a retried `install` refuses (`before/ exists`), and `rollback` needs `state.json`;
    - so this is the recovery sequence below, with the original in place. A retry needs a new STAMP.
  - `publishing | clone` or `published | clone`: `rollback` as above.
  - `publishing | original` or `published | original` (a rollback replaced the file and stopped before writing its
    state): `rollback` again. It finds the original in place and records `rolled-back` (`clone.py:1493-1494, 1507`).
  - `rolled-back | original | []`: the rollback has completed. Go to the recovery sequence.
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
  1. `helper-down`, only if a helper pod exists; then `wait-down`'s check that no pod mounts the claims;
  2. identity Ready, as in step 5. Then #2643 merged (the four checks first), `wait-up`, and the 2-minute sustained
     readiness check;
  3. the recovery checks in place of `postcheck` and `runs-compare.py`. Those do not apply: `postcheck` requires the
     `published` phase (`clone.py:1532`), and the original workspace has 32 runs. The checks:
     - schema 0035 and runs 1 to 32, read-only in `web` on `file:/data/workspaces/<realm>/app.db?mode=ro`:
       - `select max(name), count(*) from schema_migrations` reads `0035_manifest_files`, 35;
       - `select min(id), max(id), count(*) from runs` reads 1, 32, 32;
     - `python -m specpulse.hosted secret-check <realm>` in `web`, reading `github_token 310274 readable`;
     - LAN `/login` 200, and no failure lines in `web`'s log since the start;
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
