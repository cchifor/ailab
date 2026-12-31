"""Every host with a Relay connector: its relay_connector block in ansible/host_vars, the play that applies it and its
row in docs/runbooks/relay-connectors.md say the same, and nothing in them is still open.

The role adopts an identity that a person has already enrolled and approved, so the installation id is known only after
the enrolment. A block or a row that is prepared before it carries GAP in its place. The role refuses such a block, and
these tests are red until the id is filled in. Stdlib + PyYAML, like the rest.
"""
import hashlib
import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ORIGIN = yaml.safe_load((REPO / "ansible/roles/relay_connector/defaults/main.yml").read_text(encoding="utf-8"))["relay_connector_origin"]
PLAYS = yaml.safe_load((REPO / "ansible/relay-connectors.yml").read_text(encoding="utf-8"))
RUNBOOK = (REPO / "docs/runbooks/relay-connectors.md").read_text(encoding="utf-8")
UUID = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"


def group_hosts(name, node=None):
    """The hosts directly in one inventory group."""
    if node is None:
        node = yaml.safe_load((REPO / "inventory/hosts.yml").read_text(encoding="utf-8"))["all"]
    for child, sub in (node.get("children") or {}).items():
        found = set((sub or {}).get("hosts") or {}) if child == name else group_hosts(name, sub or {})
        if found:
            return found
    return set()


def blocks():
    """{host: its relay_connector_* values, the play's own included} for every host the play manages."""
    out = {}
    for play in PLAYS:
        for host in group_hosts(play["hosts"]):
            values = yaml.safe_load((REPO / f"ansible/host_vars/{host}.yml").read_text(encoding="utf-8")) or {}
            values = {**values, **(play.get("vars") or {})}
            if values.get("relay_connector_enabled"):
                out[host] = values
    return out


def rows():
    """{host: the cells of its row} of the runbook's inventory table."""
    table = RUNBOOK.split("| Worker | Installation UUID |", 1)[1].split("\n\n", 1)[0]
    cells = ([c.strip() for c in line.strip("|").split("|")] for line in table.splitlines()[2:])
    return {row[0]: row[1:] for row in cells}


class Hosts(unittest.TestCase):
    def test_every_block_is_complete(self):
        self.assertTrue(blocks())
        for host, values in blocks().items():
            with self.subTest(host=host):
                self.assertRegex(values["relay_connector_host_id"], rf"^{UUID}$", "the installation id is still open")
                self.assertEqual(values["relay_connector_name"], host)
                self.assertRegex(values["relay_connector_user"], r"^[a-z][a-z0-9-]*$")
                self.assertRegex(values["relay_connector_state_file"], r"^/.+/connector\.json$")
                self.assertTrue(values["relay_connector_sockets"])

    def test_no_two_hosts_share_an_installation(self):
        ids = [values["relay_connector_host_id"] for values in blocks().values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_default_state_path_is_the_one_of_this_hub(self):
        """`service install` without --state puts the file into a directory named after the hub's address."""
        want = hashlib.sha256(ORIGIN.encode()).hexdigest()[:16]
        found = 0
        for host, values in blocks().items():
            path = re.fullmatch(r".*/\.local/state/relay/([0-9a-f]{16})/connector\.json", values["relay_connector_state_file"])
            if path:
                found += 1
                self.assertEqual(path.group(1), want, host)
        self.assertGreater(found, 0)

    def test_the_runbook_has_one_true_row_for_each(self):
        table = rows()
        self.assertEqual(set(table), set(blocks()))
        for host, values in blocks().items():
            with self.subTest(host=host):
                uuid, state, sockets, origin = table[host]
                self.assertRegex(uuid, r"^`[a-f0-9]{8}-…`$", "the installation id is still open")
                self.assertTrue(values["relay_connector_host_id"].startswith(uuid.strip("`").removesuffix("…")))
                self.assertTrue(values["relay_connector_state_file"].endswith(state.strip("`").removeprefix("~")))
                self.assertIn("`" + str(values["relay_connector_sockets"]) + "`", sockets)
                self.assertNotIn("GAP", origin)


if __name__ == "__main__":
    unittest.main()
