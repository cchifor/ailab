"""Pins the security contract of the hosted SpecPulse identity layer (kubernetes/apps/specpulse-hosted/identity) and of
the nightly dump of its database (identity-dump, a layer of its own).

test_manifest_paths.py proves the path is discovered and builds; it would still pass if this layer admitted the
Google Secret, lost a prune protection, exposed port 9000 or weakened a container's security context.
PyYAML is the runner's system package, as for the other manifest tests.
"""
import copy
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
IDENTITY = REPO / "kubernetes/apps/specpulse-hosted/identity"
DUMP = REPO / "kubernetes/apps/specpulse-hosted/identity-dump"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml"
OPENBAO = REPO / "kubernetes/apps/infrastructure/security/openbao"
RUNBOOK = REPO / "docs/runbooks/specpulse-hosted.md"
VELERO = REPO / "kubernetes/apps/backup/velero/helmrelease.yaml"
PRUNE = "kustomize.toolkit.fluxcd.io/prune"


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def objects(layer=IDENTITY):
    kust = load(layer / "kustomization.yaml")[0]
    out = []
    for res in kust["resources"]:
        out += [(res, d) for d in load(layer / res)]
    return kust["resources"], out


# The identity layer admits only the edge proxy (phase 3), on 8080 (never 9000). The install and app layers add their
# own grants (test_specpulse_hosted_phase2.py checks all layers together). Later phases extend this list in their PRs.
EDGE_PROXY_SOURCE = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "edge"}},
                     "podSelector": {"matchLabels": {"app.kubernetes.io/name": "edge-proxy"}}}
IDENTITY_INGRESS_ALLOWLIST = [{"from": [EDGE_PROXY_SOURCE], "ports": [{"protocol": "TCP", "port": 8080}]}]


def selects(selector, labels):
    """True when a pod/endpoint selector matches `labels`; an empty selector matches everything and
    matchExpressions are treated as matching (the conservative reading for a security check)."""
    selector = selector or {}
    if selector.get("matchExpressions"):
        return True
    return all(labels.get(k) == v for k, v in (selector.get("matchLabels") or {}).items())


def ingress_grants_to(objs, labels):
    """Every ingress grant, in ANY NetworkPolicy or CiliumNetworkPolicy of `objs`, whose selector matches `labels`.
    NetworkPolicy grants are additive, so the named `identity` policy alone proves nothing."""
    grants = []
    for d in objs:
        spec = d.get("spec") or {}
        name = d["metadata"]["name"]
        if d["kind"] == "NetworkPolicy":
            if selects(spec.get("podSelector"), labels):
                grants += [(name, r) for r in spec.get("ingress") or []]
        elif d["kind"] in ("CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"):
            # `specs` (multi-rule form) is a top-level sibling of `spec`, not a child of it.
            for rule_spec in ([d["spec"]] if d.get("spec") else []) + list(d.get("specs") or []):
                if selects(rule_spec.get("endpointSelector"), labels):
                    grants += [(name, r) for r in rule_spec.get("ingress") or []]
                    grants += [(name, r) for r in rule_spec.get("ingressDeny") or []]
    return grants


class IdentityLayer(unittest.TestCase):
    def setUp(self):
        self.resources, self.objs = objects()
        self.dump_objs = objects(DUMP)[1]

    def find(self, kind, name):
        hits = [d for _, d in self.objs + self.dump_objs if d["kind"] == kind and d["metadata"]["name"] == name]
        self.assertEqual(len(hits), 1, f"{kind}/{name}")
        return hits[0]

    def test_membership_has_no_app_or_google_secret(self):
        for res in self.resources:
            self.assertFalse(res.startswith(("app/", "../")), res)
            self.assertNotIn("google", res.lower(), res)
        for _, d in self.objs:
            self.assertNotIn("google", d["metadata"]["name"].lower())

    def test_prune_disabled_on_stored_state(self):
        for kind, name in [("Namespace", "specpulse-hosted"), ("Cluster", "sp-identity-pg"),
                           ("NetworkPolicy", "default-deny"), ("Secret", "specpulse-hosted-install")]:
            ann = self.find(kind, name)["metadata"].get("annotations", {})
            self.assertEqual(ann.get(PRUNE), "disabled", f"{kind}/{name}")

    def test_namespace_is_restricted(self):
        labels = self.find("Namespace", "specpulse-hosted")["metadata"]["labels"]
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(labels[f"pod-security.kubernetes.io/{mode}"], "restricted")

    def test_service_exposes_only_8080(self):
        ports = self.find("Service", "identity")["spec"]["ports"]
        self.assertEqual([p["port"] for p in ports], [8080])

    def test_every_container_is_restricted(self):
        spec = self.find("Deployment", "identity")["spec"]["template"]["spec"]
        self.assertIs(spec["automountServiceAccountToken"], False)
        containers = spec["initContainers"] + spec["containers"]
        self.assertEqual(len(containers), 2)
        for c in containers:
            sc = c["securityContext"]
            self.assertIs(sc["runAsNonRoot"], True, c["name"])
            self.assertIs(sc["allowPrivilegeEscalation"], False, c["name"])
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"], c["name"])
            self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault", c["name"])
            self.assertIn("@sha256:", c["image"], c["name"])

    def test_db_wait_names_user_and_database_and_has_a_deadline(self):
        init = self.find("Deployment", "identity")["spec"]["template"]["spec"]["initContainers"][0]
        script = " ".join(init["command"])
        self.assertIn("-U identity", script)
        self.assertIn("-d identity", script)
        self.assertIn("date +%s", script)

    def identity_labels(self):
        return self.find("Deployment", "identity")["spec"]["template"]["metadata"]["labels"]

    def extra_grants(self, objs):
        return [g[0] for g in ingress_grants_to(objs, self.identity_labels()) if g[1] not in IDENTITY_INGRESS_ALLOWLIST]

    def test_no_policy_in_the_layer_admits_anyone_but_the_edge_proxy_to_identity(self):
        grants = ingress_grants_to([d for _, d in self.objs], self.identity_labels())
        self.assertEqual([g for g in grants if g[1] not in IDENTITY_INGRESS_ALLOWLIST], [])
        self.assertEqual([g[0] for g in grants], ["identity-from-edge"])

    def keycloak_env_problems(self, deployment):
        """What a Keycloak container that ingress reaches must not carry (plan, "Bootstrap retirement"): logs above
        error level (event logs carry sign-in data that the edge's log filters never see), an HTTP access log, or
        the bootstrap admin, by env, envFrom or argument."""
        problems = []
        for c in deployment["spec"]["template"]["spec"]["containers"]:
            env = {e["name"]: e for e in c.get("env") or []}
            if (env.get("KC_LOG_LEVEL") or {}).get("value") != "error":
                problems.append(f"{c['name']}: KC_LOG_LEVEL is not error")
            if (env.get("KC_HTTP_ACCESS_LOG_ENABLED") or {}).get("value") != "false":
                problems.append(f"{c['name']}: KC_HTTP_ACCESS_LOG_ENABLED is not false")
            problems += [f"{c['name']}: {n}" for n in env if n.startswith("KC_BOOTSTRAP")]
            if c.get("envFrom"):
                problems.append(f"{c['name']}: envFrom")
            problems += [f"{c['name']}: argument {a}" for a in (c.get("args") or []) + (c.get("command") or [])
                         if "bootstrap" in str(a).lower()]
            refs = [e["valueFrom"]["secretKeyRef"]["name"] for e in env.values()
                    if "secretKeyRef" in (e.get("valueFrom") or {})]
            problems += [f"{c['name']}: Secret {r}" for r in refs if r != "sp-identity-pg-app"]
        return problems

    def test_keycloak_behind_the_edge_runs_retired_and_quiet(self):
        """Phase 3 admits the edge proxy to 8080 (identity-from-edge), so the bootstrap retirement (#2361) must hold:
        error-level logging, no HTTP access log, and no bootstrap variables or Secret."""
        self.assertIn("identity-from-edge", [g[0] for g in ingress_grants_to([d for _, d in self.objs],
                                                                            self.identity_labels())])
        dep = self.find("Deployment", "identity")
        self.assertEqual(self.keycloak_env_problems(dep), [])
        for mutate in (lambda env: env.append({"name": "KC_BOOTSTRAP_ADMIN_CLIENT_ID", "value": "sp-install"}),
                       lambda env: next(e for e in env if e["name"] == "KC_LOG_LEVEL").update(value="info"),
                       lambda env: env.remove(next(e for e in env if e["name"] == "KC_HTTP_ACCESS_LOG_ENABLED")),
                       lambda env: env.append({"name": "X", "valueFrom": {"secretKeyRef": {"name": "sp-bootstrap",
                                                                                           "key": "secret"}}})):
            changed = copy.deepcopy(dep)
            mutate(changed["spec"]["template"]["spec"]["containers"][0]["env"])
            self.assertNotEqual(self.keycloak_env_problems(changed), [])

    def test_the_edge_grant_needs_the_namespace_the_pod_label_and_port_8080(self):
        objs = [d for _, d in self.objs]
        for mutate in (lambda r: r["from"][0].pop("podSelector"), lambda r: r["from"][0].pop("namespaceSelector"),
                       lambda r: r["ports"][0].update(port=9000), lambda r: r.pop("ports"),
                       lambda r: r["from"][0]["podSelector"]["matchLabels"].update({"app.kubernetes.io/name": "x"})):
            changed = copy.deepcopy(objs)
            pol = next(d for d in changed if d["metadata"]["name"] == "identity-from-edge")
            mutate(pol["spec"]["ingress"][0])
            self.assertEqual(self.extra_grants(changed), ["identity-from-edge"])

    def test_the_ingress_check_catches_an_extra_grant(self):
        """Negative fixture: a second policy (empty selector, or Cilium) that admits 8080 must fail the check."""
        labels = self.identity_labels()
        objs = [d for _, d in self.objs]
        extra_np = {"kind": "NetworkPolicy", "metadata": {"name": "extra"},
                    "spec": {"podSelector": {}, "policyTypes": ["Ingress"],
                             "ingress": [{"ports": [{"port": 8080, "protocol": "TCP"}]}]}}
        extra_cnp = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "extra-cilium"},
                     "spec": {"endpointSelector": {"matchLabels": {"app.kubernetes.io/name": "identity"}},
                              "ingress": [{"fromEntities": ["cluster"]}]}}
        for extra in (extra_np, extra_cnp):
            self.assertEqual(self.extra_grants(objs + [extra]), [extra["metadata"]["name"]], extra["kind"])
        # Multi-rule form: top-level `specs` only, no `spec`.
        extra_specs = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "extra-specs"},
                       "specs": [{"endpointSelector": {"matchLabels": {"app.kubernetes.io/name": "identity"}},
                                  "ingress": [{"fromEntities": ["cluster"]}]}]}
        self.assertEqual(self.extra_grants(objs + [extra_specs]), ["extra-specs"])
        extra_clusterwide = {"kind": "CiliumClusterwideNetworkPolicy", "metadata": {"name": "extra-cw"},
                             "specs": [{"endpointSelector": {}, "ingress": [{"fromEntities": ["world"]}]}]}
        self.assertEqual(self.extra_grants(objs + [extra_clusterwide]), ["extra-cw"])
        # A policy that selects other pods (the CNPG instances) is not an identity grant.
        other = {"kind": "NetworkPolicy", "metadata": {"name": "other"},
                 "spec": {"podSelector": {"matchLabels": {"cnpg.io/cluster": "x"}}, "ingress": [{}]}}
        self.assertEqual(ingress_grants_to(objs + [other], labels), ingress_grants_to(objs, labels))

    def test_identity_ingress_is_empty_and_cnpg_selectors_hold(self):
        ident = self.find("NetworkPolicy", "identity")["spec"]
        self.assertEqual(ident["ingress"], [])
        self.assertEqual(sorted(ident["policyTypes"]), ["Egress", "Ingress"])
        self.assertIn("100.64.0.0/10", str(ident["egress"]))
        pg = self.find("NetworkPolicy", "sp-identity-pg")["spec"]
        self.assertEqual(pg["podSelector"]["matchLabels"], {"cnpg.io/cluster": "sp-identity-pg"})
        ports = sorted(p["port"] for r in pg["ingress"] for p in r["ports"])
        self.assertEqual(ports, [5432, 8000, 9187])
        deny = self.find("NetworkPolicy", "default-deny")["spec"]
        self.assertEqual(deny["podSelector"], {})
        self.assertEqual(sorted(deny["policyTypes"]), ["Egress", "Ingress"])

    def test_the_database_admits_the_dump_and_the_drill_on_5432_only_and_they_reach_openbao(self):
        for job, grant in (("sp-identity-pg-dump", "sp-identity-pg-from-dump"),
                           ("sp-identity-pg-open", "sp-identity-pg-from-open")):
            spec = self.find("CronJob", job)["spec"]["jobTemplate"]["spec"]["template"]
            name = {"app.kubernetes.io/name": job}
            self.assertEqual(spec["metadata"]["labels"], name)
            grant = self.find("NetworkPolicy", grant)["spec"]
            self.assertEqual(grant["podSelector"]["matchLabels"], {"cnpg.io/cluster": "sp-identity-pg"})
            self.assertEqual(grant["ingress"], [{"from": [{"podSelector": {"matchLabels": name}}],
                                                 "ports": [{"protocol": "TCP", "port": 5432}]}])
            self.assertEqual(ingress_grants_to([d for _, d in self.objs + self.dump_objs], name), [])
            egress = self.find("NetworkPolicy", job)["spec"]["egress"]
            self.assertEqual([p["port"] for r in egress for p in r["ports"]], [53, 53, 5432, 8200])
            self.assertEqual(egress[2]["to"][0]["namespaceSelector"]["matchLabels"],
                             {"kubernetes.io/metadata.name": "openbao"})

    def test_velero_takes_the_dumps_volume_of_this_namespace_and_nothing_else(self):
        """The daily and the weekly leave the namespace out; the one schedule that names it selects the dumps' holder by
        label and lists the kinds, so no Secret and no other volume can come with it."""
        schedules = load(VELERO)[-1]["spec"]["values"]["schedules"]
        for name in ("daily", "weekly"):
            self.assertIn("specpulse-hosted", schedules[name]["template"]["excludedNamespaces"], name)
        self.assertEqual([n for n, s in schedules.items() if "specpulse-hosted" in s["template"]["includedNamespaces"]],
                         ["specpulse-identity"])
        spec = schedules["specpulse-identity"]["template"]
        self.assertEqual(spec["includedNamespaces"], ["specpulse-hosted"])
        self.assertEqual(sorted(spec["includedResources"]), ["persistentvolumeclaims", "persistentvolumes", "pods"])
        self.assertIs(spec["defaultVolumesToFsBackup"], True)
        self.assertIs(spec["snapshotVolumes"], False)
        # The second holder is the data server's (test_specpulse_hosted_data_pg.py), the third the one of the registry's
        # encrypted copies (test_specpulse_hosted_registry_copy.py).
        self.assertEqual(spec["orLabelSelectors"], [{"matchLabels": {"app.kubernetes.io/name": name}} for name in
                                                    ("sp-identity-pg-dumps-holder", "sp-data-pg-dumps-holder",
                                                     "sp-registry-copies-holder")])
        self.assertNotIn("labelSelector", spec)  # Velero refuses both together
        want = {"app.kubernetes.io/name": "sp-identity-pg-dumps-holder"}
        claim = self.find("PersistentVolumeClaim", "sp-identity-pg-dumps")["metadata"]
        self.assertEqual(claim["labels"], want)
        self.assertEqual(claim["annotations"][PRUNE], "disabled")
        pod = self.find("Deployment", "sp-identity-pg-dumps-holder")["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"], want)
        self.assertEqual([v["persistentVolumeClaim"]["claimName"] for v in pod["spec"]["volumes"]], [claim["name"]])
        selected = [d["metadata"]["name"] for _, d in self.objs + self.dump_objs if d["kind"] == "Deployment"
                    and selects({"matchLabels": want}, d["spec"]["template"]["metadata"]["labels"])]
        self.assertEqual(selected, ["sp-identity-pg-dumps-holder"])

    def test_the_alert_on_velero_reads_the_volume_s_own_copy(self):
        monitoring = REPO / "kubernetes/apps/infrastructure/monitoring"
        release = next(d for d in load(monitoring / "kube-prometheus-stack.yaml") if d["kind"] == "HelmRelease")
        state = release["spec"]["values"]["kube-state-metrics"]
        self.assertIn({"apiGroups": ["velero.io"], "resources": ["podvolumebackups"], "verbs": ["list", "watch"]},
                      state["rbac"]["extraRules"])
        copy = next(r for r in state["customResourceState"]["config"]["spec"]["resources"]
                    if r["groupVersionKind"]["kind"] == "PodVolumeBackup")
        series = f"{copy['metricNamePrefix']}_{copy['metrics'][0]['name']}"
        rules = {r["alert"]: r["expr"] for d in load(monitoring / "backup-rules.yaml")
                 for g in d["spec"]["groups"] for r in g["rules"] if "alert" in r}
        used = re.findall(r"(velero_\w+)\{([^}]*)\}", rules["VeleroSpecpulseIdentityBackupStale"])
        self.assertEqual({name for name, _ in used}, {series})
        for _, matchers in used:
            self.assertEqual(set(re.findall(r"(\w+)=", matchers)), set(copy["metrics"][0]["labelsFromPath"]))

    def test_the_dump_is_a_layer_of_its_own_that_nothing_waits_for(self):
        layers = {}
        for path in FLUX.parent.glob("*.yaml"):
            layers.update({d["metadata"]["name"]: d["spec"] for d in load(path) if d["kind"] == "Kustomization"
                           and d["apiVersion"].startswith("kustomize.toolkit")})
        spec = layers["specpulse-hosted-identity-dump"]
        self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-hosted/identity-dump")
        self.assertEqual([d["name"] for d in spec["dependsOn"]], ["specpulse-hosted-identity", "external-secrets"])
        self.assertEqual([n for n, s in layers.items()
                          if "specpulse-hosted-identity-dump" in [d["name"] for d in s.get("dependsOn", [])]], [])
        key = [(d["kind"], d["metadata"]["name"]) for _, d in self.objs]
        self.assertEqual([d for d in self.dump_objs if (d[1]["kind"], d[1]["metadata"]["name"]) in key], [])
        self.assertEqual({k for k, _ in key} & {"CronJob", "PersistentVolumeClaim"}, set())
        # The site's own layer never waits for a program of the dump's.
        self.assertEqual([n for k, n in key if k == "Deployment"], ["identity"])

    def test_the_dump_s_stored_state_survives_a_move_between_layers(self):
        """Flux deletes what leaves a layer, unless the object carries this annotation."""
        for kind, name in (("PersistentVolumeClaim", "sp-identity-pg-dumps"),
                           ("ExternalSecret", "sp-identity-pg-role-dump")):
            self.assertEqual(self.find(kind, name)["metadata"]["annotations"][PRUNE], "disabled", name)

    def test_the_dump_and_the_drill_use_a_role_that_can_only_read(self):
        roles = self.find("Cluster", "sp-identity-pg")["spec"]["managed"]["roles"]
        self.assertEqual(roles, [{
            "name": "identity_dump", "ensure": "present", "login": True, "superuser": False, "createdb": False,
            "createrole": False, "replication": False, "bypassrls": False, "inRoles": ["pg_read_all_data"],
            "passwordSecret": {"name": "sp-identity-pg-role-dump"}}])
        secret = self.find("ExternalSecret", "sp-identity-pg-role-dump")["spec"]
        self.assertEqual(secret["target"]["name"], "sp-identity-pg-role-dump")
        self.assertEqual(secret["target"]["template"]["data"]["username"], "identity_dump")
        self.assertEqual(secret["refreshPolicy"], "CreatedOnce")
        self.assertEqual(secret["dataFrom"][0]["sourceRef"]["generatorRef"]["name"],
                         self.find("Password", "sp-identity-pg-role-dump")["metadata"]["name"])
        for job in ("sp-identity-pg-dump", "sp-identity-pg-open"):
            pod = self.find("CronJob", job)["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            self.assertNotIn("sp-identity-pg-app", str(pod), job)
            env = {e["name"]: e.get("valueFrom") for e in pod["containers"][0]["env"]}
            for name, key in (("PGUSER", "username"), ("PGPASSWORD", "password")):
                self.assertEqual(env[name], {"secretKeyRef": {"name": "sp-identity-pg-role-dump", "key": key}}, job)

    def test_the_runbook_gives_the_owner_s_credential_to_the_load_only(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        found = re.findall(r"kubectl patch --local -f - --type=strategic -o yaml -p '(\{.*?\})' \|", text, re.S)
        self.assertEqual(len(found), 1)
        box = json.loads(found[0])["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(box["name"], "open")
        self.assertEqual({e["name"]: e["valueFrom"]["secretKeyRef"]["name"] for e in box["env"]},
                         {"PGUSER": "sp-identity-pg-app", "PGPASSWORD": "sp-identity-pg-app"})
        self.assertIn("MODE=load", text.split(found[0])[1][:120])

    def test_the_role_s_password_may_come_after_the_cluster_and_the_site_does_not_wait_for_it(self):
        """The CNPG operator makes the role once its Secret is there, and only the label tells it that it is. In the
        identity layer the Secret would make the site wait for external-secrets, and so for OpenBao."""
        secret = next(d for _, d in self.dump_objs if d["kind"] == "ExternalSecret")
        self.assertIn("cnpg.io/reload", secret["spec"]["target"]["template"]["metadata"]["labels"])
        self.assertEqual({d["kind"] for _, d in self.objs} & {"ExternalSecret", "Password"}, set())
        self.assertEqual([d["name"] for d in load(FLUX)[0]["spec"]["dependsOn"]], ["infrastructure"])

    def test_flux_leaves_the_runbook_s_suspend_of_the_dump_alone(self):
        """Its layer goes on during "If the whole cluster is lost". A `suspend` in Git would switch the dump on again."""
        self.assertNotIn("suspend", self.find("CronJob", "sp-identity-pg-dump")["spec"])
        text = RUNBOOK.read_text(encoding="utf-8")
        patches = [ln for ln in text.splitlines() if "K patch cronjob sp-identity-pg-dump " in ln]
        self.assertEqual(len(patches), 2)
        for line in patches:
            self.assertIn("--field-manager=specpulse-runbook", line)

    def test_the_runbook_deletes_only_with_a_completed_backup_that_holds_a_completed_copy(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        part = text[text.index("### Bring the dumps back from Velero"):text.index("## Keycloak administration")]
        order = [part.index(s) for s in ("get backups.velero.io -l velero.io/schedule-name=velero-specpulse-identity",
                                         "get podvolumebackups.velero.io", "If it prints nothing, stop", "BACKUP='<",
                                         "K delete deploy sp-identity-pg-dumps-holder", "K delete pvc")]
        self.assertEqual(order, sorted(order))
        # The runbook's own commands, with a kubectl that answers from two tables.
        script = part.split("```sh\n")[1].split("```")[0]
        stub = textwrap.dedent('''\
            kubectl() {
              case "$*" in
                *" get backups.velero.io "*) printf '%s\\n' "$BACKUPS" ;;
                *" get podvolumebackups.velero.io "*) printf '%s\\n' "$COPIES" ;;
              esac
            }
            ''')
        copy_of = "{} specpulse-hosted dumps {} 2026-12-2{}T23:00:00Z 9".format

        def chosen(backups, *copies):
            run = subprocess.run(["bash", "-c", stub + script], capture_output=True, text=True, check=True,
                                 env={**os.environ, "BACKUPS": backups, "COPIES": "\n".join(copies)})
            return [ln.split()[0] for ln in run.stdout.splitlines()]

        states = "new Completed\nold Completed\nfailed Failed\npart PartiallyFailed\nempty Completed\ncut Completed"
        self.assertEqual(chosen(states, copy_of("new", "Completed", 4), copy_of("old", "Completed", 1),
                                copy_of("failed", "Completed", 5), copy_of("part", "Completed", 6),
                                copy_of("cut", "Failed", 7), copy_of("gone-or-other-schedule", "Completed", 8),
                                "empty specpulse-hosted scratch Completed 2026-12-29T23:00:00Z 9",
                                "empty relay dumps Completed 2026-12-29T23:00:00Z 9"), ["old", "new"])
        self.assertEqual(chosen("failed Failed", copy_of("failed", "Completed", 5)), [])
        self.assertEqual(chosen("", copy_of("new", "Completed", 4)), [])

    def test_podmonitor_selects_the_cluster_and_has_its_own_name(self):
        pm = self.find("PodMonitor", "sp-identity-pg-metrics")
        self.assertEqual(pm["metadata"]["labels"]["release"], "kube-prometheus-stack")
        self.assertEqual(pm["spec"]["selector"]["matchLabels"], {"cnpg.io/cluster": "sp-identity-pg"})

    def test_flux_health_check_requires_a_ready_true_condition(self):
        ks = load(FLUX)
        # Phase 2 appends `specpulse-hosted-install` and `-app` (test_specpulse_hosted_phase2.py); this layer is first.
        self.assertEqual(ks[0]["metadata"]["name"], "specpulse-hosted-identity")
        spec = ks[0]["spec"]
        self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-hosted/identity")
        self.assertIs(spec["wait"], True)
        expr = spec["healthCheckExprs"][0]["current"]
        # exists() is false for an absent or empty condition list and for Ready=False; filter().all() is true on empty.
        self.assertIn("exists(", expr)
        self.assertIn("'Ready'", expr)
        self.assertIn("'True'", expr)
        self.assertNotIn(".all(", expr)


class IdentityDumpEncryption(unittest.TestCase):
    """The nightly dump reaches its volume as ciphertext only, for OpenBao's transit key and the owner's escrow key. One
    ServiceAccount may only encrypt, the other only decrypt."""

    def setUp(self):
        self.docs = [d for _, d in objects(DUMP)[1]]
        jobs = {d["metadata"]["name"]: d["spec"] for d in self.docs if d["kind"] == "CronJob"}
        self.open = jobs["sp-identity-pg-open"]
        self.dump, self.drill = (jobs[n]["jobTemplate"]["spec"]["template"]["spec"]
                                 for n in ("sp-identity-pg-dump", "sp-identity-pg-open"))

    def test_the_two_keys_of_a_dump(self):
        env = {e["name"]: e.get("value") for e in self.dump["containers"][0]["env"]}
        self.assertEqual(env["TRANSIT_KEY"],
                         "https://openbao.openbao.svc.cluster.local:8200/v1/transit/keys/sp-identity-dump")
        want = (REPO / "scripts/escrow/recipient.txt").read_text(encoding="utf-8").strip()
        self.assertRegex(want, r"\Aage1[a-z0-9]{58}\Z")
        self.assertEqual(env["ESCROW"], want)

    def test_each_job_logs_in_with_its_own_role(self):
        # openbao/sp-identity-dump-provision-job.yaml makes the roles, one that encrypts only and one that decrypts
        # only. Its test pins the same names.
        accounts = {d["metadata"]["name"]: d for d in self.docs if d["kind"] == "ServiceAccount"}
        # The dump logs in by itself, once it holds the lock.
        for pod, account, role, by in ((self.dump, "sp-identity-pg-dump", "sp-identity-dump-encrypt", "dump"),
                                       (self.drill, "sp-identity-pg-open", "sp-identity-dump-decrypt", "login")):
            self.assertEqual(pod["serviceAccountName"], account)
            self.assertIs(accounts[account]["automountServiceAccountToken"], False)
            self.assertIs(pod["automountServiceAccountToken"], False)
            login = next(c for c in pod["initContainers"] + pod["containers"] if c["name"] == by)
            self.assertIn(f" role={role} ", login["args"][0])
            holders = [c["name"] for c in pod["initContainers"] + pod["containers"]
                       if "sa-token" in [m["name"] for m in c["volumeMounts"]]]
            self.assertEqual(holders, [by])
        token = next(v for v in self.drill["volumes"] if v["name"] == "openbao-token")
        self.assertEqual(token["emptyDir"]["medium"], "Memory")
        self.assertNotIn("openbao-token", [v["name"] for v in self.dump["volumes"]])

    def test_the_images_are_the_repository_s_pins(self):
        sops = next(c for c in self.dump["initContainers"] if c["name"] == "sops")["image"]
        self.assertRegex(sops, r"@sha256:[0-9a-f]{64}\Z")
        self.assertIn(sops, (OPENBAO / "raft-snapshot.yaml").read_text(encoding="utf-8"))
        self.assertEqual([c["image"] for c in self.dump["initContainers"] + self.dump["containers"]],
                         [c["image"] for c in self.drill["initContainers"] + self.drill["containers"]])

    def test_the_bao_program_is_copied_from_where_the_image_has_it(self):
        # In openbao/openbao:2.6.6 (sha256:91f37e00...) that is /usr/bin/bao, and /bin/bao does not exist.
        command = next(c for c in self.dump["initContainers"] if c["name"] == "bao")["command"]
        self.assertEqual(command[:2], ["/bin/sh", "-ec"])
        self.assertIn(" /tools/bao", command[2])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "odd").mkdir()
            (tmp / "odd/bao").write_text("#!/bin/sh\n", encoding="utf-8")
            (tmp / "odd/bao").chmod(0o755)
            script = command[2].replace("/tools/", f"{tmp}/")
            for path, found in ((os.environ["PATH"], False), (f"{tmp}/odd:{os.environ['PATH']}", True)):
                run = subprocess.run(["/bin/sh", "-ec", script], env={"PATH": path}, capture_output=True)
                self.assertEqual((run.returncode == 0, (tmp / "bao").exists()), (found, found))

    def test_the_ca_is_openbao_s(self):
        ca = next(d for d in self.docs if d["metadata"]["name"] == "openbao-ca")["data"]["ca.crt"]
        want = REPO / "ansible/roles/openbao_agent/files/ailab-root-ca.crt"
        self.assertEqual(ca.split(), want.read_text(encoding="utf-8").split())

    def test_every_byte_of_a_dump_is_encrypted_before_the_volume(self):
        script = self.dump["containers"][0]["args"][0]
        code = [ln.strip() for ln in script.splitlines() if not ln.strip().startswith("#")]
        for tool in ("pg_dump ", "pg_dumpall "):
            lines = [ln for ln in code if ln.startswith(tool)]
            self.assertEqual(len(lines), 1, tool)
            self.assertRegex(lines[0], r'\| seal "\$STAGE/[^"]+\.sops"$')
            self.assertNotRegex(lines[0], r" -f |--file")
        self.assertIn('/tools/sops encrypt --hc-vault-transit "$TRANSIT_KEY" --age "$ESCROW" --input-type binary \\',
                      code)
        written = [ln for ln in code if ("> \"$STAGE" in ln or "> \"$FINAL" in ln)]
        self.assertEqual(written, ['date -u +%Y-%m-%dT%H:%M:%SZ > "$STAGE/COMPLETE"'])

    def test_the_drill_is_weekly_and_out_of_the_way_soon(self):
        self.assertEqual(self.open["schedule"], "30 23 * * 0")
        self.assertNotIn("suspend", self.open)
        job = self.open["jobTemplate"]["spec"]
        late = self.open["startingDeadlineSeconds"] + job["activeDeadlineSeconds"] + job["ttlSecondsAfterFinished"]
        self.assertLessEqual(late, 105 * 60)  # 01:15 UTC, as the runbook says: the offline backup refuses beside it
        self.assertIn("Monday 01:15 UTC", RUNBOOK.read_text(encoding="utf-8"))

    def test_the_drill_keeps_plaintext_in_memory(self):
        scratch = next(v for v in self.drill["volumes"] if v["name"] == "scratch")
        self.assertEqual(scratch["emptyDir"]["medium"], "Memory")
        box = self.drill["containers"][0]
        self.assertIs(box["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual([m["name"] for m in box["volumeMounts"] if not m.get("readOnly")], ["scratch"])
        self.assertEqual(box["env"][0], {"name": "MODE", "value": "drill"})


class IdentityDumpScripts(unittest.TestCase):
    """The two Jobs' own scripts, run by bash on a temporary directory. Every program that needs a server or a key is a
    stand-in; the lock, the staging, the retention and the exit statuses are the real ones."""

    SQL = """
        case "$*" in
          *"$FAIL"*) echo "psql: error" >&2; exit 2 ;;
          *"from pg_database"*) echo identity ;;
          *"select exists"* | *"is not null"*) echo t ;;
          *" realms, "*) echo "3 realms, 9 clients" ;;
        esac"""
    # Each use notes how many complete dumps there are. Space is short while there are three or more.
    DF = """
        n=$(ls -d "$ROOT"/dumps/[0-9]*/COMPLETE 2>/dev/null | wc -l)
        echo "$n" >> "$ROOT/seen"
        echo header
        if [ "$n" -ge 3 ] && [ -n "$LOW" ]; then echo "fs 0 0 100"; else echo "fs 0 0 9000"; fi"""
    SOPS = """
        cat > /dev/null
        [ "$1" = encrypt ] || exit 0
        printf '\\t"data": "ENC[AES256_GCM,data:x]",\\n"enc": 1\\n"enc": 2\\n'
        printf '"key_name": "k"\\n"recipient": "r"\\n'"""
    # As OpenBao's server: no token for a Job that does not hold the lock.
    BAO = """
        if flock -n "$ROOT/dumps/.lock" true; then echo "login without the lock" >&2; exit 1; fi
        echo x >> "$ROOT/logins"
        [ -z "$SEALED" ] || exit 2
        echo t"""
    # The dump that finds a gate waits there, so a second Job can come while it holds the lock.
    PG_DUMP = """
        if mv "$ROOT/gate" "$ROOT/held" 2>/dev/null; then while [ -e "$ROOT/held" ]; do sleep 0.05; done; fi
        echo data"""

    def setUp(self):
        for tool in ("bash", "flock"):
            self.assertIsNotNone(shutil.which(tool), f"{tool} is needed to run the Jobs' scripts")
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for name in ("bin", "dumps", "tools", "openbao-token", "scratch"):
            (self.root / name).mkdir()
        (self.root / "openbao-token/token").write_text("t", encoding="utf-8")
        for name, body in (("bin/psql", self.SQL), ("bin/df", self.DF), ("bin/pg_dump", self.PG_DUMP),
                           ("bin/pg_dumpall", "echo roles"), ("bin/pg_restore", "cat > /dev/null"),
                           ("tools/sops", self.SOPS), ("tools/bao", self.BAO)):
            stub = self.root / name
            stub.write_text("#!/bin/bash\n" + textwrap.dedent(body).strip() + "\n", encoding="utf-8")
            stub.chmod(0o755)
        jobs = {d["metadata"]["name"]: d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"][0]
                for _, d in objects(DUMP)[1] if d["kind"] == "CronJob"}
        self.dump, self.open = jobs["sp-identity-pg-dump"], jobs["sp-identity-pg-open"]

    def start(self, script, **env):
        script = re.sub(r"/(?=(?:dumps|tools|openbao-token|scratch)\b)", f"{self.root}/", script)
        env = {"PATH": f"{self.root}/bin:{os.environ['PATH']}", "ROOT": str(self.root), "FAIL": "no such query",
               "LOW": "", "SEALED": "", "TRANSIT_KEY": "https://x/k", "ESCROW": "r", "DUMP": "", "MODE": "drill", **env}
        process = subprocess.Popen(["bash", "-c", script], env=env, text=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def run_to_end(self, script, **env):
        process = self.start(script, **env)
        out, _ = process.communicate(timeout=60)
        return process.returncode, out

    def old_dumps(self, count):
        for n in range(1, count + 1):
            dump = self.root / f"dumps/2020010{n}T000000Z"
            dump.mkdir()
            (dump / "identity.dump.sops").write_text("x", encoding="utf-8")
            (dump / "COMPLETE").write_text("", encoding="utf-8")
            subprocess.run("sha256sum ./*.sops > SHA256SUMS", shell=True, cwd=dump, check=True)

    def names(self):
        return sorted(p.name for p in (self.root / "dumps").iterdir())

    def test_two_overlapping_dumps_run_one_after_the_other_and_never_leave_fewer_than_two(self):
        self.old_dumps(3)
        gate, held = self.root / "gate", self.root / "held"
        gate.touch()
        first = self.start(self.dump, LOW="1")
        for _ in range(600):
            if held.exists():
                break
            time.sleep(0.05)
        self.assertTrue(held.exists(), "the first run never came to its pg_dump")
        seen = (self.root / "seen").read_text(encoding="utf-8")
        second = self.start(self.dump, LOW="1")
        time.sleep(1.5)
        self.assertIsNone(second.poll(), "the second run did not wait")
        self.assertEqual((self.root / "seen").read_text(encoding="utf-8"), seen, "the second run did not wait")
        logins = self.root / "logins"
        self.assertEqual(logins.read_text(encoding="utf-8").count("x"), 1, "the second run logged in while it waited")
        held.unlink()
        for run in (first, second):
            out, _ = run.communicate(timeout=60)
            self.assertEqual(run.returncode, 0, out)
            self.assertIn("DUMP_OK", out)
        counts = [int(n) for n in (self.root / "seen").read_text(encoding="utf-8").split()]
        self.assertGreaterEqual(min(counts), 2)
        self.assertEqual([n for n in self.names() if n.startswith("2020")], ["20200103T000000Z"])
        self.assertEqual(len([n for n in self.names() if n[0] == "2"]), 3)
        self.assertEqual([n for n in self.names() if n.startswith(".staging")], [])

    def test_a_dump_that_never_gets_the_lock_fails_and_changes_nothing(self):
        self.assertEqual(self.dump.count("flock -w 600 9"), 1)
        self.old_dumps(3)
        with open(self.root / "dumps/.lock", "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = self.names()
            code, out = self.run_to_end(self.dump.replace("flock -w 600 9", "flock -w 0.2 9"), LOW="1")
            self.assertNotEqual(code, 0)
            self.assertIn("FATAL: another dump has held the lock", out)
            self.assertEqual(self.names(), before)

    def test_a_refused_login_ends_the_dump_and_publishes_nothing(self):
        code, out = self.run_to_end(self.dump, SEALED="1")
        self.assertNotEqual(code, 0)
        self.assertNotIn("DUMP_OK", out)
        self.assertEqual(self.names(), [".lock"])

    def test_a_failed_query_ends_the_dump_and_publishes_nothing(self):
        for query in ("public.realm') is not null", "select exists", "public.client') is not null", " realms, "):
            code, out = self.run_to_end(self.dump, FAIL=query)
            self.assertNotEqual(code, 0, query)
            self.assertNotIn("DUMP_OK", out)
            self.assertEqual(self.names(), [".lock"], query)

    def test_a_load_whose_check_fails_is_a_failed_job(self):
        self.old_dumps(1)
        code, out = self.run_to_end(self.open, MODE="load")
        self.assertEqual(code, 0, out)
        self.assertIn("LOAD_OK 20200101T000000Z: 3 realms, 9 clients", out)
        code, out = self.run_to_end(self.open, MODE="load", FAIL=" realms, ")
        self.assertNotEqual(code, 0)
        self.assertNotIn("LOAD_OK", out)

    def test_a_drill_without_a_dump_is_a_failed_job(self):
        code, out = self.run_to_end(self.open)
        self.assertNotEqual(code, 0)
        self.assertIn("FATAL: no complete dump", out)

    def test_no_message_hides_the_status_of_a_command(self):
        for script in (self.dump, self.open):
            self.assertIn("shopt -s inherit_errexit", script)
            for line in script.splitlines():
                self.assertNotRegex(line, r"^\s*(echo|printf)\b.*\$\(")


if __name__ == "__main__":
    unittest.main()
