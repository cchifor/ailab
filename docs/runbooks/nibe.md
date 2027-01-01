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
  `kubernetes/apps/nibe-bootstrap/nibe-auth.sops.yaml` before encryption. `scripts/tests/test_nibe_manifests.py`
  (`Backups`) refuses a `nibe-auth` without it or without any of the three keys, and `nibe-fence-objects` refuses a
  create or update of `nibe-auth`, from any writer, that drops or changes the label. Flux's unit `nibe-git-auth`
  applies it from git.

## After a restore

- While `nibe-auth` in git is unchanged, the restored volume's credential opens with the key Flux applies. Nothing to do.
- If `NIBE_SETTINGS_ENCRYPTION_KEY` was changed since the backup, or the restore goes to a cluster without this repo's
  `nibe-auth`, the restored credential cannot be read: the owner enters the heat pump's password again in the app's
  settings.

## Restoring into nibe (break-glass)

`nibe-helmrelease-scope`, `nibe-fence-workloads` and `nibe-fence-objects` admit only the writers they name, and
`velero-server` is not one of them; `nibe-fence-workloads` also refuses the helper container that Velero adds to a pod
whose volume it restores. So a restore lifts those three bindings for its duration:

```sh
K="kubectl --context admin@ai"
flux --context admin@ai suspend kustomization nibe-operator     # so Flux does not apply the bindings mid-restore
$K delete validatingadmissionpolicybinding nibe-helmrelease-scope nibe-fence-workloads nibe-fence-objects
velero --kubecontext admin@ai restore create --from-backup <backup> --include-namespaces nibe
velero --kubecontext admin@ai restore describe <restore>         # wait for Completed
flux --context admin@ai resume kustomization nibe-operator      # applies the three bindings again
$K get validatingadmissionpolicybinding -l app.kubernetes.io/part-of=nibe   # 10 bindings
```

The other bindings stay, among them `nibe-heat-pump-probe-hosts`, which holds every namespace.

## Lifting nibe-heat-pump-probe-hosts (its rollback)

The policy holds every namespace. Flux's unit `nibe-operator` applies a deleted binding again at its next run, so
deleting the binding alone does not last. The order:

```sh
K="kubectl --context admin@ai"
flux --context admin@ai suspend kustomization nibe-operator
$K delete validatingadmissionpolicybinding nibe-heat-pump-probe-hosts    # the policy stops refusing at once
# Merge the PR that reverts the policy and its binding in admission-guards.yaml. Then wait until the unit's source
# holds the revert:
flux --context admin@ai get sources git flux-system                      # revision: the revert's commit, or later
flux --context admin@ai resume kustomization nibe-operator               # applies the revert; its prune removes the policy
$K get validatingadmissionpolicy nibe-heat-pump-probe-hosts              # NotFound
```

Resume only after the revert is in the source: resumed earlier, the unit applies the binding again.

## A HelmRelease suspended by hand

Outside Flux's unit `nibe`, the HelmRelease `nibe/nibe` can be suspended
(`flux --context admin@ai suspend helmrelease nibe -n nibe`) and not resumed: `nibe-helmrelease-scope` refuses
clearing `spec.suspend`. To resume it, merge a PR that sets `spec.suspend: false` in
`kubernetes/apps/nibe/helmrelease.yaml`; the unit's server-side apply takes the field over.
