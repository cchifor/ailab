"""relay_agent_vnet_dns: DHCP and DNS on a Proxmox host for its agent VNet (stage S20c of the relay VM-per-agent
provider plan).

Offline: no host, no Proxmox, no Ansible. Pinned here:

  * the listener check (ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns-check.py), loaded as the
    real file and run against a fake `ss`, `ip` and `systemctl`: ports 53 and 67 may be held by this estate's own
    service on the agent VNet only, never on vmbr0, a wildcard or loopback; before the VNet exists nothing may hold
    them; the default unit must be masked and idle, and no unit runs that Proxmox stops at a network reload;
  * no SDN zone asks Proxmox for DHCP: with one, an apply fails its reload on every host without the package;
  * the service (files/relay-agent-vnet-dns.py): the n-th VMID has the n-th address, a card nobody knows has none, and
    dnsmasq runs only while the bridge and the outer table are there;
  * the configuration: the directives plan A5 "DNS" asks for, addresses for known cards only, rebind-domain-ok for the
    estate zone only, no router-advertisement option;
  * the role: off by default and then inert, the VNet without a default, the default unit masked BEFORE the package is
    installed, only `dnsmasq-base` installed, the install refused when it would change a package that is there,
    unattended-upgrades only where the host asks for it and limited to dnsmasq, a rollback that is refused while the bridge
    exists, and the host play, site.yml, the justfile and the runbook carrying the role.

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vnet_dns.py" -v
"""
import importlib.util
import io
import ipaddress
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_outer_filter  # noqa: E402
import relay_agent_sdn  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_vnet_dns"
SCRIPT = ROLE / "files/relay-agent-vnet-dns-check.py"
SERVICE = ROLE / "files/relay-agent-vnet-dns.py"
TEMPLATE = ROLE / "templates/dnsmasq.conf.j2"
UNIT_TEMPLATE = ROLE / "templates/relay-agent-vnet-dns.service.j2"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-vnet-dns.md"


def load(name, path):
    """No bytecode next to the script: the role's files directory holds what is copied to the host and nothing else."""
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = before


check = load("relay_agent_vnet_dns_check", SCRIPT)
service = load("relay_agent_vnet_dns_service", SERVICE)

# Test-only values. 198.51.100.0/24 is a documentation range: the real /24s are the operator's choice (S20b).
VNET = "testvn1"
GATEWAY = "198.51.100.1"
DNSMASQ = 'users:(("dnsmasq",pid=4242,fd=7))'
UNIT = "relay-agent-vnet-dns.service"
CGROUP = "0::/system.slice/{unit}\n"
SSHD = 'users:(("sshd",pid=900,fd=3))'
PVEPROXY = 'users:(("pveproxy",pid=1500,fd=6))'

# What every host shows whatever dnsmasq does: none of it is on port 53 or 67.
OTHER_LISTENERS = (
    f"tcp   LISTEN 0      128          0.0.0.0:22         0.0.0.0:*    {SSHD}\n"
    f"tcp   LISTEN 0      4096               *:8006             *:*    {PVEPROXY}\n"
    'udp   UNCONN 0      0       192.168.0.4:5405       0.0.0.0:*    users:(("corosync",pid=1300,fd=28))\n'
    'udp   UNCONN 0      0         127.0.0.1:323        0.0.0.0:*    users:(("chronyd",pid=800,fd=5))\n'
)
# What the committed service showed with a real dnsmasq: DNS on the gateway address, DHCP bound to the VNet device.
VNET_LISTENERS = (
    f"udp   UNCONN 0      0      {GATEWAY}:53         0.0.0.0:*    {DNSMASQ}\n"
    f"tcp   LISTEN 0      32     {GATEWAY}:53         0.0.0.0:*    {DNSMASQ}\n"
    f"udp   UNCONN 0      0      0.0.0.0%{VNET}:67         0.0.0.0:*    {DNSMASQ}\n"
)


def ip_json(vnet, *addresses):
    return json.dumps([{"ifname": vnet, "addr_info": [{"local": a} for a in addresses]}])


class Host:
    """A fake host: answers the four commands the check runs and records them."""

    def __init__(self, ss=OTHER_LISTENERS, enabled="masked", active="inactive", vnets=None, ss_code=0,
                 instances=(UNIT,), list_code=0, service=None):
        self.ss, self.ss_code = ss, ss_code
        self.enabled, self.active = enabled, active
        self.vnets = {VNET: [GATEWAY]} if vnets is None else vnets
        # The units that run: by default this host's own service, which waits for its bridge or serves it.
        self.instances = instances
        # What `is-active` says of the service, one answer after the other; the last one stays. None: from `instances`.
        self.service = service
        self.list_code = list_code
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv == ["ss", "-H", "-lntup"]:
            return check.Result(self.ss_code, self.ss)
        if argv == ["systemctl", "is-enabled", "dnsmasq.service"]:
            return check.Result(0 if self.enabled == "enabled" else 1, self.enabled + "\n")
        if argv == ["systemctl", "is-active", "dnsmasq.service"]:
            return check.Result(0 if self.active == "active" else 3, self.active + "\n")
        if argv == ["systemctl", "is-active", UNIT]:
            asked = sum(call == argv for call in self.calls) - 1
            said = ("active" if UNIT in self.instances else "inactive") if self.service is None \
                else self.service[min(asked, len(self.service) - 1)]
            return check.Result(0 if said == "active" else 3, said + "\n")
        if argv == ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend",
                    "dnsmasq@*.service"]:
            lines = [f"{unit} loaded active running dnsmasq (zone)\n" for unit in self.instances if unit.startswith("dnsmasq@")]
            return check.Result(self.list_code, "".join(lines))
        if argv[:5] == ["ip", "-j", "addr", "show", "dev"]:
            if argv[5] not in self.vnets:
                return check.Result(1, "")
            return check.Result(0, ip_json(argv[5], *self.vnets[argv[5]]))
        raise AssertionError(f"unexpected command: {argv}")


def run(host, *argv, root=None, proc_root=None):
    out = io.StringIO()
    code = check.main(list(argv), runner=host, root=root or FIXTURE_ROOT, out=out,
                      proc_root=proc_root or FIXTURE_PROC, pause=lambda seconds: host.calls.append(["pause", seconds]))
    return code, out.getvalue()


def proc_with(root, units):
    """A stand-in for /proc: {pid: unit} becomes <root>/<pid>/cgroup."""
    for pid, unit in units.items():
        (root / str(pid)).mkdir(parents=True, exist_ok=True)
        (root / str(pid) / "cgroup").write_text(CGROUP.format(unit=unit), encoding="utf-8")
    return root


def render(**changes):
    values = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    values["relay_agent_vnet_dns_interface"] = VNET
    values["relay_agent_vnet_dns_cidr"] = "198.51.100.0/24"
    values["relay_agent_vnet_dns_gateway"] = GATEWAY
    values.update(changes)
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True,
                             trim_blocks=True)
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**values)


def directives(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def host_with(root, conf=None, zones=None):
    """A stand-in for / with the service's configuration, and Proxmox's list of SDN zones when it is given."""
    (root / check.CONF).parent.mkdir(parents=True, exist_ok=True)
    (root / check.CONF).write_text(render() if conf is None else conf, encoding="utf-8")
    if zones is not None:
        (root / check.ZONES).parent.mkdir(parents=True, exist_ok=True)
        (root / check.ZONES).write_text(zones, encoding="utf-8")
    return root


# What a host looks like when the role and S20b have both applied. Made in setUpModule, not at import: a discover run
# imports every test module first, and a cleanup registered at import would belong to whichever module was running.
FIXTURE_ROOT = FIXTURE_PROC = None


def setUpModule():
    global FIXTURE_ROOT, FIXTURE_PROC
    fixture = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(fixture.cleanup)
    FIXTURE_ROOT = host_with(Path(fixture.name) / "root", zones="simple: agentz3\n\tnodes ai-node3\n")
    FIXTURE_PROC = proc_with(Path(fixture.name) / "proc", {4242: UNIT})


class ListenerCheck(unittest.TestCase):
    def test_before_a_vnet_exists_nothing_may_listen(self):
        code, out = run(Host())
        self.assertEqual(0, code, out)
        self.assertIn("0 failed (no VNet named: nothing may listen on 53 or 67)", out)

    def test_before_a_vnet_exists_any_listener_fails(self):
        code, out = run(Host(ss=OTHER_LISTENERS + VNET_LISTENERS))
        self.assertEqual(1, code)
        self.assertEqual(3, out.count("FAIL: "), out)
        self.assertIn("is outside the agent VNets (none named)", out)

    def test_dnsmasq_on_the_vnet_passes(self):
        code, out = run(Host(ss=OTHER_LISTENERS + VNET_LISTENERS), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(0, code, out)
        self.assertIn(f"note: udp 0.0.0.0%{VNET}:67 is dnsmasq on {VNET}", out)
        self.assertIn(f"note: udp {GATEWAY}:53 is dnsmasq on {VNET}", out)

    def test_the_default_unit_listening_everywhere_fails(self):
        # What the Debian package does on install when the unit is not masked first.
        everywhere = (
            f"udp   UNCONN 0      0            0.0.0.0:53         0.0.0.0:*    {DNSMASQ}\n"
            f"tcp   LISTEN 0      32           0.0.0.0:53         0.0.0.0:*    {DNSMASQ}\n"
            f"udp   UNCONN 0      0               [::]:53            [::]:*    {DNSMASQ}\n"
        )
        code, out = run(Host(ss=OTHER_LISTENERS + everywhere, enabled="enabled", active="active"), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("FAIL: dnsmasq.service is enabled, not masked", out)
        self.assertIn("FAIL: dnsmasq.service is active", out)
        self.assertIn("FAIL: udp 0.0.0.0:53 is outside the agent VNets", out)
        self.assertIn("FAIL: udp :::53 is outside the agent VNets", out)

    def test_a_listener_on_the_lan_bridge_fails(self):
        for local in ("192.168.2.4:53", "0.0.0.0%vmbr0:67", "0.0.0.0%vmbr0v2:67", "127.0.0.1:53", "*:67", "[fe80::1]%vmbr0v2:53"):
            with self.subTest(local=local):
                ss = VNET_LISTENERS + f"udp   UNCONN 0      0      {local}    0.0.0.0:*    {DNSMASQ}\n"
                code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
                self.assertEqual(1, code, out)
                self.assertEqual(1, out.count("FAIL: "), out)
                self.assertIn("is outside the agent VNets", out)

    def test_an_unscoped_dhcp_wildcard_fails_even_with_the_vnet_up(self):
        # dnsmasq binds DHCP to the device only when it serves exactly one interface. If it does not on the
        # estate, port 67 is open on every interface, vmbr0 included: that must not read as a pass.
        ss = VNET_LISTENERS.replace(f"0.0.0.0%{VNET}:67", "0.0.0.0:67")
        code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("FAIL: udp 0.0.0.0:67 is outside the agent VNets", out)
        self.assertIn(f"FAIL: no dnsmasq UDP listener on port 67 for {VNET}", out)

    def test_a_link_local_listener_scoped_to_the_vnet_passes(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      [fe80::be24:11ff:fe00:1]%{VNET}:53    [::]:*    {DNSMASQ}\n"
        code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(0, code, out)

    def test_another_process_on_the_port_fails(self):
        ss = VNET_LISTENERS + f'udp   UNCONN 0      0      {GATEWAY}:53    0.0.0.0:*    users:(("named",pid=7,fd=5))\n'
        code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("is not dnsmasq", out)

    def test_a_listener_with_no_process_shown_fails(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      {GATEWAY}:53    0.0.0.0:*\n"
        code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("no process shown (run as root)", out)

    def test_a_vnet_without_its_listeners_fails(self):
        for missing, port in ((f"{GATEWAY}:53         0.0.0.0:*    {DNSMASQ}\n", 53), (f"%{VNET}:67", 67)):
            with self.subTest(port=port):
                ss = "".join(line for line in VNET_LISTENERS.splitlines(keepends=True)
                             if not (line.startswith("udp") and missing.split()[0] in line))
                code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
                self.assertEqual(1, code, out)
                self.assertIn(f"FAIL: no dnsmasq UDP listener on port {port} for {VNET}", out)

    def test_a_second_vnet_is_checked_on_its_own(self):
        host = Host(ss=VNET_LISTENERS, vnets={VNET: [GATEWAY], "testvn2": ["203.0.113.1"]})
        code, out = run(host, "--interface", VNET, "--vnet", VNET, "--vnet", "testvn2")
        self.assertEqual(1, code)
        self.assertIn("FAIL: no dnsmasq UDP listener on port 53 for testvn2", out)
        self.assertIn("FAIL: no dnsmasq UDP listener on port 67 for testvn2", out)
        self.assertNotIn(f"for {VNET}", out)

    def test_a_listener_on_an_address_of_another_interface_is_not_taken_for_the_vnet(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      198.51.100.9:53    0.0.0.0:*    {DNSMASQ}\n"
        code, out = run(Host(ss=ss), "--interface", VNET, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("FAIL: udp 198.51.100.9:53 is outside the agent VNets", out)

    def test_what_cannot_be_read_is_not_a_pass(self):
        cases = {
            "ss failed": Host(ss="", ss_code=1),
            "ss garbled": Host(ss="udp UNCONN\n"),
            "ss without a port": Host(ss="udp UNCONN 0 0 nonsense 0.0.0.0:*\n"),
            "no such interface": Host(ss=VNET_LISTENERS, vnets={}),
        }
        for name, host in cases.items():
            with self.subTest(name=name):
                code, out = run(host, "--interface", VNET, "--vnet", VNET)
                self.assertEqual(2, code, out)
                self.assertIn("UNREADABLE", out)

    def test_bad_arguments_are_refused_before_any_command_runs(self):
        for argv in (["--vnet", "a b"], ["--vnet", "x" * 16], ["--zone", "agentz3"], ["--nope"], ["--vnet", VNET],
                     ["--interface", "vmbr0"], ["--interface", "vmbr0v2"], ["--interface", "lo"], ["--interface", "a b"]):
            with self.subTest(argv=argv):
                host = Host()
                code, _ = run(host, *argv)
                self.assertEqual(2, code)
                self.assertEqual([], host.calls)

    def test_it_only_reads(self):
        host = Host(ss=VNET_LISTENERS)
        run(host, "--interface", VNET, "--vnet", VNET)
        self.assertEqual([["systemctl", "is-enabled", "dnsmasq.service"],
                          ["systemctl", "is-active", "dnsmasq.service"],
                          ["ss", "-H", "-lntup"],
                          ["ip", "-j", "addr", "show", "dev", VNET],
                          ["systemctl", "is-active", UNIT],
                          ["pause", check.LIVES_S],
                          ["systemctl", "is-active", UNIT],
                          ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend",
                           "dnsmasq@*.service"]], host.calls)
        source = SCRIPT.read_text(encoding="utf-8")
        for word in ("open(", "write_text", "unlink", "socket", "urllib", "restart", "mask\"", "os.remove"):
            self.assertNotIn(word, source, word)


class Unit(unittest.TestCase):
    """The listeners must be this estate's own service: not the default unit's, and not one that Proxmox manages."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = host_with(Path(self.tmp.name) / "root")
        self.proc = Path(self.tmp.name) / "proc"

    def run_check(self, host, units, *argv):
        return run(host, *(argv or ("--interface", VNET, "--vnet", VNET)), root=self.root,
                   proc_root=proc_with(self.proc, units))

    def test_a_listener_of_another_unit_fails(self):
        for unit in ("dnsmasq.service", "dnsmasq@agentz3.service", "session-3.scope", "init.scope"):
            with self.subTest(unit=unit):
                code, out = self.run_check(Host(ss=VNET_LISTENERS), {4242: unit})
                self.assertEqual(1, code, out)
                self.assertIn(f"of {unit}, not {UNIT}", out)

    def test_every_process_that_holds_the_socket_is_read(self):
        # dnsmasq forks for a TCP query: ss then shows two pids on the listener. One outside the unit fails.
        shared = 'users:(("dnsmasq",pid=4242,fd=7),("dnsmasq",pid=4300,fd=7))'
        ss = VNET_LISTENERS.replace(f"tcp   LISTEN 0      32     {GATEWAY}:53         0.0.0.0:*    {DNSMASQ}",
                                    f"tcp   LISTEN 0      32     {GATEWAY}:53         0.0.0.0:*    {shared}")
        self.assertIn("pid=4300", ss)
        code, out = self.run_check(Host(ss=ss), {4242: UNIT, 4300: UNIT})
        self.assertEqual(0, code, out)
        code, out = self.run_check(Host(ss=ss), {4242: UNIT, 4300: "dnsmasq@other.service"})
        self.assertEqual(1, code, out)
        self.assertEqual(1, out.count("FAIL: "), out)
        self.assertIn("pid 4300 of dnsmasq@other.service", out)

    def test_the_service_must_be_active_with_the_vnet_and_before_it(self):
        """Before the bridge is there nothing listens, so a service that ended at its start shows here or nowhere: the release
        would count as applied, and the SDN apply, which reloads the network of every host, would go ahead."""
        code, out = self.run_check(Host(ss=VNET_LISTENERS, instances=[]), {4242: UNIT})
        self.assertEqual(1, code, out)
        self.assertIn(f"FAIL: {UNIT} is inactive, not active", out)
        for said in ("inactive", "activating", "failed", ""):  # `activating`: it ended, and systemd starts it again soon
            with self.subTest(said=said):
                code, out = self.run_check(Host(service=[said]), {}, "--interface", VNET)
                self.assertEqual(1, code, out)
                self.assertIn(f"FAIL: {UNIT} is {said or 'unknown'}, not active", out)
        code, out = self.run_check(Host(), {}, "--interface", VNET)
        self.assertEqual(0, code, out)
        self.assertIn("0 failed (no VNet named: nothing may listen on 53 or 67)", out)

    def test_a_service_that_ends_at_each_start_is_not_active(self):
        """Such a unit is `active` for the moment its program lives. Asked again after it, it is not; and systemd waits longer
        than that before the next start, so both answers cannot fall into two such moments."""
        code, out = self.run_check(Host(service=["active", "activating"]), {}, "--interface", VNET)
        self.assertEqual(1, code, out)
        self.assertIn(f"FAIL: {UNIT} is activating {check.LIVES_S} s after it was active", out)
        again = int(re.search(r"(?m)^RestartSec=(\d+)$", UNIT_TEMPLATE.read_text(encoding="utf-8"))[1])
        self.assertLess(check.LIVES_S, again)
        # The first answer is the end of it when it is not `active`.
        host = Host(service=["activating", "active"])
        self.assertEqual(1, self.run_check(host, {}, "--interface", VNET)[0])
        self.assertNotIn(["pause", check.LIVES_S], host.calls)

    def test_a_unit_that_proxmox_stops_at_a_reload_fails_also_without_the_vnet(self):
        code, out = self.run_check(Host(instances=[UNIT, "dnsmasq@agentz3.service"]), {}, "--interface", VNET)
        self.assertEqual(1, code, out)
        self.assertEqual(1, out.count("FAIL: "), out)
        self.assertIn("FAIL: dnsmasq@agentz3.service is active", out)
        # Which is why the service has another name.
        self.assertFalse(UNIT.startswith("dnsmasq@"))
        self.assertEqual(UNIT, check.SERVICE)
        self.assertEqual(UNIT, UNIT_TEMPLATE.name.removesuffix(".j2"))

    def test_a_unit_that_cannot_be_read_is_not_a_pass(self):
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {})  # no /proc/4242
        self.assertEqual(2, code, out)
        self.assertIn("UNREADABLE", out)
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242" / "cgroup").write_text("\n", encoding="utf-8")
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {})
        self.assertEqual(2, code, out)
        code, out = self.run_check(Host(ss=VNET_LISTENERS, list_code=1), {4242: UNIT})
        self.assertEqual(2, code, out)
        nopid = VNET_LISTENERS.replace("pid=4242,", "")
        code, out = self.run_check(Host(ss=nopid), {4242: UNIT})
        self.assertEqual(1, code, out)
        self.assertIn("no pid shown for dnsmasq", out)

    def test_the_unit_is_read_from_a_hybrid_cgroup_file_too(self):
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242" / "cgroup").write_text(
            f"12:pids:/system.slice/other.service\n1:name=systemd:/system.slice/{UNIT}\n"
            "0::/system.slice/other.service\n", encoding="utf-8")
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {})
        self.assertEqual(0, code, out)

    def test_a_vnet_without_its_interface_is_refused(self):
        host = Host(ss=VNET_LISTENERS)
        code, out = run(host, "--vnet", VNET)
        self.assertEqual(2, code, out)
        self.assertIn("--vnet needs --interface", out)
        self.assertEqual([], host.calls)

    def test_the_outer_table_and_the_guest_configurations_come_first(self):
        text = UNIT_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("\nRequisite=relay-agent-outer-filter.service\n", text)
        self.assertIn("\nAfter=relay-agent-outer-filter.service pve-cluster.service network.target\n", text)
        self.assertIn("\nExecStart=/usr/local/sbin/relay-agent-vnet-dns serve\n", text)
        self.assertIn("\nRestart=always\n", text)
        self.assertIn("\nWantedBy=multi-user.target\n", text)


class NoDhcpByProxmox(unittest.TestCase):
    """pve-network 1.6.5: one zone with `dhcp`, and the reload of every SDN apply dies on each host without the package."""

    def test_the_check_refuses_a_zone_with_dhcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = host_with(Path(tmp), zones="simple: other\n\tipam pve\n\nsimple: agentz3\n\tdhcp dnsmasq\n\tnodes ai-node3\n")
            code, out = run(Host(), "--interface", VNET, root=root)
            self.assertEqual(1, code, out)
            self.assertIn("FAIL: SDN zone agentz3 has DHCP by Proxmox", out)
            host_with(root, zones="simple: agentz3\n\tnodes ai-node3\n")
            self.assertEqual(0, run(Host(), "--interface", VNET, root=root)[0])

    def test_the_module_asks_for_none(self):
        for path in sorted((ROOT / "kubernetes/infra/relay-agent-sdn").glob("*.tf")):
            code = "\n".join(line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
            self.assertNotRegex(code, r"(?m)^\s*(dhcp|ipam|dhcp_range|dhcp_dns_server)\s*=", path.name)


class Configuration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def check(self, text):
        return run(Host(ss=VNET_LISTENERS), "--interface", VNET, "--vnet", VNET, root=host_with(self.root, text))

    def test_the_rendered_file_passes_and_a_missing_one_fails(self):
        code, out = self.check(render())
        self.assertEqual(0, code, out)
        (self.root / check.CONF).unlink()
        code, out = run(Host(ss=VNET_LISTENERS), "--interface", VNET, "--vnet", VNET, root=self.root)
        self.assertEqual(1, code)
        self.assertIn("dnsmasq.conf is missing", out)

    def test_each_directive_is_required(self):
        full = render()
        for directive in check.REQUIRED_DIRECTIVES:
            with self.subTest(directive=directive):
                kept = [line for line in full.splitlines() if line.split("=", 1)[0].strip() != directive]
                code, out = self.check("\n".join(kept) + "\n")
                self.assertEqual(1, code, out)
                self.assertIn(f"lacks {directive}", out)
        code, out = self.check(full.replace("\nstop-dns-rebind\n", "\n# stop-dns-rebind\n"))
        self.assertEqual(1, code)
        self.assertIn("lacks stop-dns-rebind", out)

    def test_no_line_may_serve_the_lan_or_anybody_who_asks(self):
        # The operator's rule: DHCP and DNS serve ONLY the VNet, never a bridge of the LAN.
        for line, needle in (("interface=vmbr0", "serves another interface"), (f"interface={VNET},vmbr0", "serves another interface"),
                             ("interface=vmbr0v2", "serves another interface"), (f"interface={VNET},vmbr0v2", "serves another interface"),
                             ("interface=*", "serves another interface"), ("listen-address=192.168.2.4", "may listen on"),
                             ("listen-address=0.0.0.0", "may listen on"), ("bind-interfaces", "may listen on"),
                             ("dhcp-relay=198.51.100.1,192.168.0.1", "may listen on"), ("conf-dir=/etc/dnsmasq.d", "this file only"),
                             ("enable-ra", "no router advertisement"),
                             ("dhcp-range=198.51.100.100,198.51.100.199,1h", "gives addresses to anybody"),
                             ("dhcp-range=set:x,2001:db8::,static,64,infinite", "sets an IPv6 dhcp-range"),
                             ("dhcp-range=::,constructor:testvn1,ra-only", "sets an IPv6 dhcp-range")):
            with self.subTest(line=line):
                code, out = self.check(render() + line + "\n")
                self.assertEqual(1, code, out)
                self.assertIn(needle, out)
        for gone in (f"interface={VNET}", "except-interface=vmbr0", "except-interface=vmbr0v2", "except-interface=lo", "dhcp-ignore=tag:!known"):
            with self.subTest(gone=gone):
                code, out = self.check(render().replace(f"\n{gone}\n", "\n"))
                self.assertEqual(1, code, out)
                self.assertIn(f"lacks {gone}", out)

    def test_it_holds_what_the_plan_asks_for_and_nothing_else(self):
        self.assertEqual(["bind-dynamic", f"interface={VNET}", "except-interface=lo", "except-interface=vmbr0",
                          "except-interface=vmbr0v2", "user=dnsmasq", "no-hosts", "pid-file=/run/relay-agent-vnet-dns/dnsmasq.pid", "dhcp-range=198.51.100.0,static,255.255.255.0,1h",
                          "dhcp-hostsfile=/run/relay-agent-vnet-dns/hosts", "dhcp-leasefile=/run/relay-agent-vnet-dns/leases",
                          "dhcp-ignore=tag:!known", "dhcp-authoritative", "no-ping", f"dhcp-option=option:router,{GATEWAY}",
                          f"dhcp-option=option:dns-server,{GATEWAY}",
                          "stop-dns-rebind", "rebind-domain-ok=/chifor.me/", "bogus-priv", "domain-needed",
                          "dns-forward-max=150", "log-dhcp"], directives(render()))
        self.assertEqual(set(check.REQUIRED_DIRECTIVES), {line.split("=", 1)[0] for line in directives(render())})

    def test_the_files_are_the_ones_the_service_writes(self):
        self.assertEqual("/" + check.CONF, service.CONF)
        for name in ("hosts", "leases"):
            self.assertIn(f"=/{service.RUN}/{name}\n", render())
            self.assertIn(f'(run / "{name}")', SERVICE.read_text(encoding="utf-8"))

    def test_every_file_dnsmasq_writes_is_where_the_unit_may_write(self):
        """The unit's sandbox leaves dnsmasq one directory. Without a line of its own the pid file goes to /run/dnsmasq.pid,
        and dnsmasq ends at its start, again and again."""
        unit = UNIT_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("\nProtectSystem=strict\n", unit)
        self.assertNotIn("ReadWritePaths", unit)
        directory = "/run/" + re.search(r"^RuntimeDirectory=(\S+)$", unit, re.M)[1]
        set_to = dict(line.partition("=")[::2] for line in directives(render()))
        for name in ("pid-file", "dhcp-leasefile"):
            self.assertIn(name, set_to)
            self.assertEqual(directory, set_to[name].rpartition("/")[0], name)

    def test_without_an_interface_nothing_is_rendered(self):
        # An empty name would leave dnsmasq on every interface of the host, vmbr0 included.
        with self.assertRaises(jinja2.UndefinedError):
            render(relay_agent_vnet_dns_interface=jinja2.StrictUndefined("relay_agent_vnet_dns_interface"))
        tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        names = [task["name"] for task in tasks]
        guard = tasks[names.index("Check that the one interface to serve is set, and is not the LAN's")]
        self.assertEqual("relay_agent_vnet_dns_state != 'off'", guard["when"])
        that = guard["ansible.builtin.assert"]["that"]
        for name in ("interface", "cidr", "gateway", "range", "vmids"):
            self.assertIn(f"relay_agent_vnet_dns_{name} is defined", that)
        pattern = next(found[1] for item in that if (found := re.search(r"is not match\('(.+)'\)$", item)))
        for name in ("vmbr0", "vmbr0v2", "vmbr1", "lo", "eth0", "enp99s0", "thunderbolt0", "tbtbr0", "fwbr100i0"):
            self.assertRegex(name, pattern)
        self.assertNotRegex("agentv3", pattern)

    def test_rebind_is_allowed_for_the_estate_zone_only(self):
        edge = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.assertEqual([edge["zone"]], defaults["relay_agent_vnet_dns_rebind_ok_domains"])

    def test_the_forward_cap_is_an_integer(self):
        self.assertIn("dns-forward-max=40", directives(render(relay_agent_vnet_dns_forward_max="40")))


FAKE_DNSMASQ = """#!/bin/sh
echo "$@" >>{log}
trap 'exit 0' TERM
while :; do sleep 0.05; done
"""


class Service(unittest.TestCase):
    NODE = "ai-node3"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vms = self.root / "etc/pve/nodes" / self.NODE / "qemu-server"
        self.vms.mkdir(parents=True)
        self.write_config()

    def write_config(self, **changes):
        path = self.root / service.CONFIG
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"interface": VNET, "gateway": GATEWAY, "node": self.NODE, "range": ["198.51.100.100", "198.51.100.102"],
                                    "vmids": [9100, 9101, 9300], **changes}), encoding="utf-8")

    def ip(self):
        """(a stand-in for `ip address show`, the file that says whether the VNet's bridge has the gateway's address)"""
        there, program = self.root / "address", self.root / "ip"
        program.write_text(f'[ "$*" = "dev {VNET} to {GATEWAY}/32" ] || exit 1\n[ ! -e "{there}" ] || echo "7: {VNET} inet {GATEWAY}/24"\n',
                           encoding="utf-8")
        there.touch()
        return ["sh", str(program)], there

    def vm(self, vmid, mac, bridge=VNET, more=""):
        (self.vms / f"{vmid}.conf").write_text(
            f"boot: order=scsi0\n{more}net0: virtio={mac},bridge={bridge},firewall=1\nscsihw: virtio-scsi-single\n", encoding="utf-8")

    def leases(self):
        return service.leases(self.root, service.read_config(self.root))

    def test_the_nth_vmid_has_the_nth_address(self):
        self.assertEqual({9100: "198.51.100.100", 9101: "198.51.100.101", 9300: "198.51.100.102"},
                         service.read_config(self.root)["addresses"])
        self.vm(9300, "BC:24:11:00:00:0C")
        self.vm(9100, "BC:24:11:00:00:0A")
        self.assertEqual(("bc:24:11:00:00:0a,198.51.100.100\nbc:24:11:00:00:0c,198.51.100.102\n", []), self.leases())

    def test_only_an_agent_vm_with_its_card_on_the_vnet_gets_one(self):
        self.vm(100, "BC:24:11:00:00:01")  # not an agent VMID
        self.vm(9100, "BC:24:11:00:00:0A", bridge="vmbr0")
        lines, notes = self.leases()
        self.assertEqual(("", [f"VM 9100 has no card net0 on {VNET}"]), (lines, notes))
        # A snapshot's section has a net0 of its own.
        self.vm(9100, "BC:24:11:00:00:0A")
        with open(self.vms / "9100.conf", "a", encoding="utf-8") as file:
            file.write(f"\n[before]\nnet0: virtio=BC:24:11:00:00:FF,bridge={VNET}\n")
        self.assertEqual("bc:24:11:00:00:0a,198.51.100.100\n", self.leases()[0])

    def test_two_vms_with_one_card_get_nothing(self):
        self.vm(9100, "BC:24:11:00:00:0A")
        self.vm(9101, "bc:24:11:00:00:0a")
        lines, notes = self.leases()
        self.assertEqual("", lines)
        self.assertIn("VMs 9100, 9101 have the same card", notes[0])

    def test_a_bad_configuration_is_refused(self):
        for change in ({"range": ["198.51.100.100", "198.51.100.101"]}, {"vmids": []}, {"vmids": [9101, 9100, 9300]},
                       {"vmids": ["9100"]}, {"interface": "vm br"}, {"node": "../x"}, {"range": ["x", "y"]}, {"range": []},
                       {"gateway": "198.51.100"}, {"gateway": None}):
            with self.subTest(change=change):
                self.write_config(**change)
                with self.assertRaises(service.Unusable):
                    service.read_config(self.root)
                self.assertEqual(2, service.main(["show"], root=self.root))

    def test_the_committed_range_holds_every_vmid(self):
        identity = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        vmids = relay_agent_outer_filter.agent_vmids(identity)
        for node, row in yaml.safe_load(relay_agent_sdn.VNETS.read_text(encoding="utf-8"))["hosts"].items():
            self.write_config(range=[row["dhcp_start"], row["dhcp_end"]], vmids=vmids, interface=row["vnet"], node=node)
            addresses = service.read_config(self.root)["addresses"]
            self.assertEqual(row["dhcp_end"], addresses[vmids[-1]])
            self.assertNotIn(row["gateway"], addresses.values())
            self.assertTrue(all(ipaddress.ip_address(a) in ipaddress.ip_network(row["cidr"]) for a in addresses.values()))

    @unittest.skipUnless(os.name == "posix", "runs a stand-in for dnsmasq")
    def test_dnsmasq_runs_only_with_the_bridge_and_the_table_and_knows_the_cards_of_now(self):
        log, program = self.root / "started", self.root / "dnsmasq"
        program.write_text(FAKE_DNSMASQ.format(log=log), encoding="utf-8")
        program.chmod(0o755)
        table, hosts = self.root / "table", self.root / service.RUN / "hosts"
        bridge = self.root / "sys/class/net" / VNET / "bridge"
        ip, address = self.ip()
        address.unlink()
        server = service.Server(self.root, service.read_config(self.root), dnsmasq=str(program), conf="/the.conf",
                                table=["test", "-e", str(table)], address=ip)
        self.addCleanup(server.stop)

        def round_(ran):
            server.round = 0  # every round here reads the table
            self.assertTrue(server.step())
            self.assertEqual(ran, server.child is not None)

        self.vm(9100, "BC:24:11:00:00:0A")
        round_(False)
        self.assertEqual(f"the bridge {VNET}", server.why)
        bridge.mkdir(parents=True)
        table.touch()
        # A network reload makes the bridge first. A dnsmasq that starts before the address is there never binds its DHCP socket to it.
        round_(False)
        self.assertEqual(f"the address {GATEWAY} on {VNET}", server.why)
        table.unlink()
        address.touch()
        round_(False)
        self.assertEqual("the outer table, inet relay_agent_outer", server.why)
        table.touch()
        round_(True)
        self.assertEqual("bc:24:11:00:00:0a,198.51.100.100\n", hosts.read_text(encoding="utf-8"))
        first = server.child
        round_(True)
        self.assertIs(first, server.child)  # nothing changed
        # The VMID has a new VM: its old card must not keep the address, so the leases go too.
        (self.root / service.RUN / "leases").touch()
        self.vm(9100, "BC:24:11:00:00:0B")
        round_(True)
        self.assertIsNot(first, server.child)
        self.assertEqual("bc:24:11:00:00:0b,198.51.100.100\n", hosts.read_text(encoding="utf-8"))
        self.assertFalse((self.root / service.RUN / "leases").exists())
        # A security update of the program.
        second = server.child
        os.utime(program, ns=(1, 1))
        round_(True)
        self.assertIsNot(second, server.child)
        # Proxmox's configuration is away for a moment: nobody loses an address.
        third = server.child
        self.vms.rename(self.vms.with_name("away"))
        round_(True)
        self.assertIs(third, server.child)
        self.vms.with_name("away").rename(self.vms)
        table.unlink()
        round_(False)
        self.assertIsNotNone(third.poll())
        table.touch()
        round_(True)
        self.assertIn("--keep-in-foreground --log-facility=- --conf-file=/the.conf", log.read_text(encoding="utf-8"))
        server.child.kill()
        server.child.wait()
        self.assertFalse(server.step())  # it ended by itself: systemd starts the unit again

    @unittest.skipUnless(os.name == "posix", "runs a stand-in for dnsmasq")
    def test_a_bridge_made_anew_between_two_rounds_gets_a_dnsmasq_of_its_own(self):
        """dnsmasq's DHCP socket stays with the bridge that is gone. No round sees it gone, only that the new one has another number."""
        program, net = self.root / "dnsmasq", self.root / "sys/class/net" / VNET
        program.write_text(FAKE_DNSMASQ.format(log=self.root / "started"), encoding="utf-8")
        program.chmod(0o755)
        ip, address = self.ip()
        self.vm(9100, "BC:24:11:00:00:0A")
        server = service.Server(self.root, service.read_config(self.root), dnsmasq=str(program), conf="/the.conf", table=["true"], address=ip)
        self.addCleanup(server.stop)
        said, started, anew = [], f"dnsmasq started on {VNET} for 1 VMs", f"the bridge {VNET} was made anew"

        def made(number):
            (net / "bridge").mkdir(parents=True, exist_ok=True)
            (net / "ifindex").write_text(f"{number}\n", encoding="ascii")

        def rounds(*lines, runs=True):
            """Two rounds: the first one says these lines, and the second one nothing."""
            with mock.patch.object(service, "log", said.append):
                self.assertTrue(server.step())
                self.assertEqual(list(lines), said)
                self.assertTrue(server.step())
            self.assertEqual(list(lines), said)
            said.clear()
            self.assertEqual(runs, server.child is not None)
            return server.child
        made(7)
        first = rounds(started)
        self.assertIs(first, rounds())
        made(8)
        second = rounds(anew, started)
        self.assertIsNot(first, second)
        self.assertIsNotNone(first.poll())
        # Its address comes later, and none of these rounds would have looked at it without the new number.
        made(9)
        address.unlink()
        self.assertTrue(server.round % service.TABLE_EVERY and (server.round + 1) % service.TABLE_EVERY)
        rounds(anew, f"waiting for the address {GATEWAY} on {VNET}", runs=False)
        address.touch()
        third = rounds("everything is there", started)
        # The number cannot be read just now: that says nothing about the bridge. Without a bridge it is the bridge that is missing.
        (net / "ifindex").unlink()
        self.assertIs(third, rounds())
        (net / "bridge").rmdir()
        rounds(f"waiting for the bridge {VNET}", runs=False)
        made(10)
        rounds("everything is there", started)

    @unittest.skipUnless(os.name == "posix", "runs a stand-in for dnsmasq")
    def test_configurations_that_cannot_be_read_are_said_once_when_it_begins_and_once_when_it_ends(self):
        """Without the line the unit is `active`, no VM gets an address, and the journal says that everything is there."""
        program = self.root / "dnsmasq"
        program.write_text(FAKE_DNSMASQ.format(log=self.root / "started"), encoding="utf-8")
        program.chmod(0o755)
        (self.root / "sys/class/net" / VNET / "bridge").mkdir(parents=True)
        self.vm(9100, "BC:24:11:00:00:0A")
        server = service.Server(self.root, service.read_config(self.root), dnsmasq=str(program), conf="/the.conf", table=["true"],
                                address=self.ip()[0])
        self.addCleanup(server.stop)
        said = []

        def rounds():
            with mock.patch.object(service, "log", said.append):
                self.assertTrue(server.step())
                self.assertTrue(server.step())
        away = self.vms.with_name("away")
        self.vms.rename(away)
        rounds()
        self.assertEqual("Proxmox's configuration of the VMs", server.why)
        self.assertEqual(["waiting for Proxmox's configuration of the VMs"], said)
        self.assertIsNone(server.child)
        away.rename(self.vms)
        rounds()
        self.assertIsNone(server.why)
        self.assertEqual(["everything is there", f"dnsmasq started on {VNET} for 1 VMs"], said[1:])
        # After a first reading the running dnsmasq goes on with it, and the journal says so.
        running = server.child
        self.vms.rename(away)
        rounds()
        self.assertIs(running, server.child)
        self.assertIsNone(running.poll())
        self.assertEqual(["waiting for Proxmox's configuration of the VMs: dnsmasq goes on with the cards read before"], said[3:])
        away.rename(self.vms)
        rounds()
        self.assertIs(running, server.child)
        self.assertEqual(["everything is there"], said[4:])


class HostPlay(unittest.TestCase):
    """ansible/relay-agent-host.yml gives the role this host's own row and the estate's VMIDs, and nobody types them."""

    @classmethod
    def setUpClass(cls):
        cls.play = yaml.safe_load((ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8"))[0]

    def test_the_facts_are_this_hosts_row_and_the_vmids_of_the_identity_file(self):
        facts = [task["ansible.builtin.set_fact"] for task in self.play["pre_tasks"]
                 if "relay_agent_vnet_dns_interface" in task.get("ansible.builtin.set_fact", {})]
        self.assertEqual(1, len(facts))
        identity = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["unique"] = lambda values: list(dict.fromkeys(values))
        for node, row in yaml.safe_load(relay_agent_sdn.VNETS.read_text(encoding="utf-8"))["hosts"].items():
            got = {key: env.from_string(value).render(relay_agent_host_sdn_row=row, relay_agent_host_identity=identity)
                   for key, value in facts[0].items()}
            self.assertEqual({
                "relay_agent_vnet_dns_interface": row["vnet"], "relay_agent_vnet_dns_cidr": row["cidr"],
                "relay_agent_vnet_dns_gateway": row["gateway"],
                "relay_agent_vnet_dns_range": str([row["dhcp_start"], row["dhcp_end"]]),
                "relay_agent_vnet_dns_vmids": str(relay_agent_outer_filter.agent_vmids(identity))}, got, node)

    def set_by_the_play(self):
        """The names of the role's variables that the play sets, whatever a file of the inventory says."""
        return {name for task in self.play["pre_tasks"] for name in task.get("ansible.builtin.set_fact", {})
                if name.startswith("relay_agent_vnet_dns_")}

    def typed(self, text):
        """Those of them that a text sets."""
        return sorted(name for name in self.set_by_the_play() if re.search(rf"(?m)^[^#\n]*\b{name}\b", text))

    def test_no_shared_file_and_no_host_vars_set_them(self):
        self.assertEqual({f"relay_agent_vnet_dns_{name}" for name in
                          ("state", "vnets", "interface", "cidr", "gateway", "range", "vmids")}, self.set_by_the_play())
        files = [*(ROOT / "ansible/group_vars").glob("*.yml"), *(ROOT / "ansible/host_vars").glob("*.yml"), agent_pins.INVENTORY]
        self.assertGreater(len(files), 4)
        for path in files:
            self.assertEqual([], self.typed(path.read_text(encoding="utf-8")), path.name)

    def test_what_the_runbook_tells_the_owner_to_set_may_be_set(self):
        shown = re.search(r"(?m)^ *# (relay_agent_vnet_dns_\w+: \S+)", RUNBOOK.read_text(encoding="utf-8"))[1]
        self.assertEqual("relay_agent_vnet_dns_unattended_mode: host-policy", shown)
        self.assertEqual([], self.typed(f"---\n{shown}\n"))
        for name in sorted(self.set_by_the_play()):
            self.assertEqual([name], self.typed(f"---\n{shown}\n{name}: x\n"), name)

    def test_another_way_of_updates_and_another_version_give_a_notice_first(self):
        """The wrapper compares these inputs with those of the last applied release."""
        inputs = next(task["ansible.builtin.set_fact"]["relay_agent_host_network_inputs"] for task in self.play["pre_tasks"]
                      if "relay_agent_host_network_inputs" in task.get("ansible.builtin.set_fact", {}))
        for name in ("unattended_mode", "version"):
            self.assertEqual(f"{{{{ relay_agent_vnet_dns_{name} | default('') }}}}", inputs[f"dns_{name}"])

    def test_no_dhcp_without_the_outer_table(self):
        checked = next(t for t in self.play["pre_tasks"] if t["name"] == "Check what this host wants")
        self.assertIn("relay_agent_host_want.vnet_dns != 'present' or relay_agent_host_want.outer_filter == 'present'",
                      checked["ansible.builtin.assert"]["that"])
        order = [task["ansible.builtin.import_role"]["name"] for task in self.play["tasks"] if "ansible.builtin.import_role" in task]
        self.assertLess(order.index("relay_agent_outer_filter"), order.index("relay_agent_vnet_dns"))
        self.assertLess(order.index("relay_agent_sdn_guard"), order.index("relay_agent_vnet_dns"))


# What apt 3.0.4 of Debian 13 answers to `apt-get install --simulate -y --no-install-recommends`, without its lists of names. The
# host has t-lib 1.0 and t-other 1.0, and where a version is asked for also dnsmasq-base 2.91-1+deb13u1.
APT = {
    "both are new": """\
0 upgraded, 3 newly installed, 0 to remove and 1 not upgraded.
Inst t-new (1.0 localhost [amd64])
Inst dnsmasq-base (2.91-1+deb13u1 localhost [amd64])
Inst unattended-upgrades (2.13 localhost [amd64])
Conf t-new (1.0 localhost [amd64])
Conf dnsmasq-base (2.91-1+deb13u1 localhost [amd64])
Conf unattended-upgrades (2.13 localhost [amd64])""",
    "the version of the release": """\
1 upgraded, 0 newly installed, 0 to remove and 1 not upgraded.
Inst dnsmasq-base [2.91-1+deb13u1] (2.91-1+deb13u2 localhost [amd64])
Conf dnsmasq-base (2.91-1+deb13u2 localhost [amd64])""",
    "a new package needs a newer t-lib": """\
1 upgraded, 2 newly installed, 0 to remove and 0 not upgraded.
Inst t-new (1.0 localhost [amd64])
Inst t-lib [1.0] (2.0 localhost [amd64])
Inst dnsmasq-base (2.92-1 localhost [amd64])
Conf t-new (1.0 localhost [amd64])
Conf t-lib (2.0 localhost [amd64])
Conf dnsmasq-base (2.92-1 localhost [amd64])""",
    "the version of the release needs a newer t-lib": """\
2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.
Inst t-lib [1.0] (2.0 localhost [amd64])
Inst dnsmasq-base [2.91-1+deb13u1] (2.92-1 localhost [amd64])
Conf t-lib (2.0 localhost [amd64])
Conf dnsmasq-base (2.92-1 localhost [amd64])""",
    "the version of the release takes t-other away": """\
1 upgraded, 0 newly installed, 1 to remove and 1 not upgraded.
Remv t-other [1.0]
Inst dnsmasq-base [2.91-1+deb13u1] (2.93-1 localhost [amd64])
Conf dnsmasq-base (2.93-1 localhost [amd64])""",
    "an older version": "0 upgraded, 0 newly installed, 1 downgraded, 0 to remove and 1 not upgraded.",
    "a version that the mirror does not have": """\
Package dnsmasq-base is not available, but is referred to by another package.
This may mean that the package is missing, has been obsoleted, or
is only available from another source""",
    "a package on hold": "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.",
    "another package was left half done": """\
0 upgraded, 2 newly installed, 0 to remove and 1 not upgraded.
1 not fully installed or removed.
Inst t-new (1.0 localhost [amd64])
Inst dnsmasq-base (2.91-1+deb13u1 localhost [amd64])
Conf t-new (1.0 localhost [amd64])
Conf dnsmasq-base (2.91-1+deb13u1 localhost [amd64])
Conf t-broken (1.0  [amd64])"""}
APT_GOOD = {"both are new": "", "the version of the release": "2.91-1+deb13u2"}  # and the version that the release names
APT_BAD = {
    "a new package needs a newer t-lib": ("", "Inst t-lib [1.0] (2.0 localhost"),
    "the version of the release needs a newer t-lib": ("2.92-1", "Inst t-lib [1.0] (2.0 localhost"),
    "the version of the release takes t-other away": ("2.93-1", "Remv t-other [1.0]"),
    "an older version": ("2.91-1+deb13u1", "1 downgraded"),
    "a version that the mirror does not have": ("2.99-1", "is not available"),
    "a package on hold": ("2.92-1", "1 upgraded"),
    "another package was left half done": ("", "1 not fully installed or removed.")}
# These three apt refuses by itself, with exit 100 and this on its error output. The others end with 0 and leave that empty.
APT_REFUSES = {
    "an older version": "E: Packages were downgraded and -y was used without --allow-downgrades.",
    "a version that the mirror does not have": "E: Version '2.99-1' for 'dnsmasq-base' was not found",
    "a package on hold": "E: Held packages were changed and -y was used without --allow-change-held-packages."}


class Role(unittest.TestCase):
    NO_DEFAULT = {f"relay_agent_vnet_dns_{name}" for name in ("interface", "cidr", "gateway", "range", "vmids")}

    @classmethod
    def setUpClass(cls):
        cls.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        cls.tasks_text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        cls.tasks = yaml.safe_load(cls.tasks_text)
        cls.blocks = {task["when"]: task for task in cls.tasks if "block" in task}
        cls.staged = cls.blocks["relay_agent_vnet_dns_state == 'staged'"]["block"]
        cls.present = cls.blocks["relay_agent_vnet_dns_state == 'present'"]["block"]
        cls.absent = cls.blocks["relay_agent_vnet_dns_state == 'absent'"]["block"]

    def index(self, block, name):
        names = [task["name"] for task in block]
        self.assertIn(name, names)
        return names.index(name)

    @staticmethod
    def jinja():
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        env.filters["bool"] = lambda value: value is True or str(value).lower() in ("true", "1", "yes")
        env.filters["regex_escape"] = re.escape
        env.filters["regex_replace"] = lambda value, pattern, by: re.sub(pattern, by, value)
        return env

    def holds(self, task, **known):
        """Whether an assert of the role passes with these readings."""
        return all(self.jinja().compile_expression(line)(**known) for line in task["ansible.builtin.assert"]["that"])

    def test_a_package_on_hold_is_an_installed_package(self):
        """dpkg writes `hi` for it. Read as absent, the host's own upgrade policy would be narrowed."""
        read = self.staged[self.index(self.staged, "Read whether dnsmasq-base and unattended-upgrades are installed")]
        record = self.staged[self.index(self.staged, "Record what was installed before this run")]["ansible.builtin.set_fact"]
        refuse = self.staged[self.index(self.staged, "Refuse to narrow an unattended-upgrades policy this role did not write")]

        def had(abbreviation):
            known = {read["register"]: {"results": [{"stdout": abbreviation}, {"stdout": abbreviation}]}}
            got = {name: self.jinja().from_string(text).render(**known) for name, text in record.items()}
            self.assertEqual({"relay_agent_vnet_dns_had_dnsmasq", "relay_agent_vnet_dns_had_unattended"}, set(got))
            self.assertEqual(1, len(set(got.values())))
            return got
        for abbreviation, there in (("ii ", True), ("hi ", True), ("", False), ("un ", False), ("rc ", False), ("iU ", False)):
            with self.subTest(abbreviation=abbreviation):
                facts = had(abbreviation)
                self.assertEqual(str(there), facts["relay_agent_vnet_dns_had_unattended"])
                own, foreign = ({"relay_agent_vnet_dns_whitelist": {"stat": {"exists": exists}}} for exists in (True, False))
                self.assertTrue(self.holds(refuse, **facts, **own))
                self.assertEqual(not there, self.holds(refuse, **facts, **foreign))
        # 0: known, 1: not known. Any other answer says nothing about the package.
        for task in (read, self.present[0]):
            failed = self.jinja().compile_expression(str(task["failed_when"]))
            self.assertEqual([False, False, True, True], [failed(**{task["register"]: {"rc": rc}}) for rc in (0, 1, 2, 127)])

    def test_a_mask_that_somebody_else_wrote_is_not_taken_over(self):
        """`absent` removes the mask, so it has to be the role's own. Its check program tells: every state that writes the
        mask installs that program before it, and so the look comes before both."""
        tops = [task["name"] for task in self.tasks]
        look = self.tasks[tops.index("Look for a unit file at the default unit's path, and for a trace of this role")]
        refuse = self.tasks[tops.index("Refuse a mask or a unit file this role did not write")]
        self.assertLess(tops.index(look["name"]), tops.index(refuse["name"]))
        self.assertLess(tops.index(refuse["name"]), tops.index("Install the read-only listener check"))
        self.assertEqual(["/etc/systemd/system/dnsmasq.service", "{{ relay_agent_vnet_dns_check_path }}"], look["loop"])
        self.assertFalse(look["ansible.builtin.stat"].get("follow", False))
        for task in (look, refuse):
            self.assertEqual("relay_agent_vnet_dns_state == 'staged'", task["when"])

        def passes(unit, ran):
            return self.holds(refuse, **{look["register"]: {"results": [{"stat": unit}, {"stat": {"exists": ran}}]}})
        nothing = {"exists": False}
        mask = {"exists": True, "islnk": True, "lnk_source": "/dev/null"}
        self.assertTrue(passes(nothing, False))
        self.assertTrue(passes(nothing, True))
        self.assertTrue(passes(mask, True))
        self.assertFalse(passes(mask, False))
        for other in ({"exists": True, "islnk": False}, {**mask, "lnk_source": "/usr/lib/systemd/system/other.service"}):
            self.assertFalse(passes(other, True), other)
            self.assertFalse(passes(other, False), other)

    def test_the_rollback_leaves_a_mask_that_somebody_else_wrote(self):
        """The way back from a release that `staged` refused for such a mask is `absent`: it must not remove it then."""
        look = self.absent[self.index(self.absent, "Read whether this role ran here")]
        unmask = self.absent[self.index(self.absent, "Remove the mask of dnsmasq.service")]
        self.assertEqual("{{ relay_agent_vnet_dns_check_path }}", look["ansible.builtin.stat"]["path"])

        def removes(unit, ran):
            known = {"relay_agent_vnet_dns_mask": {"stat": unit}, look["register"]: {"stat": {"exists": ran}}}
            return all(self.jinja().compile_expression(line)(**known) for line in unmask["when"])
        mask = {"exists": True, "islnk": True, "lnk_source": "/dev/null"}
        self.assertTrue(removes(mask, True))
        self.assertFalse(removes(mask, False))
        for other in ({"exists": False}, {"exists": True, "islnk": False}, {**mask, "lnk_source": "/usr/lib/systemd/system/other.service"}):
            self.assertFalse(removes(other, True), other)
        # The trace goes last, so a rollback that is cut off in between knows its own mask the next time.
        self.assertLess(self.absent.index(look), self.absent.index(unmask))
        self.assertEqual(len(self.absent) - 1, self.index(self.absent, "Remove the listener check"))

    def value(self, text, **known):
        """What an expression of the role gives, as a list or a truth and not as text."""
        return self.jinja().compile_expression(text.strip().removeprefix("{{").removesuffix("}}"))(**known)

    def wanted(self, mode, dnsmasq="", unattended="", version=""):
        """What `staged` asks apt for on a host where dpkg-query says this about the two packages."""
        read = self.staged[self.index(self.staged, "Read whether dnsmasq-base and unattended-upgrades are installed")]
        known = {read["register"]: {"results": [{"stdout": dnsmasq}, {"stdout": unattended}]},
                 "relay_agent_vnet_dns_unattended_mode": mode, "relay_agent_vnet_dns_version": version}
        for name in ("Record what was installed before this run", "Record what this run asks apt for"):
            for fact, text in self.staged[self.index(self.staged, name)]["ansible.builtin.set_fact"].items():
                known[fact] = self.value(text, **known)
        return known["relay_agent_vnet_dns_wanted"]

    def test_apt_is_asked_only_for_what_the_host_does_not_have(self):
        """`apt-get install` upgrades what it is asked for. Asked for a package that is there, it would name an upgrade as soon
        as the mirror has a newer one, and every later release would be refused."""
        self.assertEqual("[dpkg-query, -W, '-f=${db:Status-Abbrev}${Version}', '{{ item }}']", yaml.safe_dump(
            self.staged[self.index(self.staged, "Read whether dnsmasq-base and unattended-upgrades are installed")]
            ["ansible.builtin.command"]["argv"], default_flow_style=True, width=200).strip())
        there, own = "ii 2.91-1+deb13u1", "ii 2.12"
        for mode in ("with-release", "host-policy"):
            self.assertEqual(["dnsmasq-base"], self.wanted(mode), mode)
            self.assertEqual([], self.wanted(mode, there, own), mode)
        self.assertEqual(["dnsmasq-base", "unattended-upgrades"], self.wanted("dnsmasq-only"))
        self.assertEqual(["unattended-upgrades"], self.wanted("dnsmasq-only", there))
        self.assertEqual(["dnsmasq-base"], self.wanted("dnsmasq-only", unattended=own))
        self.assertEqual([], self.wanted("dnsmasq-only", there, own))
        # A version that the release names is asked for by itself, and only where the host has another one.
        self.assertEqual(["dnsmasq-base=2.91-1+deb13u2"], self.wanted("with-release", version="2.91-1+deb13u2"))
        self.assertEqual(["dnsmasq-base=2.91-1+deb13u2"], self.wanted("with-release", there, version="2.91-1+deb13u2"))
        for held in ("ii ", "hi "):
            self.assertEqual([], self.wanted("with-release", held + "2.91-1+deb13u2", version="2.91-1+deb13u2"))
        self.assertEqual(["dnsmasq-base"], self.wanted("with-release", "iU 2.91-1+deb13u1"))  # half done: apt says what is wrong

    def test_a_version_is_named_only_where_the_release_brings_the_update(self):
        checked = self.tasks[0]["ansible.builtin.assert"]["that"]
        lines = [line for line in checked if "_version" in line]
        self.assertEqual(3, len(lines))

        def good(version, mode="with-release"):
            env = self.jinja()
            return all(env.compile_expression(line)(relay_agent_vnet_dns_version=version, relay_agent_vnet_dns_unattended_mode=mode)
                       for line in lines)
        self.assertTrue(good(self.defaults["relay_agent_vnet_dns_version"], self.defaults["relay_agent_vnet_dns_unattended_mode"]))
        for version in ("2.91-1+deb13u2", "1:2.92~rc1-1"):
            self.assertTrue(good(version), version)
            for mode in ("dnsmasq-only", "host-policy"):
                self.assertFalse(good(version, mode), mode)
                self.assertTrue(good("", mode), mode)
        for version in (2.91, None, "latest", "2.91 unattended-upgrades", "2.91;x", "-o", "2.91\n-y"):
            self.assertFalse(good(version), version)

    def test_no_install_changes_a_package_of_the_host(self):
        simulate = self.staged[self.index(self.staged, "Simulate the install")]
        refuse = self.staged[self.index(self.staged, "Refuse an install that changes what this host has")]
        install = self.staged[self.index(self.staged, "Install what is missing")]

        def argv(task, **known):
            return self.value(task["ansible.builtin.command"]["argv"], **known)
        self.assertEqual(["apt-get", "install", "--simulate", "-y", "--no-install-recommends", "a", "b"],
                         argv(simulate, relay_agent_vnet_dns_wanted=["a", "b"]))
        # The install names what the simulation showed, each package with its version: where apt would do something else by now, it
        # fails. The last line has the shape of a real one of Debian: an epoch, another architecture and two sources.
        for answer, packages in (
                (APT["both are new"], ["t-new=1.0", "dnsmasq-base=2.91-1+deb13u1", "unattended-upgrades=2.13"]),
                (APT["the version of the release"], ["dnsmasq-base=2.91-1+deb13u2"]),
                ("Inst t-x:i386 [1:1.0-2] (1:1.1~rc1-1+b2 Debian:13.2/stable, Debian-Security:13/stable-security [i386]) []",
                 ["t-x:i386=1:1.1~rc1-1+b2"])):
            self.assertEqual(
                ["apt-get", "install", "-y", "--no-install-recommends", "--no-remove", "-o", "DPkg::Lock::Timeout=60", *packages],
                argv(install, relay_agent_vnet_dns_wanted=["x"], **{simulate["register"]: {"stdout_lines": answer.splitlines()}}))
        for task in (simulate, install):
            self.assertEqual("C", task["environment"]["LC_ALL"], task["name"])
        order = [self.index(self.staged, name) for name in (
            "Record what this run asks apt for", "Refresh the package lists", simulate["name"], refuse["name"], install["name"])]
        self.assertEqual(sorted(order), order)
        for number in order[1:]:  # nothing is missing: apt is not called at all
            self.assertEqual("relay_agent_vnet_dns_wanted | length > 0", self.staged[number]["when"], self.staged[number]["name"])
        # Nothing else of the role installs or removes a package: ansible's module `apt` first installs python3-apt by itself.
        self.assertNotIn("ansible.builtin.apt:", self.tasks_text)
        self.assertEqual(3, len(re.findall(r"apt-get", re.sub(r"(?m)^\s*#.*$", "", self.tasks_text))))

        def fails(code):
            """Whether the simulation's own task ends the run: then nobody reads the refusal."""
            return self.value(simulate.get("failed_when", f"{simulate['register']}.rc != 0"), **{simulate["register"]: {"rc": code}})
        self.assertEqual([False, False, True, True], [fails(code) for code in (0, 100, 1, 127)])

        def says(answer, version="", error=None):
            known = {simulate["register"]: {"rc": 0 if error is None else 100, "stdout_lines": answer.splitlines(),
                                            "stderr_lines": (error or "").splitlines()},
                     "relay_agent_vnet_dns_version": version, "relay_agent_vnet_dns_wanted": ["x"], "inventory_hostname": "ai-node3"}
            for name, text in refuse["vars"].items():
                known[name] = self.value(text, **known)
            env = self.jinja()
            env.filters["to_json"] = json.dumps
            message = env.from_string(refuse["ansible.builtin.assert"]["fail_msg"]).render(**known)
            return None if self.holds(refuse, **known) else message
        # Ansible reads a backslash in an expression in another way than this Jinja: such a pattern is right here and wrong there.
        self.assertNotIn("\\", self.tasks_text)
        self.assertEqual(set(APT), set(APT_GOOD) | set(APT_BAD))
        for name, version in APT_GOOD.items():
            self.assertIsNone(says(APT[name], version), name)
        for name, (version, words) in APT_BAD.items():
            message = says(APT[name], version, APT_REFUSES.get(name))
            self.assertIsNotNone(message, name)
            self.assertIn(words, message, name)
            self.assertIn(APT_REFUSES.get(name, ""), message, name)
            self.assertNotIn("Inst dnsmasq-base", message, name)  # what may happen is not named beside what may not
        # An answer that does not hold together is a refusal, whatever it leaves out. So is a good one with exit 100.
        new = APT["both are new"]
        self.assertIn("E: x", says(new, error="E: x"))
        for changed in ("", new.replace("0 upgraded", "1 upgraded"), new.replace("0 to remove", "1 to remove"),
                        new.replace("3 newly", "2 newly"), new + "\n" + new,
                        "\n".join(line for line in new.splitlines() if "newly installed" not in line)):
            self.assertIsNotNone(says(changed), changed)
        # The version of the release and no other, and only for this one package.
        newer = APT["the version of the release"]
        for version in ("", "2.91-1+deb13u", "2.91-1.deb13u2"):
            self.assertIn("Inst dnsmasq-base [2.91-1+deb13u1] (2.91-1+deb13u2", says(newer, version), version)
        self.assertIsNotNone(says(newer.replace("dnsmasq-base", "dnsmasq-base-lua"), "2.91-1+deb13u2"))

    def unattended(self):
        return self.staged[self.index(self.staged, "Keep dnsmasq under unattended security upgrades, and nothing else")]["block"]

    def test_it_is_off_by_default_and_the_vnet_has_no_default(self):
        self.assertEqual("off", self.defaults["relay_agent_vnet_dns_state"])
        for name in self.NO_DEFAULT:
            self.assertNotIn(name, self.defaults)
        self.assertEqual([], self.defaults["relay_agent_vnet_dns_vnets"])

    def test_off_runs_the_settings_check_and_nothing_else(self):
        for task in self.tasks:
            if task["name"] == "Check the agent VNet DNS settings":
                self.assertEqual("ansible.builtin.assert", next(k for k in task if k.startswith("ansible.")))
                continue
            self.assertIn("when", task, task["name"])
            condition = task["when"]
            self.assertTrue(condition in ("relay_agent_vnet_dns_state != 'off'",
                                          "relay_agent_vnet_dns_state in ['staged', 'present']",
                                          "relay_agent_vnet_dns_state == 'staged'",
                                          "relay_agent_vnet_dns_state == 'present'",
                                          "relay_agent_vnet_dns_state == 'absent'"), condition)

    def test_every_task_carries_the_tag(self):
        for task in self.tasks:
            self.assertEqual(["relay_agent_vnet_dns"], task["tags"], task["name"])

    def test_the_default_unit_is_masked_before_the_package_is_installed(self):
        mask = self.index(self.staged, "Mask the default dnsmasq.service before the package is installed")
        reload_ = self.index(self.staged, "Reload systemd so the mask is in force")
        read_back = self.index(self.staged, "Read back that dnsmasq.service is masked")
        quiet = self.index(self.staged, "Require that nothing listens on 53 or 67 before the first install")
        install = self.index(self.staged, "Install what is missing")
        self.assertLess(mask, reload_)
        self.assertLess(reload_, read_back)
        self.assertLess(read_back, quiet)
        self.assertLess(quiet, install)
        # The check that the quiet needs is there before both blocks.
        tops = [task["name"] for task in self.tasks]
        self.assertLess(tops.index("Install the read-only listener check"),
                        min(i for i, task in enumerate(self.tasks) if "block" in task))
        task = self.staged[mask]["ansible.builtin.file"]
        self.assertEqual({"src": "/dev/null", "dest": "/etc/systemd/system/dnsmasq.service", "state": "link",
                          "force": False}, task)
        self.assertEqual("relay_agent_vnet_dns_masked.stdout | trim != 'masked'",
                         self.staged[read_back]["failed_when"])
        # No other task installs the package, and no task installs it before the mask.
        installers = [i for i, t in enumerate(self.staged)
                      if "'install'" in json.dumps(t) and "--simulate" not in json.dumps(t)]
        self.assertEqual([install], installers)

    def test_a_converge_asks_for_the_packages_and_installs_none(self):
        """The pull wrapper runs the state `staged` before it arms the dead-man timer, and `present` under it."""
        self.assertNotIn("ansible.builtin.apt", json.dumps(self.present))
        self.assertNotIn("apt-get", json.dumps(self.present))
        read, asked = self.present[0], self.present[1]
        for mode, names in (("with-release", ["dnsmasq-base"]), ("dnsmasq-only", ["dnsmasq-base", "unattended-upgrades"]),
                            ("host-policy", ["dnsmasq-base", "unattended-upgrades"])):
            self.assertEqual(names, self.value(read["loop"], relay_agent_vnet_dns_unattended_mode=mode), mode)
        self.assertIn("ansible.builtin.assert", asked)
        self.assertIn("stage", asked["ansible.builtin.assert"]["fail_msg"])

        def passes(*answers):
            return self.holds(asked, **{read["register"]: {"results": [{"stdout": text} for text in answers]}})
        self.assertTrue(passes("ii ", "ii "))
        self.assertTrue(passes("hi ", "hi "))  # on hold, and there
        self.assertTrue(passes("ii "))  # with-release: the one package
        self.assertFalse(passes(""))
        for answers in (("", "ii "), ("ii ", ""), ("rc ", "ii "), ("iU ", "ii "), ("un ", "ii "), ("hU ", "ii ")):
            self.assertFalse(passes(*answers), answers)
        # ... and `staged` runs nothing: the service, its files and its unit are the converge's.
        self.assertNotIn("relay-agent-vnet-dns.service", json.dumps(self.staged))

    def test_only_the_program_is_installed_and_only_the_own_unit_runs(self):
        self.assertEqual(["dnsmasq-base"], self.wanted(self.defaults["relay_agent_vnet_dns_unattended_mode"]))
        units = [task["ansible.builtin.systemd"] for block in (self.present, self.absent) for task in block
                 if "name" in task.get("ansible.builtin.systemd", {})]
        self.assertEqual({"relay-agent-vnet-dns.service"}, {unit["name"] for unit in units})
        run_it = self.present[self.index(self.present, "Run the service now and at every boot")]["ansible.builtin.systemd"]
        for name in ("program", "addresses", "conf", "unit"):
            self.assertIn(f"relay_agent_vnet_dns_{name} is changed", run_it["state"])
        # What the program reads is what the role writes.
        written = self.present[self.index(self.present, "Write which VMID has which address")]["ansible.builtin.copy"]
        self.assertEqual("/" + service.CONFIG, written["dest"])
        env = self.jinja()
        env.filters["to_json"] = json.dumps
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / service.CONFIG
            path.parent.mkdir(parents=True)
            path.write_text(env.from_string(written["content"]).render(
                inventory_hostname="ai-node3", relay_agent_vnet_dns_interface=VNET, relay_agent_vnet_dns_gateway=GATEWAY,
                relay_agent_vnet_dns_range=["198.51.100.100", "198.51.100.100"], relay_agent_vnet_dns_vmids=[9100]), encoding="utf-8")
            self.assertEqual({"interface": VNET, "gateway": GATEWAY, "node": "ai-node3", "addresses": {9100: "198.51.100.100"}},
                             service.read_config(Path(root)))
        conf = self.present[self.index(self.present, "Write dnsmasq's configuration")]["ansible.builtin.template"]
        self.assertEqual("/usr/sbin/dnsmasq --test --conf-file=%s", conf["validate"])
        self.assertEqual("/" + check.CONF, conf["dest"])

    def test_no_unit_starts_the_unit_of_the_outer_table(self):
        """Whatever pulls that unit in loads a table at boot that its dead-man timer has just removed. `Requisite` with
        `After` asks for it, waits for it and stops with it, and never starts it."""
        table = "relay-agent-outer-filter.service"
        found = 0
        for path in sorted((ROOT / "ansible/roles").glob("relay_agent_*/*/*")):
            if path.name.removesuffix(".j2").rsplit(".", 1)[-1] not in ("service", "timer", "target", "path", "socket"):
                continue
            found += 1
            for line in path.read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition("=")
                if name in ("Requires", "Wants", "BindsTo", "Upholds", "OnSuccess", "OnFailure", "Unit", "Also"):
                    self.assertNotIn(table, value.split(), f"{path.name}: {line}")
        self.assertGreater(found, 8)
        unit = UNIT_TEMPLATE.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"Requisite={table}", unit)
        self.assertIn(table, next(line for line in unit if line.startswith("After=")).removeprefix("After=").split())

    def test_a_converge_that_loads_the_table_does_not_enable_the_service_at_boot(self):
        """The table is on trial then, and its unit is not enabled either. A later converge enables both."""
        run_it = self.present[self.index(self.present, "Run the service now and at every boot")]["ansible.builtin.systemd"]
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = lambda value: value is True or str(value).lower() in ("true", "1", "yes")

        def enabled(**facts):
            loading = env.from_string(self.defaults["relay_agent_vnet_dns_table_on_trial"]).render(**facts)
            return env.from_string(str(run_it["enabled"])).render(relay_agent_vnet_dns_table_on_trial=loading)
        self.assertEqual("False", enabled(relay_agent_outer_filter_needs_load=True))
        self.assertEqual("True", enabled(relay_agent_outer_filter_needs_load=False))
        self.assertEqual("True", enabled())  # the role of the outer table did not run: a fault of the play, not a trial
        self.assertIn("started", run_it["state"])

    def test_nothing_updates_dnsmasq_by_itself_unless_the_owner_says_so(self):
        """`with-release` is the default. It writes no setting of apt, and stops on a host where a daily run may be on."""
        self.assertEqual("with-release", self.defaults["relay_agent_vnet_dns_unattended_mode"])
        self.assertEqual("", self.defaults["relay_agent_vnet_dns_version"])
        for task in self.staged:  # the files of apt are written in the one block of `dnsmasq-only`
            self.assertNotIn("apt.conf.d", json.dumps(task.get("ansible.builtin.copy", {})), task["name"])

        def when(name):
            return [self.value(self.staged[self.index(self.staged, name)]["when"], relay_agent_vnet_dns_unattended_mode=mode)
                    for mode in ("with-release", "dnsmasq-only", "host-policy")]
        # On a host with a policy of its own the role cannot say that nothing updates dnsmasq.
        self.assertEqual([True, True, False], when("Refuse to narrow an unattended-upgrades policy this role did not write"))
        # And where this role has set the daily run up, `absent` comes first. It removes nothing here. `host-policy` too: the
        # whitelist would stay, and the package that a later `absent` removes would be the host's.
        look, refuse = (self.staged[self.index(self.staged, name)] for name in (
            "Look for the settings of a daily run that this role wrote", "Refuse another mode where this role has set up the daily run"))
        for task in (look, refuse):
            self.assertEqual([True, False, True], when(task["name"]), task["name"])
        self.assertEqual([task["ansible.builtin.copy"]["dest"] for task in self.unattended() if "ansible.builtin.copy" in task],
                         look["loop"])
        for there in ((False, False), (True, False), (False, True), (True, True)):
            found = {look["register"]: {"results": [{"stat": {"exists": one}} for one in there]}}
            self.assertEqual(not any(there), self.holds(refuse, **found), there)
        self.assertIn("The change to {{ relay_agent_vnet_dns_unattended_mode }} needs the state absent first",
                      refuse["ansible.builtin.assert"]["fail_msg"])
        self.assertLess(self.staged.index(refuse), self.index(self.staged, "Refresh the package lists"))
        self.assertNotIn("--purge", json.dumps(self.staged))
        # `absent` is right after each mode: dpkg takes this one package and no other, and only where the role installed it.
        absent = self.absent[self.index(self.absent, "Remove unattended-upgrades where this role installed it")]
        self.assertEqual(["dpkg", "--purge", "unattended-upgrades"], absent["ansible.builtin.command"]["argv"])
        self.assertEqual("relay_agent_vnet_dns_whitelist.stat.exists", absent["when"])

    def test_unattended_upgrades_cover_dnsmasq_only_and_never_reboot(self):
        block = self.staged[self.index(self.staged,
                                       "Keep dnsmasq under unattended security upgrades, and nothing else")]
        self.assertEqual("relay_agent_vnet_dns_unattended_mode == 'dnsmasq-only'", block["when"])
        files = {t["ansible.builtin.copy"]["dest"]: t["ansible.builtin.copy"]["content"]
                 for t in block["block"] if "ansible.builtin.copy" in t}
        whitelist = files["/etc/apt/apt.conf.d/52relay-agent-vnet-dns"]
        self.assertIn('Unattended-Upgrade::Package-Whitelist { "^dnsmasq$"; "^dnsmasq-base$"; };', whitelist)
        self.assertIn('Unattended-Upgrade::Package-Whitelist-Strict "true";', whitelist)
        self.assertIn('Unattended-Upgrade::Automatic-Reboot "false";', whitelist)
        periodic = files["/etc/apt/apt.conf.d/21relay-agent-vnet-dns-periodic"]
        self.assertIn('APT::Periodic::Unattended-Upgrade "1";', periodic)
        refuse = self.index(self.staged, "Refuse to narrow an unattended-upgrades policy this role did not write")
        self.assertLess(refuse, self.index(self.staged, "Install what is missing"))

    def test_the_daily_run_is_promised_only_where_both_timers_start_it(self):
        """`APT::Periodic` does nothing while apt-daily.timer or apt-daily-upgrade.timer is off, and no run would say so."""
        read, refuse = self.unattended()[:2]  # before the two files
        self.assertEqual(["systemctl", "is-enabled", "apt-daily.timer", "apt-daily-upgrade.timer"],
                         read.get("ansible.builtin.command", {}).get("argv"))
        self.assertEqual([False, False, False, True], [self.value(read["failed_when"], **{read["register"]: {"rc": rc}}) for rc in (0, 1, 4, 127)])
        self.assertIs(read["check_mode"], False)  # it only reads, so a dry run asks too

        def passes(*answers):
            return self.holds(refuse, **{read["register"]: {"stdout_lines": list(answers)}})
        self.assertTrue(passes("enabled", "enabled"))
        for answers in (("disabled", "enabled"), ("enabled", "disabled"), ("masked", "masked"), ("enabled", "not-found"),
                        ("enabled-runtime", "enabled"), ("enabled",), ()):
            self.assertFalse(passes(*answers), answers)
        # The one place that asks: the other two modes promise no daily run of this role.
        self.assertEqual(1, self.tasks_text.count("argv: [systemctl, is-enabled, apt-daily.timer"))

    def test_the_limit_is_there_before_the_package_it_limits(self):
        """The other way round, a stage that is cut off in between leaves a hypervisor that takes every security update by
        itself, and the next stage takes the package for somebody else's and refuses, on every run."""
        self.assertEqual(["Limit unattended-upgrades to dnsmasq", "Turn the daily unattended-upgrades run on"],
                         [task["name"] for task in self.unattended() if "ansible.builtin.copy" in task])
        install = self.index(self.staged, "Install what is missing")
        self.assertLess(self.index(self.staged, "Keep dnsmasq under unattended security upgrades, and nothing else"), install)
        self.assertEqual(len(self.staged) - 1, install)
        # Still after the refusal, which reads that file: a policy of the host's own is never narrowed.
        self.assertLess(self.index(self.staged, "Refuse to narrow an unattended-upgrades policy this role did not write"),
                        self.index(self.staged, "Keep dnsmasq under unattended security upgrades, and nothing else"))

    def test_the_last_task_of_present_is_the_listener_check(self):
        last = self.present[-1]
        self.assertEqual("Check the listeners and the configuration", last["name"])
        argv = last["ansible.builtin.command"]["argv"]
        self.assertIn("'--interface', relay_agent_vnet_dns_interface", argv)
        self.assertIn("relay_agent_vnet_dns_vnets", argv)
        self.assertFalse(last["changed_when"])
        self.assertNotIn("failed_when", last)

    def test_the_rollback_is_refused_while_the_bridge_exists(self):
        refuse = self.index(self.absent, "Refuse the removal while a VM could still need an address")
        self.assertEqual(1, refuse)
        self.assertEqual(["not relay_agent_vnet_dns_bridge.stat.exists"], self.absent[refuse]["ansible.builtin.assert"]["that"])
        stop = self.index(self.absent, "Stop the service for good")
        self.assertLess(stop, self.index(self.absent, "Remove the service's files"))
        unmask = self.index(self.absent, "Remove the mask of dnsmasq.service")
        self.assertIn("relay_agent_vnet_dns_mask.stat.lnk_source | default('') == '/dev/null'",
                      self.absent[unmask]["when"])

    def test_the_rollback_removes_every_path_the_role_writes(self):
        written = set()
        tasks = self.tasks + self.staged + self.present
        for task in tasks + [t for b in self.staged + self.present if "block" in b for t in b["block"]]:
            for module in ("ansible.builtin.copy", "ansible.builtin.template", "ansible.builtin.file"):
                dest = task.get(module, {}).get("dest") or task.get(module, {}).get("path")
                if dest and task[module].get("state") != "absent":
                    written.add(dest)
        # Only a task that deletes counts: a `stat` of the same block names some of the paths too.
        removed = set()
        for task in self.absent:
            file = task.get("ansible.builtin.file", {})
            if file.get("state") == "absent":
                removed |= set(task["loop"]) if file["path"] == "{{ item }}" else {file["path"]}
        self.assertGreater(len(written), 7)
        self.assertEqual(set(), written - removed)

    def test_every_default_is_used_and_every_variable_has_a_source(self):
        used = set(re.findall(r"relay_agent_vnet_dns_[a-z_]+", self.tasks_text))
        for path in (TEMPLATE, UNIT_TEMPLATE):
            used |= set(re.findall(r"relay_agent_vnet_dns_[a-z_]+", path.read_text(encoding="utf-8")))
        registered = set(re.findall(r"register: (relay_agent_vnet_dns_[a-z_]+)", self.tasks_text))
        facts = {f"relay_agent_vnet_dns_{name}" for name in ("had_dnsmasq", "had_unattended", "wanted")}
        own = set(self.staged[self.index(self.staged, "Refuse an install that changes what this host has")]["vars"])
        self.assertEqual(set(self.defaults) | self.NO_DEFAULT, used - registered - facts - own)

    def test_the_role_uses_builtin_modules_only(self):
        modules = set(re.findall(r"^\s+(?:- )?([a-z_]+\.[a-z_.]+):", self.tasks_text, re.M))
        self.assertTrue(modules)
        for module in modules:
            self.assertTrue(module.startswith("ansible.builtin."), module)

    def test_site_yml_and_the_justfile_do_not_apply_the_role(self):
        # The host tier applies this role: ansible/relay-agent-host.yml, run on the host by its own pull timer,
        # sets the role's switch as a play fact. In ansible/site.yml the role would run with its defaults on a
        # plain `just net`, from a workstation, and a justfile recipe would be a second way to apply it.
        plays = yaml.safe_load((ROOT / "ansible/site.yml").read_text(encoding="utf-8"))
        for play in plays:
            names = [role["role"] if isinstance(role, dict) else role for role in play.get("roles", [])]
            self.assertNotIn("relay_agent_vnet_dns", names)
        site = (ROOT / "ansible/site.yml").read_text(encoding="utf-8")
        live = [line for line in site.splitlines() if not line.lstrip().startswith("#")]
        self.assertEqual([], [line for line in live if "relay_agent_vnet_dns" in line])
        self.assertNotIn("just relay-agent-vnet-dns", site)
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertNotRegex(justfile, r"(?m)^relay-agent-vnet-dns\b[^\n]*:")
        self.assertNotIn("--tags relay_agent_vnet_dns", justfile)
        host_play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn("name: relay_agent_vnet_dns\n", host_play)

    def test_the_runbook_has_the_sections_an_apply_needs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("## Preconditions", "## Apply", "## Read-back", "## Rollback", "## Not proved", "## The address of a VM",
                     "relay_agent_host_vnet_dns_state", "relay-agent-vnet-dns-check", "relay-agent-vnet-dns show",
                     "results/s20-readback.md", "OA1", "pvecm status", "ss -H -lntup", "dnsmasq-base",
                     "kubernetes/infra/relay-agent-sdn/vnets.yaml", "host-local journal"):
            self.assertIn(word, text, word)
        for stale in ("/etc/dnsmasq.d/", "relay_agent_vnet_dns_zone", "drop-in", "PVE IPAM hands"):
            self.assertNotIn(stale, text, stale)


if __name__ == "__main__":
    unittest.main()
