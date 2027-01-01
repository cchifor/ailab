"""scripts/fleet-converge-daily.sh keeps the end of a run in its log, and the lines wherever they stand in the output that
say that a log shipper was not moved (role journal_ship) or that its password is not rendered (role pr_reviewer). The
script itself is run, with stand-ins for git and ansible-playbook.
"""
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
LINES = {"journal_ship": "the log shipper is left as it is", "pr_reviewer": "the log password is not rendered"}


class Daily(unittest.TestCase):
    def converge(self, said, status):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            (home / ".ailab-converge/repo/ansible").mkdir(parents=True)
            stub = home / ".local/bin"
            stub.mkdir(parents=True)
            (stub / "git").write_text("#!/bin/sh\nexit 0\n")
            (stub / "ansible-playbook").write_text(
                "#!/bin/sh\n[ $1 = reviewers.yml ] || exit 0\n%sseq -f 'line %%g.' 40\nexit %d\n" % (said, status))
            for program in stub.iterdir():
                program.chmod(0o755)
            done = subprocess.run(["bash", str(ROOT / "scripts/fleet-converge-daily.sh")], stdin=subprocess.DEVNULL,
                                  env=dict(HOME=tmp, PATH="%s:%s" % (stub, os.environ["PATH"])), timeout=60)
            return done.returncode, (home / ".ailab-converge/converge.log").read_text(encoding="utf-8")

    def test_the_lines_about_the_shipper_are_kept_and_the_status_is_the_runs(self):
        for line in LINES.values():
            for said, status in (("echo \"    - 'reviewer-1: %s (no gateway)'\"\n" % line, 0), ("", 0), ("", 4)):
                with self.subTest(line=line, said=said, status=status):
                    rc, log = self.converge(said, status)
                    self.assertEqual(rc, status)
                    self.assertEqual(log.count(line), 1 if said else 0)
                    self.assertIn("line 40.", log)
                    self.assertNotIn("line 34.", log)
                    self.assertEqual("CONVERGE FAILED (rc=%d)" % status in log, status != 0)

    def test_the_roles_say_those_lines(self):
        for (role, tasks), line in zip((("journal_ship", "main.yml"), ("pr_reviewer", "openbao.yml")), LINES.values()):
            said = [t["ansible.builtin.debug"]["msg"] for t in yaml.safe_load(
                (ROOT / "ansible/roles" / role / "tasks" / tasks).read_text(encoding="utf-8")) if "ansible.builtin.debug" in t]
            # Ansible folds a longer text over several lines, and then the words or the host's name are on another one.
            self.assertEqual([(line in msg[0], len(msg[0]) < 150) for msg in said], [(True, True)], role)


if __name__ == "__main__":
    unittest.main()
