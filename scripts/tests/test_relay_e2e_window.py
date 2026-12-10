"""Tests for the e2e validation window (scripts/relay-e2e-window.py, scripts/relay-e2e-call.py) and its reaper
(kubernetes/apps/apps/relay/operator-reaper/e2e-reaper.yaml): the close order and its never-stop-early contract
against fakes, the call script's parsing, and the reaper manifest's safety properties."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REAPER = ROOT / "kubernetes" / "apps" / "apps" / "relay" / "operator-reaper"
ADMIN_SUBJECT = "https://id.chifor.me/realms/relay|5690197d-9bee-48aa-8ca3-a6c8e526bca1"
TESTER_SUBJECT = "https://id.chifor.me/realms/relay|a5ec54fd-e714-4ebb-a239-719534e11775"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakeRos:
    LeaseLost = RuntimeError

    def __init__(self, holder="", owned=True):
        self.holder, self.owned, self.released = holder, owned, []

    def _lease_get(self, _o):
        return {"spec": {"holderIdentity": self.holder}} if self.holder else None

    def _lease_holder(self, cur):
        return cur["spec"]["holderIdentity"]

    def _lease_expired(self, _cur, _now):
        return False

    def lease_secure(self, _o, holder, _s):
        self.secured = holder
        return self.owned

    def lease_release(self, _o, holder):
        self.released.append(holder)
        return True


class Close(unittest.TestCase):
    def setUp(self):
        self.w = load("relay_e2e_window", ROOT / "scripts" / "relay-e2e-window.py")
        self.events = []
        self.ros = FakeRos(holder="window-abc")
        w, ev = self.w, self.events
        w.lease_tools = lambda: (self.ros, object())
        w.kc_user_id = lambda email: {w.ADMIN_EMAIL: ADMIN_SUBJECT.split("|")[1],
                                      w.TESTER_EMAIL: TESTER_SUBJECT.split("|")[1]}[email]
        self.live = [[{"workerId": "11111111-1111-4111-8111-111111111111", "name": "pw-validate-1",
                       "installationId": "df04a441-05c6-48ce-99bf-24a253efb9bf"}], []]
        w.live_agents = lambda s: (ev.append(("live", s)), self.live.pop(0) if self.live else [])[1]
        w.revoke = lambda s: (ev.append(("revoke", s)), w.REVOKED)[1]
        w.role_of = lambda s: ""
        w.grant = lambda s, n, r: ev.append(("grant", s, r))
        w.admin_creds = lambda: {"username": w.ADMIN_EMAIL, "password": "x"}
        w.call = lambda *a, **k: (ev.append(("call",) + a[2:4]), (0, {"op": a[2]}))[1]
        w.end_sso = lambda uid: ev.append(("sso", uid))

    def order(self):
        return [e[0] if e[0] != "revoke" else ("revoke-admin" if e[1] == ADMIN_SUBJECT else "revoke-tester")
                for e in self.events]

    def test_tester_first_agents_by_id_admin_last(self):
        self.assertEqual(self.w.close_window(), 0)
        self.assertEqual(self.ros.secured, "window-abc")  # adopts the open window's Lease
        self.assertEqual(self.order(), ["revoke-tester", "live", "grant", "call", "live", "revoke-admin",
                                        "sso", "sso"])
        self.assertIn(("call", "revoke-agent", "ailab-k8s-2"), self.events)
        self.assertEqual(self.ros.released, ["window-abc"])

    def test_admin_is_revoked_even_when_agent_removal_fails(self):
        def boom(*_a, **_k):
            raise SystemExit("relay unreachable")
        self.w.call = boom
        a = {"workerId": "11111111-1111-4111-8111-111111111111",
             "installationId": "df04a441-05c6-48ce-99bf-24a253efb9bf"}
        self.live = [[a], [a]]
        self.assertEqual(self.w.close_window(), 1)
        self.assertEqual(self.order()[-3:], ["revoke-admin", "sso", "sso"])

    def test_unconfirmed_revoke_is_rc_3(self):
        self.w.revoke = lambda s: "1 memberships, 0 sessions" if s == ADMIN_SUBJECT else self.w.REVOKED
        self.assertEqual(self.w.close_window(), 3)

    def test_an_agent_on_an_unpinned_installation_is_never_touched(self):
        self.live = [[{"workerId": "33333333-3333-4333-8333-333333333333", "installationId": "elsewhere"}],
                     [{"workerId": "33333333-3333-4333-8333-333333333333", "installationId": "elsewhere"}]]
        self.assertEqual(self.w.close_window(), 1)
        self.assertFalse([e for e in self.events if e[0] == "call"])
        self.assertEqual(self.order()[-3:], ["revoke-admin", "sso", "sso"])

    def test_a_foreign_live_lease_refuses_before_anything(self):
        self.ros.owned = False
        self.assertEqual(self.w.close_window(), 7)
        self.assertEqual(self.events, [])


class CallScript(unittest.TestCase):
    def setUp(self):
        self.c = load("relay_e2e_call", ROOT / "scripts" / "relay-e2e-call.py")

    def test_items_and_lookups(self):
        jobs = {"items": [{"jobId": "a", "state": "running"}, "junk", {"jobId": "b"}]}
        self.assertEqual(self.c.find_job(jobs, "a")["state"], "running")
        self.assertIsNone(self.c.find_job({"jobs": [{"jobId": "a"}]}, "a"))  # only {"items": [...]} is read
        self.assertIsNone(self.c.find_agent(None, "w"))

    def test_both_scripts_pin_the_same_installation(self):
        w = load("relay_e2e_window_pins", ROOT / "scripts" / "relay-e2e-window.py")
        self.assertEqual(self.c.INSTALLATIONS, w.INSTALLATIONS)
        self.assertEqual(self.c.EXPECTED_NAME, w.ADMIN_NAME)
        self.assertEqual(self.c.AGENT_NAME, w.AGENT_NAME)

    def test_add_agent_refuses_a_job_for_another_installation(self):
        class C:
            def api(self, method, path, payload=None):
                return 202, {"jobId": "11111111-1111-4111-8111-111111111111", "installationId": "other",
                             "name": "pw-validate-1", "state": "queued"}
        rc, out = self.c.add_agent(C(), "df04a441-05c6-48ce-99bf-24a253efb9bf",
                                   "22222222-2222-4222-8222-222222222222", 0)
        self.assertEqual(rc, 1)
        self.assertIn("error", out)


class Reaper(unittest.TestCase):
    def setUp(self):
        self.docs = [d for d in yaml.safe_load_all((REAPER / "e2e-reaper.yaml").read_text()) if d]
        self.cron = [d for d in self.docs if d["kind"] == "CronJob"][0]
        self.pod = self.cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    def kind(self, k):
        return [d for d in self.docs if d["kind"] == k]

    def test_role_reaches_only_its_own_lease(self):
        rules = self.kind("Role")[0]["rules"]
        self.assertTrue(all(r["resources"] == ["leases"] for r in rules))
        self.assertEqual([r for r in rules if "resourceNames" in r][0]["resourceNames"], ["relay-e2e-window"])
        self.assertEqual(self.pod["serviceAccountName"], "relay-e2e-reaper")

    def test_lease_containers_name_the_e2e_lease_and_only_they_get_the_token(self):
        self.assertFalse(self.pod["automountServiceAccountToken"])
        cs = {c["name"]: c for c in self.pod["initContainers"] + self.pod["containers"]}
        for n in ("lease-take", "lease-release"):
            self.assertEqual(cs[n]["env"], [{"name": "REAPER_LEASE", "value": "relay-e2e-window"}])
            self.assertIn("kube-api", [v["name"] for v in cs[n]["volumeMounts"]])
        self.assertNotIn("kube-api", [v["name"] for v in cs["reap"]["volumeMounts"]])
        self.assertIn("ops.relay_e2e_reap(:fence)", cs["reap"]["command"][-1])
        for c in cs.values():
            self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")

    def test_network_policy_admits_only_the_e2e_reaper(self):
        np = self.kind("NetworkPolicy")[0]
        self.assertEqual([f["podSelector"]["matchLabels"]["app"] for f in np["spec"]["ingress"][0]["from"]],
                         ["relay-e2e-reaper"])
        self.assertEqual(self.pod["securityContext"]["runAsNonRoot"], True)

    def test_setup_sql_pins_exactly_the_two_accounts(self):
        sql = (REAPER / "setup.sql").read_text()
        fn = sql[sql.index("CREATE OR REPLACE FUNCTION ops.relay_e2e_reap"):]
        for s in (ADMIN_SUBJECT, TESTER_SUBJECT):
            self.assertEqual(fn.count(f"'{s}'"), 2)
        self.assertIn("fence - 30", fn)
        self.assertIn("REVOKE ALL ON FUNCTION ops.relay_e2e_reap(bigint) FROM PUBLIC", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION ops.relay_e2e_reap(bigint) TO relay_operator_reaper", sql)

    def test_lease_script_accepts_only_known_lease_names(self):
        os.environ["REAPER_GO_FILE"] = os.path.join(tempfile.mkdtemp(), "go")
        try:
            os.environ["REAPER_LEASE"] = "relay-e2e-window"
            self.assertEqual(load("lease_e2e", REAPER / "lease.py").NAME, "relay-e2e-window")
            os.environ["REAPER_LEASE"] = "kube-scheduler"
            with self.assertRaises(SystemExit):
                load("lease_bad", REAPER / "lease.py")
        finally:
            os.environ.pop("REAPER_LEASE", None)


if __name__ == "__main__":
    unittest.main()
