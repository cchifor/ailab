"""The KVM runner label (relay VM-per-agent provider plan, stage S18c): what must stay true in the files.

One runner carries a label for the agent VM image build. The role checks that runner's /dev/kvm before the
label is declared and installs a helper that passes the device into a job container
(ansible/roles/gitea_runner, gitea_runner_kvm_*; docs/runbooks/relay-agent-vm-kvm-runner.md). Read here,
offline:
  - the switch is off and the label is empty in the role defaults, and no group_vars sets either (a group
    would turn it on for a whole pool);
  - at most one runner's host_vars turns it on, and that runner names a well-formed label of its own and
    states the owner's decision, gitea_runner_kvm_isolation, which has no default: `dedicated` (the runner
    declares the KVM label and no other, so not the pool label) or `shared-unsigned` (the label beside the
    pool's, the plan's fallback); no runner declares a KVM label with the switch off;
  - in the role, every KVM task comes before config.yaml is written, the runner user's only supplementary
    group is docker, and nothing gives the job containers of a docker-schema label more than the default;
  - the probe workflow starts by hand only, and its KVM job cannot fall back to the pool label.
Fixture cases prove each check fails when the files say otherwise.
"""

import pathlib
import re
import unittest

import jinja2
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible/roles/gitea_runner"
PROBE = REPO / ".gitea/workflows/relay-kvm-runner-probe.yaml"
GROUP_FILES = ("gitea_runners.yml", "cloud_gitea_runners.yml", "github_runners.yml")
LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
CONFIG_TASK = "Lay down act_runner config.yaml (labels, capacity, host-mode, cache)"
KVM_KEYS = ("gitea_runner_kvm_enabled", "gitea_runner_kvm_label", "gitea_runner_kvm_isolation")
ISOLATION = ("dedicated", "shared-unsigned")


def load(path):
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def default_problems(defaults):
    out = []
    if defaults.get("gitea_runner_kvm_enabled") is not False:
        out.append("role default gitea_runner_kvm_enabled is not false")
    if defaults.get("gitea_runner_kvm_label") != "":
        out.append("role default gitea_runner_kvm_label is not empty")
    if not re.fullmatch(r"/usr/local/bin/[a-z0-9][a-z0-9-]*", str(defaults.get("gitea_runner_kvm_run_bin", ""))):
        out.append("gitea_runner_kvm_run_bin is not a plain name under /usr/local/bin")
    if "gitea_runner_kvm_isolation" in defaults:
        out.append("gitea_runner_kvm_isolation has a default: it is the owner's decision, per host")
    return out


def group_problems(groups):
    """groups: {file name: vars}. No group may set the switch or the label."""
    return [f"{name} sets {k}: per host only" for name, v in sorted(groups.items()) for k in KVM_KEYS if k in v]


def host_problems(defaults, hosts):
    """hosts: {file name: host vars}. The role's own asserts, read from the files, plus "one runner"."""
    out, enabled = [], []
    pool = defaults.get("gitea_runner_label")
    for name, hv in sorted(hosts.items()):
        v = {**defaults, **hv}
        label, extra = v.get("gitea_runner_kvm_label"), v.get("gitea_runner_extra_labels") or []
        own, isolation = v.get("gitea_runner_label"), v.get("gitea_runner_kvm_isolation")
        if v.get("gitea_runner_kvm_enabled") is True:
            enabled.append(name)
            if not isinstance(label, str) or not LABEL_RE.match(label):
                out.append(f"{name}: KVM is on but gitea_runner_kvm_label is not a plain label name: {label!r}")
            if label == pool:
                out.append(f"{name}: the KVM label is the pool label")
            if isolation not in ISOLATION:
                out.append(f"{name}: KVM is on but gitea_runner_kvm_isolation is {isolation!r}, not one of {ISOLATION}"
                           " (the owner's decision; it has no default)")
            elif isolation == "dedicated":
                # The runner declares gitea_runner_label and the extra labels: only the KVM label may be there.
                if own != label or extra:
                    out.append(f"{name}: a dedicated KVM runner declares only the KVM label, but gitea_runner_label "
                               f"is {own!r} and gitea_runner_extra_labels is {extra}")
            else:
                if label not in extra:
                    out.append(f"{name}: KVM is on but {label!r} is not in gitea_runner_extra_labels {extra}")
                if own != pool:
                    out.append(f"{name}: a shared KVM runner keeps the pool label, but gitea_runner_label is {own!r}")
            if int(v.get("gitea_runner_capacity", 1)) != 1:
                out.append(f"{name}: KVM is on with capacity {v.get('gitea_runner_capacity')}")
        elif v.get("gitea_runner_kvm_enabled") is not False:
            out.append(f"{name}: gitea_runner_kvm_enabled is not a YAML boolean")
        elif label and (label in extra or label == own):
            out.append(f"{name}: declares the KVM label {label!r} with gitea_runner_kvm_enabled off")
        elif "gitea_runner_kvm_isolation" in hv:
            out.append(f"{name}: sets gitea_runner_kvm_isolation with gitea_runner_kvm_enabled off")
    if len(enabled) > 1:
        out.append(f"more than one runner has KVM on: {enabled}")
    return out


def task_problems(tasks):
    """tasks: the role's tasks/main.yml as a list."""
    out = []
    names = [t.get("name", "") for t in tasks]
    if CONFIG_TASK not in names:
        return [f"task not found: {CONFIG_TASK!r}"]
    cfg = names.index(CONFIG_TASK)
    kvm = [i for i, t in enumerate(tasks) if "gitea_runner_kvm" in yaml.safe_dump(t)]
    if not kvm:
        out.append("no KVM task in the role")
    late = [names[i] for i in kvm if i > cfg]
    if late:
        out.append(f"KVM tasks after config.yaml is written: {late}")
    # The owner's decision is asked for, and each answer has its label assert.
    text = yaml.safe_dump(tasks)
    if "gitea_runner_kvm_isolation is defined" not in text:
        out.append("no task requires gitea_runner_kvm_isolation to be set where KVM is on")
    dedicated = [t for t in tasks if "== 'dedicated'" in str(t.get("when", ""))]
    wanted = {"gitea_runner_label == gitea_runner_kvm_label", "gitea_runner_extra_labels | length == 0"}
    if len(dedicated) != 1 or not wanted <= set((dedicated[0].get("ansible.builtin.assert") or {}).get("that") or []):
        out.append("no assert that a dedicated KVM runner declares the KVM label and no other (so not the pool label)")
    shared = [t for t in tasks if "== 'shared-unsigned'" in str(t.get("when", ""))]
    if len(shared) != 1 or "gitea_runner_kvm_label in gitea_runner_extra_labels" not in (
            (shared[0].get("ansible.builtin.assert") or {}).get("that") or []):
        out.append("no assert that a shared KVM runner lists the KVM label in its extra labels")
    for t in tasks:
        user = t.get("ansible.builtin.user")
        if user is not None and user.get("groups") != ["docker"]:
            out.append(f"task {t.get('name')!r} sets the runner user's groups to {user.get('groups')}")
        if "ansible.builtin.group" in t and "kvm" in yaml.safe_dump(t):
            out.append(f"task {t.get('name')!r} manages a kvm group")
    removal = [t for t in tasks if t.get("ansible.builtin.file", {}).get("state") == "absent"
               and "gitea_runner_kvm_run_bin" in str(t["ansible.builtin.file"].get("path"))]
    if len(removal) != 1 or "not" not in str(removal[0].get("when", "")):
        out.append("the helper is not removed where KVM is off (one `file: state=absent` task, `when: not ...`)")
    return out


def render_config(v):
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["bool"] = lambda x: x if isinstance(x, bool) else str(x).lower() in ("1", "true", "yes", "on")
    env.filters["ternary"] = lambda x, a, b: a if x else b
    return yaml.safe_load(env.from_string((ROLE / "templates/config.yaml.j2").read_text(encoding="utf-8")).render(**v))


def config_problems(cfg):
    out = []
    labels = cfg["runner"]["labels"]
    if any(not str(x).endswith(":host") for x in labels):
        out.append(f"a label is not host-mode: {labels}")
    c = cfg.get("container") or {}
    if c.get("privileged") is not False or c.get("options") not in ("", None) or c.get("valid_volumes") not in ([], None):
        out.append(f"the container section gives docker-schema jobs more than the default: {c}")
    return out


def probe_problems(wf):
    out = []
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads the key `on` as the boolean true
    if not isinstance(on, dict) or list(on) != ["workflow_dispatch"]:
        out.append(f"the probe must start by hand only (workflow_dispatch); got {on!r}")
    runs_on = str(((wf.get("jobs") or {}).get("kvm-label") or {}).get("runs-on", ""))
    if "vars.RELAY_KVM_RUNNER_LABEL" not in runs_on:
        out.append(f"kvm-label does not read RELAY_KVM_RUNNER_LABEL: {runs_on!r}")
    if "RUNNER_LABEL ||" in runs_on.replace("RELAY_KVM_RUNNER_LABEL", "") or "self-hosted" in runs_on or "ubuntu-latest" in runs_on:
        out.append(f"kvm-label can fall back to a pool label: {runs_on!r}")
    return out


class TheFiles(unittest.TestCase):
    def setUp(self):
        self.defaults = load(ROLE / "defaults/main.yml")
        self.tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))

    def test_defaults(self):
        self.assertEqual(default_problems(self.defaults), [])

    def test_groups(self):
        groups = {g: load(REPO / "ansible/group_vars" / g) for g in GROUP_FILES}
        self.assertEqual(group_problems(groups), [])

    def test_hosts(self):
        hosts = {f.name: load(f) for f in sorted((REPO / "ansible/host_vars").glob("*.yml"))}
        self.assertTrue(any(n.startswith("ci-runner-") for n in hosts))
        self.assertEqual(host_problems(self.defaults, hosts), [])

    def test_tasks(self):
        self.assertEqual(task_problems(self.tasks), [])

    def test_config_template(self):
        v = {**self.defaults, "gitea_runner_extra_labels": ["workbricks-pr", "some-kvm-label"]}
        cfg = render_config(v)
        self.assertEqual(config_problems(cfg), [])
        self.assertIn("some-kvm-label:host", cfg["runner"]["labels"])

    def test_a_dedicated_runner_declares_the_kvm_label_and_not_the_pool_label(self):
        # What `dedicated` asks of host_vars, rendered through the real template: one label, the KVM one.
        v = {**self.defaults, "gitea_runner_label": "some-kvm-label", "gitea_runner_extra_labels": []}
        cfg = render_config(v)
        self.assertEqual(["some-kvm-label:host"], cfg["runner"]["labels"])
        self.assertNotIn(f"{self.defaults['gitea_runner_label']}:host", cfg["runner"]["labels"])

    def test_the_runbook_states_the_owner_decision_and_what_each_answer_means(self):
        text = (REPO / "docs/runbooks/relay-agent-vm-kvm-runner.md").read_text(encoding="utf-8")
        for phrase in ("## The owner's decision", "gitea_runner_kvm_isolation", "`dedicated`", "`shared-unsigned`",
                       "UNSIGNED", "S22 to S26", "repository scope", "before S18a merges",
                       "## Preconditions", "## Apply", "## Rollback", "## Read-back"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        # The fallback is a choice that is made or not, never the result of a run still to come.
        for stale in ("The negative\nrun in [Read-back](#read-back) decides it", "Until one of those is decided"):
            self.assertNotIn(stale, text)

    def test_helper_is_shipped_and_tested_in_ci(self):
        self.assertTrue((ROLE / "files/gitea-runner-kvm-run.sh").is_file())
        ci = (REPO / ".gitea/workflows/runner-scripts.yaml").read_text(encoding="utf-8")
        self.assertIn("ansible/roles/gitea_runner/tests/test-kvm-run.sh", ci)

    def test_probe_workflow(self):
        self.assertEqual(probe_problems(yaml.safe_load(PROBE.read_text(encoding="utf-8"))), [])


class TheChecksCanFail(unittest.TestCase):
    D = {"gitea_runner_kvm_enabled": False, "gitea_runner_kvm_label": "", "gitea_runner_label": "self-hosted-hv",
         "gitea_runner_extra_labels": [], "gitea_runner_capacity": 1,
         "gitea_runner_kvm_run_bin": "/usr/local/bin/gitea-runner-kvm-run"}
    ON = {"gitea_runner_kvm_enabled": True, "gitea_runner_kvm_label": "k", "gitea_runner_extra_labels": ["workbricks-pr", "k"],
          "gitea_runner_kvm_isolation": "shared-unsigned"}
    DEDICATED = {"gitea_runner_kvm_enabled": True, "gitea_runner_kvm_label": "k", "gitea_runner_label": "k",
                 "gitea_runner_extra_labels": [], "gitea_runner_kvm_isolation": "dedicated"}

    def test_defaults(self):
        self.assertEqual(default_problems(self.D), [])
        self.assertTrue(default_problems({**self.D, "gitea_runner_kvm_enabled": True}))
        self.assertTrue(default_problems({**self.D, "gitea_runner_kvm_label": "k"}))
        self.assertTrue(default_problems({**self.D, "gitea_runner_kvm_run_bin": "/"}))
        self.assertTrue(default_problems({**self.D, "gitea_runner_kvm_isolation": "shared-unsigned"}))

    def test_groups(self):
        self.assertEqual(group_problems({"g.yml": {"x": 1}}), [])
        self.assertTrue(group_problems({"g.yml": {"gitea_runner_kvm_enabled": True}}))
        self.assertTrue(group_problems({"g.yml": {"gitea_runner_kvm_label": "k"}}))
        self.assertTrue(group_problems({"g.yml": {"gitea_runner_kvm_isolation": "dedicated"}}))

    def test_hosts(self):
        self.assertEqual(host_problems(self.D, {"a.yml": self.ON, "b.yml": {}}), [])
        self.assertTrue(host_problems(self.D, {"a.yml": self.ON, "b.yml": self.ON}))                      # two runners
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_extra_labels": []}}))    # not declared
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_kvm_label": ""}}))       # no name
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_kvm_label": "K_1"}}))    # bad shape
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_capacity": 2}}))
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_kvm_enabled": False}}))  # label, no switch
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_kvm_enabled": "yes"}}))
        # The owner's decision: required, one of two, and each with its labels.
        undecided = {k: v for k, v in self.ON.items() if k != "gitea_runner_kvm_isolation"}
        self.assertTrue(host_problems(self.D, {"a.yml": undecided}))
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_kvm_isolation": "pool"}}))
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.ON, "gitea_runner_label": "k"}}))          # shared, pool label gone
        self.assertEqual(host_problems(self.D, {"a.yml": self.DEDICATED, "b.yml": {}}), [])
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.DEDICATED, "gitea_runner_label": "self-hosted-hv"}}))  # pool label declared
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.DEDICATED, "gitea_runner_extra_labels": ["workbricks-pr"]}}))
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.DEDICATED, "gitea_runner_extra_labels": ["k"]}}))
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.DEDICATED, "gitea_runner_kvm_label": "self-hosted-hv",
                                                         "gitea_runner_label": "self-hosted-hv"}}))        # the pool label as KVM label
        self.assertTrue(host_problems(self.D, {"a.yml": {**self.DEDICATED, "gitea_runner_kvm_enabled": False}}))  # label live, no switch
        self.assertTrue(host_problems(self.D, {"a.yml": {"gitea_runner_kvm_isolation": "dedicated"}}))     # a decision with nothing on

    def test_tasks(self):
        cfg = {"name": CONFIG_TASK, "ansible.builtin.template": {}}
        kvm = {"name": "k", "ansible.builtin.assert": {"that": ["gitea_runner_kvm_label is string",
                                                                 "gitea_runner_kvm_isolation is defined"]}}
        ded = {"name": "d", "when": ["gitea_runner_kvm_enabled | bool", "gitea_runner_kvm_isolation | default('') == 'dedicated'"],
               "ansible.builtin.assert": {"that": ["gitea_runner_label == gitea_runner_kvm_label",
                                                   "gitea_runner_extra_labels | length == 0"]}}
        shr = {"name": "s", "when": ["gitea_runner_kvm_enabled | bool", "gitea_runner_kvm_isolation | default('') == 'shared-unsigned'"],
               "ansible.builtin.assert": {"that": ["gitea_runner_kvm_label in gitea_runner_extra_labels"]}}
        rm = {"name": "rm", "ansible.builtin.file": {"path": "{{ gitea_runner_kvm_run_bin }}", "state": "absent"},
              "when": "not (gitea_runner_kvm_enabled | bool)"}
        user = {"name": "u", "ansible.builtin.user": {"groups": ["docker"]}}
        good = [user, kvm, ded, shr, rm, cfg]
        self.assertEqual(task_problems(good), [])
        self.assertTrue(task_problems([user, ded, shr, rm, cfg, kvm]))                                     # after config
        self.assertTrue(task_problems([{"name": "u", "ansible.builtin.user": {"groups": ["docker", "kvm"]}}, kvm, ded, shr, rm, cfg]))
        self.assertTrue(task_problems([user, kvm, ded, shr, cfg]))                                         # never removed
        self.assertTrue(task_problems([user, kvm, ded, shr, {**rm, "when": "gitea_runner_kvm_enabled | bool"}, cfg]))
        self.assertTrue(task_problems([user, kvm, ded, shr, rm]))                                          # no config task
        # The owner's decision: not asked for; the dedicated assert missing, or one that still admits the
        # pool label; the shared assert missing.
        undecided = {"name": "k", "ansible.builtin.assert": {"that": ["gitea_runner_kvm_label is string"]}}
        self.assertTrue(task_problems([user, undecided, ded, shr, rm, cfg]))
        self.assertTrue(task_problems([user, kvm, shr, rm, cfg]))
        weak = {**ded, "ansible.builtin.assert": {"that": ["gitea_runner_kvm_label in gitea_runner_extra_labels"]}}
        self.assertTrue(task_problems([user, kvm, weak, shr, rm, cfg]))
        self.assertTrue(task_problems([user, kvm, ded, rm, cfg]))

    def test_config(self):
        good = {"runner": {"labels": ["a:host", "k:host"]}, "container": {"privileged": False, "options": "", "valid_volumes": []}}
        self.assertEqual(config_problems(good), [])
        self.assertTrue(config_problems({**good, "runner": {"labels": ["a:host", "k:docker://ubuntu:24.04"]}}))
        self.assertTrue(config_problems({**good, "container": {"privileged": True, "options": ""}}))
        self.assertTrue(config_problems({**good, "container": {"privileged": False, "options": "--device /dev/kvm"}}))

    def test_probe(self):
        good = {"on": {"workflow_dispatch": None},
                "jobs": {"kvm-label": {"runs-on": "${{ vars.RELAY_KVM_RUNNER_LABEL || 'relay-kvm-runner-label-unset' }}"}}}
        self.assertEqual(probe_problems(good), [])
        self.assertTrue(probe_problems({**good, "on": {"workflow_dispatch": None, "pull_request": None}}))
        self.assertTrue(probe_problems({**good, "jobs": {"kvm-label": {"runs-on": "${{ vars.RUNNER_LABEL || 'self-hosted-hv' }}"}}}))
        self.assertTrue(probe_problems({**good, "jobs": {"kvm-label": {"runs-on": "${{ vars.RELAY_KVM_RUNNER_LABEL || 'self-hosted-hv' }}"}}}))


if __name__ == "__main__":
    unittest.main()
