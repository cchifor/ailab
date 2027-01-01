"""relay_agent_vm: the Relay agent VM image role (stages S17a, S17b and D13 of the relay VM-per-agent provider plan).

Offline: nothing is installed and no Ansible runs. The role applied to a real Ubuntu 24.04 is
ansible/roles/relay_agent_vm/tests/test-converge-docker.sh. Pinned here:

  * the manifest: the image's tool lists (vars/main.yml) and the dev_worker tool manifest agree in both
    directions, so a tool added to the manifest forces a decision; what plan A4 names is taken, what it excludes
    is not; the role repeats no version of the manifest and reads none of the dev_worker role's variables;
  * the renders (plain jinja2 with stand-ins for the few Ansible filters used; real Ansible is the converge
    check's): daemon.json has the data-root below the cache path and the pinned pool; the pool check's arithmetic
    refuses the ranges a guest must reach; the tools-parity command skips exactly the excluded tools;
  * plan D13: zram at half of memory and no disk swap; Docker's data-root below the cache path; cloud-init purged
    and kept off; no OpenBao client and no `cred` helper; a network file of the role's own with no address; and nothing for the nonce channel
    (owner decision O20 is open);
  * the cache disk is a switch, off by default (the first version has none): off, the image has no mount unit
    and docker.service waits for nothing, so Docker starts; on, the disk is mounted by label, never formatted,
    and docker.service requires it; the image check refuses half of either form;
  * the guest side of the parity probe: a path unit on request.json and a service whose probe step is the
    relay user's, no listener; the runner (files/relay-agent-vm-probe-run.py) against a stand-in `node`, and
    THE JOB'S OWN CODE (kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, deliver_probe) against the runner, with the paths and the
    pinned probe of kubernetes/apps/relay-agent-jobs/probe-config.yaml. The stand-in must be the first `node`
    on PATH or the test aborts. These cases need a POSIX file system and are skipped elsewhere;
  * the guest contract in the tasks: nothing is started, nothing is formatted, no key or password is laid down,
    only ansible.builtin modules are used; what a relay release holds is not copied into this repository and not
    listed in the role: the tasks and the image check follow the release's own list; nothing of it goes to a place
    the role does not take; claude, codex, pi, fd and rg are on the guest launcher's own path; the hub's CA is
    certificates and no key;
  * the image check (files/relay-agent-vm-image-check.py) against a fake image root: a clean image passes, and
    each excluded package, unit, command, key or credential, and each missing part of the contract, fails it;
    it reads files only and never prints a file's content;
  * the state of Ubuntu's archives (tasks/apt_snapshot.yml): the packages are upgraded to it with the kernel held, no step of the role names
    a state or a source of its own, the finished image is held to none; and what the role's program says of the lists of packages
    (files/relay-agent-vm-apt-snapshot.py) with stand-ins for python-apt;
  * the wiring: a dedicated playbook for a group that the estate inventory does not have, and site.yml does not
    carry the role; the role types no agent address (docs/network-plan.md allocates them).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
"""
import ast
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/relay_agent_vm"
MANIFEST_PATH = ROOT / "ansible/roles/dev_worker/files/tool-manifest.json"
CHECK = ROLE / "files/relay-agent-vm-image-check.py"
RUNNER = ROLE / "files/relay-agent-vm-probe-run.py"
PLAYBOOK = ROOT / "ansible/relay-agent-vm-image.yml"
# The other side of the parity probe: the Job's settings, its pinned probe and its driver.
JOBS_TREE = ROOT / "kubernetes/apps/relay-agent-jobs"
JOB_SCRIPT = ROOT / "kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py"
# The runner needs O_NOFOLLOW, owners and modes: a POSIX file system (WSL's own, not a Windows drive).
POSIX = os.name == "posix" and hasattr(os, "O_NOFOLLOW")

MANIFEST = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
TOOLS = MANIFEST["tools"]
VARS = yaml.safe_load((ROLE / "vars/main.yml").read_text(encoding="utf-8"))
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
GROUPS = VARS["relay_agent_vm_tool_groups"]
NAMES = [n for g in GROUPS.values() for n in g]
EXCLUDED = VARS["relay_agent_vm_tools_excluded"]
# What the role has the digests of, beside the manifest: vars/main.yml reads the same two files.
DIGESTS, RUST = (json.loads((ROLE / "files" / name).read_text(encoding="utf-8")) for name in ("download-digests.json", "rust-toolchain.json"))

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
A4_EXCLUDED_PACKAGES = ["openssh-server", "ttyd", "caddy", "cloudflared", "cloud-init", "openbao", "vault"]
PROGRAMS, SEARCH = VARS["relay_agent_vm_guest_programs"], VARS["relay_agent_vm_search_programs"]
HUB_CA = VARS["relay_agent_vm_guest_site_content"]["hub-ca"]["path"]
RECORD = VARS["relay_agent_vm_release_record"]
BROWSER_PROFILE = "etc/apparmor.d/relay-agent-chromium"
PRESET = "/usr/lib/systemd/system-preset/00-relay-guest.preset"
CERTIFICATE = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
sys.path[:0] = [str(ROOT / "scripts"), str(JOB_SCRIPT.parent), str(Path(__file__).parent)]  # for what the Job's driver imports, and the made-up release
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_guest_release as made  # noqa: E402
# The harness versions the made-up release names: what its turn driver reads the screens of.
SCREENS = next(need["screensOf"] for need in made.NEEDS if "screensOf" in need)
_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_image_check", CHECK)
    check = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(check)
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_base_image", ROLE / "tests/base-image-kernel.py")
    base_image = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(base_image)
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_apt_snapshot", ROLE / "files/relay-agent-vm-apt-snapshot.py")
    snapshot = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(snapshot)
    if POSIX:
        _spec = importlib.util.spec_from_file_location("relay_agent_vm_probe_run", RUNNER)
        runner = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(runner)
    _spec = importlib.util.spec_from_file_location("relay_agent_vm_job_for_the_image_test", JOB_SCRIPT)
    job = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(job)
finally:
    sys.dont_write_bytecode = _bytecode


def jobs_config():
    """jobs.json of the committed probe-config.yaml: what the probe Job is given."""
    for document in yaml.safe_load_all((JOBS_TREE / "probe-config.yaml").read_text(encoding="utf-8")):
        if document and "jobs.json" in (document.get("data") or {}):
            return json.loads(document["data"]["jobs.json"])
    raise AssertionError("probe-config.yaml has no jobs.json")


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


def openpgp_keys(armoured):
    """The fingerprints of the primary keys in an ASCII-armoured file of version 4 public keys (RFC 9580, 4.2 and 5.5.4)."""
    blocks = re.findall(r"-----BEGIN PGP PUBLIC KEY BLOCK-----\n(?:[A-Za-z]+: .*\n)*\n([A-Za-z0-9+/=\n]+?)\n=[A-Za-z0-9+/]{4}\n-----END", armoured)
    if len(blocks) != 1 or armoured.count("-----BEGIN") != 1:
        raise AssertionError("not one block of public keys")
    data, at, found = base64.b64decode(blocks[0]), 0, []
    while at < len(data):
        first, size = data[at], data[at + 1]
        if first & 0x40:  # the new form: one, two or five octets of length
            tag, at = first & 0x3F, at + 2
            if 192 <= size < 224:
                size, at = ((size - 192) << 8) + data[at] + 192, at + 1
            elif size == 255:
                size, at = int.from_bytes(data[at:at + 4], "big"), at + 4
        else:  # the old form: the low two bits say how many octets
            tag, octets = (first >> 2) & 0x0F, 1 << (first & 3)
            size, at = int.from_bytes(data[at + 1:at + 1 + octets], "big"), at + 1 + octets
        body, at = data[at:at + size], at + size
        if tag in (5, 7):
            raise AssertionError("a secret key")
        if tag == 6:
            if body[0] != 4:
                raise AssertionError("not a version 4 key")
            found.append(hashlib.sha1(b"\x99" + len(body).to_bytes(2, "big") + body).hexdigest().upper())
    return found


def combine(a, b, recursive=False):
    """Ansible's `combine` of two mappings."""
    both = {**a, **b}
    if recursive:
        both.update({k: combine(a[k], b[k], True) for k in b if isinstance(a.get(k), dict) and isinstance(b[k], dict)})
    return both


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
        "combine": combine,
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
    context.update(relay_agent_vm_download_digests=DIGESTS, relay_agent_vm_rust=RUST)
    context["relay_agent_vm_tools"] = TOOLS
    context.update(over)
    context["relay_agent_vm_browser_dirs"] = [env().from_string(d).render(**context) for d in context["relay_agent_vm_browser_dirs"]]
    return context


def profile_attaches(text):
    """The pattern of the paths that the one profile of an AppArmor file attaches to. There `*` is any characters but a slash,
    `{a,b}` one of the two, `[0-9]` one character, and a variable one of its values."""
    path, = re.findall(r"^profile \S+ (\S+) flags=\(unconfined\) \{$", text, re.M)
    for name, words in re.findall(r"^(@\{\w+\}) = (.+)$", text, re.M):
        path = path.replace(name, "{%s}" % ",".join(words.split()))
    meaning = {"*": "[^/]*", "{": "(?:", ",": "|", "}": ")"}
    return re.compile(r"\A" + re.sub(r"\[[^]]+\]|.", lambda m: meaning.get(m[0], m[0] if m[0][1:] else re.escape(m[0])), path) + r"\Z")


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
        # The upgrade: with nothing that starts by itself beside it, and before anything is installed.
        at = imported.index("apt_snapshot.yml")
        self.assertEqual(imported[at - 2:at + 2], ["build_guard.yml", "own_upgrades.yml", "apt_snapshot.yml", "packages.yml"])

    def test_preflight_and_manifest_run_on_every_tag(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        for task in main[:2]:
            self.assertEqual(task["tags"], ["always"])

    def test_no_run_installs_a_package_without_the_build_guard(self):
        """A run may be limited by a tag, and packages are installed under many tags. So the guard is laid down on every tag, before
        the first of them, and is taken away on every tag, in the last file."""
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        tasks = [(entry, task) for entry in main
                 for task in walk(yaml.safe_load((ROLE / "tasks" / entry["ansible.builtin.import_tasks"]).read_text(encoding="utf-8")))]
        guard = [i for i, (_, task) in enumerate(tasks) if "/usr/sbin/policy-rc.d" in (module_of(task)[1].get("dest"), module_of(task)[1].get("path"))]
        installs = [i for i, (_, task) in enumerate(tasks)
                    if module_of(task)[0] == "ansible.builtin.apt" and module_of(task)[1].get("state") != "absent"]
        self.assertEqual([module_of(tasks[i][1])[1].get("state", "laid down") for i in guard], ["laid down", "absent"])
        self.assertTrue(installs)
        self.assertTrue(guard[0] < min(installs) and max(installs) < guard[1])
        for i in guard:
            self.assertIn("always", tasks[i][0]["tags"] + tasks[i][1].get("tags", []))

    def test_ubuntus_own_upgrades_are_over_before_the_first_install(self):
        """Whoever upgrades holds apt's lock, and the build machine's own timers run. So on every tag, and in this order: no new one can
        begin, the one that runs is waited for and not stopped, the units are off."""
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        files = [entry["ansible.builtin.import_tasks"] for entry in main]
        apt = {name for name, task in all_tasks() if module_of(task)[0] == "ansible.builtin.apt"}
        own = files.index("own_upgrades.yml")
        self.assertEqual(main[own]["tags"], ["always"])
        self.assertLess(own, min(files.index(name) for name in apt if name in files))
        look, stop, wait, mask = yaml.safe_load((ROLE / "tasks/own_upgrades.yml").read_text(encoding="utf-8"))
        self.assertEqual(look["ansible.builtin.stat"], {"path": "/run/systemd/system"})
        e = env()
        e.tests["search"] = lambda value, pattern: re.search(pattern, value) is not None
        e.filters["regex_replace"] = lambda value, pattern, text: re.sub(pattern, text, value)

        def each(task):
            return e.compile_expression(task["loop"].strip()[2:-2].strip())(**role_context())
        for task, verb, units in ((stop, "stop", ["apt-daily.timer", "apt-daily-upgrade.timer"]),
                                  (wait, "is-active", ["apt-daily.service", "apt-daily-upgrade.service"])):
            self.assertEqual(task["ansible.builtin.command"]["argv"], ["systemctl", verb, "{{ item }}"])
            self.assertEqual(each(task), units)
            self.assertEqual(task["when"], look["register"] + ".stat.exists")  # a container has no systemd that runs
        over, stops = e.compile_expression(wait["until"]), e.compile_expression(str(wait["failed_when"]))
        # What `systemctl is-active` says of a unit of `Type=oneshot` while it works is `activating`. An upgrade that is not over at the
        # end of the wait stops the build: `failed_when: false` would go on.
        for said, ends in (("inactive", True), ("failed", True), ("activating", False), ("active", False), ("deactivating", False), ("", False)):
            self.assertEqual((over(**{wait["register"]: {"stdout": said}}), stops(**{wait["register"]: {"stdout": said}})), (ends, not ends), said)
        self.assertGreaterEqual(wait["retries"] * wait["delay"], 600)
        self.assertEqual(mask["ansible.builtin.file"], {"src": "/dev/null", "dest": "/etc/systemd/system/{{ item }}", "state": "link"})
        self.assertEqual(each(mask), VARS["relay_agent_vm_units_off"])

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
ANSIBLE_FILTERS = ("bool", "combine", "dict2items", "flatten", "extract", "difference", "intersect", "unique", "to_json",
                   "to_nice_json", "from_json", "quote", "regex_escape", "regex_replace", "regex_search", "dirname", "basename")
ANSIBLE_TESTS = ("match", "search", "changed", "version")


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

    def test_each_signing_key_is_a_file_of_the_role_with_the_fingerprint_written_down(self):
        """What apt takes from an added repository is worth as much as this file: no key is asked for on the build night."""
        tasks = {t["name"]: module_of(t) for name, t in all_tasks() if name == "apt_repo.yml"}
        module, key = tasks["Add the apt signing key of {{ relay_agent_vm_repo }}"]
        self.assertEqual((module, key["src"], key["dest"]), (
            "ansible.builtin.copy", "apt-keys/{{ relay_agent_vm_repo }}.asc", "{{ relay_agent_vm_apt_keyrings[relay_agent_vm_repo] }}"))
        prints = VARS["relay_agent_vm_apt_key_fingerprints"]
        self.assertEqual(sorted(prints), sorted(VARS["relay_agent_vm_apt_keyrings"]))
        self.assertEqual(sorted(p.name for p in (ROLE / "files/apt-keys").iterdir()), sorted(repo + ".asc" for repo in prints))
        for repo, wanted in prints.items():
            with self.subTest(repo=repo):
                # One key and no second one beside it, and public.
                self.assertEqual(openpgp_keys((ROLE / "files/apt-keys" / (repo + ".asc")).read_text(encoding="ascii")), [wanted])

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
        # Nor one of the harness versions a release names.
        for version in SCREENS.values():
            self.assertNotIn(version, text)

    def test_every_download_has_a_digest(self):
        """Nothing is unpacked, installed or run that is not signed (apt) or compared with a sha256 of this repository."""
        fetched, unpacked = [], []
        for name, task in all_tasks():
            module, args = module_of(task)
            with self.subTest(file=name, task=task["name"]):
                if module == "ansible.builtin.get_url":
                    self.assertRegex(args.get("checksum", ""), r"^sha256:\{\{ .+ \}\}$")
                    fetched.append(args["dest"])
                elif module == "ansible.builtin.unarchive":
                    self.assertNotRegex(args["src"], r"url|https?:")
                    unpacked.append(args["src"])
                elif module == "ansible.builtin.apt":
                    self.assertNotIn("deb", args)
                else:
                    # No other module fetches: no script from the network, no download by a shell.
                    self.assertNotIn(module, ("ansible.builtin.uri", "ansible.builtin.apt_key", "ansible.builtin.git", "ansible.builtin.pip"))
                    if module in ("ansible.builtin.shell", "ansible.builtin.command", "ansible.builtin.raw", "ansible.builtin.script"):
                        self.assertNotRegex(json.dumps(args), r"\b(curl|wget)\b|https?://|\| *(ba|da)?sh\b")
        self.assertEqual([src for src in unpacked if src not in fetched], [])
        self.assertGreaterEqual(len(fetched), 4)

    def test_each_downloaded_tool_has_the_digest_of_the_manifests_version(self):
        self.assertEqual(sorted(DIGESTS), sorted(n for n in NAMES if TOOLS[n]["install"] in ("binary", "tarball")))
        task = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/manifest.yml").read_text(encoding="utf-8"))}[
            "Stop when a download has no digest for the manifest's version"]
        e = env()
        e.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None

        def accepted(tools):
            context = role_context(relay_agent_vm_tools=tools, relay_agent_vm_tool_names=NAMES)
            names = e.compile_expression(task["loop"].strip()[2:-2].strip())(**context)
            self.assertEqual(sorted(names), sorted(DIGESTS))
            return all(e.compile_expression(c)(item=name, **context) for name in names for c in task["ansible.builtin.assert"]["that"])
        self.assertTrue(accepted(TOOLS))
        for name in DIGESTS:
            self.assertFalse(accepted({**TOOLS, name: {**TOOLS[name], "version": "9.9.9"}}), name)

    def test_the_rust_toolchain_is_one_version_with_a_digest_for_each_file(self):
        version, target = RUST["toolchain"], "x86_64-unknown-linux-gnu"
        self.assertRegex(version, r"^[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertEqual(RUST["source"], "https://static.rust-lang.org/")
        for path, digest in RUST["files"].items():
            self.assertRegex(digest, r"^[0-9a-f]{64}$", path)
        # The installer, the release's own list, and the parts of rustup's default profile that this list names.
        dated = {re.sub(r"^dist/[0-9]{4}-[0-9]{2}-[0-9]{2}/", "dist/<day>/", path) for path in RUST["files"]}
        self.assertEqual(dated, {"rustup/archive/%s/%s/rustup-init" % (RUST["rustup"], target), "dist/channel-rust-%s.toml" % version,
                                 *("dist/<day>/%s-%s-%s.tar.xz" % (part, version, target)
                                   for part in ("rustc", "cargo", "rust-std", "rust-docs", "rustfmt", "clippy"))})
        tasks = {t["name"]: t for name, t in all_tasks() if name == "toolchains.yml"}
        install = tasks["Install the Rust toolchain to /opt/rust (shared), from those files alone"]
        self.assertEqual(install["environment"]["RUSTUP_DIST_SERVER"], "file://{{ relay_agent_vm_rust_files }}")
        argv = [env().from_string(a).render(relay_agent_vm_rust=RUST, relay_agent_vm_rust_files="/x") for a in install["ansible.builtin.command"]["argv"]]
        self.assertEqual(argv, ["timeout", "900", "/x/rustup/archive/%s/%s/rustup-init" % (RUST["rustup"], target),
                                "-y", "--no-modify-path", "--default-toolchain", version])
        # No tool of the image is `stable`, and the check in the image asks for this version of Rust.
        tools = self.installed_from(SCREENS)
        self.assertEqual([n for n in NAMES if tools[n].get("version") in ("stable", "latest", "")], [])
        self.assertEqual((tools["rust"]["version"], tools["rust"]["match"]), (version, "exact"))

    def test_an_installer_has_a_time_limit(self):
        seen = []
        for name, task in all_tasks():
            argv = module_of(task)[1].get("argv") or []
            if any(re.search(r"rustup-init$|(^|/)npm(-cli\.js)?$", str(a)) for a in argv):
                with self.subTest(file=name, task=task["name"]):
                    self.assertIn("timeout", argv)
                    self.assertLessEqual(int(argv[argv.index("timeout") + 1]), 900)
                seen.append(name)
        self.assertEqual(sorted(set(seen)), ["harness.yml", "toolchains.yml"])

    def test_an_install_that_was_cut_off_is_no_finished_one(self):
        """The role again on a machine where it ended in the middle of an install. The question before the install is about a
        mark: the install writes it last, and begins with clearing what the mark is in. The downloads go on every run."""
        context = {"relay_agent_vm_tools": {"codex": {"packages": ["@openai/codex"], "version": "1.2.3"}},
                   "relay_agent_vm_npm_packages": "/npm", "relay_agent_vm_rust": {"toolchain": "1.2.3"}}

        def rendered(text, item="codex"):
            return env().from_string(text).render(item=item, **context)
        for name, missing, cleared, downloads in (
                ("harness.yml", "relay_agent_vm_clis_missing | length > 0", ["/npm/@openai/codex"], "{{ relay_agent_vm_npm_staging }}"),
                ("toolchains.yml", "not relay_agent_vm_rust_there.stat.exists", ["/opt/rust/rustup", "/opt/rust/cargo"],
                 "{{ relay_agent_vm_rust_files }}")):
            with self.subTest(file=name):
                tasks = yaml.safe_load((ROLE / "tasks" / name).read_text(encoding="utf-8"))
                at = next(i for i, t in enumerate(tasks) if "block" in t)
                question, install = tasks[at - 1], tasks[at]
                self.assertIn(missing, install["when"])
                self.assertIn(question["register"], json.dumps([install["when"], install.get("vars")]))
                clear, *steps, last = install["block"]
                mark = rendered(question["ansible.builtin.stat"]["path"])
                self.assertIn("1.2.3", mark, "the mark of another version says nothing about this one")
                self.assertEqual(rendered(last["ansible.builtin.copy"]["dest"]), mark)
                self.assertNotIn("/.installed", json.dumps(steps))
                items = clear["loop"] if isinstance(clear["loop"], list) else ["codex"]
                self.assertEqual([rendered(clear["ansible.builtin.file"]["path"], item) for item in items], cleared)
                self.assertEqual((clear["ansible.builtin.file"]["state"], mark.startswith(cleared[0] + "/")), ("absent", True))
                # Beside the install and not in it: no question about what is there already leaves this one out.
                gone = [t for t in walk(tasks) if module_of(t)[1].get("state") == "absent" and module_of(t)[1]["path"] == downloads]
                self.assertEqual([(t in tasks[at:], t.get("when")) for t in gone], [(True, None)])

    def installed_from(self, harness):
        """relay_agent_vm_tools as tasks/manifest.yml leaves it for a release that names `harness`."""
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/manifest.yml").read_text(encoding="utf-8"))}
        task = tasks["Take the harness versions the relay release names, exactly"]
        context = role_context(relay_agent_vm_release={"release": {"harness": harness}})
        for item in expr(task["loop"], **context):
            context["relay_agent_vm_tools"] = expr(task["ansible.builtin.set_fact"]["relay_agent_vm_tools"], item=item, **context)
        for name in ("Take the Node major the relay release's programs are tested on", "Take the Rust release whose files this role has the digests of"):
            context["relay_agent_vm_tools"] = expr(tasks[name]["ansible.builtin.set_fact"]["relay_agent_vm_tools"], **context)
        return context["relay_agent_vm_tools"]

    def test_the_image_has_exactly_the_harness_versions_the_release_names(self):
        self.assertEqual(SCREENS, {"codex": "0.159.1", "pi": "1.1.0"})
        tools = self.installed_from(SCREENS)
        for name, version in SCREENS.items():
            self.assertEqual(tools[name], {**TOOLS[name], "version": version, "match": "exact"})
        # The system Node is the release's too: the major its list names, whatever the dev-workers have.
        (major,) = [need["minimumVersion"] for need in made.NEEDS if need.get("path") == "/usr/bin/node"]
        self.assertEqual(tools["nodejs"], {**TOOLS["nodejs"], "version": major, "match": "major"})
        # Everything else is the manifest's, Claude Code among it: no release has captured its screen yet. Rust is `stable`
        # there, which is no version.
        theirs = {*SCREENS, "nodejs", "rust"}
        self.assertEqual({n: t for n, t in tools.items() if n not in theirs}, {n: t for n, t in TOOLS.items() if n not in theirs})
        self.assertNotIn("claude", VARS["relay_agent_vm_harness_from_release"])
        self.assertEqual(self.installed_from({**SCREENS, "claude": "2.0.1"})["claude-code"]["version"], "2.0.1")
        self.assertEqual(sorted(VARS["relay_agent_vm_harness_tools"]), sorted(VARS["relay_agent_vm_harness_programs"]))
        self.assertLessEqual(set(VARS["relay_agent_vm_harness_tools"].values()), set(GROUPS["harness"]))

    def npm_calls(self):
        """What the role asks npm for: {task name: the arguments after npm}."""
        calls = {}
        for _, task in all_tasks():
            argv = [str(a) for a in module_of(task)[1].get("argv") or []]
            at = [i for i, a in enumerate(argv) if a == "npm" or a.endswith("/npm-cli.js")]
            if at:
                calls[task["name"]] = [a for a in argv[at[0] + 1:] if a not in ("--no-audit", "--no-fund")]
        return calls

    def test_npm_installs_from_a_lock_and_from_nothing_else(self):
        self.assertEqual(self.npm_calls(), {
            "Fetch the packages the lock names, each compared with its integrity, no install scripts": ["ci", "--ignore-scripts"],
            # In place, of what the line above fetched: no version and no package of the registry.
            "Let each CLI finish its install there, and link its command": ["rebuild", "-g", "{{ relay_agent_vm_tools[item].packages[0] }}"],
            "Install Pi from it with the release's own npm, no install scripts": ["--prefix", "{{ relay_agent_vm_pi_release }}", "ci", "--ignore-scripts"]})
        tasks = {t["name"]: module_of(t) for name, t in all_tasks() if name == "harness.yml"}
        # Each of the two installs has the lock of the version that relay_agent_vm_tools names.
        tools = self.installed_from(SCREENS)
        for name, item, where in (("The lock file of each", "codex", "npm/codex/0.159.1/"), ("Pi's lock file", "pi", "npm/pi/1.1.0/")):
            self.assertEqual(env().from_string(tasks[name][1]["src"]).render(item=item, relay_agent_vm_tools=tools), where)
            self.assertTrue((ROLE / "files" / where / "package-lock.json").is_file())
        # Pi's code runs for the first time as the user who runs it in a guest.
        self.assertEqual(tasks["The built Pi runs (--version)"][1]["argv"][:4], ["runuser", "-u", "{{ relay_agent_vm_user }}", "--"])

    def test_a_lock_holds_every_package_and_there_is_one_for_each_version(self):
        tools = {**self.installed_from(SCREENS)}
        wanted = {(tool, tools[tool]["version"]) for tool in VARS["relay_agent_vm_harness_tools"].values()}
        have = {(p.parent.parent.name, p.parent.name) for p in (ROLE / "files/npm").rglob("package-lock.json")}
        self.assertEqual(sorted(wanted - have), [], "scripts/relay-agent-vm-npm-lock.sh makes one")
        # Renovate reads every package.json, and would raise the version in the directory of the old one.
        self.assertIn("ansible/roles/relay_agent_vm/files/npm/**", json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))["ignorePaths"])
        for tool, version in sorted(have):
            with self.subTest(tool=tool, version=version):
                own, lock = (json.loads((ROLE / "files/npm" / tool / version / name).read_text(encoding="utf-8")) for name in ("package.json", "package-lock.json"))
                (package,), packages = TOOLS[tool]["packages"], lock["packages"]
                self.assertEqual((own["dependencies"], lock["lockfileVersion"]), ({package: version}, 3))
                # `npm ci` refuses a lock that is not the package.json's.
                self.assertEqual(packages.pop("")["dependencies"], own["dependencies"])
                self.assertEqual(packages["node_modules/" + package]["version"], version)
                for path, one in packages.items():
                    self.assertRegex(one.get("integrity", ""), r"^sha512-[A-Za-z0-9+/]{86}==$", path)
                    self.assertTrue(one["resolved"].startswith("https://registry.npmjs.org/"), path)
                if tool == "pi":
                    family = {path: one["version"] for path, one in packages.items() if path.startswith("node_modules/" + package.split("/")[0] + "/")}
                    self.assertGreater(len(family), 5)
                    self.assertEqual(set(family.values()), {version}, "Pi beside packages of another Pi")
                else:
                    # All of it is below the CLI's own directory: that one is moved into the prefix and the rest is dropped.
                    self.assertEqual([path for path in packages if not (path + "/").startswith("node_modules/" + package + "/")], [])

    def test_the_role_stops_at_a_version_without_a_lock(self):
        tasks = {t["name"]: t for name, t in all_tasks() if name == "manifest.yml"}
        look, stop = tasks["Look for the npm lock of each harness version on the controller"], tasks["Stop when a harness version has no lock"]

        def accepted(harness):
            context = role_context(relay_agent_vm_tools=self.installed_from(harness), role_path=str(ROLE))
            results = [{"item": item, "stat": {"exists": Path(env().from_string(look["ansible.builtin.stat"]["path"]).render(item=item, **context)).is_file()}}
                       for item in expr(look["loop"], **context)]
            self.assertEqual([r["item"] for r in results], ["claude-code", "codex", "pi"])
            return all(env().compile_expression(c)(relay_agent_vm_npm_locks={"results": results}) for c in stop["ansible.builtin.assert"]["that"])
        self.assertTrue(accepted(SCREENS))
        # Versions that no pull request will bring a lock for.
        self.assertFalse(accepted({**SCREENS, "pi": "9.9.9"}))
        self.assertFalse(accepted({**SCREENS, "claude": "9.9.9"}))

    def test_the_image_is_checked_for_the_releases_versions_and_not_the_manifests(self):
        """The copy of the manifest in the image, read by the real checker: a newer Codex is as wrong as an older one."""
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))}
        task = tasks["The tool manifest as this image was built from it, the release's harness versions in it"]["ansible.builtin.copy"]
        self.assertEqual(task["dest"], "/usr/local/lib/relay-agent-vm/tool-manifest.json")
        e = env()
        e.filters["to_nice_json"] = lambda value: json.dumps(value, indent=4, sort_keys=True)
        text = e.from_string(task["content"]).render(relay_agent_vm_manifest=MANIFEST, relay_agent_vm_tools=self.installed_from(SCREENS))
        spec = importlib.util.spec_from_file_location("tools_parity_for_the_image_test", ROOT / "scripts/tools-parity.py")
        parity = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(parity)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tool-manifest.json"
            path.write_text(text, encoding="utf-8")
            tools = parity.load_manifest(str(path))
        self.assertEqual(sorted(tools), sorted(TOOLS))
        for name, version in SCREENS.items():
            self.assertTrue(parity.satisfies(version, tools[name]), name)
            self.assertFalse(parity.satisfies(TOOLS[name]["version"], tools[name]), name)
        self.assertTrue(parity.satisfies(TOOLS["claude-code"]["version"], tools["claude-code"]))
        self.assertEqual({k: v for k, v in json.loads(text).items() if k != "tools"}, {k: v for k, v in MANIFEST.items() if k != "tools"})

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
        self.assertEqual(daemon["data-root"], "/cache/docker")
        # The same path with and without a cache disk: only what is mounted there differs.
        self.assertEqual(json.loads(render("daemon.json.j2", **role_context(relay_agent_vm_cache_disk=True))), daemon)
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
        self.assertEqual(sorted(forbidden), ["10.244.0.0/16", "10.55.0.0/23", "10.96.0.0/12", "192.168.0.0/16"])
        self.assertEqual(self.overlaps("10.251.0.0/16", forbidden), 0)
        self.assertEqual(self.overlaps("172.20.0.0/16", forbidden), 0)
        self.assertEqual(self.overlaps("192.168.0.0/20", forbidden), 1)  # dockerd's own last pool, in /20s
        self.assertEqual(self.overlaps("192.168.64.0/20", forbidden), 1)  # no VLAN is there yet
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

    def test_the_browser_profile_attaches_to_playwrights_chromium_and_to_nothing_beside_it(self):
        text = render("apparmor-relay-agent-chromium.j2", **role_context())
        attaches = profile_attaches(text)
        caches = ["/home/relay/.cache/ms-playwright", "/run/relay/harness/.cache/ms-playwright"]
        self.assertEqual(role_context()["relay_agent_vm_browser_dirs"], caches)
        for cache in caches:
            for browser in ("chromium-1260/chrome-linux64/chrome", "chromium_headless_shell-1260/chrome-headless-shell-linux64/chrome-headless-shell",
                            "chromium-1148/chrome-linux/chrome", "chromium_headless_shell-1148/chrome-linux/headless_shell"):
                self.assertRegex(cache + "/" + browser, attaches)
            for other in ("chromium-1260/chrome-linux64/chrome_crashpad_handler", "chromium-1260/chrome", "chromium-1260/chrome-linux64/x/chrome",
                          "chromium/chrome-linux64/chrome", "firefox-1589/firefox/firefox", "webkit-2413/pw_run.sh", "chrome"):
                self.assertNotRegex(cache + "/" + other, attaches)
        for path in ("/usr/bin/unshare", "/usr/bin/chrome", "/home/other/.cache/ms-playwright/chromium-1260/chrome-linux64/chrome",
                     "/workspace/home/relay/.cache/ms-playwright/chromium-1260/chrome-linux64/chrome"):
            self.assertNotRegex(path, attaches)
        # The namespace is all it gives: no rule beside it, and Ubuntu's own switch is not touched.
        body = text[text.index(" {\n") + 3:]
        self.assertEqual([line.strip() for line in body.splitlines() if line.strip()], ["userns,", "include if exists <local/relay-agent-chromium>", "}"])
        for path in role_files(".yml", ".j2"):
            self.assertNotIn("apparmor_restrict_unprivileged_userns", "\n".join(code_lines(path)), path.name)

    def test_the_browser_profile_is_refused_when_the_relay_user_cannot_use_docker(self):
        tasks = yaml.safe_load((ROLE / "tasks/sandbox.yml").read_text(encoding="utf-8"))
        at = next(i for i, t in enumerate(tasks) if t.get("ansible.builtin.template", {}).get("src") == "apparmor-relay-agent-chromium.j2")
        # Right before the profile, so nothing of it is there when the role stops, and in every run: with nothing that skips it.
        guard = tasks[at - 1]
        self.assertEqual(sorted(guard), ["ansible.builtin.assert", "name"])
        rule = guard["ansible.builtin.assert"]

        def passes(**over):
            return all(env().compile_expression(c, undefined_to_none=False)(**role_context(**over)) for c in rule["that"])

        self.assertTrue(passes())
        self.assertFalse(passes(relay_agent_vm_user_in_docker_group=False))
        self.assertFalse(passes(relay_agent_vm_user_in_docker_group="no"))
        self.assertIn("decided again", rule["fail_msg"])
        # It is the setting that puts the user into the group.
        group = next(t for name, t in all_tasks() if name == "docker.yml" and t.get("ansible.builtin.user", {}).get("groups") == "docker")
        self.assertEqual([group["when"]], rule["that"])
        sandbox, = [t for t in yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
                    if t.get("ansible.builtin.import_tasks") == "sandbox.yml"]
        self.assertNotIn("when", sandbox)

    def test_the_browser_profile_is_tried_on_the_build_machines_kernel(self):
        tasks = [t for name, t in all_tasks() if name == "sandbox.yml"]
        profile = next(t for t in tasks if "ansible.builtin.template" in t)["ansible.builtin.template"]
        self.assertEqual((profile["src"], profile["dest"]), ("apparmor-relay-agent-chromium.j2", "/" + BROWSER_PROFILE))
        self.assertEqual(profile["validate"], "apparmor_parser --skip-kernel-load -Q %s")
        loads = [t for t in tasks if str(t.get("ansible.builtin.command")).startswith("apparmor_parser -r ")]
        self.assertEqual([t["ansible.builtin.command"].rpartition(" ")[2] for t in loads],
                         ["/etc/apparmor.d/bwrap-userns", "/" + BROWSER_PROFILE])
        for load in loads:  # Every time: a run that was stopped before it left the file, and the next one finds it unchanged.
            self.assertEqual(load["when"], "relay_agent_vm_kernel_checks | bool")
            self.assertRegex(load["changed_when"], r"^relay_agent_vm_\w+_apparmor is changed$")
        block = next(t for t in yaml.safe_load((ROLE / "tasks/sandbox.yml").read_text(encoding="utf-8")) if "block" in t)
        self.assertIn("relay_agent_vm_kernel_checks | bool", block["when"])
        context = role_context()
        context["relay_agent_vm_browser_check"] = env().from_string(block["vars"]["relay_agent_vm_browser_check"]).render(**context)
        copy = next(t for t in block["block"] if "ansible.builtin.copy" in t)["ansible.builtin.copy"]
        tried = [[env().from_string(a).render(**context) for a in t["ansible.builtin.command"]["argv"]]
                 for t in block["block"] if "ansible.builtin.command" in t]
        browser = env().from_string(copy["dest"]).render(**context)
        self.assertRegex(browser, profile_attaches(render("apparmor-relay-agent-chromium.j2", **role_context())))
        # Twice the same program with the same words, as the relay user without new privileges: only its path differs.
        start = ["runuser", "-u", "relay", "--", "setpriv", "--no-new-privs"]
        self.assertEqual(tried, [start + [program, "--user", "--map-root-user", "/bin/true"] for program in (browser, copy["src"])])
        may, may_not = (t for t in block["block"] if "ansible.builtin.command" in t)
        self.assertNotIn("failed_when", may)
        for rc, stderr, failed in ((1, "unshare: write failed /proc/self/uid_map: Operation not permitted", False), (0, "", True), (127, "setpriv: not found", True)):
            told = {may_not["register"]: {"rc": rc, "stderr": stderr}}
            self.assertIs(env().compile_expression(may_not["failed_when"])(**told), failed, stderr)
        # The image keeps no browser that is none.
        gone = block["block"][-1]["ansible.builtin.file"]
        self.assertEqual((gone["state"], env().from_string(gone["path"]).render(**context)), ("absent", browser[:-len("/chrome-linux64/chrome")]))


class GuestContractInTheTasks(unittest.TestCase):
    def test_nothing_is_started(self):
        for name, task in all_tasks():
            module, args = module_of(task)
            with self.subTest(file=name, task=task.get("name")):
                self.assertNotIn(args.get("state"), ("started", "restarted", "reloaded"))
                self.assertNotIn(module, ("ansible.builtin.service", "ansible.builtin.systemd", "ansible.builtin.systemd_service"))
                argv = args.get("argv") or str(args.get("_raw") or args.get("cmd") or "").split()
                if argv and argv[0] == "systemctl":
                    # One file asks about Ubuntu's own upgrades and stops their timers.
                    self.assertIn(argv[1], ("enable", "is-active", "stop") if name == "own_upgrades.yml" else ("enable",))
                    self.assertNotIn("--now", argv)

    def test_nothing_is_formatted_or_mounted(self):
        text = "\n".join(line for p in role_files(".yml", ".j2") if "tests" not in p.parts for line in code_lines(p))
        # The one place that may name such a program: the list of what the image must HOLD for the guest's own
        # workspace unit. It is data for the image check, which reads files; a task takes the major of Node from it, and none runs one.
        listed = [line for line in code_lines(ROLE / "vars/main.yml") if re.fullmatch(
            r"  - \{path: /usr/sbin/(wipefs|mkfs\.ext4), package: [a-z0-9-]+(, minimum: \"[0-9.]+\")?\}", line)]
        self.assertEqual(len(listed), 2)
        for line in listed:
            self.assertEqual(text.count(line), 1)
            text = text.replace(line, "")
        for word in ("mkfs", "filesystem:", "parted", "wipefs", "growpart", "resize2fs", "ansible.posix.mount"):
            self.assertNotIn(word, text)
        users = [(p.name, line.strip()) for p in role_files(".yml", ".j2") if "tests" not in p.parts
                 for line in code_lines(p) if "relay_agent_vm_guest_programs" in line and p.name != "main.yml"]
        self.assertEqual(users, [
            ("checks.yml", 'guest_programs: "{{ relay_agent_vm_guest_programs }}"'),
            ("manifest.yml", "(relay_agent_vm_guest_programs | selectattr('package', 'eq', 'nodejs') | first).minimum}}, recursive=True) }}")])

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

    def test_a_relay_release_is_neither_copied_nor_listed_here(self):
        self.assertEqual((DEFAULTS["relay_agent_vm_release_dir"], DEFAULTS["relay_agent_vm_hub_ca_source"]), ("", ""))
        vendored = [p.name for p in ROLE.rglob("*")
                    if p.suffix in (".service", ".mount", ".path", ".socket", ".timer", ".mjs", ".cjs", ".preset")]
        self.assertEqual(vendored, [], "the relay repository owns the units and the guest programs")
        # The units the role writes itself are templates, and none of them is a socket or a timer.
        own = sorted(p.name for p in (ROLE / "templates").glob("*.j2")
                     if p.name[:-3].endswith((".service", ".mount", ".path", ".socket", ".timer")))
        self.assertEqual(own, ["cache.mount.j2", "relay-agent-vm-probe.path.j2", "relay-agent-vm-probe.service.j2"])
        # The tasks go by the release's list: no loop over a list of the role's, and no unit enabled by a command.
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/guest_units.yml").read_text(encoding="utf-8"))}
        for name, kind in (("The release's directories", "directory"), ("The release's links", "link")):
            self.assertEqual(tasks[name]["loop"], "{{ relay_agent_vm_release.entries | selectattr('type', 'eq', '%s') | list }}" % kind)
        files = tasks["The release's files"]
        self.assertEqual(files["loop"], "{{ relay_agent_vm_release_files_taken }}")
        self.assertEqual(files["ansible.builtin.copy"], {"src": "{{ relay_agent_vm_release_dir }}/files{{ item.path }}", "dest": "{{ item.path }}",
                                                         "owner": "root", "group": "root", "mode": "{{ item.mode }}"})
        self.assertNotIn("systemctl", "\n".join(code_lines(ROLE / "tasks/guest_units.yml")))

    def preflight(self, name):
        return next(t for t in yaml.safe_load((ROLE / "tasks/preflight.yml").read_text(encoding="utf-8")) if t["name"] == name)

    def taken(self, change=None, harness=None):
        """Whether the role takes a made-up release: every condition of its preflight, and the list it goes by."""
        release = {"release": {"artifact": "sha256:" + "a" * 64, "harness": dict(SCREENS if harness is None else harness)},
                   "entries": json.loads(made.make()[1])["entries"]}
        if change:
            change(release["entries"])
        e = env()
        e.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        e.filters["dirname"] = lambda path: path.rsplit("/", 1)[0]
        e.filters["regex_replace"] = lambda value, pattern, text: re.sub(pattern, text, value, count=1)
        context = role_context(relay_agent_vm_release=release)
        context["relay_agent_vm_release_files_taken"] = e.compile_expression(VARS["relay_agent_vm_release_files_taken"].strip()[2:-2])(**context)
        that = self.preflight("Refuse a release that puts something where the role does not take it")["ansible.builtin.assert"]["that"]
        return all(e.compile_expression(c, undefined_to_none=False)(**context) for c in that), context["relay_agent_vm_release_files_taken"]

    def test_a_release_goes_only_where_the_role_takes_it(self):
        fine, files = self.taken()
        self.assertTrue(fine)
        # The mark of a sealed image is the build's last step, not the role's.
        self.assertEqual(sorted(f["path"] for f in files), sorted(set(made.content()) - {"/etc/machine-id"}))

        def add(**entry):
            return lambda entries: entries.append({"owner": "root:root", "mode": "0644", **entry})

        def edit(path, **values):
            return lambda entries: next(e for e in entries if e["path"] == path).update(values)
        for what, change in (
                ("another place", add(path="/etc/cron.d/x", type="file")), ("a unit above the release's", add(path="/etc/systemd/system/x.service", type="file")),
                ("another owner", edit("/opt/relay/bin/relay-connector", owner="1000:1000")),
                ("a setuid program", edit("/opt/relay/bin/relay-connector", mode="4755")),
                ("another type", add(path="/opt/relay/runtime/x", type="device")),
                ("a link out of the release", edit("/opt/relay/bin/relay-turn", target="/bin/sh")),
                ("a link to what is not installed", edit("/opt/relay/bin/relay-turn", target="/etc/machine-id")),
                ("a link in another place", add(path="/etc/profile.d/x", type="link", target="/opt/relay/bin/relay-holder")),
                ("a directory of the system that everybody may write to", edit("/etc", mode="0777")),
                ("one of its own that a group may write to", edit("/opt/relay/runtime", mode="0775")),
                ("a directory in another place", add(path="/etc/cron.d", type="directory", mode="0755")),
                ("a drop-in directory", add(path="/etc/systemd/system/docker.service.d", type="directory", mode="0755")),
                ("no unit for the role's drop-in", lambda entries: entries.remove(next(e for e in entries if e["path"].endswith("/relay-holder.service"))))):
            with self.subTest(what=what):
                self.assertFalse(self.taken(change)[0])
        self.assertTrue(self.taken(harness={**SCREENS, "claude": "2.0.1"})[0])
        for harness in ({}, {"codex": "0.159.1"}, {**SCREENS, "gemini": "1.0.0"}, {**SCREENS, "pi": "latest"}, {**SCREENS, "codex": "^0.159.1"}):
            with self.subTest(harness=harness):
                self.assertFalse(self.taken(harness=harness)[0])
        # The directories: every one on the way to a place, to a link that enables a unit, and to that mark. As the pin tool has it.
        below = [*VARS["relay_agent_vm_release_places"], "/etc/systemd/system",
                 *(path.rsplit("/", 1)[0] for path in VARS["relay_agent_vm_release_not_installed"])]
        self.assertEqual(VARS["relay_agent_vm_release_directories"],
                         sorted({"/".join(path.split("/")[:depth]) for path in below for depth in range(2, path.count("/") + 2)}))

    def test_the_home_is_where_the_image_check_looks(self):
        """The image check looks for keys and logins in /root and in every directory of /home, and nowhere else."""
        that = self.preflight("Check the user, path and kernel-panic settings")["ansible.builtin.assert"]["that"]
        e = env()
        e.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None

        def accepted(home):
            return all(e.compile_expression(c)(**role_context(relay_agent_vm_home=home)) for c in that)
        with tempfile.TemporaryDirectory() as top:
            (Path(top) / "home/relay").mkdir(parents=True)
            self.assertEqual([os.path.join(top, "home", "relay")], check.homes(top))
        self.assertTrue(accepted(DEFAULTS["relay_agent_vm_home"]))
        for home in ("/srv/relay", "/var/lib/relay", "/relay", "/root", "/home", "/home/", "/home/agents/relay", "/home/relay/", "/home/.", "/home/..",
                     "/home/../srv", "/homes/relay", "home/relay"):
            with self.subTest(home=home):
                self.assertFalse(accepted(home))

    def test_the_hubs_ca_is_certificates_and_no_key(self):
        that = self.preflight("Check the hub's CA file")["ansible.builtin.assert"]["that"]
        e = env()
        e.tests["search"] = lambda value, pattern: re.search(pattern, value) is not None

        def accepted(text, source="/x/ca.pem"):
            return all(e.compile_expression(c)(relay_agent_vm_hub_ca=text, relay_agent_vm_hub_ca_source=source) for c in that)
        self.assertTrue(accepted(CERTIFICATE))
        self.assertFalse(accepted(CERTIFICATE + "-----BEGIN PRIVATE " + "KEY-----\n"))
        self.assertFalse(accepted("not a certificate"))
        self.assertFalse(accepted("", source=""))
        # The playbook reads which file it is where the site records it.
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
        self.assertEqual(play["vars"]["relay_agent_vm_hub_ca_source"], "{{ playbook_dir }}/../{{ relay_agent_vm_site.hub.ca_file }}")
        self.assertIn("/../kubernetes/infra/relay-agent-identity/site.yaml'", play["vars"]["relay_agent_vm_site"])

    def test_the_programs_a_release_needs_come_from_packages_the_role_installs(self):
        installed = VARS["relay_agent_vm_os_packages"] + [p for n in NAMES for p in TOOLS[n].get("packages", [])]
        for p in PROGRAMS + SEARCH:
            self.assertIn(p["package"], installed, p)
        self.assertNotIn("openssl", installed, "nothing of the image runs it")

    def test_the_harness_is_on_the_guest_launchers_own_path(self):
        # vm-guest-launch.mjs starts a harness from a fixed PATH and reads no drop-in: what is only in the npm
        # prefix or below Pi's root would be `harness-missing`.
        where, names = VARS["relay_agent_vm_harness_link_dir"], VARS["relay_agent_vm_harness_programs"]
        self.assertIn(where, VARS["relay_agent_vm_harness_program_dirs"])
        self.assertEqual(names, ["claude", "codex", "pi"])
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/harness.yml").read_text(encoding="utf-8"))}
        link = tasks["Link Claude Code and Codex into the launcher's PATH"]
        self.assertEqual(link["ansible.builtin.file"], {
            "src": "{{ relay_agent_vm_home }}/{{ relay_agent_vm_npm_dir }}/bin/{{ item }}",
            "dest": "{{ relay_agent_vm_harness_link_dir }}/{{ item }}", "state": "link"})
        inner = link["loop"].strip()[2:-2].strip()
        self.assertEqual(env().compile_expression(inner)(**role_context()), ["claude", "codex"])
        # Pi's launcher finds its release from the path it was called by, so a link to it would not start.
        self.assertEqual(SEARCH, [{"name": "fd", "package": "fd-find", "minimum": "8.7"}, {"name": "rg", "package": "ripgrep"}])
        self.assertEqual(tasks["The fd program on the launcher's PATH"]["ansible.builtin.file"],
                         {"src": "/usr/bin/fdfind", "dest": "{{ relay_agent_vm_harness_link_dir }}/fd", "state": "link"})
        self.assertIn('dirname "$0"', (ROOT / "ansible/roles/dev_worker/files/qwen-pi-bin").read_text(encoding="utf-8"))
        wrapper = tasks["Pi on the launcher's PATH"]["ansible.builtin.copy"]
        self.assertEqual((wrapper["dest"], wrapper["mode"]), ("{{ relay_agent_vm_harness_link_dir }}/pi", "0755"))
        self.assertEqual(env().from_string(wrapper["content"]).render(**role_context()),
                         '#!/bin/sh\nexec /opt/qwen-pi/current/bin/pi "$@"\n')

    def test_the_role_starts_fd_as_a_turn_would_and_refuses_an_old_one(self):
        """The image check reads the version of the package. What the launcher's PATH has under the name may be another file."""
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))}
        start, stop = tasks["Start fd as the guest launcher would find it"], tasks["Stop unless fd starts and is not older than Pi needs"]
        self.assertEqual([env().from_string(a).render(**role_context()) for a in start["ansible.builtin.command"]["argv"]], [
            "runuser", "-u", "relay", "--", "env", "-i", "HOME=/home/relay", "PATH=/opt/relay/bin:/usr/local/bin:/usr/bin:/bin",
            "timeout", "30", "fd", "--version"])
        e = env()
        e.filters["regex_search"] = lambda value, pattern: (re.search(pattern, value) or [None])[0]

        def at_least(value, wanted, operator):
            self.assertEqual(operator, ">=")
            return [int(n) for n in value.split(".")] >= [int(n) for n in wanted.split(".")]
        e.tests["version"] = at_least

        def accepted(rc, stdout):
            context = role_context(**{start["register"]: {"rc": rc, "stdout": stdout}})
            for name, text in stop["vars"].items():
                context[name] = e.from_string(text).render(**context)
            return all(e.compile_expression(c)(**context) for c in stop["ansible.builtin.assert"]["that"])
        for said in ("fdfind 9.0.0", "fd 8.7.0", "fd 8.7", "fd 8.10.0", "fd 10.2.0"):
            self.assertTrue(accepted(0, said), said)
        for rc, said in ((0, "fd 8.3.1"), (0, "fd 8.6.9"), (0, "fd 7.5"), (0, "another program"), (0, ""), (1, "fdfind 9.0.0"), (124, ""), (127, "")):
            self.assertFalse(accepted(rc, said), (rc, said))
        names = list(tasks)
        self.assertLess(names.index("Run the image check"), names.index(start["name"]))
        self.assertLess(names.index(start["name"]), names.index(stop["name"]))

    def test_an_empty_drop_in_directory_is_not_made(self):
        # The purge of a package removes every empty directory of /etc/systemd/system, so the role would make it
        # again on each run.
        docker = yaml.safe_load((ROLE / "tasks/docker.yml").read_text(encoding="utf-8"))
        task = next(t for t in docker if t["name"] == "Ensure the docker.service drop-in directory")
        self.assertEqual(task["when"], "relay_agent_vm_cache_disk | bool")

    def test_a_real_release_when_one_is_given(self):
        # RELAY_GUEST_RELEASE=<what `relay_agent_guest_units.py unpack` made>: the paths its programs use are the ones the
        # image check looks at, and its units run as the image's user, on the image's workspace.
        given = os.environ.get("RELAY_GUEST_RELEASE")
        if not given:
            self.skipTest("RELAY_GUEST_RELEASE not set: no real relay release was compared with the role")
        files = Path(given) / "files"
        program = (files / "opt/relay/runtime/vm-guest-workspace-init.mjs").read_text(encoding="utf-8")
        # Without its first line, `#!/usr/bin/env node`: the unit starts it with /usr/bin/node, and the file is not executable.
        used = set(re.findall(r"/usr/s?bin/[A-Za-z0-9._-]+", re.sub(r"\A#!.*\n", "", program)))
        self.assertTrue({"/usr/sbin/blkid", "/usr/sbin/wipefs", "/usr/sbin/mkfs.ext4"} <= used, used)
        self.assertEqual(sorted(used - {p["path"] for p in PROGRAMS}), [])
        launcher = (files / "opt/relay/runtime/vm-guest-launch.mjs").read_text(encoding="utf-8")
        self.assertIn(":".join(VARS["relay_agent_vm_harness_program_dirs"]), launcher)
        # A harness's browsers: in the user's own home when the launcher says so, and else below the home that it gives the harness.
        own, below = "PLAYWRIGHT_BROWSERS_PATH" in launcher, "/.cache/ms-playwright"
        home = DEFAULTS["relay_agent_vm_home"] if own else "/run/relay/harness"
        self.assertIn('"%s"' % home, launcher)
        self.assertIn(home + below, role_context()["relay_agent_vm_browser_dirs"])
        for unit in (files / "usr/lib/systemd/system").iterdir():
            for line in unit.read_text(encoding="utf-8").splitlines():
                if line.startswith("User="):
                    self.assertEqual(line, "User=" + DEFAULTS["relay_agent_vm_user"])
        self.assertIn("Where=" + DEFAULTS["relay_agent_vm_workspace_mount"] + "\n",
                      (files / "usr/lib/systemd/system/workspace.mount").read_text(encoding="utf-8"))

    def test_the_checks_settings_are_what_the_image_check_reads(self):
        tasks = yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))
        settings = next(t for t in tasks if "relay_agent_vm_image_check_settings" in (t.get("vars") or {}))
        written = settings["vars"]["relay_agent_vm_image_check_settings"]
        self.assertEqual(expr(written["harness_programs"], **role_context()), ["claude", "codex", "pi", "fd", "rg"])
        self.assertEqual(expr(written["search_programs"], **role_context()), SEARCH)
        keys = set(written)
        self.assertEqual(keys, set(check.LIST_KEYS) | set(check.TEXT_KEYS) | set(check.BOOL_KEYS) | {"uid", "gid"})

    def test_kernel_steps_are_off_only_in_the_container_check(self):
        self.assertIs(DEFAULTS["relay_agent_vm_kernel_checks"], True)
        converge = yaml.safe_load((ROLE / "tests/converge/vars.yml").read_text(encoding="utf-8"))
        site = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/site.yaml").read_text(encoding="utf-8"))
        self.assertEqual(converge, {"relay_agent_vm_kernel_checks": False, "relay_agent_vm_hub_ca_source": "/repo/" + site["hub"]["ca_file"]})

    def test_a_build_installs_the_module_package_of_the_kernel_that_runs(self):
        # The cloud image has no zram module. Its package carries the kernel's release in its name: a metapackage would bring
        # the module of the newest kernel, and modinfo asks for the one that runs.
        names = [env().from_string(name).render(ansible_facts={"kernel": "6.8.0-155-generic"})
                 for name in DEFAULTS["relay_agent_vm_kernel_extra_packages"]]
        self.assertEqual(names, ["linux-modules-extra-6.8.0-155-generic"])
        tasks = [t for name, t in all_tasks() if name == "memory.yml"]
        install, = (t for t in tasks if "ansible.builtin.apt" in t)
        self.assertEqual(install["ansible.builtin.apt"]["name"], "{{ relay_agent_vm_kernel_extra_packages }}")
        # A container reports the kernel of the machine it runs on: no package of the image's archive is named after that one.
        self.assertIn("relay_agent_vm_kernel_checks | bool", install["when"])
        self.assertLess(tasks.index(install), next(i for i, t in enumerate(tasks) if "modinfo" in str(t)))

    def test_the_pinned_cloud_image_and_the_kernel_packages_fit(self):
        # What the CI asks of the list that Ubuntu publishes beside the pinned image, here with a list of its shape.
        have = "linux-image-6.8.0-155-generic\t6.8.0-155.155\nlinux-image-virtual\t6.8.0-155.155\nlinux-modules-6.8.0-155-generic\t6.8.0-155.155\n"
        extra = "linux-modules-extra-6.8.0-155-generic\t6.8.0-155.155\n"
        ours = DEFAULTS["relay_agent_vm_kernel_extra_packages"]
        self.assertEqual(base_image.lacking(have, ours), [])
        self.assertEqual(base_image.lacking(have, []), ["linux-modules-extra-6.8.0-155-generic"])
        self.assertEqual(base_image.lacking(have, ["linux-image-extra-virtual"]), ["linux-modules-extra-6.8.0-155-generic"])
        self.assertEqual(base_image.lacking(have + extra, []), [])
        with self.assertRaisesRegex(SystemExit, "names no kernel"):
            base_image.lacking("bash\t5.2\n", ours)
        # The build has the package of the kernel that runs. An image with a second one has no answer, whatever else is in it.
        two = have + have.replace("6.8.0-155", "6.8.0-156")
        for listed in (two, two + extra, two + extra + extra.replace("6.8.0-155", "6.8.0-156")):
            with self.assertRaisesRegex(SystemExit, r"more than one kernel \(6\.8\.0-155-generic, 6\.8\.0-156-generic\)"):
                base_image.lacking(listed, ours)
        site = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/site.yaml").read_text(encoding="utf-8"))
        self.assertEqual(base_image.address(), site["image"]["url"][:-len(".img")] + ".manifest")
        self.assertTrue(base_image.address().startswith("https://cloud-images.ubuntu.com/releases/noble/release-"))


STATE = "20261224T000000Z"


def package(name, installed, *listed, source=None, phased=None, upgradable=None):
    """A package as python-apt shows it: the version that is installed or None, and the ones that the lists have, the newest first. One of
    them is of Ubuntu's noble-updates, and `phased` is its share, or it says its archive itself, and its origin when that is not Ubuntu."""
    def version(number, archive, origin="Ubuntu"):
        return types.SimpleNamespace(version=number, source_name=source or name, origins=[types.SimpleNamespace(archive=archive, origin=origin)],
                                     policy_priority=100 if archive in ("now", "noble-backports") else 500,
                                     record={} if phased is None or archive != "noble-updates" else {"Phased-Update-Percentage": str(phased)})
    now = installed and version(installed, "now", "")
    versions = [version(*((one, "noble-updates") if isinstance(one, str) else one)) for one in listed] + ([now] if now else [])
    # apt's choice: the highest priority, and of those the newest.
    newest = max(versions, key=lambda one: one.policy_priority) if versions else None
    can = bool(now and newest.version != installed) if upgradable is None else upgradable
    return types.SimpleNamespace(name=name, installed=now, versions=versions, candidate=newest, is_upgradable=can)


class Lists(dict):
    """python-apt's cache: the packages by name, and all of them one after the other."""
    def __init__(self, *packages):
        super().__init__((one.name, one) for one in packages)

    def __iter__(self):
        return iter(self.values())


class AptSnapshot(unittest.TestCase):
    """The packages of Ubuntu's image are brought to one state of Ubuntu's archives (tasks/apt_snapshot.yml). What apt itself does with
    the setting is not shown here: the converge check has it (tests/converge/apt-snapshot.sh)."""

    @staticmethod
    def lists(state=STATE, *more):
        def one(filename, origin, archive):
            return types.SimpleNamespace(filename=filename, origin=origin, archive=archive)
        site_, now = f"/var/lib/apt/lists/snapshot.ubuntu.com_ubuntu_{state}_dists_", one("/var/lib/dpkg/status", "", "now")
        return [one(f"{site_}{suite}_{part}_binary-amd64_Packages", "Ubuntu", suite)
                for suite in ("noble", "noble-updates", "noble-security") for part in ("main", "universe")] + [
            one("/var/lib/apt/lists/download.docker.com_linux_ubuntu_dists_noble_stable_binary-amd64_Packages", "Docker", "noble"), now, *more]

    def test_the_form_is_the_sites_and_none_changes_nothing(self):
        self.assertEqual(DEFAULTS["relay_agent_vm_apt_snapshot"], job.NO_SNAPSHOT)
        (check_form, without, block) = yaml.safe_load((ROLE / "tasks/apt_snapshot.yml").read_text(encoding="utf-8"))
        e = env()
        e.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        that = check_form["ansible.builtin.assert"]["that"]
        for given in ("none", STATE, "", "None", "20261224", STATE[:-1], STATE + "Z", " " + STATE, "20261224T00:00:00Z", None, 20261224, "latest"):
            fine = isinstance(given, str) and job.APT_SNAPSHOT.fullmatch(given) is not None
            self.assertEqual(all(e.compile_expression(c)(relay_agent_vm_apt_snapshot=given) for c in that), fine, given)
        # Every other step of the file is in one of two blocks, the one for `none` alone and the other for a state alone.
        for one, runs in ((without, [True, False]), (block, [False, True])):
            when = e.compile_expression(one["when"])
            self.assertEqual([when(relay_agent_vm_apt_snapshot=given) for given in ("none", STATE)], runs)
        modules = [module_of(task)[0].rpartition(".")[2] for task in without["block"]]
        self.assertEqual(modules, ["command", "command", "stat", "assert"], "they only read")

    def test_without_a_state_apt_has_to_go_by_none(self):
        """An earlier boot of the build machine had a time and this one has none: what that boot told apt is of no use to this build, which
        says `none`. The boot command takes the file away (test_relay_agent_vm_build_seed.py), and the role stops when a state is set."""
        ask, search, look, stop = yaml.safe_load((ROLE / "tasks/apt_snapshot.yml").read_text(encoding="utf-8"))[1]["block"]
        # As the build program asks it, of apt's whole configuration: the state, or nothing.
        self.assertEqual(ask["ansible.builtin.command"]["argv"], ["apt-config", "dump", "--format", "%v", "APT::Snapshot"])
        self.assertEqual(look["ansible.builtin.stat"]["path"], "{{ relay_agent_vm_apt_setting }}")
        self.assertFalse([task["name"] for task in (ask, look, stop) if "failed_when" in task])
        # grep's own exit status: 0 it found one, 1 it found none, 2 it could not look.
        failed = env().compile_expression(search["failed_when"])
        self.assertEqual([failed(**{search["register"]: {"rc": rc}}) for rc in (0, 1, 2)], [False, False, True])
        for state, rc, there in ((state, rc, there) for state in ("", STATE) for rc in (0, 1) for there in (False, True)):
            with self.subTest(state=state, rc=rc, there=there):
                said = {ask["register"]: {"stdout": state}, search["register"]: {"rc": rc}, look["register"]: {"stat": {"exists": there}}}
                self.assertEqual(all(env().compile_expression(c)(**said) for c in stop["ansible.builtin.assert"]["that"]),
                                 state == "" and rc == 1 and not there)
        setting = VARS["relay_agent_vm_apt_setting"]
        said = env().from_string(stop["ansible.builtin.assert"]["fail_msg"]).render(relay_agent_vm_apt_setting=setting, **{
            ask["register"]: {"stdout": STATE}, search["register"]: {"stdout_lines": ["/etc/apt/a", "/etc/apt/b"]},
            look["register"]: {"stat": {"exists": False}}})
        self.assertIn(f"Its configuration says '{STATE}'; sources that name one: '/etc/apt/a /etc/apt/b'; {setting} is not there", said)

    @unittest.skipUnless(POSIX and shutil.which("grep"), "needs grep")
    def test_a_state_that_a_source_names_is_found(self):
        search = yaml.safe_load((ROLE / "tasks/apt_snapshot.yml").read_text(encoding="utf-8"))[1]["block"][1]
        *command, where = search["ansible.builtin.command"]["argv"]
        self.assertEqual(where, "/etc/apt")
        ubuntu = "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu/\nSuites: noble noble-updates\nComponents: main universe\n"
        for file, text, found in (
                ("sources.list.d/ubuntu.sources", ubuntu, False), ("sources.list.d/ubuntu.sources", ubuntu + f"Snapshot: {STATE}\n", True),
                ("sources.list.d/ubuntu.sources", ubuntu + "Snapshot: enable\n", False),  # goes by apt's configuration, which is asked
                ("sources.list.d/ubuntu.sources", ubuntu + f"# Snapshot: {STATE}\n", False),
                ("sources.list", "deb http://archive.ubuntu.com/ubuntu noble main\n", False),
                ("sources.list", f"deb [arch=amd64 snapshot={STATE}] http://archive.ubuntu.com/ubuntu noble main\n", True),
                ("sources.list", f"deb https://snapshot.ubuntu.com/ubuntu/{STATE} noble main\n", True),
                ("sources.list", f"# deb https://snapshot.ubuntu.com/ubuntu/{STATE} noble main\n", False)):
            with self.subTest(file=file, text=text), tempfile.TemporaryDirectory() as scratch:
                (Path(scratch) / "sources.list.d").mkdir()
                (Path(scratch) / file).write_text(text, encoding="utf-8")
                done = subprocess.run([*command, scratch], capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, f"{scratch}/{file}\n", "") if found else (1, "", ""))

    def test_the_kernel_is_held_for_the_upgrade_and_not_after_it(self):
        block = yaml.safe_load((ROLE / "tasks/apt_snapshot.yml").read_text(encoding="utf-8"))[2]["block"]
        read, before, hold, apt, after, unhold = block
        self.assertEqual(read["ansible.builtin.apt"], {"update_cache": True})  # no `cache_valid_time`: the lists may be of another state
        # `apt-get upgrade --with-new-pkgs` in ansible's module: it takes no package away, and it may install one that a newer one needs.
        self.assertEqual(apt["ansible.builtin.apt"], {"upgrade": "safe", "force_apt_get": True})
        for task, verb in ((hold, "hold"), (unhold, "unhold")):
            said = {before["register"]: {"stdout_lines": ["linux-virtual", "linux-image-virtual"]}}
            self.assertEqual(expr(task["ansible.builtin.command"]["argv"], **said), ["apt-mark", verb, "linux-virtual", "linux-image-virtual"])
            self.assertTrue(env().compile_expression(task["when"])(**said))
            self.assertFalse(env().compile_expression(task["when"])(**{before["register"]: {"stdout_lines": []}}))
        # The program is asked before and after, for the kernel that runs where the machine has one of its own.
        for task, kernel, said in ((before, True, f"before {STATE} --kernel 6.8.0-155-generic"), (before, False, f"before {STATE}"),
                                   (after, True, f"after {STATE}")):
            script = task["ansible.builtin.script"]
            self.assertEqual(script["executable"], "/usr/bin/python3")
            self.assertEqual(env().from_string(script["cmd"]).render(
                relay_agent_vm_apt_snapshot=STATE, relay_agent_vm_kernel_checks=kernel, ansible_facts={"kernel": "6.8.0-155-generic"}),
                "relay-agent-vm-apt-snapshot.py " + said)
            self.assertNotIn("failed_when", task)
            self.assertNotIn("ignore_errors", task)
        self.assertEqual(DEFAULTS["relay_agent_vm_kernel_extra_packages"], [snapshot.MODULES + "{{ ansible_facts['kernel'] }}"])

    def test_no_step_goes_round_the_state(self):
        """A state that a command names wins over the one that apt is set to, and so does a source of one's own. So no step of the role
        names either for Ubuntu's archives, and apt is asked by nothing but ansible's module and the few commands that are listed here."""
        with self.subTest(what="ansible's module"):
            taken = set()
            for name, task in all_tasks():
                module, args = module_of(task)
                self.assertNotIn(module, ("ansible.builtin.apt_repository", "ansible.builtin.package", "ansible.builtin.dpkg_selections"))
                if module == "ansible.builtin.apt":
                    taken |= set(args)
                self.assertNotIn("environment", {key for key in task if "APT" in str(task[key])})
            # Not among them: default_release, deb, dpkg_options, allow_downgrade, a source or an option of apt.
            self.assertEqual(taken, {"name", "state", "update_cache", "cache_valid_time", "install_recommends", "purge", "upgrade", "force_apt_get"})
        with self.subTest(what="sources"):
            sources = [(name, module_of(task)[1]) for name, task in all_tasks() if module_of(task)[0] == "ansible.builtin.deb822_repository"]
            self.assertEqual([name for name, _ in sources], ["apt_repo.yml"])
            self.assertTrue(sources[0][1]["uris"].startswith("{{ relay_agent_vm_manifest.apt_repos[relay_agent_vm_repo].uri "))
            for repo in VARS["relay_agent_vm_apt_keyrings"]:
                self.assertNotIn("ubuntu.com", MANIFEST["apt_repos"][repo]["uri"])
        with self.subTest(what="files"):
            files = [p for p in role_files(".yml", ".j2", ".py", ".sh") if "tests" not in p.parts] + [ROOT / "ansible/relay-agent-vm-image.yml"]
            named = [line.strip() for p in files for line in code_lines(p)
                     if re.search(r"--snapshot|APT::|archive\.ubuntu\.com|security\.ubuntu\.com|sources\.list|APT_CONFIG", line)]
            self.assertEqual(named, ['argv: [apt-config, dump, --format, "%v", APT::Snapshot]'], "the question, and nothing that sets it")
            # The build program asks for the lists and for what apt is set to. The seed is the one place that sets it.
            wrapper = "\n".join(code_lines(ROOT / "scripts/relay-agent-vm-build-guest.sh"))
            self.assertEqual(re.findall(r"(?:apt-get|apt-config|apt|aptitude) [^;)]+", wrapper), [
                "apt-config dump --format '%v' APT::Snapshot", 'apt-get update > "$LOG/apt-snapshot.log" 2>&1'])
        with self.subTest(what="commands"):
            asked = []
            for _, task in all_tasks():
                module, args = module_of(task)
                if module in ("ansible.builtin.command", "ansible.builtin.shell", "ansible.builtin.raw"):
                    text = json.dumps(args)
                    asked += [task["name"]] if re.search(r"\b(apt|apt-get|apt-mark|aptitude|dpkg|snap)\b", text) else []
            self.assertEqual(asked, ["Ask apt which state it goes by", "Look for a state in apt's sources",
                                     "Hold the kernel", "Hold the kernel no longer"])

    def test_nothing_restarts_the_units_of_the_build(self):
        play, = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))
        self.assertEqual(play["environment"], {"NEEDRESTART_SUSPEND": "1"})
        for name, task in all_tasks():
            self.assertNotIn("NEEDRESTART", str(task.get("environment")), name)

    def test_the_finished_image_is_held_to_no_state(self):
        setting = VARS["relay_agent_vm_apt_setting"]
        self.assertIn(setting, VARS["relay_agent_vm_absent_paths"])
        tasks = yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))
        at = next(i for i, t in enumerate(tasks) if (t.get("ansible.builtin.file") or {}).get("path") == "{{ relay_agent_vm_apt_setting }}")
        self.assertEqual((tasks[at]["ansible.builtin.file"]["state"], tasks[at]["tags"]), ("absent", ["always"]))
        self.assertLess(at, next(i for i, t in enumerate(tasks) if t["name"] == "Run the image check"))
        self.assertFalse([t["name"] for t in tasks if module_of(t)[0] == "ansible.builtin.apt"])

    def test_before_the_upgrade(self):
        kernel = "6.8.0-155-generic"
        meta = [package(name, "6.8.0-155.155", "6.8.0-163.163", source="linux-meta") for name in ("linux-virtual", "linux-image-virtual")]
        cache = Lists(package("bash", "5.2-1", "5.2-2"), package("linux-libc-dev", "6.8.0-155.155", "6.8.0-163.163", source="linux"),
                      package("linux-image-generic", None, "6.8.0-163.163", source="linux-meta"),
                      package("linux-headers-aws", "6.8.0-1", source="linux-meta-aws"), *meta, package(snapshot.MODULES + kernel, None, "6.8.0-155.155"))

        def said(files, kernel_=kernel, have=cache):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                problem = snapshot.before(have, files, STATE, kernel_)
            return problem, out.getvalue().splitlines()  # as ansible's `script` makes its stdout_lines
        # The metapackages that are installed, and no other package that is built from the kernel's source.
        self.assertEqual(said(self.lists()), (None, ["linux-headers-aws", "linux-image-virtual", "linux-virtual"]))
        self.assertEqual(said(self.lists(), None)[0], None)
        # A machine without any, a container for example: nothing, and not one empty line, which would be held as a name.
        self.assertEqual(said(self.lists(), None, Lists(package("bash", "5.2-1", "5.2-2"))), (None, []))
        problem, out = said(self.lists(), "6.8.0-1-generic")
        self.assertIn(f"the state {STATE} has no linux-modules-extra-6.8.0-1-generic, the modules of the kernel of the Ubuntu image", problem)
        self.assertEqual(out, [], "nothing to hold is said beside a problem")
        gone = Lists(package(snapshot.MODULES + kernel, None))  # apt still knows the name, and no list has it
        self.assertIn("has no linux-modules-extra-", said(self.lists(), have=gone)[0])
        # No list, one of today's archives, one of another state.
        self.assertIn("snapshot.ubuntu.com did not answer for " + STATE, said([f for f in self.lists() if f.origin != "Ubuntu"])[0])
        live = types.SimpleNamespace(filename="/var/lib/apt/lists/security.ubuntu.com_ubuntu_dists_noble-security_main_binary-amd64_Packages",
                                     origin="Ubuntu", archive="noble-security")
        self.assertEqual(said(self.lists(STATE, live))[0], f"apt has lists that are not of the state {STATE} but from security.ubuntu.com_ubuntu")
        self.assertIn("but from snapshot.ubuntu.com_ubuntu_20261225T000000Z", said(self.lists("20261225T000000Z"))[0])

    def test_after_the_upgrade(self):
        def compare(one, other):
            return (one > other) - (one < other)

        def said(*packages, files=None):
            return snapshot.after(Lists(*packages), files or self.lists(), STATE, compare)
        kernel = package("linux-virtual", "6.8.0-155.155", "6.8.0-163.163", source="linux-meta")
        fine = [package("bash", "5.2-2", "5.2-2"), kernel, package("hello", None, "2.10"),
                package("linux-image-6.8.0-155-generic", "6.8.0-155.155"),  # no list has it any more: Ubuntu takes a replaced kernel away
                package("docker-ce", "5:28.1", ("5:28.1", "noble", "Docker"))]
        self.assertIsNone(said(*fine))
        self.assertIsNone(said(*fine, package("apport", "2.28-1", "2.28-2", phased=30)), "Ubuntu is still handing it out")
        self.assertIn("left packages behind that are not the kernel's: apport", said(*fine, package("apport", "2.28-1", "2.28-2", phased=100)))
        self.assertIn("left packages behind that are not the kernel's: openssl", said(*fine, package("openssl", "3.0-1", "3.0-2")))
        # A phased version may lie above a security update. The package is behind while it has neither, and not once it has one of them.
        both = ("3.45-2.3", ("3.45-2.2", "noble-security"))
        self.assertIn("left packages behind that are not the kernel's: libsqlite3-0",
                      said(*fine, package("libsqlite3-0", "3.45-2", *both, phased=10)))
        for has in ("3.45-2.2", "3.45-2.3"):
            self.assertIsNone(said(*fine, package("libsqlite3-0", has, *both, phased=10)), has)
        # What only noble-backports has is for whoever asks for it by name.
        self.assertIsNone(said(*fine, package("curl", "8.5-1", ("8.9-1", "noble-backports"), "8.5-1")))
        self.assertIsNone(said(*fine, package("curl", "8.5-1", ("8.9-1", "noble-backports"), "8.5-2", phased=30)))
        self.assertIn("these packages are newer than the state 20261224T000000Z, so they are from somewhere else: openssl",
                      said(*fine, package("openssl", "3.0-3", "3.0-2", "3.0-1", upgradable=False)))
        many = [package(f"p{n}", "1", "2") for n in range(10)]
        self.assertTrue(said(*many).endswith("p0, p1, p2, p3, p4, p5, p6, p7 and 2 more"))
        self.assertIn("20261225T000000Z", said(*fine, files=self.lists("20261225T000000Z")))
        # Other sources go by no state of Ubuntu's. What they list is no finding by itself ...
        docker, node = ("noble", "Docker"), ("nodistro", ". nodistro")
        for what, other in (("a newer version of it waits there", package("docker-ce", "5:28.1", ("5:28.2", *docker), ("5:28.1", *docker))),
                            ("Ubuntu lists it older", package("nodejs", "22.21", ("22.21", *node), "18.19")),
                            ("both", package("nodejs", "22.21", ("22.22", *node), ("22.21", *node), "18.19")),
                            ("Ubuntu does not list it", package("docker-ce", "5:28.3", ("5:28.2", *docker), upgradable=False))):
            with self.subTest(what=what):
                self.assertIsNone(said(*fine, other))
        # ... and it hides none. apt's candidate is the other source's, newer than Ubuntu's and of the same priority. The upgrade has taken
        # it, and then nothing is left behind; or it has not, and then the package is older than Ubuntu's version of the state.
        taken, left = (package("containerd", has, ("1.7-9", *docker), "1.7-2") for has in ("1.7-9", "1.7-1"))
        self.assertEqual([(one.candidate.version, one.candidate.policy_priority, one.is_upgradable) for one in (taken, left)],
                         [("1.7-9", 500, False), ("1.7-9", 500, True)])
        self.assertIsNone(said(*fine, taken))
        self.assertIn("left packages behind that are not the kernel's: containerd", said(*fine, left))
        # Nor one that is newer than the state.
        self.assertIn("newer than the state 20261224T000000Z, so they are from somewhere else: containerd",
                      said(*fine, package("containerd", "1.7-3", ("1.7-9", *docker), "1.7-2")))


def settings(**over):
    c = {
        "excluded_packages": VARS["relay_agent_vm_excluded_packages"],
        "excluded_units": VARS["relay_agent_vm_excluded_units"],
        "units_off": VARS["relay_agent_vm_units_off"],
        "excluded_commands": VARS["relay_agent_vm_excluded_commands"],
        "excluded_users": VARS["relay_agent_vm_excluded_users"],
        "excluded_home_paths": VARS["relay_agent_vm_excluded_home_paths"],
        "excluded_system_paths": VARS["relay_agent_vm_excluded_system_paths"],
        "absent_paths": VARS["relay_agent_vm_absent_paths"],
        "required_packages": TOOLS["qemu-guest-agent"]["packages"] + ["systemd-zram-generator", "netplan.io"],
        "user": DEFAULTS["relay_agent_vm_user"], "group": DEFAULTS["relay_agent_vm_group"],
        "uid": DEFAULTS["relay_agent_vm_uid"], "gid": DEFAULTS["relay_agent_vm_gid"],
        "cache_disk": DEFAULTS["relay_agent_vm_cache_disk"],
        "cache_mount": DEFAULTS["relay_agent_vm_cache_mount"],
        "cache_mount_unit": "cache.mount",
        "cache_label": DEFAULTS["relay_agent_vm_cache_label"],
        "zram_size": VARS["relay_agent_vm_zram_size"],
        "kernel_modules": VARS["relay_agent_vm_kernel_modules"],
        "kernel_checks": True,
        "netplan_file": VARS["relay_agent_vm_netplan_file"],
        "docker_address_pools": DEFAULTS["relay_agent_vm_docker_address_pools"],
        "probe_dir": VARS["relay_agent_vm_probe_dir"],
        "probe_units": VARS["relay_agent_vm_probe_units"],
        "probe_root_prefix": VARS["relay_agent_vm_probe_root_prefix"],
        "release_record": RECORD,
        "release_not_installed": VARS["relay_agent_vm_release_not_installed"],
        "hub_ca_file": HUB_CA,
        "release_drop_ins": ["/etc/systemd/system/%s.d/%s" % (unit, VARS["relay_agent_vm_toolchain_drop_in"])
                             for unit in VARS["relay_agent_vm_harness_units"]],
        "guest_programs": PROGRAMS,
        "harness_programs": VARS["relay_agent_vm_harness_programs"] + [p["name"] for p in SEARCH],
        "search_programs": SEARCH,
        "harness_program_dirs": VARS["relay_agent_vm_harness_program_dirs"],
        "browser_dirs": role_context()["relay_agent_vm_browser_dirs"],
    }
    c.update(over)
    return c


DPKG_OK = ("Package: qemu-guest-agent\nStatus: install ok installed\nVersion: 1\n\n"
           "Package: systemd-zram-generator\nStatus: install ok installed\nVersion: 1\n\n"
           "Package: netplan.io\nStatus: install ok installed\nVersion: 1\n\n"
           # Versions of the shapes Ubuntu 24.04 and NodeSource have.
           "Package: nodejs\nStatus: install ok installed\nVersion: 22.21.0-1nodesource1\n\n"
           "Package: tmux\nStatus: install ok installed\nVersion: 3.4-1ubuntu0.1\n\n"
           "Package: util-linux\nStatus: install ok installed\nVersion: 2.39.3-9ubuntu6.3\n\n"
           "Package: e2fsprogs\nStatus: install ok installed\nVersion: 1.47.0-2.4~exp1ubuntu4.1\n\n"
           "Package: fd-find\nStatus: install ok installed\nVersion: 9.0.0-1\n\n"
           "Package: ripgrep\nStatus: install ok installed\nVersion: 14.1.0-1\n\n"
           "Package: docker-ce\nStatus: install ok installed\nVersion: 1\n")
KERNEL = "usr/lib/modules/6.8.0-1-generic"
MODULES_DEP = ("kernel/drivers/block/zram/zram.ko.zst: kernel/mm/zsmalloc.ko.zst\n"
               "kernel/drivers/virtio/virtio_balloon.ko.zst:\n")


CACHE_DROPIN = "etc/systemd/system/docker.service.d/10-relay-cache.conf"
ENABLED = "/etc/systemd/system/multi-user.target.wants/"
PROBE_PATH_UNIT, PROBE_SERVICE = VARS["relay_agent_vm_probe_units"]


class FakeImage:
    """An image root that passes every check, as the role's defaults make it (the first version: no cache
    disk); a test then breaks one thing. with_cache_disk() turns it into the other form."""

    # Modes and links as written, for a file system that keeps neither (Windows; see below the class).
    modes, links = {}, {}

    def __init__(self, tmp):
        self.root = Path(tmp)
        # The relay release, by its own list, and what the role puts beside it.
        self.entries = [e for e in json.loads(made.make()[1])["entries"] if e["path"] not in VARS["relay_agent_vm_release_not_installed"]]
        for entry in self.entries:
            if entry["type"] == "directory":
                (self.root / entry["path"][1:]).mkdir(parents=True, exist_ok=True)
                self.chmod(entry["path"], entry["mode"])
            elif entry["type"] == "file":
                self.write(entry["path"], made.FILES[entry["path"]], entry["mode"])
            else:
                self.link(entry["path"], entry["target"])
        self.record()
        self.write(HUB_CA, CERTIFICATE, "0644")
        for path in settings()["release_drop_ins"]:
            self.write(path, render("relay-toolchain-env.conf.j2", **role_context()))
        for p in PROGRAMS:
            self.write(p["path"], "", "0755")
        # As Ubuntu has it: a link beside the program.
        self.remove("usr/sbin/mkfs.ext4")
        self.write("usr/sbin/mke2fs", "", "0755")
        self.link("usr/sbin/mkfs.ext4", "mke2fs")
        # As tasks/harness.yml leaves them: npm's own link into the package, the role's link to that, Pi's script.
        for name in ("claude", "codex"):
            self.write("home/relay/.npm-global/lib/node_modules/%s/cli.js" % name, "", "0755")
            self.link("home/relay/.npm-global/bin/" + name, "../lib/node_modules/%s/cli.js" % name)
            self.link("usr/local/bin/" + name, "/home/relay/.npm-global/bin/" + name)
        self.write("usr/local/bin/pi", "#!/bin/sh\n", "0755")
        self.write("usr/bin/fdfind", "", "0755")
        self.link("usr/local/bin/fd", "/usr/bin/fdfind")
        self.write("usr/bin/rg", "", "0755")
        self.write("var/lib/dpkg/status", DPKG_OK)
        self.write("etc/passwd", "root:x:0:0:root:/root:/bin/bash\nrelay:x:2000:2000::/home/relay:/bin/bash\n")
        self.write("etc/group", "root:x:0:\nrelay:x:2000:\ndocker:x:988:relay\n")
        (self.root / "root").mkdir()
        self.write("home/relay/.npmrc", "prefix=/home/relay/.npm-global\n")
        self.write("usr/lib/systemd/system/docker.service", "[Unit]\n")
        self.enable("docker.service", "/usr/lib/systemd/system/")
        for unit in VARS["relay_agent_vm_units_off"]:  # the package's file, and the mask before it
            self.write("usr/lib/systemd/system/" + unit, "[Unit]\n")
            self.link("etc/systemd/system/" + unit, "/dev/null")
        self.write("etc/docker/daemon.json", json.dumps({
            "data-root": "/cache/docker", "default-address-pools": [{"base": "10.251.0.0/16", "size": 24}]}))
        # Plan D13, each file as the role's own template renders it.
        context = role_context(relay_agent_vm_cache_mount_unit="cache.mount")
        self.context = context
        (self.root / "cache").mkdir()
        # The guest side of the parity probe, as tasks/probe.yml installs it.
        self.write("usr/local/sbin/relay-agent-vm-probe-run", RUNNER.read_text(encoding="utf-8"), "0755")
        self.write("etc/tmpfiles.d/relay-agent-vm-probe.conf", render("relay-agent-vm-probe.tmpfiles.conf.j2", **context))
        for unit in VARS["relay_agent_vm_probe_units"]:
            self.write("etc/systemd/system/" + unit, render(unit + ".j2", **context))
        self.enable(PROBE_PATH_UNIT)
        self.write("etc/systemd/zram-generator.conf", render("zram-generator.conf.j2", **context))
        self.write("etc/fstab", "LABEL=cloudimg-rootfs / ext4 discard,commit=30,errors=remount-ro 0 1\n")
        self.write(KERNEL + "/modules.dep", MODULES_DEP)
        self.write(KERNEL + "/modules.builtin", "kernel/fs/ext4/ext4.ko\n")
        self.write("etc/cloud/cloud-init.disabled", "off\n")
        self.write("etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg", "# managed\ndatasource_list: [ None ]\nusers: []\n")
        self.write(VARS["relay_agent_vm_netplan_file"], render("netplan.yaml.j2", **context))
        self.write("usr/lib/systemd/system/qemu-guest-agent.service", "[Unit]\n")
        # As the package of Ubuntu 24.04 has it: one rule on two lines.
        self.write("usr/lib/udev/rules.d/60-qemu-guest-agent.rules", 'SUBSYSTEM=="virtio-ports", ATTR{name}=="org.qemu.guest_agent.0", \\\n'
                   '  TAG+="systemd", ENV{SYSTEMD_WANTS}="qemu-guest-agent.service"\n')
        self.write("etc/sysctl.d/99-kernel-panic.conf", "# managed\nkernel.panic=10\nkernel.panic_on_oops=0\n")
        self.write("etc/apparmor.d/bwrap-userns", "profile\n")
        self.write(BROWSER_PROFILE, render("apparmor-relay-agent-chromium.j2", **context))
        self.write("etc/machine-id", "0123456789abcdef0123456789abcdef\n")
        self.write("usr/lib/systemd/system-preset/90-systemd.preset", "enable getty@.service\ndisable *\n")

    def record(self):
        self.write(RECORD, json.dumps({"release": {}, "entries": self.entries}))

    def carries(self, path, text):
        """As if the release itself had this text at the path."""
        path = "/" + path.lstrip("/")
        self.write(path, text)
        next(e for e in self.entries if e["path"] == path)["sha256"] = hashlib.sha256(text.encode()).hexdigest()
        self.record()

    def write(self, path, text, mode=None):
        full = self.root / path.lstrip("/")
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8", newline="\n")
        if mode:
            self.chmod(path, mode)
        return full

    def chmod(self, path, mode):
        full = self.root / path.lstrip("/")
        self.modes[os.path.normpath(full)] = int(mode, 8)
        full.chmod(int(mode, 8))

    def link(self, path, target):
        full = self.root / path.lstrip("/")
        full.parent.mkdir(parents=True, exist_ok=True)
        if POSIX:
            os.symlink(target, str(full))
        else:
            full.write_bytes(b"")
            self.links[os.path.normpath(full)] = target

    def enable(self, unit, where="/etc/systemd/system/"):
        """What `systemctl enable` makes of WantedBy=multi-user.target."""
        self.link(ENABLED + unit, where + unit)

    def remove(self, path):
        full = self.root / path.lstrip("/")
        full.unlink()
        self.links.pop(os.path.normpath(full), None)

    def with_cache_disk(self):
        """The image of a template that has a cache disk (relay_agent_vm_cache_disk: true)."""
        self.write("etc/systemd/system/cache.mount", render("cache.mount.j2", **self.context))
        self.enable("cache.mount")
        self.write(CACHE_DROPIN, "# why\n[Unit]\nRequiresMountsFor=/cache\n")
        self.config = settings(cache_disk=True)
        return self

    config = None

    def run(self, config=None, **flags):
        config = check.load_config(str(self.write("config.json", json.dumps(config or self.config or settings()))))
        config["release"] = check.load_release(str(self.root), config)
        out = io.StringIO()
        code = check.run(str(self.root), config, out=out, **flags)
        lines = out.getvalue().splitlines()
        return code, [line for line in lines if line.startswith("FAIL")], lines


if not POSIX:
    check.mode_of = lambda path: FakeImage.modes.get(os.path.normpath(path), 0o644)
    check.owner_of = lambda root: (0, 0)
    check.link_target = lambda path: FakeImage.links.get(os.path.normpath(path)) if os.path.exists(path) else None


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

    def fails_unless_enabled(self, unit, where="/etc/systemd/system/"):
        """What stands in multi-user.target.wants and is no link to the unit's own file does not enable it."""
        entry = ENABLED + unit
        self.image.remove(entry)
        self.fails(unit + " enabled")
        for target in (None, "/dev/null", where + "other.service", "/opt/" + unit, unit):
            with self.subTest(unit=unit, target=target):
                if target is None:
                    self.image.write(entry, "[Unit]\n")
                else:
                    self.image.link(entry, target)
                self.fails(unit + " enabled")
                self.image.remove(entry)
        # A relative link is as good.
        self.image.link(entry, "../../../.." + where + unit)
        self.assertEqual(self.image.run()[1], [])
        self.image.remove(entry)
        self.image.enable(unit, where)
        self.assertEqual(self.image.run()[1], [])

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
        self.image.write("var/lib/dpkg/status", DPKG_OK.replace("Package: qemu-guest-agent\n", "Package: other\n"))
        self.fails("package qemu-guest-agent")

    def test_no_dpkg_status_is_a_failure_not_a_pass(self):
        self.image.remove("var/lib/dpkg/status")
        self.fails("packages")

    def test_no_package_is_on_hold(self):
        """The role holds the kernel's metapackages for its upgrade. One that it did not release would stay behind at every later upgrade in
        an agent VM, and so would any other that the base image holds. The last word of dpkg's status says nothing of it."""
        def also(*rows):
            self.image.write("var/lib/dpkg/status", DPKG_OK + "".join("\nPackage: %s\nStatus: %s\nVersion: 1\n" % row for row in rows))
        self.assertIn("ok    no package on hold", self.image.run()[2])
        also(("linux-image-virtual", "hold ok installed"))
        self.assertIn("every upgrade passes over it", self.fails("package linux-image-virtual not on hold"))
        also(("bash", "hold ok installed"), ("linux-image-virtual", "install ok installed"))
        self.fails("package bash not on hold")
        also(("curl", "hold ok not-installed"))
        self.fails("package curl not on hold")
        # One that has to be there, and is: it is on hold all the same.
        self.image.write("var/lib/dpkg/status", DPKG_OK.replace("Package: docker-ce\nStatus: install", "Package: docker-ce\nStatus: hold"))
        self.fails("package docker-ce not on hold")
        # Each by its name, which is all that the build program hands on. One that is installed for two architectures is one.
        also(*[(name, "hold ok installed") for name in ("libc6", "bash", "libc6")])
        out = io.StringIO()
        config = check.load_config(str(self.image.root / "config.json"))
        config["release"] = check.load_release(str(self.image.root), config)
        self.assertEqual(check.run(str(self.image.root), config, out=out, names=True), 1)
        self.assertEqual(out.getvalue(), "package bash not on hold\npackage libc6 not on hold\n")
        also(("bash", "install ok installed"), ("curl", "deinstall ok config-files"))
        self.assertEqual(self.image.run()[0], 0)

    def test_an_excluded_unit_fails_wherever_it_is(self):
        for where in check.UNIT_DIRS:
            for unit in ("ssh.service", "ssh.socket", "ttyd.service", "caddy.service", "cloudflared.service",
                         "cloud-init.service", "cloud-init-local.service", "openbao-agent.service"):
                with self.subTest(where=where, unit=unit):
                    path = self.image.write("%s/%s" % (where, unit), "[Unit]\n")
                    self.fails("no unit " + unit)
                    path.unlink()

    def test_a_unit_of_ubuntus_own_upgrades_that_is_on_fails(self):
        """The packages and the kernel stay as the image has them until somebody in the VM changes them."""
        units = VARS["relay_agent_vm_units_off"]
        self.assertEqual(sorted(units), ["apt-daily-upgrade.service", "apt-daily-upgrade.timer", "apt-daily.service", "apt-daily.timer",
                                         "unattended-upgrades.service"])
        for unit in units:
            with self.subTest(unit=unit):
                mask, packaged = "etc/systemd/system/" + unit, "usr/lib/systemd/system/" + unit
                self.image.remove(mask)
                self.fails("unit %s is off: /%s is no link to /dev/null" % (unit, packaged))
                self.image.link(mask, "/" + packaged)
                self.fails("unit %s is off: /%s is no link to /dev/null" % (unit, mask))
                self.image.remove(mask)
                self.image.remove(packaged)
                self.fails("unit %s is off: nothing masks it" % unit)
                self.image.link(mask, "/dev/null")
                self.assertEqual(self.image.run()[1], [])
                # systemd takes the first file of a name, and this directory comes before the mask's.
                self.image.write("etc/systemd/system.control/" + unit, "[Unit]\n")
                self.fails("unit %s is off: /etc/systemd/system.control/%s is no link to /dev/null" % (unit, unit))
                self.image.remove("etc/systemd/system.control/" + unit)

    def test_an_excluded_command_fails(self):
        for command in VARS["relay_agent_vm_excluded_commands"]:
            with self.subTest(command=command):
                path = self.image.write("usr/local/bin/" + command, "")
                self.fails("no command " + command)
                path.unlink()

    def test_a_user_key_or_credential_fails_and_is_named(self):
        for home in ("root", "home/relay", "home/somebody"):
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

    def test_every_path_of_the_release_is_compared_with_its_own_list(self):
        for entry in self.image.entries:
            path, kind = entry["path"], entry["type"]
            if kind == "directory":
                continue
            with self.subTest(path=path):
                self.image.remove(path)
                line = "FAIL  release %s %s: missing" % (kind, path)
                self.assertIn(line, self.image.run()[1])
                if kind == "file":
                    self.image.write(path, made.FILES[path] + "# one more line\n", entry["mode"])
                    self.assertIn(line.replace("missing", "its content is not the release's"), self.image.run()[1])
                    self.image.write(path, made.FILES[path], "0600")
                    self.assertIn(line.replace("missing", "it has mode 0600, not %s" % entry["mode"]), self.image.run()[1])
                    self.image.chmod(path, entry["mode"])
                else:
                    self.image.write(path, "a copy, not the link\n", "0755")
                    self.assertIn(line.replace("missing", "it is no link"), self.image.run()[1])
                    self.image.remove(path)
                    self.image.link(path, "/opt/relay/runtime/relay-web.cjs")
                    self.assertIn(line.replace("missing", "it leads to /opt/relay/runtime/relay-web.cjs"), self.image.run()[1])
                    self.image.remove(path)
                    self.image.link(path, entry["target"])
                self.assertEqual(self.image.run()[1], [])

    def test_a_directory_of_the_release_that_others_may_write_to(self):
        self.image.chmod("opt/relay/runtime", "0775")
        self.assertIn("it has mode 0775, not 0755", self.fails("release directory /opt/relay/runtime"))

    def test_who_owns_what_the_release_brings(self):
        """In an image that is mounted somewhere, whoever owns its root directory stands for root."""
        entry = next(e for e in self.image.entries if e["path"] == "/opt/relay/bin/relay-connector")
        there = os.stat(self.image.root)
        self.assertEqual(check.entry_problem(str(self.image.root), entry, (there.st_uid, there.st_gid)), "")
        self.assertIn("it belongs to", check.entry_problem(str(self.image.root), entry, (there.st_uid + 1, there.st_gid)))
        if POSIX:
            self.assertEqual(check.owner_of("/"), (0, 0))
            self.assertEqual(check.owner_of(str(self.image.root)), (there.st_uid, there.st_gid))

    def test_nothing_stands_beside_or_before_the_release(self):
        for path in ("/opt/relay/runtime/extra.mjs", "/opt/relay/bin/extra", "/opt/relay/etc/token", "/opt/relay/extra"):
            with self.subTest(path=path):
                self.image.write(path, "x")
                self.assertIn(path, self.fails("nothing beside the release in its directories below /opt"))
                self.image.remove(path)
        for path in ("/etc/systemd/system/relay-connector.service", "/run/systemd/system/workspace.mount",
                     "/usr/local/lib/systemd/system/relay-bootstrap.path", "/etc/systemd/system.control/relay-holder.service",
                     "/etc/tmpfiles.d/relay-guest.conf", "/usr/local/lib/tmpfiles.d/relay-guest.conf"):
            with self.subTest(path=path):
                self.image.write(path, made.FILES["/usr/lib/tmpfiles.d/relay-guest.conf"] if "tmpfiles" in path else "[Unit]\n")
                self.assertIn(path, self.fails("no file goes before one of the release"))
                self.image.remove(path)
        for path in ("/etc/systemd/system/relay-connector.service.d/x.conf", "/etc/systemd/system/relay-.service.d/x.conf",
                     "/run/systemd/system/service.d/x.conf", "/etc/systemd/system/relay-holder.service.d/20-more.conf",
                     "/usr/lib/systemd/system/relay-turn-.service.d/x.conf", "/etc/systemd/system/mount.d/x.conf"):
            with self.subTest(path=path):
                self.image.write(path, "[Service]\n")
                self.assertIn(path, self.fails("the release's units have the image's drop-ins and no other"))
                self.image.remove(path)
        self.image.remove(settings()["release_drop_ins"][0])
        self.fails("the release's units have the image's drop-ins and no other")

    def test_a_unit_is_enabled_where_the_release_enables_it_and_nowhere_else(self):
        for unit in sorted(p for p in made.content() if p.startswith(made.UNITS)):
            name = unit.rsplit("/", 1)[1]
            with self.subTest(unit=name):
                self.image.write("etc/systemd/system/graphical.target.wants/" + name, "")
                self.fails(name + " enabled in: ")
                self.image.remove("etc/systemd/system/graphical.target.wants/" + name)

    def test_the_hubs_ca(self):
        for text, mode in ((None, None), ("", "0644"), ("not a certificate\n", "0644"), (CERTIFICATE, "0600"),
                           (CERTIFICATE + "-----BEGIN PRIVATE " + "KEY-----\n", "0644")):
            with self.subTest(text=text, mode=mode):
                self.image.remove(HUB_CA)
                if text is not None:
                    self.image.write(HUB_CA, text, mode)
                self.fails("the hub's CA /opt/relay/etc/hub-ca.pem")
                self.image.write(HUB_CA, CERTIFICATE, "0644")

    def test_an_image_without_the_releases_list_cannot_be_checked(self):
        config = self.image.write("config.json", json.dumps(settings()))
        argv = ["--root", self._tmp.name, "--config", str(config)]
        for text in (None, "{}", '{"entries": []}', '{"entries": [{"path": "/x", "type": "file", "mode": "0644"}]}',
                     '{"entries": [{"path": "/x", "type": "device"}]}'):
            with self.subTest(text=text):
                self.image.remove(RECORD)
                if text is not None:
                    self.image.write(RECORD, text)
                self.assertEqual(quiet_main(argv), 2)
                self.image.record()

    def test_the_programs_the_guest_programs_run(self):
        for p in PROGRAMS:
            with self.subTest(path=p["path"]):
                self.image.remove(p["path"])
                self.assertIn("%s is not an executable file" % p["path"], self.fails("program " + p["path"]))
                self.image.write(p["path"], "", "0644")
                self.fails("program " + p["path"])
                self.image.chmod(p["path"], "0755")
                self.assertEqual(self.image.run()[0], 0)
        for package, paths in {p["package"]: [q for q in PROGRAMS + SEARCH if q["package"] == p["package"]] for p in PROGRAMS + SEARCH}.items():
            with self.subTest(package=package):
                self.image.write("var/lib/dpkg/status", DPKG_OK.replace("Package: %s\nStatus: install ok installed" % package,
                                                                        "Package: %s\nStatus: deinstall ok config-files" % package))
                code, failed, _ = self.image.run()
                self.assertEqual((code, len(failed)), (1, len(paths)), failed)
                self.assertIn("dpkg state of %s is config-files" % package, failed[0])
        self.image.write("var/lib/dpkg/status", DPKG_OK)

    def test_a_package_older_than_the_minimum_fails(self):
        def with_version(package, version):
            self.image.write("var/lib/dpkg/status", re.sub(r"(?m)(^Package: %s\nStatus: .*\nVersion: ).*$" % package,
                                                           lambda m: m.group(1) + version, DPKG_OK))
        for package, path, old, new in (
                # `fd` is asked for by its name; 8.3.1 is what Ubuntu 22.04 has.
                ("fd-find", "fd", ("8.3.1-1ubuntu0.1", "8.6", "7.4.0", ""), ("8.7.0-1", "8.7", "8.10", "9.0.0-1", "10.2.0-1")),
                ("e2fsprogs", "/usr/sbin/mkfs.ext4", ("1.42.13-1ubuntu1", "1.9", "0:1.42", "", "unknown"), ("1.43", "1:1.43-3", "1.100", "2.0")),
                ("tmux", "/usr/bin/tmux", ("3.1c-1", "3", "2.9a"), ("3.2", "3.2a-4ubuntu0.2", "3.10", "4")),
                ("nodejs", "/usr/bin/node", ("20.20.0-1nodesource1", "9.99"), ("22.0.0-1nodesource1", "22", "100.1"))):
            for version in old:
                with self.subTest(package=package, version=version):
                    with_version(package, version)
                    self.assertIn("%s is version %s" % (package, version or "unknown"), self.fails("program " + path))
            for version in new:
                with self.subTest(package=package, version=version):
                    with_version(package, version)
                    self.assertEqual(self.image.run()[1], [])

    def test_the_harness_programs_on_the_launchers_path(self):
        for name in VARS["relay_agent_vm_harness_programs"] + ["fd"]:
            with self.subTest(name=name):
                self.image.remove("usr/local/bin/" + name)
                self.assertIn("in none of /opt/relay/bin, /usr/local/bin, /usr/bin, /bin",
                              self.fails("harness program %s on the guest launcher's path" % name))
                # Any of the launcher's directories will do; the npm prefix alone, which it does not search, not.
                self.image.write("usr/bin/" + name, "", "0755")
                self.assertEqual(self.image.run()[0], 0)
                self.image.chmod("usr/bin/" + name, "0644")
                self.fails("harness program " + name)
                self.image.remove("usr/bin/" + name)
                self.image.write("usr/local/bin/" + name, "", "0755")
        # A link whose end is gone is no program, and an absolute link is followed inside the image only.
        self.image.remove("usr/local/bin/claude")
        self.image.link("usr/local/bin/claude", "/home/relay/.npm-global/bin/claude")
        self.assertEqual(self.image.run()[0], 0)
        self.image.remove("home/relay/.npm-global/lib/node_modules/claude/cli.js")
        self.fails("harness program claude")
        self.image.remove("usr/local/bin/claude")
        self.image.link("usr/local/bin/claude", sys.executable)
        self.fails("harness program claude")
        self.image.remove("usr/local/bin/claude")
        self.image.link("usr/local/bin/claude", "claude")
        self.fails("harness program claude")

    def test_docker_settings(self):
        good = {"data-root": "/cache/docker", "default-address-pools": [{"base": "10.251.0.0/16", "size": 24}]}
        for change, expected in (
                ({"data-root": "/var/lib/docker"}, "docker data-root below the cache path"),
                ({"data-root": "/workspace/docker"}, "docker data-root below the cache path"),
                ({"default-address-pools": [{"base": "172.17.0.0/16", "size": 24}]}, "docker address pool pinned"),
                ({"default-address-pools": []}, "docker address pool pinned"),
                ({"hosts": ["unix:///run/docker.sock", "tcp://0.0.0.0:2375"]}, "dockerd listens on no TCP address")):
            with self.subTest(expected=expected):
                self.image.write("etc/docker/daemon.json", json.dumps(dict(good, **change)))
                self.fails(expected)
        self.image.write("etc/docker/daemon.json", "{not json")
        self.fails("docker daemon.json")
        self.image.write("etc/docker/daemon.json", json.dumps(good))
        self.fails_unless_enabled("docker.service", "/usr/lib/systemd/system/")
        self.image.remove("usr/lib/systemd/system/docker.service")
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

    def test_the_browser_profile(self):
        """The file is there, allows the namespace, is for each directory that Playwright puts a browser in, and has no line but its own."""
        name = "relay-agent-chromium AppArmor profile"
        text = (self.image.root / BROWSER_PROFILE).read_text(encoding="utf-8")
        for broken, said in ((text.replace("  userns,\n", ""), "does not allow a user namespace"),
                             (text.replace("  userns,\n", "  # userns,\n"), "does not allow a user namespace"),
                             (text.replace("/home/relay/.cache/ms-playwright ", ""), "does not name /home/relay/.cache/ms-playwright"),
                             (text.replace(" /run/relay/harness/", " /run/relay/"), "does not name /run/relay/harness/.cache/ms-playwright"),
                             (text.replace("@{relay_browsers} =", "# @{relay_browsers} ="), "does not name /home/relay"), ("", "does not allow"),
                             (text.replace(" @{relay_browsers}/chromium", " /usr/bin/chromium"), "writes: profile relay-agent-chromium /usr/bin/chromium"),
                             (text.replace(" @{relay_browsers}/chromium", " @{relay_browsers}/firefox"), "writes: profile relay-agent-chromium @{relay_browsers}/firefox"),
                             (text + "\nprofile other /usr/bin/unshare flags=(unconfined) {\n  userns,\n}\n", "writes: profile other /usr/bin/unshare"),
                             (text + "\n/usr/bin/unshare flags=(unconfined) {\n  userns,\n}\n", "writes: /usr/bin/unshare"),
                             (text + "\n/usr/bin/unshare flags=(unconfined) {userns,}\n", "writes: /usr/bin/unshare"),
                             (text.replace("@{relay_browsers} = ", "@{relay_browsers} = /usr/bin "), "writes: @{relay_browsers} = /usr/bin "),
                             (text.replace("\nprofile ", "\n@{relay_browsers} += /usr/bin\nprofile "), "writes: @{relay_browsers} += /usr/bin"),
                             (text.replace("-[0-9]*/chrome*-linux*/{chrome,chrome-headless-shell,headless_shell} ", "*/** "), "_shell}*/** flags"),
                             (text.replace("\nprofile ", "\ninclude <local/more>\nprofile "), "writes: include <local/more>"),
                             (text.replace("\nprofile ", "\n  #include <local/more>\nprofile "), "writes: #include <local/more>"),
                             (text + "}\n", "a line is missing, or not in its place"),
                             (text.replace("abi <abi/4.0>,\n", ""), "a line is missing, or not in its place")):
            with self.subTest(said=said):
                self.assertNotEqual(broken, text)
                self.image.write(BROWSER_PROFILE, broken)
                self.assertIn(said, self.fails(name))
        self.image.remove(BROWSER_PROFILE)
        self.assertIn("no /" + BROWSER_PROFILE, self.fails(name))

    def test_something_starts_the_guest_agent(self):
        """No link enables it. Its package's udev rule does it, so the image needs that rule, and nothing may stand before it."""
        rule = "usr/lib/udev/rules.d/" + check.AGENT_RULE
        text = (self.image.root / rule).read_text(encoding="utf-8")
        self.image.remove(rule)
        self.assertIn("no " + check.AGENT_RULE, self.fails("a udev rule starts qemu-guest-agent"))
        for wrong in ("", "# " + text.replace("\n", "\n# "), text.replace(check.AGENT_UNIT, "other.service")):
            with self.subTest(wrong=wrong):
                self.image.write(rule, wrong)
                self.fails("a udev rule starts qemu-guest-agent")
        self.image.write(rule, text)
        for where in check.UDEV_DIRS[:3]:
            with self.subTest(where=where):
                before = f"{where}/{check.AGENT_RULE}"
                self.image.write(before, "")
                self.assertIn("/" + before, self.fails("a udev rule starts qemu-guest-agent"))
                self.image.remove(before)
        self.assertEqual(self.image.run()[1], [])

    @unittest.skipUnless(POSIX, "needs a link to /dev/null")
    def test_a_masked_guest_agent_fails(self):
        for where in ("etc/systemd/system", "run/systemd/system", "usr/local/lib/systemd/system"):
            with self.subTest(where=where):
                self.image.link(f"{where}/{check.AGENT_UNIT}", "/dev/null")
                self.assertIn(f"masked in /{where}", self.fails("qemu-guest-agent unit"))
                self.image.remove(f"{where}/{check.AGENT_UNIT}")
        self.image.link("etc/udev/rules.d/" + check.AGENT_RULE, "/dev/null")
        self.fails("a udev rule starts qemu-guest-agent")

    # ---- plan D13 ----
    def test_the_zram_generator_and_netplan_packages_must_be_installed(self):
        for package in ("systemd-zram-generator", "netplan.io"):
            with self.subTest(package=package):
                self.image.write("var/lib/dpkg/status", DPKG_OK.replace("Package: %s\n" % package, "Package: other\n"))
                self.fails("package " + package)

    def test_zram_is_half_of_memory(self):
        self.assertEqual(VARS["relay_agent_vm_zram_size"], "ram / 2")
        for text, why in (("[zram0]\nzram-size = min(ram / 2, 4096)\n", "the generator's own default caps it"),
                          ("[zram0]\nzram-size = ram\n", "all of memory"),
                          ("[zram0]\n", "no size"),
                          ("[zram1]\nzram-size = ram / 2\n", "another device"),
                          ("[zram0]\nzram-size = ram / 2\nzram-size = 8192\n", "a second size")):
            with self.subTest(why=why):
                self.image.write("etc/systemd/zram-generator.conf", text)
                self.fails("zram swap of `ram / 2`")
        self.image.remove("etc/systemd/zram-generator.conf")
        self.fails("zram swap of `ram / 2`")

    def test_disk_swap_fails(self):
        root_line = "LABEL=cloudimg-rootfs / ext4 defaults 0 1\n"
        for line in ("/swap.img none swap sw 0 0\n", "UUID=0000 none swap sw 0 0\n", "/dev/sdb1\tswap\tswap\tdefaults\t0\t0\n"):
            with self.subTest(line=line):
                self.image.write("etc/fstab", root_line + line)
                self.fails("no disk swap in /etc/fstab")
        self.image.write("etc/fstab", root_line + "# /swap.img none swap sw 0 0\n")
        self.assertEqual(self.image.run()[0], 0)
        for path in ("swap.img", "swapfile"):
            with self.subTest(path=path):
                full = self.image.write(path, "")
                self.fails("no /" + path)
                full.unlink()
        unit = self.image.write("etc/systemd/system/swapfile.swap", "[Swap]\nWhat=/swapfile\n")
        self.fails("no swap unit")
        unit.unlink()
        # A masked unit is the opposite of a swap unit. Symlinks need a privilege on Windows.
        try:
            os.symlink("/dev/null", str(self.image.root / "etc/systemd/system/swapfile.swap"))
        except (OSError, NotImplementedError):
            return
        self.assertEqual(self.image.run()[0], 0)

    def test_the_balloon_and_zram_modules(self):
        self.assertEqual(VARS["relay_agent_vm_kernel_modules"], ["zram", "virtio_balloon"])
        for module in ("zram", "virtio_balloon"):
            with self.subTest(module=module, how="blacklisted"):
                conf = self.image.write("etc/modprobe.d/x.conf", "# why\nblacklist %s\n" % module)
                self.fails("module %s not blacklisted" % module)
                conf.write_text("install %s /bin/false\n" % module.replace("_", "-"), encoding="utf-8", newline="\n")
                self.fails("module %s not blacklisted" % module)
                conf.write_text("# blacklist %s\nblacklist %s_other\n" % (module, module), encoding="utf-8", newline="\n")
                self.assertEqual(self.image.run()[0], 0)
                conf.unlink()
            with self.subTest(module=module, how="not in the kernel"):
                self.image.write(KERNEL + "/modules.dep", "".join(l + "\n" for l in MODULES_DEP.splitlines() if "/%s.ko" % module not in l))
                self.fails("kernel 6.8.0-1-generic has module " + module)
                # Built in is as good as a file.
                self.image.write(KERNEL + "/modules.builtin", "kernel/x/%s.ko\n" % module)
                self.assertEqual(self.image.run()[0], 0)
                self.image.write(KERNEL + "/modules.builtin", "kernel/fs/ext4/ext4.ko\n")
                self.image.write(KERNEL + "/modules.dep", MODULES_DEP)
        # Every installed kernel, not one of them: the guest boots the newest.
        self.image.write("usr/lib/modules/6.8.0-2-generic/modules.dep", "kernel/drivers/virtio/virtio_balloon.ko.zst:\n")
        self.fails("kernel 6.8.0-2-generic has module zram")
        self.image.remove("usr/lib/modules/6.8.0-2-generic/modules.dep")
        self.image.remove(KERNEL + "/modules.dep")
        self.fails("a kernel with modules is installed")
        # The container check has no kernel of its own and says so in the settings.
        self.assertEqual(self.image.run(settings(kernel_checks=False))[0], 0)
        self.assertEqual(self.image.run(settings(kernel_checks="False"))[0], 0)

    def test_without_a_cache_disk_docker_waits_for_nothing(self):
        # The first version: the template has no cache disk, and Docker must start on that image.
        self.assertIs(DEFAULTS["relay_agent_vm_cache_disk"], False)
        self.assertEqual(self.image.run()[0], 0)
        for path in ("etc/systemd/system/cache.mount", "usr/lib/systemd/system/cache.mount",
                     "etc/systemd/system/multi-user.target.wants/cache.mount"):
            with self.subTest(path=path):
                # Left behind, the unit would wait at every boot for a labelled device that is not there.
                self.image.write(path, render("cache.mount.j2", **self.image.context))
                self.assertIn("/" + path, self.fails("no cache disk: no mount unit cache.mount"))
                self.image.remove(path)
        # A docker.service that requires the mount would never start.
        self.image.write(CACHE_DROPIN, "[Unit]\nRequiresMountsFor=/cache\n")
        self.fails("no cache disk: docker.service waits for no cache mount")
        self.image.write(CACHE_DROPIN, "[Unit]\n# RequiresMountsFor=/cache\n")
        self.assertEqual(self.image.run()[0], 0)
        self.image.remove(CACHE_DROPIN)
        # The cache path stays: Docker's data-root is below it, on the root disk.
        self.image.write("etc/fstab", "/dev/sdc /cache ext4 defaults 0 2\n")
        self.fails("no fstab line for /cache")
        self.image.write("etc/fstab", "")
        (self.image.root / "cache").rmdir()
        self.fails("cache path /cache")
        (self.image.root / "cache").mkdir()
        # The image of the other form is refused under these settings, and this one under the other's.
        code, failed, _ = self.image.run(settings(cache_disk=True))
        self.assertEqual((code, len(failed)), (1, 3), failed)
        self.image.with_cache_disk()
        code, failed, _ = self.image.run(settings(cache_disk=False))
        self.assertEqual((code, len(failed)), (1, 2), failed)
        # A word that is not a boolean is no setting at all.
        bad = self.image.write("bad.json", json.dumps(settings(cache_disk="maybe")))
        self.assertEqual(quiet_main(["--root", self._tmp.name, "--config", str(bad)]), 2)

    def test_the_cache_tasks_follow_the_switch(self):
        on, off = "relay_agent_vm_cache_disk | bool", "not (relay_agent_vm_cache_disk | bool)"
        cache = yaml.safe_load((ROLE / "tasks/cache.yml").read_text(encoding="utf-8"))
        self.assertNotIn("when", cache[0], "the cache path is made in both forms")
        self.assertEqual(cache[0]["ansible.builtin.file"]["path"], "{{ relay_agent_vm_cache_mount }}")
        self.assertEqual([t.get("when") for t in cache[1:]], [on, on, off])
        removal = cache[3]
        self.assertEqual(removal["ansible.builtin.file"]["state"], "absent")
        self.assertEqual(removal["loop"], [
            "/etc/systemd/system/multi-user.target.wants/{{ relay_agent_vm_cache_mount_unit }}",
            "/etc/systemd/system/{{ relay_agent_vm_cache_mount_unit }}"])
        docker = yaml.safe_load((ROLE / "tasks/docker.yml").read_text(encoding="utf-8"))
        dropin = "/etc/systemd/system/docker.service.d/10-relay-cache.conf"
        touching = [t for t in docker if dropin in (t.get("ansible.builtin.copy", {}).get("dest"),
                                                   t.get("ansible.builtin.file", {}).get("path"))]
        self.assertEqual([t.get("when") for t in touching], [on, off])
        self.assertEqual(touching[1]["ansible.builtin.file"]["state"], "absent")
        # Docker is enabled in both forms, and no other task of the role makes it wait for a mount.
        enable = next(t for t in docker if (t.get("ansible.builtin.command") or {}).get("argv", [None])[0] == "systemctl")
        self.assertNotIn("when", enable)
        text = "\n".join(line for p in role_files(".yml", ".j2") if "tests" not in p.parts for line in code_lines(p))
        self.assertEqual(text.count("RequiresMountsFor="), 1)
        # The switch is true or false and no other word.
        preflight = yaml.safe_load((ROLE / "tasks/preflight.yml").read_text(encoding="utf-8"))
        task = next(t for t in preflight if t["name"] == "Check the cache disk settings")
        self.assertIn("relay_agent_vm_cache_disk | string | lower in ['true', 'false']", task["ansible.builtin.assert"]["that"])

    def test_the_cache_disk_is_mounted_by_label(self):
        self.image.with_cache_disk()
        self.assertEqual(self.image.run()[0], 0)
        unit = render("cache.mount.j2", **role_context())
        self.assertIn("\nWhat=/dev/disk/by-label/relay-cache\nWhere=/cache\nType=ext4\nOptions=noatime,discard\n", unit)
        self.assertIn("\n[Install]\nWantedBy=multi-user.target\n", unit)
        for change, why in ((("What=/dev/disk/by-label/relay-cache", "What=/dev/sdc"), "a device name"),
                            (("What=/dev/disk/by-label/relay-cache", "What=/dev/disk/by-label/relay-workspace"), "the workspace"),
                            (("Where=/cache", "Where=/var/lib/docker"), "another mount point")):
            with self.subTest(why=why):
                self.image.write("etc/systemd/system/cache.mount", unit.replace(*change))
                self.fails("cache mount unit cache.mount")
        self.image.remove("etc/systemd/system/cache.mount")
        self.fails("cache mount unit cache.mount")
        self.image.write("etc/systemd/system/cache.mount", unit)
        self.fails_unless_enabled("cache.mount")
        self.image.write("etc/fstab", "/dev/sdc /cache ext4 defaults 0 2\n")
        self.fails("no fstab line for /cache")
        self.image.write("etc/fstab", "")
        for text in ("[Unit]\n# RequiresMountsFor=/cache\n", "[Unit]\nRequiresMountsFor=/workspace\n",
                     "[Unit]\n[Service]\nRequiresMountsFor=/cache\n", "RequiresMountsFor=/cache\n"):
            with self.subTest(text=text):
                self.image.write(CACHE_DROPIN, text)
                self.fails("docker.service waits for the cache mount")
        self.image.remove(CACHE_DROPIN)
        self.fails("docker.service waits for the cache mount")
        # systemd reads *.conf files and no other.
        backup = self.image.write(CACHE_DROPIN + ".bak", "[Unit]\nRequiresMountsFor=/cache\n")
        self.fails("docker.service waits for the cache mount")
        backup.unlink()
        self.image.write(CACHE_DROPIN, "[Unit]\nRequiresMountsFor=/cache\n")
        (self.image.root / "cache").rmdir()
        self.fails("cache path /cache")

    def test_cloud_init_is_dead(self):
        for package in ("cloud-init",):
            self.assertIn(package, VARS["relay_agent_vm_excluded_packages"])
        for path in ("etc/netplan/50-cloud-init.yaml", "var/lib/cloud/instance/user-data.txt",
                     "usr/lib/systemd/system-generators/cloud-init-generator"):
            with self.subTest(path=path):
                full = self.image.write(path, "x")
                code, failed, _ = self.image.run()
                self.assertEqual(code, 1)
                self.assertTrue(any(line.startswith("FAIL  no /" + path.split("/instance")[0]) for line in failed), failed)
                full.unlink()
                if "instance" in path:
                    full.parent.rmdir()
                    full.parent.parent.rmdir()
        self.image.remove("etc/cloud/cloud-init.disabled")
        self.fails("cloud-init marker file")
        self.image.write("etc/cloud/cloud-init.disabled", "")
        for text in ("users: []\n", "datasource_list: [ NoCloud, None ]\n", "# datasource_list: [ None ]\n"):
            with self.subTest(text=text):
                self.image.write("etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg", text)
                self.fails("cloud-init datasource list is [ None ]")

    def test_the_role_purges_cloud_init_and_keeps_it_off(self):
        tasks = yaml.safe_load((ROLE / "tasks/exclusions.yml").read_text(encoding="utf-8"))
        purge = tasks[0]["ansible.builtin.apt"]
        self.assertEqual((purge["name"], purge["state"], purge["purge"]), ("{{ relay_agent_vm_excluded_packages }}", "absent", True))
        written = {t["ansible.builtin.copy"]["dest"]: t["ansible.builtin.copy"]["content"]
                   for t in tasks if "ansible.builtin.copy" in t}
        self.assertIn("/etc/cloud/cloud-init.disabled", written)
        self.assertIn("\ndatasource_list: [ None ]\n", written["/etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg"])
        self.assertEqual(sorted(set(VARS["relay_agent_vm_cloud_init_leftovers"]) - set(VARS["relay_agent_vm_absent_paths"])), [])
        # The network file is written before cloud-init's is removed.
        imported = [t["ansible.builtin.import_tasks"] for t in yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))]
        self.assertLess(imported.index("network.yml"), imported.index("exclusions.yml"))
        self.assertLess(imported.index("packages.yml"), imported.index("memory.yml"))
        self.assertLess(imported.index("cache.yml"), imported.index("docker.yml"))

    def test_cloud_inits_default_user_is_not_in_the_image(self):
        self.assertEqual(VARS["relay_agent_vm_excluded_users"], ["ubuntu"])
        self.assertNotIn(DEFAULTS["relay_agent_vm_user"], VARS["relay_agent_vm_excluded_users"])
        accounts = (self.image.root / "etc/passwd").read_text(encoding="utf-8")
        self.image.write("etc/passwd", accounts + "ubuntu:x:1000:1000:Ubuntu:/home/ubuntu:/bin/bash\n")
        self.fails("no user ubuntu")
        self.image.write("etc/passwd", accounts)
        (self.image.root / "home/ubuntu").mkdir()
        self.fails("no /home/ubuntu")
        (self.image.root / "home/ubuntu").rmdir()
        self.image.write("etc/sudoers.d/90-cloud-init-users", "ubuntu ALL=(ALL) NOPASSWD:ALL\n")
        self.fails("no /etc/sudoers.d/90-cloud-init-users")

    def test_the_role_removes_what_cloud_init_made_for_a_login_and_leaves_a_key(self):
        """The four tasks, one after the other, on what grep and find say. The files themselves: the converge check."""
        tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/exclusions.yml").read_text(encoding="utf-8"))}
        names = ("Look for a key in the authorized_keys that cloud-init makes", "Remove an authorized_keys that holds no key",
                 "Look for anything of somebody's in the home of cloud-init's default user", "Remove cloud-init's default user and its home")
        look, empty, others, remove = (tasks[name] for name in names)
        # The home is looked through when the file without a key is gone: one that is still there is somebody's, like any other file.
        self.assertEqual([name for name in tasks if name in names], list(names))
        self.assertEqual(others["ansible.builtin.find"]["excludes"], "{{ relay_agent_vm_untouched_home }}")
        self.assertEqual(set(VARS["relay_agent_vm_untouched_home"]), {".bash_logout", ".bashrc", ".profile", ".ssh"})
        e = env()
        e.filters["regex_replace"] = lambda value, pattern, text: re.sub(pattern, text, value, count=1)
        homes = e.compile_expression(look["loop"][2:-2].strip())(**role_context())
        self.assertEqual(homes, ["/root", "/home/ubuntu"])
        self.assertEqual((remove["ansible.builtin.user"]["state"], remove["ansible.builtin.user"]["remove"]), ("absent", True))
        self.assertEqual((others["ansible.builtin.find"]["hidden"], others["ansible.builtin.find"]["recurse"],
                          others["ansible.builtin.find"]["file_type"]), (True, True, "any"))

        def files(*answers):
            results = [{"item": home, "rc": rc} for home, rc in zip(homes, answers)]
            return [r["item"] for r in e.compile_expression(empty["loop"][2:-2].strip())(**{look["register"]: {"results": results}})]

        def users(matched):
            results = [{"item": "ubuntu", "matched": matched}]
            return [r["item"] for r in e.compile_expression(remove["loop"][2:-2].strip())(**{others["register"]: {"results": results}})]
        self.assertEqual(files(1, 1), ["/root", "/home/ubuntu"], "a first boot without a key")
        self.assertEqual(files(0, 1), ["/home/ubuntu"], "a key for root stays")
        self.assertEqual(files(1, 0), ["/root"], "a key for the default user stays")
        self.assertEqual(files(2, 2), [], "no such file, or one that cannot be read")
        self.assertEqual((users(0), users(1)), (["ubuntu"], []))
        self.assertFalse({"when", "failed_when", "ignore_errors"} & set(remove), "a user that cannot be removed ends the build")

    @unittest.skipUnless(POSIX and shutil.which("grep"), "needs grep")
    def test_what_counts_as_an_authorized_keys_without_a_key(self):
        """What grep says of a file, by the task's own words."""
        look = next(t for t in yaml.safe_load((ROLE / "tasks/exclusions.yml").read_text(encoding="utf-8"))
                    if t["name"] == "Look for a key in the authorized_keys that cloud-init makes")
        self.assertEqual(look["failed_when"], "relay_agent_vm_authorized_keys.rc not in [0, 1, 2]")
        argv = look["ansible.builtin.command"]["argv"]
        key = "ssh-ed25519 " + "A" * 68 + " somebody\n"
        for text, rc in (("", 1), ("\n", 1), ("# a comment\n \t\n  # another\n", 1), ("#\r\n\r\n", 1), (key, 0), ("# why\n" + key, 0),
                         ("  " + key, 0), ('command="/bin/true" ' + key, 0), ("x", 0), (None, 2)):
            with self.subTest(text=text):
                path = self.image.root / "home/ubuntu/.ssh/authorized_keys"
                if text is None:
                    path.unlink()
                else:
                    self.image.write("home/ubuntu/.ssh/authorized_keys", text)
                done = subprocess.run([a.replace("{{ item }}", str(self.image.root / "home/ubuntu")) for a in argv], capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, rc)
                self.assertNotIn("ssh-", done.stdout, "a count, never a line of the file")

    def test_no_openbao_client_and_no_cred_helper(self):
        for name in ("openbao", "vault"):
            self.assertIn(name, VARS["relay_agent_vm_excluded_packages"])
        for name in ("bao", "openbao", "vault", "cred"):
            self.assertIn(name, VARS["relay_agent_vm_excluded_commands"])
        self.assertIn("bao", EXCLUDED)
        self.assertNotIn("bao", NAMES)
        for path in ("etc/openbao-agent/agent.hcl", "etc/openbao/x", "etc/vault.d/x"):
            with self.subTest(path=path):
                full = self.image.write(path, "x")
                self.fails("no /" + path.rsplit("/", 1)[0])
                full.unlink()
                full.parent.rmdir()
        token = self.image.write("home/relay/.vault-token", "x")
        self.assertIn("/home/relay/.vault-token", self.fails("no user key or credential file"))
        token.unlink()
        # Nothing in the role installs or configures one. The dev_worker role's helper is /usr/local/bin/cred.
        for name, task in all_tasks():
            if name in ("exclusions.yml", "checks.yml"):
                continue
            with self.subTest(file=name, task=task.get("name")):
                self.assertIsNone(re.search(r"openbao|\bbao\b|vault|/cred\b|role-id|approle", json.dumps(module_of(task)[1]), re.I))
        for path in sorted((ROLE / "templates").glob("*.j2")):
            self.assertIsNone(re.search(r"openbao|\bbao\b|vault|approle", path.read_text(encoding="utf-8"), re.I), path.name)

    def test_the_network_file_is_dhcp_and_nothing_else(self):
        text = render("netplan.yaml.j2", **role_context())
        plan = yaml.safe_load(text)
        self.assertEqual(plan, {"network": {"version": 2, "ethernets": {"relay-agent": {
            "match": {"name": "en*"}, "dhcp4": True, "dhcp6": False, "accept-ra": False, "dhcp-identifier": "mac",
            "optional": True}}}})
        path = VARS["relay_agent_vm_netplan_file"]
        for extra in ("      addresses: [192.0.2.7/24]\n", "      macaddress: 52:54:00:00:00:01\n",
                      "      nameservers: {addresses: [192.0.2.1]}\n"):
            with self.subTest(extra=extra):
                self.image.write(path, text + extra)
                self.fails("network file " + path)
        self.image.write(path, text.replace("dhcp4: true", "dhcp4: false"))
        self.fails("network file " + path)
        self.image.write(path, text)
        other = self.image.write("etc/netplan/90-other.yaml", "network: {version: 2}\n")
        self.fails("no other network file in /etc/netplan")
        other.unlink()
        self.image.remove(path)
        self.fails("network file " + path)

    def test_the_cache_disk_settings_and_docker(self):
        unit = env().from_string(VARS["relay_agent_vm_cache_mount_unit"])
        self.assertEqual(unit.render(**role_context()), "cache.mount")
        self.assertEqual(unit.render(**role_context(relay_agent_vm_cache_mount="/var/cache_disk")), "var-cache_disk.mount")
        self.assertLessEqual(len(DEFAULTS["relay_agent_vm_cache_label"]), 16)
        self.assertNotEqual(DEFAULTS["relay_agent_vm_cache_mount"], DEFAULTS["relay_agent_vm_workspace_mount"])
        docker = yaml.safe_load((ROLE / "tasks/docker.yml").read_text(encoding="utf-8"))
        dropins = [t["ansible.builtin.copy"] for t in docker if "docker.service.d/" in str(t.get("ansible.builtin.copy", {}).get("dest"))]
        self.assertEqual([d["dest"] for d in dropins], ["/etc/systemd/system/" + CACHE_DROPIN.split("system/", 1)[1]])
        self.assertIn("RequiresMountsFor={{ relay_agent_vm_cache_mount }}\n", dropins[0]["content"])
        self.assertNotIn("workspace", render("daemon.json.j2", **role_context()))

    # ---- the guest side of the parity probe ----
    def test_the_probe_units_as_rendered(self):
        context = role_context()
        path_unit = render("relay-agent-vm-probe.path.j2", **context)
        self.assertIn("\n[Path]\nPathExists=/run/relay-agent-vm-probe/request/request.json\nUnit=relay-agent-vm-probe.service\n", path_unit)
        self.assertIn("\n[Install]\nWantedBy=multi-user.target\n", path_unit)
        service = render("relay-agent-vm-probe.service.j2", **context)
        found = check.settings_of(check.section_of(service, "Service"))
        run = "/usr/local/sbin/relay-agent-vm-probe-run"
        # Root with two capabilities and no way to gain another; the probe step carries no prefix at all.
        root = "/usr/bin/setpriv --no-new-privs --inh-caps=-all --bounding-set=-all,+chown,+dac_override -- " + run
        self.assertEqual(found, {
            "Type": ["oneshot"], "User": ["relay"], "Group": ["relay"], "WorkingDirectory": ["/home/relay"],
            "ExecStartPre": ["+%s take --dir /run/relay-agent-vm-probe --group relay --program "
                             "/opt/relay/guest/fleet-parity-probe.mjs" % root],
            "ExecStart": ["%s probe --dir /run/relay-agent-vm-probe --node /usr/bin/node" % run],
            "ExecStopPost": ["+%s record --dir /run/relay-agent-vm-probe" % root],
            "TimeoutStartSec": ["4800"], "TimeoutStopSec": ["60"], "KillMode": ["control-group"], "UMask": ["0077"],
            "NoNewPrivileges": ["yes"], "StandardInput": ["null"], "StandardOutput": ["null"],
            "StandardError": ["journal"]})
        # A setting that would reach the probe step and make it another machine than the harness has. The bounding
        # set is one: a program with a file capability outside it does not start.
        self.assertNotIn("CapabilityBoundingSet=", "\n".join(l for l in service.splitlines() if not l.startswith("#")))
        # Started by the path unit only, once per request; never restarted, never a listener.
        self.assertNotIn("[Install]", service)
        self.assertNotIn("Restart", service)
        self.assertIn("\nConditionPathExists=/run/relay-agent-vm-probe/request/request.json\n", service)
        for text in (path_unit, service):
            self.assertIsNone(re.search(r"(?m)^(Listen|Accept|BindIPv6Only|SocketUser)", text))
        self.assertEqual(render("relay-agent-vm-probe.tmpfiles.conf.j2", **context).splitlines()[-5:], [
            "d /run/relay-agent-vm-probe 0755 root root -",
            "d /run/relay-agent-vm-probe/request 0700 root root -",
            "d /run/relay-agent-vm-probe/result 0700 root root -",
            "d /run/relay-agent-vm-probe/work 0750 root relay -",
            "d /run/relay-agent-vm-probe/out 0700 relay relay -"])

    def test_the_probe_tasks(self):
        tasks = yaml.safe_load((ROLE / "tasks/probe.yml").read_text(encoding="utf-8"))
        copy = next(t["ansible.builtin.copy"] for t in tasks if "ansible.builtin.copy" in t)
        self.assertEqual((copy["src"], copy["dest"], copy["owner"], copy["mode"]),
                         ("relay-agent-vm-probe-run.py", check.PROBE_RUNNER, "root", "0755"))
        templates = {t["ansible.builtin.template"]["dest"]: t["ansible.builtin.template"]["src"]
                     for t in tasks if "ansible.builtin.template" in t}
        self.assertEqual(templates, {
            check.PROBE_TMPFILES: "relay-agent-vm-probe.tmpfiles.conf.j2",
            "/etc/systemd/system/{{ item }}": "{{ item }}.j2",
            # The probe is measured with the tool PATH the harness has: the same template.
            "/etc/systemd/system/relay-agent-vm-probe.service.d/10-relay-agent-vm-toolchain.conf": "relay-toolchain-env.conf.j2"})
        harness = yaml.safe_load((ROLE / "tasks/guest_units.yml").read_text(encoding="utf-8"))
        self.assertIn("relay-toolchain-env.conf.j2", [t["ansible.builtin.template"]["src"] for t in harness
                                                      if "ansible.builtin.template" in t])
        enabled = [t["ansible.builtin.command"]["argv"] for t in tasks if "ansible.builtin.command" in t]
        self.assertEqual(enabled, [["systemctl", "enable", "relay-agent-vm-probe.path"]])
        self.assertEqual(VARS["relay_agent_vm_probe_units"], ["relay-agent-vm-probe.path", "relay-agent-vm-probe.service"])
        for unit in VARS["relay_agent_vm_probe_units"]:
            self.assertTrue((ROLE / "templates" / (unit + ".j2")).is_file(), unit)
        # After the user and node exist, before the exclusions and the checks.
        imported = [t["ansible.builtin.import_tasks"] for t in yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))]
        for earlier in ("user.yml", "node.yml", "harness.yml"):
            self.assertLess(imported.index(earlier), imported.index("probe.yml"))
        self.assertLess(imported.index("probe.yml"), imported.index("checks.yml"))

    def test_the_probe_paths_and_bounds_are_the_jobs(self):
        # One contract, two repositories' worth of files: the Job names the directories in its settings, the
        # image in its units. A change on either side alone fails here.
        jobs = jobs_config()
        base = VARS["relay_agent_vm_probe_dir"]
        for section in (jobs["probe"], jobs["gate"]["network"]):
            self.assertEqual(section["request_dir"], base + "/request")
            self.assertIn(section["mode"], ("baseline", "agent"))
        self.assertEqual(jobs["probe"]["result_dir"], base + "/result")
        # The gate reads no file of its VM: it finds the exit code as a directory below the /tmp of the whole VM.
        self.assertNotRegex((ROLE / "templates/relay-agent-vm-probe.service.j2").read_text(encoding="utf-8"),
                            r"(?m)^(PrivateTmp|PrivateMounts|TemporaryFileSystem|RootDirectory|DynamicUser)=")
        # The guest never ends a probe that is still waited for: the network rows, the tools, and the gate's disk step.
        waits = (jobs["probe"]["deadline_seconds"], jobs["probe"]["tools_seconds"], jobs["gate"]["network"]["deadline_seconds"],
                 jobs["gate"]["guest_wait_seconds"])
        self.assertGreater(DEFAULTS["relay_agent_vm_probe_timeout_s"], max(waits))
        text = RUNNER.read_text(encoding="utf-8")
        self.assertIn('RUN_ID = re.compile(r"%s")' % job.RUN_ID.pattern, text)
        limits = {}
        for name, value in re.findall(r"(?m)^(MAX_[A-Z_]+) = ([0-9 *]+)$", text):
            limits[name] = 1
            for factor in value.split("*"):
                limits[name] *= int(factor)
        self.assertGreaterEqual(limits["MAX_CONFIG_BYTES"], job.MAX_WRITE_BYTES)
        self.assertEqual(VARS["relay_agent_vm_probe_program"], guest_units.PROBE)
        # Every row the probe has can be asked for, and every row the Job asks for is one of them.
        rows = made.PROBE_ROWS
        self.assertLessEqual(len(rows), limits["MAX_ONLY"])
        row_id = re.compile(re.search(r'ROW_ID = re.compile\(r"([^"]+)"\)', text).group(1))
        self.assertEqual([row for row in rows if not row_id.fullmatch(row)], [])
        for section in (jobs["probe"], jobs["probe"]["network"], jobs["gate"]["network"]):
            self.assertEqual(sorted(set(section["only"]) - set(rows)), [])
        # What the Job stores is bounded below what the guest hands over at most; the Job refuses the rest.
        self.assertLessEqual(job.MAX_STORED_BYTES // 2, limits["MAX_REPORT_BYTES"])

    def test_the_probe_parts_of_the_image_check(self):
        service_path = "etc/systemd/system/" + PROBE_SERVICE
        service = render(PROBE_SERVICE + ".j2", **self.image.context)
        path_path = "etc/systemd/system/" + PROBE_PATH_UNIT
        path_unit = render(PROBE_PATH_UNIT + ".j2", **self.image.context)
        rules_path = "etc/tmpfiles.d/relay-agent-vm-probe.conf"
        rules = render("relay-agent-vm-probe.tmpfiles.conf.j2", **self.image.context)
        self.image.remove("usr/local/sbin/relay-agent-vm-probe-run")
        self.fails("probe runner /usr/local/sbin/relay-agent-vm-probe-run")
        self.image.write("usr/local/sbin/relay-agent-vm-probe-run", "x", "0644")
        self.assertIn("not an executable file", self.fails("probe runner /usr/local/sbin/relay-agent-vm-probe-run"))
        self.image.chmod("usr/local/sbin/relay-agent-vm-probe-run", "0755")
        for change, why in ((("request 0700 root root", "request 0755 root root"), "a request anyone may read"),
                            (("request 0700 root root", "request 0700 relay relay"), "a request the agent user may forge"),
                            (("result 0700 root root", "result 0750 root relay"), "a verdict the agent user may read"),
                            (("work 0750 root relay", "work 0770 root relay"), "a probe the agent user may change")):
            with self.subTest(why=why):
                self.assertIn(change[0], rules)
                self.image.write(rules_path, rules.replace(*change))
                self.fails("probe directories")
        self.image.write(rules_path, rules + "d /run/relay-agent-vm-probe/other 0777 root root -\n")
        self.fails("probe directories")
        self.image.remove(rules_path)
        self.fails("probe directories")
        self.image.write(rules_path, rules)
        for change, why in ((("request/request.json", "request/other.json"), "another file"),
                            (("Unit=relay-agent-vm-probe.service", "Unit=relay-holder.service"), "another unit"),
                            (("PathExists=", "PathChanged=/tmp/x\nPathExists="), "a second watch")):
            with self.subTest(why=why):
                self.image.write(path_path, path_unit.replace(*change))
                self.fails("probe path unit relay-agent-vm-probe.path")
        self.image.remove(path_path)
        self.fails("probe path unit relay-agent-vm-probe.path")
        self.image.write(path_path, path_unit)
        self.fails_unless_enabled(PROBE_PATH_UNIT)
        for change, why in ((("User=relay", "User=root"), "the probe as root"),
                            (("\nUser=relay\n", "\n"), "no user"),
                            (("ExecStart=/usr/local", "ExecStart=+/usr/local"), "the probe step with full privileges"),
                            (("ExecStartPre=+", "ExecStartPre="), "the take step as the agent user"),
                            (("ExecStartPre=+" + VARS["relay_agent_vm_probe_root_prefix"] + " ", "ExecStartPre=+"),
                             "the take step with every capability"),
                            (("+chown,+dac_override -- /usr/local/sbin/relay-agent-vm-probe-run record",
                              "+all -- /usr/local/sbin/relay-agent-vm-probe-run record"), "the record step likewise"),
                            (("NoNewPrivileges=yes", "NoNewPrivileges=no"), "new privileges"),
                            (("ExecStopPost=+", "ExecStopPost=+/bin/true\nExecStopPost=+"), "a step that is not the runner's")):
            with self.subTest(why=why):
                self.assertIn(change[0], service)
                self.image.write(service_path, service.replace(*change))
                self.fails("probe service relay-agent-vm-probe.service")
        self.image.remove(service_path)
        self.fails("probe service relay-agent-vm-probe.service")
        self.image.write(service_path, service)
        link = self.image.write("etc/systemd/system/multi-user.target.wants/" + PROBE_SERVICE, "")
        self.fails("relay-agent-vm-probe.service not enabled")
        link.unlink()
        # A path watch, never a listener.
        socket = self.image.write("etc/systemd/system/relay-agent-vm-probe.socket", "[Socket]\nListenStream=127.0.0.1:9\n")
        self.assertIn("/etc/systemd/system/relay-agent-vm-probe.socket", self.fails("the probe has no listener"))
        socket.unlink()
        self.image.write(service_path, service + "\n[Socket]\nListenStream=/run/x.sock\n")
        self.assertIn("ListenStream", self.fails("the probe has no listener"))
        self.image.write(service_path, service)
        self.assertEqual(self.image.run()[0], 0)

    def test_nothing_is_built_for_the_nonce_channel(self):
        # Owner decision O20 is open: no SMBIOS read, no guest-agent confinement, no enrolment directory.
        text = "\n".join(line for p in role_files(".yml", ".j2", ".py") if "tests" not in p.parts for line in code_lines(p))
        for word in ("dmi/id", "product_serial", "dmidecode", "nonce", "enrolment", "enrollment", "qemu-ga.conf",
                     "qemu-guest-agent.service.d", "block-rpcs", "blacklist-rpc"):
            with self.subTest(word=word):
                self.assertNotIn(word, text)

    def test_a_unit_whose_sandbox_names_a_path_that_nothing_makes(self):
        """relay-bootstrap.service listed /run/relay/router, which only its own first command made: systemd failed
        the unit five times at the sandbox, before that command, and no VM could enrol."""
        unit, rule = "usr/lib/systemd/system/relay-bootstrap.service", "usr/lib/tmpfiles.d/relay-guest.conf"
        text = "[Unit]\n[Service]\nExecStartPre=+/usr/bin/install -d /run/relay/router\nReadWritePaths=/run/relay/pin %s\n"
        self.image.carries(rule, "# why\nd /run/relay 0755 root root -\nd /run/relay/pin 0755 root root -\n")
        self.image.carries(unit, text % "/run/relay/router")
        self.assertIn("nothing makes /run/relay/router", self.fails("relay-bootstrap.service: the paths of its sandbox"))
        self.image.carries(unit, text % "-/run/relay/router")
        self.assertEqual(self.image.run()[0], 0, "a path marked optional may be absent")
        for sandbox in ("/run/relay/router", "\\\n  /run/relay/router", '"/run/relay/router"', "+/run/relay/router/"):
            with self.subTest(sandbox=sandbox):
                self.image.carries(unit, text % sandbox)
                self.fails("relay-bootstrap.service: the paths of its sandbox")
        self.image.carries(unit, text % "/run/relay/router")
        self.image.carries(rule, "d /run/relay/pin 0755 root root -\nd /run/relay/router 0700 relay relay -\n")
        self.assertEqual(self.image.run()[0], 0)
        # A file of the same name in /etc hides the release's rule.
        self.image.write("etc/tmpfiles.d/relay-guest.conf", "d /run/relay/pin 0755 root root -\n")
        self.assertIn("nothing makes /run/relay/router", "\n".join(self.image.run()[1]))
        self.image.remove("etc/tmpfiles.d/relay-guest.conf")
        # The unit's own runtime directory is made before the sandbox; a path outside /run has to be in the image.
        for setting, there in (("RuntimeDirectory=relay/own\nReadOnlyPaths=/run/relay/own", True), ("ReadOnlyPaths=/run/relay/own", False),
                               ("BindReadOnlyPaths=/etc/passwd:/run/names", True), ("BindReadOnlyPaths=/etc/nowhere:/run/names", False),
                               ("InaccessiblePaths=/dev/mem", True), ("ExecPaths=/opt/nowhere", False)):
            with self.subTest(setting=setting):
                self.image.carries(unit, "[Unit]\n[Service]\n%s\n" % setting)
                if there:
                    self.assertEqual(self.image.run()[0], 0)
                else:
                    self.fails("relay-bootstrap.service: the paths of its sandbox")

    def test_the_first_boot_enables_nothing(self):
        for text in ("enable nftables.service\ndisable *\n", "disable nftables.service\n", ""):
            with self.subTest(text=text):
                self.image.carries(PRESET, text)
                self.assertIn("does not say `disable *` alone", self.fails("first boot enables no unit nobody chose"))
        self.image.carries(PRESET, made.FILES[PRESET])
        for path in ("/usr/lib/systemd/system-preset/00-a.preset", "/etc/systemd/system-preset/00-a.preset"):
            self.image.write(path, "disable *\n")
            self.assertIn("the first preset file is " + path, self.fails("first boot enables no unit nobody chose"))
            self.image.remove(path)
        self.image.remove(PRESET)
        self.assertIn("the first preset file is /usr/lib/systemd/system-preset/90-systemd.preset", "\n".join(self.image.run()[1]))

    def test_the_role_refuses_an_ordering_cycle(self):
        """What systemd-analyze said of the units of relay commit 06ce21823, whose workspace.mount had no `nofail`."""
        tasks = yaml.safe_load((ROLE / "tasks/checks.yml").read_text(encoding="utf-8"))
        names = [t["name"] for t in tasks]
        read = tasks[names.index("Work out the boot's order")]
        refuse = tasks[names.index("Refuse an image whose units are in an ordering cycle")]
        self.assertEqual(read["ansible.builtin.command"]["argv"], ["systemd-analyze", "verify", "--man=no", "multi-user.target"])
        self.assertLess(names.index(read["name"]), names.index(refuse["name"]))
        jinja = env()
        jinja.tests["search"] = lambda value, pattern: re.search(pattern, value) is not None

        def passes(rc, stderr):
            context = {read["register"]: {"rc": rc, "stderr": stderr, "stderr_lines": stderr.splitlines()}}
            return all(jinja.compile_expression(c)(**context) for c in refuse["ansible.builtin.assert"]["that"])
        cycle = ("relay-workspace-init.service: Found ordering cycle on systemd-tmpfiles-setup.service/start\n"
                 "relay-workspace-init.service: Job systemd-tmpfiles-setup.service/start deleted to break ordering cycle starting with "
                 "relay-workspace-init.service/start\n")
        self.assertTrue(passes(0, ""))
        self.assertTrue(passes(1, "x.service: Command /usr/bin/x is not executable: No such file or directory\n"))
        self.assertFalse(passes(0, cycle))
        self.assertFalse(passes(1, cycle))
        self.assertFalse(passes(127, ""), "a check that did not run is no pass")

    def test_sealed(self):
        self.assertEqual(self.image.run()[0], 0)  # not asked: an unsealed build machine passes
        self.fails("sealed", sealed=True)
        self.image.write("etc/machine-id", "")
        self.fails("sealed", sealed=True)  # an empty file is not a first boot
        self.image.write("etc/machine-id", "uninitialized\n")
        self.assertEqual(self.image.run(sealed=True)[0], 0)
        self.image.remove("etc/machine-id")
        self.assertEqual(self.image.run(sealed=True)[0], 0)

    def test_the_names_of_the_failed_checks_and_nothing_of_what_was_found(self):
        """What a build that failed may say outside its VM (scripts/relay-agent-vm-build-guest.sh, `why`)."""
        self.assertEqual(self.image.run(names=True), (0, [], []))
        self.image.write("home/somebody/.ssh/id_ed25519", "x")
        self.image.write("usr/sbin/sshd", "x")
        code, _, lines = self.image.run(names=True, sealed=True)
        self.assertEqual((code, lines), (1, ["no command sshd", "no user key or credential file", "sealed: /etc/machine-id absent or `uninitialized`"]))

    def test_the_last_task_of_a_log_is_the_one_that_failed(self):
        """The build names it so. It holds while no task of the role goes on after a failure."""
        for path in sorted((ROLE / "tasks").glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^ *(- )?(rescue|always|ignore_errors|notify):", path.name)
            for name in re.findall(r"(?m)^ *- name: +(.+?) *$", text):
                self.assertRegex(re.sub(r"\{\{.*?\}\}", "x", name), r"^[ -~]{1,120}$", path.name)

    def test_bad_settings_exit_2(self):
        missing =os.path.join(self._tmp.name, "nope.json")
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
        self.assertEqual(imported, {"argparse", "hashlib", "json", "os", "sys"})
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertEqual(calls & {"system", "popen", "remove", "unlink", "rmdir", "rename", "chmod", "chown", "makedirs",
                                  "mkdir", "write", "symlink"}, set())
        opens = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "open"]
        for call in opens:
            self.assertIn([a.value for a in call.args[1:]], ([], ["rb"]), "open() for reading only")
            self.assertFalse({k.arg for k in call.keywords} - {"encoding", "errors"})


NODE_STUB = """#!/bin/sh
# A stand-in for node: it records what it was given and answers what the test prepared. It runs nothing.
printf '%s\\n' "$@" > "$STUB_STATE/argv"
cp "$1" "$STUB_STATE/probe-seen"
cp "$4" "$STUB_STATE/config-seen" 2> /dev/null || cp "$5" "$STUB_STATE/config-seen"
echo called >> "$STUB_STATE/calls"
cat "$STUB_STATE/stdout"
echo "stub: a line on standard error" >&2
exit "$(cat "$STUB_STATE/exit")"
"""


@unittest.skipUnless(POSIX, "the probe runner needs a POSIX file system (owners, modes, O_NOFOLLOW)")
class ProbeRunnerCase(unittest.TestCase):
    """The probe directories as the tmpfiles rule makes them, in a temporary directory, and a stand-in node."""

    PROBE = b"// a sample probe\n" + b"p" * 100000
    CONFIG = {"workspace": "/workspace"}
    REPORT = {"exitCode": 0, "mode": "baseline", "rows": [{"id": "toolchain.node", "status": "pass"}]}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.top = Path(self._tmp.name)
        self.base = self.top / "probe"
        self.base.mkdir(mode=0o755)
        for name, mode in (("request", 0o700), ("result", 0o700), ("work", 0o750), ("out", 0o700)):
            (self.base / name).mkdir()
            (self.base / name).chmod(mode)
        self.bin, self.state = self.top / "bin", self.top / "state"
        self.bin.mkdir()
        self.state.mkdir()
        stub = self.bin / "node"
        stub.write_text(NODE_STUB, encoding="utf-8", newline="\n")
        stub.chmod(0o755)
        self.answer(self.REPORT, 0)
        self.program = self.top / "opt/fleet-parity-probe.mjs"
        self.program.parent.mkdir()
        self.program.write_bytes(self.PROBE)
        import grp
        self.group = grp.getgrgid(os.getgid()).gr_name

    def answer(self, report, code):
        text = report if isinstance(report, str) else json.dumps(report, indent=2) + "\n"
        (self.state / "stdout").write_text(text, encoding="utf-8", newline="\n")
        (self.state / "exit").write_text(str(code), encoding="utf-8")

    def step(self, name, *extra, **env):
        """One step of the unit. ABORTS unless the stand-in is the first `node` on PATH."""
        path = str(self.bin) + os.pathsep + os.environ["PATH"]
        found = shutil.which("node", path=path)
        if found is None or Path(found).parent != self.bin:
            raise AssertionError("ABORT: the node stand-in is not first on PATH (%s)" % found)
        argv = [sys.executable, "-B", str(RUNNER), name, "--dir", str(self.base)]
        if name == "take":
            argv += ["--group", self.group, "--program", str(self.program), "--settle-seconds", "0.5"]
        if name == "probe":
            argv += ["--node", found]
        done = subprocess.run(argv + list(extra), capture_output=True, text=True, timeout=60, check=False,
                              env={"PATH": path, "STUB_STATE": str(self.state), **env})
        return done.returncode, done.stderr

    def service(self, **env):
        """What the service manager does with the unit: `take`, the probe only when that passed, then `record`."""
        code, said = self.step("take")
        if code == 0:
            said += self.step("probe")[1]
        said += self.step("record", **env)[1]
        return code, said

    def deliver(self, run_id="r0-1", config=..., write_request=True, **changes):
        """What the Job writes, in its order. `changes` replace fields of request.json; `config` is an object, or the
        bytes themselves."""
        config = self.CONFIG if config is ... else config
        config = config if isinstance(config, bytes) else json.dumps(config, sort_keys=True).encode()
        (self.base / "request/config.json").write_bytes(config)
        request = {"version": 2, "run_id": run_id, "mode": "baseline", "only": [],
                   "probe_sha256": hashlib.sha256(self.PROBE).hexdigest(), "config_sha256": hashlib.sha256(config).hexdigest()}
        request.update(changes)
        request = {key: value for key, value in request.items() if value is not ...}
        if write_request:
            (self.base / "request/request.json").write_text(json.dumps(request, sort_keys=True) + "\n", encoding="utf-8")
        return request

    def result(self, run_id="r0-1"):
        return json.loads((self.base / "result" / (run_id + ".json")).read_text(encoding="utf-8"))

    def forget(self):
        for path in (self.base / "result").iterdir():
            path.rmdir() if path.is_dir() else path.unlink()

    def listing(self, name):
        return sorted(p.name for p in (self.base / name).iterdir())

    def calls(self):
        try:
            return len((self.state / "calls").read_text(encoding="utf-8").splitlines())
        except OSError:
            return 0


class ProbeRunner(ProbeRunnerCase):
    def test_a_request_is_taken_run_and_recorded(self):
        self.deliver()
        code, said = self.service()
        self.assertEqual(code, 0, said)
        # Exactly the document the Job reads (kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, deliver_probe).
        self.assertEqual(self.result(), {"version": 2, "run_id": "r0-1", "state": "done", "exit_code": 0,
                                         "report": self.REPORT})
        work = str(self.base / "work")
        self.assertEqual((self.state / "argv").read_text(encoding="utf-8").splitlines(),
                         [work + "/probe.mjs", "--mode", "baseline", "--config", work + "/config.json", "--json"])
        self.assertEqual((self.state / "probe-seen").read_bytes(), self.PROBE)
        self.assertEqual(json.loads((self.state / "config-seen").read_text(encoding="utf-8")), self.CONFIG)
        # The verdict is root's alone (the guest agent reads as root); nothing else is left behind.
        self.assertEqual(stat.S_IMODE((self.base / "result/r0-1.json").stat().st_mode), 0o600)
        self.assertEqual((self.listing("request"), self.listing("work"), self.listing("out"), self.listing("result")),
                         ([], [], [], ["r0-1.exit-0", "r0-1.json"]))
        self.assertTrue((self.base / "result/r0-1.exit-0").is_dir())
        self.assertEqual(self.calls(), 1)
        self.assertNotIn("toolchain.node", said)  # its own words only, never a file's content
        self.assertIn("relay-agent-vm-probe-run: take: staged (run r0-1)", said)
        self.assertIn("relay-agent-vm-probe-run: record: recorded (run r0-1)", said)

    def test_what_is_staged_is_readable_by_the_group_and_not_writable(self):
        self.deliver(mode="agent", only=["network.internet", "network.hard-deny"])
        self.assertEqual(self.step("take")[0], 0)
        self.assertEqual(self.listing("work"), ["config.json", "probe.mjs", "run.json"])
        for name in self.listing("work"):
            self.assertEqual(stat.S_IMODE((self.base / "work" / name).stat().st_mode), 0o640, name)
        self.assertEqual(json.loads((self.base / "work/run.json").read_text(encoding="utf-8")),
                         {"version": 2, "run_id": "r0-1", "mode": "agent", "only": ["network.internet", "network.hard-deny"]})
        self.assertEqual(self.listing("request"), [])
        self.assertEqual(self.step("probe")[0], 0)
        self.assertEqual((self.state / "argv").read_text(encoding="utf-8").splitlines()[2:],
                         ["agent", "--config", str(self.base / "work/config.json"), "--json", "--only",
                          "network.internet,network.hard-deny"])
        for name in ("outcome.json", "report.json"):
            self.assertEqual(stat.S_IMODE((self.base / "out" / name).stat().st_mode), 0o600, name)

    def test_the_probes_own_exit_status_is_recorded(self):
        for exit_code, printed, report in ((1, {"exitCode": 1}, {"exitCode": 1}), (2, {"exitCode": 2}, {"exitCode": 2}),
                                           (3, "fleet-parity-probe: --mode must be baseline or agent\nusage: ...\n", None),
                                           (1, "[" * 100000, None)):
            with self.subTest(exit_code=exit_code, printed=printed):
                run = "r0-%d-%d" % (exit_code, len(str(printed)))
                self.answer(printed, exit_code)
                self.deliver(run_id=run)
                self.assertEqual(self.service()[0], 0)
                self.assertEqual(self.result(run), {"version": 2, "run_id": run, "state": "done",
                                                    "exit_code": exit_code, "report": report})
                self.assertTrue((self.base / "result" / ("%s.exit-%d" % (run, exit_code))).is_dir())

    def test_the_disk_step_of_the_gate_gets_its_answer(self):
        """relay's operator CLI asks for it, and knows this runner only by the contract its repository keeps in one file
        (tests/fixtures/vm-probe-request.json there; this is a copy)."""
        contract = json.loads((ROOT / "scripts/tests/fixtures/relay-vm-probe-request.json").read_text(encoding="utf-8"))
        text = RUNNER.read_text(encoding="utf-8")
        self.assertEqual((contract["version"], contract["runId"]), (2, re.search(r'RUN_ID = re.compile\(r"([^"]+)"\)', text)[1]))
        self.assertEqual((contract["directory"], contract["files"]),
                         (VARS["relay_agent_vm_probe_dir"], ["request/config.json", "request/request.json"]))
        self.assertEqual((contract["answer"], contract["notRun"]), ("result/<run_id>.exit-<word>", "failed"))
        for word, code in contract["exits"].items():
            with self.subTest(word):
                run = "gate-" + word
                self.answer({"exitCode": code}, code)
                request = self.deliver(run_id=run, mode=contract["mode"],
                                       config={"workspace": "/workspace", "disk": {"action": "write", "seed": "ab"}})
                self.assertEqual(sorted(request), sorted(contract["keys"]))
                self.assertEqual(self.service()[0], 0)
                self.assertEqual((self.state / "argv").read_text(encoding="utf-8").splitlines()[1:3], ["--mode", "disk"])
                self.assertTrue((self.base / "result" / ("%s.exit-%d" % (run, code))).is_dir())

    def test_exit_status_0_without_a_readable_report_is_not_a_pass(self):
        # The Job takes exit code 0 as the gate's pass. A pass without its evidence is recorded as a failure.
        for index, printed in enumerate(("", "[1, 2]\n", "not json", "[" * 100000, '{"a":' * 40 + "1" + "}" * 40)):
            with self.subTest(printed=printed[:20]):
                run = "r0-%d" % index
                self.answer(printed, 0)
                self.deliver(run_id=run)
                self.assertEqual(self.service()[0], 0)
                self.assertEqual(self.result(run), {"version": 2, "run_id": run, "state": "failed",
                                                    "reason": "report_missing"})
                self.assertTrue((self.base / "result" / (run + ".exit-failed")).is_dir(), "and not exit-0")

    def test_a_request_that_is_not_the_contracts_is_refused_and_the_probe_never_runs(self):
        other = hashlib.sha256(b"other").hexdigest()
        for changes, reason in (
                ({"probe_sha256": other}, "probe_sha256_mismatch"),
                ({"config_sha256": other}, "config_sha256_mismatch"),
                ({"parts": 4}, "request_keys"),
                ({"version": 1}, "request_version"),
                ({"version": True}, "request_version"),
                ({"mode": "selftest"}, "request_mode"),
                ({"mode": ["baseline"]}, "request_mode"),
                ({"only": "network.internet"}, "request_only"),
                ({"only": ["--config"]}, "request_only"),
                ({"only": ["a,b", "c d"]}, "request_only"),
                ({"only": [7]}, "request_only"),
                ({"only": ["network.internet\n"]}, "request_only"),
                ({"only": ["guest.no-tep"] * 65}, "request_only"),
                ({"probe_sha256": hashlib.sha256(self.PROBE).hexdigest() + "\n"}, "request_probe_sha256"),
                ({"probe_sha256": "ABC"}, "request_probe_sha256"),
                ({"config_sha256": None}, "request_config_sha256"),
                ({"argv": ["--self-test"]}, "request_keys"),
                ({"mode": ...}, "request_keys")):
            with self.subTest(changes=str(changes)):
                self.deliver(**changes)
                code, said = self.service()
                self.assertEqual(code, 1, said)
                self.assertEqual(self.result(), {"version": 2, "run_id": "r0-1", "state": "failed", "reason": reason})
                self.assertIn("take: %s (run r0-1)" % reason, said)
                self.assertEqual((self.listing("request"), self.listing("work"), self.listing("out")), ([], [], []))
                self.assertEqual(self.listing("result"), ["r0-1.exit-failed", "r0-1.json"])
                self.forget()
        self.assertEqual(self.calls(), 0)

    def test_a_program_that_is_not_the_pinned_one_or_not_there_is_not_run(self):
        """Another release's probe, an image made without one, and a link in its place."""
        for number, (change, reason) in enumerate((
                (lambda: self.program.write_bytes(self.PROBE + b" "), "probe_sha256_mismatch"),
                (lambda: self.program.write_bytes(b"x" * (runner.MAX_PROBE_BYTES + 1)), "probe_too_large"),
                (self.program.unlink, "probe"), (lambda: self.program.symlink_to(self.bin / "node"), "probe"))):
            with self.subTest(number):
                change()
                self.deliver()
                self.assertEqual(self.service()[0], 1)
                self.assertEqual(self.result()["reason"], reason)
                self.forget()
        self.assertEqual(self.calls(), 0)

    def test_a_config_that_is_not_an_object_is_refused(self):
        for config in ([1], "text", None, b"{not json", b"\xff\xfe", b'{"a":' * 5000 + b"1" + b"}" * 5000,
                       b'{"a":' * 40 + b"1" + b"}" * 40):
            with self.subTest(config=str(config)[:20]):
                self.deliver(config=config)
                self.assertEqual(self.service()[0], 1)
                self.assertEqual(self.result()["reason"], "config_not_an_object")
                self.forget()
        self.assertEqual(self.calls(), 0)

    def test_a_run_id_that_is_not_a_plain_word_names_no_file(self):
        for run_id in ("../../etc/cron.d/x", "/tmp/x", "R0", "", "a" * 64, "r0 1", "r0-1\n", 7, None, ["r0-1"]):
            with self.subTest(run_id=run_id):
                self.deliver(run_id=run_id)
                code, said = self.service()
                self.assertEqual(code, 1, said)
                self.assertIn("take: request_run_id\n", said)
                self.assertEqual((self.listing("request"), self.listing("work"), self.listing("result")), ([], [], []))
        self.assertEqual(sorted(p.name for p in self.top.iterdir()), ["bin", "opt", "probe", "state"])
        self.assertEqual(self.calls(), 0)

    def test_a_request_that_is_still_arriving_is_waited_for(self):
        # The path unit fires when request.json is created; the guest agent writes into it a moment later.
        request = self.deliver(write_request=False)
        (self.base / "request/request.json").write_bytes(b"")
        path = str(self.bin) + os.pathsep + os.environ["PATH"]
        child = subprocess.Popen([sys.executable, "-B", str(RUNNER), "take", "--dir", str(self.base), "--group", self.group,
                                  "--program", str(self.program), "--settle-seconds", "20"], stderr=subprocess.PIPE, env={"PATH": path})
        time.sleep(0.6)
        self.assertIsNone(child.poll(), "take gave up on an empty request at once")
        (self.base / "request/request.json").write_text(json.dumps(request)[:40], encoding="utf-8")
        time.sleep(0.4)
        (self.base / "request/request.json").write_text(json.dumps(request) + "\n", encoding="utf-8")
        said = child.communicate(timeout=30)[1].decode()
        self.assertEqual(child.returncode, 0, said)
        self.assertEqual(self.listing("work"), ["config.json", "probe.mjs", "run.json"])

    def test_a_request_that_never_becomes_whole_is_removed_and_names_no_run(self):
        self.deliver(write_request=False)
        for text in ('{"version": 2, "run_id": "r0-1", "mo', "[1, 2]\n", "x" * 20000, "[" * 16000, '{"a":' * 3000):
            with self.subTest(text=text[:20]):
                (self.base / "request/request.json").write_text(text, encoding="utf-8")
                code, said = self.step("take")
                self.assertEqual(code, 1)
                self.assertRegex(said, r"take: request_(unreadable|too_large)\n")
                # Removed: while it exists the path unit would start the service again.
                self.assertEqual(self.listing("request"), [])
                self.assertEqual(self.listing("result"), [])
                self.deliver(write_request=False)
        self.assertEqual(self.step("probe"), (0, "relay-agent-vm-probe-run: probe: nothing_staged\n"))
        self.assertEqual(self.step("record"), (0, ""))
        self.assertEqual(self.calls(), 0)

    def test_a_run_is_recorded_once(self):
        self.deliver()
        self.assertEqual(self.service()[0], 0)
        first = (self.base / "result/r0-1.json").read_bytes()
        self.answer({"exitCode": 1}, 1)
        self.deliver()
        code, said = self.service()
        self.assertEqual(code, 0, said)
        self.assertIn("take: already_recorded (run r0-1)", said)
        self.assertEqual((self.base / "result/r0-1.json").read_bytes(), first)
        self.assertEqual((self.calls(), self.listing("request"), self.listing("work")), (1, [], []))
        # Another run id is another run.
        self.deliver(run_id="r0-2")
        self.assertEqual(self.service()[0], 0)
        self.assertEqual((self.result("r0-2")["exit_code"], self.calls()), (1, 2))

    def test_a_result_without_its_directory_gets_it_and_the_probe_does_not_run_again(self):
        """The result and its directory are made one after the other, and the gate of R1 sees the second alone."""
        deepest = '{"a":' * (runner.MAX_DEPTH - 1) + "1" + "}" * (runner.MAX_DEPTH - 1)
        longest = json.dumps({"detail": "\u00e9" * 500000}, ensure_ascii=False)
        for count, (printed, code, word, state) in enumerate((
                (self.REPORT, 0, "0", "done"), ("not json", 0, "failed", "failed"), (deepest, 1, "1", "done"), (longest, 2, "2", "done")), 1):
            with self.subTest(word=word, printed=str(printed)[:20]):
                run = "r0-%d" % count
                result, marker = self.base / "result" / (run + ".json"), self.base / "result" / ("%s.exit-%s" % (run, word))
                self.answer(printed, code)
                self.deliver(run_id=run)
                self.assertEqual(self.service()[0], 0)
                self.assertEqual(self.result(run)["state"], state)
                marker.rmdir()
                first = result.read_bytes()
                self.deliver(run_id=run)
                code, said = self.service()
                self.assertEqual((code, self.calls()), (0, count), said)
                self.assertIn("take: already_recorded (run %s)" % run, said)
                self.assertTrue(marker.is_dir(), "the gate sees nothing else")
                self.assertEqual(result.read_bytes(), first)
        self.assertGreater(len(first), runner.MAX_REPORT_BYTES, "a result may be longer than the report it holds")
        # The same in `record`, for a result that came while the run was going on.
        self.deliver(run_id="r0-9")
        self.assertEqual((self.step("take")[0], self.step("probe")[0]), (0, 0))
        (self.base / "result/r0-9.json").write_text('{"exit_code": 1, "report": null, "run_id": "r0-9", "state": "done", "version": 2}\n', encoding="utf-8")
        code, said = self.step("record")
        self.assertEqual((code, self.result("r0-9")["exit_code"]), (0, 1))
        self.assertIn("record: already_recorded (run r0-9)", said)
        self.assertTrue((self.base / "result/r0-9.exit-1").is_dir())

    def test_a_link_is_never_followed(self):
        private = self.top / "private"
        private.write_text(json.dumps({"exitCode": 0, "leak": "SENTINEL"}), encoding="utf-8")
        # In the request: a configuration that is a link.
        self.deliver()
        (self.base / "request/config.json").unlink()
        os.symlink(str(private), str(self.base / "request/config.json"))
        self.assertEqual(self.service()[0], 1)
        self.assertEqual(self.result()["reason"], "config")
        self.forget()
        # In what the agent user left: a report and an outcome that are links to a file it could not read.
        self.deliver()
        self.assertEqual(self.step("take")[0], 0)
        self.assertEqual(self.step("probe")[0], 0)
        (self.base / "out/report.json").unlink()
        os.symlink(str(private), str(self.base / "out/report.json"))
        self.assertEqual(self.step("record")[0], 0)
        self.assertEqual(self.result(), {"version": 2, "run_id": "r0-1", "state": "failed", "reason": "report_missing"})
        self.forget()
        self.deliver()
        self.assertEqual(self.step("take")[0], 0)
        self.assertEqual(self.step("probe")[0], 0)
        (self.base / "out/outcome.json").unlink()
        outcome = self.top / "outcome"
        outcome.write_text('{"exit_code": 0}', encoding="utf-8")
        os.symlink(str(outcome), str(self.base / "out/outcome.json"))
        self.assertEqual(self.step("record")[0], 0)
        self.assertEqual(self.result(), {"version": 2, "run_id": "r0-1", "state": "failed", "reason": "probe_did_not_finish"})
        self.assertEqual(private.read_text(encoding="utf-8"), json.dumps({"exitCode": 0, "leak": "SENTINEL"}))
        self.assertTrue(outcome.exists())
        # A result path that is taken by a link is not written through.
        self.forget()
        os.symlink(str(private), str(self.base / "result/r0-9.json"))
        self.deliver(run_id="r0-9")
        code, said = self.service()
        self.assertEqual(code, 0)
        self.assertIn("already_recorded", said)
        self.assertIn("SENTINEL", private.read_text(encoding="utf-8"))
        self.assertEqual(self.listing("result"), ["r0-9.json"], "and nothing is made of what it leads to")

    def test_a_probe_that_did_not_finish_is_recorded_as_failed(self):
        for env, outcome, reason in (({}, None, "probe_did_not_finish"),
                                     ({"SERVICE_RESULT": "timeout"}, None, "probe_timeout"),
                                     ({"SERVICE_RESULT": "oom-kill"}, None, "probe_out_of_memory"),
                                     ({"SERVICE_RESULT": "signal"}, None, "probe_did_not_finish"),
                                     # It had ended: its own status counts, not how the unit was stopped later.
                                     ({"SERVICE_RESULT": "timeout"}, '{"exit_code": 1}', None),
                                     ({}, '{"exit_code": 0}', "report_missing"),
                                     ({}, '{"exit_code": -9}', "probe_did_not_finish"),
                                     ({}, '{"exit_code": true}', "probe_did_not_finish"),
                                     ({}, '{"exit_code": 256}', "probe_did_not_finish"),
                                     ({}, '{"reason": "report_too_large"}', "report_too_large"),
                                     ({}, '{"reason": "Not A Word; rm -rf"}', "probe_did_not_finish"),
                                     ({}, "not json", "probe_did_not_finish")):
            with self.subTest(env=env, outcome=outcome):
                self.deliver()
                self.assertEqual(self.step("take")[0], 0)
                if outcome is not None:
                    (self.base / "out/outcome.json").write_text(outcome, encoding="utf-8")
                self.assertEqual(self.step("record", **env)[0], 0)
                want = ({"version": 2, "run_id": "r0-1", "state": "done", "exit_code": 1, "report": None} if reason is None
                        else {"version": 2, "run_id": "r0-1", "state": "failed", "reason": reason})
                self.assertEqual(self.result(), want)
                self.assertEqual((self.listing("work"), self.listing("out")), ([], []))
                self.forget()

    def test_a_report_over_the_bound_is_not_kept(self):
        self.answer("x" * (runner.MAX_REPORT_BYTES + 4096), 0)
        self.deliver()
        code, said = self.service()
        self.assertEqual(code, 0)
        self.assertIn("probe: report_too_large (run r0-1)", said)
        self.assertEqual(self.result(), {"version": 2, "run_id": "r0-1", "state": "failed", "reason": "report_too_large"})
        self.assertEqual(self.listing("out"), [])

    def test_a_node_that_cannot_be_started_is_recorded(self):
        self.deliver()
        self.assertEqual(self.step("take")[0], 0)
        self.assertEqual(self.step("probe", "--node", str(self.top / "no-such-node"))[0], 1)
        self.assertEqual(self.step("record")[0], 0)
        self.assertEqual(self.result()["reason"], "probe_not_started")

    def test_a_request_directory_others_may_write_to_is_not_trusted(self):
        self.deliver()
        (self.base / "request").chmod(0o770)
        code, said = self.step("take")
        self.assertEqual((code, said), (1, "relay-agent-vm-probe-run: take: directory_not_private\n"))
        self.assertEqual((self.listing("work"), self.listing("result")), ([], []))
        (self.base / "request").chmod(0o700)
        (self.base / "result").chmod(0o755)
        self.assertEqual(self.step("take")[0], 0)  # readable is not writable; the tmpfiles rule keeps it at 0700

    def test_a_request_in_an_image_without_the_group_is_removed(self):
        self.deliver()
        code, said = self.step("take", "--group", "no-such-group")
        self.assertEqual((code, said), (1, "relay-agent-vm-probe-run: take: group_unknown\n"))
        # While it exists the path unit would start the service again.
        self.assertEqual([self.listing(name) for name in ("request", "work", "result")], [[], [], []])
        self.assertEqual(self.calls(), 0)

    def test_what_was_left_from_an_earlier_request_is_cleared_first(self):
        (self.base / "work/probe.mjs").write_text("// stale", encoding="utf-8")
        (self.base / "work/run.json").write_text('{"run_id": "stale", "mode": "agent", "only": []}', encoding="utf-8")
        (self.base / "out/outcome.json").write_text('{"exit_code": 0}', encoding="utf-8")
        (self.base / "out/dir").mkdir()
        (self.base / "out/dir/file").write_text("x", encoding="utf-8")
        self.deliver(probe_sha256="0" * 64)
        self.assertEqual(self.service()[0], 1)
        self.assertEqual((self.listing("work"), self.listing("out"), self.listing("result")), ([], [], ["r0-1.exit-failed", "r0-1.json"]))
        self.assertEqual(self.calls(), 0)

    def test_usage(self):
        for argv in (["take", "--dir", str(self.base)], ["probe", "--dir", str(self.base)], ["record"], ["start", "--dir", "x"]):
            done = subprocess.run([sys.executable, "-B", str(RUNNER), *argv], capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 2, argv)


class GuestAgent:
    """The Proxmox API's guest-agent file write and file read as the Job's driver calls them, on the probe
    directory instead of a VM. A written request.json starts the unit, as the path unit does in a guest."""

    def __init__(self, case):
        self.case, self.writes, self.reads = case, [], 0

    def vm(self, vmid, suffix):
        return suffix

    def guest_path(self, name):
        base = VARS["relay_agent_vm_probe_dir"] + "/"
        if not name.startswith(base):
            raise AssertionError("the Job named a path outside the image's probe directory: " + name)
        return self.case.base / name[len(base):]

    def request(self, method, path, params=None, timeout=None):
        if (method, path) == ("POST", "agent/file-write"):
            if params.get("encode") != 0:
                raise AssertionError("the Job did not send base64")
            try:
                self.guest_path(params["file"]).write_bytes(base64.b64decode(params["content"], validate=True))
            except FileNotFoundError:
                raise job.ApiStatus(500) from None
            self.writes.append(params["file"])
            if params["file"].endswith("/request.json"):
                self.case.service()
            return None
        if (method, path) == ("GET", "agent/file-read"):
            self.reads += 1
            try:
                return {"content": self.guest_path(params["file"]).read_text(encoding="utf-8")}
            except OSError:
                raise job.ApiStatus(500) from None
        raise AssertionError("an API call the probe delivery does not make: %s %s" % (method, path))


class ProbeContract(ProbeRunnerCase):
    """THE JOB'S OWN CODE on one side (deliver_probe of kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, with the committed settings), the
    image's runner on the other. The VM in between and the release's probe are stand-ins."""
    PROBE = made.PROBE.encode()
    PIN = hashlib.sha256(PROBE).hexdigest()

    def section(self, name):
        jobs = jobs_config()
        section = {"probe": jobs["probe"], "network": {**jobs["probe"], **jobs["probe"]["network"]},
                   "gate": jobs["gate"]["network"]}[name].copy()
        config = self.top / "probe-config.json"
        config.write_text(json.dumps({"workspace": "/workspace", "compose": {"dir": "/workspace/sample", "service": "test"}}),
                          encoding="utf-8")
        section.update(probe_config_file=str(config), deadline_seconds=30, poll_seconds=0.05)
        return section

    def run_probe(self, section, run, pin=PIN):
        agent = GuestAgent(self)
        with mock.patch.object(job, "power_state", return_value="running"), contextlib.redirect_stdout(io.StringIO()) as events:
            answer = job.deliver_probe(section, "probe", agent, 990002, job.Clock(section["deadline_seconds"], section["poll_seconds"]),
                                       run, pin, job.probe_inputs(section, "probe"))
        return answer, agent, [json.loads(line) for line in events.getvalue().splitlines()]

    def test_the_r0_probe_from_the_jobs_request_to_the_jobs_verdict(self):
        section = self.section("probe")
        (exit_code, report), agent, events = self.run_probe(section, "r0-1")
        self.assertEqual((exit_code, json.loads(report)), (0, self.REPORT))
        # What node was given is the release's probe, whole, and the Job's configuration, byte for byte.
        self.assertEqual((self.state / "probe-seen").read_bytes(), self.PROBE)
        self.assertEqual(json.loads((self.state / "config-seen").read_text(encoding="utf-8")),
                         json.loads(Path(section["probe_config_file"]).read_text(encoding="utf-8")))
        argv = (self.state / "argv").read_text(encoding="utf-8").splitlines()
        self.assertTrue(section["only"])  # the tools' rows, without the build measurement: they have a clock of their own
        self.assertEqual(argv[1:3] + argv[5:], ["--mode", section["mode"], "--json", "--only", ",".join(section["only"])])
        self.assertEqual(agent.writes, [section["request_dir"] + name for name in ("/config.json", "/request.json")])
        self.assertEqual([e["event"] for e in events], ["probe_asked_for", "probe_result"])

    def test_the_gate_reads_the_exit_code_off_a_directory(self):
        """class Gate, `network`, whose token may write a file in the guest and read none."""
        section = self.section("gate")
        for answer, wanted in ((0, 0), (1, 1), (2, 2), (3, 3), ("other release", "failed")):
            with self.subTest(answer):
                self.answer(self.REPORT, answer if answer in (0, 1, 2, 3) else 0)
                agent = GuestAgent(self)
                pin = self.PIN if answer in (0, 1, 2, 3) else "0" * 64
                gate = types.SimpleNamespace(pve=agent, section={"network": section}, look=lambda: None, config={
                    "relay": {"probe_commit": "b" * 40, "probe_path": guest_units.PROBE, "probe_sha256": pin}})
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(job.Gate.network(gate, 990002), wanted)
                self.assertEqual(agent.reads, 0)

    def test_the_network_rows_and_a_probe_that_fails(self):
        section = self.section("network")
        self.assertTrue(section["only"])
        self.answer({"exitCode": 1, "rows": [{"id": section["only"][0], "status": "fail"}]}, 1)
        (exit_code, report), _, _ = self.run_probe(section, "r1-1")
        self.assertEqual((exit_code, json.loads(report)["exitCode"]), (1, 1))
        argv = (self.state / "argv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[1:3] + argv[5:], ["--mode", "agent", "--json", "--only", ",".join(section["only"])])

    def test_a_refusal_in_the_guest_fails_the_job_at_once(self):
        section = self.section("probe")
        started = time.monotonic()
        with self.assertRaises(job.Failure) as caught:
            self.run_probe(section, "r0-2", pin="0" * 64)
        self.assertEqual(caught.exception.code, "probe_did_not_run")
        self.assertLess(time.monotonic() - started, 20, "the Job waited out its deadline")
        self.assertEqual(self.result("r0-2"), {"version": 2, "run_id": "r0-2", "state": "failed",
                                               "reason": "probe_sha256_mismatch"})
        self.assertEqual(self.calls(), 0)

    def test_a_pass_without_a_report_fails_the_job(self):
        self.answer("", 0)
        with self.assertRaises(job.Failure) as caught:
            self.run_probe(self.section("probe"), "r0-3")
        self.assertEqual(caught.exception.code, "probe_did_not_run")


class ProbeRunnerSource(unittest.TestCase):
    def test_it_opens_no_connection_and_reads_no_credential(self):
        tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported, {"argparse", "grp", "hashlib", "json", "os", "re", "shutil", "stat", "subprocess",
                                    "sys", "time"})
        # One child process, the probe, and nothing through a shell.
        text = RUNNER.read_text(encoding="utf-8")
        self.assertEqual(text.count("subprocess.Popen("), 1)
        for word in ("shell=True", "os.system", "os.popen", "socket", "urllib", "http.client", "token", "password"):
            self.assertNotIn(word, text, word)
        # It never follows a link and never writes over a file.
        for call in re.findall(r"os\.open\(([^\n]*)", text):
            self.assertIn("os.O_NOFOLLOW", call, call)
        self.assertEqual(text.count("open("), text.count("os.open(") + text.count("subprocess.Popen("))
        self.assertTrue(text.startswith("#!/usr/bin/python3\n"))


@unittest.skipUnless(POSIX, "a shell script with stand-ins on PATH")
class NpmLockScript(unittest.TestCase):
    """scripts/relay-agent-vm-npm-lock.sh, with a `docker` that answers what npm would have made, and a `python3`."""
    MADE = {"own": '{"private": true}\n', "lock": '{"packages": {"node_modules/x": {\n"integrity": "sha512-x"}}}\n'}
    WHOLE = {"9.9.9/package.json": MADE["own"], "9.9.9/package-lock.json": MADE["lock"]}
    ANSWER, PYTHON = "cat > /dev/null; printf %%s %s" % shlex.quote(json.dumps(MADE)), 'exec %s "$@"' % shlex.quote(sys.executable)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.top = Path(self._tmp.name)
        for name in ("scripts", "bin", "tmp"):
            (self.top / name).mkdir()
        self.script = Path(shutil.copy(ROOT / "scripts/relay-agent-vm-npm-lock.sh", self.top / "scripts"))
        self.versions = self.top / "ansible/roles/relay_agent_vm/files/npm/codex"

    def lock(self, docker=ANSWER, python3=PYTHON, **others):
        """Asks for the lock of Codex 9.9.9. ABORTS unless every stand-in is the first of its name on PATH."""
        path = str(self.top / "bin") + os.pathsep + os.environ["PATH"]
        for name, does in {"docker": docker, "python3": python3, **others}.items():
            (self.top / "bin" / name).write_text("#!/bin/sh\n%s\n" % does, encoding="utf-8", newline="\n")
            (self.top / "bin" / name).chmod(0o755)
            if shutil.which(name, path=path) != str(self.top / "bin" / name):
                raise AssertionError("ABORT: the %s stand-in is not first on PATH" % name)
        done = subprocess.run(["bash", str(self.script), "codex", "9.9.9"], capture_output=True, text=True, timeout=60, check=False,
                              env={"PATH": path, "TMPDIR": str(self.top / "tmp")})
        self.assertEqual(list((self.top / "tmp").iterdir()), [])
        return done.returncode, done.stdout + done.stderr

    def there(self):
        return {str(p.relative_to(self.versions)): p.read_text(encoding="utf-8") for p in self.versions.rglob("*") if p.is_file()}

    def test_a_lock_is_there_whole_or_not_at_all(self):
        for what, stand_ins in (("no python3", {"python3": "exit 127"}), ("a python3 that is a launcher and runs nothing", {"python3": "exit 0"}),
                                ("a python3 that stops after the first file", {"python3": 'echo "{}" > "$3/package.json"; exit 1'}),
                                ("npm failed", {"docker": "cat > /dev/null; exit 1"}),
                                ("a lock without a package", {"docker": """cat > /dev/null; echo '{"own": "{}", "lock": "{}"}'"""})):
            with self.subTest(what=what):
                code, said = self.lock(**stand_ins)
                self.assertNotEqual(code, 0, said)
                self.assertEqual(list(self.versions.glob("*")), [], "in the way of the next call")
        # What another call has there, or left when it was killed, is no lock and no part of this one, and stays as it is.
        left = self.versions / "9.9.9.new"
        left.mkdir(parents=True)
        (left / "other.json").write_text("{}", encoding="utf-8")
        code, said = self.lock()
        self.assertEqual((code, said.splitlines()[-1].rsplit(": ", 1)[1]), (0, "1 packages"), said)
        self.assertEqual((self.there(), stat.S_IMODE((self.versions / "9.9.9").stat().st_mode)),
                         ({**self.WHOLE, "9.9.9.new/other.json": "{}"}, stat.S_IMODE(left.stat().st_mode)))
        code, said = self.lock(docker="cat > /dev/null; exit 1")
        self.assertEqual((code, "a lock is not written over" in said, self.there()), (1, True, {**self.WHOLE, "9.9.9.new/other.json": "{}"}))

    def test_of_two_runs_for_one_version_one_makes_the_lock_and_it_is_whole(self):
        """The second starts between the last look of the first at its files and the move, and has one file until that move is done."""
        def wait(path):
            return "n=0; until [ -e %s ] || [ $n = 200 ]; do sleep 0.05; n=$((n+1)); done" % shlex.quote(str(path))
        second, half, script = (shlex.quote(str(path)) for path in (self.top / "second", self.top / "half", self.script))
        code, said = self.lock(
            grep='%s "$@"; code=$?\nif mkdir %s 2>/dev/null; then bash %s codex 9.9.9 >&2 & %s; fi\nexit $code' % (
                shlex.quote(shutil.which("grep")), second, script, wait(self.top / "half")),
            python3='if [ -e %s ]; then echo "{}" > "$3/package.json"; : > %s; %s; fi\n%s' % (second, half, wait(self.versions / "9.9.9"), self.PYTHON))
        # The second holds this call's stderr open, so it has ended too: it found the lock there, and took its own directory away.
        self.assertTrue((self.top / "half").exists(), said)
        self.assertEqual((code, said.count(": 1 packages\n"), said.count("mv: cannot "), self.there()), (0, 1, 1, self.WHOLE), said)
        self.assertEqual([p.name for p in self.versions.iterdir()], ["9.9.9"])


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

    def test_the_role_types_no_agent_address(self):
        # The agent subnets are allocated in docs/network-plan.md and vnets.yaml, and typed nowhere else.
        self.assertEqual(DEFAULTS["relay_agent_vm_segment_cidr"], "")
        text = "\n".join(code_lines(ROLE / "defaults/main.yml"))
        self.assertEqual(sorted(set(re.findall(r"\b[0-9]{1,3}(?:[.][0-9]{1,3}){3}(?:/[0-9]{1,2})?", text))), ["10.251.0.0/16"])
        self.assertIn("docs/network-plan.md", (ROLE / "defaults/main.yml").read_text(encoding="utf-8"))

    def test_the_converge_check_is_not_privileged(self):
        text = (ROLE / "tests/test-converge-docker.sh").read_text(encoding="utf-8")
        run_line = text[text.index("docker run"):]
        for flag in ("--privileged", "--cap-add", "--network host", "--pid", "docker.sock"):
            self.assertNotIn(flag, run_line)

    def test_the_runbooks_commands_have_options_that_the_image_check_knows(self):
        """Each command goes to the program's own `main`: an option that it does not know ends there, before any settings are read."""
        runbook = (ROOT / "docs/runbooks/relay-agent-vm-image.md").read_text(encoding="utf-8")
        commands = re.findall(r"(?m)^ *relay-agent-vm-image-check( .*)?$", runbook.replace("<mount>", "/mnt"))
        self.assertTrue(commands)
        for command in commands:
            with self.subTest(command=command), mock.patch.object(check, "load_config", side_effect=check.ConfigError("no image here")) as asked:
                with contextlib.suppress(SystemExit):
                    quiet_main(shlex.split(command))
                asked.assert_called_once()


if __name__ == "__main__":
    unittest.main()
