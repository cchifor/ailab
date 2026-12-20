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

    def test_fragmented_heartbeat_and_handoff(self):
        self.read.side_effect = [b"HEART", b"BEAT keys 99 hold.ready\n", alarm.FINAL["keys"].encode() + b"\n"]
        self.assertEqual(alarm.main(), 0)
        self.wait.assert_called_with([0], [], [], 10)

    def test_alarm_on_silence_replay_eof_trip_and_wrong_source(self):
        for fault in [b"", b"\aTRIP fault\n", b"HEARTBEAT keys 99\n", b"HEARTBEAT prom 100\n",
                      b"HEARTBEAT keys 80\n"]:
            self.read.side_effect = [b"HEARTBEAT keys 99\n", fault]
            self.assertEqual(alarm.main(), 2)
        self.wait.return_value = ([], [], [])
        self.assertEqual(alarm.main(), 2)
        self.assertEqual(self.errors.getvalue().count("\aTRIP"), 6)
