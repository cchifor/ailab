"""HostNetworkChange: the notice before, and the report after, a change of a Proxmox host's network (relay#1051).

No program of the Relay agent VM automation sends a notice anywhere. A host, or the applier's notice Job, writes a
metric; host-network-change-rules.yaml makes one alert of it, severity `info`; Alertmanager delivers it to its receiver
`ntfy`. Every other info alert is dropped, and Alertmanager's default inhibitions would mute this one on a quiet day.
So "the alert exists" proves nothing: this module takes the labels the alert REALLY carries (the exp_labels of the
rule's own promtool fixtures, which scripts/rules-lint.sh runs) through the COMMITTED routes and inhibitions.

    python3 -m unittest scripts.tests.test_relay_agent_network_change_alert -v

Offline: files only. The routing half of the evaluator below is held to amtool's answers by every case with ONE receiver in
alertmanager-routes.test.txt, which scripts/alertmanager-routes-lint.sh gives to amtool on every pull request. A case with
two receivers is amtool's alone: it takes a route that goes on (`continue`), and the evaluator refuses such a one. amtool
knows no inhibition; the evaluator's half for that follows Alertmanager's documentation: a target is muted while an
alert that matches the source matchers fires with the same values of the `equal` labels.

What this cannot show: that ntfy hands the message to anybody. AlertmanagerFailedToSendAlerts is for that.
"""
import copy
import importlib.util
import re
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MONITORING = ROOT / "kubernetes/apps/infrastructure/monitoring"
STACK = MONITORING / "kube-prometheus-stack.yaml"
RULES = MONITORING / "host-network-change-rules.yaml"
FIXTURES = MONITORING / "host-network-change-rules.test.yaml"
ROUTE_CASES = MONITORING / "alertmanager-routes.test.txt"
HOST_PULL = ROOT / "ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py"
VM_JOB = ROOT / "kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py"
ALERT = "HostNetworkChange"
MATCHER = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*"(.*)"\s*$')


sys.path.insert(0, str(VM_JOB.parent))  # the job driver imports its neighbour


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def values():
    return load(STACK)["spec"]["values"]


def config():
    return values()["alertmanager"]["config"]


def matches(matchers, labels):
    """True when LABELS satisfy every one of MATCHERS. A matcher this cannot read is an error, never a yes or a no."""
    for text in matchers:
        parsed = MATCHER.match(text)
        if not parsed:
            raise AssertionError(f"a matcher this test cannot read: {text!r}")
        name, operator, wanted = parsed.groups()
        have = labels.get(name, "")
        holds = {"=": have == wanted, "!=": have != wanted,
                 "=~": re.fullmatch(wanted, have) is not None, "!~": re.fullmatch(wanted, have) is None}[operator]
        if not holds:
            return False
    return True


def route_of(tree, labels):
    """The node LABELS end at: the first child that matches, depth first. A matching child with `continue` or with hours
    (`active_time_intervals`) is refused: HostNetworkChange reaches none."""
    unknown = set(tree) - {"receiver", "group_by", "group_wait", "group_interval", "repeat_interval", "routes", "matchers"}
    if unknown:
        raise AssertionError(f"a route field this test does not know: {sorted(unknown)}")
    for child in tree.get("routes", []):
        if matches(child["matchers"], labels):
            inherited = {key: tree[key] for key in ("receiver", "group_by", "group_wait", "group_interval",
                                                    "repeat_interval") if key in tree}
            return route_of({**inherited, **child}, labels)
    return tree


def muted_by(rules, target, firing):
    """The inhibit rules that mute TARGET while FIRING fire."""
    found = []
    for rule in rules:
        if not matches(rule["target_matchers"], target):
            continue
        for source in firing:
            same = all(source.get(name, "") == target.get(name, "") for name in rule.get("equal", []))
            if matches(rule.get("source_matchers", []), source) and same:
                found.append(rule)
                break
    return found


def delivered():
    """The label sets the alert is really delivered with: every exp_labels of the rule's own fixtures."""
    found = {}
    for test in load(FIXTURES)["tests"]:
        for case in test["alert_rule_test"]:
            for alert in case["exp_alerts"]:
                labels = {"alertname": case["alertname"], **alert["exp_labels"]}
                found[(labels["tier"], labels["phase"], labels.get("outcome", ""))] = labels
    return found


def route_cases():
    """[(receiver, labels)] of the cases amtool runs."""
    found = []
    for line in ROUTE_CASES.read_text(encoding="utf-8").splitlines():
        cells = [] if line.startswith("#") else line.split()
        if len(cells) < 2 or not all("=" in cell for cell in cells[1:]):
            continue
        found.append((cells[0], dict(cell.split("=", 1) for cell in cells[1:])))
    return found


class TheEvaluator(unittest.TestCase):
    """The routes as read here give amtool's answers."""

    def test_it_agrees_with_every_case_of_one_receiver(self):
        cases = [(receiver, labels) for receiver, labels in route_cases() if receiver in ("ntfy", "ntfy-low", "null")]
        self.assertGreater(len(cases), 40)
        left = [(receiver, labels["alertname"]) for receiver, labels in route_cases() if (receiver, labels) not in cases]
        self.assertEqual([row for row in left if "," not in row[0] or row[1] == ALERT], [], "only a case with two receivers is left out")
        for receiver, labels in cases:
            with self.subTest(labels=labels):
                self.assertEqual(receiver, route_of(config()["route"], labels)["receiver"])

    def test_a_matcher_it_cannot_read_is_an_error(self):
        with self.assertRaises(AssertionError):
            matches(["severity=info"], {"severity": "info"})
        with self.assertRaises(AssertionError):
            route_of({"receiver": "x", "continue": True}, {})


class Delivery(unittest.TestCase):
    def test_the_fixtures_show_the_alert_of_both_tiers_before_and_after(self):
        self.assertEqual({("host", "before", ""), ("host", "after", "applied"), ("host", "after", "failed"),
                          ("host", "after", "withdrawn"), ("api", "before", ""), ("api", "after", "")}, set(delivered()))
        for labels in delivered().values():
            self.assertEqual((ALERT, "info"), (labels["alertname"], labels["severity"]))
            self.assertTrue(labels["change_id"])

    def test_every_one_reaches_the_receiver_ntfy(self):
        receivers = {receiver["name"]: receiver for receiver in config()["receivers"]}
        self.assertEqual(1, len(receivers["ntfy"]["webhook_configs"]))
        for key, labels in delivered().items():
            with self.subTest(alert=key):
                self.assertEqual("ntfy", route_of(config()["route"], labels)["receiver"])

    def test_without_its_route_it_would_be_dropped(self):
        """The change of the routing is needed: with the routes as they were, an info alert ends at `null`."""
        route = copy.deepcopy(config()["route"])
        own = [child for child in route["routes"] if any(ALERT in matcher for matcher in child["matchers"])]
        self.assertEqual(1, len(own), "one route for the notice, and it names nothing else")
        self.assertEqual(['severity = "info"', f'alertname = "{ALERT}"'], own[0]["matchers"])
        route["routes"].remove(own[0])
        for labels in delivered().values():
            self.assertEqual("null", route_of(route, labels)["receiver"])

    def test_the_route_carries_no_other_alert(self):
        for labels in ({"alertname": "AiNodeNvmeWearHigh", "severity": "info", "namespace": "monitoring"},
                       {"alertname": f"{ALERT}X", "severity": "info"}, {"alertname": f"X{ALERT}", "severity": "info"}):
            self.assertEqual("null", route_of(config()["route"], labels)["receiver"], labels)

    def test_nothing_mutes_it(self):
        """InfoInhibitor fires in every namespace that has an info alert and no warning, so on a quiet day it would mute
        exactly this one. Neither it nor any warning or critical alert of the same namespace does."""
        for key, labels in delivered().items():
            place = {name: labels[name] for name in ("namespace", "job", "instance") if name in labels}
            around = [{"alertname": "InfoInhibitor", "severity": "none", **place},
                      {"alertname": "KubeJobFailed", "severity": "warning", **place},
                      {"alertname": "TargetDown", "severity": "critical", **place},
                      {"alertname": "CloudlabAsleep", "severity": "none"},
                      {"alertname": "Watchdog", "severity": "none", "namespace": "monitoring"}]
            with self.subTest(alert=key):
                self.assertEqual([], muted_by(config()["inhibit_rules"], labels, around))

    def test_the_default_inhibition_would_mute_it_and_still_mutes_the_others(self):
        labels = delivered()[("host", "before", "")]
        inhibitor = [{"alertname": "InfoInhibitor", "severity": "none", "namespace": labels["namespace"]}]
        rules = copy.deepcopy(config()["inhibit_rules"])
        other = {**labels, "alertname": "CPUThrottlingHigh"}
        self.assertEqual(1, len(muted_by(rules, other, inhibitor)), "the exception is for this one name")
        exception = f'alertname != "{ALERT}"'
        for rule in rules:
            if exception in rule["target_matchers"]:
                rule["target_matchers"].remove(exception)
        self.assertEqual(1, len(muted_by(rules, labels, inhibitor)), "without the exception the notice is muted")

    def test_no_other_rule_file_uses_the_name(self):
        """A warning of the same name in the same namespace would mute the notice (inhibit rule 2)."""
        users = [path.name for path in sorted((ROOT / "kubernetes").rglob("*.yaml"))
                 if re.search(rf"^\s*- alert: {ALERT}\s*$", path.read_text(encoding="utf-8"), re.M)]
        self.assertEqual([RULES.name], users)

    def test_a_notice_is_a_message_of_its_own(self):
        """Grouped by change and phase: it never waits for another change's group_interval (5 minutes)."""
        for labels in delivered().values():
            self.assertEqual(["alertname", "change_id", "phase"], route_of(config()["route"], labels)["group_by"])

    def test_amtool_runs_the_same_label_names(self):
        """The cases of alertmanager-routes.test.txt carry the label names the fixtures show, so amtool judges the alert
        as it is delivered and not an older shape of it."""
        have = {frozenset(labels) for _, labels in route_cases() if labels.get("alertname") == ALERT}
        want = {frozenset(labels) for labels in delivered().values()}
        self.assertEqual(want, have)


class Timing(unittest.TestCase):
    """Ten minutes' notice counts from when the message can have been delivered."""

    @staticmethod
    def seconds(text):
        amount, unit = re.fullmatch(r"(\d+)(s|m)", text).groups()
        return int(amount) * {"s": 1, "m": 60}[unit]

    def test_the_host_waits_for_scrape_evaluation_and_group_wait_first(self):
        route = route_of(config()["route"], delivered()[("host", "before", "")])
        monitors = [doc for doc in yaml.safe_load_all((MONITORING / "proxmox-node.yaml").read_text(encoding="utf-8"))
                    if doc and doc["kind"] == "ServiceMonitor"]
        self.assertEqual(1, len(monitors))
        spec = values()["prometheus"]["prometheusSpec"]
        self.assertNotIn("evaluationInterval", spec, "the chart's default, 30 s, is what the lead counts with")
        for rule in load(RULES)["spec"]["groups"]:
            self.assertNotIn("interval", rule, "the rule is evaluated at the default interval")
            for alert in rule["rules"]:
                self.assertNotIn("for", alert, "a notice that waits is minutes of the notice lost")
        way = self.seconds(monitors[0]["spec"]["endpoints"][0]["interval"]) + 30 + self.seconds(route["group_wait"])
        host = module(HOST_PULL, "relay_agent_host_pull_for_alert_test")
        self.assertGreaterEqual(host.ALERT_LEAD_S, 2 * way)
        self.assertEqual(10, host.MIN_NOTICE_MINUTES)

    def test_the_job_waits_for_group_wait_after_it_saw_the_alert_firing(self):
        route = route_of(config()["route"], delivered()[("api", "before", "")])
        job = module(VM_JOB, "relay_agent_vm_job_for_alert_test")
        self.assertGreaterEqual(job.DELIVERY_SECONDS, 2 * self.seconds(route["group_wait"]))


class Producers(unittest.TestCase):
    """The rule reads what the two producers write, letter by letter."""

    def setUp(self):
        self.rules = [rule for group in load(RULES)["spec"]["groups"] for rule in group["rules"]]
        self.job = module(VM_JOB, "relay_agent_vm_job_for_alert_test")
        self.host = module(HOST_PULL, "relay_agent_host_pull_for_alert_test")

    def rule(self, tier, phase):
        found = [rule for rule in self.rules if rule["labels"]["tier"] == tier and rule["labels"]["phase"] == phase]
        self.assertEqual(1, len(found), (tier, phase))
        return found[0]

    def test_one_name_one_severity(self):
        self.assertEqual(4, len(self.rules))
        self.assertEqual({(ALERT, "info")}, {(rule["alert"], rule["labels"]["severity"]) for rule in self.rules})
        self.assertEqual(ALERT, self.job.CHANGE_ALERT)

    def test_the_host_metric(self):
        for phase in ("before", "after"):
            expr = self.rule("host", phase)["expr"]
            self.assertIn(f'{self.host.CHANGE_METRIC}{{job="proxmox-node", phase="{phase}"}}', expr)
        self.assertRegex(self.host.CHANGE_FILE, r"^[a-z_]+\.prom$")

    def test_the_label_of_the_config_map_is_exported_and_read(self):
        allowed = values()["kube-state-metrics"]["metricLabelsAllowlist"]
        self.assertEqual([f"configmaps=[{self.job.CHANGE_BEFORE},{self.job.CHANGE_AFTER},{self.job.IMAGE_STATE},{self.job.IMAGE_RELEASE},"
                          f"{self.job.IMAGE_UBUNTU},{self.job.IMAGE_AGE},{self.job.IMAGE_PACKAGES},{self.job.IMAGE_PACKAGES_AGE},"
                          f"{self.job.R0_PASSED}]"],
                         [entry for entry in allowed if entry.startswith("configmaps=")])
        for phase, label in (("before", self.job.CHANGE_BEFORE), ("after", self.job.CHANGE_AFTER)):
            exported = "label_" + re.sub(r"[^a-zA-Z0-9_]", "_", label)
            expr = self.rule("api", phase)["expr"]
            self.assertEqual(2, expr.count(exported), "it selects the label and copies it to change_id")
            self.assertIn('namespace="relay-agent-vm", configmap="relay-agent-change-notice"', expr)

    def test_the_job_asks_prometheus_for_this_alert(self):
        """The ten minutes of an SDN apply start only when this query has an answer."""
        source = VM_JOB.read_text(encoding="utf-8")
        self.assertIn('ALERTS{{alertname="{CHANGE_ALERT}",alertstate="firing",phase="before",tier="api",', source)

    def test_flux_applies_the_rule_file(self):
        listed = load(MONITORING / "kustomization.yaml")["resources"]
        self.assertEqual(1, listed.count(RULES.name))
        self.assertNotIn(FIXTURES.name, listed)


class NoHook(unittest.TestCase):
    """The operator's order of 2026-12-25: no notice hook, no null for one, no path for one, no prompt for one, and no
    address in any program."""

    TRACE = re.compile(r"notice[ _-]*hook|hook[ _-]?url|hook_host", re.I)
    # Another component with a relay-agent name (the dev-worker skill), and this module, which has to say the words.
    SKIP = ("relay_agent_skill", "relay-agent-skill", Path(__file__).name)
    # The producers and their Kubernetes objects: nothing here may name a place to send a message to.
    TARGET = re.compile(r"ntfy\.(?:sh|monitoring)|ailab-alerts|discord|slack|hooks?\.[a-z]", re.I)

    def files(self):
        patterns = ("docs/runbooks/relay-agent-*.md", "docs/network-plan.md", "ansible/relay-agent-*.yml",
                    "ansible/host_vars/ai-node*.yml", "ansible/roles/relay_agent_*/**/*", "scripts/*relay_agent_*",
                    "scripts/*relay-agent-*", "scripts/tests/*relay_agent_*", "scripts/tests/*relay-agent-*",
                    "kubernetes/apps/relay-agent-*/**/*", "kubernetes/infra/relay-agent-*/**/*",
                    "kubernetes/apps/clusters/ai/relay-agent-*", ".gitea/workflows/relay-agent-*",
                    "kubernetes/apps/infrastructure/monitoring/*.yaml")
        found = {path for pattern in patterns for path in ROOT.glob(pattern) if path.is_file()
                 and "__pycache__" not in path.parts and ".terraform" not in path.parts
                 and not any(word in path.as_posix() for word in self.SKIP)}
        self.assertGreater(len(found), 150)
        return sorted(found)

    def test_no_trace_of_it_is_left(self):
        left = []
        for path in self.files():
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if self.TRACE.search(line):
                    left.append(f"{path.relative_to(ROOT).as_posix()}:{number}: {line.strip()[:120]}")
        self.assertEqual([], left)

    def test_no_producer_names_a_place_to_send_to(self):
        for path in (HOST_PULL, VM_JOB, ROOT / "kubernetes/apps/relay-agent-jobs/change-notice-cronjob.yaml",
                     ROOT / "kubernetes/apps/relay-agent-jobs/networkpolicy.yaml",
                     ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml"):
            with self.subTest(path=path.name):
                self.assertIsNone(self.TARGET.search(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
