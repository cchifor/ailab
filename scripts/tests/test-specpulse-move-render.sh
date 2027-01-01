#!/bin/bash
# Renders the site (apps/apps/specpulse) and the Jobs of its move to PostgreSQL (apps/specpulse-move) under the same
# pinned kustomize as scripts/manifest-lint.sh, and checks what only the rendered objects show, at every step of the
# move (docs/runbooks/specpulse-postgresql-cutover.md):
#   * every container of the site and every Job has one and the same image;
#   * each Job mounts the generated ConfigMap, and that holds the two files byte for byte;
#   * no pod of either rendering, the site's, the dump's, a holder's or a Job's, in an init container or not, gets the CA's
#     private key: the CA's Secret is a volume of one item, `ca.crt`, and is in no projected volume and no environment;
#   * the site on SQLite asks first whether its data file is set aside; the one on PostgreSQL names that file nowhere;
#   * the claim specpulse-data is there (Flux would prune a missing one);
#   * the site on PostgreSQL names the live server, roles and Secrets, and no synthetic name is left; its roles are
#     those that the Jobs name; the site on SQLite names no server;
#   * the recovery Jobs (apps/specpulse-move/recovery), at the steps that have them: the path builds, each Job mounts
#     the generated ConfigMap with the script byte for byte, and checks the server's certificate as the nightly dump;
#   * the claim can be mounted by a Job beside the site's pod (it is not ReadWriteOncePod), which the comparison and
#     the resume need; the copy off the volume is an object of the namespace that Velero watches;
#   * the site on SQLite does not start on a volume without its data file;
#   * no Job is built since the pin of application #263: the move has ended, and a pin would run a listed Job again.
# While no Job is listed, what is said above of each Job (the site's image, the mounted script) and the other checks
# that go over the listed Jobs run over nothing: they apply only when a Job is listed again, and the line that asserts
# that none is built changes then. Meanwhile `kept()` in test_specpulse_move.py holds the retained Job files to the
# contract.
# Whether the image is a real digest is test_specpulse_move.py's. Requires docker.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KUSTOMIZE_IMAGE="$(sed -n 's/^KUSTOMIZE_IMAGE="\(.*\)"$/\1/p' "$REPO_ROOT/scripts/manifest-lint.sh")"
[ -n "$KUSTOMIZE_IMAGE" ] || { echo "cannot find KUSTOMIZE_IMAGE in scripts/manifest-lint.sh" >&2; exit 1; }
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

render() { docker run --rm -v "$REPO_ROOT:/work:ro" -w /work "$KUSTOMIZE_IMAGE" build "./kubernetes/apps/$1"; }
render apps/specpulse > "$WORK/site.yaml"
render specpulse-move > "$WORK/move.yaml"
: > "$WORK/recovery.yaml" # no step lists the directory: nothing of it is applied
if [ -e "$REPO_ROOT/kubernetes/apps/specpulse-move/recovery/kustomization.yaml" ]; then
  render specpulse-move/recovery > "$WORK/recovery.yaml"
fi

python3 - "$WORK" "$REPO_ROOT/kubernetes/apps/specpulse-move" <<'CHECK'
import pathlib
import sys

import yaml

work, source = map(pathlib.Path, sys.argv[1:])
site, move, recovery = ([doc for doc in yaml.safe_load_all((work / name).read_text(encoding="utf-8")) if doc]
                        for name in ("site.yaml", "move.yaml", "recovery.yaml"))


def named(docs, kind, name):
    [found] = [doc for doc in docs if doc["kind"] == kind and doc["metadata"]["name"] == name]
    return found


def pod(doc):
    spec = doc["spec"]
    return (spec["jobTemplate"]["spec"] if doc["kind"] == "CronJob" else spec)["template"]["spec"]


def boxes(doc):
    return pod(doc).get("initContainers", []) + pod(doc)["containers"]


deployment = named(site, "Deployment", "specpulse")
jobs = [doc for doc in move if doc["kind"] == "Job"]
# The image is in every Job's template, and Flux runs a Job again whose template has changed. The move has ended, and
# the pin of application #263 took its finished Jobs out of the list, so that a pin of the site runs none of them again.
# A pull request that lists a Job again (the tidying, a way back) changes this line on purpose; what follows holds its
# Job to the site's image and to the script, as it held the Jobs of the move.
assert not jobs, f"a pin of the site would run a Job again: {[job['metadata']['name'] for job in jobs]}"
images = {box["image"] for doc in (deployment, *jobs) for box in boxes(doc)}
assert len(images) == 1, f"the site and the Jobs differ in their image: {sorted(images)}"
assert next(iter(images)).startswith("registry.chifor.me/specpulse/specpulse@sha256:"), images

[script] = [doc for doc in move if doc["kind"] == "ConfigMap"]
assert script["data"] == {name: (source / name).read_text(encoding="utf-8") for name in ("move.sh", "checks.py")}
for job in jobs:
    maps = [volume["configMap"]["name"] for volume in pod(job)["volumes"] if "configMap" in volume]
    assert maps == [script["metadata"]["name"]], (job["metadata"]["name"], maps)

CA = "specpulse-pg-ca"
GOOD = {"secretName": CA, "items": [{"key": "ca.crt", "path": "ca.crt"}]}


def pods(value, at=""):
    """Every pod of a document, whatever its kind: each mapping that has containers and is not a list's entry of them."""
    if isinstance(value, dict):
        if isinstance(value.get("containers"), list):
            yield at, value
        for key, item in value.items():
            yield from pods(item, f"{at}/{key}")
    elif isinstance(value, list):
        for item in value:
            yield from pods(item, at)


def authority_problems(docs):
    """Each way by which a pod gets more of the CA's Secret than the certificate."""
    found = []
    for doc in docs:
        for at, spec in pods(doc):
            rest = yaml.safe_load(yaml.safe_dump(spec))
            for volume in rest.get("volumes", []):
                if {k: v for k, v in volume.get("secret", {}).items() if k != "defaultMode"} == GOOD:
                    del volume["secret"]
            if CA in (text := yaml.safe_dump(rest)) or "ca.key" in text:
                found.append(f"{doc['kind']}/{doc['metadata']['name']}{at}")
    return found


def with_change(change):
    docs = yaml.safe_load(yaml.safe_dump([*site, *move]))
    change(docs)
    return docs


assert authority_problems([*site, *move, *recovery]) == []
assert len(authority_problems([*site, *move, *recovery, {
    "kind": "Job", "metadata": {"name": "x"},
    "spec": {"template": {"spec": {"containers": [], "volumes": [{"name": "ca", "secret": {"secretName": CA}}]}}}}])) == 1

# The recovery Jobs, where a step has them: the nightly dump's pod with the script, to a server that is checked.
dump = pod(named(site, "CronJob", "specpulse-pg-dump"))
wanted = {entry["name"]: entry.get("value") for entry in dump["containers"][0]["env"]}
assert (wanted["PGSSLMODE"], wanted["PGSSLROOTCERT"]) == ("verify-full", "/run/specpulse-db/ca/ca.crt"), wanted
assert {doc["kind"] for doc in recovery} <= {"Job", "Database", "ConfigMap"}, {doc["kind"] for doc in recovery}
for job in (doc for doc in recovery if doc["kind"] == "Job"):
    [held] = [doc for doc in recovery if doc["kind"] == "ConfigMap"]
    assert held["data"] == {"pg-recovery.sh": (source / "recovery/pg-recovery.sh").read_text(encoding="utf-8")}
    maps = [volume["configMap"]["name"] for volume in pod(job)["volumes"] if "configMap" in volume]
    assert maps == [held["metadata"]["name"]], (job["metadata"]["name"], maps)
    env = {entry["name"]: entry.get("value") for entry in boxes(job)[0]["env"]}
    for name in ("PGHOST", "PGSSLMODE", "PGSSLROOTCERT"):
        assert env[name] == wanted[name], (job["metadata"]["name"], name)
    assert {"name": "ca", "mountPath": "/run/specpulse-db/ca", "readOnly": True} in boxes(job)[0]["volumeMounts"]

# The copy off the volume is Velero's object only in Velero's namespace: anywhere else nothing would ever make it.
for doc in move:
    if doc["kind"] == "Backup":
        assert doc["metadata"]["namespace"] == "velero", doc["metadata"]
for change in (  # each of them has to be seen
    lambda docs: pod(named(docs, "Deployment", "specpulse"))["volumes"].append(
        {"name": "x", "projected": {"sources": [{"secret": {"name": CA}}]}}),
    lambda docs: pod(named(docs, "Deployment", "specpulse"))["volumes"].append(
        {"name": "x", "secret": {**GOOD, "items": [{"key": "ca.key", "path": "ca.crt"}]}}),
    lambda docs: pod(named(docs, "Deployment", "specpulse"))["containers"][0].update(
        envFrom=[{"secretRef": {"name": CA}}]),
    lambda docs: pod(named(docs, "Deployment", "specpulse"))["initContainers"][0].setdefault("env", []).append(
        {"name": "X", "valueFrom": {"secretKeyRef": {"name": CA, "key": "ca.crt"}}}),
    lambda docs: pod(named(docs, "CronJob", "specpulse-pg-dump")).setdefault("volumes", []).append(
        {"name": "x", "secret": {"secretName": CA}}),
    lambda docs: pod(named(docs, "Deployment", "specpulse-pg-dumps-holder")).setdefault("volumes", []).append(
        {"name": "x", "secret": {"secretName": CA}}),
):
    assert len(authority_problems(with_change(change))) == 1, "a way to the CA's private key is not seen"

claim = named(site, "PersistentVolumeClaim", "specpulse-data")["spec"]
assert (claim["resources"]["requests"]["storage"], claim["storageClassName"]) == ("50Gi", "qnap-iscsi"), claim
# The Jobs that run beside the site's pod (the looks, the comparison, the resume) mount this claim on its node. With
# ReadWriteOncePod none of them could ever start.
assert claim["accessModes"] == ["ReadWriteOnce"], claim["accessModes"]
assert deployment["spec"]["strategy"]["type"] == "Recreate"

text = yaml.safe_dump_all([doc for doc in site if doc["kind"] in ("Deployment", "ConfigMap", "NetworkPolicy")])
policy = named(site, "NetworkPolicy", "specpulse")["spec"]
to_server = [rule for rule in policy["egress"] if {"protocol": "TCP", "port": 5432} in rule["ports"]]
if "postgresql://" not in yaml.safe_dump(deployment):
    assert not to_server, "the site on its file may reach a database server"
    first = pod(deployment)["initContainers"][0]
    assert first["name"] == "data-file-in-place" and "specpulse-live.db" in first["command"][2], first["name"]
    assert pod(deployment)["initContainers"][1]["name"] == "prepare", "the order of the init containers"
    assert first["securityContext"]["runAsUser"] == 10001 and first["securityContext"]["readOnlyRootFilesystem"] is True
    # What it says of a volume: with the file, without it, with an empty one, with one that is set aside, and with a
    # copy to restore from, which the next container puts in the file's place.
    import subprocess
    import tempfile

    def start(make):
        with tempfile.TemporaryDirectory() as data:
            make(pathlib.Path(data))
            return subprocess.run(["sh", "-c", first["command"][2].replace("/data/", data + "/")],
                                  capture_output=True, text=True).returncode  # fmt: skip

    def aside(data):
        (data / "before-postgresql/m1").mkdir(parents=True)
        (data / "before-postgresql/m1/specpulse-live.db-wal").write_text("x")
        (data / "specpulse.db").write_text("made anew")

    assert first["command"][2].count("/data/") == first["command"][2].count("/data"), "a path that the test does not move"
    assert start(lambda data: (data / "specpulse.db").write_text("rows")) == 0, "it refuses the volume with its file"
    assert start(lambda data: None) == 1, "it starts on an empty volume"
    assert start(lambda data: (data / "specpulse.db").write_text("")) == 1, "it starts on an empty file"
    assert start(lambda data: (data / "specpulse.db").mkdir()) == 1, "it starts on something that is no file"
    assert start(aside) == 1, "it starts while a part of the old file is set aside"
    assert start(lambda data: (data / "restore.db").write_text("a copy")) == 0, "it refuses a restore"
    print("specpulse move render: OK, the site on SQLite")
    sys.exit()

for left in ("PLACEHOLDER/", "POSTGRESQL_HOST_PLACEHOLDER", "specpulse-postgresql-", "specpulse_dump"):
    assert left not in text, f"a synthetic name is left: {left}"
# No container, hook or probe of the site opens the old file. (Scripts have it as the default of a variable, which every
# container that runs one sets.)
assert "/data/specpulse.db" not in yaml.safe_dump(deployment), "the site still names the old file"
for box in boxes(deployment):
    if "/opt/specpulse/scripts" in " ".join(box.get("command", [])) and "prepare.sh" not in box["command"][1]:
        assert "SPECPULSE_DB" in {entry["name"] for entry in box["env"]}, f"{box['name']} takes the default database"
[rule] = to_server
assert [one["podSelector"] for one in rule["to"]] == [{"matchLabels": {"cnpg.io/cluster": "specpulse-pg"}}], rule
databases = {entry["value"] for job in jobs for entry in boxes(job)[0]["env"] if entry["name"] == "PG_DATABASE"}
[database] = databases or {pod(deployment)["containers"][0]["args"][2].rpartition("/")[2].partition("?")[0]}
assert database.startswith("specpulse") and "-" not in database, database
server = f"postgresql://specpulse-pg-rw.specpulse.svc:5432/{database}?user="
[main] = pod(deployment)["containers"]
inits = {box["name"]: box for box in pod(deployment)["initContainers"]}
assert "backup" not in inits, "the SQLite backup is still there"
assert main["args"][:5] == ["serve", "--db", server + "specpulse_app", "--db-password-file",
                            "/run/specpulse-db/application/password"], main["args"]
migrate = inits["migrate"]["args"]
assert migrate[:5] == ["migrate", "--db", server + "specpulse_owner", "--db-password-file",
                       "/run/specpulse-db/owner/password"], migrate
roles = [value for option, value in zip(migrate, migrate[1:]) if option == "--access"]
# Exactly these, and no other kind: `monitor` would give rights that cannot be taken back.
assert roles == ["specpulse_app=application", "streaming_replica=server", "cnpg_metrics_exporter=connect"], roles
for job in jobs:
    env = {entry["name"]: entry.get("value") for entry in boxes(job)[0]["env"]}
    if "OTHER_ROLES" in env:
        assert roles == [env["APPLICATION_ROLE"] + "=application", *env["OTHER_ROLES"].split()], (roles, env)
env = {entry["name"]: entry.get("value") for entry in inits["github-token"]["env"]}
assert env["SPECPULSE_DB"] == server + "specpulse_app"
secrets = {volume["name"]: volume["secret"]["secretName"] for volume in pod(deployment)["volumes"] if "secret" in volume}
assert {name: value for name, value in secrets.items() if name.startswith("db-")} == {
    "db-application": "specpulse-pg-role-app", "db-owner": "specpulse-pg-app", "db-ca": "specpulse-pg-ca"}, secrets
key = {"secretKeyRef": {"name": "specpulse-secrets", "key": "secret-key"}}  # with another one the pages are errors
for box in (main, inits["github-token"]):
    assert [entry["valueFrom"] for entry in box["env"] if entry["name"] == "SPECPULSE_SECRET_KEY"] == [key], box["name"]
for job in jobs:
    for volume in pod(job)["volumes"]:
        if volume["name"] == "key":
            assert volume["secret"]["secretName"] == "specpulse-secrets", job["metadata"]["name"]
holders = {box["name"] for box in boxes(deployment) if any(one["name"] == "db-owner" for one in box["volumeMounts"])}
assert holders == {"migrate"}, f"the owner's password is mounted in {holders}"
clients = [box for box in boxes(deployment) if any(one["name"].startswith("db-") for one in box["volumeMounts"])]
assert {box["name"] for box in clients} == {"migrate", "github-token", "specpulse"}, [box["name"] for box in clients]
for box in clients:
    env = {entry["name"]: entry.get("value") for entry in box["env"]}
    assert (env["PGSSLMODE"], env["PGSSLROOTCERT"]) == ("verify-full", "/run/specpulse-db/ca/ca.crt"), box["name"]
print("specpulse move render: OK, the site on PostgreSQL")
CHECK
