# Runbook — the Workbricks cell `c1`: what the operator owns

Workbricks deploys one pooled **cell** (`c1`) on this cluster beside the platform, additively. Its
charts contain no cluster-scoped objects. Everything cluster-scoped, and every node, vault, identity,
DNS and GitOps change, is requested by the Workbricks team in their `operator-requests.md` (ids
`OR-n`) and lives in this repo. This page lists what exists and how to check it.

| Request | What | Where |
| --- | --- | --- |
| OR-1, OR-2 | Sandbox runtime labels + user namespaces on the kata/gVisor nodes | `kubernetes/infra/agent-nodes/talos.tf`, `docs/runbooks/agent-nodes.md` § Sandbox runtime nodes |
| OR-1 | RuntimeClasses `kata`/`gvisor` select `ailab.io/runtime-*` | `kubernetes/apps/infrastructure/agentforge-runtimeclasses/` |
| Base sandbox release | agent-sandbox v1.0.7, core only (the Sandbox CRD and its controller, through zot by digest); the controller reads cluster-wide but writes only in `workbricks-c1-sandbox` (leader election in `agent-sandbox-system`); VAP `agent-sandbox-placement`: a Sandbox only in `workbricks-c1-sandbox`, only on `gvisor`, no `nodeName`, no PVC data source; VAP `agent-sandbox-no-volume-sources`: no PVC in `workbricks-c1-sandbox` sets `dataSource`/`dataSourceRef`; the CRD and both policies are prune-disabled (ADR 0050). **The policies are their own unit, `agent-sandbox-admission`**, applied first; `agent-sandbox` `dependsOn` it (and `workbricks-c1-operator`, which owns the namespace), so they enforce before the Sandbox CRD exists. Host-level pod fields (`hostPath`, `hostNetwork`, `hostPID`/`hostIPC`, privileged) are refused by the namespace's Pod Security `restricted` (OR-5) when the controller creates the Pod. **`agent-sandbox` shipped suspended** and was unsuspended in #2686 once the operator had run `just registry -e registry_zot_config_allow_restart=true`, and checked the pinned digest answers 200 through the mirror (ADR 0050, Rollout). **Depends on #2677**, the cell's Sandbox RBAC (Role `workbricks-c1-sandbox-runtime` in `workbricks-c1-sandbox`): the cell is activated by that reviewed unsuspend after both merge, and is operational only once "Before the cell is operational" below passes | `clusters/ai/agent-sandbox-admission.yaml`, `clusters/ai/agent-sandbox.yaml`, `infrastructure/agent-sandbox-admission/`, `infrastructure/agent-sandbox/` |
| OR-4 | `system:auth-delegator` for `workbricks-c1/gatekeeper` (TokenReview) | `infrastructure/workbricks-c1-operator/gatekeeper-auth-delegator.yaml` |
| OR-5 | Namespaces `workbricks-c1`, `-data`, `-sandbox` (PSA `restricted`, prune disabled) + `compute` quotas | `infrastructure/workbricks-c1-operator/` |
| OR-6 | PriorityClass `workbricks-low` (500, `Never`) + a `priority-guard` quota refusing any other class | same |
| OR-7 | Envoy Gateway CRDs v1.9.2 (upstream tag, sparse checkout, server-side apply, prune disabled) | `clusters/ai/envoy-gateway-crds.yaml` |
| OR-7 | The controller's cluster RBAC, GatewayClass `workbricks-c1` | `infrastructure/workbricks-c1-gateway/` |
| OR-10 | OpenBao: `transit/` + keys `workbricks-c1-{jwks-root,release,audit}`, policies and k8s-auth roles `workbricks-c1-{gatekeeper,signing,secrets}`, KV prefix `af/workbricks/c1/*` | `infrastructure/security/openbao/workbricks-c1-provision-job.yaml` |
| OR-10 | ConfigMap `openbao-ca` (the public ailab root CA) in `workbricks-c1` and `-data`, for the cell's SecretStores | `infrastructure/workbricks-c1-operator/` |
| OR-11 | The cell's own Flux unit `workbricks-c1` (cchifor/workbricks, `deploy/cells/c1`, `main`), **suspended** until that path exists; read-only deploy key (Gitea key id 73, the same key as id 72 before the 2026-10-24 recreate) | `clusters/ai/workbricks-c1.yaml`, `clusters/ai/workbricks-c1-git-auth.yaml`, `workbricks-c1-bootstrap/` |
| OR-11 | Its identity `flux-system/workbricks-c1-reconciler`: ClusterRole `workbricks-c1-deployer` bound by RoleBindings in the 3 namespaces only (no `escalate`/`bind`) | `infrastructure/workbricks-c1-operator/reconciler-rbac.yaml` |
| Base sandbox release | The reconciler's sandbox-runtime kinds, in `workbricks-c1-sandbox` only: Role `workbricks-c1-sandbox-runtime` (`agents.x-k8s.io` sandboxes, `cilium.io` ciliumnetworkpolicies `get` on `cell-default-deny` only, `pods/log` get, `pods/proxy` create; no write verb on any `cilium.io` kind, so the operator-owned default deny cannot be deleted or overridden by the cell); **all the cell's CiliumNetworkPolicies are operator-owned**: `cell-default-deny` (workbricks-c1-sandbox, selects every endpoint, empty ingress and egress rules), `sandbox-kube-apiserver` (workbricks-c1, the sandbox service's egress to the kube-apiserver entity on 6443/443) and `kube-apiserver` (workbricks-c1-data, the same for every pod there); the cell's deployment carries none, so the sandbox chart's instance Role is created without `escalate`; and ClusterRole `workbricks-c1-sandbox-cluster-reader` for `workbricks-c1/sandbox` (runtimeclasses `kata`/`gvisor` get, nodes get/list), replacing the chart's ClusterRole. Pinned by `scripts/tests/test_workbricks_c1_rbac.py` | `infrastructure/workbricks-c1-operator/sandbox-runtime-rbac.yaml`, `infrastructure/workbricks-c1-operator/cilium-policies.yaml` |
| OR-8/11 | VAP `workbricks-c1-certificate-issuer`: Certificates/CertificateRequests in the cell only from ClusterIssuer `letsencrypt-workbricks-c1` (not created yet, so none at all today) | `infrastructure/workbricks-c1-operator/certificate-issuer-guard.yaml` |
| OR-11 | VAPs `workbricks-c1-{gateway-attachment,service-exposure,no-sa-token-secrets,scrape-scope,secret-store-scope,operator-owned}`: the paths other controllers would carry outside the cell | `infrastructure/workbricks-c1-operator/cell-admission-guards.yaml` |
| OR-12 | zot push user `workbricks-ci` (`workbricks/**`, no delete); Actions secrets on `cchifor/workbricks` | `ansible/roles/registry_zot/defaults/main.yml`, `docs/runbooks/registry-cache.md` |
| ADR 0051 | Image signing, vault side: transit keys `workbricks-c1-image` and `-standby` (the Job logs both public keys), k8s-auth roles `workbricks-c1-image-signer` (SA `workbricks-image-signer`, audience `openbao-workbricks-image-signer`) and `workbricks-release-secrets` (KV `af/workbricks/release/*`) | `infrastructure/security/openbao/workbricks-c1-provision-job.yaml` |
| ADR 0051 | Namespace `workbricks-release` for the image signer Job: PSA `restricted`, default deny, no `workbricks/cell` label; VAPs `workbricks-release-{workloads,tokens,no-sa-token-secrets,secret-stores,configmaps}` decide who may run pods, mint tokens, define secret stores or write ConfigMaps (the signer's code) there. **Cluster-wide:** `workbricks-release-secret-stores` also lets only Flux create a ClusterSecretStore or ClusterGenerator anywhere in the cluster (none existed when it merged); a future one from helm-controller, an operator or an impersonating Kustomization is refused until the policy says otherwise | `infrastructure/workbricks-release/`, `clusters/ai/workbricks-release.yaml` |
| ADR 0051 | Image admission: Kyverno `ImageValidatingPolicy` `workbricks-c1-images` (and `-ephemeral`, the same checks on the `pods/ephemeralcontainers` subresource) on every `workbricks/cell=c1` namespace: every container, init and ephemeral image (Pods, and the pod templates of Deployments, StatefulSets, DaemonSets, Jobs and CronJobs) is `registry.chifor.me/workbricks/{sandbox,sandbox-router}@sha256:` signed by the active or standby key (legacy `.sig`, offline), or, in `workbricks-c1-data` only, a digest on the policy's allowlist: the cell's database `registry.chifor.me/cloudnative-pg/postgresql:17.11@sha256:70664ebc…` (the CloudNativePG Cluster's `imageName`; the tag stays because CloudNativePG reads the major version from it), pooler `registry.chifor.me/cloudnative-pg/pgbouncer@sha256:9bce905b…` and object store `registry.chifor.me/rustfs/rustfs@sha256:9ca95595…`, third-party images pinned and reviewed, unsigned by design, through the zot mirror by digest (full digests in `policy/image-policy.yaml`, pinned by `scripts/tests/test_workbricks_c1_images.py`); one per-container exception (ADR 0051, decision 3 as amended): CloudNativePG's `bootstrap-controller` init container with an image on `cnpgImages`, in `workbricks-c1-data` only, in writes by the operator's ServiceAccount and the controllers acting for it. Its negative tests: one dry-run Job per cell namespace in `workbricks-release`, shipped by the `workbricks-release` Flux unit (its guards admit a Flux-written Job only from that unit; it depends on `workbricks-c1-images`, so the policies are in place first), as the reconciler (SA `workbricks-c1-images-test` holds one grant, impersonating it; **that is the reconciler's full write power in the cell**: only the runner's `dryRun=All` keeps the tests from storing anything, and `workbricks-release`'s guards decide who may run as the SA or mint its token), over the case list `cases.json` that CI's kind run (`.gitea/workflows/workbricks-c1-images.yaml`) also runs. Public keys: `docs/keys/workbricks-c1-image{,-standby}.pub` | `infrastructure/workbricks-c1-images/` (the policies in `policy/`), `clusters/ai/workbricks-c1-images.yaml`, `clusters/ai/workbricks-release.yaml` |
| OR-13 | Cilium socket LB pinned off | `kubernetes/infra/bootstrap/cilium-values.yaml` |
| interim | `*.c1.sandbox.chifor.me` reaches `sandbox-router` (`workbricks-c1`, 8080) through the edge proxy: the LAN admin tier only, no public record, cookies dropped both ways, until a cell Gateway replaces it. The cell's default-deny must admit `edge/edge-proxy` (`app.kubernetes.io/name: edge-proxy`) to the router's 8080 | `kubernetes/edge/hostnames.yaml` `sandbox-c1-apps`, `docs/runbooks/edge-ingress.md` § Workbricks Apps |

**Broken since 2026-10-24 (OR-11 deploy key, OR-12 Actions secrets):** `cchifor/workbricks` was recreated, and
both stayed on the renamed `cchifor/workbricks-old`, so `GitRepository` `workbricks-c1` is `Ready=False`. Fix steps:
[ailab#1415](https://git.chifor.me/cchifor/ailab/issues/1415). Do both before `workbricks-c1` is unsuspended.

**The OR-12 fix** sets the two Actions secrets on the new `cchifor/workbricks`. It is an owner operation
(repository admin), run with `scripts/gitea-owner-op.sh` and its preset `actions-secret-set.ops`, the value on
stdin (`docs/runbooks/owner-credentials.md` § "Other owner operations"). Run it from the MAIN ailab checkout on the
workstation: the age key is in its gitignored `_out/`, and kubectl needs the context `admin@ai`. The password comes
from `ansible/secrets/registry.sops.yaml`, key `registry_scoped_push_passwords` / `workbricks-ci` (the zot push user
of the table above), and goes straight from `sops` into the script. `REGISTRY_USERNAME` is not secret (it is
`workbricks-ci`), but it is set the same way.

**Do not set these until the release signer (#2683) and the Kyverno image policy are live and verified. CI's push
credential is acceptable only because admission refuses any image the in-cluster signer didn't sign (owner,
2026-12-25).**

"Live and verified" means, at the intended main revision `REV` (read-only; it must print `OK` and exit 0):

```bash
git fetch https://git.chifor.me/cchifor/ailab main && REV="$(git rev-parse FETCH_HEAD)"
python3 kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py --context admin@ai --revision "$REV"
```

`live_gate.py` requires the `workbricks-c1-images` Flux Kustomization (the policies) and the `workbricks-release`
one (it ships the Jobs) Ready for their current generation with `lastAppliedRevision` at `REV` (a delayed or failed
reconciliation leaves one at an older revision, and the gate fails), both ImageValidatingPolicies ready, CloudNativePG's
operator Deployment (`cnpg-system/cnpg-operator-cloudnative-pg`) with its `OPERATOR_IMAGE_NAME` on both policies'
`cnpgImages` and its ServiceAccount equal to their requester string, the ReplicaSet guard enforcing and every
ReplicaSet in `workbricks-c1-data` that carries `bootstrap-controller` created after it began to (each with replicas
above 0 with a template the live policy still admits; see the ReplicaSet check below), and the three Jobs Complete with a `RESULT` line that is `"ok": true`,
`"reasons_checked": true`, and whose `inputs` (the sha256 of `admission_cases.py`, `cases.json`, `image-policy.yaml` and `live-images.json` as
the Job mounted them) equal those files at `REV`. So the Jobs tested the policy that revision holds, not an older
one. Check this AND that the latest `workbricks-c1-images` CI run on main carries the artifact `workbricks-c1-images-kind` whose
`summary.json` is `"ok": true` (there, an unsigned image that the registry serves is refused, and a signed one is
admitted). Until a signed release exists, the live Jobs skip their signed admit cases (`signed-active`,
`signed-standby`): the registry serves no workbricks image, so live proves the refusals and the kind run proves the
rest. The allowlist's case `allowlisted-digests` (admitted in `workbricks-c1-data`, refused with `[digest]` in the
other cell namespaces) runs live: Kyverno never fetches a reference outside
`registry.chifor.me/workbricks/`, so it needs no served image. The Jobs check each denial's REASON
(`--check-reasons`): a case passes only on its own `reason` in `cases.json`, the policy rule's whole validation
message (pinned to `policy/image-policy.yaml` by `scripts/tests/test_workbricks_c1_images.py`, so a changed message
fails CI, not the cell) or RBAC's exact forbidden text. Any other reason fails it. Kyverno fetches every
`registry.chifor.me/workbricks` image before its rules run, so a case holding a reference that `live-images.json`
declares `unserved` is refused "for a missing image": that proves the refusal, not the rule, and the case is `skip`
("unprovable", listed in `RESULT` `reasons_unproven`), never `pass`. So is a refusal case whose signed helper image
the runner lacks: the helper falls back to the unsigned image, whose container alone draws a signature refusal (or
its own missing image), so `init-container` and `pod-init-unsigned` prove their init container only with a signed
helper. A declared-unserved reference refused by a rule
fails (the declaration is stale), and so does a served one refused for a missing image, any other Kyverno error
(registry unreachable, auth, a CEL error) and a 404 from anything but the registry's manifest lookup of that
reference. A
change to `policy/image-policy.yaml` (keys, allowlist, rules) re-runs the three Jobs once Flux applies it; `live_gate.py`
is what shows that it has.

**The ReplicaSet guard is verified enforcing before the bootstrap-controller exception (#2732) merges.** The
ValidatingAdmissionPolicy `workbricks-c1-data-replicasets` (`policy/replicaset-guard.yaml`, in the
`workbricks-c1-images` unit; ADR 0051, decision 3) admits a ReplicaSet in `workbricks-c1-data` whose template carries an
init container named `bootstrap-controller` only from the deployment-controller (an UPDATE of one that already carried
it also from the replicaset-controller and the garbage collector); Kyverno never sees a ReplicaSet (its
`resourceFilters` drop them). It ships alone, ahead of the exception that relies on it. Once Flux has applied it, and
before the exception's PR merges, the operator confirms all four (read-only, the third a server dry run; bash or zsh):

```bash
k() { kubectl --context admin@ai "$@"; }
# 1. the binding enforces: prints  workbricks-c1-data-replicasets ["Deny"]
k get validatingadmissionpolicybinding workbricks-c1-data-replicasets -o jsonpath='{.spec.policyName} {.spec.validationActions}{"\n"}'
# 2. the policy is type-checked: two equal generations, and no expressionWarnings
k get validatingadmissionpolicy workbricks-c1-data-replicasets -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.status.typeChecking}{"\n"}'
# 3. a carrying ReplicaSet is refused: prints the guard's message (nothing printed = not enforcing)
k -n workbricks-c1-data create --dry-run=server -o name -f - <<'EOF' 2>&1 | grep -F 'comes only from the deployment-controller'
{"apiVersion": "apps/v1", "kind": "ReplicaSet", "metadata": {"name": "guard-probe"}, "spec": {"replicas": 0,
 "selector": {"matchLabels": {"guard-probe": "x"}}, "template": {"metadata": {"labels": {"guard-probe": "x"}},
 "spec": {"initContainers": [{"name": "bootstrap-controller", "image": "busybox"}], "containers": [{"name": "c", "image": "busybox"}]}}}}
EOF
# 4. none is stored: prints  true  and exits 0; a failed read or a carrying ReplicaSet exits non-zero
rs="$(k -n workbricks-c1-data get replicasets -o json)" && jq -e '[.items[]
  | select(any(.spec.template.spec.initContainers[]?; .name == "bootstrap-controller")) | .metadata.name]
  | if length == 0 then true else error("carrying bootstrap-controller: \(join(", "))") end' <<<"$rs"
```

Each must read as its comment says; the fourth must also exit 0 (`echo $?` right after it): an empty answer from a
failed read is not an empty namespace. No ReplicaSet there may carry the init container, also none scaled to 0 (one
stored before the guard never met it). A ReplicaSet the fourth names is deleted by hand, reviewed, before the exception
merges. A dev worker cannot read `workbricks-c1-data`, so the operator runs these. Later, a write refused with the
guard's message is the guard working: that ReplicaSet was not made by the deployment-controller.

**The allowlist's third-party images come through the mirror, by digest.** The cell's data runs RustFS
(`registry.chifor.me/rustfs/rustfs`, under the docker.io sync allowlist's `rustfs/**`) and CloudNativePG: the database
(`cloudnative-pg/postgresql`) and the pooler (`cloudnative-pg/pgbouncer`). The two CloudNativePG names are in zot's
one `ghcr.io` sync entry (`ansible/roles/registry_zot`), which a `just registry` run applies with a zot
restart (see condition 3 below). The allowlist takes a digest only once that digest answers 200 through the mirror.
Check it with a GET, which starts zot's on-demand sync of a digest it has never served (a GET is also what refreshes the
digest's last-pull time): `curl -sS -o /dev/null -w '%{http_code}\n' -H 'Accept: application/vnd.oci.image.index.v1+json,
application/vnd.oci.image.manifest.v1+json' https://registry.chifor.me/v2/<repository>/manifests/sha256:<hex>`. The
digest to check and to allowlist is the one the cell's manifest names, the multi-platform index, never a per-platform
manifest. These repositories fall under the retention catch-all, which keeps untagged manifests, so a digest pulled
without a tag is not collected.

**Upgrading the CloudNativePG operator (the platform repository's `cnpg-operator` HelmRelease):** first add the new
`OPERATOR_IMAGE_NAME` string to `cnpgImages` in both policies (`policy/image-policy.yaml`) and merge it, then upgrade the
operator, then remove the old string; otherwise every pod the new operator makes there is refused with `[digest]`.
Remove the old string only when nothing in `workbricks-c1-data` names it any more, templates included: no Pod, no
Deployment (also one scaled to zero), no ReplicaSet (also an old one kept for a rollback) and no Job (also a suspended
one); `$K -n workbricks-c1-data get pods,deployments,replicasets,jobs -o json | grep -c '<old string>'` must read 0. A
template that still names it is refused when it next makes a pod (a scale-up, a resume, a rollback), and so is
every later UPDATE of an object that still carries it (the job-controller's job-tracking finalizer removal, so that Job
never completes; the deployment-controller's update of the Pooler Deployment). `live_gate.py` prints a `NOTE:` for each
string on `cnpgImages` that is not the live `OPERATOR_IMAGE_NAME`, until it is removed. To roll the
operator back, first put the old string back on `cnpgImages` (merged, applied, `live_gate.py` green), then roll back.

**The ReplicaSet check: the bootstrap-controller exception may be relied on only once it passes, and the cell's unit
`workbricks-c1` stays suspended until then** (it is suspended today; ADR 0051, decision 3 as amended). The policies
trust the replicaset-controller's pods in `workbricks-c1-data` because a ReplicaSet there that carries the init
container is admitted only as the deployment-controller's write: the ReplicaSet guard above, merged and verified
enforcing before the exception. A ReplicaSet stored before the guard took effect never met it, and an ownerReference
proves nothing (whoever wrote it could set a real Deployment's name and uid by hand). So `live_gate.py` takes the
guard's own word, by time: it reads the guard's ValidatingAdmissionPolicy and binding (a missing one is a read
failure, exit 2) and requires them enforcing (binding `validationActions: [Deny]` for that policy, not narrowed; policy
`failurePolicy: Fail`, its current generation type-checked without warnings), and every ReplicaSet in
`workbricks-c1-data` that carries an init container named `bootstrap-controller`, also one scaled to 0 (a `/scale`
request does not reach the guard), created more than 60 seconds after the later `creationTimestamp` of the two (the API
server enforces a new policy once its informer has it). On the first run there is none, which is the expected state:
**before the exception's PR merges, the operator confirms the guard enforcing and that `workbricks-c1-data` holds no
ReplicaSet carrying `bootstrap-controller`, also none scaled to 0** (the four commands under "The ReplicaSet guard is
verified enforcing" above). Re-creating the guard moves that time forward, so a ReplicaSet made while it was gone
fails. A ReplicaSet that fails it is deleted (by hand, reviewed; a Deployment's is re-created by the
deployment-controller, under the guard) before the unit is unsuspended. The operator runs this check: `live_gate.py
--context admin@ai` reads that namespace's ReplicaSets and the guard, and a dev worker cannot read
`workbricks-c1-data`. A write refused with "A ReplicaSet in workbricks-c1-data that carries the init container
bootstrap-controller comes only from the deployment-controller" is the guard working: that ReplicaSet was not made
for the operator's Deployment.

**Retire an admitted value only after every ReplicaSet that carries it has scaled to 0.** No ReplicaSet write is
image-checked (Kyverno never sees one, and the guard checks no image), so a rollout's scale-down of the OLD
ReplicaSet never stalls. But the replicaset-controller's pods are: removing a `cnpgImages` string, an allowlist digest
or a signing key while a ReplicaSet with replicas still carries it (for a key: images signed by that key alone) gets
its next pod refused (`[digest]`, or `[signature]` for a key), so a pod lost to a node drain or an eviction is not
replaced. The order: add the new value next to the old one (a second `cnpgImages` string or allowlist digest; for a
key, the active/standby overlap the attestors already have: sign with the other key first), roll out, wait until
every ReplicaSet that carries the old value reads 0 in both `spec.replicas` and `status.replicas`
(`$K -n <namespace> get replicasets -o json`), then remove it. `live_gate.py` fails for a ReplicaSet in
`workbricks-c1-data` with replicas above 0 whose template the live policy no longer admits: it re-evaluates the
`[annotation]` and `[digest]` rules from the live policy's own allowlist, `cnpgImages` and pattern. The `[signature]`
rule needs the registry, so check a key's retirement by hand. Putting the old value back (merged, applied) lets the
replicaset-controller make the missing pods again.

**workbricks-release not Ready: check the dependencies and the three Jobs' RESULT first.** `workbricks-release` depends
on `workbricks-c1-images` (so on `platform-kyverno`) and on `workbricks-c1-operator`, and while one of them is broken Flux
stops reconciling `workbricks-release`, its admission guards included; a failed Job (a case admitted that must be
refused) leaves it not Ready too.

```bash
K="kubectl --context admin@ai"
$K -n flux-system get kustomization workbricks-release workbricks-c1-images platform-kyverno workbricks-c1-operator
$K -n workbricks-release get jobs -l app.kubernetes.io/name=workbricks-c1-images-test
for j in c1 data sandbox; do $K -n workbricks-release logs job/workbricks-c1-images-test-$j | grep '^RESULT '; done
```

Failure mode, by design: the policy fails closed on every UPDATE of a cell Pod too. A label or annotation patch, a
finalizer or ownerReference change by a controller or the garbage collector re-verifies the Pod's
`registry.chifor.me/workbricks` images, so while the registry is unreachable, or after a signature is pruned or a key
leaves the attestors, those writes to running pods are refused (each may wait the 15 s webhook timeout); for
example a Pod with a finalizer stays Terminating. The pods keep running and their status updates are not matched.
Recovery is to restore the registry or the signature, never to relax the policy. The kind run measures this
(`registry-down.json` in its artifact).

**The REGISTRY_* step needs more than the live gate.** The gate above stays green while a reason is unprovable live.
Setting `REGISTRY_USERNAME`/`REGISTRY_PASSWORD` also requires the signature rule proven live: `unsigned-digest`,
`statefulset-unsigned` and `daemonset-unsigned` must read `pass`, not `skip`, in all three Jobs, at the current
policy and test-input revision, with both policies in Deny mode. It must print `OK` and exit 0 (an empty or
malformed `--require-pass`, such as an unset variable, is a usage error, exit 2):

```bash
python3 kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py --context admin@ai --revision "$REV" --require-pass unsigned-digest,statefulset-unsigned,daemonset-unsigned
```

The three cases are on the `unsigned` role. Since the owner's go (2026-12-29) it is served: busybox 1.38.0's
linux/amd64 image manifest, `sha256:60b3536cdae28c42a469bc8291dbedbf721fee7507b4ddb0f6e1b8a79e88e339`, the linux/amd64
entry of the index
`sha256:850f8d5ddea5167d5818f023fbbf809d9dcffc9d3c844e597e26b27b401ab7d5` (`BUSYBOX_IMAGE` in
`scripts/tests/test-workbricks-c1-images-kind.sh`). It is copied by digest and untagged into
`registry.chifor.me/workbricks/sandbox`, where nothing signs it, and it is off `live-images.json`'s `unserved` list.
Kyverno can fetch it there, so each case reaches the signature rule. While `unserved` listed it, the cases were
skipped. Only a unit repository (`workbricks/sandbox` or `sandbox-router`) reaches the signature rule: an image in any
other repository is refused by the digest rule first, so those cases would fail.

**The copy comes first.** It must answer 200 before `live-images.json` names it served, because a served role that
Kyverno refuses for a missing image fails. It is one push as `workbricks-ci`, which can create but not delete under
`workbricks/**`, run on dev-operator (never the owner's workstation). `crane copy` writes the manifest's bytes
unchanged, so the digest holds; a `docker pull` and `docker push` may rewrite the manifest and change it. Then read it
back, anonymously:

```bash
D=sha256:60b3536cdae28c42a469bc8291dbedbf721fee7507b4ddb0f6e1b8a79e88e339
export DOCKER_CONFIG="$(mktemp -d)"   # the login stays in this shell's own configuration
SOPS_AGE_KEY_FILE=kubernetes/infra/_out/age.agekey \
  sops -d --extract '["registry_scoped_push_passwords"]["workbricks-ci"]' ansible/secrets/registry.sops.yaml \
  | crane auth login registry.chifor.me -u workbricks-ci --password-stdin
crane copy "mirror.gcr.io/library/busybox@$D" "registry.chifor.me/workbricks/sandbox@$D"   # by digest, no tag
rm -rf "$DOCKER_CONFIG"; unset DOCKER_CONFIG
R=https://registry.chifor.me/v2/workbricks/sandbox
curl -sSI -H 'Accept: application/vnd.oci.image.manifest.v1+json' "$R/manifests/$D" | head -1   # status 200
curl -sS "$R/manifests/$D" -H 'Accept: application/vnd.oci.image.manifest.v1+json' | sha256sum  # the digest, 610 bytes
curl -sS "$R/tags/list" | grep -c "sha256-${D#sha256:}.sig"    # 0: no signature tag
curl -sS "$R/referrers/$D"                                     # "manifests":[]: nothing attached
for k in workbricks-c1-image workbricks-c1-image-standby; do    # each: "no signatures found", rc 10
  cosign verify --key "kubernetes/apps/infrastructure/workbricks-release/keys/$k.pub" --insecure-ignore-tlog \
    "registry.chifor.me/workbricks/sandbox@$D"; echo "rc=$?"
done
```

Read back 2027-01-01 about 13:40Z: 200, `application/vnd.oci.image.manifest.v1+json`, 610 bytes whose sha256 is the
digest; no tag in the repository and no referrers. **If the digest ever stops answering 200** (a registry rebuild, a
retention change), put `unsigned` back on `unserved`, or copy it again, in the change that notices it: otherwise the
three cases fail as missing-image.

**Taking `unsigned` off `unserved` also runs cases beyond the three.** `set-image-unsigned`, `pre-annotated`,
`cronjob-foreign-init` and the two `cnpg-reconciler` cases stop being skipped too. The multi-image ones pass only if
Kyverno reports the first failing rule, which the kind run shows (`cnpg-operator-unsigned-main`) and no live run has
yet. If one of them fails live, its Job fails, `workbricks-release` is not Ready (nothing outside it is affected), and
`live_gate.py` fails, because it needs every Job Complete with an ok RESULT. The REGISTRY_* step then waits for a
follow-up that corrects that case's expected reason in `cases.json`, proven on kind. Never put `unsigned` back on
`unserved` to hide such a failure.

A wrong-key signature and the admission of a signed image are proven on kind only (the CI artifact above), never live.

```bash
printf workbricks-ci | scripts/gitea-owner-op.sh scripts/owner-ops/actions-secret-set.ops \
  --var REPO=workbricks --var SECRET=REGISTRY_USERNAME --execute
SOPS_AGE_KEY_FILE=kubernetes/infra/_out/age.agekey \
  sops -d --extract '["registry_scoped_push_passwords"]["workbricks-ci"]' ansible/secrets/registry.sops.yaml \
  | scripts/gitea-owner-op.sh scripts/owner-ops/actions-secret-set.ops \
      --var REPO=workbricks --var SECRET=REGISTRY_PASSWORD --execute
```

Run each without `--execute` first. The dry run prints `stdin-secret: 13 bytes read` for the user name and the
password's length for the other; an empty pipe (a `sops` error, say) exits 2 before anything is called. Each call
answers 201 when it creates the secret and 204 when it replaces it. Nothing can read a secret back: the next
image-publishing run of `cchifor/workbricks` proves the login. The OR-11 deploy key is the other half of #1415.

Paths under `infrastructure/` and `clusters/` are relative to `kubernetes/apps/`. The CRDs cannot be a
HelmRelease: Helm's release Secret would exceed the 1 MiB object limit (about 2.5 MB of CRDs). Flux units:
`workbricks-c1-operator`, `workbricks-c1-gateway`, `envoy-gateway-crds-upstream`, `workbricks-c1-git-auth`,
`agent-sandbox-admission`, `agent-sandbox` and the cell's own `workbricks-c1` (`kubernetes/apps/clusters/ai/`).

## Verify

```bash
K="kubectl --context admin@ai"
$K get ns -l workbricks/cell=c1                               # 3 namespaces
$K get resourcequota -A -l workbricks/cell=c1                 # compute + priority-guard per namespace
$K get priorityclass workbricks-low
$K get crd | grep gateway.envoyproxy.io                       # 8 CRDs
$K get crd sandboxes.agents.x-k8s.io                          # agent-sandbox core (ADR 0050)
$K -n agent-sandbox-system get deploy agent-sandbox-controller  # 1/1 (once unsuspended)
$K -n agent-sandbox-system get pods -l app=agent-sandbox-controller -o wide  # an agent-pool node, never talos-cp* or relay-worker-1
$K get validatingadmissionpolicybinding agent-sandbox-placement agent-sandbox-no-volume-sources
$K auth can-i create pods -n default --as=system:serviceaccount:agent-sandbox-system:agent-sandbox-controller  # no
$K get gatewayclass workbricks-c1                             # Accepted once the cell's controller runs
$K auth can-i create tokenreviews --as=system:serviceaccount:workbricks-c1:gatekeeper   # yes
$K auth can-i update gatewayclasses/traefik --as=system:serviceaccount:workbricks-c1:envoy-gateway  # no
$K -n flux-system get kustomization workbricks-c1                   # suspended until deploy/cells/c1 exists
R=system:serviceaccount:flux-system:workbricks-c1-reconciler
$K auth can-i create deployments -n workbricks-c1 --as=$R             # yes
$K auth can-i create deployments -n default --as=$R                   # no
$K auth can-i update resourcequotas -n workbricks-c1 --as=$R          # no
$K auth can-i escalate roles -n workbricks-c1 --as=$R                 # no
$K auth can-i create sandboxes.agents.x-k8s.io -n workbricks-c1-sandbox --as=$R  # yes
$K auth can-i create sandboxes.agents.x-k8s.io -n workbricks-c1 --as=$R          # no
$K auth can-i create pods --subresource=proxy -n workbricks-c1-sandbox --as=$R   # yes
$K auth can-i get ciliumnetworkpolicies.cilium.io/cell-default-deny -n workbricks-c1-sandbox --as=$R     # yes
$K auth can-i delete ciliumnetworkpolicies.cilium.io/cell-default-deny -n workbricks-c1-sandbox --as=$R  # no
$K auth can-i create ciliumnetworkpolicies.cilium.io -n workbricks-c1-sandbox --as=$R                   # no
for ns in workbricks-c1 workbricks-c1-data workbricks-c1-sandbox; do for v in create patch delete; do $K auth can-i $v ciliumnetworkpolicies.cilium.io -n $ns --as=$R; done; done  # no x9
$K get ciliumnetworkpolicies -A -l workbricks/cell=c1    # cell-default-deny, sandbox-kube-apiserver, kube-apiserver
S=system:serviceaccount:workbricks-c1:sandbox
$K auth can-i list nodes --as=$S                                       # yes
$K auth can-i get runtimeclasses.node.k8s.io/gvisor --as=$S            # yes
$K auth can-i get runtimeclasses.node.k8s.io/relay-gvisor --as=$S      # no
# ADR 0051: the image keys' public keys (PEM, public), from the provision Job's last run
$K -n openbao logs job/openbao-workbricks-c1-provision | sed -n '/^--- public keys of workbricks-c1-image/,/^--- end public keys/p'
$K -n workbricks-release create token workbricks-image-signer          # refused by workbricks-release-tokens
$K -n openbao logs job/openbao-workbricks-c1-provision | grep 'registry copy'   # written / unchanged, never a value
# The provision Job re-runs by itself when its script changes: checksum/provision-script on its pod template
# follows the script, and Flux re-creates the Job. This prints the value git holds once Flux has applied it:
$K -n openbao get job openbao-workbricks-c1-provision -o jsonpath='{.spec.template.metadata.annotations.checksum/provision-script}{"\n"}'
# FALLBACK, if a change has still not re-run it (or to re-run it now): delete the finished Job, then reconcile.
#   $K -n openbao delete job openbao-workbricks-c1-provision && flux reconcile kustomization openbao --with-source
```

## Before the cell is operational (ADR 0050)

The Sandbox runtime counts as operational only when all three steps pass, in this order (ADR 0050, Rollout).
`$K` is the one from Verify. Each probe is a server-side dry run, so nothing is created.

1. **Before `agent-sandbox` is unsuspended:** the admission unit is Ready, both bindings exist, and a
   snapshot-restore PVC in the instance namespace is refused. This probe needs no CRD. Passed on 2026-12-25
   at 16:55:54Z (main 3e9ce9c4): the snapshot-restore and the clone PVC were both denied by
   `agent-sandbox-no-volume-sources`. The control, a plain PVC, is refused by the namespace's quota
   (`persistentvolumeclaims: 0`, `requests.storage: 0`), and that is by design: a Workbricks instance is
   ephemeral, with a read-only root filesystem and a bounded `ephemeral-storage` limit, and asks for no volume.
   A change that gives Sandboxes volumes needs a reviewed quota change first.
2. **After the unsuspend** (the CRD now exists, and the policies were enforcing before it appeared): one
   valid Sandbox is admitted, and each forbidden one is refused.
3. **The cell's identities reach Sandboxes in `workbricks-c1-sandbox` only.** Every line must print `ok`.
   - The reconciler's grant is #2677.
   - The `sandbox` ServiceAccount's grant is the Role that the cell's sandbox chart renders, so its `yes`
     lines pass only once the cell's own unit has deployed that chart.

```bash
# 1. Admission first (before the unsuspend)
$K -n flux-system get kustomization agent-sandbox-admission         # Ready=True
$K get validatingadmissionpolicybinding agent-sandbox-placement agent-sandbox-no-volume-sources
echo '{"apiVersion":"v1","kind":"PersistentVolumeClaim","metadata":{"name":"probe","namespace":"workbricks-c1-sandbox"},"spec":{"accessModes":["ReadWriteOnce"],"resources":{"requests":{"storage":"1Gi"}},"dataSourceRef":{"apiGroup":"snapshot.storage.k8s.io","kind":"VolumeSnapshot","name":"probe"}}}' \
  | $K apply --dry-run=server -f -                                    # denied by agent-sandbox-no-volume-sources

# 2. Sandbox probes (after the unsuspend). sb <namespace> <pod spec fields> [<Sandbox spec fields>]
sb() { echo "{\"apiVersion\":\"agents.x-k8s.io/v1beta1\",\"kind\":\"Sandbox\",\"metadata\":{\"name\":\"probe\",\"namespace\":\"$1\"},\"spec\":{\"podTemplate\":{\"spec\":{$2\"containers\":[{\"name\":\"c\",\"image\":\"busybox\"}]}}${3:-}}}" | $K apply --dry-run=server -f -; }
sb workbricks-c1-sandbox '"runtimeClassName":"gvisor",'                 # created (server dry run)
sb default               '"runtimeClassName":"gvisor",'                 # denied: only in workbricks-c1-sandbox
sb workbricks-c1-sandbox ''                                            # denied: must set runtimeClassName gvisor
sb workbricks-c1-sandbox '"runtimeClassName":"kata",'                   # denied: must set runtimeClassName gvisor
sb workbricks-c1-sandbox '"runtimeClassName":"gvisor","nodeName":"x",'  # denied: may not pin a node
sb workbricks-c1-sandbox '"runtimeClassName":"gvisor",' ',"volumeClaimTemplates":[{"metadata":{"name":"d"},"spec":{"accessModes":["ReadWriteOnce"],"resources":{"requests":{"storage":"1Gi"}},"dataSource":{"kind":"PersistentVolumeClaim","name":"x"}}}]'  # denied: no clone

# 3. The cell's identities: Sandbox verbs in workbricks-c1-sandbox = yes, in workbricks-c1 and workbricks-c1-data = no
for who in flux-system:workbricks-c1-reconciler workbricks-c1:sandbox; do
  for verb in get list create patch delete; do
    for ns in workbricks-c1-sandbox workbricks-c1 workbricks-c1-data; do
      want=no; [ "$ns" = workbricks-c1-sandbox ] && want=yes
      got=$($K auth can-i "$verb" sandboxes.agents.x-k8s.io -n "$ns" --as="system:serviceaccount:$who")
      [ "$got" = "$want" ] && echo "ok   $who $verb $ns $got" || echo "FAIL $who $verb $ns: $got, want $want"
    done
  done
done
```

## ADR 0051: the signer's registry password has four homes

The image signer pushes signatures as the zot user `workbricks-ci`, so its password lives in four places:

| Home | Set by |
| --- | --- |
| SOPS `registry_scoped_push_passwords[workbricks-ci]` (`ansible/secrets/registry.sops.yaml`), zot's htpasswd | the operator; `just registry` applies it |
| OpenBao `af/estate/registry` field `workbricks_ci_password` (the escrow) | the operator |
| Actions secret `REGISTRY_PASSWORD` on `cchifor/workbricks` | the operator |
| OpenBao `af/workbricks/release/registry` field `password`, readable by C7 (`workbricks-release-secrets`) | **DERIVED**: the provision Job copies it from `af/estate/registry` (section 7). Never set it by hand: the next run puts the source back |

**One object in the cluster reads the copy:** ExternalSecret `workbricks-release-registry`
(`workbricks-release/credentials/secrets.yaml`), added by the unsuspend PR. It was HELD until then: the copy already
existed, so the ExternalSecret goes Ready about a minute after it merges and puts `workbricks-ci`'s password, write on
`workbricks/**`, in the cluster, which is why the unsuspend PR merges only after condition 10. `RegistryCredential` in
`scripts/tests/test_workbricks_image_signer.py` fails while anything else in the repository makes that Secret or
reads the copy.

The copy exists because a KV policy grants a whole secret, and `af/estate/registry` also holds the global
`ci` password: no role in `workbricks-release` may read it. To rotate: set the new password in SOPS, run
`just registry`, write it to `af/estate/registry` (`printf '%s' "$NEW" | bao kv patch -mount=af
estate/registry workbricks_ci_password=-`) and to the Actions secret. The copy follows on the provision
Job's next run (Flux re-creates the Job a day after it finished). To follow at once, delete the finished
Job (`$K -n openbao delete job openbao-workbricks-c1-provision`) and reconcile the `openbao` Kustomization;
the log then says `registry copy ... rewritten`. A run whose source field is missing or empty fails and
leaves the copy as it was. Every write of the copy is check-and-set on the version the run read: a copy
whose current version was deleted (`bao kv delete`) or destroyed gets a new version, and a run that
cannot read the copy's metadata fails rather than overwrite a document it did not read.

## ADR 0051: the image signer

CronJob `workbricks-image-signer` in `workbricks-release` (`infrastructure/workbricks-release/signer-cronjob.yaml`,
the checks in `signer.py` beside it). Every 10 minutes its Job takes the oldest push run of Workbricks' `release.yml`
on main, among the newest 20, whose job `build` succeeded and whose images carry no signature that verifies under the
pinned keys (`keys/`). It signs that run only if:

- its commit is on main's first-parent chain;
- the commit is a merge of a PR whose head is its second parent, merged by a review bot or the owner;
- both review bots approved that head;
- main's protection is no weaker than the pinned form;
- the build's log has exactly one `IMAGE`/`MANIFEST` pair per unit, with the commit as each manifest's revision;
- the registry serves each digest.

It then logs in to OpenBao (role `workbricks-c1-image-signer`, the pod's projected token), checks that the vault's
public keys are the pinned ones, and runs Workbricks' `publish_image.py sign`. It fetches that script and the modules
it loads at the commit `signer.py` pins, runs it only if each file's sha256 matches and the script loads, and revokes
its token at the end. One run signs at most one release, so one token covers it: 13 uses, 5 per unit plus 3 (measured;
the role's `token_num_uses`). A token that allows fewer uses than the run needs, or more than one run of both units
needs (13), is refused before anything is signed. A digest counts as signed only when its attestation is of that
run's build manifest. The script keeps its own time budget (420 s) inside the Job's `activeDeadlineSeconds` (540 s),
so the revoke and the JSON line always happen. A refused run, whatever the error, is in the Job's JSON line, and the
Job fails, until a newer run is signed or found signed: the refusal then carries `"supersededBy": <that run>` and no
longer fails the Job. So a release refused for good (an unreviewed merge, say) fails the Job until the next release is
signed, not on every schedule while it stays among the newest 20. A failed signing attempt, a short time budget or a
check before the runs (protection, a listing) always fails the Job.

The C6 and C7 rows below are Flux unit `workbricks-release-credentials` (`workbricks-release/credentials/`,
`wait: false`), not `workbricks-release`: the forge ExternalSecret is not Ready until C6 exists, and that unit waits
for health. C5's ExternalSecret joined that unit in the unsuspend PR.

| Credential | Where |
| --- | --- |
| C5, registry login `workbricks-ci` | ExternalSecret `workbricks-release-registry`, from `af/workbricks/release/registry` `password` (the derived copy above), added by the unsuspend PR (held until then) |
| C6, forge reader `workbricks-release-reader` (`read:repository` only, read collaborator on `cchifor/workbricks` only; the signer refuses a credential that can push to or administer that repository) | ExternalSecret `workbricks-release-forge`, from `af/workbricks/release/forge` `token`, written by CronJob `openbao/workbricks-release-forge-store` from the operator's seed (below) |
| C7, the store's login | SecretStore `workbricks-release-store`, SA `release-secrets`, audience `openbao-workbricks-release-secrets` |

**It ran suspended until all of these held; the unsuspend PR sets `suspend: false`, and merges only once they all
hold. Re-suspend it (`suspend: true`, a reviewed change) if one stops holding:**

1. Workbricks P1 (the `publish_image.py` build-push/sign split, workbricks#754, which replaced #746) and
   `release.yml` are on main. `signer.py`'s `PIN` names #754's merge commit on main (`1a04de24`, merged
   2026-12-26), with `publish_image.py`'s sha256 at that commit. It is the only file pinned: since #754, `sign`
   imports no repository module and runs only isolated (`python3 -I <script>`, the signer's command line). P1's
   `sign` subcommand signs in cosign's legacy format (`LEGACY_FORMAT`), which admission needs, and requires
   `PUBLISH_REGISTRY` (the CronJob and `signer.py` both name `registry.chifor.me/workbricks`). When the pinned code
   changes, measure the vault requests per unit again (`USES_PER_UNIT`; condition 6's check measures them).
2. The cell's ImageValidatingPolicy (PR ii) is live and refused an unsigned image.
3. A `just registry` run has applied the `ghcr.io` sync entry (`sigstore/cosign/cosign` only), so the init
   container's image comes through the mirror. **Since #2688 merged (2026-12-26), the NEXT `just registry` run
   restarts zot, whether or not `registry_zot_config_allow_restart` is set**, whoever runs it and for whatever
   change: the config helper's `classify()` returns `restart` for any difference under `extensions.sync` (a sync
   entry is not on `zot-config-apply.py`'s `RELOADABLE` list), as for ADR 0050's `registry.k8s.io` entry. The flag
   does not decide that restart. It only turns a reload the same run cannot prove (`blocked`: a detached watch, a
   broken live config; or an htpasswd change it cannot prove) into that same restart instead of failing the play. So
   give the operator's 10-minute notice before ANY `just registry` run after #2688, and run it as ADR 0050 did, `just
   registry -e registry_zot_config_allow_restart=true` (the `registry` recipe passes its arguments on since
   #2693): pulls and pushes fail for about 43 s while zot rebuilds its metaDB. That first run is probably the
   one for #2710 (relay/vm-guest), not one for this unit: whichever change it is for, it restarts zot and applies
   this entry too. The operator plans ONE run, with notice, after the owner's answer, and every registry change
   merged by then (#2685's `accessControl`, a reload on its own, and #2710's) goes in it: one restart applies them
   all. Then check the pinned digest answers 200 through the mirror:
   `curl -sSI -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json'
   https://registry.chifor.me/v2/sigstore/cosign/cosign/manifests/sha256:3b1a2e2742351ab440255626f079a337e6c263249644800a52f5eaa389a5b730`.
4. C6 exists and ExternalSecret `workbricks-release-forge` is `Ready` (unit `workbricks-release-credentials`). The
   unsuspend PR adds ExternalSecret `workbricks-release-registry` to that unit and flips the held check to
   `RegistryCredential` (that ExternalSecret the one producer and reader); after it merges, that ExternalSecret is
   `Ready` too before the first scheduled Job.
5. The provision Job has run with `token_num_uses=13`.
6. `WORKBRICKS_GIT=<clone> bash scripts/tests/test-workbricks-signer-offline.sh` passes for the `PIN` and the cosign
   digest being unsuspended (its docker network is 10.251.151.0/24; on a host where something else holds that, set
   `WB_OFFLINE_SUBNET` to a free 10.251.x.0/24). The policy lets the pod reach DNS, OpenBao, the forge and the
   registry only, so a cosign call that fetched the Sigstore TUF root, Rekor or Fulcio would hang to its timeout and
   nothing would be signed. The check runs PIN's `publish_image.py sign` and `signer.py`'s verifies with every other
   packet dropped, and fails on any DNS query or dropped packet. It signs what release.yml's build pushes since #754:
   an image whose config label `org.workbricks.build-manifest` is the hash of its canonical build manifest, with
   `PUBLISH_REGISTRY` set, through a token of the signer role's policy (read from the provision Job). That `sign`
   must spend exactly `USES_PER_UNIT` vault uses, and three refusals must cost none: a manifest the label does not
   name, one not in its canonical form, and a `PUBLISH_REGISTRY` that is not the image's. It passed on 2026-12-26
   for PIN `1a04de24` and cosign v3.1.3 (`3b1a2e27`): one unit's `sign` spent 5 uses, `USES_PER_UNIT`.
7. One end-to-end sign and one more signer pass, with egress limited to this NetworkPolicy's destinations
   (`signer-network-policy.yaml`: DNS, OpenBao, the forge, the registry) and nothing else, at the `PIN` and images
   being unsuspended: `signer.py` itself, not only cosign, lists the forge, reads the registry, logs in to the vault,
   signs one reviewed release through `publish_image.py sign` and revokes its token (`"signed"`), and the next pass
   finds that release signed (`"skipped"`, its verifies pass) and exits 0. Condition 6 covers cosign's part of this
   (sign, attest and the verifies with every other packet dropped); this one adds the signer's own forge, registry
   and vault calls and the policy's real destinations. The unsuspend PR records both JSON lines.
8. The signer reads the forge over an authenticated, encrypted channel: TLS to the forge, verified against the ailab
   CA. Pod traffic between nodes crosses the LAN unencrypted (Cilium runs without encryption), so a plain-HTTP read
   with the C6 token in the request would let anyone with L2 access to the nodes' segment present an unreviewed run
   as reviewed, and the signer would sign it (ADR 0051, R7). The signer reads runs, job logs, PRs, reviews and main's
   branch protection from the forge's in-pod TLS listener, `https://gitea-tls.gitea.svc.cluster.local:3443`
   (`apps/gitea/internal-tls.yaml`, ailab#3025: a Caddy sidecar in the forge's pod with a certificate from
   ClusterIssuer `ailab-ca`, proxying to the pod's loopback), with `FORGE_CACERT` the ailab root
   (`ansible/roles/openbao_agent/files/ailab-root-ca.crt`; the CronJob mounts the ca.crt of a certificate the same
   issuer made). `signer.py` refuses an http `FORGE_URL` or an empty `FORGE_CACERT` before it reads the token, and
   trusts no system CA; the egress reaches the forge's pods on 3443 only. Check the listener before the signer
   depends on it: `$K -n gitea get certificate gitea-tls` is Ready; with `$K -n gitea port-forward svc/gitea-tls
   3443:3443` running, `curl -sS --cacert ansible/roles/openbao_agent/files/ailab-root-ca.crt --resolve
   gitea-tls.gitea.svc.cluster.local:3443:127.0.0.1 -o /dev/null -w '%{http_code}\n'
   https://gitea-tls.gitea.svc.cluster.local:3443/api/healthz` answers 200, and the same without `--cacert` fails
   verification.
9. ConfigMaps in `workbricks-release` come only from Flux (VAP `workbricks-release-configmaps`; `kube-root-ca.crt`
   also from the controller-manager's root-ca-cert-publisher): the signer's code and pinned keys are a ConfigMap,
   so whoever writes one there chooses what runs with the signing token. Check it is live: this must be refused
   with "ConfigMaps in workbricks-release come only from Flux":
   `$K -n workbricks-release create configmap probe --from-literal=x=y --dry-run=server` (ADR 0051, R4).
10. The live signature refusal is proven: at the intended main revision, `live_gate.py --require-pass
    unsigned-digest,statefulset-unsigned,daemonset-unsigned` (the flag comes with ailab#2708) prints `OK`, so
    the live Jobs saw Kyverno refuse an unsigned Deployment, StatefulSet and DaemonSet for its signature. #2685's
    reader-token mint (C6) waits for this, as `REGISTRY_*` do. The operator sets the Workbricks repository
    variable `WORKBRICKS_RELEASE_PUSH=on` only after (i) the owner approves `REGISTRY_*`, (ii) the repository-level
    `workbricks-ci` Actions pair (`REGISTRY_USERNAME`, `REGISTRY_PASSWORD`) is set, and (iii) this refusal has
    passed (ADR 0051, R8).

```bash
$K -n workbricks-release get cronjob,jobs,externalsecret,secretstore
$K -n workbricks-release logs job/<newest> -c signer        # {"refused": [], "signed": [...], "skipped": [...]}
cosign verify --key kubernetes/apps/infrastructure/workbricks-release/keys/workbricks-c1-image.pub \
  --insecure-ignore-tlog registry.chifor.me/workbricks/sandbox@<digest>   # annotations commit, run, ref
```

No one can start a Job by hand, the operator included (`admission-guards.yaml`). A missed release is signed by the
next scheduled run.

### RELEASE_BOT_TOKEN (Workbricks' `release-publish.yml`)

The release-publish workflow writes the release record and opens the deploy PR with the Actions secret
`RELEASE_BOT_TOKEN` of `cchifor/workbricks`.

- **Account:** the dedicated `workbricks-release-bot`: a write collaborator on `cchifor/workbricks` only, not an admin,
  in no team, and NOT on main's merge or approval whitelists.
- **Token:** scope `write:repository` only.
- **When:** the operator creates it once the signer and the keys are in.

1. Create the user in the Gitea pod: `gitea admin user create --username workbricks-release-bot --email <...>
   --random-password --restricted`. Check the flags against the running version, and discard the password.
2. Add the user as a write collaborator on `cchifor/workbricks` with an owner operation.
3. Mint the token in the Gitea pod and pipe it straight into the stdin-secret owner tool (ailab#2681). It never lands
   in a file or a terminal:

   ```bash
   gitea admin user generate-access-token --username workbricks-release-bot \
     --token-name workbricks-release-publish-<YYYYMMDD> --scopes write:repository --raw \
     | scripts/gitea-owner-op.sh scripts/owner-ops/actions-secret-set.ops \
         --var REPO=workbricks --var SECRET=RELEASE_BOT_TOKEN --execute
   ```

**Rotation** (as for `mirror-reader-bot` in `docs/runbooks/owner-credentials.md`):

1. Mint a new token under a new dated name and `PUT` it over the secret the same way.
2. Check that the next release-publish run opens its PR.
3. Only then delete the old token by name on the infra-pg primary, and confirm that its next use answers 401.

## Rules that protect the platform

- **Priority.** A pod that names no PriorityClass gets the global default `platform-normal`
  (100000, preempting). The `priority-guard` quota (`pods: 0` for every class except
  `workbricks-low`) refuses such a pod in the cell's namespaces, including pods an operator creates
  for the cell (set `priorityClassName` on CloudNativePG `Cluster`s and similar).
- **Gateway API CRDs** (v1.2.1 standard) belong to the platform's Traefik HelmRelease. The cell's
  Envoy Gateway chart must run with `crds.enabled=false`: with CRDs on it also installs a
  ValidatingAdmissionPolicy that refuses Gateway API CRDs older than v1.5, which would block
  Traefik's own CRD management.
- **No webhooks.** The cell's Envoy Gateway runs with the topology injector off
  (`topologyInjector.enabled=false` and
  `config.envoyGateway.provider.kubernetes.proxyTopologyInjector.disabled=true`); its chart's
  ClusterRole/ClusterRoleBinding are dropped from the cell's render in favour of
  `workbricks-c1-envoy-gateway`, which can write only the `workbricks-c1` GatewayClass.
- **The cell's own unit** (`workbricks-c1`) impersonates `workbricks-c1-reconciler`. Its ClusterRole
  is the cell's declared kinds plus exactly what Envoy Gateway's chart writes into its namespaced
  Roles, so those Roles can be created without `escalate`; nothing it creates can grant ResourceQuota,
  LimitRange or Namespace writes. Measured 2026-10-22 with a probe of this ClusterRole: the chart's
  4 Roles and 4 RoleBindings were admitted; a ResourceQuota Role, a RoleBinding to `admin` and a
  Deployment in `default` were refused. A kind the cell needs later is requested in its
  `operator-requests.md` and added here. Resuming the unit (dropping `suspend: true`) is a reviewed
  change, made once `deploy/cells/c1` exists in cchifor/workbricks and `live_gate.py`'s ReplicaSet check passes
  (above).
- **What RBAC does not bound.** The unit can run pods as any ServiceAccount in the cell, so its
  reach includes those accounts' bindings (gatekeeper's `system:auth-delegator`,
  `workbricks-c1-envoy-gateway`, the cell's OpenBao roles). Kept minimal by design. Pod specs are
  bounded by Pod Security `restricted`, enforced on the three Namespaces, which the unit cannot write
  (a privileged hostNetwork pod is refused). Writes that make
  ANOTHER controller act outside the cell are refused by `cell-admission-guards.yaml`, for every creator
  in a `workbricks/cell=c1` namespace: a Gateway must use class `workbricks-c1` and its listeners may
  admit routes only from cell namespaces, routes may attach only to cell Gateways, and ReferenceGrants
  may grant only the cell's own namespaces; Services are ClusterIP only with no `externalIPs` (so the cell's Envoy proxy
  Service must be ClusterIP: public traffic arrives through the tunnel); no legacy ServiceAccount-token
  Secrets; ServiceMonitors/PodMonitors may select only cell namespaces (the platform Prometheus does
  not ignore namespace selectors); ExternalSecrets may read only through a namespaced SecretStore
  (no ClusterSecretStore, no ClusterGenerator); and the cell's unit may not change or delete anything labelled
  `workbricks/operator-owned=true` (the `openbao-ca` ConfigMaps, its own RoleBindings). Measured
  2026-10-22 with probe copies: every admit/deny case as intended.
- **Certificates.** `workbricks-c1-certificate-issuer` refuses any Certificate or CertificateRequest
  in a namespace labelled `workbricks/cell=c1` unless it names ClusterIssuer
  `letsencrypt-workbricks-c1` (any creator, cert-manager's shims included). That issuer does not
  exist yet; public TLS for the cell is planned at Cloudflare's edge, like strive.place. The interim LAN route's
  certificate, `*.c1.sandbox.chifor.me`, is the edge proxy's (`edge/sandbox-c1`), outside the cell.
- **Retiring the cell** is explicit: delete its Flux unit, remove its deploy key from
  cchifor/workbricks, export its data, then
  `kubectl delete ns workbricks-c1 workbricks-c1-data workbricks-c1-sandbox`. Removing
  `workbricks-c1-operator` from git leaves the namespaces (prune disabled) and removing
  `envoy-gateway-crds-upstream` leaves the CRDs (`kustomize.toolkit.fluxcd.io/prune: disabled`). That unit
  runs as `envoy-gateway-crds-applier`, which may only write CustomResourceDefinitions.

## ADR 0051: the signer's forge user (C6), an owner operation

The image signer reads `cchifor/workbricks` (release runs, their logs, the merged PR and its reviews) as
its own Gitea user, `workbricks-release-reader`: restricted, `read` on that one repository, a token with
`read:repository` only, kept in OpenBao `af/workbricks/release/forge` field `token` (read by the signer through C7;
the store that writes it reads it back).
Gitea answers the branch-protection API to repository admins only, so this user cannot read the `main`
rule; the signer checks what `GET /repos/cchifor/workbricks/branches/main` says of it instead.

The first run and every rotation are one script, `scripts/workbricks-release-reader-seed.sh`, and a CronJob that
stores what it seeds. Neither needs an OpenBao login of the operator's. The script writes nothing to Gitea's database
itself; the grant's owner operation (`gitea-owner-op.sh`) deletes its own owner token there, as every owner operation
does. Every run rotates the token, the new one first: the tokens made before it are deleted only once the signer's
Secret holds the new one. After any failure, run the script again.

Gitea 28.4.0's tokens have no expiry: neither its CLI nor its API sets one. A token lives until a run deletes it, so
the rotation is a rerun of the script.

### The seed and the store

The CronJob `openbao/workbricks-release-forge-store` (`security/openbao/workbricks-release-forge-store.yaml`) writes
`af/workbricks/release/forge`, fields `token`, `name` (the token's name) and `generation` (the lock's generation of
the run that seeded it, an integer). Its OpenBao role and policy,
`workbricks-release-forge-store` in `workbricks-c1-provision-job.yaml`, grant `create`, `update` and `read` on that one
document, and revoke-self: no delete, no destroy, no metadata, no other document, no list. Each write is a new version,
and the earlier versions stay, holding tokens that later runs deleted. The store takes the token from the seed, Secret
`workbricks-release/workbricks-release-forge-seed`. Its ServiceAccount holds get and delete on that one Secret name
(Role `workbricks-release-forge-store` in the credentials unit) and nothing else in that namespace. The signer's
ExternalSecret `workbricks-release-forge` refreshes every 5 minutes.

The operator runs the script from a clean worktree of current main. Three things must be in place first: the forge's
in-cluster TLS listener (Service `gitea/gitea-tls`, port 3443); the PR that added the store, merged and applied by
Flux; and a provision Job that has run with it. Then:

```sh
scripts/workbricks-release-reader-seed.sh                 # dry run: the read-only checks, nothing is written
scripts/workbricks-release-reader-seed.sh --execute
scripts/workbricks-release-reader-seed.sh --recover-lock  # only for a lock a run left (below)
```

### The reader's record

The name `workbricks-release-reader` is reserved for this script: nobody else creates the user, signs in as it or
gives it a key. The lock (below) carries the record, four annotations:

- `ailab.io/reader-id` and `ailab.io/reader-created`: the account's id and its created time;
- `ailab.io/live-token` and `ailab.io/live-token-id`: the name and id of the token that the last complete run left.

A record is whole or it is refused: none, the id alone (a first run that stopped after recording it), or all four.
The lock also carries `ailab.io/generation`, which every take of the lock counts up by one (below). A lock without
one is refused too. The release, on every exit, writes the record as the lock's last write carried it, so a run that
stops between two of the record's changes never leaves it half-written.

The first run creates the account and records its id from the Gitea CLI's user list, before it mints anything. Its
last step records the created time (`GET /user`). The script records only an account it created itself: when the
user is there and the record names none, it refuses, and a create that does not answer 0 records nothing. The
script cannot tell who made such a user: the create may have failed because someone else had just made it. Delete it
only on evidence from outside the script that the run before created it and stopped before the record, such as the
forge's own record of who made the account and when, or the operator's. Then it has no token and no grant yet: delete
it in Gitea (`gitea admin user delete --username workbricks-release-reader` in the Gitea pod), and run the script
again. Without that evidence, the name is someone else's: stop, and take it to the owner. A record that is missing
for a reader the script did record does not show that the account has no working token either: find out what removed
it, and retire the reader (the end of this section). Every run checks the account three times:

- before the mint, the CLI's row: the recorded id, the reader's email, active, not an admin, no 2FA, type `User`;
- after the mint, before the seed, the same row again: the grant and the mint name the user, so an account replaced
  meanwhile shows another id, and its token is not seeded;
- in the last step, before any delete, `GET /user`: the login, `is_admin` false, `restricted` true, the email,
  `source_id` 0, the recorded id and the recorded created time; and `GET /user/keys`: no key.

Gitea never reuses a user id, so an account that was deleted and created again under the name does not pass. A
mismatch stops the run before the mint, before the seed, or in the last step before any delete, and says which field.
Find out who changed the account before anything else. To start over with a new reader, retire the old one (the end
of this section), which includes the lock.

These checks catch an account that was changed or replaced between runs or between the steps of one. They do not
protect against Gitea's admins: deleting and creating a user is an admin's act, and an admin can mint a token for any
user and grant any repository anyway. In particular, the first run records the id it reads from the CLI's list just
after its create; an admin who replaced the user between the two is not detected. Gitea's admins are inside this
boundary.

### What the script does

- **Refuses before any write** unless all of these hold:
  - the checkout has no local changes;
  - the live signature refusal is proven at the checkout's commit (`live_gate.py --require-pass`, item 10 above);
  - the forge's TLS listener has a ready address;
  - the store's CronJob, Role and RoleBinding are there, and the CronJob is not suspended;
  - the provision Job succeeded with the live script;
  - the Gitea container has the helper's tools, and its clock is within 10 seconds of the workstation's;
  - the workstation's shell has `/proc` (the lock names its holder by host, pid and process start);
  - the lock is free, and its record has the script's form and is whole;
  - the reader's row in the CLI's list is the recorded account (above). When there is no reader and no record, the
    run creates it; a reader that is there while the record names none is refused.
- **Takes the lock**, Lease `workbricks-release/workbricks-release-forge-seed-lock`: it creates the Lease, or replaces
  a released one, by its resourceVersion. The holder is `RUN/HOST/PID/START`: the run's id (its start time and a
  random suffix), the host, the shell's pid and that process's start time. The take also counts the generation up by
  one: the take is a create, or a replace by the resourceVersion read, so no two takes get the same generation, and
  every later write of the run carries it. If the take does not answer as taken, the script reads the lock: when it
  names this run, the run goes on; when another run holds it or changed it, the script refuses; otherwise the take
  may still land, and the script stops with exit 4. A take cut short by a signal is released when it landed. Before
  each change below, and on each poll
  of the wait, it renews the lock the same way, with the record. If a renewal fails, the run stops at once: a run
  whose lock was changed makes no further change and reports nothing as its own. A held lock is never taken over,
  expired or not. Two runs therefore do not overlap as long as only the script and `--recover-lock` change the
  Lease. A run whose Lease is changed by hand stops at its next renewal, before its next change; the call it is in
  completes. The store's order rests on the generation only counting up, so the Lease is never edited by hand except
  to release it as below, with its annotations kept. Deleting the Lease deletes the record with it, so the next run
  refuses the reader (it has no record) until the reader is retired, and retiring deletes the document and the lock
  together (below).
- **Makes sure of the reader**: it creates the user when it is absent and the record names no account (restricted;
  the random password is discarded unread), then checks its row as above. It never deletes the user.
- **Grants** `read` on `cchifor/workbricks` (`workbricks-release-reader.ops`), under a shell whose command line names
  the run. The grant is the same PUT for a new and an existing collaborator.
- **Mints the new read token**, `wbrr-RUN` (`read:repository` only), with the Gitea CLI in the pod, into a shell
  variable, and checks the reader's row again (above).
- **Writes the seed** by server-side apply (created, or replaced), labelled `velero.io/exclude-from-backup=true`, with
  the token's name (not its value) in annotation `ailab.io/token-name`, and the run's generation in
  `ailab.io/generation`. The store orders seeds by that generation, not by any clock (below).
- **Waits**, up to 30 minutes in all, for three things in turn:
  1. the store takes the seed. The store deletes a seed only once OpenBao holds its value;
  2. the signer's Secret `workbricks-release-forge` holds the new token. The script compares the sha256 of its value
     with the seed's; neither is printed;
  3. no signer pod is Pending, Running or Unknown, since one that started earlier may hold the previous token.
- **The last step** is ONE exec in the Gitea container: the helper, a shell script run against Gitea's API on
  localhost. It mints a token of the reader's own, `wbrh-RUN`, with scope `write:user` only, which lives only in that
  process's memory. With it, as the reader, the helper:
  1. checks the account (above);
  2. reads the reader's token list whole, page by page. Gitea's token ids only grow, so every token made before the
     new read token has a lower id. When a token with a higher id is listed (other than the helper's own), made by a
     later run or since, it deletes no token and stops; the run fails. The next complete run's token is newer still,
     so that run deletes it, once its own token is synced. Otherwise it deletes each older token and logs it with what
     it was: the recorded predecessor, a helper token an interrupted run left, or a token the record does not name. A
     name not of the script's form is logged as `another name`. It reads at most 20 pages of 50, and a list ends at a
     page that is not full, so it handles fewer than 1,000 tokens. A reader with more stops the helper before any
     delete, and its tokens are deleted by hand (or the reader is retired);
  3. checks that the tokens are exactly the new read token and itself;
  4. deletes itself and checks that its token answers 401.

  Only then does it hand over the account's id and created time and the new token's id. It starts no step after the
  exec's start plus 150 seconds, and each of its calls ends within 20 seconds, so it has finished well before the
  exec's bound of 240 seconds.
- **Records** the created time (the first time), the new token's name and id on the lock, and **releases** it
  (holder `released`).

After a run that succeeds, the reader has exactly one token, the one the signer's Secret holds. A run cut short
anywhere leaves the signer's token in place and at most two tokens of its own:

| Cut short | The reader's tokens | The signer's token |
| --- | --- | --- |
| before the mint | those before the run | unchanged |
| after the mint, before the store took the seed | those before, and the run's read token | unchanged |
| after the store took the seed | the same | the new one, from its next sync; the old one until then |
| in the last step | the run's read token, possibly its helper token, and those not deleted yet | the new one |
| after the last step | the run's read token only | the new one |

The next complete run deletes all of them but its own new token. When a run stops with a lock still held, the next
run refuses until `--recover-lock` has freed it. An exec (the mint or the last step) that does not answer as ended
(0, or one of the helper's own exit codes) may still run in the pod; so may a write that does not answer 0. The
release then waits: for the exec, up to 2 minutes until no process of the run is in the pod; for the write, out its
bound.

### A lock a run left

A run that is killed, or whose host is lost, keeps the lock. So does a run whose exec did not answer as ended and
whose process in the pod did not end within 2 minutes (exit 4). If the release itself fails, the lock is kept too.
`--recover-lock` frees it (holder `released`, the record kept) only when all of these hold:

- it runs on the same host as the run;
- the run's process is gone: its pid is free, or now names a process that started at another time. A process that is
  listed but whose start cannot be read refuses;
- no process on this host has the run's id in its command line (the grant's shell, or the `timeout` and kubectl of
  an exec);
- the last renewal is older than 600 seconds. The bound is fixed, whatever the recovering shell's settings. A
  renewal's time is set before its request, and the next call starts only once the renewal has answered, so the bound
  covers a renewal and the call after it: a write takes at most 300 seconds (the renewal's 120, the write's 120, then
  the API server's own 60 for a request it already has), and the last step about 340 (the renewal's 120, then 150
  seconds to its last step, about 60 more, and the clock skew). `SEED_KUBECTL_TIMEOUT` is at most 120 for that reason;
- no process in any running Gitea pod has the run's id in its command line, and each pod's list was read whole.

These are checks of what is left, not a proof that nothing of the run remains: an exec that the kubelet starts late
is not listed yet, and a lost host or a hand edit of the Lease bypasses them. Three things make a late call harmless.
The last step starts no step after its deadline, and no last step deletes a token newer than its own read token. A
late mint leaves a token that makes the next last step stop before any delete, and the run after that deletes it. A
late seed carries its run's generation, and the store never writes it over a later run's token.

Anything else refuses and says which. If the host is lost, or the holder is not a run of this script, check the same
by hand: the process is gone, the renewal is older than 600 seconds, and no Gitea pod's process names the run
(`kubectl --context admin@ai -n gitea exec <pod> -c gitea -- ps -o pid,args`). Then set the Lease's
`spec.holderIdentity` to `released`, and keep its annotations (the record).

It prints names, ids, steps and fixed diagnostics, never a token or any part of it. The grant is the exception: the
owner operation prints its own lines (its calls and their codes, the owner's token names, a failed call's status and
the start of its body with its token cut out, and the delete to run if its token's deletion is not confirmed), and it
never holds the read token. Its exit codes:

- 0: rotated (with `--no-wait`: seeded; with `--recover-lock`: freed, or nothing to free);
- 2: refused, nothing written;
- 3: a step failed, or the lock was changed, or the last step found a token newer than the run's own: run it again;
- 4: the lock is kept, or may be (a process of the run may still run in the Gitea pod, the release failed, or the take
  did not answer and may still land): `--recover-lock`
  once it has ended;
- 6: not stored, not synced, or a signer pod still running, within the wait: run it again later. The signer's token
  works meanwhile, and the tokens before the run stay.

The store runs every 10 minutes. With no seed, it does nothing. With a seed:

1. It checks the seed's token name (`wbrr-` and the run's id) and the token against the forge over TLS
   (`gitea-tls.gitea.svc.cluster.local:3443`, the ailab CA). The checks, each by its HTTP answer:
   - read on `cchifor/workbricks`, with no push and no admin;
   - `cchifor/ailab` answers 404;
   - a `PATCH` of the repository answers 403;
   - `cchifor/workbricks` is the only repository it lists;
   - `GET /user` answers 403;
   - the main branch and the runs list answer 200.

   A token that fails a check, or a check with no answer, is not written.
2. It logs in with its own audience (a 5-minute token with four uses and no `default` policy) and reads the
   document's version, name and generation. It never writes over a document that is anything but the three fields
   it writes, a token, a token name of the script's form and an integer generation, and nothing else (such as one
   written by hand, or one with other fields), even when it holds this token. Nor does it write when the current
   version is deleted or destroyed (OpenBao answers that read with 404 and the version; a plain `bao kv delete` does
   this): undelete a deleted version (`bao kv undelete -mount=af -versions=<N> workbricks/release/forge`, with an admin
   login), or retire the document and the lock together (below). When the
   document already holds this token, it writes nothing. It never writes over a token of the same or a later
   generation than the seed's: the generation is the lock's count of takes, so a seed of an earlier run never replaces
   a later run's token, whatever the clocks of the hosts the runs ran on. Otherwise it writes the token, its name and
   its generation with check-and-set on the version it read, and reads the document back, whatever the write answered.
3. It deletes the seed only when the document it read back is the one this seed writes: the sha256 of the stored
   value equals the seed's, and its name and generation are the seed's. The delete carries the uid and resourceVersion
   it read as the preconditions. A seed that was replaced meanwhile stays, for the next run. If the delete's answer is
   lost, the log says the delete is not confirmed; the seed may be gone or not.
4. It revokes its own token.

When a seed stays, the Job fails (`KubeJobFailed`) and its log says why. After an hour the log says
`SEED OLDER THAN 1 HOUR`, and `WorkbricksReleaseForgeSeedStale` fires. Such a seed is not stored yet, or it is stored
and only its delete failed, or the store refused it: the document holds a token of the same or a later generation,
or one written by hand, or its current version is deleted. Read the log first
(`kubectl --context admin@ai -n openbao logs -l app.kubernetes.io/name=workbricks-release-forge-store --tail=-1`), and
fix what it names outside the script: the forge or OpenBao, or a document written by hand, which is deleted with an
admin login as for retiring below (the signer keeps the token it synced until the rerun's is stored). Then run the
script again with `--execute`. A rerun replaces the seed and deletes the tokens made before it. A seed refused for a
later generation needs nothing more: a later run's token is stored, and the rerun's generation is later still. The
one exception is a lock that was deleted while the document stayed: delete them together (retiring, below).

Check after a run: the ExternalSecret `workbricks-release-forge` is Ready, and the signer's next run reads
`cchifor/workbricks`. To retire the reader, delete four things:

- the collaborator;
- the user (`gitea admin user delete --username workbricks-release-reader` in the Gitea pod), which deletes its tokens;
- the KV document, with an admin login (`bao kv metadata delete -mount=af workbricks/release/forge`). A plain
  `kv delete` keeps its versions;
- the lock, with its record (`kubectl --context admin@ai -n workbricks-release delete lease
  workbricks-release-forge-seed-lock`), when no run holds it.

Delete the document and the lock together. A lock created again counts from generation 1, and the store refuses
each seed whose generation is not later than the document's.

While a seed waits, these can read it: cluster-admins, the cluster-wide controllers that can read every Secret, and
the store's account (that one Secret). The label keeps it out of Velero backups, but not out of the control plane's
encrypted etcd snapshots (talos-backup), which hold every Secret. The namespace has no other RoleBinding. Its
admission guards admit a Pod only from the job-controller, for a Job that it controls; a Job only from Flux, or from
the cronjob-controller for a CronJob that it controls; and a CronJob only from Flux. The store's ServiceAccount,
`openbao/workbricks-release-forge-store`, may get and delete that one Secret; its OpenBao role may create, update
and read the one document, and revoke its own token.
