# Implementation review — specpulse-hosted-signin phase 2 — round 1

<!-- codex-impl-review-status: finalized -->

## Findings

### Install Job fails the repository-wide immutable-field guard
**Location:** kubernetes/apps/specpulse-hosted/install/job.yaml:11  
**Severity:** blocker  

### Offline administrator recovery runs against a live Keycloak server
**Location:** docs/runbooks/specpulse-hosted.md:64-77  
**Severity:** important  

### Empty-database bootstrap needs an explicit first-start gate
**Location:** docs/runbooks/specpulse-hosted.md:24-34  
**Severity:** important  

### The documented Job suffix bump breaks the new tests
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:109,141,154,181,217  
**Severity:** important  

### Secret changes can leave running processes on stale configuration
**Location:** docs/runbooks/specpulse-hosted.md:18-20  
**Severity:** important  

### Job completion and pod readiness do not prove bootstrap retirement
**Location:** docs/runbooks/specpulse-hosted.md:32-34  
**Severity:** important  

### Admin hostname is incorrectly described as an access restriction
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:80-83  
**Severity:** important  

### Phase 2 verification omits the forwarded-header and storage checks
**Location:** docs/runbooks/specpulse-hosted.md:7-13  
**Severity:** important  

### Egress tests allow additional network grants and arbitrary Internet ports
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:113-126  
**Severity:** important  

### Secret tests validate filenames without validating their sources
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:80-86,140-168  
**Severity:** important  

### Flux chain test permits the install and app paths to be exchanged
**Location:** scripts/tests/test_specpulse_hosted_phase2.py:223-231  
**Severity:** important  

### Google Secret lacks prune protection
**Location:** kubernetes/apps/specpulse-hosted/app/kustomization.yaml:6  
**Severity:** nit  

### Flux timeout budgets leave little room for controller reporting
**Location:** kubernetes/apps/clusters/ai/specpulse-hosted.yaml:45,68  
**Severity:** nit  

### Monitoring guidance overstates the worker's retry frequency
**Location:** docs/runbooks/specpulse-hosted.md:81-85,106  
**Severity:** nit  

### NetworkPolicy comment gives the wrong route for web token exchange
**Location:** kubernetes/apps/specpulse-hosted/app/networkpolicies.yaml:49-50  
**Severity:** nit  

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