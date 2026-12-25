"""relay_agent_vnet_dns: dnsmasq on the Proxmox hosts for the agent VNets (stage S20c of the relay VM-per-agent
provider plan).

Offline: no host, no Proxmox, no Ansible. Pinned here:

  * the listener check (ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns-check.py), loaded as the
    real file and run against a fake `ss`, `ip` and `systemctl`: ports 53 and 67 may be held by dnsmasq on a
    named agent VNet only, never on vmbr0, a wildcard or loopback; before a VNet is named nothing may hold
    them; the default unit must be masked and idle; the drop-in must carry its directives and the zone
    directory no IPv6 dhcp-range;
  * the zone is per host (S20b creates one SDN zone per host): the listeners must belong to
    `dnsmasq@<zone>.service` of the zone the check was given, no other instance may run, and no other zone
    directory may hold configuration without the drop-in; and each host's host_vars must name that host's own
    zone and VNet from kubernetes/infra/relay-agent-sdn/vnets.yaml, never a value the three hosts share;
  * the drop-in template: the directives plan A5 "DNS" asks for, rebind-domain-ok for the estate zone only, no
    router-advertisement option;
  * the role: off by default and then inert, the zone id without a default, the default unit masked BEFORE the
    package is installed, the install refused when it would remove a package, unattended-upgrades limited to
    dnsmasq, a rollback that is refused while an SDN zone uses dnsmasq, and site.yml, the justfile and the
    runbook carrying the role.

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vnet_dns.py" -v
"""
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_sdn  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_vnet_dns"
SCRIPT = ROLE / "files/relay-agent-vnet-dns-check.py"
TEMPLATE = ROLE / "templates/50-relay-agent-vnet.conf.j2"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-vnet-dns.md"

# No bytecode next to the script: the role's files directory holds what is copied to the host and nothing else.
_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec = importlib.util.spec_from_file_location("relay_agent_vnet_dns_check", SCRIPT)
    check = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(check)
finally:
    sys.dont_write_bytecode = _bytecode

# Test-only values. 198.51.100.0/24 is a documentation range: the real /24s are the operator's choice (S20b).
ZONE = "testzone"
VNET = "testvn1"
GATEWAY = "198.51.100.1"
DNSMASQ = 'users:(("dnsmasq",pid=4242,fd=7))'
UNIT = f"dnsmasq@{ZONE}.service"
CGROUP = "0::/system.slice/system-dnsmasq.slice/{unit}\n"
SSHD = 'users:(("sshd",pid=900,fd=3))'
PVEPROXY = 'users:(("pveproxy",pid=1500,fd=6))'

# What every host shows whatever dnsmasq does: none of it is on port 53 or 67.
OTHER_LISTENERS = (
    f"tcp   LISTEN 0      128          0.0.0.0:22         0.0.0.0:*    {SSHD}\n"
    f"tcp   LISTEN 0      4096               *:8006             *:*    {PVEPROXY}\n"
    'udp   UNCONN 0      0       192.168.0.4:5405       0.0.0.0:*    users:(("corosync",pid=1300,fd=28))\n'
    'udp   UNCONN 0      0         127.0.0.1:323        0.0.0.0:*    users:(("chronyd",pid=800,fd=5))\n'
)
# The shape expected once the SDN zone runs: DNS on the gateway address, DHCP bound to the VNet device.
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
                 instances=None, list_code=0):
        self.ss, self.ss_code = ss, ss_code
        self.enabled, self.active = enabled, active
        self.vnets = {VNET: [GATEWAY]} if vnets is None else vnets
        # The dnsmasq@<zone> instances that run: by default this host's own, once anything of dnsmasq listens.
        self.instances = ([UNIT] if '"dnsmasq"' in ss else []) if instances is None else instances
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
        if argv[:2] == ["systemctl", "is-active"] and argv[2].startswith("dnsmasq@"):
            running = argv[2] in self.instances
            return check.Result(0 if running else 3, ("active" if running else "inactive") + "\n")
        if argv == ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend",
                    "dnsmasq@*.service"]:
            lines = [f"{unit} loaded active running dnsmasq (zone)\n" for unit in self.instances]
            return check.Result(self.list_code, "".join(lines))
        if argv[:5] == ["ip", "-j", "addr", "show", "dev"]:
            if argv[5] not in self.vnets:
                return check.Result(1, "")
            return check.Result(0, ip_json(argv[5], *self.vnets[argv[5]]))
        raise AssertionError(f"unexpected command: {argv}")


def run(host, *argv, conf_root=None, proc_root=None):
    out = io.StringIO()
    code = check.main(list(argv), runner=host, conf_root=conf_root or FIXTURE_CONF, out=out,
                      proc_root=proc_root or FIXTURE_PROC)
    return code, out.getvalue()


def proc_with(root, units):
    """A stand-in for /proc: {pid: unit} becomes <root>/<pid>/cgroup."""
    for pid, unit in units.items():
        (root / str(pid)).mkdir(parents=True, exist_ok=True)
        (root / str(pid) / "cgroup").write_text(CGROUP.format(unit=unit), encoding="utf-8")
    return root


def render(**changes):
    values = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    values["relay_agent_vnet_dns_zone"] = ZONE
    values.update(changes)
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True,
                             trim_blocks=True)
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**values)


def directives(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


# What a host looks like when the role and S20b have both applied: the drop-in in this host's zone directory,
# and pid 4242 (the one in DNSMASQ) running in this zone's instance. Tests that need another picture pass
# their own directories. Made in setUpModule, not at import: a discover run imports every test module first,
# and a cleanup registered at import would belong to whichever module happened to be running.
FIXTURE_CONF = FIXTURE_PROC = None


def setUpModule():
    global FIXTURE_CONF, FIXTURE_PROC
    fixture = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(fixture.cleanup)
    FIXTURE_CONF = Path(fixture.name) / "dnsmasq.d"
    (FIXTURE_CONF / ZONE).mkdir(parents=True)
    (FIXTURE_CONF / ZONE / check.DROP_IN_NAME).write_text(render(), encoding="utf-8")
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
        code, out = run(Host(ss=OTHER_LISTENERS + VNET_LISTENERS), "--zone", ZONE, "--vnet", VNET)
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
        code, out = run(Host(ss=OTHER_LISTENERS + everywhere, enabled="enabled", active="active"), "--zone", ZONE, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("FAIL: dnsmasq.service is enabled, not masked", out)
        self.assertIn("FAIL: dnsmasq.service is active", out)
        self.assertIn("FAIL: udp 0.0.0.0:53 is outside the agent VNets", out)
        self.assertIn("FAIL: udp :::53 is outside the agent VNets", out)

    def test_a_listener_on_the_lan_bridge_fails(self):
        for local in ("192.168.0.4:53", "0.0.0.0%vmbr0:67", "127.0.0.1:53", "*:67", "[fe80::1]%vmbr0:53"):
            with self.subTest(local=local):
                ss = VNET_LISTENERS + f"udp   UNCONN 0      0      {local}    0.0.0.0:*    {DNSMASQ}\n"
                code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
                self.assertEqual(1, code, out)
                self.assertEqual(1, out.count("FAIL: "), out)
                self.assertIn("is outside the agent VNets", out)

    def test_an_unscoped_dhcp_wildcard_fails_even_with_the_vnet_up(self):
        # dnsmasq binds DHCP to the device only when it serves exactly one interface. If it does not on the
        # estate, port 67 is open on every interface, vmbr0 included: that must not read as a pass.
        ss = VNET_LISTENERS.replace(f"0.0.0.0%{VNET}:67", "0.0.0.0:67")
        code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("FAIL: udp 0.0.0.0:67 is outside the agent VNets", out)
        self.assertIn(f"FAIL: no dnsmasq UDP listener on port 67 for {VNET}", out)

    def test_a_link_local_listener_scoped_to_the_vnet_passes(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      [fe80::be24:11ff:fe00:1]%{VNET}:53    [::]:*    {DNSMASQ}\n"
        code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
        self.assertEqual(0, code, out)

    def test_another_process_on_the_port_fails(self):
        ss = VNET_LISTENERS + f'udp   UNCONN 0      0      {GATEWAY}:53    0.0.0.0:*    users:(("named",pid=7,fd=5))\n'
        code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("is not dnsmasq", out)

    def test_a_listener_with_no_process_shown_fails(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      {GATEWAY}:53    0.0.0.0:*\n"
        code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
        self.assertEqual(1, code)
        self.assertIn("no process shown (run as root)", out)

    def test_a_vnet_without_its_listeners_fails(self):
        for missing, port in ((f"{GATEWAY}:53         0.0.0.0:*    {DNSMASQ}\n", 53), (f"%{VNET}:67", 67)):
            with self.subTest(port=port):
                ss = "".join(line for line in VNET_LISTENERS.splitlines(keepends=True)
                             if not (line.startswith("udp") and missing.split()[0] in line))
                code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
                self.assertEqual(1, code, out)
                self.assertIn(f"FAIL: no dnsmasq UDP listener on port {port} for {VNET}", out)

    def test_a_second_vnet_is_checked_on_its_own(self):
        host = Host(ss=VNET_LISTENERS, vnets={VNET: [GATEWAY], "testvn2": ["203.0.113.1"]})
        code, out = run(host, "--zone", ZONE, "--vnet", VNET, "--vnet", "testvn2")
        self.assertEqual(1, code)
        self.assertIn("FAIL: no dnsmasq UDP listener on port 53 for testvn2", out)
        self.assertIn("FAIL: no dnsmasq UDP listener on port 67 for testvn2", out)
        self.assertNotIn(f"for {VNET}", out)

    def test_a_listener_on_an_address_of_another_interface_is_not_taken_for_the_vnet(self):
        ss = VNET_LISTENERS + f"udp   UNCONN 0      0      198.51.100.9:53    0.0.0.0:*    {DNSMASQ}\n"
        code, out = run(Host(ss=ss), "--zone", ZONE, "--vnet", VNET)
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
                code, out = run(host, "--zone", ZONE, "--vnet", VNET)
                self.assertEqual(2, code, out)
                self.assertIn("UNREADABLE", out)

    def test_bad_arguments_are_refused_before_any_command_runs(self):
        for argv in (["--vnet", "a b"], ["--vnet", "x" * 16], ["--zone", "Zone"], ["--zone", "toolongzone"],
                     ["--zone", "../x"], ["--nope"], ["--vnet", VNET]):
            with self.subTest(argv=argv):
                host = Host()
                code, _ = run(host, *argv)
                self.assertEqual(2, code)
                self.assertEqual([], host.calls)

    def test_it_only_reads(self):
        host = Host(ss=VNET_LISTENERS)
        run(host, "--zone", ZONE, "--vnet", VNET)
        self.assertEqual([["systemctl", "is-enabled", "dnsmasq.service"],
                          ["systemctl", "is-active", "dnsmasq.service"],
                          ["ss", "-H", "-lntup"],
                          ["ip", "-j", "addr", "show", "dev", VNET],
                          ["systemctl", "is-active", UNIT],
                          ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend",
                           "dnsmasq@*.service"]], host.calls)
        source = SCRIPT.read_text(encoding="utf-8")
        for word in ("open(", "write_text", "unlink", "socket", "urllib", "restart", "mask\"", "os.remove"):
            self.assertNotIn(word, source, word)


class ZoneInstance(unittest.TestCase):
    """The zone is per host. A drop-in in another zone's directory is read by nobody, so the check ties the
    listeners to `dnsmasq@<zone>.service` of the zone it was given."""

    REAL = "realzone"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = Path(self.tmp.name) / "dnsmasq.d"
        (self.conf / ZONE).mkdir(parents=True)
        (self.conf / ZONE / check.DROP_IN_NAME).write_text(render(), encoding="utf-8")
        self.proc = Path(self.tmp.name) / "proc"

    def run_check(self, host, units, *argv):
        return run(host, *(argv or ("--zone", ZONE, "--vnet", VNET)), conf_root=self.conf,
                   proc_root=proc_with(self.proc, units))

    def test_the_zones_own_instance_passes(self):
        code, out = self.run_check(Host(ss=OTHER_LISTENERS + VNET_LISTENERS), {4242: UNIT})
        self.assertEqual(0, code, out)
        self.assertIn(f"0 failed (VNets: {VNET}; zone {ZONE})", out)

    def test_a_shared_zone_id_that_is_not_this_hosts_zone_fails(self):
        # The S20c runbook once said "one zone id for the three hosts". The role then writes the drop-in into
        # /etc/dnsmasq.d/<shared>/, while S20b's plugin runs dnsmasq@<this host's zone> from its own directory,
        # with no stop-dns-rebind. Everything the old check looked at is in place; it must not pass.
        real_unit = f"dnsmasq@{self.REAL}.service"
        (self.conf / self.REAL).mkdir()
        (self.conf / self.REAL / "00-default.conf").write_text("dhcp-range=198.51.100.50,198.51.100.99\n")
        host = Host(ss=OTHER_LISTENERS + VNET_LISTENERS, instances=[real_unit])
        code, out = self.run_check(host, {4242: real_unit})
        self.assertEqual(1, code, out)
        self.assertEqual(3, out.count(f"is held by pid 4242 of {real_unit}, not {UNIT}"), out)
        self.assertIn(f"FAIL: {UNIT} is inactive, not active", out)
        self.assertIn(f"FAIL: {real_unit} is active: this host carries one zone", out)
        self.assertIn(f"holds 00-default.conf without {check.DROP_IN_NAME}", out)
        # Given the host's real zone, the same host fails on the missing drop-in instead: no way to pass.
        code, out = self.run_check(host, {4242: real_unit}, "--zone", self.REAL, "--vnet", VNET)
        self.assertEqual(1, code, out)
        self.assertIn(f"{check.DROP_IN_NAME} is missing", out)

    def test_a_listener_of_the_default_unit_or_of_no_unit_is_not_the_zones(self):
        for unit in ("dnsmasq.service", "session-3.scope", "init.scope"):
            with self.subTest(unit=unit):
                code, out = self.run_check(Host(ss=VNET_LISTENERS), {4242: unit})
                self.assertEqual(1, code, out)
                self.assertIn(f"of {unit}, not {UNIT}", out)

    def test_every_process_that_holds_the_socket_is_read(self):
        # dnsmasq forks for a TCP query: ss then shows two pids on the listener. One outside the unit fails.
        shared = f'users:(("dnsmasq",pid=4242,fd=7),("dnsmasq",pid=4300,fd=7))'
        ss = VNET_LISTENERS.replace(f"tcp   LISTEN 0      32     {GATEWAY}:53         0.0.0.0:*    {DNSMASQ}",
                                    f"tcp   LISTEN 0      32     {GATEWAY}:53         0.0.0.0:*    {shared}")
        self.assertIn("pid=4300", ss)
        code, out = self.run_check(Host(ss=ss), {4242: UNIT, 4300: UNIT})
        self.assertEqual(0, code, out)
        code, out = self.run_check(Host(ss=ss), {4242: UNIT, 4300: "dnsmasq@other.service"})
        self.assertEqual(1, code, out)
        self.assertEqual(1, out.count("FAIL: "), out)
        self.assertIn("pid 4300 of dnsmasq@other.service", out)

    def test_the_instance_must_be_active_once_a_vnet_is_named(self):
        host = Host(ss=VNET_LISTENERS, instances=[])
        code, out = self.run_check(host, {4242: UNIT})
        self.assertEqual(1, code, out)
        self.assertIn(f"FAIL: {UNIT} is inactive, not active", out)

    def test_before_a_vnet_is_named_the_instance_is_not_asked_for_but_another_one_still_fails(self):
        host = Host()
        code, out = self.run_check(host, {}, "--zone", ZONE)
        self.assertEqual(0, code, out)
        self.assertNotIn(["systemctl", "is-active", UNIT], host.calls)
        code, out = self.run_check(Host(instances=["dnsmasq@other.service"]), {}, "--zone", ZONE)
        self.assertEqual(1, code, out)
        self.assertIn("FAIL: dnsmasq@other.service is active", out)

    def test_another_zone_directory_needs_the_drop_in_only_if_it_holds_configuration(self):
        (self.conf / "empty").mkdir()
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {4242: UNIT})
        self.assertEqual(0, code, out)
        self.assertIn("is empty and is not this host's zone", out)
        (self.conf / "other").mkdir()
        (self.conf / "other" / check.DROP_IN_NAME).write_text(render(), encoding="utf-8")
        (self.conf / "other" / "00-default.conf").write_text("except-interface=lo\n", encoding="utf-8")
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {4242: UNIT})
        self.assertEqual(0, code, out)
        self.assertIn("also carries the drop-in", out)
        (self.conf / "other" / check.DROP_IN_NAME).unlink()
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {4242: UNIT})
        self.assertEqual(1, code, out)
        self.assertIn(f"holds 00-default.conf without {check.DROP_IN_NAME}", out)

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
            f"12:pids:/system.slice/other.service\n1:name=systemd:/system.slice/system-dnsmasq.slice/{UNIT}\n"
            "0::/system.slice/other.service\n", encoding="utf-8")
        code, out = self.run_check(Host(ss=VNET_LISTENERS), {})
        self.assertEqual(0, code, out)

    def test_a_vnet_without_a_zone_is_refused(self):
        host = Host(ss=VNET_LISTENERS)
        code, out = run(host, "--vnet", VNET)
        self.assertEqual(2, code, out)
        self.assertIn("--vnet needs --zone", out)
        self.assertEqual([], host.calls)


def zone_problems(host_vars, spec, shared):
    """What is wrong with where the zone id and the VNet name are set.

    host_vars  {node: its host_vars mapping}, for the Proxmox hosts
    spec       kubernetes/infra/relay-agent-sdn/vnets.yaml, loaded
    shared     {file name: mapping} for every vars file more than one host reads (group_vars, the inventory)
    """
    out = []
    for name, values in sorted(shared.items()):
        for key in ("relay_agent_vnet_dns_zone", "relay_agent_vnet_dns_vnets"):
            if key in json.dumps(values):
                out.append(f"{name} sets {key}: the zone and the VNet differ per host and go in host_vars only")
    zones = {}
    for node, values in sorted(host_vars.items()):
        row = (spec.get("hosts") or {}).get(node)
        if row is None:
            out.append(f"{node}: no row in vnets.yaml")
            continue
        if "relay_agent_vnet_dns_zone" in values:
            zone = values["relay_agent_vnet_dns_zone"]
            zones.setdefault(zone, []).append(node)
            if zone != row["zone"] or row["zone"] is None:
                out.append(f"{node}: relay_agent_vnet_dns_zone is {zone!r}, vnets.yaml says {row['zone']!r}")
        vnets = values.get("relay_agent_vnet_dns_vnets", [])
        if vnets and (vnets != [row["vnet"]] or row["vnet"] is None):
            out.append(f"{node}: relay_agent_vnet_dns_vnets is {vnets!r}, vnets.yaml says {row['vnet']!r}")
        if vnets and not row.get("apply"):
            out.append(f"{node}: relay_agent_vnet_dns_vnets is set, but vnets.yaml does not apply a VNet there")
        if values.get("relay_agent_vnet_dns_state") == "present" and "relay_agent_vnet_dns_zone" not in values:
            out.append(f"{node}: the role is on with no relay_agent_vnet_dns_zone in this host's host_vars")
    for zone, nodes in sorted(zones.items(), key=lambda item: str(item[0])):
        if len(nodes) > 1:
            out.append(f"{', '.join(nodes)} share the zone id {zone!r}: S20b creates one zone per host")
    return out


class ZonePerHost(unittest.TestCase):
    """host_vars against S20b's list. S20b refuses a shared zone; S20c must not be told one."""

    SPEC = {"hosts": {
        "n1": {"apply": False, "zone": "agentz1", "vnet": "agentv1"},
        "n3": {"apply": True, "zone": "agentz3", "vnet": "agentv3"},
    }}

    def test_the_committed_host_vars_agree_with_vnets_yaml(self):
        nodes = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
        self.assertEqual(3, len(nodes))
        host_vars = {}
        for node in nodes:
            path = ROOT / "ansible/host_vars" / f"{node}.yml"
            host_vars[node] = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        shared = {path.name: yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                  for path in sorted((ROOT / "ansible/group_vars").glob("*.yml"))}
        shared["inventory/hosts.yml"] = agent_pins.load_yaml(agent_pins.INVENTORY)
        spec = yaml.safe_load(relay_agent_sdn.VNETS.read_text(encoding="utf-8"))
        self.assertEqual(sorted(spec["hosts"]), sorted(nodes))
        self.assertEqual([], zone_problems(host_vars, spec, shared))

    def test_the_check_can_fail(self):
        good = {"n1": {"relay_agent_vnet_dns_state": "present", "relay_agent_vnet_dns_zone": "agentz1"},
                "n3": {"relay_agent_vnet_dns_state": "present", "relay_agent_vnet_dns_zone": "agentz3",
                       "relay_agent_vnet_dns_vnets": ["agentv3"]}}
        self.assertEqual([], zone_problems(good, self.SPEC, {"all.yml": {"x": 1}}))
        self.assertEqual([], zone_problems({"n1": {}, "n3": {}}, self.SPEC, {}))

        def bad(changes, shared=None, spec=None):
            hosts = {node: dict(values) for node, values in good.items()}
            for node, values in changes.items():
                hosts[node].update(values)
            return zone_problems(hosts, spec or self.SPEC, shared or {})

        # the other host's zone; one id on both hosts; a zone chosen before S20b's list has it
        self.assertTrue(any("vnets.yaml says 'agentz1'" in line for line in bad({"n1": {"relay_agent_vnet_dns_zone": "agentz3"}})))
        self.assertTrue(any("share the zone id" in line for line in bad({"n1": {"relay_agent_vnet_dns_zone": "agentz3"}})))
        unset = {"hosts": {**self.SPEC["hosts"], "n1": {"apply": False, "zone": None, "vnet": None}}}
        self.assertTrue(bad({}, spec=unset))
        # a shared file: group_vars, or the inventory's pve_nodes vars
        self.assertTrue(bad({}, shared={"all.yml": {"relay_agent_vnet_dns_zone": "agentz3"}}))
        self.assertTrue(bad({}, shared={"inventory/hosts.yml": {"all": {"children": {"pve_nodes": {"vars": {
            "relay_agent_vnet_dns_zone": "agentz3"}}}}}}))
        # another host's VNet; a VNet named where none is applied; the role on with the zone left to a default
        self.assertTrue(bad({"n3": {"relay_agent_vnet_dns_vnets": ["agentv1"]}}))
        self.assertTrue(bad({"n1": {"relay_agent_vnet_dns_vnets": ["agentv1"]}}))
        hosts = {"n1": {"relay_agent_vnet_dns_state": "present"}, "n3": {}}
        self.assertTrue(zone_problems(hosts, self.SPEC, {}))
        self.assertTrue(zone_problems({"n9": {}}, self.SPEC, {}))


class ZoneDirectory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.zone = self.root / ZONE
        self.zone.mkdir()
        (self.zone / check.DROP_IN_NAME).write_text(render(), encoding="utf-8")

    def check(self):
        return run(Host(ss=VNET_LISTENERS), "--vnet", VNET, "--zone", ZONE, conf_root=self.root)

    def test_the_rendered_drop_in_passes(self):
        code, out = self.check()
        self.assertEqual(0, code, out)

    def test_a_missing_drop_in_fails(self):
        # For example if the SDN plugin clears the directory when it regenerates its files.
        (self.zone / check.DROP_IN_NAME).unlink()
        code, out = self.check()
        self.assertEqual(1, code)
        self.assertIn("50-relay-agent-vnet.conf is missing", out)

    def test_each_directive_is_required(self):
        full = render()
        for directive in check.REQUIRED_DIRECTIVES:
            with self.subTest(directive=directive):
                kept = [line for line in full.splitlines()
                        if not (line.split("=", 1)[0].strip() == directive)]
                (self.zone / check.DROP_IN_NAME).write_text("\n".join(kept) + "\n", encoding="utf-8")
                code, out = self.check()
                self.assertEqual(1, code, out)
                self.assertIn(f"lacks {directive}", out)

    def test_a_commented_directive_does_not_count(self):
        text = render().replace("\nstop-dns-rebind\n", "\n# stop-dns-rebind\n")
        (self.zone / check.DROP_IN_NAME).write_text(text, encoding="utf-8")
        code, out = self.check()
        self.assertEqual(1, code)
        self.assertIn("lacks stop-dns-rebind", out)

    def test_the_plugins_own_ipv4_files_pass_and_enable_ra_is_a_note(self):
        (self.zone / "00-default.conf").write_text(
            "except-interface=lo\nenable-ra\nbind-dynamic\nno-hosts\n", encoding="utf-8")
        (self.zone / "10-testvn1.conf").write_text(
            f"dhcp-option=tag:x,option:router,{GATEWAY}\n"
            "dhcp-range=set:x,198.51.100.0,static,255.255.255.0,infinite\n"
            f"interface={VNET}\n", encoding="utf-8")
        code, out = self.check()
        self.assertEqual(0, code, out)
        self.assertIn("sets enable-ra (no advertisement without an IPv6 dhcp-range)", out)

    def test_an_ipv6_range_in_any_file_fails(self):
        for line in ("dhcp-range=set:x,2001:db8::,static,64,infinite", "dhcp-range=::,constructor:testvn1,ra-only",
                     "dhcp-range=set:x,fd00::,slaac"):
            with self.subTest(line=line):
                (self.zone / "10-testvn1.conf").write_text(line + "\n", encoding="utf-8")
                code, out = self.check()
                self.assertEqual(1, code, out)
                self.assertIn("sets an IPv6 dhcp-range", out)


class DropIn(unittest.TestCase):
    def test_it_holds_what_the_plan_asks_for_and_nothing_else(self):
        self.assertEqual(["stop-dns-rebind", "rebind-domain-ok=/chifor.me/", "bogus-priv", "domain-needed",
                          "dns-forward-max=150", "log-dhcp"], directives(render()))

    def test_rebind_is_allowed_for_the_estate_zone_only(self):
        edge = yaml.safe_load((ROOT / "kubernetes/edge/hostnames.yaml").read_text(encoding="utf-8"))
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.assertEqual([edge["zone"]], defaults["relay_agent_vnet_dns_rebind_ok_domains"])

    def test_it_sends_no_router_advertisements_and_changes_no_listener(self):
        names = {line.split("=", 1)[0] for line in directives(render())}
        for name in ("enable-ra", "ra-param", "dhcp-range", "interface", "listen-address", "except-interface",
                     "bind-interfaces", "bind-dynamic", "server", "no-resolv", "port", "dhcp-host",
                     "dhcp-script"):
            self.assertNotIn(name, names, name)

    def test_it_agrees_with_what_the_check_requires(self):
        names = {line.split("=", 1)[0] for line in directives(render())}
        self.assertEqual(set(check.REQUIRED_DIRECTIVES), names)
        self.assertEqual("50-relay-agent-vnet.conf", check.DROP_IN_NAME)

    def test_the_forward_cap_is_an_integer(self):
        self.assertIn("dns-forward-max=40", directives(render(relay_agent_vnet_dns_forward_max="40")))


class Role(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        cls.tasks_text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        cls.tasks = yaml.safe_load(cls.tasks_text)
        cls.blocks = {task["when"]: task for task in cls.tasks if "block" in task}
        cls.present = cls.blocks["relay_agent_vnet_dns_state == 'present'"]["block"]
        cls.absent = cls.blocks["relay_agent_vnet_dns_state == 'absent'"]["block"]

    def index(self, block, name):
        names = [task["name"] for task in block]
        self.assertIn(name, names)
        return names.index(name)

    def test_it_is_off_by_default_and_the_zone_has_no_default(self):
        self.assertEqual("off", self.defaults["relay_agent_vnet_dns_state"])
        self.assertNotIn("relay_agent_vnet_dns_zone", self.defaults)
        self.assertEqual([], self.defaults["relay_agent_vnet_dns_vnets"])

    def test_off_runs_the_settings_check_and_nothing_else(self):
        for task in self.tasks:
            if task["name"] == "Check the agent VNet DNS settings":
                self.assertEqual("ansible.builtin.assert", next(k for k in task if k.startswith("ansible.")))
                continue
            self.assertIn("when", task, task["name"])
            condition = task["when"]
            self.assertTrue(condition in ("relay_agent_vnet_dns_state != 'off'",
                                          "relay_agent_vnet_dns_state == 'present'",
                                          "relay_agent_vnet_dns_state == 'absent'"), condition)

    def test_every_task_carries_the_tag(self):
        for task in self.tasks:
            self.assertEqual(["relay_agent_vnet_dns"], task["tags"], task["name"])

    def test_the_default_unit_is_masked_before_the_package_is_installed(self):
        mask = self.index(self.present, "Mask the default dnsmasq.service before the package is installed")
        reload_ = self.index(self.present, "Reload systemd so the mask is in force")
        read_back = self.index(self.present, "Read back that dnsmasq.service is masked")
        quiet = self.index(self.present, "Require that nothing listens on 53 or 67 before the first install")
        install = self.index(self.present, "Install dnsmasq")
        self.assertLess(mask, reload_)
        self.assertLess(reload_, read_back)
        self.assertLess(read_back, quiet)
        self.assertLess(quiet, install)
        task = self.present[mask]["ansible.builtin.file"]
        self.assertEqual({"src": "/dev/null", "dest": "/etc/systemd/system/dnsmasq.service", "state": "link",
                          "force": False}, task)
        self.assertEqual("relay_agent_vnet_dns_masked.stdout | trim != 'masked'",
                         self.present[read_back]["failed_when"])
        # No other task installs the package, and no task installs it before the mask.
        installers = [i for i, t in enumerate(self.present)
                      if "dnsmasq" in json.dumps(t.get("ansible.builtin.apt", {}).get("name", ""))]
        self.assertEqual([install], installers)

    def test_no_task_starts_or_enables_dnsmasq(self):
        for block in (self.present, self.absent):
            for task in block:
                unit = task.get("ansible.builtin.systemd", {})
                self.assertNotIn(unit.get("state"), ("started",), task["name"])
                self.assertNotIn("enabled", unit, task["name"])
                self.assertNotIn("masked", unit, task["name"])
        restart = self.present[self.index(self.present,
                                          "Restart the zone's dnsmasq instance when the drop-in changed")]
        self.assertEqual("dnsmasq@{{ relay_agent_vnet_dns_zone }}.service", restart["ansible.builtin.systemd"]["name"])
        self.assertEqual(["relay_agent_vnet_dns_drop_in is changed",
                          "relay_agent_vnet_dns_instance.stdout | trim == 'active'"], restart["when"])

    def test_an_install_that_removes_a_package_is_refused_before_the_install(self):
        simulate = self.index(self.present, "Simulate the install")
        refuse = self.index(self.present, "Refuse an install that removes a package")
        install = self.index(self.present, "Install dnsmasq")
        self.assertLess(simulate, refuse)
        self.assertLess(refuse, install)
        self.assertIn("'--simulate'", self.present[simulate]["ansible.builtin.command"]["argv"])
        self.assertFalse(self.present[simulate]["changed_when"])

    def test_the_drop_in_is_written_into_the_zone_directory(self):
        task = self.present[self.index(self.present, "Write the zone drop-in")]["ansible.builtin.template"]
        self.assertEqual(TEMPLATE.name, task["src"])
        self.assertEqual("/etc/dnsmasq.d/{{ relay_agent_vnet_dns_zone }}/" + check.DROP_IN_NAME, task["dest"])

    def test_unattended_upgrades_cover_dnsmasq_only_and_never_reboot(self):
        block = self.present[self.index(self.present,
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
        refuse = self.index(self.present, "Refuse to narrow an unattended-upgrades policy this role did not write")
        self.assertLess(refuse, self.index(self.present, "Install dnsmasq"))

    def test_the_last_task_of_present_is_the_listener_check(self):
        last = self.present[-1]
        self.assertEqual("Check the listeners and the drop-in", last["name"])
        argv = last["ansible.builtin.command"]["argv"]
        self.assertIn("'--zone', relay_agent_vnet_dns_zone", argv)
        self.assertIn("relay_agent_vnet_dns_vnets", argv)
        self.assertFalse(last["changed_when"])
        self.assertNotIn("failed_when", last)

    def test_the_rollback_is_refused_while_a_zone_uses_dnsmasq(self):
        refuse = self.index(self.absent, "Refuse the removal while dnsmasq is in use")
        self.assertEqual(2, refuse)
        for task in self.absent[:refuse]:
            self.assertFalse(task["changed_when"], task["name"])
        removed = self.index(self.absent, "Remove dnsmasq")
        unmask = self.index(self.absent, "Remove the mask of dnsmasq.service")
        self.assertLess(removed, unmask)
        self.assertIn("relay_agent_vnet_dns_mask.stat.lnk_source | default('') == '/dev/null'",
                      self.absent[unmask]["when"])

    def test_the_rollback_removes_every_path_present_writes(self):
        written = set()
        for task in self.present + [t for b in self.present if "block" in b for t in b["block"]]:
            for module in ("ansible.builtin.copy", "ansible.builtin.template", "ansible.builtin.file"):
                dest = task.get(module, {}).get("dest") or task.get(module, {}).get("path")
                if dest:
                    written.add(dest)
        absent_text = yaml.safe_dump(self.absent)
        for path in written:
            self.assertIn(path, absent_text, path)

    def test_every_default_is_used_and_every_variable_has_a_source(self):
        used = set(re.findall(r"relay_agent_vnet_dns_[a-z_]+", self.tasks_text))
        used |= set(re.findall(r"relay_agent_vnet_dns_[a-z_]+", TEMPLATE.read_text(encoding="utf-8")))
        registered = set(re.findall(r"register: (relay_agent_vnet_dns_[a-z_]+)", self.tasks_text))
        facts = {"relay_agent_vnet_dns_had_dnsmasq", "relay_agent_vnet_dns_had_unattended"}
        self.assertEqual(set(self.defaults) | {"relay_agent_vnet_dns_zone"}, used - registered - facts)

    def test_the_role_uses_builtin_modules_only(self):
        modules = set(re.findall(r"^\s+(?:- )?([a-z_]+\.[a-z_.]+):", self.tasks_text, re.M))
        self.assertTrue(modules)
        for module in modules:
            self.assertTrue(module.startswith("ansible.builtin."), module)

    def test_site_yml_and_the_justfile_carry_the_role(self):
        plays = yaml.safe_load((ROOT / "ansible/site.yml").read_text(encoding="utf-8"))
        roles = [role for role in plays[0]["roles"] if role["role"] == "relay_agent_vnet_dns"]
        self.assertEqual([{"role": "relay_agent_vnet_dns", "tags": ["relay_agent_vnet_dns"]}], roles)
        self.assertEqual("pve_nodes", plays[0]["hosts"])
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertIn("relay-agent-vnet-dns *args:\n"
                      "    cd {{ansible_dir}} && ansible-playbook site.yml --tags relay_agent_vnet_dns {{args}}\n",
                      justfile)

    def test_the_runbook_has_the_sections_an_apply_needs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("## Preconditions", "## Apply", "## Read-back", "## Rollback", "## Not proved",
                     "relay_agent_vnet_dns_state", "relay_agent_vnet_dns_zone", "relay_agent_vnet_dns_vnets",
                     "relay-agent-vnet-dns-check", "results/s20-readback.md", "OA1", "pvecm status",
                     "--check --diff", "ss -H -lntup",
                     # The zone is per host, from S20b's list, and the logs are where the runbook says.
                     "The zone id differs per host", "kubernetes/infra/relay-agent-sdn/vnets.yaml",
                     "systemctl show -p MainPID", "host-local journal"):
            self.assertIn(word, text, word)
        for stale in ("The zone id is the same on the three hosts", "where the three hosts share it",
                      "the existing journal shipper\ncarries it"):
            self.assertNotIn(stale, text, stale)
        defaults = (ROLE / "defaults/main.yml").read_text(encoding="utf-8")
        self.assertNotIn("Set it once for the three", defaults)
        self.assertIn("PER HOST", defaults)


if __name__ == "__main__":
    unittest.main()
