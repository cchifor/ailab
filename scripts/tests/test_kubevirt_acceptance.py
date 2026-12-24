#!/usr/bin/env python3
"""scripts/kubevirt-acceptance.py (ADR 0049): the read-only post-install gate, against fake `kubectl get` output.

No cluster, no network: `collect` runs a fake kubectl that answers from a snapshot built here, and `evaluate` is checked
on a healthy install and on each way one can be wrong. The script's expected replica counts are tied to the manifests.

    python3 -m unittest discover -s scripts/tests -p "test_kubevirt_acceptance.py" -v
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
_spec = importlib.util.spec_from_file_location("kubevirt_acceptance", ROOT / "scripts" / "kubevirt-acceptance.py")
acc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acc)

DIGEST = "@sha256:" + "a" * 64
CPS = ["talos-cp1", "talos-cp2", "talos-cp3"]


def node(name, labels, ip):
    return {"metadata": {"name": name, "labels": labels},
            "status": {"addresses": [{"type": "InternalIP", "address": ip}, {"type": "Hostname", "address": name}]}}


def pod(name, component, node_name, image=None, ready=True):
    return {"metadata": {"name": name, "labels": {"kubevirt.io": component}},
            "spec": {"nodeName": node_name, "containers": [
                {"name": component, "image": image or f"registry.chifor.me/kubevirt/{component}{DIGEST}"}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}


def healthy() -> dict:
    nodes = [node(cp, {acc.CP: ""}, f"192.168.0.4{i + 1}") for i, cp in enumerate(CPS)]
    nodes.append(node("relay-worker-1", {acc.POOL: "true", "dedicated": "relay-worker"}, "192.168.0.52"))
    nodes.append(node("talos-agent-node-1", {acc.AGENT: "true", acc.POOL: "false"}, "192.168.0.47"))
    deployments, pods = [], []
    for name, replicas in acc.EXPECTED_DEPLOYMENTS.items():
        deployments.append({"metadata": {"name": name}, "spec": {"replicas": replicas},
                            "status": {"readyReplicas": replicas,
                                       "conditions": [{"type": "Available", "status": "True"}]}})
        pods += [pod(f"{name}-{i}", name, CPS[i]) for i in range(replicas)]
    pods.append(pod("virt-handler-x", "virt-handler", "relay-worker-1"))
    pdbs = [{"metadata": {"name": f"{n}-pdb"},
             "spec": {"minAvailable": r - 1, "selector": {"matchLabels": {"kubevirt.io": n}}},
             "status": {"disruptionsAllowed": 1}} for n, r in acc.EXPECTED_DEPLOYMENTS.items() if n != "virt-operator"]
    eviction_hook = {"name": "virt-launcher-eviction-interceptor.kubevirt.io", "failurePolicy": "Fail",
                     "timeoutSeconds": 10, "clientConfig": {"service": {"namespace": "kubevirt", "name": "virt-api"}},
                     "rules": [{"operations": ["*"], "resources": ["pods/eviction"]}]}
    other_hook = {"name": "unrelated.example", "clientConfig": {"service": {"namespace": "other"}},
                  "rules": [{"resources": ["pods/eviction"]}]}
    data = {
        "nodes": nodes,
        "kubevirt": [{"metadata": {"name": "kubevirt"}, "status": {
            "phase": "Deployed", "observedKubeVirtVersion": "v1.9.1",
            "conditions": [{"type": "Available", "status": "True"}]}}],
        "deployments": deployments,
        "daemonsets": [{"metadata": {"name": "virt-handler"},
                        "status": {"desiredNumberScheduled": 1, "numberReady": 1}}],
        "pods": pods,
        "pdbs": pdbs,
        "apiservices": [
            {"metadata": {"name": "v1.subresources.kubevirt.io"}, "spec": {"group": "subresources.kubevirt.io"},
             "status": {"conditions": [{"type": "Available", "status": "True"}]}},
            {"metadata": {"name": "v1.apps"}, "spec": {"group": "apps"}, "status": {}}],
        "validating_webhooks": [{"metadata": {"name": "virt-api-validator"}, "webhooks": [eviction_hook]},
                                {"metadata": {"name": "other"}, "webhooks": [other_hook]}],
        "mutating_webhooks": [],
    }
    return {name: {"ok": True, "data": {"items": items}} for name, items in data.items()}


def statuses(snap, check):
    return [s for s, c, _ in acc.evaluate(snap) if c == check]


class HealthyInstallTest(unittest.TestCase):
    def test_a_healthy_install_passes(self):
        results = acc.evaluate(healthy())
        self.assertEqual([r for r in results if r[0] not in (acc.PASS, acc.INFO)], [])
        self.assertEqual(acc.exit_code(results), 0)
        checks = {c for _, c, _ in results}
        for name in ("kubevirt.deployed", "deployments.expected", "virt-api.available", "virt-api.apiservice",
                     "pdb.virt-api", "virt-handler.pool_only", "images.mirrored_digests", "eviction_webhooks",
                     *(f"placement.{d}" for d in acc.EXPECTED_DEPLOYMENTS)):
            self.assertIn(name, checks)

    def test_the_eviction_webhooks_are_recorded(self):
        infos = [d for s, c, d in acc.evaluate(healthy()) if s == acc.INFO]
        self.assertEqual(infos, ["virt-api-validator/virt-launcher-eviction-interceptor.kubevirt.io: "
                                 "failurePolicy Fail, timeoutSeconds 10"])


class FailureTest(unittest.TestCase):
    def mutate(self, name):
        snap = healthy()
        return snap, snap[name]["data"]["items"]

    def test_two_replicas_on_one_node(self):
        snap, pods = self.mutate("pods")
        next(p for p in pods if p["metadata"]["name"] == "virt-api-1")["spec"]["nodeName"] = "talos-cp1"
        self.assertEqual(statuses(snap, "placement.virt-api"), [acc.FAIL])
        self.assertEqual(acc.exit_code(acc.evaluate(snap)), 1)

    def test_a_missing_replica(self):
        snap, pods = self.mutate("pods")
        next(p for p in pods if p["metadata"]["name"] == "virt-controller-2")["status"]["phase"] = "Pending"
        self.assertEqual(statuses(snap, "placement.virt-controller"), [acc.FAIL])

    def test_a_control_plane_pod_on_the_pool_or_an_agent_node(self):
        for target, check in (("relay-worker-1", "pool.handler_only"), ("talos-agent-node-1", "agent_nodes.untouched")):
            with self.subTest(target):
                snap, pods = self.mutate("pods")
                next(p for p in pods if p["metadata"]["name"] == "virt-exportproxy-0")["spec"]["nodeName"] = target
                self.assertEqual(statuses(snap, "placement.virt-exportproxy"), [acc.FAIL])
                self.assertEqual(statuses(snap, check), [acc.FAIL])

    def test_an_unexpected_deployment(self):
        snap, deployments = self.mutate("deployments")
        deployments.append({"metadata": {"name": "virt-synchronization-controller"}, "spec": {"replicas": 2}})
        self.assertEqual(statuses(snap, "deployments.expected"), [acc.FAIL])

    def test_virt_api_not_available(self):
        snap, deployments = self.mutate("deployments")
        next(d for d in deployments if d["metadata"]["name"] == "virt-api")["status"]["readyReplicas"] = 2
        self.assertEqual(statuses(snap, "virt-api.available"), [acc.FAIL])
        snap, services = self.mutate("apiservices")
        services[0]["status"]["conditions"][0]["status"] = "False"
        self.assertEqual(statuses(snap, "virt-api.apiservice"), [acc.FAIL])

    def test_the_pdb(self):
        cases = {
            "minAvailable from 2 replicas": lambda b, api: api["spec"].update(minAvailable=1),
            "no disruption allowed": lambda b, api: api["status"].update(disruptionsAllowed=0),
            "a second PDB over virt-api": lambda b, api: b.append(copy.deepcopy(api) | {"metadata": {"name": "x"}}),
            "none over virt-api": lambda b, api: b.remove(api),
        }
        for label, change in cases.items():
            with self.subTest(label):
                snap, pdbs = self.mutate("pdbs")
                (api,) = [b for b in pdbs if b["metadata"]["name"] == "virt-api-pdb"]
                change(pdbs, api)
                self.assertEqual(statuses(snap, "pdb.virt-api"), [acc.FAIL])

    def test_virt_handler_off_the_pool(self):
        snap, pods = self.mutate("pods")
        pods.append(pod("virt-handler-y", "virt-handler", "talos-cp1"))
        self.assertEqual(statuses(snap, "virt-handler.pool_only"), [acc.FAIL])
        snap, nodes = self.mutate("nodes")
        next(n for n in nodes if n["metadata"]["name"] == "relay-worker-1")["status"]["addresses"][0]["address"] = \
            "192.168.0.99"
        self.assertEqual(statuses(snap, "virt-handler.pool_only"), [acc.FAIL])

    def test_an_image_by_tag(self):
        snap, pods = self.mutate("pods")
        pods[0]["spec"]["containers"][0]["image"] = "quay.io/kubevirt/virt-operator:v1.9.1"
        self.assertEqual(statuses(snap, "images.mirrored_digests"), [acc.FAIL])

    def test_no_eviction_webhook(self):
        snap, configs = self.mutate("validating_webhooks")
        configs[0]["webhooks"] = []
        self.assertEqual(statuses(snap, "eviction_webhooks"), [acc.FAIL])

    def test_a_cr_that_is_not_deployed(self):
        snap, crs = self.mutate("kubevirt")
        crs[0]["status"]["phase"] = "Deploying"
        self.assertEqual(statuses(snap, "kubevirt.deployed"), [acc.FAIL])

    def test_a_failed_query_is_unknown_never_a_pass(self):
        for name in acc.QUERIES:
            with self.subTest(name):
                snap = healthy()
                snap[name] = {"ok": False, "error": "kubectl exit 1: forbidden"}
                results = acc.evaluate(snap)
                self.assertIn(acc.UNKNOWN, {s for s, _, _ in results})
                self.assertEqual(acc.exit_code(results), 2)


class CollectTest(unittest.TestCase):
    def fake_run(self, snap, calls):
        by_argv = {tuple(argv): name for name, argv in acc.QUERIES.items()}

        def run(argv):
            calls.append(argv)
            name = by_argv[tuple(argv[argv.index("--context") + 2:])]
            return subprocess.CompletedProcess(argv, 0, json.dumps(snap[name]["data"]), "")
        return run

    def test_every_query_is_a_get_on_the_ailab_context(self):
        calls = []
        snap = acc.collect(run=self.fake_run(healthy(), calls))
        self.assertEqual(acc.exit_code(acc.evaluate(snap)), 0)
        self.assertEqual(len(calls), len(acc.QUERIES))
        for argv in calls:
            self.assertEqual(argv[:4], ["kubectl", "--context", "admin@ai", "get"])
            self.assertNotIn("secret", " ".join(argv).lower())
        calls.clear()
        acc.collect("/k/config", run=self.fake_run(healthy(), calls))
        self.assertEqual(calls[0][:5], ["kubectl", "--kubeconfig", "/k/config", "--context", "admin@ai"])

    def test_refuses_anything_but_get(self):
        for argv in (["delete", "pods"], ["apply", "-f", "x"], ["get", "secrets"], ["exec", "x"]):
            with self.subTest(argv):
                with self.assertRaises(ValueError):
                    acc.check_argv(argv)

    def test_a_failing_kubectl_is_unknown(self):
        def run(argv):
            return subprocess.CompletedProcess(argv, 1, "", "error: context not found")
        snap = acc.collect(run=run)
        self.assertFalse(any(v["ok"] for v in snap.values()))
        self.assertEqual(acc.exit_code(acc.evaluate(snap)), 2)

    def test_main_prints_json_and_returns_the_exit_code(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = acc.main(["--json"], run=self.fake_run(healthy(), []))
        self.assertEqual(rc, 0)
        self.assertTrue(all(r["status"] in (acc.PASS, acc.INFO) for r in json.loads(buf.getvalue())))


class ManifestAgreementTest(unittest.TestCase):
    def test_expected_replicas_are_the_manifests(self):
        import test_kubevirt_flux as flux
        infra = flux.CR["spec"]["infra"]["replicas"]
        self.assertEqual(acc.EXPECTED_DEPLOYMENTS, {"virt-operator": flux.DEPLOYMENT["spec"]["replicas"],
                                                    "virt-api": infra, "virt-controller": infra,
                                                    "virt-exportproxy": infra})
        self.assertEqual(acc.KUBEVIRT_VERSION, flux.PINS["version"])
        self.assertRegex("registry.chifor.me/kubevirt/virt-api" + DIGEST, acc.MIRRORED)
        self.assertEqual(acc.MIRRORED.pattern, flux.MIRRORED_DIGEST.pattern)


if __name__ == "__main__":
    unittest.main()
