# Implementation review — specpulse-hosted-phase25-backup — round 1

<!-- codex-impl-review-status: addressed-round-1 -->

## Findings

### The drill never restores the Drive download

**Location:** scripts/specpulse-backup.sh:132-165, scripts/specpulse_backup/cli.py:389-393  
**Severity:** blocker  

### The tooling image cannot import its own package

**Location:** scripts/specpulse_backup/Dockerfile:12-16, scripts/specpulse-backup.sh:31-43  
**Severity:** blocker  

### The drill recovers the wrong configuration after a rotation

**Location:** scripts/specpulse-backup.sh:110-114, scripts/specpulse-backup.sh:152-160  
**Severity:** blocker  

### Failed verification still starts Keycloak and the app

**Location:** scripts/specpulse_backup/cli.py:564-600  
**Severity:** blocker  

### Isolation evidence comes from a different pod and treats network errors as denial

**Location:** scripts/specpulse_backup/cli.py:325-380, scripts/specpulse_backup/cli.py:404-414  
**Severity:** blocker  

### The effective drill credential is never checked against live exec

**Location:** scripts/specpulse_backup/cli.py:428-440, scripts/specpulse-backup.sh:77-85  
**Severity:** blocker  

### Namespace creation and deletion can adopt or remove another run

**Location:** scripts/specpulse_backup/cli.py:396-401, scripts/specpulse_backup/cli.py:443-463  
**Severity:** blocker  

### Cluster and pod identity checks do not cover the writable operations

**Location:** scripts/specpulse_backup/cli.py:219-236, scripts/specpulse_backup/cli.py:414-454, scripts/specpulse_backup/kube.py:46-68  
**Severity:** blocker  
<!-- codex: The baseline learns whichever cluster admin@ai currently selects, later token issuance and teardown lack an independent cluster check, and writable execs target pod names without validating the recorded namespace and pod identities. Bind operations to an independently trusted cluster identity and verified TLS configuration, check the intended namespace UID and run-owned pod before writable execs, and refuse a replacement pod or changed context rather than continuing. -->
<!-- opus-pushback: Accepted except one clause. The cluster is now bound to a committed `kube-system` namespace UID checked by every admin command before any read or write, the drill namespace by its creation UID, and the copy pod by UID in every quiesce decision. "Verified TLS configuration" has no independent anchor beyond kubectl's own kubeconfig verification: the committed cluster UID is the independent identity, and a second out-of-band CA pin would only restate the kubeconfig. -->

### The watch misses primary transitions and rejects the completed installer

**Location:** scripts/specpulse_backup/cli.py:228-235, scripts/specpulse_backup/cli.py:289-320, scripts/specpulse_backup/lib.py:132-149  
**Severity:** blocker  

### Watch startup and shutdown do not establish continuous coverage

**Location:** scripts/specpulse_backup/cli.py:230-256, scripts/specpulse_backup/cli.py:296-320  
**Severity:** blocker  

### Capture skips the second quiescence decision

**Location:** scripts/specpulse_backup/cli.py:141-158, scripts/specpulse_backup/cli.py:221-234  
**Severity:** blocker  

### Missing claims, missing attachments and impostor database pods pass quiescence

**Location:** scripts/specpulse_backup/kube.py:14-42, scripts/specpulse_backup/lib.py:97-129  
**Severity:** blocker  

### Effective read-only mounts are never checked

**Location:** scripts/specpulse_backup/podjob.py:32-53, scripts/specpulse_backup/cli.py:236-246  
**Severity:** blocker  

### Stopped revisions are observed instead of derived

**Location:** scripts/specpulse-backup.sh:98-104, scripts/specpulse_backup/cli.py:109-137, scripts/specpulse_backup/lib.py:66-76  
**Severity:** blocker  

### The restore tar targets have different ownership from the rehearsal

**Location:** scripts/specpulse_backup/podjob.py:24-29, scripts/specpulse_backup/cli.py:526-535, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:249-256  
**Severity:** blocker  

### The app-health verdict requires a permission deliberately excluded from the Role

**Location:** scripts/specpulse_backup/cli.py:589-598, scripts/specpulse_backup/templates/drill-namespace.yaml:34-40  
**Severity:** blocker  

### Validated archive bytes can change before extraction

**Location:** scripts/specpulse-backup.sh:147-164, scripts/specpulse_backup/cli.py:473-539  
**Severity:** important  

### Chained symlinks bypass the archive containment check

**Location:** scripts/specpulse_backup/lib.py:167-218  
**Severity:** blocker  

### The captured PostgreSQL facts can describe an invalid installation

**Location:** scripts/specpulse_backup/cli.py:167-186, scripts/specpulse_backup/cli.py:575-578  
**Severity:** blocker  

### A workspace already missing at capture disappears from the verification contract

**Location:** scripts/specpulse_backup/podjob.py:37-42, scripts/specpulse_backup/verify.py:65-84, scripts/specpulse_backup/verify.py:109-113  
**Severity:** important  

### The outage deadline does not bound the actual operation

**Location:** scripts/specpulse_backup/cli.py:141-155, scripts/specpulse_backup/cli.py:221-282, scripts/specpulse_backup/capture.py:61-76, docs/runbooks/specpulse-hosted.md:253-258  
**Severity:** important  

### Off-site completion markers can certify partial generations

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:57-69, scripts/tests/specpulse-backup-rehearsal/rclone_leg.py:28-47  
**Severity:** blocker  

### The printed off-site Job command is invalid and has no success gate

**Location:** scripts/specpulse-backup.sh:129-131, docs/runbooks/specpulse-hosted.md:265-269  
**Severity:** important  

### The uploader disables certificate verification

**Location:** scripts/specpulse-backup.sh:119-128  
**Severity:** important  

### Drive credentials are copied onto node storage

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:47-48, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:96-105  
**Severity:** important  

### Clipboard custody lasts for the entire drill

**Location:** scripts/specpulse-backup.sh:46-60, scripts/specpulse-backup.sh:144-166  
**Severity:** important  

### Workstation state is neither reliably writable nor enforced owner-only

**Location:** scripts/specpulse-backup.sh:10-18, scripts/specpulse-backup.sh:40-44, scripts/specpulse-backup.sh:98-109  
**Severity:** important  

### Recipe arguments reach the shell before validation

**Location:** justfile:351-373  
**Severity:** important  

### The real disaster-recovery instructions omit essential safety gates

**Location:** docs/runbooks/specpulse-hosted.md:287-293  
**Severity:** blocker  

### Restoration can silently use different application images

**Location:** scripts/specpulse_backup/cli.py:101-122, scripts/specpulse_backup/cli.py:207-210, scripts/specpulse_backup/cli.py:402-412  
**Severity:** important  

### The drill's resource bounds and credential lifetime do not cover larger sets

**Location:** scripts/specpulse_backup/cli.py:408-412, scripts/specpulse_backup/cli.py:428-431, scripts/specpulse_backup/templates/drill-pod.yaml:62-65  
**Severity:** important  

### CI will reject the required public recipient

**Location:** scripts/tests/test_specpulse_hosted_backup.py:754-755, .gitea/workflows/manifests.yaml:119-123  
**Severity:** important  

### The rehearsal bypasses critical production paths

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:21-25, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:265-320, scripts/specpulse_backup/capture.py:155-188  
**Severity:** important  
<!-- codex: The rehearsal injects the checkout into sys.path, restores through relay_authenticated which production never calls, substitutes direct docker exec for the release sequence and never starts Keycloak, so its successful count cannot establish wrapper, RBAC or gate correctness. Add an end-to-end wrapper test with a stateful kubectl stub and the actual image entrypoints, exercise ENOSPC and stalled or failed pipeline stages, and either use the tested relay in production or remove the divergent helper. -->
<!-- opus-pushback: Accepted and fixed: the rehearsal imports the installed package under `python -I`, restores through the production stream functions, the relay helper is gone, ENOSPC, stalled and failed pipelines are exercised, and a stateful kubectl stub drives the real cli. Declined: proving RBAC, Cilium isolation of the real pod, Keycloak startup and the gate release against a live cluster. Those cannot be established in Docker and are the operator's live window (Verification 4); the local count makes no such claim. -->

### The hygiene test does not exercise actual secret handling

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:365-376  
**Severity:** important  
<!-- codex: The synthetic secret is embedded directly in the container command, making it visible in Docker metadata, while the assertions inspect only logs and docker diff on a generic shell container and never exercise the real clipboard, decryptor or tooling failure paths. Deliver the sentinel through stdin, inspect argv and container metadata as well as logs and mounted files, and exercise failures in the production roles before the separate live PostgreSQL, Keycloak, app and Loki sentinel checks. -->
<!-- opus-pushback: Accepted and fixed for everything Docker can show: the sentinel arrives through stdin into the wrapper's own `start_decryptor`, and argv, container metadata, logs, filesystem diff and the cleared clipboard are checked on the production roles. Declined: the live PostgreSQL, Keycloak, app and Loki sentinel checks, which need the cluster and its log pipeline and stay in the live window. -->

## Diff stat

```
 .gitea/workflows/manifests.yaml                    |   6 +
 docs/runbooks/specpulse-hosted.md                  |  62 ++
 justfile                                           |  50 ++
 .../apps/backup/backup-offsite/kustomization.yaml  |   1 +
 .../backup-offsite/rclone-specpulse-cronjob.yaml   | 105 +++
 scripts/specpulse-backup.sh                        | 169 +++++
 scripts/specpulse_backup/Dockerfile                |  16 +
 scripts/specpulse_backup/__init__.py               |   1 +
 scripts/specpulse_backup/app_health.py             |  50 ++
 scripts/specpulse_backup/capture.py                | 188 +++++
 scripts/specpulse_backup/cli.py                    | 641 +++++++++++++++++
 scripts/specpulse_backup/inventory.py              |  84 +++
 scripts/specpulse_backup/keygen.py                 |  20 +
 scripts/specpulse_backup/kube.py                   |  89 +++
 scripts/specpulse_backup/lib.py                    | 285 ++++++++
 scripts/specpulse_backup/passthru.py               |  50 ++
 scripts/specpulse_backup/podjob.py                 |  82 +++
 scripts/specpulse_backup/templates/copy-pod.yaml   |  64 ++
 .../templates/drill-namespace.yaml                 |  52 ++
 scripts/specpulse_backup/templates/drill-pod.yaml  | 132 ++++
 scripts/specpulse_backup/verify.py                 | 142 ++++
 scripts/tests/specpulse-backup-rehearsal.sh        |  13 +
 .../tests/specpulse-backup-rehearsal/Dockerfile    |   5 +
 .../tests/specpulse-backup-rehearsal/rclone_leg.py |  54 ++
 .../tests/specpulse-backup-rehearsal/rehearsal.py  | 397 +++++++++++
 scripts/tests/test_specpulse_backup_offsite.py     |  62 ++
 scripts/tests/test_specpulse_hosted_backup.py      | 778 +++++++++++++++++++++
 27 files changed, 3598 insertions(+)
```