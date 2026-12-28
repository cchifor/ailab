"""The operator VM's guest configuration: ansible/roles/dev_operator, ansible/dev-operator.yml, and its OpenBao identity
in kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml (owner decisions 2026-12-27/28).

dev-operator gets the dev-worker tool set, the operator tools and the admin set, and NONE of the fleet features (no
shared web-terminal password, no public dwN tunnel, no Relay connector, no dev-worker OpenBao policy). These tests hold:

- the operator tool manifest's shape, and talosctl to the running cluster's version;
- which dev_worker task files the role imports, and that every dev_worker task file is classified (a new one fails
  here until someone decides whether the operator VM gets it);
- the playbook targets only `operators`, applies neither dev_worker nor pr_reviewer, and reads only this host's AppRole
  pair from the SOPS file, never the whole file;
- dev-operator is in no dev-worker group, and group_vars/operators.yml switches the fleet features off;
- the dev-operator policy is exactly its three reads, its AppRole is the reviewers' shape, it is not a slot anywhere
  in the Job, and every file the bao agent renders reads a granted path (and every grant is used);
- the tofu modules that get the rendered credentials declare both variables, and no relay-agent module is among them.

The Job's script itself runs under its own image in scripts/tests/test-devworker-provision.sh; the role under real
Ansible in ansible/roles/dev_operator/tests/test-dev-operator.sh. Stdlib + PyYAML, like the rest.
"""
import json
import re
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
            "inotify.yml", "oom_containment.yml", "node.yml", "claude_code.yml", "codex.yml", "codex_sandbox.yml",
            "credentials.yml", "claude_statusline.yml", "toolchains.yml", "k8s_tools.yml", "tooling_extras.yml"]
IMPORTED_BY_OPENBAO = ["git_credential_helper.yml"]
# The ones it never gets, and why (the fleet features, or the slot's identity).
NEVER = {
    "main.yml": "the slot assert and every fleet toggle",
    "ttyd_caddy.yml": "the web terminal", "web_gate.yml": "the web terminal's shared LAN password",
    "image_paste.yml": "the web terminal's paste landing", "cloudflared.yml": "the public dwN tunnel",
    "dashboard.yml": "the web terminal's dashboard", "cpu_priority.yml": "the dashboard's drop-in",
    "jobs.yml": "the fleet's agent job framework", "herdr.yml": "a dev-worker-4 pilot",
    "restic.yml": "the fleet's backup repository", "sshd.yml": "password SSH", "fstrim.yml": "a per-slot timer",
    "git_forge.yml": "asserts the dev-worker OpenBao plumbing", "git_identity.yml": "the slot's bot identity",
    "openbao.yml": "the dev-worker policy and renders", "openbao_switch.yml": "the dev-worker renders",
    "openbao_rollback.yml": "the dev-worker renders", "openbao_gitea_preflight.yml": "the slot's Gitea login",
    "pin_gitea_username.yml": "the slot's Gitea login", "registry_login.yml": "the fleet's pull login from cred",
    "tep.yml": "a retired fleet cleanup", "qwen_agent.yml": "the router key", "subagents.yml": "the fleet's routing",
    "firewall.yml": "opens 80/443 for the web terminal's Caddy",
}
GRANTS = [f'path "af/data/operator-hosts/{HOST}" {{ capabilities = ["read"] }}',
          'path "af/data/estate/proxmox" { capabilities = ["read"] }',
          'path "af/data/estate/cloudflare" { capabilities = ["read"] }']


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
        for name in ("dev_worker_codex_router_enabled", "dev_worker_codex_local_models_enabled", "dev_worker_enable_openbao",
                     "dev_worker_enable_ttyd", "dev_worker_enable_cloudflared", "dev_worker_enable_dashboard",
                     "dev_worker_enable_jobs", "dev_worker_enable_herdr", "dev_worker_enable_restic",
                     "dev_worker_enable_password_auth"):
            self.assertIs(GROUP_VARS[name], False, name)
        self.assertEqual(GROUP_VARS["dev_worker_admin_user"], GROUP_VARS["dev_worker_agent_user"])
        self.assertNotIn("dev_worker_enabled", GROUP_VARS)


class Policy(unittest.TestCase):
    script = provision_script()

    def block(self):
        m = re.search(r'(?ms)^host=dev-operator\nbao policy write "\$host" - <<EOF\n(.*?)\nEOF\n'
                      r'bao write "auth/approle/role/\$\{host\}" \\\n(.*?)\n\n', self.script)
        self.assertIsNotNone(m, "the dev-operator block is not in the Job's script")
        return m.group(1).replace("${host}", HOST).splitlines(), m.group(2)

    def test_the_policy_is_exactly_three_reads(self):
        grants, _ = self.block()
        self.assertEqual(grants, GRANTS)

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
        self.assertEqual(fields, {"gitea_pat", "kubeconfig", "talosconfig", "sops_age_key", "pve_ssh_private_key"})
        self.assertEqual(DEFAULTS["dev_operator_gitea_user"], "workstation-bot")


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
