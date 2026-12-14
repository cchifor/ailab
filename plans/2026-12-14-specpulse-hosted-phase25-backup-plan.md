# SpecPulse hosted, Phase 2.5: offline backup and restore mechanics

Date: 2026-12-14. Status: DRAFT design note, nothing built. Parent: `plans/2026-12-14-specpulse-hosted-signin.md`
"Phase 2.5". Edge files (phase 3) are out of scope. The recurring schedule and the alerts are out (after publication).

## Context

The hosted stack keeps state in three places: the Keycloak database (CNPG `sp-identity-pg`, `qnap-iscsi`, no WAL
archive), the `control` volume (`/control/identity.db`, `identity.db.lock`, `seats.toml`, api-key) and the `customers`
volume (`/data/workspaces/sp-<32hex>/app.db`, repos, HOME). Velero excludes `specpulse-hosted` (both schedules), the
estate's Kopia file backup skips unmounted volumes, and a CSI snapshot stays on the NAS. The CP disks and every PVC are
on the QNAP, so a NAS loss takes the live data and any NAS-side copy together. Existing patterns used here: age
public key in Git plus an offline private key (`talos-backup/cronjob.yaml`, `openbao-estate-credentials.md` rule: a key
that decrypts a backup of a boundary is Tier C, kept offline); the versitygw buckets and the nightly `rclone-offsite`
crypt copy to Drive (ADR 0010); the "Maintenance scale-down" section of `docs/runbooks/specpulse-hosted.md`.

## Approach (decisions)

**D1 Quiesce and resume (a).** Two Git commits, the way the runbook already does it: PR 1 sets the app Deployment to
`replicas: 0`; once merged and reconciled, PR 2 sets `identity` (Keycloak) to 0. `just sp-backup` REFUSES to start
unless: both Deployments report `spec.replicas == 0`, no pod with `app.kubernetes.io/part-of=specpulse-hosted` except
the `sp-identity-pg-*` pods exists (checked twice, 20 s apart), and no `VolumeAttachment` for the two PVCs is held by
another node. Flux is kept from undoing it by the commit, never by `suspend` (a suspended Kustomization ignores later
replica changes). Resume is the reverse: Keycloak to 1 and Ready (init `wait-for-db`), then the app. A backup that
fails halfway changes nothing on the volumes, so resume is always allowed. Deadline: the window is bounded to 60 min
by the recipe; it prints the elapsed time and the resume commit reminder.

**D2 PostgreSQL dump (b).** `pg_dump -Fc --no-owner --no-acl identity` plus `pg_dumpall --globals-only --no-role-passwords`,
run by `kubectl exec` on the CNPG primary over the local socket as the `postgres` superuser (peer auth; no secret, no
5432 client, no new NetworkPolicy). The custom format is compressed, restorable with `pg_restore`, and checkable with
`pg_restore --list`. The primary is found by the `cnpg.io/instanceRole=primary` label immediately before the run and
re-checked after (a switchover fails the run). The stream goes to the workstation tooling container (D6) over the
exec channel and is encrypted there with age before it touches disk; plaintext exists only in the pipe. The dump
holds the Keycloak realm signing keys and the Google client secret reference, so it is Tier C like the PVC copy.

**D3 PVC copy (c).** One restricted one-off pod (`runAsUser/Group 10001`, `fsGroup 10001`, drop ALL, seccomp
RuntimeDefault, no service account token, default-deny plus no egress, `ephemeral-storage` limit) mounts BOTH PVCs
`readOnly: true`, on the pinned SpecPulse image digest (same tar and uid as the app). Because every writer has exited,
`tar --numeric-owner -p --xattrs --acl --sparse -C <vol> -cf - .` runs once per volume, preserving modes, UID/GID,
symlinks as links, every `-wal`/`-shm`/`-journal`, `identity.db.lock` and dotfiles; SQLite is never opened. If the
tar listing shows any owner other than 10001:10001 the run stops (a restore as uid 10001 could not recreate it).
Output is streamed to the workstation and age-encrypted there. Where it lives: `_out/sp-backup/<UTC stamp>/` on the
workstation (gitignored, off the NAS) with `manifest.json` (image digests, git sha of main, `config-revision`, byte
sizes, sha256 of each ciphertext, schema_migrations text per DB read from the tar copy later in the drill, path
inventory). The first off-NAS second copy is a manual copy to the owner's offline medium; the unattended Drive leg
(`rclone-offsite`) comes with the schedule after publication. Inspection: `age -d | tar -tvn` lists mode, numeric owner
and link targets and is diffed with the manifest inventory; `age -d | pg_restore --list` for the dump.

**D4 Key custody (d).** A dedicated age keypair, not the SOPS key and not the talos-backup key. The owner generates it
on an offline machine; the PUBLIC recipient (two lines: primary plus a second offline-held spare) is committed at
`kubernetes/apps/specpulse-hosted/backup/recipients.txt`; the PRIVATE key is escrowed offline by the owner
(Tier C, never OpenBao, never CI, never the workstation checkout, never a transcript or argv). A restore gets it as a
file path bind-mounted read-only into the tooling container for the drill only, then the path is unset. Until the
owner supplies the recipient the recipe fails closed (no recipients file: no backup).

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
Teardown deletes the namespace, then lists PVs/LUNs labelled or named for `sp-restore-drill` and fails if any remain
(emptyDir means zero is expected; a non-zero count is removed with `tridentctl delete volume`).

**D6 Recipes (f).** All tooling (kubectl, age, pg client, python) runs in one pinned tooling container on a 10.251.x
Docker network with the kubeconfig mounted read-only; the host runs only git and `just`.
- `just sp-backup-check`: the D1 preconditions, read-only; safe to run any time.
- `just sp-backup`: check, dump (deadline 20 min), tar per volume (30 min each), encrypt, hash, write manifest,
  re-read every artifact (`age -d | tar -t`, `pg_restore --list`), delete the one-off pod; exits nonzero on any step.
- `just sp-restore-drill STAMP KEYFILE`: build the namespace, restore, verify, print PASS/FAIL per check only.
- `just sp-restore-drill-down`: teardown plus the PV inventory.
No recipe commits, merges, scales, or touches Flux; the scale-down and resume stay reviewed commits.

## Critical files

- `docs/runbooks/specpulse-hosted.md`: new "Offline backup and restore drill" section; "Maintenance scale-down" linked.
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
2. Manifest tests: pod policy, readOnly mounts, no network path, templates outside Flux paths, digests pinned.
3. Local Docker rehearsal on synthetic volumes (Postgres + SQLite, a live-style WAL left behind): tar, encrypt, decrypt,
   restore, verify; confirm the original files are byte-identical after the copy (hash before and after).
4. Live (owner window, after quiesce): `just sp-backup`, then `just sp-restore-drill`, then teardown, with the PV count
   at zero. Membership checks need real members and are phase 3's.

## Open points for review

- Is workstation-plus-offline-medium acceptable as "off the NAS" until the Drive leg exists?
- emptyDir in the drill gives up a test of the CNPG bootstrap/recovery path; is that wanted separately?

<!-- codex-review-status: pending -->
