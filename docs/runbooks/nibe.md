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

`nibe-operator` and the unit `nibe` are applied by `flux-system` (`kubernetes/apps/clusters/ai/nibe-operator.yaml`,
`nibe.yaml`), and the HelmRelease `nibe/nibe` by the unit `nibe`. A `flux suspend` or a `kubectl patch` of
`spec.suspend` sets the field under a manager that the parent's next apply takes over and drops, within minutes
(recorded in `docs/runbooks/relay-researcher-qualification-campaign.md`, "Suspending a Kustomization"). And a suspend
stops the runs that follow it, not one already started (the CRDs' description of `spec.suspend`). So, for each
object, in this order:

1. annotate it `kustomize.toolkit.fluxcd.io/reconcile=disabled`: its parent then leaves it alone;
2. suspend it;
3. run the parent, then `held`: the object reads `true disabled`;
4. `idle`: request a run of the object itself (`reconcile.fluxcd.io/requestedAt`, a new value to the nanosecond), and
   wait until its `status.lastHandledReconcileAt` reads that value. The controller never runs one object twice at the
   same time, and it records the request as the run ends, a run of a suspended object included, which returns at
   once. So from that value on, no run that started before the suspend is still going, and none starts after it. The
   Ready condition is left as it was on a suspended object, so its `observedGeneration` is not the marker. The wait
   lasts at most the object's `spec.timeout` (`nibe-operator` 5m, `nibe` 10m, the HelmRelease 10m). It stops when the
   time is up, or when `lastHandledReconcileAt` changes to another value (another request was handled);
5. only then, and only if neither `held` nor `idle` said STOP, do what needed the suspend (delete a binding, restore).

On a STOP, nothing is deleted: check the controller the message names (its pod and its log), then reverse what is
held, as each procedure's last steps do, and start again. To resume, reverse the order: resume, then remove the
annotation.

Each procedure below runs in one shell in which these are defined:

<!-- procedure: helpers -->
```sh
K="kubectl --context admin@ai"
# held KIND NAME NS: after the parent's run, the suspend and the annotation are both in place.
held() {
  got=$($K -n "$3" get "$1" "$2" \
    -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}')
  [ "$got" = "true disabled" ] || { echo "STOP: $1 $2 reads '$got', not 'true disabled'"; STOP=1; }
}
# idle KIND NAME NS SECONDS CONTROLLER: a new reconcile request, and the wait until the controller has handled it.
idle() {
  was=$($K -n "$3" get "$1" "$2" -o jsonpath='{.status.lastHandledReconcileAt}')
  T=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
  $K -n "$3" annotate --overwrite "$1" "$2" reconcile.fluxcd.io/requestedAt="$T" >/dev/null || { STOP=1; return 1; }
  end=$(( $(date +%s) + $4 ))
  while now=$($K -n "$3" get "$1" "$2" -o jsonpath='{.status.lastHandledReconcileAt}'); [ "$now" != "$T" ]; do
    if [ "$now" != "$was" ]; then
      echo "STOP: $1 $2 handled another request ($now), not $T"; STOP=1; return 1
    fi
    if [ "$(date +%s)" -ge "$end" ]; then
      echo "STOP: $1 $2 has not handled $T in $4 s. Check the $5 pod and its log:"
      echo "  $K -n flux-system get pods -l app=$5; $K -n flux-system logs deploy/$5 --since=20m | grep $2"
      STOP=1; return 1
    fi
    sleep 5
  done
}
```

`scripts/tests/test_nibe_manifests.py` (`Runbook`) holds these and each procedure below, line by line, by the
`procedure` marker before each block.

## Restoring into nibe (break-glass)

`nibe-helmrelease-scope`, `nibe-fence-workloads` and `nibe-fence-objects` admit only the writers they name, and
`velero-server` is not one of them; `nibe-fence-workloads` also refuses the helper container that Velero adds to a pod
whose volume it restores. So a restore lifts those three bindings for its duration. Held first, in this order:

1. the HelmRelease `nibe/nibe`, when it exists, so that helm-controller neither installs nor upgrades the release
   mid-restore. It goes first because a run of its parent, the unit `nibe`, depends on `nibe-operator`;
2. the unit `nibe`, whether the HelmRelease exists or not, so that no run of `nibe` creates or changes it
   mid-restore (it can be absent while `nibe` is active, after a namespace recovery, for example);
3. a check that the HelmRelease is as step 1 left it: held, or still absent;
4. the unit `nibe-operator`, which applies the bindings.

The restore leaves HelmReleases out: a live one stays as it is (suspended here), and with none live, a backup's copy
would come back without the suspend. The reverse resumes `nibe-operator`, then `nibe` (removing its annotation lets
`flux-system`'s next apply take the hand-set field back, so `nibe` reads what `nibe.yaml` declares: `true` before
activation, empty after), then the HelmRelease, if step 1 held it.

<!-- procedure: restore -->
```sh
STOP=
# 1. The HelmRelease, if it exists, through its parent, the unit nibe.
HR=$($K -n nibe get helmrelease nibe --ignore-not-found -o name)
if [ -n "$HR" ]; then
  $K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled
  flux --context admin@ai suspend helmrelease nibe -n nibe
  flux --context admin@ai reconcile kustomization nibe -n flux-system
  held helmrelease nibe nibe
  idle helmrelease nibe nibe 600 helm-controller
fi
# 2. The unit nibe, through its parent, flux-system.
$K -n flux-system annotate kustomization nibe kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend kustomization nibe
flux --context admin@ai reconcile kustomization flux-system -n flux-system
held kustomization nibe flux-system
idle kustomization nibe flux-system 600 kustomize-controller
# 3. The HelmRelease as step 1 left it: held, or still absent.
now=$($K -n nibe get helmrelease nibe --ignore-not-found -o jsonpath='{.metadata.name} {.spec.suspend}')
[ "$now" = "${HR:+nibe true}" ] || { echo "STOP: the HelmRelease reads '$now' after step 1"; STOP=1; }
# 4. The unit nibe-operator, through flux-system.
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend kustomization nibe-operator
flux --context admin@ai reconcile kustomization flux-system -n flux-system
held kustomization nibe-operator flux-system
idle kustomization nibe-operator flux-system 300 kustomize-controller
# 5. With no STOP above: lift the three bindings, and restore without HelmReleases.
if [ -z "$STOP" ]; then
  $K delete validatingadmissionpolicybinding nibe-helmrelease-scope nibe-fence-workloads nibe-fence-objects
  velero --kubecontext admin@ai restore create --from-backup <backup> --include-namespaces nibe \
    --exclude-resources helmreleases.helm.toolkit.fluxcd.io
  velero --kubecontext admin@ai restore describe <restore>       # wait for Completed
else echo "STOPPED: no binding deleted, nothing restored; step 6 resumes what is held"; fi
# 6. The reverse order: nibe-operator, which applies the three bindings again; nibe; the HelmRelease.
flux --context admin@ai resume kustomization nibe-operator
$K get validatingadmissionpolicybinding -l app.kubernetes.io/part-of=nibe   # 10 bindings
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile-
$K -n flux-system annotate kustomization nibe kustomize.toolkit.fluxcd.io/reconcile-
flux --context admin@ai reconcile kustomization flux-system -n flux-system
$K -n flux-system get kustomization nibe -o jsonpath='{.spec.suspend}{"\n"}'   # as nibe.yaml declares it
if [ -n "$HR" ]; then
  $K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile-
  flux --context admin@ai reconcile kustomization nibe -n flux-system
  $K -n nibe get helmrelease nibe -o jsonpath='{.spec.suspend}{"\n"}'   # empty or false
fi
```

If `nibe` still reads `true` after activation (`nibe.yaml` without `suspend`), resume it with
`flux --context admin@ai resume kustomization nibe`. The other bindings stay throughout, among them
`nibe-heat-pump-probe-hosts`, which holds every namespace.

## Lifting nibe-heat-pump-probe-hosts (its rollback)

The policy holds every namespace. Flux's unit `nibe-operator` applies a deleted binding again at its next run, so
deleting the binding alone does not last, and neither does a suspend that `flux-system` takes back. The order:

<!-- procedure: rollback -->
```sh
STOP=
$K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend kustomization nibe-operator
flux --context admin@ai reconcile kustomization flux-system -n flux-system
held kustomization nibe-operator flux-system
idle kustomization nibe-operator flux-system 300 kustomize-controller
if [ -z "$STOP" ]; then
  $K delete validatingadmissionpolicybinding nibe-heat-pump-probe-hosts  # the policy stops refusing at once
else echo "STOPPED: the binding stays; resume the unit and remove its annotation (the last two lines)"; fi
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

<!-- procedure: helmrelease-by-hand -->
```sh
STOP=
$K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled
flux --context admin@ai suspend helmrelease nibe -n nibe
flux --context admin@ai reconcile kustomization nibe -n flux-system        # a run of the unit, now
held helmrelease nibe nibe
idle helmrelease nibe nibe 600 helm-controller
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
- **(f)** No Cloudflare Access in front of `nibe.chifor.me` (the owner, 2027-01-01, relayed: "remove Cloudflare Access
  login for nibe. use teh same approach like specpulse"). From the internet, through the tunnel, and from the LAN tier,
  on the edge proxy's direct listener, the app's own Keycloak login (realm nibe) is the only sign-in. The edge serves
  only the app's paths, an anchored allowlist in `kubernetes/edge/hostnames.yaml` (`nibe`), and answers 404 to
  everything else, `/api/health` included (the kubelet probes the pod directly).
- **(g)** The firewall rule's source list is a control: it admits the agent nodes' addresses, `192.168.2.47`, `.48`
  and `.49`, and never the control planes' (`.41`-`.43`), because a control-plane source would admit connections that
  no pod policy governs.

Accepted by the owner on 2027-01-01, relayed: "unblock teh nibe agent, I approve all!" (about 12:59Z), for (a), (d),
(e), (f) and (g), and (f) as worded above the same day. (f) together with hardware writes on from the first start
was confirmed first-hand the same day ("Hardware writes" below).

## Hardware writes

On from the app's activation (PR #3070): `kubernetes/apps/nibe/helmrelease.yaml` sets the chart's server-side write
switch, `config.allowWrites: true` (env `NIBE_ALLOW_WRITES`), over the app's two values files, which both ship `false`.
Everything else that holds a write is the app's, as it ships it: only the realm role `admin` writes, with CSRF; only
the registers in the app's allowlist, within their bounds; at most `config.writeRateLimitPerMin` (10) a minute; every
attempt in the app's JSON audit log on stdout (`kubectl --context admin@ai -n nibe logs deploy/nibe`). The heat pump's
credential is entered by the owner in the app's settings and kept there (encrypted on the app's volume), not in SOPS
or OpenBao.

The owner's decisions:

- Relayed: "2027-01-01, owner to networking: Allow writes now" (about 14:28Z, the owner's answer to networking's
  question on app writes).
- First-hand, owner, operator chat, 2027-01-01 about 15:30Z: "Nibe yes". It answers the operator's question of about
  15:17Z on the combination. It confirms both at once: `nibe.chifor.me` public without Cloudflare Access (the
  Keycloak sign-in, writes for the `admin` role only) AND hardware writes on from the first start, within the app's
  allowlist, value ranges, rate limit (10 a minute) and confirmations.

Writes off: a PR that sets `config.allowWrites: false` there, or removes `config`, and in the same PR sets
`NIBE_ALLOW_WRITES` to `"false"` in `CHART_POD` (`scripts/tests/test_nibe_manifests.py`, the copy of the chart's
render; `test_the_chart_copies_are_of_the_pinned_commit` holds the two together, and no other test changes).
`nibe-helmrelease-scope` admits both forms as it stands, and the Helm upgrade rolls the pod with the switch off.

## Stopping writes at once

That PR is the durable step. To stop writes at once, before it, take these steps in this order:

1. **The owner or the operator, in Keycloak:** take the realm role `admin` from every user of realm `nibe` who holds
   it, and end their Keycloak sessions (the `kc` wrapper of `docs/runbooks/keycloak.md`):
   ```sh
   kc get roles/admin/users -r nibe --fields id,username
   kc remove-roles -r nibe --uid <id> --rolename admin                  # each id above
   kc create users/<id>/logout -r nibe -s realm=nibe -s user=<id>
   ```
   The app checks each session with Keycloak again at least every 240 seconds (a refresh-token renewal,
   `backend/app/auth.py` at the pinned commit). It takes the role from the answer, and it ends the session when
   Keycloak refuses. Within 4 minutes no session is admin, and a new sign-in gets the viewer role at most.
2. **The owner or the operator, at once:** delete the app's pod. The app keeps its sessions in the pod's memory, so
   every session ends now. The ReplicaSet starts a new pod, in which step 1 leaves nobody admin. The nibe guards
   match deletes of the two CiliumNetworkPolicies alone, so this delete is admitted.
   ```sh
   kubectl --context admin@ai -n nibe delete pod -l app.kubernetes.io/name=nibe,app.kubernetes.io/instance=nibe
   ```
3. **Networking:** disable the firewall rule Infra -> IoT to `192.168.30.250` TCP 8443 (sources `192.168.2.47`,
   `.48` and `.49`). It stops the app's reads and writes alike, at once.

Then merge the writes-off PR above. Give the role back (`kc add-roles -r nibe --uid <id> --rolename admin`), and let
networking enable the rule again, once it has merged or the cause is understood.

## The heat pump's wired interface (an option)

The heat pump also has a wired interface, reserved at `192.168.30.10` on the IoT network (100 Mb/s). If its local
API answers there too, that path is steadier than its Wi-Fi at `192.168.30.250`. Moving to it is one change, with the
owner's yes, made together with networking's firewall rule (its destination). Here that is `heat-pump-egress.yaml`'s
CIDR, the heat pump's address in `admission-guards.yaml` (`nibe-fence-objects`' NetworkPolicy shape and
`nibe-heat-pump-probe-hosts`' CIDR) and their tests. In the app it is the chart's `networkPolicy.heatPumpCidr` (its
values files, a `ref.commit` bump with the render step) and the heat pump's address in the app's settings, which the
owner enters.
