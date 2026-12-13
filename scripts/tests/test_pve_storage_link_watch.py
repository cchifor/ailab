"""pve_base storage_link_watch: the Thunderbolt storage-link TX wedge detector (ailab#2308), alert only.

Runs the role's real script (ansible/roles/pve_base/files/pve-storage-link-watch.sh) against a fake sysfs tree and
a fake `ping` on PATH, run after run, and renders the role's real units and defaults. Pinned here:

  * the wedge: link up with carrier, the ping sent but unanswered (exit 1), tx_packets flat and rx_packets moving for
    WEDGE_RUNS runs in a row sets pve_storage_link_wedged (and says so once in the journal, at err priority under
    systemd); a moving tx, an answered ping, a ping that could not send (exit 2: no address or route), a link that
    is down, or rx flat too (the NAS silent as well) is not the wedge;
  * a run without a usable previous sample (the first one, a re-created interface, a counter that went backwards,
    an unreadable counter) publishes no deltas and ends a streak;
  * a state file that cannot be written takes the old one with it (so no run compares with a stale sample again and
    again) and is published as pve_storage_link_state_write_ok 0, which the Unhealthy alert and the fallback read;
  * the ping goes out once per run, bound to the interface, BEFORE the counters are read (so a healthy link's own
    ping always moves tx), and not at all when the interface is missing;
  * ALERT ONLY: nothing in the script, the unit or the tasks changes the link;
  * the textfile: HELP/TYPE for every family, one rename, 0644; a bad setting exits 1 without writing;
  * the role: on for the inventory's storage_role tb hosts (ai-node1/2) with their interface and NAS address, off on
    ai-node3; the marker is written and removed; every pve_storage_link metric the alert rules read is one the
    script or the role writes, and the runbook section the alerts and the journal name exists.

    python3 -m unittest discover -s scripts/tests -p "test_pve_storage_link_watch.py" -v
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/pve_base"
SCRIPT = ROLE / "files/pve-storage-link-watch.sh"
RULES = ROOT / "kubernetes/apps/infrastructure/monitoring/pve-storage-link-rules.yaml"
RUNBOOK = ROOT / "docs/runbooks/qnap-storage-setup.md"
RUNBOOK_SECTION = "13. Thunderbolt TX wedge"
BASH = shutil.which("bash")
MV = shutil.which("mv")

L = '{iface="thunderbolt0",peer="10.55.0.254"}'

# The fake ping: records its arguments, exits with the code in $PING_RC, and when $PING_SENDS holds 1 counts its
# packet in the fake tx_packets (a healthy driver does; the wedged one did not).
FAKE_PING = r"""#!/bin/bash
echo "$*" >> "$PING_CALLS"
if [ "$(cat "$PING_SENDS" 2>/dev/null)" = 1 ]; then
  f="$PING_TX"; n=$(cat "$f"); echo $((n + 1)) > "$f"
fi
exit "$(cat "$PING_RC")"
"""

# The fake mv: fails the rename onto the state file while $MV_FAIL exists, and hands everything else to the real mv.
FAKE_MV = r"""#!/bin/bash
last="${@: -1}"
if [ -f "$MV_FAIL" ] && [ "${last##*/}" = state ]; then exit 1; fi
exec "$REAL_MV" "$@"
"""


class Link:
    """A fake /sys/class/net/<iface> and a fake ping, and the script run against them."""

    def __init__(self, test, tmp):
        self.t = test
        self.tmp = tmp
        self.sys = tmp / "sys"
        self.dev = self.sys / "thunderbolt0"
        (self.dev / "statistics").mkdir(parents=True)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in (("ping", FAKE_PING), ("mv", FAKE_MV)):
            (self.bin / name).write_text(body, encoding="utf-8", newline="\n")
            os.chmod(self.bin / name, 0o755)
        self.out = tmp / "textfile"
        self.out.mkdir()
        self.state = tmp / "run"
        self.now = 1795160000
        self.set(operstate="up", carrier="1", ifindex="7", tx=1000, rx=5000)
        self.ping(rc=0, sends=True)

    def write(self, name, value):
        p = self.dev / name
        if value is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(f"{value}\n", encoding="utf-8", newline="\n")

    def set(self, **kv):
        for k, v in kv.items():
            self.write(f"statistics/{k}_packets" if k in ("tx", "rx") else k, v)

    def add(self, tx=0, rx=0):
        for k, d in (("tx", tx), ("rx", rx)):
            if d:  # a counter left alone may hold garbage on purpose
                p = self.dev / f"statistics/{k}_packets"
                p.write_text(f"{int(p.read_text()) + d}\n", encoding="utf-8", newline="\n")

    def ping(self, rc, sends):
        (self.tmp / "ping_rc").write_text(str(rc), encoding="utf-8")
        (self.tmp / "ping_sends").write_text("1" if sends else "0", encoding="utf-8")

    def env(self, **extra):
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                   PVE_STORAGE_LINK_IFACE="thunderbolt0", PVE_STORAGE_LINK_PEER="10.55.0.254",
                   PVE_STORAGE_LINK_WEDGE_RUNS="3", PVE_STORAGE_LINK_PING_TIMEOUT_S="2",
                   PVE_STORAGE_LINK_TEXTFILE_DIR=str(self.out), PVE_STORAGE_LINK_STATE_DIR=str(self.state),
                   PVE_STORAGE_LINK_SYSFS=str(self.sys), PVE_STORAGE_LINK_NOW=str(self.now),
                   PING_CALLS=str(self.tmp / "ping_calls"), PING_RC=str(self.tmp / "ping_rc"),
                   PING_SENDS=str(self.tmp / "ping_sends"), PING_TX=str(self.dev / "statistics/tx_packets"),
                   MV_FAIL=str(self.tmp / "mv_fail"), REAL_MV=MV)
        env.pop("JOURNAL_STREAM", None)  # set on a runner started by systemd; the prefix is tested on purpose below
        env.update(extra)
        return env

    def run(self, step=30, expect_rc=0, **extra):
        """One run, `step` seconds after the previous one. Returns the samples; the journal is in self.log."""
        self.now += step
        r = subprocess.run([BASH, str(SCRIPT)], env=self.env(**extra), capture_output=True, text=True)
        self.t.assertEqual(expect_rc, r.returncode, r.stdout + r.stderr)
        self.t.assertEqual("", r.stderr, "everything is said on stdout (the journal)")
        self.log = r.stdout
        if expect_rc:
            return None
        self.text = (self.out / "pve_storage_link.prom").read_text(encoding="utf-8")
        return dict(re.findall(r"^([a-z_]+(?:\{[^}]*\})?) (\S+)$", self.text, re.M))

    def ping_calls(self):
        p = self.tmp / "ping_calls"
        return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

    # The three kinds of run, as the counters see them.
    def healthy(self, **kw):
        self.ping(rc=0, sends=True)
        self.add(tx=4500, rx=4200)
        return self.run(**kw)

    def wedged(self, rx=12, **kw):
        self.ping(rc=1, sends=False)
        self.add(tx=0, rx=rx)
        return self.run(**kw)


class Script(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.link = Link(self, self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_healthy_link(self):
        s = self.link.run()
        self.assertEqual("1", s["pve_storage_link_present" + L])
        self.assertEqual("1", s["pve_storage_link_up" + L])
        self.assertEqual("1", s["pve_storage_link_ping_ok" + L])
        self.assertEqual("0", s["pve_storage_link_wedged" + L])
        self.assertEqual("0", s["pve_storage_link_tx_stuck_runs" + L])
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s, "the first run has nothing to compare with")
        self.assertEqual("0", s["pve_storage_link_read_errors"])
        self.assertEqual("1", s["pve_storage_link_state_write_ok"])
        self.assertEqual(str(self.link.now), s["pve_storage_link_watch_timestamp_seconds"])
        self.assertEqual("pve-storage-link-watch: watching thunderbolt0 -> 10.55.0.254: up, ping ok\n", self.link.log)
        s = self.link.healthy()
        self.assertEqual("4501", s["pve_storage_link_tx_packets_delta" + L], "4500 + the run's own ping")
        self.assertEqual("4200", s["pve_storage_link_rx_packets_delta" + L])
        self.assertEqual("30", s["pve_storage_link_interval_seconds" + L])
        self.assertEqual("0", s["pve_storage_link_wedged" + L])
        self.assertEqual("", self.link.log, "a healthy run says nothing")

    def test_the_ping_is_bound_to_the_link_and_goes_out_before_the_counters_are_read(self):
        self.link.ping(rc=1, sends=False)  # the first run's ping moves nothing
        self.link.run()
        self.assertEqual(["-n -q -c 1 -W 2 -I thunderbolt0 10.55.0.254"], self.link.ping_calls())
        # Only this run's own ping moves tx in this window: it was counted, so the counters were read after it.
        self.link.ping(rc=0, sends=True)
        s = self.link.run()
        self.assertEqual("1", s["pve_storage_link_tx_packets_delta" + L])
        self.assertEqual("0", s["pve_storage_link_tx_stuck_runs" + L])
        self.assertEqual(2, len(self.link.ping_calls()), "one ping per run")

    def test_the_wedge(self):
        self.link.run()
        self.link.healthy()
        s = self.link.wedged()
        self.assertEqual(("1", "0", "0", "12"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L],
                                                 s["pve_storage_link_tx_packets_delta" + L],
                                                 s["pve_storage_link_rx_packets_delta" + L]))
        self.assertEqual("1", s["pve_storage_link_up" + L], "the link still says up")
        self.assertEqual("0", s["pve_storage_link_ping_ok" + L])
        self.assertIn("ping thunderbolt0 -> 10.55.0.254 failed: sent, no reply (ping exit 1)", self.link.log)
        self.assertIn("thunderbolt0 is up but sent nothing in the last 30s while the ping to 10.55.0.254 got no reply (rx +12); "
                      "wedge after 3 such runs in a row", self.link.log)
        s = self.link.wedged()
        self.assertEqual(("2", "0"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))
        self.assertEqual("", self.link.log, "nothing new to say mid-streak")
        s = self.link.wedged()
        self.assertEqual(("3", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))
        self.assertIn('TX WEDGE on thunderbolt0 -> 10.55.0.254: up with carrier, tx_packets flat for 3 runs while '
                      'rx_packets moved +36, ping unanswered. Nothing was changed (alert only). Manual fix and the read-only '
                      'iSCSI sweep: docs/runbooks/qnap-storage-setup.md "13. Thunderbolt TX wedge"', self.link.log)
        s = self.link.wedged()
        self.assertEqual(("4", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))
        self.assertEqual("", self.link.log, "the wedge is said once, not every 30 s")
        # The operator bounces the link: it comes back and transmits.
        s = self.link.healthy()
        self.assertEqual(("0", "0", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L],
                                           s["pve_storage_link_ping_ok" + L]))
        self.assertIn("ping thunderbolt0 -> 10.55.0.254 answers again", self.link.log)
        self.assertIn("TX wedge on thunderbolt0 -> 10.55.0.254 is over", self.link.log)
        self.assertIn("read-only iSCSI remounts", self.link.log)

    def test_the_journal_priority_under_systemd(self):
        self.link.run()
        for _ in range(3):
            self.link.wedged(JOURNAL_STREAM="8:12345")
        self.assertTrue(self.link.log.startswith("<3>pve-storage-link-watch: TX WEDGE on "), self.link.log)

    def test_one_quiet_rx_window_does_not_break_the_streak(self):
        self.link.run()
        self.link.wedged(rx=0)
        self.link.wedged(rx=0)
        s = self.link.wedged(rx=3)
        self.assertEqual(("3", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))

    def test_rx_flat_too_is_not_the_wedge(self):
        self.link.run()
        for _ in range(4):
            s = self.link.wedged(rx=0)
            if s["pve_storage_link_tx_stuck_runs" + L] == "3":
                self.assertIn("neither sent nor received for 3 runs and the ping got no reply: not the TX-wedge signature",
                              self.link.log)
        self.assertEqual(("4", "0"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))

    def test_not_stuck_when_tx_moves_or_the_ping_answers(self):
        self.link.run()
        for _ in range(4):  # the NAS does not answer, but the host transmits: not a TX wedge
            self.link.ping(rc=1, sends=True)
            self.link.add(rx=10)
            s = self.link.run()
            self.assertEqual(("0", "0"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))
        for _ in range(4):  # an answered ping is never stuck, whatever the counters say
            self.link.ping(rc=0, sends=False)
            self.link.add(rx=10)
            s = self.link.run()
            self.assertEqual(("0", "0"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]))

    def test_a_ping_that_could_not_send_is_never_a_wedge(self):
        # thunderbolt0 up with carrier but no IPv4 address yet (before tb-link.timer's ifup): ping exits 2 (connect:
        # Network is unreachable), nothing is sent, tx stays flat, and the NAS's ARP broadcasts keep rx moving.
        self.link.run()
        self.link.ping(rc=2, sends=False)
        for i in range(8):
            self.link.add(rx=12)
            s = self.link.run()
            self.assertEqual(("0", "0", "0", "0"), (s["pve_storage_link_tx_packets_delta" + L],
                                                    s["pve_storage_link_tx_stuck_runs" + L],
                                                    s["pve_storage_link_wedged" + L], s["pve_storage_link_ping_ok" + L]))
            if i == 0:
                self.assertIn("ping thunderbolt0 -> 10.55.0.254 could not send (ping exit 2; no IPv4 address or route on "
                              "thunderbolt0?): a flat tx proves nothing then, so these runs do not count towards a wedge",
                              self.link.log)
            else:
                self.assertEqual("", self.link.log, "said once, not every 30 s")
        # The address is back but the link is wedged (exit 1): the streak starts there.
        for n in (1, 2, 3):
            s = self.link.wedged()
            self.assertEqual(str(n), s["pve_storage_link_tx_stuck_runs" + L])
            if n == 1:
                self.assertIn("ping thunderbolt0 -> 10.55.0.254 failed: sent, no reply (ping exit 1)", self.link.log)
        self.assertEqual("1", s["pve_storage_link_wedged" + L])

    def test_a_ping_that_does_not_run_is_an_unhealthy_detector_not_a_verdict(self):
        # timeout's 124 (ping hung past -W) and 127 (no ping binary): the run probed nothing. Unlike exit 2 this is the
        # detector's own failure, so probe_ok goes 0 (the Unhealthy alert, and the netdev fallback is not muted).
        s = self.link.healthy()
        self.assertEqual("1", s["pve_storage_link_probe_ok"])
        for rc in (124, 127):
            self.link.ping(rc=rc, sends=False)
            for i in range(4):
                self.link.add(rx=12)
                s = self.link.run()
                self.assertEqual(("0", "0", "0"), (s["pve_storage_link_probe_ok"], s["pve_storage_link_tx_stuck_runs" + L],
                                                   s["pve_storage_link_wedged" + L]))
                self.assertEqual("0", s["pve_storage_link_read_errors"])
                self.assertEqual("1", s["pve_storage_link_state_write_ok"])
                if i == 0:
                    self.assertIn(f"ping thunderbolt0 -> 10.55.0.254 did not run (exit {rc}: 124 = hung past its timeout, "
                                  "126/127 = not runnable or missing): the detector cannot judge the link (probe_ok 0)",
                                  self.link.log)
                else:
                    self.assertEqual("", self.link.log, "said once, not every 30 s")
        # ping's own verdicts all keep probe_ok 1: exit 2 (could not send), exit 1 (the wedge's), exit 0.
        for rc in (2, 1, 0):
            self.link.ping(rc=rc, sends=rc == 0)
            self.link.add(tx=4500 if rc == 0 else 0, rx=12)
            self.assertEqual("1", self.link.run()["pve_storage_link_probe_ok"], rc)

    def test_a_link_that_is_down_is_not_wedged(self):
        self.link.run()
        self.link.set(operstate="down")
        self.link.write("carrier", None)  # the kernel refuses the read (EINVAL) on a down link; same to the script
        for _ in range(4):
            s = self.link.wedged()
        self.assertEqual(("0", "0", "0"), (s["pve_storage_link_up" + L], s["pve_storage_link_tx_stuck_runs" + L],
                                           s["pve_storage_link_wedged" + L]))
        self.assertEqual("0", s["pve_storage_link_read_errors"], "no carrier on a down link is not a read error")
        self.link.set(operstate="up")
        self.link.write("carrier", "0")
        s = self.link.wedged()
        self.assertEqual("0", s["pve_storage_link_up" + L], "up without carrier is not up")

    def test_link_transitions_are_logged(self):
        self.link.run()
        self.link.set(operstate="lowerlayerdown", carrier="0")
        self.link.wedged()
        self.assertIn("thunderbolt0 is not up (operstate 'lowerlayerdown', carrier 0)", self.link.log)
        self.link.set(operstate="up", carrier="1")
        self.link.healthy()
        self.assertIn("thunderbolt0 is up", self.link.log)

    def test_a_missing_interface(self):
        self.link.run()
        shutil.rmtree(self.link.dev)
        s = self.link.run()
        self.assertEqual(("0", "0", "0", "0"), (s["pve_storage_link_present" + L], s["pve_storage_link_up" + L],
                                                s["pve_storage_link_ping_ok" + L], s["pve_storage_link_wedged" + L]))
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        self.assertEqual("0", s["pve_storage_link_read_errors"])
        self.assertEqual(1, len(self.link.ping_calls()), "no ping through an interface that is not there")
        self.assertIn(f"thunderbolt0 is not in {self.link.sys}: no storage link", self.link.log)

    def test_no_usable_previous_sample_ends_a_streak(self):
        self.link.run()
        self.link.wedged()
        s = self.link.wedged()
        self.assertEqual("2", s["pve_storage_link_tx_stuck_runs" + L])
        self.link.set(ifindex="9")  # the interface was re-created (a re-plug): its counters start again
        s = self.link.wedged()
        self.assertEqual("0", s["pve_storage_link_tx_stuck_runs" + L])
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        self.link.wedged()
        self.link.wedged()
        self.link.set(tx=10)  # a counter that went backwards
        s = self.link.wedged()
        self.assertEqual("0", s["pve_storage_link_tx_stuck_runs" + L])
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        s = self.link.wedged()
        self.assertEqual("1", s["pve_storage_link_tx_stuck_runs" + L], "the next run compares with the new counters")

    def test_an_unreadable_counter_is_a_read_error_and_no_baseline(self):
        self.link.run()
        self.link.set(tx="garbage")
        s = self.link.wedged()
        self.assertEqual("1", s["pve_storage_link_read_errors"])
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        self.assertEqual("0", s["pve_storage_link_tx_stuck_runs" + L])
        self.assertIn("/statistics/tx_packets (got 'garbage')", self.link.log)
        self.link.set(tx=2000)
        s = self.link.wedged()
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s, "the unreadable run left no tx to compare with")
        s = self.link.wedged()
        self.assertEqual("1", s["pve_storage_link_tx_stuck_runs" + L])

    def test_a_garbled_state_file_is_ignored(self):
        self.link.state.mkdir()
        (self.link.state / "state").write_text("tx $(touch /tmp/x)\nrx -5\n; rm -rf /\nwedged one\n", encoding="utf-8")
        s = self.link.wedged()
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        self.assertEqual("0", s["pve_storage_link_wedged" + L])
        state = (self.link.state / "state").read_text(encoding="utf-8")
        self.assertIn("tx 1000\n", state)
        self.assertIn("ifindex 7\n", state)

    def test_a_failed_state_write_drops_the_old_state_and_says_so(self):
        self.link.run()
        self.link.wedged()
        s = self.link.wedged()
        self.assertEqual(("2", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_state_write_ok"]))
        (self.tmp / "mv_fail").write_text("", encoding="utf-8")
        s = self.link.wedged()
        self.assertEqual(("3", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L]),
                         "this run's own verdict still stands")
        self.assertEqual("0", s["pve_storage_link_state_write_ok"])
        self.assertFalse((self.link.state / "state").exists(), "the old state must not be compared with again")
        self.assertEqual([], [p.name for p in self.link.state.iterdir()], "no temp file left behind")
        self.assertIn(f"cannot write {self.link.state}/state: removed the old one, so the next run has no previous "
                      "sample", self.link.log)
        s = self.link.wedged()  # still failing: no previous sample, so no deltas and no streak
        self.assertEqual(("0", "0", "0"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_wedged" + L],
                                           s["pve_storage_link_state_write_ok"]))
        self.assertNotIn("pve_storage_link_tx_packets_delta" + L, s)
        (self.tmp / "mv_fail").unlink()
        s = self.link.wedged()  # saved again, but nothing to compare with yet
        self.assertEqual(("0", "1"), (s["pve_storage_link_tx_stuck_runs" + L], s["pve_storage_link_state_write_ok"]))
        s = self.link.wedged()
        self.assertEqual("1", s["pve_storage_link_tx_stuck_runs" + L], "a new streak starts from the new baseline")

    def test_bad_settings_exit_without_writing(self):
        for var, value in (("PVE_STORAGE_LINK_IFACE", "thunder bolt0"), ("PVE_STORAGE_LINK_IFACE", "a" * 16),
                           ("PVE_STORAGE_LINK_PEER", "nas.local"), ("PVE_STORAGE_LINK_WEDGE_RUNS", "0"),
                           ("PVE_STORAGE_LINK_PING_TIMEOUT_S", "2s")):
            self.link.run(expect_rc=1, **{var: value})
            self.assertIn(var, self.link.log)
            self.assertFalse((self.link.out / "pve_storage_link.prom").exists())
        self.assertEqual([], self.link.ping_calls())

    def test_the_file(self):
        self.link.run()
        s = self.link.healthy()
        self.assertEqual(["pve_storage_link.prom"], sorted(p.name for p in self.link.out.iterdir()), "one rename")
        if os.name == "posix":
            self.assertEqual(0o644, (self.link.out / "pve_storage_link.prom").stat().st_mode & 0o777)
        families = set(re.findall(r"^([a-z_]+)(?:\{| )", self.link.text, re.M))
        self.assertEqual(12, len(families))
        for f in families:
            self.assertEqual(1, self.link.text.count(f"# HELP {f} "), f)
            self.assertEqual(1, self.link.text.count(f"# TYPE {f} gauge"), f)
        self.assertEqual(len(s), len(families), "one sample per family")


class AlertOnly(unittest.TestCase):
    """The owner chose alert only: nothing installed here may change the link."""

    CHANGES_THE_LINK = re.compile(r"\bip\s+(-\S+\s+)*(link|addr|address|route)\b|\bif(up|down|reload|query)\b|"
                                  r"\bethtool\s+-[sKA]\b|\bnmcli\b|>\s*\S*/sys/")

    def code_lines(self, path):
        return [ln for ln in path.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#")]

    def test_nothing_changes_the_link(self):
        for path in (SCRIPT, ROLE / "templates/pve-storage-link-watch.service.j2",
                     ROLE / "templates/pve-storage-link-watch.timer.j2", ROLE / "tasks/storage_link_watch.yml"):
            for ln in self.code_lines(path):
                self.assertIsNone(self.CHANGES_THE_LINK.search(ln), f"{path.name}: {ln}")

    def test_the_guard_would_catch_a_bounce(self):
        for ln in ("ip link set thunderbolt0 down", "/sbin/ip -4 addr flush dev thunderbolt0", "ifdown thunderbolt0",
                   "ifreload -a", "echo 0 > /sys/class/net/thunderbolt0/carrier"):
            self.assertIsNotNone(self.CHANGES_THE_LINK.search(ln), ln)


def inventory_hosts():
    inv = yaml.safe_load((ROOT / "inventory/hosts.yml").read_text(encoding="utf-8"))["all"]
    group = inv["children"]["pve_nodes"]
    for name, hv in group["hosts"].items():
        yield name, {**inv.get("vars", {}), **group.get("vars", {}), **hv}


class RoleWiring(unittest.TestCase):
    def setUp(self):
        self.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)

    def var(self, name, hostvars):
        return self.env.from_string(str(self.defaults[name])).render(**hostvars)

    def render(self, name, **v):
        return self.env.from_string((ROLE / "templates" / name).read_text(encoding="utf-8")).render(**v)

    def test_on_for_the_thunderbolt_hosts_only(self):
        on = {}
        for host, hv in inventory_hosts():
            if self.var("pve_storage_link_watch_enabled", hv) == "True":
                on[host] = (self.var("pve_storage_link_watch_iface", hv), self.var("pve_storage_link_watch_peer", hv))
            else:
                self.assertEqual("False", self.var("pve_storage_link_watch_enabled", hv), host)
        self.assertEqual({"ai-node1": ("thunderbolt0", "10.55.0.254"), "ai-node2": ("thunderbolt0", "10.55.0.254")}, on)

    def test_the_defaults(self):
        self.assertEqual(3, self.defaults["pve_storage_link_watch_wedge_runs"])
        self.assertEqual(2, self.defaults["pve_storage_link_watch_ping_timeout_s"])
        self.assertEqual("/var/lib/prometheus/node-exporter", self.defaults["pve_storage_link_watch_textfile_dir"])

    def test_the_role_writes_and_removes_the_enabled_marker(self):
        tasks = (ROLE / "tasks/storage_link_watch.yml").read_text(encoding="utf-8")
        self.assertEqual(2, tasks.count("pve_storage_link_watch_enabled.prom"), "written when on, removed when off")
        self.assertIn("pve_storage_link_watch_enabled 1", tasks)
        self.assertIn("pve_storage_link.prom", tasks)
        main = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        self.assertIn("ansible.builtin.import_tasks: storage_link_watch.yml", main)

    def test_the_units(self):
        svc = self.render("pve-storage-link-watch.service.j2", pve_storage_link_watch_iface="thunderbolt0",
                          pve_storage_link_watch_peer="10.55.0.254", pve_storage_link_watch_wedge_runs=3,
                          pve_storage_link_watch_ping_timeout_s=2,
                          pve_storage_link_watch_textfile_dir="/var/lib/prometheus/node-exporter")
        for line in ("Environment=PVE_STORAGE_LINK_IFACE=thunderbolt0", "Environment=PVE_STORAGE_LINK_PEER=10.55.0.254",
                     "Environment=PVE_STORAGE_LINK_WEDGE_RUNS=3", "Environment=PVE_STORAGE_LINK_PING_TIMEOUT_S=2",
                     "Environment=PVE_STORAGE_LINK_TEXTFILE_DIR=/var/lib/prometheus/node-exporter",
                     "Environment=PVE_STORAGE_LINK_STATE_DIR=/run/pve-storage-link-watch",
                     "ExecStart=/usr/local/sbin/pve-storage-link-watch", "RuntimeDirectory=pve-storage-link-watch",
                     "RuntimeDirectoryPreserve=yes", "ReadWritePaths=/var/lib/prometheus/node-exporter"):
            self.assertIn(line + "\n", svc)
        self.assertNotIn("PrivateNetwork=", svc, "the ping must leave through the host's own link")
        tmr = self.render("pve-storage-link-watch.timer.j2")
        self.assertIn("OnUnitActiveSec=30s\n", tmr)
        self.assertIn("AccuracySec=1s\n", tmr, "the default (1 min) would make it a 1-min timer")
        self.assertIn("WantedBy=timers.target", tmr)


class RulesAndRunbook(unittest.TestCase):
    def setUp(self):
        self.rules = RULES.read_text(encoding="utf-8")

    def test_every_metric_the_rules_read_is_written(self):
        written = set(re.findall(r"\bmetric (pve_storage_link_[a-z_]+) ", SCRIPT.read_text(encoding="utf-8")))
        written.add("pve_storage_link_watch_enabled")  # the role's marker
        read = set(re.findall(r"\b(pve_storage_link_[a-z_]+)\{", self.rules))
        self.assertTrue(read)
        self.assertLessEqual(read, written)

    def test_the_runbook_section_exists_and_is_the_one_named(self):
        self.assertIn(f"\n## {RUNBOOK_SECTION}", RUNBOOK.read_text(encoding="utf-8"))
        self.assertIn(f'\\"{RUNBOOK_SECTION}\\"', self.rules)
        self.assertIn(f'\\"{RUNBOOK_SECTION}\\"', SCRIPT.read_text(encoding="utf-8"))
        self.assertIn(f'"{RUNBOOK_SECTION}"', (ROLE / "defaults/main.yml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
