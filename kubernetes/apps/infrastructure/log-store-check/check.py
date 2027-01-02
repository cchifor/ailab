"""log-store-check: is the reviewed policy of the log store in force, and is a push from another pod refused?

Every INTERVAL_SECONDS one round runs these steps. Each one is a metric, and all run even if one fails, so that
one round tells the whole story:

  policy         the policy the API server holds is the reviewed one (expected-policy.json), it selects the Loki pod, and
                 no other policy adds a rule for that pod. It carries Cilium's condition Valid = True, and where that
                 condition names a generation, it is the policy's present one. The condition is NOT the evidence that
                 the policy is in force; read, foreign_write and collector are, on the path real requests take.
  read           /ready answers 200 and a query succeeds. Without this, a store that is simply down would look
                 like one that refuses writes.
  foreign_write  a push from this pod, which is not the collector, gets exactly HTTP 403. That is the answer of
                 the policy's proxy. A timeout or a 5xx is NOT a refusal and fails the step. Only 204, Loki's answer
                 to a push it took, counts as an accepted push; another 2xx (260: ingestion blocked) is doubt.
  grpc           fails when Loki's second port takes a connection from this pod. No answer passes, so the evidence for
                 that port is the step `policy`; this one is an extra look.
  collector      a random word printed by this pod arrives in the store under this pod's own name within
                 COLLECTOR_WAIT_SECONDS: the collector's path end to end, as the collector takes it. The line pushed
                 in foreign_write must not be there.
  outside_door   the gateway for the journals of the reviewer machines (../loki-push-gateway) refuses a push without a
                 credential and one with a wrong credential (401 each) and does not serve reading (404); and what it runs
                 with, the images of its pod and the data of its two ConfigMaps, is the reviewed one (expected-gateway.json),
                 and its rollout is finished, so that every replica in service runs it.
  attest         only when every step above passed: write the time at which the round BEGAN into the attestation.

WHAT THE ATTESTATION SAYS: at that time the reviewed policy was seen in force, and a push from a pod it does not name
was refused. Nothing more. Any failed step, any exception, a pod that does not run, all end in the same thing: no new
time, and the last one expires 30 minutes after it was written. Nothing here writes any other value.

NO ATTESTATION IS NOT A FAILURE. While the reviewed policy has its interim rule for the reviewer machines (loki-lan), a
round can pass every step, and it does not attest. It then sets outside_writers to 1 and leaves the attestation alone.

THE MOVE TO THE GATEWAY: every round also counts the lines of the last 10 minutes, by their own time, that carry a host
and not the label only the gateway sets (old_door_lines). It is a number for the person who decides about removing
loki-lan, not a step; when it cannot be counted, it is absent and not 0.

Standard library only (stock python image).
"""
import base64
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
HERE = os.path.dirname(os.path.abspath(__file__))
PUSH = "/loki/api/v1/push"
STORE_NAMESPACE, STORE_POLICY, STORE_POD = "monitoring", "loki", "loki-0"
GATEWAY = "loki-push-gateway"
OLD_DOOR = 'sum(count_over_time({host=~".+", via!="%s"}[10m]))' % GATEWAY  # `via`: loki-push-gateway/config.alloy
STEPS = ("policy", "read", "foreign_write", "grpc", "outside_door", "collector")
PREFIX = "log_store_check_"

log = logging.getLogger("log-store-check")


class CheckError(Exception):
    """A step did not hold. The message goes to the log; it never carries a token."""


class Accepted(CheckError):
    """A line was taken that had to be refused."""


# --- http ------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def http_call(method, url, body=None, headers=None, context=None, timeout=10):
    """(status, body bytes). Any HTTP status is an answer; no answer at all raises CheckError."""
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": "log-store-check/1.0", **(headers or {})})
    handlers = [urllib.request.ProxyHandler({}), _NoRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()
    except (urllib.error.URLError, HTTPException, OSError) as e:
        raise CheckError("%s %s: no answer (%s)" % (method, url.split("?")[0], type(e).__name__)) from e


class Kube:
    """The few API calls this pod's service account may make."""

    def __init__(self, host=None, sa_dir=SA_DIR):
        self.host = host or "https://%s:%s" % (os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc"),
                                               os.environ.get("KUBERNETES_SERVICE_PORT", "443"))
        self.sa_dir = sa_dir

    def call(self, method, path, body=None):
        ctx = ssl.create_default_context(cafile=os.path.join(self.sa_dir, "ca.crt"))
        with open(os.path.join(self.sa_dir, "token")) as f:  # re-read per call: the kubelet rotates it
            headers = {"Authorization": "Bearer " + f.read().strip(), "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/merge-patch+json"
        status, raw = http_call(method, self.host + path, json.dumps(body).encode() if body is not None else None,
                                headers, ctx, 15)
        if status != 200:
            raise CheckError("%s %s: HTTP %s" % (method, path, status))
        return json.loads(raw)


# --- policy ----------------------------------------------------------------------------------
def _bare(key):
    """Cilium label keys may carry their source: `k8s:app`, `any:app` and `app` are the same label here."""
    return key.split(":", 1)[1] if key.split(":", 1)[0] in ("k8s", "any") else key


def may_select(selector, labels, namespace):
    """Could this selector pick the pod? Unknown Cilium labels count as a match, so doubt means yes."""
    known = dict(labels)
    known["io.kubernetes.pod.namespace"] = namespace
    selector = selector or {}
    for key, value in (selector.get("matchLabels") or {}).items():
        key = _bare(key)
        if key.startswith("io.cilium.") and key not in known:
            continue
        if known.get(key) != value:
            return False
    for e in selector.get("matchExpressions") or []:
        key, op, values = _bare(e["key"]), e["operator"], e.get("values") or []
        if key.startswith("io.cilium.") and key not in known:
            continue
        if (op == "In" and known.get(key) not in values) or (op == "Exists" and key not in known) \
                or (op == "NotIn" and known.get(key) in values) or (op == "DoesNotExist" and key in known):
            return False
    return True


def admits_push(rule):
    """Does this ingress rule let its peers push? A rule without HTTP rules admits every request on its ports."""
    ports = rule.get("toPorts")
    if not ports:
        return True
    for entry in ports:
        if not any(str(p.get("port")) in ("3100", "0", "http-metrics") for p in entry.get("ports") or [{"port": "0"}]):
            continue
        http = (entry.get("rules") or {}).get("http")
        if not http:
            return True
        for h in http:
            if re.fullmatch(h.get("method") or ".*", "POST") and re.fullmatch(h.get("path") or ".*", PUSH):
                return True
    return False


def outside_writers(spec):
    """True while the policy lets anything push that is not a named set of pods."""
    return any(admits_push(r) and (not r.get("fromEndpoints") or r.get("fromEntities") or r.get("fromCIDR")
                                   or r.get("fromCIDRSet"))
               for r in spec.get("ingress") or [])


def check_policy(kube, expected):
    """The spec in force, once it is known to be the reviewed one and the only one."""
    base = "/apis/cilium.io/v2/namespaces/%s/ciliumnetworkpolicies" % STORE_NAMESPACE
    live = kube.call("GET", "%s/%s" % (base, STORE_POLICY))
    if live["metadata"].get("deletionTimestamp"):
        raise CheckError("the policy is being deleted")
    if live.get("specs"):
        raise CheckError("the policy carries a second spec list")
    if live.get("spec") != expected:
        raise CheckError("the policy in force is not the reviewed one")
    valid = [c for c in (live.get("status") or {}).get("conditions") or [] if c.get("type") == "Valid"]
    if [c.get("status") for c in valid] != ["True"]:
        raise CheckError("the policy does not carry Cilium's condition Valid = True")
    seen = valid[0].get("observedGeneration")  # not in every Cilium version; without it the condition says no more
    if seen is not None and seen != live["metadata"].get("generation"):
        raise CheckError("Cilium's condition Valid is about generation %s of the policy, not about the present one" % seen)
    pod = kube.call("GET", "/api/v1/namespaces/%s/pods/%s" % (STORE_NAMESPACE, STORE_POD))
    labels = pod["metadata"].get("labels") or {}
    if not may_select(expected["endpointSelector"], labels, STORE_NAMESPACE):
        raise CheckError("the policy does not select the store's pod")
    if pod["spec"].get("hostNetwork"):
        raise CheckError("the store's pod is not on the pod network")
    others = []
    for o in kube.call("GET", base)["items"]:
        if o["metadata"]["name"] != STORE_POLICY:
            others.append((o, "endpointSelector"))
    others += [(o, "endpointSelector") for o in
               kube.call("GET", "/apis/cilium.io/v2/ciliumclusterwidenetworkpolicies")["items"]]
    others += [(o, "podSelector") for o in
               kube.call("GET", "/apis/networking.k8s.io/v1/namespaces/%s/networkpolicies" % STORE_NAMESPACE)["items"]]
    for o, field in others:
        for spec in [s for s in [o.get("spec")] + (o.get("specs") or []) if s]:
            if field not in spec and "nodeSelector" in spec:
                continue  # a host policy selects nodes, never pods
            if spec.get("ingress") and may_select(spec.get(field), labels, STORE_NAMESPACE):
                raise CheckError("another policy adds a rule for the store's pod: %s" % o["metadata"]["name"])
    return expected


def check_gateway(kube, expected):
    """The images the gateway runs and the data of the ConfigMaps it mounts are the reviewed ones, in every replica."""
    deployment = kube.call("GET", "/apis/apps/v1/namespaces/loki-push/deployments/%s" % GATEWAY)
    # The template says what a new replica gets, not what the replicas in service run. During a rollout that has not
    # finished, the old ones still serve. So the rollout of this generation has to be done: every replica made from it
    # and available, and no other replica left.
    status, want = deployment.get("status") or {}, deployment["spec"].get("replicas", 1)
    if (not want or status.get("observedGeneration") != deployment["metadata"].get("generation")
            or [status.get(k, 0) for k in ("replicas", "updatedReplicas", "availableReplicas")] != [want] * 3):
        raise CheckError("the gateway's rollout is not finished: a replica may run another configuration")
    pod = deployment["spec"]["template"]["spec"]
    if {c["name"]: c["image"] for c in [*(pod.get("initContainers") or []), *pod["containers"]]} != expected["images"]:
        raise CheckError("the gateway's images are not the reviewed ones")
    mounted = {v["name"]: v["configMap"]["name"] for v in pod.get("volumes") or [] if v.get("configMap")}
    if set(mounted) != set(expected["configmaps"]):
        raise CheckError("the gateway does not mount the reviewed ConfigMaps")
    for volume, data in expected["configmaps"].items():
        live = kube.call("GET", "/api/v1/namespaces/loki-push/configmaps/%s" % mounted[volume])
        if live.get("data") != data or live.get("binaryData"):
            raise CheckError("the gateway's %s is not the reviewed one" % volume)


# --- the store -------------------------------------------------------------------------------
class Store:
    def __init__(self, url, grpc):
        self.url, self.grpc = url.rstrip("/"), grpc

    def query(self, logql, start, end):
        status, raw = http_call("GET", "%s/loki/api/v1/query_range?%s" % (self.url, urllib.parse.urlencode({
            "query": logql, "start": int(start * 1e9), "end": int(end * 1e9), "limit": 20})), timeout=20)
        if status != 200:
            raise CheckError("query: HTTP %s" % status)
        doc = json.loads(raw)
        if doc.get("status") != "success":
            raise CheckError("query: status %s" % doc.get("status"))
        return [(s["stream"], line) for s in doc["data"]["result"] for _, line in s["values"]]

    def count(self, logql, now):
        """The one number of an instant query; nothing found is 0."""
        status, raw = http_call("GET", "%s/loki/api/v1/query?%s" % (self.url, urllib.parse.urlencode({
            "query": logql, "time": int(now * 1e9)})), timeout=20)
        if status != 200:
            raise CheckError("count: HTTP %s" % status)
        doc = json.loads(raw)
        if doc.get("status") != "success" or doc["data"]["resultType"] != "vector":
            raise CheckError("count: not a number")
        return sum(float(s["value"][1]) for s in doc["data"]["result"])

    def check_read(self, now):
        status, _ = http_call("GET", self.url + "/ready")
        if status != 200:
            raise CheckError("/ready: HTTP %s" % status)
        self.query('{namespace="log-store-check"}', now - 60, now)

    def push(self, body):
        return http_call("POST", self.url + PUSH, body, {"Content-Type": "application/json"})[0]

    def check_grpc(self):
        """Raises when the port takes a connection. No answer and a closed port both pass (see the module docstring)."""
        host, port = self.grpc.rsplit(":", 1)
        address = socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)[0]  # a DNS failure is not a refusal
        try:
            with socket.create_connection(address[4][:2], timeout=5):
                raise CheckError("the gRPC port accepted a connection")
        except OSError:
            return


class Door:
    """The gateway, as a sender without the right credential meets it."""

    def __init__(self, url, ca_file):
        self.url, self.ca_file = url.rstrip("/"), ca_file

    def check(self, body):
        """Raises unless every request is refused as it should be; `Accepted` when a push was taken."""
        ctx = ssl.create_default_context(cafile=self.ca_file)  # per round: the CA file can be renewed
        wrong = base64.b64encode(("reviewer-1:" + secrets.token_hex(24)).encode()).decode()
        for what, headers in (("without a credential", {}), ("with a wrong credential", {"Authorization": "Basic " + wrong})):
            status, _ = http_call("POST", self.url + PUSH, body, {"Content-Type": "application/json", **headers}, ctx)
            if 200 <= status < 300:
                raise Accepted("the gateway took a push %s" % what)
            if status != 401:
                raise CheckError("a push %s got HTTP %s at the gateway, not 401" % (what, status))
        status, _ = http_call("GET", self.url + "/loki/api/v1/labels", context=ctx)
        if status != 404:
            raise CheckError("reading got HTTP %s at the gateway, not 404" % status)


# --- metrics ---------------------------------------------------------------------------------
HELP = {
    "last_round_timestamp_seconds": "End of the last round, passed or failed",
    "last_success_timestamp_seconds": "Start of the last round in which every step held",
    "attested_timestamp_seconds": "The last time written into the attestation by this pod",
    "step_ok": "1 when the step held in the last round",
    "foreign_write_accepted": "1 when a line was taken in the last round that had to be refused",
    "outside_writers": "1 while the reviewed policy admits writers from outside the cluster (then nothing is attested)",
    "old_door_lines": "Lines of the last 10 minutes with a host label that did not come through the gateway; absent when unknown",
}


class Metrics:
    def __init__(self):
        self._lock, self._values = threading.Lock(), {}

    def set(self, name, value, **labels):
        assert name in HELP
        with self._lock:
            self._values[(name, tuple(sorted(labels.items())))] = float(value)

    def clear(self, name, **labels):
        with self._lock:
            self._values.pop((name, tuple(sorted(labels.items()))), None)

    def get(self, name, **labels):
        with self._lock:
            return self._values.get((name, tuple(sorted(labels.items()))))

    def render(self):
        with self._lock:
            values = sorted(self._values.items())
        out = []
        for name, text in HELP.items():
            out += ["# HELP %s%s %s" % (PREFIX, name, text), "# TYPE %s%s gauge" % (PREFIX, name)]
            for (n, labels), v in values:
                if n == name:
                    lab = ",".join('%s="%s"' % kv for kv in labels)
                    out.append("%s%s%s %s" % (PREFIX, name, "{%s}" % lab if lab else "", repr(v)))
        return "\n".join(out) + "\n"


def pushed(word, now):
    """The body of a push that has to be refused; the collector step looks for its line in the store."""
    return json.dumps({"streams": [{"stream": {"namespace": "log-store-check", "pod": "pushed-by-the-check"},
                                    "values": [[str(int(now * 1e9)), "pushed " + word]]}]}).encode()


# --- the round -------------------------------------------------------------------------------
def emit(record):
    """One JSON line on stdout: the collector picks it up from the node's log file."""
    print(json.dumps(record), flush=True)


class Check:
    def __init__(self, kube, store, door, metrics, expected, gateway, pod_name, attestation, wait=120,
                 clock=time.time, sleep=time.sleep, emit=emit):
        self.kube, self.store, self.door, self.metrics = kube, store, door, metrics
        self.expected, self.gateway = expected, gateway
        self.pod_name, self.attestation, self.wait = pod_name, attestation, wait
        self.clock, self.sleep, self.emit = clock, sleep, emit

    def _foreign_write(self, word):
        status = self.store.push(pushed(word, self.clock()))
        # Only Loki's answer to a push it took counts as taken: 204. Another 2xx is not that: Loki answers 260 when
        # ingestion is blocked (block_ingestion_status_code). It fails the step as doubt, and the step `collector`
        # still finds the line if the store kept it after all.
        if status == 204:
            raise Accepted("a push from this pod got HTTP %s" % status)
        if status != 403:
            raise CheckError("a push from this pod got HTTP %s, not 403" % status)

    def _outside_door(self, word):
        self.door.check(pushed(word, self.clock()))  # first, so that an accepted push is reported in any case
        check_gateway(self.kube, self.gateway)

    def _count_old_door(self):
        try:
            self.metrics.set("old_door_lines", self.store.count(OLD_DOOR, self.clock()))
        except Exception as e:  # noqa: BLE001 - a number that is not known is absent, never 0, and fails no round
            self.metrics.clear("old_door_lines")
            log.warning("old_door_lines is not known: %s: %s", type(e).__name__, e)

    def _collector(self, word, began):
        deadline = self.clock() + self.wait
        while True:
            lines = self.store.query('{namespace="log-store-check"} |= "%s"' % word, began - 60, self.clock() + 60)
            if any(line.startswith("pushed ") or s.get("pod") == "pushed-by-the-check" for s, line in lines):
                raise Accepted("the line pushed by this pod is in the store")
            if any(s.get("pod") == self.pod_name for s, _ in lines):
                return
            if self.clock() >= deadline:
                raise CheckError("this pod's own line did not arrive within %ss" % self.wait)
            self.sleep(5)

    def _attest(self, began):
        namespace, name = self.attestation
        value = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(began))
        path = "/api/v1/namespaces/%s/configmaps/%s" % (namespace, name)
        after = self.kube.call("PATCH", path, {"data": {"closed_at": value}})
        if (after.get("data") or {}).get("closed_at") != value:
            raise CheckError("the attestation did not keep the time")
        return value

    def round(self):
        """True when every step held (and, if the store is closed, the attestation was renewed)."""
        began, word, self.accepted, failed = self.clock(), secrets.token_hex(12), False, []
        self.emit({"log_store_check": "word", "word": word})  # first: the collector needs a moment
        steps = {
            "policy": lambda: check_policy(self.kube, self.expected),
            "read": lambda: self.store.check_read(began),
            "foreign_write": lambda: self._foreign_write(word),
            "grpc": self.store.check_grpc,
            "outside_door": lambda: self._outside_door(word),
            "collector": lambda: self._collector(word, began),
        }
        for name in STEPS:
            if not self._run(name, steps[name]):
                failed.append(name)
        self._count_old_door()
        open_outside = outside_writers(self.expected)
        self.metrics.set("outside_writers", open_outside)
        self.metrics.set("foreign_write_accepted", self.accepted)
        attested = None
        if not failed and not open_outside:
            if self._run("attest", lambda: self._attest(began)):
                attested = began
                self.metrics.set("attested_timestamp_seconds", began)
            else:
                failed.append("attest")
        if not failed:
            self.metrics.set("last_success_timestamp_seconds", began)
        self.metrics.set("last_round_timestamp_seconds", self.clock())
        self.emit({"log_store_check": "round", "ok": not failed, "failed": failed,
                   "outside_writers": open_outside, "attested": attested is not None})
        return not failed

    def _run(self, name, step):
        try:
            step()
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the step did not hold and the loop goes on
            self.accepted = self.accepted or isinstance(e, Accepted)
            self.metrics.set("step_ok", 0, step=name)
            log.error("step=%s failed: %s: %s", name, type(e).__name__, e)
            return False
        self.metrics.set("step_ok", 1, step=name)
        return True


# --- process ---------------------------------------------------------------------------------
def handler(metrics, started, stale_after):
    class Handler(BaseHTTPRequestHandler):
        server_version = "log-store-check"

        def log_message(self, *a):
            pass

        def do_GET(self):
            path, code, body = self.path.split("?")[0], 404, "not found\n"
            if path == "/metrics":
                code, body = 200, metrics.render()
            elif path == "/healthz":
                alive = time.time() - (metrics.get("last_round_timestamp_seconds") or started) < stale_after
                code, body = (200, "ok\n") if alive else (503, "no round has ended lately\n")
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="[log-store-check] %(levelname)s %(message)s")
    env = os.environ
    interval = int(env.get("INTERVAL_SECONDS", "300"))
    with open(os.path.join(HERE, "expected-policy.json"), encoding="utf-8") as f:
        expected = json.load(f)
    with open(os.path.join(HERE, "expected-gateway.json"), encoding="utf-8") as f:
        gateway = json.load(f)
    metrics = Metrics()
    check = Check(Kube(), Store(env["LOKI_URL"], env["LOKI_GRPC"]), Door(env["DOOR_URL"], env["DOOR_CA_FILE"]),
                  metrics, expected, gateway, env["POD_NAME"],
                  (env["ATTESTATION_NAMESPACE"], env["ATTESTATION_CONFIGMAP"]),
                  wait=int(env.get("COLLECTOR_WAIT_SECONDS", "120")))
    server = ThreadingHTTPServer(("0.0.0.0", int(env.get("PORT", "8129"))),
                                 handler(metrics, time.time(), 3 * interval))
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    while True:
        t0 = time.time()
        check.round()
        time.sleep(max(5.0, interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
