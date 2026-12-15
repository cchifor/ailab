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
python scripts/relay-e2e-window.py open --expect-release relay-0.20.1 [--cluster ailab-k8s-3|ailab-k8s-2|ailab-k8s-1] \
    [--minutes 45] [--add-delay-s 120]
#   -> JSON: window id, deadline, the tester's role (operator), the job (workerId, state running)
python scripts/relay-e2e-window.py close        # on dev-worker-4's "done", or at the latest at the deadline
python scripts/relay-e2e-window.py status       # any time
```

**open** refuses (rc 2) before granting anything unless all of these hold:
- both Keycloak accounts are the pinned ids (`ADMIN_UID`, `TESTER_UID` in the script), and
  `ops.relay_e2e_reap` names both of them. A recreated account would otherwise get roles the reaper
  cannot remove;
- the reaper CronJob succeeded within the last 15 minutes;
- the Deployment's `chifor.me/release` starts with `--expect-release`, and the rollout has finished;
- the cluster (`--cluster`, default ailab-k8s-3) is active, not paused, ready, and has a free agent slot.
  This check is best effort; Relay's own admission also counts physical and storage reservations, and
  refuses cleanly. Agent slots are the definition's `s01`..`s04`; `s00` is the canary slot. Every agent
  that is not fully deleted holds one: a failed start that was never removed, or a pending teardown;
- no agent added by an earlier window is short of fully deleted;
- both accounts are at 0 memberships and 0 sessions.

It then takes the fenced Lease `relay-e2e-window` until the deadline, at most 45 minutes, with no
extensions. Its holder name, `window-<hex>-<hard end>`, carries the window's hard end: the deadline plus
15 minutes for cleanup. Before each step it re-checks that it still holds the Lease. Then, in order:
1. it makes relay-e2e-admin admin;
2. it makes the tester operator, then waits `--add-delay-s` (default 120 s) while dev-worker-4 signs in
   and opens the Fleet page, so it sees the row go from Starting to Running;
3. it adds `pw-validate-1` on the cluster in channel `workspace`, then waits up to 7 minutes for its
   job to reach `running`.

On any failure after the Lease, it runs `close` itself.

The clusters, the channel and the agent name are pinned in `relay-e2e-call.py` (and the clusters again
in `relay-e2e-window.py`). Changing them is a reviewed change. ailab-k8s-3 (`bb258def`) was added on
2026-12-11: paired on v0.20.1, it is the first environment whose frozen runtime has the inference fix
(relay #890). It is the default `--cluster`. A window on ailab-k8s-1 or -2 still opens, but its agent answers
every model turn 503 `worker_inference_unavailable` until that environment is re-paired. When a newer pairing
replaces k8s-3, pin it and move `DEFAULT_CLUSTER` in the same reviewed change.

**A full cluster is not the window's to fix.** On 2026-12-10, ailab-k8s-2's four slots held the owner's
`researcher-1..4`. Stopping one of them to make room is the owner's decision. Otherwise use a cluster
that runs the release's runtime and has a free slot.

**close** may run at any time later, including after a crash. It takes the Lease under its own holder,
`close-<hex>-<end>`:
- From an open window it takes over, but never past that window's hard end, however often `close` runs.
- From a free or expired Lease it holds it for at most 15 minutes.
- It refuses (rc 7) while another close or the reaper holds the Lease. Run it again.
- It also refuses once a window's hard end is less than a minute away. The reaper then revokes both
  accounts within 5 minutes of the Lease expiring; run `close` after that to finish the agents.

Every step runs even if an earlier one fails. Each step first re-checks that this close still holds the
Lease; once it does not, the holder that took it over owns the roles. The steps:
1. It revokes the tester (memberships and sessions, so dev-worker-4's browser session dies with it).
2. It finds every agent whose start job relay-e2e-admin added (`cluster_start_jobs.actor_id`; never by
   name) and that is not fully deleted.
   - An agent whose removal is not queued yet gets `revoke`, by ID: the grant is withdrawn, then the
     agent is removed and its workspace deleted.
   - Then it waits up to 5 minutes until the database shows each agent fully deleted. That is Relay's
     own "deleted": no operation in state `unknown`, and either a succeeded stop/destroy or a destroyed
     environment. `removed_at` is only set when removal is queued, and the agent list API is capped at
     200 rows, so neither proves deletion.
3. It revokes relay-e2e-admin last.
4. It ends both accounts' Keycloak SSO sessions and releases the Lease.

Every revoke works from the pinned subjects, so it needs neither Keycloak nor OpenBao. `revoke` (no
Lease check) needs only kubectl.

**The bound.** A role can stand for at most the window's hard end (deadline + 15 minutes), plus the
reaper's period (5 minutes) and its 3-minute hold. A close after a crash can re-grant admin, to remove the
agents, for at most 15 minutes plus the same reaper margin.

Exit codes:
- 3: a revoke was not confirmed. Run `revoke` NOW.
- 7: the Lease is not this run's. Retry later; the holder or the reaper finishes.
- 1: a step failed, for example agents not yet fully deleted. Run `close` again.

**Spend.** The flow makes one model turn ("PONG") through the agent's Router key. Cluster Router keys
have no token cap, so keep the prompt to one turn. Report anything beyond that.

**The end-of-session warning is not part of the window.** It needs an agent near the end of its
lifetime. dev-worker-4 can observe it with its viewer login on agents that end naturally: the owner's
`researcher-2..4` end around 2026-12-11 19:18Z, and the warning shows 60 and 10 minutes before that.
A short-lifetime template would be an admin change to production, so do not add one for this.

## Revise an environment (release migration)

An environment keeps the release it was paired on (its frozen runtime). Relay v0.22 can migrate it to the
hub's release file without re-pairing: an admin-approved definition revision, a "revise". The window's
admin does it, never the owner's browser and never relay-operator (relay-operator must not approve anything).

```sh
python scripts/relay-e2e-window.py open --expect-release relay-0.22.1 --cluster ailab-k8s-4 --no-agent
python scripts/relay-e2e-window.py revise ailab-k8s-4 --expect-version 0.22.1 --preview-only   # reads, writes nothing
python scripts/relay-e2e-window.py revise ailab-k8s-4 --expect-version 0.22.1                  # preview, then approve
# then, where the environment's tool state lives, with a tool >= the preview's minClusterTool:
relay-connector cluster verify --apply
```

Wait until the environment shows the new revision applied and checked; it admits nothing until then. Only
after that, `add --slot N` agents (or `close`).

- `revise` works only while a window holds the Lease, like `slot` and `add`. `--release` is `current`
  (the hub's release file; the default), `keep` (the environment's own release, with `--max-lifetime-s`) or
  `applied` (revert an unapplied revision).
- The call tool GETs the preview and refuses, sending nothing (rc 1), if it lists any blocking refusal, if
  the target's agent and runtime role versions are not `v<--expect-version>`, or if a digest is missing.
  Otherwise it POSTs exactly the preview's target and its four digests (release, input, output, pool). The hub
  recomputes under the environment lock and answers 409 `release_changed` or `digest_mismatch` if anything moved;
  run the preview again then.
- The operation id is a fresh uuid4 on every approval, as for slot edits.
- The output has the preview's safe fields only: the revision it creates, both sides' release digest,
  renderer, lifetime, per-role versions and image digests, the digests, `minClusterTool`, the kind, whether the
  network changes, the running agents, and the warnings and blocking refusals.
- The approval records relay-e2e-admin as the actor. Relay does not re-check a definition revision's approver
  afterwards (what it re-checks are grants, creation policies, delegations, management authorities, repository
  access and start jobs: the `isAdmin` callers in `server/workers/**`), so the admin may lose its role at
  `close` without affecting the revision. It is still never relay-operator.
- `close` does not undo a revise: it removes agents and resets only the slots the admin edited, through new
  definition revisions on whatever release the environment then holds.

## Stop an agent and continue it (B2 restore)

Relay v0.22 keeps an ended agent's saved work (its git repository and workspace archives) and lets a new agent
continue it. The window drives the three steps as the admin, never relay-operator and never the owner's browser:

```sh
python scripts/relay-e2e-window.py stop ailab-k8s-4 <worker-uuid>          # ends the agent, keeps its saved work
python scripts/relay-e2e-window.py saved-work ailab-k8s-4                  # what is kept, per source agent
python scripts/relay-e2e-window.py add ailab-k8s-4 --slot 2 --restore-from <worker-uuid>
```

- `stop` is the console's Agents > More > Stop: `POST /api/clusters/agents/<worker>/stop {operationId}`
  (Relay v0.22.2 `web/src/clusters/clusters-api.ts` `clusterAgentAction`, `server/workers/clusters/routes.ts`
  `/api/clusters/agents/:workerId/stop`, `lifecycle.ts` `clusterAgentAction` -> `workers.stop`). It deletes the
  Pod and bootstrap Secret and ends the lease, and removes neither the worker nor its saved work. It is NOT
  `revoke` (withdraws the grant, then removes the worker and deletes its workspace) and never `remove`; neither is
  reachable from the tools except `revoke-agent`, which `close` uses. The tool refuses, sending nothing, for a
  worker the pinned installation's agent list does not show. It then polls (`--wait-s`, default 300) until the
  agent is `terminated` or `deleted`, and prints its state, lease expiry, whether the lease is still live and
  the end reason; rc 1 if it is not ended in time. The operation id is derived from the window and the agent, so a
  retry replays the same Stop.
- `saved-work` is `GET /api/clusters/environments/<installation>/saved-work` (admin). Per source agent it prints
  the worker id, name, `running`, the repository's size and push times, and each session's state (`active` or
  `ended`) and times with its ready archives (id, reason, capture time, sizes). The hub lists only live
  repositories and `ready` archives, so the answer has no per-item state field beyond the session's. It never
  prints download links, tokens or file contents. The git bundle download is not reachable; one archive is,
  through `download-archive` (below).
- `add --restore-from <worker>` is the ordinary Add agent with `restoreFrom {workerId}` in the body (Relay's
  "Continue in a new agent"; the agent name stays the pinned `pw-web-sNN`). The source must have ended. The hub
  refuses with 409 `restore_source_running`, `restore_source_starting`, `restore_nothing_saved` or 404
  `restore_source_not_found`; the output then has `failureCode` and rc is 1, and nothing is retried: wait for the
  source to end (see `stop`) rather than repeating the call. Its operation id includes the source worker, so a
  continue never replays a plain `add` of the same slot.

## Download one agent archive (D0 stage 2 export)

Durable sessions D0 stage 2: an administrator exports one of a test agent's workspace captures, and dev-worker-4
restores it cold. Use this for that export only. Run it while a window is open, after `saved-work` has listed the
archive:

```sh
python scripts/relay-e2e-window.py saved-work ailab-k8s-4                    # pick the archive id (a periodic capture)
python scripts/relay-e2e-window.py download-archive ailab-k8s-4 <archive-id> --out <new file>
#   -> {"archiveId": ..., "bytes": ..., "sha256": ..., "outcome": "verified"}
```

**The archive is sensitive.** It holds the agent's whole workspace, so treat it like a secret:
- keep it at mode 0600. On a Windows workstation the mode bits do not control access, so keep FILE under your
  own profile;
- hand it over on the LAN only. Copy it into a 0700 directory on dev-worker-4
  (`ssh c4@192.168.0.11 install -d -m 700 d0-restore`, then `scp <file> c4@192.168.0.11:d0-restore/`), and
  check `sha256sum` there against the printed sha256;
- delete it on both machines once the restore is done.

What it does:
- **The hub endpoint.** `GET /api/clusters/agents/<worker>/archives/<archive>/download` (Relay v0.23.0
  `server/workers/clusters/agent-archives/admin.ts`). It needs an admin session, and allows one download per
  admin and two across all admins (429 otherwise). It streams the sealed `.tar.gz` (`application/gzip`,
  `Content-Length` = the archive's stored size) and sends no digest. The hub records the download in
  `agent_git_access` (operation `archive-download`, with the outcome and bytes sent) and as the audit event
  `cluster.agent.archive.download`, once Started and once Completed, Interrupted or Failed.
- **Which archive.** Only one archive is downloaded, and only a `ready` archive on the pinned cluster of an agent
  that relay-e2e-admin added (a window's test agent, by `cluster_start_jobs.actor_id`). It must also be in the
  `saved-work` list. Anything else is refused (rc 2) before any request. That includes the pinned admin subject
  matching anything other than exactly one `users` row. The row comes from the hub's database (read-only); the
  list from the API. Outside an open window it refuses with rc 7.
- **Rootful Docker only.** The container runs as your uid (`--user uid:gid`) so that the file it writes is yours.
  Under rootless Docker or Podman that uid maps elsewhere, so it is refused (rc 2): `docker info` must report its
  security options, without `rootless`. The workstation's Docker Desktop is rootful.
- **The transfer.** The pinned container streams the archive in 1 MiB reads into a fresh, empty directory next
  to FILE; that directory is its only writable mount. Nothing holds the whole archive in memory. It inflates the
  stream as it arrives and checks four things against the hub: the byte count against `Content-Length` and the
  listed stored size, and the tar size and sha256 against the row's `stream_bytes` and `stream_sha256` (sealing
  verified those). The workstation then re-hashes the file.
- **FILE.** The temp file is set to mode 0600, and the mode is checked, before FILE exists. Publication is the
  last step that can fail: a hard link on Linux and macOS, a rename on Windows. Both refuse an existing name, so
  they never replace a file. There is no fallback: a filesystem without hard links fails closed (`publish-failed`)
  and leaves no FILE. A truncated, oversized, corrupt or mismatched transfer, or a file the workstation cannot
  read back, leaves no FILE, and the partial file is deleted. `--out` must be a new name in an existing
  directory: an existing file, directory or link is refused. A name that appears during the transfer is left
  alone (`exists`).
- **Bounds.** When it checks the Lease, it fixes an absolute cutoff: 2 minutes before the window's deadline, and
  at most 30 minutes away. The database lookup, OpenBao, sign-in and the listing come out of the transfer's time,
  never out of the 2 minutes. It refuses to start the container with less than 2 minutes of transfer time left.
  The container refuses to send the request with less than 60 s left once it has listed (`too-late`).
  The container itself stops at the cutoff (`--until`). A SIGALRM ends the transfer there, even in the middle of
  a read that a trickling connection keeps alive (`timeout`). It is disarmed before the file is synced and
  published. Each socket wait is capped at 60 s or the time left, whichever is less. The workstation removes the
  container 60 s after the cutoff, still a minute inside the window, as the backstop. The hub itself cuts a
  reader slower than 64 KiB/s. FILE's filesystem must have room for the archive.
- **Output.** It prints only the archive id, the byte count, the sha256 of FILE (the `.tar.gz`) and the outcome,
  on every path: no URL, cookie or content. Failure outcomes include `truncated`, `timeout`, `too-late`,
  `digest-mismatch`, `size-mismatch`, `corrupt`, `not-listed`, `busy`, `refused`, `exists`, `unreadable`,
  `chmod-failed` and `publish-failed`.
- **Rotation.** Three things end a download early: a newer capture that rotates the archive out, its expiry, and an
  eviction. The hub cuts its readers first (v0.23.0 `seal.ts`, `retention.ts`). The outcome is then `truncated` and
  no FILE is left. Download the newest capture, or `stop` the agent first; Stop keeps the saved work.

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
