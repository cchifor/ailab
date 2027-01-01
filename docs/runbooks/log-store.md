# Runbook: the log store (Loki): who writes, who reads, and the attestation

Loki runs as one pod, `monitoring/loki-0`. Four parts belong to it:

| Part | Where |
|---|---|
| The policy: who may write and who may read, by method and path | `kubernetes/apps/infrastructure/monitoring/loki-networkpolicy.yaml` |
| The check: every 5 minutes, is the reviewed policy in force? | `kubernetes/apps/infrastructure/log-store-check/` (Flux Kustomization `log-store-check`) |
| The gateway: takes the journals of the reviewer machines, with a credential | `kubernetes/apps/infrastructure/loki-push-gateway/` (Flux Kustomization `loki-push-gateway`) |
| The interim Service: the push of a machine that has not moved to the gateway yet, and the two query paths for readers on the LAN | `kubernetes/apps/infrastructure/monitoring/loki-lan.yaml` |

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
| `outside_door` | the gateway answers 401 to a push without a credential and to one with a wrong credential, and 404 to a read; and its images and its two ConfigMaps are the reviewed ones, in every replica (the rollout is finished) |
| `collector` | a word the check prints arrives in the store under its own name, and the refused line is absent |
| `attest` | the time was written and read back |

The condition `Valid` says that Cilium accepted the policy, not that it is in force. The evidence for that are the steps
`read`, `foreign_write` and `collector`: they send real requests along the real path.

Never write a time into `closed_at` by hand. If a round fails, the time is simply not renewed and runs out by itself.

**While the policy still has its interim rule** (`fromEntities`, for the reviewer machines), good rounds do not write the
time: `log_store_check_outside_writers` is 1, and there is no `closed_at` yet. That is the expected state until `loki-lan`
is removed.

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
- `outside_door`, "not the reviewed one(s)": the same causes as for the policy; the reviewed copy is `expected-gateway.json`.
- `outside_door`, "the gateway's rollout is not finished": normal for the minutes of a rollout. If it stays, see
  `kubectl --context admin@ai -n loki-push rollout status deploy/loki-push-gateway`.
- `outside_door` with another answer: the gateway is down, or it answered something else than a refusal. See "The gateway".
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

## The gateway

It takes the push of a reviewer machine with the machine's name and password (`journal_ship_loki_url`). Caddy checks them;
Alloy keeps the label `unit` and sets `host` to the name of the credential, `job` to `host-journal` and `via` to
`loki-push-gateway`, and removes every other label. Of the structured metadata a sender attaches it removes the names the
collector uses for pods (`namespace`, `pod`, `container`, `node`, `app`, `service`, `level`, `filename`, `stream`) and its own
four. Two replicas run, on different nodes when the scheduler can.

After a change of its images, `Caddyfile`, `reloader.sh` or `config.alloy`, write the reviewed copy again, as in "Add a
reader", step 3, and commit it in the same pull request.

| | |
|---|---|
| Password | OpenBao `af/loki-push/<host>`, field `password`; created once by the Job `openbao-loki-push-provision` |
| Gateway | ExternalSecret `loki-push/loki-push-users` renders the bcrypt hashes; the `reloader` container loads them within 60 s |
| Sender | the host's bao agent renders `/run/journal-ship/loki-password` (`pr_reviewer_extra_secret_files`); Alloy reads it at every request |

Alloy does not send a batch again after a 401: it drops it (`ReviewerLogsDropped`, `ingester_error`). So **stop the
sender before anything that can make the two sides differ**. The journal keeps the lines and Alloy continues where it
stopped, as long as it is stopped for less than 12 hours (`journal_ship_max_age`).

The gateway answers 204 before Loki has the line, and it keeps lines in memory only. Lines it holds when its pod stops, or
when Loki is away for longer than its retries last (some minutes), do not reach the store, and the machine does not send
them again; its own journal still has them. `LogGatewayDropping` reports what was given up after the retries; lines lost
with a stopped pod are not counted.

### Check

```bash
kubectl --context admin@ai -n loki-push get externalsecret,certificate,pods
kubectl --context admin@ai -n loki-push logs -l app.kubernetes.io/name=loki-push-gateway -c caddy --tail=200 | grep '"status":204'   # one per push; user_id is the machine
ssh c4@192.168.3.24 'sudo journalctl -u alloy -n 20 --no-pager'
```

In Grafana: `count_over_time({host="reviewer-1", job="host-journal"}[5m])`.

### Move the machines to the gateway (once, after the merge)

A machine keeps its present address until a converge has asked the gateway and got 401, has asked the vault and can read
the machine's password, and finds the password file that the machine's vault agent renders for Alloy (role `journal_ship`).
Otherwise the shipper stays as it is, the converge says so in one line and goes on with the rest of the machine; the next
converge asks again. The agent is configured later in the same run (role `pr_reviewer`), so the run that first renders the
file does not move the shipper yet; the next one does.

1. Merge. Do this step before the next daily converge. A daily converge that runs while the gateway or the password is not
   there yet leaves the shipper as it is and says so. Wait for the Jobs, the Secret and the pods:
   ```bash
   kubectl --context admin@ai -n openbao delete job openbao-devworker-provision --ignore-not-found   # so that the new grant is written now
   flux --context admin@ai reconcile kustomization openbao --with-source
   kubectl --context admin@ai -n openbao wait --for=condition=complete job/openbao-loki-push-provision job/openbao-devworker-provision --timeout=10m
   kubectl --context admin@ai -n loki-push wait --for=condition=Ready externalsecret/loki-push-users --timeout=10m
   kubectl --context admin@ai -n loki-push rollout status deploy/loki-push-gateway
   ```
   The Gatus endpoint `Loki push gateway` is green, and `log_store_check_step_ok{step="outside_door"}` is 1.
2. The first machine, from `ansible/`: `ansible-playbook reviewers.yml --limit reviewer-1 -t logs,openbao`, twice. Both
   tags in each run: `logs` makes the directory and, once the password file is there, the configuration; `openbao` renders
   the password. The first run ends with "the log shipper is left as it is (no password file)", and the agent renders the
   file. The second run moves the shipper and ends with a restart of Alloy; it must not print that line, nor "the log
   password is not rendered".
3. See it arrive: the gateway's log has status 204 with `"user_id":"reviewer-1"` (command under "Check"). If a run failed
   between the two tags, the configuration is new and Alloy was not restarted: run both tags again, then
   `ssh c4@192.168.3.24 'sudo systemctl restart alloy'`.
4. The second machine, the same way. The daily converges after step 1 move both: the first renders the passwords, the
   next moves the shippers. Steps 3 and 4 are then only the look.
5. `log_store_check_old_door_lines` goes to 0. It is the number of lines of the last 10 minutes that carry a host and not
   the gateway's `via`; it is absent when the check could not count them. It is 0 also when a machine sends nothing at all,
   so look for both names in the gateway's log too.

Removing `loki-lan` is a change of its own. It needs this number at 0 for 60 minutes, with both machines in the gateway's log:

```
max_over_time(log_store_check_old_door_lines[60m]) == 0 and count_over_time(log_store_check_old_door_lines[60m]) > 50
```

### Change a password

```bash
ssh c4@192.168.3.24 'sudo systemctl stop alloy'
openssl rand -hex 24 | tr -d '\n' | bao kv patch -mount=af loki-push/reviewer-1 password=-
kubectl --context admin@ai -n loki-push annotate externalsecret loki-push-users force-sync="$(date +%s)" --overwrite
ssh c4@192.168.3.24 'sudo systemctl restart openbao-agent'
# The kubelet brings the new Secret within about a minute, the reloader loads it within another.
kubectl --context admin@ai -n loki-push logs -l app.kubernetes.io/name=loki-push-gateway -c reloader --since=5m   # "loaded", twice
ssh c4@192.168.3.24 'sudo systemctl start alloy'
```

**The bao agent of the machine renders this password and the reviewer's own credentials.** If the document
`af/loki-push/<host>` or the grant on it is missing, the agent exits and renders none of them, until a converge
(`-t logs,openbao`) leaves the password out of its configuration and says so. The next converge after the repair puts it
back. So change the document with `kv patch`, never delete it, and look at the agent afterwards:
`ssh c4@192.168.3.24 'systemctl is-active openbao-agent'`.

### Add a sender

Its name goes into `loki-push-provision-job.yaml` (paths and policy, with the two guard constants), `secrets.yaml` (one
line, one entry) and the name rule of `config.alloy`; its AppRole needs `af/data/loki-push/<name>`; the host runs
`journal_ship` with the password rendered by its bao agent. `scripts/tests/test_loki_push_gateway.py` compares them.

## Take the gateway away again

`loki-lan` is still there. The machines go first:

1. From a checkout of the revert commit, before it is merged, in `ansible/`: `ansible-playbook reviewers.yml --limit reviewer-1 -t logs,openbao`,
   see its lines arrive, then `reviewer-2`. Merge on the same day: the daily converge from `main` would move them back.
2. Merge the revert. Flux removes the gateway. The vault keeps `af/loki-push/*`, the policy and the role `af-app-loki-push`.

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
2. Take the gateway away (above), then revert the commit that added the policy. Flux removes the policy, and every caller
   works as before. The revert also deletes the Flux Kustomization `log-store-check`, and Flux then removes what it
   applied: the check, its namespace and its rights. The ConfigMap `strive-ailab/failure-source` stays
   (`prune: disabled`), because the platform's reader mounts it; after step 1 it holds no time. Without step 1 its last
   time runs out within 30 minutes.

The operator has the commands, also for the case that cannot wait for the merge of the revert.
