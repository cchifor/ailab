"""Pins the security contract of the hosted SpecPulse identity layer (kubernetes/apps/specpulse-hosted/identity).

test_manifest_paths.py proves the path is discovered and builds; it would still pass if this layer admitted the
Google Secret, lost a prune protection, exposed port 9000 or weakened a container's security context.
PyYAML is the runner's system package, as for the other manifest tests.
"""
import copy
import pathlib
import re
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
IDENTITY = REPO / "kubernetes/apps/specpulse-hosted/identity"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml"
DRILL = REPO / "kubernetes/apps/specpulse-hosted/dump-drill"
OPENBAO = REPO / "kubernetes/apps/infrastructure/security/openbao"
RUNBOOK = REPO / "docs/runbooks/specpulse-hosted.md"
AGE_RECIPIENT = r"\Aage1[a-z0-9]{58}\Z"
VELERO = REPO / "kubernetes/apps/backup/velero/helmrelease.yaml"
PRUNE = "kustomize.toolkit.fluxcd.io/prune"


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def objects():
    kust = load(IDENTITY / "kustomization.yaml")[0]
    out = []
    for res in kust["resources"]:
        out += [(res, d) for d in load(IDENTITY / res)]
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

    def find(self, kind, name):
        hits = [d for _, d in self.objs if d["kind"] == kind and d["metadata"]["name"] == name]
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

    def test_the_database_admits_the_dump_on_5432_only_and_the_dump_reaches_nothing_else(self):
        spec = self.find("CronJob", "sp-identity-pg-dump")["spec"]["jobTemplate"]["spec"]["template"]
        name = {"app.kubernetes.io/name": "sp-identity-pg-dump"}
        self.assertEqual(spec["metadata"]["labels"], name)
        grant = self.find("NetworkPolicy", "sp-identity-pg-from-dump")["spec"]
        self.assertEqual(grant["podSelector"]["matchLabels"], {"cnpg.io/cluster": "sp-identity-pg"})
        self.assertEqual(grant["ingress"], [{"from": [{"podSelector": {"matchLabels": name}}],
                                             "ports": [{"protocol": "TCP", "port": 5432}]}])
        self.assertEqual(ingress_grants_to([d for _, d in self.objs], name), [])
        egress = self.find("NetworkPolicy", "sp-identity-pg-dump")["spec"]["egress"]
        self.assertEqual([p["port"] for r in egress for p in r["ports"]], [53, 53, 5432])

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
        want = spec["labelSelector"]["matchLabels"]
        claim = self.find("PersistentVolumeClaim", "sp-identity-pg-dumps")["metadata"]
        self.assertEqual(claim["labels"], want)
        self.assertEqual(claim["annotations"][PRUNE], "disabled")
        pod = self.find("Deployment", "sp-identity-pg-dumps-holder")["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"], want)
        self.assertEqual([v["persistentVolumeClaim"]["claimName"] for v in pod["spec"]["volumes"]], [claim["name"]])
        selected = [d["metadata"]["name"] for _, d in self.objs if d["kind"] == "Deployment"
                    and selects({"matchLabels": want}, d["spec"]["template"]["metadata"]["labels"])]
        self.assertEqual(selected, ["sp-identity-pg-dumps-holder"])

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
    """The nightly dump reaches its volume as ciphertext only, for the two recipients in Git, and only the drill layer
    holds what opens it."""

    def setUp(self):
        docs = [d for _, d in objects()[1]]
        self.recipients = next(d for d in docs if d["metadata"]["name"] == "sp-identity-pg-dump-recipients")["data"]
        self.dump = next(d for d in docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.drill = [d for res in load(DRILL / "kustomization.yaml")[0]["resources"] for d in load(DRILL / res)]
        self.open = next(d for d in self.drill if d["kind"] == "CronJob")["spec"]
        self.secret = next(d for d in self.drill if d["kind"] == "ExternalSecret")["spec"]

    # --- what the operator sends. These three FAIL until it is in Git, and so hold back the merge. ---
    def test_the_recipient_r1_is_set(self):
        self.assertRegex(self.recipients["r1"], AGE_RECIPIENT,
                         "the recipient R1 is not set: put the operator's public key into "
                         "kubernetes/apps/specpulse-hosted/identity/pg-dump-recipients.yaml, key r1")
        self.assertNotEqual(self.recipients["r1"], self.recipients["r2"])

    def test_the_openbao_path_of_r1_is_set(self):
        path = self.secret["data"][0]["remoteRef"]["key"]
        self.assertNotIn("NOT-SET", path, "the OpenBao path of R1 is not set: r1-eso.yaml, the provision Job and the "
                                          "runbook hold a placeholder")
        self.assertNotIn("R1-KV-PATH", RUNBOOK.read_text(encoding="utf-8"))

    def test_the_age_image_is_set(self):
        image = self.dump["initContainers"][0]["image"]
        self.assertNotIn("0" * 64, image, "the age image is not set: put its digest into pg-dump-cronjob.yaml and "
                                          "dump-drill/open-cronjob.yaml")

    # --- what holds with or without them ---
    def test_r2_is_the_owner_escrow(self):
        want = (REPO / "scripts/escrow/recipient.txt").read_text(encoding="utf-8").strip()
        self.assertRegex(want, AGE_RECIPIENT)
        self.assertEqual(self.recipients["r2"], want)

    def test_every_byte_of_a_dump_goes_through_age_before_the_volume(self):
        script = self.dump["containers"][0]["args"][0]
        code = [ln.strip() for ln in script.splitlines() if not ln.strip().startswith("#")]
        for tool in ("pg_dump ", "pg_dumpall "):
            lines = [ln for ln in code if ln.startswith(tool)]
            self.assertEqual(len(lines), 1, tool)
            self.assertRegex(lines[0], r'\| seal "\$STAGE/[^"]+\.age"$')
            self.assertNotRegex(lines[0], r" -f |--file")
        self.assertIn('/tools/age -r "$R1" -r "$R2" > "$1"', code)
        written = [ln for ln in code if ("> \"$STAGE" in ln or "> \"$FINAL" in ln)]
        self.assertEqual(written, ['date -u +%Y-%m-%dT%H:%M:%SZ > "$STAGE/COMPLETE"'])

    def test_the_dump_job_cannot_open_what_it_wrote(self):
        self.assertNotIn("secret", [k for v in self.dump["volumes"] for k in v])
        refs = {e["valueFrom"]["secretKeyRef"]["name"] for e in self.dump["containers"][0]["env"] if "valueFrom" in e}
        self.assertEqual(refs, {"sp-identity-pg-app"})
        names = {d["metadata"]["name"] for _, d in objects()[1]}
        self.assertNotIn("sp-identity-dump-r1", names)

    def test_the_drill_is_started_by_hand_and_keeps_plaintext_in_memory(self):
        self.assertIs(self.open["suspend"], True)
        spec = self.open["jobTemplate"]["spec"]["template"]["spec"]
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(volumes["scratch"]["emptyDir"]["medium"], "Memory")
        self.assertEqual(volumes["r1"]["secret"]["secretName"], self.secret["target"]["name"])
        box = spec["containers"][0]
        self.assertIs(box["securityContext"]["readOnlyRootFilesystem"], True)
        writable = [m["name"] for m in box["volumeMounts"] if not m.get("readOnly")]
        self.assertEqual(writable, ["scratch"])
        self.assertEqual([e["name"] for e in box["env"]][:2], ["MODE", "DUMP"])
        self.assertEqual(box["env"][0]["value"], "drill")
        self.assertEqual(spec["initContainers"][0]["image"], self.dump["initContainers"][0]["image"])
        self.assertEqual(box["image"], self.dump["containers"][0]["image"])

    def test_the_reader_of_r1_can_read_that_one_document_only(self):
        store = next(d for d in self.drill if d["kind"] == "SecretStore")["spec"]["provider"]["vault"]
        auth = store["auth"]["kubernetes"]
        cm, job = load(OPENBAO / "sp-identity-dump-provision-job.yaml")
        self.assertIn("sp-identity-dump-provision-job.yaml", load(OPENBAO / "kustomization.yaml")[0]["resources"])
        script = cm["data"]["provision.sh"]
        self.assertNotRegex(script, r"\bbao kv\b")
        self.assertIn(f'name={auth["role"]}\n', script)
        policies = re.findall(r"bao policy write (\S+) - <<'EOF'\n(.*?)\nEOF", script, re.S)
        grant = f'path "af/data/{self.secret["data"][0]["remoteRef"]["key"]}" {{ capabilities = ["read"] }}'
        self.assertEqual(policies, [(auth["role"], grant)])
        self.assertIn("DESIRED='" + grant.replace(" ", "") + "'", script)
        self.assertIn(f'bound_service_account_names={auth["serviceAccountRef"]["name"]} ', script)
        self.assertIn("bound_service_account_namespaces=specpulse-hosted ", script)
        labels = self.secret["target"]["template"]["metadata"]["labels"]
        self.assertEqual(labels["velero.io/exclude-from-backup"], "true")


if __name__ == "__main__":
    unittest.main()
