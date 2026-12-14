# SpecPulse hosted, Phase 2.5: offline backup and restore mechanics

## Codex Review

- **Revise before the live rehearsal.** The shutdown selector rejects a normally completed installer and misses the administrator recovery pod. The ownership check rejects both expected PVC roots.
- **The workstation and detached offline medium are acceptable interim off-NAS storage.** Require a verified copy of the complete matched set, recoverable secrets and a successful drill from the medium before accepting the backup.
- **Keep the plain PostgreSQL pod and emptyDir drill.** They suit a logical dump. The parent gate still requires the restored stack to start, and the runbook needs a concrete route back into CNPG.
- **Keep workstation-side encryption over non-interactive `kubectl exec`.** Separate public-key capture from private-key verification, account for the plaintext transport boundary, and prove that interrupted streams cannot produce an accepted set.
- **Make isolation and recovery observable.** Test effective network denial before loading real data, compare against independent capture evidence, and remove automatic storage deletion from drill teardown.

Date: 2026-12-14. Status: DRAFT design note, nothing built. Parent: `plans/2026-12-14-specpulse-hosted-signin.md`
"Phase 2.5". Edge files (phase 3) are out of scope. The recurring schedule and the alerts are out (after publication).
<!-- codex: The parent's Phase 2.5 says after publication, but Phase 4 explicitly requires the schedule and alerts before DNS publication. Keep the implementation separate and reconcile that deadline in the parent before treating publication as permitted. -->

## Context

The hosted stack keeps state in three places: the Keycloak database (CNPG `sp-identity-pg`, `qnap-iscsi`, no WAL
archive), the `control` volume (`/control/identity.db`, `identity.db.lock`, `seats.toml`, api-key) and the `customers`
volume (`/data/workspaces/sp-<32hex>/app.db`, repos, HOME). Velero excludes `specpulse-hosted` (both schedules), the
estate's Kopia file backup skips unmounted volumes, and a CSI snapshot stays on the NAS. The CP disks and every PVC are
on the QNAP, so a NAS loss takes the live data and any NAS-side copy together. Existing patterns used here: age
public key in Git plus an offline private key (`talos-backup/cronjob.yaml`, `openbao-estate-credentials.md` rule: a key
that decrypts a backup of a boundary is Tier C, kept offline); the versitygw buckets and the nightly `rclone-offsite`
crypt copy to Drive (ADR 0010); the "Maintenance scale-down" section of `docs/runbooks/specpulse-hosted.md`.
<!-- codex: The parent's matched set also requires separate recovery of the original install, keys and Google SOPS Secrets. Record their exact encrypted Git revisions, verify independently recoverable Git and matching offline SOPS identities, and rehearse decryption without printing values or regenerating root, clients or provision. -->

## Approach (decisions)

**D1 Quiesce and resume (a).** Two Git commits, the way the runbook already does it: PR 1 sets the app Deployment to
`replicas: 0`; once merged and reconciled, PR 2 sets `identity` (Keycloak) to 0. `just sp-backup` REFUSES to start
unless: both Deployments report `spec.replicas == 0`, no pod with `app.kubernetes.io/part-of=specpulse-hosted` except
the `sp-identity-pg-*` pods exists (checked twice, 20 s apart), and no `VolumeAttachment` for the two PVCs is held by
another node. Flux is kept from undoing it by the commit, never by `suspend` (a suspended Kustomization ignores later
replica changes). Resume is the reverse: Keycloak to 1 and Ready (init `wait-for-db`), then the app. A backup that
fails halfway changes nothing on the volumes, so resume is always allowed. Deadline: the window is bounded to 60 min
by the recipe; it prints the elapsed time and the resume commit reminder.
<!-- codex: Add the parent's ingress-closed precondition and the runbook's check for provisioning in progress before stopping the app. Verify web and provision have exited before merging PR 2, including when a prior rollout is still terminating. -->
<!-- codex: install/job.yaml deliberately retains the completed install-r1 Job, whose Succeeded pod carries the part-of label. Allow verified terminal installer pods and require Job completion, since deleting the Job would make Flux rerun it. -->
<!-- codex: The runbook's kc-bootstrap-admin pod carries only the identity name label and can write PostgreSQL while both Deployments are at zero. Inspect all nonterminal namespace pods for unexpected writers, including terminating pods and pods referencing either claim, and reject unexpected identity database sessions. -->
<!-- codex: RWO permits several pods on one node, and the copy pod has no selected node at preflight. Resolve each claim to its PV, wait for the previous attachment to clear, and recheck writer absence and the applied Flux revisions through the end of capture. -->
<!-- codex: The three sequential transfer deadlines already total 80 minutes before verification, Git reviews or Flux reconciliation. Define one elapsed-time budget, reserve time for cleanup and resume, and distinguish the recipe timeout from the operator-controlled outage. -->
<!-- codex: Resume requires the copy pod to be gone and the claims available, even after timeout or workstation loss. Add bounded pod lifetime, failure cleanup, a manual stranded-pod procedure and post-resume checks for Keycloak readiness, app 2/2 readiness and worker health. -->

**D2 PostgreSQL dump (b).** `pg_dump -Fc --no-owner --no-acl identity` plus `pg_dumpall --globals-only --no-role-passwords`,
run by `kubectl exec` on the CNPG primary over the local socket as the `postgres` superuser (peer auth; no secret, no
5432 client, no new NetworkPolicy). The custom format is compressed, restorable with `pg_restore`, and checkable with
`pg_restore --list`. The primary is found by the `cnpg.io/instanceRole=primary` label immediately before the run and
re-checked after (a switchover fails the run). The stream goes to the workstation tooling container (D6) over the
exec channel and is encrypted there with age before it touches disk; plaintext exists only in the pipe. The dump
holds the Keycloak realm signing keys and the Google client secret reference, so it is Tier C like the PVC copy.
<!-- codex: Follow the live runbook's Cluster status checks, requiring currentPrimary and targetPrimary to agree with the selected instance, and verify pg_is_in_recovery() is false over the socket. Pin the pod UID and postgres container for the run and fail on a transition or replacement. -->
<!-- codex: The no-owner option has no effect on a custom-format dump, as infra-pg-dump-cronjob.yaml already documents. Create the identity role and its database first, restore with pg_restore -e -O -x under that role, and verify ownership and access as Keycloak's database user. -->
<!-- codex: The globals dump is plain SQL containing cluster-wide roles, including operator-managed ones, and D5 never consumes it. Omit it if the dedicated cluster needs only its initdb owner, or specify separately encrypted capture, inspection and selective replay without overwriting CNPG-managed roles. -->
<!-- codex: Plaintext also passes through the source process, kubelet, API server and workstation processes. Require verified TLS, binary exec without a TTY, separate stderr, no tracing or payload logging, and controls for workstation swap, crash dumps and temporary files. -->
<!-- codex: Treat the Google broker client secret as potentially stored in full in Keycloak's database until the actual broker configuration proves indirection. Include database restore errors and server logs in the secret-exposure review. -->

**D3 PVC copy (c).** One restricted one-off pod (`runAsUser/Group 10001`, `fsGroup 10001`, drop ALL, seccomp
RuntimeDefault, no service account token, default-deny plus no egress, `ephemeral-storage` limit) mounts BOTH PVCs
`readOnly: true`, on the pinned SpecPulse image digest (same tar and uid as the app). Because every writer has exited,
`tar --numeric-owner -p --xattrs --acl --sparse -C <vol> -cf - .` runs once per volume, preserving modes, UID/GID,
symlinks as links, every `-wal`/`-shm`/`-journal`, `identity.db.lock` and dotfiles; SQLite is never opened. If the
tar listing shows any owner other than 10001:10001 the run stops (a restore as uid 10001 could not recreate it).
<!-- codex: Use a dedicated pod label that matches none of the existing app, installer or identity grants. NetworkPolicy allows are additive, so an empty egress policy cannot cancel permissions inherited through a reused label. -->
<!-- codex: Set readOnly on both the PVC volume source and container mount, and avoid recursive fsGroup changes by using the existing group membership without fsGroup where possible. Verify actual mount flags and unchanged source ownership and modes on Trident, since the app deliberately uses OnRootMismatch to protect owner-only credentials. -->
<!-- codex: The runbook requires both mount roots to be 2770 0:10001 and permits root-owned lost+found. Exclude only each root's lost+found, handle the archived directory root separately, and enforce 10001:10001 on app-owned entries. -->
<!-- codex: Prove the pinned image provides GNU tar with the intended ACL, xattr and sparse support, and exercise the matching extraction options as uid 10001. Reject unsupported metadata or special files explicitly and compare restored modes, including setgid directories and owner-only credential files. -->
Output is streamed to the workstation and age-encrypted there. Where it lives: `_out/sp-backup/<UTC stamp>/` on the
workstation (gitignored, off the NAS) with `manifest.json` (image digests, git sha of main, `config-revision`, byte
sizes, sha256 of each ciphertext, schema_migrations text per DB read from the tar copy later in the drill, path
inventory). The first off-NAS second copy is a manual copy to the owner's offline medium; the unattended Drive leg
(`rclone-offsite`) comes with the schedule after publication. Inspection: `age -d | tar -tvn` lists mode, numeric owner
and link targets and is diffed with the manifest inventory; `age -d | pg_restore --list` for the dump.
<!-- codex: The repository ignores kubernetes/infra/_out/ only. A root-level _out/sp-backup directory is trackable, so use an explicitly excluded, access-restricted destination outside disposable worktrees and encrypt the inventory and migration metadata, which can disclose customer and repository information. -->
<!-- codex: Record the three Flux lastAppliedRevision values and resolved running image IDs before scale-down, and reconcile them with the captured configuration. A local main SHA and a manually maintained config-revision cannot establish which image and secrets the stopped processes used. -->
<!-- codex: Reading schema_migrations from the very restore being checked creates a circular comparison and leaves the original manifest incomplete. Establish the expected inventory during capture and obtain the migration baseline independently from a disposable copy with its journals, keeping the source SQLite files unopened. -->
<!-- codex: Bind the exact artifact names, sizes, hashes, configuration and set identifier in a manifest whose digest the owner retains independently or authenticates with a signature. Anyone with the public recipients can replace ciphertext and an adjacent unsigned checksum together. -->
<!-- codex: Require a complete manual copy, read-back hash verification, owner acknowledgment and physical disconnection before acceptance. Keep the previous verified generation until its successor passes, and document the possible data loss between manual runs once Phase 3 creates persistent members. -->
<!-- codex: rclone-offsite currently mirrors only the velero and talos-etcd-backups buckets. The later schedule needs its own source and sync leg, and ADR 0010 records that adding a manual directory to the Velero bucket broke backup-store validation. -->
<!-- codex: GNU tar -n means seek, not numeric ownership. Use explicit numeric-owner listing and a structured, filename-safe inventory comparison that handles whitespace, newlines and link targets without printing them. -->

**D4 Key custody (d).** A dedicated age keypair, not the SOPS key and not the talos-backup key. The owner generates it
on an offline machine; the PUBLIC recipient (two lines: primary plus a second offline-held spare) is committed at
`kubernetes/apps/specpulse-hosted/backup/recipients.txt`; the PRIVATE key is escrowed offline by the owner
(Tier C, never OpenBao, never CI, never the workstation checkout, never a transcript or argv). A restore gets it as a
file path bind-mounted read-only into the tooling container for the drill only, then the path is unset. Until the
owner supplies the recipient the recipe fails closed (no recipients file: no backup).
<!-- codex: Two independent recipients require two keypairs, and either private key decrypts every artifact. Confirm both public fingerprints out of band, reject missing, duplicate or unexpected recipients, and prove each separately decrypts a fixture before trusting the escrow, given the orphaned Talos key documented in openbao-estate-credentials.md. -->
<!-- codex: A read-only bind mount still lets a networked container with kubeconfig read and transmit the private key. Use a short-lived network-disabled decryptor with no kubeconfig or checkout mount, pipe its output to the separate restore client, remove the container and disconnect the medium after use. -->
<!-- codex: Keep escrow physically separate from the backup medium and record the recipient identities for each generation. Retain the matching private keys across rotation until every dependent generation expires. -->

**D5 Restore drill (e).** Namespace `sp-restore-drill`: PSA `restricted` enforce, default-deny ingress and egress,
no ingress rule, no Cilium entity rule, no DNS egress, so nothing can reach live Keycloak, Google, or the cluster
apiserver; `automountServiceAccountToken: false`. Postgres side: a single plain postgres pod from the pinned CNPG
image with an `emptyDir` data dir (no operator, no PVC, no Retain PV), `pg_restore` of the decrypted stream, then
row/schema checks (realm `sp-login` exists, `\dt` count equals the dump's TOC). SQLite side: emptyDir volumes sized from
the manifest, extracted as uid 10001 with umask 077, then the verifier (a repo script delivered by ConfigMap, run with
`python -I`, before any app starts) does the owner's checks: expected DBs present, non-empty, no symlink traversal;
`mode=rw` URI open (WAL recovery); `integrity_check == [('ok',)]` and `foreign_key_check == []` per DB, no rows
printed; path inventory and `schema_migrations` equal the manifest; the one-founder query and workspace-to-customer
match; on restored `identity.db` only `BEGIN IMMEDIATE; DELETE FROM tickets; COMMIT;` then `count(*) = 0`. The
verifier never starts the app; if an app start is wanted it is `hosted_app(..., scheduled=False)`, never the web CLI.
<!-- codex: Refuse an existing drill namespace, create the deny policies before any data-bearing pod and inspect effective Cilium grants. Prove denial to live identity, the public authority, Google, DNS and the API using direct addresses and policy verdicts before decrypting, since stopped Keycloak and failed DNS can both produce false passes. -->
<!-- codex: The drill namespace is included in both Velero schedules even though volume-policy.yaml skips emptyDirs. Keep sensitive data out of API objects and pod logs, exclude any necessary drill Secret from API-object backups, and account for Talos etcd snapshots when choosing how to deliver restored secrets. -->
<!-- codex: identity/cnpg.yaml specifies the tag 17.11 without a digest. Pin the resolved image and matching client tools, and rehearse explicit non-root initdb, writable PGDATA and socket directories, server readiness and the identity database bootstrap without relying on the operator's entrypoint. -->
<!-- codex: A dump TOC includes indexes, constraints and data entries, so its total cannot be compared with the psql table listing. Compare qualified table names and exact per-table counts captured on the quiesced source, plus sp-login, sp-provision, the Google broker, the callback and absence of sp-install. -->
<!-- codex: Size ephemeral-storage requests and limits for expanded data, WAL, indexes and recovery headroom, and check node capacity before loading. Default emptyDir writes plaintext to node storage, potentially the QNAP-backed CP disks in ADR 0043, and namespace deletion provides no secure-erasure guarantee. -->
<!-- codex: Validate archive paths, types, duplicate entries and link destinations before extraction into fresh emptyDirs. Prevent escape through hard links or symlinked ancestors and check SQLite sidecars as well as the DB paths before opening anything writable. -->
<!-- codex: Compare the extracted inventory before WAL recovery, which can create, modify or remove journal files. Use the registry and captured inventory to enumerate expected databases independently, so a missing workspace cannot disappear from the verification loop. -->
<!-- codex: The closed Phase 2 policy can legitimately have no customers or workspaces. Define the one-founder assertion per applicable customer and distinguish an empty customer set from an existing customer with zero founders, retaining the owner's required checks. -->
<!-- codex: The parent explicitly gates Phase 2.5 on a restored set that starts. After the owner's checks and ticket deletion, require restored Keycloak readiness and an application health check using hosted_app(..., scheduled=False) with the matched secrets, keeping the worker, installer and scheduled work disabled. -->
<!-- codex: emptyDir is pod-local and default-deny also blocks communication between drill pods. Specify the pod layout and local database endpoint for the startup test, for example co-locating Keycloak and PostgreSQL on loopback, and ensure the restored app sees the exact volumes the verifier checked. -->
Teardown deletes the namespace, then lists PVs/LUNs labelled or named for `sp-restore-drill` and fails if any remain
(emptyDir means zero is expected; a non-zero count is removed with `tridentctl delete volume`).
<!-- codex: Remove automatic Trident deletion from this recipe. Unexpected storage is a failed safety invariant requiring owner investigation using claimRef, UID and volume handle, since a name or label match cannot establish that a LUN is disposable. -->
<!-- codex: Track the namespace UID and run identity, clean up on failure or interruption, and wait for deletion to complete. Refuse teardown of a namespace recreated by a different run. -->

**D6 Recipes (f).** All tooling (kubectl, age, pg client, python) runs in one pinned tooling container on a 10.251.x
Docker network with the kubeconfig mounted read-only; the host runs only git and `just`.
<!-- codex: The workstation's default context is home-lab, a different cluster. Require an explicit admin@ai context and expected cluster identity on every operation, with distinct source and drill namespace checks before any writable exec or deletion. -->
<!-- codex: A Docker subnet supplies addressing without restricting destinations, and a read-only kubeconfig still grants its full privileges. Document the trusted Docker host, bound the client's network access and keep the restore data path unable to execute against live application pods. -->
- `just sp-backup-check`: the D1 preconditions, read-only; safe to run any time.
- `just sp-backup`: check, dump (deadline 20 min), tar per volume (30 min each), encrypt, hash, write manifest,
  re-read every artifact (`age -d | tar -t`, `pg_restore --list`), delete the one-off pod; exits nonzero on any step.
<!-- codex: This recipe cannot decrypt with the public recipients that D4 makes available. Keep capture public-key-only, verify ciphertext reads and hashes there, and make full decryption and inspection mandatory in the separate owner-assisted drill before declaring the set verified. -->
<!-- codex: Check every pipeline component and remote exit status, forbid concurrent captures, and publish staged artifacts atomically with a completion marker only after success. An interrupted exec can still leave age successfully encrypting a truncated input. -->
<!-- codex: pg_restore listing reads only the archive TOC and can close its input before age authenticates the final chunk. Ensure a complete authenticated read of every ciphertext and require an error-free full restore, handling early-closing consumers explicitly. -->
- `just sp-restore-drill STAMP KEYFILE`: build the namespace, restore, verify, print PASS/FAIL per check only.
<!-- codex: Validate STAMP against a fixed format and verify the complete trusted manifest before consuming any archive. Prevent raw database errors, tar filenames, subprocess tracebacks and Kubernetes diagnostics from escaping the PASS/FAIL output contract. -->
- `just sp-restore-drill-down`: teardown plus the PV inventory.
No recipe commits, merges, scales, or touches Flux; the scale-down and resume stay reviewed commits.

## Critical files

- `docs/runbooks/specpulse-hosted.md`: new "Offline backup and restore drill" section; "Maintenance scale-down" linked.
<!-- codex: Include the actual disaster-recovery sequence into a fresh CNPG initdb cluster and replacement PVCs, keeping ingress, Keycloak, installer and app gated until the matched set is restored. Account for the new operator-generated sp-identity-pg-app password and prevent the empty-database bootstrap or bootstrap-admin procedure from being mistaken for recovery of populated data. -->
- `justfile`: the four recipes. `scripts/specpulse-backup.sh`, `scripts/specpulse-restore-drill.sh`,
  `scripts/specpulse-restore-verify.py`.
- `kubernetes/apps/specpulse-hosted/backup/`: `recipients.txt`, the one-off pod and drill manifests as templates NOT in
  any Flux path (nothing the Kustomization reconciles), `README` pointer only in the runbook.
- `scripts/tests/test_specpulse_hosted_backup.py`: manifest policy tests (restricted, read-only mounts, no egress, no
  Flux path) and verifier tests on synthetic SQLite files.
- Not touched: edge, Cloudflare, Velero, `rclone-offsite`.

## Verification

1. Unit tests: the verifier against synthetic fixtures (good DB, corrupt page, FK violation, two founders, zero
   founders, orphan workspace, empty DB, missing DB, symlink, WAL-only recovery), each fails with the right check.
<!-- codex: The good fixture and valid WAL-only recovery must pass. Add a committed row present only in WAL, a pending rollback journal, ticket invalidation with unrelated rows preserved, a valid empty deployment and mismatched migration and inventory cases. -->
2. Manifest tests: pod policy, readOnly mounts, no network path, templates outside Flux paths, digests pinned.
<!-- codex: Add orchestration tests with a stub Kubernetes client for a completed installer, active bootstrap-admin, same-node PVC writer, primary transition, wrong context, unexpected namespace and writer restart during capture. Static manifest tests cannot exercise these decisions. -->
3. Local Docker rehearsal on synthetic volumes (Postgres + SQLite, a live-style WAL left behind): tar, encrypt, decrypt,
   restore, verify; confirm the original files are byte-identical after the copy (hash before and after).
<!-- codex: Compare the restored files against the originals before recovery, including owners, modes, link targets and sparse-file contents. Exercise mount roots and lost+found matching the runbook, and repeat the metadata checks on real CSI mounts. -->
<!-- codex: Inject wrong keys, corrupt final ciphertext chunks, mixed generations, failed remote producers, interrupted streams, insufficient disk space and timeouts. Require nonzero results, no accepted partial generation, preserved previous backups and no plaintext in observable logs or workstation files. -->
4. Live (owner window, after quiesce): `just sp-backup`, then `just sp-restore-drill`, then teardown, with the PV count
   at zero. Membership checks need real members and are phase 3's.
<!-- codex: Exercise the actual exec transport at representative volume size before the outage, including sustained throughput and timeout behavior. Record elapsed capture time and confirm the maintenance budget can still accommodate resume. -->
<!-- codex: Run the acceptance drill from the disconnected medium after reconnecting it for read-back, using the escrowed identity and independently recovered configuration. Record the set identifier, isolation verdicts, startup results, teardown and successful live resume without retaining sensitive output. -->

## Open points for review

- Is workstation-plus-offline-medium acceptable as "off the NAS" until the Drive leg exists?
<!-- codex: Yes, provided the workstation storage is genuinely independent of the QNAP and the verified medium is detached and separately held. Document the remaining site-loss exposure if both copies stay in the same location and the manual recovery-point interval through Phase 3. -->
- emptyDir in the drill gives up a test of the CNPG bootstrap/recovery path; is that wanted separately?
<!-- codex: Keep emptyDir for the Phase 2.5 logical restore and startup gate. A separate CNPG initdb and logical-import rehearsal can validate the operator-generated credentials and Flux recovery order before relying on them for disaster recovery, while physical recovery bootstrap would require a compatible physical backup source absent here. -->

<!-- codex-review-status: complete -->