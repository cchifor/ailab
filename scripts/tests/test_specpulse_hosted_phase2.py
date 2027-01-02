"""Pins the phase 2 contract of hosted SpecPulse (kubernetes/apps/specpulse-hosted/{install,app}).

The identity layer's own contract is test_specpulse_hosted_identity.py. Here: who may reach Keycloak and the app
pod, and where each can connect, across ALL layers together (NetworkPolicy grants are additive); exactly which Secret
key lands at which path in which container; the shared image digest; the Flux chain and its timeouts. Every check has
a negative fixture. PyYAML is the runner's system package.
"""
import copy
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_specpulse_hosted_identity as base  # noqa: E402  (a module import: its TestCases are not re-run here)

ROOT = base.REPO / "kubernetes/apps/specpulse-hosted"
LAYERS = ("identity", "identity-dump", "registry-copy", "data", "install", "app")
# SpecPulse main 6c503e1b, digest prefix c5465f0e (cchifor/specpulse#300 and #303: the validation page keeps what it
# reads of a run until the data changes, and the application compresses its own answers; no migration), the same digest
# as apps/specpulse-hosted-move names. Before it: main a08c8596, digest prefix 509ecd82 (cchifor/specpulse#299, and
# #296, which changes tests alone: the first document of a page carries the bootstrap and the page's data). Before
# that: main bb7d0e9c, digest prefix 81900531 (cchifor/specpulse#293 to #295:
# the list of the validation page answers for a window with a negative size on PostgreSQL, and the standalone's
# `history clear` runs there). Before that: main 7982e610, digest prefix 679ecf76
# (cchifor/specpulse#265 and #274 to #279: the statements of the data layer are SQLAlchemy Core constructs). Before
# that: main 7a9565b9, digest prefix c44c86b9 (cchifor/specpulse#266: the two secret commands work on a workspace on
# PostgreSQL). Before that: main 40f3dcca, digest prefix b5acfd5b (cchifor/specpulse#264: three page reads in a few
# statements each). Before that: main b35917db, digest prefix efeb57c5 (cchifor/specpulse#263: on PostgreSQL the feature
# page shows the evidence of several open groups again). Before that: main 9688ba7b, digest prefix 586cfeb3, the release
# that can hold a workspace on PostgreSQL (cchifor/specpulse#168). Before that: main 993cb0d5, digest prefix b437c5ec
# (cchifor/specpulse#208, #219, #207, #196, #222 and #199 to #202; workspace migrations to 0038, the only new one, and
# identity migrations to 0002, as before). The install Job keeps its original digest, 1a3ff73e (the build of specpulse
# commit 00da414). It is force-replaced on any template edit, so a new digest would re-run the one-time installer. A
# re-run is a new Job name (docs/runbooks/specpulse-hosted.md, "Updating the image").
IMAGE = ("registry.chifor.me/specpulse/specpulse@sha256:"
         "c5465f0ed9d613c19440b62b0ad2075f1a0496854b5069ba0eda83fc632b917f")
INSTALL_IMAGE = ("registry.chifor.me/specpulse/specpulse@sha256:"
                 "1a3ff73e93835d299431b24d44b477b6fb86c03f1c5d3b5831a4651bbe94b542")
WORKSPACE = "specpulse-hosted-workspace"  # a Secret of its own: a value is added to an encrypted file only with its key
MODE_0440 = 0o440
KEYS, INSTALL, GOOGLE = "specpulse-hosted-keys", "specpulse-hosted-install", "specpulse-hosted-google"
# The one value that `web` and `migrate` read by reference: the id of the workspace that moves to PostgreSQL. No credential, but not written
# out, since the repository's mirror is public.
WORKSPACE_ID = {"name": "SP_WORKSPACE_A", "valueFrom": {"secretKeyRef": {"name": WORKSPACE, "key": "workspace-a"}}}
MCP = "specpulse-hosted-metrics-mcp"  # 2026-12-23: the Metrics MCP keyring, the web container only
# Exact Secret -> container mappings (Secret, key, file under /run/secrets), as the stack
# (compose.hosted.yaml at cchifor/specpulse 00da4143) gives each role.
EXPECTED_SECRETS = {
    "install": {(KEYS, "policy", "policy"), (KEYS, "clients", "clients"), (KEYS, "provision", "provision"),
                (INSTALL, "install", "install")},
    "web": {(KEYS, "policy", "policy"), (KEYS, "clients", "clients"), (KEYS, "root", "root"),
            (MCP, "keyring.json", "keyring.json"),
            ("sp-data-pg-role-app", "password", "pg-password"), ("sp-data-pg-ca", "ca.crt", "pg-ca.crt")},
    "migrate": {("sp-data-pg-app", "password", "pg-password"), ("sp-data-pg-ca", "ca.crt", "pg-ca.crt")},
    "provision": {(KEYS, "policy", "policy"), (KEYS, "clients", "clients"), (KEYS, "provision", "provision"),
                  (GOOGLE, "google_id", "google_id"), (GOOGLE, "google_secret", "google_secret")},
    "prepare": set(),
}
# Keycloak admits exactly these, on 8080: the install Job's pods and the app pod (phase 2), and the edge proxy (phase 3,
# namespace AND pod label). The app pod admits the edge proxy only, on 8000.
EDGE = (("kubernetes.io/metadata.name", "edge"),)
EDGE_PROXY = ("edge", (("app.kubernetes.io/name", "edge-proxy"),))
IDENTITY_INGRESS = [
    ({"app.kubernetes.io/name": "specpulse-install"}, 8080),
    ({"app.kubernetes.io/name": "specpulse-hosted"}, 8080),
    ((EDGE, EDGE_PROXY[1]), 8080),
]
APP_INGRESS = [((EDGE, EDGE_PROXY[1]), 8000)]
VIP = "192.168.2.51"  # kubernetes/edge/hostnames.yaml `vip`, on the Infra VLAN since C2's edge cutover
HOST_ALIASES = {"identity": {"auth.specpulse.ai": VIP}, "app": {"specpulse.ai": VIP, "auth.specpulse.ai": VIP}}
PRIVATE_EXCEPT = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
                  "100.64.0.0/10", "0.0.0.0/8", "224.0.0.0/4", "240.0.0.0/4", "198.18.0.0/15")
DNS = ("ns", (("kubernetes.io/metadata.name", "kube-system"),))
IDENTITY_POD = ("pod", (("app.kubernetes.io/name", "identity"),))
PUBLIC_443 = (("cidr", "0.0.0.0/0", tuple(sorted(PRIVATE_EXCEPT))), ("TCP", 443))
TO_EDGE = (("ns+pod", EDGE, EDGE_PROXY[1]), ("TCP", 8443))  # cluster-egress.yaml's shape
EXPECTED_EGRESS = {
    "install": {(DNS, ("UDP", 53)), (DNS, ("TCP", 53)), (IDENTITY_POD, ("TCP", 8080))},
    "app": {(DNS, ("UDP", 53)), (DNS, ("TCP", 53)), (IDENTITY_POD, ("TCP", 8080)), PUBLIC_443, TO_EDGE,
            (("pod", (("cnpg.io/cluster", "sp-data-pg"),)), ("TCP", 5432))},
    "identity": {(DNS, ("UDP", 53)), (DNS, ("TCP", 53)),
                 (("pod", (("cnpg.io/cluster", "sp-identity-pg"),)), ("TCP", 5432)), PUBLIC_443, TO_EDGE},
}
EXPECTED_PATHS = {
    "specpulse-hosted-identity": "./kubernetes/apps/specpulse-hosted/identity",
    "specpulse-hosted-identity-dump": "./kubernetes/apps/specpulse-hosted/identity-dump",
    "specpulse-hosted-registry-copy": "./kubernetes/apps/specpulse-hosted/registry-copy",
    "specpulse-hosted-data": "./kubernetes/apps/specpulse-hosted/data",
    "specpulse-hosted-install": "./kubernetes/apps/specpulse-hosted/install",
    "specpulse-hosted-app": "./kubernetes/apps/specpulse-hosted/app",
}
EXPECTED_KIND = {"specpulse-hosted-install": "Job", "specpulse-hosted-app": "Deployment"}
INSTALL_JOB = re.compile(r"install-r[0-9]+")


def layer_objects(layer):
    kust = base.load(ROOT / layer / "kustomization.yaml")[0]
    out = []
    for res in kust["resources"]:
        out += base.load(ROOT / layer / res)
    return out


def all_objects():
    return [d for layer in LAYERS for d in layer_objects(layer)]


def duration_seconds(text):
    m = re.fullmatch(r"([0-9]+)([sm])", str(text))
    return int(m.group(1)) * (60 if m.group(2) == "m" else 1)


# --- ingress -----------------------------------------------------------------------------------------------------
def ingress_summary(grants):
    """(source, port) per grant: the pod labels of a podSelector-only source, or (namespace labels, pod labels) of a
    namespace-AND-pod source, both matchLabels only. Anything else is kept raw so it fails."""
    out = []
    for _name, rule in grants:
        for src in rule.get("from") or [None]:
            for port in rule.get("ports") or [None]:
                if not (port and set(port) <= {"protocol", "port"} and port.get("protocol", "TCP") == "TCP"):
                    out.append((src, port))
                elif src and set(src) == {"podSelector"} and set(src["podSelector"]) == {"matchLabels"}:
                    out.append((src["podSelector"]["matchLabels"], port["port"]))
                elif src and set(src) == {"namespaceSelector", "podSelector"} and \
                        set(src["namespaceSelector"]) == {"matchLabels"} and set(src["podSelector"]) == {"matchLabels"}:
                    out.append(((tuple(sorted(src["namespaceSelector"]["matchLabels"].items())),
                                 tuple(sorted(src["podSelector"]["matchLabels"].items()))), port["port"]))
                else:
                    out.append((src, port))
    return out


# --- egress ------------------------------------------------------------------------------------------------------
def _dest(to):
    if to is None or len(to) != 1:
        return ("raw", repr(to))
    kind, val = next(iter(to.items()))
    if kind == "namespaceSelector" and set(val) == {"matchLabels"}:
        return ("ns", tuple(sorted(val["matchLabels"].items())))
    if kind == "podSelector" and set(val) == {"matchLabels"}:
        return ("pod", tuple(sorted(val["matchLabels"].items())))
    if kind == "ipBlock" and set(val) <= {"cidr", "except"}:
        return ("cidr", val["cidr"], tuple(sorted(val.get("except", []))))
    return ("raw", repr(to))


def _dest_of(to):
    """_dest, plus the namespace-AND-pod form (both matchLabels only) of a grant to another namespace's pods."""
    if to and set(to) == {"namespaceSelector", "podSelector"} and \
            set(to["namespaceSelector"]) == {"matchLabels"} and set(to["podSelector"]) == {"matchLabels"}:
        return ("ns+pod", tuple(sorted(to["namespaceSelector"]["matchLabels"].items())),
                tuple(sorted(to["podSelector"]["matchLabels"].items())))
    return _dest(to)


def egress_summary(objs, labels):
    """Every egress grant, in ANY NetworkPolicy or Cilium policy whose selector matches `labels`, canonicalised."""
    out = set()
    for d in objs:
        if d["kind"] == "NetworkPolicy":
            spec = d["spec"]
            if not base.selects(spec.get("podSelector"), labels):
                continue
            for rule in spec.get("egress") or []:
                for to in rule.get("to") or [None]:
                    for port in rule.get("ports") or [None]:
                        p = ("raw", repr(port)) if not port or set(port) - {"protocol", "port"} else (
                            port.get("protocol", "TCP"), port["port"])
                        out.add((_dest_of(to), p))
        elif d["kind"] in ("CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"):
            for rule_spec in ([d["spec"]] if d.get("spec") else []) + list(d.get("specs") or []):
                if base.selects(rule_spec.get("endpointSelector"), labels):
                    for rule in (rule_spec.get("egress") or []) + (rule_spec.get("egressDeny") or []):
                        out.add((("raw", "cilium " + repr(rule)), ("raw", "")))
    return out


# --- secrets -----------------------------------------------------------------------------------------------------
def secret_problems(pod_spec):
    """Mode, volume kinds, env references and unmounted volumes; returns problems as strings."""
    problems = []
    projected = {}
    for vol in pod_spec.get("volumes", []):
        if "secret" in vol:
            problems.append(f"{vol['name']}: plain secret volume (use projected, mode 0440)")
        proj = vol.get("projected")
        if proj is None:
            continue
        projected[vol["name"]] = proj
        if proj.get("defaultMode") != MODE_0440:
            problems.append(f"{vol['name']}: defaultMode {proj.get('defaultMode')!r}")
        for src in proj["sources"]:
            if set(src) != {"secret"}:
                problems.append(f"{vol['name']}: source other than a Secret")
            for item in (src.get("secret") or {}).get("items", []):
                if "mode" in item and item["mode"] != MODE_0440:
                    problems.append(f"{vol['name']}/{item['path']}: mode {item['mode']!r}")
    mounted = set()
    for c in pod_spec.get("initContainers", []) + pod_spec["containers"]:
        if c.get("envFrom"):
            problems.append(f"{c['name']}: envFrom")
        for env in c.get("env", []):
            if "valueFrom" in env and (c["name"] not in ("web", "migrate") or env != WORKSPACE_ID):
                problems.append(f"{c['name']}: env {env['name']} reads a reference")
        for m in c.get("volumeMounts", []):
            if m["name"] in projected:
                mounted.add(m["name"])
                if m["mountPath"] != "/run/secrets" or not m.get("readOnly"):
                    problems.append(f"{c['name']}: {m['name']} not read-only at /run/secrets")
    if set(projected) - mounted:
        problems.append(f"unmounted secret volumes: {sorted(set(projected) - mounted)}")
    return problems


def secret_mounts(pod_spec):
    """container name -> {(Secret, key, path)} over every container and init container."""
    projected = {v["name"]: v["projected"] for v in pod_spec.get("volumes", []) if "projected" in v}
    out = {}
    for c in pod_spec.get("initContainers", []) + pod_spec["containers"]:
        got = set()
        for m in c.get("volumeMounts", []):
            for src in projected.get(m["name"], {"sources": []})["sources"]:
                for item in src["secret"]["items"]:
                    got.add((src["secret"]["name"], item["key"], item["path"]))
        out[c["name"]] = got
    return out


# --- Flux --------------------------------------------------------------------------------------------------------
def flux_problems(ks, objs_by_layer):
    problems = []
    if list(ks) != list(EXPECTED_PATHS):
        problems.append(f"Kustomizations {list(ks)}")
    for name, path in EXPECTED_PATHS.items():
        spec = ks.get(name)
        if spec is None:
            continue
        if spec["path"] != path:
            problems.append(f"{name}: path {spec['path']}")
        # The layers of the dump, of the registry's copy and of the data server hold no SOPS file.
        if spec.get("wait") is not True or (name not in ("specpulse-hosted-identity-dump", "specpulse-hosted-data",
                                                         "specpulse-hosted-registry-copy")
                                            and spec["decryption"]["provider"] != "sops"):
            problems.append(f"{name}: wait/decryption")
        kind = EXPECTED_KIND.get(name)
        layer = path.rsplit("/", 1)[1]
        if kind and not any(d["kind"] == kind for d in objs_by_layer[layer]):
            problems.append(f"{name}: its path has no {kind}")
    for name, dep in (("specpulse-hosted-install", "specpulse-hosted-identity"),
                      ("specpulse-hosted-app", "specpulse-hosted-install")):
        if [d["name"] for d in ks.get(name, {}).get("dependsOn", [])] != [dep]:
            problems.append(f"{name}: dependsOn")
    return problems


class Phase2(unittest.TestCase):
    def setUp(self):
        self.objs = all_objects()
        self.by_layer = {layer: layer_objects(layer) for layer in LAYERS}

    def find(self, kind, name):
        hits = [d for d in self.objs if d["kind"] == kind and d["metadata"]["name"] == name]
        self.assertEqual(len(hits), 1, f"{kind}/{name}")
        return hits[0]

    def installer(self):
        jobs = [d for d in self.by_layer["install"] if d["kind"] == "Job"]
        self.assertEqual(len(jobs), 1, "exactly one installer Job in the install layer")
        self.assertRegex(jobs[0]["metadata"]["name"], INSTALL_JOB)
        return jobs[0]

    def app(self):
        return self.find("Deployment", "specpulse-hosted")

    def labels(self, workload):
        return workload["spec"]["template"]["metadata"]["labels"]

    # --- who reaches what --------------------------------------------------------------------------------------
    def test_identity_ingress_is_exactly_the_install_job_the_app_pod_and_the_edge_proxy_on_8080(self):
        labels = self.labels(self.find("Deployment", "identity"))
        got = ingress_summary(base.ingress_grants_to(self.objs, labels))
        self.assertEqual(sorted(map(str, got)), sorted(map(str, IDENTITY_INGRESS)))

    def test_the_app_pod_admits_only_the_edge_proxy_on_8000_and_the_install_job_nobody(self):
        got = ingress_summary(base.ingress_grants_to(self.objs, self.labels(self.app())))
        self.assertEqual(sorted(map(str, got)), sorted(map(str, APP_INGRESS)))
        self.assertEqual(base.ingress_grants_to(self.objs, self.labels(self.installer())), [])

    def test_egress_is_exactly_dns_identity_https_to_the_public_internet_and_the_edge(self):
        for role, workload in (("install", self.installer()), ("app", self.app()),
                               ("identity", self.find("Deployment", "identity"))):
            self.assertEqual(egress_summary(self.objs, self.labels(workload)), EXPECTED_EGRESS[role], role)

    def test_host_aliases_send_the_public_names_to_the_edge_vip(self):
        """Phase 3 (plan D8): only these pods pin the names, to the registry's VIP; the install Job pins none."""
        sys.path.insert(0, str(base.REPO / "scripts/edge"))
        import render  # noqa: E402
        reg = render.load()
        self.assertEqual(reg["vip"], VIP)
        for role, workload in (("identity", self.find("Deployment", "identity")), ("app", self.app())):
            spec = workload["spec"]["template"]["spec"]
            got = {n: a["ip"] for a in spec.get("hostAliases") or [] for n in a["hostnames"]}
            self.assertEqual(got, HOST_ALIASES[role], role)
            for name in got:  # every aliased name is an edge host that admits the cluster tier and is not node-pinned
                key = next(k for k in reg["hosts"] if render.fqdn(reg, k) == name)
                self.assertTrue(reg["hosts"][key].get("cluster_access"), name)
                self.assertFalse(reg["hosts"][key].get("cluster_dns"), name)
        self.assertNotIn("hostAliases", self.installer()["spec"]["template"]["spec"])

    def test_the_clone_script_asks_the_registrys_vip_also_from_a_scratch_copy(self):
        """scripts/specpulse-clone/run.sh: the rendered `vip` beside a checkout's script, its own copy of it elsewhere."""
        text = (base.REPO / "scripts/specpulse-clone/run.sh").read_text(encoding="utf-8")
        part = re.search(r"^EDGE_VIP=\S+\nedge_vip\(\) \{\n.*?^\}\n", text, re.M | re.S)
        self.assertIsNotNone(part, "run.sh has no EDGE_VIP with edge_vip() below it")
        self.assertIn('vip=$(edge_vip) || die', text)
        self.assertEqual(re.findall(r'--resolve\s+(\S+)', text), ['"specpulse.ai:443:$vip"'])  # no address of its own

        def ask(folder):
            return subprocess.run(["bash", "-c", f'set -euo pipefail\nD=$1\n{part[0]}edge_vip', "-", str(folder)],
                                  capture_output=True, text=True, check=False)

        with tempfile.TemporaryDirectory() as tmp:
            scratch, checkout = pathlib.Path(tmp, "scratch"), pathlib.Path(tmp, "checkout")
            other, edge = checkout / "scripts/specpulse-clone", checkout / "kubernetes/edge"
            for d in (scratch, other, edge):
                d.mkdir(parents=True)
            (edge / "lan-hosts.json").write_text('{"vip": "192.0.2.1"}', encoding="utf-8")  # another address: it is read
            for d, want in ((base.REPO / "scripts/specpulse-clone", VIP), (scratch, VIP), (other, "192.0.2.1")):
                r = ask(d)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), f"{d}: {r.stderr}")
            for broken in ("", "{}", None):  # a checkout whose rendered file is empty, has no `vip`, or is not there
                if broken is None:
                    (edge / "lan-hosts.json").unlink()
                else:
                    (edge / "lan-hosts.json").write_text(broken, encoding="utf-8")
                r = ask(other)
                self.assertNotEqual(r.returncode, 0, repr(broken))
                self.assertEqual(r.stdout, "", repr(broken))

    def test_the_edge_grants_negative_fixtures(self):
        ident = self.labels(self.find("Deployment", "identity"))
        for name, labels, expected, mutate in (
                ("specpulse-hosted-from-edge", self.labels(self.app()), APP_INGRESS,
                 lambda s: s["ingress"][0]["from"][0].pop("podSelector")),
                ("specpulse-hosted-from-edge", self.labels(self.app()), APP_INGRESS,
                 lambda s: s["ingress"][0]["ports"][0].update(port=9000)),
                ("identity-from-edge", ident, IDENTITY_INGRESS, lambda s: s["ingress"][0]["from"][0].pop("namespaceSelector"))):
            objs = copy.deepcopy(self.objs)
            mutate(next(d for d in objs if d["metadata"]["name"] == name)["spec"])
            got = ingress_summary(base.ingress_grants_to(objs, labels))
            self.assertNotEqual(sorted(map(str, got)), sorted(map(str, expected)), name)
        for name, labels, role in (("specpulse-hosted-to-edge", self.labels(self.app()), "app"),
                                   ("identity-to-edge", ident, "identity")):
            for mutate in (lambda r: r["ports"][0].update(port=443), lambda r: r["to"][0].pop("podSelector"),
                           lambda r: r["to"][0]["namespaceSelector"]["matchLabels"].update({"x": "y"})):
                objs = copy.deepcopy(self.objs)
                mutate(next(d for d in objs if d["metadata"]["name"] == name)["spec"]["egress"][0])
                self.assertNotEqual(egress_summary(objs, labels), EXPECTED_EGRESS[role], (name, role))

    def test_ingress_and_egress_negative_fixtures(self):
        app_labels = self.labels(self.app())
        ident = self.labels(self.find("Deployment", "identity"))
        extra = {"kind": "NetworkPolicy", "metadata": {"name": "extra"},
                 "spec": {"podSelector": {}, "ingress": [{"ports": [{"port": 8000}]}]}}
        self.assertEqual([g[0] for g in base.ingress_grants_to(self.objs + [extra], app_labels)],
                         ["specpulse-hosted-from-edge", "extra"])
        got = ingress_summary(base.ingress_grants_to(self.objs + [extra], app_labels))
        self.assertNotEqual(sorted(map(str, got)), sorted(map(str, APP_INGRESS)))
        extra_cnp = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "x"},
                     "specs": [{"endpointSelector": {}, "ingress": [{"fromEntities": ["world"]}]}]}
        got = ingress_summary(base.ingress_grants_to(self.objs + [extra_cnp], ident))
        self.assertNotEqual(sorted(map(str, got)), sorted(map(str, IDENTITY_INGRESS)))
        # an extra broad egress grant (NetworkPolicy and Cilium)
        wide = {"kind": "NetworkPolicy", "metadata": {"name": "wide"},
                "spec": {"podSelector": {}, "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]}}
        self.assertNotEqual(egress_summary(self.objs + [wide], app_labels), EXPECTED_EGRESS["app"])
        cnp = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "c"},
               "spec": {"endpointSelector": {}, "egress": [{"toEntities": ["all"]}]}}
        self.assertNotEqual(egress_summary(self.objs + [cnp], app_labels), EXPECTED_EGRESS["app"])
        # a missing exclusion, and a non-443 Internet port
        for mutate in (lambda r: r["to"][0]["ipBlock"]["except"].remove("100.64.0.0/10"),
                       lambda r: r["ports"][0].update(port=8443)):
            objs = copy.deepcopy(self.objs)
            pol = next(d for d in objs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "specpulse-hosted")
            mutate(next(r for r in pol["spec"]["egress"] if "ipBlock" in r["to"][0]))
            self.assertNotEqual(egress_summary(objs, app_labels), EXPECTED_EGRESS["app"])

    # --- secrets -----------------------------------------------------------------------------------------------
    def pods(self):
        return {"install": self.installer()["spec"]["template"]["spec"], "app": self.app()["spec"]["template"]["spec"]}

    def test_secret_mounts_are_exact_per_container_and_mode_0440(self):
        pods = self.pods()
        mounts = {}
        for name, spec in pods.items():
            self.assertEqual(secret_problems(spec), [], name)
            self.assertIs(spec["automountServiceAccountToken"], False)
            self.assertEqual(spec["securityContext"]["fsGroup"], 10001)
            mounts.update(secret_mounts(spec))
        self.assertEqual(mounts, EXPECTED_SECRETS)

    def test_secret_negative_fixtures(self):
        app = self.pods()["app"]

        def mutated(fn):
            spec = copy.deepcopy(app)
            fn(spec)
            return spec

        def vol(spec, name):
            return next(v for v in spec["volumes"] if v["name"] == name)

        web_items = lambda spec: vol(spec, "secrets-web")["projected"]["sources"][0]["secret"]["items"]  # noqa: E731
        prov_items = lambda spec: vol(spec, "secrets-provision")["projected"]["sources"][1]["secret"]["items"]  # noqa: E731
        bad_mode = mutated(lambda s: vol(s, "secrets-web")["projected"].update(defaultMode=0o644))
        self.assertTrue(secret_problems(bad_mode))
        swapped = mutated(lambda s: web_items(s).__setitem__(2, {"key": "provision", "path": "root"}))
        self.assertNotEqual(secret_mounts(swapped), secret_mounts(app))
        google = mutated(lambda s: prov_items(s)[0].update(path="google_secret"))
        self.assertNotEqual(secret_mounts(google), secret_mounts(app))
        extra = mutated(lambda s: (s["volumes"].append({"name": "x", "projected": {"defaultMode": 288, "sources": [
            {"secret": {"name": KEYS, "items": [{"key": "root", "path": "root"}]}}]}}),
            next(c for c in s["containers"] if c["name"] == "provision")["volumeMounts"].append(
                {"name": "x", "mountPath": "/run/secrets", "readOnly": True})))
        self.assertNotEqual(secret_mounts(extra), secret_mounts(app))
        env = mutated(lambda s: s["containers"][0].setdefault("env", []).append(
            {"name": "ROOT", "valueFrom": {"secretKeyRef": {"name": KEYS, "key": "root"}}}))
        self.assertTrue(secret_problems(env))
        ids = mutated(lambda s: s["containers"][1].setdefault("env", []).append(WORKSPACE_ID))
        self.assertTrue(secret_problems(ids))  # `web` and `migrate` alone
        plain = mutated(lambda s: s["volumes"].append({"name": "p", "secret": {"secretName": KEYS}}))
        self.assertTrue(secret_problems(plain))
        init = mutated(lambda s: s["initContainers"][0].setdefault("volumeMounts", []).append(
            {"name": "secrets-web", "mountPath": "/run/secrets", "readOnly": True}))
        self.assertNotEqual(secret_mounts(init), secret_mounts(app))
        # the Metrics MCP keyring reaching the provision container is a different map
        leaked = mutated(lambda s: vol(s, "secrets-provision")["projected"]["sources"].append(
            {"secret": {"name": MCP, "items": [{"key": "keyring.json", "path": "keyring.json"}]}}))
        self.assertNotEqual(secret_mounts(leaked), secret_mounts(app))

    def test_metrics_mcp_env_is_web_only_and_reads_the_projected_keyring(self):
        env = {c["name"]: {e["name"]: e.get("value") for e in c.get("env", [])} for c in self.pods()["app"]["containers"]}
        self.assertEqual(env["web"]["SPECPULSE_MCP_KEYS_FILE"], "/run/secrets/keyring.json")
        self.assertIn((MCP, "keyring.json", "keyring.json"), EXPECTED_SECRETS["web"])
        self.assertEqual(env["web"]["SPECPULSE_MCP_PROXY"], "10.244.0.0/16")
        # Trusting the whole pod CIDR is sound only while nothing but the edge proxy (namespace AND pod label) can reach
        # the app pod, across ALL layers' policies (docs/mcp.md: CIDR trust needs enforced proxy isolation).
        got = ingress_summary(base.ingress_grants_to(self.objs, self.labels(self.app())))
        self.assertEqual(sorted(map(str, got)), sorted(map(str, APP_INGRESS)))
        self.assertEqual(env["web"]["SPECPULSE_MCP_DISABLED"], "0")
        for name, values in env.items():
            # hosted takes the MCP origin from SP_ORIGIN (hosted/gateway.py); an explicit one would be ignored or wrong
            self.assertNotIn("SPECPULSE_MCP_ORIGIN", values, name)
            if name != "web":
                self.assertFalse([k for k in values if k.startswith("SPECPULSE_MCP_")], name)

    def test_the_install_credential_is_the_one_keycloak_reads(self):
        kc = self.find("Deployment", "identity")["spec"]["template"]["spec"]["containers"][0]
        refs = [e["valueFrom"]["secretKeyRef"] for e in kc["env"] if "valueFrom" in e
                and e["valueFrom"]["secretKeyRef"]["name"] == INSTALL]
        # Present until the retirement commit removes it; the Job's mount (above) is the same Secret and key.
        self.assertTrue(all(r["key"] == "install" for r in refs))

    def test_secret_ownership_and_prune_protection(self):
        names = {layer: [d["metadata"]["name"] for d in objs if d["kind"] == "Secret"]
                 for layer, objs in self.by_layer.items()}
        self.assertEqual(names, {"identity": [INSTALL], "identity-dump": [], "registry-copy": [], "data": [],
                                 "install": [KEYS, WORKSPACE],
                                 "app": [GOOGLE, MCP]})
        for name in (INSTALL, KEYS, WORKSPACE, GOOGLE, MCP):
            self.assertEqual(self.find("Secret", name)["metadata"]["annotations"][base.PRUNE], "disabled", name)

    # --- the pod -----------------------------------------------------------------------------------------------
    def test_one_digest_per_layer_and_every_container_is_restricted(self):
        pods = self.pods()
        app = pods["app"].get("initContainers", []) + pods["app"]["containers"]
        containers = pods["install"]["containers"] + app
        self.assertEqual(len(containers), 5)
        for c in pods["install"]["containers"]:
            self.assertEqual(c["image"], INSTALL_IMAGE, c["name"])
        for c in app:
            self.assertEqual(c["image"], IMAGE, c["name"])
        for c in containers:
            sc = c["securityContext"]
            self.assertIs(sc["runAsNonRoot"], True, c["name"])
            self.assertEqual(sc["runAsUser"], 10001, c["name"])
            self.assertIs(sc["allowPrivilegeEscalation"], False, c["name"])
            self.assertIs(sc["readOnlyRootFilesystem"], True, c["name"])
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"], c["name"])
            self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault", c["name"])
            self.assertIn("memory", c["resources"]["limits"], c["name"])
        roles = {c["args"][0] for c in pods["install"]["containers"] + pods["app"]["containers"]}
        self.assertEqual(roles, {"install", "web", "provision"})
        self.assertEqual(pods["app"]["securityContext"]["fsGroupChangePolicy"], "OnRootMismatch")

    def test_storage_and_service(self):
        for name, size in (("control", "1Gi"), ("customers", "80Gi")):
            pvc = self.find("PersistentVolumeClaim", name)
            self.assertEqual(pvc["metadata"]["annotations"][base.PRUNE], "disabled")
            self.assertEqual(pvc["spec"]["storageClassName"], "qnap-iscsi")
            self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])
            self.assertEqual(pvc["spec"]["resources"]["requests"]["storage"], size)
        by_name = {c["name"]: c for c in self.pods()["app"]["containers"]}
        mounts = {n: {m["mountPath"] for m in c["volumeMounts"]} for n, c in by_name.items()}
        self.assertIn("/data", mounts["web"])
        self.assertNotIn("/data", mounts["provision"])  # only web mounts the customer data
        self.assertEqual([p["port"] for p in self.find("Service", "specpulse-hosted")["spec"]["ports"]], [8000])
        self.assertEqual(self.app()["spec"]["strategy"]["type"], "Recreate")
        probe = by_name["web"]["readinessProbe"]["httpGet"]
        self.assertEqual((probe["path"], probe["httpHeaders"][0]["value"]), ("/healthz", "specpulse.ai"))

    def test_the_installer_is_a_numbered_job_with_the_force_annotation_and_no_ttl(self):
        job = self.installer()
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        self.assertEqual(job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        self.assertEqual(job["spec"]["backoffLimit"], 3)
        self.assertEqual(job["spec"]["template"]["spec"]["restartPolicy"], "Never")
        renamed = copy.deepcopy(job)
        renamed["metadata"]["name"] = "install-r2"
        self.assertRegex(renamed["metadata"]["name"], INSTALL_JOB)
        self.assertNotRegex("install", INSTALL_JOB)

    def test_a_policy_google_or_keyring_edit_has_a_pod_template_revision_to_bump(self):
        ann = self.app()["spec"]["template"]["metadata"]["annotations"]["ailab.io/config-revision"]
        self.assertRegex(ann, r"[0-9]+")

    # --- Flux --------------------------------------------------------------------------------------------------
    def kustomizations(self):
        return {k["metadata"]["name"]: k["spec"] for k in base.load(base.FLUX)}

    def test_the_flux_chain_paths_and_membership_are_exact(self):
        self.assertEqual(flux_problems(self.kustomizations(), self.by_layer), [])

    def test_the_flux_negative_fixtures(self):
        ks = copy.deepcopy(self.kustomizations())
        ks["specpulse-hosted-install"]["path"], ks["specpulse-hosted-app"]["path"] = (
            ks["specpulse-hosted-app"]["path"], ks["specpulse-hosted-install"]["path"])
        self.assertTrue(flux_problems(ks, self.by_layer))
        ks = copy.deepcopy(self.kustomizations())
        ks["specpulse-hosted-app"]["dependsOn"] = [{"name": "specpulse-hosted-identity"}]
        self.assertTrue(flux_problems(ks, self.by_layer))

    def test_timeouts_outlast_what_they_wait_for(self):
        ks = self.kustomizations()
        job = self.installer()["spec"]
        self.assertGreaterEqual(duration_seconds(ks["specpulse-hosted-install"]["timeout"]),
                                job["activeDeadlineSeconds"] + 300)
        deadline = self.app()["spec"]["progressDeadlineSeconds"]  # explicit: KeyError if it is left to the default
        self.assertGreaterEqual(duration_seconds(ks["specpulse-hosted-app"]["timeout"]), deadline + 300)


class RunbookScripts(unittest.TestCase):
    """The comparison, the switch, stalled migration, scheduler, Security and listing checks, the count of the web log
    and the resume, as docs/runbooks/specpulse-hosted.md has them."""

    def setUp(self):
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.root = pathlib.Path(made.name)
        self.live = self.root / "data/workspaces/sp-a/app.db"
        self.identity = self.root / "control/identity.db"
        for path, tables in ((self.live, ("runs", "run_feature_sets", "run_stages")), (self.identity, ("members",))):
            path.parent.mkdir(parents=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE schema_migrations(name)")
                db.execute("INSERT INTO schema_migrations VALUES('0037_work_state')")
                for name in tables:
                    columns = "subject, customer, stage" if name == "members" else "run_id, key, stage"
                    db.execute(f"CREATE TABLE {name}(id INTEGER PRIMARY KEY, {columns})")
                    db.execute(f"INSERT INTO {name}({columns}) VALUES(1, 'sp-a', 'ready')")
        (self.root / "bin").mkdir()

    def run_script(self, marker, *args, before=""):
        book = (base.REPO / "docs/runbooks/specpulse-hosted.md").read_text(encoding="utf-8")
        found = [m[2] for m in re.finditer(r"(?ms)^( *)K exec -i [^\n]*<<'PY'\n(.*?)^\1PY$", book) if marker in m[2]]
        self.assertEqual(len(found), 1, marker)
        code = textwrap.dedent(found[0])
        for volume in ("/data/", "/control/", "/run/secrets/"):
            code = code.replace(volume, f"{self.root}{volume}")
        env = {**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}"}
        done = subprocess.run([sys.executable, "-I", "-", *args], input=before + code, env=env, capture_output=True,
                              text=True)
        return done.returncode, done.stdout + done.stderr

    def test_the_comparison_reads_the_identity_copy_unless_told_not_to(self):
        for pair in (False, True):
            label = f"20261224-84756564-{1 + pair}"
            copy = self.root / f"data/.pre-roll-{label}/sp-a.db"
            copy.parent.mkdir()
            shutil.copy(self.live, copy)
            if pair:
                (self.root / f"control/.pre-roll-{label}").mkdir()
                shutil.copy(self.identity, self.root / f"control/.pre-roll-{label}/identity.db")
            for words in ((), ("whole",), ("workspaces",), ("whole", "workspaces")):
                with self.subTest(identity_copy=pair, words=words):
                    code, out = self.run_script("misplaced", label, *words)
                    passes = pair != ("workspaces" in words)
                    self.assertEqual((code == 0, "RESULT no damage" in out), (passes, passes), out)
                    self.assertEqual("WHOLE equal" in out, passes and "whole" in words, out)
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("UPDATE run_stages SET key='x'")
        self.assertIn("RESULT damage", self.run_script("misplaced", "20261224-84756564-1", "workspaces")[1])

    def test_the_switch_check_passes_only_on_a_positive_answer(self):
        good = "echo not stopped; echo triggers: intact; exit 1"
        for answer, verdict in ((good, "SWITCH all working: 1 at 0037 or 0038, 0 not migrated yet"),
                                ("echo stopped since x; echo triggers: intact", "workspace 1 stopped"),
                                ("echo not stopped; echo triggers: NOT intact; exit 1", "triggers not intact"),
                                ("echo not stopped; echo triggers: intact; exit 2", "work status failed (exit 2)"),
                                ("exit 1", "unexpected first line")):
            with self.subTest(answer=answer):
                self.stub(answer)
                code, out = self.run_script("SWITCH all working:")
                self.assertEqual(code, int(answer != good), out)
                self.assertIn(verdict, out.splitlines()[-1])
        self.stub(good)
        for name, passes in (("0038_release_policy", True), ("0039_unknown", False)):
            with self.subTest(migration=name):
                self.migrated(name)
                code, out = self.run_script("SWITCH all working:")
                self.assertEqual((code == 0, "SWITCH all working: 1 at" in out), (passes, passes), out)
        self.live.write_bytes(b"no database")
        self.assertIn("NOT all working: workspace 1 cannot be read", self.run_script("SWITCH all working:")[1])

    def test_the_check_of_a_stalled_migration_says_which_workspaces_the_scheduler_opens(self):
        """The conditions of the application's own pass (`Workspaces.poll`): a `ready` member, and no domain or an
        admitted one."""
        (self.root / "run/secrets").mkdir(parents=True)
        (self.root / "run/secrets/policy").write_text('[domains]\n"admitted.example" = "*"\n')
        cases = (("sp-a", None, "ready", "yes"), ("sp-b", "admitted.example", "ready", "yes"),
                 ("sp-c", "former.example", "ready", "no"), ("sp-d", None, "linked", "no"))
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.executescript("DELETE FROM members; CREATE TABLE customers(id, domain);")
            for name, domain, stage, _ in cases:
                db.execute("INSERT INTO customers VALUES(?, ?)", (name, domain))
                db.execute("INSERT INTO members(subject, customer, stage) VALUES('private', ?, ?)", (name, stage))
        for name, *_ in cases[1:]:
            (self.root / f"data/workspaces/{name}").mkdir()
            shutil.copy(self.live, self.root / f"data/workspaces/{name}/app.db")
        self.migrated("0038_release_policy")
        last = ("0038_release_policy", *["0037_work_state"] * 3)
        self.assertEqual(self.run_script("opened by the scheduler:"), (0, "".join(
            f"workspace {i} {last[i - 1]} opened by the scheduler: {answer}\n"
            for i, (*_, answer) in enumerate(cases, 1))))

    def test_the_scheduler_questions_pass_only_when_every_workspace_answers(self):
        """Stubs stand for the application: that the real questions exist and read a real workspace, only a run in the
        image shows."""
        stubs = textwrap.dedent("""
            import sqlite3, sys, types

            class StatementError(ValueError):
                pass

            def connect_read_only(path):
                return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)

            def ask(name):
                def question(db, now):
                    assert now.tzinfo
                    db.execute("SELECT 1 FROM runs").fetchone()
                    if db.execute("SELECT 1 FROM schema_migrations WHERE name = ?", (name,)).fetchone():
                        raise FAULT
                return question

            jobs = types.SimpleNamespace(due=ask("due"), _next=ask("_next"))
            late = types.SimpleNamespace(_stale=ask("_stale"), _target=ask("_target"))
            store = types.SimpleNamespace(DbError=sqlite3.Error, StatementError=StatementError,
                                          connect_read_only=connect_read_only)
            sys.modules.update({"specpulse": types.ModuleType("specpulse"), "specpulse.store": store,
                                "specpulse.quality": types.SimpleNamespace(jobs=jobs, late=late)})
            """)

        def ask(fault="None"):
            return self.run_script("QUESTIONS all answered:", before=f"{stubs}FAULT = {fault}\n")

        last = self.root / "data/workspaces/sp-b/app.db"
        last.parent.mkdir()
        shutil.copy(self.live, last)
        self.assertEqual(ask(), (0, "workspace 1 answered\nworkspace 2 answered\nQUESTIONS all answered: 2\n"))
        verdict = "workspace 2 answered\nQUESTIONS NOT all answered: workspace 1\n"
        for question in ("due", "_next", "_stale", "_target"):
            with self.subTest(question=question):
                self.migrated(question)
                self.assertEqual(ask("StatementError('sp_x:\\n' + 'y' * 200)"),
                                 (1, f"workspace 1 failed: StatementError sp_x: {'y' * 154}\n{verdict}"))
                self.assertEqual(ask("KeyError('private')"), (1, f"workspace 1 failed: KeyError \n{verdict}"))
                with closing(sqlite3.connect(self.live)) as db, db:
                    db.execute("DELETE FROM schema_migrations WHERE name = ?", (question,))
        self.live.unlink()
        self.assertEqual(ask(), (1, f"workspace 1 failed: OperationalError unable to open database file\n{verdict}"))
        shutil.rmtree(self.root / "data/workspaces")
        self.assertEqual(ask(), (1, "QUESTIONS NOT all answered: no workspace found\n"))
        code, out = self.run_script("QUESTIONS all answered:", before="import sys; sys.modules['specpulse'] = None\n")
        self.assertEqual((code, "QUESTIONS" in out), (1, False), out)

    def test_the_count_of_the_web_log_names_each_line_that_is_no_pass(self):
        book = (base.REPO / "docs/runbooks/specpulse-hosted.md").read_text(encoding="utf-8")
        found = re.findall(r"(?ms)^  (logs=\$\(K logs deploy/specpulse-hosted -c web\) && [^\n]*awk '\n.*?^    \}')$",
                           book)
        self.assertEqual(len(found), 1)
        names = ("Request failed", "StatementError", "Traceback", "Workspace tick", "Workspace polling", "Root mark",
                 "ERROR")

        def count(*lines):
            (self.root / "log").write_text("".join(f"{line}\n" for line in lines))
            script = f'K() {{ cat "{self.root}/log"; }}\n{found[0]}\n'
            done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True)
            return done.stdout.splitlines()

        def expected(**counts):
            return " ".join(f"{name} {counts.get(name.replace(' ', '_'), 0)}" for name in names)

        read = "to read, no part of the pass: Quality collection deferred {} Quality pending {}"
        self.assertEqual(count("nothing"), [expected(), read.format(0, 0)])
        self.assertIn(f"  `{expected()}`.\n", book)
        for line, name in (("Request failed KeyError /x", "Request_failed"), ("a StatementError", "StatementError"),
                           ("Traceback (most recent call last):", "Traceback"),
                           ("Workspace tick failed OSError", "Workspace_tick"),
                           ("Workspace tick skipped sp-a needs", "Workspace_tick"),
                           ("Workspace polling deferred OSError", "Workspace_polling"),
                           ("Root mark unavailable OSError", "Root_mark"), ("ERROR:x:scheduler: KeyError", "ERROR")):
            with self.subTest(line=line):
                self.assertEqual(count(line), [expected(**{name: 1}), read.format(0, 0)])
        prefix = "WARNING:specpulse.quality.jobs:Quality"
        self.assertEqual(count(f"{prefix} collection deferred for run 1 (KeyError)",
                               f"{prefix} pending for run 1 (KeyError)"), [expected(), read.format(1, 1)])

    def test_the_security_check_reads_both_migrations_and_prints_states_only(self):
        with closing(sqlite3.connect(self.live)) as db, db:
            db.executescript("""
                ALTER TABLE runs ADD COLUMN finished_at; ALTER TABLE runs ADD COLUMN as_of;
                ALTER TABLE runs ADD COLUMN manifest_json DEFAULT '{}';
                UPDATE runs SET finished_at='2026-12-25T01:02:03+00:00';
                CREATE TABLE settings(class, json);
                CREATE TABLE scheduler_state(id, cron); INSERT INTO scheduler_state VALUES(1, '');
                CREATE TABLE page_access(page, mode); INSERT INTO page_access VALUES('quality', 'viewers');
                CREATE TABLE quality_runs(run_id, provenance); INSERT INTO quality_runs VALUES(1, '{}');
                CREATE TABLE quality_receipts(id, run_id, inputs);
                CREATE TABLE quality_jobs(run_id, published, state, attempts, reconstructed DEFAULT 0);
                CREATE TABLE quality_collections(id, provenance);
                CREATE TABLE quality_poll(run_id, next_at);""")
        before = ("workspace 1 schedule off Quality page viewers policy copy none\n"
                  "  1 2026-12-25T01:02 | report none   | figures by none | job none 0 | next visit none"
                  " | idle check no: no CI inventory\n"
                  "workspaces read: 1 could not be read: 0 \n")
        self.assertEqual(self.run_script("figures by"), (0, before))
        self.migrated("0038_release_policy")
        with closing(sqlite3.connect(self.live)) as db, db:
            db.executescript("""
                CREATE TABLE release_policy_file(id, state, body);
                INSERT INTO release_policy_file VALUES(1, 'unknown', 'private');
                UPDATE scheduler_state SET cron='0 6 * * 0';
                INSERT INTO quality_receipts VALUES(1, 1, '{"observations":{"scans":{"state":"unreadable"}}}');
                INSERT INTO quality_receipts VALUES(2, 1, '{"observations":{"scans":{"state":"read","files":7}}}');
                INSERT INTO quality_jobs VALUES(1, 5, 'done', 0, 0);
                INSERT INTO quality_collections VALUES(5, '{"scan":{"rule":"scan-2"}}');
                INSERT INTO quality_poll VALUES(1, '2026-12-25T07:08:09+00:00');""")
            # Eight newer analyses push the first one out of the list. The newest has failed for good.
            for run in range(2, 10):
                db.execute("INSERT INTO runs(id, finished_at) VALUES(?, ?)", (run, f"2026-12-25T02:0{run}:00+00:00"))
                db.execute("INSERT INTO quality_runs SELECT ?, inputs FROM quality_receipts WHERE id=2", (run,))
            db.execute("INSERT INTO quality_jobs VALUES(9, NULL, 'failed', 3, 0)")
            db.execute("INSERT INTO quality_receipts VALUES(3, 8, '{}')")
        code, out = self.run_script("figures by")
        lines = out.splitlines()
        self.assertEqual((code, lines[0]), (0, "workspace 1 schedule on Quality page viewers policy copy unknown"))
        self.assertEqual([line.split()[0] for line in lines[1:-1]], list("98765432"))
        self.assertEqual([line.split(" | idle check ")[0] for line in lines[1:4]], [
            "  9 2026-12-25T02:09 | report read 7  | figures by none | job failed 3 | next visit none",
            "  8 2026-12-25T02:08 | report none   | figures by none | job none 0 | next visit none",
            "  7 2026-12-25T02:07 | report read 7  | figures by none | job none 0 | next visit none"])
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("DELETE FROM quality_runs WHERE run_id > 1")
            db.execute("DELETE FROM quality_jobs WHERE run_id > 1")
        self.assertEqual(self.run_script("figures by")[1].splitlines()[1].split(" | idle check ")[0],
                         "  1 2026-12-25T01:02 | report read 7  | figures by scan-2 | job done 0"
                         " | next visit 2026-12-25T07:08")

    def test_the_security_check_says_why_the_idle_check_reads_no_report(self):
        """The conditions of the application's own question (`late._target`), one analysis each. That they are those of
        the build, only a run in the image shows."""
        sources = {"impl_repo_url": "https://private.example/r", "spec_repo_url": "s", "impl_branch": "main"}
        inputs, own = {"ci": {}}, {"ci": {}, "profile": "x"}
        cases = (  # hours since its end, commit, past date, stored inputs, job, tries, reconstructed, branch; answer
            (3, "a", None, inputs, "done", 0, 0, "main", "yes"),
            (3, "b", None, None, "done", 0, 1, "main", "no: no inputs stored"),
            (3, "c", "2026-01-01", inputs, "done", 0, 0, "main", "no: as of a past date"),
            (3, "d", None, own, None, 0, 0, "main", "no: has a report of its own from CI"),
            (3, "e", None, {}, "done", 0, 0, "main", "no: no CI inventory"),
            (32 * 24, "f", None, inputs, "done", 0, 0, "main", "no: over 31 days old"),
            (0.5, "g", None, inputs, "done", 0, 0, "main", "no: ended under an hour ago"),
            (3, "h", None, inputs, "failed", 3, 0, "main", "no: job not done"),
            (3, "i", None, inputs, "done", 0, 0, "old", "no: repository settings changed"),
            (4, "j", None, inputs, "done", 0, 0, "main", "no: newer analysis of the same code"),
            (3, "j", None, inputs, "done", 0, 0, "main", "yes"),
            # A newer one that the idle check does not take leaves the older one of its commit.
            (4, "k", None, inputs, "done", 0, 0, "main", "yes"),
            (3, "k", None, inputs, "queued", 0, 0, "main", "no: job not done"),
            # Neither inputs nor a calculation: not listed.
            (3, "l", None, None, None, 0, 0, "main", None))
        with closing(sqlite3.connect(self.live)) as db, db:
            db.executescript("""
                DROP TABLE runs; CREATE TABLE runs(id INTEGER PRIMARY KEY, finished_at, as_of, manifest_json);
                CREATE TABLE settings(class, json); CREATE TABLE scheduler_state(id, cron);
                INSERT INTO scheduler_state VALUES(1, '0 6 * * 0');
                CREATE TABLE page_access(page, mode); INSERT INTO page_access VALUES('quality', 'admins');
                CREATE TABLE quality_runs(run_id, provenance); CREATE TABLE quality_receipts(id, run_id, inputs);
                CREATE TABLE quality_jobs(run_id, published, state, attempts, reconstructed);
                CREATE TABLE quality_collections(id, provenance); CREATE TABLE quality_poll(run_id, next_at);""")
            db.execute("INSERT INTO settings VALUES('sources', ?)", (json.dumps(sources),))

        def answers(chosen):
            with closing(sqlite3.connect(self.live)) as db, db:
                for table in ("runs", "quality_runs", "quality_jobs"):
                    db.execute(f"DELETE FROM {table}")
                for run, (hours, commit, past, stored, job, tries, rebuilt, branch, _) in enumerate(chosen, 1):
                    end = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
                    manifest = {"impl_head": commit, "settings": {"sources": {**sources, "impl_branch": branch}}}
                    db.execute("INSERT INTO runs VALUES(?, ?, ?, ?)", (run, end, past, json.dumps(manifest)))
                    if stored is not None:
                        db.execute("INSERT INTO quality_runs VALUES(?, ?)", (run, json.dumps(stored)))
                    if job:
                        db.execute("INSERT INTO quality_jobs VALUES(?, NULL, ?, ?, ?)", (run, job, tries, rebuilt))
            code, out = self.run_script("figures by")
            self.assertEqual((code, "private" in out), (0, False), out)
            return [line.split(" | idle check ")[1] for line in reversed(out.splitlines()[1:-1])]

        for part in (cases[:8], cases[8:]):  # eight are listed at most
            self.assertEqual(answers(part), [case[-1] for case in part if case[-1]])
        yes, final = cases[0], cases[4]
        for change, reason in (("UPDATE scheduler_state SET cron=''", "no: schedule off"),
                               ("UPDATE page_access SET mode='off'", "no: Quality page off")):
            with closing(sqlite3.connect(self.live)) as db, db:
                db.execute(change)
            self.assertEqual(answers((yes, final)), [reason, "no: no CI inventory"])
        # Each reason has its reading on the page.
        book = (base.REPO / "docs/runbooks/specpulse-hosted.md").read_text(encoding="utf-8")
        for reason in {case[-1] for case in cases if case[-1]} | {"no: schedule off", "no: Quality page off"}:
            self.assertIn(f"`{reason.removeprefix('no: ')}`" if reason != "yes" else "`idle check yes`", book)

    def test_the_security_check_counts_a_workspace_that_it_cannot_read(self):
        (self.root / "data/workspaces/sp-0").mkdir()
        self.live.unlink()
        shutil.copy(self.identity, self.live)
        self.assertEqual(self.run_script("figures by"), (1, (
            "workspace 1 cannot be read: OperationalError\nworkspace 2 cannot be read: OperationalError\n"
            "workspaces read: 0 could not be read: 2 \n")))
        shutil.rmtree(self.root / "data/workspaces")
        self.assertEqual(self.run_script("figures by"),
                         (1, "workspaces read: 0 could not be read: 0 NO WORKSPACE FOUND\n"))

    def test_the_reading_checks_open_each_database_read_only(self):
        book = (base.REPO / "docs/runbooks/specpulse-hosted.md").read_text(encoding="utf-8")
        scripts = [m[2] for m in re.finditer(r"(?ms)^( *)K exec -i [^\n]*<<'PY'\n(.*?)^\1PY$", book)]
        (security,) = [s for s in scripts if "figures by" in s]
        (questions,) = [s for s in scripts if "QUESTIONS all answered:" in s]
        self.assertEqual(re.findall(r"\bconnect\w*\((.*)\)\) as db", security),
                         ['(ws / "app.db").as_uri() + "?mode=ro", uri=True'])
        self.assertEqual(re.findall(r"\bconnect\w*\(", questions), ["connect_read_only("])
        (stalled,) = [s for s in scripts if "opened by the scheduler:" in s]
        self.assertEqual(re.findall(r"\bconnect\w*\((.*)\)\) as db", stalled), [
            '"file:/control/identity.db?mode=ro", uri=True', '(ws / "app.db").as_uri() + "?mode=ro", uri=True'])
        for script in (security, questions, stalled):
            self.assertIsNone(re.search(r"(?i)\b(insert|update|delete|create|drop|alter|pragma|commit)\b", script))

    def test_the_resume_acts_on_the_one_workspace_with_the_mark(self):
        self.stub('echo "$@"')
        (self.root / "data/workspaces/sp-0").mkdir()
        mark = hashlib.sha256(b"sp-a").hexdigest()[:12]
        self.assertEqual(self.run_script('"work", "resume"', mark), (0, f"work resume --db {self.live}\n"))
        code, out = self.run_script('"work", "resume"', "0" * 12)
        self.assertEqual((code, out[:20]), (1, "REFUSED: 0 workspace"))

    def test_the_listing_names_every_restore_point_and_nothing_in_it(self):
        self.assertEqual(self.run_script("restore points in all"), (0, "restore points in all, MiB 0\n"))
        sizes = {"data/.pre-roll-20261220-73d75774": 2, "data/.pre-roll-20261224-84756564": 1,
                 "control/.pre-roll-20261224-534a11a7": 1}
        for path, size in sizes.items():
            (self.root / path).mkdir()
            (self.root / path / "sp-a.db").write_bytes(bytes(size << 20))
        lines = [f"{self.root}/{path} MiB {size}" for path, size in sizes.items()] + ["restore points in all, MiB 4"]
        self.assertEqual(self.run_script("restore points in all"), (0, "\n".join(lines) + "\n"))

    def migrated(self, name):
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("INSERT INTO schema_migrations VALUES(?)", (name,))

    def stub(self, answer):
        path = self.root / "bin/specpulse"
        path.write_text(f"#!/bin/sh\n{answer}\n")
        path.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
