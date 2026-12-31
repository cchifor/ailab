# Runbook: the edge agent tier and the LAN-tier exclusion of the Proxmox hosts

Status: **comes with the merge of ailab #2741** (owner approval OA3). **The merge starts the rollout**:
Flux reconciles `main`, and the generated Caddyfile rolls the shared edge proxy. The change is live when
the three reads under "Live" in step 4 hold. Before the merge come the owner's approval (OA3) and steps 1 and 2 below.

This is stage S20d of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Edge trust under SNAT"). The standard is
`docs/standards/edge-ingress.md` section 5.3; the decision is ADR 0040, amendment 2026-12-25.

## Why

A Relay agent VM sits on a Proxmox SDN VNet with no LAN address. Its host SNATs its traffic, so the
edge proxy sees an agent on `ai-node1` as `192.168.2.2`, on `ai-node2` as `.3` and on `ai-node3` as
`.4`. Before this change the addresses that the three hosts had then were in the LAN tier, so an agent VM would have been served
every tunnel-mode host the LAN is served: `sso`, `grafana`, `ntfy`, `vault`, `api`, `chat` and the rest.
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
| Unit tests | `scripts/tests/test_edge_render.py`: `AgentTier` (the tier is whole or closed, nothing between), `SmokeRoles`, `RuntimeChecks`, `EitherStateMayBeCommitted` |
| Runtime tests (the pinned Caddy, in docker) | `scripts/tests/edge_runtime.py`: the `agent` source in the committed, sandbox, direct, forced and flipped suites |
| Which hosts may carry the flag | `relay`, `git`, `router` and no other: `AgentTier.test_the_registry_as_committed` in `scripts/tests/test_edge_render.py`. Once the pin table (S20a: `kubernetes/infra/relay-agent-identity/agent-pins.yaml`, read by `scripts/edge/agent_pins.py`) is on `main` as well, `test_agent_pins` fails when the flags and the table differ |
| The smoke, per kind of source | `scripts/edge/smoke.py --as trusted\|automation\|agent\|untrusted`, and `--emit-sh` for a machine without the repository |

## What each source gets, before and after

On the direct listener (the VIP `192.168.2.51`, port 443). The tunnel listener answers as before. Its
text changes in one line, the list of LAN addresses, and nothing on that listener refuses by it. The
HTTP redirect (port 80) does refuse by that list, so the three addresses get 403 there, where they got
308. A unit test holds that the flags and `agent_sources` change neither of the two blocks; the
exclusion does.

| Source | Before | After |
| --- | --- | --- |
| A person's device, the owner's Windows VM (admin tier) | everything | unchanged |
| Dev-workers, CI runners, reviewers, cloudlab runners (LAN tier) | every tunnel-mode host that is not Access-gated | unchanged |
| Pods (cluster tier) | `relay`, `router`, the two specpulse.ai names | unchanged |
| `192.168.2.2`, `.3`, `.4`: a Proxmox host, **and every agent VM on it** | every tunnel-mode host that is not Access-gated (LAN tier) | `relay`, `git`, `router` only. 403 on every other tunnel-mode host, on every private and Access-gated host, on restricted paths, and on the HTTP redirect (port 80) |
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
  Two of the three hosts do not keep this rule yet: Relay and the router limit by the client address.
  See "Open for the first agent VM".

`agent_access: true` is refused by the generator on an Access-gated host, on a host whose `auth` is
not `native`, on a private host, on a host with `restricted_paths`, on a `publish: false` host and
on a host without `lan_dns: true`. The host must authenticate every request itself. The agent tier
is never a maintenance-window bypass.

## Safety items of the plan, and where each sits for this stage

| Item | Here |
| --- | --- |
| Owner approval before the change (OA3) | Precondition 1. Without it the pull request is not merged. |
| "It lands before the first agent VM exists" | The guard on each host asks the edge, and no network plan is offered before the edge refuses the host every name but the three. |
| Ten minutes' notice; not in a Relay window | Step 3. The merge rolls the shared proxy for every hostname. |
| The hosts' own fetches read first | Steps 1 and 2. The rollout does not start with an unresolved row. |
| Quorum, etcd and NFS checks | The alerts on them, compared before and after (step 4). This change does not touch host networking, corosync, etcd or storage. |
| A local dead-man timer | **Not used here, deliberately.** A dead-man restores host networking when an operator may be locked out of a host. This change is a proxy configuration: no host is reconfigured, and SSH and the Proxmox UI on `.2`-`.4` do not pass through the edge. What can go wrong is a proxy that does not load its configuration, which the runtime fixture rules out before the merge and "Rollback" covers. The dead-man timers of this plan are in S20b (SDN apply) and S21c (firewall enable); neither is waived. |
| `enable 0`, policies ACCEPT | Not this stage: they belong to the firewall code (S21b, S21c). Nothing here enables or configures `pve-firewall`. |

## Open for the first agent VM

- [ ] **Relay and the router limit by the client address, which a host and all its agents share.** Relay
  counts per address all calls of its agent API, whatever their credential, and on their own the failed
  authentications, the sign-in and enrolment calls and the pending access requests
  (`RELAY_CLIENT_ADDRESS_HEADER` in `kubernetes/apps/apps/relay/relay.yaml`); the router counts sign-ins,
  server registrations and `/agent/v1/*` calls per address (`ROUTER_AUTH_CLIENT_ADDRESS_HEADER` and
  `clientAddressHeader` in `kubernetes/apps/apps/llm-router/router.yaml`). For `.2`, `.3` and `.4` each of
  these is one budget per host. What it costs: when one guest uses a budget up, the same calls of the host
  and of every other agent on it are refused (429), on Relay's agent API with a valid credential too, until
  the time window is over, or the pending requests are decided or expire. It gives nobody access.
  To close it, for the addresses of the agent tier: a call with a valid credential is counted on that
  credential and is not refused by the address's count. For the calls without a credential the two services
  say what they count instead. A higher shared limit alone does not close it.
  The proof belongs to the two services, once for each budget: one caller uses
  it up from an agent-tier address, then another caller at the same address (with its valid credential, where
  the call needs one) is served. This change touches none of these limits and does not make it worse: the
  hosts have the same address there without it.

## Preconditions

1. **OA3**: the owner has approved this change on the pull request, in words that name both halves
   (the exclusion and the agent tier).
2. CI is green on the pull request, including the step "Edge registry, generated Caddyfile and
   proxy runtime fixture" of the `manifests` workflow (`render.py --check`, the unit tests and
   `scripts/tests/edge_runtime.py`, which loads the rendered configuration into the pinned Caddy)
   and the `script-tests` workflow. The pin table, `scripts/edge/agent_pins.py` and `test_agent_pins` come
   with another part (#2739). When they are already on `main`, first bring `main` into this branch and wait
   for CI on the new head; only then `test_agent_pins` is one of its tests. While they are not on `main`,
   the set of the three hosts is held by `AgentTier.test_the_registry_as_committed`, which is part of this
   change. A red or skipped runtime fixture is a stop: it is the only pre-merge proof that the proxy loads
   this configuration.
3. The edge is healthy now, from the workstation: `just edge-smoke` ends `all passed`, and
   `kubectl --context admin@ai -n edge get ds edge-proxy` shows every pod ready. And
   `kubectl --context admin@ai -n flux-system get kustomization infrastructure apps edge-proxy` shows `READY` `True` for all
   three: Flux applies them in this order, so while one of the first two is not ready, neither this change nor its **revert** reaches
   the proxy.
4. Steps 1 and 2 are complete, with no row left "unresolved".
5. No Relay window is open (`docs/runbooks/relay-e2e-window.md`), and no control-plane or QNAP
   maintenance is in progress.

It has to be live before the first network plan: the guard on each host asks the edge itself, and while the edge serves the
host more than the three names it reports "not ready", and no plan is offered (`docs/runbooks/relay-agent-host-pull.md`).

## Step 1. Read what the Proxmox hosts fetch through the edge (read-only)

Nobody logs in on a host for this. The edge's access log names the peer of every request. In Grafana (Explore, Loki):

```logql
sum by (request_remote_ip, request_host, status) (
  count_over_time({namespace="edge", container="caddy"} | json
    | request_remote_ip="192.168.2.2" or request_remote_ip="192.168.2.3" or request_remote_ip="192.168.2.4" [7d]))
```

**From 2027-01-08 on this is complete.** The hosts have had these addresses since C2 (2026-12-30), and what an agent VM sends goes out with
them since the host release of #3012 (2026-12-31). A query over a time before 2027-01-01 needs the three from before as well: write
`or request_remote_ip="192.168.0.2" or request_remote_ip="192.168.0.3" or request_remote_ip="192.168.0.4"` in front of `[7d]`.
Compare for equality, as here, and not with a regular expression: one with alternatives matched parts of other addresses.

Loki keeps seven days (`retention_period` in `kubernetes/apps/infrastructure/monitoring/loki.yaml`). A fetch that is made once a
month may not be in them; it shows in the read-back of step 4 as a 403 with its name, and step 2 says what to do with it then.
Query strings are already redacted in that log. Record host names and counts, not lines.

**Stop, and do not merge,** when the answer has a row whose `request_host` is not `relay.chifor.me`, `git.chifor.me`, `router.chifor.me`
or `edge-canary.chifor.me` and whose `status` is below 400: that fetch works today and gets 403 after the merge. Judge it in step 2 first.
A row with 403 or 404 is refused today too. Rows for the four names do not matter, **except with status 308**: that is port 80 (plain
HTTP), whose redirect writes the same log and answers these addresses 403 after the merge, for these names too. Change that caller to
`https://` first.

**No row at all** means "none found" only when the query itself works: with the address of a CI runner,
`request_remote_ip="192.168.3.14"`, and `[1d]`, it has to show `git.chifor.me`. That runner had `192.168.0.14` until 2026-12-30: a query
over a time before that day needs that one.

**Result of 2026-12-26: no row** for `.2`, `.3` and `.4` in seven days (the oldest line of the log was of 2026-12-19T10:30Z). The query for
`192.168.0.14` showed `git` and `router`, so the names of the labels are right, and the log has the address of the LAN client itself.
What this does not show: a fetch that is made less often than once a week; and what a host sends out through public DNS and the
Cloudflare tunnel, because that arrives with another address. This change does not touch that way either. Run the query again
when the merge comes more than a few days after that date.

## Step 2. Keep each fetch working, or move it (the owner sees the table)

Write one row per name of step 1 into the pull request. A row is closed when its "After" column says how the fetch works once
the host is no longer in the LAN tier.

What the repository's own host setup (the `pve_nodes` roles in `ansible/site.yml`) configures was
read for this change: **no role points a Proxmox host at an edge name.** Package sources are
`download.proxmox.com` and GitHub; `node_exporter` is scraped, not pushed; the registry is
`registry.chifor.me`, a DNS-only record to the zot LXC, not an edge host. So every row below must
come from the hosts, where configuration made by hand or in the UI lives.

| Found on a host | After the change | Disposition |
| --- | --- | --- |
| `relay.chifor.me`, `git.chifor.me`, `router.chifor.me` | served (agent tier); a row with status 308 (port 80): 403 | Kept working. Nothing to do, except for a row with status 308: change that caller to `https://` first. The same goes for `edge-canary.chifor.me`. |
| `ntfy.chifor.me` as a Proxmox notification target (webhook or gotify), or in a local alert script | 403 | Move. Either post to ntfy by a path that is not the edge, or change the target. A NodePort in front of ntfy does not exist today; adding one is its own change. Until moved, the built-in mail-to-root target keeps working. |
| `id.chifor.me` or `sso.chifor.me` (a Proxmox OpenID realm) | 403 from the host | Move, or accept: the realm's discovery is fetched by the host. The local `root@pam` and `@pve` logins do not depend on it. Decide before the rollout; a broken realm is a lock-out of that realm only. |
| ACME for a `*.chifor.me` host name | not through the edge | Kept working: the ACME directory is on the internet and a DNS-01 plugin calls the DNS provider. Record the plugin. An HTTP-01 challenge served by the host itself does not use the edge either. |
| `grafana`, `prometheus`, `alertmanager`, `status`, `api`, `chat`, `vault`, any other tunnel-mode host | 403 | Move to the service's LAN NodePort where one exists (`loki-lan` 30310, `prometheus-lan` 30090, `litellm-lan` 30400), or drop the fetch. A host has no reason to hold a Vaultwarden or Authelia session. |
| An Access-gated or private host (`proxmox`, `dsh`, `openbao`, `specpulse`, ...) | 403, as today | Already refused: the hosts are outside the admin tier now. Nothing changes. |
| The VIP by address, or a name not in the registry | 404 | Not a working fetch today either. Remove it. |
| Nothing | | Write "none found", with the query and its time. |

If a fetch cannot be moved and must keep working from the hosts, **stop**: do not add its host to
the agent tier to fix it. That would open the host to every agent VM, and the tests refuse a fourth
host (`AgentTier.test_the_registry_as_committed`, and `test_agent_pins` once the pin table is on
`main`). Take it to the owner with O19 (a dedicated SNAT address).

## Step 3. The rollout (operator, after OA3)

1. Announce it at least ten minutes ahead, to the dev-workers and wherever Relay windows are
   announced: "the edge proxy rolls at HH:MM UTC; long calls through `192.168.2.51` may be cut once
   per proxy pod". A request in flight is given the proxy's 90 s grace period.
2. Re-check preconditions 3 and 5 at HH:MM.
3. On the pull request's head, from a clean checkout (the other commands pass on `main` too, so read the commit first):

   ```bash
   git rev-parse HEAD                        # the head of the pull request
   python scripts/edge/render.py --check     # every generated file is the renderer's output
   python scripts/edge/agent_pins.py check   # the flagged hosts are the table's; only once the pin table is on main
   just edge-test                            # unit tests and the runtime fixture (needs docker)
   ```

4. Merge the pull request on Gitea with a merge commit, not squashed. **This is the apply.** Gitea mirrors to GitHub in
   seconds; Flux reconciles the `edge-proxy` layer; the new ConfigMap hash rolls the DaemonSet one
   pod at a time.
5. Watch it, in this order:

   ```bash
   kubectl --context admin@ai -n flux-system get kustomization edge-proxy -o jsonpath='{.status.lastAppliedRevision}'
   kubectl --context admin@ai -n edge rollout status ds/edge-proxy --timeout=10m
   ```

   The first has to print `main@sha1:` with the merge commit, or with a later one: then
   `git merge-base --is-ancestor <merge commit> <printed commit>` exits 0. **Only then does the second one count:** before that it reports the old state as complete.
   Then do "Live" in step 4, and write down the time at which it held.

**How long it takes:** about ten minutes from the merge (reckoned, not measured): Flux looks at `main` every minute, `infrastructure`
and `apps` go first, and each proxy pod takes up to two minutes. A **revert** after a rollout that hangs takes up to ten minutes more,
because Flux first waits for the hanging one to time out.

### When the revision does not come

Flux writes the applied revision only when every new pod is ready. So a rollout that hangs shows the **old** revision too. When the
revision is not there 20 minutes after the merge (30 for a revert after a rollout that hangs), or a pod is not ready, the operator reads
where it stands:

```bash
kubectl --context admin@ai -n flux-system get gitrepository flux-system
kubectl --context admin@ai -n flux-system get kustomization infrastructure apps edge-proxy
```

| What it says | What it means | What to do |
| --- | --- | --- |
| The first command does not have the commit | It is not on the mirror yet, or Flux cannot read it. The proxy runs as before | Repair that way. A revert waits there too |
| `edge-proxy`: a dependency is not ready, or its revision is not up to date | `infrastructure` or `apps` holds it back. The proxy runs as before | Repair that layer by a commit. A revert waits there too |
| `edge-proxy`: the health check failed, or it still runs | The new configuration is there, and a pod does not become ready | The change: roll back. The revert: read the log of that pod |

This is the operator's, for the revert and the closed tier too. Nobody deletes a pod, edits the DaemonSet or undoes the rollout by hand:
Flux puts `main` back.

Nothing else is applied. The DNS records do not change (only the two hashes in
`dns-records.json` move, as on any registry edit), and no `lan_dns` flag changed, so neither
`just edge-dns-apply` nor `just edge-gateway-apply` is part of this rollout. `just edge-dns-plan`
and `just edge-gateway-plan` may be run as reads; both must report no change.

## Step 4. Read-back (each line proves one thing)

Nobody logs in on a host for any of these reads.

### Live

The change is live when these three hold, in this order:

| Read | Proves |
| --- | --- |
| The applied revision of `edge-proxy` is the merge commit (step 3, first command) | Flux has applied this change |
| After it, `kubectl --context admin@ai -n edge rollout status ds/edge-proxy` is complete, and every pod is `3/3` ready with no new restart | The proxy loaded the configuration on every node |
| The command below prints two lines for **every** pod of `kubectl --context admin@ai -n edge get ds edge-proxy` (`DESIRED`): **5 and 5** | Every running pod has this Caddyfile, with the tier and with the exclusion |

```bash
# read-only. In Git Bash first: export MSYS_NO_PATHCONV=1
for pod in $(kubectl --context admin@ai -n edge get pods -l app.kubernetes.io/name=edge-proxy -o name); do
  for line in '_or_agent' '192\.168\.0\.5/32'; do
    echo "$pod $line: $(kubectl --context admin@ai -n edge exec "$pod" -c caddy -- grep -c "$line" /etc/caddy/Caddyfile)"
  done
done
```

The two numbers of a pod say which state it is in:

| State | `_or_agent` (the agent tier) | `192.168.0.5/32` (the LAN tier without the three hosts) |
| --- | --- | --- |
| This change | 5 | 5 |
| Before it, and after the revert | 0 | 0 |
| The tier closed ("Close the tier") | 0 | 4 |

These are the numbers of 2026-12-26. After another change of the registry, count them in `kubernetes/apps/apps/edge/proxy/Caddyfile` of the
commit that Flux applied; every pod has to show the same two.

No number at all is a failed read. With 0 `kubectl` also reports exit code 1; that is `grep` and no failure. `kubectl exec ds/edge-proxy` is
not enough: it asks one pod only.

### Nothing else changed

These reads look the same before the change; that is what they are for. **So they count only after "Live" held.**

| Read | Proves |
| --- | --- |
| `just edge-smoke` from the workstation ends `all passed` | Nothing changed for the admin tier |
| A CI run that **started after "Live" held** is green | Nothing changed for the LAN tier: the runners fetch from `git` through the edge |
| The query below, before the merge over `[24h]`, and 15 minutes after "Live" over `[15m]`: besides the three hosts, no source and no name is new | The edge refuses no device, runner or pod that it served before |
| The firing alerts in Alertmanager, compared with before, at "Live" and again at the end of the window: no new alert | The proxy is healthy, and nothing on a host depended on the edge for the quorum, etcd or the storage |

```logql
sum by (request_remote_ip, request_host) (
  count_over_time({namespace="edge", container="caddy"} | json | msg="handled request" | status="403" | size="0" [15m]))
```

Refusals are rare: on 2026-12-26 it had no row over 15 minutes and over an hour, and one over 24 hours. So the read before the merge takes 24
hours; with an empty one nothing can be compared. A 403 with a body is the service's own.

### Confirmation, from the edge's access log

The log shows what the new tier decided for `.2`, `.3` and `.4`. Each request has one line, written when it ends, with the source, the name
and the status. A refused request is answered with 403 and so has its line too. No line: a connection that ended before a request was read,
for example because the client did not accept the certificate; nothing was served to it. (Seen on 2026-12-26 with the pinned Caddy and this
Caddyfile.)

Read it at the end of the window that the operator names; for the first rollout that is 2026-12-27 17:00Z. **The window begins when
"Live" held, not at the merge:** during the rollout a pod with the old Caddyfile still answers.

```bash
# read-only; [220m] is the time from "Live" to the end of the window. In Git Bash put MSYS_NO_PATHCONV=1 in front of kubectl
Q='sum by (request_remote_ip, request_host, request_tls_version, status) (count_over_time({namespace="edge", container="caddy"} | json | msg="handled request" | request_remote_ip="192.168.0.2" or request_remote_ip="192.168.0.3" or request_remote_ip="192.168.0.4" or request_remote_ip="192.168.2.2" or request_remote_ip="192.168.2.3" or request_remote_ip="192.168.2.4" [220m]))'
kubectl --context admin@ai get --raw "/api/v1/namespaces/monitoring/services/loki:3100/proxy/loki/api/v1/query?time=2026-12-27T17:00:00Z&query=$(jq -rn --arg q "$Q" '$q|@uri')" |
  jq -r '.data.result[] | [.metric.request_remote_ip, .metric.request_host, .metric.request_tls_version // "-", .metric.status, .value[1]] | @tsv'
```

The query also runs in Grafana, as in step 1. It asks Loki and not `kubectl logs`, which has only what the rotation of the node's log
files left.

The third column is the TLS version as a number: 772 is TLS 1.3 and 771 is TLS 1.2. "With a TLS version" means that a number is there. A
request on port 80 has none, and the command prints `-`.

| Row | It has to be |
| --- | --- |
| `relay`, `git`, `router`, with a TLS version | Served: the status is the service's own. A 403 can be the service's too; the edge's own refusal has `size` 0 in its line |
| `edge-canary`, with a TLS version | 200 (a direct-mode host serves every source) |
| Any other name, with a TLS version | 403. 404 only for a name that the edge does not have, or for the VIP by address |
| Any name without a TLS version: port 80 | 403, for the three names too. 404 for a name that the edge does not have |
| No row at all | No host asked the edge in that time. **Write that down; it is no failure,** as long as the same query with `192.168.3.14` (`192.168.0.14` for a window before 2026-12-30, as in step 1) has rows for `git` in the same window. Without those the log is missing, and "no row" says nothing |

**What a row can show:** a served row looks the same without the change, and so does `edge-canary`. Only a 403 for another name, or on
port 80, shows the new tier at work. Without such a row the log contradicts nothing and confirms nothing, and "Live" is the proof.

Any other row says that the tier does not do what this page says: roll back. A 403 on a name that step 2 did not judge is a fetch that was
missed: judge it there. Run the query of step 1 again after a day, a week and a month for the same reason.

### Confirmation, later

The read from the three addresses themselves, `smoke.py --as agent`, is a step of the reviewed program that a later part runs on the hosts.
Once the hosts have the host tier, `relay_agent_sdn_guard_ready` is 1 for all three: each host asks the edge, `relay` is served, and another
name of the LAN is refused with 403. "Live" waits for neither.

Write the notice time and the reads into the pull request. The proof from inside a guest is the row `network.edge-other-names` of
the probe of R0.

## Abort and rollback

**Abort before the merge** on any of: no OA3; an unresolved row in step 2; a
red or skipped runtime fixture; the edge, `infrastructure` or `apps` not healthy; a Relay window open.

**Roll back after the merge** when one of these reads shows it:

| Read | Roll back when |
| --- | --- |
| "Live" (step 4) | The revision is there and a pod does not show 5 and 5 |
| "When the revision does not come" (step 3) | A pod does not become ready. Also when the change has not arrived by the end of the window: Flux then goes to the revert at once, and the proxy never gets the change at a time that nobody watches |
| "Nothing else changed" (step 4) | The edge refuses the workstation, a CI runner or a pod that it served before, or does not answer them |
| The access log (step 4) | It has a row that the table there does not allow, or a 403 for a fetch of a host that step 2 then finds to be needed now |

1. Revert the merge commit as one commit (the registry, the Caddyfile, the site file and
   `dns-records.json` together), on a branch. Run `python scripts/edge/render.py --check` and
   `python -m unittest scripts.tests.test_edge_render` on it, and `scripts.tests.test_agent_pins` too once the pin table is on `main`.
2. Merge it. Flux rolls the proxy back. No notice period is required for a rollback, but say so
   where the rollout was announced.
3. Read back, in this order. **The rollback is complete when all three hold:**
   - the two commands of step 3.5, with the **revert** commit: first its revision is applied, only then `rollout status` counts;
   - the command of "Live" shows **0 and 0** for every pod;
   - `just edge-smoke` passes. Alone it proves nothing here: from the workstation it looks the same before and after the revert.

   Step 3 says how long it takes, and what the operator reads when the revert does not arrive.

If the proxy is down and `git.chifor.me` with it, push the revert through a port-forward
(`docs/runbooks/edge-ingress.md`, "When git.chifor.me is behind the broken proxy"). A DaemonSet
rollout that stalls on its first pod leaves the other pods serving the old configuration:
`kubectl --context admin@ai -n edge rollout undo ds/edge-proxy` is **not** a fix, because Flux
re-applies `main`; revert in git.

### Close the tier

**Once any agent VM exists, the full revert is no longer a rollback.** It would put `.2`-`.4` back
in the LAN tier with agents behind them. From then on, to take the agent tier away, **close** it:

1. In one commit, on a branch: remove the three `agent_access` flags, set `agent_sources: []`, **keep** every line of
   `trusted_sources.exclude`, and render (`python scripts/edge/render.py`). The generator, the unit tests and the
   runtime fixture are green in this state, and so is `test_agent_pins` once the pin table is on `main`. The unit tests
   refuse everything between the whole tier and the closed one, so take all of it away in one commit.
2. Merge it. That fails closed: agents and hosts get 403 everywhere, except on a direct-mode host.
3. Read back, in this order. **The tier is closed when all three hold:** the two commands of step 3.5 with **this** commit; the command of
   "Live" shows **0 and 4** for every pod; `just edge-smoke` passes. From then on the access log has a 403 for each request of
   `.2`, `.3` and `.4`, for `relay`, `git` and `router` too, except on a direct-mode host.

**Open it again:** revert that commit, merge, and read back in the same way: "Live" shows 5 and 5.

**Give the hosts the LAN tier back:** first stop every agent VM on every host, as S21c's rollback rule already requires for the
firewall. Only then take the exclusion away too, merge, and read back as for the revert: 0 and 0.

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
`Forwarded` headers, and asserts that the backend receives each of the three headers exactly once,
equal to the peer, and none of the forged values. The check reads the raw list of headers, so a forged
value beside the right one is a failure too (`RuntimeChecks` in `scripts/tests/test_edge_render.py`).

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

## Not proven before the merge

- The proxy was not rolled. Of the estate only the edge's log was read (step 1).
  Steps 1 to 4 are the operator's.
- The table in step 2 lists what the repository suggests may be found on a host. The query of step 1 found none of it.
  A setting on a host that has not fetched for seven days is not found by it, only by the 403 it gets later.
- That an agent VM really arrives at the VIP as its host's address is S25a's proof (it needs
  S20b, S20c, S20e, S21c and a VM).
- The resolver path of an agent VM (VNet gateway to the LAN resolver to the VIP) is S20c's and
  S25a's.
