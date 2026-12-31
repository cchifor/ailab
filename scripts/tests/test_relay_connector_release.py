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
# From the heading to the next release: the release that is pinned, and then the one to go back to.
CURRENT, PREVIOUS = re.split(r"(?m)^\*\*Relay v", RUNBOOK.split("## Release and inventory", 1)[1])[1:3]
FIELDS = {"Source": r"[0-9a-f]{40}", "Linux amd64 SHA-256": r"[0-9a-f]{64}", "Linux arm64 SHA-256": r"[0-9a-f]{64}"}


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

    def test_the_runbook_names_the_pinned_release_first(self):
        self.assertEqual(CURRENT.split("*", 1)[0], PIN["version"])
        self.assertEqual(table(CURRENT), {"Source": PIN["sourceCommit"], "Linux amd64 SHA-256": PIN["sha256"]["amd64"],
                                          "Linux arm64 SHA-256": PIN["sha256"]["arm64"]})
        self.assertIn(f"relay-connector/v{PIN['version']}/relay-connector-linux-amd64", CURRENT)

    def test_the_release_to_go_back_to_is_whole(self):
        """A rollback repins these values, so they have to be there: the defaults no longer hold them."""
        self.assertIn("rollback target", PREVIOUS.split("\n\n", 1)[0])
        self.assertNotEqual(PREVIOUS.split("*", 1)[0], PIN["version"])
        pins = table(PREVIOUS)
        self.assertEqual(set(pins), set(FIELDS))
        for field, shape in FIELDS.items():
            with self.subTest(field=field):
                self.assertRegex(pins[field], rf"^{shape}$")
                self.assertNotEqual(pins[field], table(CURRENT)[field])


if __name__ == "__main__":
    unittest.main()
