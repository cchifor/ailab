"""A copy of the applier's files in which nothing is switched on (relay issue 1051). A helper of tests, no test itself.

    unset.applier(root)      what `root` holds of kubernetes/apps/relay-agent-iac, of its Flux units and of its verified source
    unset.gate(root)         no run of the R1 gate and no image of it
    unset.vm_site(root)      no Relay release pinned, none that runs, no value of a person for the VM site, every switch off
    unset.agents_rules(root) the three rules over the VM agent refuse, as they do before its switch; or they do what the caller says
    unset.limits(root)       and back: the owner's limits for the agents, as an example

THE COMMITTED TREE MOVES: the automation pins a commit, the owner unsuspends a unit, approves a plan, clears it, tears a
workspace down. Each is a merge, and a test that takes the committed files for "nothing is on yet" turns red with it;
then `script-tests` is red on main and no host release is published. So a test that needs that state MAKES it, here, on
its copy. What must hold in every state is asserted of the committed files themselves: which values belong together, never
that one of them is not set yet. scripts/tests/relay_agent_path_of_merges.py runs these tests after every merge.
"""
import json
import re

import relay_agent_guards as guards
import relay_agent_source as source

IAC = "kubernetes/apps/relay-agent-iac"
NO_POLICY = '{\n  "OPERATOR-FILLS": "not yet"\n}\n'  # policy-request.json and policy.json before there is a policy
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


def agents_rules(root, actions="Deny"):
    """ROOT is a copy of (part of) the repository: what each of the three does with a write that it is against."""
    _edit(root / guards.AGENT_GUARDS, (r"(?m)^  validationActions: \[.*\]$", f"  validationActions: [{actions}]", 3))


#: The owner's limits for the agents, as a test says them. The owner's id is invented.
LIMITS = {"owner": "11111111-1111-4111-8111-111111111111", "starts_for_days": 14, "runs_on_days": 1, "max_lifetime_seconds": 28800, "turn_minutes": 120,
          "max_uses": 40, "max_replacements": 3, "allow_new_bus": True, "max_buses": 20}


def limits(root, **over):
    """The other way round, for one section: site.yaml of ROOT says the owner's limits, or null where OVER says None."""
    import relay_agent_site as tool
    _edit(root / tool.INPUTS, *((rf"(?m)^  {name}: \S+$", f"  {name}: {json.dumps(value)}", 1) for name, value in {**LIMITS, **over}.items()))


OURS = ("relay-vm-sites", "relay-vm-site-approvals", "relay-fleet-policy")  # the hub's components (relay-agent-runtime.md)


def vm_site(root):
    """ROOT is a copy of (part of) the repository. The hub is 0.29.0, which is older than VM sites. Render after it: the generated
    files are what they were."""
    import relay_agent_runtime as tool
    pairing = tool.pairing
    _edit(root / pairing.HUB_OVERLAY, (rf"(?m)^- \.\./\.\./\.\./components/({'|'.join(OURS)})\n", "", None))
    _edit(root / tool.AGENT_OVERLAY, (r"(?m)^(?:# )?components: \[recovery\]$", "# components: [recovery]", 1))
    for unit in (tool.UNIT, tool.APPLIER_UNIT, pairing.SWITCH):
        _edit(root / unit, (r"(?m)^  suspend: \w+$", "  suspend: true", 1))
    _edit(root / pairing.HUB, (r"(chifor\.me/release: relay-)[0-9.]+-", r"\g<1>0.29.0-", 1))
    limits = tool.site_values.INPUT_SHAPES[tool.site_values.MAY_WAIT]
    _edit(root / tool.site_values.INPUTS, (r"(?m)^  (attempt|run): [0-9]+$", r"  \1: 1", 2),
          (r"(?m)^  no_token_limit: \w+$", "  no_token_limit: false", 1), (rf"(?m)^  ({'|'.join(limits)}): \S+$", r"  \1: null", len(limits)))
    _edit(root / tool.guest_units.INPUTS, (r"(?m)^  relay_artifact: \S+$", "  relay_artifact: null", 1),
          (r"(?m)^# relay artifact: \S+$", "# relay artifact: none", 1),
          (rf"(?m)^  ({'|'.join(tool.guest_units.FIELDS)}): .*$", r"  \1: null", len(tool.guest_units.FIELDS)))
    # The certificate is a block of lines once it is there.
    _edit(root / tool.host_facts.FILE, (r"(?m)^proxmox_ca_certificate: .*\n(?:  .*\n)*", 'proxmox_ca_certificate: ""\n', 1))
    gate(root)
    _edit(root / pairing.KUSTOMIZATION, (r"(?m)^resources:\n(?:- .*\n)+", "resources: []\n", None))
    (root / pairing.APPROVER).unlink(missing_ok=True)  # the merge that names an approver brings the file itself
    for rel, text in ((tool.RELEASE, tool.release_text(dict.fromkeys(tool.RELEASE_SHAPES))), (tool.RELEASE_PART, "{}\n"),
                      (tool.GUEST_RELEASE, tool.guest_text()), (tool.guest_units.PAIR, tool.guest_units.pair_text()), (tool.REQUEST, NO_POLICY), (f"{tool.POLICY}/policy.json", NO_POLICY),
                      (f"{tool.POLICY}/policy-public-key.pub", "OWNER-FILLS: not yet\n"),
                      (pairing.APPROVALS, tool.pretty({"version": 1, "approvals": []})), (tool.APPROVED, "{}\n")):
        if (root / rel).is_file():
            (root / rel).write_bytes(text.encode("utf-8"))
