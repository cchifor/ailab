"""scripts/edge/audit-cluster-callers.py: every in-cluster caller of a cluster_access host reaches the edge proxy."""
import importlib.util
import pathlib
import unittest

SPEC = importlib.util.spec_from_file_location(
    "audit_callers", pathlib.Path(__file__).resolve().parents[1] / "edge" / "audit-cluster-callers.py")
A = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(A)
HOSTS = ["relay.chifor.me", "router.chifor.me"]


def deploy(ns, name, labels, env=None, **spec):
    c = {"name": "c", "env": [{"name": k, "value": v} for k, v in (env or {}).items()]}
    c.update(spec.pop("container", {}))
    return {"kind": "Deployment", "metadata": {"namespace": ns, "name": name},
            "spec": {"template": {"metadata": {"labels": labels}, "spec": {"containers": [c], **spec}}}}


def egress_policy(ns, name, selector, rules):
    return {"metadata": {"namespace": ns, "name": name},
            "spec": {"podSelector": {"matchLabels": selector}, "policyTypes": ["Egress"], "egress": rules}}


PUBLIC_443 = {"ports": [{"port": 443}], "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]}
EDGE_8443 = {"ports": [{"port": 8443}], "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "edge"}},
                                                "podSelector": {"matchLabels": {"app.kubernetes.io/name": "edge-proxy"}}}]}


class Audit(unittest.TestCase):
    def run_audit(self, workloads, netpols, configmaps=()):
        return {(r[0], r[2], r[3]): (r[4], r[5]) for r in A.audit(workloads, list(configmaps), netpols, HOSTS)}

    def test_restricted_caller_without_grant_is_blocked(self):
        w = [deploy("strive", "harness", {"app": "harness"}, {"URL": "https://router.chifor.me/v1"})]
        rows = self.run_audit(w, [egress_policy("strive", "harness", {"app": "harness"}, [PUBLIC_443])])
        self.assertEqual(rows[("strive", "harness", "router.chifor.me")][0], "BLOCKED")

    def test_an_additive_grant_makes_it_ok(self):
        w = [deploy("strive", "harness", {"app": "harness"}, {"URL": "https://router.chifor.me/v1"})]
        pols = [egress_policy("strive", "harness", {"app": "harness"}, [PUBLIC_443]),
                egress_policy("strive", "grant", {"app": "harness"}, [EDGE_8443])]
        self.assertEqual(self.run_audit(w, pols)[("strive", "harness", "router.chifor.me")], ("OK", "granted"))

    def test_a_grant_for_another_workload_does_not_count(self):
        w = [deploy("strive", "harness", {"app": "harness"}, {"URL": "https://router.chifor.me/v1"})]
        pols = [egress_policy("strive", "harness", {"app": "harness"}, [PUBLIC_443]),
                egress_policy("strive", "grant", {"app": "deepagent"}, [EDGE_8443])]
        self.assertEqual(self.run_audit(w, pols)[("strive", "harness", "router.chifor.me")][0], "BLOCKED")

    def test_no_egress_policy_is_ok(self):
        w = [deploy("free", "app", {"app": "a"}, {"URL": "https://relay.chifor.me"})]
        self.assertEqual(self.run_audit(w, [])[("free", "app", "relay.chifor.me")], ("OK", "no egress policy"))

    def test_configmap_reference_is_found(self):
        w = [deploy("relay-x", "agent", {"app": "agent"}, container={"envFrom": [{"configMapRef": {"name": "cfg"}}]})]
        cms = [{"metadata": {"namespace": "relay-x", "name": "cfg"}, "data": {"config.json": '{"hub":"https://relay.chifor.me"}'}}]
        rows = self.run_audit(w, [egress_policy("relay-x", "p", {"app": "agent"}, [PUBLIC_443])], cms)
        self.assertEqual(rows[("relay-x", "agent", "relay.chifor.me")][0], "BLOCKED")

    def test_host_aliases_skip_the_vip(self):
        w = [deploy("w", "worker", {"app": "w"}, {"URL": "https://router.chifor.me"},
                    hostAliases=[{"ip": "10.96.0.41", "hostnames": ["router.chifor.me"]}])]
        self.assertEqual(self.run_audit(w, [egress_policy("w", "p", {"app": "w"}, [PUBLIC_443])]), {})

    def test_host_aliases_to_the_vip_are_audited(self):
        # an alias to the VIP itself still reaches the edge proxy, so it needs the grant like a node-pinned caller
        w = [deploy("w", "worker", {"app": "w"}, {"URL": "https://router.chifor.me"},
                    hostAliases=[{"ip": "192.168.0.51", "hostnames": ["router.chifor.me"]}])]
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(
            w, [], [egress_policy("w", "p", {"app": "w"}, [PUBLIC_443])], HOSTS, vip="192.168.0.51")}
        self.assertEqual(rows[("w", "worker", "router.chifor.me")], "BLOCKED")

    def test_alias_only_hosts_count_only_where_a_pod_aliases_them_to_the_vip(self):
        # cluster_access without cluster_dns (auth.specpulse.ai): every other pod resolves public DNS, not the VIP
        sp = "auth.specpulse.ai"
        aliased = deploy("sp", "identity", {"app": "identity"}, {"KC_HOSTNAME": f"https://{sp}"},
                         hostAliases=[{"ip": "192.168.0.51", "hostnames": [sp]}])
        named = deploy("sp", "install", {"app": "install"}, {"SP_AUTHORITY": f"https://{sp}"})
        elsewhere = deploy("sp", "other", {"app": "other"}, {"U": f"https://{sp}"},
                           hostAliases=[{"ip": "10.96.0.9", "hostnames": [sp]}])
        pols = [egress_policy("sp", p, {"app": p}, [PUBLIC_443]) for p in ("identity", "install", "other")]

        def run(extra=()):
            return {(r[0], r[2], r[3]): r[4] for r in A.audit(
                [aliased, named, elsewhere], [], pols + list(extra), HOSTS, alias_only=[sp], vip="192.168.0.51")}
        self.assertEqual(run(), {("sp", "identity", sp): "BLOCKED"})
        self.assertEqual(run([egress_policy("sp", "g", {"app": "identity"}, [EDGE_8443])]), {("sp", "identity", sp): "OK"})

    def test_main_reads_the_alias_only_hosts_from_lan_hosts(self):
        import json
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            lan = {"vip": "192.168.0.51", "hosts": [], "cluster_hosts": ["router.chifor.me"],
                   "cluster_access_hosts": ["auth.specpulse.ai", "router.chifor.me"]}
            (d / "lan.json").write_text(json.dumps(lan), encoding="utf-8")
            w = deploy("sp", "identity", {"app": "identity"},
                       hostAliases=[{"ip": "192.168.0.51", "hostnames": ["auth.specpulse.ai"]}])
            for name, items in (("workloads.json", [w]), ("configmaps.json", []),
                                ("netpols.json", [egress_policy("sp", "p", {"app": "identity"}, [PUBLIC_443])])):
                (d / name).write_text(json.dumps({"items": items}), encoding="utf-8")
            with mock.patch.object(A, "LAN_HOSTS", d / "lan.json"), mock.patch("sys.stdout"):
                self.assertEqual(A.main(["--from-dir", str(d)]), 1)  # the aliased pod has no 8443 grant

    def test_host_network_caller_is_blocked(self):
        w = [deploy("n", "agent", {"app": "a"}, {"URL": "https://router.chifor.me"}, hostNetwork=True)]
        self.assertEqual(self.run_audit(w, [])[("n", "agent", "router.chifor.me")][0], "BLOCKED")

    def test_https_proxy_caller_does_not_use_the_vip(self):
        w = [deploy("relay-s01", "slot", {"app": "s"}, {"URL": "https://relay.chifor.me", "HTTPS_PROXY": "http://10.1.2.3:30001", "NO_PROXY": "127.0.0.1,localhost"})]
        rows = self.run_audit(w, [egress_policy("relay-s01", "p", {"app": "s"}, [PUBLIC_443])])
        self.assertEqual(rows[("relay-s01", "slot", "relay.chifor.me")][0], "OK")

    def test_only_containers_naming_the_host_count_for_the_proxy_rule(self):
        w = deploy("relay-s01", "slot", {"app": "s"}, {"URL": "https://relay.chifor.me", "HTTPS_PROXY": "http://p:1"})
        w["spec"]["template"]["spec"]["containers"].append({"name": "harness", "env": [{"name": "X", "value": "y"}]})
        rows = self.run_audit([w], [egress_policy("relay-s01", "p", {"app": "s"}, [PUBLIC_443])])
        self.assertEqual(rows[("relay-s01", "slot", "relay.chifor.me")][0], "OK")

    def test_a_direct_grant_takes_precedence_over_the_proxy_assumption(self):
        w = [deploy("x", "app", {"app": "a"}, {"URL": "https://relay.chifor.me", "HTTPS_PROXY": "http://p:1"})]
        rows = self.run_audit(w, [egress_policy("x", "p", {"app": "a"}, [EDGE_8443])])
        self.assertEqual(rows[("x", "app", "relay.chifor.me")], ("OK", "granted"))

    def test_no_proxy_covering_the_host_still_needs_a_grant(self):
        w = [deploy("x", "app", {"app": "a"}, {"URL": "https://relay.chifor.me", "HTTPS_PROXY": "http://p:1", "NO_PROXY": ".chifor.me"})]
        rows = self.run_audit(w, [egress_policy("x", "p", {"app": "a"}, [PUBLIC_443])])
        self.assertEqual(rows[("x", "app", "relay.chifor.me")][0], "BLOCKED")

    def test_empty_namespace_selector_with_an_unrelated_pod_selector_is_not_a_grant(self):
        w = [deploy("s", "h", {"app": "h"}, {"URL": "https://router.chifor.me"})]
        rule = {"ports": [{"port": 8443}], "to": [{"namespaceSelector": {}, "podSelector": {"matchLabels": {"app": "other"}}}]}
        rows = self.run_audit(w, [egress_policy("s", "p", {"app": "h"}, [PUBLIC_443, rule])])
        self.assertEqual(rows[("s", "h", "router.chifor.me")][0], "BLOCKED")

    def test_edge_namespace_selector_with_an_extra_unmet_label_is_not_a_grant(self):
        w = [deploy("s", "h", {"app": "h"}, {"URL": "https://router.chifor.me"})]
        rule = {"ports": [{"port": 8443}], "to": [{"namespaceSelector": {"matchLabels": {
            "kubernetes.io/metadata.name": "edge", "team": "x"}}}]}
        rows = self.run_audit(w, [egress_policy("s", "p", {"app": "h"}, [rule])])
        self.assertEqual(rows[("s", "h", "router.chifor.me")][0], "BLOCKED")

    def test_udp_only_8443_is_not_a_grant(self):
        w = [deploy("s", "h", {"app": "h"}, {"URL": "https://router.chifor.me"})]
        rule = dict(EDGE_8443, ports=[{"port": 8443, "protocol": "UDP"}])
        rows = self.run_audit(w, [egress_policy("s", "p", {"app": "h"}, [rule])])
        self.assertEqual(rows[("s", "h", "router.chifor.me")][0], "BLOCKED")

    def test_named_port_and_port_range_are_grants(self):
        w = [deploy("s", "h", {"app": "h"}, {"URL": "https://router.chifor.me"})]
        for ports in ([{"port": "direct"}], [{"port": 8000, "endPort": 9000, "protocol": "TCP"}]):
            rows = self.run_audit(w, [egress_policy("s", "p", {"app": "h"}, [dict(EDGE_8443, ports=ports)])])
            self.assertEqual(rows[("s", "h", "router.chifor.me")], ("OK", "granted"), ports)

    def test_configmap_key_ref_is_found(self):
        c = {"env": [{"name": "ROUTER", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "url"}}}]}
        w = [deploy("s", "h", {"app": "h"}, container=c)]
        cms = [{"metadata": {"namespace": "s", "name": "cfg"}, "data": {"url": "https://router.chifor.me/v1"}}]
        rows = self.run_audit(w, [egress_policy("s", "p", {"app": "h"}, [PUBLIC_443])], cms)
        self.assertEqual(rows[("s", "h", "router.chifor.me")][0], "BLOCKED")

    def test_operator_owned_pod_is_audited_and_replicaset_owned_pod_is_not(self):
        def pod(name, owner):
            return {"kind": "Pod", "metadata": {"namespace": "r", "name": name, "ownerReferences": [{"kind": owner}]},
                    "spec": {"containers": [{"name": "c", "env": [{"name": "U", "value": "https://relay.chifor.me"}]}]},
                    "status": {"phase": "Running"}}
        rows = self.run_audit([pod("w1", "RelayWorker"), pod("rs1", "ReplicaSet")], [])
        self.assertIn(("r", "w1", "relay.chifor.me"), rows)
        self.assertNotIn(("r", "rs1", "relay.chifor.me"), rows)

    def cnp(self, ns, sel, egress=None, deny=None, kind="CiliumNetworkPolicy"):
        spec = {"endpointSelector": {"matchLabels": sel}}
        if egress is not None:
            spec["egress"] = egress
        if deny is not None:
            spec["egressDeny"] = deny
        meta = {"name": "cnp"} if kind != "CiliumNetworkPolicy" else {"name": "cnp", "namespace": ns}
        return {"kind": kind, "metadata": meta, "spec": spec}

    def test_cilium_only_egress_restriction_without_a_grant_is_blocked(self):
        w = [deploy("t", "a", {"app": "a"}, {"URL": "https://router.chifor.me"})]
        pol = self.cnp("t", {"app": "a"}, egress=[{"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [{"port": "443"}]}]}])
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(w, [], [], HOSTS, [pol])}
        self.assertEqual(rows[("t", "a", "router.chifor.me")], "BLOCKED")

    def test_cilium_to_endpoints_edge_proxy_is_a_grant_and_egress_deny_wins(self):
        w = [deploy("t", "a", {"app": "a"}, {"URL": "https://router.chifor.me"})]
        grant = {"toEndpoints": [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "edge",
                                                  "app.kubernetes.io/name": "edge-proxy"}}],
                 "toPorts": [{"ports": [{"port": "8443", "protocol": "TCP"}]}]}
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(w, [], [], HOSTS, [self.cnp("t", {"app": "a"}, egress=[grant])])}
        self.assertEqual(rows[("t", "a", "router.chifor.me")], "OK")
        pols = [self.cnp("t", {"app": "a"}, egress=[grant], deny=[{"toEntities": ["cluster"]}])]
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(w, [], [], HOSTS, pols)}
        self.assertEqual(rows[("t", "a", "router.chifor.me")], "BLOCKED")

    def test_clusterwide_policy_selects_by_namespace_label(self):
        w = [deploy("relay-x-control", "agent", {"app": "agent"}, {"URL": "https://relay.chifor.me"})]
        pol = self.cnp(None, {"k8s:io.cilium.k8s.namespace.labels.role": "control"},
                       egress=[{"toEntities": ["kube-apiserver"]}], kind="CiliumClusterwideNetworkPolicy")
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(w, [], [], HOSTS, [pol], {"relay-x-control": {"role": "control"}})}
        self.assertEqual(rows[("relay-x-control", "agent", "relay.chifor.me")], "BLOCKED")
        rows = {(r[0], r[2], r[3]): r[4] for r in A.audit(w, [], [], HOSTS, [pol], {"relay-x-control": {"role": "other"}})}
        self.assertEqual(rows[("relay-x-control", "agent", "relay.chifor.me")], "OK")

    def test_a_kubectl_failure_exits_2_not_1(self):
        from unittest import mock
        failed = mock.Mock(returncode=1, stdout="", stderr="the server has asked for the client to provide credentials")
        with mock.patch.object(A.subprocess, "run", return_value=failed), mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit) as cm:
                A.main([])
        self.assertEqual(cm.exception.code, 2)

    def test_the_committed_hosted_specpulse_pods_reach_the_edge(self):
        """The manifests as committed (kubernetes/apps/specpulse-hosted): both pods alias the alias-only names to the VIP
        and are granted edge-proxy:8443; the install Job names auth.specpulse.ai nowhere it would resolve to the VIP."""
        import json
        import yaml
        root = pathlib.Path(__file__).resolve().parents[2]
        lan = json.loads((root / "kubernetes/edge/lan-hosts.json").read_text(encoding="utf-8"))
        alias_only = [h for h in lan["cluster_access_hosts"] if h not in lan["cluster_hosts"]]
        self.assertEqual(sorted(alias_only), ["auth.specpulse.ai", "specpulse.ai"])
        objs = []
        for layer in ("identity", "install", "app"):
            d = root / "kubernetes/apps/specpulse-hosted" / layer
            for res in yaml.safe_load((d / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]:
                objs += [o for o in yaml.safe_load_all((d / res).read_text(encoding="utf-8")) if o]
        workloads = [o for o in objs if o["kind"] in ("Deployment", "Job")]
        netpols = [o for o in objs if o["kind"] == "NetworkPolicy"]
        cilium = [o for o in objs if o["kind"].startswith("Cilium")]
        configmaps = [o for o in objs if o["kind"] == "ConfigMap"]

        def run(pols):
            return {(r[2], r[3]): r[4] for r in A.audit(workloads, configmaps, pols, lan["cluster_hosts"], cilium,
                                                         alias_only=alias_only, vip=lan["vip"])}
        rows = run(netpols)
        self.assertEqual(rows, {("identity", "auth.specpulse.ai"): "OK", ("specpulse-hosted", "auth.specpulse.ai"): "OK",
                                ("specpulse-hosted", "specpulse.ai"): "OK"})
        without = [p for p in netpols if not p["metadata"]["name"].endswith("-to-edge")]
        self.assertEqual(set(run(without).values()), {"BLOCKED"})

    def test_ignore_file_is_parsed(self):
        ignore = A.load_ignore()
        self.assertIn("keycloak/keycloak", ignore)
        self.assertFalse(any(" " in e or e.startswith("#") for e in ignore))


if __name__ == "__main__":
    unittest.main()
