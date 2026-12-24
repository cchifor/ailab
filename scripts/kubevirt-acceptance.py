#!/usr/bin/env python3
"""Post-install acceptance for the Flux KubeVirt install (ADR 0049). Read-only: `kubectl --context admin@ai get` only.

The gate before the first VM (docs/runbooks/relay-worker-kubevirt-feasibility.md, "Flux install: operator gates").
It checks what the manifests cannot prove offline (scripts/tests/test_kubevirt_flux.py proves the static part):

  - the KubeVirt CR is Deployed and Available, at the pinned version;
  - exactly the expected Deployments exist, and each one's ready pods sit on distinct control-plane nodes, none on
    the relay-worker pool or an agent node;
  - virt-api is Available, with every replica ready, and its aggregated APIService (subresources.kubevirt.io) is
    Available;
  - virt-api-pdb is the only PDB over virt-api, has minAvailable = replicas - 1, and allows at least one disruption;
  - virt-handler runs only on relay-worker-1 (192.168.0.52);
  - every image in the namespace is a registry.chifor.me/kubevirt digest;
  - and it records the pods/eviction webhooks' failurePolicy and timeoutSeconds (record F4).

virt-exportproxy is expected: v1.9.1 deploys it unconditionally (VMExport has no feature gate any more), on the
control-plane nodes like virt-api.

    python3 scripts/kubevirt-acceptance.py [--kubeconfig PATH] [--json]

Exit 0: every check passes. 1: a check failed. 2: none failed, but a query failed or returned something unreadable
(unknown), never a pass.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

CONTEXT = "admin@ai"
NAMESPACE = "kubevirt"
KUBEVIRT_VERSION = "v1.9.1"
POOL_NODE, POOL_NODE_IP = "relay-worker-1", "192.168.0.52"
CP = "node-role.kubernetes.io/control-plane"
POOL, AGENT = "ailab.io/relay-worker-pool", "ailab.io/agent-pool"
# name -> replicas: kubevirt-cr-patch.yaml infra.replicas for the three infra Deployments, upstream's 2 for the operator.
EXPECTED_DEPLOYMENTS = {"virt-operator": 2, "virt-api": 3, "virt-controller": 3, "virt-exportproxy": 3}
MIRRORED = re.compile(r"^registry\.chifor\.me/kubevirt/[a-z0-9-]+@sha256:[0-9a-f]{64}$")
SUBRESOURCES_GROUP = "subresources.kubevirt.io"

# name -> kubectl argv, appended to `kubectl --context admin@ai`. `get` only, and never a Secret.
QUERIES: dict[str, list[str]] = {
    "nodes": ["get", "nodes", "-o", "json"],
    "kubevirt": ["get", "kubevirts.kubevirt.io", "-n", NAMESPACE, "-o", "json"],
    "deployments": ["get", "deployments", "-n", NAMESPACE, "-o", "json"],
    "daemonsets": ["get", "daemonsets", "-n", NAMESPACE, "-o", "json"],
    "pods": ["get", "pods", "-n", NAMESPACE, "-o", "json"],
    "pdbs": ["get", "poddisruptionbudgets", "-n", NAMESPACE, "-o", "json"],
    "apiservices": ["get", "apiservices", "-o", "json"],
    "validating_webhooks": ["get", "validatingwebhookconfigurations", "-o", "json"],
    "mutating_webhooks": ["get", "mutatingwebhookconfigurations", "-o", "json"],
}

PASS, FAIL, UNKNOWN, INFO = "PASS", "FAIL", "UNKNOWN", "INFO"


def check_argv(argv: list[str]) -> None:
    if argv[:1] != ["get"] or any("secret" in a.lower() for a in argv):
        raise ValueError(f"refusing a query that is not a read-only get: {argv}")


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)


def collect(kubeconfig: str | None = None, run=_run) -> dict:
    """Every query's parsed JSON, or the reason it has none. Nothing is written anywhere."""
    base = ["kubectl"] + (["--kubeconfig", kubeconfig] if kubeconfig else []) + ["--context", CONTEXT]
    snap = {}
    for name, argv in QUERIES.items():
        check_argv(argv)
        try:
            proc = run(base + argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            snap[name] = {"ok": False, "error": type(exc).__name__}
            continue
        if proc.returncode != 0:
            snap[name] = {"ok": False, "error": f"kubectl exit {proc.returncode}: {proc.stderr.strip()[:200]}"}
            continue
        try:
            snap[name] = {"ok": True, "data": json.loads(proc.stdout)}
        except ValueError:
            snap[name] = {"ok": False, "error": "unreadable JSON"}
    return snap


def _items(snap: dict, name: str) -> list | None:
    entry = snap.get(name) or {}
    if not entry.get("ok"):
        return None
    items = (entry.get("data") or {}).get("items")
    return items if isinstance(items, list) else None


def _condition(obj: dict, kind: str) -> str | None:
    for c in (obj.get("status") or {}).get("conditions") or []:
        if c.get("type") == kind:
            return c.get("status")
    return None


def _ready(pod: dict) -> bool:
    status = pod.get("status") or {}
    return (not pod["metadata"].get("deletionTimestamp") and status.get("phase") == "Running"
            and _condition(pod, "Ready") == "True")


def evaluate(snap: dict) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    def unknown(name, *queries):
        out.append((UNKNOWN, name, "query failed: " + ", ".join(
            f"{q} ({(snap.get(q) or {}).get('error', 'missing')})" for q in queries if _items(snap, q) is None)))

    nodes_list = _items(snap, "nodes")
    nodes = {n["metadata"]["name"]: n for n in nodes_list or []}
    labels = {name: n["metadata"].get("labels") or {} for name, n in nodes.items()}

    def is_cp(node):
        return CP in labels.get(node, {})

    def is_pool(node):
        return labels.get(node, {}).get(POOL) == "true"

    def is_agent(node):
        return labels.get(node, {}).get(AGENT) == "true"

    # The KubeVirt CR.
    crs = _items(snap, "kubevirt")
    if crs is None:
        unknown("kubevirt.deployed", "kubevirt")
    else:
        status = [((k.get("status") or {}).get("phase"), _condition(k, "Available"),
                   (k.get("status") or {}).get("observedKubeVirtVersion")) for k in crs]
        ok = status == [("Deployed", "True", KUBEVIRT_VERSION)]
        out.append((PASS if ok else FAIL, "kubevirt.deployed", f"{status} (want one CR: Deployed, Available, "
                                                               f"{KUBEVIRT_VERSION})"))

    # The Deployments and their pods.
    deployments, pods = _items(snap, "deployments"), _items(snap, "pods")
    if deployments is None or pods is None or nodes_list is None:
        unknown("deployments", "deployments", "pods", "nodes")
    else:
        found = {d["metadata"]["name"]: (d.get("spec") or {}).get("replicas") for d in deployments}
        out.append((PASS if found == EXPECTED_DEPLOYMENTS else FAIL, "deployments.expected",
                    f"{dict(sorted(found.items()))} (want {EXPECTED_DEPLOYMENTS})"))
        for name, replicas in EXPECTED_DEPLOYMENTS.items():
            ready = [p for p in pods if (p["metadata"].get("labels") or {}).get("kubevirt.io") == name and _ready(p)]
            where = sorted((p.get("spec") or {}).get("nodeName") or "" for p in ready)
            bad = [n for n in where if not is_cp(n) or is_pool(n) or is_agent(n)]
            ok = len(where) == replicas and len(set(where)) == len(where) and not bad
            out.append((PASS if ok else FAIL, f"placement.{name}",
                        f"ready on {where} (want {replicas} distinct control-plane nodes"
                        + (f"; not a control-plane node: {bad}" if bad else "") + ")"))
        for p in pods:
            node = (p.get("spec") or {}).get("nodeName")
            if node and is_agent(node):
                out.append((FAIL, "agent_nodes.untouched", f"{p['metadata']['name']} on agent node {node}"))
            if node and is_pool(node) and (p["metadata"].get("labels") or {}).get("kubevirt.io") != "virt-handler":
                out.append((FAIL, "pool.handler_only", f"{p['metadata']['name']} on the pool node {node}"))

        # virt-api: the eviction webhooks and the aggregated API.
        api = [d for d in deployments if d["metadata"]["name"] == "virt-api"]
        if api:
            (api,) = api
            want = (api.get("spec") or {}).get("replicas")
            ready = (api.get("status") or {}).get("readyReplicas")
            ok = _condition(api, "Available") == "True" and want and ready == want
            out.append((PASS if ok else FAIL, "virt-api.available", f"Available={_condition(api, 'Available')}, "
                                                                     f"ready {ready}/{want}"))
        else:
            out.append((FAIL, "virt-api.available", "no virt-api Deployment"))

    services = _items(snap, "apiservices")
    if services is None:
        unknown("virt-api.apiservice", "apiservices")
    else:
        mine = [(s["metadata"]["name"], _condition(s, "Available")) for s in services
                if (s.get("spec") or {}).get("group") == SUBRESOURCES_GROUP]
        ok = bool(mine) and all(a == "True" for _, a in mine)
        out.append((PASS if ok else FAIL, "virt-api.apiservice", f"{mine} (want every {SUBRESOURCES_GROUP} "
                                                                  f"APIService Available)"))

    # The PodDisruptionBudget virt-operator creates.
    pdbs = _items(snap, "pdbs")
    if pdbs is None or deployments is None:
        unknown("pdb.virt-api", "pdbs", "deployments")
    else:
        over_api = [b for b in pdbs if ((b.get("spec") or {}).get("selector") or {}).get("matchLabels", {})
                    .get("kubevirt.io") == "virt-api"]
        want = next(((d.get("spec") or {}).get("replicas") for d in deployments
                     if d["metadata"]["name"] == "virt-api"), None)
        if [b["metadata"]["name"] for b in over_api] != ["virt-api-pdb"] or want is None:
            out.append((FAIL, "pdb.virt-api", f"PDBs over virt-api: {[b['metadata']['name'] for b in over_api]} "
                                              f"(want exactly virt-api-pdb)"))
        else:
            (pdb,) = over_api
            minimum = pdb["spec"].get("minAvailable")
            allowed = (pdb.get("status") or {}).get("disruptionsAllowed")
            ok = minimum == want - 1 and isinstance(allowed, int) and allowed >= 1
            out.append((PASS if ok else FAIL, "pdb.virt-api", f"minAvailable {minimum} (want {want - 1}), "
                                                              f"disruptionsAllowed {allowed} (want >= 1)"))

    # virt-handler: the relay-worker pool only.
    daemonsets = _items(snap, "daemonsets")
    if daemonsets is None or pods is None or nodes_list is None:
        unknown("virt-handler.pool_only", "daemonsets", "pods", "nodes")
    else:
        handler = [d for d in daemonsets if d["metadata"]["name"] == "virt-handler"]
        where = sorted({(p.get("spec") or {}).get("nodeName") or "" for p in pods
                        if (p["metadata"].get("labels") or {}).get("kubevirt.io") == "virt-handler"})
        ip = next((a.get("address") for a in (nodes.get(POOL_NODE, {}).get("status") or {}).get("addresses") or []
                   if a.get("type") == "InternalIP"), None)
        status = (handler[0].get("status") or {}) if handler else {}
        ok = (len(handler) == 1 and where == [POOL_NODE] and ip == POOL_NODE_IP and is_pool(POOL_NODE)
              and status.get("desiredNumberScheduled") == 1 and status.get("numberReady") == 1)
        out.append((PASS if ok else FAIL, "virt-handler.pool_only",
                    f"DaemonSets {len(handler)}, pods on {where}, {POOL_NODE} InternalIP {ip}, desired "
                    f"{status.get('desiredNumberScheduled')} ready {status.get('numberReady')} (want 1 on "
                    f"{POOL_NODE} {POOL_NODE_IP})"))

    # Images: digests through the mirror, never a tag.
    if pods is not None:
        images = sorted({c.get("image", "") for p in pods for key in ("containers", "initContainers")
                         for c in (p.get("spec") or {}).get(key) or []})
        bad = [i for i in images if not MIRRORED.match(i)]
        out.append((PASS if images and not bad else FAIL, "images.mirrored_digests",
                    f"{len(images)} images" + (f"; not a registry.chifor.me/kubevirt digest: {bad}" if bad else "")))
    else:
        unknown("images.mirrored_digests", "pods")

    # The pods/eviction webhooks (record F4): recorded, and they must exist.
    hooks = []
    unreadable = [q for q in ("validating_webhooks", "mutating_webhooks") if _items(snap, q) is None]
    for q in ("validating_webhooks", "mutating_webhooks"):
        for config in _items(snap, q) or []:
            for hook in config.get("webhooks") or []:
                service = (hook.get("clientConfig") or {}).get("service") or {}
                evicts = any("pods/eviction" in (r.get("resources") or []) for r in hook.get("rules") or [])
                if evicts and service.get("namespace") == NAMESPACE:
                    hooks.append((config["metadata"]["name"], hook.get("name"), hook.get("failurePolicy"),
                                  hook.get("timeoutSeconds")))
    for config, name, policy, timeout in hooks:
        out.append((INFO, "eviction_webhook", f"{config}/{name}: failurePolicy {policy}, timeoutSeconds "
                                              f"{timeout if timeout is not None else 'unset (API default 10)'}"))
    if unreadable:
        unknown("eviction_webhooks", *unreadable)
    else:
        out.append((PASS if hooks else FAIL, "eviction_webhooks", f"{len(hooks)} pods/eviction webhook(s) served "
                                                                  f"from {NAMESPACE} (want at least one, F4)"))
    return out


def exit_code(results: list[tuple[str, str, str]]) -> int:
    states = {s for s, _, _ in results}
    if FAIL in states:
        return 1
    return 2 if UNKNOWN in states else 0


def main(argv: list[str] | None = None, run=_run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--kubeconfig")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = evaluate(collect(args.kubeconfig, run))
    if args.json:
        print(json.dumps([{"status": s, "check": c, "detail": d} for s, c, d in results], indent=2))
    else:
        for s, c, d in results:
            print(f"{s:8} {c}: {d}")
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
