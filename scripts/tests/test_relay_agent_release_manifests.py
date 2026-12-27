"""kubernetes/apps/relay-agent-release: the release signer and the read-only report (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_release_manifests -v

Reads the files as YAML. No cluster and no network. Where `kustomize` or `kubectl` is installed the tree is
also rendered, offline; without them that one test is skipped, and .gitea/workflows/manifests.yaml runs it.
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_built as built  # noqa: E402
import relay_agent_host_signer as signer  # noqa: E402

TREE = ROOT / "kubernetes/apps/relay-agent-release"
CLUSTER = ROOT / "kubernetes/apps/clusters/ai"
NAMESPACE = "relay-agent-release"


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


KUSTOMIZATION = documents(TREE / "kustomization.yaml")[0]
ALL = [d for name in KUSTOMIZATION["resources"] for d in documents(TREE / name)]


def of_kind(kind):
    return [d for d in ALL if d["kind"] == kind]


def named(kind, name):
    (found,) = [d for d in of_kind(kind) if d["metadata"]["name"] == name]
    return found


def pods():
    cron, deployment = of_kind("CronJob")[0], of_kind("Deployment")[0]
    return {"signer": cron["spec"]["jobTemplate"]["spec"]["template"], "report": deployment["spec"]["template"]}


class Tree(unittest.TestCase):
    def test_every_file_is_listed_and_everything_is_in_its_own_namespace(self):
        self.assertEqual(sorted(KUSTOMIZATION["resources"] + ["kustomization.yaml"]), sorted(p.name for p in TREE.glob("*.yaml")))
        self.assertEqual({d["metadata"]["name"] for d in of_kind("Namespace")}, {NAMESPACE, "relay-agent-bootstrap"})
        elsewhere = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]) for d in ALL if d["kind"] != "Namespace"
                     and d["metadata"]["name"] != "relay-agent-release-site" and d["metadata"]["namespace"] != NAMESPACE}
        # The right to read the one source, which lives where Flux is (Access holds what it says), and the two accounts of the
        # bootstrap's logins (test_relay_agent_guards.py).
        self.assertEqual(elsewhere, {(kind, "flux-system", "relay-agent-host-signer-source") for kind in ("Role", "RoleBinding")}
                         | {("ServiceAccount", "relay-agent-bootstrap", name) for name in ("relay-agent-iac-bootstrap", "relay-agent-release-key-read")})
        self.assertEqual(of_kind("Secret") + of_kind("ExternalSecret"), [], "no credential is stored here")

    def test_the_scripts_are_byte_identical_copies(self):
        (generated,) = KUSTOMIZATION["configMapGenerator"]
        self.assertEqual(sorted(generated["files"]), sorted(p.name for p in TREE.glob("*.py")))
        for name in generated["files"]:
            self.assertEqual((TREE / name).read_bytes(), (ROOT / "scripts" / name).read_bytes(), f"cp scripts/{name}")

    def test_the_flux_object(self):
        (flux,) = documents(CLUSTER / "relay-agent-release.yaml")
        self.assertEqual(flux["spec"]["path"], "./kubernetes/apps/relay-agent-release")
        self.assertEqual((flux["spec"]["wait"], flux["spec"]["prune"]), (False, True))
        needed = {row["name"] for row in flux["spec"]["dependsOn"]}
        self.assertEqual(needed, {"relay-agent-guards", "infrastructure", "openbao", "cert-manager-config"})
        for name in needed - {"infrastructure"}:
            self.assertTrue(any(d.get("kind") == "Kustomization" and d["metadata"]["name"] == name
                                for path in CLUSTER.rglob("*.yaml") for d in documents(path) if isinstance(d, dict)), name)


class Pods(unittest.TestCase):
    def test_both_are_unprivileged_and_pinned(self):
        for name, template in pods().items():
            spec = template["spec"]
            self.assertIs(spec["securityContext"]["runAsNonRoot"], True)
            (container,) = spec["containers"]
            self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")
            self.assertEqual(container["securityContext"]["capabilities"], {"drop": ["ALL"]})
            self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
            self.assertIn("limits", container["resources"], name)
            self.assertFalse({"hostNetwork", "hostPID", "hostIPC"} & set(spec))
            self.assertFalse([v for v in spec["volumes"] if "hostPath" in v])

    def test_the_signers_settings_are_the_scripts_and_the_undecided_ones_come_from_the_site_file(self):
        (container,) = pods()["signer"]["spec"]["containers"]
        env = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(sorted(env), sorted(signer.SETTINGS))
        self.assertEqual(container["command"][-1], "sign")
        replaced = {rule["source"]["fieldPath"].split(".")[1]: re.search(r"name=([A-Z_]+)\]\.value$",
                    rule["targets"][0]["fieldPaths"][0]).group(1) for rule in KUSTOMIZATION["replacements"]}
        site = named("ConfigMap", "relay-agent-release-site")
        self.assertEqual(site["metadata"]["annotations"]["config.kubernetes.io/local-config"], "true")
        self.assertEqual(set(replaced), set(site["data"]))
        self.assertEqual({name for name, value in env.items() if not value}, set(replaced.values()))
        self.assertEqual((env["RESULT_NAMESPACE"], env["RESULT_CONFIGMAP"]), (NAMESPACE, "relay-agent-host-signatures"))
        (source,) = documents(ROOT / "kubernetes/apps/relay-agent-source/source.yaml")
        self.assertEqual((env["SOURCE_NAMESPACE"], env["SOURCE_NAME"]),
                         (source["metadata"]["namespace"], source["metadata"]["name"]))
        self.assertEqual(signer.SOURCES, "gitrepositories." + source["apiVersion"].split("/")[0])

    def test_the_signer_makes_its_own_directory_below_the_volume(self):
        """The root of an emptyDir belongs to root, fsGroup changes only its group, and git stops in a repository of another
        owner."""
        spec = pods()["signer"]["spec"]
        (container,) = spec["containers"]
        (work,) = [pathlib.PurePosixPath(e["value"]) for e in container["env"] if e["name"] == "WORK_DIR"]
        empty = {v["name"] for v in spec["volumes"] if "emptyDir" in v}
        mounts = {pathlib.PurePosixPath(m["mountPath"]) for m in container["volumeMounts"] if m["name"] in empty}
        self.assertNotIn(work, mounts)
        self.assertTrue(set(work.parents) & mounts, work)

    def test_the_server_holds_no_identity_and_reads_the_results(self):
        spec = pods()["report"]["spec"]
        self.assertIs(spec["automountServiceAccountToken"], False)
        (container,) = spec["containers"]
        self.assertEqual(container["command"][-1], "serve")
        env = {e["name"]: e["value"] for e in container["env"]}
        mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
        volumes = {v["name"]: v for v in spec["volumes"]}
        for path in signer.REPORTS.values():
            directory, _, _ = path.partition("/")
            source = volumes[mounts[f"{env['REPORT_DIR']}/{directory}"]]["configMap"]
            # The third belongs to a unit that ships suspended (test_relay_agent_pairing.py): its absence stops nothing.
            self.assertIn((source["name"], source.get("optional", False)),
                          (("relay-agent-host-signatures", False), ("relay-agent-approval-report", False),
                           ("relay-agent-pairing-report", True)))
        self.assertTrue(all(m.get("readOnly") for m in container["volumeMounts"]))


class Access(unittest.TestCase):
    def test_each_writer_may_write_its_one_result_and_the_signer_reads_the_one_source(self):
        roles = {(r["metadata"]["namespace"], r["metadata"]["name"]): r["rules"] for r in of_kind("Role")}
        rule = {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "update", "patch"]}
        group, plural = signer.SOURCES.partition(".")[2], signer.SOURCES.partition(".")[0]
        self.assertEqual(roles, {
            (NAMESPACE, "relay-agent-host-signer"): [{**rule, "resourceNames": ["relay-agent-host-signatures"]}],
            (NAMESPACE, "relay-agent-approval-report"): [{**rule, "resourceNames": ["relay-agent-approval-report"]}],
            ("flux-system", "relay-agent-host-signer-source"): [
                {"apiGroups": [group], "resources": [plural], "resourceNames": ["relay-agent-verified"], "verbs": ["get"]}]})
        self.assertEqual({b["roleRef"]["kind"] for b in of_kind("RoleBinding")}, {"Role"})
        subjects = {(b["metadata"]["namespace"], b["roleRef"]["name"]): [(s["namespace"], s["name"]) for s in b["subjects"]]
                    for b in of_kind("RoleBinding")}
        self.assertEqual(subjects, {
            (NAMESPACE, "relay-agent-host-signer"): [(NAMESPACE, "relay-agent-host-signer")],
            (NAMESPACE, "relay-agent-approval-report"): [("relay-agent-vm", "relay-agent-change-notice")],
            ("flux-system", "relay-agent-host-signer-source"): [(NAMESPACE, "relay-agent-host-signer")]})
        self.assertEqual(of_kind("ClusterRole") + of_kind("ClusterRoleBinding"), [])
        jobs = documents(ROOT / "kubernetes/apps/relay-agent-jobs/rbac.yaml")
        self.assertIn(("relay-agent-vm", "relay-agent-change-notice"),
                      [(d["metadata"]["namespace"], d["metadata"]["name"]) for d in jobs if d["kind"] == "ServiceAccount"])
        config = [d for d in documents(ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml")
                  if d["metadata"]["name"] == "relay-agent-jobs-config"][0]
        notice = json.loads(config["data"]["jobs.json"])["notice"]
        self.assertEqual((notice["report_namespace"], notice["report_configmap"]), (NAMESPACE, "relay-agent-approval-report"))
        for doc in (named("ConfigMap", "relay-agent-host-signatures"), named("ConfigMap", "relay-agent-approval-report")):
            self.assertEqual(doc["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"], "IfNotPresent")
            self.assertNotIn("data", doc)

    def test_the_signers_memory_is_not_pruned(self):
        """The one record of the highest signed sequence, and of the commit that each tag was signed for. Its namespace says the
        same word as those of the applier, until stage 4 of the teardown (test_relay_agent_guards.py, Admission)."""
        word = named("ConfigMap", "relay-agent-host-signatures")["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"]
        self.assertEqual(word, "disabled")

    def test_default_deny_and_what_each_pod_opens(self):
        (deny,) = of_kind("NetworkPolicy")
        self.assertEqual(deny["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
        sign, report = (named("CiliumNetworkPolicy", n)["spec"] for n in ("relay-agent-host-signer", "relay-agent-report"))
        for spec, key in ((sign, "signer"), (report, "report")):
            labels = pods()[key]["metadata"]["labels"]
            self.assertLessEqual(spec["endpointSelector"]["matchLabels"].items(), labels.items())
        self.assertNotIn("ingress", sign)
        self.assertNotIn("egress", report)
        identity = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        host = identity["host_pull"]["mirror_url"].split("/")[2]
        self.assertEqual([f for rule in sign["egress"] for f in rule.get("toFQDNs", [])], [{"matchName": host}])
        for rule in sign["egress"]:
            self.assertNotIn("toCIDR", rule)
            self.assertNotIn("world", rule.get("toEntities", []))

    def test_the_port_is_free_and_the_certificates_name_is_the_estate_cas(self):
        (service,) = of_kind("Service")
        (port,) = service["spec"]["ports"]
        # By a text search, because a tree may hold files that are not plain YAML.
        users = [p for p in (ROOT / "kubernetes").rglob("*.yaml")
                 if re.search(rf"nodePort:\s*{port['nodePort']}\b", p.read_text(encoding="utf-8", errors="replace"))]
        self.assertEqual(users, [TREE / "report-server.yaml"])
        (certificate,) = of_kind("Certificate")
        self.assertEqual(certificate["spec"]["secretTemplate"], {"labels": {"velero.io/exclude-from-backup": "true"}})
        self.assertEqual(certificate["spec"]["issuerRef"]["name"], "ailab-ca")
        self.assertEqual(certificate["spec"]["dnsNames"], [f"relay-agent-report.{NAMESPACE}.svc"])


#: What builds a tree here, or None: script-tests has nothing, and what needs it is skipped there. A step of manifests.yaml says
#: RELAY_AGENT_KUSTOMIZE=docker. Then it is the image that scripts/manifest-lint.sh pins, whatever is installed, and nothing is skipped.
KUSTOMIZE = (["docker"] if os.environ.get("RELAY_AGENT_KUSTOMIZE") == "docker" else
             ["kustomize", "build"] if shutil.which("kustomize") else
             ["kubectl", "kustomize"] if shutil.which("kubectl") else None)
NO_KUSTOMIZE = "no kustomize or kubectl here; .gitea/workflows/manifests.yaml runs this with manifest-lint's image"


def kustomized(top, path="."):
    """The objects that kustomize makes of PATH below TOP, offline. A build that fails is an error."""
    if KUSTOMIZE == ["docker"]:
        text = built.kustomize(path, top, built.pinned_image())
    else:
        text = subprocess.run([*KUSTOMIZE, str(top / path)], capture_output=True, check=True, timeout=120).stdout.decode()
    return [d for d in yaml.safe_load_all(text) if d]


def scratch():
    """A directory for a tree that a test makes: below the checkout for the image, because Docker need not see this machine's /tmp."""
    return tempfile.TemporaryDirectory(prefix=".relay-agent-render-", dir=ROOT if KUSTOMIZE == ["docker"] else None)


@unittest.skipUnless(KUSTOMIZE, NO_KUSTOMIZE)
class Render(unittest.TestCase):
    def test_the_site_values_reach_the_signer_and_the_site_object_is_not_applied(self):
        docs = kustomized(ROOT, "kubernetes/apps/relay-agent-release")
        self.assertFalse([d for d in docs if d["metadata"]["name"] == "relay-agent-release-site"])
        (cron,) = [d for d in docs if d["kind"] == "CronJob"]
        spec = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value", "") for e in spec["containers"][0]["env"]}
        site = named("ConfigMap", "relay-agent-release-site")["data"]
        self.assertEqual((env["SIGNING_KEY_NAME"], env["RELEASE_TAG_PATTERN"], env["RELEASE_MIRROR_URL"]),
                         (site["signing_key_name"], site["release_tag_pattern"], site["release_mirror_url"]))
        (scripts,) = [v["configMap"]["name"] for v in spec["volumes"] if v["name"] == "scripts"]
        self.assertRegex(scripts, r"^relay-agent-release-scripts-[a-z0-9]+$")


if __name__ == "__main__":
    unittest.main()
