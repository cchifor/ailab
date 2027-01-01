"""The key that signs the forge's merges: where the private half is, one restart, and what is signed
(docs/runbooks/gitea-merge-signing.md).

Reads the manifests. What the scripts and the forge do with them is run by scripts/tests/test-gitea-merge-signing.sh.

    python3 -m unittest scripts.tests.test_gitea_merge_key
"""
import json
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORGE = ROOT / "kubernetes/apps/apps/gitea"
NAME = "gitea-merge-key"
UNIT = "kubernetes/apps/clusters/ai/gitea-merge-key.yaml"


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


class MergeKey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.objects = {d["kind"]: d for d in documents(FORGE / "merge-key/merge-key.yaml")}
        cls.release, = [d for d in documents(FORGE / "gitea.yaml") if d["kind"] == "HelmRelease"]
        cls.values = cls.release["spec"]["values"]
        cls.job = cls.objects["Job"]["spec"]["template"]["spec"]

    def test_git_declares_the_secret_empty_and_out_of_the_backups(self):
        secret = self.objects["Secret"]
        self.assertEqual(set(secret), {"apiVersion", "kind", "metadata", "type"}, "a field of `data` in Git would be Flux's")
        self.assertEqual(secret["metadata"]["name"], NAME)
        self.assertEqual(secret["metadata"]["labels"]["velero.io/exclude-from-backup"], "true")
        self.assertEqual(secret["metadata"]["labels"]["reconcile.fluxcd.io/watch"], "Enabled")

    def test_a_revert_keeps_the_key_that_readers_pinned(self):
        """Without this, a revert deletes the Secret, and the next key has the same number and is another one."""
        self.assertEqual(self.objects["Secret"]["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})

    def test_no_private_key_is_in_the_repository_beside_it(self):
        for path in [FORGE / "gitea.yaml", *(FORGE / "merge-key").iterdir()]:
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"-----BEGIN PGP PRIVATE KEY BLOCK-----", path.name)

    def test_the_job_reaches_one_secret_and_writes_the_key_to_no_disk(self):
        self.assertEqual(self.objects["Role"]["rules"],
                         [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [NAME], "verbs": ["get", "patch"]}])
        self.assertEqual(self.objects["RoleBinding"]["subjects"], [{"kind": "ServiceAccount", "name": NAME, "namespace": "gitea"}])
        self.assertEqual(self.job["serviceAccountName"], NAME)
        volumes = {v["name"]: v for v in self.job["volumes"]}
        self.assertEqual(set(volumes), {"work", "script"})
        self.assertEqual(volumes["work"]["emptyDir"]["medium"], "Memory")
        template = self.objects["Job"]["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(template["backup.velero.io/backup-volumes-excludes"], "work")
        container, = self.job["containers"]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"], "so TMPDIR is the only place it can write")
        self.assertIn({"name": "TMPDIR", "value": "/work"}, container["env"])
        self.assertIn("ttlSecondsAfterFinished", self.objects["Job"]["spec"], "a run that failed would not be repeated")

    def test_the_job_runs_the_forges_own_image_by_digest(self):
        """The tag is in two places, so an upgrade of the forge has to move both."""
        self.assertIs(self.values["image"]["rootless"], True)
        container, = self.job["containers"]
        self.assertRegex(container["image"],
                         rf"\Adocker\.gitea\.com/gitea:{re.escape(self.values['image']['tag'])}-rootless@sha256:[0-9a-f]{{64}}\Z")

    def test_renovate_does_not_move_the_jobs_image_alone(self):
        """It reads this file and not the tag of the HelmRelease."""
        rules = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))["packageRules"]
        path = (FORGE / "merge-key/merge-key.yaml").relative_to(ROOT).as_posix()
        rule, = [r for r in rules if path in r.get("matchFileNames", [])]
        self.assertEqual({k: v for k, v in rule.items() if k != "description"},
                         {"matchFileNames": [path], "matchPackageNames": ["docker.gitea.com/gitea"], "enabled": False})

    def test_the_job_reaches_dns_and_the_api_server_only(self):
        spec = self.objects["CiliumNetworkPolicy"]["spec"]
        self.assertEqual(spec["endpointSelector"]["matchLabels"], {"app.kubernetes.io/name": NAME})
        self.assertEqual(self.objects["Job"]["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"], NAME)
        self.assertEqual(spec["ingress"], [{}])
        dns, api = spec["egress"]
        self.assertEqual(dns["toEndpoints"][0]["matchLabels"]["k8s-app"], "kube-dns")
        self.assertEqual(api, {"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}]}]})

    def test_helm_reads_the_fingerprint_only_and_waits_for_it(self):
        """Helm keeps the values of every release in a Secret of its own, and that one is backed up. The other entry,
        the in-pod TLS listener's CA certificate, is test_gitea_internal_tls.py's."""
        self.assertEqual([e for e in self.release["spec"]["valuesFrom"] if e.get("name") == NAME], [
            {"kind": "Secret", "name": NAME, "valuesKey": "fingerprint", "targetPath": "gitea.podAnnotations.merge-key"}],
            "without `optional`: an upgrade before the key is there would be a second restart")
        self.assertEqual([e for e in self.release["spec"]["valuesFrom"] if e.get("name") != NAME],
                         [{"kind": "Secret", "name": "gitea-tls-cert", "valuesKey": "ca.crt", "targetPath": "internalTlsIssuer"}],
                         "nothing else reaches Helm's values from a Secret")

    def test_the_forge_holds_the_key_in_memory_and_its_containers_see_the_secret_only_before_the_start(self):
        volumes = {v["name"]: v for v in self.values["extraVolumes"]}
        self.assertEqual(volumes["merge-key"]["secret"]["secretName"], NAME)
        self.assertIs(volumes["merge-key"]["secret"]["optional"], True, "the forge must start without the key")
        self.assertEqual([i["key"] for i in volumes["merge-key"]["secret"]["items"]], ["private.asc"])
        self.assertEqual(volumes["merge-key-home"]["emptyDir"]["medium"], "Memory")
        self.assertIn("merge-key-home",
                      self.values["gitea"]["podAnnotations"]["backup.velero.io/backup-volumes-excludes"].split(","))
        running = {m["name"]: m["mountPath"] for m in self.values["extraContainerVolumeMounts"]}
        starting = {m["name"]: m["mountPath"] for m in self.values["extraInitVolumeMounts"]}
        self.assertNotIn("merge-key", running)
        self.assertEqual(starting, {"merge-key": "/merge-key", "merge-key-home": running["merge-key-home"]})
        home, = [e["value"] for e in self.values["deployment"]["env"] if e["name"] == "GNUPGHOME"]
        self.assertEqual(str(pathlib.PurePosixPath(home).parent), running["merge-key-home"], "a home on /data would be backed up")
        self.assertNotIn("signing", self.values, "the chart's own way keeps the key on the data volume and needs it to start")

    def test_the_forge_signs_for_approved_pull_requests_only(self):
        config = self.values["gitea"]["config"]
        self.assertEqual(config["repository.signing"], {
            "SIGNING_KEY": "default", "MERGES": "approved", "CRUD_ACTIONS": "never", "WIKI": "never", "INITIAL_COMMIT": "never"})
        script = self.values["initPreScript"]
        home, = [e["value"] for e in self.values["deployment"]["env"] if e["name"] == "GNUPGHOME"]
        self.assertEqual(script.splitlines()[0], f"rm -rf {config['git']['HOME_PATH']} {home}",
                         "the word of an earlier start goes before anything can fail: /tmp outlives a hard stop of the node")
        self.assertIn(f"export HOME={config['git']['HOME_PATH']}\n", script)
        self.assertTrue(config["git"]["HOME_PATH"].startswith("/tmp/"),
                        "on the data volume `commit.gpgsign` outlives the key, and the forge refuses merges without one")
        self.assertGreater(script.index("commit.gpgsign true"), script.index("--verify"),
                           "signing goes on before the key has made a good signature")

    def test_no_rebase_where_a_reader_trusts_the_signature(self):
        """Gitea signs what a rebase writes, merged or not; scripts/tests/test-gitea-merge-signing.sh shows both."""
        body = json.loads((ROOT / "scripts/owner-ops/ailab-merge-styles.json").read_text(encoding="utf-8"))
        for name in ("allow_rebase", "allow_rebase_explicit", "allow_rebase_update", "allow_fast_forward_only_merge"):
            self.assertIs(body[name], False, name)

    def test_the_flux_unit_waits_for_nothing(self):
        unit, = documents(ROOT / UNIT)
        self.assertEqual(unit["spec"]["path"], "./kubernetes/apps/apps/gitea/merge-key")
        self.assertIs(unit["spec"]["wait"], False)
        self.assertNotIn("dependsOn", unit["spec"], "`apps` waits for HelmRelease gitea, and that waits for this")
        self.assertNotIn("merge-key", str(documents(FORGE / "kustomization.yaml")[0]["resources"]))

    def test_every_file_the_signing_test_reads_starts_it(self):
        text = (ROOT / ".gitea/workflows/gitea-merge-signing.yaml").read_text(encoding="utf-8")
        on = yaml.safe_load(text)[True]  # YAML 1.1 reads the key `on` as a boolean
        paths = on["pull_request"]["paths"]
        self.assertEqual(on["push"], {"branches": ["main"], "paths": paths})
        for path in paths:
            self.assertTrue((ROOT / path.removesuffix("/**")).exists(), path)
        for read in ("kubernetes/apps/apps/gitea/gitea.yaml", "kubernetes/apps/apps/gitea/merge-key/**",
                     "scripts/owner-ops/ailab-merge-styles.json", "scripts/tests/test-gitea-merge-signing.sh"):
            self.assertIn(read, paths)

    def test_the_runbook_names_what_is_there(self):
        text = (ROOT / "docs/runbooks/gitea-merge-signing.md").read_text(encoding="utf-8")
        for path in set(re.findall(r"`((?:kubernetes|scripts|docs|\.gitea)/[\w./-]+)`", text)):
            self.assertTrue((ROOT / path).exists(), path)
        for name in ("KEY_NUMBER", "merge-key-fingerprint", "signing-key.gpg", "ailab-merge-styles.ops", "prune: disabled"):
            self.assertIn(name, text)


if __name__ == "__main__":
    unittest.main()
