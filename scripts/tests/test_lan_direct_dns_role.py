"""ansible/roles/lan_direct_dns: the edge LAN hosts pin survives a reboot.

The Proxmox cloud-init user-data carries `manage_etc_hosts: true`, so cloud-init rewrites /etc/hosts from
/etc/cloud/templates/hosts.debian.tmpl on every boot. A block written only to /etc/hosts is gone after the next
reboot (the runner then reaches the edge hosts through public DNS until the next converge). These tests hold:

- the pin is written to both /etc/hosts and the cloud-init hosts template, with one marker, and fails closed
  (create: false) on a host without the template, as roles/openbao_agent does;
- the removal covers both files, and reads the template's existence first, so switching the role off works on
  any host; its loop templates when the role is enabled too (Ansible templates a loop before `when`);
- a real run checks that the template carries the router's line, and check mode skips that check.

Stdlib + PyYAML, like the rest.
"""
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
TASKS = yaml.safe_load((REPO / "ansible" / "roles" / "lan_direct_dns" / "tasks" / "main.yml").read_text(encoding="utf-8"))
HOSTS = "/etc/hosts"
TMPL = "/etc/cloud/templates/hosts.debian.tmpl"
MARKER = "# {mark} lan_direct_dns: kubernetes/edge/lan-hosts.json (ansible/roles/lan_direct_dns)"


def task(name_start):
    found = [t for t in TASKS if t.get("name", "").startswith(name_start)]
    assert len(found) == 1, f"{len(found)} tasks named {name_start!r}"
    return found[0]


def as_list(when):
    return when if isinstance(when, list) else [when]


class PinSurvivesReboot(unittest.TestCase):
    def test_pin_writes_both_files_with_one_marker(self):
        t = task("Pin the edge LAN hosts to the VIP")
        b = t["ansible.builtin.blockinfile"]
        self.assertEqual(t["loop"], [HOSTS, TMPL])
        self.assertEqual(b["path"], "{{ item }}")
        self.assertEqual(b["marker"], MARKER)
        self.assertEqual(b["state"], "present")
        self.assertIs(b["create"], False)
        self.assertIn("lan_direct_dns_doc.vip", b["block"])
        self.assertEqual(as_list(t["when"]), ["lan_direct_dns_enabled | bool"])

    def test_no_other_task_writes_the_block(self):
        writers = [t for t in TASKS if "ansible.builtin.blockinfile" in t]
        self.assertEqual(len(writers), 2, [t["name"] for t in writers])
        for t in writers:
            self.assertEqual(t["ansible.builtin.blockinfile"]["marker"], MARKER)

    def test_removal_covers_both_files_and_reads_the_template_first(self):
        names = [t.get("name", "") for t in TASKS]
        stat = task("Find the cloud-init hosts template")
        rm = task("Remove the edge LAN hosts block when disabled")
        self.assertLess(names.index(stat["name"]), names.index(rm["name"]))
        self.assertEqual(stat["ansible.builtin.stat"]["path"], TMPL)
        self.assertEqual(stat["register"], "lan_direct_dns_tmpl")
        b = rm["ansible.builtin.blockinfile"]
        self.assertEqual(b["marker"], MARKER)
        self.assertEqual(b["state"], "absent")
        self.assertNotIn("create", b)
        loop = rm["loop"]
        self.assertIn(f"['{HOSTS}']", loop)
        self.assertIn(f"['{TMPL}']", loop)
        # templates when the stat was skipped (role enabled): Ansible templates a loop before `when`
        self.assertIn("lan_direct_dns_tmpl.stat.exists | default(false)", loop)
        for t in (stat, rm):
            self.assertEqual(as_list(t["when"]), ["not (lan_direct_dns_enabled | bool)"])

    def test_real_run_checks_the_template_and_check_mode_skips_it(self):
        t = task("The cloud-init hosts template pins the router to the VIP")
        cmd = t["ansible.builtin.command"]
        self.assertIn(TMPL, cmd)
        self.assertIn('"{{ lan_direct_dns_doc.vip }} router.chifor.me"', cmd)
        self.assertIn("-qxF", cmd)
        self.assertIs(t["changed_when"], False)
        self.assertEqual(as_list(t["when"]), ["lan_direct_dns_enabled | bool", "not ansible_check_mode"])
        names = [x.get("name", "") for x in TASKS]
        self.assertLess(names.index(task("Pin the edge LAN hosts to the VIP")["name"]), names.index(t["name"]))


if __name__ == "__main__":
    unittest.main()