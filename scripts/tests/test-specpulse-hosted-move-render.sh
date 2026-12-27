#!/bin/bash
# Renders the hosted site (specpulse-hosted/app), the Jobs of its workspace's move to PostgreSQL (specpulse-hosted-move) and
# the move's gate under the same pinned kustomize as scripts/manifest-lint.sh, and checks what only the rendered objects
# show, at every step of the move (docs/runbooks/specpulse-hosted-postgresql-cutover.md):
#   * every container of the site and of every Job has one and the same image, and no placeholder of a registry is left;
#   * each Job mounts the generated ConfigMap of its own namespace, and that holds this directory's script byte for byte;
#   * the claim `customers` is there (Flux would prune a missing one) and has the 80Gi that the move needs;
#   * the claim `control` has the label that keeps it out of every Velero backup, and `customers` has it not;
#   * the gate's Job mounts its own script;
#   * while the rehearsal stands, its check has the site's image and its own script, and so has the restored pod.
# The contract of the objects is test_specpulse_hosted_move.py's. Requires docker.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KUSTOMIZE_IMAGE="$(sed -n 's/^KUSTOMIZE_IMAGE="\(.*\)"$/\1/p' "$REPO_ROOT/scripts/manifest-lint.sh")"
[ -n "$KUSTOMIZE_IMAGE" ] || { echo "cannot find KUSTOMIZE_IMAGE in scripts/manifest-lint.sh" >&2; exit 1; }
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

render() { docker run --rm -v "$REPO_ROOT:/work:ro" -w /work "$KUSTOMIZE_IMAGE" build "./kubernetes/apps/$1"; }
render specpulse-hosted/app > "$WORK/site.yaml"
render specpulse-hosted-move > "$WORK/move.yaml"
render specpulse-hosted-move/gate > "$WORK/gate.yaml"
for one in restore restore-check; do
  if [ -d "$REPO_ROOT/kubernetes/apps/specpulse-hosted-move/$one" ]; then render "specpulse-hosted-move/$one"; fi > "$WORK/$one.yaml"
done

python3 - "$WORK" "$REPO_ROOT/kubernetes" <<'CHECK'
import pathlib
import sys

import yaml

work, source = map(pathlib.Path, sys.argv[1:])
site, move, gate, restore, check = ([doc for doc in yaml.safe_load_all((work / f"{name}.yaml").read_text(encoding="utf-8")) if doc]
                    for name in ("site", "move", "gate", "restore", "restore-check"))


def of(docs, kind):
    return [doc for doc in docs if doc["kind"] == kind]


def pod(doc):
    return doc["spec"]["template"]["spec"]


def script(docs, directory, files):
    [made] = of(docs, "ConfigMap")
    assert made["data"] == {name: (source / directory / name).read_text(encoding="utf-8") for name in files}
    for job in of(docs, "Job"):
        maps = [one["configMap"]["name"] for one in pod(job)["volumes"] if one["name"] == "script"]
        assert maps == [made["metadata"]["name"]], (job["metadata"]["name"], maps)
        assert job["metadata"]["namespace"] == made["metadata"]["namespace"], job["metadata"]["name"]
    return made


[deployment] = of(site, "Deployment")
images = {box["image"] for doc in (deployment, *of(move, "Job"), *of(check, "Job"))
          for box in pod(doc).get("initContainers", []) + pod(doc)["containers"]}
assert len(images) == 1, f"the site and the Jobs differ in their image: {sorted(images)}"
assert next(iter(images)).startswith("registry.chifor.me/specpulse/specpulse@sha256:"), images

mine = script(move, "apps/specpulse-hosted-move", ("move.sh", "checks.py"))
assert mine["metadata"]["namespace"] == "specpulse-hosted"
assert of(gate, "Job"), "no gate"
script(gate, "apps/specpulse-hosted-move/gate", ("offline-set.sh",))

assert len(of(restore, "Restore")) == len(of(check, "Job")) <= 1
if check:
    assert script(check, "apps/specpulse-hosted-move/restore-check", ("restore-check.sh",))["metadata"]["namespace"] == "specpulse-hosted-restore"
    [rules] = of(restore, "ConfigMap")[0]["data"].values()
    assert f"image: {next(iter(images))}\n" in rules, "the restored pod has another image"

claims = {doc["metadata"]["name"]: doc for doc in of(site, "PersistentVolumeClaim")}
sizes = {name: doc["spec"]["resources"]["requests"]["storage"] for name, doc in claims.items()}
assert set(sizes) == {"control", "customers"} and int(sizes["customers"].removesuffix("Gi")) >= 80, sizes
skipped = {name for name, doc in claims.items() if doc["metadata"]["labels"].get("ailab.io/velero-skip")}
assert skipped == {"control"}, skipped
assert deployment["spec"]["strategy"]["type"] == "Recreate"
form = "PostgreSQL" if "SP_PG_TARGETS" in yaml.safe_dump(deployment) else "SQLite"
print(f"specpulse hosted move render: OK, the site on {form}, {len(of(move, 'Job'))} Jobs{', the rehearsal' if check else ''}")
CHECK
