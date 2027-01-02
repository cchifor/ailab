# Relay

The initial operator handoff is archived in [the deployment record](../../plans/2026-10-01-relay-operator-handoff.md).

Relay follows the existing llm-router topology: Cloudflare proxied CNAME → the locally managed ailab tunnel → `relay.relay.svc.cluster.local:80`, with the app handling browser/connector authentication. The public origin is `https://relay.chifor.me`; it is intentionally free of interactive Cloudflare Access challenges so connector WebSockets can authenticate using their own credentials.

The authoritative manifests live in `cchifor/ailab`, directory `kubernetes/apps/apps/relay`. The tunnel route is in `apps/edge/cloudflared.yaml`; DNS is declared in `kubernetes/infra/cloudflare/variables.tf`. Both require the normal protected-main GitOps review flow. Do not patch the shared tunnel or suspend Flux to bypass that flow.

### Temporary R0 observation (remove by 2026-10-17)

The purpose-scoped `relay-r0-observer-dw4` Role and RoleBinding in
`kubernetes/apps/infrastructure/platform-access/rbac.yaml` let only `platform-dw4`
inspect Relay workload/init-container status, backup Job status, release annotations
and volume metadata using `platform kubectl -n relay ...`. They grant no ConfigMap,
pod log, Secret, exec/attach, port-forward, credential minting or Kubernetes write access. Use them
to compare live release identity and backup-gate outcomes with the control-plane
plan; successful Job status alone does not prove a restore or artifact inventory.
Any repair or restore still needs its normal reviewed GitOps change or authorized
operator route. Remove both resources after R0 observation, no later than
2026-10-17, tracked by [issue #1216](https://git.chifor.me/cchifor/ailab/issues/1216).
Their annotations record the deadline and issue; Kubernetes does not enforce it.
Inspecting a specific backup failure's log requires a separate reviewed grant
after the relevant Pod identity and log source have been checked.

The dedicated platform-access Flux Kustomization intentionally has no dependsOn
on the apps/platform/vault stacks: their outages must not freeze observer RBAC
changes. It retries missing namespaces every minute during a rebuild, as it
already does for the platform namespaces. Relay's Namespace is protected from
Flux pruning. This temporary grant follows that existing policy; it does not
guarantee first-reconcile success on an empty cluster. Its Kustomize output keeps
the `relay` namespace unchanged (there is no top-level namespace transformer).

## Release payload

`relay-0.1.2-20261001` is a versioned, immutable release containing compiled server/UI code, the production dependencies, and public connector downloads extracted from the tested `relay-platform:0.1.2` image. It is mounted read-only under a digest-pinned Node 22.23 runtime. There is no package installation at startup.

- `relay-releases`: 2 GiB RWX `nfs-csi`, code only.
- `relay-data`: 2 GiB RWO `qnap-iscsi`, plugin artifacts.
- `relay-postgres-data`: 5 GiB RWO `qnap-iscsi`, PostgreSQL 17 data and WAL.
- `relay-postgres-dumps`: 5 GiB RWO `qnap-iscsi`, consistent logical backups, continuously mounted for Velero.
- `relay-agent-archives`: 80 GiB RWO `qnap-iscsi`, the live Saved work store (24 GiB per environment, 48 GiB per tenant, 2 GiB free floor). Not in Velero (`ailab.io/velero-skip: always`): its backup is the archive set below.
- `relay-agent-git`: 20 GiB RWO `qnap-iscsi`, the live agent git store. Not in Velero (`ailab.io/velero-skip: always`).
- `relay-archive-backup`: 120 GiB RWO `qnap-iscsi`, the matched archive set ("Archive sets" below), mounted read-only by the holder for Velero's daily only (`ailab.io/velero-skip: weekly`).
- Namespace and persistent volumes are protected from Flux pruning; an intentional deletion needs an explicit follow-up change.
- Single Relay replica with `Recreate`; single PostgreSQL instance. A credential-free holder sidecar keeps the backup volume mounted in the same pod as the plugin volume. This deployment is not HA.
- Restricted Pod Security, non-root containers, dropped capabilities, read-only roots, no service-account token, default ingress isolation, and explicit DNS/Postgres/public-HTTPS egress.
- Existing Relay administrator and GPT Luna router credentials are SOPS-encrypted for Flux; no estate credentials are given to the app.

## Initial deployment sequence

1. Use an explicitly authorized ailab deployment kubeconfig. The worker's test/observer kubeconfigs are insufficient.
2. Apply Relay's namespace (operator), individually encrypted Secret projections, PVCs, PostgreSQL bootstrap ConfigMap, PostgreSQL, network policies, and backup resources. Keep the backup CronJob suspended until restore completes. Wait for the database.
3. Create the operator-only `staging/relay-stage.yaml` pod, which is deliberately excluded from Flux's Kustomization. It mounts Relay's own release and artifact volumes.
4. Verify the release archive SHA-256, then extract its versioned directory under `/releases`. Never rewrite a currently mounted release.
5. Briefly stop the local Relay service to freeze writes. Back up PostgreSQL with `pg_dump -Fc`, excluding session/lease/enrollment-token data, and archive `.data/plugins`. Transfer and restore them only to Relay's new database and data volume. Never publish these backups as source/release assets.
6. Restore to the fresh database as `relay_migrator` with `pg_restore --no-owner --no-acl --exit-on-error`, then run the release's migration and bootstrap commands through the migration init container. Default privileges established during initdb grant runtime/backup access to restored tables. Preserve existing tenant IDs, agents, conversations, and plugin state. Never restore through the runtime account. The restricted application role must not bypass RLS.
7. Delete the staging pod before starting the application, so the RWO artifact volume cannot block scheduling. Start Relay and verify readiness, login, plugin state, Assistant, and WebSocket origin/authentication before publishing.
8. DNS was created by the operator: proxied `relay.chifor.me` CNAME → `f93d9a6a-5172-43d3-8bef-13460ea7607b.cfargotunnel.com`, record ID `d01f099abc5e5a85c6c5bef5791c8e41`. `relay-import.tf` adopted it into the existing operator state (with P4 of ADR 0040 on 2026-10-27, as `cloudflare_dns_record.edge["relay"]`; the import block is gone since). Do not apply an empty Terraform state against the estate. Run and restore a logical backup successfully, then unsuspend the nightly CronJob before exposing the app.
9. Merge the reviewed AILab PR and reconcile its Flux source/apps Kustomization. The tunnel revision annotation triggers both tunnel connectors to reload the added route.
10. Verify public HTTPS, authenticated browser flows, unauthenticated 401 responses, and connector WebSocket transport. Keep the stopped local database and snapshot as rollback material; reconnect any agent hosts to the new HTTPS origin.

The existing administrator token remains valid. The Assistant uses the already approved `Relay Workspace Assistant` router identity and `gpt-6-luna`; it never receives the router administrator credential.

## Database identities and secrets

The image bootstraps with `POSTGRES_USER=postgres`, whose credential is available only in the PostgreSQL container. An initdb script creates four separate roles. TCP authentication as `postgres` is rejected; operator recovery uses the local socket through authorized `kubectl exec`.

| Role | Purpose | Privileges |
| --- | --- | --- |
| `relay_migrator` | Migration init container | Owns database/schema/tables; no superuser, CREATEROLE, CREATEDB, or RLS bypass |
| `relay_owner` | Runtime control-plane pool | DML and RLS bypass; no DDL ownership, superuser, CREATEROLE, or CREATEDB |
| `relay_app` | Tenant-scoped runtime pool | Explicit table grants with forced RLS; no bypass |
| `relay_backup` | Logical dump job | Read-only table/sequence grants and RLS bypass; no mutation or role administration |

These roles are provisioned **before restoring data**. The immutable release's migrator accepts the already-created `relay_app` role. Runtime secrets contain neither the migrator nor the bootstrap DSN. Default privileges for objects created by `relay_migrator` preserve runtime and backup grants on future migrations.

Each of the four Secret resources is encrypted as a separate SOPS document/file. Never combine multiple resources under one SOPS MAC: Flux decrypts individual Kubernetes resources. Per-resource decryption was verified using a temporary verification recipient; its wrapping key was removed while retaining the validated ciphertext/MAC. Only the estate recipient is committed.

## Logical backups

`relay-postgres-dump` runs at **00:15 UTC daily**, before Velero's 02:00 daily. The database init container writes a `pg_dump -Fc` archive and table of contents. A second, credential-free Node container extracts current and rollback plugin references from that exact archive (not a later live query), copies those source files from the read-only artifact volume, verifies each content hash against the archived manifest, and writes reconstructed manifests, `recovery.json`, checksums, and a `COMPLETE` marker. Only then is the whole generation atomically published. Missing, corrupt, or incompatible plugin files fail the generation. Only successful publication allows pruning; the newest seven completed generations remain. Failed writes keep previous backups. The same run then publishes the matched archive set ("Archive sets" below), as a second, separate publication: if that step fails, this generation stays published and the previous set stays. The job starts by 00:45 (`startingDeadlineSeconds` 30 minutes), has a 60-minute deadline (`activeDeadlineSeconds`, one retry inside it), so it is finished by 01:45, and is colocated with Relay for its RWO claims. Artifact validation covers current and previous plugin versions; future artifact garbage collection must respect running backup readers, or backups will fail safely until retried.

Relay's `backup-holder` sidecar continuously mounts the dump volume read-only, without credentials, for Velero filesystem backup. Keeping the holder in Relay's pod ensures both RWO volumes relocate together after rescheduling. The live PostgreSQL `database` volume is explicitly excluded from filesystem copying; it is not a consistent backup. Restore uses one completed generation's logical dump and its own `plugins/` tree, the immutable release archive, and the SOPS secrets. A later independent filesystem snapshot of `relay-data` is not required to recover that generation. The roles/bootstrap configuration are recreated from Git; role passwords are not published in dumps.

To test a fresh backup, create a Job from the CronJob and wait for completion. Check `SHA256SUMS`, then restore the archive into a **separate disposable database** as the migration role with `--no-owner --no-acl --exit-on-error`. Compare row counts and verify runtime grants and RLS before considering it restorable. Restore the generation's `plugins/` directory to a fresh data volume and confirm all archived hash references can load. A successful `pg_restore --list` alone is insufficient. Clean up the disposable database after the comparison.

This is daily logical recovery, not PITR. Both the local role-isolation drill and the first live dump/restore passed with the real workspace snapshot. The initial dump restored into a disposable database with matching row counts, all nine forced-RLS tables, and `relay_migrator` ownership. After artifact coordination was added, generation `20261001T191324Z-aab52654-4658-4f07-af64-34cfbf01a255` captured the database and five verified artifact versions together. Its checksums passed and it was restored into an isolated PostgreSQL/runtime environment; login and all five plugins passed using only that generation's files. Disposable restore databases were removed. A subsequent Velero capture is still to be verified; a mounted PVC alone is not proof of an offsite backup.

### Archive sets

Saved work (agent archives) rotates every 30 minutes, so a copy of the live `relay-agent-archives` volume never
matches a database dump. Restored beside an older dump, each unmatched row becomes `failed`/`file-missing` and each
newer file is removed as an orphan (its restored mtime is past the hub's one-hour grace). The backup of Saved work
is therefore a **matched set**: one night's database generation plus exactly the archive files its `ready` rows name.

After `database` and `artifacts` publish the night's generation, `relay-postgres-dump` runs two credential-free steps:

1. `archive-rows` (the PostgreSQL image) checks the pod's own generation with `sha256sum -c` and extracts its
   `agent_archives` rows with `pg_restore --data-only --table=agent_archives`. Rows never come from a live query.
2. `archives` (`archive-set.mjs`) copies, from the read-only live volume, the file of every `ready` row:
   `store/ready/<storage_id>.tar.gz`, else `store/trash/` (a rotation between the dump and the copy moves it there
   before cleanup). It refuses symlinks, hard links and files of another owner. While copying, it checks the gzip
   size against `stored_bytes` and the uncompressed length and SHA-256 against `stream_bytes` and `stream_sha256`.
   It also copies the database generation, checked against its own `SHA256SUMS`. Then it writes `archives.json`,
   `SHA256SUMS` and `COMPLETE`, and publishes the set with one rename.

Layout on `relay-archive-backup` (mounted at `/set` in the Job and `/archive-backup` in the holder):

```text
<generation>/                  the database generation's name, for example 20261216T001503Z-<pod uid>
  archives/<storage_id>.tar.gz one per ready row, mode 0600, the live file's mtime
  db/                          relay.dump, relay.toc, recovery.json, plugins/, SHA256SUMS, COMPLETE
  archives.json                the rows (ids, worker, environment, sizes, digests) and each file's source and SHA-256
  SHA256SUMS                   every file above
  COMPLETE                     written last, before the rename
```

Any of these fails the run before publication and leaves the previous set untouched:

- a missing file (two rotations in the gap);
- a size, length or digest mismatch;
- a malformed or duplicated COPY section;
- an unsafe storage id;
- a set that does not fit.

**Two publications, not one.** The database generation (on `relay-postgres-dumps`) and the matched set (on
`relay-archive-backup`) are published separately, each atomic on its own volume (one directory's rename). A run that
fails in the archive step leaves its new database generation published and the previous set in place. A Saved work
restore therefore uses a set's own `db/`, never a newer `relay-postgres-dumps` generation.

**Interrupted runs heal on the next run.**

- One publisher works on the volume at a time. The `archives` container runs under `flock` on
  `/set/.publish.lock`. The kernel releases the lock when its holder dies, so a retry never waits on a killed run. A
  second publisher (a manual Job) waits up to 20 minutes, then exits 75 without changing anything.
- Under the lock, a run first finishes what an interrupted run left:
  - it deletes every `.trash-*` tree (a deletion that stopped) and every `.staging-*` tree (a copy that stopped);
  - it keeps the newest complete set whose `COMPLETE`, `archives.json` and `SHA256SUMS` agree, and whose listed
    files are all present at their sizes;
  - it removes every other set: older ones, and newer damaged or incomplete ones.
- Only then does it check the fit, so a run killed between its rename and its prune (two complete sets) can never
  block the next one.
- A set is removed by renaming it to `.trash-<name>` first, so a deletion that stops partway never leaves a damaged
  directory under a set's name.
- If this pod's set, or a newer one, is already published, the run ends there and succeeds.

The fit check needs the archives, the database and a 1 GiB margin free **beside** the kept set, which is removed
only after the new one is published. 120 GiB holds two sets at one tenant's 48 GiB cap. With more Saved work than
that (several tenants near their caps), the run refuses and keeps the previous set.

**Retention: three clocks, counted from different events.**

- **Relay** keeps an archive for 7 days after its agent's session ends. Its retention sweep then deletes the row
  and the file. The next nightly set no longer contains it, because a set holds what its own dump's `ready` rows
  name.
- **Velero's daily** (02:00, `velero-volume-policy`) copies the set through the holder, with a TTL of 7 days counted
  from that backup's creation, not from the archive's age. So an archive Relay has deleted stays in the last daily
  that captured it for **up to about 7 days after the deletion**.
- **Off-site:** `rclone-offsite` copies the Velero bucket to `gdrive-crypt` (an rclone crypt remote that encrypts
  contents, file names and directory names; the Kopia data is encrypted too). An expired backup's data leaves
  Drive, permanently (`--drive-use-trash=false`), on the first 04:00 sync after Kopia maintenance (every 24 hours)
  deletes it. That adds up to about two days. A sync whose deletions would exceed 100 GiB aborts them
  (`--max-delete-size`) and fails its Job (`KubeJobFailed`).

The **weekly** (30 days) uses its own `velero-volume-policy-weekly`, which also skips `ailab.io/velero-skip: weekly`,
so no weekly holds the set. Both policies skip the live archive and git volumes. Weeklies taken before the
matched-set change copied the live archive volume, and keep those copies until they expire, 30 days after creation.

While publication keeps failing, the previous set stays, and every daily captures it again with a fresh 7-day TTL.
Its archives, including any Relay has deleted since, then stay recoverable for 7 days after the last such daily.
`RelayBackupScheduleStale` (below) flags the failing runs after 26 h 30 min.

Archive RPO is one day: a restore returns Saved work as of the 00:15 dump. A failed run raises `KubeJobFailed`, and
`RelayBackupScheduleStale` fires 26 h 30 min after the last success. Fix the cause, then create a Job from the
CronJob. A hub rollout between 00:15 and 01:45 can wait for the Job to release the RWO volumes.

**A restore that includes Saved work uses exactly one `/set/<generation>`**, never a `relay-postgres-dumps`
generation with archive files from elsewhere, and never files from the live volume or another set:

1. Check `sha256sum -c SHA256SUMS` in the set and in its `db/`.
2. Restore `db/relay.dump` as described above (`relay_migrator`, `--no-owner --no-acl --exit-on-error`) and the
   generation's `db/plugins/` to the data volume.
3. On a fresh archive volume, create `store/{staging,sealing,ready,trash}` (uid 1000, mode 0700) and copy
   `archives/*.tar.gz` into `store/ready/` as uid 1000 with mode 0600 and the mtime kept (`cp -p`).
4. Migrate, fence (`docs/runbooks/relay-recovery-verification.md`), then start the hub. Every `archives.json` row
   must still be `ready` after startup recovery and a retention sweep.

### Archive restore drill

`scripts/relay-archive-restore-drill.sh` proves steps 1 to 4 end to end. Production is only read, apart from one
Job in `relay` and one relay-scoped Velero Backup (TTL 7 days, like the daily). The restore runs in Docker on the
drill host, which needs `kubectl --context admin@ai` (it reads the Velero credentials) and reach to versitygw
(`192.168.1.225:7070`).

```sh
scripts/relay-archive-restore-drill.sh                      # dry run: read-only preflight and the plan
scripts/relay-archive-restore-drill.sh --execute            # capture, then restore and prove
scripts/relay-archive-restore-drill.sh --execute --from-backup velero-daily-<timestamp>   # no cluster writes
scripts/relay-archive-restore-drill.sh --self-test          # local fixture only: no cluster, no network
```

Each step runs in its own container. Docker's local driver unmounts a tmpfs volume, and drops its contents, when
the last container using it exits. So a networkless keeper container holds each of the drill's tmpfs volumes
(work, credentials, initdb) from its creation to cleanup. The credentials' keeper and volume go as soon as Kopia is
done. `--self-test` runs the restore's container sequence on a tiny fixture with the CronJob's pinned images:

- the keepers and the credential handoff;
- Kopia restoring a snapshot of a fixture set volume from a local repository;
- the set checks;
- PostgreSQL with the bootstrap roles from Git;
- `pg_restore` and the counts;
- the `store/ready` copy.

It stops before the hub, which needs a real Relay database. CI runs it in `test-relay-rollout-backup.py`.

The drill names every Velero resource with its group (`backups.velero.io`, `podvolumebackups.velero.io`,
`backupstoragelocations.velero.io`). The cluster also serves `backups.postgresql.cnpg.io`, and a bare `backup`
resolves to it. So the first `--from-backup` run (2026-12-15) refused with `Error from server (NotFound):
backups.postgresql.cnpg.io "relay-manual-202612151345" not found`. `test-relay-backup.py` pins this. Qualify Velero
kinds in your own `kubectl` commands too.

The drill:

1. Creates a Job from `relay-postgres-dump` and reads the published set from its log. It refuses while a relay Job
   runs or between 23:45 and 02:30 UTC.
2. Creates the Backup with the daily's template, and checks that the `archive-backup` PodVolumeBackup is Completed
   and that `agent-archives` and `agent-git` were skipped.
3. Reads the S3 key and the Kopia repository password into a private tmpfs volume, never printed. It connects
   Kopia `--readonly` on a 10.251.x network (`DRILL_SUBNET`) and restores the snapshot to a tmpfs volume
   (`DRILL_TMPFS_SIZE`, default 16g), then removes the network and the credentials.
4. Runs `sha256sum -c` and checks that every archive kept uid 1000, mode 0600 and its recorded mtime. Then it runs
   PostgreSQL 17.12 with the bootstrap roles and `pg_restore` as `relay_migrator`. It checks every table's row count
   against the dump, ownership, forced RLS and the runtime grants after migrate and bootstrap.
5. Copies the archives to `store/ready`, fences with a fresh `generation.json` and starts the pinned hub image
   networkless with `RELAY_AUTH_MODE=local` and a drill-only administrator token. It copies the live hub's
   `RELAY_INFRASTRUCTURE_INSTALLATIONS` and archive quotas. The hub registers the Saved work routes, the
   download included, only when `RELAY_INFRASTRUCTURE_INSTALLATIONS=1`; without it every download is the
   not-found handler's `404 {"error":"Not found"}`.

The caller is the kind a real restore uses: a tenant administrator, that is, a user with an `admin` membership in
`RELAY_TENANT_ID` and an unexpired session. A real restore signs in through OIDC; the drill signs in as `local:admin`
(`bootstrap`). The download route checks, in order:

1. the route is registered (`RELAY_INFRASTRUCTURE_INSTALLATIONS=1`);
2. a `relay_session` cookie for an unexpired session with a membership (401 otherwise);
3. the `admin` role (403), re-read under the owner's locks (`actorTenant`);
4. the archive row on (worker, id) joined to `agent_archive_sessions` on (tenant, worker, environment), read as
   `relay_app` with `relay.tenant_id` set, so forced RLS applies (404 `Saved work not found`);
5. the archive and the session are not deleted and the session is unexpired (410), and the archive is `ready` (409);
6. `store/ready/<storage_id>.tar.gz` exists (410).

The drill tries every archive and prints each one's HTTP status and bytes. The status is kept when a transfer is cut
short, and a failure names its stage: request, transfer or verify. For every failed download, an HTTP 200 that fails
verification included, it checks each of those predicates against its hub and the restored copy, one `[pass]` or
`[FAIL]` line each. Then it finishes the wrong-generation check and fails at the end, noting that check if it was
inconclusive.

PROVEN (exit 0) means all of these:

- every `archives.json` row is still `ready` after startup recovery and a retention sweep;
- every download, after signing in locally, matches `SHA256SUMS`, and its gunzip SHA-256 equals `stream_sha256`;
- a start with a wrong generation stops with the hub's own refusal, `Recovery generation unavailable or unfenced`
  (`restore-fence.js`), not merely a nonzero exit.

FAILED is exit 1, and it outranks INCONCLUSIVE. INCONCLUSIVE (exit 2) means one of these: the hub did not start
without a network; the hub with a wrong generation stopped without that refusal; or the set held no archive.
REFUSED (exit 3) means the drill declined to start or to go on, and it proves nothing. Usually the read-only
preflight caught it, for example:
- a backup that is not Completed;
- a relay Job running;
- the 23:45 to 02:30 UTC window;
- an image without a digest.

It also refuses a bad option, a snapshot too large for `DRILL_TMPFS_SIZE`, and a set that spans tenants without
`--tenant`.
Every local container, volume and network is removed on exit. Record each run here with the date, backup, set,
archive count and result.

**Drill record.** The 2026-12-15 runs all used `--from-backup relay-manual-202612151345`:
- the Velero Backup: Completed 13:46:35Z, 563 items, expires 2026-12-22T13:46:07Z;
- its `archive-backup` snapshot: `f08e1cfdfe3ac5a8f01fad6676399fd5`, 1,999,734,359 bytes;
- the set: `20261215T134430Z-baa5f87c-f251-4a23-a96b-8124c6810764`, 5 rows and 5 ready archives, one tenant.

| Start (UTC) | Tree | Result |
|---|---|---|
| 13:53:37Z | #2393 head `1eba73d1` (merged as `b6c75283`); a dry run, without `--execute` | REFUSED (exit 3) at preflight: `Error from server (NotFound): backups.postgresql.cnpg.io "relay-manual-202612151345" not found`. A bare `backup` resolves to CloudNativePG's. Fixed by #2397. |
| 14:52:28Z | main `36019244` (#2397) | FAILED (exit 1) at the first download: `Download 8ec89bfa-…: HTTP 404`. Fixed by #2400; see below. |
| 15:04:26Z | #2400 branch `aad3a71e` | PROVEN (exit 0), `20261215150426-7174`: 5 of 5 downloads. |
| 16:00:47Z | main `83e80698` (#2400) | PROVEN (exit 0), `20261215160047-8995`: 5 of 5 downloads. |

In the 14:52:28Z run the restore, the set checks, the row counts (171 tables), forced RLS (162 tables), the grants
and the fence all passed. The archives and their `agent_archive_sessions` rows were intact; a read-only query on the
live `relay-postgres-0` found one unexpired `ended` session row for each of the 5. The cause was the drill's hub: it
ran without `RELAY_INFRASTRUCTURE_INSTALLATIONS=1`, so it never registered the Saved work routes. The 404 was the
not-found handler's `{"error":"Not found"}` (21 bytes), not the route's `Saved work not found`. Fixed by #2400: the
drill's hub now copies the live hub's `RELAY_INFRASTRUCTURE_INSTALLATIONS`.

A negative control at 15:08:16Z reproduced it. It ran the #2400 branch with one change: the drill's hub started
without `RELAY_INFRASTRUCTURE_INSTALLATIONS`, as before the fix. All 5 downloads returned `HTTP 404, 21 bytes`. Only `[FAIL] route registered` failed; the other 9 predicates passed. The
wrong-generation check still ran, and the drill ended FAILED (exit 1).

In both PROVEN runs every download returned HTTP 200 and matched `SHA256SUMS` and `stream_sha256`:

| Archive | Bytes |
|---|---|
| `8ec89bfa` | 30,970 |
| `a131ae85` | 993,808,699 |
| `e48997a7` | 14,027 |
| `67673652` | 993,808,699 |
| `eb73fb66` | 14,027 |

The fence receipts were schemaVersion 116, tenants 1, connectors 24, sessions 9, credentials 2 and environments 0.
A wrong generation was refused. No local object was left behind.

### Backup-gated GitOps rollouts

Every new Relay Pod now captures a coordinated recovery generation before its
migration init container can start. The single-replica `Recreate` strategy stops
the old control plane before the replacement Pod runs these steps:

1. `backup-database` uses the existing read-only `relay_backup` identity and
   unchanged `dump.sh` to capture PostgreSQL and extract that archive's plugin
   references. Its attempt has a 30-minute timeout.
2. `backup-artifacts` uses the existing credential-free `publish.mjs`, with
   read-only access to the plugin volume. The rollout wrapper preserves the
   original dump inputs across init retries, verifies every published checksum
   and the complete file inventory, and writes
   `/tmp/relay-pre-migration-backup.json` with the generation name, Pod UID and
   archive SHA-256. A publishing attempt has a 30-minute timeout.
3. `migrate` requires that receipt before migration and bootstrap. Application
   containers start only after all three init containers succeed. The runtime
   has neither the backup credential nor a mount of the backup volume.

So the hub is away for as long as these steps take, not for some seconds. Once
an agent runs in a Proxmox VM, an absence of more than 15 minutes ends it:
nobody could renew its lease ([the VM agent's runbook](relay-agent-runtime.md#the-switches)).

This permits a fresh backup and deployment entirely through the normal reviewed
GitOps change when an imperative deployment kubeconfig is unavailable. Pin the
receipt's application image digest in both `migrate` and `relay`, update the
release/source annotations, and merge only after the protected-main review and
CI gates pass. Flux continues its normal reconciliation; there is no manual
backup Job, Secret change, additional RBAC, or protection bypass. A backup error
holds the replacement Pod in init and leaves the service unavailable until the
cause is fixed through the appropriate reviewed change or authorized recovery.

The shared `apps` Kustomization can temporarily report NotReady when backup work
exceeds its five-minute health timeout. Flux retries after one minute; this does
not terminate the Pod or restart the backup. The Deployment's progress deadline
also reports status without cancelling init work. An already-running scheduled
backup can delay attachment of the RWO volumes on another node until that Job
finishes (it starts by 00:45 and its deadline is 60 minutes). Inspect actual init progress before
treating those transient health reports as a failed migration.

Do not accept an old Pod's health response as rollout evidence. Check the
expected new release's public connector manifest and UI assets along with
`/ready`. When cluster observation is available, inspect the new Pod's image ID,
all three successful init statuses, and `backup-artifacts` logs. They identify
the exact verified generation; the receipt is also readable from that Pod's
`/tmp` volume. Readiness of the expected replacement Pod proves the backup and
migration gate succeeded in order. It does **not** prove a fresh live restore
drill or a later offsite Velero capture. The existing restore procedure remains
the verification for those claims.

Retries for the same Pod reuse and rehash its original completed generation;
they cannot silently replace a corrupted publication or accept another Pod's
backup. A new Pod UID captures a new dump. Ordinary application-container
restarts do not repeat the init sequence. The seven-generation retention limit
is shared with scheduled backups, so seven retained generations may cover less
than seven days after frequent rollouts. Failed Pod retries retain
`.rollout-source-<pod-uid>` on the dump PVC to preserve their original snapshot;
an operator may remove an abandoned source only after confirming that its Pod
has terminated and the snapshot is no longer required. Low storage or missing
artifacts fail closed and require repair; never skip the gate to force rollout.

Run `python3 scripts/tests/test-relay-rollout-backup.py` as the unprivileged CI
runner or developer. It uses only disposable Docker fixtures and the exact
digest-pinned PostgreSQL and Node images: read-only roots, dropped capabilities,
read-only backup-role enforcement, real dump/restore with migrator ownership,
plugin hashes, publication retry, corruption rejection and retention. The
always-on `manifests` workflow runs it before a deployment change can merge.

### Troubleshooting backup changes

**Before removing a container from a Flux-owned object, check `managedFields` for a second Apply manager.** Flux
applies with server-side apply as `kustomize-controller`. Another Apply manager that still owns fields of a container
keeps them after Flux drops that container. Flux's server-side dry-run then fails, and the whole Kustomization (here
`apps`) stops applying until the ownership is fixed.

The matched-set change (#2393) moved `artifacts` from the `relay-postgres-dump` CronJob's containers to its init
containers. A `relay-bootstrap` Apply of 2026-10-01T19:13:13Z still owned the old container's command, env, name,
resources, securityContext and volumeMounts, but not its image. So from 13:30:36Z on 2026-12-15, `apps` failed every
minute with:

```text
CronJob/relay/relay-postgres-dump dry-run failed (Invalid): CronJob.batch "relay-postgres-dump" is invalid: [spec.jobTemplate.spec.template.spec.containers[0].image: Required value, spec.jobTemplate.spec.template.spec.initContainers[1].name: Duplicate value: "artifacts"]
```

Before merging such a change, list the Apply managers, or reproduce Flux's check:

```sh
kubectl --context admin@ai -n relay get cronjob relay-postgres-dump -o json --show-managed-fields |
  jq -r '.metadata.managedFields[] | select(.operation == "Apply") | .manager'
kubectl --context admin@ai apply --server-side --dry-run=server --field-manager=kustomize-controller -f <render>
```

The fix, applied at about 13:35Z, removed only the stale entry, so Flux became the container's sole owner. Never
clear every manager: then nobody owns the container, and Flux would not remove it either.

1. List the entries with their indexes. One manager can hold several entries (one per operation or subresource),
   and their order is not guaranteed.

   ```sh
   kubectl --context admin@ai -n relay get cronjob relay-postgres-dump -o json --show-managed-fields |
     jq -r '.metadata.managedFields | to_entries[] | "\(.key) \(.value.manager) \(.value.operation) \(.value.time) \(.value.subresource // "-")"'
   ```

2. Remove the stale entry by its index `N`, testing its manager, operation and timestamp first, so the patch fails
   if the list has changed. On 2026-12-15 the entry was `0 relay-bootstrap Apply 2026-10-01T19:13:13Z -`.

   ```sh
   kubectl --context admin@ai -n relay patch cronjob relay-postgres-dump --type=json -p '[
     {"op":"test","path":"/metadata/managedFields/N/manager","value":"relay-bootstrap"},
     {"op":"test","path":"/metadata/managedFields/N/operation","value":"Apply"},
     {"op":"test","path":"/metadata/managedFields/N/time","value":"2026-10-01T19:13:13Z"},
     {"op":"remove","path":"/metadata/managedFields/N"}]'
   ```

3. Check that `kustomize-controller` is the only Apply manager left, then let Flux retry (every minute).

## Recovery

For a failed first rollout, restore the local service and keep the public route unmerged until fixed. For subsequent rollouts, preserve the previous release directory and change the Deployment subPath back only when its schema is compatible. Restore PostgreSQL and plugin artifacts from the same backup point when a schema rollback is required. Do not run two control planes against the same database.

After merge, a failed Relay rollout can hold the shared `apps` Kustomization NotReady (`wait: true`). Revert the Relay deployment/tunnel change through a reviewed PR and reconcile normally; never suspend shared Flux to hide the failure. The namespace/PVC prune protections preserve recovery data. If writes have reached the cluster, freeze them and capture the latest consistent dump and plugin artifacts before restoring the local control plane. The pre-cutover local database alone is not a current rollback after public writes.

## Prepared release

Source: `cchifor/relay-platform@ed1631f88a3501a65915ac7608dc55a25d5ceb21`

Archive: `relay-0.1.0-20261001.tar.gz`, attached with its checksum to the private [Relay v0.1.0 candidate release](https://git.chifor.me/cchifor/relay-platform/releases/tag/v0.1.0).

SHA-256: `35f9759c1dd9eb1c8787404008f9db4e0b30a9a21b33e9b2beb4f25d2326f56d`

Publication status must be verified from live cluster/DNS checks; preparing these manifests alone does not publish the hostname.

## Validation before cluster staging

- [Application CI](https://git.chifor.me/cchifor/relay-platform/actions/runs/56308) passed: type checks, formatting, production build, Rust tests, and integration/browser tests.
- AILab manifest lint passed: 33 Kustomization paths, 730 rendered resources, zero invalid resources or errors; 83 resources skipped by the repository's existing schema exclusions. Inline-hash and Flux Job annotation checks passed.
- The exact release archive passed a Docker smoke test with the pinned runtime images, PostgreSQL UID 70, Node UID 1000, read-only roots, dropped capabilities, and no privilege escalation. Migration, bootstrap, readiness, unauthenticated rejection, login, secure cookies, and all five builtin plugins succeeded.
- Cluster staging completed: all four PVCs bound, release SHA verified before extraction, migration completed, and Relay (including its backup holder)/PostgreSQL are Ready.
- Existing data matched after migration: zero agents/connectors, one conversation, two messages, five plugin records. The local service is stopped; private rollback snapshot is on dev-worker-2 at `.data/cutover/20261001T185511Z`.
- Live pre-exposure checks passed: health/readiness, SPA, public skill, unauthenticated 401, secure login cookies, all five plugins, browser WebSocket welcome, and a real `gpt-6-luna` Assistant response. A deployment-verification conversation was added after the preserved data was checked.
- A Job created from the final backup CronJob completed; its database and exact plugin files passed SHA verification and a full application restore drill. Nightly scheduling is enabled. The data PVC is mounted read-only in the artifact container; the PVC volume itself uses the normal writable CSI staging mode so an already-mounted iSCSI device can be shared on the same node.
- Public tunnel/HTTPS/browser/connector verification follows merge. The first Velero capture and deletion of the out-of-band deployer identity are operator follow-ups.

Backup publisher regression checks are reproducible with `RELAY_NODE_BIN=/path/to/node22 python3 scripts/tests/test-relay-backup.py`. They cover COPY escaping, both current/rollback artifact versions, independence from later source deletion, missing/corrupt source rejection, preservation of earlier complete generations, empty registries, and seven-generation retention.

## Connector downloads release 0.1.2

[Relay v0.1.2](https://git.chifor.me/cchifor/relay-platform/releases/tag/v0.1.2) adds public Linux x86-64 and ARM64 static connector binaries, a checksum-verifying per-user installer, and guided Install → Enroll → Share panes onboarding. Source commit: `41786bbb071ca3fd884d37dd5f8d135cc1d75c72`. Runtime archive: `relay-0.1.2-20261001.tar.gz`; SHA-256: `2c99aec856ac0b1a7643b991142482181bcc57a76f751addda8da8109e840f17`. The archive includes the exact connector assets published by the successful tag CI job.

Unauthenticated bootstrap routes are `/install.sh`, `/downloads/connector/manifest.json`, and `/downloads/connector/<version>/{relay-connector-linux-amd64,relay-connector-linux-arm64,SHA256SUMS,manifest.json,install.sh}`. They serve only packaged release files and remain independent of optional feature plugins. Missing artifacts return 404 rather than SPA HTML. Root metadata/installer use no-cache; versioned downloads are immutable. SHA-256 detects mismatch/corruption; HTTPS supplies origin trust, not an independent publisher signature. No forge credentials or Rust toolchain are needed on agent hosts.

CI verified 19 integration/browser checks, 2 Rust tests, actual x86-64 and emulated ARM64 enrollment/tmux output/control, and clean installation/reinstallation as UID 1000 on Ubuntu 22.04 and Alpine 3.21. CI databases now use isolated containers and dynamically assigned loopback ports. Public HTTPS acceptance runs after Flux rollout.

Release annotations and both application/migration subPaths advance together. Image references also restore the validated Node 22.23.0 and PostgreSQL 17.11 images, with explicit version/flavor tags plus digests. There are no schema, Secret, PVC, DNS, or tunnel changes. Roll back to `relay-0.1.0-20261001` with its original annotations if needed; schema compatibility is unchanged. Keep prior connector version directories inside subsequent archives when retaining pinned public download URLs. Stage new release directories before changing the Deployment; never replace a mounted directory in place.

### Runtime version guard

While this release was staged, automated digest-only PRs #1014 and #1015 resolved the tagless image references against latest PostgreSQL 18.6 and Node 26.10. PostgreSQL refused the existing major-17 data directory, leaving the migration container unable to reach the database. These manifests restore the last tested digests and add explicit `17.11-alpine` / `22.23.0-bookworm-slim` tags. Relay-scoped Renovate rules restrict updates to PostgreSQL 17.x and Node 22.x, grouping PostgreSQL server/dump-tool updates. Changing these major bounds requires runtime acceptance or a planned database upgrade/restore rehearsal. Do not reinitialize or delete the database PVC to resolve a version mismatch.

### Release storage capacity

The release PVC requests 2 GiB. After staging on 2026-10-01, `du -sk` reported 70,210 KiB for 0.1.0 and 79,519 KiB for 0.1.2: approximately 146 MiB total, or 7.2% of that budget. The NFS `df` result describes the shared export, so it is not used as the PVC budget. Before staging, compare existing `du -sk /releases/*` usage plus the new archive's extracted size against that budget. Retain the active release and the previous validated rollback release. Additional historical runtime directories can be removed by an operator only after their archive and checksum are verified in Gitea and no pod mounts them. Keep at most three connector versions in the next runtime archive; older pinned public URLs are retired explicitly. Long-term archive retention belongs in the release repository, rather than accumulating every runtime directory on the PVC.

### Release asset retention (Gitea attachments)

Owner-approved 2026-11-23. Every Relay release uploads about 306 MB of assets to Gitea's `gitea-shared-storage`
volume. Most of it is three per-commit bundles, `relay-codex-*` (three ~84 MB parts), `relay-pi-*` (~75 MB) and
`relay-holder-*` (~13 MB), rebuilt and re-uploaded even by hub-only releases. Releasing every console feature as it
lands added about 2 GB in one night and took the volume to 90.5% (expanded to 50 Gi in ailab #1953).

**The rule.** Only those three bundle families are ever deleted. Every release object, tag and other asset
(manifests, `SHA256SUMS`, connector binaries, skill files, receipts) stays. A release keeps its bundles when it is
one of the newest five, or its version is named anywhere in this repo's Relay pins
(`scripts/relay_release_retention.py`, `PIN_PATHS`), or it is passed with `--keep`. `v0.2.0` is never touched:
llm-router's `deploy/publish.py` uses it as its artifact store for router image tarballs and their deployment
receipts, which the llm-router runbooks link. A deleted bundle can be rebuilt from its tag by re-running that tag's
release workflow.

**Run it.** From a checkout of main, in Git Bash:

```sh
scripts/relay-release-retention.sh                 # dry run: prints KEEP, DELETE per release, TOTAL and PLAN-SHA256
scripts/relay-release-retention.sh --execute <sha> # deletes exactly that plan, then re-reads each release
```

`--execute` deletes only when the freshly computed plan has exactly the sha256 the owner approved. A new release
shifts the newest five and so changes the sha; re-run the dry run and get the new list approved. The script reads
and deletes through `scripts/gitea-api.sh` (workstation-bot). Deleted files free ext4 space inside the volume; the
QNAP LUN does not shrink (no UNMAP), which is fine.

## Worker approvals and Assistant parity: 0.2.0 CI image

Gitea CI in [cchifor/relay](https://git.chifor.me/cchifor/relay) publishes the
validated runtime as `registry.chifor.me/relay/control-plane`, then a reviewed
Flux change pins its digest in both the migration and application containers.
The image uses the existing Node 22.23.3 runtime digest, includes production
code/dependencies and public downloads, and needs no package installation or
code PVC mount at startup. Previous directories remain on `relay-releases`;
retain that PVC and the coordinated backup for recovery.

Application source is `e82a1222d4eab1d410ad67bcf017ada2f2856f12`, merged in PR #1.
CI verifies the candidate runtime archive SHA-256, then replaces its connector
files with the canonical artifacts from the successful v0.2.0 tag workflow.
The [release page](https://git.chifor.me/cchifor/relay/releases/tag/v0.2.0)
contains a `deployment-images-<run>.json` receipt with image digests, input
archive hashes, source commits and public connector hashes. The image digest
identifies the final payload; the older runtime archive alone does not contain
the canonical tag-job connector bytes.

Worker agents follow `/skills/platform-connect/SKILL.md`, install the connector,
and run its join flow. Pending hosts appear live in Agents → Connector hosts for
administrator authorization or blocking. Connector 0.2.0 waits for approval and
retains its private host identity; existing approved host credentials survive.
Legacy enrollment endpoints return 410. Version 0.1.2 downloads remain available.
The app opens Assistant, renames Overview to Status (`#/status`, with legacy
redirects), and moves Plugins into Settings.

Deploy [router API support, AILab #1032](https://git.chifor.me/cchifor/ailab/pulls/1032)
first and verify Relay's existing inference key can discover eligible tool
routes with `x-agent-id: relay-assistant`. No router administrator credential is
provided to Relay.

Migration 002 adds host access state, workspace revisions and persisted
Assistant turns/events/preferences/images. Its revoked-host update runs per
tenant under the non-bypass schema owner. Coordinated recovery generation
`20261002T161029Z-ed959ab0-da66-4ddc-bce3-f2337cf80b06` passed every checksum and
a complete restore/migration rehearsal as `relay_migrator`: 1 agent, 1 connector,
3 conversations, 6 messages and 5 plugins preserved, all 14 tenant tables with
forced RLS. Refresh the coordinated backup before rollout if data changed.

After the normal protected-main review and Flux rollout, verify migration init,
readiness, login, new SPA, public skill and canonical connector manifest, host
approval/blocking, and Assistant streaming. Recreate keeps one control plane.
Keep `relay-0.1.2-20261001` and its backup. Rolling only the old application back
does not restore legacy enrollment state; freeze writes and perform coordinated
database/plugin recovery when a complete rollback is needed. Existing Secrets,
data PVCs, PostgreSQL, backup scheduling, DNS and tunnel routes are unchanged.

Published by [Gitea CI run 57525](https://git.chifor.me/cchifor/relay/actions/runs/57525):
`registry.chifor.me/relay/control-plane@sha256:48b408402873b38c74665121e98739fccf7f6d6aa5e4443957fe051661ecad31`.

## Managed router access — pending public approval integration

Relay requests keys through [llm-router's public agent contract](https://router.chifor.me/agent/skill.md):
request, router-administrator approval, and one-time redeem into the credential
store. Rotation requires a new approval; revocation occurs in Router Settings.
Relay shows a persistent pending notification with the human code and approval
link. Poll tokens and issued keys must never appear in browser responses, logs,
plaintext database columns, or this runbook.

The dedicated trust bridge is deferred. Its implementation and deployment
material are preserved on the `todo/relay-router-trust-bridge` branches in
[Relay](https://git.chifor.me/cchifor/relay/src/branch/todo/relay-router-trust-bridge)
and [AILab](https://git.chifor.me/cchifor/ailab/src/branch/todo/relay-router-trust-bridge).
These branches are TODO references, not activation candidates. The old
`relay-router-control-plane` and `llm-router-relay-keys` components have been
removed from the deployment tree. Do not provision signing keys, a router trust
Secret, or a Relay trust mapping. This retirement changes no live llm-router
image, configuration, or deployment.

`RELAY_AGENT_CONTROL_PLANE`, qualified profiles, and pools stay disabled until
the public approval integration and its constrained acceptance are reviewed.
The nonsecret record remains at `relay-v060-activation-evidence.yaml` for
continuity; it now describes the public contract rather than the retired bridge.
The activation gate prevents enabling the retired components or the managed flag
while that record is pending. Default communication may be deployed independently
using `RELAY_AGENT_COMMUNICATION`; it does not authorize managed activation.

### Required integration and acceptance evidence

- A reviewed Relay release persists pending request state and notifications,
  enforces at most one pending request per profile, and handles denial, expiry,
  delivery loss, revocation, rate limits, and restart recovery.
- Router approval determines routes and lifetime. Keys are redeemed exactly
  once into a confirmed secret-store write. No Relay-specific router changes
  are required.
- OpenBao escrow and worker delivery remain separate requirements. Use the
  provisioned `af` mount and `relay/router` prefix. A private origin or estate CA
  needs a reviewed narrow egress/CA change before activation.
- One named acceptance worker has the matching connector, holder, renderer,
  private-file permissions, and approved profile. Record exact source, image,
  artifact, and deployment identities with a rollback target.
- Record request → approve → redeem → route → rotate → revoke against the
  supported runtime, plus loss/restart handling and secret confinement. Codex
  live acceptance awaits provider capacity; fixture tests are not live evidence.

Ship activation only through a reviewed AILab PR and Flux, pinning the same
immutable image in Relay and its migration container. Remove any obsolete
`admin-key.pem` and `reconciler-key.pem` inputs through the normal secret-management
route if a previously staged connection Secret contains them; this repository
contains no such live Secret and this change does not mutate one.

## Terminal geometry release 0.2.1

The tag CI builds and verifies the application and both portable connectors,
then publishes the application image and a `deployment-images-<run>.json`
receipt on the Relay release. Both application and migration containers use
that exact digest. Existing 0.1.2/0.2.0 connector downloads remain available.

Terminal rendering is isolated from legacy card CSS. A single terminal uses
one full-width grid column. Fit view changes the browser font size while
preserving the worker's grid; minimum-size overflow remains scrollable. Fit
pane uses measured cell dimensions and requires the existing control lease.
For a single-pane window it resizes the window; split windows use pane-local
resizing and report the actual accepted dimensions. The connector broadcasts
local tmux layout changes with a fresh snapshot; the browser applies geometry
and output in order, and subscriptions use the latest stored dimensions.

No schema, Secret, volume or router changes are required. Rollback pins the
previous verified Relay image in both containers through a reviewed PR. The
existing coordinated backups remain valid. Upgrade an existing worker using
the public installer and restart only its connector process, preserving its
state file and tmux session; app deployment does not replace worker processes.

Acceptance covers right-edge column rulers, Unicode, desktop/mobile rendering,
view-only zoom without worker resize, control leases, two viewers, external and
rapid local resizes, reconnect geometry, and keyboard focus after Fit pane.

Release CI: https://git.chifor.me/cchifor/relay/actions/runs/57676

Source: `0fb09ca14732e9addaeacda8e63c94bba46ef431`.

Image: `registry.chifor.me/relay/control-plane@sha256:ffd2fd664bc013ffe03a679cc5811c09011585ba03683f0dd3810c52a941a03c`.

Rollback image: `registry.chifor.me/relay/control-plane@sha256:48b408402873b38c74665121e98739fccf7f6d6aa5e4443957fe051661ecad31`.


## UI refinement release 0.2.2

Relay 0.2.2 refines typography, spacing, dashboard layout and mobile controls,
using self-hosted Inter. Existing Harness and Router colors and saved appearance
preferences are preserved. Clarity is an optional slate and soft blue palette
in Settings → Appearance, with light, dark and system modes.

Source: `28b204b87a4f75dc2085092a230bcd3cc2009dcb` (Relay PRs #4 and #5).
Release CI: https://git.chifor.me/cchifor/relay/actions/runs/58900

Image: `registry.chifor.me/relay/control-plane@sha256:d78f03bbb963ae1ba75425c00d0a81f6997cf4e49ea9ae82b9e7979b7cb707ec`.

Provenance: `deployment-images-58900.json` on the
[Relay v0.2.2 release](https://git.chifor.me/cchifor/relay/releases/tag/v0.2.2).

Rollback image: `registry.chifor.me/relay/control-plane@sha256:ffd2fd664bc013ffe03a679cc5811c09011585ba03683f0dd3810c52a941a03c`.

The release changes presentation and appearance selection, plus synchronized
release version metadata. Backend, terminal and connector behavior, database
schemas, Secrets, volumes and routes are unchanged. Existing workers need no
connector restart or upgrade. Both application and migration containers must
use the same receipt image digest. Rollback pins the verified 0.2.1 image in
both containers; no database rollback is required.

This image retains all three previously deployed connector versions (v0.1.2,
v0.2.0 and v0.2.1) alongside v0.2.2. This deliberately exceeds the old archive's
three-version retention target to keep every existing pinned download URL
working during the UI-only rollout. These files live in the immutable image,
not the release PVC; retiring old URLs requires a separate explicit change.

Validation before publication: typecheck, formatting, production build,
29 application/browser checks, two Rust tests, unchanged-palette regression
coverage, and 30 page/viewport visual checks. Tag CI additionally verifies
clean connector installation and the immutable image. After Flux rollout,
verify public health/readiness, exact UI/font assets, palette colors and saved
appearance, plus checksums for current and retained connector downloads.


## Browser tab icon release 0.2.3

Relay now declares a local SVG favicon using the same blue terminal symbol as
the navigation rail. It is served on the sign-in page and all app routes.

Source: `a389d2b031df1c8cc11b00539c6ce1c7bfd260db` (Relay PR #6).
Release CI: https://git.chifor.me/cchifor/relay/actions/runs/59190

Image: `registry.chifor.me/relay/control-plane@sha256:c82acd6168d96285dd565c59fefe584b7456c0d046880aa81d23fff3689433a9`.

Provenance: `deployment-images-59190.json` on the
[Relay v0.2.3 release](https://git.chifor.me/cchifor/relay/releases/tag/v0.2.3).

Rollback image: `registry.chifor.me/relay/control-plane@sha256:d78f03bbb963ae1ba75425c00d0a81f6997cf4e49ea9ae82b9e7979b7cb707ec`.

Both application and migration containers use the same verified digest.
This release adds only the favicon and release metadata; no schema, Secret,
volume, route or connector behavior changes are required. Existing workers
need no restart or upgrade. The image retains all existing pinned connector
downloads (v0.1.2, v0.2.0, v0.2.1 and v0.2.2) alongside v0.2.3.
Rollback restores the v0.2.2 digest in both containers through a reviewed PR.

Validation: build, typecheck, formatting, 29 application/browser checks and
clean connector installation passed in Gitea release CI. Chromium verified
the favicon declaration, SVG MIME type, exact bytes and image decoding.
After rollout, verify public health/readiness, `/favicon.svg` against the
source asset, the document favicon link, and retained connector manifests.


## Persistent host and terminal workspace release 0.3.0

Source: `dafe4de8ccbcdfa4f4a11fdc99972b9481c26ea3` ([Relay PR #8](https://git.chifor.me/cchifor/relay/pulls/8)).
Release CI: https://git.chifor.me/cchifor/relay/actions/runs/61038

Image: `registry.chifor.me/relay/control-plane@sha256:1ce1e70eadaccf0f07c92de408f623c2492cc507651004ed3dccf512bf3bf420`.

Provenance: `deployment-images-61038.json` on the
[Relay v0.3.0 release](https://git.chifor.me/cchifor/relay/releases/tag/v0.3.0).
Both application and migration containers use this exact digest. The image
retains all connector downloads from v0.1.2 through v0.2.3.

Agents and pending host approvals share one searchable table with host details,
label editing, overflow actions and a top-right connection skill link. Agent
rows open the focused terminal. Matrix remains available alongside pane and
full tmux views. Native tmux uses a private observer client and the existing
control lease. Image/file uploads are bounded, host-private and insert a quoted
path without submitting Enter. Activity gains filtering and event details;
Status remains the separate live-health view. Assistant, all existing themes
and Settings → Appearance are preserved. Workspace settings are removed.

The updated Connect skill installs a Linux systemd user service with verified
lingering, discovering recognized agents across current and future sessions.
Approval covers the account and configured tmux sockets; expanding the scope
requires fresh approval. Existing remote connector processes keep working and
are not replaced by application deployment. Upgrade a worker through the new
skill to enable persistent host connections and the new terminal/upload modes.

Migration 003 adds host approval and agent display metadata. A full baseline
restore/rehearsal preserved existing records, restricted migrator ownership
and all 14 forced-RLS tables. The rollout gate above captures and verifies a
fresh coordinated backup before this migration. Local validation passed 56
application/browser tests and seven Rust tests, real service restart checks,
ARM64 integration under QEMU and clean Ubuntu/Alpine installation; tag CI
repeated build, integration/browser and portable connector checks. The backup
gate passed 12 regression tests plus a real restricted dump/restore under the
exact pinned images.

After normal Flux reconciliation, verify the new manifest/source and UI assets,
health/readiness, isolated host approval, Matrix and focused/full tmux control,
exact uploaded bytes, service restart/reconnection, Activity and preserved
Appearance/Assistant pages. Remove only the acceptance host's service/socket
and block its generated host identity after verification.

Rollback image: `registry.chifor.me/relay/control-plane@sha256:c82acd6168d96285dd565c59fefe584b7456c0d046880aa81d23fff3689433a9`.
Restore that digest in both containers and the v0.2.3 source/release annotations
through a reviewed PR. The migration is additive; leave its columns in place
for an application rollback. Database restoration is reserved for a recovery
that actually requires it, using matching dump and plugin artifacts.


## Workspace UI release 0.3.1

Source: `1a94684350342a41c5a95c8e742a86a49261af3e`, [Relay PR #9](https://git.chifor.me/cchifor/relay/pulls/9).
Image: `registry.chifor.me/relay/control-plane@sha256:d089449d0185dfa86b751f21017d6810f3d16afabb978689f78a0c942ab1c2df`.
Provenance: [deployment-images-63408.json](https://git.chifor.me/cchifor/relay/releases/download/v0.3.1/deployment-images-63408.json),
produced by [release CI 63408](https://git.chifor.me/cchifor/relay/actions/runs/63408).
Both the application and migration containers use this digest. The image keeps
all previously served pinned connector downloads, including v0.3.0.

This release gives every workspace page browser scrolling and a shared Back
button with linked breadcrumbs. Status cards open agent terminals directly;
the old agent detail modal and Latest Activity panel are removed. Matrix,
focused pane and native tmux views have compact terminal headers. Agents and
Activity use search and removable filter chips while preserving their detailed
rows and actions; Agents sort through column headers. Scrollbar thumbs hide
while idle. Browser history restores filters and native tmux selections.

There are no new database migrations or connector behavior changes. Existing
host processes require no upgrade. The existing Recreate and coordinated
backup gate still run before migration and application startup; no Secret,
RBAC, tunnel, PVC or backup policy changes are part of this release.

Local validation passed typecheck, formatting, build and seven suites (55 tests
passed; optional user-service and ARM64 checks skipped locally). Real API,
PostgreSQL, Rust connector and tmux Playwright coverage includes breadcrumbs,
Back, matrix/focused/native views, control, host review, table filters/sorting,
Activity pagination and live snapshots, and document scrolling at 390, 768
and 1440 pixels. Tag CI additionally builds and checks both portable connector
architectures and clean installation.

After Flux reconciliation, verify health/readiness together with the v0.3.1
public manifest, expected source, new UI asset hashes, and retained downloads.
Run authenticated Playwright checks for shared breadcrumbs and Back, Status
terminal links, matrix/focused views, table filters/sorting, Activity details,
and responsive scrolling. Readiness of the expected release demonstrates the
ordered backup/migration gate completed; detailed generation logs, a fresh
live restore drill and offsite backup capture need separate observation.

Rollback restores `registry.chifor.me/relay/control-plane@sha256:1ce1e70eadaccf0f07c92de408f623c2492cc507651004ed3dccf512bf3bf420`
in both containers, `relay-0.3.0-ci-20261003` and source
`dafe4de8ccbcdfa4f4a11fdc99972b9481c26ea3` through a reviewed GitOps PR.
No database restore or connector restart is required to roll back this UI release.


## Agent deletion and sorting release 0.3.3

Source: `05a07dc4d373f028388309adc7b635af4a7d4d8d` ([Relay PR #10](https://git.chifor.me/cchifor/relay/pulls/10)).
Image: `registry.chifor.me/relay/control-plane@sha256:5ad2ab3aada9784875c652fda59fcfdb89994bf14ad1a0b987b8a8804b50a3f3` in both the application and migration containers.
Provenance: [deployment-images-63803.json](https://git.chifor.me/cchifor/relay/releases/download/v0.3.3/deployment-images-63803.json),
from successful [release CI 63803](https://git.chifor.me/cchifor/relay/actions/runs/63803).
All previous pinned connector downloads, including v0.3.1, are retained.

Administrators can confirm **Agents → ⋯ → Delete agent…** to remove the Relay
record and saved-layout references. Viewers and control leases are closed;
the host, tmux process, other agents, and historical Activity events remain.
Migration 004 adds the tenant-isolated `agent_tombstones` table with forced RLS
and grants the existing runtime role access. Deleted pane identities are
suppressed during both automatic discovery and explicit registration; new panes
can register normally. The existing coordinated backup gate runs before the
additive migration. Connector behavior is unchanged and hosts need no upgrade.

Column headers now cycle ascending, descending, then unsorted. The third click
restores default attention-first ordering, removes explicit sort parameters,
and displays the two-arrow icon. Menus fit short/mobile viewports.

Validation includes permissions and tenant boundaries, lease/layout cleanup,
retained audit history, suppression across app/host restarts, stale broker-work
fencing, and migration under a restricted non-bypass owner. Real API,
PostgreSQL, Rust connector and tmux Playwright coverage verifies deletion,
cancellation, viewer restrictions, another browser's immediate update,
desktop/mobile layouts, preserved worker processes and all five sort cycles.
Production acceptance opens and cancels Delete on existing records; it must
not delete users' agents merely to verify the UI. Check exact release/assets,
health/readiness, retained downloads and browser errors after reconciliation.

Rollback pins `registry.chifor.me/relay/control-plane@sha256:d089449d0185dfa86b751f21017d6810f3d16afabb978689f78a0c942ab1c2df`
in both containers and restores `relay-0.3.1-ci-20261004` with source
`1a94684350342a41c5a95c8e742a86a49261af3e` through a reviewed PR. Keep migration
004's table in place; do not restore an older database just to roll back the
application. Older code does not honor deletion suppression, so a previously
deleted pane may be rediscovered while running the old release.


## Host deletion release 0.3.4

Source: `2e02ba4c281de754065a77ac221b3352474b2536` ([Relay PR #11](https://git.chifor.me/cchifor/relay/pulls/11)).
Image: `registry.chifor.me/relay/control-plane@sha256:6469aa151ecc13ec7f3fedaeb8de9c103fd41f9ad37f3878fad6a81a51dacb23` in both the application and migration containers.
Provenance: [deployment-images-64003.json](https://git.chifor.me/cchifor/relay/releases/download/v0.3.4/deployment-images-64003.json),
from successful [release CI 64003](https://git.chifor.me/cchifor/relay/actions/runs/64003).
All previous published connector downloads through v0.3.3 are retained.

Administrators can confirm **Agents → ⋯ → Delete host…** on a host or one of
its agent rows. Deletion removes the registration, associated agents, leases
and saved-layout entries, closes viewers and revokes connector access.
Worker processes and tmux sessions keep running; historical Activity remains
filterable by the removed host. Empty approved/blocked hosts are labeled
**Registered host** instead of **Host access request**.

Migration 005 adds `connector_tombstones` with forced tenant RLS and grants
the existing runtime role access. It stores only deleted installation IDs,
credential hashes and deletion times. Enrollment retries serialize with host
deletion and reject either a retired ID or credential. To reconnect intentionally,
use a fresh connector `--state` path and request new administrator approval.
Hosts require no connector upgrade. The existing coordinated database/artifact
backup and verification gate runs before this additive migration.

Validation covers roles and tenant boundaries, reviewed revisions, all host
states, lease/layout cleanup, retained audit history, concurrent retries,
restart suppression and restricted-role migration. Real API/PostgreSQL/Rust/tmux
Playwright tests delete empty and live hosts on desktop/mobile, verify
cancellation and viewer restrictions, immediate cross-browser removal,
unchanged tmux process IDs, and a rejected access request from the restarted
connector. Production acceptance cancels existing-host confirmations and checks
health/readiness, exact release/UI/download hashes, labels and sort cycles.
It must not delete user hosts merely to validate the release.

Rollback pins `registry.chifor.me/relay/control-plane@sha256:5ad2ab3aada9784875c652fda59fcfdb89994bf14ad1a0b987b8a8804b50a3f3`
in both containers and restores `relay-0.3.3-ci-20261004` with source
`05a07dc4d373f028388309adc7b635af4a7d4d8d` through a reviewed PR. Leave migration
005 in place; do not restore an old database merely to roll back code. Older
code ignores connector tombstones, so a deleted installation could reappear
as a pending request during rollback; approval is still required.


## Account menu release 0.3.5

Source: `a78d6f33dcc14c7ecd34b12b1adca23975dea874` ([Relay PR #12](https://git.chifor.me/cchifor/relay/pulls/12)).
Image: `registry.chifor.me/relay/control-plane@sha256:25640aafcdf4484ebe87c47ebfa9be1a3dc69233dca6b9b6a0df5a97416cb82d` in both the application and migration containers.
Provenance: [deployment-images-69146.json](https://git.chifor.me/cchifor/relay/releases/download/v0.3.5/deployment-images-69146.json),
from successful [release CI 69146](https://git.chifor.me/cchifor/relay/actions/runs/69146).
Previous published connector downloads through v0.3.4 are retained.

The sidebar account button opens Settings, Account and Sign out. Outside clicks
and Escape dismiss the menu; Escape restores trigger focus. Keyboard navigation,
collapsed rails, mobile same-route navigation, theme palettes and long names
are supported. The popup renders outside the scrolling rail to avoid clipping.
Logout prevents duplicate requests, preserves error reporting and permits retry.

There are no schema or connector behavior changes. Existing workers require no
upgrade. Preserve the existing single-replica Recreate strategy and coordinated
backup/migration startup gate. No new secrets, routes, storage or RBAC are needed.

Local verification includes typechecking, production build, repository formatting
and five real-session browser tests, covering failed and successful logout and
existing appearance controls. Source and tag CI run the full application and
connector verification. Production acceptance checks health/readiness, the exact
source manifest and image UI asset hashes, desktop/mobile navigation, outside
click and Escape dismissal, and logout of its own newly created test session.
It must not change existing hosts, agents, conversations or settings.

Rollback restores `registry.chifor.me/relay/control-plane@sha256:6469aa151ecc13ec7f3fedaeb8de9c103fd41f9ad37f3878fad6a81a51dacb23`
in both containers, release `relay-0.3.4-ci-20261004` and source
`2e02ba4c281de754065a77ac221b3352474b2536` through a reviewed GitOps change.
No database restore or worker downgrade is needed for this UI-only rollback.


## Control-plane and authentication release 0.5.2 — stage 1, local sign-in

Source: `39767c6329524a36fce9875a14f37a0eef942c32` (Relay main after [PR #140](https://git.chifor.me/cchifor/relay/pulls/140); tag `v0.5.2`, release 2124).
Image: `registry.chifor.me/relay/control-plane@sha256:3571fb473a1657c6ee85405e08b0505204139449be9dd91da7b6fc717119b6cc` in both the application and migration containers.
Provenance: `deployment-images-84067.json` on the [v0.5.2 release](https://git.chifor.me/cchifor/relay/releases/tag/v0.5.2),
from the successful [release CI 84067](https://git.chifor.me/cchifor/relay/actions/runs/84067). The
registry index for that digest was re-read and hashes to the same value.

This is the first deployment since 0.3.5. It carries the v0.4.0 control-plane milestones and the
v0.5.x OIDC relying-party code, and it applies migrations `006`–`049` (forward-only, none drops a
table or column). Every new control-plane feature stays disabled by default: no pool, profile,
approval file, notification, monitoring or Gitea-issuer input is set here.

**Authentication is unchanged in this stage.** `RELAY_AUTH_MODE=local` is pinned on the `relay`
container rather than left to the release default, so Relay keeps the administrator-token sign-in.
Stage 2 flips that one value to `oidc` against the ailab Keycloak (`id.chifor.me`, realm `relay`,
ADR 0038) in a separate reviewed change. That change's rollback is this state.

**No old pod runs against the new schema.** The Deployment strategy is `Recreate`: the 0.3.5 pod
is terminated before the new pod's init chain starts. The `backup-database` and `backup-artifacts`
init containers must publish `/tmp/relay-pre-migration-backup.json`, or `migrate` does not start.
Then `migrate` applies 006–049 and re-applies every `relay_app` grant, and only then does the
0.5.2 `relay` container start.

**Evidence to record for this rollout**, nonsecret, with UTC times:

- the manual pre-merge backup run (Job created from `relay-postgres-dump`) and its published
  generation;
- the pre-migration generation named in the `backup-database` log of the **first** init attempt
  (see the rollback note on retries), plus any later attempts' generations;
- the `migrate` and `bootstrap` log lines and exit 0, and `SELECT max(version) FROM
  schema_migrations` = 49;
- Relay 1/1 Ready on the new digest;
- `/health` and `/ready` returning 200, and `/api/auth/config` reporting local;
- one administrator-token sign-in returning 200.

### Restore rehearsal (2026-10-13, before the merge)

Generation `20261013T073237Z-8a79e0e2-34ca-4619-90f4-9840ab4a4638` was produced by a manual Job from
`relay-postgres-dump`.

- **Checks.** Every `SHA256SUMS` entry was OK. The copied `relay.dump` re-hashed to the same sha256
  (`535c5695…`).
- **Restore.** It was restored into a **disposable** database on `relay-postgres`, as
  `relay_migrator` (`pg_restore -U postgres --role=relay_migrator --no-owner --no-acl
  --exit-on-error`), after replaying the bootstrap's per-database grants. The restore took about
  2 s.
- **Result.** 22/22 tables, 167/167 rows, every table owned by `relay_migrator`, and 16/16 tables
  with forced RLS. The disposable database was dropped.
- **Finding.** After `--no-acl`, `relay_app` had **no** privilege on its 16 tables. Its grants come
  from `migrate` (both 0.3.5's and 0.5.2's `scripts/migrate.ts` re-grant `relay_app` on every run),
  not from the bootstrap's default privileges. A restore is therefore only usable **after** the
  release's `migrate` has run, which is exactly what the init chain does.

This rehearsed the database restore, not the full rollback below.

### Rollback to 0.3.5

Auth needs no rollback in this stage. Running the 0.3.5 image against the migrated schema-49
database is **untested**. Every Relay DSN selects its database by the name `relay`, so a rollback
swaps that database and needs no Secret change. Do not start 0.3.5 against schema 49.

1. **Freeze.** Run `flux suspend kustomization apps -n flux-system`, then
   `kubectl --context admin@ai -n relay scale deploy/relay --replicas=0`, and wait until no `relay`
   pod remains.
2. **Swap the database.** As `postgres`, by local socket inside `relay-postgres-0`:
   1. `ALTER DATABASE relay RENAME TO relay_failed_v052;`
   2. `CREATE DATABASE relay OWNER relay_migrator;`
   3. In the new `relay` database, replay the per-database statements from
      `postgres-bootstrap.yaml`: the `REVOKE CREATE ON SCHEMA public`, the `GRANT USAGE`, and the
      four `ALTER DEFAULT PRIVILEGES`.
3. **Restore.** Pick the generation first:
   - **Use the EARLIEST generation of this rollout**, the one named in the `backup-database` log of
     the first init attempt. `migrate` commits each migration file in its own transaction. If it
     fails partway, the init chain retries, and every retry's `backup-database` publishes a new
     generation of an already **partially migrated** database. Never restore the latest
     generation by default.
   - If the first attempt's generation is unknown, use the manual pre-merge generation
     `20261013T073237Z-8a79e0e2-34ca-4619-90f4-9840ab4a4638`. It is known pure 0.3.5 (schema 5),
     but it loses writes made between 07:32Z and the rollout.
   - Either way, confirm on the restored database that `max(version) FROM schema_migrations` = 5.

   Copy that generation's `relay.dump` into the pod and check it against the generation's
   `SHA256SUMS`. Then run `pg_restore -U postgres --role=relay_migrator --no-owner --no-acl
   --exit-on-error -d relay`.
4. **Verify the restored database before anything starts**:
   - table and row counts match the generation;
   - every table is owned by `relay_migrator`;
   - 16 tables have forced RLS.

   `relay_app` grants are expected to be missing at this point.
5. **Restore artifacts if needed.** If plugin artifacts changed during the failed release, restore
   the generation's `plugins/` tree to `relay-data`.
6. **Pin 0.3.5.** In a reviewed PR, pin
   `registry.chifor.me/relay/control-plane@sha256:25640aafcdf4484ebe87c47ebfa9be1a3dc69233dca6b9b6a0df5a97416cb82d`,
   release `relay-0.3.5-ci-20261006` and source `a78d6f33dcc14c7ecd34b12b1adca23975dea874`, and
   remove the `RELAY_AUTH_MODE` line. Merge it, then run `flux resume kustomization apps -n
   flux-system`.
7. **Check the first start.** 0.3.5's `migrate` finds its schema current and re-grants `relay_app`.
   Check `/ready`, an administrator-token sign-in, and the counts.
8. **Clean up.** Drop `relay_failed_v052` only after acceptance.

## Authentication release 0.5.2 — stage 2, sign-in through the ailab Keycloak

Same image as stage 1 (`sha256:3571fb47…`). This stage only switches the browser sign-in:

- `RELAY_AUTH_MODE=oidc`;
- `OIDC_ISSUER=https://id.chifor.me/realms/relay`, `OIDC_CLIENT_ID=relay`;
- `OIDC_PROVIDER_NAME=Relay ID`, `OIDC_REQUIRE_EMAIL_VERIFIED=1`;
- `OIDC_CLIENT_SECRET` in `relay-secrets`, which must equal Keycloak's `relay` client secret
  (compare sha256 prefixes, never values).

The identity provider is ADR 0038, with its runbook in `docs/runbooks/keycloak.md`. There is no
`OIDC_IDP_HINT` until the Google broker exists.

**Merge only after** Keycloak is Ready, the realm import is logged, discovery returns exactly
`https://id.chifor.me/realms/relay`, the client checks pass, and the client secret's hash equals
this Secret's (keycloak runbook, "First deployment").

**Who gets in.** Signing up at `id.chifor.me` grants nothing. A person reaches Relay only after an
operator has done both of these (keycloak runbook, "Members"):

- confirmed them out of band and set `emailVerified=true` on their exact Keycloak user ID;
- bound `https://id.chifor.me/realms/relay|<that id>` with `node dist/scripts/member.js`.

`POST /api/auth/login` (the administrator token) answers 404 while this mode is on. A Relay session
lasts up to 8 h, and disabling the Keycloak user does not end it. `member.js` only upserts a role,
and revokes that user's sessions whenever it runs. To remove someone, disable their Keycloak user,
then delete their Relay membership and sessions as `postgres` inside `relay-postgres-0`
(`DELETE FROM sessions …; DELETE FROM memberships …` for that `user_id` and tenant).

**Acceptance**, recorded with UTC times and nonsecret evidence:

- `/api/auth/config` reports OIDC.
- The first member signs in. The `users.subject` row equals the recorded `issuer|id` exactly, and
  the ID token carries `email_verified=true`.
- A throwaway sign-up is denied with no session.
- The same throwaway, bound while `emailVerified=false`, is rejected.
- Logout removes the Relay session.
- A tampered `state` creates no session.
- The admin-token login returns 404.

Afterwards, remove the throwaway's Relay membership and delete its Keycloak user.

**Rollback**: one reviewed change setting `RELAY_AUTH_MODE` back to `local` (stage 1; its
admin-token sign-in was verified). Then revoke the sessions OIDC minted. They stay valid for up to
8 h, and the two modes must not overlap. As `postgres` inside `relay-postgres-0`, against `relay`:

```sql
DELETE FROM sessions s USING users u
 WHERE s.user_id = u.id AND u.subject LIKE 'https://id.chifor.me/realms/relay|%';
```

The `OIDC_*` values may stay. Memberships keyed on the Keycloak issuer simply stop matching
anything.

**Callback URL**: Relay builds `redirect_uri` from `RELAY_URL` (`https://relay.chifor.me` +
`/api/auth/callback`), not from request or proxy headers. In OIDC mode Relay refuses to start
unless `RELAY_URL` is an exact HTTPS origin. Keycloak's `relay` client allows exactly that one
redirect URI, so changing the public origin means changing both.

## Operator automation identity (just-in-time admin, 2026-11-16)

Relay's admin API (`authorize(req, "admin")`) accepts only a `relay_session` from the OIDC login
(`RELAY_AUTH_MODE=oidc`; Bearer tokens are connector-only and `POST /api/auth/login` answers 404).
Instead of a person handing the operator a browser cookie, the operator uses a dedicated Keycloak
account with **no Relay membership at rest**:

| What | Where |
| --- | --- |
| Keycloak user | `relay-operator@ailab.invalid`, id `72e99c0a-fce0-42f1-8e2a-af1363b5aa4f`, realm `relay` |
| Relay subject | `https://id.chifor.me/realms/relay|72e99c0a-fce0-42f1-8e2a-af1363b5aa4f`, user `a2d7daaa-27e1-422b-9909-d8ba5ae9c9c8`, display name `relay-operator (automation)` |
| Password | OpenBao `af/relay/operator-oidc` (`username`, `password`, `subject`, `keycloak_user_id`), read with the breakglass token over stdin |
| Tools | `scripts/relay-operator.py` (host: kubectl + docker), `scripts/relay-admin-call.py` (runs in `python:3.13-bookworm@sha256:073ffebb…`, stdlib only) |

`python scripts/relay-operator.py call OP [ARGS]` does, in order:

1. `member.js --role admin` for that subject (cluster admin is the real gate, as for every operator
   step);
2. in the container: Relay `/api/auth/oidc` -> the Keycloak login form -> `/api/auth/callback`. Every
   redirect is followed by hand and its `Location` checked (`auth_error=…` fails closed), with an
   explicit User-Agent (Cloudflare refuses Python's default). The session cookie stays in memory;
   `/api/auth/me` must say `relay-operator (automation)` and `admin`;
3. ONE call from the allowlist: `me`, `list-installations`, `get-installation ID`, `list-fleets`, `fleet-options`,
   `fleet-readiness ID`, `enrollment-token ID [--ttl S]`, `list-agent-keys [--match TEXT]`,
   `revoke-agent-key ID --expect-name NAME [--expect-host HOST]`, `get-holder-observation CONNECTOR`,
   `retire-holder-observation …`, `revoke-launch-profile …`, `revoke-router-binding …`,
   `list-hosts [--match TEXT]`,
   `delete-host ID --expect-name NAME --expect-revision N --expect-last-seen TEXT|null` (see below),
   `remove-cluster-agent WORKER --expect-name NAME --installation ID --owner-decision KEY` (see below),
   `pause-vm-site` and `resume-vm-site` (`docs/runbooks/relay-agent-runtime.md`, "Pausing the site"),
   `approve-host ID --expect-name NAME --expect-revision N --expect-account ACCOUNT --expect-sockets default
   --owner-decision KEY` (see below), the only approval there is, and none without an owner decision. There is no
   grant, no policy, no delegation, no key creation and no key reveal. `read-report` and `send-task` are not called
   this way: each has a command of its own (see below), because their texts belong into files;
4. `POST /api/auth/logout` with `Origin` (without it the 403 would leave the session alive for 8 h),
   then `/api/auth/me` must answer 401;
5. in a `finally` that already covers the grant (`member.js` can commit and still report a transport
   error): delete the identity's memberships and sessions (the subject travels as a psql variable, never
   interpolated into the SQL), read back `0 memberships, 0 sessions`, and end its Keycloak SSO sessions.
   A failure there is printed loudly. It becomes exit code 3 (revoke not confirmed) before any other code, or 5 (Keycloak
   logout) when nothing else failed. A Relay logout that did not close the session exits 4, also only when nothing else
   failed. When the end of the grant is not known, the code is 3 too, whatever is read back: the membership may still
   come. When the Lease is not confirmed any more, nothing is deleted, the code is 7, and the tool says that `revoke` is
   still to be run. A signal waits until all of this is done, and hides no 3.
   When the Lease cannot be asked for at all, for example without `kubectl`, the code is 2, and nothing was granted.
   120 means that the operation is done and stdout did not take its output: after `enrollment-token` ask for a new token,
   because that one is lost. It can hide a 4, a 5, and the 7 of a Lease that was not released, whose words are on stderr. A
   stderr that nobody reads makes no code. A call that runs out of time still hands on what its container had printed.

**It must never approve grants, creation policies or delegations.** Relay re-checks the approver's CURRENT
admin membership at every use of a worker grant, creation policy, management authority, delegation or
repository grant (`workers/grants/authority.ts`, `management/authority.ts`, `delegation/service.ts`, …).
Approved by this identity, they would fail `approver_invalid` the moment its membership is removed.
Installation approval (I3) stays a human admin's step too. The one approval the tool can make is
`approve-host`, for a host that an owner decision names (below; none now): a host's approval is a state of the
host itself, and Relay does not look at its approver again.

**Approving a host an owner decision names (2026-12-31).** It was done twice, and each decision was then taken out of
`relay-admin-call.py`; their words are in the history of that file.

- `2026-12-31-dev-workers-5-6`: on 2026-12-31 the owner decided that this tool may approve `dev-worker-5` and
  `dev-worker-6`, and it approved the two waiting requests at 20:11 and 20:12 UTC. Both calls ended with 0, both hosts read
  `approved` at revision 2, and their connectors were connected.
- `2027-01-01-dev-operator`: `dev-operator`, whose connector runs in the account `relay-connector`. The decision was the
  owner's approval of the request that brought the entry to main, ailab#3053. The time of the approval is in
  [relay-connectors.md](relay-connectors.md#current-inventory).

**Now it approves no host.** `APPROVE_DECISIONS` in `relay-admin-call.py` is empty, and `approve-host` says so and refuses
before it logs in at Relay. A host that asks for access is approved in Fleet by an administrator. Another use needs
another decision of the owner and an entry for it, in a request that the owner approves: `KEY`, the owner's words or the act
that it rests on, the exact names, the account their connectors run as, `granted: True`, and a `notAfter` some days ahead.
Any other name or account is refused before a request is sent. So is every name when `granted` is not `True`, from
`notAfter` on, and when that time is missing or cannot be read. The entry is taken out once its hosts are approved.

What follows is how it works with an entry. It is Fleet's Approve of a waiting host (`POST /api/connectors/:id/authorize`
with the request's `revision`, admin only, `decideHost` in Relay's `server/host-decisions.ts`).

```bash
# 1. On the machine: the connector's own line "Waiting for ... approval at ... (installation ID)" names the ID.
# 2. Read the request: name, access_state `pending`, revision, version, platform.
python scripts/relay-operator.py call list-hosts --match <host-uuid>
# 3. Approve it, pinned to what you read. ACCOUNT is the account the connector runs as.
python scripts/relay-operator.py call approve-host <host-uuid> --expect-name <NAME> --expect-revision <N> \
  --expect-account <ACCOUNT> --expect-sockets default --owner-decision <KEY>
```

- **Before.** It reads the hosts once and refuses, sending nothing, unless exactly one host has the ID and it carries
  the exact name and revision, `access_state: pending`, an `expires_at` that is at least a minute to come (a request waits
  24 hours), `revoked: true` (the hub stores every waiting host that way, and the approval sets it to false),
  `lifecycle_owner: external`, `owner_id: null`, `connect_origin` `anonymous` (no connect code is bound to this request),
  and `metadata` with the exact account, scope `account` and `sockets` `[""]` (the default socket). A missing field
  refuses, and so does a malformed row of any host. A refusal prints what the hub showed of the host, or which row is
  malformed. Any change of a request raises its revision, and the hub approves only the revision that was sent.
- **One host for each name.** It also refuses when another host with this name is approved already, and says its ID. The
  old entry of a machine that was set up anew still reads `approved`, also offline, until an administrator uses
  "Revoke…" on it in Fleet; then run the call again. Waiting, expired and blocked hosts with the name are listed under
  `sameName` with their state and refuse nothing.
- **One approval, read back.** It sends one `POST` and never repeats it, also not without an answer. Then it lists the
  hosts again. Exit 0 only when the host reads `approved`, not revoked, at revision N+1, with everything else above but
  the expiry as before, and every other host is still listed with its name, state, owner and (outside Relay environments)
  revision. The connector may connect within a second, so the host's `last_seen`, `online`, health and version are not
  judged; the report prints version and platform.
- **Exit 6: it was sent, and that is not what is known afterwards.** The hub refused it (a 409: another revision, no
  longer a live request, or a full host quota; the report prints the hub's own words), the read-back shows something
  else, or the read-back failed (no answer, or a malformed row). Do not send it again: read the host with
  `list-hosts --match ID` first. When the host reads `approved` and only another host changed, look at that one before the
  next approval.
- **Exit 1, 3 or 7 of `call`** can stand in the place of the 6 (it was cut off, the revoke was not confirmed, or the
  Lease was not surely its own). Then `sent` in the report says whether the approval went out; without a report, read the
  host with `list-hosts --match ID` before anything else.
- **The way back, at once and without a browser:** stop and disable the connector's unit on the machine, in a login shell
  of the account the connector runs as. On `dev-operator` that account has no login: use the shell that step 2 of
  [relay-connectors.md, "The operator VM"](relay-connectors.md#the-operator-vm) opens. The connector is a user unit named
  after the ID (`ansible/roles/relay_connector/templates/connector.service.j2`; `relay-connector service install` writes
  the same):

  ```bash
  systemctl --user show relay-connector-<host-uuid>.service -p KillMode   # KillMode=mixed
  systemctl --user disable --now relay-connector-<host-uuid>.service
  ```

  With `KillMode=mixed` (a connector from 0.31.3 on) the stop signals the connector alone: the tmux server and its
  sessions go on. The host then reads offline in Fleet, and its approval stays until an administrator uses "Revoke…" on
  it there. A converge of `ansible/relay-connectors.yml` with `relay_connector_manage_service: true` starts the unit again.
  `delete-host` refuses every dev-worker name.

**Enrollment tokens.** The reissue route answers 200 (approve answers 201). The token is in the first
response only. A replay of the same operationId returns the stored receipt with a null token, so the
tool sends a new operationId every time and writes ONLY the raw token to stdout, for piping straight
into the Secret (a redacted receipt goes to stderr):

```bash
python scripts/relay-operator.py call enrollment-token <installation-id> --ttl 900 \
  | kubectl --context admin@ai -n relay-infra-control create secret generic relay-infrastructure-agent-enrollment --from-file=token=/dev/stdin
```

(On Windows, `kubectl.exe` has no `/dev/stdin`. Build the Secret JSON in memory and pipe it to
`kubectl create -f -` instead.)

**Reading an agent's report.** An agent in a VM has no login for the forge, so it answers a task with a patch as
its report. This puts one answer with its report into a file, for `scripts/report-to-pr.mjs` of the relay repository:

```bash
python scripts/relay-operator.py read-report <bus-uuid> <thread-uuid> --out <new-file>
```

THREAD is the last part of the thread's address in the console. The tool first reads the thread without its text.
Relay gives it the newest 100 messages. An answer is a direct message of a fleet agent to another message, and no request.
When not exactly one answer fits, or the thread has older messages too, it lists the ids and times of the answers it saw,
opens nothing and ends; then add `--message <uuid>`. An answer that is older than those 100 messages cannot be read this
way. The rest is one `call`, with its grant and its revoke:

1. It opens message text, as the console's **Show message text** does. Relay opens it for one person, one view and one
   whole bus, for ten minutes. The view here is a new random id that is written nowhere but in Relay's own event.
2. It reads the text of that one message, and its report. A task's brief is not read. Relay's record also has the start of
   the message that is answered; the tool drops it.
3. It closes the text again and asks for the report once more. Only when Relay refuses that is the report handed out.

`NOT CONFIRMED CLOSED` means that the opening may still be there for this one view. The revoke at the end of the `call`
takes the access away, and the opening itself ends after its ten minutes. If the tool itself is killed there is no revoke,
and the reaper takes the membership away ([relay-operator-reaper.md](relay-operator-reaper.md)).

Relay records the opening in Activity ("Showed message text on bus ..."), with the bus and the view. It does not record
which message was read, nor the closing. The tool prints the ids, the size and the SHA-256 of the report, never its
text, and Docker keeps no log of the container. The file is readable for you alone (on Windows, for whoever may read its
directory). Put it outside of every repository, and delete it when the pull request is open. The tool removes no file. On
any failure, also when it asks for `--message`, it empties its own file, wherever it was moved, and leaves it: take a new
name for the next try, and delete the empty file. If the tool itself is killed or its terminal is closed, the file can
still hold the report. Delete it.

**Giving an agent a task.** This sends one task, or one follow-up, to an agent in a VM. It orders, approves, stops and
deletes nothing: **the owner's page in Relay stays the only place for ordering, approving and deleting an agent.**

```bash
python scripts/relay-operator.py send-task <agent-uuid> --name <agent's name> --brief-file <file> \
  --scope "<the task in one line>" --minutes <1 to 10080> --operation-id <new uuid> --record <a file of the trial's record>
```

The whole task stands in the file: UTF-8, at most 65536 bytes. Read it first. The tool prints the file's size and SHA-256
and the scope, and sends the agent the scope with that sum, and the file as the attached brief. Relay refuses a text with
something like a credential in it. The tool finds that before anything is granted, and names the line. `--minutes` has Relay's
limits: a deadline in the future, and at most seven days away. `call list-fleets` has the agent's id and name.

Only one agent can get it. The site is the one that the owner approved: the only entry of
`kubernetes/components/relay-vm-site-approvals/approvals.json` on main, which the tool fetches from the remote `gitea`. With no
entry, or with two, it refuses. The rest is one `call`, with its grant and its revoke. Relay must say that the site has exactly
one agent, that it is ready, that its id and its name are the two on the command line, and that a message starts a turn now.
Otherwise nothing is opened and nothing is sent. Then the tool opens the text of that agent's bus, because Relay lets nobody
write on a bus without it, sends the task once, and closes the text as `read-report` does.

**When it is not known whether the task was sent**, look for it: the printed line says `unknown`, or the tool was killed and the
record has `asked` for the operation id without an outcome after it. The same command then asks nothing, sends nothing and ends
with 6.

1. The access of that try must be gone. The tool said `revoked (0 memberships, 0 sessions)` in it, or
   `python scripts/relay-operator.py status` says `0 memberships, 0 sessions` now. From then on nothing of that try can arrive any
   more: a message that the hub has begun is finished before that, and no other one is taken.
2. Look in the agent's conversation in Relay for a message from `relay-operator (automation)` from the time of the try, which is the
   `at` (UTC) of the line `asked` in the record. Its text has the scope and the sum of the file.
3. It is there: the task was sent, and nothing more is to do. Wait for the answer. It is not there: run the command with the same
   file and a **new** operation id. That is a first try, which needs an agent that starts a turn now.

`--ask-relay` has the tool ask Relay instead. That rests on the order of the hub's checks, so the option is only for a release for
which the order has been proven: **v0.31.6, and no other**. The proof ran the whole server of that release from its source, with a
database of its own, outside the estate, without the sign-in and without the proxy in front of the hub. The hub that runs here was
not asked. After any change of the hub's release, also one back, the release that runs then needs the same proof before the option
is used. It has to show, with the tool's own question and an agent that takes tasks:

- an operation id that Relay has a message of gets 409 `operation_reused`, also while the agent is busy and after the deadline;
- an operation id that it has no message of gets 404 `reply_unavailable`;
- no question writes anything, and Relay still takes a task with an id that it was only asked for.

Before each use, read which hub serves:

```bash
kubectl --context admin@ai -n relay get pods -l app=relay \
  -o jsonpath='{range .items[*]}{.metadata.annotations.chifor\.me/release} {.status.phase} {.status.containerStatuses[?(@.name=="relay")].imageID}{"\n"}{end}'
```

It has to print exactly this one line. The image is the one that the hub's container runs, by the pod's status:

```text
relay-0.31.6-release-224620 Running registry.chifor.me/relay/control-plane@sha256:d499905de9de7b2e775d8cc73f1da7c0f546b2aa2f325cbd45d9a725acec9009
```

With anything else, such as another line, two lines or none, the option is not used: the three steps above are the way.

With the option the same command, unchanged and with the **same** operation id, first asks Relay whether it has the task, with a
request that cannot become a message. Relay has it: the command gets the first receipt, also when the agent is busy. Relay has not:
the command needs what a first try needs, an agent that starts a turn now and a deadline that has not passed, and ends with 2 when
one is missing. Any other answer, or an agent that is gone, leaves it at 6. A 404 without Relay's own word
is such another answer, for example a page from the proxy in front of the hub.

A follow-up is a task of its own, with a new file and a new operation id, and `--answer-to <uuid>`: the `messageId` of the
agent's answer that `read-report` printed. The agent can still be busy for some seconds after its answer. Then the tool refuses
with `it would start no turn now: HTTP 200, session-busy`, and nothing is sent: run the same command again a little later.

An operation id stands for one task for good: with another file, agent, scope, time or answer it is refused. `--record` gets a line
`begun` before anything is granted, one `asked` before the container starts that sends the task, and one with the outcome: the time,
the agent, the sum of the file, the operation id, the deadline and the ids of Relay's receipt. `deadlineAt` is the deadline in UTC,
and the lines of one run have the same `try`. No text is in it. A run that ends before it has the Lease writes no line. Where the
first line is not sure to stay on the disk, and with it the name of a new file, nothing is granted (on Windows that can be made sure
for the line alone). The outcome is printed too; with `sent` its `busId` and `threadId` are what `read-report` needs. When the tool
says that the line of the outcome could not be confirmed on the disk, keep the printed one: it can be the only one, and the same
command can then end with 6.

One `send-task` at a time uses a record. It holds a lock on `<record>.lock`, an empty file beside it that stays there. The system
frees the lock when the command ends, also when it is killed. A record with a second name (a hard link) is refused, because each
name would have a lock of its own.

| Exit code | What it means | What to do |
| --- | --- | --- |
| 0 | Sent. When the record has it as sent already, nothing is sent and this is the first receipt | Wait for the answer |
| 2 | Refused. This try sent nothing, and the record has no earlier one without a known end, or Relay said (`--ask-relay`) that it has no message of it. Also when the Lease could not be asked for, for example because there is no `kubectl` | Do what the tool says. The same command can run again with the same operation id, and sets a new deadline; another file, scope or time needs a new operation id. When the tool says that the record was not read, the code says nothing of an earlier try: put right what it names, and do not take a new operation id |
| 6 with `unknown` | It is not known whether the task was sent, by this try or by an earlier one. `thisTry` in the line says what this one did | Look for the task in Relay (above) |
| 6 with `sent` | The task was sent, and the printed line is its receipt. Only its line in the record could not be confirmed on the disk, and it may be missing there | Keep the printed line, and wait for the answer. Once the record can be written, the same command says whether it has the receipt: 0 when it has, and 6 with `unknown` when the printed line is the only one |
| 8 | The message text was not confirmed closed. The printed line has the outcome of the task | Nothing for the text: the revoke took the access away, and the opening ends after its ten minutes. Then the task (below) |
| 3 | The membership is not confirmed gone. Either the revoke failed, or the end of the grant is not known, so that the membership may still come: both are a 3 for every `call`. Or the tool did not revoke because it could not confirm its Lease: that is a 3 for `send-task` alone, and a 7 for any other `call`. A 3 comes before every other code. The printed line has the outcome of the task | Do what the tool says: `python scripts/relay-operator.py revoke`, as soon as the Lease is free (below). `status` must say `0 memberships, 0 sessions` afterwards. Then the task (below) |
| 7 | Another `send-task` uses this record, which the tool says: no line is printed then. Or the Lease was not free at the start, or `kubectl` failed on it. In these cases this try granted and sent nothing. Or only the release of the Lease failed, and the membership is gone. The printed line has the outcome of the task | `sent`: wait for the answer. `unknown`: look for the task in Relay (above). Otherwise run the same command again later, with the same operation id |
| 4 | Sent. Relay did not confirm that the tool's own login is closed, or the container ended before it could ask, for example because its time was up | Nothing: the revoke that came after it took the login and the membership away, and that is confirmed. Wait for the answer |
| 5 | Sent, and the membership is gone. Only the account's login at Keycloak could not be ended | Wait for the answer. That login has no rights in Relay without a membership, and it ends by itself when it is idle for long enough. To end it now: `python scripts/relay-operator.py revoke`, as soon as the Lease is free (below) |

A code of this table can stand before a 4 or a 5. The 4 needs nothing then either. What the 5 says stands in the printed line and
in the record, whatever the code is: `"keycloakLogin": "not ended"`. Do then what the row of the code says, and for the login what
the row of the 5 says. After a 3 the `revoke` by hand does both.

An exit code that is not in this table says nothing of the task, and nothing of the membership. First
`python scripts/relay-operator.py status`: it must say `0 memberships, 0 sessions`, otherwise do what stands at 3. Then run the same
command again, unchanged. It goes by the record: it gives the receipt, or ends with 6 when the record has a try without a known end,
or is a first try.

- **The task after a 3 or an 8**, once the access is cleared, by the outcome in the printed line. `sent`: wait for the answer.
  `unknown`: look for it in Relay (above). `not sent`: put right what the tool says, then run the same command again.
- **Before a `revoke` by hand, see that the Lease is free.** `revoke` does not look at it, and too early it takes the membership
  of another run away. This shows it:

  ```bash
  kubectl --context admin@ai -n relay get lease relay-operator-jit -o yaml
  ```

  It is free when `holderIdentity` is empty, or when the time in the annotation `chifor.me/expires-at` (in seconds since 1970)
  has passed, or when there is no such Lease. Then run `revoke` at once.
- **After a 3 or an 8 with the outcome `sent`** the same command ends with 0, because the task is sent. That says nothing of the
  membership: what the 3 asked for is still to be done.
- **If the tool itself is killed** there is no revoke, and the reaper takes the membership away once the Lease has run out, about
  half an hour after the start ([relay-operator-reaper.md](relay-operator-reaper.md)). Wait until `status` says
  `0 memberships, 0 sessions`. Then run the same command again, as after an exit code that is not in the table.

`--record` cannot be the file of the task. A clone of this repository that calls the forge's remote `origin` needs the name `gitea`
as well, once: `git remote add gitea "$(git remote get-url origin)"`.

Relay records the opening and the message in Activity, under the automation's name. Docker keeps no log of the container.

**Revoking an unused agent (bus) key.** This is the console's Revoke (`DELETE /api/agent-keys/:id`,
admin only). It closes the key's session and keeps its identity for history. Revoking removes
authority and grants none, so it is safe for a just-in-time identity: nothing depends on this
identity's membership afterwards. Each step is one `call`, so each gets its own grant and revoke:

```bash
# 1. Find the full id. The list never carries a token or its hash, and --match filters on id, name,
#    principal or host.
python scripts/relay-operator.py call list-agent-keys --match 7ccc8d7a
# 2. Revoke the key. NAME, and HOST when given, must match the key exactly, and it must not be revoked
#    already. Otherwise nothing is sent.
python scripts/relay-operator.py call revoke-agent-key <key-uuid> --expect-name "<exact name>" [--expect-host <host>]
```

`revoke-agent-key` lists the keys, sends the one DELETE, and lists them again. Once the DELETE is
sent, the read-back alone decides the result, whatever the DELETE answered, and the tool always prints the key
before, the DELETE's answer and the key after. Exit 0 means the read-back shows `revoked` with a
`revokedAt`. If the read-back itself fails, the state is UNKNOWN: check it with
`list-agent-keys --match ID`, because a second `revoke-agent-key` would refuse an already revoked key.
Relay's `revokedBy` is user `a2d7daaa-…` (relay-operator). A key used in the last 24 hours is refused
with nothing sent. Ask its owner whether a live session still uses it, then pass
`--allow-recently-used`. A revoked key cannot be restored: a still-needed agent asks for a new key
through the device grant.

**Deleting an obsolete Fleet host.** This is Fleet's Delete host (`DELETE /api/connectors/:id` with the
host's `revision`, admin only, `host.delete`, `deleteHost` in Relay's `server/host-decisions.ts`). In one
transaction it deletes the host's agent records, their leases and saved-layout entries, interrupts the
host's sessions, revokes its connector credentials (Router credential bindings included), deletes the row
and tombstones the installation, so it cannot reconnect. Its machine, tmux sessions and storage are not
touched, and Activity history is kept. It cannot be undone: a machine that is still needed connects again
as a new host and needs a new approval. Like a key revoke it removes authority and grants none, so nothing
depends on this identity's membership afterwards.

**Establish obsolescence first; the tool cannot.** Delete a host only when it is clearly orphaned or
superseded: its machine, VM, container or cluster agent no longer exists (for a Relay environment's host:
its environment is destroyed, or failed with its provider absent, and its worker is removed or has no live
environment), or it is a stale duplicate of a newer live host.
Record that evidence and have the removal list reviewed (Codex) before the first deletion. The tool's
guards are a backstop that refuses anything live, and anything recent unless an owner decision covers it
(below); they do not prove a host is obsolete.

```bash
# 1. Read the host. The list carries the hub's host fields (id, name, access_state, online, lifecycle_owner,
#    revision, created_at, last_seen, requested_at, decided_at, ...), a few scalar metadata fields (version,
#    platform, scope, provider, installationId, environmentId, workerId) and each agent's id, name, status,
#    worker_name and updated_at. --match keeps hosts whose id, name, environment name, metadata workerId or
#    environmentId, or an agent's worker_name contains TEXT.
python scripts/relay-operator.py call list-hosts --match relay-stopwatch
# 2. Delete it, pinned to what you reviewed: the exact name, revision and last_seen (null for a host that was
#    never seen). Nothing is sent unless every guard passes.
python scripts/relay-operator.py call delete-host <host-uuid> --expect-name "<exact name>" \
  --expect-revision <N> --expect-last-seen <last_seen as printed, or null>
```

`delete-host` reads the agents and hosts first. A malformed row in either list refuses everything, on every
read including the read-back: not an object, no unique lowercase UUID id, a host row without the hub's shape
(text `name`, `access_state` and `created_at`, integer `revision`, boolean `online`, the `last_seen`,
`requested_at`, `decided_at`, `lifecycle_owner` and `metadata` fields), an agent without a UUID
`connector_id`, a text `status`, or its `worker_name` (text or null) and `updated_at` fields. It then refuses,
sending nothing, when the host:

- is one of the four dev-worker connectors (`DEV_WORKER_HOSTS`; dev-worker-1's is also the canary holder's
  host), or, under any id, is named `dev-worker...` or carries an agent whose `worker_name` is (`DEV_WORKER_NAME`:
  a dev-worker that enrolled again), whatever else is passed;
- without `--owner-decision`: is a host of the owner's researcher agents (`RESEARCHER_HOSTS`), names a
  `PROTECTED_WORKERS` worker in `metadata.workerId` (compared in lower case), or has an agent whose
  `worker_name` starts with `researcher`;
- has no `metadata`, a `metadata.workerId` that is not a UUID, a `lifecycle_owner` other than `external`
  or `relay-environment`, or is a Relay environment's host without a `metadata.workerId`;
- does not carry exactly the reviewed name, revision and `last_seen` (a missing `last_seen` field refuses;
  `null` matches only `--expect-last-seen null`);
- is not reported `online: false` by the hub, or any agent on it is not `offline`;
- is a live `pending` request (only `approved`, `blocked` or `expired` hosts are deleted);
- shows activity in the last 7 days: its `last_seen` (or, never seen, `created_at`), a `requested_at` or
  `decided_at`, or any agent's `updated_at`. Each must be ISO 8601 text with a zone, or the tool refuses.
  Only `--owner-decision` changes this: `2026-12-20-fleet-cleanup` only for a host that provably cannot come
  back, `2026-12-20-owner-remove-all-but-dev-workers` for any host (below);
- is named by a launch profile revision (any), a Router credential binding not yet `revoked`, a Router
  credential consumer that is not `released` or `blocked` (a consumer state outside the hub's three refuses
  anywhere in the list), a holder session not `closed`, or a holder observation (`/api/agent-profiles`,
  `/api/router-credentials`, `/api/agent-sessions`, `/api/connectors/:id/holder-observation`). Each list is
  validated whole: a malformed row (no UUID host reference where the schema requires one, no state), an
  unreadable list, or a full page (200 profiles, 500 bindings, 1000 consumers, 100 holder sessions) refuses
  too.

**`--owner-decision KEY`.** `KEY` must be an entry of `OWNER_DECISIONS` in `relay-admin-call.py`: today
`2026-12-20-fleet-cleanup` (the owner's decision that the researcher agents and every blocked, offline host
of an ended worker are obsolete, verify-7a-20261216 included) and `2026-12-20-owner-remove-all-but-dev-workers`
(`anyActivity`, below). Either lifts the researcher refusal (never the
dev-worker one). Under `2026-12-20-fleet-cleanup`, a host with activity in the last 7 days may then go only when the hub reports it
`revoked: true` and `access_state: blocked` (it cannot reconnect), offline with every agent `offline`, and:

- for a Relay environment's host: `GET /api/workers/<metadata.workerId>` (Relay's worker view, removed
  workers included) is that worker in that installation; the worker is removed (`removedAt` a positive
  millisecond time, phase `removed`, `removed-retained` or `cleanup-pending`), or not removed with no live
  environment (phase `no-environment` and its current environment, if any, ended: a researcher whose
  environment was destroyed); the host's own `metadata.environmentId` is listed once under it, `destroyed`
  or `failed` with its provider `absent`, with no operation unsettled on it; and no agent on the host names
  another worker. A stopped environment (a stop that succeeded, its storage retained) is refused whatever its
  provider reports, although Relay's cluster view calls such a worker `deleted`, unless the decision carries
  `stoppedWhenRemoved` (2026-12-20-fleet-cleanup does: the operator's exception of 15:20Z) and the worker is
  removed: then `stopped` with its provider `stopped` or `absent` counts as ended. The host deletion leaves
  that storage alone; list it as a follow-up. A malformed, contradictory or foreign worker view refuses;
- for a host outside Relay environments, which has no worker to read: the decision names it by id and exact
  name (`externalHosts`), and no agent record remains on it.

A decision with `anyActivity` (`2026-12-20-owner-remove-all-but-dev-workers`, the owner's order of about
15:23Z: "remove everything excepting the dev workers") drops the 7-day rule and the ended-environment evidence
altogether, and the revoked-and-blocked requirement with them: an `approved`, recently seen host that is
offline goes too. What remains: the dev-worker protection (by id and by name), the pins, the offline host and
agents, the access-state check (`approved`, `blocked` or `expired`; a `pending` request refuses), the
dependency checks, the re-read and the other-hosts diff. The reconnect race below then reaches recently active
approved hosts: list only hosts whose machines are known gone, and check the batch list for any that is
`approved` against a fresh `list-hosts` (each batch record also keeps the host's `access_state`, `revoked`
and `online` as read before its deletion; the record is written after the deletion, so it is audit evidence, not a substitute for that check).

The worker view is read after the dependency lists, and the host and its agents (every host field the guards
use, the whole metadata, each agent's id, status, worker and update time) must be identical in the first and
the last read, so the evidence is about the host that is deleted. Whether the host is recent is judged once,
at the first read; a host that turns recent by the last read (a clock change) refuses. Every other guard is
unchanged.

The agents and hosts are then read again (hosts last) and every row guard runs once more. If any other host
appeared or disappeared during the checks, it refuses too.

It then sends the one DELETE and lists the hosts again. Exit 0 means the host is gone and every other host
id is still listed. A read-back that also shows other hosts added or missing exits 2 even though the host is
gone: stop and look before the next deletion. If the read-back fails or is malformed, the state is UNKNOWN;
check it with `list-hosts --match ID`, because a second `delete-host` refuses a host that is gone. The
DELETE's answer is printed reduced to `ok`, `error`, `code`, `message` and `statusCode`.

**A remaining race.** Relay has no conditional delete: it pins the revision, but a heartbeat updates
`last_seen` without changing the revision. Because the hosts are read again right before the DELETE, a host
that called in during the checks is refused. A host that reconnects in the moment between that last read and
the DELETE would still be deleted. The guards confine this to a host that has not called in for 7 days and
whose `last_seen` is still the reviewed value at that read. A blocked or revoked host cannot reconnect at
all, so the race only concerns an `approved` host; for one, confirm that its machine is gone. For a recent
Relay environment's host under an owner decision, the worker view is read before that last read, so a worker
or environment that changed in between would go unseen; only a conditional delete on Relay's side could close
that. Under `2026-12-20-fleet-cleanup` the guards confine it to a host that is revoked and blocked, whose own
environment had ended, and whose host row and agents did not change across the checks; under `anyActivity`
nothing confines it beyond the offline reads and the unchanged host row and agents.

**Batch mode.** For a reviewed list, `batch-delete-hosts` runs one `call delete-host` per item, in order:

```bash
# LIST: {"ownerDecision": "<an OWNER_DECISIONS key>" | null,
#        "items": [{"id": "<uuid>", "name": "<exact>", "revision": N, "lastSeen": "<as printed>" | null}, ...]}
python scripts/relay-operator.py batch-delete-hosts --list LIST --list-sha256 <sha256 of LIST as reviewed> \
  --out <a NEW file>
```

The list must hash to the reviewed sha256 and be exactly that shape (unique lowercase UUID ids, text names,
positive revisions), or nothing runs. Each item is its own operator call (grant, the guarded delete-host,
read-back, revoke and logout), and its outcome is appended to `--out` (which must not exist yet) as one JSON
line and synced before the next item starts. The batch goes on only after the one expected answer: exit 0;
the report's `before` carries the listed id, name, revision and last_seen (each present, of the same type);
the DELETE answered 200 with exactly `{"ok": true}` (`deleteOk`, judged on the whole answer); and the
read-back shows the host gone and the other hosts' ids unchanged within that call. Anything else (a refusal,
an error or timeout, an unknown read-back, an unconfirmed Lease release, an interrupt, even one deferred while
a call cleaned up) ends the run there. A call that raises is recorded too. Outside a call, a signal is held
until the current record is synced, then the batch stops (exit 130, or 3 when that call ended with 3). The list is checked whole first (sha256,
shape, repeated keys, a known decision, real calendar times). Run `relay-operator.py status` (0 memberships,
0 sessions) afterwards.

**A second race: new dependencies.** Relay's admin deletion does not run the owner-path dependency checks
(`requireOwnerMayDelete`). A launch profile, Router binding or holder session created for the host after the
tool read that list does not change the host's revision, and the deletion would revoke or interrupt it. Run
cleanups when nobody is provisioning, approving or launching on the hosts concerned. A host that is
obsolete has no such activity by definition; if any appears, stop.

Do not use `relay-e2e-admin` in a validation window for this. That identity's allowlist and its close
are scoped to the window's test installation and the agents it added, and holding the window would
block acceptance runs.

**Removing an ended cluster agent (Relay #1003, 2026-12-23).** `remove-cluster-agent WORKER --expect-name
NAME --installation ID --owner-decision KEY` is the console's Remove (Fleet, the cluster's Details, Agents,
Remove) for an agent whose Pod is already gone. `relay-e2e-window.py remove` refuses these agents by design:
it removes only agents `relay-e2e-admin` added.
- **Only named agents.** `KEY` is a `REMOVE_DECISIONS` entry in `relay-admin-call.py`, and it names its agents by
  worker id with the exact name and installation. Nothing else is removable, and never a dev-worker name.
  The entry `2026-12-23-relay-1003-ended-researchers` names the six researcher agents the owner approved removing
  on 2026-12-23.
- **Only the Remove-only entry.** It refuses, sending nothing, unless both reads below pass. A missing or
  malformed field refuses, and a refusal prints what the list showed.
  - **The cluster's agent list:** exactly one row has the worker id, with that name, state `deleted`,
    `removed: false`, `holdsStorage: false`, no pending operation and `leaseExpiresAt` null or at least a minute
    past (a positive integer).
  - **The worker view** (`GET /api/workers/WORKER`): that worker on that installation, not removed, phase
    `no-environment`, `latestLeaseExpiresAt` null or at least a minute past, and every linked environment with a UUID
    id, a boolean `current`, no operation unsettled, and no storage held unless it is destroyed. The list row's
    current environment must be listed exactly once, marked current and destroyed, and be the only one marked
    current. Remove looks at every linked environment that is not destroyed and holds storage: it destroys it, or
    refuses the Remove when the environment is retained. The list's `holdsStorage` covers only the current one.
  - **Lease times are integers** (epoch milliseconds, `ms()` in Relay). A first run that refuses every agent on a
    lease's shape means the hub serializes it differently: stop and look, do not loosen the check.
- **One Remove, read back.** It sends one `POST /api/clusters/agents/WORKER/remove {operationId}` and lists the
  agents again. Exit 0 only when the worker's one row reads `removed: true`. No row, two rows or a non-boolean
  `removed` is UNKNOWN (exit 2). The operation id is derived from the decision and the worker. An agent that already
  reads removed is reported and nothing is sent. A Remove that failed in its own transaction does not use the id up:
  Relay writes the Remove's receipt (`worker_operations`) in that transaction, and the `cluster_agent_operations` row
  binds only the worker and the action. A final cutoff does use it up: `claimOperation` returns it even once settled.
- **Why the outcome is known at once.** Relay (v0.28.0, `clusterAgentAction`) runs this Remove inside the request
  unless `claimOperation` sets a final cutoff. That cutoff needs a live lease, and `deleted` does not rule one out
  (`agentState` decides it before the lease), so the op requires the leases expired. With a cutoff, the Remove is
  deferred: the settlement sweep can complete it later as a `cluster-end-job` on behalf of the caller, which needs no
  admin role (`service.ts`). So revoking the identity does not cancel a deferred Remove. (The sweep settles without
  acting when the agent's current environment changed or another removal won.)
- **Anything but a confirmed removal: stop.** No answer proves that nothing is pending, a 4xx included:
  `claimOperation` commits the cutoff in its own transaction, and `recorded`'s `operation_conflict` or the
  role re-check can still answer 4xx after it. So whatever the hub answered (accepted, no answer, a 4xx or a 5xx,
  whose status and code the message shows), when the read-back fails or does not show the agent removed, the
  Remove may still be running or deferred. Do not rerun yet and do not treat the agent as kept. Re-read the
  inventory and `cluster_agent_operations` (the worker's row, `final_cutoff`, `final_settled_at`) first:
  - **no row for this operation, or one without a `final_cutoff`:** a rerun re-attempts the same Remove;
  - **an unsettled `final_cutoff`:** wait for the sweep, and read again;
  - **a settled `final_cutoff` and the agent still open:** the sweep settled without removing it. A rerun under the
    same decision only replays that deferral, every time, so stop and add a new decision key for the agent.

  The agent list does not show a deferral as pending (`end_requested` is not in `pendingOperationIds`), so a rerun
  cannot tell these apart by itself. A replay sends no second Remove, but it does cancel the worker's start jobs
  again (`cancelJobs`).
- **The database decides.** Before each agent, re-run the #1003 inventory (read-only). The agent's row must still
  read `record = open`, `console_state = deleted`, `ended = t`, `storage_envs = 0`, `holds_storage = f` and an
  empty `blocker`. The op cannot see another actor's pending final Remove (`final_remove_pending`), but the
  inventory can. After the last one, all of them must read `record = removed`.

**Retiring a parked holder, and its canary credentials.** These OPs serve the retirement of
dev-worker-1's canary holder (owner decision 2026-12-19). The full procedure lives with the operator.
Retiring the observation needs Relay v0.25.5 or later.

- **`get-holder-observation CONNECTOR`** prints `{status, body: {observation}}`. The hub always sends
  the `observation` key; a reply without it fails instead of reading as "absent".
- **`retire-holder-observation CONNECTOR --holder ID --journal ID|null --observed-at TEXT --reason TEXT
  --operation-id ID`**
  - If an observation is present and differs from the holder, journal or exact microsecond `observedAt`
    text that `get-holder-observation` printed, it refuses and sends nothing.
  - Otherwise it sends the retire. The hub re-checks every guard under its locks and writes the
    `holder.observation.retired` audit receipt.
  - It exits 0 only when the reply carries `observation: null` with this `operationId` AND a read-back
    finds no observation.
  - **Mint the operation id once and reuse it on any retry.** After a lost response the hub replays the
    committed receipt (`replayed: true`). The same id with another payload is refused.
- **`revoke-launch-profile ID REVISION --expect-name NAME`** requires that revision to exist, carry
  the name and be enabled. It then revokes it (`enabled=false`; pending launches withdrawn) and reads it
  back.
- **`revoke-router-binding ID --expect-name NAME --expect-route ROUTE --expect-revision N [--expect-host
  ID] [--operation-id ID]`**
  - It requires the binding's routes to be exactly `[ROUTE]`, plus the name, revision and host, and the
    binding not already revoking.
  - It then sends the revoke and reads back `revocation_pending` or `revoked` with `enabled=false`.
  - The Router-side cleanup settles later. The procedure checks every credential of the binding until
    it is acknowledged with no cleanup pending.

Every one of these prints the state before, the reply and the read-back. A missing or null field in
the hub's data refuses before sending (fail closed). A 4xx is a definite refusal: re-read, and mint a NEW
operation id if the payload must change. No reply, a 5xx or a failed read-back means the outcome is
unknown: rerun the retire with the SAME id, or rerun a revoke with `--verify-only`, which sends nothing
and exits 0 only when the read shows it revoked. A revoke cannot be undone: a new binding or profile
revision needs fresh owner approval.

**Audit.** Keycloak records `LOGIN`, `CODE_TO_TOKEN` and errors for the account (realm events,
90 days: `kc get events -r relay -q user=72e99c0a-fce0-42f1-8e2a-af1363b5aa4f`). Relay's logout does not
end the Keycloak SSO session, so the cleanup ends it with an admin logout of the user
(`users/<id>/logout`); that is an admin action, not a user `LOGOUT` event. Relay's own events name
user `a2d7daaa-…` (for example `enrollment-reissued`).

**Operations.**
- `python scripts/relay-operator.py status`: Relay membership/session counts (expect 0/0) and the
  Keycloak user state.
- `revoke`: delete its membership and sessions and end its Keycloak SSO sessions again (idempotent).
  Use it after any interrupted `call`, or whenever `call` exits 3 or 5.
- `provision --rotate`: a new random password, set in Keycloak and OpenBao, verified by a sha256 prefix.
  Never retry a failed login: the realm has brute-force protection, so repeated failures lock the account.
- **Retire it:** `revoke`, then `kc update users/72e99c0a-… -r relay -s enabled=false` (or delete it),
  then `bao kv metadata delete -mount=af relay/operator-oidc`.

### `session`: one bounded authenticated run (automated Pi canary phase A, 2026-11-27)

`call` logs in and out per call, so it cannot hold a Relay control lease, which binds `actor.userId` AND the
login session. The automated phase A (the inference session's `owner-phase-a-automation.cjs`) needs ONE session for
its whole run. `session` provides exactly that, and nothing general-purpose
(plan: `plans/2026-11-27-relay-operator-session-plan.md`):

```bash
python scripts/relay-operator.py session --manifest-ref <FULL_COMMIT>:<path/to/manifest.json> \
  --bundle <dir> --runner-minutes <1-45> --evidence-dir <NEW dir>
```

- **The bundle.** The manifest (`{version: 1, image: name@sha256:…, entrypoint: [...], files: {relpath: sha256}}`)
  is read from a commit on `gitea/main`, so only reviewed code runs. The bundle is copied into a private directory,
  refusing symlinks, special files and files outside the manifest, and the COPIED bytes are hashed.
- **The proxy** (`scripts/relay-session-proxy.py`, stdlib, pinned python image, hardened container) logs in once,
  keeps the cookie in memory and serves a fixed allowlist on a Unix socket. Scope is pinned in its source: the two
  canary bindings, profiles `1d9a7d6e` / `f25c187b` at revision 1 and their workspaces, the read-only predecessor
  session and permission. Each request is rebuilt from validated fields (Relay v0.14.1 schemas); client headers are
  never forwarded.
  - Allowed: binding rotation (at most once per binding), launch, control lease, `prompt` / `set-config`
    (`thought_level` low or high) / `cancel` / `close` commands, permission decisions (Relay's `outcome` union, once
    per permission), native recovery and resume (never with `acknowledgeUnknownToolEffects`), and the reads.
  - Not allowed: binding revoke, profile or grant approvals, `set-mode`, `native-command`, question replies.
  - Dynamic IDs are learned only from this run's own responses. A launch must be this run's operation, by this
    actor, created after login, matching the dispatched intent (a resume also keeps the source's profile, revision
    and cwd). A lost POST response is reconciled read-only through the inventory, never resent. Operation IDs that
    existed at login are refused, and once-only routes reserve the operation and the binding or permission
    atomically.
  - **Two sockets.** `proxy.sock` serves every allowed call except the control lease. `control.sock` serves ONLY
    control-lease acquire, renew and release, and each socket refuses the other's routes. Each has its own reader
    pool (24 and 4) with an absolute 5 s request deadline, then its own handler slots (6 and 2), so nothing on the
    general socket can starve renewal.
  - Bounds:
    - one deadline thread for every request and upstream call;
    - a listen backlog of 64;
    - DNS resolved off the request path;
    - connect, TLS, send and the whole response under one absolute deadline, capped by the phase's own deadline,
      with nothing sent once it has expired;
    - prompts of at most 16 KiB of UTF-8 (the server's own byte limit).

    The evidence logs fixed reason codes and route shapes from a fixed vocabulary only, never a raw target, query
    value, client key or client-chosen path word.
- **The Runner** runs with `--network none` and is hardened. It shares only the proxy's two sockets
  (`RELAY_SESSION_SOCKET` and `RELAY_SESSION_CONTROL_SOCKET`). Its durable store is a named volume
  `relay-state-<run>` (`AUTOMATION_DIR`), kept after the run and exported to `state.tar`.
- **Deadlines.** `RUNNER_DEADLINE`, then `CLEANUP_DEADLINE` (10 min later).
  - After the runner deadline the Runner gets SIGTERM. The proxy then passes only cleanup-shaped calls: reads,
    renewal of an existing lease and its release, `cancel` / `close`, and cancelled permission decisions.
  - At the cleanup deadline the proxy refuses everything, logs out (`/api/auth/me` must answer 401) and exits.
  - A dispatched mutation that was interrupted is logged `uncertain`, with its operationId.
- **The Lease** `relay-operator-jit` (namespace `relay`) serializes `session`, `call` and the reaper.
  - It is taken by create, or by a `resourceVersion`-conditioned replace when expired. Orphan authority is cleared
    before every grant.
  - Destructive cleanup (the revoke, the account-wide Keycloak logout, the release) runs ONLY after the run
    positively re-confirms ownership: a `resourceVersion`-conditioned extension of its own Lease, or a conditional
    takeover of an absent or expired one. If a successor holds a live Lease, or ownership cannot be established (an
    API error), the run does NOT revoke and exits 7. The reaper then clears the identity, or run
    `relay-operator.py revoke` by hand once the Lease is free. `call` follows the same rule.
- **Cleanup stages**, each bounded and independent: drain the logs, stop the proxy (logout), remove the containers and
  the socket volume, export the state, revoke plus readback `0 memberships, 0 sessions`, Keycloak logout, release the
  Lease.
- **Exit codes** (precedence order): 3 revoke not confirmed, 4 proxy logout, 5 Keycloak, 6 evidence capture, 7 Lease,
  8 Runner or deadline, 2 refused before any authority.
- **Evidence** (`--evidence-dir`): `run.json` (manifest commit, image, file hashes, deadlines), `proxy.jsonl`
  (one line per call: route, IDs, operationId, status; never bodies or cookies), `runner.jsonl` (the library's
  snapshots and report), `state.tar` and `result.json`.

**Router credential rotation is safe to run under this identity, with a qualification** (Relay v0.14.1). `rotate()`
records the actor only in the `router_credential_operations` journal, and later reconciliation and revocation do not
recheck its membership. But `issue()` re-enters an admin check after recording intent and swallows failures, so a 202
does not prove issuance: the Runner must read the new credential back to a terminal state before the session ends.

**Live read-only smoke** (after merge, before any real run): `--manifest-ref <main commit>:scripts/relay-session-smoke/manifest.json
--bundle scripts/relay-session-smoke/bundle --runner-minutes 2`. Expect `{"smoke": "pass"}` in `runner.jsonl`
(profiles and credentials 200; local refusals for `/api/auth/me` and an unlearned session; the predecessor's control route
refused on the control socket with reason `predecessor-read-only` and on the general socket with `use-the-control-socket`;
no network from the Runner), then rc 0 and `status` 0/0.

**Gates before a real phase A run:**
- this change and the reaper are deployed, and the reaper has been checked once;
- the inference session's adapter and its manifest are merged and pinned to the deployed hub source;
- the observer (`collectCheckpoint`) is merged;
- the predecessor command-receipt export is accepted by the inference session;
- the original browser report has been recovered byte-exact.

#### The phase A observer (automated phase A)

Plan: `plans/2026-11-27-relay-phase-a-observer-plan.md`. A `session` whose manifest has an `observer` block
(`{files, config, predecessorSha256}`) also needs `--predecessor-report FILE`, the preserved original report. Before
any import, the broker checks every observer file and the report against the manifest's hashes.

**How it works:**
- **Host collectors.** The observer's collectors run in the broker process, with the operator's own host credentials:
  `kubectl --context admin@ai` (Router pod reads, read-only `psql`) and `ssh c4@192.168.0.8` (pinned host key). Remote
  scripts and SQL are piped over stdin from the verified bytes.
- **Runner side.** The Runner holds no credentials. It reaches the observer only through
  `relay-observer-gate-<run>`, a `--network none --log-driver none` sidecar serving
  `/run/relay-session/observer.sock`. The gate frames one request per connection on its stdout. A cancel is
  terminal.
- **Files** (`scripts/`):
  - `relay_phase_a_observer.py`: protocol, threads, transition table, evidence;
  - `relay_phase_a_collectors.py`: the collectors and the C8 policy;
  - `relay_phase_a_host.py`: ledger, pre-run, C4 and the probe;
  - `relay-observer-gate.py`;
  - `relay-phase-a/`: the client, the entry, `remote/`, `sql/`, `observer-config.json` and `known_hosts`.

**What it changes on dev-worker-1.** These are the observer's only mutations:
1. **Pre-run** (after the Lease, before any Relay authority): verify the pinned handoff receipt, the units and a
   journal that ends paused, then start **only** `relay-holder.service`. If the holder comes up unpaused, it is stopped
   at once.
2. **C4:** resume admission, then enable both units and start reconciliation. Each step is inside the C3 window and
   re-checks the Lease first.

Revoking the JIT session does **not** undo the resume. Afterwards the holder and reconciliation stay running and
enabled, and the renewed credentials stay live.

**The handoff ledger.** It lives at `%LOCALAPPDATA%\relay-operator\handoff-ledger\<preparationId>.jsonl`, outside any
run directory. Every mutation writes an intent record first and a receipt record after. Each record carries a
checksum.
- **Any existing record makes the next observer run refuse (rc 2). There is no automatic re-entry.**
- **Recovery:** classify the previous attempt read-only, using its receipts, `observer-probe` and the holder journal
  (`journal.jsonl` names the operationId of every admission change). Then move the ledger aside, by hand, with the
  classification recorded beside it.

**Exit code 9** means an observer internal fault: gate or thread death, a protocol violation, or a pre-run failure.
Its cause is in `result.json` and `observer.jsonl`. A failed evidence check is a phase A outcome, not code 9: the
Runner stops, and the broker returns 8.

**Read-only probe:** `python scripts/relay-operator.py observer-probe`. It needs no session, no Lease and no holder
start. It checks every source with its latency: hub deployment, the Router pod and capture config, the trajectory
envelopes, the marker baselines, the routes, the clock bounds, every SQL shape, the pre-run facts, the native
transcript format and the predecessor staging. The 2026-11-27 run: 22/22 checks passed, each call 0.2–1.3 s. A check passes only when its result establishes the fact.

The predecessor/C9/C10/C11 source readers are implemented in [bounded observer support](relay-phase-a-observer-support.md). Their source tuple, independent pins and deployment qualification remain required; this does not activate a live run.

**Open gates** (the collectors answer `unsupported`, and the run stops there):
- **The phase A bundle manifest:** it needs #2060 on main.
