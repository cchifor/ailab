"""The relay-workspace StorageClass and its reaper (relay#1027 item A0).

Source-level gates on kubernetes/apps/infrastructure/storage/{local-path-provisioner,relay-workspace}.yaml:
  - the class is never the default, is Retain and WaitForFirstConsumer, and is scoped to relay-worker-1 twice
    (allowedTopologies and the provisioner's per-class node map), on a /var path of its own, never the QNAP or a
    control plane; the provisioner's config lists every class it serves and keeps `local-path` unchanged;
  - the reaper's authority is exactly list/patch on PVs and get on one Node, confined by its admission policy,
    with a short-lived token, PSA restricted and egress to DNS and the kube-apiserver only;
  - the PV guard binds every principal; the relay-worker disk validation allows only 200 and 250 GiB.
Then the CronJob's own reap.py runs against a stub kube-apiserver: which PVs it hands over, which it refuses,
and that a PV of another class is never patched or named.

The CEL itself is type-checked and exercised against a real kube-apiserver by
scripts/tests/test-relay-workspace-apiserver.sh (docker); this file pins its scope.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import copy
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

import yaml

ROOT = Path(__file__).resolve().parents[2]
STORAGE = ROOT / "kubernetes/apps/infrastructure/storage"
LPP = STORAGE / "local-path-provisioner.yaml"
REAPER = STORAGE / "relay-workspace.yaml"
CLASS, NODE, BASE = "relay-workspace", "relay-worker-1", "/var/relay-workspaces"
REAPER_USER = "system:serviceaccount:relay-workspace-reaper:relay-workspace-reaper"
LPP_USER = "system:serviceaccount:local-path-storage:local-path-provisioner-service-account"
NOW = 1_800_000_000  # the stub's clock (NOW_EPOCH)


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def one(path, kind, name=None):
    found = [d for d in docs(path) if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]
    assert len(found) == 1, (path.name, kind, name, len(found))
    return found[0]


def all_manifests():
    for p in sorted((ROOT / "kubernetes").rglob("*.yaml")):
        if "/infra/" in p.as_posix() or ".sops." in p.name:
            continue
        try:
            yield p, [d for d in yaml.safe_load_all(p.read_text(encoding="utf-8")) if isinstance(d, dict)]
        except yaml.YAMLError:
            continue  # templated or non-Kubernetes YAML


class TheClass(unittest.TestCase):
    def setUp(self):
        self.sc = one(LPP, "StorageClass", CLASS)
        self.config = json.loads(one(LPP, "ConfigMap", "local-path-config")["data"]["config.json"])

    def test_never_the_default(self):
        self.assertEqual(self.sc["metadata"]["annotations"], {"storageclass.kubernetes.io/is-default-class": "false"})
        defaults = sorted(d["metadata"]["name"] for p, ds in all_manifests() for d in ds
                          if d.get("kind") == "StorageClass" and
                          ((d.get("metadata") or {}).get("annotations") or {}).get(
                              "storageclass.kubernetes.io/is-default-class") == "true")
        self.assertEqual(defaults, ["nfs-csi"], "exactly one default class, and it is not relay-workspace")

    def test_retain_and_wait_for_first_consumer(self):
        self.assertEqual(self.sc["provisioner"], "rancher.io/local-path")
        self.assertEqual(self.sc["reclaimPolicy"], "Retain")
        self.assertEqual(self.sc["volumeBindingMode"], "WaitForFirstConsumer")
        self.assertIs(self.sc["allowVolumeExpansion"], False)

    def test_scoped_to_relay_worker_1_by_topology(self):
        self.assertEqual(self.sc["allowedTopologies"],
                         [{"matchLabelExpressions": [{"key": "kubernetes.io/hostname", "values": [NODE]}]}])

    def test_scoped_to_relay_worker_1_by_the_provisioner(self):
        # No DEFAULT_PATH_FOR_NON_LISTED_NODES: any other node is "config doesn't contain node ..."
        self.assertEqual(self.config["storageClassConfigs"][CLASS], {"nodePathMap": [{"node": NODE, "paths": [BASE]}]})
        self.assertEqual(self.sc["parameters"], {"nodePath": BASE})  # must be one of the node's paths

    def test_a_dedicated_persistent_talos_path(self):
        paths = {c: p for c, cfg in self.config["storageClassConfigs"].items()
                 for m in cfg["nodePathMap"] for p in m["paths"]}
        self.assertTrue(BASE.startswith("/var/"), "Talos: only /var (EPHEMERAL) is writable and persistent")
        self.assertEqual(len(set(paths.values())), len(paths), "each class has a directory of its own")
        self.assertFalse(any(paths[c].startswith(BASE) for c in paths if c != CLASS))

    def test_every_local_path_class_is_configured_and_local_path_is_unchanged(self):
        # With storageClassConfigs set, v0.0.39 refuses ("BUG: Got request for unexpected storage class") a class
        # it is not told about, and ignores the top-level nodePathMap.
        served = sorted(d["metadata"]["name"] for p, ds in all_manifests() for d in ds
                        if d.get("kind") == "StorageClass" and d.get("provisioner") == "rancher.io/local-path")
        self.assertEqual(sorted(self.config["storageClassConfigs"]), served)
        self.assertEqual(self.config["nodePathMap"], [])
        self.assertEqual(self.config["storageClassConfigs"]["local-path"], {"nodePathMap": [
            {"node": "DEFAULT_PATH_FOR_NON_LISTED_NODES", "paths": ["/var/local-path-provisioner"]}]})
        self.assertEqual(one(LPP, "StorageClass", "local-path")["reclaimPolicy"], "Delete")

    def test_never_the_qnap_or_a_control_plane(self):
        # A hostPath directory on relay-worker-1, whose only disk is on ai-node3's local-lvm, not qnap-nfs.
        nodes = [m["node"] for m in self.config["storageClassConfigs"][CLASS]["nodePathMap"]]
        self.assertFalse([n for n in nodes if "cp" in n or "control" in n])
        tf = (ROOT / "kubernetes/infra/agent-nodes/relay-workers.tf").read_text(encoding="utf-8")
        self.assertIn("datastore_id = var.vm_datastore", tf)
        variables = (ROOT / "kubernetes/infra/agent-nodes/variables.tf").read_text(encoding="utf-8")
        m = re.search(r'variable "vm_datastore" \{.*?default\s*=\s*"([^"]+)"', variables, re.S)
        self.assertEqual(m.group(1), "local-lvm")
        self.assertIn('v.node_name == "ai-node3"', tf)

    def test_teardown_is_the_wipe(self):
        cm = one(LPP, "ConfigMap", "local-path-config")["data"]
        self.assertEqual(cm["teardown"].strip().splitlines()[-1].strip(), 'rm -rf "$VOL_DIR"')

    def test_the_disk_grow_is_bounded(self):
        tf = (ROOT / "kubernetes/infra/agent-nodes/relay-workers.tf").read_text(encoding="utf-8")
        self.assertIn("contains([200, 250], v.disk_gb)", tf)
        self.assertNotIn("v.disk_gb == 200", tf)

    def test_deployed(self):
        k = yaml.safe_load((STORAGE / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn(LPP.name, k["resources"])
        self.assertIn(REAPER.name, k["resources"])


class TheReapersAuthority(unittest.TestCase):
    def test_cluster_role_is_list_and_patch_on_pvs_and_get_on_one_node(self):
        role = one(REAPER, "ClusterRole")
        self.assertEqual(role["rules"], [
            {"apiGroups": [""], "resources": ["persistentvolumes"], "verbs": ["list", "patch"]},
            {"apiGroups": [""], "resources": ["nodes"], "resourceNames": [NODE], "verbs": ["get"]}])
        crb = one(REAPER, "ClusterRoleBinding")
        self.assertEqual(crb["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual(crb["subjects"], [{"kind": "ServiceAccount", "name": "relay-workspace-reaper",
                                            "namespace": "relay-workspace-reaper"}])

    def test_nothing_else_binds_the_reaper(self):
        found = []
        for p, ds in all_manifests():
            for d in ds:
                if d.get("kind") in ("RoleBinding", "ClusterRoleBinding"):
                    for s in d.get("subjects") or []:
                        if s.get("name") == "relay-workspace-reaper" or s.get("namespace") == "relay-workspace-reaper":
                            found.append((p.name, d["metadata"]["name"]))
        self.assertEqual(found, [(REAPER.name, "relay-workspace-reaper")])

    def test_short_lived_token_restricted_pod_and_pinned_image(self):
        self.assertIs(one(REAPER, "ServiceAccount")["automountServiceAccountToken"], False)
        ns = one(REAPER, "Namespace")["metadata"]["labels"]
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(ns[f"pod-security.kubernetes.io/{mode}"], "restricted")
        cj = one(REAPER, "CronJob")
        pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "relay-workspace-reaper")
        self.assertIs(pod["automountServiceAccountToken"], False)
        token = [s["serviceAccountToken"] for v in pod["volumes"] if "projected" in v
                 for s in v["projected"]["sources"] if "serviceAccountToken" in s]
        self.assertEqual(len(token), 1)
        self.assertLessEqual(token[0]["expirationSeconds"], 600)
        c = pod["containers"][0]
        self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(c["command"], ["python3", "-I", "-u", "/scripts/reap.py"])
        self.assertEqual(c["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(cj["spec"]["concurrencyPolicy"], "Forbid")
        self.assertEqual(cj["spec"]["jobTemplate"]["spec"]["backoffLimit"], 0)  # a failure is a failed Job

    def test_egress_is_dns_and_the_kube_apiserver_only(self):
        cnp = one(REAPER, "CiliumNetworkPolicy")
        self.assertEqual(cnp["spec"]["endpointSelector"]["matchLabels"], {"app.kubernetes.io/name": "relay-workspace-reaper"})
        egress = cnp["spec"]["egress"]
        self.assertEqual(len(egress), 2)
        self.assertEqual(egress[1], {"toEntities": ["kube-apiserver"],
                                     "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}]}]})
        self.assertIn({"toEntities": ["world"]}, cnp["spec"]["egressDeny"])

    def test_scope_policy_confines_every_write_of_the_reaper(self):
        vap = one(REAPER, "ValidatingAdmissionPolicy", "relay-workspace-reaper-scope")
        self.assertEqual(vap["spec"]["failurePolicy"], "Fail")
        self.assertEqual(vap["spec"]["matchConstraints"]["resourceRules"], [
            {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE", "DELETE"],
             "resources": ["persistentvolumes", "persistentvolumes/status"]}])
        self.assertEqual([c["expression"] for c in vap["spec"]["matchConditions"]],
                         [f"request.userInfo.username == '{REAPER_USER}'"])
        cel = [v["expression"] for v in vap["spec"]["validations"]]
        self.assertIn("request.operation == 'UPDATE'", cel[0])
        self.assertIn("oldObject.spec.storageClassName == 'relay-workspace'", cel[1])
        self.assertIn("oldObject.status.phase == 'Released'", cel[2])
        self.assertIn("oldObject.spec.persistentVolumeReclaimPolicy == 'Retain'", cel[3])
        self.assertIn("object.spec.persistentVolumeReclaimPolicy == 'Delete'", cel[3])
        for field in ("claimRef", "nodeAffinity", "hostPath", "storageClassName", "metadata.labels",
                      "metadata.annotations", "metadata.finalizers", "metadata.ownerReferences"):
            self.assertIn(f"object.{field if field.startswith('metadata') else 'spec.' + field}", cel[4])
        binding = one(REAPER, "ValidatingAdmissionPolicyBinding", "relay-workspace-reaper-scope")
        self.assertEqual(binding["spec"], {"policyName": vap["metadata"]["name"], "validationActions": ["Deny"]})

    def test_pv_guard_binds_everyone(self):
        vap = one(REAPER, "ValidatingAdmissionPolicy", "relay-workspace-pv-guard")
        self.assertEqual(vap["spec"]["failurePolicy"], "Fail")
        self.assertEqual(vap["spec"]["matchConstraints"]["resourceRules"][0]["operations"], ["CREATE", "UPDATE", "DELETE"])
        match = " ".join(c["expression"] for c in vap["spec"]["matchConditions"])
        self.assertNotIn("userInfo", match, "no principal is exempt")
        self.assertIn("has(object.spec.storageClassName)", match)  # a PV with no class never errors into Fail
        cel = " ".join(v["expression"] for v in vap["spec"]["validations"])
        for needle in (f"request.userInfo.username == '{LPP_USER}'", f"'^{BASE}/' + object.metadata.name",
                       "values == ['relay-worker-1']", "object.spec.claimRef.uid != ''",
                       "oldObject.spec.persistentVolumeReclaimPolicy == 'Delete'", "oldObject.spec.claimRef.uid"):
            self.assertIn(needle, cel)
        binding = one(REAPER, "ValidatingAdmissionPolicyBinding", "relay-workspace-pv-guard")
        self.assertEqual(binding["spec"], {"policyName": vap["metadata"]["name"], "validationActions": ["Deny"]})

    def test_the_apiserver_harness_runs_the_live_provisioner_image(self):
        compose = yaml.safe_load((ROOT / "scripts/tests/relay-workspace-apiserver/compose.yaml").read_text(encoding="utf-8"))
        deployment = one(LPP, "Deployment")
        tag = deployment["spec"]["template"]["spec"]["containers"][0]["image"].split(":")[-1]
        self.assertIn(f"local-path-provisioner:{tag}@sha256:", compose["services"]["lpp"]["image"])
        self.assertEqual(compose["networks"]["t"]["ipam"]["config"][0]["subnet"], "10.251.27.0/24")


# --- reap.py against a stub kube-apiserver -----------------------------------------------------------------------
def ts(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pv(name, cls=CLASS, phase="Released", policy="Retain", released=NOW - 7200, **over):
    doc = {"metadata": {"name": name, "resourceVersion": "41",
                        "annotations": {"pv.kubernetes.io/provisioned-by": "rancher.io/local-path"}},
           "spec": {"storageClassName": cls, "persistentVolumeReclaimPolicy": policy,
                    "hostPath": {"path": f"{BASE}/{name}_vm-slot-a_relay-ws-a", "type": "DirectoryOrCreate"},
                    "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                        {"key": "kubernetes.io/hostname", "operator": "In", "values": [NODE]}]}]}},
                    "claimRef": {"namespace": "vm-slot-a", "name": "relay-ws-a", "uid": "u-1"}},
           "status": {"phase": phase, "lastPhaseTransitionTime": ts(released)}}
    for path, value in over.items():
        *head, last = path.split("__")
        d = doc
        for h in head:
            d = d.setdefault(h, {})
        if value is None:
            d.pop(last, None)
        else:
            d[last] = value
    return doc


class Stub(BaseHTTPRequestHandler):
    pages = [[]]
    node = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    node_code = 200
    list_code = 200
    patch_code = 200
    calls = []

    def log_message(self, *a):
        pass

    def answer(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        Stub.calls.append(("GET", self.path, None, dict(self.headers)))
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/v1/persistentvolumes":
            if Stub.list_code != 200:
                return self.answer(Stub.list_code, {"kind": "Status", "message": "no"})
            page = int((urllib.parse.parse_qs(u.query).get("continue") or ["0"])[0])
            more = page + 1 < len(Stub.pages)
            return self.answer(200, {"kind": "PersistentVolumeList", "items": Stub.pages[page],
                                     "metadata": {"continue": str(page + 1) if more else ""}})
        if u.path == f"/api/v1/nodes/{NODE}":
            return self.answer(Stub.node_code, Stub.node if Stub.node_code == 200 else {"kind": "Status"})
        self.answer(404, {"kind": "Status"})

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        Stub.calls.append(("PATCH", self.path, body, dict(self.headers)))
        if Stub.patch_code != 200:
            return self.answer(Stub.patch_code, {"kind": "Status", "message": "denied by policy"})
        self.answer(200, {"spec": {"persistentVolumeReclaimPolicy": body["spec"]["persistentVolumeReclaimPolicy"]}})


class ReapScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.script = Path(cls.tmp.name) / "reap.py"
        cls.script.write_text(one(REAPER, "ConfigMap")["data"]["reap.py"], encoding="utf-8")
        cls.sa = Path(cls.tmp.name) / "sa"
        cls.sa.mkdir()
        (cls.sa / "token").write_text("reaper-token\n")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        Stub.pages, Stub.calls = [[]], []
        Stub.node_code, Stub.list_code, Stub.patch_code = 200, 200, 200
        Stub.node = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}

    def run_reap(self, *pvs, api=None):
        if pvs:
            Stub.pages = [list(pvs)]
        env = dict(os.environ, SA_DIR=str(self.sa), NOW_EPOCH=str(NOW),
                   KUBE_API=api or f"http://127.0.0.1:{self.server.server_address[1]}")
        return subprocess.run([sys.executable, "-I", str(self.script)], capture_output=True, text=True, env=env,
                              timeout=60)

    def patches(self):
        return [c for c in Stub.calls if c[0] == "PATCH"]

    def test_hands_over_a_released_pv_with_one_precondition_patch(self):
        r = self.run_reap(pv("pvc-a"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (call,) = self.patches()
        self.assertEqual(call[1], "/api/v1/persistentvolumes/pvc-a")
        self.assertEqual(call[2], {"metadata": {"resourceVersion": "41"}, "spec": {"persistentVolumeReclaimPolicy": "Delete"}})
        self.assertEqual(call[3]["Content-Type"], "application/merge-patch+json")
        self.assertEqual(call[3]["Authorization"], "Bearer reaper-token")
        self.assertIn("pvc-a: handed to the provisioner's teardown", r.stdout)

    def test_another_class_is_never_touched_or_named(self):
        r = self.run_reap(pv("pvc-other", cls="local-path"), pv("pvc-none", spec__storageClassName=None),
                          pv("pvc-iscsi", cls="qnap-iscsi", policy="Retain"))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.patches(), [])
        for name in ("pvc-other", "pvc-none", "pvc-iscsi"):
            self.assertNotIn(name, r.stdout)
        self.assertFalse([c for c in Stub.calls if "/nodes/" in c[1]], "no candidate, no Node read")

    def test_bound_pending_and_available_are_kept(self):
        r = self.run_reap(pv("pvc-b", phase="Bound"), pv("pvc-p", phase="Pending"), pv("pvc-v", phase="Available"))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.patches(), [])
        for n, ph in (("pvc-b", "Bound"), ("pvc-p", "Pending"), ("pvc-v", "Available")):
            self.assertIn(f"{n}: kept ({ph})", r.stdout)

    def test_inside_the_grace_waits(self):
        r = self.run_reap(pv("pvc-new", released=NOW - 600))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.patches(), [])
        self.assertIn("inside the 3600s grace", r.stdout)

    def test_every_malformed_released_pv_is_refused_and_untouched(self):
        cases = {
            "provisioner": pv("pvc-1", metadata__annotations={}),
            "path outside": pv("pvc-2", spec__hostPath={"path": "/var/local-path-provisioner/pvc-2_ns_c"}),
            "path of another PV": pv("pvc-3", spec__hostPath={"path": f"{BASE}/pvc-9_vm-slot-a_relay-ws-a"}),
            "nested path": pv("pvc-4", spec__hostPath={"path": f"{BASE}/pvc-4_ns_c/../../etc"}),
            "local volume": pv("pvc-5", spec__local={"path": f"{BASE}/pvc-5_ns_c"}),
            "another node": pv("pvc-6", spec__nodeAffinity={"required": {"nodeSelectorTerms": [{"matchExpressions": [
                {"key": "kubernetes.io/hostname", "operator": "In", "values": ["talos-cp1"]}]}]}}),
            "two nodes": pv("pvc-7", spec__nodeAffinity={"required": {"nodeSelectorTerms": [{"matchExpressions": [
                {"key": "kubernetes.io/hostname", "operator": "In", "values": [NODE, "talos-cp1"]}]}]}}),
            "no claim UID": pv("pvc-8", spec__claimRef={"name": "x", "namespace": "y"}),
            "no transition time": pv("pvc-10", status__lastPhaseTransitionTime=None),
            "phase Failed": pv("pvc-11", phase="Failed"),
            "Recycle": pv("pvc-12", policy="Recycle"),
        }
        for what, doc in cases.items():
            with self.subTest(what):
                Stub.calls = []
                r = self.run_reap(doc)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(f"REFUSED: {doc['metadata']['name']}", r.stdout)
                self.assertEqual(self.patches(), [])

    def test_a_refusal_does_not_stop_a_good_pv(self):
        r = self.run_reap(pv("pvc-bad", metadata__annotations={}), pv("pvc-good"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual([c[1] for c in self.patches()], ["/api/v1/persistentvolumes/pvc-good"])

    def test_the_node_must_exist_be_ready_and_not_deleting(self):
        for what, setup in (("absent", lambda: setattr(Stub, "node_code", 404)),
                            ("not ready", lambda: setattr(Stub, "node", {"status": {"conditions": [
                                {"type": "Ready", "status": "False"}]}})),
                            ("no conditions", lambda: setattr(Stub, "node", {"status": {}})),
                            ("deleting", lambda: setattr(Stub, "node", {"metadata": {"deletionTimestamp": "x"},
                                                                         "status": {"conditions": [
                                                                             {"type": "Ready", "status": "True"}]}}))):
            with self.subTest(what):
                self.setUp()
                setup()
                r = self.run_reap(pv("pvc-a"))
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(f"REFUSED: pvc-a: node {NODE}", r.stdout)
                self.assertEqual(self.patches(), [])

    def test_a_flipped_pv_is_pending_then_stalled(self):
        r = self.run_reap(pv("pvc-f", policy="Delete", released=NOW - 7200))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("pvc-f: teardown pending", r.stdout)
        r = self.run_reap(pv("pvc-f", policy="Delete", released=NOW - 3600 - 21600 - 1))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("STALLED: pvc-f", r.stdout)
        self.assertEqual(self.patches(), [])

    def test_being_deleted_is_left_alone(self):
        r = self.run_reap(pv("pvc-d", metadata__deletionTimestamp="2026-12-24T00:00:00Z"))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("pvc-d: being deleted", r.stdout)
        self.assertEqual(self.patches(), [])

    def test_a_conflict_is_left_for_the_next_run_and_a_denial_fails(self):
        Stub.patch_code = 409
        r = self.run_reap(pv("pvc-a"))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("changed since the list", r.stdout)
        Stub.patch_code = 422
        r = self.run_reap(pv("pvc-a"))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("FAIL: pvc-a: the patch was not applied: HTTP 422: denied by policy", r.stdout)

    def test_a_list_failure_fails(self):
        Stub.list_code = 403
        r = self.run_reap()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: cannot list PersistentVolumes: HTTP 403", r.stdout)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        r = self.run_reap(api=f"http://127.0.0.1:{port}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the kube-apiserver is unreachable", r.stdout)

    def test_every_page_is_read(self):
        Stub.pages = [[pv("pvc-x", cls="local-path")], [pv("pvc-second")]]
        r = self.run_reap()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual([c[1] for c in self.patches()], ["/api/v1/persistentvolumes/pvc-second"])
        self.assertIn("2 PVs, 1 of class relay-workspace", r.stdout)

    def test_the_grace_is_an_hour_by_default(self):
        self.assertIn('GRACE = int(os.environ.get("GRACE_SECONDS", "3600"))', one(REAPER, "ConfigMap")["data"]["reap.py"])
        env = one(REAPER, "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0].get("env")
        self.assertIsNone(env, "the CronJob overrides none of the test knobs")


if __name__ == "__main__":
    unittest.main()
