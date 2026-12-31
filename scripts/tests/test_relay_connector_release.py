"""The connector release that the workers run: the pin in ansible/roles/relay_connector/defaults/main.yml and what
docs/runbooks/relay-connectors.md says of it are the same, and nothing in them is still open.

The binaries exist only once the release is made, so a pin that is prepared before it carries GAP in the place of its
commit and its hashes. The role refuses such a pin (tasks/validate.yml), and these tests are red until it is filled in.
The unit that a pin gets is in integration/test_relay_connectors.py. Stdlib + PyYAML, like the rest.
"""
import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
DEFAULTS = (REPO / "ansible/roles/relay_connector/defaults/main.yml").read_text(encoding="utf-8")
PIN = yaml.safe_load(DEFAULTS)["relay_connector_release"]
RUNBOOK = (REPO / "docs/runbooks/relay-connectors.md").read_text(encoding="utf-8")
# From the heading to the next release: the workers' release, and then the one to go back to.
CURRENT, PREVIOUS = re.split(r"(?m)^\*\*Relay v", RUNBOOK.split("## Release and inventory", 1)[1])[1:3]
# The release to go back to, value by value, as the defaults pinned it until this release. The next pin moves this one there.
ROLLBACK = {"version": "0.10.11",
            "Source": "12ea8d52cda75fe67519ffd700c5e43ea9116ef0",
            "Linux amd64 SHA-256": "a2a0b34104440a421781b43affbadee91db0a514c500fac429282b1269870a48",
            "Linux arm64 SHA-256": "13e9e4da9b4e5f6ea713d8933ad97d134b7c9b41c9ec078b8a7bc401bfa70d55"}


def table(text):
    """The first table of pins in `text`: {field: value}."""
    return dict(re.findall(r"(?m)^\| ([^|]+?) \| `?([^|`]+?)`? \|$", text.split("| Field | Pin |\n|---|---|\n", 1)[1].split("\n\n", 1)[0]))


class Release(unittest.TestCase):
    def test_the_pin_is_complete(self):
        self.assertRegex(PIN["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(set(PIN["sha256"]), {"amd64", "arm64"})
        for name, value, shape in [("sourceCommit", PIN["sourceCommit"], r"[0-9a-f]{40}"),
                                   *((arch, value, r"[0-9a-f]{64}") for arch, value in PIN["sha256"].items())]:
            with self.subTest(name=name):
                self.assertRegex(str(value), rf"^{shape}$", "still open")
        self.assertNotEqual(PIN["sha256"]["amd64"], PIN["sha256"]["arm64"])

    def test_nothing_about_the_pinned_release_is_still_open(self):
        for name, text in [("defaults/main.yml", DEFAULTS), ("the runbook", CURRENT)]:
            with self.subTest(name=name):
                self.assertEqual([line for line in text.splitlines() if "GAP" in line], [])

    def test_the_pin_is_the_first_release_of_the_runbook_or_the_one_to_go_back_to(self):
        """A way back is one change of the pin, to the values of the rollback release. The runbook stays as it is then,
        so that nothing but the pin holds the way back up. Half of one release and half of the other is refused."""
        found = [text for text in (CURRENT, PREVIOUS) if text.split("*", 1)[0] == PIN["version"]]
        self.assertEqual(len(found), 1, "the runbook has the pinned release neither first nor as the rollback target")
        self.assertEqual(table(found[0]), {"Source": PIN["sourceCommit"], "Linux amd64 SHA-256": PIN["sha256"]["amd64"],
                                           "Linux arm64 SHA-256": PIN["sha256"]["arm64"]})
        self.assertIn(f"relay-connector/v{PIN['version']}/relay-connector-linux-amd64", found[0])

    def test_the_release_to_go_back_to_has_its_own_values(self):
        """A rollback repins the runbook's values, and the defaults no longer hold them. A wrong one would show only at the
        moment when somebody needs the way back."""
        head = PREVIOUS.split("\n\n", 1)[0]
        self.assertIn("rollback target", head)
        self.assertIn(f"`{ROLLBACK['Source']}`", head)
        self.assertEqual({"version": PREVIOUS.split("*", 1)[0], **table(PREVIOUS)}, ROLLBACK)
        self.assertNotEqual(CURRENT.split("*", 1)[0], ROLLBACK["version"])


if __name__ == "__main__":
    unittest.main()
