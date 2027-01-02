"""kubernetes/apps/relay-agent-release: the two signers and the read-only report (relay issue 1051).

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
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_host_signer as signer  # noqa: E402
import relay_agent_policy_signer as policy_signer  # noqa: E402

TREE = ROOT / "kubernetes/apps/relay-agent-release"
CLUSTER = ROOT / "kubernetes/apps/clusters/ai"
NAMESPACE = "relay-agent-release"


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


KUSTOMIZATION = documents(TREE / "kustomization.yaml")[0]
ALL = [d for name in KUSTOMIZATION["resources"] for d in documents(TREE / name)]


SIGNERS = {"signer": "relay-agent-host-signer", "policy": "relay-agent-policy-signer"}


def of_kind(kind):
    return [d for d in ALL if d["kind"] == kind]


def named(kind, name):
    (found,) = [d for d in of_kind(kind) if d["metadata"]["name"] == name]
    return found


def pods():
    crons = {key: named("CronJob", name)["spec"]["jobTemplate"]["spec"]["template"] for key, name in SIGNERS.items()}
    return {**crons, "report": of_kind("Deployment")[0]["spec"]["template"]}


class Tree(unittest.TestCase):
    def test_every_file_is_listed_and_everything_is_in_its_own_namespace(self):
        self.assertEqual(sorted(KUSTOMIZATION["resources"] + ["kustomization.yaml"]), sorted(p.name for p in TREE.glob("*.yaml")))
        self.assertEqual({d["metadata"]["name"] for d in of_kind("Namespace")}, {NAMESPACE, "relay-agent-bootstrap"})
        elsewhere = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]) for d in ALL if d["kind"] != "Namespace"
                     and d["metadata"]["name"] != "relay-agent-release-site" and d["metadata"]["namespace"] != NAMESPACE}
        # The right to read the one source, which lives where Flux is (Access holds what it says), and the two accounts of the
        # bootstrap's logins (test_relay_agent_guards.py).
        self.assertEqual(elsewhere, {(kind, "flux-system", "relay-agent-host-signer-source") for kind in ("Role", "RoleBinding")}
                         | {("RoleBinding", "flux-system", "relay-agent-policy-signer-source")}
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
    def test_all_are_unprivileged_and_pinned(self):
        self.assertEqual({d["metadata"]["name"] for d in of_kind("CronJob")}, set(SIGNERS.values()))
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

    def test_the_signer_of_the_policy_gets_names_and_nothing_that_is_signed(self):
        """No setting and no argument is a word of what it signs: a Job that somebody starts of it signs the same bytes or none."""
        spec, host = pods()["policy"]["spec"], pods()["signer"]["spec"]
        (container,), (other,) = spec["containers"], host["containers"]
        env, theirs = ({e["name"]: e["value"] for e in c["env"]} for c in (container, other))
        self.assertEqual(sorted(env), sorted(policy_signer.SETTINGS))
        self.assertEqual(container["command"], ["python3", "-u", "-B", "/scripts/relay_agent_policy_signer.py"])
        self.assertNotIn("args", container)
        self.assertNotIn("envFrom", container)
        self.assertEqual({name for name, value in env.items() if not value}, {"RELEASE_MIRROR_URL"}, "the kustomization writes it")
        for name in ("OPENBAO_ADDR", "OPENBAO_CA", "RESULT_NAMESPACE", "SOURCE_NAMESPACE", "SOURCE_NAME"):
            self.assertEqual(env[name], theirs[name], "the same vault and the same source as the host release's signer")
        self.assertEqual(env["RESULT_CONFIGMAP"], "relay-agent-fleet-policy-signed")
        self.assertEqual(container["image"], other["image"])

    def test_the_login_of_the_policys_signer_is_the_one_that_the_provision_job_makes(self):
        spec = pods()["policy"]["spec"]
        env = {e["name"]: e["value"] for e in spec["containers"][0]["env"]}
        script = (ROOT / "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml").read_text(encoding="utf-8")
        (tokens,) = [v["projected"]["sources"] for v in spec["volumes"] if v["name"] == "openbao"]
        ((source,),) = [[t["serviceAccountToken"] for t in tokens]]
        self.assertEqual(env["OPENBAO_ROLE"], spec["serviceAccountName"])
        self.assertIn(f"\n    FLEET_KEY={fleet.KEY}\n    FLEET_POLICY={env['OPENBAO_ROLE']}\n", script)
        self.assertIn(f'\n    short_login "$FLEET_POLICY" {NAMESPACE} {source["audience"]} 2 || {{\n', script)
        self.assertNotEqual(source["audience"], "", "an ordinary token of the account is of no use at OpenBao")
        (mount,) = [m["mountPath"] for m in spec["containers"][0]["volumeMounts"] if m["name"] == "openbao"]
        self.assertEqual(env["OPENBAO_TOKEN_FILE"], f"{mount}/{source['path']}")

    def test_a_run_of_the_policys_signer_outlives_no_node(self):
        """Nothing of it is on one node, and a run that does not end is replaced by the next: its memory is in the API server."""
        cron = named("CronJob", "relay-agent-policy-signer")["spec"]
        self.assertEqual(cron["concurrencyPolicy"], "Replace")
        self.assertEqual(cron["jobTemplate"]["spec"]["backoffLimit"], 0)
        self.assertLess(cron["jobTemplate"]["spec"]["activeDeadlineSeconds"], 300, "the pause between two runs")
        spec = pods()["policy"]["spec"]
        self.assertFalse({"nodeName", "nodeSelector", "affinity"} & set(spec))
        self.assertEqual({next(key for key in v if key != "name") for v in spec["volumes"]}, {"configMap", "secret", "projected", "emptyDir"})

    def test_each_signer_makes_its_own_directory_below_the_volume(self):
        """The root of an emptyDir belongs to root, fsGroup changes only its group, and git stops in a repository of another
        owner."""
        for key in SIGNERS:
            spec = pods()[key]["spec"]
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
        sources = {directory: volumes[mounts[f"{env['REPORT_DIR']}/{directory}"]]["configMap"]
                   for directory in {path.partition("/")[0] for path in signer.REPORTS.values()}}
        # The pairing's belongs to a unit that ships suspended (test_relay_agent_pairing.py): its absence stops nothing.
        self.assertEqual({directory: (source["name"], source.get("optional", False)) for directory, source in sources.items()},
                         {"signatures": ("relay-agent-host-signatures", False), "approvals": ("relay-agent-approval-report", False),
                          "pairing": ("relay-agent-pairing-report", True), "policy": ("relay-agent-fleet-policy-signed", False)})
        served = {path.partition("/")[2] for path in signer.REPORTS.values() if path.startswith("policy/")}
        self.assertEqual(served, {policy_signer.SIGNATURE, policy_signer.HALF, policy_signer.REFUSED}, "every name that the signer publishes")
        self.assertTrue(all(m.get("readOnly") for m in container["volumeMounts"]))


class Access(unittest.TestCase):
    def test_each_writer_may_write_its_one_result_and_the_signers_read_the_one_source(self):
        roles = {(r["metadata"]["namespace"], r["metadata"]["name"]): r["rules"] for r in of_kind("Role")}
        group, plural = signer.SOURCES.partition(".")[2], signer.SOURCES.partition(".")[0]

        def one(name, *verbs):
            return [{"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [name], "verbs": list(verbs)}]
        self.assertEqual(roles, {
            (NAMESPACE, "relay-agent-host-signer"): one("relay-agent-host-signatures", "get", "update", "patch"),
            (NAMESPACE, "relay-agent-policy-signer"): one("relay-agent-fleet-policy-signed", "get", "update"),
            (NAMESPACE, "relay-agent-approval-report"): one("relay-agent-approval-report", "get", "update", "patch"),
            ("flux-system", "relay-agent-host-signer-source"): [
                {"apiGroups": [group], "resources": [plural], "resourceNames": ["relay-agent-verified"], "verbs": ["get"]}]})
        self.assertEqual({b["roleRef"]["kind"] for b in of_kind("RoleBinding")}, {"Role"})
        subjects = {(b["metadata"]["namespace"], b["metadata"]["name"], b["roleRef"]["name"]): [(s["namespace"], s["name"]) for s in b["subjects"]]
                    for b in of_kind("RoleBinding")}
        self.assertEqual(subjects, {
            (NAMESPACE, "relay-agent-host-signer", "relay-agent-host-signer"): [(NAMESPACE, "relay-agent-host-signer")],
            (NAMESPACE, "relay-agent-policy-signer", "relay-agent-policy-signer"): [(NAMESPACE, "relay-agent-policy-signer")],
            (NAMESPACE, "relay-agent-approval-report", "relay-agent-approval-report"): [("relay-agent-vm", "relay-agent-change-notice")],
            ("flux-system", "relay-agent-host-signer-source", "relay-agent-host-signer-source"): [(NAMESPACE, "relay-agent-host-signer")],
            ("flux-system", "relay-agent-policy-signer-source", "relay-agent-host-signer-source"): [(NAMESPACE, "relay-agent-policy-signer")]})
        self.assertEqual(of_kind("ClusterRole") + of_kind("ClusterRoleBinding"), [])
        jobs = documents(ROOT / "kubernetes/apps/relay-agent-jobs/rbac.yaml")
        self.assertIn(("relay-agent-vm", "relay-agent-change-notice"),
                      [(d["metadata"]["namespace"], d["metadata"]["name"]) for d in jobs if d["kind"] == "ServiceAccount"])
        config = [d for d in documents(ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml")
                  if d["metadata"]["name"] == "relay-agent-jobs-config"][0]
        notice = json.loads(config["data"]["jobs.json"])["notice"]
        self.assertEqual((notice["report_namespace"], notice["report_configmap"]), (NAMESPACE, "relay-agent-approval-report"))
        for doc in (named("ConfigMap", name) for name in ("relay-agent-host-signatures", "relay-agent-approval-report",
                                                          "relay-agent-fleet-policy-signed")):
            self.assertEqual(doc["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"], "IfNotPresent")
            self.assertNotIn("data", doc)

    def test_the_signers_memory_is_not_pruned(self):
        """The one record of the highest signed sequence, and of the commit that each tag was signed for; and the one of the highest epoch
        of the agents' policy. Their namespace says the same word as those of the applier, until stage 4 of the teardown
        (test_relay_agent_guards.py, Admission)."""
        for name in ("relay-agent-host-signatures", "relay-agent-fleet-policy-signed"):
            self.assertEqual(named("ConfigMap", name)["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"], "disabled", name)

    def test_default_deny_and_what_each_pod_opens(self):
        (deny,) = of_kind("NetworkPolicy")
        self.assertEqual(deny["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
        sign, report = (named("CiliumNetworkPolicy", n)["spec"] for n in ("relay-agent-host-signer", "relay-agent-report"))
        for spec, key in ((sign, "signer"), (report, "report")):
            labels = pods()[key]["metadata"]["labels"]
            self.assertLessEqual(spec["endpointSelector"]["matchLabels"].items(), labels.items())
        policy = named("CiliumNetworkPolicy", "relay-agent-policy-signer")["spec"]
        self.assertLessEqual(policy["endpointSelector"]["matchLabels"].items(), pods()["policy"]["metadata"]["labels"].items())
        self.assertEqual({**policy, "endpointSelector": None}, {**sign, "endpointSelector": None}, "the two signers reach the same")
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
        crons = {d["metadata"]["name"]: d["spec"]["jobTemplate"]["spec"]["template"]["spec"] for d in docs if d["kind"] == "CronJob"}
        spec, other = crons[SIGNERS["signer"]], crons[SIGNERS["policy"]]
        env = {e["name"]: e.get("value", "") for e in spec["containers"][0]["env"]}
        site = named("ConfigMap", "relay-agent-release-site")["data"]
        self.assertEqual((env["SIGNING_KEY_NAME"], env["RELEASE_TAG_PATTERN"], env["RELEASE_MIRROR_URL"]),
                         (site["signing_key_name"], site["release_tag_pattern"], site["release_mirror_url"]))
        (scripts,) = [v["configMap"]["name"] for v in spec["volumes"] if v["name"] == "scripts"]
        self.assertRegex(scripts, r"^relay-agent-release-scripts-[a-z0-9]+$")
        self.assertEqual([v["configMap"]["name"] for v in other["volumes"] if v["name"] == "scripts"], [scripts])
        self.assertIn({"name": "RELEASE_MIRROR_URL", "value": site["release_mirror_url"]}, other["containers"][0]["env"])


if __name__ == "__main__":
    unittest.main()
