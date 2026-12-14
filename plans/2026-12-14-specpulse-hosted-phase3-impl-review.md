# Implementation review — specpulse-hosted-phase3-edge — round 1

<!-- codex-impl-review-status: pending -->

## Findings

### First issuance can indefinitely block the shared edge
**Location:** kubernetes/apps/clusters/ai/edge-proxy.yaml:27, kubernetes/apps/clusters/ai/edge-certificates.yaml:19-30  
**Severity:** blocker  
<!-- codex: With wait: true and this dependsOn, a DNS-01 failure leaves every edge-proxy update waiting, including emergency routing and security fixes for chifor.me, and prevents a fresh installation from bringing up the shared proxy. Keep issuance in an independent Kustomization, remove this dependency, and land issuance separately before activating the new site after verifying the actual Secret and both SANs. -->
<!-- opus: ADDRESSED in 1da477e40: edge-proxy depends on apps only, and no Kustomization depends on edge-certificates (test_the_certificate_layer_is_independent asserts both). -->

### The shared DaemonSet cannot start without the new Secret
**Location:** kubernetes/apps/apps/edge/proxy/daemonset.yaml:173-176, scripts/edge/render.py:821-831  
**Severity:** blocker  
<!-- codex: Removing the Flux dependency alone still leaves a mandatory Secret volume and unconditional TLS file references, so a missing Secret blocks replacement pods and a cold rebuild. Make the secondary mount optional and generate a separate, conditionally imported site configuration only after validating its pair, with the base configuration serving chifor.me and refusing the new hosts until activation. -->
<!-- opus: ADDRESSED in 1da477e40: the specpulse-ai Secret is mounted optional; the Caddyfile references only the wildcard pair, and a zone's site is imported only through a pointer the reloader writes after that pair validated alone. The runtime fixture cold-starts a pod with the Secret missing: the wildcard is served, the zone's names get the catch-all, and the site activates once the Secret appears. -->

### A broken secondary pair prevents wildcard renewal
**Location:** kubernetes/apps/apps/edge/proxy/cert-reloader.sh:79-90, scripts/tests/edge_runtime.py:895-911  
**Severity:** blocker  
<!-- codex: The reloader validates all mounted pairs together, so a mismatched specpulse-ai pair prevents an otherwise valid edge-wildcard renewal from reaching Caddy, contrary to docs/runbooks/edge-ingress.md:287. Stage validated pairs independently in a protected shared volume, retain each last known good pair, and test a wildcard renewal while the secondary pair remains broken, checking the exact served fingerprints. -->
<!-- opus: ADDRESSED in 1da477e40: each pair is validated and staged alone and its last good copy kept; an absent optional Secret is not counted as invalid. Runtime cases with exact fingerprints: a wildcard renewal is served while the specpulse-ai pair is broken and while it is missing, across a Caddy restart, and the repaired pair is then served. Negative control: with the old coupling restored in the reloader those cases fail. The reverse coupling (a broken wildcard pair blocks every reload) is kept and documented: the wildcard is the base config. -->

### DNS publication checks bind the record key but not its hostname
**Location:** kubernetes/infra/cloudflare/dns.tf:99-103,146-155  
**Severity:** important  
<!-- codex: A self-consistent artifact can retain a published key while assigning it an unpublished FQDN and zone, satisfying the key-set, binding and zone-suffix checks even in a targeted plan. Derive each published key's expected zone and FQDN from the registry and enforce equality on the resource and artifact output, with a negative OpenTofu test for a substituted name and recomputed binding. -->
<!-- opus: ADDRESSED in 0eee48fc6: guard 6 derives each published host's zone and name from the registry in the module and holds every record to them, on the output and on each record. `just edge-dns-guards-test` runs `tofu test` with a mocked provider on copies of the module: the committed files plan clean; edge-canary renamed to specpulse.ai, and renamed inside chifor.me, with recomputed hashes, are refused by the full plan and by the record's own guard. Negative control: without guard 6 the forged files plan. -->

### Unpublishing does not check the actual connector routes
**Location:** scripts/edge/render.py:721-723, scripts/tests/test_edge_render.py:436-438  
**Severity:** important  
<!-- codex: The two new names are currently absent, but the general publish contract filters only Caddy's tunnel listener while cloudflared.yaml still routes existing names directly to backends, and the test checks only the literal specpulse.ai substring. Parse the active connector ingress configuration in CI and reject routes covering any unpublished registry FQDN, including a fixture that unpublishes a previously routed host. -->
<!-- opus: ADDRESSED in aed6257ab and 6f1de85a1: CI parses cloudflared.yaml's ingress and refuses any rule that covers an unpublished name (exact, `*.` wildcard, catch-all) unless it answers a fixed status or goes to the proxy's tunnel listener (exactly edge-proxy-tunnel:8080), which refuses the name (the runtime fixture's tunnel cases). A route to a backend, the direct listener, another port or a look-alike is refused; fixtures include an unpublished host that is routed today (router). The tunnel-listener exception is what lets phase 4 add its connector rules before the publish flip without any name skipping the proxy. -->

### The documented control-plane plan targets the wrong module
**Location:** docs/runbooks/specpulse-hosted.md:196-200, justfile:7,214-215  
**Severity:** important  
<!-- codex: The repository's just plan runs in tofu/, which manages Proxmox pool and storage resources, so a clean result cannot establish that the Talos control-plane configuration is unchanged. Add or document tofu -chdir=kubernetes/infra plan alongside just agent-nodes-plan and record both actual machine-config results and the Cloudflare resource plan from initialized operator checkouts. -->
<!-- opus: ADDRESSED in 14d9f20e9: step 1 now runs `tofu -chdir=kubernetes/infra plan` (control planes) and `just agent-nodes-plan` (workers) from the operator's initialized main checkout, says why `just plan` is not the check, and records both with the Cloudflare plan in the PR. -->

### Phase 3 still carries the bootstrap environment and verbose Keycloak logging
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:99-106, docs/runbooks/specpulse-hosted.md:196-201  
**Severity:** important  
<!-- codex: This reviewed revision still supplies KC_BOOTSTRAP_ADMIN_CLIENT_ID and its Secret and sets KC_LOG_LEVEL=info, although the plan limits that configuration to the traffic-free bootstrap period and Caddy's filters cannot sanitize Keycloak event logs. Require the separate retirement change and its post-restart checks before enabling ingress, and add a phase 3 assertion for error-level logging, disabled HTTP access logging and absent bootstrap variables. -->
<!-- opus: ADDRESSED by the rebase onto main and ede130c85: main's retirement is kept (no KC_BOOTSTRAP_ADMIN_*, KC_LOG_LEVEL=error, access log off), and test_keycloak_behind_the_edge_runs_retired_and_quiet asserts it with four mutations. -->

### The cache test rejects protective cache directives
**Location:** scripts/tests/edge_runtime.py:346-365, scripts/tests/edge_runtime/servers.py:26-29  
**Severity:** important  
<!-- codex: The fixture treats any Cache-Control header as a failure, including no-store, while accepting an authentication response with no storage restriction at all. Exercise upstream no-store responses and verify that the proxy preserves them, establish an explicit no-store policy for sensitive responses where the upstream lacks one, and test that distinct callback requests always reach the backend. -->
<!-- opus: ADDRESSED in 208091d3f: backend `no_store` (both new hosts) renders `header ?Cache-Control "no-store"` first in the host's route, so the edge's own 403/404 carry it and an upstream's own Cache-Control is kept. Runtime cases: no-store where the upstream sent none, an upstream no-store and a static asset's max-age unchanged, nothing added on other hosts, and three identical callbacks, token requests and GETs each reach the backend (a per-request counter). Negative control: without the header the default cases fail. -->

### Owner-only enrollment is not enforced by the proposed procedure
**Location:** docs/runbooks/specpulse-hosted.md:284-315  
**Severity:** important  
<!-- codex: Opening personal_limit to one admits whichever eligible identity arrives first from the LAN or cluster, and counting realms or workspace directories cannot establish ownership, while closing the limit preserves an unintended enrollment. Preserve the documented owner exception for pre-drill test data only with a temporary owner-specific enrollment restriction or an explicitly accepted shared-source test window, verify the actual identity-to-realm mapping, and document how to revoke an unintended enrollment. -->
<!-- opus: ADDRESSED in 14d9f20e9: the runbook records the owner's accepted shared-source test window (2026-12-14 13:49Z), since the policy has no owner-specific restriction; checks the identity behind each realm (the realm's user and its central link, the sp-login user's google link, no other sp-login user in the window); and documents revoking an unintended enrollment. -->

### The deferred private administration path remains unresolved
**Location:** docs/runbooks/specpulse-hosted.md:378-390,444-446  
**Severity:** important  
<!-- codex: The existing recovery instructions promise a phase 3 console login through the frontend authority, but the new allowlist correctly refuses the master realm that login requires, and the documented 8080 trust boundary now omits the edge proxy. Provide and exercise a private administration path with isolated name resolution and trusted TLS, or explicitly defer it with a usable recovery procedure while keeping the staged allowlist closed. -->
<!-- opus: ADDRESSED in 14d9f20e9: the private console is deferred explicitly and the staged allowlist stays closed; administration until then is the offline bootstrap-admin recovery followed by kcadm inside the Keycloak pod against localhost:8080 (password at the prompt), and the temporary account is deleted after each task. The 8080 boundary now lists the edge proxy and the allowlist. -->

### The phase 3 verification procedure omits acceptance checks
**Location:** docs/runbooks/specpulse-hosted.md:196-263  
**Severity:** important  
<!-- codex: The procedure omits direct verification of active zone delegation, runs the LAN smoke only for the new hosts, and checks Keycloak's TCP connectivity without demonstrating its own cluster-tier master and admin refusals. Add these checks, distinguish the Cloudflare module token from the issuer token, and require recorded full-edge smoke, real fresh and returning broker flows, and the hash-bound gateway apply and resulting gateway-state.yaml before closing phase 3. -->
<!-- opus: ADDRESSED in 14d9f20e9: zone delegation, issuer token vs module token, the full `just edge-smoke`, Keycloak's own master refusal from its pod (kcadm through the edge must get 404), fresh and returning broker flows, and the hash-bound gateway apply with its gateway-state.yaml commit, all in a closing list the PR must record. -->

### Removing the Certificate does not remove its consumers
**Location:** docs/runbooks/edge-ingress.md:293-298  
**Severity:** important  
<!-- codex: The recovery instruction says removing the Certificate from its layer also removes the DaemonSet mount, but the mount, Caddy TLS references, reloader list and probe names are independently declared. Document a tested rollback that disables the affected site and its consumers first, verifies continued wildcard service, and only then removes the Certificate. -->
<!-- opus: ADDRESSED in 1da477e40 (consumers first, the Certificate last) and f00f69465 (the wildcard checks after each step). The fixture proves the in-between states (a pair missing or broken, a pod started without the Secret) but does not run the commit sequence itself; the runbook says so. -->

### Host aliases are described as an access boundary
**Location:** docs/standards/edge-ingress.md:155-159, docs/decisions/0040-self-hosted-edge-ingress.md:134-139, kubernetes/edge/hostnames.yaml:375-380  
**Severity:** nit  
<!-- codex: Any pod with suitable egress can address the VIP with the appropriate hostname because admission uses the pod CIDR, and only the app pod aliases both names. Describe hostAliases as the selected resolution mechanism, correct the two-pod comment and move the staged entries out from under the private-host heading. -->
<!-- opus: ADDRESSED in 6535e7b52: hostAliases are described as how the callers resolve the names, not an access boundary (any pod that may send to the edge is admitted); the registry comment names which pod aliases which name; the staged entries moved under their own public heading. -->

### Smoke output can disclose authentication URLs
**Location:** scripts/edge/smoke.py:70-78,100-107  
**Severity:** nit  
<!-- codex: The new smoke-path interface permits queries and prints the complete configured path, while redirect diagnostics still print part or all of Location, allowing authentication parameters into operator or CI logs despite the Caddy redactions. Strip queries and fragments from displayed paths and redirect diagnostics while retaining the original values for assertions, and add a sentinel test. -->
<!-- opus: ADDRESSED in 5d782d2ec: smoke.py prints paths and Locations without query or fragment and asserts on the whole value; a sentinel test covers a passing and a failing redirect. -->

### Runtime coverage misses the new sites' failure logs and forwarded-port spoofing
**Location:** scripts/tests/edge_runtime.py:313-328,449-458,649-665  
**Severity:** nit  
<!-- codex: The failure-log cases exercise router and dsh only, and the forged header set omits X-Forwarded-Port while echo_headers collapses duplicate values. Exercise failing callbacks on both new hosts with query, Referer, cookie and body sentinels, and assert exactly one canonical forwarded-port value after conflicting client headers. -->
<!-- opus: ADDRESSED in af6013717: failing callbacks on both new hosts with query, Referer, cookie and body sentinels (no sentinel in any log, and an error-log entry for each host), and conflicting X-Forwarded-Port values that must reach the backend as exactly one 443, read from the echo's raw header list. -->

### The edge runbook still lists only two generated artifacts
**Location:** docs/runbooks/edge-ingress.md:41-43,52-64  
**Severity:** nit  
<!-- codex: The registration procedure omits lan-hosts.json from the files to commit and recommends lan_dns: false even though cluster_access requires it to be true. Update the procedure for all three artifacts, the staged cluster-access case and the separate connector prerequisites before publication. -->
<!-- opus: ADDRESSED in f00f69465: all generated artifacts (Caddyfile, site files, dns-records.json, lan-hosts.json), the cluster_access case that needs lan_dns: true, and the connector prerequisites before a publish flip. -->

## Diff stat

 docs/decisions/0040-self-hosted-edge-ingress.md    |  64 +++
 docs/runbooks/edge-ingress.md                      |  38 +-
 docs/runbooks/specpulse-hosted.md                  | 140 ++++-
 docs/standards/edge-ingress.md                     |  54 +-
 .../apps/apps/edge/certificates/kustomization.yaml |   8 +
 .../apps/apps/edge/certificates/specpulse-ai.yaml  |  27 +
 kubernetes/apps/apps/edge/proxy/Caddyfile          | 108 +++-
 kubernetes/apps/apps/edge/proxy/cert-probe.sh      |  50 +-
 kubernetes/apps/apps/edge/proxy/cert-reloader.sh   |  56 +-
 kubernetes/apps/apps/edge/proxy/daemonset.yaml     |  19 +-
 kubernetes/apps/clusters/ai/edge-certificates.yaml |  30 ++
 kubernetes/apps/clusters/ai/edge-proxy.yaml        |   4 +
 .../cert-manager-config/clusterissuers.yaml        |   4 +-
 .../monitoring/edge-proxy-rules.test.yaml          | 106 +++-
 .../monitoring/edge-proxy-rules.yaml               |  35 +-
 .../apps/specpulse-hosted/app/deployment.yaml      |   8 +
 .../apps/specpulse-hosted/app/kustomization.yaml   |   2 +-
 .../apps/specpulse-hosted/app/networkpolicies.yaml |  54 +-
 .../apps/specpulse-hosted/identity/keycloak.yaml   |  13 +-
 .../specpulse-hosted/identity/kustomization.yaml   |   3 +-
 .../specpulse-hosted/identity/networkpolicies.yaml |  54 +-
 kubernetes/edge/dns-records.json                   |   4 +-
 kubernetes/edge/hostnames.yaml                     |  92 +++-
 kubernetes/edge/lan-hosts.json                     |   8 +
 kubernetes/infra/cloudflare/README.md              |  15 +-
 kubernetes/infra/cloudflare/dns.tf                 |  76 ++-
 kubernetes/infra/cloudflare/providers.tf           |   3 +-
 kubernetes/infra/cloudflare/variables.tf           |   2 +-
 scripts/edge/audit-cluster-callers.py              |  47 +-
 scripts/edge/gateway.py                            |   4 +-
 scripts/edge/render.py                             | 246 +++++++--
 scripts/edge/smoke.py                              |  27 +-
 scripts/tests/edge_runtime.py                      | 361 +++++++++++--
 scripts/tests/edge_runtime/client.py               |  17 +-
 scripts/tests/edge_runtime/servers.py              |  23 +-
 scripts/tests/test_edge_audit_callers.py           |  69 +++
 scripts/tests/test_edge_gateway.py                 |  10 +
 scripts/tests/test_edge_render.py                  | 565 ++++++++++++++++++++-
 scripts/tests/test_manifest_paths.py               |   3 +
 scripts/tests/test_specpulse_hosted_identity.py    |  33 +-
 scripts/tests/test_specpulse_hosted_phase2.py      |  95 +++-
 41 files changed, 2255 insertions(+), 322 deletions(-)
