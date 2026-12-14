# Implementation review — specpulse-hosted-phase4-public — round 1

<!-- codex-impl-review-status: pending -->

## Findings

### The supplied token cannot manage the configuration ruleset
**Location:** kubernetes/infra/cloudflare/specpulse-zone.tf:55-60, kubernetes/infra/cloudflare/providers.tf:9  
**Severity:** blocker  
<!-- codex: The supplied Zone Settings, Zone WAF, Cache Rules and Bot Management Edit scopes omit Config Rules Edit, the separate permission required for http_config_settings. Add that permission on specpulse.ai or replace this resource with an implementation supported by the authorized scopes, and require successful application and readback before publication. -->
<!-- opus: ADDRESSED in dd3bd8a1b and b29b5d8ab: http_config_settings is kept, and the runbook (phase 4, step 2), README, providers.tf and specpulse-zone.tf name every permission, zone by zone: Bot Management, Cache Rules, Config Rules and Zone WAF on specpulse.ai, plus DNS for the records; on chifor.me DNS only. The owner granted them on 2026-12-14 (read access proven at about 17:1xZ, write proven only by step 2's apply). Cloudflare's Cache Rules API page also lists the account's Account Rulesets and Account Filter Lists; the token lacks them, and step 2's apply decides (a partial apply publishes nothing: see d808f48f0). -->

### The launch policy still describes an undecided, closed deployment
**Location:** docs/runbooks/specpulse-hosted.md:336-341,400-401,427-433  
**Severity:** blocker  
<!-- codex: The owner has approved personal_limit = 25 at launch, but the checklist still refers to a future decision and the reviewed commits leave the original closed Secret and Deployment revision unchanged. Record the decision, require the separate SOPS policy change and revision bump before the flip, and verify both restarted containers received the approved policy, accounting for existing test memberships and explicitly distinguishing the deferred restore drill from the live backup schedule. -->
<!-- opus: ADDRESSED in 7369c50bb: the owner's two decisions are recorded, dated and quoted ("Public now": no restore-drill or backup gate, the accepted risk stated; "Activate sign up as well": personal_limit = 25, no [domains]). The policy is one operator SOPS commit with the config-revision bump right after phase 3 is live (this branch never decrypts SOPS files), so the owner's LAN sign-in is the first enrollment; both web and provision are checked to print `25 []`, and the test memberships are accounted for (members and sp-login hold exactly the owner's) before the flip. -->

### The flip checklist loses the stalled-provisioning gate
**Location:** docs/runbooks/specpulse-hosted.md:427-433,621-638  
**Severity:** blocker  
<!-- codex: The section claiming to list every publication gate omits the same runbook's explicit requirement for a stalled-provisioning alert before publish becomes true. Add the alert deployment and verification to the checklist because a healthy web pod and a running worker can coexist with indefinitely stalled public enrollments. -->
<!-- opus: ADDRESSED in b561eb292: step 4 lists the stalled-provisioning alert as a flip gate, deployed and verified (its PR merged, the rule loaded where it is evaluated, seen to fire on a `Provisioning deferred` line and resolve). -->

### The configuration rule does not guarantee challenge-free authentication
**Location:** kubernetes/infra/cloudflare/specpulse-zone.tf:55-75, docs/runbooks/specpulse-hosted.md:423-426  
**Severity:** important  
<!-- codex: Disabling Browser Integrity Check and selecting essentially_off does not exempt authentication requests from independent WAF challenge actions, and the legacy security-level setting is insufficient evidence of the promised behavior. Inventory the effective challenge-producing rules before publication, exclude the authentication paths from applicable challenge actions using Free-supported controls where necessary, preserve the rate limiter, and verify the resulting policy. -->
<!-- opus: ADDRESSED in 1f3a89838 and 314eede48: step 3 takes stock of every challenge source and stops on one that applies (Under Attack mode, any zone entrypoint besides the module's three, a challenging Page Rule or IP Access rule); the records refuse to plan beside an undeclared zone entrypoint (314eede48). The two rulesets Cloudflare runs on the free zone without an entrypoint are decided from the docs and not exempted: the Managed Free Ruleset matches exploit payloads, its per-rule actions are undocumented, and scoping it means taking over its deployment and dropping exploit protection in front of Keycloak; HTTP DDoS protection can challenge during an attack and the free plan's one override takes no expression. The residual is stated; step 6's outside checks (no cf-mitigated, no Security Events entry) are the evidence, and a challenge there is a stop or a rollback. -->

### DNS can be created alongside a failed zone-settings apply
**Location:** kubernetes/infra/cloudflare/dns.tf:185-195, kubernetes/infra/cloudflare/specpulse-zone.tf:31-96, justfile:300-305  
**Severity:** important  
<!-- codex: The published records depend on the existing Access applications alone, so an ordinary apply from c333c630b against an unprepared or rebuilt state can create them concurrently with the zone resources and leave them public after a settings failure. Enforce a separate successful settings apply and verification before allowing the two record creates, reject combined publication plans, and apply the reviewed saved plan rather than calculating a fresh one. -->
<!-- opus: ADDRESSED in d808f48f0: dns.tf refuses a specpulse.ai record unless the zone's settings are live, read from Cloudflare at plan time (Bot Fight Mode and JS detections off, the three entrypoints present; exactly those three since 314eede48), so a combined or premature plan fails whatever it targets. Steps 2, 5 and 7 are targeted saved plans: `tofu show` the file, stop on any change not named, apply that file. cloudflare_dns_guards.py plans the records live (passes), as Cloudflare creates the zone (full and targeted plans refused) and without the rate limit (refused); with the guard always true, those three cases fail. -->

### The shared Cloudflare module needs its existing production inputs
**Location:** docs/runbooks/specpulse-hosted.md:416-422,434-436,450-451, docs/runbooks/edge-ingress.md:132-139  
**Severity:** important  
<!-- codex: The Phase 4 commands omit the existing edge runbook's required Trueswarm admin inputs, whose defaults can plan removal of unrelated live Access resources and prevent the expected settings-only or DNS-only plan. Reference the established Applying procedure explicitly for preparation, publication and rollback, and stop on every unrelated change. -->
<!-- opus: ADDRESSED in e9fe9e94c: every phase 4 Cloudflare plan and apply exports the inputs of docs/runbooks/edge-ingress.md, "Applying" (the Trueswarm TF_VAR inputs) first, and stops on any change the step does not name, unrelated ones included. -->

### Importing an existing entrypoint can discard its other rules
**Location:** kubernetes/infra/cloudflare/README.md:65-68, docs/runbooks/specpulse-hosted.md:418-422  
**Severity:** important  
<!-- codex: Importing an existing phase entrypoint adopts its entire ruleset, while each new resource declares exactly one rule, so reconciliation can remove pre-existing rules and the prescribed three-create plan no longer applies. Require inventory and preservation of existing rules in configuration or stop for a reviewed migration, including checking whether the Free rate-limit slot is already occupied. -->
<!-- opus: ADDRESSED in 314eede48: README and specpulse-zone.tf no longer say to import; an existing zone entrypoint is a stop for a reviewed migration. Step 2 lists the zone's rulesets with the module's token before the first apply (every line must be `managed`). Read on 2026-12-14: four Cloudflare-managed rulesets and no zone entrypoint, so nothing to import and the free rate-limit slot is unused. The records also refuse to plan while the zone has an entrypoint the module does not declare (harness case published-foreign-entrypoint; it alone fails with the old containment check). -->

### Rollout status can report the previous connector revision
**Location:** docs/runbooks/specpulse-hosted.md:413-415,434-436, kubernetes/apps/apps/edge/cloudflared.yaml:212-224  
**Severity:** important  
<!-- codex: Immediately after a merge, rollout status can succeed against the old Deployment before Flux observes the change, and the connector readiness probe establishes tunnel connectivity without checking the new ingress configuration. Wait for the intended Flux revision, verify both connector pods carry the new config-revision and the intended routes, then verify every proxy pod has the flipped Caddy configuration before allowing DNS creation. -->
<!-- opus: ADDRESSED in 27866f594: step 1 waits for Flux's apps Kustomization at the merge commit, then checks both cloudflared pods' config-revision and the ConfigMap routes, then rollout status; step 5 waits for edge-proxy at the flip commit and every proxy pod on the DaemonSet's current hash-named ConfigMap, Ready, before any record is planned. -->

### Rollback assumes that merging a revert closes active routes immediately
**Location:** docs/runbooks/specpulse-hosted.md:450-451, plans/2026-12-14-specpulse-hosted-signin.md:268-270  
**Severity:** important  
<!-- codex: Flux reconciliation and the rolling DaemonSet update take time, and reverting publication leaves the separately opened admission policy active on the LAN and cluster listeners. Require confirmation of the reverted revision, completed rollout, tunnel refusals and continued WAN denial before reviewing and applying the two DNS deletions, and document restoring the closed admission policy when returning to the restricted phase. -->
<!-- opus: ADDRESSED in 621b9b0ec: step 7 confirms the revert is applied and rolled out on every proxy pod, both names answer 404 through Cloudflare and the WAN is still refused, then applies a reviewed saved plan of exactly two destroys. Returning to the restricted phase also closes sign-up (personal_limit = 0 with the revision bump, checked in both containers) and revokes enrollments as needed. -->

### The outside checks can pass without proving the sign-up flow
**Location:** docs/runbooks/specpulse-hosted.md:437-448  
**Severity:** important  
<!-- codex: Repeating the two intent bursts without clearing the first mitigation window can make the second appear protected without a successful baseline, and the only complete public OAuth flow requested is sign-in. Test each intent from a fresh window with accepted initial requests, verify an independent client and an unaffected callback during mitigation, then complete a controlled new enrollment and a returning login through Cloudflare and verify the resulting realm and membership. -->
<!-- opus: ADDRESSED in 892946e35: each burst is real starts (a fresh session and CSRF token per start), one intent at a time, 30 s apart; the first five must be the app's 200 and the 6th or 7th Cloudflare's 429, and a burst without a 200 baseline is rerun, never counted. While blocked, /login and the callback still answer (the app's own 403, not 429) and an independent client (a LAN machine forced through Cloudflare) is served. A new enrollment through Cloudflare is checked (realm, central link, sp-login google link, one ready members row), then a returning sign-in that adds nothing. -->

### A cache MISS is accepted as proof of bypass
**Location:** docs/runbooks/specpulse-hosted.md:440-443, kubernetes/infra/cloudflare/specpulse-zone.tf:20-23,39-52  
**Severity:** important  
<!-- codex: Requiring only that cf-cache-status never equal HIT accepts a cacheable first MISS and other statuses indicating stored or revalidated content. Require positive bypass evidence on repeated identical safe GETs across both hosts, including the login and signup pages, discovery and a Keycloak resource, check for Age and unexpected cache eligibility, and include account and management-metrics refusals in the external checks. -->
<!-- opus: ADDRESSED in b413e96d7: three identical GETs each of /login, /signup, the sp-login discovery document, its certs and a Keycloak theme stylesheet (cacheable by default, so it proves the rule); every response must be DYNAMIC or BYPASS, with no Age and no cf-mitigated, and any other status is a stop. The account console and the management endpoints (/realms/sp-login/account, /admin/, /metrics, /health, /q/metrics) are refused in the outside checks. -->

### Tunnel tests do not establish hostname-variant and duplicate-header behavior
**Location:** scripts/tests/edge_runtime.py:372-374,606-641, scripts/tests/test_edge_render.py:452-507  
**Severity:** important  
<!-- codex: The existing case and trailing-dot cases exercise the unpublished connector validator, while the published runtime cases use canonical hosts and collapse duplicate upstream headers into a dictionary that can hide an additional forwarded value. Exercise case and trailing-dot variants on both published hosts, require refusal or equivalent protected routing and cache policy, and inspect the raw upstream header list for exactly one trusted client address, forwarded host, scheme and port on both backends. -->
<!-- opus: ADDRESSED in 300168ae0: both names on the tunnel in upper case, with a trailing dot, and both: unpublished 404; published refused or routed with every rule of the canonical name. Observed on caddy 2.11.9: case is ignored (routed, protected), a trailing dot gets 404. forwarded_once reads the raw header list on both backends and requires exactly one trusted value of each client-address and X-Forwarded-* header; a copy whose snippet adds X-Forwarded-Host instead of setting it fails 10 cases while every older check passes. -->

### The rate-limit test accepts a disabled rule
**Location:** scripts/tests/test_edge_render.py:1076-1087  
**Severity:** nit  
<!-- codex: The test checks the rate-limit expression, action, characteristics and threshold but never asserts enabled = true, so disabling the only public rate limit passes these assertions. Check the enabled flag and add a negative mutation covering it, preferably against the evaluated OpenTofu resource in the existing mocked-provider harness. -->
<!-- opus: ADDRESSED in 964cb59d3: the text test requires the rule's `enabled = true`, and cloudflare_dns_guards.py asserts on OpenTofu's evaluated plan that the rate limit is the one enabled rule (and its threshold, action and characteristics); with `enabled = false` both fail. -->

### The published-only fixture variant becomes dormant after the flip
**Location:** scripts/tests/edge_runtime.py:895-903,1260-1264  
**Severity:** nit  
<!-- codex: Once publication is committed, variant_published is skipped and the runtime suite stops exercising the actual two-host rollback state. Replace it with an opposite-publication variant that always tests the other state, retaining the pre-flip coverage and continuously proving that rollback restores tunnel 404s. -->
<!-- opus: ADDRESSED in 1ed8c12c9: variant_flipped always runs the other publication state: published before the flip, the rollback (unpublished, tunnel 404s for both names and their variants) after it. -->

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