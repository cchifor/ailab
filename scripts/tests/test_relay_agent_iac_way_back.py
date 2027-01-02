"""A merge that changes the OpenBao provision Job has a way back: one revert (relay issue 1051).

The Job refuses a policy whose form it does not know, and a revert brings back the Job that is on main now
(kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml, "THE MAINTENANCE RULE"). So that one has to know what the Job of
this commit writes, and to write its own form over it. Here both run on one vault, the stand-in of
scripts/tests/test-relay-agent-iac-provision.sh: first the Job of this commit, then the one of origin/main. After that every policy and
login that main's Job writes is as it writes it on a new vault. A policy or a login that main's Job does not know stays, and the
operator removes it (docs/runbooks/relay-agent-applier.md, "Teardown", says so of the VM agent's).

It is a module of its own because it asks the history: scripts/tests/relay_agent_path_of_merges.py runs such a test after every
merge, and the tests of the Job itself take over a minute. Those show that the comparison turns red, with former Jobs that leave
something as it is (scenario 11 of that script).
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JOB = "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"
SCRIPT = Path(__file__).with_name("test-relay-agent-iac-provision.sh")
ADVICE = """
A revert of this change would bring back a Job that stops at the vault as this change leaves it, or that does not set back what it
writes itself. In the first case name the new form of the policy, as the fourth argument of `guard`, in a pull request of its own that is
merged before this one. If main has gone on since this branch was cut, take main in first.
"""
NO_MAIN = f"""
This clone has no refs/remotes/origin/main with {JOB}, and without main's Job nothing is known of the way back. So this is a failure and
no skip. CI has it: .gitea/workflows/script-tests.yaml checks out with `fetch-depth: 0`, which brings every branch and its history.
In another clone: git fetch origin main
"""


class WayBack(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the stand-in is a shell script")
    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_the_job_of_main_brings_back_the_vault_that_the_job_of_this_commit_leaves(self):
        main = subprocess.run(["git", "-C", str(ROOT), "show", f"refs/remotes/origin/main:{JOB}"], capture_output=True)
        self.assertEqual(main.returncode, 0, NO_MAIN + main.stderr.decode(errors="replace"))
        if main.stdout == (ROOT / JOB).read_bytes():
            return  # the Job does not change, and the stand-in test runs it twice on one vault
        with tempfile.TemporaryDirectory(prefix="relay-agent-way-back-") as tmp:
            before = Path(tmp) / "main.yaml"
            before.write_bytes(main.stdout)
            out = subprocess.run(["bash", str(SCRIPT), "back", str(before)], capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr + ADVICE)
        self.assertIn("test-relay-agent-iac-provision: OK, the way back is open", out.stdout)


if __name__ == "__main__":
    unittest.main()
