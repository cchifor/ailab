# Implementation review — specpulse-hosted-phase25-backup — round 2

<!-- codex-impl-review-status: finalized -->

## Findings

### The authorization check asks about a named pod instead of the exec subresource

**Location:** scripts/specpulse_backup/cli.py:628-640, scripts/tests/kubectl_stub.py:52-53  
**Severity:** blocker  
**Addressed:** Fixed fully: `cmd_drill_access` now runs `kubectl auth can-i create pods --subresource=exec -n NS` for the drill and the live namespace and requires exactly `yes` / `no` (`cli.py`); `kubectl_stub.py` accepts only that argument shape and `test_the_exec_subresource_is_what_the_credential_check_asks_about` covers wrong resource, verb and ambiguous answers.

### Cluster and pod identity checks do not cover the writable operations

**Location:** scripts/specpulse_backup/cli.py:79-89, scripts/specpulse_backup/cli.py:509-543, scripts/specpulse_backup/cli.py:567-581, scripts/specpulse_backup/cli.py:687-713, scripts/specpulse_backup/cli.py:732-782  
**Severity:** blocker  
**Addressed:** Fixed fully: `bound_kube` rejects insecure or non-HTTPS kubeconfigs (`lib.check_kubeconfig`) before contacting the API; the drill namespace and pod are created exclusively (`create_exclusive`), the pod UID is recorded in `drill.json`, and `verify_drill_objects` checks namespace UID, pod UID and run annotation before every writable exec and token; the data client checks the pod UID (`SP_DRILL_POD_UID`, from the admin side) before plaintext. Tests: `test_the_data_client_refuses_a_pod_that_is_not_the_one_this_run_created`, `test_drill_pod_gets_its_uid_recorded...`, `test_wrong_cluster_and_insecure_kubeconfig...`.

### Enforcing Cilium policy does not prove isolation

**Location:** scripts/specpulse_backup/cli.py:464-479, scripts/specpulse_backup/cli.py:548-564  
**Severity:** blocker  
**Addressed:** Fixed MINIMALLY (fail-closed): a data-less `control` pod that policy lets egress runs the same probe; a timeout counts as denial only where the control reached the target (`lib.isolation_verdicts`), a failed probe exec or missing loopback is INCONCLUSIVE and stops the drill. I did not read Cilium endpoint identities or effective policy (heavy, version-specific); the live `identity` target stays INCONCLUSIVE by design (the live namespace's ingress policy refuses the control too) and is tolerated, every other target must PASS.

### Capture and drill can silently omit required SOPS Secrets

**Location:** scripts/specpulse-backup.sh:139-142, scripts/specpulse-backup.sh:193-209, scripts/specpulse_backup/cli.py:379-383, scripts/specpulse_backup/cli.py:662-669  
**Severity:** blocker  
**Addressed:** Fixed fully: the wrapper no longer uses process substitution; records come from `recs="$(...)"` with the producer's status checked and exactly three lines required, `lib.check_sops_records` (exactly keys/install/google, valid `commit:blob`, commit equal to the stopped revision) in `backup`, `drill-sops` and `validate_manifest`. Tests: `test_sops_records_are_exactly_three...`, `test_wrapper_flags` (no `< <(`).

### The owner digest does not bind the manifest actually consumed

**Location:** scripts/specpulse-backup.sh:177-189, scripts/specpulse_backup/cli.py:482-516, scripts/specpulse_backup/cli.py:643-650  
**Severity:** blocker  
**Addressed:** Fixed fully: the manifest is ingested ONCE into the decryptor's tmpfs and its digest compared inside the container (`spool_ingest`); drill-up and the data client both decrypt that copy (`decrypt_spool`). `validate_manifest` checks the full schema before any field is used. Rehearsal: a different file is refused by the in-container comparison.

### Pass-two integrity failures are detected after the restore has consumed the bytes

**Location:** scripts/specpulse-backup.sh:212-219, scripts/specpulse_backup/stream.py:59-81  
**Severity:** blocker  
**Addressed:** Fixed fully: each artifact is ingested once into the decryptor spool and compared there (size and sha256); pass 1 authenticates and hashes ALL the plaintext before pass 2 feeds the restore from the same immutable ciphertext, and the restore side keeps its end digest check. Spool size is capped (`SP_SPOOL_MIB`, larger artifacts refused).

### The CNPG primary still has no continuous watch

**Location:** scripts/specpulse_backup/kube.py:43-48, scripts/specpulse_backup/cli.py:326-337, scripts/specpulse_backup/cli.py:364-374, scripts/specpulse_backup/lib.py:231-256  
**Severity:** blocker  
**Addressed:** Fixed fully: a CNPG Cluster watch (no resourceVersion, so the initial ADDED event proves sync) runs beside the pod watch from before the copy pod exists to the end barrier; `lib.evaluate_cluster_watch` rejects any targetPrimary/currentPrimary change, replacement or gap. Test: `test_cluster_watch_catches_a_transition_the_pod_labels_never_showed`.

### Quiescence still accepts unverified database pods and incomplete installation

**Location:** scripts/specpulse_backup/kube.py:17-46, scripts/specpulse_backup/cli.py:159-164, scripts/specpulse_backup/lib.py:173-203  
**Severity:** blocker  
**Addressed:** Fixed fully: CNPG pods are admitted only with the label, a `Cluster` controller ref carrying the recorded Cluster UID and an instance pod UID recorded at baseline; the installer pod needs a Job owner ref with the recorded Job UID and a baseline pod UID. The installer Job must be Complete (conditions) with its recorded UID even when its pod is gone. Tests: `test_claims_attachments_and_impostor_db_pods_are_refused`, `test_the_installer_job_must_be_complete_even_when_its_pod_is_gone`.

### Claim and attachment evidence is incomplete

**Location:** scripts/specpulse_backup/kube.py:28-42, scripts/specpulse_backup/lib.py:165-169, scripts/specpulse_backup/lib.py:204-215  
**Severity:** blocker  
**Addressed:** Fixed fully: `claims` carry PVC UID, PV UID, phase and claimRef UID (`kube.build_snapshot`); Bound and claimRef==PVC UID are required and compared with the baseline; attachments need `status.attached` and no deletionTimestamp. Tests: `test_snapshot_builder_from_kubectl_json`, quiesce tests.

### Copy-pod creation and cleanup can affect another run

**Location:** scripts/specpulse_backup/cli.py:312-340, scripts/specpulse_backup/cli.py:377-401, scripts/specpulse_backup/templates/copy-pod.yaml:54-65  
**Severity:** blocker  
**Addressed:** Fixed fully: the copy pod and deny policy are created with exclusive `kubectl create` (AlreadyExists refuses), the UID is persisted at creation and the ADDED event is checked against it; deletion goes through `delete_by_uid` with a UID precondition and then confirms the pod and both attachments are gone.

### The workstation's owner-only state is inaccessible to the tooling UID

**Location:** scripts/specpulse-backup-lib.sh:19-35, scripts/specpulse-backup.sh:28-31, scripts/specpulse-backup.sh:44-49, scripts/specpulse-backup.sh:167-172  
**Severity:** blocker  
**Addressed:** Fixed fully: containers run as the invoking user (`SP_RUN_USER`, root falls back to 10001) and `preflight_access` proves kubeconfig readability and state writability before the outage clock. Rehearsal: a 0700 volume owned by uid 2000 is writable as 2000 and NOT as 10001 (negative control), and the decryptor role runs as 2000:2000.

### Off-site success is unrelated to the requested generation

**Location:** scripts/specpulse_backup/cli.py:404-419, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:55-84  
**Severity:** blocker  
**Addressed:** Fixed fully (own commit): the Job carries `SP_STAMP`; the leg lists ONLY that generation, requires it COMPLETE and exactly the four ciphertexts, and compares the destination to exactly the same objects before and after the marker. Rehearsal: another complete generation is never copied as a side effect.

### The frozen off-site listing can still certify an incomplete set

**Location:** kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:43-44, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:58-80  
**Severity:** blocker  
**Addressed:** Fixed fully (own commit): every listing goes to a file with its own status check (no pipe), `--format pst --separator ;` with a strict per-line regex, `rclone check --download`, and the whole frozen listing (names, sizes, times) compared with `cmp` on re-list. Rehearsal injects a failing listing, an extra destination object, a mid-run change and same-size different content.

### Disaster recovery assumes the installer Job survived

**Location:** docs/runbooks/specpulse-hosted.md:306-335, kubernetes/apps/specpulse-hosted/install/job.yaml:6-17  
**Severity:** blocker  
**Addressed:** Fixed fully: the runbook's recovery section is rewritten for loss of the NAS: trust the replacement cluster identity, a reviewed recovery revision that EXCLUDES the installer Job and pins the manifest's images/config before Flux reconciles, fresh-storage proof, then the restore and verification gates.

### Clipboard cleanup still fails on early exits and interrupted uploads

**Location:** scripts/specpulse-backup.sh:52-78, scripts/specpulse-backup.sh:107-119, scripts/specpulse-backup.sh:143-160, scripts/specpulse-backup.sh:177-183  
**Severity:** blocker  
**Addressed:** Fixed fully: `cred_trap` (EXIT, INT, TERM, HUP) is armed before any credential-bearing step in keygen, upload, drill and keycheck; the clipboard is taken into a variable and cleared at once (`clip_take`), `clip_is_empty` distinguishes unreadable from empty, CRLF is normalised, and credentials reach rclone through a pipe into a tmpfs config. Tests: `WrapperClipboardTests`.

### Baseline evidence can come from an incomplete or rolling stack

**Location:** scripts/specpulse_backup/cli.py:128-167, scripts/specpulse_backup/cli.py:317-325  
**Severity:** important  
**Addressed:** Fixed fully: baseline requires web, provision, keycloak and the CNPG pod present, Ready and controller-owned, digest-pinned images, settled Deployments, matching `ailab.io/config-revision`, a Complete installer Job and Bound claims; it refuses to overwrite a recorded baseline without `--supersede`. Test: `test_baseline_refuses_an_incomplete_or_rolling_stack`.

### The stop diff ignores changes outside the layer directory and some changes inside it

**Location:** scripts/specpulse-backup.sh:125-132, scripts/specpulse_backup/lib.py:87-130  
**Severity:** important  
**Addressed:** Fixed fully: the wrapper sends the whole-tree `git diff --raw --no-abbrev --no-renames` plus the binary-aware patch for each stop; `lib.stop_diff_valid` requires exactly one modified file at unchanged mode, no binary change and only the replica line. Test: `test_stop_commits_are_derived_never_observed` (unrelated file, rename, mode, binary).

### The outage deadline still permits blocking beyond the reserve

**Location:** scripts/specpulse_backup/capture.py:45-62, scripts/specpulse_backup/cli.py:217-235, scripts/specpulse_backup/cli.py:308-385, scripts/specpulse_backup/kube.py:64-100  
**Severity:** important  
**Addressed:** Fixed fully: `_write_all` uses a non-blocking descriptor with deadline checks; every kubectl call is clamped to the remaining outage budget (`Kube(remaining=...)`, `sh`), cleanup runs outside the budget. Test: `test_every_kubectl_call_is_clamped_to_the_remaining_outage_budget`.

### Unsupported archive metadata is discovered too late or silently lost

**Location:** scripts/specpulse_backup/inventory.py:23-46, scripts/specpulse_backup/podjob.py:22-30, scripts/specpulse_backup/cli.py:341-365, scripts/specpulse_backup/lib.py:294-298  
**Severity:** important  
**Addressed:** Fixed fully: inventory records xattr names and marks hard-linked regular files (refused at capture), and `compare_inventory` compares xattrs; the drill's inventory stage compares them before WAL recovery.

### Storage preflight misinterprets Kubernetes quantities

**Location:** scripts/specpulse_backup/cli.py:516-533, scripts/specpulse_backup/templates/drill-pod.yaml:50-65, scripts/specpulse_backup/templates/drill-pod.yaml:126-133  
**Severity:** important  
**Addressed:** Fixed fully: `lib.parse_quantity` implements Kubernetes quantities (binary, decimal, milli, exponent) and `check_resources` sizes memory and ephemeral storage per node with the PG size taken from the recorded `pg_bytes`. Test: `test_resource_quantities_are_parsed_as_kubernetes_does`.

### Credential renewal does not cover long-running stages

**Location:** scripts/specpulse-backup.sh:83-94, scripts/specpulse-backup.sh:187-221, scripts/specpulse_backup/cli.py:732-782  
**Severity:** important  
**Addressed:** Fixed fully: `drill-verify` is split into stages and the wrapper renews the token and re-proves scope (`drill-access`) before every secret, artifact pass and stage; data-client commands are cut by `SIGALRM` at 540 s. Test: `test_a_failed_drill_stage_stops_every_later_gate`.

### Concurrent drills and rehearsals can destroy each other's containers

**Location:** scripts/specpulse-backup.sh:25-26, scripts/specpulse-backup.sh:71-94, scripts/specpulse-backup.sh:182-183, scripts/specpulse-backup.sh:222, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:382-411  
**Severity:** important  
**Addressed:** Fixed MINIMALLY: one exclusive run lock (`mkdir run.lock`) with unique per-run container names; a second run is refused and `drill-down` removes only the containers the lock recorded. No attempt to merge or queue concurrent runs.

### Keycloak readiness omits the database health check

**Location:** scripts/specpulse_backup/templates/drill-pod.yaml:80-90, scripts/specpulse_backup/cli.py:763-782, kubernetes/apps/specpulse-hosted/identity/keycloak.yaml:86-89  
**Severity:** important  
**Addressed:** Fixed fully: `KC_METRICS_ENABLED=true` in the drill's Keycloak container (as production), and the app verdict is read through an exec whose status must be 0 (three consecutive transport failures fail the stage). Test: `test_the_app_verdict_needs_a_successful_exec...`.

### PostgreSQL evidence checks the broker alias without establishing its provider

**Location:** scripts/specpulse_backup/cli.py:244-250, scripts/specpulse_backup/lib.py:364-383, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:139-149  
**Severity:** important  
**Addressed:** Fixed fully: brokers are collected as `realm/alias provider enabled` and `lib.check_pg_facts` requires `sp-login/google` with provider `google` enabled (negative fixtures for disabled and wrong provider); the rehearsal schema has `provider_id`.

### Uploader credentials remain exposed in process environments and TLS can be downgraded

**Location:** scripts/specpulse-backup.sh:145-160, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:85-100  
**Severity:** important  
**Addressed:** Fixed fully: https endpoints only, credentials through a stdin pipe into a tmpfs rclone config (not environment variables), the off-site reader key as mounted Secret files, `rclone check --download` after upload.

### Off-site retries and read-back retries are not recoverable through the recipes

**Location:** scripts/specpulse_backup/cli.py:404-419, scripts/specpulse-backup.sh:163-176, kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:25-31  
**Severity:** important  
**Addressed:** Fixed fully: Job names are unique (`rclone-specpulse-<stamp>-<6 hex>`) and the wait follows the Job's own Complete/Failed conditions; the read-back goes to a staging directory published by `mv` only after validation and removed by the trap.

### Operator acceptance omits the key fixture and live failure-path checks

**Location:** docs/runbooks/specpulse-hosted.md:245-263, docs/runbooks/specpulse-hosted.md:291-304, scripts/specpulse-backup.sh:115-119  
**Severity:** important  
**Addressed:** Fixed fully (docs plus tool): `just sp-backup-keycheck` proves the password-manager identity decrypts a fixture encrypted to the committed recipients; the runbook gains an acceptance list (build, rehearsal, keycheck, representative-size transport, failure-path log and Loki sentinel checks, post-resume worker verification, zero-PV teardown). The live Loki and worker checks stay operator steps.

### The rehearsal bypasses critical production paths

**Location:** scripts/tests/specpulse-backup-rehearsal/rehearsal.py:209-240, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:261-313, scripts/tests/test_specpulse_hosted_backup.py:947-1102, scripts/tests/kubectl_stub.py:23-56  
**Severity:** important  
**Addressed:** Fixed MINIMALLY: the rehearsal now runs the production wrapper functions (decryptor ingestion, spool, user mapping), the production cli against a strict stateful stub (drill-up refusals, stage gating, exact SSAR arguments, missing SOPS records) and the production rclone leg script. Live RBAC, Cilium enforcement and a real Keycloak start remain the operator's first-drill window, because they need the cluster.

### The hygiene test does not exercise actual secret handling on failure

**Location:** scripts/tests/specpulse-backup-rehearsal.sh:11-13, scripts/tests/specpulse-backup-rehearsal/rehearsal.py:373-415, scripts/tests/test_specpulse_hosted_backup.py:1105-1127  
**Severity:** important  
**Addressed:** Fixed MINIMALLY: failure injection covers a failed ingestion (wrong bytes), an unreadable and an unclearable clipboard, a stale or duplicate run and a failed downstream exec in unit tests, plus the sentinel checks of argv, metadata, logs and filesystem for the decryptor in the rehearsal. Failed decryption and cancellation of a live drill remain covered by the trap design and the first live drill, not by an automated test.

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