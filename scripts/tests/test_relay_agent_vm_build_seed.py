"""relay_agent_vm_build_seed: the cloud-init user-data of the image build VM, written on the Proxmox host from a
signature-verified release (relay VM-per-agent provider, host tier), and the image inputs file.

Offline: no host, no Proxmox, no Ansible. Pinned here:

  * the template renders with sample values to valid cloud-config YAML; it installs git and ansible-core, embeds the
    build wrapper byte for byte, names the exact commit, and starts the wrapper as a detached transient unit;
  * its boot command, run in a scratch root by the shell: it reads the state of Ubuntu's archives from the serial of one disk, writes
    it down for the wrapper, and makes a setting of apt of nothing but the exact form;
  * the wrapper's inventory, the only one, has one host, in the group relay_agent_vm_image alone;
  * the rendered file holds no key, no password, no token and no address, and an unset input does not render;
  * the role is off by default, names no storage, refuses undecided image inputs, never changes a
    storage's content types unless the reviewed switch says so, and flushes the file it wrote to the disk;
  * the refusal itself, its conditions evaluated with plain jinja2: a decided release passes; a null, a value of another
    form, and a block that is not the one of the digest beside it are refused;
  * ansible/relay-agent-vm-image-inputs.yml: one decided value and what follows from it, all null until it is decided.

    python3 -m unittest scripts.tests.test_relay_agent_vm_build_seed -v
"""
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_site as site  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_vm_build_seed"
TEMPLATE = ROLE / "templates/user-data.yaml.j2"
INPUTS = ROOT / "ansible/relay-agent-vm-image-inputs.yml"

# Test-only values. `.invalid` never resolves; the commit is not a real one.
WRAPPER = b"#!/usr/bin/env bash\nset -euo pipefail\necho 'a stand-in for the build wrapper'\n"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
URL = "https://mirror.example.invalid/ailab.git"

# What must never be in a seed. Checked on the rendered text with the embedded wrapper taken out, and on the
# decoded wrapper's place separately.
FORBIDDEN = {
    "an IPv4 address": re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])"),
    "an IPv6 address": re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}"),
    "a private key": re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    "an SSH key": re.compile(r"ssh-(?:rsa|ed25519|dss)|ecdsa-sha2-|ssh_authorized_keys|ssh_import_id"),
    "a password": re.compile(r"(?i)passw(?:or)?d\s*:|chpasswd|lock_passwd:\s*false"),
    "a token or secret value": re.compile(r"(?i)(?:token|secret|api[_-]?key|bearer)\s*[:=]\s*\S"),
    "a URL with user information": re.compile(r"://[^/\s]*@"),
}


def defaults():
    return yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))


def render(**changes):
    values = {
        "relay_agent_vm_build_seed_packages": defaults()["relay_agent_vm_build_seed_packages"],
        "relay_agent_vm_build_seed_repo_url_effective": URL,
        "relay_agent_vm_build_seed_commit": COMMIT,
        "relay_agent_vm_build_seed_inputs_path": defaults()["relay_agent_vm_build_seed_inputs_path"],
        "relay_agent_vm_build_seed_wrapper_b64": base64.b64encode(WRAPPER).decode(),
        "relay_agent_vm_build_seed_apt_setting": defaults()["relay_agent_vm_build_seed_apt_setting"],
    }
    values.update(changes)
    for key in [key for key, value in values.items() if value is None]:
        del values[key]
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True, trim_blocks=True)
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**values)


class Template(unittest.TestCase):
    def setUp(self):
        self.text = render()
        self.document = yaml.safe_load(self.text)
        self.files = {item["path"]: item for item in self.document["write_files"]}

    def test_it_is_cloud_config_and_valid_yaml(self):
        self.assertTrue(self.text.startswith("#cloud-config\n"))
        self.assertIsInstance(self.document, dict)
        self.assertEqual({"ssh_pwauth", "disable_root", "package_update", "package_upgrade", "packages",
                          "write_files", "runcmd", "bootcmd"}, set(self.document))
        self.assertIs(False, self.document["ssh_pwauth"])
        self.assertIs(True, self.document["disable_root"])

    def test_it_installs_git_and_ansible_and_nothing_that_listens(self):
        packages = self.document["packages"]
        for needed in ("git", "ansible-core", "qemu-guest-agent"):
            self.assertIn(needed, packages)
        for banned in ("openssh-server", "ssh", "cloudflared", "ttyd"):
            self.assertNotIn(banned, packages)

    def test_the_inventory_has_one_host_in_the_image_group_only(self):
        """The image role refuses a host that is in any other group. The build wrapper writes the one that Ansible gets; the seed has none."""
        wrapper = (ROOT / "scripts/relay-agent-vm-build-guest.sh").read_text(encoding="utf-8")
        self.assertEqual([r"[relay_agent_vm_image]\nlocalhost ansible_connection=local\n"],
                         re.findall(r"""(?m)^printf '([^']*)' > "\$WORK/inventory"$""", wrapper))
        self.assertEqual(['-i "$WORK/inventory" relay-agent-vm-image.yml'], re.findall(r"-i \S+ \S+\.yml", wrapper))
        self.assertEqual({"/etc/relay-agent-vm-build/build.env", "/usr/local/sbin/relay-agent-vm-build-guest"}, set(self.files))
        playbook = (ROOT / "ansible/relay-agent-vm-image.yml").read_text(encoding="utf-8")
        self.assertIn("hosts: relay_agent_vm_image", playbook)

    def test_the_wrapper_is_embedded_byte_for_byte(self):
        item = self.files["/usr/local/sbin/relay-agent-vm-build-guest"]
        self.assertEqual("b64", item["encoding"])
        self.assertEqual("0755", item["permissions"])
        self.assertEqual(WRAPPER, base64.b64decode(item["content"], validate=True))

    def test_the_build_is_pinned_to_the_exact_commit_of_the_verified_release(self):
        env = dict(line.split("=", 1) for line in
                   self.files["/etc/relay-agent-vm-build/build.env"]["content"].splitlines())
        self.assertEqual({"RELAY_AGENT_BUILD_AILAB_URL": URL, "RELAY_AGENT_BUILD_AILAB_COMMIT": COMMIT,
                          "RELAY_AGENT_BUILD_INPUTS": "ansible/relay-agent-vm-image-inputs.yml"}, env)
        self.assertTrue((ROOT / env["RELAY_AGENT_BUILD_INPUTS"]).is_file())
        # the names the build wrapper reads, when it is in the tree
        wrapper = ROOT / "scripts/relay-agent-vm-build-guest.sh"
        if wrapper.is_file():
            body = wrapper.read_text(encoding="utf-8")
            for name in env:
                self.assertIn("${" + name + ":", body, f"the build wrapper does not read {name}")
        # no branch, no tag, no "latest": a moved ref cannot change what is built
        self.assertNotRegex(self.text, r"(?i)\b(?:main|master|latest|HEAD)\b")

    def test_the_wrapper_starts_as_a_detached_transient_unit(self):
        commands = self.document["runcmd"]
        start = [command for command in commands if command[0] == "systemd-run"]
        self.assertEqual(1, len(start))
        self.assertIn("--unit=relay-agent-vm-build", start[0])
        self.assertIn("--no-block", start[0])
        self.assertIn("--property=EnvironmentFile=/etc/relay-agent-vm-build/build.env", start[0])
        self.assertEqual("/usr/local/sbin/relay-agent-vm-build-guest", start[0][-1])
        # every command is an argv list: nothing goes through a shell
        self.assertTrue(all(isinstance(command, list) for command in commands))
        self.assertNotIn("--scope", start[0])  # a scope would stay inside cloud-init's unit and die with it

    def test_no_key_no_token_no_address(self):
        text = self.text.replace(base64.b64encode(WRAPPER).decode(), "")
        for what, pattern in FORBIDDEN.items():
            self.assertIsNone(pattern.search(text), f"the seed holds {what}: {pattern.search(text)}")
        for key in ("users", "chpasswd", "ssh_authorized_keys", "password", "ca_certs"):
            self.assertNotIn(key, self.document)

    @unittest.skipUnless(os.name == "posix", "needs a shell, and file names with a colon")
    def test_the_boot_command_makes_the_serial_of_one_disk_the_state_of_ubuntus_archives(self):
        """What cloud-init runs before it installs a package, in a scratch root. The disk is the one with the relay release, scsi3, and its
        serial is all that is read of it. The wrapper judges what is written down; apt gets the exact form or nothing."""
        (shell, option, script), = self.document["bootcmd"]
        self.assertEqual((shell, option), ("sh", "-c"))
        self.assertLess(self.text.index("\nbootcmd:"), self.text.index("\npackages:"))  # cloud-init's own order, and the reader's

        def boot(*serials, disk="2:0:0:3"):
            """The boots of one machine, one after the other, each with that serial; DISK is where the disk is at the last one. -> of the
            last one: what is written down, the setting of apt or None, how many seconds it waited for the disk."""
            with tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                setting = root / defaults()["relay_agent_vm_build_seed_apt_setting"].lstrip("/")
                setting.parent.mkdir(parents=True)
                (root / "bin").mkdir()
                (root / "bin/sleep").write_text(f'#!/bin/sh\necho "$1" >> "{root}/slept"\n', encoding="utf-8")
                (root / "bin/sleep").chmod(0o755)
                for left, serial in zip(range(len(serials) - 1, -1, -1), serials):
                    shutil.rmtree(root / "sys", ignore_errors=True)
                    # Another disk with a serial of the same form: it is not the one that is asked.
                    for address, text in (("0:0:0:0", "20200101T000000Z"), ("2:0:0:3" if left else disk, serial)):
                        device = root / f"sys/class/scsi_disk/{address}/device"
                        device.mkdir(parents=True)
                        if text is not None:
                            (device / "vpd_pg80").write_bytes(b"\0\x80\0" + bytes([len(text)]) + text.encode())
                    ran = subprocess.run([shell, option, script], capture_output=True, text=True, timeout=60, env={
                        "PATH": f"{root}/bin:{os.environ['PATH']}", "RELAY_AGENT_BUILD_ROOT": str(root)})
                    self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, "", ""))
                slept = (root / "slept").read_text(encoding="utf-8").split() if (root / "slept").exists() else []
                return ((root / "run/relay-agent-vm-build/apt-snapshot").read_text(encoding="utf-8"),
                        setting.read_text(encoding="utf-8") if setting.exists() else None, sum(map(int, slept)))

        state, earlier = "20261224T000000Z", "20261130T000000Z"
        self.assertEqual(boot(state), (
            "20261224T000000Z\n", 'APT::Snapshot "20261224T000000Z";\nAPT::Get::Never-Include-Phased-Updates "true";\n'
            'APT::Update::Error-Mode "any";\n', 0))
        self.assertEqual(boot("  20261224T000000Z  ")[1], boot(state)[1], "a serial may be padded")
        # What a boot before this one told apt is gone in every case: with a time there is another one, and without a time none.
        self.assertEqual(boot(earlier, state), boot(state))
        self.assertIn(earlier, boot(state, earlier)[1])
        for before in ((), (earlier,)):
            self.assertEqual(boot(*before, None), ("none\n", None, 0), "a disk without a serial has no page 0x80")
            for other in ("drive-scsi3", "20261224", "20261224T000000", "20261224T000000ZZ", "x20261224T000000Z", "2026-12-24", '1";x "', "../../x"):
                with self.subTest(serial=other, before=before):
                    self.assertEqual(boot(*before, other), (re.sub("[^A-Za-z0-9._-]", "", other) + "\n", None, 0))
            self.assertEqual(boot(*before, state, disk="2:0:0:2"), ("none\n", None, 30), "scsi3 is not there")

    def test_the_state_of_the_archives_goes_where_the_wrapper_and_the_image_role_look_for_it(self):
        script = self.document["bootcmd"][0][2]
        wrapper = (ROOT / "scripts/relay-agent-vm-build-guest.sh").read_text(encoding="utf-8")
        self.assertIn('RUN="$R/run/relay-agent-vm-build"\n', wrapper)
        self.assertIn('GIVEN="$(cat "$RUN/apt-snapshot")"\n', wrapper)
        self.assertIn('> "$root/run/relay-agent-vm-build/apt-snapshot"\n', script)
        role = yaml.safe_load((ROOT / "ansible/roles/relay_agent_vm/vars/main.yml").read_text(encoding="utf-8"))
        self.assertEqual(defaults()["relay_agent_vm_build_seed_apt_setting"], role["relay_agent_vm_apt_setting"])
        self.assertIn(role["relay_agent_vm_apt_setting"], role["relay_agent_vm_absent_paths"], "no image keeps it")
        # The disk is the one that the template workspace gives the serial to.
        module = (ROOT / "kubernetes/infra/relay-agent-template/main.tf").read_text(encoding="utf-8")
        given, = re.findall(r'interface +=\s*"scsi(\d)"\n +serial +=', module)
        self.assertEqual(re.findall(r"scsi_disk/\*:0:0:(\d)", script), [given] * 2)

    def test_the_check_for_secrets_can_fail(self):
        samples = {"an IPv4 address": "server 192.0.2.7", "a private key": "-----BEGIN OPENSSH PRIVATE KEY-----",
                   "an SSH key": "ssh-ed25519 AAAA", "a password": "password: hunter2",
                   "a token or secret value": "API_TOKEN=abc", "a URL with user information": "https://u:p@h/x",
                   "an IPv6 address": "fd00:1:2::1 2001:db8:0:0:0:0:0:1"}
        self.assertEqual(set(samples), set(FORBIDDEN))
        for what, sample in samples.items():
            self.assertIsNotNone(FORBIDDEN[what].search(sample), what)

    def test_an_unset_input_does_not_render(self):
        for key in ("relay_agent_vm_build_seed_repo_url_effective", "relay_agent_vm_build_seed_commit",
                    "relay_agent_vm_build_seed_wrapper_b64", "relay_agent_vm_build_seed_packages",
                    "relay_agent_vm_build_seed_inputs_path", "relay_agent_vm_build_seed_apt_setting"):
            with self.assertRaises(jinja2.UndefinedError, msg=key):
                render(**{key: None})


class Role(unittest.TestCase):
    def setUp(self):
        self.defaults = defaults()
        self.text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        self.tasks = yaml.safe_load(self.text)

    def flat(self):
        out = []
        for task in self.tasks:
            out.append(task)
            out.extend(task.get("block", []))
        return out

    def test_off_by_default_with_no_storage_and_no_commit(self):
        self.assertEqual("off", self.defaults["relay_agent_vm_build_seed_state"])
        self.assertIsNone(self.defaults["relay_agent_vm_build_seed_storage"])
        self.assertIs(False, self.defaults["relay_agent_vm_build_seed_manage_content"])
        self.assertEqual("", self.defaults["relay_agent_vm_build_seed_commit"])
        self.assertEqual("", self.defaults["relay_agent_vm_build_seed_repo_url"])
        self.assertIn("scripts/relay-agent-vm-build-guest.sh", self.defaults["relay_agent_vm_build_seed_wrapper_source"])

    def test_a_storage_that_is_not_named_is_corrected_where_the_play_reads_it(self):
        playbook = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn('relay_agent_vm_build_seed_storage: "{{ relay_agent_host_identity.storage.image }}"', playbook)
        said = next(task for task in self.tasks if task["name"] == "Check that the image storage is named")["ansible.builtin.assert"]["fail_msg"]
        self.assertIn("`storage.image` of kubernetes/infra/relay-agent-identity/identity.yaml", said)
        self.assertNotIn("host_vars", said, "test_host_vars_invent_nothing refuses the key there")

    def test_off_does_nothing(self):
        for task in self.tasks[1:]:
            self.assertIn("relay_agent_vm_build_seed_state", str(task.get("when")), task["name"])
            self.assertNotIn("== 'off'", str(task.get("when")))

    def test_every_release_has_a_file_of_its_own_and_the_template_workspace_names_the_same_one(self):
        """A build VM reads the seed when it starts. A later release must not have replaced it by then."""
        write = next(task for task in self.flat() if task["name"] == "Write the build VM's user-data")
        dest = write["ansible.builtin.template"]["dest"]

        def written(tag):
            return jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(dest).render(
                **{**self.defaults, "relay_agent_vm_build_seed_storage_path": "/store", "relay_agent_vm_build_seed_release": tag})

        names = [written(f"relay-agent-host-{number}") for number in (1, 2)]
        self.assertEqual(names, [f"/store/snippets/relay-agent-vm-build-user-data-relay-agent-host-{n}.yaml" for n in (1, 2)])
        for name, tag in zip(names, ("relay-agent-host-1", "relay-agent-host-2")):
            self.assertEqual(name, "/store/snippets/" + site._seed_file_name(ROOT, "no-such-node", None, tag, []))
        playbook = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn("""relay_agent_vm_build_seed_release: "{{ (relay_agent_host_release | default({})).tag | default('') }}\"""", playbook)
        self.assertEqual("", self.defaults["relay_agent_vm_build_seed_release"], "no tag, no seed")
        commit = next(task for task in self.flat() if task["name"] == "Check the commit of the verified release")
        self.assertTrue(any("relay_agent_vm_build_seed_release is match" in line for line in commit["ansible.builtin.assert"]["that"]))
        # `absent` takes the files of every release away, and nothing beside them.
        find = next(task for task in self.flat() if task["name"] == "Find the user-data of every release")["ansible.builtin.find"]
        self.assertEqual(find["patterns"], "{{ relay_agent_vm_build_seed_snippet_prefix }}-*.yaml")

    def test_the_file_is_flushed_to_the_disk_by_the_role_itself(self):
        """The pull wrapper records the release when the play is over, and it knows nothing of the image storage's file system."""
        tasks = self.flat()
        at = [task["name"] for task in tasks].index("Write the build VM's user-data")
        # Nothing but these: no condition, and no failure that is let pass.
        self.assertEqual({"name": "Flush the build VM's user-data to the disk", "changed_when": False,
                          "ansible.builtin.command": {"argv": ["/usr/bin/sync", "-f", tasks[at]["ansible.builtin.template"]["dest"]]}},
                         tasks[at + 1])

    def test_undecided_inputs_and_a_missing_commit_are_refused_before_anything_is_written(self):
        names = [task["name"] for task in self.flat()]
        write = names.index("Write the build VM's user-data")
        for earlier in ("Check the commit of the verified release", "Refuse image inputs that are not decided",
                        "Require a plain https URL with no credential in it",
                        "Refuse a storage that lacks a content type, unless the role may add it"):
            self.assertLess(names.index(earlier), write, earlier)
        refuse = [task for task in self.flat() if task["name"] == "Refuse image inputs that are not decided"][0]
        checks = "\n".join(refuse["ansible.builtin.assert"]["that"])
        for field in ("relay_artifact", *yaml.safe_load(INPUTS.read_text(encoding="utf-8"))["relay_agent_vm_relay_release"]):
            self.assertIn(field, checks)

    def refusal(self):
        return next(task for task in self.flat() if task["name"] == "Refuse image inputs that are not decided")

    def refused(self, inputs):
        """The conditions of the refusal that `inputs` does not meet."""
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        failed = []
        for condition in self.refusal()["ansible.builtin.assert"]["that"]:
            try:
                met = env.compile_expression(condition, undefined_to_none=False)(relay_agent_vm_build_seed_inputs=inputs)
            except (jinja2.UndefinedError, TypeError):
                met = False
            if met is not True:
                failed.append(condition)
        return failed

    @staticmethod
    def decided():
        return {"relay_agent_vm_build": {"relay_artifact": "sha256:" + "c" * 64},
                "relay_agent_vm_relay_release": {"version": "v1.2.3", "commit": COMMIT, "artifact": "sha256:" + "c" * 64,
                                                 "rootfs": "sha256:" + "d" * 64, "rootfs_bytes": 10240,
                                                 "harness": {"codex": "0.159.1", "pi": "1.1.0"},
                                                 "probe": {"path": "/opt/relay/guest/fleet-parity-probe.mjs",
                                                           "sha256": "sha256:" + "f" * 64}}}

    def test_a_release_that_is_not_decided_or_not_the_digests_own_is_refused(self):
        self.assertEqual([], self.refused(self.decided()))
        self.assertGreater(len(self.refused(yaml.safe_load("relay_agent_vm_build: {relay_artifact: null}"))), 5)
        build, release = "relay_agent_vm_build", "relay_agent_vm_relay_release"
        for what, change in (
                ("no version", lambda i: i[release].update(version=None)),
                ("a tag that is no release's", lambda i: i[release].update(version="v1.2.3-7")),
                ("no commit", lambda i: i[release].update(commit=None)),
                ("a short commit", lambda i: i[release].update(commit=COMMIT[:10])),
                ("the block of another digest", lambda i: i[release].update(artifact="sha256:" + "e" * 64)),
                ("a digest without its kind", lambda i: i[release].update(rootfs="d" * 64)),
                ("no size", lambda i: i[release].update(rootfs_bytes=None)),
                ("a size of nothing", lambda i: i[release].update(rootfs_bytes=0)),
                ("no harness versions", lambda i: i[release].update(harness=None)),
                ("an empty list of them", lambda i: i[release].update(harness={})),
                ("a harness version that moves", lambda i: i[release]["harness"].update(pi="latest")),
                ("no parity probe", lambda i: i[release].update(probe=None)),
                ("a probe at another place", lambda i: i[release]["probe"].update(path="/tmp/fleet-parity-probe.mjs")),
                ("a probe without its hash", lambda i: i[release]["probe"].update(sha256=None))):
            with self.subTest(what=what):
                inputs = self.decided()
                change(inputs)
                self.assertEqual(1, len(self.refused(inputs)))
        for bad in (None, "v1.2.3", "c" * 64):
            inputs = self.decided()
            inputs[build]["relay_artifact"] = inputs[release]["artifact"] = bad
            self.assertEqual(1, len(self.refused(inputs)), bad)

    def test_the_inputs_are_read_as_data(self):
        self.assertFalse([task["name"] for task in self.flat() if "ansible.builtin.include_vars" in task])
        self.assertEqual({"relay_agent_vm_build_seed_inputs": "{{ lookup('ansible.builtin.file', relay_agent_vm_build_seed_inputs_file) | from_yaml }}"},
                         self.refusal()["vars"])
        path = self.defaults["relay_agent_vm_build_seed_inputs_file"].replace("{{ playbook_dir }}", str(ROOT / "ansible"))
        self.assertEqual(INPUTS, Path(path))

    def test_the_storage_content_is_changed_only_under_the_reviewed_switch(self):
        change = [task for task in self.flat() if "pvesm" in str(task.get("ansible.builtin.command", ""))]
        self.assertEqual(1, len(change))
        self.assertIn("relay_agent_vm_build_seed_manage_content", change[0]["when"])
        argv = change[0]["ansible.builtin.command"]["argv"]
        self.assertEqual(["/usr/sbin/pvesm", "set"], argv[:2])
        self.assertIn("relay_agent_vm_build_seed_storage_content +", argv[-1], "existing content types are kept")

    def test_only_local_commands_and_no_api_token(self):
        commands = [task["ansible.builtin.command"]["argv"][0] for task in self.flat()
                    if "ansible.builtin.command" in task]
        self.assertEqual({"/usr/bin/pvesh", "/usr/sbin/pvesm", "/usr/bin/sync"}, set(commands))
        for banned in ("api_token", "PVEAPIToken", "uri:", "get_url", "curl"):
            self.assertNotIn(banned, self.text)


class Inputs(unittest.TestCase):
    def setUp(self):
        self.inputs = yaml.safe_load(INPUTS.read_text(encoding="utf-8"))

    def test_one_value_is_decided_and_the_rest_follows_from_it(self):
        """No address, no download and no hash is typed next to it."""
        self.assertEqual({"relay_agent_vm_build", "relay_agent_vm_relay_release"}, set(self.inputs))
        self.assertEqual({"relay_artifact"}, set(self.inputs["relay_agent_vm_build"]))
        self.assertEqual({"version", "commit", "artifact", "rootfs", "rootfs_bytes", "harness", "probe"},
                         set(self.inputs["relay_agent_vm_relay_release"]))

    def test_nothing_is_invented_while_nothing_is_decided(self):
        """The pull request that decides the digest changes the file and not this test."""
        digest, release = self.inputs["relay_agent_vm_build"]["relay_artifact"], self.inputs["relay_agent_vm_relay_release"]
        if digest is None:
            self.assertEqual({None}, set(release.values()))
        else:
            self.assertEqual(digest, release["artifact"])
            self.assertNotIn(None, release.values())

    def test_the_file_holds_no_secret_and_no_address(self):
        text = INPUTS.read_text(encoding="utf-8")
        for what in ("an IPv4 address", "a private key", "a URL with user information"):
            self.assertIsNone(FORBIDDEN[what].search(text), what)


if __name__ == "__main__":
    unittest.main()
