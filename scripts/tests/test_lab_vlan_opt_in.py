"""C1: a guest is on the Lab VLAN only once its name is in its module's lab_vlan_guests (2026-12-29).

    python3 -m unittest scripts.tests.test_lab_vlan_opt_in

The tree says what the VMs are at every moment. Each module's node map keeps every entry's Home values (an
ip on 192.168.0.N, no tag, no gateway or prefix of its own), and lab-vlan.tf derives the Lab placement (tag 3,
192.168.3.<host number>/24 via 192.168.3.1) for the names in lab_vlan_guests only. So a whole-module or any targeted
plan changes no guest's network until that guest's own move adds its name (docs/runbooks/dev-workers.md, "VLAN move
(C1)"). A static read of the .tf files, no tofu: `tests/lab_vlan.tftest.hcl` in each module checks the same under
`tofu test`.
"""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
INFRA = ROOT / "kubernetes" / "infra"
# module: (the node map variable, the VM resource, the names that may be listed)
MODULES = {
    "runners": ("runner_nodes", "runner", r"ci-runner-\d+"),
    "dev-workers": ("dev_worker_nodes", "dev_worker", r"dev-worker-\d+"),
    "reviewers": ("reviewer_nodes", "reviewer", r"reviewer-\d+"),
}
FIELDS = ("vlan_id", "gateway", "network_prefix")


def block(text, header):
    """The body of the top-level block that starts with `header` (brace-matched, strings skipped)."""
    start = text.index(header)
    i = text.index("{", start)
    depth, j, quoted = 0, i, False
    while True:
        c = text[j]
        if quoted:
            if c == "\\":
                j += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "#":
            j = text.index("\n", j)
            continue
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i + 1:j]
        j += 1


def entries(module):
    """{name: entry text} of the node map's default, one entry per line."""
    var = MODULES[module][0]
    text = (INFRA / module / "variables.tf").read_text(encoding="utf-8")
    body = block(text, f'variable "{var}"')
    default = body[body.index("\n  default = {"):]
    out = {}
    for line in default.splitlines():
        m = re.match(r'^\s*"([^"]+)"\s*=\s*(\{.*\})', line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def listed(module):
    text = (INFRA / module / "lab-vlan.tf").read_text(encoding="utf-8")
    body = block(text, 'variable "lab_vlan_guests"')
    m = re.search(r"(?m)^\s*default\s*=\s*\[([^\]]*)\]", body)
    if not m:
        raise AssertionError(f"{module}/lab-vlan.tf: lab_vlan_guests has no one-line list default")
    return re.findall(r'"([^"]+)"', m.group(1))


class LabVlanOptIn(unittest.TestCase):
    def test_every_entry_keeps_its_home_values(self):
        for module in MODULES:
            found = entries(module)
            self.assertGreaterEqual(len(found), 2, f"{module}: the node map was not read")
            for name, entry in found.items():
                with self.subTest(module=module, guest=name):
                    self.assertRegex(entry, r'\bip = "192\.168\.0\.\d+"',
                                     "the entry's ip is its Home address; the Lab one comes from lab_vlan_guests")
                    for field in FIELDS:
                        self.assertNotRegex(entry, rf"\b{field}\s*=",
                                            f"{field} in an entry: the Lab placement comes from lab_vlan_guests only")

    def test_the_node_map_has_no_network_fields_of_its_own(self):
        # An entry's extra attribute would be dropped by the type conversion; none is declared to read.
        for module, (var, _, _) in MODULES.items():
            text = (INFRA / module / "variables.tf").read_text(encoding="utf-8")
            body = block(text, f'variable "{var}"')
            type_part = body[:body.index("\n  default = {")]
            for field in FIELDS:
                with self.subTest(module=module, field=field):
                    self.assertNotRegex(type_part, rf"(?m)^\s*{field}\s*=", f"{var} declares {field}")

    def test_the_list_names_only_guests_of_the_module(self):
        for module, (_, _, pattern) in MODULES.items():
            names = listed(module)
            with self.subTest(module=module):
                self.assertEqual(len(names), len(set(names)), f"{module}: a name twice in lab_vlan_guests")
                for name in names:
                    self.assertRegex(name, rf"^{pattern}$")
                    self.assertIn(name, entries(module), f"{module}: {name} is listed but not in the node map")
                self.assertNotIn("dev-operator", names)

    def test_the_vms_and_outputs_read_the_effective_map(self):
        # main.tf iterates local.<map> (lab-vlan.tf), never the variable, so the list is what places a VM.
        for module, (var, resource, _) in MODULES.items():
            main = (INFRA / module / "main.tf").read_text(encoding="utf-8")
            vm = block(main, f'resource "proxmox_virtual_environment_vm" "{resource}"')
            with self.subTest(module=module):
                self.assertRegex(vm, rf"(?m)^\s*for_each = local\.{var}$")
                self.assertRegex(vm, r"(?m)^\s*vlan_id = each\.value\.vlan_id$")
                self.assertIn('address = "${each.value.ip}/${coalesce(each.value.network_prefix, var.network_prefix)}"', vm)
                self.assertIn("gateway = coalesce(each.value.gateway, var.gateway)", vm)
                self.assertNotIn(f"var.{var}", (INFRA / module / "outputs.tf").read_text(encoding="utf-8"))
                lab = (INFRA / module / "lab-vlan.tf").read_text(encoding="utf-8")
                self.assertIn('lab_vlan = { vlan_id = 3, subnet = "192.168.3.0/24", gateway = "192.168.3.1", network_prefix = 24 }', lab)
                self.assertIn(f"for k, v in var.{var} : k => merge(v, contains(var.lab_vlan_guests, k) ? {{", lab)
                self.assertTrue((INFRA / module / "tests" / "lab_vlan.tftest.hcl").is_file())

    def test_only_operator_vms_are_infra_guests(self):
        # C2, dev-workers/infra-vlan.tf: the operator VM's Infra placement, beside the dev workers' Lab one.
        text = (INFRA / "dev-workers" / "infra-vlan.tf").read_text(encoding="utf-8")
        body = block(text, 'variable "infra_vlan_guests"')
        m = re.search(r"(?m)^\s*default\s*=\s*\[([^\]]*)\]", body)
        self.assertIsNotNone(m, "infra_vlan_guests has no one-line list default")
        names = re.findall(r'"([^"]+)"', m.group(1))
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, r"^(dev-operator|operator-\d+)$")
            self.assertIn(name, entries("dev-workers"))
        self.assertFalse(set(names) & set(listed("dev-workers")), "a VM in both lists")
        self.assertIn('infra_vlan = { vlan_id = 2, subnet = "192.168.2.0/24", gateway = "192.168.2.1", network_prefix = 24 }', text)
        lab = (INFRA / "dev-workers" / "lab-vlan.tf").read_text(encoding="utf-8")
        self.assertIn("} : contains(var.infra_vlan_guests, k) ? {", lab)
        self.assertIn("ip             = cidrhost(local.infra_vlan.subnet, tonumber(split(\".\", v.ip)[3]))", lab)

    def test_the_reader_finds_what_it_must_refuse(self):
        # The checks above are not empty.
        self.assertRegex('{ ip = "192.168.3.15", vlan_id = 3 }', r"\bvlan_id\s*=")
        self.assertNotRegex('{ ip = "192.168.3.15" }', r'\bip = "192\.168\.0\.\d+"')
        self.assertEqual("a", block('x "y" { a }', 'x "y"').strip())
        self.assertEqual(' b = "}" ', block('x { b = "}" }', "x"))


if __name__ == "__main__":
    unittest.main()
