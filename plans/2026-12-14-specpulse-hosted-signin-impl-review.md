# Implementation review — specpulse-hosted-signin (phase 1) — round 1

<!-- codex-impl-review-status: finalized -->

## Findings

### The database wait can fail before making any connection
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:47
**Severity:** blocker
Resolution: ACCEPTED, fixed in 0524c2a1a (`-U identity -d identity`; smoke-tested as uid 1000: exit 3 before, 0 up / 2 down after).

### The init wait can consume the entire Deployment deadline
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:45
**Severity:** important
Resolution: ACCEPTED, fixed in 0524c2a1a (600 s wall-clock deadline; init + startup 1055 s inside progressDeadlineSeconds 1200).

### Internet egress includes a reachable private overlay
**Location:** kubernetes/apps/specpulse-hosted/identity/networkpolicies.yaml:48
**Severity:** important
Resolution: ACCEPTED, fixed in 6ce07b128 (100.64/10 and the dsh special-purpose set excluded).

### The bootstrap Secret enters the existing Velero backup chain
**Location:** kubernetes/apps/specpulse-hosted/identity/specpulse-hosted-install.sops.yaml:6
**Severity:** important
Resolution: ACCEPTED, fixed in 8b707be2b (namespace excluded from both Velero schedules until the phase 2.5 matched backup).

### Keycloak readiness does not establish database availability
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:82
**Severity:** important
Resolution: ACCEPTED, fixed in 0524c2a1a (KC_METRICS_ENABLED; 9000 still unexposed). The interruption test is part of the rollout verification.

### The CNPG operator assumptions are stale
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:3
**Severity:** important
Resolution: ACCEPTED, fixed in 6f95c1714 (live operator 1.30.1; comments corrected). The fresh-bootstrap verification is the rollout's.

### The new alerts direct responders to the wrong database
**Location:** kubernetes/apps/infrastructure/monitoring/ha-rules.yaml:138
**Severity:** important
Resolution: ACCEPTED, fixed in ca7131ad4 (descriptions templated; expectations updated).

### A vanished database instance can escape the new coverage
**Location:** kubernetes/apps/infrastructure/monitoring/ha-rules.yaml:127
**Severity:** important
Resolution: ACCEPTED, fixed in ca7131ad4 (SpIdentityPostgresPodCountLow, absence handled, promtool cases).

### The promised lost-slot recovery procedure is missing
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:11
**Severity:** important
Resolution: ACCEPTED, fixed in 0d9b4c76b (docs/runbooks/specpulse-hosted.md).

### Dependency automation does not preserve the intended upgrade policy
**Location:** 60971ebe3
**Severity:** important
Resolution: ACCEPTED, fixed in 0524c2a1a (tag + digest) and 7bce953d3 (manager path, no automerge, own group).

### Manifest discovery does not test the identity layer's security contract
**Location:** scripts/tests/test_manifest_paths.py:120
**Severity:** nit
Resolution: ACCEPTED, fixed in c19b7bcbb (test_specpulse_hosted_identity.py, run in manifests.yaml). The CEL cases are not exercised (no evaluator); the test guards the expression's form.

### The WAL sizing comment promises a hard bound PostgreSQL does not provide
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:34
**Severity:** nit
Resolution: ACCEPTED, fixed in 6f95c1714 (worded as an estimate).

## Diff stat

 kubernetes/apps/clusters/ai/specpulse-hosted.yaml  |  33 +++++
 .../monitoring/cnpg-replication-rules.test.yaml    |  25 ++++
 .../monitoring/cnpg-replication-rules.yaml         |   4 +-
 .../infrastructure/monitoring/ha-rules.test.yaml   |  45 +++++++
 .../apps/infrastructure/monitoring/ha-rules.yaml   |   8 +-
 .../app}/specpulse-hosted-google.sops.yaml         |   0
 .../apps/specpulse-hosted/identity/cnpg.yaml       |  75 +++++++++++
 .../apps/specpulse-hosted/identity/keycloak.yaml   | 139 +++++++++++++++++++++
 .../specpulse-hosted/identity/kustomization.yaml   |  11 ++
 .../apps/specpulse-hosted/identity/namespace.yaml  |  14 +++
 .../specpulse-hosted/identity/networkpolicies.yaml | 132 +++++++++++++++++++
 .../identity/specpulse-hosted-install.sops.yaml    |  30 +++++
 scripts/tests/test_manifest_paths.py               |   3 +
 13 files changed, 515 insertions(+), 4 deletions(-)