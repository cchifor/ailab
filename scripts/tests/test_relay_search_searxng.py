#!/usr/bin/env python3
"""The shape of Relay's SearXNG (kubernetes/apps/apps/relay-search/, ADR 0045) is pinned here.

WHY THIS EXISTS. The instance's only client is the Relay hub, admitted by ONE `from` element that ANDs
namespace `relay` with app=relay; the hub reaches it through ONE extra egress policy in namespace `relay`.
Every way of loosening that is silent in production (SearXNG keeps answering, nothing goes red):

  * the two selectors split into two list items are OR'ed, and the bare namespaceSelector admits every pod in
    namespace relay (or, on the hub side, opens every pod in relay-search);
  * an extra peer (an agent slot, the egress proxy, another namespace) bypasses the hub's budgets, which are the
    only rate control this instance has (its limiter is off by design);
  * a loosened egress rule turns the one pod here with a route out into more than a search box;
  * an engine list that drifts back to upstream defaults puts agent bursts on google, which dsh and strive rely
    on from the same residential IP.

This test reads the RAW manifests with PyYAML (no kustomize build, no cluster).

Run:

    python3 -m unittest discover -s scripts/tests -p "test_*.py" -v
"""
import pathlib
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
DIR = ROOT / "kubernetes" / "apps" / "apps" / "relay-search"
APPS = ROOT / "kubernetes" / "apps" / "apps" / "kustomization.yaml"

HUB_PEER = {
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "relay"}},
    "podSelector": {"matchLabels": {"app": "relay"}},
}
SEARXNG_PEER = {
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "relay-search"}},
    "podSelector": {"matchLabels": {"app": "searxng"}},
}
PORT_8080 = [{"port": 8080, "protocol": "TCP"}]
EGRESS = [
    {
        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}],
        "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
    },
    {
        "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
            "100.64.0.0/10", "224.0.0.0/4"]}}],
        "ports": [{"port": 443, "protocol": "TCP"}],
    },
]
ENGINES = ["brave", "duckduckgo", "bing"]


def load(name):
    return [d for d in yaml.safe_load_all((DIR / name).read_text(encoding="utf-8")) if d]


def find(docs, kind, name):
    (obj,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    return obj


class RelaySearchTest(unittest.TestCase):
    def setUp(self):
        self.searxng = load("searxng.yaml")

    def test_wired_into_the_apps_layer(self):
        apps = yaml.safe_load(APPS.read_text(encoding="utf-8"))
        self.assertIn("relay-search", apps["resources"])
        kust = yaml.safe_load((DIR / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(kust["resources"], ["namespace.yaml", "searxng.yaml", "hub-egress.yaml"])
        # A kustomization-level namespace would move hub-egress.yaml out of namespace relay.
        self.assertNotIn("namespace", kust)
        # The settings ConfigMap is GENERATED (hash suffix, so a settings edit rolls the pod), and the entry carries
        # its own namespace: without one it renders namespace-less and Flux fails the `apps` layer.
        self.assertEqual(kust["configMapGenerator"], [
            {"name": "searxng-settings", "namespace": "relay-search", "files": ["settings.yml"]}])
        self.assertNotIn("generatorOptions", kust)
        self.assertEqual([d for d in self.searxng if d["kind"] == "ConfigMap"], [])

    def test_namespace_is_restricted(self):
        (ns,) = load("namespace.yaml")
        self.assertEqual(ns["metadata"]["name"], "relay-search")
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(ns["metadata"]["labels"][f"pod-security.kubernetes.io/{mode}"], "restricted")

    def test_default_deny(self):
        deny = find(self.searxng, "NetworkPolicy", "relay-search-default-deny")
        self.assertEqual(deny["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})

    def test_searxng_admits_the_hub_and_nothing_else(self):
        spec = find(self.searxng, "NetworkPolicy", "searxng-allow")["spec"]
        self.assertEqual(spec["podSelector"], {"matchLabels": {"app": "searxng"}})
        self.assertEqual(spec["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(spec["ingress"], [{"from": [HUB_PEER], "ports": PORT_8080}])
        self.assertEqual(spec["egress"], EGRESS)

    def test_hub_egress_adds_exactly_one_destination(self):
        (pol,) = load("hub-egress.yaml")
        self.assertEqual(pol["kind"], "NetworkPolicy")
        self.assertEqual(pol["metadata"]["namespace"], "relay")
        self.assertEqual(pol["spec"], {
            "podSelector": {"matchLabels": {"app": "relay"}},
            "policyTypes": ["Egress"],
            "egress": [{"to": [SEARXNG_PEER], "ports": PORT_8080}],
        })

    def test_settings_engines_json_and_no_limiter_surface(self):
        s = yaml.safe_load((DIR / "settings.yml").read_text(encoding="utf-8"))
        self.assertEqual(s["use_default_settings"]["engines"]["keep_only"], ENGINES)
        self.assertEqual([e["name"] for e in s["engines"]], ENGINES)
        self.assertTrue(all(e.get("disabled") is False for e in s["engines"]))
        self.assertNotIn("google", s["use_default_settings"]["engines"]["keep_only"])
        self.assertEqual(s["search"]["formats"], ["json"])
        self.assertIs(s["server"]["limiter"], False)
        self.assertIs(s["server"]["image_proxy"], False)
        self.assertIs(s["server"]["public_instance"], False)
        # Nothing that identifies the estate to an upstream (wikipedia/wikidata need a contact_url).
        self.assertNotIn("contact_url", s.get("general", {}))
        self.assertEqual(s["server"]["secret_key"], "__SECRET_KEY__")

    def test_deployment_runs_restricted_with_the_pinned_image(self):
        dep = find(self.searxng, "Deployment", "searxng")
        pod = dep["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        images = {c["image"] for c in pod["containers"] + pod["initContainers"]}
        self.assertEqual(len(images), 1)
        (image,) = images
        self.assertRegex(image, r"^docker\.io/searxng/searxng@sha256:[0-9a-f]{64}$")
        for c in pod["containers"] + pod["initContainers"]:
            self.assertIs(c["securityContext"]["allowPrivilegeEscalation"], False)
            self.assertEqual(c["securityContext"]["capabilities"], {"drop": ["ALL"]})
        seed = [v for v in pod["volumes"] if v["name"] == "seed"]
        self.assertEqual(seed, [{"name": "seed", "configMap": {"name": "searxng-settings"}}])
        svc = find(self.searxng, "Service", "searxng")
        self.assertEqual(svc["spec"]["type"], "ClusterIP")


if __name__ == "__main__":
    unittest.main()
