"""The build in a virtual machine (ansible/roles/relay_agent_vm/tests/test-build-vm.sh and build-vm/trial.py), offline.

No QEMU, no Docker and no image here. Pinned:

  * the workflow starts by hand only, ends red without /dev/kvm, and has no secret; the container gets that device and nothing else;
  * the guest agent's protocol: an answer to an earlier question is not taken for this one's, and an error or silence is what the
    Job reads as a 5xx;
  * the Job's own `attend_build` goes from the start to the sealed image over that stand-in, and a build that stopped is a
    failure which shows the lines that say why;
  * a machine that was killed or that started again after the seal is not one that switched itself off;
  * a failure of any kind says in one start all that there is to know;
  * the build gets the commit from the job's shallow checkout, with real git;
  * the machine has its disks where the build program looks for them, and the time of Ubuntu's archives on the one that has it on Proxmox;
  * each thing that is asked of the second start can fail, and that machine has a network card of its own;
  * what a killed run left is removed by the next one.

    python3 -m unittest scripts.tests.test_relay_agent_vm_build_vm -v
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "ansible/roles/relay_agent_vm/tests"
SCRIPT, TRIAL = TESTS / "test-build-vm.sh", TESTS / "build-vm/trial.py"
WORKFLOW = ROOT / ".gitea/workflows/relay-agent-vm-build-trial.yaml"
JOBS = ROOT / "kubernetes/apps/relay-agent-jobs"
RESULT, ACK = "/run/relay-agent-vm-build/result.json", "/run/relay-agent-vm-build/ack"
COMMIT, RELAY, DIGEST = "c" * 40, "a" * 40, "d" * 64
UNIX = hasattr(socket, "AF_UNIX") and os.name == "posix"


def loaded(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with mock.patch.object(sys, "path", [str(JOBS), str(ROOT / "scripts"), *sys.path]), mock.patch.object(sys, "dont_write_bytecode", True):
    trial = loaded("relay_agent_vm_build_trial", TRIAL)
    job = loaded("relay_agent_vm_job_for_the_trial", JOBS / "relay_agent_vm_job.py")
SETTINGS = next(json.loads(one["data"]["jobs.json"]) for one in yaml.safe_load_all((JOBS / "probe-config.yaml").read_text(encoding="utf-8"))
                if one and "jobs.json" in (one.get("data") or {}))


def verdict(state, step, **more):
    done = {"version": 1, "state": state, "step": step, "source_commit": COMMIT, "relay_commit": RELAY, "inputs_sha256": "1" * 64,
            "manifest_sha256": DIGEST, "role_rc": 0, "image_check_rc": 0, "tools_parity_rc": 0, "cache_disk": "absent",
            "image_check_summary": "relay-agent-vm-image-check: 170 checks, 0 failed",
            "tools_parity_summary": "tools-parity: 20 tools checked, 0 failed", **more}
    return json.dumps(done) + "\n"


class Process:
    """A machine that is up until it is off. `end` is what happens on its way down, before anybody sees that it is off."""
    code = end = None

    def poll(self):
        if self.end:
            end, self.end = self.end, None
            end()
        return self.code

    def kill(self):
        self.code = -9

    def wait(self, seconds=None):
        return self.code


class Guest:
    """The guest agent's side of the socket, as qemu-ga speaks it: files, commands with a prepared answer, and first of all an answer to
    a question that somebody asked before."""

    def __init__(self, path):
        self.files, self.says, self.open, self.asked = {}, {}, {}, []
        self.read, self.written = lambda path: None, lambda path: None
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(8)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                wire, _ = self.server.accept()
            except OSError:
                return
            with wire, wire.makefile("rb") as lines:
                for line in lines:
                    question = json.loads(line.lstrip(b"\xff"))
                    before = b'{"return": 5}\n\xff' if question["execute"] == "guest-sync-delimited" else b""
                    try:
                        answer = {"return": self.answer(question["execute"], question.get("arguments", {}))}
                    except KeyError as missing:
                        answer = {"error": {"class": "GenericError", "desc": f"no such thing: {missing}"}}
                    wire.sendall(before + json.dumps(answer).encode("ascii") + b"\n")

    def answer(self, command, given):
        self.asked.append(command)
        if command == "guest-sync-delimited":
            return given["id"]
        if command == "guest-ping":
            return {}
        if command == "guest-file-open":
            if given["mode"] == "r":
                self.read(given["path"])
                self.files[given["path"]]  # an error when it is not there
            else:
                self.files[given["path"]] = ""
            self.open[len(self.open) + 1000] = [given["path"], 0]
            return max(self.open)
        if command == "guest-file-read":
            path, at = self.open[given["handle"]]
            part = self.files[path].encode()[at:at + min(given["count"], 700)]  # in more than one part
            self.open[given["handle"]][1] += len(part)
            return {"count": len(part), "buf-b64": base64.b64encode(part).decode(), "eof": at + len(part) >= len(self.files[path])}
        if command == "guest-file-write":
            self.files[self.open[given["handle"]][0]] += base64.b64decode(given["buf-b64"]).decode()
            return {}
        if command == "guest-file-close":
            self.written(self.open[given["handle"]][0])
            return {}
        if command == "guest-exec":
            asked = " ".join([given["path"], *given["arg"]])
            self.says[asked]  # an error when there is no such program
            return {"pid": list(self.says).index(asked)}
        if command == "guest-exec-status":
            code, said = list(self.says.values())[given["pid"]]
            return {"exited": True, "exitcode": code, "out-data": base64.b64encode(said.encode()).decode()}
        raise KeyError(command)


@unittest.skipUnless(UNIX, "needs unix sockets")
class Over(unittest.TestCase):
    """A directory in the place of /trial, a guest at the machine's socket, and a clock that does not wait."""
    machine = "build"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.here = Path(tmp.name)
        self.guest, self.process = Guest(self.here / f"{self.machine}.qga"), Process()
        self.addCleanup(self.guest.server.close)
        wait = time.sleep
        for patch in (mock.patch.object(trial, "HERE", self.here), mock.patch.object(time, "sleep", lambda seconds: wait(0.001)),
                      mock.patch.object(trial.Machine, "start", lambda machine: setattr(machine, "process", self.process)),
                      mock.patch.object(trial, "run", lambda *argv, **more: None),
                      mock.patch.object(job, "emit", lambda event, **fields: self.events.append(event))):
            patch.start()
            self.addCleanup(patch.stop)
        self.events = []

    def call(self, function, *args):
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            answer = function(*args)
        return answer, said.getvalue()


class GuestAgent(Over):
    def setUp(self):
        super().setUp()
        self.guest_agent = trial.Agent(self.here / "build.qga")
        self.asks = trial.Machine(job, "build", [], self.guest_agent)

    def test_an_answer_to_an_earlier_question_is_not_taken(self):
        self.assertEqual({}, self.guest_agent.ask("guest-ping"))
        self.assertEqual(["guest-sync-delimited", "guest-ping"], self.guest.asked)

    def test_a_file_is_read_whole_and_written_as_it_is(self):
        self.guest.files["/x"] = "0123456789\n" * 500
        self.assertEqual({"content": self.guest.files["/x"]}, self.asks.request("GET", "agent/file-read", {"file": "/x"}))
        self.assertEqual((self.guest.files["/x"][:700], True), self.guest_agent.read("/x", most=700))
        job.write_guest(self.asks, 1, "/ack", b'{"ack": true}\n')
        self.assertEqual('{"ack": true}\n', self.guest.files["/ack"])

    def test_an_error_and_silence_are_what_the_job_takes_for_not_yet(self):
        for path, params in (("agent/file-read", {"file": "/nowhere"}), ("agent/none", {})):
            with self.subTest(path=path), self.assertRaises(job.ApiStatus) as raised:
                self.asks.request("GET", path, params)
            self.assertGreaterEqual(raised.exception.status, 500)
        self.assertIsNone(job.read_guest_json(self.asks, 1, "/nowhere"))
        self.asks.agent = trial.Agent(self.here / "nobody.qga")
        with self.assertRaises(job.ApiStatus) as raised:
            self.asks.request("POST", "agent/ping")
        self.assertEqual(500, raised.exception.status)


class Build(Over):
    def setUp(self):
        super().setUp()
        self.guest.files.update({RESULT: verdict("running", "role", role_rc=-1), "/etc/machine-id": "f" * 32 + "\n"})

    def attend(self, snapshot="none"):
        return self.call(trial.build, job, SETTINGS, COMMIT, snapshot, [], self.here / "seed.iso", self.here / "root.qcow2")

    OFF, AGAIN = "[  512.345678] reboot: Power down\r\n", "[  512.345678] reboot: Restarting system\r\n"
    PANIC = "[  512.345678] Kernel panic - not syncing: why\r\n[  512.345679] Rebooting in 10 seconds..\r\n"

    def sealed(self, code, end=OFF, before=""):
        """The build to its sealed end, QEMU's exit code after it, and what the console gets while the build runs and after the seal was read."""
        reads, console = iter(range(1000)), self.here / "build.console.log"
        self.guest.files[RESULT] = verdict("running", "role", role_rc=-1)
        self.guest.files.pop(ACK, None)
        console.write_bytes(b"[    0.000000] Linux version 6.8.0\r\n")
        self.process.code = None

        def goes_off():
            console.write_bytes(console.read_bytes() + b"[  512.300000] systemd-shutdown[1]: Syncing filesystems.\r\n" + end.encode())
            self.process.code = code

        def read(path):
            if path != RESULT:
                return
            number = next(reads)
            if number == 3:
                console.write_bytes(console.read_bytes() + before.encode())
                self.guest.files[RESULT] = verdict("done", "wait-ack")
            if ACK in self.guest.files:
                self.guest.files[RESULT] = verdict("done", "sealed")

        def written(path):
            if path == RESULT and json.loads(self.guest.files[RESULT])["step"] == "sealed":
                self.process.end = goes_off  # it was read

        self.guest.read, self.guest.written = read, written
        return self.attend()

    def test_a_machine_that_was_killed_after_the_seal_did_not_switch_itself_off(self):
        """The Job sees one like the other."""
        (good, _), said = self.sealed(-9, end="")
        self.assertEqual("build_vm_stopped", self.events[-1])
        self.assertFalse(good)
        self.assertIn("FAIL: the machine is not sealed and off by itself: QEMU ended with -9, and the kernel's last word on the console is: none\n", said)
        self.assertFalse(self.sealed(-9)[0][0], "the one proof does not stand for the other")

    def test_a_machine_that_started_again_after_the_seal_did_not_switch_itself_off(self):
        """QEMU has `-no-reboot`, so it ends with 0 then as well, and the console tells the two apart. What stood there before the seal is
        no word on the machine's end."""
        for before, end, word in (("", self.AGAIN, "Restarting system"), ("", self.PANIC, "none"), ("", "", "none"),
                                  (self.OFF, self.AGAIN, "Restarting system"), (self.OFF, self.PANIC, "none"), (self.OFF, "", "none"),
                                  ("", self.OFF + self.AGAIN, "Power down, Restarting system")):
            with self.subTest(before=before, end=end):
                (good, _), said = self.sealed(0, end, before)
                self.assertFalse(good)
                self.assertIn(f"by itself: QEMU ended with 0, and the kernel's last word on the console is: {word}\n", said)
                self.assertIn("\n[  512.300000] systemd-shutdown[1]: Syncing filesystems.\n", said, "the console is in the log")

    def test_the_jobs_own_code_goes_from_the_start_to_the_sealed_image(self):
        (good, built_as), said = self.sealed(0)
        self.assertTrue(good, said)
        self.assertEqual("f" * 32, built_as)
        self.assertEqual({"version": 1, "ack": True, "source_commit": COMMIT, "manifest_sha256": DIGEST}, json.loads(self.guest.files[ACK]))
        self.assertEqual(["build_vm_started", "guest_agent_up", "build_result_accepted", "ack_written", "build_sealed", "build_vm_stopped"],
                         self.events)
        for step in ("role", "wait-ack", "sealed"):
            self.assertIn(f"the build is at: {step}\n", said)

    def test_a_build_that_stopped_is_a_failure_and_its_log_says_why(self):
        self.guest.files[RESULT] = verdict("failed", "role", role_rc=2)
        self.guest.files[trial.LOGS + "role.log"] = "ok: one\n  FAIL  no user key or credential file: /root/x\nFAILED\n" + "later\n" * 80
        (good, _), said = self.attend()
        self.assertFalse(good)
        self.assertIn('FAIL: build_failed {"step": "role"}\n', said)
        self.assertIn("role: FAIL  no user key or credential file: /root/x\n", said, "also when the end of the log does not show it")
        self.assertIsNotNone(self.process.poll(), "no machine is left")

    def test_an_image_with_the_packages_of_another_time_is_a_failure(self):
        """The guest says which state of Ubuntu's archives it used. Here it read none from its disk, and the commit names one."""
        self.guest.files[RESULT] = verdict("done", "wait-ack", apt_snapshot="none")
        # Where it is taken the machine goes off, so that nobody waits for its seal.
        self.guest.written = lambda path: path == ACK and setattr(self.process, "code", 1)
        (good, _), said = self.attend("20261224T000000Z")
        self.assertFalse(good)
        self.assertIn('FAIL: apt_snapshot_differs {"used": "none", "wanted": "20261224T000000Z"}\n', said)
        self.assertNotIn(ACK, self.guest.files)

    def test_an_archive_that_does_not_answer_is_told_with_its_log(self):
        self.guest.files[RESULT] = verdict("failed", "apt-snapshot")
        self.guest.files[trial.LOGS + "apt-snapshot.log"] = "E: Failed to fetch https://snapshot.ubuntu.com/ubuntu/\n"
        (good, _), said = self.attend("20261224T000000Z")
        self.assertFalse(good)
        self.assertIn('FAIL: apt_snapshot_failed {"apt_snapshot": "20261224T000000Z"}\n', said)
        self.assertIn("---- apt-snapshot.log ----\nE: Failed to fetch https://snapshot.ubuntu.com/ubuntu/\n", said)

    def test_one_failure_says_all_that_there_is_to_know(self):
        """The role's last task whole and not the ones before it, what the guest answers, QEMU's own words and the console."""
        self.guest.files[RESULT] = verdict("failed", "role", role_rc=2)
        self.guest.files[trial.LOGS + "role.log"] = ("TASK [relay_agent_vm : one] ***\nok: an earlier task\nTASK [relay_agent_vm : two] ***\nfatal: why\n"
                                                     + "".join(f"line {n}\n" for n in range(300)))
        self.guest.says["/usr/bin/systemctl --no-pager list-jobs"] = (0, "No jobs running.")
        (self.here / "build.qemu.log").write_text("qemu: a word\n", encoding="utf-8")
        (self.here / "build.console.log").write_text("".join(f"console {n}\n" for n in range(3000)), encoding="utf-8")
        _, said = self.attend()
        for line in ("fatal: why", "line 0", "line 299", "No jobs running.", "qemu: a word", "console 0", "console 2999", "[... 500 lines are left out ...]",
                     "(the guest agent: no such thing: '/usr/bin/df -h')"):
            self.assertIn(f"\n{line}\n", said)
        self.assertNotIn("an earlier task", said)
        self.assertNotIn("--sealed", said)

    def test_a_check_that_fails_after_the_seal_is_asked_again(self):
        """The logs are gone then."""
        self.guest.files[RESULT] = verdict("done", "wait-ack")
        self.guest.read = lambda path: ACK in self.guest.files and self.guest.files.update({RESULT: verdict("failed", "sealed-check")})
        self.guest.says["/usr/local/sbin/relay-agent-vm-image-check --sealed"] = (1, "  ok    one\n  FAIL  sealed: this is why")
        (good, _), said = self.attend()
        self.assertFalse(good)
        self.assertIn('FAIL: seal_failed {"step": "sealed-check"}\n', said)
        self.assertIn("\n  FAIL  sealed: this is why\n", said)

    def test_a_machine_that_never_came_up_and_a_fault_of_this_check_are_told_as_well(self):
        (self.here / "build.qga").unlink()  # nobody answers
        (self.here / "build.qemu.log").write_text("qemu: Property 'x' not found\n", encoding="utf-8")
        self.process.code = 1
        (good, _), said = self.attend()
        self.assertFalse(good)
        for line in ('FAIL: no_guest_agent {"apt_snapshot": "none"}', "---- QEMU, which ended with 1 ----\nqemu: Property 'x' not found"):
            self.assertIn(line + "\n", said)
        with mock.patch.object(job, "attend_build", side_effect=ValueError("a fault")):
            (good, _), said = self.attend()
        self.assertFalse(good)
        self.assertIn("ValueError: a fault\n", said)

    def test_a_machine_that_goes_off_without_a_word_is_a_failure(self):
        self.guest.read = lambda path: setattr(self.process, "code", 0)
        (good, _), said = self.attend()
        self.assertFalse(good)
        self.assertIn("FAIL: vm_powered_off", said)


class Clone(Over):
    machine = "clone"
    GOOD = {"/usr/bin/systemctl --no-pager is-system-running --wait": (0, "running"),
            "/usr/bin/systemctl --no-pager list-units --failed --plain --no-legend --full": (0, ""),
            "/usr/bin/systemctl --no-pager is-active docker.service": (0, "active"),
            "/usr/bin/systemd-analyze --no-pager blame": (0, "".join(f"{90 - n}s unit-{n}.service\n" for n in range(60))),
            "/usr/bin/systemd-analyze --no-pager critical-chain": (0, "multi-user.target @92.0s"),
            "/usr/sbin/ip -4 -o address show scope global dynamic": (0, "2: ens3    inet 10.0.2.15/24 metric 100 brd 10.0.2.255 scope global dynamic ens3"),
            "/usr/sbin/swapon --show=NAME,SIZE --noheadings --bytes": (0, "/dev/zram0 3100000000"),
            "/usr/bin/awk /^MemTotal:/ {print $2 * 1024} /proc/meminfo": (0, "6200000000"),
            "/usr/bin/find /etc -path /etc/ssh/ssh_host_*": (0, ""),
            "/usr/bin/systemctl --no-pager show --property=LoadState,ActiveState a.timer a.service": (
                0, "LoadState=masked\nActiveState=inactive\n\nLoadState=masked\nActiveState=inactive"),
            "/usr/bin/systemctl --no-pager list-timers": (0, "NEXT LEFT LAST PASSED UNIT ACTIVATES\n- - - - fstrim.timer fstrim.service"),
            "/usr/bin/journalctl -b --no-pager -n 40 -u x.service": (0, "why x failed")}
    # As the kernel writes it, with others that are there too.
    LOADED = ("relay-agent-chromium (unconfined)\nunpriv_bwrap (enforce)\nbwrap-userns (enforce)\nchrome (unconfined)\n"
              "unprivileged_userns (enforce)\n/usr/lib/snapd/snap-confine (enforce)\ndocker-default (enforce)\n")

    def start(self, says=None, files=None):
        self.guest.says = {**self.GOOD, **(says or {})}
        self.guest.files = {"/etc/passwd": "root:x:0:0::/root:/bin/bash\n", "/etc/machine-id": "e" * 32 + "\n",
                            trial.CHECK_SETTINGS: '{"units_off": ["a.timer", "a.service"]}', trial.LOADED_PROFILES: self.LOADED, **(files or {})}
        self.guest.files = {path: text for path, text in self.guest.files.items() if text is not None}
        self.process.code = None
        return self.call(trial.clone, job, self.here / "root.qcow2", "f" * 32)

    def test_what_a_clone_has_to_show(self):
        good, said = self.start()
        self.assertTrue(good, said)
        self.assertNotIn("FAIL", said)
        self.assertEqual(-9, self.process.code, "no machine is left")
        for line in ("90s unit-0.service", "66s unit-24.service", "multi-user.target @92.0s"):
            self.assertIn(f"\n{line}\n", said, "where the time of the boot went")
        self.assertNotIn("unit-25.service", said)

    def test_a_clone_has_a_network_card_of_its_own(self):
        """An image that is bound to the build machine's card has a network with that card, and none as a clone."""
        with mock.patch.object(trial, "command", side_effect=trial.command) as asked:
            self.start()
        cards = [re.findall(r"\bmac=([0-9a-f:]{17})\b", " ".join(map(str, trial.command(*args))))
                 for args in (("build", "root", {}), *(call.args for call in asked.call_args_list))]
        self.assertEqual([[trial.MAC], [trial.CLONE_MAC]], cards)
        self.assertNotEqual(trial.MAC, trial.CLONE_MAC)

    def test_an_address_may_come_after_the_boot_has_ended(self):
        """The network file says `optional`, so the boot does not wait for it."""
        asks, self.guest.asked = "/usr/sbin/ip -4 -o address show scope global dynamic", []
        came = self.GOOD[asks]
        with mock.patch.object(trial.Agent, "output", autospec=True, side_effect=self.late(asks, [(0, ""), (0, ""), came])):
            good, said = self.start()
        self.assertTrue(good, said)

    @staticmethod
    def late(asks, answers):
        output, answers = trial.Agent.output, iter(answers)
        return lambda agent, *argv, **more: next(answers) if " ".join(argv) == asks else output(agent, *argv, **more)

    def test_what_a_clone_still_does_by_itself_is_in_the_log(self):
        self.assertIn("\n- - - - fstrim.timer fstrim.service\n", self.start()[1])

    def test_each_of_it_can_fail(self):
        failed, upgrades = (next(key for key in self.GOOD if word in key) for word in ("--failed", "LoadState"))
        for what, says, files in (
                ("no unit failed", {failed: (0, "x.service loaded failed failed X")}, {}),
                ("no unit failed", {"/usr/bin/systemctl --no-pager is-system-running --wait": (1, "degraded")}, {}),
                ("docker.service is active", {"/usr/bin/systemctl --no-pager is-active docker.service": (3, "failed")}, {}),
                ("an address from DHCP", {"/usr/sbin/ip -4 -o address show scope global dynamic": (0, "")}, {}),
                ("swap is zram, half of the memory", {"/usr/sbin/swapon --show=NAME,SIZE --noheadings --bytes": (0, "")}, {}),
                ("swap is zram, half of the memory", {"/usr/sbin/swapon --show=NAME,SIZE --noheadings --bytes": (0, "/swap.img 3100000000")}, {}),
                ("swap is zram, half of the memory", {"/usr/sbin/swapon --show=NAME,SIZE --noheadings --bytes": (0, "/dev/zram0 4096")}, {}),
                ("no user ubuntu", {}, {"/etc/passwd": "ubuntu:x:1000:1000::/home/ubuntu:/bin/bash\n"}),
                ("no SSH host key", {"/usr/bin/find /etc -path /etc/ssh/ssh_host_*": (0, "/etc/ssh/ssh_host_ed25519_key")}, {}),
                ("a machine id of its own", {}, {"/etc/machine-id": "f" * 32 + "\n"}),
                ("a machine id of its own", {}, {"/etc/machine-id": "uninitialized\n"}),
                ("Ubuntu's own upgrades are off", {upgrades: (0, "LoadState=loaded\nActiveState=active\n\nLoadState=masked\nActiveState=inactive")}, {}),
                ("Ubuntu's own upgrades are off", {upgrades: (0, "LoadState=masked\nActiveState=active\n\nLoadState=masked\nActiveState=inactive")}, {}),
                ("Ubuntu's own upgrades are off", {upgrades: (0, "LoadState=masked\nActiveState=inactive")}, {}),
                ("Ubuntu's own upgrades are off", {"/usr/bin/systemctl --no-pager show --property=LoadState,ActiveState": (0, "")},
                 {trial.CHECK_SETTINGS: '{"units_off": []}'}),
                *(("the role's AppArmor profiles are loaded", {}, {trial.LOADED_PROFILES: loaded}) for loaded in (
                    "", "chrome (unconfined)\n", self.LOADED.replace("relay-agent-chromium (unconfined)\n", ""),
                    self.LOADED.replace("relay-agent-chromium", "relay-agent-chromium-old"), self.LOADED.replace("\nbwrap-userns (enforce)", ""),
                    self.LOADED.replace("bwrap-userns (enforce)", "bwrap-userns (complain)"), self.LOADED.replace("unpriv_bwrap (enforce)", ""),
                    self.LOADED.replace("bwrap (enforce)", "bwrap (unconfined)"))),
                ("the clone", {}, {trial.LOADED_PROFILES: None})):  # it cannot be read
            with self.subTest(what=what, says=says, files=files):
                good, said = self.start(says, files)
                self.assertFalse(good)
                self.assertEqual([what], re.findall(r"FAIL: ([^:]+):", said))
        self.assertIn("why x failed", self.start({failed: (0, "x.service loaded failed failed X")})[1])

    def test_the_profiles_of_a_clone_are_those_of_the_role(self):
        """Every profile of the two files, in the mode that its flags give it: without a word on it a profile is enforced."""
        role = TESTS.parent
        source = yaml.safe_load((role / "defaults/main.yml").read_text(encoding="utf-8"))["relay_agent_vm_bwrap_profile_source"]
        files = (Path(source.replace("{{ role_path }}", str(role))), role / "templates/apparmor-relay-agent-chromium.j2")
        found = []
        for name, rest in re.findall(r"(?m)^profile (\S+)(.*) \{$", "".join(path.read_text(encoding="utf-8") for path in files)):
            flags = re.search(r"flags=\(([^)]*)\)", rest)
            modes = [flag.strip() for flag in (flags[1] if flags else "").split(",") if flag.strip() in ("unconfined", "complain", "kill", "prompt")]
            found.append(f"{name} ({modes[0] if modes else 'enforce'})")
        self.assertEqual(sorted(found), sorted(trial.PROFILES))


@unittest.skipUnless(os.name == "posix", "needs a shell")
class TheRepository(unittest.TestCase):
    def test_the_build_gets_the_commit_from_a_shallow_checkout_of_somebody_else(self):
        """With real git, the whole way: the job's checkout has one commit, its copy in the container has another owner, and the build's own
        `checkout` asks for the commit by its hash and at the mirror's address."""
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as free:
            tmp = Path(tmp)
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
            free.close()
            (tmp / "in").mkdir()
            homes = [tmp / name for name in ("runner", "container", "guest")]
            clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            runner, container, guest = ({**clean, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"} for home in homes)
            for home in homes:
                home.mkdir()

            def git(*argv):
                return subprocess.run(["git", *map(str, argv)], env=runner, check=True, capture_output=True, text=True).stdout.strip()
            who = ("-c", "user.name=x", "-c", "user.email=x@example.invalid")
            git("init", "-q", "-b", "main", tmp / "origin")
            for word in ("one", "two"):
                (tmp / "origin/file").write_text(word, encoding="utf-8")
                git("-C", tmp / "origin", "add", "file")
                git("-C", tmp / "origin", *who, "commit", "-q", "-m", word)
            git("clone", "-q", "--depth", "1", f"file://{tmp}/origin", tmp / "checkout")
            commit = git("-C", tmp / "checkout", "rev-parse", "HEAD")
            self.assertEqual("true", git("-C", tmp / "checkout", "rev-parse", "--is-shallow-repository"))
            self.assertIn('git clone -q --bare "$ROOT" "$work/repo.git"', SCRIPT.read_text(encoding="utf-8"))
            git("clone", "-q", "--bare", tmp / "checkout", tmp / "in/repo.git")

            # git's own switch for its tests: every repository is somebody else's.
            foreign = {**container, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
            with mock.patch.dict(os.environ, foreign, clear=True), mock.patch.object(trial, "IN", tmp / "in"), \
                    mock.patch.object(trial, "REPO", tmp / "repo"), mock.patch.object(trial, "GIT_PORT", port), \
                    mock.patch.object(trial, "GIT_HOST", "127.0.0.1"):
                trial.repository(commit)
                server = trial.served()
                self.addCleanup(server.wait, 30)
                self.addCleanup(server.terminate)
                lines = trial.the_way_to_it()
            self.assertEqual("two", (tmp / "repo/file").read_text(encoding="utf-8"))

            wrapper = (ROOT / "scripts/relay-agent-vm-build-guest.sh").read_text(encoding="utf-8")
            function = re.search(r"(?ms)^checkout\(\) \{.*?^\}\n", wrapper)[0]
            done = subprocess.run(["bash", "-c", f'set -euo pipefail\n{function}checkout "$@"', "bash", trial.URL, commit, str(tmp / "built")],
                                  env={**guest, **dict(line.split("=", 1) for line in lines)}, capture_output=True, text=True, timeout=60)
            self.assertEqual((0, ""), (done.returncode, done.stderr))
            self.assertEqual("two", (tmp / "built/file").read_text(encoding="utf-8"))


class TheMachine(unittest.TestCase):
    def test_the_disks_are_where_the_build_looks_for_them(self):
        """The names below /dev/disk/by-id come from `device_id`, on Proxmox as here."""
        argv = [str(one) for one in trial.command("build", "root", {"disks": [(3, "release", "raw")], "seed": "seed.iso"})]
        ids = re.findall(r"scsi-hd,\S*device_id=(drive-scsi[0-9])", " ".join(argv))
        self.assertEqual(["drive-scsi0", "drive-scsi3"], ids)
        wrapper = (ROOT / "scripts/relay-agent-vm-build-guest.sh").read_text(encoding="utf-8")
        self.assertIn("RELEASE_DEVICE:-$R/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi3}", wrapper)
        self.assertIn("-no-reboot", argv)
        self.assertIn("pc,accel=kvm", argv)
        self.assertNotIn("hostfwd", " ".join(argv), "nothing of the machine can be reached from outside")

    def test_the_time_of_ubuntus_archives_is_the_serial_of_the_disk_with_the_release(self):
        """As the template workspace gives it. The name of the disk stays, because it comes from `device_id`."""
        for disk, serial in (((3, "release", "raw"), None), ((3, "release", "raw", None), None), ((3, "release", "raw", "20261224T000000Z"), "20261224T000000Z")):
            argv = " ".join(map(str, trial.command("build", "root", {"disks": [disk], "seed": "seed.iso"})))
            self.assertEqual([serial] if serial else [], re.findall(r"\bserial=([^, ]+)", argv))
            self.assertRegex(argv, r"scsi-hd,bus=virtioscsi3\.0,channel=0,scsi-id=0,lun=3,drive=drive-scsi3,id=scsi3,device_id=drive-scsi3" +
                             (f",serial={serial} " if serial else " "))
        module = (ROOT / "kubernetes/infra/relay-agent-template/main.tf").read_text(encoding="utf-8")
        self.assertRegex(module, r'interface    = "scsi3"\n +serial       = var\.apt_snapshot == "none" \? null : var\.apt_snapshot\n')
        # What the trial gives, and what it expects back, are the commit's own site.yaml.
        code = TRIAL.read_text(encoding="utf-8")
        self.assertIn('snapshot = site["image"].get("apt_snapshot", job.NO_SNAPSHOT)\n', code)
        self.assertIn('disk = (3, release, "raw", None if snapshot == job.NO_SNAPSHOT else snapshot)\n', code)
        self.assertIn("build(job, settings, commit, snapshot, [disk], seed(commit), root)\n", code)

    def test_the_seed_is_the_roles_own_and_has_one_line_more(self):
        seed = loaded("relay_agent_vm_render_seed", TESTS / "render-seed.py")
        plain, more = (yaml.safe_load(seed.render(trial.URL, COMMIT, env)) for env in ((), ("GIT_CONFIG_COUNT=1", "B=2")))
        files = [{one["path"]: one for one in document.pop("write_files")} for document in (plain, more)]
        self.assertEqual(plain, more)
        env = [one.pop("/etc/relay-agent-vm-build/build.env")["content"].splitlines() for one in files]
        self.assertEqual(files[0], files[1])
        self.assertEqual(env[0] + ["GIT_CONFIG_COUNT=1", "B=2"], env[1])
        self.assertIn(f"RELAY_AGENT_BUILD_AILAB_COMMIT={COMMIT}", env[0])
        self.assertEqual((ROOT / "scripts/relay-agent-vm-build-guest.sh").read_bytes(),
                         base64.b64decode(files[0]["/usr/local/sbin/relay-agent-vm-build-guest"]["content"]))


class Started(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text(encoding="utf-8")
        self.code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))

    def test_the_container_gets_one_device_and_nothing_else(self):
        self.assertEqual(["/dev/kvm"], re.findall(r"--device[ =](\S+)", self.code))
        for flag in ("--cap-drop ALL", "--security-opt no-new-privileges", "--memory 7g", "--memory-swap 7g", "--cpus 4", "--rm"):
            self.assertIn(flag, self.code)
        for never in ("--privileged", "--cap-add", "--network", "--net", "--pid ", "--pid=", "--ipc", "--volume", " -v ", "--mount", "docker.sock", "--publish", " -p ",
                      "docker push", "docker commit", "docker save"):
            self.assertNotIn(never, self.code)
        dockerfile = (TESTS / "build-vm/Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^FROM \S+@sha256:[0-9a-f]{64}$")
        self.assertIn('ENTRYPOINT ["timeout", "--kill-after=30", "3000",', dockerfile)

    def test_a_cancelled_job_leaves_nothing_that_runs(self):
        self.assertRegex(self.code, r"while kill -0 .*\n +docker exec \"\$name\" touch /trial/alive [^\n]*\n +sleep 5\n")
        self.assertEqual("/trial/alive", trial.ALIVE.as_posix())
        self.assertLess(5 * 6, trial.UNWATCHED_SECONDS)

    DOCKER = """#!/bin/sh
for last; do :; done
case "$1" in
  build) : >"$LEFT/image $4" ;;
  create) [ ! -e "$LEFT/container $last" ] || exit 1; : >"$LEFT/container $last" ;;
  cp) [ -z "${HANG:-}" ] || { : >"$TMPDIR/copying"; sleep 60; } ;;
  start) rm "$LEFT/container $last"; echo started ;;
  rm) rm -f "$LEFT/container $last" ;;
  rmi) rm -f "$LEFT/image $last" ;;
esac
"""

    @unittest.skipUnless(os.name == "posix", "needs a shell")
    def test_what_a_killed_run_left_goes_with_the_next_one(self):
        """The script itself, in a repository of one commit. `docker` is a stand-in that keeps what was made. The first run is killed while it
        copies into a container that has not started: its own clean-up does not run then, and `--rm` removes no such container."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, left, script = Path(tmp) / "repo", Path(tmp) / "left", Path(tmp) / "repo" / SCRIPT.relative_to(ROOT)
            for directory in (script.parent, left, Path(tmp) / "bin", Path(tmp) / "tmp"):
                directory.mkdir(parents=True)
            script.write_text(self.text.replace("-c /dev/kvm", "-c /dev/null"), encoding="utf-8")
            (Path(tmp) / "rootfs.tar").write_text("a release", encoding="utf-8")
            (Path(tmp) / "bin/docker").write_text(self.DOCKER, encoding="utf-8")
            (Path(tmp) / "bin/docker").chmod(0o755)
            for argv in (("init", "-q"), ("add", "-A"), ("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-q", "-m", "x")):
                subprocess.run(["git", "-C", str(repo), *argv], check=True, timeout=60)
            env = {**os.environ, "PATH": f"{tmp}/bin:{os.environ['PATH']}", "LEFT": str(left), "TMPDIR": f"{tmp}/tmp",
                   "RELAY_GUEST_ROOTFS": f"{tmp}/rootfs.tar"}
            first = subprocess.Popen(["bash", str(script)], env={**env, "HANG": "1"}, start_new_session=True)
            for _ in range(300):
                if (Path(tmp) / "tmp/copying").exists():
                    break
                time.sleep(0.1)
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(30)
            self.assertEqual(["container", "image"], sorted(path.name.split()[0] for path in left.iterdir()))
            done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((0, "started\n", ""), (done.returncode, done.stdout, done.stderr))
            self.assertEqual([], list(left.iterdir()))

    @unittest.skipIf(os.name != "posix" or os.path.exists("/dev/kvm"), "needs a machine without /dev/kvm")
    def test_without_the_device_it_is_red_and_says_so(self):
        with tempfile.NamedTemporaryFile() as rootfs:
            done = subprocess.run(["bash", str(SCRIPT)], env={**os.environ, "RELAY_GUEST_ROOTFS": rootfs.name}, capture_output=True, text=True, timeout=60)
        self.assertEqual((1, "this machine has no /dev/kvm: nothing was tested. The check needs a machine that has it.\n"), (done.returncode, done.stdout))

    def test_the_workflow_starts_by_hand_and_holds_no_secret(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        self.assertEqual({"workflow_dispatch": None}, doc.get("on", doc.get(True)))
        self.assertEqual({"contents": "read"}, doc["permissions"])
        # One at a time for every branch, and the second one waits: the script has one name for its container.
        self.assertEqual({"group": "relay-agent-vm-build-trial", "cancel-in-progress": False}, doc["concurrency"])
        (one,) = doc["jobs"].values()
        self.assertLess(3000 / 60, one["timeout-minutes"], "the container's own end comes first")
        self.assertEqual("vm-boot", one["runs-on"], "the runners of the shared label have not all of them the memory")
        _, checkout, last = one["steps"]
        self.assertEqual({"persist-credentials": False}, checkout["with"])
        self.assertIn("bash ansible/roles/relay_agent_vm/tests/test-build-vm.sh", last["run"])
        for step in one["steps"]:
            self.assertFalse({"if", "continue-on-error", "env"} & set(step))
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for never in ("secrets", "upload-artifact", "docker push", "|| true"):
            self.assertNotIn(never, code)

    def test_some_runner_has_each_label_that_a_workflow_names(self):
        """A job whose label no runner has waits, and nothing turns red. Of every workflow, but only the labels that stand there as they
        are: the others come from a variable of the forge."""
        asked, given = {}, set()
        for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
            for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
                if "${{" not in str(job["runs-on"]):
                    for label in [job["runs-on"]] if isinstance(job["runs-on"], str) else job["runs-on"]:
                        asked.setdefault(label, set()).add(path.name)
        # The light pool's label stands in its role's defaults. That one file is named: a default of any role would count as a
        # runner even where no host uses the role.
        light = ROOT / "ansible/roles/gitea_light_runner/defaults/main.yml"
        for path in [*(ROOT / "ansible").glob("*_vars/**/*.yml"), light]:
            for labels in re.findall(r"(?m)^gitea_(?:runner_label|runner_extra_labels|light_label): *([^#\n]*)",
                                     path.read_text(encoding="utf-8")):
                given |= set(re.findall(r"[\w.-]+", labels))
        self.assertIn(WORKFLOW.name, asked["vm-boot"])
        self.assertEqual({}, {label: files for label, files in asked.items() if label not in given})

    @unittest.skipUnless(os.name == "posix" and os.path.exists("/dev/null"), "needs a shell and a character device")
    def test_the_first_step_refuses_a_runner_without_the_device_the_memory_or_the_disk(self):
        """The step's own words, with /dev/null in the place of the device, a file in that of /proc/meminfo, and a `df` that knows one
        directory: the one that Docker names."""
        (one,) = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
        step = one["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            memory, data = Path(tmp) / "meminfo", Path(tmp) / "data"
            data.mkdir()

            def said(device, available, disk="20480"):
                for name, says in (("docker", f'[ "$1" = info ] || exec echo 29.0.0; echo {data}; [ -e {data} ]'),
                                   ("df", f'[ "$*" = "--output=avail --block-size=1M {data}" ] && printf "  Avail\\n%7s\\n" "{disk}"')):
                    (Path(tmp) / name).write_text(f"#!/bin/sh\n{says}\n")
                    (Path(tmp) / name).chmod(0o755)
                memory.write_text(f"MemTotal:  25000000 kB\nMemFree:  99999999 kB\n{available}")
                run = step.replace("/proc/meminfo", str(memory)).replace("-c /dev/kvm", f"-c {device}")
                done = subprocess.run(["bash", "-c", run], env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                                      capture_output=True, text=True, timeout=30)
                return done.returncode, "REFUSED" in done.stdout, "Nothing was tested." in done.stdout
            self.assertEqual((0, False, False), said("/dev/null", f"MemAvailable: {9 * 1024 ** 2} kB\n"))
            self.assertEqual((1, True, True), said("/dev/null", f"MemAvailable: {9 * 1024 ** 2 - 1024} kB\n"))
            self.assertEqual((1, True, True), said("/dev/null", ""), "a machine that does not say it")
            self.assertEqual((1, True, True), said(f"{tmp}/kvm", f"MemAvailable: {20 * 1024 ** 2} kB\n"))
            for disk in ("20479", "0", ""):
                self.assertEqual((1, True, True), said("/dev/null", f"MemAvailable: {9 * 1024 ** 2} kB\n", disk), disk)
            data.rmdir()  # a job that talks to the Docker of another machine, or of the one around its own container
            data.write_text("", encoding="utf-8")
            self.assertEqual((1, True, True), said("/dev/null", f"MemAvailable: {9 * 1024 ** 2} kB\n"))
            data.unlink()  # and a Docker that does not answer: here `docker info` ends with 1
            self.assertEqual((1, True, True), said("/dev/null", f"MemAvailable: {9 * 1024 ** 2} kB\n"))


if __name__ == "__main__":
    unittest.main()
