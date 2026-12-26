"""The OpenBao side of hosted SpecPulse's encrypted identity dumps (openbao/sp-identity-dump-provision-job.yaml): one
transit key, a role that may only encrypt with it and one that may only decrypt. What the script does against a real
OpenBao is in test-sp-identity-dump-provision.sh. The two CronJobs that log in are in specpulse-hosted/identity-dump,
whose test pins the same names."""
import pathlib
import re
import subprocess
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

    def test_the_recovery_runbook_counts_the_job_among_the_privileged_consumers(self):
        runbook = (OPENBAO.parents[4] / "docs/runbooks/openbao-recovery.md").read_text(encoding="utf-8")
        part = runbook.split("### Privileged consumers to account for before a wipe")[1].split("\n## ")[0]
        names = re.findall(r"^- \*\*`(openbao-[a-z-]+-provision)`\*\*", part, re.M)
        self.assertIn(self.job["metadata"]["name"], names)
        words = {4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight"}
        self.assertIn(f"{words[len(names)]}\nmore privileged consumers", part)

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
        self.assertEqual(re.findall(r'bao (\S+)(?: -\S+)* "?(transit/\S*?)"? ', self.script),
                         [("write", "transit/keys/$key"), ("read", "transit/keys/$key")])
        self.assertNotRegex(self.script, r"transit/(export|backup)|/rotate|/config|\bbao (kv|delete)\b")

    def test_the_version_floor_is_pinned_and_the_latest_version_is_not(self):
        wants = re.search(r'kj="\$\(.*?for want in (.*?); do', self.script, re.S).group(1)
        self.assertIn('"min_decryption_version":1', wants)
        self.assertIn('"min_available_version":0', wants)
        self.assertNotIn("latest_version", wants)

    def test_a_number_that_only_starts_alike_does_not_pass(self):
        function = re.search(r"^has\(\) \{.*?^\}", self.script, re.S | re.M).group(0)

        def has(document, want):
            return subprocess.run(["sh", "-c", function + '\nhas "$1" "$2"', "sh", document, want]).returncode == 0

        for field, right, wrong in (("min_decryption_version", "1", ("0", "2", "10", "11")),
                                    ("min_available_version", "0", ("1", "2", "10")),
                                    ("token_ttl", "1800", ("18000", "180"))):
            for document in ('{"%s":%s,"x":1}', '{"x":1,"%s":%s}'):
                self.assertTrue(has(document % (field, right), f'"{field}":{right}'))
                for value in wrong:
                    self.assertFalse(has(document % (field, value), f'"{field}":{right}'), value)
        # Every field is compared by it, none as a part of the text.
        self.assertEqual(self.script.count('has "$'), 2)
        self.assertNotIn('grep -qF "$want"', self.script)


if __name__ == "__main__":
    unittest.main()
