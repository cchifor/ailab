"""relay_agent_vm_deadline_stop: the independent deadline stop for Relay agent VMs on the Proxmox host (stage S35
of the relay VM-per-agent provider plan) and its filter-layer guard (delta stage D14).

Loads the role's real script (ansible/roles/relay_agent_vm_deadline_stop/files/relay-agent-vm-deadline-stop.py)
and runs it against a fake host: the script takes its command runner and its clock as arguments, so no `pvesh`,
no `qm` and no Proxmox are needed, and the test runs the same on the CI runner and on a workstation. Pinned here:

  * the marker: the first line of the description, exactly what the relay repository's `encodeMarkerDescription`
    writes (the two fixtures below were produced by that function), with or without the Proxmox backend's journal
    line after it; the deadline forms the marker schema accepts and the ones it refuses;
  * the decision: a VM is stopped only when its marker is valid, the deadline plus the grace has passed and its
    status is not `stopped`; a VM with no valid marker is reported and never stopped;
  * the scope: only QEMU members of the configured pools on this node; a template, a container, a storage member
    and a VM on another node are never read or stopped;
  * the only mutation is `qm stop`: every other command is a `pvesh get`;
  * the VM that is stopped is the one that was judged: its marker is read again before every `qm stop`, and one with
    another uid or a deadline that was renewed is left alone;
  * failures: an unreadable pool, configuration or status, a failed stop and a stop that did not stop are counted, logged
    and end the run with 1; a read that fails and leaves a VM unjudged is logged at crit priority; one bad VM, or an
    exception that nobody expected, does not keep the next from being checked;
  * no credential and no network: the script imports nothing that opens a connection and reads no file but the
    guard's own state file;
  * the guard (D14): each of the four conditions has a switch of its own; one that is on is read as bad when it is bad and when it cannot be read; ONE
    BAD READING STOPS NOTHING; the same condition bad on two consecutive readings stops every running VM of the
    guard pools and no other VM; a run too soon after the last one is not a second reading; `report` and dry run
    stop nothing; the test pool is outside the guard unless a drill adds it; every trip is one `crit` line and is
    in the metrics the alert rules read;
  * the role: off by default, the pools are the ones identity.yaml names (read, never repeated), the unit passes the
    settings the script reads, the metrics the role removes are the ones the script writes; only the host tier's
    playbook applies it, and the role and its runbook name that way in and no other.

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_deadline_stop.py" -v
"""
import ast
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/relay_agent_vm_deadline_stop"
SCRIPT = ROLE / "files/relay-agent-vm-deadline-stop.py"
IDENTITY = ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-vm-deadline-stop.md"
MONITORING = ROOT / "kubernetes/apps/infrastructure/monitoring"
GUARD_RULES = MONITORING / "relay-agent-vm-guard-rules.yaml"

# No bytecode next to the script: the role's files directory holds what is copied to the host and nothing else.
_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_deadline_stop", SCRIPT)
    stop = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(stop)
finally:
    sys.dont_write_bytecode = _bytecode

# Output of encodeMarkerDescription (relay repository, packages/vm-provider/marker.ts), run on 2026-12-25 against
# the plan's worktree. Do not reformat: the bytes are the contract.
MARKER = (
    '{"v":1,"owner":{"siteId":"11111111-1111-4111-8111-111111111111","environmentId":"22222222-2222-4222-8222-'
    '222222222222","generation":3,"slot":"relay-1a2b3c4d-s01"},"uid":"33333333-3333-4333-8333-333333333333",'
    '"createOperationId":"44444444-4444-4444-8444-444444444444","requestDigest":"' + "a" * 64 + '",'
    '"specDigest":"' + "b" * 64 + '","imageDigest":"' + "c" * 64 + '","policyDigest":"' + "d" * 64 + '",'
    '"deadline":"2027-01-10T12:00:00Z","completed":["44444444-4444-4444-8444-444444444444"]}'
)
MARKER_WITH_VOLUME = (
    '{"v":1,"owner":{"siteId":"11111111-1111-4111-8111-111111111111","environmentId":"22222222-2222-4222-8222-'
    '222222222222","generation":3,"slot":"relay-1a2b3c4d-s01"},"uid":"33333333-3333-4333-8333-333333333333",'
    '"createOperationId":"44444444-4444-4444-8444-444444444444","requestDigest":"' + "a" * 64 + '",'
    '"specDigest":"' + "b" * 64 + '","imageDigest":"' + "c" * 64 + '","policyDigest":"' + "d" * 64 + '",'
    '"assetId":"55555555-5555-4555-8555-555555555555","workspaceVolumeId":"relay-agent:vm-9001-disk-1",'
    '"deadline":"2027-01-10T12:00:00.250Z","completed":[]}'
)
# The second line the Proxmox backend adds (packages/vm-provider-proxmox/marker.ts, encodeProxmoxDescription).
JOURNAL = '{"v":1,"createdAt":"2027-01-10T08:00:00Z","ops":[]}'
DEADLINE = 1799582400  # 2027-01-10T12:00:00Z
GRACE = 120
NODE = "ai-node3"
POOL = "relay-agent-vms"
TEST_POOL = "relay-agent-vms-build"
OUTER_SHA = "e" * 64
EGRESS_SHA = "f" * 64
NIC = "virtio=BC:24:11:00:00:01,bridge=agent3,firewall=1"


def marker(deadline="2027-01-10T12:00:00Z", **changes):
    value = json.loads(MARKER)
    value["deadline"] = deadline
    value.update(changes)
    return json.dumps(value, separators=(",", ":"))


class Host:
    """A fake Proxmox host: pools, VM configurations and states, and the commands the script may run."""

    def __init__(self):
        self.pools = {POOL: [], TEST_POOL: []}
        self.config = {}
        self.status = {}
        self.calls = []
        self.logs = []
        self.new_pool_form = True      # `pvesh get /pools --poolid X`
        self.old_pool_form = True      # `pvesh get /pools/X`
        self.broken = set()            # paths whose read fails
        self.qm_knows_overrule = True
        self.qm_rc = {}                # vmid -> exit code of `qm stop`
        self.qm_err = {}               # vmid -> what a failing `qm stop` says; absent means a lock
        self.qm_stops = True           # a successful `qm stop` really stops the VM
        # The filter layers the guard reads (D14). The defaults are a host where every layer is on.
        self.firewall_status = (0, "Status: enabled/running\n")
        self.outer = (0, "PASS: the table is loaded and equals the file\n")
        self.cluster_fw_hash = (0, EGRESS_SHA + "\n", "")
        self.vm_firewall = {}          # vmid -> the answer of .../firewall/options; absent means enable 1
        self.time = 0.0                # what the clock says; `run` sets it
        self.on = {}                   # a path of pvesh, "outer" (the table's check) or ("stop", vmid) -> what happens on the host at that call

    def vm(self, vmid, description=MARKER + "\n" + JOURNAL, status="running", pool=POOL, node=NODE,
           kind="qemu", **config):
        self.pools[pool].append({"id": "%s/%d" % (kind, vmid), "vmid": vmid, "node": node, "type": kind})
        self.config[vmid] = dict(config, name="relay-vm-%d" % vmid)
        if description is not None:
            self.config[vmid]["description"] = description
        self.status[vmid] = status

    def runner(self, argv, timeout_s):
        self.calls.append(list(argv))
        tool, verb = argv[0], argv[1]
        if tool == "/usr/bin/pvesh":
            assert verb == "get" and argv[-2:] == ["--output-format", "json"], argv
            path, options = argv[2], argv[3:-2]
            self.on.get(path, lambda: None)()
            if path in self.broken:
                return 1, "", "broken"
            if path == "/pools":
                assert options[0] == "--poolid" and len(options) == 2, argv
                if not self.new_pool_form or options[1] not in self.pools:
                    return 255, "", "no such pool"
                return 0, json.dumps([{"poolid": options[1], "members": self.pools[options[1]]}]), ""
            # Without --current, Proxmox answers the configuration with the changes that are still pending.
            assert options == (["--current", "1"] if path.endswith("/config") else []), argv
            if path.startswith("/pools/"):
                pool = path[len("/pools/"):]
                if not self.old_pool_form or pool not in self.pools:
                    return 255, "", "no such pool"
                return 0, json.dumps({"members": self.pools[pool]}), ""
            match = re.match(r"^/nodes/%s/qemu/(\d+)/(config|status/current|firewall/options)$" % NODE, path)
            assert match, argv
            vmid = int(match.group(1))
            if match.group(2) == "config":
                return 0, json.dumps(self.config[vmid]), ""
            if match.group(2) == "firewall/options":
                return 0, json.dumps(self.vm_firewall.get(vmid, {"enable": 1})), ""
            return 0, json.dumps({"status": self.status[vmid], "vmid": vmid}), ""
        if tool == "/usr/sbin/pve-firewall":
            assert argv == ["/usr/sbin/pve-firewall", "status"], argv
            return self.firewall_status[0], self.firewall_status[1], ""
        if tool == "/usr/local/sbin/relay-agent-outer-filter":
            assert argv[1:] == ["check", "--require-enabled", "--sha256", OUTER_SHA], argv
            self.on.get("outer", lambda: None)()
            return self.outer[0], self.outer[1], ""
        if tool == "/usr/bin/python3":
            assert argv[1:] == ["-I", "/usr/local/lib/relay-agent-vm-deadline-stop/relay_agent_firewall.py",
                                "hash", "--cluster-fw", "/etc/pve/firewall/cluster.fw"], argv
            return self.cluster_fw_hash
        assert tool == "/usr/sbin/qm" and verb == "stop", argv
        vmid = int(argv[2])
        self.on.get(("stop", vmid), lambda: None)()
        if "--overrule-shutdown" in argv and not self.qm_knows_overrule:
            return 255, "", "Unknown option: overrule-shutdown\n400 unable to parse option"
        code = self.qm_rc.get(vmid, 0)
        if code == 0 and self.qm_stops:
            self.status[vmid] = "stopped"
        return code, "", "" if code == 0 else self.qm_err.get(vmid, "can't lock file '/var/lock/qemu-server/lock-%d.conf'" % vmid)

    def run(self, now=DEADLINE + GRACE, **env):
        settings = {"RELAY_VM_DEADLINE_STOP_POOLS": "%s,%s" % (POOL, TEST_POOL)}
        settings.update(env)
        self.time = now
        return stop.main(env=settings, runner=self.runner, clock=lambda: self.time, hostname=NODE + ".lan",
                         log=lambda level, text: self.logs.append((level, text)))

    def passes(self, seconds):
        """For `on`: a command that takes this long."""
        def wait():
            self.time += seconds
        return wait

    def stops(self):
        return [call for call in self.calls if call[0] == "/usr/sbin/qm"]

    def stopped_vmids(self):
        return [int(call[2]) for call in self.stops()]

    def log_text(self, level=None):
        return "\n".join(text for lvl, text in self.logs if level in (None, lvl))


class MarkerParsing(unittest.TestCase):
    def test_reads_the_marker_the_relay_encoder_writes(self):
        got = stop.parse_marker(MARKER)
        self.assertEqual("2027-01-10T12:00:00Z", got.deadline)
        self.assertEqual(DEADLINE, got.deadline_epoch)
        self.assertEqual(
            "uid=33333333-3333-4333-8333-333333333333 environment=22222222-2222-4222-8222-222222222222 "
            "generation=3 slot=relay-1a2b3c4d-s01", got.label)

    def test_reads_a_marker_with_a_workspace_volume_and_a_fractional_deadline(self):
        got = stop.parse_marker(MARKER_WITH_VOLUME)
        self.assertEqual(DEADLINE + 0.25, got.deadline_epoch)

    def test_reads_only_the_first_line(self):
        # The Proxmox backend's description is the marker, a line feed and its journal; one trailing line feed
        # is how the configuration file gives it back.
        for text in (MARKER + "\n" + JOURNAL, MARKER + "\n" + JOURNAL + "\n", MARKER + "\n",
                     MARKER + "\r\n" + JOURNAL, MARKER + "\nnot json at all"):
            self.assertEqual(DEADLINE, stop.parse_marker(text).deadline_epoch, text[-40:])

    def test_a_marker_on_the_second_line_is_not_a_marker(self):
        self.assertIsNone(stop.parse_marker("operator note\n" + MARKER))
        self.assertIsNone(stop.parse_marker(JOURNAL + "\n" + MARKER))

    def test_no_marker(self):
        for text in (None, "", "\n", "an operator's note", "relay-image-digest=" + "a" * 64, "[]", "null",
                     "7", '"2027-01-10T12:00:00Z"', "{", MARKER[:-1], 12, {"v": 1}, b"{}"):
            self.assertIsNone(stop.parse_marker(text), repr(text)[:60])

    def test_a_description_that_the_parser_gives_up_on_is_not_a_marker(self):
        # Python 3.13 (Debian 13) answers 8192 brackets with a plain error, an older one with a RecursionError.
        self.assertIsNone(stop.parse_marker("[" * 8192))
        with mock.patch.object(stop.json, "loads", side_effect=RecursionError):
            self.assertIsNone(stop.parse_marker(MARKER))

    def test_the_version_must_be_the_number_one(self):
        for version in (2, 0, "1", True, 1.5, None):
            self.assertIsNone(stop.parse_marker(marker(v=version)), repr(version))
        without = json.loads(MARKER)
        del without["v"]
        self.assertIsNone(stop.parse_marker(json.dumps(without)))

    def test_the_journal_line_alone_is_not_a_marker(self):
        # It has v 1 and no deadline.
        self.assertIsNone(stop.parse_marker(JOURNAL))

    def test_an_over_long_description_is_not_a_marker(self):
        self.assertIsNotNone(stop.parse_marker(MARKER + "\n" + "x" * (8193 - len(MARKER) - 1)))
        self.assertIsNone(stop.parse_marker(MARKER + "\n" + "x" * (8193 - len(MARKER))))

    def test_a_readable_deadline_is_enough(self):
        # Looser than the agent's decoder on purpose: a marker the agent would call "not ours" and never stop is
        # exactly the case the host is for.
        got = stop.parse_marker('{"v":1,"deadline":"2027-01-10T12:00:00Z","owner":{"generation":"x"},"uid":7}')
        self.assertEqual(DEADLINE, got.deadline_epoch)
        self.assertEqual("", got.label)

    def test_nothing_from_the_marker_reaches_the_log_unchecked(self):
        got = stop.parse_marker(marker(uid="x\nINJECTED", owner={"environmentId": "<3>forged", "generation": -1,
                                                                "slot": "UPPER CASE"}))
        self.assertEqual("", got.label)

    def test_deadline_forms_the_marker_schema_accepts(self):
        # Checked against the relay schema (zod `z.iso.datetime().max(40)`) on 2026-12-25.
        for text, epoch in (("2027-01-10T12:00:00Z", DEADLINE),
                            ("2027-01-10T12:00:00.123456789Z", DEADLINE + 0.123456789),
                            ("2027-01-10T12:00:00.0Z", DEADLINE),
                            ("2028-02-29T00:00:00Z", 1835395200),
                            ("1970-01-01T00:00:00Z", 0)):
            self.assertAlmostEqual(epoch, stop.parse_instant(text), places=6, msg=text)

    def test_deadline_forms_the_marker_schema_refuses(self):
        for text in ("2027-01-10T12:00Z", "2027-01-10T12:00:00+00:00", "2027-01-10T12:00:00",
                     "2027-01-10 12:00:00Z", "2027-02-30T12:00:00Z", "2027-02-29T12:00:00Z",
                     "2027-01-10T24:00:00Z", "2027-01-10t12:00:00z", "2027-01-10T23:59:60Z",
                     "2027-13-01T00:00:00Z", "2027-00-10T00:00:00Z", "2027-01-00T00:00:00Z",
                     "2027-01-10T12:60:00Z", "2027-01-10T12:00:00.Z", " 2027-01-10T12:00:00Z",
                     "2027-01-10T12:00:00Z\n", "\uff12\uff10\uff12\uff17-01-10T12:00:00Z", "0000-01-01T00:00:00Z",
                     "2027-01-10T12:00:00." + "1" * 20 + "Z", "", "never", 1799582400, None):
            self.assertIsNone(stop.parse_instant(text), repr(text))
            if isinstance(text, str):
                self.assertIsNone(stop.parse_marker(marker(deadline=text)), repr(text))

    def test_expiry_is_the_deadline_plus_the_grace(self):
        got = stop.parse_marker(MARKER)
        self.assertFalse(stop.is_expired(got, DEADLINE, GRACE))
        self.assertFalse(stop.is_expired(got, DEADLINE + GRACE - 1, GRACE))
        self.assertTrue(stop.is_expired(got, DEADLINE + GRACE, GRACE))
        self.assertTrue(stop.is_expired(got, DEADLINE, 0))


class PoolAnswers(unittest.TestCase):
    def test_both_answer_forms(self):
        members = [{"vmid": 9001, "node": NODE, "type": "qemu"}]
        self.assertEqual(members, stop.pool_members([{"poolid": POOL, "members": members}]))
        self.assertEqual(members, stop.pool_members({"members": members}))
        self.assertEqual([], stop.pool_members({"members": []}))

    def test_an_answer_without_a_member_list_is_no_answer(self):
        for value in (None, [], [{"poolid": POOL}], {"poolid": POOL}, {"members": None}, "x",
                      [{"members": []}, {"members": []}]):
            self.assertIsNone(stop.pool_members(value), repr(value))

    def test_only_qemu_members_on_this_node(self):
        members = [
            {"vmid": 9001, "node": NODE, "type": "qemu"},
            {"vmid": "9002", "node": NODE, "type": "qemu"},
            {"vmid": 9003, "node": "ai-node1", "type": "qemu"},
            {"vmid": 9004, "node": NODE, "type": "lxc"},
            {"storage": "relay-agent", "node": NODE, "type": "storage"},
            {"vmid": 9001, "node": NODE, "type": "qemu"},
            {"vmid": True, "node": NODE, "type": "qemu"},
            {"vmid": "9005; reboot", "node": NODE, "type": "qemu"},
            {"vmid": -5, "node": NODE, "type": "qemu"},
            {"vmid": 9.5, "node": NODE, "type": "qemu"},
            "junk",
        ]
        self.assertEqual([9001, 9002], stop.local_vmids(members, NODE))


class Decision(unittest.TestCase):
    def setUp(self):
        self.host = Host()

    def test_stops_a_running_vm_past_its_deadline_and_grace(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run())
        self.assertEqual([["/usr/sbin/qm", "stop", "9001", "--timeout", "60", "--overrule-shutdown", "1"]],
                         self.host.stops())
        self.assertEqual("stopped", self.host.status[9001])
        self.assertIn("vmid 9001 (pool relay-agent-vms): stopped at the deadline by the host",
                      self.host.log_text("warning"))
        self.assertIn("uid=33333333-3333-4333-8333-333333333333", self.host.log_text("warning"))

    def test_leaves_a_vm_inside_the_grace_alone(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(now=DEADLINE + GRACE - 1))
        self.assertEqual([], self.host.stops())
        self.assertEqual("running", self.host.status[9001])

    def test_leaves_a_vm_before_its_deadline_alone_and_never_reads_its_status(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(now=DEADLINE - 3600))
        self.assertEqual([], self.host.stops())
        self.assertFalse([c for c in self.host.calls if c[2].endswith("/status/current")])

    def test_the_grace_is_a_setting(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(now=DEADLINE, RELAY_VM_DEADLINE_STOP_GRACE_S="0"))
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_an_expired_vm_that_is_already_stopped_is_not_stopped_again(self):
        self.host.vm(9001, status="stopped")
        self.assertEqual(0, self.host.run())
        self.assertEqual([], self.host.stops())

    def test_any_status_but_stopped_is_stopped(self):
        # `paused`, or a value this script has never seen: an expired, marked VM that is not known to be stopped.
        self.host.vm(9001, status="paused")
        self.host.vm(9002, status="something-new")
        self.assertEqual(0, self.host.run())
        self.assertEqual([9001, 9002], self.host.stopped_vmids())

    def test_a_vm_without_a_valid_marker_is_reported_and_never_stopped(self):
        self.host.vm(9001, description=None)
        self.host.vm(9002, description="an operator's scratch VM")
        self.host.vm(9003, description=marker(deadline="yesterday"))
        self.host.vm(9004, description=marker(v=2))
        self.host.vm(9005, description=None, status="stopped")   # e.g. a workspace holder VM
        self.assertEqual(0, self.host.run(now=DEADLINE + 10 ** 6))
        self.assertEqual([], self.host.stops())
        for vmid in (9001, 9002, 9003, 9004):
            self.assertIn("vmid %d (pool relay-agent-vms): no valid marker and status running; NOT stopped" % vmid,
                          self.host.log_text("warning"))
        self.assertNotIn("vmid 9005", self.host.log_text("warning"))
        self.assertIn("5 without a marker (4 not stopped)", self.host.log_text("info"))

    def test_scope_is_the_configured_pools_on_this_node(self):
        self.host.vm(9001)
        self.host.vm(9101, pool=TEST_POOL)
        self.host.vm(9002, node="ai-node1")
        self.host.vm(9003, kind="lxc")
        self.host.pools["other"] = []
        self.host.vm(4304, pool="other")
        self.assertEqual(0, self.host.run())
        self.assertEqual([9001, 9101], self.host.stopped_vmids())
        touched = " ".join(" ".join(call) for call in self.host.calls)
        for vmid in (9002, 9003, 4304):
            self.assertNotIn(str(vmid), touched)
            self.assertEqual("running", self.host.status[vmid])

    def test_a_template_is_never_stopped(self):
        self.host.vm(9001, template=1)
        self.assertEqual(0, self.host.run())
        self.assertEqual([], self.host.stops())

    def test_one_pool_setting_reads_one_pool(self):
        self.host.vm(9001)
        self.host.vm(9101, pool=TEST_POOL)
        self.assertEqual(0, self.host.run(RELAY_VM_DEADLINE_STOP_POOLS=TEST_POOL))
        self.assertEqual([9101], self.host.stopped_vmids())

    def test_the_node_can_be_set(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(RELAY_VM_DEADLINE_STOP_NODE="ai-node1"))
        self.assertEqual([], self.host.stops())

    def test_dry_run_reports_and_stops_nothing(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(RELAY_VM_DEADLINE_STOP_DRY_RUN="1"))
        self.assertEqual([], self.host.stops())
        self.assertEqual("running", self.host.status[9001])
        self.assertIn("DRY RUN, not stopping. vmid 9001", self.host.log_text("warning"))

    def test_the_only_mutation_is_qm_stop(self):
        self.host.vm(9001)
        self.host.vm(9002, description=None)
        self.host.vm(9003, status="stopped")
        self.host.run()
        for call in self.host.calls:
            if call[0] == "/usr/bin/pvesh":
                self.assertEqual("get", call[1], call)
            else:
                self.assertEqual(["/usr/sbin/qm", "stop"], call[:2], call)
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_the_older_pool_path_is_the_fallback(self):
        self.host.new_pool_form = False
        self.host.vm(9001)
        self.assertEqual(0, self.host.run())
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_a_qm_without_overrule_shutdown_gets_the_plain_stop(self):
        self.host.qm_knows_overrule = False
        self.host.vm(9001)
        self.assertEqual(0, self.host.run())
        self.assertEqual([["/usr/sbin/qm", "stop", "9001", "--timeout", "60", "--overrule-shutdown", "1"],
                          ["/usr/sbin/qm", "stop", "9001", "--timeout", "60"]], self.host.stops())
        self.assertEqual("stopped", self.host.status[9001])

    def test_any_other_failure_of_the_stop_is_left_to_the_next_run(self):
        """A stop that hangs costs one timeout, not two: the next run is a minute away and looks at the VM again."""
        self.host.vm(9001)
        self.host.qm_rc[9001] = 255
        self.assertEqual(1, self.host.run())
        self.assertEqual([["/usr/sbin/qm", "stop", "9001", "--timeout", "60", "--overrule-shutdown", "1"]], self.host.stops())

    def later(self, **changes):
        """For `on`: the owner of VM 9001 writes this marker, a deadline ten minutes ahead unless one is given."""
        def write():
            self.host.config[9001]["description"] = marker(**{"deadline": "2027-01-10T12:12:00Z", **changes})
        return write

    def left_alone(self, stops=0):
        self.host.run()
        self.assertEqual(stops, len(self.host.stops()))
        self.assertEqual("running", self.host.status[9001])
        self.assertIn("vmid 9001 (pool relay-agent-vms): the marker is not the one that was judged; NOT stopped",
                      self.host.log_text("warning"))
        self.assertNotIn("the stop failed", self.host.log_text())

    def test_a_deadline_that_is_renewed_while_the_run_looks_keeps_the_vm_running(self):
        """A Job writes a new deadline into a VM that was stopped with an old one, and starts it at once."""
        self.host.vm(9001)
        self.host.on["/nodes/%s/qemu/9001/status/current" % NODE] = self.later()
        self.left_alone()

    def test_another_vm_under_the_same_vmid_is_not_stopped_for_the_first_ones_deadline(self):
        self.host.vm(9001)
        self.host.on["/nodes/%s/qemu/9001/status/current" % NODE] = self.later(
            deadline="2027-01-10T12:00:00Z", uid="66666666-6666-4666-8666-666666666666")
        self.left_alone()

    def test_a_vm_that_lost_its_marker_meanwhile_is_not_stopped(self):
        self.host.vm(9001)
        self.host.on["/nodes/%s/qemu/9001/status/current" % NODE] = lambda: self.host.config[9001].pop("description", None)
        self.left_alone()

    def test_the_second_attempt_looks_again_too(self):
        self.host.qm_knows_overrule = False
        self.host.vm(9001)
        self.host.on["stop", 9001] = self.later()
        self.left_alone(stops=1)

    def test_a_vm_that_cannot_be_read_again_before_the_stop_is_left_to_the_next_run_and_that_is_critical(self):
        self.host.vm(9001)
        self.host.on["/nodes/%s/qemu/9001/status/current" % NODE] = lambda: self.host.broken.add(
            "/nodes/%s/qemu/9001/config" % NODE)
        self.assertEqual(1, self.host.run())
        self.assertEqual([], self.host.stops())
        self.assertIn("vmid 9001 (pool relay-agent-vms): the configuration could not be read again before the stop",
                      self.host.log_text("crit"))
        self.host.on.clear()
        self.host.broken.clear()
        self.assertEqual(0, self.host.run(now=DEADLINE + GRACE + 60))
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_the_grace_is_judged_when_the_vm_is_looked_at(self):
        """The first VM's stop takes a minute and a half. The second one's grace ends in that time, and it does not wait for
        the next run."""
        self.host.vm(9001)
        self.host.vm(9002, description=marker(deadline="2027-01-10T12:01:00Z"))
        self.host.on["stop", 9001] = self.host.passes(90)
        self.assertEqual(0, self.host.run())
        self.assertEqual([9001, 9002], self.host.stopped_vmids())

    def test_overrule_shutdown_can_be_switched_off(self):
        self.host.vm(9001)
        self.assertEqual(0, self.host.run(RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN="0",
                                          RELAY_VM_DEADLINE_STOP_STOP_TIMEOUT_S="20"))
        self.assertEqual([["/usr/sbin/qm", "stop", "9001", "--timeout", "20"]], self.host.stops())


class Failures(unittest.TestCase):
    def setUp(self):
        self.host = Host()

    def test_an_unreadable_pool_fails_the_run_and_the_other_pool_is_still_checked(self):
        self.host.new_pool_form = False
        self.host.broken.add("/pools/" + POOL)
        self.host.vm(9001)
        self.host.vm(9101, pool=TEST_POOL)
        self.assertEqual(1, self.host.run())
        self.assertEqual([9101], self.host.stopped_vmids())
        self.assertIn("pool relay-agent-vms: the member list could not be read", self.host.log_text("crit"))

    def test_a_pool_that_does_not_exist_fails_the_run(self):
        self.assertEqual(1, self.host.run(RELAY_VM_DEADLINE_STOP_POOLS="no-such-pool"))

    def test_an_unreadable_configuration_fails_the_run_and_the_next_vm_is_still_checked(self):
        self.host.vm(9001)
        self.host.vm(9002)
        self.host.broken.add("/nodes/%s/qemu/9001/config" % NODE)
        self.assertEqual(1, self.host.run())
        self.assertEqual([9002], self.host.stopped_vmids())
        self.assertIn("vmid 9001 (pool relay-agent-vms): the configuration could not be read",
                      self.host.log_text("crit"))

    def test_a_check_that_ends_in_an_exception_does_not_keep_the_next_vm_from_being_checked(self):
        self.host.vm(9001)
        self.host.vm(9002)

        def unexpected():
            raise RuntimeError("nobody expects this one")
        self.host.on["/nodes/%s/qemu/9001/config" % NODE] = unexpected
        self.assertEqual(1, self.host.run())
        self.assertEqual([9002], self.host.stopped_vmids())
        self.assertIn("vmid 9001 (pool relay-agent-vms): the check ended with RuntimeError", self.host.log_text("crit"))

    def test_an_unreadable_status_of_an_expired_vm_means_stop(self):
        # Not known to be stopped. `qm stop` on a stopped VM is harmless.
        self.host.vm(9001)
        self.host.broken.add("/nodes/%s/qemu/9001/status/current" % NODE)
        self.assertEqual(1, self.host.run())   # the read-back fails too, so the run is not clean
        self.assertEqual([9001], self.host.stopped_vmids())
        self.assertEqual("stopped", self.host.status[9001])

    def test_a_failed_stop_fails_the_run_and_the_next_vm_is_still_stopped(self):
        self.host.vm(9001)
        self.host.vm(9002)
        self.host.qm_rc[9001] = 255
        self.assertEqual(1, self.host.run())
        self.assertEqual("running", self.host.status[9001])
        self.assertEqual("stopped", self.host.status[9002])
        self.assertIn("vmid 9001 (pool relay-agent-vms): the stop failed; the next run tries again",
                      self.host.log_text("err"))
        self.assertIn("1 stop failure(s)", self.host.log_text("info"))

    def test_a_stop_that_did_not_stop_fails_the_run(self):
        self.host.qm_stops = False
        self.host.vm(9001)
        self.assertEqual(1, self.host.run())
        self.assertIn("`qm stop` returned 0 but the status is running", self.host.log_text("err"))

    def test_the_next_run_tries_a_failed_stop_again(self):
        self.host.vm(9001)
        self.host.qm_rc[9001] = 255
        self.assertEqual(1, self.host.run())
        del self.host.qm_rc[9001]
        self.assertEqual(0, self.host.run(now=DEADLINE + GRACE + 60))
        self.assertEqual("stopped", self.host.status[9001])

    def test_garbage_from_pvesh_is_a_failed_read(self):
        self.host.vm(9001)
        self.host.runner = lambda argv, timeout_s: (0, "not json", "")
        self.assertEqual(1, self.host.run())

    def test_an_answer_that_the_parser_gives_up_on_is_a_failed_read_and_the_other_pool_is_still_checked(self):
        """So many brackets are a RecursionError, which is no ValueError. A pool is read outside the net of a single VM."""
        self.host.vm(9001)
        self.host.vm(9101, pool=TEST_POOL)
        answer = self.host.runner
        self.host.runner = lambda argv, timeout_s: (
            (0, "[" * 100000, "") if POOL in argv or "/pools/" + POOL in argv else answer(argv, timeout_s))
        self.assertEqual(1, self.host.run())
        self.assertEqual([9101], self.host.stopped_vmids())
        self.assertIn("pool relay-agent-vms: the member list could not be read", self.host.log_text("crit"))

    def test_a_command_that_cannot_run_or_hangs_is_a_failed_read_not_a_crash(self):
        code, _out, err = stop.run_command(["/nonexistent/relay-agent-vm-deadline-stop-test"], 5)
        self.assertEqual(127, code)
        self.assertTrue(err)
        code, out, err = stop.run_command([sys.executable, "-c", "import time; time.sleep(30)"], 1)
        self.assertEqual((124, "", "timed out after 1 s"), (code, out, err))
        code, out, _err = stop.run_command([sys.executable, "-c", r"import os; os.write(1, b'a\xff\xfeb')"], 30)
        self.assertEqual((0, "a\ufffd\ufffdb"), (code, out))   # not UTF-8: read all the same
        self.host.runner = stop.run_command
        self.assertEqual(1, self.host.run(RELAY_VM_DEADLINE_STOP_PVESH="/nonexistent/pvesh"))

    def test_bad_settings_exit_2_and_run_nothing(self):
        for env in ({"RELAY_VM_DEADLINE_STOP_POOLS": ""},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "--poolid"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "a/../b"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "a b"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": POOL + "\n"},
                    {"RELAY_VM_DEADLINE_STOP_GRACE_S": "120\n"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "%s,%s" % (POOL, POOL)},
                    {"RELAY_VM_DEADLINE_STOP_GRACE_S": "-1"},
                    {"RELAY_VM_DEADLINE_STOP_GRACE_S": "5m"},
                    {"RELAY_VM_DEADLINE_STOP_GRACE_S": "86401"},
                    {"RELAY_VM_DEADLINE_STOP_STOP_TIMEOUT_S": "0"},
                    {"RELAY_VM_DEADLINE_STOP_DRY_RUN": "yes"},
                    {"RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN": "true"},
                    {"RELAY_VM_DEADLINE_STOP_NODE": "ai-node3/../x"},
                    {"RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR": "relative/dir"}):
            host = Host()
            host.vm(9001)
            self.assertEqual(2, host.run(**env), env)
            self.assertEqual([], host.calls, env)
            self.assertIn("bad setting, nothing checked", host.log_text("err"))


class Textfile(unittest.TestCase):
    def test_writes_every_metric_in_one_file(self):
        host = Host()
        host.vm(9001)
        host.vm(9002, description=None)
        host.vm(9003, status="stopped")
        host.vm(9004, description=marker(deadline="2027-01-11T12:00:00Z"))
        host.vm(9005)
        host.qm_rc[9005] = 1
        with tempfile.TemporaryDirectory() as directory:
            # The script wants a leading slash; a workstation path is given without its drive letter.
            target = Path(directory).as_posix()[len(Path(directory).drive):]
            self.assertEqual(1, host.run(RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR=target))
            self.assertEqual(["relay_agent_vm_deadline_stop.prom"], [p.name for p in Path(directory).iterdir()])
            text = (Path(directory) / "relay_agent_vm_deadline_stop.prom").read_text(encoding="utf-8")
        values = dict(line.split(" ") for line in text.splitlines() if not line.startswith("#"))
        self.assertEqual({
            "relay_agent_vm_deadline_stop_last_run_timestamp_seconds": str(DEADLINE + GRACE),
            "relay_agent_vm_deadline_stop_run_ok": "0",
            "relay_agent_vm_deadline_stop_dry_run": "0",
            "relay_agent_vm_deadline_stop_grace_seconds": str(GRACE),
            "relay_agent_vm_deadline_stop_vms": "5",
            "relay_agent_vm_deadline_stop_expired_vms": "3",
            "relay_agent_vm_deadline_stop_stopped_vms": "1",
            "relay_agent_vm_deadline_stop_would_stop_vms": "0",
            "relay_agent_vm_deadline_stop_stop_failures": "1",
            "relay_agent_vm_deadline_stop_unmarked_vms": "1",
            "relay_agent_vm_deadline_stop_unmarked_running_vms": "1",
            "relay_agent_vm_deadline_stop_errors": "1",
            "relay_agent_vm_deadline_stop_guard_running_vms": "0",
            "relay_agent_vm_deadline_stop_guard_tripped": "0",
            "relay_agent_vm_deadline_stop_guard_last_trip_timestamp_seconds": "0",
            "relay_agent_vm_deadline_stop_guard_stopped_vms": "0",
            "relay_agent_vm_deadline_stop_guard_would_stop_vms": "0",
            # Every condition is off, and one that is not read has no series that calls it good.
            **{'relay_agent_vm_deadline_stop_guard_mode{condition="%s"}' % name: "0" for name in stop.CONDITIONS},
        }, values)
        for name in values:
            name = name.split("{")[0]
            self.assertIn("# HELP %s " % name, text)
            self.assertIn("# TYPE %s gauge\n" % name, text)
        self.assertTrue(text.endswith("\n"))

    def test_the_time_of_the_last_run_is_the_time_it_ended(self):
        """The alert counts from it: a run of six minutes that wrote the time it began would be late when it is done."""
        host = Host()
        host.vm(9001)
        host.on["stop", 9001] = host.passes(360)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).as_posix()[len(Path(directory).drive):]
            self.assertEqual(0, host.run(RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR=target))
            text = (Path(directory) / "relay_agent_vm_deadline_stop.prom").read_text(encoding="utf-8")
        self.assertIn("\nrelay_agent_vm_deadline_stop_last_run_timestamp_seconds %d\n" % (DEADLINE + GRACE + 360), text)

    def test_no_directory_no_file_and_an_unwritable_one_fails_the_run(self):
        host = Host()
        self.assertEqual(0, host.run())
        self.assertEqual(1, host.run(RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR="/nonexistent/relay-deadline-stop-test"))
        self.assertIn("the metrics file could not be written", host.log_text("err"))


class NoCredentialNoNetwork(unittest.TestCase):
    """The stop must work with the provider token revoked and the cluster API unreachable: it may use neither."""

    def setUp(self):
        self.source = SCRIPT.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_imports_nothing_that_opens_a_connection(self):
        imported = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertEqual({"calendar", "json", "os", "re", "socket", "subprocess", "sys", "time", "typing"}, imported)
        # socket is there for the host's own name and nothing else.
        used = {node.attr for node in ast.walk(self.tree)
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "socket"}
        self.assertEqual({"gethostname"}, used)

    def test_reads_no_file_and_names_no_credential(self):
        opens = [node for node in ast.walk(self.tree)
                 if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "open"]
        # Written: the metrics file and the guard's state. Read: the guard's state and nothing else.
        self.assertEqual(["r", "w", "w"], sorted(node.args[1].value for node in opens))
        read = [node for node in opens if node.args[1].value == "r"][0]
        self.assertEqual("self._state_path()", ast.unparse(read.args[0]))
        self.assertIn("return os.path.join(self.config.state_dir, STATE_NAME)", self.source)
        for word in ("token", "PVEAPIToken", "password", "secret", "https://", "http://", "curl", "kubectl"):
            self.assertNotIn(word.lower(), self.source.lower().replace("provider token", ""), word)

    def test_runs_commands_without_a_shell(self):
        self.assertNotIn("shell=True", self.source)
        self.assertNotIn("os.system", self.source)
        self.assertTrue(self.source.startswith("#!/usr/bin/python3\n"))
        self.assertNotIn("\r", self.source)


GUARD = "relay_agent_vm_deadline_stop_guard"


def role_defaults(**over):
    """The role's defaults, with the expressions that read identity.yaml evaluated as Ansible does: `lookup` of
    a file beside the playbook, and native values."""
    from jinja2.nativetypes import NativeEnvironment
    raw = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    env = NativeEnvironment(undefined=jinja2.StrictUndefined)
    env.filters["from_yaml"] = yaml.safe_load
    env.globals["lookup"] = lambda plugin, path: Path(path).read_text(encoding="utf-8")
    known = {"playbook_dir": (ROOT / "ansible").as_posix(), **{k: v for k, v in raw.items() if GUARD + "_" in k}, **over}
    for name in ("relay_agent_vm_deadline_stop_identity", "relay_agent_vm_deadline_stop_pools",
                 GUARD + "_pools", GUARD + "_outer_table"):
        known[name] = raw[name] = env.from_string(raw[name]).render(**known)
    raw.update({name: value for name, value in over.items() if name in raw})
    known.update(raw)
    known[GUARD] = raw[GUARD] = {name: env.from_string(value).render(**known) for name, value in raw[GUARD].items()}
    raw[GUARD + "_on"] = env.from_string(raw[GUARD + "_on"]).render(**known)
    del raw["relay_agent_vm_deadline_stop_identity"]
    return raw


class Role(unittest.TestCase):
    def setUp(self):
        self.defaults = role_defaults()
        self.tasks = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        # trim_blocks and keep_trailing_newline as Ansible sets them.
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True,
                                      keep_trailing_newline=True)
        self.env.filters["bool"] = lambda value: value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")

    def render(self, name, **changes):
        source = (ROLE / "templates" / name).read_text(encoding="utf-8")
        return self.env.from_string(source).render(**dict(self.defaults, **changes))

    def unit_environment(self, **changes):
        text = self.render("relay-agent-vm-deadline-stop.service.j2", **changes)
        return dict(line[len("Environment="):].split("=", 1) for line in text.splitlines()
                    if line.startswith("Environment="))

    def test_off_by_default_and_armed_when_on(self):
        self.assertIs(False, self.defaults["relay_agent_vm_deadline_stop_enabled"])
        self.assertIs(False, self.defaults["relay_agent_vm_deadline_stop_dry_run"])
        self.assertIs(False, self.defaults["relay_agent_vm_deadline_stop_ip_deny"])

    def test_the_pools_are_the_ones_the_owner_bootstrap_creates(self):
        pools = yaml.safe_load(IDENTITY.read_text(encoding="utf-8"))["pools"]
        self.assertEqual([pools["agent"], pools["build"]], self.defaults["relay_agent_vm_deadline_stop_pools"])
        # No VM of the agent network runs without the outer table: neither an agent's nor the build's and the gate's.
        self.assertEqual([pools["agent"], pools["build"]], self.defaults["relay_agent_vm_deadline_stop_guard_pools"])
        self.assertEqual((POOL, TEST_POOL), (pools["agent"], pools["build"]))
        # Read from identity.yaml, not typed a second time.
        text = (ROLE / "defaults/main.yml").read_text(encoding="utf-8")
        for name in pools.values():
            self.assertNotIn(name, text)

    def test_the_unit_passes_settings_the_script_accepts(self):
        env = self.unit_environment()
        self.assertEqual({
            "RELAY_VM_DEADLINE_STOP_POOLS": "relay-agent-vms,relay-agent-vms-build",
            "RELAY_VM_DEADLINE_STOP_GRACE_S": str(GRACE),
            "RELAY_VM_DEADLINE_STOP_STOP_TIMEOUT_S": "60",
            "RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN": "1",
            "RELAY_VM_DEADLINE_STOP_DRY_RUN": "0",
            "RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR": "/var/lib/prometheus/node-exporter",
            "RELAY_VM_DEADLINE_STOP_GUARD": "cluster_fw=off,outer_table=off,pve_firewall=off,vm_firewall=off",
        }, env)
        config = stop.load_config(env, "ai-node3")
        self.assertEqual(("relay-agent-vms", "relay-agent-vms-build"), config.pools)
        self.assertEqual((GRACE, 60, True, False), (config.grace_s, config.stop_timeout_s,
                                                  config.overrule_shutdown, config.dry_run))
        self.assertEqual(("ai-node3", "/usr/bin/pvesh", "/usr/sbin/qm"), (config.node, config.pvesh, config.qm))
        # Every setting the unit passes is one the script reads, and none carries a credential.
        source = SCRIPT.read_text(encoding="utf-8")
        for name in env:
            self.assertIn('"%s"' % name[len("RELAY_VM_DEADLINE_STOP_"):], source, name)

    def test_dry_run_and_the_switches_reach_the_unit(self):
        env = self.unit_environment(relay_agent_vm_deadline_stop_dry_run=True,
                                    relay_agent_vm_deadline_stop_overrule_shutdown=False,
                                    relay_agent_vm_deadline_stop_grace_s=0)
        self.assertEqual(("1", "0", "0"), (env["RELAY_VM_DEADLINE_STOP_DRY_RUN"],
                                           env["RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN"],
                                           env["RELAY_VM_DEADLINE_STOP_GRACE_S"]))
        self.assertTrue(stop.load_config(env, "ai-node3").dry_run)

    def test_a_false_in_quotes_does_not_switch_anything_on(self):
        """In quotes it is a string, and Jinja takes every string that is not empty for true: the timer would only report."""
        names = ["relay_agent_vm_deadline_stop_" + name for name in ("overrule_shutdown", "dry_run", "ip_deny")]
        quoted = dict.fromkeys(names, "false")
        env = self.unit_environment(**quoted)
        self.assertEqual(("0", "0"), (env["RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN"], env["RELAY_VM_DEADLINE_STOP_DRY_RUN"]))
        self.assertNotIn("IPAddressDeny=", self.render("relay-agent-vm-deadline-stop.service.j2", **quoted))
        # And the settings check does not take it.
        (that,) = [task["ansible.builtin.assert"]["that"] for task in yaml.safe_load(self.tasks)
                   if task["name"] == "Check the deadline-stop settings"]
        for name in names:
            asked = [self.env.compile_expression(line) for line in that if name in line]
            for value, taken in ((True, True), (False, True), ("false", False), ("true", False)):
                with self.subTest(name=name, value=value):
                    self.assertEqual(taken, all(line(**{name: value}) for line in asked))

    def test_the_unit(self):
        text = self.render("relay-agent-vm-deadline-stop.service.j2")
        self.assertIn("Type=oneshot\n", text)
        self.assertIn("ExecStart=/usr/local/sbin/relay-agent-vm-deadline-stop\n", text)
        self.assertIn("After=pve-cluster.service\n", text)
        self.assertRegex(text, r"(?m)^TimeoutStartSec=")
        # Nothing ties it to the cluster, the agent or the network, and nothing can pull it down with them.
        for word in ("Requires=", "BindsTo=", "PartOf=", "network-online", "EnvironmentFile", "LoadCredential",
                     "ProtectSystem=", "PrivateNetwork="):
            self.assertNotRegex(text, r"(?m)^%s" % re.escape(word), word)
        self.assertNotRegex(text, r"(?m)^IPAddressDeny=")
        denied = self.render("relay-agent-vm-deadline-stop.service.j2", relay_agent_vm_deadline_stop_ip_deny=True)
        self.assertRegex(denied, r"(?m)^IPAddressDeny=any$")

    def test_the_timer(self):
        text = self.render("relay-agent-vm-deadline-stop.timer.j2")
        self.assertIn("OnUnitActiveSec=60s\n", text)
        self.assertIn("OnBootSec=", text)
        self.assertIn("WantedBy=timers.target\n", text)
        self.assertNotIn("Persistent=", text)

    def test_the_tasks_install_and_remove_the_same_things(self):
        tasks = yaml.safe_load(self.tasks)
        self.assertTrue(all("relay_agent_vm_deadline_stop" in task["tags"] for task in tasks))
        for path in ("/usr/local/sbin/relay-agent-vm-deadline-stop",
                     "/etc/systemd/system/relay-agent-vm-deadline-stop.timer",
                     "/etc/systemd/system/relay-agent-vm-deadline-stop.service",
                     "/relay_agent_vm_deadline_stop.prom", "/relay_agent_vm_deadline_stop_enabled.prom"):
            self.assertGreaterEqual(self.tasks.count(path), 1, path)
        removed = [t for t in tasks if t["name"].startswith("Disabled")][0]["block"]
        removal = [t for t in removed if "ansible.builtin.file" in t][0]["loop"]
        self.assertEqual(7, len(removal))
        for path in ("/usr/local/lib/relay-agent-vm-deadline-stop", "/var/lib/relay-agent-vm-deadline-stop"):
            self.assertIn(path, removal)
        self.assertIn("{{ relay_agent_vm_deadline_stop_textfile_dir }}/" + stop.TEXTFILE_NAME, removal)
        # The role starts the timer, never the service: a converge does not stop a VM by itself.
        self.assertNotRegex(self.tasks, r"name: relay-agent-vm-deadline-stop\.service\n\s+(enabled|state): ")

    def test_every_variable_the_role_uses_has_a_default(self):
        used = set(re.findall(r"relay_agent_vm_deadline_stop_[a-z0-9_]+", self.tasks))
        for name in ("relay-agent-vm-deadline-stop.service.j2", "relay-agent-vm-deadline-stop.timer.j2"):
            used |= set(re.findall(r"relay_agent_vm_deadline_stop_[a-z0-9_]+",
                                   (ROLE / "templates" / name).read_text(encoding="utf-8")))
        registered = set(re.findall(r"register: (relay_agent_vm_deadline_stop_[a-z_]+)", self.tasks))
        # Facts the role sets itself: the two pinned hashes are read from the files S20e and S21b commit.
        local = {"relay_agent_vm_deadline_stop_timer_changed", "relay_agent_vm_deadline_stop_guard_outer_sha256",
                 "relay_agent_vm_deadline_stop_guard_egress_sha256"}
        # The guard's four switches are read by the default that joins them.
        for line in (ROLE / "defaults/main.yml").read_text(encoding="utf-8").splitlines():
            if not line.startswith("#"):
                used |= set(re.findall(r"relay_agent_vm_deadline_stop_[a-z0-9_]+", line.partition(":")[2]))
        self.assertEqual(set(self.defaults), used - registered - local - {"relay_agent_vm_deadline_stop_identity"})

    def test_site_yml_and_the_justfile_do_not_apply_the_role(self):
        # The host tier (ansible/relay-agent-host.yml, run by each host on itself from a signed tag) is the
        # only place that applies this role. A workstation play or a just recipe would be a second way in,
        # with no signature and no notice (docs/runbooks/relay-agent-automation.md).
        site = (ROOT / "ansible/site.yml").read_text(encoding="utf-8")
        for play in yaml.safe_load(site):
            for role in play.get("roles") or []:
                name = role["role"] if isinstance(role, dict) else role
                self.assertNotEqual("relay_agent_vm_deadline_stop", name)
        for line in site.splitlines():
            if not line.lstrip().startswith("#"):
                self.assertNotIn("relay_agent_vm_deadline_stop", line)
        self.assertNotIn("just relay-agent-vm-deadline-stop", site)
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertNotRegex(justfile, r"(?m)^relay-agent-vm-deadline-stop\b")
        self.assertNotIn("--tags relay_agent_vm_deadline_stop", justfile)
        host_play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn("name: relay_agent_vm_deadline_stop\n", host_play)

    def test_the_runbook_and_the_role_name_the_host_tier_as_the_way_in(self):
        runbook = RUNBOOK.read_text(encoding="utf-8")
        role = "\n".join(p.read_text(encoding="utf-8") for p in sorted(ROLE.rglob("*"))
                         if p.suffix in (".yml", ".j2", ".py"))
        for text in (runbook, role):
            self.assertIn("ansible/relay-agent-host.yml", text)
            self.assertNotIn("site.yml", text)
            self.assertIsNone(re.search(r"\bjust relay-agent|ansible-playbook", text))
        # The play sets the role's switch as a fact, so only the host tier's variable works in host_vars: every
        # setting the page shows is that one, and every host has its line.
        self.assertIsNone(re.search(r"(?m)^\s*relay_agent_vm_deadline_stop_enabled:", runbook))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*relay_agent_host_deadline_stop_enabled: ", runbook)))
        play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn('relay_agent_vm_deadline_stop_enabled: "{{ relay_agent_host_want.deadline_stop }}"', play)
        for node in ("ai-node1", "ai-node2", "ai-node3"):
            host_vars = yaml.safe_load((ROOT / f"ansible/host_vars/{node}.yml").read_text(encoding="utf-8"))
            self.assertIn("relay_agent_host_deadline_stop_enabled", host_vars, node)
            self.assertNotIn("relay_agent_vm_deadline_stop_enabled", host_vars, node)

    def test_the_network_brings_the_timer_and_the_watch_over_its_table(self):
        """One line of host_vars switches the outer table on, and nobody can leave the timer or the guard out."""
        play = yaml.safe_load((ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8"))[0]
        check = next(t for t in play["pre_tasks"] if t["name"] == "Check what this host wants")["ansible.builtin.assert"]["that"]
        rule = [line for line in check if "deadline_stop" in line]
        self.assertEqual(1, len(rule))
        for node in ("ai-node1", "ai-node2", "ai-node3"):
            text = yaml.safe_load((ROOT / f"ansible/host_vars/{node}.yml").read_text(encoding="utf-8"))["relay_agent_host_deadline_stop_enabled"]
            for state, on in (("off", False), ("present", True), ("absent", False)):
                said = self.env.from_string(text).render(relay_agent_host_outer_filter_state=state)
                self.assertEqual(str(on), said, (node, state))
                want = {"outer_filter": state, "deadline_stop": on}
                self.assertTrue(self.env.compile_expression(rule[0])(relay_agent_host_want=want))
                # Switched off beside a table that is there: refused.
                want["deadline_stop"] = False
                self.assertEqual(state != "present", self.env.compile_expression(rule[0])(relay_agent_host_want=want))
        for state, mode in (("off", "off"), ("staged", "off"), ("present", "armed"), ("absent", "off")):
            guard_of = role_defaults(relay_agent_outer_filter_state=state)
            self.assertEqual({"pve_firewall": "off", "vm_firewall": "off", "outer_table": mode, "cluster_fw": "off"}, guard_of[GUARD])
            self.assertIs(mode != "off", guard_of[GUARD + "_on"])

    def test_the_runbook_asks_nobody_to_type_a_command_on_a_host(self):
        # The proof is the R1 gate's; what a person used to break and restore by hand is gone.
        runbook = RUNBOOK.read_text(encoding="utf-8")
        for block in re.findall(r"(?ms)^\s*```(\w*)\n(.*?)^\s*```", runbook):
            self.assertIn(block[0], ("yaml", ""), block[1])
        for typed in ("qm create", "qm start", "qm destroy", "node-ssh.py", "systemctl stop", "journalctl -f"):
            self.assertNotIn(typed, runbook)
        self.assertIn("deadline_stop", (ROOT / "kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py").read_text(encoding="utf-8"))

    def test_the_alerts_of_the_deadline_stop_read_what_it_writes(self):
        groups = {g["name"]: g["rules"] for g in yaml.safe_load(GUARD_RULES.read_text(encoding="utf-8"))["spec"]["groups"]}
        rules = groups["relay-agent-vm-deadline-stop"]
        self.assertEqual(["RelayAgentVmDeadlineStopNotRunning", "RelayAgentVmDeadlineStopFailing"], [r["alert"] for r in rules])
        written = SCRIPT.read_text(encoding="utf-8") + (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        for rule in rules:
            for name in re.findall(r"relay_agent_vm_deadline_stop_([a-z_]+)", rule["expr"]):
                self.assertIn(name, written)

    def test_the_runbook_names_what_the_role_installs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("relay-agent-vm-deadline-stop.timer", "relay_agent_vm_deadline_stop_enabled",
                     "relay_agent_vm_deadline_stop_dry_run", "relay_agent_vm_deadline_stop_ip_deny",
                     "results/s35-host-stop.md", "O16", "What is not proved"):
            self.assertIn(word, text, word)


def switches(mode="off", **conditions):
    """The unit's guard setting: every condition in `mode`, but for the ones named."""
    return ",".join("%s=%s" % (name, conditions.get(name, mode)) for name in stop.CONDITIONS)


def guard(host, now, mode="armed", **env):
    """One run with every condition of the guard in `mode`, or with the setting given. The production pool only."""
    settings = {
        "RELAY_VM_DEADLINE_STOP_GUARD": switches(mode) if mode in stop.GUARD_MODES else mode,
        "RELAY_VM_DEADLINE_STOP_GUARD_POOLS": POOL,
        "RELAY_VM_DEADLINE_STOP_GUARD_OUTER_SHA256": OUTER_SHA,
        "RELAY_VM_DEADLINE_STOP_GUARD_EGRESS_SHA256": EGRESS_SHA,
        "RELAY_VM_DEADLINE_STOP_GUARD_STATE_DIR": host.state_dir,
    }
    settings.update(env)
    return host.run(now=now, **settings)


class GuardCase(unittest.TestCase):
    """A host with one healthy agent VM far from its deadline, one in the test pool, and a state directory."""

    T0 = DEADLINE - 7200      # two hours before any deadline: nothing here is stopped for its deadline
    FAR = marker(deadline="2027-01-11T12:00:00Z")

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.host = Host()
        # The script wants a plain absolute path; a workstation path is given without its drive letter.
        self.host.state_dir = Path(self._directory.name).as_posix()[len(Path(self._directory.name).drive):]
        self.host.vm(9001, description=self.FAR, net0=NIC)
        self.host.vm(9101, description=self.FAR, net0=NIC, pool=TEST_POOL)

    def state(self):
        return json.loads((Path(self._directory.name) / "guard-state.json").read_text(encoding="utf-8"))

    def two_readings(self, mode="armed", gap=60, **env):
        first = guard(self.host, self.T0, mode, **env)
        stops_after_first = list(self.host.stopped_vmids())
        second = guard(self.host, self.T0 + gap, mode, **env)
        return first, stops_after_first, second


class GuardReadings(GuardCase):
    def test_every_layer_on_is_a_clean_reading_and_nothing_is_stopped(self):
        self.assertEqual(0, guard(self.host, self.T0))
        self.assertEqual(0, guard(self.host, self.T0 + 60))
        self.assertEqual([], self.host.stops())
        self.assertEqual({}, self.state()["bad"])
        self.assertEqual("", self.host.log_text("crit") + self.host.log_text("warning"))
        self.assertIn("guard pve_firewall=armed,vm_firewall=armed,outer_table=armed,cluster_fw=armed on ai-node3: 1 running VM(s) in pool(s) relay-agent-vms, 0 bad condition(s), "
                      "tripped no", self.host.log_text("info"))

    def test_the_guard_runs_three_read_only_commands_and_no_other_new_one(self):
        guard(self.host, self.T0)
        tools = {call[0] for call in self.host.calls}
        self.assertEqual({"/usr/bin/pvesh", "/usr/sbin/pve-firewall", "/usr/local/sbin/relay-agent-outer-filter",
                          "/usr/bin/python3"}, tools)
        # The VM-level options are read for the guard pool's VM only.
        self.assertIn(["/usr/bin/pvesh", "get", "/nodes/ai-node3/qemu/9001/firewall/options",
                       "--output-format", "json"], self.host.calls)
        self.assertFalse([call for call in self.host.calls if "9101/firewall/options" in " ".join(call)])

    def test_a_condition_that_is_off_is_not_read(self):
        """The first version: the outer table armed, and the three that the disabled Proxmox firewall makes bad left out."""
        self.host.firewall_status = (0, "Status: disabled/running\n")
        self.host.cluster_fw_hash = (1, "", "no such group\n")
        self.host.config[9001]["net0"] = "virtio=AA,bridge=agent3"
        only = switches(outer_table="armed")
        # The other two pins are not there yet, and are not asked for.
        for after in (0, 60, 120):
            self.assertEqual(0, guard(self.host, self.T0 + after, only, RELAY_VM_DEADLINE_STOP_GUARD_EGRESS_SHA256=""))
        self.assertEqual([], self.host.stops())
        self.assertEqual({}, self.state()["bad"])
        self.assertEqual({"/usr/bin/pvesh", "/usr/local/sbin/relay-agent-outer-filter"}, {call[0] for call in self.host.calls})
        self.assertFalse([call for call in self.host.calls if "/firewall/options" in " ".join(call)])
        self.host.outer = (1, "FAIL: table inet relay_agent_outer is not loaded\n")
        guard(self.host, self.T0 + 180, only)
        self.assertEqual([], self.host.stops())
        guard(self.host, self.T0 + 240, only)
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_with_the_guard_off_nothing_of_it_runs(self):
        self.host.firewall_status = (0, "Status: disabled/running\n")
        self.assertEqual(0, self.host.run(now=self.T0))
        self.assertEqual({"/usr/bin/pvesh"}, {call[0] for call in self.host.calls})
        self.assertFalse(list(Path(self._directory.name).iterdir()))

    def test_firewall_status_forms(self):
        for text in ("Status: enabled/running\n", "Status: enabled/running (pending changes)\n"):
            self.assertIsNone(stop.firewall_reading(0, text), text)
        for code, text in ((0, "Status: disabled/running\n"), (0, "Status: enabled/stopped\n"),
                           (0, "Status: stopped\n"), (0, ""), (0, "Status: enabled/running\nStatus: stopped\n"),
                           (0, "Status: enabled/running and more\n"), (1, "Status: enabled/running\n"),
                           (124, "")):
            self.assertIsNotNone(stop.firewall_reading(code, text), (code, text))

    def test_nic_flag_forms(self):
        self.assertEqual([], stop.nics_without_firewall({"net0": NIC, "net1": "virtio=AA,firewall=1,bridge=b"}))
        self.assertEqual(["net0"], stop.nics_without_firewall({"net0": "virtio=AA,bridge=agent3"}))
        self.assertEqual(["net0"], stop.nics_without_firewall({"net0": "virtio=AA,bridge=agent3,firewall=0"}))
        self.assertEqual(["net0"], stop.nics_without_firewall({"net0": "virtio=AA,bridge=agent3,firewall=10"}))
        self.assertEqual(["net1", "net10"], stop.nics_without_firewall(
            {"net0": NIC, "net1": "virtio=AA,bridge=vmbr0", "net10": 7, "network": "x", "net32": "x"}))

    def test_vm_level_enable_forms(self):
        for options in ({"enable": 1}, {"enable": "1"}, {"enable": 1, "policy_in": "DROP"}):
            self.assertTrue(stop.vm_firewall_enabled(options), options)
        for options in ({}, {"enable": 0}, {"enable": "0"}, {"enable": None}, {"enable": 2}, None, [], "1"):
            self.assertFalse(stop.vm_firewall_enabled(options), options)

    def bad_after_one_reading(self):
        (Path(self._directory.name) / "guard-state.json").unlink(missing_ok=True)
        guard(self.host, self.T0)
        return self.state()["bad"]

    def test_condition_1_the_firewall_is_not_enabled_and_running(self):
        self.host.firewall_status = (0, "Status: disabled/running\n")
        self.assertEqual(["pve_firewall"], list(self.bad_after_one_reading()))

    def test_condition_1_a_status_that_cannot_be_read_is_bad(self):
        self.host.firewall_status = (124, "")
        self.assertEqual(["pve_firewall"], list(self.bad_after_one_reading()))

    def test_condition_2_a_nic_without_the_flag(self):
        self.host.config[9001]["net0"] = "virtio=BC:24:11:00:00:01,bridge=agent3"
        bad = self.bad_after_one_reading()
        self.assertEqual(["vm_firewall"], list(bad))
        self.assertIn("vmid 9001 (pool relay-agent-vms): net0 without firewall=1", bad["vm_firewall"])

    def test_condition_2_the_vm_level_firewall_is_off_or_unreadable(self):
        self.host.vm_firewall[9001] = {"enable": 0}
        self.assertIn("the VM-level firewall is not enabled", self.bad_after_one_reading()["vm_firewall"])
        self.host.vm_firewall[9001] = {"enable": 1}
        self.host.broken.add("/nodes/ai-node3/qemu/9001/firewall/options")
        self.assertIn("could not be read", self.bad_after_one_reading()["vm_firewall"])

    def test_condition_2_an_unreadable_configuration_or_pool_is_bad(self):
        self.host.broken.add("/nodes/ai-node3/qemu/9001/config")
        self.assertIn("the configuration could not be read", self.bad_after_one_reading()["vm_firewall"])
        self.host.broken = {"/pools", "/pools/" + POOL}
        self.host.new_pool_form = self.host.old_pool_form = False
        self.assertIn("pool relay-agent-vms: the member list could not be read",
                      self.bad_after_one_reading()["vm_firewall"])

    def test_condition_2_is_about_running_vms_with_a_nic_in_the_guard_pools(self):
        # A stopped VM, a VM with no NIC (the S26 test VMs), a template and the test pool's VM are not findings.
        self.host.vm(9002, description=self.FAR, status="stopped", net0="virtio=AA,bridge=vmbr0")
        self.host.vm(9003, description=self.FAR)
        self.host.vm(9004, description=None, template=1, net0="virtio=AA,bridge=vmbr0")
        self.host.config[9101]["net0"] = "virtio=AA,bridge=vmbr0"
        self.host.vm_firewall[9101] = {"enable": 0}
        self.assertEqual({}, self.bad_after_one_reading())

    def test_condition_3_the_outer_table_fails_its_check_or_cannot_be_read(self):
        self.host.outer = (1, "PASS: the unit is enabled\nFAIL: the loaded table differs from the file\n")
        bad = self.bad_after_one_reading()
        self.assertEqual(["outer_table"], list(bad))
        self.assertIn("FAIL: the loaded table differs from the file", bad["outer_table"])
        self.assertNotIn("PASS", bad["outer_table"])
        for code in (2, 124, 127):
            self.host.outer = (code, "")
            self.assertEqual(["outer_table"], list(self.bad_after_one_reading()), code)

    def test_condition_4_the_group_hash_differs_or_cannot_be_computed(self):
        self.host.cluster_fw_hash = (0, "0" * 64 + "\n", "")
        bad = self.bad_after_one_reading()
        self.assertEqual(["cluster_fw"], list(bad))
        self.assertIn("pinned " + EGRESS_SHA, bad["cluster_fw"])
        for answer in ((1, "", "no [group relay-agent-egress] section"), (0, "not a hash\n", ""), (0, "", ""),
                       (0, EGRESS_SHA.upper() + "\n", ""), (124, "", "timed out")):
            self.host.cluster_fw_hash = answer
            self.assertEqual(["cluster_fw"], list(self.bad_after_one_reading()), answer)

    def test_a_bad_reading_is_not_a_failed_run(self):
        self.host.firewall_status = (0, "Status: disabled/running\n")
        self.assertEqual(0, guard(self.host, self.T0))
        self.assertEqual("", self.host.log_text("err"))

    def test_nothing_from_a_command_reaches_the_journal_raw(self):
        self.host.firewall_status = (0, "Status: \x1b[31mevil\x1b[0m\nline two " + "x" * 2000)
        guard(self.host, self.T0)
        text = self.host.log_text("warning")
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\n", text.split("guard: bad reading", 1)[1])
        self.assertLess(len(text), 1000)
        # And what `qm` says when a stop fails.
        self.host.vm(9002)
        self.host.qm_rc[9002] = 1
        self.host.qm_err[9002] = "\x1b[31mevil\x1b[0m\nline two " + "x" * 2000
        self.assertEqual(1, self.host.run())
        (said,) = [text for _level, text in self.host.logs if "failed (1): " in text]
        self.assertIn("failed (1): ?[31mevil?[0m line two xxx", said)
        self.assertRegex(said, r"\A[ -~]{1,500}\Z")


class GuardVerdict(unittest.TestCase):
    """The decision alone: two readings, a minimum gap and a maximum gap."""

    BAD = {"pve_firewall": "x"}

    def verdict(self, previous_bad, bad_now, age, low=20, high=300, ended=0, idle=None):
        """The last run read at 1000 and ended `ended` seconds later. This one reads `age` seconds after that reading, and
        began `idle` seconds after the end; without it, it began when it read."""
        previous = None if previous_bad is None else stop.Reading(at=1000.0, bad=previous_bad, ended=1000.0 + ended)
        began = 1000.0 + (age if idle is None else ended + idle)
        return stop.guard_verdict(previous, bad_now, began, 1000.0 + age, low, high)

    def test_nothing_bad_is_clean_whatever_came_before(self):
        for previous in (None, {}, self.BAD):
            self.assertEqual(("clean", ()), self.verdict(previous, {}, 60))

    def test_one_bad_reading_stops_nothing(self):
        self.assertEqual(("first", ()), self.verdict(None, self.BAD, 60))
        self.assertEqual(("single", ()), self.verdict({}, self.BAD, 60))

    def test_the_same_condition_bad_twice_is_a_trip(self):
        self.assertEqual(("trip", ("pve_firewall",)), self.verdict(self.BAD, self.BAD, 60))
        self.assertEqual(("trip", ("pve_firewall", "cluster_fw")), self.verdict(
            {"cluster_fw": "a", "pve_firewall": "b"}, {"pve_firewall": "c", "cluster_fw": "d", "vm_firewall": "e"},
            60))

    def test_two_different_conditions_are_not_two_consecutive_readings_of_one(self):
        self.assertEqual(("single", ()), self.verdict({"outer_table": "x"}, self.BAD, 60))

    def test_the_gap_bounds(self):
        self.assertEqual("too_close", self.verdict(self.BAD, self.BAD, 19)[0])
        self.assertEqual("trip", self.verdict(self.BAD, self.BAD, 20)[0])
        self.assertEqual("trip", self.verdict(self.BAD, self.BAD, 300)[0])
        self.assertEqual("stale", self.verdict(self.BAD, self.BAD, 301)[0])
        self.assertEqual("first", self.verdict(self.BAD, self.BAD, -5)[0])     # the clock went back

    def test_a_long_run_is_no_gap_between_two_readings(self):
        """Stops that hang take minutes. The time that makes two readings `not consecutive` is the time nobody looked."""
        self.assertEqual("trip", self.verdict(self.BAD, self.BAD, 361, ended=360, idle=1)[0])     # the last run stopped VMs
        self.assertEqual("trip", self.verdict(self.BAD, self.BAD, 420, ended=1, idle=59)[0])      # this one did, first
        self.assertEqual("trip", self.verdict(self.BAD, self.BAD, 660, ended=360, idle=300)[0])
        self.assertEqual("stale", self.verdict(self.BAD, self.BAD, 661, ended=360, idle=301)[0])
        self.assertEqual("first", self.verdict(self.BAD, self.BAD, 30, ended=60, idle=-31)[0])    # the clock went back
        # The minimum gap stays the time between the two readings themselves.
        self.assertEqual("too_close", self.verdict(self.BAD, self.BAD, 19, ended=1, idle=17)[0])

    def test_the_state_round_trips_and_a_damaged_one_is_refused(self):
        reading = stop.Reading(at=1234.5, bad={"outer_table": "the table is missing"}, ended=1300.0)
        self.assertEqual((reading, 99.0), stop.decode_state(stop.encode_state(reading, 99.0)))
        # A state of the version before this one has no end: the time of the reading.
        self.assertEqual(7.0, stop.decode_state('{"v":1,"at":7,"bad":{}}')[0].ended)
        for text in ("", "[]", "{}", '{"v":2,"at":1,"bad":{}}', '{"v":true,"at":1,"bad":{}}',
                     '{"v":1,"at":1,"bad":{},"ended":"x"}',
                     '{"v":1,"at":"1","bad":{}}', '{"v":1,"at":1,"bad":[]}', '{"v":1,"at":-1,"bad":{}}',
                     '{"v":1,"at":1,"bad":{},"last_trip":"x"}', '{"v":1,"at":true,"bad":{}}'):
            with self.assertRaises(ValueError, msg=text):
                stop.decode_state(text)
        # A condition this version does not know is dropped, not acted on.
        kept, _trip = stop.decode_state('{"v":1,"at":1,"bad":{"other":"x","cluster_fw":"y"}}')
        self.assertEqual({"cluster_fw": "y"}, kept.bad)


class GuardDecision(GuardCase):
    def off(self):
        self.host.firewall_status = (0, "Status: disabled/running\n")

    def test_one_bad_reading_stops_nothing(self):
        """The plan's named case: a `pve-firewall` restart in an unattended upgrade is one bad reading."""
        self.off()
        self.assertEqual(0, guard(self.host, self.T0))
        self.assertEqual([], self.host.stops())
        self.assertEqual("", self.host.log_text("crit"))
        self.assertIn("guard: bad reading, nothing stopped (no earlier reading", self.host.log_text("warning"))
        # The firewall is back on the next run: still nothing, and the bad reading is forgotten.
        self.host.firewall_status = (0, "Status: enabled/running\n")
        self.assertEqual(0, guard(self.host, self.T0 + 60))
        self.assertEqual([], self.host.stops())
        self.assertIn("guard: every reading is good again (the last one had pve_firewall bad)",
                      self.host.log_text("info"))
        # And off once more a minute later is again a first bad reading.
        self.off()
        self.assertEqual(0, guard(self.host, self.T0 + 120))
        self.assertEqual([], self.host.stops())
        self.assertEqual("", self.host.log_text("crit"))
        self.assertEqual("running", self.host.status[9001])

    def trips(self, break_it):
        break_it()
        first, stops_after_first, second = self.two_readings()
        self.assertEqual((0, [], 0), (first, stops_after_first, second))
        self.assertEqual([9001], self.host.stopped_vmids())
        self.assertEqual("stopped", self.host.status[9001])
        self.assertEqual("running", self.host.status[9101])       # the test pool is not a guard pool
        self.assertEqual(1, len([1 for level, _ in self.host.logs if level == "crit"]))
        self.assertIn("vmid 9001 (pool relay-agent-vms): stopped by the host guard", self.host.log_text("warning"))
        return self.host.log_text("crit")

    def test_trip_1_the_firewall_off_on_two_consecutive_readings(self):
        line = self.trips(self.off)
        self.assertIn("GUARD TRIPPED on ai-node3: pve_firewall bad on two consecutive readings (60 s apart); "
                      "stopping the 1 running VM(s) found in pool(s) relay-agent-vms. ", line)
        self.assertIn("guard: each of the 1 VM(s) found running in pool(s) relay-agent-vms is stopped", self.host.log_text("warning"))
        self.assertIn("`pve-firewall status` reads 'Status: disabled/running'", line)

    def test_trip_2_a_nic_without_the_flag(self):
        line = self.trips(lambda: self.host.config[9001].update(net0="virtio=AA,bridge=agent3"))
        self.assertIn("vm_firewall bad on two consecutive readings", line)

    def test_trip_2_the_vm_level_firewall_off(self):
        line = self.trips(lambda: self.host.vm_firewall.update({9001: {"enable": 0}}))
        self.assertIn("vm_firewall bad on two consecutive readings", line)

    def test_trip_3_the_outer_table_missing_or_changed(self):
        def break_it():
            self.host.outer = (1, "FAIL: table inet relay_agent_outer is not loaded\n")
        line = self.trips(break_it)
        self.assertIn("outer_table bad on two consecutive readings", line)
        self.assertIn("FAIL: table inet relay_agent_outer is not loaded", line)

    def test_trip_4_the_group_hash_differs(self):
        def break_it():
            self.host.cluster_fw_hash = (0, "0" * 64 + "\n", "")
        line = self.trips(break_it)
        self.assertIn("cluster_fw bad on two consecutive readings", line)

    def test_a_trip_stops_every_running_vm_of_the_guard_pools_whatever_its_marker(self):
        self.host.vm(9002, description=None, net0=NIC)                       # no marker
        self.host.vm(9003, description=self.FAR, status="paused", net0=NIC)
        self.host.vm(9004, description=self.FAR, status="stopped", net0=NIC)
        self.host.vm(9005, description=None, template=1)
        self.host.vm(9006, description=self.FAR, node="ai-node1", net0=NIC)
        self.host.vm(205, description=self.FAR, kind="lxc")
        self.off()
        self.two_readings()
        self.assertEqual([9001, 9002, 9003], self.host.stopped_vmids())
        self.assertEqual("running", self.host.status[9101])
        self.assertEqual("running", self.host.status[9006])

    OUTER = switches(outer_table="armed")   # the first version: the outer table is the only layer

    def outer_gone(self):
        self.host.outer = (1, "FAIL: table inet relay_agent_outer is not loaded\n")

    def test_a_trip_stops_a_vm_whose_configuration_cannot_be_read(self):
        """It runs with no filter in front of it like the others, and what is not known of it is no reason to leave it."""
        self.outer_gone()
        self.host.vm(9002, description=self.FAR, net0=NIC)
        self.host.vm(9003, description=self.FAR, status="stopped", net0=NIC)
        self.host.broken |= {"/nodes/ai-node3/qemu/9001/config", "/nodes/ai-node3/qemu/9003/config"}
        first, stops_after_first, second = self.two_readings(self.OUTER)
        self.assertEqual((1, [], 1), (first, stops_after_first, second))
        self.assertEqual([9001, 9002], self.host.stopped_vmids())
        self.assertIn("vmid 9001 (pool relay-agent-vms): the configuration could not be read", self.host.log_text("crit"))

    def test_a_trip_stops_a_vm_whose_check_ends_in_an_exception(self):
        self.outer_gone()

        def unexpected():
            raise RuntimeError("nobody expects this one")
        self.host.on["/nodes/ai-node3/qemu/9001/config"] = unexpected
        self.assertEqual((1, [], 1), self.two_readings(self.OUTER))
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_a_reading_that_ends_in_an_exception_is_a_bad_one(self):
        self.host.outer = None            # the fake host then raises a TypeError
        self.assertEqual((1, [], 1), self.two_readings(self.OUTER))
        self.assertEqual([9001], self.host.stopped_vmids())
        self.assertIn("guard: the reading of outer_table ended with TypeError", self.host.log_text("crit"))

    def test_a_trip_names_the_pool_whose_members_it_does_not_know(self):
        """A VM whose membership is not known is never stopped, and no line may say that all are."""
        self.outer_gone()
        self.host.new_pool_form = False
        self.host.broken.add("/pools/" + POOL)
        self.two_readings(self.OUTER, RELAY_VM_DEADLINE_STOP_GUARD_POOLS="%s,%s" % (POOL, TEST_POOL))
        self.assertEqual([9101], self.host.stopped_vmids())
        self.assertEqual("running", self.host.status[9001])
        self.assertFalse([call for call in self.host.calls if "/qemu/9001/" in " ".join(call)])
        critical = self.host.log_text("crit")
        self.assertIn("GUARD TRIPPED", critical)
        self.assertIn("NOT COMPLETE: the members of pool(s) relay-agent-vms could not be read", critical)
        self.assertNotRegex(self.host.log_text(), r"every running VM|each of the|all of")

    def test_the_deadlines_come_before_the_guards_readings(self):
        """The check of the outer table may take minutes on a loaded host, and no deadline waits for it."""
        self.host.vm(9002, net0=NIC)
        self.assertEqual(0, guard(self.host, DEADLINE + GRACE))
        order = [call[0] if call[0] != "/usr/bin/pvesh" else call[2] for call in self.host.calls]
        self.assertLess(order.index("/pools"), order.index("/usr/sbin/qm"))
        for reading in ("/usr/sbin/pve-firewall", "/usr/local/sbin/relay-agent-outer-filter", "/usr/bin/python3"):
            self.assertLess(order.index("/usr/sbin/qm"), order.index(reading))

    def test_stops_that_hang_do_not_make_the_next_reading_count_as_the_first(self):
        self.outer_gone()
        self.host.vm(9002, description=self.FAR, net0=NIC)
        self.host.qm_rc = {9001: 255, 9002: 255}
        for vmid in (9001, 9002):
            self.host.on["stop", vmid] = self.host.passes(180)
        self.assertEqual((0, [], 1), self.two_readings(self.OUTER))
        self.assertEqual([9001, 9002], self.host.stopped_vmids())
        guard(self.host, self.T0 + 60 + 360 + 1, self.OUTER)          # systemd starts the next run at once
        self.assertEqual([9001, 9002, 9001, 9002], self.host.stopped_vmids())

    def test_a_run_that_follows_at_once_on_a_hanging_deadline_stop_reads_too_soon_and_the_next_one_counts(self):
        """The reading waits behind the deadlines. systemd starts the next run when a long one ends, seconds after it."""
        self.outer_gone()
        self.host.vm(9002, net0=NIC)                                     # past its deadline
        self.host.qm_rc[9002] = 255
        self.host.on["stop", 9002] = self.host.passes(90)
        begin = DEADLINE + GRACE
        self.assertEqual(1, guard(self.host, begin, self.OUTER))
        self.assertEqual(begin + 90, self.state()["at"])
        self.host.qm_rc.clear()
        self.host.on.clear()
        self.assertEqual(0, guard(self.host, begin + 91, self.OUTER))    # stops 9002 for its deadline, and reads a second later
        self.assertEqual([9002, 9002], self.host.stopped_vmids())
        self.assertIn("under the minimum gap of 20 s; dropped, nothing stopped", self.host.log_text("warning"))
        self.assertEqual(0, guard(self.host, begin + 151, self.OUTER))
        self.assertEqual([9002, 9002, 9001], self.host.stopped_vmids())

    def test_the_trip_is_stored_before_the_first_stop_and_the_time_after_each(self):
        """The unit may be ended in the middle of the stops. The next run goes on, and the alert knows of the trip."""
        self.outer_gone()
        self.host.vm(9002, description=self.FAR, net0=NIC)
        held = []

        def first():
            held.append(self.state())
            self.host.time += 400

        def ended():
            raise SystemExit("the unit's time is over")
        self.host.on["stop", 9001], self.host.on["stop", 9002] = first, ended
        self.host.qm_rc[9001] = 255
        with self.assertRaises(SystemExit):
            self.two_readings(self.OUTER)
        # Such a run says neither that it is done nor what is left, and the page does not take silence for an answer.
        self.assertNotRegex(self.host.log_text(), r"NOT COMPLETE|each of the")
        page = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
        self.assertIn("`guard: each of the N VM(s) found running ... is stopped`. When the guard was armed and neither line is there", page)
        self.assertEqual((self.T0 + 60, self.T0 + 60, ["outer_table"]), (held[0]["at"], held[0]["last_trip"], list(held[0]["bad"])))
        self.host.on.clear()
        guard(self.host, self.T0 + 60 + 400 + 60, self.OUTER)
        self.assertEqual([9001, 9002, 9001, 9002], self.host.stopped_vmids())

    def test_a_run_that_is_cut_off_in_its_first_stop_was_at_work_until_after_its_readings(self):
        """The check of the outer table may take minutes. Until then the run was at work, so the next one is no late one."""
        self.outer_gone()
        guard(self.host, self.T0, self.OUTER)
        held = []

        def ended():
            held.append(self.state())
            self.host.time += 60
            raise SystemExit("the unit's time is over")
        self.host.on["outer"], self.host.on["stop", 9001] = self.host.passes(250), ended
        with self.assertRaises(SystemExit):
            guard(self.host, self.T0 + 60, self.OUTER)
        self.host.on.clear()
        guard(self.host, self.host.time, self.OUTER)                  # systemd starts the next run at once
        self.assertNotIn("too old to count", self.host.log_text("warning"))
        self.assertEqual([9001, 9001], self.host.stopped_vmids())
        # Two times: when the reading was taken, which the trip has too, and until when the run was at work.
        self.assertEqual((self.T0 + 60, self.T0 + 60, self.T0 + 60 + 250), (held[0]["at"], held[0]["last_trip"], held[0]["ended"]))

    def test_a_stop_that_ends_in_an_exception_does_not_keep_the_next_vm_running(self):
        self.outer_gone()
        self.host.vm(9002, description=self.FAR, net0=NIC)

        def unexpected():
            raise RuntimeError("nobody expects this one")
        self.host.on["stop", 9001] = unexpected
        self.assertEqual((0, [], 1), self.two_readings(self.OUTER))
        self.assertEqual("stopped", self.host.status[9002])
        self.assertIn("NOT COMPLETE: vmid 9001 not stopped", self.host.log_text("crit"))

    def test_an_unreadable_status_is_a_failed_read_and_the_vm_counts_as_running(self):
        self.host.broken.add("/nodes/ai-node3/qemu/9001/status/current")
        self.assertEqual(1, guard(self.host, self.T0, self.OUTER))
        self.assertIn("vmid 9001 (pool relay-agent-vms): the status could not be read; it counts as running",
                      self.host.log_text("err"))
        self.assertIn("1 running VM(s) in pool(s) relay-agent-vms", self.host.log_text("info"))
        self.assertEqual([], self.host.stops())

    def test_one_vm_with_a_bad_nic_stops_the_whole_pool(self):
        self.host.vm(9002, description=self.FAR, net0="virtio=AA,bridge=vmbr0")
        self.two_readings()
        self.assertEqual([9001, 9002], self.host.stopped_vmids())

    def test_it_goes_on_stopping_while_the_condition_holds_and_stops_when_it_clears(self):
        self.off()
        self.two_readings()
        self.host.status[9001] = "running"            # somebody, or the agent, started it again
        guard(self.host, self.T0 + 120)
        self.assertEqual([9001, 9001], self.host.stopped_vmids())
        self.host.firewall_status = (0, "Status: enabled/running\n")
        self.host.status[9001] = "running"
        guard(self.host, self.T0 + 180)
        self.assertEqual([9001, 9001], self.host.stopped_vmids())
        self.assertEqual("running", self.host.status[9001])

    def test_a_run_too_soon_after_the_last_is_not_a_second_reading(self):
        """A converge restarts the timer, or an operator starts the unit by hand, seconds after a run."""
        self.off()
        _first, _stops, second = self.two_readings(gap=5)
        self.assertEqual(0, second)
        self.assertEqual([], self.host.stops())
        self.assertIn("under the minimum gap of 20 s; dropped, nothing stopped", self.host.log_text("warning"))
        self.assertEqual(self.T0, self.state()["at"])                       # the dropped reading is not stored
        guard(self.host, self.T0 + 60)                                       # the real second reading
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_a_reading_from_before_a_long_gap_does_not_count(self):
        self.off()
        self.two_readings(gap=301)
        self.assertEqual([], self.host.stops())
        self.assertIn("the earlier reading is too old to count", self.host.log_text("warning"))
        guard(self.host, self.T0 + 361)
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_two_different_conditions_in_a_row_stop_nothing(self):
        self.off()
        guard(self.host, self.T0)
        self.host.firewall_status = (0, "Status: enabled/running\n")
        self.host.outer = (1, "FAIL: changed\n")
        guard(self.host, self.T0 + 60)
        self.assertEqual([], self.host.stops())
        guard(self.host, self.T0 + 120)
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_report_mode_and_dry_run_say_what_they_would_stop_and_stop_nothing(self):
        for mode, env, word in (("report", {}, "GUARD REPORT ONLY"),
                                ("armed", {"RELAY_VM_DEADLINE_STOP_DRY_RUN": "1"}, "DRY RUN")):
            self.setUp()
            self.off()
            self.two_readings(mode=mode, **env)
            self.assertEqual([], self.host.stops(), mode)
            # `journalctl -p crit` is what the alert and the runbook name: that line alone has to say that nothing was stopped.
            self.assertIn("(60 s apart); %s, it would stop the 1 running VM(s) found in pool(s) relay-agent-vms. " % word,
                          self.host.log_text("crit"))
            self.assertNotRegex(self.host.log_text("crit"), r"is stopped|stopping")
            self.assertEqual(1, len([1 for level, _ in self.host.logs if level == "crit"]))
            self.assertIn("%s, not stopping. vmid 9001 (pool relay-agent-vms)" % word,
                          self.host.log_text("warning"))
            self.assertEqual(self.T0 + 60, self.state()["last_trip"])     # so the critical alert fires all the same
        # Who comes from the alert reads the last of these sections; the mode in the metrics says "armed" in a dry run too.
        page = RUNBOOK.read_text(encoding="utf-8")
        for section, words in (("### The four switches and the three modes", "`DRY RUN, it would stop`"),
                               ("### Rollout", "`RelayAgentVmGuardTripped`"),
                               ("### When the guard tripped", "`DRY RUN, it would stop`")):
            self.assertIn(words, page.split(section + "\n")[1].split("\n### ")[0], section)

    def test_a_condition_that_only_reports_stops_nothing_beside_one_that_is_armed(self):
        mixed = switches(pve_firewall="report", outer_table="armed")
        self.off()
        for after in (0, 60):
            guard(self.host, self.T0 + after, mixed)
        self.assertEqual([], self.host.stops())
        self.assertIn("GUARD REPORT ONLY", self.host.log_text("warning"))
        self.host.outer = (2, "UNREADABLE: nft failed\n")
        for after in (120, 180):
            guard(self.host, self.T0 + after, mixed)
        self.assertEqual([9001], self.host.stopped_vmids())

    def test_the_guard_covers_the_build_pool_too_when_it_is_named(self):
        self.off()
        self.two_readings(RELAY_VM_DEADLINE_STOP_GUARD_POOLS="%s,%s" % (POOL, TEST_POOL))
        self.assertEqual([9001, 9101], self.host.stopped_vmids())

    def test_a_drill_on_the_test_pool_alone_leaves_production_running(self):
        self.host.config[9101]["net0"] = "virtio=AA,bridge=agent3"
        self.two_readings(RELAY_VM_DEADLINE_STOP_GUARD_POOLS=TEST_POOL)
        self.assertEqual([9101], self.host.stopped_vmids())
        self.assertEqual("running", self.host.status[9001])

    def test_the_only_mutation_is_still_qm_stop(self):
        self.off()
        self.two_readings()
        for call in self.host.calls:
            if call[0] == "/usr/bin/pvesh":
                self.assertEqual("get", call[1])
            elif call[0] == "/usr/sbin/qm":
                self.assertEqual("stop", call[1])
            else:
                self.assertIn(call[0], ("/usr/sbin/pve-firewall", "/usr/local/sbin/relay-agent-outer-filter",
                                        "/usr/bin/python3"))
                self.assertIn(call[1], ("status", "check", "-I"))

    def test_a_failed_guard_stop_fails_the_run_and_is_tried_again(self):
        self.off()
        self.host.qm_rc[9001] = 1
        _first, _stops, second = self.two_readings()
        self.assertEqual(1, second)
        self.assertIn("vmid 9001 (pool relay-agent-vms): the stop failed", self.host.log_text("err"))
        self.assertIn("NOT COMPLETE: vmid 9001 not stopped", self.host.log_text("crit"))
        self.assertNotIn("is stopped", self.host.log_text())
        self.host.qm_rc.clear()
        self.assertEqual(0, guard(self.host, self.T0 + 120))
        self.assertEqual("stopped", self.host.status[9001])

    def test_the_deadline_stop_still_works_beside_the_guard(self):
        self.host.vm(9002, net0=NIC)                                          # deadline 2027-01-10T12:00:00Z
        self.assertEqual(0, guard(self.host, DEADLINE + GRACE))
        self.assertEqual([9002], self.host.stopped_vmids())
        self.assertIn("stopped at the deadline by the host", self.host.log_text("warning"))
        self.assertEqual("", self.host.log_text("crit"))

    def test_a_state_that_cannot_be_read_is_a_first_reading_and_one_that_cannot_be_stored_fails_the_run(self):
        self.off()
        guard(self.host, self.T0)
        for number, damage in enumerate((b"not json", b"\xff\xfe", b"[" * 60000)):
            with self.subTest(damage=damage[:8]):
                (Path(self._directory.name) / "guard-state.json").write_bytes(damage)
                self.host.logs.clear()
                now = self.T0 + 60 + 120 * number
                self.assertEqual(0, guard(self.host, now))
                self.assertEqual([], self.host.stops())
                self.assertIn("the last reading is not readable", self.host.log_text("crit"))
                self.assertEqual(now, self.state()["at"])       # replaced: the next run has a reading to go by
        guard(self.host, now + 60)
        self.assertEqual([9001], self.host.stopped_vmids())
        blocked = Host()
        blocked.vm(9001, description=self.FAR, net0=NIC)
        blocked.state_dir = self.host.state_dir + "/guard-state.json/under-a-file"
        blocked.firewall_status = (0, "Status: disabled/running\n")
        self.assertEqual(1, guard(blocked, self.T0 + 120))
        self.assertIn("THE GUARD CANNOT TRIP", blocked.log_text("crit"))

    def test_bad_guard_settings_exit_2_and_run_nothing(self):
        for env in ({"RELAY_VM_DEADLINE_STOP_GUARD": "on"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD": "outer_table=armed"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD": switches(outer_table="on")},
                    {"RELAY_VM_DEADLINE_STOP_GUARD": switches("armed") + ",other=armed"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_POOLS": ""},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_POOLS": "another-pool"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_POOLS": "%s,%s" % (POOL, POOL)},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_OUTER_SHA256": ""},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_OUTER_SHA256": "E" * 64},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_EGRESS_SHA256": "f" * 63},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_MIN_GAP_S": "300", "RELAY_VM_DEADLINE_STOP_GUARD_MAX_GAP_S": "300"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_MAX_GAP_S": "3601"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_STATE_DIR": "relative"},
                    {"RELAY_VM_DEADLINE_STOP_GUARD_STATE_DIR": "/var/lib/../etc"},
                    {"RELAY_VM_DEADLINE_STOP_CLUSTER_FW": "/etc/pve/firewall/cluster.fw; rm"}):
            host = Host()
            host.state_dir = self.host.state_dir
            host.vm(9001)
            mode = env.pop("RELAY_VM_DEADLINE_STOP_GUARD", "armed")
            self.assertEqual(2, guard(host, DEADLINE + GRACE, mode, **env), env)
            self.assertEqual([], host.calls, env)

    def test_the_trip_is_in_the_metrics_the_alert_rules_read(self):
        self.off()
        self.two_readings()
        sweep_metrics = {}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).as_posix()[len(Path(directory).drive):]
            self.host.status[9001] = "running"
            guard(self.host, self.T0 + 120, RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR=target)
            text = (Path(directory) / "relay_agent_vm_deadline_stop.prom").read_text(encoding="utf-8")
            sweep_metrics = dict(line.split(" ") for line in text.splitlines() if not line.startswith("#"))
            # A good reading later: the trip gauge is 0 again, the time of the last trip stays.
            self.host.firewall_status = (0, "Status: enabled/running\n")
            guard(self.host, self.T0 + 180, RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR=target)
            text = (Path(directory) / "relay_agent_vm_deadline_stop.prom").read_text(encoding="utf-8")
            later = dict(line.split(" ") for line in text.splitlines() if not line.startswith("#"))
        prefix = "relay_agent_vm_deadline_stop_guard_"
        self.assertEqual(("2", "1", "1", "1", "0", str(self.T0 + 120)), tuple(
            sweep_metrics[prefix + name] for name in ('mode{condition="pve_firewall"}', "running_vms", "tripped", "stopped_vms",
                                                      "would_stop_vms", "last_trip_timestamp_seconds")))
        self.assertEqual("1", sweep_metrics[prefix + 'condition_bad{condition="pve_firewall"}'])
        self.assertEqual("0", sweep_metrics[prefix + 'condition_bad{condition="outer_table"}'])
        self.assertEqual(("0", str(self.T0 + 120), "0"), (
            later[prefix + "tripped"], later[prefix + "last_trip_timestamp_seconds"],
            later[prefix + 'condition_bad{condition="pve_firewall"}']))
        # Every series the alert rules name is one the script writes.
        rules = yaml.safe_load(GUARD_RULES.read_text(encoding="utf-8"))["spec"]["groups"][0]["rules"]
        self.assertEqual(["RelayAgentVmGuardTripped", "RelayAgentVmGuardConditionBad"],
                         [rule["alert"] for rule in rules])
        self.assertEqual(["critical", "warning"], [rule["labels"]["severity"] for rule in rules])
        for rule in rules:
            named = set(re.findall(r"relay_agent_vm_deadline_stop_[a-z_]+", rule["expr"]))
            self.assertTrue(named)
            for name in named:
                self.assertTrue(any(key.split("{")[0] == name for key in sweep_metrics), name)
        self.assertNotIn("for", rules[0])              # a trip alerts at once
        kustomization = yaml.safe_load((MONITORING / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn(GUARD_RULES.name, kustomization["resources"])
        self.assertNotIn("relay-agent-vm-guard-rules.test.yaml", kustomization["resources"])


class GuardRole(unittest.TestCase):
    """The role's side of the guard: a switch for each condition, every pool of the agent network, the pins read from the
    files."""

    setUp, render, unit_environment = Role.setUp, Role.render, Role.unit_environment

    PINS = {"relay_agent_vm_deadline_stop_guard_outer_sha256": OUTER_SHA,
            "relay_agent_vm_deadline_stop_guard_egress_sha256": EGRESS_SHA}

    @staticmethod
    def on(**modes):
        """What the role joins from the four switches."""
        joined = {name: modes.get(name, "off") for name in stop.CONDITIONS}
        return {GUARD: joined, GUARD + "_on": set(joined.values()) != {"off"}}

    def test_without_the_outer_table_the_guard_is_off(self):
        self.assertEqual(dict.fromkeys(stop.CONDITIONS, "off"), self.defaults[GUARD])
        self.assertEqual({"RELAY_VM_DEADLINE_STOP_GUARD"},
                         {name for name in self.unit_environment() if "GUARD" in name})
        self.assertEqual({}, stop.load_config(self.unit_environment(), "ai-node3").guard)

    def test_the_first_versions_unit_needs_no_hash_that_is_not_there_yet(self):
        env = self.unit_environment(**self.on(outer_table="armed"), **{GUARD + "_outer_sha256": OUTER_SHA})
        self.assertNotIn("RELAY_VM_DEADLINE_STOP_GUARD_EGRESS_SHA256", env)
        self.assertEqual({"outer_table": "armed"}, stop.load_config(env, "ai-node3").guard)
        outer = ROOT / "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.sha256"
        self.assertRegex(outer.read_text(encoding="utf-8"), r"\A[0-9a-f]{64}\b")

    def test_the_gaps_fit_the_timer(self):
        interval = self.defaults["relay_agent_vm_deadline_stop_interval_s"]
        low = self.defaults["relay_agent_vm_deadline_stop_guard_min_gap_s"]
        high = self.defaults["relay_agent_vm_deadline_stop_guard_max_gap_s"]
        self.assertLess(low, interval)
        self.assertGreaterEqual(high, 2 * interval)
        self.assertEqual((stop.Config._field_defaults["guard_min_gap_s"],
                          stop.Config._field_defaults["guard_max_gap_s"]), (low, high))

    def test_an_armed_unit_passes_settings_the_script_accepts(self):
        for mode in ("report", "armed"):
            env = self.unit_environment(**self.on(**dict.fromkeys(stop.CONDITIONS, mode)), **self.PINS)
            self.assertEqual({
                "RELAY_VM_DEADLINE_STOP_GUARD": ",".join("%s=%s" % (name, mode) for name in sorted(stop.CONDITIONS)),
                "RELAY_VM_DEADLINE_STOP_GUARD_POOLS": "relay-agent-vms,relay-agent-vms-build",
                "RELAY_VM_DEADLINE_STOP_GUARD_OUTER_SHA256": OUTER_SHA,
                "RELAY_VM_DEADLINE_STOP_GUARD_EGRESS_SHA256": EGRESS_SHA,
                "RELAY_VM_DEADLINE_STOP_GUARD_MIN_GAP_S": "20",
                "RELAY_VM_DEADLINE_STOP_GUARD_MAX_GAP_S": "300",
            }, {name: value for name, value in env.items() if "GUARD" in name})
            config = stop.load_config(env, "ai-node3")
            self.assertEqual((dict.fromkeys(stop.CONDITIONS, mode), ("relay-agent-vms", "relay-agent-vms-build"), OUTER_SHA, EGRESS_SHA, 20, 300),
                             (config.guard, config.guard_pools, config.outer_sha256, config.egress_sha256,
                              config.guard_min_gap_s, config.guard_max_gap_s))
            source = SCRIPT.read_text(encoding="utf-8")
            for name in env:
                self.assertIn('"%s"' % name[len("RELAY_VM_DEADLINE_STOP_"):], source, name)

    def test_the_unit_keeps_the_state_where_the_script_looks_for_it(self):
        text = self.render("relay-agent-vm-deadline-stop.service.j2")
        self.assertIn("StateDirectory=relay-agent-vm-deadline-stop\n", text)
        self.assertIn("StateDirectoryMode=0700\n", text)
        self.assertEqual("/var/lib/relay-agent-vm-deadline-stop", stop.Config._field_defaults["state_dir"])

    def test_the_paths_the_role_installs_are_the_ones_the_script_runs(self):
        defaults = stop.Config._field_defaults
        for path in (defaults["egress_hash"], defaults["outer_filter"], defaults["pve_firewall"],
                     defaults["cluster_fw"], defaults["state_dir"] + "/" + stop.STATE_NAME):
            self.assertIn(path, self.tasks, path)
        outer = yaml.safe_load((ROOT / "ansible/roles/relay_agent_outer_filter/defaults/main.yml").read_text(
            encoding="utf-8"))
        self.assertEqual(defaults["outer_filter"], outer["relay_agent_outer_filter_tool_path"])

    def test_the_pins_are_the_files_s20e_and_s21b_render(self):
        renderers = {
            "relay_agent_vm_deadline_stop_guard_outer_sha256_file": (
                "scripts/relay_agent_outer_filter.py",
                "{{ playbook_dir }}/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.sha256"),
            "relay_agent_vm_deadline_stop_guard_egress_sha256_file": (
                "scripts/relay_agent_firewall.py",
                "{{ playbook_dir }}/../kubernetes/infra/relay-agent-firewall/generated/relay-agent-egress.sha256"),
        }
        for variable, (script, path) in renderers.items():
            self.assertEqual(path, self.defaults[variable])
            self.assertIn('"%s"' % path.rsplit("/", 1)[1], (ROOT / script).read_text(encoding="utf-8"), script)
        self.assertEqual("{{ playbook_dir }}/../scripts/relay_agent_firewall.py",
                         self.defaults["relay_agent_vm_deadline_stop_guard_hash_script"])
        # No hash is typed into the role: it has no default and is set from the files only.
        for name in self.PINS:
            self.assertNotIn(name, self.defaults)
            self.assertIn(name + ": >-", self.tasks)

    def test_the_hash_command_the_guard_runs_is_the_one_s21b_ships(self):
        """Run for real against S21b's script: same arguments, standard library only, a hash on stdout."""
        import subprocess
        script = ROOT / "scripts/relay_agent_firewall.py"
        fragment = ("[group relay-agent-egress]\n\nOUT DROP -dest 10.0.0.0/8 -log nolog\n\n"
                    "[IPSET agent-public-v4]\n\n0.0.0.0/0\n!10.0.0.0/8\n")
        with tempfile.TemporaryDirectory() as directory:
            cluster_fw = Path(directory) / "cluster.fw"
            cluster_fw.write_text(fragment, encoding="utf-8", newline="\n")
            done = subprocess.run([sys.executable, "-I", "-B", str(script), "hash", "--cluster-fw", str(cluster_fw)],
                                  capture_output=True, text=True, check=False, timeout=60)
            self.assertEqual((0, ""), (done.returncode, done.stderr))
            self.assertRegex(done.stdout, r"\A[0-9a-f]{64}\n\Z")
            cluster_fw.write_text(fragment.replace("10.0.0.0/8 -log", "172.16.0.0/12 -log"), encoding="utf-8",
                                  newline="\n")
            changed = subprocess.run([sys.executable, "-I", "-B", str(script), "hash", "--cluster-fw",
                                      str(cluster_fw)], capture_output=True, text=True, check=False, timeout=60)
            self.assertEqual(0, changed.returncode)
            self.assertNotEqual(done.stdout, changed.stdout)
            # No group in the file: not a hash, so the guard reads the condition as bad.
            cluster_fw.write_text("[OPTIONS]\n\nenable: 1\n", encoding="utf-8", newline="\n")
            missing = subprocess.run([sys.executable, "-I", "-B", str(script), "hash", "--cluster-fw",
                                      str(cluster_fw)], capture_output=True, text=True, check=False, timeout=60)
            self.assertFalse(missing.returncode == 0 and stop.SHA256.fullmatch(missing.stdout.strip())
                             and missing.stdout == done.stdout)
        tree = ast.parse(script.read_text(encoding="utf-8"))
        top = {alias.name.split(".")[0] for node in tree.body if isinstance(node, ast.Import)
               for alias in node.names}
        self.assertEqual({"argparse", "hashlib", "importlib", "ipaddress", "json", "pathlib", "re", "sys"}, top)

    def test_the_role_refuses_to_arm_while_a_host_level_layer_is_bad(self):
        tasks = yaml.safe_load(self.tasks)
        block = [t for t in tasks if t["name"].startswith("Guard on")][0]
        self.assertIn("relay_agent_vm_deadline_stop_guard_on | bool", block["when"])
        armed = [t for t in block["block"] if t["name"].startswith("Armed")][0]
        self.assertIn("'armed' in relay_agent_vm_deadline_stop_guard.values()", armed["when"])
        commands = [t for t in armed["block"] if "ansible.builtin.command" in t]
        # Each host-level condition is read when it is armed, and only then.
        self.assertEqual([GUARD + ".%s == 'armed'" % name for name in ("pve_firewall", "outer_table", "cluster_fw")],
                         [task["when"] for task in commands])
        for task in commands:
            self.assertIs(False, task["changed_when"])           # read-only, and said so
        refuse = armed["block"][-1]["ansible.builtin.assert"]
        self.assertIn("NOT ARMED", refuse["fail_msg"])
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        good = {"pve_firewall": {"rc": 0, "stdout": "Status: enabled/running"}, "outer_table": {"rc": 0}, "cluster_fw": {"rc": 0}}
        names = {"pve_firewall": "firewall", "outer_table": "outer", "cluster_fw": "egress"}

        def may_arm(guard_of, answers):
            known = {"relay_agent_vm_deadline_stop_pre_" + names[name]: answer for name, answer in answers.items()}
            return all(env.compile_expression(line, undefined_to_none=False)(**self.on(**guard_of), **known) for line in refuse["that"])
        everything = dict.fromkeys(stop.CONDITIONS, "armed")
        self.assertTrue(may_arm(everything, good))
        for name in good:
            self.assertFalse(may_arm(everything, {**good, name: {"rc": 1, "stdout": ""}}), name)
        self.assertFalse(may_arm(everything, {**good, "pve_firewall": {"rc": 0, "stdout": "Status: disabled/running"}}))
        # The first version: the outer table alone, and what is not armed was not read at all.
        self.assertTrue(may_arm({"outer_table": "armed"}, {"outer_table": {"rc": 0}, "pve_firewall": {}, "cluster_fw": {}}))
        self.assertFalse(may_arm({"outer_table": "armed"}, {"outer_table": {"rc": 1}, "pve_firewall": {}, "cluster_fw": {}}))
        # The guard block comes before the block that installs the unit: a refusal leaves the unit as it was.
        names = [t["name"] for t in tasks]
        self.assertLess(names.index(block["name"]),
                        names.index("Enabled -- the deadline-stop script, its unit and timer"))

    def test_a_converge_that_loads_the_table_arms_nothing_and_the_next_one_does(self):
        """A release that loads or changes the outer table converges twice. In the first one the table is on trial: its unit
        is not enabled at boot, on purpose. A role that asks for the unit there refuses, the release ends red, the dead-man
        timer takes the table out, and no release can ever load it."""
        tasks = yaml.safe_load(self.tasks)
        guard = [t for t in tasks if t["name"].startswith("Guard on")][0]
        armed = [t for t in guard["block"] if t["name"].startswith("Armed")][0]
        read = [t for t in armed["block"] if t["name"] == "Check the outer table against its pinned hash"][0]
        install = [t for t in tasks if t["name"].startswith("Enabled")][0]
        name = "relay_agent_vm_deadline_stop_table_on_trial"

        def converge(**facts):
            """(the arguments of the check, whether the script, the unit, the timer and the mark are installed)"""
            known = dict(self.defaults, relay_agent_vm_deadline_stop_enabled=True, **self.PINS)
            known[name] = self.env.from_string(self.defaults[name]).render(**facts) == "True"
            argv = self.env.compile_expression(read["ansible.builtin.command"]["argv"].strip()[2:-2])(**known)
            conditions = install["when"] if isinstance(install["when"], list) else [install["when"]]
            return argv, all(self.env.compile_expression(line)(**known) for line in conditions)
        tool = "/usr/local/sbin/relay-agent-outer-filter"
        self.assertEqual(([tool, "check", "--sha256", OUTER_SHA], False), converge(relay_agent_outer_filter_needs_load=True))
        for facts in ({"relay_agent_outer_filter_needs_load": False}, {}):
            self.assertEqual(([tool, "check", "--require-enabled", "--sha256", OUTER_SHA], True), converge(**facts))
        # The fact is the one the role of the table sets, and the play runs that role first.
        outer = (ROOT / "ansible/roles/relay_agent_outer_filter/tasks/main.yml").read_text(encoding="utf-8")
        self.assertIn("\n        relay_agent_outer_filter_needs_load: >-\n", outer)
        play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertLess(play.index("name: relay_agent_outer_filter\n"), play.index("name: relay_agent_vm_deadline_stop\n"))
        # A timer that runs already is not stopped for the trial: with the table on trial it reads the table as bad, so a VM
        # that starts then is stopped.
        stops = [t for t in tasks if t["name"].startswith("Disabled")][0]
        self.assertFalse(self.env.compile_expression(stops["when"])(relay_agent_vm_deadline_stop_enabled=True))
        self.assertIn('"check", "--require-enabled", "--sha256"', SCRIPT.read_text(encoding="utf-8"))

    def test_the_runbook_has_the_guard_section(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("## The filter-layer guard", "relay_agent_vm_deadline_stop_guard", "report", "armed",
                     "relay_agent_vm_deadline_stop_guard_pools", "S21c", "one drill for each of the four",
                     "results/s35-host-stop.md", "GUARD TRIPPED", "RelayAgentVmGuardTripped",
                     "When the guard tripped", "pve_firewall", "vm_firewall", "outer_table", "cluster_fw",
                     "guard-state.json", "OA1"):
            self.assertIn(word, text, word)
        self.assertNotIn("**No alert rule is in this draft.**", text)


if __name__ == "__main__":
    unittest.main()
