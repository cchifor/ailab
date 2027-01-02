#!/usr/bin/env python3
"""relay_agent_site.py: every COPY of a site value of the Relay agent VM automation, written from its one source.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "Inputs".
It READS AND WRITES FILES OF THIS CHECKOUT, and asks the local `git` about its history. It reaches no cluster,
no Proxmox, no forge and no network, and needs no credential.

    python scripts/relay_agent_site.py check     what CI and the offline check run: nothing is stale
    python scripts/relay_agent_site.py render    write the generated files (CI does, and prints the patch)
    python scripts/relay_agent_site.py show      every generated value and where it comes from
    python scripts/relay_agent_site.py files     the names of the generated files, one on each line
    python scripts/relay_agent_site.py patch <log>   the patch out of the saved log of CI's job, when all of it is there

THE RULE IT HOLDS: a value is typed in ONE file. The sources are
    kubernetes/infra/relay-agent-identity/identity.yaml   node, pools, storage ids, the template VMID, the
                                                          mirror and the release tag pattern
    kubernetes/infra/relay-agent-identity/site.yaml       the decisions recorded nowhere else
    kubernetes/infra/relay-agent-identity/host-facts.yaml   public facts the hosts and the signer reported, in a
                                                          pull request the automation opens (relay_agent_host_facts.py)
    kubernetes/apps/tofu-controller/{rbac,admission,networkpolicy,helmrelease}.yaml   the reviewed controller (ADR 0052)
    kubernetes/apps/relay-agent-iac/namespaces.yaml       whether Flux may remove a namespace that holds a state, for the
                                                          admission rule over it
    kubernetes/infra/relay-agent-sdn/vnets.yaml           the hosts with `apply: true`, the node's VNet
    kubernetes/infra/relay-agent-identity/agent-pins.yaml                       the edge, the one address of the LAN an agent may reach
    ansible/roles/relay_agent_skill/defaults/main.yml     the hub's public origin
    inventory/hosts.yml                                   the Proxmox hosts (group pve_nodes) and the address
                                                          of identity.yaml's node: the API endpoint and its /32
                                                          (relay_agent_lan_address, see _lan_addresses); the registry
    ansible/roles/relay_agent_vm_build_seed/defaults/main.yml (and the node's host_vars)   the seed's file name
    kubernetes/apps/relay-agent-source/forge.asc          the forge's public key, for the guard of the verified source
    the Git history                                       `plan_commit`, `source_commit`
and the generated files, which nobody edits, are
    kubernetes/apps/relay-agent-iac/site/site-values.yaml whole
    kubernetes/apps/relay-agent-iac/controller-{sdn,vm}.yaml   whole: the controller instance of each namespace
    kubernetes/apps/relay-agent-release/site-values.yaml  whole: what the in-cluster signer reads
    kubernetes/apps/relay-agent-guards/guards.yaml        the two blocks between its GENERATED markers: the known workloads of
                                                          the applier's namespaces, with every image by digest, and the
                                                          forge's key
    kubernetes/apps/relay-agent-guards/vm-agent.yaml      the block between its GENERATED markers: the containers of the VM
                                                          agent's namespace, and the address and port of Proxmox
    scripts/owner-ops/relay-agent-host-tag-protection.json   whole: the forge's rule over the release tags
    kubernetes/infra/relay-agent-identity/relay-site-input.json   whole: this estate's half of relay's site input file, with
                                                          which its VM agent is installed later (R2)
    kubernetes/apps/relay-agent-jobs/probe-config.yaml    the block between the GENERATED markers, five settings
                                                          of jobs.json that repeat a source, pve-ca.crt, and cli.json:
                                                          the configuration of relay's operator CLI for the R1 gate
    kubernetes/apps/relay-agent-iac/{sdn,vm}/terraform-*.yaml   the value of `apply_nodes` (sdn), and in each the
    kubernetes/apps/relay-agent-iac/teardown/{sdn,vm}/kustomization.yaml   annotation `relay-agent-iac/spec-sha256`

THE SPEC ANNOTATION is the SHA-256 of the pin and of the object's rendered spec without `approvePlan`, the
number an approval names (scripts/relay_agent_approval.py). It travels to the cluster with the object, so that
the approval automation can tell from the live object WHICH committed spec a pending plan was made from
(scripts/relay_agent_plan_review.py). It approves nothing.

THE CONTROLLER INSTANCES (ADR 0052: one per credential namespace) are the reviewed controller of
kubernetes/apps/tofu-controller with three differences, the namespace, `crds: Skip` (that unit's chart alone owns the
CRD), and that the admission rule stays in the cluster as long as the namespace it is for. Written from its files, so a
new version or a changed right is reviewed once and is never typed again here. While that directory is not in the tree
(its pull request is not merged) the two files stay as committed, and that is accepted only as long as every unit of
this applier is suspended.

THE TWO VALUES THAT COME FROM GIT, so that nobody copies a commit id:
    plan_commit     the last commit OF MAIN that changed what the three workspaces plan (PIN_PATHS), along
                    main's first parents: a pull request is squashed or merged, and the commit of its branch
                    may never exist on main. So a pull request never names its own commit. On a branch the pin
                    is what main has, or main's newest one; on main it can be BEHIND for the minutes between a
                    merge that changed a module and the merge of the pull request that moves the pin, which
                    .gitea/workflows/relay-agent-site-render.yaml opens by itself. `check` says so and passes:
                    behind means "plans come from the older reviewed commit". Any other value fails.
                    Empty until the Proxmox API of the site is decided, as every other value is.
    source_commit   the commit of the host-tier release tag that host-facts.yaml names (`image_release_tag`): the
                    tag must match host_pull.tag_pattern of identity.yaml and be a commit of main.
                    `seed_version` is the tag's name.
AND ONE RULE THAT READS THE HISTORY (ADR 0052): `state_encryption.may_generate` of site.yaml goes to false FOR GOOD. Once
a commit behind HEAD has said false, true is refused, also when it comes back by a revert: the provision Job would
answer a wiped vault with a new passphrase, over the last copy of the old one.
AND ONE THAT COMPARES A REQUEST WITH THE RELEASE IT BUILDS FROM: a branch that names another Ubuntu image, or another state of the
archives that its packages are brought to (`image` of site.yaml), is refused while the release of `image_release_tag` differs from
the branch in what makes the image (BUILD_FILES). The trial build takes those files from the branch and the real build takes them
from the release, and the plan removes the template before the build begins. docs/runbooks/relay-agent-vm-image.md, "A new image of
the same relay release". Not asked of main itself: there the role may be ahead of the release that the image is from. Nor of the way
back: what main asked for right before it went over to another image may come back, whatever the role is by then.
They need the full history: in a shallow clone `check` FAILS (it cannot know), and `--no-git` checks everything
else and takes those two as committed. Only the unit tests of a shallow CI job use `--no-git`; the render
workflow never does.

FAIL CLOSED: a source that is malformed, a tag that is not a release or not in the history, a host_vars value
that disagrees with identity.yaml, a generated file whose markers are missing: each is a problem, `check`
exits 1 and `render` writes nothing.
"""
import argparse
import datetime
import hashlib
import ipaddress
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import zlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "kubernetes/apps/relay-agent-jobs")]
import relay_agent_approval as approval  # noqa: E402
import relay_agent_guards as guards  # noqa: E402
import relay_agent_vm_job as job  # noqa: E402
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_network_rows as network_rows  # noqa: E402
import relay_agent_source as source  # noqa: E402
from relay_agent_firewall import EXCEPT_PORTS, GROUP  # noqa: E402
from relay_agent_outer_filter import HARD_DENY, LAN_ADDRESS  # noqa: E402

IDENTITY = "kubernetes/infra/relay-agent-identity/identity.yaml"
INPUTS = "kubernetes/infra/relay-agent-identity/site.yaml"
VNETS = "kubernetes/infra/relay-agent-sdn/vnets.yaml"
INVENTORY = "inventory/hosts.yml"
EDGE_PINS = "kubernetes/infra/relay-agent-identity/agent-pins.yaml"
SEED_DEFAULTS = "ansible/roles/relay_agent_vm_build_seed/defaults/main.yml"
HUB_DEFAULTS = "ansible/roles/relay_agent_skill/defaults/main.yml"
HOST_VARS = "ansible/host_vars/{node}.yml"
FOREIGN = "kubernetes/infra/reviewers/variables.tf"  # guests that are not this work's (foreign_guest)
HOST_FACTS = host_facts.FILE
IAC = "kubernetes/apps/relay-agent-iac"
SITE_VALUES = f"{IAC}/site/site-values.yaml"
PROBE_CONFIG = "kubernetes/apps/relay-agent-jobs/probe-config.yaml"
TERRAFORM_SDN = f"{IAC}/sdn/terraform-sdn.yaml"
TEMPLATE_VARIABLES = "kubernetes/infra/relay-agent-template/variables.tf"
TERRAFORM_FILES = {name: f"{IAC}/{file}" for name, file in approval.WORKSPACES.items()}
TEARDOWNS = {unit: f"{IAC}/teardown/{unit}/kustomization.yaml" for unit in approval.UNITS}
# The Flux units of this applier and what follows from them: all of them suspended is what makes it safe to carry a
# controller instance whose source is not in the tree.
FLUX_UNITS = tuple(f"kubernetes/apps/clusters/ai/{name}.yaml" for name in (
    "relay-agent-iac", "relay-agent-iac-sdn", "relay-agent-iac-vm"))
CONTROLLER = "kubernetes/apps/tofu-controller"
CONTROLLER_FILES = ("rbac.yaml", "admission.yaml", "networkpolicy.yaml", "helmrelease.yaml")
# In those files: the controller's own namespace, the one it watches, and the one workspace of the no-op proof.
REVIEWED_NS, REVIEWED_WORK_NS, REVIEWED_WORKSPACE = "tofu-controller", "tofu-controller-proof", "noop-proof"
CONTROLLERS = {f"{IAC}/controller-{unit}.yaml": f"relay-agent-{unit}" for unit in approval.UNITS}
NAMESPACES = f"{IAC}/namespaces.yaml"
PRUNE = "kustomize.toolkit.fluxcd.io/prune"
RELEASE_VALUES = "kubernetes/apps/relay-agent-release/site-values.yaml"
TAG_RULE = "scripts/owner-ops/relay-agent-host-tag-protection.json"
RELAY_SITE = guards.SITE_INPUT
SOURCES = (IDENTITY, INPUTS, HOST_FACTS, VNETS, INVENTORY, EDGE_PINS, SEED_DEFAULTS, HUB_DEFAULTS, FOREIGN, TEMPLATE_VARIABLES, source.KEY,
           NAMESPACES, *network_rows.SOURCES, guards.RELEASE,
           *(rel for rel in guards.WORKLOADS if rel not in CONTROLLERS))
GENERATED = (SITE_VALUES, PROBE_CONFIG, *TERRAFORM_FILES.values(), *TEARDOWNS.values(), *CONTROLLERS, RELEASE_VALUES,
             TAG_RULE, RELAY_SITE, guards.GUARDS, guards.AGENT_GUARDS)
# What the workspaces plan: the three modules, and the two data files they read with yamldecode(). The
# identity directory's site.yaml is NOT here: no module reads it.
PIN_PATHS = (
    "kubernetes/infra/relay-agent-sdn",
    "kubernetes/infra/relay-agent-template",
    "kubernetes/infra/relay-agent-pool",
    IDENTITY,
    "ansible/relay-agent-vm-image-inputs.yml",  # the relay release's disk of the build VM
)
# What the build of the image takes from the commit of its host release: the play, the role and what the role reads beside it, the
# relay release's pin and the tool that unpacks it, the program inside the build VM and the seed that starts it. With them goes the
# file that `hub.ca_file` of site.yaml names. A test holds the list to what those files read.
BUILD_FILES = (
    "ansible/ansible.cfg",
    "ansible/relay-agent-vm-image.yml",
    "ansible/relay-agent-vm-image-inputs.yml",
    "ansible/roles/relay_agent_vm",
    "ansible/roles/relay_agent_vm_build_seed",
    "ansible/roles/dev_worker/files/apparmor-bwrap-userns",
    "ansible/roles/dev_worker/files/qwen-pi-bin",
    "ansible/roles/dev_worker/files/tool-manifest.json",
    "scripts/relay-agent-vm-build-guest.sh",
    "scripts/relay_agent_guest_units.py",
    "scripts/tools-parity.py",
)
NOT_BUILT = (":(exclude)ansible/roles/relay_agent_vm/tests", ":(exclude)ansible/roles/relay_agent_vm_build_seed/tests")
# And what stands beside those files (`beside_the_roles` below): a variable of the two roles in the values of all hosts or in those of the
# host that writes the seed. A test holds that no other file sets one.
GROUP_VARS = "ansible/group_vars/all.yml"
ROLE_VARIABLE = re.compile(r"relay_agent_vm_(?!deadline_stop_)[a-z0-9_]+|relay_agent_host_build_seed_state")
BEGIN = "  # BEGIN GENERATED by scripts/relay_agent_site.py: do not edit; change a source and run `render`"
END = "  # END GENERATED"
GATE_RUN_UNSET = "unset"
GATE_IMAGE_UNSET = "registry.invalid/relay-vm-provider-cli:unset"
PVE_API_PORT = 8006
# The one form of host_pull.tag_pattern that a forge rule can repeat: a plain prefix, then the sequence.
TAG_PATTERN = re.compile(r"\^((?:[A-Za-z0-9_-]|\\?\.)+)\(\[1-9\]\[0-9\]\*\)\$")
TAG_PREFIX_UNSET = "${RELEASE_TAG_PREFIX}"  # scripts/gitea-owner-op.sh refuses to run while it is there

COMMIT = re.compile(r"[0-9a-f]{40}")
SEED_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,62}")
RUN = re.compile(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?")
# Every spelling yaml.safe_load reads as false, for `git log -G`.
CLOSED = r"^ *may_generate: *(false|False|FALSE|no|No|NO|off|Off|OFF)( |$)"
# site.yaml: section -> key -> (kind, pattern). kind is str, int or bool.
INPUT_SHAPES = {
    "proxmox": {"insecure": (bool, None)},
    "release": {"signing_key": (str, re.compile(r"[a-z][a-z0-9-]{1,61}[a-z0-9]"))},
    "image": {
        "url": (str, re.compile(r"https://[^/@\s]+/\S+")),
        "sha256": (str, re.compile(r"[0-9a-f]{64}")),
        "file_name": (str, re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.qcow2")),
        "apt_snapshot": (str, job.APT_SNAPSHOT),
    },
    "template": {
        "cores": (int, (1, 99)),
        "memory_mib": (int, (1024, 9999999)),
        "root_disk_gb": (int, (10, 9999)),
        "protection": (bool, None),
    },
    "test_vm": {
        "vmid": (int, (100, 999999999)),
        "workspace_disk_gb": (int, (1, 9999)),
        "enabled": (bool, None),
    },
    "state_encryption": {"may_generate": (bool, None)},
    # The provision Job compares it with its clock; here only its form is known.
    "bootstrap_login": {"open_until": (str, re.compile(
        r"closed|2[0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z"))},
    "relay": {
        "slot_width": (int, (1, 16)),
        "workspace_disk_gb": (int, (1, 9999)),
        "agent_holders_from": (int, (100, 999999999)),
        "gate_from": (int, (100, 999999999)),
        "gate_holders_from": (int, (100, 999999999)),
        "gate_site_id": (str, re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")),
    },
    # Not written anywhere: ansible/relay-agent-vm-image.yml reads it in the build VM.
    "hub": {"ca_file": (str, re.compile(r"kubernetes(/[A-Za-z0-9][A-Za-z0-9._-]*)+\.(crt|pem)"))},
    # Not written by this tool: scripts/relay_agent_runtime.py makes the VM site's input from it.
    "agent_site": {
        "name": (str, re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")),
        "slots": (int, (1, 1)),  # what the owner approved for an agent that vouches for its own VMs
        "attempt": (int, (1, 999)),
        "run": (int, (1, 999)),
        "no_token_limit": (bool, None),  # the owner's statement
        "starts_per_day": (int, (1, 100)),
    },
    # Not written by this tool either: scripts/relay_agent_policy_request.py makes the policy from it. Its bounds are those of
    # scripts/relay_agent_fleet_policy.py, and a test compares them.
    "agent_policy": {
        "owner": (str, re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")),
        "starts_for_days": (int, (2, 31)),  # from 00:00 UTC on: of a single day less than half is left after noon, and nobody signs it
        "runs_on_days": (int, (0, 7)),
        "max_lifetime_seconds": (int, (300, 604800)),
        "turn_minutes": (int, (1, 720)),
        "max_uses": (int, (1, 1_000_000)),
        "max_replacements": (int, (0, 255)),
        "allow_new_bus": (bool, None),
        "max_buses": (int, (0, 256)),
    },
    "runs": {
        "probe": (str, RUN),
        "gate": (str, RUN),
        "gate_image": (str, re.compile(r"[a-z0-9][a-z0-9./_-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}|"
                                       + re.escape(GATE_IMAGE_UNSET))),
    },
}

# The one section that may hold null: nothing needs it before the pairing goes on (scripts/relay_agent_runtime.py asks for it then).
MAY_WAIT = "agent_policy"

# The applier's site values, in the order of the file, each with the comment the file carries.
SITE_KEYS = (
    ("plan_commit", "git: the last commit of main that changed the three modules or identity.yaml, the commit the\n"
     "workspaces plan from (source.yaml). An approval never moves it. NOT a module variable. Empty until the\n"
     "Proxmox API of the site is decided; the one value that is not refused in the cluster while empty\n"
     "(source.yaml says what refuses it instead)."),
    ("signing_key_name", "site.yaml release.signing_key: the transit key of the host-tier releases. For the OpenBao\n"
     "provision Job, which refuses an empty name; not a module variable."),
    ("state_may_generate", "site.yaml state_encryption.may_generate: whether the provision Job may still generate a state\n"
     "passphrase. While it is \"true\" no plan can be approved (scripts/relay_agent_approval.py)."),
    ("bootstrap_open_until", "site.yaml bootstrap_login.open_until: until when the provision Job keeps the two OpenBao logins of\n"
     "the bootstrap, or \"closed\"; not a module variable."),
    ("pve_endpoint", "inventory/hosts.yml: the address of identity.yaml's node, once site.yaml proxmox.insecure is\n"
     "decided"),
    ("pve_insecure", "site.yaml proxmox.insecure"),
    ("pve_api_cidr", "the same address as a /32. NetworkPolicy only; not a module variable."),
    ("pve_ca_certificate", "host-facts.yaml proxmox_ca_certificate: the CA of the hosts' API certificates (public), for\n"
     "the runners' trust (pve-ca.yaml); not a module variable. Empty: every connection to the API is refused."),
    ("node_name", "identity.yaml node: the node of the image, the template and the test VM."),
    ("build_pool_id", "identity.yaml pools.build. Never the agent pool. (The pool module calls it `pool_id`.)"),
    ("vm_datastore_id", "identity.yaml storage.vm_disk"),
    ("image_datastore_id", "identity.yaml storage.image"),
    ("template_vmid", "identity.yaml vmid.template"),
    ("test_vm_id", "site.yaml test_vm.vmid"),
    ("image_url", "site.yaml image.url"),
    ("image_sha256", "site.yaml image.sha256"),
    ("image_file_name", "site.yaml image.file_name"),
    ("apt_snapshot", "site.yaml image.apt_snapshot: the state of Ubuntu's archives that the build brings the packages to, or\n"
     "`none`. A change replaces the build VM."),
    ("source_commit", "git: the commit of the release tag host-facts.yaml names (image_release_tag): the ailab commit\n"
     "the build VM builds from, which the host tier verified when it wrote the seed."),
    ("seed_file_name", "the seed of that release, one file per release: the seed role's snippet prefix (the node's\n"
     "host_vars, else the role default) and the tag. The host tier writes it under snippets/ on the image storage."),
    ("seed_version", "the name of that release tag. A change replaces the build VM."),
    ("cores", "site.yaml template.cores"),
    ("memory_mib", "site.yaml template.memory_mib"),
    ("root_disk_gb", "site.yaml template.root_disk_gb"),
    ("workspace_disk_gb", "site.yaml test_vm.workspace_disk_gb"),
    ("protection", "site.yaml template.protection"),
    ("test_vm_enabled", "site.yaml test_vm.enabled"),
)
JOBS_SITE_KEYS = (
    ("pve_api_cidr", "inventory/hosts.yml: the same value as the applier's."),
    ("probe_run", "site.yaml runs.probe: the R0 run. A new value runs the probe again."),
    ("gate_run", "site.yaml runs.gate: the R1 run. `unset` = no run, and the gate Job is then committed suspended."),
    ("gate_image", "site.yaml runs.gate_image, by digest. The `.invalid` name of the unset state never resolves (RFC 2606)."),
)
RELEASE_KEYS = (
    ("signing_key_name", "site.yaml release.signing_key: the same value as the provision Job's."),
    ("release_tag_pattern", "identity.yaml host_pull.tag_pattern: the pattern the hosts verify."),
    ("release_mirror_url", "identity.yaml host_pull.mirror_url: the mirror the hosts pull."),
)
# jobs.json settings that repeat a source: key -> where it comes from.
JOBS_JSON_KEYS = ("POOL", "OTHER_NODES", "STORAGE", "AGENT_BRIDGE", "guard_hosts_expected", "FOREIGN_VMID",
                  "FOREIGN_STORAGES", "FOREIGN_VOLUME")
# Settings of probe-network.json, and those of jobs.json that follow from all its targets (relay_agent_network_rows.py).
PROBE_KEYS = ("dns", "edge", "openbao", "denyLive")
COUNTER_KEYS = ("table_id", "counted", "quiet")
PROBE_NETWORK = "probe-network.json"
PVE_CA = "pve-ca.crt"  # not a setting of jobs.json but a file beside it, one line of the same ConfigMap
CLI_CONFIG = "cli.json"  # and another one, the last key of ConfigMap relay-agent-gate-config
# The one size of the first version, as relay names it, and the drive of the template's cache disk (its module).
PROFILE, CACHE_DRIVE = "standard", "scsi2"
RELAY_NAMESPACE = "relay-vm-agent"  # where relay's VM agent runs (kubernetes/apps/relay-agent-pairing names the same one)

SITE_HEADER = """\
# GENERATED by scripts/relay_agent_site.py. DO NOT EDIT: change the source a value names and run `render`
# (CI does: .gitea/workflows/relay-agent-site-render.yaml fails when this file is stale, and prints the patch
# for the pull request). Each value below says where it comes from.
#
# THE SITE VALUES OF THE APPLIER: every non-secret value the three Terraform objects hand to their modules,
# the one address the runners' NetworkPolicy opens, and the commit the workspaces plan from. An empty value
# is "its source is not chosen yet". No address, VMID, pool or storage id is invented here.
#
# THIS OBJECT IS NEVER APPLIED TO THE CLUSTER (config.kubernetes.io/local-config). It is data for the units
# (.., ../source, ../sdn, ../vm), whose replacements copy each value into the inline `vars` of the Terraform
# objects, the pinned source and the runners' network policy and trust. Two reasons it is not a ConfigMap the controller reads with varsFrom:
#   * a change of a value here is then a change of the Terraform OBJECT, in the same commit, and the
#     controller re-plans at once. A ConfigMap is applied by another controller at another moment, so a
#     plan could be computed from the commit's code and the previous commit's values;
#   * there is one object, not one copy per applier namespace to keep equal.
#
# WHILE ANY VALUE IS EMPTY NOTHING RENDERS AND NOTHING PLANS:
#   pve_api_cidr    an empty CIDR is refused by the API server, Flux's dry run fails, and Flux applies
#                   NOTHING of the base unit: no namespace, no Job, and no workspace unit after it;
#   signing_key_name  the provision Job refuses to run, before it touches the vault;
#   every other     reaches its module as an empty string: a number or a bool does not convert, the
#                   modules' validations refuse an empty name, URL, hash or commit, and their
#                   preconditions refuse a value that disagrees with
#                   kubernetes/infra/relay-agent-identity/identity.yaml (what the owner bootstrap granted).
# Applied WITHOUT kustomize, the Terraform objects carry the literal UNSET and the NetworkPolicy a
# literal that is not a CIDR: refused the same way.
#
# Every value is a STRING here (ConfigMap data). OpenTofu converts "true", "false" and digits to the
# module's bool and number types.
#
# NOT HERE: `apply_nodes` (inline in terraform-sdn.yaml, written by the same generator from vnets.yaml);
# `template_vmid` and `image_digest` of the POOL workspace (ConfigMap relay-agent-vm-image, written by the
# image-build CronJob only); any credential.
apiVersion: v1
kind: ConfigMap
metadata:
  name: relay-agent-iac-site
  annotations:
    config.kubernetes.io/local-config: "true"
data:
"""
RELEASE_HEADER = """\
# GENERATED by scripts/relay_agent_site.py. DO NOT EDIT: change the source a value names and run `render`
# (CI does: .gitea/workflows/relay-agent-site-render.yaml fails when this file is stale, and prints the patch
# for the pull request). What the in-cluster signer of the host-tier releases reads (host-signer-cronjob.yaml).
#
# THIS OBJECT IS NEVER APPLIED TO THE CLUSTER (config.kubernetes.io/local-config): kustomization.yaml copies
# each value into the signer's environment. The signer refuses an empty one before it logs in anywhere.
apiVersion: v1
kind: ConfigMap
metadata:
  name: relay-agent-release-site
  annotations:
    config.kubernetes.io/local-config: "true"
data:
"""


class Problem(Exception):
    """A source or a generated file cannot be read as this tool expects it."""


class Git:
    """What this tool asks the local repository. Nothing is fetched."""

    def __init__(self, root):
        self.root = pathlib.Path(root)

    def _run(self, *args):
        try:
            done = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, timeout=60,
                                  encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Problem(f"git could not be run: {error}") from None
        return done.returncode, done.stdout.strip()

    def _commit(self, ref):
        code, out = self._run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        return out if code == 0 and COMMIT.fullmatch(out) else None

    def require_history(self):
        code, out = self._run("rev-parse", "--is-shallow-repository")
        if code != 0:
            raise Problem("this is not a Git checkout: plan_commit and source_commit cannot be known "
                          "(use --no-git to check everything else)")
        if out == "true":
            raise Problem("this is a shallow clone: plan_commit and source_commit need the full history "
                          "(fetch-depth: 0), or --no-git to check everything else")

    def base(self):
        """(the commit of main this checkout stands on, whether HEAD is that commit). Main is origin's as this
        clone last fetched it, else the local branch."""
        head = self._commit("HEAD")
        main = self._commit("refs/remotes/origin/main") or self._commit("refs/heads/main")
        if head is None or main is None:
            raise Problem("this clone has no main (neither origin/main nor main): plan_commit is a commit of main")
        code, out = self._run("merge-base", head, main)
        if code != 0 or not COMMIT.fullmatch(out):
            raise Problem("this branch shares no commit with main: plan_commit is a commit of main")
        return out, out == head

    def pins(self, paths):
        """Every commit of main that changed `paths`, newest first, along the first parents. Empty while
        main has never held the planned paths: the branch that brings them has no commit to pin."""
        code, out = self._run("rev-list", "--first-parent", self.base()[0], "--", *paths)
        found = out.split()
        if code != 0 or not all(COMMIT.fullmatch(line) for line in found):
            raise Problem("git cannot name the commits of main that changed the planned paths")
        return found

    def pin(self, paths, committed):
        """The value `plan_commit` must have, given the one the checkout holds."""
        known = self.pins(paths)
        base, on_main = self.base()
        if not known:
            return ""
        if on_main or committed == known[0]:
            return known[0]
        # A branch does not move the pin by itself: it holds what main holds.
        code, text = self._run("show", f"{base}:{SITE_VALUES}")
        try:
            before = ((yaml.safe_load(text) or {}).get("data") or {}).get("plan_commit") if code == 0 else ""
        except (yaml.YAMLError, AttributeError):
            before = ""
        return str(before or "")

    def ever(self, rel, line):
        """The commits behind HEAD, merged branches included, that brought or took away such a line of `rel`."""
        code, out = self._run("log", "--full-history", "--format=%H", "-G", line, "HEAD", "--", rel)
        found = out.split()
        if code != 0 or not all(COMMIT.fullmatch(row) for row in found):
            raise Problem(f"git cannot tell what {rel} has said before")
        return found

    def has(self, commit, rel):
        """Whether that commit has such a file."""
        code, out = self._run("ls-tree", "--name-only", commit, "--", rel)
        if code != 0:
            raise Problem(f"git cannot read {rel} at {commit[:10]}")
        return bool(out)

    def text(self, commit, rel):
        """What `rel` holds at that commit; empty when that commit has no such file. What git cannot read is not empty."""
        code, out = self._run("show", f"{commit}:{rel}") if self.has(commit, rel) else (0, "")
        if code != 0:
            raise Problem(f"git cannot read {rel} at {commit[:10]}")
        return out

    def differ(self, commit, paths):
        """The files of `paths` that this checkout holds otherwise than that commit. A new file that nobody has added to git yet is not
        among them: a check before the `git add` does not see it, the one of the commit does."""
        code, out = self._run("diff", "--name-only", commit, "--", *paths)
        if code != 0:
            raise Problem(f"git cannot compare this checkout with {commit[:10]}")
        return out.splitlines()

    def tag_commit(self, tag):
        out = self._commit(f"refs/tags/{tag}")
        if out is None:
            raise Problem(f"release tag {tag} is not in this clone (fetch the tags), so its commit is not known")
        code, _ = self._run("merge-base", "--is-ancestor", out, self.base()[0])
        if code != 0:
            raise Problem(f"release tag {tag} points at {out[:10]}, which is not on main: a release is a commit "
                          "of main")
        return out


class Behind:
    """A Git whose pin is the committed one: what the files must hold while the pin on main is behind."""

    def __init__(self, git):
        self.git = git

    def require_history(self):
        self.git.require_history()

    def pin(self, paths, committed):
        return committed

    def ever(self, rel, line):
        return self.git.ever(rel, line)

    def tag_commit(self, tag):
        return self.git.tag_commit(tag)


def _load(root, rel):
    path = pathlib.Path(root) / rel
    try:
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=approval.LOADER)
    except (OSError, yaml.YAMLError) as error:
        raise Problem(f"{rel}: cannot be read: {error}") from None
    if not isinstance(doc, dict):
        raise Problem(f"{rel}: not a mapping")
    return doc


def _text(value):
    """A source value as ConfigMap data: null is empty, a bool is the word OpenTofu converts."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def not_said(root):
    """The owner's limits for the agents that are still null."""
    return [name for name, value in _load(root, INPUTS)[MAY_WAIT].items() if value is None]


def _inputs(root, problems):
    doc = _load(root, INPUTS)
    if doc.get("version") != 1 or set(doc) != {"version", *INPUT_SHAPES}:
        raise Problem(f"{INPUTS}: expected version 1 and exactly the sections {sorted(INPUT_SHAPES)}")
    for section, shapes in INPUT_SHAPES.items():
        rows = doc[section]
        if not isinstance(rows, dict) or set(rows) != set(shapes):
            raise Problem(f"{INPUTS}: {section} must hold exactly {sorted(shapes)}")
        for key, (kind, rule) in shapes.items():
            value, where = rows[key], f"{INPUTS}: {section}.{key}"
            if value is None:
                if section != MAY_WAIT:
                    problems.append(f"{where} is null: every value of this file is decided")
                continue
            if type(value) is not kind:  # bool is not an int here, and "true" is not a bool
                problems.append(f"{where} must be a {kind.__name__}")
                rows[key] = None
            elif kind is str and rule is not None and not rule.fullmatch(value):
                problems.append(f"{where} is not of its form")
                rows[key] = None
            elif kind is int and not rule[0] <= value <= rule[1]:
                problems.append(f"{where} must be {rule[0]} to {rule[1]}")
                rows[key] = None
    until = doc["bootstrap_login"]["open_until"]
    if until not in (None, "closed"):
        try:
            datetime.datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            problems.append(f"{INPUTS}: bootstrap_login.open_until is a day that no calendar has")
            doc["bootstrap_login"]["open_until"] = None
    if None not in (doc["image"]["url"], doc["image"]["apt_snapshot"]):
        problems += [f"{INPUTS}: image.apt_snapshot {problem}" for problem in _apt_snapshot(doc["image"])]
    return doc


def _apt_snapshot(image):
    """What is wrong with the time of the snapshot archive, beside its form. The archive itself does not say it: apt takes a time
    that is still to come for the newest state, and from an older state than the Ubuntu image's nothing is upgraded."""
    if image["apt_snapshot"] == job.NO_SNAPSHOT:
        return []
    try:
        then = datetime.datetime.strptime(image["apt_snapshot"], job.STARTED_FORMAT)
    except ValueError:
        return ["is a time that no calendar has"]
    if then > datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None):
        return ["is still to come: it would be another state of the archives with every build"]
    day = job.image_days({"image_url": image["url"], "apt_snapshot": job.NO_SNAPSHOT})[job.IMAGE_UBUNTU]
    if day != "unknown" and then.strftime("%Y-%m-%d") <= day:
        return [f"is not later than the day of the Ubuntu image, {day}: the image may have newer packages than that state"]
    return []


def _group(root, name):
    """{host: its values} of one group of the inventory."""
    def group(node):
        for key, value in ((node or {}).get("children") or {}).items():
            found = value if key == name else group(value)
            if found is not None:
                return found
        return None

    return (group(_load(root, INVENTORY).get("all")) or {}).get("hosts") or {}


def _lan_addresses(root, group):
    """{machine: its address in these files} of one group of the inventory, the Proxmox hosts or the registry: the one in the packet
    table that the hosts have loaded (LAN_ADDRESS). It is where the machine is reached (`ansible_host`), and another one is a
    mistake. Both change with the host release that brings the table with the new address."""
    machines = _group(root, group)
    if not machines:
        raise Problem(f"{INVENTORY}: no host in group {group}")
    out = {}
    for name in sorted(machines):
        row = machines[name] or {}
        try:
            out[name] = str(ipaddress.IPv4Address(row.get(LAN_ADDRESS)))
        except ValueError:
            raise Problem(f"{INVENTORY}: {LAN_ADDRESS} of {name} is not an IPv4 address: it is the one in the hosts' packet "
                          "table") from None
        if row.get("ansible_host") != out[name]:
            raise Problem(f"{INVENTORY}: ansible_host of {name} is {row.get('ansible_host')!r}, and its {LAN_ADDRESS} is {out[name]}")
    return out


def _seed_file_name(root, node, image_storage, release, problems):
    """The file the seed role writes for RELEASE, by the role's own rule; "" while no release is named."""
    prefix = _load(root, SEED_DEFAULTS).get("relay_agent_vm_build_seed_snippet_prefix")
    host_vars = pathlib.Path(root) / HOST_VARS.format(node=node)
    if host_vars.is_file():
        try:
            own = yaml.load(host_vars.read_text(encoding="utf-8"), Loader=approval.LOADER) or {}
        except yaml.YAMLError as error:
            raise Problem(f"{HOST_VARS.format(node=node)}: cannot be read: {error}") from None
        prefix = own.get("relay_agent_vm_build_seed_snippet_prefix", prefix)
        # The seed's storage is typed in host_vars for the host's own play. It is not generated (the host
        # tier's file), so it is compared: a seed written to another storage is one the template never finds.
        storage = own.get("relay_agent_vm_build_seed_storage")
        if storage is not None and image_storage is not None and storage != image_storage:
            problems.append(f"{HOST_VARS.format(node=node)}: relay_agent_vm_build_seed_storage is {storage!r}, "
                            f"identity.yaml storage.image is {image_storage!r}")
    if not isinstance(prefix, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", prefix):
        raise Problem("relay_agent_vm_build_seed_snippet_prefix is not the plain beginning of a file name")
    return f"{prefix}-{release}.yaml" if release else ""


def _committed_site(root):
    try:
        doc = _load(root, SITE_VALUES)
        return {key: str(value) for key, value in (doc.get("data") or {}).items()}
    except Problem:
        return {}


def foreign_guest(root, node):
    """A guest of NODE that is not this work's, as its own module records it, for the 403 proof: {FOREIGN_VMID,
    FOREIGN_STORAGES, FOREIGN_VOLUME}. A pull request reviewer, never a control plane: the proof names it in calls
    that Proxmox must refuse, and what a wrong grant could touch is then a VM the estate can lose."""
    text = (pathlib.Path(root) / FOREIGN).read_text(encoding="utf-8")
    ids = sorted(int(vmid) for host, vmid in re.findall(r'node_name = "([^"]+)", vm_id = (\d+)', text) if host == node)
    stores = [re.search(rf'(?s)variable "{name}" \{{[^}}]*?default\s*=\s*"([^"]+)"', text)
              for name in ("vm_datastore", "image_datastore")]
    if not ids or None in stores:
        raise Problem(f"{FOREIGN}: no guest on {node} with its storage: the 403 proof has no guest outside the pools")
    disk, images = (match.group(1) for match in stores)
    return {"FOREIGN_VMID": str(ids[0]), "FOREIGN_STORAGES": " ".join(sorted({disk, images})),
            "FOREIGN_VOLUME": f"{disk}:vm-{ids[0]}-disk-0"}


def network_settings(root, row, nodes, node):
    """What the probe's network rows ask for. `null` while the host's VNet row is open: the driver refuses a null."""
    registry = list(_lan_addresses(root, "registry").values())
    if len(registry) != 1:
        raise Problem(f"{INVENTORY}: expected one registry with its address")
    if row.get("gateway") is None:
        return {**dict.fromkeys(PROBE_KEYS), "own": ()}
    try:
        return {**network_rows.probe_settings(root, row, nodes, registry[0]), "own": network_rows.own_addresses(nodes[node], row)}
    except (network_rows.Problem, KeyError, TypeError, ValueError) as problem:
        raise Problem(f"the network rows of the probe: {problem}") from None


def network_counters(root, text, own):
    """What the outer table must have counted for all targets of the finished file, the typed ones too."""
    (document,) = [doc for doc in yaml.load_all(text, approval.LOADER) if doc and PROBE_NETWORK in (doc.get("data") or {})]
    network = json.loads(document["data"][PROBE_NETWORK])
    if network["dns"] is None:
        return dict.fromkeys(COUNTER_KEYS)
    try:
        chains = network_rows.table_rules(root)
        targets = job.whole_networks(network["network"])
        return {"table_id": network_rows.table_id(root), "quiet": network_rows.quiet(chains),
                "counted": network_rows.expected(network_rows.scans(targets), network["dns"]["others"], chains, own)}
    except (network_rows.Problem, ValueError) as problem:
        raise Problem(f"the network rows of the probe: {problem}") from None


def relay_egress(root, resolver):
    """What an agent VM may reach, as relay's `EgressPolicy`: the statement of what the host's outer table enforces
    (scripts/relay_agent_outer_filter.py), from the same sources. Port 53 is not among the excepted ports: `resolvers`
    says it, in relay's words "port 53 is allowed only to these"."""
    pins = [{"address": pin["address"], "port": service["port"], "protocol": service["proto"]}
            for pin in _load(root, EDGE_PINS).get("pins") or [] if pin.get("kind") == "edge"
            for service in pin["services"] if service["via"] == "security-group-rule"]
    pins = [json.loads(row) for row in sorted({json.dumps(pin, sort_keys=True) for pin in pins})]  # one VIP, many names
    policy = {"pins": pins, "denied": sorted(HARD_DENY), "internet": {"allowed": True, "exceptPorts": sorted(EXCEPT_PORTS)},
              "resolvers": [resolver], "ingress": "deny-all"}
    return {**policy, "digest": egress_digest(policy)}


def egress_digest(policy):
    """relay: packages/vm-provider/ids.ts `egressPolicyDigest`. Every set sorted, members by name, no whitespace."""
    internet = policy["internet"]
    body = {
        "pins": sorted(policy["pins"], key=lambda pin: (pin["address"], pin["protocol"], pin["port"])),
        "denied": sorted(policy["denied"]), "resolvers": sorted(policy["resolvers"]), "ingress": policy["ingress"],
        "internet": {"allowed": internet["allowed"],
                     "exceptPorts": sorted(internet["exceptPorts"]) if internet["allowed"] else []},
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(b"relay.vm-provider/v1/egress-policy\0" + text.encode("utf-8")).hexdigest()


def cache_disk(root):
    """Whether the template has the cache disk: `cache_disk_gb` of the applier's object, else the module's default."""
    rows = _load(root, TERRAFORM_FILES["relay-agent-template"])["spec"]["vars"]
    set_there = [row.get("value") for row in rows if row.get("name") == "cache_disk_gb"]
    if set_there:
        return set_there != [None]
    text = (pathlib.Path(root) / TEMPLATE_VARIABLES).read_text(encoding="utf-8")
    block = re.search(r'(?ms)^variable "cache_disk_gb" \{$.*?^  default +=( .*?)$', text)
    if not block:
        raise Problem(f"{TEMPLATE_VARIABLES}: no default of cache_disk_gb")
    return block[1].strip() != "null"


def relay_proxmox(root, identity, row, inputs, node, address, band, holders):
    """The section `proxmox` of relay's own files (its packages/vm-provider-proxmox/config.ts), without the paths of the CA
    and the token: where the API is, and all that a program of relay may touch there. No `templates` in the profile: the
    template states no balloon and no shares, so relay writes the size into each clone."""
    template = inputs["template"]
    return {
        "origin": f"https://{address}:{PVE_API_PORT}",
        "scope": {
            "nodes": {node: {"template": identity["vmid"]["template"]}},
            "vmidBand": {"min": band[0], "max": band[1]},
            "pool": identity["pools"]["agent"],
            "storage": identity["storage"]["vm_disk"],
            # What the token holds: the file write and no file read (D22). The template carries the firewall settings.
            "features": {"firewallApply": False, "guestFileWrite": True, "guestFileRead": False},
        },
        "slotWidth": inputs["relay"]["slot_width"],
        "volumeVmids": {"min": holders[0], "max": holders[1]},
        "profiles": {PROFILE: {"cores": template["cores"], "memoryMiB": template["memory_mib"]}},
        # Relay clones no template with a disk that is not named here.
        **({"templateDisks": [CACHE_DRIVE]} if cache_disk(root) else {}),
        "firewall": {"bridge": {node: row["vnet"]}, "group": GROUP},
    }


def relay_bands(identity, relay, problems):
    """(the agents' VMIDs, their disk holders', the gate's, its holders'): the agent band of identity.yaml, in two."""
    band = identity["vmid"]["agent_band"]
    lower, upper, width = band["lower"], band["upper"], relay["slot_width"]
    marks = [lower, relay["agent_holders_from"], relay["gate_from"], relay["gate_holders_from"], upper + 1]
    if marks != sorted(set(marks)):
        problems.append(f"{INPUTS}: relay: agent_holders_from, gate_from and gate_holders_from must follow each other "
                        f"inside vmid.agent_band ({lower} to {upper}) of identity.yaml")
    # The slot number starts at 1, and the gate uses two slots (kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py).
    elif marks[1] - marks[0] < 2 * width or marks[3] - marks[2] < 3 * width or marks[4] - marks[3] < 2:
        problems.append(f"{INPUTS}: relay: no room for one agent slot, or for the gate's two slots and two disk holders")
    return (lower, relay["gate_from"] - 1), (relay["agent_holders_from"], relay["gate_from"] - 1), \
        (relay["gate_from"], upper), (relay["gate_holders_from"], upper)


def relay_files(root, identity, vnets, inputs, node, address, problems):
    """What relay's own programs are told of this site, from the estate's sources. {} while one of them is open."""
    row, template = (vnets.get("hosts") or {}).get(node) or {}, inputs["template"]
    known = (*inputs["relay"].values(), *template.values(), row.get("vnet"), row.get("gateway"),
             identity["pools"].get("agent"), identity["storage"].get("vm_disk"), identity["vmid"].get("template"),
             *(identity["vmid"].get("agent_band") or {None: None}).values())
    if None in known:
        return {}
    agents, holders, gate, gate_holders = relay_bands(identity, inputs["relay"], problems)
    egress = relay_egress(root, row["gateway"])
    size = {"profile": PROFILE, "minimum": {"milliCpu": 1000 * template["cores"], "memoryMiB": template["memory_mib"],
                                            "rootGiB": template["root_disk_gb"]}}
    hub = _load(root, HUB_DEFAULTS)["relay_agent_skill_origin"]
    return {
        # Without `image` and `proxmox.caFile`: the driver adds the template that the image build published, and its own CA.
        CLI_CONFIG: {
            "version": 1,
            "siteId": inputs["relay"]["gate_site_id"],
            "size": size,
            "egress": egress,
            "proxmox": relay_proxmox(root, identity, row, inputs, node, address, gate, gate_holders),
        },
        # relay: docs/runbooks/vm-agent.md, "The site input file". Only what this estate decides. Relay's installer writes
        # `policy` itself and refuses an input that states a size there, or the largest workspace.
        RELAY_SITE: {
            "version": 1,
            "kind": "relay-vm-agent-site",
            "namespace": RELAY_NAMESPACE,
            "hub": {"origin": hub, "guestUrl": hub},
            "site": {
                "release": {"sizeProfiles": [size]},  # the rest of it is Relay's, or the image's
                "egress": egress,
                "enrolment": "delivered-secret",
                "workspace": {"sizeGiB": inputs["relay"]["workspace_disk_gb"]},
            },
            "proxmox": relay_proxmox(root, identity, row, inputs, node, address, agents, holders),
        },
    }


def the_way_back(git, image, commit):
    """Whether main asked for these lines of `image`, built from that COMMIT, right before it went over to other ones. A pair that main
    left for another release of the same lines does not count: that is what happens after a failed build, and its merge is taken back
    without this. Whether an image was ever built from a pair, git does not say."""
    after, names = None, {key: "apt_snapshot" if key == "apt_snapshot" else f"image_{key}" for key in image}
    for at in git.pins((SITE_VALUES,)):  # the newest first
        held = (yaml.load(git.text(at, SITE_VALUES), Loader=approval.LOADER) or {}).get("data") or {}
        held = {"apt_snapshot": job.NO_SNAPSHOT, **held}  # what main asked for before there was such a line
        lines = {key: held.get(name) for key, name in names.items()}
        if lines == image and lines != after and held.get("source_commit") == commit:
            return True
        after = lines
    return False


def beside_the_roles(read):
    """{what: its value} of what decides the build and its seed and is no file of theirs: the storage where the seed lies, and each
    ROLE_VARIABLE that is set for the host that writes it. READ gives a file as a mapping, and None when it is not there. That never
    counts as an empty file: what stands for it is equal to nothing, also not when the other side lacks the file as well."""
    identity = read(IDENTITY)
    if identity is None:
        return {f"{IDENTITY} (is not there)": object()}
    found = {f"{IDENTITY} (storage.image)": repr((identity.get("storage") or {}).get("image"))}
    for rel in (GROUP_VARS, HOST_VARS.format(node=identity.get("node"))):
        held = read(rel)
        if held is None:
            found[f"{rel} (is not there)"] = object()
        else:
            found.update({f"{rel} ({name})": repr(value) for name, value in held.items() if ROLE_VARIABLE.fullmatch(name)})
    return found


def another_build(git, inputs, tag, commit):
    """[why the image that this branch asks for would be built by something else than a trial of the branch], or []. COMMIT is
    the one of the release TAG, from which it is built. A merged request can always be taken back, also when the role has moved on
    since: while its plan is not approved, nothing is built for that."""
    def said(where, rel=INPUTS):
        return yaml.load(git.text(where, rel), Loader=approval.LOADER) or {}

    if {"apt_snapshot": job.NO_SNAPSHOT, **(said(git.base()[0]).get("image") or {})} == inputs["image"]:
        return []  # no other image is asked for: neither another Ubuntu image nor another state of its packages
    files = git.differ(commit, (*BUILD_FILES, inputs["hub"]["ca_file"], *NOT_BUILT))
    if said(commit).get("hub") != inputs["hub"]:
        files.append(f"{INPUTS} (hub)")
    then = beside_the_roles(lambda rel: said(commit, rel) if git.has(commit, rel) else None)
    now = beside_the_roles(lambda rel: _load(git.root, rel) if (git.root / rel).is_file() else None)
    files += [what for what in sorted({*then, *now}) if then.get(what) != now.get(what)]
    if not files or the_way_back(git, inputs["image"], commit):
        return []
    more = f" and {len(files) - 5} more" if len(files) > 5 else ""
    return [f"{INPUTS}: `image` asks for another image, and it is built from {tag} (image_release_tag of {HOST_FACTS}), "
            f"which differs from this branch in {', '.join(files[:5])}{more}. A trial of this branch would show nothing about that "
            "build, and the template is gone before it begins. Name a host release with the same files, one that the host with "
            "the build seed has applied (docs/runbooks/relay-agent-vm-image.md, \"A new image of the same relay release\")"]


def values(root=ROOT, git=None):
    """-> (site values, the Jobs' site values, jobs.json settings, apply_nodes, the release values, problems).

    `git` is a Git (or a stand-in with require_history, pin, ever and tag_commit). None: the two values that come from the history
    are taken as committed, after a check of their form, and nothing is said about what site.yaml held before."""
    problems = []
    identity, vnets = _load(root, IDENTITY), _load(root, VNETS)
    inputs = _inputs(root, problems)
    nodes = _lan_addresses(root, "pve_nodes")
    node = identity.get("node")
    pools, storage, vmid = (identity.get(key) or {} for key in ("pools", "storage", "vmid"))
    rows = vnets.get("hosts") or {}
    if node not in nodes:
        raise Problem(f"{IDENTITY}: node {node!r} is not a pve_nodes host of {INVENTORY}")
    if sorted(rows) != sorted(nodes):
        raise Problem(f"{VNETS}: its hosts are not the pve_nodes hosts of {INVENTORY}")

    proxmox, image, template, test_vm = (inputs[key] for key in ("proxmox", "image", "template", "test_vm"))
    band = vmid.get("build_band") or {}
    if test_vm["vmid"] is not None and None not in (band.get("lower"), band.get("upper")) \
            and not band["lower"] <= test_vm["vmid"] <= band["upper"]:
        problems.append(f"{INPUTS}: test_vm.vmid is outside vmid.build_band of identity.yaml")
    committed = _committed_site(root)

    try:
        facts = host_facts.committed(root)
    except host_facts.Problem as problem:
        raise Problem(str(problem)) from None
    plan_commit, source_commit, seed_version = "", "", ""
    # One decision opens the Proxmox API to the applier: how its certificate is treated. The address is the
    # inventory's, and it is written nowhere while that decision is open.
    api_decided = proxmox["insecure"] is not None
    pull = identity.get("host_pull") or {}
    pattern = pull.get("tag_pattern")
    if pattern is not None and not (isinstance(pattern, str) and TAG_PATTERN.fullmatch(pattern)):
        problems.append(f"{IDENTITY}: host_pull.tag_pattern {pattern!r} is not ^<plain prefix>([1-9][0-9]*)$: the "
                        "forge's protected-tag rule could not cover exactly the tags a host accepts")
        pattern = None
    tag = facts["image_release_tag"] or None
    if tag is not None:
        seed_version = tag.replace("/", "-")
        if pattern is None or not re.fullmatch(pattern, tag):
            problems.append(f"{HOST_FACTS}: image_release_tag {tag!r} does not match host_pull.tag_pattern of "
                            "identity.yaml: it is not a host-tier release")
        elif not SEED_VERSION.fullmatch(seed_version):
            problems.append(f"{HOST_FACTS}: image_release_tag {tag!r} cannot be a seed version (64 characters of "
                            "letters, digits, dot, underscore, dash)")
    if git is None:
        plan_commit = committed.get("plan_commit", "") if api_decided else ""
        source_commit = committed.get("source_commit", "") if tag is not None else ""
        for name, value in (("plan_commit", plan_commit), ("source_commit", source_commit)):
            if value and not COMMIT.fullmatch(value):
                problems.append(f"{SITE_VALUES}: {name} is not a commit id")
    else:
        generating = inputs["state_encryption"]["may_generate"]
        try:
            if api_decided or tag is not None or generating:
                git.require_history()
            closed = git.ever(INPUTS, CLOSED) if generating else []
            if closed:
                problems.append(f"{INPUTS}: state_encryption.may_generate was false before ({closed[-1][:10]}) and stays "
                                "false: a passphrase generated now would replace the last copy of the one the states "
                                "are encrypted with")
            if api_decided:
                plan_commit = git.pin(PIN_PATHS, committed.get("plan_commit", ""))
            if tag is not None and not problems:
                source_commit = git.tag_commit(tag)
                if isinstance(git, Git):  # not where main itself is rendered for the automation (Behind)
                    problems += another_build(git, inputs, tag, source_commit)
        except Problem as problem:
            problems.append(str(problem))

    site = {
        "plan_commit": plan_commit,
        "signing_key_name": _text(inputs["release"]["signing_key"]),
        "state_may_generate": _text(inputs["state_encryption"]["may_generate"]),
        "bootstrap_open_until": _text(inputs["bootstrap_login"]["open_until"]),
        "pve_endpoint": f"https://{nodes[node]}:{PVE_API_PORT}/" if api_decided else "",
        "pve_insecure": _text(proxmox["insecure"]),
        "pve_api_cidr": f"{nodes[node]}/32" if api_decided else "",
        "pve_ca_certificate": facts["proxmox_ca_certificate"],
        "node_name": _text(node),
        "build_pool_id": _text(pools.get("build")),
        "vm_datastore_id": _text(storage.get("vm_disk")),
        "image_datastore_id": _text(storage.get("image")),
        "template_vmid": _text(vmid.get("template")),
        "test_vm_id": _text(test_vm["vmid"]),
        "image_url": _text(image["url"]),
        "image_sha256": _text(image["sha256"]),
        "image_file_name": _text(image["file_name"]),
        "apt_snapshot": _text(image["apt_snapshot"]),
        "source_commit": source_commit,
        "seed_file_name": _seed_file_name(root, node, storage.get("image"), seed_version, problems),
        "seed_version": seed_version,
        "cores": _text(template["cores"]),
        "memory_mib": _text(template["memory_mib"]),
        "root_disk_gb": _text(template["root_disk_gb"]),
        "workspace_disk_gb": _text(test_vm["workspace_disk_gb"]),
        "protection": _text(template["protection"]),
        "test_vm_enabled": _text(test_vm["enabled"]),
    }
    if site["build_pool_id"] and site["build_pool_id"] == _text(pools.get("agent")):
        problems.append(f"{IDENTITY}: the build pool is the agent pool")
    runs = inputs["runs"]
    if runs["gate_image"] not in (None, GATE_IMAGE_UNSET) and not facts["proxmox_ca_certificate"]:
        problems.append(f"{INPUTS}: runs.gate_image names an image while proxmox_ca_certificate of {HOST_FACTS} is empty: "
                        "the gate would refuse to connect. Merge the pull request with the hosts' facts first")
    jobs_site = {
        "pve_api_cidr": site["pve_api_cidr"],
        "probe_run": _text(runs["probe"]),
        "gate_run": runs["gate"] or GATE_RUN_UNSET,
        "gate_image": runs["gate_image"] or GATE_IMAGE_UNSET,
    }
    jobs_json = {
        "POOL": pools.get("agent"),
        "OTHER_NODES": " ".join(name for name in sorted(nodes) if name != node),
        "STORAGE": storage.get("vm_disk"),
        "AGENT_BRIDGE": (rows.get(node) or {}).get("vnet"),
        "guard_hosts_expected": len(nodes),
        PVE_CA: facts["proxmox_ca_certificate"],
        **foreign_guest(root, node),
        **network_settings(root, rows.get(node) or {}, nodes, node),
        **relay_files(root, identity, vnets, inputs, node, nodes[node], problems),
    }
    apply_nodes = sorted(name for name, row in rows.items() if isinstance(row, dict) and row.get("apply") is True)
    release = {
        "signing_key_name": site["signing_key_name"],
        "release_tag_pattern": _text(pattern),
        "release_mirror_url": _text(pull.get("mirror_url")),
    }
    assert [key for key, _ in SITE_KEYS] == list(site) and [key for key, _ in JOBS_SITE_KEYS] == list(jobs_site)
    assert [key for key, _ in RELEASE_KEYS] == list(release)
    return site, jobs_site, jobs_json, apply_nodes, release, problems


# ---- the generated files ---------------------------------------------------------------------------------------

def _block(keys, data, quote_all):
    lines = []
    for key, comment in keys:
        lines += [f"  # {line}" for line in comment.split("\n")]
        value = data[key]
        plain = not quote_all and value in (GATE_RUN_UNSET, GATE_IMAGE_UNSET)  # the two committed placeholders
        lines.append(f"  {key}: {value}" if plain else f"  {key}: {json.dumps(value)}")
    return lines


def site_values_text(site):
    return SITE_HEADER + "\n".join(_block(SITE_KEYS, site, True)) + "\n"


def release_values_text(release):
    return RELEASE_HEADER + "\n".join(_block(RELEASE_KEYS, release, True)) + "\n"


def tag_rule_text(text, pattern):
    """The forge's rule over the release tags: exactly the names the hosts' pattern accepts, whatever the
    sequence. The rest of the file (who may create one) is not generated."""
    try:
        body = json.loads(text)
    except ValueError as error:
        raise Problem(f"{TAG_RULE}: not JSON: {error}") from None
    prefix = TAG_PATTERN.fullmatch(pattern).group(1) if pattern else TAG_PREFIX_UNSET
    if not isinstance(body, dict) or "name_pattern" not in body:
        raise Problem(f"{TAG_RULE}: no name_pattern")
    body["name_pattern"] = f"/^{prefix}[1-9][0-9]*$/"
    return json.dumps(body, indent=2) + "\n"


SPEC_LINE = re.compile(r'(?m)^(    relay-agent-iac/spec-sha256: )"[^"\n]*"$')
SPEC_PATCH = re.compile(r'^(      - \{ op: replace, path: /metadata/annotations/relay-agent-iac~1spec-sha256, value: )'
                        r'"[^"]*"( \})$')


def spec_annotations(root, texts):
    """The spec-sha256 annotation of every Terraform object, base and overlay, written into `texts`. The hash is
    scripts/relay_agent_approval.py's own, over the tree as `texts` will leave it."""
    with tempfile.TemporaryDirectory(prefix="relay-agent-site-") as tmp:
        tree = pathlib.Path(tmp) / "iac"
        shutil.copytree(root / IAC, tree)
        for rel, text in texts.items():
            if rel.startswith(IAC + "/"):
                (tree / rel[len(IAC) + 1:]).write_bytes(text.encode("utf-8"))
        try:
            base, overlay = approval.state(tree), approval.state(tree, teardown=True)
        except (approval.Problem, KeyError, TypeError, ValueError, OSError, yaml.YAMLError) as error:
            raise Problem(f"{IAC}: cannot be rendered: {error}") from None
    out = {}
    for name, rel in TERRAFORM_FILES.items():
        text = texts[rel]
        if len(SPEC_LINE.findall(text)) != 1:
            raise Problem(f"{rel}: expected exactly one annotation line {approval.SPEC_ANNOTATION}")
        out[rel] = SPEC_LINE.sub(lambda m, value=base[name]["sha256"]: f'{m.group(1)}"{value}"', text)
    for teardown in TEARDOWNS.values():
        out[teardown] = _overlay_annotations(teardown, texts[teardown], overlay)
    return out


def _overlay_annotations(rel, text, overlay):
    lines, name, live = text.split("\n"), None, set()
    for index, line in enumerate(lines):
        target = re.fullmatch(r"      name: ([a-z-]+)", line)  # a stage that is not commented out
        if target:
            name = target.group(1)
            live.add(name)
        match = SPEC_PATCH.fullmatch(line)
        if match:
            if name not in overlay:
                raise Problem(f"{rel}: a spec-sha256 line with no workspace above it")
            lines[index] = f'{match.group(1)}"{overlay[name]["sha256"]}"{match.group(2)}'
            live.discard(name)
    if live:
        raise Problem(f"{rel}: the stage of {', '.join(sorted(live))} has no spec-sha256 line")
    return "\n".join(lines)


CONTROLLER_HEADER = """\
# GENERATED by scripts/relay_agent_site.py from kubernetes/apps/tofu-controller/{files}.
# DO NOT EDIT: change those files (the reviewed controller of ADR 0052, whose comments say why each value and each
# right is what it is) and run `render`.
#
# THE tofu-controller INSTANCE OF ONE CREDENTIAL (ADR 0052): the controller in namespace {controller}, and
# what it and the runner may do in {namespace}, the one namespace it watches. The controller can approve a plan, so
# module code, which runs in {namespace}, never shares a namespace with it. It is the same chart, the same two
# images by digest, the same Roles, admission rule and network policies as the instance that ran the no-op proof. The
# differences: the two namespaces, the names of the workspaces, `crds: Skip`, because the unit `tofu-controller`
# alone owns the CRD, that the runner has no DNS here: networkpolicy.yaml gives it a few names and no others, and
# what else it reaches beyond that proof's runner, and that Flux removes the admission rule only when it may remove
# {namespace} (`prune` in namespaces.yaml).
"""


def controller_namespace(namespace):
    return f"{namespace}-controller"


def _instance(node, namespace, workspaces, key=None):
    """The same data for another pair of namespaces and other workspaces. A name that ends in the proof's workspace
    (its state, plan and lock, in a Role and in the admission rule) becomes one name per workspace."""
    if isinstance(node, dict):
        return {k: _instance(v, namespace, workspaces, k) for k, v in node.items()}
    if isinstance(node, list):
        out = []
        for item in node:
            if isinstance(item, str) and item.endswith(f"-{REVIEWED_WORKSPACE}"):
                out += [item[:-len(REVIEWED_WORKSPACE)] + name for name in workspaces]
            else:
                out.append(_instance(item, namespace, workspaces))
        return out
    if not isinstance(node, str):
        return node
    if key in ("namespace", "kubernetes.io/metadata.name") and node == REVIEWED_NS:
        return controller_namespace(namespace)
    node = node.replace(REVIEWED_WORK_NS, namespace)
    return re.sub(rf"'([a-z-]+-){REVIEWED_WORKSPACE}'", lambda m: ", ".join(f"'{m.group(1)}{w}'" for w in workspaces), node)


def prune_word(text, namespace):
    """What NAMESPACES says of Flux and this namespace: `disabled` until stage 4 of the teardown, then `enabled`."""
    words = [(doc["metadata"].get("annotations") or {}).get(PRUNE) for doc in yaml.load_all(text, approval.LOADER)
             if doc and doc["metadata"]["name"] == namespace]
    if words not in (["disabled"], ["enabled"]):
        raise Problem(f"{NAMESPACES}: {PRUNE} of {namespace} is {words}, neither disabled nor enabled")
    return words[0]


def controller_text(documents, namespace, prune="disabled"):
    """One controller instance: the documents of the reviewed controller, for another credential. PRUNE is the word of the
    namespace (`prune_word`): the rule over who writes there is cluster-wide, and stays as long as the namespace does."""
    workspaces = [name for name in approval.WORKSPACES if f"relay-agent-{approval.unit_of(name)}" == namespace]
    pair, out = (namespace, controller_namespace(namespace)), []
    for doc in documents:
        doc = _instance(doc, namespace, workspaces)
        meta = doc["metadata"]
        if doc["kind"] == "NetworkPolicy" and meta.get("namespace") == "flux-system":
            # The one object outside: it opens the source-controller to the instance. One per instance, by name.
            meta["name"] = f"allow-{pair[1]}-artifacts"
        elif doc["kind"].startswith("ValidatingAdmissionPolicy"):
            if not meta["name"].startswith(namespace):
                raise Problem(f"{CONTROLLER}: {doc['kind']} {meta['name']} is cluster-wide and has no name of the instance")
            meta["annotations"] = {**(meta.get("annotations") or {}), PRUNE: prune}
        elif meta.get("namespace") not in pair:
            raise Problem(f"{CONTROLLER}: {doc['kind']} {meta.get('name')} is in namespace {meta.get('namespace')!r}: a "
                          "second instance of it cannot be made")
        meta["labels"] = {**(meta.get("labels") or {}), "app.kubernetes.io/part-of": "relay-agent-iac"}
        if doc["kind"] == "NetworkPolicy" and meta["name"] == "tf-runner":
            # An allowance of port 53 without names would open every name again: Cilium adds the two up.
            doc["spec"]["egress"] = [rule for rule in doc["spec"]["egress"] if {p["port"] for p in rule["ports"]} != {53}]
        if doc["kind"] == "HelmRelease":
            doc["spec"]["install"]["crds"] = doc["spec"]["upgrade"]["crds"] = "Skip"
        text = yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=4096)
        left = [word for word in (REVIEWED_WORK_NS, REVIEWED_WORKSPACE, f"namespace: {REVIEWED_NS}\n",
                                  f"metadata.name: {REVIEWED_NS}\n", f"serviceaccount:{REVIEWED_NS}:") if word in text]
        if left:
            raise Problem(f"{CONTROLLER}: {doc['kind']} {meta['name']} still names {left[0].strip()!r}")
        out.append(text)
    header = CONTROLLER_HEADER.format(files="{" + ",".join(CONTROLLER_FILES) + "}", namespace=namespace, controller=pair[1])
    return header + "---\n".join(out)


def controllers(root, read, problems):
    """{file: text} of the two instances. Without the reviewed controller in the tree they stay as committed, which
    is a problem unless nothing of this applier runs."""
    if not (root / CONTROLLER / CONTROLLER_FILES[0]).is_file():
        running = [rel for rel in FLUX_UNITS if _load(root, rel).get("spec", {}).get("suspend") is not True]
        if running:
            problems.append(f"{CONTROLLER} is not in this tree (ADR 0052's pull request is not merged), so the two "
                            f"controller instances cannot be checked, and {', '.join(running)} is not suspended")
        return {rel: read(rel) for rel in CONTROLLERS}
    documents = [doc for name in CONTROLLER_FILES for doc in yaml.load_all(read(f"{CONTROLLER}/{name}"), approval.LOADER) if doc]
    kept = read(NAMESPACES)
    return {rel: controller_text(documents, namespace, prune_word(kept, namespace)) for rel, namespace in CONTROLLERS.items()}


def one_line_settings(text, keys, values):
    """`"key": value` on its one line in the file, for each key."""
    for key in keys:
        pattern = re.compile(rf'(?m)^(\s*"{key}": )(.*?)(,?)$')
        if len(pattern.findall(text)) != 1:
            raise Problem(f"{PROBE_CONFIG}: expected exactly one line that sets \"{key}\"")
        text = pattern.sub(lambda m, value=values[key]: m.group(1) + json.dumps(value) + m.group(3), text)
    return text


def probe_config_text(root, text, jobs_site, jobs_json):
    lines = text.split("\n")
    marks = [index for index, line in enumerate(lines) if line in (BEGIN, END)]
    if len(marks) != 2 or lines[marks[0]] != BEGIN or lines[marks[1]] != END:
        raise Problem(f"{PROBE_CONFIG}: expected exactly one BEGIN GENERATED and one END GENERATED line")
    lines[marks[0] + 1:marks[1]] = _block(JOBS_SITE_KEYS, jobs_site, False)
    text = "\n".join(lines)
    text = one_line_settings(text, (*JOBS_JSON_KEYS, *PROBE_KEYS), jobs_json)
    text = one_line_settings(text, COUNTER_KEYS, network_counters(root, text, jobs_json["own"]))
    line = re.compile(r'(?m)^  pve-ca\.crt: "[^"\n]*"$')
    if len(line.findall(text)) != 1:
        raise Problem(f"{PROBE_CONFIG}: expected exactly one line {PVE_CA}")
    text = line.sub(lambda m: f"  {PVE_CA}: {json.dumps(jobs_json[PVE_CA])}", text)
    if CLI_CONFIG not in jobs_json:
        return text
    block = re.compile(r"(?m)^  cli\.json: \|\n(?:    .*\n)+(?=---$|\Z)")
    if len(block.findall(text)) != 1:
        raise Problem(f"{PROBE_CONFIG}: expected {CLI_CONFIG} once, as the last key of its ConfigMap")
    document = json.dumps(jobs_json[CLI_CONFIG], indent=2)
    return block.sub(lambda m: f"  {CLI_CONFIG}: |\n" + "".join(f"    {row}\n" for row in document.split("\n")), text)


APPLY_NODES = re.compile(r"(?m)^(    - name: apply_nodes\n      value: )\[[^\]\n]*\]$")


def terraform_sdn_text(text, apply_nodes):
    if len(APPLY_NODES.findall(text)) != 1:
        raise Problem(f"{TERRAFORM_SDN}: expected exactly one inline `apply_nodes` list")
    return APPLY_NODES.sub(lambda m: m.group(1) + "[" + ", ".join(apply_nodes) + "]", text)


def generated(root=ROOT, git=None):
    """-> ({relative path: the text it must hold}, problems)."""
    root = pathlib.Path(root)
    site, jobs_site, jobs_json, apply_nodes, release, problems = values(root, git)

    def read(rel):
        try:
            return (root / rel).read_text(encoding="utf-8")
        except OSError as error:
            raise Problem(f"{rel}: cannot be read: {error}") from None

    texts = {SITE_VALUES: site_values_text(site), **{rel: read(rel) for rel in TEARDOWNS.values()}}
    texts.update(controllers(root, read, problems))
    texts.update({rel: read(rel) for rel in TERRAFORM_FILES.values()})
    texts[TERRAFORM_SDN] = terraform_sdn_text(texts[TERRAFORM_SDN], apply_nodes)
    texts.update(spec_annotations(root, texts))
    texts[PROBE_CONFIG] = probe_config_text(root, read(PROBE_CONFIG), jobs_site, jobs_json)
    texts[RELEASE_VALUES] = release_values_text(release)
    texts[TAG_RULE] = tag_rule_text(read(TAG_RULE), release["release_tag_pattern"])
    texts[RELAY_SITE] = json.dumps(jobs_json.get(RELAY_SITE), indent=2) + "\n"  # null while a source is open

    def made(rel):
        """As it comes out here, else as committed."""
        return texts.get(rel) or read(rel)

    texts[guards.GUARDS], texts[guards.AGENT_GUARDS] = guards.text(made), guards.agent_text(made)
    return {rel: texts[rel] for rel in GENERATED}, problems


def stale(root=ROOT, git=None):
    """-> (the generated files that differ from what is committed, problems)."""
    root = pathlib.Path(root)
    wanted, problems = generated(root, git)
    differ = []
    for rel, text in wanted.items():
        path = root / rel
        if not path.is_file() or path.read_bytes().replace(b"\r\n", b"\n") != text.encode("utf-8"):
            differ.append(rel)
    return differ, problems


def render(root=ROOT, git=None):
    """Write the generated files. Nothing is written while a source has a problem."""
    root = pathlib.Path(root)
    wanted, problems = generated(root, git)
    if problems:
        raise Problem("; ".join(problems))
    written = []
    for rel, text in wanted.items():
        path = root / rel
        if not path.is_file() or path.read_bytes() != text.encode("utf-8"):
            path.write_bytes(text.encode("utf-8"))
            written.append(rel)
    return written


def behind(root, git):
    """The commit the pin has to move to, when the pin on main is behind and NOTHING ELSE is stale; else None."""
    if not isinstance(git, Git) or _load(root, INPUTS)["proxmox"]["insecure"] is None:
        return None
    committed = _committed_site(root).get("plan_commit", "")
    known = git.pins(PIN_PATHS)
    if not known or not git.base()[1] or committed == known[0] or committed not in ("", *known):
        return None  # a branch, a current pin, or a value that was never a pin of main
    return known[0] if stale(root, Behind(git)) == ([], []) else None


# What relay-agent-site-render.yaml prints above its packed patch: the number of rows, and the sum of the patch itself.
PATCH = re.compile(r"----- BEGIN PATCH: ([1-9][0-9]{0,5}) rows, sha256 ([0-9a-f]{64}) -----")
LARGEST = 16 << 20  # bytes of a patch. The longest file that it can hold, what a Relay release says of a VM site, has about 130,000
ROW = 160  # digits of one packed row, as `od -w80` makes them in the job
ROWS = (4 << 20) // (ROW // 2)  # 4 MiB packed
LONGEST_LOG = 16 << 20  # bytes. ROWS of them, each with the time in front of it, have about 10 MiB


def log_at(path):
    """The saved log at PATH. A longer one is refused and not cut: what would be cut off can be a second attempt."""
    with pathlib.Path(path).open("rb") as file:
        log = file.read(LONGEST_LOG + 1)
    if len(log) > LONGEST_LOG:
        raise Problem(f"this log is larger than {LONGEST_LOG >> 20} MiB, and none of this job is. Nothing comes out of it: save the log of one run of "
                      "relay-agent-site-render that ended red for a stale file")
    return log.decode("utf-8", errors="replace")


def patch_of(log):
    """The patch that CI's job printed into its LOG, as gzip in rows of hexadecimal digits. A log can lose its end, and a line of the runner can
    stand between two rows. So the sum of the patch decides, and one that is not whole is refused. Some packed rows can become any size, so no more
    than LARGEST is unpacked, and no more than ROWS of ROW digits are put together."""
    lines = [re.sub(r"^[0-9-]+T[0-9:.]+Z ", "", line) for line in log.splitlines()]
    # Each line that begins as that one does, also one that is cut or damaged: of two attempts in one log nobody knows which one is meant. The
    # runner prints the text of the step too, and there `echo` stands before it.
    begins = [number for number, line in enumerate(lines) if line.startswith("----- BEGIN")]
    if len(begins) != 1:
        raise Problem(f"this log has {len(begins)} lines that begin a patch, and not one: save the log of one run of "
                      "relay-agent-site-render that ended red for a stale file")
    begin = PATCH.fullmatch(lines[begins[0]])
    if begin is None:
        raise Problem("the line that begins the patch in this log is NOT WHOLE. Nothing comes out of it. Run the job again, and save the log of "
                      "that run")
    rows, wanted = int(begin[1]), begin[2]
    if rows > ROWS:
        raise Problem(f"the patch in this log has {rows} rows, and none of this job has more than {ROWS}. Nothing comes out of it")
    packed = [line for line in lines[begins[0] + 1:] if re.fullmatch("[0-9a-f]+", line)][:rows]
    if any(len(line) > ROW for line in packed):
        raise Problem(f"the patch in this log is NOT WHOLE: one of its rows is longer than the {ROW} digits that the job prints. "
                      "Nothing comes out of it. Run the job again, and save the log of that run")
    unpack = zlib.decompressobj(wbits=31)  # gzip
    try:
        patch = unpack.decompress(bytes.fromhex("".join(packed)), LARGEST + 1)
    except (ValueError, zlib.error):
        patch = b""
    if len(patch) > LARGEST:
        raise Problem(f"the patch in this log is larger than {LARGEST >> 20} MiB, and none of this job is. Nothing comes out of it")
    if not unpack.eof or hashlib.sha256(patch).hexdigest() != wanted:
        raise Problem(f"the patch in this log is NOT WHOLE: it has {len(packed)} of {rows} rows, and not the sum that the job named. "
                      "Nothing comes out of it. Run the job again, and save the log of that run")
    if not patch:
        raise Problem("the patch in this log is empty, and the job prints none when no file is stale. There is nothing to apply")
    return patch


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("check", "render", "show"):
        one = sub.add_parser(verb)
        one.add_argument("--no-git", action="store_true",
                         help="take plan_commit and source_commit as committed (a shallow clone)")
    sub.add_parser("files")
    sub.add_parser("patch").add_argument("log", help="the saved log of the job relay-agent-site-render")
    args = parser.parse_args(argv)
    if args.command == "files":
        print("\n".join(GENERATED))
        return 0
    git = None if args.command == "patch" or args.no_git else Git(root)
    try:
        if args.command == "patch":
            sys.stdout.buffer.write(patch_of(log_at(args.log)))
            return 0
        if args.command == "show":
            site, jobs_site, jobs_json, apply_nodes, release, problems = values(root, git)
            for title, rows in (("site-values.yaml", site), ("probe-config.yaml, site values", jobs_site),
                                ("probe-config.yaml, jobs.json", jobs_json), ("relay-agent-release", release)):
                print(f"{title}:")
                for key, value in rows.items():
                    print(f"  {key} = {json.dumps(value)}")
            print(f"sdn/terraform-sdn.yaml:\n  apply_nodes = {json.dumps(apply_nodes)}")
            for line in problems:
                print(f"relay_agent_site: {line}", file=sys.stderr)
            return 1 if problems else 0
        if args.command == "render":
            written = render(root, git)
            print("relay_agent_site: wrote " + (", ".join(written) if written else "nothing: every file is current"))
            return 0
        differ, problems = stale(root, git)
        newer = behind(root, git) if differ and not problems else None
        if newer:
            print(f"relay_agent_site: OK, and plan_commit is BEHIND main: the planned paths changed last in {newer[:10]}. "
                  "The workspaces keep planning from the older commit until the pull request that moves the pin is "
                  "merged (.gitea/workflows/relay-agent-site-render.yaml opens it)")
            return 0
        for line in problems:
            print(f"relay_agent_site: {line}", file=sys.stderr)
        for rel in differ:
            print(f"relay_agent_site: {rel} is STALE: it is generated; run `python3 scripts/relay_agent_site.py "
                  "render` (CI does, and prints the patch) and do not edit it by hand", file=sys.stderr)
        if not problems and not differ:
            print("relay_agent_site: OK (every generated file is what its sources say"
                  + ("; plan_commit and source_commit taken as committed" if git is None else "") + ")")
        return 1 if problems or differ else 0
    except Problem as problem:
        print(f"relay_agent_site: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
