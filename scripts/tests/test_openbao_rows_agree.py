"""The OpenBao LAN name's addresses are written in five places; they must agree, address for address and in order.

C2 (docs/runbooks/infra-zone-move.md, "The bundle", step 10) changes them after each control plane's move, and a copy
left behind sends its clients to a dead address first. After S3: cp2 and cp3 on Infra, cp1 on Home, then cp1's Infra
address, which goes live in S4.
"""

import importlib.util
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
NAME = "openbao.lan.chifor.me"
EXPECTED = ["192.168.2.42", "192.168.2.43", "192.168.0.41", "192.168.2.41"]
GONE = {"192.168.0.42", "192.168.0.43"}  # cp2's and cp3's Home addresses, dead since S2 and S3


def _rows(rows):
    out = []
    for row in rows:
        address, name = row.split()
        assert name == NAME, row
        out.append(address)
    return out


def _module(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def copies():
    found = {}
    for rel, key in (
        ("ansible/roles/openbao_agent/defaults/main.yml", "openbao_agent_hosts_entries"),
        ("ansible/roles/dev_worker/defaults/main.yml", "dev_worker_openbao_hosts_entries"),
    ):
        found[rel] = _rows(yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))[key])
    rel = "ansible/roles/dsh_codex_publisher/tasks/main.yml"
    (task,) = [t for t in yaml.safe_load((ROOT / rel).read_text(encoding="utf-8")) if "DSH CODEX OPENBAO" in str(t)]
    found[rel] = _rows(task["ansible.builtin.blockinfile"]["block"].strip().splitlines())
    found["scripts/edge/unifi_key.py"] = list(_module("scripts/edge/unifi_key.py", "unifi_key_rows").OPENBAO_IPS)
    text = (ROOT / "scripts/relay-image-sign.py").read_text(encoding="utf-8")
    (literal,) = re.findall(r"^OPENBAO_IPS = \(([^)]*)\)$", text, re.M)
    found["scripts/relay-image-sign.py"] = re.findall(r'"([0-9.]+)"', literal)
    return found


class Agree(unittest.TestCase):
    def test_every_copy_holds_the_same_addresses_in_the_same_order(self):
        found = copies()
        self.assertEqual(len(found), 5)
        for rel, addresses in found.items():
            with self.subTest(rel):
                self.assertEqual(addresses, EXPECTED)

    def test_no_copy_names_an_address_that_is_gone(self):
        for rel, addresses in copies().items():
            with self.subTest(rel):
                self.assertFalse(GONE & set(addresses))


if __name__ == "__main__":
    unittest.main()