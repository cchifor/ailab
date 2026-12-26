#!/bin/bash
# The Workbricks cell's image admission (ADR 0051) on a throwaway kind cluster, with the REAL pieces:
#   * Kyverno chart 3.9.1 (v1.19.1, the platform's version; admission controller only);
#   * the REAL policy file (kubernetes/apps/infrastructure/workbricks-c1-images/policy/image-policy.yaml) with
#     exactly three substitutions, each asserted: the two public keys become throwaway OpenBao transit
#     keys, the registry host becomes a throwaway zot v2.1.24 (the version registry_zot pins) on the kind
#     network, and allowInsecureRegistry is set for that plain-HTTP zot; and the policies' unit's ReplicaSet
#     guard (policy/replicaset-guard.yaml, a ValidatingAdmissionPolicy) unchanged;
#   * images signed with cosign 3.1.3 in the legacy .sig format through hashivault:// (the signer's
#     path), one with the active key and one with the standby key; one unsigned digest; one unlisted
#     repository;
#   * the cell's namespaces, quotas, priority class, admission guards and the reconciler's RBAC, and
#     workbricks-release with its guards, from their real files.
# Then the ONE case list (cases.json) runs twice:
#   1. the REAL negative-test Jobs (negative-tests.yaml, as the workbricks-release unit renders them,
#      created as Flux's kustomize-controller with the labels Flux sets for that unit, so
#      workbricks-release's guards decide), in-cluster, as the reconciler through the narrow
#      impersonation Role; and
#   2. admission_cases.py from the host through `kubectl proxy`, with --admin (the Pod-level cases:
#      ephemeral containers, set image on a Pod, pre-annotated Pods) and --check-reasons.
# Every case must pass in every cell namespace: admission_cases.kind_gate() requires every case of the
# list in every run, isolated to its subject, no skip in the host runs and only the admin-only skips in
# the Jobs (not just zero failures). An unlabelled namespace must admit an unsigned image (the refusals
# come from the policy's scope, not a broken cluster). workbricks-release's guards must refuse a
# hand-made Pod, Job and TokenRequest for the test Jobs' ServiceAccount (it can impersonate the
# reconciler), and the same Jobs from Flux labelled as another unit's; and a ConfigMap (the signer's code) from
# anyone but Flux, while the root-ca-cert-publisher still re-creates kube-root-ca.crt. Each Kyverno webhook must select
# only the cell's namespaces. Last, with the registry stopped: a new image's refusal and a label patch on a running signed
# Pod (the policy fails closed on UPDATE) must each be refused by the pods policy itself, its "error" naming
# the stopped registry (never a missing image) or its webhook timing out (admission_cases.fail_closed()).
# Before that, the ReplicaSet guard, with real writes in workbricks-c1-data and signed images only (it needs no image
# exception): a standalone ReplicaSet carrying an init container named bootstrap-controller (also one scaled to 0) and
# an admin's label patch on a Deployment's ReplicaSet that carries it are refused by the guard (its whole message); the
# real deployment-controller's CREATE of that ReplicaSet and its scale-down are admitted, and so are the replicaset-controller's
# and the garbage collector's metadata writes on it; an ordinary ReplicaSet without that init container is admitted and
# patched as admin, and an UPDATE adding the init container to it is refused as admin and as either controller
# (replicaset-guard.json; the guard's type-checked status in replicaset-guard-status.json).
# Results: $WBIMG_ARTIFACTS (default: a temp dir, printed), one JSON per run, registry-down.json,
# replicaset-guard.json and summary.json.
#
# Tools: KIND, KUBECTL, HELM, COSIGN may point at binaries; otherwise the pinned releases are
# downloaded into $WBIMG_TOOLS_DIR (default: a temp dir) and checked against their SHA-256. Requires
# docker and network access to the release hosts and registries. Cleans up its cluster, containers and
# network on exit. Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DIR="$REPO_ROOT/kubernetes/apps/infrastructure/workbricks-c1-images"
POL="$DIR/policy"
OP="$REPO_ROOT/kubernetes/apps/infrastructure/workbricks-c1-operator"
REL="$REPO_ROOT/kubernetes/apps/infrastructure/workbricks-release"
PY=/usr/bin/python3; [ -x "$PY" ] || PY=python3

KIND_URL=https://github.com/kubernetes-sigs/kind/releases/download/v0.24.0/kind-linux-amd64
KIND_SHA=b89aada5a39d620da3fcd16435b7f28d858927dd53f92cbac77686b0588b600d
KUBECTL_URL=https://dl.k8s.io/release/v1.31.4/bin/linux/amd64/kubectl
KUBECTL_SHA=298e19e9c6c17199011404278f0ff8168a7eca4217edad9097af577023a5620f
HELM_URL=https://get.helm.sh/helm-v3.16.3-linux-amd64.tar.gz
HELM_SHA=f5355c79190951eed23c5432a3b920e071f4c00a64f75e077de0dd4cb7b294ea
COSIGN_URL=https://github.com/sigstore/cosign/releases/download/v3.1.3/cosign-linux-amd64
COSIGN_SHA=4629c757b7618056f8ddd7e2625ae9fdd94c0372a65049520bc7d9df9efc7f71
CHART_URL=https://kyverno.github.io/kyverno/kyverno-3.9.1.tgz
CHART_SHA=7b7fe51a431b5b133b0ce7eb9dcb222b6a37fb967c163223cf480054ad14d752
NODE_IMAGE=kindest/node:v1.31.0@sha256:53df588e04085fd41ae12de0c3fe4c72f7013bba32a20e7325357a1ac94ba865
ZOT_IMAGE=ghcr.io/project-zot/zot-linux-amd64:v2.1.24@sha256:9988964dc3f76fed99ad9097d096724d2ebce996643de27fc3915c83491b5a91
BAO_IMAGE=quay.io/openbao/openbao:2.6.6@sha256:91f37e006ca5a1ea274b146c5406e2abfb67e5338267ce56c0874285879d9e2d

ID="wbimg-${GITHUB_RUN_ID:-$$}-$RANDOM"; CL="$ID"; NET="$ID-net"; ZOT="$ID-zot"; BAO="$ID-bao"
WORK="$(mktemp -d)"; ART="${WBIMG_ARTIFACTS:-$WORK/artifacts}"; mkdir -p "$ART"
TOOLS="${WBIMG_TOOLS_DIR:-$WORK/bin}"; mkdir -p "$TOOLS"
PROXY_PID=""; TAGS=()
fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() {
  [ -n "$PROXY_PID" ] && kill "$PROXY_PID" 2>/dev/null || true
  [ -n "${KIND:-}" ] && [ -x "$KIND" ] && "$KIND" delete cluster --name "$CL" >/dev/null 2>&1 || true
  docker rm -fv "$ZOT" "$BAO" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  [ ${#TAGS[@]} -eq 0 ] || docker image rm "${TAGS[@]}" >/dev/null 2>&1 || true
  case "$ART" in "$WORK"/*) echo "artifacts in $ART are removed with the work dir (set WBIMG_ARTIFACTS to keep them)" >&2 ;; esac
  rm -rf "$WORK"
}
trap cleanup EXIT

fetch() { # name url sha -> path; an existing file must match the pin too
  local f="$TOOLS/$1"
  [ -f "$f" ] || curl -fsSL --retry 3 -o "$f" "$2"
  echo "$3  $f" | sha256sum -c --quiet - >/dev/null 2>&1 || fail "$1: sha256 is not the pinned $3"
  echo "$f"
}
KIND="${KIND:-$(fetch kind "$KIND_URL" "$KIND_SHA")}"; chmod +x "$KIND"
KUBECTL="${KUBECTL:-$(fetch kubectl "$KUBECTL_URL" "$KUBECTL_SHA")}"; chmod +x "$KUBECTL"
COSIGN="${COSIGN:-$(fetch cosign "$COSIGN_URL" "$COSIGN_SHA")}"; chmod +x "$COSIGN"
if [ -z "${HELM:-}" ]; then
  tgz="$(fetch helm.tgz "$HELM_URL" "$HELM_SHA")"; tar -xzf "$tgz" -C "$TOOLS" linux-amd64/helm; HELM="$TOOLS/linux-amd64/helm"
fi
CHART="$(fetch kyverno-3.9.1.tgz "$CHART_URL" "$CHART_SHA")"
KCFG="$WORK/kubeconfig"
k() { "$KUBECTL" --kubeconfig "$KCFG" "$@"; }
kflux() { k --as=system:serviceaccount:flux-system:kustomize-controller "$@"; }

# ---- registry, OpenBao, throwaway keys -------------------------------------------------------------
# A pinned 10.251.x.0/24, this repo's range for throwaway docker networks (specpulse-readback-auth.sh,
# relay-archive-restore-drill.sh), never docker's default pool: on a runner whose pool is used up, docker
# takes 192.168.x.0/20, which overlaps the LAN and breaks its routing. The third octet is random in
# 160-223 so concurrent runs rarely meet; a taken one is retried with another.
SUBNET=""
for _ in 1 2 3 4 5 6 7 8; do
  s="10.251.$((160 + RANDOM % 64)).0/24"
  if out="$(docker network create --subnet "$s" "$NET" 2>&1)"; then SUBNET="$s"; break; fi
done
[ -n "$SUBNET" ] || fail "no 10.251.x.0/24 network for $NET: $out"
printf '{"distSpecVersion":"1.1.1","storage":{"rootDirectory":"/tmp/zot"},"http":{"address":"0.0.0.0","port":"5000"},"log":{"level":"warn"}}\n' >"$WORK/zot.json"
chmod 644 "$WORK/zot.json"
docker run -d --name "$ZOT" --network "$NET" -p 127.0.0.1::5000 -v "$WORK/zot.json:/etc/zot/config.json:ro" "$ZOT_IMAGE" >/dev/null
docker run -d --name "$BAO" --network "$NET" --cap-add IPC_LOCK -e HOME=/tmp --entrypoint bao "$BAO_IMAGE" \
  server -dev -dev-root-token-id=root -dev-listen-address=0.0.0.0:8200 >/dev/null
bx() { docker exec -e BAO_ADDR=http://127.0.0.1:8200 -e BAO_TOKEN=root "$BAO" bao "$@"; }
i=0; until bx status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 100 ] || fail "bao did not start"; sleep 0.2; done
bx secrets enable transit >/dev/null
for key in throwaway-active throwaway-standby; do
  bx write -f "transit/keys/$key" type=ecdsa-p256 exportable=false allow_plaintext_backup=false >/dev/null
done
ZPORT="$(docker port "$ZOT" 5000/tcp | head -1 | sed 's/.*://')"
TAGS=("127.0.0.1:$ZPORT/workbricks/sandbox:signed-active" "127.0.0.1:$ZPORT/workbricks/sandbox-router:signed-standby"
  "127.0.0.1:$ZPORT/workbricks/sandbox:unsigned" "127.0.0.1:$ZPORT/workbricks/unlisted:signed-unlisted")
i=0; until curl -fsS "http://127.0.0.1:$ZPORT/v2/" >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 100 ] || fail "zot did not start"; sleep 0.2; done
mkdir -p "$WORK/bao" "$WORK/build"; chmod 777 "$WORK/bao"
cos() { # cosign inside the network, so the reference it signs is the one admission sees
  docker run --rm --network "$NET" -u "$(id -u):$(id -g)" -e HOME=/w -e VAULT_ADDR="http://$BAO:8200" -e VAULT_TOKEN=root \
    -e COSIGN_YES=true -v "$COSIGN:/cosign:ro" -v "$WORK/bao:/w" -w /w --entrypoint /cosign "$BAO_IMAGE" "$@"
}
cos public-key --key hashivault://throwaway-active >"$WORK/active.pem"
cos public-key --key hashivault://throwaway-standby >"$WORK/standby.pem"
grep -q "BEGIN PUBLIC KEY" "$WORK/active.pem" && grep -q "BEGIN PUBLIC KEY" "$WORK/standby.pem" || fail "no public keys"

push() { # repo label -> in-network digest reference
  printf 'FROM scratch\nLABEL wbimg=%s\nCOPY f /f\n' "$2" >"$WORK/build/Dockerfile"; echo "$2" >"$WORK/build/f"
  docker build -q -t "127.0.0.1:$ZPORT/$1:$2" "$WORK/build" >/dev/null
  docker push -q "127.0.0.1:$ZPORT/$1:$2" >/dev/null
  local dg
  dg="$(curl -fsSI -H 'Accept: application/vnd.oci.image.manifest.v1+json' -H 'Accept: application/vnd.docker.distribution.manifest.v2+json' \
    "http://127.0.0.1:$ZPORT/v2/$1/manifests/$2" | tr -d '\r' | awk -F': ' 'tolower($1)=="docker-content-digest"{print $2}')"
  [ -n "$dg" ] || fail "no digest for $1:$2"
  echo "$ZOT:5000/$1@$dg"
}
SIGNED="$(push workbricks/sandbox signed-active)"
STANDBY="$(push workbricks/sandbox-router signed-standby)"
UNSIGNED="$(push workbricks/sandbox unsigned)"
UNLISTED="$(push workbricks/unlisted signed-unlisted)"
sign() { cos sign --key "hashivault://$1" --allow-http-registry --tlog-upload=false --use-signing-config=false \
  --new-bundle-format=false -a test=wbimg "$2" >"$WORK/sign.log" 2>&1 || { cat "$WORK/sign.log" >&2; fail "sign $2"; }; }
sign throwaway-active "$SIGNED"
sign throwaway-standby "$STANDBY"
sign throwaway-active "$UNLISTED"
# missing: a digest zot never received, in a repository it serves (the registry answers MANIFEST_UNKNOWN);
# the only role whose refusal may be "missing image" here.
MISSING="$ZOT:5000/workbricks/sandbox@sha256:$(printf '%s' 'workbricks-c1-images negative test: no such image' | sha256sum | cut -d' ' -f1)"
cat >"$WORK/images.json" <<EOF
{"signed": "$SIGNED", "signed-standby": "$STANDBY", "unsigned": "$UNSIGNED", "tag": "$ZOT:5000/workbricks/sandbox:signed-active",
 "foreign": "mirror.gcr.io/library/busybox@${UNSIGNED##*@}", "unlisted": "$UNLISTED", "missing": "$MISSING",
 "unserved": ["missing"]}
EOF
cp "$WORK/images.json" "$ART/kind-images.json"

# ---- the cluster ------------------------------------------------------------------------------------
KIND_EXPERIMENTAL_DOCKER_NETWORK="$NET" "$KIND" create cluster --name "$CL" --image "$NODE_IMAGE" --kubeconfig "$KCFG" --wait 180s >/dev/null
"$HELM" install kyverno "$CHART" --kubeconfig "$KCFG" -n kyverno --create-namespace \
  --set backgroundController.enabled=false --set cleanupController.enabled=false \
  --set reportsController.enabled=false --set admissionController.replicas=1 --wait --timeout 10m >/dev/null

# Flux's identity, as on the cluster (workbricks-release's guards admit Jobs only from it).
k create namespace flux-system >/dev/null
k -n flux-system create serviceaccount kustomize-controller >/dev/null
k create clusterrolebinding wbimg-flux --clusterrole=cluster-admin --serviceaccount=flux-system:kustomize-controller >/dev/null
for f in namespaces.yaml priority-class.yaml resource-quotas.yaml reconciler-rbac.yaml cell-admission-guards.yaml; do
  k apply -f "$OP/$f" >/dev/null
done

# The two units as Flux renders them. workbricks-c1-images ($POL) holds the two policies and the ReplicaSet guard. The
# workbricks-release unit ($REL) holds its own objects (namespace, guards: applied now) and ships the
# negative tests ($DIR: applied after the policies, minus the Cilium policy, which kindnet does not enforce,
# with the kind image roles in place of the live ones). Flux labels what a Kustomization applies with its
# name and namespace, and the guards admit a Flux-written Job only with workbricks-release's: the Jobs get
# the labels of the Flux unit whose path renders them (clusters/ai/workbricks-release.yaml).
k kustomize "$POL" >"$WORK/policy-unit.yaml"
k kustomize "$REL" >"$WORK/release.yaml"
k kustomize "$DIR" >"$WORK/tests.yaml"
"$PY" - "$WORK" "$ZOT" "$REPO_ROOT" <<'PYX'
import json, sys, yaml
work, zot, root = sys.argv[1], sys.argv[2], sys.argv[3]
load = lambda f: [d for d in yaml.safe_load_all(open(f)) if d]
ident = lambda d: (d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"])
release, tests = load(f"{work}/release.yaml"), {ident(d) for d in load(f"{work}/tests.yaml")}
(flux,) = load(f"{root}/kubernetes/apps/clusters/ai/workbricks-release.yaml")
assert flux["spec"]["path"] == "./kubernetes/apps/infrastructure/workbricks-release", flux["spec"]["path"]
labels = {"kustomize.toolkit.fluxcd.io/name": flux["metadata"]["name"],
          "kustomize.toolkit.fluxcd.io/namespace": flux["metadata"]["namespace"]}
assert tests <= {ident(d) for d in release}, "the workbricks-release unit does not ship the negative tests"
docs = [d for d in release if ident(d) in tests]
# The unit's own objects, labelled as Flux labels them: the signer's CronJob among them is admitted only
# from Flux with this unit's labels, as the negative-test Jobs are.
own = [d for d in release if ident(d) not in tests]
for d in own:
    d["metadata"].setdefault("labels", {}).update(labels)
json.dump({"apiVersion": "v1", "kind": "List", "items": own}, open(f"{work}/release-own.json", "w"))
unit = load(f"{work}/policy-unit.yaml")
pol = [d for d in unit if d["kind"] == "ImageValidatingPolicy"]
guard = [d for d in unit if d["kind"] != "ImageValidatingPolicy"]
assert len(pol) == 2, "the policies' unit holds the two policies"
# And the ReplicaSet guard, applied as it is (no substitution): Kyverno never sees a ReplicaSet.
assert [(d["kind"], d["metadata"]["name"]) for d in guard] == [
    ("ValidatingAdmissionPolicy", "workbricks-c1-data-replicasets"),
    ("ValidatingAdmissionPolicyBinding", "workbricks-c1-data-replicasets")], "the policies' unit holds the guard, nothing else"
json.dump({"apiVersion": "v1", "kind": "List", "items": guard}, open(f"{work}/replicaset-guard.json", "w"))
assert [p["metadata"]["name"] for p in pol] == ["workbricks-c1-images", "workbricks-c1-images-ephemeral"], "two policies"
unit_re = r"^registry\\.chifor\\.me/workbricks/"  # as the CEL source holds it: two backslashes
for p in pol:
    spec = p["spec"]
    names = [a["name"] for a in spec["attestors"]]
    assert names == ["active", "standby"], names
    for a, f in zip(spec["attestors"], ("active.pem", "standby.pem")):
        a["cosign"]["key"]["data"] = open(f"{work}/{f}").read()
    assert spec["matchImageReferences"] == [{"glob": "registry.chifor.me/workbricks/*"}], spec["matchImageReferences"]
    spec["matchImageReferences"] = [{"glob": f"{zot}:5000/workbricks/*"}]
    hits = [v for v in spec["validations"] if unit_re in v["expression"]]
    assert len(hits) == 1, "one unit-pattern rule"
    hits[0]["expression"] = hits[0]["expression"].replace(unit_re, f"^{zot}:5000/workbricks/")
    assert "credentials" not in spec, "the real policy sets no credentials"
    spec["credentials"] = {"allowInsecureRegistry": True}
json.dump({"apiVersion": "v1", "kind": "List", "items": pol}, open(f"{work}/policy.json", "w"))
rest = [d for d in docs if d["kind"] not in ("ImageValidatingPolicy", "CiliumNetworkPolicy")]
cm = [d for d in rest if d["kind"] == "ConfigMap"]
assert len(cm) == 1 and "live-images.json" in cm[0]["data"]
cm[0]["data"]["live-images.json"] = open(f"{work}/images.json").read()
jobs = [d for d in rest if d["kind"] == "Job"]
assert len(jobs) == 3, "one Job per cell namespace"
for j in jobs:
    j["metadata"].setdefault("labels", {}).update(labels)
json.dump({"apiVersion": "v1", "kind": "List", "items": [d for d in rest if d["kind"] != "Job"]}, open(f"{work}/unit-rest.json", "w"))
json.dump({"apiVersion": "v1", "kind": "List", "items": jobs}, open(f"{work}/unit-jobs.json", "w"))
# The same Job as Flux would write it from the policies' unit: the guards must refuse it.
other = json.loads(json.dumps(jobs[0]))
other["metadata"]["name"] = "wbimg-other-unit"
other["metadata"]["labels"]["kustomize.toolkit.fluxcd.io/name"] = "workbricks-c1-images"
json.dump(other, open(f"{work}/job-other-unit.json", "w"))
PYX
kflux apply -f "$WORK/release-own.json" >/dev/null || fail "workbricks-release refused its own objects from Flux"
k apply -f "$WORK/policy.json" >/dev/null
k apply -f "$WORK/replicaset-guard.json" >/dev/null
# The guard is live once the API server has type-checked its current generation, with no warnings (what the runbook has
# the operator check before the exception merges).
i=0; until k get validatingadmissionpolicy workbricks-c1-data-replicasets -o json >"$ART/replicaset-guard-status.json" &&
  "$PY" -c 'import json,sys; v=json.load(open(sys.argv[1])); s=v.get("status") or {}
sys.exit(0 if s.get("observedGeneration") == v["metadata"]["generation"] and not (s.get("typeChecking") or {}).get("expressionWarnings") else 1)' \
    "$ART/replicaset-guard-status.json"; do
  i=$((i + 1)); [ $i -lt 60 ] || { cat "$ART/replicaset-guard-status.json" >&2; fail "the ReplicaSet guard is not type-checked, or warns"; }; sleep 2
done
for p in workbricks-c1-images workbricks-c1-images-ephemeral; do
  i=0; until [ "$(k get imagevalidatingpolicy "$p" -o jsonpath='{.status.conditionStatus.ready}' 2>/dev/null)" = true ]; do
    i=$((i + 1)); [ $i -lt 90 ] || { k get imagevalidatingpolicy "$p" -o yaml >&2; fail "policy $p not ready"; }; sleep 2
  done
done
k get imagevalidatingpolicy -o json >"$ART/policy-status.json"
k get validatingwebhookconfigurations -o json >"$ART/webhooks.json"
# autogen took: the pods policy's webhook also covers the workload kinds the reconciler writes.
"$PY" - "$ART/webhooks.json" <<'PYX' || fail "the policy's webhook does not cover the workload kinds"
import json, sys
hooks = [h for w in json.load(open(sys.argv[1]))["items"] for h in w.get("webhooks", [])]
mine = [h for h in hooks if h["name"].endswith("-workbricks-c1-images")]
res = {r for h in mine for rule in h.get("rules", []) for r in rule["resources"]}
need = {"pods", "deployments", "statefulsets", "daemonsets", "jobs", "cronjobs"}
assert need <= res, sorted(res)
eph = [h for h in hooks if h["name"].endswith("-workbricks-c1-images-ephemeral")]
assert {r for h in eph for rule in h.get("rules", []) for r in rule["resources"]} == {"pods/ephemeralcontainers"}
assert all(h["failurePolicy"] == "Fail" for h in mine + eph)
# Scope: each fine-grained webhook (pods with autogen, ephemeral containers) selects the cell's namespaces only
# (Kyverno adds its own exclusions, which only narrow it). With failurePolicy Fail and a 15 s timeout, that is
# what keeps a Kyverno outage from stalling pod writes in every other namespace.
for h in mine + eph:
    assert (h.get("namespaceSelector") or {}).get("matchLabels") == {"workbricks/cell": "c1"}, (h["name"], h.get("namespaceSelector"))
PYX

# Targets for the update cases: a signed Deployment (no replicas) and a signed Pod per cell namespace.
# Their creation is itself a positive check (a real create, not a dry run).
NSS="workbricks-c1 workbricks-c1-data workbricks-c1-sandbox"
for ns in $NSS; do
  "$PY" - "$ns" "$SIGNED" <<'PYX' | k apply -f - >/dev/null || fail "signed targets refused in $ns"
import json, sys
ns, img = sys.argv[1], sys.argv[2]
c = {"name": "c0", "image": img, "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"cpu": "50m", "memory": "32Mi"}},
     "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True, "runAsUser": 65532,
                         "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}}
ps = {"automountServiceAccountToken": False, "priorityClassName": "workbricks-low", "containers": [c],
      "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}}
lab = {"app.kubernetes.io/name": "wbimg-target"}
print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
  {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "wbimg-target", "namespace": ns},
   "spec": {"replicas": 0, "selector": {"matchLabels": lab}, "template": {"metadata": {"labels": lab}, "spec": ps}}},
  {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "wbimg-target", "namespace": ns, "labels": lab},
   "spec": dict(ps, restartPolicy="Never")}]}))
PYX
done

# Control: the same unsigned image in an unlabelled namespace is admitted.
k create namespace wbimg-plain >/dev/null
k -n wbimg-plain run plain --image="$UNSIGNED" --restart=Never --dry-run=server -o name >/dev/null || fail "unlabelled namespace refused an unsigned image"

# ---- run 1: the real Jobs, in-cluster, as the reconciler ---------------------------------------------
# As Flux: the negative tests' ConfigMap lives in workbricks-release, whose guards admit ConfigMaps only from Flux.
kflux apply -f "$WORK/unit-rest.json" >/dev/null || fail "workbricks-release refused the negative tests' objects from Flux"
kflux apply -f "$WORK/unit-jobs.json" >/dev/null || fail "workbricks-release refused the test Jobs from Flux"
if out="$(kflux create --dry-run=server -o name -f "$WORK/job-other-unit.json" 2>&1)"; then
  fail "workbricks-release admitted a Flux-written Job labelled as another unit's"
fi
[[ "$out" == *"only from the flux-system/workbricks-release Kustomization"* ]] ||
  fail "a Flux-written Job labelled as another unit's was refused, but not by the guard: $out"
if k -n workbricks-release create job wbimg-manual --image=busybox --dry-run=server -o name >/dev/null 2>&1; then
  fail "workbricks-release admitted a Job from someone other than Flux"
fi
# The test Jobs' ServiceAccount can impersonate the reconciler, so nobody but the guarded path may run as it
# or mint its token. Each refusal must come from the named guard (its message), not from anything else.
"$PY" - "$UNSIGNED" "$WORK" <<'PYX'
import json, sys
c = {"name": "c0", "image": sys.argv[1], "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True,
     "runAsUser": 65532, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}}
ps = {"serviceAccountName": "workbricks-c1-images-test", "restartPolicy": "Never", "containers": [c],
      "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}}
meta = {"name": "wbimg-as-test-sa", "namespace": "workbricks-release",
        "labels": {"app.kubernetes.io/name": "workbricks-c1-images-test"}}
json.dump({"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": ps}, open(f"{sys.argv[2]}/as-test-sa-Pod.json", "w"))
json.dump({"apiVersion": "batch/v1", "kind": "Job", "metadata": meta, "spec": {"backoffLimit": 0, "template": {
    "metadata": {"labels": meta["labels"]}, "spec": ps}}}, open(f"{sys.argv[2]}/as-test-sa-Job.json", "w"))
PYX
for kindname in Pod Job; do
  if out="$(k create --dry-run=server -o name -f "$WORK/as-test-sa-$kindname.json" 2>&1)"; then
    fail "workbricks-release admitted a hand-made $kindname as workbricks-c1-images-test"
  fi
  want="Jobs in workbricks-release come only from Flux"
  [ "$kindname" = Pod ] && want="Pods in workbricks-release come only from the job-controller"
  [[ "$out" == *"$want"* ]] || fail "hand-made $kindname as workbricks-c1-images-test refused, but not by the guard: $out"
done
if out="$(k -n workbricks-release create token workbricks-c1-images-test 2>&1)"; then
  fail "workbricks-release minted a token for workbricks-c1-images-test outside a pod"
fi
[[ "$out" == *"Tokens for workbricks-release ServiceAccounts come only from a kubelet"* ]] ||
  fail "a TokenRequest for workbricks-c1-images-test was refused, but not by the guard: $out"
# ConfigMaps hold the signer's code: only Flux writes them (the unit's own, applied above as Flux), and the
# controller-manager's root-ca-cert-publisher kube-root-ca.crt, which it re-creates after a delete. The operator's
# create, and its update of kube-root-ca.crt, are refused by the named guard.
if out="$(k -n workbricks-release create configmap wbimg-manual --from-literal=signer.py=x --dry-run=server -o name 2>&1)"; then
  fail "workbricks-release admitted a ConfigMap from someone other than Flux"
fi
[[ "$out" == *"ConfigMaps in workbricks-release come only from Flux"* ]] ||
  fail "a hand-made ConfigMap was refused, but not by the guard: $out"
k -n workbricks-release delete configmap kube-root-ca.crt >/dev/null || fail "no kube-root-ca.crt in workbricks-release to delete"
i=0; until k -n workbricks-release get configmap kube-root-ca.crt -o name >/dev/null 2>&1; do
  i=$((i + 1)); [ $i -lt 60 ] || fail "the root-ca-cert-publisher did not re-create kube-root-ca.crt under the ConfigMap guard"; sleep 1
done
if out="$(k -n workbricks-release label configmap kube-root-ca.crt wbimg/probe=x --dry-run=server 2>&1)"; then
  fail "workbricks-release admitted the operator's update of kube-root-ca.crt"
fi
[[ "$out" == *"ConfigMaps in workbricks-release come only from Flux"* ]] ||
  fail "the operator's update of kube-root-ca.crt was refused, but not by the guard: $out"
rc=0
for j in workbricks-c1-images-test-c1 workbricks-c1-images-test-data workbricks-c1-images-test-sandbox; do
  i=0
  until s="$(k -n workbricks-release get job "$j" -o jsonpath='{.status.succeeded}/{.status.failed}')" && [ "$s" != / ]; do
    i=$((i + 1)); [ $i -lt 150 ] || { k -n workbricks-release describe job "$j" >&2; fail "$j did not finish"; }; sleep 4
  done
  k -n workbricks-release logs "job/$j" >"$ART/job-$j.log" 2>&1 || true
  grep '^RESULT ' "$ART/job-$j.log" | sed 's/^RESULT //' >"$ART/job-$j.json" || true
  ok="$("$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["ok"], d["summary"])' "$ART/job-$j.json" 2>/dev/null || echo "no-result")"
  echo "job $j: succeeded/failed=$s result=$ok"
  [ "$s" = 1/ ] && [[ "$ok" == True* ]] || rc=1
done
[ $rc -eq 0 ] || fail "a negative-test Job failed (logs in $ART)"

# ---- run 2: the host runner, every case including as=admin, reasons checked ---------------------------
PPORT=$((20000 + RANDOM % 20000))
k proxy --port="$PPORT" >"$WORK/proxy.log" 2>&1 & PROXY_PID=$!
i=0; until curl -fsS "http://127.0.0.1:$PPORT/version" >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "kubectl proxy"; sleep 0.2; done
for ns in $NSS; do
  "$PY" "$DIR/admission_cases.py" --cases "$DIR/cases.json" --images "$WORK/images.json" --namespace "$ns" \
    --api "http://127.0.0.1:$PPORT" --admin --check-reasons --wait-seconds 60 --runner kind-host \
    --out "$ART/host-$ns.json" >"$ART/host-$ns.log" || { cat "$ART/host-$ns.log" >&2; rc=1; }
  "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print("host", d["namespace"], d["summary"])' "$ART/host-$ns.json"
done
[ $rc -eq 0 ] || fail "a host case failed (results in $ART)"

# ---- the ReplicaSet guard (policy/replicaset-guard.yaml), with real writes in workbricks-c1-data ---------------
# Staged before any bootstrap-controller image exception, so every image here is signed and the image policy admits it:
# a refusal can come only from the guard, and an admission is not an exception's. A Deployment written as admin whose
# template carries an init container named bootstrap-controller: the real deployment-controller's CREATE of its
# ReplicaSet and its scale-down (an UPDATE) are admitted, an admin's label patch on that ReplicaSet is refused. A
# standalone ReplicaSet carrying the init container, with replicas and scaled to 0, is refused as admin. An ordinary
# ReplicaSet without it (an unsigned image, no replicas) is admitted and patched as admin: the guard looks at no other.
"$PY" - "$DIR" "http://127.0.0.1:$PPORT" "$SIGNED" "$UNSIGNED" "$ART/replicaset-guard.json" <<'PYX' || fail "the ReplicaSet guard (see $ART/replicaset-guard.json)"
import atexit, json, sys, time
import yaml
sys.path.insert(0, sys.argv[1])
import admission_cases as ac
api, signed, unsigned, out = ac.Api(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
NS, SA = "workbricks-c1-data", "system:serviceaccount:kube-system:"
rec, results = {"checks": {}}, []

def save():  # also when an assert below stops the run: the checks so far are the evidence
    json.dump(rec, open(out, "w"), indent=2)

atexit.register(save)
(vap,) = [d for d in yaml.safe_load_all(open(f"{sys.argv[1]}/policy/replicaset-guard.yaml")) if d and d["kind"] == "ValidatingAdmissionPolicy"]
(guard_msg,) = [v["message"] for v in vap["spec"]["validations"]]
refusal = f"ValidatingAdmissionPolicy '{vap['metadata']['name']}' with binding '{vap['metadata']['name']}' denied request: {guard_msg}"
rs_path, merge = f"/apis/apps/v1/namespaces/{NS}/replicasets", "application/merge-patch+json"
lab = lambda v: {"app.kubernetes.io/name": "wbimg-guard", "wbimg/guard": v}

def spec(image, bootstrap):
    s = {"automountServiceAccountToken": False, "priorityClassName": "workbricks-low", "containers": [ac.container("c0", image)],
         "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}}
    if bootstrap:
        s["initContainers"] = [ac.container("bootstrap-controller", image)]
    return s

def obj(kind, v, replicas, image, bootstrap):
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": f"wbimg-guard-{v}", "namespace": NS, "labels": lab(v)},
            "spec": {"replicas": replicas, "selector": {"matchLabels": lab(v)},
                     "template": {"metadata": {"labels": lab(v)}, "spec": spec(image, bootstrap)}}}

def get(path):
    code, body = api.call("GET", path)
    assert code == 200, (path, code, body.get("message"))
    return body

def rs_write(name, method, path, body, user, ctype, want):
    """A REAL write of a ReplicaSet: admitted (2xx), or refused by the guard with its whole message."""
    code, resp = api.call(method, f"{path}?fieldManager=wbimg-test", body, user, ctype)
    msg = str(resp.get("message", ""))
    outcome = "admit" if 200 <= code < 300 else ("guard" if code >= 400 and refusal in msg else "other")
    rec["checks"][name] = {"as": user or "admin", "code": code, "outcome": outcome, "want": want,
                           "pass": outcome == want, "message": msg[:600]}
    return outcome == want

def wait(name, probe, seconds=180):
    deadline, ok = time.monotonic() + seconds, False
    while time.monotonic() < deadline and not ok:
        ok = probe()
        ok or time.sleep(2)
    rec["checks"][name] = {"outcome": "done" if ok else "timed out", "pass": ok}
    return ok

owner = lambda r: [(o["apiVersion"], o["kind"], o["name"]) for o in r["metadata"].get("ownerReferences", []) if o.get("controller")]
mine = lambda: get(f"{rs_path}?labelSelector=wbimg%2Fguard%3Ddeploy")["items"]
# The real deployment-controller: its CREATE of a ReplicaSet carrying the init container, for the admin's Deployment.
dpath = f"/apis/apps/v1/namespaces/{NS}/deployments"
code, body = api.call("POST", f"{dpath}?fieldManager=wbimg-test", obj("Deployment", "deploy", 1, signed, True))
rec["checks"]["Deployment carrying bootstrap-controller as admin"] = {"code": code, "pass": code == 201,
                                                                      "message": str(body.get("message", ""))[:600]}
assert code == 201, (code, body.get("message"))
results.append(wait("the deployment-controller's ReplicaSet", lambda: [owner(r) for r in mine()] == [
    [("apps/v1", "Deployment", "wbimg-guard-deploy")]] and mine()[0]["spec"].get("replicas") == 1))
(drs,) = mine()
assert [c["name"] for c in drs["spec"]["template"]["spec"]["initContainers"]] == ["bootstrap-controller"], drs["spec"]["template"]
label = {"metadata": {"labels": {"wbimg/probe": "x"}}}
results.append(rs_write("label patch on the Deployment's ReplicaSet as admin", "PATCH", f"{rs_path}/{drs['metadata']['name']}",
                        label, None, merge, "guard"))
# Its scale-down: the deployment-controller UPDATEs the ReplicaSet (a full update, not /scale).
code, body = api.call("PATCH", f"{dpath}/wbimg-guard-deploy?fieldManager=wbimg-test", {"spec": {"replicas": 0}}, None, merge)
assert code == 200, (code, body.get("message"))

def scaled_down():
    d, old = get(f"{dpath}/wbimg-guard-deploy"), get(f"{rs_path}/{drs['metadata']['name']}")
    return (d.get("status", {}).get("observedGeneration") == d["metadata"]["generation"]
            and old["spec"].get("replicas") == 0)

results.append(wait("the deployment-controller's scale-down of its ReplicaSet", scaled_down))
# A standalone ReplicaSet carrying the init container, as admin: refused with replicas and scaled to 0 alike.
carrying = lambda n: obj("ReplicaSet", f"standalone-{n}", n, signed, True)
results += [
    rs_write("standalone ReplicaSet carrying bootstrap-controller as admin", "POST", rs_path, carrying(1),
             None, "application/json", "guard"),
    rs_write("standalone ReplicaSet carrying bootstrap-controller, scaled to 0, as admin", "POST", rs_path,
             carrying(0), None, "application/json", "guard"),
]
# The controllers' metadata writes on a ReplicaSet that already carries it are admitted (impersonated: neither has a
# reason to write one here), the replicaset-controller's as a PUT (its role grants update, not patch).

def put(name, path, change, user, want):
    for _ in range(3):  # a 409 (the deployment-controller wrote in between) is retried, never a verdict
        body = get(path)
        change(body)
        ok = rs_write(name, "PUT", path, body, user, "application/json", want)
        if rec["checks"][name]["code"] != 409:
            break
    return ok

relabel = lambda b: b["metadata"].setdefault("labels", {}).update({"wbimg/probe": "y"})
dpath_rs = f"{rs_path}/{drs['metadata']['name']}"
results += [
    put("label update on the Deployment's ReplicaSet as the replicaset-controller", dpath_rs, relabel,
        SA + "replicaset-controller", "admit"),
    rs_write("label patch on the Deployment's ReplicaSet as the garbage collector", "PATCH", dpath_rs, label,
             SA + "generic-garbage-collector", merge, "admit"),
]
# An ordinary ReplicaSet (no bootstrap-controller): the guard does not look at it. But an UPDATE that ADDS the init
# container to it is refused, whoever writes it: the guard checks the template as it would be stored, and the two
# controllers' allowance needs the old object to carry it already.
ordinary = obj("ReplicaSet", "ordinary", 0, unsigned, False)
ordinary_path = f"{rs_path}/wbimg-guard-ordinary"
add_init = {"spec": {"template": {"spec": {"initContainers": [ac.container("bootstrap-controller", signed)]}}}}
results += [
    rs_write("ordinary ReplicaSet as admin", "POST", rs_path, ordinary, None, "application/json", "admit"),
    rs_write("label patch on the ordinary ReplicaSet as admin", "PATCH", ordinary_path, label, None, merge, "admit"),
    rs_write("init container added to the ordinary ReplicaSet as admin", "PATCH", ordinary_path, add_init, None, merge,
             "guard"),
    rs_write("init container added to the ordinary ReplicaSet as the garbage collector", "PATCH", ordinary_path, add_init,
             SA + "generic-garbage-collector", merge, "guard"),
    put("init container added to the ordinary ReplicaSet as the replicaset-controller", ordinary_path,
        lambda b: b["spec"]["template"]["spec"].update(initContainers=add_init["spec"]["template"]["spec"]["initContainers"]),
        SA + "replicaset-controller", "guard"),
]
assert "initContainers" not in get(ordinary_path)["spec"]["template"]["spec"], "the ordinary ReplicaSet became a carrying one"
rec["ok"] = all(results)
print("replicaset guard:", json.dumps({k: v.get("outcome", v.get("code")) for k, v in rec["checks"].items()}))
assert rec["ok"], [k for k, v in rec["checks"].items() if v.get("pass") is False]
PYX

# ---- the registry stopped: no missing-image pass, and the policy fails closed on UPDATE ---------------
# Each probe passes only on an API-server answer that admission_cases.fail_closed() attributes to the pods policy:
# its webhook's "Policy workbricks-c1-images error:" naming the stopped registry, or the API server's timeout on
# that fail-closed webhook. A transport failure, a missing update target or another refusal fails the run.
docker stop "$ZOT" >/dev/null
"$PY" - "$DIR" "http://127.0.0.1:$PPORT" "$ZOT" "$ART/registry-down.json" <<'PYX' || fail "registry-down checks (see $ART/registry-down.json)"
import hashlib, json, sys
sys.path.insert(0, sys.argv[1])
import admission_cases as ac
api, zot, out = ac.Api(sys.argv[2]), sys.argv[3], sys.argv[4]
pol = "workbricks-c1-images"
# The update target exists (a real read, through the same proxy), so a refusal of its patch is not a 404.
code, body = api.call("GET", "/api/v1/namespaces/workbricks-c1/pods/wbimg-target")
assert code == 200 and body.get("metadata", {}).get("name") == "wbimg-target", ("update target", code, body)
# A digest Kyverno has never seen (no cache can answer for it), in a repository the registry served.
ref = f"{zot}:5000/workbricks/sandbox@sha256:" + hashlib.sha256(b"wbimg registry down").hexdigest()
case = {"id": "registry-down", "kind": "Deployment", "containers": ["x"]}
ccode, cbody = api.call("POST", "/apis/apps/v1/namespaces/workbricks-c1/deployments?dryRun=All",
                        ac.manifest(case, {"x": ref}, "workbricks-c1"))
lcode, lbody = api.call("PATCH", "/api/v1/namespaces/workbricks-c1/pods/wbimg-target?dryRun=All",
                        {"metadata": {"labels": {"wbimg/probe": "registry-down"}}}, None, "application/merge-patch+json")
create, label = ac.fail_closed(ccode, cbody, pol, zot), ac.fail_closed(lcode, lbody, pol, zot)
rec = {"create_new_digest": {"code": ccode, "verdict": create, "message": str(cbody.get("message", ""))[:600]},
       "label_patch_signed_pod": {"code": lcode, "verdict": label, "message": str(lbody.get("message", ""))[:600]}}
json.dump(rec, open(out, "w"), indent=2)
print("registry down:", json.dumps({k: v["verdict"] for k, v in rec.items()}))
assert create in ("policy-error", "webhook-timeout") and label in ("policy-error", "webhook-timeout"), rec
PYX

"$PY" - "$ART" "$DIR" <<'PYX'
import glob, json, sys
art = sys.argv[1]
sys.path.insert(0, sys.argv[2])
import admission_cases as ac
runs = {p.rsplit("/", 1)[1][:-5]: json.load(open(p)) for p in sorted(glob.glob(f"{art}/job-*.json") + glob.glob(f"{art}/host-*.json"))}
expected = [f"job-workbricks-c1-images-test-{j}" for j in ("c1", "data", "sandbox")] + \
           [f"host-{ns}" for ns in ("workbricks-c1", "workbricks-c1-data", "workbricks-c1-sandbox")]
problems = ac.kind_gate(runs, ac.load_cases(f"{sys.argv[2]}/cases.json"), expected)
guard = json.load(open(f"{art}/replicaset-guard.json"))
if guard.get("ok") is not True:
    problems.append("replicaset-guard: not ok")
json.dump({"ok": not problems, "problems": problems, "runs": {k: r.get("summary") for k, r in runs.items()},
           "registry_down": json.load(open(f"{art}/registry-down.json")),
           "replicaset_guard": {k: v.get("outcome") for k, v in guard.get("checks", {}).items()}},
          open(f"{art}/summary.json", "w"), indent=2)
for p in problems:
    print("GATE:", p, file=sys.stderr)
PYX
grep -q '"ok": true' "$ART/summary.json" || fail "summary not ok (problems in $ART/summary.json)"
echo "OK: every case passed in every cell namespace (results in $ART)"
