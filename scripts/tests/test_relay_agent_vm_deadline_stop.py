"""relay_agent_vm_deadline_stop: the independent deadline stop for Relay agent VMs on the Proxmox host (stage S35
of the relay VM-per-agent provider plan).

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
  * failures: an unreadable pool, configuration or status, a failed stop and a stop that did not stop are counted,
    logged at err priority and end the run with 1; one bad VM does not keep the next from being checked;
  * no credential and no network: the script imports nothing that opens a connection and reads no file;
  * the role: off by default, the pools are the ones tofu/relay-agent-vm-scope.tf names, the unit passes the
    settings the script reads, the metrics the role removes are the ones the script writes, and site.yml and the
    justfile carry the role.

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

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/relay_agent_vm_deadline_stop"
SCRIPT = ROLE / "files/relay-agent-vm-deadline-stop.py"
SCOPE_TF = ROOT / "tofu/relay-agent-vm-scope.tf"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-vm-deadline-stop.md"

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
GRACE = 300
NODE = "ai-node3"
POOL = "relay-agent-vms"
TEST_POOL = "relay-agent-vms-test"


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
        self.qm_stops = True           # a successful `qm stop` really stops the VM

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
            if path in self.broken:
                return 1, "", "broken"
            if path == "/pools":
                assert options[0] == "--poolid" and len(options) == 2, argv
                if not self.new_pool_form or options[1] not in self.pools:
                    return 255, "", "no such pool"
                return 0, json.dumps([{"poolid": options[1], "members": self.pools[options[1]]}]), ""
            assert options == [], argv
            if path.startswith("/pools/"):
                pool = path[len("/pools/"):]
                if not self.old_pool_form or pool not in self.pools:
                    return 255, "", "no such pool"
                return 0, json.dumps({"members": self.pools[pool]}), ""
            match = re.match(r"^/nodes/%s/qemu/(\d+)/(config|status/current)$" % NODE, path)
            assert match, argv
            vmid = int(match.group(1))
            if match.group(2) == "config":
                return 0, json.dumps(self.config[vmid]), ""
            return 0, json.dumps({"status": self.status[vmid], "vmid": vmid}), ""
        assert tool == "/usr/sbin/qm" and verb == "stop", argv
        vmid = int(argv[2])
        if "--overrule-shutdown" in argv and not self.qm_knows_overrule:
            return 255, "", "Unknown option: overrule-shutdown\n400 unable to parse option"
        code = self.qm_rc.get(vmid, 0)
        if code == 0 and self.qm_stops:
            self.status[vmid] = "stopped"
        return code, "", "" if code == 0 else "can't lock file '/var/lock/qemu-server/lock-%d.conf'" % vmid

    def run(self, now=DEADLINE + GRACE, **env):
        settings = {"RELAY_VM_DEADLINE_STOP_POOLS": "%s,%s" % (POOL, TEST_POOL)}
        settings.update(env)
        return stop.main(env=settings, runner=self.runner, now=now, hostname=NODE + ".lan",
                         log=lambda level, text: self.logs.append((level, text)))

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
        self.assertIn("pool relay-agent-vms: the member list could not be read", self.host.log_text("err"))

    def test_a_pool_that_does_not_exist_fails_the_run(self):
        self.assertEqual(1, self.host.run(RELAY_VM_DEADLINE_STOP_POOLS="no-such-pool"))

    def test_an_unreadable_configuration_fails_the_run_and_the_next_vm_is_still_checked(self):
        self.host.vm(9001)
        self.host.vm(9002)
        self.host.broken.add("/nodes/%s/qemu/9001/config" % NODE)
        self.assertEqual(1, self.host.run())
        self.assertEqual([9002], self.host.stopped_vmids())
        self.assertIn("vmid 9001 (pool relay-agent-vms): the configuration could not be read",
                      self.host.log_text("err"))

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

    def test_a_command_that_cannot_run_or_hangs_is_a_failed_read_not_a_crash(self):
        code, _out, err = stop.run_command(["/nonexistent/relay-agent-vm-deadline-stop-test"], 5)
        self.assertEqual(127, code)
        self.assertTrue(err)
        self.host.runner = stop.run_command
        self.assertEqual(1, self.host.run(RELAY_VM_DEADLINE_STOP_PVESH="/nonexistent/pvesh"))

    def test_bad_settings_exit_2_and_run_nothing(self):
        for env in ({"RELAY_VM_DEADLINE_STOP_POOLS": ""},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "--poolid"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "a/../b"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": "a b"},
                    {"RELAY_VM_DEADLINE_STOP_POOLS": POOL + "\n"},
                    {"RELAY_VM_DEADLINE_STOP_GRACE_S": "300\n"},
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
            "relay_agent_vm_deadline_stop_grace_seconds": "300",
            "relay_agent_vm_deadline_stop_vms": "5",
            "relay_agent_vm_deadline_stop_expired_vms": "3",
            "relay_agent_vm_deadline_stop_stopped_vms": "1",
            "relay_agent_vm_deadline_stop_would_stop_vms": "0",
            "relay_agent_vm_deadline_stop_stop_failures": "1",
            "relay_agent_vm_deadline_stop_unmarked_vms": "1",
            "relay_agent_vm_deadline_stop_unmarked_running_vms": "1",
            "relay_agent_vm_deadline_stop_errors": "1",
        }, values)
        for name in values:
            self.assertIn("# HELP %s " % name, text)
            self.assertIn("# TYPE %s gauge\n" % name, text)
        self.assertTrue(text.endswith("\n"))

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
        self.assertEqual(1, len(opens))                       # the metrics file
        self.assertEqual("w", opens[0].args[1].value)
        for word in ("token", "PVEAPIToken", "password", "secret", "https://", "http://", "curl", "kubectl"):
            self.assertNotIn(word.lower(), self.source.lower().replace("provider token", ""), word)

    def test_runs_commands_without_a_shell(self):
        self.assertNotIn("shell=True", self.source)
        self.assertNotIn("os.system", self.source)
        self.assertTrue(self.source.startswith("#!/usr/bin/python3\n"))
        self.assertNotIn("\r", self.source)


class Role(unittest.TestCase):
    def setUp(self):
        self.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.tasks = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        # trim_blocks and keep_trailing_newline as Ansible sets them.
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True,
                                      keep_trailing_newline=True)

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

    def test_the_pools_are_the_ones_the_tofu_scope_names(self):
        scope = SCOPE_TF.read_text(encoding="utf-8")
        named = [re.search(r'variable "%s" \{.*?default\s*=\s*"([^"]+)"' % name, scope, re.S).group(1)
                 for name in ("relay_agent_vm_pool_id", "relay_agent_vm_test_pool_id")]
        self.assertEqual(named, self.defaults["relay_agent_vm_deadline_stop_pools"])

    def test_the_unit_passes_settings_the_script_accepts(self):
        env = self.unit_environment()
        self.assertEqual({
            "RELAY_VM_DEADLINE_STOP_POOLS": "relay-agent-vms,relay-agent-vms-test",
            "RELAY_VM_DEADLINE_STOP_GRACE_S": "300",
            "RELAY_VM_DEADLINE_STOP_STOP_TIMEOUT_S": "60",
            "RELAY_VM_DEADLINE_STOP_OVERRULE_SHUTDOWN": "1",
            "RELAY_VM_DEADLINE_STOP_DRY_RUN": "0",
            "RELAY_VM_DEADLINE_STOP_TEXTFILE_DIR": "/var/lib/prometheus/node-exporter",
        }, env)
        config = stop.load_config(env, "ai-node3")
        self.assertEqual(("relay-agent-vms", "relay-agent-vms-test"), config.pools)
        self.assertEqual((300, 60, True, False), (config.grace_s, config.stop_timeout_s,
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
        self.assertEqual(5, len(removal))
        self.assertIn("{{ relay_agent_vm_deadline_stop_textfile_dir }}/" + stop.TEXTFILE_NAME, removal)
        # The role starts the timer, never the service: a converge does not stop a VM by itself.
        self.assertNotRegex(self.tasks, r"name: relay-agent-vm-deadline-stop\.service\n\s+(enabled|state): ")

    def test_every_variable_the_role_uses_has_a_default(self):
        used = set(re.findall(r"relay_agent_vm_deadline_stop_[a-z_]+", self.tasks))
        for name in ("relay-agent-vm-deadline-stop.service.j2", "relay-agent-vm-deadline-stop.timer.j2"):
            used |= set(re.findall(r"relay_agent_vm_deadline_stop_[a-z_]+",
                                   (ROLE / "templates" / name).read_text(encoding="utf-8")))
        registered = set(re.findall(r"register: (relay_agent_vm_deadline_stop_[a-z_]+)", self.tasks))
        local = {"relay_agent_vm_deadline_stop_timer_changed"}
        self.assertEqual(set(self.defaults), used - registered - local)

    def test_site_yml_and_the_justfile_carry_the_role(self):
        plays = yaml.safe_load((ROOT / "ansible/site.yml").read_text(encoding="utf-8"))
        roles = [role for role in plays[0]["roles"] if role["role"] == "relay_agent_vm_deadline_stop"]
        self.assertEqual([{"role": "relay_agent_vm_deadline_stop", "tags": ["relay_agent_vm_deadline_stop"]}],
                         roles)
        self.assertEqual("pve_nodes", plays[0]["hosts"])
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertIn("relay-agent-vm-deadline-stop *args:\n"
                      "    cd {{ansible_dir}} && ansible-playbook site.yml --tags relay_agent_vm_deadline_stop "
                      "{{args}}\n", justfile)

    def test_the_runbook_names_what_the_role_installs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("relay-agent-vm-deadline-stop.timer", "relay_agent_vm_deadline_stop_enabled",
                     "relay_agent_vm_deadline_stop_dry_run", "relay_agent_vm_deadline_stop_ip_deny",
                     "results/s35-host-stop.md", "O16", "What is not proved"):
            self.assertIn(word, text, word)


if __name__ == "__main__":
    unittest.main()
