# Runbook — the Workbricks cell `c1`: what the operator owns

Workbricks deploys one pooled **cell** (`c1`) on this cluster beside the platform, additively. Its
charts contain no cluster-scoped objects. Everything cluster-scoped, and every node, vault, identity,
DNS and GitOps change, is requested by the Workbricks team in their `operator-requests.md` (ids
`OR-n`) and lives in this repo. This page lists what exists and how to check it.

| Request | What | Where |
| --- | --- | --- |
| OR-1, OR-2 | Sandbox runtime labels + user namespaces on the kata/gVisor nodes | `kubernetes/infra/agent-nodes/talos.tf`, `docs/runbooks/agent-nodes.md` § Sandbox runtime nodes |
| OR-1 | RuntimeClasses `kata`/`gvisor` select `ailab.io/runtime-*` | `kubernetes/apps/infrastructure/agentforge-runtimeclasses/` |
| Base sandbox release | agent-sandbox v1.0.7, core only (the Sandbox CRD and its controller, through zot by digest); the controller reads cluster-wide but writes only in `workbricks-c1-sandbox` (leader election in `agent-sandbox-system`); VAP `agent-sandbox-placement`: a Sandbox only in `workbricks-c1-sandbox`, only on `gvisor`, no `nodeName`, no PVC data source; VAP `agent-sandbox-no-volume-sources`: no PVC in `workbricks-c1-sandbox` sets `dataSource`/`dataSourceRef`; the CRD and both policies are prune-disabled (ADR 0050). **The policies are their own unit, `agent-sandbox-admission`**, applied first; `agent-sandbox` `dependsOn` it (and `workbricks-c1-operator`, which owns the namespace), so they enforce before the Sandbox CRD exists. Host-level pod fields (`hostPath`, `hostNetwork`, `hostPID`/`hostIPC`, privileged) are refused by the namespace's Pod Security `restricted` (OR-5) when the controller creates the Pod. **`agent-sandbox` ships suspended:** the operator runs `just registry -e registry_zot_config_allow_restart=true`, checks the pinned digest answers 200 through the mirror (ADR 0050, Rollout), then drops `suspend: true` in a reviewed PR. **Depends on #2677**, the cell's Sandbox RBAC (Role `workbricks-c1-sandbox-runtime` in `workbricks-c1-sandbox`): the cell is activated by that reviewed unsuspend after both merge, and is operational only once "Before the cell is operational" below passes | `clusters/ai/agent-sandbox-admission.yaml`, `clusters/ai/agent-sandbox.yaml`, `infrastructure/agent-sandbox-admission/`, `infrastructure/agent-sandbox/` |
| OR-4 | `system:auth-delegator` for `workbricks-c1/gatekeeper` (TokenReview) | `infrastructure/workbricks-c1-operator/gatekeeper-auth-delegator.yaml` |
| OR-5 | Namespaces `workbricks-c1`, `-data`, `-sandbox` (PSA `restricted`, prune disabled) + `compute` quotas | `infrastructure/workbricks-c1-operator/` |
| OR-6 | PriorityClass `workbricks-low` (500, `Never`) + a `priority-guard` quota refusing any other class | same |
| OR-7 | Envoy Gateway CRDs v1.9.2 (upstream tag, sparse checkout, server-side apply, prune disabled) | `clusters/ai/envoy-gateway-crds.yaml` |
| OR-7 | The controller's cluster RBAC, GatewayClass `workbricks-c1` | `infrastructure/workbricks-c1-gateway/` |
| OR-10 | OpenBao: `transit/` + keys `workbricks-c1-{jwks-root,release,audit}`, policies and k8s-auth roles `workbricks-c1-{gatekeeper,signing,secrets}`, KV prefix `af/workbricks/c1/*` | `infrastructure/security/openbao/workbricks-c1-provision-job.yaml` |
| OR-10 | ConfigMap `openbao-ca` (the public ailab root CA) in `workbricks-c1` and `-data`, for the cell's SecretStores | `infrastructure/workbricks-c1-operator/` |
| OR-11 | The cell's own Flux unit `workbricks-c1` (cchifor/workbricks, `deploy/cells/c1`, `main`), **suspended** until that path exists; read-only deploy key (Gitea key id 73, the same key as id 72 before the 2026-10-24 recreate) | `clusters/ai/workbricks-c1.yaml`, `clusters/ai/workbricks-c1-git-auth.yaml`, `workbricks-c1-bootstrap/` |
| OR-11 | Its identity `flux-system/workbricks-c1-reconciler`: ClusterRole `workbricks-c1-deployer` bound by RoleBindings in the 3 namespaces only (no `escalate`/`bind`) | `infrastructure/workbricks-c1-operator/reconciler-rbac.yaml` |
| OR-8/11 | VAP `workbricks-c1-certificate-issuer`: Certificates/CertificateRequests in the cell only from ClusterIssuer `letsencrypt-workbricks-c1` (not created yet, so none at all today) | `infrastructure/workbricks-c1-operator/certificate-issuer-guard.yaml` |
| OR-11 | VAPs `workbricks-c1-{gateway-attachment,service-exposure,no-sa-token-secrets,scrape-scope,secret-store-scope,operator-owned}`: the paths other controllers would carry outside the cell | `infrastructure/workbricks-c1-operator/cell-admission-guards.yaml` |
| OR-12 | zot push user `workbricks-ci` (`workbricks/**`, no delete); Actions secrets on `cchifor/workbricks` | `ansible/roles/registry_zot/defaults/main.yml`, `docs/runbooks/registry-cache.md` |
| OR-13 | Cilium socket LB pinned off | `kubernetes/infra/bootstrap/cilium-values.yaml` |

**Broken since 2026-10-24 (OR-11 deploy key, OR-12 Actions secrets):** `cchifor/workbricks` was recreated, and
both stayed on the renamed `cchifor/workbricks-old`, so `GitRepository` `workbricks-c1` is `Ready=False`. Fix steps:
[ailab#1415](https://git.chifor.me/cchifor/ailab/issues/1415). Do both before `workbricks-c1` is unsuspended.

**The OR-12 fix** sets the two Actions secrets on the new `cchifor/workbricks`. It is an owner operation
(repository admin), run with `scripts/gitea-owner-op.sh` and its preset `actions-secret-set.ops`, the value on
stdin (`docs/runbooks/owner-credentials.md` § "Other owner operations"). Run it from the MAIN ailab checkout on the
workstation: the age key is in its gitignored `_out/`, and kubectl needs the context `admin@ai`. The password comes
from `ansible/secrets/registry.sops.yaml`, key `registry_scoped_push_passwords` / `workbricks-ci` (the zot push user
of the table above), and goes straight from `sops` into the script. `REGISTRY_USERNAME` is not secret (it is
`workbricks-ci`), but it is set the same way:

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
```

## Before the cell is operational (ADR 0050)

The Sandbox runtime counts as operational only when all three steps pass, in this order (ADR 0050, Rollout).
`$K` is the one from Verify. Each probe is a server-side dry run, so nothing is created.

1. **Before `agent-sandbox` is unsuspended:** the admission unit is Ready, both bindings exist, and a
   snapshot-restore PVC in the instance namespace is refused. This probe needs no CRD.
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
  change, made once `deploy/cells/c1` exists in cchifor/workbricks.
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
  exist yet; public TLS for the cell is planned at Cloudflare's edge, like strive.place.
- **Retiring the cell** is explicit: delete its Flux unit, remove its deploy key from
  cchifor/workbricks, export its data, then
  `kubectl delete ns workbricks-c1 workbricks-c1-data workbricks-c1-sandbox`. Removing
  `workbricks-c1-operator` from git leaves the namespaces (prune disabled) and removing
  `envoy-gateway-crds-upstream` leaves the CRDs (`kustomize.toolkit.fluxcd.io/prune: disabled`). That unit
  runs as `envoy-gateway-crds-applier`, which may only write CustomResourceDefinitions.

## ADR 0051: the signer's forge user (C6), an owner operation

The image signer reads `cchifor/workbricks` (release runs, their logs, the merged PR and its reviews) as
its own Gitea user, `workbricks-release-reader`: restricted, `read` on that one repository, a token with
`read:repository` only, kept in OpenBao `af/workbricks/release/forge` field `token` (read only through C7).
Gitea answers the branch-protection API to repository admins only, so this user cannot read the `main`
rule; the signer PR settles where that check comes from. Steps, run once by the owner (steps 3 and 4 again to
rotate):

```bash
K="kubectl --context admin@ai"; U=workbricks-release-reader
GP=$($K -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
  --field-selector=status.phase=Running -o name | head -1); GP=${GP#pod/}
# 1. The user. --random-password PRINTS the password: discard stdout, read only the exit status. The
#    account never logs in by password. Check the flags against the running version first:
$K -n gitea exec "$GP" -c gitea -- gitea admin user create --help | grep -E -- '--(restricted|random-password|must-change-password)'
#    A failed create STOPS here: steps 2 and 3 run only after this one created the user (CREATED=1). An existing
#    account of that name is never reused blindly: see "Reusing an existing reader account" below.
CREATED=0
if $K -n gitea exec "$GP" -c gitea -- gitea admin user create --username "$U" --email "$U@noreply.git.chifor.me" \
  --random-password --must-change-password=false --restricted >/dev/null; then CREATED=1; echo created
else echo "CREATE FAILED: stop; do not run steps 2 and 3"; fi
# 2. Read on cchifor/workbricks, nothing else (dry run first, then --execute). Only after step 1 created the user.
[ "$CREATED" = 1 ] && scripts/gitea-owner-op.sh scripts/owner-ops/workbricks-release-reader.ops
[ "$CREATED" = 1 ] && scripts/gitea-owner-op.sh scripts/owner-ops/workbricks-release-reader.ops --execute
# 3. Its token, straight into OpenBao (an admin `bao` login): never printed, never in a file, and checked
#    BEFORE anything is written, so a failed generation leaves the stored token as it was.
W="put -cas=0"   # the first run: creates the document and refuses to replace one
# W=patch        # a rotation: replaces the token field only
set +x; NEW8=
[ "$W" = patch ] || [ "$CREATED" = 1 ] || { echo "FIRST RUN WITHOUT STEP 1: stop"; false; } &&
T=$(set -o pipefail; $K -n gitea exec "$GP" -c gitea -- gitea admin user generate-access-token --username "$U" \
  --token-name "wbrr-$(date -u +%Y%m%d%H%M%S)" --scopes read:repository --raw 2>/dev/null | tr -d '\r\n'); rc=$?
if [ "$rc" -eq 0 ] && printf %s "$T" | grep -Eqx '[0-9a-f]{40}'; then
  if printf %s "$T" | bao kv $W -mount=af workbricks/release/forge token=- >/dev/null; then NEW8=${T: -8}; echo stored
  else echo "STORE FAILED: the stored token is unchanged; revoke the new wbrr-* token (step 4's list)"; fi
else
  echo "GENERATE FAILED (rc=$rc): OpenBao untouched"
fi
unset T
bao kv get -mount=af -field=token workbricks/release/forge | grep -Eqx '[0-9a-f]{40}' && echo "a token is stored"
# 4. A rotation only, once the new token passes the Check below: revoke every OTHER token of the user, so a
#    rotated (perhaps leaked) token stops working. Gitea lists and deletes a user's tokens only under BASIC
#    auth by that user or an admin, plus the X-Gitea-OTP header with 2FA (a code lasts about 30 s: run the
#    block at once). Every credential goes to curl on stdin (-H @-), never in its argv. Without NEW8 (step 3
#    stored nothing in this shell) the revoke line does nothing.
API=https://git.chifor.me/api/v1; read -rp 'admin login: ' AU; read -rsp 'admin password: ' AP; echo; read -rp 'OTP (empty without 2FA): ' OTP
hdr() { printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$AU" "$AP" | base64 -w0)"; [ -z "$OTP" ] || printf 'X-Gitea-OTP: %s\n' "$OTP"; }
[ "${#NEW8}" -eq 8 ] && hdr | curl -sf -H @- "$API/users/$U/tokens" | jq -r --arg n "$NEW8" '.[] | select(.token_last_eight != $n) | .id' |
  while read -r id; do hdr | curl -s -o /dev/null -w "revoke $id: %{http_code}\n" -X DELETE -H @- "$API/users/$U/tokens/$id"; done  # 204 each
hdr | curl -sf -H @- "$API/users/$U/tokens" | jq -r --arg n "$NEW8" '[length, .[0].token_last_eight == $n] | @tsv'  # 1 true
unset AP OTP
V=$(bao kv metadata get -mount=af -format=json workbricks/release/forge | jq .data.current_version)
bao kv get -mount=af -version=$((V - 1)) -field=token workbricks/release/forge | sed '1s/^/Authorization: token /' |
  curl -s -o /dev/null -w 'previous token: %{http_code}\n' -H @- "$API/repos/cchifor/workbricks"   # 401
```

Check: `GET /api/v1/repos/cchifor/workbricks` with that token answers 200, `GET /api/v1/repos/cchifor/ailab`
answers 404, and a `PATCH` of the repository answers 403. To retire it, delete the collaborator, the user
(`gitea admin user delete --username workbricks-release-reader`) and the KV document.

**Reusing an existing reader account** (step 1 said CREATE FAILED because the name exists). Never reuse it until
all of these hold, checked as an admin: the owner created it (the instance's audit or the owner's own record); it
is restricted, not an admin, and its login is prohibited for password use (`gitea admin user list` and the admin
UI); it has no repository access but `read` on `cchifor/workbricks` and no team (`GET /users/{u}/repos`, the org's
teams); and it holds no token the owner can't account for (step 4's token list; revoke the rest). Only then set
`CREATED=1` by hand in that shell and run steps 2 and 3. If any check fails, delete the account and start at
step 1.
