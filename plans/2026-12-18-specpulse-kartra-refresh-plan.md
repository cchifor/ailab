# 2026-12-18: refresh the kartra.com workspace from the standalone (runs 24 to 29)

The owner, 2026-12-18 14:44Z: "migrate latests runs data from specpulse.chifor.me to specpulse.ai and release the
latest specpulse version (the one that runs in specpulse.chifor.me) to specpulse.ai."

The release is ailab#2465 (the hosted image to 85cf3cb1, specpulse 51db230b, migrations to 0028; restore point
`/data/.pre-roll-20261218-85cf3cb1/`). This plan is the data half. It re-runs the reviewed clone
(`plans/2026-12-14-specpulse-standalone-clone-plan.md`; record `docs/runbooks/specpulse-standalone-clone-20261214.md`)
with a new STAMP, once both sides are on 0028. Only the deltas are written here. Everything not named here is unchanged:
the step order, the locks, the stage layout, scan, transfer, install, rollback and cleanup.

## What is different from 2026-12-14

The workspace is no longer untouched. Since the first clone it holds the hosted's own state:

- 10 more members (users 2 to 11, viewers);
- the analyses state from 12-15:
  - the stored `github_token`, under the gateway's workspace key;
  - the schedule `0 6 * * 0`;
  - `seats.toml` and `router-key` in the workspace directory;
- after #2465, the 0026 to 0028 rows its own migration derives.

The source (the standalone, schema 0028, runs 1 to 29) has its own bindings that must not reach the hosted:

- a guided router connection and a model account, with that account's secret;
- connection audit rows;
- judgement seat `router-api`;
- `page_access`.

## Read-only finding (14:53Z): no hosted user content to lose

I compared three databases, table by table, row by row:

- H, the workspace now;
- S, the standalone now;
- B, the workspace's restore point `.pre-roll-20261215-8f9983e2`, taken 07:28Z on 12-15, about 9 h after the first
  install.

Every differing data row is the source's newer version (B equals H):

| Table | Source's newer rows |
|---|---|
| `ci_cases` | 63,730 |
| `ci_newest` | 17,382 |
| `ci_report_entries` | 132 |
| `ci_ingest` | 1 |
| `requirement_holds` | 27 (released) |

The hosted's own writes are only in `users`, `secrets`, `secret_generation`, `settings`, `scheduler_state` and
`schema_migrations`. In `settings` only `schedule_cron` changed. In `schema_migrations` only `applied_at` changed.
So there is no stop for the owner. The check is now part of the tooling, online in precheck and offline in sanitize.
It refuses on any hosted write the refresh would drop.

### The three-way check, as built (after codex round 1)

- **One schema for all three.** B is at 0022. precheck copies it into the stage (`base.db`) and migrates the copy with
  the app's own `migrate` and the hosted's post-migration `initialize`. sanitize reuses that copy, checked by digest.
  So an edit confined to a column added since 0022 is still seen.
- **Keyed tables:** per primary key, and B's keys that the workspace deleted while the source still has them.
  **Tables without a primary key:** multisets of whole rows, since VACUUM may renumber rowids.
- **Settings, field by field** (`settings_writes`, on the effective settings). Each `settings` row is in
  `HOSTED_OWNED_OK`, but a field the workspace changed since B is refused. That holds when the new value is not the
  source's, the field is outside the judgement class, and it is not one of the two carried operational fields.
- **Spend** (`spend_writes`): every workspace `api_spend` and `token_spend` row must belong to a call the source has.
- **The window B cannot see.** B was taken at 07:28Z on 12-15, and the first clone's app was up from 00:56Z. Writes in
  between are in B, so they are checked two ways:
  - a row equal to B's, but carrying a timestamp after the first clone's snapshot (21:51:30Z on 12-14), counts as the
    hosted's;
  - B must still hold the first clone's recorded counts: 23 runs, 11,453 requirements and 313,580 CI cases.

  - (codex round 2) a source row that neither the workspace nor B has is counted as a deletion when all its timestamps
    predate that snapshot. Two kinds of row are excluded: a row that references a run after the first clone's last
    (23), and a `requirement_versions` row that none of runs 1 to 23 used. Commit times are timestamps too. Without
    these two exclusions the real data showed 2,917 rows from runs 24 to 29; with them it shows none;
  - (codex round 2) if B's own settings row of a class was saved in the window, every non-carried field of that class
    that differs from the source's is refused.

  An edit in that window that kept every timestamp and every count cannot be seen. Only the founder could sign in then:
  the next member arrived 12-15 11:58Z. No copy of the installed first clone is left to compare with.
- (codex round 2) The spend ledgers are not in `HOSTED_OWNED_OK`: a ledger row the workspace inserted, edited or
  deleted since B is refused, row for row. A row the workspace never touched follows the source, whose ledgers are kept
  (below).
- (codex round 2) precheck's logical scan also covers the source's password hashes and ciphertexts, outside `users` and
  the cleared tables.
- **Refused for the source:** a guided setup row, a monthly API limit or a token ceiling.
- **The source's names.** precheck scans the staged copy logically (stored or zlib-inflated values, overflow pages
  included) for the source's connection binding and account secret name. The scan skips only the tables that are
  cleared. sanitize keeps the physical byte check on the clone.

## The transformation (sanitize), as changed

The data is the source's, as before. What changes is what the clone takes from the workspace.

**Carried from the workspace:**

- `users`: all rows, as before.
- `secrets`: the stored rows byte for byte. The ciphertext stays under the gateway's key, so no re-apply is needed.
- `model_plugins` and `page_access`: the hosted's own rows. They are derived by its 0028 migration from its seat; its
  `page_access` is empty.
- the `judgement` settings row, whole. It is the class hash runs 24 to 29 were judged with (`08de8492865f`), seat
  `router`, and the approved epoch `8701d65fd496` stays the only one.
- operational `schedule_cron` and `contributors_visibility`. The other operational fields are the source's, so
  concurrency becomes 3 (the source's).

**Cleared (`SOURCE_ONLY`):** `secrets`, `seat_parks`, `run_lease` and `scheduler_state`, as before. New since 0026 to
0028: `workspace_connections`, `connection_audit`, `model_accounts` and `pending_route_removals`.

**Kept from the source:** the budget rows and the `api_spend` and `token_spend` ledgers. Migrations 0027 and 0028
derive them from `agent_calls`; the source's are a superset. Neither side has a limit (`limit_cents` and `ceiling`
NULL), and precheck refuses if the workspace has one.

**Refused:**

- the workspace has `workspace_setup`, `workspace_connections`, `model_accounts` or `pending_route_removals` rows;
- a source run request or `token_spend` row is bound to a model account (none are);
- a hosted write in a table outside `HOSTED_OWNED_OK`. That set is `users`, `secrets`, `secret_generation`,
  `scheduler_state`, `settings`, `schema_migrations`, `model_plugins`, `page_access`, `api_budget` and
  `token_budget`. The spend ledgers are not in it (codex round 2).

**The gone-check:** it now also covers the source's guided connection binding and its account's secret name, besides
the password hashes and the secrets' ciphertext. It excludes names that are carried.

**smoke** renders a byte copy of the clone. The copy has the carried secrets removed, because the helper's random
root cannot decrypt them. The scheduler tick must be `idle` and record the carried cron; it must fire nothing.

**invariants and postcheck** compare against the manifest: the secrets equal the carried names, and the schedule
equals the carried one. `run.sh postcheck` adds:

- `python -m specpulse.hosted secret-check`: `github_token` readable under the real key;
- the workspace seat probe: `probe router: passed`.

## A tooling fix found by the rehearsal

On 0028, SQLite 3.40.1 cannot run `VACUUM INTO` from a read-only connection. It fails with `table vacuum_db.token_spend
has 14 columns but 15 values were supplied` (`token_spend` has a STORED generated column). From a read-write
connection it works.

- `snapshot` now copies through SQLite's online backup API, from the same `mode=ro` connection. This is the method of
  the app's own `specpulse backup`, which the standalone's backup job runs. It copies in 512 MiB steps. A write by the
  app between steps restarts the copy, so the result is consistent. Between steps the copy is bounded by free space,
  the source WAL, the deadline and 5 restarts, and a stopped copy is removed. A restart is any copying step that does
  not lower the remaining page count; busy retries are not counted.
- The source gate treats `cancelled` and `lost` jobs as terminal. They are outside the app's own open set (the
  `jobs_active` index). The source has 2 `cancelled` jobs from run 27.
- `smoke` copies the sanitized file with a plain byte copy.
- `sanitize` keeps `VACUUM INTO` on its own read-write work copy.
- The hosted runbook's restore point already uses a read-write connection.

## Order

1. #2465 merged and verified (the roll check).
2. Online, app up: `check` (now includes `base`, BASE is intact), `snapshot` (standalone quiet: no run, lease,
   request or held token reservation), `scan`, `transfer`, then `precheck`, which prints the three-way report and the
   settings fields that change.
3. READY report to the operator; wait for GO.
4. The window, as on 12-14:
   1. `pre-down`, immediately before PR A is merged (it records the old pod);
   2. PR A (replicas 0) → `wait-down` → `helper-up` → `sanitize` → `smoke` → `install` → `helper-down`;
   3. PR B (replicas 1) → `wait-up` → `postcheck`. postcheck now includes `secret-check` and the seat probe;
   4. then `cleanup`, which also removes `base.db`.
5. A record PR.

The rollback: `rollback` while the workspace is still exactly the installed clone (before the app reopens it). Once the
app has opened the clone, a restore of `before/app.db` would drop whatever was written since. It is then an owner
decision: another window, and the current database kept beside it.

## Tests

- A synthetic rehearsal in the real image (85cf3cb1, no network). Its BASE and the source's starting point are made
  at schema 0022 in the first clone's image (d1c8efb8). The workspace and the source are migrated to 0028 in 85cf3cb1,
  as in production, and BASE is left at 0022. The rehearsal runs `snapshot` beside a live WAL connection, then `base`,
  `precheck`, `sanitize`, `smoke`, `install`, a scheduler tick, `postcheck`, `rollback` (refuses) and `cleanup`.
- Content checks:
  - runs are the source's (one dropped, two new, one changed);
  - users, secrets (byte for byte), judgement, `model_plugins` and `page_access` are the workspace's;
  - the schedule is carried and concurrency is the source's;
  - the source bindings are cleared;
  - no account name, binding or password hash is left in the file.
- Negative cases, each refused:
  - a hosted run request;
  - a hosted edit of a run;
  - a row written in the window before BASE;
  - a hosted connection;
  - a hosted API limit;
  - a source run request bound to an account;
  - a hosted edit confined to a column added since 0022 (`validation_requests.include_suggestions`);
  - a hosted edit of a setting that is not carried (operational concurrency);
  - a row deleted in the window without a timestamp (the first-clone counts);
  - a source guided setup row;
  - the snapshot under concurrent writes (the restart bound);
  - a zero deadline.
- `test_inflation.py` and `test_transfer.sh` still pass.
