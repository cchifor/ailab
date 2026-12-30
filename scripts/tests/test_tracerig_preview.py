"""Regression checks for the private Tracerig preview deployment.

These checks keep the edge route and workload pin aligned. They deliberately avoid
network calls because registry availability belongs to the deployment smoke.
"""
from __future__ import annotations

import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
TRACERIG = ROOT / "kubernetes/apps/apps/tracerig"


class TracerigPreview(unittest.TestCase):
    def load_yaml(self, name: str):
        return yaml.safe_load((TRACERIG / name).read_text(encoding="utf-8"))

    def test_workload_uses_a_real_digest_pinned_registry_image(self):
        deployment = self.load_yaml("deployment.yaml")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        image = container["image"]
        self.assertRegex(image, r"^registry\.chifor\.me/tracerig/console@sha256:[0-9a-f]{64}$")
        self.assertNotEqual(image.rsplit(":", 1)[1], "0" * 64)
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertTrue(container["securityContext"]["runAsNonRoot"])

    def test_workload_probes_and_service_port_are_consistent(self):
        deployment = self.load_yaml("deployment.yaml")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["ports"], [{"name": "http", "containerPort": 8080, "protocol": "TCP"}])
        for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
            self.assertEqual(container[probe_name]["httpGet"], {"path": "/healthz", "port": "http"})

        service = self.load_yaml("service.yaml")
        self.assertEqual(service["spec"]["ports"], [{
            "name": "http", "port": 80, "targetPort": "http", "protocol": "TCP"
        }])

    def test_private_authelia_edge_contract_is_present(self):
        hostnames = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        host = hostnames["hosts"]["tracerig"]
        self.assertEqual(
            {key: host[key] for key in ("exposure", "auth", "authelia_group", "access_gated", "lan_dns")},
            {"exposure": "private", "auth": "authelia", "authelia_group": "admins", "access_gated": False, "lan_dns": False},
        )
        caddy = (ROOT / "kubernetes/apps/apps/edge/proxy/Caddyfile").read_text(encoding="utf-8")
        self.assertIn("@h_tracerig host tracerig.chifor.me", caddy)
        self.assertIn("reverse_proxy http://tracerig.tracerig.svc.cluster.local:80", caddy)

    def test_authelia_allow_and_deny_lists_name_the_host(self):
        configuration = (ROOT / "kubernetes/apps/apps/auth/configuration.yml").read_text(encoding="utf-8")
        self.assertEqual(configuration.count("tracerig.chifor.me"), 2)


if __name__ == "__main__":
    unittest.main()
