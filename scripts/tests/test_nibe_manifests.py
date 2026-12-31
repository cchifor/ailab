#!/usr/bin/env python3
"""The ailab side of the NIBE heat-pump app (clusters/ai/nibe*.yaml, infrastructure/nibe-operator): who may reach its
pods (the edge proxy only, as defence in depth: the app has its own Keycloak login), where its pods may go (Keycloak
through Cloudflare; the heat pump, which no other namespace may reach), how the edge publishes it (Access, then the
proxy's tunnel listener), its Keycloak realm (staged until its client secret exists), what its Flux units apply (a
suspended source pinned to one commit), which nodes its pods run on (the three the heat-pump firewall admits), and
that no pod in nibe holds an API token or runs as the Helm applier (the admission guards' CEL, evaluated).

    python3 -m unittest scripts.tests.test_nibe_manifests

The live proof of the ingress limit is scripts/edge/nibe-ingress-check.sh, after deploy.
"""
import json
import re
import unittest
from pathlib import Path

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
        self.assertEqual(dns["toPorts"][0]["ports"], [{"port": "53", "protocol": "ANY"}])
        self.assertIn("dns", dns["toPorts"][0]["rules"])  # through the DNS proxy, which feeds toFQDNs
        self.assertEqual(fqdn, {"toFQDNs": [{"matchName": "id.chifor.me"}],
                                "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]})

    def test_keycloak_stays_closed_to_the_cluster(self):
        # The back-channel goes through Cloudflare: Keycloak's own policy still admits only the tunnel and the proxy.
        np = one(ROOT / "kubernetes/apps/apps/keycloak/network-policy.yaml", "NetworkPolicy")
        peers = [p["podSelector"]["matchLabels"]["app.kubernetes.io/name"] for r in np["spec"]["ingress"] for p in r["from"]]
        self.assertCountEqual(peers, ["cloudflared", "edge-proxy"])


class Edge(unittest.TestCase):
    def setUp(self):
        self.reg = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        cm = one(EDGE / "cloudflared.yaml", "ConfigMap", "cloudflared-config")
        self.rules = yaml.safe_load(cm["data"]["config.yaml"])["ingress"]

    def test_registry_host(self):
        h = self.reg["hosts"]["nibe"]
        self.assertEqual({k: h[k] for k in ("exposure", "edge", "auth", "access_gated", "lan_dns")},
                         {"exposure": "public", "edge": "tunnel", "auth": "native", "access_gated": True,
                          "lan_dns": False})
        self.assertNotIn("authelia_group", h)
        self.assertEqual(h["backend"], {"url": "http://nibe.nibe.svc.cluster.local:80"})
        self.assertTrue(h.get("publish", True))
        # anonymous: the SPA (its login page), and /auth/login starts the realm's sign-in
        self.assertIn({"path": "/", "status": 200}, h["smoke"])
        self.assertIn({"path": "/auth/login", "status": 303,
                       "location_contains": "https://id.chifor.me/realms/nibe/protocol/openid-connect/auth"}, h["smoke"])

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

    def test_access_app_before_the_record(self):
        tf = (ROOT / "kubernetes/infra/cloudflare/access.tf").read_text(encoding="utf-8")
        m = re.search(r'resource "cloudflare_zero_trust_access_application" "nibe" \{(.*?)\n\}', tf, re.S)
        self.assertTrue(m, "no Access application `nibe`")
        body = m.group(1)
        self.assertRegex(body, r'\n\s*domain\s*=\s*"nibe\.chifor\.me"\n')
        self.assertRegex(body, r'\n\s*type\s*=\s*"self_hosted"\n')
        self.assertRegex(body, r'policies\s*=\s*\[\{ id = cloudflare_zero_trust_access_policy\.allow_me\.id, precedence = 1 \}\]')
        self.assertNotIn("bypass", body)
        dns = (ROOT / "kubernetes/infra/cloudflare/dns.tf").read_text(encoding="utf-8")
        self.assertIn("cloudflare_zero_trust_access_application.nibe,", dns)
        rec = json.loads((ROOT / "kubernetes/edge/dns-records.json").read_text(encoding="utf-8"))
        self.assertEqual({k: rec["records"]["nibe"][k] for k in ("type", "proxied")}, {"type": "CNAME", "proxied": True})


KEYCLOAK = ROOT / "kubernetes/apps/apps/keycloak"
BOOTSTRAP = ROOT / "kubernetes/apps/nibe-bootstrap"
PLACEHOLDER = "${NIBE_OIDC_CLIENT_SECRET}"


def sops_keys(path, name):
    """The stringData/data key names of Secret `name` in a SOPS file (names are plaintext, values ENC[...])."""
    if not path.exists():
        return set()
    for d in docs(path):
        if d.get("kind") == "Secret" and d["metadata"]["name"] == name:
            return set(d.get("stringData") or {}) | set(d.get("data") or {})
    return set()


class KeycloakRealm(unittest.TestCase):
    def setUp(self):
        self.realm = json.loads((KEYCLOAK / "realm-nibe.json").read_text(encoding="utf-8"))
        gen = yaml.safe_load((KEYCLOAK / "kustomization.yaml").read_text(encoding="utf-8"))["configMapGenerator"]
        (self.realms,) = [g["files"] for g in gen if g["name"] == "keycloak-realms"]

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

    def test_imported_only_with_its_secret(self):
        # Listing the realm without NIBE_OIDC_CLIENT_SECRET in Keycloak's Secret would import the literal placeholder
        # as the client secret, and the import never revisits a realm. The app's copy must be there too.
        # This sees key NAMES only (the values are encrypted). That both copies hold the same value is checked at
        # activation, by comparing their digests (the PR's activation step): that comparison is the real check.
        if "realm-nibe.json" not in self.realms:
            return
        self.assertIn("NIBE_OIDC_CLIENT_SECRET", sops_keys(KEYCLOAK / "keycloak-secrets.sops.yaml", "keycloak-secrets"))
        self.assertIn("NIBE_OIDC_CLIENT_SECRET", sops_keys(BOOTSTRAP / "nibe-auth.sops.yaml", "nibe-auth"))
        self.assertIn("nibe-auth.sops.yaml", yaml.safe_load((BOOTSTRAP / "kustomization.yaml").read_text(
            encoding="utf-8"))["resources"])


APP = ROOT / "kubernetes/apps/nibe"


class FluxUnit(unittest.TestCase):
    """The qnap-csi pattern: the HelmRelease is this repo's, the app's repository gives the chart and its values files."""

    def test_suspended_unit_applies_this_repo(self):
        ks = one(CLUSTER / "nibe.yaml", "Kustomization")["spec"]
        self.assertIs(ks["suspend"], True)
        self.assertEqual(ks["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertEqual(ks["path"], "./kubernetes/apps/nibe")
        self.assertNotIn("serviceAccountName", ks)  # applied as Flux, from main: no identity of the app's
        self.assertNotIn("decryption", ks)
        self.assertEqual(ks["dependsOn"], [{"name": "nibe-operator"}, {"name": "nibe-git-auth"}])
        auth = one(CLUSTER / "nibe-git-auth.yaml", "Kustomization")["spec"]
        self.assertIs(auth["suspend"], True)
        self.assertEqual(auth["decryption"], {"provider": "sops", "secretRef": {"name": "sops-age"}})
        self.assertEqual(auth["dependsOn"], [{"name": "nibe-operator"}])  # nibe-auth lands in the nibe namespace

    def test_the_source_ships_only_the_chart(self):
        src = one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]
        self.assertEqual(src["secretRef"], {"name": "nibe-deploy-key"})
        self.assertEqual(src["ignore"].split("\n")[:4], ["/*", "!/deploy/", "/deploy/*", "!/deploy/helm/"])

    def test_the_source_is_suspended_and_pinned(self):
        # Suspended until activation (no deploy key yet), and pinned to one commit: every app version that reaches the
        # heat pump's one admitted workload comes through a PR here. With `branch` too, the commit must be on main.
        src = one(CLUSTER / "nibe.yaml", "GitRepository", "nibe")["spec"]
        self.assertIs(src["suspend"], True)
        self.assertEqual(sorted(src["ref"]), ["branch", "commit"])  # no tag, semver or name to follow instead
        self.assertEqual(src["ref"]["branch"], "main")
        self.assertRegex(src["ref"]["commit"], r"^[0-9a-f]{40}$")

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
# itself: has(), size(), the all/exists macros, field selection, ! && || == != ?:, string, int and bool literals and
# parentheses.
# Anything else raises, so a policy that outgrows the subset fails here rather than passing untested. A missing field
# raises too: in the API server that is an evaluation error, and with failurePolicy Fail the request is refused.
_CEL_TOKEN = re.compile(r"\s*(?:(?P<str>'[^'\\]*')|(?P<num>\d+)|(?P<id>[A-Za-z_]\w*)|(?P<op>&&|\|\||==|!=|[!?:.(),]))")
_CEL_LEVELS = (("||",), ("&&",), ("==", "!="))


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
        while self.peek() == ".":
            self.take()
            kind, name = self.take()
            if kind != "id":
                raise ValueError(f"field name expected, got {name!r}")
            node = ("call", name, node, self.args()) if self.peek() == "(" else (".", node, name)
        return node

    def args(self):
        self.take("(")
        out = []
        while self.peek() != ")":
            out.append(self.ternary())
            if self.peek() == ",":
                self.take(",")
        self.take(")")
        return out

    def primary(self):
        kind, val = self.take()
        if val == "(":
            node = self.ternary()
            self.take(")")
            return node
        if kind == "str":
            return ("lit", val[1:-1])
        if kind == "num":
            return ("lit", int(val))
        if val in ("true", "false"):
            return ("lit", val == "true")
        if kind == "id":
            return ("call", val, None, self.args()) if self.peek() == "(" else ("id", val)
        raise ValueError(f"CEL outside the subset: {val!r}")


def _truth(v):
    if not isinstance(v, bool):
        raise TypeError(f"not a bool: {v!r}")
    return v


def cel(node, env):
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "id":
        return env[node[1]]
    if op == ".":
        return cel(node[1], env)[node[2]]  # KeyError: no such key, an evaluation error
    if op == "!":
        return not _truth(cel(node[1], env))
    if op == "&&":
        return _truth(cel(node[1], env)) and _truth(cel(node[2], env))
    if op == "||":
        return _truth(cel(node[1], env)) or _truth(cel(node[2], env))
    if op in ("==", "!="):
        a, b = cel(node[1], env), cel(node[2], env)
        if type(a) is not type(b):
            raise TypeError(f"no such overload: {a!r} {op} {b!r}")
        return (a == b) == (op == "==")
    if op == "?:":
        return cel(node[2] if _truth(cel(node[1], env)) else node[3], env)
    name, target, args = node[1], node[2], node[3]
    if name == "has" and target is None and len(args) == 1 and args[0][0] == ".":
        base = cel(args[0][1], env)
        if not isinstance(base, dict):
            raise TypeError(f"has() on {base!r}")
        return args[0][2] in base
    if name == "size" and target is None and len(args) == 1:
        return len(cel(args[0], env))
    if name in ("all", "exists") and target is not None and len(args) == 2 and args[0][0] == "id":
        items = cel(target, env)
        if not isinstance(items, list):
            raise TypeError(f"{name}() on {items!r}")
        results = (_truth(cel(args[1], {**env, args[0][1]: x})) for x in items)
        return all(results) if name == "all" else any(results)
    raise ValueError(f"CEL outside the subset: {name}()")


def refusals(policy, obj):
    """The messages of the validations `obj` fails under `policy`: [] means admitted."""
    spec, env = policy["spec"], {"object": obj}
    try:
        env["variables"] = {}
        for v in spec.get("variables") or []:
            env["variables"][v["name"]] = cel(_Cel(v["expression"]).tree, env)
    except (KeyError, TypeError) as err:
        return [f"variable: {err!r}"]
    out = []
    for v in spec["validations"]:
        try:
            ok = cel(_Cel(v["expression"]).tree, env)
        except (KeyError, TypeError):
            ok = False
        if ok is not True:
            out.append(v["message"])
    return out


GUARDS = OPS / "admission-guards.yaml"
# cchifor/nibe 4ebb12a1 (#2's head), `helm template` with both values files and this repo's inline values: what
# admission reads of the chart's only pod template. Its ServiceAccount `nibe` also sets
# automountServiceAccountToken: false.
CHART_POD = {
    "serviceAccountName": "nibe", "automountServiceAccountToken": False,
    "nodeSelector": {"ailab.io/agent-pool": "true"},
    "containers": [{"name": "nibe", "image": "registry.chifor.me/nibe/nibe:v0.1.0"}],
    "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "nibe-data"}}, {"name": "tmp", "emptyDir": {}}],
}


def workload(kind, pod_spec):
    """`kind` holding `pod_spec` where that kind keeps its pods' spec."""
    meta = {"name": "x", "namespace": "nibe"}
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
        env = {"object": {"a": "x", "l": [{"b": 1}, {}]}}
        for src, want in (("has(object.a) && object.a == 'x'", True), ("!has(object.z) || object.z == 'x'", True),
                          ("object.l.all(v, !has(v.b) || v.b == 1)", True), ("object.l.exists(v, has(v.c))", False),
                          ("size(object.l) == 2 ? object.a != 'x' : true", False)):
            self.assertIs(cel(_Cel(src).tree, env), want, src)
        with self.assertRaises(KeyError):
            cel(_Cel("object.z == 'x'").tree, env)
        with self.assertRaises(ValueError):
            cel(_Cel("object.l.exists_one(v, true)").tree, env)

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


if __name__ == "__main__":
    unittest.main()
