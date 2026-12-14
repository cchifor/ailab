# specpulse-hosted — hosted SpecPulse (Keycloak + its own CNPG cluster)

Plan: `plans/2026-12-14-specpulse-hosted-signin.md`. Manifests: `kubernetes/apps/specpulse-hosted/` (Flux
Kustomization `specpulse-hosted-identity`). Namespace `specpulse-hosted`, CNPG cluster `sp-identity-pg` (2 instances,
10 Gi data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`). Context: `kubectl --context admin@ai -n specpulse-hosted`.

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
