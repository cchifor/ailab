"""The forge pod's in-cluster TLS listener (kubernetes/apps/apps/gitea/internal-tls.yaml): the door the Workbricks image
signer reads the forge through, verified against the ailab CA (ADR 0051, condition 8 of docs/runbooks/workbricks-cell.md).

Pins that the name, the port and the CA agree from the signer's FORGE_URL through its egress to the Service, the
sidecar, the Caddyfile and the Certificate; that the plain hop is the pod's loopback; that a Caddyfile or reloader change
restarts the forge (the annotation); and that nothing the sidecar logs carries a credential.
"""
import hashlib
import pathlib
import re
import unittest
import urllib.parse

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORGE = ROOT / "kubernetes/apps/apps/gitea"
RELEASE = ROOT / "kubernetes/apps/infrastructure/workbricks-release"
NAME = "gitea-tls.gitea.svc.cluster.local"


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


class InternalTls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (cls.release,) = [d for d in documents(FORGE / "gitea.yaml") if d["kind"] == "HelmRelease"]
        cls.values = cls.release["spec"]["values"]
        cls.objects = {d["kind"]: d for d in documents(FORGE / "internal-tls.yaml")}
        cls.caddyfile = (FORGE / "internal-tls.Caddyfile").read_text(encoding="utf-8")
        cls.sidecars = {c["name"]: c for c in cls.values["extraContainers"]}
        (cron,) = documents(RELEASE / "signer-cronjob.yaml")
        cls.signer_env = {e["name"]: e["value"] for e in
                          cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]}

    def test_the_signers_url_is_the_certificates_name_and_the_services_port(self):
        url = urllib.parse.urlsplit(self.signer_env["FORGE_URL"])
        self.assertEqual((url.scheme, url.hostname, url.port), ("https", NAME, 3443))
        cert, svc = self.objects["Certificate"], self.objects["Service"]
        self.assertEqual(cert["spec"]["dnsNames"], [NAME], "the certificate names this door alone")
        self.assertEqual(cert["spec"]["issuerRef"], {"name": "ailab-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"})
        self.assertEqual(f'{svc["metadata"]["name"]}.{svc["metadata"]["namespace"]}.svc.cluster.local', NAME)
        self.assertEqual(svc["spec"]["ports"], [{"name": "https", "port": 3443, "targetPort": 3443, "protocol": "TCP"}])
        self.assertEqual(svc["spec"]["selector"], {"app.kubernetes.io/name": "gitea", "app.kubernetes.io/instance": "gitea"})

    def test_the_signers_egress_reaches_the_sidecars_port_and_not_the_plain_one(self):
        (np,) = documents(RELEASE / "signer-network-policy.yaml")
        to_forge = [r for r in np["spec"]["egress"]
                    if any(p.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name") == "gitea"
                           for p in r["to"])]
        self.assertEqual([r["ports"] for r in to_forge], [[{"port": 3443, "protocol": "TCP"}]])
        self.assertEqual(self.sidecars["gitea-tls"]["ports"],
                         [{"name": "https-internal", "containerPort": 3443, "protocol": "TCP"}])

    def test_caddy_serves_that_name_with_the_mounted_pair_and_proxies_over_loopback(self):
        self.assertIn(f"\nhttps://{NAME}:3443 {{\n", self.caddyfile)
        self.assertIn("\ttls /gitea-tls-certs/tls.crt /gitea-tls-certs/tls.key {\n\t\tprotocols tls1.3\n\t}\n", self.caddyfile)
        self.assertEqual(re.findall(r"reverse_proxy (\S+)", self.caddyfile), ["127.0.0.1:3000"])
        self.assertIn("strict_sni_host on", self.caddyfile)
        self.assertIn("admin localhost:2019", self.caddyfile)
        self.assertNotRegex(self.caddyfile, r"(?m)^\s*log\s*\{|^\s*log\s*$", "no access log: only the filtered default")
        for header in ("Authorization", "Proxy-Authorization", "Cookie"):
            self.assertIn(f"request>headers>{header} delete", self.caddyfile)

    def test_the_certificate_and_config_are_mounted_where_both_sidecars_read_them(self):
        volumes = {v["name"]: v for v in self.values["extraVolumes"]}
        self.assertEqual(volumes["gitea-tls-certs"]["secret"]["secretName"], self.objects["Certificate"]["spec"]["secretName"])
        self.assertNotIn("items", volumes["gitea-tls-certs"]["secret"], "a directory mount: a renewal swaps the pair together")
        self.assertEqual(volumes["gitea-tls-config"]["configMap"]["name"], "gitea-internal-tls")
        self.assertEqual(volumes["gitea-tls-run"]["emptyDir"]["medium"], "Memory")
        for name in ("gitea-tls", "gitea-tls-reloader"):
            c = self.sidecars[name]
            mounts = {m["name"]: (m["mountPath"], m.get("readOnly", False)) for m in c["volumeMounts"]}
            self.assertEqual(mounts, {"gitea-tls-config": ("/etc/gitea-tls", True),
                                      "gitea-tls-certs": ("/gitea-tls-certs", True), "gitea-tls-run": ("/gitea-tls-run", False)})
            sc = c["securityContext"]
            self.assertEqual((sc["runAsNonRoot"], sc["runAsUser"], sc["allowPrivilegeEscalation"], sc["readOnlyRootFilesystem"]),
                             (True, 1000, False, True))
            self.assertEqual(sc["capabilities"], {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]})
            self.assertRegex(c["image"], r"^caddy:[\w.-]+@sha256:[0-9a-f]{64}$")
        self.assertIn("gitea-tls-run", self.values["gitea"]["podAnnotations"]["backup.velero.io/backup-volumes-excludes"].split(","))
        gen = [g for g in yaml.safe_load((FORGE / "kustomization.yaml").read_text())["configMapGenerator"]
               if g["name"] == "gitea-internal-tls"]
        self.assertEqual(gen, [{"name": "gitea-internal-tls", "namespace": "gitea", "options": {"disableNameSuffixHash": True},
                                "files": ["Caddyfile=internal-tls.Caddyfile", "internal-tls-reloader.sh"]}])
        self.assertIn("internal-tls.yaml", yaml.safe_load((FORGE / "kustomization.yaml").read_text())["resources"])

    def test_a_change_to_the_caddyfile_or_the_reloader_restarts_the_forge(self):
        """The ConfigMap keeps its name, so the pod annotation carries the files' hash: a change without it is stale."""
        digest = hashlib.sha256((FORGE / "internal-tls.Caddyfile").read_bytes()
                                + (FORGE / "internal-tls-reloader.sh").read_bytes()).hexdigest()
        self.assertEqual(self.values["gitea"]["podAnnotations"]["internal-tls"], digest)

    def test_the_reloader_watches_the_mounted_pair_and_this_config(self):
        text = (FORGE / "internal-tls-reloader.sh").read_text(encoding="utf-8")
        self.assertIn("CONFIG=/etc/gitea-tls/Caddyfile\n", text)
        self.assertIn("cat /gitea-tls-certs/tls.crt /gitea-tls-certs/tls.key", text)
        self.assertEqual(self.sidecars["gitea-tls-reloader"]["command"], ["sh", "/etc/gitea-tls/internal-tls-reloader.sh"])
        self.assertEqual(self.sidecars["gitea-tls"]["command"],
                         ["caddy", "run", "--config", "/etc/gitea-tls/Caddyfile", "--adapter", "caddyfile"])


if __name__ == "__main__":
    unittest.main()
