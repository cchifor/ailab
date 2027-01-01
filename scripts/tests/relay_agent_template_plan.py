#!/usr/bin/env python3
"""kubernetes/infra/relay-agent-template and relay-agent-pool planned by OpenTofu itself (relay issue 1051).

What the text tests of test_relay_agent_tofu_modules.py cannot say: that the relay release's download and its disk are
in the plan when a release is pinned, that neither is when none is, and that the disk is that download; that the test VM
is a clone of a template with the published digest and of nothing else; and that a value which is not the reviewed one
is refused. It works on a COPY of the module beside the identity data, the VNet list and an inputs file made for the
case. No credential, no Proxmox and no state.

    python3 scripts/tests/relay_agent_template_plan.py

Two kinds of cases:
  * a WHOLE module, with a mocked Proxmox. `tofu init` downloads the provider that the committed lock file pins, so
    these need the network: .gitea/workflows/relay-agent-sdn.yaml runs them after `tofu validate`, and nothing else does;
  * the GUARD of a module: its variables, its locals and `terraform_data.guard`, which needs no provider and no network.
    test_relay_agent_tofu_modules.py runs these as well, where OpenTofu is installed.

It fails while the lock file is not committed. On 2026-12-27 all of it passed in a container, with OpenTofu 1.12.2 and
the locked provider v0.127.0; the workflow itself has never run.
"""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import typing

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_guest_units as guest  # noqa: E402

TEMPLATE, POOL = "kubernetes/infra/relay-agent-template", "kubernetes/infra/relay-agent-pool"
IDENTITY = "kubernetes/infra/relay-agent-identity/identity.yaml"
VNETS = "kubernetes/infra/relay-agent-sdn/vnets.yaml"
IDS = yaml.safe_load((ROOT / IDENTITY).read_text(encoding="utf-8"))
NODES = yaml.safe_load((ROOT / VNETS).read_text(encoding="utf-8"))["hosts"]
BAND, OTHER_NODE = IDS["vmid"]["build_band"], next(node for node in NODES if node != IDS["node"])
ROOTFS, IMAGE = "d" * 64, "e" * 64
RELEASE = {"version": "v1.2.3", "commit": "a1" * 20, "artifact": "sha256:" + "c" * 64, "rootfs": "sha256:" + ROOTFS,
           "rootfs_bytes": 48 * 1024 * 1024, "harness": {"codex": "0.159.1", "pi": "1.1.0"},
           "probe": {"path": guest.PROBE, "sha256": "sha256:" + "b" * 64}}

API = {"pve_endpoint": "https://192.0.2.10:8006/", "pve_api_token": "sample@pve!sample=not-a-token", "pve_insecure": False}
VARIABLES = {
    TEMPLATE: {
        **API, "node_name": IDS["node"], "build_pool_id": IDS["pools"]["build"], "template_vmid": IDS["vmid"]["template"],
        "vm_datastore_id": IDS["storage"]["vm_disk"], "image_datastore_id": IDS["storage"]["image"],
        "image_url": "https://images.example.com/noble.img", "image_sha256": "a" * 64, "image_file_name": "noble.qcow2",
        "apt_snapshot": "none", "source_commit": "b2" * 20, "seed_file_name": "seed.yaml", "seed_version": "sample-1",
        "cores": 4, "memory_mib": 8192, "root_disk_gb": 40, "protection": True,
    },
    POOL: {
        **API, "node_name": IDS["node"], "pool_id": IDS["pools"]["build"], "vm_datastore_id": IDS["storage"]["vm_disk"],
        "template_vmid": IDS["vmid"]["template"], "image_digest": IMAGE, "test_vm_enabled": True, "test_vm_id": BAND["lower"],
        "workspace_disk_gb": 40,
    },
}


def indented(text, by="  "):
    return "".join(by + line if line.strip() else line for line in text.splitlines(keepends=True))


def assigned(values):
    width = max(map(len, values))
    return "".join(f"{name:<{width}} = {json.dumps(value)}\n" for name, value in values.items())


def override(kind, target, **values):
    """What the mocked provider answers for one resource or data source."""
    return f"override_{kind} {{\n  target = {target}\n  values = {{\n{indented(assigned(values), '    ')}  }}\n}}\n"


def run(name, *asserts, expect_failures=None, variables=None, answers=None, apply=False):
    lines = [f'run "{name}" {{', f"  command = {'plan' if expect_failures or variables is not None and not apply else 'apply'}"]
    if variables:
        lines += ["", "  variables {", indented(assigned(variables), "    ").rstrip("\n"), "  }"]
    if answers:
        lines += ["", indented(answers).rstrip("\n")]
    if expect_failures:
        lines += ["", f"  expect_failures = [{expect_failures}]"]
    for condition, message in asserts:
        lines += ["", "  assert {", f"    condition     = {condition}", f"    error_message = {json.dumps(message)}", "  }"]
    return "\n".join(lines + ["}", ""])


def refused(cases):
    """A plan for each {what: (the variables that say something else, what refuses it)}."""
    return [run(f"{what}_is_refused", variables=variables, expect_failures=by) for what, (variables, by) in cases.items()]


def disk(attribute, slot):
    return f"[for d in proxmox_virtual_environment_vm.build.disk : d.{attribute} if d.interface == {json.dumps(slot)}]"


def vnet(**other):
    return override("data", "data.proxmox_sdn_vnet.agent", **{"zone": NODES[IDS["node"]]["zone"], "isolate_ports": True, **other})


def template(**other):
    return override("data", "data.proxmox_vm.template",
                    **{"template": True, "description": f"An image.\nrelay-image-digest={IMAGE}\n", **other})


# What the mocked Proxmox answers. The volume id of a download: the provider looks at the form of a disk's import_from.
ANSWERS = {
    TEMPLATE: vnet() + "\n" + override("resource", "proxmox_download_file.ubuntu_cloud", id="store:import/noble.qcow2"),
    POOL: template(),
}
# The files of the relay releases are several instances of ONE resource. OpenTofu lets a test override the resource, and no single instance
# of it, so each of them would have the same id, and a disk made from a former file would look like the pinned one. In the COPY the disk
# therefore names the file in the form of the provider's id, <storage>:import/<file name>, and the file's name is the module's own.
RELEASE_ID = re.compile(r"proxmox_download_file\.relay_release\[([^\n]*)\]\.id\b")

NONE = run("no_release_is_no_download_and_no_disk",
           ("toset(keys(proxmox_download_file.relay_release)) == toset(local.former_rootfs)", "no file but those of the former releases"),
           (f"length({disk('interface', 'scsi3')}) == 0", "no disk is attached for it"),
           (f"{disk('size', 'scsi0')} == [40]", "the root disk is there"))
PINNED = run("the_release_is_downloaded_by_its_digest_and_is_the_disk_scsi3",
             (f'setunion(["{ROOTFS}"], local.former_rootfs) == toset(keys(proxmox_download_file.relay_release))',
              "the pinned digest and the former ones, whose files the applier may not delete"),
             (f'length(local.former_rootfs) > 0 && !contains(local.former_rootfs, "{ROOTFS}")', "so there is more than one file here"),
             (f'proxmox_download_file.relay_release["{ROOTFS}"].url == "{guest.REGISTRY}/v2/{guest.REPOSITORY}/blobs/sha256:{ROOTFS}"',
              "the blob, by its digest"),
             (f'proxmox_download_file.relay_release["{ROOTFS}"].checksum == "{ROOTFS}"', "Proxmox compares the digest"),
             (f'proxmox_download_file.relay_release["{ROOTFS}"].file_name == "relay-vm-guest-{ROOTFS}.raw"', "a file of its own"),
             (f'{disk("import_from", "scsi3")} == ["store:import/relay-vm-guest-{ROOTFS}.raw"]', "scsi3 is the pinned one, and there is one"),
             (f'{disk("import_from", "scsi0")} == [proxmox_download_file.ubuntu_cloud.id]', "the root disk is still the cloud image"),
             (f"{disk('size', 'scsi3')} == [1]", "the smallest disk that holds it"),
             (f"[for s in {disk('serial', 'scsi3')} : s if try(length(s), 0) > 0] == []", "without a time of the archive it has no serial"))
# The state of Ubuntu's archives that the guest reads as the serial of that disk.
SNAPSHOT = "20261224T000000Z"
AT_A_TIME = run("a_time_of_the_snapshot_archive_is_the_serial_of_that_disk_and_of_no_other",
                (f'{disk("serial", "scsi3")} == ["{SNAPSHOT}"]', "the time, as it is written"),
                (f"[for s in {disk('serial', 'scsi0')} : s if try(length(s), 0) > 0] == []", "the root disk has none"),
                variables={"apt_snapshot": SNAPSHOT}, apply=True)
MALFORMED = run("a_digest_of_another_form_is_refused", expect_failures="proxmox_download_file.relay_release")
# The VNet as Proxmox has it, against the reviewed row.
VNET = [run("a_vnet_without_port_isolation_is_refused", expect_failures="data.proxmox_sdn_vnet.agent", answers=vnet(isolate_ports=False)),
        run("a_vnet_in_another_zone_is_refused", expect_failures="data.proxmox_sdn_vnet.agent", answers=vnet(zone="another"))]
# The template as Proxmox has it, against the published digest; then the clone.
CLONED = [
    run("a_template_without_the_digest_is_refused", expect_failures="data.proxmox_vm.template", answers=template(description="An image.")),
    run("a_template_with_another_digest_is_refused", expect_failures="data.proxmox_vm.template",
        answers=template(description="relay-image-digest=" + "f" * 64)),
    run("a_vm_that_is_no_template_is_refused", expect_failures="data.proxmox_vm.template", answers=template(template=False)),
    run("the_test_vm_is_a_linked_clone_of_the_template_in_the_build_pool",
        ("length(proxmox_virtual_environment_vm.test) == 1", "one test VM"),
        (f"[for c in proxmox_virtual_environment_vm.test[0].clone : c.vm_id] == [{IDS['vmid']['template']}]", "a clone of the template"),
        ("[for c in proxmox_virtual_environment_vm.test[0].clone : c.full] == [false]", "a linked one"),
        (f"proxmox_virtual_environment_vm.test[0].vm_id == {BAND['lower']}", "in the band"),
        (f"proxmox_virtual_environment_vm.test[0].pool_id == {json.dumps(IDS['pools']['build'])}", "in the build pool"),
        ("proxmox_virtual_environment_vm.test[0].started == false", "nobody starts it here")),
]

# ---- the guards: each value that the owner bootstrap granted rights on, and another one in its place ----
GUARD, SWITCH = "terraform_data.guard", "var.pve_insecure"
BOTH = {
    "another_node": ({"node_name": OTHER_NODE}, GUARD),
    "another_template": ({"template_vmid": IDS["vmid"]["template"] + 1}, GUARD),
    "another_storage": ({"vm_datastore_id": "another"}, GUARD),
    "an_api_that_is_not_verified": ({"pve_insecure": True}, SWITCH),
}
TEMPLATE_GUARD = [run("the_reviewed_values_pass", variables={})] + refused({
    **BOTH,
    "another_storage_of_the_image": ({"image_datastore_id": "another"}, GUARD),
    "another_pool": ({"build_pool_id": "another"}, GUARD),
    "a_time_of_another_form": ({"apt_snapshot": "2026-12-24T00:00:00Z"}, "var.apt_snapshot"),
    "no_time_and_not_the_word_for_it": ({"apt_snapshot": ""}, "var.apt_snapshot"),
})
POOL_GUARD = [
    run("the_lowest_vmid_of_the_band_passes", variables={"test_vm_id": BAND["lower"]}),
    run("the_highest_vmid_of_the_band_passes", variables={"test_vm_id": BAND["upper"]}),
] + refused({
    **BOTH,
    "a_vmid_below_the_band": ({"test_vm_id": BAND["lower"] - 1}, GUARD),
    "a_vmid_above_the_band": ({"test_vm_id": BAND["upper"] + 1}, GUARD),
    "a_vmid_that_is_no_whole_number": ({"test_vm_id": BAND["lower"] + 0.5}, GUARD),
    "another_pool": ({"pool_id": "another"}, GUARD),
})
# The reviewed values once more, where the identity data gives both pools one name: each variable agrees with its row, so
# nothing but the condition about the agent pool can refuse.
ONE_NAME = {"agent": IDS["pools"]["build"]}
AGENT_POOL = run("the_agent_pool_is_refused", expect_failures=GUARD)


class Case(typing.NamedTuple):
    module: str
    runs: list
    release: dict = guest.NO_RELEASE
    guard: bool = False   # the guard alone: no provider and no network
    pools: dict = {}      # what the copy of the identity data says in place of the reviewed names


CASES = {
    "template: none": Case(TEMPLATE, [*VNET, NONE]),
    "template: pinned": Case(TEMPLATE, [PINNED, AT_A_TIME], RELEASE),
    "template: malformed": Case(TEMPLATE, [MALFORMED], {**RELEASE, "rootfs": "sha256:" + "D" * 64}),
    "template: guard": Case(TEMPLATE, TEMPLATE_GUARD, guard=True),
    "template: guard, one name for both pools": Case(TEMPLATE, [AGENT_POOL], guard=True, pools=ONE_NAME),
    "pool": Case(POOL, CLONED),
    "pool: guard": Case(POOL, POOL_GUARD, guard=True),
    "pool: guard, one name for both pools": Case(POOL, [AGENT_POOL], guard=True, pools=ONE_NAME),
}


def block(release):
    """The generated block, also for a release that the pin tool would refuse to write."""
    return yaml.safe_dump({guest.RELEASE_KEY: release})


def guard_of(main):
    """The locals and the guard of a module's main.tf, word for word."""
    parts = re.findall(r'^(?:locals|resource "terraform_data" "guard") \{\n.*?^\}\n', main, re.S | re.M)
    if [part.split(" ")[0] for part in parts] != ["locals", "resource"]:
        raise SystemExit("relay_agent_template_plan: main.tf is not one block of locals and then the guard")
    return "\n".join(parts)


def each_file_by_its_name(main):
    """The template module's main.tf with the disk's file named as above (RELEASE_ID)."""
    main, found = RELEASE_ID.subn(r'"store:import/${proxmox_download_file.relay_release[\1].file_name}"', main)
    if found != 1:
        raise SystemExit(f"relay_agent_template_plan: main.tf asks {found} times for the id of a release's file, and not once")
    return main


def tree(work, case):
    """The module, what it reads and one test file, below `work`. Returns the module's copy."""
    module = work / case.module
    module.mkdir(parents=True)
    for path in [*sorted((ROOT / case.module).glob("*.tf")), ROOT / case.module / ".terraform.lock.hcl"]:
        if path.exists() and (path.name == "variables.tf" or not case.guard):
            shutil.copy(path, module / path.name)
    if case.module == TEMPLATE and not case.guard:
        (module / "main.tf").write_text(each_file_by_its_name((module / "main.tf").read_text(encoding="utf-8")), encoding="utf-8")
    if case.guard:
        (module / "main.tf").write_text(guard_of((ROOT / case.module / "main.tf").read_text(encoding="utf-8")), encoding="utf-8")
    for rel in (IDENTITY, VNETS):
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, work / rel)
    if case.pools:
        (work / IDENTITY).write_text(yaml.safe_dump({**IDS, "pools": {**IDS["pools"], **case.pools}}), encoding="utf-8")
    vnets = yaml.safe_load((work / VNETS).read_text(encoding="utf-8"))
    for row in vnets["hosts"].values():  # each: so another node is refused because it is another one, not for its VNet
        row["apply"] = True
    (work / VNETS).write_text(yaml.safe_dump(vnets), encoding="utf-8")
    inputs = work / guest.INPUTS
    inputs.parent.mkdir(parents=True)
    inputs.write_text(block(case.release), encoding="utf-8")
    head = [] if case.guard else ['mock_provider "proxmox" {}\n', ANSWERS[case.module]]
    (module / "tests").mkdir()
    (module / "tests/plan.tftest.hcl").write_text(
        "\n".join([*head, "variables {\n" + indented(assigned(VARIABLES[case.module])) + "}\n", *case.runs]), encoding="utf-8")
    return module


def outcome(tofu, case):
    """(every run of the case came out as it should, what OpenTofu said)."""
    with tempfile.TemporaryDirectory(prefix="relay-agent-plan-") as tmp:
        module = tree(pathlib.Path(tmp), case)
        locked = [] if case.guard else ["-lockfile=readonly"]
        for command in (["init", "-backend=false", "-input=false", *locked, "-no-color"], ["test", "-no-color"]):
            done = subprocess.run([tofu, f"-chdir={module}", *command], capture_output=True, text=True, timeout=600)
            if done.returncode:
                break
    return done.returncode == 0 and f" {len(case.runs)} passed, 0 failed" in done.stdout, done.stdout + done.stderr


def main():
    tofu = shutil.which("tofu")
    if tofu is None:
        print("relay_agent_template_plan: tofu is required", file=sys.stderr)
        return 2
    failed = []
    for name, case in CASES.items():
        good, said = outcome(tofu, case)
        if not good:
            failed.append(name)
            print(said[-4000:])
        print(f"  {'ok  ' if good else 'FAIL'} [{name}] {len(case.runs)} runs")
    print(f"relay_agent_template_plan: {len(CASES) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
