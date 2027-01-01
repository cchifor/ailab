#!/usr/bin/env python3
"""log-store-check (kubernetes/apps/infrastructure/log-store-check) and the policy it verifies.

Two halves. PolicyShape reads the manifests: who may write to Loki, who may read it, and that the reviewed copy the
check compares with is the policy Flux applies; the same for the gateway's configuration. The rest runs check.py against a fake API server and a fake store on
localhost, so its own HTTP code is under test: above all, that NO failure ever ends in a written time.

After an edit of monitoring/loki-networkpolicy.yaml or of the gateway's images, Caddyfile, reloader.sh or config.alloy
(loki-push-gateway), write the reviewed copies again:

    python3 scripts/tests/test_log_store_check.py --write
"""
import copy
import importlib.util
import json
import logging
import pathlib
import re
import socket
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
INFRA = ROOT / "kubernetes/apps/infrastructure"
TREE = INFRA / "log-store-check"
POLICY = INFRA / "monitoring/loki-networkpolicy.yaml"
COPY = TREE / "expected-policy.json"
GATEWAY = INFRA / "loki-push-gateway"
GATEWAY_COPY = TREE / "expected-gateway.json"

_spec = importlib.util.spec_from_file_location("log_store_check", TREE / "check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)
logging.getLogger("log-store-check").addHandler(logging.NullHandler())
logging.getLogger("log-store-check").propagate = False

PUSH = "/loki/api/v1/push"
LOKI = {"app.kubernetes.io/name": "loki", "app.kubernetes.io/instance": "loki",
        "app.kubernetes.io/component": "single-binary", "app.kubernetes.io/part-of": "memberlist"}


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def policy():
    (doc,) = docs(POLICY)
    return doc


def gateway():
    """What the check compares of the gateway: the images of its pod, and the data of the ConfigMaps it mounts by volume."""
    pod = next(d for d in docs(GATEWAY / "deployment.yaml") if d["kind"] == "Deployment")["spec"]["template"]["spec"]
    files = {g["name"]: g["files"] for g in yaml.safe_load(
        (GATEWAY / "kustomization.yaml").read_text(encoding="utf-8"))["configMapGenerator"]}
    return {"images": {c["name"]: c["image"] for c in pod["containers"]},
            "configmaps": {v["name"]: {f: (GATEWAY / f).read_text(encoding="utf-8") for f in files[v["configMap"]["name"]]}
                           for v in pod["volumes"] if "configMap" in v}}


def tree_objects():
    return {(d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"]): d
            for f in sorted(TREE.glob("*.yaml")) if f.name not in ("kustomization.yaml", "log-store-check-rules.test.yaml")
            for d in docs(f)}


def asked(method, path):
    """The right one call to the API server needs: verb, API group, namespace, resource, name."""
    m = re.fullmatch(r"/apis?/(?:([a-z0-9.]+)/)?v\d+/(?:namespaces/([^/]+)/)?([a-z]+)(?:/([^/]+))?", path)
    group, namespace, resource, name = m.groups("")
    return ({"GET": "get" if name else "list", "PATCH": "patch"}[method], group, namespace, resource, name)


def allowed(rule, method, path, port="3100"):
    """What Cilium's proxy does with one request: whole-string match of method and of path with its query."""
    for entry in rule["toPorts"]:
        if port not in [p["port"] for p in entry["ports"]]:
            continue
        http = entry.get("rules", {}).get("http")
        if http is None or any(re.fullmatch(h["method"], method) and re.fullmatch(h["path"], path) for h in http):
            return True
    return False


class PolicyShape(unittest.TestCase):
    def setUp(self):
        self.doc = policy()
        self.rules = self.doc["spec"]["ingress"]

    def rule_for(self, namespace, name):
        found = [r for r in self.rules for e in r.get("fromEndpoints", [])
                 if e["matchLabels"]["k8s:io.kubernetes.pod.namespace"] == namespace
                 and name in e["matchLabels"].values() and r["toPorts"][0]["ports"][0]["port"] == "3100"]
        self.assertEqual(len(found), 1, (namespace, name))
        return found[0]

    def test_the_reviewed_copy_is_the_policy_flux_applies(self):
        self.assertEqual(json.loads(COPY.read_text(encoding="utf-8")), self.doc["spec"],
                         "run: python3 scripts/tests/test_log_store_check.py --write")

    def test_it_selects_the_store_and_flux_applies_it(self):
        self.assertEqual((self.doc["metadata"]["namespace"], self.doc["metadata"]["name"]),
                         (check.STORE_NAMESPACE, check.STORE_POLICY))
        self.assertTrue(check.may_select(self.doc["spec"]["endpointSelector"], LOKI, "monitoring"))
        kustomization = yaml.safe_load((INFRA / "monitoring/kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn(POLICY.name, kustomization["resources"])

    def test_every_http_rule_names_both_a_method_and_a_path(self):
        for rule in self.rules:
            for entry in rule["toPorts"]:
                if entry["ports"][0]["port"] == "3100":
                    self.assertTrue(entry["rules"]["http"])
                    for h in entry["rules"]["http"]:
                        self.assertEqual(set(h), {"method", "path"})

    def test_only_the_collector_the_gateway_and_the_interim_rule_may_write(self):
        writers = [r for r in self.rules if check.admits_push(r)]
        self.assertEqual([allowed(r, "POST", PUSH) for r in writers], [True, True, True])
        self.assertEqual(writers[0]["fromEndpoints"], [{"matchLabels": {
            "k8s:io.kubernetes.pod.namespace": "monitoring",
            "k8s:io.cilium.k8s.policy.serviceaccount": "alloy",
            "app.kubernetes.io/name": "alloy", "app.kubernetes.io/instance": "alloy"}}])
        self.assertEqual(writers[1]["fromEndpoints"], [{"matchLabels": {
            "k8s:io.kubernetes.pod.namespace": "loki-push",
            "k8s:io.cilium.k8s.policy.serviceaccount": "loki-push-gateway",
            "app.kubernetes.io/name": "loki-push-gateway"}}])
        self.assertEqual(writers[2]["fromEntities"], ["world", "remote-node"])
        self.assertTrue(check.outside_writers(self.doc["spec"]))  # so nothing is attested while the interim rule is there
        for writer in writers:  # writing does not include reading
            self.assertFalse(allowed(writer, "GET", "/loki/api/v1/query?query=x"))
            self.assertFalse(allowed(writer, "POST", "/loki/api/v1/delete"))
            self.assertFalse(allowed(writer, "POST", "/otlp/v1/logs"))

    def test_no_rule_names_the_node_itself(self):
        # The kubelet's readiness probe of loki-0 (GET /ready on 3100) comes from the node. Cilium admits the node's
        # own traffic outside the rules; naming `host` in an HTTP rule would put the probe behind the proxy.
        for rule in self.rules:
            self.assertNotIn("host", rule.get("fromEntities", []), rule)
            self.assertNotIn("all", rule.get("fromEntities", []), rule)

    def test_the_lan_readers_may_query_and_do_nothing_else(self):
        (lan,) = [r for r in self.rules if r.get("fromEntities") and not check.admits_push(r)]
        self.assertEqual(lan["fromEntities"], ["world", "remote-node"])
        for path in ("/loki/api/v1/query?query=x", "/loki/api/v1/query_range?query=x&start=1&end=2&limit=5000",
                     "/loki/api/v1/query_range"):
            self.assertTrue(allowed(lan, "GET", path), path)
        for method, path in (("POST", PUSH), ("GET", "/loki/api/v1/labels"), ("GET", "/loki/api/v1/tail?query=x"),
                             ("POST", "/loki/api/v1/query_range"), ("POST", "/loki/api/v1/delete?query=x"),
                             ("GET", "/config"), ("POST", "/flush"), ("GET", "/loki/api/v1/query_rangeX")):
            self.assertFalse(allowed(lan, method, path), (method, path))
        # The reader this rule is for: every Loki path it calls is admitted.
        reader = ROOT / "scripts/relay_agent_trial_check.py"
        if reader.exists():
            for path in set(re.findall(r'"(/loki/api/v1/[\w/]+)"', reader.read_text(encoding="utf-8"))):
                self.assertTrue(allowed(lan, "GET", path + "?query=x"), path)

    def test_readers_keep_the_requests_they_make_and_get_no_other(self):
        gatus = {e["name"]: e["url"] for e in yaml.safe_load(yaml.safe_load(
            (ROOT / "kubernetes/apps/apps/gatus/configmap.yaml").read_text(encoding="utf-8"))["data"]["config.yaml"])["endpoints"]
            if "loki.monitoring" in e.get("url", "")}
        self.assertEqual(set(gatus), {"Loki", "sp-deferred"})
        for url in gatus.values():
            self.assertTrue(allowed(self.rule_for("gatus", "gatus"), "GET", url.split(":3100", 1)[1]), url)
        homepage = self.rule_for("homepage", "homepage")
        self.assertTrue(allowed(homepage, "HEAD", "/ready") and allowed(homepage, "GET", "/ready"))
        grafana = self.rule_for("monitoring", "grafana")
        for path in ("/loki/api/v1/query_range?query=x", "/loki/api/v1/labels", "/loki/api/v1/label/app/values?start=1",
                     "/loki/api/v1/index/stats?query=x", "/loki/api/v1/tail?query=x", "/loki/api/v1/status/buildinfo"):
            self.assertTrue(allowed(grafana, "GET", path), path)
        reader = self.rule_for("strive-ailab", "mcp-worker")
        self.assertTrue(allowed(reader, "GET", "/loki/api/v1/query_range?query=x"))
        self.assertFalse(allowed(reader, "GET", "/loki/api/v1/labels"))
        # The check itself: /ready, and each query path its Store calls, the instant query of old_door_lines among them.
        own = self.rule_for("log-store-check", "log-store-check")
        reads = set(re.findall(r'http_call\("GET", "%s(/loki/api/v1/\w+)\?', pathlib.Path(check.__file__).read_text(encoding="utf-8")))
        self.assertEqual(reads, {"/loki/api/v1/query", "/loki/api/v1/query_range"})
        for path in ("/ready", *(p + "?query=x&time=1" for p in reads)):
            self.assertTrue(allowed(own, "GET", path), path)
        for who in (("gatus", "gatus"), ("homepage", "homepage"), ("monitoring", "grafana"),
                    ("strive-ailab", "mcp-worker"), ("log-store-check", "log-store-check")):
            for method, path in (("POST", PUSH), ("POST", "/loki/api/v1/delete?query=x"), ("DELETE", "/loki/api/v1/delete"),
                                 ("POST", "/flush"), ("GET", "/ingester/shutdown"), ("GET", "/config")):
                self.assertFalse(allowed(self.rule_for(*who), method, path), (who, method, path))

    def test_the_other_ports_are_the_stores_own(self):
        others = [r for r in self.rules if r["toPorts"][0]["ports"][0]["port"] != "3100"]
        self.assertEqual(len(others), 1)
        self.assertTrue(check.may_select(others[0]["fromEndpoints"][0], LOKI, "monitoring"))

    def test_no_second_policy_in_the_repository_selects_the_store(self):
        for f in sorted((ROOT / "kubernetes").rglob("*.yaml")):
            text = f.read_text(encoding="utf-8")
            if f == POLICY or "NetworkPolicy" not in text or "{{" in text:
                continue
            for d in docs(f):
                cluster = d.get("kind") == "CiliumClusterwideNetworkPolicy"
                if d.get("kind") not in ("NetworkPolicy", "CiliumNetworkPolicy") and not cluster:
                    continue
                if not cluster and d["metadata"].get("namespace") != "monitoring":
                    continue
                selector = d["spec"].get("podSelector" if d["kind"] == "NetworkPolicy" else "endpointSelector")
                self.assertFalse(d["spec"].get("ingress") and check.may_select(selector, LOKI, "monitoring"), f)


class TreeShape(unittest.TestCase):
    def setUp(self):
        self.objects = tree_objects()

    def test_kustomization_lists_every_manifest(self):
        k = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(sorted(k["resources"]), sorted(f.name for f in TREE.glob("*.yaml")
                                                        if f.name != "kustomization.yaml" and ".test." not in f.name))

    def test_the_rights_are_the_calls_the_check_makes_and_no_more(self):
        given = [*self.objects.values(), *docs(GATEWAY / "rbac.yaml")]
        rights = [(verb, group, d["metadata"].get("namespace", ""), resource, name) for d in given for r in d.get("rules") or []
                  for verb in r["verbs"] for group in r["apiGroups"] for resource in r["resources"]
                  for name in r.get("resourceNames", [""])]
        world = World(CLOSED)
        self.addCleanup(world.server.server_close)
        self.addCleanup(world.server.shutdown)
        self.assertTrue(check.Check(PlainKube(world.url), check.Store(world.url, world.grpc),
                                    check.Door(world.url + "/door", str(CA)), check.Metrics(), CLOSED, gateway(), "me",
                                    ("strive-ailab", "failure-source"), emit=world.emit).round())
        self.assertEqual(sorted(rights), sorted({asked(*call) for call in world.calls}))
        for d in given:
            if d["kind"] in ("RoleBinding", "ClusterRoleBinding"):
                self.assertEqual(d["subjects"], [{"kind": "ServiceAccount", "name": "log-store-check", "namespace": "log-store-check"}])

    def test_the_reviewed_copy_of_the_gateway_is_what_flux_applies(self):
        self.assertEqual(json.loads(GATEWAY_COPY.read_text(encoding="utf-8")), gateway(),
                         "run: python3 scripts/tests/test_log_store_check.py --write")
        listed = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))["configMapGenerator"][0]["files"]
        self.assertLessEqual({COPY.name, GATEWAY_COPY.name}, set(listed))

    def test_the_check_comes_after_the_policy(self):
        flux = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/log-store-check.yaml").read_text(encoding="utf-8"))
        self.assertEqual(flux["spec"]["dependsOn"], [{"name": "infrastructure"}])
        layer = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/infrastructure.yaml").read_text(encoding="utf-8"))["spec"]
        self.assertTrue(layer["wait"])
        self.assertTrue(POLICY.is_relative_to(ROOT / layer["path"]))

    def test_the_attestation_is_not_in_git(self):
        cm = self.objects[("ConfigMap", "strive-ailab", "failure-source")]
        self.assertNotIn("data", cm)
        self.assertEqual(cm["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"], "IfNotPresent")

    def test_a_revert_leaves_the_attestation_and_takes_the_rest(self):
        # The Flux Kustomization prunes, so deleting it removes what it applied; only the object the reader mounts stays.
        flux = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/log-store-check.yaml").read_text(encoding="utf-8"))
        self.assertTrue(flux["spec"]["prune"])
        self.assertNotIn("deletionPolicy", flux["spec"])
        kept = {key for key, doc in self.objects.items()
                if (doc["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/prune") == "disabled"}
        self.assertEqual(kept, {("ConfigMap", "strive-ailab", "failure-source")})

    def test_the_pod_is_the_reader_the_policy_names_and_its_own_policy_lets_the_probes_out(self):
        pod = self.objects[("Deployment", "log-store-check", "log-store-check")]["spec"]["template"]
        rule = next(r for r in policy()["spec"]["ingress"] for e in r.get("fromEndpoints", [])
                    if e["matchLabels"]["k8s:io.kubernetes.pod.namespace"] == "log-store-check")
        labels = {check._bare(k): v for k, v in rule["fromEndpoints"][0]["matchLabels"].items()}
        self.assertEqual(labels.pop("io.cilium.k8s.policy.serviceaccount"), pod["spec"]["serviceAccountName"])
        labels.pop("io.kubernetes.pod.namespace")
        self.assertLessEqual(labels.items(), pod["metadata"]["labels"].items())
        egress = self.objects[("NetworkPolicy", "log-store-check", "log-store-check-allow")]["spec"]["egress"]
        self.assertEqual([p["port"] for p in egress[0]["ports"]], [3100, 9095])
        self.assertEqual((egress[1]["to"][0]["podSelector"]["matchLabels"], egress[1]["ports"][0]["port"]),
                         ({"app.kubernetes.io/name": "loki-push-gateway"}, 8443))

    def test_a_round_fits_its_interval_and_misses_fit_the_attestation(self):
        pod = self.objects[("Deployment", "log-store-check", "log-store-check")]["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
        self.assertLess(int(env["COLLECTOR_WAIT_SECONDS"]) + 60, int(env["INTERVAL_SECONDS"]))
        self.assertGreaterEqual(1800 // int(env["INTERVAL_SECONDS"]), 5)


CLOSED = {"endpointSelector": policy()["spec"]["endpointSelector"],
          "ingress": [r for r in policy()["spec"]["ingress"] if "fromEntities" not in r]}
CA = ROOT / "ansible/roles/openbao_agent/files/ailab-root-ca.crt"  # any certificate: the fake door speaks plain HTTP


class World:
    """A cluster with one store in it: the API server and Loki on one port, a gRPC port that may listen."""

    def __init__(self, spec):
        self.spec, self.others, self.cluster, self.netpols = copy.deepcopy(spec), [], [], []
        self.conditions, self.generation = [{"type": "Valid", "status": "True"}], 7
        self.push_status, self.ready, self.collector, self.lines = 403, 200, True, []
        self.door = {"none": 401, "wrong": 401, "read": 404}
        reviewed, self.calls = gateway(), []
        self.pods = {"containers": [{"name": n, "image": i} for n, i in reviewed["images"].items()],
                     "volumes": [{"name": v, "configMap": {"name": "loki-push-gateway-" + v.split("-")[0]}}
                                 for v in reviewed["configmaps"]] + [{"name": "tmp", "emptyDir": {}}]}
        self.configmaps = {"loki-push-gateway-" + v.split("-")[0]: {"data": d} for v, d in reviewed["configmaps"].items()}
        self.rollout = {"metadata": {"generation": 3}, "spec": {"replicas": 2},
                        "status": {"observedGeneration": 3, "replicas": 2, "updatedReplicas": 2, "availableReplicas": 2}}
        self.old_door, self.count_status, self.counted = [], 200, []
        self.api_status, self.closed_at, self.patches, self.keeps = 200, None, [], True
        self.pod = {"metadata": {"labels": dict(LOKI)}, "spec": {}}
        world = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                item = lambda name, spec: {"metadata": {"name": name}, "spec": spec}  # noqa: E731
                live = {**item("loki", world.spec), "status": {"conditions": world.conditions}}
                live["metadata"]["generation"] = world.generation
                if url.path.startswith("/door/"):
                    return self.answer(world.door["read"], {})
                if url.path == "/ready":
                    return self.answer(world.ready, "ready")
                if url.path == "/loki/api/v1/query_range":
                    word = re.search(r'\|= "(\w+)"', urllib.parse.parse_qs(url.query)["query"][0])
                    hits = [(s, l) for s, l in world.lines if not word or word[1] in l]
                    return self.answer(200, {"status": "success", "data": {
                        "result": [{"stream": s, "values": [["1", l]]} for s, l in hits]}})
                if url.path == "/loki/api/v1/query":
                    world.counted.append(urllib.parse.parse_qs(url.query))
                    return self.answer(world.count_status, {"status": "success", "data": {
                        "resultType": "vector", "result": world.old_door}})
                world.calls.append((self.command, url.path))
                if world.api_status != 200:
                    return self.answer(world.api_status, {})
                if url.path.endswith("/ciliumnetworkpolicies/loki"):
                    return self.answer(200, live) if world.spec else self.answer(404, {})
                if url.path.endswith("/ciliumnetworkpolicies"):
                    return self.answer(200, {"items": [live] + [item(*o) for o in world.others]})
                if url.path.endswith("/ciliumclusterwidenetworkpolicies"):
                    return self.answer(200, {"items": [item(*o) for o in world.cluster]})
                if url.path.endswith("/networkpolicies"):
                    return self.answer(200, {"items": [item(*o) for o in world.netpols]})
                if url.path.endswith("/pods/loki-0"):
                    return self.answer(200, world.pod)
                if url.path.endswith("/deployments/loki-push-gateway"):
                    doc = copy.deepcopy(world.rollout)
                    doc["spec"]["template"] = {"spec": world.pods}
                    return self.answer(200, doc)
                if url.path.startswith("/api/v1/namespaces/loki-push/configmaps/"):
                    found = world.configmaps.get(url.path.rsplit("/", 1)[1])
                    return self.answer(200 if found else 403, found or {})
                self.answer(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.startswith("/door/"):
                    return self.answer(world.door["wrong" if "Authorization" in self.headers else "none"], {})
                if self.path == PUSH and world.push_status == 204:
                    (stream,) = body["streams"]
                    world.lines.append((stream["stream"], stream["values"][0][1]))
                self.answer(world.push_status, {})

            def do_PATCH(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                world.calls.append((self.command, self.path))
                world.patches.append((self.path, self.headers["Content-Type"], body))
                if world.keeps:
                    world.closed_at = body["data"]["closed_at"]
                self.answer(200, {"data": {"closed_at": world.closed_at}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%s" % self.server.server_port
        with socket.socket() as s:  # a port nobody listens on
            s.bind(("127.0.0.1", 0))
            self.grpc = "127.0.0.1:%s" % s.getsockname()[1]

    def emit(self, record):
        if self.collector and "word" in record:
            self.lines.append(({"namespace": "log-store-check", "pod": "me"}, json.dumps(record)))


class PlainKube(check.Kube):
    """check.Kube without TLS and a token file."""

    def call(self, method, path, body=None):
        status, raw = check.http_call(method, self.host + path, json.dumps(body).encode() if body else None,
                                      {"Content-Type": "application/merge-patch+json"} if body else {})
        if status != 200:
            raise check.CheckError("HTTP %s" % status)
        return json.loads(raw)


BEGAN = 1_798_333_380.0  # 2026-12-27T01:03:00Z


class Round(unittest.TestCase):
    def start(self, reviewed=CLOSED, live=None):
        self.world = World(reviewed if live is None else live)
        self.addCleanup(self.world.server.server_close)
        self.addCleanup(self.world.server.shutdown)
        self.metrics, self.now = check.Metrics(), BEGAN
        self.check = check.Check(PlainKube(self.world.url), check.Store(self.world.url, self.world.grpc),
                                 check.Door(self.world.url + "/door", str(CA)), self.metrics,
                                 reviewed, gateway(), "me", ("strive-ailab", "failure-source"), wait=20,
                                 clock=lambda: self.now, sleep=self.sleep, emit=self.world.emit)
        return self.world

    def sleep(self, seconds):
        self.now += seconds

    def refused(self, *failed, accepted=False):
        """The round fails on exactly these steps and writes no time."""
        self.assertFalse(self.check.round())
        self.assertEqual({s for s in (*check.STEPS, "attest") if self.metrics.get("step_ok", step=s) == 0}, set(failed))
        self.assertEqual(self.metrics.get("foreign_write_accepted"), float(accepted))
        self.assertIsNone(self.metrics.get("last_success_timestamp_seconds"))
        self.assertIsNone(self.metrics.get("attested_timestamp_seconds"))
        if "attest" not in failed:
            self.assertEqual(self.world.patches, [])

    def test_a_closed_store_is_attested_with_the_time_the_round_began(self):
        world = self.start()
        self.assertTrue(self.check.round())
        self.assertEqual(world.patches, [("/api/v1/namespaces/strive-ailab/configmaps/failure-source",
                                          "application/merge-patch+json", {"data": {"closed_at": "2026-12-27T01:03:00Z"}})])
        self.assertEqual(self.metrics.get("last_success_timestamp_seconds"), BEGAN)
        self.assertEqual(self.metrics.get("outside_writers"), 0)

    def test_a_policy_that_admits_writers_from_outside_passes_but_is_not_attested(self):
        interim = copy.deepcopy(CLOSED)
        interim["ingress"].append({"fromEntities": ["world"], "toPorts": [{
            "ports": [{"port": "3100", "protocol": "TCP"}], "rules": {"http": [{"method": "POST", "path": PUSH}]}}]})
        world = self.start(interim)
        self.assertTrue(self.check.round())
        self.assertEqual(world.patches, [])
        self.assertEqual(self.metrics.get("outside_writers"), 1)
        self.assertEqual(self.metrics.get("last_success_timestamp_seconds"), BEGAN)

    def test_an_accepted_push_is_found_and_not_attested(self):
        self.start().push_status = 204
        self.refused("foreign_write", "collector", accepted=True)

    def test_only_403_is_a_refusal(self):
        for status in (400, 401, 404, 429, 500, 503):
            with self.subTest(status):
                self.start().push_status = status
                self.refused("foreign_write")

    def test_a_2xx_that_is_not_204_is_doubt_not_an_accepted_push(self):
        # Loki answers 260 while ingestion is blocked: the line is not stored, so this is no finding.
        for status in (200, 202, 260):
            with self.subTest(status):
                world = self.start()
                world.push_status = status
                self.refused("foreign_write", accepted=False)
                self.assertEqual([line for _, line in world.lines if line.startswith("pushed ")], [])

    def test_a_2xx_push_whose_line_is_stored_anyway_is_found_by_the_collector_step(self):
        world = self.start()
        world.push_status = 260
        real = self.check.store.push

        def push(body):
            (stream,) = json.loads(body)["streams"]
            world.lines.append((stream["stream"], stream["values"][0][1]))
            return real(body)
        self.check.store.push = push
        self.refused("foreign_write", "collector", accepted=True)

    def test_no_answer_to_the_push_is_not_a_refusal(self):
        self.start()
        self.check.store.push = lambda *a: check.http_call("POST", "http://127.0.0.1:1/x", b"{}")
        self.refused("foreign_write")

    def test_the_outside_way_has_to_refuse_and_to_say_so(self):
        for case, status, accepted in (("none", 204, True), ("wrong", 200, True), ("none", 502, False),
                                       ("wrong", 403, False), ("read", 200, False), ("read", 401, False)):
            with self.subTest(case=case, status=status):
                self.start().door[case] = status
                self.refused("outside_door", accepted=accepted)

    def test_an_outside_way_that_does_not_answer(self):
        self.start()
        self.check.door.url = "https://127.0.0.1:1"
        self.refused("outside_door")

    def test_every_change_of_the_gateways_configuration_stops_it(self):
        def image(world):
            world.pods["containers"][0]["image"] = "caddy:other"

        def another_container(world):
            world.pods["containers"].append({"name": "x", "image": "y"})

        def first_container(world):
            world.pods["initContainers"] = [{"name": "x", "image": "y"}]

        def text(world):
            world.configmaps["loki-push-gateway-alloy"]["data"]["config.alloy"] += "\n"

        def another_file(world):
            world.configmaps["loki-push-gateway-caddy"]["data"]["more"] = ""

        def bytes_beside_it(world):
            world.configmaps["loki-push-gateway-caddy"]["binaryData"] = {"more": ""}

        def another_configmap(world):
            world.pods["volumes"][0]["configMap"]["name"] = "other"

        def no_configmap(world):
            world.pods["volumes"].pop(0)

        def one_more_configmap(world):
            world.pods["volumes"].append({"name": "x", "configMap": {"name": "loki-push-gateway-caddy"}})

        for change in (image, another_container, first_container, text, another_file, bytes_beside_it, another_configmap,
                       no_configmap, one_more_configmap):
            with self.subTest(change.__name__):
                change(self.start())
                self.refused("outside_door")

    def test_a_rollout_that_has_not_finished_stops_it(self):
        # The template is the reviewed one in every case: what the replicas in service run is not known yet.
        def status(**changed):
            return lambda world: world.rollout["status"].update(changed)

        def no_status(world):
            world.rollout.pop("status")

        def no_replicas(world):
            world.rollout["spec"]["replicas"] = 0
            world.rollout["status"].update(replicas=0, updatedReplicas=0, availableReplicas=0)

        for name, change in (("a newer generation not seen yet", status(observedGeneration=2)),
                             ("an old replica still running", status(replicas=3)),
                             ("one replica not made from the template", status(updatedReplicas=1)),
                             ("a new replica not available", status(availableReplicas=1)),
                             ("no status", no_status), ("no replica at all", no_replicas)):
            with self.subTest(name):
                change(self.start())
                self.refused("outside_door")
        self.start()
        self.assertTrue(self.check.round())  # and the rollout as the fake has it at first is a finished one

    def test_an_accepted_push_is_reported_when_the_configuration_changed_too(self):
        world = self.start()
        world.door["none"] = 204
        world.pods["containers"][0]["image"] = "caddy:other"
        self.refused("outside_door", accepted=True)

    def test_the_lines_of_the_old_way_are_counted_and_decide_nothing(self):
        world = self.start()
        self.assertTrue(self.check.round())
        self.assertEqual(self.metrics.get("old_door_lines"), 0)
        (asked_for,) = world.counted
        self.assertEqual((asked_for["query"], asked_for["time"]), ([check.OLD_DOOR], [str(int(self.now * 1e9))]))
        world.old_door = [{"metric": {}, "value": [1, "42"]}]
        self.assertTrue(self.check.round())
        self.assertEqual(self.metrics.get("old_door_lines"), 42)

    def test_a_count_that_fails_is_no_number_and_not_0(self):
        world = self.start()
        self.assertTrue(self.check.round())
        world.count_status = 500
        self.assertTrue(self.check.round())
        self.assertIsNone(self.metrics.get("old_door_lines"))
        self.assertNotIn("log_store_check_old_door_lines 0", self.metrics.render())

    def test_a_store_that_is_down_is_not_a_closed_store(self):
        self.start().ready = 503
        self.refused("read")

    def test_an_open_grpc_port(self):
        world = self.start()
        with socket.create_server(("127.0.0.1", 0)) as listener:
            self.check.store.grpc = "127.0.0.1:%s" % listener.getsockname()[1]
            self.refused("grpc")
        self.assertEqual(world.patches, [])

    def test_a_grpc_name_that_does_not_resolve_is_not_a_refusal(self):
        self.start()
        self.check.store.grpc = "loki.invalid:9095"
        self.refused("grpc")

    def test_a_collector_that_does_not_deliver(self):
        self.start().collector = False
        self.refused("collector")
        self.assertGreater(self.now, BEGAN + 19)  # it did wait

    def test_the_word_under_another_pods_name_does_not_count(self):
        world = self.start()
        self.check.emit = lambda r: world.lines.append(({"pod": "other"}, json.dumps(r)))
        self.refused("collector")

    def test_every_change_of_the_policy_stops_it(self):
        def wider(spec):
            spec["ingress"][0]["fromEndpoints"][0]["matchLabels"].pop("app.kubernetes.io/instance")

        def extra(spec):
            spec["ingress"].append({"fromEntities": ["cluster"]})

        def path(spec):
            spec["ingress"][1]["toPorts"][0]["rules"]["http"].append({"method": "POST", "path": PUSH})

        for change in (wider, extra, path, dict.clear):
            with self.subTest(change.__name__):
                live = copy.deepcopy(CLOSED)
                change(live)
                self.start(CLOSED, live)
                self.refused("policy")

    def test_a_policy_cilium_does_not_call_valid(self):
        for conditions in ([{"type": "Valid", "status": "False"}], [{"type": "Valid", "status": "Unknown"}], [], None,
                           [{"type": "Other", "status": "True"}]):
            with self.subTest(conditions):
                self.start().conditions = conditions
                self.refused("policy")

    def test_a_condition_about_an_earlier_generation_does_not_count(self):
        for seen in (6, 0):
            with self.subTest(seen):
                self.start().conditions = [{"type": "Valid", "status": "True", "observedGeneration": seen}]
                self.refused("policy")

    def test_a_condition_about_this_generation_or_about_none(self):
        for more in ({"observedGeneration": 7}, {}):
            with self.subTest(more):
                self.start().conditions = [{"type": "Valid", "status": "True", **more}]
                self.assertTrue(self.check.round())
                self.assertEqual(self.metrics.get("step_ok", step="policy"), 1)

    def test_a_policy_that_does_not_select_the_pod_or_cannot(self):
        self.start().pod["metadata"]["labels"]["app.kubernetes.io/instance"] = "other"
        self.refused("policy")
        self.start().pod["spec"]["hostNetwork"] = True
        self.refused("policy")

    def test_another_policy_that_adds_a_way_in(self):
        everything = ("wide", {"endpointSelector": {}, "ingress": [{"fromEntities": ["all"]}]})
        for where, item in (("others", everything), ("cluster", everything),
                            ("netpols", ("wide", {"podSelector": {}, "ingress": [{}]})),
                            ("cluster", ("doubt", {"endpointSelector": {"matchLabels": {
                                "k8s:io.cilium.k8s.namespace.labels.team": "x"}}, "ingress": [{"fromEntities": ["all"]}]}))):
            with self.subTest(where=where, name=item[0]):
                getattr(self.start(), where).append(item)
                self.refused("policy")

    def test_other_policies_that_add_nothing(self):
        world = self.start()
        world.others = [("grafana", {"endpointSelector": {"matchLabels": {"app": "g"}}, "ingress": [{}]})]
        world.cluster = [("out", {"endpointSelector": {}, "egress": [{}]}), ("nodes", {"nodeSelector": {}, "ingress": [{}]})]
        world.netpols = [("deny", {"podSelector": {}, "policyTypes": ["Ingress"]})]
        self.assertTrue(self.check.round())

    def test_an_api_server_that_refuses_or_forgets(self):
        self.start().api_status = 403
        self.refused("policy", "outside_door")
        self.start().keeps = False
        self.refused("attest")

    def test_a_failure_after_a_good_round_leaves_the_last_time_alone(self):
        world = self.start()
        self.assertTrue(self.check.round())
        self.now += 300
        world.push_status = 204
        self.assertFalse(self.check.round())
        self.assertEqual((len(world.patches), world.closed_at), (1, "2026-12-27T01:03:00Z"))
        self.assertEqual(self.metrics.get("last_success_timestamp_seconds"), BEGAN)


class Process(unittest.TestCase):
    def test_metrics_and_health(self):
        metrics = check.Metrics()
        metrics.set("step_ok", 1, step="policy")
        for started, expected in ((0, 503), (4e9, 200)):
            server = ThreadingHTTPServer(("127.0.0.1", 0), check.handler(metrics, started, 900))
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = "http://127.0.0.1:%s" % server.server_port
            self.assertEqual(check.http_call("GET", url + "/healthz")[0], expected)
        self.assertIn(b'log_store_check_step_ok{step="policy"} 1.0\n', check.http_call("GET", url + "/metrics")[1])

    def test_the_rules_read_metrics_the_check_writes(self):
        used = set(re.findall(r"log_store_check_(\w+)", (TREE / "log-store-check-rules.yaml").read_text(encoding="utf-8")))
        self.assertLessEqual(used, set(check.HELP))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        for path, content in ((COPY, policy()["spec"]), (GATEWAY_COPY, gateway())):
            path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
            print("wrote", path.relative_to(ROOT))
    else:
        unittest.main()
