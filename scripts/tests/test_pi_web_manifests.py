"""pi-web's manifests (kubernetes/apps/apps/pi-web) hold the properties the design depends on.

The ones that matter most are not visible in a kustomize build passing: the Claude block is the
NetworkPolicy (Pi cannot disable its built-in Anthropic sign-in, and the tunnel bypasses the edge
proxy), the server exits when idle unless told not to, and the pod is a shell holding the owner's
subscription tokens, so only the edge may reach it. Design:
docs/superpowers/specs/2026-12-11-pi-web-design.md; ADR 0046.

Run: python -m unittest scripts.tests.test_pi_web_manifests -v
"""
import ipaddress
import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "kubernetes" / "apps" / "apps" / "pi-web"
# Repository, a release tag and a digest; not one exact version, so a Renovate bump passes unchanged.
IMAGE_RE = re.compile(r"^ghcr\.io/agegr/pi-web:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")
ANTHROPIC = ["160.79.104.0/23", "153.61.224.0/22"]


def docs(name):
    with open(APP / name, encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d]


def one(name, kind):
    found = [d for d in docs(name) if d["kind"] == kind]
    assert len(found) == 1, f"{name}: expected one {kind}, got {len(found)}"
    return found[0]


class Workload(unittest.TestCase):
    def setUp(self):
        self.dep = one("deployment.yaml", "Deployment")
        self.pod = self.dep["spec"]["template"]["spec"]
        self.main = next(c for c in self.pod["containers"] if c["name"] == "pi-web")
        self.all = self.pod["containers"] + self.pod.get("initContainers", [])

    def test_image_pinned(self):
        for c in self.all:
            self.assertRegex(c["image"], IMAGE_RE, c["name"])
        # the seed runs with the same node and the same Pi as the server it configures
        self.assertEqual(len({c["image"] for c in self.all}), 1)

    def test_env(self):
        env = {e["name"]: e.get("value") for e in self.main["env"]}
        self.assertEqual(env["PI_WEB_ALLOWED_HOSTS"], "pi.chifor.me")
        # PI_WEB_IDLE_TIMEOUT_MS is a per-SESSION sleep (default 10 min; a session restarts on its next use),
        # not a server exit. 0 would keep every session ever opened loaded until the pod restarts.
        self.assertNotIn("PI_WEB_IDLE_TIMEOUT_MS", env)
        self.assertEqual(env["PI_WEB_SKIP_VERSION_CHECK"], "1")
        self.assertNotIn("PI_WEB_PASSWORD", env)
        self.assertNotIn("envFrom", self.main)

    def test_pod_security(self):
        self.assertEqual(self.dep["spec"]["replicas"], 1)
        self.assertEqual(self.dep["spec"]["strategy"]["type"], "Recreate")
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        sc = self.pod["securityContext"]
        self.assertEqual((sc["runAsUser"], sc["runAsGroup"], sc["fsGroup"]), (1000, 1000, 1000))
        for c in self.all:
            csc = c["securityContext"]
            self.assertIs(csc["runAsNonRoot"], True, c["name"])
            self.assertIs(csc["allowPrivilegeEscalation"], False, c["name"])
            self.assertEqual(csc["capabilities"]["drop"], ["ALL"], c["name"])
            self.assertNotIn("add", csc["capabilities"], c["name"])

    def test_seed_init(self):
        init = next(c for c in self.pod["initContainers"] if c["name"] == "seed-config")
        self.assertEqual(init["command"], ["node", "/seed/seed-config.mjs", "/home/node/.pi/agent", "/seed"])
        mounts = {m["mountPath"]: m["name"] for m in init["volumeMounts"]}
        self.assertEqual(mounts["/home/node"], "home")
        self.assertIn("/seed", mounts)

    def test_next_dir_writable_with_read_only_root(self):
        # bin/pi-web.js rewrites .next/prerender-manifest.json at start with fresh preview-mode secrets; on a
        # read-only .next it only warns, and the image's published previewModeId then skips proxy.ts (the Host,
        # Origin and Fetch-Metadata checks) via x-prerender-revalidate. So .next is a writable copy.
        for c in self.all:
            self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True, c["name"])
        mounts = {m["mountPath"]: m["name"] for m in self.main["volumeMounts"]}
        vols = {v["name"]: v for v in self.pod["volumes"]}
        self.assertIn("emptyDir", vols[mounts["/app/.next"]])
        self.assertNotIn("/app/.next/cache", mounts)  # the cache lives inside the copy
        copy = next(c for c in self.pod["initContainers"] if c["name"] == "next-dir")
        self.assertEqual(copy["image"], self.main["image"])  # the copy is of the very build the server runs
        # Each top-level entry, never /next itself: kubelet's emptyDir root is root-owned (mode 2777 with fsGroup),
        # so `cp -a /app/.next/. /next/` fails setting ITS times (EPERM, exit 1: Init:CrashLoopBackOff, 2026-12-11).
        # find's `+` form exits non-zero when any cp does.
        self.assertEqual(copy["command"], ["find", "/app/.next", "-mindepth", "1", "-maxdepth", "1",
                                           "-exec", "cp", "-a", "-t", "/next", "{}", "+"])
        self.assertEqual({m["mountPath"]: m["name"] for m in copy["volumeMounts"]}, {"/next": mounts["/app/.next"]})

    def test_volumes(self):
        pvc = one("pvc.yaml", "PersistentVolumeClaim")
        self.assertEqual(pvc["metadata"]["name"], "pi-web-home")
        self.assertEqual(pvc["spec"]["storageClassName"], "qnap-iscsi")
        self.assertEqual(pvc["spec"]["resources"]["requests"]["storage"], "20Gi")
        vols = {v["name"]: v for v in self.pod["volumes"]}
        self.assertEqual(vols["home"]["persistentVolumeClaim"]["claimName"], "pi-web-home")
        self.assertEqual(vols["router-key"]["secret"]["secretName"], "pi-web-router-key")
        self.assertEqual(vols["router-key"]["secret"]["defaultMode"], 0o440)
        mounts = {m["mountPath"]: m for m in self.main["volumeMounts"]}
        self.assertEqual(mounts["/home/node"]["name"], "home")
        self.assertEqual(mounts["/run/secrets/pi-web"]["name"], "router-key")
        self.assertIs(mounts["/run/secrets/pi-web"]["readOnly"], True)

    def test_extension_and_wrapper_projected_read_only(self):
        # The extension and the `pi` wrapper come from the seed ConfigMap, read-only, at fixed paths: the agent
        # cannot edit them, and settings.json names the extension by that path (ADR 0047).
        mounts = {m["mountPath"]: m for m in self.main["volumeMounts"]}
        vols = {v["name"]: v for v in self.pod["volumes"]}
        ext = mounts["/etc/pi-web/extensions"]
        binm = mounts["/etc/pi-web/bin"]
        self.assertTrue(ext["readOnly"])
        self.assertTrue(binm["readOnly"])
        e = vols[ext["name"]]["configMap"]
        b = vols[binm["name"]]["configMap"]
        self.assertEqual(e["name"], "pi-web-seed")
        self.assertEqual(b["name"], "pi-web-seed")
        self.assertEqual(e["items"], [{"key": "router-claude-messages.js", "path": "router-claude-messages.js"}])
        self.assertEqual(e["defaultMode"], 0o444)
        self.assertEqual(b["items"], [{"key": "pi", "path": "pi", "mode": 0o555}])
        wrapper = (APP / "seed" / "bin" / "pi").read_text(encoding="utf-8")
        self.assertTrue(wrapper.startswith("#!/bin/sh\n"))
        self.assertIn('exec node /app/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js "$@"', wrapper)

    def test_path_starts_with_wrapper_dir_and_keeps_node(self):
        env = {e["name"]: e.get("value") for e in self.main["env"]}
        parts = env["PATH"].split(":")
        self.assertEqual(parts[0], "/etc/pi-web/bin")
        # the image's own PATH after it: node is /usr/local/bin/node
        self.assertEqual(parts[1:], ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"])

    def test_service(self):
        svc = one("service.yaml", "Service")
        self.assertEqual(svc["metadata"]["name"], "pi-web")
        (port,) = svc["spec"]["ports"]
        self.assertEqual((port["port"], port["targetPort"]), (80, "http"))
        self.assertIn({"containerPort": 30141, "name": "http", "protocol": "TCP"}, self.main["ports"])


class Network(unittest.TestCase):
    def setUp(self):
        pols = [d for d in docs("networkpolicy.yaml") if d["kind"] == "NetworkPolicy"]
        for p in pols:
            self.assertEqual(p["spec"]["podSelector"], {"matchLabels": {"app": "pi-web"}}, p["metadata"]["name"])
        self.pols = pols
        self.ingress = [r for p in pols for r in p["spec"].get("ingress", [])]
        self.egress = [r for p in pols for r in p["spec"].get("egress", [])]

    def test_policies_select_the_pod(self):
        labels = one("deployment.yaml", "Deployment")["spec"]["template"]["metadata"]["labels"]
        for p in self.pols:
            for k, v in p["spec"]["podSelector"]["matchLabels"].items():
                self.assertEqual(labels.get(k), v, p["metadata"]["name"])

    def test_no_open_rules(self):
        # `egress: [{}]`, a rule without `to`, or one without `ports` would allow everything it leaves out.
        for r in self.egress:
            self.assertTrue(r.get("to"), r)
            self.assertTrue(r.get("ports"), r)
        for r in self.ingress:
            self.assertTrue(r.get("from"), r)
            self.assertTrue(r.get("ports"), r)
        # each peer that names a namespace also names the pod in the SAME element (AND), never split (OR)
        for r in self.ingress + self.egress:
            for peer in r.get("from", []) + r.get("to", []):
                if "namespaceSelector" in peer:
                    self.assertIn("podSelector", peer, peer)

    def test_default_deny_both_ways(self):
        self.assertTrue(any(set(p["spec"]["policyTypes"]) == {"Ingress", "Egress"} for p in self.pols))

    def test_netpol_ingress(self):
        peers = [(f["namespaceSelector"]["matchLabels"], f["podSelector"]["matchLabels"])
                 for r in self.ingress for f in r["from"]]
        self.assertCountEqual(peers, [
            ({"kubernetes.io/metadata.name": "edge"}, {"app.kubernetes.io/name": "cloudflared"}),
            ({"kubernetes.io/metadata.name": "edge"}, {"app.kubernetes.io/name": "edge-proxy"}),
        ])
        for r in self.ingress:
            self.assertEqual(r["ports"], [{"port": 30141, "protocol": "TCP"}])

    def test_netpol_blocks_anthropic(self):
        wide = [r for r in self.egress for t in r.get("to", []) if t.get("ipBlock", {}).get("cidr") == "0.0.0.0/0"]
        self.assertEqual(len(wide), 1)
        excepts = set(next(t["ipBlock"]["except"] for t in wide[0]["to"] if "ipBlock" in t))
        self.assertTrue(set(ANTHROPIC + ["192.168.0.0/16", "10.0.0.0/8", "169.254.0.0/16"]) <= excepts)
        # No other rule may let an Anthropic address through.
        probe = [ipaddress.ip_address(a) for a in ("160.79.104.10", "160.79.105.1", "153.61.224.1", "153.61.227.254")]
        for r in self.egress:
            for t in r.get("to", []):
                blk = t.get("ipBlock")
                if not blk:
                    continue
                net = ipaddress.ip_network(blk["cidr"])
                holes = [ipaddress.ip_network(e) for e in blk.get("except", [])]
                for a in probe:
                    self.assertFalse(a in net and not any(a in h for h in holes), f"{a} allowed by {blk}")

    def test_netpol_router_path(self):
        # router.chifor.me resolves to the edge VIP in pods; Cilium turns that connect into one to an
        # edge-proxy pod on 8443, so the grant is that pod selector, not the VIP's address
        # (scripts/edge/audit-cluster-callers.py, kubernetes/apps/apps/edge/proxy/cluster-egress.yaml).
        self.assertTrue(any(
            t.get("namespaceSelector", {}).get("matchLabels") == {"kubernetes.io/metadata.name": "edge"}
            and t.get("podSelector", {}).get("matchLabels") == {"app.kubernetes.io/name": "edge-proxy"}
            and {"port": 8443, "protocol": "TCP"} in r.get("ports", [])
            for r in self.egress for t in r.get("to", [])))

    def test_netpol_dns(self):
        self.assertTrue(any(
            t.get("podSelector", {}).get("matchLabels") == {"k8s-app": "kube-dns"}
            for r in self.egress for t in r.get("to", [])))


    def test_egress_is_exactly_this(self):
        # The complete allowed set, so an extra rule (`to: [{}]`, an IPv6 `::/0`, DNS to another namespace or
        # port) fails here even where the narrower tests above would not notice it.
        rules = sorted(((json.dumps(r["to"], sort_keys=True), json.dumps(r["ports"], sort_keys=True))
                        for r in self.egress))
        dns = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}]
        router = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "edge"}},
                   "podSelector": {"matchLabels": {"app.kubernetes.io/name": "edge-proxy"}}}]
        web = [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8", "100.64.0.0/10",
            "0.0.0.0/8", "224.0.0.0/4", "240.0.0.0/4", "198.18.0.0/15", "160.79.104.0/23", "153.61.224.0/22"]}}]
        want = sorted((json.dumps(to, sort_keys=True), json.dumps(ports, sort_keys=True)) for to, ports in [
            (dns, [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]),
            (router, [{"port": 8443, "protocol": "TCP"}]),
            (web, [{"port": 443, "protocol": "TCP"}, {"port": 80, "protocol": "TCP"}]),
        ])
        self.assertEqual(rules, want)


class Edge(unittest.TestCase):
    """The pieces that keep pi.chifor.me a gated shell: the CURRENT tunnel route (test_edge_render compares the
    registry with the October fixture, where pi is "new"), the Access app on it, and the record after the app."""

    def test_tunnel_route(self):
        cfg = yaml.safe_load(next(d for d in yaml.safe_load_all(
            (ROOT / "kubernetes/apps/apps/edge/cloudflared.yaml").read_text(encoding="utf-8"))
            if d and d.get("kind") == "ConfigMap")["data"]["config.yaml"])
        rules = cfg["ingress"]
        (i,) = [n for n, r in enumerate(rules) if r.get("hostname") == "pi.chifor.me"]
        self.assertEqual(rules[i], {"hostname": "pi.chifor.me", "service": "http://pi-web.pi-web.svc.cluster.local:80"})
        self.assertNotIn("hostname", rules[-1])  # the catch-all stays last, after pi
        self.assertLess(i, len(rules) - 1)

    def test_access_app(self):
        tf = (ROOT / "kubernetes/infra/cloudflare/access.tf").read_text(encoding="utf-8")
        m = re.search(r'resource "cloudflare_zero_trust_access_application" "pi" \{(.*?)\n\}', tf, re.S)
        self.assertTrue(m, "no Access application `pi`")
        body = m.group(1)
        self.assertRegex(body, r'\n\s*domain\s*=\s*"pi\.chifor\.me"\n')
        self.assertRegex(body, r'\n\s*type\s*=\s*"self_hosted"\n')
        self.assertRegex(body, r'policies\s*=\s*\[\{ id = cloudflare_zero_trust_access_policy\.allow_me\.id, precedence = 1 \}\]')
        self.assertRegex(body, r'same_site_cookie_attribute\s*=\s*"lax"')
        self.assertNotIn("bypass", body)
        allow_me = re.search(r'resource "cloudflare_zero_trust_access_policy" "allow_me" \{(.*?)\n\}', tf, re.S).group(1)
        self.assertRegex(allow_me, r'decision\s*=\s*"allow"')

    def test_record_waits_for_the_app(self):
        dns = (ROOT / "kubernetes/infra/cloudflare/dns.tf").read_text(encoding="utf-8")
        self.assertIn("cloudflare_zero_trust_access_application.pi,", dns)
        reg = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        pi = reg["hosts"]["pi"]
        self.assertEqual((pi["edge"], pi["access_gated"], pi["auth"], pi["lan_dns"]), ("tunnel", True, "authelia", False))


class RouterKey(unittest.TestCase):
    def test_router_key_is_sops_encrypted(self):
        (sec,) = docs("router-key.sops.yaml")
        self.assertEqual((sec["kind"], sec["metadata"]["name"]), ("Secret", "pi-web-router-key"))
        self.assertEqual(list(sec["stringData"]), ["router-key"])
        self.assertTrue(sec["stringData"]["router-key"].startswith("ENC[AES256_GCM,"))
        self.assertIn("age", sec["sops"])
        with open(APP / "kustomization.yaml", encoding="utf-8") as f:
            self.assertIn("router-key.sops.yaml", yaml.safe_load(f)["resources"])


class Listed(unittest.TestCase):
    def test_listed(self):
        with open(ROOT / "kubernetes" / "apps" / "apps" / "kustomization.yaml", encoding="utf-8") as f:
            self.assertIn("pi-web", yaml.safe_load(f)["resources"])
        with open(APP / "kustomization.yaml", encoding="utf-8") as f:
            k = yaml.safe_load(f)
        self.assertEqual(k["namespace"], "pi-web")
        gen = {g["name"]: g for g in k["configMapGenerator"]}
        self.assertEqual(sorted(gen["pi-web-seed"]["files"]),
                         ["seed/agents.global.md", "seed/agents.settings.json", "seed/bin/pi",
                          "seed/extensions/router-claude-messages.js",
                          "seed/models.router.json", "seed/seed-config.mjs", "seed/settings.defaults.json",
                          "seed/subagent.config.json"])


if __name__ == "__main__":
    unittest.main()
