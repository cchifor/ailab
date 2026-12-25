"""relay_agent_vm: the Relay agent VM image role (stages S17a and S17b of the relay VM-per-agent provider plan).

Offline: nothing is installed and no Ansible runs. The role applied to a real Ubuntu 24.04 is
ansible/roles/relay_agent_vm/tests/test-converge-docker.sh. Pinned here:

  * the manifest: the image's tool lists (vars/main.yml) and the dev_worker tool manifest agree in both
    directions, so a tool added to the manifest forces a decision; what plan A4 names is taken, what it excludes
    is not; the role repeats no version of the manifest and reads none of the dev_worker role's variables;
  * the renders (plain jinja2 with stand-ins for the few Ansible filters used; real Ansible is the converge
    check's): daemon.json has the data-root on the workspace and the pinned pool; the pool check's arithmetic
    refuses the ranges a guest must reach; the tools-parity command skips exactly the excluded tools;
  * the guest contract in the tasks: nothing is started, nothing is formatted, no key or password is laid down,
    only ansible.builtin modules are used; the guest units are not copied into this repository and come pinned;
  * the image check (files/relay-agent-vm-image-check.py) against a fake image root: a clean image passes, and
    each excluded package, unit, command, key or credential, and each missing part of the contract, fails it;
    it reads files only and never prints a file's content;
  * the wiring: a dedicated playbook for a group that the estate inventory does not have, and site.yml does not
    carry the role; no address is allocated (the agent segment is owner decision O1).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
"""
import ast
import contextlib
import importlib.util
import io
import json
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/relay_agent_vm"
MANIFEST_PATH = ROOT / "ansible/roles/dev_worker/files/tool-manifest.json"
CHECK = ROLE / "files/relay-agent-vm-image-check.py"
PLAYBOOK = ROOT / "ansible/relay-agent-vm-image.yml"

MANIFEST = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
TOOLS = MANIFEST["tools"]
VARS = yaml.safe_load((ROLE / "vars/main.yml").read_text(encoding="utf-8"))
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
GROUPS = VARS["relay_agent_vm_tool_groups"]
NAMES = [n for g in GROUPS.values() for n in g]
EXCLUDED = VARS["relay_agent_vm_tools_excluded"]

# How each task file of the role may install a manifest tool. A tool whose `install` is not listed for its group
# has no task that installs it.
HANDLED = {
    "base": {"apt", "binary"},
    "docker": {"apt"},
    "node": {"apt", "bundled"},
    "harness": {"npm", "runtime", "apt"},
    "toolchains": {"apt", "script", "bundled"},
    "k8s": {"apt", "tarball"},
}
# Plan A4, "Contents" and "Excluded".
A4_TAKEN = ["docker", "docker-buildx", "docker-compose", "tmux", "nodejs", "claude-code", "codex", "pi", "bubblewrap",
            "qemu-guest-agent"]
A4_EXCLUDED_TOOLS = ["ttyd", "caddy", "cloudflared"]
A4_EXCLUDED_PACKAGES = ["openssh-server", "ttyd", "caddy", "cloudflared"]

_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_image_check", CHECK)
    check = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(check)
finally:
    sys.dont_write_bytecode = _bytecode


def role_files(*suffixes):
    return sorted(p for p in ROLE.rglob("*") if p.is_file() and p.suffix in suffixes and "__pycache__" not in p.parts)


def code_lines(path):
    """The file's lines that are not comments."""
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]


def walk(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        if "block" in t:
            for key in ("block", "rescue", "always"):
                yield from walk(t.get(key))
            continue
        yield t


def all_tasks():
    for path in sorted((ROLE / "tasks").glob("*.yml")):
        for task in walk(yaml.safe_load(path.read_text(encoding="utf-8"))):
            yield path.name, task


def module_of(task):
    for key, value in task.items():
        if "." in key:
            return key, value if isinstance(value, dict) else {"_raw": value}
    return None, {}


def env():
    """jinja2 with stand-ins for the Ansible filters the role's templates and list variables use."""
    e = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)

    def flatten(value):
        out = []
        for item in value:
            out.extend(flatten(item) if isinstance(item, (list, tuple)) else [item])
        return out

    e.filters.update({
        "to_json": json.dumps,
        "bool": lambda v: v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on"),
        "quote": shlex.quote,
        "dict2items": lambda d: [{"key": k, "value": v} for k, v in d.items()],
        "flatten": flatten,
        "extract": lambda key, container: container[key],
        "difference": lambda a, b: [x for x in a if x not in b],
    })
    return e


def expr(text, **context):
    """A `{{ ... }}` variable of vars/main.yml, evaluated to a Python value."""
    inner = text.strip()
    assert inner.startswith("{{") and inner.endswith("}}"), text
    return env().compile_expression(inner[2:-2].strip())(**context)


def render(template, **context):
    return env().from_string((ROLE / "templates" / template).read_text(encoding="utf-8")).render(**context)


def role_context(**over):
    context = dict(DEFAULTS)
    context.update(VARS)
    context["relay_agent_vm_tools"] = TOOLS
    context.update(over)
    return context


class RoleShape(unittest.TestCase):
    def test_every_yaml_file_parses(self):
        for path in role_files(".yml"):
            with self.subTest(path=path.name):
                self.assertIsNotNone(yaml.safe_load(path.read_text(encoding="utf-8")))

    def test_main_imports_every_task_file_once(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        imported = [t["ansible.builtin.import_tasks"] for t in main]
        on_disk = sorted(p.name for p in (ROLE / "tasks").glob("*.yml") if p.name not in ("main.yml", "apt_repo.yml"))
        self.assertEqual(sorted(imported), on_disk)
        self.assertEqual(imported[:3], ["preflight.yml", "manifest.yml", "build_guard.yml"])
        self.assertEqual(imported[-2:], ["exclusions.yml", "checks.yml"])

    def test_preflight_and_manifest_run_on_every_tag(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        for task in main[:2]:
            self.assertEqual(task["tags"], ["always"])

    def test_lf_line_endings(self):
        # A CRLF script or unit would not run on the machine it is copied to.
        for path in role_files(".yml", ".j2", ".py", ".sh"):
            with self.subTest(path=path.name):
                self.assertNotIn(b"\r", path.read_bytes())

    def test_only_builtin_modules(self):
        # The build job needs ansible-core and no collection.
        for name, task in all_tasks():
            module, _ = module_of(task)
            with self.subTest(file=name, task=task.get("name")):
                self.assertIsNotNone(module)
                self.assertTrue(module.startswith("ansible.builtin."), module)


# The Ansible (ansible-core) filters and tests the role uses beyond jinja2's own. A name outside jinja2 and
# these two lists fails test_every_jinja_string_parses: a typo there would otherwise show only in a converge.
ANSIBLE_FILTERS = ("bool", "dict2items", "flatten", "extract", "difference", "intersect", "unique", "to_json",
                   "to_nice_json", "from_json", "quote", "regex_escape")
ANSIBLE_TESTS = ("match", "search", "changed")


class JinjaSyntax(unittest.TestCase):
    def setUp(self):
        self.env = jinja2.Environment()
        self.env.filters.update({name: (lambda *a, **k: None) for name in ANSIBLE_FILTERS})
        self.env.tests.update({name: (lambda *a, **k: True) for name in ANSIBLE_TESTS})
        self.count = 0

    def visit(self, value, where):
        if isinstance(value, dict):
            for key, inner in value.items():
                if key in ("that", "when", "failed_when", "changed_when"):
                    for condition in inner if isinstance(inner, list) else [inner]:
                        if isinstance(condition, str):
                            self.count += 1
                            with self.subTest(where=where, expression=condition[:80]):
                                self.env.compile_expression(condition, undefined_to_none=False)
                self.visit(inner, where)
        elif isinstance(value, list):
            for inner in value:
                self.visit(inner, where)
        elif isinstance(value, str) and ("{{" in value or "{%" in value):
            self.count += 1
            with self.subTest(where=where, template=value[:80]):
                self.env.from_string(value)

    def test_every_jinja_string_parses(self):
        # Syntax, and that every filter and test named exists in jinja2 or in the lists above. What an
        # expression evaluates to under Ansible is the converge check's.
        for path in role_files(".yml"):
            self.visit(yaml.safe_load(path.read_text(encoding="utf-8")), path.name)
        for path in role_files(".j2"):
            self.count += 1
            with self.subTest(template=path.name):
                self.env.from_string(path.read_text(encoding="utf-8"))
        self.assertGreater(self.count, 200)


class ManifestSelection(unittest.TestCase):
    def test_the_manifest_is_the_schema_the_role_reads(self):
        self.assertEqual(MANIFEST["schema"], VARS["relay_agent_vm_manifest_schema"])
        self.assertTrue(DEFAULTS["relay_agent_vm_tool_manifest_path"].endswith("/../dev_worker/files/tool-manifest.json"))

    def test_every_manifest_tool_is_installed_or_excluded(self):
        self.assertEqual(sorted(set(NAMES) - set(TOOLS)), [], "installed here but not in the manifest")
        self.assertEqual(sorted(set(EXCLUDED) - set(TOOLS)), [], "excluded here but not in the manifest")
        self.assertEqual(sorted(set(NAMES) & set(EXCLUDED)), [], "both installed and excluded")
        self.assertEqual(sorted(set(TOOLS) - set(NAMES) - set(EXCLUDED)), [],
                         "in the manifest, neither installed nor excluded: decide in vars/main.yml")
        self.assertEqual(len(NAMES), len(set(NAMES)))
        for name, reason in EXCLUDED.items():
            self.assertTrue(isinstance(reason, str) and len(reason) > 10, name)

    def test_each_tool_is_in_a_group_whose_tasks_can_install_it(self):
        for group, names in GROUPS.items():
            for name in names:
                with self.subTest(tool=name):
                    self.assertIn(TOOLS[name]["install"], HANDLED[group])

    def test_bundled_tools_come_with_a_tool_that_is_taken(self):
        for name in NAMES:
            if TOOLS[name]["install"] == "bundled":
                self.assertIn(TOOLS[name]["bundled_with"], NAMES, name)

    def test_plan_a4_contents_and_exclusions(self):
        for name in A4_TAKEN:
            self.assertIn(name, NAMES)
        for name in A4_EXCLUDED_TOOLS:
            self.assertIn(name, EXCLUDED)
        for package in A4_EXCLUDED_PACKAGES:
            self.assertIn(package, VARS["relay_agent_vm_excluded_packages"])

    def test_no_installed_package_is_an_excluded_one(self):
        installed = {p for n in NAMES for p in TOOLS[n].get("packages", [])}
        installed |= set(VARS["relay_agent_vm_os_packages"]) | set(VARS["relay_agent_vm_playwright_packages"])
        self.assertEqual(sorted(installed & set(VARS["relay_agent_vm_excluded_packages"])), [])
        self.assertEqual([p for p in installed if "ssh" in p], [])

    def test_the_apt_repositories_are_the_three_with_a_keyring(self):
        repos = {TOOLS[n]["apt_repo"] for n in NAMES if "apt_repo" in TOOLS[n]}
        self.assertEqual(repos, set(VARS["relay_agent_vm_apt_keyrings"]))
        self.assertNotIn("cloudflare", repos)
        for repo in repos:
            self.assertIn(repo, MANIFEST["apt_repos"])

    def test_the_list_variables_are_the_manifests(self):
        context = role_context()
        self.assertEqual(expr(VARS["relay_agent_vm_tool_names"], **context), NAMES)
        context["relay_agent_vm_tool_names"] = NAMES
        self.assertEqual(sorted(expr(VARS["relay_agent_vm_tools_skipped"], **context)), sorted(EXCLUDED))
        for variable, group in (("relay_agent_vm_base_packages", "base"), ("relay_agent_vm_docker_packages", "docker"),
                                ("relay_agent_vm_toolchain_packages", "toolchains")):
            want = [p for n in GROUPS[group] if TOOLS[n]["install"] == "apt" for p in TOOLS[n]["packages"]]
            self.assertEqual(expr(VARS[variable], **context), want, variable)
        self.assertEqual(expr(VARS["relay_agent_vm_docker_packages"], **context),
                         ["docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin", "docker-compose-plugin"])

    def test_no_version_of_the_manifest_is_repeated_in_the_role(self):
        text = "\n".join(line for p in role_files(".yml", ".j2") if "tests" not in p.parts for line in code_lines(p))
        for name in NAMES:
            version = TOOLS[name].get("version", "")
            if re.fullmatch(r"v?[0-9]+[.][0-9]+[.][0-9]+", version):
                with self.subTest(tool=name):
                    self.assertNotIn(version, text)
        for name in ("qwen-node",):
            self.assertNotIn(TOOLS[name]["sha256"], text)

    def test_the_role_reads_no_dev_worker_variable(self):
        # The dev_worker role's variables resolve only inside that role (its defaults/main.yml says why).
        for path in role_files(".yml", ".j2"):
            for n, line in enumerate(code_lines(path), 1):
                with self.subTest(path=path.name, line=n):
                    self.assertIsNone(re.search(r"\bdev_worker_[a-z0-9_]+\b", line), line)

    def test_playwright_is_libraries_only(self):
        packages = VARS["relay_agent_vm_playwright_packages"]
        self.assertEqual(len(packages), len(set(packages)))
        self.assertGreater(len(packages), 60)
        self.assertEqual([p for p in packages if "playwright" in p or "chromium" in p or "firefox" in p], [])
        self.assertIn("playwright", MANIFEST["not_installed"])


class Renders(unittest.TestCase):
    def test_daemon_json_defaults(self):
        daemon = json.loads(render("daemon.json.j2", **role_context()))
        self.assertEqual(daemon["data-root"], "/workspace/docker")
        self.assertEqual(daemon["default-address-pools"], [{"base": "10.251.0.0/16", "size": 24}])
        self.assertEqual(daemon["features"], {"containerd-snapshotter": False})
        self.assertNotIn("hosts", daemon)
        self.assertTrue(daemon["live-restore"])

    def test_daemon_json_without_the_image_store_key_and_with_two_pools(self):
        daemon = json.loads(render("daemon.json.j2", **role_context(
            relay_agent_vm_docker_containerd_snapshotter=None,
            relay_agent_vm_docker_address_pools=[{"base": "10.251.0.0/16", "size": 24}, {"base": "10.252.0.0/16", "size": 26}])))
        self.assertNotIn("features", daemon)
        self.assertEqual(len(daemon["default-address-pools"]), 2)

    def test_the_default_pool_is_the_plans(self):
        self.assertEqual(DEFAULTS["relay_agent_vm_docker_address_pools"], [{"base": "10.251.0.0/16", "size": 24}])

    def overlaps(self, base, forbidden):
        docker = yaml.safe_load((ROLE / "tasks/docker.yml").read_text(encoding="utf-8"))
        task = next(t for t in docker if "relay_agent_vm_docker_pool_overlaps" in (t.get("vars") or {}))
        text = task["vars"]["relay_agent_vm_docker_pool_overlaps"]
        return int(env().from_string(text).render(item={"base": base, "size": 24},
                                                  relay_agent_vm_docker_pool_forbidden=forbidden).strip())

    def test_the_pool_check_refuses_what_a_guest_must_reach(self):
        forbidden = VARS["relay_agent_vm_docker_pool_forbidden_cidrs"]
        self.assertEqual(sorted(forbidden), ["10.244.0.0/16", "10.55.0.0/23", "10.96.0.0/12", "192.168.0.0/23"])
        self.assertEqual(self.overlaps("10.251.0.0/16", forbidden), 0)
        self.assertEqual(self.overlaps("172.20.0.0/16", forbidden), 0)
        self.assertEqual(self.overlaps("192.168.0.0/20", forbidden), 1)  # dockerd's own last pool, in /20s
        self.assertEqual(self.overlaps("10.100.0.0/16", forbidden), 1)  # inside the service /12
        self.assertEqual(self.overlaps("10.55.1.0/24", forbidden), 1)
        self.assertEqual(self.overlaps("10.0.0.0/8", forbidden), 3)
        self.assertEqual(self.overlaps("10.251.0.0/16", forbidden + ["10.251.7.0/24"]), 1)  # the agent segment, once set

    def test_the_tools_parity_command_skips_exactly_the_excluded_tools(self):
        text = render("tools-parity.j2", **role_context(relay_agent_vm_tools_skipped=list(EXCLUDED)))
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertEqual(sorted(re.findall(r"^  --skip (\S+) \\$", text, re.M)), sorted(EXCLUDED))
        self.assertIn("--manifest /usr/local/lib/relay-agent-vm/tool-manifest.json", text)
        self.assertTrue(text.rstrip().endswith('"$@"'))

    def test_the_harness_units_get_the_tool_path(self):
        text = render("relay-toolchain-env.conf.j2", **role_context())
        path = re.search(r"^Environment=PATH=(.*)$", text, re.M).group(1).split(":")
        self.assertEqual(path[:3], ["/home/relay/.npm-global/bin", "/opt/rust/cargo/bin", "/opt/qwen-pi/current/bin"])
        self.assertIn("/usr/bin", path)
        self.assertEqual(VARS["relay_agent_vm_harness_units"], ["relay-holder.service", "relay-turn-driver.service"])
        # The manifest's own probe environment for rust, and where its probes look for claude, codex and pi.
        for key, value in TOOLS["rust"]["probe"]["env"].items():
            self.assertIn("Environment=%s=%s\n" % (key, value), text)
        self.assertEqual(TOOLS["claude-code"]["probe"]["search_paths"], ["~/.npm-global/bin"])
        self.assertEqual(TOOLS["pi"]["probe"]["search_paths"], ["/opt/qwen-pi/current/bin"])
        self.assertEqual(DEFAULTS["relay_agent_vm_npm_dir"], ".npm-global")
        self.assertEqual(DEFAULTS["relay_agent_vm_pi_root"], "/opt/qwen-pi")


class GuestContractInTheTasks(unittest.TestCase):
    def test_nothing_is_started(self):
        for name, task in all_tasks():
            module, args = module_of(task)
            with self.subTest(file=name, task=task.get("name")):
                self.assertNotIn(args.get("state"), ("started", "restarted", "reloaded"))
                self.assertNotIn(module, ("ansible.builtin.service", "ansible.builtin.systemd", "ansible.builtin.systemd_service"))
                argv = args.get("argv") or str(args.get("_raw") or args.get("cmd") or "").split()
                if argv and argv[0] == "systemctl":
                    self.assertEqual(argv[1], "enable")
                    self.assertNotIn("--now", argv)

    def test_nothing_is_formatted_or_mounted(self):
        text = "\n".join(line for p in role_files(".yml", ".j2") if "tests" not in p.parts for line in code_lines(p))
        for word in ("mkfs", "filesystem:", "parted", "wipefs", "growpart", "resize2fs", "ansible.posix.mount"):
            self.assertNotIn(word, text)

    def test_no_key_password_or_secret_is_laid_down(self):
        for name, task in all_tasks():
            module, args = module_of(task)
            with self.subTest(file=name, task=task.get("name")):
                self.assertNotIn("authorized_key", module)
                if module == "ansible.builtin.user":
                    self.assertIn(args.get("password", "!"), ("!", "*"))
                    self.assertNotIn("generate_ssh_key", args)
                self.assertNotIn("no_log", task)  # nothing here handles a secret, so nothing needs hiding
        text = "\n".join(p.read_text(encoding="utf-8") for p in role_files(".yml", ".j2", ".py", ".sh"))
        for pattern in (r"BEGIN [A-Z ]*PRIVATE KEY", r"sk-ant-", r"ghp_[A-Za-z0-9]{20}", r"AKIA[0-9A-Z]{16}",
                        r"(?i)secret_id\s*[:=]", r"(?i)sops"):
            self.assertIsNone(re.search(pattern, text), pattern)

    def test_the_guest_units_are_pinned_and_not_copied_here(self):
        self.assertEqual(DEFAULTS["relay_agent_vm_guest_units_source_dir"], "")
        self.assertEqual(DEFAULTS["relay_agent_vm_guest_units_sha256"], {})
        self.assertEqual(DEFAULTS["relay_agent_vm_release_files"], [])
        vendored = [p.name for p in ROLE.rglob("*") if p.suffix in (".service", ".mount", ".path", ".socket", ".timer")]
        self.assertEqual(vendored, [], "the relay repository owns the units")
        files = VARS["relay_agent_vm_guest_unit_files"]
        self.assertEqual(sorted(f["name"] for f in files), [
            "relay-bootstrap.path", "relay-bootstrap.service", "relay-connector.service", "relay-guest.tmpfiles.conf",
            "relay-holder.service", "relay-identity-reset.service", "relay-turn-driver.service", "workspace.mount"])
        self.assertEqual({f["name"]: f["wanted_by"] for f in files if "wanted_by" in f}, {
            "relay-identity-reset.service": "sysinit.target", "workspace.mount": "multi-user.target",
            "relay-bootstrap.path": "multi-user.target"})
        for f in files:
            want = "/usr/lib/tmpfiles.d/relay-guest.conf" if f["name"].endswith(".conf") else "/usr/lib/systemd/system/" + f["name"]
            self.assertEqual(f["dest"], want)
        self.assertFalse(any(f["name"].endswith(".socket") for f in files))

    def test_the_units_of_a_relay_checkout_when_one_is_given(self):
        # RELAY_GUEST_UNITS=<relay>/deploy/vm-guest: the role's list is that directory's, and each unit's
        # [Install] section is where the role expects its link.
        source = os.environ.get("RELAY_GUEST_UNITS")
        if not source:
            self.skipTest("RELAY_GUEST_UNITS not set: the role's unit list was not compared with the relay repository")
        there = sorted(p.name for p in Path(source).iterdir() if p.name != "README.md")
        files = VARS["relay_agent_vm_guest_unit_files"]
        self.assertEqual(there, sorted(f["name"] for f in files))
        for f in files:
            text = (Path(source) / f["name"]).read_text(encoding="utf-8")
            wanted = re.findall(r"^WantedBy=(\S+)$", text, re.M)
            self.assertEqual(wanted, [f["wanted_by"]] if "wanted_by" in f else [], f["name"])
            for line in text.splitlines():
                if line.startswith("User="):
                    self.assertEqual(line, "User=" + DEFAULTS["relay_agent_vm_user"])
        for path in VARS["relay_agent_vm_release_required"]:
            self.assertIn("/opt/relay/" + path, "\n".join((Path(source) / f["name"]).read_text(encoding="utf-8")
                                                          for f in files) + (Path(source) / "README.md").read_text(encoding="utf-8"))
        mount = (Path(source) / "workspace.mount").read_text(encoding="utf-8")
        self.assertIn("Where=" + DEFAULTS["relay_agent_vm_workspace_mount"] + "\n", mount)

    def test_the_checks_settings_are_what_the_image_check_reads(self):
        tasks = yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))
        settings = next(t for t in tasks if "relay_agent_vm_image_check_settings" in (t.get("vars") or {}))
        keys = set(settings["vars"]["relay_agent_vm_image_check_settings"])
        self.assertEqual(keys, set(check.LIST_KEYS) | set(check.TEXT_KEYS) | {"uid", "gid"})

    def test_kernel_steps_are_off_only_in_the_container_check(self):
        self.assertIs(DEFAULTS["relay_agent_vm_kernel_checks"], True)
        converge = yaml.safe_load((ROLE / "tests/converge/vars.yml").read_text(encoding="utf-8"))
        self.assertEqual(converge, {"relay_agent_vm_kernel_checks": False})


def settings(**over):
    c = {
        "excluded_packages": VARS["relay_agent_vm_excluded_packages"],
        "excluded_units": VARS["relay_agent_vm_excluded_units"],
        "excluded_commands": VARS["relay_agent_vm_excluded_commands"],
        "excluded_home_paths": VARS["relay_agent_vm_excluded_home_paths"],
        "excluded_system_paths": VARS["relay_agent_vm_excluded_system_paths"],
        "required_packages": TOOLS["qemu-guest-agent"]["packages"],
        "user": DEFAULTS["relay_agent_vm_user"], "group": DEFAULTS["relay_agent_vm_group"],
        "uid": DEFAULTS["relay_agent_vm_uid"], "gid": DEFAULTS["relay_agent_vm_gid"],
        "workspace_mount": DEFAULTS["relay_agent_vm_workspace_mount"],
        "docker_address_pools": DEFAULTS["relay_agent_vm_docker_address_pools"],
        "unit_files": VARS["relay_agent_vm_guest_unit_files"],
        "release_root": VARS["relay_agent_vm_release_root"],
        "release_files": [],
        "release_required": VARS["relay_agent_vm_release_required"],
    }
    c.update(over)
    return c


DPKG_OK = ("Package: qemu-guest-agent\nStatus: install ok installed\nVersion: 1\n\n"
           "Package: docker-ce\nStatus: install ok installed\nVersion: 1\n")


class FakeImage:
    """An image root that passes every check; a test then breaks one thing."""

    def __init__(self, tmp):
        self.root = Path(tmp)
        self.write("var/lib/dpkg/status", DPKG_OK)
        self.write("etc/passwd", "root:x:0:0:root:/root:/bin/bash\nrelay:x:2000:2000::/home/relay:/bin/bash\n")
        self.write("etc/group", "root:x:0:\nrelay:x:2000:\ndocker:x:988:relay\n")
        (self.root / "root").mkdir()
        self.write("home/relay/.npmrc", "prefix=/home/relay/.npm-global\n")
        for unit in VARS["relay_agent_vm_guest_unit_files"]:
            self.write(unit["dest"], "[Unit]\n")
            if "wanted_by" in unit:
                self.write("etc/systemd/system/%s.wants/%s" % (unit["wanted_by"], unit["name"]), "")
        self.write("etc/systemd/system/multi-user.target.wants/docker.service", "")
        self.write("etc/docker/daemon.json", json.dumps({
            "data-root": "/workspace/docker", "default-address-pools": [{"base": "10.251.0.0/16", "size": 24}]}))
        self.write("etc/systemd/system/docker.service.d/10-relay-workspace.conf", "# why\n[Unit]\nRequiresMountsFor=/workspace\n")
        self.write("usr/lib/systemd/system/qemu-guest-agent.service", "[Unit]\n")
        self.write("etc/sysctl.d/99-kernel-panic.conf", "# managed\nkernel.panic=10\nkernel.panic_on_oops=0\n")
        self.write("etc/apparmor.d/bwrap-userns", "profile\n")
        self.write("etc/machine-id", "0123456789abcdef0123456789abcdef\n")

    def write(self, path, text):
        full = self.root / path.lstrip("/")
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8", newline="\n")
        return full

    def remove(self, path):
        (self.root / path.lstrip("/")).unlink()

    def run(self, config=None, **flags):
        out = io.StringIO()
        code = check.run(str(self.root), check.load_config(str(self.write("config.json", json.dumps(config or settings())))),
                         out=out, **flags)
        lines = out.getvalue().splitlines()
        return code, [line for line in lines if line.startswith("FAIL")], lines


def quiet_main(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return check.main(argv)


class ImageCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.image = FakeImage(self._tmp.name)

    def fails(self, expected, **flags):
        code, failed, lines = self.image.run(**flags)
        self.assertEqual(code, 1, lines)
        self.assertEqual(len(failed), 1, failed)
        self.assertIn(expected, failed[0])
        self.assertRegex(lines[-1], r"^relay-agent-vm-image-check: [0-9]+ checks, 1 failed$")
        return failed[0]

    def test_a_clean_image_passes(self):
        code, failed, lines = self.image.run()
        self.assertEqual((code, failed), (0, []))
        self.assertRegex(lines[-1], r"^relay-agent-vm-image-check: [0-9]+ checks, 0 failed$")
        # The line the role's assert and the converge check look for.
        self.assertRegex(lines[-1], r", 0 failed$")
        self.assertGreater(len(lines), 30)

    def test_an_excluded_package_fails_in_every_state_that_leaves_files(self):
        for state in ("install ok installed", "deinstall ok config-files", "install ok half-configured", "install ok unpacked"):
            with self.subTest(state=state):
                self.image.write("var/lib/dpkg/status", DPKG_OK + "\nPackage: openssh-server\nStatus: %s\n" % state)
                self.fails("no package openssh-server")
        self.image.write("var/lib/dpkg/status", DPKG_OK + "\nPackage: openssh-server\nStatus: purge ok not-installed\n")
        self.assertEqual(self.image.run()[0], 0)

    def test_each_excluded_package_is_looked_for(self):
        for package in VARS["relay_agent_vm_excluded_packages"]:
            with self.subTest(package=package):
                self.image.write("var/lib/dpkg/status", DPKG_OK + "\nPackage: %s\nStatus: install ok installed\n" % package)
                self.fails("no package " + package)

    def test_the_guest_agent_must_be_installed(self):
        self.image.write("var/lib/dpkg/status", "Package: docker-ce\nStatus: install ok installed\n")
        self.fails("package qemu-guest-agent")

    def test_no_dpkg_status_is_a_failure_not_a_pass(self):
        self.image.remove("var/lib/dpkg/status")
        self.fails("packages")

    def test_an_excluded_unit_fails_wherever_it_is(self):
        for where in check.UNIT_DIRS:
            for unit in ("ssh.service", "ssh.socket", "ttyd.service", "caddy.service", "cloudflared.service"):
                with self.subTest(where=where, unit=unit):
                    path = self.image.write("%s/%s" % (where, unit), "[Unit]\n")
                    self.fails("no unit " + unit)
                    path.unlink()

    def test_an_excluded_command_fails(self):
        for command in VARS["relay_agent_vm_excluded_commands"]:
            with self.subTest(command=command):
                path = self.image.write("usr/local/bin/" + command, "")
                self.fails("no command " + command)
                path.unlink()

    def test_a_user_key_or_credential_fails_and_is_named(self):
        for home in ("root", "home/relay", "home/ubuntu"):
            for path in (".ssh/authorized_keys", ".ssh/id_ed25519", ".ssh/id_rsa.pub", ".claude/.credentials.json",
                         ".codex/auth.json", ".git-credentials", ".netrc", ".docker/config.json", ".kube/config",
                         ".config/gh/hosts.yml"):
                with self.subTest(home=home, path=path):
                    full = self.image.write("%s/%s" % (home, path), "x")
                    line = self.fails("no user key or credential file")
                    self.assertIn("/%s/%s" % (home, path), line)
                    full.unlink()

    def test_an_ssh_host_key_fails(self):
        self.image.write("etc/ssh/ssh_host_ed25519_key", "x")
        self.assertIn("/etc/ssh/ssh_host_ed25519_key", self.fails("no user key or credential file"))

    def test_an_npmrc_with_a_token_fails_and_the_token_is_not_printed(self):
        self.image.write("home/relay/.npmrc", "prefix=/home/relay/.npm-global\n//registry.example/:_authToken=tok-SENTINEL\n")
        code, failed, lines = self.image.run()
        self.assertEqual(code, 1)
        self.assertIn("/home/relay/.npmrc (holds an auth setting)", failed[0])
        self.assertNotIn("SENTINEL", "\n".join(lines))

    def test_the_relay_user_and_group_numbers(self):
        self.image.write("etc/passwd", "relay:x:999:2000::/home/relay:/bin/bash\n")
        self.fails("user relay with uid 2000 and gid 2000")
        self.image.write("etc/passwd", "root:x:0:0:root:/root:/bin/bash\n")
        self.fails("user relay")
        self.image.write("etc/passwd", "relay:x:2000:2000::/home/relay:/bin/bash\n")
        self.image.write("etc/group", "relay:x:1001:\n")
        self.fails("group relay with gid 2000")

    def test_a_missing_unit_or_link_fails(self):
        self.image.remove("usr/lib/systemd/system/relay-connector.service")
        self.fails("guest unit relay-connector.service installed")
        self.image.write("usr/lib/systemd/system/relay-connector.service", "[Unit]\n")
        for link in ("sysinit.target.wants/relay-identity-reset.service", "multi-user.target.wants/workspace.mount",
                     "multi-user.target.wants/relay-bootstrap.path"):
            with self.subTest(link=link):
                self.image.remove("etc/systemd/system/" + link)
                self.fails(link.split("/")[1] + " enabled")
                self.image.write("etc/systemd/system/" + link, "")

    def test_a_unit_the_bootstrap_starts_must_not_be_enabled(self):
        self.image.write("etc/systemd/system/multi-user.target.wants/relay-holder.service", "")
        self.fails("relay-holder.service not enabled")

    def test_docker_settings(self):
        good = {"data-root": "/workspace/docker", "default-address-pools": [{"base": "10.251.0.0/16", "size": 24}]}
        for change, expected in (
                ({"data-root": "/var/lib/docker"}, "docker data-root on the workspace"),
                ({"default-address-pools": [{"base": "172.17.0.0/16", "size": 24}]}, "docker address pool pinned"),
                ({"default-address-pools": []}, "docker address pool pinned"),
                ({"hosts": ["unix:///run/docker.sock", "tcp://0.0.0.0:2375"]}, "dockerd listens on no TCP address")):
            with self.subTest(expected=expected):
                self.image.write("etc/docker/daemon.json", json.dumps(dict(good, **change)))
                self.fails(expected)
        self.image.write("etc/docker/daemon.json", "{not json")
        self.fails("docker daemon.json")
        self.image.write("etc/docker/daemon.json", json.dumps(good))
        self.image.write("etc/systemd/system/docker.service.d/10-relay-workspace.conf", "[Unit]\n# RequiresMountsFor=/workspace\n")
        self.fails("docker.service waits for the workspace mount")
        self.image.write("etc/systemd/system/docker.service.d/10-relay-workspace.conf", "[Unit]\nRequiresMountsFor=/workspace\n")
        self.image.remove("etc/systemd/system/multi-user.target.wants/docker.service")
        self.fails("docker.service enabled")

    def test_kernel_panic_profile_guest_agent_unit_and_build_guard(self):
        self.image.write("etc/sysctl.d/99-kernel-panic.conf", "kernel.panic=0\n")
        self.fails("kernel.panic reboots a panicked guest")
        self.image.write("etc/sysctl.d/99-kernel-panic.conf", "kernel.panic=10\n")
        self.image.remove("etc/apparmor.d/bwrap-userns")
        self.fails("bwrap-userns AppArmor profile")
        self.image.write("etc/apparmor.d/bwrap-userns", "profile\n")
        self.image.remove("usr/lib/systemd/system/qemu-guest-agent.service")
        self.fails("qemu-guest-agent unit")
        self.image.write("usr/lib/systemd/system/qemu-guest-agent.service", "[Unit]\n")
        self.image.write("usr/sbin/policy-rc.d", "#!/bin/sh\nexit 101\n")
        self.fails("no leftover build guard")

    def test_release_content_only_when_asked(self):
        self.assertEqual(self.image.run()[0], 0)
        line = self.fails("release content below /opt/relay", require_release_content=True)
        for path in VARS["relay_agent_vm_release_required"]:
            self.assertIn(path, line)
        for path in VARS["relay_agent_vm_release_required"]:
            self.image.write("opt/relay/" + path, "x")
        self.assertEqual(self.image.run(require_release_content=True)[0], 0)
        code, failed, _ = self.image.run(settings(release_files=["/opt/relay/bin/extra"]))
        self.assertEqual((code, len(failed)), (1, 1))
        self.assertIn("release file /opt/relay/bin/extra", failed[0])

    def test_sealed(self):
        self.assertEqual(self.image.run()[0], 0)  # not asked: an unsealed build machine passes
        self.fails("sealed", sealed=True)
        self.image.write("etc/machine-id", "")
        self.fails("sealed", sealed=True)  # an empty file is not a first boot
        self.image.write("etc/machine-id", "uninitialized\n")
        self.assertEqual(self.image.run(sealed=True)[0], 0)
        self.image.remove("etc/machine-id")
        self.assertEqual(self.image.run(sealed=True)[0], 0)

    def test_bad_settings_exit_2(self):
        missing = os.path.join(self._tmp.name, "nope.json")
        self.assertEqual(quiet_main(["--root", self._tmp.name, "--config", missing]), 2)
        bad = self.image.write("bad.json", json.dumps(dict(settings(), excluded_packages="openssh-server")))
        self.assertEqual(quiet_main(["--root", self._tmp.name, "--config", str(bad)]), 2)
        bad = self.image.write("bad.json", json.dumps(dict(settings(), uid="x")))
        self.assertEqual(quiet_main(["--root", self._tmp.name, "--config", str(bad)]), 2)

    def test_numbers_may_arrive_as_strings(self):
        # Ansible may write the uid and gid as strings.
        self.assertEqual(self.image.run(settings(uid="2000", gid="2000"))[0], 0)

    def test_the_default_settings_path_is_below_the_root(self):
        self.image.write(check.DEFAULT_CONFIG, json.dumps(settings()))
        self.assertEqual(quiet_main(["--root", self._tmp.name]), 0)

    def test_it_reads_files_only(self):
        tree = ast.parse(CHECK.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported, {"argparse", "json", "os", "sys"})
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertEqual(calls & {"system", "popen", "remove", "unlink", "rmdir", "rename", "chmod", "chown", "makedirs",
                                  "mkdir", "write", "symlink"}, set())
        opens = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "open"]
        for call in opens:
            self.assertEqual(len(call.args), 1, "open() for reading only")


class Wiring(unittest.TestCase):
    def test_a_dedicated_playbook_for_a_group_the_inventory_does_not_have(self):
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))
        self.assertEqual(len(play), 1)
        self.assertEqual(play[0]["hosts"], "relay_agent_vm_image")
        self.assertEqual([r["role"] for r in play[0]["roles"]], ["relay_agent_vm"])
        inventory = (ROOT / "inventory/hosts.yml").read_text(encoding="utf-8")
        self.assertNotIn("relay_agent_vm_image", inventory)

    def test_no_other_play_carries_the_role(self):
        for path in sorted((ROOT / "ansible").glob("*.yml")):
            if path == PLAYBOOK:
                continue
            with self.subTest(path=path.name):
                self.assertIsNone(re.search(r"role:\s*relay_agent_vm\s*$", path.read_text(encoding="utf-8"), re.M))

    def test_the_role_refuses_a_host_of_the_inventory(self):
        preflight = yaml.safe_load((ROLE / "tasks/preflight.yml").read_text(encoding="utf-8"))
        refusal = next(t for t in preflight if t["name"] == "Refuse a host of the estate inventory")
        self.assertEqual(refusal["ansible.builtin.assert"]["that"],
                         ["group_names | difference(['ungrouped', 'relay_agent_vm_image']) | length == 0"])

    def test_no_address_is_allocated(self):
        # The agent segment (VLAN and subnet) is owner decision O1; docs/network-plan.md gets its row with S20b.
        self.assertEqual(DEFAULTS["relay_agent_vm_segment_cidr"], "")
        text = "\n".join(code_lines(ROLE / "defaults/main.yml"))
        self.assertEqual(sorted(set(re.findall(r"\b[0-9]{1,3}(?:[.][0-9]{1,3}){3}(?:/[0-9]{1,2})?", text))), ["10.251.0.0/16"])
        self.assertIn("operator decides (O1)", (ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.assertIn("docs/network-plan.md", (ROLE / "defaults/main.yml").read_text(encoding="utf-8"))

    def test_the_converge_check_is_not_privileged(self):
        text = (ROLE / "tests/test-converge-docker.sh").read_text(encoding="utf-8")
        run_line = text[text.index("docker run"):]
        for flag in ("--privileged", "--cap-add", "--network host", "--pid", "docker.sock"):
            self.assertNotIn(flag, run_line)


if __name__ == "__main__":
    unittest.main()
