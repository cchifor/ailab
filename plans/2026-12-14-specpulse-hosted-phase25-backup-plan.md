# SpecPulse hosted, Phase 2.5: offline backup and restore mechanics

Date: 2026-12-14. Status: FINAL after Codex rounds 1 and 2 and Fable; implementation follows. Parent:
`plans/2026-12-14-specpulse-hosted-signin.md` "Phase 2.5". Edge files (phase 3) are out of scope. The recurring schedule
and the alerts are not built here, but they are a PHASE 4 PREREQUISITE: phase 4 requires them BEFORE DNS publication.

## Context

State lives in the Keycloak database (CNPG `sp-identity-pg`, `qnap-iscsi`, no WAL archive), the `control` volume
(`/control/identity.db`, `identity.db.lock`, `seats.toml`, api-key) and the `customers` volume
(`/data/workspaces/sp-<32hex>/app.db`, repos, HOME). Velero excludes `specpulse-hosted`; the estate's Kopia backup skips
unmounted volumes; a CSI snapshot stays on the NAS. Every PVC and the CP disks are on the QNAP, so a NAS loss takes the
live data and any NAS-side copy together. Reused patterns: an age public key in Git with the private key kept out of the
cluster (`talos-backup/cronjob.yaml`); the `rclone-offsite` crypt copy to Drive (ADR 0010); the "Maintenance
scale-down" section of `docs/runbooks/specpulse-hosted.md`.

Owner decisions (2026-12-14): the private key goes to the password manager and the encrypted sets go to Drive; no USB.

## Approach (decisions)

**D1 Baseline, quiesce, resume.** BEFORE the first stop commit, `just sp-backup-baseline` records, from the running
stack: pod image IDs (resolved digests, CNPG image included), `config-revision`, the three Flux `lastAppliedRevision`s,
and the installer Job name resolved from the applied install revision (`git show <rev>:` the install `job.yaml`; never
hard-coded to `install-r1`, since a rebuild advances to `-r2` and Flux prunes the old Job). The two stop commits are
then checked: `git diff` between the baseline and stopped revisions may touch only replica counts, and the expected
stopped revisions derive from them. Order: app `replicas: 0`; once applied, `identity` to 0; never `suspend`. Pre-checks
from the runbook: ingress closed, no provisioning in progress; before the second commit `web` and `provision` have
exited, including terminating pods. `just sp-backup-check` (read-only) and `just sp-backup` REFUSE unless all hold,
sampled twice 20 s apart: both Deployments at 0; applied revisions equal the derived ones; every non-terminal pod
(terminating ones and `kc-bootstrap-admin` included) is a `sp-identity-pg-*` instance, the baseline's completed
installer Job's Succeeded pod (the Job must show completion), or this run's copy pod; no `identity` session other than
ours; each claim resolved to its PV with every old attachment gone BEFORE the copy pod is created.
**The copy pod is admitted by UID** (recorded at create, a dedicated label) together with its expected attachments,
both claims on its own node; any other pod naming a claim fails. From pod creation to the end of capture a pod
and CNPG-primary WATCH (owner and instance UIDs) runs; every pod UID seen is logged, so a writer that starts and exits
between samples, a gap in the watch, or a primary transition fails the run (orchestration test: a writer that vanishes
before the final sample). Resume is the reverse (Keycloak Ready, then the app); a failed capture leaves the volumes
untouched, so resume is always allowed; post-resume: Keycloak Ready, app 2/2, worker health.
**The outage clock** starts at the first stop (`sp-backup-check --start-clock`, persisted) with a 90 min budget. The
capture allowance is `90 - elapsed - 15` (cleanup and resume reserve); one deadline clock, every exec carries the
remainder; below 20 min the recipe refuses. Resume happens right after capture frees the claims. Drive upload,
read-back, and the drill are OFF the outage path; the set stays UNVERIFIED until they pass. The copy pod has
`activeDeadlineSeconds`; a manual stranded-pod procedure is in the runbook (claims must be free before resume).

**D2 PostgreSQL dump.** On the CNPG primary over its local socket, no new 5432 client. Before and after: `Cluster`
`currentPrimary == targetPrimary ==` the chosen instance, `pg_is_in_recovery()` false, pod UID and container recorded;
any change fails. Only the Keycloak database: `pg_dump -Fc --no-acl identity`; no globals dump. Binary `kubectl exec`
without a TTY, stderr separate, verified TLS, no tracing. The dump may hold the Google broker client secret, so it is
treated as secret-bearing. At capture, from the quiesced primary: qualified table names with exact counts, `sp-login`,
`sp-provision`, the enabled Google broker, the app client's exact redirect list (only `https://specpulse.ai/auth/callback`),
and the ABSENCE of `sp-install`. (The Google console's broker URI is registered externally; it is not evidence from the
dump.) The restore side is in D7.

**D3 PVC copy and capture evidence.** A one-off pod with a DEDICATED label matching no grant (policy allows are additive),
restricted PSA, uid/gid 10001, no `fsGroup`, `persistentVolumeClaim.readOnly: true` AND `readOnly` mounts, drop ALL,
seccomp RuntimeDefault, no token, default-deny and no egress, `activeDeadlineSeconds`, resource limits; the pinned
SpecPulse image. The recipe checks effective mount flags, unchanged source owners and modes, and that the image has GNU
tar with ACL, xattr and sparse support; special files or unsupported metadata fail the run. Per volume: `tar
--numeric-owner -p --xattrs --acl --sparse`, excluding each root's `lost+found`. Mount roots are `2775 0:10001` on
`qnap-iscsi` (observed 12-14): the audit tolerates the root's mode, enforces `10001:10001` on every app-owned entry,
and records the roots separately. Any other uid stops the run. Before copying, the pod checks that every database and
its `-wal`, `-shm`, `-journal` sidecar is a REGULAR, unaliased file (no symlink, hard-link alias, or linked parent).
**Independent baseline:** from the live read-only mount the pod emits a structured, filename-safe inventory (type,
mode, uid:gid, size, link target, per-entry hash; NUL-delimited, never printed). The `schema_migrations` baseline and
per-table counts come from a DISPOSABLE COPY of the databases with their journals in the pod's memory-backed scratch
(the copy is opened, the source never is; memory limits cover it). The manifest binds: STAMP, the recipient, exact
artifact names, byte lengths and CIPHERTEXT sha256 of the dump and both archives, the inventory, counts,
`schema_migrations`, the three encrypted SOPS Secrets' exact Git revisions, the applied Flux revisions and the baseline
image IDs. It is itself encrypted; the recipe prints its sha256 and the owner records it, keyed by STAMP, in the
password-manager entry; the drill compares it, then checks every downloaded object against it before use. Escrow of the
SOPS age key is OUT of scope (estate residual); but the drill proves recoverability (D7).

**D4 Integrity of the stream.** A binary pass-through (`passthru`) forwards the same bytes to stdout, counts and hashes
them, and writes one framed `SPDIGEST <sha256> <bytes>` line to stderr at EOF; it exits nonzero on any write error and
the producer wrapper waits for every helper (no async `tee`). It runs at the producer (pod, or the CNPG primary) and
the workstation recomputes over the received plaintext BEFORE age; any mismatch, missing frame, or nonzero status
from any component or from the remote fails the run. Rehearsed on both pinned producer images. A cut TOC or `tar -t` is
never evidence. Captures are staged, locked against concurrency, and published atomically with a completion marker only
after success; the previous verified generation is kept until its successor passes a drill. **`just sp-backup` never
decrypts:** it holds only the public recipient, checks ciphertext sizes and sha256, and reports the set UNVERIFIED.
In the drill every stream gets a COMPLETE authenticated age read (drained and checked, or authenticated in a separate
pass) before extraction or import, so an archive-boundary stop cannot hide a bad final chunk.

**D5 Key custody.** One dedicated age keypair (not the SOPS or talos-backup key), generated in a network-disabled
container; the private key leaves only via ONE clipboard copy into the password manager (the editor/clipboard shim
pattern), after excluding clipboard history, cloud sync and managers, and cleared after paste, ingestion, cancellation
or failure; never on disk, transcript, argv, CI or OpenBao. One public recipient in Git at
`kubernetes/apps/specpulse-hosted/backup/recipients.txt` (ABSENT until the owner generates the key, so the recipe fails
closed). EXACTLY one recipient: more than one, duplicates, or any key other than the independently confirmed public key is
rejected on every capture; the fixture is run with the identity fetched from the password manager. No spare (a second
private key in the same place adds exposure, not recoverability). Retain the matching entry and each generation's dated
digest until every dependent set expires; rotation keeps the old private key. Every container that sees plaintext or
the key (keygen, decryptor, tooling) runs with `--log-driver=none`, `--tmpfs` scratch, `--ulimit core=0`, no network
(keygen, decryptor), no kubeconfig and no checkout mount (decryptor); a failure-path test with a synthetic secret
checks it is absent from `docker logs` and from files. Windows paging stays a residual. Sets stay on the workstation
OUTSIDE any worktree, owner-only, with recipient recorded per generation.

**D6 Drive copy.** `rclone-offsite` mirrors only `velero` and `talos-etcd-backups`, uses `--ignore-existing` with Drive
trash off, and ADR 0010 records that a new directory in the Velero bucket broke validation. So: a dedicated versitygw
bucket `specpulse-backups`, a bucket-scoped uploader key (workstation container, no Drive credentials) and a read-only
source key in-cluster, and a SEPARATE, UNSCHEDULED job (a suspended CronJob with an impossible schedule, started by
`kubectl create job --from`) so the nightly CronJob and its two legs are untouched. It copies to
`gdrive-crypt:specpulse-backups/<STAMP>/` with `rclone copy` (never `sync`, non-deleting), immutable per-generation paths,
completion marker last, a source-floor check against the small bucket, and pruning only as a separate, post-verification
step. The recipe triggers it after a COMPLETE upload and waits (bounded) for this run's success. Read-back: a fresh
download into an empty directory using independently recoverable Drive authorization and the crypt password/salt
(ADR 0010), failing on missing objects or any fallback to the workstation copy. Tests: interrupted upload, retry, source
loss above the floor, failed Drive write. The leg ships as its own commit and PR.

**D7 Restore drill.** Namespace `sp-restore-drill`: refuse if it exists; record namespace UID and run id OUTSIDE the
process (state file) so a restarted `sp-restore-drill-down` can remove strays; waits for deletion; refuses another run's
namespace. PSA `restricted`; default-deny both ways BEFORE any data pod; no DNS. Orchestration keeps `admin@ai`
(identity-checked); the DATA client gets a drill-scoped ServiceAccount, a Role in `sp-restore-drill` (get/list pods,
create pods/exec only) and a ~10 min TokenRequest, kubeconfig in tmpfs; a check proves exec into `specpulse-hosted`
is FORBIDDEN with it. Unrestricted host egress stays a residual. Isolation proof before data: probes at direct controlled
addresses (live `identity`, apiserver, a public address, Google) and DNS over UDP and TCP 53, and the effective Cilium
policy of the actual pod; a missing verdict is INCONCLUSIVE, not a pass. No Secret objects carry data: the plaintext is
streamed by `exec`. ONE pod, containers on loopback, GATED IN ORDER by release signals on memory-backed scratch
(Fable 4): PostgreSQL first (tag-pinned CNPG image resolved to the manifest digest, a separate bootstrap administrator,
a NON-superuser login `identity` owning database `identity`; log settings suppress statements, COPY context and error
text at the source); `pg_restore --role=identity -O -x -e -d identity` after a complete authenticated read; a fresh
connection as `identity` for the access checks. Keycloak is released only after import and checks pass; the app only
after ticket invalidation and Keycloak readiness. The original install, keys and Google SOPS files are recovered at the
recorded Git revisions and DECRYPTED with the matching estate identity; policy, clients and root stream into the web
container's memory-backed `/run/secrets`; nothing is regenerated. Memory-backed volumes are sized with memory requests
and limits (they count against the writer), disk-backed `customers` with ephemeral-storage limits (residual: plaintext on
node storage).
Order: (1) validate STAMP and the manifest digest (against the owner's entry), (2) validate tar paths, types, duplicates,
link targets; extract as uid 10001, umask 077 with `--same-permissions --acls --xattrs`; (3) compare the extracted
inventory with the captured one BEFORE any WAL recovery: byte lengths and content hashes for regular files, link targets,
membership and metadata for directories (directory `st_size` ignored, the audited roots excluded); (4) the owner's
checks per present DB (the registry enumerates the expected ones): present, non-empty, sidecars regular and unaliased,
open `sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True)`, `integrity_check == [('ok',)]`,
`foreign_key_check == []`, no rows printed; the recovered `schema_migrations` and logical contents equal the baseline
(exact inventory equality lives only in step 3); one founder per applicable customer, an EMPTY customer set
distinguished from a customer with zero founders; workspaces match known customers; on `identity.db` only
`BEGIN IMMEDIATE; DELETE FROM tickets; COMMIT;`, reopen, `count(*) = 0`, unrelated rows kept; (5) PG counts equal the
captured ones, the realm, client, redirect and Google broker present, `sp-install` absent, as `identity`; (6) START
gate (parent): restored Keycloak ready and the app health via `hosted_app(..., scheduled=False)` with worker,
installer and scheduler off, on the exact volumes verified; never the normal web CLI. Output: PASS/FAIL per named check
only; the server processes also log nothing sensitive (PostgreSQL at source, Keycloak error level), tested with a
sentinel absent from pod logs and from Loki. A non-sensitive acceptance record keyed by STAMP and the trusted digest
(Drive read-back, configuration, isolation, integrity, startup, teardown, live resume). Teardown deletes the namespace
and lists PVs: any PV is a FAILED INVARIANT reported to the owner with claimRef, UID and volume handle; never
`tridentctl delete`. The data pod has its own lifetime bound.

**D8 Recipes.** One pinned tooling container (kubectl, age, pg client, python) on a 10.251.x Docker network; the
decryptor is a SEPARATE container. `admin@ai` explicit plus a cluster-identity check on every operation; distinct source
and drill namespace checks before any writable exec or delete. `just sp-backup-baseline`, `sp-backup-check`, `sp-backup`,
`sp-restore-drill STAMP`, `sp-restore-drill-down`. No recipe commits, merges, scales or touches Flux.

## Critical files

- `docs/runbooks/specpulse-hosted.md`: "Offline backup and restore drill", and the real disaster-recovery sequence (fresh CNPG
  initdb, replacement PVCs, ingress, Keycloak, installer, app gated until the set is restored; the new operator-generated
  `sp-identity-pg-app` password; the empty-database bootstrap and bootstrap-admin are NOT recovery). Step 5 root wording done.
- `justfile`; `scripts/specpulse-backup.sh`, `scripts/specpulse-restore-drill.sh`, `scripts/specpulse_backup/` (library,
  passthru, verifier, templates). Pod and drill manifests are templates here, in no Flux path.
- `kubernetes/apps/backup/backup-offsite/`: the separate job (own commit). `scripts/tests/test_specpulse_hosted_backup.py`.
- Absent on purpose: `kubernetes/apps/specpulse-hosted/backup/recipients.txt`. Not touched: edge, Cloudflare, Velero.

## Verification

1. Verifier unit tests on synthetic SQLite: good DB and WAL-only recovery PASS (committed row only in WAL; pending
   rollback journal; valid empty deployment); corrupt page, FK violation, two or zero founders, orphan workspace, empty,
   missing, symlink, LINKED SIDECAR, migration or inventory mismatch each FAIL with the right check; ticket deletion keeps
   unrelated rows.
2. Policy and orchestration tests (stub Kubernetes client): restricted pod, both read-only flags, dedicated label, no
   `fsGroup`, digests pinned, templates outside Flux; completed installer (also `-r2`), active bootstrap-admin, same-node
   writer, copy pod admitted by UID, primary transition, vanishing writer, wrong context, unexpected namespace, clock
   below 20 min; data-client Role grants only the three verbs; recipient rules (two, duplicate, wrong key).
3. Docker rehearsal on synthetic volumes with real Postgres and age: capture, encrypt, drill; originals byte-identical
   before and after; restored owners, modes (setgid, owner-only), link targets, sparse contents; fault injection (wrong
   key, corrupt last chunk, mixed generations, failed producer, truncated stream, no space, timeout) exits nonzero, keeps
   the previous generation and leaves no plaintext in logs or files, including a synthetic-secret check on `docker logs`.
4. LIVE (the operator's window): exec transport at representative size first, then the full sequence, Drive read-back,
   drill, teardown with zero PVs, resume, post-resume checks, and the Loki sentinel test.

## Review notes (no round 3)

- Codex round 1: the signed manifest pushback was dropped; the owner-held digest stands.
- Pushback kept: no second recipient (two keypairs, either decrypts all; same custody place). Everything else accepted.
- Pushback kept: Windows paging, Docker Desktop crash dumps and unrestricted host egress are residuals, mitigated as D5/D7.

## Residuals

- The private key sits on the online workstation's clipboard during a drill; one site holds the NAS and the workstation;
  Drive is the only off-site copy; the recovery point is the last accepted run, and a newer UNVERIFIED run is not one.
- Windows paging and host egress; `customers` plaintext on node storage in a drill; the SOPS age key is not escrowed here.

<!-- codex-review-status: finalized -->
