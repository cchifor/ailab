# Runbook: the log store (Loki): who writes, who reads, and the attestation

Loki runs as one pod, `monitoring/loki-0`. Three parts belong to it:

| Part | Where |
|---|---|
| The policy: who may write and who may read, by method and path | `kubernetes/apps/infrastructure/monitoring/loki-networkpolicy.yaml` |
| The check: every 5 minutes, is the reviewed policy in force? | `kubernetes/apps/infrastructure/log-store-check/` (Flux Kustomization `log-store-check`) |
| The LAN door, for now: the reviewer machines' push, and the two query paths for readers on the LAN | `kubernetes/apps/infrastructure/monitoring/loki-lan.yaml` |

**Context for every command:** `kubectl --context admin@ai`, repo root as CWD.

## Read the logs

In Grafana: Explore, data source Loki. A program that reads needs a rule of its own ("Add a reader").

While `loki-lan` exists, a program on the LAN may also query through its port (`GET /loki/api/v1/query` and
`query_range` only); `scripts/relay_agent_trial_check.py` does. That rule goes with the Service.

## The attestation

`strive-ailab/failure-source` is a ConfigMap with one key, `closed_at`: one UTC time, `2026-12-27T01:03:00Z`. The
platform's failure reader mounts it and uses it only while the time is at most 30 minutes old. It says that at that time
the reviewed policy was seen in force and a push from a pod it does not name was refused, and nothing more.

`log-store-check` writes it, and only after a round in which **every** step held (`check.py` describes each):

| Step (`log_store_check_step_ok{step=…}`) | Holds when |
|---|---|
| `policy` | the policy the API server holds is the reviewed one and the only one with a rule for the Loki pod, and carries Cilium's condition `Valid` = `True` (for its present generation, where the condition names one) |
| `read` | `/ready` answers 200 and a query succeeds |
| `foreign_write` | a push from the check's own pod gets HTTP 403 |
| `grpc` | port 9095 takes no connection from the check's pod. No answer passes, so the evidence for this port is the step `policy` |
| `collector` | a word the check prints arrives in the store under its own name, and the refused line is absent |
| `attest` | the time was written and read back |

The condition `Valid` says that Cilium accepted the policy, not that it is in force. The evidence for that are the steps
`read`, `foreign_write` and `collector`: they send real requests along the real path.

Never write a time into `closed_at` by hand. If a round fails, the time is simply not renewed and runs out by itself.

**While the policy still has its interim rule** (`fromEntities`, for the reviewer machines), good rounds do not write the
time: `log_store_check_outside_writers` is 1, and there is no `closed_at` yet. That is the expected state until a gateway
replaces `loki-lan`.

## The check fails

`LogStoreForeignWriteAccepted` (critical), `LogStoreCheckStale` and `LogStoreCheckMissing` (warnings) lead here.

```bash
kubectl --context admin@ai -n log-store-check logs deploy/log-store-check --tail=40   # which step, and why
kubectl --context admin@ai -n monitoring get cnp loki -o yaml                          # the policy in force
kubectl --context admin@ai -n flux-system get kustomization infrastructure log-store-check
```

- `policy`, "not the reviewed one": somebody changed the policy in the cluster (Flux puts it back within its interval),
  or a pull request changed only one of the two files (see "Add a reader"). For a few minutes after a merge that changes
  both this is normal: Flux applies the policy first (`infrastructure`) and then the check.
- `policy`, "does not carry Cilium's condition": `kubectl --context admin@ai -n monitoring get cnp loki -o jsonpath='{.status.conditions}'`.
- `policy`, "is about generation": Cilium has not looked at the present text yet. If it stays, look at the Cilium operator's
  log.
- `policy`, "another policy adds a rule": the log names it. Its rules belong into `loki-networkpolicy.yaml`.
- `foreign_write` with 2xx: the policy is not enforced. Is the policy there, does it select `loki-0`, and is
  `cilium-envoy` ready on that node (`kubectl --context admin@ai -n kube-system get pods -l k8s-app=cilium-envoy -o wide`)?
- `foreign_write` with another answer or none: this is doubt, not a finding. Loki or the proxy is down, or restarting.
- `grpc`: port 9095 took a connection, or its name did not resolve. For a connection, the same questions as for 2xx.
- `collector`: Alloy is not delivering. `kubectl --context admin@ai -n monitoring logs ds/alloy --tail=40`; a 403 there
  means the policy no longer recognizes the collector (its labels or its service account changed).

## Add a reader

1. `LogStoreCallerDropped` names a caller that has no rule.
2. Add a rule for that pod, with only the methods and paths it uses, to `loki-networkpolicy.yaml`. Write a path that takes
   parameters as the rules there do.
3. Write the reviewed copy again and run the tests:
   ```bash
   python3 scripts/tests/test_log_store_check.py --write
   python3 scripts/tests/test_log_store_check.py
   ```
4. Commit both files in one pull request.

No reader gets a rule to write: its own lines go to its stdout, and the collector takes them.

## Take the policy away again

**When.** The collector's lines are the sign. If none is newer than 10 minutes after the merge, go back at once and look for
the cause afterwards. In Grafana, Explore: `sum(count_over_time({node=~".+"}[10m]))` is empty or answers with an error; or
the collector's own log says that its pushes fail:

```bash
kubectl --context admin@ai -n monitoring logs -l app.kubernetes.io/name=alloy --since=10m --tail=-1 --max-log-requests=20 | grep 'error sending batch'
```

**How.**

1. Empty `closed_at` first, with the check stopped so that it writes no new time. Stopped means the Deployment
   annotated `kustomize.toolkit.fluxcd.io/reconcile=disabled` first, then scaled to 0: without the annotation Flux scales
   it back up at its next reconcile (a `kubectl patch` of `suspend` on the Kustomization is undone the same way). The
   platform's failure reader then stops relying on the store within about two minutes, not only when the last time has
   run out. If there is no `closed_at` (the interim rule is there), nothing has to be emptied.
2. Revert the commit that added the policy. Flux removes the policy, and every caller works as before. The revert also
   deletes the Flux Kustomization `log-store-check`, and Flux then removes what it applied: the check, its namespace and
   its rights. The ConfigMap `strive-ailab/failure-source` stays (`prune: disabled`), because the platform's reader
   mounts it; after step 1 it holds no time. Without step 1 its last time runs out within 30 minutes.

The operator has the commands, also for the case that cannot wait for the merge of the revert.
