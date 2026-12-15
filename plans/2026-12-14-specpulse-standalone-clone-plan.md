# Clone specpulse.chifor.me into the hosted kartra.com workspace (round 2, after the round-1 REDESIGN verdict)

> Executed 2026-12-14/15, STAMP 20261214T215130Z: see `docs/runbooks/specpulse-standalone-clone-20261214.md` for the
> results. The tooling is in `scripts/specpulse-clone/`. The step names below are the original design's. The executed
> design is this text plus the "Round-3 changes" section: `precheck` added; the original is copied (not renamed), and
> the clone replaces it in one `os.replace`.

## Context
The owner: "on specpulse.ai assign the existing data from specpulse (the data shown on specpulse.chifor.me, admin account)
to kartra customer. The data belongs to kartra." and "if [it] uses a different database, clone the data". It does
(standalone `apps/specpulse`, one SQLite file `/data/specpulse.db`, 1.1 GB + WAL; hosted workspace
`/data/workspaces/sp-1c3d4381c297bf3674e8a2b798ff3e5c/app.db` on PVC `customers`, registry `/control/identity.db` on PVC
`control`). Both now run the same image, d1c8efb8 (specpulse 365ede0, migrations 0001..0022; ailab #2375 rolled 21:14Z).
The source keeps running and stays the owner's instance; the clone is a copy for kartra.com.

What is copied: the whole database except instance-specific state. Removed: `users` (replaced by the workspace's own
hosted rows), `secrets` (Fernet ciphertext under the source key; useless and sensitive), `seat_parks`, `run_lease`,
`scheduler_state` (the scheduler rebuilds it on its first tick). Changed: `operational.schedule_cron = ""` (scheduled
runs off), `contributors_visibility = "admins"` (already the source's value), `secret_generation.n` bumped.
NOT copied: the git mirrors under `/data/repos` (web pages only build links, never read a repo; `gitio/repo.py` re-clones
a missing mirror on the next run, which needs a GitHub token the hosted workspace does not have yet). No foreign key
refers to `users`; `requested_by`-style columns hold names for display only.

## Approach
Online, app up (nothing in the hosted pod changes):
1. `check`: exactly one pod each side, every container on d1c8efb8; both databases carry exactly the image's migration
   set; free space enforced (source: DB+WAL+1 GiB; target: 3x that + 2 GiB for staged + sanitized + smoke copy); source
   gate QUIET.
2. `snapshot`: gate the live source (ONE read transaction: no running run, no lease row, no pending/started run,
   validation, insight or test-review request, no started schedule fire, no non-terminal job, no unsettled validation
   call, migration set exact). `VACUUM INTO` a 0600 file on the source volume from a `mode=ro` connection (the source
   keeps serving; its WAL size before/after is printed). Gate the finished copy again (immutable, plus integrity).
3. `scan` (source pod): decrypt the snapshot's own secrets with the source key, add the key itself and the mounted
   key files; count their plain-text occurrences anywhere in the snapshot. Any match stops the procedure (owner
   decision: the hosted render-time redaction would not know these values).
4. `transfer`: stream the file pod to pod (`kubectl exec cat | kubectl exec -i sh -c 'umask 077; cat >'`, bash
   pipefail) into a 0700 staging dir on the hosted volume; the target digest must equal the snapshot digest (64 hex);
   then the source temp file is removed.
5. `pre-down`: record the app pod UID.

Maintenance window (runbook "Maintenance scale-down"), app only, Keycloak stays up:
6. Git PR A: `replicas: 0` on `Deployment/specpulse-hosted` (one-line diff, no-automerge label, CI + both bots,
   owner-merge). `wait-down`: no app pod.
7. `helper-up`: one-off pod `specpulse-clone-helper` (`helper.yaml`: same image, UID 10001, restricted, no SA token,
   both PVCs; applied by hand, deleted before scale-up; nothing else can open the files).
8. `sanitize` (helper):
   - registry: customer `sp-1c3d...` has domain kartra.com and exactly one founder, stage ready; the ready members'
     usernames are `oidc-<sha256(realm_sub)>`;
   - workspace: rows only in {scheduler_state, schema_migrations, secret_generation, unclear_restoration, users}; every
     user a ready member with an empty hash, the founder an admin; exact migration set; its digest recorded;
   - staged copy: quiet again, integrity ok, same users columns and page size;
   - `secure_delete=on`, one transaction (above), counts change only in the cleared tables, integrity, FK check, FTS
     integrity-check, effective settings via `config.load_settings`;
   - `VACUUM INTO sanitized.db` (fresh file, no free pages), WAL mode set, no sidecars left; counts equal; the deleted
     password hashes and secret ciphertexts are searched for in the sanitized bytes: 0 occurrences required;
   - `manifest.json` (0600): digest, counts, user count, workspace digest, founder hash.
9. `smoke` (helper): on a throwaway copy, build the workspace app as the hosted runtime does (`create_app(...,
   hosted=True)`, a random key, no secrets) and GET every parameterless route as the founder; any 5xx or exception fails.
10. `install` (helper): sanitized digest = manifest; invariants re-checked on that exact file; founder and workspace
    re-verified (digest unchanged since sanitize); workspace `wal_checkpoint(TRUNCATE)` must report busy 0; rename the
    workspace's `app.db` (+ sidecars) into `before/` (digest recorded) and the sanitized file into place, 0600, fsync;
    installed digest = manifest. (Superseded by round 2: the original is COPIED to `before/` and the clone replaces
    it in one `os.replace`. A failure is NOT undone automatically: `status` says which database is in place, and
    `rollback` restores the original only while the workspace is still exactly the clone.)
11. `helper-down`; Git PR B: `replicas: 1` (opened right after A merges, so its CI runs during 7-10, and labelled
    `no-automerge` AT CREATION, so no bot merges it while the helper holds the volumes); owner-merge only after install
    passed and the helper is down. `wait-up`: exactly one pod, NEW uid, 2/2 ready, web 0 restarts, d1c8efb8.
12. `postcheck` (after 30 s of the 5 s poll loop): exact migration set, counts equal to the manifest (users may only grow,
    scheduler_state rebuilt with an empty cron = a tick ran and scheduling is off), secrets 0, lease 0, integrity;
    LAN `/login` 200; 0 `Workspace tick failed` / `polling deferred` / `Traceback` lines in the web log.
13. `cleanup`: the staged copy. `before/` and `manifest.json` stay until the owner has signed in and looked.

## Round-3 changes (rehearsal round 3 + Fable's independent review, GO-WITH-FIXES, all accepted)
- `target_state` opens the checkpointed workspace `immutable` (a plain `mode=ro` open recreated `-wal`/`-shm`, so
  install always refused and wedged its stage at `publishing`).
- `smoke` walks included routers (FastAPI `_IncludedRouter`: `/settings`, `/api/v1/bootstrap` were invisible) and
  judges bodies by content type; strict (200 + the body its type promises) only for the required pages, `/login` 404;
  every other route only below 500 without an exception. Logging disabled, as production does.
- `real_dir` compares permission bits only: fsGroup gives the volume setgid, which new directories inherit.
- New online, read-only `precheck` (target web container, after `transfer`; `pre-down` requires it): the stage
  directory, staged digest, the workspace's files/users/schema/page size beside the running app, the snapshot's quiet
  state, settings classes and validators, foreign keys. A failure there costs no window.
- `run.sh`: `wait-down` probes in a subshell (`die` exited the loop on the first poll); `postcheck` tolerates the
  record's missing newline (`read` returned 1 under `set -e`); `transfer` records before removing the source copy and
  fails loudly on a broken stream; helper wait 600 s with a recovery hint; `status` works through the app after
  scale-up.
- `podcheck`: restarts are noted, not fatal (a provision restart on a Keycloak hiccup is not a data problem), except
  `web` in `ready-new`, which opens the clone.
- `snapshot` removes the partial copy on ANY failure (the live app shares the source volume); `scan` skips `*.toml`
  configuration and refuses unless it found both a stored secret and a key file; `checkpoint_workspace` cannot create
  an empty `app.db` (`mode=rw`, after `real_file`); errors print the clone.py line number (never the message).
- Kept on purpose (Fable's proportion notes): `pending` in sanitize/install (a cheap read), and the repeated integrity
  passes (about a minute of the window, for a check on the exact bytes installed).

## Round-2 changes (Codex FIX-FIRST, all accepted)
- Exclusivity is proven, not inferred: every window step checks (one JSON object each) Deployment desired 0 + observed
  generation + 0 replicas, no app pod, and no pod but the recorded helper UID mounting `control` or `customers`; a failed
  kubectl call fails the step. One step at a time (a lock in the run directory).
- The workspace is checkpointed (`wal_checkpoint(TRUNCATE)`, busy 0, connection closed, no sidecars) before its baseline
  digest and user-rows digest are taken, and again at install, where both must be unchanged.
- Install never leaves the path without a complete database: the original is COPIED to `before/` (fsync, digest), the
  state file says `publishing`, then ONE `os.replace(sanitized, app.db)`, fsync of the directory, digest, `published`.
  `status` tells which database is in place after any interruption (clone / original / neither).
- The scan: a presence test whose buffers overlap correctly; adds the session secret and its hex (what the standalone
  app itself redacts); a LOGICAL pass over every value, inflating zlib blobs (the app's only compression) up to 64 MiB,
  so overflow-page splits and compressed bodies are covered; any credential value too short to scan stops the run.
- Steps are bound: d0 is recorded only after the final snapshot gate; transfer needs scan-ok(d0); sanitize needs
  transfer-ok(d0) and re-hashes staged.db; install needs smoke-ok(clone digest) written by a passing smoke.
- Smoke runs the hosted runtime's own path (`Workspaces.acquire`, `workspace_credentials`, `SPECPULSE_UI=all`, a
  shared session dict, no prefilled protected values); every route must answer 200 with an HTML or JSON body, except
  `/login` (404, hosted mode); `/`, `/runs`, `/validation`, `/settings`, `/api/v1/bootstrap` must exist; then one real
  `Scheduler.tick()` with a runner that refuses to run must answer `off`.
- Quiet also rejects agent calls `prepared`/`sent`; the staged schema must equal the workspace's (sqlite_master); the
  five settings classes must be present and `validate_settings` + `validate_sources` must return no errors; nothing may
  be mid-provisioning in ANY customer (before scale-down and offline); the workspace directory may hold only
  app.db(+sidecars) and seats.toml (no api-key).
- The snapshot is watched (free space >= 1 GiB, source WAL <= 2 GiB, 15 min); a stopped copy is removed.
- Paths: stage a private 0700 directory of the app user; files plain, single-link, the app user's; `rm` only the
  snapshot or staged.db; identifiers quoted.

## Rollback
- Before install's `os.replace`: nothing changed in the workspace; scale up (PR B) and stop.
- After install, app still at 0: `rollback` (helper) copies `before/app.db` beside the workspace and `os.replace`s it in,
  ONLY while the workspace is byte-identical to the installed clone. A retry needs a new STAMP (new snapshot).
- After scale-up the clone is live; if it has been used, its digest differs and `rollback` refuses: restoring would
  discard customer writes and could misassociate later user rows. That is an owner decision, not a procedure step.

## Accepted residuals (owner morning list)
- The source's history is copied as-is: 23 runs, finished jobs, settled validation calls; nothing pending.
- Hosted analyses stay off: no GitHub token, no seat, no schedule. Enabling them (and the first re-clone of the
  mirrors) is the owner's decision.
- Downtime of the LAN-only hosted app for the window (~35 min, bounded by PR B's CI).
- The source snapshot reads under a `mode=ro` connection: it may touch the source's existing -shm; it writes nothing else.

## Verification
Every step exits nonzero on any mismatch. Synthetic rehearsal before production: the same `clone.py` under
`CLONE_ROOT=/r` in the d1c8efb8 image locally, on generated databases (real migrations, a real registry, a bcrypt user,
an encrypted secret, runs), through snapshot, scan, sanitize, smoke, install, rollback, install, postcheck, plus the
refusals (busy source, foreign workspace data, wrong founder, leaked plaintext, digest change).
