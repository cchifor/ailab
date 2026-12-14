# Implementation review — specpulse-hosted phase 4 — round 2

<!-- codex-impl-review-status: finalized -->

<!-- opus: finalized after round 2. The PR review of #2374 then split the flip off this branch: it is the one commit of specpulse-hosted/phase4-flip, on top of the preparation, opened after the preparation merges. -->

<!-- opus: after this review the branch was rebased onto main 961d6aa29 (#2370, #2371), and #2371's launch-value paragraph folded into the owner test (4b1f7d52f); 388b5db38 fixes the members query's placeholder. The commits named below are now: 553734d46 f65507f2c, 6c63d04c5 8576d23c8, 4ba785fc5 70780a0a0, dd3bd8a1b 8dc1e80f0, 7369c50bb 37bcda759, d808f48f0 420652552, b561eb292 70b46c323, e9fe9e94c fd74e81c9, 314eede48 86c451f14, 1f3a89838 5d865c818, 27866f594 386d8658e, 621b9b0ec 5adc737d7, 964cb59d3 24eda76da, b29b5d8ab be2cf7d52, 892946e35 699b05943, b413e96d7 eb927bebd, 300168ae0 328b8631d, 1ed8c12c9 39c7e6c9c; the flip 251e8fa2d is rebuilt last. -->

## Summary

- **Hold the publication commit `251e8fa2d`.** Eleven of the fourteen round-1 findings are resolved. I1, I2 and I5 remain open. The most serious gap is that DNS can still be published with an ineffective rate limit.
- **I1 verdict.** Keeping the Managed Free Ruleset and HTTP DDoS protection enabled is sound. The documented attack-time residual risk is reasonable on Free. The stop condition needs stronger evidence across the actual OAuth flow and an exception for the deliberately triggered rate-limit blocks.
- The supplied live inventory establishes read access and a clean starting point for the three entrypoints. Write access, successful application and effective rule behavior remain launch gates. Merge the preparation separately from the publication commit.
- I treated the dated owner decision in `docs/runbooks/specpulse-hosted.md:547-549` as superseding the finalized plan's live-backup gate. PR #2371 remains a separate deployment prerequisite, as does the verified stalled-provisioning alert.
- `render.py --check` and 138 selected unit tests passed at `251e8fa2d`. I inspected the Docker-based OpenTofu and Caddy fixtures without rerunning them because this review environment is read-only. No live changes were made.

## Round-1 findings

- **B1 — RESOLVED.** `dd3bd8a1b` and `b29b5d8ab` explicitly require Config Rules Edit alongside the other zone permissions, distinguish successful reads from writes, and require a separate settings apply and readback.
- **B2 — RESOLVED.** `7369c50bb` records the approved limit of 25 with no domains, requires the SOPS change and revision bump together, checks both containers and accounts for the owner's existing memberships. The policy deployment belongs to #2371.
- **B3 — RESOLVED.** `b561eb292` restores the alert to the publication checklist and requires its separate deployment, loading, firing and resolution before the flip.
- **I1 — NOT RESOLVED.** `1f3a89838` and `314eede48` improve the challenge inventory and preserve the appropriate Cloudflare protections, but the explicit header checks cover only selected GETs, and an empty Security Events view cannot establish that every authentication request was challenge-free.
- **I2 — NOT RESOLVED.** `d808f48f0` and `314eede48` reject a missing or additional entrypoint, including in targeted plans, but compare only names and phases. A disabled or modified rule inside an existing entrypoint passes the guard, and the saved DNS plan retains its earlier observations.
- **I3 — RESOLVED.** `e9fe9e94c` applies the established production input procedure to all three Cloudflare operations and requires inspection of the saved plan and rejection of unrelated changes.
- **I4 — RESOLVED.** `314eede48` removes the unsafe import instruction, requires a reviewed migration for existing entrypoints and adds a foreign-entrypoint negative test. The supplied inventory confirms the Free rate-limit slot is available.
- **I5 — NOT RESOLVED.** `27866f594` correctly waits for Flux and checks every proxy pod's hashed configuration, but the connector check reads the shared mutable ConfigMap separately from the pods and cannot prove which configuration each connector loaded at startup.
- **I6 — RESOLVED.** `621b9b0ec` requires the reverted revision, completed proxy rollout, tunnel refusals and WAN denial before the normal two-record deletion, and documents closing admission separately. Partial publication still needs a recovery procedure.
- **I7 — RESOLVED.** `892946e35` separates the bursts by 30 seconds, requires accepted initial starts, checks the callback and another client during mitigation, and adds a complete public enrollment and returning login with identity and membership checks.
- **I8 — RESOLVED.** `b413e96d7` requires repeated GETs on both hosts, including a Keycloak stylesheet, accepts only DYNAMIC or BYPASS without Age, rejects MISS and adds the account and management endpoint refusals.
- **I9 — RESOLVED.** `300168ae0` exercises case and trailing-dot variants on both published hosts and checks the raw upstream header list for exactly one trusted value of each client-address and forwarded header, including the callback.
- **N1 — RESOLVED.** `964cb59d3` asserts the enabled flag in the text test and the evaluated OpenTofu plan, with a disabled-rule mutation that must fail the assertion.
- **N2 — RESOLVED.** `1ed8c12c9` unconditionally runs `variant_flipped` against both hosts. At the reviewed HEAD this exercises the unpublished rollback state and its tunnel 404s.
<!-- opus: I1, I2 and I5 are closed by this round's fixes: I1 by 5d29fbb58 (every hop of both intents, scripted, a STOP on any challenge) with b83af7384 and bebf5713d, the Managed Free Ruleset and DDoS L7 kept as the verdict above finds sound, the residual risk accepted; I2 by a34264960 (the rules inside each entrypoint) and 9a77d5d8c (the readback right before the apply); I5 by b5bb19fbf (each connector's loaded configuration). -->

## New findings

### DNS accepts an entrypoint whose protection has been disabled
**Location:** kubernetes/infra/cloudflare/specpulse-zone.tf:47-53, kubernetes/infra/cloudflare/dns.tf:183-189, scripts/tests/cloudflare_dns_guards.py:92-145,269-282  
**Severity:** blocker  
<!-- codex: Disabling the live rate-limit rule leaves its entrypoint name and phase unchanged, so a DNS-only plan still succeeds and an ordinary plan can create the records concurrently with a failed repair. Read the actual rules of all three entrypoints and require their enabled state, expressions, actions and parameters to match the reviewed policy, with full and targeted negative tests for empty, disabled, modified and additional rules inside correctly named entrypoints. -->
<!-- opus: ADDRESSED in a34264960: the live check now reads the rules inside each of the three entrypoints (data.cloudflare_ruleset.specpulse_live, by the id the rulesets list gives, read only once the zone has a record) and requires exactly one rule, enabled, with the reviewed action and expression; for the rate limit also the reviewed period (10), threshold (5), mitigation timeout (10) and characteristics. The rulesets take their action and expression from the same locals the check compares. cloudflare_dns_guards.py adds empty, disabled, modified (threshold 50) and extra-rule cases, each refused in the full plan and in a plan targeted at the record (20 of 20 cases pass); with the rule check removed, all eight plan (negative control). -->

### The saved DNS plan can outlive its settings verification
**Location:** docs/runbooks/specpulse-hosted.md:443-447,577-585, kubernetes/infra/cloudflare/specpulse-zone.tf:56-64  
**Severity:** important  
<!-- codex: The data sources are read at plan time, so a dashboard change to Bot Fight Mode or removal of an entrypoint after the plan is saved can leave the reviewed file capable of publishing DNS with stale evidence. Serialize zone changes during publication, repeat the live verification immediately before applying that exact file, and discard the plan on any change to the verified settings or ruleset versions. -->
<!-- opus: ADDRESSED in 9a77d5d8c: step 5 is now readback, plan, readback, apply, in one sitting and within minutes. readback() writes the rulesets (each zone entrypoint with its version and rules; managed rulesets without their self-changing version), Bot Fight Mode, the security level and both names' records; the apply runs only if the readback taken right before it is identical (cmp) to the one the plan was made on, and any difference or delay discards the plan. Nobody else writes to the zone from step 2 to the end of step 6, agreed with the owner before step 2. Step 3 reads the rules back through the same readback instead of the dashboard. Tested against a local mock of the API: identical on an unchanged zone, different on a changed entrypoint or a new record, unchanged by a managed ruleset's version bump. -->

### The ruleset inventory exposes the Cloudflare token in process arguments
**Location:** docs/runbooks/specpulse-hosted.md:489-492,618-623,780-783  
**Severity:** important  
<!-- codex: The curl header expands the privileged Cloudflare bearer token into argv, contradicting the runbook's explicit credential-handling rule, and the start helper similarly expands its CSRF token. Feed sensitive headers and form values through standard input or protected files, disable shell tracing, and fail the inventory check on an HTTP error or unsuccessful API response. -->
<!-- opus: ADDRESSED in d36affd37: every Cloudflare read goes through cf(), which pipes the Authorization header to curl -H @- (printf is a builtin) and fails on a non-2xx answer or success: false (jq -e, pipefail); step 2's record check uses it too. The CSRF token reaches curl from a 0600 file (csrf_token@<file>), in start() and in the hop check. Tested against the mock: a 404, a 403 and a 200 with success false all fail, and the token is in no request line. -->

### The public enrollment check can direct the operator to revoke legitimate customers
**Location:** docs/runbooks/specpulse-hosted.md:382-416,640-648  
**Severity:** important  
<!-- codex: Step 6 sends the operator back to the owner-only check whose failure procedure closes admission and revokes any other user's enrollment, although legitimate customers can now enroll concurrently and the referenced fallback can delete a realm and workspace. Define separate public checks scoped to the controlled account's identity, realm and membership, and never infer unauthorized enrollment from another customer's arrival after publication. -->
<!-- opus: ADDRESSED in b33a28945 and 388b5db38: after the flip, step 6 checks only the controlled test account: its sp-login user by exact email and its google link, its single members row by broker_sub (ready), and its realm's one user with the central link; the returning account keeps its user, row and workspace. Other customers' arrivals are named as evidence of nothing. "Revoking an enrollment that is not the owner's" and the rollback say it applies only before the flip; after it, removing a customer is the owner's decision. -->

### Connector revision annotations do not bind the loaded ingress configuration
**Location:** docs/runbooks/specpulse-hosted.md:449-463, kubernetes/apps/apps/edge/cloudflared.yaml:219-224,257,287-302  
**Severity:** important  
<!-- codex: The revision annotation triggers a rollout, but a new connector can start against an older projection of the static ConfigMap and continue serving those routes after the API object has changed, while its readiness probe still succeeds. Use a content-addressed ConfigMap referenced by the pod template or verify the expected configuration digest before each connector starts, then require both replicas to carry that binding before DNS publication. -->
<!-- opus: ADDRESSED in b5bb19fbf, by verifying what each connector loaded. cloudflared 2026.12.0 does not log its ingress rules at start (read on the live pods' logs), but its metrics listener serves the running configuration at /config (checked on the pinned image with a local config). Step 1 port-forwards to each pod and requires both names, to the tunnel listener, after the config-revision check that the pods are newer than the change. No content-addressed ConfigMap. -->

### The challenge stop condition misses OAuth hops and conflicts with rate-limit verification
**Location:** docs/runbooks/specpulse-hosted.md:527-544,593-612,618-648  
**Severity:** important  
<!-- codex: The explicit cf-mitigated check covers five GET targets, while the start helper discards headers and the browser flows have no per-hop inspection requirement, so a solved challenge can go unnoticed and sampled Security Events can omit it. Inspect the responses across both complete authentication flows using a fresh browser session, correlate Ray IDs without retaining OAuth credentials, and roll back on unexpected challenges or managed-rule interference while allowing the intentional rate-limit blocks. -->
<!-- opus: ADDRESSED in 5d29fbb58: a scripted check starts each intent with a fresh client and follows /login, /auth/start, /auth/go and every Keycloak redirect to Google's authorization URL (not requested), then posts the callback with a made-up state from a fresh client. Every hop prints its status, its URL without the query string, cf-mitigated, cf-ray and server, and no cookie or token; a cf-mitigated on any hop is a STOP. The rate limit's intentional 429s are the only expected refusal (start() prints cf-ray and cf-mitigated too, bebf5713d). No browser devtools step remains. Tested against a mock of the three hosts, a challenged hop included. -->

### The independent-client check can pass because the clients use different Cloudflare locations
**Location:** docs/runbooks/specpulse-hosted.md:630-639, kubernetes/infra/cloudflare/specpulse-zone.tf:123-128  
**Severity:** important  
<!-- codex: The counter includes cf.colo.id, so a successful home-network request during a mobile-network block can demonstrate separate location counters without proving independent IP attribution within one location. Record the Cloudflare location from CF-Ray for both clients, require distinct source addresses at the same location during mitigation, and corroborate the expected 429 and callback 403 with the corresponding edge observations. -->
<!-- opus: ADDRESSED in bebf5713d: start() prints each answer's cf-ray; the check records the colo of the phone's 429 and of the independent client's 200, passes as "a blocked client does not block another client", and says so in the evidence when the colos differ. Same-colo distinct sources are not required. -->

### Cache verification can accept an error response in place of the intended resource
**Location:** docs/runbooks/specpulse-hosted.md:596-611  
**Severity:** important  
<!-- codex: The grep expression requires a colon immediately after HTTP/, so it drops the actual HTTP status line, and the acceptance criteria permit a DYNAMIC error response from a missing stylesheet or broken signup page. Capture the HTTP status separately, require the expected successful response and content type for each target, and require a nonempty verified theme resource before counting the cache check as passed. -->
<!-- opus: ADDRESSED in b83af7384: nocache() captures each GET's status, content type, size and headers separately (curl %{header_json}) and prints ok or FAIL with the reason: 200, the type expected per target (text/html, application/json, text/css), a body, cf-cache-status DYNAMIC or BYPASS, no Age, no cf-mitigated. An empty stylesheet URL is a STOP, and the browser fallback is gone. The targets' types and the stylesheet link were read on the LAN; tested against the mock: clean, cached, empty, no stylesheet, a 404 and a wrong type. -->

### Partial DNS publication has no executable rollback
**Location:** docs/runbooks/specpulse-hosted.md:577-585,650-666  
**Severity:** important  
<!-- codex: The two independent record creates can succeed separately, leaving one public hostname after an apply failure, but step 7 requires two externally reachable 404s and exactly two destroys, which cannot hold in that state. Close and verify both proxy routes first, inventory Cloudflare and OpenTofu state, verify absent names separately, check direct WAN denial for both hosts and allow a reviewed deletion plan containing exactly the records actually created. -->
<!-- opus: ADDRESSED in d519bcf1a: step 7 closes the routes first (the revert rolled out, each existing name 404 through Cloudflare), takes stock of state against Cloudflare (a record the module did not make is a STOP), plans the destroy of exactly the records in state, and checks per name, from the WAN, that its record is gone and the edge answers 403. A step 5 apply that stops partway rolls back the same way. -->

### Retrying a partial settings apply contradicts the initial inventory requirements
**Location:** docs/runbooks/specpulse-hosted.md:477-513  
**Severity:** important  
<!-- codex: A partial apply can leave one or two owned zone entrypoints and fewer than four pending creates, so repeating step 2 encounters its own unconditional stop on any zone entrypoint and its four-create requirement. Separate first application from recovery, reconcile existing entrypoint IDs against state and reviewed rule contents, and permit only the remaining expected operations while publication stays disabled. -->
<!-- opus: ADDRESSED in 75278650b: a recovery path of its own: read state and the readback, reconcile each entrypoint (absent on both sides, or state's id holding exactly the reviewed rule; anything else, a tainted resource included, is a STOP for the owner), then plan and apply only the resources not yet in state, with publication still off, and read all four back. -->

### Saved plans retain sensitive production inputs
**Location:** docs/runbooks/specpulse-hosted.md:434-441,506-510,579-582,659-661  
**Severity:** important  
<!-- codex: The saved OpenTofu plans can contain the shared module's sensitive inputs and prior state in plaintext, and the commands leave predictable files in the checkout after success or failure even though Git ignores them. Use a private temporary directory with restrictive permissions and cleanup on exit as scripts/trueswarm-admin-access.sh does, and prohibit attaching the plan files or unredacted JSON to the PR. -->
<!-- opus: ADDRESSED in 6d1ffd3e8: the three plans go in a umask-077 mktemp directory removed on exit (trap), as scripts/trueswarm-admin-access.sh does, and the runbook says never to attach a plan or its JSON to a PR or an issue. -->

### The new tunnel callback cases are absent from the log-redaction assertions
**Location:** scripts/tests/edge_runtime.py:250-255,671-672,824-866,1331-1348  
**Severity:** nit  
<!-- codex: The fixture destroys the proxy that handled the published callback before inspecting logs, and the final sentinel and failing-callback cases for the two SpecPulse hosts use only the direct listener. Add successful and failing published tunnel requests for both hosts to the log-checking run and assert that their query, Referer, cookies and response sentinels are absent. -->
<!-- opus: ADDRESSED in 779b31564: check_sp_tunnel_logs() runs on whichever proxy publishes both hosts (the flipped variant before the flip, the committed registry after it): answered and failing (echo stopped) sign-in POSTs through the tunnel for both hosts, a code or state in the query, with the Referer, cookie and body sentinels. It asserts no sentinel in that proxy's logs (the whole stage, its other tunnel callbacks included), each request in the access log as plain HTTP with its query redacted, and both hosts in the error log. With the tunnel listener's access log removed, the old checks pass and the new one fails (negative control). -->

## Diff stat

 docs/runbooks/specpulse-hosted.md                  | 297 +++++++++++++++++++--
 kubernetes/apps/apps/edge/cloudflared.yaml         |  12 +-
 kubernetes/apps/apps/edge/proxy/Caddyfile          |  78 +++++-
 kubernetes/edge/dns-records.json                   |  22 +-
 kubernetes/edge/hostnames.yaml                     |  12 +-
 kubernetes/infra/cloudflare/README.md              |  45 +++-
 kubernetes/infra/cloudflare/dns.tf                 |   7 +
 kubernetes/infra/cloudflare/providers.tf           |  11 +-
 kubernetes/infra/cloudflare/specpulse-zone.tf      | 131 +++++++++
 ...26-12-14-specpulse-hosted-phase4-impl-review.md | 104 ++++++++
 scripts/tests/cloudflare_dns_guards.py             | 142 +++++++++-
 scripts/tests/edge_runtime.py                      | 139 +++++++++-
 scripts/tests/test_edge_render.py                  | 176 ++++++++++--
 13 files changed, 1107 insertions(+), 69 deletions(-)