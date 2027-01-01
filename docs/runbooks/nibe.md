# nibe: backups, restore, a suspended release and the probe-host policy's rollback

The NIBE heat-pump app at nibe.chifor.me: Flux units `nibe-operator`, `nibe-git-auth` and `nibe`
(`kubernetes/apps/clusters/ai/nibe*.yaml`), the namespace's guards in
`kubernetes/apps/infrastructure/nibe-operator/admission-guards.yaml`.

Every command here names its context: `kubectl --context admin@ai`, `flux --context admin@ai`,
`velero --kubecontext admin@ai`. The default context of the workstation's kubeconfig is another cluster.

## What the backups hold

Both nightly Velero schedules (`kubernetes/apps/backup/velero/helmrelease.yaml`) take namespace `nibe` with filesystem
backup:

- **In them:** the volume `nibe-data` (the app's history and its settings, where the heat pump's credential is kept
  encrypted with `NIBE_SETTINGS_ENCRYPTION_KEY`) and the namespace's objects.
- **Not in them:** the Secret `nibe-auth` (`NIBE_SETTINGS_ENCRYPTION_KEY`, `NIBE_SESSION_SECRET`,
  `NIBE_OIDC_CLIENT_SECRET`). It carries `velero.io/exclude-from-backup: "true"`, set in
  `kubernetes/apps/nibe-bootstrap/nibe-auth.sops.yaml` before encryption. Flux's unit `nibe-git-auth` applies it from
  git. Two checks hold it:
  - **in the cluster, admission** holds the label: `nibe-fence-objects` refuses a create or update of `nibe-auth`, from
    any writer and a metadata-only update included, that drops the label or changes its value;
  - **in git, the test** holds the three keys: `scripts/tests/test_nibe_manifests.py` refuses a `nibe-auth` without
    any of the three keys or without the label (`Backups`), and one not encrypted by SOPS: no `sops` block with a MAC
    and an `age1...` recipient in each age entry, or a value that is not an `ENC[...]` leaf (`KeycloakRealm`).

## After a restore

- While `nibe-auth` in git is unchanged, the restored volume's credential opens with the key Flux applies. Nothing to do.
- If `NIBE_SETTINGS_ENCRYPTION_KEY` was changed since the backup, or the restore goes to a cluster without this repo's
  `nibe-auth`, the restored credential cannot be read: the owner enters the heat pump's password again in the app's
  settings.

## Suspending a Flux object so that it stays suspended, and its controller is idle

`nibe-operator` is applied by `flux-system` (`kubernetes/apps/clusters/ai/nibe-operator.yaml`), and the HelmRelease
`nibe/nibe` by the unit `nibe`. A `flux suspend` or a `kubectl patch` of `spec.suspend` sets the field under a manager
that the parent's next apply takes over and drops, within minutes (recorded in
`docs/runbooks/relay-researcher-qualification-campaign.md`, "Suspending a Kustomization"). Neither
`nibe-operator.yaml` nor `kubernetes/apps/nibe/helmrelease.yaml` declares `spec.suspend`. And a suspend stops the
runs that follow it, not one already started (the CRDs' description of `spec.suspend`). So, for each object, in this
order:

1. annotate it `kustomize.toolkit.fluxcd.io/reconcile=disabled`: its parent then leaves it alone;
2. suspend it;
3. run the parent, then read back `{.spec.suspend} {...reconcile}`: `true disabled` shows the suspend held;
4. request a run of the object itself (`reconcile.fluxcd.io/requestedAt`, a new value), and wait until its
   `status.lastHandledReconcileAt` reads that value. The controller never runs one object twice at the same time,
   and it records the request as the run ends, a run of a suspended object included, which returns at once. So from
   that value on, no run that started before the suspend is still going, and none starts after it. The Ready
   condition is left as it was on a suspended object, so its `observedGeneration` is not the marker;
5. only then do what needed the suspend (delete a binding, restore).

To resume, reverse the order: resume, then remove the annotation. The procedures below hold this order, and
`scripts/tests/test_nibe_manifests.py` (`Runbook`) holds each of their sequences, line by line.

## Restoring into nibe (break-glass)

`nibe-helmrelease-scope`, `nibe-fence-workloads` and `nibe-fence-objects` admit only the writers they name, and
`velero-server` is not one of them; `nibe-fence-workloads` also refuses the helper container that Velero adds to a pod
whose volume it restores. So a restore lifts those three bindings for its duration. Once the app is active (the
HelmRelease `nibe/nibe` exists), the HelmRelease is suspended first, so that helm-controller neither installs nor
upgrades the release mid-restore; skip its lines while it does not exist. It goes first because its parent, the unit
`nibe`, depends on `nibe-operator`: with `nibe-operator` suspended, a run of `nibe` can wait on it.

The restore leaves HelmReleases out: a live one stays as it is (suspended here), and with none live, a backup's copy
would come back without the suspend.

```sh
K="kubectl --context admin@ai"
# 1. The HelmRelease, through its parent, the unit nibe: annotate, suspend, a run of nibe, the readback
#    (true disabled), then its controller idle.
$K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend helmrelease nibe -n nibe
flux --context admin@ai reconcile kustomization nibe -n flux-system
$K -n nibe get helmrelease nibe \
  -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}{"\n"}'
T=$(date -u +%Y-%m-%dT%H:%M:%SZ)
$K -n nibe annotate --overwrite helmrelease nibe reconcile.fluxcd.io/requestedAt="$T"
until [ "$($K -n nibe get helmrelease nibe -o jsonpath='{.status.lastHandledReconcileAt}')" = "$T" ]; do sleep 5; done
# 2. Then the unit nibe-operator, through its parent, flux-system: the same.
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend kustomization nibe-operator
flux --context admin@ai reconcile kustomization flux-system -n flux-system
$K -n flux-system get kustomization nibe-operator \
  -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}{"\n"}'
T=$(date -u +%Y-%m-%dT%H:%M:%SZ)
$K -n flux-system annotate --overwrite kustomization nibe-operator reconcile.fluxcd.io/requestedAt="$T"
until [ "$($K -n flux-system get kustomization nibe-operator \
  -o jsonpath='{.status.lastHandledReconcileAt}')" = "$T" ]; do sleep 5; done
# 3. Lift the three bindings, and restore without HelmReleases.
$K delete validatingadmissionpolicybinding nibe-helmrelease-scope nibe-fence-workloads nibe-fence-objects
velero --kubecontext admin@ai restore create --from-backup <backup> --include-namespaces nibe \
  --exclude-resources helmreleases.helm.toolkit.fluxcd.io
velero --kubecontext admin@ai restore describe <restore>         # wait for Completed
# 4. The reverse order: resume the unit, which applies the three bindings again, and remove its annotation; then
#    the HelmRelease, as "A HelmRelease suspended by hand" below resumes it.
flux --context admin@ai resume kustomization nibe-operator
$K get validatingadmissionpolicybinding -l app.kubernetes.io/part-of=nibe   # 10 bindings
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile-
$K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile-
flux --context admin@ai reconcile kustomization nibe -n flux-system
$K -n nibe get helmrelease nibe -o jsonpath='{.spec.suspend}{"\n"}'  # empty or false
```

The other bindings stay, among them `nibe-heat-pump-probe-hosts`, which holds every namespace.

## Lifting nibe-heat-pump-probe-hosts (its rollback)

The policy holds every namespace. Flux's unit `nibe-operator` applies a deleted binding again at its next run, so
deleting the binding alone does not last, and neither does a suspend that `flux-system` takes back. The order:

```sh
K="kubectl --context admin@ai"
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend kustomization nibe-operator
flux --context admin@ai reconcile kustomization flux-system -n flux-system
$K -n flux-system get kustomization nibe-operator \
  -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}{"\n"}'   # true disabled
T=$(date -u +%Y-%m-%dT%H:%M:%SZ)
$K -n flux-system annotate --overwrite kustomization nibe-operator reconcile.fluxcd.io/requestedAt="$T"
until [ "$($K -n flux-system get kustomization nibe-operator \
  -o jsonpath='{.status.lastHandledReconcileAt}')" = "$T" ]; do sleep 5; done
$K delete validatingadmissionpolicybinding nibe-heat-pump-probe-hosts    # the policy stops refusing at once
# Merge the PR that reverts the policy and its binding in admission-guards.yaml. Then wait until the unit's source
# holds the revert:
flux --context admin@ai get sources git flux-system                      # revision: the revert's commit, or later
flux --context admin@ai resume kustomization nibe-operator               # applies the revert; its prune removes the policy
$K get validatingadmissionpolicy nibe-heat-pump-probe-hosts              # NotFound
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile-
```

Resume only after the revert is in the source: resumed earlier, the unit applies the binding again.

## A HelmRelease suspended by hand

Outside Flux's unit `nibe`, the HelmRelease `nibe/nibe` can be suspended and not resumed: `nibe-helmrelease-scope`
admits a metadata change and setting `spec.suspend: true` from anybody, and refuses clearing `spec.suspend` from
anybody but the unit. The unit's next apply takes a hand-set `spec.suspend` back, so annotate first:

```sh
K="kubectl --context admin@ai"
$K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend helmrelease nibe -n nibe
flux --context admin@ai reconcile kustomization nibe -n flux-system        # a run of the unit, now
$K -n nibe get helmrelease nibe \
  -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}{"\n"}'   # true disabled
T=$(date -u +%Y-%m-%dT%H:%M:%SZ)
$K -n nibe annotate --overwrite helmrelease nibe reconcile.fluxcd.io/requestedAt="$T"
until [ "$($K -n nibe get helmrelease nibe -o jsonpath='{.status.lastHandledReconcileAt}')" = "$T" ]; do sleep 5; done
```

To resume it, remove the annotation (a metadata change, admitted from anybody); the unit's next apply then takes the
hand-set field back, and admission admits that from the unit:

```sh
$K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile-
flux --context admin@ai reconcile kustomization nibe -n flux-system
$K -n nibe get helmrelease nibe -o jsonpath='{.spec.suspend}{"\n"}'         # empty or false
```

If it still reads `true`, merge a PR that sets `spec.suspend: false` in `kubernetes/apps/nibe/helmrelease.yaml`; the
unit's server-side apply takes the field over.

## What the owner accepts at activation

**(b, c)** In effect since the merge of PR #3034: `nibe-heat-pump-probe-hosts` (every namespace, `tofu-controller` and
`tofu-controller-proof` included, `failurePolicy: Fail`; a probe or lifecycle-hook host is unset, `localhost` or an IP
address, never the heat pump) and the heat-pump egress deny. Resuming the app's units (the activation PRs) adds these,
which the owner accepts then:

- **(a)** Host-network pods and the agent nodes' own processes (the kubelet, containerd and its image pulls, Talos)
  connect with a node's address, which no pod policy selects: they are cluster-administrator trust. No credential of
  the heat pump goes with such a connection: the heat pump's API asks for its own.
- **(d)** The egress rule (`oidc-egress.yaml`) allows TCP 443 to the addresses `id.chifor.me` resolves to, Cloudflare's
  shared front. A layer-4 rule allows every name served at those addresses; TLS and the app's certificate check name
  the host.
- **(e)** helm-controller renders the chart as `nibe-helm`, whose Role reads Secrets in `nibe`: the chart can read
  `nibe-auth` at render time. The control is the review of each `ref.commit` bump and its render step
  (`kubernetes/apps/clusters/ai/nibe.yaml`).
- **(f)** From the admin tier on the LAN, the edge proxy's direct listener serves `nibe.chifor.me` without Cloudflare
  Access, by design: there the app's own Keycloak login is the gate.
- **(g)** The firewall rule's source list is a control: it admits the agent nodes' addresses, `192.168.2.47`, `.48`
  and `.49`, and never the control planes' (`.41`-`.43`), because a control-plane source would admit connections that
  no pod policy governs.
