"""The dev_worker tool manifest and scripts/tools-parity.py (relay#1027, fleet agent parity).

ansible/roles/dev_worker/files/tool-manifest.json is the one list of the third-party tools the dev_worker role
installs: the role's defaults read their pins from it, the fleet guest image is built from it, and
scripts/tools-parity.py checks a machine against it. These tests keep the three in step:

- the manifest's shape, which the image build and the checker rely on;
- coverage both ways: every apt task, download, npm install, rustup run, git clone, TPM plugin install and role
  import in the role's task files is a manifest entry of that task file (or of a task file that imports it), and
  every entry has its install site, whose URL, checksum, package and version are the manifest's;
- the defaults read every pin from the manifest, and no default or task repeats one; `when` and `required` agree
  with tasks/main.yml, the role defaults and group_vars/dev_workers.yml;
- tools-parity.py on a fake machine (stub commands on a private PATH): the pass and fail paths, the exit codes,
  and that it neither hands the caller's environment to a probe nor prints a command's output.

The real-Ansible side (the lookup resolving in every context, daemon.json, the address-pool check) is
ansible/roles/dev_worker/tests/test-tool-manifest.sh. Stdlib + PyYAML, like the rest of scripts/tests.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible" / "roles" / "dev_worker"
MANIFEST_PATH = ROLE / "files" / "tool-manifest.json"
PARITY = REPO / "scripts" / "tools-parity.py"
MANIFEST = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
TOOLS = MANIFEST["tools"]
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text(encoding="utf-8"))
FLEET = yaml.safe_load((REPO / "ansible" / "group_vars" / "dev_workers.yml").read_text(encoding="utf-8"))

INSTALLS = {"apt", "deb", "binary", "tarball", "npm", "runtime", "script", "git", "tpm", "bundled"}
MATCHES = {"exact", "floor", "minor", "major", "any"}
TOOL_KEYS = {"task_file", "also_in", "install", "apt_repo", "packages", "version", "match", "required", "when", "url",
             "sha256", "checksum_url", "checksum_algorithm", "bundled_with", "via_role", "purpose", "probe"}
PROBE_KEYS = {"command", "exists", "file", "names", "search_paths", "path_only", "regex", "missing_on_error", "env"}

# Every pin the defaults read from the manifest: (variable, tool, field). A new pinned tool adds a row.
DERIVED = [
    ("dev_worker_node_major", "nodejs", "version"),
    ("dev_worker_yq_version", "yq", "version"),
    ("dev_worker_gh_dash_version", "gh-dash", "version"),
    ("dev_worker_oxker_version", "oxker", "version"),
    ("dev_worker_helm_version", "helm", "version"),
    ("dev_worker_k9s_version", "k9s", "version"),
    ("dev_worker_kubectl_minor", "kubectl", "version"),
    ("dev_worker_ttyd_version", "ttyd", "version"),
    ("dev_worker_caddy_version", "caddy", "version"),
    ("dev_worker_tpm_version", "tpm", "version"),
    ("dev_worker_claude_code_pkg", "claude-code", "packages[0]"),
    ("dev_worker_claude_code_min_version", "claude-code", "version"),
    ("dev_worker_codex_pkg", "codex", "packages[0]"),
    ("dev_worker_codex_version", "codex", "version"),
    ("dev_worker_qwen_pi_version", "pi", "version"),
    ("dev_worker_qwen_node_version", "qwen-node", "version"),
    ("dev_worker_qwen_node_sha256", "qwen-node", "sha256"),
    ("dev_worker_herdr_version", "herdr", "version"),
    ("dev_worker_herdr_sha256", "herdr", "sha256"),
    ("dev_worker_openbao_version", "bao", "version"),
    ("dev_worker_openbao_sha256", "bao", "sha256"),
]
APT_LISTS = {"dev_worker_base_packages": "packages.yml", "dev_worker_toolchain_packages": "toolchains.yml",
             "dev_worker_docker_packages": "docker.yml"}


def fmt(template, tool):
    return template.replace("{version}", tool.get("version") or "")


def apt_list(task_file):
    return [p for t in TOOLS.values() if t["task_file"] == task_file and t["install"] == "apt" for p in t["packages"]]


def default_value(name):
    """A role default as the role resolves it: the manifest-derived ones from the manifest, the rest as written."""
    for var, tool, field in DERIVED:
        if var == name:
            return TOOLS[tool]["packages"][0] if field == "packages[0]" else TOOLS[tool][field]
    if name in APT_LISTS:
        return apt_list(APT_LISTS[name])
    value = DEFAULTS[name]
    return resolve(value) if isinstance(value, str) else value


def resolve(text):
    """Substitute `{{ dev_worker_* }}` (the form tasks use) with the defaults' values; a block's or a task's own
    variable stays as written."""
    def sub(m):
        if m.group(1) not in DEFAULTS:
            return m.group(0)
        v = default_value(m.group(1))
        return v if isinstance(v, str) else json.dumps(v)
    return re.sub(r"\{\{ (dev_worker_[a-z0-9_]+) \}\}", sub, text)


def outside_readers(root):
    """file:line under root/ansible, outside the dev_worker role, that READS a manifest-derived variable. A line
    that only defines one (`dev_worker_yq_version: "4.45.0"`, an inventory override) is not a reader; a
    definition whose value uses one is."""
    names = [v for v, _, _ in DERIVED] + list(APT_LISTS) + ["dev_worker_tool_manifest", "dev_worker_tools"]
    alt = "|".join(re.escape(n) for n in names)
    used = re.compile(r"\b(%s)\b" % alt)
    defined = re.compile(r"^\s*(?:-\s+)?(?:%s)\s*:" % alt)
    role = root / "ansible" / "roles" / "dev_worker"
    hits = []
    for path in sorted((root / "ansible").rglob("*")):
        if path.suffix not in (".yml", ".yaml", ".j2", ".json") or role in path.parents:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if used.search(defined.sub("", line, count=1)):
                hits.append("%s:%d" % (path.relative_to(root).as_posix(), n))
    return hits


def walk(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        if "block" in t:
            yield from walk(t["block"])
            yield from walk(t.get("rescue"))
            yield from walk(t.get("always"))
            continue
        yield t


def module(task):
    for k, v in task.items():
        if k.startswith("ansible.builtin.") or k.startswith("community.") or k.startswith("ansible.posix."):
            return k.rsplit(".", 1)[1], (v if isinstance(v, dict) else {"_raw": v})
    return None, None


def command_text(args):
    if isinstance(args.get("argv"), list):
        return " ".join(str(a) for a in args["argv"])
    return str(args.get("_raw") or args.get("cmd") or "")


def task_files():
    return sorted(p.name for p in (ROLE / "tasks").glob("*.yml"))


IMPORT_KEYS = ("ansible.builtin.import_tasks", "import_tasks", "ansible.builtin.include_tasks", "include_tasks")


def imported_by(task_file, seen=None):
    """The role's task files `task_file` imports, directly or through another one (main.yml is the role's entry and
    imports everything, so it is never expanded). qwen_agent.yml imports pi_runtime.yml (the Pi runtime, which
    dev_operator imports on its own): the runtime's install sites are qwen_agent.yml's, the manifest's task_file."""
    seen = set() if seen is None else seen
    if task_file == "main.yml":
        return seen
    for task in walk(yaml.safe_load((ROLE / "tasks" / task_file).read_text(encoding="utf-8"))):
        for key in IMPORT_KEYS:
            f = task.get(key)
            if isinstance(f, str) and f not in seen and (ROLE / "tasks" / f).is_file():
                seen.add(f)
                imported_by(f, seen)
    return seen


def in_file(tool, task_file):
    owners = [tool["task_file"], *tool.get("also_in", [])]
    return task_file in owners or any(task_file in imported_by(f) for f in owners)


class ManifestShape(unittest.TestCase):
    def test_top_level(self):
        self.assertEqual(MANIFEST["schema"], "ailab.dev-worker.tool-manifest/v1")
        self.assertLessEqual(set(MANIFEST), {"schema", "about", "platform", "apt_repos", "tools", "not_installed"})
        self.assertTrue(TOOLS)
        for name, repo in MANIFEST["apt_repos"].items():
            self.assertEqual(set(repo), {"uri", "key_url", "suites", "components"}, name)
            self.assertTrue(repo["uri"].startswith("https://") and repo["key_url"].startswith("https://"), name)

    def test_names(self):
        for name in TOOLS:
            self.assertRegex(name, r"^[a-z0-9][a-z0-9-]*$")

    def test_each_tool(self):
        files = set(task_files())
        for name, t in TOOLS.items():
            with self.subTest(tool=name):
                self.assertLessEqual(set(t), TOOL_KEYS)
                self.assertIn(t["task_file"], files)
                for f in t.get("also_in", []):
                    self.assertIn(f, files)
                self.assertIn(t["install"], INSTALLS)
                self.assertIn(t["match"], MATCHES)
                self.assertIsInstance(t["required"], bool)
                if t["match"] != "any":
                    self.assertIsInstance(t.get("version"), str)
                    self.assertRegex(t["version"], r"^v?[0-9]+([.][0-9]+)*$")
                if t["install"] == "apt":
                    self.assertTrue(t.get("packages") and all(isinstance(p, str) for p in t["packages"]))
                if t["install"] == "npm":
                    self.assertEqual(len(t.get("packages", [])), 1)
                if "apt_repo" in t:
                    self.assertIn(t["apt_repo"], MANIFEST["apt_repos"])
                if t["install"] == "bundled":
                    self.assertIn(t.get("bundled_with"), TOOLS)
                    self.assertEqual(TOOLS[t["bundled_with"]]["task_file"], t["task_file"])
                if t["install"] in ("binary", "tarball", "deb"):
                    self.assertIn("{version}", t.get("url", ""))
                if "url" in t:
                    self.assertTrue(t["url"].startswith("https://"))
                if "sha256" in t:
                    self.assertRegex(t["sha256"], r"^[0-9a-f]{64}$")
                if "checksum_url" in t:
                    self.assertIn(t.get("checksum_algorithm"), ("sha256", "sha512"))
                for toggle in t.get("when", []):
                    self.assertIn(toggle, DEFAULTS, "`when` names a variable the role does not define")
                p = t["probe"]
                self.assertLessEqual(set(p), PROBE_KEYS)
                self.assertEqual(len([k for k in ("command", "exists", "file") if k in p]), 1)
                if "command" in p:
                    self.assertTrue(p["command"] and all(isinstance(a, str) for a in p["command"]))
                self.assertEqual(re.compile(p.get("regex", r"(x)")).groups, 1)

    def test_python_probes_see_installed_modules_only(self):
        """`python3 -c` / `-m` puts the working directory first on sys.path; -I leaves it (and PYTHONPATH and
        the user site) out, so the probe answers for the installed package."""
        for name, t in TOOLS.items():
            cmd = t["probe"].get("command", [])
            if cmd and re.fullmatch(r"python3?(\.[0-9]+)?", cmd[0]) and ("-c" in cmd or "-m" in cmd):
                with self.subTest(tool=name):
                    self.assertEqual(cmd[1], "-I")

    def test_the_parity_checker_accepts_the_manifest(self):
        """The checker's own validation (types of every probe field), on the role's manifest."""
        spec = importlib.util.spec_from_file_location("tools_parity", PARITY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(list(mod.load_manifest(str(MANIFEST_PATH))), list(TOOLS))

    def test_no_apt_package_twice(self):
        pkgs = [p for t in TOOLS.values() if t["install"] == "apt" for p in t["packages"]]
        self.assertEqual(sorted(pkgs), sorted(set(pkgs)))

    def test_not_installed_is_not_a_tool(self):
        self.assertFalse(set(MANIFEST.get("not_installed", {})) & set(TOOLS))


class DefaultsReadTheManifest(unittest.TestCase):
    def test_each_pin_is_read_from_the_manifest(self):
        for var, tool, field in DERIVED:
            with self.subTest(var=var):
                ref = r"dev_worker_tools(\.%s|\['%s'\])" % (re.escape(tool), re.escape(tool))
                want = r"\{\{ %s\.%s \}\}" % (ref, re.escape(field))
                self.assertRegex(DEFAULTS[var], "^" + want + "$")

    def test_the_lists_and_the_manifest_lookup(self):
        self.assertEqual(DEFAULTS["dev_worker_tool_manifest"],
                         "{{ lookup('ansible.builtin.file', 'tool-manifest.json') | from_json }}")
        self.assertEqual(DEFAULTS["dev_worker_tools"], "{{ dev_worker_tool_manifest.tools }}")
        for var, task_file in APT_LISTS.items():
            self.assertIn("selectattr('value.task_file', 'eq', '%s')" % task_file, DEFAULTS[var])
            self.assertTrue(apt_list(task_file), var)

    def test_every_pinned_tool_has_a_role_variable(self):
        derived = {(tool, field) for _, tool, field in DERIVED}
        for name, t in TOOLS.items():
            with self.subTest(tool=name):
                if t["match"] != "any" and t["install"] != "bundled":
                    self.assertIn((name, "version"), derived, "a pin the role does not read")
                if "sha256" in t:
                    self.assertIn((name, "sha256"), derived, "a checksum the role does not read")

    def test_no_pin_repeated_outside_the_manifest(self):
        # Dotted versions and checksums; a bare major ("20") or a word ("stable") is too short to search for.
        pins = {v for t in TOOLS.values() for v in (t.get("version"), t.get("sha256"))
                if isinstance(v, str) and ("." in v or len(v) == 64)}
        strings = []

        def collect(node, where):
            if isinstance(node, dict):
                for k, v in node.items():
                    collect(v, where + "." + str(k))
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    collect(v, "%s[%d]" % (where, i))
            elif isinstance(node, str):
                strings.append((where, node))
        collect(DEFAULTS, "defaults")
        for f in task_files():
            collect(yaml.safe_load((ROLE / "tasks" / f).read_text(encoding="utf-8")), f)
        for pin in pins:
            pat = re.compile(r"(?<![0-9A-Za-z.])v?%s(?![0-9])" % re.escape(pin.lstrip("v")))
            for where, s in strings:
                self.assertFalse(pat.search(s), "%s repeats the manifest's %s" % (where, pin))


class Coverage(unittest.TestCase):
    """Every install site of the role's task files is a manifest entry, and every entry has one."""

    @classmethod
    def setUpClass(cls):
        cls.sites = {}      # tool -> [description]
        cls.unmatched = []  # install sites no manifest entry accounts for
        cls.problems = []   # matched, but a URL/checksum/version differs from the manifest
        repos_by_uri = {}
        for rname, repo in MANIFEST["apt_repos"].items():
            users = [t for t in TOOLS.values() if t.get("apt_repo") == rname]
            version = next((t["version"] for t in users if t.get("version")), "")
            repos_by_uri[repo["uri"].replace("{version}", version)] = rname
            repos_by_uri[repo["key_url"].replace("{version}", version)] = rname
        cls.repo_files = {}
        for f in task_files():
            for task in walk(yaml.safe_load((ROLE / "tasks" / f).read_text(encoding="utf-8"))):
                mod, args = module(task)
                if mod is None:
                    continue
                cls.inspect(f, task.get("name", "?"), mod, args, repos_by_uri)

    @classmethod
    def hit(cls, tool, f, name):
        cls.sites.setdefault(tool, []).append("%s: %s" % (f, name))

    @classmethod
    def tool_for(cls, f, pred):
        return [n for n, t in TOOLS.items() if in_file(t, f) and pred(t)]

    @classmethod
    def inspect(cls, f, name, mod, args, repos_by_uri):
        where = "%s: %s" % (f, name)
        if mod in ("apt", "package") and args.get("state", "present") == "present" and ("name" in args or "deb" in args):
            if "deb" in args:
                deb = os.path.basename(resolve(args["deb"]))
                hits = cls.tool_for(f, lambda t: t["install"] == "deb" and os.path.basename(fmt(t["url"], t)) == deb)
                (cls.hit(hits[0], f, name) if hits else cls.unmatched.append(where + " (deb %s)" % deb))
                return
            names = args["name"]
            if isinstance(names, str):
                names = resolve(names)
                names = json.loads(names) if names.startswith("[") else [names]
            for p in names:
                p = p.split("=", 1)[0]
                hits = cls.tool_for(f, lambda t: t["install"] == "apt" and p in t["packages"])
                (cls.hit(hits[0], f, name) if hits else cls.unmatched.append("%s (apt package %s)" % (where, p)))
        elif mod in ("get_url", "unarchive"):
            url = resolve(str(args.get("url") or args.get("src") or ""))
            if not url.startswith("http"):
                return  # a local file (the bao and Node tarballs fetched by get_url before it)
            if str(args.get("dest", "")).startswith("/etc/apt/keyrings/"):
                if url not in repos_by_uri:
                    cls.unmatched.append("%s (apt key %s)" % (where, url))
                return
            hits = cls.tool_for(f, lambda t: "url" in t and fmt(t["url"], t) == url)
            if not hits:
                cls.unmatched.append("%s (download %s)" % (where, url))
                return
            t = TOOLS[hits[0]]
            cls.hit(hits[0], f, name)
            checksum = resolve(str(args.get("checksum", "")))
            if "sha256" in t and checksum != "sha256:" + t["sha256"]:
                cls.problems.append("%s: checksum is not the manifest's sha256" % where)
            if "checksum_url" in t and checksum != "%s:%s" % (t["checksum_algorithm"], fmt(t["checksum_url"], t)):
                cls.problems.append("%s: checksum is not the manifest's %s" % (where, t["checksum_url"]))
        elif mod == "deb822_repository":
            uri = resolve(str(args.get("uris")))
            if uri not in repos_by_uri:
                cls.unmatched.append("%s (apt repository %s)" % (where, uri))
            else:
                cls.repo_files.setdefault(repos_by_uri[uri], set()).add(f)
        elif mod in ("command", "shell"):
            text = resolve(command_text(args))
            if "npm" in text and re.search(r"\binstall\b", text):
                for pkg, ver in re.findall(r"(@[a-z0-9-]+/[a-z0-9.-]+)@([A-Za-z0-9.-]+)", text):
                    hits = cls.tool_for(f, lambda t: t["install"] in ("npm", "runtime") and t.get("packages", [None])[0] == pkg)
                    if not hits:
                        cls.unmatched.append("%s (npm %s)" % (where, pkg))
                        continue
                    cls.hit(hits[0], f, name)
                    if ver != "latest" and ver != TOOLS[hits[0]]["version"]:
                        cls.problems.append("%s: installs %s@%s, the manifest says %s" % (where, pkg, ver, TOOLS[hits[0]]["version"]))
            elif "sh.rustup.rs" in text:
                hits = cls.tool_for(f, lambda t: t.get("url") == "https://sh.rustup.rs")
                (cls.hit(hits[0], f, name) if hits else cls.unmatched.append(where + " (rustup)"))
                m = re.search(r"--default-toolchain (\S+)", text)
                if hits and (not m or m.group(1) != TOOLS[hits[0]]["version"]):
                    cls.problems.append("%s: rustup's toolchain is not the manifest's" % where)
            elif "install_plugins" in text:
                # TPM installs what tmux.conf.j2 lists: each `@plugin` there is an entry (tpm itself is the git
                # clone), and each entry installed by TPM is listed there.
                conf = (ROLE / "templates" / "tmux.conf.j2").read_text(encoding="utf-8")
                listed = set(re.findall(r"^set -g @plugin '([^']+)'", conf, re.M))
                by_repo = {t["url"].replace("https://github.com/", ""): n for n, t in TOOLS.items()
                           if t["install"] in ("tpm", "git") and in_file(t, f)}
                for repo in sorted(listed):
                    if repo not in by_repo:
                        cls.unmatched.append("%s (TPM plugin %s in tmux.conf.j2)" % (where, repo))
                    elif TOOLS[by_repo[repo]]["install"] == "tpm":
                        cls.hit(by_repo[repo], f, name)
                for repo, n in by_repo.items():
                    if TOOLS[n]["install"] == "tpm" and repo not in listed:
                        cls.problems.append("tmux.conf.j2 does not list the manifest's %s" % n)
            elif re.search(r"\b(pip3?|pipx|cargo|go|gem|snap|npx)\s+install\b|(curl|wget)\b[^|\n]*\|\s*(ba)?sh\b", text):
                cls.unmatched.append("%s (an install command this test does not know)" % where)
        elif mod == "git":
            repo = str(args.get("repo"))
            hits = cls.tool_for(f, lambda t: t["install"] == "git" and t.get("url") == repo)
            if not hits:
                cls.unmatched.append("%s (git %s)" % (where, repo))
                return
            cls.hit(hits[0], f, name)
            if resolve(str(args.get("version"))) != TOOLS[hits[0]]["version"]:
                cls.problems.append("%s: clones another version than the manifest's" % where)
        elif mod == "import_role":
            role = args.get("name")
            hits = cls.tool_for(f, lambda t: t.get("via_role") == role)
            for n in hits:
                cls.hit(n, f, name)
            if not hits:
                cls.unmatched.append("%s (role %s: list what it installs, with via_role)" % (where, role))
        elif mod in ("pip", "npm", "pipx", "snap", "dnf", "yum", "apk", "homebrew", "cargo", "gem", "flatpak"):
            cls.unmatched.append("%s (module %s: extend the manifest and this test)" % (where, mod))

    def test_every_install_site_is_in_the_manifest(self):
        self.assertEqual(self.unmatched, [])

    def test_every_manifest_entry_has_its_install_site(self):
        for name, t in TOOLS.items():
            if t["install"] == "bundled":
                self.assertIn(t["bundled_with"], self.sites, name)
            else:
                self.assertIn(name, self.sites, "%s: no task in %s installs it" % (name, t["task_file"]))

    def test_urls_checksums_and_versions_are_the_manifests(self):
        self.assertEqual(self.problems, [])

    def test_each_apt_repo_is_added_where_its_tools_are_installed(self):
        for name, t in TOOLS.items():
            if "apt_repo" in t:
                self.assertIn(t["task_file"], self.repo_files.get(t["apt_repo"], set()), name)

    def test_the_rust_probe_env_is_the_roles(self):
        """rustc and cargo in /opt/rust/cargo/bin are rustup proxies: they need RUSTUP_HOME, which the role sets
        for the install and for users (profile.d). The probes' fixed env must be those same values."""
        tasks = list(walk(yaml.safe_load((ROLE / "tasks" / "toolchains.yml").read_text(encoding="utf-8"))))
        install = [t for t in tasks if "sh.rustup.rs" in command_text(module(t)[1] or {})]
        self.assertEqual(len(install), 1)
        hook = [module(t)[1]["content"] for t in tasks
                if module(t)[0] == "copy" and module(t)[1].get("dest") == "/etc/profile.d/02-rust-path.sh"]
        self.assertEqual(len(hook), 1)
        exported = dict(re.findall(r"^export ([A-Z_]+)=(\S+)$", hook[0], re.M))
        for name in ("rust", "cargo"):
            with self.subTest(tool=name):
                env = TOOLS[name]["probe"]["env"]
                self.assertEqual(env, {k: install[0]["environment"][k] for k in ("RUSTUP_HOME", "CARGO_HOME")})
                self.assertEqual(env, {k: exported[k] for k in ("RUSTUP_HOME", "CARGO_HOME")})
                self.assertEqual(TOOLS[name]["probe"]["search_paths"], [env["CARGO_HOME"] + "/bin"])

    def test_the_pi_probe_runs_pi_on_its_private_node(self):
        """The pi probe runs <qwen root>/current/bin/pi --version, the very command the role runs on every
        converge (pi_runtime.yml, "The staged Pi runs", which qwen_agent.yml, the manifest's task_file, imports).
        bin/pi is files/qwen-pi-bin, which execs the release's own node/bin/node by a path relative to itself, never
        `env node`: no PATH decides which Node runs Pi (it needs >= 22.19; the system Node is 20)."""
        for name in ("pi", "qwen-node"):
            self.assertEqual(TOOLS[name]["task_file"], "qwen_agent.yml", name)
        self.assertIn("pi_runtime.yml", imported_by("qwen_agent.yml"))
        tasks = list(walk(yaml.safe_load((ROLE / "tasks" / "pi_runtime.yml").read_text(encoding="utf-8"))))
        copies = [module(t)[1] for t in tasks if module(t)[0] == "copy" and str(module(t)[1].get("dest", "")).endswith("/bin/pi")]
        self.assertEqual([(c["src"], c["dest"]) for c in copies], [("qwen-pi-bin", "{{ stage }}/bin/pi")])
        runs = [module(t)[1].get("argv") for t in tasks if module(t)[0] == "command"]
        self.assertIn(["{{ stage }}/bin/pi", "--version"], runs)
        current = [module(t)[1] for t in tasks if module(t)[0] == "file" and module(t)[1].get("state") == "link"]
        self.assertIn("{{ dev_worker_qwen_pi_root }}/current", [c.get("dest") for c in current])
        wrapper = (ROLE / "files" / "qwen-pi-bin").read_text(encoding="utf-8")
        self.assertTrue(wrapper.startswith("#!/bin/sh\n"))
        self.assertRegex(wrapper, r'(?m)^exec "\$d/node/bin/node" "\$d/node_modules/@earendil-works/pi-coding-agent/')
        self.assertNotRegex(wrapper, r"env\s+node|\bnode\s+\"\$d/|^\s*node\b")
        root = DEFAULTS["dev_worker_qwen_pi_root"]
        self.assertEqual(TOOLS["pi"]["probe"], {"command": ["pi", "--version"], "search_paths": [root + "/current/bin"],
                                                "path_only": True})
        self.assertEqual(TOOLS["qwen-node"]["probe"]["search_paths"], [root + "/current/node/bin"])

    def test_nothing_outside_the_role_reads_the_manifest_derived_variables(self):
        """defaults/main.yml reads them through a lookup of `tool-manifest.json`, which resolves only where the
        role's files/ is on the search path: the role's own tasks and the roles they import (openbao_agent gets
        the bao pins handed over as task vars). A play's pre_tasks, another role or a hostvars[...] read would
        get a file-not-found, so none may read them; read files/tool-manifest.json directly instead. DEFINING
        one (an override in host_vars or group_vars, which the role promises) is fine: it replaces the lookup."""
        self.assertEqual(outside_readers(REPO), [])

    def test_the_reader_scan_tells_an_override_from_a_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "ansible/host_vars/dev-worker-9.yml": 'dev_worker_yq_version: "4.45.0"\n'
                                                      "dev_worker_openbao_version: '2.5.6'\n",
                "ansible/group_vars/dev_workers.yml": "dev_worker_base_packages:\n  - jq\n",
                "ansible/host_vars/dev-worker-8.yml": 'other_pin: "{{ dev_worker_codex_version }}"\n',
                "ansible/site.yml": "- hosts: all\n  pre_tasks:\n    - debug: {msg: x}\n      when: dev_worker_tools | length > 0\n",
                "ansible/host_vars/dev-worker-7.yml": 'dev_worker_helm_version: "{{ dev_worker_tools.helm.version }}"\n',
                "ansible/roles/dev_worker/tasks/x.yml": 'name: "{{ dev_worker_yq_version }}"\n',
            }
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text, encoding="utf-8")
            self.assertEqual(outside_readers(root), [
                "ansible/host_vars/dev-worker-7.yml:1",  # an override that itself reads the lookup
                "ansible/host_vars/dev-worker-8.yml:1",
                "ansible/site.yml:4",
            ])

    def test_the_openbao_agent_role_downloads_the_manifests_bao(self):
        bao = TOOLS["bao"]
        tasks = yaml.safe_load((ROLE.parent / "openbao_agent" / "tasks" / "main.yml").read_text(encoding="utf-8"))
        urls = [module(t)[1].get("url") for t in walk(tasks) if module(t)[0] == "get_url"]
        self.assertIn(bao["url"].replace("{version}", "{{ openbao_agent_version }}"), urls)
        imp = [t for f in task_files() for t in walk(yaml.safe_load((ROLE / "tasks" / f).read_text("utf-8")))
               if module(t)[0] == "import_role" and module(t)[1].get("name") == "openbao_agent"]
        self.assertEqual(len(imp), 1)
        self.assertEqual(imp[0]["vars"]["openbao_agent_version"], "{{ dev_worker_openbao_version }}")
        self.assertEqual(imp[0]["vars"]["openbao_agent_sha256"], "{{ dev_worker_openbao_sha256 }}")


class TogglesAndRequired(unittest.TestCase):
    def test_when_covers_the_task_files_gate_in_main_yml(self):
        main = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text(encoding="utf-8"))
        gates = {}
        for t in main:
            f = t.get("ansible.builtin.import_tasks")
            when = t.get("when")
            if f and when:
                m = re.fullmatch(r"(dev_worker_[a-z0-9_]+) \| bool", str(when))
                self.assertTrue(m, "main.yml gates %s on %r; teach this test that form" % (f, when))
                gates[f] = m.group(1)
        for name, t in TOOLS.items():
            if t["task_file"] in gates:
                self.assertIn(gates[t["task_file"]], t.get("when", []), name)

    def test_required_is_what_the_fleet_installs(self):
        values = dict(DEFAULTS, **FLEET)
        for name, t in TOOLS.items():
            on = all(str(values[x]).lower() in ("true", "1", "yes") for x in t.get("when", []))
            self.assertEqual(t["required"], on, "%s: required must be %s (role defaults + group_vars)" % (name, on))


# ---- tools-parity.py on a fake machine ----------------------------------------------------------------------------
# Realistic version output per manifest tool ({v} = a version that satisfies the manifest); every tool with a
# command probe needs one, so a new tool's version line is written down here once.
SAMPLES = {
    "build-essential": "gcc (Ubuntu 13.3.0-6ubuntu2~24.04) 13.3.0\nCopyright (C) 2023 Free Software Foundation, Inc.",
    "curl": "curl 8.5.0 (x86_64-pc-linux-gnu) libcurl/8.5.0 OpenSSL/3.0.13 zlib/1.3",
    "wget": "GNU Wget 1.21.4 built on linux-gnu.",
    "git": "git version 2.43.0",
    "jq": "jq-1.7.1",
    "ripgrep": "ripgrep 14.1.0\n\nfeatures:+pcre2",
    "fzf": "0.44.1 (debian)",
    "bat": "bat 0.24.0",
    "tmux": "tmux 3.4",
    "htop": "htop 3.3.0",
    "ncdu": "ncdu 1.19",
    "unzip": "UnZip 6.00 of 20 April 2009, by Debian. Original by Info-ZIP.",
    "gnupg": "gpg (GnuPG) 2.4.4\nlibgcrypt 1.10.3",
    "ufw": "ufw 0.36.2\nCopyright 2008-2023 Canonical Ltd.",
    "acl": "getfacl 2.3.2",
    "postgresql-client": "psql (PostgreSQL) 16.11 (Ubuntu 16.11-0ubuntu0.24.04.1)",
    "qemu-guest-agent": "QEMU Guest Agent 8.2.2 (Debian 1:8.2.2+ds-0ubuntu1.10)",
    "poppler-utils": "!pdftotext version 24.02.0\nCopyright 2005-2024 The Poppler Developers - http://poppler.freedesktop.org",
    "pandoc": "pandoc 3.1.3\nFeatures: +server +lua",
    "yq": "yq (https://github.com/mikefarah/yq/) version v{v}",
    "docker": "Docker version 29.1.3, build f52814d",
    "containerd": "containerd containerd.io v2.2.1 05044ec0a9a75232cad458027ca83437aae3f4da",
    "docker-buildx": "github.com/docker/buildx v0.30.1 9e66234aa13328a5e75b75aa5574e1ca6d6d9c01",
    "docker-compose": "Docker Compose version v5.0.1",
    "oxker": "oxker {v}",
    "nodejs": "v{v}",
    "npm": "10.8.2",
    "claude-code": "{v} (Claude Code)",
    "codex": "codex-cli {v}",
    "pi": "{v}",
    "qwen-node": "v{v}",
    "bubblewrap": "bubblewrap 0.9.0",
    "python3": "Python 3.12.3",
    "python3-venv": "24.0",
    "python3-pip": "pip 24.0 from /usr/lib/python3/dist-packages/pip (python 3.12)",
    "pipx": "1.4.3",
    "golang": "go version go1.22.2 linux/amd64",
    "rust": "rustc 1.92.0 (ded5c06cf 2025-12-08)",
    "cargo": "cargo 1.92.0 (344c4567c 2025-10-21)",
    "kubectl": "Client Version: v{v}\nKustomize Version: v5.7.1",
    "helm": "v{v}+g9c1a2b3",
    "k9s": "Version              v{v}\nCommit               4c2a6a1\nDate                 2025-11-01T00:00:00Z",
    "gh": "gh version 2.83.1 (2025-11-13)\nhttps://github.com/cli/cli/releases/tag/v2.83.1",
    "gh-dash": "gh-dash version {v}",
    "ttyd": "ttyd version {v}-40e79c7",
    "caddy": "v{v} h1:2XSkJW0oVzTN9LXHg5p3XtwLEubMOFWOWHvWnRnaZqM=",
    "python3-jwt": "2.7.0",
    "python3-cryptography": "41.0.7",
    "bao": "OpenBao v{v} (a1b2c3d4e5), built 2026-01-01T00:00:00Z",
    "herdr": "herdr {v}",
    "restic": "restic 0.16.4 compiled with go1.22.2 on linux/amd64",
    "cloudflared": "cloudflared version 2025.11.1 (built 2025-11-07-1200 UTC)",
}


def satisfying(tool):
    v = (tool.get("version") or "1.2.3").lstrip("v")
    return {"minor": v + ".7", "major": v + ".19.6"}.get(tool["match"], v)


def just_below(version):
    """The version right under `version` (0.177.4 -> 0.177.3, 2.0.0 -> 1.99.99)."""
    parts = [int(x) for x in version.lstrip("v").split(".")]
    for i in reversed(range(len(parts))):
        if parts[i]:
            parts[i] -= 1
            parts[i + 1:] = [99] * (len(parts) - i - 1)
            return ".".join(str(x) for x in parts)
    raise ValueError("nothing is below " + version)


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


class FakeMachine:
    """A temp dir standing in for a machine: bin/ (the only PATH entry), home/, and root/ for absolute paths."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.bin = self.tmp / "bin"
        self.home = self.tmp / "home"
        self.root = self.tmp / "root"
        for d in (self.bin, self.home, self.root):
            d.mkdir(parents=True, exist_ok=True)
        self.stubs = {}  # path -> {argstring: (output, stderr?, rc)}
        self.needs = {}  # path -> {NAME: value} the stub needs, as a rustup proxy needs RUSTUP_HOME
        self.scripts = {}  # path -> a whole script, for a stub that does more than print

    def place(self, path):
        """Where an absolute or ~ path of the manifest lives on this fake machine."""
        if path.startswith("~/"):
            return self.home / path[2:]
        return self.root / path.lstrip("/")

    def manifest_for(self, tools):
        """The tools with every absolute probe path moved under root/ (so nothing outside the temp dir is read)."""
        out = json.loads(json.dumps(tools))
        for t in out.values():
            p = t["probe"]
            if "file" in p and p["file"].startswith("/"):
                p["file"] = str(self.place(p["file"]))
            if "search_paths" in p:
                p["search_paths"] = [str(self.place(d)) if d.startswith("/") else d for d in p["search_paths"]]
        return out

    def stub(self, directory, exe, args, output, rc=0, needs=None):
        path = Path(directory) / exe
        to_err = output.startswith("!")
        self.stubs.setdefault(path, {})[" ".join(args)] = (output.lstrip("!"), to_err, rc)
        if needs:
            self.needs[path] = needs

    def script(self, directory, exe, text):
        self.scripts[Path(directory) / exe] = text

    def write(self):
        for path, cases in self.stubs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = ["#!/bin/sh", 'export -p >"$HOME/env-seen.txt"']
            for name, value in self.needs.get(path, {}).items():
                lines.append('[ "${%s-}" = %s ] || { echo "error: %s is not %s" >&2; exit 1; }'
                             % (name, sh_quote(value), name, value))
            lines.append('case "$*" in')
            for argstr, (output, to_err, rc) in cases.items():
                redirect = " >&2" if to_err else ""
                lines.append("%s) printf '%%s\\n' %s%s; exit %d ;;" % (sh_quote(argstr), sh_quote(output), redirect, rc))
            lines += ["*) exit 64 ;;", "esac", ""]
            path.write_text("\n".join(lines), encoding="utf-8")
            path.chmod(0o755)
        for path, text in self.scripts.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            path.chmod(0o755)

    def run(self, manifest, *args, env_extra=None, cwd=None):
        mpath = self.tmp / "manifest.json"
        mpath.write_text(json.dumps({"schema": MANIFEST["schema"], "tools": manifest}), encoding="utf-8")
        env = {"PATH": str(self.bin), "HOME": str(self.home)}
        env.update(env_extra or {})
        r = subprocess.run([sys.executable, str(PARITY), *args, "--manifest", str(mpath)], env=env, cwd=cwd,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120, check=False)
        return r.returncode, r.stdout, r.stderr


def lines_by_tool(stdout):
    return {ln.split()[0]: ln for ln in stdout.splitlines() if ln and not ln.startswith("tools-parity:")}


def tool(match="exact", version="1.2.3", required=True, **probe):
    t = {"task_file": "packages.yml", "install": "binary", "match": match, "required": required,
         "probe": probe or {"command": ["thing", "--version"]}}
    if match != "any":
        t["version"] = version
    return t


@unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "stub commands need a POSIX shell")
class ParityOnAFakeMachine(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.m = FakeMachine(self.tmpdir.name)
        self.tools = {
            "exact-ok": tool("exact", "v1.2.3", command=["exacttool", "--version"]),
            "floor-ok": tool("floor", "2.0.0", command=["floortool", "--version"]),
            "minor-ok": tool("minor", "1.34", command=["minortool", "version", "--client"]),
            "major-ok": tool("major", "20", command=["majortool", "--version"]),
            "any-ok": tool("any", command=["anytool", "--version"]),
            "regex-ok": tool("floor", "0.177.4", command=["rxtool", "--version"], regex="rxtool-cli ([0-9]+[.][0-9]+[.][0-9]+)"),
            "names-ok": tool("any", command=["batcat", "--version"], names=["batcat", "bat"]),
            "search-ok": tool("exact", "1.8.0", command=["pi", "--version"], search_paths=["~/opt/bin"], path_only=True),
            "file-ok": tool("exact", "v3.1.0", file="~/plugins/tpm/tpm"),
            "exists-ok": tool("any", exists="growpart"),
            "module-ok": tool("any", command=["py", "-c", "import jwt; print(jwt.__version__)"], missing_on_error=True),
            "optional-absent": tool("exact", "0.8.2", required=False, command=["herdr", "--version"]),
        }
        m = self.m
        m.stub(m.bin, "exacttool", ["--version"], "exacttool version v1.2.3")
        m.stub(m.bin, "floortool", ["--version"], "2.5.1 (floortool)")
        m.stub(m.bin, "minortool", ["version", "--client"], "Client Version: v1.34.13\nKustomize Version: v5.7.1")
        m.stub(m.bin, "majortool", ["--version"], "v20.19.6")
        m.stub(m.bin, "anytool", ["--version"], "!anytool 0.1 (on stderr)")
        m.stub(m.bin, "rxtool", ["--version"], "an update is available: 9.9.9\nrxtool-cli 0.180.0")
        m.stub(m.bin, "bat", ["--version"], "bat 0.24.0")
        m.stub(m.home / "opt" / "bin", "pi", ["--version"], "1.8.0")
        (m.home / "plugins" / "tpm").mkdir(parents=True)
        (m.home / "plugins" / "tpm" / "tpm").write_text("", encoding="utf-8")
        m.stub(m.bin, "growpart", [], "")
        m.stub(m.bin, "py", ["-c", "import jwt; print(jwt.__version__)"], "2.7.0")

    def tearDown(self):
        self.tmpdir.cleanup()

    def check(self, *extra, tools=None, env_extra=None, cwd=None):
        self.m.write()
        return self.m.run(tools or self.tools, "--check", *extra, env_extra=env_extra, cwd=cwd)

    def test_all_ok(self):
        rc, out, err = self.check()
        self.assertEqual(rc, 0, out + err)
        lines = lines_by_tool(out)
        self.assertEqual(list(lines), list(self.tools))
        for name, ln in lines.items():
            self.assertRegex(ln, r"\sok(\s|$)", name)
        self.assertRegex(lines["regex-ok"], r"present\s+0\.180\.0\s+>= 0\.177\.4\s+ok")
        self.assertRegex(lines["minor-ok"], r"1\.34\.13\s+1\.34\.x\s+ok")
        self.assertRegex(lines["major-ok"], r"20\.19\.6\s+20\.x\s+ok")
        self.assertRegex(lines["file-ok"], r"present\s+-\s+== v3\.1\.0\s+ok\s+\(version not probed\)")
        self.assertRegex(lines["optional-absent"], r"absent\s+-\s+== 0\.8\.2\s+ok\s+\(optional\)")
        self.assertIn("tools-parity: 12 tools checked, 0 failed", out)

    def expect_fail(self, name, *extra, pattern=r"\sfail(\s|$)"):
        rc, out, err = self.check(*extra)
        self.assertEqual(rc, 1, out + err)
        self.assertRegex(lines_by_tool(out)[name], pattern)
        others = [n for n, ln in lines_by_tool(out).items() if n != name and re.search(r"\sfail(\s|$)", ln)]
        self.assertEqual(others, [])

    def test_exact_mismatch_fails(self):
        self.m.stub(self.m.bin, "exacttool", ["--version"], "exacttool version v1.2.4")
        self.expect_fail("exact-ok", pattern=r"present\s+1\.2\.4\s+== v1\.2\.3\s+fail")

    def test_below_the_floor_fails(self):
        self.m.stub(self.m.bin, "floortool", ["--version"], "1.9.9")
        self.expect_fail("floor-ok")

    def test_another_minor_fails(self):
        self.m.stub(self.m.bin, "minortool", ["version", "--client"], "Client Version: v1.33.2")
        self.expect_fail("minor-ok")

    def test_another_major_fails(self):
        self.m.stub(self.m.bin, "majortool", ["--version"], "v22.23.5")
        self.expect_fail("major-ok")

    def test_a_required_tool_absent_fails(self):
        self.m.stubs.pop(self.m.bin / "anytool")
        self.expect_fail("any-ok", pattern=r"absent\s+-\s+any\s+fail\s+\(required\)")

    def test_an_optional_tool_at_the_wrong_version_fails(self):
        self.m.stub(self.m.bin, "herdr", ["--version"], "herdr 0.8.1")
        self.expect_fail("optional-absent")

    def test_require_makes_an_optional_tool_required(self):
        self.expect_fail("optional-absent", "--require", "optional-absent", pattern=r"absent.*fail\s+\(required\)")

    def test_a_broken_version_command_fails(self):
        self.m.stub(self.m.bin, "exacttool", ["--version"], "Error: native binary not installed.", rc=1)
        self.expect_fail("exact-ok", pattern=r"present\s+-\s+.*fail\s+\(version command exited 1\)")

    def test_output_without_a_version_fails(self):
        self.m.stub(self.m.bin, "anytool", ["--version"], "usage: anytool [options]")
        self.expect_fail("any-ok", pattern=r"fail\s+\(no version in its output\)")

    def test_a_missing_module_is_absent(self):
        self.m.stub(self.m.bin, "py", ["-c", "import jwt; print(jwt.__version__)"], "!ModuleNotFoundError: No module named 'jwt'", rc=1)
        self.expect_fail("module-ok", pattern=r"absent\s+-\s+any\s+fail\s+\(required\)")

    def test_path_only_ignores_path(self):
        self.m.stubs.pop(self.m.home / "opt" / "bin" / "pi")
        self.m.stub(self.m.bin, "pi", ["--version"], "1.8.0")  # on PATH, not where the recipe keeps it
        self.expect_fail("search-ok", pattern=r"absent.*fail")

    def test_an_absent_file_fails(self):
        os.remove(self.m.home / "plugins" / "tpm" / "tpm")
        self.expect_fail("file-ok", pattern=r"absent.*fail")

    def test_skip_leaves_a_tool_out(self):
        self.m.stub(self.m.bin, "exacttool", ["--version"], "exacttool version v9.9.9")
        rc, out, err = self.check("--skip", "exact-ok")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("exact-ok", lines_by_tool(out))
        self.assertIn("tools-parity: 11 tools checked, 0 failed", out)

    def test_unknown_names_and_bad_manifests_exit_2(self):
        self.assertEqual(self.check("--skip", "no-such-tool")[0], 2)
        self.assertEqual(self.check("--require", "no-such-tool")[0], 2)
        cmd = {"command": ["thing", "--version"]}
        for what, broken in (
                ("match unknown", dict(tool(), match="weird")),
                ("two probe kinds", dict(tool(), probe={"command": ["a"], "file": "/b"})),
                ("regex without a group", dict(tool(), probe=dict(cmd, regex="no group"))),
                ("regex null", dict(tool(), probe=dict(cmd, regex=None))),
                ("regex does not compile", dict(tool(), probe=dict(cmd, regex="(["))),
                ("no version for exact", {k: v for k, v in tool().items() if k != "version"}),
                ("version not a version", dict(tool(), version="latest")),
                ("version a number", dict(tool("any"), version=1.2)),
                ("required a string", dict(tool(), required="false")),
                ("probe missing", {k: v for k, v in tool().items() if k != "probe"}),
                ("probe a list", dict(tool(), probe=["thing"])),
                ("command a string", dict(tool(), probe={"command": "thing --version"})),
                ("command empty", dict(tool(), probe={"command": []})),
                ("file a number", dict(tool(), probe={"file": 123})),
                ("file relative", dict(tool(), probe={"file": "plugins/tpm"})),
                ("exists a path", dict(tool(), probe={"exists": "/usr/bin/growpart"})),
                ("names a string", dict(tool(), probe=dict(cmd, names="bat"))),
                ("search_paths a string", dict(tool(), probe=dict(cmd, search_paths="/opt/bin"))),
                ("path_only a string", dict(tool(), probe=dict(cmd, path_only="yes"))),
                ("missing_on_error a string", dict(tool(), probe=dict(cmd, missing_on_error="true"))),
                ("env sets PATH", dict(tool(), probe=dict(cmd, env={"PATH": "/x"}))),
                ("env value a number", dict(tool(), probe=dict(cmd, env={"RUSTUP_HOME": 1}))),
                ("env a list", dict(tool(), probe=dict(cmd, env=["RUSTUP_HOME=/x"]))),
                ("a misspelt probe field", dict(tool(), probe=dict(cmd, serach_paths=["/opt/bin"]))),
                ("tool not an object", "thing"),
                # A NUL cannot reach exec, a path or an environment: the OS refuses it with a ValueError at run
                # time, after the tools before it were probed.
                ("NUL in a command argument", dict(tool(), probe={"command": ["exacttool", "--version\x00"]})),
                ("NUL in the command", dict(tool(), probe={"command": ["exact\x00tool", "--version"]})),
                ("NUL in an env value", dict(tool(), probe=dict(cmd, env={"RUSTUP_HOME": "/opt/rust\x00/rustup"}))),
                ("NUL in a search path", dict(tool(), probe=dict(cmd, search_paths=["/opt/\x00bin"]))),
                ("NUL in a name", dict(tool(), probe=dict(cmd, names=["bat\x00"]))),
                ("NUL in a file", dict(tool(), probe={"file": "/opt/x\x00"})),
                ("NUL in exists", dict(tool(), probe={"exists": "grow\x00part"}))):
            with self.subTest(broken=what):
                seen = self.m.home / "env-seen.txt"
                if seen.exists():
                    seen.unlink()
                # A valid, installed tool first: the whole manifest is checked before the first probe runs.
                rc, out, err = self.check(tools={"exact-ok": self.tools["exact-ok"], "x": broken})
                self.assertEqual(rc, 2, out + err)
                self.assertNotIn("Traceback", err)
                self.assertRegex(err, r"^tools-parity: tool x: ")
                self.assertEqual(out, "", "nothing is probed before the whole manifest is valid")
                self.assertFalse(seen.exists(), "the valid tool's probe ran before the manifest was refused")
        r = subprocess.run([sys.executable, str(PARITY), "--check", "--manifest", str(self.m.tmp / "absent.json")],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        self.assertEqual(r.returncode, 2)

    def test_the_probe_env_is_the_manifests_never_the_callers(self):
        tools = {"rustc": tool("any", command=["rustc", "--version"], search_paths=["~/rust/bin"],
                               env={"RUSTUP_HOME": "/opt/rust/rustup", "CARGO_HOME": "/opt/rust/cargo"})}
        self.m.stub(self.m.home / "rust" / "bin", "rustc", ["--version"], "rustc 1.92.0 (ded5c06cf 2025-12-08)",
                    needs={"RUSTUP_HOME": "/opt/rust/rustup", "CARGO_HOME": "/opt/rust/cargo"})
        rc, out, err = self.check(tools=tools, env_extra={"RUSTUP_HOME": "/home/someone/.rustup"})
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(lines_by_tool(out)["rustc"], r"present\s+1\.92\.0\s+any\s+ok")
        tools["rustc"]["probe"].pop("env")  # the caller's RUSTUP_HOME is not passed on in its place
        rc, out, _ = self.check(tools=tools, env_extra={"RUSTUP_HOME": "/opt/rust/rustup", "CARGO_HOME": "/opt/rust/cargo"})
        self.assertEqual(rc, 1)
        self.assertRegex(lines_by_tool(out)["rustc"], r"fail\s+\(version command exited 1\)")

    def test_a_tool_finds_its_own_siblings(self):
        """A tool in a private directory that runs a sibling by name (as npm and rustup shims do) finds it: the
        directory the probe found the tool in comes first on its PATH."""
        priv = self.m.home / "private" / "bin"
        self.m.script(priv, "wrapped", "#!/bin/sh\nexec helper \"$@\"\n")
        self.m.stub(priv, "helper", ["--version"], "wrapped 3.4.5")
        tools = {"wrapped": tool("exact", "3.4.5", command=["wrapped", "--version"], search_paths=["~/private/bin"])}
        rc, out, err = self.check(tools=tools)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(lines_by_tool(out)["wrapped"], r"present\s+3\.4\.5\s+== 3\.4\.5\s+ok")

    def test_a_module_in_the_callers_directory_is_not_the_installed_one(self):
        """Probes run from / and the role's Python probes use -I, so a checkout's jwt.py cannot answer for the
        installed package (or run during a read-only check)."""
        os.symlink(os.path.realpath(sys.executable), self.m.bin / "python3")
        caller = self.m.tmp / "checkout"
        caller.mkdir()
        (caller / "shadowmod.py").write_text("V = '6.6.6'\nopen(%r, 'w').write('ran')\n"
                                             % str(self.m.tmp / "shadow-ran"), encoding="utf-8")
        for flags in ([], ["-I"]):
            with self.subTest(flags=flags):
                tools = {"shadow": tool("any", command=["python3"] + flags + ["-c", "import shadowmod; print(shadowmod.V)"],
                                        missing_on_error=True)}
                rc, out, err = self.check(tools=tools, cwd=str(caller), env_extra={"PYTHONPATH": str(caller)})
                self.assertEqual(rc, 1, out + err)
                self.assertRegex(lines_by_tool(out)["shadow"], r"absent\s+-\s+any\s+fail")
                self.assertFalse((self.m.tmp / "shadow-ran").exists())

    def test_list(self):
        self.m.write()
        rc, out, _ = self.m.run(self.tools, "--list")
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), list(self.tools))

    def test_the_callers_environment_is_not_passed_on_or_printed(self):
        canary = "canary-7f3a9c-not-for-probes"
        self.m.stub(self.m.bin, "exacttool", ["--version"], "token=Bearer-sekrit-0042 exacttool version v1.2.3")
        rc, out, err = self.check(env_extra={"ROUTER_KEY": canary, "GITEA_TOKEN": canary})
        self.assertEqual(rc, 0, out + err)
        seen = (self.m.home / "env-seen.txt").read_text(encoding="utf-8")
        self.assertNotIn(canary, seen)
        self.assertNotIn("ROUTER_KEY", seen)
        for leaked in (canary, "Bearer-sekrit-0042", "token="):
            self.assertNotIn(leaked, out + err)
        names = set(re.findall(r"^export ([A-Z_]+)=", seen, re.M)) or set(re.findall(r"([A-Z_]+)=", seen))
        self.assertLessEqual(names - {"PWD", "OLDPWD", "SHLVL", "_"},
                             {"PATH", "HOME", "LANG", "LC_ALL", "TERM", "NO_COLOR", "DISABLE_AUTOUPDATER"})


@unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "stub commands need a POSIX shell")
class ParityWithTheRealManifest(unittest.TestCase):
    """The role's own manifest on a fake machine that has every tool at a satisfying version."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.m = FakeMachine(self.tmpdir.name)
        self.tools = self.m.manifest_for(TOOLS)
        for name, t in self.tools.items():
            p = t["probe"]
            if "command" in p:
                self.assertIn(name, SAMPLES, "add a sample version line for %s to SAMPLES" % name)
                where = p["search_paths"][0] if p.get("search_paths") else self.m.bin
                where = self.m.home / where[2:] if str(where).startswith("~/") else where
                exe = (p.get("names") or p["command"][:1])[0]
                # A probe's `env` is what the real tool needs (a rustup proxy without RUSTUP_HOME finds no
                # toolchain and exits 1), so the stub needs it too.
                self.m.stub(where, exe, p["command"][1:], SAMPLES[name].replace("{v}", satisfying(t)),
                            needs=p.get("env"))
            elif "exists" in p:
                self.m.stub(self.m.bin, p["exists"], [], "")
            else:
                f = Path(p["file"]) if p["file"].startswith("/") else self.m.home / p["file"][2:]
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("", encoding="utf-8")
        self.assertEqual(set(SAMPLES) - set(TOOLS), set(), "SAMPLES names tools the manifest no longer has")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_every_tool_passes(self):
        self.m.write()
        rc, out, err = self.m.run(self.tools, "--check")
        self.assertEqual(rc, 0, out + err)
        lines = lines_by_tool(out)
        self.assertEqual(list(lines), list(TOOLS))
        for name, ln in lines.items():
            self.assertRegex(ln, r"^%s\s+present\s.*\sok(\s|$)" % re.escape(name))
        self.assertIn("tools-parity: %d tools checked, 0 failed" % len(TOOLS), out)

    def test_a_kubectl_out_of_skew_fails(self):
        major, minor = (int(x) for x in TOOLS["kubectl"]["version"].split(".")[:2])
        skew = "%d.%d.9" % (major, minor + 1)  # one minor ahead of the pin: out of the role's skew too
        self.m.stub(self.m.bin, "kubectl", ["version", "--client"], "Client Version: v%s\nKustomize Version: v5.6.0" % skew)
        self.m.write()
        rc, out, _ = self.m.run(self.tools, "--check")
        self.assertEqual(rc, 1)
        self.assertRegex(lines_by_tool(out)["kubectl"], r"present\s+%s\s+%s\.x\s+fail"
                         % (re.escape(skew), re.escape(TOOLS["kubectl"]["version"])))

    def test_a_codex_below_the_floor_fails(self):
        floor = TOOLS["codex"]["version"]
        below = just_below(floor)
        codex = TOOLS["codex"]["probe"]
        self.m.stub(self.m.home / codex["search_paths"][0][2:], "codex", ["--version"], "codex-cli " + below)
        self.m.write()
        rc, out, _ = self.m.run(self.tools, "--check")
        self.assertEqual(rc, 1)
        self.assertRegex(lines_by_tool(out)["codex"], r"%s\s+>= %s\s+fail" % (re.escape(below), re.escape(floor)))

    def test_rust_without_its_probe_env_fails(self):
        """The probe env is load-bearing: without it, the rustup proxies (stubbed to need it) fail."""
        tools = json.loads(json.dumps(self.tools))
        for name in ("rust", "cargo"):
            self.assertEqual(tools[name]["probe"]["env"]["RUSTUP_HOME"], "/opt/rust/rustup")
            tools[name]["probe"].pop("env")
        self.m.write()
        rc, out, _ = self.m.run(tools, "--check", env_extra={"RUSTUP_HOME": "/opt/rust/rustup"})
        self.assertEqual(rc, 1)
        for name in ("rust", "cargo"):
            self.assertRegex(lines_by_tool(out)[name], r"present\s+-\s+any\s+fail\s+\(version command exited 1\)")

    def test_list_and_the_default_manifest(self):
        r = subprocess.run([sys.executable, str(PARITY), "--list"], stdout=subprocess.PIPE, text=True, check=False,
                           env={"PATH": str(self.m.bin), "HOME": str(self.m.home)})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.splitlines(), list(TOOLS))


if __name__ == "__main__":
    unittest.main()
