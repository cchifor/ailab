"""Every host with a Relay connector: its relay_connector block in ansible/host_vars, the play that applies it and its
row in docs/runbooks/relay-connectors.md say the same, and nothing in them is still open.

The role adopts an identity that a person has already enrolled and approved, so the installation id is known only after
the enrolment. A block or a row that is prepared before it carries GAP in its place. The role refuses such a block, and
these tests are red until the id is filled in.

The values that make a host one of the play (PINS) stand in ansible/host_vars/<host>.yml and nowhere else, and only there
are they read; test_the_pins_stand_in_host_vars_only holds that. Stdlib + PyYAML, like the rest.
"""
import hashlib
import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible/roles/relay_connector"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
ORIGIN = DEFAULTS["relay_connector_origin"]
PLAYS = yaml.safe_load((REPO / "ansible/relay-connectors.yml").read_text(encoding="utf-8"))
INVENTORY = yaml.safe_load((REPO / "inventory/hosts.yml").read_text(encoding="utf-8"))
RUNBOOK = (REPO / "docs/runbooks/relay-connectors.md").read_text(encoding="utf-8")
UUID = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
PINS = [f"relay_connector_{name}" for name in ("enabled", "host_id", "state_file", "name", "sockets")]


def groups(inventory):
    """{group: its hosts, with those of the groups below it}. A group may stand in several places of the inventory; what
    each of them says of it counts."""
    hosts, below = {}, {}

    def read(name, node):
        node = node or {}
        hosts.setdefault(name, set()).update(node.get("hosts") or {})
        below.setdefault(name, set()).update(node.get("children") or {})
        for child, sub in (node.get("children") or {}).items():
            read(child, sub)

    def whole(name, above=()):
        return hosts[name].union(*(whole(child, (*above, name)) for child in below[name] if child not in above))

    for name, node in inventory.items():
        read(name, node)
    return {name: whole(name) for name in hosts}


def play_hosts(play, inventory):
    """The hosts of a play. `hosts` must be the name of one group that has hosts. Every other form (a pattern, a list, a
    single host) and a group without hosts fail here, so that no host leaves these tests without a word."""
    name, known = play.get("hosts"), groups(inventory)
    if not isinstance(name, str) or name not in known:
        raise AssertionError(f"play {play.get('name')!r}: hosts: {name!r} is not the name of a group in the inventory, "
                             "and these tests read no other form")
    if not known[name]:
        raise AssertionError(f"play {play.get('name')!r}: the group {name!r} has no hosts")
    return known[name]


def made_account(play, user):
    """What the play says of an account that it makes itself for its connector, or None: then it is a person's account."""
    made = [task["ansible.builtin.user"] for task in play.get("pre_tasks") or [] if "ansible.builtin.user" in task]
    return next((account for account in made if user and account.get("name") == user), None)


def blocks():
    """{host: its relay_connector_* values, the play's own included} for every host the play manages. Beside them `home`, the
    home of the connector's user, and `own_account`, whether the play makes that account."""
    out = {}
    for play in PLAYS:
        for host in play_hosts(play, INVENTORY):
            values = yaml.safe_load((REPO / f"ansible/host_vars/{host}.yml").read_text(encoding="utf-8")) or {}
            values = {**values, **(play.get("vars") or {})}
            if values.get("relay_connector_enabled"):
                user = values.get("relay_connector_user", "")  # a missing one is named with its host, in the tests below
                made = made_account(play, user)
                home = made.get("home", "(the play names no home)") if made else f"/home/{user}"
                out[host] = {**values, "relay_connector_user": user, "home": home, "own_account": made is not None}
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
                self.assertRegex(values["relay_connector_state_file"], rf"^{re.escape(values['home'])}/.+/connector\.json$")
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
                with self.subTest(host=host):
                    self.assertEqual(path.group(1), want)
        self.assertGreater(found, 0)

    def test_the_runbook_has_one_true_row_for_each(self):
        table = rows()
        self.assertEqual(set(table), set(blocks()))
        for host, values in blocks().items():
            with self.subTest(host=host):
                uuid, state, sockets, origin = table[host]
                self.assertRegex(uuid, r"^`[a-f0-9]{8}-…`$", "the installation id is still open")
                self.assertTrue(values["relay_connector_host_id"].startswith(uuid.strip("`").removesuffix("…")))
                self.assertEqual(state.strip("`").replace("~", values["home"], 1), values["relay_connector_state_file"])
                self.assertIn("`" + str(values["relay_connector_sockets"]) + "`", sockets)
                self.assertEqual(re.findall(r"in the account `([^`]+)`", origin),
                                 [values["relay_connector_user"]] if values["own_account"] else [])
        self.assertNotIn("GAP", RUNBOOK, "a row, or the text above the table, is still open")


class WhereTheHostsComeFrom(unittest.TestCase):
    def test_the_pins_stand_in_host_vars_only(self):
        """Ansible would take them from a group, from the inventory or from the role as well, and blocks() would not see that
        host. The role's defaults have each of them empty, and `enabled` false."""
        for pin in PINS:
            with self.subTest(pin=pin):
                self.assertIn(DEFAULTS[pin], (False, "", []))
        for place in ("ansible/group_vars", "inventory", "ansible/roles/relay_connector/vars"):
            for path in sorted((REPO / place).rglob("*")):
                if path.is_file():
                    with self.subTest(file=path.relative_to(REPO).as_posix()):
                        text = path.read_text(encoding="utf-8", errors="replace")
                        self.assertEqual(re.findall(rf"\b(?:{'|'.join(PINS)})\b", text), [])

    def test_the_hosts_of_a_play_are_a_whole_group_or_an_error(self):
        inventory = {"all": {"children": {
            "one": {"hosts": {"a": None, "b": None}, "children": {"two": None}},
            "two": {"hosts": {"c": None}},
            "only_children": {"children": {"one": {}}},
            "empty": {"hosts": {}},
            "none_below": {"children": {"empty": None}}}}}
        for name, hosts in (("one", "abc"), ("two", "c"), ("only_children", "abc"), ("all", "abc")):
            with self.subTest(name):
                self.assertEqual(play_hosts({"hosts": name}, inventory), set(hosts))
        for name, why in (("one:two", "is not the name of a group"), ("one:!two", "is not the name of a group"),
                          ("on*", "is not the name of a group"), ("{{ group }}", "is not the name of a group"),
                          (["one", "two"], "is not the name of a group"), ("a", "is not the name of a group"),
                          (None, "is not the name of a group"), ("empty", "has no hosts"), ("none_below", "has no hosts")):
            with self.subTest(name), self.assertRaisesRegex(AssertionError, f"play 'the play': .*{why}"):
                play_hosts({"name": "the play", "hosts": name}, inventory)


if __name__ == "__main__":
    unittest.main()
