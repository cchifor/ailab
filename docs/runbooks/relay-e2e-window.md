# The Relay e2e validation window

dev-worker-4 validates Relay releases on production with Playwright. Its viewer login
(`keycloak.md`, "The viewer automation account") can watch but not act. Some flows need more: a
running agent to open, a terminal to take control of, and a prompt to type. This window provides
them, bounded in time, without leaving an admin credential anywhere a worker agent can read it.

Decided 2026-12-10 after an independent review by Codex and Fable. Both rejected a standing ADMIN
login seeded to dev-worker-4. Relay is single-tenant, so an admin there administers the whole
estate: key approval and reveal, Router credentials, pairing, installations.

## The two accounts

Neither account holds a Relay membership at rest. The reaper below enforces that every 5 minutes.

| Account | Relay role, in a window only | Password | Used by |
|---|---|---|---|
| `relay-e2e-admin@ailab.invalid` | admin | OpenBao `af/relay/e2e-admin-oidc` (no dev-worker policy reaches it) | `scripts/relay-e2e-window.py` only, through `scripts/relay-e2e-call.py` in a pinned container |
| `relay-e2e-tester@ailab.invalid` | operator | `dev-worker-4.json` in `devworker-seeds.sops.yaml` (`relay_tester_user`, `relay_tester_password`) | dev-worker-4's Playwright, via `cred exec` |

**Why the admin adds the agent, not the tester.** Add agent records the person who adds it as the
grant's approver (`cluster_start_jobs.approved_by`, and `approveGrant`). Relay re-checks that
approver's CURRENT membership at four points: admission, start, runtime grant authority, and the
inference budget. It requires the role to be exactly `admin` (`server/workers/grants/membership.ts`).
So whoever adds the agent must stay admin until it is removed. A JIT call that revoked right after
the 202, as relay-operator does, would break the agent with `approver_invalid`. relay-operator itself
must never approve grants.

**What operator can do.** The tester can see the agent, open its terminal, Take control
(`/api/agent-sessions/:id/control` is operator) and type. It cannot add, stop or remove an agent, and
cannot approve anything or reveal a key. Playwright therefore does not click Add, Stop or Remove.
That costs no coverage: none of the release's fixes are in those buttons.

## Running a window

The workstation runs it on dev-worker-4's request over the bus, after the release has rolled.

```sh
# tell dev-worker-4 first: "window opening; sign in, Add happens ~2 min later"
python scripts/relay-e2e-window.py open --expect-release relay-0.20.1 [--cluster ailab-k8s-2|ailab-k8s-1] \
    [--minutes 45] [--add-delay-s 120]
#   -> JSON: window id, deadline, the tester's role (operator), the job (workerId, state running)
python scripts/relay-e2e-window.py close        # on dev-worker-4's "done", or at the latest at the deadline
python scripts/relay-e2e-window.py status       # any time
```

**open** refuses (rc 2) before granting anything unless all of these hold:
- the Deployment's `chifor.me/release` starts with `--expect-release`, and the rollout has finished;
- the cluster (`--cluster`, default ailab-k8s-2) is active, not paused, and has a free agent slot. Agent
  slots are the definition's `s01`..`s04`; `s00` is the canary slot. Every live agent holds one, including
  a failed start that was never removed;
- no agent added by an earlier window is still live;
- the reaper's function exists and the reaper CronJob succeeded within 15 minutes.

It then takes the fenced Lease `relay-e2e-window` until the deadline, at most 45 minutes, with no
extensions. Then, in order:
1. it clears any orphan role;
2. it makes relay-e2e-admin admin;
3. it makes the tester operator, then waits `--add-delay-s` (default 120 s) while dev-worker-4 signs in
   and opens the Fleet page, so it sees the row go from Starting to Running;
4. it adds `pw-validate-1` on the cluster in channel `workspace`, then waits up to 7 minutes for its
   job to reach `running`.

On any failure after the Lease, it runs `close` itself.

The two clusters, the channel and the agent name are pinned in `relay-e2e-call.py`. Changing them is
a reviewed change.

**A full cluster is not the window's to fix.** On 2026-12-10, ailab-k8s-2's four slots held the owner's
`researcher-1..4`. Stopping one of them to make room is the owner's decision. Otherwise use a cluster
that runs the release's runtime and has a free slot.

**close** may run at any time later, including after a crash. Every step runs even if an earlier one
fails:
1. It adopts the window's Lease, or takes a free one.
2. It revokes the tester (memberships and sessions, so dev-worker-4's browser session dies with it).
3. It revokes and removes, by ID, every live agent whose start job was added by relay-e2e-admin
   (`cluster_start_jobs.actor_id`; never by name). Removal deletes the workspace. It waits for
   `deletedAt`.
4. It revokes relay-e2e-admin last.
5. It ends both accounts' Keycloak SSO sessions and releases the Lease.

Exit codes: 3 means a revoke was not confirmed; run `revoke` (no Lease check) NOW. 1 means a step
failed; run `close` again.

**Spend.** The flow makes one model turn ("PONG") through the agent's Router key. Cluster Router keys
have no token cap, so keep the prompt to one turn. Report anything beyond that.

**The end-of-session warning is not part of the window.** It needs an agent near the end of its
lifetime. dev-worker-4 can observe it with its viewer login on agents that end naturally: the owner's
`researcher-2..4` end around 2026-12-11 19:18Z, and the warning shows 60 and 10 minutes before that.
A short-lifetime template would be an admin change to production, so do not add one for this.

## The reaper (the backstop)

If the workstation dies inside a window, both roles would stand. CronJob `relay/relay-e2e-reaper`
(`operator-reaper/e2e-reaper.yaml`) runs every 5 minutes, 2 minutes after relay-operator-reaper. It
copies `relay-operator-reaper.md` in full:
- the same `lease.py`, with `REAPER_LEASE=relay-e2e-window`;
- the same fence, and the same database role and Secret.

Its function, `ops.relay_e2e_reap(fence)` in `setup.sql`, deletes the two accounts' sessions and
memberships and nothing else. Their subjects are literals there.

It takes the Lease only when no live window holds it, so it never revokes inside a window. Outside a
window it enforces "no membership at rest". After a crash, the agent loses its authority once the
admin is reaped (`approver_invalid`); its row and workspace remain until the next `close`.

Alerts: `RelayE2eReaperStale` and `RelayE2eReaperFailing` (`operator-reaper/alerts.yaml`). Re-run
`python scripts/relay-operator-reaper-setup.py` after any change to `setup.sql`, and after any
relay-postgres restore. It now expects both readbacks.

## Provisioning and rotation

Done 2026-12-10. Keycloak user ids: admin `5690197d-9bee-48aa-8ca3-a6c8e526bca1`, tester
`a5ec54fd-e714-4ebb-a239-719534e11775`. They are pinned in `setup.sql`.

```sh
python scripts/relay-e2e-window.py provision-admin [--rotate]    # Keycloak user + password in OpenBao
python scripts/relay-e2e-window.py provision-tester              # Keycloak user; refuses an existing name
EDITOR="python scripts/relay-e2e-window.py shim" sops edit \
  kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml   # tester password: seed first, then Keycloak
```

Sign-up on the realm is open, so `provision-*` never adopts an existing username.

The tester shim has the same contract as the viewer's: a Keycloak refusal makes sops discard the
buffer. The new password reaches dev-worker-4 once the PR merges and the `openbao-devworker-provision`
Job applies the seed.

A NEW Keycloak user, for example after a realm restore, has a new id. Update both literals in
`setup.sql`, then re-run the setup script.

**Retire:** `close`, then delete both Keycloak users, the OpenBao path and the two seed fields.
Removing a seed field also needs the live KV field deleted; seed-wins never removes one
(`openbao-dev-workers.md`). Then remove `e2e-reaper.yaml`, the function and the alerts.
