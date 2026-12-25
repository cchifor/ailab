# Runbook: the edge agent tier and the LAN-tier exclusion of the Proxmox hosts

Status: **DRAFT, nothing applied.** The files this page describes are a draft for review. Unlike
the other drafts of this plan, **merging this one is the rollout**: Flux reconciles `main`, and the
generated Caddyfile rolls the shared edge proxy. The pull request stays unmerged until the owner
has approved it (OA3) and steps 1 and 2 below are done.

This is stage S20d of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Edge trust under SNAT"). The standard is
`docs/standards/edge-ingress.md` section 5.3; the decision is ADR 0040, amendment 2026-12-25.

## Why

A Relay agent VM sits on a Proxmox SDN VNet with no LAN address. Its host SNATs its traffic, so the
edge proxy sees an agent on `ai-node1` as `192.168.0.2`, on `ai-node2` as `.3` and on `ai-node3` as
`.4`. Those three addresses are in the LAN tier today, so an agent VM would be served every
tunnel-mode host the LAN is served: `sso`, `grafana`, `ntfy`, `vault`, `api`, `chat` and the rest.
The guest is root and runs code we did not write.

Two things are needed, and they are one change:

1. the three addresses leave the LAN tier (`trusted_sources.exclude`);
2. a new agent tier (`agent_sources`) admits them on exactly the hosts an agent needs: `relay`
   (the connector channel and the nonce redemption), `git` (the forge) and `router` (model calls).

The exclusion alone would cut agents off from the hub and the forge: all three are tunnel-mode
hosts, which the direct listener serves to the LAN tier only. The Cloudflare path is not a
substitute, because its origin timeout of about 125 s cuts long calls. The renderer enforces the
pairing from one side: an `agent_sources` address that is still inside the LAN tier is refused.

## What is where

| Thing | Where |
| --- | --- |
| The exclusion, the tier and the three flags | `kubernetes/edge/hostnames.yaml`: `trusted_sources.exclude`, `agent_sources`, `agent_access: true` on `relay`, `git`, `router` |
| The generator | `scripts/edge/render.py` (`agent_tier`, `tier_matcher`, the `agent_sources` and `agent_access` checks in `validate`) |
| What it renders | `kubernetes/apps/apps/edge/proxy/Caddyfile` and `site-specpulse-ai.caddy`: `@not_lan_or_agent` (git), `@not_lan_or_cluster_or_agent` (relay, router), and a narrower `@not_lan` everywhere |
| Unit tests | `scripts/tests/test_edge_render.py`: `AgentTier`, `SmokeRoles`, `HostInventoryScript` |
| Runtime tests (the pinned Caddy, in docker) | `scripts/tests/edge_runtime.py`: the `agent` source in the committed, direct, forced and flipped suites |
| Which hosts may carry the flag | `kubernetes/edge/agent-pins.yaml` through `scripts/edge/agent_pins.py` (S20a); both test suites fail on a mismatch |
| The smoke, per kind of source | `scripts/edge/smoke.py --as trusted\|automation\|agent\|untrusted`, and `--emit-sh` for a machine without the repository |
| The read-only host inventory | `scripts/edge/pve-edge-inventory.sh` |
| The evidence | `docs/plans/2026-12-25-vm-provider/results/s20d-edge.md` in the relay repository |

## What each source gets, before and after

On the direct listener (the VIP `192.168.0.51`, port 443). Nothing changes on the tunnel listener:
it is byte-identical, which a unit test asserts.

| Source | Before | After |
| --- | --- | --- |
| A person's device, the owner's Windows VM (admin tier) | everything | unchanged |
| Dev-workers, CI runners, reviewers, cloudlab runners (LAN tier) | every tunnel-mode host that is not Access-gated | unchanged |
| Pods (cluster tier) | `relay`, `router`, the two specpulse.ai names | unchanged |
| `192.168.0.2`, `.3`, `.4`: a Proxmox host, **and every agent VM on it** | every tunnel-mode host that is not Access-gated (LAN tier) | `relay`, `git`, `router` only. 403 on every other tunnel-mode host, on every private and Access-gated host, on restricted paths, and on the HTTP redirect (port 80) |
| Anyone else | 403, except direct-mode hosts | unchanged |

Three consequences to read before approving:

- **The hosts themselves lose the LAN tier.** A host and its agents share one address, so the edge
  cannot tell them apart. Whatever a Proxmox host fetches through the edge from a name other than
  the three stops with 403. Step 1 finds those fetches; step 2 keeps each working or moves it.
  A dedicated SNAT address per host would give the hosts their tier back; that is open decision
  O19, and no static address is free before 2027-01-07.
- **A direct-mode host serves every source, an agent included.** Today that is `edge-canary` only
  (a fixed answer). If `edge_default` is ever switched to `direct`, the public hosts are served to
  the WAN and so to agents: that is what direct means, and `agent_access` adds nothing there.
  Private hosts, Access-gated hosts and restricted paths stay refused in every mode.
- **The address identifies a host, never one agent.** Nothing may ban, rate-limit or authorize by
  `.2`, `.3` or `.4`. Attribution is by the per-incarnation credential (plan A5, "Attribution").

`agent_access: true` is refused by the generator on an Access-gated host, on a host whose `auth` is
not `native`, on a private host, on a host with `restricted_paths`, on a `publish: false` host and
on a host without `lan_dns: true`. The host must authenticate every request itself. The agent tier
is never a maintenance-window bypass.

## Safety items of the plan, and where each sits for this stage

| Item | Here |
| --- | --- |
| Owner approval before the change (OA3) | Precondition 1. Without it the pull request is not merged. |
| "It lands before the first agent VM exists" | Precondition 3, read from the hosts, and again in the read-back. |
| Ten minutes' notice; not in a Relay window | Step 3. The merge rolls the shared proxy for every hostname. |
| The hosts' own fetches read first | Steps 1 and 2. The rollout does not start with an unresolved row. |
| Quorum, etcd and NFS checks | Read before the rollout and after it (steps 1 and 4). This change does not touch host networking, corosync, etcd or storage; the reads prove that nothing on a host depended on the edge for them. A difference between the two reads is an abort. |
| A local dead-man timer | **Not used here, deliberately.** A dead-man restores host networking when an operator may be locked out of a host. This change is a proxy configuration: no host is reconfigured, and SSH and the Proxmox UI on `.2`-`.4` do not pass through the edge. What can go wrong is a proxy that does not load its configuration, which the runtime fixture rules out before the merge and "Rollback" covers. The dead-man timers of this plan are in S20b (SDN apply) and S21c (firewall enable); neither is waived. |
| `enable 0`, policies ACCEPT | Not this stage: they belong to the firewall code (S21b, S21c). Nothing here enables or configures `pve-firewall`. |

## Preconditions

1. **OA3**: the owner has approved this change on the pull request, in words that name both halves
   (the exclusion and the agent tier). Link the approval in `results/s20d-edge.md`.
2. S20a is merged: `python scripts/edge/agent_pins.py check` prints `agent pin table OK` and lists
   `git, relay, router`.
3. **No agent VM exists.** On each Proxmox host, read-only:

   ```bash
   python scripts/node-ssh.py 192.168.0.2 "pvesh get /pools --output-format json"
   python scripts/node-ssh.py 192.168.0.2 "qm list"
   ```

   No agent pool of `docs/runbooks/relay-agent-vm-proxmox-identity.md` holds a VM, and no VM has a
   NIC on an agent VNet. If S20b has not been applied there is no VNet and this is trivially true;
   say which case it is.
4. CI is green on the pull request, including the step "Edge registry, generated Caddyfile and
   proxy runtime fixture" of the `manifests` workflow (`render.py --check`, the unit tests and
   `scripts/tests/edge_runtime.py`, which loads the rendered configuration into the pinned Caddy)
   and the `script-tests` workflow (`test_agent_pins`). A red or skipped runtime fixture is a stop:
   it is the only pre-merge proof that the proxy loads this configuration.
5. The edge is healthy now, from the workstation: `just edge-smoke` ends `all passed`, and
   `kubectl --context admin@ai -n edge get ds edge-proxy` shows every pod ready.
6. Steps 1 and 2 are complete, with no row left "unresolved".
7. No Relay window is open (`docs/runbooks/relay-e2e-window.md`), and no control-plane or QNAP
   maintenance is in progress.

## Step 1. Read what the Proxmox hosts fetch through the edge (operator, read-only)

Nothing in this step changes anything. Run it for each of `192.168.0.2`, `.3`, `.4`.

1. The host's own configuration. The script prints file names and host names only, never a
   matching line, and never reads `/etc/pve/priv`:

   ```bash
   names=$(python -c "import json;print(' '.join(json.load(open('kubernetes/edge/lan-hosts.json'))['hosts']))")
   ssh root@192.168.0.2 sh -s -- 192.168.0.51 $names < scripts/edge/pve-edge-inventory.sh
   ```

   It lists: the resolver; what the host resolves each `lan_dns` name to (the VIP means the host
   reaches that name through the edge); every file under `/etc/pve`, apt, systemd, cron and the
   local script directories that names an edge host or the VIP; the Proxmox notification targets
   (type, name, server or URL host); ACME accounts and domains; storage servers; URL hosts in
   local units and scripts; timers; and open connections to the VIP.

2. What the hosts actually did. The edge access log names every request's peer. In Grafana
   (Explore, Loki), over the last 7 days, or longer if a monthly job is suspected:

   ```logql
   {namespace="edge", container="caddy"} | json | request_remote_ip=~"192\\.168\\.0\\.[234]"
   ```

   Group by `request_host` and `status`. If the label names differ in this Loki, the same read
   from the pods covers the retained container log only:

   ```bash
   kubectl --context admin@ai -n edge logs -l app.kubernetes.io/name=edge-proxy -c caddy --since=168h \
     | grep -E '"remote_ip":"192\.168\.0\.[234]"' | grep -oE '"host":"[^"]+"|"status":[0-9]+' | paste - - | sort | uniq -c
   ```

   Query strings are already redacted in that log. Record host names and counts, not lines.

3. The smoke **before**, from each host, as the LAN tier it is in today. The script is generated
   on the workstation and makes anonymous `GET`s with curl on the host:

   ```bash
   python scripts/edge/smoke.py --as automation --emit-sh | ssh root@192.168.0.2 sh
   ```

   Expected: `all passed` (403 on the admin surfaces, the registry's outcome elsewhere).

4. The estate reads the "after" is compared with:

   ```bash
   python scripts/node-ssh.py 192.168.0.2 "pvecm status | grep -E 'Quorate|Total votes|Expected votes'"
   kubernetes/infra/_out/talosctl-1142.exe -n 192.168.0.41 etcd status
   python scripts/node-ssh.py 192.168.0.2 "pvesm status | grep -E 'nfs|Name'"
   ```

   Quorate `Yes`, three etcd members in sync, every NFS storage `active`.

## Step 2. Keep each fetch working, or move it (operator; the owner sees the table)

Write one row per name found in step 1 into `results/s20d-edge.md`. A row is closed when its
"After" column says how the fetch works once the host is no longer in the LAN tier.

What the repository's own host setup (the `pve_nodes` roles in `ansible/site.yml`) configures was
read for this draft: **no role points a Proxmox host at an edge name.** Package sources are
`download.proxmox.com` and GitHub; `node_exporter` is scraped, not pushed; the registry is
`registry.chifor.me`, a DNS-only record to the zot LXC, not an edge host. So every row below must
come from the hosts, where configuration made by hand or in the UI lives.

| Found on a host | After the change | Disposition |
| --- | --- | --- |
| `relay.chifor.me`, `git.chifor.me`, `router.chifor.me` | served (agent tier) | Kept working. Nothing to do. |
| `ntfy.chifor.me` as a Proxmox notification target (webhook or gotify), or in a local alert script | 403 | Move. Either post to ntfy by a path that is not the edge, or change the target. A NodePort in front of ntfy does not exist today; adding one is its own change. Until moved, the built-in mail-to-root target keeps working. |
| `id.chifor.me` or `sso.chifor.me` (a Proxmox OpenID realm) | 403 from the host | Move, or accept: the realm's discovery is fetched by the host. The local `root@pam` and `@pve` logins do not depend on it. Decide before the rollout; a broken realm is a lock-out of that realm only. |
| ACME for a `*.chifor.me` host name | not through the edge | Kept working: the ACME directory is on the internet and a DNS-01 plugin calls the DNS provider. Record the plugin. An HTTP-01 challenge served by the host itself does not use the edge either. |
| `grafana`, `prometheus`, `alertmanager`, `status`, `api`, `chat`, `vault`, any other tunnel-mode host | 403 | Move to the service's LAN NodePort where one exists (`loki-lan` 30310, `prometheus-lan` 30090, `litellm-lan` 30400), or drop the fetch. A host has no reason to hold a Vaultwarden or Authelia session. |
| An Access-gated or private host (`proxmox`, `dsh`, `openbao`, `specpulse`, ...) | 403, as today | Already refused: the hosts are outside the admin tier now. Nothing changes. |
| The VIP by address, or a name not in the registry | 404 | Not a working fetch today either. Remove it. |
| Nothing | | Record "none found", with the two reads that show it. |

If a fetch cannot be moved and must keep working from the hosts, **stop**: do not add its host to
the agent tier to fix it. That would open the host to every agent VM, and `agent_pins.py` refuses
it. Take it to the owner with O19 (a dedicated SNAT address).

## Step 3. The rollout (operator, after OA3)

1. Announce it at least ten minutes ahead, to the dev-workers and wherever Relay windows are
   announced: "the edge proxy rolls at HH:MM UTC; long calls through `192.168.0.51` may be cut once
   per proxy pod". A request in flight is given the proxy's 90 s grace period.
2. Re-check preconditions 3, 5 and 7 at HH:MM.
3. On the pull request's head, from a clean checkout:

   ```bash
   python scripts/edge/render.py --check     # every generated file is the renderer's output
   python scripts/edge/agent_pins.py check   # the flagged hosts are the table's
   just edge-test                            # unit tests and the runtime fixture (needs docker)
   ```

4. Merge the pull request on Gitea (squash). **This is the apply.** Gitea mirrors to GitHub in
   seconds; Flux reconciles the `edge-proxy` layer; the new ConfigMap hash rolls the DaemonSet one
   pod at a time.
5. Watch it:

   ```bash
   flux --context admin@ai get kustomizations edge-proxy
   kubectl --context admin@ai -n edge rollout status ds/edge-proxy --timeout=10m
   ```

Nothing else is applied. The DNS records do not change (only the two hashes in
`dns-records.json` move, as on any registry edit), and no `lan_dns` flag changed, so neither
`just edge-dns-apply` nor `just edge-gateway-apply` is part of this rollout. `just edge-dns-plan`
and `just edge-gateway-plan` may be run as reads; both must report no change.

## Step 4. Read-back (each line proves one thing)

| Read | Proves |
| --- | --- |
| `kubectl --context admin@ai -n edge rollout status ds/edge-proxy` is complete, and every pod is `3/3` ready with no new restart | The proxy loaded the configuration on every node |
| `kubectl --context admin@ai -n edge exec ds/edge-proxy -c caddy -- grep -c '@not_lan_or_agent\|@not_lan_or_cluster_or_agent' /etc/caddy/Caddyfile` prints 5 | The running pods mount this Caddyfile (2 matcher lines and 3 `respond` lines) |
| `just edge-smoke` from the workstation ends `all passed` | Nothing changed for the admin tier |
| `python scripts/edge/smoke.py --as automation --emit-sh \| ssh c4@192.168.0.8 sh` ends `all passed` | Nothing changed for the LAN tier (a dev-worker) |
| `python scripts/edge/smoke.py --as agent --emit-sh \| ssh root@192.168.0.2 sh`, then `.3`, then `.4`: each ends `all passed` | **The change itself**, from all three addresses: `relay`, `git`, `router` and the canary answer as registered; every other host answers 403; an unknown name 404 |
| `just edge-callers-audit` exits 0 | No in-cluster caller lost its path |
| The step 1 access-log query over the time since the merge: for peers `.2`-`.4`, status 403 only on names step 2 dispositioned | No host fetch was missed |
| The three estate reads of step 1.4 again: quorate, etcd 3/3 in sync, NFS storages active | Nothing on a host depended on the edge for them |
| Precondition 3 again | Still no agent VM: the change landed first |
| The firing alerts in Alertmanager, compared with before: no new `Edge*` alert | The proxy is healthy under the new configuration |

Record every command with its output in `results/s20d-edge.md` (relay repository): the OA3 link,
the merge commit, the notice time, the inventory of each host, the disposition table, the smoke
from each Proxmox host **before** and **after**, and the reads above. The proof from inside a guest
is S25a, not this stage.

## Abort and rollback

**Abort before the merge** on any of: no OA3; an unresolved row in step 2; an agent VM exists; a
red or skipped runtime fixture; the edge not healthy; a Relay window open.

**Roll back after the merge** when a proxy pod does not become ready, when the workstation or
dev-worker smoke fails, or when a host fetch that must work turned out to be cut:

1. Revert the merge commit as one commit (the registry, the Caddyfile, the site file and
   `dns-records.json` together), on a branch. Run `python scripts/edge/render.py --check` and
   `python -m unittest scripts.tests.test_edge_render scripts.tests.test_agent_pins` on it.
2. Merge it. Flux rolls the proxy back. No notice period is required for a rollback, but say so
   where the rollout was announced.
3. Read back: `just edge-smoke` passes, and
   `python scripts/edge/smoke.py --as automation --emit-sh | ssh root@192.168.0.2 sh` passes again
   (the host is back in the LAN tier).

If the proxy is down and `git.chifor.me` with it, push the revert through a port-forward
(`docs/runbooks/edge-ingress.md`, "When git.chifor.me is behind the broken proxy"). A DaemonSet
rollout that stalls on its first pod leaves the other pods serving the old configuration:
`kubectl --context admin@ai -n edge rollout undo ds/edge-proxy` is **not** a fix, because Flux
re-applies `main`; revert in git.

**Once any agent VM exists, the full revert is no longer a rollback.** It would put `.2`-`.4` back
in the LAN tier with agents behind them. From then on:

- to take the agent tier away, remove the three `agent_access` flags and empty `agent_sources`,
  and **keep** the three `trusted_sources.exclude` lines. That fails closed: agents and hosts get
  403 everywhere. The generator accepts it; `agent_pins.py` does not need the flags to be present;
- to give the hosts the LAN tier back, first stop every agent VM on every host, as S21c's rollback
  rule already requires for the firewall.

Never apply half of the change the other way round (the tier without the exclusion): the
generator refuses it with "is inside the LAN tier".

## What the hub is told about the peer (for D5b)

D5b needs to know whether the direct listener passes the TCP peer to the hub in a header.

**It does.** For every proxied request on both listeners the proxy first removes `Forwarded`,
`X-Forwarded-*`, `X-Real-Ip`, `True-Client-Ip`, `Cdn-Loop` and `Remote-*` from what the client
sent, and on the direct listener every `Cf-*` header as well. It then sets `CF-Connecting-IP`,
`X-Real-IP` and `X-Forwarded-For` to the client address it decided (`edge_upstream` in the
Caddyfile). On the direct listener there is no trusted proxy, so that address is the TCP peer; the
Service is `externalTrafficPolicy: Local`, so the peer is the real client. The hub already reads
this: `RELAY_CLIENT_ADDRESS_HEADER=cf-connecting-ip`.

Evidence in this change: the runtime case `relay-agent` sends `relay.chifor.me` a request from the
agent source with forged `CF-Connecting-IP`, `X-Forwarded-For`, `X-Real-IP`, `True-Client-IP` and
`Forwarded` headers, and asserts that the backend receives the three headers equal to the peer and
none of the forged values.

What D5b can and cannot build on:

- **The value is trustworthy only because of who can reach the hub**, not because the hub checks
  its own peer. The hub's TCP peer is a pod address (an edge-proxy or cloudflared pod), which is
  not stable, so "trust the header only from the edge proxy's address" cannot be an address list
  in the hub. The boundary is the hub's NetworkPolicy
  (`kubernetes/apps/apps/relay/network-policy.yaml`): only the edge-proxy pods, the cloudflared
  pods and the researcher workers' TLS terminator reach port 8788, and each overwrites the header.
  Its comment already says that adding any other source means removing the header setting first.
- **A value of `.2`, `.3` or `.4` can only come from the direct listener.** On the Cloudflare
  path, cloudflared routes `relay.chifor.me` straight to the hub and the header is Cloudflare's
  view of the visitor, a public address. The TLS terminator writes a pod address.
- **A guest that goes out to the internet and back through Cloudflare arrives as the home WAN
  address**, not as its node. D5b must treat that as a mismatch (it fails closed, which is right).
- **The address names the node, not the VM.** Every agent VM on a host, and the host itself, show
  the same address. The source check can refuse a redemption from another node; it cannot tell
  two agents on one node apart (plan A6 relies on the nonce's single use for that).
- **Residual.** The peer is whatever holds that address on the LAN segment. A machine on the LAN
  that takes over `.2` at layer 2 would be seen as the node. Agent VMs are not on that segment and
  their source is rewritten by the host, so this is a LAN-side residual for S27a, not an agent
  capability.

So the edge **can** give the hub a trustworthy node address, and D5b's source check can be
enforced. It does not need the fallback of shipping the pin response alone.

## Not proven by this draft

- Nothing was run against the estate for this draft: no host was read, the proxy was not rolled.
  Steps 1 to 4 are the operator's.
- What the Proxmox hosts fetch through the edge is unknown until step 1 is run. The table in
  step 2 lists what the repository suggests may be found, not what is there.
- The Loki label names in step 1.2 follow Caddy's JSON access log through the `json` parser; they
  were not checked against the live Loki. The `kubectl logs` form is the fallback.
- That an agent VM really arrives at the VIP as its host's address is S25a's proof (it needs
  S20b, S20c, S20e, S21c and a VM).
- The resolver path of an agent VM (VNet gateway to the LAN resolver to the VIP) is S20c's and
  S25a's.
