# specpulse-hosted — hosted SpecPulse (Keycloak + its own CNPG cluster)

Plan: `plans/2026-12-14-specpulse-hosted-signin.md`. Manifests: `kubernetes/apps/specpulse-hosted/` (Flux
Kustomization `specpulse-hosted-identity`). Namespace `specpulse-hosted`, CNPG cluster `sp-identity-pg` (2 instances,
10 Gi data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`). Context: `kubectl --context admin@ai -n specpulse-hosted`.

## Layers and rollout order

Flux Kustomizations, each `dependsOn` the previous with `wait: true`: `specpulse-hosted-identity` (namespace, policies,
CNPG, Keycloak) -> `specpulse-hosted-install` (the generated keys, Job `install-r1`; Flux waits for the Job to
complete) -> `specpulse-hosted-app` (Google Secret, PVCs, Service, Deployment `specpulse-hosted` with `web` and
`provision`). No ingress exists: nothing is admitted to the app pod, and Keycloak's 8080 is admitted only to the install
Job and the app pod. The retirement commit (below) is merged by hand AFTER the Job has succeeded.

Secrets (never printed, never regenerated; names only): `specpulse-hosted-install` (`install`, identity layer),
`specpulse-hosted-keys` (`policy`, `clients`, `root`, `provision`, install layer), `specpulse-hosted-google`
(`google_id`, `google_secret`, app layer). Replacing `root` breaks encrypted data and sessions; replacing `clients`
changes derived client secrets and realm ownership markers: rotation is its own reviewed runbook. A policy change is a
restart of `web` and `provision` together (`kubectl -n specpulse-hosted rollout restart deploy/specpulse-hosted`); a
Google credential change a restart of the pod too (one pod holds both containers).

## Empty-database bootstrap (rebuild from current Git)

Current Git no longer carries `KC_BOOTSTRAP_ADMIN_*` (the retirement commit removed it), so a rebuild needs it back,
with ingress closed (it is always closed until phase 3):

1. Revert the retirement commit in a reviewed PR (it is a single commit touching only `keycloak.yaml`: the two
   `KC_BOOTSTRAP_ADMIN_*` variables and `KC_LOG_LEVEL`). Keycloak restarts and re-creates `sp-install` on an empty database.
2. Bump the Job in the same or a following reviewed commit: rename `install-r1` to `install-r2` in
   `kubernetes/apps/specpulse-hosted/install/job.yaml` (a Job's pod template is immutable; an old finished Job is
   pruned). The keys and the install credential are the ORIGINAL ones: an interrupted install is retried with them only.
3. `kubectl --context admin@ai -n specpulse-hosted get job` until `install-r2` shows `Complete`; then
   `get pods` shows Keycloak Ready and the app pod 2/2.
4. Re-apply the retirement commit. `sp-install` is NOT recreated afterwards. Rehearse once, separately from a restore.

## Keycloak administration

After the installer runs no human administrator exists: `sp-install` is deleted, `sp-provision` can only create
realms and manage the ones it made. The console needs a private path, never a public host (the master realm and
`/admin` are never routed). Two options; decide and test with a complete console login:

- **Option 1 (applied, operator decision 2026-12-14): port-forward, as the estate Keycloak.** The Deployment carries
  `KC_HOSTNAME_ADMIN=http://localhost:8080`. Open the console with

  ```sh
  kubectl --context admin@ai -n specpulse-hosted port-forward deploy/identity 8080:8080
  # then http://localhost:8080/admin/ in a browser
  ```

  A port-forward enters the pod's network namespace through the kubelet, so it needs no NetworkPolicy grant, no edge
  host and no TLS; only a person with cluster access can open it. Same shape as `docs/runbooks/keycloak.md`. To be
  tested live after the first rollout with a complete console login (needs an administrator: see recovery below).
- **Option 2 (not chosen): local trusted TLS proxy with private name resolution.** A throwaway local reverse proxy serving
  `auth.specpulse.ai` with a locally trusted certificate, a hosts-file entry to 127.0.0.1, and the same port-forward
  upstream; the console then runs at the strict hostname with no env change. More moving parts (a proxy and a trusted CA
  on the workstation) for no extra isolation; choose it only if a console that must match the public issuer is needed.
  An admin-tier edge host (ADR 0040) would also work but belongs to phase 3's edge change.

Permanent administration: create a permanent operator, enable MFA on it, then remove the temporary administrator
below. Do the console work only through the chosen private path.

### Offline `kc.sh bootstrap-admin` recovery

When no administrator exists (always, right after install) or the last one is lost. During a maintenance window, with
the app pod stopped first so nothing is mid-provisioning (`kubectl -n specpulse-hosted scale deploy/specpulse-hosted
--replicas=0`):

```sh
kubectl -n specpulse-hosted exec -it deploy/identity -- /opt/keycloak/bin/kc.sh bootstrap-admin user --username tmp-admin
```

The command prompts for the password (it is never an argument and never printed); it writes to the database through the
pod's existing environment. If the extra JVM is too heavy for the pod's 2Gi limit, scale `deploy/identity` to 0 and run
the same command in a one-off pod that carries the label `app.kubernetes.io/name: identity` (the policy then admits its
DNS, database and Internet egress; do not give it any other label). Then sign in through the private console path,
create the permanent MFA-protected operator, delete `tmp-admin`, and scale the app pod back to 1. Not yet proven live:
the operator tests it after the first rollout.

## Monitoring: stalled provisioning

The worker catches reconciliation errors and keeps running, so readiness cannot see a stalled queue. The stack emits
exactly these stderr lines (logging is otherwise disabled in-process): `Provisioning deferred <ExceptionType>`
(provision container, every 2 s while failing), `Workspace polling deferred <Type>` and `Workspace tick failed <Type>`
(web), `Hosted service unavailable <Type>` (a crash). It exports no metrics (only `/healthz`), and the stage counts
(`reserved`, `linked`, `ready`) live in a SQLite file on a volume only the app pod can read.

Chosen mechanism: log-based, on the container logs Alloy already ships to Loki (`{namespace="specpulse-hosted",
container="provision"} |= "Provisioning deferred"`). Why not a metric: scraping needs an ingress grant to the app pod
(the phase 2 contract is that it has none), and an exporter would add code and a second reader of the registry.
**Not wired in the phase 2 PR, and a GATE BEFORE PHASE 4 (public):** the estate has no Loki ruler and Alloy's pipeline
has no `stage.metrics`; either is a cluster-wide change (Alloy is a DaemonSet), so the stalled-provisioning alert is a
separate PR that must merge before `publish: true`. Until then, check by hand after any Keycloak or Google incident
and before any sign-in test:

```sh
kubectl -n specpulse-hosted logs deploy/specpulse-hosted -c provision --tail=100 | grep "Provisioning deferred"
```

and read the enrollment stages from inside the pod (the registry is SQLite on `/control`; read-only, never edit):

```sh
kubectl -n specpulse-hosted exec deploy/specpulse-hosted -c provision -- python -c \
  "import sqlite3;print(sqlite3.connect('file:/control/identity.db?mode=ro',uri=True).execute('select stage,count(*) from members group by stage').fetchall())"
```

Healthy is every row `ready`; `reserved` or `linked` that stays for minutes means the worker is stuck.

## Replication alert / failed standby

Nothing re-clones this cluster automatically (the `cnpg-lost-slot-reclone` CronJob targets `infra-pg` only), and a
standby with a dead WAL receiver still reads 1/1 Ready. Alerts that point here: `PostgresReplicaNotStreaming`,
`CNPGReplicationSlotInactive`, `CNPGClusterHasNoStreamingReplica`, `SpIdentityPostgresPodCountLow`. An inactive slot or an
empty `pg_stat_replication` is also what an ordinary restart, switchover, or a network or storage hiccup looks like:
re-clone ONLY once step 2 proves the standby cannot catch up. Deleting a standby's PVC is the one irreversible step.

1. Identify the roles from the Cluster status, not from how a pod looks:

   ```sh
   kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.phase}{" primary="}{.status.currentPrimary}{" target="}{.status.targetPrimary}{"\n"}'
   kubectl -n specpulse-hosted get pods -l cnpg.io/cluster=sp-identity-pg -L cnpg.io/instanceRole -o wide
   ```

   A phase other than "Cluster in healthy state" (switchover, rolling update, "Waiting for ...") with
   `currentPrimary != targetPrimary` is a transition in progress: wait for it and re-check; do nothing else.
2. Diagnose on the primary. The standby is lost ONLY if one of these holds:
   - `pg_replication_slots.wal_status = 'lost'` for its slot, or
   - the standby's log says the WAL it needs is gone (`requested WAL segment ... has already been removed`).

   ```sh
   kubectl -n specpulse-hosted exec <primary> -c postgres -- psql -U postgres -c \
     "select slot_name, active, wal_status, safe_wal_size from pg_replication_slots; select application_name, state, replay_lag from pg_stat_replication;"
   kubectl -n specpulse-hosted logs <standby> -c postgres --tail=50
   ```

   Anything else is NOT lost; take the non-destructive branch and stop here:
   - slot `active=f` with `wal_status` `reserved` or `extended`, or no `pg_stat_replication` row: the standby is
     restarting or disconnected and its WAL is still retained. Check the pod (`describe`, events, restarts), the
     node, the network (the standby can reach the primary on 5432) and its volume
     (`kubectl get pvc`, NAS reachable), and watch `safe_wal_size` fall toward 0. It usually reconnects by itself.
   - `wal_status=unreserved`: WAL retention is about to be lost; fix the cause within minutes or the slot becomes lost.
3. The primary is never touched in this procedure: no deletion of its pod or PVC, no `kubectl cnpg destroy`.
   If the primary is the instance that looks broken:
   - healthy but needs to move (node drain, maintenance): a controlled switchover,
     `kubectl cnpg promote sp-identity-pg <healthy-standby> -n specpulse-hosted`, only when the standby is streaming
     and caught up (replay lag near zero).
   - actually down (failover): replication here is asynchronous and this runbook is entered because replication may
     have stopped, so the candidate can be far behind. Before promoting, compare the candidate's replay position
     (`select pg_last_wal_replay_lsn(), pg_last_xact_replay_timestamp()` on it) with the primary's last known
     position (its `pg_current_wal_lsn()` if reachable; the last `cnpg_pg_replication_lag` before the fault
     otherwise) and check the primary's real state (pod, node, volume). If the candidate is behind, promoting it
     LOSES the difference (Keycloak realms and sessions written since): do it only with the owner's explicit
     acceptance of that data loss. CNPG's own automatic failover is the normal path; do not race it.
4. Re-clone (only after step 2 proved the standby lost). Set `STANDBY` to the standby's instance name and run the whole
   block as is: it re-reads both `currentPrimary` and `targetPrimary` and deletes ONLY the standby's PVC and pod when
   both are non-empty, equal to each other and different from `STANDBY`; on any difference (a transition in progress)
   or a failed lookup it prints ABORT and deletes nothing (`--keep-pvc` would keep the stale data directory):

   ```sh
   STANDBY=sp-identity-pg-N
   CUR=$(kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}') || CUR=
   TGT=$(kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.targetPrimary}') || TGT=
   if [ -n "$STANDBY" ] && [ -n "$CUR" ] && [ "$CUR" = "$TGT" ] && [ "$CUR" != "$STANDBY" ]; then
     kubectl -n specpulse-hosted delete pvc "$STANDBY" --ignore-not-found --wait=false &&
     kubectl -n specpulse-hosted delete pod "$STANDBY" --wait=false &&
     kubectl -n specpulse-hosted get cluster sp-identity-pg -w   # "Creating a new replica" -> healthy
   else
     echo "ABORT: currentPrimary='$CUR' targetPrimary='$TGT' standby='$STANDBY' (empty, differing or equal to the standby); nothing deleted" >&2
   fi
   ```
5. `qnap-iscsi` reclaims with `Retain`: the old PV stays `Released` and its LUN stays on the NAS. Inventory it, then
   remove it through Trident (a bare `kubectl delete pv` orphans the LUN):

   ```sh
   kubectl get pv | grep specpulse-hosted/sp-identity-pg        # Released entries
   kubectl -n trident exec deploy/trident-controller -c trident-main -- tridentctl -n trident delete volume <pv-name>
   kubectl delete pv <pv-name>                                  # only if Trident left it behind
   ```
6. Verify streaming again: step 2's queries on the (new) primary show an active slot with `wal_status=reserved` and one
   `streaming` row; `kubectl -n specpulse-hosted get pods` shows 2 instances Ready on different nodes; Keycloak
   (`deploy/identity`) is Ready.

See `docs/runbooks/infra-pg.md` ("The 30-second health check", "Re-clone a dead standby") for the same checks on the
shared cluster.
