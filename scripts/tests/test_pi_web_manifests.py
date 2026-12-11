"""pi-web's manifests (kubernetes/apps/apps/pi-web) hold the properties the design depends on.

The ones that matter most are not visible in a kustomize build passing: the Claude block is the
NetworkPolicy (Pi cannot disable its built-in Anthropic sign-in, and the tunnel bypasses the edge
proxy), the server exits when idle unless told not to, and the pod is a shell holding the owner's
subscription tokens, so only the edge may reach it. Design:
docs/superpowers/specs/2026-12-11-pi-web-design.md; ADR 0045.

Run: python -m unittest scripts.tests.test_pi_web_manifests -v
"""
import ipaddress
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
        # pi-web exits after PI_WEB_IDLE_TIMEOUT_MS of idleness (default 600000): the pod would restart.
        self.assertEqual(env["PI_WEB_IDLE_TIMEOUT_MS"], "0")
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
                         ["seed/models.router.json", "seed/seed-config.mjs", "seed/settings.defaults.json"])


if __name__ == "__main__":
    unittest.main()
