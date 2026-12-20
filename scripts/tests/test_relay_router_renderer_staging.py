"""The Pi canary's renderer staging inputs on dev-worker-1 (docs/runbooks/inference-canary-v0113/renderer-inputs.json)
and the dedicated reader identities' SOPS file (ansible/secrets/relay-router.sops.yaml).

The SOPS rule must precede the generic ansible/secrets rule, or role_id/secret_id would be committed in PLAINTEXT
(that rule encrypts only github_app_private_key); every committed credential leaf, for every host, must be ENC[...]."""
import json
import hashlib
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INPUTS = ROOT / "docs/runbooks/inference-canary-v0113/renderer-inputs.json"
SECRETS = ROOT / "ansible/secrets/relay-router.sops.yaml"
SHA = r"[0-9a-f]{64}"


def first_rule(rules, path):
    for r in rules:
        if re.search(r["path_regex"], path):
            return r
    raise AssertionError("no .sops.yaml creation rule matches %s" % path)


class RendererStaging(unittest.TestCase):
    def test_sops_rule_precedes_the_generic_ansible_rule_and_covers_the_pair(self):
        rules = yaml.safe_load((ROOT / ".sops.yaml").read_text(encoding="utf-8"))["creation_rules"]
        first = first_rule(rules, "ansible/secrets/relay-router.sops.yaml")
        self.assertEqual(first["path_regex"], r"ansible[/\\]secrets[/\\]relay-router\.sops\.ya?ml$")
        for key in ("relay_router_credentials", "role_id", "secret_id"):
            self.assertRegex(key, first["encrypted_regex"])
        # Windows paths too: the rule must win there as well.
        self.assertIs(first_rule(rules, "ansible\\secrets\\relay-router.sops.yaml"), first)

    def test_committed_reader_identities_are_encrypted(self):
        doc = yaml.safe_load(SECRETS.read_text(encoding="utf-8"))
        self.assertIn("sops", doc)
        self.assertEqual(doc["sops"]["encrypted_regex"], "^(relay_router_credentials|role_id|secret_id)$")
        creds = doc["relay_router_credentials"]
        self.assertIsInstance(creds, dict)
        # dev-worker-1's reader is retired (2026-12-20): its pair stays out of SOPS (relay-router-workers.md).
        self.assertNotIn("dev-worker-1", creds)
        # Every host present (the next per-host pair is covered without editing this test).
        for host, pair in creds.items():
            self.assertEqual(set(pair), {"role_id", "secret_id"}, host)
            for key, value in pair.items():
                self.assertTrue(str(value).startswith("ENC["), "%s.%s is not encrypted" % (host, key))

    def test_inputs_stage_without_starting_match_the_bindings_and_the_reader_is_retired(self):
        d = json.loads(INPUTS.read_text(encoding="utf-8"))
        self.assertIs(d["relay_router_enabled"], True)
        self.assertIs(d["relay_router_manage_services"], False, "staging must not start the renderer services")
        host_vars = yaml.safe_load((ROOT / "ansible/host_vars/dev-worker-1.yml").read_text(encoding="utf-8"))
        self.assertEqual(d["relay_router_host_id"], host_vars["relay_connector_host_id"])
        self.assertEqual((d["relay_router_bao_mount"], d["relay_router_bao_prefix"]), ("af", "relay-router/escrow"))
        # The reader policy the provision Job owned for this tenant/host subtree was retired on 2026-12-20: the
        # Job no longer grants it, so these inputs can no longer stage a working renderer.
        job = (ROOT / "kubernetes/apps/infrastructure/security/openbao/relay-router-provision-job.yaml").read_text(encoding="utf-8")
        path = "af/data/relay-router/escrow/%s/%s/*" % (d["relay_router_tenant_id"], d["relay_router_host_id"])
        self.assertNotIn(path, job)
        # So the inputs must fail closed: nothing applies the playbook by itself, and with no pair in SOPS the role's
        # validation (imported before any change to the worker) refuses the empty AppRole credentials.
        validate = (ROOT / "ansible/roles/relay_router_renderer/tasks/validate.yml").read_text(encoding="utf-8")
        for guard in ("relay_router_role_id | length > 0", "relay_router_secret_id | length > 0"):
            self.assertIn(guard, validate)
        configure = (ROOT / "ansible/roles/relay_router_renderer/tasks/configure.yml").read_text(encoding="utf-8")
        self.assertRegex(configure, r"\A---\n- name: [^\n]*\n  ansible\.builtin\.import_tasks: validate\.yml\n")
        for playbook in ("site.yml", "dev-workers.yml"):
            self.assertNotIn("relay-router-workers", (ROOT / "ansible" / playbook).read_text(encoding="utf-8"))
        bindings = json.loads((INPUTS.parent / "renderer-bindings.json").read_text(encoding="utf-8"))["relay_router_bindings"]
        for b in bindings:
            self.assertEqual((b["tenantId"], b["hostId"], b["executionIdentity"]),
                             (d["relay_router_tenant_id"], d["relay_router_host_id"], d["relay_router_user"]))
        self.assertEqual(d["relay_router_secrets_file"], "/repo/ansible/secrets/relay-router.sops.yaml")

    def test_binary_pins_come_from_their_single_recorded_source(self):
        d = json.loads(INPUTS.read_text(encoding="utf-8"))
        # bao: the qualified binary pin stated in relay-router-workers.md.
        workers = (ROOT / "docs/runbooks/relay-router-workers.md").read_text(encoding="utf-8")
        bao = re.search(r"binary used in qualification has SHA\s*`(%s)`" % SHA, workers).group(1)
        self.assertEqual(d["relay_router_bao_sha256"], bao)
        # renderer: the pin recorded with its provenance (the release's holder archive) in the canary README.
        readme = (INPUTS.parent / "README.md").read_text(encoding="utf-8")
        renderer = re.search(r"relay-credential-renderer-linux-amd64`.*?SHA-256 `(%s)`" % SHA, readme, re.S).group(1)
        self.assertEqual(d["relay_router_renderer_sha256"], renderer)

    def test_activation_overlays_keep_profiles_and_all_policies_but_select_only_codex_qwen(self):
        root = INPUTS.parent
        profiles_bytes = (root / 'profiles.json').read_bytes()
        profiles = json.loads(profiles_bytes)
        self.assertEqual(len(profiles), 3)
        expected_sha = json.loads((root / 'holder-inputs.json').read_text())['relay_holder_profiles_sha256']
        self.assertRegex(expected_sha, '^' + SHA + '$')
        self.assertEqual(hashlib.sha256(profiles_bytes).hexdigest(), expected_sha)
        renderer = json.loads((root / 'renderer-activate-codex-qwen.json').read_text())
        self.assertEqual(renderer, dict(relay_router_manage_services=True,
            relay_router_active_binding_ids=[p['router']['bindingId'] for p in profiles[:2]]))
        self.assertEqual([p['router']['selection']['model'] for p in profiles[:2]],
                         ['canary-pi-codex', 'canary-pi-qwen'])
        self.assertEqual(json.loads((root / 'holder-activate-codex-qwen.json').read_text()),
                         dict(relay_holder_start=True, relay_holder_profiles_sha256=expected_sha))
        self.assertEqual(json.loads((root / 'renderer-bindings.json').read_text())['relay_router_bindings'],
                         [p['router'] for p in profiles])
        self.assertIs(json.loads((root / 'holder-inputs.json').read_text())['relay_holder_start'], False)
        self.assertIs(json.loads(INPUTS.read_text())['relay_router_manage_services'], False)


if __name__ == "__main__":
    unittest.main()
