"""Pins the phase 2 contract of hosted SpecPulse (kubernetes/apps/specpulse-hosted/{install,app}).

The identity layer's own contract is test_specpulse_hosted_identity.py. Here: who may reach Keycloak and the app
pod across ALL layers together (NetworkPolicy grants are additive), the secret mounts (mode, and exactly the files
the stack gives each role), the shared image digest, and the Flux chain. PyYAML is the runner's system package.
"""
import pathlib
import sys
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_specpulse_hosted_identity as base  # noqa: E402  (a module import: its TestCases are not re-run here)

REPO = base.REPO
ROOT = REPO / "kubernetes/apps/specpulse-hosted"
LAYERS = ("identity", "install", "app")
IMAGE = ("registry.chifor.me/specpulse/specpulse@sha256:"
         "1a3ff73e93835d299431b24d44b477b6fb86c03f1c5d3b5831a4651bbe94b542")
MODE_0440 = 0o440
# What the stack (compose.hosted.yaml at cchifor/specpulse 00da4143) gives each role, as /run/secrets/<name>.
STACK_SECRETS = {
    "install": {"policy", "clients", "install", "provision"},
    "web": {"policy", "clients", "root"},
    "provision": {"policy", "clients", "provision", "google_id", "google_secret"},
}
# Phase 2 admits exactly these to Keycloak: the install Job's pods and the app pod, on 8080.
IDENTITY_INGRESS_ALLOWLIST = [
    ({"app.kubernetes.io/name": "specpulse-install"}, 8080),
    ({"app.kubernetes.io/name": "specpulse-hosted"}, 8080),
]


def layer_objects(layer):
    kust = base.load(ROOT / layer / "kustomization.yaml")[0]
    out = []
    for res in kust["resources"]:
        out += base.load(ROOT / layer / res)
    return out


def all_objects():
    return [d for layer in LAYERS for d in layer_objects(layer)]


def ingress_summary(grants):
    """(from-pod-labels, port) per grant; anything not shaped like a podSelector-only rule is kept raw so it fails."""
    out = []
    for _name, rule in grants:
        sources = rule.get("from") or []
        ports = rule.get("ports") or []
        for src in sources or [None]:
            for port in ports or [None]:
                if (src and set(src) == {"podSelector"} and port and set(port) <= {"protocol", "port"}):
                    out.append((src["podSelector"].get("matchLabels"), port["port"]))
                else:
                    out.append((src, port))
    return out


def secret_volume_problems(pod_spec):
    """Every secret/projected volume must be 0440; returns problems as strings."""
    problems = []
    for vol in pod_spec.get("volumes", []):
        if "secret" in vol:
            problems.append(f"{vol['name']}: plain secret volume (use projected, mode 0440)")
        proj = vol.get("projected")
        if proj is None:
            continue
        if proj.get("defaultMode") != MODE_0440:
            problems.append(f"{vol['name']}: defaultMode {proj.get('defaultMode')!r}")
        for src in proj["sources"]:
            for item in (src.get("secret") or {}).get("items", []):
                if "mode" in item and item["mode"] != MODE_0440:
                    problems.append(f"{vol['name']}/{item['path']}: mode {item['mode']!r}")
    return problems


def mounted_files(pod_spec, container):
    """Set of /run/secrets/<name> files a container sees."""
    mount = [m for m in container["volumeMounts"] if m["mountPath"] == "/run/secrets"]
    if len(mount) != 1:
        return set()
    vol = next(v for v in pod_spec["volumes"] if v["name"] == mount[0]["name"])
    return {i["path"] for s in vol["projected"]["sources"] for i in s["secret"]["items"]}


class Phase2(unittest.TestCase):
    def setUp(self):
        self.objs = all_objects()

    def find(self, kind, name):
        hits = [d for d in self.objs if d["kind"] == kind and d["metadata"]["name"] == name]
        self.assertEqual(len(hits), 1, f"{kind}/{name}")
        return hits[0]

    def pod(self, kind, name):
        d = self.find(kind, name)
        return d["spec"]["template"]["spec"]

    # --- who reaches what -------------------------------------------------------------------------------------
    def test_identity_ingress_is_exactly_the_install_job_and_the_app_pod_on_8080(self):
        labels = self.find("Deployment", "identity")["spec"]["template"]["metadata"]["labels"]
        got = ingress_summary(base.ingress_grants_to(self.objs, labels))
        self.assertEqual(sorted(map(str, got)), sorted(map(str, IDENTITY_INGRESS_ALLOWLIST)))

    def test_the_app_pod_and_the_install_job_have_no_ingress(self):
        for deploy_kind, name in (("Deployment", "specpulse-hosted"), ("Job", "install-r1")):
            labels = self.find(deploy_kind, name)["spec"]["template"]["metadata"]["labels"]
            self.assertEqual(base.ingress_grants_to(self.objs, labels), [], name)

    def test_app_and_install_egress_never_reach_private_space(self):
        for name in ("specpulse-hosted", "specpulse-install"):
            pol = self.find("NetworkPolicy", name)["spec"]
            self.assertEqual(sorted(pol["policyTypes"]), ["Egress", "Ingress"])
            for rule in pol["egress"]:
                for to in rule["to"]:
                    block = to.get("ipBlock")
                    if block:
                        self.assertEqual(block["cidr"], "0.0.0.0/0")
                        for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                                     "100.64.0.0/10", "127.0.0.0/8"):
                            self.assertIn(cidr, block["except"], f"{name}: {cidr}")
        self.assertFalse([r for r in self.find("NetworkPolicy", "specpulse-install")["spec"]["egress"]
                          if any("ipBlock" in t for t in r["to"])], "the installer needs no Internet")

    def test_the_negative_fixtures_fail_the_ingress_checks(self):
        labels = {"app.kubernetes.io/name": "specpulse-hosted"}
        extra = {"kind": "NetworkPolicy", "metadata": {"name": "extra"},
                 "spec": {"podSelector": {}, "ingress": [{"ports": [{"port": 8000}]}]}}
        self.assertEqual([g[0] for g in base.ingress_grants_to(self.objs + [extra], labels)], ["extra"])
        ident = {"app.kubernetes.io/name": "identity"}
        extra_cnp = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "x"},
                     "specs": [{"endpointSelector": {}, "ingress": [{"fromEntities": ["world"]}]}]}
        got = ingress_summary(base.ingress_grants_to(self.objs + [extra_cnp], ident))
        self.assertNotEqual(sorted(map(str, got)), sorted(map(str, IDENTITY_INGRESS_ALLOWLIST)))

    # --- secrets ----------------------------------------------------------------------------------------------
    def test_every_secret_mount_is_0440_and_each_role_gets_exactly_its_stack_set(self):
        job = self.pod("Job", "install-r1")
        app = self.pod("Deployment", "specpulse-hosted")
        for spec in (job, app):
            self.assertEqual(secret_volume_problems(spec), [])
            self.assertIs(spec["automountServiceAccountToken"], False)
            self.assertEqual(spec["securityContext"]["fsGroup"], 10001)
        self.assertEqual(mounted_files(job, job["containers"][0]), STACK_SECRETS["install"])
        by_name = {c["name"]: c for c in app["containers"]}
        self.assertEqual(sorted(by_name), ["provision", "web"])
        self.assertEqual(mounted_files(app, by_name["web"]), STACK_SECRETS["web"])
        self.assertEqual(mounted_files(app, by_name["provision"]), STACK_SECRETS["provision"])

    def test_the_install_credential_is_the_one_keycloak_reads(self):
        job = self.pod("Job", "install-r1")
        sources = [s["secret"] for v in job["volumes"] if "projected" in v for s in v["projected"]["sources"]]
        install = [s for s in sources if s["name"] == "specpulse-hosted-install"]
        self.assertEqual(len(install), 1)
        self.assertEqual([i["key"] for i in install[0]["items"]], ["install"])

    def test_the_secret_negative_fixtures_fail(self):
        app = yaml.safe_load(yaml.safe_dump(self.pod("Deployment", "specpulse-hosted")))
        web = next(c for c in app["containers"] if c["name"] == "web")
        app["volumes"][[v["name"] for v in app["volumes"]].index("secrets-web")]["projected"]["defaultMode"] = 0o644
        self.assertTrue(secret_volume_problems(app))
        app = yaml.safe_load(yaml.safe_dump(self.pod("Deployment", "specpulse-hosted")))
        vol = next(v for v in app["volumes"] if v["name"] == "secrets-web")
        vol["projected"]["sources"][0]["secret"]["items"].append({"key": "provision", "path": "provision"})
        self.assertNotEqual(mounted_files(app, web), STACK_SECRETS["web"])

    def test_google_is_only_in_the_app_layer_and_keys_only_in_install(self):
        self.assertEqual([d["metadata"]["name"] for d in layer_objects("install") if d["kind"] == "Secret"],
                         ["specpulse-hosted-keys"])
        self.assertEqual([d["metadata"]["name"] for d in layer_objects("app") if d["kind"] == "Secret"],
                         ["specpulse-hosted-google"])
        self.assertFalse([d for d in layer_objects("identity") if "google" in d["metadata"]["name"]])
        keys = self.find("Secret", "specpulse-hosted-keys")
        self.assertEqual(keys["metadata"]["annotations"][base.PRUNE], "disabled")

    # --- the pod -----------------------------------------------------------------------------------------------
    def test_one_digest_for_every_role_and_every_container_is_restricted(self):
        job = self.pod("Job", "install-r1")
        app = self.pod("Deployment", "specpulse-hosted")
        containers = job["containers"] + app.get("initContainers", []) + app["containers"]
        self.assertEqual(len(containers), 4)
        for c in containers:
            self.assertEqual(c["image"], IMAGE, c["name"])
            sc = c["securityContext"]
            self.assertIs(sc["runAsNonRoot"], True, c["name"])
            self.assertEqual(sc["runAsUser"], 10001, c["name"])
            self.assertIs(sc["allowPrivilegeEscalation"], False, c["name"])
            self.assertIs(sc["readOnlyRootFilesystem"], True, c["name"])
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"], c["name"])
            self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault", c["name"])
            self.assertEqual(c["resources"]["limits"]["memory"] is not None, True)
        roles = {c["args"][0] for c in job["containers"] + app["containers"]}
        self.assertEqual(roles, {"install", "web", "provision"})
        self.assertEqual(app["securityContext"]["fsGroupChangePolicy"], "OnRootMismatch")

    def test_storage_and_service(self):
        for name, size in (("control", "1Gi"), ("customers", "20Gi")):
            pvc = self.find("PersistentVolumeClaim", name)
            self.assertEqual(pvc["metadata"]["annotations"][base.PRUNE], "disabled")
            self.assertEqual(pvc["spec"]["storageClassName"], "qnap-iscsi")
            self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])
            self.assertEqual(pvc["spec"]["resources"]["requests"]["storage"], size)
        app = self.pod("Deployment", "specpulse-hosted")
        by_name = {c["name"]: c for c in app["containers"]}
        mounts = {n: {m["mountPath"] for m in c["volumeMounts"]} for n, c in by_name.items()}
        self.assertIn("/data", mounts["web"])
        self.assertNotIn("/data", mounts["provision"])  # only web mounts the customer data
        self.assertEqual([p["port"] for p in self.find("Service", "specpulse-hosted")["spec"]["ports"]], [8000])
        self.assertEqual(self.find("Deployment", "specpulse-hosted")["spec"]["strategy"]["type"], "Recreate")
        probe = by_name["web"]["readinessProbe"]["httpGet"]
        self.assertEqual((probe["path"], probe["httpHeaders"][0]["value"]), ("/healthz", "specpulse.ai"))

    def test_the_install_job_is_a_numbered_job_without_ttl(self):
        job = self.find("Job", "install-r1")
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        self.assertEqual(job["spec"]["backoffLimit"], 3)
        self.assertEqual(job["spec"]["template"]["spec"]["restartPolicy"], "Never")

    # --- Flux --------------------------------------------------------------------------------------------------
    def test_the_flux_chain_is_identity_install_app(self):
        ks = {k["metadata"]["name"]: k["spec"] for k in base.load(base.FLUX)}
        self.assertEqual(list(ks), ["specpulse-hosted-identity", "specpulse-hosted-install", "specpulse-hosted-app"])
        self.assertEqual([d["name"] for d in ks["specpulse-hosted-install"]["dependsOn"]], ["specpulse-hosted-identity"])
        self.assertEqual([d["name"] for d in ks["specpulse-hosted-app"]["dependsOn"]], ["specpulse-hosted-install"])
        for name, spec in ks.items():
            self.assertIs(spec["wait"], True, name)
            self.assertTrue(spec["path"].startswith("./kubernetes/apps/specpulse-hosted/"), name)
            self.assertEqual(spec["decryption"]["provider"], "sops", name)


if __name__ == "__main__":
    unittest.main()
