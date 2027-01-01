"""A copy of the applier's files in which nothing is switched on (relay issue 1051). A helper of tests, no test itself.

    unset.applier(root)      what `root` holds of kubernetes/apps/relay-agent-iac, of its Flux units and of its verified source
    unset.gate(root)         no run of the R1 gate and no image of it

THE COMMITTED TREE MOVES: the automation pins a commit, the owner unsuspends a unit, approves a plan, clears it, tears a
workspace down. Each is a merge, and a test that takes the committed files for "nothing is on yet" turns red with it;
then `script-tests` is red on main and no host release is published. So a test that needs that state MAKES it, here, on
its copy. What must hold in every state is asserted of the committed files themselves: which values belong together, never
that one of them is not set yet. scripts/tests/relay_agent_path_of_merges.py runs these tests after every merge.
"""
import re

import relay_agent_guards as guards
import relay_agent_source as source

IAC = "kubernetes/apps/relay-agent-iac"
UNITS = {"relay-agent-source": source.KEY.rpartition("/")[0], "relay-agent-iac": IAC, "relay-agent-iac-sdn": f"{IAC}/sdn", "relay-agent-iac-vm": f"{IAC}/vm"}
WORKSPACE_FILES = ("sdn/terraform-sdn.yaml", "vm/terraform-template.yaml", "vm/terraform-pool.yaml")
OVERLAYS = ("teardown/sdn/kustomization.yaml", "teardown/vm/kustomization.yaml")


def _edit(path, *rules):
    """Each rule is (pattern, replacement, how often it must match; None for any number)."""
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    for pattern, replacement, times in rules:
        text, count = re.subn(pattern, replacement, text)
        if times is not None and count != times:
            raise AssertionError(f"{path}: {pattern!r} matched {count} times, not {times}")
    path.write_bytes(text.encode("utf-8"))


def _stage_two_commented(text):
    head, mark, stage = text.partition("  # ---- stage 2")
    title, newline, body = stage.partition("\n")
    return head + mark + title + newline + re.sub(r"(?m)^  (?!#)(?=\S| )", "  # ", body)


def iac(root):
    """ROOT is a copy of kubernetes/apps/relay-agent-iac: no pin, no approval, no host marked, no second stage."""
    for rel in WORKSPACE_FILES:
        _edit(root / rel, (r'(?m)^  approvePlan: ".*"$', '  approvePlan: ""', 1),
              (r'(?m)^    relay-agent-iac/approved-spec-sha256: ".*"$', '    relay-agent-iac/approved-spec-sha256: ""', 1),
              (r'(?m)^    relay-agent-iac/approval-serial: "[0-9]+"$', '    relay-agent-iac/approval-serial: "0"', 1))
    _edit(root / "sdn/terraform-sdn.yaml", (r"(?m)^    - name: apply_nodes\n      value: \[.*\]$",
                                            "    - name: apply_nodes\n      value: []", 1))
    overlay = root / "teardown/vm/kustomization.yaml"
    overlay.write_bytes(_stage_two_commented(overlay.read_text(encoding="utf-8")).encode("utf-8"))
    for rel in OVERLAYS:
        _edit(root / rel, (r'(path: /spec/approvePlan, value: )".*"', r'\1""', None),
              (r'(~1approved-spec-sha256, value: )".*"', r'\1""', None))
    _edit(root / "site/site-values.yaml", (r'(?m)^  plan_commit: ".*"$', '  plan_commit: ""', 1))


def applier(root):
    """ROOT is a copy of (part of) the repository: `iac`, no key of the forge, neither in its file nor in the guard, and every
    unit that is there suspended, on its own path."""
    iac(root / IAC)
    if (root / source.KEY).is_file():
        (root / source.KEY).write_bytes(source.UNSET.encode("utf-8"))
    if (root / guards.GUARDS).is_file():
        rules = (root / guards.GUARDS).read_text(encoding="utf-8")
        (root / guards.GUARDS).write_bytes(guards.with_key(rules, source.UNSET).encode("utf-8"))
    for name, path in UNITS.items():
        _edit(root / f"kubernetes/apps/clusters/ai/{name}.yaml", (r"(?m)^  suspend: (true|false)$", "  suspend: true", 1),
              (r"(?m)^  path: \S+$", f"  path: ./{path}", 1))


def gate(root):
    """ROOT is a copy of (part of) the repository: no run of the R1 gate and no image of it, in the guards either, whose workloads are
    then all there. No gate is rendered without the hosts' certificate, so who takes that away calls this."""
    import relay_agent_site as tool
    _edit(root / tool.INPUTS, (r"(?m)^  gate: \S+$", f"  gate: {tool.GATE_RUN_UNSET}", 1),
          (r"(?m)^  gate_image: \S+$", f"  gate_image: {tool.GATE_IMAGE_UNSET}", 1))
    _edit(root / tool.PROBE_CONFIG, (r"(?m)^  gate_run: \S+$", f"  gate_run: {tool.GATE_RUN_UNSET}", 1),
          (r"(?m)^  gate_image: \S+$", f"  gate_image: {tool.GATE_IMAGE_UNSET}", 1))
    if (root / guards.GUARDS).is_file():
        rules = guards.text(lambda rel: (root / rel).read_text(encoding="utf-8"))
        (root / guards.GUARDS).write_bytes(rules.encode("utf-8"))
