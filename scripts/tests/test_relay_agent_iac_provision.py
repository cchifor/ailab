"""Runs scripts/tests/test-relay-agent-iac-provision.sh, the provision script against a stand-in for OpenBao, for script-tests,
which finds test_*.py only (relay issue 1051). The same script against a real OpenBao, in a container:
scripts/tests/test-openbao-relay-agent-iac-provision.sh.
"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("test-relay-agent-iac-provision.sh")


class Provision(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "run it directly: bash scripts/tests/test-relay-agent-iac-provision.sh")
    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_the_provision_script_against_the_stand_in_bao(self):
        out = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=600)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("test-relay-agent-iac-provision: OK", out.stdout)


if __name__ == "__main__":
    unittest.main()
