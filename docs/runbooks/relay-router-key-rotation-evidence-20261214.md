# Relay Router-key rotation in production: evidence, 2026-12-14

Result: **PASS.** An ordinary, scheduled Router-key rotation happened twice in production on one running agent, and a
model turn used a rotated key. This is an ACCELERATED rotation: the Router trust's `maxLifetimeSeconds` was lowered
from 86400 to 1500 for this one window, so the rotation came after about 14 minutes instead of about 13 hours. Nothing
else in the trust changed, and 86400 was back 42 minutes after the lowering merged.

Plan: [plans/2026-12-14-relay-router-key-rotation-evidence-plan.md](../../plans/2026-12-14-relay-router-key-rotation-evidence-plan.md)
(Codex rounds 1 and 2, Fable). PRs: #2360 (lower to 1500, plus the permanent runbook fixes) and #2363 (restore 86400).
All times are UTC. Ids and times only: no key material, tokens or terminal output.

## Deployed versions

| Component | Version |
|---|---|
| Relay hub | relay-0.22.3 (`bb0828ee`) for the whole window; v0.23.0 rolled only after the restore (#2362, 14:13) |
| Cluster `ailab-k8s-4` runtime | v0.22.1 (`8b795331`), `routerKeyRotation: 1`, 5/5 slots free |
| Router | `registry.chifor.me/llm-router/router@sha256:376f2281…`, `/app/SOURCE_COMMIT` `6934f6784baf7eec70ec4dc1c8b1a77bc25a3891`, 57/57 plugins active, `relay-keys` active |
| Trust baseline | `llm-router/llm-router-relay-trust` `trust.json` sha256 `92e921b310e85d98…`, 859 bytes, `maxLifetimeSeconds` 86400, `maxKeys` 48 |

## Timeline

| Time | Event |
|---|---|
| 13:24-13:30 | Preconditions, all passed (below). |
| 13:27:16 | Freeze notice to the dev workers. |
| 13:27:56 | #2360 merged (`d9d3905f`). The owner's check-in was due by 14:58, and the 2 h deadline was 15:28. |
| about 13:29 | PR B #2363 opened from main as the exact revert of #2360's two value changes, held with `no-automerge`. |
| 13:29:47 | The Secret reads 1500: sha256 `18a65342890c281b…`, 858 bytes (ExternalSecret refreshed 13:29:41). |
| 13:30:25 | Projection gate: the in-pod `trust.json` shows `nlink` 0 with the old bytes (`92e921b3…`). |
| 13:30:44 | The inventory, repeated: zero (below). |
| 13:30:57 | Router restart 1: in-container SIGTERM to PID 1 (`node dist/apps/router/main.js`). Drained in 20243 ms; one request ended with SHUTDOWN. |
| 13:31:19 | Router Ready. Same pod UID `2a71bbae…`, restarts 1. In-pod sha256 `18a65342…` with `nlink` 1. `/ready` 200; 57/57 plugins active. Since 13:30:30: 22 complete, 2 open, no interrupted rows. |
| 13:34:19 | Hub `router_key_budgets`: 48 / **1500**, read after the Router was Ready. |
| 13:35:00 | Window opened (`relay-e2e-window.py open --expect-release relay-0.22.3 --cluster ailab-k8s-4 --no-agent`); Lease until 14:19:59. |
| 13:36:19.001 | Generation 1 confirmed: **R** = +1 min 19 s (limit +8 min). |
| 13:37:45.008 | PONG 1 sent by dev-worker-4: answered in 2 s, `v0201validate-k4` 20/20. |
| about 13:52:40 | Early `rotationcheck` (dev-worker-4, read-only): PASS. |
| 13:50:05.032 | **Generation 2 created: the first rotation.** |
| 14:01:19.826 | Generation 1 revoked (it expired at 14:01:18.982). |
| 14:03:18.609 | PONG 2 sent: answered in 2 s, 20/20. |
| 14:03:26 | Final `rotationcheck`: PASS, exit 0, `readGaps` 0. |
| 14:03:51.762 | **Generation 3 created: the second rotation.** |
| 14:04:41 | `close` started (limit +38 min, 14:13); it finished rc 0 at 14:05:19. Revoke 200; all three generations revoked at 14:04:48. |
| 14:06:00 | #2363 merged (`c28c6588`). |
| 14:07:40 | The Secret reads 86400: sha256 `92e921b310e85d98…`, 859 bytes, **the exact baseline**. |
| 14:07:56 | Projection gate: `nlink` 0, with the running bytes still `18a65342…`. |
| 14:08:17 | Router restart 2: drained in 20239 ms; two requests ended with SHUTDOWN. |
| 14:08:38 | Router Ready. Same UID, restarts 2. In-pod sha256 `92e921b3…` with `nlink` 1. 57/57 plugins active, `/ready` 200. |
| 14:09:19 | Hub `router_key_budgets`: 48 / **86400**, read after the Router was Ready. |
| 14:10 | Cleanup verified; freeze lifted. |

## Preconditions (13:24-13:30)

- **Router:** the pin is as above, restarts 0. The in-pod trust equals the Secret (`92e921b3…`, `nlink` 1).
- **Router managed keys:** `GET /admin/v1/keys` shows 17 keys with source `relay`, **0 live**.
- **Hub ledger** (read-only transaction):
  - `cluster_router_keys` live 0 (15 revoked);
  - `router_credential_consumers` active 0;
  - `worker_leases` live 0;
  - `rotation_paused` = f;
  - the ceiling 48 / 86400.
  - The 9 `running` start jobs, 4 unexpired grants and 6 workers not removed are older rows whose grants and leases expired by 2026-12-12; none can mint.
- **Window:**
  - no Lease;
  - 0 memberships and 0 sessions on both accounts;
  - no agents left;
  - reaper last success 13:22:06.
- **Principal format:** the Router records requests as `key:<key_id>`, the same `key_<32 hex>` id the hub ledger stores. Checked on 50 recent records, and confirmed below by both PONG correlations.

## The agent

| Field | Value |
|---|---|
| Name | `pw-web-s01` |
| Slot | `relay-cc741145-s01` |
| Start job | `99733f36-5ab3-4a3c-b7ad-a18de4ba88ca` |
| Worker | `15fba92e-d6c0-408d-ae4e-13aeb5438991` |
| Grant | `0e1d76b8-c053-4a60-8a24-0db4b890f99d` |
| Runtime pod | `relay-d34d3bf6-193f-4c52-8019-3975aac20db0-g1` on `relay-worker-1`; UID `1177497a-9f2f-44ec-bdc1-4fe819f387f8` |

The runtime pod's restarts stayed at 0/0 (harness/supervisor) through all three generations.

## Evidence rows (`cluster_router_keys`, grant `0e1d76b8`)

| Gen | Row id | Key | Created | Confirmed | Expires | Predecessor | `request_operation_id` | After predecessor |
|---|---|---|---|---|---|---|---|---|
| 1 | `95259288-7f56-4675-8aa9-dc041e7ccbd8` | `key_d3eb3b93…` | 13:36:18.961 | 13:36:19.001 | 14:01:18.982 (life 1500.0 s) | NULL (redemption) | NULL | — |
| 2 | `0a57cf06-f9c9-428e-adc1-deb366afbdab` | `key_3736902b…` | 13:50:05.032 | 13:50:05.905 | 14:15:05.047 | gen 1 | `d981cfb2-d499-4df7-bfc4-bd92a2f074e5` | 826.1 s |
| 3 | `622b6bb5-e785-49ba-8361-3f8b3f03aaa1` | `key_ef61998d…` | 14:03:51.762 | 14:03:53.874 | 14:28:51.818 | gen 2 | `00eac1a7-04c4-443d-91ba-b9db491d5f50` | 826.7 s |

How generations 2 and 3 meet the plan's evidence rule:
- `predecessor_id` equals the predecessor's row id, and `request_operation_id` is set.
- `created_at` is at least the predecessor's `created_at` + 825 s - 5 s: 826.1 s and 826.7 s. So each is a scheduled rotation, not a recovery, which would skip the due check.
- Each was confirmed while the execution lease was live. Gen 2's confirm is covered by the renewals of 13:45:54 and 13:48:24, and gen 3's by two renewals.
- `refusal_code` is NULL and `attempts` 0.
- Each `key_id` is distinct from its predecessor's.
- Each predecessor retired after its successor. Gen 1 went `retiring` with `retire_after` 14:05:05.905 and was revoked 1 s after it expired. Gen 2 went `retiring` with `retire_after` 14:18:53.875.
- **Exactly one successor per held key.** Grouped by `predecessor_id`: NULL 1, gen 1 → 1, gen 2 → 1. A recovery needs a held key with two successors, so recovery is excluded.
- Exactly one redemption row (NULL predecessor) for the grant. Three generations is within the plan's limit of three.
- **Supervisor log** of the runtime pod (allowlisted fields only), in order:
  1. `router-key-rotated` (generation 2, `key_3736902b…`), then `router-key-confirmed` (`key_3736902b…`);
  2. `router-key-rotated` (generation 3, `key_ef61998d…`), then `router-key-confirmed` (`key_ef61998d…`).

  There is no `router-key-retry` at all. The other events are `redeemed`, `published`, `native-started` and the execution lease's `renewed`/`published` pairs.

## Successor use (Router request records)

| Turn | Sent | Router record | Principal | Outcome |
|---|---|---|---|---|
| PONG 1 | 13:37:45.008 | `52e4a7da-3ab6-4e61-950f-bd2248cbea2f`, started 13:37:45.218 | `key:` + gen 1's `key_id` | complete (`canary-pi-qwen`) |
| PONG 2 | 14:03:18.609 | `4f2b693a-a7dc-4b3c-91ec-0b88f13bf874`, started 14:03:18.721 | `key:` + **gen 2's** `key_id` | complete (`canary-pi-qwen`) |

Each key has exactly these records and gen 3's key has none: PONG 2 ran 33 s before gen 3 was minted. PONG 2 came after
gen 1's expiry and ran on the rotated key, so the agent's model traffic continued across a rotation. dev-worker-4's
`rotationcheck.cjs` (sha256 `7de127b78989fdc7a9062b24c4543b80bd62e6f9778eeeba6e40efcccbe2bf64`) passed twice as
supporting evidence. Its logs are in dev-worker-4's archive (`dw4-k8s/rotation-window-*.log`).

## Restore and cleanup (14:06-14:10)

- **Secret:** byte-identical to the baseline (`92e921b3…`, 859 bytes).
- **Router:** the in-pod digest matches with `nlink` 1 after restart 2. 57/57 plugins active, `/ready` 200, `GET /admin/v1/keys` 20 Relay-sourced keys with 0 live.
- **Hub:** read 86400 at 14:09:19, after the Router was Ready.
- **Ledger:**
  - `cluster_router_keys` live 0 (18 revoked);
  - `router_credential_consumers` active 0;
  - `worker_leases` live 0.
  - The start-job and unexpired-grant counters each went up by one: this window's job and grant, on a worker that is now removed. The count of workers not removed is unchanged at 6.
- **Window:**
  - no Lease;
  - 0 memberships and 0 sessions on both accounts;
  - no agents left;
  - reaper 14:07:06;
  - the slot namespace has no pods.

## Deviations from the plan

- **Poll timing.** The read-only poll ran every 60 s from 13:37 rather than from R + 13 min. It is harmless: read-only, and scoped to the grant.
- **Router inventory method.** The Router's managed-key inventory used its admin list (`GET /admin/v1/keys`, keys with source `relay`), not a Relay management `list` call. Both read the same Router state.
- **Merge type.** #2360 and #2363 were plain merges through the owner-merge tool, not squash merges. #2363 was still the exact revert: on both paths, `git diff d9d3905f^1` is empty.
- **The extra turn.** PONG 2 was the planned deliberate turn beyond the window runbook's single-PONG budget.
- **Generation 3.** It appeared at 14:03:51, as the timing predicted (gen 2 created + 825 s), and before `close`. It met the evidence rule against generation 2.
- **Principal format.** It was first checked on the format of 50 recent records rather than one named request. The two PONG correlations above then confirmed it directly.

## What this does not show

- A rotation at the production 86400 ceiling.
- A rotation across a hub restart, or on the v0.23.0 runtime.
- A recovery. It was excluded here, not exercised.
