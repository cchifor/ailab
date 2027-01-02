"""Pins the contract of the Jobs that move specpulse.chifor.me from SQLite to PostgreSQL (kubernetes/apps/specpulse-move,
application issue #168; docs/runbooks/specpulse-postgresql-cutover.md), at every step of the move: the same tests run on
the preflight, the move, the switch, the resume, the tidying, a second try and the way back, and on the list without a
Job that a pin leaves once the move has ended.

What each Job may mount and reach, that no Job names the private key of the database's CA, that the Jobs and the site have
one image and that it is set, and which Job may stand beside which form of the site. The script's behaviour is in
test-specpulse-move.sh, the rendered manifests are in test-specpulse-move-render.sh. PyYAML is the runner's system package.
"""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest import mock

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
MOVE = REPO / "kubernetes/apps/specpulse-move"
SITE = REPO / "kubernetes/apps/apps/specpulse"
IMAGE = REPO / "kubernetes/components/specpulse-image/kustomization.yaml"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-move.yaml"
IMAGE_NAME = "REGISTRY_PLACEHOLDER/specpulse/specpulse"

OWNER = ("owner", "specpulse-pg-app", "password")
APPLICATION = ("application", "specpulse-pg-role-app", "password")
CA = ("ca", "specpulse-pg-ca", "ca.crt")
KEY = ("key", "specpulse-secrets", "secret-key")
DATABASE, FILES = "specpulse-move", "specpulse-move-files"  # the labels that the NetworkPolicies select
# The mode of move.sh -> its label, exactly the Secrets it mounts (each one key), /data, and where it may run.
MODES = {
    "source": (FILES, set(), "reads", "beside"),
    "preflight": (DATABASE, {OWNER, APPLICATION, CA}, None, None),
    "move": (DATABASE, {OWNER, APPLICATION, CA, KEY}, "writes", "apart"),
    "compare": (DATABASE, {APPLICATION, CA, KEY}, "reads", "beside"),
    "resume": (DATABASE, {OWNER, APPLICATION, CA, KEY}, "reads", "beside"),
    "back": (DATABASE, {OWNER, CA}, "writes", "apart"),
    "tidy": (FILES, set(), "reads", "beside"),
}
ENVIRONMENT = {
    "PG_HOST": "specpulse-pg-rw.specpulse.svc", "PG_PORT": "5432",
    "OWNER_ROLE": "specpulse_owner", "APPLICATION_ROLE": "specpulse_app",
    # Exactly these pairs (issue #168, the dry run): `monitor` would give rights for good, `postgres` is refused,
    # and without `connect` the metrics exporter skips the database in silence.
    "OTHER_ROLES": "streaming_replica=server cnpg_metrics_exporter=connect",
    "SPECPULSE_PG_PREVIEW": "1", "PGSSLMODE": "verify-full", "PGSSLROOTCERT": "/run/specpulse-move/ca/ca.crt",
}  # fmt: skip
SITE_LABELS = {"app.kubernetes.io/name": "specpulse", "app.kubernetes.io/instance": "specpulse"}
NAME = re.compile(r"specpulse-(source|preflight|move|compare|resume|back|tidy)-r[0-9]+")
# What the look at the file may be told: whole seconds or minutes. Only a pull request of the window sets HOOK_WAIT.
SOURCE_KNOBS = ("HOOK_WAIT", "WEEKLY_BEFORE", "WEEKLY_AFTER", "RESTORE_POINT_MAX_AGE")
DATABASE_NAME = re.compile(r"specpulse(_m[0-9]+)?")  # the server's first one, or one made for a later window
IDENTIFIER = re.compile(r"[a-z0-9-]+")
# What a pull request may accept: the figure that the refusal before it told (move.sh).
ACCEPTED = {"back": ("ACCEPT_LOSS", re.compile(r"[1-9][0-9]*|unknown")),
            "resume": ("ACCEPT_WRITTEN", re.compile(r"[1-9][0-9]*"))}  # fmt: skip
# The record of the restore rehearsal, for whoever reviews TIDY; `record` is the number of the comment on the issue.
REHEARSED = re.compile(r"dump=[0-9]{8}T[0-9]{6}Z tables=[1-9][0-9]* rows=[1-9][0-9]* result=fits record=[0-9]+")


def load(path):
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def kustomization(directory):
    return load(directory / "kustomization.yaml")[0]


def objects(directory):
    return [doc for name in kustomization(directory)["resources"] for doc in load(directory / name)]


def jobs():
    return {doc["metadata"]["name"]: doc for doc in objects(MOVE) if doc["kind"] == "Job"}


def kept():
    """Every Job that has a file here, listed or not, and every listed one: a pin takes the finished Jobs out of the
    list and their files stay until the tidying, so a pull request can list one again as it stands."""
    filed = [doc for path in sorted(MOVE.glob("*-job.yaml")) for doc in load(path) if doc["kind"] == "Job"]
    return {doc["metadata"]["name"]: doc for doc in filed} | jobs()


def pod(job):
    return job["spec"]["template"]["spec"]


def texts(value):
    """Every key and every text of a document."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)
    else:
        yield str(value)


def problems(job):
    """What is wrong with one Job, as a list; empty for a good one."""
    found = []
    spec, template = pod(job), job["spec"]["template"]
    name = job["metadata"]["name"]
    if not NAME.fullmatch(name):
        return [f"the name {name}"]
    mode = name.split("-")[1]
    label, secrets, data, place = MODES[mode]

    def want(value, wanted, what):
        if value != wanted:
            found.append(f"{what}: {value!r}")

    want(job["metadata"]["namespace"], "specpulse", "namespace")
    want(job["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"}, "annotations")
    want(job["spec"]["backoffLimit"], 0, "backoffLimit")
    want("ttlSecondsAfterFinished" in job["spec"], False, "a ttl, after which Flux would make and run it again")
    want(0 < job["spec"]["activeDeadlineSeconds"] <= 6600, True, "activeDeadlineSeconds")
    want(template["metadata"]["labels"]["app.kubernetes.io/name"], label, "label")
    want("app.kubernetes.io/instance" in template["metadata"]["labels"], False, "a label of the site")
    want(spec["restartPolicy"], "Never", "restartPolicy")
    want(spec["automountServiceAccountToken"], False, "service account token")
    want(spec["enableServiceLinks"], False, "service links")
    for forbidden in ("initContainers", "hostNetwork", "hostPID", "hostIPC", "serviceAccountName", "ephemeralContainers"):
        want(forbidden in spec, False, forbidden)
    ids = {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}}
    want(spec["securityContext"], {**ids, "fsGroup": 10001, "fsGroupChangePolicy": "OnRootMismatch"}, "pod security")
    want(len(spec["containers"]), 1, "containers")
    [box] = spec["containers"][:1]
    want(box["securityContext"], {**ids, "privileged": False, "allowPrivilegeEscalation": False,
                                  "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}, "security")  # fmt: skip
    want(box["image"], IMAGE_NAME, "an image that the component does not pin")
    want((box["command"], box["args"]), (["bash", "/opt/specpulse-move/move.sh"], [mode]), "command")
    want("limits" in box["resources"] and "memory" in box["resources"]["limits"], True, "a memory limit")
    if mode == "move":  # `db verify` was seen to take 737 MiB
        want(box["resources"]["limits"]["memory"], "2Gi", "the memory of the move")

    # The environment: names and settings only, exactly these.
    want("envFrom" in box, False, "envFrom")
    env = {}
    for entry in box["env"]:
        want(sorted(entry), ["name", "value"], f"the environment's {entry['name']}")
        env[entry["name"]] = entry.get("value")
    # The Job's deadline deletes the pod, and its last line with it. So the script is told to end itself below the
    # deadline, by one to five minutes, and the pod stays to be read.
    ends, deadline = env.pop("MOVE_ENDS_AFTER", None), job["spec"]["activeDeadlineSeconds"]
    want(isinstance(ends, str) and ends.isdigit() and 60 <= deadline - int(ends) <= 300, True, "MOVE_ENDS_AFTER")
    wanted = {"HOME": "/tmp"} | (ENVIRONMENT if label == DATABASE else {})
    if label == DATABASE:
        want(bool(DATABASE_NAME.fullmatch(env.pop("PG_DATABASE", ""))), True, "PG_DATABASE")
    if mode == "source":
        want(env.pop("MOVE_FILE", None), "specpulse.db", "MOVE_FILE")
        # Every look at the file refuses the same hours of a Sunday, until 05:00 UTC: the script's own default is longer.
        want(env.get("WEEKLY_AFTER"), "120", "WEEKLY_AFTER")
        if "WEEKLY_SCHEDULE" in env:
            want(bool(re.fullmatch(r"[0-9]{1,2} [0-9]{1,2} \* \* [0-7*]", str(env.pop("WEEKLY_SCHEDULE")))), True, "WEEKLY_SCHEDULE")
        for knob in SOURCE_KNOBS:
            if knob in env:
                given = env.pop(knob)
                want(isinstance(given, str) and bool(re.fullmatch(r"[1-9][0-9]*", given)), True, knob)
                if knob == "HOOK_WAIT" and isinstance(given, str) and given.isdigit():  # and time for the digest after it
                    want(job["spec"]["activeDeadlineSeconds"] >= int(given) + 600, True, "a deadline before the wait ends")
    elif mode != "preflight":
        want(bool(IDENTIFIER.fullmatch(env.pop("MOVE_ID", ""))), True, "MOVE_ID")
    if mode == "move" and "RESET" in env:
        want(bool(IDENTIFIER.fullmatch(env.pop("RESET"))), True, "RESET")
    if mode in ACCEPTED and ACCEPTED[mode][0] in env:
        accepted = env.pop(ACCEPTED[mode][0])
        want(isinstance(accepted, str) and bool(ACCEPTED[mode][1].fullmatch(accepted)), True, ACCEPTED[mode][0])
    if mode == "tidy":
        want(bool(env.pop("REHEARSAL", "")), True, "REHEARSAL")  # its form: test_the_rehearsal_is_recorded
    want(env, wanted, "the environment")

    # The Secrets, by volume, key and place; and nothing else is mounted.
    mounts = {mount["name"]: mount for mount in box["volumeMounts"]}
    want(len(mounts), len(box["volumeMounts"]), "a volume is mounted twice")
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    want(set(mounts), set(volumes), "volumes without a mount, or the other way")
    mounted = set()
    for volume in volumes.values():
        source = volume.get("secret")
        if source is None:
            continue
        for item in source.get("items") or [{"key": "EVERY KEY", "path": None}]:
            mounted.add((volume["name"], source["secretName"], item["key"]))
            want(item["path"], item["key"], "the file's name")
        want(source.get("defaultMode"), 0o440, f"the mode of {volume['name']}")
        want(mounts[volume["name"]]["mountPath"], f"/run/specpulse-move/{volume['name']}", "the place")
    want(mounted, secrets, "the Secrets")
    others = {name: {key: value for key, value in volume.items() if key != "name"}
              for name, volume in volumes.items() if "secret" not in volume}  # fmt: skip
    limit = others.get("tmp", {}).get("emptyDir", {}).get("sizeLimit")
    want(bool(limit), True, "a limit of /tmp")
    want(others, {"script": {"configMap": {"name": "specpulse-move-script", "defaultMode": 0o444}},
                  "tmp": {"emptyDir": {"sizeLimit": limit}},
                  **({"data": {"persistentVolumeClaim": {"claimName": "specpulse-data"}}} if data else {})}, "volumes")  # fmt: skip
    writable = {name for name, mount in mounts.items() if mount.get("readOnly") is not True}
    want(writable, {"tmp"} | ({"data"} if data == "writes" else set()), "what can be written")

    # Where: never beside the site, or on its node because the volume is there.
    rule = {"requiredDuringSchedulingIgnoredDuringExecution": [
        {"labelSelector": {"matchLabels": SITE_LABELS}, "topologyKey": "kubernetes.io/hostname"}]}  # fmt: skip
    want(spec.get("affinity"), {None: None, "apart": {"podAntiAffinity": rule}, "beside": {"podAffinity": rule}}[place],
         "affinity")  # fmt: skip

    if any("ca.key" in text for text in texts(job)):
        found.append("it names ca.key")
    return found


def step_problems(names, replicas, backend):
    """Whether these Jobs may stand beside this form of the site; `names` without their number."""
    kinds = [name.split("-")[1] for name in names]
    found = [f"two Jobs of {kind}" for kind in set(kinds) if kinds.count(kind) > 1]
    if replicas not in (0, 1):
        found.append(f"{replicas} replicas")
    if backend == "sqlite":
        if set(kinds) & {"compare", "resume", "tidy"}:
            found.append("a Job of the time after the switch, and the site is on its file")
        # 0 replicas without a move Job is the stopped move, or the way back while the old file is brought to its place.
        if "move" in kinds and replicas != 0:
            found.append("the move Job stands with the site at 0 replicas only")
        if "move" in kinds and "source" not in kinds:
            found.append("a move without the look at the file before it")
        if {"move", "back"} <= set(kinds):
            found.append("the move and the way back")
    else:
        if replicas != 1 or "back" in kinds:
            found.append("the site on PostgreSQL has one replica and no way back")
        if "tidy" in kinds and set(kinds) != {"tidy"}:
            found.append("the tidying stands alone: the other Jobs go with it")
        if "resume" in kinds and "move" not in kinds:
            found.append("a resume without the move before it")
    return found


BACKUP = re.compile(r"specpulse-before-postgresql-(m[0-9]+)(-trial|-r[0-9]+)?")
VOLUME_BACKUP = {
    "includedNamespaces": ["specpulse"],
    "includedResources": ["pods", "persistentvolumeclaims", "persistentvolumes"],
    "labelSelector": {"matchLabels": SITE_LABELS},
    "resourcePolicy": {"kind": "configmap", "name": "velero-volume-policy"},  # no emptyDir: the one claim is left
    "defaultVolumesToFsBackup": True, "snapshotVolumes": False, "storageLocation": "default", "ttl": "720h0m0s",
}  # fmt: skip


def copy_problems(backups, names, replicas, backend, move_ids):
    """The copy off the volume: made while the site runs, there before the move, and listed until the tidying."""
    kinds = {name.split("-")[1] for name in names}
    found = []
    if len(backups) > 1:
        found.append("more than one")
    if "move" in kinds and not backups:
        found.append("a move without a copy off the volume before it")
    if backups and kinds & {"back", "tidy"}:
        found.append("the file of the backup is still listed after the move or the way back")
    # After the resume a pin takes the finished Jobs out of the list. The backup of that move stays listed alone until
    # the tidying takes its file: nothing but its own 30 days ends it.
    alone = backend == "postgresql" and not kinds
    if backups and backend == "postgresql" and "move" not in kinds and not alone:
        found.append("a backup of a site that has moved")
    for doc in backups:
        named = BACKUP.fullmatch(doc["metadata"]["name"])
        if not named or (("move" in kinds or alone) and ({named[1]} != set(move_ids) or named[2] == "-trial")):
            found.append("the name of the backup is not that of this move")
        if (doc["apiVersion"], doc["metadata"]["namespace"]) != ("velero.io/v1", "velero"):
            found.append("it is not where Velero looks")
        if doc["spec"] != VOLUME_BACKUP:
            found.append("the backup is not of this one volume for 30 days")
        if doc["metadata"].get("annotations") != {"kustomize.toolkit.fluxcd.io/prune": "disabled"}:
            found.append("the backup would go with its file")
        if doc["metadata"].get("labels"):
            found.append("a label, by which a schedule could count it")
    return found


def copies():
    return [doc for doc in objects(MOVE) if doc["kind"] == "Backup"]


def agents_let_in():
    """SPECPULSE_MCP_DISABLED, as the site's patch sets it. It is the same in every step: while the server refuses the
    application's writes an agent is answered, and nothing is written."""
    [found] = re.findall(r"- name: SPECPULSE_MCP_DISABLED\n +value: \"([01])\"",
                         (SITE / "kustomization.yaml").read_text(encoding="utf-8"))  # fmt: skip
    return found == "0"


class Jobs(unittest.TestCase):
    def test_every_job_keeps_the_contract(self):
        self.assertTrue(kept())  # the files too: a Job that is out of the list keeps the contract until its file goes
        for name, job in kept().items():
            with self.subTest(name):
                self.assertEqual(problems(job), [])

    def test_move_jobs_never_mount_ca_key(self):
        """The Secret of the CA holds its private key too. The files are read as well: a Job that is not listed yet."""
        for path in sorted(MOVE.glob("*.yaml")):
            for doc in load(path):
                self.assertFalse([text for text in texts(doc) if "ca.key" in text], path.name)
        for name, job in kept().items():
            for volume in pod(job)["volumes"]:
                if volume.get("secret", {}).get("secretName") == "specpulse-pg-ca":
                    self.assertEqual(volume["secret"]["items"], [{"key": "ca.crt", "path": "ca.crt"}], name)

    def test_the_contract_sees_what_is_wrong(self):
        good = load(MOVE / "preflight-job.yaml")[0] if (MOVE / "preflight-job.yaml").exists() else next(iter(jobs().values()))
        self.assertEqual(problems(good), [])

        def broken(change):
            job = copy.deepcopy(good)
            change(job, pod(job), pod(job)["containers"][0])
            return problems(job)

        def volume(spec, name):
            return next(one for one in spec["volumes"] if one["name"] == name)

        changes = {
            "a name": lambda job, spec, box: job["metadata"].update(name="specpulse-other-r1"),
            "retries": lambda job, spec, box: job["spec"].update(backoffLimit=3),
            "no force annotation": lambda job, spec, box: job["metadata"].update(annotations={}),
            "a literal image": lambda job, spec, box: box.update(image="registry.chifor.me/specpulse/specpulse@sha256:0"),
            "a root file system": lambda job, spec, box: box["securityContext"].update(readOnlyRootFilesystem=False),
            "a capability": lambda job, spec, box: box["securityContext"].update(capabilities={"add": ["CHOWN"]}),
            "a token": lambda job, spec, box: spec.update(automountServiceAccountToken=True),
            "the site's label": lambda job, spec, box: job["spec"]["template"]["metadata"]["labels"].update(SITE_LABELS),
            "a password in the environment": lambda job, spec, box: box["env"].append(
                {"name": "PGPASSWORD", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}),
            "a knob of the tests": lambda job, spec, box: box["env"].append({"name": "MOVE_LIB", "value": "/tmp"}),
            "no end of its own before the deadline": lambda job, spec, box: box["env"].remove(
                next(one for one in box["env"] if one["name"] == "MOVE_ENDS_AFTER")),
            "an end of its own at the deadline": lambda job, spec, box: next(
                one for one in box["env"] if one["name"] == "MOVE_ENDS_AFTER").update(
                    value=str(job["spec"]["activeDeadlineSeconds"])),
            "every key of a Secret": lambda job, spec, box: volume(spec, "script").update(
                secret={"secretName": "specpulse-pg-ca", "defaultMode": 0o440}),
            "a volume it may not have": lambda job, spec, box: (
                spec["volumes"].append({"name": "data", "persistentVolumeClaim": {"claimName": "specpulse-data"}}),
                box["volumeMounts"].append({"name": "data", "mountPath": "/data"})),
            "a script that can be written": lambda job, spec, box: box["volumeMounts"][0].pop("readOnly"),
        }  # fmt: skip
        if any(one["name"] == "ca" for one in pod(good)["volumes"]):
            changes |= {
                "the CA's private key": lambda job, spec, box: volume(spec, "ca")["secret"]["items"].append(
                    {"key": "ca.key", "path": "ca.key"}),
                "the CA's whole Secret": lambda job, spec, box: volume(spec, "ca")["secret"].pop("items"),
                "a Secret that can be written": lambda job, spec, box: next(
                    one for one in box["volumeMounts"] if one["name"] == "ca").pop("readOnly"),
                "no check of the server's name": lambda job, spec, box: next(
                    one for one in box["env"] if one["name"] == "PGSSLMODE").update(value="require"),
            }  # fmt: skip
        for what, change in changes.items():
            with self.subTest(what):
                self.assertTrue(broken(change), what)


class Steps(unittest.TestCase):
    def test_the_jobs_fit_the_form_of_the_site(self):
        text = (SITE / "manifests.yaml").read_text(encoding="utf-8")
        backend = "postgresql" if "postgresql://" in text else "sqlite"
        counts = {entry["name"]: entry["count"] for entry in kustomization(SITE).get("replicas", [])}
        self.assertLessEqual(set(counts), {"specpulse"})
        self.assertEqual(step_problems(list(jobs()), counts.get("specpulse", 1), backend), [])
        self.assertTrue(agents_let_in())
        # One move at a time: a comparison of another window's digests would say nothing.
        # With no Job in the list the move is the one that the files name: the backup that stays listed is that move's.
        ids = {entry["value"] for job in (jobs() or kept()).values() for entry in pod(job)["containers"][0]["env"]
               if entry["name"] == "MOVE_ID"}  # fmt: skip
        self.assertLessEqual(len(ids), 1, ids)
        self.assertEqual(copy_problems(copies(), list(jobs()), counts.get("specpulse", 1), backend, ids), [])
        # The look at the file awaits the copy of a backup's hook exactly when a backup is listed beside it: in the
        # window its last line names the copy that the backup off the volume holds, and days before nothing is awaited.
        for name, job in jobs().items():
            if name.split("-")[1] == "source":
                waits = "HOOK_WAIT" in {entry["name"] for entry in pod(job)["containers"][0]["env"]}
                counted = [one for one in copies() if not one["metadata"]["name"].endswith("-trial")]
                self.assertEqual(waits, bool(counted), name)

    def test_one_database_that_the_repository_makes(self):
        named = {entry["value"] for job in jobs().values() for entry in pod(job)["containers"][0]["env"]
                 if entry["name"] == "PG_DATABASE"}  # fmt: skip
        named |= set(re.findall(r"specpulse-pg-rw\.specpulse\.svc:5432/([a-z0-9_]+)\?",
                                (SITE / "kustomization.yaml").read_text(encoding="utf-8")))  # fmt: skip
        self.assertLessEqual(len(named), 1, named)
        [cluster] = [doc for doc in load(SITE / "pg-cluster.yaml") if doc["kind"] == "Cluster"]
        made = {cluster["spec"]["bootstrap"]["initdb"]["database"]}
        for doc in objects(SITE):
            if doc.get("apiVersion", "").startswith("postgresql.cnpg.io/") and doc["kind"] == "Database":
                spec = doc["spec"]
                self.assertEqual((spec["ensure"], spec["owner"], spec["cluster"], spec["databaseReclaimPolicy"]),
                                 ("present", "specpulse_owner", {"name": "specpulse-pg"}, "retain"))  # fmt: skip
                self.assertEqual((spec["encoding"], spec["localeCollate"], spec["localeCType"]), ("UTF8", "C", "C"))
                made.add(spec["name"])
        self.assertLessEqual(named, made)

    def test_every_step_of_the_runbook_and_no_other(self):
        first, move, compare, resume = ("specpulse-preflight-r1", "specpulse-move-r1", "specpulse-compare-r1",
                                        "specpulse-resume-r1")  # fmt: skip
        file, again = "specpulse-source-r1", "specpulse-source-r2"  # days before, and in the window after the copy
        for names, replicas, backend in (
            ([first], 1, "sqlite"), ([first, file], 1, "sqlite"), ([first, again], 1, "sqlite"),
            ([first, again, move], 0, "sqlite"), ([first, again, "specpulse-move-r2"], 0, "sqlite"),
            ([first, again, move, compare], 1, "postgresql"), ([first, again, move, compare, resume], 1, "postgresql"),
            (["specpulse-tidy-r1"], 1, "postgresql"), ([first, again, "specpulse-back-r1"], 1, "sqlite"),
            ([first, again], 0, "sqlite"), ([first, again, "specpulse-back-r1"], 0, "sqlite"),  # the stopped move; back 1
            ([], 1, "postgresql"),  # after the resume, a pin took the finished Jobs out of the list
        ):  # fmt: skip
            self.assertEqual(step_problems(names, replicas, backend), [], names)
        for names, replicas, backend in (
            ([first, again, move], 1, "sqlite"), ([first, again, move, resume], 0, "sqlite"),
            ([first, move], 0, "sqlite"),  # nobody looked at the file
            ([first, file, again, move], 0, "sqlite"),  # the second look replaces the first
            ([first, again, move, "specpulse-back-r1"], 0, "sqlite"), ([first, again, move, "specpulse-move-r2"], 0, "sqlite"),
            ([first, again, move, compare], 0, "postgresql"), ([move, compare, "specpulse-back-r1"], 1, "postgresql"),
            ([first, resume], 1, "postgresql"), ([move, "specpulse-tidy-r1"], 1, "postgresql"), ([], 0, "postgresql"),
        ):  # fmt: skip
            self.assertTrue(step_problems(names, replicas, backend), names)

    def test_the_copy_off_the_volume(self):
        """No move without it; of this volume alone; nothing but its own 30 days ends it."""
        def one(change=lambda doc: None, name="specpulse-before-postgresql-m1"):
            doc = {"apiVersion": "velero.io/v1", "kind": "Backup", "spec": copy.deepcopy(VOLUME_BACKUP),
                   "metadata": {"name": name, "namespace": "velero",
                                "annotations": {"kustomize.toolkit.fluxcd.io/prune": "disabled"}}}  # fmt: skip
            change(doc)
            return [doc]

        first, move, compare = "specpulse-preflight-r1", "specpulse-move-r1", "specpulse-compare-r1"
        file = "specpulse-source-r2"
        before, during = ([first, file], 1, "sqlite", set()), ([first, file, move], 0, "sqlite", {"m1"})
        after = ([first, file, move, compare], 1, "postgresql", {"m1"})
        trial, again = one(name="specpulse-before-postgresql-m1-trial"), one(name="specpulse-before-postgresql-m1-r2")
        for backups, *rest in (
            ([], *before), (trial, *before), (one(), *before), (one(), *during), (again, *during), (one(), *after),
            (one(), [first], 0, "sqlite", set()), ([], ["specpulse-tidy-r1"], 1, "postgresql", {"m1"}),
            ([], [first, "specpulse-back-r1"], 0, "sqlite", {"m1"}),
            (one(), [], 1, "postgresql", {"m1"}), ([], [], 1, "postgresql", {"m1"}),  # no Job is listed: after a pin
        ):  # fmt: skip
            self.assertEqual(copy_problems(backups, *rest), [])
        for backups, *rest in (
            ([], *during), ([], *after), (trial, *during), (one(), [move], 0, "sqlite", {"m2"}), (one() + again, *during),
            (one(), ["specpulse-tidy-r1"], 1, "postgresql", {"m1"}), (one(), ["specpulse-back-r1"], 0, "sqlite", {"m1"}),
            (one(), [first, compare], 1, "postgresql", {"m1"}),  # a backup of a site that has moved, beside a Job
            (trial, [], 1, "postgresql", {"m1"}), (one(), [], 1, "postgresql", {"m2"}),
            (one(), [], 1, "postgresql", set()), (one() + again, [], 1, "postgresql", {"m1"}),
            (one(lambda doc: doc["spec"].update(includedNamespaces=["*"])), *during),
            (one(lambda doc: doc["spec"].pop("labelSelector")), *during),
            (one(lambda doc: doc["spec"].pop("resourcePolicy")), *during),
            (one(lambda doc: doc["spec"].update(ttl="168h0m0s")), *during),
            (one(lambda doc: doc["spec"].update(snapshotVolumes=True)), *during),
            (one(lambda doc: doc["metadata"].update(namespace="specpulse")), *during),
            (one(name="velero-daily-20260101"), *during),
            (one(lambda doc: doc["metadata"].update(labels={"velero.io/schedule-name": "velero-daily"})), *during),
            (one(lambda doc: doc["metadata"].pop("annotations")), *during),
        ):  # fmt: skip
            self.assertTrue(copy_problems(backups, *rest), (backups, rest))
        # And the room on the volume, which the first preflight cannot see: it has no volume.
        # The operator reads both phases before the move; nothing here has the right to.
        text = (REPO / "docs/runbooks/specpulse-postgresql-cutover.md").read_text(encoding="utf-8")
        for needed in ("get backups.velero.io specpulse-before-postgresql-m1", "get podvolumebackups.velero.io",
                       "velero.io/backup-name=specpulse-before-postgresql-m1", "kubelet_volume_stats_available_bytes{", "| no such copy | nothing: no MOVE |"):  # fmt: skip
            self.assertIn(needed, text)
        self.assertEqual(len(re.findall(r"`COPY_MAX_AGE` is [0-9]+ hours?", text)), 1, "how old the copy may be, in one place")

    def test_the_backup_finds_the_site_and_its_one_volume(self):
        found = [doc for doc in objects(SITE) if doc["kind"] in ("Deployment", "StatefulSet", "DaemonSet")
                 and SITE_LABELS.items() <= doc["spec"]["template"]["metadata"]["labels"].items()]  # fmt: skip
        [site] = found
        self.assertEqual([volume["persistentVolumeClaim"] for volume in pod(site)["volumes"] if "persistentVolumeClaim" in volume],
                         [{"claimName": "specpulse-data"}])  # fmt: skip
        noted = site["spec"]["template"]["metadata"].get("annotations", {})
        self.assertFalse([name for name in noted if name.startswith("backup.velero.io/")], "a volume is taken out")
        if "sqlite" in self.backend():  # the checked copy inside it is made by this pod's own hook
            self.assertIn("/opt/specpulse/scripts/backup.sh", noted["pre.hook.backup.velero.io/command"])
        else:  # nobody copies a file that is gone, or fills the volume beside the copies that are kept
            self.assertFalse([name for name in noted if "hook.backup.velero.io" in name])
            self.assertNotIn("backup.sh", json.dumps(pod(site)))
        policy = load(REPO / "kubernetes/apps/backup/velero/volume-policy.yaml")
        [rules] = [yaml.safe_load(doc["data"]["volume-policy.yaml"])["volumePolicies"] for doc in policy
                   if doc["metadata"]["name"] == "velero-volume-policy"]  # fmt: skip
        self.assertIn({"conditions": {"volumeTypes": ["emptyDir"]}, "action": {"type": "skip"}}, rules)

    def backend(self):
        return "postgresql" if "postgresql://" in (SITE / "manifests.yaml").read_text(encoding="utf-8") else "sqlite"

    def test_the_rehearsal_is_recorded(self):
        """TIDY cannot be merged before the restore rehearsal is on the issue: it names the comment and the figures."""
        for name, job in jobs().items():
            env = {entry["name"]: entry["value"] for entry in pod(job)["containers"][0]["env"]}
            if "REHEARSAL" in env:
                self.assertRegex(env["REHEARSAL"], REHEARSED.pattern + r"\Z", f"{name}: no record of a restore rehearsal yet")

    def test_the_runbook_names_the_database_that_the_site_uses(self):
        """Work, MCP, users and the token: on the file they would answer well and change nothing of the site."""
        text = (REPO / "docs/runbooks/specpulse.md").read_text(encoding="utf-8")
        flat = re.sub(r"\\?\n +", " ", text)
        found = re.findall(r"specpulse (?:work status|work resume|mcp allow-all|user add|secret set) [^`\n]*?--db '?([^ '`]+)", flat)
        self.assertGreaterEqual(len(found), 5, found)
        site = (SITE / "manifests.yaml").read_text(encoding="utf-8")
        if "postgresql://" in site:
            [used] = set(re.findall(r"value: (postgresql://specpulse-pg-rw\S+user=specpulse_app)",
                                    (SITE / "kustomization.yaml").read_text(encoding="utf-8")))  # fmt: skip
            self.assertEqual({one for one in found if one != "PATH"}, {used})
        else:
            self.assertNotIn("postgresql", " ".join(found))

    def test_no_job_drops_a_database(self):
        """That is the owner's act, by a later pull request of its own. `drop` empties one that was never verified."""
        for name in ("move.sh", "checks.py"):
            self.assertNotRegex((MOVE / name).read_text(encoding="utf-8"), r"(?i)drop\s+(database|schema|role)|dropdb")
        text = (REPO / "docs/runbooks/specpulse-postgresql-cutover.md").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?i)drop\s+database|dropdb|create job|kubectl[^\n]* exec|\bk exec")

    def test_the_lines_that_the_runbook_quotes_for_a_second_run_are_the_scripts(self):
        """An operator greps a Job's log for them: each stands on one line of the pin's entry, as the script has it."""
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        text = (REPO / "docs/runbooks/specpulse.md").read_text(encoding="utf-8")
        for line in (
            "the target is not empty",
            "$LIVE is missing",
            'the move $MOVE_ID has ended already with: $(cat "$D/move.ok"). Nothing was changed',
            "the target is $STATE already: this step is not run again",
            "work goes on already: a resume has ended here before. Nothing was changed",
            "work was stopped by somebody after a resume, not by the move. Nothing was changed: it is theirs to resume",
        ):
            self.assertIn(line, script)
            self.assertIn(f"`{line}`", text)


class LiveChecks(unittest.TestCase):
    """What could not be tried before the move is checked live, by reads alone: the runbook's section "Live checks"."""

    def setUp(self):
        self.whole = (REPO / "docs/runbooks/specpulse-postgresql-cutover.md").read_text(encoding="utf-8")
        self.section = re.search(r"^## Live checks\b.*?(?=^## )", self.whole, re.S | re.M).group(0)

    def test_the_move_says_the_seconds_of_each_step_and_the_runbook_reads_those_of_schema(self):
        """The emptying of the tables in `schema` is timed on the cluster by the move itself: its line must be there."""
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        self.assertIn('say "step $1: done seconds=$((SECONDS - began))"', script)
        steps = re.search(r'for one in ([a-z ]+); do step "\$one"; done', script).group(1).split()
        self.assertIn("schema", steps)  # run by `step`, so with its seconds
        self.assertIn("grep -E '^step [a-z]+: done seconds='", self.section)
        self.assertIn("`step schema: done seconds=<n>`", self.section)
        self.assertIn("**`step schema` over 300 s: the move goes on, it is under its limit of 900 s;", self.section)

    def test_the_four_are_there_each_with_who_and_when(self):
        rows = re.findall(r"^\| ([0-9]) \| (.+) \|$", self.section, re.M)
        self.assertEqual([number for number, _ in rows], ["1", "2", "3", "4"])
        for number, rest in rows:
            what, when, good, other = rest.split(" | ")
            self.assertIn("the reviewer", when, number)  # who runs it; the first words of the cell say when
            self.assertIn(f'"Live check {number}"', other, number)  # where the other answers are
            self.assertIn(f"### Live check {number}: ", self.section)
            self.assertIn("**Good:**", self.section.split(f"### Live check {number}: ")[1].split("### ")[0], number)
        for words in ("The reviewer runs them.", "fills its gate lines", "Nobody runs anything by hand that changes the cluster"):
            self.assertIn(words, self.section)
        steps = self.whole.replace(self.section, "").lower()
        for number in "1234":  # each is linked from the step that meets it
            self.assertIn(f"live check {number}", steps)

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
            ("recovery/scratch-database.yaml", 21, "databaseReclaimPolicy: delete"),
            ("recovery/rehearsal-job.yaml", 16, "activeDeadlineSeconds: 5400"),
            ("move-job.yaml", 15, "activeDeadlineSeconds: 6600"),
            ("compare-job.yaml", 16, "activeDeadlineSeconds: 1800"),
            ("resume-job.yaml", 17, "activeDeadlineSeconds: 1800"),
            ("move.sh", 225, "flock -w 120"),
        ):  # fmt: skip
            self.assertIn(f"`kubernetes/apps/specpulse-move/{name}:{line}`", self.section)
            if name != "move.sh":
                self.assertIn(f"`{words}`", self.section, name)
            if (MOVE / name).exists():
                self.assertIn(words, (MOVE / name).read_text(encoding="utf-8").splitlines()[line - 1], name)


class Image(unittest.TestCase):
    def test_the_image_is_set(self):
        """Fails as long as the pin is the placeholder, so that nothing can be merged with it."""
        [pin] = load(IMAGE)[0]["images"]
        self.assertEqual((pin["name"], pin["newName"]), (IMAGE_NAME, "registry.chifor.me/specpulse/specpulse"))
        self.assertRegex(pin["digest"], r"\Asha256:[0-9a-f]{64}\Z", "components/specpulse-image has no real digest yet")

    def test_one_pin_for_the_site_and_the_jobs(self):
        """Nobody else sets the image, so the two are equal by their making; the rendered ones are compared as well."""
        for directory in (SITE, MOVE):
            found = kustomization(directory)
            paths = {(directory / entry).resolve() for entry in found["components"]}
            self.assertEqual(paths, {IMAGE.parent}, directory)
            self.assertNotIn("images", found)
        self.assertNotIn("patches", kustomization(MOVE))  # what the tests read here is what is applied

    def test_no_job_is_listed(self):
        """The image is in every Job's template, and Flux runs a Job again whose template has changed. The move has
        ended, and the pin of application #263 took its finished Jobs out of the list, so that this pin and every
        later one runs none of them again. A pull request that lists a Job again (the tidying, a way back) changes
        this test on purpose, and no pin is merged while its Job is listed: the runbook, "A pin during the move"."""
        self.assertEqual(sorted(jobs()), [], "a pin of the site would run it again")


class Around(unittest.TestCase):
    def test_the_script_is_the_file(self):
        [made] = kustomization(MOVE)["configMapGenerator"]
        self.assertEqual((made["name"], made["namespace"], made["files"]),
                         ("specpulse-move-script", "specpulse", ["move.sh", "checks.py"]))  # fmt: skip
        self.assertNotIn("generatorOptions", kustomization(MOVE))  # the name holds the content's hash

    def test_network(self):
        policies = {doc["metadata"]["name"]: doc["spec"] for doc in objects(MOVE) if doc["kind"] == "NetworkPolicy"}
        self.assertEqual(set(policies), {DATABASE, FILES})
        for name, spec in policies.items():
            self.assertEqual(spec["podSelector"], {"matchLabels": {"app.kubernetes.io/name": name}})
            self.assertEqual((sorted(spec["policyTypes"]), spec["ingress"]), (["Egress", "Ingress"], []))
        self.assertEqual(policies[FILES]["egress"], [])
        dns, server = policies[DATABASE]["egress"]
        self.assertEqual(dns["to"], [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}])
        self.assertEqual({(port["protocol"], port["port"]) for port in dns["ports"]}, {("UDP", 53), ("TCP", 53)})
        self.assertEqual(server, {"to": [{"podSelector": {"matchLabels": {"cnpg.io/cluster": "specpulse-pg"}}}],
                                  "ports": [{"protocol": "TCP", "port": 5432}]})  # fmt: skip

    def test_the_server_admits_the_jobs(self):
        [policy] = [doc for doc in load(SITE / "pg-networkpolicies.yaml") if doc["metadata"]["name"] == "specpulse-pg"]
        rule = policy["spec"]["ingress"][0]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 5432}])
        admitted = [peer["podSelector"]["matchLabels"] for peer in rule["from"]]
        self.assertEqual(all(set(peer) == {"podSelector"} for peer in rule["from"]), True)
        self.assertIn({"app.kubernetes.io/name": DATABASE}, admitted)
        self.assertNotIn({"app.kubernetes.io/name": FILES}, admitted)
        # The labels are those that the server's own operator gives to its pods, under the cluster's name.
        [cluster] = [doc for doc in load(SITE / "pg-cluster.yaml") if doc["kind"] == "Cluster"]
        self.assertEqual(cluster["metadata"]["name"], "specpulse-pg")
        self.assertEqual(cluster["spec"]["bootstrap"]["initdb"]["owner"], ENVIRONMENT["OWNER_ROLE"])
        [role] = cluster["spec"]["managed"]["roles"]
        self.assertEqual((role["name"], role["passwordSecret"]["name"]), (ENVIRONMENT["APPLICATION_ROLE"], APPLICATION[1]))

    def test_flux_applies_them_after_the_site_and_waits_for_none(self):
        unit, *others = load(FLUX)  # the other one is test_specpulse_pg_recovery.py's
        self.assertLessEqual({other["metadata"]["name"] for other in others}, {"specpulse-pg-recovery"})
        self.assertEqual((unit["metadata"]["name"], unit["metadata"]["namespace"]), ("specpulse-move", "flux-system"))
        spec = unit["spec"]
        self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-move")
        # The Jobs come after the site, in every tree but one: the way back BEFORE the switch, which says itself that it
        # is that. There no pod of the site exists and the site is not changed, so there is no order to keep, and the way
        # back to the file may not wait for the health of PostgreSQL and of every other application. After the switch
        # the order stays: the back Job is made only once the site is at 0 replicas, so nothing writes after its count.
        listed = yaml.safe_load((MOVE / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        if unit["metadata"].get("annotations", {}).get("specpulse-move/way-back") == "before-switch":
            self.assertNotIn("dependsOn", spec)
            self.assertIn("back-job.yaml", listed)  # a way back's tree, and no other
            for other in ("move-job.yaml", "compare-job.yaml", "resume-job.yaml", "source-job.yaml"):
                self.assertNotIn(other, listed)
            self.assertEqual(len(others), 0)  # no recovery Jobs beside it
        else:
            self.assertNotIn("annotations", unit["metadata"])
            self.assertEqual(spec["dependsOn"], [{"name": "apps"}])
        self.assertIs(spec["wait"], False)
        self.assertIs(spec["prune"], True)
        self.assertNotIn("healthChecks", spec)
        self.assertNotIn("postBuild", spec)  # it would rewrite the script's variables
        for path in (REPO / "kubernetes/apps/clusters/ai").glob("*.yaml"):
            for doc in load(path):
                if doc["kind"] == "Kustomization":
                    self.assertNotIn({"name": "specpulse-move"}, doc["spec"].get("dependsOn", []), path.name)


_spec = importlib.util.spec_from_file_location("specpulse_move_checks", MOVE / "checks.py")
checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checks)  # only the standard library at the top


class Checks(unittest.TestCase):
    """The judgement of checks.py on facts; the reading of them needs a server and is not here."""

    GOOD = {"version": 170011, "version_text": "17.11", "user": "specpulse_owner", "encoding": "UTF8", "collate": "C",
            "ctype": "C", "owner": "specpulse_owner", "standby": False, "size": 1, "wal": "2GB", "connections": "100",
            "tls": "TLSv1.3", "slots": 0, "receivers": 0, "sessions": 0, "sslmode": "verify-full",
            "roles": ["cnpg_metrics_exporter", "postgres", "specpulse_app", "specpulse_owner", "streaming_replica"]}  # fmt: skip

    def failing(self, alone=True, **changed):
        with mock.patch.dict(os.environ, ENVIRONMENT):
            wanted = checks.roles_wanted()
        return [name for name, passed, _ in checks.judged({**self.GOOD, **changed}, wanted, alone=alone) if not passed]

    def test_the_server(self):
        self.assertEqual(self.failing(), [])
        for changed, name in (
            ({"version": 160004}, "version"), ({"version": 180000}, "version"), ({"tls": None}, "tls"),
            ({"sslmode": "require"}, "tls"), ({"standby": True}, "primary"), ({"collate": "en_US.UTF-8"}, "text"),
            ({"encoding": "SQL_ASCII"}, "text"), ({"owner": "postgres"}, "owner"), ({"slots": 1}, "standbys"),
            ({"receivers": 1}, "standbys"), ({"roles": [*self.GOOD["roles"], "somebody"]}, "roles"),
            ({"roles": self.GOOD["roles"][1:]}, "roles"), ({"sessions": 2}, "sessions"),
        ):  # fmt: skip
            self.assertEqual(self.failing(**changed), [name], changed)
        self.assertEqual(self.failing(alone=False, sessions=2), [])

    def test_the_word_for_the_target(self):
        for asked, word in (
            ((0, False, None, False), "empty"), ((3, False, None, False), "foreign"), ((9, True, "empty", False), "waiting"),
            ((9, True, "loaded", False), "loaded"), ((9, True, "verified", False), "verified"),
            ((9, True, "verified", True), "open"), ((9, True, None, True), "open"), ((9, True, "news", False), "foreign"),
        ):  # fmt: skip
            self.assertEqual(checks.word_of(*asked), word, asked)

    def test_the_rights_of_a_kind(self):
        for kind, connects, enters, passed in (
            ("connect", True, False, True), ("connect", False, False, False), ("connect", True, True, False),
            ("server", False, False, True), ("server", True, False, False), ("monitor", True, False, False),
        ):  # fmt: skip
            self.assertEqual(checks.right(kind, connects, enters), passed, (kind, connects, enters))

    @staticmethod
    def composed_statements():
        """`checks.writes` puts the database's name into one statement with psycopg.sql. The sessions here are mocks, so
        the test needs no psycopg, and the runner of the script tests has none: for this test alone the two names it
        uses are there, quoting as the real ones do, whether the package is installed or not."""
        class Text(str):
            def format(self, *parts):
                return Text(str.format(self, *parts))

        sql = types.ModuleType("psycopg.sql")
        sql.SQL, sql.Identifier = Text, lambda name: Text('"' + name.replace('"', '""') + '"')
        package = types.ModuleType("psycopg")
        package.sql = sql
        return mock.patch.dict(sys.modules, {"psycopg": package, "psycopg.sql": sql})

    def test_a_change_of_the_right_to_write_ends_the_sessions_before_it(self):
        """The site keeps its sessions, and each keeps the setting it began with."""
        def asked(how, looks, after, held="by the change"):
            held = {"allow": "off", "refuse": "on"}[how] if held == "by the change" else held
            changer, fresh = mock.MagicMock(), mock.MagicMock()
            for conn in (changer, fresh):
                conn.__enter__.return_value = conn
            looks = iter(looks)
            changer.execute.side_effect = lambda query, *_: mock.MagicMock(**(
                {"fetchall.return_value": next(looks)} if "pg_terminate" in str(query) else {"fetchone.return_value": ["now"]}))
            fresh.execute.side_effect = lambda query, *_: mock.MagicMock(**{"fetchone.return_value": (
                [[f"default_transaction_read_only={held}"] if held else None]
                if "pg_db_role_setting" in str(query) else [after])})  # fmt: skip
            said = io.StringIO()
            with (mock.patch.dict(os.environ, {**ENVIRONMENT, "PG_DATABASE": "specpulse"}), mock.patch.object(checks, "session", side_effect=[changer, fresh]) as made,
                  mock.patch.object(checks.time, "sleep"), self.composed_statements(), redirect_stdout(said)):  # fmt: skip
                try:
                    checks.writes(how)
                    good = True
                except checks.Failed:
                    good = False
            sent = [str(call.args[0]) for call in changer.execute.call_args_list]
            return good, sent, said.getvalue(), made.call_args_list

        ended = [[(11, True), (12, True)], [(12, True)], [], []]
        for how, after in (("allow", "off"), ("refuse", "on")):
            good, sent, said, made = asked(how, ended, after)
            self.assertTrue(good, said)
            self.assertIn("default_transaction_read_only", sent[0])
            self.assertIn('IN DATABASE "specpulse"', sent[0])
            self.assertEqual(sum("pg_terminate_backend" in one for one in sent), 4)
            self.assertIn("sessions of the application ended: 2", said)
            self.assertEqual({call.args[0] for call in made}, {"specpulse_app"})  # its own right, and nobody else's
            query = next(one for one in sent if "pg_terminate_backend" in one)
            for word in ("datname = current_database()", "usename = current_user", "pid <> pg_backend_pid()", "backend_start <= %s"):
                self.assertIn(word, query)
            self.assertIn(f"SET default_transaction_read_only = {after}", sent[0])  # an entry, each time: never RESET
        self.assertFalse(asked("allow", ended, "on")[0])  # a new session may still not write
        # Refused is both: a new session is read-only, and by the entry that the move made, not by another setting.
        self.assertFalse(asked("refuse", ended, "on", held=None)[0])
        self.assertFalse(asked("refuse", ended, "on", held="off")[0])
        self.assertFalse(asked("allow", iter(lambda: [(11, True)], None), "off")[0])  # one that does not end

    def test_the_right_to_write_given_again_ends_the_sessions_that_an_ended_resume_left(self):
        """A resume that was ended after the role's default was set and before the site's older sessions were ended: the
        next one makes the same change again, which changes nothing that is done, and ends them before work goes on."""
        def run(looks):
            changer, fresh = mock.MagicMock(), mock.MagicMock()
            for conn in (changer, fresh):
                conn.__enter__.return_value = conn
            looks = iter(looks)

            def answer(query, *_):
                if "pg_terminate" not in str(query):
                    return mock.MagicMock(**{"fetchone.return_value": ["now"]})
                found = next(looks)
                if found is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return mock.MagicMock(**{"fetchall.return_value": found})

            changer.execute.side_effect = answer
            fresh.execute.side_effect = lambda query, *_: mock.MagicMock(**{"fetchone.return_value": (
                [["default_transaction_read_only=off"]] if "pg_db_role_setting" in str(query) else ["off"])})  # fmt: skip
            said = io.StringIO()
            with (mock.patch.dict(os.environ, {**ENVIRONMENT, "PG_DATABASE": "specpulse"}),
                  mock.patch.object(checks, "session", side_effect=[changer, fresh]),
                  mock.patch.object(checks.time, "sleep"), self.composed_statements(), redirect_stdout(said)):  # fmt: skip
                try:
                    checks.writes("allow")
                finally:
                    self.sent = [str(call.args[0]) for call in changer.execute.call_args_list]
            return said.getvalue()

        with self.assertRaises(KeyboardInterrupt):
            run([KeyboardInterrupt])  # ended at the first look for the older sessions
        self.assertIn("SET default_transaction_read_only = off", self.sent[0])  # and the role's default was set by then
        said = run([[(11, True), (12, True)], [], []])  # the next resume: the site's two sessions from before
        self.assertIn("SET default_transaction_read_only = off", self.sent[0])
        self.assertIn("sessions of the application ended: 2", said)
        self.assertIn("check writes: ok (the application MAY write", said)
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        again = script.split('say "an earlier resume let the application write', 1)[1].split("end 0", 1)[0]
        self.assertLess(again.index("must checks writes allow"), again.index("must specpulse work resume"))

    def answering(self, answers):
        """A session whose `execute` answers by the first key that the statement holds."""
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.side_effect = lambda query, *_: mock.MagicMock(**{"fetchone.return_value": next(
            (value() if callable(value) else value) for key, value in answers.items() if key in str(query))})  # fmt: skip
        return conn

    def said_by(self, call, conn, *arguments):
        said = io.StringIO()
        with (mock.patch.dict(os.environ, {**ENVIRONMENT, "PG_DATABASE": "specpulse"}), mock.patch.object(checks.time, "sleep"),
              mock.patch.object(checks, "session", return_value=conn) as made, redirect_stdout(said)):  # fmt: skip
            try:
                call(*arguments)
            except checks.Failed as error:
                return f"FAILED: {error}", said.getvalue(), made
        return "ok", said.getvalue(), made

    def test_the_stop_of_the_move_is_told_from_a_later_one(self):
        for status, by, word in (({"stopped": True, "reason": "move to PostgreSQL"}, "move to PostgreSQL", "yes"),
                                 ({"stopped": True, "reason": "a release"}, "move to PostgreSQL", "no"),
                                 ({"stopped": True}, "move to PostgreSQL", "no"), ({"stopped": True, "reason": "x"}, None, "yes"),
                                 ({"stopped": False, "reason": "move to PostgreSQL"}, "move to PostgreSQL", "no")):  # fmt: skip
            said = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(status))), redirect_stdout(said):
                checks.stopped(by)
            self.assertEqual(said.getvalue(), word + "\n", status)
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        self.assertIn('work stop --db "$LIVE" --reason "$STOP_REASON"', script)  # the same words, from one place
        self.assertIn('checks stopped --by "$STOP_REASON"', script)

    def test_only_a_resume_is_seen_as_having_let_the_application_in(self):
        """The role's default is `off` only after this script's resume: no entry, or `on`, is not that."""
        for entries, word in (([["default_transaction_read_only=off"]], "yes"), ([["default_transaction_read_only=on"]], "no"),
                              ([["statement_timeout=5", "default_transaction_read_only=off"]], "yes"),
                              ([["statement_timeout=5"]], "no"), ([None], "no"), (None, "no")):  # fmt: skip
            result, said, made = self.said_by(checks.let_in, self.answering({"pg_db_role_setting": entries}))
            self.assertEqual((result, said), ("ok", word + "\n"), entries)
            self.assertEqual(made.call_args.args[0], "specpulse_app")
            self.assertEqual(made.call_args.kwargs, {"own": True})  # as the application itself is, and read-only

    def test_what_was_written_is_never_0_where_the_record_is_missing(self):
        """`written` is asked where the database may have been opened. No table of the product, or no record of the
        opening: the count is not known, and the script makes `unknown` of that."""
        for answers, wanted in (
            ({"to_regclass": [False]}, "FAILED: the database has no record of the product: what was written is not known"),
            ({"to_regclass": [True], "sp.state": [True, None]}, "FAILED: the record of the opening is gone: the count is not known"),
            ({"to_regclass": [True], "sp.state": [True, 7]}, "ok"),
            ({"to_regclass": [True], "sp.state": [False, None]}, "ok"),
        ):  # fmt: skip
            result, said, _ = self.said_by(checks.written, self.answering(answers))
            self.assertEqual(result, wanted)
            self.assertEqual(said, {"ok": f"{answers.get('sp.state', [0, 0])[1] if answers.get('sp.state', [0])[0] else 0}\n"}.get(result, ""))
        script = (MOVE / "move.sh").read_text(encoding="utf-8")
        self.assertIn('case "$code:$WRITTEN" in 0:*[!0-9]* | 0: | [!0]*) WRITTEN=unknown ;; esac', script)

    def test_the_comparison_waits_for_the_sites_server_and_no_longer_than_it_is_told(self):
        """A session of the site's server: of the application's role, not this Job's, ten seconds old. Seen at once, seen
        at a later look, or never within the wait."""
        looks = iter([[0], [0], [2]])
        result, said, _ = self.said_by(checks.site, self.answering({"pg_stat_activity": lambda: next(looks)}), 300)
        self.assertEqual(result, "ok")
        self.assertIn("check site: ok (its server holds 2 sessions", said)
        clock = iter(range(0, 10_000, 5))
        with mock.patch.object(checks.time, "monotonic", side_effect=lambda: next(clock)):
            conn = self.answering({"pg_stat_activity": [0]})
            result, said, _ = self.said_by(checks.site, conn, 60)
        self.assertTrue(result.startswith("FAILED: the site's server has not signed in"), result)
        self.assertIn("check site: FAILED (no session of the site's server in 60 s)", said)
        self.assertLessEqual(conn.execute.call_count, 14)  # it gives up
        [query] = {str(call.args[0]) for call in conn.execute.call_args_list}
        for word in ("usename = current_user", "pid <> pg_backend_pid()", "application_name = 'specpulse'",
                     "interval '10 seconds'", "datname = current_database()"):  # fmt: skip
            self.assertIn(word, query)

    def test_only_a_target_that_was_never_verified_is_emptied(self):
        for found, dropped in (("waiting", True), ("loaded", True), ("verified", False), ("open", False),
                               ("foreign", False), ("empty", False)):  # fmt: skip
            conn, facts = mock.MagicMock(), {"owner": "specpulse_owner", "user": "specpulse_owner", "sessions": 0}
            conn.__enter__.return_value = conn
            conn.transaction.return_value.__exit__.return_value = False
            with (mock.patch.dict(os.environ, ENVIRONMENT), mock.patch.object(checks, "session", return_value=conn),
                  mock.patch.object(checks, "facts_of", return_value=facts),
                  mock.patch.object(checks, "read_state", side_effect=[found, "empty"]),
                  redirect_stdout(io.StringIO())):  # fmt: skip
                if dropped:
                    checks.drop()
                else:
                    self.assertRaises(checks.Failed, checks.drop)
            sent = [call.args[0] for call in conn.execute.call_args_list]
            self.assertEqual("DROP OWNED BY CURRENT_USER CASCADE" in sent, dropped, found)

    def test_a_page_is_compared_by_its_data(self):
        def line(value, status=200):
            return checks.page_line("runs", status, json.dumps(value).encode())

        one = {"rows": [{"id": 1}, {"id": 2}], "next": "a-signed-place", "deep": [{"servedAt": "now"}]}
        same = {"deep": [{"servedAt": "later"}], "next": "another", "rows": [{"id": 1}, {"id": 2}]}
        self.assertEqual(line(one), line(same))
        for other in ({**one, "rows": one["rows"][::-1]}, {**one, "rows": [{"id": 1}]}, {**one, "next": None}):
            self.assertNotEqual(line(one), line(other))
        self.assertNotEqual(line(one), line(one, 404))
        self.assertNotIn("signed", line(one))

    def test_the_pages_are_those_of_the_menu(self):
        """What the owner reads: every page of the site's menu that shows data, and Iterations in both of its views."""
        self.assertEqual(dict(checks.PAGES), {
            "dashboard": "dashboard", "changes": "changes", "iterations": "iterations",
            "iterations-all": "iterations?show=all", "validation": "validation", "quality": "quality",
            "contributors": "contributors", "runs": "runs"})  # fmt: skip
        self.assertEqual(len(dict(checks.PAGES)), len(checks.PAGES))
        self.assertLessEqual(set(checks.MUST_SHOW), set(dict(checks.PAGES)))
        for name, address in checks.PAGES:  # a line of the log is `name status digest bytes=n`: no blank in a name
            self.assertRegex(name, r"\A[a-z-]+\Z")
            self.assertRegex(address, r"\A[a-z]+(\?[a-z]+=[a-z]+)?\Z")

    def test_the_filters(self):
        data = b"a row\nanother\n"
        with mock.patch.object(checks.sys, "stdin", mock.Mock(buffer=io.BytesIO(data))), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(checks.main(["digest"]), 0)
        self.assertEqual(out.getvalue(), f"{hashlib.sha256(data).hexdigest()} bytes=14 lines=2\n")
        for said, code, told in (('{"stopped": true}', 0, "yes\n"), ('{"stopped": false}', 0, "no\n"),
                                 ('{"stopped": null}', 1, ""), ("", 1, ""), ('{"other": 1}', 1, "")):  # fmt: skip
            with (mock.patch.object(checks.sys, "stdin", io.StringIO(said)), redirect_stdout(io.StringIO()) as out,
                  mock.patch.object(checks.sys, "stderr", io.StringIO())):  # fmt: skip
                self.assertEqual((checks.main(["stopped"]), out.getvalue()), (code, told), said)


class Source(unittest.TestCase):
    """What the look at the file refuses, before anything is stopped: one test for each refusal. The script's order and
    its last line are in test-specpulse-move.sh; the read-only volume and the product's own answer need the image."""

    REST = {"stopped": False, "lease": None, "running_runs": [], "run_requests": [], "schedule_fires": [],
            "validation_requests": [], "quality_jobs": {"queued": 0, "running": 0}, "blockers": [], "triggers_intact": True}  # fmt: skip

    def said(self, *argv):
        with redirect_stdout(io.StringIO()) as out, mock.patch.object(checks.sys, "stderr", io.StringIO()) as errors:
            code = checks.main(list(argv))
        return code, out.getvalue() + errors.getvalue()

    def idle(self, **changed):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "status.json")
            path.write_text(json.dumps({**self.REST, **changed}), encoding="utf-8")
            return self.said("idle", str(path))

    def test_a_file_at_rest_passes_whether_work_is_stopped_or_goes_on(self):
        for changed in ({}, {"stopped": True}, {"quality_jobs": {"queued": 3, "running": 1}}):  # as the product's `drained`
            code, text = self.idle(**changed)
            self.assertEqual(code, 0, text)
        self.assertIn("quality jobs that wait: 4", self.idle(quality_jobs={"queued": 3, "running": 1})[1])

    def test_a_held_lease_is_refused(self):
        for stale in (False, True):  # a stale one is still a row that the move's own stop would have to end
            code, text = self.idle(lease={"owner": "host:1", "run_id": 7, "age_s": 500, "stale": stale})
            self.assertEqual(code, 1)
            self.assertIn("the lease is held", text)
            self.assertNotIn("host:1", text)  # kinds and counts, and no value

    def test_a_running_analysis_is_refused(self):
        code, text = self.idle(running_runs=[{"id": 7, "trigger": "schedule", "started_at": "2026-12-27T04:00:00"}])
        self.assertEqual((code, "running analyses: 1" in text), (1, True), text)

    def test_what_waits_or_has_begun_is_refused(self):
        for name, what in (("run_requests", "analysis requests"), ("schedule_fires", "occurrences of the schedule"),
                           ("validation_requests", "validation requests")):  # fmt: skip
            for state in ("pending", "started"):
                code, text = self.idle(**{name: [{"id": 1, "fire_at": "x", "state": state, "run_id": None}]})
                self.assertEqual((code, f"{what} that wait or have begun: 1" in text), (1, True), text)

    def test_an_unfinished_backfill_is_refused(self):
        for kind, word in (("running", "still running"), ("stranded", "no live lease"), ("failed", "did not succeed")):
            code, text = self.idle(blockers=[{"kind": kind, "run": 3, "waits": kind == "running", "message": "a text"}])
            self.assertEqual((code, word in text), (1, True), text)
            self.assertNotIn("a text", text)

    def test_broken_triggers_and_an_answer_of_another_form_are_refused(self):
        for changed in ({"triggers_intact": False}, {"blockers": [{"kind": "triggers", "run": None, "waits": False}]},
                        {"blockers": [{"kind": "new", "run": None, "waits": False}]}, {"stopped": None}):  # fmt: skip
            self.assertEqual(self.idle(**changed)[0], 1, changed)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "status.json")
            for text in ("", "{}", '{"stopped": false}', "not json"):  # an older product, or no answer at all
                path.write_text(text, encoding="utf-8")
                self.assertEqual(self.said("idle", str(path))[0], 1, text)

    def weekly(self, at, schedule="0 3 * * 0", before=60, after=180):
        return self.said("weekly", "--schedule", schedule, "--before", str(before), "--after", str(after), "--now", at)[0]

    def test_near_the_weekly_backup_is_refused(self):
        sunday = datetime(2026, 12, 27, 3, 0, tzinfo=UTC)
        self.assertEqual(sunday.weekday(), 6)
        week = timedelta(days=7)
        for moved, last in ((timedelta(0), sunday), (timedelta(seconds=-1), sunday - week), (timedelta(days=6), sunday),
                            (week, sunday + week), (timedelta(hours=-3), sunday - week)):  # fmt: skip
            self.assertEqual(checks.occurrences("0 3 * * 0", sunday + moved), (last, last + week), moved)
        self.assertEqual(checks.occurrences("0 3 * * 7", sunday), (sunday, sunday + week))  # cron's other Sunday
        self.assertEqual(checks.occurrences("30 1 * * *", sunday), (sunday.replace(hour=1, minute=30), sunday + timedelta(hours=22, minutes=30)))  # fmt: skip
        self.assertEqual(checks.occurrences("0 3 * * 3", sunday)[0], datetime(2026, 12, 23, 3, 0, tzinfo=UTC))
        for at, code in (("2026-12-27T01:59:59+00:00", 0), ("2026-12-27T02:00:00+00:00", 1), ("2026-12-27T03:00:00+00:00", 1),
                         ("2026-12-27T04:00:00+00:00", 1), ("2026-12-27T05:59:59+00:00", 1), ("2026-12-27T06:00:00+00:00", 0),
                         ("2026-12-27T10:00:00+00:00", 0), ("2026-12-27T07:59:00+02:00", 1), ("2026-12-23T03:00:00+00:00", 0),
                         ("2027-01-03T02:30:00+00:00", 1)):  # fmt: skip
            self.assertEqual(self.weekly(at), code, at)
        self.assertEqual(self.weekly("2026-12-27T06:00:00+00:00", after=181), 1)
        self.assertEqual(self.weekly("2026-12-27T01:59:00+00:00", before=61), 1)
        self.assertEqual(self.weekly("2026-12-27T05:15:00+00:00", after=120), 0)

    def test_a_schedule_of_another_form_is_refused(self):
        for schedule in ("", "0 3 * * SUN", "*/5 3 * * 0", "0 3 1 * *", "0 3 * * 0,3", "0 24 * * 0", "60 3 * * 0", "@weekly"):
            self.assertEqual(self.weekly("2026-12-23T12:00:00+00:00", schedule=schedule), 1, schedule)

    NOW = "2026-12-27T05:40:00+00:00"

    def copies(self, directory, *names):
        made = pathlib.Path(directory, "backups")
        made.mkdir(exist_ok=True)
        for name in names:
            (made / name).write_bytes(name.encode())
        return made

    def point(self, made, *more, age=93600):
        return self.said("restore-point", str(made), "--max-age", str(age), "--now", self.NOW, *more)

    def test_the_newest_copy_and_its_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            newest = "specpulse-20261227T051502Z.db"
            made = self.copies(directory, "specpulse-20261226T020003Z.db", newest, "specpulse-20261225T020001Z.db",
                               "specpulse-unreadable-20261227T053000Z.db", "by-hand.db", ".specpulse-old", ".lock")  # fmt: skip
            (made / "specpulse-20261227T053500Z.db").symlink_to(made / "by-hand.db")  # never followed
            (made / "specpulse-20261227T053600Z.db").mkdir()
            code, text = self.point(made)
            self.assertEqual(code, 0, text)
            self.assertEqual(text.splitlines()[-1], f"RESTORE_POINT restore_point={newest} "
                             f"sha256={hashlib.sha256(newest.encode()).hexdigest()} bytes={len(newest)}")  # fmt: skip
            self.assertIn("the newest of 3 copies, 1498 s old", text)

    def test_no_copy_and_no_directory_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.point(pathlib.Path(directory, "backups"))[0], 1)
            made = self.copies(directory, "by-hand.db", "specpulse-2026.db")
            code, text = self.point(made)
            self.assertEqual((code, "no copy" in text), (1, True), text)

    def test_a_copy_that_is_too_old_is_refused_and_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            made = self.copies(directory, "specpulse-20261226T033959Z.db")  # 26 hours and one second
            with mock.patch.object(checks.hashlib, "sha256", side_effect=AssertionError("it was read")):
                code, text = self.point(made)
            self.assertEqual((code, "RESTORE_POINT" in text, "93601 s old" in text), (1, False, True), text)
            self.assertEqual(self.point(made, age=93601)[0], 0)

    def waited(self, directory, happen, wait=60):
        """`await_hook` with a clock that this test moves: `happen` is called at each of its sleeps, with their number."""
        made, ticks = pathlib.Path(directory, "backups"), []

        def sleep(seconds):
            ticks.append(seconds)
            happen(made, len(ticks))

        began = checks.moment(self.NOW)
        with redirect_stdout(io.StringIO()) as out:
            try:
                checks.await_hook(made, began, wait, clock=lambda: 2 * len(ticks), sleep=sleep)
                ended = "went on"
            except checks.Failed as error:
                ended = str(error)
        return ended, len(ticks), out.getvalue()

    def test_in_the_window_it_waits_for_the_copy_of_the_backups_hook(self):
        part, new = ".specpulse-new.Ab12Cd34", "specpulse-20261227T054700Z.db"

        def writes_a_copy(made, tick):  # the hook begins at the second look and renames its copy at the fifth
            if tick == 1:
                (made / part).write_bytes(b"half")
            if tick == 4:
                (made / part).rename(made / new)

        def finds_nothing_changed(made, tick):  # its copy was the same as the newest: removed, and none is kept
            if tick == 1:
                (made / part).write_bytes(b"half")
            if tick == 4:
                (made / part).unlink()

        for happen, copies in ((writes_a_copy, 2), (finds_nothing_changed, 1)):
            with tempfile.TemporaryDirectory() as directory:
                self.copies(directory, "specpulse-20261227T020003Z.db")
                ended, ticks, text = self.waited(directory, happen)
                self.assertEqual((ended, ticks), ("went on", 4), text)
                self.assertIn("a backup is at work", text)
                self.assertIn("has ended", text)
                self.assertEqual(len(checks.copies(pathlib.Path(directory, "backups"))), copies)

    def test_a_copy_newer_than_the_run_ends_the_wait_and_an_older_one_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            self.copies(directory, "specpulse-20261227T054000Z.db")  # of this very second: the hook was faster
            self.assertEqual(self.waited(directory, lambda made, tick: None)[:2], ("went on", 0))
        with tempfile.TemporaryDirectory() as directory:
            self.copies(directory, "specpulse-20261227T053959Z.db")
            ended, ticks, _ = self.waited(directory, lambda made, tick: None, wait=20)
            self.assertEqual((ended, ticks), ("no backup was seen at work in 20 s, and no copy is newer than this run", 10))

    def test_a_backup_that_does_not_end_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            made = self.copies(directory, "specpulse-20261227T020003Z.db")
            (made / ".specpulse-new.Ab12Cd34").write_bytes(b"half")
            ended, ticks, _ = self.waited(directory, lambda made, tick: None, wait=20)
            self.assertEqual((ended, ticks), ("no backup was seen to end in 20 s, and no copy is newer than this run", 10))

    def test_the_job_that_looks_at_the_file(self):
        """Beside the site, the volume read-only, no Secret and no network: the contract's row, on the Job as it is."""
        found = [job for name, job in kept().items() if name.split("-")[1] == "source"]
        for job in found:
            self.assertEqual(problems(job), [])
            box = pod(job)["containers"][0]
            self.assertEqual([mount for mount in box["volumeMounts"] if mount["name"] == "data"],
                             [{"name": "data", "mountPath": "/data", "readOnly": True}])  # fmt: skip
            self.assertFalse([volume for volume in pod(job)["volumes"] if "secret" in volume])
            self.assertEqual(job["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"], FILES)

            def broken(change):
                other = copy.deepcopy(job)
                change(other, pod(other)["containers"][0])
                return problems(other)

            for what, change in {
                "a volume that it can write": lambda other, box: box["volumeMounts"][2].pop("readOnly"),
                "the label of the Jobs that reach the server": lambda other, box: other["spec"]["template"]["metadata"][
                    "labels"].update({"app.kubernetes.io/name": DATABASE}),
                "another file": lambda other, box: box["env"][1].update(value="other.db"),
                "a wait that is no number": lambda other, box: box["env"].append({"name": "HOOK_WAIT", "value": "long"}),
                "a schedule of another form": lambda other, box: box["env"].append({"name": "WEEKLY_SCHEDULE", "value": "@weekly"}),
                "a wait longer than its deadline": lambda other, box: box["env"].append(
                    {"name": "HOOK_WAIT", "value": str(other["spec"]["activeDeadlineSeconds"])}),
                "no affinity": lambda other, box: pod(other).pop("affinity"),
                "the knob of the tests' clock": lambda other, box: box["env"].append({"name": "MOVE_NOW", "value": "x"}),
                "other hours of a Sunday than the other look": lambda other, box: next(
                    one for one in box["env"] if one["name"] == "WEEKLY_AFTER").update(value="180"),
                "the script's own hours of a Sunday": lambda other, box: box["env"].remove(
                    next(one for one in box["env"] if one["name"] == "WEEKLY_AFTER")),
            }.items():  # fmt: skip
                with self.subTest(what):
                    self.assertTrue(broken(change), what)
        text = (MOVE / "move.sh").read_text(encoding="utf-8")
        for needed in ("checks weekly", "file_checks", "checks administrator", "at_rest", "newest_copy", '"SOURCE_OK $POINT"'):  # fmt: skip
            self.assertIn(needed, text.split("mode_source() {")[1].split("\n}\n")[0], needed)


class Tls(unittest.TestCase):
    """The preflight names the cause of a refused certificate: the application says only that it has no connection.
    Against a server that answers PostgreSQL's request for TLS and nothing else, with certificates made here."""

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.at = pathlib.Path(temporary.name)
        # Each began long ago: the client refuses one that begins now when the computer's clock is set back by a moment.
        authority = "basicConstraints=critical,CA:TRUE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always"
        by_ca = ("-cert", "ca.crt", "-keyfile", "ca.key")
        for name, extensions, signer in (
                ("ca", authority, ("-selfsign", "-keyfile", "ca.key")),
                ("other", authority, ("-selfsign", "-keyfile", "other.key")),
                ("good", "subjectAltName=DNS:localhost", by_ca), ("elsewhere", "subjectAltName=DNS:db.invalid", by_ca),
                ("old", "subjectAltName=DNS:localhost", (*by_ca, "-enddate", "20200201000000Z"))):  # fmt: skip
            cls.openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj", f"/CN={name}",
                        "-keyout", f"{name}.key", "-out", f"{name}.csr")  # fmt: skip
            (cls.at / f"{name}.d").mkdir()
            (cls.at / f"{name}.txt").touch()
            (cls.at / f"{name}.cnf").write_text(
                f"[ca]\ndefault_ca=d\n[d]\nnew_certs_dir={name}.d\ndatabase={name}.txt\nrand_serial=yes\ndefault_md=sha256\n"
                f"default_days=30\npolicy=p\nx509_extensions=e\n[p]\ncommonName=supplied\n[e]\n{extensions}\n")
            cls.openssl("ca", "-batch", "-config", f"{name}.cnf", *signer, "-startdate", "20200101000000Z",
                        "-in", f"{name}.csr", "-out", f"{name}.crt")  # fmt: skip

    @classmethod
    def openssl(cls, *words):
        subprocess.run(["openssl", *words], cwd=cls.at, check=True, capture_output=True)

    def asked(self, certificate, authorities="ca", answer=b"S"):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if certificate:
            context.load_cert_chain(self.at / f"{certificate}.crt", self.at / f"{certificate}.key")
        with socket.create_server(("localhost", 0)) as server:
            def serve():
                while True:
                    try:
                        peer = server.accept()[0]
                    except OSError:
                        return
                    with contextlib.suppress(OSError), peer:
                        self.assertEqual(peer.recv(8), bytes.fromhex("0000000804d2162f"))
                        peer.sendall(answer)
                        if answer == b"S":
                            with context.wrap_socket(peer, server_side=True) as session:
                                session.recv(1)

            threading.Thread(target=serve, daemon=True).start()
            port = server.getsockname()[1]
            found = checks.tls("localhost", port, str(self.at / f"{authorities}.crt"))
        return found[1], found[2]

    def test_the_cause_is_named(self):
        for certificate, authorities, answer, passed, words in (
            ("good", "ca", b"S", True, "valid to"), ("good", "other", b"S", False, "ANOTHER CA"),
            ("elsewhere", "ca", b"S", False, "ANOTHER HOST NAME"), ("old", "ca", b"S", False, "EXPIRED"),
            (None, "ca", b"N", False, "NO TLS"),
        ):  # fmt: skip
            with self.subTest(certificate=certificate, authorities=authorities):
                found = self.asked(certificate, authorities, answer)
                self.assertEqual(found[0], passed, found)
                self.assertIn(words, found[1])

    def test_no_server(self):
        with socket.create_server(("localhost", 0)) as server:
            port = server.getsockname()[1]
        passed, words = checks.tls("localhost", port, str(self.at / "ca.crt"))[1:]
        self.assertEqual((passed, "no connection" in words), (False, True), words)


if __name__ == "__main__":
    unittest.main()
