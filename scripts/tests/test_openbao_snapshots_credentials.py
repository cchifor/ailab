"""Pins the two versitygw keys of the `openbao-snapshots` bucket (nightly OpenBao raft snapshot, owner item 4): each is its
own SOPS-encrypted Secret with exactly the two keys a client mounts, every value encrypted to the one age recipient of the
FIRST .sops.yaml rule that matches its path (the rule sops itself applies). The upload-only key lives with the vault (ns
openbao), the read-only key with the off-site leg (ns backup-offsite). Their bucket policy and its live scoping proof are
described in each file's header comment."""
import pathlib
import re
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
FILES = {
    "kubernetes/apps/infrastructure/security/openbao/openbao-snapshots-uploader.sops.yaml":
        ("openbao-snapshots-uploader", "openbao"),
    "kubernetes/apps/backup/backup-offsite/openbao-snapshots-reader.sops.yaml":
        ("openbao-snapshots-reader", "backup-offsite"),
}
ENVELOPE = re.compile(r"^ENC\[AES256_GCM,data:[A-Za-z0-9+/=]+,iv:[A-Za-z0-9+/=]+,tag:[A-Za-z0-9+/=]+,type:str\]$")


def first_rule(rel):
    rules = yaml.safe_load((REPO / ".sops.yaml").read_text())["creation_rules"]
    return next(r for r in rules if re.search(r["path_regex"], rel))


class OpenBaoSnapshotsCredentialsTests(unittest.TestCase):
    def test_each_secret_is_named_scoped_and_fully_encrypted(self):
        for rel, (name, ns) in FILES.items():
            with self.subTest(file=rel):
                rule = first_rule(rel)
                s = yaml.safe_load((REPO / rel).read_text())
                self.assertEqual((s["apiVersion"], s["kind"], s["type"], s["metadata"]["name"], s["metadata"]["namespace"]),
                                 ("v1", "Secret", "Opaque", name, ns))
                self.assertEqual(set(s["stringData"]), {"access_key_id", "secret_access_key"})
                self.assertNotIn("data", s)
                for v in s["stringData"].values():
                    self.assertRegex(str(v), ENVELOPE)
                self.assertEqual(s["sops"]["encrypted_regex"], rule["encrypted_regex"])
                self.assertEqual([a["recipient"] for a in s["sops"]["age"]], [rule["age"]])
                for other in ("kms", "gcp_kms", "azure_kv", "hc_vault", "pgp"):
                    self.assertFalse(s["sops"].get(other), other)


if __name__ == "__main__":
    unittest.main()
