# Implementation review — specpulse-hosted-phase3-edge — round 1

<!-- codex-impl-review-status: pending -->

## Summary

- **Request changes.** A failed first certificate issuance blocks every subsequent `edge-proxy` reconciliation. A malformed second certificate also prevents the existing wildcard from reloading. Both dependencies need isolation before deployment.
- All 30 existing DNS records, their OpenTofu resource keys, existing LAN names, wildcard Certificate, direct and tunnel routing blocks, and source trust lists are unchanged from `b33c445e`. The shared log redactions are justified. The redirect listener adds only the two new names.
- Both staged names are absent from the generated public DNS and tunnel routes. The anchored Keycloak allowlist excludes master, admin, account, health and metrics paths. The narrower login-actions rule, logout continuations and exclusion of revoke and introspect look reasonable pending real sign-in tests. The app's explicit health refusal and URI guard cover the tested normalized variants.
- The NetworkPolicy selectors, ports and `hostAliases` match D8. The `certificate` registry field, expanded LAN list and explicit `cluster_dns` flags are consistent with the design. Both Talos modules still receive exactly the original VIP and node host list. Leaving the stale template comment alone avoids machine-config churn.
- Both generated hashes recompute correctly. `render.py --check`, `git diff --check` and 118 selected unit tests passed. OpenTofu was unavailable in this read-only checkout. The infrastructure plans, Docker runtime fixture, promtool tests, actual issuance, gateway reconciliation and live sign-in checks remain unverified here.

## Findings

### First issuance can indefinitely block the shared edge
**Location:** kubernetes/apps/clusters/ai/edge-proxy.yaml:27, kubernetes/apps/clusters/ai/edge-certificates.yaml:19-30  
**Severity:** blocker  
<!-- codex: With wait: true and this dependsOn, a DNS-01 failure leaves every edge-proxy update waiting, including emergency routing and security fixes for chifor.me, and prevents a fresh installation from bringing up the shared proxy. Keep issuance in an independent Kustomization, remove this dependency, and land issuance separately before activating the new site after verifying the actual Secret and both SANs. -->

### The shared DaemonSet cannot start without the new Secret
**Location:** kubernetes/apps/apps/edge/proxy/daemonset.yaml:173-176, scripts/edge/render.py:821-831  
**Severity:** blocker  
<!-- codex: Removing the Flux dependency alone still leaves a mandatory Secret volume and unconditional TLS file references, so a missing Secret blocks replacement pods and a cold rebuild. Make the secondary mount optional and generate a separate, conditionally imported site configuration only after validating its pair, with the base configuration serving chifor.me and refusing the new hosts until activation. -->

### A broken secondary pair prevents wildcard renewal
**Location:** kubernetes/apps/apps/edge/proxy/cert-reloader.sh:79-90, scripts/tests/edge_runtime.py:895-911  
**Severity:** blocker  
<!-- codex: The reloader validates all mounted pairs together, so a mismatched specpulse-ai pair prevents an otherwise valid edge-wildcard renewal from reaching Caddy, contrary to docs/runbooks/edge-ingress.md:287. Stage validated pairs independently in a protected shared volume, retain each last known good pair, and test a wildcard renewal while the secondary pair remains broken, checking the exact served fingerprints. -->

### DNS publication checks bind the record key but not its hostname
**Location:** kubernetes/infra/cloudflare/dns.tf:99-103,146-155  
**Severity:** important  
<!-- codex: A self-consistent artifact can retain a published key while assigning it an unpublished FQDN and zone, satisfying the key-set, binding and zone-suffix checks even in a targeted plan. Derive each published key's expected zone and FQDN from the registry and enforce equality on the resource and artifact output, with a negative OpenTofu test for a substituted name and recomputed binding. -->

### Unpublishing does not check the actual connector routes
**Location:** scripts/edge/render.py:721-723, scripts/tests/test_edge_render.py:436-438  
**Severity:** important  
<!-- codex: The two new names are currently absent, but the general publish contract filters only Caddy's tunnel listener while cloudflared.yaml still routes existing names directly to backends, and the test checks only the literal specpulse.ai substring. Parse the active connector ingress configuration in CI and reject routes covering any unpublished registry FQDN, including a fixture that unpublishes a previously routed host. -->

### The documented control-plane plan targets the wrong module
**Location:** docs/runbooks/specpulse-hosted.md:196-200, justfile:7,214-215  
**Severity:** important  
<!-- codex: The repository's just plan runs in tofu/, which manages Proxmox pool and storage resources, so a clean result cannot establish that the Talos control-plane configuration is unchanged. Add or document tofu -chdir=kubernetes/infra plan alongside just agent-nodes-plan and record both actual machine-config results and the Cloudflare resource plan from initialized operator checkouts. -->

### Phase 3 still carries the bootstrap environment and verbose Keycloak logging
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:99-106, docs/runbooks/specpulse-hosted.md:196-201  
**Severity:** important  
<!-- codex: This reviewed revision still supplies KC_BOOTSTRAP_ADMIN_CLIENT_ID and its Secret and sets KC_LOG_LEVEL=info, although the plan limits that configuration to the traffic-free bootstrap period and Caddy's filters cannot sanitize Keycloak event logs. Require the separate retirement change and its post-restart checks before enabling ingress, and add a phase 3 assertion for error-level logging, disabled HTTP access logging and absent bootstrap variables. -->

### The cache test rejects protective cache directives
**Location:** scripts/tests/edge_runtime.py:346-365, scripts/tests/edge_runtime/servers.py:26-29  
**Severity:** important  
<!-- codex: The fixture treats any Cache-Control header as a failure, including no-store, while accepting an authentication response with no storage restriction at all. Exercise upstream no-store responses and verify that the proxy preserves them, establish an explicit no-store policy for sensitive responses where the upstream lacks one, and test that distinct callback requests always reach the backend. -->

### Owner-only enrollment is not enforced by the proposed procedure
**Location:** docs/runbooks/specpulse-hosted.md:284-315  
**Severity:** important  
<!-- codex: Opening personal_limit to one admits whichever eligible identity arrives first from the LAN or cluster, and counting realms or workspace directories cannot establish ownership, while closing the limit preserves an unintended enrollment. Preserve the documented owner exception for pre-drill test data only with a temporary owner-specific enrollment restriction or an explicitly accepted shared-source test window, verify the actual identity-to-realm mapping, and document how to revoke an unintended enrollment. -->

### The deferred private administration path remains unresolved
**Location:** docs/runbooks/specpulse-hosted.md:378-390,444-446  
**Severity:** important  
<!-- codex: The existing recovery instructions promise a phase 3 console login through the frontend authority, but the new allowlist correctly refuses the master realm that login requires, and the documented 8080 trust boundary now omits the edge proxy. Provide and exercise a private administration path with isolated name resolution and trusted TLS, or explicitly defer it with a usable recovery procedure while keeping the staged allowlist closed. -->

### The phase 3 verification procedure omits acceptance checks
**Location:** docs/runbooks/specpulse-hosted.md:196-263  
**Severity:** important  
<!-- codex: The procedure omits direct verification of active zone delegation, runs the LAN smoke only for the new hosts, and checks Keycloak's TCP connectivity without demonstrating its own cluster-tier master and admin refusals. Add these checks, distinguish the Cloudflare module token from the issuer token, and require recorded full-edge smoke, real fresh and returning broker flows, and the hash-bound gateway apply and resulting gateway-state.yaml before closing phase 3. -->

### Removing the Certificate does not remove its consumers
**Location:** docs/runbooks/edge-ingress.md:293-298  
**Severity:** important  
<!-- codex: The recovery instruction says removing the Certificate from its layer also removes the DaemonSet mount, but the mount, Caddy TLS references, reloader list and probe names are independently declared. Document a tested rollback that disables the affected site and its consumers first, verifies continued wildcard service, and only then removes the Certificate. -->

### Host aliases are described as an access boundary
**Location:** docs/standards/edge-ingress.md:155-159, docs/decisions/0040-self-hosted-edge-ingress.md:134-139, kubernetes/edge/hostnames.yaml:375-380  
**Severity:** nit  
<!-- codex: Any pod with suitable egress can address the VIP with the appropriate hostname because admission uses the pod CIDR, and only the app pod aliases both names. Describe hostAliases as the selected resolution mechanism, correct the two-pod comment and move the staged entries out from under the private-host heading. -->

### Smoke output can disclose authentication URLs
**Location:** scripts/edge/smoke.py:70-78,100-107  
**Severity:** nit  
<!-- codex: The new smoke-path interface permits queries and prints the complete configured path, while redirect diagnostics still print part or all of Location, allowing authentication parameters into operator or CI logs despite the Caddy redactions. Strip queries and fragments from displayed paths and redirect diagnostics while retaining the original values for assertions, and add a sentinel test. -->

### Runtime coverage misses the new sites' failure logs and forwarded-port spoofing
**Location:** scripts/tests/edge_runtime.py:313-328,449-458,649-665  
**Severity:** nit  
<!-- codex: The failure-log cases exercise router and dsh only, and the forged header set omits X-Forwarded-Port while echo_headers collapses duplicate values. Exercise failing callbacks on both new hosts with query, Referer, cookie and body sentinels, and assert exactly one canonical forwarded-port value after conflicting client headers. -->

### The edge runbook still lists only two generated artifacts
**Location:** docs/runbooks/edge-ingress.md:41-43,52-64  
**Severity:** nit  
<!-- codex: The registration procedure omits lan-hosts.json from the files to commit and recommends lan_dns: false even though cluster_access requires it to be true. Update the procedure for all three artifacts, the staged cluster-access case and the separate connector prerequisites before publication. -->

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