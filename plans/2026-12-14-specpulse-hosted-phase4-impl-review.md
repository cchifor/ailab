# Implementation review — specpulse-hosted-phase4-public — round 1

<!-- codex-impl-review-status: pending -->

## Summary

- **Hold the publication commit.** The stated token lacks the Configuration Rules permission, the launch policy still needs to be recorded and deployed, and the flip checklist omits a mandatory provisioning alert.
- The connector routes, catch-all, tunnel Service, NetworkPolicy and generated Caddy handlers preserve the intended ingress boundary. I found no route to Keycloak administration, account consoles, master, management metrics or the app's health endpoint. Client attribution uses `CF-Connecting-IP` from the admitted connectors, with forwarded headers overwritten.
- The Free-plan rate limit has the expected single-rule shape, path-only predicate, IP and colo characteristics, and 10-second windows. The implementation uses one Cache Rule and one Configuration Rule, and consumes none of the five WAF custom rules. The configuration rule alone does not establish challenge-free authentication.
- The flip is last in the six-commit series. Both generated DNS hashes match, exactly two proxied tunnel CNAMEs are added, and existing records are unchanged. The runbook's intended ordering needs stronger safeguards against combined applies and incomplete rollouts.
- This was a read-only review of the local Git objects. I did not run OpenTofu, the Docker fixture or live Cloudflare and cluster checks. The findings distinguish implementation defects from verification still required before launch.

## Findings

### The supplied token cannot manage the configuration ruleset
**Location:** kubernetes/infra/cloudflare/specpulse-zone.tf:55-60, kubernetes/infra/cloudflare/providers.tf:9  
**Severity:** blocker  
<!-- codex: The supplied Zone Settings, Zone WAF, Cache Rules and Bot Management Edit scopes omit Config Rules Edit, the separate permission required for http_config_settings. Add that permission on specpulse.ai or replace this resource with an implementation supported by the authorized scopes, and require successful application and readback before publication. -->

### The launch policy still describes an undecided, closed deployment
**Location:** docs/runbooks/specpulse-hosted.md:336-341,400-401,427-433  
**Severity:** blocker  
<!-- codex: The owner has approved personal_limit = 25 at launch, but the checklist still refers to a future decision and the reviewed commits leave the original closed Secret and Deployment revision unchanged. Record the decision, require the separate SOPS policy change and revision bump before the flip, and verify both restarted containers received the approved policy, accounting for existing test memberships and explicitly distinguishing the deferred restore drill from the live backup schedule. -->

### The flip checklist loses the stalled-provisioning gate
**Location:** docs/runbooks/specpulse-hosted.md:427-433,621-638  
**Severity:** blocker  
<!-- codex: The section claiming to list every publication gate omits the same runbook's explicit requirement for a stalled-provisioning alert before publish becomes true. Add the alert deployment and verification to the checklist because a healthy web pod and a running worker can coexist with indefinitely stalled public enrollments. -->

### The configuration rule does not guarantee challenge-free authentication
**Location:** kubernetes/infra/cloudflare/specpulse-zone.tf:55-75, docs/runbooks/specpulse-hosted.md:423-426  
**Severity:** important  
<!-- codex: Disabling Browser Integrity Check and selecting essentially_off does not exempt authentication requests from independent WAF challenge actions, and the legacy security-level setting is insufficient evidence of the promised behavior. Inventory the effective challenge-producing rules before publication, exclude the authentication paths from applicable challenge actions using Free-supported controls where necessary, preserve the rate limiter, and verify the resulting policy. -->

### DNS can be created alongside a failed zone-settings apply
**Location:** kubernetes/infra/cloudflare/dns.tf:185-195, kubernetes/infra/cloudflare/specpulse-zone.tf:31-96, justfile:300-305  
**Severity:** important  
<!-- codex: The published records depend on the existing Access applications alone, so an ordinary apply from c333c630b against an unprepared or rebuilt state can create them concurrently with the zone resources and leave them public after a settings failure. Enforce a separate successful settings apply and verification before allowing the two record creates, reject combined publication plans, and apply the reviewed saved plan rather than calculating a fresh one. -->

### The shared Cloudflare module needs its existing production inputs
**Location:** docs/runbooks/specpulse-hosted.md:416-422,434-436,450-451, docs/runbooks/edge-ingress.md:132-139  
**Severity:** important  
<!-- codex: The Phase 4 commands omit the existing edge runbook's required Trueswarm admin inputs, whose defaults can plan removal of unrelated live Access resources and prevent the expected settings-only or DNS-only plan. Reference the established Applying procedure explicitly for preparation, publication and rollback, and stop on every unrelated change. -->

### Importing an existing entrypoint can discard its other rules
**Location:** kubernetes/infra/cloudflare/README.md:65-68, docs/runbooks/specpulse-hosted.md:418-422  
**Severity:** important  
<!-- codex: Importing an existing phase entrypoint adopts its entire ruleset, while each new resource declares exactly one rule, so reconciliation can remove pre-existing rules and the prescribed three-create plan no longer applies. Require inventory and preservation of existing rules in configuration or stop for a reviewed migration, including checking whether the Free rate-limit slot is already occupied. -->

### Rollout status can report the previous connector revision
**Location:** docs/runbooks/specpulse-hosted.md:413-415,434-436, kubernetes/apps/apps/edge/cloudflared.yaml:212-224  
**Severity:** important  
<!-- codex: Immediately after a merge, rollout status can succeed against the old Deployment before Flux observes the change, and the connector readiness probe establishes tunnel connectivity without checking the new ingress configuration. Wait for the intended Flux revision, verify both connector pods carry the new config-revision and the intended routes, then verify every proxy pod has the flipped Caddy configuration before allowing DNS creation. -->

### Rollback assumes that merging a revert closes active routes immediately
**Location:** docs/runbooks/specpulse-hosted.md:450-451, plans/2026-12-14-specpulse-hosted-signin.md:268-270  
**Severity:** important  
<!-- codex: Flux reconciliation and the rolling DaemonSet update take time, and reverting publication leaves the separately opened admission policy active on the LAN and cluster listeners. Require confirmation of the reverted revision, completed rollout, tunnel refusals and continued WAN denial before reviewing and applying the two DNS deletions, and document restoring the closed admission policy when returning to the restricted phase. -->

### The outside checks can pass without proving the sign-up flow
**Location:** docs/runbooks/specpulse-hosted.md:437-448  
**Severity:** important  
<!-- codex: Repeating the two intent bursts without clearing the first mitigation window can make the second appear protected without a successful baseline, and the only complete public OAuth flow requested is sign-in. Test each intent from a fresh window with accepted initial requests, verify an independent client and an unaffected callback during mitigation, then complete a controlled new enrollment and a returning login through Cloudflare and verify the resulting realm and membership. -->

### A cache MISS is accepted as proof of bypass
**Location:** docs/runbooks/specpulse-hosted.md:440-443, kubernetes/infra/cloudflare/specpulse-zone.tf:20-23,39-52  
**Severity:** important  
<!-- codex: Requiring only that cf-cache-status never equal HIT accepts a cacheable first MISS and other statuses indicating stored or revalidated content. Require positive bypass evidence on repeated identical safe GETs across both hosts, including the login and signup pages, discovery and a Keycloak resource, check for Age and unexpected cache eligibility, and include account and management-metrics refusals in the external checks. -->

### Tunnel tests do not establish hostname-variant and duplicate-header behavior
**Location:** scripts/tests/edge_runtime.py:372-374,606-641, scripts/tests/test_edge_render.py:452-507  
**Severity:** important  
<!-- codex: The existing case and trailing-dot cases exercise the unpublished connector validator, while the published runtime cases use canonical hosts and collapse duplicate upstream headers into a dictionary that can hide an additional forwarded value. Exercise case and trailing-dot variants on both published hosts, require refusal or equivalent protected routing and cache policy, and inspect the raw upstream header list for exactly one trusted client address, forwarded host, scheme and port on both backends. -->

### The rate-limit test accepts a disabled rule
**Location:** scripts/tests/test_edge_render.py:1076-1087  
**Severity:** nit  
<!-- codex: The test checks the rate-limit expression, action, characteristics and threshold but never asserts enabled = true, so disabling the only public rate limit passes these assertions. Check the enabled flag and add a negative mutation covering it, preferably against the evaluated OpenTofu resource in the existing mocked-provider harness. -->

### The published-only fixture variant becomes dormant after the flip
**Location:** scripts/tests/edge_runtime.py:895-903,1260-1264  
**Severity:** nit  
<!-- codex: Once publication is committed, variant_published is skipped and the runtime suite stops exercising the actual two-host rollback state. Replace it with an opposite-publication variant that always tests the other state, retaining the pre-flip coverage and continuously proving that rollback restores tunnel 404s. -->

## Diff stat

 docs/runbooks/specpulse-hosted.md             |  56 ++++++++++-
 kubernetes/apps/apps/edge/cloudflared.yaml    |  12 ++-
 kubernetes/apps/apps/edge/proxy/Caddyfile     |  78 ++++++++++++++-
 kubernetes/edge/dns-records.json              |  22 +++-
 kubernetes/edge/hostnames.yaml                |  12 ++-
 kubernetes/infra/cloudflare/README.md         |  27 ++++-
 kubernetes/infra/cloudflare/providers.tf      |   5 +-
 kubernetes/infra/cloudflare/specpulse-zone.tf |  96 ++++++++++++++++++
 scripts/tests/cloudflare_dns_guards.py        |   6 +-
 scripts/tests/edge_runtime.py                 |  81 ++++++++++++---
 scripts/tests/test_edge_render.py             | 139 ++++++++++++++++++++++----
 11 files changed, 486 insertions(+), 48 deletions(-)