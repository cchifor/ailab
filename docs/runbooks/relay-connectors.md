# Pinned Relay connector service adoption

`ansible/relay-connectors.yml` reconciles an **already-enrolled** worker's existing
tmux connector identity and user service. It is opt-in and is not included by the
worker/site playbooks or the daily fleet converge. It does not enroll a host,
rewrite its identity/token/service settings, approve access, enable ACP launches
or start an agent. Relay's R0 rollout remains incomplete until the actual worker
inventory, logout/reboot and fresh hub heartbeat checks pass. For the operator VM it also makes
the account that the connector runs in ([below](#the-operator-vm)).

On a host the program is `/opt/relay/connector/<sha>/relay-connector`. `<sha>` is the whole SHA-256 of that file, all 64
characters as `sha256sum` prints them, and the role names the directory in the same way. (The 16 characters in a state
path, `f765a05a957da5b4`, are something else: the start of the SHA-256 of the hub's address.) Nothing puts the program on
`PATH`: where this page writes `relay-connector` alone, it means that file.

## Release and inventory

**Relay v0.31.4** (release workflow run 222561, 2027-01-01, source
`150875903af55755443610dd9a1a8a6919f037e8`) is the default connector release:

| Field | Pin |
|---|---|
| Source | `150875903af55755443610dd9a1a8a6919f037e8` |
| Linux amd64 SHA-256 | `4142999c9875d750d2f7e445e10412d745ca2cc2ae6e7c39f17644ec461cd7e8` |
| Linux arm64 SHA-256 | `22a8f5727873fa38ab151091634548f1cad59fbd8c512cb4132e4dc885ecb450` |

The hashes are the `connectorHashes` of the release run's receipt, `deployment-images-222561.json`: the run writes them
after it has downloaded the published files and compared them with the release's `manifest.json`. The file that is
fetched for a worker must have the pinned hash ([below](#converge-one-worker)). No worker runs arm64.

**What changes on a worker since v0.31.3:**

- **A Full tmux view can be detached and suspended inside** (Relay #1112): tmux's prefix, then `d`, or then Ctrl+z. Both
  could end the worker's tmux server until now. It holds for a view that this connector opened. With tmux 3.4 a
  suspended view goes on by itself, after up to 250 ms without output.
- **A view's session that a killed connector left behind** goes by itself after a minute (Relay #1115): only one without
  a client, and never the last one that holds an agent's windows. Do not run `kill-session` on a `relay-view-…` session
  by hand: if it is that last one, the agent ends with it.
- **A screen that is too large to send whole opens** (Relay #1116). It loses the colors of its upper rows, and rows only
  when its text alone is too large. Its first row says so.
- **A watched pane loses nothing** of what tmux sent when its screen is asked for at that moment (Relay #1111).
- **What stays:** the unit (only the path of the binary in it changes), the state file, the approval, the name, the
  sockets and the form of `status --json`. The risk for the tmux server when the connector crashes or is killed stays
  too, as described for v0.31.3 below.

**The hub first.** The hub runs v0.31.4 before the first worker does. With an older hub, this connector puts a `0` and
an invisible control character into the text of a screen that the Assistant reads; nothing else breaks. A worker that
still has v0.31.3 works with the new hub.

**Roll out one worker at a time**, in the order of the table under [Current inventory](#current-inventory):

1. **Note the tmux server, close the Full tmux views of this worker in the browser, and leave its watched panes.** This
   holds before every restart of the connector, with any release. A restart ends the tmux clients of both, and that can
   end the tmux server with every session on it: even the newer connectors wait for tmux's answer for at most 2 seconds.
   **Before anything is closed or left,** ask on the worker, as the execution user:

   ```sh
   systemctl --user show relay-connector-<UUID>.service -p KillMode
   tmux list-sessions -F '#{pid} #{start_time}'
   tmux list-clients -F '#{client_control_mode} #{session_name}'
   ```

   The first command says how the panes have to be left. The second one prints the tmux server, the same line once for
   each session. Note that line: it has to be the same one until the end. If the lines differ, stop. In what the third
   command prints, a Full tmux view is a line with a `relay-view-` session, and Relay's client for a watched pane is a
   line that begins with `1`. Each worker has one tmux server, on the default socket; on a host with more sockets, ask
   each one with `tmux -S <socket>`. Where tmux finds no server, there is nothing to note, to close or to leave.

   **Then leave the watched panes** in Relay, for a page without a terminal:

   - **With `KillMode=control-group`** the worker still runs a connector before v0.31.3, which ends its client at once
     when a pane is left, whatever tmux is doing. Best is a moment without a watched pane: then none has to be left.
     Otherwise leave one pane at a time, and not for the next pane. Leave it only once its screen has appeared, and
     while nothing prints in **any** window of its tmux session: output in any of them counts, not only in the pane
     itself. After each one, the second command must still print the line you noted, and no other one.
   - **With `KillMode=mixed`** they can be left in any order, each once its screen has appeared.

   **Close the Full tmux views** in the browser. Do not detach or suspend inside one, because a connector before v0.31.4
   opened it.

   Go on when the third command prints neither of these two kinds of line, and the second one still prints the line you
   noted and no other one. If it prints another one, stop, and look at the agents on this worker: their tmux server
   ended. A new one can have the old names and screens, because tmux-continuum restores them.
2. **Converge this worker** as in [Converge one worker](#converge-one-worker), with
   `~/.ailab-converge/artifacts/relay-connector/v0.31.4/relay-connector-linux-amd64` as `relay_connector_source`. After
   the `--check` run and right before the real one, ask as in step 1 once more: somebody may have opened a view or a
   pane. The role restarts the connector once: a short gap in the console.
3. **Look at it.** `/opt/relay/connector/<sha>/relay-connector --state <state file> status --json`, with the amd64 hash
   above as `<sha>`, says `"state": "fresh"` at the top level, and inside `"status"` it says `"connected": true` and
   `"version": "0.31.4"`. `systemctl --user show relay-connector-<UUID>.service -p KillMode` says `KillMode=mixed`, and
   the tmux server is the one noted.

   **The next worker begins only when all of this holds.** Otherwise stop, and converge no other worker: the connector
   does not come back, it reports another version, or the tmux server is another one. In the last case look at the
   agents on this worker first. Their sessions ended, also when the old names and screens are there again.

Detaching and suspending inside a Full tmux view are not tried on a worker: a fault there ends every session on it. They
are tried with the released file in a container with the workers' tmux, before the first worker is converged.

**Roll back** to v0.31.3 with one change on main: `relay_connector_release` in
`ansible/roles/relay_connector/defaults/main.yml` gets that version and the three values below. Nothing else changes,
this page neither: `scripts/tests/test_relay_connector_release.py` accepts the pin of this release and that of the one
below. The owner approves a change of that file, as for every pin, so the way back waits for that yes. Then converge one
worker at a time, as in steps 1 to 3, with the binary, the version and the hash of v0.31.3. So here too, the worker's
Full tmux views are closed in the browser and its watched panes are left before the restart. From then on, what is said
of Full tmux views under v0.31.3 holds there again. The hub can stay on v0.31.4. If it goes back too, the connectors go
first.

**Relay v0.31.3** (release workflow run 221360, 2026-12-31, source
`45ff4081d1155bf2960bd1c3cb9d2a5a13a3eda9`), the previous connector release and the rollback target:

| Field | Pin |
|---|---|
| Source | `45ff4081d1155bf2960bd1c3cb9d2a5a13a3eda9` |
| Linux amd64 SHA-256 | `6f7f0da26391b4ecae25202c05c3b0085989730d65a41258b0a77e951fcaf256` |
| Linux arm64 SHA-256 | `a7ef337109c72efae4c674884a3d285bded950a714d7fbba1457b6b9ca58d596` |

The hashes are those of its run's receipt, `deployment-images-221360.json`. Its binary is
`~/.ailab-converge/artifacts/relay-connector/v0.31.3/relay-connector-linux-amd64` on the controller.

**What changed on a worker with v0.31.3, since v0.10.11:**

- **Leaving a watched pane no longer ends the worker's tmux server** (Relay #1109). The connector ended its own tmux
  client at once, whatever tmux was doing, and at some moments that ended the tmux server with every session on it.
  Now it first waits for tmux's answer, and for another client that is just attaching, each for at most 2 seconds.
  Where tmux takes longer, the old risk is still there.
- **The unit says `KillMode=mixed`.** A stop signals the connector alone. It ends its tmux clients itself, all together
  and within about 7 seconds (`TimeoutStopSec` is 15), and systemd kills what is left of them. The template follows the
  pin, so an older pin keeps `control-group`.
- **Not covered: a connector that crashes or is killed** (by the watchdog or `MemoryMax`, for example). It cannot end
  its tmux clients in an orderly way, so that moment carries the old risk for the tmux server. systemd kills those
  clients as soon as the connector is gone (checked with systemd 257), at the latest after `TimeoutStopSec`, and starts
  the connector again 10 seconds later.
- **The log often says what tmux said** when a watched pane or a Full tmux view ends because a tmux command failed. Some
  failures still come without it: an input, a paste, a resize or a capture of the screen that tmux refused, and some
  steps of a Full tmux view. At every start the log also names a unit that still has `KillMode=control-group`; the role
  writes the unit together with the binary, so a converged worker never logs that.
- **`HTTPS_PROXY` and `NO_PROXY` now count for the connection that carries the panes too**, and so do `https_proxy` and
  `no_proxy`. The role writes none of the four, so nothing changes on a worker where `systemctl --user show-environment`
  lists none of them. A proxy is `http://host:port`; without a port it means port 80. An `https://` proxy, or one with a
  login, a path or a query, is an error.
- **What stays:** the state file (either connector reads what the other one wrote), the approval, the name, the sockets
  and what `status --json` says. The connector and the hub can be updated in either order.

**Full tmux views of this connector:** close them in the browser. Do not suspend one (tmux's prefix, then Ctrl+z): that
ends the tmux server every time. Do not detach inside one either (tmux's prefix, then `d`) or from the worker
(`detach-client`): that can still end the server. v0.31.4 repairs both.

**Relay v0.10.11** (release workflow run 145909, 2026-11-22, source
`12ea8d52cda75fe67519ffd700c5e43ea9116ef0`), the connector release before that one:

| Field | Pin |
|---|---|
| Source | `12ea8d52cda75fe67519ffd700c5e43ea9116ef0` |
| Linux amd64 SHA-256 | `a2a0b34104440a421781b43affbadee91db0a514c500fac429282b1269870a48` |
| Linux arm64 SHA-256 | `13e9e4da9b4e5f6ea713d8933ad97d134b7c9b41c9ec078b8a7bc401bfa70d55` |

The pins were checked on 2026-11-23 against the release's `manifest.json`, `SHA256SUMS` and the downloaded
binaries; the amd64 binary reports `relay-connector 0.10.11`, the arm64 one was checked by hash only (no worker runs
arm64). The relay-bus skill and the unit are unchanged since v0.10.10.

**What v0.10.11 changes** (Relay #575, #576, #580, "Claude Code state"): for a pane running Claude Code, the
connector reads Claude Code's session file (`<config>/sessions/<pid>.json`, internal, checked against 2.1.330) and
sends its state with the pane's terminal sample: Working, Idle, or waiting for a decision (a permission question)
or an answer. It finds the Claude process among the pane's foreground processes and reads the file only as a regular
file of its own account, at most 64 KiB, never following a link, within 1 s per pass. A missing, unreadable or
ambiguous session sends no state, and the console falls back to the terminal evidence of v0.10.10. No migration.

**Roll out as for v0.10.10** (below): the connector first, one worker at a time, with the v0.10.11 binary at
`~/.ailab-converge/artifacts/relay-connector/v0.10.11/relay-connector-linux-amd64` as `relay_connector_source`; then
the hub pin. Mixed versions are safe both ways: a v0.10.10 hub ignores the Claude Code state, and a v0.10.10
connector sends none. **Roll back** by repinning v0.10.10 (below) and converging.

**Relay v0.10.10** (release workflow run 145785, 2026-11-22, source
`716c2ed8a8090cd5b38799adb39d99cf89550026`), the connector release before that one:

| Field | Pin |
|---|---|
| Source | `716c2ed8a8090cd5b38799adb39d99cf89550026` |
| Linux amd64 SHA-256 | `e213a063444d376662adcd5cf981d30078c1ea4750fd36830a1c34a4cac25187` |
| Linux arm64 SHA-256 | `f06551fbb95752b8ef992b60bb09065f5445d5930e812d207e68fd0131aec24d` |

The pins were checked on 2026-11-22 against the release's `manifest.json`, `SHA256SUMS` and the downloaded
binaries; the amd64 binary reports `relay-connector 0.10.10`. The arm64 binary was checked by hash only: no
worker runs arm64. The relay-bus skill is unchanged (its pins are
those of v0.9.1, below), and so is the unit: the connector's unit generator did not change since v0.9.0.

**What v0.10.10 changes** (Relay #573, "truthful agent state"): the console shows an agent's activity only
as observed. A connector that sees the hub advertise `activity` sends, every 10 s, each pane's terminal
sample: how long ago the terminal last received output (a write proven by the terminal's own times) and
for how long at least it has been quiet. The hub keeps the samples in memory and derives the state it shows
(Output observed, Quiet, No signal with its reason, Offline) with its source and age. No migration.

**Roll out the connector first**, one worker at a time (dev-worker-1, then -2, -3 and -4), then the hub
pin, which is its own pull request. Each worker is converged as in [Converge one worker](#converge-one-worker),
with the v0.10.10 binary at `~/.ailab-converge/artifacts/relay-connector/v0.10.10/relay-connector-linux-amd64`
passed as `-e relay_connector_source=…`. Mixed versions are safe both ways: a v0.10.10 connector sends no
samples to a hub that does not advertise `activity`, and an older connector shows "No signal: update the
connector" on the new hub. The converge restarts the connector service (a short gap on the bus and in the
console); it never restarts an agent or a tmux server. On each worker, check that
`relay-connector status --json` is fresh and connected. **Roll back** by repinning v0.9.0 (below) and
converging; against a v0.10.10 hub, a v0.9.0 connector's agents then show "No signal: update the
connector", as expected.

**Relay v0.9.1** (release workflow run 120886, 2026-11-04, source
`a53a3ee8786c1af3dd258106f18387eface4b7d0`) changed the hub and the relay-bus skill only; the
connector stayed on the v0.9.0 pin below until v0.10.10 (above). The hub image is
`sha256:b2c269e787243b01acf2893faec5d69ad4fde76fed510ee33b323e899808cbce`, and the skill pins are
`relay-bus-SKILL.md` `9994513bbeb50f28ff4bd7b5688a003499bc17c59c941b1fbaeaf51e676a90d3` and
`relay-bus.py` `7f570a08c892c67a84f3e94f9f01be6252ba2128d8da36aa6d3ccb65bc73b89d`. These were checked
against the release's `manifest.json`, `SHA256SUMS`, `deployment-images-120886.json`, the downloaded
files and the tagged sources. What it changes:

- **The Claude Code inbox hook finds the agent's identity** (Relay #204). Claude Code runs the hook
  outside the agent's shell, so v0.9.0's hook only ever looked at the `default` identity, and every
  agent had connected under its own: a Claude Code agent was never told about waiting messages. With
  no identity given, the hook now watches every identity stored for the user whose agent reported a
  Claude Code harness, plus `default`, and names each. The hub reports that harness in
  `/agent/v1/inbox` for keys stored before the helper recorded it, so existing keys need no rename.
  The skill now asks agents to keep one stable identity named after their harness (`claude-code`,
  `codex`), so a new session reuses its key instead of asking for a new approval.
- **The collapsed navigation rail fits its longest label**, Conversations (Relay #206).

Roll out the hub first (Flux), then `just relay-agent-skill` one worker at a time. The hook command
does not change, and no connector converge is needed.

The connector release before v0.10.10 is the v0.9.0 connector manifest from Relay release
[v0.9.0](https://git.chifor.me/cchifor/relay/releases/tag/v0.9.0) (release
workflow run 120163, 2026-11-04). The upgraded hub serves the same manifest at
`https://relay.chifor.me/downloads/connector/v0.9.0/manifest.json`:

| Field | Pin |
|---|---|
| Source | `e71399f29c68d1a19cb6594dad4c1d125624b14e` |
| Linux amd64 SHA-256 | `402f8d36bfa24469c92617937b009ddbfa656aeba62bf7bfd202a31f8b0e97d1` |
| Linux arm64 SHA-256 | `d675fc3ccf1a94ee1324affefc77c5e9568ade78d193d9a160d9bd61489f532a` |
| relay-bus `SKILL.md` SHA-256 | `a515392d9352a1bf82a46981b1b4ab52a0b788a1033178862a9f37c0e93f0fe2` |
| relay-bus `relay-bus.py` SHA-256 | `e86983b9a879e425a6cc6cf56f895d4bf71bf14b6edb8606122582c318cd3986` |

These pins were checked on 2026-11-04 against four sources, and all agree:
- the release's `manifest.json`;
- `SHA256SUMS`;
- the downloaded files;
- for the skill, the tagged `packages/agent-skill` sources.

`deployment-images-120163.json` names the same source commit and records the hub image digest
(`sha256:d16ff16eeaa99e23ff0144c8a7bf47d0201acb33940fa81b46d7ad4d3327f5cc`).

**What v0.9.0 changes.** v0.8.1 was a version on Relay's main branch and was never tagged; v0.9.0 carries it. The
full plan is `docs/plans/2026-11-03-agent-bus-skill/plan.md` in the relay repository.

- **Terminal Chat is gone.** The connector no longer reads agents' transcripts, so the hub needs no
  `RELAY_TERMINAL_CHAT`.
- **The tmux messaging path is gone.**
  - Migration 055 closes tmux sessions and revokes their principals.
  - The connector keeps `mcp` and `inbox-hint` only as hidden stubs that exit 0, so a hook that is
    still loaded never blocks a prompt. The new preflight
    ([Claude Code messaging](#claude-code-messaging)) still refuses this pin while the old hook is
    installed.
- **Agents join the bus with a key** through the `relay-bus` skill ([The relay-bus skill](#the-relay-bus-skill)).
  - Migration 056 adds agent keys and their requests.
  - Keys are issued by device grant (an admin approves the agent's code) or created in the console. Both live
    under Settings > Agent communication > Agent keys.
- **Connector hardening.** The connector:
  - streams only watched panes, fairly, over slow links;
  - isolates a pane's or a command's failure from the rest;
  - posts discovery only when it changed;
  - pastes bulk input through one tmux buffer;
  - reports health in the heartbeat and `relay-connector status --json`.
- **The connector needs tmux 3.2 or later**, because every tmux command passes `-N`, so the connector never
  starts a tmux server. The dev-workers run tmux 3.4.
- **The unit changes:**
  - `Type=notify` with `WatchdogSec=60`;
  - `Restart=always`;
  - limits `MemoryMax=1G`, `TasksMax=1024` and `LimitNOFILE=8192`, sized by a soak with 500 agents and
    64 Full tmux views.

  Changing the unit makes the role restart the connector service. `KillMode=control-group` covers only
  the connector and its own tmux clients, not the agents' tmux servers, as qualified under a real
  `systemd --user`. How a tmux client ends can still matter to its tmux server, so before every
  restart, with any connector, the worker's Full tmux views are closed and its watched panes are
  left (step 1 of the roll out at the top).

**Roll out in this order**, and stop at any step whose check fails. No agent or tmux session is ever restarted.

1. **Confirm the old hook is gone.** Check that dev-worker-1, -2 and -3 converged with
   `relay_connector_claude_messaging: absent`, with no `inbox-hint` entry in `~/.claude/settings.json` and no
   `relay` MCP server. Verified on 2026-11-04 for all four workers.
2. **Deploy the hub.** Flux applies the hub. The `migrate` init container takes its pre-migration dump and runs
   055 and 056, each committed separately. Check:
   - the schema is 56;
   - the pod is Ready;
   - `/agent/skill.md` answers with `text/markdown`, and `/agent/x` answers 404, not HTML.

   If 056 fails, 055 stays committed. At that point the database is at schema 55, 055 has already
   closed the tmux sessions and revoked their principals, and the old v0.8.0 pod keeps serving a
   schema its restore fence does not accept. Do not deploy v0.8.0 again. Either fix forward by keeping
   the rollout stopped and rerunning the unchanged migrations under their lock, or do the full restore
   under "A real hub rollback" below.
3. **Smoke the v0.9 hub with the v0.8 connectors** still running: Agent pane, Full tmux view, input and uploads.
4. **Converge the connector one worker at a time.** Start with dev-worker-1, then -2, -3 and -4. On each, check
   that `relay-connector status --json` is fresh and connected and that the host's health appears in
   Agents > host details.
5. **Apply the skill role** (`just relay-agent-skill`) on each worker.

**Rolling back.** Forward fixes are the default. v0.8.0's restore fence needs exactly schema 54, so a v0.8.0 hub
cannot run against schema 56.
- **Connectors** can go back to v0.8.0 on their own: repin `relay_connector_release` and converge. The
  unit template follows the pin, so a v0.8.0 pin gets back its `Type=simple` unit, without the watchdog or
  the limits; v0.8.0 never sends `READY=1`. A v0.8 connector works against the v0.9 hub, as qualified in
  both directions. Keep `relay_connector_claude_messaging: absent`.
- **The skill hook** stays inert against an old hub. `relay_agent_skill_state: absent` removes it and the skill
  files.
- **A real hub rollback:**
  1. Stop issuance with `RELAY_AGENT_KEY_ISSUANCE=0`.
  2. Revoke every key, then restart the hub.
  3. Restore the pre-migration dump with the v0.8.0 image, using v0.8.0's own recovery tooling.

  Data written since the deploy is lost.

**v0.8.0** (2026-11-03, run 118693) added the Conversations page, the tmux messaging path and read-only terminal
Chat; v0.9.0 removes the last two. Its pins, for the rollbacks above:

| Field | v0.8.0 pin |
|---|---|
| Source | `04960c3b7267b5d9e5f82f1ad0f42451c22321b7` |
| Linux amd64 SHA-256 | `072fe6c4db6ff88eabb50ba27cca2c7657fb896af7601fcdc3a035a32c5126c9` |
| Linux arm64 SHA-256 | `965d47866d48ff598f7b1444011a84d2c1a14e0c0a290fba1056b3804a3e0ae4` |
| Hub image | `registry.chifor.me/relay/control-plane@sha256:f2c3e1be224cdc54c4371af1b5d4d81937da9b5b5d22678f8e337c024daa6aef` |

**What v0.7.7 changed for connectors** (v0.7.4 and v0.7.5 changed only the hub
image; v0.7.6 was tagged but never published, so v0.7.7 carries it):

- **Agent messaging with communication only**
  ([Relay #166](https://git.chifor.me/cchifor/relay/pulls/166)). Until now, the
  connector's agent-control loop called `/question-replies` on every cycle. That route
  exists only with `RELAY_AGENT_CONTROL_PLANE`, so the cycle aborted on a 404 and never
  reached `/end`, and ended sessions stayed open. A v0.7.7 hub advertises
  `controlPlane: false`, and the v0.7.7 connector then skips the control-plane calls
  but still posts `/end`. An older connector keeps the old behaviour against a v0.7.7
  hub; nothing regresses.
- **UTF-8 tmux output whatever the locale**
  ([Relay #168](https://git.chifor.me/cchifor/relay/pulls/168)). Every tmux call passes
  `-u`. The dev-workers' services already run with `LANG=C.UTF-8`, so this only
  matters on hosts without a locale.
- **Hub only:** dependency-safe message retention
  ([Relay #167](https://git.chifor.me/cchifor/relay/pulls/167), migration 052). Row
  deletion stays off unless `RELAY_MESSAGE_ROW_RETENTION=1`, which this estate does not
  set; bodies are still cleared after 30 days as before.

Rolling the hub back from v0.7.7 to v0.7.5 is an image revert. Migration 052 only adds
a table and indexes. The v0.7.5 migrator applies just its own unrecorded files, and
nothing in v0.7.5 reads the new objects.

Earlier releases, for reference:

[Relay #161](https://git.chifor.me/cchifor/relay/pulls/161) describes what v0.7.3 adds;
[Relay #159](https://git.chifor.me/cchifor/relay/pulls/159) describes v0.7.2, which it
builds on. In summary:

- **Identity across tmux server restarts (v0.7.2).** A reboot reattaches each
  restored pane to its existing agent. Agents whose panes are gone are removed.
- **Server-scoped tombstones (v0.7.2, schema 51).** A deleted agent's tombstone
  matches only its own tmux server instance and is pruned once that server ends.
- **Pane observer restart (v0.7.2)** and **byte-exact pane stream (v0.7.1).**
- **Missed scans and per-socket scan states (v0.7.3).** An online agent whose pane
  the server still lists survives 20 s of missed scans. A socket whose tmux listing
  failed leaves its agents as they were; four failures in a row report it absent.
- **Explicit panes, client address, dead hosts and "Last seen" (v0.7.3).**
  - Explicitly registered panes stay observed.
  - Rate limits key on the hub's `RELAY_CLIENT_ADDRESS_HEADER` (`cf-connecting-ip`). The
    pending access-request cap is then 20 per client address. The global ceiling of 500
    pending requests across all addresses still applies, and IPv6 addresses are not grouped
    by prefix.
  - A silent host is terminated after 40 s.
  - A reconnect leaves offline agents' last-seen times alone.

Rolling the hub back is only an image revert, with no database restore and no connector
downgrade. v0.7.3 adds no schema change, and a v0.7.2 hub drops the connector's new `scans`
field like any other unknown discovery field. An earlier hub also ignores
`RELAY_CLIENT_ADDRESS_HEADER`, so after a revert Relay's request logs again show
cloudflared's pod address as `remoteAddress`, and rate limits are shared again. For a rollback
to v0.7.1 (schema 51 stays),
each of these was checked on 2026-10-15 against an isolated database:

- v0.7.1's migrator, which knows migrations up to 050, exits cleanly against a
  schema-51 database.
- v0.7.1's tombstone, deletion and broker tests pass on schema 51.
- v0.7.1's real-tmux end-to-end suite passes with the 0.7.2 connector. The v0.7.1
  hub ignores the new start-time, position and server-report fields.

The connector role only changes the content-addressed binary pin, and the service unit
where the pinned release has another one. Its identity checks and activation gates are
unchanged.

Obtain the versioned binary on the controller from that reviewed release and
compare the manifest/source/digest. Pass its local absolute path; workers never
build, fetch `latest` or replace a global binary. SHA-256 binds the reviewed
bytes, not an independent publisher signature. Future upgrades change the
release object through review, including both architecture hashes and source.

Reconcile the current `dev_workers` inventory first. Do not assume the historical
count of four. For each selected worker, record its execution user, architecture,
connector host UUID, state path, service name, selected sockets and linger
status. Keep tokens in their existing private identity file. Use nonsecret
host-scoped variables with this shape:

```yaml
relay_connector_enabled: true
relay_connector_manage_service: false
relay_connector_user: reviewed_execution_user
relay_connector_arch: amd64
relay_connector_source: /absolute/controller/release/relay-connector-linux-amd64
relay_connector_host_id: reviewed-existing-host-uuid
relay_connector_state_file: /absolute/worker/private/connector.json
relay_connector_name: Existing reviewed service name
relay_connector_sockets: ['']  # Must exactly match existing service configuration.
```

The example identity/path values must be replaced, not copied into inventory.
Home and primary group default to the existing passwd/group records, including
nonstandard account homes and group names; explicit overrides are for reviewed
custom layouts. The role resolves these facts before validating paths.
The service filename is `relay-connector-<host UUID>.service`; it matches Relay's
installer convention. The existing state must be a regular single-link 0600
file owned by that execution user, with the exact origin, explicit approved phase, account,
name and sockets. A missing or mismatched identity fails; use the normal reviewed
enrollment flow separately for a new installation. Phase-less legacy state is
unsupported by this role; establish approval through the existing connector/hub
workflow before adoption rather than inferring it from a missing field. Do not copy a worker token
into Ansible variables, logs or operator handoff files.

## Current inventory

Each worker has its pin in `ansible/host_vars/<worker>.yml`. The pins record each
identity's `service` block as read back on the host. The owner approved the account-scope
identities of dev-worker-1 to -4 in Relay on 2026-10-14 at 13:33 UTC, before the pins merged. Those of
dev-worker-5 and -6 were approved on 2026-12-31 at 20:11 and 20:12 UTC, that of dev-operator on 2027-01-01 at
11:59 UTC. Each identity's local `phase` was `approved` before its pin merged, so the role's phase check passes. The
installed version is whatever the role last applied (`/opt/relay/connector/applied-<UUID>.json`), not this table.
`scripts/tests/test_relay_connector_hosts.py` holds the pins and this table together.

| Worker | Installation UUID | State file | Sockets | Origin of the installation |
|---|---|---|---|---|
| dev-worker-1 | `b3b1be1a-…` | `~/.config/relay-connector/connector.json` | `['']` (default) | migrated from the v0.1.0 pane runner `relay-connector.service`; that unit file was removed |
| dev-worker-2 | `14123362-…` | `~/.local/state/relay/f765a05a957da5b4/connector.json` | `['']` (default) | new 2026-10-14 |
| dev-worker-3 | `47405392-…` | `~/.local/state/relay/relay.chifor.me/connector.json` | `['']` (default) | migrated from the v0.2.2 `join` runner in tmux session `relay-chifor` (removed) |
| dev-worker-4 | `a7366b7a-…` | `~/.local/state/relay/f765a05a957da5b4/connector.json` | `['/tmp/tmux-1000/default']` | service mode since 2026-10-04. Its install recorded the default socket's explicit path |
| dev-worker-5 | `95347d33-…` | `~/.local/state/relay/f765a05a957da5b4/connector.json` | `['']` (default) | new 2026-12-31 |
| dev-worker-6 | `2dcb4728-…` | `~/.local/state/relay/f765a05a957da5b4/connector.json` | `['']` (default) | new 2026-12-31 |
| dev-operator | `4a1163be-…` | `~/.local/state/relay/f765a05a957da5b4/connector.json` | `['']` (default) | new 2027-01-01, in the account `relay-connector` ([below](#the-operator-vm)) |

dev-worker-1 and dev-worker-3 kept their original state paths: `service install --state` on the
existing identity keeps the UUID and credential, and only the scope change needed a fresh approval.
A migration is finished only when no legacy runner is running and nothing can start one on that
state file again. For a legacy unit, run these as the execution user, in order:

1. `systemctl --user disable --now <legacy>.service`;
2. confirm that `systemctl --user is-active <legacy>.service` prints `inactive` and that
   `pgrep -af relay-connector` lists only the new `serve` process. Deleting or disabling a unit
   does not stop a runner that is already running;
3. delete the unit file and run `systemctl --user daemon-reload`. A disabled unit can still be
   started.

Then restart the new `relay-connector-<UUID>.service`, so it is the one holding the state lock.
For a detached tmux session that runs the connector (the pre-v0.3.0 workflow), stop the connector
process inside it, check the pane is an idle shell, and kill the session. tmux-continuum restores
a leftover session after every reboot as an empty shell, so also check that the next resurrect save
no longer lists it.

The controller binary lives in the WSL converge clone's sibling directory,
`~/.ailab-converge/artifacts/relay-connector/v<version>/relay-connector-linux-amd64`, fetched on
Windows (WSL has no internet) and checked against the pinned SHA-256. Pass it with
`-e relay_connector_source=…`; it is not committed.

## Enrol a new host

The role adopts an identity and never makes one. A new host gets its identity once, with the pinned connector's own
`service install`, and a Relay administrator approves it. Do one host at a time, and use the pinned binary from the
start: the hub's `/downloads/connector/` holds only the connector of the hub's own release, so the file comes from the
pinned release in the forge. A connected host shares the tmux sessions of the account on the configured sockets.

1. **The binary.** On the controller, `sha256sum` of the file named above must print the pinned amd64 hash: `<sha>`
   below, with all its 64 characters. Put it where the role puts it, from `ansible/`:

   ```sh
   ansible <host> -b -m ansible.builtin.file -a "path=/opt/relay/connector/<sha> state=directory owner=root group=root mode=0755"
   ansible <host> -b -m ansible.builtin.copy -a "src=<file> dest=/opt/relay/connector/<sha>/relay-connector owner=root group=root mode=0755"
   ```

   On the host, `sha256sum /opt/relay/connector/<sha>/relay-connector` prints `<sha>` again. Do not start it otherwise.
2. **What the host needs**, read as the execution user: `tmux -V` says 3.2 or later, `loginctl show-user "$USER"
   --property=Linger --value` says `yes`, `systemctl --user is-system-running` answers `running` or `degraded`,
   `curl -sS https://relay.chifor.me/health` answers `{"status":"ok"}` and not the edge's 403 page, and
   `ls ~/.local/state/relay ~/.config/relay-connector` finds neither directory (an identity that is there is adopted,
   not replaced).
3. **What Relay needs:** Settings > Connect > "Anonymous host requests" is "Allow". With "Require a connect code", an
   operator or administrator gets a code first (Connect host > Linux host > "Get connect code"; it is good for 15
   minutes). As the execution user, `/opt/relay/connector/<sha>/relay-connector claim save --url https://relay.chifor.me`
   asks for it without showing it and prints the path of its file, which step 4 needs. Without a code `service install`
   still ends well, and the journal says "This Relay takes new hosts only with a connect code from the console"; the
   connector asks again every 5 minutes.
4. **Ask**, as the execution user, with one of the two:

   ```sh
   # "Allow":
   /opt/relay/connector/<sha>/relay-connector service install --url https://relay.chifor.me --name <host>
   # "Require a connect code":
   /opt/relay/connector/<sha>/relay-connector service install --url https://relay.chifor.me --name <host> --claim-file <path that claim save printed>
   ```

   It prints the unit `relay-connector-<UUID>.service`, the state file and "Boot persistence verified". The UUID is the
   installation id. The credential stays in the state file (0600) and is never printed.
5. **Approve**, as a Relay administrator, at `https://relay.chifor.me/#/fleet?selected=host:<UUID>` (the connector prints
   the same page without the host). Compare the installation id with the one of step 4, and the account and the sockets with
   the `service` block of the state file (the second command of step 6), then "Approve host…" and "Approve host". A request
   expires after 24 hours; the connector then asks again by itself, for 7 days, with the same installation id. When its
   journal says "No approval in 7 days", a restart of the unit (`systemctl --user restart relay-connector-<UUID>.service`)
   asks again. The requests of dev-worker-5 and -6 and of dev-operator were approved without the browser, with
   `approve-host` ([relay.md](relay.md#operator-automation-identity-just-in-time-admin-2026-11-16), "Approving a host an
   owner decision names"), under decisions for these names alone, which were taken out again.
6. **Check**, as the execution user:

   ```sh
   /opt/relay/connector/<sha>/relay-connector --state <state file> status --json | jq -c '{state, connected: .status.connected, version: .status.version}'
   jq -c '{id, phase, service}' <state file>
   ```

   The first says `fresh`, `true` and the pinned version, the second `approved` with the name, the sockets and the
   account. Never print the whole state file: it holds the credential.
7. **Pin:** the UUID goes into `ansible/host_vars/<host>.yml` and the table above. Once that is merged, converge as below.
   The first converge finds the unit as the role writes it, and changes at most its mode or its directory's. It restarts
   the connector once all the same, because the role has no receipt of this host yet. The state file stays as it is, and
   a second converge reports `changed=0`. If `--check --diff` shows a line of the unit, stop there: `service install`
   writes a proxy from its environment or its options into the unit, and a CA bundle, and the role's unit has neither.

**Back out** at any step: `/opt/relay/connector/<sha>/relay-connector --state <state file> service uninstall`, as the
execution user, stops and removes the unit and keeps the identity. After step 7, first take the block out of
`ansible/host_vars/<host>.yml` and the row out of the table, in one request, and uninstall when it is merged; a converge
would install the unit again. In Relay, "Block…" refuses a request that waits, and "Revoke…" cuts an approved host off;
"Unblock host" there makes a new request of the same identity. A new identity starts with the state directory removed.

### The operator VM

The connector of `dev-operator` runs in a Linux account of its own, `relay-connector`, and shares the tmux sessions of the
account on the configured sockets. The account has no tmux session, so Fleet shows the machine as connected and without
sessions. `relay-connectors.yml` has a play for it that makes the account: no password, no login shell, no other group, a
private home `/var/lib/relay-connector`, linger, and no entry to the interactive user's home, `/workspace` or tmux
sockets. tmux keeps its sockets in a folder of the interactive user with mode 0700, and the play checks that folder when
it is there.

On every run, with `--check` too once the account is there, the play checks as the account that it has no such entry and
no other group, and that no process of the account has one. With `--check` it also fails for an entry or a group that the
next run without it takes away. A process keeps the groups it was started with, so the user manager can still have a group
that the play has taken from the account. The play then fails and names the process. Run `systemctl restart user@<uid of
relay-connector>.service` as root, which restarts the connector too, and then the play again. This advice comes only when
the account's own groups are right. If the line `groups:` comes instead, compare the groups it prints with
`id relay-connector` as root.

- **`id` shows other groups too:** somebody has changed the account by hand, and a person looks why. Restart nothing before
  that: a restart would give the connector those groups.
- **`id` shows `relay-connector` alone:** the account is right, and the groups are those of the play's own process, which
  sudo started. Run the play again. If the line comes again, look for `preserve_groups` in the sudoers files. No service
  needs a restart for it.

With the line `cannot read the status of process 1` the play could not look at the processes: see how `/proc` is mounted
(`findmnt /proc`), and run the play again when the account can read `/proc/1/status`.

In this order: the play, the enrolment, the approval, what the host says is read back, and then the pin.

1. **The account first.** Before the enrolment, from `ansible/`: `ansible-playbook relay-connectors.yml --limit
   dev-operator --check --diff`, then without `--check`. Without a pin the play only sets up the account, with its home, its
   two ACL entries and linger, and the role does nothing, so it needs no binary. The first run warns that Ansible made
   `.ansible/tmp` in the account's home; that is all right. A second run reports `changed=0`.
2. **Then steps 1 to 4 above**, with `relay-connector` as the execution user. It has no login. Open a shell for them, from
   a directory that the account may enter, and leave it with `exit`:

   ```sh
   cd /
   sudo -H -u relay-connector env XDG_RUNTIME_DIR=/run/user/$(id -u relay-connector) bash
   ```

   The account in Relay's request is `relay-connector`. The journal of the unit is read with
   `sudo journalctl _SYSTEMD_USER_UNIT=relay-connector-<UUID>.service`, because the account is a system account.
3. **Approve** and **check** as in steps 5 and 6 above. A new installation of this host needs a new approval; the decision
   for the first one has been taken out.
4. **The pin** goes into `ansible/host_vars/dev-operator.yml` without `relay_connector_user`: the play names the account.

**Back out:** as above, which keeps the identity. **Never by a revert of the request that brought the pin**, ailab#3065: it
took the approval's entry out of `APPROVE_DECISIONS` as well, and a revert would bring that back. Take the block and the
row out in a new request and leave the list empty. To take the account away too, in this order:

1. If the host was approved, revoke it in Fleet ("Revoke…"). A request that still waits is refused there with "Block…".
2. Take the play out of `relay-connectors.yml` and the pin out of `ansible/host_vars/dev-operator.yml` and of the table, in
   one request, and wait until it is merged. The tests that hold the play go with it (`test_dev_operator_role`).
3. As root: `setfacl -n -x u:relay-connector /home/c4 /workspace` (`-n` leaves the mask as it is), `loginctl disable-linger
   relay-connector`, `systemctl stop user@<uid of relay-connector>.service` and `userdel -r relay-connector`.

`/home/c4` is the home of `dev_worker_admin_user`. `userdel -r` removes the connector's identity and state with the
account's home, so a later connection is a new enrolment.

## Converge one worker

On the existing Ansible control node, use its normal reviewed inventory:

```sh
cd ansible
ansible-playbook relay-connectors.yml --limit <reviewed-worker> -e @<host-vars-file> --check --diff
ansible-playbook relay-connectors.yml --limit <reviewed-worker> -e @<host-vars-file> --diff
```

Every run of this playbook names its host with `--limit`. Without it the run goes to every pinned dev-worker and to
[the operator VM](#the-operator-vm).

Staging requires a reachable user manager and the selected connector service
inactive/dead with no pending job. It never stops a running service for you.
For an intentional online upgrade, review the reconnect window, do step 1 of the roll out
under [Release and inventory](#release-and-inventory), set
`relay_connector_manage_service: true` and rerun. Linger must already be enabled
by the worker account bootstrap; the role checks it and never silently grants it.
Only the selected service is enabled/restarted. Tmux sessions, other connectors,
router renderers and credentials are preserved.

The role verifies controller and installed hashes, native architecture and
`--version`; installs root-owned content-addressed artifacts; and uses the
current connector's unit hardening and `serve` command. Network readiness uses
the connector's reconnection loop and service restart policy, not a system-only
network target in the user manager. The effective unit must
be the managed file without drop-in overrides. An applied nonsecret unit revision
is written only after successful service activation. It makes a later activation
of staged files and a retry after interrupted restart converge correctly.
Unchanged managed reruns do not restart the connector. `--check` never reloads,
enables or starts services and does not record an applied revision.

Confirm `systemctl --user is-enabled/status` as the execution user, the installed
hash/version, `loginctl show-user <uid> --property=Linger`, and a fresh Relay hub
heartbeat under the same host UUID with the expected account, sockets, version
and linger metadata. Check actual terminal reconnect and logout/reboot
persistence in the rollout window. The applied revision is a convergence receipt,
not proof of a live authenticated heartbeat or production acceptance.

Rollback repins a previously reviewed compatible binary/source and reapplies;
never restore an old identity file or clear hub blocks. Keep the previous binary
until rollback qualification completes, then delete obsolete artifacts. Full
decommission uses the existing host revoke/drain and service uninstall workflow;
turning this role off only disables reconciliation.

## Claude Code messaging

**Being retired (2026-11-03).** Relay is replacing this path with a skill that any agent can load,
authenticated by a per-agent key that an admin approves. Relay v0.9.0 removes the connector's
messaging path. It keeps `mcp` and `inbox-hint` only as hidden, deprecated stubs that exit 0 (`mcp`
prints one line to stderr). A hook or MCP entry that is still loaded therefore never sees clap's
exit code 2 for an unknown subcommand, and Claude Code blocks a prompt when a `UserPromptSubmit`
hook exits 2. The stubs stay until every Claude session that was running when the hook was
installed has exited. Even so, dev-worker-1, -2 and -3 are set to `absent`, and every worker must
converge with `absent` **before** it gets a v0.9.0 or later connector, so that no stale entry
outlives the stubs. No agent had enrolled through this path, so nothing is lost. The section below
describes the role as it stands until the cleanup after v0.9.0 removes it.

The role enforces that order (`tasks/legacy_hook_preflight.yml`). A `relay_connector_release` pin
of 0.9.0 or later is refused, before anything on the worker changes and whatever
`relay_connector_claude_messaging` says, while the user's `~/.claude/settings.json` still holds the
old hook. It is also refused when that file cannot be read or parsed, because then nobody can tell.
The match is the role's own: only the literal `/…/relay-connector --state /… inbox-hint` entry. The
relay-bus skill's hook (`… relay-bus.py inbox --hook …`, [below](#the-relay-bus-skill)) never trips
it. Converging `absent` and the repin in the same run is refused too: converge `absent` with the
current pin first, check, then repin. `present` with a 0.9.0 or later pin fails as well.

From relay-connector 0.8.0, the Claude Code agents in a worker's tmux can take part in Relay
messaging. `relay_connector_claude_messaging` (`ansible/roles/relay_connector/tasks/claude.yml`)
sets up two things for the execution user. Both point at the pinned, content-addressed binary:

- **The `relay` MCP server.** It runs `relay-connector --state <state file> mcp` over stdio and is
  registered at user scope with the user's own CLI, `claude mcp add-json --scope user relay`. The
  CLI writes `~/.claude.json`. The role only reads that file, because running sessions rewrite it.
  The role does not use `/etc/claude-code/managed-mcp.json`: that file is exclusive and would turn
  off every MCP server the user added.
- **A `UserPromptSubmit` hook** in `~/.claude/settings.json`. It runs
  `relay-connector --state <state file> inbox-hint` before each prompt, with a 2 s timeout
  (`relay_connector_claude_hook_timeout`). `inbox-hint` prints hook JSON, answers within 300 ms
  and never fails the prompt. The role replaces only Relay's entry
  (`files/claude_relay_hook.py`): an entry whose command is exactly
  `/…/relay-connector --state /… inbox-hint`. A command that only mentions Relay, or runs it as
  part of a longer shell command, belongs to the user and stays, like every other key and hook.

A repin moves both to the new binary in the same run: the old MCP entry is removed and added
again, and exactly one Relay hook entry remains.

**Order and failure handling.** Before anything on the worker changes (binary, unit, service),
the role reads `~/.claude.json`, works out the MCP change, starts the CLI as the user
(`claude --version`, with the same environment the change uses) when that change needs it, and
dry-runs the `settings.json` merge
(`tasks/claude_preflight.yml`). The dry run also proves the user can write the change: a
read-only `~/.claude` or `settings.json` fails here. After the binary is verified, the role
changes the MCP server and then writes the hook, as one unit. If any of those steps fails, it puts
the MCP server back through the CLI as it was before the run (it removes a server this run added
and adds back a definition this run removed) and stops with `settings.json` unchanged.

**What a failed run can leave behind.**

- The Claude Code steps run last, so the release steps before them have already happened: the new
  binary and unit are in place and, with `relay_connector_manage_service: true`, the connector
  has restarted on the new release. The MCP server and hook keep pointing at the previous binary,
  which stays installed, until a run succeeds.
- If putting the MCP server back fails as well, the run says so. Check `claude mcp get relay` as
  the user and add the previous definition back with `claude mcp add-json --scope user relay`.
- Claude Code takes no lock on `settings.json`. The helper re-reads it just before its rename and
  redoes the merge if anything changed, but an edit that lands inside that last instant can still
  be lost. The estate's own two mergers, this helper and the relay-bus skill role's, never lose
  each other's change. Each one writes only under an exclusive `flock` on
  `~/.claude/.settings.json.lock` (0600, an empty file that stays), held from its read through its
  rename. A report (`--check`) or a run with nothing to change takes no lock and creates none.
  Whenever a change is due, `--check` included, a lock that could not be taken is refused first: an
  existing lock that is not the user's regular file, readable and writable, or a missing one in a
  directory the user cannot create it in. Both roles' preflight dry runs therefore stop on it before
  anything changes. The dev_worker role's status-line task does not take the lock.

**Turn it on** per worker in `ansible/host_vars/dev-worker-N.yml`, in the same change as a
reviewed 0.8.0 or later `relay_connector_release` pin:

```yaml
relay_connector_claude_messaging: present
```

In this estate dev-worker-1, -2 and -3 ran `present` with the v0.8.0 pin from 2026-11-03 and are
now `absent` (see above). dev-worker-4 runs Codex, which could not join this way, and stays
`unmanaged`.

With an older pin, `present` fails before anything is written. Claude Code must be installed for
the user at `~/.npm-global/bin/claude` (`relay_connector_claude_bin`) whenever the MCP server has to
change; `absent` with nothing registered works without it. Converge with `--check --diff` first;
it reports both changes without making them.

The Claude Code messaging tasks restart nothing: not the connector service, not tmux, not an
agent. A release repin applied in the same run follows the role's normal rules, so with
`relay_connector_manage_service: true` it restarts the managed connector service (and only that).
A Claude session loads its MCP servers and hooks when it starts, so sessions that are already
running join only once they are started again. To confirm, run `claude mcp get relay` as the user and look for the
hook under `/hooks` in a new session.

**Turn it off** with `relay_connector_claude_messaging: absent` and converge. The role removes the
`relay` server and the hook and keeps everything else. `unmanaged`, the default, leaves whatever
is there alone, so going straight from `present` to `unmanaged` leaves both in place.

The run fails before it changes anything if `~/.claude.json` or `settings.json` is not a regular file
(a FIFO, a device, a socket or a directory, there or behind its symlink), if either does not parse,
if `~/.claude.json` is not an object whose `mcpServers` (and `mcpServers.relay`) are objects, or if
the `UserPromptSubmit` hooks in `settings.json` are not in the documented shape. When the hook has
to change, it also fails if a rewrite could not keep the file's metadata: another owner (a symlink
target included), a group the user is not in, a POSIX ACL on the file, or a default ACL on
`~/.claude` that a new file would inherit. A `settings.json` that is already converged is left
alone whatever its owner or ACLs, so it never blocks an unrelated run. Repair the file by hand;
the role never overwrites a file it could not read. The rewrite keeps the mode
and the group. If the file's content or metadata changes between the role's read and its write,
every check and the merge are redone from the new state (up to three times).

Only the exact command the role writes counts as Relay's hook: the literal
`/…/relay-connector --state /… inbox-hint`, single-spaced, with no quoting or shell syntax. A
variant with `;`, `&&`, `|`, redirection, `$(...)` or backticks is left alone as the user's.

## The relay-bus skill

From Relay v0.9.0, any agent on a dev-worker (Claude Code or Codex; the Qwen-based agents run
through Codex) joins Relay's message bus through the **relay-bus skill**, with an agent key that a
person approves. The pin is v0.25.2 (below). `ansible/roles/relay_agent_skill` installs it for the agent
user (`c4`). It is applied by its own playbook, `ansible/relay-agent-skill.yml` (`just relay-agent-skill`),
never by `site.yml`, `just dev-workers` or the daily fleet converge. A host changes only with
`relay_agent_skill_enabled: true`, which all four dev-workers set.

**What v0.25.2 changes** (from v0.9.1; pins in the role defaults, checked on 2026-12-17 against the release's
`manifest.json`, `SHA256SUMS` and downloaded files, and the tagged sources):
- **New: `relay-bus.py watch`.** It waits for new messages, prints one line and exits. Claude Code runs it as a background
  task, and its exit starts a new turn, so an idle agent wakes up. Before it, nothing could do that: the hook below runs
  only when a person submits a prompt, and neither the connector nor the hub wakes anyone.
- `read`, `ack`, `inbox` and the hook retry once after a network error or a 5xx. The hook says "unhandled" where it said
  "unread".
- **Unchanged:** the key and `bus.json` files, the other commands and their JSON answers, and the hook command, which still
  exits 0 with no key, with waiting messages and with the hub down. Agents' own scripts that call `inbox`, `read`, `ack`
  or `send` keep working.
- **Roll out** with step 4 under "Order" below, one worker at a time, with the v0.25.2 assets.
- **Then prompt each agent once** in its own terminal: "read `~/.claude/skills/relay-bus/SKILL.md` again, read your Relay
  inbox, then keep `watch` running as it describes". Installing the skill starts no watcher. Only one watcher runs per
  identity: a second one exits with `watch_in_progress`, so an agent stops its own `watch` copy first.
- **Roll back:** first have each agent stop its watcher (`pgrep -af "relay-bus.py watch"` shows none), because a running
  one keeps waking the session and would then be restarted with a helper that has no `watch`. Then repin v0.9.1 and
  converge with the v0.9.1 assets: `relay-bus-SKILL.md`
  `9994513bbeb50f28ff4bd7b5688a003499bc17c59c941b1fbaeaf51e676a90d3`, `relay-bus.py`
  `7f570a08c892c67a84f3e94f9f01be6252ba2128d8da36aa6d3ccb65bc73b89d`. v0.9.1 ignores the two files the watcher leaves
  beside the key, `<identity>.watch.json` and `<identity>.watch.lock`.

**What `present` installs** (`relay_agent_skill_state`, default `present`):

- `~/.claude/skills/relay-bus/` and `~/.codex/skills/relay-bus/`, each with `SKILL.md` (0644) and
  `relay-bus.py` (0755), owned by the user. They are the release's two skill assets,
  `relay-bus-SKILL.md` (installed under its own name, `SKILL.md`) and `relay-bus.py`. Each sha256 is
  pinned in `relay_agent_skill_release`. The role checks the controller copy before anything on the
  worker changes, the helper checks the bytes it received before it writes them, and the role checks
  the installed file once more.
- `~/.config/relay` and `~/.config/relay/agents`, owned by the user with mode 0700. The role corrects
  an existing mode, but not recursively. `relay-bus.py` refuses either directory otherwise.
- `~/.config/relay/bus.json`, mode 0600: `{"origin": "https://relay.chifor.me"}`
  (`relay_agent_skill_origin`, the hub's `RELAY_URL`).
- One Claude Code `UserPromptSubmit` hook in `~/.claude/settings.json`, with a 3 s timeout
  (`relay_agent_skill_claude_hook_timeout`):

  ```sh
  command -v python3 >/dev/null 2>&1 && python3 "$HOME/.claude/skills/relay-bus/relay-bus.py" inbox --hook 2>/dev/null; exit 0
  ```

  It fails open. Without `python3` or without the helper it prints nothing and exits 0. Python
  exits 2 for a missing script before the helper's own guards run, hence the trailing `exit 0`.
  `inbox --hook` prints the "N unread Relay messages" context only when messages wait. Without a
  key, or on a 401, 429, timeout or an old hub's HTML 404, it prints nothing and exits 0.
  `files/claude_skill_hook.py` merges the hook with the same rules as the connector's helper above,
  under the same lock. Only an entry with exactly this command is the role's; every other hook
  stays. That includes an old `inbox-hint` entry, which only the connector role removes.

**Every write runs as the user, never as root,** and none follows a link. All of the skill's file
changes go through one helper, `files/skill_files.py`, run as the user:

- It reaches every path one component at a time from the home directory. Each directory is opened
  with `O_NOFOLLOW` relative to its parent's descriptor, and each change is made relative to those
  descriptors: create a directory, set a mode, write a fresh temporary file, rename it.
- The paths are `~/.config`, `~/.config/relay`, `agents/`, `~/.claude`, `~/.claude/skills`,
  `~/.codex`, `~/.codex/skills`, both `relay-bus` directories, both trees' skill files and
  `bus.json`. Each must be absent, or a real directory (a regular file for the files) owned by the
  user.
- A symlink, a directory where a file goes, or another user's path is refused, and the run changes
  nothing. The role does not repair ownership as root: fix such a path by hand.
- `validate.yml` dry-runs the helper before anything changes, in check mode too. The helper itself
  checks everything in a first pass before its first change. That pass also proves each change can
  be made: every directory it would create an entry in, remove from or set a mode on must be
  writable for the user, or be one the run itself gives an owner-writable mode, and not on a
  read-only file system. A link that appears later, even on an ancestor, meets the same no-follow
  operations and stops the run instead of being followed.
- For `absent`, both dry runs (the removal and the hook merge) run before the hook is removed. A
  refusal leaves the hook and every file in place.
- The skill files reach the helper as JSON on its stdin, and it checks each one against its pinned
  sha256 before writing.

The role never reads or writes a key file, and it restarts nothing. Claude Code and Codex load
skills, and Claude Code loads hooks, when a session starts, so a running agent picks the skill up in
its next session. Codex has no prompt hook: a Codex agent checks its inbox at turn boundaries, as
`SKILL.md` tells it. `present` also needs `python3` 3.10 or later for the user. The role checks the
`python3` that a privileged run resolves (`/usr/bin/python3` on the workers). The hook resolves
`python3` from the agent's own PATH.

**Release pins (TODO at release).** The defaults hold placeholders that fail validation, so nothing
installs until the deploy PR sets them from the v0.9.0 release:

```yaml
relay_agent_skill_release:
  version: 0.9.0
  sha256:
    relay-bus-SKILL.md: <manifest.json agentSkill.files[asset=relay-bus-SKILL.md].sha256>
    relay-bus.py: <manifest.json agentSkill.files[asset=relay-bus.py].sha256>
```

Check each value against the release's `SHA256SUMS` and the downloaded bytes. Fetch both assets on
Windows from `https://git.chifor.me/cchifor/relay/releases/download/v<version>/<asset>`, as for the
connector binary: the repository is private and WSL has no internet. Put them in
`~/.ailab-converge/artifacts/relay-agent-skill/v<version>/` and pass that directory as
`-e relay_agent_skill_source_dir=…`; it is not committed. Workers never download the skill. The hub's
`/agent/relay-bus.py` serves the same bytes as the release asset, which is a useful cross-check.
`/agent/skill.md` does not: the hub fills its origin section in, so never pin that copy.

**Order.** Each step has a stop condition. Re-check the live facts before each one.

1. **Absent convergence.** On dev-worker-1, -2 and -3, `relay_connector_claude_messaging: absent` has
   converged: `claude mcp get relay` finds no server, `settings.json` has no `inbox-hint` hook, and
   a rerun reports `changed=0`. The connector role refuses a 0.9.0 pin until this holds (above).
2. **Hub.** Flux deploys hub v0.9.0. Its migrations run, the schema is 56 and the pod is healthy.
3. **Connectors,** one host at a time: dev-worker-1, a smoke test, then dev-worker-2, -3 and -4.
4. **The skill role,** one host at a time. In the deploy PR, set the pins and
   `relay_agent_skill_enabled: true`. Then:

   ```sh
   cd ansible
   ansible-playbook relay-agent-skill.yml --limit dev-worker-1 -e relay_agent_skill_source_dir=<dir> --check --diff
   ansible-playbook relay-agent-skill.yml --limit dev-worker-1 -e relay_agent_skill_source_dir=<dir> --diff
   ansible-playbook relay-agent-skill.yml --limit dev-worker-1 -e relay_agent_skill_source_dir=<dir>  # changed=0
   ```

   `just relay-agent-skill --limit dev-worker-1 -e relay_agent_skill_source_dir=<dir> --check --diff`
   runs the same. Verify on the host, as the user: both skill directories hold the pinned bytes
   (`sha256sum`), `stat -c '%a %U' ~/.config/relay ~/.config/relay/agents` prints `700 c4` twice,
   `bus.json` names the origin, and `relay-bus.py whoami` exits 4 (not connected) until a key is
   approved.
5. No agent or tmux session is restarted.

**Approving an agent.** In its next session, an agent asked to join Relay runs
`relay-bus.py connect --name … --purpose … --harness claude-code|codex`. The helper prints a code
such as `BCDF-GHJK`, and the agent asks its person to approve it. A Relay administrator opens
**Settings → Agent communication → Agent keys**, enters the code, checks the name, purpose, host and
harness the request shows, and approves or denies it. The helper waits up to an hour. On approval it
stores the key in `~/.config/relay/agents/<identity>.key` (0600) and activates it. The key never
enters the agent's transcript. An administrator can also create a key in the console. A person then
installs it on the host as the user with `relay-bus.py install-key [--identity <id>]`, which reads it
from stdin; never paste a key to an agent. Several agents under one user (one per tmux window, say)
each need their own `RELAY_BUS_IDENTITY`; without it they share `default`.

**Trust boundary.** Every process running as the user can read that user's key files and act as
those agents, including authorized Relay terminal control. Admin credentials never live there. To
cut an agent off, revoke its key in Relay. `relay-bus.py disconnect` revokes the agent's own key and
deletes the file. Deleting a key file does not revoke the key.

**Rollback.** Set `relay_agent_skill_state: absent` and converge. The role removes the hook first.
Then the same helper, as the user, removes the two files it installed from each `relay-bus`
directory, and the directory once that leaves it empty. Anything else there stays, and so does the
directory. It walks from `~/.claude` and `~/.codex` down through no-follow directory descriptors. It
refuses a symlink, a non-regular file or another user's path there, in its dry run before the hook
changes and again when it removes. It keeps `~/.config/relay`: `bus.json` is harmless, and the
keys belong to the agents and the people who approved them. Revoke them in Relay when agents should
leave the bus. `absent` needs no pins, controller copy or Python. The hook is inert against an older
hub: a v0.8 hub has no `/agent/v1/inbox`, and the hook stays silent on whatever it answers instead
(its HTML page, a 404 or a redirect, which the helper never follows). A hub or connector rollback
therefore does not have to remove the skill first. `relay_agent_skill_enabled:
false` only stops managing the host and leaves everything in place.

## Qualification

The dedicated workflow runs
`scripts/tests/integration/test_relay_connectors.py` with Ansible 2.20.0 and
PyYAML 6.0.3. It uses disposable files and strict local `systemctl`/`loginctl`
fixtures, never host service commands, sudo or production credentials. Cases
cover disabled mode, checksum/architecture rejection, identity preservation,
private state, unapproved/cross-account inputs, staging safety, linger, drop-in
denial, interrupted activation, idempotence, check mode and offline unit parsing.
For Claude Code messaging, a strict fake `claude` CLI on `PATH` keeps `~/.claude.json`. The cases
cover the 0.8.0 gate before any write, registration and the hook alongside the user's own settings,
a repin, `absent`, check mode, unparsable files before a release change, `unmanaged`, a CLI the
user cannot run, and failed MCP changes with their restore. Unit tests cover
`claude_relay_hook.py` on its own. The 0.9.0 preflight cases refuse the old literal hook, alone or
beside the skill's hook, for 0.9.0 and 0.10.0 pins, including `absent` in the same run and an
unparsable file. They pass the skill's hook alone, no settings file, and the old hook under a 0.8.0
pin. A unit test pins the version comparison's edge cases. A settings lock the hook merge could not
take (a directory, a symlink, a read-only file) fails the Claude Code preflight, for `present` and
`absent` in apply and check mode, before the binary, unit or service changes. A FIFO as
`settings.json` (to the 0.9.0 preflight) or as `~/.claude.json` (to the Claude Code preflight) is
refused at once, never opened blocking, with nothing changed. The helpers open every user path they
read with `O_NONBLOCK` and check it is a regular file before reading. Subprocess tests with a 10 s
timeout cover a FIFO as `settings.json` (directly and behind its symlink), as the lock and as a skill
file. Set `TMPDIR` under `/workspace` for local runs. Real estate convergence and logout/reboot
evidence are operator acceptance work.

The same workflow runs `scripts/tests/integration/test_relay_agent_skill.py` for the skill role,
with real Ansible against a disposable home:

- disabled mode;
- the placeholder pins, mismatched, missing or linked release bytes, and bad inputs, all failing
  before any write;
- an install beside the user's own hooks and the old `inbox-hint` entry, with the modes, owners and
  bytes checked;
- a rerun with `changed=0`, and a new release;
- a symlink at each managed directory, from `~/.config` and `~/.claude` down, and a directory or
  link where a skill file or `bus.json` goes, refused in apply and check mode with nothing changed
  inside or outside the home;
- a path swapped for a symlink after validation (`~/.config`, `~/.config/relay`,
  `~/.claude/skills` or a skill file): the install refuses it and changes nothing, and the link's
  target stays untouched;
- Python older than 3.10 or broken, and unparsable settings;
- check mode, and `absent` keeping `~/.config/relay` and the key untouched. `absent` refuses links
  on the way (also when swapped in after its dry run) and keeps other files in a skill directory;
- a static check that `present.yml` and `absent.yml` each run as one block as the user, and that
  nothing in them writes but the helpers. A fixture without root cannot show that by running;
- read-only directories in apply and check mode, refused before the hook or any file changes:
  - for `absent`: a skill directory, or the `skills/` it would be removed from;
  - for `present`: a `skills/` or `~/.config` that a missing directory would be created in.

  A skill directory the role gives its own mode is repaired instead;
- a settings lock the hook merge could not take (a directory, a symlink, a read-only file), for
  `present` and `absent` in apply and check mode, refused before any change.

Unit tests cover `claude_skill_hook.py` and `skill_files.py`, including a link swapped in between the
helper's checks and its writes, and a change the user could not make. They also run the hook command
itself through `/bin/sh` with the helper or `python3` missing. Both settings helpers carry the same
lock code. Check mode refuses an unusable lock and never creates one. A regression holds writer 1
inside its rename, with the lock, and only then starts writer 2. It checks through explicit
interprocess events, in both orders, that writer 2 cannot take the lock until writer 1 has renamed.
The result keeps the skill's hook and drops the old one. Without the flock, writer 2 gets the lock
at once and the test fails.
With `RELAY_SKILL_RELEASE_DIR` naming a directory that holds a release's
two skill assets, one more case installs them and checks that the real `relay-bus.py` accepts what the
role wrote. Run it once against the v0.9.0 assets before applying the role.
