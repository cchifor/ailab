# Implementation review — specpulse-hosted-phase25-backup — round 1

<!-- codex-impl-review-status: pending -->

## Summary

- **Request changes before the first live backup.** The producer-side digest, binary capture pipeline, encrypted manifest, atomic publication and disposable SQLite recovery are well designed. The implementation stays largely within scope, and the off-site leg is appropriately separated from the nightly backup.
- The biggest integrity concern is that the drill restores the original workstation files. A corrupt or incomplete Drive generation can pass the documented acceptance sequence. The drill also ignores the recorded SOPS revisions and can release both servers after failed integrity checks.
- Several production paths cannot work as shipped, including isolated Python module loading, the data client's app-health check and the printed off-site Job command. The quiescence watch also misses primary transitions and rejects the expected completed installer.
- I ran 36 read-only unit and policy tests successfully. Additional checks reproduced acceptance of missing PVC evidence and an escaping symlink chain, and rejection of the completed installer by the watch evaluator. The reported 40/40 Docker rehearsal exercises useful components but bypasses substantial production orchestration. I did not rerun Docker or access the cluster.
- **Before live data enters the drill**, prove representative-size binary exec transport including remote failure and truncation, effective read-only mounts and unchanged source metadata, denial of live exec with the actual drill token, and effective isolation of the actual data pod. Acceptance then requires the fresh Drive generation, matched configuration, ordered startup, failure-path sentinel absence from pod logs and Loki, zero-PV teardown and confirmed live resume.

## Findings

### The drill never restores the Drive download

**Location:** scripts/specpulse-backup.sh:132-165, scripts/specpulse_backup/cli.py:389-393  
**Severity:** blocker  
<!-- codex: Read-back checks the downloaded manifest digest and merely requires three nonempty artifacts, while every subsequent digest check and decryption reads /state/sets or $STATE/sets. Make the fresh read-back directory the exclusive drill source, require its completion marker and exact artifact set, verify every ciphertext against the trusted manifest, and test that a corrupt Drive object fails even when the workstation original is perfect. -->

### The tooling image cannot import its own package

**Location:** scripts/specpulse_backup/Dockerfile:12-16, scripts/specpulse-backup.sh:31-43  
**Severity:** blocker  
<!-- codex: The package is copied under /opt and exposed only through PYTHONPATH, which Python ignores under -I, so the shipped keygen, tooling and data-client commands cannot import specpulse_backup. Install the package into the interpreter's site-packages with its templates and helpers, retain isolation, and smoke-test the exact production entrypoints in the built image without a checkout mount. -->

### The drill recovers the wrong configuration after a rotation

**Location:** scripts/specpulse-backup.sh:110-114, scripts/specpulse-backup.sh:152-160  
**Severity:** blocker  
<!-- codex: Capture records the latest local Git changes to the three Secrets independently of the applied Flux revisions, and the drill ignores those records, decrypting only the current keys file while never proving recovery of install or Google. Resolve each file from its applied layer revision, require all three recorded revisions and successful decryption of the expected fields, and test restoration of an older set after all three files change. -->

### Failed verification still starts Keycloak and the app

**Location:** scripts/specpulse_backup/cli.py:564-600  
**Severity:** blocker  
<!-- codex: Inventory mismatches, failed SQLite checks including ticket invalidation, and PostgreSQL discrepancies accumulate in results while the code unconditionally releases Keycloak, then releases the app even if readiness timed out. Check every exec status and verdict at each stage, stop before any subsequent mutation or release on failure, and assert in orchestration tests that neither gate can be touched prematurely. -->

### Isolation evidence comes from a different pod and treats network errors as denial

**Location:** scripts/specpulse_backup/cli.py:325-380, scripts/specpulse_backup/cli.py:404-414  
**Severity:** blocker  
<!-- codex: The probe has different labels from the data pod, may run on another node and is already terminal when its Cilium endpoint is inspected, while every socket error counts as BLOCKED and the UDP request contains no DNS question. Probe from the actual gated data pod before delivering secrets or archives, verify its effective ingress and egress policy including additive allows, use controlled reachable targets and a valid DNS query, and fail inconclusively when denial cannot be established. -->

### The effective drill credential is never checked against live exec

**Location:** scripts/specpulse_backup/cli.py:428-440, scripts/specpulse-backup.sh:77-85  
**Severity:** blocker  
<!-- codex: A narrow Role manifest does not prove that the issued ServiceAccount lacks additional grants through other bindings, and the wrapper starts sending secrets without checking its effective authorization. Require a successful authorization review with the actual token proving live pods/exec is forbidden and drill exec permitted before any plaintext transfer, and reject errors or ambiguous answers. -->

### Namespace creation and deletion can adopt or remove another run

**Location:** scripts/specpulse_backup/cli.py:396-401, scripts/specpulse_backup/cli.py:443-463  
**Severity:** blocker  
<!-- codex: Any failed namespace GET is treated as absence before an upsert, so a transient API failure or concurrent creator can cause adoption of an existing namespace, and teardown can report success and erase its state after a failed GET. Create the namespace exclusively, persist its returned UID and run identity immediately, distinguish NotFound from other failures, and use UID-preconditioned deletion with confirmed disappearance. -->

### Cluster and pod identity checks do not cover the writable operations

**Location:** scripts/specpulse_backup/cli.py:219-236, scripts/specpulse_backup/cli.py:414-454, scripts/specpulse_backup/kube.py:46-68  
**Severity:** blocker  
<!-- codex: The baseline learns whichever cluster admin@ai currently selects, later token issuance and teardown lack an independent cluster check, and writable execs target pod names without validating the recorded namespace and pod identities. Bind operations to an independently trusted cluster identity and verified TLS configuration, check the intended namespace UID and run-owned pod before writable execs, and refuse a replacement pod or changed context rather than continuing. -->

### The watch misses primary transitions and rejects the completed installer

**Location:** scripts/specpulse_backup/cli.py:228-235, scripts/specpulse_backup/cli.py:289-320, scripts/specpulse_backup/lib.py:132-149  
**Severity:** blocker  
<!-- codex: The real watcher emits only pod events, so the tested primary-transition branch is unreachable, and the initial ADDED events from kubectl watch include the completed installer whose UID is absent from the allowance. Implement resource-version-based pod and CNPG watches covering creation through the final sample, admit the verified installer UID and owner-bound instance UIDs, and test the actual event reader with initial objects, failover and failback, interrupted streams and transient writers. -->

### Watch startup and shutdown do not establish continuous coverage

**Location:** scripts/specpulse_backup/cli.py:230-256, scripts/specpulse_backup/cli.py:296-320  
**Severity:** blocker  
<!-- codex: The watch starts only after the copy pod is Ready, has no initial synchronization barrier, and considers a still-running subprocess sufficient evidence even if the reader failed, buffered an incomplete event or received nothing. Establish coverage from a snapshot resourceVersion before creation, require successful synchronization and complete event processing through an end barrier, and clean up both watches in a finally block on every failure. -->

### Capture skips the second quiescence decision

**Location:** scripts/specpulse_backup/cli.py:141-158, scripts/specpulse_backup/cli.py:221-234  
**Severity:** blocker  
<!-- codex: Only the separate check command samples twice 20 seconds apart, while backup checks one snapshot and immediately uses an unchecked second snapshot to select the dump primary. Share the mandatory two-sample preflight with backup, require stable primary and claim identities across both observations, and test a writer or primary change appearing only in the second sample. -->

### Missing claims, missing attachments and impostor database pods pass quiescence

**Location:** scripts/specpulse_backup/kube.py:14-42, scripts/specpulse_backup/lib.py:97-129  
**Severity:** blocker  
<!-- codex: The checks iterate whatever claims and attachments happen to exist, accept an empty claim map even during capture, and exempt every pod matching the PostgreSQL name pattern before checking claim use or ownership. Require exactly the two bound source claims and their stable PV identities, the expected copy pod and both attachments on its node during capture, verified CNPG ownership and installer completion, and reject every other claimant regardless of name. -->

### Effective read-only mounts are never checked

**Location:** scripts/specpulse_backup/podjob.py:32-53, scripts/specpulse_backup/cli.py:236-246  
**Severity:** blocker  
<!-- codex: The known live-test gap also contains a missing implementation because roots_audit checks ownership and mode only, and capture never examines effective mount flags or repeats the source metadata audit after copying. Check both effective mounts inside the copy pod before reading data, repeat the source audit before publication, and prove read-only behavior and unchanged owners and modes on the actual CSI mounts during the live transport rehearsal. -->

### Stopped revisions are observed instead of derived

**Location:** scripts/specpulse-backup.sh:98-104, scripts/specpulse_backup/cli.py:109-137, scripts/specpulse_backup/lib.py:66-76  
**Severity:** blocker  
<!-- codex: The operator-supplied base is unrelated to the stored baseline, replicas_only accepts arbitrary replica changes in any layer file, and stopped.json records whatever Flux currently reports, falling back to baseline revisions when absent. Bind the diff to the recorded applied revisions, validate the two intended Deployment changes and stop order, derive and require the expected stopped revisions, and reject missing revisions or stale state from an earlier run. -->

### The restore tar targets have different ownership from the rehearsal

**Location:** scripts/specpulse_backup/podjob.py:24-29, scripts/specpulse_backup/cli.py:526-535, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:249-256  
**Severity:** blocker  
<!-- codex: Each archive includes the root directory entry, and GNU tar attempts to restore its metadata as UID 10001 into a Kubernetes emptyDir whose root remains owned by root under fsGroup, whereas the rehearsal explicitly changes the target owner to 10001. Exclude root metadata during extraction or archive only validated children, and rehearse extraction into root-owned, group-writable targets with the production flags. -->

### The app-health verdict requires a permission deliberately excluded from the Role

**Location:** scripts/specpulse_backup/cli.py:589-598, scripts/specpulse_backup/templates/drill-namespace.yaml:34-40  
**Severity:** blocker  
<!-- codex: The drill-scoped client polls kubectl logs, which requires get on pods/log and will be forbidden under the shipped Role, with the ignored return code turning the failure into a timeout. Return the verdict through the existing exec channel or a memory-backed result file and test the complete command sequence with the exact restricted credential. -->

### Validated archive bytes can change before extraction

**Location:** scripts/specpulse-backup.sh:147-164, scripts/specpulse_backup/cli.py:473-539  
**Severity:** important  
<!-- codex: The trusted manifest and each archive are reopened by pathname for separate passes, and drill-feed neither binds its input to the validated object nor compares the supplied plaintext digest and length, so replacement between passes bypasses validation. Keep immutable generation inputs across both passes, bind the manifest to the owner's digest before using any of its fields, and add replacement, truncated-feed and early-consumer tests against the production wrapper. -->

### Chained symlinks bypass the archive containment check

**Location:** scripts/specpulse_backup/lib.py:167-218  
**Severity:** blocker  
<!-- codex: The lexical depth calculation accepts a link a pointing to . and a second link b pointing to a/../outside, which resolves outside the extraction root, and internal dot components also evade canonical duplicate checks. Validate the complete link graph with component-wise resolution inside the archive root, rejecting cycles and escapes, canonicalize member names consistently, and add chained-link and alias regression tests. -->

### The captured PostgreSQL facts can describe an invalid installation

**Location:** scripts/specpulse_backup/cli.py:167-186, scripts/specpulse_backup/cli.py:575-578  
**Severity:** blocker  
<!-- codex: Equality with the source accepts a missing sp-login realm, missing master/sp-provision, disabled Google broker or an extra callback on both sides, and the rehearsal even seeds a different provisioning client. Enforce the required realm-scoped facts and exact callback list independently at capture and restore, and add negative fixtures for each condition using the real Keycloak schema. -->

### A workspace already missing at capture disappears from the verification contract

**Location:** scripts/specpulse_backup/podjob.py:37-42, scripts/specpulse_backup/verify.py:65-84, scripts/specpulse_backup/verify.py:109-113  
**Severity:** important  
<!-- codex: The baseline enumerates databases only by finding existing app.db files, and verification checks that present workspaces belong to customers in one direction, so a provisioned workspace whose database was already lost can pass. Derive expected databases from the recovered registry and provisioning state, distinguish legitimate unprovisioned customers and the empty deployment, and test missing databases before baseline generation as well as after it. -->

### The outage deadline does not bound the actual operation

**Location:** scripts/specpulse_backup/cli.py:141-155, scripts/specpulse_backup/cli.py:221-282, scripts/specpulse_backup/capture.py:61-76, docs/runbooks/specpulse-hosted.md:253-258  
**Severity:** important  
<!-- codex: The documented clock starts after the stop sequence, can be reset by another check, and the deadline leaves kubectl calls, encoder writes, process waits and cleanup capable of blocking beyond the reserve. Start and persist a run-specific clock at the first stop without silently resetting it, propagate the remaining budget to all operations including stalled pipelines, and test timeout with a blocked consumer and a stalled exec. -->

### Off-site completion markers can certify partial generations

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:57-69, scripts/tests/specpulse-backup-rehearsal/rclone_leg.py:28-47  
**Severity:** blocker  
<!-- codex: The leg copies and checks whatever objects currently exist across the whole bucket, then independently lists all markers, so an incomplete source above the floor or an upload completing between passes can publish a marker without all its data. Freeze the eligible generations before copying, validate the exact required objects and destination for each before publishing its marker, and replace the rehearsal's two-artifact complete fixture with a real generation plus missing-object and concurrent-upload cases. -->

### The printed off-site Job command is invalid and has no success gate

**Location:** scripts/specpulse-backup.sh:129-131, docs/runbooks/specpulse-hosted.md:265-269  
**Severity:** important  
<!-- codex: The generated Job name contains the uppercase T and Z from STAMP, which violate Kubernetes DNS naming rules, and the recipe delegates creation without waiting for this run's completion as D6 requires. Create a uniquely named lowercase Job in the identity-checked backup-offsite context after successful upload, wait with a bound for success or failure, and cover retries and failed Jobs. -->

### The uploader disables certificate verification

**Location:** scripts/specpulse-backup.sh:119-128  
**Severity:** important  
<!-- codex: RCLONE_NO_CHECK_CERTIFICATE=true permits an impersonated storage endpoint to accept uploads and supply misleading verification results, despite the repository already carrying the versitygw CA. Mount the trusted CA read-only, enable endpoint verification, and test rejection of a wrong certificate. -->

### Drive credentials are copied onto node storage

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:47-48, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:96-105  
**Severity:** important  
<!-- codex: The writable rclone.conf contains Drive authorization and crypt credentials and is copied from the Secret mount to an ordinary disk-backed emptyDir. Use a bounded memory-backed cache with restrictive file permissions and verify that credential refresh and failure paths leave no credential file on node storage. -->

### Clipboard custody lasts for the entire drill

**Location:** scripts/specpulse-backup.sh:46-60, scripts/specpulse-backup.sh:144-166  
**Severity:** important  
<!-- codex: The drill rereads the private identity from the system clipboard for both manifest passes and every artifact pass, leaving it exposed throughout cluster startup and verification, while early validation failures precede the cleanup trap and clearing failures are ignored. Ingest the identity once into a network-disabled decryptor's private tmpfs, clear and verify the clipboard immediately, and test cancellation, clipboard replacement, failed ingestion and cleanup with a synthetic identity. -->

### Workstation state is neither reliably writable nor enforced owner-only

**Location:** scripts/specpulse-backup.sh:10-18, scripts/specpulse-backup.sh:40-44, scripts/specpulse-backup.sh:98-109  
**Severity:** important  
<!-- codex: Baseline mounts the state directory before the host creates it, so Docker can create a root-owned directory unwritable by UID 10001, while the later chmod is ignored on failure and SP_BACKUP_STATE can point inside a worktree. Provision and verify the private state directory before every operation, enforce host and container access without broadening permissions, and convert Git Bash host paths explicitly as the rehearsal does when MSYS conversion is disabled. -->

### Recipe arguments reach the shell before validation

**Location:** justfile:351-373  
**Severity:** important  
<!-- codex: Raw just substitutions place the supplied revision, recipient, stamp, digest and variadic check arguments directly into Bash command text, allowing shell syntax to execute before valid_stamp or Python validation runs. Pass caller values as quoted positional arguments or use just's shell-quoting facility, restrict the revision and check options, and test malformed inputs through the recipes themselves. -->

### The real disaster-recovery instructions omit essential safety gates

**Location:** docs/runbooks/specpulse-hosted.md:287-293  
**Severity:** blocker  
<!-- codex: The recovery sequence proceeds from extraction directly to resume without requiring authenticated read-back, safe archive validation, a fresh-target identity check, restored database and inventory verification or ticket invalidation, and describes holding a Job at zero without explaining how to prevent Flux from creating it. Document an executable recovery sequence that proves fresh CNPG and replacement PV identities before writes, keeps the installer and ingress gated, restores the matched configuration and invalidates tickets before either service resumes. -->

### Restoration can silently use different application images

**Location:** scripts/specpulse_backup/cli.py:101-122, scripts/specpulse_backup/cli.py:207-210, scripts/specpulse_backup/cli.py:402-412  
**Severity:** important  
<!-- codex: The baseline accepts missing or unresolved image and configuration evidence, the dump image comes from the first matching instance rather than the selected primary, and restored Keycloak and SpecPulse use the current template pins regardless of the generation. Require a complete running baseline, bind the chosen primary and its actual container digest, and render or verify the other drill images against the recorded generation so an older set cannot silently undergo a newer application's migrations. -->

### The drill's resource bounds and credential lifetime do not cover larger sets

**Location:** scripts/specpulse_backup/cli.py:408-412, scripts/specpulse_backup/cli.py:428-431, scripts/specpulse_backup/templates/drill-pod.yaml:62-65  
**Severity:** important  
<!-- codex: The data client receives one ten-minute credential for all transfers and readiness polling, disk-backed customers have no container ephemeral-storage requests or limits, and control and PostgreSQL retain fixed capacities without a size preflight. Bound the complete drill against available resources, size and request the relevant storage, and renew or reacquire the narrow credential safely before expiry with a slow-transfer test. -->

### CI will reject the required public recipient

**Location:** scripts/tests/test_specpulse_hosted_backup.py:754-755, .gitea/workflows/manifests.yaml:119-123  
**Severity:** important  
<!-- codex: The unconditional assertion that recipients.txt is absent fails the newly added CI gate as soon as the owner follows the runbook and commits the public key. Allow the initial absent state and validate exactly one well-formed public recipient when present, keeping the missing-file refusal test in an isolated fixture. -->

### The rehearsal bypasses critical production paths

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:21-25, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:265-320, scripts/specpulse_backup/capture.py:155-188  
**Severity:** important  
<!-- codex: The rehearsal injects the checkout into sys.path, restores through relay_authenticated which production never calls, substitutes direct docker exec for the release sequence and never starts Keycloak, so its successful count cannot establish wrapper, RBAC or gate correctness. Add an end-to-end wrapper test with a stateful kubectl stub and the actual image entrypoints, exercise ENOSPC and stalled or failed pipeline stages, and either use the tested relay in production or remove the divergent helper. -->

### The hygiene test does not exercise actual secret handling

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:365-376  
**Severity:** important  
<!-- codex: The synthetic secret is embedded directly in the container command, making it visible in Docker metadata, while the assertions inspect only logs and docker diff on a generic shell container and never exercise the real clipboard, decryptor or tooling failure paths. Deliver the sentinel through stdin, inspect argv and container metadata as well as logs and mounted files, and exercise failures in the production roles before the separate live PostgreSQL, Keycloak, app and Loki sentinel checks. -->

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