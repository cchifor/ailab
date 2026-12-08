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

    def test_no_proxy_covering_the_host_still_needs_a_grant(self):
        w = [deploy("x", "app", {"app": "a"}, {"URL": "https://relay.chifor.me", "HTTPS_PROXY": "http://p:1", "NO_PROXY": ".chifor.me"})]
        rows = self.run_audit(w, [egress_policy("x", "p", {"app": "a"}, [PUBLIC_443])])
        self.assertEqual(rows[("x", "app", "relay.chifor.me")][0], "BLOCKED")

    def test_ignore_file_is_parsed(self):
        ignore = A.load_ignore()
        self.assertIn("keycloak/keycloak", ignore)
        self.assertFalse(any(" " in e or e.startswith("#") for e in ignore))


if __name__ == "__main__":
    unittest.main()
