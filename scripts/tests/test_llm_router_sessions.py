"""Check the Claude checkpoint key and management-keys references without reading or creating a key."""

import json
from pathlib import Path
import re
import unittest

import yaml


APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
ROUTER = APPS / "apps/llm-router"
OPENBAO = APPS / "infrastructure/security/openbao"
MANAGEMENT_KEYS = "llm-router-management-keys"


def sessions_docs(kind, name=None):
    """The documents of router-sessions.yaml with this kind (and name), whatever their position."""
    docs = yaml.safe_load_all((ROUTER / "sessions/router-sessions.yaml").read_text())
    return [d for d in docs if d and d["kind"] == kind and name in (None, d["metadata"]["name"])]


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
        sa, cert, store, secret, keys = yaml.safe_load_all((ROUTER / "sessions/router-sessions.yaml").read_text())
        self.assertEqual([d["kind"] for d in (sa, cert, store, secret, keys)],
                         ["ServiceAccount", "Certificate", "SecretStore", "ExternalSecret", "ExternalSecret"])
        for obj in (sa, cert, store, secret, keys):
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
        keys_grant = 'path "af/data/llm-router/management-keys" { capabilities = ["read"] }'
        # Exactly the two documents this store projects, read-only, nothing else.
        self.assertEqual(policies, [(auth["role"], grant + "\n" + keys_grant)])
        self.assertEqual(sorted(d["remoteRef"]["key"] for es in (secret, keys) for d in es["spec"]["data"]),
                         ["llm-router/claude-sessions", "llm-router/management-keys"])
        # The drift guard: the reviewed previous form is BASELINE, the heredoc is DESIRED.
        self.assertIn("BASELINE='" + grant.replace(" ", "") + "'", script)
        self.assertIn("DESIRED='" + (grant + keys_grant).replace(" ", "") + "'", script)
        self.assertIn(f'bound_service_account_names={sa["metadata"]["name"]} ', script)
        self.assertIn("bound_service_account_namespaces=llm-router ", script)
        self.assertIn('bound_service_account_namespace_selector=""', script)

    def test_management_keys_projection(self):
        store, = sessions_docs("SecretStore")
        keys, = sessions_docs("ExternalSecret", MANAGEMENT_KEYS)
        spec = keys["spec"]
        self.assertEqual(spec["secretStoreRef"], {"name": store["metadata"]["name"], "kind": "SecretStore"})
        self.assertNotIn("dataFrom", spec)
        self.assertEqual(spec["data"], [{"secretKey": "dw3", "remoteRef": {
            "key": "llm-router/management-keys", "property": "dev_worker_3_mcp"}}])
        target = spec["target"]
        self.assertEqual((target["name"], target["creationPolicy"]), (MANAGEMENT_KEYS, "Owner"))
        template = target["template"]
        # Replace: the Secret holds ONLY the templated file, never the raw token under `dw3`.
        self.assertEqual((template["engineVersion"], template["mergePolicy"]), ("v2", "Replace"))
        self.assertEqual(list(template["data"]), ["keys.json"])
        self.assertEqual(template["metadata"]["labels"]["velero.io/exclude-from-backup"], "true")
        body = template["data"]["keys.json"]
        # The template is exactly a refusal guard and one JSON line. CI has no Go template engine, so the guard is
        # pinned verbatim (dropping `not`, the `fail` or a delimiter fails here) and its pattern is evaluated below;
        # the real ESO render is checked on the cluster after merge (runbook llm-router.md § Management principals).
        guard, line = body.rstrip("\n").split("\n")
        self.assertEqual(guard, '{{- if not (regexMatch "^[0-9a-f]{64}$" .dw3) }}'
                                '{{ fail "dev_worker_3_mcp is not 64 lowercase hex" }}{{ end -}}')
        pattern = re.fullmatch(r'\{\{- if not \(regexMatch "(.+?)" \.dw3\) \}\}.*', guard).group(1)
        token = "0123456789abcdef" * 4
        self.assertRegex(token, pattern)
        for bad in (token.upper(), token[:-1], token + "0", "g" + token[1:], " " + token[1:], token[:-1] + "\n", ""):
            self.assertNotRegex(bad, pattern, repr(bad))
        # With the guard passing, render the line as ESO would and check what the router's validateKeys checks.
        self.assertEqual(line.count("{{"), 1)
        principals = json.loads(line.replace("{{ .dw3 | toJson }}", json.dumps(token)))
        self.assertEqual(principals, [{"token": token, "principal": {
            "id": "dev-worker-3-mcp", "namespace": "default", "role": "operator",
            "access": ["local", "api", "subscription"]}}])
        self.assertRegex(principals[0]["principal"]["id"], r"^[a-zA-Z0-9._:-]{1,128}$")

    def test_only_router_gets_the_key_and_memory_volumes(self):
        deployment, = (d for d in yaml.safe_load_all((ROUTER / "router.yaml").read_text()) if d["kind"] == "Deployment")
        template = deployment["spec"]["template"]
        excluded = template["metadata"]["annotations"]["backup.velero.io/backup-volumes-excludes"].split(",")
        pod = template["spec"]
        router, = pod["containers"]
        self.assertEqual(router["name"], "router")
        self.assertTrue(router["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(router["resources"]["requests"]["memory"], "3072Mi")
        self.assertEqual(router["resources"]["limits"]["memory"], "4352Mi")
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

    def test_router_reads_the_management_keys_file(self):
        deployment, = (d for d in yaml.safe_load_all((ROUTER / "router.yaml").read_text()) if d["kind"] == "Deployment")
        pod = deployment["spec"]["template"]["spec"]
        router, = pod["containers"]
        keys, = sessions_docs("ExternalSecret", MANAGEMENT_KEYS)
        volume, = (v for v in pod["volumes"] if v["name"] == "management-keys")
        # The ESO target and the one key its template renders (mergePolicy Replace: the Secret holds only that key),
        # group-readable for the router's fsGroup, and required. Under Recreate a missing Secret or key is an outage.
        rendered, = keys["spec"]["target"]["template"]["data"]
        self.assertEqual(volume["secret"], {"secretName": keys["spec"]["target"]["name"], "defaultMode": 0o440,
                                            "optional": False, "items": [{"key": rendered, "path": "keys.json"}]})
        self.assertEqual((pod["securityContext"]["runAsUser"], pod["securityContext"]["fsGroup"]), (1000, 1000))
        mount, = (m for m in router["volumeMounts"] if m["name"] == "management-keys")
        self.assertEqual(mount, {"name": "management-keys", "mountPath": "/run/llm-router-keys", "readOnly": True})
        env = {e["name"]: e for e in router["env"]}
        self.assertEqual(env["ROUTER_KEYS_FILE"], {"name": "ROUTER_KEYS_FILE",
                                                   "value": mount["mountPath"] + "/keys.json"})
        # The init container (pre-start backup) neither mounts nor names the file.
        init = json.dumps(pod["initContainers"])
        self.assertNotIn("management-keys", init)
        self.assertNotIn("ROUTER_KEYS_FILE", init)
