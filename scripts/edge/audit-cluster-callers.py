#!/usr/bin/env python3
"""Audit: every in-cluster caller of an edge cluster_access host can reach the edge proxy.

Pods resolve the cluster_access hosts (kubernetes/edge/lan-hosts.json `cluster_hosts`: router, relay) to the edge VIP
(Talos static hosts, ADR 0040 amendment 2026-12-08). A pod whose namespace restricts egress then needs a grant to the
edge-proxy pods on 8443 (kubernetes/apps/apps/edge/proxy/cluster-egress.yaml); without one its calls time out. That
is how the Strive Assistant failed on 2026-12-08 20:03Z.

A caller = a Deployment/StatefulSet/DaemonSet/CronJob/Job/bare Pod whose pod spec, or a ConfigMap it mounts or loads
with envFrom, names a cluster_access host. hostNetwork callers are flagged too (they reach the VIP with a node IP,
which the edge refuses). Pods with a hostAliases entry for the host are skipped (they do not use the VIP).

    python scripts/edge/audit-cluster-callers.py                 # live cluster (kubectl --context admin@ai)
    python scripts/edge/audit-cluster-callers.py --from-dir DIR  # workloads.json, configmaps.json, netpols.json
Exit 0: every caller reaches the edge. Exit 1: at least one BLOCKED caller (listed). Exit 2: usage or kubectl error.
Never reads Secret values.
"""
import argparse
import fnmatch
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
LAN_HOSTS = ROOT / "kubernetes/edge/lan-hosts.json"
IGNORE_FILE = pathlib.Path(__file__).with_name("cluster-callers-ignore.txt")


def load_ignore(path=IGNORE_FILE):
    """namespace/name entries that name a host in config but never call it (one per line, `#` comments)."""
    if not path.exists():
        return set()
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""}


def kubectl_json(context, *args):
    out = subprocess.run(["kubectl", "--context", context, *args, "-o", "json"], capture_output=True, text=True,
                         encoding="utf-8")
    if out.returncode != 0:
        raise SystemExit(f"kubectl {' '.join(args)} failed: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def pod_template(obj):
    kind = obj.get("kind")
    if kind == "Pod":
        return obj
    if kind == "CronJob":
        return obj["spec"]["jobTemplate"]["spec"]["template"]
    return obj["spec"]["template"]


def selector_matches(selector, labels):
    selector = selector or {}
    for k, v in (selector.get("matchLabels") or {}).items():
        if labels.get(k) != v:
            return False
    for e in selector.get("matchExpressions") or []:
        k, op, vals = e["key"], e["operator"], e.get("values") or []
        if op == "In" and labels.get(k) not in vals:
            return False
        if op == "NotIn" and labels.get(k) in vals:
            return False
        if op == "Exists" and k not in labels:
            return False
        if op == "DoesNotExist" and k in labels:
            return False
    return True


def rule_reaches_edge(rule):
    """An egress rule that admits the edge-proxy pods on 8443 (or any destination on 8443 / any port)."""
    ports = [p.get("port") for p in rule.get("ports") or []]
    port_ok = not ports or 8443 in ports or "8443" in ports
    if not port_ok:
        return False
    to = rule.get("to")
    if not to:  # no `to`: any destination
        return True
    for peer in to:
        ns = (peer.get("namespaceSelector") or {})
        if ns == {} and "namespaceSelector" in peer:  # every namespace
            return True
        if (ns.get("matchLabels") or {}).get("kubernetes.io/metadata.name") == "edge":
            pod = peer.get("podSelector")
            if pod is None or selector_matches(pod, {"app.kubernetes.io/name": "edge-proxy"}):
                return True
    return False


def proxied_hosts(spec, hosts, cms=None, ns=None):
    """Hosts that every container naming them reaches through HTTPS_PROXY (set, and NO_PROXY not covering the host).
    Only containers that name the host count (in their own spec or an envFrom ConfigMap); a pod-level ConfigMap volume
    counts for every container."""
    cms = cms or {}
    vol_text = "".join(cms.get((ns, v["configMap"]["name"]), "") for v in spec.get("volumes") or [] if v.get("configMap"))
    out = set()
    for host in hosts:
        users = []
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            text = json.dumps(c) + vol_text + "".join(
                cms.get((ns, ef["configMapRef"]["name"]), "") for ef in c.get("envFrom") or [] if ef.get("configMapRef"))
            if host in text:
                users.append(c)
        if not users:
            continue
        def via_proxy(c):
            env = {e["name"].upper(): (e.get("value") or "") for e in c.get("env") or []}
            if not env.get("HTTPS_PROXY"):
                return False
            no_proxy = [x.strip().lstrip(".") for x in env.get("NO_PROXY", "").split(",") if x.strip()]
            return not any(host == n or host.endswith("." + n) or n == "*" for n in no_proxy)
        if all(via_proxy(c) for c in users):
            out.add(host)
    return out


def audit(workloads, configmaps, netpols, hosts):
    """Return [(namespace, kind, name, host, status, why)]; status OK|BLOCKED."""
    host_rx = re.compile(r"\b(" + "|".join(re.escape(h) for h in hosts) + r")\b")
    cms = {(c["metadata"]["namespace"], c["metadata"]["name"]): json.dumps(c.get("data") or {}) for c in configmaps}
    pols = [p for p in netpols if "Egress" in (p["spec"].get("policyTypes") or [])]
    rows = []
    for w in workloads:
        if w.get("kind") == "Pod" and (w["metadata"].get("ownerReferences") or []):
            continue  # owned pods are covered by their controller
        if w.get("kind") == "Job" and (w["metadata"].get("ownerReferences") or []):
            continue  # CronJob children are covered by the CronJob
        ns, name = w["metadata"]["namespace"], w["metadata"]["name"]
        tpl = pod_template(w)
        spec = tpl.get("spec") or {}
        labels = (tpl.get("metadata") or {}).get("labels") or {}
        text = json.dumps(spec)
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            for ef in c.get("envFrom") or []:
                ref = ef.get("configMapRef")
                if ref and (ns, ref["name"]) in cms:
                    text += cms[(ns, ref["name"])]
        for v in spec.get("volumes") or []:
            ref = v.get("configMap")
            if ref and (ns, ref["name"]) in cms:
                text += cms[(ns, ref["name"])]
        found = sorted(set(m.group(1) for m in host_rx.finditer(text)))
        aliased = json.dumps(spec.get("hostAliases") or [])
        proxied = proxied_hosts(spec, found, cms, ns)
        for host in found:
            if host in aliased:
                continue
            if host in proxied:
                rows.append((ns, w["kind"], name, host, "OK", "via HTTPS_PROXY (its own DNS is not used)"))
                continue
            if spec.get("hostNetwork"):
                rows.append((ns, w["kind"], name, host, "BLOCKED", "hostNetwork: reaches the VIP with a node IP"))
                continue
            selecting = [p for p in pols if p["metadata"]["namespace"] == ns
                         and selector_matches(p["spec"].get("podSelector"), labels)]
            if not selecting:
                rows.append((ns, w["kind"], name, host, "OK", "no egress policy"))
            elif any(rule_reaches_edge(r) for p in selecting for r in p["spec"].get("egress") or []):
                rows.append((ns, w["kind"], name, host, "OK", "granted"))
            else:
                rows.append((ns, w["kind"], name, host, "BLOCKED",
                             "egress restricted, no rule to edge-proxy:8443 (" +
                             ", ".join(p["metadata"]["name"] for p in selecting) + ")"))
    return sorted(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--context", default="admin@ai")
    ap.add_argument("--from-dir", type=pathlib.Path, help="read workloads.json, configmaps.json, netpols.json")
    ap.add_argument("--hosts", nargs="*", help="override the cluster_access hosts (default: lan-hosts.json)")
    ap.add_argument("--ignore", action="append", default=[],
                    help="namespace/name to skip: names the host in config but never calls it (repeatable)")
    args = ap.parse_args(argv)
    hosts = args.hosts or json.loads(LAN_HOSTS.read_text(encoding="utf-8")).get("cluster_hosts") or []
    if not hosts:
        print("no cluster_access hosts: nothing to audit")
        return 0
    if args.from_dir:
        load = lambda n: json.loads((args.from_dir / n).read_text(encoding="utf-8"))["items"]  # noqa: E731
        workloads, configmaps, netpols = load("workloads.json"), load("configmaps.json"), load("netpols.json")
    else:
        workloads = kubectl_json(args.context, "get", "deploy,sts,ds,cronjob,job,pod", "-A")["items"]
        configmaps = kubectl_json(args.context, "get", "configmap", "-A")["items"]
        netpols = kubectl_json(args.context, "get", "networkpolicy", "-A")["items"]
    ignore = load_ignore() | set(args.ignore)
    rows = [r for r in audit(workloads, configmaps, netpols, hosts)
            if not any(fnmatch.fnmatchcase(f"{r[0]}/{r[2]}", pat) for pat in ignore)]
    for r in rows:
        print("{:<8} {}/{} {} -> {}  ({})".format(r[4], r[0], r[2], r[1], r[3], r[5]))
    blocked = [r for r in rows if r[4] == "BLOCKED"]
    print(f"{len(rows)} caller(s) of {', '.join(hosts)}; {len(blocked)} blocked")
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
