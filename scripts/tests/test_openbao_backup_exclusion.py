"""OpenBao's unseal key and privileged tokens stay out of Velero (security/openbao/backup-exclusion.yaml, ADR 0010).

Runs the CronJob's own script (label.py, extracted from its ConfigMap) against a stub kube-apiserver and proves
that it sends exactly one label-only merge patch per named Secret, asks for a metadata-only answer, treats an absent
Secret as fine, and fails (exit 1) on a refusal, an unreachable API, an answer without the label, or a full Secret
answer, without ever printing Secret data. Then checks that the Role, the script, the alert and kube-state-metrics'
label allowlist name the same Secrets and the same label, and that the Role grants `patch` on those names only.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

import yaml

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "kubernetes/apps/infrastructure/security/openbao/backup-exclusion.yaml"
RULES = ROOT / "kubernetes/apps/infrastructure/monitoring/openbao-backup-exclusion-rules.yaml"
KPS = ROOT / "kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml"
NAMES = ["openbao-keys", "openbao-breakglass-token", "openbao-bootstrap-token", "openbao-boot",
         "openbao-operator-provisioner-token"]
LABEL, VALUE = "velero.io/exclude-from-backup", "true"
CANARY = "CANARY-UNSEAL-KEY-7f3a"


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def doc(kind, path=MANIFEST):
    found = [d for d in docs(path) if d["kind"] == kind]
    assert len(found) == 1, (kind, len(found))
    return found[0]


class StubApi(BaseHTTPRequestHandler):
    """A kube-apiserver for the five Secrets. `modes` maps a name to how it answers (default: present)."""
    modes = {}
    calls = []

    def log_message(self, *args):
        pass

    def do_PATCH(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        StubApi.calls.append({"path": self.path, "body": body, "headers": dict(self.headers)})
        name = self.path.rsplit("/", 1)[-1]
        mode = StubApi.modes.get(name, "present")
        if mode == "absent":
            return self.answer(404, {"kind": "Status", "code": 404, "reason": "NotFound"})
        if mode == "forbidden":
            return self.answer(403, {"kind": "Status", "code": 403, "reason": "Forbidden"})
        labels = dict(json.loads(body)["metadata"]["labels"])
        if mode == "stripped":  # e.g. a webhook or a writer removes it again
            labels = {}
        if mode == "full":  # a server that ignores the metadata-only Accept
            return self.answer(200, {"kind": "Secret", "apiVersion": "v1",
                                     "metadata": {"name": name, "labels": labels}, "data": {"unseal_key": CANARY}})
        return self.answer(200, {"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1",
                                 "metadata": {"name": name, "namespace": "openbao", "labels": labels}})

    def answer(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class LabellerScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.script = Path(cls.tmp.name) / "label.py"
        cls.script.write_text(doc("ConfigMap")["data"]["label.py"])
        cls.sa = Path(cls.tmp.name) / "sa"
        cls.sa.mkdir()
        (cls.sa / "token").write_text("sa-token\n")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StubApi)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        StubApi.modes, StubApi.calls = {}, []

    def run_script(self, api=None):
        env = dict(os.environ, SA_DIR=str(self.sa),
                   KUBE_API=api or f"http://127.0.0.1:{self.server.server_address[1]}")
        return subprocess.run([sys.executable, str(self.script)], capture_output=True, text=True, env=env, timeout=60)

    def test_labels_every_present_secret_with_one_label_only_patch(self):
        StubApi.modes = {"openbao-bootstrap-token": "absent", "openbao-boot": "absent"}
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c["path"] for c in StubApi.calls],
                         [f"/api/v1/namespaces/openbao/secrets/{n}" for n in NAMES])
        for call in StubApi.calls:
            self.assertEqual(json.loads(call["body"]), {"metadata": {"labels": {LABEL: VALUE}}})
            self.assertEqual(call["headers"]["Content-Type"], "application/merge-patch+json")
            self.assertEqual(call["headers"]["Accept"], "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1")
            self.assertEqual(call["headers"]["Authorization"], "Bearer sa-token")
        self.assertIn("openbao-keys: labelled velero.io/exclude-from-backup=true", r.stdout)
        self.assertIn("openbao-operator-provisioner-token: labelled", r.stdout)
        self.assertIn("openbao-boot: absent", r.stdout)
        self.assertIn("openbao-bootstrap-token: absent", r.stdout)
        self.assertNotIn("FAIL", r.stdout)

    def test_all_absent_is_success(self):
        StubApi.modes = {n: "absent" for n in NAMES}
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count(": absent"), 5)

    def test_a_refused_patch_fails_and_the_others_still_run(self):
        StubApi.modes = {"openbao-keys": "forbidden"}
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: openbao-keys: the patch answered HTTP 403", r.stdout)
        self.assertEqual(len(StubApi.calls), 5)
        self.assertIn("openbao-breakglass-token: labelled", r.stdout)

    def test_an_answer_without_the_label_fails(self):
        StubApi.modes = {"openbao-breakglass-token": "stripped"}
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: openbao-breakglass-token: the answer does not show", r.stdout)

    def test_a_full_secret_answer_fails_and_its_data_is_never_printed(self):
        StubApi.modes = {n: "full" for n in NAMES}
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("the answer does not show"), 5)
        self.assertNotIn(CANARY, r.stdout + r.stderr)

    def test_an_unreachable_api_fails(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))  # and does not listen; held until the end, so that no other test gets the port
            r = self.run_script(api=f"http://127.0.0.1:{s.getsockname()[1]}")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("the kube-apiserver is unreachable"), 5)


class ManifestsAgree(unittest.TestCase):
    def script_names(self):
        src = doc("ConfigMap")["data"]["label.py"]
        m = re.search(r"NAMES = \(([^)]*)\)", src)
        return re.findall(r'"([^"]+)"', m.group(1))

    def test_role_grants_patch_on_the_five_names_only(self):
        role = doc("Role")
        self.assertEqual(role["metadata"]["namespace"], "openbao")
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["secrets"],
                                          "resourceNames": NAMES, "verbs": ["patch"]}])

    def test_script_alert_and_role_name_the_same_secrets(self):
        self.assertEqual(self.script_names(), NAMES)
        expr = doc("PrometheusRule", RULES)["spec"]["groups"][0]["rules"][0]["expr"]
        m = re.search(r'kube_secret_info\{namespace="openbao", secret=~"([^"]+)"\}', expr)
        self.assertEqual(m.group(1).split("|"), NAMES)
        self.assertIn('label_velero_io_exclude_from_backup="true"', expr)

    def test_cronjob_runs_the_script_every_fifteen_minutes_as_its_own_account(self):
        cj = doc("CronJob")
        self.assertEqual(cj["spec"]["schedule"], "*/15 * * * *")
        pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "openbao-backup-exclusion")
        self.assertEqual(pod["containers"][0]["command"], ["python3", "-u", "/scripts/label.py"])
        self.assertIn("@sha256:", pod["containers"][0]["image"])
        self.assertEqual(pod["volumes"][0]["configMap"]["name"], doc("ConfigMap")["metadata"]["name"])

    def test_egress_reaches_only_dns_and_the_kube_apiserver(self):
        cnp = doc("CiliumNetworkPolicy")
        self.assertEqual(cnp["spec"]["endpointSelector"]["matchLabels"],
                         {"app.kubernetes.io/name": "openbao-backup-exclusion"})
        egress = cnp["spec"]["egress"]
        self.assertEqual(len(egress), 2)
        self.assertEqual(egress[0]["toEndpoints"], [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "kube-system",
                                                                     "k8s-app": "kube-dns"}}])
        self.assertEqual(egress[1], {"toEntities": ["kube-apiserver"],
                                     "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}]}]})

    def test_admission_policy_makes_the_patch_grant_label_only(self):
        # `patch` could rewrite data; the policy denies this ServiceAccount every Secret change but the label.
        # The CEL itself was proven against a real kube-apiserver (the PR records it); this pins its scope.
        vap = doc("ValidatingAdmissionPolicy")
        self.assertEqual(vap["spec"]["failurePolicy"], "Fail")
        mc = vap["spec"]["matchConstraints"]
        self.assertEqual(mc["namespaceSelector"], {"matchLabels": {"kubernetes.io/metadata.name": "openbao"}})
        self.assertEqual(mc["resourceRules"], [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["UPDATE"],
                                                "resources": ["secrets"]}])
        self.assertEqual([c["expression"] for c in vap["spec"]["matchConditions"]],
                         ["request.userInfo.username == 'system:serviceaccount:openbao:openbao-backup-exclusion'"])
        cel = " ".join(v["expression"] for v in vap["spec"]["validations"])
        for field in ("object.type", "object.data", "object.immutable", "object.metadata.annotations",
                      "object.metadata.finalizers", "object.metadata.ownerReferences",
                      f"'{LABEL}' in object.metadata.labels", f"object.metadata.labels[k] == '{VALUE}'"):
            self.assertIn(field, cel)
        binding = doc("ValidatingAdmissionPolicyBinding")
        self.assertEqual(binding["spec"], {"policyName": vap["metadata"]["name"], "validationActions": ["Deny"]})

    def test_kube_state_metrics_exports_the_label(self):
        hr = doc("HelmRelease", KPS)
        allow = hr["spec"]["values"]["kube-state-metrics"]["metricLabelsAllowlist"]
        self.assertIn(f"secrets=[{LABEL}]", allow)

    def test_the_labeller_is_deployed(self):
        k = yaml.safe_load((MANIFEST.parent / "kustomization.yaml").read_text())
        self.assertIn(MANIFEST.name, k["resources"])
        k = yaml.safe_load((RULES.parent / "kustomization.yaml").read_text())
        self.assertIn(RULES.name, k["resources"])


if __name__ == "__main__":
    unittest.main()
