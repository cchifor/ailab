"""Pins the contract of the Jobs that move the one hosted workspace (specpulse.ai) from SQLite to PostgreSQL
(kubernetes/apps/specpulse-hosted-move, application issue #168; docs/runbooks/specpulse-hosted-postgresql-cutover.md), at
every step of the move: the same tests run on the preflight, the move, the switch, the resume, the tidying and the way back.

What each Job may mount and reach, that nothing names the private key of the database's CA or puts the workspace's key into
an argument, that the Jobs and the site have one image, name one workspace and one database, that the gate and a completed
copy off the volume stand before the move, that the copy leaves the registry's volume out, and which Job may stand beside
which form of the site. The gate's script runs here against listings. The script of the move differs from the private site's
copy only as script-differences.txt records. Its behaviour is in test-specpulse-move.sh (`app.db`), the rendered manifests
are in test-specpulse-hosted-move-render.sh.
"""
import base64
import copy
import difflib
import hashlib
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_specpulse_hosted_identity as base  # noqa: E402  (its TestCases are not re-run here)

REPO, load = base.REPO, base.load
MOVE = REPO / "kubernetes/apps/specpulse-hosted-move"
GATE, COPY = MOVE / "gate", MOVE / "copy"  # each has a Flux Kustomization of its own, before the move's
RESTORE, CHECK = MOVE / "restore", MOVE / "restore-check"  # the rehearsal: the trial copy restored, and read
RECORD = MOVE / "restore-rehearsal.txt"  # its last line, from the gate on
EVERYWHERE = (MOVE, GATE, COPY, RESTORE, CHECK)
PRIVATE = REPO / "kubernetes/apps/specpulse-move"  # the private site's move: its copy of the script is the other one
DIFFERENCES = MOVE / "script-differences.txt"
APP = REPO / "kubernetes/apps/specpulse-hosted/app"
DATA = REPO / "kubernetes/apps/specpulse-hosted/data"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted-move.yaml"
RUNBOOK = REPO / "docs/runbooks/specpulse-hosted-postgresql-cutover.md"
MAINTENANCE = REPO / "kubernetes/apps/apps/edge/proxy/maintenance.yaml"
IMAGE_NAME = "REGISTRY_PLACEHOLDER/specpulse/specpulse"
POLICY = REPO / "kubernetes/apps/backup/velero/volume-policy.yaml"
KEYS = REPO / "kubernetes/apps/specpulse-hosted/install/specpulse-hosted-workspace.sops.yaml"  # the id alone
WORKSPACE = {"secretKeyRef": {"name": "specpulse-hosted-workspace", "key": "workspace-a"}}  # the id, which is in no file here
TIME = r"([0-9]{8}T[0-9]{6}Z|WINDOW_START_PLACEHOLDER)"

OWNER = ("owner", "sp-data-pg-app", "password")
APPLICATION = ("application", "sp-data-pg-role-app", "password")
CA = ("ca", "sp-data-pg-ca", "ca.crt")
ROOT = ("root", "specpulse-hosted-keys", "root")  # the hosted root secret: the init container `key` alone sees it
DATABASE, FILES = "specpulse-hosted-move", "specpulse-hosted-move-files"  # the labels that the NetworkPolicies select
# The mode of move.sh -> its label, exactly the Secrets of its pod (each one key), the volume, and where it may run.
MODES = {
    "preflight": (DATABASE, {OWNER, APPLICATION, CA}, "reads", "beside"),
    "move": (DATABASE, {OWNER, APPLICATION, CA, ROOT}, "writes", "apart"),
    "compare": (DATABASE, {APPLICATION, CA, ROOT}, "reads", "beside"),
    "resume": (DATABASE, {OWNER, APPLICATION, CA, ROOT}, "reads", "beside"),
    "back": (DATABASE, {OWNER, CA}, "writes", "apart"),
    "tidy": (FILES, set(), "reads", "beside"),
}
ACCESS = ["streaming_replica=server", "cnpg_metrics_exporter=connect"]  # `monitor` and `postgres` never
ENVIRONMENT = {
    "PG_HOST": "sp-data-pg-rw.specpulse-hosted.svc", "PG_PORT": "5432",
    "OWNER_ROLE": "specpulse_owner", "APPLICATION_ROLE": "specpulse_app", "OTHER_ROLES": " ".join(ACCESS),
    "SPECPULSE_PG_PREVIEW": "1", "PGSSLMODE": "verify-full", "PGSSLROOTCERT": "/run/specpulse-move/ca/ca.crt",
}  # fmt: skip
SITE = {"app.kubernetes.io/name": "specpulse-hosted"}
NAME = re.compile(r"specpulse-hosted-(preflight|move|compare|resume|back|tidy)-r[0-9]+")
ACCEPTED = {"back": ("ACCEPT_LOSS", r"[1-9][0-9]*|unknown"), "resume": ("ACCEPT_WRITTEN", r"[1-9][0-9]*")}
SCRATCH = "specpulse-hosted-restore"  # the namespace of the rehearsal
RESTORED = (r"RESTORE_OK backup=specpulse-hosted-before-postgresql-m[0-9]+-trial[0-9]* image=sha256:([0-9a-f]{64}) copy_bytes=[1-9][0-9]* "
            r"copy_sha256=[0-9a-f]{12} audit=clean app_bytes=[1-9][0-9]* app_sha256=[0-9a-f]{12} app=(?:clean|findings)")  # fmt: skip
REHEARSED = r"dump=[0-9]{8}T[0-9]{6}Z tables=[1-9][0-9]* rows=[1-9][0-9]* result=fits record=[0-9]+"
# The key is made by the application's own function, from the file that it reads itself, and goes to a file alone.
KEY_SCRIPT = """\
import os
from specpulse.hosted.__main__ import secret
from specpulse.hosted.runtime import workspace_key
os.umask(0o077)
with open("/key/secret-key", "wb") as file:
    file.write(workspace_key(secret("root").encode(), os.environ["REALM"]))
"""
SECURITY = {
    "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"},
    "privileged": False, "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}  # fmt: skip


def kustomization(directory):
    return load(directory / "kustomization.yaml")[0]


def objects(directory):
    return [doc for name in kustomization(directory)["resources"] for doc in load(directory / name)]


def jobs():
    return {doc["metadata"]["name"]: doc for doc in objects(MOVE) if doc["kind"] == "Job"}


def pod(doc):
    return doc["spec"]["template"]["spec"]


def environment(box):
    return {entry["name"]: entry.get("value") for entry in box.get("env", [])}


def deployment():
    return next(doc for doc in load(APP / "deployment.yaml") if doc["kind"] == "Deployment")


def web():
    return next(box for box in pod(deployment())["containers"] if box["name"] == "web")


def backend():
    return "postgresql" if "SP_PG_TARGETS" in environment(web()) else "sqlite"


def digest():
    [used] = {box["image"].partition("@")[2] for box in pod(deployment())["initContainers"] + pod(deployment())["containers"]}
    return used


def says(expression, phase):
    """A health expression of Flux on `status.phase`. These two forms are the same in CEL and here."""
    if not re.fullmatch(r"status\.phase (== '\w+'|in \['\w+'(, '\w+')*\])", expression):
        raise ValueError(expression)
    return eval(expression.replace("status.phase", "phase"), {"__builtins__": {}}, {"phase": phase})  # noqa: S307


def merged(value, patch):
    """A JSON merge patch (RFC 7386): a list replaces a list, and null removes."""
    if not isinstance(patch, dict):
        return patch
    value = dict(value) if isinstance(value, dict) else {}
    for key, one in patch.items():
        if one is None:
            value.pop(key, None)
        else:
            value[key] = merged(value.get(key), one)
    return value


def as_restored(live, rules):
    """The pod as Velero 1.18 makes it: its own container first, then the rules of the modifiers in their order. `test` that
    fails leaves the pod as it was, without an error."""
    made = copy.deepcopy(live)
    made["spec"]["initContainers"] = [{"name": "restore-wait"}, *made["spec"].get("initContainers", [])]
    for rule in rules:
        assert rule["conditions"] == {"groupResource": "pods"}, rule
        if "patches" in rule:
            test, remove = rule["patches"]
            assert (test["operation"], test["path"], remove) == (
                "test", "/spec/initContainers/1/name", {"operation": "remove", "path": "/spec/initContainers/1"})  # fmt: skip
            if [one["name"] for one in made["spec"]["initContainers"]][1:2] == [test["value"]]:
                del made["spec"]["initContainers"][1]
        for patch in rule.get("mergePatches", []):
            made = merged(made, yaml.safe_load(patch["patchData"]))
    return made


def generation(database):
    """Of the workspace's database: 1 for the first, <n> for the one that a window <n> makes anew (`.._m<n>`)."""
    return int((re.search(r"_m([0-9]+)$", database) or [0, 1])[1])


def servers(value, realm):
    """SP_PG_TARGETS as `servers` in specpulse.hosted.runtime reads it: {(realm, generation): locator}, or ValueError."""
    found = {}
    for pair in value.replace("$(SP_WORKSPACE_A)", realm).split():
        named = re.fullmatch(r"(sp-[0-9a-f]{32}):([0-9]{1,18})=(postgresql://.+)", pair)
        if not named or named[1] in {one for one, _ in found}:
            raise ValueError("SP_PG_TARGETS is malformed")
        found[named[1], int(named[2])] = named[3]
    return found


def differences(name, one, other):
    """The places in which two texts differ, as {digest: lines}. The digest holds the file's name and the lines, and not
    where they stand, so that a change elsewhere leaves it."""
    lines = [text.splitlines(keepends=True) for text in (one, other)]
    found = {}
    for tag, a, b, c, d in difflib.SequenceMatcher(None, *lines, autojunk=False).get_opcodes():
        if tag != "equal":
            changed = "".join(["-" + line for line in lines[0][a:b]] + ["+" + line for line in lines[1][c:d]])
            digest = hashlib.sha256(f"{name}\n{changed}".encode()).hexdigest()
            while digest in found:  # the same change at a second place is one more difference
                digest = hashlib.sha256(digest.encode()).hexdigest()
            found[digest] = changed
    return found


def recorded(text):
    """script-differences.txt: {(file, digest)}, each with its reason."""
    rows = [line.split(None, 2) for line in text.splitlines() if line.strip() and not line.startswith("#")]
    if bad := [row for row in rows if len(row) != 3 or not re.fullmatch(r"[0-9a-f]{64}", row[1])]:
        raise ValueError(f"not `<file> <sha256> <why>`: {bad}")
    return {(name, digest) for name, digest, _ in rows}


def in_the_backup(backup, spec, claims, policies):
    """The claims whose files a file-system backup of this pod reads: all of its volumes, but for those that a rule of the
    backup's own policy skips. A policy of another name, or a rule that is not understood, skips nothing."""
    ref = backup["spec"].get("resourcePolicy", {})
    [rules] = [yaml.safe_load(doc["data"]["volume-policy.yaml"])["volumePolicies"] for doc in policies
               if doc["metadata"]["name"] == ref.get("name")] or [[]]  # fmt: skip

    def skipped(claim):
        labels = (claims[claim]["metadata"].get("labels") or {}).items()
        return any(rule["action"] == {"type": "skip"} and set(rule["conditions"]) == {"pvcLabels"}
                   and rule["conditions"]["pvcLabels"].items() <= labels for rule in rules)  # fmt: skip

    assert backup["spec"]["defaultVolumesToFsBackup"] is True
    names = {one["persistentVolumeClaim"]["claimName"] for one in spec["volumes"] if "persistentVolumeClaim" in one}
    return {name for name in names if not skipped(name)}


def problems(job):
    """What is wrong with one Job, as a list; empty for a good one."""
    name, spec, template = job["metadata"]["name"], pod(job), job["spec"]["template"]
    if not NAME.fullmatch(name):
        return [f"the name {name}"]
    mode = name.split("-")[2]
    label, secrets, volume, place = MODES[mode]
    found = []

    def want(value, wanted, what):
        if value != wanted:
            found.append(f"{what}: {value!r}")

    want(job["metadata"]["namespace"], "specpulse-hosted", "namespace")
    want(job["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"}, "annotations")
    want(set(job["spec"]), {"backoffLimit", "activeDeadlineSeconds", "template"}, "the Job's fields")  # so no ttl
    want(job["spec"]["backoffLimit"], 0, "backoffLimit")
    want(0 < job["spec"]["activeDeadlineSeconds"] <= 6600, True, "activeDeadlineSeconds")
    want(template["metadata"]["labels"],
         {"app.kubernetes.io/name": label, "app.kubernetes.io/part-of": "specpulse-hosted"}, "labels")  # fmt: skip
    keyed = ROOT in secrets
    want(set(spec), {"restartPolicy", "automountServiceAccountToken", "enableServiceLinks", "terminationGracePeriodSeconds",
                     "affinity", "securityContext", "containers", "volumes"} | ({"initContainers"} if keyed else set()),
         "the pod's fields")  # fmt: skip
    want((spec["restartPolicy"], spec["automountServiceAccountToken"], spec["enableServiceLinks"]), ("Never", False, False),
         "restarts, token, links")  # fmt: skip
    want(spec["securityContext"], {
        "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
        "fsGroupChangePolicy": "OnRootMismatch", "seccompProfile": {"type": "RuntimeDefault"}}, "pod security")  # fmt: skip
    # The group and its policy are the site's own: a Job's pod then asks of the volume's root what the site's pod has
    # made it already, and the kubelet changes no owner on the live volume.
    site = pod(deployment())["securityContext"]
    for key in ("runAsUser", "fsGroup", "fsGroupChangePolicy"):
        want(spec["securityContext"].get(key), site[key], f"{key}, as the site's pod has it")
    boxes = spec.get("initContainers", []) + spec["containers"]
    want([box["name"] for box in boxes], ["key", "move"] if keyed else ["move"], "containers")
    box = boxes[-1]
    for one in boxes:
        want(one["securityContext"], SECURITY, f"security of {one['name']}")
        want(one["image"], IMAGE_NAME, "an image that kustomization.yaml does not pin")
        want("memory" in one["resources"]["limits"], True, "a memory limit")
        want("envFrom" in one, False, "envFrom")
        want([entry for entry in one["env"] if set(entry) != {"name", "value"}], [{"name": "REALM", "valueFrom": WORKSPACE}],
             "the environment by reference")  # fmt: skip
    want((box["command"], box["args"]), (["bash", "/opt/specpulse-move/move.sh"], [mode]), "command")

    env = environment(box)
    # The Job's deadline deletes the pod, and its last line with it. So the script is told to end itself below the
    # deadline, by one to five minutes, and the pod stays to be read.
    ends, deadline = env.pop("MOVE_ENDS_AFTER", None), job["spec"]["activeDeadlineSeconds"]
    want(isinstance(ends, str) and ends.isdigit() and 60 <= deadline - int(ends) <= 300, True, "MOVE_ENDS_AFTER")
    if mode in ("preflight", "move", "compare", "resume"):
        want(env.pop("TENANT", None), f"$(REALM):{generation(env.get('PG_DATABASE', ''))}", "TENANT")
        # a reference to a later variable is not resolved
        want([one["name"] for one in box["env"] if one["name"] in ("REALM", "TENANT")], ["REALM", "TENANT"], "their order")
    wanted = {"HOME": "/tmp", "REALM": None, "MOVE_DATA": "/data/workspace", "MOVE_FILE": "app.db"}
    if label == DATABASE:
        wanted |= ENVIRONMENT
        want(bool(re.fullmatch(r"workspace_[a-z](_m[0-9]+)?", env.pop("PG_DATABASE", ""))), True, "PG_DATABASE")
    if mode in ("preflight", "move"):
        wanted["SPARE_COPY"] = "off-the-volume.db"
    if mode != "preflight":
        want(bool(re.fullmatch(r"m[0-9]+", env.pop("MOVE_ID", ""))), True, "MOVE_ID")
    if mode == "move":
        want(bool(re.fullmatch(TIME, env.pop("WINDOW_START", ""))), True, "WINDOW_START")
        want(bool(re.fullmatch(r"m[0-9]+", env.pop("RESET", "m1"))), True, "RESET")
    if mode in ACCEPTED:
        accepted, form = ACCEPTED[mode]
        want(bool(re.fullmatch(form, env.pop(accepted, "1"))), True, accepted)
    if mode == "tidy":
        want(bool(env.pop("REHEARSAL", "")), True, "REHEARSAL")
    want(env, wanted, "the environment")

    # The volumes: exactly these, each Secret with its one key.
    def secret(name, key):
        return {"secret": {"secretName": name, "defaultMode": 0o440, "items": [{"key": key, "path": key}]}}

    volumes = {one["name"]: {key: value for key, value in one.items() if key != "name"} for one in spec["volumes"]}
    limit = volumes.get("tmp", {}).get("emptyDir", {}).get("sizeLimit")
    want(bool(limit), True, "a limit of /tmp")
    want(volumes, {name: secret(of, key) for name, of, key in secrets} | {
        "script": {"configMap": {"name": "specpulse-move-script", "defaultMode": 0o444}},
        "tmp": {"emptyDir": {"sizeLimit": limit}}, "customers": {"persistentVolumeClaim": {"claimName": "customers"}},
        **({"key": {"emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}} if keyed else {})}, "volumes")  # fmt: skip
    # What the move's container sees: never the root secret, and of the volume this one workspace.
    places = [{"name": "script", "mountPath": "/opt/specpulse-move", "readOnly": True}, {"name": "tmp", "mountPath": "/tmp"},
              {"name": "customers", "mountPath": "/data/workspace", "subPathExpr": "workspaces/$(REALM)",
               **({"readOnly": True} if volume == "reads" else {})}]  # fmt: skip
    places += [{"name": name, "mountPath": f"/run/specpulse-move/{name}", "readOnly": True}
               for name in sorted({name for name, _, _ in secrets - {ROOT}} | ({"key"} if keyed else set()))]  # fmt: skip
    want(sorted(box["volumeMounts"], key=str), sorted(places, key=str), "the mounts")
    if keyed:
        want((boxes[0]["command"], boxes[0]["args"]), (["python", "-c"], [KEY_SCRIPT]), "how the key is made")
        want(environment(boxes[0]), {"HOME": "/tmp", "REALM": None}, "the key's environment")
        want(boxes[0]["volumeMounts"], [{"name": "root", "mountPath": "/run/secrets", "readOnly": True},
                                        {"name": "key", "mountPath": "/key"}, {"name": "tmp", "mountPath": "/tmp"}],
             "the key's mounts")  # fmt: skip

    rule = {"requiredDuringSchedulingIgnoredDuringExecution": [
        {"labelSelector": {"matchLabels": SITE}, "topologyKey": "kubernetes.io/hostname"}]}  # fmt: skip
    want(spec.get("affinity"), {"apart": {"podAntiAffinity": rule}, "beside": {"podAffinity": rule}}[place], "affinity")
    if "ca.key" in yaml.safe_dump(job):
        found.append("it names ca.key")
    return found


def step_problems(names, replicas, backend, *, copied, gated, maintenance):
    """Whether these Jobs, the copy off the volume, the gate and the edge's marker may stand beside this form of the site."""
    kinds = [name.split("-")[2] for name in names]
    found = [f"two Jobs of {kind}" for kind in set(kinds) if kinds.count(kind) > 1]
    if replicas == 0 and not maintenance:
        found.append("the site is down, and the edge does not say so")
    if "move" in kinds and backend == "sqlite":
        if replicas != 0:
            found.append("the move stands with the site at 0 replicas only")
        if not gated:
            found.append("a move without the gate before it")
        if not copied:
            found.append("a move without a copy off the volume before it")
        if set(kinds) - {"preflight", "move"}:
            found.append("another Job beside the move")
    if backend == "sqlite" and set(kinds) & {"compare", "resume", "tidy"}:
        found.append("a Job of the time after the switch, and the workspace is on its file")
    if "back" in kinds and (backend != "sqlite" or gated or copied):
        found.append("the way back has the site on its file, and waits for no gate")
    if backend == "postgresql":
        if copied and "resume" in kinds:
            found.append("the copy's file goes with the resume, or Flux makes the copy again when it has expired")
        if not copied and "compare" in kinds and "resume" not in kinds:
            found.append("a switch without a copy off the volume before it")
        if replicas != 1 or gated:
            found.append("the site on PostgreSQL has one replica and no gate")
        if "tidy" in kinds and (set(kinds) != {"tidy"} or copied or maintenance):
            found.append("the tidying stands alone")
        if "resume" in kinds and not {"move", "compare"} <= set(kinds):
            found.append("a resume without the move and the comparison")
        if not maintenance and set(kinds) & {"compare"} and "resume" not in kinds:
            found.append("people are let in before the resume")
    return found


def ca_problems(docs):
    """Each document that gets more of the CA's Secret than the certificate, by whatever way."""
    found = []
    for doc in docs:
        text = yaml.safe_dump(doc, width=10**6)
        named = len(re.findall(r"\bsp-data-pg-ca\b", text))

        def good(value):
            if isinstance(value, list):
                return sum(map(good, value))
            if not isinstance(value, dict):
                return 0
            name = value.get("secretName", value.get("name"))
            items = [one.get("key") for one in value.get("items") or []]
            return (name == "sp-data-pg-ca" and items == ["ca.crt"]) + sum(map(good, value.values()))

        if named != good(doc) or "ca.key" in text:
            found.append(f"{doc['kind']}/{doc['metadata']['name']}")
    return found


class Jobs(unittest.TestCase):
    def test_every_job_keeps_the_contract(self):
        for name, job in jobs().items():
            with self.subTest(name):
                self.assertEqual(problems(job), [])

    def test_nothing_mounts_the_ca_s_private_key(self):
        """The Secret of the CA holds its private key too. The files are read as well: a Job that is not listed yet."""
        docs = [doc for where in (*EVERYWHERE, APP) for path in where.glob("*.yaml") for doc in load(path)
                if "metadata" in doc]  # fmt: skip
        self.assertEqual(ca_problems(docs), [])
        for bad in ({"secretName": "sp-data-pg-ca"},
                    {"secretName": "sp-data-pg-ca", "items": [{"key": "ca.key", "path": "ca.crt"}]},
                    {"name": "sp-data-pg-ca", "items": [{"key": "ca.crt"}, {"key": "ca.key"}]}, {"name": "sp-data-pg-ca", "key": "ca.crt"}):  # fmt: skip
            self.assertTrue(ca_problems([{"kind": "Job", "metadata": {"name": "x"}, "spec": bad}]), bad)

    def test_the_contract_sees_what_is_wrong(self):
        for good in jobs().values():
            def broken(change):
                job = copy.deepcopy(good)
                change(job, pod(job), pod(job)["containers"][0])
                return problems(job)

            def mount(box, name):
                return next(one for one in box["volumeMounts"] if one["name"] == name)

            changes = {
                "a name": lambda job, spec, box: job["metadata"].update(name="specpulse-move-r1"),
                "retries": lambda job, spec, box: job["spec"].update(backoffLimit=3),
                "a ttl": lambda job, spec, box: job["spec"].update(ttlSecondsAfterFinished=60),
                "no force annotation": lambda job, spec, box: job["metadata"].update(annotations={}),
                "a literal image": lambda job, spec, box: box.update(image="registry.chifor.me/specpulse/specpulse"),
                "a root file system": lambda job, spec, box: box["securityContext"].update(readOnlyRootFilesystem=False),
                "a token": lambda job, spec, box: spec.update(automountServiceAccountToken=True),
                "the site's label": lambda job, spec, box: job["spec"]["template"]["metadata"]["labels"].update(SITE),
                "a password in the environment": lambda job, spec, box: box["env"].append(
                    {"name": "PGPASSWORD", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}),
                "a knob of the tests": lambda job, spec, box: box["env"].append({"name": "MOVE_LIB", "value": "/tmp"}),
                "no end of its own before the deadline": lambda job, spec, box: box["env"].remove(
                    next(one for one in box["env"] if one["name"] == "MOVE_ENDS_AFTER")),
                "an end of its own at the deadline": lambda job, spec, box: next(
                    one for one in box["env"] if one["name"] == "MOVE_ENDS_AFTER").update(
                        value=str(job["spec"]["activeDeadlineSeconds"])),
                "another generation": lambda job, spec, box: [
                    one for one in box["env"] if one["name"] in ("REALM", "TENANT")][-1].update(value="$(REALM):9"),
                "every workspace": lambda job, spec, box: mount(box, "customers").pop("subPathExpr"),
                "the id in Git": lambda job, spec, box: mount(box, "customers").update(subPathExpr="workspaces/sp-" + "0" * 32),
                "another place": lambda job, spec, box: mount(box, "customers").update(mountPath="/data"),
                "the other claim": lambda job, spec, box: next(
                    one for one in spec["volumes"] if one["name"] == "customers")["persistentVolumeClaim"].update(
                        claimName="control"),
                "the root secret": lambda job, spec, box: spec["volumes"].append(
                    {"name": "x", "secret": {"secretName": "specpulse-hosted-keys"}}),
                "a script that can be written": lambda job, spec, box: mount(box, "script").pop("readOnly"),
                "where it may run": lambda job, spec, box: spec.pop("affinity"),
            }  # fmt: skip
            for what, change in changes.items():
                with self.subTest(what):
                    self.assertTrue(broken(change), what)


class Steps(unittest.TestCase):
    def state(self):
        layers = {doc["metadata"]["name"] for doc in load(FLUX)}
        copied = objects(COPY) if "specpulse-hosted-move-copy" in layers else []
        self.assertEqual(COPY.exists(), bool(copied), "a copy that Flux does not apply")
        gated = "specpulse-hosted-move-gate" in layers
        return copied, gated, "specpulse-ai" in load(MAINTENANCE)[0]["data"]

    def test_the_jobs_fit_the_form_of_the_site(self):
        copied, gated, maintenance = self.state()
        self.assertEqual(step_problems(list(jobs()), deployment()["spec"]["replicas"], backend(), copied=bool(copied),
                                       gated=gated, maintenance=maintenance), [])  # fmt: skip

    def test_every_step_of_the_runbook_and_no_other(self):
        def names(*kinds):
            return [f"specpulse-hosted-{kind}-r1" for kind in kinds]

        on, off = True, False
        for kinds, replicas, form, copied, gated, maintenance in (
            (["preflight"], 1, "sqlite", off, off, off), ([], 1, "sqlite", on, off, off), ([], 1, "sqlite", off, off, off),
            (["preflight"], 1, "sqlite", off, on, off), (["preflight"], 1, "sqlite", on, on, off),
            (["preflight"], 1, "sqlite", on, on, on), (["preflight", "move"], 0, "sqlite", on, on, on), ([], 0, "sqlite", on, on, on),
            (["move", "compare"], 1, "postgresql", on, off, on), (["move", "compare", "resume"], 1, "postgresql", off, off, on),
            (["move", "compare", "resume"], 1, "postgresql", off, off, off), (["tidy"], 1, "postgresql", off, off, off),
            (["back"], 0, "sqlite", off, off, on), (["back"], 1, "sqlite", off, off, off),
        ):  # fmt: skip
            self.assertEqual(step_problems(names(*kinds), replicas, form, copied=copied, gated=gated, maintenance=maintenance), [], kinds)
        for kinds, replicas, form, copied, gated, maintenance in (
            (["move"], 1, "sqlite", on, on, on), (["move"], 0, "sqlite", on, off, on), (["move"], 0, "sqlite", off, on, on),
            (["move"], 0, "sqlite", on, on, off), (["move", "back"], 0, "sqlite", on, on, on), (["back"], 0, "sqlite", off, on, on),
            (["move", "compare"], 1, "postgresql", on, off, off), (["move", "resume"], 1, "postgresql", on, off, on),
            (["compare"], 0, "postgresql", on, off, on), (["compare", "tidy"], 1, "postgresql", off, off, off),
            (["move", "compare", "resume"], 1, "postgresql", on, off, on), (["move", "compare"], 1, "postgresql", off, off, on),
            (["resume"], 1, "sqlite", on, off, on), (["back"], 1, "postgresql", off, off, off),
        ):  # fmt: skip
            self.assertTrue(step_problems(names(*kinds), replicas, form, copied=copied, gated=gated, maintenance=maintenance), kinds)

    def test_one_move_of_one_workspace_into_one_database(self):
        texts = "".join(path.read_text(encoding="utf-8")
                        for path in [*MOVE.glob("*.yaml"), *COPY.glob("*.yaml"), APP / "deployment.yaml"])  # fmt: skip
        boxes = [environment(pod(job)["containers"][0]) for job in jobs().values()]
        self.assertLessEqual(len({env["MOVE_ID"] for env in boxes if "MOVE_ID" in env}), 1)
        named = {env["PG_DATABASE"] for env in boxes if "PG_DATABASE" in env}
        named |= set(re.findall(r":5432/([a-z0-9_]+)\?user=", texts))
        self.assertLessEqual(len(named), 1, named)
        if DATA.exists():
            docs = objects(DATA)
            made = {doc["spec"]["bootstrap"]["initdb"]["database"] for doc in docs if doc["kind"] == "Cluster"}
            made |= {doc["spec"]["name"] for doc in docs if doc["kind"] == "Database"}
            self.assertLessEqual(named, made)

    def test_the_workspace_s_id_is_in_no_file(self):
        """The repository's mirror is public. The id is one key of the hosted Secret; the Jobs, the site and the backup's hook
        take it from there."""
        files = [path for where in (*EVERYWHERE, APP) for path in where.glob("*") if path.is_file()]
        for path in [*files, FLUX, RUNBOOK, pathlib.Path(__file__), *(REPO / "scripts/tests").glob("test-specpulse*move*.sh")]:
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"sp-[0-9a-f]{32}", path.name)
        self.assertEqual([one for one in web()["env"] if "valueFrom" in one], [{"name": "SP_WORKSPACE_A", "valueFrom": WORKSPACE}])

    def test_the_move_and_the_gate_have_one_start_of_the_window(self):
        starts = {environment(pod(job)["containers"][0])["WINDOW_START"] for name, job in jobs().items() if "-move-" in name}
        if self.state()[1]:
            [gate] = objects(GATE)
            starts.add(environment(pod(gate)["containers"][0])["WINDOW_START"])
        self.assertLessEqual(len(starts), 1, starts)

    def test_the_copy_off_the_volume(self):
        copied, _, _ = self.state()
        self.assertLessEqual(len(copied), 1)
        text = RUNBOOK.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"`COPY_MAX_AGE` is [0-9]+ hours?", text)), 1, "how old it may be, in one place")
        for doc in copied:
            self.assertEqual(doc["kind"], "Backup")
            trial = "-trial" in doc["metadata"]["name"]
            self.assertRegex(doc["metadata"]["name"], r"\Aspecpulse-hosted-before-postgresql-m[0-9]+(-trial[0-9]*|-r[0-9]+)?\Z")
            if any("-move-" in name for name in jobs()):
                self.assertFalse(trial)
            self.assertEqual({key: value for key, value in doc["metadata"].items() if key != "name"},
                             {"namespace": "velero", "annotations": {"kustomize.toolkit.fluxcd.io/prune": "disabled"}})  # fmt: skip
            spec = copy.deepcopy(doc["spec"])
            [hook] = spec.pop("hooks")["resources"]
            self.assertEqual(spec, {
                "includedNamespaces": ["specpulse-hosted"],
                "includedResources": ["pods", "persistentvolumeclaims", "persistentvolumes"],
                "labelSelector": {"matchLabels": SITE},
                "resourcePolicy": {"kind": "configmap", "name": "velero-volume-policy"},
                "defaultVolumesToFsBackup": True, "snapshotVolumes": False, "storageLocation": "default",
                "ttl": "72h0m0s" if trial else "168h0m0s"})  # fmt: skip
            self.assertEqual(set(hook), {"name", "includedNamespaces", "includedResources", "labelSelector", "pre"})
            [run] = [one["exec"] for one in hook["pre"]]
            self.assertEqual((run["container"], run["onError"], run["timeout"]), ("web", "Fail", "10m"))
            script = run["command"][2]
            self.assertEqual(run["command"][:2], ["/bin/bash", "-c"])
            self.assertEqual(re.findall(r"(?m)^copy=(.*)$", script), ["before-postgresql/off-the-volume.db"])
            self.assertIn("PRAGMA quick_check", script)
            self.assertIn('sha256sum "$copy" > "$copy.sha256"', script)  # after the check; the rehearsal compares with it
            self.assertIn('echo "SHA-256 of the checked copy: $(cut -c 1-64 "$copy.sha256")"', script)  # in Velero's log too
            self.assertEqual(re.findall(r"(?m)^cd ([^#]*?) *(?:#.*)?$", script), ['"/data/workspaces/${SP_WORKSPACE_A:?}"'])
            # It removes that copy, its parts and its unfinished ones; never the workspace's file.
            self.assertEqual(re.findall(r"(?m)^ *(?:rm|mv) .*$", script), [
                'rm -f -- "$copy" "$copy.sha256" "$copy-wal" "$copy-shm" "$copy-journal" before-postgresql/.off-the-volume.db.????????.tmp*'])

    def test_the_registry_s_volume_is_in_no_copy(self):
        """`control` holds members and sign-in tickets and never leaves its volume (docs/runbooks/specpulse-hosted.md). Its
        label keeps it out, by a rule of the policy that the backup names."""
        claims = {doc["metadata"]["name"]: doc for doc in load(APP / "pvc.yaml")}
        policies, spec = load(POLICY), pod(deployment())
        made = {"spec": {"resourcePolicy": {"kind": "configmap", "name": "velero-volume-policy"}, "defaultVolumesToFsBackup": True}}
        for backup in [made, *self.state()[0]]:
            self.assertEqual(in_the_backup(backup, spec, claims, policies), {"customers"})
        # What would let it in is seen: no label, another value, another policy, a policy without the rule.
        both = {"control", "customers"}
        for value in (None, "weekly"):
            bare = copy.deepcopy(claims)
            bare["control"]["metadata"]["labels"]["ailab.io/velero-skip"] = value
            self.assertEqual(in_the_backup(made, spec, bare, policies), both)
        self.assertEqual(in_the_backup({"spec": {"defaultVolumesToFsBackup": True}}, spec, claims, policies), both)
        self.assertEqual(in_the_backup(made, spec, claims, [
            {**doc, "data": {"volume-policy.yaml": "{version: v1, volumePolicies: []}"}} for doc in policies]), both)  # fmt: skip

    def test_the_copy_is_completed_before_the_move_is_made(self):
        """The move's Kustomization, which makes every Job of the window, waits for the copy's, and Flux
        calls that one Ready for one phase of the Backup alone. The resume takes the layer away."""
        copied, _, _ = self.state()
        if any("-move-" in name for name in jobs()) and not any("-resume-" in name for name in jobs()):
            self.assertEqual(len(copied), 1)
        if not copied:
            return
        layers = {doc["metadata"]["name"]: doc["spec"] for doc in load(FLUX)}
        self.assertIn({"name": "specpulse-hosted-move-copy"}, layers["specpulse-hosted-move"]["dependsOn"])
        layer = layers["specpulse-hosted-move-copy"]
        self.assertEqual((layer["path"], layer["prune"], layer["wait"]),
                         ("./kubernetes/apps/specpulse-hosted-move/copy", True, True))  # fmt: skip
        self.assertEqual(kustomization(COPY)["resources"], ["backup.yaml"])
        self.assertNotIn("dependsOn", layer)
        [check] = layer["healthCheckExprs"]
        self.assertEqual({key: check[key] for key in ("apiVersion", "kind")},
                         {key: copied[0][key] for key in ("apiVersion", "kind")})  # fmt: skip
        self.assertEqual(set(check), {"apiVersion", "kind", "current", "failed"})

        ended = {"FailedValidation", "PartiallyFailed", "Failed"}
        for phase in ("", "New", "Queued", "ReadyToStart", "InProgress", "WaitingForPluginOperations", "Finalizing", "Deleting",
                      "WaitingForPluginOperationsPartiallyFailed", "FinalizingPartiallyFailed", "Completed", *ended):  # fmt: skip
            self.assertEqual((says(check["current"], phase), says(check["failed"], phase)), (phase == "Completed", phase in ended))

    def test_no_step_deletes_or_releases_the_old_volume(self):
        """At every step the claims are declared, on the class that keeps a volume, and Flux may not prune them; no file of
        the move names a volume, and the runbook says until when it may not go."""
        claims = {doc["metadata"]["name"]: doc for doc in load(APP / "pvc.yaml")}
        self.assertIn("pvc.yaml", kustomization(APP)["resources"])
        for name in ("control", "customers"):
            self.assertEqual(claims[name]["kind"], "PersistentVolumeClaim")
            self.assertEqual(claims[name]["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})
            self.assertEqual(set(claims[name]["spec"]), {"accessModes", "storageClassName", "resources"})  # no volumeName
            self.assertEqual(claims[name]["spec"]["storageClassName"], "qnap-iscsi")
        used = {one["persistentVolumeClaim"]["claimName"] for one in pod(deployment())["volumes"] if "persistentVolumeClaim" in one}
        self.assertEqual(used, set(claims))
        for path in [*MOVE.glob("*.yaml"), *GATE.glob("*.yaml"), *COPY.glob("*.yaml"), FLUX]:
            for doc in load(path):
                self.assertNotIn(doc["kind"], ("PersistentVolume", "PersistentVolumeClaim", "Restore", "DeleteBackupRequest"), path.name)
        text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
        self.assertIn("**The old volume and its PV are not deleted, and not released for reuse, until the next off-site sync of "
                      "04:00 UTC has carried the copy.**", text)  # fmt: skip


class Rehearsal(unittest.TestCase):
    """The trial copy, restored into a namespace of its own and read there."""

    def setUp(self):
        self.layers = {doc["metadata"]["name"]: doc["spec"] for doc in load(FLUX)}
        names = {f"specpulse-hosted-move-{one.name}": one for one in (RESTORE, CHECK)}
        self.assertEqual({name for name in names if name in self.layers}, {name for name, one in names.items() if one.exists()})
        self.assertEqual(RESTORE.exists(), CHECK.exists())
        if not RESTORE.exists():
            self.skipTest("the rehearsal does not stand here")

    def test_it_stands_with_the_trial_alone(self):
        [backup], [restore] = objects(COPY), [doc for doc in objects(RESTORE) if doc["kind"] == "Restore"]
        self.assertIn("-trial", backup["metadata"]["name"])
        self.assertEqual(restore["spec"]["backupName"], backup["metadata"]["name"])
        self.assertEqual((jobs(), backend(), deployment()["spec"]["replicas"]), ({}, "sqlite", 1))
        self.assertNotIn("specpulse-hosted-move-gate", self.layers)

    def test_everything_is_in_the_scratch_namespace_and_goes_with_it(self):
        docs = objects(RESTORE) + objects(CHECK)
        self.assertEqual({(doc["kind"], doc["metadata"].get("namespace")) for doc in docs }, {
            ("Namespace", None), ("StorageClass", None), ("NetworkPolicy", SCRATCH), ("PersistentVolumeClaim", SCRATCH),
            ("ConfigMap", "velero"), ("Restore", "velero"), ("Job", SCRATCH)})  # fmt: skip
        for doc in docs:
            self.assertNotIn("kustomize.toolkit.fluxcd.io/prune", doc["metadata"].get("annotations", {}), doc["kind"])
        self.assertNotEqual(SCRATCH, "specpulse-hosted")
        [namespace] = [doc for doc in docs if doc["kind"] == "Namespace"]
        self.assertEqual(namespace["metadata"]["name"], SCRATCH)
        [policy] = [doc for doc in docs if doc["kind"] == "NetworkPolicy"]
        self.assertEqual(policy["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": []})

    def test_the_volume_is_deleted_with_its_claim(self):
        docs = {doc["kind"]: doc for doc in objects(RESTORE)}
        claim, made = docs["PersistentVolumeClaim"], docs["StorageClass"]
        [usual] = load(REPO / "kubernetes/apps/qnap-storage/storageclass.yaml")
        self.assertEqual((usual["reclaimPolicy"], made["reclaimPolicy"]), ("Retain", "Delete"))
        self.assertEqual((made["provisioner"], made["parameters"]), (usual["provisioner"], usual["parameters"]))
        [live] = [doc for doc in load(APP / "pvc.yaml") if doc["metadata"]["name"] == "customers"]
        self.assertEqual(claim["metadata"]["name"], "customers")
        self.assertEqual(claim["spec"], {**live["spec"], "storageClassName": made["metadata"]["name"]})  # no volumeName
        for policy in load(POLICY):  # the daily and the weekly take every namespace
            left = in_the_backup({"spec": {"defaultVolumesToFsBackup": True, "resourcePolicy": {"name": policy["metadata"]["name"]}}},
                                 {"volumes": [{"persistentVolumeClaim": {"claimName": "customers"}}]}, {"customers": claim}, [policy])  # fmt: skip
            self.assertEqual(left, set())

    def test_the_restore_takes_the_pod_alone(self):
        [restore] = [doc for doc in objects(RESTORE) if doc["kind"] == "Restore"]
        self.assertRegex(restore["metadata"]["name"], r"\Aspecpulse-hosted-restore-rehearsal-r[0-9]+\Z")
        self.assertEqual({key: value for key, value in restore["spec"].items() if key != "backupName"}, {
            "includedNamespaces": ["specpulse-hosted"], "namespaceMapping": {"specpulse-hosted": SCRATCH},
            "includedResources": ["pods", "persistentvolumeclaims", "persistentvolumes"], "includeClusterResources": False,
            "labelSelector": {"matchLabels": SITE},
            "resourceModifier": {"kind": "ConfigMap", "name": "specpulse-hosted-restore-rehearsal"}})  # fmt: skip
        for claim in load(APP / "pvc.yaml"):  # the selector of the restore finds neither
            self.assertFalse(SITE.items() <= claim["metadata"]["labels"].items(), claim["metadata"]["name"])
        self.assertLessEqual(SITE.items(), deployment()["spec"]["template"]["metadata"]["labels"].items())

    def test_nothing_of_the_site_runs_on_the_restored_volume(self):
        [made] = [doc for doc in objects(RESTORE) if doc["kind"] == "ConfigMap"]
        self.assertEqual((made["metadata"]["name"], len(made["data"])), ("specpulse-hosted-restore-rehearsal", 1))
        [text] = made["data"].values()
        rules = yaml.safe_load(text)
        self.assertEqual((set(rules), rules["version"]), ({"version", "resourceModifierRules"}, "v1"))
        left = as_restored(deployment()["spec"]["template"], rules["resourceModifierRules"])
        spec = left["spec"]
        self.assertEqual(spec["volumes"], [{"name": "customers", "persistentVolumeClaim": {"claimName": "customers"}}])
        self.assertEqual([one["name"] for one in spec["initContainers"]], ["restore-wait"])
        [box] = spec["containers"]
        self.assertEqual((box["command"], set(box)), (["true"], {"name", "image", "command", "securityContext", "resources"}))
        self.assertEqual(box["image"].partition("@")[2], digest())
        self.assertEqual((spec["restartPolicy"], spec["automountServiceAccountToken"]), ("Never", False))
        self.assertNotIn("hostAliases", spec)
        self.assertEqual(left["metadata"]["labels"]["app.kubernetes.io/name"], SCRATCH)
        self.assertNotIn("ecret", yaml.safe_dump(left).replace("secrets", ""))

    def test_flux_waits_for_the_restore_and_for_the_check(self):
        restore, check = (self.layers[f"specpulse-hosted-move-{name}"] for name in ("restore", "restore-check"))
        for layer, path, after in ((restore, "restore", "copy"), (check, "restore-check", "restore")):
            self.assertEqual((layer["path"], layer["prune"], layer["wait"], layer["dependsOn"]), (
                f"./kubernetes/apps/specpulse-hosted-move/{path}", True, True, [{"name": f"specpulse-hosted-move-{after}"}]))  # fmt: skip
        self.assertIn({"name": "specpulse-hosted-move-restore-check"}, self.layers["specpulse-hosted-move"]["dependsOn"])
        [health] = restore["healthCheckExprs"]
        self.assertEqual((health["apiVersion"], health["kind"]), ("velero.io/v1", "Restore"))
        ended = {"FailedValidation", "PartiallyFailed", "Failed"}
        for phase in ("", "New", "InProgress", "WaitingForPluginOperations", "WaitingForPluginOperationsPartiallyFailed",
                      "Finalizing", "FinalizingPartiallyFailed", "Completed", *ended):  # fmt: skip
            self.assertEqual((says(health["current"], phase), says(health["failed"], phase)), (phase == "Completed", phase in ended))

    def test_the_check_reads_and_no_more(self):
        [job] = [doc for doc in objects(CHECK) if doc["kind"] == "Job"]
        [backup] = objects(COPY)
        found, spec = kustomization(CHECK), pod(job)
        [pin], [made], [box] = found["images"], found["configMapGenerator"], spec["containers"]
        self.assertEqual((f"{pin['name']}", pin["digest"]), (IMAGE_NAME, digest()))
        self.assertEqual((made["namespace"], made["files"]), (SCRATCH, ["restore-check.sh"]))
        self.assertEqual((job["spec"]["backoffLimit"], spec["restartPolicy"], spec["automountServiceAccountToken"]), (0, "Never", False))
        self.assertEqual((box["image"], box["securityContext"]), (IMAGE_NAME, SECURITY))
        self.assertEqual((box["command"], "args" in box), (["bash", "/opt/restore-check/restore-check.sh"], False))
        self.assertEqual(environment(box), {"HOME": "/tmp", "BACKUP": backup["metadata"]["name"], "IMAGE": digest()})
        self.assertFalse([one for one in box["env"] if "value" not in one] + box.get("envFrom", []))
        self.assertEqual(box["volumeMounts"], [
            {"name": "script", "mountPath": "/opt/restore-check", "readOnly": True},
            {"name": "customers", "mountPath": "/restored", "readOnly": True}, {"name": "tmp", "mountPath": "/tmp"}])  # fmt: skip
        self.assertEqual([sorted(one) for one in spec["volumes"]], [["configMap", "name"], ["name", "persistentVolumeClaim"], ["emptyDir", "name"]])

    def test_it_has_no_secret_and_names_no_workspace(self):
        """The check finds the copy by its digest. So nothing here needs a workspace's id, and no second copy of it is made."""
        for doc in objects(RESTORE) + objects(CHECK):
            self.assertNotIn(doc["kind"], ("Secret", "ExternalSecret", "SecretStore", "ClusterSecretStore", "SealedSecret"))
            self.assertNotIn("sops", doc)
        for path in [*RESTORE.iterdir(), *CHECK.iterdir()]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("sops", path.name + text)
            self.assertNotRegex(text, r"secretKeyRef|secretRef|secretName|secretGenerator|ENC\[|REALM|SP_WORKSPACE|workspace-a|workspace_a|sp-[0-9a-f]{8}", path.name)
        for name in ("restore", "restore-check"):
            self.assertNotIn("decryption", self.layers[f"specpulse-hosted-move-{name}"])

    COPY = "before-postgresql/off-the-volume.db"

    def workspace(self, volume, number, data=b"checked", record=None):
        """A made-up workspace; `record` is what its digest is said to be, "" for no record."""
        place = volume / "workspaces" / ("sp-" + number * 16)
        (place / "before-postgresql").mkdir(parents=True)
        (place / "app.db").write_bytes(b"live")
        (place / self.COPY).write_bytes(data)
        record = hashlib.sha256(data).hexdigest() if record is None else record
        if record:
            (place / f"{self.COPY}.sha256").write_text(f"{record}  {self.COPY}\n")
        return place

    def read(self, change=lambda volume, place: None, audit="exit 0"):
        """The script against a made-up volume, with a stand-in of the product."""
        with tempfile.TemporaryDirectory() as work:
            root = pathlib.Path(work)
            change(root / "restored", self.workspace(root / "restored", "0a"))
            (root / "bin").mkdir()
            (root / "bin/specpulse").write_text(f'#!/bin/bash\necho "asked: $*, {"c" * 64}"\n{audit}\n')
            (root / "bin/specpulse").chmod(0o755)
            done = subprocess.run(["bash", str(CHECK / "restore-check.sh"), str(root / "restored")], capture_output=True, text=True,
                                  env={"PATH": f"{root}/bin:{os.environ['PATH']}", "TMPDIR": work, "IMAGE": "sha256:" + "a" * 64,
                                       "BACKUP": "specpulse-hosted-before-postgresql-m1-trial"})  # fmt: skip
        said = done.stdout + done.stderr
        self.assertNotRegex(said, r"sp-|0a0a|1b1b")  # no name of a directory, whatever happens
        self.assertNotIn(work, said)
        self.assertNotRegex(said.replace("sha256:" + "a" * 64, ""), r"[0-9a-f]{13}")  # and no whole digest
        last = done.stdout.splitlines()[-1]
        self.assertEqual(done.returncode, 0 if last.startswith("RESTORE_OK") else 1)
        return last, said

    def test_a_good_copy_gives_the_record(self):
        last, said = self.read()
        self.assertRegex(last, RESTORED + r"\Z")
        self.assertIn(f"copy_bytes=7 copy_sha256={hashlib.sha256(b'checked').hexdigest()[:12]} audit=clean app_bytes=4", last)
        self.assertEqual(re.findall("asked: (.*),", said), [f"db audit --db {self.COPY}", "db audit --db app.db"])
        # app.db can be torn: what is found in it is said and decides nothing.
        last, _ = self.read(audit='[ "${@: -1}" != app.db ]')
        self.assertTrue(last.startswith("RESTORE_OK") and last.endswith("app=findings"), last)
        # A file of that name in another workspace, with another digest and no record, is counted and does not disturb.
        last, said = self.read(lambda volume, place: self.workspace(volume, "1b", b"other", ""))
        self.assertTrue(last.startswith("RESTORE_OK"), last)
        self.assertIn("name of the checked copy: 2, with the recorded digest: 1\n", said)

    def test_whatever_is_wrong_gives_none(self):
        def spoilt(volume, place):
            (place / self.COPY).write_bytes(b"chocked")

        def moved(volume, place):
            (place / "before-postgresql").rename(place / "elsewhere")

        for wanted, changes in (
            ("holds no workspaces", {"change": lambda volume, place: (volume / "workspaces").rename(volume / "other")}),
            ("no checked copy", {"change": lambda volume, place: (place / self.COPY).unlink()}),
            ("0 digests were recorded", {"change": lambda volume, place: (place / f"{self.COPY}.sha256").unlink()}),
            ("holds no digest", {"change": lambda volume, place: (place / f"{self.COPY}.sha256").write_text("")}),
            # the name and another digest; two files with the digest; two records
            ("0 files have the digest", {"change": spoilt}),
            ("2 files have the digest", {"change": lambda volume, place: self.workspace(volume, "1b")}),
            ("2 files have the digest", {"change": lambda volume, place: self.workspace(volume, "1b", record="")}),
            ("2 digests were recorded", {"change": lambda volume, place: self.workspace(volume, "1b", b"other")}),
            ("not where the hook makes it", {"change": moved}),
            ("app.db is not beside", {"change": lambda volume, place: (place / "app.db").unlink()}),
            ("app.db is not beside", {"change": lambda volume, place: (place / "app.db").write_bytes(b"")}),
            ("does not accept", {"audit": "exit 1"}), ("does not accept", {"audit": "exit 2"}),
        ):  # fmt: skip
            with self.subTest(wanted):
                last, _ = self.read(**changes)
                self.assertTrue(last.startswith("RESTORE_FAILED ") and wanted in last, last)
        if os.geteuid():  # root reads every file, so the two cases cannot be made as root
            # A record, or a file of the copy's name, that cannot be opened: a verdict all the same, and the shell names no path.
            for wanted, unreadable in (("cannot be read", f"{self.COPY}.sha256"), ("0 files have the digest", self.COPY)):
                with self.subTest(unreadable=wanted):
                    last, _ = self.read(lambda volume, place, unreadable=unreadable: (place / unreadable).chmod(0))
                    self.assertTrue(last.startswith("RESTORE_FAILED ") and wanted in last, last)


class Around(unittest.TestCase):
    def test_one_image_for_the_site_and_the_jobs(self):
        [pin] = kustomization(MOVE)["images"]
        used = {box["image"] for box in pod(deployment())["initContainers"] + pod(deployment())["containers"]}
        self.assertEqual({f"{pin['newName']}@{pin['digest']}"}, used)
        self.assertEqual(pin["name"], IMAGE_NAME)

    def test_the_script_is_this_set_s_own_copy(self):
        found = kustomization(MOVE)
        [made] = found["configMapGenerator"]
        self.assertEqual((made["name"], made["namespace"], made["files"]),
                         ("specpulse-move-script", "specpulse-hosted", ["move.sh", "checks.py"]))  # fmt: skip
        # What the tests read here is what is applied, and the ConfigMap's name holds the content's hash.
        self.assertFalse({"components", "patches", "generatorOptions"} & set(found))

    def test_the_two_copies_of_the_script_differ_as_recorded(self):
        if not PRIVATE.exists():
            self.skipTest("the private site's move is tidied up: this is the only copy")
        found = {}
        for name in ("move.sh", "checks.py"):
            one, other = ((where / name).read_bytes().decode("utf-8") for where in (PRIVATE, MOVE))
            places = differences(name, one, other)
            self.assertEqual(not places, one == other)
            found |= {(name, digest): changed for digest, changed in places.items()}
        noted = recorded(DIFFERENCES.read_text(encoding="utf-8"))
        texts = [f"{name} {digest}\n{changed}" for (name, digest), changed in found.items() if (name, digest) not in noted]
        self.assertEqual("".join(texts), "", "not recorded in script-differences.txt")
        self.assertEqual(noted - set(found), set(), "recorded, and no difference any more")

    def test_the_comparison_waits_for_no_session_of_the_site_and_flux_orders_it(self):
        """The one difference of the two scripts that is neither the mark nor `--moved-from`, which a workspace's
        database is not opened without. The private site's `compare` first waits for a
        session of the site's server. The hosted service holds none between its looks, so this copy has no such wait,
        and Flux stands in its place: the Jobs' layer comes after the site's, which waits for its pod."""
        if not PRIVATE.exists():
            self.skipTest("the private site's move is tidied up: this is the only copy")
        private, hosted = ((where / "move.sh").read_text(encoding="utf-8") for where in (PRIVATE, MOVE))
        wait = '  must checks site --wait "$SITE_WAIT"\n'
        self.assertEqual((private.count(wait), hosted.count(wait), hosted.count("checks site")), (1, 0, 0))
        places = differences("move.sh", private, hosted)
        [(digest, place)] = [(digest, changed) for digest, changed in places.items() if "checks site" in changed]
        self.assertIn(("move.sh", digest), recorded(DIFFERENCES.read_text(encoding="utf-8")))
        gone = [line[1:] for line in place.splitlines(keepends=True) if line.startswith("-")]
        self.assertEqual(gone[1:], ["  STEP=site\n", '  whole "$SITE_WAIT" SITE_WAIT\n', wait])
        self.assertTrue(gone[0].startswith("  # "))  # with the comment that explained it,
        self.assertTrue(all(line.startswith("+  # ") for line in place.splitlines() if line.startswith("+")))  # for another
        for other in places.values():  # and every other difference is the mark, or the old file that `db open` is told
            if other != place:
                self.assertRegex(other, "TENANT|tenant|UNMARKED|--moved-from", other)
        [unit] = [doc for doc in load(FLUX) if doc["metadata"]["name"] == "specpulse-hosted-move"]
        self.assertIn({"name": "specpulse-hosted-app"}, unit["spec"]["dependsOn"])
        [site] = [doc for doc in load(FLUX.with_name("specpulse-hosted.yaml")) if doc["metadata"]["name"] == "specpulse-hosted-app"]
        self.assertEqual((site["spec"]["path"], site["spec"]["wait"]), ("./kubernetes/apps/specpulse-hosted/app", True))
        whole = RUNBOOK.read_text(encoding="utf-8")
        self.assertIn("**What this comparison does not check, and what stands in its place.**", whole)
        self.assertIn("| no `specpulse-hosted-compare-r1` at all, minutes after SWITCH |", whole)

    def test_a_difference_is_seen_and_can_be_recorded(self):
        one = "a\nb\nc\nd\n"
        self.assertEqual(differences("move.sh", one, one), {})
        for other in ("a\nb\nc\n", "a\nB\nc\nd\n", "a\nb\nc\nd", "a\nb\nc\nd\n\n", "a\r\nb\nc\nd\n", "a \nb\nc\nd\n"):
            self.assertEqual(len(differences("move.sh", one, other)), 1, other)
        self.assertEqual(len(differences("move.sh", "a\nb\na\n", "c\nb\nc\n")), 2)
        two = differences("move.sh", one, "A\nb\nc\nD\n")
        self.assertEqual(len(two), 2)
        [first] = differences("move.sh", one, "A\nb\nc\nd\n")
        self.assertIn(first, two)  # one place keeps its digest when another is changed too
        self.assertNotIn(first, differences("checks.py", one, "A\nb\nc\nd\n"))
        self.assertEqual(recorded(f"# words\n\nmove.sh {first} the wait; private copy after TIDY\n"), {("move.sh", first)})
        for bad in (f"move.sh {first}", "move.sh abc why", f"{first} move.sh why"):
            with self.assertRaises(ValueError):
                recorded(bad)

    def test_network(self):
        policies = {doc["metadata"]["name"]: doc["spec"] for doc in objects(MOVE) if doc["kind"] == "NetworkPolicy"}
        name, server = "app.kubernetes.io/name", {"podSelector": {"matchLabels": {"cnpg.io/cluster": "sp-data-pg"}}}
        port = [{"protocol": "TCP", "port": 5432}]
        dns = {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}],
               "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}  # fmt: skip
        both = ["Ingress", "Egress"]
        self.assertEqual(policies, {
            DATABASE: {"podSelector": {"matchLabels": {name: DATABASE}}, "policyTypes": both, "ingress": [],
                       "egress": [dns, {"to": [server], "ports": port}]},
            FILES: {"podSelector": {"matchLabels": {name: FILES}}, "policyTypes": both, "ingress": [], "egress": []},
            "sp-data-pg-from-move": {**server, "policyTypes": ["Ingress"], "ingress": [
                {"from": [{"podSelector": {"matchLabels": {name: DATABASE}}}], "ports": port}]},
        })  # fmt: skip

    def test_flux(self):
        docs = {doc["metadata"]["name"]: doc["spec"] for doc in load(FLUX)}
        gate = docs.pop("specpulse-hosted-move-gate", None)
        copied = docs.pop("specpulse-hosted-move-copy", None)
        restored = [docs.pop(f"specpulse-hosted-move-{name}", None) for name in ("restore", "restore-check")]
        [spec] = docs.values()
        self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-hosted-move")
        self.assertEqual((spec["prune"], spec["wait"]), (True, False))
        wanted = ["specpulse-hosted-app"]
        if gate:
            wanted.append("specpulse-hosted-move-gate")
            self.assertEqual((gate["path"], gate["prune"], gate["wait"]),
                             ("./kubernetes/apps/specpulse-hosted-move/gate", True, True))  # fmt: skip
            self.assertNotIn("dependsOn", gate)  # not the backup layer: the gate is asked before the copy is taken
            [job] = objects(GATE)
            self.assertGreaterEqual(int(gate["timeout"][:-1]) * 60, job["spec"]["activeDeadlineSeconds"] + 60)
        wanted += ["specpulse-hosted-move-copy"] if copied else []
        wanted += ["specpulse-hosted-move-restore-check"] if all(restored) else []
        self.assertEqual([one["name"] for one in spec["dependsOn"]], wanted)

    def test_the_site_on_postgresql(self):
        """The product's own setting (`servers` in specpulse.hosted.runtime), and the roles that the Jobs name."""
        inits = {box["name"]: box for box in pod(deployment())["initContainers"]}
        env = environment(web())
        if backend() == "sqlite":
            self.assertEqual(list(inits), ["prepare"])
            self.assertFalse([name for name in env if name.startswith(("SP_PG", "PG", "SPECPULSE_PG"))])
            return
        realm = "sp-" + "0" * 32
        [(whose, _)] = servers(env["SP_PG_TARGETS"], realm).items()
        with self.assertRaises(ValueError):  # the form without a generation, which stops the site's start
            servers(env["SP_PG_TARGETS"].replace(f":{whose[1]}=", "=", 1), realm)
        server = re.compile(r"\$\(SP_WORKSPACE_A\):([0-9]+)=(postgresql://sp-data-pg-rw\.specpulse-hosted\.svc:5432/workspace_[a-z](?:_m[0-9]+)?)\?user=specpulse_app")
        found = server.fullmatch(env["SP_PG_TARGETS"])
        self.assertTrue(found, env["SP_PG_TARGETS"])
        self.assertEqual(int(found[1]), generation(found[2]))
        for job in jobs().values():  # the site opens what the Jobs have marked
            if tenant := environment(pod(job)["containers"][0]).get("TENANT"):
                self.assertEqual(tenant.partition(":")[2], found[1])
        order = [one["name"] for one in web()["env"]]  # a reference to a later variable is not resolved
        self.assertLess(order.index("SP_WORKSPACE_A"), order.index("SP_PG_TARGETS"))
        tls = {"SPECPULSE_PG_PREVIEW": "1", "PGSSLMODE": "verify-full", "PGSSLROOTCERT": "/run/secrets/pg-ca.crt"}
        self.assertLessEqual(tls.items(), env.items())
        self.assertNotIn("SP_PG_PASSWORD_FILE", env)  # the product's default is the file that is mounted
        self.assertEqual(environment(inits["migrate"]), {"HOME": "/tmp", "SP_WORKSPACE_A": None, **tls})
        self.assertEqual(inits["migrate"]["args"], [
            "migrate", "--db", f"{found[2]}?user=specpulse_owner", "--db-password-file", "/run/secrets/pg-password",
            "--tenant", f"$(SP_WORKSPACE_A):{found[1]}",
            *(word for role in ["specpulse_app=application", *ACCESS] for word in ("--access", role))])  # fmt: skip

    def test_the_runbook_types_no_command_into_a_pod_or_a_database(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?i)drop\s+database|dropdb|create job|kubectl[^\n]* exec|\bk exec")
        for needed in ("specpulse-hosted-before-postgresql-m1", "OFFLINE_SET_OK", "PREFLIGHT_OK", "MOVE_OK", "COMPARE_OK",
                       "RESUME_OK", "BACK_OK", "TIDY_OK", "7,859,871,744", "11,789,807,616", "80Gi", "27 hours"):  # fmt: skip
            self.assertIn(needed, text)


class Gate(unittest.TestCase):
    NOW = 1_790_000_000  # 2026-09-21T14:13:20Z

    def stamp(self, seconds):
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(seconds))

    def whole(self, seconds, *, without=(), empty=()):
        return "".join(f"{self.stamp(seconds)}/{name};{0 if name in empty else 33}\n"
                       for name in ("COMPLETE", "control.age", "customers.age", "manifest.age", "pg.age") if name not in without)  # fmt: skip

    def ask(self, listing, start, code=0):
        with tempfile.TemporaryDirectory() as work:
            root = pathlib.Path(work)
            (root / "listing").write_text(listing)
            for name, text in (("rclone", f'echo "$*" > {work}/asked; cat {work}/listing; exit {code}'),
                               ("date", f'echo {self.NOW}')):  # fmt: skip
                (root / name).write_text(f"#!/bin/sh\n{text}\n")
                (root / name).chmod(0o755)
            for name in ("access_key_id", "secret_access_key"):
                (root / name).write_text(f"word-of-{name}\n")
            done = subprocess.run(["sh", str(GATE / "offline-set.sh")], capture_output=True, text=True, env={
                "PATH": f"{work}:{os.environ['PATH']}", "TMP": work, "SP_READER": work, "WINDOW_START": start,
                "SP_TERMINATION": f"{work}/end"})  # fmt: skip
            last = done.stdout.strip().splitlines()[-1]
            self.assertEqual((root / "end").read_text().strip(), last)
            self.assertNotIn("word-of-", done.stdout + done.stderr + ((root / "asked").read_text() if (root / "asked").exists() else ""))
            self.assertEqual(done.returncode, 0 if last.startswith("OFFLINE_SET_OK") else 1)
            return last

    def test_the_newest_complete_set_decides(self):
        start = self.NOW + 7200
        day = 86400
        for listing, wanted in (
            (self.whole(start - day), "OFFLINE_SET_OK"), (self.whole(self.NOW - 60), "OFFLINE_SET_OK"),
            (self.whole(start - 9 * day) + self.whole(start - 3600 * 20), "OFFLINE_SET_OK"),
            (self.whole(start - day - 1), "was captured"), ("", "there is no complete"),
            # a set that is not whole does not count, and an older whole one is too old
            (self.whole(start - 3600 * 20, without=("COMPLETE",)), "there is no complete"),
            (self.whole(start - 3600 * 20, without=("pg.age",)), "there is no complete"),
            (self.whole(start - 3600 * 20, empty=("customers.age",)), "there is no complete"),
            (self.whole(start - 2 * day) + self.whole(start - 3600, without=("COMPLETE",)), "was captured"),
            (self.whole(start + day), "in the future"), ("other/COMPLETE;3\nCOMPLETE;3\n", "there is no complete"),
        ):  # fmt: skip
            self.assertIn(wanted, self.ask(listing, self.stamp(start)), listing)
        self.assertIn("cannot be listed", self.ask(self.whole(self.NOW), self.stamp(start), code=3))

    def test_the_window_is_a_time_and_not_an_old_one(self):
        good = self.whole(self.NOW - 60)
        for start in ("WINDOW_START_PLACEHOLDER", "", "20261321T100000Z", "2026-09-21T10:00:00Z"):
            self.assertIn("is not a time", self.ask(good, start), start)
        self.assertIn("is over", self.ask(good, self.stamp(self.NOW - 10801)))
        self.assertIn("OFFLINE_SET_OK", self.ask(good, self.stamp(self.NOW - 10800)))

    def test_the_script_counts_the_days_as_everybody_does(self):
        for moment in (1_772_236_799, 1_772_323_200, 1_798_761_599, 1_798_761_600, 1_835_395_200):  # month and year ends, a leap day
            self.NOW = moment
            self.assertIn("OFFLINE_SET_OK", self.ask(self.whole(moment - 86400), self.stamp(moment)))
            self.assertIn("was captured", self.ask(self.whole(moment - 86401), self.stamp(moment)))

    def test_the_job(self):
        """The reader's key of the bucket, as the job has it that copies a set off site, and nothing else."""
        [job], [made] = objects(GATE), kustomization(GATE)["configMapGenerator"]
        self.assertEqual((made["name"], made["namespace"], made["files"]),
                         ("specpulse-hosted-offline-set", "backup-offsite", ["offline-set.sh"]))  # fmt: skip
        spec, [box] = pod(job), pod(job)["containers"]
        self.assertEqual((job["metadata"]["namespace"], job["spec"]["backoffLimit"]), ("backup-offsite", 0))
        self.assertIs(spec["automountServiceAccountToken"], False)
        [other] = load(REPO / "kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml")
        copier = other["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(box["image"], copier["containers"][0]["image"])
        secret = next(one["secret"] for one in copier["volumes"] if one["name"] == "reader")
        self.assertEqual([one["secret"] for one in spec["volumes"] if "secret" in one], [{**secret, "defaultMode": 0o440}])
        self.assertEqual(set(environment(box)), {"HOME", "WINDOW_START"})
        self.assertEqual([one["name"] for one in box["volumeMounts"] if not one.get("readOnly")], ["tmp"])
        [tmp] = [one["emptyDir"] for one in spec["volumes"] if one["name"] == "tmp"]
        self.assertEqual(tmp["medium"], "Memory")
        text = (GATE / "offline-set.sh").read_text(encoding="utf-8")
        self.assertIn("endpoint = https://192.168.1.225:7070", text)
        self.assertEqual(re.findall(r"(?m)^ *rclone (\S+)", text), ["lsf"])  # it lists, and nothing else


class LiveChecks(unittest.TestCase):
    """What this move meets on the cluster for the first time is checked live, by reads alone: the runbook's section."""

    def setUp(self):
        self.whole = RUNBOOK.read_text(encoding="utf-8")
        self.section = re.search(r"^## Live checks\b.*?(?=^## )", self.whole, re.S | re.M).group(0)

    def test_the_four_are_there_each_with_who_and_when(self):
        rows = re.findall(r"^\| ([0-9]) \| (.+) \|$", self.section, re.M)
        self.assertEqual([number for number, _ in rows], ["1", "2", "3", "4"])
        for number, rest in rows:
            what, when, good, other = rest.split(" | ")
            self.assertIn("the reviewer", when, number)  # who runs it; the first words of the cell say when
            self.assertIn(f'"Live check {number}"', other, number)  # where the other answers are
            self.assertIn(f"### Live check {number}: ", self.section)
            self.assertIn("**Good:**", self.section.split(f"### Live check {number}: ")[1].split("### ")[0], number)
        for words in ("The reviewer runs them.", "Nobody runs anything by hand that changes the cluster"):
            self.assertIn(words, self.section)
        steps = self.whole.replace(self.section, "").lower()
        for number in "1234":  # each is linked from the step that meets it
            self.assertIn(f"live check {number}", steps)

    def test_the_move_says_the_seconds_of_each_step_and_the_runbook_reads_those_of_schema(self):
        """The emptying of the tables in `schema` is timed on the cluster by the move itself: its line must be there."""
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        self.assertIn('say "step $1: done seconds=$((SECONDS - began))"', script)
        steps = re.search(r'for one in ([a-z ]+); do step "\$one"; done', script).group(1).split()
        self.assertIn("schema", steps)  # run by `step`, so with its seconds
        self.assertIn("grep -E '^step [a-z]+: done seconds='", self.section)
        self.assertIn("`step schema: done seconds=<n>`", self.section)
        self.assertIn("**`step schema` over 300 s: the move goes on, it is under its limit of 900 s;", self.section)

    def test_its_commands_only_read(self):
        blocks = re.findall(r"^```sh\n(.*?)^```", self.section, re.S | re.M)
        self.assertGreaterEqual(len(blocks), 4)
        commands = "".join(blocks).replace("\\\n", " ").splitlines()
        self.assertGreaterEqual(len(commands), 12)
        for command in commands:
            self.assertRegex(command, r"\A(k|kubectl --context admin@ai -n [a-z-]+) (get|logs) ", command)
            bare = re.sub(r"'[^']*'", "''", command)  # a quoted pattern or path is no command
            self.assertNotRegex(bare, r"[;&>`]|\$\(|\|(?! grep -E ''\Z)", command)  # one read, at most filtered

    def test_the_places_that_it_names_are_as_it_says(self):
        """Each is in the section, and wherever the file is there, the line holds those words."""
        for name, line, words in (
            ("move-job.yaml", 16, "activeDeadlineSeconds: 6600"),
            ("compare-job.yaml", 16, "activeDeadlineSeconds: 1800"),
            ("resume-job.yaml", 17, "activeDeadlineSeconds: 1800"),
            ("move.sh", 227, "flock -w 120"),
        ):  # fmt: skip
            self.assertIn(f"`kubernetes/apps/specpulse-hosted-move/{name}:{line}`", self.section)
            if name != "move.sh":
                self.assertIn(f"`{words}`", self.section, name)
            if (MOVE / name).exists():
                self.assertIn(words, (MOVE / name).read_text(encoding="utf-8").splitlines()[line - 1], name)


class Placeholders(unittest.TestCase):
    """Each fails until its value is set, so that nothing can be merged with it."""

    def text(self):  # not shown by a failure: it is long
        paths = [*MOVE.glob("*.yaml"), *RESTORE.glob("*.yaml"), *CHECK.glob("*.yaml"), APP / "deployment.yaml"]
        if "gate" in FLUX.read_text(encoding="utf-8"):
            paths += GATE.glob("*.yaml")
        return "".join(path.read_text(encoding="utf-8") for path in paths)

    def test_the_image_is_set(self):
        self.assertFalse("IMAGE_PIN_PLACEHOLDER" in self.text(), "the release that has SP_PG_TARGETS")

    def test_the_secret_names_the_workspace(self):
        """The key is there, encrypted, and as long as an id is: a line end after it would name another directory."""
        [secret] = load(KEYS)
        value = re.match(r"ENC\[AES256_GCM,data:([A-Za-z0-9+/=]+),", secret["stringData"].get("workspace-a", ""))
        self.assertTrue(value, "`workspace-a` is not in specpulse-hosted-workspace: the runbook, `What must be true first`")
        self.assertEqual(len(base64.b64decode(value[1])), len("sp-") + 32)

    def test_the_window_is_set(self):
        self.assertFalse("WINDOW_START_PLACEHOLDER" in self.text(), "as 20260101T200000Z, in the gate and in the move")

    def test_the_rehearsal_is_recorded(self):
        """No gate, no copy that counts and no later step without the record that a copy was restored and read, with the image
        that the site has now. The trial and the rehearsal's own steps need none."""
        layers = {doc["metadata"]["name"] for doc in load(FLUX)}
        copies = [doc["metadata"]["name"] for doc in (objects(COPY) if COPY.exists() else [])]
        if not ("specpulse-hosted-move-gate" in layers or any("-trial" not in name for name in copies)
                or any("-preflight-" not in name for name in jobs())):  # fmt: skip
            return
        self.assertTrue(RECORD.exists(), "no restore-rehearsal.txt")
        [line] = [line for line in RECORD.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        found = re.fullmatch(RESTORED, line)
        self.assertTrue(found, "no record of a restored copy yet: the runbook, `The rehearsal`")
        self.assertEqual(f"sha256:{found[1]}", digest(), "the rehearsal was made with another image")

    def test_the_restore_of_the_dump_is_recorded(self):
        for job in jobs().values():
            record = environment(pod(job)["containers"][0]).get("REHEARSAL")
            if record is not None:
                self.assertRegex(record, REHEARSED + r"\Z", "no record of a restore rehearsal yet")


if __name__ == "__main__":
    unittest.main()
