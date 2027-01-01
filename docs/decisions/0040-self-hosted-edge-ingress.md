# ADR 0040 — Self-hosted edge ingress, with the Cloudflare tunnel as a per-host fallback

**Status:** ACCEPTED (2026-10-27), owner-directed: *"A by default but also keep C so we can switch
across them. On A, document it in ailab repository and as a standard / specification in docs, and
automate everything so we can easily install it in a new infrastructure or reinstall it if
needed."* Constraint stated the same day: *"I don't want to pay anything"* (no VPS).

**Supersedes** the "Internet exposure" section of ADR 0007 (Cloudflare Tunnel as the only public
path, with Cloudflare Access gating the admin UIs). ADR 0007's storage and observability sections
stand. **Standard:** `docs/standards/edge-ingress.md`. **Plan with the Codex review trail:**
`plans/2026-10-27-edge-ingress-plan.md`. **Runbook:** `docs/runbooks/edge-ingress.md`.

## Context

Every web hostname was published only through the Cloudflare tunnel, so callers on the LAN and in the
cluster left the house and came back. Measured 2026-10-27, `router.chifor.me/health` took 65-80 ms
from dev-worker-1 through Cloudflare's Bucharest PoP, against about 1 ms to a LAN host. The larger
costs were not latency:

- Cloudflare terminates TLS, so it reads every prompt, every line of code the agents send, and
  the bearer keys.
- Internal LLM access failed with the WAN even for local models.
- The edge's 100 s origin timeout and bot checks applied to internal calls.
- All LAN callers shared one address in per-client limits.

The home connection has a public IPv4 owned by the UniFi gateway (no CGNAT), and the gateway's DDNS
already keeps `chifor.me` on it. Free alternatives were compared:
- A VPS relay (Pangolin, or an SNI relay over WireGuard) was ruled out by the no-cost constraint.
  Oracle's free tier reclaims idle instances.
- Pangolin also decrypts on the relay.
- Tailscale Funnel has no custom domain.

## Decision

1. **One front door for both paths.** An in-cluster Caddy proxy (`edge/edge-proxy`) serves every
   in-scope hostname, on the VIP 192.168.0.51 for the LAN and the gateway's port forward, and on a
   tunnel-only listener for `cloudflared`.
2. **A registry decides each host's mode.** `kubernetes/edge/hostnames.yaml` declares exposure,
   edge mode and authentication per host. The Caddy config, the Cloudflare DNS records and the
   gateway's local DNS are generated or reconciled from it.
3. **Direct is the target default and the tunnel stays.** Hosts start in `tunnel` and move to
   `direct` one at a time after verification. `edge: tunnel` (one host) or `force_tunnel` (all)
   returns them, and Caddy serves every public host on the tunnel listener in every mode.
4. **Admin surfaces become private.** They are reachable from the LAN and VPN only, authorised by
   the TCP peer, and the VPN is the gateway's WireGuard server. Until that VPN works they stay
   tunnel + Access from outside.
5. **Authentication does not depend on the mode.** Hosts without per-person auth get Authelia
   forward-auth, admins only, before any LAN exposure.
6. **Caddy, not Traefik.** The estate's apps trust `CF-Connecting-IP`. Caddy computes the client
   address per listener (`trusted_proxies`, `client_ip_headers`) and overwrites that header for
   every backend; Traefik needs a third-party plugin for the tunnel path.
7. **MetalLB, not Cilium L2 announcements.** Cilium documents its L2 announcements as incompatible
   with `externalTrafficPolicy: Local`: the lease ignores whether the node has a ready endpoint.
   MetalLB elects among nodes with a ready endpoint, which keeps both client addresses and
   failover. Cilium is not changed.
8. **The gateway is code.** `scripts/edge/gateway.py` reconciles the UniFi forward, the local DNS
   records and the DHCP range. It owns only objects whose IDs it has recorded, and its plan and apply
   are bound by a hash. DDNS stays a read-only check.

## Consequences

- **What leaves Cloudflare**: LAN callers (dev-workers, reviewers) reach hosts in about 1-2 ms, and
  Cloudflare no longer sees that traffic. For direct hosts it sees no traffic at all.
- **What the internet reaches**: the control-plane nodes, through the gateway's TCP 443 forward,
  with no upstream volumetric protection or WAF. The bounds are resource limits and header
  timeouts; the remedy is tunnel mode per host or globally. CrowdSec is a separate, optional
  decision.
- **Connection interruptions**: a change of announcing node, a proxy rollout, or a certificate
  reload more than 5 minutes old ends open connections, and clients reconnect.
- **Unverified LAN origins**: Proxmox, QNAP and the dev-worker origins are still not verified by
  certificate. ADR 0007's open item carries over.
- **Offline**: the guarantee covers LAN clients on the gateway resolver using bearer-token APIs;
  in-cluster callers keep public DNS, except for `router` and `relay` (amendment 2026-12-08).
- **Recovery**: needs no proxy. LAN/VPN users reach Proxmox, QNAP and the dev-workers on their
  addresses, and a fix reaches Gitea through a `kubectl port-forward`.
- **Inventory fixes this work made** (2026-10-27): two dead WAN forwards removed (443 -> .250 and
  22 -> .68), and the DHCP pool moved to start at .52. It had started at .50, colliding with
  cloud-ci-11's static address. The `Home` network is a /23.

## Amendment 2026-12-08: a cluster tier for `router` and `relay`

**Why.** Cloudflare's origin timeout cuts a long non-streaming LLM call at about 125 s. Measured the
same day: a call through Cloudflare returned 524 at 126 s, the same call on the LAN path returned 200
at 166 s. In-cluster callers resolve public DNS, so they took the Cloudflare path. Pointed at the
VIP they got 403: a pod (10.244.0.220 on talos-cp2) arrives with its own pod IP as `remote_ip`
(there is no SNAT), which is outside the LAN tier.

**What.** A third source tier, `cluster_sources` (the pod CIDR 10.244.0.0/16), and a per-host
`cluster_access` flag, true only on `router` and `relay`. On the direct listener those two hosts admit
LAN or cluster sources (`@not_lan_or_cluster`). The validator refuses `cluster_access` on an
`access_gated` host, a private or admin-tier host (restricted paths) and a host without `auth: native`,
and refuses cluster sources that overlap the LAN. The two hosts are listed as `cluster_hosts` in
`kubernetes/edge/lan-hosts.json` so the Talos node host entries can point them at the VIP.

**What does not change.** Cloudflare and the tunnel stay the path for every external client, and the
tunnel listener is byte-identical. SSO-gated, `access_gated`, private and admin hosts, and every other
host, still refuse cluster sources with 403.

**Risk accepted.** In-cluster callers of these two hosts skip Cloudflare's WAF and rate limits. Both
hosts authenticate every request natively, and no router key restricts source addresses (verified).

## Amendment 2026-12-14: a second zone, an unpublished staging state, and node pinning split from cluster admission

**Why.** Hosted SpecPulse (`plans/2026-12-14-specpulse-hosted-signin.md`, decisions D7 and D8, phase 3) has
`specpulse.ai` and `auth.specpulse.ai` in another Cloudflare zone. Both must be reachable from the LAN and the
cluster before they are public, so the owner can test sign-in and the pods can reach their own public authority.
The registry had three limits:
- it held one zone;
- every public host got a Cloudflare record and a tunnel route;
- every `cluster_access` host was pinned to the VIP on every Talos node.

**What.**
- **Zones.** `zones` maps each zone to the certificate the direct listener serves for it. Hosts keep their stable ids,
  which remain the Caddy matcher names, the `dns-records.json` keys and the OpenTofu addresses. Two optional fields
  place a host: `zone` (default: the registry's `zone`, `chifor.me`) and `name` (default: the id; `@` is the apex).
  Every resolved name is unique.
  - The default zone keeps the catch-all site `https://:8443` in the Caddyfile. Each other zone is a named site with
    its own `tls` pair, so Caddy picks the pair by SNI while routing and trust still follow Host. That site is a file
    of its own, `site-<certificate>.caddy`, which Caddy loads only once its pair has been validated and staged (see
    Certificates).
  - `direct_target` (`chifor.me`, the DDNS-kept name) is the CNAME target of every direct host, in every zone. A
    direct host at a zone apex would otherwise be a CNAME to itself. The renderer refuses a host at that name, and the
    module refuses a CNAME to itself.
  - The Cloudflare module maps each zone to its id (`specpulse.ai` = `d1529cf706dc047f91da5c71abe722f6`).
- **`publish`** (default true). With `publish: false` the host has no Cloudflare record and no tunnel route: the
  tunnel listener answers 404 for it. Only the direct listener's tiers reach it, which are the LAN, plus the cluster
  tier with `cluster_access`.
  - `publish: false` is refused unless the host is pinned `edge: tunnel`. `edge: direct` serves any WAN source that
    sends the Host, record or not. `edge: default` would do the same after a later `edge_default: direct`.
  - `specpulse.ai` and `auth.specpulse.ai` are refused any other edge while their only rate limit is Cloudflare's.
  - The module derives its expected record set from the published hosts. A resource precondition rejects a record
    for an unpublished host, even in a targeted plan.
  - Phase 4 flips `publish: true`.
- **`cluster_dns`** splits node pinning from cluster admission.
  - `cluster_access` still only admits the pod CIDR on the direct listener.
  - `cluster_dns` (needs `cluster_access`) lists the name in `lan-hosts.json` `cluster_hosts`, which the Talos
    modules read. `router` and `relay` carry both, so both Talos plans are unchanged.
  - A `cluster_access` host without `cluster_dns` resolves to the VIP only in pods whose `hostAliases` map it there.
    That is how its callers resolve it, and it is not an access boundary. Any pod that may send to edge-proxy TCP
    8443 and sends the name is admitted, as for every `cluster_access` host. Hosted SpecPulse's app pod aliases
    both of its names; its Keycloak pod aliases `auth.specpulse.ai`.
  - `lan-hosts.json` `cluster_access_hosts` lists every cluster-admitted name for `just edge-callers-audit`. The audit
    counts an alias-only name only where a pod aliases it to the VIP.
- **Certificates.** The direct listener holds one cert-manager Certificate per zone. No other zone's certificate can
  stop `*.chifor.me` from being served or renewed, whether it is missing, stuck or broken:
  - `edge/specpulse-ai` (DNS-01, `letsencrypt-cloudflare`, both names) lives in its own Flux Kustomization,
    `edge-certificates` (`wait: true`), and nothing depends on it. A first issuance that does not complete leaves
    only that layer unready.
  - Its Secret is mounted `optional: true`, and only in `cert-reloader`, so the pod starts without it.
  - The Caddyfile reads only the base pair (`edge-wildcard`) from its mount. It imports the other zones' sites from
    `/certs-staged/sites/*.caddy`, an in-memory emptyDir that only `cert-reloader` writes.
  - `cert-reloader` validates each pair on its own, using Caddy's own loader on a config that holds only that pair.
    For another zone's pair it also checks that the certificate covers every name the zone's site serves. The check
    is Go's TLS verification, made through a throwaway localhost Caddy. It stages the exact bytes it validated at
    `/certs-staged/<certificate>.pem`. Only after that, and after validating the whole config with the site
    included, does it write the site's pointer and reload.
  - A pair that is missing, broken or for other names is never staged. The last staged copy stays served, through reloads and Caddy
    restarts, until a good pair replaces it. Before the first good pair, the catch-all site answers that zone's names
    with the base pair and a 404.
  - A broken base pair still blocks every reload, as before, because the reload reads it. Caddy then keeps what it
    has. So does a valid base pair for other names: a new base pair must also cover every name of the base site
    (every default-zone host, the Caddyfile's generated `# base-names:` line), checked the same way. A pod that
    starts on such a pair serves it, since Caddy reads the mount itself; `cert-probe` catches that.
  - `cert-probe` checks every name (`PROBE_SNIS`), and the gauges and alerts carry the certificate or the SNI.
  - `scripts/tests/edge_runtime.py` checks the exact fingerprints served in three cases: a wildcard renewal while the
    other pair is broken or missing, a cold start without the other Secret, and a Caddy restart on the staged copy.
- **LAN DNS.** With `lan_dns: true`, both names go into `lan-hosts.json` `hosts`. The gateway serves them as CNAMEs
  to `edge-vip.lan` once `gateway.py` applies them. The `lan_direct_dns` role, where enabled, pins them to the VIP in
  `/etc/hosts` at its next converge. LAN clients use the direct listener, where the LAN tier is admitted, as for every
  `lan_dns` host.
- **Logs.** Every host's access and error logs drop `Referer`, `Location`, `Cookie` and `Set-Cookie`. OAuth `state`,
  `code` and `iss` travel in the first two, and the query was already replaced.

**What does not change.**
- The chifor.me hosts' routing, records and OpenTofu addresses. In `dns-records.json` only the hashes move.
- The tunnel listener for every published host.
- The Talos host entries.
- The `cluster_access` refusals. `restricted_paths` are not used for the new hosts: `/healthz` on `specpulse.ai` and
  everything outside Keycloak's sign-in allowlist on `auth.specpulse.ai` get 404 from explicit routes.

**Risk accepted.**
- The LAN tier includes the dev-workers and CI runners, which run agent- and PR-written code, so they reach both
  sign-in hosts. This is accepted because the same paths go public in phase 4.
- In-cluster callers skip Cloudflare's WAF and rate limit, as for `router` and `relay`.
- A `specpulse-ai` issuance that does not complete leaves the two names unserved, or served from the last staged
  copy, until it is fixed. `EdgeCertNotLoaded` and the cert-probe failure name the certificate. Nothing else waits on
  it.
- The site of another zone comes up a few seconds after a new pod's Caddy, at the reloader's first pass. Until then,
  that pod answers the zone's names with the catch-all's 404. A pod's readiness does not depend on it, so that this
  zone can never hold the VIP back.

## Amendment 2026-12-25: nested zones, a private wildcard, and cookie stripping (the Workbricks Apps, interim)

**Why.** The Workbricks cell `c1` serves each App installation at `<label>.c1.sandbox.chifor.me`, one label under
its `APPS_DOMAIN`. Until a cell Gateway takes over, the edge proxy routes those names straight to the cell's
`sandbox-router`. Owner decisions, through the operator: LAN only, a cert-manager DNS-01 certificate plus a UniFi
local wildcard record, and no public DNS record. The registry could not express this: it refused nested zones and
wildcard names, and nothing kept cookies from an App.

**What.**
- **Nested zones.** A zone may sit inside another (`sandbox.chifor.me` in `chifor.me`). Every name belongs to its most
  specific zone, so each name has one site and one certificate. A zone of unpublished hosts needs no Cloudflare zone
  id; the module refuses a record in a zone it has no id for.
- **Wildcard names.** A leftmost `*` label matches exactly one label, as Caddy, a certificate and a resolver match it.
  It is allowed only on a private host with `publish: false`, outside the default zone. The default zone's site is
  the catch-all, and `*.chifor.me` cannot cover a wildcard below it. A wildcard that covers another host's name is
  refused, not ordered.
- **Consumers.** The smoke and the cert-probe send `edge-smoke.<rest>`, and `lan-hosts.json` leaves wildcards out,
  because it feeds `/etc/hosts`. The gateway serves one wildcard CNAME to `edge-vip.lan`. `cert-reloader` checks the
  wildcard itself, so a certificate for one name under it is refused.
- **`publish: false` on a private host** is a lasting state: no Cloudflare record, not even the A record to the VIP.
  The host is served only on the LAN, through the gateway's local record.
- **`strip_cookies`.** The request's `Cookie` never reaches the upstream. No `Set-Cookie` reaches the client, a 101
  Switching Protocols included, which is why the host-level `header -Set-Cookie` sits next to `header_down`. No
  `Clear-Site-Data` does either (host-level `header -Clear-Site-Data`): its `"cookies"` type clears the cookies of the
  answer's registrable domain, so one App answer would sign the browser out of every `chifor.me` service. It is
  required for every name at or under `sandbox.chifor.me`, whatever its zone (Workbricks decision 0012), and so is
  private with `publish: false`.
- **The host** `sandbox-c1-apps` (`*.c1.sandbox.chifor.me`) uses certificate `edge/sandbox-c1` in the layer
  `edge-certificates`. The admin tier reaches it on the direct listener; the tunnel listener answers 404.

**Risk accepted (interim), by the owner** on 2026-12-25 ("sandbox.chifor.me, private only"), as recorded in Workbricks
decision 0073 (https://git.chifor.me/cchifor/workbricks/pulls/723).
- **The risk.** App pages share `chifor.me`'s registrable domain, so they are same-site with `sso`, `id`, `relay`, the
  router and every other App. Their script can read non-HttpOnly `chifor.me` cookies and set `Domain=chifor.me` ones,
  and the cookie strip protects only the Workbricks servers.
- **The grounds.** Only first-party App code runs, with the runtime's cookie APIs turned off, and only on the LAN.
- **The guard.** The route is never published: the registry refuses any name at or under `sandbox.chifor.me` that is
  not private with `publish: false`.
- **The end.** The exception ends before any WAN exposure. That needs the owner's yes and a dedicated registrable
  domain with its public-suffix entry shipped. 0073 supersedes, in part and until then, Workbricks decision 0012's
  "registrable domain used for nothing else" (standard §10).

## Amendment 2026-12-25: an agent tier, and the Proxmox hosts out of the LAN tier

**Status of this amendment:** in force with the merge of ailab #2741 (owner approval OA3 of the relay VM-per-agent
provider plan). The merge is the rollout, by `docs/runbooks/relay-agent-vm-edge-tier.md`.

**Why.** Relay agent VMs (relay repository, `docs/plans/2026-12-25-vm-provider/plan.md`, section A5) sit on a
Proxmox SDN VNet per host and leave it SNATed to the host's LAN address: `192.168.0.2`, `.3` or `.4`. Those
addresses were in the LAN tier, so a guest that is root and runs code we did not write would have been served
every tunnel-mode host. Excluding the three addresses alone would cut agents off from `relay`, `git` and `router`,
which are tunnel-mode hosts served to the LAN tier only on the direct listener. Cloudflare is not a substitute:
its origin timeout cuts long calls (amendment 2026-12-08).

**What.** One change with two halves. The three addresses are added to `trusted_sources.exclude`. A fourth source
tier, `agent_sources`, lists the same three addresses, and a per-host `agent_access` flag, true only on `relay`,
`git` and `router`, admits that tier besides the LAN on the direct listener (`@not_lan_or_agent`,
`@not_lan_or_cluster_or_agent`). The validator refuses an agent source that is not a single IPv4 address, that is
still inside the LAN tier, or that overlaps the cluster tier or the tunnel's trusted proxies. It refuses
`agent_access` on an `access_gated` host, a private or admin-tier host (restricted paths), a host without
`auth: native`, a `publish: false` host and a host without `lan_dns`. The set of flagged hosts is held by
`test_edge_render` (`AgentTier`) and, once the estate pin table
(`kubernetes/infra/relay-agent-identity/agent-pins.yaml`) is on `main`, by `test_agent_pins` as well.

**What does not change.** The tunnel listener answers as before. The admin tier, the rest of the LAN tier and the
cluster tier are as before. The private and the Access-gated hosts refused the three addresses already. **What does:**
because the three left the LAN tier, every other tunnel-mode host answers them with 403 where it served them, and so
does the HTTP redirect (port 80), for every name of the registry, where it answered them 308.

**Costs accepted.**
- The Proxmox hosts themselves lose the LAN tier: a host and its agent VMs share one address. What the hosts
  fetch through the edge is read before the rollout and each fetch is kept working or moved (the runbook). A
  dedicated SNAT address per host would undo this cost; it is open decision O19 of that plan.
- The three hosts skip Cloudflare's WAF and rate limits for agent traffic, as LAN and in-cluster callers already
  do. All three authenticate every request natively.
- The address names a host, never one agent. Nothing may ban, limit or authorize by it. Relay and the router still
  limit by it, so a host and its agents share one budget there. That is an open item for the first agent VM (the
  runbook, "Open for the first agent VM").
- A direct-mode host serves every source, the agent tier included; that is what direct means.

## Amendment 2026-12-26: a policy on every answer of an App host

**Why.** Workbricks rule 12, as ruled on 2026-12-26: every answer served on an App host carries a policy under which
`worker-src` resolves to `'none'`. That holds for any status, any content type and any component. A same-origin
document without a policy lets App script register a root-scoped service worker through a sibling frame. The edge's
own answers on `*.c1.sandbox.chifor.me` had no policy: the admin-tier 403, the empty 502/503/504 that reverse_proxy
fails with, the 404 fallbacks, and the redirect listener's 403 and 308.

**What.**
- **Two policy fields.** An App host is any name at or under `sandbox.chifor.me` (`render.app_host`). Its route
  starts with two deferred ops. The first adds `worker-src 'none'` as a field of its own to every answer
  (`header +Content-Security-Policy`). The second sets `default-src 'none'` on an answer without a policy
  (`header ?Content-Security-Policy`). Both cover the 403 too. The router's own policy passes unchanged, with
  `worker-src 'none'` beside it. A browser enforces every policy field, so the second field holds `worker-src` at
  `'none'` under any policy the router sends, `script-src 'self'` for one, and never loosens one. The add comes first
  in the route because the last deferred op runs first: the `?` must see the answer before the add gives it a field.
- **The error route.** A failed request skips the route's header ops. So a site of App hosts has an error route for
  every status. It logs the failure as the other error routes do, drops `Server`, sets both fields, and answers
  with the error's status, which is also the body.
- **The fallback.** Every `:8443` site's fallback 404 carries both fields. The catch-all's fallback also answers the
  Apps' names until their pair is active, and every other name under `sandbox.chifor.me`.
- **The redirect listener** sets both fields on its 404, 403 and 308 for every name at or under `sandbox.chifor.me`,
  its base and any depth (`@app_hosts`, a regexp built from the apps domain).
- **The registry** keeps every App host in a zone at or under the apps domain, so its site holds App hosts only. It
  also refuses an `unavailable_page` on one. The renderer refuses a site that mixes App hosts with others.

**Unchanged.** No host, listener, port, Service, DNS record or tunnel route changes, and neither does who reaches
what.

**Open exception: Go's own 431.** Go answers a request head over a listener's `max_header_size` (plus its 4 KiB of
slack) with its own 431, text/plain, written before any handler runs. So on an App host that 431 has no policy, at
any limit, and no limit removes it: a limit only moves the bar. The limit counts the request line, so one navigation
to a long URL reaches it (about 64 KB on `:8443`), as a Path-scoped cookie flood does. It is an OPEN exception to rule
12 until the edge's over-limit answer carries the policy or makes no document. Workbricks decision 0012 also wants
the listener in front of the Apps to read 1 MiB. The cap is a server option, read before the Host, so every `:8443`
site shares it. Authelia's buffers are sized to it, so that Authelia never refuses a head the edge passed
(`scripts/tests/test_authelia_server_buffers.py`). The next amendment gives the App hosts, which never call
Authelia, a listener of their own at 1 MiB. That raises the bar from 64 KB to 1 MiB and leaves the exception open.
Go's 400 for a malformed request has no policy either. `OPTIONS *` gets Go's own answer too: 200, empty, no policy;
a browser cannot send it. The tunnel listener's 404 for an App's name has none either. Only cloudflared reaches that
listener, and it has no route for an unpublished name.

## Amendment 2026-12-26: the Apps VIP, and a listener of their own at 1 MiB

**Why.** Workbricks decision 0012 wants the listener in front of the Apps to read request heads up to 1 MiB, so that
one App's ~700 KiB of domain cookies cannot make another fail with 431. It also raises the bar for Go's policy-less
431 (the open exception above) from 64 KB to 1 MiB on the App hosts. It does not close that exception. The direct
listener's cap is a server option shared by every `:8443` site, and Authelia's buffers are sized to it. The App hosts
never call Authelia (`auth: native`, the router decides), so they move to a listener of their own and `:8443` stays
as it is.

**Address, not port.** An App's origin is `https://<label>.c1.sandbox.chifor.me`, port 443, and another port would
change every App's origin. So the Apps get a second VIP on 443: **192.168.2.53**, the registry's `apps_vip`, on Infra
beside the VIP (the amendment of 2026-12-30). It is an Infra static: Infra serves no DHCP, and `.53` is outside the
range its network stores (`.101`–`.254`), where no static goes. `.53` is reserved on Home and Lab, the same host
number (`docs/network-plan.md`). It was first planned as 192.168.0.53 on Home; the owner chose the Infra address on
2027-01-01, because no node announces a Home address once the control planes are on Infra.

**What.**
- **Cluster.** MetalLB's pool `edge-infra` gains `192.168.2.53/32` (`autoAssign` stays off, the same L2Advertisement). A
  Service `edge-proxy-apps` (LoadBalancer, `externalTrafficPolicy: Local`) maps 443 to container port 8444 `apps`
  and 80 to the redirect listener. The NetworkPolicy admits 8444 from the LAN tier's ipBlocks only: the registry's
  `trusted_sources`, each `allow` range without the excluded sources inside it. No pod CIDR; the cert-probe reaches
  8444 over the pod's loopback.
- **Caddy.** `servers :8444 { name apps; protocols h1 h2; read_header 10s; idle 5m; max_header_size 1MiB }`. Every
  App zone's site is on `:8444`, and no other site; the renderer refuses an App host on `:8443` and any other host on
  `:8444`. A catch-all `https://:8444`, on the base pair, answers every other name, and the Apps' own until their pair
  is active, with a 404 and both policy fields, so the listener exists whatever is staged. The same source tiers: the
  App hosts stay `respond @not_admin 403`.
- **LAN DNS.** The gateway's records for an App host are CNAMEs to `edge-apps-vip.lan` (A `192.168.2.53`) instead of
  `edge-vip.lan`. There is none yet: the UniFi controller refuses a wildcard static-DNS CNAME (2026-12-30), so the
  App host keeps `lan_dns: false` until the form it accepts is known. No public record, as before; `lan-hosts.json`
  never lists an App host. `smoke.py` sends App hosts to the Apps VIP from the LAN tier, and the cert-probe probes
  `edge-smoke.c1.sandbox.chifor.me` on 8444.
- **Never from the WAN.** The gateway forwards WAN 443 to the VIP only (9443 and 80 go to Nextcloud). Nothing here
  adds a forward. `gateway.py` stops every plan while any forward on the controller targets the Apps VIP, ours or
  not, enabled or not, and a unit test fails if the forward's desired state or its state file names it. MetalLB
  answers ARP on the Infra segment only, and the NetworkPolicy refuses every source outside the LAN tier.

**Unchanged on the VIP.** `:8443` keeps `max_header_size 64KB` and every host but the Apps. The Authelia invariant
holds: `test_authelia_server_buffers.py` now bounds the buffers by the listeners whose sites ask Authelia or proxy to
it, and asserts that `:8444` has none. An App name sent to the VIP gets the catch-all's 404 with the policy, and a
~700 KB head there still gets Go's 431.

**Still open: Go's own 431.** It carries no policy at any limit, and no limit removes it. On `:8444` a head past 1 MiB
plus Go's 4 KiB of slack still gets it, text/plain, with no policy. The limit counts the request line, so a URL that
long reaches it as well as a Path-scoped cookie flood (runtime cases `apps-head-bound` and `apps-long-url`). It
stays an OPEN exception to rule 12 until the edge's over-limit answer carries the policy or makes no document. Go's
400 for a malformed request, and its 200 to `OPTIONS *` (`apps-options-star`), have no policy either. The tunnel
listener's 404 for an App's name has none (only cloudflared reaches it, with no route for an unpublished name).

## Amendment 2026-12-30: the VIP on the Infra VLAN

The VIP is `192.168.2.51`, no longer `192.168.0.51`: MetalLB announces it only from a node on its own network, and the
control planes move to Infra (`docs/runbooks/infra-zone-move.md`; `docs/runbooks/edge-ingress.md`, "Where things are").
