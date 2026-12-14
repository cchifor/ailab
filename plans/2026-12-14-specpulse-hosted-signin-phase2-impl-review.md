# Implementation review — specpulse-hosted-signin phase 2 — round 1

<!-- codex-impl-review-status: pending -->

## Summary

- **One merge blocker.** The repository's existing Flux Job annotation guard fails on `install-r1`. I reproduced the failure with `python -B scripts/pin-image-digests.py --check-job-force-annotations`.
- The role commands, pinned digest, projected secret sets, UID/GID, writable paths, probes and resources match the supplied upstream stack and plan. Upstream serializes concurrent registry initialization with a file lock. The SOPS metadata matches `.sops.yaml`. The encrypted policy contents and key generation cannot be verified from ciphertext.
- The Flux dependency chain and current network grants look correct. The 443-only Internet egress and deferred provisioning alert follow the operator decisions. Retirement commit `0ed791e08` is isolated to `keycloak.yaml` and must remain a separate post-install change.
- The recovery procedure needs correction, and the rollout lacks several explicit acceptance checks. The private console login, forwarded-header behavior, fresh-volume startup and populated-volume remount remain unverified live.
- All 34 selected read-only unit tests passed, including the negative fixtures. Several security regressions still escape those tests. Local `kubectl kustomize` failed during path resolution with `Access is denied`, so rendered output was not independently verified.

## Findings

### Install Job fails the repository-wide immutable-field guard
**Location:** kubernetes/apps/specpulse-hosted/install/job.yaml:11  
**Severity:** blocker  
<!-- codex: The required guard at .gitea/workflows/manifests.yaml:81-82 exits 1 because install-r1 lacks kustomize.toolkit.fluxcd.io/force: "enabled". Add the annotation under Job metadata and retain the numbered rerun convention. An unchanged completed Job should reconcile without rerunning, while an immutable template change requires replacement. -->

### Offline administrator recovery runs against a live Keycloak server
**Location:** docs/runbooks/specpulse-hosted.md:64-77  
**Severity:** important  
<!-- codex: Keycloak's bootstrap-admin recovery requires all Keycloak nodes to be stopped, but the primary procedure executes it inside the running server and treats stopping that server as a memory fallback. Make the isolated one-off pod the primary procedure, preserve the pinned image, database configuration and restricted security context, prevent Flux from undoing maintenance scale-downs, and explicitly restart Keycloak before console login. -->

### Empty-database bootstrap needs an explicit first-start gate
**Location:** docs/runbooks/specpulse-hosted.md:24-34  
**Severity:** important  
<!-- codex: If Flux starts Keycloak from retired Git against a fresh database before the revert lands, Keycloak can initialize master without sp-install and reintroducing bootstrap environment variables afterward will not create it. Require the reverted manifest to be reconciled before the first database initialization, document recovery for an already-initialized master, and keep this empty rebuild separate from any retained populated control or customer volumes. -->

### The documented Job suffix bump breaks the new tests
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:109,141,154,181,217  
**Severity:** important  
<!-- codex: Five lookups hardcode install-r1, so the documented rename to install-r2 fails CI even when the new Job is otherwise identical. Discover exactly one installer Job in the install layer, validate its name against a numbered pattern, and use that object throughout the tests. -->

### Secret changes can leave running processes on stale configuration
**Location:** docs/runbooks/specpulse-hosted.md:18-20  
**Severity:** important  
<!-- codex: The runbook substitutes a manual rollout restart for D5's same-commit pod-template annotation bump, and the Deployment has no such annotation at app/deployment.yaml:24-29. Add a nonsecret revision annotation and require it to change alongside policy or Google credential edits so Flux applies the restart even if the manual step is missed. -->

### Job completion and pod readiness do not prove bootstrap retirement
**Location:** docs/runbooks/specpulse-hosted.md:32-34  
**Severity:** important  
<!-- codex: Upstream hosted/__main__.py:46-59 accepts a 401 for sp-install and then verifies the worker grant, so a mismatched installer credential after a partial installation could leave the bootstrap client present despite Job success. Before applying retirement, independently verify sp-install is absent, sp-provision holds create-realm, and sp-login has the expected broker, client and exact callback, then verify absence again after Keycloak restarts. -->

### Admin hostname is incorrectly described as an access restriction
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:80-83  
**Severity:** important  
<!-- codex: KC_HOSTNAME_ADMIN controls generated administration URLs, while the install and app policies admit their pods to the entire 8080 listener, including master and the administrative REST API. Correct the comment and runbook to describe that boundary, and record a complete port-forward browser login with the public authority unavailable before accepting this console configuration. -->

### Phase 2 verification omits the forwarded-header and storage checks
**Location:** docs/runbooks/specpulse-hosted.md:7-13  
**Severity:** important  
<!-- codex: The upstream clients construct requests without forwarded headers, but neither the runbook nor the new tests establish D4's required live result or the remount guarantees of OnRootMismatch. Add a rollout checklist covering unchanged issuer and redirect URIs under the planned forged-header check, simultaneous fresh registry startup, controlled rescheduling, persisted data and owner-only workspace credential modes after remount. -->

### Egress tests allow additional network grants and arbitrary Internet ports
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:113-126  
**Severity:** important  
<!-- codex: The test inspects ipBlocks in two named policies and never checks their ports or other additive policies, so changing Internet egress to all ports or adding a separate broad NetworkPolicy or Cilium grant passes. Collect all applicable egress grants across layers, assert the exact DNS, identity and Internet destinations and protocols for each role, and add negative fixtures for extra grants, missing exclusions and non-443 Internet access. -->

### Secret tests validate filenames without validating their sources
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:80-86,140-168  
**Severity:** important  
<!-- codex: mounted_files compares only destination paths, so mapping the provision key to web's root path, swapping the Google keys, or mounting an additional credential volume elsewhere can escape the current fixtures. Assert exact Secret-name, key and destination mappings across every container and init container, reject unintended mounts and secret-valued environment references, and exercise those mutations in negative fixtures. -->

### Flux chain test permits the install and app paths to be exchanged
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:223-231  
**Severity:** important  
<!-- codex: The prefix assertion and the separate manifest-path set test both pass if the install and app paths are swapped, which can start the app before the installer and block the dependency chain. Assert each Kustomization's exact path and required workload membership, with a swapped-path negative fixture. -->

### Google Secret lacks prune protection
**Location:** kubernetes/apps/specpulse-hosted/app/kustomization.yaml:6  
**Severity:** nit  
<!-- codex: The newly reconciled specpulse-hosted-google Secret has no prune-disabled annotation, unlike the install and generated-key Secrets, so removing its resource entry lets Flux delete it. D3 explicitly names only the latter two Secrets for retention, but the broader requested secret-retention check would require protecting Google too and adding it to the test. -->

### Flux timeout budgets leave little room for controller reporting
**Location:** kubernetes/apps/clusters/ai/specpulse-hosted.yaml:45,68  
**Severity:** nit  
<!-- codex: The install timeout equals the Job's 900-second active deadline, and the app Deployment retains Kubernetes' default 600-second progress deadline despite a 15-minute Flux budget for provisioning and startup. Give Flux time to observe the Job's terminal condition and explicitly align the Deployment progress deadline with the intended cold-start budget. -->

### Monitoring guidance overstates the worker's retry frequency
**Location:** docs/runbooks/specpulse-hosted.md:81-85,106  
**Severity:** nit  
<!-- codex: Upstream hosted/provision.py:265-268 defers a failed enrollment for 30 seconds, while the two-second sleep applies to the outer exception loop, and migrations/identity/0001_identity.sql:14 also permits disabled memberships. Correct the expected log cadence and healthy stage interpretation before using them to set the deferred alert thresholds. -->

### NetworkPolicy comment gives the wrong route for web token exchange
**Location:** kubernetes/apps/specpulse-hosted/app/networkpolicies.yaml:49-50  
**Severity:** nit  
<!-- codex: Upstream hosted/oidc.py:73-74,99-102 builds web token requests from the public authority, while the installer and provisioner use http://identity:8080. Correct the comment so the phase 3 operator knows web still needs the trusted HTTPS authority route. -->

## Diff stat

 .gitea/workflows/manifests.yaml                    |   7 +-
 docs/runbooks/specpulse-hosted.md                  | 101 +++++++++
 kubernetes/apps/clusters/ai/specpulse-hosted.yaml  |  47 +++++
 .../apps/specpulse-hosted/app/deployment.yaml      | 150 +++++++++++++
 .../apps/specpulse-hosted/app/kustomization.yaml   |  10 +
 .../apps/specpulse-hosted/app/networkpolicies.yaml |  67 ++++++
 kubernetes/apps/specpulse-hosted/app/pvc.yaml      |  33 +++
 kubernetes/apps/specpulse-hosted/app/service.yaml  |  14 ++
 .../apps/specpulse-hosted/identity/keycloak.yaml   |  16 +-
 kubernetes/apps/specpulse-hosted/install/job.yaml  |  79 +++++++
 .../specpulse-hosted/install/kustomization.yaml    |   8 +
 .../specpulse-hosted/install/networkpolicies.yaml  |  46 ++++
 .../install/specpulse-hosted-keys.sops.yaml        |  33 +++
 renovate.json                                      |   6 +
 scripts/tests/test_manifest_paths.py               |   3 +
 scripts/tests/test_specpulse_hosted_identity.py    |   3 +-
 scripts/tests/test_specpulse_hosted_phase2.py      | 235 +++++++++++++++++++++
 17 files changed, 845 insertions(+), 13 deletions(-)