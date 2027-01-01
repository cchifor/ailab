"""Unit tests for scripts/edge/gateway.py against an in-memory UniFi controller.

    python3 -m unittest scripts.tests.test_edge_gateway

The fake holds the same objects the live controller showed on 2026-10-27 (the Nextcloud forwards,
*.lan records, the Home network, the DDNS entries) so ownership is tested against real neighbours.
"""
import copy
import ipaddress
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import gateway  # noqa: E402
import render  # noqa: E402

HOME = "c7406446-259e-48df-9f99-06a0d833fe8a"  # the live Home network id (UUID since the controller re-IDed its objects)


def base_inventory():
    return {
        "portforward": [
            {"_id": "pf-nc", "name": "nextcloud", "enabled": True, "pfwd_interface": "wan", "src": "any",
             "dst_port": "9443", "fwd": "192.168.0.160", "fwd_port": "443", "proto": "tcp_udp", "log": True},
            {"_id": "pf-nc80", "name": "nextcloud-http", "enabled": True, "pfwd_interface": "wan", "src": "any",
             "dst_port": "80", "fwd": "192.168.0.160", "fwd_port": "80", "proto": "tcp_udp", "log": False},
        ],
        "networkconf": [
            {"_id": HOME, "name": "Home", "purpose": "corporate", "ip_subnet": "192.168.0.1/23",
             "dhcpd_enabled": True, "dhcpd_start": "192.168.0.52", "dhcpd_stop": "192.168.1.254", "vlan": 1,
             "domain_name": "", "x_something": "secret"},
            {"_id": "net-lab", "name": "Lab", "purpose": "corporate", "ip_subnet": "192.168.2.1/24"},
        ],
        "dynamicdns": [
            {"_id": "dd1", "service": "cloudflare", "host_name": "chifor.me", "interface": "wan",
             "login": "zone", "x_password": "TOKEN"},
            {"_id": "dd2", "service": "cloudflare", "host_name": "chifor.net", "interface": "wan",
             "login": "zone", "x_password": "TOKEN"},
        ],
        "static_dns": [
            {"_id": "dns-lan-1", "key": "dev-worker-1.lan", "value": "192.168.0.8", "record_type": "A",
             "enabled": True, "ttl": 0},
            {"_id": "dns-lan-2", "key": "ai-node1.lan", "value": "192.168.0.2", "record_type": "A",
             "enabled": True, "ttl": 0},
        ],
    }


class FakeUnifi:
    def __init__(self, inv=None):
        self.inv = inv or base_inventory()
        self.calls = []
        self.fail_next_create = False
        self.n = 0
        self.clients = []

    def active_clients(self):
        return copy.deepcopy(self.clients)

    def inventory(self):
        return copy.deepcopy(self.inv)

    def _new_id(self, prefix):
        self.n += 1
        return f"{prefix}-{self.n}"

    def create_portforward(self, fields):
        self.calls.append(("create_portforward", fields["name"]))
        obj = dict(fields, _id=self._new_id("pf"))
        self.inv["portforward"].append(obj)
        return copy.deepcopy(obj)

    def update_portforward(self, oid, obj):
        self.calls.append(("update_portforward", oid))
        self.inv["portforward"] = [obj if r["_id"] == oid else r for r in self.inv["portforward"]]
        return obj

    def delete_portforward(self, oid):
        self.calls.append(("delete_portforward", oid))
        self.inv["portforward"] = [r for r in self.inv["portforward"] if r["_id"] != oid]

    def update_network(self, oid, obj):
        self.calls.append(("update_network", oid))
        self.inv["networkconf"] = [copy.deepcopy(obj) if r["_id"] == oid else r for r in self.inv["networkconf"]]
        return obj

    def create_dns(self, fields):
        self.calls.append(("create_dns", fields["key"]))
        obj = dict(fields, _id=self._new_id("dns"))
        self.inv["static_dns"].append(obj)
        if self.fail_next_create:
            self.fail_next_create = False
            raise gateway.GatewayError("connection reset (ambiguous outcome)")
        return copy.deepcopy(obj)

    def update_dns(self, oid, obj):
        self.calls.append(("update_dns", oid))
        self.inv["static_dns"] = [obj if r["_id"] == oid else r for r in self.inv["static_dns"]]
        return obj

    def delete_dns(self, oid):
        self.calls.append(("delete_dns", oid))
        self.inv["static_dns"] = [r for r in self.inv["static_dns"] if r["_id"] != oid]


class Base(unittest.TestCase):
    def setUp(self):
        self.g = gateway.load_gateway()
        # Keep the existing scenarios against the measured 2026-10-27 baseline;
        # these historical ownership scenarios intentionally keep the then-desired
        # range aligned with base_inventory(), regardless of future reservations.
        # test_relay_reservation_moves_only_the_dhcp_start separately loads the
        # committed desired state and verifies its transition from this baseline.
        self.g["lan"]["dhcp_start"] = "192.168.0.52"
        self.reg = render.load()
        # the VIP of that baseline too: these scenarios say nothing about where the committed one lives (VipNetwork does)
        self.reg["vip"] = "192.168.0.51"
        # and an Apps VIP on that baseline's Home, below its pool (which starts at .52): AppsVip runs the committed one
        # (192.168.2.53, on Infra; ADR 0040, amendment 2026-12-26)
        self.reg["apps_vip"] = "192.168.0.50"
        for h in self.reg["hosts"].values():
            h["lan_dns"] = False
        # the committed guest records are not on the 2026-10-27 baseline either; GuestRecords sets its own
        self.g["local_dns"]["guest_records"] = {}
        self.g["port_forward"]["enabled"] = False
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = pathlib.Path(self.tmp.name) / "state.yaml"
        self.state = gateway.empty_state(self.g)
        self.api = FakeUnifi()

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, **kw):
        # the WAN gate needs a live VIP; tests that exercise it pass skip_vip_check=False
        kw.setdefault("skip_vip_check", True)
        return gateway.make_plan(self.g, self.reg, self.state, self.api.inventory(), **kw)

    def apply(self, plan, **kw):
        gateway.apply(self.api, self.g, self.reg, self.state, plan, state_path=self.state_path,
                      log=lambda *_: None, **kw)

    def ops(self, plan):
        return [(o["action"], o["kind"], o["key"]) for o in plan["ops"]]

    def lan_dns(self, *names, on=True):
        for n in names:
            self.reg["hosts"][n]["lan_dns"] = on


class Planning(Base):
    def test_historical_desired_state_matches_the_controller(self):
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual(plan["ops"], [])

    def test_dns_create_apply_then_idempotent(self):
        self.lan_dns("router", "git")
        plan = self.plan()
        # the VIP's local A record first, then the CNAMEs that point at it
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-vip.lan"), ("create", "git.chifor.me"), ("create", "router.chifor.me")])
        self.apply(plan)
        self.assertEqual(set(self.state["static_dns"]), {"edge-vip.lan", "git.chifor.me", "router.chifor.me"})
        self.assertEqual(self.state["intents"], [])
        self.assertEqual(self.plan()["ops"], [])
        rec = {r["key"]: r for r in self.api.inv["static_dns"]}
        self.assertEqual((rec["router.chifor.me"]["record_type"], rec["router.chifor.me"]["value"],
                          rec["router.chifor.me"]["ttl"]), ("CNAME", "edge-vip.lan", 60))
        self.assertEqual((rec["edge-vip.lan"]["record_type"], rec["edge-vip.lan"]["value"]), ("A", "192.168.0.51"))

    def test_lan_records_are_never_touched(self):
        self.lan_dns("router")
        self.apply(self.plan())
        self.lan_dns("router", on=False)
        self.apply(self.plan())
        keys = {r["key"] for r in self.api.inv["static_dns"]}
        self.assertEqual(keys, {"dev-worker-1.lan", "ai-node1.lan"})

    def test_lan_dns_true_false_true(self):
        self.lan_dns("router")
        self.apply(self.plan())
        self.lan_dns("router", on=False)
        plan = self.plan()
        # the last CNAME goes before the A record it points at
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("delete", "router.chifor.me"), ("delete", "edge-vip.lan")])
        self.apply(plan)
        self.assertEqual(self.state["static_dns"], {})
        self.lan_dns("router")
        plan = self.plan()
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-vip.lan"), ("create", "router.chifor.me")])

    def test_a_wildcard_host_gets_one_wildcard_cname(self):
        # *.c1.sandbox.chifor.me (registry sandbox-c1-apps): one local CNAME keyed by the wildcard name, to the Apps
        # VIP's local name (an App host), after that name's A record; owned, idempotent, and removed like any other
        self.lan_dns("sandbox-c1-apps")
        self.assertEqual(gateway.desired_dns(self.reg, self.g),
                         {"edge-apps-vip.lan": ("A", self.reg["apps_vip"]),
                          "*.c1.sandbox.chifor.me": ("CNAME", "edge-apps-vip.lan")})
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-apps-vip.lan"), ("create", "*.c1.sandbox.chifor.me")])
        self.apply(plan)
        rec = {r["key"]: r for r in self.api.inv["static_dns"]}["*.c1.sandbox.chifor.me"]
        self.assertEqual((rec["record_type"], rec["value"], rec["ttl"], rec["enabled"]),
                         ("CNAME", "edge-apps-vip.lan", 60, True))
        self.assertIn("*.c1.sandbox.chifor.me", self.state["static_dns"])
        self.assertEqual(self.plan()["ops"], [])
        # an unowned record on the same wildcard key is a collision, as for any name
        self.lan_dns("sandbox-c1-apps", on=False)
        self.apply(self.plan())
        self.assertEqual(self.state["static_dns"], {})
        self.api.inv["static_dns"].append({"_id": "dns-w", "key": "*.c1.sandbox.chifor.me", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        self.lan_dns("sandbox-c1-apps")
        self.assertIn("DNS record *.c1.sandbox.chifor.me exists and is not ours: inspect it, then --adopt "
                      "*.c1.sandbox.chifor.me", self.plan()["errors"])

    def test_unowned_record_in_the_way_aborts_then_adopt(self):
        self.api.inv["static_dns"].append({"_id": "dns-x", "key": "router.chifor.me", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        self.lan_dns("router")
        plan = self.plan()
        self.assertTrue(any("not ours" in e for e in plan["errors"]))
        plan = self.plan(adopt=["router.chifor.me"])
        self.assertEqual(plan["errors"], [])
        # an adopted A record becomes the CNAME by replacement
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("adopt", "router.chifor.me"), ("delete", "router.chifor.me"),
                          ("create", "edge-vip.lan"), ("create", "router.chifor.me")])
        self.apply(plan)
        self.assertNotEqual(self.state["static_dns"]["router.chifor.me"], "dns-x")
        self.assertFalse(any(r["_id"] == "dns-x" for r in self.api.inv["static_dns"]))
        mine = [r for r in self.api.inv["static_dns"] if r["key"] == "router.chifor.me"]
        self.assertEqual([(r["record_type"], r["value"]) for r in mine], [("CNAME", "edge-vip.lan")])

    def test_owned_record_vanished_aborts_then_forget(self):
        self.lan_dns("router")
        self.apply(self.plan())
        oid = self.state["static_dns"]["router.chifor.me"]
        self.api.inv["static_dns"] = [r for r in self.api.inv["static_dns"] if r["_id"] != oid]
        self.assertTrue(any("is gone" in e for e in self.plan()["errors"]))
        plan = self.plan(forget=["router.chifor.me"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("forget", "router.chifor.me"), ("create", "router.chifor.me")])

    def test_interrupted_create_stops_the_next_run(self):
        self.lan_dns("router")
        self.api.fail_next_create = True
        with self.assertRaises(gateway.GatewayError):
            self.apply(self.plan())
        # the first create (the VIP's A record) is the one interrupted
        self.assertEqual([(i["kind"], i["key"]) for i in self.state["intents"]], [("dns", "edge-vip.lan")])
        self.assertEqual(self.state["intents"][0]["fields"]["value"], "192.168.0.51")
        on_disk = gateway.load_state(self.g, self.state_path)
        self.assertEqual(len(on_disk["intents"]), 1)
        plan = self.plan()
        self.assertTrue(any("interrupted" in e for e in plan["errors"]))
        # the record did get created; naming it with --adopt is the recovery, and clears the intent
        self.state = on_disk
        plan = self.plan(adopt=["edge-vip.lan"])
        self.assertEqual(plan["errors"], [])
        self.apply(plan)
        self.assertEqual(self.state["intents"], [])
        self.assertEqual(set(self.state["static_dns"]), {"edge-vip.lan", "router.chifor.me"})
        self.assertEqual(self.plan()["ops"], [])

    def test_interrupted_create_that_never_happened_is_forgotten_and_retried(self):
        self.lan_dns("router")
        self.state["intents"].append({"kind": "dns", "key": "router.chifor.me", "at": 0})
        self.assertTrue(any("interrupted" in e for e in self.plan()["errors"]))
        plan = self.plan(forget=["router.chifor.me"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("forget", "router.chifor.me"), ("create", "edge-vip.lan"), ("create", "router.chifor.me")])
        self.apply(plan)
        self.assertEqual(self.state["intents"], [])
        self.assertIn("router.chifor.me", self.state["static_dns"])

    def test_adopting_an_intent_needs_the_fields_it_sent(self):
        # an object carrying the key but not the create's fields is somebody else's
        self.lan_dns("router")
        self.state["intents"].append({"kind": "dns", "key": "router.chifor.me", "at": 0, "fields": {
            "key": "router.chifor.me", "value": "192.168.0.51", "record_type": "A", "enabled": True, "ttl": 60}})
        self.api.inv["static_dns"].append({"_id": "dns-x", "key": "router.chifor.me", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        plan = self.plan(adopt=["router.chifor.me"])
        self.assertTrue(any("not that create's" in e for e in plan["errors"]), plan["errors"])
        self.assertFalse([o for o in plan["ops"] if o["key"] == "router.chifor.me"])

    def test_owned_record_with_a_duplicate_key_aborts(self):
        self.lan_dns("router")
        self.apply(self.plan())
        self.api.inv["static_dns"].append({"_id": "dns-dup", "key": "router.chifor.me", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        plan = self.plan()
        self.assertTrue(any("other record(s) carry this key" in e for e in plan["errors"]), plan["errors"])

    def test_a_collision_after_the_plan_stops_the_apply(self):
        self.lan_dns("router")
        plan = self.plan()
        self.api.inv["static_dns"].append({"_id": "dns-late", "key": "router.chifor.me", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)
        self.assertNotIn(("create_dns", "router.chifor.me"), self.api.calls)

    def test_mixed_operations_follow_the_phases(self):
        # owned: the Home network, router's record, the forward; then withdraw both, move the range, add git
        self.g["port_forward"]["enabled"] = True
        self.lan_dns("router")
        self.apply(self.plan(adopt=["Home"]))
        self.g["port_forward"]["enabled"] = False
        self.lan_dns("router", on=False)
        self.lan_dns("git")
        self.g["lan"]["dhcp_start"] = "192.168.0.53"
        self.assertEqual(self.ops(self.plan()), [("delete", "forward", "ailab-edge-https"),
                                                 ("delete", "dns", "router.chifor.me"),
                                                 ("update", "dhcp", "Home"),
                                                 ("create", "dns", "git.chifor.me")])

    def test_empty_registry_is_refused_before_planning(self):
        with self.assertRaises(render.RegistryError):
            reg = render.load()
            reg["hosts"] = {}
            errs = render.validate(reg)
            if errs:
                raise render.RegistryError("\n".join(errs))


class Forward(Base):
    def test_the_forward_waits_for_bounded_metrics(self):
        self.g["port_forward"]["enabled"] = True
        plan = self.plan(metrics_ok=False)
        self.assertTrue(any("metrics are not bounded" in e for e in plan["errors"]), plan["errors"])
        self.assertFalse([o for o in plan["ops"] if o["kind"] == "forward"])
        caddy = pathlib.Path(self.tmp.name) / "Caddyfile"
        caddy.write_text("{\n\tmetrics {\n\t\tper_host\n\t}\n}\n", encoding="utf-8")
        self.assertFalse(gateway.metrics_bounded(caddy))
        caddy.write_text("{\n\tmetrics\n}\n", encoding="utf-8")
        self.assertTrue(gateway.metrics_bounded(caddy))

    def test_create_forward_leaves_nextcloud_alone(self):
        self.g["port_forward"]["enabled"] = True
        before = copy.deepcopy([r for r in self.api.inv["portforward"] if r["name"].startswith("nextcloud")])
        plan = self.plan()
        self.assertEqual([(o["action"], o["kind"]) for o in plan["ops"]], [("create", "forward")])
        self.apply(plan)
        after = [r for r in self.api.inv["portforward"] if r["name"].startswith("nextcloud")]
        self.assertEqual(before, after)
        mine = [r for r in self.api.inv["portforward"] if r["name"] == "ailab-edge-https"][0]
        self.assertEqual((mine["dst_port"], mine["fwd"], mine["fwd_port"], mine["proto"]),
                         ("443", "192.168.0.51", "443", "tcp"))
        self.assertEqual(self.plan()["ops"], [])

    def test_another_443_forward_is_a_conflict(self):
        self.g["port_forward"]["enabled"] = True
        self.api.inv["portforward"].append({"_id": "pf-old", "name": "k8s", "enabled": True,
                                            "pfwd_interface": "wan", "dst_port": "80,443", "fwd": "192.168.0.250",
                                            "fwd_port": "443", "proto": "tcp_udp"})
        plan = self.plan()
        self.assertTrue(any("already takes WAN port 443" in e for e in plan["errors"]))
        self.assertEqual(plan["ops"], [])

    def test_same_name_not_ours_aborts(self):
        self.g["port_forward"]["enabled"] = True
        self.api.inv["portforward"].append({"_id": "pf-x", "name": "ailab-edge-https", "enabled": False,
                                            "pfwd_interface": "wan", "dst_port": "8443", "fwd": "1.2.3.4",
                                            "fwd_port": "1", "proto": "tcp"})
        self.assertTrue(any("not ours" in e for e in self.plan()["errors"]))

    def test_a_stray_forward_with_our_name_aborts_while_disabled(self):
        stray = {"_id": "pf-stray", "name": "ailab-edge-https", "enabled": True, "pfwd_interface": "wan",
                 "dst_port": "443", "fwd": "192.168.0.77", "fwd_port": "443", "proto": "tcp"}
        self.api.inv["portforward"].append(dict(stray))
        plan = self.plan()  # the edge forward is disabled in Base
        self.assertTrue(any("not ours while the edge forward is disabled" in e for e in plan["errors"]), plan["errors"])
        self.assertEqual(plan["ops"], [])
        # and next to an owned one, a disable does not quietly delete ours and leave the stray
        self.api.inv["portforward"] = [r for r in self.api.inv["portforward"] if r["_id"] != "pf-stray"]
        self.g["port_forward"]["enabled"] = True
        self.apply(self.plan())
        self.g["port_forward"]["enabled"] = False
        self.api.inv["portforward"].append(dict(stray, enabled=False))
        plan = self.plan()
        self.assertTrue(any("not ours while the edge forward is disabled" in e for e in plan["errors"]), plan["errors"])
        self.assertEqual(plan["ops"], [])

    def test_a_twin_appearing_before_the_delete_stops_it(self):
        self.g["port_forward"]["enabled"] = True
        self.apply(self.plan())
        oid = self.state["port_forward"]["id"]
        self.g["port_forward"]["enabled"] = False
        plan = self.plan()
        self.assertEqual(self.ops(plan), [("delete", "forward", "ailab-edge-https")])
        self.api.inv["portforward"].append({"_id": "pf-twin", "name": "ailab-edge-https", "enabled": True,
                                            "pfwd_interface": "wan", "dst_port": "443", "fwd": "192.168.0.77",
                                            "fwd_port": "443", "proto": "tcp"})
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)
        self.assertNotIn(("delete_portforward", oid), self.api.calls)

    def test_an_object_appearing_during_an_apply_is_reported(self):
        self.lan_dns("router")
        plan = self.plan()
        real = self.api.create_dns

        def create_and_add(fields):
            self.api.inv["portforward"].append({"_id": "pf-new", "name": "surprise", "enabled": True,
                                                "pfwd_interface": "wan", "dst_port": "8080", "fwd": "192.168.0.9",
                                                "fwd_port": "80", "proto": "tcp"})
            return real(fields)
        self.api.create_dns = create_and_add
        with self.assertRaises(gateway.GatewayError) as cm:
            self.apply(plan)
        self.assertIn("portforward pf-new: appeared", str(cm.exception))

    def test_disable_deletes_first(self):
        self.g["port_forward"]["enabled"] = True
        self.lan_dns("router")
        self.apply(self.plan())
        self.g["port_forward"]["enabled"] = False
        self.lan_dns("router", on=False)
        plan = self.plan()
        self.assertEqual([(o["action"], o["kind"], o["key"]) for o in plan["ops"]],
                         [("delete", "forward", "ailab-edge-https"), ("delete", "dns", "router.chifor.me"),
                          ("delete", "dns", "edge-vip.lan")])
        self.apply(plan)
        self.assertIsNone(self.state["port_forward"])
        self.assertFalse(any(r["name"] == "ailab-edge-https" for r in self.api.inv["portforward"]))

    def test_enable_creates_dns_before_the_forward(self):
        self.g["port_forward"]["enabled"] = True
        self.lan_dns("router")
        plan = self.plan()
        self.assertEqual([(o["kind"], o["key"]) for o in plan["ops"]],
                         [("dns", "edge-vip.lan"), ("dns", "router.chifor.me"), ("forward", "ailab-edge-https")])

    def owned_forward(self):
        self.g["port_forward"]["enabled"] = True
        self.apply(self.plan())
        return self.state["port_forward"]["id"]

    def test_a_reused_or_renamed_forward_id_stops_the_run(self):
        oid = self.owned_forward()
        for r in self.api.inv["portforward"]:
            if r["_id"] == oid:
                r["name"] = "someone-else"
        plan = self.plan()
        self.assertTrue(any("may have been reused" in e for e in plan["errors"]), plan["errors"])
        self.assertEqual(plan["ops"], [])
        plan = self.plan(forget=["ailab-edge-https"])
        self.assertEqual(self.ops(plan)[0], ("forget", "forward", "ailab-edge-https"))

    def test_an_owned_forward_with_a_new_443_neighbour_aborts(self):
        self.owned_forward()
        self.api.inv["portforward"].append({"_id": "pf-new", "name": "game", "enabled": True,
                                            "pfwd_interface": "wan", "dst_port": "400-500", "fwd": "192.168.0.99",
                                            "fwd_port": "443", "proto": "tcp"})
        plan = self.plan()
        self.assertTrue(any("already takes WAN port 443" in e for e in plan["errors"]), plan["errors"])
        self.assertEqual(plan["ops"], [])

    def test_the_wan_gate_also_guards_an_update(self):
        oid = self.owned_forward()
        for r in self.api.inv["portforward"]:
            if r["_id"] == oid:
                r["enabled"] = False  # disabled by hand in the UI
        plan = self.plan(skip_vip_check=False)
        self.assertEqual(self.ops(plan), [("update", "forward", "ailab-edge-https")])
        real = gateway.vip_answers
        try:
            gateway.vip_answers = lambda *a: False
            with self.assertRaises(gateway.GatewayError):
                self.apply(plan)
            self.assertNotIn(("update_portforward", oid), self.api.calls)
            gateway.vip_answers = lambda *a: True
            self.apply(plan)
        finally:
            gateway.vip_answers = real
        self.assertEqual(self.plan()["ops"], [])

    def gate_that_changes_the_controller(self, change):
        real = gateway.vip_answers

        def gate(*_a):
            change()
            return True
        gateway.vip_answers = gate
        return real

    def test_a_rename_during_the_gate_stops_the_update(self):
        oid = self.owned_forward()
        for r in self.api.inv["portforward"]:
            if r["_id"] == oid:
                r["enabled"] = False
        plan = self.plan(skip_vip_check=False)

        def rename():
            for r in self.api.inv["portforward"]:
                if r["_id"] == oid:
                    r["name"] = "renamed-in-the-ui"
        real = self.gate_that_changes_the_controller(rename)
        try:
            with self.assertRaises(gateway.GatewayError):
                self.apply(plan)
        finally:
            gateway.vip_answers = real
        self.assertNotIn(("update_portforward", oid), self.api.calls)

    def test_a_443_forward_appearing_during_the_gate_stops_the_create(self):
        self.g["port_forward"]["enabled"] = True
        plan = self.plan(skip_vip_check=False)

        def add():
            self.api.inv["portforward"].append({"_id": "pf-late", "name": "late", "enabled": True,
                                                "pfwd_interface": "wan", "dst_port": "443", "fwd": "192.168.0.9",
                                                "fwd_port": "443", "proto": "tcp"})
        real = self.gate_that_changes_the_controller(add)
        try:
            with self.assertRaises(gateway.GatewayError):
                self.apply(plan)
        finally:
            gateway.vip_answers = real
        self.assertNotIn(("create_portforward", "ailab-edge-https"), self.api.calls)
        self.assertEqual(self.state["intents"], [])

    def test_recovery_after_a_rename_forgets_the_recorded_name(self):
        oid = self.owned_forward()
        for r in self.api.inv["portforward"]:
            if r["_id"] == oid:
                r["name"] = "ailab-edge-https-v2"
        self.g["port_forward"]["name"] = "ailab-edge-https-v2"
        self.assertTrue(any("may have been reused" in e for e in self.plan()["errors"]))
        plan = self.plan(forget=["ailab-edge-https"], adopt=["ailab-edge-https-v2"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("forget", "forward", "ailab-edge-https"),
                                          ("adopt", "forward", "ailab-edge-https-v2")])
        self.apply(plan)
        self.assertEqual(self.state["port_forward"], {"id": oid, "name": "ailab-edge-https-v2"})
        self.assertEqual(self.plan()["ops"], [])

    def test_unowned_objects_changed_during_an_apply_fail_it(self):
        self.g["port_forward"]["enabled"] = True
        plan = self.plan()
        real = self.api.create_portforward

        def create_and_disturb(fields):
            for r in self.api.inv["portforward"]:
                if r["_id"] == "pf-nc":
                    r["fwd"] = "192.168.0.99"  # someone retargets Nextcloud meanwhile
            return real(fields)
        self.api.create_portforward = create_and_disturb
        with self.assertRaises(gateway.GatewayError) as cm:
            self.apply(plan)
        self.assertIn("portforward pf-nc: changed", str(cm.exception))

    def test_the_gate_parses_http_framing(self):
        m = b"edge-canary ok peer="
        ok = gateway.canary_ok
        self.assertTrue(ok(b"HTTP/1.1 200 OK\r\nContent-Length: 27\r\n\r\nedge-canary ok peer=1.2.3.4", m))
        # the server closed before the declared length
        self.assertFalse(ok(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\nedge-canary ok peer=1.2.3.4", m))
        # chunked, the marker split across chunks: decoded, it is there
        self.assertTrue(ok(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                           b"8\r\nedge-can\r\nc\r\nary ok peer=\r\n0\r\n\r\n", m))
        # chunked, empty body, the marker only in a trailer
        self.assertFalse(ok(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                            b"0\r\nX-Note: edge-canary ok peer=\r\n\r\n", m))
        # the marker in a header only
        self.assertFalse(ok(b"HTTP/1.1 200 OK\r\nX-Note: edge-canary ok peer=\r\nContent-Length: 2\r\n\r\nhi", m))
        self.assertFalse(ok(b"garbage", m))
        self.assertFalse(ok(b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * (gateway.CANARY_LIMIT + 1), m))

    def test_the_gate_wants_the_canarys_own_answer(self):
        marker = gateway.canary_marker(self.reg)
        self.assertEqual(marker, b"edge-canary ok peer=")
        self.assertTrue(gateway.canary_ok(b"HTTP/1.1 200 OK\r\nServer: x\r\n\r\nedge-canary ok peer=1.2.3.4", marker))
        self.assertFalse(gateway.canary_ok(b"HTTP/1.1 200 OK\r\n\r\n<html>some other site</html>", marker))
        self.assertFalse(gateway.canary_ok(b"HTTP/1.1 403 Forbidden\r\n\r\nedge-canary ok peer=", marker))


class AppsVip(Base):
    """The Apps VIP (registry apps_vip, 192.168.2.53 on Infra; ADR 0040, amendment 2026-12-26): the App hosts' LAN
    records are CNAMEs to its own local name, it is a static outside every DHCP range like the VIP (Infra's stored one
    included, though DHCP is off there), and no port forward may target it: the Apps are LAN only."""

    APPS = "192.168.2.53"

    def committed_lan(self):
        # the committed pool (.57 up) and Apps VIP, the controller already on that pool, and Infra as it is live: DHCP
        # off, the range .101-.254 stored (docs/network-plan.md)
        self.g["lan"]["dhcp_start"] = gateway.load_gateway()["lan"]["dhcp_start"]
        self.api.inv["networkconf"][0]["dhcpd_start"] = self.g["lan"]["dhcp_start"]
        self.infra = self.api.inv["networkconf"][1]  # 192.168.2.1/24 on the controller
        self.infra.update(dhcpd_enabled=False, dhcpd_start="192.168.2.101", dhcpd_stop="192.168.2.254")
        self.reg["apps_vip"] = render.load()["apps_vip"]

    def test_app_hosts_point_at_the_apps_vip_and_others_at_the_vip(self):
        self.committed_lan()
        self.assertEqual(self.reg["apps_vip"], self.APPS)
        self.lan_dns("sandbox-c1-apps", "router")
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {
            "edge-vip.lan": ("A", "192.168.0.51"), "edge-apps-vip.lan": ("A", self.APPS),
            "router.chifor.me": ("CNAME", "edge-vip.lan"),
            "*.c1.sandbox.chifor.me": ("CNAME", "edge-apps-vip.lan")})
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertFalse([w for w in plan["warnings"] if "Apps VIP" in w], plan["warnings"])
        # both A records before the CNAMEs that point at them
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-apps-vip.lan"), ("create", "edge-vip.lan"),
                          ("create", "*.c1.sandbox.chifor.me"), ("create", "router.chifor.me")])
        self.apply(plan)
        self.assertEqual(self.plan()["ops"], [])
        # with no other host on the LAN resolver, the VIP's own name goes and the Apps VIP's stays
        self.lan_dns("router", on=False)
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {
            "edge-apps-vip.lan": ("A", self.APPS), "*.c1.sandbox.chifor.me": ("CNAME", "edge-apps-vip.lan")})
        self.assertEqual([(o["action"], o["key"]) for o in self.plan()["ops"]],
                         [("delete", "router.chifor.me"), ("delete", "edge-vip.lan")])

    def test_an_existing_wildcard_record_to_the_vip_moves_to_the_apps_vip(self):
        # the record as gateway.yaml had it before the Apps VIP (a CNAME to edge-vip.lan): updated in place to the Apps
        # VIP's name, after that name's A record exists
        self.committed_lan()
        self.lan_dns("sandbox-c1-apps")
        self.api.inv["static_dns"].append({"_id": "dns-w", "key": "*.c1.sandbox.chifor.me", "value": "edge-vip.lan",
                                           "record_type": "CNAME", "enabled": True, "ttl": 60})
        self.state["static_dns"]["*.c1.sandbox.chifor.me"] = "dns-w"
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-apps-vip.lan"), ("update", "*.c1.sandbox.chifor.me")])
        self.apply(plan)
        rec = {r["key"]: r for r in self.api.inv["static_dns"]}["*.c1.sandbox.chifor.me"]
        self.assertEqual(rec["value"], "edge-apps-vip.lan")

    def test_no_forward_ever_targets_the_apps_vip(self):
        # the committed desired state and the state file: the WAN forward's one target is the registry's vip (.51), and
        # neither file names the Apps VIP, so no reconcile of the forward can point the WAN at it
        g, reg = gateway.load_gateway(), render.load()
        self.assertEqual(reg["apps_vip"], self.APPS)
        self.assertEqual(gateway.forward_fields(g, reg)["fwd"], reg["vip"])
        self.assertNotEqual(reg["vip"], reg["apps_vip"])
        self.assertEqual(set(g["port_forward"]), {"enabled", "name", "wan_interface", "wan_port", "target_port", "proto"})
        for path in (gateway.GATEWAY, gateway.STATE):
            self.assertNotIn(reg["apps_vip"], path.read_text(encoding="utf-8"), path)
        state = gateway.load_state(g)
        self.assertEqual(set(state["port_forward"]), {"id", "name"})
        self.assertNotIn("edge-apps-vip.lan", state["static_dns"])  # until the apply after the merge
        # and the plan says so: a forward the controller holds to the Apps VIP, enabled or not, ours or not, stops
        # every plan, whatever it was asked to plan
        self.committed_lan()
        for enabled in (True, False):
            self.api.inv["portforward"].append({
                "_id": "pf-apps", "name": "stray", "enabled": enabled, "pfwd_interface": "wan", "src": "any",
                "dst_port": "8444", "fwd": self.reg["apps_vip"], "fwd_port": "443", "proto": "tcp", "log": False})
            for only in (None, ["dns"], ["dhcp"], ["forward"]):
                errors = self.plan(only=only)["errors"]
                self.assertTrue(any(f"forward stray (pf-apps) targets the Apps VIP {self.APPS}" in e for e in errors),
                                (enabled, only, errors))
            self.api.inv["portforward"].pop()
        self.assertEqual(self.plan()["errors"], [])
        # the registry refuses one VIP for both, so the forward's own target can never be the Apps VIP
        reg = render.load()
        reg["apps_vip"] = reg["vip"]
        self.assertTrue(any("apps_vip: must not be the vip" in e for e in render.validate(reg)))

    def apps_at(self, addr):
        self.reg["apps_vip"] = addr
        plan = self.plan()
        return ([e for e in plan["errors"] if "Apps VIP" in e], [w for w in plan["warnings"] if "Apps VIP" in w])

    def test_the_apps_vip_is_an_infra_static_outside_every_dhcp_range(self):
        self.committed_lan()
        self.assertEqual(self.apps_at(self.APPS), ([], []))
        # Infra serves no DHCP, and the range it stores is no place for a static: turning DHCP on would hand it out
        stored = "the DHCP range 192.168.2.101-192.168.2.254 that the controller stores (DHCP off; no static goes in it)"
        for addr in ("192.168.2.101", "192.168.2.150", "192.168.2.254"):
            self.assertEqual(self.apps_at(addr), ([f"the Apps VIP {addr} lies inside {stored} on Lab: change it there "
                                                   "first"], []), addr)
        self.assertEqual(self.apps_at("192.168.2.100"), ([], []))
        # a range Infra serves is refused as well
        self.infra.update(dhcpd_enabled=True, dhcpd_start="192.168.2.6", dhcpd_stop="192.168.2.254")
        self.assertEqual(self.apps_at(self.APPS), ([f"the Apps VIP {self.APPS} lies inside the DHCP range "
                                                    "192.168.2.6-192.168.2.254 that the controller serves on Lab: "
                                                    "change it there first"], []))
        # a range that could not be read is said, as for the VIP
        self.api.inv["networkconf"].remove(self.infra)
        self.assertEqual(self.apps_at(self.APPS), ([], [f"the DHCP range of 192.168.2.0/24 was NOT checked for the "
                                                        f"Apps VIP {self.APPS}: the controller has no such network"]))
        # in Home it stays out of the desired pool (Infra's range has nothing to do with a Home address)
        self.g["lan"]["dhcp_start"] = "192.168.0.52"
        self.assertEqual(self.apps_at("192.168.0.53")[0],
                         ["the Apps VIP 192.168.0.53 lies inside the desired DHCP range 192.168.0.52-192.168.1.254"])

    def test_the_apps_vip_lives_on_a_network_gateway_yaml_knows(self):
        self.committed_lan()
        both = "192.168.0.0/23 or 192.168.2.0/24"
        for addr in ("192.168.3.53", "192.168.50.53", "203.0.113.53"):  # a guest network, another VLAN, the WAN
            self.assertEqual(self.apps_at(addr), ([f"the Apps VIP {addr} is not on {both}"], []), addr)
        self.assertEqual(self.apps_at("192.168.2.1")[0],
                         ["the Apps VIP 192.168.2.1 is the gateway's, the network or the broadcast address of "
                          "192.168.2.0/24"])
        del self.g["vip_network"]
        self.assertEqual(self.apps_at(self.APPS)[0], [f"the Apps VIP {self.APPS} is not on 192.168.0.0/23"])

    def test_no_guest_record_takes_the_apps_vip_or_its_name(self):
        self.g["local_dns"]["guest_records"] = {"dw9.lan": self.reg["apps_vip"]}  # Base's stand-in, in Home
        with self.assertRaisesRegex(gateway.GatewayError, "point at the edge VIP .* or the Apps VIP"):
            gateway.desired_dns(self.reg, self.g)
        self.g["local_dns"]["guest_records"] = {"edge-apps-vip.lan": "192.168.0.8"}
        with self.assertRaisesRegex(gateway.GatewayError, "also named by vip_name, apps_vip_name"):
            gateway.desired_dns(self.reg, self.g)
        errors = gateway.guest_record_errors({"edge-apps-vip.lan": "192.168.0.8"}, ("edge-vip.lan", "edge-apps-vip.lan"),
                                             gateway.guest_networks(self.g))
        self.assertEqual(errors, ["edge-apps-vip.lan is apps_vip_name, an edge VIP's own record"])

    def test_the_apps_vip_name_is_its_own_label_under_lan(self):
        import yaml
        base = yaml.safe_load(gateway.GATEWAY.read_text(encoding="utf-8"))
        self.assertEqual(base["local_dns"]["apps_vip_name"], "edge-apps-vip.lan")
        path = pathlib.Path(self.tmp.name) / "g.yaml"
        for bad in ("edge-vip.lan", "a.b.lan", "", "edge-apps-vip.chifor.me", None):
            doc = copy.deepcopy(base)
            doc["local_dns"]["apps_vip_name"] = bad
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
            with self.assertRaises(gateway.GatewayError, msg=bad):
                gateway.load_gateway(path)
        doc = copy.deepcopy(base)
        del doc["local_dns"]["apps_vip_name"]
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        with self.assertRaises(gateway.GatewayError):
            gateway.load_gateway(path)


class Dhcp(Base):
    def test_pool_start_change_moves_only_the_dhcp_start(self):
        self.g = gateway.load_gateway()
        self.g["port_forward"]["enabled"] = False
        self.g["local_dns"]["guest_records"] = {}
        plan = self.plan(adopt=["Home"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("adopt", "dhcp", "Home"), ("update", "dhcp", "Home")])
        before = copy.deepcopy(self.api.inv["networkconf"][0])
        gateway.BACKUPS = pathlib.Path(self.tmp.name) / "backups"
        self.apply(plan)
        after = self.api.inv["networkconf"][0]
        # The committed desired start (.53 from 2026-11-08, .57 from 2026-12-21), read from the loaded file, so a
        # later pool move needs no test edit. The point: only dhcpd_start changes.
        self.assertEqual(after, {**before, "dhcpd_start": self.g["lan"]["dhcp_start"]})
        self.assertNotEqual(before["dhcpd_start"], self.g["lan"]["dhcp_start"])

    def test_drift_is_corrected_preserving_every_other_field(self):
        home = self.api.inv["networkconf"][0]
        home["dhcpd_start"] = "192.168.0.50"
        before = copy.deepcopy(home)
        plan = self.plan(adopt=["Home"])
        self.assertEqual([(o["kind"], o["action"]) for o in plan["ops"]], [("dhcp", "adopt"), ("dhcp", "update")])
        gateway.BACKUPS = pathlib.Path(self.tmp.name) / "backups"
        self.apply(plan)
        after = self.api.inv["networkconf"][0]
        self.assertEqual(after["dhcpd_start"], "192.168.0.52")
        for k, v in before.items():
            if k != "dhcpd_start":
                self.assertEqual(after[k], v, k)
        backup = list((pathlib.Path(self.tmp.name) / "backups").glob("*.json"))[0].read_text()
        self.assertNotIn("x_something", backup)

    def test_an_unowned_network_is_never_changed(self):
        self.api.inv["networkconf"][0]["dhcpd_start"] = "192.168.0.50"
        plan = self.plan()
        self.assertTrue(any("not ours" in e for e in plan["errors"]), plan["errors"])
        self.assertEqual(plan["ops"], [])

    def test_state_owning_another_network_is_refused(self):
        self.state["dhcp_network"] = {"id": "net-lab", "name": "Lab"}
        self.assertTrue(any("but gateway.yaml names" in e for e in self.plan()["errors"]))
        plan = self.plan(forget=["Home"])  # the forget names gateway.yaml's network: no effect on Lab's entry
        self.assertTrue(any("but gateway.yaml names" in e for e in plan["errors"]))
        plan = self.plan(forget=["Lab"])  # the owned entry's own name releases it
        self.assertEqual(self.ops(plan), [("forget", "dhcp", "Lab")])
        self.assertEqual(plan["errors"], [])

    def lease_plan(self, **kw):
        self.api.inv["networkconf"][0]["dhcpd_start"] = "192.168.0.50"
        self.state["dhcp_network"] = {"id": HOME, "name": "Home"}
        plan = self.plan(**kw)
        gateway.check_leases(plan, self.api.active_clients())
        return plan

    def test_taking_back_an_active_clients_address_is_refused(self):
        self.api.clients = [{"ip": "192.168.0.51", "network_id": HOME, "hostname": "phone", "mac": "aa"},
                            {"ip": "192.168.0.80", "network_id": HOME, "mac": "bb"}]
        plan = self.lease_plan()
        self.assertTrue(any("192.168.0.51 (phone)" in e for e in plan["errors"]), plan["errors"])
        self.assertFalse(any("192.168.0.80" in e for e in plan["errors"]))
        acked = self.lease_plan(ack_dhcp_leases=True)
        self.assertEqual(acked["errors"], [])
        self.assertNotEqual(plan["hash"], acked["hash"])

    def test_a_fixed_ip_client_is_not_a_conflict(self):
        self.api.clients = [{"ip": "192.168.0.50", "network_id": HOME, "use_fixedip": True,
                             "fixed_ip": "192.168.0.50", "mac": "cc"},
                            {"ip": "192.168.0.51", "network_id": "net-lab", "mac": "dd"}]
        self.assertEqual(self.lease_plan()["errors"], [])

    def test_a_client_without_a_network_id_counts(self):
        self.api.clients = [{"ip": "192.168.0.51", "mac": "ff"}]
        self.assertTrue(any("192.168.0.51" in e for e in self.lease_plan()["errors"]))

    def test_ipv6_clients_do_not_break_the_check(self):
        self.api.clients = [{"ip": "fe80::1", "network_id": HOME, "mac": "11"},
                            {"ip": "2001:db8::5", "mac": "22"}]
        self.assertEqual(self.lease_plan()["errors"], [])
        self.assertFalse(any("DHCP" in w for w in self.lease_plan(ack_dhcp_leases=True)["warnings"]))

    def test_a_client_arriving_after_the_plan_stops_the_write(self):
        plan = self.lease_plan()
        self.assertEqual(plan["errors"], [])
        self.api.clients = [{"ip": "192.168.0.50", "network_id": HOME, "mac": "ee"}]
        gateway.BACKUPS = pathlib.Path(self.tmp.name) / "backups"
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)
        self.assertNotIn(("update_network", HOME), self.api.calls)

    def test_vip_inside_the_range_is_refused(self):
        self.g["lan"]["dhcp_start"] = "192.168.0.50"
        self.assertTrue(any("inside the desired DHCP range" in e for e in self.plan()["errors"]))

    def test_wrong_network_is_refused(self):
        self.api.inv["networkconf"][0]["ip_subnet"] = "192.168.0.1/24"
        self.assertTrue(any("not 'Home'" in e or "192.168.0.1/23" in e for e in self.plan()["errors"]))


class VipNetwork(Base):
    """The VIP lives in Home or in the one other network that gateway.yaml names, vip_network."""

    BOTH = "192.168.0.0/23 or 192.168.2.0/24"

    def setUp(self):
        super().setUp()
        self.infra = self.api.inv["networkconf"][1]  # 192.168.2.1/24 on the controller
        self.infra["dhcpd_enabled"] = False

    def at(self, vip, **kw):
        self.reg["vip"] = vip
        return self.plan(**kw)

    def test_the_committed_file_names_one_other_network(self):
        self.assertEqual(gateway.load_gateway()["vip_network"], "192.168.2.1/24")

    def test_the_committed_vip_has_a_good_place_in_the_committed_networks(self):
        g, vip = gateway.load_gateway(), ipaddress.ip_address(render.load()["vip"])
        self.assertEqual(gateway.vip_errors(vip, gateway.vip_networks(g)), [])
        start, stop = (ipaddress.ip_address(g["lan"][k]) for k in ("dhcp_start", "dhcp_stop"))
        self.assertFalse(start <= vip <= stop, f"{vip} is in Home's DHCP range {start}-{stop}")

    def test_home_and_the_named_network_hold_it(self):
        self.lan_dns("router")
        self.g["port_forward"]["enabled"] = True
        for vip in ("192.168.0.51", "192.168.0.2", "192.168.2.51", "192.168.2.2", "192.168.2.254"):
            with self.subTest(vip):
                plan = self.at(vip)
                self.assertEqual((plan["errors"], len(plan["warnings"])), ([], 1), plan["warnings"])  # --skip-vip-check's own
                fields = {o["key"]: o["fields"] for o in plan["ops"]}
                self.assertEqual((fields["edge-vip.lan"]["value"], fields["ailab-edge-https"]["fwd"]), (vip, vip))
                self.assertEqual(fields["router.chifor.me"]["value"], "edge-vip.lan")

    def test_a_move_updates_the_vips_record_and_the_forward_and_nothing_else(self):
        self.lan_dns("router", "git")
        self.g["port_forward"]["enabled"] = True
        self.g["local_dns"]["guest_records"] = {"dw1.lan": "192.168.0.8"}
        gate, gateway.vip_answers = gateway.vip_answers, lambda *_: True
        self.addCleanup(setattr, gateway, "vip_answers", gate)
        self.apply(self.plan())
        plan = self.at("192.168.2.51")
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("update", "dns", "edge-vip.lan"), ("update", "forward", "ailab-edge-https")])
        self.apply(plan)
        self.assertEqual(self.plan()["ops"], [])

    def test_every_other_network_is_refused_and_both_are_named(self):
        for vip in ("192.168.50.51", "192.168.99.51", "203.0.113.5",  # a third network, and none of the house
                    "192.168.3.51"):  # a guest network is no place for the VIP
            with self.subTest(vip):
                self.assertEqual(self.at(vip)["errors"], [f"vip {vip} is not on {self.BOTH}"])
        self.assertIn("192.168.3.1/24", self.g["local_dns"]["guest_networks"])

    def test_without_the_key_the_vip_lives_in_home_alone(self):
        del self.g["vip_network"]
        self.assertEqual(self.at("192.168.0.51")["errors"], [])
        self.assertEqual(self.at("192.168.2.51")["errors"], ["vip 192.168.2.51 is not on 192.168.0.0/23"])

    def test_the_vip_is_a_host_and_not_the_gateway(self):
        for vip, net in (("192.168.2.1", "192.168.2.0/24"), ("192.168.2.0", "192.168.2.0/24"), ("192.168.2.255", "192.168.2.0/24"),
                         ("192.168.0.1", "192.168.0.0/23"), ("192.168.0.0", "192.168.0.0/23")):
            with self.subTest(vip):
                self.assertEqual(self.at(vip)["errors"], [f"vip {vip} is the gateway's, the network or the broadcast address of {net}"])
        self.assertIn("vip 192.168.1.255 is the gateway's, the network or the broadcast address of 192.168.0.0/23",
                      self.at("192.168.1.255")["errors"])

    def test_homes_dhcp_range(self):
        self.assertEqual(self.at("192.168.0.60")["errors"],
                         ["vip 192.168.0.60 lies inside the desired DHCP range 192.168.0.52-192.168.1.254"])

    def dhcp(self, start="192.168.2.6", stop="192.168.2.254", on=True, subnet="192.168.2.1/24"):
        self.infra.update(dhcpd_enabled=on, dhcpd_start=start, dhcpd_stop=stop, ip_subnet=subnet)
        plan = self.at("192.168.2.51", skip_vip_check=False)
        home = self.at("192.168.0.51", skip_vip_check=False)  # a VIP in Home has nothing to do with it
        self.assertEqual((home["errors"], home["warnings"]), ([], []))
        return plan["errors"], plan["warnings"]

    def test_a_range_the_controller_serves_over_the_vip_is_refused(self):
        for start, stop in (("192.168.2.6", "192.168.2.254"), ("192.168.2.51", "192.168.2.51"), ("192.168.2.2", "192.168.2.51")):
            said = f"vip 192.168.2.51 lies inside the DHCP range {start}-{stop} that the controller serves on Lab: change it there first"
            for subnet in ("192.168.2.1/24", "192.168.2.1/255.255.255.0"):  # the same network in other words
                with self.subTest(start=start, stop=stop, subnet=subnet):
                    self.assertEqual(self.dhcp(start, stop, subnet=subnet), ([said], []))
            with self.subTest("a gateway of another address", start=start, stop=stop):
                self.assertEqual(self.dhcp(start, stop, subnet="192.168.2.254/24")[0], [said])

    def test_no_word_only_when_the_range_is_clear_or_dhcp_is_off(self):
        self.assertEqual(self.dhcp("192.168.2.52"), ([], []))
        self.assertEqual(self.dhcp(stop="192.168.2.50"), ([], []))
        self.assertEqual(self.dhcp(on=False), ([], []))
        self.assertEqual(self.dhcp("", "", on=False), ([], []))

    def test_a_range_that_was_not_checked_is_said(self):
        said = "the DHCP range of 192.168.2.0/24 was NOT checked for vip 192.168.2.51: "
        clear = "192.168.2.100"
        for case, why in (({"start": ""}, "the DHCP settings of Lab cannot be read"),
                          ({"start": None}, "the DHCP settings of Lab cannot be read"),
                          ({"start": clear, "stop": "x"}, "the DHCP settings of Lab cannot be read"),
                          ({"start": "192.168.2.254", "stop": "192.168.2.6"}, "the DHCP settings of Lab cannot be read"),
                          ({"start": "192.168.20.6", "stop": "192.168.20.9"}, "the DHCP settings of Lab cannot be read"),
                          ({"start": clear, "on": None}, "the DHCP settings of Lab cannot be read"),
                          ({"start": clear, "subnet": "192.168.2.254/24"}, "the controller has 192.168.2.254/24 there (Lab), not 192.168.2.1/24"),
                          ({"on": False, "subnet": "192.168.2.1/25"}, "the controller has 192.168.2.1/25 there (Lab), not 192.168.2.1/24"),
                          ({"subnet": "192.168.20.1/24"}, "the controller has no such network"),
                          ({"subnet": None}, "the controller has no such network"),
                          ({"subnet": "x"}, "the controller has no such network")):
            with self.subTest(case):
                self.assertEqual(self.dhcp(**case), ([], [said + why]))
        self.api.inv["networkconf"].remove(self.infra)
        self.assertEqual(self.dhcp(), ([], [said + "the controller has no such network"]))

    def test_a_range_that_changes_after_the_plan_stops_the_apply(self):
        plan = self.at("192.168.2.51")
        self.assertEqual(plan["errors"], [])
        self.infra.update(dhcpd_enabled=True, dhcpd_start="192.168.2.6", dhcpd_stop="192.168.2.254")
        anew = self.plan()  # what the apply command makes first
        self.assertTrue(anew["errors"])
        self.assertNotEqual(anew["hash"], plan["hash"])
        with self.assertRaises(gateway.GatewayError) as cm:
            self.apply(plan)
        self.assertIn("the controller changed between the plan and the apply", str(cm.exception))
        self.assertEqual(self.api.calls, [])

    def load(self, **keys):
        import yaml
        doc = yaml.safe_load(gateway.GATEWAY.read_text(encoding="utf-8"))
        for key, value in keys.items():
            doc[key] = value
        path = pathlib.Path(self.tmp.name) / "g.yaml"
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return gateway.load_gateway(path)

    def test_the_key_is_one_gateway_address_with_its_prefix(self):
        self.assertEqual(self.load(vip_network="192.168.20.1/24")["vip_network"], "192.168.20.1/24")
        for bad in ("192.168.2.0/24", "192.168.2.1", "192.168.2.255/24", "2001:db8::1/64", "x", 1, None, [], ["192.168.2.1/24"]):
            with self.assertRaises(gateway.GatewayError, msg=repr(bad)) as cm:
                self.load(vip_network=bad)
            self.assertIn(f"network {bad!r} is not an IPv4 gateway address/prefix", str(cm.exception))

    def test_it_shares_no_address_with_home_or_a_guest_network(self):
        home, guests = "lan.subnet 192.168.0.0/23", "local_dns.guest_networks 192.168.3.0/24"
        for bad, net, other in (("192.168.1.1/24", "192.168.1.0/24", home),  # inside Home
                                ("192.168.0.1/23", "192.168.0.0/23", home),  # Home
                                ("192.168.0.1/16", "192.168.0.0/16", home),  # around both
                                ("192.168.3.1/24", "192.168.3.0/24", guests),  # a guest network
                                ("192.168.3.129/25", "192.168.3.128/25", guests),  # inside one
                                ("192.168.2.1/23", "192.168.2.0/23", guests)):  # around one
            with self.subTest(bad):
                with self.assertRaises(gateway.GatewayError) as cm:
                    self.load(vip_network=bad)
                self.assertIn(f"vip_network {net} overlaps {other}", str(cm.exception))

    def test_it_is_no_network_for_guest_records(self):
        doc = self.load()["local_dns"]
        with self.assertRaises(gateway.GatewayError) as cm:
            self.load(local_dns={**doc, "guest_records": {"dw1.lan": "192.168.2.8"}})
        self.assertIn("'192.168.2.8' is not an IPv4 address in 192.168.0.0/23, 192.168.3.0/24", str(cm.exception))

    def test_the_plan_of_a_vip_in_home_does_not_depend_on_the_key(self):
        # every committed host and record, both VIPs in Home (the Apps VIP at Base's stand-in)
        self.g, self.reg = gateway.load_gateway(), {**render.load(), "vip": "192.168.0.51", "apps_vip": "192.168.0.50"}
        self.g["port_forward"]["enabled"] = True
        for kw in ({}, {"adopt": ["Home"]}, {"only": ["dns"]}, {"only": ["forward"], "skip_vip_check": False}):
            with self.subTest(kw):
                with_key = self.plan(**kw)
                without = gateway.make_plan({k: v for k, v in self.g.items() if k != "vip_network"}, self.reg, self.state,
                                            self.api.inventory(), **{"skip_vip_check": True, **kw})
                self.assertEqual((with_key, gateway.show(with_key)), (without, gateway.show(without)))


class Binding(Base):
    def test_hash_covers_inventory_ops_and_options(self):
        h0 = self.plan()["hash"]
        self.assertEqual(h0, self.plan()["hash"])
        self.assertNotEqual(h0, self.plan(only=["dns"])["hash"])
        self.assertNotEqual(h0, self.plan(adopt=["x.chifor.me"])["hash"])
        self.assertNotEqual(h0, self.plan(skip_vip_check=False)["hash"])
        self.assertNotEqual(h0, self.plan(ack_dhcp_leases=True)["hash"])
        self.api.inv["portforward"][0]["log"] = False  # an unrelated object changed
        self.assertNotEqual(h0, self.plan()["hash"])

    def test_secrets_do_not_change_the_hash_or_leak(self):
        h0 = self.plan()["hash"]
        self.api.inv["dynamicdns"][0]["x_password"] = "ROTATED"
        self.assertEqual(h0, self.plan()["hash"])
        self.assertNotIn("TOKEN", gateway.show(self.plan()))

    def test_object_changed_between_plan_and_apply(self):
        self.lan_dns("router")
        self.apply(self.plan())
        oid = self.state["static_dns"]["router.chifor.me"]
        self.lan_dns("router", on=False)
        plan = self.plan()
        for r in self.api.inv["static_dns"]:
            if r["_id"] == oid:
                r["value"] = "10.9.9.9"  # someone edited it in the UI after the plan
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)

    def test_state_from_another_controller_is_refused(self):
        self.state["controller"]["cert_sha256"] = "0" * 64
        gateway.save_state(self.state, self.state_path)
        with self.assertRaises(gateway.GatewayError):
            gateway.load_state(self.g, self.state_path)

    def test_partial_listing_is_refused(self):
        with self.assertRaises(gateway.GatewayError):
            gateway.UnifiClient._classic_list(200, {"meta": {"rc": "error", "msg": "api.err.LoginRequired"}}, "x")
        with self.assertRaises(gateway.GatewayError):
            gateway.UnifiClient._v2_list(500, None, "x")

    def test_a_change_between_plan_and_apply_start_is_refused(self):
        plan = self.plan()
        self.api.inv["static_dns"].append({"_id": "dns-new", "key": "x.lan", "value": "192.168.0.99",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)

    def test_an_update_answered_with_no_object_is_a_gateway_error(self):
        with self.assertRaises(gateway.GatewayError):
            gateway.UnifiClient._one(200, {"meta": {"rc": "ok"}, "data": []}, "update port forward")

    def test_desired_dns_keys_are_lowercase(self):
        self.reg["hosts"]["router"]["lan_dns"] = True
        self.reg["zone"] = "Chifor.ME"
        self.assertEqual(list(gateway.desired_dns(self.reg, self.g)), ["edge-vip.lan", "router.chifor.me"])

    def test_lan_records_are_cnames_to_one_a_only_vip_name(self):
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {})  # nothing at all without a lan_dns host
        self.lan_dns("router", "git")
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {
            "edge-vip.lan": ("A", "192.168.0.51"),
            "git.chifor.me": ("CNAME", "edge-vip.lan"),
            "router.chifor.me": ("CNAME", "edge-vip.lan")})

    def test_a_zoned_host_gets_its_own_name_and_the_same_cname(self):
        # another zone, the apex included: the same CNAME to the A-only VIP name (no AAAA, no per-host A)
        self.reg.setdefault("zones", {})["example.net"] = {"cert_dir": "/certs-example", "certificate": "example"}
        self.reg["hosts"]["apex"] = dict(self.reg["hosts"]["router"], zone="example.net", name="@", lan_dns=True)
        self.reg["hosts"]["auth"] = dict(self.reg["hosts"]["router"], zone="example.net", name="auth", lan_dns=True)
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {
            "edge-vip.lan": ("A", "192.168.0.51"),
            "example.net": ("CNAME", "edge-vip.lan"),
            "auth.example.net": ("CNAME", "edge-vip.lan")})

    def test_an_old_a_record_is_replaced_by_a_cname(self):
        # what the reconciler created before this change: a per-host A record
        self.api.inv["static_dns"].append({"_id": "dns-old", "key": "edge-canary.chifor.me", "value": "192.168.0.51",
                                           "record_type": "A", "enabled": True, "ttl": 60})
        self.state["static_dns"]["edge-canary.chifor.me"] = "dns-old"
        self.lan_dns("edge-canary")
        plan = self.plan()
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("delete", "edge-canary.chifor.me"), ("create", "edge-vip.lan"),
                          ("create", "edge-canary.chifor.me")])
        self.apply(plan)
        recs = {r["key"]: (r["record_type"], r["value"]) for r in self.api.inv["static_dns"]}
        self.assertEqual(recs["edge-canary.chifor.me"], ("CNAME", "edge-vip.lan"))
        self.assertEqual(recs["edge-vip.lan"], ("A", "192.168.0.51"))
        self.assertEqual(self.plan()["ops"], [])

    def test_renaming_the_vip_name_moves_the_aliases_before_the_old_target_goes(self):
        self.lan_dns("router", "git")
        self.apply(self.plan())
        self.g["local_dns"]["vip_name"] = "edge-vip2.lan"
        plan = self.plan()
        self.assertEqual([(o["action"], o["key"]) for o in plan["ops"]],
                         [("create", "edge-vip2.lan"), ("update", "git.chifor.me"), ("update", "router.chifor.me"),
                          ("delete", "edge-vip.lan")])
        seen = []
        real = self.api.delete_dns

        def delete_after_check(oid):
            # at the moment the old target goes, no alias may still point at it
            seen.extend(r["key"] for r in self.api.inv["static_dns"]
                        if r.get("record_type") == "CNAME" and r.get("value") == "edge-vip.lan")
            return real(oid)
        self.api.delete_dns = delete_after_check
        self.apply(plan)
        self.assertEqual(seen, [])
        recs = {r["key"]: (r["record_type"], r["value"]) for r in self.api.inv["static_dns"]}
        self.assertEqual(recs["router.chifor.me"], ("CNAME", "edge-vip2.lan"))
        self.assertNotIn("edge-vip.lan", recs)
        self.assertEqual(self.plan()["ops"], [])

    def test_vip_name_is_one_label_under_lan(self):
        import yaml
        base = yaml.safe_load(gateway.GATEWAY.read_text(encoding="utf-8"))
        for bad in ("edge-vip.chifor.me", "a.b.lan", "", "Edge_VIP.lan"):
            doc = copy.deepcopy(base)
            doc["local_dns"]["vip_name"] = bad
            path = pathlib.Path(self.tmp.name) / "g.yaml"
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
            with self.assertRaises(gateway.GatewayError, msg=bad):
                gateway.load_gateway(path)

    def test_a_paged_listing_is_refused(self):
        ok = {"meta": {"rc": "ok"}, "data": [{"_id": "a"}]}
        self.assertEqual(gateway.UnifiClient._classic_list(200, ok, "x"), [{"_id": "a"}])
        for paged in ({"meta": {"rc": "ok", "count": 500}, "data": [{"_id": "a"}]},
                      {"meta": {"rc": "ok"}, "data": [{"_id": "a"}], "offset": 0},
                      {"meta": {"rc": "ok", "next": "cursor"}, "data": []}):
            with self.assertRaises(gateway.GatewayError):
                gateway.UnifiClient._classic_list(200, paged, "x")

    def test_missing_ddns_is_a_warning_not_a_change(self):
        self.api.inv["dynamicdns"] = self.api.inv["dynamicdns"][:1]
        plan = self.plan()
        self.assertEqual(plan["ops"], [])
        self.assertTrue(any("chifor.net" in w for w in plan["warnings"]))


class GuestRecords(Base):
    """local_dns.guest_records: plain A records at a guest's own address (not the VIP), owned like the rest."""

    def guests(self, records):
        self.g["local_dns"]["guest_records"] = dict(records)

    def test_create_apply_then_unchanged(self):
        self.guests({"dw1.lan": "192.168.0.8", "op1.lan": "192.168.0.13"})
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        # no lan_dns host, so no VIP record: only the two A records, at the guests' own addresses
        self.assertEqual(self.ops(plan), [("create", "dns", "dw1.lan"), ("create", "dns", "op1.lan")])
        self.assertEqual(plan["ops"][0]["fields"], {"key": "dw1.lan", "value": "192.168.0.8", "record_type": "A",
                                                    "enabled": True, "ttl": 60})
        self.apply(plan)
        self.assertEqual(set(self.state["static_dns"]), {"dw1.lan", "op1.lan"})
        self.assertEqual(self.state["intents"], [])
        rec = {r["key"]: r for r in self.api.inv["static_dns"]}
        self.assertEqual((rec["op1.lan"]["record_type"], rec["op1.lan"]["value"], rec["op1.lan"]["ttl"]),
                         ("A", "192.168.0.13", 60))
        # unchanged: nothing to do; the hand-made dev-worker-1.lan at the same address is another record, untouched
        self.assertEqual(self.plan()["ops"], [])
        self.assertEqual((rec["dev-worker-1.lan"]["_id"], rec["dev-worker-1.lan"]["value"]), ("dns-lan-1", "192.168.0.8"))

    def test_beside_lan_dns_hosts_and_never_the_public_name(self):
        # the registry's dw1 is the public dw1.chifor.me (lan_dns false): dw1.lan is another name, and nothing is
        # planned for the public one; the guest A record runs with the VIP's A record, before the CNAMEs
        self.assertEqual(render.fqdn(self.reg, "dw1"), "dw1.chifor.me")
        self.guests({"dw1.lan": "192.168.0.8"})
        self.lan_dns("router")
        self.assertEqual(gateway.desired_dns(self.reg, self.g), {
            "edge-vip.lan": ("A", "192.168.0.51"), "router.chifor.me": ("CNAME", "edge-vip.lan"),
            "dw1.lan": ("A", "192.168.0.8")})
        plan = self.plan()
        self.assertEqual(self.ops(plan), [("create", "dns", "dw1.lan"), ("create", "dns", "edge-vip.lan"),
                                          ("create", "dns", "router.chifor.me")])
        self.assertFalse([o for o in plan["ops"] if o["key"] == "dw1.chifor.me"])

    def test_an_address_change_updates_the_record_in_place(self):
        self.guests({"dw1.lan": "192.168.0.8"})
        self.apply(self.plan())
        oid = self.state["static_dns"]["dw1.lan"]
        self.guests({"dw1.lan": "192.168.3.8"})  # the VLAN move
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("update", "dns", "dw1.lan")])
        self.assertEqual((plan["ops"][0]["id"], plan["ops"][0]["fields"]["value"]), (oid, "192.168.3.8"))
        self.apply(plan)
        self.assertEqual([(r["_id"], r["value"]) for r in self.api.inv["static_dns"] if r["key"] == "dw1.lan"],
                         [(oid, "192.168.3.8")])
        self.assertEqual(self.plan()["ops"], [])
        # a record edited in the UI after the plan stops the next update before any write
        self.guests({"dw1.lan": "192.168.3.9"})
        plan = self.plan()
        for r in self.api.inv["static_dns"]:
            if r["_id"] == oid:
                r["value"] = "10.9.9.9"
        calls = list(self.api.calls)
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)
        self.assertEqual(self.api.calls, calls)

    def test_an_unowned_record_with_the_name_aborts_then_adopt(self):
        # any case: the controller's DW1.LAN is the name dw1.lan
        self.api.inv["static_dns"].append({"_id": "dns-hand", "key": "DW1.LAN", "value": "192.168.0.8",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        self.guests({"dw1.lan": "192.168.0.8"})
        plan = self.plan()
        self.assertIn("DNS record dw1.lan exists and is not ours: inspect it, then --adopt dw1.lan", plan["errors"])
        self.assertEqual(plan["ops"], [])
        plan = self.plan(adopt=["dw1.lan"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("adopt", "dns", "dw1.lan"), ("update", "dns", "dw1.lan")])
        self.apply(plan)
        self.assertEqual(self.state["static_dns"]["dw1.lan"], "dns-hand")
        self.assertEqual(self.plan()["ops"], [])

    def test_a_hand_made_lan_record_is_a_collision_too(self):
        # the controller's own *.lan records (dev-worker-1.lan, made by hand) are not ours: a guest record of that
        # name aborts the plan, and the hand-made record is left as it is
        self.guests({"dev-worker-1.lan": "192.168.3.8"})
        plan = self.plan()
        self.assertIn("DNS record dev-worker-1.lan exists and is not ours: inspect it, then --adopt dev-worker-1.lan",
                      plan["errors"])
        self.assertEqual(plan["ops"], [])

    def test_an_unowned_record_appearing_after_the_plan_stops_the_create(self):
        self.guests({"op1.lan": "192.168.0.13"})
        plan = self.plan()
        self.api.inv["static_dns"].append({"_id": "dns-late", "key": "op1.lan", "value": "10.0.0.1",
                                           "record_type": "A", "enabled": True, "ttl": 0})
        with self.assertRaises(gateway.GatewayError):
            self.apply(plan)
        self.assertNotIn(("create_dns", "op1.lan"), self.api.calls)

    def test_a_name_a_lan_dns_host_has_is_refused(self):
        # a lan_dns host under a registry zone "lan" is dw1.lan: the same name as a guest record is refused
        self.reg.setdefault("zones", {})["lan"] = {"cert_dir": "/c1", "certificate": "c1"}
        self.reg["hosts"]["x-lan"] = dict(self.reg["hosts"]["router"], zone="lan", name="dw1", lan_dns=True)
        self.guests({"dw1.lan": "192.168.0.8"})
        with self.assertRaises(gateway.GatewayError) as cm:
            self.plan()
        self.assertIn("dw1.lan", str(cm.exception))
        self.assertEqual(self.api.calls, [])
        # nor may a guest record point at the VIP: a name the proxy serves is a lan_dns host
        self.guests({"dw2.lan": self.reg["vip"]})
        with self.assertRaises(gateway.GatewayError):
            self.plan()

    KEEP = object()

    def load(self, records=KEEP, networks=KEEP, drop=()):
        """gateway.yaml as committed, with these guest records and guest networks (KEEP: as committed), loaded
        from a temporary file; `drop` names local_dns keys to leave out."""
        import yaml
        doc = yaml.safe_load(gateway.GATEWAY.read_text(encoding="utf-8"))
        if records is not self.KEEP:
            doc["local_dns"]["guest_records"] = records
        if networks is not self.KEEP:
            doc["local_dns"]["guest_networks"] = networks
        for key in drop:
            del doc["local_dns"][key]
        path = pathlib.Path(self.tmp.name) / "g.yaml"
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return gateway.load_gateway(path)["local_dns"]

    def test_names_are_one_label_under_lan(self):
        good = {"dw1.lan": "192.168.0.8", "op1.lan": "192.168.3.13", "x.lan": "192.168.1.200",
                "a" * 63 + ".lan": "192.168.0.9"}
        self.assertEqual(self.load(good)["guest_records"], good)
        self.assertEqual(self.load(drop=["guest_records"])["guest_records"], {})  # a file without them still loads
        for bad in ("dw1", "op1", "x",  # bare labels: a DHCP client's name answers bare, unseen by the collision check
                    "a" * 64 + ".lan",  # a label longer than 63 characters
                    "dw1.chifor.me",  # a public name: never shadowed
                    "DW1.lan", "a.b.lan", "-dw1.lan", "dw1-.lan", "*.lan", ".lan", "", "dw1.lan.",
                    "edge-vip.lan"):  # vip_name
            with self.assertRaises(gateway.GatewayError, msg=repr(bad)):
                self.load({bad: "192.168.0.8"})
        for bad in (["dw1.lan", "192.168.0.8"], "dw1.lan", None):
            with self.assertRaises(gateway.GatewayError, msg=repr(bad)):
                self.load(bad)
        # a name written twice is refused, never last-one-wins
        import yaml
        doc = yaml.safe_load(gateway.GATEWAY.read_text(encoding="utf-8"))
        doc["local_dns"]["guest_records"] = {"dw1.lan": "192.168.0.8"}
        text = yaml.safe_dump(doc)
        self.assertIn("    dw1.lan: 192.168.0.8\n", text)
        path = pathlib.Path(self.tmp.name) / "g.yaml"
        path.write_text(text.replace("    dw1.lan: 192.168.0.8\n", "    dw1.lan: 192.168.0.8\n    dw1.lan: 192.168.3.8\n"),
                        encoding="utf-8")
        with self.assertRaises(gateway.GatewayError) as cm:
            gateway.load_gateway(path)
        self.assertIn("duplicate key 'dw1.lan'", str(cm.exception))

    def test_addresses_are_hosts_in_the_sites_networks(self):
        # Home from lan.subnet (192.168.0.1/23) and the committed guest network 192.168.3.1/24
        ok = {"a.lan": "192.168.0.8", "b.lan": "192.168.1.254", "c.lan": "192.168.0.255", "d.lan": "192.168.3.8"}
        self.assertEqual(self.load(ok)["guest_records"], ok)
        for addr in ("192.168.9.8", "203.0.113.5",  # outside both networks
                     "10.1.2.3", "192.168.2.8", "8.8.8.8", "127.0.0.1",
                     "192.168.0.1", "192.168.3.1",  # the gateway's own address on each network
                     "192.168.0.0", "192.168.1.255", "192.168.3.0", "192.168.3.255",  # network and broadcast
                     "192.168.0.300", "192.168.0.08", "2001:db8::8", "dw1", None, 3232235528):
            with self.assertRaises(gateway.GatewayError, msg=repr(addr)) as cm:
                self.load({"dw1.lan": addr})
            if addr in ("192.168.9.8", "203.0.113.5"):
                self.assertIn("192.168.0.0/23, 192.168.3.0/24", str(cm.exception))  # the allowed networks, named
            if addr in ("192.168.0.1", "192.168.3.1"):
                self.assertIn("the gateway's own address", str(cm.exception))
        # without the guest network, its addresses are refused, and a guest network is the gateway's address/prefix
        with self.assertRaises(gateway.GatewayError):
            self.load({"d.lan": "192.168.3.8"}, drop=["guest_networks"])
        self.assertEqual(self.load({"d.lan": "192.168.0.8"}, drop=["guest_networks"])["guest_networks"], [])
        for bad in (["192.168.3.0/24"], ["192.168.3.1"], ["192.168.3.255/24"], ["2001:db8::1/64"], ["x"], [3232236289],
                    "192.168.3.1/24", None):
            with self.assertRaises(gateway.GatewayError, msg=repr(bad)):
                self.load({"d.lan": "192.168.0.8"}, networks=bad)

    def test_a_file_that_does_not_load_names_its_path_once(self):
        path = pathlib.Path(self.tmp.name) / "missing.yaml"
        with self.assertRaises(gateway.GatewayError) as cm:
            gateway.load_gateway(path)
        self.assertEqual(str(cm.exception).count(str(path)), 1, str(cm.exception))
        path = pathlib.Path(self.tmp.name) / "bad.yaml"
        path.write_text("version: 1\nlocal_dns: [unclosed\n", encoding="utf-8")
        with self.assertRaises(gateway.GatewayError) as cm:
            gateway.load_gateway(path)
        self.assertIn("not valid YAML", str(cm.exception))
        self.assertEqual(str(cm.exception).count(str(path)), 1, str(cm.exception))

    def test_retiring_a_guest_record_deletes_exactly_it(self):
        # beside a lan_dns host: the other guest record, the VIP's record and the CNAME stay
        self.lan_dns("router")
        self.guests({"dw1.lan": "192.168.0.8", "op1.lan": "192.168.0.13"})
        self.apply(self.plan())
        oid = self.state["static_dns"]["op1.lan"]
        self.guests({"dw1.lan": "192.168.0.8"})
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["kind"], o["key"], o["id"]) for o in plan["ops"]],
                         [("delete", "dns", "op1.lan", oid)])
        self.apply(plan)
        self.assertNotIn("op1.lan", self.state["static_dns"])
        self.assertEqual(set(self.state["static_dns"]), {"dw1.lan", "edge-vip.lan", "router.chifor.me"})
        self.assertFalse(any(r["_id"] == oid for r in self.api.inv["static_dns"]))
        on_disk = gateway.load_state(self.g, self.state_path)
        self.assertEqual(set(on_disk["static_dns"]), {"dw1.lan", "edge-vip.lan", "router.chifor.me"})
        self.assertEqual(self.plan()["ops"], [])

    def test_retiring_the_last_guest_record_with_no_lan_dns_host(self):
        self.guests({"dw1.lan": "192.168.0.8"})
        self.apply(self.plan())
        self.assertEqual(set(self.state["static_dns"]), {"dw1.lan"})  # no VIP record was ever made
        oid = self.state["static_dns"]["dw1.lan"]
        self.guests({})
        plan = self.plan()
        self.assertEqual(plan["errors"], [])
        self.assertEqual([(o["action"], o["key"], o["id"]) for o in plan["ops"]], [("delete", "dw1.lan", oid)])
        self.apply(plan)
        self.assertEqual(self.state["static_dns"], {})
        self.assertEqual(gateway.load_state(self.g, self.state_path)["static_dns"], {})
        # only the hand-made records are left, untouched
        self.assertEqual({r["key"] for r in self.api.inv["static_dns"]}, {"dev-worker-1.lan", "ai-node1.lan"})
        self.assertEqual(self.plan()["ops"], [])

    def test_the_committed_records_load_and_plan_as_creates(self):
        # gateway.yaml as committed: its guest records load, and on the baseline each is one create, no other op
        committed = gateway.load_gateway()["local_dns"]["guest_records"]
        self.assertTrue(committed)
        self.g["local_dns"]["guest_records"] = committed
        plan = self.plan(only=["dns"])
        self.assertEqual(plan["errors"], [])
        self.assertEqual(self.ops(plan), [("create", "dns", n) for n in sorted(committed)])


if __name__ == "__main__":
    unittest.main()
