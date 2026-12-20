import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import cap_deadman as alarm


class AlarmTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch("sys.argv", ["alarm", "keys"]))
        self.enterContext(patch.object(alarm.time, "time", return_value=100))
        self.wait = self.enterContext(patch.object(alarm.select, "select", return_value=([0], [], [])))
        self.read = self.enterContext(patch.object(alarm.os, "read"))

    def test_no_quiet_final_during_hold(self):
        self.read.side_effect = [b"HEARTBEAT keys 98 legacy.drained\nHEARTBEAT keys 98.5 hold.start\n"
                                 b"HEARTBEAT keys 99 hold.ready\n", alarm.FINAL["keys"].encode() + b"\n"]
        self.assertEqual(alarm.main(), 2)
        self.assertIn("\aTRIP", self.errors.getvalue())

    def test_fragmented_heartbeat_and_handoff(self):
        for source in alarm.FINAL:
            beats = [f"HEARTBEAT {source} {98 + i / 4} {phase}\n".encode()
                     for i, phase in enumerate(alarm.MARKERS)]
            self.read.side_effect = [beats[0][:5], beats[0][5:], *beats[1:],
                                     alarm.FINAL[source].encode() + b"\n"]
            with patch("sys.argv", ["alarm", source]):
                self.assertEqual(alarm.main(), 0)
            self.assertIn("\aFINAL " + source, self.errors.getvalue())
            self.wait.assert_called_with([0], [], [], alarm.LIMITS[source] - 0.25)

    def test_alarm_on_silence_replay_eof_trip_and_wrong_source(self):
        for fault in [b"", b"\aTRIP fault\n", b"HEARTBEAT keys 99 legacy\n", b"HEARTBEAT prom 100 legacy\n",
                      b"HEARTBEAT keys 80 legacy\n"]:
            self.read.side_effect = [b"HEARTBEAT keys 99 legacy\n", fault]
            self.assertEqual(alarm.main(), 2)
        self.wait.return_value = ([], [], [])
        self.assertEqual(alarm.main(), 2)
        self.assertEqual(self.errors.getvalue().count("\aTRIP"), 6)
