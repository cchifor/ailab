"""The OpenBao side of hosted SpecPulse's encrypted identity dumps (openbao/sp-identity-dump-provision-job.yaml): one
transit key, a role that may only encrypt with it and one that may only decrypt. What the script does against a real
OpenBao is in test-sp-identity-dump-provision.sh. The two CronJobs that log in are in specpulse-hosted/identity, whose
test pins the same names."""
import pathlib
import re
import unittest

import yaml

OPENBAO = pathlib.Path(__file__).resolve().parents[2] / "kubernetes/apps/infrastructure/security/openbao"
FILE = "sp-identity-dump-provision-job.yaml"


class IdentityDumpKey(unittest.TestCase):
    def setUp(self):
        self.cm, self.job = yaml.safe_load_all((OPENBAO / FILE).read_text(encoding="utf-8"))
        self.script = self.cm["data"]["provision.sh"]

    def test_the_job_is_listed_and_runs_this_script(self):
        listed = yaml.safe_load((OPENBAO / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertIn(FILE, listed)
        volumes = self.job["spec"]["template"]["spec"]["volumes"]
        self.assertEqual([v["configMap"]["name"] for v in volumes if "configMap" in v], [self.cm["metadata"]["name"]])

    def test_one_role_encrypts_only_and_the_other_decrypts_only(self):
        policies = re.findall(r"bao policy write (\S+) - <<'EOF'\n(.*?)\nEOF", self.script, re.S)
        self.assertEqual(policies, [
            ("sp-identity-dump-encrypt", 'path "transit/encrypt/sp-identity-dump" { capabilities = ["update"] }'),
            ("sp-identity-dump-decrypt", 'path "transit/decrypt/sp-identity-dump" { capabilities = ["update"] }')])
        self.assertIn("encrypt) sa=sp-identity-pg-dump ;; decrypt) sa=sp-identity-pg-open ;;", self.script)
        self.assertIn("bound_service_account_namespaces=specpulse-hosted ", self.script)
        self.assertIn('token_policies="$name" ', self.script)

    def test_the_key_is_created_and_never_changed_or_exported(self):
        self.assertIn("key=sp-identity-dump\n", self.script)
        self.assertEqual(re.findall(r'bao \S+(?: -\S+)* "?(transit/\S*?)"? ', self.script), ["transit/keys/$key"])
        self.assertNotRegex(self.script, r"transit/(export|backup)|/rotate|/config|\bbao (kv|delete)\b")


if __name__ == "__main__":
    unittest.main()
