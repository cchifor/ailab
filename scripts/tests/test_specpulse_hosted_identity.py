"""Pins the security contract of the hosted SpecPulse identity layer (kubernetes/apps/specpulse-hosted/identity).

test_manifest_paths.py proves the path is discovered and builds; it would still pass if this layer admitted the
Google Secret, lost a prune protection, exposed port 9000 or weakened a container's security context.
PyYAML is the runner's system package, as for the other manifest tests.
"""
import copy
import pathlib
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
IDENTITY = REPO / "kubernetes/apps/specpulse-hosted/identity"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml"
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


if __name__ == "__main__":
    unittest.main()
