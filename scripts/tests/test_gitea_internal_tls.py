"""The forge pod's in-cluster TLS listener (kubernetes/apps/apps/gitea/internal-tls.yaml): the door the Workbricks image
signer will read the forge through, verified against the ailab CA (ADR 0051, condition 8 of
docs/runbooks/workbricks-cell.md). The signer moves there in its own, later change, which adds its side to these pins.

Pins that the name, the port and the CA agree across the Service, the sidecar, the Caddyfile and the Certificate; that
the plain hop is the pod's loopback; that a Caddyfile or reloader change restarts the forge (the annotation); that
nothing the sidecar logs carries a credential; that the forge's readiness does not wait on the listener's, and a
stalled listener is restarted; and that the upgrade waits for the listener's certificate. What the listener and the reloader DO is test_gitea_internal_tls_runtime.py.
"""
import hashlib
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORGE = ROOT / "kubernetes/apps/apps/gitea"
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

    def test_the_certificates_name_is_the_services_and_its_port_3443(self):
        cert, svc = self.objects["Certificate"], self.objects["Service"]
        self.assertEqual(cert["spec"]["dnsNames"], [NAME], "the certificate names this door alone")
        self.assertEqual(cert["spec"]["issuerRef"], {"name": "ailab-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"})
        self.assertEqual(f'{svc["metadata"]["name"]}.{svc["metadata"]["namespace"]}.svc.cluster.local', NAME)
        self.assertEqual(svc["spec"]["ports"], [{"name": "https", "port": 3443, "targetPort": 3443, "protocol": "TCP"}])
        self.assertEqual(svc["spec"]["selector"], {"app.kubernetes.io/name": "gitea", "app.kubernetes.io/instance": "gitea"})

    def test_the_sidecar_listens_on_the_services_port(self):
        self.assertEqual(self.sidecars["gitea-tls"]["ports"],
                         [{"name": "https-internal", "containerPort": 3443, "protocol": "TCP"}])

    def test_the_forge_is_not_held_to_the_listeners_readiness_and_a_stalled_listener_is_restarted(self):
        """Every container's readiness is the pod's, so gitea-http's too: no sidecar may have a readiness probe."""
        for name in ("gitea-tls", "gitea-tls-reloader"):
            self.assertNotIn("readinessProbe", self.sidecars[name], f"{name}: the forge would be out of its Services")
            self.assertNotIn("startupProbe", self.sidecars[name], f"{name}: the pod is not ready until it passes")
        tls = self.sidecars["gitea-tls"]
        live = tls["livenessProbe"]
        self.assertEqual(live["tcpSocket"], {"port": 3443}, "TCP: the kubelet's HTTPS probe sends no SNI")
        self.assertLessEqual(live["initialDelaySeconds"] + live["periodSeconds"] * live["failureThreshold"], 120)
        self.assertGreaterEqual(live["failureThreshold"], 2, "one slow accept is not a stall")
        self.assertNotIn("livenessProbe", self.sidecars["gitea-tls-reloader"], "the reloader has no port to probe")

    def test_the_upgrade_waits_for_the_listeners_certificate(self):
        """The pod mounts gitea-tls-cert and the Deployment is Recreate: helm-controller must not upgrade before
        cert-manager has written the Secret. A valuesFrom entry without `optional` holds the upgrade until it exists."""
        secret = self.objects["Certificate"]["spec"]["secretName"]
        gate = [e for e in self.release["spec"]["valuesFrom"] if e.get("name") == secret]
        self.assertEqual(gate, [{"kind": "Secret", "name": secret, "valuesKey": "ca.crt", "targetPath": "internalTlsIssuer"}],
                         "ca.crt only (the public CA certificate: Helm keeps the values of every release), and no "
                         "`optional`, which would let the upgrade go first")
        self.assertNotIn("internalTlsIssuer", self.values, "the gate's value is set by valuesFrom alone")
        volume = {v["name"]: v for v in self.values["extraVolumes"]}["gitea-tls-certs"]
        self.assertNotIn("optional", volume["secret"], "the gate, not an optional volume: Caddy needs the pair to run")

    def test_caddy_serves_that_name_with_the_mounted_pair_and_proxies_over_loopback(self):
        self.assertIn(f"\nhttps://{NAME}:3443 {{\n", self.caddyfile)
        self.assertIn("\ttls /gitea-tls-certs/tls.crt /gitea-tls-certs/tls.key {\n\t\tprotocols tls1.3\n\t}\n", self.caddyfile)
        self.assertEqual(re.findall(r"reverse_proxy (\S+)", self.caddyfile), ["127.0.0.1:3000"])
        self.assertIn("\treverse_proxy 127.0.0.1:3000 {\n\t\theader_up -X-Webauth-*\n\t}\n", self.caddyfile,
                      "Gitea would believe a reverse-proxy sign-in header from 127.0.0.1")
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
