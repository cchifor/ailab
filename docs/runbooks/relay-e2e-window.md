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
  This check is best effort; Relay's own admission refuses cleanly. Agent slots are the definition's
  `s01`..`s04`; `s00` is the canary slot. `slotsHeld` counts them by Relay's own rule (`capacitySlots` in
  `server/workers/clusters/capacity.ts`, which Add-agent placement and the cluster API's `freeSlots` use): a
  slot is held when an environment on its namespace has storage or compute reserved, or a physical slot claim
  holds it. A worker's `removed_at` and its start jobs' slot names do not count. A worker whose environment
  is destroyed holds no slot, removed or not. An agent that a retry moved is counted once, in the slot of
  the environment that holds the reservation. A worker that never got an environment holds none. A
  Suspended durable session's carrier keeps its storage reservation, so it is in `slotsHeld` too; a carrier
  that names a slot Relay does not count is counted apart (`carriersHeld`). Only slots that are enabled and
  not draining count, both as slots and as taken ones, and a slot both hold counts once. Starts queued
  before admission hold nothing yet, so a free slot may be about to be taken. `agentSlots` less `slotsHeld`
  should match the API's `freeSlots` for the same slots; if the two differ, trust the API;
- no agent added by an earlier window is short of fully deleted;
- no durable session of an earlier window, on any pinned cluster, is short of purged, and none is mixed,
  unapproved, unresolvable or unreadable ("Acceptance 2b ops" below);
- both accounts are at 0 memberships and 0 sessions.

It then takes the fenced Lease `relay-e2e-window` until the deadline, at most 45 minutes, with no
extensions. Its holder name, `window-<installation8>-<ws8><hex4>-<hard end>`, carries the installation the
window is bound to (the first 8 hex digits of its id), this workstation's tag (see "One designated
workstation" below) and the window's hard end: the deadline plus 15 minutes for cleanup. `add`, `stop` and the
2a ops act only on that installation. A holder an older tool wrote has no workstation tag, so every command
refuses it, `close` and `open` included; clear it by hand as that section says. Before each step
it re-checks that it still holds the Lease. Then, in order:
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
`close-<ws8><hex4>-<end>`:
- It refuses (rc 7) a holder of another workstation, live or expired, and touches nothing.
- From an open window it takes over, but never past that window's hard end, however often `close` runs.
- From a free or expired Lease it holds it for at most 15 minutes.
- It refuses (rc 7) while another close or the reaper holds the Lease. Run it again.
- It also refuses once a window's hard end is less than a minute away. The reaper then revokes both
  accounts within 5 minutes of the Lease expiring; run `close` after that to finish the agents.

Every step runs even if an earlier one fails. The Lease is re-checked right before every grant and write;
once this close no longer holds it, the holder that took it over owns the roles. One absolute deadline, the
Lease's end, caps every command, call container and sleep of a close. The steps other than the revokes stop
60 s before it, so that a call that hangs cannot use up the time the admin's revoke needs. Only the Lease's own
release, after everything, has a limit of its own (30 s). The report is printed whatever happens; `aborted` in it
means that it is not complete. The steps:
1. It revokes the tester (memberships and sessions, so dev-worker-4's browser session dies with it), and
   sends the Delete of every durable session that is wholly relay-e2e-admin's ("`close` with sessions" below).
2. It finds every agent whose start job relay-e2e-admin added (`cluster_start_jobs.actor_id`; never by
   name), that belongs to no durable session, that no other account's start job names (`stop` and `remove` refuse
   such an agent too), and that is not fully deleted. The others are listed (`durableWorkersLeft`, exit 1).
   - An agent whose removal is not queued yet gets `revoke`, by ID: the grant is withdrawn, then the
     agent is removed and its workspace deleted.
   - Then it waits up to 5 minutes until the database shows each agent fully deleted. That is Relay's
     own "deleted": no operation in state `unknown`, and either a succeeded stop/destroy or a destroyed
     environment. A failed create that Relay released (provider absent, credentials revoked, nothing
     reserved, no teardown pending) counts as gone too: Remove queues no teardown for it, so it is never
     destroyed. `removed_at` is only set when removal is queued, and the agent list API is capped at
     200 rows, so neither proves deletion.
3. It waits until each durable session is purged, enumerates them once more, and resets the slots the admin
   widened. It lists the manual pins relay-e2e-admin made that are still held (`manualPinsHeld`, each with the
   session it blocks, read from the database) and releases none of them unless `--release-own-manual-pins`
   says so: a pin outlives the window on purpose. A pin still held, or a listing that failed, is exit 1.
   Then it revokes relay-e2e-admin last.
4. It ends both accounts' Keycloak SSO sessions, enumerates the durable sessions a last time (read only,
   `sessionsAfterRevoke`), and releases the Lease (`leaseReleased`; a release that failed is exit 1, and the Lease
   then expires on its own). An Add that was interrupted earlier can still commit until the
   admin's revoke; the hub makes that revoke wait for it, so this last read finds it. Anything found is exit 1, and
   the next `close` deletes it.

Every revoke works from the pinned subjects, so it needs neither Keycloak nor OpenBao. `revoke` (no
Lease check) needs only kubectl.

**The bound.** A role can stand for at most the window's hard end (deadline + 15 minutes), plus the
reaper's period (5 minutes) and its 3-minute hold. A close after a crash can re-grant admin, to remove the
agents, for at most 15 minutes plus the same reaper margin.

Exit codes:
- 3: a revoke was not confirmed. Run `revoke` NOW.
- 7: the Lease is not this run's, or another relay-e2e-window command holds the workstation lock. Retry
  later; the holder or the reaper finishes.
- 1: a step failed or something is left: agents not yet fully deleted, a session not purged or not classified, a
  manual pin still held, a widened slot. The report names it. Run `close` again: it continues from the database
  and its own records.

**Spend.** The flow makes one model turn ("PONG") through the agent's Router key. Cluster Router keys
have no token cap, so keep the prompt to one turn. Report anything beyond that.

**The end-of-session warning is not part of the window.** It needs an agent near the end of its
lifetime. dev-worker-4 can observe it with its viewer login on agents that end naturally: the owner's
`researcher-2..4` end around 2026-12-11 19:18Z, and the warning shows 60 and 10 minutes before that.
A short-lifetime template would be an admin change to production, so do not add one for this.

## Revise an environment (release migration)

An environment keeps the release it was paired on (its frozen runtime). Relay v0.22 can migrate it to the
hub's release file without re-pairing: an admin-approved definition revision, a "revise". The window's
admin does it, never the owner's browser and never relay-operator (it approves nothing but the hosts that
[relay.md](relay.md#operator-automation-identity-just-in-time-admin-2026-11-16) names).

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
  reachable from the tools except `revoke-agent`, which `close` uses, and the 2a `remove` (below). The tool
  refuses, sending nothing, for a worker relay-e2e-admin did not add (the hub database decides, as for the 2a
  ops), for a cluster other than the one the window is bound to, and for a worker the pinned installation's
  agent list does not show. It then polls (`--wait-s`, default 300) until the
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
  "Continue in a new agent"; the agent name stays the pinned `pw-web-sNN`). The source must be an agent
  relay-e2e-admin added (any window's) and must have ended. The hub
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

## Acceptance 2a ops

Relay v0.24.0 adds on-demand captures, a restore preview, an explicit restore selection, manual pins and the
capture interval. The window drives them as relay-e2e-admin. It never uses relay-operator or the owner's
browser. Run each op while a window is open:

```sh
python scripts/relay-e2e-window.py add ailab-k8s-4 --slot 1 --capture-interval-s 900   # a test agent, captured every 15 min
python scripts/relay-e2e-window.py capture-now <worker>                  # prints {"archiveId": ...} FIRST, then the outcome
python scripts/relay-e2e-window.py captures <worker> [--archive <id>]    # read only
python scripts/relay-e2e-window.py stop ailab-k8s-4 <worker>
python scripts/relay-e2e-window.py restore-preview <worker> --archive <id> --out <new file> [--mode native|files-only]
python scripts/relay-e2e-window.py add ailab-k8s-4 --slot 2 --restore-from <worker> --preview <that file>
python scripts/relay-e2e-window.py pin <worker> <archive>                # prints the pin id
python scripts/relay-e2e-window.py unpin <worker> <archive> <pin>
python scripts/relay-e2e-window.py remove <worker> [--wait-s 300]
```

**What binds every op:**
- **The workstation lock.** `open`, `close`, `revise`, `slot` and every op below hold one lock for their whole
  run: `~/.relay-e2e-window/window.lock`. That is one fixed path per workstation user, and nothing in the
  environment moves it. The pending captures and the recorded previews (`state.json`) live in the same directory
  (0700), so the lock and the state never split. It is an OS file lock: `flock` on Linux and macOS;
  `msvcrt.locking` with `LK_NBLCK` on byte 0 on Windows, which `close` retries in a bounded loop. The OS releases
  it when the process ends, however it ends. `close` waits for it, at most 30 minutes; any other command refuses
  at once with rc 7 and does nothing. Only this tool takes the Lease from a window, so no `close` can take it over
  between an op's Lease check and its write. `status`, `slots`, `saved-work`, `download-archive`, `sessions`,
  `session` and `revoke` (the emergency path) never take the lock.
- **The call containers.** A killed command releases the lock, but its signed-in container can run on. So every
  call container carries the label `ailab.relay-e2e-call=1` and the name
  `relay-e2e-<op>-<holder>-<random>`; `docker ps --filter label=ailab.relay-e2e-call=1` lists them. `open` and
  `revise` refuse with rc 7 while one runs, or when `docker ps` fails. `close` first waits for them to exit (at
  most 120 s, `CALL_DRAIN_S`), then runs `docker stop` on the rest, and lists them again, all before it takes the
  Lease. If docker cannot list or stop them, `close` goes on (its revokes end their authority) and exits 1 at
  least.
- **One designated workstation.** The workstation lock is per workstation, so there is no lock between two
  machines. Instead, windows run from ONE workstation. This holds because only this workstation has the
  relay-e2e-admin credential (through OpenBao) and the kubeconfig that can write the Lease.
  - On first use the tool makes a random workstation id (16 hex) in `~/.relay-e2e-window/workstation-id`, under
    the lock, mode 0600. Do not delete or edit that file while a window is open: a new id makes this workstation's
    own window look foreign.
  - Every holder it writes carries the id's first 8 hex: `window-<installation8>-<ws8><hex4>-<end>` and
    `close-<ws8><hex4>-<end>`.
  - Every command that reads or takes the Lease refuses with rc 7, and sends and takes nothing, when the holder is a
    window or close holder of another workstation, or an untagged one that an older tool wrote. This covers
    `open`, `close`, `revise`, `slots`, `saved-work`, `download-archive` and every 2a op. It applies to a live
    holder and to an expired one too.
  - Clearing such a holder is a human step. Do it only after checking that no command runs on the other machine:
    `kubectl --context admin@ai -n relay delete lease relay-e2e-window`.
  - `status` shows `foreignWorkstation` and refuses nothing. The emergency `revoke` needs no Lease and is
    unchanged.
  - Expiry needs no second workstation. The in-cluster reaper revokes both accounts within 5 minutes of the Lease
    expiring, and every write carries `--until` (the deadline less 60 s), so a stalled workstation's container
    sends nothing late.
- **The window.** Each op acts on the installation the window is bound to. `capture-now`, `captures`,
  `restore-preview`, `pin`, `unpin` and `remove` take no cluster argument; `add` and `stop` refuse any other
  cluster. The Lease is checked again right before each write, after OpenBao. The container gets `--until`: the
  window's deadline less 60 s (`WRITE_MARGIN_S`). The call tool requires `--until` for every write, and checks it
  again immediately before the HTTP write, after its sign-in and its pre-write reads: at or after it, nothing is
  sent (rc 1, `sent: false`). That covers a Lease that expires mid-op. A Lease that another window holds, or less
  than 60 s left, stops the write with rc 7, and nothing is sent. Operation ids derive from the window.
- **Ownership, from the hub's database.** A worker is this tool's only if relay-e2e-admin added it on that
  installation, and no other start job names it. That means a `cluster_start_jobs` row whose `actor_id` and
  `approved_by` are both the pinned admin's `users` row (v0.24.0 `migrations/096_cluster_environments.sql:142`,
  set by `start-jobs.ts:411`). This is a read-only psql read, like `close`'s. An agent from an earlier window
  counts. The owner's agents on the same cluster never count. An archive must be that worker's, on that
  installation (`agent_archives.worker_id`, `installation_id`). Anything else is refused with rc 2, and nothing
  is sent.
- **Output.** The output contains only checked fields. An identifier is printed only in the hub's exact format:
  UUIDs as UUIDs, slots as `relay-<8 hex>-sNN`, a start job's failure code only from the code allowlist, and an
  archive failure code only in its database format (`^[a-z-]{1,32}$`). A value the hub defines as opaque text is
  never printed, only as `sha256:<first 12 hex>`: the recovery's session id and session path (their v0.24.0 format
  is still checked), and an agent name other than this tool's own (`pw-validate-1`, `pw-web-sNN`). A Relay
  credential (43 base64url characters) fits the session id's format, so it reaches stdout and a `--out` file
  only as that digest. The older ops follow the same rule: `revise` (digests, image refs and release versions in
  their contract formats), `slots` (slot names, modes, and hosts in the egress host format; any other host prints
  as `malformed`), `saved-work` (worker and archive ids as UUIDs, names as above) and `me` (this account's own
  name; any other as its digest). A refused answer prints only `{"code": ...}`, for a code on an allowlist of the 302 codes the
  v0.24.0 server source sends (every op, `revise`, `saved-work` and `download-archive` included). Any other
  answer prints `{"code": "unknown", "status": N}`. No hub text is printed: no message, details, URL, token,
  file contents or user ids. A failed sign-in prints only `login-failed`, and another failed call `call-failed`.
  Sign-out text is printed with URLs and credentials withheld,
  and the whole value of a `Cookie`, `Set-Cookie` or `Authorization` header is withheld. `open`, `close` and
  `status` print an agent's name only when this tool gave it; any other name is its digest. Of the container's
  stderr, only the call tool's own argument refusals are forwarded; other lines are counted and withheld. A
  failed subprocess (psql, kubectl, bao) is reported by its name and exit code only, never its stderr.
- **No blind retries.** A write that got no definite answer is reported as ambiguous. That covers a timeout, a
  408, an uncoded 429, a 5xx, a 2xx that does not validate or names another object, an uncoded refusal, an
  answer whose sign-out is unconfirmed (rc 4), and no answer at all. Query before you run it again; each op says
  how below.

**The ops:**
- `add --capture-interval-s N` sets `captureIntervalSeconds`: 900..2147483647 s, default 1800
  (`packages/contracts/worker-archive.ts:9`, `start-jobs.ts:674`). The hub refuses 409 `capture_unsupported` for a
  runtime without capture recovery. Add takes no lifetime: `AddClusterAgent` is a strict object without one
  (`packages/contracts/clusters.ts:797`), so the agent keeps the environment definition's lifetime. A different
  interval on the same slot keeps the operation id, so the hub refuses it (409 `operation_conflict`) instead of
  adding a second agent.
- `capture-now` makes the capture's archive id on the workstation. Under the lock, it records the id as
  pending in `state.json` (in the private state directory) and prints it, flushed, before it sends anything. If
  the id cannot be printed (a closed pipe), it sends nothing and drops the reservation. Then it sends exactly one
  `POST /api/clusters/agents/<worker>/captures {archiveId}` (`agent-archives/admin.ts:559`; at most 30 per
  minute).
- **A repeat POST with the same archiveId is idempotent** in v0.24.0. `requestAdminCapture` first loads the id:
  if it is this worker's on-demand capture, the hub answers that capture's outcome and creates nothing
  (`agent-archives/admin.ts:51-56`). `queueCapture` checks the id again inside its transaction
  (`controls.ts:69-82`), and every refusal comes before its INSERT (`controls.ts:125`).
- So when a capture-now of a worker is still pending, the next `capture-now <worker>` first QUERIES that id with
  the single-capture GET (`admin.ts:579`, read only). If the hub answers it, with a known outcome, the id clears
  and nothing is sent (`"resolved": true`). A 404 proves it absent, because the GET answers 404 for a missing
  capture (`admin.ts:586-587`). If the query proves it absent, or is itself ambiguous (a timeout, 408, 429, 5xx, a
  malformed answer), the same id is re-sent (`"resend": true`), never a new one. It creates the capture if the
  first request never arrived, and answers it if it did. Any other refused query (401, 403, 400) sends nothing,
  and the id stays pending (rc 1).
- The pending id clears only on a validated answer that names it, or on a refusal that proves the capture does not
  exist: 409 `capture_not_running`, `capture_unsupported`, `capture_ending` or `capture_busy`, all thrown after the
  id's lookup. A validated answer is rc 0, a 2xx, and that id with a known `outcome`. The POST and the GET share
  this one check. A matching id with a missing or unknown `outcome` is a failure (nonzero rc). An rc 4 (the
  answer arrived, the sign-out is unconfirmed) does not clear it either.
- For a fresh id, a coded refusal before the lookup also clears it: 429 `rate_limited`, 401, 403, or 400
  `REQUEST_FAILED`. For a re-sent id it does not, because the worker mutex's 429 `rate_limited`
  (`agent-archives/store.ts:123`) comes before the lookup.
- `captures <worker> --archive <id>` reads one capture. An empty database read is NOT proof that the request
  never arrived (it may still be in flight), so the id stays pending (`"pending": true`, rc 1). With a row, the
  hub's outcome and the row's state, size and digest are printed, and the hub's validated answer for that id
  clears it.
- An earlier draft of this tool kept pending ids in `pending-captures.json`. That draft never ran live. If the
  file exists, every command that reads the state refuses with a message, and the file is not imported. Note any
  id it names, delete it, then query each id with `captures <worker> --archive <id>`.
- `captures` reads `GET .../captures` (`admin.ts:592`): the latest capture time, whether a final capture is
  confirmed, the runtime's capability and interval, whether it runs, and the latest on-demand request. With
  `--archive` it reads one on-demand capture's outcome (`admin.ts:579`).
- `restore-preview` reads `GET /api/clusters/environments/<installation>/agents/<worker>/restore-preview?archiveId=`
  (`admin.ts:662`). It prints, and writes to a NEW file (mode 0600), the installation and worker ids, the
  archive, the mode and the complete v0.24.0 selection: `archiveId`, `sha256`, `capturedAt`, `bytes`, the
  omissions (counts and withheld-corrupt ordinals), the recovery (Pi version, the session path's and session id's
  `sha256:` digests, capture kind) and `usable` (`packages/contracts/worker-restore.ts:31`). It also has `acceptedOmissions`, `nativeCompatible`,
  `prepares`, `piVersion` and `blocking`. `blocking` lists `no_selection`, `selection_malformed`,
  `archive_mismatch`, `omissions_digest_missing`, `not_prepared` or `native_incompatible`. The workstation
  rebuilds that view from the container's answer and prints or writes only its own rebuild (a selection the
  container dropped as malformed stays `selection_malformed`, not `no_selection`). A blocked
  selection, or one that is not of its shape, writes no file (rc 1). When it writes the file, it records the
  file's sha256 in `state.json`, under the lock, for that installation, worker and archive (the last 16 per
  archive).
- `add --restore-from <worker> --preview <file>` first refuses any file whose sha256 is not recorded for that
  installation, worker and archive. A copy, or a valid edit from one mode to the other, is refused: the
  files-only view of a native preview still validates. Then it refuses unless the file is exactly a
  `restore-preview` output: of this installation and worker, not edited, and not blocked. The container then fetches a FRESH
  preview on its own session and sends nothing unless that preview equals the file field for field. The output
  then names the fields that differ (`differs`); run `restore-preview` again. The body is `restoreFrom {workerId,
  archiveId, sha256, acceptedOmissions, mode}`, and the hub re-checks it under its locks
  (`restore-selection.ts:72`: 409 `restore_capture_unavailable`, `restore_capture_changed`,
  `restore_incompatible`). The operation id includes the archive, the sha256 and the mode. A plain
  `--restore-from` without `--preview` keeps its behaviour and its operation id.
- `pin` places a manual pin (`POST .../archives/<archive>/pins`, `admin.ts:699`). It reads the database first.
  If this account's manual pin is already on the archive, it prints that pin and sends nothing. If another
  account's manual pin is there, it refuses, because the hub answers a pin request with the existing manual pin,
  whoever made it (`admin.ts:167`). After the POST it checks in the database that the pin it got back is
  relay-e2e-admin's (`ours`). After an ambiguous outcome, run `pin` again: it reads before it sends.
- `unpin` releases one pin (`DELETE .../pins/<pin>`, `admin.ts:711`). It releases only a pin of kind `manual`
  that relay-e2e-admin made (`agent_archive_pins.created_by`, `kind`; `migrations/118_agent_archive_pins.sql`),
  on exactly that installation, worker and archive. It never releases a `final`, `restore` or `session` pin:
  those are system-owned, and the hub refuses them too with 409 `archive_system_pin` (`admin.ts:150`). The admin
  also creates `restore` pins when it adds a restore (`restore-selection.ts:123`); they are not releasable. A pin
  that is already released is reported, and nothing is sent.
- `remove` is the console's Remove (`POST /api/clusters/agents/<worker>/remove {operationId}`, `routes.ts:648` ->
  `lifecycle.ts:587`; the workspace is deleted). It is done only when the database shows the worker fully
  deleted, by the same predicate `close` uses. It polls that predicate for at most `--wait-s` (default 300, max
  900): each read's timeout is capped at the time left, and an answer that arrives after the bound counts as not
  done. A queued removal, an operation in state `unknown`, or an agent missing from the list is not done (rc 1).
  Run `remove` again: the same operation id replays the same Remove. A worker that is already deleted is reported,
  and nothing is sent.

**Saved archives are never deleted.** No op calls the hub's archive delete
(`DELETE /api/clusters/agents/<worker>/archives/<archive>`, `admin.ts:723`). Archives expire under the hub's own
retention.

**Cleanup order** (before `close`, in the same window):
1. `unpin` each manual pin you placed. `close` lists the ones still held (`manualPinsHeld`) and exits 1; it
   releases them only with `--release-own-manual-pins`.
2. `remove` each worker you added that you no longer need. `close` revokes any agent relay-e2e-admin added that
   is still not fully deleted, as before.
3. `close`.

## Acceptance 2b ops (Relay v0.25 durable sessions)

Written against `release/v0.25` (commit `fef114bb59f9`); the table, column and route citations are in the comment
above `READ_SQL` in `relay-e2e-window.py`. Nothing here has run live: the first run of each op is the first real test
of the hub's answers (the predicates fail closed, so a surprise reads as "not done", never as done).

Every 2b op takes the CLUSTER positional and refuses (rc 2, nothing sent) when it is not the cluster the open window
is bound to. A refusal before anything is sent is one line on stderr; every other run prints one JSON object with
exactly the same keys each time, `null` where a key does not apply. It starts with `op`, `tool` (the first 12 hex of
the sha256 of both scripts, so a receipt names the tool that made it), `window`, `installationId` and `observedAt`
(the database's own clock for the snapshot shown). An op that may send something also prints:
- `request`: the complete persisted record (id, body, status, times, send count, the first response);
- `sent` and `resend`: whether THIS run sent it, and whether that was a re-send of an earlier id. `sent` is null when
  that is not known (a container that timed out, or any failure after the sign-in that the op itself did not report);
  false always has evidence;
- `accepted`: true, false, or null for "not known";
- `outcome`, `done` and `waitedS`;
- `session` and `accounting`: the database's view, and its exact decimals as strings (`runningSecondsTotal`,
  `closedSumSeconds`, the session's and the tenant's cap, the grace).

A name is a digest, a UUID is checked for its shape, and a value outside its enum prints `unknown`.

**Ownership is the database's, job first.** A logical session is this tool's only when every start job that names it
AND every worker of it was created and approved by relay-e2e-admin (exactly one `users` row), on the window's
installation. Any other job or worker (a mixed session), or nothing naming it, refuses. Every read statement is a fixed,
reviewed SELECT in one `REPEATABLE READ READ ONLY` snapshot, run as `postgres` (which bypasses FORCE RLS), so every
table it reads carries its own `tenant_id = :'tenant'` predicate. The tests check that table by table, and that each
statement is read-only and selects no secret.

**Accepted is never done.** A 2xx is only an acceptance. A transition is done when the database says so:
- Suspended: the final archive is the session's, `ready`, `recovery_status usable`, `reason final`, `captureKind
  stopped`, sealed in authority, at its environment's generation and epoch. It was captured during the ended run it
  came from and no later than the suspend cutoff, and an unreleased `session` pin of this session (no expiry) holds
  it. No run is open, and the current carrier is held with compute released, credentials revoked and the provider
  stopped (the hub's own trigger, `migrations/122:80-90`). After a failed Resume the carrier is the successor's while
  the final is still its predecessor's: that is Suspended too, and another Resume can use it. A state value, an
  accepted request or an ended or delisted agent is not Suspended.
- Purged (`delete-session`, `session --wait-for deleted`): state `deleted` with `deleted_at`, no carrier, no final
  archive, no open run, no unreleased pin of any kind on a session archive, no live restore reservation, no live
  archive, repository or tombstone-less archive session, no pending git push, storage and compute released, no physical
  slot, every worker removed. The state value alone, a missing list entry, a revoked grant, or the legacy UNDONE flag
  is not a purge. `open`, `status` and `close` use this same predicate for every session, Deleted ones included.
- Native-ready (`resume`): this attempt's start job, by its operation id and its job id, is `running`; its worker is the
  session's current one, with the previous worker as predecessor; exactly one run is open, that worker's, in the
  carrier; and that worker's `agent_restores` row is native, with the attempt's source worker, its archive as the actual
  AND the selected source, prepared in the carrier, with `native_state = native-ready`. A running job proves bootstrap
  only.

**Ops**
- `sessions CLUSTER` reads the hub's list (viewer list: no cursor, 200 at most, Deleted omitted, and an `enabled:
  false` answer when the switch is off) without the workstation lock. It prints the sessions the database says are
  ours, and only a COUNT of the others (`foreign`). `unlisted` names owned sessions that are not purged and that the
  list omits: absence from the list is never deletion. A malformed item fails the whole list (rc 1): nothing of it is
  printed.
- `session CLUSTER SESSION [--worker W] [--wait-for suspended|running|native-ready|deleted --wait-s N]` is read only,
  takes no lock, and prints every predicate from ONE snapshot (`suspended`/`suspendedWhyNot`, `purged`/`purgeWhyNot`,
  `blockers`, the complete attempts and requests). `--wait-for deleted` waits for the purge. A bounded wait: a read
  that arrives after the bound counts as a timeout, the first one included (the bound starts before it); `--wait-s 0` has
  none, and is decided by the first read alone. Every poll checks ownership again: once the session is no longer
  wholly ours, the wait stops (rc 1, `owned: false`) and prints nothing more of it. The waits of `suspend`, `stop`,
  `delete-session` and `resume` do the same (`outcome: not-ours`): their output then holds our own request only.
- `session CLUSTER --worker WORKER` looks the worker's session up. `lookup` is its linkage: `logicalSessionId`, each
  start job with the session that one names, and `runCount`. With the sessions switch OFF that is the evidence: a null
  `logicalSessionId`, jobs that name no session, and 0 runs.
- `suspend CLUSTER SESSION [--wait-s N]` (default 780, max 900) and `delete-session CLUSTER SESSION [--wait-s N]`
  (default 300) send the console's request once (`POST /api/clusters/sessions/<id>/suspend|delete {operationId}`) and
  then poll the database. `--wait-s 0` still reads the committed state once after the acceptance.
  - A session already Suspending, Deleting or Deleted is only polled, and nothing is sent, whatever our own record says: a
    request now would spoil the evidence of what started it.
  - Suspend needs a running session. Delete is sent in any other state. The hub refuses it while the session is
    Resuming, and that 409 `resume_in_progress` is the recorded answer (rc 1).
  - `deletionCause` is `grace_expired` only with all of its evidence: the hub's end reason, a deadline that is the
    Suspend plus its frozen grace, no Delete by anyone in the hub's journal, and no Delete record of any status on this
    workstation. Otherwise it is `unknown`.
- `stop CLUSTER WORKER` of a durable worker is also a session Suspend (`lifecycle.ts:610-623`, one shared journal), but
  through its own endpoint, with its own record and the id a Stop always derives. `suspend` and `stop` read both records
  first. The stronger one decides (accepted, then uncertain, then never sent), and neither command replays the other's:
  it only polls it. A worker that is not the session's current one is refused.
- `remove WORKER` of a durable worker is the hub's 409 `session_purge_required`, so it never short-circuits on the
  worker's own UNDONE: only `delete-session` (or `close`) ends a session, and only the purge predicate says done.
- `pin` and `unpin` of a durable worker's archive need the WHOLE session to be ours, in one snapshot right before the
  write, with the archive and the pin in it.
- **The order before a write.** For `suspend`, `stop`, `delete-session`, `resume`, `pin` and `unpin`, and for the session
  Deletes, fences and pin releases of `close`, the tool gets its authority and credentials first. Then it reads
  ownership, state and bindings once more, then checks the Lease, then starts the container. If anything changed, nothing
  is sent (a command exits 2 with `sent: false`). For `resume` that last read is the Suspended evidence, the final
  archive and its source worker, and for an attempt that was never sent every rule of a new one. A retry of an uncertain
  attempt it stops keeps its id and stays uncertain (exit 1).
- `resume CLUSTER SESSION --preview FILE [--capture-interval-s N] [--new-attempt] [--wait-s 420] [--ready-wait-s 300]
  [--slot SLOT] [--restore-from WORKER]` adds the successor `pw-web-sNN-aK` in the session's held slot, restoring
  the session's final archive natively (`POST /api/clusters/<inst>/agents`, `sessionId` set). FILE must be a file
  `restore-preview --out` wrote on this workstation for the suspended session's FINAL archive and that archive's worker
  (that op records it in `sessionFinals`); the container then fetches a fresh preview and sends nothing unless it equals
  FILE. `--slot` and `--restore-from` are optional assertions: each must equal what the tool derives from the database
  or nothing is sent. The container always runs with `--wait-s 0` (HTTP acceptance only, rc 0, `polled: false`); the
  host then polls the database for the job `running` (`--wait-s`) and then this attempt's native-ready
  (`--ready-wait-s`). `jobRunningAt` and `nativeReadyAt` are those two observations. After a failed or refused attempt,
  `--new-attempt` makes attempt K+1. When another Resume failed in between (Suspended again with the same final archive,
  but another current worker), an attempt made before it is not sent any more: one that never was sent is replaced by
  attempt K+1, an uncertain one stays uncertain. While any Delete, Suspend or Stop of the session is uncertain, `resume`
  refuses (rc 2) and sends nothing: that request could still arrive and end the successor.
- `add` prints the new worker's linkage (`logicalSessionId`, null when there is none; `jobLinkage`; `runCount`), with
  `linkageRead: false` when it could not be read, and records a durable worker's session (`windowSessions`).
- `open` refuses (rc 2) while an owned session of an earlier window is not purged, or while one cannot be classified:
  run `close` first. `status` adds `sessionsNotPurged`, `uncertainRequests` and `sessionsUnclassified`, and exits 1 when
  the last is not empty. An unclassified session is `mixed` (another account's job or worker names it too),
  `unapproved` (relay-e2e-admin created a start job of it but is not its approver), `unresolvable` (a job or worker of
  ours names a session that is not there), `admin-not-unique` (the admin has more than one `users` row) or
  `enumeration-failed`. The tool never touches one: look at it by hand. For an `unapproved` one, wait first: Relay fails a
  start without a grant after 2 minutes and then deletes its session by itself; one that is still listed, a Relay
  administrator deletes in the console. None is expected: Relay v0.25 stores the creator as the approver. A session that
  the admin only approved is its creator's, and is not listed.

**Operation ids are the tool's.** The tool mints and persists every id and successor name in `state.json` (version 2),
prints the id before the container starts, and never accepts `--operation-id` or `--name`. The state has an exact
schema: a file that does not validate is refused whole, and nothing that would not validate is written. A version 1 file
(pending captures and previews only) is read as it is. A copy of the tool from before version 2 does not know the new
records, and its next write drops them without a word: do not run one while `status` lists `uncertainRequests`.

| Status | Meaning | The next run |
|---|---|---|
| `reserved` | never sent | sends it, same id |
| `uncertain` | sent, or perhaps sent; no definite answer. Written before the container starts, so it survives a crash | re-sends the SAME id and body, once its earlier sender is gone (rc 7 until then), if the session still waits for it |
| `accepted` | the hub accepted it, by its answer, its journal or a start job | only polls |
| `refused` | its first dispatch got a coded refusal that this request's own handler throws | a new id |
| `lost` | proven never applied | a new id |
| `settled` (a resume: `ready` or `failed`) | the database shows the outcome. With `sentCount` 0 it was not this request: a Delete that was never sent, of a session someone else purged | nothing, or a new request |

- A re-send is safe: the hub answers an id it already has as a replay (`session-lifecycle.ts:178-190`).
- **The earlier sender is gone** once its dispatch is more than 210 s old (its container's 180 s limit plus the client's
  30 s HTTP timeout) and no call container runs. A killed command's container can go on and send, so until then nothing is
  re-sent beside it and nothing replaces it. `close` waits for the same before it re-sends a Delete.
- A failure before the call container starts (OpenBao, the database, the Lease, the deadline, no docker) proves that
  nothing was sent: `sent: false`, and the record is what it was before. From the moment docker is started, every failure
  leaves it `uncertain`, with `sent: null`.
- Only explicit evidence settles an uncertain record. A journal row or a start job with its id makes it `accepted`. An
  unknown code, a failed sign-in, a 401 or 403, a timeout, a 5xx, a retry that was never sent, or the session's state
  moving settles nothing. Nor does a retry's own refusal: it says nothing about the earlier dispatch.
- `lost` needs all of these: it is 120 s past its `--until`, its sender is gone, and the hub has no journal row and no
  start job with its id.
- **A refused Resume can still have been applied.** Relay commits the start job before it approves the grant
  (`start-jobs.ts:949-958`), so a 409 such as `worker_limit` can leave one. The tool reads the start jobs by the exact
  operation id before it records a refusal, and again before it allows another attempt.
- A Resume attempt that was certainly never sent (a changed preview, for example) is replaced when you give another
  FILE: run `restore-preview` again and pass the new file. An uncertain one is never replaced.
- The record keys are `suspend/<installation>/<session>/<worker>/<n>` (the same for `stop` and `fence`) and
  `delete/<installation>/<session>/<n>`: a session id alone is unique only within one tenant. A successor worker starts
  its own chain. The first response of a record never changes. When a session is purged, what
  was still open for it is marked `superseded`, with its own status unchanged.

**`close` with sessions.** Right after the tester's revoke, before any legacy cleanup can use up the time, `close`:
1. with `--release-own-manual-pins` only: releases each manual pin relay-e2e-admin made on an archive of a worker or
   session that is wholly its own. Immediately before each release the pin must be unchanged and must pass the very rule
   that `unpin` applies. So a pin is never its own when its session does not resolve on that installation, when its
   worker names two sessions, or when only a start job ties the worker to the session. Without the flag, pins
   are listed (`manualPinsHeld`, and `blockers` on the session), never released.
2. sends Delete for every owned session that is not Deleting or Deleted, each re-validated in one snapshot right before
   the write (an uncertain id is re-sent as itself). A Resuming session is given `RESUME_SETTLE_S` (300 s) to settle,
   then FENCED with `revoke-agent` on its current worker (the hub returns it to Suspended with `resume_failed`, where
   Delete is accepted; from the source, not seen live), then deleted. Nothing is forced. A fence is sent once per stuck
   worker per close and has a record like a Delete (a `fence/` key): `status` lists one that got no
   definite answer, and the next `close` re-sends the same id. The hub's session journal holds no revoke, so a fence is
   never `lost`; it stays as its answer left it until the session is purged.
3. after the legacy agents (a durable worker is never revoked by that path: revoking only withdraws its grant), polls
   the purge predicate until every session is purged, then enumerates once more, so that a session admitted late is
   deleted too. Both stop at the Lease end less 180 s. The report names `sessions.notPurged`, `fencedNotPurged` and
   `sessions.problems`, each rc 1. `not-rescanned` means the time ran out before that last enumeration: nothing is known
   to be left, but nothing proves it either. An accepted purge continues on its own after the admin role is revoked (the
   sweeper is system-driven), so a later `close` or `session --wait-for deleted` simply finishes watching. A worker
   counts as durable when its own row OR any start job of it names a session, or when the two disagree. One that is
   still not deleted after the purge is listed (`durableWorkersLeft`, rc 1) and left for a human.
4. leaves a slot whose session still holds its carrier as it is (`heldCarrier`, rc 1).

Every write of a close (revoke-agent, slot-access, session Delete, unpin) carries `--until` = the close's Lease end
less 15 s; the legacy agent wait is capped at the same end less 180 s.

**Known limits**
- **`lost` cannot be reached inside the window that sent the request.** `--until` is the window's deadline less 60 s, and
  `lost` needs 120 s more. Until then an uncertain request is re-sent with its own id or only watched, and it keeps
  `resume` from running. `close` deletes the session either way.
- **A manual pin you keep on purpose makes every `close` exit 1.** The pin is named in `manualPinsHeld`.
- **An ambiguous Delete is re-sent by the next `close`,** not within the same one while the session's state stays as it
  is.
- **`revise` has no `--until` and no second Lease check.** This is older than the 2b ops.
- **A short gap remains between our last read and the hub's own check.** After the last read of ownership and state, the
  container still starts and signs in before it sends: seconds, and at most its 180 s limit (600 s for `pin` and
  `unpin`). Another administrator who resumes the session, or adds a worker to it, inside that gap is not seen, and the
  hub then accepts our Delete (or our Resume, while the session is still Suspended). Nothing locks other administrators
  out: do not work on a window's sessions by hand.
- **The fence for a stuck Resume has never been seen live.** It is written from the hub's source.

**Hub codes.** `HUB_CODES` in `relay-e2e-call.py` now includes the v0.25 codes (`session_state_conflict`,
`suspended_cap_reached`, `session_capture_required`, `session_deletion_due`, `session_resume_required`,
`session_slot_mismatch`, `session_purge_required`, ...); a test requires the ones these ops depend on.

**Cleanup order for a durable window**: `delete-session` each session you created (or let `close` do it, with
`--release-own-manual-pins` if you pinned an archive of it), then `close`, then `open` of the next window will find no
leftover.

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

The reaper never deletes a durable session: it removes the roles only, so a crashed window can leave a session
holding its carrier and slot (and a Suspended session keeps its final archive and `session` pin until its
`delete_after`). The next `open` refuses while such a session is not purged; `close` (after the reaper has run, or
at once) deletes and purges it. A Delete the hub already accepted does not need the admin role to finish.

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
