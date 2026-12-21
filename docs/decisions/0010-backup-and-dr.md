# ADR 0010 — Backup & disaster recovery for stateful volumes

**Status:** ACCEPTED (2026-06-15); Layer A live. **Layer B REVISED 2026-06-18** — the deferred
"Velero → Cloudflare R2" plan is replaced by "Velero → versitygw-on-QNAP-NVMe (local) + rclone-crypt →
Google Drive (off-site)" after the user ruled out paid R2 (has 5 TB Google One). Design + engine choice
were workflow/adversarially verified; manifests are pre-staged on `feat/backup-velero` and deploy once
the user provisions versitygw + the Drive OAuth token + an age key. The single load-bearing DR fix (the
Talos secrets bundle off-site) is already merged (PR #28).
**Relates to:** ADR 0007 (k8s storage), the QNAP iSCSI CSI work.

## Context
The QNAP is the **single failure domain** for all network storage (`nfs-csi` + `qnap-iscsi`). ZFS
RAID-Z1 protects against a *disk* failure, not NAS controller death / pool corruption / theft / fire.
Before the platform there was **no restore path at all**: Talos ships no snapshot stack, so the cluster
had no external-snapshotter, no VolumeSnapshot API, and no off-site copy. The durable block payload is
small — essentially the ~10 GiB Prometheus TSDB on `qnap-iscsi` (Retain); Loki/Open-WebUI are nfs-csi.

## Decision
Two layers, built in order. **Layer A now; Layer B deferred** (user choice — start with same-NAS
point-in-time recovery, add off-site DR when warranted).

**Layer A — in-cluster snapshots (LIVE):** vendor the upstream **external-snapshotter v8** (3 CRDs +
`snapshot-controller`, `registry.k8s.io/sig-storage` — explicitly NOT the stale **staging** v5.0.0 image
the QNAP plugin vendors) at `kubernetes/apps/infrastructure/storage/snapshot-controller/`, plus a
`VolumeSnapshotClass qnap-iscsi` (driver `csi.trident.qnap.io`, `deletionPolicy: Delete`) in
`qnap-storage/`. The Trident controller **already runs a `csi-snapshotter` sidecar** (verified 6/6
live), so no Trident change was needed. Gives fast "oops" recovery (drop a bad migration, restore a PVC
from a ZFS snapshot) — but the snapshot lives on the same NAS, so it is **not** DR.

**Layer B — off-NAS DR (REVISED 2026-06-18, free 3-2-1, pre-staged on `feat/backup-velero`):** a real
3-2-1 with no paid object storage. **Copy 2 (local, authoritative)** = single-node **versitygw**
(Versity S3 Gateway, **Apache-2.0** — chosen over AGPL Garage/MinIO for a clean license posture on the
commercial-Strive cluster; MinIO also rejected for CVE-2025-62506 + archived repo) in QNAP Container
Station on the USB-NVMe (POSIX backend, `--sidecar` for xattr-less mounts). **Copy 3 (off-site,
best-effort, encrypted)** = nightly one-directional `rclone sync` of the versitygw buckets through an
`rclone crypt` overlay to the user's 5 TB Google One/Drive (consumer; rate-limited + shared quota — the
weakest link, never the only copy). Producers, all Flux: (1) **Velero v1.18 (chart 12.0.3) + CSI snapshot
DATA MOVEMENT (Kopia)** → versitygw `velero` bucket — captures k8s API objects AND PV bytes; (2)
**talos-backup CronJob** (age-encrypted etcd snapshot via `kubernetesTalosAPIAccess` + a scoped
`talos.dev` ServiceAccount) → `talos-etcd-backups` bucket. **Verified config corrections:** the AWS SDK
only sends its trailing checksum over **HTTPS**, so versitygw is served over **HTTPS** + the BSL sets
`checksumAlgorithm: ""` (NOT `http://` + default CRC32, which fails client-side) + `s3ForcePathStyle:
true` + dummy `region`; the talos-backup leg sets `AWS_REQUEST/RESPONSE_CHECKSUM_CALCULATION=when_required`.
The `VolumeSnapshotClass` is already labelled `velero.io/csi-volumesnapshot-class: "true"`. **Total-loss
fix (DONE, PR #28):** the Talos secrets bundle (cluster/etcd/k8s CA + SA keys) lived ONLY in the
gitignored `terraform.tfstate`; it is now committed SOPS+age-encrypted at
`kubernetes/infra/talos-secrets-bundle.sops.yaml` (DR-only, never applied) so `talosctl gen config
--with-secrets` can reproduce the PKI — without it `bootstrap --recover-from` regenerates a new bundle
→ CA/PKI mismatch → control plane never converges. **DR order:** secrets bundle → machine config →
`talosctl bootstrap --recover-from` → Flux/Trident reconcile → Velero restore (drill it). **Acceptance
gate before trusting:** prove a real Velero backup→delete→restore AND a talos-backup snapshot write+read
against versitygw over HTTPS (no published Velero-v1.18+versitygw golden report). Offline-escrow the
rclone crypt password/salt + the age private key + the SOPS age key, or the off-site copy is
permanently undecryptable in a real site loss.

## Rejected
- **Longhorn / Rook-Ceph replicated CSI** — would remove the NAS SPOF for block, but costs ~1 vCPU +
  1–2 GiB RAM/node + 3× NVMe, colliding with the AI LXC budget (ADR 0009). Revisit only if a true
  zero-RTO HA stateful workload (e.g. a primary DB) appears.
- **Backups to a second dataset on the same QNAP** — same failure domain; not DR.
- **Velero restic/fs-backup** instead of CSI snapshot + data-mover — crash-consistent, slower, no true
  point-in-time; the data-mover path is preferred when Layer B is built.

## Consequences
- Recoverable from accidental deletion/corruption *today* via VolumeSnapshots; **still exposed to a QNAP
  loss** until Layer B ships — this is an accepted, documented residual risk for now.
- One more small controller in `kube-system` (snapshot-controller, 2 replicas).
- Snapshot/restore is k8s-native; validated by a round-trip test (snapshot a PVC, restore into a new PVC,
  confirm data).

## Incident 2026-08-10 — both copies dead at once, silently

Found while auditing Drive usage: copy #2 AND copy #3 were simultaneously non-productive, neither alerting.

- **Copy #2 (Velero), broken 5 days.** A one-off `manual-dumps/agentforge_platform.pre-v3.*.dump` written
  into the `velero` bucket during the v3 cutover made the BSL fail validation — Velero rejects *any*
  unexpected top-level directory in a backup store — so every backup after 2026-08-05 failed. **Never put
  anything in the `velero` bucket by hand.** Only 3 restore points survived.
- **Copy #3 (rclone off-site), broken 41 days.** `--max-delete 100` was a count-denominated guard on a
  Kopia repo whose GC legitimately expires thousands of blobs. Once the backlog passed 100, every run
  aborted before deleting, which grew the backlog, which guaranteed the next abort — a ratchet that could
  not self-heal. It also ran under `set -e` with the legs in sequence, so the velero leg's abort starved
  the talos leg too.
- **Neither was monitored.** No rule referenced the CronJob, and Velero's own metrics were never scraped
  (the chart ships its ServiceMonitor off by default), so no `velero_*` series existed to alert on.

Fixes: the mass-deletion guard is now a *source floor* (assert the source still holds a plausible byte
count before mirroring) which tests the actual threat — a wiped/unreachable source — instead of proxying
it by delete count; the legs run independently and the exit code is aggregated; the Velero ServiceMonitor
is enabled; and `backup-rules.yaml` alerts on **last-success staleness** for all three producers, since
both failures presented as "running but not producing" rather than as an error rate.

## Incident 2026-08-16 — one 19 MB cache volume read as "the backup chain is dead"

`VeleroBackupStale` (critical) fired with the last fully-successful scheduled backup 41 h old. Nothing
about the backup system was actually broken.

**Root cause.** `csi-driver-nfs` implements a VolumeSnapshot by **tar-ing the volume directory** into
the snapshot dir on the same share. `strive-ailab/valkey-data-valkey-master-0` holds Valkey's
append-only file, which grows *while tar is reading it*, so the file outruns the size tar already wrote
into the header and the snapshot dies with `archive/tar: write too long`. 119 of that backup's 131
warnings and all 3 of its errors were this single volume. It is race-dependent — 08-11 failed, 08-12
through 08-15 passed, 08-16 failed twice (daily + weekly).

**Two distinct defects, both fixed:**

1. *A tar-based snapshotter cannot be safe for an actively-appended file.* This is structural to
   csi-driver-nfs, not a misconfiguration, and it applies to **every** nfs-csi volume with an open
   writer (Loki's WAL is the other obvious candidate). Valkey here is a shared cache / rate-limit
   store for ~15 Strive services whose system of record is Postgres, and the volume is 19 MB — so it
   is now labelled `velero.io/exclude-from-backup: "true"` on both the PVC and the PV.
   **That label is LIVE STATE ONLY, and that is a known fragility.** The PVC is created from a
   StatefulSet `volumeClaimTemplate` in the `cchifor/platform` repo, so no manifest in this repo can
   carry it; a re-provision of that PVC brings it back unlabelled and silently re-arms the nightly
   partial failure. `VeleroBackupPartiallyFailing` (below) is what makes that recurrence loud
   instead of silent — it is the compensating control for this gap, not just a nicety. Pin the label
   in the platform repo alongside the `qnap-iscsi` move. That is a
   deliberate, documented "we do not back this up", chosen over the alternatives: moving it to
   `qnap-iscsi` (atomic ZFS block snapshot — the real structural fix, but it lives in the
   `cchifor/platform` repo and needs a data migration) or switching it to Velero fs-backup (needs
   `nodeAgent.disableHostPath: false`, reverting a deliberate Talos PSA decision, *and* a pod
   annotation in that same foreign repo). **The `qnap-iscsi` move remains the right long-term
   answer** and is the follow-up to open against the platform repo.
2. *One volume could blank the whole chain's success signal.* `velero_backup_last_successful_timestamp`
   only advances on a fully `Completed` backup, so a `PartiallyFailed` run is indistinguishable from a
   dead backup system, 36 h later, at severity critical, naming no volume. `backup-rules.yaml` now also
   carries **`VeleroBackupPartiallyFailing`** (`velero_backup_partial_failure_total`, warning, 24 h
   window) so the partial case is named early and specifically while the staleness rule stays as the
   backstop. Verified against live data before merge: the expression matched both of 2026-08-16's
   partial failures.

**Also found: 6 PVCs were never backed up at all, silently.** The AgentForge sandbox volumes
(`af-sbx-{ws,stage,reaper,provision}-*`) are raw `nfs:` PVs with no CSI driver, so Velero logged
`Cannot use CSI data mover ... Fall back to Velero native snapshot` + `VolumeSnapshotter plugin doesn't
support data movement` — a fallback that captures nothing. They are per-job scratch that the reaper
reclaims, so they are now explicitly labelled `velero.io/exclude-from-backup`. Nothing changed about
what is protected; what changed is that it is now *stated* rather than discovered by reading warnings.

**A PVC and its PV are separate resources to Velero**, so both halves need the label — excluding only
the PV leaves the claim in the backup, and a restore would recreate a PVC whose volume was
deliberately never captured. Five of the six pairs are now symmetric in this repo. The sixth cannot
be: PV `af-sbx-stage-tenant-zero-platform-dev` is excluded here, but its claim lives in the
**`agentforge-tenants`** repo (Flux Kustomization `agentforge-tenants`, `path ./tenants`, labelled
`app.kubernetes.io/managed-by: agentforge-cp`) and carries no label.

### Exclusions this repo cannot express

Both of these are live-state-only and will silently revert if the object is re-provisioned. They
belong together because they share one failure mode — *the label is not where the object is defined*:

| Object | Defined in | Consequence if re-provisioned |
|---|---|---|
| PVC `strive-ailab/valkey-data-valkey-master-0` | `cchifor/platform` (StatefulSet volumeClaimTemplate) | nightly partial failure re-arms |
| PVC `af-tenant-tenant-zero-platform-dev/af-sbx-stage-tenant-zero-platform-dev` | `agentforge-tenants` (`./tenants`) | claim silently re-enters the backup |

`VeleroBackupPartiallyFailing` is the compensating control for the first. The second is benign today
(the claim is captured, its data is not, and the data is scratch) but it is an inconsistency that
should be closed in the owning repo rather than carried here.

### OpenBao's root material is not in Velero (2026-12-19)

Both schedules include the `openbao` namespace, and Velero's resource tarballs are not Kopia-encrypted: a
copy of the unseal key next to the vault's storage, on the NAS bucket and in its Drive copy, would let anyone
with that bucket unseal the vault and act as root. So the five Secrets that hold OpenBao's unseal key or a
privileged token (`openbao-keys`, `openbao-breakglass-token`, `openbao-operator-provisioner-token`, and,
during a first bootstrap only, `openbao-bootstrap-token` and `openbao-boot`) carry
`velero.io/exclude-from-backup=true`, which Velero honours on each item's own labels. Their writers are the
retired AgentForge image's code or a hand ceremony, so no manifest can carry the label: the
`openbao-backup-exclusion` CronJob (`security/openbao/backup-exclusion.yaml`) patches it onto them every 15
minutes, and `OpenBaoSecretNotExcludedFromBackup` pages when one stays unlabelled for 35 minutes, which also
covers kube-state-metrics losing the label. The CronJob's `patch` grant on those five names is not label-only
by itself: a ValidatingAdmissionPolicy denies its ServiceAccount every change but that label, and the read
that a patch's answer allows stays an accepted residual, no wider than who can already run pods in
`openbao`. The other residual is a Secret written in the 15 minutes before a backup, which only a first
bootstrap does. Recovery uses the escrows instead of Velero: the SOPS copy of `openbao-keys`
(`kubernetes/infra/openbao-unseal.sops.yaml`, verified against the live Secret on 2026-12-19), then the
owner's tier-0 escrow bundle, which also holds the breakglass token (`docs/runbooks/openbao-recovery.md`,
"Restoring OpenBao without its Secrets in Velero"). Backups taken before the label were left untouched and
age out under their TTLs. The last one holding the Secrets is the last weekly before the labeller's first
run: the weekly of 2026-12-13, expiring 2027-01-12, if that run came before the weekly of 2026-12-20 03:00Z,
and otherwise that weekly, expiring 2027-01-19. The pull request that added this records which, from the
first backup after its merge. The nightly sync removes each Drive copy after Velero's garbage collection.

### OpenBao raft snapshots (2026-12-20)

A wipe of the vault loses every KV document nothing re-seeds, and the transit signing keys exist nowhere but in its
storage, so a raft snapshot is their only copy. The Velero copy of `data-openbao-0` is a crash-consistent volume, and
since 2026-12-19 it travels without its key. CronJob `openbao-snapshot` (`security/openbao/raft-snapshot.yaml`) now
takes an application-consistent snapshot every night at 00:30Z with a dedicated, snapshot-only k8s-auth role
(`raft-snapshot-provision-job.yaml`: `read` on `sys/storage/raft/snapshot`, a 5-minute batch token), checks its four
members and digests, encrypts it with sops to the owner's escrow recipient, and writes it to its own versitygw bucket
`openbao-snapshots` under a unique name (the UTC second plus random hex). It is not written to
`talos-etcd-backups`, whose owner key could delete the etcd snapshots, nor to the `velero` bucket (a foreign top-level
directory there broke backup-store validation, 2026-08-05).

Its key is write-only (PutObject and AbortMultipartUpload; no List, GET or HEAD), so a leaked uploader key can add
objects but neither read a snapshot nor see what exists, and the uploader cannot read back what it wrote: it makes
two PUTs, the ciphertext and then its sha256 sidecar, and succeeds on their 2xx. Each PUT carries Content-MD5 and
`If-None-Match: *`, which versitygw enforces, so a 2xx means intact bytes under a name that did not exist: changed
bytes get 400 BadDigest, a replay or a collision 412, and either fails the Job. Verification is therefore a separate
job with the read-only key: CronJob `rclone-openbao` (ns `backup-offsite`, 01:00Z) downloads each new pair, checks
the ciphertext against the sidecar before any Drive write, copies exactly the verified files to the crypt remote
with `copyto --immutable`, cryptchecks them, marks the pair `.verified` only after that check, and fails without
tonight's verified pair. What only the admin key could remove (old orphans and mismatches, foreign or future names)
is logged, not failed on, so it cannot keep the verifier red. It is not a leg of the 04:00Z
`rclone-offsite` run, whose 22h deadline and 48h staleness bound are too slow for a nightly restore point. Nothing
deletes a snapshot (about 1 MB a night, 0.4 GB a year): a stalled producer can never age out the last good one, and
pruning is a manual admin-key act. `OpenBaoSnapshotStale` (26h) and `OpenBaoSnapshotFailed` watch the uploader,
`OpenBaoSnapshotVerifyFailed` (immediate) and `OpenBaoSnapshotUnverified` (26h) the verifier. The bucket has no
versioning (versitygw answers 501) and no object lock; object lock needs a new bucket and is a possible later
hardening. Snapshots are not pruned yet (the runbook says how, with the admin key). The restore path, `restore -force` after a re-initialisation included, is
proven between two disposable servers in the script tests and on real data by the suspended, operator-run
`openbao-snapshot-drill` (`docs/runbooks/openbao-recovery.md`, "Raft snapshot"). Tier 0 and the key separation are
ADR 0021 §5.
