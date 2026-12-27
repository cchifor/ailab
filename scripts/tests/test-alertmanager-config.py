#!/usr/bin/env python3
"""test-alertmanager-config.py - the self-test of scripts/alertmanager-config.py. Stdlib only.

scripts/alertmanager-routes-lint.sh runs it before the amtool cases, so every rules-lint CI run does. The cutter
reads YAML by indentation, so its safety rests on refusing every form it cannot read exactly. Each REFUSE case
edits a copy of the real kube-prometheus-stack.yaml into a form that YAML, and so the chart, reads differently
from what the cutter checks, and asserts a non-zero exit with the expected reason. Each ACCEPT case is an edit
the cutter must cut exactly. Any miss, or an edit whose anchor is no longer in the file, fails the gate.

Two checks of the config itself are here too, because amtool knows no inhibition and no time. No other alert, InfoInhibitor
included, may mute HostNetworkChange, the one info alert that is delivered. Each MUTED case is an edit that check must see. What the
committed routes and inhibitions make of the labels the alert really carries is
scripts/tests/test_relay_agent_network_change_alert.py, which comes with the programs that raise it. And
RelayAgentSourceNotChecked and RelayAgentControllerStopped ring the phone by day only, while no other route has hours.
Each TIMED case is an edit that the second check must see.

Run: python3 scripts/tests/test-alertmanager-config.py
"""
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CUTTER = os.path.join(ROOT, "scripts", "alertmanager-config.py")
HELMRELEASE = os.path.join(ROOT, "kubernetes", "apps", "infrastructure", "monitoring", "kube-prometheus-stack.yaml")

SPEC = "      alertmanagerSpec:\n"
SPEC_BLOCK = re.compile(r"^      alertmanagerSpec:\n(?:        .*\n)+", re.M)
NULL = '          - name: "null"\n'
LOW = "          - name: ntfy-low\n            webhook_configs:\n"
GROUP_BY = "          group_by: ['alertname', 'namespace']\n"  # the root route's; a sub-route has one of its own
GROUP_WAIT = "          group_wait: 30s\n"


def after(anchor, text):
    return (anchor, anchor + text)


def before(anchor, text):
    return (anchor, text + anchor)


# (name, [(old, new)...], the reason the cutter must give). `old` is a string or a compiled pattern, and must
# occur exactly once.
REFUSE = [
    ("spec.valuesFrom overriding configSecret", [after("  interval: 1h\n", (
        "  valuesFrom:\n    - kind: ConfigMap\n      name: other-values\n"
        "      valuesKey: secret-name\n      targetPath: alertmanager.alertmanagerSpec.configSecret\n"))],
     "`valuesFrom` is set under spec"),
    ("spec.postRenderers", [after("  interval: 1h\n", (
        "  postRenderers:\n    - kustomize:\n        patches: []\n"))], "`postRenderers` is set under spec"),
    ("alertmanagerSpec as an inline mapping", [(SPEC_BLOCK, "      alertmanagerSpec: {useExistingSecret: true}\n")],
     "`alertmanagerSpec:` carries an inline value"),
    ("a quoted key under alertmanagerSpec", [after(SPEC, '        "useExistingSecret": true\n')],
     "not a plain `key:` line"),
    ("a spaced key under alertmanagerSpec", [after(SPEC, "        configSecret : other-secret\n")],
     "not a plain `key:` line"),
    ("useExistingSecret: true", [after(SPEC, "        useExistingSecret: true\n")], "`useExistingSecret` is set"),
    ("useExistingSecret: false (refused whatever its value)", [after(SPEC, "        useExistingSecret: false\n")],
     "`useExistingSecret` is set"),
    ("configSecret", [after(SPEC, "        configSecret: other-secret\n")], "`configSecret` is set"),
    ("alertmanagerConfiguration", [after(SPEC, "        alertmanagerConfiguration:\n          name: x\n")],
     "`alertmanagerConfiguration` is set"),
    ("stringConfig", [before(SPEC, '      stringConfig: "route: {}"\n')], "`stringConfig` is set"),
    ("tplConfig", [before(SPEC, "      tplConfig: true\n")], "`tplConfig` is set"),
    ("a quoted key under alertmanager", [before(SPEC, '      "stringConfig": "route: {}"\n')],
     "not a plain `key:` line"),
    ("a quoted config key under alertmanager", [before(SPEC, '      "config": {}\n')], "not a plain `key:` line"),
    ("a second config", [before(SPEC, "      config: {}\n")], "expected exactly one `config:`"),
    ("a quoted key under spec.values", [("\n    alertmanager:\n", '\n    "alertmanager": {}\n    alertmanager:\n')],
     "not a plain `key:` line"),
    ("a quoted key at column 0", [("\nspec:\n", '\n"spec": {}\nspec:\n')], "at column 0 is not a plain `key:`"),
    ("a second document", [("\nspec:\n", "\n---\napiVersion: v1\nkind: ConfigMap\nspec:\n")],
     "a YAML document marker"),
    ("a comment left of the block, mid-block", [before(GROUP_BY, "      # mid-block\n")], "indented left of it"),
    ("a flow-style webhook on the null receiver",
     [after(NULL, '            webhook_configs: [{url: "http://example.test/alerts"}]\n')],
     "`webhook_configs` carries an inline value"),
    ("another integration on the null receiver",
     [after(NULL, "            email_configs:\n              - to: someone@example.test\n")],
     "`email_configs` is not a receiver field"),
    ("a single-quoted receiver name", [(NULL, "          - name: 'null'\n")], "needs a plain or double-quoted"),
    ("an escaped double-quoted URL (YAML reads `\\/` as `/`)", [(
        "              - url: http://ntfy.monitoring.svc.cluster.local/ailab-alerts-low?template=ailab-alertmanager\n",
        '              - url: "http:\\/\\/ntfy.monitoring.svc.cluster.local/ailab-alerts-low?template=ailab-alertmanager"'
        "\n")],
     "needs a plain or double-quoted"),
    ("a second webhook on ntfy-low", [after(LOW, "              - url: http://example.test/extra\n")],
     "has 2 `url` values"),
    ("a merge key in a receiver", [after("          - name: ntfy-low\n", "            <<: {}\n")],
     "not a block `key: value`"),
    ("a mapping where the webhook list is expected", [(
        LOW + "              - url:", LOW + "              url: http://example.test/x\n              - url:")],
     "a mapping key where a `- ` list item is expected"),
]

# The route that puts all units of one cause into one message, as it must stand. amtool shows no grouping, and without this route
# the alert would still reach ntfy-low, by the root.
FLUX_ROUTE = ("            - receiver: ntfy-low\n"
              "              matchers: ['alertname = \"FluxUnitNotReady\"']\n"
              "              group_by: ['alertname']\n"
              "              group_wait: 15m\n"
              "              group_interval: 1h\n")

# (name, [(old, new)...], lines the cut config must contain exactly). Every case must also summarise the three
# receivers.
ACCEPT = [
    ("the file as it is", [], []),
    ("the route of FluxUnitNotReady, as one block", [(FLUX_ROUTE, FLUX_ROUTE)], []),  # its anchor is the check
    ("a header comment, then a leading `---`",
     [("apiVersion: helm.toolkit", "# yaml-language-server: $schema=https://example.test/s.json\n---\n"
                                   "apiVersion: helm.toolkit")], []),
    ("a comment line and a multi-line scalar whose continuation starts with `#`",
     [before(GROUP_BY, "          # kept comment\n"),
      after(GROUP_WAIT, '          x_note: "first line\n            # not a comment, a scalar line"\n')],
     ["  # kept comment", '    # not a comment, a scalar line"']),
    ("a whitespace-only line deeper than the block", [after(GROUP_WAIT, " " * 14 + "\n")], [" " * 6]),
]

# The rules of `inhibit_rules` that name InfoInhibitor, as they must stand in the cut config: the chart's two, the first
# with one matcher more. Compared as text, so another spelling of the same rule is refused and not misread.
EXCEPTION = ", 'alertname != \"HostNetworkChange\"'"
INFO_RULE = ("          - source_matchers: ['alertname = \"InfoInhibitor\"']\n"
             "            target_matchers: ['severity = \"info\"'" + EXCEPTION + "]\n"
             "            equal: [namespace]\n")
INFO_RULES = [[line.strip() for line in INFO_RULE.splitlines()],
              ["- target_matchers: ['alertname = \"InfoInhibitor\"']"]]

# The chart's two rules by severity. They compare `alertname` too, so an alert mutes only the lower ones of its own name.
SEVERITY_RULES = [f"          - source_matchers: ['severity = \"{source}\"']\n"
                  f"            target_matchers: ['severity {target}\"']\n"
                  "            equal: [namespace, alertname]\n"
                  for source, target in (("critical", '=~ "warning|info'), ("warning", '= "info'))]
# What a rule has to take in to mute the notice, and how a matcher is written.
NOTICE = {"alertname": "HostNetworkChange", "severity": "info"}
MATCHER = re.compile(r'(\w+)\s*(=~|!~|!=|=)\s*"([^"]*)"')

# (name, [(old, new)...]). The cutter cuts every one of them, and info_inhibition must object.
MUTED = [
    *((f"{what} mutes every lower one in its namespace", [(rule, rule.replace(", alertname", ""))])
      for what, rule in zip(("a critical alert", "a warning"), SEVERITY_RULES)),
    ("a new rule that names no severity", [before(INFO_RULE, "          - source_matchers: ['alertname = \"Another\"']\n"
                                                             "            target_matchers: ['namespace = \"monitoring\"']\n")]),
    ("the chart's default target matcher restored", [(EXCEPTION, "")]),
    ("the chart's default rule beside ours", [before(INFO_RULE, INFO_RULE.replace(EXCEPTION, ""))]),
    ("the exception widened to a pattern", [(EXCEPTION, ", 'alertname !~ \"Host.+\"'")]),
    ("the severity matcher dropped", [(INFO_RULE, INFO_RULE.replace("'severity = \"info\"', ", ""))]),
    ("the inhibition gone", [(INFO_RULE, "")]),
]

# The two routes of the alerts that wait for the day, and the hours of the second, as they must stand. Compared as text, as above.
DAY_ALERTS = ("RelayAgentSourceNotChecked", "RelayAgentControllerStopped")
DAY_MATCHER = "              matchers: ['alertname =~ \"" + "|".join(DAY_ALERTS) + "\"']\n"
DAY_HOURS = "              active_time_intervals: [daytime]\n"
STREAM_ROUTE = "            - receiver: ntfy-low\n" + DAY_MATCHER + "              continue: true\n"
DAY_ROUTE = "            - receiver: ntfy\n" + DAY_MATCHER + "              repeat_interval: 4h\n" + DAY_HOURS
DAYTIME = ("        time_intervals:\n"
           "          - name: daytime\n"
           "            time_intervals:\n"
           "              - times:\n"
           '                  - start_time: "06:00"\n'
           '                    end_time: "20:00"\n')
CRITICAL = "              matchers: ['severity = \"critical\"', 'alertname != \"DevWorkerDiskFilling\"']\n"

# (name, [(old, new)...]). The cutter cuts every one of them, and day_only must object.
TIMED = [
    ("the hours taken off the phone's route", [(DAY_HOURS, "")]),
    ("the hours made longer", [('end_time: "20:00"', 'end_time: "24:00"')]),
    ("a time zone added to the hours", [after(DAYTIME, "                location: Europe/London\n")]),
    ("a second range added to the hours", [after(DAYTIME, '                  - start_time: "22:00"\n'
                                                          '                    end_time: "24:00"\n')]),
    ("the operators' stream keeps the alert for itself", [(STREAM_ROUTE, STREAM_ROUTE.replace("true", "false"))]),
    ("the operators' stream has hours too", [after(STREAM_ROUTE, DAY_HOURS)]),
    *((f"{alert} named by an earlier route as well", [("SignalMissing|Ntfy", f"SignalMissing|{alert}|Ntfy")]) for alert in DAY_ALERTS),
    *((f"{what} without the second alert", [(route, route.replace("|" + DAY_ALERTS[1], ""))])
      for what, route in (("the operators' stream", STREAM_ROUTE), ("the phone's route", DAY_ROUTE))),
    ("the route of the critical alerts given hours", [after(CRITICAL, DAY_HOURS)]),
]


def mutes_the_notice(rule):
    """Whether RULE, its lines, can mute HostNetworkChange because of another alert: its target takes the notice in, and it does
    not compare `alertname`. What is not read here as a matcher or as `equal` leaves nothing out."""
    text = " ".join(rule)
    if re.search(r"\bequal: \[[^\]]*\balertname\b", text):
        return False
    target = re.search(r"\btarget_matchers:(.*?)(?=\b(?:source_matchers|equal):|$)", text)
    for label, sign, value in MATCHER.findall(target.group(1)) if target else []:
        same = re.fullmatch(value if "~" in sign else re.escape(value), NOTICE.get(label, ""))
        if label in NOTICE and bool(same) == sign.startswith("!"):
            return False
    return True


def info_inhibition(config):
    """What is wrong with the inhibitions of an info alert in CONFIG, the lines of a cut config: the InfoInhibitor rules are not
    as pinned, or another rule can mute the notice. None when nothing is."""
    rules = []
    for line in config[config.index("inhibit_rules:") + 1:]:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if not line.startswith("  "):
            break
        if line.startswith("  - "):
            rules.append([])
        rules[-1].append(text)
    found = [rule for rule in rules if any("InfoInhibitor" in text for text in rule)]
    if found != INFO_RULES:
        return f"the rules that name InfoInhibitor are {found}"
    loud = [rule for rule in rules if mutes_the_notice(rule)]
    return f"HostNetworkChange can be muted because of another alert: {loud}" if loud else None


def day_only(config):
    """What is wrong with the hours in CONFIG, the lines of a cut config; None when they are as pinned."""
    text = "".join(f"{line}\n" for line in config if line.strip() and not line.strip().startswith("#"))
    for what, block, end in ((f"the two routes of {' and '.join(DAY_ALERTS)}", STREAM_ROUTE + DAY_ROUTE, r"(?=    - |\S)"),
                             ("the hours `daytime`", DAYTIME, r"(?=\S)")):
        # `end`: the block stops where the next route or the next top-level key begins, so nothing was added to it.
        if len(re.findall(re.escape(re.sub(r"^ {8}", "", block, flags=re.M)) + end, text)) != 1:
            return f"{what} are not as pinned"
    for alert in DAY_ALERTS:
        if text.count(alert) != 2:
            return f"{alert} is named {text.count(alert)} times, expected in its two routes only"
    if text.count("time_interval") != 3:  # the one route's, and two in the block of the hours
        return "another route has hours, or there are other hours"
    return None


def apply(text, edits, name):
    for old, new in edits:
        if isinstance(old, re.Pattern):
            hits = len(old.findall(text))
            text = old.sub(new.replace("\\", "\\\\"), text)
        else:
            hits = text.count(old)
            text = text.replace(old, new)
        if hits != 1:
            sys.exit(f"test-alertmanager-config: case {name!r}: its anchor occurs {hits} times, expected once "
                     "(the HelmRelease changed; update the case)")
    return text


def cut(text, tmp):
    src, out, rcv = (os.path.join(tmp, f) for f in ("hr.yaml", "am.yaml", "receivers.txt"))
    for p in (out, rcv):
        if os.path.exists(p):
            os.remove(p)
    with open(src, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    run = subprocess.run([sys.executable, CUTTER, src, out, rcv], capture_output=True, text=True)
    return run, out, rcv


def read_lines(path):
    with open(path, encoding="utf-8") as f:
        return f.read().split("\n")


def main():
    with open(HELMRELEASE, encoding="utf-8") as f:
        base = f.read()
    failed = 0
    with tempfile.TemporaryDirectory() as tmp:
        # The file itself first: if the cutter refuses it, every case below would fail for that reason instead.
        run, _, _ = cut(base, tmp)
        if run.returncode != 0:
            sys.exit(f"test-alertmanager-config: the cutter refuses the HelmRelease itself: {run.stderr.strip()}")
        for name, edits, reason in REFUSE:
            run, _, _ = cut(apply(base, edits, name), tmp)
            if run.returncode == 0:
                print(f"FAIL  refuse: {name}: the cutter ACCEPTED it")
                failed += 1
            elif reason not in run.stderr:
                print(f"FAIL  refuse: {name}: refused for another reason: {run.stderr.strip()[:200]}")
                failed += 1
            else:
                print(f"ok    refuse: {name}")
        for name, edits, expected in ACCEPT:
            run, out, rcv = cut(apply(base, edits, name), tmp)
            problem = None
            if run.returncode != 0:
                problem = f"refused: {run.stderr.strip()[:200]}"
            else:
                names = [line.split(" ")[0] for line in read_lines(rcv) if line]
                lines = read_lines(out)
                missing = [line for line in expected if line not in lines]
                if names != ["null", "ntfy", "ntfy-low"]:
                    problem = f"receivers {names}"
                elif missing:
                    problem = f"lines dropped or changed in the cut: {missing}"
            if problem:
                print(f"FAIL  accept: {name}: {problem}")
                failed += 1
            else:
                print(f"ok    accept: {name}")
        for kind, check, cases in (("inhibit", info_inhibition, MUTED), ("hours", day_only, TIMED)):
            for name, edits in [("the file as it is", [])] + cases:
                run, out, _ = cut(apply(base, edits, name), tmp)
                problem = f"refused: {run.stderr.strip()[:200]}" if run.returncode != 0 else None
                if not problem:
                    objection = check(read_lines(out))
                    if edits and not objection:
                        problem = f"{check.__name__} did not see it"
                    elif not edits:
                        problem = objection
                if problem:
                    print(f"FAIL  {kind}: {name}: {problem}")
                    failed += 1
                else:
                    print(f"ok    {kind}: {name}")
    total = len(REFUSE) + len(ACCEPT) + 1 + len(MUTED) + 1 + len(TIMED)
    if failed:
        sys.exit(f"test-alertmanager-config: {failed} of {total} cases failed")
    print(f"test-alertmanager-config: {total} cases passed")


if __name__ == "__main__":
    main()
