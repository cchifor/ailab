"""Check the Claude checkpoint key references without reading or creating a key."""

import json
from pathlib import Path
import re
import unittest

import yaml


APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
ROUTER = APPS / "apps/llm-router"
OPENBAO = APPS / "infrastructure/security/openbao"


class RouterSessions(unittest.TestCase):
    def test_optional_delivery_is_independent_of_apps(self):
        flux = yaml.safe_load((APPS / "clusters/ai/llm-router-sessions.yaml").read_text())["spec"]
        self.assertIs(flux["wait"], False)
        self.assertEqual({d["name"] for d in flux["dependsOn"]}, {"external-secrets", "cert-manager-config"})
        self.assertEqual(APPS.parents[1] / flux["path"], ROUTER / "sessions")
        self.assertNotIn("sessions", yaml.safe_load((ROUTER / "kustomization.yaml").read_text())["resources"])
        self.assertEqual(yaml.safe_load((ROUTER / "sessions/kustomization.yaml").read_text())["resources"],
                         ["router-sessions.yaml"])

    def test_single_reader_and_document(self):
        sa, cert, store, secret = yaml.safe_load_all((ROUTER / "sessions/router-sessions.yaml").read_text())
        self.assertEqual([d["kind"] for d in (sa, cert, store, secret)],
                         ["ServiceAccount", "Certificate", "SecretStore", "ExternalSecret"])
        for obj in (sa, cert, store, secret):
            self.assertEqual(obj["metadata"]["namespace"], "llm-router")
        self.assertFalse(sa["automountServiceAccountToken"])
        vault = store["spec"]["provider"]["vault"]
        self.assertEqual((vault["path"], vault["version"]), ("af", "v2"))
        self.assertEqual(vault["caProvider"], {"type": "Secret", "name": cert["spec"]["secretName"], "key": "ca.crt"})
        auth = vault["auth"]["kubernetes"]
        self.assertEqual(sa["metadata"]["name"], "router-sessions-eso")
        self.assertEqual(auth, {"mountPath": "kubernetes", "role": "af-app-router-sessions",
                                "serviceAccountRef": {"name": sa["metadata"]["name"]}})
        spec = secret["spec"]
        self.assertEqual(spec["secretStoreRef"], {"name": store["metadata"]["name"], "kind": "SecretStore"})
        self.assertNotIn("dataFrom", spec)
        self.assertEqual(spec["data"], [{"secretKey": "session-key", "remoteRef": {
            "key": "llm-router/claude-sessions", "property": "session_key"}}])
        self.assertEqual(spec["target"]["name"], "llm-router-sessions")
        template = spec["target"]["template"]
        self.assertEqual(template["mergePolicy"], "Merge")
        self.assertEqual(template["metadata"]["labels"]["velero.io/exclude-from-backup"], "true")

        provision = "router-sessions-provision-job.yaml"
        self.assertIn(provision, yaml.safe_load((OPENBAO / "kustomization.yaml").read_text())["resources"])
        cm, job = yaml.safe_load_all((OPENBAO / provision).read_text())
        volumes = job["spec"]["template"]["spec"]["volumes"]
        self.assertEqual([v["configMap"]["name"] for v in volumes if "configMap" in v], [cm["metadata"]["name"]])
        script = cm["data"]["provision.sh"]
        self.assertNotRegex(script, r"\bbao kv\b")
        self.assertIn(f'name={auth["role"]}\n', script)
        self.assertIn('role="auth/kubernetes/role/$name"', script)
        self.assertIn('token_policies="$name"', script)
        policies = re.findall(r"bao policy write (\S+) - <<'EOF'\n(.*?)\nEOF", script, re.S)
        grant = 'path "af/data/llm-router/claude-sessions" { capabilities = ["read"] }'
        self.assertEqual(policies, [(auth["role"], grant)])
        self.assertIn("DESIRED='" + grant.replace(" ", "") + "'", script)
        self.assertIn(f'bound_service_account_names={sa["metadata"]["name"]} ', script)
        self.assertIn("bound_service_account_namespaces=llm-router ", script)
        self.assertIn('bound_service_account_namespace_selector=""', script)

    def test_only_router_gets_the_key_and_memory_volumes(self):
        deployment, = (d for d in yaml.safe_load_all((ROUTER / "router.yaml").read_text()) if d["kind"] == "Deployment")
        template = deployment["spec"]["template"]
        excluded = template["metadata"]["annotations"]["backup.velero.io/backup-volumes-excludes"].split(",")
        pod = template["spec"]
        router, = pod["containers"]
        self.assertEqual(router["name"], "router")
        self.assertTrue(router["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(router["resources"]["requests"]["memory"], "2816Mi")
        self.assertEqual(router["resources"]["limits"]["memory"], "4096Mi")
        env = {e["name"]: e for e in router["env"]}
        self.assertEqual(env["ROUTER_SESSION_KEY"]["valueFrom"], {"secretKeyRef": {
            "name": "llm-router-sessions", "key": "session-key", "optional": True}})
        self.assertNotIn("provider-claude", json.loads(env["ROUTER_PLUGIN_CONFIG"]["value"]))
        init = json.dumps(pod["initContainers"])
        self.assertNotIn("ROUTER_SESSION_KEY", init)
        self.assertNotIn("llm-router-sessions", init)
        volumes = {v["name"]: v for v in pod["volumes"]}
        for path, size in (("/dev/shm", "192Mi"), ("/run/llm-router-replay", "32Mi")):
            mount, = (m for m in router["volumeMounts"] if m["mountPath"] == path)
            self.assertIn(mount["name"], excluded)
            self.assertNotIn(mount["name"], init)
            self.assertEqual(volumes[mount["name"]]["emptyDir"], {"medium": "Memory", "sizeLimit": size})
