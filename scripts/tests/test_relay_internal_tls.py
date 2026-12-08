#!/usr/bin/env python3
"""Source gates for the Relay researcher internal TLS terminators (kubernetes/apps/relay-internal-tls,
owner decision G3, relay#277 comment 122379).

Workers resolve relay.chifor.me and router.chifor.me through measured hostAliases to the two pinned
Services here. These tests pin that contract: the staged inclusion, the addresses (and their network
plan reservation), one ailab-ca certificate per public name, Pods that only managed workers of the
researcher slot can reach, the exact upstream each terminator proxies to (checked against the live
relay and llm-router manifests), the client-address overwrite in both Caddyfiles, and the additive
upstream policies with the comments that guard them. The rendered tree is
scripts/tests/test-relay-internal-tls-render.sh; Caddy's runtime behaviour is
scripts/tests/relay_internal_tls_runtime.py.
"""
from __future__ import annotations

import ipaddress
import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/relay-internal-tls"
CLUSTER = ROOT / "kubernetes/apps/clusters/ai"
NS = "relay-internal-tls"
SLOT = "relay-researcher-1"
# Relay Kubernetes environments (ailab-k8s-1, docs/runbooks/relay-kubernetes-environment.md I5): the egress proxy
# of ANY Relay control Namespace, matched by the labels relay-connector sets, never by one installation id, so a
# new installation needs no edit here.
ENV_CONTROL = {"matchLabels": {"relay.chifor.me/namespace-role": "control"},
               "matchExpressions": [{"key": "relay.chifor.me/installation-id", "operator": "Exists"}]}
# ailab-k8s-1's rendered egress-proxy config: it dials the hub and Router at the pinned ClusterIPs below.
K8S1_PROXY_CONFIG = (ROOT / "kubernetes/apps/relay-k8s-1/rendered"
                     / "20-configmap-relay-16f1c5c8-control-relay-16f1c5c8-egress-proxy.json")
MANAGED = {"relay.infrastructure/managed": "true"}
# name -> (public name, pinned ClusterIP, Caddyfile, upstream namespace, upstream Pod labels, port, Service)
ENDPOINTS = {
    "relay-hub-tls": ("relay.chifor.me", "10.96.0.40", "hub.Caddyfile", "relay", {"app": "relay"}, 8788,
                      "http://relay.relay.svc.cluster.local:80"),
    "relay-router-tls": ("router.chifor.me", "10.96.0.41", "router.Caddyfile", "llm-router",
                         {"app.kubernetes.io/name": "llm-router-edge"}, 8080,
                         "http://llm-router-edge.llm-router.svc.cluster.local:80"),
}
STRIPPED = ["-Forwarded", "-X-Forwarded-*", "-X-Real-Ip", "-True-Client-Ip", "-Cdn-Loop", "-Remote-*", "-Cf-*"]
HEADER_UP = [("CF-Connecting-IP", "{remote_host}"), ("X-Real-IP", "{remote_host}"),
             ("X-Forwarded-For", "{remote_host}"), ("X-Forwarded-Proto", "https"), ("X-Forwarded-Host", "{host}")]


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def objects() -> dict:
    return {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d
            for f in sorted(TREE.glob("*.yaml")) if f.name != "kustomization.yaml" for d in docs(f)}


def flux_manifest() -> Path:
    """The inclusion step `git mv`s the file from flux/ (staged) to clusters/ai (active): exactly one copy
    exists at any time, and it keeps the reviewed shape in either place."""
    copies = [p for p in (TREE / "flux/relay-internal-tls.yaml", CLUSTER / "relay-internal-tls.yaml") if p.is_file()]
    assert len(copies) == 1, f"expected exactly one of flux/ or clusters/ai, found {copies}"
    return copies[0]


def selects(selector: dict, labels: dict) -> bool:
    assert set(selector) <= {"matchLabels"}, f"matchLabels-only selectors expected: {selector}"
    return all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items())


class Inclusion(unittest.TestCase):
    def test_staged_flux_kustomization(self):
        doc = docs(flux_manifest())[0]
        self.assertEqual(doc["kind"], "Kustomization")
        self.assertEqual(doc["metadata"], {"name": "relay-internal-tls", "namespace": "flux-system"})
        spec = doc["spec"]
        self.assertEqual(spec["path"], "./kubernetes/apps/relay-internal-tls")
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertEqual(spec["dependsOn"], [{"name": "cert-manager-config"}])
        self.assertIs(spec["prune"], True)
        self.assertIs(spec["wait"], True)

    def test_nothing_else_points_flux_at_the_tree(self):
        for manifest in sorted(CLUSTER.glob("*.yaml")):
            if manifest.name == "relay-internal-tls.yaml":
                continue
            for doc in docs(manifest):
                self.assertNotIn("relay-internal-tls", str(doc.get("spec", {}).get("path", "")), manifest)

    def test_kustomization_lists_every_manifest(self):
        k = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        files = sorted(f.name for f in TREE.glob("*.yaml") if f.name != "kustomization.yaml")
        self.assertEqual(sorted(k["resources"]), files)
        gens = {g["name"]: g for g in k["configMapGenerator"]}
        self.assertEqual(gens["relay-hub-tls-caddy"]["files"], ["Caddyfile=hub.Caddyfile", "cert-reloader.sh"])
        self.assertEqual(gens["relay-router-tls-caddy"]["files"], ["Caddyfile=router.Caddyfile", "cert-reloader.sh"])
        self.assertTrue(all(g["namespace"] == NS for g in gens.values()))


class Addresses(unittest.TestCase):
    def test_services_are_pinned_distinct_and_reserved(self):
        objs = objects()
        plan = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
        static = ipaddress.ip_network("10.96.0.0/24")
        seen = set()
        for name, (_, ip, *_rest) in ENDPOINTS.items():
            svc = objs[("Service", NS, name)]["spec"]
            self.assertEqual(svc, {
                "type": "ClusterIP", "clusterIP": ip, "clusterIPs": [ip], "ipFamilyPolicy": "SingleStack",
                "ipFamilies": ["IPv4"], "selector": {"app.kubernetes.io/name": name},
                "ports": [{"name": "https", "protocol": "TCP", "port": 443, "targetPort": 443}]})
            self.assertIn(ipaddress.ip_address(ip), static)
            self.assertNotIn(ip, {"10.96.0.1", "10.96.0.10"})
            self.assertRegex(plan, rf"\| `{re.escape(ip)}` \| `{NS}/{name}`")
            seen.add(ip)
        self.assertEqual(len(seen), len(ENDPOINTS))


class Terminators(unittest.TestCase):
    def setUp(self):
        self.objs = objects()

    def test_namespace_is_restricted_retained_and_default_deny(self):
        ns = self.objs[("Namespace", None, NS)]["metadata"]
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(ns["labels"][f"pod-security.kubernetes.io/{mode}"], "restricted")
        self.assertEqual(ns["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})
        self.assertEqual(self.objs[("NetworkPolicy", NS, "relay-default-deny")]["spec"],
                         {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": []})
        self.assertEqual({k[0] for k in self.objs if k[1] == NS} | {"Namespace"},
                         {"Namespace", "NetworkPolicy", "Certificate", "Deployment", "PodDisruptionBudget", "Service"})

    def test_one_ailab_ca_certificate_per_public_name(self):
        certs = {k[2]: v for k, v in self.objs.items() if k[0] == "Certificate"}
        self.assertEqual(set(certs), set(ENDPOINTS))
        for name, (public, *_rest) in ENDPOINTS.items():
            spec = certs[name]["spec"]
            self.assertEqual(spec["dnsNames"], [public])
            self.assertNotIn("ipAddresses", spec)
            self.assertNotIn("isCA", spec)
            self.assertEqual(spec["issuerRef"], {"name": "ailab-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"})
            self.assertEqual(spec["privateKey"], {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Always"})
            self.assertEqual(spec["usages"], ["server auth", "digital signature"])
            self.assertEqual(spec["secretName"], f"{name}-cert")

    def test_deployments(self):
        edge = next(d for d in docs(ROOT / "kubernetes/apps/apps/llm-router/edge.yaml") if d["kind"] == "Deployment")
        edge_image = edge["spec"]["template"]["spec"]["containers"][0]["image"]
        for name in ENDPOINTS:
            dep = self.objs[("Deployment", NS, name)]
            self.assertEqual(dep["spec"]["selector"], {"matchLabels": {"app.kubernetes.io/name": name}})
            self.assertEqual(dep["spec"]["replicas"], 2)
            tmpl = dep["spec"]["template"]
            self.assertEqual(tmpl["metadata"]["labels"]["app.kubernetes.io/name"], name)
            pod = tmpl["spec"]
            self.assertIs(pod["automountServiceAccountToken"], False)
            self.assertIs(pod["enableServiceLinks"], False)
            for field in ("hostNetwork", "hostPID", "hostIPC", "serviceAccountName", "hostAliases"):
                self.assertNotIn(field, pod)
            self.assertEqual(pod["securityContext"], {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                                                      "fsGroup": 1000, "seccompProfile": {"type": "RuntimeDefault"}})
            containers = {c["name"]: c for c in pod["containers"]}
            self.assertEqual(set(containers), {"caddy", "cert-reloader"})
            for c in containers.values():
                # The same image as llm-router-edge (and the edge proxy): Renovate moves them together.
                self.assertEqual(c["image"], edge_image)
                self.assertRegex(c["image"], r"^caddy:[\w.-]+@sha256:[0-9a-f]{64}$")
                self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                        "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]}})
                self.assertEqual({m["name"]: (m["mountPath"], m.get("readOnly", False)) for m in c["volumeMounts"]},
                                 {"caddyfile": ("/etc/caddy", True), "certs": ("/certs", True),
                                  "data": ("/data", False), "config": ("/config", False)})
                self.assertIn("limits", c["resources"])
            caddy = containers["caddy"]
            self.assertEqual(caddy["command"], ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"])
            self.assertEqual(caddy["ports"], [{"name": "https", "containerPort": 443, "protocol": "TCP"}])
            self.assertEqual(containers["cert-reloader"]["command"], ["sh", "/etc/caddy/cert-reloader.sh"])
            vols = {v["name"]: v for v in pod["volumes"]}
            self.assertEqual(vols["caddyfile"], {"name": "caddyfile", "configMap": {"name": f"{name}-caddy"}})
            self.assertEqual(vols["certs"]["secret"], {"secretName": f"{name}-cert", "defaultMode": 0o440})
            pdb = self.objs[("PodDisruptionBudget", NS, name)]["spec"]
            self.assertEqual(pdb, {"minAvailable": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": name}}})

    def test_ailab_k8s_1_proxy_pins_the_terminators_cluster_ips(self):
        # The proxy dials relay.chifor.me and router.chifor.me only at its pinned addresses; they must be these
        # terminators' ClusterIPs, or its ingress rule here admits a proxy that never reaches them.
        wrapper = yaml.safe_load((ROOT / "kubernetes/apps/relay-k8s-1/kustomization.yaml").read_text())
        if wrapper["resources"] == []:
            # Only while the wrapper declares the between-installations state (it builds nothing): the next
            # install PR lists `rendered` again and makes this check unconditional. Any other state, including a
            # missing rendered tree that the wrapper still lists, fails below.
            self.skipTest("relay-k8s-1 builds nothing between installations")
        config = json.loads(json.loads(K8S1_PROXY_CONFIG.read_text())["data"]["config.json"])
        pinned = {e["host"]: e["pinnedAddresses"] for e in config["exceptions"]}
        self.assertEqual(pinned, {public: [ip] for public, ip, *_ in ENDPOINTS.values()})
        for name, (_, ip, *_rest) in ENDPOINTS.items():
            self.assertEqual(self.objs[("Service", NS, name)]["spec"]["clusterIP"], ip)

    def test_both_terminators_admit_the_same_peers(self):
        ingress = [self.objs[("NetworkPolicy", NS, name)]["spec"]["ingress"] for name in ENDPOINTS]
        self.assertEqual(ingress[0], ingress[1])

    def test_no_manifest_here_names_one_relay_installation(self):
        # Generic since 2026-12-08: a new installation must need no edit in this tree.
        uuid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        for f in sorted(TREE.glob("*.yaml")):
            text = f.read_text(encoding="utf-8")
            self.assertIsNone(uuid.search(text), f.name)
            self.assertIsNone(re.search(r"relay-[0-9a-f]{8}-(control|s[0-9]{2})", text), f.name)

    def test_environment_cilium_allowances_are_generic_and_exact(self):
        # The labels relay-connector sets: control Namespace (namespace-role, installation id) and Pod (app, id).
        def selects(app):
            return {"matchLabels": {"app": app,
                                    "k8s:io.cilium.k8s.namespace.labels.relay.chifor.me/namespace-role": "control"},
                    "matchExpressions": [
                        {"key": "relay.chifor.me/installation-id", "operator": "Exists"},
                        {"key": "k8s:io.cilium.k8s.namespace.labels.relay.chifor.me/installation-id",
                         "operator": "Exists"}]}
        api = self.objs[("CiliumClusterwideNetworkPolicy", None, "relay-environment-agent-api-egress")]["spec"]
        self.assertEqual(api, {"endpointSelector": selects("relay-infrastructure-agent"), "egress": [{
            "toEntities": ["kube-apiserver"],
            "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}]})
        proxy = self.objs[("CiliumClusterwideNetworkPolicy", None, "relay-environment-proxy-terminators")]["spec"]
        self.assertEqual(proxy["endpointSelector"], selects("relay-egress-proxy"))
        (rule,) = proxy["egress"]
        self.assertEqual(rule["toPorts"], [{"ports": [{"port": "443", "protocol": "TCP"}]}])
        # Exactly the two terminators' Pods, each by a label its Pod template carries, in this Namespace.
        self.assertEqual(len(rule["toEndpoints"]), len(ENDPOINTS))
        for selector, name in zip(rule["toEndpoints"], ENDPOINTS):
            pod = self.objs[("Deployment", NS, name)]["spec"]["template"]["metadata"]["labels"]
            labels = dict(selector["matchLabels"])
            self.assertEqual(labels.pop("k8s:io.kubernetes.pod.namespace"), NS)
            self.assertEqual(labels, {"app.kubernetes.io/name": name})
            self.assertLessEqual(labels.items(), pod.items(), name)
        # The terminators' ingress admits the same proxies (same Namespace labels and Pod label).
        for name in ENDPOINTS:
            peers = [p for r in self.objs[("NetworkPolicy", NS, name)]["spec"]["ingress"] for p in r["from"]]
            self.assertIn({"namespaceSelector": ENV_CONTROL, "podSelector": {"matchLabels": {"app": "relay-egress-proxy"}}},
                          peers)

    def test_relay_renders_carry_the_labels_the_generic_allowances_select(self):
        # The generic selectors only work if relay-connector really sets these labels. Always check a fixture of
        # a real connector render (the label-bearing fields of the 0.18.6 be2f52b7 render), and the staged
        # render too whenever one exists (between installations the wrapper builds nothing).
        fixture = json.loads((ROOT / "scripts/tests/fixtures/relay-k8s-render-labels.json").read_text(encoding="utf-8"))
        self.check_render_labels("fixture", fixture["objects"])
        rendered = ROOT / "kubernetes/apps/relay-k8s-1/rendered"
        if rendered.is_dir():
            staged = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(rendered.glob("*.json"))]
            # .relay-render-inventory.json is the render's file inventory, not an object.
            self.check_render_labels("staged", [o for o in staged if isinstance(o, dict) and "kind" in o])

    def check_render_labels(self, label, objs):
        role = "relay.chifor.me/namespace-role"
        iid = "relay.chifor.me/installation-id"
        (control,) = [o for o in objs if o["kind"] == "Namespace" and o["metadata"]["labels"].get(role) == "control"]
        installation = control["metadata"]["labels"][iid]
        self.assertTrue(installation)
        # Slot Namespaces are never selected as control.
        self.assertTrue(all(o["metadata"]["labels"].get(role) == "slot"
                            for o in objs if o["kind"] == "Namespace" and o is not control))
        pods = {o["spec"]["template"]["metadata"]["labels"]["app"]: o for o in objs if o["kind"] == "Deployment"}
        for app in ("relay-infrastructure-agent", "relay-egress-proxy"):
            deployment = pods[app]
            self.assertEqual(deployment["metadata"]["namespace"], control["metadata"]["name"], app)
            self.assertEqual(deployment["spec"]["template"]["metadata"]["labels"].get(iid), installation, app)
        # The agent cannot write Namespace labels: its ClusterRole only reads Namespaces.
        for o in objs:
            if o["kind"] == "ClusterRole":
                for rule in o.get("rules", []):
                    if "namespaces" in rule.get("resources", []):
                        self.assertEqual(rule["verbs"], ["get"], o["metadata"]["name"])

    def test_ingress_only_from_managed_workers_of_the_slot_and_exact_egress(self):
        for name, (_, _, _, up_ns, up_labels, up_port, _) in ENDPOINTS.items():
            spec = self.objs[("NetworkPolicy", NS, name)]["spec"]
            self.assertEqual(spec["podSelector"], {"matchLabels": {"app.kubernetes.io/name": name}})
            self.assertEqual(spec["policyTypes"], ["Ingress", "Egress"])
            self.assertEqual(spec["ingress"], [{
                "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": SLOT}},
                          "podSelector": {"matchLabels": MANAGED}}],
                "ports": [{"protocol": "TCP", "port": 443}]}, {
                "from": [{"namespaceSelector": ENV_CONTROL,
                          "podSelector": {"matchLabels": {"app": "relay-egress-proxy"}}}],
                "ports": [{"protocol": "TCP", "port": 443}]}])
            self.assertEqual(spec["egress"], [
                {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": up_ns}},
                         "podSelector": {"matchLabels": up_labels}}],
                 "ports": [{"protocol": "TCP", "port": up_port}]},
                {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                         "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                 "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}])
        # Each terminator's policy selects only its own Pods: the slot's hub and Router rules stay separable.
        for name in ENDPOINTS:
            for other in ENDPOINTS:
                labels = self.objs[("Deployment", NS, other)]["spec"]["template"]["metadata"]["labels"]
                self.assertEqual(selects(self.objs[("NetworkPolicy", NS, name)]["spec"]["podSelector"], labels),
                                 name == other)

    def test_upstreams_match_the_live_relay_and_router_manifests(self):
        relay = {(d["kind"], d["metadata"]["name"]): d for d in docs(ROOT / "kubernetes/apps/apps/relay/relay.yaml")}
        edge = {(d["kind"], d["metadata"]["name"]): d for d in docs(ROOT / "kubernetes/apps/apps/llm-router/edge.yaml")}
        for svc, dep, name in ((relay[("Service", "relay")], relay[("Deployment", "relay")], "relay-hub-tls"),
                               (edge[("Service", "llm-router-edge")], edge[("Deployment", "llm-router-edge")],
                                "relay-router-tls")):
            _, _, _, up_ns, up_labels, up_port, url = ENDPOINTS[name]
            self.assertEqual(svc["metadata"]["namespace"], up_ns)
            self.assertEqual(url, f"http://{svc['metadata']['name']}.{up_ns}.svc.cluster.local:{svc['spec']['ports'][0]['port']}")
            pod_labels = dep["spec"]["template"]["metadata"]["labels"]
            self.assertTrue(selects({"matchLabels": up_labels}, pod_labels), name)
            self.assertTrue(selects({"matchLabels": svc["spec"]["selector"]}, pod_labels), name)
            # The terminator's egress port is the container port the Service's port actually targets
            # (named or numeric), so a change of either Service's targetPort fails here, not in the cluster.
            target = svc["spec"]["ports"][0]["targetPort"]
            ports = {p.get("name"): p["containerPort"]
                     for c in dep["spec"]["template"]["spec"]["containers"] for p in c.get("ports", [])}
            resolved = ports.get(target) if isinstance(target, str) else target
            self.assertIn(resolved, ports.values(), name)
            self.assertEqual(resolved, up_port, name)

    def test_additive_upstream_ingress(self):
        for key, (up_labels, name, port) in {
                ("NetworkPolicy", "relay", "relay-internal-tls-ingress"): ({"app": "relay"}, "relay-hub-tls", 8788),
                ("NetworkPolicy", "llm-router", "llm-router-edge-internal-tls-ingress"):
                    ({"app.kubernetes.io/name": "llm-router-edge"}, "relay-router-tls", 8080)}.items():
            self.assertEqual(self.objs[key]["spec"], {
                "podSelector": {"matchLabels": up_labels}, "policyTypes": ["Ingress"],
                "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": NS}},
                                       "podSelector": {"matchLabels": {"app.kubernetes.io/name": name}}}],
                             "ports": [{"protocol": "TCP", "port": port}]}]})
        # The guards next to the trusted-header settings name these extra sources.
        self.assertIn("relay-internal-tls-ingress",
                      (ROOT / "kubernetes/apps/apps/relay/network-policy.yaml").read_text(encoding="utf-8"))
        self.assertIn("llm-router-edge-internal-tls-ingress",
                      (ROOT / "kubernetes/apps/apps/llm-router/edge.yaml").read_text(encoding="utf-8"))
        self.assertIn("relay-router-tls", (ROOT / "kubernetes/apps/apps/llm-router/router.yaml").read_text(encoding="utf-8"))


class Caddyfiles(unittest.TestCase):
    @staticmethod
    def body(name: str) -> str:
        return "\n".join(line for line in (TREE / ENDPOINTS[name][2]).read_text(encoding="utf-8").splitlines()
                         if not line.startswith("#"))

    def test_one_site_one_upstream_and_header_overwrite(self):
        for name, (public, _, _, _, _, _, url) in ENDPOINTS.items():
            text = self.body(name)
            self.assertEqual(re.findall(r"^(\S+) \{$", text, re.M), [f"https://{public}:443"])
            self.assertEqual(re.findall(r"reverse_proxy (\S+)", text), [url])
            self.assertIn("\ttls /certs/tls.crt /certs/tls.key\n", text)
            self.assertIn("\t\tstrict_sni_host on\n", text)
            self.assertIn("\tadmin localhost:2019\n", text)
            self.assertIn("\tauto_https off\n", text)
            stripped = re.findall(r"^\t\trequest_header (\S+)$", text, re.M)
            self.assertEqual(stripped, STRIPPED)
            self.assertEqual(re.findall(r"^\t\t\theader_up (\S+) (\S+)$", text, re.M), HEADER_UP)
            # Both the site's access log and Caddy's default logger (http.log.error carries the request
            # of a failed upstream) drop credentials and query strings.
            self.assertIn("\tlog default {\n", text)
            for header in ("Authorization", "Proxy-Authorization", "Cookie", "X-Api-Key"):
                self.assertEqual(text.count(f"request>headers>{header} delete"), 2, header)
            self.assertEqual(text.count("request>uri regexp `\\?.*$` `?REDACTED`"), 2)
            self.assertIn("\t\toutput stdout\n", text)
            # The strip comes before the proxy in the same route.
            self.assertLess(text.index("request_header -Cf-*"), text.index("reverse_proxy"))

    def test_hub_and_router_differ_only_in_name_and_upstream(self):
        hub, router = (self.body(n) for n in ENDPOINTS)
        hub = hub.replace("relay.chifor.me", "NAME").replace(ENDPOINTS["relay-hub-tls"][6], "UPSTREAM")
        router = router.replace("router.chifor.me", "NAME").replace(ENDPOINTS["relay-router-tls"][6], "UPSTREAM")
        self.assertEqual(hub, router)

    def test_reloader_forces_a_reload_only_after_validation(self):
        text = (TREE / "cert-reloader.sh").read_text(encoding="utf-8")
        self.assertIn("caddy validate --config \"$CONFIG\" --adapter caddyfile", text)
        self.assertIn("caddy reload --force --config \"$CONFIG\" --adapter caddyfile --address localhost:2019", text)
        self.assertLess(text.index("caddy validate"), text.index("caddy reload"))


if __name__ == "__main__":
    unittest.main()
