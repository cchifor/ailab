#!/bin/bash
# Renders the VM site (relay issue 1051; docs/runbooks/relay-agent-runtime.md) under the SAME digest-pinned kustomize image as
# scripts/manifest-lint.sh. The hub's components are included by no Flux path, so manifest-lint.sh does not build them. Proves:
#   * the live hub has no part of it;
#   * switch 1 (relay-vm-sites with relay-vm-site-approvals), and all of its components together, change of the Relay
#     Deployment only variables, mounts, volumes and one container, which runs the hub's own image; and add the objects that
#     are named here and no other. Every other member of the Deployment and every other object stay as they are;
#   * `relay_agent_runtime.py off`, the way back when the hub is down, makes of a tree with every switch on the hub of before,
#     byte for byte;
#   * nothing but the component gives the hub the owner's exception (RELAY_VM_AGENT_ASSERTED_BINDING);
#   * with an approver named, the file with the approvals is made by External Secrets out of the reviewed ConfigMap;
#   * what kustomize makes is what scripts/relay_agent_chart_contract.py reads from the files, so its comparison with Relay's
#     chart is a comparison of the pod that would run;
#   * the agent's tree gives the Job the image, the epoch and the run of generated.yaml, and applies no placeholder object, as main has it and
#     with every value set;
#   * the part of run 2 (relay-agent-runtime/recovery), switched on, adds its own objects to that tree and changes nothing else of it;
#   * the alert for a site without a token limit fires at the first request that no LAN server answered, and says whose it was, by the pinned
#     promtool;
#   * both renders are valid by the pinned kubeconform (it fetches public schemas).
# Requires docker. Exit non-zero on the first broken expectation. CI: .gitea/workflows/manifests.yaml.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KUSTOMIZE_IMAGE="$(sed -n 's/^KUSTOMIZE_IMAGE="\(.*\)"$/\1/p' "$REPO_ROOT/scripts/manifest-lint.sh")"
KUBECONFORM_IMAGE="$(sed -n 's/^KUBECONFORM_IMAGE="\(.*\)"$/\1/p' "$REPO_ROOT/scripts/manifest-lint.sh")"
[ -n "$KUSTOMIZE_IMAGE" ] && [ -n "$KUBECONFORM_IMAGE" ] || { echo "cannot find the pinned images in scripts/manifest-lint.sh" >&2; exit 1; }
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

OVERLAY=kubernetes/apps/apps/relay
SWITCH_1="relay-vm-sites relay-vm-site-approvals"
OURS="$SWITCH_1 relay-fleet-policy"
# The overlay without these components, so that this test means the same after they are switched on.
grep -vE "^- \.\./\.\./\.\./components/($(tr ' ' '|' <<<"$OURS"))\$" "$REPO_ROOT/$OVERLAY/kustomization.yaml" > "$WORK/without.yaml"
declare -A CASES=([plain]="" [hub]="$SWITCH_1" [all]="$OURS")
for case in "${!CASES[@]}"; do
  mkdir -p "$WORK/$case"
  {
    printf 'resources: [../../repo/%s]\n' "$OVERLAY"
    if [ -n "${CASES[$case]}" ]; then
      printf 'components:\n'
      for c in ${CASES[$case]}; do printf -- '- ../../repo/kubernetes/components/%s\n' "$c"; done
    fi
  } > "$WORK/$case/kustomization.yaml"
done
mkdir "$WORK/out" "$WORK/approver" "$WORK/nobody"
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
# The hub's overlay with every switch on, and after `off`. And the approvals' component twice, whatever main has by now: without an
# approver, and with one that is nobody's.
"$PY" - "$WORK" "$REPO_ROOT" <<'PY'
import pathlib, shutil, sys, yaml
work, root = (pathlib.Path(arg) for arg in sys.argv[1:3])
sys.dont_write_bytecode = True
sys.path[:0] = [str(root / "scripts"), str(root / "scripts/tests")]
import relay_agent_pairing as pairing
import relay_agent_runtime as runtime
import test_relay_agent_pairing as rows
from test_relay_agent_runtime import Tree
with Tree() as tree:
    before = tree.read(pairing.HUB_OVERLAY)
    tree.everything_on()
    (work / "on.yaml").write_text(tree.read(pairing.HUB_OVERLAY), encoding="utf-8", newline="\n")
    (work / "generated.yaml").write_text(tree.read(runtime.GENERATED), encoding="utf-8", newline="\n")
    code, said = tree.run("off")
    assert code == 0, said
    assert tree.read(pairing.HUB_OVERLAY) == before, "`off` left something in the hub's overlay"
    (work / "back.yaml").write_text(tree.read(pairing.HUB_OVERLAY), encoding="utf-8", newline="\n")
# The agent's overlay without the part of run 2 and with it, whatever main has by now.
overlays = [runtime.recovery(runtime.text_of(root, runtime.AGENT_OVERLAY), on) for on in (False, True)]
assert [yaml.safe_load(text).get("components") for text in overlays] == [None, ["recovery"]]
for name, text in zip(("run-1", "run-2"), overlays):
    (work / f"{name}.yaml").write_text(text, encoding="utf-8", newline="\n")
for name, listed in (("nobody", []), ("approver", ["approver.yaml", "approver.sops.yaml"])):
    for path in (root / pairing.COMPONENT).iterdir():
        shutil.copy(path, work / name)
    listing = work / name / "kustomization.yaml"
    document = yaml.safe_load(listing.read_text(encoding="utf-8"))
    document["resources"] = listed
    listing.write_text(yaml.safe_dump(document), encoding="utf-8", newline="\n")
(work / "approver/approver.sops.yaml").write_text(yaml.safe_dump(rows.ENCRYPTED), encoding="utf-8", newline="\n")
PY
chmod -R a+rX "$WORK"

build() { # <dir-in-container> <output> [docker args]
  local dir="$1" output="$2"; shift 2
  docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -v "$WORK:/work:ro" "$@" -w / "$KUSTOMIZE_IMAGE" build "$dir" > "$output"
}
NOBODY="$WORK/nobody:/repo/kubernetes/components/relay-vm-site-approvals:ro"
for case in "${!CASES[@]}"; do
  build "/work/$case" "$WORK/out/$case.yaml" -v "$WORK/without.yaml:/repo/$OVERLAY/kustomization.yaml:ro" -v "$NOBODY"
done
for case in on back; do
  build "/repo/$OVERLAY" "$WORK/out/$case.yaml" -v "$WORK/$case.yaml:/repo/$OVERLAY/kustomization.yaml:ro" -v "$NOBODY"
done
build /work/hub "$WORK/out/approver.yaml" -v "$WORK/without.yaml:/repo/$OVERLAY/kustomization.yaml:ro" \
  -v "$WORK/approver:/repo/kubernetes/components/relay-vm-site-approvals:ro"
build "/repo/$OVERLAY" "$WORK/out/live.yaml"
AGENT=kubernetes/apps/relay-agent-runtime
build "/repo/$AGENT" "$WORK/out/agent.yaml"
for case in run-1 run-2; do # every value set
  build "/repo/$AGENT" "$WORK/out/agent-$case.yaml" -v "$WORK/generated.yaml:/repo/$AGENT/generated.yaml:ro" \
    -v "$WORK/$case.yaml:/repo/$AGENT/kustomization.yaml:ro"
done
cp "$WORK/generated.yaml" "$WORK/out/generated-whole.yaml"
chmod -R a+rX "$WORK/out"

"$PY" - "$WORK/out" "$REPO_ROOT" <<'PY'
import json, pathlib, sys, yaml
out, root = (pathlib.Path(arg) for arg in sys.argv[1:3])
sys.dont_write_bytecode = True
sys.path.insert(0, str(root / "scripts"))
import relay_agent_chart_contract as contract
import relay_agent_runtime as runtime


def by_name(documents):
    return {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d for d in documents if d}


def load(name):
    return by_name(yaml.safe_load_all((out / f"{name}.yaml").read_text(encoding="utf-8")))


def without_hash(documents, name):
    """DOCUMENTS with the one ConfigMap NAME-<hash> as NAME, in itself and in the one pod that mounts it. That pod has to mount it by the name that
    it has: one that is left at NAME would look right afterwards."""
    found = [key[2] for key in documents if key[:2] == ("ConfigMap", "relay-vm-agent") and key[2].startswith(f"{name}-")]
    text = json.dumps(list(documents.values()))
    assert [text.count(f'"{one}"') for one in (*found, name)] == [2, 0], f"{name}: the agent's namespace has {found}, and a pod mounts another one"
    return by_name(json.loads(text.replace(f'"{found[0]}"', f'"{name}"')))


def pod(documents):
    return documents[("Deployment", "relay", "relay")]["spec"]["template"]["spec"]


plain, files = load("plain"), contract.estate(root)
texts = {name: (out / f"{name}.yaml").read_bytes() for name in ("plain", "back", "on")}
assert texts["back"] == texts["plain"] != texts["on"], "after `off` the hub is not what it was before switch 1"
print("back: after `off` the render of the hub is byte for byte that of before switch 1")
assert runtime.EXCEPTION.encode() in texts["on"] and runtime.EXCEPTION.encode() not in texts["plain"], "the owner's exception comes from another place"
if not runtime.switches(root)["hub"]:
    assert load("live") == plain, "the live hub has a part of the VM site, and its switch is off"
    print("live: the hub has no part of it")

hub_objects = {("ConfigMap", "relay-vm-site"), ("ConfigMap", "relay-vm-site-approvals"),
               ("NetworkPolicy", "relay-vm-agent-egress"), ("Role", "relay-vm-agent-install"), ("RoleBinding", "relay-vm-agent-install"),
               ("Role", "relay-vm-agent-recovery-generation"), ("RoleBinding", "relay-vm-agent-recovery-generation"),
               ("Certificate", "relay-vm-site-binding-client"), ("PrometheusRule", "relay-vm-local-model")}
more = {("ConfigMap", "relay-fleet-policy-*"), ("ConfigMap", "relay-vm-site-policy-key-*")}
for case, objects in (("hub", hub_objects), ("all", hub_objects | more)):
    got = load(case)
    for key, document in plain.items():
        if key != ("Deployment", "relay", "relay"):
            assert got[key] == document, f"{case}: {key} changed"
    extra = {key for key in got if key not in plain}
    assert {key[1] for key in extra} == {"relay"}, extra
    hashed = {name[:-1] for _, name in objects if name.endswith("*")}
    names = {(kind, next((h + "*" for h in hashed if name.startswith(h)), name)) for kind, _, name in extra}
    assert names == objects and len(extra) == len(objects), f"{case}: added {extra}"
    parts = contract.deployment_additions(*(documents[("Deployment", "relay", "relay")] for documents in (plain, got)))
    # Every ConfigMap of a hashed name is the one the pod mounts. The approvals reach it as a Secret (`approver` below).
    mounted = {source["configMap"]["name"] for v in pod(got)["volumes"]
               for source in (v, *v.get("projected", {}).get("sources", [])) if "configMap" in source}
    assert {name for kind, _, name in extra if kind == "ConfigMap"} - {"relay-vm-site-approvals"} <= mounted, mounted
    print(f"{case}: {sorted(parts['env'])}, one container, {len(extra)} objects; nothing else of the hub changed")

named, hub = load("approver"), load("hub")
assert all(named[key] == document for key, document in hub.items()), "the approver changes something else"
assert {key[0] for key in named if key not in hub} == {"ServiceAccount", "Role", "RoleBinding", "SecretStore", "ExternalSecret", "Secret"}
(volume,) = [v for v in pod(named)["volumes"] if v["name"] == "vm-site-approvals"]
source = named[("ExternalSecret", "relay", volume["secret"]["secretName"])]["spec"]["target"]["template"]["templateFrom"][0]["configMap"]
assert set(named[("ConfigMap", "relay", source["name"])]["data"]) == {item["key"] for item in source["items"]}
print("approver: the hub's file is made of the reviewed ConfigMap")

seen = contract.flat({"hub": parts})
# The live hub has one of them already, in a component that is none of these.
assert {*seen} == {path for path in files if path.startswith("hub.")} - {"hub.env.RELAY_INFRASTRUCTURE_INSTALLATIONS"}, sorted(seen)
for path, value in files.items():
    if path.startswith("hub.") and path not in ("hub.env.RELAY_INFRASTRUCTURE_INSTALLATIONS", "hub.env.RELAY_FLEET_POLICY_EPOCH"):
        if path == "hub.volumes.fleet-policy":  # with the hash of each name
            for theirs, ours in zip(value["projected"]["sources"], seen[path]["projected"]["sources"], strict=True):
                name = theirs["configMap"]["name"]
                assert ours["configMap"]["name"].startswith(name + "-"), ours
                theirs["configMap"]["name"] = ours["configMap"]["name"]
        assert seen[path] == value, f"{path}: kustomize makes {seen[path]}, the files say {value}"
print("all: the pod is what the comparison with Relay's chart reads")

# Everything that the contract reads from the files of the agent's tree. What it reads from the hub's side is above and in `objects`.
ours = {path: value for path, value in files.items() if path.startswith(("rights.", "objects.", "job.")) and "/relay/" not in path}
# And what it does not read, because the chart has nothing of the kind: test_relay_agent_runtime.py holds what these say.
beside = {("Namespace", "relay-vm-agent"), ("NetworkPolicy", "relay-vm-agent-namespace"), ("NetworkPolicy", "relay-vm-agent-edge"),
          ("CiliumNetworkPolicy", "relay-vm-agent-kubernetes-api"), ("ServiceAccount", "relay-vm-agent-eso"), ("SecretStore", "relay-vm-agent-store"),
          ("ExternalSecret", "relay-vm-agent-proxmox-token"), ("ConfigMap", runtime.REFERENCES["fleetPolicyConfigMap"])}
RUN_2, whole = "relay-vm-agent-recovery", {}
own = by_name(yaml.safe_load_all(runtime.text_of(root, f"{runtime.RUNTIME}/recovery/recovery.yaml")))
for name, generated, second in (("agent", root / runtime.GENERATED, runtime.switches(root)["recovery"]),
                                ("agent-run-1", out / "generated-whole.yaml", False), ("agent-run-2", out / "generated-whole.yaml", True)):
    agent = without_hash(load(name), "relay-vm-agent-runtime-scripts")
    if second:
        agent = without_hash(agent, f"{RUN_2}-scripts")
        scripts = agent.pop(("ConfigMap", "relay-vm-agent", f"{RUN_2}-scripts"))
        assert set(scripts["data"]) == {"relay_agent_recovery.py"}, set(scripts["data"])
        assert {key: agent.pop(key, None) for key in own} == own, "the objects of run 2 are not the ones of their file"
    whole[name] = by_name(json.loads(json.dumps(list(agent.values()))))
    values = next(d for d in yaml.safe_load_all(generated.read_text(encoding="utf-8"))
                  if d["metadata"]["name"] == "relay-agent-runtime-values")["data"]
    assert not [key for key in agent if key[2] == "relay-agent-runtime-values"], "the values are not an object of the cluster"
    job = agent[("Job", "relay-vm-agent", "relay-vm-agent-install")]
    template = job["spec"]["template"]
    (installer,), (asks, fills) = template["spec"]["containers"], template["spec"]["initContainers"]
    assert (installer["image"], installer["args"][2], template["metadata"]["annotations"]["relay-agent-runtime/run"]) == (
        values["installer_image"], values["policy_epoch"], values["run"])
    assert asks["image"] == installer["image"] and "registry.invalid" not in fills["image"]
    given = next(v for v in template["spec"]["volumes"] if v["name"] == "site-input")["configMap"]["name"]
    assert given == f"relay-vm-agent-site-input-{values['run']}" and ("ConfigMap", "relay-vm-agent", given) in agent, given
    installer["args"][2], asks["image"] = contract.SAMPLE_EPOCH, runtime.NO_IMAGE  # both are of the release, and seen above
    key = agent[("Role", "relay-vm-agent", "relay-vm-agent-install")]["rules"][0]["resourceNames"][0]
    assert key == values["installation_key"], "the installer's right to its key is not the one of this pairing"
    read = [d for d in agent.values() if (d["kind"], d["metadata"]["name"]) not in beside]
    seen = contract.numbered(contract.flat({"rights": contract.rights(read, None), "objects": contract.specs(read, None), "job": contract.job_of(job)}))
    differing = [path for path in sorted({*seen, *ours}) if seen.get(path) != ours.get(path)]
    assert not differing, f"{name}: kustomize makes something else than the files say, or one of the two has nothing: {differing}"
    assert not [key for key in agent if key[0] == "Secret"], "a Secret in Git"
    print(f"{name}: {len(agent)} objects; the Job has the image {installer['image'].split('@')[0]}, the epoch and the run of its values"
          + (f"; and the {len(own) + 1} of run 2" if second else ""))
assert whole["agent-run-1"] == whole["agent-run-2"], "the part of run 2 changes something else of the agent's tree"
PY

# The owner's statement `no_token_limit` rests on this alert, so it is run and not only parsed.
PROMETHEUS_IMAGE="$(sed -n 's/^PROMETHEUS_IMAGE="\(.*\)"$/\1/p' "$REPO_ROOT/scripts/rules-lint.sh")"
[ -n "$PROMETHEUS_IMAGE" ] || { echo "cannot find the pinned promtool image in scripts/rules-lint.sh" >&2; exit 1; }
mkdir -p "$WORK/alert"
"$PY" - "$WORK/alert" "$REPO_ROOT" <<'PY'
import json, pathlib, re, sys
import yaml
out, root = (pathlib.Path(arg) for arg in sys.argv[1:3])
sys.dont_write_bytecode = True
sys.path.insert(0, str(root / "scripts"))
import relay_agent_runtime as runtime
spec = yaml.safe_load((root / runtime.ALERT).read_text(encoding="utf-8"))["spec"]
route = json.loads((root / runtime.HUB_RELEASE).read_text(encoding="utf-8"))["router"]["routes"][0]
(rule,) = spec["groups"][0]["rules"]


def series(account, values, route=route, provider="local", status="complete"):
    return {"series": f'llm_router_requests_total{{job="llm-router",route="{route}",account="{account}",provider="{provider}",status="{status}"}}',
            "values": values}


def alert(account, provider):
    """The alert as it goes out: the rule's label and the three of the query, and its words with them filled in."""
    labels = {**rule["labels"], "route": route, "account": account, "provider": provider}
    return {"exp_labels": labels, "exp_annotations": {
        name: re.sub(r"\{\{ \$labels\.(\w+) \}\}", lambda found: labels[found[1]], text) for name, text in rule["annotations"].items()}}


def case(minute, rows, *accounts):
    """What the query finds at that minute, and that the alert has fired by then for each of those and for no other."""
    return {"interval": "1m", "input_series": rows, "promql_expr_test": [{
        "expr": f'count by (account) ({rule["expr"]})', "eval_time": f"{minute}m",
        "exp_samples": [{"labels": f'{{account="{name}"}}', "value": 1} for name, _ in accounts]}],
        "alert_rule_test": [{"alertname": rule["alert"], "eval_time": f"{minute}m", "exp_alerts": [alert(*one) for one in accounts]}]}


local = series("lan-192.0.2.7-18020", "0+3x60")
first = [local, series("codex-2", "_x5 1x60", provider="codex")]
tests = [
    case(30, [local, series("codex-2", "0+3x60", route="codex", provider="codex"), series("", "0+1x60", provider="", status="failed")]),
    case(4, first),
    case(5, first, ("codex-2", "codex")),                                                  # the first request ever, in its first minute
    case(30, first),                                                                       # and nothing since
    case(31, [local, series("codex-2", "5x30 6x30", provider="codex")], ("codex-2", "codex")),      # one more on an old counter
    case(5, [local, series("openai-3", "_x5 1x60", provider="local")], ("openai-3", "local")),      # a paid account that is called local
]
(out / "rules.yml").write_text(yaml.safe_dump(spec), encoding="utf-8", newline="\n")
(out / "tests.yml").write_text(yaml.safe_dump({"rule_files": ["rules.yml"], "evaluation_interval": "1m", "tests": tests}), encoding="utf-8", newline="\n")
PY
chmod -R a+rX "$WORK/alert"
docker run --rm --network none -v "$WORK/alert:/alert:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" check rules /alert/rules.yml
docker run --rm --network none -v "$WORK/alert:/alert:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" test rules /alert/tests.yml
echo "alert: it fires for an account that is no LAN server, from the minute of its first request on, with its name, and for nothing else"

docker run --rm -v "$WORK/out:/out:ro" "$KUBECONFORM_IMAGE" \
  -strict -summary -ignore-missing-schemas \
  -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  -skip Secret \
  /out/all.yaml /out/approver.yaml /out/agent.yaml /out/agent-run-1.yaml /out/agent-run-2.yaml
echo "test-relay-vm-sites-render: OK"
