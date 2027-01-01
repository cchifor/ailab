# Runbook — edge ingress (`*.chifor.me`)

Standard: `docs/standards/edge-ingress.md`. Decision: ADR 0040. Plan and rollout phases:
`plans/2026-10-27-edge-ingress-plan.md`.

The rollout lands in phases P1-P9. A section marked **(from Pn)** describes tooling that phase
delivers; until then the step does not exist yet.

## Where things are

| What | Where |
|---|---|
| Host list, modes, auth, backends | `kubernetes/edge/hostnames.yaml` |
| Generated proxy config | `kubernetes/apps/apps/edge/proxy/Caddyfile` (never edit by hand: `just edge-render`) |
| Proxy workload | `kubernetes/apps/apps/edge/proxy/` (namespace `edge`, DaemonSet `edge-proxy`) |
| VIP | 192.168.2.51 on the Infra VLAN (Service `edge-proxy-infra`, MetalLB pool `edge-infra`, `kubernetes/apps/infrastructure/metallb-config/`). The former one, 192.168.0.51 on Home (Service `edge-proxy`, pool `edge`), is announced only by control planes on Home, and C2 left none there (`docs/runbooks/infra-zone-move.md`): use it for nothing |
| Apps VIP | 192.168.2.53 on the Infra VLAN (Service `edge-proxy-apps`, the apps listener `:8444`, the same pool `edge-infra`): the Workbricks Apps only, LAN only ("Workbricks Apps" below) |
| Gateway desired state / owned IDs | `kubernetes/edge/gateway.yaml` / `kubernetes/edge/gateway-state.yaml` |
| Cloudflare DNS | `kubernetes/infra/cloudflare` (local state in the operator's checkout) |
| Tunnel connector | `kubernetes/apps/apps/edge/cloudflared.yaml` |
| UniFi controller | Cloud Key Gen2 Plus, `https://192.168.1.152`, site `default` |

## Credentials

- **UniFi API key**: `UNIFI_API_KEY`, else the scoped OpenBao login `home-net-unifi`, which reads path
  `af/estate/unifi`, field `api_token`; its one other grant is the guest Wi-Fi passphrase's copy,
  `af/estate/unifi-guest-wifi`, read and update (`scripts/edge/unifi_key.py`;
  `docs/runbooks/openbao-estate-credentials.md`, "The UniFi key from the workstation"; never the breakglass
  token). Offline, `sops -d` the estate seeds (from P3). Never print it.
- **Cloudflare token**: as for the module (`kubernetes/infra/cloudflare/README.md`).

## Check the edge (from P2)

```bash
just edge-smoke                      # every registry host through the VIP, against its `smoke` outcome
kubectl --context admin@ai -n edge get ds edge-proxy
kubectl --context admin@ai -n edge get svc edge-proxy-infra -o jsonpath='{.status.loadBalancer.ingress[0].ip}'   # must be 192.168.2.51
kubectl --context admin@ai -n edge logs ds/edge-proxy -c caddy --tail=50
```

`just edge-smoke --as automation` expects what a lab static in the LAN tier gets (403 on the admin surfaces),
`--as agent` what an agent-tier source gets (the `agent_access` hosts and the direct ones; 403 elsewhere), and
`--as untrusted` 403 on everything that is not direct. For a machine that has no checkout,
`python scripts/edge/smoke.py --as agent --emit-sh` prints the checks as a curl script. On a Proxmox host only the
reviewed program for the hosts runs them; nobody logs in there for it. The agent tier, why the Proxmox hosts are
outside the LAN tier, and what is read instead are in `docs/runbooks/relay-agent-vm-edge-tier.md`.

Only a control plane on the Infra VLAN announces the VIP, and only while its `edge-proxy` pod is ready:
`kubectl --context admin@ai get nodes -L ailab.io/net-zone` shows `infra` for it. To find which one does, connect to
the VIP from a machine on that VLAN, check `ip neigh show 192.168.2.51` there and match the MAC to a control-plane
VM, or read the speaker logs in `metallb-system`. A machine on another network reaches the VIP through the gateway
and has no such entry.

**Every registry edit is followed by `just edge-render`**, and the registry is committed together with everything it
renders:
- the Caddyfile, and a `site-<certificate>.caddy` per other zone, both in `kubernetes/apps/apps/edge/proxy`;
- `kubernetes/edge/dns-records.json`;
- `kubernetes/edge/lan-hosts.json`.

From P4 the DNS plan refuses a registry it was not rendered from, and CI refuses stale generated files.

## Add a hostname (complete from P5)

Until P5, cloudflared still routes each host from its own rule in `cloudflared.yaml`, and the DNS
record comes from the Cloudflare module only from P4. A host added before then needs those two by
the old procedure (`docs/runbooks/internet-exposure.md`) as well, or only the LAN VIP serves it.
Steps 1-3 work from P2; step 4 needs the gateway reconciler (P3) and the registry-driven DNS (P4).

1. Add the entry to `hostnames.yaml`, with every security field and a `smoke` outcome. Start it at `edge: tunnel`
   and `lan_dns: false`, unless it is a `cluster_access` host: that one needs `lan_dns: true` (the renderer refuses
   it otherwise), so it is served from the LAN as soon as it merges. Run its LAN smoke in the PR's verification, not
   before the flip.
   - **Another zone.** A host in another zone sets `zone`, and `name` (`@` for the apex). That zone needs:
     - a `zones` entry;
     - a Certificate in `kubernetes/apps/apps/edge/certificates`;
     - its Secret mounted `optional: true` in `daemonset.yaml` (`CERT_PAIRS`, `PROBE_SNIS`; see "Certificates");
     - a zone id in `kubernetes/infra/cloudflare/dns.tf`, once it holds a published host (a zone of unpublished
       hosts needs none: no record);
     - DNS edit for the issuer token on that zone.
     A zone may nest in another (`sandbox.chifor.me` in `chifor.me`); every name then belongs to the inner zone.
   - **A wildcard.** `name: "*.<labels>"` serves every single label in place of the `*`. Only on a private,
     `publish: false` host outside the default zone, and never covering another host's name. The smoke and the
     cert-probe send `edge-smoke.<rest>`; `lan-hosts.json` leaves it out. It keeps `lan_dns: false` until a form of
     the record is known that the gateway's controller accepts: the controller refuses a wildcard CNAME (HTTP 400,
     2026-12-30), and the refused create stays in `gateway-state.yaml` as an intent that stops every later plan until
     `--forget '*.<labels>'` (see the "interrupted create" abort in "The gateway").
   - **Staged, `publish: false`.** The host gets no record and no tunnel route: Caddy's tunnel listener refuses
     it. CI refuses a `cloudflared.yaml` rule that routes its name past the proxy. Such a rule may only answer a
     fixed status, or go to the proxy's tunnel listener (`edge-proxy-tunnel:8080`), which refuses the name.
     Publishing it is a later change of its own,
     with two parts. First the connector: a `cloudflared.yaml` rule (and the config-revision bump), and the
     tunnel's DNS for its zone, which `just edge-dns-apply` creates. Then the flip to `publish: true` in the same
     change, the module's plan reviewed first.
2. In the SAME PR, if the backend has an ingress NetworkPolicy, admit the `edge-proxy` pods (namespace
   `edge`, `app.kubernetes.io/name: edge-proxy`), or the proxy cannot reach it and step 4 fails.
3. Run `just edge-render`. It rewrites the Caddyfile, the site files, `kubernetes/edge/dns-records.json` and
   `kubernetes/edge/lan-hosts.json`. Commit them all, and open the PR. CI validates the schema and the parity, checks
   that every generated file is current, and runs the runtime fixture. Merge, and wait for Flux to reconcile the
   policy and the proxy.
4. `just edge-smoke --host <name>` from the LAN. Only when it passes: set `lan_dns: true`,
   `just edge-render`, commit and merge; then `just edge-gateway-plan`,
   `just edge-gateway-apply --plan-hash <hash>`, and `tofu apply` for its DNS record from a checkout at
   that merge.

## Switch a host between tunnel and direct (from P4)

**To direct** (planned):
1. Set `edge: direct`, `just edge-render`, commit both files, merge. Flux updates the proxy, so WAN 443
   now serves the host.
2. `tofu apply` from a checkout at that merge: the DNS record becomes a DNS-only CNAME to the apex.
3. Check from outside: an external HTTP check of `https://<host>.chifor.me`. The proxy's access log
   shows the probe's public address. Resolvers answer with the CNAME and the apex's A record
   (Cloudflare flattens only the apex by default): that is expected. The apex A record must stay
   DNS-only (grey cloud); proxied, every direct host would resolve to Cloudflare and fail there.

**Per-host metrics are off** (since 2026-10-27, before WAN 443 opened): on a TLS server Caddy labels
its per-host metrics with whatever `Host` arrives, so from the WAN a scanner could grow Caddy's memory and
Prometheus without bound, and Caddy 2.11.7 has no producer-side bound short of dropping `per_host`.
EdgeUpstreamErrors reads per listener (`server`: direct, tunnel, redirect); the access log names the hosts
(`kubectl -n edge logs -l app.kubernetes.io/name=edge-proxy -c caddy`). The cost: one low-traffic host failing
100 % pages only if it carries over a fifth of its listener's requests (Gatus probes only a few edge URLs:
agentforge, Keycloak's realms, the registry). Follow-up: a bounded per-host availability signal, probes of the
registry's hosts through the VIP. Do not bring `per_host` back without
a bound; a scrape-time relabel would protect Prometheus only (and must not map unknown hosts to `_other`:
relabeling does not aggregate, it makes duplicate series within one scrape).

**To tunnel** (planned): on a branch, set the host to `tunnel` and `just edge-render`; run `tofu apply`
from that branch first, wait 300 s (the apex TTL), then merge (the proxy change). In an emergency do
both at once and accept up to 300 s of 403 for clients holding the old answer.

**Everything to the tunnel**: set `force_tunnel: true`, `just edge-render`, commit, `tofu apply` from
that commit, merge.

## DNS records and their state (from P4)

`kubernetes/infra/cloudflare/dns.tf` creates exactly the records in `kubernetes/edge/dns-records.json`,
which `just edge-render` generates from the validated registry. Plan and apply with `just edge-dns-plan`
and `just edge-dns-apply` (arguments pass through): they run `render.py --check` first, so the file is
the renderer's own output, not just self-consistent. Its plan FAILS (preconditions on the
output `edge_dns_artifact` for an untargeted plan, and on each record, which a `-target` plan keeps) when the file was not rendered
from the committed registry (a hash of it), when its records are not the ones rendered for that registry
(a hash over both: a record edited, added or dropped by hand), when its hostnames are not exactly the
registry's hosts, when it names another zone or tunnel, when a record has no valid shape, or when a record's
zone or name is not the one the registry gives that host (derived in the module, so recomputed hashes do not
help a renamed record). Fix the registry and re-render; never edit the JSON. `just edge-dns-guards-test` runs
these guards against forged files (`tofu test` with a mocked provider, in docker, no credentials).

Any registry edit moves both hashes, even one that changes no record (a `lan_dns` flip, a comment):
`registry_sha256` is over the registry text, and `binding_sha256` over that text plus the records. That
is the whole file; the LAN records live on the gateway (`gateway.py`), not here. `render.py --check`
(CI, every push) is what proves the committed file current.

**Applying.** A plain `tofu plan` of this module is not clean: the live Trueswarm admin gate was applied by
`scripts/trueswarm-admin-access.sh` with inputs `terraform.tfvars` does not hold. Export them first:
`TF_VAR_enable_trueswarm_admin=true`, `TF_VAR_enable_trueswarm_admin_e2e=true`,
`TF_VAR_publish_trueswarm_admin=false` (keeps that script's own pending DNS import out of an edge apply)
and `TF_VAR_trueswarm_admin_access_client_secret` (the trueswarm-admin checkout's
`deploy/foundation/admin-access-identity.sops.yaml`, `stringData.OIDC_CLIENT_SECRET`; or the value the
operator state already holds for the identity provider; never print it). The plan must then touch only
`cloudflare_dns_record.edge[...]`.

**Before P4's first apply** a single-record `-target` is refused (the moves are pending; tofu asks to target
`cloudflare_dns_record.edge` and `cloudflare_dns_record.tunnel` whole), so the first apply is untargeted.

**P4's first apply** moved the 27 records (`moved.tf`: `tunnel["x"]` became `edge["x"]`), imported
`relay` and created `edge-canary` (2026-10-27, state serial 48 to 49: "1 imported, 1 added, 0 changed,
0 destroyed"; the plan after it: no changes). `relay-import.tf` went in the next PR, so no import block
is left in the module. Adopting a record created outside Terraform again: one import block, applied,
then deleted in the next PR.

**Forward only.** Once the operator state holds `edge[...]` addresses, never plan or apply from a checkout
older than the P4 merge: it would destroy every `edge[...]` record and try to create `tunnel[...]` ones
on the same names. `tofu state list | grep -c 'dns_record.tunnel\['` is 0 on migrated state. To roll the
module back to pre-P4 code, back up the state, move the addresses back, then use the old checkout
(it has no `edge-canary`, so its plan deletes that record, which is fine):

```bash
cp terraform.tfstate terraform.tfstate.pre-rollback
for a in $(tofu state list | grep '^cloudflare_dns_record\.edge\['); do
  tofu state mv "$a" "cloudflare_dns_record.tunnel${a#cloudflare_dns_record.edge}"
done
```

**An interrupted replacement.** A CNAME/A switch deletes the record, then creates the new one. If the
apply stops in between:
- the record is gone remotely and from state: the next plan shows one create; apply it;
- the new record exists remotely but the apply did not save it: the create fails with "record already
  exists"; import it (`tofu import 'cloudflare_dns_record.edge["<host>"]' <zone_id>/<record_id>`, the id
  from the Cloudflare API), then plan clean.
No import block may target a record that is already managed: one would re-import a deleted id here and
block every plan, which is why the adopted records' blocks were deleted.

## Rehearse a mode change on edge-canary (P4)

Before the first real host changes mode (P6), run every DNS transition on `edge-canary` (a fixed answer,
nothing behind it) and record the evidence on the P4 PR. Each step is a registry edit on a scratch branch,
`just edge-render`, and a targeted apply from that checkout, with the inputs from "Applying" above.

Start the sampler in a second terminal BEFORE each apply, and keep it running until both resolvers have
shown the new answer for longer than the record's TTL. It logs each resolver's status (NOERROR, NXDOMAIN)
with the answer, so a gap is visible as such and not as an empty line:

```bash
while true; do for r in 1.1.1.1 192.168.0.1; do
  printf '%s %-11s ' "$(date +%T)" "$r"
  dig +noall +comments +answer edge-canary.chifor.me @"$r" | grep -E 'status:|IN' | sed 's/.*status: \([A-Z]*\).*/\1/' | tr '\n' ' '
  echo
done; sleep 1; done | tee -a canary-dns.log
```

```bash
tofu plan  '-target=cloudflare_dns_record.edge["edge-canary"]'
tofu apply '-target=cloudflare_dns_record.edge["edge-canary"]'
```

1. tunnel to direct (`edge: direct`): expected an in-place update, proxied CNAME to a DNS-only CNAME
   (answered as the CNAME plus the apex's A record).
2. direct to private (`exposure: private`, drop `edge`): expected a replacement, CNAME to A (provider
   5.24.0 planned the type change as `must be replaced` on 2026-10-27). Measure the NXDOMAIN window on
   both resolvers. Record what each plan actually says (`update in-place` or `must be replaced`).
3. private to tunnel: a replacement, A to CNAME.
4. Interrupt a replacement. One Ctrl-C lets tofu finish its in-flight call and save state, so it can only
   leave the first case of "An interrupted replacement" (the record deleted, the create never sent);
   rehearse that. The second case (created remotely, not saved) needs a hard stop during the create (a
   second Ctrl-C, or killing tofu); rehearse it too if you can time it, and record which case you got.

Record the provider and tofu versions, each plan's summary, each window and what each resolver answered.
A resolver that kept serving its cached answer through the replacement hides the gap: record that as
"not observed (cached until <time>)", never as a zero-length gap.
The canary ends in tunnel mode, as on main; discard the scratch branch.

## The gateway (from P3)

```bash
just edge-gateway-plan                         # prints the diff and a plan hash; never mutates
just edge-gateway-apply --plan-hash <hash>     # aborts if anything changed since the plan
just edge-gateway-plan --only dhcp             # first step on a rebuild ...
just edge-gateway-apply --only dhcp --plan-hash <hash>
```

- **Owned objects**: listed in `gateway-state.yaml` (commit it after every apply): the LAN network
  whose DHCP range the reconciler sets, its DNS records and its WAN forward. It never touches anything
  else: the Nextcloud forwards, the `*.lan` records, the other networks. On a controller the state
  does not know yet, take the network over first: `just edge-gateway-plan --adopt Home`, then apply
  that plan (bookkeeping only; the range changes only if it differs). Until then a range difference
  aborts.
- **The VIP's network**: the plan takes a VIP in Home (`lan.subnet`) or in the one other network that
  `gateway.yaml` names, `vip_network` (Infra, `192.168.2.1/24`, the gateway's address/prefix). It refuses any
  other, the gateway's own address, and Home's DHCP range. Infra's DHCP range is the home network's
  (`cchifor/home`), and the plan reads it from the controller:
  - `ERROR  vip ... lies inside the DHCP range ...`: the plan stops. Change the range on the home network's side,
    then plan again. There is no flag to pass it.
  - `WARN   the DHCP range of 192.168.2.0/24 was NOT checked ...`: the controller has no such network, has it with
    another gateway address or prefix, or its DHCP settings cannot be read. The apply would go on: look at the
    network on the controller first.
  - no such line: the range is clear of the VIP, or DHCP is off there.
- **Local records**: each `lan_dns` host is a CNAME to `edge-vip.lan`, whose one A record is the VIP
  (`gateway.yaml` `local_dns.vip_name`). Check a host with `nslookup -type=A <host> 192.168.0.1` (the
  alias, then 192.168.2.51) and `-type=AAAA` (a name, no addresses). An A record per host would let the
  resolver forward AAAA upstream, and a dual-stack client would take Cloudflare's IPv6.
  After every apply, run `just edge-gateway-plan` again and expect `no changes`: a controller that stores
  a CNAME value normalised (a trailing dot, another case) would otherwise show as an update on every run.
- **Guest records** (`gateway.yaml` `local_dns.guest_records`, from 2026-12-29): plain A records at a
  guest's own address, not the VIP: `dw1.lan`..`dw6.lan` for the dev-worker VMs. Each
  record's address is written there once, and nowhere else in the gateway's
  desired state. They are owned like the `lan_dns` records (the same state map, collision abort, `--adopt`,
  `--forget`). The plan refuses a name that `vip_name` or a `lan_dns` host also has, and an address at the
  VIP. A name is one label (at most 63 characters) under `.lan`. Never a bare label: a DHCP client's name
  answers as one, and the collision check cannot see those. Never a public name either: `dw1.lan` neither
  changes nor shadows `dw1.chifor.me`, which stays Cloudflare's. An address is a host in Home (`lan.subnet`)
  or in a `local_dns.guest_networks` network (`192.168.3.1/24`, the gateway's address/prefix), and never the
  gateway's own. After an apply, check with `nslookup dw1.lan. 192.168.0.1` (the trailing dot stops nslookup
  adding a suffix).
  - `op1.lan`, the operator VM `dev-operator`, left this map for its move to `Infra` (C2): a guest record may
    not point into `vip_network`. The gateway keeps that name, like `registry.lan`, as a hand-made record this
    tool does not own. To bring both back once the plan admits a host there (not the VIP, not the gateway):
    re-add each row at the address the controller holds, then `just edge-gateway-plan --only dns --adopt
    op1.lan --adopt registry.lan`, and expect `adopt` and no other operation. Adopting without the row is a
    collision abort, and a row at another address is an `update`.
  - What the gateway answers (measured 2026-12-29): a static record under its exact key only
    (`dev-worker-1.lan` answers, `dev-worker-1` does not), and a DHCP client's name as a bare label
    (`unifi`; `unifi.lan` does not answer).
  - Why `.lan` and not bare names: Windows sends no bare name to DNS on a machine without a DNS suffix (on
    the workstation, 2026-12-29, `Resolve-DnsName unifi -DnsOnly` answered, but `ping unifi` could not find
    the host). The owner's workstation alone has the connection suffix `lan` on its wired adapter
    (`Set-DnsClient -InterfaceIndex <idx> -ConnectionSpecificSuffix lan`, elevated), so `dw1` is asked as
    `dw1.lan`. Never change the network's DHCP domain, which every client gets.
- **Renumbering a guest that has a guest record** (the dev-workers' move to `192.168.3.N` is one):
  change its address in `local_dns.guest_records` in the same change as the guest's own edits (netplan,
  the tofu variable, `ipconfig0`: `docs/network-plan.md`), and its backend in `hostnames.yaml` if it has
  a web terminal (`dw1`..`dw4.chifor.me`). Then `just edge-gateway-plan --only dns`, which shows one
  `update` per moved record, and `just edge-gateway-apply --only dns --plan-hash <hash>`. Until that
  apply, the name points at the old address. The `ipconfig0` edit also regenerates the guest's SSH host
  keys, so the `known_hosts` lines for the short names go stale with the ones for the IP. Re-pin both
  after confirming the MAC (`docs/runbooks/dev-workers.md`, IP renumber).
- **Retiring a guest record** (its guest is gone, or the name is no longer wanted): delete its line from
  `local_dns.guest_records`; `just edge-gateway-plan --only dns` shows exactly one `delete`, then
  `just edge-gateway-apply --only dns --plan-hash <hash>` and commit `gateway-state.yaml`.
  - **When the name stays on the gateway as a hand-made record** (`op1.lan` in C2), the same change also drops
    its key from `gateway-state.yaml` `static_dns`, which is what `--forget` writes. Otherwise the next apply
    deletes the record ID that the hand-made record re-uses. The plan then shows no operation for the name.
    - It is one change, not a row removal plus a separate `--forget` apply: between the two, an apply would
      delete the record.
    - No `edge-gateway-apply` (`--only dns` or a full one) runs from before the guest's move until the change
      is merged: through the move, the hand edit on the controller, and the merge. Tell whoever applies the
      gateway when the window opens and when it closes. An apply from a tree that still has the row sets the
      record back to the old address. An apply from a tree without the row but with the state key deletes it.
    - After the merge, `just edge-gateway-plan --only dns` must show `no changes` before anyone applies.
- **An owned ID with another identity aborts**: a record whose key, a forward whose name, or a
  network whose name no longer matches the state (renamed, or the ID reused). Inspect it in the UI;
  `--forget <recorded name>` drops it, then `--adopt` if it is in fact ours.
- **Every owned object "gone from the controller", each with an unowned twin under the same key or
  name**: the controller re-IDed its objects. Between 2026-10-27 and 2026-11-08 a UniFi Network update
  replaced every ID with a UUID; names and contents were unchanged. Check `gateway.yaml`
  `lan.network_id` against the live network first. Then plan with `--forget <key> --adopt <key>` for
  every owned key, and apply only if the plan holds nothing but `forget` and `adopt`: those two are
  bookkeeping, while an `update` means the live content differs, so inspect it first. Re-planned on
  2026-11-08 for `Home` (`1255431b5b8215b942fc`) and on 2026-11-09 for the 17 records and the forward
  (`6e2e483d71bb8c436aed`); after both, an unfiltered plan reports no changes.
- **"collision" abort**: an unowned object has a key the registry wants. Inspect it in the UniFi UI;
  if it should be managed, run `--adopt <key>`. A second record with our key, a second forward with
  our name, or any other enabled forward on WAN 443 aborts even when ours exists, and every check runs
  again from a fresh read right before each change.
- **"interrupted create" abort**: a create's outcome is unknown. `--adopt <key>` takes the object only
  if it holds the fields the create sent (the state records them); otherwise delete it in the UI and
  `--forget <key>`.
- **The DHCP range** is changed only after a check that no active client holds an address the change
  gives back (other than its fixed IP); the check runs at plan time and again right before the write.
  Move or reserve those clients, or re-plan with `--ack-dhcp-leases` (it is part of the plan hash).
  Network-config changes still run in a declared window: UniFi has no conditional update, so a
  concurrent UI edit could be overwritten.
- **The WAN forward** (create, or an update that enables it) first needs the VIP to serve
  edge-canary's own answer with a valid certificate. `--skip-vip-check` overrides that, is part of the
  plan hash and prints a warning in the plan.

## Rollback

| Situation | Action |
|---|---|
| One host misbehaves direct | Switch it to tunnel (above) |
| All direct hosts | `force_tunnel: true` + `just edge-render` + `tofu apply` + merge |
| The proxy or MetalLB is broken (after P5) | (1) `force_tunnel` + `just edge-render` + `tofu apply`; (2) `git revert` of the P5 commit, which takes cloudflared back to per-host backends (app policies still admit cloudflared until P9); (3) set `lan_dns: false` for the affected hosts + `just edge-render`, then `just edge-gateway-plan` and `just edge-gateway-apply --plan-hash <hash>`; (4) wait out the caches (300 s public, 60 s local) |
| Stop serving the WAN at once | `port_forward.enabled: false` in `gateway.yaml`, then `just edge-gateway-plan` and `just edge-gateway-apply --plan-hash <hash>` |

Every apply, emergency or not, takes the hash of the plan it carries out; `--only` narrows both the plan
and the apply to one object type and is part of the hash.

**When git.chifor.me is behind the broken proxy**: push through a port-forward. It reaches the
cluster API through the Talos VIP, not the proxy:

```bash
kubectl --context admin@ai -n gitea port-forward svc/gitea-http 3000:3000
git push http://localhost:3000/cchifor/ailab.git HEAD:<branch>
```

Gitea mirrors to GitHub, where Flux reads.

## Recovery access without the proxy

From the LAN or the VPN:
- **Proxmox**: `https://192.168.2.2:8006` (also .3, .4).
- **QNAP**: `https://192.168.1.225`.
- **Dev-worker terminals**: `https://192.168.3.8` to `.11`.

These logins do not depend on the cluster. The OpenBao UI has no cluster-independent path; use
`kubectl port-forward` to `svc/openbao-ui`.

## Drain one proxy node (from P2)

```bash
kubectl --context admin@ai -n edge exec <edge-proxy-pod> -c caddy -- touch /config/drain   # readiness fails; MetalLB moves the VIP
kubectl --context admin@ai -n edge exec <edge-proxy-pod> -c caddy -- rm /config/drain
```

## Certificates (from P2)

One Certificate per registry zone renews through cert-manager:
- `edge/edge-wildcard` (`*.chifor.me`, `kubernetes/apps/apps/edge/proxy`) is the base pair: the catch-all, which the
  Caddyfile reads from its mount (required).
- `edge/specpulse-ai` (`specpulse.ai`, `auth.specpulse.ai`) and `edge/sandbox-c1` (`*.c1.sandbox.chifor.me`) are in
  the Flux layer `edge-certificates` (`kubernetes/apps/apps/edge/certificates`). Nothing depends on that layer. Their
  Secrets are mounted `optional: true`, and only in `cert-reloader`. A wildcard site is validated against the
  wildcard itself: a certificate for one name under it is refused.

Caddy picks the pair by SNI. The `cert-reloader` sidecar (`CERT_PAIRS`) judges each pair on its own:
- The base pair is reloaded within 5 minutes of a valid new one. Valid means it loads, pairs, and covers every
  default-zone host: the names on the Caddyfile's generated `# base-names:` line, checked the same way as below. A
  base pair for other names is refused like a broken one, and the reloader's log names what it does not cover.
- Another zone's pair is validated alone and staged in `/certs-staged`, an in-memory emptyDir. The pair must load and
  pair, and its certificate must cover every name of the zone's site. The second check is made by Go's TLS
  verification through a throwaway Caddy on 127.0.0.1:2443/2080. Only then is the zone's site file
  (`site-<certificate>.caddy`) activated. A pair that is missing, broken or for other names is never staged. The
  reloader's log says which names a refused pair does not cover. The last staged
  copy stays served, through reloads and Caddy restarts. Before the first good pair, the zone's names get the base pair
  and a 404.
- So a missing, stuck or broken `specpulse-ai` never holds back `*.chifor.me`. A broken base pair does block every
  reload; Caddy then keeps what it has.

`cert-probe` checks the certificate served for every name in `PROBE_SNIS`. Alerts, each naming its certificate or SNI:
- `EdgeCertNotLoaded` (a mounted pair, an absent one included, is not the loaded one) and `EdgeCertReloadFailing`:
  read the sidecar's log, `kubectl --context admin@ai -n edge logs <pod> -c cert-reloader`. It names the pair, and
  says whether it is not mounted, does not load, or is staged but has no site file.
- `EdgeCertExpiringSoon` (the stored certificate) and `EdgeCertServedExpiringSoon` (the served one): under 14 days.
- `EdgeCertProbeFailing`: the served certificate does not cover the name, or the handshake failed. For
  `specpulse.ai` this is also how an inactive site shows.

**A first issuance in a new zone.** Flux applies the Certificate and the proxy independently, in any order. The proxy
serves the zone once its pod's reloader finds the Secret. The kubelet fills an optional Secret volume within about a
minute of the Secret being created, and the reloader then needs one pass, at most 5 minutes. To see where it stands:

```bash
kubectl --context admin@ai -n edge get certificate specpulse-ai        # READY True: issued
flux get kustomizations edge-certificates                              # Ready: every Certificate in the layer is
kubectl --context admin@ai -n edge logs ds/edge-proxy -c cert-reloader | grep specpulse-ai   # staged / activated
```

The issuer's Cloudflare token (`cert-manager/cloudflare-api-token`) needs DNS edit on the zone, for `_acme-challenge`.
That is the issuer's own token, not the OpenTofu module's. If issuance is stuck, `kubectl --context admin@ai -n edge
describe challenge` names the failing step. Fix it. Nothing else waits on it.

**Taking a zone's certificate out (rollback).** Everything for the zone, the Certificate included, comes out in ONE
commit that builds and passes CI on its own. The zone's registry entries, generated files, ConfigMap entries, mounts,
probe names, aliases, Certificate and tests are coupled: CI checks each against the others. Removing them in separate
commits leaves a commit that cannot build. For example, the site file would be gone while `proxy/kustomization.yaml`
still lists it. Or a Certificate would remain with no registry zone, which
`Certificates.test_every_zone_has_a_certificate_covering_its_hosts` refuses (the edge's Certificates must be exactly
the registry zones' certificates).

1. **Phase 4 only, first:** the flip back to `publish: false`, as its own commit (the Cloudflare records, then the
   tunnel routes). See the specpulse-hosted runbook.
2. **The rollback commit.** All of these together:
   - the zone's hosts and its `zones` entry out of `kubernetes/edge/hostnames.yaml`, then `just edge-render`. This
     deletes the site file and regenerates the Caddyfile, `dns-records.json` and `lan-hosts.json`;
   - the site file's entry in `kubernetes/apps/apps/edge/proxy/kustomization.yaml` (`configMapGenerator`);
   - the pair in `daemonset.yaml`: its `CERT_PAIRS` entry, its volume and mount, and its `PROBE_SNIS` names;
   - the Certificate: its file in `kubernetes/apps/apps/edge/certificates` and its `resources` entry. The layer
     stays, with `resources: []` if it was the last one;
   - its name in the `EdgeCertExpiringSoon` regex, and that rule's test group for it in `edge-proxy-rules.test.yaml`;
   - the pods that alias the names to the VIP (`hostAliases`), their egress grants to the edge proxy, and the
     backends' ingress grants from it;
   - any cloudflared rule for the names;
   - the tests that pin the zone. For specpulse.ai:
     - `scripts/tests/test_edge_render.py`: the `SpecpulseHosts` class and
       `ZonesAndPublish.test_tunnel_only_names_refuse_every_other_edge` go. The class's two connector-check tests
       are generic, so they stay, on an unpublished fixture zone made with `zoned()`. So does
       `Rendering.test_no_store_comes_first_and_replaces_the_upstreams_own`. Drop the zone's hosts and site from the
       lists in `RegistrySchema.test_cluster_access_only_on_native_nongated_nonadmin_hosts`,
       `Rendering.test_cluster_tier_only_on_the_cluster_access_direct_handlers` and
       `Rendering.test_each_zone_gets_its_own_direct_site_and_certificate`;
     - `scripts/tests/test_edge_audit_callers.py`: `test_the_committed_hosted_specpulse_pods_reach_the_edge` goes
       (it pins the alias-only names);
     - the app's own edge and hostAliases checks. In `test_specpulse_hosted_identity.py`, the edge proxy's grant
       comes out of `IDENTITY_INGRESS_ALLOWLIST` and the expected grants, and
       `test_the_edge_grant_needs_the_namespace_the_pod_label_and_port_8080` goes. In
       `test_specpulse_hosted_phase2.py`, the edge entries come out of `IDENTITY_INGRESS`, `APP_INGRESS`,
       `EXPECTED_EGRESS` (`TO_EDGE`) and `HOST_ALIASES`, and `test_the_edge_grants_negative_fixtures` goes;
     - the runtime fixture (`scripts/tests/edge_runtime.py`): the zone's suites (`suite_specpulse`,
       `suite_specpulse_repeats`, `suite_specpulse_pinned` in the direct and forced suites), its sign-in cases in
       the log and failure suites, the error-log check for its hosts, and its name in `check_reloader`'s
       first check.

   On that commit, run `python3 scripts/edge/render.py --check`, the unit suites, `just edge-test`, rules-lint and
   manifest-lint (in docker). Merge it, and wait for `ds/edge-proxy` to roll. Then apply the gateway plan
   (`--only dns`), since the LAN names are the gateway's.

   Removing the Certificate in the same commit loses nothing the rollout relies on. cert-manager here runs without
   `--enable-certificate-owner-ref`, so pruning the Certificate leaves its Secret `<certificate>-tls` in place.
   Flux reconciles `edge-certificates` and `edge-proxy` in either order. Either way, a pod that has not rolled yet
   still has its mount and its staged copy, and a rolled pod reads neither. Only renewal stops, which a rollout
   does not need.
3. **Verify the rollout**, before anything else:
   - `just edge-smoke` passes for every remaining host;
   - `openssl s_client -connect 192.168.2.51:443 -servername edge-canary.chifor.me </dev/null 2>/dev/null | openssl x509 -noout -subject`
     names `*.chifor.me`;
   - `edge_cert_files_not_loaded{certificate="edge-wildcard"}` is 0 on every pod;
   - no pod mounts the zone's Secret:
     `kubectl --context admin@ai -n edge get ds edge-proxy -o yaml | grep <secret>` finds nothing.
4. **Then delete the Secret by hand.** cert-manager leaves it:
   `kubectl --context admin@ai -n edge delete secret <certificate>-tls`. This is not a commit.

Until step 2 has rolled out, a pod still serves its last staged copy for the zone. A pod rolled by step 2 has neither
the site nor the mount.

The runtime fixture (`just edge-test`) proves the states that a pod can pass through in between. A zone's pair is
missing, broken or for other names, or a pod starts without its Secret, and in each the wildcard is still served and
renewed. The fixture does not run the commit sequence itself.

## Inventory notes

- **Gateway**: UniFi UXG (`UXGA6AA`). WAN1 is PPPoE; `Internet 2` is configured but not connected,
  so there is no WAN failover. DDNS for `chifor.me` and `chifor.net` runs on the gateway.
- **WAN forwards**:
  - 9443 -> 192.168.0.160:443 and 80 -> 192.168.0.160:80 (Nextcloud, not ours);
  - 443 -> 192.168.2.51:443 (`ailab-edge-https`, from P3);
  - none to 192.168.2.53, the Apps VIP: the Apps are LAN only, and `gateway.py` stops every plan while any forward
    targets it (ADR 0040, amendment 2026-12-26).
- **Removed 2026-10-27**: the dead 443 -> .250 (`k8s`) and 22 -> .68 (`git`) forwards. The DHCP pool
  then started at .50 (cloud-ci-11's static address) and now starts at .57 (since 2026-12-21).

## Workbricks Apps: `*.c1.sandbox.chifor.me` (interim)

Registry host `sandbox-c1-apps` sends every `<label>.c1.sandbox.chifor.me` straight to the cell's
`sandbox-router.workbricks-c1:8080`, until a cell Gateway replaces it (`docs/runbooks/workbricks-cell.md`). Private:
the admin tier on the apps listener (`:8444`, the Apps VIP 192.168.2.53's `:443`, LAN only), 404 on the tunnel
listener, no Cloudflare record. `auth: native`, the router
decides; `strip_cookies` drops `Cookie`, `Set-Cookie` and `Clear-Site-Data`. The edge proxy has no egress policy, so
it reaches the router once the cell's own default-deny admits `edge/edge-proxy` on 8080 (the cell's change, not this
repo's).

After the merge:
1. `kubectl --context admin@ai -n edge get certificate sandbox-c1` is READY, and the reloader log says it staged and
   activated `sandbox-c1` (see "Certificates"). `EdgeCertProbeFailing` for `edge-smoke.c1.sandbox.chifor.me` clears.
2. `just edge-smoke --host sandbox-c1-apps` from an admin-tier LAN device: 502 until the cell runs the router, then
   404 (a label it does not route). Narrow `smoke` to 404 once the cell serves.
3. No LAN record yet: the UniFi controller refuses a wildcard static-DNS CNAME (HTTP 400 on
   `*.c1.sandbox.chifor.me` -> `edge-vip.lan`, 2026-12-30), so the host has `lan_dns: false` and the gateway plans
   nothing for it; until then a LAN client reaches an App with `--resolve <name>:443:192.168.2.53`. Once the form the
   controller accepts is known: set `lan_dns: true`, render, then `just edge-gateway-plan --only dns` shows two
   creates, `edge-apps-vip.lan` A `192.168.2.53` and the wildcard CNAME to `edge-apps-vip.lan`;
   `just edge-gateway-apply --only dns --plan-hash <hash>`, commit `gateway-state.yaml`, and check that
   `dig +short app1.c1.sandbox.chifor.me @192.168.0.1` ends with `192.168.2.53`. No `tofu apply`: the host has no
   Cloudflare record.

Accepted risk (standard §10; the owner, Workbricks decision 0073): the Apps share `chifor.me`'s registrable domain with
the admin services, so script on an App page could read non-HttpOnly `chifor.me` cookies and set `Domain=chifor.me`
ones. Hence never published and LAN admin tier only, which the registry enforces for every name under
`sandbox.chifor.me`, until a dedicated registrable domain with its public-suffix entry exists.

Every answer on these hosts carries a policy and `worker-src 'none'` (ADR 0040, amendment 2026-12-26). To check it on
the live edge (the Apps VIP 192.168.2.53), look for two lines in each answer below, `content-security-policy:
default-src 'none'` and then `content-security-policy: worker-src 'none'` (a router answer: its own policy, then the
second one):
- the 403, from a LAN device outside the admin tier:
  `curl -sS -o /dev/null -D - --resolve app1.c1.sandbox.chifor.me:443:192.168.2.53 https://app1.c1.sandbox.chifor.me/`;
- the 502, from the admin tier while the router has no ready endpoint: the same command without `-o /dev/null`. The
  body is `502` and there is no `server:` line;
- the redirect, from dev-operator (`ssh c4@op1.lan`, 192.168.2.13). The LAN tier's rule to 192.168.2.53 from the other
  networks is tcp 443 only, so a LAN device there cannot reach the Apps VIP's :80. dev-operator is on Infra with the
  Apps VIP, so no gateway rule is in the way, and it is in the LAN tier, so the redirect answers it:
  `curl -sS -o /dev/null -D - --resolve app1.c1.sandbox.chifor.me:80:192.168.2.53 http://app1.c1.sandbox.chifor.me/x`;
- the redirect listener's 404 for a name no host serves, the base and two labels down, from dev-operator too:
  `curl -sS -o /dev/null -D - --resolve c1.sandbox.chifor.me:80:192.168.2.53 http://c1.sandbox.chifor.me/x`, and the
  same for `a.b.c1.sandbox.chifor.me`.

**The apps listener** (ADR 0040, amendment 2026-12-26). The App hosts have the Apps VIP and a listener of their own,
`:8444`, which reads request heads up to 1 MiB (Workbricks decision 0012, the cookie bomb). The direct listener `:8443`
on the VIP keeps its 64 KB cap, which Authelia's buffers are sized to, and serves no App: an App name sent to .2.51 gets
the catch-all's 404 with the policy. Past 1 MiB plus 4 KiB of head, Go still answers its own 431, text/plain, with no
policy; the limit counts the request line, so a URL that long gets it as a cookie flood does. The listener raises
that bar from 64 KB; no limit removes the 431, an open exception to rule 12 (ADR 0040). The Service is
`edge-proxy-apps` (pool `edge-infra`, announced from the Infra control planes with the VIP); the NetworkPolicy admits
`8444` from the LAN tier's ipBlocks only; no gateway forward targets the address. The gateway routes LAN clients on
other networks to it like the VIP: the LAN tier's tcp 443 rule to 192.168.2.53 is the networking side's, as for
192.168.2.51. It is 443 only: the Service's :80 is the https redirect, which no other network needs, so it answers the
Infra segment alone, and its checks above run from dev-operator. Live checks, after the roll:
1. `kubectl --context admin@ai -n edge get svc edge-proxy-apps` shows `EXTERNAL-IP 192.168.2.53`.
2. No LAN record yet (step 3 above): the checks below use `--resolve`. Once the record exists,
   `dig +short app1.c1.sandbox.chifor.me @192.168.0.1` ends with `192.168.2.53`.
3. From the admin tier:
   `curl -sS -D - --resolve app1.c1.sandbox.chifor.me:443:192.168.2.53 https://app1.c1.sandbox.chifor.me/` gives the
   router's answer, or the edge's 502 while it has none, with a policy.
4. The ~700 KB head from a LAN device outside the admin tier: `403` with the policy on .2.53, not `431`; and still
   refused on .2.51. curl 8.5 sends no more than about 128 KB of headers over HTTP/1.1, so use this raw client, with
   `<vip> <name>` = `192.168.2.53 app1.c1.sandbox.chifor.me`, then `192.168.2.51 app1.c1.sandbox.chifor.me`. .2.51
   stops reading at its 64 KB cap, answers `431` and closes with most of the head unsent, so the connection can be
   reset before its answer is read: there the client prints `431`, or `send cut short` / `read ended by
   ConnectionResetError` with `(no answer)`, and either means refused. On .2.53 only the `403` passes; a reset there
   is a failure:
  ```
  python3 - <vip> <name> <<'PY'
  import socket, ssl, sys
  vip, name = sys.argv[1], sys.argv[2]
  ctx = ssl.create_default_context()
  ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # .2.51 serves no App pair: only the status matters
  s = ctx.wrap_socket(socket.create_connection((vip, 443), timeout=30), server_hostname=name)
  cookie = "; ".join("wb%d=%s" % (i, "x" * 4090) for i in range(170))  # ~700 KB
  try:  # .2.51 stops reading at its cap: the rest of the send can be refused
      s.sendall(("GET / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nCookie: %s\r\n\r\n" % (name, cookie)).encode())
  except OSError as e:
      print("send cut short:", type(e).__name__)
  got = b""
  try:  # read what did arrive, the 431 included, whatever the send did
      for chunk in iter(lambda: s.recv(65536), b""):
          got += chunk
  except OSError as e:
      print("read ended by", type(e).__name__)
  print(got.split(b"\r\n\r\n")[0].decode(errors="replace") or "(no answer)")
  PY
  ```
5. `curl -sS -k -D - --resolve app1.c1.sandbox.chifor.me:443:192.168.2.51 https://app1.c1.sandbox.chifor.me/` gives
   the catch-all's `404` with the policy (`-k`: .2.51 serves the `*.chifor.me` pair, which does not cover the name).
6. `just edge-gateway-plan` shows no port-forward change, and no error naming the Apps VIP. From off the LAN, the WAN
   address answers only as .2.51 does: an App name gets the 404, never an App.

## In-cluster callers of the cluster_access hosts (router, relay, the hosted SpecPulse names)

Since 2026-12-08, pods resolve `router.chifor.me` and `relay.chifor.me` to the VIP: Talos static hosts, from
`kubernetes/edge/lan-hosts.json` `cluster_hosts` (the registry's `cluster_dns` hosts). The other `cluster_access`
hosts (`specpulse.ai`, `auth.specpulse.ai`; ADR 0040, amendment 2026-12-14) are not node-pinned: only a pod whose
`hostAliases` map the name to the VIP reaches the edge that way. Every other pod uses public DNS (none for an
unpublished host). `lan-hosts.json` `cluster_access_hosts` lists both kinds. A pod in a namespace that restricts egress needs a grant to the
edge-proxy pods on 8443, in `kubernetes/apps/apps/edge/proxy/cluster-egress.yaml`. Without one, its calls time out.
That happened to the Strive Assistant on 2026-12-08, 20:03-20:10Z.

- **Before adding a caller,** or after any deploy that adds one, run `just edge-callers-audit`. It is read-only and
  uses the live cluster. It lists every caller and exits 1 on a BLOCKED one.
- **Workloads that only name a host in config,** and never call it, go in `scripts/edge/cluster-callers-ignore.txt`,
  with the reason.
- **Pods with a `hostAliases` entry to another address** do not use the VIP. One that aliases the name to the VIP
  does, and is audited like a node-pinned caller (the hosted SpecPulse pods; their grants are
  `kubernetes/apps/specpulse-hosted/*/networkpolicies.yaml`, `*-to-edge`). A restricted pod whose containers set `HTTPS_PROXY` is OK only as an
  assumption (Node fetch ignores the variable by default), so give real callers a direct grant. The audit also models
  CiliumNetworkPolicy and CiliumClusterwideNetworkPolicy egress rules.
