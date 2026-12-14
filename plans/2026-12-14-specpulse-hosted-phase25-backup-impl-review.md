# Implementation review — specpulse-hosted-phase25-backup — round 2

<!-- codex-impl-review-status: pending -->

## Summary

- **Request changes before the first live backup.** The fixes substantially improve the implementation, but several round-1 blockers remain open. The drill's authorization check targets the wrong Kubernetes resource, the capture lacks a CNPG Cluster watch, and configuration recovery can silently omit required Secrets.
- The installed tooling package, exclusive namespace creation, UID-preconditioned namespace deletion, fresh Drive source, ordered release gates, effective mount checks, chained-link validation and producer-side integrity checks are substantial improvements.
- Additional failure paths affect key custody, generation integrity, workstation permissions, outage enforcement and off-site completion. The disaster-recovery instructions still depend on resources surviving the disaster.
- All 44 read-only unit and policy tests I ran passed. Additional local fixtures reproduced acceptance of an unrecorded CNPG pod, an incomplete installer Job with no remaining pod, a missing SOPS record and an unrelated rename in a stop diff. I did not run Docker or contact a cluster or network service.
- Scope remains appropriate for phase 2.5. The nightly backup, edge infrastructure and scheduling remain untouched. The separate off-site commit is present, although the requested PR separation cannot be established from this diff.

## Findings

### The authorization check asks about a named pod instead of the exec subresource

**Location:** scripts/specpulse_backup/cli.py:628-640, scripts/tests/kubectl_stub.py:52-53  
**Severity:** blocker  
<!-- codex: `kubectl auth can-i create pods/exec` parses `exec` as a resource name, so the positive check asks for permission to create pods and the negative check cannot establish that live exec is forbidden. Use `auth can-i create pods --subresource=exec` or explicit SelfSubjectAccessReviews, validate the command outcomes, and make the stub reject incorrect resource, subresource and verb combinations. -->

### Cluster and pod identity checks do not cover the writable operations

**Location:** scripts/specpulse_backup/cli.py:79-89, scripts/specpulse_backup/cli.py:509-543, scripts/specpulse_backup/cli.py:567-581, scripts/specpulse_backup/cli.py:687-713, scripts/specpulse_backup/cli.py:732-782  
**Severity:** blocker  
<!-- codex: round-2: The committed cluster UID is a useful independent identity anchor and I agree a second CA pin is unnecessary, but kubectl also accepts kubeconfigs with TLS verification disabled, and the drill never records or checks its pod UID before sending plaintext to the name `drill`. Reject insecure or non-HTTPS kubeconfig settings before contacting the API, create and record the run-owned pod exclusively, and verify its UID, namespace identity and run annotation before writable execs and credential renewal. -->

### Enforcing Cilium policy does not prove isolation

**Location:** scripts/specpulse_backup/cli.py:464-479, scripts/specpulse_backup/cli.py:548-564  
**Severity:** blocker  
<!-- codex: Both Cilium directions can be enforcing while additive rules still allow traffic, and a loopback connection does not establish that the external probe targets are reachable or that a timeout was caused by policy. Check the actual endpoint's identity and effective allowed traffic, reject a failed probe exec, establish positive controls for the selected targets, and return INCONCLUSIVE whenever the evidence cannot establish denial. -->

### Capture and drill can silently omit required SOPS Secrets

**Location:** scripts/specpulse-backup.sh:139-142, scripts/specpulse-backup.sh:193-209, scripts/specpulse_backup/cli.py:379-383, scripts/specpulse_backup/cli.py:662-669  
**Severity:** blocker  
<!-- codex: Bash does not propagate the exit status of either process substitution to its surrounding loop, and neither manifest construction nor `drill-sops` requires the exact three records, so failure resolving Google after keys and install can produce a set whose drill passes without recovering Google. Check both producers' statuses explicitly, require exactly keys/install/google with valid blobs and commits matching the verified stopped revisions, and test missing, truncated and mismatched records through the wrapper. -->

### The owner digest does not bind the manifest actually consumed

**Location:** scripts/specpulse-backup.sh:177-189, scripts/specpulse_backup/cli.py:482-516, scripts/specpulse_backup/cli.py:643-650  
**Severity:** blocker  
<!-- codex: The wrapper hashes `manifest.age` once and subsequently reopens it twice by pathname, allowing a replacement encrypted to the public recipient to supply arbitrary images, artifact records or SOPS revisions after the owner's digest check. Retain one immutable verified ciphertext input for both decryptions, validate its complete schema before using any field, and test replacement between the initial hash, drill creation and data-client ingestion. -->

### Pass-two integrity failures are detected after the restore has consumed the bytes

**Location:** scripts/specpulse-backup.sh:212-219, scripts/specpulse_backup/stream.py:59-81  
**Severity:** blocker  
<!-- codex: `feed_stream` forwards the second decryption directly into tar or pg_restore and compares its digest only afterwards, so changed ciphertext can cause unvalidated archive members or SQL to be processed before the failure is reported. Bind both passes to the same immutable verified object, propagate stdin close failures, and exercise object replacement between passes with an assertion that the changed content never reaches the consumer. -->

### The CNPG primary still has no continuous watch

**Location:** scripts/specpulse_backup/kube.py:43-48, scripts/specpulse_backup/cli.py:326-337, scripts/specpulse_backup/cli.py:364-374, scripts/specpulse_backup/lib.py:231-256  
**Severity:** blocker  
<!-- codex: The collected Cluster resourceVersion is unused and only pods are watched, so a change of targetPrimary or a failover and failback between samples can escape detection when the pod role labels never reflect the intermediate state. Watch the actual CNPG Cluster from its recorded resourceVersion alongside the pod watch, validate its UID and both primary fields continuously through the final sample, and test transitions with unchanged pod labels. -->

### Quiescence still accepts unverified database pods and incomplete installation

**Location:** scripts/specpulse_backup/kube.py:17-46, scripts/specpulse_backup/cli.py:159-164, scripts/specpulse_backup/lib.py:173-203  
**Severity:** blocker  
<!-- codex: A previously unseen PostgreSQL pod passes through `in (None, uid)` with a matching owner name and label, owner UIDs are discarded, and the installer completion check disappears entirely when its pod is absent. Require the actual Cluster and Job controller UIDs, recorded instance UIDs, a true Job Complete condition independently of pod presence, and fail closed on missing or ambiguous primary evidence. -->

### Claim and attachment evidence is incomplete

**Location:** scripts/specpulse_backup/kube.py:28-42, scripts/specpulse_backup/lib.py:165-169, scripts/specpulse_backup/lib.py:204-215  
**Severity:** blocker  
<!-- codex: A PVC with a populated volumeName can pass without being Bound, and an attachment on the expected node passes even when `status.attached` is false or deletion is pending. Record and compare PVC and PV UIDs and binding state, require successful non-terminating attachments for both volumes during capture, and add fixtures for stale bindings and pending or failed attaches. -->

### Copy-pod creation and cleanup can affect another run

**Location:** scripts/specpulse_backup/cli.py:312-340, scripts/specpulse_backup/cli.py:377-401, scripts/specpulse_backup/templates/copy-pod.yaml:54-65  
**Severity:** blocker  
<!-- codex: The multi-resource `apply` can adopt an existing named pod, the admitted UID comes from a later GET, and failure applying the NetworkPolicy after creating the pod leaves `copy_applied` false, while cleanup deletes by name without a UID precondition. Establish deny policy first, create the pod exclusively and persist its returned UID immediately, verify the watch event against that UID, and keep the lock through UID-preconditioned cleanup and confirmed claim release. -->

### The workstation's owner-only state is inaccessible to the tooling UID

**Location:** scripts/specpulse-backup-lib.sh:19-35, scripts/specpulse-backup.sh:28-31, scripts/specpulse-backup.sh:44-49, scripts/specpulse-backup.sh:167-172  
**Severity:** blocker  
<!-- codex: The host creates mode-0700 directories owned by the operator while every tooling and rclone container runs as UID 10001, which prevents access on ordinary Linux and WSL bind mounts when the host UID differs and can also prevent reading mode-0600 kubeconfig or SOPS key files. Use a compatible workstation UID or an equally restrictive access arrangement, verify access from each actual container role before the outage, and test with a host UID other than 10001. -->

### Off-site success is unrelated to the requested generation

**Location:** scripts/specpulse_backup/cli.py:404-419, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:55-84  
**Severity:** blocker  
<!-- codex: The requested stamp appears only in the Job name, while the leg skips incomplete generations and succeeds whenever some other complete generation clears the floor, allowing `PASS offsite-leg` for a missing or skipped current backup. Pass the requested stamp into this Job, require its exact objects and marker to be present at the destination before success, and test a missing current generation alongside an older valid one. -->

### The frozen off-site listing can still certify an incomplete set

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:43-44, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:58-80  
**Severity:** blocker  
<!-- codex: Both `rclone lsf | sort` pipelines hide listing failures without pipefail, whitespace parsing can mistake a differently named object for a required artifact, and the one-way size check plus subset comparison misses same-size replacements and additions to a frozen generation. Check each listing command independently, parse exact object names and lengths without whitespace ambiguity, compare the complete frozen generation and destination against stable content evidence, and test partial listings, same-size substitutions and concurrent changes before marker publication. -->

### Disaster recovery assumes the installer Job survived

**Location:** docs/runbooks/specpulse-hosted.md:306-335, kubernetes/apps/specpulse-hosted/install/job.yaml:6-17  
**Severity:** blocker  
<!-- codex: Keeping the recorded Job name does not prevent Flux from creating it after namespace or cluster loss, and the runbook assumes a surviving Complete Job and committed cluster UID despite the plan's NAS-loss scenario. Document a reviewed recovery configuration that actually excludes the installer and gates all writers before reconciliation, establishes a trusted replacement-cluster identity when necessary, restores the matched images and configuration, and provides executable restore and verification commands for fresh live targets. -->

### Clipboard cleanup still fails on early exits and interrupted uploads

**Location:** scripts/specpulse-backup.sh:52-78, scripts/specpulse-backup.sh:107-119, scripts/specpulse-backup.sh:143-160, scripts/specpulse-backup.sh:177-183  
**Severity:** blocker  
<!-- codex: Drill state or digest failures occur before the cleanup trap, upload keeps its credentials on the clipboard throughout rclone and skips clearing on failure, and `clip_is_empty` can report success when the clipboard reader failed. Install cleanup before any credential-bearing validation, ingest and verify clearing immediately for every role including keygen, distinguish an unreadable clipboard from an empty one, and cover cancellation, malformed input, ingestion failure and cleanup failure. -->

### Baseline evidence can come from an incomplete or rolling stack

**Location:** scripts/specpulse_backup/cli.py:128-167, scripts/specpulse_backup/cli.py:317-325  
**Severity:** important  
<!-- codex: The baseline requires one web and one Keycloak image but does not require the provision container, running and Ready states, matching live configuration annotations or a settled rollout, and it clears the existing outage clock whenever these partial checks pass. Require the complete ready stack with owner-bound pods, matching desired and running revisions and valid digest references, and prevent an active run from being silently superseded. -->

### The stop diff ignores changes outside the layer directory and some changes inside it

**Location:** scripts/specpulse-backup.sh:125-132, scripts/specpulse_backup/lib.py:87-130  
**Severity:** important  
<!-- codex: The path-limited diff omits changes to the Flux Kustomizations and other files, and `_diff_changes` ignores rename-only, mode-only and binary changes, so a valid replica edit accompanied by unrelated changes can pass. Verify the complete changed-path and change-type set for each stop against the recorded baseline and validate the intended Deployment changes structurally, including regression cases for renames and Flux edits. -->

### The outage deadline still permits blocking beyond the reserve

**Location:** scripts/specpulse_backup/capture.py:45-62, scripts/specpulse_backup/cli.py:217-235, scripts/specpulse_backup/cli.py:308-385, scripts/specpulse_backup/kube.py:64-100  
**Severity:** important  
<!-- codex: A writable select result does not guarantee that a blocking 65536-byte pipe write will complete, and snapshot calls, repeated PostgreSQL queries, watch barriers and cleanup reuse independent timeouts that can exceed the remaining outage allowance. Use nonblocking writes and one remaining-deadline calculation for every operation, enforce the clock in preflight too, and test a stalled encoder and several consecutive slow execs against the cleanup reserve. -->

### Unsupported archive metadata is discovered too late or silently lost

**Location:** scripts/specpulse_backup/inventory.py:23-46, scripts/specpulse_backup/podjob.py:22-30, scripts/specpulse_backup/cli.py:341-365, scripts/specpulse_backup/lib.py:294-298  
**Severity:** important  
<!-- codex: Capture accepts non-database hard links that GNU tar can encode as hard-link members even though the drill rejects every such member, while ACL and xattr preservation is never independently checked and the final metadata audit covers only the roots. Reject unsupported metadata before publication or deliberately encode supported hard-linked content, verify the relevant metadata survives extraction, and repeat the source ownership and mode comparison for app-owned entries. -->

### Storage preflight misinterprets Kubernetes quantities

**Location:** scripts/specpulse_backup/cli.py:516-533, scripts/specpulse_backup/templates/drill-pod.yaml:50-65, scripts/specpulse_backup/templates/drill-pod.yaml:126-133  
**Severity:** important  
<!-- codex: Removing non-digits from `ephemeral-storage` treats a value expressed in Ki or Gi as bytes, which can reject a feasible disk-backed drill, and sizing PostgreSQL from six times a compressed dump provides no reliable bound on the restored database, indexes and WAL. Parse Kubernetes quantities correctly, preflight the complete pod's memory and storage requirements against feasible nodes, and cover realistic Ki/Gi values and highly compressible dumps. -->

### Credential renewal does not cover long-running stages

**Location:** scripts/specpulse-backup.sh:83-94, scripts/specpulse-backup.sh:187-221, scripts/specpulse_backup/cli.py:732-782  
**Severity:** important  
<!-- codex: One ten-minute token covers both passes of each artifact and another covers the entire verification and readiness sequence, whose individual verification calls can already consume ten minutes, while renewed credentials never repeat the authorization proof. Renew before expiry at safe command boundaries, revalidate scope for each issued credential, and exercise a slow transfer followed by verification and readiness polling with an expiring token. -->

### Concurrent drills and rehearsals can destroy each other's containers

**Location:** scripts/specpulse-backup.sh:25-26, scripts/specpulse-backup.sh:71-94, scripts/specpulse-backup.sh:182-183, scripts/specpulse-backup.sh:222, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:382-411  
**Severity:** important  
<!-- codex: Every drill and the rehearsal use the same fixed Docker names and forcibly remove existing containers before namespace ownership is established, so a second invocation can kill an active decryptor or redirect another run's subsequent docker exec calls. Use exclusive run ownership with unique names and recorded container IDs, refuse concurrent runs, and remove only containers belonging to the recorded run. -->

### Keycloak readiness omits the database health check

**Location:** scripts/specpulse_backup/templates/drill-pod.yaml:80-90, scripts/specpulse_backup/cli.py:763-782, kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:86-89  
**Severity:** important  
<!-- codex: The drill omits `KC_METRICS_ENABLED=true`, which the production manifest explicitly requires for the database connection-pool readiness check, and the final app verdict accepts PASS bytes even if the exec returned nonzero. Match the production readiness settings, require successful verdict transport, and test lost database connectivity and a failed exec carrying otherwise valid output. -->

### PostgreSQL evidence checks the broker alias without establishing its provider

**Location:** scripts/specpulse_backup/cli.py:244-250, scripts/specpulse_backup/lib.py:364-383, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:139-149  
**Severity:** important  
<!-- codex: The required Google broker is identified solely by the `google` alias and enabled flag, so another provider under that alias passes, and the synthetic schema cannot exercise this distinction. Capture and check the actual provider identifier as well as the alias and enabled state, and validate the client and broker queries against a representative Keycloak schema with negative fixtures. -->

### Uploader credentials remain exposed in process environments and TLS can be downgraded

**Location:** scripts/specpulse-backup.sh:145-160, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:85-100  
**Severity:** important  
<!-- codex: The endpoint override permits plain HTTP despite the CA mount, uploader and reader credentials are exported into rclone process environments, and the two unvalidated `read` operations mishandle common clipboard inputs with CRLF or no final newline. Require HTTPS with successful certificate verification, normalize and validate the two credential fields, prefer restricted tmpfs configuration or mounted credential files, and cover wrong certificates and Windows clipboard input. -->

### Off-site retries and read-back retries are not recoverable through the recipes

**Location:** scripts/specpulse_backup/cli.py:404-419, scripts/specpulse-backup.sh:163-176, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:25-31  
**Severity:** important  
<!-- codex: A retry for the same stamp collides with the existing Job, a nonzero failed-pod count can be reported as terminal despite the Job's retry allowance, and an interrupted read-back leaves a directory that permanently blocks another download for that stamp. Track the Job UID and terminal conditions with a consistent deadline, support safe retries, and download into a fresh staging directory published only after successful validation. -->

### Operator acceptance omits the key fixture and live failure-path checks

**Location:** docs/runbooks/specpulse-hosted.md:245-263, docs/runbooks/specpulse-hosted.md:291-304, scripts/specpulse-backup.sh:115-119  
**Severity:** important  
<!-- codex: The documented sequence goes from generating the key to capture without proving that the identity retrieved from the password manager decrypts a fixture, and the acceptance instructions omit representative-size exec transport, failure-path sentinel checks in pod logs and Loki, and the required per-stage acceptance evidence. Add these prerequisites and explicit pass criteria to the runbook, including clipboard-manager exclusion, the tooling build step, post-resume worker verification and zero-PV teardown. -->

### The rehearsal bypasses critical production paths

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:209-240, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:261-313, scripts/tests/test_specpulse_hosted_backup.py:947-1102, scripts/tests/kubectl_stub.py:23-56  
**Severity:** important  
<!-- codex: round-2: The installed-package smoke tests and shared stream functions address real defects, and I agree that effective live RBAC and Cilium behavior belong to the operator's window, but the stub still never drives the production backup or drill wrapper through capture, token issuance, restore, verification and gate release. Extend the offline orchestration fixture to exercise those commands and their failure ordering, including the actual authorization arguments, missing SOPS records, replacement inputs and assertions that failed checks prevent later releases. -->

### The hygiene test does not exercise actual secret handling on failure

**Location:** scripts/tests/specpulse-backup-rehearsal.sh:11-13, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:373-415, scripts/tests/test_specpulse_hosted_backup.py:1105-1127  
**Severity:** important  
<!-- codex: round-2: The production decryptor's successful ingestion and metadata checks are useful, and live pod and Loki evidence can remain in the operator's window, but the rehearsal writes its synthetic identity and clipboard to the driver's ordinary filesystem and never injects failures through the production clipboard, tooling or data-client cleanup paths. Put the fixture in memory-backed scratch and exercise failed ingestion, cancellation, clipboard replacement, failed decryption and failed downstream exec while checking logs, argv, environments, mounted files and cleanup for every affected role. -->

## Diff stat

```
 .gitea/workflows/manifests.yaml                    |    6 +
 docs/runbooks/specpulse-hosted.md                  |  105 ++
 justfile                                           |   55 +
 .../apps/backup/backup-offsite/kustomization.yaml  |    1 +
 .../backup-offsite/rclone-specpulse-cronjob.yaml   |  121 ++
 .../apps/specpulse-hosted/backup/cluster-id.txt    |    1 +
 ...-specpulse-hosted-phase25-backup-impl-review.md |  214 ++++
 scripts/specpulse-backup-lib.sh                    |   62 +
 scripts/specpulse-backup.sh                        |  224 ++++
 scripts/specpulse_backup/.dockerignore             |    4 +
 scripts/specpulse_backup/Dockerfile                |   20 +
 scripts/specpulse_backup/__init__.py               |    1 +
 scripts/specpulse_backup/app_health.py             |   56 +
 scripts/specpulse_backup/capture.py                |  172 +++
 scripts/specpulse_backup/cli.py                    |  834 ++++++++++++++
 scripts/specpulse_backup/inventory.py              |   84 ++
 scripts/specpulse_backup/keygen.py                 |   20 +
 scripts/specpulse_backup/kube.py                   |  101 ++
 scripts/specpulse_backup/lib.py                    |  451 ++++++++
 scripts/specpulse_backup/passthru.py               |   50 +
 scripts/specpulse_backup/podjob.py                 |  109 ++
 scripts/specpulse_backup/stream.py                 |   81 ++
 scripts/specpulse_backup/templates/copy-pod.yaml   |   65 ++
 .../templates/drill-namespace.yaml                 |   52 +
 scripts/specpulse_backup/templates/drill-pod.yaml  |  133 +++
 scripts/specpulse_backup/verify.py                 |  157 +++
 scripts/specpulse_backup/watch.py                  |   83 ++
 scripts/tests/kubectl_stub.py                      |   59 +
 scripts/tests/specpulse-backup-rehearsal.sh        |   13 +
 .../tests/specpulse-backup-rehearsal/Dockerfile    |    5 +
 .../tests/specpulse-backup-rehearsal/rclone_leg.py |   75 ++
 .../tests/specpulse-backup-rehearsal/rehearsal.py  |  462 ++++++++
 scripts/tests/test_specpulse_backup_offsite.py     |   74 ++
 scripts/tests/test_specpulse_hosted_backup.py      | 1199 ++++++++++++++++++++
 34 files changed, 5149 insertions(+)
```