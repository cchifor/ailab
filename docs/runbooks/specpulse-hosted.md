# specpulse-hosted — hosted SpecPulse (Keycloak + its own CNPG cluster)

Plan: `plans/2026-12-14-specpulse-hosted-signin.md`. Manifests: `kubernetes/apps/specpulse-hosted/` (Flux
Kustomization `specpulse-hosted-identity`). Namespace `specpulse-hosted`, CNPG cluster `sp-identity-pg` (2 instances,
10 Gi data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`). Context: `kubectl --context admin@ai -n specpulse-hosted`.

## Lost replication slot / failed standby

Nothing re-clones this cluster automatically (the `cnpg-lost-slot-reclone` CronJob targets `infra-pg` only), and a
standby with a dead WAL receiver still reads 1/1 Ready. Alerts that point here: `PostgresReplicaNotStreaming`,
`CNPGReplicationSlotInactive`, `CNPGClusterHasNoStreamingReplica`, `SpIdentityPostgresPodCountLow`.

1. Identify the primary and the failed standby (the primary is the one NOT to touch):

   ```sh
   kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}{"\n"}'
   kubectl -n specpulse-hosted get pods -l cnpg.io/cluster=sp-identity-pg -L cnpg.io/instanceRole
   kubectl -n specpulse-hosted exec <primary> -c postgres -- psql -U postgres -c \
     "select slot_name, active, wal_status from pg_replication_slots; select application_name, state from pg_stat_replication;"
   ```

   `wal_status=lost`, an inactive slot, or an empty `pg_stat_replication` means the standby is dead, whatever Kubernetes says.
   There is no WAL archive, so a lost slot is permanent.
2. Protect the primary. Do not delete its pod or PVC, and do not run `kubectl cnpg destroy`. If the "primary" is the
   instance that looks broken, stop and promote the healthy one first (`kubectl cnpg promote sp-identity-pg <instance>`).
3. Delete ONLY the standby's PVC and pod, so CNPG joins a new instance by `pg_basebackup` (`--keep-pvc` would keep the stale data directory):

   ```sh
   kubectl -n specpulse-hosted delete pvc sp-identity-pg-N --ignore-not-found --wait=false
   kubectl -n specpulse-hosted delete pod sp-identity-pg-N --wait=false
   kubectl -n specpulse-hosted get cluster sp-identity-pg -w   # "Creating a new replica" -> healthy
   ```
4. `qnap-iscsi` reclaims with `Retain`: the old PV stays `Released` and its LUN stays on the NAS. Inventory it, then
   remove it through Trident (a bare `kubectl delete pv` orphans the LUN):

   ```sh
   kubectl get pv | grep specpulse-hosted/sp-identity-pg        # Released entries
   kubectl -n trident exec deploy/trident-controller -c trident-main -- tridentctl -n trident delete volume <pv-name>
   kubectl delete pv <pv-name>                                  # only if Trident left it behind
   ```
5. Verify streaming again: step 1's two queries on the (new) primary show an active slot with `wal_status=reserved`
   and one `streaming` row; `kubectl -n specpulse-hosted get pods` shows 2/2 instances Ready on different nodes;
   Keycloak (`deploy/identity`) is Ready.

See `docs/runbooks/infra-pg.md` ("Re-clone a dead standby") for the same procedure on the shared cluster.
