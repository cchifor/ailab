#!/usr/bin/env python3
"""The ailab side of the NIBE heat-pump app (clusters/ai/nibe*.yaml, infrastructure/nibe-operator): who may reach its
pods (the edge proxy only, as defence in depth: the app has its own Keycloak login), where its pods may go (Keycloak
through Cloudflare; the heat pump, which no other namespace may reach), how the edge publishes it (the proxy's tunnel
listener and the app's paths alone, no Access), its Keycloak realm (listed with its client secret), what its Flux units
apply (a source pinned to one commit), which nodes its pods run on (the three the heat-pump firewall admits), that
no pod in nibe holds an API token or runs as the Helm applier, and the namespace's fence: who writes what in nibe, the
HelmRelease to the letter, no exec, foreign binding, token, ExternalSecret or NetworkPolicy (the admission guards'
CEL, evaluated), no probe or lifecycle hook in any namespace that names the heat pump, and nibe-auth out of Velero.

    python3 -m unittest scripts.tests.test_nibe_manifests

The live proof of the ingress limit is scripts/edge/nibe-ingress-check.sh, after deploy.
"""
import copy
import fnmatch
import functools
import ipaddress
import json
import posixpath
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "kubernetes/apps/infrastructure/nibe-operator"
CLUSTER = ROOT / "kubernetes/apps/clusters/ai"
EDGE = ROOT / "kubernetes/apps/apps/edge"
TUNNEL_LISTENER = "http://edge-proxy-tunnel.edge.svc.cluster.local:8080"
NS_KEY = "io.kubernetes.pod.namespace"
PORT = 8000  # the chart's container port (cchifor/nibe deploy/helm/nibe values.yaml service.targetPort)


def docs(path):
    with open(path, encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d]


def one(path, kind, name=None):
    (d,) = [d for d in docs(path) if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]
    return d


def _key(k):
    # A Cilium selector key may carry a label source (k8s:, any:); pod labels are k8s-sourced.
    for prefix in ("k8s:", "any:"):
        if k.startswith(prefix):
            return k[len(prefix):]
    return k


def matches(sel, labels):
    """Kubernetes label-selector semantics, as Cilium applies them to an identity's labels."""
    for k, v in (sel.get("matchLabels") or {}).items():
        if labels.get(_key(k)) != v:
            return False
    for e in sel.get("matchExpressions") or []:
        val, op = labels.get(_key(e["key"])), e["operator"]
        if op == "In" and val not in e["values"]:
            return False
        if op == "NotIn" and val in e["values"]:  # an absent key matches NotIn
            return False
        if op == "Exists" and val is None:
            return False
        if op == "DoesNotExist" and val is not None:
            return False
    return True


def pod(ns, name=None):
    """A pod in namespace ns, labelled app.kubernetes.io/name=name (none when name is None)."""
    labels = {NS_KEY: ns}
    if name is not None:
        labels["app.kubernetes.io/name"] = name
    return {"kind": "pod", "labels": labels}


def entity(name):
    # A reserved identity: no namespace label, so a selector requiring one never matches it.
    return {"kind": "entity", "name": name, "labels": {"reserved:" + name: ""}}


def _hits(rule, peer, port):
    ports = [int(p["port"]) for tp in rule.get("toPorts") or [] for p in tp["ports"]]
    if ports and port not in ports:
        return False
    if any(matches(s, peer["labels"]) for s in rule.get("fromEndpoints") or []):
        return True
    ents = rule.get("fromEntities") or []
    if "all" in ents:
        return True
    if peer["kind"] == "entity":
        return peer["name"] in ents or ("cluster" in ents and peer["name"] != "world")
    return "cluster" in ents


def verdict(policy, peer, port=PORT):
    """denied (an ingressDeny rule, which no other policy can override) | allowed | default-deny."""
    spec = policy["spec"]
    if any(_hits(r, peer, port) for r in spec.get("ingressDeny") or []):
        return "denied"
    if any(_hits(r, peer, port) for r in spec.get("ingress") or []):
        return "allowed"
    return "default-deny"


class IngressLimit(unittest.TestCase):
    def setUp(self):
        self.p = one(OPS / "ingress-edge-proxy-only.yaml", "CiliumNetworkPolicy")

    def test_selects_every_pod_in_nibe(self):
        self.assertEqual(self.p["metadata"]["namespace"], "nibe")
        spec = self.p["spec"]
        self.assertEqual(spec["endpointSelector"], {})  # whatever labels the chart gives its pods
        self.assertEqual(spec["enableDefaultDeny"], {"ingress": True, "egress": False})
        self.assertFalse({"egress", "egressDeny"} & set(spec), "egress is the chart's and heat-pump-egress.yaml's")

    def test_only_the_edge_proxy_and_the_kubelet_get_in(self):
        allowed = {
            "edge/edge-proxy": pod("edge", "edge-proxy"),
            "host (the kubelet's probes)": entity("host"),
        }
        for what, peer in allowed.items():
            self.assertEqual(verdict(self.p, peer), "allowed", what)
            self.assertEqual(verdict(self.p, peer, 9000), "default-deny", f"{what}: another port")
        # Every other peer is refused by a DENY, not just by default-deny: the chart's own NetworkPolicy may admit more
        # (its admitCloudflared switch, say), an allow that a deny overrides and default-deny does not.
        refused = {
            "edge/cloudflared": pod("edge", "cloudflared"),
            "edge/cloudflared-strive": pod("edge", "cloudflared-strive"),
            "edge, unlabelled": pod("edge"),
            "default, unlabelled": pod("default"),
            "default, labelled edge-proxy (namespace AND label)": pod("default", "edge-proxy"),
            "nibe itself": pod("nibe", "nibe"),
            "monitoring/prometheus": pod("monitoring", "prometheus"),
            "auth/authelia": pod("auth", "authelia"),
            "world": entity("world"),
            "remote-node": entity("remote-node"),
        }
        for what, peer in refused.items():
            self.assertEqual(verdict(self.p, peer), "denied", what)

    def test_no_deny_reaches_the_proxy_or_the_host(self):
        for peer in (pod("edge", "edge-proxy"), entity("host"), entity("kube-apiserver")):
            for port in (PORT, 9000):
                self.assertNotEqual(verdict(self.p, peer, port), "denied", peer)

    def test_every_selector_names_its_namespace(self):
        # Cilium scopes a namespaced policy's selector that names no namespace to the policy's own: a deny meant
        # for every other namespace would then cover nibe alone.
        rules = self.p["spec"]["ingress"] + self.p["spec"]["ingressDeny"]
        for sel in [s for r in rules for s in r.get("fromEndpoints") or []]:
            keys = list(sel.get("matchLabels") or {}) + [e["key"] for e in sel.get("matchExpressions") or []]
            self.assertIn(NS_KEY, [_key(k) for k in keys], sel)

    def test_the_proxy_is_what_the_policy_names(self):
        ds = one(EDGE / "proxy/daemonset.yaml", "DaemonSet", "edge-proxy")
        self.assertEqual(ds["metadata"]["namespace"], "edge")
        tpl = ds["spec"]["template"]
        self.assertEqual(tpl["metadata"]["labels"]["app.kubernetes.io/name"], "edge-proxy")
        self.assertFalse(tpl["spec"].get("hostNetwork"), "a host-network proxy would arrive as the host identity")


class HeatPumpEgress(unittest.TestCase):
    def test_every_namespace_but_nibe_is_denied_the_heat_pump(self):
        p = one(OPS / "heat-pump-egress.yaml", "CiliumClusterwideNetworkPolicy")
        spec = p["spec"]
        self.assertEqual(spec["endpointSelector"], {"matchExpressions": [
            {"key": "k8s:" + NS_KEY, "operator": "NotIn", "values": ["nibe", "tofu-controller", "tofu-controller-proof"]}]})
        # The two tofu-controller namespaces are excluded too: no cluster-wide policy may select them (ADR 0052,
        # scripts/tests/test_tofu_controller.py), and their own egress is default-deny with no route to the heat pump.
        self.assertEqual(spec["enableDefaultDeny"], {"egress": False, "ingress": False})  # subtracts only
        self.assertEqual(spec["egressDeny"], [{"toCIDR": ["192.168.30.250/32"]}])
        self.assertFalse({"egress", "ingress", "ingressDeny"} & set(spec))


class OidcEgress(unittest.TestCase):
    def setUp(self):
        self.p = one(OPS / "oidc-egress.yaml", "CiliumNetworkPolicy")

    def test_only_dns_and_keycloak_through_cloudflare(self):
        spec = self.p["spec"]
        self.assertEqual(self.p["metadata"]["namespace"], "nibe")
        self.assertEqual(spec["endpointSelector"], {})
        self.assertEqual(spec["enableDefaultDeny"], {"egress": True, "ingress": False})
        self.assertFalse({"ingress", "ingressDeny", "egressDeny"} & set(spec))
        dns, fqdn = spec["egress"]  # exactly these two rules
        self.assertEqual(dns["toEndpoints"], [{"matchLabels": {"k8s:" + NS_KEY: "kube-system", "k8s-app": "kube-dns"}}])
        self.assertEqual(len(dns["toPorts"]), 1)
        self.assertEqual(dns["toPorts"][0]["ports"], [{"port": "53", "protocol": "ANY"}])
        self.assertEqual(fqdn, {"toFQDNs": [{"matchName": "id.chifor.me"}],
                                "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]})

    def test_dns_for_exactly_the_names_the_app_resolves(self):
        # Through the DNS proxy (which feeds toFQDNs), for the issuer's host and the forms the pod's resolver asks for
        # first: the host with each search domain of a pod in nibe (ClusterFirst, ndots 5; the agent nodes add none).
        # Every name is a matchName; there is no matchPattern and no wildcard anywhere in the policy.
        env = {e["name"]: e.get("value") for e in CHART_POD["containers"][0]["env"]}
        host = urlsplit(env["NIBE_OIDC_ISSUER"]).hostname
        self.assertEqual(host, "id.chifor.me")
        self.assertFalse(env.get("NIBE_OIDC_INTERNAL_URL"))  # no in-cluster back-channel name
        self.assertFalse({"dnsPolicy", "dnsConfig", "hostAliases", "hostNetwork"} & set(CHART_POD))
        names = [host] + [f"{host}.{d}" for d in ("nibe.svc.cluster.local", "svc.cluster.local", "cluster.local")]
        rules = self.p["spec"]["egress"][0]["toPorts"][0]["rules"]
        self.assertEqual(rules, {"dns": [{"matchName": n} for n in names]})
        self.assertEqual(names, ["id.chifor.me", "id.chifor.me.nibe.svc.cluster.local", "id.chifor.me.svc.cluster.local",
                                 "id.chifor.me.cluster.local"])
        self.assertNotIn("*", json.dumps(self.p["spec"]))
        self.assertNotIn("matchPattern", json.dumps(self.p["spec"]))

    def test_it_is_the_only_dns_of_a_nibe_pod(self):
        # Cilium's DNS proxy lets every name through for a port-53 allow that lists no names, even beside the rule
        # above. So no other policy of a nibe pod allows port 53, or egress without naming its ports: the chart's
        # NetworkPolicy (networkPolicy.allowDns: false) allows the heat pump alone, and the cluster-wide policy only
        # denies.
        allows = [("chart", r, [p["port"] for p in r.get("ports") or []]) for r in CHART_NETPOL["egress"]]
        for f in sorted(OPS.glob("*.yaml")):
            for d in docs(f):
                if d["kind"] == "CiliumClusterwideNetworkPolicy":
                    self.assertFalse({"egress", "ingress"} & set(d["spec"]), f.name)
                if d["kind"] in ("NetworkPolicy", "CiliumNetworkPolicy"):
                    for r in d["spec"].get("egress") or []:
                        ports = [p["port"] for tp in r.get("toPorts") or [] for p in tp.get("ports") or []]
                        allows.append((d["metadata"]["name"], r, ports))
        for name, rule, ports in allows:
            self.assertTrue(ports, (name, rule))
        dns = [(name, rule) for name, rule, ports in allows if 53 in ports or "53" in ports]
        self.assertEqual(dns, [("nibe-oidc-egress", self.p["spec"]["egress"][0])])
        self.assertEqual(one(APP / "helmrelease.yaml", "HelmRelease", "nibe")["spec"]["values"]["networkPolicy"],
                         {"allowDns": False})

    def test_keycloak_stays_closed_to_the_cluster(self):
        # The back-channel goes through Cloudflare: Keycloak's own policy still admits only the tunnel and the proxy.
        np = one(ROOT / "kubernetes/apps/apps/keycloak/network-policy.yaml", "NetworkPolicy")
        peers = [p["podSelector"]["matchLabels"]["app.kubernetes.io/name"] for r in np["spec"]["ingress"] for p in r["from"]]
        self.assertCountEqual(peers, ["cloudflared", "edge-proxy"])


def suspended(spec):
    """Whether the Flux object with `spec` is suspended: `suspend: true`. Absent or false is resumed."""
    return spec.get("suspend") is True


def smoke_for(unit_spec):
    """The registry's smoke entries for host nibe while Flux's unit nibe has `unit_spec`: the edge's own 502 while the
    release is suspended (no Service), the app's answers once it runs; and the edge's own 404s, in both."""
    refused = [{"path": "/api/health", "status": 404}, {"path": "/openapi.json", "status": 404}]
    if suspended(unit_spec):
        return [{"path": "/", "status": 502}, {"path": "/auth/login", "status": 502}, *refused]
    return [{"path": "/", "status": 200},
            {"path": "/auth/login", "status": 303,
             "location_contains": "https://id.chifor.me/realms/nibe/protocol/openid-connect/auth"}, *refused]


# The app's paths at the commit the GitRepository nibe pins (cchifor/nibe backend/app/main.py: every route, the SPA's
# `/` and its build's /assets/<file>), which the edge passes to the app; and paths it answers 404 itself, before the app.
# A ref.commit bump restates both lists against the app's routes at the new commit, and APP_PATHS_AT with them.
APP_PATHS_AT = "b5ad34db995eca8eeec00951c673b771236d54c7"
# A signed share token as the app issues it (backend/app/share.py SHARE_TOKEN_RE): base64url claims, then the 43-character
# base64url HMAC, 48 to 1024 characters of [A-Za-z0-9_-]. The edge admits one such segment of 48 or more; the app
# refuses one it did not sign, and one over 1024.
SHARE_TOKEN = "eyJ2IjoxLCJpYXQiOjE3OTgwMDAwMDAsImV4cCI6MTc5ODAwMzYwMCwiaHJzIjoyNH0" + "_-" + "A" * 41
APP_PATHS = [
    "/", "/assets/index-D3fA9_x-.js", "/assets/index-Bq7.css",
    "/auth/login", "/auth/callback", "/auth/logout", "/auth/me",
    "/api/state", "/api/refresh", "/api/history", "/api/reports/trends", "/api/reports/export.csv", "/api/points",
    "/api/events",
    "/api/diagnostics/test", "/api/diagnostics/test/start", "/api/diagnostics/test/abort",
    "/api/ui-preferences/alarms_explorer",
    "/api/settings", "/api/settings/reset", "/api/settings/nibe", "/api/settings/nibe/reset", "/api/settings/tls-probe",
    "/api/settings/test", "/api/aidmode", "/api/smartmode", "/api/notifications",
    "/api/settings/share", "/api/settings/share/link", "/api/settings/share/revoke", "/api/settings/share/download",
    # v0.1.2: the admin history backup (the summary, the .db.gz export, the import)
    "/api/settings/history", "/api/settings/history/export", "/api/settings/history/import",
    "/share/" + SHARE_TOKEN, "/share/" + "A" * 48,
]
EDGE_404 = [
    "/api/health", "/API/Health", "/api/health/", "/api/health/x", "/api/healthz",
    "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json", "/auth/login/preview",
    "/index.html", "/favicon.ico", "/x", "/auth", "/auth/", "/auth/login/", "/auth/me/x", "/api", "/api/",
    "/api/state/", "/api/settings/other", "/api/reports/export.csvx", "/api/reports/exportXcsv", "/api/ui-preferences/",
    "/api/ui-preferences/Alarms", "/assets/", "/assets/a/b.js", "/Assets/index.js", "/api/State",
    "/api/events/", "/api/events/x", "/api/settings/share/", "/api/settings/share/other", "/api/settings/share/link/x",
    "/api/settings/history/", "/api/settings/history/x", "/api/settings/history/export/", "/api/settings/history/exportx",
    "/api/settings/history/import/", "/api/settings/history/import/x", "/api/settings/historyx",
    "/share", "/share/", "/share/" + "A" * 47, "/share/" + SHARE_TOKEN + "/", "/share/" + SHARE_TOKEN + "/x",
    "/share/" + SHARE_TOKEN + ".html", "/share/x/" + SHARE_TOKEN, "/Share/" + SHARE_TOKEN, "/SHARE/" + SHARE_TOKEN,
]


def edge_answer(host, path):
    """What the edge does with `path` on a host with routes, as render.py writes them (each `handle` in order, the
    first match wins, then routes_default): 'default' for the app, or '404'. Caddy's path_regexp is Go's RE2, which
    agrees with Python's re on these patterns."""
    for r in host["routes"]:
        if re.search(r["match"]["path_regexp"], path):
            return r["to"]
    return "default" if host["routes_default"] == "backend" else host["routes_default"]


class Edge(unittest.TestCase):
    def setUp(self):
        self.reg = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        cm = one(EDGE / "cloudflared.yaml", "ConfigMap", "cloudflared-config")
        self.rules = yaml.safe_load(cm["data"]["config.yaml"])["ingress"]

    def test_registry_host(self):
        # the owner's decision of 2027-01-01: no Access, the shape of specpulse-ai (the app's own login, uri_guard, an
        # allowlist of its paths)
        h = self.reg["hosts"]["nibe"]
        self.assertEqual({k: h[k] for k in ("exposure", "edge", "auth", "access_gated", "lan_dns", "uri_guard")},
                         {"exposure": "public", "edge": "tunnel", "auth": "native", "access_gated": False,
                          "lan_dns": False, "uri_guard": True})
        # the direct listener admits the LAN tier alone: no cluster or agent tier, no pinned name, no Authelia
        self.assertFalse({"authelia_group", "cluster_access", "cluster_dns", "agent_access", "restricted_paths",
                          "unavailable_page"} & set(h))
        self.assertEqual(h["backend"], {"url": "http://nibe.nibe.svc.cluster.local:80", "no_store": True})
        self.assertEqual(h["routes_default"], "404")
        self.assertTrue(h.get("publish", True))
        self.assertEqual(h["smoke"], smoke_for(one(CLUSTER / "nibe.yaml", "Kustomization")["spec"]))

    def test_the_smoke_follows_the_release(self):
        # suspended: no Service, so the edge answers 502; resumed: the SPA (its login page), and /auth/login starts the
        # realm's sign-in. The edge's own 404s hold in both.
        refused = [{"path": "/api/health", "status": 404}, {"path": "/openapi.json", "status": 404}]
        self.assertEqual(smoke_for({"suspend": True}), [{"path": "/", "status": 502},
                                                        {"path": "/auth/login", "status": 502}, *refused])
        for spec in ({}, {"suspend": False}):
            self.assertEqual(smoke_for(spec), [
                {"path": "/", "status": 200},
                {"path": "/auth/login", "status": 303,
                 "location_contains": "https://id.chifor.me/realms/nibe/protocol/openid-connect/auth"}, *refused])
        for entry in refused:
            self.assertEqual(edge_answer(self.reg["hosts"]["nibe"], entry["path"]), "404", entry)

    def test_the_edge_serves_only_the_apps_paths(self):
        # the lists are the app's at the pinned commit
        self.assertEqual(one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]["ref"]["commit"], APP_PATHS_AT)
        h = self.reg["hosts"]["nibe"]
        self.assertEqual([p for p in APP_PATHS if edge_answer(h, p) != "default"], [])
        self.assertEqual([p for p in EDGE_404 if edge_answer(h, p) != "404"], [])
        # every rule is anchored at both ends, and names the app or the edge's 404, never another upstream
        for r in h["routes"]:
            rx = r["match"]["path_regexp"]
            self.assertRegex(rx, r"^(\(\?i\))?\^/.*\$$", rx)
            self.assertIn(r["to"], ("default", "404"), rx)
        # the health endpoint is refused first, whatever a later rule admits
        self.assertEqual(h["routes"][0], {"match": {"path_regexp": "(?i)^/api/health(/.*)?$"}, "to": "404"})

    def test_the_app_takes_the_client_address_from_the_proxy(self):
        # The share route's per-client rate limit reads CF-Connecting-IP, which the proxy overwrites toward every backend
        # (docs/standards/edge-ingress.md 5.1), and the app honours it only from a peer in NIBE_TRUSTED_PROXY_CIDRS. The
        # proxy's pods send from the pod CIDR (the registry's cluster tier), so the rendered list covers all of it.
        env = {e["name"]: e.get("value") for e in CHART_POD["containers"][0]["env"]}
        trusted = [ipaddress.ip_network(c.strip(), strict=False) for c in env["NIBE_TRUSTED_PROXY_CIDRS"].split(",")]
        self.assertEqual(self.reg["cluster_sources"], ["10.244.0.0/16"])
        for cidr in self.reg["cluster_sources"]:
            pods = ipaddress.ip_network(cidr)
            self.assertTrue(any(n.version == pods.version and pods.subnet_of(n) for n in trusted), (cidr, trusted))
        # and nothing of 192.168.0.0/16 (the LAN, the nodes' own addresses): a client there reaches the app only through
        # the proxy, which sets the header itself
        lan = ipaddress.ip_network("192.168.0.0/16")
        self.assertFalse(any(n.version == 4 and n.overlaps(lan) for n in trusted), trusted)

    def test_the_proxy_holds_the_routes_on_both_listeners(self):
        # the generated Caddyfile: each of nibe's two handlers (the tunnel listener and the direct one) stores nothing,
        # refuses unsafe URIs before routing, answers the health endpoint 404 itself, proxies only the allowlist and
        # answers 404 otherwise; on the direct listener it admits the LAN tier (@not_lan), no wider
        text = (EDGE / "proxy/Caddyfile").read_text(encoding="utf-8")
        blocks = []
        for m in re.finditer(r"\n(\t+)handle @h_nibe \{\n", text):
            end = text.index(f"\n{m.group(1)}}}\n", m.end())
            blocks.append(text[m.end():end])
        self.assertEqual(len(blocks), 2, "a nibe handler on the tunnel listener and on the direct one")
        for b in blocks:
            self.assertIn('header >Cache-Control "no-store"', b)
            self.assertIn("respond @uri_unsafe 404", b)
            self.assertLess(b.index("respond @uri_unsafe 404"), b.index("handle @rt_nibe_0 {"))
            self.assertRegex(b, r"handle @rt_nibe_0 \{\n\t+respond 404\n")
            self.assertEqual(b.count("reverse_proxy http://nibe.nibe.svc.cluster.local:80"), len(self.reg["hosts"]["nibe"]["routes"]) - 1)
            self.assertRegex(b, r"\n\t+handle \{\n\t+respond 404\n\t+\}\n\t+\}$")  # the last handler, then route's end
            self.assertNotIn("edge_authelia", b)
        self.assertEqual(sum("respond @not_lan 403" in b for b in blocks), 1)
        self.assertFalse(any("@not_admin" in b or "_or_cluster" in b or "_or_agent" in b for b in blocks))

    def test_no_authelia(self):
        conf = (ROOT / "kubernetes/apps/apps/auth/configuration.yml").read_text(encoding="utf-8")
        self.assertNotIn("nibe.chifor.me", conf)
        text = (EDGE / "proxy/Caddyfile").read_text(encoding="utf-8")
        start = text.index("http://:8080 {")
        tunnel = text[start:text.index("\n}\n", start)]
        block = tunnel[tunnel.index("\t\thandle @h_nibe {"):]
        block = block[:block.index("\n\t\t}\n")]
        self.assertNotIn("edge_authelia", block)
        self.assertIn("reverse_proxy http://nibe.nibe.svc.cluster.local:80", block)

    def test_tunnel_route_is_the_proxy(self):
        mine = [r for r in self.rules if "nibe" in str(r.get("hostname", ""))]
        self.assertEqual(mine, [{"hostname": "nibe.chifor.me", "service": TUNNEL_LISTENER}])
        self.assertLess(self.rules.index(mine[0]), len(self.rules) - 1)
        self.assertEqual(self.rules[-1], {"service": "http_status:404"})

    def test_realm_on_both_paths_to_keycloak(self):
        kc = "http://keycloak.keycloak.svc.cluster.local:80"
        self.assertIn({"hostname": "id.chifor.me", "path": "^/realms/nibe(/|$)", "service": kc}, self.rules)
        self.assertIn({"match": {"path_regexp": "^/realms/nibe(/|$)"}, "to": "default"}, self.reg["hosts"]["id"]["routes"])

    def test_no_access_app(self):
        # the owner's decision of 2027-01-01: no Cloudflare Access application for nibe in the module, under any
        # resource or map key, and its record waits on none; the record is a proxied CNAME (through Cloudflare)
        for tf in sorted((ROOT / "kubernetes/infra/cloudflare").glob("*.tf")):
            self.assertNotRegex(tf.read_text(encoding="utf-8"), r"\bnibe\b", tf.name)
        rec = json.loads((ROOT / "kubernetes/edge/dns-records.json").read_text(encoding="utf-8"))
        self.assertEqual({k: rec["records"]["nibe"][k] for k in ("type", "proxied")}, {"type": "CNAME", "proxied": True})


KEYCLOAK = ROOT / "kubernetes/apps/apps/keycloak"
BOOTSTRAP = ROOT / "kubernetes/apps/nibe-bootstrap"
PLACEHOLDER = "${NIBE_OIDC_CLIENT_SECRET}"


NIBE_AUTH_KEYS = {"NIBE_OIDC_CLIENT_SECRET", "NIBE_SESSION_SECRET", "NIBE_SETTINGS_ENCRYPTION_KEY"}
DEPLOY_KEY_KEYS = {"identity", "known_hosts"}  # what the GitRepository's SSH secretRef reads


def bootstrap_listed(root=BOOTSTRAP):
    """The `resources` of kubernetes/apps/nibe-bootstrap, each path normalised (./nibe-auth.sops.yaml is
    nibe-auth.sops.yaml)."""
    k = yaml.safe_load((root / "kustomization.yaml").read_text(encoding="utf-8")) or {}
    return {posixpath.normpath(p) for p in k.get("resources") or [] if isinstance(p, str)}


def realm_nibe_imported(files):
    """Whether the keycloak-realms generator's `files` import realm nibe. A kustomize entry is `path` or `key=path`; it
    imports the realm when its key or its path names realm-nibe.json, or when the file holds the client-secret
    placeholder of realm nibe (a copy under another name)."""
    for entry in files:
        key, sep, path = entry.partition("=")
        if not sep:
            key, path = "", key
        target = KEYCLOAK / path
        if "realm-nibe.json" in (key, Path(path).name) or (
                target.is_file() and PLACEHOLDER in target.read_text(encoding="utf-8")):
            return True
    return False


def realm_nibe_staged_listed(files):
    """Whether the keycloak-realms generator's `files` list the staged file itself: an entry whose path, normalised, is
    realm-nibe.json in apps/keycloak, under its own name or a key=path key that ends in .json. The positive evidence of
    activation; realm_nibe_imported is the broad detection, for the prerequisites."""
    for entry in files:
        key, sep, path = entry.partition("=")
        if not sep:
            key, path = "", key
        if (posixpath.normpath(posixpath.join("apps/keycloak", path)) == "apps/keycloak/realm-nibe.json"
                and (not sep or key.endswith(".json"))):
            return True
    return False


def _strings(node):
    """Every string of a parsed YAML or JSON document, keys and values, in document order."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        yield node


REALM_NIBE = re.compile(r'realm-nibe\.json|\$\{NIBE_OIDC_CLIENT_SECRET\}|"realm"\s*:\s*"nibe"')


def _realm_nibe_mapping(node):
    """Whether a parsed YAML or JSON document holds a mapping with `realm: nibe`, at any depth."""
    if isinstance(node, dict):
        return node.get("realm") == "nibe" or any(_realm_nibe_mapping(v) for v in node.values())
    if isinstance(node, list):
        return any(_realm_nibe_mapping(v) for v in node)
    return False


def _json(text):
    """[the JSON value of `text`], or None when `text` is not JSON."""
    try:
        return [json.loads(text)]
    except ValueError:
        return None


def _yaml(text):
    """The YAML documents of `text`, or None when it is not YAML."""
    try:
        return list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        return None


def _embedded(documents):
    """The JSON values written as strings in parsed `documents` (a ConfigMap's data, a generator's literal
    `key=value`): each string that reads as a JSON object or list, whole or after its first `=`."""
    values = []
    for s in _strings(documents):
        for candidate in (s, s.partition("=")[2]):
            if candidate.lstrip()[:1] in ("{", "["):
                values += _json(candidate) or []
    return values


def realm_nibe_elsewhere(root=KEYCLOAK):
    """The files under `root` (apps/keycloak) that name realm-nibe.json, hold realm nibe's client-secret placeholder or
    declare realm nibe, other than realm-nibe.json itself and the keycloak-realms generator of kustomization.yaml:
    another generator, a ConfigMap, a patch, a copy. Every file is also read parsed, whatever its name: as JSON first
    (PyYAML refuses some valid JSON, a tab-indented copy for example), then as YAML, whose comments do not count; and
    each string in it that is JSON (a ConfigMap's data, a generator's literal) is parsed too. A mapping `realm: nibe`
    at any depth of any of these counts. A .json, .yaml or .yml file that parses as neither is reported as well: it
    fails closed. It finds realm nibe declared elsewhere by mistake, in these forms; a realm written in any other form
    (encoded, or split across keys) is outside what it reads, and review holds that."""
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path == root / "realm-nibe.json":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        documents = _json(text)
        if documents is None:
            documents = _yaml(text)
            if documents is None and path.suffix.lower() in (".json", ".yaml", ".yml"):
                found.append(path.relative_to(root).as_posix())  # unreadable: refused, not skipped
                continue
            if documents is not None:
                if path == root / "kustomization.yaml":
                    for d in documents:  # the generator's `files` alone, which realm_nibe_imported reads
                        for g in (d.get("configMapGenerator") or []) if isinstance(d, dict) else []:
                            if isinstance(g, dict) and g.get("name") == "keycloak-realms":
                                g.pop("files", None)
                text = "\n".join(_strings(documents))
        if REALM_NIBE.search(text) or _realm_nibe_mapping(documents) or _realm_nibe_mapping(_embedded(documents)):
            found.append(path.relative_to(root).as_posix())
    return found


def keycloak_realms_files(root=KEYCLOAK):
    """The `files` of the one keycloak-realms generator of apps/keycloak (ValueError unless there is exactly one)."""
    gen = yaml.safe_load((root / "kustomization.yaml").read_text(encoding="utf-8")).get("configMapGenerator") or []
    (files,) = [g.get("files") or [] for g in gen if g.get("name") == "keycloak-realms"]
    return files


def realm_nibe_listed(root=KEYCLOAK):
    """Whether Keycloak is given realm nibe: listed in the keycloak-realms generator's files, or present anywhere else
    under apps/keycloak, its `literals` included (which test_realm_nibe_only_in_its_generator refuses as well)."""
    return realm_nibe_imported(keycloak_realms_files(root)) or bool(realm_nibe_elsewhere(root))


def encrypted(value):
    """Whether `value` is a SOPS leaf, ENC[...]."""
    return isinstance(value, str) and value.startswith("ENC[") and value.endswith("]")


def sops_problems(d, keys=None):
    """What keeps the Secret document `d` from SOPS's form: [] when it carries a `sops` block with a `mac` and age
    entries, each with an age1... recipient and its encrypted data key, and each stringData/data value (of `keys` alone,
    when given) is an ENC[...] leaf."""
    block = d.get("sops")
    age = block.get("age") if isinstance(block, dict) else None
    recipients = isinstance(age, list) and bool(age) and all(
        isinstance(r, dict) and isinstance(r.get("recipient"), str) and r["recipient"].startswith("age1")
        and isinstance(r.get("enc"), str) and r["enc"] for r in age)
    problems = [] if isinstance(block, dict) and encrypted(block.get("mac")) and recipients else [
        "no sops block with a mac and an age recipient"]
    for field in ("stringData", "data"):
        for key, value in (d.get(field) or {}).items():
            if (keys is None or key in keys) and not encrypted(value):
                problems.append(f"{field}.{key} is not an ENC[...] value")
    return problems


def sops_keys(path, name):
    """The stringData/data key names of Secret `name` in the SOPS file `path` that hold ENC[...] values: none when the
    file is missing or has no sops block, and never the name of a plaintext value."""
    if not path.exists():
        return set()
    for d in docs(path):
        if d.get("kind") == "Secret" and d["metadata"]["name"] == name:
            if sops_problems({"sops": d.get("sops")}):
                return set()
            return {k for f in ("stringData", "data") for k, v in (d.get(f) or {}).items() if encrypted(v)}
    return set()


class KeycloakRealm(unittest.TestCase):
    def setUp(self):
        self.realm = json.loads((KEYCLOAK / "realm-nibe.json").read_text(encoding="utf-8"))
        self.realms = keycloak_realms_files()

    def test_realm_settings(self):
        r = self.realm
        self.assertEqual(r["realm"], "nibe")
        self.assertIs(r["registrationAllowed"], False)  # the owner creates their own admin user
        self.assertIs(r["bruteForceProtected"], True)
        self.assertEqual(sorted(x["name"] for x in r["roles"]["realm"]), ["admin", "viewer"])
        self.assertFalse({"users", "federatedUsers", "identityProviders"} & set(r), "no users or brokers in git")

    def test_client(self):
        (c,) = self.realm["clients"]
        self.assertEqual(c["clientId"], "nibe")
        self.assertIs(c["publicClient"], False)
        self.assertEqual(c["clientAuthenticatorType"], "client-secret")
        self.assertEqual(c["secret"], PLACEHOLDER)  # never a value
        self.assertEqual(c["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertEqual(c["redirectUris"], ["https://nibe.chifor.me/auth/callback"])
        self.assertEqual(c["webOrigins"], ["https://nibe.chifor.me"])
        self.assertEqual((c["standardFlowEnabled"], c["implicitFlowEnabled"], c["directAccessGrantsEnabled"],
                          c["serviceAccountsEnabled"]), (True, False, False, False))

    def test_no_secret_value_anywhere(self):
        text = (KEYCLOAK / "realm-nibe.json").read_text(encoding="utf-8")
        self.assertEqual(text.count('"secret"'), 1)
        self.assertNotRegex(text, r'"(password|value|hashedSaltedValue)"\s*:')

    def test_the_tripwire_reads_every_form_of_a_generator_entry(self):
        for files, want in ((["realm-relay.json", "realm-llm-router.json"], False), (["x.json=realm-relay.json"], False),
                            (["realm-nibe.json"], True), (["realm-nibe.json=realm-nibe.json"], True),
                            (["nibe.json=realm-nibe.json"], True), (["./realm-nibe.json"], True),
                            (["realm-nibe.json=realm-relay.json"], True), (["a.json=../keycloak/realm-nibe.json"], True)):
            with self.subTest(files=files):
                self.assertIs(realm_nibe_imported(files), want)
        # the positive evidence of activation: the staged file itself, not another file under its name
        for files, want in ((["realm-relay.json", "realm-llm-router.json"], False), (["x.json=realm-relay.json"], False),
                            (["realm-nibe.json"], True), (["realm-nibe.json=realm-nibe.json"], True),
                            (["nibe.json=realm-nibe.json"], True), (["./realm-nibe.json"], True),
                            (["a.json=../keycloak/realm-nibe.json"], True), (["realm-nibe.json=realm-relay.json"], False),
                            (["x.txt=realm-nibe.json"], False), (["x/realm-nibe.json"], False)):
            with self.subTest(staged=files):
                self.assertIs(realm_nibe_staged_listed(files), want)

    def test_realm_nibe_only_in_its_generator(self):
        # The tripwire above reads the keycloak-realms generator. Everywhere else under apps/keycloak, realm-nibe.json,
        # its placeholder and a realm named nibe are refused: another generator, a plain ConfigMap, a copy.
        self.assertEqual(realm_nibe_elsewhere(), [])
        realm = (KEYCLOAK / "realm-nibe.json").read_text(encoding="utf-8")

        def generator(kind, entry):
            def change(root):
                k = yaml.safe_load((root / "kustomization.yaml").read_text(encoding="utf-8"))
                k.setdefault(kind, []).append({"name": "x", "files": [entry]})
                (root / "kustomization.yaml").write_text(yaml.safe_dump(k), encoding="utf-8")
            return change

        def in_keycloak_realms(field, entry):
            def change(root):
                k = yaml.safe_load((root / "kustomization.yaml").read_text(encoding="utf-8"))
                [g for g in k["configMapGenerator"] if g["name"] == "keycloak-realms"][0].setdefault(field, []).append(entry)
                (root / "kustomization.yaml").write_text(yaml.safe_dump(k), encoding="utf-8")
            return change

        def write(name, text):
            def change(root):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            return change

        configmap = yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x"},
                                    "data": {"realm.json": realm}})
        escaped = realm.replace('"realm": "nibe"', '"realm": "ni\\u0062e"').replace(PLACEHOLDER, "x")
        self.assertNotIn('"realm": "nibe"', escaped)
        self.assertEqual(json.loads(escaped)["realm"], "nibe")
        # the same, indented with tabs: valid JSON that PyYAML refuses
        tabbed = json.dumps(json.loads(escaped), indent="\t").replace('"realm": "nibe"', '"realm": "ni\\u0062e"')
        self.assertNotIn('"realm": "nibe"', tabbed)
        self.assertEqual(json.loads(tabbed)["realm"], "nibe")
        with self.assertRaises(yaml.YAMLError):
            list(yaml.safe_load_all(tabbed))
        escaped_configmap = yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x"},
                                            "data": {"realm.json": escaped}})
        cases = {
            "another configMapGenerator": (generator("configMapGenerator", "realm-nibe.json"), ["kustomization.yaml"]),
            "another, under another key": (generator("configMapGenerator", "x.json=realm-nibe.json"),
                                           ["kustomization.yaml"]),
            "a secretGenerator": (generator("secretGenerator", "realm-nibe.json"), ["kustomization.yaml"]),
            "a plain ConfigMap": (write("realms.yaml", configmap), ["realms.yaml"]),
            "a copy of the file": (write("copy.json", realm), ["copy.json"]),
            "a copy without the placeholder": (write("copy.json", realm.replace(PLACEHOLDER, "x")), ["copy.json"]),
            # parsed mappings: the realm in a file named .yaml, or with its name escaped, or as YAML
            "a copy named .yaml, without the placeholder": (write("copy.yaml", realm.replace(PLACEHOLDER, "x")),
                                                            ["copy.yaml"]),
            "a copy with the realm's name escaped": (write("copy.json", escaped), ["copy.json"]),
            "the same, indented with tabs": (write("copy.json", tabbed), ["copy.json"]),
            "the same, named .JSON": (write("copy.JSON", tabbed), ["copy.JSON"]),
            "the same, named .txt": (write("copy.txt", escaped), ["copy.txt"]),
            "a ConfigMap whose data holds it": (write("realms.yaml", escaped_configmap), ["realms.yaml"]),
            "a literal of keycloak-realms that holds it": (
                in_keycloak_realms("literals", "x.json=" + escaped.replace("\n", "")), ["kustomization.yaml"]),
            # a file that does not parse is refused, not skipped
            "a .json that is not JSON": (write("broken.json", "{"), ["broken.json"]),
            "a .yaml that is not YAML": (write("broken.yaml", "a: [\n"), ["broken.yaml"]),
            "a YAML mapping realm: nibe": (write("x.yaml", yaml.safe_dump({"spec": {"realm": "nibe"}})), ["x.yaml"]),
            "the placeholder alone": (write("x.yaml", yaml.safe_dump({"data": {"s": PLACEHOLDER}})), ["x.yaml"]),
            "in a subdirectory": (write("sub/realm.json", realm), ["sub/realm.json"]),
            # keycloak-realms itself: only its `files` are the tripwire's; its literals are read here
            "a literal of keycloak-realms": (in_keycloak_realms("literals", "realm-nibe.json=" + realm.replace("\n", "")),
                                             ["kustomization.yaml"]),
            "a literal naming it": (in_keycloak_realms("literals", "realm-nibe.json=x"), ["kustomization.yaml"]),
            "a literal with the placeholder": (in_keycloak_realms("literals", "nibe.json=" + PLACEHOLDER),
                                               ["kustomization.yaml"]),
            # controls: the generator's own `files` are the tripwire's, and comments are not read
            "listed in keycloak-realms": (in_keycloak_realms("files", "realm-nibe.json"), []),
            "a comment": (write("note.yaml", "# realm-nibe.json " + PLACEHOLDER + "\nkind: ConfigMap\n"), []),
        }
        def unlisted(root):  # the tree before activation, also once realm-nibe.json is listed
            k = yaml.safe_load((root / "kustomization.yaml").read_text(encoding="utf-8"))
            g = [g for g in k["configMapGenerator"] if g["name"] == "keycloak-realms"][0]
            g["files"] = [f for f in g["files"] if not realm_nibe_imported([f])]
            (root / "kustomization.yaml").write_text(yaml.safe_dump(k), encoding="utf-8")

        for what, (change, want) in cases.items():
            with self.subTest(what), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "keycloak"
                shutil.copytree(KEYCLOAK, root)
                unlisted(root)
                self.assertEqual(realm_nibe_elsewhere(root), [])
                self.assertIs(realm_nibe_listed(root), False)
                change(root)
                self.assertEqual(realm_nibe_elsewhere(root), want)
                # anywhere but a comment, Keycloak is given the realm: its secret's prerequisites hold
                self.assertIs(realm_nibe_listed(root), what != "a comment")

    def test_the_secrets_in_git_are_sops_encrypted(self):
        # nibe-auth and nibe-deploy-key wherever a manifest declares them, and keycloak-secrets' NIBE_OIDC_CLIENT_SECRET
        # once it is there: a sops block (mac, age recipients) and ENC[...] values.
        for path, d in nibe_auth_declarations() + nibe_auth_declarations(name="nibe-deploy-key"):
            with self.subTest(str(path)):
                self.assertEqual(sops_problems(d), [])
        kc = KEYCLOAK / "keycloak-secrets.sops.yaml"
        if kc.exists():
            (secret,) = [d for d in docs(kc) if d.get("kind") == "Secret" and d["metadata"]["name"] == "keycloak-secrets"]
            self.assertEqual(sops_problems(secret, keys={"NIBE_OIDC_CLIENT_SECRET"}), [])

    def test_the_sops_form_check(self):
        enc = "ENC[AES256_GCM,data:eA==,iv:eA==,tag:eA==,type:str]"
        good = {"kind": "Secret", "metadata": {"name": "nibe-auth"}, "stringData": dict.fromkeys(NIBE_AUTH_KEYS, enc),
                "sops": {"mac": enc, "age": [{"recipient": "age1x", "enc": "x"}]}}
        self.assertEqual(sops_problems(good), [])
        cases = {
            "no sops block": lambda d: d.pop("sops"),
            "a block without a mac": lambda d: d["sops"].pop("mac"),
            "a block without an age recipient": lambda d: d["sops"].update(age=[]),
            "an age entry without a recipient": lambda d: d["sops"].update(age=[{}]),
            "an age entry without its key": lambda d: d["sops"]["age"][0].pop("enc"),
            "a recipient that is not age's": lambda d: d["sops"]["age"][0].update(recipient="x"),
            "a second entry without a recipient": lambda d: d["sops"]["age"].append({"enc": "x"}),
            "a plaintext mac": lambda d: d["sops"].update(mac="x"),
            "a plaintext value": lambda d: d["stringData"].update(NIBE_SESSION_SECRET="x"),
            "a plaintext data value": lambda d: d.update(data={"NIBE_SESSION_SECRET": "eA=="}),
            "an ENC[ prefix alone": lambda d: d["stringData"].update(NIBE_SESSION_SECRET="ENC[x"),
            "a number": lambda d: d["stringData"].update(NIBE_SESSION_SECRET=1),
        }
        for what, change in cases.items():
            d = copy.deepcopy(good)
            change(d)
            with self.subTest(what):
                self.assertNotEqual(sops_problems(d), [])
        plain = copy.deepcopy(good)
        plain["stringData"]["NIBE_SESSION_SECRET"] = "x"
        self.assertEqual(sops_problems(plain, keys={"NIBE_OIDC_CLIENT_SECRET"}), [])  # another key's value
        self.assertNotEqual(sops_problems(plain, keys={"NIBE_SESSION_SECRET"}), [])
        # sops_keys names only encrypted values, and nothing of a file without the block
        with tempfile.TemporaryDirectory() as tmp:
            for what, d, want in (("good", good, NIBE_AUTH_KEYS), ("plain", plain, NIBE_AUTH_KEYS - {"NIBE_SESSION_SECRET"}),
                                  ("no block", {k: v for k, v in good.items() if k != "sops"}, set())):
                path = Path(tmp) / f"{what}.sops.yaml"
                path.write_text(yaml.safe_dump(d), encoding="utf-8")
                with self.subTest(sops_keys=what):
                    self.assertEqual(sops_keys(path, "nibe-auth"), want)
            self.assertEqual(sops_keys(Path(tmp) / "missing.sops.yaml", "nibe-auth"), set())

    def test_imported_only_with_its_secret(self):
        # Listing the realm (under any key or path) without NIBE_OIDC_CLIENT_SECRET in Keycloak's Secret would import
        # the literal placeholder as the client secret, and the import never revisits a realm. The app's copy must be
        # there too, with the app's other two keys, and Keycloak's container takes the variable by a required
        # secretKeyRef (no `optional`), so the pod does not start without it.
        # This sees key NAMES only (the values are encrypted). That both copies hold the same value is checked at
        # activation, by comparing their digests (the PR's activation step): that comparison is the real check.
        # Listed means anywhere under apps/keycloak, a literal of the generator included (realm_nibe_listed).
        if not realm_nibe_listed():
            return
        self.assertIn("NIBE_OIDC_CLIENT_SECRET", sops_keys(KEYCLOAK / "keycloak-secrets.sops.yaml", "keycloak-secrets"))
        self.assertLessEqual(NIBE_AUTH_KEYS, sops_keys(BOOTSTRAP / "nibe-auth.sops.yaml", "nibe-auth"))
        self.assertIn("nibe-auth.sops.yaml", bootstrap_listed())
        (kc,) = one(KEYCLOAK / "keycloak.yaml", "Deployment")["spec"]["template"]["spec"]["containers"]
        refs = [e.get("valueFrom", {}).get("secretKeyRef") for e in kc.get("env") or []
                if e["name"] == "NIBE_OIDC_CLIENT_SECRET"]
        self.assertEqual(len(refs), 1, "Keycloak's container takes NIBE_OIDC_CLIENT_SECRET by one secretKeyRef")
        self.assertEqual({k: v for k, v in (refs[0] or {}).items() if k != "optional"},
                         {"name": "keycloak-secrets", "key": "NIBE_OIDC_CLIENT_SECRET"})
        self.assertIsNot((refs[0] or {}).get("optional"), True)


APP = ROOT / "kubernetes/apps/nibe"


class FluxUnit(unittest.TestCase):
    """The qnap-csi pattern: the HelmRelease is this repo's, the app's repository gives the chart and its values files."""

    def test_the_unit_applies_this_repo(self):
        ks = one(CLUSTER / "nibe.yaml", "Kustomization")["spec"]
        self.assertEqual(ks["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertEqual(ks["path"], "./kubernetes/apps/nibe")
        self.assertNotIn("serviceAccountName", ks)  # applied as Flux, from main: no identity of the app's
        self.assertNotIn("decryption", ks)
        self.assertEqual(ks["dependsOn"], [{"name": "nibe-operator"}, {"name": "nibe-git-auth"}])
        auth = one(CLUSTER / "nibe-git-auth.yaml", "Kustomization")["spec"]
        self.assertEqual(auth["decryption"], {"provider": "sops", "secretRef": {"name": "sops-age"}})
        self.assertEqual(auth["dependsOn"], [{"name": "nibe-operator"}])  # nibe-auth lands in the nibe namespace

    def test_the_namespace_is_there_before_the_bootstrap(self):
        # nibe-auth is applied into namespace nibe by nibe-git-auth. The namespace has one owner, the live unit
        # nibe-operator (namespace.yaml), which nibe-git-auth waits for; the bootstrap declares no Namespace.
        op = one(CLUSTER / "nibe-operator.yaml", "Kustomization")["spec"]
        self.assertFalse(suspended(op))
        self.assertEqual(op["path"], "./kubernetes/apps/infrastructure/nibe-operator")
        self.assertIn("namespace.yaml", yaml.safe_load((OPS / "kustomization.yaml").read_text(encoding="utf-8"))["resources"])
        self.assertEqual(one(OPS / "namespace.yaml", "Namespace")["metadata"]["name"], "nibe")
        self.assertIn({"name": "nibe-operator"}, one(CLUSTER / "nibe-git-auth.yaml", "Kustomization")["spec"]["dependsOn"])
        for path in sorted(bootstrap_listed()):
            with self.subTest(path):
                self.assertEqual([d for d in docs(BOOTSTRAP / path) if d.get("kind") == "Namespace"], [])
        for path, d in nibe_auth_declarations(BOOTSTRAP):
            self.assertEqual(d["metadata"].get("namespace"), "nibe", path)

    def test_the_sops_blocks_have_the_layout_flux_decrypts(self):
        # The sops block of each bootstrap file and of keycloak-secrets has the key set that sops 3.10 and later writes,
        # which every other file those versions wrote under kubernetes/apps has (Flux decrypts them): age,
        # encrypted_regex, lastmodified, mac, version. encrypted_regex is .sops.yaml's rule for *.sops.yaml.
        def block(path):
            return [d.get("sops") for d in docs(path) if isinstance(d, dict) and d.get("sops")][0]

        def newer(v):
            return tuple(int(x) for x in str(v).split(".")[:2]) >= (3, 10)

        others = {frozenset(block(p)) for p in (ROOT / "kubernetes/apps").rglob("*.sops.yaml")
                  if p.parent not in (BOOTSTRAP, KEYCLOAK) and newer(block(p).get("version", "0"))}
        self.assertEqual(others, {frozenset({"age", "encrypted_regex", "lastmodified", "mac", "version"})})
        for path in [BOOTSTRAP / p for p in sorted(bootstrap_listed())] + [KEYCLOAK / "keycloak-secrets.sops.yaml"]:
            with self.subTest(path.name):
                b = block(path)
                self.assertIn(frozenset(b), others)
                self.assertEqual(b["encrypted_regex"], "^(data|stringData)$")
                for entry in b["age"]:
                    self.assertEqual(set(entry), {"recipient", "enc"})

    def test_the_suspends_follow_the_activation(self):
        # PR #3034, Order: step 3 lists nibe-auth and the deploy key, lists realm-nibe.json with its secret, and resumes
        # nibe-git-auth; step 5 resumes the GitRepository nibe and the Kustomization nibe together, with the smoke
        # entries (Edge.test_registry_host). Step 3 merges before step 5. This reads the state of the tree, not the
        # order of the PRs: each suspend is tied to what its step adds, so the activation PRs change the suspends and
        # these pass unchanged.
        ks = one(CLUSTER / "nibe.yaml", "Kustomization")["spec"]
        src = one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]
        auth = one(CLUSTER / "nibe-git-auth.yaml", "Kustomization")["spec"]
        for what, spec in (("Kustomization nibe", ks), ("GitRepository nibe", src), ("nibe-git-auth", auth)):
            self.assertIsInstance(spec.get("suspend", False), bool, what)  # a boolean (not 1 or "true"), or absent
        listed = bootstrap_listed()
        self.assertIs(suspended(auth), "nibe-auth.sops.yaml" not in listed,
                      "nibe-git-auth is resumed in the PR that lists nibe-auth")
        if not suspended(auth):  # step 3: the Secret nibe-git-auth applies is the app's own, in nibe
            (secret,) = [d for d in docs(BOOTSTRAP / "nibe-auth.sops.yaml")
                         if d.get("kind") == "Secret" and d["metadata"]["name"] == "nibe-auth"]
            self.assertEqual(secret["metadata"].get("namespace"), "nibe")
        self.assertIs(suspended(src), suspended(ks), "the GitRepository nibe and the Kustomization nibe resume together")
        if suspended(ks):
            return
        self.assertFalse(suspended(auth), "the app is resumed after nibe-git-auth")
        self.assertLessEqual({"nibe-auth.sops.yaml", "nibe-deploy-key.sops.yaml"}, listed,
                             "the app is resumed with both bootstrap Secrets listed")
        (key,) = [d for d in docs(BOOTSTRAP / "nibe-deploy-key.sops.yaml")
                  if d.get("kind") == "Secret" and d["metadata"]["name"] == "nibe-deploy-key"]
        self.assertEqual(key["metadata"].get("namespace"), "flux-system")  # beside the GitRepository nibe
        self.assertEqual(sops_problems(key), [])
        self.assertLessEqual(DEPLOY_KEY_KEYS, sops_keys(BOOTSTRAP / "nibe-deploy-key.sops.yaml", "nibe-deploy-key"))
        # the staged realm-nibe.json itself is listed in its generator's files (not another file under its name);
        # KeycloakRealm.test_imported_only_with_its_secret then holds its secret's prerequisites
        self.assertTrue(realm_nibe_staged_listed(keycloak_realms_files()), "the app is resumed with realm nibe listed")

    def test_the_source_ships_only_the_chart(self):
        src = one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]
        self.assertEqual(src["secretRef"], {"name": "nibe-deploy-key"})
        self.assertEqual(src["ignore"].split("\n")[:4], ["/*", "!/deploy/", "/deploy/*", "!/deploy/helm/"])

    def test_the_source_is_pinned(self):
        # Suspended until activation (test_the_suspends_follow_the_activation), and pinned to one commit: every app
        # version that reaches the heat pump's one admitted workload comes through a PR here. With `branch` too, the
        # commit must be on main.
        src = one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]
        self.assertEqual(sorted(src["ref"]), ["branch", "commit"])  # no tag, semver or name to follow instead
        self.assertEqual(src["ref"]["branch"], "main")
        self.assertRegex(src["ref"]["commit"], r"^[0-9a-f]{40}$")

    def test_the_chart_copies_are_of_the_pinned_commit(self):
        # The render step of every ref.commit bump: the fence tests below prove the chart as CHART_POD and CHART_NETPOL
        # copy it, so a bump that does not re-render (and update CHART_RENDERED_AT) fails here.
        self.assertEqual(one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]["ref"]["commit"], CHART_RENDERED_AT)
        self.assertEqual(CHART_POD["serviceAccountName"], "nibe")
        self.assertRegex(CHART_POD["containers"][0]["image"], r"^registry\.chifor\.me/nibe/nibe@sha256:[0-9a-f]{64}$")
        values = one(APP / "helmrelease.yaml", "HelmRelease", "nibe")["spec"]["values"]
        for field in ("nodeSelector", "affinity", "tolerations"):  # the inline values reach the render
            self.assertEqual(CHART_POD[field], values[field], field)
        self.assertEqual(values["networkPolicy"], {"allowDns": False})  # and so the render has no DNS egress
        env = {e["name"]: e.get("value") for e in CHART_POD["containers"][0]["env"]}
        self.assertEqual(env["NIBE_ALLOW_WRITES"], str(values.get("config", {}).get("allowWrites", False)).lower())
        # as the API server defaults it (server_defaults, as verdicts() reads it): a port without a protocol is TCP
        egress = server_defaults(thing("NetworkPolicy", "nibe", spec=CHART_NETPOL))["spec"]["egress"]
        self.assertEqual(egress, [{"to": [{"ipBlock": {"cidr": "192.168.30.250/32"}}],
                                   "ports": [{"protocol": "TCP", "port": 8443}]}])

    def test_the_write_switch_is_the_only_write_value_here(self):
        # The one write value this repo may set is the switch, a boolean, on or off (no config: the values files' false).
        # Whichever it is, the render's copy follows it, the rate limit and the safety confirmations stay the values
        # files', and while writes are on the runbook records the owner's words.
        values = one(APP / "helmrelease.yaml", "HelmRelease", "nibe")["spec"]["values"]
        config = values.get("config", {})
        self.assertLessEqual(set(config), {"allowWrites"})
        on = config.get("allowWrites", False)
        self.assertIsInstance(on, bool)
        env = {e["name"]: e.get("value") for e in CHART_POD["containers"][0]["env"]}
        self.assertEqual([env[k] for k in ("NIBE_ALLOW_WRITES", "NIBE_WRITE_RATE_LIMIT_PER_MIN",
                                           "NIBE_CONFIRM_SAFETY_ACTIONS")], [str(on).lower(), "10", "true"])
        if on:
            self.assertIn('"2027-01-01, owner to networking: Allow writes now"',
                          (ROOT / "docs/runbooks/nibe.md").read_text(encoding="utf-8"))

    def test_the_pods_run_only_where_the_firewall_admits(self):
        # Networking's rule to the heat pump admits only the three agent nodes (heat-pump-egress.yaml), so the app's
        # pods are pinned there, by this repo: inline values, which Helm merges over the app's values files.
        spec = one(APP / "helmrelease.yaml", "HelmRelease", "nibe")["spec"]
        self.assertFalse({"valuesFrom", "postRenderers"} & set(spec))
        values = spec["values"]
        tf = (ROOT / "kubernetes/infra/agent-nodes/variables.tf").read_text(encoding="utf-8")
        nodes = dict(re.findall(r'"agent-node-\d+" = \{[^}\n]*\bip = "([\d.]+)"[^}\n]*\bhostname = "([\w-]+)"', tf))
        self.assertEqual(nodes, {"192.168.2.47": "agent-node-1", "192.168.2.48": "agent-node-2",
                                 "192.168.2.49": "agent-node-3"})
        self.assertEqual(values["nodeSelector"], {"ailab.io/agent-pool": "true"})
        self.assertEqual(values["affinity"], {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In",
                                                         "values": ["talos-" + h for h in nodes.values()]}]}]}}})
        self.assertEqual(values["tolerations"],
                         [{"key": "dedicated", "operator": "Equal", "value": "agent", "effect": "NoSchedule"}])
        # The source list the policy gives networking: these three, and never a control plane.
        text = (OPS / "heat-pump-egress.yaml").read_text(encoding="utf-8")
        self.assertIn("MUST ADMIT ONLY THE THREE AGENT NODES, 192.168.2.47, .48 and .49", text)
        self.assertIn("NEVER the control planes .41-.43", text)

    def test_the_helmrelease_passes_the_admission_rules(self):
        self.assertEqual(yaml.safe_load((APP / "kustomization.yaml").read_text(encoding="utf-8"))["resources"],
                         ["helmrelease.yaml"])
        hr = one(APP / "helmrelease.yaml", "HelmRelease", "nibe")
        self.assertEqual(hr["metadata"]["namespace"], "nibe")
        spec = hr["spec"]
        # admission-guards.yaml nibe-helmrelease-scope, rule by rule
        self.assertEqual(spec["serviceAccountName"], "nibe-helm")
        self.assertFalse({"kubeConfig", "targetNamespace", "storageNamespace", "chartRef"} & set(spec))
        chart = spec["chart"]["spec"]
        self.assertEqual(chart["sourceRef"], {"kind": "GitRepository", "name": "nibe", "namespace": "flux-system"})
        self.assertEqual(chart["chart"], "./deploy/helm/nibe")
        self.assertEqual(chart["valuesFiles"], ["deploy/helm/nibe/values.yaml", "deploy/helm/nibe/values/ailab.yaml"])
        vap = one(OPS / "admission-guards.yaml", "ValidatingAdmissionPolicy", "nibe-helmrelease-scope")["spec"]
        rules = " ".join(v["expression"] for v in vap["validations"])
        for needle in ("object.spec.serviceAccountName == 'nibe-helm'", "!has(object.spec.kubeConfig)",
                       "object.spec.chart.spec.sourceRef.name == 'nibe'",
                       "object.spec.chart.spec.sourceRef.namespace == 'flux-system'"):
            self.assertIn(needle, rules)

    def test_no_identity_of_the_app_writes_flux_objects(self):
        # ADR 0051 R4 and scripts/relay_agent_final_cut.py: only Flux's own roles change a Flux object, and no unit applies
        # another repository's tree as an account of its own.
        self.assertFalse((OPS / "reconciler-rbac.yaml").exists())
        for f in sorted(OPS.glob("*.yaml")):
            for d in docs(f):
                if d["kind"] in ("Role", "ClusterRole"):
                    for rule in d.get("rules") or []:
                        self.assertFalse(any(g == "*" or g.endswith("toolkit.fluxcd.io") for g in rule.get("apiGroups", [])),
                                         f"{f.name}: {d['metadata']['name']} reaches Flux's objects")
        for f in sorted(CLUSTER.glob("nibe*.yaml")):
            for d in docs(f):
                if d["kind"] == "Kustomization":
                    self.assertEqual(d["spec"]["sourceRef"]["name"], "flux-system", f.name)
                    self.assertNotIn("serviceAccountName", d["spec"], f.name)

    def test_operator_unit_is_live_and_holds_the_limits(self):
        # Not suspended: the egress deny must be live before the firewall opens, the ingress limit before a pod exists.
        self.assertNotIn("suspend", one(CLUSTER / "nibe-operator.yaml", "Kustomization")["spec"])
        res = yaml.safe_load((OPS / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        for f in ("namespace.yaml", "helm-applier-rbac.yaml", "admission-guards.yaml", "ingress-edge-proxy-only.yaml",
                  "oidc-egress.yaml", "heat-pump-egress.yaml"):
            self.assertIn(f, res)
        ns = one(OPS / "namespace.yaml", "Namespace")["metadata"]["labels"]
        self.assertEqual(ns["pod-security.kubernetes.io/enforce"], "restricted")

    def test_no_openbao_plumbing(self):
        # The heat pump's credential is entered in the app; its auth Secret is SOPS (nibe-bootstrap). No OpenBao here.
        self.assertFalse((CLUSTER / "nibe-credentials.yaml").exists())
        self.assertFalse((OPS / "credentials").exists())
        self.assertFalse((ROOT / "kubernetes/apps/infrastructure/security/openbao/nibe-provision-job.yaml").exists())
        for f in sorted(OPS.glob("*.yaml")):
            for d in docs(f):
                self.assertNotIn(d["kind"], ("ExternalSecret", "SecretStore", "Secret"), f.name)


# --- The CEL of the nibe ValidatingAdmissionPolicies, evaluated -------------------------------------------------------
# The harness has no CEL library, so this interprets the subset the policies are written in, from the policy file
# itself: has(), size(), dyn(), startsWith(), the all/exists macros, field selection and indexing, list and map
# literals, ! && || == != in ?:, string, int, bool and null literals and parentheses. Where CEL differs from Python,
# CEL's rule is kept: && and || are commutative over errors (false && error is false), == across types is false, not an
# error (a map == null is false), and a list or map literal must be homogeneous, because the API server compiles with
# cel.HomogeneousAggregateLiterals (dyn() makes an entry dyn). Anything else raises ValueError, at parse time where it
# can, so a policy that outgrows the subset fails here rather than passing untested. A missing field raises KeyError,
# and a field, `in` or has() on null raises TypeError: in the API server each is an evaluation error, and with
# failurePolicy Fail the request is refused.
_CEL_TOKEN = re.compile(
    r"\s*(?:(?P<str>'[^'\\]*')|(?P<num>\d+)|(?P<id>[A-Za-z_]\w*)|(?P<op>&&|\|\||==|!=|[!?:.(),\[\]{}+]))")
_CEL_LEVELS = (("||",), ("&&",), ("==", "!=", "in"), ("+",))
_CEL_FUNCTIONS = {"has", "size", "dyn", "isIP", "ip", "cidr"}
_CEL_METHODS = {"all", "exists", "filter", "map", "startsWith", "containsIP"}
_CEL_ERRORS = (KeyError, TypeError, IndexError)


def _static_type(node):
    """The type CEL's checker gives a literal. Everything else is dyn here, as `object` is in admission."""
    if node[0] == "lit":
        return {bool: "bool", int: "int", str: "string", type(None): "null_type"}[type(node[1])]
    if node[0] == "list":
        return f"list({_static_type(node[1][0]) if node[1] else '?'})"
    if node[0] == "map":
        k, v = node[1][0] if node[1] else (None, None)
        return f"map({_static_type(k) if k else '?'}, {_static_type(v) if v else '?'})"
    return "dyn"


def _homogeneous(what, types):
    if len(set(types)) > 1:
        raise ValueError(f"a CEL {what} literal mixes {sorted(set(types))}: the API server does not compile it")


class _Cel:
    def __init__(self, src):
        src, self.toks, pos = src.strip(), [], 0
        while pos < len(src):
            m = _CEL_TOKEN.match(src, pos)
            if not m:
                raise ValueError(f"CEL outside the subset at {src[pos:pos + 30]!r}")
            self.toks.append((m.lastgroup, m.group(m.lastgroup)))
            pos = m.end()
        self.i = 0
        self.tree = self.ternary()
        if self.i != len(self.toks):
            raise ValueError(f"CEL outside the subset: trailing {self.toks[self.i:]}")

    def peek(self):
        return self.toks[self.i][1] if self.i < len(self.toks) else None

    def take(self, want=None):
        if self.i == len(self.toks):
            raise ValueError("CEL ends too soon")
        kind, val = self.toks[self.i]
        if want is not None and val != want:
            raise ValueError(f"expected {want!r}, got {val!r}")
        self.i += 1
        return kind, val

    def ternary(self):
        cond = self.binary(0)
        if self.peek() != "?":
            return cond
        self.take("?")
        yes = self.ternary()
        self.take(":")
        return ("?:", cond, yes, self.ternary())

    def binary(self, level):
        if level == len(_CEL_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek() in _CEL_LEVELS[level]:
            left = (self.take()[1], left, self.binary(level + 1))
        return left

    def unary(self):
        if self.peek() == "!":
            self.take()
            return ("!", self.unary())
        node = self.primary()
        while self.peek() in (".", "["):
            if self.take()[1] == "[":
                node = ("[]", node, self.ternary())
                self.take("]")
                continue
            kind, name = self.take()
            if kind != "id":
                raise ValueError(f"field name expected, got {name!r}")
            if self.peek() != "(":
                node = (".", node, name)
            elif name in _CEL_METHODS:
                self.take("(")
                node = ("call", name, node, self.items(")"))
            else:
                raise ValueError(f"CEL outside the subset: .{name}()")
        return node

    def items(self, close):
        out = []
        while self.peek() != close:
            out.append(self.ternary())
            if self.peek() == ",":
                self.take(",")
        self.take(close)
        return out

    def primary(self):
        kind, val = self.take()
        if val == "(":
            node = self.ternary()
            self.take(")")
            return node
        if val == "[":
            items = self.items("]")
            _homogeneous("list", [_static_type(n) for n in items])
            return ("list", items)
        if val == "{":
            entries = []
            while self.peek() != "}":
                key = self.ternary()
                self.take(":")
                entries.append((key, self.ternary()))
                if self.peek() == ",":
                    self.take(",")
            self.take("}")
            _homogeneous("map key", [_static_type(k) for k, _ in entries])
            _homogeneous("map value", [_static_type(v) for _, v in entries])
            return ("map", entries)
        if kind == "str":
            return ("lit", val[1:-1])
        if kind == "num":
            return ("lit", int(val))
        if val in ("true", "false"):
            return ("lit", val == "true")
        if val == "null":
            return ("lit", None)
        if kind == "id" and self.peek() != "(":
            return ("id", val)
        if kind == "id" and val in _CEL_FUNCTIONS:
            self.take("(")
            args = self.items(")")
            if len(args) != 1 or (val == "has" and args[0][0] != "."):
                raise ValueError(f"CEL outside the subset: {val}() with {args!r}")
            return ("call", val, None, args)
        raise ValueError(f"CEL outside the subset: {val!r}")


def _cel_ip(s):
    """CEL's ip() (k8s.io/apiserver pkg/cel/library/ip.go): netip.ParseAddr, with no zone and no IPv4-mapped IPv6."""
    if not isinstance(s, str):
        raise TypeError(f"ip({s!r})")
    try:
        addr = ipaddress.ip_address(s)
    except ValueError as e:
        raise TypeError(str(e)) from None
    if "%" in s or (addr.version == 6 and addr.ipv4_mapped is not None):
        raise TypeError(f"ip({s!r}): a zone or an IPv4-mapped IPv6 address")
    return addr


def _cel_cidr(s):
    """CEL's cidr() (cidr.go): netip.ParsePrefix, no bits set past the mask, no IPv4-mapped IPv6."""
    if not isinstance(s, str):
        raise TypeError(f"cidr({s!r})")
    try:
        net = ipaddress.ip_network(s, strict=True)
    except ValueError as e:
        raise TypeError(str(e)) from None
    if net.version == 6 and net.network_address.ipv4_mapped is not None:
        raise TypeError(f"cidr({s!r}): an IPv4-mapped IPv6 prefix")
    return net


def _truth(v):
    if not isinstance(v, bool):
        raise TypeError(f"not a bool: {v!r}")
    return v


def _eq(a, b):
    """CEL's == on dyn values: another type is unequal, not an error, and a bool is not an int."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_eq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_eq(x, y) for x, y in zip(a, b))
    return a == b


def _decide(decisive, thunks):
    """&&, ||, all() and exists(): as in CEL, one decisive value wins over any error; else the first error stands."""
    err = None
    for thunk in thunks:
        try:
            if _truth(thunk()) is decisive:
                return decisive
        except _CEL_ERRORS as e:
            err = err or e
    if err is not None:
        raise err
    return not decisive


def cel(node, env):
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "list":
        return [cel(n, env) for n in node[1]]
    if op == "map":
        return {cel(k, env): cel(v, env) for k, v in node[1]}
    if op == "id":
        return env[node[1]]
    if op == ".":
        base = cel(node[1], env)
        if not isinstance(base, dict):
            raise TypeError(f".{node[2]} on {base!r}")
        return base[node[2]]  # KeyError: no such key, an evaluation error
    if op == "[]":
        base, key = cel(node[1], env), cel(node[2], env)
        if isinstance(base, list) and type(key) is int and key >= 0:
            return base[key]  # IndexError past the end
        if isinstance(base, dict):
            return base[key]
        raise TypeError(f"{base!r}[{key!r}]")
    if op == "!":
        return not _truth(cel(node[1], env))
    if op in ("&&", "||"):
        return _decide(op == "||", (lambda n=n: cel(n, env) for n in node[1:]))
    if op in ("==", "!="):
        return _eq(cel(node[1], env), cel(node[2], env)) == (op == "==")
    if op == "+":
        a, b = cel(node[1], env), cel(node[2], env)
        if (isinstance(a, list) and isinstance(b, list)) or (type(a) is type(b) and type(a) in (str, int)):
            return a + b
        raise TypeError(f"{a!r} + {b!r}")
    if op == "in":
        item, within = cel(node[1], env), cel(node[2], env)
        if not isinstance(within, (list, dict)):
            raise TypeError(f"in {within!r}")
        return any(_eq(item, x) for x in within)
    if op == "?:":
        return cel(node[2] if _truth(cel(node[1], env)) else node[3], env)
    name, target, args = node[1], node[2], node[3]
    if name == "has":
        base = cel(args[0][1], env)
        if not isinstance(base, dict):
            raise TypeError(f"has() on {base!r}")
        return args[0][2] in base
    if name == "size":
        v = cel(args[0], env)
        if not isinstance(v, (str, list, dict)):
            raise TypeError(f"size() of {v!r}")
        return len(v)
    if name == "dyn":
        return cel(args[0], env)
    if name == "isIP":
        s = cel(args[0], env)
        if not isinstance(s, str):
            raise TypeError(f"isIP({s!r})")
        try:
            _cel_ip(s)
        except TypeError:
            return False
        return True
    if name == "ip":
        return _cel_ip(cel(args[0], env))
    if name == "cidr":
        return _cel_cidr(cel(args[0], env))
    if name == "containsIP" and len(args) == 1:
        net, addr = cel(target, env), cel(args[0], env)
        if not isinstance(net, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            raise TypeError(f"{net!r}.containsIP()")
        addr = _cel_ip(addr) if isinstance(addr, str) else addr
        if not isinstance(addr, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            raise TypeError(f"containsIP({addr!r})")
        return addr.version == net.version and addr in net
    if name == "startsWith" and len(args) == 1:
        s, prefix = cel(target, env), cel(args[0], env)
        if not (isinstance(s, str) and isinstance(prefix, str)):
            raise TypeError(f"{s!r}.startsWith({prefix!r})")
        return s.startswith(prefix)
    if name in ("all", "exists") and len(args) == 2 and args[0][0] == "id":
        items = cel(target, env)
        if not isinstance(items, (list, dict)):
            raise TypeError(f"{name}() on {items!r}")
        var, body = args[0][1], args[1]
        return _decide(name == "exists", (lambda x=x: cel(body, {**env, var: x}) for x in list(items)))
    if name in ("filter", "map") and len(args) == 2 and args[0][0] == "id":
        items = cel(target, env)
        if not isinstance(items, (list, dict)):
            raise TypeError(f"{name}() on {items!r}")
        var, body = args[0][1], args[1]
        if name == "map":
            return [cel(body, {**env, var: x}) for x in list(items)]
        return [x for x in list(items) if _truth(cel(body, {**env, var: x}))]
    raise ValueError(f"CEL outside the subset: {name}()")


@functools.lru_cache(maxsize=None)
def _tree(expr):
    return _Cel(expr).tree


class _Variables(dict):
    """variables.<name>, evaluated when first read, as in the API server: an error counts only where it is read."""

    def __init__(self, exprs, env):
        super().__init__()
        self.exprs, self.env = exprs, env

    def __missing__(self, name):
        if name not in self.exprs:
            raise ValueError(f"no variable {name!r}: the API server does not compile it")
        self[name] = cel(_tree(self.exprs[name]), self.env)
        return self[name]


def refusals(policy, obj, request=None, old=None):
    """The messages of the validations `obj` fails under `policy`: [] means admitted. `request` and `old` are what
    admission calls `request` and `oldObject`."""
    spec = policy["spec"]
    env = {"object": obj, "oldObject": old, "request": request or {}}
    env["variables"] = _Variables({v["name"]: v["expression"] for v in spec.get("variables") or []}, env)
    out = []
    for v in spec["validations"]:
        try:
            ok = cel(_tree(v["expression"]), env)
        except _CEL_ERRORS:
            ok = False
        if ok is not True:
            out.append(v["message"])
    return out


GUARDS = OPS / "admission-guards.yaml"
# The chart as cchifor/nibe b5ad34db renders it (main, the merge of #7, v0.1.2): `helm template nibe
# deploy/helm/nibe -f deploy/helm/nibe/values.yaml -f deploy/helm/nibe/values/ailab.yaml -f <the HelmRelease's inline
# values>`, alpine/helm 3.19.0. CHART_POD is the Deployment's pod spec and CHART_NETPOL the NetworkPolicy's spec, both
# in full, as admission reads them. They are COPIES of that render: the PR that moves GitRepository nibe's ref.commit
# renders the chart at the new commit, replaces both, and sets CHART_RENDERED_AT, which
# FluxUnit.test_the_chart_copies_are_of_the_pinned_commit holds to ref.commit. The chart's ServiceAccount `nibe` also
# sets automountServiceAccountToken: false. From v0.1.0 (the merge of #3) to v0.1.1 the render changed in two places
# only: the image digest, and NIBE_TRUSTED_PROXY_CIDRS (the chart's default, config.trustedProxyCidrs; neither values
# file nor this repo sets it). From v0.1.1 to v0.1.2, again in two: the image digest, and NIBE_THEME (values/ailab.yaml
# config.theme: system); the NetworkPolicy is unchanged.
CHART_RENDERED_AT = "b5ad34db995eca8eeec00951c673b771236d54c7"
CHART_POD = {"serviceAccountName": "nibe",
             "automountServiceAccountToken": False,
             "securityContext": {"fsGroup": 1000,
                                 "fsGroupChangePolicy": "OnRootMismatch",
                                 "seccompProfile": {"type": "RuntimeDefault"}},
             "containers": [{"name": "nibe",
                             "image": "registry.chifor.me/nibe/nibe@sha256:"
                                      "0d696414bee68dc63b7985e617e3ed7083375f7af332848fb84f4d80aaeb1da7",
                             "imagePullPolicy": "IfNotPresent",
                             "ports": [{"name": "http", "containerPort": 8000, "protocol": "TCP"}],
                             "env": [{"name": "NIBE_ENV", "value": "production"},
                                     {"name": "NIBE_DATA_DIR", "value": "/data"},
                                     {"name": "NIBE_FRONTEND_DIST", "value": "/app/frontend/dist"},
                                     {"name": "NIBE_ALLOW_WRITES", "value": "true"},
                                     {"name": "NIBE_WRITE_RATE_LIMIT_PER_MIN", "value": "10"},
                                     {"name": "NIBE_TRUSTED_PROXY_CIDRS",
                                      "value": "10.0.0.0/8,172.16.0.0/12,127.0.0.1/32,::1/128"},
                                     {"name": "NIBE_DEVICE_ID", "value": "0"},
                                     {"name": "NIBE_POLL_INTERVAL_SEC", "value": "5"},
                                     {"name": "NIBE_CONFIRM_SAFETY_ACTIONS", "value": "true"},
                                     {"name": "NIBE_THEME", "value": "system"},
                                     {"name": "NIBE_LANGUAGE", "value": "en"},
                                     {"name": "NIBE_AUTH_MODE", "value": "keycloak"},
                                     {"name": "NIBE_OIDC_ISSUER", "value": "https://id.chifor.me/realms/nibe"},
                                     {"name": "NIBE_OIDC_CLIENT_ID", "value": "nibe"},
                                     {"name": "NIBE_OIDC_VERIFY_SSL", "value": "true"},
                                     {"name": "NIBE_APP_BASE_URL", "value": "https://nibe.chifor.me"}],
                             "envFrom": [{"secretRef": {"name": "nibe-auth", "optional": False}}],
                             "securityContext": {"allowPrivilegeEscalation": False,
                                                 "capabilities": {"drop": ["ALL"]},
                                                 "readOnlyRootFilesystem": True,
                                                 "runAsGroup": 1000,
                                                 "runAsNonRoot": True,
                                                 "runAsUser": 1000},
                             "volumeMounts": [{"name": "data", "mountPath": "/data"},
                                              {"name": "tmp", "mountPath": "/tmp"}],
                             "resources": {"limits": {"cpu": "500m", "memory": "512Mi"},
                                           "requests": {"cpu": "50m", "memory": "128Mi"}},
                             "livenessProbe": {"httpGet": {"path": "/api/health", "port": "http"},
                                               "initialDelaySeconds": 15,
                                               "periodSeconds": 30,
                                               "timeoutSeconds": 5,
                                               "failureThreshold": 3},
                             "readinessProbe": {"httpGet": {"path": "/api/health", "port": "http"},
                                                "initialDelaySeconds": 5,
                                                "periodSeconds": 10,
                                                "timeoutSeconds": 5,
                                                "failureThreshold": 3}}],
             "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "nibe-data"}},
                         {"name": "tmp", "emptyDir": {}}],
             "nodeSelector": {"ailab.io/agent-pool": "true"},
             "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
                 {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In",
                                        "values": ["talos-agent-node-1", "talos-agent-node-2", "talos-agent-node-3"]}]}]}}},
             "tolerations": [{"effect": "NoSchedule", "key": "dedicated", "operator": "Equal", "value": "agent"}]}
CHART_NETPOL = {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "nibe",
                                                "app.kubernetes.io/instance": "nibe"}},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "edge"}},
                                       "podSelector": {"matchLabels": {"app.kubernetes.io/name": "edge-proxy"}}}],
                             "ports": [{"protocol": "TCP", "port": 8000}]}],
                "egress": [{"to": [{"ipBlock": {"cidr": "192.168.30.250/32"}}],
                            "ports": [{"protocol": "TCP", "port": 8443}]}]}


def workload(kind, pod_spec, name="x"):
    """`kind` holding `pod_spec` where that kind keeps its pods' spec."""
    meta = {"name": name, "namespace": "nibe"}
    if kind == "Pod":
        return {"apiVersion": "v1", "kind": kind, "metadata": meta, "spec": pod_spec}
    template = {"spec": {"template": {"metadata": {}, "spec": pod_spec}}}
    if kind == "CronJob":
        return {"apiVersion": "batch/v1", "kind": kind, "metadata": meta,
                "spec": {"schedule": "@daily", "jobTemplate": template}}
    return {"apiVersion": "v1", "kind": kind, "metadata": meta, **template}


POD_KINDS = ("Pod", "ReplicationController", "Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "CronJob")


class WorkloadIdentity(unittest.TestCase):
    """No pod in nibe holds an API token, and none runs as nibe-helm, the applier (admission-guards.yaml)."""

    def setUp(self):
        self.pods = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-workload-identity")
        self.secrets = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-no-token-secrets")

    def test_the_evaluator(self):
        env = {"object": {"a": "x", "l": [{"b": 1}, {}], "m": {"k": "v"}}}
        for src, want in (("has(object.a) && object.a == 'x'", True), ("!has(object.z) || object.z == 'x'", True),
                          ("object.l.all(v, !has(v.b) || v.b == 1)", True), ("object.l.exists(v, has(v.c))", False),
                          ("size(object.l) == 2 ? object.a != 'x' : true", False),
                          # CEL, not Python: errors lose to a decisive value, and other types are unequal
                          ("object.z == 'x' && false", False), ("object.z == 'x' || true", True),
                          ("object.l.all(v, v.b == 2)", False), ("object.a == 1", False), ("object.l[0].b == 1", True),
                          ("'k' in object.m && 'x' in ['x', 'y'] && !('v' in object.m)", True),
                          ("object.a.startsWith('x') && object.m == {'k': 'v'}", True),
                          ("object.m.all(k, k == 'k')", True), ("{'a': dyn(1), 'b': dyn('x')} == {'a': 1}", False)):
            self.assertIs(cel(_Cel(src).tree, env), want, src)
        for src, err in (("object.z == 'x'", KeyError), ("object.l[2] == 1", IndexError),
                         ("object.z == 'x' && true", KeyError), ("object.a.startsWith(1)", TypeError)):
            with self.assertRaises(err, msg=src):
                cel(_Cel(src).tree, env)
        for src in ("object.l.exists_one(v, true)", "object.a.endsWith('x')", "matches(object.a, 'x')",
                    "['a', 1] == object.l", "{'a': 'x', 'b': ['y']} == object.m", "object.a < 'b'"):
            with self.assertRaises(ValueError, msg=src):
                _Cel(src)

    def test_both_policies_hold_every_writer_in_nibe(self):
        rules = {(g, r) for rule in self.pods["spec"]["matchConstraints"]["resourceRules"]
                 for g in rule["apiGroups"] for r in rule["resources"]}
        self.assertEqual(rules, {("", "pods"), ("", "replicationcontrollers"), ("apps", "deployments"),
                                 ("apps", "replicasets"), ("apps", "statefulsets"), ("apps", "daemonsets"),
                                 ("batch", "jobs"), ("batch", "cronjobs")})
        for p in (self.pods, self.secrets):
            spec = p["spec"]
            self.assertEqual(spec["failurePolicy"], "Fail")
            self.assertEqual(spec["matchConstraints"]["namespaceSelector"],
                             {"matchLabels": {"kubernetes.io/metadata.name": "nibe"}})
            self.assertNotIn("matchConditions", spec)
            for rule in spec["matchConstraints"]["resourceRules"]:
                self.assertEqual(rule["operations"], ["CREATE", "UPDATE"])
            binding = one(GUARDS, "ValidatingAdmissionPolicyBinding", p["metadata"]["name"])["spec"]
            self.assertEqual(binding, {"policyName": p["metadata"]["name"], "validationActions": ["Deny"]})

    def test_the_rendered_chart_is_admitted(self):
        for kind in POD_KINDS:
            self.assertEqual(refusals(self.pods, workload(kind, CHART_POD)), [], kind)

    def test_a_workload_as_the_applier_is_refused(self):
        for kind in POD_KINDS:
            for field in ("serviceAccountName", "serviceAccount"):
                self.assertEqual(refusals(self.pods, workload(kind, {**CHART_POD, field: "nibe-helm"})),
                                 ["Pods in nibe may not run as nibe-helm, the Helm applier's account."], (kind, field))

    def test_a_pod_that_mounts_a_token_is_refused(self):
        automount = "Pods in nibe must set automountServiceAccountToken: false in the pod spec."
        projected = "Pods in nibe may not mount a projected serviceAccountToken."
        no_default = {k: v for k, v in CHART_POD.items() if k != "automountServiceAccountToken"}
        token = {"name": "t", "projected": {"sources": [{"configMap": {"name": "c"}},
                                                         {"serviceAccountToken": {"path": "token"}}]}}
        for kind in POD_KINDS:
            self.assertEqual(refusals(self.pods, workload(kind, {**CHART_POD, "automountServiceAccountToken": True})),
                             [automount], kind)
            self.assertEqual(refusals(self.pods, workload(kind, no_default)), [automount], kind)  # the SA's default
            with_token = {**CHART_POD, "volumes": CHART_POD["volumes"] + [token]}
            self.assertEqual(refusals(self.pods, workload(kind, with_token)), [projected], kind)
        # a projected volume without a token is fine
        cm = {"name": "c", "projected": {"sources": [{"configMap": {"name": "c"}}]}}
        self.assertEqual(refusals(self.pods, workload("Pod", {**CHART_POD, "volumes": [cm]})), [])

    def test_no_secret_mints_a_token(self):
        def secret(**kw):
            return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s", "namespace": "nibe"}, **kw}
        self.assertEqual(refusals(self.secrets, secret(type="kubernetes.io/service-account-token")),
                         ["Secrets in nibe may not be of type kubernetes.io/service-account-token."])
        for kw in ({}, {"type": "Opaque"}, {"type": "helm.sh/release.v1"}):  # SOPS Secrets, Helm's release storage
            self.assertEqual(refusals(self.secrets, secret(**kw)), [], kw)

    def test_the_applier_cannot_change_itself(self):
        sa = one(OPS / "helm-applier-rbac.yaml", "ServiceAccount", "nibe-helm")
        self.assertIs(sa["automountServiceAccountToken"], False)
        role = one(OPS / "helm-applier-rbac.yaml", "Role", "nibe-helm-applier")
        writes = {"create", "update", "patch", "delete", "deletecollection", "*"}
        for rule in role["rules"]:
            res, verbs = set(rule["resources"]), set(rule["verbs"])
            self.assertFalse({"*", "serviceaccounts/token", "pods/exec", "pods/ephemeralcontainers"} & res, rule)
            self.assertNotIn("*", verbs, rule)
            if "pods" in res:
                self.assertFalse(verbs & writes, rule)
            if "serviceaccounts" in res and verbs & (writes - {"create"}):
                self.assertEqual((res, rule.get("resourceNames")), ({"serviceaccounts"}, ["nibe"]), rule)


# --- The namespace's fence (ADR 0052, condition 7): who writes what in nibe -------------------------------------------
FLUX = "system:serviceaccount:flux-system:kustomize-controller"
HELM = "system:serviceaccount:flux-system:helm-controller"
CHART = "system:serviceaccount:nibe:nibe-helm"  # helm-controller, impersonating the applier: what the chart renders
KCM = "system:serviceaccount:kube-system:"  # the controllers of kube-controller-manager, one account each
KUBELET = ("system:node:talos-agent-node-1", ("system:nodes", "system:authenticated"))
RESOURCE = {"Pod": ("", "pods"), "Deployment": ("apps", "deployments"), "ReplicaSet": ("apps", "replicasets"),
            "Secret": ("", "secrets"), "ServiceAccount": ("", "serviceaccounts"), "Service": ("", "services"),
            "PersistentVolumeClaim": ("", "persistentvolumeclaims"), "ResourceQuota": ("", "resourcequotas"),
            "LimitRange": ("", "limitranges"), "Role": ("rbac.authorization.k8s.io", "roles"),
            "RoleBinding": ("rbac.authorization.k8s.io", "rolebindings"),
            "NetworkPolicy": ("networking.k8s.io", "networkpolicies"),
            "CiliumNetworkPolicy": ("cilium.io", "ciliumnetworkpolicies"),
            "HelmRelease": ("helm.toolkit.fluxcd.io", "helmreleases"),
            "TokenRequest": ("", "serviceaccounts/token"), "StatefulSet": ("apps", "statefulsets"),
            "DaemonSet": ("apps", "daemonsets"), "Job": ("batch", "jobs"), "CronJob": ("batch", "cronjobs"),
            "ReplicationController": ("", "replicationcontrollers")}
# Every resource a rule here may name: all namespaced. A namespaceSelector never skips a cluster-scoped resource, so a
# rule on one would hold the whole cluster.
NAMESPACED = {"pods", "pods/exec", "pods/attach", "pods/portforward", "pods/proxy", "pods/ephemeralcontainers",
              "services", "services/proxy", "secrets", "serviceaccounts", "serviceaccounts/token",
              "replicationcontrollers", "deployments", "replicasets", "statefulsets", "daemonsets", "jobs", "cronjobs",
              "roles", "rolebindings", "networkpolicies", "ciliumnetworkpolicies", "helmreleases", "externalsecrets",
              "secretstores", "pushsecrets"}
FENCES = {"nibe-helmrelease-scope", "nibe-service-exposure", "nibe-workload-identity", "nibe-no-token-secrets",
          "nibe-fence-never", "nibe-fence-workloads", "nibe-fence-objects", "nibe-fence-tokens", "nibe-fence-deletes"}
CLUSTER_WIDE = {"nibe-heat-pump-probe-hosts"}  # no namespaceSelector: it holds every namespace
HEAT_PUMP = "192.168.30.250"


@functools.lru_cache(maxsize=None)
def _policies():
    return tuple(d for d in docs(GUARDS) if d["kind"] == "ValidatingAdmissionPolicy")


def thing(kind, name, **fields):
    return {"kind": kind, "metadata": {"name": name, "namespace": "nibe"}, **copy.deepcopy(fields)}


def from_unit(obj, unit):
    """`obj` as kustomize-controller applies it for Flux's unit `unit`: with the two labels it writes."""
    obj = copy.deepcopy(obj)
    obj["metadata"].setdefault("labels", {}).update(
        {"kustomize.toolkit.fluxcd.io/name": unit, "kustomize.toolkit.fluxcd.io/namespace": "flux-system"})
    return obj


def server_defaults(obj):
    """`obj` as the API server hands it to admission, after the defaulting that the fences read: a NetworkPolicy
    port without a protocol is TCP."""
    if not isinstance(obj, dict) or obj.get("kind") != "NetworkPolicy":
        return obj
    obj = copy.deepcopy(obj)
    for direction in ("ingress", "egress"):
        for rule in (obj.get("spec") or {}).get(direction) or []:
            for port in (rule or {}).get("ports") or []:
                if isinstance(port, dict):
                    port.setdefault("protocol", "TCP")
    return obj


def verdicts(obj, user, op="CREATE", old=None, resource=None, name=None, groups=(), namespace="nibe"):
    """{policy: its refusals} for each policy of admission-guards.yaml that matches the request and refuses it. {} is
    admitted. A DELETE has no `obj`: admission gives the object as `old`. Both are taken as the API server defaults
    them (server_defaults)."""
    obj, old = server_defaults(obj), server_defaults(old)
    subject = obj if obj is not None else old
    group, res = resource or RESOURCE[subject["kind"]]
    request = {"operation": op, "namespace": namespace, "name": subject["metadata"]["name"] if name is None else name,
               "userInfo": {"username": user, "groups": list(groups)},
               "resource": {"group": group, "version": "v1", "resource": res.partition("/")[0]},
               "subResource": res.partition("/")[2]}
    out = {}
    for p in _policies():
        selector = p["spec"]["matchConstraints"].get("namespaceSelector")
        if selector and selector != {"matchLabels": {"kubernetes.io/metadata.name": namespace}}:
            continue
        if any(op in r["operations"] and group in r["apiGroups"] and res in r["resources"]
               for r in p["spec"]["matchConstraints"]["resourceRules"]):
            refused = refusals(p, obj, request, old)
            if refused:
                out[p["metadata"]["name"]] = refused
    return out


def helmrelease(unit="nibe"):
    """The HelmRelease of kubernetes/apps/nibe as admission reads it (the CRD defaults chart.spec.version), applied by
    Flux's unit `unit`, or by hand if None."""
    hr = copy.deepcopy(one(APP / "helmrelease.yaml", "HelmRelease", "nibe"))
    hr["spec"]["chart"]["spec"].setdefault("version", "*")
    return from_unit(hr, unit) if unit else hr


BACKUP_LABEL = "velero.io/exclude-from-backup"


def nibe_auth():
    """Secret nibe-auth as nibe-bootstrap declares it: its own label keeps it out of Velero's backups."""
    auth = thing("Secret", "nibe-auth", type="Opaque", data={"k": "YQ=="})
    auth["metadata"]["labels"] = {BACKUP_LABEL: "true"}
    return auth


def chart_objects():
    """What the chart renders, as helm-controller creates it as nibe-helm."""
    return [workload("Deployment", CHART_POD, "nibe"), thing("ServiceAccount", "nibe", automountServiceAccountToken=False),
            thing("NetworkPolicy", "nibe", spec=CHART_NETPOL),
            thing("Service", "nibe", spec={"type": "ClusterIP", "ports": [{"name": "http", "port": 80}]}),
            thing("PersistentVolumeClaim", "nibe-data", spec={"storageClassName": "qnap-iscsi"}),
            thing("Secret", "sh.helm.release.v1.nibe.v1", type="helm.sh/release.v1")]


def _mutations(node):
    """Copies of `node`, each with one leaf changed, one list grown or one map widened."""
    if isinstance(node, dict):
        yield {**node, "extra": "x"}
        for k, v in node.items():
            for m in _mutations(v):
                yield {**node, k: m}
    elif isinstance(node, list):
        yield node + node[-1:]
        for i, v in enumerate(node):
            for m in _mutations(v):
                yield node[:i] + [m] + node[i + 1:]
    else:
        yield f"{node}-x"


class NamespaceFence(unittest.TestCase):
    """ADR 0052: a namespace that holds a credential is fenced, after the Relay agent applier's guards. In nibe, each
    object has one writer (admission-guards.yaml, "WHO WRITES IN nibe"), the HelmRelease is this repo's to the letter,
    and no exec, foreign binding, token, ExternalSecret or NetworkPolicy gets in."""

    def test_every_policy_compiles_holds_nibe_and_denies(self):
        self.assertEqual({p["metadata"]["name"] for p in _policies()}, FENCES | CLUSTER_WIDE)
        for p in _policies():
            spec, name = p["spec"], p["metadata"]["name"]
            self.assertEqual(spec["failurePolicy"], "Fail", name)
            self.assertEqual(spec["matchConstraints"].get("namespaceSelector"),
                             None if name in CLUSTER_WIDE else {"matchLabels": {"kubernetes.io/metadata.name": "nibe"}},
                             name)
            self.assertNotIn("objectSelector", spec["matchConstraints"], name)
            self.assertNotIn("matchConditions", spec, name)
            declared = {v["name"] for v in spec.get("variables") or []}
            for expr in [v["expression"] for v in spec.get("variables") or []] + [v["expression"]
                                                                                for v in spec["validations"]]:
                _Cel(expr)  # within the subset, and its literals homogeneous, as the API server compiles them
                self.assertLessEqual(set(re.findall(r"\bvariables\.(\w+)", expr)), declared, name)
            for rule in spec["matchConstraints"]["resourceRules"]:
                self.assertLessEqual(set(rule["resources"]), NAMESPACED, (name, rule))
            binding = one(GUARDS, "ValidatingAdmissionPolicyBinding", name)["spec"]
            self.assertEqual(binding, {"policyName": name, "validationActions": ["Deny"]}, name)

    def test_the_helmrelease_of_this_repo_is_admitted(self):
        hr = helmrelease()
        self.assertEqual(verdicts(hr, FLUX), {})
        final = copy.deepcopy(hr)
        final["metadata"]["finalizers"] = ["finalizers.fluxcd.io"]
        self.assertEqual(verdicts(final, HELM, "UPDATE", hr), {})  # helm-controller's finalizer
        suspended = copy.deepcopy(hr)
        suspended["spec"]["suspend"] = True
        self.assertEqual(verdicts(suspended, "admin", "UPDATE", hr), {})  # `flux suspend`, by hand
        for before in (False, True):  # set from false, and kept while metadata changes
            old = copy.deepcopy(hr)
            old["spec"]["suspend"] = before
            with self.subTest(before=before):
                self.assertEqual(verdicts(suspended, "admin", "UPDATE", old), {})
        annotated = copy.deepcopy(suspended)
        annotated["metadata"]["annotations"] = {"reconcile.fluxcd.io/requestedAt": "now"}
        self.assertEqual(verdicts(annotated, HELM, "UPDATE", suspended), {})
        self.assertEqual(verdicts(hr, FLUX, "UPDATE", suspended), {})  # the unit clears it

    def test_the_write_switch_turns_either_way_without_a_guard_change(self):
        # On, off (allowWrites: false) or no config at all (the values files' false): each admitted as the guard stands.
        for what, change in (("true", lambda v: v.update(config={"allowWrites": True})),
                             ("false", lambda v: v.update(config={"allowWrites": False})),
                             ("no config", lambda v: v.pop("config", None))):
            hr = helmrelease()
            change(hr["spec"]["values"])
            with self.subTest(what):
                self.assertEqual(verdicts(hr, FLUX), {})

    def test_no_other_chart_values_or_post_render(self):
        # Refused, with the source and the identity unchanged: another chart, values file, value or post-render.
        changes = {
            "postRenderers": lambda s: s.update(postRenderers=[{"kustomize": {"patches": [{"patch": "x"}]}}]),
            "valuesFrom": lambda s: s.update(valuesFrom=[{"kind": "Secret", "name": "nibe-auth"}]),
            "commonMetadata": lambda s: s.update(commonMetadata={"labels": {"a": "b"}}),
            "dependsOn": lambda s: s.update(dependsOn=[{"name": "x"}]),
            "driftDetection": lambda s: s.update(driftDetection={"mode": "enabled"}),
            "test": lambda s: s.update(test={"enable": True}),
            "chartRef": lambda s: s.update(chartRef={"kind": "OCIRepository", "name": "x"}),
            "another chart": lambda s: s["chart"]["spec"].update(chart="./deploy/helm/other"),
            "the chart by another path": lambda s: s["chart"]["spec"].update(chart="./deploy/helm/x/../nibe"),
            "a third values file": lambda s: s["chart"]["spec"]["valuesFiles"].append("deploy/helm/nibe/values/x.yaml"),
            "the values files reordered": lambda s: s["chart"]["spec"]["valuesFiles"].reverse(),
            "ailab's values file dropped": lambda s: s["chart"]["spec"]["valuesFiles"].pop(),
            "ignoreMissingValuesFiles": lambda s: s["chart"]["spec"].update(ignoreMissingValuesFiles=True),
            "verify": lambda s: s["chart"]["spec"].update(verify={"provider": "cosign"}),
            "another release name": lambda s: s.update(releaseName="other"),
            "as another account": lambda s: s.update(serviceAccountName="nibe"),
            "no inline values": lambda s: s.pop("values"),
            "an image in the inline values": lambda s: s["values"].update(image={"repository": "busybox"}),
            "the chart's DNS rule back": lambda s: s["values"].update(networkPolicy={"allowDns": True}),
            "no networkPolicy values": lambda s: s["values"].pop("networkPolicy"),
            "another networkPolicy value": lambda s: s["values"]["networkPolicy"].update(allowKeycloak=True),
            # built whole, so they hold whatever the switch in kubernetes/apps/nibe is (on, off or no config)
            "the write rate limit inline": lambda s: s["values"].update(config={"allowWrites": True,
                                                                                "writeRateLimitPerMin": 1000}),
            "the safety confirmations off inline": lambda s: s["values"].update(config={"allowWrites": True,
                                                                                        "confirmSafetyActions": False}),
            "another config key alone": lambda s: s["values"].update(config={"writeRateLimitPerMin": 10}),
            "the write switch as a string": lambda s: s["values"].update(config={"allowWrites": "true"}),
            "an empty config": lambda s: s["values"].update(config={}),
        }
        for what, change in changes.items():
            hr = helmrelease()
            change(hr["spec"])
            with self.subTest(what):
                self.assertIn("nibe-helmrelease-scope", verdicts(hr, FLUX))
        pin = ("The inline values of HelmReleases in nibe are exactly those of kubernetes/apps/nibe: the agent-node pin, "
               "networkPolicy.allowDns: false and, at most, config.allowWrites (true or false) as the only config key.")
        mutated = list(_mutations(helmrelease()["spec"]["values"]))
        self.assertGreater(len(mutated), 20)
        for values in mutated:
            hr = helmrelease()
            hr["spec"]["values"] = values
            with self.subTest(values=values):
                self.assertIn(pin, verdicts(hr, FLUX).get("nibe-helmrelease-scope", []))

    def test_only_flux_unit_nibe_writes_the_helmrelease(self):
        alone = ("HelmReleases in nibe come from Flux's unit nibe (kubernetes/apps/nibe) alone. Anybody else may only "
                 "suspend one (spec.suspend: true); clearing it is the unit's.")
        for hr, user in ((helmrelease("other"), FLUX), (helmrelease("nibe-operator"), FLUX), (helmrelease(None), FLUX),
                         (helmrelease(None), "admin"), (helmrelease(), "admin"), (helmrelease(), HELM), (helmrelease(), CHART)):
            with self.subTest(user=user, labels=hr["metadata"].get("labels")):
                self.assertEqual(verdicts(hr, user), {"nibe-helmrelease-scope": [alone]})
        old, new = helmrelease(), helmrelease()
        new["spec"]["interval"] = "1m"
        self.assertEqual(verdicts(new, "admin", "UPDATE", old), {"nibe-helmrelease-scope": [alone]})
        # Outside the unit, suspend is set and never cleared: true to false, and true to absent, are refused.
        suspended = helmrelease()
        suspended["spec"]["suspend"] = True
        for after in (False, None):
            resumed = helmrelease()
            if after is not None:
                resumed["spec"]["suspend"] = after
            for user in ("admin", HELM, CHART, FLUX + "-x"):
                with self.subTest(after=after, user=user):
                    self.assertEqual(verdicts(resumed, user, "UPDATE", suspended), {"nibe-helmrelease-scope": [alone]})
            with self.subTest(after=after, unit="other"):
                other = from_unit(resumed, "other")
                self.assertEqual(verdicts(other, FLUX, "UPDATE", from_unit(suspended, "other")),
                                 {"nibe-helmrelease-scope": [alone]})
        both = copy.deepcopy(suspended)  # setting it does not carry another change
        both["spec"]["interval"] = "1m"
        self.assertEqual(verdicts(both, "admin", "UPDATE", helmrelease()), {"nibe-helmrelease-scope": [alone]})

    def test_the_rendered_chart_passes_every_fence(self):
        for obj in chart_objects():
            self.assertEqual(verdicts(obj, CHART), {}, obj["kind"])
        deployment, rs, pod = chart_objects()[0], workload("ReplicaSet", CHART_POD), workload("Pod", CHART_POD)
        self.assertEqual(verdicts(rs, KCM + "deployment-controller"), {})
        self.assertEqual(verdicts(pod, KCM + "replicaset-controller"), {})
        revised = copy.deepcopy(deployment)
        revised["metadata"]["annotations"] = {"deployment.kubernetes.io/revision": "2"}
        self.assertEqual(verdicts(revised, KCM + "deployment-controller", "UPDATE", deployment), {})
        scaled = copy.deepcopy(rs)
        scaled["spec"]["replicas"] = 0
        self.assertEqual(verdicts(scaled, KCM + "deployment-controller", "UPDATE", rs), {})
        upgraded = chart_objects()[-1]
        upgraded["metadata"]["name"] = "sh.helm.release.v1.nibe.v12"
        self.assertEqual(verdicts(upgraded, CHART), {})

    def test_the_other_writers_objects_pass_every_fence(self):
        seen = set()
        for f in yaml.safe_load((OPS / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]:
            for d in docs(OPS / f):
                if d["kind"] in ("Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding",
                                 "CiliumClusterwideNetworkPolicy"):
                    continue
                self.assertEqual(d["metadata"]["namespace"], "nibe", f)
                self.assertEqual(verdicts(from_unit(d, "nibe-operator"), FLUX), {}, (d["kind"], d["metadata"]["name"]))
                seen.add((d["kind"], d["metadata"]["name"]))
        self.assertLessEqual({("ServiceAccount", "nibe-helm"), ("Role", "nibe-helm-applier"),
                              ("RoleBinding", "nibe-helm-applier"), ("CiliumNetworkPolicy", "nibe-oidc-egress"),
                              ("CiliumNetworkPolicy", "nibe-ingress-edge-proxy-only")}, seen)
        self.assertEqual(verdicts(from_unit(nibe_auth(), "nibe-git-auth"), FLUX), {})
        self.assertEqual(verdicts(thing("ServiceAccount", "default"), KCM + "service-account-controller"), {})
        self.assertEqual(verdicts(from_unit(helmrelease(None), "nibe"), FLUX), {})

    def test_no_workload_but_the_charts(self):
        # Refused: a Deployment from any writer but the chart, whatever its account, image or mounts. The identity
        # guards admit one as `nibe` with automount off; the fence does not.
        foreign = {**CHART_POD, "containers": [{"name": "t", "image": "registry.chifor.me/nibe/nibe:v0.1.0",
                                              "command": ["sh", "-c", "env"],
                                              "envFrom": [{"secretRef": {"name": "nibe-auth"}}]}]}
        who = ("The one workload in nibe is Deployment nibe, from the chart (helm-controller as nibe-helm). Its ReplicaSets "
               "and Pods come only from the controllers of Kubernetes.")
        for unit in ("other", "nibe-operator", "nibe"):
            self.assertEqual(verdicts(from_unit(workload("Deployment", foreign, "t"), unit), FLUX),
                             {"nibe-fence-workloads": [who]}, unit)
        for obj, user in ((workload("Deployment", CHART_POD, "nibe"), "admin"),
                          (workload("Deployment", CHART_POD, "nibe"), HELM),
                          (workload("Deployment", CHART_POD, "other"), CHART),
                          (workload("ReplicaSet", CHART_POD), CHART), (workload("ReplicaSet", CHART_POD), "admin"),
                          (workload("Pod", CHART_POD), CHART), (workload("Pod", CHART_POD), KCM + "job-controller")):
            with self.subTest(kind=obj["kind"], name=obj["metadata"]["name"], user=user):
                self.assertEqual(verdicts(obj, user), {"nibe-fence-workloads": [who]})
        # An UPDATE that changes the pod template is a new workload: the chart's alone.
        deployment = workload("Deployment", CHART_POD, "nibe")
        changed = copy.deepcopy(deployment)
        changed["spec"]["template"]["spec"]["containers"][0]["command"] = ["sh", "-c", "env"]
        for user in ("admin", KCM + "deployment-controller", FLUX):
            self.assertEqual(verdicts(changed, user, "UPDATE", deployment), {"nibe-fence-workloads": [who]}, user)
        self.assertEqual(verdicts(changed, CHART, "UPDATE", deployment), {})
        runs_as = "Pods in nibe run as the chart's own ServiceAccount nibe."
        image = "Pods in nibe run the app's image, registry.chifor.me/nibe/nibe, and no other."
        unset = {k: v for k, v in CHART_POD.items() if k != "serviceAccountName"}
        default = {**CHART_POD, "serviceAccountName": "default"}
        other = {**CHART_POD, "containers": [{"name": "nibe", "image": "registry.chifor.me/nibe/other:v1"}]}
        init = {**CHART_POD, "initContainers": [{"name": "a", "image": "registry.chifor.me/nibe/nibe:v0.1.0"},
                                                {"name": "i", "image": "busybox"}]}
        for kind, user in (("Deployment", CHART), ("ReplicaSet", KCM + "deployment-controller"),
                           ("Pod", KCM + "replicaset-controller")):
            name = "nibe" if kind == "Deployment" else "x"
            for spec in (unset, default):
                self.assertEqual(verdicts(workload(kind, spec, name), user), {"nibe-fence-workloads": [runs_as]}, kind)
            for spec in (other, init):
                self.assertEqual(verdicts(workload(kind, spec, name), user), {"nibe-fence-workloads": [image]}, kind)

    def test_no_binding_but_the_appliers(self):
        # Refused: a binding of nibe-helm-applier from any unit but nibe-operator, or to any subject but nibe-helm.
        rb = from_unit(one(OPS / "helm-applier-rbac.yaml", "RoleBinding", "nibe-helm-applier"), "nibe-operator")
        another = {"kind": "ServiceAccount", "name": "default", "namespace": "nibe"}
        cases = {"a second subject": lambda b: b["subjects"].append(another),
                 "another subject": lambda b: b.update(subjects=[another]),
                 "a user": lambda b: b.update(subjects=[{"kind": "User", "name": "nibe-helm",
                                                         "apiGroup": "rbac.authorization.k8s.io"}]),
                 "a ClusterRole": lambda b: b.update(roleRef={"apiGroup": "rbac.authorization.k8s.io",
                                                              "kind": "ClusterRole", "name": "admin"}),
                 "a ClusterRole of the same name": lambda b: b["roleRef"].update(kind="ClusterRole"),
                 "another name": lambda b: b["metadata"].update(name="nibe-helm-applier-2"),
                 "another unit": lambda b: b["metadata"]["labels"].update({"kustomize.toolkit.fluxcd.io/name": "x"})}
        for what, change in cases.items():
            b = copy.deepcopy(rb)
            change(b)
            with self.subTest(what):
                self.assertIn("nibe-fence-objects", verdicts(b, FLUX))
        for user in ("admin", CHART, HELM):
            self.assertIn("nibe-fence-objects", verdicts(rb, user), user)
        role = one(OPS / "helm-applier-rbac.yaml", "Role", "nibe-helm-applier")
        self.assertIn("nibe-fence-objects", verdicts(from_unit(role, "other"), FLUX))
        self.assertIn("nibe-fence-objects", verdicts(thing("Role", "x", rules=[]), CHART))

    def test_no_token_for_anybody_but_a_kubelet(self):
        # Refused: a TokenRequest for nibe-helm from anybody, for another account of nibe from anybody but a kubelet
        # for a pod, and a Secret that would hold a token.
        tokens = ("A token of a ServiceAccount of nibe goes only to a kubelet, for a pod. nibe-helm's goes to nobody: "
                  "helm-controller impersonates it and needs none.")
        pod = {"spec": {"audiences": ["https://kubernetes.default.svc"], "boundObjectRef": {"kind": "Pod", "name": "p"}}}
        kubelet, groups = KUBELET
        self.assertEqual(verdicts(thing("TokenRequest", "nibe", **pod), kubelet, groups=groups), {})
        unbound = {"spec": {"audiences": ["x"]}}
        secret_bound = {"spec": {"boundObjectRef": {"kind": "Secret", "name": "s"}}}
        for sa, spec, user, grp in (("nibe-helm", pod, kubelet, groups), ("nibe-helm", unbound, "admin", ()),
                                    ("nibe-helm", pod, HELM, ()), ("nibe", unbound, kubelet, groups),
                                    ("nibe", secret_bound, kubelet, groups), ("nibe", pod, kubelet, ()),
                                    ("nibe", pod, "system:serviceaccount:kube-system:x", ("system:nodes",))):
            with self.subTest(sa=sa, user=user, spec=spec):
                self.assertEqual(verdicts(thing("TokenRequest", sa, **spec), user, groups=grp),
                                 {"nibe-fence-tokens": [tokens]})
        secrets = ("Secrets in nibe: nibe-auth from Flux's unit nibe-git-auth, and the release records of release nibe "
                   "from helm-controller as nibe-helm. Nothing else, from nobody else.")
        stash = thing("Secret", "stash", type="Opaque", stringData={"token": "x"})
        for obj, user in ((stash, CHART), (from_unit(stash, "other"), FLUX), (from_unit(stash, "nibe-git-auth"), FLUX),
                          (stash, "admin"), (nibe_auth(), "admin"), (from_unit(nibe_auth(), "nibe-operator"), FLUX),
                          (thing("Secret", "sh.helm.release.v1.other.v1", type="helm.sh/release.v1"), CHART),
                          (thing("Secret", "sh.helm.release.v1.nibe.v1", type="Opaque"), CHART),
                          (thing("Secret", "sh.helm.release.v1.nibe.v1", type="helm.sh/release.v1"), HELM)):
            with self.subTest(name=obj["metadata"]["name"], user=user):
                self.assertEqual(verdicts(obj, user).get("nibe-fence-objects"), [secrets])
        # a label by hand is metadata: admitted; new data is not
        auth = from_unit(nibe_auth(), "nibe-git-auth")
        labelled, rewritten = copy.deepcopy(auth), copy.deepcopy(auth)
        labelled["metadata"]["labels"]["x"] = "y"
        rewritten["data"]["k"] = "Yg=="
        self.assertEqual(verdicts(labelled, "admin", "UPDATE", auth), {})
        self.assertEqual(verdicts(rewritten, "admin", "UPDATE", auth), {"nibe-fence-objects": [secrets]})
        accounts = "ServiceAccounts in nibe: nibe-helm from nibe-operator, nibe from the chart, default from Kubernetes."
        for obj, user in ((thing("ServiceAccount", "nibe-helm"), CHART), (thing("ServiceAccount", "x"), CHART),
                          (from_unit(thing("ServiceAccount", "nibe"), "other"), FLUX)):
            self.assertEqual(verdicts(obj, user), {"nibe-fence-objects": [accounts]}, (obj["metadata"]["name"], user))

    def test_nibe_auth_keeps_its_backup_label(self):
        # Refused from every writer, as a create and as a metadata-only update: nibe-auth without the label, or with
        # another value. Admitted: its unit's apply with the label, and any other label change that keeps it.
        kept = ('Secret nibe-auth in nibe carries the label velero.io/exclude-from-backup: "true" on every create and '
                "update, from every writer; an update that removes or changes it is refused.")
        auth = from_unit(nibe_auth(), "nibe-git-auth")
        self.assertEqual(verdicts(auth, FLUX), {})
        dropped, changed, other = copy.deepcopy(auth), copy.deepcopy(auth), copy.deepcopy(auth)
        del dropped["metadata"]["labels"][BACKUP_LABEL]
        changed["metadata"]["labels"][BACKUP_LABEL] = "false"
        other["metadata"]["labels"]["x"] = "y"
        no_labels = copy.deepcopy(auth)
        del no_labels["metadata"]["labels"]
        for user in (CHART, HELM, FLUX, "admin", KCM + "generic-garbage-collector"):
            for what, new in (("dropped", dropped), ("changed", changed), ("no labels at all", no_labels)):
                with self.subTest(user=user, what=what):
                    self.assertIn(kept, verdicts(new, user, "UPDATE", auth).get("nibe-fence-objects", []))
            with self.subTest(user=user, what="another label"):
                self.assertEqual(verdicts(other, user, "UPDATE", auth), {})
        for what, new in (("dropped", dropped), ("changed", changed)):  # its own unit, on create
            with self.subTest(what=what, op="CREATE"):
                self.assertEqual(verdicts(new, FLUX), {"nibe-fence-objects": [kept]})
        # the label rule holds nibe-auth alone: a release record has no such label
        self.assertEqual(verdicts(thing("Secret", "sh.helm.release.v1.nibe.v1", type="helm.sh/release.v1"), CHART), {})

    def test_one_helmrelease_by_revision_without_preserved_values(self):
        # Refused, from Flux's unit nibe too: another name for release nibe, another reconcileStrategy (unset is the
        # CRD's ChartVersion), and upgrade.preserveValues: true. Admitted: preserveValues false.
        named = "The one HelmRelease in nibe is named nibe, as in kubernetes/apps/nibe."
        revision = "HelmReleases in nibe set chart.spec.reconcileStrategy: Revision, as in kubernetes/apps/nibe."
        preserve = ("HelmReleases in nibe do not set upgrade.preserveValues: true; each upgrade takes the values given "
                    "here.")
        hr = helmrelease()
        self.assertEqual(hr["metadata"]["name"], "nibe")
        self.assertEqual(hr["spec"]["chart"]["spec"]["reconcileStrategy"], "Revision")
        self.assertNotIn("preserveValues", hr["spec"].get("upgrade", {}))
        cases = {
            "another name": (lambda h: h["metadata"].update(name="nibe-2"), named),
            "ChartVersion": (lambda h: h["spec"]["chart"]["spec"].update(reconcileStrategy="ChartVersion"), revision),
            "no reconcileStrategy": (lambda h: h["spec"]["chart"]["spec"].pop("reconcileStrategy"), revision),
            "preserveValues": (lambda h: h["spec"]["upgrade"].update(preserveValues=True), preserve),
            "preserveValues alone": (lambda h: h["spec"].update(upgrade={"preserveValues": True}), preserve),
        }
        for what, (change, message) in cases.items():
            h = helmrelease()
            change(h)
            for user, op, old in ((FLUX, "CREATE", None), (FLUX, "UPDATE", helmrelease())):
                with self.subTest(what, op=op):
                    self.assertIn(message, verdicts(h, user, op, old).get("nibe-helmrelease-scope", []))
        kept = helmrelease()
        kept["spec"]["upgrade"]["preserveValues"] = False
        self.assertEqual(verdicts(kept, FLUX), {})

    def test_no_network_policy_but_the_charts_own(self):
        netpol = ("The one NetworkPolicy in nibe is the chart's, and it allows egress only to the heat pump "
                  "(192.168.30.250/32) on TCP 8443, no DNS, and ingress only from the edge proxy on TCP 8000.")
        anywhere = {"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}], "ports": [{"protocol": "TCP", "port": 443}]}
        kube_dns = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}
        cases = {
            # the chart's DNS rule (networkPolicy.allowDns: true), and DNS in other forms
            "DNS to kube-dns": lambda s: s["egress"].append(
                {"to": [kube_dns], "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}),
            "DNS to kube-dns over TCP": lambda s: s["egress"].append({"to": [kube_dns],
                                                                      "ports": [{"protocol": "TCP", "port": 53}]}),
            "DNS to anywhere": lambda s: s["egress"].append({"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}],
                                                             "ports": [{"protocol": "UDP", "port": 53}]}),
            "port 53 of the heat pump": lambda s: s["egress"][0]["ports"].append({"protocol": "UDP", "port": 53}),
            "egress anywhere": lambda s: s["egress"].append(anywhere),
            "egress without `to`": lambda s: s["egress"].append({"ports": [{"protocol": "TCP", "port": 8443}]}),
            "egress without ports": lambda s: s["egress"].append({"to": [{"ipBlock": {"cidr": "192.168.30.250/32"}}]}),
            # an empty list is every destination, every port, every source: `all` over it is vacuously true
            "egress to []": lambda s: s["egress"].append({"to": [], "ports": [{"protocol": "TCP", "port": 8443}]}),
            "egress on ports []": lambda s: s["egress"].append({"to": [{"ipBlock": {"cidr": "192.168.30.250/32"}}],
                                                                "ports": []}),
            "ingress from []": lambda s: s["ingress"].append({"from": [], "ports": [{"protocol": "TCP", "port": 8000}]}),
            "the heat pump on 22": lambda s: s["egress"][0]["ports"].append({"protocol": "TCP", "port": 22}),
            "the heat pump on a range": lambda s: s["egress"][0]["ports"][0].update(endPort=9000),
            "the heat pump over UDP": lambda s: s["egress"][0]["ports"][0].update(protocol="UDP"),
            "the heat pump's /24": lambda s: s["egress"][0]["to"][0]["ipBlock"].update(cidr="192.168.30.0/24"),
            "the heat pump and kube-dns": lambda s: s["egress"][0]["to"].append(kube_dns),
            "ingress from everywhere": lambda s: s["ingress"].append({"ports": [{"protocol": "TCP", "port": 8000}]}),
            "ingress from everywhere, on every port": lambda s: s["ingress"].append({}),
            "ingress from another namespace": lambda s: s["ingress"][0]["from"].append(
                {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "default"}}}),
            # ingress is the edge proxy on TCP 8000 alone: without ports, a rule is every port
            "ingress without ports": lambda s: s["ingress"][0].pop("ports"),
            "ingress on ports []": lambda s: s["ingress"][0].update(ports=[]),
            "ingress on another port": lambda s: s["ingress"][0]["ports"][0].update(port=8080),
            "ingress on 8000 and 22": lambda s: s["ingress"][0]["ports"].append({"protocol": "TCP", "port": 22}),
            "ingress on a range": lambda s: s["ingress"][0]["ports"][0].update(endPort=9000),
            "ingress over UDP": lambda s: s["ingress"][0]["ports"][0].update(protocol="UDP"),
            "ingress over SCTP": lambda s: s["ingress"][0]["ports"][0].update(protocol="SCTP"),
            "ingress without a port number": lambda s: s["ingress"][0]["ports"][0].pop("port"),
            "ingress on a named port": lambda s: s["ingress"][0]["ports"][0].update(port="http"),
            "a second ingress rule on 8080": lambda s: s["ingress"].append(
                {"from": copy.deepcopy(CHART_NETPOL["ingress"][0]["from"]), "ports": [{"protocol": "TCP", "port": 8080}]}),
        }
        for what, change in cases.items():
            spec = copy.deepcopy(CHART_NETPOL)
            change(spec)
            with self.subTest(what):
                self.assertEqual(verdicts(thing("NetworkPolicy", "nibe", spec=spec), CHART),
                                 {"nibe-fence-objects": [netpol]})
        # The API server defaults a port's omitted protocol to TCP before admission (server_defaults): admitted.
        # (pop with a default: a chart whose own policy leaves the protocol out is admitted too)
        for what, change in (("ingress", lambda s: s["ingress"][0]["ports"][0].pop("protocol", None)),
                             ("egress", lambda s: s["egress"][0]["ports"][0].pop("protocol", None)),
                             ("both", lambda s: [r["ports"][0].pop("protocol", None) for r in s["ingress"] + s["egress"]])):
            spec = copy.deepcopy(CHART_NETPOL)
            change(spec)
            with self.subTest(f"{what} without a protocol"):
                self.assertEqual(verdicts(thing("NetworkPolicy", "nibe", spec=spec), CHART), {})
        for obj, user in ((thing("NetworkPolicy", "x", spec=CHART_NETPOL), CHART),
                          (from_unit(thing("NetworkPolicy", "nibe", spec=CHART_NETPOL), "other"), FLUX),
                          (thing("NetworkPolicy", "nibe", spec=CHART_NETPOL), "admin")):
            self.assertEqual(verdicts(obj, user), {"nibe-fence-objects": [netpol]}, user)
        cnp = "The CiliumNetworkPolicies in nibe are nibe-operator's two."
        allow = thing("CiliumNetworkPolicy", "nibe-oidc-egress", spec={"endpointSelector": {}, "egress": [{}]})
        for obj in (from_unit(allow, "other"), from_unit({**allow, "metadata": {"name": "x", "namespace": "nibe"}},
                                                         "nibe-operator")):
            self.assertEqual(verdicts(obj, FLUX), {"nibe-fence-objects": [cnp]})

    def test_never_exec_or_an_external_secret(self):
        never = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-fence-never")["spec"]
        self.assertEqual([v["expression"] for v in never["validations"]], ["false"])
        rules = {(op, g, r) for rule in never["matchConstraints"]["resourceRules"] for op in rule["operations"]
                 for g in rule["apiGroups"] for r in rule["resources"]}
        want = {("CONNECT", "", r) for r in ("pods/exec", "pods/attach", "pods/portforward", "pods/proxy",
                                             "services/proxy")}
        want |= {(op, g, r) for op in ("CREATE", "UPDATE")
                 for g, r in (("", "pods/ephemeralcontainers"), ("", "replicationcontrollers"), ("apps", "statefulsets"),
                              ("apps", "daemonsets"), ("batch", "jobs"), ("batch", "cronjobs"),
                              ("external-secrets.io", "externalsecrets"), ("external-secrets.io", "secretstores"),
                              ("external-secrets.io", "pushsecrets"))}
        self.assertEqual(rules, want)
        for op, g, r in sorted(want):
            self.assertIn("nibe-fence-never", verdicts(thing("X", "x"), "admin", op, resource=(g, r)), (op, r))


CNPS = ("nibe-ingress-edge-proxy-only", "nibe-oidc-egress")


class FenceDeletes(unittest.TestCase):
    """The two CiliumNetworkPolicies are deleted by their unit's prune or with the namespace, by nobody else."""

    def test_only_the_unit_or_the_namespace_controller_deletes_them(self):
        gone = ("The CiliumNetworkPolicies in nibe are deleted only by Flux's unit nibe-operator (its prune) or by the "
                "namespace controller, when the namespace itself is deleted.")
        for name in CNPS:
            (f,) = [f for f in OPS.glob("*.yaml") if any(d["kind"] == "CiliumNetworkPolicy" and
                                                           d["metadata"]["name"] == name for d in docs(f))]
            live = from_unit(one(f, "CiliumNetworkPolicy", name), "nibe-operator")
            with self.subTest(name):
                self.assertEqual(verdicts(None, FLUX, "DELETE", live), {})  # Flux's prune
                self.assertEqual(verdicts(None, KCM + "namespace-controller", "DELETE", live), {})
                self.assertEqual(verdicts(None, KCM + "namespace-controller", "DELETE",
                                          one(f, "CiliumNetworkPolicy", name)), {})
                for user, old in (("admin", live), (HELM, live), (CHART, live), (KCM + "generic-garbage-collector", live),
                                  (FLUX, from_unit(live, "other")), (FLUX, one(f, "CiliumNetworkPolicy", name))):
                    self.assertEqual(verdicts(None, user, "DELETE", old), {"nibe-fence-deletes": [gone]}, user)
                # Creating and changing them is nibe-fence-objects' matter, not this policy's.
                self.assertNotIn("nibe-fence-deletes", verdicts(live, "admin"))
                self.assertNotIn("nibe-fence-deletes", verdicts(live, "admin", "UPDATE", live))

    def test_it_matches_deletes_of_the_policies_alone(self):
        spec = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-fence-deletes")["spec"]
        self.assertEqual(spec["matchConstraints"]["resourceRules"], [
            {"apiGroups": ["cilium.io"], "apiVersions": ["*"], "operations": ["DELETE"],
             "resources": ["ciliumnetworkpolicies"]}])
        for kind in ("Secret", "RoleBinding", "NetworkPolicy"):
            self.assertEqual(verdicts(None, "admin", "DELETE", thing(kind, "x")), {}, kind)


PROBES = ("livenessProbe", "readinessProbe", "startupProbe")
HOOKS = ("postStart", "preStop")


def with_handler(kind, place, action, host, init=False):
    """`kind` whose one container (or one sidecar init container) has the handler `place` (a probe or a lifecycle hook)
    with an `action` (httpGet or tcpSocket) to `host` (None: no host field)."""
    handler = {action: {"port": 8443, **({"path": "/"} if action == "httpGet" else {}),
                        **({} if host is None else {"host": host})}}
    container = {"name": "c", "image": "example/x:1"}
    if place in HOOKS:
        container["lifecycle"] = {place: handler}
    else:
        container[place] = handler
    spec = {"containers": [{"name": "main", "image": "example/x:1"}]}
    if init:
        spec["initContainers"] = [{**container, "restartPolicy": "Always"}]
    else:
        spec["containers"].append(container)
    return workload(kind, spec)


class HeatPumpProbeHosts(unittest.TestCase):
    """The kubelet's probes and lifecycle hooks, in every namespace: a host is unset, localhost or an IP address, and
    never the heat pump's (the CIDR of heat-pump-egress.yaml)."""

    hosts = "The host of a probe or lifecycle hook (httpGet, tcpSocket) is unset, localhost or an IP address, and never "
    hosts += "192.168.30.250, the heat pump (infrastructure/nibe-operator/heat-pump-egress.yaml)."

    def verdict(self, obj, namespace="default", op="CREATE", old=None):
        return verdicts(obj, "admin", op, old, namespace=namespace).get("nibe-heat-pump-probe-hosts", [])

    def test_the_evaluator_knows_lists_and_the_ip_library(self):
        def ev(expr):
            return cel(_Cel(expr).tree, {})

        self.assertEqual(ev("[1] + [2, 3]"), [1, 2, 3])
        self.assertEqual(ev("['a', 'b'].filter(x, x == 'b')"), ["b"])
        self.assertEqual(ev("['a', 'b'].map(x, x + '!')"), ["a!", "b!"])
        self.assertIs(ev("isIP('192.168.30.250')"), True)
        self.assertIs(ev("isIP('::1')"), True)
        for host in ("::ffff:192.168.30.250", "192.168.030.250", "fe80::1%eth0", "localhost", "", "1.2.3.4."):
            self.assertIs(ev("isIP('%s')" % host), False, host)
        self.assertIs(ev("cidr('192.168.30.250/32').containsIP(ip('192.168.30.250'))"), True)
        self.assertIs(ev("cidr('192.168.30.250/32').containsIP('192.168.30.250')"), True)
        self.assertIs(ev("cidr('192.168.30.250/32').containsIP(ip('192.168.30.251'))"), False)
        self.assertIs(ev("cidr('192.168.30.250/32').containsIP(ip('::1'))"), False)
        self.assertIs(ev("null == null"), True)
        self.assertIs(ev("{} == null"), False)  # another type: unequal, not an error
        self.assertIs(ev("{'a': 1} != null && 'a' in {'a': 1}"), True)
        for bad in ("ip('localhost')", "ip('::ffff:1.2.3.4')", "cidr('10.0.0.1/8')", "[1] + 'a'", "isIP(1)",
                    "'a' in null", "null.a", "has(null.a)", "null + []", "null.all(x, true)", "{}.a"):
            with self.assertRaises(_CEL_ERRORS, msg=bad):
                ev(bad)
        self.assertIs(ev("isIP('x') && ip('x') == ip('x')"), False)  # && decides before the error
        self.assertIs(ev("null != null && 'a' in null"), False)

    def test_the_cidr_is_the_egress_deny(self):
        spec = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-heat-pump-probe-hosts")["spec"]
        (cidr,) = [v["expression"] for v in spec["variables"] if v["name"] == "heatPump"]
        deny = one(OPS / "heat-pump-egress.yaml", "CiliumClusterwideNetworkPolicy")["spec"]["egressDeny"]
        self.assertEqual(cidr, "cidr('%s')" % deny[0]["toCIDR"][0])
        self.assertEqual(deny[0]["toCIDR"][0], HEAT_PUMP + "/32")
        self.assertEqual(CHART_NETPOL["egress"][0]["to"], [{"ipBlock": {"cidr": HEAT_PUMP + "/32"}}])

    def test_it_holds_every_namespace_and_every_pod_kind(self):
        spec = one(GUARDS, "ValidatingAdmissionPolicy", "nibe-heat-pump-probe-hosts")["spec"]
        self.assertNotIn("namespaceSelector", spec["matchConstraints"])
        self.assertEqual(one(GUARDS, "ValidatingAdmissionPolicyBinding", "nibe-heat-pump-probe-hosts")["spec"],
                         {"policyName": "nibe-heat-pump-probe-hosts", "validationActions": ["Deny"]})
        matched = {(g, r) for rule in spec["matchConstraints"]["resourceRules"] for g in rule["apiGroups"]
                   for r in rule["resources"] if rule["operations"] == ["CREATE", "UPDATE"]}
        self.assertEqual(matched, {RESOURCE[k] for k in POD_KINDS})

    def test_the_heat_pump_is_refused_everywhere(self):
        refused = [HEAT_PUMP, "::ffff:" + HEAT_PUMP, "::ffff:c0a8:1efa", "192.168.030.250", HEAT_PUMP + ".",
                   "heat-pump.lan", "LOCALHOST", "localhost.", " " + HEAT_PUMP, "fe80::1%eth0"]
        for host in refused:
            for kind in POD_KINDS:
                for place in PROBES + HOOKS:
                    for action in ("httpGet", "tcpSocket"):
                        for namespace in ("default", "kube-system", "nibe"):
                            with self.subTest(host=host, kind=kind, place=place, action=action, ns=namespace):
                                self.assertEqual(self.verdict(with_handler(kind, place, action, host), namespace),
                                                 [self.hosts])
            with self.subTest(host=host, init=True):
                self.assertEqual(self.verdict(with_handler("Pod", "startupProbe", "httpGet", host, init=True)),
                                 [self.hosts])

    def test_other_hosts_pass(self):
        admitted = [None, "", "localhost", "127.0.0.1", "::1", "10.0.0.7", "192.168.30.251", "192.168.30.249",
                    "192.168.2.47"]
        for host in admitted:
            for kind in POD_KINDS:
                for place in PROBES + HOOKS:
                    for action in ("httpGet", "tcpSocket"):
                        with self.subTest(host=host, kind=kind, place=place, action=action):
                            self.assertEqual(self.verdict(with_handler(kind, place, action, host)), [])
        # a probe with no host at all: exec and grpc (the latter always dials the pod's own address)
        for handler in ({"exec": {"command": ["true"]}}, {"grpc": {"port": 9090}}):
            pod = workload("Pod", {"containers": [{"name": "c", "image": "x", "livenessProbe": handler}]})
            self.assertEqual(self.verdict(pod), [], handler)

    def test_no_shape_raises_an_error(self):
        # Under failurePolicy Fail an evaluation error is a refusal, and the evaluator raises one wherever the API server
        # would (a missing key; a field, `in` or has() on null). Each shape below names no host, so it is admitted, and
        # an admission proves that the rule evaluated without an error.
        def obj(kind, **top):
            return {"apiVersion": "v1", "kind": kind, "metadata": {"name": "x", "namespace": "default"}, **top}

        tpl = {"no spec": {}, "spec null": {"spec": None}, "no template": {"spec": {}},
               "template null": {"spec": {"template": None}},
               "template without spec": {"spec": {"template": {"metadata": {}}}},
               "template spec null": {"spec": {"template": {"spec": None}}},
               "a template with no containers key": {"spec": {"template": {"spec": {}}}},
               "containers null": {"spec": {"template": {"spec": {"containers": None, "initContainers": None}}}}}
        cron = {"no spec": {}, "spec null": {"spec": None}, "no jobTemplate": {"spec": {"schedule": "@daily"}},
                "jobTemplate null": {"spec": {"jobTemplate": None}},
                "jobTemplate without spec": {"spec": {"jobTemplate": {}}},
                "jobTemplate spec null": {"spec": {"jobTemplate": {"spec": None}}},
                "no template": {"spec": {"jobTemplate": {"spec": {}}}},
                "template null": {"spec": {"jobTemplate": {"spec": {"template": None}}}},
                "template without spec": {"spec": {"jobTemplate": {"spec": {"template": {}}}}},
                "a template with no containers key": {"spec": {"jobTemplate": {"spec": {"template": {"spec": {}}}}}}}
        pod = {"no spec": {}, "spec null": {"spec": None}, "a Pod with no containers key": {"spec": {}},
               "containers null": {"spec": {"containers": None, "initContainers": None}},
               "containers []": {"spec": {"containers": [], "initContainers": []}}}
        shapes = [(f"Pod, {what}", obj("Pod", **top)) for what, top in pod.items()]
        shapes += [(f"CronJob, {what}", obj("CronJob", **top)) for what, top in cron.items()]
        shapes += [(f"{kind}, {what}", obj(kind, **top)) for kind in POD_KINDS if kind not in ("Pod", "CronJob")
                   for what, top in tpl.items()]
        main = {"name": "main", "image": "x"}
        nulls = {
            "a null container": [None],
            "null probes": [{**main, **dict.fromkeys(PROBES)}],
            "lifecycle null": [{**main, "lifecycle": None}],
            "lifecycle {}": [{**main, "lifecycle": {}}],
            "null hooks": [{**main, "lifecycle": dict.fromkeys(HOOKS)}],
            "empty handlers": [{**main, **{p: {} for p in PROBES}, "lifecycle": {h: {} for h in HOOKS}}],
            "null actions": [{**main, **{p: {"httpGet": None, "tcpSocket": None} for p in PROBES},
                              "lifecycle": {h: {"httpGet": None, "tcpSocket": None} for h in HOOKS}}],
            "empty actions": [{**main, **{p: {"httpGet": {}, "tcpSocket": {}} for p in PROBES},
                               "lifecycle": {h: {"httpGet": {}, "tcpSocket": {}} for h in HOOKS}}],
            "null hosts": [{**main, **{p: {"httpGet": {"port": 80, "host": None}} for p in PROBES},
                            "lifecycle": {h: {"tcpSocket": {"port": 80, "host": None}} for h in HOOKS}}],
        }
        for what, containers in nulls.items():
            for kind in POD_KINDS:
                shapes.append((f"{kind}, {what}", workload(kind, {"containers": containers})))
                shapes.append((f"{kind}, {what} (init)", workload(kind, {"containers": [main],
                                                                         "initContainers": containers})))
        self.assertGreater(len(shapes), 150)
        for what, shape in shapes:
            with self.subTest(what):
                self.assertEqual(self.verdict(shape), [])
        # The heat pump beside those shapes is still refused.
        heat = {"httpGet": {"port": 8443, "host": HEAT_PUMP}}
        refused = {
            "after a null container": {"containers": [None, {**main, "readinessProbe": heat}]},
            "beside null probes": {"containers": [{**main, "livenessProbe": None, "startupProbe": {},
                                                   "readinessProbe": heat}]},
            "beside a null hook": {"containers": [{**main, "lifecycle": {"postStart": None, "preStop": heat}}]},
            "beside a null action": {"containers": [{**main, "livenessProbe": {"tcpSocket": None, **heat}}]},
            "in a sidecar, containers null": {"containers": None, "initContainers": [{**main, "startupProbe": heat}]},
        }
        for what, spec in refused.items():
            for kind in POD_KINDS:
                with self.subTest(what, kind=kind):
                    self.assertEqual(self.verdict(workload(kind, spec)), [self.hosts])

    def test_what_runs_today_passes(self):
        # The hosts the live cluster's pods and workloads name (read 2027-01-01: 97 handlers, all 127.0.0.1 or
        # localhost, in cilium, cilium-envoy, cilium-operator, csi-nfs and metallb-speaker), and the chart's pod.
        cilium = {"containers": [{"name": "cilium-agent", "image": "x",
                                  "livenessProbe": {"httpGet": {"host": "127.0.0.1", "path": "/healthz", "port": 9879}},
                                  "startupProbe": {"httpGet": {"host": "127.0.0.1", "path": "/healthz", "port": 9879}}}],
                  "initContainers": [{"name": "init", "image": "x"}], "hostNetwork": True}
        nfs = {"containers": [{"name": "nfs", "image": "x",
                               "livenessProbe": {"httpGet": {"host": "localhost", "path": "/healthz", "port": 29653}}}]}
        for kind, spec, namespace in (("DaemonSet", cilium, "kube-system"), ("Deployment", nfs, "kube-system"),
                                      ("Deployment", CHART_POD, "nibe"), ("Pod", CHART_POD, "nibe")):
            with self.subTest(kind=kind, namespace=namespace):
                self.assertEqual(self.verdict(workload(kind, spec), namespace), [])
        old = workload("Pod", CHART_POD)
        self.assertEqual(self.verdict(old, "nibe", "UPDATE", old), [])

    def test_a_chart_pod_with_the_heat_pump_in_a_probe_is_refused_in_nibe_too(self):
        pod = copy.deepcopy(CHART_POD)
        pod["containers"][0]["readinessProbe"]["httpGet"]["host"] = HEAT_PUMP
        self.assertEqual(verdicts(workload("Deployment", pod, "nibe"), CHART),
                         {"nibe-heat-pump-probe-hosts": [self.hosts]})


VELERO = ROOT / "kubernetes/apps/backup/velero/helmrelease.yaml"


def nibe_auth_declarations(root=ROOT / "kubernetes/apps", name="nibe-auth"):
    """(file, document) for every Secret `name` (nibe-auth by default) that a manifest under `root` declares."""
    found = []
    for path in sorted(root.rglob("*.y*ml")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if name not in text:
            continue
        try:
            documents = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            continue
        found += [(path, d) for d in documents if isinstance(d, dict) and d.get("kind") == "Secret"
                  and (d.get("metadata") or {}).get("name") == name]
    return found


def unlabelled(found):
    """The files among `found` whose nibe-auth does not carry velero.io/exclude-from-backup: "true"."""
    return [str(path) for path, d in found
            if ((d.get("metadata") or {}).get("labels") or {}).get("velero.io/exclude-from-backup") != "true"]


def without_all_keys(found):
    """The files among `found` whose nibe-auth lacks one of the app's three keys (stringData or data)."""
    return [str(path) for path, d in found
            if not NIBE_AUTH_KEYS <= set(d.get("stringData") or {}) | set(d.get("data") or {})]


class Backups(unittest.TestCase):
    """Velero's nightly schedules take namespace nibe with filesystem backup: the volume is in them, nibe-auth is not
    (its own label). kubernetes/apps/nibe-bootstrap/kustomization.yaml says where the label goes."""

    def test_nibe_auth_carries_the_exclusion_label(self):
        self.assertEqual(unlabelled(nibe_auth_declarations()), [])
        bare = {"kind": "Secret", "metadata": {"name": "nibe-auth", "namespace": "nibe"}}
        other = copy.deepcopy(bare)
        other["metadata"]["labels"] = {"velero.io/exclude-from-backup": "false"}
        good = copy.deepcopy(bare)
        good["metadata"]["labels"] = {"velero.io/exclude-from-backup": "true"}
        self.assertEqual(unlabelled([("bare", bare), ("other", other), ("good", good)]), ["bare", "other"])

    def test_nibe_auth_holds_all_three_keys(self):
        # NIBE_OIDC_CLIENT_SECRET, NIBE_SESSION_SECRET and NIBE_SETTINGS_ENCRYPTION_KEY, in every nibe-auth declared
        # (key names; the values are encrypted)
        self.assertEqual(without_all_keys(nibe_auth_declarations()), [])
        full = {"kind": "Secret", "metadata": {"name": "nibe-auth"}, "stringData": dict.fromkeys(NIBE_AUTH_KEYS, "x")}
        cases = [("full", full), ("as data", {**full, "stringData": None, "data": dict.fromkeys(NIBE_AUTH_KEYS, "eA==")})]
        for key in sorted(NIBE_AUTH_KEYS):
            cut = copy.deepcopy(full)
            del cut["stringData"][key]
            cases.append((key, cut))
        self.assertEqual(without_all_keys(cases), sorted(NIBE_AUTH_KEYS))

    def test_nibe_git_auth_runs_only_with_nibe_auth_declared(self):
        unit = one(CLUSTER / "nibe-git-auth.yaml", "Kustomization", "nibe-git-auth")
        listed = bootstrap_listed()
        declared = [path for path, _ in nibe_auth_declarations(BOOTSTRAP)
                    if path.relative_to(BOOTSTRAP).as_posix() in listed]
        if unit["spec"].get("suspend") is not True:
            self.assertTrue(declared, "nibe-git-auth runs, so kubernetes/apps/nibe-bootstrap lists nibe-auth")
        text = (BOOTSTRAP / "kustomization.yaml").read_text(encoding="utf-8")
        self.assertIn('velero.io/exclude-from-backup: "true"', text)

    def test_the_volume_is_in_the_nightly_backups(self):
        schedules = one(VELERO, "HelmRelease")["spec"]["values"]["schedules"]
        nightly = [s["template"] for s in schedules.values() if not s.get("disabled")
                   and "*" in s["template"].get("includedNamespaces", [])]
        self.assertGreaterEqual(len(nightly), 2)
        for template in nightly:
            self.assertIs(template.get("defaultVolumesToFsBackup"), True)
            self.assertFalse([p for p in template.get("excludedNamespaces", []) if fnmatch.fnmatchcase("nibe", p)])


RUNBOOK = ROOT / "docs/runbooks/nibe.md"
FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
PROCEDURE_MARKER = re.compile(r"<!--\s*procedure:\s*([\w-]+)\s*-->")
HEADING = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]|$)")
INDENTED = re.compile(r"^(?: {4}|\t)\s*\S")
QUOTED = re.compile(r"^[ \t]{0,3}(?:>[ \t]?)+")  # the markers of a block quote, nested or not
END = "(the block ends)"  # after each block's lines (runbook_procedures), so that two blocks never read as one


def runbook_tokens(text):
    """The runbook `text` in text order, as (kind, value, first line, last line), lines counted from 0, each line read
    without its block-quote markers (`> `, nested or not), so that a quoted block or line is read as any other:
    - ("block", its body lines) for a fenced code block: three or more backticks or tildes, indented or not, any info
      string or none (a backtick fence's has no backtick), up to a fence of the same character at least as long, or
      to the end of the text;
    - ("marker", its id) for <!-- procedure: ID --> outside a block;
    - ("heading", None) for an ATX heading outside a block, which ends a marker's reach;
    - ("indented", its lines) for any other line indented four spaces or a tab (an indented code block's, or a list
      item's continuation), with each line after it that a trailing backslash continues, however indented, up to a
      blank line, a fence, a heading or a marker."""
    lines, tokens, i = [QUOTED.sub("", x) for x in text.split("\n")], [], 0
    while i < len(lines):
        m = FENCE_OPEN.match(lines[i])
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            close = re.compile(r"^[ \t]*%s{%d,}[ \t]*$" % (re.escape(m.group(1)[0]), len(m.group(1))))
            j = next((j for j in range(i + 1, len(lines)) if close.match(lines[j])), len(lines))
            tokens.append(("block", lines[i + 1:j], i, min(j, len(lines) - 1)))
            i = j + 1
            continue
        tokens += [("marker", marker.group(1), i, i) for marker in PROCEDURE_MARKER.finditer(lines[i])]
        if HEADING.match(lines[i]):
            tokens.append(("heading", None, i, i))
        elif INDENTED.match(lines[i]):
            j = i
            while (lines[j].endswith("\\") and j + 1 < len(lines) and lines[j + 1].strip()
                   and not (FENCE_OPEN.match(lines[j + 1]) or HEADING.match(lines[j + 1])
                            or PROCEDURE_MARKER.search(lines[j + 1]))):
                j += 1
            tokens.append(("indented", lines[i:j + 1], i, j))
            i = j
        i += 1
    return tokens


def runbook_procedures(text):
    """({procedure id, None outside every procedure, or "(indented)": the command lines}, [the markers' ids in text
    order]) of the runbook `text`. A marker holds the blocks after it up to the next marker or heading. In each line of
    a block, continuations are joined, comments dropped and each run of whitespace is one space; each block's lines
    are followed by END, so that where one block ends and the next begins is part of the procedure. Indented lines
    outside the blocks are never a procedure's: their continuations are joined, and each run of whitespace is one
    space (a comment is kept: it is read as well)."""
    blocks, markers, current = {}, [], None
    for kind, value, _, _ in runbook_tokens(text):
        if kind == "marker":
            current = value
            markers.append(current)
        elif kind == "heading":
            current = None
        elif kind == "indented":
            blocks.setdefault("(indented)", []).append(" ".join("\n".join(value).replace("\\\n", " ").split()))
        else:
            body = "\n".join(value).replace("\\\n", " ")
            blocks.setdefault(current, []).extend(
                [y for y in (" ".join(re.sub(r"(^|\s)#.*", "", x).split()) for x in body.splitlines()) if y] + [END])
    return blocks, markers


def go_seconds(duration):
    """A Flux or Velero duration of hours, minutes and seconds (spec.timeout, fsBackupTimeout), in seconds."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", duration)
    if not duration or not m:
        raise ValueError(duration)
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


FLUX_CLI = "flux --context admin@ai"
DISABLED = "kustomize.toolkit.fluxcd.io/reconcile"
CONTROLLER = {"kustomization": "kustomize-controller", "helmrelease": "helm-controller"}
VELERO = ROOT / "kubernetes/apps/backup/velero/helmrelease.yaml"


def wait_seconds(kind, name):
    """How long the runbook waits for the object's controller: the object's own spec.timeout in git."""
    path = {("kustomization", "nibe-operator"): CLUSTER / "nibe-operator.yaml",
            ("kustomization", "nibe"): CLUSTER / "nibe.yaml", ("helmrelease", "nibe"): APP / "helmrelease.yaml"}
    return go_seconds(one(path[kind, name], {"kustomization": "Kustomization", "helmrelease": "HelmRelease"}[kind],
                          name)["spec"]["timeout"])


def restore_seconds():
    """How long the runbook waits for a restore to end: Velero's fsBackupTimeout, the time it gives a filesystem
    restore."""
    return go_seconds(one(VELERO, "HelmRelease", "velero")["spec"]["values"]["configuration"]["fsBackupTimeout"])


def nibe_schedules():
    """The Velero schedules whose backups hold namespace nibe whole, by the name the chart gives each (velero-KEY, the
    release's name and the schedule's key): enabled, every namespace or nibe included, no excluded pattern that
    matches nibe, no list of kinds, and the volumes by filesystem backup. The restore takes a backup of these only."""
    schedules = one(VELERO, "HelmRelease", "velero")["spec"]["values"]["schedules"]
    return [f"velero-{key}" for key, s in schedules.items() if not s.get("disabled")
            and {"*", "nibe"} & set(s["template"].get("includedNamespaces") or [])
            and not [p for p in s["template"].get("excludedNamespaces") or [] if fnmatch.fnmatchcase("nibe", p)]
            and not s["template"].get("includedResources") and s["template"].get("defaultVolumesToFsBackup") is True]


def nibe_bindings():
    """How many bindings nibe-operator applies with app.kubernetes.io/part-of: nibe (the restore counts them back)."""
    return len([d for d in docs(OPS / "admission-guards.yaml") if d.get("kind") == "ValidatingAdmissionPolicyBinding"
                and (d["metadata"].get("labels") or {}).get("app.kubernetes.io/part-of") == "nibe"])


def hold(ns, kind, name, parent):
    """The runbook's recipe for one object ("Suspending a Flux object so that it stays suspended, and its controller is
    idle"): annotate it, suspend it, a run of its parent (whose failure alone is no STOP), `held` (the readback),
    `idle` (a new reconcile request, and the wait, at most the object's spec.timeout, until its controller has handled
    it). Every other step's failure is a STOP."""
    return [f"$K -n {ns} annotate --overwrite {kind} {name} {DISABLED}=disabled || STOP=1",
            f"{FLUX_CLI} suspend {kind} {name}" + ("" if ns == "flux-system" else f" -n {ns}") + " || STOP=1",
            f"{FLUX_CLI} reconcile kustomization {parent} -n flux-system || true",
            f"held {kind} {name} {ns} || STOP=1",
            f"idle {kind} {name} {ns} {wait_seconds(kind, name)} {CONTROLLER[kind]} || STOP=1"]


def helpers(bindings):
    """The helpers block, line by line, with the count of bindings that release_restore expects back."""
    return [
        'K="kubectl --context admin@ai --request-timeout=20s"',
        "secs() {",
        'SECS=$(date +%s) && case "$SECS" in "" | *[!0-9]*) false ;; esac',
        "}",
        "held() {",
        "got=$($K -n \"$3\" get \"$1\" \"$2\" -o jsonpath='{.spec.suspend} "
        "{.metadata.annotations.kustomize\\.toolkit\\.fluxcd\\.io/reconcile}') || got=\"(no read)\"",
        "[ \"$got\" = \"true disabled\" ] || { echo \"STOP: $1 $2 reads '$got', not 'true disabled'\"; return 1; }",
        "}",
        "idle() {",
        "was=$($K -n \"$3\" get \"$1\" \"$2\" -o jsonpath='{.status.lastHandledReconcileAt}') "
        "|| { echo \"STOP: $1 $2 could not be read\"; return 1; }",
        'T=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ) && [ -n "$T" ] && secs '
        '|| { echo "STOP: the clock could not be read"; return 1; }',
        "end=$((SECS + $4))",
        "$K -n \"$3\" annotate --overwrite \"$1\" \"$2\" reconcile.fluxcd.io/requestedAt=\"$T\" >/dev/null "
        "|| { echo \"STOP: $1 $2 could not be annotated\"; return 1; }",
        "while :; do",
        "now=$($K -n \"$3\" get \"$1\" \"$2\" -o jsonpath='{.status.lastHandledReconcileAt}') "
        "|| { echo \"STOP: $1 $2 could not be read\"; return 1; }",
        'secs || { echo "STOP: the clock could not be read"; return 1; }',
        'if [ "$SECS" -ge "$end" ]; then',
        "echo \"STOP: $1 $2 has not handled $T in $4 s. Check the $5 pod and its log:\"",
        "echo \" $K -n flux-system get pods -l app=$5; $K -n flux-system logs deploy/$5 --since=20m | grep $2\"",
        "return 1",
        "fi",
        "[ \"$now\" != \"$T\" ] || return 0",
        "[ \"$now\" = \"$was\" ] || { echo \"STOP: $1 $2 handled another request ($now), not $T\"; return 1; }",
        "sleep 5",
        "done",
        "}",
        "ended() {",
        'secs || { echo "WAIT: the clock could not be read"; return 1; }',
        "end=$((SECS + $2))",
        "while :; do",
        "got=$($K -n velero get restores.velero.io \"$1\" --ignore-not-found "
        "-o jsonpath='{.metadata.name} {.status.phase}') || got=\"(no read)\"",
        "case \"$got\" in",
        '"") [ -n "$UNSURE" ] || { echo "CHECK: there is no restore $1"; return 0; }',
        'echo "WAIT: there is no restore $1 (yet?), and its create did not return"; return 1 ;;',
        "\"$1 Completed\") return 0 ;;",
        "\"$1 PartiallyFailed\" | \"$1 Failed\" | \"$1 FailedValidation\")",
        "echo \"CHECK: restore $1 ended ${got#* }: velero --kubecontext admin@ai restore describe $1 --details\"",
        "return 0 ;;",
        "esac",
        'secs || { echo "WAIT: the clock could not be read"; return 1; }',
        "[ \"$SECS\" -lt \"$end\" ] || { echo \"WAIT: restore $1 reads '$got' after $2 s\"; return 1; }",
        "sleep 10",
        "done",
        "}",
        "quiet() {",
        "got=$($K -n velero get restores.velero.io "
        "-o jsonpath='{range .items[*]}{.metadata.name} {.status.phase}{\"\\n\"}{end}') "
        '|| { echo "WAIT: the restores could not be listed"; return 1; }',
        "got=$(printf '%s\\n' \"$got\" "
        "| awk '$1 ~ /^nibe-restore-/ && $2 !~ /^(Completed|PartiallyFailed|Failed|FailedValidation)$/') "
        '|| { echo "WAIT: the restores could not be filtered"; return 1; }',
        '[ -z "$got" ] || { echo "WAIT: a restore has not ended: $got"; return 1; }',
        "}",
        "resumed() {",
        "sus=$($K -n nibe get helmrelease nibe -o jsonpath='{.spec.suspend}') || sus=\"(no read)\"",
        'case "$sus" in "" | false) return 0 ;; esac',
        "echo \"CHECK: the HelmRelease reads suspend '$sus'; the fix in git: 'A HelmRelease suspended by hand'\"; return 1",
        "}",
        "release_restore() {",
        "LEFT=",
        'if [ -n "$R" ] && ! ended "$R" 0 || ! quiet; then',
        'echo "WAIT: nothing released; run release_restore again once the restore has ended. In a new shell: '
        'paste the"',
        'echo " helpers, then R=$R; HR=$HR; UNSURE=$UNSURE; release_restore"',
        "return 0",
        "fi",
        f"{FLUX_CLI} resume kustomization nibe-operator || LEFT=1",
        f"$K -n flux-system annotate kustomization nibe-operator {DISABLED}- || LEFT=1",
        'if got=$($K get validatingadmissionpolicybinding -l app.kubernetes.io/part-of=nibe -o name) '
        "&& n=$(printf '%s\\n' \"$got\" | awk 'NF { n++ } END { print n + 0 }'); then",
        f'[ "$n" -eq {bindings} ] || {{ echo "CHECK: $n bindings of nibe, not {bindings}"; LEFT=1; }}',
        'else echo "CHECK: the bindings of nibe could not be listed or counted"; LEFT=1; fi',
        f"$K -n flux-system annotate kustomization nibe {DISABLED}- || LEFT=1",
        f"{FLUX_CLI} reconcile kustomization flux-system -n flux-system || LEFT=1",
        "$K -n flux-system get kustomization nibe -o jsonpath='{.spec.suspend}{\"\\n\"}' || LEFT=1",
        'if [ -n "$HR" ]; then',
        f"$K -n nibe annotate helmrelease nibe {DISABLED}- || LEFT=1",
        f"{FLUX_CLI} reconcile kustomization nibe -n flux-system || LEFT=1",
        "resumed || LEFT=1",
        "fi",
        LEFT_CHECK,
        "}",
        END,
    ]


# A release's last line.
LEFT_CHECK = ('[ -z "$LEFT" ] || echo "CHECK: a step of the release failed (above); once its cause is fixed, run it'
              ' again"')
# Before any hold of the rollback and of the HelmRelease by hand: the helpers (K among them) and flux, or a STOP.
PREFLIGHT = ('STOP=; [ -n "$K" ] && type secs held idle flux >/dev/null 2>&1 '
             '|| { echo "STOP: the helpers above (K among them) or flux are missing"; STOP=1; }')
# With a STOP there, the paste holds nothing and releases nothing.
STOPPED_BEFORE = ['if [ -n "$STOP" ]; then',
                  'echo "STOPPED before any hold: this paste held nothing and released nothing"',
                  "else"]
# Before the first hold of the restore and of the rollback: neither nibe-operator nor nibe is still held (annotated
# reconcile) by an earlier procedure. Both releases resume nibe-operator, which applies the three bindings a restore
# lifts, so a rollback pasted during a restore (or a second restore) would release them mid-restore.
EARLIER_HOLDS = [
    "for u in nibe-operator nibe; do",
    'if got=$($K -n flux-system get kustomization "$u" '
    "-o jsonpath='{.metadata.annotations.kustomize\\.toolkit\\.fluxcd\\.io/reconcile}'); then",
    "[ -z \"$got\" ] || { echo \"STOP: kustomization $u is held (reconcile '$got'): see 'An earlier hold'\"; STOP=1; }",
    'else echo "STOP: kustomization $u could not be read; it shows no hold: release nothing, paste again"; STOP=1; fi',
    "done"]
# Each release block's first lines: without the helpers, it releases nothing.
RELEASE_GUARD = ["LEFT=",
                 'if [ -z "$K" ] || ! type resumed >/dev/null 2>&1; then',
                 'echo "WAIT: the helpers are not defined; nothing released: paste the helpers block, then this block'
                 ' again"',
                 "else"]


@functools.lru_cache(maxsize=None)
def sequences():
    """Each procedure of the runbook, by its marker's id, line by line and block by block (END ends each block): the
    order is the procedure. Before any hold, step 0 reads all that the procedure needs (the helpers and the tools;
    for the restore and the rollback also no earlier hold of nibe-operator or nibe; for the restore also a Completed
    backup of a schedule that holds nibe, no restore named nibe-restore-* still running, the HelmRelease's lookup and
    the restore's name), and a STOP there
    holds and releases nothing (the restore's leaves R, HR and UNSURE as they were). The
    HelmRelease nibe (when a read finds it; a failed read is a STOP) is held before the unit nibe and the unit nibe
    before nibe-operator (a run of nibe depends on nibe-operator); the HelmRelease is checked again once nibe is idle;
    every hold is read again just before the deletion; a binding is deleted only inside `if [ -z "$STOP" ]`, after
    every object of its procedure is held and idle; the release runs whatever stopped after a hold, once the restore
    (if one was created) and every restore named nibe-restore-* have ended; a release step's failure sets LEFT, not
    STOP; and a release block without the helpers releases nothing."""
    hr = hold("nibe", "helmrelease", "nibe", "nibe")
    operator = hold("flux-system", "kustomization", "nibe-operator", "flux-system")
    schedules = nibe_schedules()
    return {
        "helpers": helpers(nibe_bindings()),
        "restore": [
            "STOP=",
            '[ -n "$K" ] && type secs held idle ended quiet resumed release_restore flux velero timeout awk '
            '>/dev/null 2>&1 '
            '|| { echo "STOP: the helpers above (K among them), flux, velero, timeout or awk are missing"; STOP=1; }',
        ] + EARLIER_HOLDS + [
            "got=$($K -n velero get backups.velero.io \"$BACKUP\" "
            "-o jsonpath='{.status.phase} {.metadata.labels.velero\\.io/schedule-name}') || got=\"(no read)\"",
            'case "$got" in',
            " | ".join(f'"Completed {s}"' for s in schedules) + ") ;;",
            f"*) echo \"STOP: backup '$BACKUP' reads '$got', not Completed of {' or '.join(schedules)}\"; STOP=1 ;;",
            "esac",
            "quiet || STOP=1",
            "hr=$($K -n nibe get helmrelease nibe --ignore-not-found -o name) "
            "|| { echo \"STOP: the HelmRelease could not be read\"; STOP=1; }",
            'r=nibe-restore-$(date -u +%Y%m%d-%H%M%S) && [ "$r" != nibe-restore- ] '
            '|| { echo "STOP: the clock could not be read"; STOP=1; }',
        ] + STOPPED_BEFORE + [
            'R=$r; HR=$hr; UNSURE=',
            'if [ -n "$HR" ]; then'] + hr + ["fi"] + hold("flux-system", "kustomization", "nibe", "flux-system") + [
            "now=$($K -n nibe get helmrelease nibe --ignore-not-found -o jsonpath='{.metadata.name} {.spec.suspend}') "
            "|| now=\"(no read)\"",
            "[ \"$now\" = \"${HR:+nibe true}\" ] || { echo \"STOP: the HelmRelease reads '$now' after step 1\"; STOP=1; }",
        ] + operator + [
            'if [ -z "$STOP" ]; then',
            'if [ -n "$HR" ]; then held helmrelease nibe nibe || STOP=1; fi',
            "held kustomization nibe flux-system || STOP=1",
            "held kustomization nibe-operator flux-system || STOP=1",
            "fi",
            'if [ -z "$STOP" ]; then',
            "$K delete validatingadmissionpolicybinding nibe-helmrelease-scope nibe-fence-workloads nibe-fence-objects"
            " || STOP=1",
            "fi",
            'if [ -z "$STOP" ]; then',
            'echo "RESTORE: R=$R; HR=$HR (for a release from a new shell)"',
            "timeout 60 velero --kubecontext admin@ai restore create \"$R\" --from-backup \"$BACKUP\""
            " --include-namespaces nibe --exclude-resources helmreleases.helm.toolkit.fluxcd.io || UNSURE=1",
            f'ended "$R" {restore_seconds()} || STOP=1',
            'else R=; echo "STOPPED: nothing restored; step 6 releases what is held"; fi',
            "release_restore",
            "fi",
            END,
            # after activation, if nibe still reads true: resume it, and the HelmRelease's run and readback again
        ] + RELEASE_GUARD + [
            f"{FLUX_CLI} resume kustomization nibe || LEFT=1",
            'if [ -n "$HR" ]; then',
            f"{FLUX_CLI} reconcile kustomization nibe -n flux-system || LEFT=1",
            "resumed || LEFT=1",
            "fi",
            LEFT_CHECK,
            "fi",
            END],
        "rollback": [PREFLIGHT] + EARLIER_HOLDS + STOPPED_BEFORE + operator + [
            'if [ -z "$STOP" ]; then held kustomization nibe-operator flux-system || STOP=1; fi',
            'if [ -z "$STOP" ]; then',
            "$K delete validatingadmissionpolicybinding nibe-heat-pump-probe-hosts || STOP=1",
            "fi",
            '[ -z "$STOP" ] || echo "STOPPED: the binding stays; release the unit now with the block below, without a'
            ' revert"',
            "fi",
            END,
        ] + RELEASE_GUARD + [
            f"{FLUX_CLI} resume kustomization nibe-operator || LEFT=1",
            f"$K -n flux-system annotate kustomization nibe-operator {DISABLED}- || LEFT=1",
            "gone=$($K get validatingadmissionpolicy nibe-heat-pump-probe-hosts --ignore-not-found -o name) "
            "|| gone=\"(no read)\"",
            "[ -z \"$gone\" ] || echo \"CHECK: the policy reads '$gone', not NotFound (as expected only after a"
            " STOP)\"",
            LEFT_CHECK,
            "fi",
            END],
        "helmrelease-by-hand": [PREFLIGHT] + STOPPED_BEFORE + hr + [
            '[ -z "$STOP" ] || echo "STOPPED: the HelmRelease may not be held; release it with the block below"',
            "fi",
            END,
        ] + RELEASE_GUARD + [
            f"$K -n nibe annotate helmrelease nibe {DISABLED}- || LEFT=1",
            f"{FLUX_CLI} reconcile kustomization nibe -n flux-system || LEFT=1",
            "resumed || LEFT=1",
            LEFT_CHECK,
            "fi",
            END],
    }


# What only those procedures may run.
HELD_VERB = re.compile(r"\bflux\b.*\b(suspend|resume)\b|\bdelete validatingadmissionpolicy|\brestore create\b|"
                       r"reconcile=disabled|reconcile-(\s|$)")


def sequence_problems(blocks, markers):
    """What differs between the runbook (runbook_procedures: `blocks`, `markers`) and sequences(): a procedure
    marked other than once, or its lines other than its sequence, line for line; a marker of no known procedure; or a
    suspend, resume, annotation removal, binding deletion or restore outside the known procedures."""
    problems = []
    for pid, want in sequences().items():
        if markers.count(pid) != 1:
            problems.append(f"{pid}: marked {markers.count(pid)} times")
        got = blocks.get(pid, [])
        for i in range(max(len(got), len(want))):
            g, w = (got[i] if i < len(got) else None), (want[i] if i < len(want) else None)
            if g != w:
                problems.append(f"{pid}, line {i + 1}: {g!r}, not {w!r}")
                break
    problems += [f"unknown procedure {pid}" for pid in markers if pid not in sequences()]
    for pid, lines in blocks.items():
        if pid not in sequences():
            problems += [f"{pid or 'outside the procedures'}: {x!r}" for x in lines if HELD_VERB.search(x)]
    return problems


def procedure_blocks(text, pid):
    """The blocks of procedure `pid` in `text` (runbook_tokens' "block" tokens), in text order."""
    out, current = [], None
    for token in runbook_tokens(text):
        if token[0] == "marker":
            current = token[1]
        elif token[0] == "heading":
            current = None
        elif token[0] == "block" and current == pid:
            out.append(token)
    return out


def insert_lines(text, at, new):
    """`text` with the lines `new` inserted before line `at` (counted from 0)."""
    lines = text.split("\n")
    return "\n".join(lines[:at] + new + lines[at:])


class Runbook(unittest.TestCase):
    """docs/runbooks/nibe.md. What this proves: each procedure there (by its `procedure` marker) equals sequences(),
    line by line and block by block, and no other code block of the runbook, in any fence, quoted or not, suspends,
    resumes, removes the annotation, deletes a binding or restores. What it does not prove: that the order is right,
    and how the blocks behave when a shell runs them; here they are text. Both rest on the review of hold() and
    sequences() (the runbook's section "Suspending a Flux object ..." says why each step is where it is), and the
    behaviour on runs of the blocks against fakes of kubectl, flux and velero, outside this test. The controls below
    show only that the comparison sees every line, every fence and every block's end; they are not an independent
    check of the order."""

    def test_each_procedure_is_its_sequence(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        blocks, markers = runbook_procedures(text)
        self.assertEqual(sequence_problems(blocks, markers), [])
        # controls on the parsed procedures: each line dropped, moved to the front, or swapped with the next
        for pid in sequences():
            lines = blocks[pid]
            for i in range(len(lines)):
                changed = {"dropped": lines[:i] + lines[i + 1:],
                           "moved to the front": [lines[i]] + lines[:i] + lines[i + 1:]}
                if i + 1 < len(lines) and lines[i] != lines[i + 1]:
                    changed["swapped with the next"] = lines[:i] + [lines[i + 1], lines[i]] + lines[i + 2:]
                for what, new in changed.items():
                    if new == lines:
                        continue
                    with self.subTest(procedure=pid, line=lines[i], change=what):
                        self.assertNotEqual(sequence_problems({**blocks, pid: new}, markers), [])

    def test_a_procedure_that_resumes_nibe_operator_stops_while_it_is_held(self):
        # A release that resumes nibe-operator applies the three bindings a restore lifts. So each procedure whose
        # blocks resume it (the rollback's release, and the restore's through release_restore) first checks, before
        # its first hold, that no earlier hold of nibe-operator or nibe is in place; a rollback pasted while a restore
        # runs is then a STOP, and holds and releases nothing.
        blocks, _ = runbook_procedures(RUNBOOK.read_text(encoding="utf-8"))
        resumes = sorted(pid for pid, lines in blocks.items() if pid != "helpers" and any(
            re.search(r"\bresume kustomization nibe-operator\b|\brelease_restore\b", x) for x in lines))
        self.assertEqual(resumes, ["restore", "rollback"])
        for pid in resumes:
            lines = blocks[pid]
            holds = [i for i, x in enumerate(lines) if "reconcile=disabled" in x]
            self.assertTrue(holds, f"{pid} holds nothing")
            first_hold = holds[0]
            at = [i for i in range(first_hold) if lines[i:i + len(EARLIER_HOLDS)] == EARLIER_HOLDS]
            with self.subTest(procedure=pid):
                self.assertEqual(len(at), 1, "the check of earlier holds, once, before the first hold")
                self.assertIn("nibe-operator nibe", lines[at[0]])

    def test_the_parser_sees_every_fence_and_marker(self):
        # Every case is built from the parsed runbook (runbook_tokens), or appended to it: none names a heading or
        # copies a line of it, so that rewording the prose never fails this test.
        text = RUNBOOK.read_text(encoding="utf-8")
        suspend = f"{FLUX_CLI} suspend kustomization nibe-operator"
        restore_last = procedure_blocks(text, "restore")[-1]
        by_hand_last = procedure_blocks(text, "helmrelease-by-hand")[-1]
        cases = {
            "a ```bash block": text + f"\n```bash\n{suspend}\n```\n",
            "a ```shell block": text + f"\n```shell\n{suspend}\n```\n",
            "a bare ``` block": text + f"\n```\n{suspend}\n```\n",
            "a ~~~ block": text + f"\n~~~sh\n{suspend}\n~~~\n",
            "a ~~~~ block": text + f"\n~~~~\n{suspend}\n~~~~\n",
            "a ```` block, its suspend after a ``` line": text + f"\n````sh\necho\n```\n{suspend}\n````\n",
            "a fence indented in a list item": text + f"\n1. a step:\n\n   ```sh\n   {suspend}\n   ```\n",
            "a fence indented four spaces": text + f"\n- a step:\n\n    ```sh\n    {suspend}\n    ```\n",
            "a block never closed": text + f"\n```sh\n{suspend}\n",
            "an indented code block": text + f"\n    {suspend}\n",
            "a deletion in a second block": text + "\n```sh\n$K delete validatingadmissionpolicybinding nibe-fence-objects\n```\n",
            "a restore under a heading after a procedure": insert_lines(
                text, restore_last[3] + 1, ["", "### More", "", "```bash",
                                            "velero --kubecontext admin@ai restore create --from-backup x", "```"]),
            "an unknown procedure": text + f"\n<!-- procedure: other -->\n```sh\n{suspend}\n```\n",
            "a procedure marked twice": text + "\n<!-- procedure: rollback -->\n",
            "a procedure unmarked": re.sub(r"<!--\s*procedure:\s*rollback\s*-->", "", text),
            "a suspend in the last block of the HelmRelease by hand": insert_lines(
                text, by_hand_last[2] + 1, [f"{FLUX_CLI} suspend helmrelease nibe -n nibe"]),
            "a fence in a block quote": text + f"\n> ```sh\n> {suspend}\n> ```\n",
            "a fence in a nested block quote": text + f"\n> > ~~~\n> > {suspend}\n> > ~~~\n",
        }
        # two blocks of a procedure made one (the closing fence, the prose after it and the next opening fence
        # removed): a release block that runs only on a condition would then run with the block before it
        lines = text.split("\n")
        for pid in sequences():
            found = procedure_blocks(text, pid)
            for (_, _, _, end), (_, _, start, _) in zip(found, found[1:]):
                cases[f"two blocks of {pid} as one, from line {end + 1}"] = "\n".join(lines[:end] + lines[start + 1:])
        self.assertGreaterEqual(len([c for c in cases if c.startswith("two blocks")]), 3)
        for what, new in cases.items():
            self.assertNotEqual(new, text, what)
            with self.subTest(what):
                self.assertNotEqual(sequence_problems(*runbook_procedures(new)), [])
        # controls: every heading renamed (the markers, not the headings, name the procedures); every fence of the
        # runbook's blocks made four backticks with the info string bash; every block indented as in a list item;
        # every block in a block quote
        renamed = re.sub(r"^(#{1,6}) ", r"\1 Renamed: ", text, flags=re.M)
        fenced, indented, quoted = list(lines), list(lines), list(lines)
        for _, _, first, last in [t for t in runbook_tokens(text) if t[0] == "block"]:
            fenced[first], fenced[last] = "````bash", "````"
            for i in range(first, last + 1):
                indented[i] = "   " + lines[i] if lines[i] else ""
                quoted[i] = "> " + lines[i]
        for what, new in (("headings renamed", renamed), ("fences of four backticks", "\n".join(fenced)),
                          ("blocks indented", "\n".join(indented)), ("blocks quoted", "\n".join(quoted))):
            self.assertNotEqual(new, text, what)
            with self.subTest(control=what):
                self.assertEqual(sequence_problems(*runbook_procedures(new)), [])

    def test_each_wait_is_the_objects_timeout(self):
        self.assertEqual([go_seconds(x) for x in ("5m", "10m", "1h2m3s", "90s", "150m")], [300, 600, 3723, 90, 9000])
        for bad in ("", "5", "5x", "m"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                go_seconds(bad)
        # each object the runbook holds declares its spec.timeout (hold() reads it), and the runbook waits that long;
        # the restore's wait is Velero's fsBackupTimeout, and the release counts the bindings nibe-operator applies
        every = " ".join(" ".join(v) for v in sequences().values())
        for kind, name in (("kustomization", "nibe-operator"), ("kustomization", "nibe"), ("helmrelease", "nibe")):
            with self.subTest(kind=kind, name=name):
                self.assertGreater(wait_seconds(kind, name), 0)
                self.assertIn(f"idle {kind} {name} ", every)
        self.assertGreater(restore_seconds(), 0)
        self.assertIn(f'ended "$R" {restore_seconds()} ', every)
        self.assertGreater(nibe_bindings(), 3)
        self.assertIn(f'[ "$n" -eq {nibe_bindings()} ]', every)


if __name__ == "__main__":
    unittest.main()
