# SpecPulse hosted, Phase 2.5: offline backup and restore mechanics

## Codex Review

- **Revise before the live rehearsal.** Resume as soon as the local capture releases both claims. Drive transfer and the isolated drill can then fail or retry without prolonging the outage.
- **Keep the single password-manager key and the owner-held digest.** No signing key is needed. The digest must cover a manifest that identifies every ciphertext in the generation.
- **Keep the dedicated bucket and Drive leg.** Define the manual trigger, protect the previous verified generation and prove read-back without the NAS or live cluster credentials.
- **Tighten the workstation and restore boundaries.** Prevent Docker and clipboard retention, limit the restore client's Kubernetes rights and demonstrate startup with the original configuration recovered from Git.

Date: 2026-12-14. Status: DRAFT v2 after Codex round 1 and Fable; nothing built. Parent:
`plans/2026-12-14-specpulse-hosted-signin.md` "Phase 2.5". Edge files (phase 3) are out of scope. The recurring schedule
and the alerts are not built here, but they are a PHASE 4 PREREQUISITE: phase 4 requires them BEFORE DNS publication.

## Context

State lives in the Keycloak database (CNPG `sp-identity-pg`, `qnap-iscsi`, no WAL archive), the `control` volume
(`/control/identity.db`, `identity.db.lock`, `seats.toml`, api-key) and the `customers` volume
(`/data/workspaces/sp-<32hex>/app.db`, repos, HOME). Velero excludes `specpulse-hosted`; the estate's Kopia backup skips
unmounted volumes; a CSI snapshot stays on the NAS. Every PVC and the CP disks are on the QNAP, so a NAS loss takes the
live data and any NAS-side copy together. Reused patterns: an age public key in Git with the private key kept out of the
cluster (`talos-backup/cronjob.yaml`); the nightly `rclone-offsite` crypt copy to Drive (ADR 0010); the "Maintenance
scale-down" section of `docs/runbooks/specpulse-hosted.md`.

Owner decisions (2026-12-14): the private key goes to the password manager and the encrypted sets go to Drive; no USB.

## Approach (decisions)

**D1 Quiesce and resume.** Two reviewed Git commits: app `replicas: 0`, then (after it is applied) `identity` to 0;
never `suspend`. Before the first, the runbook's pre-checks: ingress closed and no provisioning in progress. Before the
second, `web` and `provision` have exited, including terminating pods of a previous rollout. `just sp-backup-check`
(read-only, runnable any time) and `just sp-backup` REFUSE unless all hold, checked twice 20 s apart and again at the end
of capture: both Deployments at 0; the three Flux Kustomizations' `lastAppliedRevision` equal the revisions recorded in
the manifest; every non-terminal pod in the namespace (terminating ones included, and the `kc-bootstrap-admin` pod that
carries only the `identity` name label) is either a `sp-identity-pg-*` instance or our copy pod, so any unexpected pod
or any pod naming either claim is a stop; the completed `install-r1` Job and its Succeeded pod are allowed (deleting the
Job would make Flux rerun it) and the Job must show completion; no `identity` database session other than ours and the
instance's own; each claim resolved to its PV, and no `VolumeAttachment` for either PV on another node, waiting for a
previous attachment to clear. Resume is the reverse (Keycloak Ready, then the app); a failed capture leaves the volumes
untouched so resume is always allowed. Post-resume checks: Keycloak Ready, app 2/2, worker health.
<!-- codex: Before the first scale-down, record the running pod image IDs, config-revision and three applied Flux revisions. The app and Keycloak pods are gone by D3, and the two stop commits advance Flux. Derive the expected stopped revisions from those commits, verify the only relevant changes were replica counts and give sp-backup-check that baseline before a manifest exists. -->
<!-- codex: Before scheduling there is no “another node” to test against. Require both old attachments gone, then allow only this run's verified read-only copy pod by UID and its expected attachments during capture. Otherwise the final check rejects the pod that necessarily names both claims, or admits a same-node writer. -->
<!-- codex: A writer can start and exit between the last preflight sample and the final check. Watch pod and primary changes through capture, fail on gaps or an intervening transition and verify the CNPG owner and instance UIDs. Exercise a writer that disappears before the final sample in the orchestration test. -->
<!-- codex: Resolve the expected completed installer from the applied install revision. The runbook's rebuild advances install-r1 to install-r2 and Flux prunes the old Job, so hard-coding r1 blocks all subsequent backups of that deployment. -->
**One elapsed budget (Fable 8):** the OUTAGE budget is 90 min, the operator's; the recipe's own timeout is 60 min of it,
split by a single deadline clock (not stacked per-step timeouts), reserving 15 min for pod cleanup and 15 for resume.
Every exec carries the remaining time. The copy pod has `activeDeadlineSeconds`; the recipe removes it on any exit and
the runbook has a manual stranded-pod procedure (the claims must be free before resume).
<!-- codex: The 60 + 15 + 15 minutes already consume 90 before the two stop reconciliations or Verification 4's upload, read-back and drill. Start the outage clock at the first stop, deduct elapsed time from the capture allowance and resume once cleanup frees both claims. Give off-site verification a separate deadline and keep the set unverified until it passes. -->

**D2 PostgreSQL dump.** On the CNPG primary over its local socket, no new 5432 client. Before and after: `Cluster`
status `currentPrimary == targetPrimary == ` the chosen instance, `pg_is_in_recovery()` false, and the pod UID and
container recorded; any change fails the run. Only the Keycloak database: `pg_dump -Fc --no-acl identity`. No globals
dump (Codex: nothing consumes it; the drill creates the role itself). The restore path (Fable 3) is what CNPG does:
initdb with owner `identity`, then `pg_restore --role=identity -O -x -e` into that database; `--no-owner` at dump time is
inert for the custom format, so it is not relied on. Ownership and access checks run AS `identity`. The stream is
binary, `kubectl exec` without a TTY, stderr separate, verified TLS, no tracing. The dump may hold the Google broker
client secret in full until the broker config proves indirection, so it is treated as secret-bearing: restore errors and
server logs are never printed (D5 output contract). Counts, `sp-login`, `sp-provision`, the Google broker, its callback
and the ABSENCE of `sp-install` are captured at backup time from the quiesced primary (D3).
<!-- codex: On the plain drill pod, create a non-superuser identity login and a database it owns under a separate bootstrap administrator. initdb -U identity would make the access check run as a superuser. Give pg_restore an explicit -d identity and test a fresh connection as the application role. -->
<!-- codex: The runbook's pre-retirement check 2 distinguishes the enabled Google broker from the app client's exact redirect list (only https://specpulse.ai/auth/callback). Google's broker endpoint is registered externally. Check the app redirect on capture and restore, and avoid treating the Google console setting as evidence available from this dump. -->
<!-- codex: round-2: Windows paging and Docker Desktop crash dumps can remain documented residuals. Pipes and tmpfs still allow Docker's logging driver to persist attached stdout, including the generated key and decrypted streams, beyond the deadline. Use --log-driver=none for those containers, use memory-backed scratch for temporary files, disable container core dumps where supported and test failure paths with a synthetic secret. -->
<!-- opus-pushback: Codex asks for workstation swap, crash-dump and temp-file controls. We cannot control Windows paging or Docker Desktop internals from a recipe. The plan keeps plaintext in pipes and RAM-backed tmpfs inside containers, bounds it by the budget, and records the residual under "Residuals" instead of claiming a control. -->

**D3 PVC copy and capture evidence.** A one-off pod with a DEDICATED label matching no existing grant (NetworkPolicy
allows are additive), restricted PSA, uid/gid 10001, no `fsGroup` (Fable 7: nothing recursive; it relies on the root's
group 10001), `persistentVolumeClaim.readOnly: true` AND `readOnly` mounts, drop ALL, seccomp RuntimeDefault, no token,
default-deny plus no egress, `activeDeadlineSeconds`, ephemeral-storage limit; on the pinned SpecPulse image digest. The
recipe verifies the effective mount flags and that source owners and modes are unchanged. It first proves the image has
GNU tar with the used ACL, xattr and sparse options and refuses special files or unsupported metadata.
Per volume: `tar --numeric-owner -p --xattrs --acl --sparse` of the contents, excluding only each root's `lost+found`;
the mount roots are `2775 0:10001` on `qnap-iscsi` (observed 12-14), so the audit tolerates the root's mode, enforces
`10001:10001` on every app-owned entry, and records the roots separately. SQLite is never opened on the source. SpecPulse
runs as uid 10001 on both sides, so ownership is preserved without chown; anything owned by another uid stops the run.
<!-- codex: The archive options cover creation only. Specify matching GNU tar extraction with --same-permissions, --acls and --xattrs as uid 10001, or reject metadata the verifier cannot compare. Check setgid directories and owner-only modes on actual CSI data as well as the Docker fixture. -->
**Independent baseline (Fable 5, Codex):** at backup time, from the live read-only mount, the pod emits a structured,
filename-safe inventory (type, mode, uid:gid, size, link target, per-entry hash; NUL-delimited, never printed). The
`schema_migrations` baseline and per-table counts come from a DISPOSABLE COPY of the databases with their journals made
in the pod's tmpfs (the copy is opened, the source never is). The inventory, counts, `schema_migrations`, the three
encrypted SOPS Secrets' exact Git revisions (install/keys, clients/root/provision, google), the three Flux
`lastAppliedRevision`s and the RESOLVED image digests of every running image (CNPG image included; it is tag-pinned,
Fable 10) form the manifest, which is encrypted. The recipe prints the manifest's sha256; the owner records it in the
password-manager entry, so a replaced ciphertext plus replaced checksum is detected at drill time.
<!-- codex: Directory st_size can differ between Trident and tmpfs even for identical trees. Compare byte lengths and content hashes for regular files, link targets for symlinks and membership and metadata for directories. Keep the separately audited PVC roots out of the emptyDir comparison. -->
Escrow of the SOPS age key itself is OUT of scope: an estate residual, noted, not fixed here.
<!-- codex: Estate escrow can remain separate. Require the drill to recover the recorded revisions from independent Git and actually decrypt all three original SOPS files with the matching estate identity. A Git SHA alone cannot establish recoverability. Stream only policy, clients and root to the web container's memory-backed /run/secrets as app/deployment.yaml requires, without using live Secrets or regenerating values. -->

**D4 Truncation and capture integrity (Fable 1, 2).** At the producer (in the pod, or on the primary) each stream is
piped through `sha256sum` and a byte counter; the workstation computes the same over the received PLAINTEXT before age
and the recipe fails on any mismatch, as it does on a nonzero status from any pipeline component and remote exit code
(`pipefail`, remote status read separately). A cut TOC or `tar -t` is not accepted as evidence. Captures are staged,
no concurrent runs (lock), and published atomically with a completion marker only after success; the previous verified
generation is kept until its successor passes a drill. **`just sp-backup` never decrypts:** it holds only the PUBLIC
recipient, checks ciphertext size and sha256 and that every file reads fully, and says the set is UNVERIFIED. Only the
drill decrypts.
<!-- codex: sha256sum and a byte counter consume their input. Define a binary pass-through that forwards the same bytes, reports a framed digest and count separately and waits for every helper. pipefail alone misses failures in asynchronous tee branches. Rehearse this on both pinned producer images. -->
<!-- codex: D4 computes ciphertext hashes but D3's manifest omits them. Bind STAMP, recipient, exact artifact names, byte lengths and ciphertext SHA-256 values for the dump and both archives inside the encrypted manifest. Compare its ciphertext digest with the owner's entry for this STAMP, then check every downloaded object before use. A different valid dump can have identical table counts. -->

**D5 Key custody and placement.** One dedicated age keypair, not the SOPS or talos-backup key, generated in a
network-disabled container; the private key leaves only via ONE clipboard copy into the password manager (the
editor/clipboard shim pattern of the Google secret); never on disk, in a transcript, argv, CI or OpenBao. One public
recipient in Git at `kubernetes/apps/specpulse-hosted/backup/recipients.txt`. NO second recipient: two recipients mean two
private keys and either decrypts everything; with the password manager as the only home of a key the spare would sit in
the same place, so it adds exposure, not recoverability. If the owner later wants one, it needs its own keypair, proven
against a fixture, and rejection of duplicate or unexpected recipients. The recipe fails closed on a missing recipient,
and the fixture test proves the recipient decrypts a fixture before the first real set (the orphaned talos key shows
the risk). Drills read the key from the clipboard into a short-lived network-disabled decryptor container with no
kubeconfig and no checkout mount; its plaintext is piped to the separate restore client; the container is removed.
<!-- codex: Keep the single clipboard transfer. Exclude both generation and drill transfers from clipboard history, cloud sync and clipboard managers before copying. Clear the entry after paste or ingestion and on cancellation or failure. Removing the decryptor leaves host clipboard copies intact. -->
<!-- codex: Reject more than one recipient, duplicates and any key other than the independently confirmed public key on every capture. An appended recipient still lets the intended key pass the fixture while giving another holder access. Run the fixture with the identity retrieved from the password manager. -->
Sets stay on the workstation in a path OUTSIDE any worktree, explicitly gitignored where reachable and restricted to the
owner; each generation records its recipient. `kubernetes/infra/_out/` is the only repo path already ignored, so no
root-level `_out` is used. The set is also copied to Google Drive (D6). The inventory and migration metadata are inside
the encrypted manifest because they can disclose customers and repositories.
<!-- codex: Retain the matching password-manager identity and each generation's dated digest until the dependent sets expire. Replacing the sole entry on rotation or on an unsuccessful run would make the previous verified set unreadable or unverifiable. -->

**D6 Drive copy.** `rclone-offsite` mirrors only the `velero` and `talos-etcd-backups` buckets, and ADR 0010 records that
adding a directory to the Velero bucket broke backup-store validation, so: a dedicated versitygw bucket
`specpulse-backups` and its OWN rclone leg in `backup-offsite` (with its own source-floor guard, checked against a small
bucket so a near-empty source does not trip or bypass it). Phase 2.5 only ships the manual path: the recipe, after the
local set passes, uploads ciphertext to that bucket; the leg mirrors it to the encrypted Drive remote. Read-back: the
drill downloads the set from Drive and checks the manifest digest before accepting the backup. The leg is a reviewed
Flux change in this phase (a small, separate PR); its schedule and alerts stay with the phase 4 prerequisite.
<!-- codex: rclone-cronjob.yaml runs at 04:00 and invokes both existing legs. Adding a call schedules it immediately, and starting that CronJob by hand runs all legs. Define a separately invocable, unscheduled SpecPulse job, its trigger after complete upload and a bounded wait for this run's success before reading Drive. -->
<!-- codex: The two existing garage remotes have scoped keys. Specify a bucket-scoped uploader, a read-only rclone source, the versitygw CA and a distinct gdrive-crypt:specpulse-backups destination. Keep the Drive credentials out of the cluster-admin and age containers. -->
<!-- codex: The existing sync uses --ignore-existing and disables Drive trash. A partial new set can exceed a byte floor while the previous set is missing locally, deleting the only verified off-site copy. Use immutable, unique generation paths and non-deleting copy, publish completeness last and prune separately after verification. Test interrupted uploads, retries, source loss above the floor and failed Drive writes. -->
<!-- codex: Drive holds an outer rclone crypt layer. Rehearse a fresh download into an empty directory using independently recoverable Drive authorization and crypt password/salt (ADR 0010), without the running cluster's rclone Secret, bucket or local cache. Fail on missing objects or fallback to the workstation copy. -->

**D7 Restore drill.** Namespace `sp-restore-drill` (refuse if it exists; record its UID and run id; failure and
interrupt cleanup; teardown waits for deletion and refuses a namespace of another run). PSA `restricted`, default-deny
both ways created BEFORE any data pod, no ingress, no Cilium entity, no DNS, no token. Before loading data the recipe
proves denial with DIRECT addresses (live `identity`, the apiserver, public authority, Google) and Cilium verdicts,
since a stopped Keycloak or failed DNS also yield false passes. No Secret API objects carry data (Velero and Talos
snapshots would capture them): the decryptor's plaintext is streamed by `exec` into the pod.
<!-- codex: Include explicit DNS denial on UDP and TCP 53 and inspect effective Cilium grants on the actual drill pod. Before publication the authority may have no address and a stopped Service may have no endpoints. Define controlled probe targets and require policy drops, with missing verdicts inconclusive. -->
Layout (Fable 4): ONE pod with containers on loopback, so default-deny blocks nothing needed: PostgreSQL (the tag-pinned
CNPG image resolved to the manifest digest, explicit non-root initdb, writable PGDATA and socket dir, owner `identity`),
restored Keycloak (matched image, `localhost` DB, strict hostname unreachable by design), and the app container for the
health check only. Storage (Fable 6): PGDATA and `control` on `emptyDir medium: Memory`; `customers` is sized from the
manifest and may need disk `emptyDir`, a recorded residual because plaintext lands on node storage (CP disks are on the
QNAP, ADR 0043) with no secure erase. Limits are sized for expanded data, WAL and headroom; node capacity is checked
first.
<!-- codex: Kubernetes starts regular containers concurrently. Gate Keycloak and the app behind explicit release signals so neither can bootstrap or migrate an empty or partially restored store. Wait for PostgreSQL readiness and a successful full import and checks before releasing Keycloak, then release the app only after ticket invalidation and Keycloak readiness. -->
<!-- codex: Memory-backed emptyDir writes count against the writing container's memory, including D3's disposable SQLite copies. Set memory requests, limits and size limits for the writers plus working space, and ephemeral-storage requests and limits for disk-backed expansion. A free-space check alone cannot reserve capacity. -->
Order: (1) validate STAMP format and the manifest digest before any archive; (2) validate tar paths, types, duplicates
and link targets (no hard-link or symlinked-ancestor escape); extract as uid 10001, umask 077; (3) compare the extracted
inventory with the captured one BEFORE any WAL recovery (a WAL recovery can create or remove sidecars), enumerating the
expected databases from the captured registry so a missing workspace cannot drop out of the loop; (4) the owner's
checks, on EACH present DB: expected DBs present and non-empty, no symlink traversal, open
`sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True)`, `integrity_check == [('ok',)]`,
`foreign_key_check == []`, no rows printed; `schema_migrations` and inventory equal the manifest (independently
captured, not circular); the one-founder query per applicable customer, where an EMPTY customer set (legitimate under
the closed policy) is distinguished from a customer with zero founders; every workspace matches a known customer;
on restored `identity.db` only `BEGIN IMMEDIATE; DELETE FROM tickets; COMMIT;`, reopen, `count(*) = 0`, unrelated rows
preserved; (5) PG: qualified table names and exact per-table counts equal the captured ones, `sp-login`,
`sp-provision`, the Google broker, its callback present, `sp-install` absent, run as `identity`; (6) START gate (parent):
restored Keycloak reports ready, and the app health via `hosted_app(..., scheduled=False)` with worker, installer and
scheduler disabled and the exact volumes the verifier checked; never the normal web CLI. Output contract: PASS/FAIL per
named check only; database errors, tar names, tracebacks and kubectl diagnostics never reach the output.
<!-- codex: Require a complete authenticated age read and successful exit for each stream, including the manifest. tar and pg_restore can stop at an archive boundary before the final age chunk. Drain and check the remaining input or authenticate the same immutable bytes in a separate pass before extraction or import. -->
<!-- codex: Check each database and its -wal, -shm and -journal as regular, unaliased files under verified parents before copying or opening in D3 and D7. A valid in-tree link can still redirect recovery or ticket writes, and resolve() follows links before SQLite sees the path. Include a linked sidecar fixture. -->
<!-- codex: Step 4 repeats the inventory equality check after opening SQLite. Keep exact filesystem inventory equality exclusively in step 3, since successful recovery may change journal files. Compare the recovered schema and logical database contents against the independent baseline in step 4. -->
<!-- codex: The output contract is in D7 (D2 cites D5). Enforce it at the server processes too. Alloy tails pod stdout and stderr independently of kubectl. Suppress sensitive PostgreSQL statement and COPY error context and Keycloak diagnostics at source, and test a failed import with a sentinel absent from pod logs and Loki. -->
Teardown deletes the namespace and lists PVs for it; expected zero. Any PV is a FAILED SAFETY INVARIANT: the recipe
stops and reports claimRef, UID and volume handle for the owner; it never runs `tridentctl delete` (Fable 11).
<!-- codex: Interrupt handlers cannot run after workstation loss. Bound the data pod's lifetime independently and persist the namespace UID and run ID outside the process so drill-down can safely remove stranded resources after a restart. -->

**D8 Recipes.** One pinned tooling container (kubectl, age, pg client, python) on a 10.251.x Docker network; the
decryptor is a SEPARATE container. Every operation requires the explicit context `admin@ai` and a cluster-identity check
(the default `home-lab` is another cluster), and distinct source and drill namespace checks before any writable exec or
delete. `just sp-backup-check`, `just sp-backup`, `just sp-restore-drill STAMP`, `just sp-restore-drill-down`. No recipe
commits, merges, scales or touches Flux.
<!-- codex: round-2: Trusting the workstation and allowing API access are reasonable. Docker subnet selection cannot constrain destinations, and an existing admin credential grants full rights even on a read-only mount. Namespace checks catch routing mistakes but cannot enforce the boundary. Keep admin@ai in the orchestration process and give the data client only a short-lived drill-scoped credential for the required pod reads and exec. Prove live exec is forbidden. Document unrestricted host egress as a residual where filtering is unavailable. -->
<!-- opus-pushback: Codex asks to bound the client's network access and note that a read-only kubeconfig still grants its full rights. The client must reach the apiserver, and a container egress allowlist on Docker Desktop is not something the recipe can enforce. Instead: the Docker host is the trusted workstation (documented), the kubeconfig is the workstation's existing admin context with no new grant, and the restore data path only ever targets the drill namespace by the checks above. -->

## Critical files

- `docs/runbooks/specpulse-hosted.md`: "Offline backup and restore drill" and the real disaster-recovery sequence (fresh
  CNPG initdb, replacement PVCs, ingress, Keycloak, installer and app gated until the matched set is restored; the new
  operator-generated `sp-identity-pg-app` password; the empty-database bootstrap and bootstrap-admin procedures are NOT
  recovery of populated data). Step 5 mount-root wording (done in this branch: "other" not writable, a `2777` root stops).
- `justfile`; `scripts/specpulse-backup.sh`, `scripts/specpulse-restore-drill.sh`, `scripts/specpulse-restore-verify.py`.
- `kubernetes/apps/specpulse-hosted/backup/`: `recipients.txt`, the pod and drill manifest TEMPLATES (not in any Flux path).
- `kubernetes/apps/backup/backup-offsite/`: the dedicated leg; versitygw bucket `specpulse-backups`.
- `scripts/tests/test_specpulse_hosted_backup.py`. Not touched: edge, Cloudflare, Velero.

## Verification

1. Verifier unit tests on synthetic SQLite: good DB and WAL-only recovery PASS (committed row only in WAL; a pending
   rollback journal); each of corrupt page, FK violation, two founders, zero founders, orphan workspace, empty DB,
   missing DB, symlink, migration or inventory mismatch FAILS with the right check; a valid empty deployment passes;
   ticket deletion keeps unrelated rows.
2. Manifest policy tests (restricted, both read-only flags, no network path, dedicated label, no `fsGroup`, templates
   outside Flux paths, digests pinned) and orchestration tests with a stub Kubernetes client: completed installer,
   active bootstrap-admin, same-node PVC writer, primary transition, wrong context, unexpected namespace, writer
   restart during capture.
3. Local Docker rehearsal on synthetic volumes with real Postgres: capture, encrypt, drill; original files byte-identical
   before and after; restored files compared with originals for owners, modes (setgid dirs, owner-only files), link
   targets, sparse contents, with the roots and `lost+found` as in the runbook. Fault injection: wrong key, corrupt last
   ciphertext chunk, mixed generations, failed remote producer, truncated stream, no disk space, timeouts; each exits
   nonzero, keeps the previous generation, leaves no plaintext in logs or files. The recipient decrypts a fixture.
4. Live, owner window: exercise the exec transport at representative size first (throughput, timeouts, elapsed
   time against the 90 min budget), then `just sp-backup`, upload, download from Drive, `just sp-restore-drill`,
   teardown with zero PVs, resume, post-resume checks. Membership checks need real members and are phase 3's.
<!-- codex: Record a non-sensitive acceptance result keyed by STAMP and the trusted digest, covering Drive read-back, recovered configuration, isolation, integrity, startup, teardown and live resume. Distinguish the last verified recovery point from a more recent unverified run in Residuals. -->

## Residuals (recorded, not fixed)

- The private key sits on the online workstation's clipboard during a drill; one site holds the NAS and the workstation,
  so Drive is the ONLY off-site copy; between manual runs the recovery point is the last run.
- Plaintext transits the workstation's memory and Docker Desktop (paging and crash dumps uncontrolled); `customers`
  plaintext lands on node storage during a drill.
- The SOPS age key is not escrowed by this work; a lost key means the install, keys and Google Secrets cannot be read.

<!-- codex-review-status: complete -->