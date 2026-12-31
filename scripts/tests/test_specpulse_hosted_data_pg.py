"""Pins the PostgreSQL server for the hosted site's workspace data (kubernetes/apps/specpulse-hosted/data): its roles,
who reaches it, its nightly dump and that nothing waits for it. PyYAML is the runner's system package.
"""
import copy
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_specpulse_hosted_identity as base  # noqa: E402  (module imports: their TestCases are not re-run here)
import test_specpulse_hosted_phase2 as phase2  # noqa: E402

LAYER = phase2.ROOT / "data"
PRIVATE = base.REPO / "kubernetes/apps/apps/specpulse"
SERVER = {"cnpg.io/cluster": "sp-data-pg"}
DUMP = {"app.kubernetes.io/name": "sp-data-pg-dump"}
HOLDER = {"app.kubernetes.io/name": "sp-data-pg-dumps-holder"}
PROMETHEUS = (("app.kubernetes.io/instance", "kube-prometheus-stack-prometheus"), ("app.kubernetes.io/name", "prometheus"))
SERVER_INGRESS = [
    ({"app.kubernetes.io/name": "specpulse-hosted"}, 5432),
    (DUMP, 5432),
    (((("kubernetes.io/metadata.name", "cnpg-system"),), (("app.kubernetes.io/name", "cloudnative-pg"),)), 8000),
    (((("kubernetes.io/metadata.name", "monitoring"),), PROMETHEUS), 9187),
]
RESTORE = "pg-restore-job.yaml"
LEAN = {"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 50, "preference": {
    "matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn", "values": ["talos-cp2"]}]}}]}}
MONITORING = base.REPO / "kubernetes/apps/infrastructure/monitoring"
# What makes the dump READABLE: the file goes from pg_dump to the volume as it is.
READABLE_DUMP = 'pg_dump -Fc -d "$db" -f "$STAGE/$db.dump" < /dev/null'
DECIDE = ("The nightly dump of sp-data-pg takes EVERY database of the owner and writes it UNENCRYPTED, to its volume and to "
          "Velero's bucket. That was decided on 2026-12-25 for ONE workspace, whose data is the private site's own. A "
          "PERSON MUST DECIDE before a second one is added: encrypt the dump, as the identity dump is, or accept it "
          "readable. Do not only change this test. Found: ")
DNS = {(phase2.DNS, ("UDP", 53)), (phase2.DNS, ("TCP", 53))}


def find(objs, kind, name):
    hits = [d for d in objs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)}"
    return hits[0]


def pod_specs(objs):
    for d in objs:
        if d["kind"] in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
            spec = d["spec"]
            yield d["metadata"]["name"], (spec["jobTemplate"]["spec"] if "jobTemplate" in spec else spec)["template"]["spec"]


def ca_key_problems(objs):
    """The operator's Secret `<cluster>-ca` holds the CA's PRIVATE KEY beside its certificate. A pod may name that Secret
    only to mount the one item ca.crt."""
    problems = []
    for name, pod in pod_specs(objs):
        for vol in pod.get("volumes") or []:
            sources = [s["secret"] for s in (vol.get("projected") or {}).get("sources", []) if "secret" in s]
            sources += [dict(vol["secret"], name=vol["secret"]["secretName"])] if "secret" in vol else []
            problems += [f"{name}: volume {vol['name']}" for s in sources if s["name"].endswith("-ca")
                         and [i["key"] for i in s.get("items") or []] != ["ca.crt"]]
        for c in (pod.get("initContainers") or []) + pod["containers"]:
            refs = [(e.get("valueFrom") or {}).get("secretKeyRef") for e in c.get("env") or []]
            refs += [e.get("secretRef") for e in c.get("envFrom") or []]
            problems += [f"{name}: env of {c['name']}" for r in refs if r and r["name"].endswith("-ca")]
    return problems


def one_workspace_problems(objs):
    """More than one workspace on sp-data-pg, as far as Git shows: the databases that the Cluster, a `Database` object or
    a CREATE DATABASE makes, and the pairs `<realm>=<locator>` in the application's SP_PG_TARGETS. A restored copy
    (`workspace_a_r1`) is the same workspace. A target that Git does not show is a problem too: nobody can count it."""
    databases, realms, problems = set(), set(), []
    for d in objs:
        spec = d.get("spec") or {}
        if d["kind"] == "Cluster" and d["metadata"]["name"] == "sp-data-pg":
            databases.add(spec["bootstrap"]["initdb"]["database"])
        elif d["kind"] == "Database" and spec["cluster"]["name"] == "sp-data-pg":
            databases.add(spec["name"])
        if "sp-data-pg" in (text := yaml.safe_dump(d, width=10**6)):
            databases.update(re.findall(r"(?i)\bcreate\s+database\s+\W*(\w+)", text))
    for name, pod in pod_specs(objs):
        for c in (pod.get("initContainers") or []) + pod["containers"]:
            for e in c.get("env") or []:
                if e["name"] == "SP_PG_TARGETS" and not e.get("value"):
                    problems.append(f"{name}: SP_PG_TARGETS is not in Git")
                elif e["name"] == "SP_PG_TARGETS":
                    pairs = [pair.partition("=") for pair in e["value"].split()]
                    realms.update(realm for realm, _, _ in pairs)
                    databases.update(re.sub(r"[?].*", "", target).rpartition("/")[2] for _, _, target in pairs)
    databases = {re.sub(r"_r[0-9]+$", "", name) for name in databases}
    problems += [f"databases {sorted(databases)}"] if len(databases) != 1 else []
    return problems + ([f"{len(realms)} realms"] if len(realms) > 1 else [])


class DataServer(unittest.TestCase):
    def setUp(self):
        self.objs = phase2.layer_objects("data")
        self.all = phase2.all_objects()
        self.job = find(self.objs, "CronJob", "sp-data-pg-dump")["spec"]
        self.dump = self.job["jobTemplate"]["spec"]["template"]
        self.holder = find(self.objs, "Deployment", "sp-data-pg-dumps-holder")["spec"]["template"]
        self.restore = base.load(LAYER / RESTORE)

    # --- the server --------------------------------------------------------------------------------------------
    def test_the_server_is_the_private_site_s_with_its_own_names(self):
        """All of its settings: one instance, the C collation that the application insists on, checksums, sizes."""
        want = copy.deepcopy(find(base.load(PRIVATE / "pg-cluster.yaml"), "Cluster", "specpulse-pg")["spec"])
        want["bootstrap"]["initdb"]["database"] = "workspace_a"
        want["managed"]["roles"][0]["passwordSecret"]["name"] = "sp-data-pg-role-app"
        want["affinity"] = LEAN
        got = find(self.objs, "Cluster", "sp-data-pg")["spec"]
        self.assertEqual(got, want)
        self.assertEqual(got["resources"]["requests"]["memory"], got["resources"]["limits"]["memory"])
        self.assertEqual((got["instances"], got["storage"]), (1, {"size": "40Gi", "storageClass": "qnap-iscsi"}))
        self.assertEqual([got["bootstrap"]["initdb"][k] for k in ("encoding", "localeCollate", "localeCType")],
                         ["UTF8", "C", "C"])

    def test_no_node_is_required_so_a_drain_moves_the_server(self):
        """One instance: tied to a node, it would be down for as long as that node is. Its volume can follow it."""
        def firm(value):
            """Every field, at any depth, that can keep the pod off a node or tie it to one."""
            if isinstance(value, list):
                return [k for v in value for k in firm(v)]
            if not isinstance(value, dict):
                return []
            return [k for k, v in value.items() if k in ("nodeSelector", "tolerations", "podAntiAffinityType")
                    or k.startswith("required")] + firm(list(value.values()))

        affinity = find(self.objs, "Cluster", "sp-data-pg")["spec"]["affinity"]
        self.assertEqual(firm(affinity), [])
        self.assertEqual(affinity, LEAN)

    def test_the_one_application_role_has_no_right_and_a_limit_and_a_password_made_in_the_cluster(self):
        spec = find(self.objs, "Cluster", "sp-data-pg")["spec"]
        self.assertEqual(spec["managed"]["roles"], [{
            "name": "specpulse_app", "ensure": "present", "login": True, "superuser": False, "createdb": False,
            "createrole": False, "replication": False, "bypassrls": False, "connectionLimit": 80,
            "passwordSecret": {"name": "sp-data-pg-role-app"}}])
        self.assertLess(80, int(spec["postgresql"]["parameters"]["max_connections"]))
        self.assertNotIn("secret", spec["bootstrap"]["initdb"])  # the operator makes the owner's password
        secret = find(self.objs, "ExternalSecret", "sp-data-pg-role-app")
        self.assertEqual(secret["spec"]["refreshPolicy"], "CreatedOnce")
        self.assertEqual(secret["spec"]["target"]["name"], "sp-data-pg-role-app")
        self.assertEqual(secret["spec"]["target"]["template"]["data"]["username"], "specpulse_app")
        self.assertEqual(secret["spec"]["dataFrom"][0]["sourceRef"]["generatorRef"]["name"],
                         find(self.objs, "Password", "sp-data-pg-role-app")["metadata"]["name"])
        self.assertEqual([d for d in self.objs if d["kind"] == "Secret"], [])

    def test_no_git_change_deletes_the_data_the_dumps_or_the_password(self):
        for kind, name in (("Cluster", "sp-data-pg"), ("PersistentVolumeClaim", "sp-data-pg-dumps"),
                           ("ExternalSecret", "sp-data-pg-role-app")):
            self.assertEqual(find(self.objs, kind, name)["metadata"]["annotations"][base.PRUNE], "disabled", name)

    def test_no_realm_is_in_git(self):
        for path in LAYER.iterdir():  # the staged restore included
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"sp-[0-9a-f]{32}", path.name)

    def test_the_metrics_are_selected_by_prometheus(self):
        monitor = find(self.objs, "PodMonitor", "sp-data-pg-metrics")  # never the cluster's own name
        self.assertEqual(monitor["metadata"]["labels"]["release"], "kube-prometheus-stack")
        self.assertEqual(monitor["spec"]["selector"]["matchLabels"], SERVER)

    # --- Flux --------------------------------------------------------------------------------------------------
    def test_nothing_waits_for_this_layer(self):
        layers = {}
        for path in base.FLUX.parent.glob("*.yaml"):
            layers.update({d["metadata"]["name"]: d["spec"] for d in base.load(path) if d["kind"] == "Kustomization"
                           and d["apiVersion"].startswith("kustomize.toolkit")})
        spec = layers["specpulse-hosted-data"]
        self.assertEqual([d["name"] for d in spec["dependsOn"]], ["specpulse-hosted-identity", "external-secrets"])
        self.assertEqual([n for n, s in layers.items()
                          if "specpulse-hosted-data" in [d["name"] for d in s.get("dependsOn", [])]], [])
        self.assertEqual(spec["healthCheckExprs"], layers["specpulse-hosted-identity"]["healthCheckExprs"])
        deadline = find(self.objs, "Deployment", "sp-data-pg-dumps-holder")["spec"]["progressDeadlineSeconds"]
        self.assertGreaterEqual(phase2.duration_seconds(spec["timeout"]), deadline + 300)

    # --- network -----------------------------------------------------------------------------------------------
    def server_ingress(self, objs):
        return sorted(map(str, phase2.ingress_summary(base.ingress_grants_to(objs, SERVER))))

    def test_the_server_admits_the_hosted_pod_the_dump_the_operator_and_prometheus_only(self):
        want = sorted(map(str, SERVER_INGRESS))
        self.assertEqual(self.server_ingress(self.all), want)
        web = find(self.all, "Deployment", "specpulse-hosted")["spec"]["template"]["metadata"]["labels"]
        self.assertTrue(base.selects({"matchLabels": SERVER_INGRESS[0][0]}, web))
        extra = {"kind": "NetworkPolicy", "metadata": {"name": "extra"},
                 "spec": {"podSelector": {}, "ingress": [{"ports": [{"protocol": "TCP", "port": 5432}]}]}}
        self.assertNotEqual(self.server_ingress(self.all + [extra]), want)

    def test_the_server_reaches_dns_and_the_kubernetes_api_only(self):
        policy = find(self.objs, "NetworkPolicy", "sp-data-pg")["spec"]
        self.assertEqual(sorted(policy["policyTypes"]), ["Egress", "Ingress"])
        plain = [d for d in self.all if d["kind"] == "NetworkPolicy"]
        self.assertEqual(phase2.egress_summary(plain, SERVER), DNS)
        cilium = [d["spec"] for d in self.all if d["kind"].startswith("Cilium")
                  and base.selects(d["spec"]["endpointSelector"], SERVER)]
        self.assertEqual([r["toEntities"] for s in cilium for r in s["egress"]], [["kube-apiserver"]])

    def test_the_dump_reaches_the_server_only_and_nobody_reaches_the_dump_or_the_holder(self):
        to_server = (("pod", tuple(SERVER.items())), ("TCP", 5432))
        self.assertEqual(self.dump["metadata"]["labels"], DUMP)
        self.assertEqual(phase2.egress_summary(self.all, DUMP), DNS | {to_server})
        self.assertEqual(phase2.egress_summary(self.all, HOLDER), set())
        for labels in (DUMP, HOLDER):
            self.assertEqual(base.ingress_grants_to(self.all, labels), [])

    # --- secrets and pods --------------------------------------------------------------------------------------
    def test_nothing_in_the_namespace_mounts_the_ca_s_private_key(self):
        self.assertEqual(ca_key_problems(self.all + self.restore), [])

        def added(volume=None, **container):
            objs = copy.deepcopy(self.all)
            pod = find(objs, "Deployment", "specpulse-hosted")["spec"]["template"]["spec"]
            pod["volumes"] += [volume] if volume else []
            pod["containers"][0].update(container)
            return ca_key_problems(objs)

        crt, key = ({"key": k, "path": k} for k in ("ca.crt", "ca.key"))

        def secret(*items):
            return {"name": "ca", "secret": dict({"secretName": "sp-data-pg-ca"}, **({"items": list(items)} if items else {}))}

        def projected(*items):
            return {"name": "ca", "projected": {"sources": [{"secret": {"name": "sp-data-pg-ca", "items": list(items)}}]}}

        for good in (secret(crt), projected(crt)):
            self.assertEqual(added(good), [])
        for bad in (secret(), secret(crt, key), projected(key), projected(crt, key), projected()):
            self.assertNotEqual(added(bad), [], bad)
        self.assertNotEqual(added(envFrom=[{"secretRef": {"name": "sp-data-pg-ca"}}]), [])
        self.assertNotEqual(added(env=[{"name": "K", "valueFrom": {
            "secretKeyRef": {"name": "sp-data-pg-ca", "key": "ca.key"}}}]), [])

    def test_the_dump_mounts_its_volume_only_and_signs_in_as_the_owner(self):
        spec = self.dump["spec"]
        box, = spec["containers"]
        self.assertNotIn("initContainers", spec)
        self.assertEqual(spec["volumes"], [{"name": "data-dumps",
                                            "persistentVolumeClaim": {"claimName": "sp-data-pg-dumps"}}])
        self.assertEqual(box["volumeMounts"], [{"name": "data-dumps", "mountPath": "/dumps"}])
        env = {e["name"]: e.get("value") or e["valueFrom"]["secretKeyRef"] for e in box["env"]}
        self.assertEqual(env, {
            "PGHOST": "sp-data-pg-rw.specpulse-hosted.svc.cluster.local", "PGDATABASE": "postgres",
            "PGOPTIONS": "-c default_transaction_read_only=on",
            "PGUSER": {"name": "sp-data-pg-app", "key": "username"},
            "PGPASSWORD": {"name": "sp-data-pg-app", "key": "password"}})
        self.assertEqual(box["image"], find(self.objs, "Cluster", "sp-data-pg")["spec"]["imageName"])

    def test_every_pod_passes_the_namespace_s_restricted_level(self):
        for pod in (self.dump["spec"], self.holder["spec"], self.restore[1]["spec"]["template"]["spec"]):
            self.assertIs(pod["automountServiceAccountToken"], False)
            self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
            self.assertEqual(pod["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
            for c in pod["containers"]:
                self.assertIs(c["securityContext"]["allowPrivilegeEscalation"], False)
                self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])

    # --- the dump ----------------------------------------------------------------------------------------------
    def test_the_dump_is_over_before_the_identity_dump_starts(self):
        self.assertEqual(self.job["schedule"], "0 20 * * *")
        self.assertEqual(self.job["concurrencyPolicy"], "Forbid")
        other = base.IDENTITY.parent.glob("identity*/pg-dump-cronjob.yaml")  # its layer may change
        minute, hour = find([d for p in other for d in base.load(p)], "CronJob",
                            "sp-identity-pg-dump")["spec"]["schedule"].split()[:2]
        latest = self.job["startingDeadlineSeconds"] + self.job["jobTemplate"]["spec"]["activeDeadlineSeconds"]
        self.assertLessEqual(20 * 3600 + latest, int(hour) * 3600 + int(minute) * 60)

    def test_the_script_is_the_private_site_s(self):
        private = find(base.load(PRIVATE / "pg-dump-cronjob.yaml"), "CronJob", "specpulse-pg-dump")
        want = private["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        got = self.dump["spec"]["containers"][0]
        self.assertEqual(got["args"][0], want["args"][0].replace("=== specpulse-pg dump", "=== sp-data-pg dump"))
        self.assertEqual((got["command"], got["resources"]), (want["command"], want["resources"]))

    def test_velero_takes_the_dumps_through_the_holder(self):
        claim = find(self.objs, "PersistentVolumeClaim", "sp-data-pg-dumps")
        self.assertEqual(claim["spec"]["resources"]["requests"]["storage"], "20Gi")
        self.assertEqual(claim["metadata"]["labels"], HOLDER)  # and so not ailab.io/velero-skip
        self.assertEqual(self.holder["metadata"]["labels"], HOLDER)
        spec = base.load(base.VELERO)[-1]["spec"]["values"]["schedules"]["specpulse-identity"]["template"]
        self.assertIn({"matchLabels": HOLDER}, spec["orLabelSelectors"])
        volume, = self.holder["spec"]["volumes"]
        self.assertEqual(volume["persistentVolumeClaim"]["claimName"], "sp-data-pg-dumps")
        self.assertEqual(self.holder["metadata"]["annotations"], {"backup.velero.io/backup-volumes": volume["name"]})
        self.assertIs(self.holder["spec"]["containers"][0]["volumeMounts"][0]["readOnly"], True)
        # VeleroSpecpulseIdentityBackupStale reads volume="dumps" in this namespace: a copy of THIS volume must not
        # count as one of the identity dumps'.
        self.assertNotEqual(volume["name"], "dumps")
        self.assertEqual(self.dump["metadata"]["annotations"],
                         {"backup.velero.io/backup-volumes-excludes": self.dump["spec"]["volumes"][0]["name"]})
        near = self.dump["spec"]["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        self.assertEqual([a["labelSelector"]["matchLabels"] for a in near], [HOLDER])  # the volume is ReadWriteOnce

    # --- one workspace, while the dump is readable --------------------------------------------------------------
    def test_a_second_workspace_needs_a_decision_while_the_dump_is_readable(self):
        script = self.dump["spec"]["containers"][0]["args"][0]
        self.assertIn(READABLE_DUMP, [line.strip() for line in script.splitlines()],
                      "The dump is written in another way now. If it is ENCRYPTED, the limit of one workspace has no reason "
                      "any more: delete this test in the same change, and say so there. If it is still readable, correct "
                      "READABLE_DUMP.")
        self.assertEqual(one_workspace_problems(self.all + self.restore), [], DECIDE)

    def test_that_limit_sees_every_way_to_a_second_workspace(self):
        def database(name, cluster="sp-data-pg"):
            return {"kind": "Database", "metadata": {"name": "x"}, "spec": {"name": name, "cluster": {"name": cluster}}}

        def web(**env):
            objs = copy.deepcopy(self.all)
            box = find(objs, "Deployment", "specpulse-hosted")["spec"]["template"]["spec"]["containers"][0]
            box["env"] = [*(e for e in box["env"] if e["name"] != "SP_PG_TARGETS"), {"name": "SP_PG_TARGETS", **env}]
            return objs

        def pair(realm, name):
            return f"{realm}=postgresql://sp-data-pg-rw.specpulse-hosted.svc:5432/{name}?user=specpulse_app"

        def sql(text):
            return {"kind": "ConfigMap", "metadata": {"name": "x"}, "data": {"sql": text, "host": "sp-data-pg-rw"}}

        for good in (self.all + [database("workspace_a_r2")], self.all + [database("other", "sp-identity-pg")],
                     web(value=pair("one", "workspace_a")), web(value=pair("one", "workspace_a_r1"))):
            self.assertEqual(one_workspace_problems(good), [])
        renamed = copy.deepcopy(self.all)
        find(renamed, "Cluster", "sp-data-pg")["spec"]["bootstrap"]["initdb"]["database"] = "workspace_b"
        for bad in (self.all + [database("workspace_b")], renamed + [database("workspace_a_r1")],
                    self.all + [sql("CREATE DATABASE workspace_b OWNER specpulse_owner")],
                    self.all + [sql('create database "workspace_b"')],
                    web(value=pair("one", "workspace_a") + " " + pair("two", "workspace_b")),
                    web(value=pair("one", "workspace_a") + "\n" + pair("two", "workspace_a")),
                    web(value=pair("one", "workspace_b")), web(valueFrom={"secretKeyRef": {"name": "s", "key": "k"}})):
            self.assertNotEqual(one_workspace_problems(bad), [])

    # --- the restore, which no layer applies -------------------------------------------------------------------
    def test_no_layer_applies_the_restore_before_a_dump_is_chosen(self):
        box = self.restore[1]["spec"]["template"]["spec"]["containers"][0]
        dump = next(e["value"] for e in box["env"] if e["name"] == "DUMP")
        listed = [p for p in base.REPO.glob("kubernetes/**/kustomization.yaml") if RESTORE in p.read_text(encoding="utf-8")
                  and any(str(r).endswith(RESTORE) for r in base.load(p)[0].get("resources") or [])]
        self.assertEqual(listed, [LAYER / "kustomization.yaml"] if dump else [],
                         "A restore's pull request lists the file AND sets DUMP; the one that ends it takes both back.")

    def test_the_restore_may_outlast_the_layer_s_wait_and_the_runbook_says_what_flux_shows(self):
        """`wait: true` takes the listed Job in. A load that is cut at the layer's timeout loses all of it, so the Job
        has longer, and step 3 of the runbook gives both figures. Change one of them, and change that text."""
        layer = next(d["spec"] for d in base.load(base.FLUX) if d["metadata"]["name"] == "specpulse-hosted-data")
        wait, limit = phase2.duration_seconds(layer["timeout"]), self.restore[1]["spec"]["activeDeadlineSeconds"]
        self.assertIs(layer["wait"], True)
        self.assertGreater(limit, wait, "A Job that ends within the layer's wait needs neither the note nor this test.")
        said = " ".join(base.RUNBOOK.read_text(encoding="utf-8").split())
        self.assertIn(f"but for {wait // 60} minutes only, and the Job may run for {limit // 3600} hours. A load that "
                      "takes longer makes `specpulse-hosted-data` not Ready", said)
        self.assertEqual((wait % 60, limit % 3600), (0, 0))  # or the text's whole minutes and hours are not the figures

    def test_the_restore_loads_into_a_new_database_like_the_server_s(self):
        database, job = self.restore
        spec, want = database["spec"], find(self.objs, "Cluster", "sp-data-pg")["spec"]["bootstrap"]["initdb"]
        env = {e["name"]: e.get("value", e.get("valueFrom")) for e in
               job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(spec, {"cluster": {"name": "sp-data-pg"}, "name": env["PGDATABASE"], "template": "template0",
                                "localeProvider": "libc", "databaseReclaimPolicy": "retain",
                                **{k: want[k] for k in ("owner", "encoding", "localeCollate", "localeCType")}})
        self.assertRegex(env["PGDATABASE"], rf"^{want['database']}_r[0-9]+$")
        self.assertRegex(env["FROM"], rf"^{want['database']}(_r[0-9]+)?$")
        self.assertNotEqual(env["PGDATABASE"], env["FROM"])  # never into the one that the dump came from
        number = env["PGDATABASE"].rpartition("_")[2]
        self.assertEqual((database["metadata"]["name"], job["metadata"]["name"]),
                         (f"sp-data-pg-workspace-a-{number}", f"sp-data-pg-restore-{number}"))

    def test_the_restore_reads_the_dumps_and_has_the_dump_s_rights_only(self):
        job = self.restore[1]
        pod, box = job["spec"]["template"]["spec"], job["spec"]["template"]["spec"]["containers"][0]
        dump = self.dump["spec"]
        self.assertEqual(job["metadata"]["namespace"], "specpulse-hosted")
        self.assertEqual(job["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"})
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])  # Flux would make the Job again
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(job["spec"]["template"]["metadata"], self.dump["metadata"])  # its network policy is by label
        self.assertEqual(box["volumeMounts"], [{"name": "data-dumps", "mountPath": "/dumps", "readOnly": True}])
        self.assertNotIn("initContainers", pod)
        for key in ("volumes", "affinity", "securityContext", "restartPolicy", "automountServiceAccountToken"):
            self.assertEqual(pod[key], dump[key], key)
        self.assertEqual([box[k] for k in ("image", "command")], [dump["containers"][0][k] for k in ("image", "command")])
        self.assertEqual(box["securityContext"], {**dump["containers"][0]["securityContext"], "readOnlyRootFilesystem": True})
        want = {e["name"]: e for e in dump["containers"][0]["env"]}
        got = {e["name"]: e for e in box["env"]}
        self.assertEqual([got[k] for k in ("PGHOST", "PGUSER", "PGPASSWORD")],
                         [want[k] for k in ("PGHOST", "PGUSER", "PGPASSWORD")])

    def test_the_restore_gives_the_right_to_connect_which_migrate_never_gives(self):
        """`migrate` gives a database that names its workspace every right but CONNECT, so the restore names every role
        that connects: the application's, and each that `migrate` is told of with the kind `connect`. None of `server`."""
        box = self.restore[1]["spec"]["template"]["spec"]["containers"][0]
        roles = next(e["value"] for e in box["env"] if e["name"] == "CONNECT_ROLES").split()
        self.assertEqual(sorted(set(roles)), sorted(roles))
        managed = find(self.objs, "Cluster", "sp-data-pg")["spec"]["managed"]["roles"]
        self.assertEqual([r["name"] for r in managed], roles[:1])  # the application's role, which the server makes
        owner = find(self.objs, "Cluster", "sp-data-pg")["spec"]["bootstrap"]["initdb"]["owner"]
        self.assertNotIn(owner, roles)  # the owner has every right already
        # Whoever runs `migrate` on this server names the roles with their kinds: the site, once it has switched, and the
        # Jobs of the move while they are there.
        pods = [d["spec"]["template"]["spec"] for d in self.all if d["kind"] == "Deployment"]
        move = base.REPO / "kubernetes/apps/specpulse-hosted-move"
        pods += [base.load(p)[0]["spec"]["template"]["spec"] for p in sorted(move.glob("*-job.yaml"))]
        told = []
        for pod in pods:
            for c in [*pod.get("initContainers", []), *pod["containers"]]:
                args, env = c.get("args") or [], {e["name"]: e.get("value") for e in c.get("env") or []}
                pairs = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--access"]
                if env.get("APPLICATION_ROLE"):
                    pairs += [f"{env['APPLICATION_ROLE']}=application", *(env.get("OTHER_ROLES") or "").split()]
                if pairs:
                    told.append(sorted(p.partition("=")[0] for p in pairs if p.partition("=")[2] != "server"))
        for names in told:
            self.assertEqual(names, sorted(roles))

    # --- alerts ------------------------------------------------------------------------------------------------
    def test_the_alerts_name_this_server_s_objects(self):
        rules = {r["alert"]: r["expr"] for name in ("backup-rules.yaml", "ha-rules.yaml") for d in base.load(MONITORING / name)
                 for g in d["spec"]["groups"] for r in g["rules"] if "alert" in r}
        self.assertIn('pod=~"sp-data-pg-[0-9]+"', rules["SpecpulseDataPostgresPodCountLow"])
        volume = self.holder["metadata"]["annotations"]["backup.velero.io/backup-volumes"]
        model = rules["VeleroSpecpulseIdentityBackupStale"]
        want = model.replace('volume="dumps"', f'volume="{volume}"').replace("sp-identity-pg-dump", "sp-data-pg-dump")
        self.assertEqual(rules["VeleroSpecpulseDataBackupStale"], want)
        # VeleroBackupStale leaves the schedule out, so the dump has its own freshness alerts, the private site's.
        self.assertIn('schedule!~"|velero-specpulse-identity"', rules["VeleroBackupStale"])
        for private, hosted in (("SpecpulsePgDumpStale", "SpecpulseDataPgDumpStale"),
                                ("SpecpulsePgDumpFailed", "SpecpulseDataPgDumpFailed")):
            self.assertEqual(rules[hosted], rules[private].replace('namespace="specpulse"', 'namespace="specpulse-hosted"')
                             .replace("specpulse-pg-dump", "sp-data-pg-dump"), hosted)

    def test_a_restore_from_velero_names_the_one_holder(self):
        """The two holders share a schedule, so a restore without a label would write old dumps into the other's volume."""
        found = [yaml.safe_load(re.sub(r"\$\([^)]*\)|\$\w+", "x", m)) for m in re.findall(
            r"<<YAML\n(.*?)\nYAML", base.RUNBOOK.read_text(encoding="utf-8"), re.S)]
        restores = [d["spec"] for d in found if d["kind"] == "Restore"]
        self.assertTrue(restores)
        for spec in restores:
            self.assertEqual(list(spec["labelSelector"]["matchLabels"]), ["app.kubernetes.io/name"])

    def test_the_offline_backup_s_watch_allows_what_its_preflight_allows(self):
        text = (base.REPO / "scripts/specpulse_backup/cli.py").read_text(encoding="utf-8")
        allowed = re.search(r"allowed = \{.*?\}  # as the preflight saw them", text, re.S).group(0)
        for judge in ("is_idle_dump_pod", "is_data_server_pod", "is_registry_copy_pod"):
            self.assertIn(f"lib.{judge}(p)", allowed)


class DumpScript(unittest.TestCase):
    """The Job's own script, run by bash on a temporary directory. psql, pg_dump and df are stand-ins; the staging, the
    retention and the exit statuses are the real ones."""

    STUBS = {
        "psql": """
            case "$*" in
              *"$FAIL"*) exit 2 ;;
              *"from pg_database"*) echo workspace_a ;;
              *"is not null"*) echo t ;;
              *was_open*) echo "$OPEN" ;;
            esac""",
        "pg_dump": """
            while [ $# -gt 0 ]; do if [ "$1" = -f ]; then echo data > "$2"; fi; shift; done
            [ -z "$BROKEN" ]""",
        "pg_dumpall": "echo roles",
        "pg_restore": "echo entry",
        "df": 'echo header; echo "fs 0 0 9000"',
    }

    def setUp(self):
        self.assertIsNotNone(shutil.which("bash"), "bash is needed to run the Job's script")
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.dumps = self.root / "dumps"
        for path in (self.dumps, self.root / "bin"):
            path.mkdir()
        for name, body in self.STUBS.items():
            stub = self.root / "bin" / name
            stub.write_text("#!/bin/bash\n" + textwrap.dedent(body).strip() + "\n", encoding="utf-8")
            stub.chmod(0o755)
        for n in range(1, 8):
            old = self.dumps / f"2020010{n}T000000Z"
            old.mkdir()
            (old / "COMPLETE").touch()
        job = find(phase2.layer_objects("data"), "CronJob", "sp-data-pg-dump")["spec"]["jobTemplate"]
        script = job["spec"]["template"]["spec"]["containers"][0]["args"][0]
        self.script = re.sub(r"/dumps\b", str(self.dumps), script)

    def run_dump(self, **env):
        env = {"PATH": f"{self.root}/bin:{os.environ['PATH']}", "FAIL": "no such query", "OPEN": "t", "BROKEN": "", **env}
        done = subprocess.run(["bash", "-c", self.script], env=env, text=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, check=False)
        return done.returncode, done.stdout

    def names(self):
        return sorted(p.name for p in self.dumps.iterdir())

    def test_a_good_run_publishes_one_dump_and_keeps_seven(self):
        code, out = self.run_dump()
        self.assertEqual(code, 0, out)
        self.assertIn("DUMP_OK", out)
        names = self.names()
        self.assertEqual(names[0], ".application-data")
        self.assertEqual((len(names), names[1]), (8, "20200102T000000Z"))
        self.assertEqual(sorted(p.name for p in (self.dumps / names[-1]).iterdir()),
                         ["COMPLETE", "SHA256SUMS", "globals.sql", "workspace_a.dump", "workspace_a.toc"])

    def test_the_empty_server_of_today_is_dumped_without_the_mark(self):
        code, out = self.run_dump(OPEN="f")
        self.assertEqual(code, 0, out)
        self.assertNotIn(".application-data", self.names())

    def test_an_empty_server_never_pushes_out_the_dumps_that_hold_data(self):
        (self.dumps / ".application-data").touch()
        before = self.names()
        code, out = self.run_dump(OPEN="f")
        self.assertNotEqual(code, 0)
        self.assertIn("FATAL: no database here holds the application's data", out)
        self.assertEqual(self.names(), before)

    def test_a_failure_publishes_and_removes_nothing(self):
        before = self.names()
        for env in ({"BROKEN": "1"}, {"FAIL": "was_open"}, {"FAIL": "from pg_database"}):
            code, out = self.run_dump(**env)
            self.assertNotEqual(code, 0, env)
            self.assertNotIn("DUMP_OK", out)
            self.assertEqual(self.names(), before, env)


class RestoreScript(unittest.TestCase):
    """The staged Job's own script, on a temporary directory. psql and pg_restore are stand-ins, sha256sum is real."""

    STUBS = {"sleep": "true", "psql": """
        [ -z "$NODB" ] || exit 1
        case " $* " in *" role="*) ;; *) exit 0 ;; esac
        [ ! -e "$ROOT/loaded" ] || { echo "a grant after the load" >> "$ROOT/granted"; exit 0; }
        { cat; printf '%s\\n' "$*"; } >> "$ROOT/granted"
        case " $* " in *" role=$NOROLE "*) echo 'ERROR:  role "secret" does not exist' >&2; exit 3 ;; esac""", "pg_restore": """
        printf '%s\\n' "$*" > "$ROOT/loaded"
        [ -z "$ERROR" ] || { printf '%s\\n' "$ERROR" >&2; exit 1; }"""}

    def setUp(self):
        self.assertIsNotNone(shutil.which("bash"), "bash is needed to run the Job's script")
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "bin").mkdir()
        for name, body in self.STUBS.items():
            stub = self.root / "bin" / name
            stub.write_text("#!/bin/bash\n" + textwrap.dedent(body).strip() + "\n", encoding="utf-8")
            stub.chmod(0o755)
        self.dump = self.root / "dumps/20260131T200000Z"
        self.dump.mkdir(parents=True)
        (self.dump / "workspace_a.dump").write_text("data", encoding="utf-8")
        (self.dump / "SHA256SUMS").write_text(hashlib.sha256(b"data").hexdigest() + "  ./workspace_a.dump\n", encoding="utf-8")
        (self.dump / "COMPLETE").touch()
        box = base.load(LAYER / RESTORE)[1]["spec"]["template"]["spec"]["containers"][0]
        self.script = re.sub(r"/dumps\b", str(self.root / "dumps"), box["args"][0])
        self.env = {e["name"]: e["value"] for e in box["env"] if "value" in e}

    def run_restore(self, **env):
        env = {**self.env, "PATH": f"{self.root}/bin:{os.environ['PATH']}", "ROOT": str(self.root), "NODB": "", "ERROR": "",
               "NOROLE": "", "DUMP": self.dump.name, **env}
        done = subprocess.run(["bash", "-c", self.script], env=env, text=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, check=False)
        return done.returncode, done.stdout

    def refused(self, message, **env):
        code, out = self.run_restore(**env)
        self.assertNotEqual(code, 0, out)
        self.assertIn(message, out)
        self.assertNotIn("LOAD_OK", out)
        return out

    def test_a_good_dump_is_loaded_in_one_transaction_and_never_over_old_data(self):
        code, out = self.run_restore()
        self.assertEqual(code, 0, out)
        self.assertIn("LOAD_OK 20260131T200000Z/workspace_a.dump into workspace_a_r1", out)
        self.assertEqual((self.root / "loaded").read_text(encoding="utf-8").split(), [
            "--no-owner", "--no-privileges", "--single-transaction", "--exit-on-error", "-d", "workspace_a_r1",
            "workspace_a.dump"])  # no --clean

    def test_the_roles_get_the_right_to_connect_from_the_owner_before_the_load(self):
        code, out = self.run_restore()
        self.assertEqual(code, 0, out)
        said = 'GRANT CONNECT ON DATABASE :"db" TO :"role";'
        options = "-X -q -v ON_ERROR_STOP=1 -v db=workspace_a_r1 -v role="
        self.assertEqual((self.root / "granted").read_text(encoding="utf-8").splitlines(), [
            said, options + "specpulse_app", said, options + "cnpg_metrics_exporter"])  # each role alone, none after the load
        self.assertEqual(out.splitlines()[-2:], [
            "CONNECT on workspace_a_r1: specpulse_app cnpg_metrics_exporter",
            "LOAD_OK 20260131T200000Z/workspace_a.dump into workspace_a_r1"])

    def test_a_role_that_cannot_get_the_right_stops_the_restore_before_the_load(self):
        out = self.refused("FATAL: cnpg_metrics_exporter did not get the right to connect to workspace_a_r1, nothing was loaded",
                           NOROLE="cnpg_metrics_exporter")
        self.assertFalse((self.root / "loaded").exists())
        self.assertNotIn("secret", out)  # no line of PostgreSQL's
        self.assertNotIn("CONNECT on", out)

    def test_nothing_is_loaded_without_a_chosen_complete_and_undamaged_dump(self):
        self.refused("FATAL: DUMP must name one dump", DUMP="")  # as the file stands in Git
        self.refused("FATAL: DUMP must name one dump", DUMP="../x")
        self.refused("FATAL: this dump has no file workspace_b.dump", FROM="workspace_b")
        self.refused("FATAL: no database workspace_a_r1", NODB="1")
        (self.dump / "workspace_a.dump").write_text("changed", encoding="utf-8")
        self.refused("FAILED")
        (self.dump / "COMPLETE").unlink()
        self.refused("FATAL: this dump is not complete")
        self.assertFalse((self.root / "loaded").exists())

    def test_the_chosen_file_needs_its_own_line_in_the_checksums(self):
        """sha256sum -c passes a list of other good lines, also of names that hold the chosen one."""
        good = hashlib.sha256(b"data").hexdigest()
        for other in ("workspace_b.dump", "workspace_a.dump.old", "old.workspace_a.dump"):
            (self.dump / other).write_text("data", encoding="utf-8")
            for sums in (f"{good}  ./{other}\n", f"{good}  ./{other}\n{good}  workspace_a.dump\n"):
                (self.dump / "SHA256SUMS").write_text(sums, encoding="utf-8")
                out = self.refused("FATAL: SHA256SUMS does not vouch for workspace_a.dump")
                self.assertIn(f"./{other}: OK", out)  # the list itself is good
        self.assertFalse((self.root / "loaded").exists())
        (self.dump / "SHA256SUMS").write_text(f"{good}  ./workspace_b.dump\n{good}  ./workspace_a.dump\n", encoding="utf-8")
        self.assertEqual(self.run_restore()[0], 0)

    def test_a_failed_load_never_shows_a_line_of_postgresql_s(self):
        said = ('pg_restore: error: could not execute query: ERROR:  relation "t" already exists\n'
                "Command was: CREATE TABLE t (note text);\n"
                "ERROR:  must be owner of table t\n"
                'CONTEXT:  COPY t, line 3, column note: "secret: permission denied to the customer"\n'
                "CONTEXT:  row: secret")
        out = self.refused("FATAL: the restore failed", ERROR=said)
        self.assertEqual(out.splitlines()[2:], [
            'pg_restore: 1 line(s) with "already exists"',
            'pg_restore: 1 line(s) with "permission denied"',
            'pg_restore: 1 line(s) with "must be owner"',
            "FATAL: the restore failed, nothing was loaded"])
        for part in ("secret", "customer", "CONTEXT", "COPY", "column note", "relation", "Command was", "CREATE TABLE",
                     "of table"):
            self.assertNotIn(part, out)


if __name__ == "__main__":
    unittest.main()
