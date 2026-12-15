# Record: the standalone SpecPulse data cloned into the hosted kartra.com workspace (2026-12-14/15)

The owner asked, in the operator session on 2026-12-14:
- "on specpulse.ai assign the existing data from specpulse (the data that is shown on specpulse.chifor.me, admin
  account) to kartra customer. The data belongs to kartra.";
- "if https://specpulse.chifor.me/ uses a different database, clone the data. if is the same database, assigne the
  data to kartra customer."

The two use different databases, so the data was cloned:
- **Source:** the standalone `apps/specpulse`, `/data/specpulse.db`.
- **Target:** the hosted workspace of customer `sp-1c3d4381c297bf3674e8a2b798ff3e5c`, domain kartra.com,
  `/data/workspaces/<customer>/app.db` on the `customers` volume.

The source was only read. It keeps running, unchanged, as the owner's instance.

- **Plan and review trail:** `plans/2026-12-14-specpulse-standalone-clone-plan.md`.
  - Codex: a REDESIGN round, then a FIX-FIRST round.
  - An independent Fable review: GO-WITH-FIXES.
  - Four synthetic rehearsals in the real image.
- **Tooling, as executed:** `scripts/specpulse-clone/`:
  - `clone.py`: the subcommands, run in a pod with `kubectl exec -i ... -- python - <cmd>`;
  - `run.sh`: the driver, which binds each step to the previous one's record;
  - `podcheck.py`;
  - `helper.yaml`.

## Before the window (app up), STAMP 20261214T215130Z

| Step | Result |
|---|---|
| prerequisite | ailab#2375 put both sides on d1c8efb8 (specpulse 365ede0, migrations 0001..0022) |
| `check` | migrations exact on both sides; source 1320 MiB with WAL; free space enough on both (the script enforces 4× the source + 2 GiB on the target: staged, work, sanitized and smoke copies; the plan's step says 3×); source quiet; nobody mid-provisioning |
| `snapshot` | `VACUUM INTO` 1,310,535,680 B in 12.6 s, source WAL 30 → 30 MiB; the finished copy quiet; digest `1f64d140…` |
| `scan` | the source's credentials: the key, the session secret and its hex, the stored secret, the key file. Zero matches, physical or logical (zlib-inflated values included, but only up to 64 MiB each: see "The scan's 64 MiB cap" below) |
| `transfer` | 64 s pod to pod; digest equal; source temp removed |
| `precheck` | 142 schema objects equal to the workspace's, page size 4096, settings valid, foreign keys ok |
| `pre-down` | old app pod recorded; nobody mid-provisioning |

## The window (app at 0 through Git: #2378 at 22:45:42Z, back to 1 with #2381 at 00:55:05Z)

| Step | Result |
|---|---|
| `wait-down` | Deployment at 0; no pod mounts `control` or `customers` (22:47Z) |
| `helper-up` | the one-off `specpulse-clone-helper` pod (same image, uid 10001, restricted, no SA token) |
| `sanitize` | changed only `scheduler_state`, `secrets` and `users`; `seat_parks` was already empty. The 3 deleted values (2 password hashes, 1 secret ciphertext) are absent from the clone's bytes. 23 runs, 11,453 requirements, 313,580 CI cases. Clone `7b2953b7…` |
| `smoke` | 16 routes rendered as the founder through the hosted runtime (`/login` 404, as hosted); a real scheduler tick says "off" |
| `install` | original copied to the stage's `before/`; the clone placed with one `os.replace`; phase "published" |
| `helper-down` | the helper deleted; the claims checked free again before #2381 merged |

The window ran about 2 h 10 min, not the planned 35 min. Both Git PRs waited in the night CI queue, which had only the 8 local runners.
The helper pod's 3 h `activeDeadlineSeconds` was never at risk: the helper was up only from `helper-up` to `helper-down`
(about 4 min), and the long wait came after it, for the scale-up PR. A run whose helper must stay up across a PR's CI
would need a longer deadline.

## The scan's 64 MiB cap (found in review, closed 2026-12-15 ~01:36Z)

`scan`'s logical pass inflated each zlib value only up to 64 MiB, and the byte pass cannot see inside compressed data. In
the installed clone, 180,168 values are zlib. 5 of them inflate past 64 MiB: `validation_revisions.snapshot` for runs
19–23, at 72,095,164 to 77,327,986 B. Their tails were not scanned on the night.

Closed with the two read-only scripts in `scripts/specpulse-clone/`, which print ids, digests, booleans and sizes only:
- `over-cap-rows.py`, in the hosted app's `web` container, listed the 5 values with the sha256 of their stored bytes.
- `over-cap-scan.py`, in the source pod, where the credentials live and never left, found the same stored bytes in each
  source row. It inflated each in full, with overlapping buffers, and searched it for the night's credential set plus
  each key-file line on its own: `same stored bytes True`, `complete True` and `credential present False` for all 5.
  The source's key file is a single line, so the whole-file needle was already the line needle.

The recorded result stands: no source credential is in the clone. `clone.py` now inflates in full (`inflated_has`).

## Changed after the run (review of the record PR; not executed)

The committed tooling is the executed copy plus these fixes. The executed copy is commit `b5dc28bc`.
- `clone.py`:
  - inflation in full, 8 MiB at a time with overlap, in place of the 64 MiB cap;
  - each line of a multi-line key file is also a needle, except PEM armour and comment lines.
- `run.sh`:
  - `CLONE_DIR` defaults to the script's own directory;
  - a failed transfer removes the target's `staged.db`. One EXIT trap covers every exit between staging and the
    `transfer-ok` record: a stream failure, a failed or malformed digest read, a mismatch, a signal. It keeps the step
    lock's release. If the removal itself fails, the step says so and points to the new `cleanup-target` step, which
    refuses once `transfer-ok` exists;
  - `helper-up` needs `precheck` and `pre-down`'s records.
- `podcheck.py`: `claims` names each other pod and its phase.

`test_inflation.py` covers the new inflation on a synthetic database: a needle past 64 MiB, across an 8 MiB boundary, at
the very end, absent, and in a value that is not zlib. Run it in a `python:3.12` container with
`python -I scripts/specpulse-clone/test_inflation.py scripts/specpulse-clone`.

`test_transfer.sh` runs the `transfer` step against a fake `kubectl` (36 checks; same container,
`bash scripts/specpulse-clone/test_transfer.sh scripts/specpulse-clone`). It covers:
- four failure points, each one: the target copy removed, no `transfer-ok`, the lock released, the source copy kept for
  `cleanup-source`;
- a failed removal: reported, with `cleanup-target`;
- success;
- `cleanup-target`'s guard.

Two mutants each fail it: one without the cleanup trap, and one whose trap drops the lock release.

## After (app up)

| Step | Result |
|---|---|
| `wait-up` | exactly one new pod, 2/2 ready, `web` 0 restarts, d1c8efb8 (started 00:56:46Z) |
| `postcheck` | 23 runs, 11,453 requirements; the founder as admin; no secrets, lease or parks; the scheduler ticked since start with the schedule off; integrity ok; LAN `/login` 200; no tick/poll failure lines in the web log |
| `cleanup` | staged, work and smoke copies removed; `before/`, `manifest.json`, `state.json` and `smoke-ok` kept |

## State left, and what is the owner's

- The workspace now holds the clone. Its only member is the founder, the owner, as admin.
- **Analyses stay off:** no GitHub token, no seat, and the schedule is empty. Turning them on is the owner's decision.
- The git mirrors were not copied. Pages build links only, and the first run re-clones them.
- `/data/.clone-20261214T215130Z/before/app.db` is the workspace's original, empty database.
  - A rollback is no longer automatic, because the app has opened the clone since. `rollback` refuses, by design. Restoring the original would discard what was done since: an owner decision.
  - Delete the stage after the owner has signed in and looked. Delete `/data/.pre-roll-20261214-d1c8efb8` too: it is #2375's restore point, from before the roll.
- The source is untouched and still serving. Whether to retire or keep it is the owner's decision.

## Lessons

- **A plain `mode=ro` open of a WAL database creates `-wal` and `-shm`.** It does so even right after `wal_checkpoint(TRUNCATE)`, and a read-only connection does not remove them on close. Open a checkpointed offline file `immutable=1`.
- **FastAPI keeps included routers as `_IncludedRouter` entries without a `path`.** A route walk over `app.routes` must descend into them.
- **On an `fsGroup` volume, new directories inherit setgid.** A private-directory check must compare `S_IMODE & 0o777`.
- **Two bash traps under `set -e`:**
  - `read` of a record written without a trailing newline returns 1;
  - a function whose `die` is an `exit` ends a polling loop on the first failed probe, so run the probe in a subshell.
- **Every online check moved before the window** (`precheck`), so no check could burn downtime.
