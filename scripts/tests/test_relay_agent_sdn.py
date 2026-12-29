"""The agent VNet list and the SDN module (stage S20b of the relay VM-per-agent provider plan).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_sdn.py" -v

Checks kubernetes/infra/relay-agent-sdn/vnets.yaml through scripts/relay_agent_sdn.py, against the inventory
(inventory/hosts.yml), the pin table (kubernetes/infra/relay-agent-identity/agent-pins.yaml) and the avoid list of
scripts/edge/agent_pins.py; and reads the module's .tf files as text. No network, no credential, no Proxmox, no
provider: that the attribute names exist in the provider is `tofu validate`, in the relay-agent-sdn workflow.

Each refusal test changes ONE thing in a complete sample and expects the validator to name it, so a validator
that stopped checking would fail here, not pass silently.
"""
import copy
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_sdn  # noqa: E402

MODULE = ROOT / "kubernetes/infra/relay-agent-sdn"
NODES = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
COMMITTED = agent_pins.load_yaml(relay_agent_sdn.VNETS)
PINS = agent_pins.load_yaml(agent_pins.TABLE)

# Test-only values, the same sample range as scripts/tests/test_agent_pins.py. They are NOT the estate's choice,
# which is in vnets.yaml (scripts/tests/test_relay_agent_network.py checks it). They let the refusal tests change
# one thing without depending on it.
SAMPLE = {
    "ai-node1": ("agentz1", "agentv1", "172.31.251"),
    "ai-node2": ("agentz2", "agentv2", "172.31.252"),
    "ai-node3": ("agentz3", "agentv3", "172.31.253"),
}
# A stand-in for a link network somebody records in agent_pins.S21A_LINK_NETWORKS.
LINKS = {"172.30.0.0/24": "sample corosync link"}


def complete(apply=("ai-node3",)):
    spec = copy.deepcopy(COMMITTED)
    for node, (zone, vnet, base) in SAMPLE.items():
        spec["hosts"][node] = {
            "apply": node in apply,
            "zone": zone,
            "vnet": vnet,
            "cidr": f"{base}.0/24",
            "gateway": f"{base}.1",
            "dhcp_start": f"{base}.100",
            "dhcp_end": f"{base}.199",
        }
    return spec


def errors(spec, *, is_complete=True, links=None, pins=None):
    return relay_agent_sdn.validate(
        spec, NODES, complete=is_complete, link_networks=LINKS if links is None else links, pin_gateways=pins
    )


def one_error(test, spec, needle, **kwargs):
    found = errors(spec, **kwargs)
    test.assertEqual(len(found), 1, found)
    test.assertIn(needle, found[0])


class CommittedFile(unittest.TestCase):
    def test_committed_file_is_valid(self):
        gateways = relay_agent_sdn.pin_gateways(PINS)
        self.assertEqual(relay_agent_sdn.validate(COMMITTED, NODES, pin_gateways=gateways), [])

    def test_load_reads_the_committed_files(self):
        self.assertEqual(relay_agent_sdn.load(), COMMITTED)

    def test_every_proxmox_host_has_a_row(self):
        self.assertEqual(sorted(COMMITTED["hosts"]), NODES)

    def test_only_the_node_of_the_first_version_may_be_applied(self):
        # Owner decision D21: the first version has the network of one host, the node of identity.yaml.
        node = agent_pins.load_yaml(ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml")["node"]
        self.assertLessEqual({n for n, row in COMMITTED["hosts"].items() if row["apply"]}, {node})

    def test_no_row_is_applied_before_the_host_tier_is_in_the_tree(self):
        """An SDN apply reloads the network of every host, so every host needs its guard first. test_relay_agent_sdn_guard.py
        asks for that in the hosts' variables, which come with the play that reads them."""
        if not (ROOT / "ansible/relay-agent-host.yml").exists():
            self.assertEqual([], [node for node, row in COMMITTED["hosts"].items() if row["apply"] is not False])

    def test_a_gateway_is_typed_here_and_not_in_the_pin_table(self):
        gateways = relay_agent_sdn.pin_gateways(PINS)
        self.assertEqual(gateways, dict.fromkeys(NODES))
        for node, row in COMMITTED["hosts"].items():
            self.assertIsNotNone(row["gateway"], node)

    def test_main_check_passes_and_the_file_is_complete(self):
        self.assertEqual(relay_agent_sdn.main(["check"]), 0)
        self.assertEqual(relay_agent_sdn.main(["check", "--complete"]), 0)


class Sample(unittest.TestCase):
    def test_complete_sample_is_valid(self):
        self.assertEqual(errors(complete()), [])

    def test_all_three_hosts_applied_is_valid(self):
        self.assertEqual(errors(complete(apply=tuple(SAMPLE))), [])

    def test_subnets_lists_what_the_outer_filter_needs(self):
        out = relay_agent_sdn.subnets(complete())
        self.assertEqual(sorted(out), NODES)
        self.assertEqual(
            out["ai-node3"],
            {"zone": "agentz3", "vnet": "agentv3", "cidr": "172.31.253.0/24", "gateway": "172.31.253.1",
             "dhcp_start": "172.31.253.100"},
        )


class Refusals(unittest.TestCase):
    def test_a_recorded_link_network_is_avoided(self):
        one_error(self, complete(), "S21a link network: a ring", links={"172.31.253.0/25": "a ring"})
        self.assertEqual(errors(complete(), links={}), [])   # none recorded: the hosts are read by the preflight

    def test_complete_refuses_a_null(self):
        spec = complete()
        spec["hosts"]["ai-node1"]["cidr"] = None
        one_error(self, spec, "hosts.ai-node1: cidr not set")

    def test_apply_true_refuses_a_null_without_complete(self):
        spec = complete(apply=("ai-node3",))
        spec["hosts"]["ai-node3"]["dhcp_start"] = None
        spec["hosts"]["ai-node3"]["dhcp_end"] = None
        one_error(self, spec, "apply is true", is_complete=False)

    def test_unknown_and_missing_keys(self):
        spec = complete()
        spec["hosts"]["ai-node1"]["mtu"] = 1400
        one_error(self, spec, "unknown key 'mtu'")
        spec = complete()
        del spec["hosts"]["ai-node1"]["gateway"]
        one_error(self, spec, "missing key 'gateway'")
        spec = complete()
        spec["uplink"] = "vmbr0"
        one_error(self, spec, "unknown key 'uplink'")

    def test_the_number_of_the_apply_is_there_and_is_a_whole_number_from_1(self):
        for good in (1, 2, 30):
            self.assertEqual([], errors({**complete(), "apply_round": good}))
        for bad in (None, 0, -1, 2.0, "2", True, [2]):
            with self.subTest(bad):
                one_error(self, {**complete(), "apply_round": bad}, "apply_round")
        spec = complete()
        del spec["apply_round"]
        one_error(self, spec, "missing key 'apply_round'")

    def test_a_host_outside_the_inventory_and_a_missing_host(self):
        spec = complete()
        spec["hosts"]["ai-node9"] = copy.deepcopy(spec["hosts"]["ai-node1"])
        self.assertTrue(any("ai-node9: not a Proxmox host" in e for e in errors(spec)))
        spec = complete()
        del spec["hosts"]["ai-node2"]
        one_error(self, spec, "hosts.ai-node2: missing")

    def test_apply_must_be_a_boolean(self):
        spec = complete()
        spec["hosts"]["ai-node1"]["apply"] = "yes"
        one_error(self, spec, "apply: must be true or false")

    def test_ids(self):
        for bad in ("Agentz1", "agent-z1", "1agentz", "agentzone1", ""):
            spec = complete()
            spec["hosts"]["ai-node1"]["zone"] = bad
            one_error(self, spec, "hosts.ai-node1.zone")
        spec = complete()
        spec["hosts"]["ai-node1"]["vnet"] = "vmbr1"
        one_error(self, spec, "looks like an interface")

    def test_no_shared_zone_or_vnet(self):
        spec = complete()
        spec["hosts"]["ai-node2"]["zone"] = "agentz1"
        one_error(self, spec, "every host has its own zone")
        spec = complete()
        spec["hosts"]["ai-node2"]["vnet"] = "agentv1"
        one_error(self, spec, "every host has its own zone")
        spec = complete()
        spec["hosts"]["ai-node2"]["vnet"] = "agentz2"
        one_error(self, spec, "same id")

    def test_cidr_shape(self):
        for bad, needle in (
            ("172.31.251.0/23", "not an IPv4 network written as its network address"),
            ("172.31.250.0/23", "is a /23"),
            ("172.31.251.0/25", "is a /25"),
            ("172.31.251.7/24", "not an IPv4 network"),
            ("fd00:1::/64", "not an IPv4 network"),
            ("203.0.113.0/24", "not private"),
        ):
            spec = complete()
            spec["hosts"]["ai-node1"]["cidr"] = bad
            found = errors(spec)
            self.assertTrue(any(needle in e for e in found), (bad, found))

    def test_every_network_of_the_avoid_list_is_refused(self):
        # One /24 inside each private network the plan says to avoid (A5 "Position"), and inside the S21a sample.
        inside = {
            "192.168.0.0/23": "192.168.1.0/24",
            "192.168.2.0/24": "192.168.2.0/24",
            "192.168.50.0/24": "192.168.50.0/24",
            "192.168.99.0/24": "192.168.99.0/24",
            "10.244.0.0/16": "10.244.7.0/24",
            "10.96.0.0/12": "10.100.0.0/24",
            "10.55.0.0/23": "10.55.1.0/24",
            "10.251.0.0/16": "10.251.3.0/24",
            "172.30.0.0/24": "172.30.0.0/24",
        }
        for avoided, cidr in inside.items():
            if avoided not in LINKS:
                self.assertIn(avoided, agent_pins.DENIED_NETWORKS)
            base = cidr.rsplit(".", 1)[0]
            spec = complete()
            spec["hosts"]["ai-node1"].update(
                cidr=cidr, gateway=f"{base}.1", dhcp_start=f"{base}.100", dhcp_end=f"{base}.199"
            )
            one_error(self, spec, f"overlaps {avoided}")

    def test_two_hosts_cannot_share_a_subnet(self):
        spec = complete()
        spec["hosts"]["ai-node2"].update(
            cidr="172.31.251.0/24", gateway="172.31.251.1", dhcp_start="172.31.251.100", dhcp_end="172.31.251.199"
        )
        one_error(self, spec, "overlaps ai-node1's 172.31.251.0/24")

    def test_gateway_and_range(self):
        cases = (
            ({"gateway": "172.31.252.1"}, "is outside"),
            ({"gateway": "172.31.251.0"}, "network or broadcast"),
            ({"gateway": "172.31.251.255"}, "network or broadcast"),
            ({"gateway": "fe80::1"}, "not an IPv4 address"),
            ({"gateway": "172.31.251.150"}, "holds the gateway"),
            ({"dhcp_start": "172.31.251.200"}, "is after dhcp_end"),
            ({"dhcp_end": "172.31.251.255"}, "network or broadcast"),
            ({"dhcp_start": "172.31.250.100"}, "is outside"),
            ({"dhcp_end": "2001:db8::1999"}, "not an IPv4 address"),
        )
        for change, needle in cases:
            spec = complete()
            spec["hosts"]["ai-node1"].update(change)
            found = errors(spec)
            self.assertTrue(any(needle in e for e in found), (change, found))

    def test_an_address_typed_in_the_pin_table_too_must_not_differ(self):
        pins = {"ai-node1": "172.31.251.1", "ai-node2": "172.31.252.1", "ai-node3": "172.31.253.1"}
        self.assertEqual(errors(complete(), pins=pins), [])
        pins["ai-node2"] = "172.31.252.254"
        one_error(self, complete(), "agent-pins.yaml says 172.31.252.254", pins=pins)
        self.assertEqual(errors(complete(), pins=dict.fromkeys(pins)), [])   # the committed form: null there


def module_text():
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(MODULE.glob("*.tf"))}


def code(text):
    """The file without its comments, so that a rule cannot be satisfied by a sentence about it."""
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def resource(text, kind, name):
    match = re.search(rf'resource "{kind}" "{name}" \{{\n(.*?)\n\}}(?:\n|$)', text, re.S)
    if match is None:
        raise AssertionError(f"no resource {kind}.{name}")
    return match.group(1)


class Module(unittest.TestCase):
    """The plan's S20b deliverables, read in the module's text."""

    def setUp(self):
        self.files = module_text()
        self.main = code(self.files["main.tf"])
        self.guard = code(self.files["guard.tf"])

    def test_own_state_and_no_default_on_any_variable(self):
        self.assertIn('backend "local" {}', self.files["backend.tf"])
        variables = code(self.files["variables.tf"])
        self.assertEqual(
            re.findall(r'variable "(\w+)"', variables), ["pve_endpoint", "pve_api_token", "pve_insecure", "apply_nodes"]
        )
        self.assertNotIn("default", variables)
        self.assertIn("sensitive   = true", variables)

    def test_the_certificate_of_the_api_is_always_verified(self):
        """The provider takes the switch, and the switch takes nothing but false."""
        self.assertIn("insecure  = var.pve_insecure\n", code(self.files["providers.tf"]))
        switch = re.search(r'(?ms)^variable "pve_insecure" \{\n(.*?)^\}', code(self.files["variables.tf"]))[1]
        self.assertRegex(switch, r"(?m)^  validation \{\n    condition     = var\.pve_insecure == false\n")

    def test_the_only_resources_are_the_sdn_objects_and_the_two_appliers(self):
        kinds = re.findall(r'resource "(\w+)" "(\w+)"', self.main)
        self.assertEqual(
            kinds,
            [
                ("proxmox_sdn_applier", "finalizer"),
                ("proxmox_sdn_zone_simple", "agent"),
                ("proxmox_sdn_vnet", "agent"),
                ("proxmox_sdn_subnet", "agent"),
                ("proxmox_sdn_applier", "apply"),
            ],
        )
        # No VM, no firewall object, no ACL and no token in this module.
        for text in self.files.values():
            for word in ("_vm", "firewall_", "_acl", "_token\"", "_role"):
                self.assertNotIn(f"proxmox_virtual_environment{word}", code(text))

    def test_zone_is_simple_one_host_and_asks_proxmox_for_no_dhcp(self):
        # With `dhcp` on any zone, an apply dies before the network reload on every host without the package dnsmasq.
        zone = resource(self.main, "proxmox_sdn_zone_simple", "agent")
        self.assertIn("for_each = local.hosts", zone)
        self.assertIn("nodes = [each.key]", zone)
        for text in (zone, code(self.guard)):
            self.assertNotRegex(text, r"(?m)^\s*(dhcp|ipam)\s*=")

    def test_vnet_isolates_ports(self):
        vnet = resource(self.main, "proxmox_sdn_vnet", "agent")
        self.assertIn("isolate_ports = local.fixed.isolate_ports", vnet)
        self.assertRegex(self.guard, r"isolate_ports\s+= true")
        self.assertRegex(self.guard, r"vlan_aware\s+= false")
        self.assertNotIn("tag", vnet)

    def test_subnet_has_no_proxmox_snat_and_no_dhcp_range(self):
        subnet = resource(self.main, "proxmox_sdn_subnet", "agent")
        self.assertIn("snat = local.fixed.snat", subnet)
        # Proxmox's SNAT brings a conntrack rule for every guest's firewall bridge; the outer table translates instead.
        self.assertRegex(self.guard, r"snat\s+= false")
        self.assertIn("gateway = each.value.gateway", subnet)
        self.assertNotIn("dhcp", subnet)
        # The range is the host service's: a change of it must not reload the network of three hosts.
        self.assertRegex(self.guard, r'sdn_rows = .*\["zone", "vnet", "cidr", "gateway"\]')

    def test_nothing_is_created_for_a_row_that_is_not_applied(self):
        self.assertIn("if row.apply == true", self.guard)
        for kind, name in (("proxmox_sdn_applier", "finalizer"), ("proxmox_sdn_applier", "apply")):
            self.assertIn("count = length(local.hosts) > 0 ? 1 : 0", resource(self.main, kind, name))

    def test_one_apply_per_run_and_the_removal_is_applied_last(self):
        finalizer = resource(self.main, "proxmox_sdn_applier", "finalizer")
        self.assertIn("on_create  = false", finalizer)
        self.assertIn("on_destroy = true", finalizer)
        self.assertIn("depends_on = [proxmox_sdn_applier.finalizer]", resource(self.main, "proxmox_sdn_zone_simple", "agent"))
        applier = resource(self.main, "proxmox_sdn_applier", "apply")
        self.assertIn("on_create  = true", applier)
        self.assertIn("on_destroy = false", applier)
        # The values, for a new host; and each object, for one that is only set back to them (somebody changed it in Proxmox).
        triggers = re.search(r"replace_triggered_by = \[([^\]]*)\]", applier)[1]
        after = re.search(r"depends_on = \[([^\]]*)\]", applier)[1]
        objects = ["proxmox_sdn_zone_simple.agent", "proxmox_sdn_vnet.agent", "proxmox_sdn_subnet.agent"]
        self.assertCountEqual(["terraform_data.config", *objects], [name.strip() for name in triggers.split(",") if name.strip()])
        self.assertCountEqual(objects, [name.strip() for name in after.split(",") if name.strip()])
        self.assertIn("triggers_replace = sha256(jsonencode({ hosts = local.sdn_rows, fixed = local.fixed, round = local.apply_round }))",
                      self.guard)

    def test_a_higher_apply_round_replaces_the_trigger_and_no_object_of_proxmox_takes_it(self):
        config = resource(self.guard, "terraform_data", "config")
        self.assertEqual(1, config.count("local.apply_round"))
        self.assertEqual(1, self.guard.count("round = local.apply_round"))
        for name, text in self.files.items():
            if name != "guard.tf":
                self.assertNotIn("apply_round", code(text), name)

    def test_the_guards_are_in_the_module(self):
        for needle in (
            "local.apply_round >= 1",
            "var.apply_nodes",
            "length(local.incomplete) == 0",
            "length(distinct(local.zones)) == length(local.zones)",
            'endswith(row.cidr, "/24")',
        ):
            self.assertIn(needle, self.guard)

    def test_no_ipv6_and_no_uplink_bridge_in_the_module(self):
        for name, text in self.files.items():
            body = code(text)
            self.assertNotRegex(body, r"(?i)\bipv6\b|::", name)
            self.assertNotIn("vmbr0", body, name)

    def test_provider_is_bpg_and_below_v1(self):
        versions = code(self.files["versions.tf"])
        self.assertIn('source = "bpg/proxmox"', versions)
        self.assertIn('version = "~> 0.127"', versions)

    def test_the_two_operator_modules_pin_the_same_provider_version(self):
        # One operator identity applies this module and the firewall module (S21b): one constraint, so that
        # the names CI validates are the names of the version both applies use.
        pin = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.M)
        sibling = (ROOT / "kubernetes/infra/relay-agent-firewall/versions.tf").read_text(encoding="utf-8")
        self.assertEqual(pin.findall(code(self.files["versions.tf"])), pin.findall(code(sibling)))
        self.assertEqual(1, len(pin.findall(code(sibling))))

    def test_ci_validates_both_modules_against_the_lock_file(self):
        workflow = (ROOT / ".gitea/workflows/relay-agent-sdn.yaml").read_text(encoding="utf-8")
        inits = [line.strip() for line in workflow.splitlines() if line.strip().startswith("tofu init")]
        self.assertEqual(["tofu init -backend=false -input=false -lockfile=readonly"] * 2, inits)
        for module in ("kubernetes/infra/relay-agent-sdn", "kubernetes/infra/relay-agent-firewall"):
            self.assertIn(f"cd {module}\n", workflow)
            self.assertIn(f'- "{module}/**"', workflow)
        self.assertEqual(2, workflow.count("tofu validate\n"))
        self.assertIn("python3 scripts/relay_agent_firewall.py check\n", workflow)
        for word in ("continue-on-error", "|| true", "needs:", "matrix:"):
            self.assertNotIn(word, "\n".join(l for l in workflow.splitlines() if not l.lstrip().startswith("#")))

    def test_ci_names_nothing_the_tree_has_not_and_every_module_it_inits_has_a_lock_file(self):
        """The job runs on the change that brings it. A step or a path filter for a file that comes later cannot pass, and
        an init with -lockfile=readonly cannot pass without the lock file."""
        workflow = agent_pins.load_yaml(ROOT / ".gitea/workflows/relay-agent-sdn.yaml")
        (job,) = workflow["jobs"].values()
        steps = "\n".join(step.get("run", "") for step in job["steps"])
        # After `init -backend=false` it ends with "Backend initialization required".
        self.assertNotRegex(steps, r"(?m)\btofu( -chdir=\S+)? providers\s*$")
        named = {path.removesuffix("/.terraform")   # what an init makes, and the step's trap takes away
                 for path in re.findall(r"\b(?:kubernetes/infra|scripts)/[\w./-]*[\w-]", steps)}
        # `on` is read by YAML 1.1 as the boolean true.
        for event in workflow.get("on", workflow.get(True)).values():
            named |= {path.removesuffix("/**") for path in event["paths"]}
        for path in sorted(named):
            with self.subTest(path):
                self.assertTrue((ROOT / path).exists(), "named by the workflow and not in the tree")
        modules = {path for path in named if (ROOT / path / "versions.tf").is_file()}
        self.assertLessEqual({"kubernetes/infra/relay-agent-sdn", "kubernetes/infra/relay-agent-firewall"}, modules)
        locked = {}
        for module in sorted(modules):
            with self.subTest(module):
                lock = (ROOT / module / ".terraform.lock.hcl").read_text(encoding="utf-8")
                self.assertRegex(lock, r'"h1:[A-Za-z0-9+/]{43}="')
                locked[module] = re.findall(r'provider "([^"]+)" \{\n\s+version\s+= "([^"]+)"\n\s+constraints = "([^"]+)"', lock)
        versions = {name: version for found in locked.values() for name, version, _ in found}
        for module, found in locked.items():
            self.assertEqual([("registry.opentofu.org/bpg/proxmox", versions["registry.opentofu.org/bpg/proxmox"], "~> 0.127")],
                             found, f"{module}: one provider, in the one version that CI validates")


class Deadman(unittest.TestCase):
    """The dead-man script, as text. Its behaviour is scripts/tests/test-relay-agent-sdn-deadman.sh."""

    def setUp(self):
        self.text = (ROOT / "scripts/relay-agent-sdn-deadman.sh").read_text(encoding="utf-8")

    def test_it_saves_and_restores_the_main_file_and_refuses_a_staged_one(self):
        self.assertIn('MAIN_FILE="${TEST_ROOT}/etc/network/interfaces"', self.text)
        self.assertIn('STAGED_FILE="${TEST_ROOT}/etc/network/interfaces.new"', self.text)
        arm = self.text[self.text.index("cmd_arm() {"):self.text.index("cmd_status() {")]
        fire = self.text[self.text.index("cmd_fire() {"):self.text.index("main() {")]
        # The refusal comes before anything is saved or started.
        self.assertLess(arm.index('-e "$STAGED_FILE"'), arm.index("mkdir -p"))
        self.assertLess(arm.index('-e "$STAGED_FILE"'), arm.index("systemd-run --unit"))
        self.assertIn('cmp -s -- "$MAIN_FILE" "$STATE_DIR/interfaces.saved"', arm)
        # The restore and the removal of a staged file both come before the reload.
        self.assertLess(fire.index('"$STATE_DIR/interfaces.saved" "$MAIN_FILE"'), fire.index("ifreload -a"))
        self.assertLess(fire.index('mv -f -- "$STAGED_FILE"'), fire.index("ifreload -a"))

    def test_it_restores_the_sdn_file_and_reloads(self):
        self.assertIn('SDN_FILE="${TEST_ROOT}/etc/network/interfaces.d/sdn"', self.text)
        self.assertIn("ifreload -a", self.text)
        self.assertIn("DEFAULT_MINUTES=10", self.text)
        self.assertIn('--on-active="${minutes}min"', self.text)

    def test_the_saved_copy_is_not_where_interfaces_sources_files(self):
        state = re.search(r'^STATE_DIR="\$\{TEST_ROOT\}(.*)"$', self.text, re.M).group(1)
        self.assertFalse(state.startswith("/etc/network"), state)

    def test_it_never_writes_to_the_cluster_filesystem(self):
        for line in self.text.splitlines():
            if line.lstrip().startswith("#") or line.lstrip().startswith("log "):
                continue
            self.assertNotIn("/etc/pve", line)
            self.assertNotIn("pvesh", line)

    def test_unix_line_endings(self):
        for path in (ROOT / "scripts/relay-agent-sdn-deadman.sh", ROOT / "scripts/tests/test-relay-agent-sdn-deadman.sh"):
            self.assertNotIn(b"\r", path.read_bytes(), path.name)


class Docs(unittest.TestCase):
    def test_runbook_carries_the_safety_the_plan_requires(self):
        text = (ROOT / "docs/runbooks/relay-agent-sdn.md").read_text(encoding="utf-8")
        for needle in (
            "## Preconditions",
            "## Apply",
            "## Rollback",
            "## If a timer fired",
            "relay-agent-sdn-deadman",
            "on every host",
            "pvecm status",
            "etcd status",
            "nf_conntrack_count",
            "No VM is attached",
            "apply_nodes",
            "results/s20-readback.md",
            # A staged network change would go live with the apply's reload.
            "test ! -e /etc/network/interfaces.new && echo no-pending",
            "interfaces.sha256.before",
            "main-unchanged",
            "NOT ARMED, DO NOT APPLY",
            # The outer table is loaded before the VNet exists, and the binary that planned is named.
            "relay-agent-outer-filter check --require-enabled",
            "-lockfile=readonly",
            "tofu providers",
        ):
            self.assertIn(needle, text)

    def test_network_plan_points_at_the_list(self):
        text = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
        self.assertIn("kubernetes/infra/relay-agent-sdn/vnets.yaml", text)
        for node in NODES:
            self.assertRegex(text, rf"\| Relay agent VNet on `{node}` \|")
        # A row says "not chosen" exactly while the list has no /24 for that host.
        for node, row in COMMITTED["hosts"].items():
            line = next(l for l in text.splitlines() if f"Relay agent VNet on `{node}`" in l)
            if row["cidr"] is None:
                self.assertIn("not chosen", line)
            else:
                self.assertIn(f"`{row['cidr']}`", line)


if __name__ == "__main__":
    unittest.main()
