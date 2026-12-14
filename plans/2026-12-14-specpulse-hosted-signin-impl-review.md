# Implementation review — specpulse-hosted-signin (phase 1) — round 1

<!-- codex-impl-review-status: pending -->

## Summary

- The implementation follows Phase 1 closely. The dedicated database, Flux dependency, prune protections, strict hostname, Secret references and isolation boundaries match the plan. The Google Secret move introduces no Phase 2 reconciliation.
- One bootstrap blocker needs fixing. The PostgreSQL readiness client depends on a local account for UID 1000 that the Alpine image lacks. The init wait also exceeds its documented worst-case budget.
- The Flux `exists` expression correctly rejects an empty condition list. Both declared Keycloak containers satisfy restricted Pod Security. The generated CNPG pods still need verification against the actual operator version, which the repository records as newer than the plan assumes.
- Ordinary pods have no ingress grant to Keycloak. The Internet egress definition nevertheless leaves a previously demonstrated path to the estate's private Tailscale network, and existing Velero schedules will capture the bootstrap credentials.
- All nine real-checkout manifest discovery tests passed. The non-secret YAML parsed and the whitespace check passed. The promtool fixtures were reviewed statically. Promtool execution, live admission, connectivity, switchover and restart verification remain outstanding. Secret review was limited to plaintext structure and metadata.

## Findings

### The database wait can fail before making any connection
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:47
**Severity:** blocker
<!-- codex: The init container runs as UID 1000, bypasses the PostgreSQL image entrypoint and supplies neither PGUSER nor -U. The Alpine image's postgres account is UID 70, so libpq cannot resolve the default username for UID 1000 and pg_isready can return 3 indefinitely even against a healthy database. Pass -U identity -d identity explicitly and smoke-test the exact pinned image under UID 1000 without mounting credentials. -->

### The init wait can consume the entire Deployment deadline
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:45
**Severity:** important
<!-- codex: Each of the 300 iterations permits a two-second connection attempt followed by a two-second sleep, giving approximately 1,200 seconds before DNS overhead and another 450 seconds of startup probes, against progressDeadlineSeconds 1200. Enforce a 600-second wall-clock limit around the retry loop, account for kubelet retries after init failure, and test a blackholed database as well as an immediately refused connection. -->

### Internet egress includes a reachable private overlay
**Location:** kubernetes/apps/specpulse-hosted/identity/networkpolicies.yaml:48
**Severity:** important
<!-- codex: This faithfully implements D6, but kubernetes/apps/apps/dsh/networkpolicy.yaml:119-126 records that 100.64.0.1:443 answered from a pod and identifies the estate's Tailscale subnet router as a private-network path. Exclude 100.64.0.0/10 here and in the subsequent app policy, adopt the estate's other special-purpose exclusions, and verify denial alongside a successful public HTTPS control. -->

### The bootstrap Secret enters the existing Velero backup chain
**Location:** kubernetes/apps/specpulse-hosted/identity/specpulse-hosted-install.sops.yaml:6
**Severity:** important
<!-- codex: Both Velero schedules include this namespace (kubernetes/apps/backup/velero/helmrelease.yaml:221-256), so the applied bootstrap Secret and CNPG-generated credentials enter API-object backups without their Git SOPS protection. Establish an explicit backup policy before activation, either excluding the sensitive objects or namespace from both schedules until the matched backup mechanism exists, or verifying and documenting equivalent protection of the existing copies. -->

### Keycloak readiness does not establish database availability
**Location:** kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:82
**Severity:** important
<!-- codex: Keycloak's database connection-pool health check requires metrics to be enabled, and this Deployment enables only health endpoints, so /health/ready alone cannot establish database recovery after a switchover. Enable KC_METRICS_ENABLED while keeping 9000 private, then exercise a database interruption and confirm readiness recovers together with a database-backed Keycloak operation. -->

### The CNPG operator assumptions are stale
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:3
**Severity:** important
<!-- codex: The manifest and D2 identify CNPG 1.24.x, whereas docs/runbooks/talos-upgrade.md:246 records the live operator as 1.30.1, chart 0.29.1. Correct the version assumptions and verify a fresh restricted-namespace bootstrap against the installed operator, covering initdb and join pod labels and security contexts, API access through the Cilium policy, replication on 5432, operator access on 8000 and both exporter scrapes. -->

### The new alerts direct responders to the wrong database
**Location:** kubernetes/apps/infrastructure/monitoring/ha-rules.yaml:138
**Severity:** important
<!-- codex: PostgresMetricsMissing still directs responders to databases/infra-pg-metrics, and PostgresMetricsTargetDown at line 152 still names infra-pg even when the failing job belongs to SpecPulse. Use the actual namespace and pod or job labels, remove the obsolete strive-pg diagnosis, and update the new and existing promtool expectations instead of preserving the incorrect messages. -->

### A vanished database instance can escape the new coverage
**Location:** kubernetes/apps/infrastructure/monitoring/ha-rules.yaml:127
**Severity:** important
<!-- codex: PostgresMetricsMissing starts from Ready pods and PostgresMetricsTargetDown needs an existing target, while CNPGClusterHasNoStreamingReplica requires metrics from more than one instance and InfraPostgresPodCountLow covers only infra-pg. Add a separate expected-two-instance readiness check for sp-identity-pg that handles complete absence, with promtool cases for one surviving instance, zero instances and recovery. -->

### The promised lost-slot recovery procedure is missing
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:11
**Severity:** important
<!-- codex: D2 deliberately excludes this cluster from automated re-cloning, but the referenced manual procedure in docs/runbooks/infra-pg.md names the databases namespace and infra-pg PVCs throughout. Add or link a SpecPulse-specific procedure that identifies the current primary and failed standby, protects the primary, accounts for retained QNAP volumes and verifies streaming after recovery. -->

### Dependency automation does not preserve the intended upgrade policy
**Location:** 60971ebe3
**Severity:** important
<!-- codex: Renovate scans the tagless Keycloak digest, a pattern with documented unintended upgrades in renovate.json, while its CNPG imageName manager only scans kubernetes/apps/databases and therefore misses the new server entirely. Give Keycloak a version tag alongside the digest and a path-scoped manual upgrade hold consistent with the plan's backup requirement, and explicitly track the new CNPG operand under its own PostgreSQL 17 update policy. -->

### Manifest discovery does not test the identity layer's security contract
**Location:** scripts/tests/test_manifest_paths.py:120
**Severity:** nit
<!-- codex: The allowlist addition correctly exercises discovery, but those tests would still pass if the identity Kustomization admitted the Google Secret, lost a prune protection, exposed 9000 or changed the CNPG selectors. Add a focused manifest test for Phase 1 resource membership, Secret references, restricted container settings, policy selectors and the Flux readiness expression, including absent, empty, False and True conditions. -->

### The WAL sizing comment promises a hard bound PostgreSQL does not provide
**Location:** kubernetes/apps/specpulse-hosted/identity/cnpg.yaml:34
**Severity:** nit
<!-- codex: max_wal_size is a soft checkpoint target and max_slot_wal_keep_size is enforced at checkpoints, so their sum does not bound pg_wal to approximately 2 GB during delayed checkpoints or sustained write bursts. Describe the figure as a sizing estimate and retain the volume alert as the operational safeguard. -->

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