#!/usr/bin/env python3
"""The gateway for the reviewer machines' journals (kubernetes/apps/infrastructure/loki-push-gateway).

Shape: the manifests, the vault side (security/openbao/loki-push-provision-job.yaml) and the sender's side
(ansible: journal_ship, pr_reviewer, group_vars/reviewers.yml) agree on names, paths and the port.

Runtime: the committed Caddyfile, reloader.sh, config.alloy and the shipper's rendered loki.write block, run with real
binaries against a real Loki. It needs `caddy`, `alloy`, `loki` and `openssl`; put the first three (the versions the
manifests pin) into a directory and name it. Without it the class is skipped, which is what CI does:

    LOKI_PUSH_GATEWAY_BIN=/path/to/bin python3 scripts/tests/test_loki_push_gateway.py
"""
import base64
import importlib.util
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
INFRA = ROOT / "kubernetes/apps/infrastructure"
TREE = INFRA / "loki-push-gateway"
JOB = INFRA / "security/openbao/loki-push-provision-job.yaml"
ANSIBLE = ROOT / "ansible"
HOSTS = ("reviewer-1", "reviewer-2")
NODES = ["192.168.2.41", "192.168.2.42", "192.168.2.43"]  # the control planes on Infra (kubernetes/infra/variables.tf)
NAME = "loki.lan.chifor.me"
PUSH = "/loki/api/v1/push"
# What the collector adds outside alloy.yaml's own text: loki.source.file and stage.cri.
FROM_THE_READER = ("filename", "stream")
# What the gateway decides itself: three labels it sets and the one it keeps.
ITS_OWN = ("host", "job", "unit", "via")


def load_check():
    spec = importlib.util.spec_from_file_location("log_store_check", INFRA / "log-store-check/check.py")
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    return check


def dropped_metadata():
    config = (TREE / "config.alloy").read_text(encoding="utf-8")
    return re.findall(r'"([^"]+)"', re.search(r"stage[.]structured_metadata_drop \{\s*values = \[([^\]]*)\]", config)[1])


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def one(path, kind, name=None):
    found = [d for d in docs(path) if d["kind"] == kind and name in (None, d["metadata"]["name"])]
    assert len(found) == 1, (path, kind, name)
    return found[0]


class Shape(unittest.TestCase):
    def setUp(self):
        self.pod = one(TREE / "deployment.yaml", "Deployment")["spec"]["template"]
        self.containers = {c["name"]: c for c in self.pod["spec"]["containers"]}
        self.vars = yaml.safe_load((ANSIBLE / "group_vars/reviewers.yml").read_text(encoding="utf-8"))
        self.ship = yaml.safe_load((ANSIBLE / "roles/journal_ship/defaults/main.yml").read_text(encoding="utf-8"))

    def test_the_node_ports_are_the_gateway_and_the_interim_one(self):
        ports = [(d["metadata"]["namespace"], d["metadata"]["name"], p["nodePort"])
                 for f in (ROOT / "kubernetes").rglob("*.yaml") if "nodePort:" in f.read_text(encoding="utf-8")
                 for d in docs(f) if d["kind"] == "Service" for p in d["spec"].get("ports", []) if "nodePort" in p]
        self.assertEqual([(ns, name) for ns, name, p in ports if p == 30310], [("monitoring", "loki-lan")])
        self.assertEqual([(ns, name) for ns, name, p in ports if p == 30311], [("loki-push", "loki-push-lan")])

    def test_the_gateway_is_a_writer_the_policy_names(self):
        rules = one(INFRA / "monitoring/loki-networkpolicy.yaml", "CiliumNetworkPolicy")["spec"]["ingress"]
        writers = [r["fromEndpoints"][0]["matchLabels"] for r in rules if "fromEndpoints" in r for e in r["toPorts"]
                   for h in e.get("rules", {}).get("http", []) if h["method"] == "POST"]
        self.assertEqual([w["k8s:io.kubernetes.pod.namespace"] for w in writers], ["monitoring", "loki-push"])
        gateway = writers[1]
        self.assertEqual(gateway["k8s:io.cilium.k8s.policy.serviceaccount"], self.pod["spec"]["serviceAccountName"])
        self.assertEqual(gateway["app.kubernetes.io/name"], self.pod["metadata"]["labels"]["app.kubernetes.io/name"])

    def test_the_door_serves_one_request_and_only_to_a_name_it_knows(self):
        caddy = re.sub(r"(?m)^\s*#.*$", "", (TREE / "Caddyfile").read_text(encoding="utf-8"))
        self.assertEqual(caddy.count("reverse_proxy"), 1)
        push = caddy[caddy.index("handle @push {"):]
        self.assertLess(push.index("basic_auth"), push.index("reverse_proxy 127.0.0.1:3500"))
        self.assertIn("header_up X-Scope-OrgID {http.auth.user.id}", push)
        self.assertEqual(caddy.count("request>headers>Authorization delete"), 2)  # both logs

    def test_the_users_file_has_one_line_per_sender_and_no_password(self):
        eso = one(TREE / "secrets.yaml", "ExternalSecret")["spec"]
        self.assertEqual(eso["target"]["template"]["mergePolicy"], "Replace")
        lines = eso["target"]["template"]["data"]["users"].strip().splitlines()
        self.assertEqual(lines, ["%s {{ .%s | bcrypt }}" % (h, h.replace("-", "_")) for h in HOSTS])
        self.assertEqual({(d["secretKey"], d["remoteRef"]["key"], d["remoteRef"]["property"]) for d in eso["data"]},
                         {(h.replace("-", "_"), "loki-push/" + h, "password") for h in HOSTS})

    def test_the_vault_side_grants_each_reader_what_it_reads(self):
        script = one(JOB, "ConfigMap")["data"]["provision.sh"]
        self.assertIn('KV_PATHS="%s"' % " ".join("loki-push/" + h for h in HOSTS), script)
        store = one(TREE / "secrets.yaml", "SecretStore")
        kube = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        self.assertIn("ROLE=auth/kubernetes/role/%s\n" % kube["role"], script)
        self.assertIn("ESO_SA=%s\n" % kube["serviceAccountRef"]["name"], script)
        self.assertIn("ESO_NS=%s\n" % store["metadata"]["namespace"], script)
        # The guard accepts what the script writes, or it would refuse its own output on the second run.
        heredoc = re.search(r"bao policy write \"\$APP_POLICY\" - <<'EOF'\n(.*?)\nEOF\n", script, re.S)[1]
        self.assertEqual(re.search(r"APP_DESIRED='([^']*)'", script)[1], re.sub(r"\s", "", heredoc))
        self.assertEqual(re.findall(r'path "([^"]+)"', heredoc), ["af/data/loki-push/" + h for h in HOSTS])
        self.assertIn('path "af/data/loki-push/${host}" { capabilities = ["read"] }',
                      (INFRA / "security/openbao/devworker-provision-job.yaml").read_text(encoding="utf-8"))
        self.assertIn(JOB.name, yaml.safe_load((JOB.parent / "kustomization.yaml").read_text(encoding="utf-8"))["resources"])

    def test_the_sender_dials_the_door_by_a_name_the_certificate_has(self):
        url = urllib.parse.urlparse(self.ship["journal_ship_loki_url"])
        port = one(TREE / "deployment.yaml", "Service", "loki-push-lan")["spec"]["ports"][0]["nodePort"]
        self.assertEqual((url.scheme, url.hostname, url.port, url.path), ("https", NAME, port, PUSH))
        self.assertIn(NAME, one(TREE / "certificate.yaml", "Certificate")["spec"]["dnsNames"])
        self.assertEqual(self.ship["journal_ship_loki_hosts_entries"], ["%s %s" % (n, NAME) for n in NODES])

    def test_the_sender_reads_its_own_password_from_a_file_the_vault_agent_renders(self):
        entry, = self.vars["pr_reviewer_extra_secret_files"]
        self.assertEqual(entry["kv_prefix"], "loki-push")
        self.assertEqual(entry["dest"], self.ship["journal_ship_loki_password_file"])
        self.assertEqual((entry["field"], entry["owner"]), ("password", "alloy"))

    def test_the_images_are_the_ones_the_estate_already_runs(self):
        edge = (ROOT / "kubernetes/apps/relay-internal-tls/terminators.yaml").read_text(encoding="utf-8")
        self.assertIn(self.containers["caddy"]["image"], edge)
        self.assertEqual(self.containers["caddy"]["image"], self.containers["reloader"]["image"])

    def test_every_name_the_collector_sets_is_taken_out_of_the_metadata(self):
        collector = (INFRA / "monitoring/alloy.yaml").read_text(encoding="utf-8")
        names = set(re.findall(r'target_label\s*=\s*"([a-z]\w*)"', collector))
        for values in re.findall(r"stage[.]labels \{\s*values = \{([^}]*)\}", collector):
            names |= set(re.findall(r"(\w+)\s*=", values))
        self.assertLessEqual({"namespace", "pod", "container", "service", "app", "level", "node"}, names)
        self.assertEqual(sorted(names | {*FROM_THE_READER, *ITS_OWN}), sorted(dropped_metadata()))

    def test_the_labels_that_leave_the_gateway_are_its_own_and_the_check_knows_the_mark(self):
        config = (TREE / "config.alloy").read_text(encoding="utf-8")
        self.assertEqual(re.search(r'regex\s*= "([^"]+)"\s*action = "labelkeep"', config)[1].split("|"), list(ITS_OWN))
        mark, = re.findall(r'target_label = "via"\s*replacement\s*= "([^"]+)"', config)
        self.assertIn('via!="%s"' % mark, load_check().OLD_DOOR)
        self.assertNotIn("via", (ANSIBLE / "roles/journal_ship/templates/config.alloy.j2").read_text(encoding="utf-8").split())

    def test_the_gateway_comes_after_the_policy_that_admits_it(self):
        flux = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/loki-push-gateway.yaml").read_text(encoding="utf-8"))
        self.assertEqual(flux["spec"]["dependsOn"], [{"name": "infrastructure"}, {"name": "external-secrets"}])

    def test_a_host_is_moved_only_to_a_gateway_that_answers(self):
        tasks = yaml.safe_load((ANSIBLE / "roles/journal_ship/tasks/main.yml").read_text(encoding="utf-8"))
        names = [t["name"] for t in tasks]
        ask, = [t for t in tasks if "ansible.builtin.uri" in t]
        self.assertEqual((ask["ansible.builtin.uri"]["url"], ask["ansible.builtin.uri"]["method"], ask["ansible.builtin.uri"]["status_code"],
                          ask["ansible.builtin.uri"]["ca_path"]),
                         ("{{ journal_ship_loki_url }}", "POST", 401, "{{ journal_ship_loki_ca_file }}"))
        self.assertIn("journal_ship_loki_url not in journal_ship_now.stdout", ask["when"])
        # No other answer stops the play: it leaves the shipper as it is, and says so.
        self.assertIs(ask["ignore_errors"], True)
        render = tasks[names.index("Render the Alloy river config")]
        self.assertEqual(render["when"], ["journal_ship_enabled", "journal_ship_gateway is not failed", "journal_ship_password is not failed",
                                          "journal_ship_password_file is not failed"])
        say, = [t for t in tasks if "ansible.builtin.debug" in t]
        self.assertEqual(say["when"], ["journal_ship_enabled",
                                       "journal_ship_gateway is failed or journal_ship_password is failed or journal_ship_password_file is failed"])
        # The vault is asked after the gateway, for a host that would move, and for the document its agent will read.
        vault, = [t for t in tasks if "ansible.builtin.script" in t]
        self.assertEqual((vault["register"], vault["ignore_errors"]), ("journal_ship_password", True))
        self.assertEqual(vault["when"], [*ask["when"], "journal_ship_gateway is not failed"])
        self.assertTrue(vault["ansible.builtin.script"].endswith(" {{ journal_ship_loki_password_document | quote }} password"))
        self.assertEqual(self.ship["journal_ship_loki_password_document"], "af/data/loki-push/{{ inventory_hostname }}")
        # A readable field in the vault is not yet a file alloy can read: the agent renders it later in the play, and only on
        # a host whose reviewer role has the vault read on. So the file is looked for too, as the user alloy.
        look = tasks[names.index("Look for the log password file before the first switch")]
        argv = look["ansible.builtin.command"]["argv"]
        self.assertEqual((argv[:4], argv[-1]), (["runuser", "-u", "alloy", "--"], "{{ journal_ship_loki_password_file }}"))
        self.assertEqual((look["register"], look["ignore_errors"], look["failed_when"]),
                         ("journal_ship_password_file", True, "journal_ship_password_file.rc != 0"))
        self.assertEqual(look["when"], [*vault["when"], "journal_ship_password is not failed"])
        self.assertEqual([names.index(t["name"]) - names.index(ask["name"]) for t in (vault, look, say)], [1, 2, 3])
        if shutil.which("sh"):  # the test it runs: there, readable and not empty
            with tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "loki-password"
                for content, there in ((None, False), ("", False), ("x", True)):
                    if content is not None:
                        path.write_text(content)
                    done = subprocess.run(argv[4:-1] + [str(path)], capture_output=True)
                    self.assertEqual(done.returncode == 0, there, content)
        self.assertLess(names.index("Pin the log gateway's name to the node addresses (now, and in the cloud-init template for the next boot)"),
                        names.index(ask["name"]))
        self.assertLess(names.index(ask["name"]), names.index("Render the Alloy river config"))

    def test_alloy_takes_lines_from_localhost_only(self):
        config = (TREE / "config.alloy").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'listen_address = "([^"]+)"', config), ["127.0.0.1", "127.0.0.1"])


BIN = os.environ.get("LOKI_PUSH_GATEWAY_BIN")


@unittest.skipUnless(BIN, "LOKI_PUSH_GATEWAY_BIN is not set (see the module docstring)")
class Runtime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="loki-push-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.passwords = {h: secrets.token_hex(24) for h in HOSTS}
        for d in ("certs", "auth", "etc", "loki", "alloy"):
            (cls.tmp / d).mkdir()
        # A root and a leaf with the extensions cert-manager writes: Python verifies the chain strictly.
        certs = cls.tmp / "certs"
        (certs / "ext").write_text("subjectAltName=DNS:%s,DNS:localhost\nauthorityKeyIdentifier=keyid\n" % NAME)
        key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        for args in (["req", "-x509", *key, "-keyout", "ca.key", "-out", "ca.crt", "-days", "2", "-subj", "/CN=test-ca",
                      "-addext", "keyUsage=critical,keyCertSign"],
                     ["req", *key, "-keyout", "tls.key", "-out", "tls.csr", "-subj", "/CN=test"],
                     ["x509", "-req", "-in", "tls.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2",
                      "-extfile", "ext", "-out", "tls.crt"]):
            subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=certs)
        cls.write_users()
        # Free ports for everything: the machine may run a Caddy of its own, and its admin port must never be ours.
        socks = [socket.create_server(("127.0.0.1", 0)) for _ in range(7)]
        cls.admin, cls.door, cls.inner, cls.loki, cls.grpc, cls.metrics, cls.shipper = (s.getsockname()[1] for s in socks)
        for s in socks:
            s.close()
        (cls.tmp / "etc/Caddyfile").write_text(cls.local("Caddyfile", {
            "localhost:2019": "localhost:%d" % cls.admin, "\n:8443 {": "\n:%d {" % cls.door,
            "127.0.0.1:3500": "127.0.0.1:%d" % cls.inner}), encoding="utf-8")
        (cls.tmp / "etc/config.alloy").write_text(cls.local("config.alloy", {"= 3500": "= %d" % cls.inner}), encoding="utf-8")
        (cls.tmp / "etc/reloader.sh").write_text(cls.local("reloader.sh", {
            "localhost:2019": "localhost:%d" % cls.admin,
            "/etc/caddy/Caddyfile": "%s/etc/Caddyfile" % cls.tmp}), encoding="utf-8")
        (cls.tmp / "etc/loki.yaml").write_text(yaml.safe_dump({
            "auth_enabled": False, "server": {"http_listen_port": cls.loki, "grpc_listen_port": cls.grpc},
            "common": {"path_prefix": str(cls.tmp / "loki"), "replication_factor": 1,
                       "ring": {"kvstore": {"store": "inmemory"}, "instance_addr": "127.0.0.1"},
                       "storage": {"filesystem": {"chunks_directory": str(cls.tmp / "loki/c"),
                                                  "rules_directory": str(cls.tmp / "loki/r")}}},
            "schema_config": {"configs": [{"from": "2024-01-01", "store": "tsdb", "object_store": "filesystem",
                                           "schema": "v13", "index": {"prefix": "index_", "period": "24h"}}]},
            "limits_config": {"reject_old_samples": False}}), encoding="utf-8")
        env = dict(os.environ, HOME=str(cls.tmp), LOKI_PUSH_URL="http://127.0.0.1:%d%s" % (cls.loki, PUSH))
        cls.start("loki", "-config.file=%s/etc/loki.yaml" % cls.tmp, env=env)
        cls.start("alloy", "run", "--disable-reporting", "--server.http.listen-addr=127.0.0.1:%d" % cls.metrics,
                  "--storage.path=%s/alloy" % cls.tmp, "%s/etc/config.alloy" % cls.tmp, env=env)
        cls.start("caddy", "run", "--config", "%s/etc/Caddyfile" % cls.tmp, "--adapter", "caddyfile", env=env)
        cls.wait(lambda: urllib.request.urlopen("http://127.0.0.1:%d/ready" % cls.loki, timeout=2).status == 200)
        cls.wait(lambda: urllib.request.urlopen("http://127.0.0.1:%d/-/ready" % cls.metrics, timeout=2).status == 200)
        cls.wait(lambda: cls.call("GET", "/")[0] == 404)

    @classmethod
    def local(cls, name, changes):
        """A committed file with its ports and directories moved; each change has to hit exactly once."""
        text = (TREE / name).read_text(encoding="utf-8")
        for old, new in changes.items():
            assert text.count(old) == 1, (name, old)
            text = text.replace(old, new)
        return text.replace("/certs/", "%s/certs/" % cls.tmp).replace("/auth/", "%s/auth/" % cls.tmp)

    @classmethod
    def write_users(cls):
        lines = ["%s %s" % (h, subprocess.run([shutil.which("caddy", path=BIN), "hash-password", "--plaintext", p],
                                              check=True, capture_output=True, text=True).stdout.strip())
                 for h, p in cls.passwords.items()]
        (cls.tmp / "auth/users").write_text("\n".join(lines) + "\n", encoding="utf-8")

    @classmethod
    def start(cls, name, *args, env):
        out = open(cls.tmp / (name + ".log"), "w", encoding="utf-8")
        proc = subprocess.Popen([shutil.which(name, path=BIN), *args], stdout=out, stderr=out, env=env)
        cls.addClassCleanup(out.close)
        cls.addClassCleanup(proc.wait)
        cls.addClassCleanup(proc.terminate)
        return proc

    @staticmethod
    def wait(ready, seconds=90):
        end, last = time.time() + seconds, "answered otherwise"
        while True:
            try:
                if ready():
                    return
            except OSError as e:
                last = e
            if time.time() > end:
                raise AssertionError("not ready in %ss: %s" % (seconds, last))
            time.sleep(0.5)

    @classmethod
    def call(cls, method, path, body=None, user=None, password=None, headers=()):
        req = urllib.request.Request("https://localhost:%d%s" % (cls.door, path), data=body, method=method, headers=dict(headers))
        req.add_header("Content-Type", "application/json")
        if user:
            req.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode())
        ctx = ssl.create_default_context(cafile=str(cls.tmp / "certs/ca.crt"))
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    @staticmethod
    def line(text, at, metadata=None, **labels):
        value = [str(int(at * 1e9)), text, *([metadata] if metadata else [])]
        return json.dumps({"streams": [{"stream": labels, "values": [value]}]}).encode()

    def push(self, user, body, path=PUSH):
        return self.call("POST", path, body, user, self.passwords.get(user))[0]

    def streams(self, word):
        """The labels of every line with this word, without the ones Loki adds."""
        return [{k: v for k, v in s.items() if k not in ("service_name", "detected_level")} for s, _ in self.stored(word)]

    def stored(self, word, expect=True, pipeline="", wait=6):
        """Everything Loki holds with this word. A line that must be absent gets `wait` seconds to show up."""
        end = time.time() + (30 if expect else wait)
        while True:
            q = urllib.parse.urlencode({"query": '{job=~".+"} |= "%s" %s' % (word, pipeline), "start": int((time.time() - 86400) * 1e9)})
            with urllib.request.urlopen("http://127.0.0.1:%d/loki/api/v1/query_range?%s" % (self.loki, q), timeout=5) as r:
                found = [(s["stream"], v) for s in json.load(r)["data"]["result"] for v in s["values"]]
            if found or time.time() > end:
                return found
            time.sleep(0.5)

    def test_1_without_the_right_credential_nothing_gets_in(self):
        word = secrets.token_hex(8)
        body = self.line(word, time.time(), job="x")
        for user, password in ((None, None), ("reviewer-1", "wrong"), ("reviewer-1", self.passwords["reviewer-2"]),
                               ("nobody", self.passwords["reviewer-1"])):
            self.assertEqual(self.call("POST", PUSH, body, user, password)[0], 401)
        self.assertEqual(self.stored(word, expect=False), [])

    def test_2_a_credential_opens_the_push_and_nothing_else(self):
        for method, path in (("GET", "/loki/api/v1/query?query=x"), ("GET", "/loki/api/v1/labels"), ("GET", PUSH),
                             ("POST", "/loki/api/v1/delete"), ("POST", "/loki/api/v1/raw"), ("GET", "/ready"),
                             ("POST", PUSH + "/"), ("POST", "/api/v1/push"), ("POST", "/loki/api/v1/x/../raw")):
            for user in (None, "reviewer-1"):
                self.assertEqual(self.call(method, path, b"{}" if method == "POST" else None, user,
                                           self.passwords["reviewer-1"])[0], 404, (method, path))

    def test_3_the_line_keeps_its_time_and_its_unit_and_gets_the_name_of_the_credential(self):
        word, at = secrets.token_hex(8), time.time() - 7200
        body = self.line(word, at, host="reviewer-2", unit="reviewer.service", job="other", namespace="strive-ailab",
                         pod="p", container="c", service="airlock", level="error", app="a")
        status, _ = self.call("POST", PUSH, body, "reviewer-1", self.passwords["reviewer-1"],
                              {"X-Scope-OrgID": "reviewer-2"}.items())
        self.assertEqual(status, 204)
        (stream, (stamp, text)), = self.stored(word)
        stream = {k: v for k, v in stream.items() if k not in ("service_name", "detected_level")}  # Loki's own
        self.assertEqual(stream, {"host": "reviewer-1", "unit": "reviewer.service", "job": "host-journal", "via": "loki-push-gateway"})
        self.assertEqual((int(stamp), text), (int(at * 1e9), word))

    def test_3b_metadata_cannot_name_a_pod_or_another_host(self):
        word = secrets.token_hex(8)
        sent = {name: "x-" + name for name in dropped_metadata()}
        sent.update(namespace="strive-ailab", service="airlock", level="error", host="reviewer-2", trace="kept")
        body = self.line(word, time.time(), sent, unit="reviewer.service")
        self.assertEqual(self.call("POST", PUSH, body, "reviewer-1", self.passwords["reviewer-1"])[0], 204)
        (stream, _), = self.stored(word)
        stream = {k: v for k, v in stream.items() if k not in ("service_name", "detected_level")}  # Loki's own
        self.assertEqual(stream, {"host": "reviewer-1", "unit": "reviewer.service", "job": "host-journal",
                                  "via": "loki-push-gateway", "trace": "kept"})
        for pipeline in ('| namespace="strive-ailab"', '| service="airlock"', '| pod!=""', '| level="error"', '| host="reviewer-2"'):
            self.assertEqual(self.stored(word, expect=False, pipeline=pipeline, wait=0), [], pipeline)

    def test_3c_each_credential_has_its_own_name(self):
        word = secrets.token_hex(8)
        for host in HOSTS:
            self.assertEqual(self.push(host, self.line(word, time.time(), host="reviewer-1", unit=host)), 204)
        self.wait(lambda: len(self.stored(word)) == 2)
        self.assertEqual({s["unit"]: s["host"] for s in self.streams(word)}, {h: h for h in HOSTS})

    def test_3d_every_stream_of_a_body_gets_the_same_treatment(self):
        word, at = secrets.token_hex(8), str(int(time.time() * 1e9))
        body = json.dumps({"streams": [{"stream": labels, "values": [[at, word]]} for labels in (
            {"unit": "a.service"}, {"unit": "b.service", "host": "reviewer-1", "namespace": "strive-ailab"},
            {"unit": "c.service", "pod": "p", "service": "airlock"})]}).encode()
        self.assertEqual(self.push("reviewer-2", body), 204)
        self.wait(lambda: len(self.stored(word)) == 3)
        self.assertEqual(sorted(self.streams(word), key=lambda s: s["unit"]), [
            {"host": "reviewer-2", "unit": u, "job": "host-journal", "via": "loki-push-gateway"}
            for u in ("a.service", "b.service", "c.service")])

    def test_3e_a_label_named_like_one_the_gateway_sets_is_replaced(self):
        word = secrets.token_hex(8)
        body = self.line(word, time.time(), host="reviewer-1", job="other", via="other", unit="u", __tenant_id__="reviewer-1")
        self.assertEqual(self.push("reviewer-2", body), 204)
        self.assertEqual(self.streams(word), [{"host": "reviewer-2", "unit": "u", "job": "host-journal", "via": "loki-push-gateway"}])

    def test_3f_a_body_over_the_limit_is_refused_whole(self):
        word = secrets.token_hex(8)
        body = lambda name, size: json.dumps({"streams": [{"stream": {"unit": "u"}, "values": [  # noqa: E731
            [str(int(time.time() * 1e9)), "%s-%s %s" % (word, name, "x" * 1000)] for _ in range(size // 1040)]}]}).encode()
        self.assertEqual(self.push("reviewer-1", body("small", 1 << 20)), 204)
        try:
            self.assertEqual(self.push("reviewer-1", body("large", 9 << 20)), 413)
        except OSError:
            pass  # Caddy answers and closes while the rest is still being sent; its log has the answer
        self.wait(lambda: '"status":413' in (self.tmp / "caddy.log").read_text(encoding="utf-8"), 10)
        self.assertTrue(self.stored(word + "-small"))
        self.assertEqual(self.stored(word + "-large", expect=False), [])

    def test_3g_another_spelling_of_the_path(self):
        for path in ("/LOKI/API/V1/PUSH", "/loki/api/v1/Push", "/loki/api/v1/%50ush"):  # another path
            for user in (None, "reviewer-1"):
                self.assertEqual(self.push(user, self.line("x", time.time(), unit="u"), path), 404, path)
        for path in ("/loki/api/v1%2Fpush", "/loki/api/v1/%70ush"):  # the same path, so the same rules
            word = secrets.token_hex(8)
            body = self.line(word, time.time(), host="reviewer-2", unit="u", pod="p")
            self.assertEqual(self.push(None, body, path), 401, path)
            self.assertEqual(self.push("reviewer-1", body, path), 204, path)
            self.assertEqual(self.streams(word), [{"host": "reviewer-1", "unit": "u", "job": "host-journal", "via": "loki-push-gateway"}])

    def test_4_the_shippers_own_configuration_gets_through(self):
        template = (ANSIBLE / "roles/journal_ship/templates/config.alloy.j2").read_text(encoding="utf-8")
        write = template[template.index('loki.write "lan"'):]
        password = self.tmp / "loki-password"
        for name, value in {"journal_ship_loki_url": "https://localhost:%d%s" % (self.door, PUSH), "inventory_hostname": "reviewer-2",
                            "journal_ship_loki_password_file": str(password),
                            "journal_ship_loki_ca_file": str(self.tmp / "certs/ca.crt")}.items():
            write = write.replace("{{ %s }}" % name, value)
        self.assertNotIn("{{", write)
        word, log = secrets.token_hex(8), self.tmp / "journal.log"
        log.write_text(word + "\n", encoding="utf-8")
        (self.tmp / "shipper.alloy").write_text(
            'loki.source.file "f" {\n  targets = [{__path__ = "%s", host = "reviewer-2", unit = "u", job = "host-journal"}]\n'
            '  forward_to = [loki.write.lan.receiver]\n}\n%s' % (log, write), encoding="utf-8")
        self.start("alloy", "run", "--disable-reporting", "--server.http.listen-addr=127.0.0.1:%d" % self.shipper,
                   "--storage.path=%s/shipper" % self.tmp, "%s/shipper.alloy" % self.tmp, env=dict(os.environ))
        time.sleep(6)  # after a boot Alloy can be up before the vault agent has rendered the file: it has to try again
        self.assertEqual(self.stored(word, expect=False), [])
        password.write_text(self.passwords["reviewer-2"], encoding="utf-8")
        (stream, _), = self.stored(word)
        self.assertEqual((stream["host"], stream["unit"], stream["job"]), ("reviewer-2", "u", "host-journal"))

    def test_5_a_new_password_is_loaded_without_a_restart_and_a_broken_file_is_not(self):
        with open(self.tmp / "reloader.log", "w", encoding="utf-8") as out:
            proc = subprocess.Popen(["sh", str(self.tmp / "etc/reloader.sh")], stdout=out, stderr=out,
                                    env=dict(os.environ, PATH=BIN + ":" + os.environ["PATH"], RELOAD_INTERVAL="1"))
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            log = lambda: (self.tmp / "reloader.log").read_text(encoding="utf-8")  # noqa: E731
            self.wait(lambda: '"loaded"' in log())
            old = self.passwords["reviewer-1"]
            type(self).passwords = dict(self.passwords, **{"reviewer-1": secrets.token_hex(24)})
            self.write_users()
            push = lambda p: self.call("POST", PUSH, self.line("r", time.time(), job="x"), "reviewer-1", p)[0]  # noqa: E731
            self.wait(lambda: push(self.passwords["reviewer-1"]) == 204)
            self.assertEqual(push(old), 401)
            (self.tmp / "auth/users").write_text("reviewer-1 not-a-hash\n", encoding="utf-8")
            self.wait(lambda: '"invalid"' in log())
            self.assertEqual(push(self.passwords["reviewer-1"]), 204)

    def test_6_the_checks_own_step_passes_here(self):
        check = load_check()
        check.Door("https://localhost:%d" % self.door, str(self.tmp / "certs/ca.crt")).check(check.pushed("w", time.time()))

    def test_6b_the_check_counts_only_what_did_not_come_through_the_gateway(self):
        store = load_check()
        count = lambda: store.Store("http://127.0.0.1:%d" % self.loki, "").count(store.OLD_DOOR, time.time())  # noqa: E731
        self.assertEqual(self.push("reviewer-1", self.line("new", time.time(), unit="u")), 204)
        self.assertEqual(count(), 0)  # every line so far came through the gateway
        for name, age in (("reviewer-1", 0), ("reviewer-2", 60), ("reviewer-2", 3600)):  # as the machines send without it
            request = urllib.request.Request("http://127.0.0.1:%d%s" % (self.loki, PUSH), headers={"Content-Type": "application/json"},
                                             data=self.line("old", time.time() - age, host=name, job="host-journal", unit="u"))
            urllib.request.urlopen(request, timeout=5).close()
        self.assertEqual(count(), 2)

    def test_7_no_log_holds_a_credential(self):
        for name in ("caddy", "alloy", "loki"):
            text = (self.tmp / (name + ".log")).read_text(encoding="utf-8")
            self.assertNotRegex(text, "Basic [A-Za-z0-9+/=]{16}")
            for user, password in self.passwords.items():
                self.assertFalse(password in text, name)
                self.assertFalse(base64.b64encode(("%s:%s" % (user, password)).encode()).decode() in text, name)
        requests = [json.loads(l) for l in (self.tmp / "caddy.log").read_text(encoding="utf-8").splitlines() if '"status":' in l]
        self.assertIn(401, [r["status"] for r in requests])
        self.assertIn(("reviewer-1", 204), [(r["user_id"], r["status"]) for r in requests])  # what the runbook looks for


if __name__ == "__main__":
    unittest.main()
