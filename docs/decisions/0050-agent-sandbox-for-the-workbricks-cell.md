# ADR 0050: agent-sandbox comes back, core only, for the Workbricks cell

**Status:** ACCEPTED (2026-12-25), operator decision (option 1 of the Workbricks coordinator's question,
14:44Z): re-install agent-sandbox for the cell, under the conditions below.
**Amends:** [ADR 0037](0037-retire-the-test-env-pool.md), which removed the `agent-sandbox` Flux tree with the
test-env pool. The rest of 0037 stands: no test-env pool, no `tep`, no env node, no golden images.
**Relates to:** `docs/runbooks/workbricks-cell.md` (cell `c1`), Workbricks decision 0013 (the sandbox runtime).

## Context

The Workbricks `sandbox` service runs untrusted App code as `agents.x-k8s.io/v1beta1` Sandbox objects. Its
cluster backend uses only the core Sandbox kind (cchifor/workbricks `7a3b62da`: no extension kind appears in
its sources, and the chart's instance Role grants only `sandboxes`). Workbricks decision 0013 pins agent-sandbox
v1.0.7. The cluster serves no `agents.x-k8s.io` API today: 0037 removed the controller and its CRDs on
2026-10-10, and only an unreferenced half of the old vendored manifest stayed in the tree.

## Decision

Install upstream's v1.0.7 **core** release manifest (`sandbox.yaml`) as its own Flux unit,
`clusters/ai/agent-sandbox.yaml` over `infrastructure/agent-sandbox/`. The admission policies that constrain
every Sandbox are a second unit, `clusters/ai/agent-sandbox-admission.yaml` over
`infrastructure/agent-sandbox-admission/`, which the first `dependsOn` (see Rollout). Each condition is enforced
in code where it can be, and `scripts/tests/test_agent_sandbox.py` pins every one.

1. **The controller and its CRD only.**
   - The vendored file is byte-identical to the release asset, with sha256
     `437e6875cf7dfbd1c1230de3641f73bb9dad595a581366ef7f98f9b2813dd686`.
   - The controller image is pinned to the v1.0.7 index digest `sha256:f254384c24605436ce35d7077427559e24bda8f5691cff5a54a4c2e030d81083`
     (unchanged from Workbricks' pin). It is pulled through zot as
     `registry.chifor.me/agent-sandbox/agent-sandbox-controller`, from a new `registry.k8s.io` sync entry that
     carries that one repository.
   - The condition holds **by construction**:
     - The SandboxTemplate, SandboxClaim and SandboxWarmPool CRDs are never installed, and the controller runs
       without `--extensions`.
     - So no warm pool, template snapshot or golden clone can exist. Nothing here uses a VolumeSnapshot or a
       qnap-iscsi clone either.
   - The core Sandbox kind can still ask for a PVC data source: a `spec.volumeClaimTemplates[]` entry, or a
     generic ephemeral volume in the pod template, may set `dataSource` or `dataSourceRef` (a PVC clone or a
     VolumeSnapshot restore). Admission refuses that in two places:
     - ValidatingAdmissionPolicy `agent-sandbox-no-volume-sources` (`failurePolicy: Fail`, Deny) refuses any
       PVC in `workbricks-c1-sandbox` that sets either field, on CREATE and UPDATE. That covers the controller's
       PVCs from volumeClaimTemplates, the PVCs Kubernetes creates for ephemeral volumes, and a PVC created
       directly.
     - `agent-sandbox-placement` refuses the same fields on the Sandbox itself, in
       `spec.volumeClaimTemplates[].spec` and `spec.podTemplate.spec.volumes[].ephemeral.volumeClaimTemplate.spec`,
       so the writer gets the refusal at once instead of a Sandbox whose PVC never appears.
   - Production pins the core manifest's sha. The Workbricks dev stack keeps the `sandbox-with-extensions.yaml`
     superset (its `pins.json`, decision 0013), so production is a strict subset of what Workbricks tests.
   - The with-extensions file (428,264 bytes) is also over the review bots' 400 KB cap. The core file is
     206,412 bytes.
2. **Placement.** A Sandbox pod runs only on the labelled sandbox runtime nodes (`ailab.io/agent-pool` and
   `ailab.io/runtime-gvisor`, from `kubernetes/infra/agent-nodes`). It never runs on a control plane, and never on
   relay-worker-1, which has no `agent-pool` label and is tainted `dedicated=relay-worker`. Two things enforce it:
   - The `gvisor` RuntimeClass's scheduling block injects that nodeSelector and only the `dedicated=agent`
     toleration.
   - ValidatingAdmissionPolicy `agent-sandbox-placement` (`failurePolicy: Fail`, Deny) refuses a Sandbox that is
     outside `workbricks-c1-sandbox`, that does not set `spec.podTemplate.spec.runtimeClassName: gvisor`, or that
     sets `spec.podTemplate.spec.nodeName`.
   - Host-level pod fields are refused by Pod Security, not by the policy. `workbricks-c1-sandbox` enforces
     Pod Security `restricted` (OR-5, `workbricks-c1-operator/namespaces.yaml`), and this repo's Talos
     configuration sets no PodSecurity exemption. The controller creates each Sandbox's Pod in that namespace, so a
     Pod asking for `hostPath`, `hostNetwork`, `hostPID`, `hostIPC`, a privileged container, a host port or an added
     capability is refused at Pod admission. gVisor does not neutralise those fields, which is why they matter. A
     Sandbox that asks for them is stored, but it never gets a Pod. The test
     `test_the_instance_namespace_enforces_pod_security_restricted` pins the label.

   The controller runs on those nodes too, never on a control plane or relay-worker-1. Upstream's Deployment
   has no nodeSelector, affinity or toleration, and the first rollout put the controller on talos-cp2. A
   kustomize patch on the vendored Deployment (the file stays byte-identical) adds the gvisor class's
   `ailab.io/agent-pool: "true"` nodeSelector and its one `dedicated=agent` toleration. It leaves out
   `ailab.io/runtime-gvisor`, because the controller itself runs on runc. The test
   `test_controller_is_pinned_to_the_agent_pool_like_the_gvisor_class` pins it. The trade-off is taken on
   purpose: the controller shares those nodes with the gVisor sandboxes, and its token can write pods in
   `workbricks-c1-sandbox`, so an escape from a sandbox to its node lands next to that token. And its one
   replica depends on the agent pool: with the pool drained or empty it stays Pending, and no new Sandbox
   gets a Pod until it schedules again.

   The controller itself cannot place a workload elsewhere either. Upstream binds its ClusterRole (pod, service
   and PVC writes) cluster-wide. The overlay deletes that ClusterRoleBinding and `controller-rbac.yaml` grants
   instead:
   - cluster-wide reads only (`get`, `list`, `watch` on pods, services, PVCs and Sandboxes), which the
     controller's cache needs;
   - upstream's ClusterRole through a RoleBinding in `workbricks-c1-sandbox`, so every write (pods, services,
     PVCs, Sandboxes and their status and finalizers, events) lands there only;
   - leader election (its Lease and events) in `agent-sandbox-system` only.
3. **Runtime.** gVisor is the runtime for untrusted App code.
   - For the first release, the cell offers isolation level `standard` on gVisor only.
   - microvm (Kata) is **not enabled**: the policy refuses a `kata` Sandbox. Decision 0013's microvm tier does
     not need it for the base release.
   - The Kata guest freezes 0037 records (a virtio-fs stall wedging the kubelet; a reaper and an in-guest
     readiness check as the remedies) are unresolved. Enabling Kata is a new decision, with those remedies in
     place, and a reviewed change to the policy.
4. **Rollback.** The CRD is cluster-scoped and carries `kustomize.toolkit.fluxcd.io/prune: disabled`, as the
   Envoy Gateway CRDs do (OR-7). So do both admission policies (`agent-sandbox-placement`,
   `agent-sandbox-no-volume-sources`) and their bindings.
   - The rollback is to delete `clusters/ai/agent-sandbox.yaml`. Flux then removes the controller, its
     namespace and its RBAC, but never the CRD. The policies are in the `agent-sandbox-admission` unit, which
     the rollback does not touch, and they are prune-disabled, so even deleting that unit keeps them.
   - So no Sandbox object of the cell is garbage-collected. Its pods keep running, without a controller,
     until the cell removes them.
   - And no unconstrained Sandbox write is possible during a rollback: while the CRD serves Sandboxes, the
     policies still refuse every Sandbox (and every PVC data source) the conditions above forbid. A controller
     reinstalled later therefore finds only objects that passed them.
   - Removing the CRD is an explicit `kubectl delete crd sandboxes.agents.x-k8s.io`, done only after the cell
     holds no Sandbox.
5. **The leftover half-manifest** of the old install (`agent-sandbox-v1.0.0.yaml`, "PENDING DELETION") is
   deleted in the same change.

## Rollout

Two things fix the order.

- **Admission before the API.** In one unit, Flux applies the CRD in its first stage and the policies after
  it, so a writer the cell's RBAC (#2677) already authorizes could store a Sandbox in between. Admission is not
  retroactive, so the controller would then reconcile it. A ValidatingAdmissionPolicy can exist before the
  kind it matches, so the policies are their own unit, `agent-sandbox-admission`, and `agent-sandbox`
  `dependsOn` it. Flux reconciles `agent-sandbox` only while `agent-sandbox-admission` is Ready, so the policies
  already enforce when the Sandbox CRD appears.
- **The namespace before the controller's RoleBinding.** The controller's write RoleBinding lives in
  `workbricks-c1-sandbox`, which `workbricks-c1-operator` owns. `agent-sandbox` also `dependsOn` that unit, so it
  is never applied before the namespace exists. The admission unit holds no namespaced object, so it never waits
  on that namespace.
- **The image before the controller.** The controller image is pinned to the zot mirror only, and the
  `registry.k8s.io` sync entry that carries it takes effect only when zot restarts. Merging therefore cannot
  make the image pullable, so `agent-sandbox` ships with `suspend: true`.

The order is:

1. Merge this change and the cell's Sandbox RBAC (#2677: Role `workbricks-c1-sandbox-runtime` in
   `workbricks-c1-sandbox`). `agent-sandbox-admission` applies at once: the two policies and their bindings,
   while no Sandbox API exists. `agent-sandbox` is suspended, so there is no CRD and no controller yet.
2. The operator confirms `agent-sandbox-admission` is Ready and both bindings exist, and runs the server-side
   negative dry-run probe that needs no CRD: a PVC in `workbricks-c1-sandbox` with a VolumeSnapshot
   `dataSourceRef` is refused (runbook, "Before the cell is operational", step 1).
3. The operator applies the zot configuration and restarts the registry:
   `just registry -e registry_zot_config_allow_restart=true`.
4. The operator checks that the pinned digest answers 200 through the mirror:
   `curl -sSI -H 'Accept: application/vnd.oci.image.index.v1+json' https://registry.chifor.me/v2/agent-sandbox/agent-sandbox-controller/manifests/sha256:f254384c24605436ce35d7077427559e24bda8f5691cff5a54a4c2e030d81083`.
5. The operator drops `suspend: true` from `agent-sandbox` in a reviewed PR. Flux applies the CRD, the
   controller and its RBAC, under policies that were already enforcing.
6. Before the cell is declared operational, the runbook's steps 2 and 3 must pass:
   - the Sandbox probes, which need the CRD: a valid gVisor Sandbox is admitted, and each forbidden one is
     refused;
   - `kubectl auth can-i` for the reconciler and the `sandbox` ServiceAccount: Sandbox verbs in
     `workbricks-c1-sandbox` only.

## Upgrades

- Read upstream's release notes between the two versions before bumping.
- Stay on v1beta1, and never skip a storage-version migration.
- Adopt a new release only after Workbricks' upgrade test passes on it (decision 0013: the v1beta1 round trip
  and the wake suite).
- Re-vendor the release's `sandbox.yaml` and update the sha256 and digest pins together.
- Upstream's v1.0.14 changes Service selectors (`agents.x-k8s.io/sandbox-uid`), so that bump needs its own
  review.

## Consequences

- One more cluster operator (one controller replica in `agent-sandbox-system`) and one CRD.
- The cell's reconciler and `sandbox` ServiceAccount get their Sandbox RBAC in a separate change (#2677), in
  `workbricks-c1-sandbox` only. It is a prerequisite of the cell's activation, with the unsuspend under Rollout.
- zot needs `just registry` with `-e registry_zot_config_allow_restart=true` before the unit can pull the
  controller, which is why the unit ships suspended (Rollout). Nothing depends on it until then.
