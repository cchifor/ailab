"""The operator VM's guest configuration: ansible/roles/dev_operator, ansible/dev-operator.yml, and its OpenBao identity
in kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml (owner decisions 2026-12-27/28).

dev-operator gets the dev-worker tool set, the dev workers' tmux sessions (`main` and the `sessions` dashboard, owner
2026-12-29), the operator tools and the admin set, and NONE of the fleet features (no shared web-terminal password, no
public dwN tunnel, no dev-worker OpenBao policy). Its Relay connector runs in a Linux account of its own. These tests
hold:

- the operator tool manifest's shape, and talosctl to the running cluster's version;
- which dev_worker task files the role imports, and that every dev_worker task file is classified (a new one fails
  here until someone decides whether the operator VM gets it); `pi` on PATH (owner, 2026-12-31) comes with the Pi
  runtime alone, never the local-model agent;
- the playbook targets only `operators`, applies neither dev_worker nor pr_reviewer, and reads only this host's AppRole
  pair from the SOPS file, never the whole file;
- the one other play for this VM is relay-connectors.yml's: it makes the connector's account, with no other group, no
  password and no login shell, checks as that account that it has no entry to c4's places and that none of its processes
  has another group, and runs the connector there (scripts/tests/test_relay_connector_hosts.py holds the pin, as for
  every host);
- dev-operator is in no dev-worker group, and group_vars/operators.yml switches the fleet features off and puts codex
  on the LLM router with the VM's own key, the file the bao agent renders (owner, 2026-12-29);
- the dev-operator policy is exactly one read, on the operator's own document (nothing under af/estate/: a grant is
  per path, and af/estate/proxmox also holds root_password), its AppRole is the reviewers' shape, it is not a slot
  anywhere in the Job, and the document's fields are exactly what the bao agent renders;
- every task that handles a value, the agent's token or a rendered file's content is no_log, and the scripts that
  read values print codes only;
- the bao agent's destinations are literal in its template, all in the fixed root-owned /var/lib/ailab-admin, and
  tasks/openbao.yml checks that directory and its parents before anything else;
- the tofu modules that get the rendered credentials declare both variables, and no relay-agent module is among them.

The Job's script itself runs under its own image in scripts/tests/test-devworker-provision.sh; the role under real
Ansible in ansible/roles/dev_operator/tests/test-dev-operator.sh. Stdlib + PyYAML, like the rest.
"""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible" / "roles" / "dev_operator"
DW_TASKS = REPO / "ansible" / "roles" / "dev_worker" / "tasks"
MANIFEST = json.loads((ROLE / "files" / "operator-tool-manifest.json").read_text(encoding="utf-8"))
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text(encoding="utf-8"))
PLAYBOOK = REPO / "ansible" / "dev-operator.yml"
GROUP_VARS = yaml.safe_load((REPO / "ansible" / "group_vars" / "operators.yml").read_text(encoding="utf-8"))
INVENTORY = yaml.safe_load((REPO / "inventory" / "hosts.yml").read_text(encoding="utf-8"))
PROVISION = REPO / "kubernetes" / "apps" / "infrastructure" / "security" / "openbao" / "devworker-provision-job.yaml"
HOST = "dev-operator"

# The dev_worker task files the operator VM gets, in the order dev_operator/tasks/main.yml imports them
# (git_credential_helper.yml is imported by tasks/openbao.yml, after the bao agent).
IMPORTED = ["packages.yml", "users.yml", "workspace.yml", "rootfs.yml", "tmp_hygiene.yml", "tmux.yml", "docker.yml",
            "swap.yml", "cleanup.yml", "disk_guard.yml", "disk_report.yml", "agent_dirs.yml", "kernel_panic.yml",
            "inotify.yml", "oom_containment.yml", "node.yml", "claude_code.yml", "codex.yml", "pi_runtime.yml", "pi.yml",
            "codex_sandbox.yml", "credentials.yml", "claude_statusline.yml", "toolchains.yml", "k8s_tools.yml",
            "tooling_extras.yml", "dashboard.yml"]
IMPORTED_BY_OPENBAO = ["git_credential_helper.yml"]
# The ones it never gets, and why (the fleet features, or the slot's identity).
NEVER = {
    "main.yml": "the slot assert and every fleet toggle",
    "ttyd_caddy.yml": "the web terminal", "web_gate.yml": "the web terminal's shared LAN password",
    "image_paste.yml": "the web terminal's paste landing", "cloudflared.yml": "the public dwN tunnel",
    "cpu_priority.yml": "the fleet's sshd and dashboard CPU weights (contention tuning, not the session layout)",
    "jobs.yml": "the fleet's agent job framework", "herdr.yml": "a dev-worker-4 pilot",
    "restic.yml": "the fleet's backup repository", "sshd.yml": "password SSH", "fstrim.yml": "a per-slot timer",
    "git_forge.yml": "asserts the dev-worker OpenBao plumbing", "git_identity.yml": "the slot's bot identity",
    "openbao.yml": "the dev-worker policy and renders", "openbao_switch.yml": "the dev-worker renders",
    "openbao_rollback.yml": "the dev-worker renders", "openbao_gitea_preflight.yml": "the slot's Gitea login",
    "github_credential.yml": "the owner's GitHub login, per dev-worker host",
    "pin_gitea_username.yml": "the slot's Gitea login", "registry_login.yml": "the fleet's pull login from cred",
    "tep.yml": "a retired fleet cleanup", "qwen_agent.yml": "the fleet's local-model agent", "subagents.yml": "the fleet's routing",
    "firewall.yml": "opens 80/443 for the web terminal's Caddy",
}
GRANTS = [f'path "af/data/operator-hosts/{HOST}" {{ capabilities = ["read"] }}']
# The fields of af/operator-hosts/dev-operator: the runbook's table (docs/runbooks/openbao-dev-workers.md, "The
# operator VM (dev-operator)"), and every one of them rendered.
DOC_FIELDS = {"gitea_pat", "kubeconfig", "talosconfig", "sops_age_key", "pve_ssh_private_key", "pve_api_token",
              "cloudflare_api_token", "llm_router_codex_key"}


def provision_script():
    docs = [d for d in yaml.safe_load_all(PROVISION.read_text(encoding="utf-8")) if d]
    return next(d for d in docs if d.get("kind") == "ConfigMap")["data"]["provision.sh"]


def task_list(path):
    return yaml.safe_load(path.read_text(encoding="utf-8")) or []


def dev_worker_imports(path):
    """(tasks_from, task) for every import_role/include_role of dev_worker in one task file."""
    out = []
    for task in task_list(path):
        for key in ("ansible.builtin.import_role", "ansible.builtin.include_role", "import_role", "include_role"):
            spec = task.get(key)
            if isinstance(spec, dict) and spec.get("name") == "dev_worker":
                out.append((spec.get("tasks_from"), task))
    return out


def resolve(text):
    """The role's defaults as they resolve for dev-operator (only the variables these tests need)."""
    text = text.replace("{{ dev_operator_kv_doc }}", DEFAULTS["dev_operator_kv_doc"])
    return text.replace("{{ inventory_hostname }}", HOST)


class Manifest(unittest.TestCase):
    def test_shape(self):
        self.assertEqual(MANIFEST["schema"], "ailab.dev-operator.tool-manifest/v1")
        self.assertEqual(set(MANIFEST["tools"]), {"talosctl", "tofu", "sops", "age", "just"})
        for name, tool in MANIFEST["tools"].items():
            with self.subTest(tool=name):
                self.assertIn(tool["install"], {"binary", "tarball"})
                self.assertEqual(tool["match"], "exact")
                self.assertRegex(tool["version"], r"^v?[0-9]+\.[0-9]+\.[0-9]+$")
                self.assertRegex(tool["url"], r"^https://github\.com/[^ ]*\{version\}")
                self.assertRegex(tool["sha256"], r"^[0-9a-f]{64}$")
                self.assertTrue(tool["checksum_source"])
                bins = tool["bins"]
                self.assertTrue(bins)
                for b in bins:
                    self.assertRegex(b["name"], r"^[a-z][a-z0-9-]*$")
                    self.assertRegex(b["path"], r"^[a-z0-9][a-z0-9/_.-]*$")
                    self.assertNotIn("..", b["path"])
                if tool["install"] == "binary":
                    self.assertEqual(len(bins), 1, "a single-binary download is one file")
                self.assertIsInstance(tool["probe"]["command"], list)
                self.assertIn("{version}", tool["probe"]["expect"])
        names = [b["name"] for t in MANIFEST["tools"].values() for b in t["bins"]]
        self.assertEqual(len(names), len(set(names)), "two tools would own one /usr/local/bin name")

    def test_talosctl_is_the_running_clusters_version(self):
        """CLAUDE.md: an older talosctl silently drops newer config keys. talos_version records what runs."""
        tf = (REPO / "kubernetes" / "infra" / "variables.tf").read_text(encoding="utf-8")
        running = re.search(r'variable "talos_version" \{[^}]*default\s*=\s*"([^"]+)"', tf).group(1)
        self.assertEqual(MANIFEST["tools"]["talosctl"]["version"], running)

    def test_ansible_is_the_ci_converge_pin(self):
        """The VM runs the repo's playbooks with the ansible the CI converge venv tests them with."""
        wf = (REPO / ".gitea" / "workflows" / "dev-worker-scripts.yaml").read_text(encoding="utf-8")
        pins = set(re.findall(r"pip install --quiet ansible==([0-9.]+)", wf))
        self.assertEqual(pins, {DEFAULTS["dev_operator_ansible_version"]})

    def test_the_tasks_take_every_pin_from_the_manifest(self):
        text = (ROLE / "tasks" / "admin_tools.yml").read_text(encoding="utf-8")
        for name, tool in MANIFEST["tools"].items():
            self.assertNotIn(tool["sha256"], text, name)
            self.assertNotIn(tool["version"], text, name)
        self.assertNotIn("github.com", text)
        self.assertIn("lookup('ansible.builtin.file', 'operator-tool-manifest.json')", DEFAULTS["dev_operator_tool_manifest"])
        self.assertIn('checksum: "sha256:{{ item.value.sha256 }}"', text)


class Packages(unittest.TestCase):
    def test_node_ssh_gets_its_paramiko(self):
        """scripts/node-ssh.py, the way CLAUDE.md gives to the Proxmox hosts, imports paramiko, and dev_worker's base
        packages do not carry it (on 2026-12-29 the script failed on dev-operator with ModuleNotFoundError). The role
        installs python3-paramiko itself, from the Ubuntu archive, with one apt task in admin_tools.yml."""
        self.assertRegex((REPO / "scripts" / "node-ssh.py").read_text(encoding="utf-8"), r"(?m)^\s*import paramiko$")
        self.assertIn("python3-paramiko", DEFAULTS["dev_operator_apt_packages"])
        apt = [t for t in task_list(ROLE / "tasks" / "admin_tools.yml") if "ansible.builtin.apt" in t]
        self.assertEqual(len(apt), 1)
        self.assertEqual(apt[0]["ansible.builtin.apt"]["name"], "{{ dev_operator_apt_packages }}")
        self.assertEqual(apt[0]["ansible.builtin.apt"]["state"], "present")


class Imports(unittest.TestCase):
    def test_main_imports_exactly_the_allow_list_in_order(self):
        got = [f for f, _ in dev_worker_imports(ROLE / "tasks" / "main.yml")]
        self.assertEqual(got, IMPORTED)
        got = [f for f, _ in dev_worker_imports(ROLE / "tasks" / "openbao.yml")]
        self.assertEqual(got, IMPORTED_BY_OPENBAO)

    def test_no_task_file_imports_a_fleet_file_or_the_whole_role(self):
        for path in sorted((ROLE / "tasks").glob("*.yml")):
            for tasks_from, task in dev_worker_imports(path):
                with self.subTest(file=path.name, task=task.get("name")):
                    self.assertIsNotNone(tasks_from, "the whole dev_worker role would run its slot assert and fleet toggles")
                    self.assertNotIn(tasks_from, NEVER)
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^\s*-?\s*role:\s*dev_worker\b")

    def test_every_dev_worker_task_file_is_classified(self):
        """A new dev_worker task file fails here until it is added to IMPORTED (the operator VM gets it, and
        tasks/main.yml imports it) or to NEVER (with the reason)."""
        files = {p.name for p in DW_TASKS.glob("*.yml")}
        known = set(IMPORTED) | set(IMPORTED_BY_OPENBAO) | set(NEVER)
        self.assertEqual(sorted(files - known), [], "unclassified dev_worker task files")
        self.assertEqual(sorted(known - files), [], "classified files that no longer exist")
        self.assertEqual(set(IMPORTED) & set(NEVER), set())

    def test_the_dashboard_starts_like_a_dev_workers(self):
        """The `sessions` dashboard (owner, 2026-12-29: the operator VM starts its tmux sessions like a dev worker):
        imported under the same toggle as in dev_worker/tasks/main.yml, which group_vars/operators.yml turns on, with
        its own tag, and after tooling_extras.yml (its github window runs gh-dash and gh-actions-fleet)."""
        ours = [t for f, t in dev_worker_imports(ROLE / "tasks" / "main.yml") if f == "dashboard.yml"]
        self.assertEqual(len(ours), 1)
        fleet = next(t for t in task_list(DW_TASKS / "main.yml") if t.get("ansible.builtin.import_tasks") == "dashboard.yml")
        self.assertEqual(ours[0].get("when"), fleet.get("when"))
        self.assertEqual(ours[0].get("when"), "dev_worker_enable_dashboard | bool")
        self.assertEqual(ours[0].get("tags"), ["dashboard"])
        self.assertIs(GROUP_VARS["dev_worker_enable_dashboard"], True)
        order = [f for f, _ in dev_worker_imports(ROLE / "tasks" / "main.yml")]
        self.assertLess(order.index("tooling_extras.yml"), order.index("dashboard.yml"))

    def test_pi_comes_without_the_local_model_agent(self):
        """Owner, 2026-12-31: `pi` on PATH on the operator VM too, while the VM keeps no local-model agents. The role
        imports the Pi runtime (pi_runtime.yml) and the command with its router provider (pi.yml), both with tag `pi`,
        never qwen_agent.yml (the recipe and local-agent); the runtime file writes neither of those; group_vars turns
        pi on and the local models off; and the router-key helper Pi's provider runs is installed under `pi` too."""
        imports = {f: t for f, t in dev_worker_imports(ROLE / "tasks" / "main.yml")}
        for f in ("pi_runtime.yml", "pi.yml"):
            self.assertEqual(imports[f].get("tags"), ["pi"], f)
        self.assertNotIn("qwen_agent.yml", imports)
        order = [f for f, _ in dev_worker_imports(ROLE / "tasks" / "main.yml")]
        self.assertLess(order.index("codex.yml"), order.index("pi_runtime.yml"))
        self.assertLess(order.index("pi_runtime.yml"), order.index("pi.yml"))
        runtime = "\n".join(line for line in (DW_TASKS / "pi_runtime.yml").read_text(encoding="utf-8").splitlines()
                            if not line.lstrip().startswith("#"))
        for fleet_only in ("local-agent", "qwen-agent.env", "dev_worker_qwen_agent_recipe_dir", "scripts/qwen-subagent"):
            self.assertNotIn(fleet_only, runtime)
        self.assertIs(GROUP_VARS["dev_worker_pi_enabled"], True)
        self.assertIs(GROUP_VARS["dev_worker_codex_local_models_enabled"], False)
        helper = [t for t in task_list(DW_TASKS / "codex.yml")
                  if t.get("name") in ("Install the router-key helper codex's provider auth runs",
                                       "Remove the router-key helper (router provider off)")]
        self.assertEqual([t.get("tags") for t in helper], [["pi"], ["pi"]])

    def test_the_runbook_says_what_each_dashboard_window_shows_here(self):
        """Every window claude-dashboard.sh creates is named in the runbook's operator section, which says what it
        shows on this VM (no agent jobs, no GitHub login, no ~/.kube/config, no cpu_priority drop-in)."""
        launcher = (REPO / "ansible" / "roles" / "dev_worker" / "files" / "claude-dashboard.sh").read_text(encoding="utf-8")
        windows = re.findall(r"(?m)^tmux new-(?:session|window)\s.*?-n (\S+)", launcher)
        self.assertEqual(len(windows), 7, windows)
        runbook = (REPO / "docs" / "runbooks" / "dev-workers.md").read_text(encoding="utf-8")
        section = runbook.split("## The operator VM (`dev-operator`)", 1)[1].split("\n## ", 1)[0]
        for window in windows:
            self.assertIn(f"`{window}`", section, f"the runbook does not say what the {window} window shows here")
        self.assertIn("`cpu_priority.yml` is not imported", section)


class Playbook(unittest.TestCase):
    def setUp(self):
        self.text = PLAYBOOK.read_text(encoding="utf-8")
        self.plays = yaml.safe_load(self.text)

    def test_targets_the_operators_group_only(self):
        self.assertEqual(len(self.plays), 1)
        play = self.plays[0]
        self.assertEqual(play["hosts"], "operators")
        self.assertEqual([r["role"] for r in play["roles"]], ["host_time", "edge_lan_resolver", "node_exporter", "dev_operator"])
        for other in ("dev_worker", "pr_reviewer", "relay_connector"):
            self.assertNotIn(other, [r["role"] for r in play["roles"]])
        for path in sorted((REPO / "ansible").glob("*.yml")):
            if path != PLAYBOOK:
                for p in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
                    hosts = p.get("hosts", "") if isinstance(p, dict) else ""
                    if path.name == "relay-connectors.yml" and hosts == "operators":
                        continue  # the one other play for this VM: class RelayConnector
                    self.assertNotRegex(str(hosts), r"\b(operators|dev-operator)\b", f"{path.name} targets the operator VM")

    def test_reads_only_this_hosts_appRole_pair(self):
        """Only tasks/openbao.yml touches SOPS, and only for this host's entry, so a run without the openbao tag
        (-t admin-links from a fresh clone on the VM) needs no age key."""
        for path in [PLAYBOOK, *sorted((ROLE / "tasks").glob("*.yml"))]:
            code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
            with self.subTest(file=path.name):
                self.assertNotIn("load_vars", code, "the whole dev-worker SOPS file would enter the play")
                self.assertNotIn("vars_files", code)
                if path.name != "openbao.yml":
                    self.assertNotIn("community.sops", code)
                    self.assertNotIn("secrets/", code)
        self.assertNotIn("pre_tasks", self.plays[0])
        reads = [t for t in task_list(ROLE / "tasks" / "openbao.yml") if "community.sops.sops" in json.dumps(t)]
        self.assertEqual(len(reads), 1)
        task = reads[0]
        self.assertIs(task.get("no_log"), True)
        expr = task["ansible.builtin.set_fact"]["dev_operator_openbao_credentials"]
        self.assertIn("lookup('community.sops.sops', dev_operator_secrets_file)", expr)
        self.assertIn(".dev_worker_openbao_credentials | default({}))[inventory_hostname]", expr)
        self.assertEqual(DEFAULTS["dev_operator_secrets_file"], "{{ playbook_dir }}/secrets/dev-worker.sops.yaml")


class RelayConnector(unittest.TestCase):
    """relay-connectors.yml's play for this VM. The connector shares the tmux sessions of the account on the configured
    sockets, and the account is one of its own."""
    ACCOUNT = "relay-connector"
    HOME = "/var/lib/relay-connector"

    def setUp(self):
        plays = [p for p in task_list(REPO / "ansible" / "relay-connectors.yml") if p["hosts"] == "operators"]
        self.assertEqual(len(plays), 1)
        self.play = plays[0]
        self.tasks = self.play["pre_tasks"]

    def test_the_play_runs_the_connector_role_in_that_account_and_nothing_else(self):
        self.assertEqual({k: v for k, v in self.play.items() if k not in ("name", "pre_tasks")},
                         {"hosts": "operators", "become": True, "gather_facts": False,
                          "vars": {"relay_connector_user": self.ACCOUNT}, "roles": [{"role": "relay_connector"}]})
        self.assertNotEqual(self.ACCOUNT, GROUP_VARS["dev_worker_admin_user"])
        host_vars = yaml.safe_load((REPO / "ansible" / "host_vars" / f"{HOST}.yml").read_text(encoding="utf-8"))
        for values in (host_vars, GROUP_VARS):
            self.assertNotIn("relay_connector_user", values, "the play names the account")

    def test_the_play_has_these_tasks_in_this_order_and_no_other(self):
        """The tasks run as root on the VM, the last one as the account. So the module of each one, and every key beside it,
        is written out here: a task more, one that is gone, another order or a condition on a task is a change of this list."""
        command, ask = "ansible.builtin.command", ["changed_when", "check_mode", "failed_when", "register"]
        self.assertEqual([sorted(set(t) - {"name"}) for t in self.tasks],
                         [["ansible.builtin.user"], ["ansible.builtin.file"], [command, *ask],
                          ["ansible.posix.acl", "loop", "when"], [command],
                          ["ansible.builtin.shell", "args", "become_user", "changed_when", "check_mode", "environment", "when"]])
        # Linger is the one of them that no other test here reads.
        self.assertEqual(self.tasks[4][command], {"cmd": f"loginctl enable-linger {self.ACCOUNT}",
                                                  "creates": f"/var/lib/systemd/linger/{self.ACCOUNT}"})

    def test_the_account_has_no_other_group_no_password_and_no_login_shell(self):
        self.assertEqual([t["ansible.builtin.user"] for t in self.tasks if "ansible.builtin.user" in t],
                         [{"name": self.ACCOUNT, "system": True, "home": self.HOME, "create_home": False,
                           "shell": "/usr/sbin/nologin", "password_lock": True, "groups": []}])
        self.assertEqual([t["ansible.builtin.file"] for t in self.tasks if "ansible.builtin.file" in t],
                         [{"path": self.HOME, "state": "directory", "owner": self.ACCOUNT, "group": self.ACCOUNT, "mode": "0700"}])

    def test_it_has_no_entry_to_the_interactive_users_places_and_the_play_checks_it_last(self):
        acl = next(t for t in self.tasks if "ansible.posix.acl" in t)
        # Without no_mask, setfacl makes the mask anew and gives other entries back what it takes from them.
        self.assertEqual(acl["ansible.posix.acl"], {"path": "{{ item }}", "entity": self.ACCOUNT, "etype": "user",
                                                    "permissions": "---", "recalculate_mask": "no_mask", "state": "present"})
        self.assertEqual(acl["loop"], ["/home/{{ dev_worker_admin_user }}", "/workspace"])
        # Both are left out in one case only: check mode on a host without the account, which `getent` says with 2.
        when = "relay_connector_account.rc == 0 or not ansible_check_mode"
        self.assertEqual(acl["when"], when)
        check = self.tasks[-1]
        # A `creates` in args would leave the check out; with another person it would look at places that do not exist.
        self.assertEqual({k: v for k, v in check.items() if k not in ("name", "ansible.builtin.shell")},
                         {"become_user": self.ACCOUNT, "args": {"chdir": "/"}, "check_mode": False, "changed_when": False,
                          "environment": {"person": "{{ dev_worker_admin_user }}"}, "when": when})
        ask = next(t for t in self.tasks if t.get("register") == "relay_connector_account")
        self.assertEqual({k: v for k, v in ask.items() if k not in ("name", "register")},
                         {"ansible.builtin.command": f"getent passwd {self.ACCOUNT}", "check_mode": False,
                          "changed_when": False, "failed_when": "relay_connector_account.rc not in [0, 2]"})
        self.assertLess(self.tasks.index(ask), self.tasks.index(acl))
        for word in ("id -Gn", '"/home/$person"', "/workspace", '"/tmp/tmux-$(id -u "$person")"', '-r "$place"', '-w "$place"',
                     '-x "$place"', 'exit "$bad"'):
            self.assertIn(word, check["ansible.builtin.shell"])

    def test_the_check_reads_the_groups_of_running_processes_too(self):
        """The check up to the places, run on a made-up /proc and with a made-up `id`: the account has the numbers below, and
        uid 1 is somebody else. Who runs this test does not matter."""
        script = self.tasks[-1]["ansible.builtin.shell"]
        me, own = 801, 802
        fine = {"1": ("systemd", "0 0 0 0", "0 0 0 0", ""),
                "10": ("systemd", f"{me} {me} {me} {me}", f"{own} {own} {own} {own}", ""),
                "11": ("(sd-pam)", f"{me} {me} {me} {me}", f"{own} {own} {own} {own}", str(own)),
                "12": ("somebody's", "1 1 1 1", "1 1 1 1", "4 990"),
                "13": None}  # it has ended: its folder was listed and has no status any more
        bad = {"20": ("systemd", f"{me} {me} {me} {me}", f"{own} {own} {own} {own}", f"990 {own}"),
               "21": ("relay-connector", f"1 {me} 1 1", f"991 {own} {own} {own}", "")}

        def check(processes, groups=self.ACCOUNT):
            answers = f'id() {{ case "$*" in -u) echo {me} ;; -g) echo {own} ;; -Gn) echo "{groups}" ;; *) return 64 ;; esac; }}\n'
            with tempfile.TemporaryDirectory() as proc:
                for pid, status in processes.items():
                    (Path(proc) / pid).mkdir()
                    if status:
                        name, uids, gids, others = status
                        (Path(proc) / pid / "status").write_text(
                            f"Name:\t{name}\nUmask:\t0077\nPid:\t{pid}\nUid:\t{uids}\nGid:\t{gids}\nFDSize:\t64\nGroups:\t{others} \n",
                            encoding="utf-8")
                self.assertIn("/proc/[0-9]*;", script)
                part = script[:script.index("for place in")].replace("/proc/", f"{proc}/")
                run = subprocess.run(["sh", "-c", f'{answers}{part}exit "$bad"'], capture_output=True, text=True,
                                     env={"PATH": os.environ["PATH"]}, timeout=60)
            return run.returncode, run.stdout.splitlines(), run.stderr
        self.assertEqual(check(fine), (0, [], ""))
        hint = f"as root, systemctl restart user@{me}.service"
        self.assertEqual(check({**fine, **bad}), (1, [f"process 20 (systemd) still has group 990: {hint}",
                                                      f"process 21 (relay-connector) still has group 991: {hint}"], ""))
        # With the account's own groups changed by hand, a restart would give the connector those: no such advice then.
        for groups in ("users", f"{self.ACCOUNT} extra", f"users {self.ACCOUNT}"):
            self.assertEqual(check({**fine, **bad}, groups), (1, [f"groups: {groups}"], ""))
        # Without the status of process 1 the check could say nothing of the others: it stops.
        for processes in ({}, {**fine, "1": None}, {**bad, "1": None}):
            self.assertEqual(check(processes), (1, ["cannot read the status of process 1"], ""))


class Inventory(unittest.TestCase):
    def groups_of(self, host, node=None, name="all"):
        node = INVENTORY["all"] if node is None else node
        found = [name] if host in (node.get("hosts") or {}) else []
        for child, sub in (node.get("children") or {}).items():
            found += self.groups_of(host, sub or {}, child)
        return found

    def test_dev_operator_is_only_an_operator(self):
        self.assertEqual(self.groups_of(HOST), ["operators"])

    def test_group_vars_switch_the_fleet_features_off(self):
        self.assertIs(GROUP_VARS["dev_operator_enabled"], True)
        for name in ("dev_worker_codex_local_models_enabled", "dev_worker_enable_openbao",
                     "dev_worker_enable_ttyd", "dev_worker_enable_cloudflared",
                     "dev_worker_enable_jobs", "dev_worker_enable_herdr", "dev_worker_enable_restic",
                     "dev_worker_enable_password_auth"):
            self.assertIs(GROUP_VARS[name], False, name)
        self.assertEqual(GROUP_VARS["dev_worker_admin_user"], GROUP_VARS["dev_worker_agent_user"])
        self.assertNotIn("dev_worker_enabled", GROUP_VARS)

    def test_codex_runs_on_the_router_with_the_rendered_key(self):
        """Owner, 2026-12-29: the VM reaches the models through the LLM router with its own key, as the dev workers do,
        not with a login of its own. The router provider is on, and its helper reads the file the bao agent renders
        from the operator's document (this VM has no `cred`): the one render of field llm_router_codex_key, a token."""
        self.assertIs(GROUP_VARS["dev_worker_codex_router_enabled"], True)
        renders = [r for r in DEFAULTS["dev_operator_admin_renders"] if r["field"] == "llm_router_codex_key"]
        self.assertEqual(len(renders), 1)
        self.assertEqual(GROUP_VARS["dev_worker_codex_router_key_file"], resolved_dest(renders[0]))
        self.assertEqual(renders[0]["check"], "token")
        self.assertEqual(renders[0]["template"], "admin-token.ctmpl.j2", "trimmed, so the helper prints the key alone")
        dw_defaults = yaml.safe_load((REPO / "ansible" / "roles" / "dev_worker" / "defaults" / "main.yml").read_text(encoding="utf-8"))
        self.assertEqual(dw_defaults["dev_worker_codex_router_key_file"], "", "the fleet keeps its cred helper")
        self.assertEqual(dw_defaults["dev_worker_codex_router_key_field"], "llm_router_codex_key", "the dev workers' field name")
        task = next(t for t in task_list(DW_TASKS / "codex.yml") if t.get("name") == "Install the router-key helper codex's provider auth runs")
        self.assertEqual(task["ansible.builtin.template"]["src"],
                         "{{ 'codex-router-key-file.j2' if dev_worker_codex_router_key_file | default('', true) | length > 0 else 'codex-router-key.j2' }}")
        helper = (REPO / "ansible" / "roles" / "dev_worker" / "templates" / "codex-router-key-file.j2").read_text(encoding="utf-8")
        self.assertIn('file="${CODEX_ROUTER_KEY_FILE:-{{ dev_worker_codex_router_key_file }}}"', helper)
        self.assertNotRegex(helper, r"\bcred\b", "the operator VM has no cred")


class Policy(unittest.TestCase):
    script = provision_script()

    def block(self):
        m = re.search(r'(?ms)^host=dev-operator\nbao policy write "\$host" - <<EOF\n(.*?)\nEOF\n'
                      r'bao write "auth/approle/role/\$\{host\}" \\\n(.*?)\n\n', self.script)
        self.assertIsNotNone(m, "the dev-operator block is not in the Job's script")
        return m.group(1).replace("${host}", HOST).splitlines(), m.group(2)

    def test_the_policy_is_exactly_one_read_of_the_operators_document(self):
        grants, _ = self.block()
        self.assertEqual(grants, GRANTS)
        self.assertNotIn("estate", "\n".join(grants), "a grant is per path: estate/proxmox also holds root_password")

    def test_the_approle_is_the_reviewers_shape(self):
        _, role = self.block()
        args = [a.strip(" \\") for a in role.splitlines()]
        self.assertEqual(args, ['token_policies="${host}"', "token_period=72h", "token_explicit_max_ttl=720h",
                                "secret_id_ttl=0", "secret_id_num_uses=0"])

    def test_it_is_not_a_slot_anywhere_in_the_job(self):
        slots = re.search(r"(?m)^\s*for host in ((?:dev-worker-\d+\s*)+); do", self.script).group(1)
        self.assertNotIn(HOST, slots)
        self.assertNotIn(HOST, re.search(r'(?m)^RETIRED_SLOTS="([^"]*)"', self.script).group(1))
        k8s = re.search(r"(?ms)^bao policy write k8stoken-sync - <<'EOF'\n(.*?)\nEOF", self.script).group(1)
        self.assertNotIn(HOST, k8s)
        self.assertNotIn("operator-hosts", k8s)
        code = "\n".join(line for line in self.script.splitlines() if not line.lstrip().startswith("#"))
        self.assertEqual(code.count("operator-hosts/"), 1, "only the policy names the admin document (no seed, no sync)")

    def test_every_render_reads_a_granted_path_and_every_grant_is_used(self):
        granted = {re.match(r'path "([^"]+)"', g).group(1) for g in GRANTS}
        renders = DEFAULTS["dev_operator_admin_renders"]
        used = {resolve(r["path"]) for r in renders}
        self.assertEqual(used, granted)
        for r in renders:
            with self.subTest(render=r["ctmpl"]):
                self.assertTrue((ROLE / "templates" / r["template"]).is_file())
                self.assertRegex(r["field"], r"^[a-z][a-z0-9_]*$")

    def test_the_admin_document_carries_the_owners_set(self):
        fields = {r["field"] for r in DEFAULTS["dev_operator_admin_renders"]
                  if resolve(r["path"]) == f"af/data/operator-hosts/{HOST}"}
        self.assertEqual(fields, DOC_FIELDS)
        self.assertEqual(len(DEFAULTS["dev_operator_admin_renders"]), len(DOC_FIELDS), "one file per field, and no field unused")
        runbook = (REPO / "docs" / "runbooks" / "openbao-dev-workers.md").read_text(encoding="utf-8")
        section = runbook.split("## The operator VM (dev-operator)", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(set(re.findall(r"(?m)^\| `([a-z_]+)` \| ", section)), DOC_FIELDS, "the runbook's table of fields")
        for field in DOC_FIELDS:
            self.assertIn(f"{field}=@", section, f"enrolment step 3 does not write {field}")
        self.assertEqual(len(re.findall(r"\b[a-z_]+=@", section.split("**Rotation.**")[0])), len(DOC_FIELDS))

    def test_the_two_token_copies_are_named_where_their_rotation_is(self):
        """The Proxmox and Cloudflare tokens are copies in the operator's document: their estate rows list it as a
        home, so a rotation there reaches it."""
        estate = (REPO / "docs" / "runbooks" / "openbao-estate-credentials.md").read_text(encoding="utf-8")
        for path, field in (("proxmox", "pve_api_token"), ("cloudflare", "cloudflare_api_token")):
            row = re.search(rf"(?m)^\| `af/estate/{path}` \|.*$", estate).group(0)
            self.assertIn(f"field `{field}` of `af/operator-hosts/{HOST}`", row)
        self.assertEqual(DEFAULTS["dev_operator_gitea_user"], "workstation-bot")


def walk(tasks):
    """Every task of a task list, block/rescue/always children included."""
    for task in tasks or []:
        if isinstance(task, dict):
            yield task
            for key in ("block", "rescue", "always"):
                yield from walk(task.get(key))


# A task "handles a value" when its text does any of these: reads the SOPS file, uses or reads the agent's token,
# reads OpenBao, or reads a file's content. A rendered file is read only by content (open/read/cat/slurp).
HANDLES_A_VALUE = [r"community\.sops", r"/run/openbao-agent/token", r"\bBAO_TOKEN\b", r"\bbao (read|kv|write|token)\b",
                   r"\bopen\(", r"\.read\(\)", r"read_text\(", r"\bcat\b", r'"(ansible\.builtin\.)?(slurp|fetch)"']
IMPORTS = ("ansible.builtin.import_role", "ansible.builtin.include_role", "ansible.builtin.import_tasks",
           "ansible.builtin.include_tasks", "import_role", "include_role", "import_tasks", "include_tasks")
# Facts that hold a value (set by a no_log task, read by name): any task that names one must be no_log too.
VALUE_FACTS = {"dev_operator_openbao_credentials"}


def missing_no_log(tasks):
    """(name, reason) of every task that handles a value, a token or a registered result of such a task, and is
    not no_log. An import is not a task (the tasks it brings are checked where they live)."""
    tasks = list(walk(tasks))
    sensitive = set(VALUE_FACTS) | {t["register"] for t in tasks if t.get("no_log") is True and t.get("register")}
    out = []
    for task in tasks:
        if any(k in task for k in IMPORTS) or "block" in task:
            continue
        text = json.dumps(task)
        reasons = [p for p in HANDLES_A_VALUE if re.search(p, text)]
        reasons += [n for n in sorted(sensitive) if re.search(rf"\b{n}\b", text) and task.get("register") != n]
        if reasons and task.get("no_log") is not True:
            out.append((task.get("name"), reasons))
    return out


class NoLog(unittest.TestCase):
    """No value in the output: every task that handles a credential, the agent's token or a rendered file is
    no_log, its registered result included, and what such a task prints is a code, never a value."""

    def test_the_rule_catches_a_task_without_no_log(self):
        """The check is not vacuous: each kind of task it must catch is caught."""
        cases = [{"name": "reads the token", "ansible.builtin.shell": "cat /run/openbao-agent/token"},
                 {"name": "reads a file", "ansible.builtin.shell": "python3 -c 'open(\"/home/c4/x\").read()'"},
                 {"name": "reads OpenBao", "ansible.builtin.command": "bao read af/data/x"},
                 {"name": "reads SOPS", "ansible.builtin.set_fact": {"x": "{{ lookup('community.sops.sops', f) }}"}},
                 {"name": "slurps", "ansible.builtin.slurp": {"src": "/home/c4/x"}}]
        for case in cases:
            with self.subTest(case=case["name"]):
                self.assertEqual([n for n, _ in missing_no_log([case])], [case["name"]])
                self.assertEqual(missing_no_log([dict(case, no_log=True)]), [])
        produced = [{"name": "probe", "ansible.builtin.shell": "true", "register": "r", "no_log": True},
                    {"name": "uses its result", "ansible.builtin.debug": {"msg": "{{ r.stdout }}"}},
                    {"name": "uses the pair", "ansible.builtin.debug": {"msg": "{{ dev_operator_openbao_credentials }}"}},
                    {"name": "in a block", "block": [{"name": "nested", "ansible.builtin.shell": "cat x"}]}]
        self.assertEqual([n for n, _ in missing_no_log(produced)], ["uses its result", "uses the pair", "nested"])

    def test_every_value_handling_task_of_the_role_is_no_log(self):
        for path in sorted((ROLE / "tasks").glob("*.yml")):
            with self.subTest(file=path.name):
                self.assertEqual(missing_no_log(task_list(path)), [])
        # And the rule sees them (a rename or a rewrite that slipped past the patterns would leave this short).
        seen = {t.get("name") for t in walk(task_list(ROLE / "tasks" / "openbao.yml")) if t.get("no_log") is True}
        self.assertLessEqual({"Read this host's OpenBao AppRole pair (that entry only)",
                              "Record whether the pair is complete (a yes or no; the values stay in the no_log fact)",
                              "Probe every path and field of the admin set with the running agent's token (codes only)",
                              "Keep only the probe's code lines",
                              "Verify the agent is up on the new config and rendered every file (codes only)",
                              "Keep only the verification's code lines"}, seen)

    def test_the_shared_agent_role_writes_the_pair_no_log(self):
        """openbao_agent is imported, not checked by the rule above: its tasks that write the pair are no_log."""
        tasks = list(walk(task_list(REPO / "ansible" / "roles" / "openbao_agent" / "tasks" / "main.yml")))
        writes = [t for t in tasks
                  if re.search(r"openbao_agent_(role|secret)_id", str((t.get("ansible.builtin.copy") or t.get("copy") or {}).get("content", "")))]
        self.assertEqual(len(writes), 2)
        for task in writes:
            self.assertIs(task.get("no_log"), True, task.get("name"))

    def test_the_value_reading_scripts_print_codes_only(self):
        """The probe and the verification read values inside python; stdout is code lines (stderr is dropped), and
        the task that makes the message keeps only lines of the code pattern."""
        tasks = {t.get("name", ""): t for t in walk(task_list(ROLE / "tasks" / "openbao.yml"))}
        for prefix in ("Probe every path and field", "Verify the agent is up"):
            with self.subTest(task=prefix):
                shell = next(t for n, t in tasks.items() if n.startswith(prefix))["ansible.builtin.shell"]
                self.assertIn("<<'PY' 2>/dev/null || echo \"FAIL internal\"", shell)
                body = re.search(r"<<'PY'[^\n]*\n(.*?)\nPY\n", shell, re.S).group(1)
                calls = re.findall(r"print\(([^)]*)\)", body)
                self.assertEqual(len(calls), body.count("print("))
                self.assertGreaterEqual(len(calls), 3)
                for call in calls:
                    self.assertRegex(call, r'^f?"(OK|FAIL [a-z0-9 {}-]+)"$', "prints something other than a code")
                    self.assertLessEqual(set(re.findall(r"\{([^}]*)\}", call)), {"i"}, "a code carries the index alone")
                self.assertNotRegex(body, r"sys\.exit\((?!0\))", "an exit message would carry what it names")
                self.assertNotIn("stderr=None", body)
                outside = shell.replace(body, "")
                for echo in re.findall(r"\becho\b([^;|}\n]*)", outside):
                    self.assertRegex(echo.strip(), r'^("FAIL [a-z-]+"|FIRST-START)$')

    def test_the_failure_messages_use_the_codes_alone(self):
        for task in walk(task_list(ROLE / "tasks" / "openbao.yml")):
            fail = task.get("ansible.builtin.fail")
            if fail:
                with self.subTest(task=task.get("name")):
                    self.assertNotRegex(json.dumps(task), r"\bdev_operator_(preflight|verify)\b(?!_codes)")
                    self.assertNotIn("stdout", json.dumps(task))
                    self.assertNotIn("stderr", json.dumps(task))


ADMIN_DIR = "/var/lib/ailab-admin"


def resolved_dest(render):
    """A render's dest as it resolves for dev-operator with the role's defaults."""
    return (render["dest"].replace("{{ dev_operator_pve_ssh_key_path }}", DEFAULTS["dev_operator_pve_ssh_key_path"])
            .replace("{{ dev_operator_admin_dir }}", DEFAULTS["dev_operator_admin_dir"]))


class Destinations(unittest.TestCase):
    """The agent renders into ONE fixed directory outside every home, named literally in its template; the role
    keeps it root:c4 2750 under root-owned parents, so c4 can read the files and cannot move or replace anything
    on the agent's paths. tasks/admin_paths.yml checks that first; the role test ([D], [F]) runs it for real."""

    def setUp(self):
        self.tasks = task_list(ROLE / "tasks" / "admin_paths.yml")
        self.assert_task = next(t for t in self.tasks if "ansible.builtin.assert" in t)
        self.hcl = (ROLE / "templates" / "openbao-agent.hcl.j2").read_text(encoding="utf-8")

    def test_the_agent_template_names_every_destination_literally(self):
        """The destinations are the template's, not a variable's: each stanza is literal, and the stanzas are
        exactly the render list's sources and destinations, all directly in the fixed directory."""
        stanzas = re.findall(r'(?m)^template \{\n  source += "([^"]+)"\n  destination += "([^"]+)"\n'
                             r'  perms += "0640"\n  error_on_missing_key = true\n\}$', self.hcl)
        self.assertEqual(len(stanzas), self.hcl.count("template {"), "a template stanza of another shape")
        for source, dest in stanzas:
            with self.subTest(dest=dest):
                self.assertNotIn("{", source + dest, "a stanza takes a path from a variable")
                self.assertRegex(dest, rf"^{re.escape(ADMIN_DIR)}/[a-z0-9][a-z0-9.-]*$")
        renders = DEFAULTS["dev_operator_admin_renders"]
        self.assertEqual(sorted(stanzas), sorted(("/etc/openbao-agent/" + r["ctmpl"], resolved_dest(r)) for r in renders))
        self.assertNotRegex(self.hcl, r"(?m)^\s*(command|exec|user|group)\s*=", "no command runs as root on a path")
        self.assertNotIn("dev_operator_admin_renders", self.hcl)
        self.assertNotIn("dev_operator_admin_dir", self.hcl)

    def test_the_admin_directory_is_fixed_and_made_root_owned_setgid(self):
        self.assertEqual(DEFAULTS["dev_operator_admin_dir"], ADMIN_DIR)
        self.assertEqual(DEFAULTS["dev_operator_pve_ssh_key_path"], "{{ dev_operator_admin_dir }}/pve-ssh-key")
        mk = next(t for t in task_list(ROLE / "tasks" / "openbao.yml")
                  if (t.get("ansible.builtin.file") or {}).get("path") == "{{ dev_operator_admin_dir }}")
        self.assertEqual(mk["ansible.builtin.file"], {"path": "{{ dev_operator_admin_dir }}", "state": "directory", "owner": "root",
                                                      "group": "{{ dev_operator_admin_user }}", "mode": "2750", "follow": False})
        names = [t.get("name") for t in task_list(ROLE / "tasks" / "openbao.yml")]
        self.assertLess(names.index(mk["name"]), names.index("Lay down the bao agent config"))
        for path in sorted((ROLE / "tasks").glob("*.yml")):
            self.assertNotIn(".ailab-admin", path.read_text(encoding="utf-8"), path.name)

    def test_openbao_checks_the_destinations_before_anything_else(self):
        first = task_list(ROLE / "tasks" / "openbao.yml")[0]
        self.assertEqual(first.get("ansible.builtin.import_tasks"), "admin_paths.yml")

    def test_the_component_pattern_refuses_traversal(self):
        bad_part = self.assert_task["vars"]["bad_part"]
        for path in ["/var/lib/ailab-admin/../../home/c4/x", "/var/lib/..", "/var/lib/ailab-admin/./x", "/var/lib//x",
                     "/var/lib/ailab-admin/", "../x", "./x", "/var/lib/ailab-admin/.."]:
            self.assertRegex(path, bad_part)
        for path in ["/var/lib/ailab-admin/kubeconfig", "/var/lib/ailab-admin/git-credentials", "/var/lib/ailab-admin/age.agekey",
                     "/var/lib/ailab-admin/pve-credentials.auto.tfvars", "/var/lib/..ailab"]:
            self.assertNotRegex(path, bad_part)

    def test_the_assert_pins_the_directory_and_every_destination(self):
        that = "\n".join(self.assert_task["ansible.builtin.assert"]["that"])
        self.assertIn(f"adm == '{ADMIN_DIR}'", that)
        self.assertIn("home == '/home/' ~ dev_operator_admin_user", that)
        self.assertIn("select('search', bad_part)", that)
        self.assertIn("reject('match', adm_re)", that)
        self.assertIn("dev_operator_pve_ssh_key_path is match(adm_re)", that)
        self.assertEqual(self.assert_task["vars"]["adm_re"],
                         "^{{ dev_operator_admin_dir | regex_escape }}/[A-Za-z0-9][A-Za-z0-9._-]*$")

    def test_the_role_defaults_pass_the_checks(self):
        bad_part = self.assert_task["vars"]["bad_part"]
        adm_re = "^" + re.escape(ADMIN_DIR) + "/[A-Za-z0-9][A-Za-z0-9._-]*$"
        for r in DEFAULTS["dev_operator_admin_renders"]:
            dest = resolved_dest(r)
            with self.subTest(dest=dest):
                self.assertNotIn("{{", dest)
                self.assertNotRegex(dest, bad_part)
                self.assertRegex(dest, adm_re)

    def test_the_host_check_holds_the_tree_root_owned_and_out_of_any_work_tree(self):
        shell = next(t for t in self.tasks if "ansible.builtin.shell" in t)
        self.assertNotIn("no_log", shell, "it prints paths only, and they are what an operator needs to see")
        text = shell["ansible.builtin.shell"]
        for needle in ('[ "$uid" = 0 ] || no', "(8#$mode & 8#022) == 0", 'if [ -L "$adm" ]', 'is not owned by root"',
                       '[ ! -L "$d" ] || no', '[ ! -e "$p/.git" ] || no', 'group $user has other members',
                       "is the primary group of", "getent passwd", "getent group openbao-agent",
                       'grep -vxF -e "$user" -e', '$1 != "openbao-agent"', "group openbao-agent has members beyond $user"):
            self.assertIn(needle, text)
        self.assertEqual(shell.get("check_mode"), False)

    def test_no_file_task_follows_a_link(self):
        """Root runs these on paths the admin user controls, links into the admin directory among them. With the
        default follow, a file task's owner/group would land on the rendered file a link points at (every run but
        the first, as the links then point at real files). lineinfile cannot be told not to follow, so it only
        runs on a ~/.bashrc that is not a link."""
        def unfollowed(tasks):
            return [t.get("name") for t in walk(tasks) if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("follow") is not False]
        self.assertEqual(unfollowed([{"name": "x", "ansible.builtin.file": {"path": "/a", "state": "link", "src": "/b"}}]), ["x"])
        for name in ("admin_links.yml", "openbao.yml", "admin_paths.yml"):
            with self.subTest(file=name):
                self.assertEqual(unfollowed(task_list(ROLE / "tasks" / name)), [])
        tasks = task_list(ROLE / "tasks" / "admin_links.yml")
        self.assertGreaterEqual(sum("ansible.builtin.file" in t for t in tasks), 3)
        line = next(t for t in tasks if "ansible.builtin.lineinfile" in t)
        look = next(t for t in tasks if (t.get("ansible.builtin.stat") or {}).get("path") == line["ansible.builtin.lineinfile"]["path"])
        self.assertIs(look["ansible.builtin.stat"]["follow"], False)
        self.assertEqual(line.get("when"), f"not ({look['register']}.stat.islnk | default(false))")
        self.assertEqual([t for t in tasks if any(k in t for k in ("ansible.builtin.copy", "ansible.builtin.template"))
                          and "{{ dev_operator_admin_home }}" in json.dumps(t)], [], "a copy or template into the home follows links")

    def test_the_home_holds_links_to_the_directory(self):
        links = next(t for t in task_list(ROLE / "tasks" / "admin_links.yml") if t.get("name", "").startswith("Record every link"))
        expr = links["ansible.builtin.set_fact"]["dev_operator_links"]
        self.assertIn("{'link': dev_operator_admin_home ~ '/.git-credentials', 'target': dev_operator_admin_dir ~ '/git-credentials'}", expr)
        helper = (REPO / "ansible" / "roles" / "dev_worker" / "files" / "git-credential-store-readonly").read_text(encoding="utf-8")
        self.assertIn('--file "$HOME/.git-credentials" get', helper, "the helper reads the path the link is at")


class TofuModules(unittest.TestCase):
    def test_each_linked_module_declares_both_credentials(self):
        modules = DEFAULTS["dev_operator_pve_tofu_modules"]
        self.assertTrue(modules)
        for module in modules:
            with self.subTest(module=module):
                self.assertNotIn("relay-agent", module, "relay-agent tokens are never in a file")
                text = (REPO / module / "variables.tf").read_text(encoding="utf-8")
                self.assertIn('variable "pve_api_token"', text)
                self.assertIn('variable "pve_ssh_key_path"', text)


if __name__ == "__main__":
    unittest.main()
