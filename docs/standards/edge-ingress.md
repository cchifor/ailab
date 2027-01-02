# Standard: edge ingress (`*.chifor.me`, `specpulse.ai`)

**Status:** adopted 2026-10-27 (ADR 0040; amendments 2026-12-08, 2026-12-14, 2026-12-25, 2026-12-26 and 2026-12-30). Plan and review trail:
`plans/2026-10-27-edge-ingress-plan.md`. Operations: `docs/runbooks/edge-ingress.md`.

This standard defines how the estate's web hostnames reach their backends, from the internet and
from the LAN. It is written so the edge can be rebuilt on new hardware from this repository alone.
Statements with **MUST** are requirements the tooling enforces or the verification proves; a change
that breaks one is a change to this standard and needs an ADR.

## 1. Scope

In scope: every hostname listed in `kubernetes/edge/hostnames.yaml` (the **registry**), in the zones it lists
(`chifor.me`, the default, `specpulse.ai`, and `sandbox.chifor.me`, nested in `chifor.me`: the Workbricks cell c1's
Apps, LAN only).

Out of scope, and unchanged by this standard:
- `registry.chifor.me`: a DNS-only A record to the zot LXC.
- The `*-lan` NodePorts (`openbao-lan`, `litellm-lan`, `prometheus-lan`, `loki-lan`).
- `trueswarm-admin.chifor.me`: its own tunnel and Access app.
- `strive.place`: its own Cloudflare account and connector.

## 2. Terms

- **Exposure**: `public` (meant to be reachable from the internet) or `private` (LAN and VPN only).
- **Edge mode** (public hosts only):
  - `direct`: the home gateway forwards TCP 443 to the edge proxy, with no third party in the path;
  - `tunnel`: Cloudflare's edge and the `cloudflared` connector carry the traffic to the same proxy.

  A host's **effective mode** is its own `edge` pin, else the registry's `edge_default`; the global
  `force_tunnel` overrides both.
- **Edge proxy**: the Caddy DaemonSet `edge/edge-proxy`, the single front door for both modes.
- **VIP**: the proxy's LAN address, **192.168.2.51** on the Infra VLAN, announced by MetalLB.
- **Trusted sources**: the LAN and VPN ranges allowed to reach private hosts (§5.3).

## 3. The registry

`kubernetes/edge/hostnames.yaml` is the single source of truth. `scripts/edge/render.py` validates
it and fails CI on any violation. Hosts are keyed by a stable id, which is also the Caddy matcher name, the
`dns-records.json` key and the OpenTofu address. `zones` lists every zone with the certificate the direct listener
serves for it; a zone may nest in another, and every name belongs to its most specific zone. `direct_target` is the
CNAME target of direct hosts in every zone. Every entry MUST declare:

| Field | Values | Meaning |
|---|---|---|
| `exposure` | `public`, `private` | who may reach it |
| `edge` | `default`, `direct`, `tunnel` | public only |
| `auth` | `native`, `authelia`, `none` | who authenticates people; `none` only for public content or a fixed `respond` backend |
| `access_gated` | bool | relies on Cloudflare Access while in tunnel mode |
| `zone`, `name` | optional | the host's zone (default `zone`, `chifor.me`) and its record name (default: the id; `@` is the apex; a leftmost `*` label is a wildcard, matching one label) |
| `publish` | bool, optional (default true) | false: no Cloudflare record and no tunnel route; a staging state on a public host, lasting on a private one (§4) |
| `backend` | URL (+ TLS and Host options) or a fixed response | where requests go; `strip_cookies` drops `Cookie` upstream and `Set-Cookie` and `Clear-Site-Data` downstream; `no_store` replaces every answer's `Cache-Control` with `no-store`, and `keep_no_transform` beside it makes that `no-store, no-transform` where the upstream's own value holds `no-transform` |
| `routes` | ordered path rules | exceptions: path guards, splits, restricted paths |
| `lan_dns` | bool | the gateway serves a local record for it |
| `cluster_access` | bool, optional (default false) | admits the cluster tier (pods) besides the LAN on the direct listener (§5.3); `auth: native`, not `access_gated`, not admin-tier; listed in `lan-hosts.json` `cluster_access_hosts` |
| `cluster_dns` | bool, optional (default false) | pins the name to the VIP for every pod: listed in `lan-hosts.json` `cluster_hosts`, which the Talos node host entries read; needs `cluster_access` |
| `smoke` | expected anonymous outcome | what the smoke test asserts |

Validation MUST reject:
- unknown keys and duplicate names, a zone not in `zones`, and two hosts that resolve to the same name;
- a host at `direct_target`, a `direct_target` outside `zones`, and two zones that share a certificate or a
  `cert_dir`;
- `publish: false` on a public host that is not pinned `edge: tunnel`. With `edge: direct` it serves any WAN source,
  and with `edge: default` it would after a later `edge_default: direct`;
- any edge but `tunnel` on `specpulse.ai` and `auth.specpulse.ai`, while their only rate limit is Cloudflare's;
- `cluster_dns: true` without `cluster_access: true`;
- a missing security field (`exposure`, `auth`);
- a private host in tunnel mode;
- an `access_gated` host whose effective mode is `direct`, unless it is `auth: authelia` or private;
- an `access_gated` host with `auth: none`. In tunnel mode such a host is served to every trusted
  source on the direct listener with no Access in front, so it needs `authelia` or `native` auth
  whatever its mode;
- `cluster_access: true` on an `access_gated` host, a private host, a host with `restricted_paths`
  or a host that is not `auth: native`, and `cluster_sources` that are not CIDRs or that overlap the
  LAN tier;
- `auth: none` on a private host, unless its backend is a fixed `respond` (no upstream: the canary,
  which must be able to rehearse every mode);
- a wildcard name on a host that is not private and `publish: false`, or in the default zone, and a wildcard that
  covers another host's name (refused, never ordered);
- a host whose name lies inside a more specific registry zone than its own;
- a host at or under `sandbox.chifor.me`, whatever its zone, without `strip_cookies: true` (no cookie reaches a server
  on the Workbricks apps domain, Workbricks decision 0012), or that is not private with `publish: false` (§10), or
  whose zone is not at or under `sandbox.chifor.me` too, or with an `unavailable_page` (§5.2: its site's error route
  is the Apps').

A parity test MUST hold every backend equal to the routing it replaced (the frozen 2026-10-27
cloudflared ingress), except for differences listed in the test with a reason.

### 3.1 SpecPulse availability

`unavailable_page: specpulse` opts a native, ungated URL backend without restricted paths into a
host-scoped fallback. It covers both hosted names and the private standalone. Refusals, health
filters and the identity allowlist run first. A Caddy 502, 503 or 504 before upstream headers
becomes a non-cacheable 503 with a 60-second retry hint. An upstream response keeps its original
status and body. A stalled or interrupted response and failure of Caddy, the tunnel or Cloudflare
are outside this guarantee.

Document requests accepting HTML receive a self-contained page, including form submissions.
Only GET and HEAD documents on the app outside `/auth/*` refresh automatically. Other requests,
including API calls, static files, live run streams, in-app navigation and identity machine
endpoints, get JSON. Caddy 2.11.9 records a refused upstream as 502 in the duration histogram
even when the access log and visitor see 503. Maintenance and app 503s count as 503. Both count
toward EdgeUpstreamErrors. The public login probe covers a quiet host.

With error routes configured, Caddy moves its standard HTTP error entries to debug even on
fall-through. For both listeners use the filtered access log. The numeric `upstream_error` field
records the original 502, 503 or 504 alongside the final `status`, including unrelated proxies and
forward-auth failures. `upstream_target` names the selected host and port when available.
`upstream_cause` classifies DNS, refusal, timeout, disconnection, TLS and no-upstream failures.
Unrecognized errors appear as `other`. Raw error text is deliberately omitted because it can
contain sign-in URLs. A scheduled response or an app's own 503 has no upstream error fields.

The Caddyfile embeds the pages and their CSP hashes. To update them, run the SpecPulse package,
error-page and browser tests on the source commit. For each file in `kubernetes/apps/apps/edge/proxy/pages/SOURCES`,
copy `git show <commit>:src/specpulse/web/error_pages/<file>` byte for byte, verify SHA-256 against
that blob and update the pin and hashes together. Run `python3 scripts/edge/render.py`, its
`--check`, the edge renderer tests and `python3 scripts/tests/edge_runtime.py`. A page change rolls
the shared proxy. Notify all four dev workers at least ten minutes before merging, outside Relay
windows. Verify the DaemonSet, staged sites and certificates on every pod and run the complete
LAN smoke.

The optional `edge-maintenance` ConfigMap is mounted whole and outside the pod template hash.
Only opted-in public host IDs are valid keys. A marker edit updates running proxies in place.
Follow [the hosted window procedure](../runbooks/specpulse-hosted.md#maintenance-scale-down-how-flux-is-kept-from-undoing-it)
for convergence and recovery. Remove active keys and verify recovery before reverting the feature
PR. A feature rollback costs another shared proxy roll.

## 4. What each mode means

| | DNS (Cloudflare) | Direct listener (:443) | Tunnel listener |
|---|---|---|---|
| public, `direct` | CNAME -> apex, DNS-only | any source | served |
| public, `tunnel` | CNAME -> tunnel, proxied | LAN tier (admin tier if `access_gated`; + cluster tier with `cluster_access`; + agent tier with `agent_access`) | served |
| public, `tunnel`, `publish: false` | none | LAN tier (+ cluster tier with `cluster_access`) | 404 |
| private | A -> VIP, DNS-only | admin tier only | 404 |
| private, `publish: false` | none | admin tier only | 404 |
| unknown host | none | 404 | 404 |

The apex `chifor.me` A record (`direct_target`) follows the WAN address through the gateway's DDNS; direct hosts
in every zone are CNAMEs to it, so one record moves them all. Direct hosts MUST NOT acquire an AAAA record unless an
IPv6 ingress is designed and tested.

Hosts with `lan_dns: true` also get a local record on the gateway resolver, so clients that use it
reach the proxy directly in every mode: a CNAME to one local name for the VIP (`edge-vip.lan`, whose
only record is an A to the VIP). A local A record per host is not enough: the resolver still forwards
AAAA queries for the name, and a dual-stack client then takes Cloudflare's IPv6. A CNAME to an A-only
name in the resolver's own local domain answers AAAA with no data. That is intended: the VIP is IPv4 only, so
on the gateway resolver a `lan_dns` host has no AAAA at all. Dual-stack clients use the A record; an
IPv6-only LAN client would need an IPv6 VIP, which is not designed (the LAN has none today). A wildcard host
keeps `lan_dns: false` until a form of its local record is known that the gateway's controller accepts: it refuses a
wildcard CNAME (HTTP 400, 2026-12-30; `docs/runbooks/edge-ingress.md`, "A wildcard"). `lan-hosts.json` leaves
wildcards out (it feeds `/etc/hosts`).

## 5. Trust model

### 5.1 Client address

The proxy is the only component that decides a request's client address. It MUST:
- **Direct listener**: take the TCP peer. The Service uses `externalTrafficPolicy: Local`, so the
  peer is the real client.
- **Tunnel listener**: take `CF-Connecting-IP`. That listener is reachable only from the `cloudflared`
  pods (NetworkPolicy on namespace **and** pod label), and Cloudflare overwrites the header. The
  request is refused (400) if the header is missing or is not exactly one IP, or if `Cf-Visitor` is
  missing.
- **Toward every backend and forward-auth**: overwrite `CF-Connecting-IP`, `X-Real-IP` and
  `X-Forwarded-For` with that address, and set `X-Forwarded-Proto https` and `X-Forwarded-Host`.

Backends that trust `CF-Connecting-IP` (llm-router, Relay, Vaultwarden) MUST admit only the proxy
and `cloudflared` in their NetworkPolicy.

### 5.2 Header hygiene

- **Before routing, on both listeners**, remove `Forwarded`, `X-Forwarded-*`, `X-Real-IP`,
  `True-Client-IP`, `Cdn-Loop` and `Remote-*`.
- **On the direct listener**, also remove every `Cf-*` header. The Access JWT therefore exists only on
  the tunnel path.
- **On the tunnel listener**, redirect a request whose `Cf-Visitor` scheme is `http` to https before
  authentication or proxying.
- **On an App host** (at or under `sandbox.chifor.me`), every answer carries a `Content-Security-Policy` under which
  `worker-src` resolves to `'none'` (Workbricks rule 12). Every answer gets `worker-src 'none'` as a second policy
  field; a browser enforces every field, so it tightens any policy and never loosens one. An upstream's own policy
  passes unchanged. An answer without one gets `default-src 'none'` as well, and so does every answer the edge writes
  itself: the 403, a reverse_proxy error (the site's error route, for every status), and the redirect listener's 404,
  403 and 308 for every name at or under `sandbox.chifor.me`. Every fallback 404 carries both too.
  **One exception**: the edge's 403 to the agent tier (5.3) carries no header of the host, so no policy either. No
  App page is ever served to that tier (and the NetworkPolicy admits it to no App listener), so no App script runs
  there that could make use of it.
- **Open exception to rule 12: Go's own 431.** Go answers a head over a listener's cap (plus 4 KiB) with its own 431,
  text/plain, before any handler runs, so it carries no policy, and no limit removes it. The limit counts the request
  line, so a long URL reaches it as well as a Path-scoped cookie flood. The apps listener only raises the bar from
  64 KB to 1 MiB. The exception stays open until the edge's over-limit answer carries the policy or makes no document
  (ADR 0040, amendment 2026-12-26). Go's 400 for a malformed request and its 200 to `OPTIONS *` have no policy either.
- **App hosts listen on the Apps VIP only** (the registry's `apps_vip`, 192.168.2.53; ADR 0040, amendment 2026-12-26):
  every App zone's site is on the apps listener `:8444`, which reads request heads up to 1 MiB (Workbricks decision
  0012), and no other site is. The direct listener `:8443` keeps 64 KB and serves no App (its catch-all's 404). The
  Apps VIP MUST stay LAN only: no gateway forward targets it (`gateway.py` stops every plan while one does), and the
  NetworkPolicy admits `8444` from the LAN tier's ipBlocks alone. No site on `:8444` asks Authelia or proxies to it,
  so Authelia's buffers stay sized to the listeners that do (`scripts/tests/test_authelia_server_buffers.py`).
- **In access logs**, redact credentials (`Authorization`, `Cookie`, `Cf-Access-Jwt-Assertion`,
  `Cf-Access-Client-*`, `Cf-Access-Authenticated-User-Email`) and replace query strings. Also drop `Referer`,
  `Location`, `Cookie` and `Set-Cookie` from access and error logs: OAuth `state`, `code` and `iss` travel in the
  first two. The share path segment is not logged either: a path with a `share` segment and a link-length run after
  it (the nibe host's `/share/<link>`) is written `/share/REDACTED` from the segment on, with the rest of the URI, and
  a path that holds an encoded percent sign (`%25`) and a link-length run is written `/REDACTED` (`render.py`
  `LOG_URI_REWRITES`). The rules read the field, not the host, so they hold on every host: on the others, such a path
  (a long file name under a `/share/` folder) loses its tail in the log.

### 5.3 Private access

Source trust is decided by the **TCP peer only**, never by a header. There are four tiers.

- **LAN**: 192.168.0.0/23, 192.168.50.0/24 (Trusted VLAN), 192.168.99.0/24 (Mgmt VLAN), 192.168.3.0/24
  (Lab VLAN 3, the untrusted guests, since C1 on 2026-12-29) and the VPN
  range, **minus** the gateway 192.168.0.1 (the NAT-loopback source), the Talos node addresses and the
  Proxmox host addresses (the agent tier below), each by name in `trusted_sources.exclude`.
  A tunnel-mode host that is not `access_gated` is served to the LAN on the direct listener; so is
  the HTTP redirect.
- **Admin**: the LAN **minus the lab statics block** 192.168.0.0–.56 **and the whole Lab VLAN**
  192.168.3.0/24, plus named exceptions (the owner's Windows VM .38). Those are infrastructure and
  automation: the dev-workers, CI runners, reviewers and cloudlab runners run agent- and PR-written code,
  and must not reach admin surfaces even with the right Host. People's devices take DHCP addresses (.57
  and up) or sit on the Trusted and Mgmt VLANs. **Private hosts, `access_gated` hosts in tunnel mode and
  restricted paths** are served only to this tier.
  The networks where people's devices sit are listed in `admin_sources.networks`. Every other
  `trusted_sources.allow` entry MUST be wholly out of the admin tier (in `admin_sources.exclude`, but for an
  address named in `admin_sources.include`); the renderer refuses a registry where one is not. Adding a
  guest network to the LAN tier and excluding it from the admin tier are one change.
  The Lab VLAN 192.168.3.0/24 is never admin, with no exception: the renderer (`NEVER_ADMIN` in
  `scripts/edge/render.py`) refuses an `admin_sources.include` or `admin_sources.networks` entry that
  overlaps it, and any rendered admin tier that reaches it. A named exception for a machine on Lab is
  therefore not possible; such a machine belongs on another network.
- **Cluster**: the pod CIDR (`cluster_sources`, 10.244.0.0/16). Pods reach the VIP with their own pod
  IP (no SNAT; measured 2026-12-08), so they are not in the LAN. A host with `cluster_access: true`
  admits LAN **or** cluster sources on the **direct listener only** (`@not_lan_or_cluster`); every
  other host refuses them. It exists so in-cluster callers of `router` and `relay` skip Cloudflare,
  whose ~125 s origin timeout cuts long non-streaming calls (ADR 0040, amendment 2026-12-08), and so the hosted
  SpecPulse pods reach their own unpublished authority (amendment 2026-12-14). The tier
  is disjoint from the LAN, never reaches the admin tier, and the tunnel listener and the HTTP redirect
  never see it. `cluster_access` is allowed only on `auth: native`, non-`access_gated`, non-admin
  hosts (not private, no `restricted_paths`): the host must authenticate every request itself.
  **Admission is not resolution.** Hosts with `cluster_dns: true` (`router`, `relay`) are listed as
  `cluster_hosts` in `kubernetes/edge/lan-hosts.json`, which the Talos node host entries read, so every pod
  resolves them to the VIP. A `cluster_access` host without `cluster_dns` resolves to the VIP only in pods whose
  `hostAliases` map it there. That is how its callers resolve it, and it is not an access boundary. Admission is
  by the pod CIDR, so any pod that may send to edge-proxy and sends the name (SNI and Host) is admitted; the host's
  own authentication is the boundary. Each caller in a namespace that restricts egress needs a grant to edge-proxy
  TCP 8443. `just edge-callers-audit` checks every name in `cluster_access_hosts`.

- **Agent**: the addresses Relay agent VMs arrive from (`agent_sources`: 192.168.2.2, .3 and .4, the
  Proxmox hosts, which SNAT their agent VNets; ADR 0040, amendment 2026-12-25). A host with
  `agent_access: true` admits LAN **or** agent sources on the **direct listener only**
  (`@not_lan_or_agent`; with `cluster_access` as well, `@not_lan_or_cluster_or_agent`); every other
  tunnel-mode host, every private or Access-gated host, every restricted path and the HTTP redirect
  refuse them with 403. The flag is on `relay`, `git` and `router` and no other host. `test_edge_render`
  (`AgentTier`) holds that set; once the estate pin table
  (`kubernetes/infra/relay-agent-identity/agent-pins.yaml`) is on `main`, `test_agent_pins` holds that the
  two agree. Rules:
  - An agent source MUST be a single IPv4 address, MUST also be in `trusted_sources.exclude`, and MUST
    NOT overlap the cluster tier. The renderer refuses a registry where one is still inside the LAN
    tier: the exclusion and the tier are one change.
  - `agent_access` is allowed only on `auth: native`, non-`access_gated`, non-admin (not private, no
    `restricted_paths`), published hosts with `lan_dns: true`: the host must authenticate every
    request itself, because the caller is a guest that runs arbitrary code as root.
  - On the direct listener its refusal is the same on every host: a 403 with an empty body and no header of the
    host. Where a host sets headers before it refuses, the renderer writes `respond @agent 403` ahead of them.
  - The tier is never a maintenance-window bypass, and never reaches the admin tier.
  - **The address is a host, not an agent.** Every agent VM of a Proxmox host, and the host itself,
    share it. Nothing MAY ban, rate-limit or authorize by it; a backend that receives it in
    `CF-Connecting-IP` learns the node and no more. **Relay and the router do not meet this yet**: both
    limit by the client address, so a host and all its agents share one budget, and one guest that uses
    it up makes the others wait. That is an open item for the first agent VM
    (`docs/runbooks/relay-agent-vm-edge-tier.md`, "Open for the first agent VM").
  - The tier is **whole** or **closed** (no flag, no agent source, the exclusions kept); the tests refuse
    a registry between the two. Closing it is the way to take it away once an agent VM exists.
  - A direct-mode host serves every source, agents included.

The registry (`trusted_sources`, `admin_sources`, `cluster_sources`, `agent_sources`) holds the lists, and the renderer turns each tier
into explicit CIDRs. Every new path into the LAN (a VLAN, a VPN, a loopback) MUST be measured before it
is trusted, and a new lab static MUST land inside `.2`–`.51` (docs/network-plan.md) or on the Lab VLAN
192.168.3.0/24, which keeps it out of the admin tier by construction.

### 5.4 Authentication

Authentication never depends on the edge mode.

- **`authelia` hosts**: run forward-auth (`/api/authz/forward-auth`) before proxying, and fail closed
  (502) if Authelia is down. Each such domain has an `admins` allow rule followed by a deny rule.
- **`native` hosts**: rely on the application's own login.
- **Recovery surfaces**: Proxmox, QNAP and the dev-worker terminals MUST stay reachable on their LAN
  addresses without the proxy.

## 6. Components

| Component | Contract |
|---|---|
| Edge proxy | Caddy (pinned digest), DaemonSet on the control-plane nodes. Listeners: 8443 TLS (the VIP), 8444 TLS (the Apps VIP; App zones only, 1 MiB heads, the LAN tier only), 8081 redirect, 8080 tunnel (ClusterIP only), 8082 health (503 while `/config/drain` exists), 9180 metrics. No HTTP/3, no proxy response timeouts, `stream_close_delay 5m`, `grace_period 90s` |
| Address | MetalLB L2, `loadBalancerClass: metallb.io/metallb`, pool `edge-infra` = the VIP and the Apps VIP only (`autoAssign: false`), advertised only from control-plane nodes on the VIPs' own VLAN (node label `ailab.io/net-zone: infra`). `externalTrafficPolicy: Local`, because MetalLB elects the announcing node among nodes with a ready endpoint. Each Service (`edge-proxy-infra`, `edge-proxy-apps`) names the pool and its IP explicitly |
| Certificate | One cert-manager Certificate per registry zone (DNS-01, `letsencrypt-cloudflare`). The base pair is the wildcard `*.chifor.me` (`edge-wildcard`), the catch-all pair for no SNI or an unknown name; the Caddyfile reads it from its mount, which is required. Every other zone's pair (`specpulse-ai` for `specpulse.ai` and `auth.specpulse.ai`, `sandbox-c1` for `*.c1.sandbox.chifor.me`) issues in the Flux layer `edge-certificates`, which nothing depends on. Its mount is optional and only the reloader reads it. Its site is a separate file that Caddy loads only after the reloader has validated that pair alone (it loads, pairs, and covers every name of the site) and staged a copy. No other zone's pair, missing, stuck or broken, can stop the base pair from loading or renewing. A new base pair is loaded only if it also covers every default-zone host (the Caddyfile's generated `# base-names:` line); a valid pair for another domain keeps the working one served. Caddy picks the pair by SNI. The reloader judges each pair alone and reloads only with validated pairs. A probe checks the served certificate for each name. Both alert per certificate or SNI on failure or near expiry |
| Gateway reconciler | `scripts/edge/gateway.py`. Owns only the objects recorded in `kubernetes/edge/gateway-state.yaml`. Plan/apply bound by hash; aborts on partial reads, collisions and drift |
| Cloudflare | DNS records from the registry's published hosts (`kubernetes/infra/cloudflare`), one zone id per registry zone that holds one. Access stays only where `access_gated` hosts remain in tunnel mode |
| cloudflared | One catch-all route to the proxy's tunnel listener |

## 7. Gateway contract

Any gateway that fronts this estate MUST provide:

1. A **TCP 443 forward** from the WAN address to the VIP that **preserves the client's source
   address** (no SNAT on inbound WAN traffic). **No forward to the Apps VIP**, ever.
2. **NAT loopback** for LAN clients that resolve the public address.
3. A **local DNS** resolver able to serve per-host CNAMEs to a local A-only name, answering AAAA for
   them with no data (no upstream IPv6 for a name served locally).
4. **DDNS** that keeps the apex A record on the WAN address.
5. A **DHCP pool that excludes the VIP and the Apps VIP**.
6. Later (P7): a **WireGuard server** whose clients keep their own source range, so they can be
   trusted.

The UniFi implementation, with its fixed IDs and owned objects, is `kubernetes/edge/gateway.yaml`.
Another vendor needs another reconciler with the same plan/apply guarantees.

## 8. Installing on new infrastructure

Order matters. Each step is idempotent:

1. **Gateway DHCP**: `just edge-gateway-plan --only dhcp`, then `just edge-gateway-apply --only dhcp
   --plan-hash <hash>`. Then confirm the VIP and the Apps VIP have no lease and answer no ARP.
2. **Flux**: four standalone Kustomizations (`flux get ks` lists each). `metallb` (after
   `infrastructure`) installs MetalLB, and `metallb-config` (after `metallb`) creates the pool and
   advertisement. `edge-certificates` (after `apps` and `cert-manager-config`, `wait: true`) issues the
   certificates of the zones other than the default one. Nothing depends on it: the proxy starts without those
   Secrets and serves a zone once its pair is staged, so a stuck issuance never holds back the proxy. Do not add it
   to `edge-proxy`'s `dependsOn`. `edge-proxy` deploys the proxy after `apps`. The dependency on `apps` carries the Authelia
   guarantee because of two preconditions, both of which must hold: `apps` has `wait: true`, so it
   is Ready only once its Deployments have rolled out; and Authelia's configuration is a hash-named
   generated ConfigMap that Authelia reads only at startup, so a rule change renames it and rolls
   every replica. Together they put the admins-only rules on every replica before the proxy can
   forward to those hosts. `edge-proxy` deliberately does not depend on `metallb-config`: a
   Service created before the pool exists stays pending until MetalLB assigns the VIP, and the
   proxy's updates (from P5, the tunnel path's) do not wait on MetalLB's health. Assert the
   Service's assigned address equals the VIP.
3. **Smoke**: `just edge-smoke` passes on the LAN through the VIP.
4. **Gateway, the rest**: local DNS records (hosts with `lan_dns`), then the 443 forward:
   `just edge-gateway-plan`, then `just edge-gateway-apply --plan-hash <hash>`.
5. **Cloudflare DNS**: `tofu apply` in `kubernetes/infra/cloudflare`.
6. **cloudflared**: catch-all to the tunnel listener.

## 9. Verification required before a host goes direct

A host goes direct only when:

- the runtime fixture and unit tests pass for its rules;
- the smoke test passes on the LAN with its registry `smoke` outcome;
- the canary has proven from outside that WAN sources are preserved;
- for `authelia` hosts, an admin is let in and a non-admin is refused.

The runbook records each run.

## 10. Accepted risks

- **WAN exposure**: WAN traffic reaches the control-plane nodes with no upstream volumetric
  protection. The bounds are per-pod limits and header timeouts and sizes; the remedy is tunnel
  mode.
- **Interrupted connections**: a change of announcing node, a pod rollout, or a certificate reload
  more than 5 minutes old ends open connections, and clients reconnect.
- **Unverified LAN origins**: the Proxmox, QNAP and dev-worker origins are not verified by
  certificate (ADR 0007's open item).
- **Offline guarantee**: it covers only LAN clients on the gateway resolver using bearer-token APIs.
- **Concurrent edits**: UniFi has no conditional update, so a concurrent controller edit between
  read and write can be lost. Network-config changes run in a declared window.
- **Workbricks Apps under `chifor.me`** (interim; the owner's decision of 2026-12-25, "sandbox.chifor.me, private only",
  recorded as Workbricks decision 0073, https://git.chifor.me/cchifor/workbricks/pulls/723): App pages at `*.c1.sandbox.chifor.me` are same-site
  with `sso`, `id`, `relay`, the router and every other App. Their script can read non-HttpOnly `chifor.me` cookies
  and set `Domain=chifor.me` ones; stripping cookies protects only the Workbricks servers. The owner accepts this for
  first-party App code only (the runtime's cookie APIs off) on the LAN only. The route MUST never be published: the
  registry refuses any name at or under `sandbox.chifor.me` that is not private with `publish: false`. The exception
  ends before any WAN exposure, which needs the owner's yes and a dedicated registrable domain with its public-suffix
  entry shipped (0073 supersedes, in part and until then, 0012's "registrable domain used for nothing else").
