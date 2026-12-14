#!/usr/bin/env python3
"""Audit: every in-cluster caller of an edge cluster_access host can reach the edge proxy.

Pods resolve the node-pinned hosts (kubernetes/edge/lan-hosts.json `cluster_hosts`: router, relay) to the edge VIP
(Talos static hosts, ADR 0040 amendment 2026-12-08). The other hosts that admit the cluster tier (`cluster_access_hosts`
not in `cluster_hosts`, amendment 2026-12-14) reach the VIP only from pods whose hostAliases map them to it, so only
those pods are their callers. Cilium's socket load balancing turns a connect to the VIP into a
connect to an edge-proxy pod on 8443, so a pod whose egress is restricted (a Kubernetes NetworkPolicy of type Egress,
or a CiliumNetworkPolicy / CiliumClusterwideNetworkPolicy with egress rules) needs a rule that admits the edge-proxy
pods on TCP 8443 (kubernetes/apps/apps/edge/proxy/cluster-egress.yaml). Without one its calls time out: the Strive
Assistant failed that way on 2026-12-08 20:03Z.

A caller is a Deployment, StatefulSet, DaemonSet, ReplicaSet, CronJob, Job or Pod whose pod spec, or a ConfigMap it
loads (envFrom, env valueFrom.configMapKeyRef, a configMap volume), names a cluster_access host. Pods and Jobs owned
by a built-in controller are covered by that controller; pods owned by anything else (operators) are audited
themselves. A pod whose hostAliases map the host to another address does not use the VIP; one that maps it to the VIP
does, and is audited. A restricted pod with no grant whose containers
naming the host all set HTTPS_PROXY (NO_PROXY not covering it) is reported OK "via HTTPS_PROXY": an assumption that its
client honours the variable (Node's fetch, for one, does not by default), so a direct grant always takes precedence. hostNetwork callers are BLOCKED: they reach the VIP with a node IP, which the edge refuses.

Conservative on purpose: an ipBlock / toCIDR / toFQDNs rule never counts as a grant (the policy sees the edge-proxy pod
IP, not the VIP), so the audit can report a false BLOCKED but should not report a false OK.

    python scripts/edge/audit-cluster-callers.py                 # live cluster (kubectl --context admin@ai)
    python scripts/edge/audit-cluster-callers.py --from-dir DIR  # workloads.json, configmaps.json, netpols.json,
                                                                 # optional ciliumpolicies.json, namespaces.json
Exit 0: every caller reaches the edge. Exit 1: at least one BLOCKED caller (listed). Exit 2: usage or kubectl error.
Never reads Secrets.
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
EDGE_NS, EDGE_DS, EDGE_PORT = "edge", "edge-proxy", 8443
# The parent a built-in controller's child is covered by.
COVERED_BY = {"Pod": {"ReplicaSet", "StatefulSet", "DaemonSet", "Job"}, "Job": {"CronJob"}, "ReplicaSet": {"Deployment"}}


def load_ignore(path=IGNORE_FILE):
    """namespace/name patterns that name a host in config but never call it (one per line, `#` comments)."""
    if not path.exists():
        return set()
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""}


def kubectl_json(context, *args):
    out = subprocess.run(["kubectl", "--context", context, *args, "-o", "json"], capture_output=True, text=True,
                         encoding="utf-8")
    if out.returncode != 0:
        # exit 2, not SystemExit(str) (= 1): a failed lookup must not read as a BLOCKED caller
        print(f"kubectl {' '.join(args)} failed: {out.stderr.strip()[:300]}", file=sys.stderr)
        raise SystemExit(2)
    return json.loads(out.stdout)


def pod_template(obj):
    kind = obj.get("kind")
    if kind == "Pod":
        return obj
    if kind == "CronJob":
        return obj["spec"]["jobTemplate"]["spec"]["template"]
    return obj["spec"]["template"]


def selector_matches(selector, labels):
    """A LabelSelector against a label map. None or {} selects everything."""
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


class Edge:
    """The destination: the edge-proxy pods' labels, their namespace's labels, and their container port names."""

    def __init__(self, workloads, ns_labels):
        self.ns_labels = ns_labels.get(EDGE_NS) or {"kubernetes.io/metadata.name": EDGE_NS}
        self.pod_labels = {"app.kubernetes.io/name": EDGE_DS}
        self.port_names = {"direct": EDGE_PORT}
        for w in workloads:
            if (w.get("kind"), w["metadata"].get("namespace"), w["metadata"].get("name")) == ("DaemonSet", EDGE_NS, EDGE_DS):
                tpl = pod_template(w)
                self.pod_labels = (tpl.get("metadata") or {}).get("labels") or self.pod_labels
                self.port_names = {p["name"]: p["containerPort"] for c in tpl["spec"].get("containers") or []
                                   for p in c.get("ports") or [] if p.get("name")}
        self.cilium_labels = cilium_label_map(self.pod_labels, EDGE_NS, self.ns_labels)

    def port_matches(self, port, end_port, protocol, protocols=("TCP",)):
        if (protocol or "TCP").upper() not in protocols:
            return False
        if port in (None, "", 0, "0"):
            return True
        if isinstance(port, str) and not port.isdigit():
            return self.port_names.get(port) == EDGE_PORT
        port = int(port)
        return port == EDGE_PORT or (end_port is not None and port <= EDGE_PORT <= int(end_port))


def k8s_rule_reaches_edge(rule, caller_ns, edge):
    """A NetworkPolicy egress rule that admits TCP to the edge-proxy pods on 8443."""
    ports = rule.get("ports") or []
    if ports and not any(edge.port_matches(p.get("port"), p.get("endPort"), p.get("protocol")) for p in ports):
        return False
    peers = rule.get("to") or []
    if not peers:  # no `to`: every destination
        return True
    for peer in peers:
        if "ipBlock" in peer:
            continue  # conservative: the policy sees the pod IP, not the VIP
        nsel, psel = peer.get("namespaceSelector"), peer.get("podSelector")
        ns_ok = (caller_ns == EDGE_NS) if nsel is None else selector_matches(nsel, edge.ns_labels)
        if ns_ok and (psel is None or selector_matches(psel, edge.pod_labels)):
            return True
    return False


def cilium_label_map(pod_labels, ns, ns_labels):
    labels = dict(pod_labels)
    labels["io.kubernetes.pod.namespace"] = ns
    labels.update({"io.cilium.k8s.namespace.labels." + k: v for k, v in (ns_labels or {}).items()})
    return labels


def cilium_selector(selector):
    """A Cilium endpoint selector with its source prefixes (k8s:, any:) stripped."""
    def strip(k):
        for p in ("k8s:", "any:"):
            if k.startswith(p):
                return k[len(p):]
        return k
    selector = selector or {}
    return {"matchLabels": {strip(k): v for k, v in (selector.get("matchLabels") or {}).items()},
            "matchExpressions": [dict(e, key=strip(e["key"])) for e in selector.get("matchExpressions") or []]}


def cilium_specs(policy):
    return [policy["spec"]] if policy.get("spec") else list(policy.get("specs") or [])


def cilium_selects(policy, spec, ns, labels):
    if policy.get("kind") == "CiliumNetworkPolicy" and policy["metadata"].get("namespace") != ns:
        return False
    return selector_matches(cilium_selector(spec.get("endpointSelector")), labels)


def cilium_rule_reaches_edge(rule, policy, edge):
    """A Cilium egress (or egressDeny) rule that covers TCP to the edge-proxy pods on 8443."""
    to_ports = rule.get("toPorts") or []
    if to_ports and not any(edge.port_matches(p.get("port"), p.get("endPort"), p.get("protocol"), ("TCP", "ANY"))
                            for tp in to_ports for p in tp.get("ports") or [{}]):
        return False
    peer_keys = {"toEndpoints", "toEntities", "toCIDR", "toCIDRSet", "toFQDNs", "toServices", "toGroups", "toNodes",
                 "toRequires"}
    if not peer_keys & set(rule):
        return True  # an L4-only rule: every destination on those ports
    if {"all", "cluster"} & set(rule.get("toEntities") or []):
        return True
    for sel in rule.get("toEndpoints") or []:
        s = cilium_selector(sel)
        if policy.get("kind") == "CiliumNetworkPolicy" and "io.kubernetes.pod.namespace" not in json.dumps(s):
            # a namespaced policy's toEndpoints without a namespace key means its own namespace
            if policy["metadata"].get("namespace") != EDGE_NS:
                continue
        if selector_matches(s, edge.cilium_labels):
            return True
    return False  # toCIDR / toFQDNs / toServices: conservative


def resolve_env(c, ns, cm_data):
    """name -> value for a container's env, with configMapKeyRef values resolved (secretKeyRef never read)."""
    env = {}
    for e in c.get("env") or []:
        ref = (e.get("valueFrom") or {}).get("configMapKeyRef")
        env[e["name"].upper()] = str((cm_data.get((ns, ref.get("name"))) or {}).get(ref.get("key"), "")) if ref \
            else (e.get("value") or "")
    return env


def container_text(c, ns, cm_data):
    text = json.dumps(c) + json.dumps(resolve_env(c, ns, cm_data))
    for ef in c.get("envFrom") or []:
        ref = ef.get("configMapRef")
        if ref:
            text += json.dumps(cm_data.get((ns, ref["name"])) or {})
    return text


def proxied_hosts(spec, hosts, cm_data, ns):
    """Hosts that every container naming them reaches through HTTPS_PROXY (set, and NO_PROXY not covering the host).
    Only containers that name the host count; a pod-level configMap volume counts for every container."""
    vol_text = "".join(json.dumps(cm_data.get((ns, v["configMap"]["name"])) or {})
                       for v in spec.get("volumes") or [] if v.get("configMap"))
    out = set()
    for host in hosts:
        users = [c for c in (spec.get("containers") or []) + (spec.get("initContainers") or [])
                 if host in container_text(c, ns, cm_data) + vol_text]
        if not users:
            continue

        def via_proxy(c):
            env = resolve_env(c, ns, cm_data)
            if not env.get("HTTPS_PROXY"):
                return False
            no_proxy = [x.strip().lstrip(".") for x in env.get("NO_PROXY", "").split(",") if x.strip()]
            return not any(host == n or host.endswith("." + n) or n == "*" for n in no_proxy)
        if all(via_proxy(c) for c in users):
            out.add(host)
    return out


def host_aliases(spec):
    """hostname -> the address the pod's hostAliases give it (the first entry wins, as in /etc/hosts)."""
    out = {}
    for a in spec.get("hostAliases") or []:
        for name in a.get("hostnames") or []:
            out.setdefault(name, a.get("ip"))
    return out


def audit(workloads, configmaps, netpols, hosts, cilium_policies=(), ns_labels=None, alias_only=(), vip=None):
    """Return [(namespace, kind, name, host, status, why)]; status OK|BLOCKED.
    `hosts` resolve to the VIP for every pod; `alias_only` hosts only for pods whose hostAliases map them to `vip`.
    Without `vip`, any hostAliases entry for a host takes the pod off the VIP."""
    ns_labels = ns_labels or {}
    edge = Edge(workloads, ns_labels)
    alias_only = set(alias_only) - set(hosts)
    host_rx = re.compile(r"\b(" + "|".join(re.escape(h) for h in [*hosts, *sorted(alias_only)]) + r")\b")
    cm_data = {(c["metadata"]["namespace"], c["metadata"]["name"]): (c.get("data") or {}) for c in configmaps}
    k8s_pols = [p for p in netpols if "Egress" in (p["spec"].get("policyTypes") or [])]
    rows = []
    for w in workloads:
        kind = w.get("kind")
        owners = {o.get("kind") for o in w["metadata"].get("ownerReferences") or []}
        if owners & COVERED_BY.get(kind, set()):
            continue
        if kind == "Pod" and (w.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
            continue
        ns, name = w["metadata"]["namespace"], w["metadata"]["name"]
        tpl = pod_template(w)
        spec = tpl.get("spec") or {}
        labels = (tpl.get("metadata") or {}).get("labels") or {}
        text = json.dumps(spec) + "".join(container_text(c, ns, cm_data)
                                          for c in (spec.get("containers") or []) + (spec.get("initContainers") or []))
        text += "".join(json.dumps(cm_data.get((ns, v["configMap"]["name"])) or {})
                        for v in spec.get("volumes") or [] if v.get("configMap"))
        found = sorted(set(m.group(1) for m in host_rx.finditer(text)))
        aliases = host_aliases(spec)
        proxied = proxied_hosts(spec, found, cm_data, ns)
        clabels = cilium_label_map(labels, ns, ns_labels.get(ns))
        for host in found:
            if host in aliases and (vip is None or aliases[host] != vip):
                continue  # pinned to another address: never the VIP
            if host in alias_only and aliases.get(host) != vip:
                continue  # not node-pinned and not aliased to the VIP: public DNS, not the edge's direct listener
            row = (ns, kind, name, host)
            proxy_ok = row + ("OK", "via HTTPS_PROXY, assuming its client honours it (no direct grant)")
            if spec.get("hostNetwork") and host in proxied:
                rows.append(proxy_ok)
                continue
            if spec.get("hostNetwork"):
                rows.append(row + ("BLOCKED", "hostNetwork: reaches the VIP with a node IP"))
                continue
            k8s_sel = [p for p in k8s_pols if p["metadata"]["namespace"] == ns
                       and selector_matches(p["spec"].get("podSelector"), labels)]
            cil_sel = [(p, s) for p in cilium_policies for s in cilium_specs(p)
                       if ("egress" in s or "egressDeny" in s) and cilium_selects(p, s, ns, clabels)]
            names = [p["metadata"]["name"] for p in k8s_sel] + sorted({p["metadata"]["name"] for p, _ in cil_sel})
            denied = [p["metadata"]["name"] for p, s in cil_sel
                      for r in s.get("egressDeny") or [] if cilium_rule_reaches_edge(r, p, edge)]
            if denied:
                rows.append(row + ("BLOCKED", "egressDeny covers edge-proxy:8443 (" + ", ".join(sorted(set(denied))) + ")"))
            elif not k8s_sel and not any("egress" in s for _, s in cil_sel):
                rows.append(row + ("OK", "no egress policy"))
            elif any(k8s_rule_reaches_edge(r, ns, edge) for p in k8s_sel for r in p["spec"].get("egress") or []) or \
                    any(cilium_rule_reaches_edge(r, p, edge) for p, s in cil_sel for r in s.get("egress") or []):
                rows.append(row + ("OK", "granted"))
            elif host in proxied:
                rows.append(proxy_ok)
            else:
                rows.append(row + ("BLOCKED", "egress restricted, no rule admits edge-proxy TCP 8443 (" +
                                   ", ".join(names) + ")"))
    return sorted(set(rows))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--context", default="admin@ai")
    ap.add_argument("--from-dir", type=pathlib.Path,
                    help="read workloads.json, configmaps.json, netpols.json (+ optional ciliumpolicies.json, namespaces.json)")
    ap.add_argument("--hosts", nargs="*", help="override the node-pinned hosts (default: lan-hosts.json cluster_hosts)")
    ap.add_argument("--ignore", action="append", default=[],
                    help="namespace/name pattern to skip: names the host in config but never calls it (repeatable)")
    args = ap.parse_args(argv)
    lan = json.loads(LAN_HOSTS.read_text(encoding="utf-8"))
    hosts = args.hosts or lan.get("cluster_hosts") or []
    alias_only = [] if args.hosts else [h for h in lan.get("cluster_access_hosts") or [] if h not in hosts]
    if not hosts and not alias_only:
        print("no cluster_access hosts: nothing to audit")
        return 0
    if args.from_dir:
        def load(n, required=True):
            p = args.from_dir / n
            if not p.exists() and not required:
                return []
            return json.loads(p.read_text(encoding="utf-8"))["items"]
        workloads, configmaps, netpols = load("workloads.json"), load("configmaps.json"), load("netpols.json")
        cilium, namespaces = load("ciliumpolicies.json", False), load("namespaces.json", False)
    else:
        workloads = kubectl_json(args.context, "get", "deploy,sts,ds,rs,cronjob,job,pod", "-A")["items"]
        configmaps = kubectl_json(args.context, "get", "configmap", "-A")["items"]
        netpols = kubectl_json(args.context, "get", "networkpolicy", "-A")["items"]
        cilium = kubectl_json(args.context, "get", "ciliumnetworkpolicies,ciliumclusterwidenetworkpolicies", "-A")["items"]
        namespaces = kubectl_json(args.context, "get", "namespaces")["items"]
    ns_labels = {n["metadata"]["name"]: n["metadata"].get("labels") or {} for n in namespaces}
    ignore = load_ignore() | set(args.ignore)
    rows = [r for r in audit(workloads, configmaps, netpols, hosts, cilium, ns_labels, alias_only, lan.get("vip"))
            if not any(fnmatch.fnmatchcase(f"{r[0]}/{r[2]}", pat) for pat in ignore)]
    for r in rows:
        print("{:<8} {}/{} {} -> {}  ({})".format(r[4], r[0], r[2], r[1], r[3], r[5]))
    blocked = [r for r in rows if r[4] == "BLOCKED"]
    print(f"{len(rows)} caller(s) of {', '.join([*hosts, *alias_only])}; {len(blocked)} blocked")
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
