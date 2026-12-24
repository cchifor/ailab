# ADR 0049: KubeVirt v1.9.1 through Flux, for the relay-worker pool only

**Status:** PROPOSED (2026-12-24). It is in review as a `WIP:` pull request. KubeVirt is a cluster-wide, privileged
operator, so the PR merges only after the owner decides and the operator gives the go. Flux applies it on merge.

**Context of the request:** relay#1027 (fleet agent parity). Later Relay changes run one KubeVirt VM per fleet agent.
This change only installs and constrains KubeVirt. It creates no VM.

**Related:**
- The [feasibility runbook](../runbooks/relay-worker-kubevirt-feasibility.md) and the
  [spike record](../relay-workers/kubevirt-spike-record-2026-11-09.md): the K1 pins, findings F1, F4, F5, F12 and
  F15, and the S1–S9 pass.
- The pool rule in the [capacity runbook](../runbooks/relay-worker-capacity.md): no workload before an egress
  policy.
- ADR 0043: the control-plane disks are on the QNAP.
- ADR 0014: zot as the pull-through mirror.
- ADR 0006: Cilium enforces NetworkPolicy here.

## Context

- **The spike.** It ran KubeVirt v1.9.1 on `relay-worker-1` (2026-11-09 to 11-10) and passed, with deviation D5.
  KubeVirt was then removed. The example binding marks `vm.kubevirt` and `vm.compose` qualified for v1.9.1 and the
  virt-operator digest. The runbook said that keeping KubeVirt takes "a separate reviewed Flux PR … with the same
  pins". This is that PR.
- **The spike's findings this install must answer:**
  - **F4:** virt-api registers two `pods/eviction` webhooks, cluster-wide and `failurePolicy: Fail`. There was one
    virt-api replica, on the worker.
  - **F5:** the whole KubeVirt control plane ran on the worker.
  - **F1:** a VM's masquerade DNS reaches Cilium as the untranslated kube-dns ClusterIP.
  - **F12:** the worker's disk is shared.
  - **F15:** cert-manager's cainjector ran out of memory at 128 Mi when the KubeVirt CRDs arrived.
- **The cluster, read on 2026-12-24** (read-only `kubectl --context admin@ai get`):
  - Kubernetes is v1.35.9.
  - The three control-plane nodes carry no taint (`allowSchedulingOnControlPlanes`). Each has about 8 GiB of
    memory request headroom.
  - The agent nodes are tainted `dedicated=agent` and labelled `ailab.io/relay-worker-pool=false`.
  - `relay-worker-1` is tainted `dedicated=relay-worker` and labelled `ailab.io/relay-worker-pool=true`.
  - There is no `kubevirt` namespace and no KubeVirt CRD.
  - No RoleBinding or ClusterRoleBinding refers to the `admin` or `edit` ClusterRole.
  - cainjector's limit is 256 Mi, on the live pod as in `cert-manager/helmrelease.yaml`.

## Decision

### 1. Vendored upstream, pinned

- **The operator.** `kubernetes/apps/infrastructure/kubevirt/upstream/kubevirt-operator.yaml` is the v1.9.1 release
  asset, byte for byte.
- **The CR.** `kubernetes/apps/infrastructure/kubevirt-config/upstream/kubevirt-cr.yaml` is the CR asset, also
  byte for byte.
- **The check.** Their SHA-256 are the ones in `docs/relay-workers/runtime-pins.json` (`kubevirt.upstream_manifests`,
  and the spike bundle's sources). `scripts/tests/test_kubevirt_flux.py` checks them.
- **The patches.** Every ailab change is a JSON 6902 patch beside the vendored file. Each patch starts with `test`
  ops on the upstream fields it changes, so a different upstream fails `kustomize build` and does not get patched
  blind. They change three upstream objects:
  - the virt-operator Deployment (images, placement);
  - the ClusterRole `kubevirt.io:operator`, which loses its aggregate-to-admin label (§5);
  - the KubeVirt CR.

  The CRD and the Namespace only gain a prune annotation (§7).
- **Renovate is off for both trees.** An upgrade is a new vendoring, new digests and a new qualification, in one PR.

### 2. Every image by digest, through the zot mirror

- **What the patch pins.** The virt-operator Deployment's image and all 13 image variables that v1.9.1 reads are
  set to `registry.chifor.me/kubevirt/<name>@sha256:<digest>`. These are the digests the spike qualified
  (`spike_bundle.components`): api, controller, handler, launcher, exportproxy, exportserver,
  synchronization-controller, libguestfs, pr-helper, sidecar-shim and the two virt-template images. An unset variable
  would make the operator derive a mutable `:v1.9.1` tag. No KubeVirt image is pulled by tag.
- **The mirror.** zot serves quay.io at transparent paths. The quay.io sync allowlist is now
  `registry_zot_sync_quay_prefixes` (`keycloak/**`, `kubevirt/**`). The role asserts it at apply time like the
  docker.io list. Docker Hub's `kubevirt/*` is not mirrored, so `registry.chifor.me/kubevirt/*` can only be quay.io's.
- **Digest sync is from the source.** zot v2.1.24's on-demand sync accepts a digest reference: `SyncImage` in
  `pkg/extensions/sync/service.go`, SHA-256 `8d2c2b3a…e7acd7f`, read at the tag. It was not exercised against the
  live registry here.

### 3. Placement

| Component | Where | How |
|---|---|---|
| virt-operator (upstream Deployment, patched) | the control-plane nodes, 2 replicas on different nodes | One required node-affinity term: `node-role.kubernetes.io/control-plane` Exists, `ailab.io/relay-worker-pool` NotIn `true`, `ailab.io/agent-pool` NotIn `true`. Upstream ORs control-plane with master; this term does not. A nodeSelector on the control-plane label. Required pod anti-affinity on the hostname, with `matchLabelKeys: [pod-template-hash]`. Upstream's tolerations stay. |
| virt-api, virt-controller, virt-exportproxy (`spec.infra`) | the control-plane nodes, `replicas: 3`, one pod of each per node | The same term and nodeSelector. The control-plane toleration is restated, because a set `nodePlacement` replaces KubeVirt's default. One required anti-affinity term with `matchLabelKeys: [kubevirt.io, pod-template-hash]` (GA in Kubernetes 1.33) spreads each Deployment's own pods. The selector is `app.kubernetes.io/managed-by=virt-operator`, a different key, as Kubernetes requires. |
| virt-handler (`spec.workloads`) | the relay-worker pool only | nodeSelector `ailab.io/relay-worker-pool: "true"`. Required term: pool In `true`, agent-pool NotIn `true`, control-plane DoesNotExist. The only toleration is `dedicated=relay-worker:NoSchedule`. |
| every VM's launcher pod | the relay-worker pool only | `developerConfiguration.nodeSelectors: {ailab.io/relay-worker-pool: "true"}`. |

- **Nothing reaches the agent nodes.**
  - No KubeVirt pod tolerates `dedicated=agent`. The only tolerations are upstream's `CriticalAddonsOnly`, the
    control-plane one and `dedicated=relay-worker`, each with a key.
  - The operator, infra and virt-handler placements also require agent-pool NotIn `true`.
  - Launchers need `relay-worker-pool=true`, which the agent nodes do not carry: they are labelled `false`. The
    pool label is matched by value for that reason.
- **What KubeVirt does with these settings.** v1.9.1 `pkg/virt-operator/resource/placement/placement.go`
  (SHA-256 `49ef505d…d15154`) merges the CR's placement into each generated pod. A set `nodePlacement` replaces the
  default. The node-affinity terms are copied whole, because the generated pods have none. The nodeSelector is ANDed.
- **Why three infra replicas, one per node.**
  - **With two:** one node outage left a single virt-api. The displaced replica also had to pull its image on the
    third node, through zot. zot is CT 5005 on ai-node3, which also hosts cp3, so a single host outage could leave
    that replica in `ImagePullBackOff`.
  - **With three:** every control-plane node holds the images. A displaced replica waits, `Pending`, for its own
    node, and two replicas keep serving.
  - **Where the count comes from.** `infra.replicas` sets the count for all three Deployments (v1.9.1
    `apply/apps.go` `syncDeployment`, SHA-256 `cd4579e1…`). The operator logs an `AdvancedFeatureUse` warning event,
    because upstream's default is 2.
- **Why `pod-template-hash`.** Three replicas on three nodes, with a required anti-affinity over all revisions,
  would deadlock every rolling update. The surge pod would fit no node, and the default `maxUnavailable` (25% of 3,
  rounded down) is 0, so no old pod would go first. With the key, only one ReplicaSet revision's pods repel each
  other.
- **Why virt-operator stays at 2.**
  - It is leader-elected, and on neither the eviction path nor the API discovery path. One running replica is enough
    while a node is away.
  - A displaced replica on the third node needs zot, which costs redundancy, not service.
  - The upstream count also keeps the patch smaller.
- **virt-exportproxy is deployed, though VMExport is unused.**
  - v1.9.1 deploys it unconditionally: `apply/reconcile.go` (SHA-256 `c1bee4cf…`) syncs the ExportProxy Deployments
    without a gate check.
  - VMExport has no feature gate any more: `featuregate/active.go` lists none.
  - The spike's install ran it (`s1-install.log` in the evidence).
  - It gets the infra placement and the namespace's egress policy, which gives it no route to an export server.
- **The cost on the control-plane nodes,** from the upstream requests:
  - Per node: virt-api 500 Mi, virt-controller 275 Mi, virt-exportproxy 150 Mi, and virt-operator 450 Mi on two of
    the three nodes. That is about 1.3 GiB of memory requests at worst.
  - In total: about 3.6 GiB.
  - On 2026-12-24 the CPs' memory requests were 68–71% of allocatable (about 27.8 GiB each), so this brings them to
    about 73–76%.
  - A CP drain now moves only virt-operator. The other KubeVirt replicas stay `Pending`, but each survivor still has
    about 1.3 GiB less room for the drained node's other pods.

### 4. The PodDisruptionBudget is virt-operator's own

- **What it is.** For virt-api, virt-controller and virt-exportproxy, virt-operator creates `<deployment>-pdb` with
  `minAvailable = replicas - 1` (v1.9.1 `generate/components/deployments.go`
  `NewPodDisruptionBudgetForDeployment`, SHA-256 in `runtime-pins.json`). With `infra.replicas: 3`, `virt-api-pdb`
  has minAvailable 2.
- **Why no PDB from git.** A second PDB over the same pods would make every eviction of them fail. The test refuses
  any PDB for KubeVirt pods in git. That test covers git only. `scripts/kubevirt-acceptance.py` checks the live PDB
  after the install.
- **Why pin `replicas`.** It pins the count. Without it, virt-api scales with the node count.
- **The result for F4.**
  - A drain of one control-plane node leaves two virt-api replicas serving the eviction webhooks. The evicted replica
    waits for its node.
  - `virt-api-pdb` then allows no further disruption, so a second drain waits too. That matches the
    one-CP-at-a-time rule, with "virt-api Ready on all replicas" checked beside etcd 3/3 before each CP
    (node-maintenance and talos-upgrade runbooks).

### 5. Feature surface

- **Alpha gates: none.** `featureGates` stays upstream's empty list, so HostDisk, HostDevices, Sidecar, Root,
  VirtIO-FS, DownwardMetrics, VSOCK, CPUManager and the other Alpha gates stay off.
- **Beta gates: on by default in v1.9.1, so every one is listed.** `featuregate/active.go`, SHA-256 `1e4b3dec…`, is
  in `runtime-pins.json`. Each gate's reason is in `kubevirt-cr-patch.yaml`.
  - **Kept on:**
    - NodeRestriction: protective. A virt-handler may only modify the objects of its own node.
    - OptOutRoleAggregation: required for `roleAggregationStrategy: Manual`.
  - **Disabled:**
    - The spike's four: DeclarativeHotplugVolumes, ImageVolume, Snapshot, Template.
    - Passthrough through DRA: GPUsWithDRA, HostDevicesWithDRA.
    - Pod networking other than masquerade: PasstBinding, PodSecondaryInterfaceNamingUpgrade,
      ExternalNetResourceInjection.
    - Migration hooks: LibvirtHooksServerAndClient.
    - SEV guests: WorkloadEncryptionSEV.
    - KubeVirt's own launcher seccomp profile: KubevirtSeccompProfile. It is not configured, and the spike's launcher
      ran without it.
    - Fields the renderer does not use: RebootPolicy, VmiMemoryOverheadReport.
  - **Effect on the qualification.** The spike exercised none of the features disabled beyond its own four. A VM on
    this install is still re-qualified before an agent depends on it.
- **Hardware KVM.** `useEmulation` is not set. A node without `/dev/kvm` is not schedulable for VMs.
- **No passthrough.** `permittedHostDevices` and `mediatedDevicesConfiguration` are not set, so no host, PCI, USB or
  mediated device is permitted. `customizeComponents` stays empty.
- **Pod network, masquerade only.** `defaultNetworkInterface: masquerade` and
  `permitBridgeInterfaceOnPodNetwork: false`. Upstream's defaults are bridge, and permitted.
- **The other settings:**
  - `evictionStrategy: None` (no live migration, as in the spike).
  - `roleAggregationStrategy: Manual`. No namespace admin gains VM rights by aggregation, so a Relay slot gets its
    KubeVirt verbs explicitly. That setting covers the roles virt-operator creates (`kubevirt.io:admin`, `edit`,
    `view`).
  - **The vendored ClusterRole `kubevirt.io:operator`** (rights over KubeVirt CRs) ships with aggregate-to-admin.
    `operator-clusterrole-patch.yaml` removes that label.
    - virt-operator's install strategy does not contain this role, so nothing puts the label back: v1.9.1
      `generate/install/strategy.go`, with `rbac/cluster.go` (SHA-256 `7c10703f…`).
    - A test refuses any aggregate-to-* label or aggregation rule on a vendored ClusterRole.
  - `commonInstancetypesDeployment.enabled: false`.
  - `uninstallStrategy: BlockUninstallIfWorkloadsExist`.

### 6. The `kubevirt` namespace's egress policy

- **Why.** virt-handler runs on the pool, so the pool rule applies: default-deny egress from the namespace's first
  pod. The policy, `egress-cilium.yaml`, ships in the same Flux Kustomization as the Namespace.
- **What it allows:**
  - DNS to the CoreDNS pods.
  - The API server: the `kube-apiserver` entity, ports 443 and 6443.
  - The namespace's own pods. That is the component traffic of upstream's network-policy set, which v1.9.1 ships
    but does not deploy (`generate/components/networkpolicy.go`, SHA-256 `02239aad…f37df8`).
  - virt-api to `kubevirt.io=virt-launcher` pods in any namespace.
- **What it does not allow:**
  - The LAN, the node addresses, cloud-power's WoL listener, the NAS, or the internet.
  - virt-exportproxy to export servers. VMExport is unused, though v1.9.1 deploys the proxy (§3).
- **Egress only.** The API server calls virt-api's admission webhooks and aggregated API. An ingress rule that
  missed its identity would fail every eviction in the cluster (F4).
- **Ingress policy: a scheduled follow-up.**
  - **Owner and deadline:** the estate operator. It is due before the first VM: the Relay change that renders VMs
    does not merge without it.
  - **Why it matters:** the `kubevirt-operator` ServiceAccount is close to cluster-admin, and it runs on the
    control-plane nodes. Its ClusterRole creates, patches and deletes ClusterRoles, ClusterRoleBindings,
    admission webhooks and ValidatingAdmissionPolicies across the cluster, the Relay policies among them. Who can
    reach its pods, and virt-api's webhook and API ports, therefore matters.
  - **Why it is not in this change:** it has to be measured against the API server's webhook and
    aggregated-API traffic first, for the reason above.
- **F1 belongs to the VM namespace,** not this one. The per-slot VM policy, in a later Relay change, must also allow
  DNS to the kube-dns ClusterIP as a `/32` (`spike_bundle.cluster_dns`). Nothing here admits VM traffic.

### 7. Flux

- **`kubevirt`** (`clusters/ai/kubevirt.yaml`) applies the operator tree, with `wait: true`. It dependsOn
  `infrastructure`, which carries cainjector's 256 Mi limit (F15).
- **`kubevirt-config`** applies the CR and dependsOn `kubevirt`. Its health check requires the CR's
  `phase: Deployed` and `Available=True`, which is virt-operator's own verdict on the whole rollout, virt-handler
  included. Expect it to flap to not-Ready during control-plane rolls, while a drained node's replicas are
  `Pending`. It recovers when the node is back.
- **Prune.** The KubeVirt CRD and the `kubevirt` Namespace carry `kustomize.toolkit.fluxcd.io/prune: disabled`.
  Deleting the CRD would delete the CR and with it the install.
- **Registration.** Both paths are in `scripts/tests/test_manifest_paths.py` `EXPECTED_LOCAL_PATHS`.
- **kubeconform.** `scripts/manifest-lint.sh` skips the `kubevirt.io/v1/KubeVirt` kind. The public catalog's
  schema predates v1.9.1 and refused `disabledFeatureGates`. The test validates the CR against the pinned CRD's own
  structural schema instead.

## Consequences

- **This is a privileged, cluster-scoped install.**
  - virt-operator manages CRDs, webhooks (the two cluster-wide eviction interceptors among them), an APIService and
    component RBAC.
  - virt-handler is privileged, with hostPID, on `relay-worker-1`.
  - The `kubevirt` namespace enforces PSA `privileged`, as upstream ships it.
  - The `kubevirt-operator` ServiceAccount is close to cluster-admin (§6), on the control-plane nodes.
- **Evictions depend on virt-api.** Once installed, every eviction in the cluster needs a virt-api replica: three
  replicas, one per control-plane node, with `virt-api-pdb`. The control-plane disks are on the QNAP (ADR 0043), so
  QNAP maintenance is also KubeVirt control-plane maintenance.
- **API discovery depends on virt-api.** virt-operator registers the aggregated APIService `subresources.kubevirt.io`,
  served by virt-api. While no virt-api replica is ready, that APIService is unavailable, and the namespace
  controller's discovery fails. Namespace deletion can then stall, Relay environment and CI namespaces included,
  until virt-api is back. Hence the rolling rule: virt-api Ready on all replicas beside etcd 3/3, before each
  control-plane node (node-maintenance and talos-upgrade runbooks).
  - **Why `scripts/talos-upgrade-node.sh` is unchanged:** its pre-checks are talosctl-only (etcd), with no kubectl
    step to extend safely, so the check stays a manual gate in the runbook.
- **KubeVirt outranks the platform's priorities: accepted.**
  - `kubevirt-cluster-critical` is 1,000,000,000. That is the highest value a user PriorityClass can have, and above
    `platform-critical` (1,000,000).
  - Every KubeVirt component pod carries it: virt-operator, virt-api, virt-controller, virt-exportproxy and
    virt-handler (v1.9.1 `newPodTemplateSpec` in `generate/components/deployments.go`). They can therefore preempt
    platform pods. That is most likely on the control-plane nodes while one is down, if a displaced pod could fit
    by preemption. virt-handler can also preempt Relay pods on `relay-worker-1`.
  - It is accepted, because virt-api gates every eviction in the cluster and serves an aggregated API. Losing it to
    preemption by a platform pod would be worse than preempting one.
  - With one infra replica per node, a displaced infra replica does not move. Only virt-operator does.
  - The test pins both values, so a change re-opens this point.
- **The mirror is on the image path.**
  - zot is CT 5005 on ai-node3, the host of cp3.
  - The first install pulls every image through it, as does every virt-launcher. So does a virt-operator replica
    that moves.
  - The infra replicas pull once per node, then reuse the node's cache.
  - An ai-node3 outage therefore blocks new VMs on images not yet on relay-worker-1. It does not stop the running
    control plane.
- **What the node and the preflight show.** virt-handler labels `relay-worker-1` (its node labeller) and advertises
  `devices.kubevirt.io/kvm`, `tun` and `vhost-net`. The preflight collector's `kubevirt.installed` reports the
  `Deployed` CR.
- **No KubeVirt alerts yet.** KubeVirt installs its ServiceMonitor and rules only when it finds the
  `prometheus-k8s` service account in a monitoring namespace. There is none here (checked 2026-12-24). Scraping and
  alerts are a follow-up.
- **F12 is partly open.** The CPs left `relay-worker-1`'s disk on 2026-11-20 (ADR 0043), so the etcd coupling is
  gone. The two CI runners on ai-node3's NVMe remain: measure them once VMs run, and set a disk I/O limit if the
  runners suffer.
- **Operator gates.** The commands are in the
  [feasibility runbook](../runbooks/relay-worker-kubevirt-feasibility.md#flux-install-operator-gates-adr-0049),
  "Flux install: operator gates".
  1. **Before the merge, apply the zot change** (`just registry`). It changes `sync`, so zot **restarts**: a quiet
     window, the retention dry run first ([registry-cache runbook](../runbooks/registry-cache.md), "Reload or
     restart").
  2. **Still before the merge, pull through the mirror.** Pull the six deployed digests through `registry.chifor.me`:
     virt-operator, virt-api, virt-controller, virt-exportproxy, virt-handler and virt-launcher. Each is a multi-arch
     index, so the index (its digest equal to the pin) and its `linux/amd64` child must both resolve. Record the
     result. If this merges first, the pulls 404 and `kubevirt` fails its health check until the mirror serves them.
  3. **After the install, before the first VM, run `scripts/kubevirt-acceptance.py`.** It is read-only, `get` only,
     and it must exit 0. It checks:
     - the distinct CP placement of each Deployment;
     - `virt-api-pdb` (minAvailable 2, at least one disruption allowed);
     - virt-handler only on `relay-worker-1` (`192.168.0.52`);
     - the expected Deployments, virt-exportproxy included;
     - virt-api and its APIService Available;
     - mirror digests only.

     It also prints the `pods/eviction` webhooks' `failurePolicy` and `timeoutSeconds`. Record them.
- **Removal is ordered**, never one commit:
  1. Delete every VM.
  2. Remove `kubevirt-config` (the CR). virt-operator tears the components down. `BlockUninstallIfWorkloadsExist`
     refuses while workloads remain.
  3. Once the CR is gone, remove `kubevirt` (the operator, RBAC and policy).
  4. Delete the CRD and the namespace by hand. They are prune-disabled.

  Removing both at once can delete virt-operator before it has processed the CR's finalizer.

## Open questions for the owner

1. Install now, as a standing component of the estate?
2. The ten Beta gates disabled beyond the spike's four: accept them, or keep the spike's exact gate set?
3. The zot restart window for the `kubevirt/**` allowlist.
4. virt-operator at two replicas (§3), or three like the infra components?
5. Follow-ups:
   - KubeVirt monitoring;
   - the `kubevirt` namespace's ingress policy (§6: the estate operator, before the first VM).
