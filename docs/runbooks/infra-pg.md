# infra-pg — the shared CNPG Postgres (gitea, authelia, litellm, grafana, open-webui, keycloak, router_auth)

Manifests: `kubernetes/apps/databases/` (Flux Kustomization `databases`). The Cluster is
`infra-pg` (2 instances, 20 Gi shared data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`).
Context: `kubectl --context admin@ai -n databases`.

## The 30-second health check (after ANY drain, failover, or replica alert)

Readiness is a pod probe; a standby with no walreceiver is 1/1 Ready and "healthy" forever. Ask
Postgres, on the PRIMARY (`kubectl get cluster infra-pg -o jsonpath='{.status.currentPrimary}'`):

```sql
select slot_name, active, wal_status, safe_wal_size from pg_replication_slots;  -- want active=t, reserved
select application_name, state, replay_lag from pg_stat_replication;             -- one streaming row per replica
```

`wal_status=lost` (or an empty `pg_stat_replication`) = the replica is dead, whatever k8s says.
There is no WAL archive (#595), so a lost slot is permanent: the instance must be re-cloned.

## Re-clone a dead standby (by hand)

Delete the instance's PVC(s) and pod — NOT `kubectl cnpg destroy --keep-pvc` (that keeps the stale
data directory and re-creates the same dead standby). CNPG then joins a NEW instance number:

```sh
kubectl -n databases delete pvc infra-pg-N infra-pg-N-wal --ignore-not-found --wait=false
kubectl -n databases delete pod infra-pg-N --wait=false
kubectl -n databases get cluster infra-pg -w        # "Creating a new replica" -> healthy, ~10 min for 12 GB
```

`qnap-iscsi` reclaims with `Retain`: the old PV stays `Released` and its zvol/LUN stays on the NAS.
Remove both through Trident (a bare `kubectl delete pv` would orphan the LUN — the #880 pile):

```sh
kubectl -n databases get pvc                                   # confirm the claim is gone
kubectl get pv | grep Released                                  # the old instance's PV name(s)
kubectl -n trident exec deploy/trident-controller -c trident-main -- tridentctl -n trident delete volume <pv-name>
kubectl delete pv <pv-name>                                     # only if Trident left it behind
```

## Automatic re-clone — CronJob `cnpg-lost-slot-reclone` (2026-09-28, ailab#923)

`cnpg-lost-slot-reclone.yaml` + `cnpg-lost-slot-reclone.sh` + `cnpg-lost-slot-reclone-probe.sh` (tests:
`python scripts/tests/cnpg-lost-slot-reclone-mock.py`). Every 5 min an init container probes the
primary through `infra-pg-rw` as the LOGIN-only managed role `slotwatch`; the main container acts only
on a physical, inactive, `lost` slot that maps to a replica of an allowlisted cluster (`CLUSTERS`),
never on the primary, never during a transition, at most once per `MIN_INTERVAL_SECONDS` (6 h).

**A primary that cannot be reached is not always a fault.** infra-pg runs `primaryUpdateMethod:
restart`, so a rolling update restarts the primary in place, with no switchover, and `infra-pg-rw` has no
endpoint until it is back. On 2026-10-09, during the operator upgrades, that happened six times, for 1.5
to 3 minutes each; three probes landed in those windows, and each failed Job held `KubeJobFailed` for
two days. The probe now makes up to `PROBE_ATTEMPTS` connection attempts, `PROBE_RETRY_SECONDS` apart,
then hands off instead of failing. The main container excuses it (exit 0) only during a bounded CNPG
transition:
- the phase is in `transient_phase()` (upgrade, in-place restart, switchover, failover, applying
  configuration, ...) and the Cluster has been unhealthy for at most `HANDOFF_TRANSIENT_MAX_SECONDS`
  (30 min); CNPG logged `Cluster has become unhealthy` / `... healthy` around each 10-09 window;
- or the Cluster became Ready less than `HANDOFF_HEALTHY_GRACE_SECONDS` (120 s) ago.
Everything else exits 1 and pages, including a stuck or terminal phase such as `Waiting for user action`,
an unhealthy spell longer than 30 min, and an overdue re-clone marker.
`could not connect to the primary in 3 attempt(s)` followed by `not acting` means a failure was excused
because of the Cluster's state: check the phase and the `psql: error:` line above it. Exit 2 also covers
authentication, pg_hba and TLS refusals, so a rotated `slotwatch` secret looks the same and is excused
while a transition lasts; the next run outside one pages. Followed by `failing`, it is the case to look
at.

Protocol on the Cluster's annotations:

| annotation | meaning |
|---|---|
| `ailab.io/reclone-in-progress=<utc>/<inst>` | written BEFORE the delete; while present the job only observes |
| `ailab.io/last-reclone=<utc>/<inst>` | stamped when a later execution verified the replacement (instances complete, old instance gone, no lost slot, all physical slots active); the marker is removed at the same time |

A marker unverified after `STUCK_AFTER_SECONDS` (45 min) makes every execution exit 1 — `KubeJobFailed`
is the page. Look at the join job / new pod, fix, then clear the marker yourself:
`kubectl -n databases annotate cluster infra-pg ailab.io/reclone-in-progress-`.

- Dry run (the merged default): `DRY_RUN=true` in the CronJob logs the decision only. Flip it in git
  only after run-retention has run safely — it must not hide a bad deletion rate.
- Drill (done 2026-09-28, repeatable): `scripts/tests/fixtures/cnpg-reclone-drill.yaml` (disposable
  2-instance cluster on local-path, 64 MB slot budget) + `cnpg-reclone-drill-isolate.yaml` (the break)
  + `build-reclone-drill-job.py` (a throwaway Job wired to the drill cluster's own credentials, CA and a
  Role scoped to it — the real CronJob is never modified). The full order is in the fixture header.
- Stop: `kubectl -n databases patch cronjob cnpg-lost-slot-reclone -p '{"spec":{"suspend":true}}'`.
- Manual execution against infra-pg carries its own env: `kubectl -n databases create job
  --from=cronjob/cnpg-lost-slot-reclone reclone-manual-1 --dry-run=client -o yaml`, edit `DRY_RUN`,
  apply. Editing the CronJob never changes an existing Job. Concurrent executions cannot both act: the
  marker is taken with a resourceVersion precondition.

## Why the replica dies: Gitea's Actions history — CronJob `gitea-actions-run-retention`

The gitea database (12 GB on 2026-09-28) commits ~344/s from Actions log streaming and keeps run history
forever; the nightly `cron.cleanup_actions` purge is what pushed the replica past the 1 GB slot budget.
`kubernetes/apps/apps/gitea/actions-run-retention.yaml` + `gitea-actions-run-retention.sh` (tests:
`python scripts/tests/gitea-actions-run-retention-mock.py`) deletes COMPLETED runs older than
`RETENTION_DAYS` (16, deliberately > `LOG/ARTIFACT_RETENTION_DAYS` 14 so Gitea's best-effort file
removal on DELETE has nothing left to orphan), hourly outside 00–02Z, with a global per-execution budget,
a pause between deletions, and a replication gate: any firing `CNPG*`/`PostgresReplica*` alert — or an
unreachable Prometheus — pauses it (exit 2). Identity: the non-admin Gitea user `actions-retention`
(org team with the Actions unit only; `gitea-actions-retention.sops.yaml.example` has the recipe).

- Progress: the last line of each Job's log,
  `retention: deleted=N already_gone=N skipped_revalidation=N candidates_seen=N repos_deferred=… gate=…`.
- Backlog (run on the primary, database `gitea`):
  ```sql
  select count(*) from action_run where status in (1,2,3,4) and stopped < extract(epoch from now())-16*86400;
  ```
  Acceptance = this stays near zero (nothing older than cutoff + 48 h), not a target `total_count`.
- Stop a running execution: `kubectl -n gitea delete job <job>`; stop the schedule:
  `kubectl -n gitea patch cronjob gitea-actions-run-retention -p '{"spec":{"suspend":true}}'`.
- Deleted rows come back as dead tuples that autovacuum reuses in-file; the on-disk size only shrinks
  with a `VACUUM FULL` window — see the next section.
- Rate changes (`MAX_DELETES_PER_RUN`, `DELETE_PAUSE_SECONDS`) go through git, from measured WAL per
  deletion (`pg_current_wal_lsn()` before/after a canary; slot `safe_wal_size` must not dip during it).

## Reclaiming `action_task` TOAST bloat (2026-10-06)

Gitea keeps a task's log-line offsets in `action_task.log_indexes` and REWRITES the whole value on every
runner log flush (~1/s) while the task runs. A job that logs 1M lines carries ~4.6 MB of indexes, so it
leaves GBs of dead TOAST per hour. On 2026-10-06 `action_task` was 20 GB on disk for 1.7 GB of live rows
and drove `CNPGVolumeNearlyFull` (87%). The source was cchifor/platform's e2e/load jobs printing docker
compose's TTY progress display (~98% of their 0.3-1.2M lines). Fixed there with `COMPOSE_ANSI: never` in
the workflow env (platform#2118): compose v2.31, the runners' version, ignores `COMPOSE_PROGRESS`.
Autovacuum makes dead space reusable in-file but never returns it to the volume.

- Check (primary, database `gitea`):
  ```sql
  -- cheap: pg_column_size() of a TOASTed column reads only its toast pointer, so this scans the
  -- ~150 MB heap, never the TOAST. (sum(pg_column_size(t.*)) is exact but detoasts every row: a full
  -- read of the bloated relation, not something to run on a primary that is short of disk.)
  select pg_size_pretty(pg_total_relation_size('action_task')) as on_disk,
         pg_size_pretty(pg_relation_size('action_task') + sum(pg_column_size(log_indexes))::bigint) as live_estimate
    from action_task;
  -- who logs the most (a repeat offender is a log-spam bug in that repo's workflow, fix it there)
  select t.id, r.name, j.name, t.log_length from action_task t join repository r on r.id = t.repo_id
    join action_run_job j on j.id = t.job_id order by t.log_length desc limit 10;
  ```
- Reloptions, set live on 2026-10-06 so autovacuum recycles the churn sooner and unthrottled:
  ```sql
  ALTER TABLE action_task SET (toast.autovacuum_vacuum_scale_factor = 0.02, toast.autovacuum_vacuum_cost_delay = 0);
  ```
  They live in the catalog, not in git: a Gitea migration that recreates `action_task`, or a restore from
  a logical dump, drops them. Check with `select reloptions from pg_class where oid = (select reltoastrelid
  from pg_class where relname = 'action_task');` after either and re-apply.
- Reclaim = `VACUUM FULL action_task` on the PRIMARY. It holds ACCESS EXCLUSIVE on `action_task` for the
  rewrite (runner log/state calls block, then retry), writes a new copy about the live size, and as much
  WAL again, which the replica must receive within the 1 GB slot cap. Preconditions: free space ≥ 3x the
  live size on BOTH instances, the replica streaming, no `CNPG*` alert firing.
  ```sql
  SET lock_timeout = '5s';   -- never QUEUE for the lock: a waiting ACCESS EXCLUSIVE blocks every reader behind it
  VACUUM (FULL, VERBOSE) action_task;
  ```
  Deliberately no `statement_timeout`: the rewrite reads and writes the LIVE data (it copies live rows
  and their TOAST, it does not scan the dead space), so its duration follows the live size, not the
  on-disk size. Cancelling it, by a timeout or by `pg_cancel_backend()`, rolls the whole rewrite back
  after holding the lock that long: nothing is reclaimed, and the run must be repeated from the start.
  Watch `select pg_wal_lsn_diff(sent_lsn, flush_lsn) from pg_stat_replication` and the slot's
  `safe_wal_size` while it runs. A `lock_timeout` failure is harmless — retry in a quieter minute.

## Gitea credential inventory (2026-10-07, auth-hardening plan B5)

`monitoring/gitea-credential-rules.yaml` alerts on counts and ages of Gitea's standing credentials
(tokens, OAuth2 grants, site admins) that the CNPG exporter reads from two VIEWS in the `gitea`
database (schema `credential_inventory`), through the custom-queries ConfigMap
`infra-pg-gitea-credential-queries` (`apps/databases/`). Series: `cnpg_gitea_credentials_*` per `owner`,
and `cnpg_gitea_site_admins_total`. Counts and ages only, never a token hash, name or id.

- **Why views, not tables:** the exporter runs custom queries as the predefined role `pg_monitor`
  (`SET ROLE pg_monitor` on its postgres connection), which has no privilege on Gitea's tables. A direct
  query failed with `permission denied for table user` (SQLSTATE 42501) on 2026-10-07. The views are
  owned by `postgres` (a view reads its tables with its owner's rights), return aggregates only, and
  `pg_monitor` has SELECT on them and on nothing else.
- **Source of truth:** `apps/databases/gitea-credential-inventory.sql`, an operator-run one-shot, idempotent
  (the header has the `kubectl exec ... psql -f -` command; run it on the PRIMARY). The objects live in
  the database, so they replicate and are in the nightly dump: a failover or restore needs no re-run.
- **The allowlist** (`gitea_admin`'s one documented token, keyed by id, name and scope) is in that file.
  Rotating `flux-ailab-read` gives the token a new id: edit the `VALUES` list and re-run the file in the
  same PR that records the rotation, or `GiteaAdminTokenNotAllowlisted` fires. (`af-ci-scaler-2941` left
  with AgentForge on 2026-10-31: the token was deleted first, then its row.)
- **A Gitea upgrade that fails in a migration** naming `credential_inventory.*` ("cannot alter type of a
  column used by a view"): `DROP SCHEMA credential_inventory CASCADE;`, finish the upgrade, re-run the file.
  Until then `GiteaCredentialInventoryMissing` fires after 30 minutes, which is the intended signal.
- **No series?** `kubectl -n databases logs <primary> -c postgres | grep 'Error collecting user query'`
  names the failing query; `cnpg_collector_last_collection_error` is 1 while any query fails.
- **Worker bots (2026-10-11):** the same file also defines `credential_inventory.worker_credentials` (per `dev-worker-bot` / `dev-worker-<N>-bot`: active, tokens, tokens judged unexpected by name, kinds present, most tokens of one kind; counts only), exported by query `gitea_worker_credentials`, alerted on by `monitoring/gitea-worker-credential-rules.yaml`. Re-run the file after merging a change to it.

## strive-pg (the PLATFORM's cluster, not this one): the harness role and the service roles

`strive-pg` in ns `strive-ailab` is the Strive platform's CNPG cluster. Its Cluster CR belongs to the
platform repo (`deploy/components/cnpg-cluster/`, Flux Kustomization `platform-cnpg`); ailab never
patches it. The database objects ailab does keep there are the harness service's login role and
database (owner runbook step 12 of the platform's 2026-10 modularization program), and four service
login roles for the platform's program-cutover D4 decisions A and B (platform #3563, spec row
`w8-d4-live-blockers`):

| Object | Where it comes from |
|---|---|
| OpenBao `af/strive/pg-harness`, field `password` | created ONCE (48 random hex characters) by Job `openbao-strive-pg-harness-provision` (`security/openbao/strive-pg-harness-provision-job.yaml`), which also owns policy + k8s-auth role `af-app-strive-pg-harness`. Operator-owned after creation. |
| Secret `strive-pg-harness` (key `password`) in `strive-ailab` | ExternalSecret `strive-pg-harness` via SecretStore `strive-pg-harness-store` (`infrastructure/strive-pg-harness/eso.yaml`). |
| Role `harness` (LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION) and database `harness` OWNER harness | Job `strive-pg-harness-bootstrap` (`infrastructure/strive-pg-harness/bootstrap.py`), as the CNPG superuser. Idempotent; reaped after 15 min and re-applied by Flux, so it re-converges about every 25 min. |
| The role's `VALID UNTIL` (now + `HARNESS_VALID_DAYS`, 14 days by default) | The same Job, on every run, before its login probe. The platform's program-cutover D4 login deadline requires an explicit expiry on `harness`: the cutover window must end before it, less a rollback margin. The cutover suspends this Job for the window, so the last expiry it set (about 14 days ahead) has to outlast the window. That is why the unit is days. An expired role is renewed with its password kept. |
| OpenBao `af/strive/pg-keycloak`, `pg-hatchet`, `pg-airlock-owner`, `pg-workflow-owner`, field `password` each | Created ONCE each (48 random hex characters) by the same provision Job, one document per role so each is rotated and versioned alone; the same policy reads all five. Operator-owned after creation. |
| Secrets `strive-pg-keycloak`, `strive-pg-hatchet`, `strive-pg-airlock-owner`, `strive-pg-workflow-owner` (keys `password` and `username`, the exact role name) | ExternalSecrets of the same names, same SecretStore. The bootstrap Job reads `password` (`optional: true`: an absent Secret skips only that role); keycloak's `KC_DB_PASSWORD` will too. The platform's D4 credential class attributes each Secret to its role by `username` first, then a URL's user, then the name `strive-pg-<role>[-dsn]` (`_` written `-`). |
| Secrets `strive-pg-hatchet-dsn`, `strive-pg-airlock-owner-dsn`, `strive-pg-workflow-owner-dsn` (keys `database-url` and `username`) | ExternalSecrets of the same names, from the same documents: `postgresql://hatchet:…@strive-pg-rw…:5432/hatchet?sslmode=require` (preserves the current Hatchet connection's TLS requirement), and `postgresql+asyncpg://<owner>:…@strive-pg-rw…:5432/<airlock\|workflow>` for the admin DSN. Nothing consumes them until the platform switches each service. |
| Roles `keycloak`, `hatchet` (LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION, VALID UNTIL infinity, no memberships) | The same bootstrap Job. Explicit database privileges: the owner's CONNECT, CREATE, TEMPORARY on its own database (`keycloak`, `hatchet`), USAGE, CREATE on its `public` schema; anything else is revoked. |
| Decision B's transition (`OWNERSHIP_PHASE=transition` on the Job): databases `keycloak` and `hatchet`, and every object in them but the extensions, owned by the role of the same name; `app` their only member (INHERIT TRUE, SET TRUE); `ALTER ROLE app IN DATABASE keycloak\|hatchet SET role = keycloak\|hatchet` | The same Job, while keycloak's and hatchet's pods still log in as `app`. Membership first, then the database, then one `ALTER ... OWNER` per object under `lock_timeout` 2 s (a busy one stays with `app` until the next run). The setting is made once nothing in that database is `app`'s; from then on `app`'s new sessions there start as the role. `hatchet`'s extension `btree_gist` stays `app`'s (only `REASSIGN OWNED` could move it, and that would move every database `app` owns). Needs the platform's init Job that no longer hands these databases back to `app` (platform PR 8). PUBLIC keeps CONNECT on `harness`, `keycloak` and `hatchet` in this phase, and gets it back when it lacks it. |
| The end of the transition (`OWNERSHIP_PHASE=final`, after keycloak and hatchet log in as themselves): no members in `keycloak` or `hatchet`, no setting for `app`, and PUBLIC CONNECT revoked on `harness`, `keycloak` and `hatchet` with CONNECT for the owner and `pg_monitor` (which `cnpg_metrics_exporter` and the `dwN_platform_ro` logins inherit) | The same Job, per database and GATED: only once nothing in it is `app`'s and `app` has no session in it; until then it logs "the transition does not end yet (N objects still owned by app, M app sessions connected)" and changes nothing. `harness` has no gate. The harness role's login probe runs in the `harness` database (it needs no CONNECT on `postgres`). Rollback: set the phase back to `transition` (it grants PUBLIC CONNECT, the membership and the setting back); never revert the script. |
| Roles `airlock_owner`, `workflow_owner` (the same, but BYPASSRLS) | The same Job: CONNECT on `airlock` / `workflow` only, and USAGE, CREATE on that database's `public` schema. `workflow_owner` is a member of `workflow_admin` WITH INHERIT TRUE, SET TRUE (migration 0036 hands a function to it, 0045 replaces it); `airlock_owner` holds no membership. Each will own every non-extension object of its database: the platform's `strive-pg-init-databases` Job moves them from `postgres`. The databases stay owned by `app`. |
| Group roles `airlock_admin`, `workflow_admin` (NOLOGIN BYPASSRLS), `workflow_app` (NOLOGIN NOBYPASSRLS); `workflow_admin`'s USAGE, CREATE on `workflow.public` | The same Job, before it creates the owner, and only when absent: on a fresh cluster the owner must be able to migrate from base, and only a superuser can create a BYPASSRLS role. An existing group's attributes stay its migration's. |

Why a Job and not the Cluster's `managed.roles` or a CNPG `Database`: the Cluster is the platform
repo's object (a second Flux owner would fight it), `managed.roles` leaves `app` in
`pending-reconciliation` on this cluster today, and the `Database` CRD needs CNPG >= 1.25 (the
operator is 1.24.1). `kustomization.yaml` in that directory has the long form.

Check it:

```sh
kubectl -n strive-ailab get externalsecret strive-pg-harness          # SecretSynced / Ready=True
kubectl -n strive-ailab logs job/strive-pg-harness-bootstrap         # "role harness ..." / "database harness present, owner harness"
platform psql -d postgres -c "select rolname, rolsuper, rolbypassrls, rolcanlogin, rolvaliduntil from pg_roles where rolname='harness'"   # rolvaliduntil about 14 days ahead
platform psql -d postgres -c "select datname, pg_get_userbyid(datdba) from pg_database where datname='harness'"
# the service roles: attributes, memberships, and their explicit database privileges
platform psql -d postgres -c "select rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolvaliduntil from pg_roles where rolname in ('keycloak','hatchet','airlock_owner','workflow_owner','airlock_admin','workflow_admin','workflow_app') order by 1"
platform psql -d postgres -c "select pg_get_userbyid(m.member) member, pg_get_userbyid(m.roleid) role, m.admin_option, m.inherit_option, m.set_option from pg_auth_members m where m.member in (select oid from pg_roles where rolname in ('keycloak','hatchet','airlock_owner','workflow_owner'))"
platform psql -d postgres -c "select d.datname, pg_get_userbyid(a.grantee), a.privilege_type from pg_database d, aclexplode(d.datacl) a where pg_get_userbyid(a.grantee) in ('keycloak','hatchet','airlock_owner','workflow_owner') order by 1, 2"
# decision B's transition: owners, members, app's per-database setting, and what app still owns
platform psql -d postgres -c "select datname, pg_get_userbyid(datdba) from pg_database where datname in ('keycloak','hatchet')"
platform psql -d postgres -c "select pg_get_userbyid(roleid) role, pg_get_userbyid(member) member, admin_option, inherit_option, set_option from pg_auth_members where roleid in ('keycloak'::regrole, 'hatchet'::regrole)"
platform psql -d postgres -c "select d.datname, s.setconfig from pg_db_role_setting s join pg_database d on d.oid = s.setdatabase where s.setrole = 'app'::regrole"
platform psql -d hatchet -c "select (select count(*) from pg_class where relowner = 'app'::regrole) rels, (select count(*) from pg_proc where proowner = 'app'::regrole) procs, (select count(*) from pg_type where typowner = 'app'::regrole) types"   # 0 0 0 once done; also -d keycloak
kubectl -n strive-ailab logs job/strive-pg-harness-bootstrap | grep -E 'objects moved|busy|start as role|keep their own role|does not end yet|transition ended|PUBLIC CONNECT|WARNING'
# the end of the transition: who may CONNECT to harness, keycloak and hatchet (PUBLIC shows as grantee 0)
platform psql -d postgres -c "select d.datname, a.grantee, pg_get_userbyid(a.grantee) from pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a where d.datname in ('harness','keycloak','hatchet') and a.privilege_type = 'CONNECT' order by 1, 3"
```

Before the provision Job has run, the ExternalSecrets are not Ready and the bootstrap Job logs
"not rendered yet" for each missing Secret and skips that role. Both are harmless: the
`strive-pg-harness` Flux Kustomization is `wait: false`. A service role's database that does not
exist yet (a fresh cluster, before the platform's init Job) logs "database ... absent" and its grants
follow on a later run. A service role's password rotates in the harness's order below, with that
role's document and ExternalSecrets in place of the harness's, and the consuming service restarted
last.

**After changing the provision script or policy.** A ConfigMap-only change does not change the
finished `openbao-strive-pg-harness-provision` Job's pod template. Its force annotation therefore
does not re-run it: automatic convergence waits until its 24-hour TTL reaps it and Flux recreates
it. On 2026-12-11, ailab #2273 left the new ExternalSecrets returning 403 for 35 minutes for this
reason. After such a merge, the operator must confirm the Job has finished, delete it, and reconcile
the `openbao` Kustomization against the merged source:

```sh
kubectl --context admin@ai -n openbao get job openbao-strive-pg-harness-provision
# Only after Complete=True or Failed=True, with no active Pod:
kubectl --context admin@ai -n openbao delete job openbao-strive-pg-harness-provision
flux --context admin@ai -n flux-system reconcile kustomization openbao --with-source
# Flux may take a moment to recreate it; `wait` on a Job that does not exist yet fails at once.
for i in $(seq 1 30); do kubectl --context admin@ai -n openbao get job openbao-strive-pg-harness-provision >/dev/null 2>&1 && break; sleep 5; done
kubectl --context admin@ai -n openbao wait --for=condition=complete job/openbao-strive-pg-harness-provision --timeout=300s
kubectl --context admin@ai -n strive-ailab get externalsecrets
```

`wait` does not stop early when the Job fails, so do not read a timeout as slowness: look for a
`Failed` condition with `kubectl describe job` and read `kubectl logs job/openbao-strive-pg-harness-provision`
(both `-n openbao`). Require the new Job to complete and the affected ExternalSecrets to become Ready before switching
consumers. The bootstrap Job already uses a content-hashed ConfigMap reference to change its pod
template; the provision Job does not. This procedure changes no password by hand.

**Wiring the harness service to it (the owner's H9.1 database step).** The harness's DSN is the
Secret `strive-pg-harness-dsn` (key `database-url` ONLY), rendered by ailab's ExternalSecret of the
same name (`strive-pg-harness/eso.yaml`) from the same OpenBao value as the role password:
`postgres://harness:<password>@strive-pg-rw.strive-ailab.svc.cluster.local:5432/harness`. The
platform's harness chart consumes it as `HARNESS_DATABASE_URL`; the SOPS `harness-secrets` is no
longer the source. Check it: `kubectl --context admin@ai -n strive-ailab get externalsecret
strive-pg-harness strive-pg-harness-dsn` (both `SecretSynced`). The owner may read the Secret;
dev workers cannot. Identity activation (S2S, projected tokens) is in
[`s2s-identity.md`](s2s-identity.md).

**Rotating the password. The order matters** (the bootstrap Job reads the password from its startup
env, `main()` in `bootstrap.py`, so a stale env re-applies the OLD value):

1. `bao kv patch -mount=af strive/pg-harness password=-` (value on stdin). Keep the invariant:
   exactly 48 hex characters (no URL-escaping needed in the DSN).
2. Force-sync BOTH ExternalSecrets and wait for a FRESH successful reconcile of each (compare
   `status.refreshTime` before and after, and `Ready=True`):
   ```sh
   for es in strive-pg-harness strive-pg-harness-dsn; do
     kubectl --context admin@ai -n strive-ailab annotate externalsecret $es force-sync=$(date +%s) --overwrite
   done
   kubectl --context admin@ai -n strive-ailab get externalsecret strive-pg-harness strive-pg-harness-dsn \
     -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.refreshTime}{"\n"}{end}'
   ```
3. Re-run the bootstrap Job (it picks up the new password at startup) and confirm it applied
   ("role harness ..." in its log, and no "not rendered yet"):
   `kubectl --context admin@ai -n strive-ailab delete job strive-pg-harness-bootstrap`. The Job is
   recreated on the next Flux reconcile (up to 10 min), with the new Secret in its env; or trigger it
   now by annotating the `strive-pg-harness` Kustomization with `reconcile.fluxcd.io/requestedAt`
   (a fresh timestamp value):
   ```sh
   kubectl --context admin@ai -n flux-system annotate kustomization strive-pg-harness \
     reconcile.fluxcd.io/requestedAt="$(date +%s)" --overwrite
   # Flux recreates the Job a few seconds to a few minutes later: poll, do not read once (a read
   # straight after the annotate shows NotFound, which is not a failure).
   for i in $(seq 1 60); do
     ts=$(kubectl --context admin@ai -n strive-ailab get job strive-pg-harness-bootstrap \
       -o jsonpath='{.metadata.creationTimestamp}' 2>/dev/null) && [ -n "$ts" ] && break; sleep 10
   done; echo "bootstrap Job created at: ${ts:-not yet - check the Kustomization}"
   ```
   Check that the new Job's `creationTimestamp` is after the sync (the `refreshTime` values from step
   2), not the old Job's, then
   `kubectl --context admin@ai -n strive-ailab logs job/strive-pg-harness-bootstrap`.
4. Restart the harness and wait for `/ready`.

Until step 3 completes the database still holds the old password, and until step 4 the harness
holds an old connection; do not skip either.

**After an OpenBao wipe** the provision Job GENERATES A NEW value and the bootstrap Job writes it into
Postgres, which breaks the running harness's DSN. Put the old value back first. Two places still hold
it, and only one of them is safe:

- the running harness pod's `HARNESS_DATABASE_URL`, which predates the wipe for as long as the pod has
  not restarted (PREFERRED);
- the Secret `strive-pg-harness-dsn` (`database-url`, owner-readable), which is only the old value
  until the next ExternalSecret refresh. Once the provision Job has re-run and the ExternalSecret has
  refreshed, the Secret holds the NEW random password, and "recovering" it would write the wrong value
  back.

The script reads both without echoing, refuses when they differ, and refuses to trust the Secret alone
unless you confirm it predates the wipe:

```sh
set -o pipefail
parse='
import sys, urllib.parse as u
pw = u.urlsplit(sys.stdin.read().strip()).password
if not pw:
    sys.exit("no password in the DSN")
sys.stdout.write(u.unquote(pw))'
pod_pw=$(kubectl --context admin@ai -n strive-ailab exec deploy/harness -- printenv HARNESS_DATABASE_URL 2>/dev/null | python3 -c "$parse") || pod_pw=
sec_pw=$(kubectl --context admin@ai -n strive-ailab get secret strive-pg-harness-dsn -o jsonpath='{.data.database-url}' | base64 -d | python3 -c "$parse") || sec_pw=
pw=
if [ -n "$pod_pw" ] && [ -n "$sec_pw" ] && [ "$pod_pw" != "$sec_pw" ]; then
  echo 'pod and Secret DSN passwords DIFFER: the Secret was already regenerated. Use the pod value (do not restart the pod) or restore from backup.' >&2
elif [ -n "$pod_pw" ]; then
  pw=$pod_pw
elif [ -n "$sec_pw" ] && [ "${I_CHECKED_SECRET_PREDATES_WIPE:-}" = 1 ]; then
  pw=$sec_pw
elif [ -n "$sec_pw" ]; then
  echo 'only the Secret is readable: set I_CHECKED_SECRET_PREDATES_WIPE=1 once you have confirmed it predates the wipe' >&2
else
  echo 'no password recoverable from the pod or the Secret' >&2
fi
if [ -n "$pw" ]; then printf '%s' "$pw" | bao kv put -mount=af strive/pg-harness password=-; fi
unset pw pod_pw sec_pw parse
```

(`python3` on Linux hosts; use `python` in Git Bash. The deployment name `harness` is the platform
chart's; adjust if it differs.) The password lives only in shell variables and is never echoed.

Run it before the provision Job runs (or use `bao kv patch` after); then follow the rotation order above (steps 2-4) so both
ExternalSecrets, the role and the harness converge. `openbao-recovery.md` lists this path.

## Retired: the AgentForge databases (2026-10-31)

`agentforge_platform` and `agentforge_broker` were dropped with AgentForge (ADR 0041), together with their
five roles (`afp_admin`, `afp_app`, `agentforge_broker_admin`, `agentforge_broker`, `agentforge_reaper`;
`ensure: absent` in `infra-pg.yaml` keeps them dropped). Before the drop they were dumped with the
same CNPG image and the `backup_dumper` role, and restore-verified. Each archive was `pg_restore`d into a
private, throwaway server, and exact per-table row counts were diffed against the live source:
`agentforge_platform` has 30 tables and 747 rows; `agentforge_broker` has 3 tables and 6075 rows.

- **Where:** `postgres-dumps:/dumps/retired/agentforge-2026-10-31/`, holding the `*.dump` (`-Fc`) and `*.toc`
  files, `globals.sql` (no role passwords), `*.rowcounts`, `SHA256SUMS` and `COMPLETE`. It sits outside
  the nightly prune glob (`/dumps/[0-9]*`), so retention never deletes it, and Velero backs it up
  through `postgres-dumps-holder` like the nightly generations.
- **To restore one:**
  1. **First** flip that database's roles from `ensure: absent` back to `ensure: present` in `infra-pg.yaml`
     (with their `passwordSecret`s, if the consumer needs them). Merge it and wait until
     `status.managedRolesStatus` shows them reconciled. While they say `absent`, CNPG drops any role
     created by hand.
  2. Apply the role attributes and grants from `globals.sql`.
  3. `CREATE DATABASE … OWNER` the original owner.
  4. `pg_restore --exit-on-error -d <db>` the archive, and compare against `*.rowcounts`.
